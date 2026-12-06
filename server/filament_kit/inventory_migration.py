"""Local, managed Spoolman cutover. Never run this in the Hub web process."""
from __future__ import annotations

from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import tempfile
import time
from urllib.parse import urlencode

from . import apply, backup, config, demo, modules, steps
from .backup.archive import _spoolman_pin
from .backup.policy import native_db
from .inventory_backends import NATIVE_UNIT, NATIVE_URL
from .inventory_database import import_inventory, verify_import

SOURCE_URL = "http://127.0.0.1:7912"
SOURCE_UNIT = "spoolman.service"
SOURCE_MARKER = Path("/opt/spoolman/.fk-installed")
USER = "spoolwarden-inventory"
HUB = "filament-kit.service"
WEB = "filament-kit-web.service"
GROUPS = ("vendor", "filament", "spool")
PAGE = 100
MAX_ROWS = 100_000
MAX_PAGE_BYTES = 4 * 1024 * 1024
MAX_CAPTURE_BYTES = 128 * 1024 * 1024


class MigrationError(RuntimeError):
    pass


def eligible(cfg: dict) -> bool:
    return (
        cfg.get("inventory_backend", "spoolman") == "spoolman"
        and cfg.get("spoolman_url") == SOURCE_URL
        and {"server", "spoolman"}.issubset(modules.enabled(cfg))
    )


def _download(port: int, path: str) -> tuple[object, str | None, int]:
    # Only fixed local ports, no proxy, redirects or user-supplied origins.
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=8)) as conn:
        conn.request("GET", path, headers={"Accept": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise MigrationError("The inventory service did not return a successful read.")
        data = response.read(MAX_PAGE_BYTES + 1)
        if len(data) > MAX_PAGE_BYTES:
            raise MigrationError("The inventory page is too large for automatic migration.")
        return json.loads(data), response.getheader("X-Total-Count"), len(data)


def _capture() -> dict:
    snapshot = {}
    size = 0
    for group in GROUPS:
        rows, total, previous = [], None, 0
        while total is None or len(rows) < total:
            query = {"sort": "id:asc", "limit": PAGE, "offset": len(rows)}
            if group == "spool":
                query["allow_archived"] = "true"
            page, header, length = _download(7912, f"/api/v1/{group}?{urlencode(query)}")
            size += length
            count = int(header or "-1")
            if size > MAX_CAPTURE_BYTES or not 0 <= count <= MAX_ROWS:
                raise MigrationError("Inventory exceeds the migration limits or has no reliable record count.")
            if total is not None and count != total:
                raise MigrationError("Inventory changed during capture.")
            total = count
            remaining = total - len(rows)
            if not isinstance(page, list) or len(page) > min(PAGE, remaining) or (remaining and not page):
                raise MigrationError("Spoolman returned an incomplete inventory page.")
            for row in page:
                key = row.get("id") if isinstance(row, dict) else None
                if type(key) is not int or key <= previous:
                    raise MigrationError("Spoolman returned duplicate or out-of-order inventory IDs.")
                previous = key
            rows.extend(page)
        snapshot[group + "s"] = rows
    return snapshot


def _systemctl(*args: str) -> str:
    proc = subprocess.run(["systemctl", *args], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=90)
    if proc.returncode:
        raise MigrationError(f"systemctl {args[0]} did not complete. Check the Hub system log.")
    return proc.stdout.strip()


def _source_pid():
    pid = int(_systemctl("show", "--property=MainPID", "--value", SOURCE_UNIT))
    if not pid:
        raise MigrationError("The managed local Spoolman service is not running.")
    return pid


def _owns_source(pid: int, source_stat) -> None:
    for fd in Path(f"/proc/{pid}/fd").iterdir():
        try:
            opened = fd.stat()
        except FileNotFoundError:
            continue
        if os.path.samestat(source_stat, opened):
            return
    raise MigrationError("Could not verify that the running Spoolman uses the managed SQLite file.")


def _wait_native() -> None:
    for _ in range(20):
        try:
            result, _, _ = _download(7913, "/api/v1/info")
            if isinstance(result, dict) and result.get("name") == "Spoolwarden inventory":
                return
        except (OSError, ValueError, http.client.HTTPException, MigrationError):
            pass
        time.sleep(1)
    raise MigrationError("The new native inventory service did not pass its health check.")


def _candidate(raw: dict, cfg: dict) -> dict:
    state = modules.module_map(modules.enabled(cfg) - {"spoolman"}, raw)
    result = {**raw, "modules": state, "inventory_backend": "native", "spoolman_url": NATIVE_URL}
    modules.validate({**cfg, **result})
    return result


def _stage(path: Path, snapshot: dict) -> None:
    parent = path.parent
    parent.mkdir(mode=0o700, exist_ok=True)
    if parent.is_symlink():
        raise MigrationError("The native data directory is a symbolic link.")
    # Pin the directory. Stage outside the service user's writable directory.
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with tempfile.TemporaryDirectory(prefix=".native-import-", dir=parent.parent) as temp:
            staged = Path(temp) / "inventory.db"
            with closing(sqlite3.connect(staged)) as db:
                import_inventory(db, **snapshot)
                verify_import(db, **snapshot)
            uid, gid = _service_ids()
            staged.chmod(0o600)
            os.chown(staged, uid, gid)
            with staged.open("rb") as file:
                os.fsync(file.fileno())
            os.link(staged, path.name, dst_dir_fd=fd, follow_symlinks=False)
        os.fchown(fd, uid, gid)
        os.fchmod(fd, 0o700)
        os.fsync(fd)
    finally:
        os.close(fd)


def _service_ids() -> tuple[int, int]:
    import grp
    import pwd

    return pwd.getpwnam(USER).pw_uid, grp.getgrnam(USER).gr_gid


def _check_target(target: Path) -> None:
    if target.parent.is_symlink() or any(os.path.lexists(str(target) + end)
                                         for end in ("", "-wal", "-shm", "-journal")):
        raise MigrationError("Native inventory data already exists. Preserve and reconcile it before trying again.")
    if _systemctl("show", "--property=ActiveState", "--value", NATIVE_UNIT) not in ("inactive", "failed"):
        raise MigrationError("Stop the existing native inventory service before migrating.")


def _rollback(raw: dict, units: list[str], *, saved: bool, paused: bool, native: bool) -> None:
    # Never restart the old writer until its configuration is authoritative again.
    if saved:
        config.save(raw)
    if native:
        _systemctl("disable", "--now", NATIVE_UNIT)
    if paused:
        _systemctl("enable", SOURCE_UNIT)
        _systemctl("start", SOURCE_UNIT, *units)


def _cutover(raw: dict, candidate: dict, target: Path, snapshot: dict, units: list[str], step,
             release_gate) -> None:
    step("Importing and verifying native inventory")
    apply.execute([apply.Action("user", USER), apply.Action("install_unit", NATIVE_UNIT),
                   apply.Action("daemon_reload")])
    _stage(target, snapshot)
    native = paused = saved = committed = False
    try:
        step("Checking the native service")
        native = True
        _systemctl("enable", "--now", NATIVE_UNIT)
        _wait_native()
        if config.load_raw() != raw:
            raise MigrationError("Hub settings changed during migration. No cutover was made.")
        step("Switching the Hub to native inventory")
        paused = True
        _systemctl("stop", *units)
        _systemctl("disable", "--now", SOURCE_UNIT)
        release_gate()
        saved = True  # config.save can change JSON before failing to write XML.
        config.save(candidate)
        # Do not roll back once the new writer may have accepted a write.
        committed = True
        _systemctl("start", *units)
    except Exception:
        if committed:
            raise MigrationError("Native inventory was selected, but the Hub did not restart cleanly. "
                                 "Keep Spoolman stopped and check the Hub service log.") from None
        try:
            release_gate()
            _rollback(raw, units, saved=saved, paused=paused, native=native)
        except (OSError, ValueError, subprocess.SubprocessError, MigrationError) as exc:
            raise MigrationError("Automatic recovery did not finish. Keep inventory clients paused and "
                                 "check which backend is selected before starting services.") from exc
        print("The Hub still uses Spoolman. The staged native database was retained for inspection.", flush=True)
        raise


def migrate() -> None:
    if demo.is_on():
        raise MigrationError("Leave demo mode before migrating inventory.")
    raw, cfg = config.load_raw(), config.load()
    if not eligible(cfg) or not SOURCE_MARKER.is_file():
        raise MigrationError("Automatic migration requires the Hub-managed local Spoolman service.")
    if _systemctl("is-enabled", SOURCE_UNIT) != "enabled":
        raise MigrationError("The managed Spoolman service must be enabled for automatic recovery.")
    if "enterprise" in modules.enabled(cfg) and not backup.password_set():
        raise MigrationError("Set a backup password in Hub Settings before migrating Enterprise inventory.")
    source = backup.spoolman_db()
    target = native_db()
    _check_target(target)
    pin = _spoolman_pin(source)
    if pin is None or not stat.S_ISREG(pin.st_mode):
        raise MigrationError("The managed Spoolman SQLite file is unavailable.")
    candidate = _candidate(raw, cfg)
    units = [HUB] + ([WEB] if "web" in modules.enabled(cfg) else [])
    # Open the source through Spoolman before SQLite creates any journal sidecars.
    _download(7912, "/api/v1/info")
    step = steps.Steps(6).next
    step("Pausing inventory writes")
    with closing(sqlite3.connect(source.as_uri() + "?mode=rw", uri=True, timeout=5)) as gate:
        # A reserved SQLite lock blocks every writer, including direct LAN/API clients.
        # The existing API and online backup can still read the frozen committed state.
        gate.execute("BEGIN IMMEDIATE")
        if not os.path.samestat(pin, source.stat(follow_symlinks=False)):
            raise MigrationError("The Spoolman SQLite file changed before migration.")
        pid = _source_pid()
        step("Capturing vendors, filaments, and spools")
        snapshot = _capture()
        if _source_pid() != pid:
            raise MigrationError("Spoolman restarted during the inventory capture.")
        _owns_source(pid, pin)
        step("Saving a pre-migration Hub backup")
        saved_backup = backup.create(actor="inventory-migration")
        print(f"Pre-migration Hub backup: {saved_backup.name}", flush=True)
        _cutover(raw, candidate, target, snapshot, units, step, gate.close)
    print("Native inventory is active. The original Spoolman database was not deleted.", flush=True)
    print("Imported inventory records and custom values, not Spoolman settings or custom field definitions.", flush=True)
