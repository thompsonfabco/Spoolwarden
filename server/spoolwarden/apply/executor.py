"""Apply action executor and post-apply finish checks."""
from __future__ import annotations

import http.client
import contextlib
import functools
import ctypes.util
import importlib
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath
from typing import Callable

from .. import config, demo, envnames, firstrun, hostlayout, hubport, modules, pairing, remote, secret_input
from . import dpkg, packages
from ..core.constants import FileMode, Timeouts
from .egress import _enterprise_deps, _enterprise_egress_dropin, enterprise_pip_command
from .plan import LISTENER_SOURCE, Action, bound_actions, log_retired_store
from .station_sync import (
    _dropin_says,
    _remote_install,
    _remote_off,
    _remote_print,
    default_resolve,
    _remote_route,
    _station_pairing_owner,
    _station_voice,
)
from .systemd_units import (
    ALSA_CONTROLS,
    APT,
    DROPIN,
    ENTERPRISE_DB_DROPIN,
    ENTERPRISE_DB_REMOTE_DROPIN,
    ENTERPRISE_DB_UNITS,
    ENTERPRISE_KEY_DROPIN,
    ENTERPRISE_KEY_UNITS,
    OLD_UDEV_RULE,
    POSTGRES_CORE_DROPIN,
    SERVER_WAIT_NO_TERMINAL,
    SERVER_WAIT_TERMINAL,
    SLEEP_TARGETS,
    UDEV_RULE,
    WEB_UNIT,
    WRAPPER,
    _AGAIN,
    _HINTS,
    ApplyError,
    _Exec,
    _no_systemd,
    _read_text,
    _under,
    _write_enterprise_db_dropins,
    inventory_remote_dropins,
    _write_enterprise_key_dropins,
    _write_web_key_dropin,
    run_checked,
    write_avahi,
    write_hub_dropin,
    write_hub_open_dropin,
)

SNAKEOIL = ("/etc/ssl/certs/ssl-cert-snakeoil.pem", "/etc/ssl/private/ssl-cert-snakeoil.key")    # the system's certificate


def _tty() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def _is_tty() -> bool:
    pkg = sys.modules.get(__package__)
    fn = getattr(pkg, "_tty", _tty) if pkg is not None else _tty
    return fn()


def _guided() -> bool:
    """Guided Setup was chosen at the installer's first question: nothing else is asked, and the
    install ends with the address and the setup code. install.sh sets FK_GUIDED=1 for this one run (SPOOLWARDEN_GUIDED=1 is read first)."""
    return envnames.env_for_old("FK_GUIDED") == "1"


def _updating() -> bool:
    """A release is being put over an installed Hub, which never stops to ask: install.sh says so, and an update that
    was cut (or is at work) is recorded by the updater."""
    from .. import updates

    return envnames.env_for_old("FK_UPDATE") == "1" or updates.cut_short()


def _can_ask() -> bool:
    """Can a question be asked: a terminal, and not `--json`, which never asks."""
    from .. import output  # output does not import apply; imported here as cli's imports of apply are
    return _is_tty() and not output.json_mode()


def _http_ok(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=3) as r:
            return 200 <= r.status < 300
    except (OSError, ValueError, http.client.HTTPException):
        return False


class _DirectProbe(urllib.request.HTTPRedirectHandler):
    """A redirect does not establish that the local server answered the probe."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _https_local_ok(url: str) -> bool:
    return not https_local_refusal(url)


def https_local_refusal(url: str, *, timeout: float = 3) -> str:
    """"" when this host's own server answers the probe of `url`; else why it does not."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # the kit's own self-signed certificate, on localhost (curl -k today)
    client_cert = config.paths().etc / "enterprise" / "mtls_client.pem"
    if client_cert.is_file():
        client_key = config.paths().etc / "enterprise" / "mtls_client.key"
        try:
            ctx.load_cert_chain(
                certfile=str(client_cert),
                keyfile=str(client_key) if client_key.is_file() else None,
            )
        except (OSError, ssl.SSLError):
            pass
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _DirectProbe(),
                                         urllib.request.HTTPSHandler(context=ctx))
    try:
        with opener.open(url, timeout=timeout) as response:
            ok = response.status == 200 if url.endswith("/api/ready") else 200 <= response.status < 300
            return "" if ok else f"{url} answered {response.status}"
    except urllib.error.HTTPError as error:
        with error:
            try:
                why = json.load(error).get("reason", "")
            except (ValueError, AttributeError, OSError, http.client.HTTPException):    # the Hub stopped mid-body
                why = ""
        return f"{url} answered {error.code} {why}".rstrip()
    except (OSError, ValueError, http.client.HTTPException) as error:
        return f"{url} does not answer ({type(error).__name__})"


def _enable(ex: _Exec, unit: str) -> None:
    ex.cmd(["systemctl", "enable", unit])
    # restart, not start: an upgrade must run the new code, and a path unit must re-read its file
    ex.cmd(["systemctl", "start" if unit.endswith(".timer") else "restart", unit])


def _user(ex: _Exec, arg) -> None:
    name, groups = (arg, "") if isinstance(arg, str) else arg
    if not ex.dry and ex.probe(["id", "-u", name]):
        return
    cmd = ["useradd", "--system", "--user-group", "--no-create-home", "--home-dir", "/nonexistent",
           "--shell", "/usr/sbin/nologin"]
    if groups:
        cmd += ["--groups", groups]
    ex.cmd(cmd + [name])


def _inventory_access(ex: _Exec, unit: str, *, on: bool = True) -> None:
    """For the native inventory's own unit: before it runs, give its account the search in the settings folder that
    the database mode asks for (only while the database holds the data or is being moved to, D657), and take it back
    when the unit is switched off (inventory_access, D642). Other units: nothing."""
    from .. import datastore_mode, inventory_access
    from ..inventory_backends import NATIVE_UNIT
    if unit != NATIVE_UNIT or ex.dry:
        return
    etc = _under(ex.root, str(config.paths().etc))
    if on:
        inventory_access.follow(etc, datastore_mode.read_mode(_under(ex.root, str(datastore_mode.record_path()))).mode)
    else:
        inventory_access.revoke(etc)


NATIVE_PYTHON = "/opt/filament-kit/venv/bin/python"  # the program the inventory unit runs
NATIVE_USER = "spoolwarden-inventory"  # the inventory service's user
ROOT_UID = 0  # the owner a lock made by a root-run migration has


def _native_ids() -> tuple[int, int]:
    """The inventory service user's uid and gid."""
    import grp
    import pwd

    return pwd.getpwnam(NATIVE_USER).pw_uid, grp.getgrnam(NATIVE_USER).gr_gid


def _repair_locks(ex: _Exec, folder: str) -> None:
    """Give the service user any admission lock in its state folder that root owns, so the service can take it (F-06).
    The folder is the service's, so each lock is opened without following a link and only as a regular file with one
    name (safe_fs), checked on the descriptor, and handed over by that descriptor: a swapped-in link or a hard link to
    a file of root's is refused, never chowned, and said in one line. A dry run only names the locks it would hand over."""
    from .. import safe_fs

    here = _under(ex.root, folder)
    if not here.is_dir() or not safe_fs.supported():
        return
    dfd = safe_fs.open_dir_of(here)
    try:
        for name in sorted(os.listdir(here)):
            if not name.endswith(".admission-lock"):
                continue
            try:
                fd = safe_fs.open_file(dfd, name, os.O_RDONLY, where=here / name)
            except FileNotFoundError:
                continue  # gone since the listing
            except (OSError, safe_fs.Refused):
                print(f"{folder}/{name} was left as it is: it is a link, an extra name or not a plain file. "
                      f"Fix: remove it, then run sudo spoolwarden modules apply again.")
                continue
            try:
                if os.fstat(fd).st_uid != ROOT_UID:
                    continue
                if ex.dry:
                    print(f"would give the root-owned admission lock {folder}/{name} to {NATIVE_USER}")
                else:
                    os.fchown(fd, *_native_ids())
            finally:
                os.close(fd)
    finally:
        os.close(dfd)


def _native_init(ex: _Exec, db: str, *, meta: bool = False) -> None:
    """Make the empty store (or, with `meta`, the empty meta file) when the file is not there yet, as the service user.
    Idempotent: an existing file is never opened or changed, and no inventory lease is taken (the 0.7.x updater holds
    it during the install, plan 2.3)."""
    folder = str(PurePosixPath(db).parent)  # the service's state folder (its unit's StateDirectory)
    from .. import datastore_mode
    store, meta_file = (f"{folder}/inventory.db", db) if meta else (db, f"{folder}/inventory-meta.db")

    def guard_native() -> None:
        if not ex.dry:  # the child receives both paths, whichever file is being initialized
            datastore_mode.guard_store("I01", _under(ex.root, store), backend="sqlite")
            datastore_mode.guard_store("I02", _under(ex.root, meta_file), backend="sqlite")

    guard_native()
    if not meta:
        _repair_locks(ex, folder)
        guard_native()
    if _under(ex.root, db).exists():
        return
    if not ex.dry:
        _under(ex.root, folder).mkdir(parents=True, exist_ok=True)
    guard_native()
    ex.cmd(["chown", f"{NATIVE_USER}:{NATIVE_USER}", folder])
    guard_native()
    ex.cmd(["chmod", "0700", folder])
    guard_native()
    ex.cmd(["runuser", "-u", NATIVE_USER, "--", NATIVE_PYTHON, "-I", "-m", "spoolwarden.native_inventory_service",
            "--init-empty", "--db", store, "--meta", meta_file])


def _retire_spoolman(ex: _Exec) -> None:
    """Remove the Spoolman program and unit this kit installed (the marker is the proof, as in uninstall.sh), after
    the migration. Its data folder /var/lib/spoolman stays (D16); a Spoolman without the marker is someone else's."""
    unit = _under(ex.root, "/etc/systemd/system/spoolman.service")
    opt = _under(ex.root, "/opt/spoolman")
    if not unit.exists() and not opt.exists():
        return
    if not (opt / ".fk-installed").is_file():
        print("Retained the independently installed Spoolman service.")
        return
    if unit.exists():
        ex.ok(["systemctl", "disable", "--now", "spoolman.service"])
    if ex.dry:
        print("would remove the Spoolman program and unit; /var/lib/spoolman stays")
        return
    for path in (unit, _under(ex.root, "/etc/systemd/system/spoolman.service.d")):
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
    for path in ("/opt/spoolman", "/opt/spoolman.new", "/opt/spoolman.old"):
        shutil.rmtree(_under(ex.root, path), ignore_errors=True)
    ex.cmd(["systemctl", "daemon-reload"])
    print("Removed the Spoolman program and its unit; its data in /var/lib/spoolman stays.")


def _alsa_unmute(ex: _Exec) -> None:
    # From filament-ops station_setup.sh: analog outputs start muted on a fresh install; unmute them at
    # 80% and keep that across reboots (the scan beep). Failures are ignored.
    try:
        cards = _under(ex.root, "/proc/asound/cards").read_text(encoding="utf-8")
    except OSError:
        cards = ""
    for card in re.findall(r"^ *([0-9]+) \[", cards, re.M):
        for ctl in ALSA_CONTROLS:
            ex.ok(["amixer", "-q", "-c", card, "sset", ctl, "80%", "unmute"])
    ex.ok(["alsactl", "store"])


def _wait_http(ex: _Exec, url: str) -> None:
    if ex.dry:
        print(f"would wait for {url}")
        return
    print(f"\n==> Waiting for {url}")
    for _ in range(90):
        if _http_ok(url):
            return
        time.sleep(2)
    raise ApplyError(f"{url} did not answer")


def _raw_config() -> dict:
    """The saved settings, without defaults. In the database `moved_store.Unreachable` stops the apply: an outage is
    never "no name yet"."""
    return config.load_raw()


def _ask(prompt: str) -> str:
    from .. import output
    with output.shown():            # a question is seen even where --quiet drops the results
        print(prompt, end="", flush=True)
    return (sys.stdin.readline() or "").rstrip("\r\n")


def _save_server_name(name: str) -> None:
    with config.editing():
        cfg = config.load()
        cfg["server_name"] = name
        config.save(cfg)


def _server_setup(ex: _Exec, arg: str) -> None:
    """install.sh steps 5-6: first-run questions, key, certificate, avahi file."""
    from .. import cli  # cli imports apply; import here, not at module load
    etc = config.paths().etc
    if "server_name" not in _raw_config() and (not _can_ask() or _guided()):
        # nobody to ask (or Guided Setup: the page asks): keep the default, so a later apply at a keyboard asks no first-run questions
        _save_server_name(socket.gethostname())
    elif "server_name" not in _raw_config():
        from .. import output
        with output.shown():        # the context of the questions below
            print("\n==> First-time setup")
        default_name = socket.gethostname()
        name = _ask(f"Display name shown in the phone app (any text) [{default_name}]: ").strip()
        cfg = config.load()
        cfg["server_name"] = name or default_name
        firstrun.mark("name")           # the Getting started list: asked here, so it is done
        storage_answer = _ask("Use the default storage locations? [Y/n]: ").strip()[:1]
        firstrun.mark("storage")
        if storage_answer in ("n", "N"):
            with output.shown():        # the context of the screen below
                print("Make your changes, then q to go back.")
            cli._storage_menu(cfg)
        _save_server_name(name or default_name)     # the settings as they are after the questions

    key_file = etc / cli.KEY_FILE
    if arg == "key" and _can_ask() and not _guided() and not _updating():
        _ask_label_reader_key(key_file)
    for f in (etc / "config.json", etc / "config.xml"):
        if f.exists():
            _own_by_table(ex, f)
    _own_label_reader_key(ex, key_file)
    enterprise_dir = etc / "enterprise"
    if enterprise_dir.exists():
        _own_by_table(ex, enterprise_dir)
        for p in sorted(enterprise_dir.rglob("*")):
            if p.is_dir() or p.is_file():
                _own_by_table(ex, p)

    _make_demo_lock(ex, etc)

    # the setup page's code (setup_code.py): made once, shown at the end (finish) and by `setup-code`
    from .. import setup_code
    setup_code.ensure()

    # certificate: created once, never replaced
    print("\n==> Server certificate")
    if cli.cmd_cert() != 0:
        raise ApplyError("certificate not created")
    cert, key_pem = etc / "cert.pem", etc / "key.pem"
    if cert.exists():
        _own_by_table(ex, cert)
        _own_by_table(ex, key_pem)

    port = int(config.load()["port"])
    pkg = sys.modules.get(__package__) if __package__ else None
    (getattr(pkg, "write_hub_dropin", None) or write_hub_dropin)(ex, port)
    (getattr(pkg, "write_hub_open_dropin", None) or write_hub_open_dropin)(ex)
    (getattr(pkg, "write_avahi", None) or write_avahi)(ex, port)


def _ask_label_reader_key(key_file: Path) -> None:
    """Ask for the Anthropic key when the key file is empty or missing (HOME, LEGACY_SPLIT). In ENTERPRISE_PG the key is a
    sealed row (S08), set through `sudo spoolwarden config`: no file is guarded or looked at and nothing is asked.
    `context._key_in_database()` is the file's guard in the file modes."""
    from ..cli import context
    if context._key_in_database():
        return
    try:
        missing = key_file.stat().st_size == 0
    except FileNotFoundError:
        missing = True
    if not missing:
        return
    key = secret_input.ask("Anthropic API key (shown as *, Enter to skip): ").strip()
    context._key_in_database()      # asked again after the wait: a seal made meanwhile refuses the file
    if key:
        from .. import cli  # cli imports apply; import here, not at module load
        cli.write_key(key)
        print("Key saved.")
    else:
        print("No key entered. Add it later with: sudo spoolwarden config  (Label Reader)")
    del key


def _own_label_reader_key(ex: _Exec, key_file: Path) -> None:
    """The key file's owner and mode by the table, in HOME and LEGACY_SPLIT only: in ENTERPRISE_PG the key is a row."""
    from .. import datastore_mode
    from ..cli import context
    if context._key_in_database():
        return
    if key_file.exists():
        datastore_mode.guard_store("S08", key_file)
        _own_by_table(ex, key_file)


def _make_demo_lock(ex: _Exec, etc: Path) -> None:
    """The demo's lock in the settings folder (root:filament-kit 0640: the Hub flocks it read-only; X-a-06)."""
    from .. import demo, safe_fs
    path = etc / demo.LOCK_FILE
    if ex.dry:
        print(f"would make {path}")
        return
    if not safe_fs.is_file(path):
        demo._open_demo_lock(path).close()
    _own_by_table(ex, path)


def _own_by_table(ex: _Exec, path: Path) -> None:
    """Give a settings file or folder the owner, group and mode perms.TABLE has for it (root-only files stay root's:
    F-114), through descriptors from the settings folder (perms.fix: never a link or a hard link). A name the table does
    not have is left as it is, and said."""
    from .. import perms
    perm = perms.lookup(perms.key_of(path))
    if perm is None:
        print(f"note: {path} is not in the owner and mode table; left as it is")
        return
    if ex.dry:
        print(f"would set {perm.owner}:{perm.group} {perm.mode:o} {path}")
        return
    if os.name != "posix":
        return  # owners, groups and POSIX modes do not exist here (a dev or test run on Windows); the kit installs on Linux
    try:
        perms.fix(path)
    except OSError as e:
        raise ApplyError(f"cannot set the owner and mode of {path} ({e.strerror or e})") from None


def _fw_build_of(raw: bytes) -> int | None:
    """The build number in the bytes of a reader firmware manifest, or None when they are not one."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    build = data.get("build") if isinstance(data, dict) else None
    return build if isinstance(build, int) and not isinstance(build, bool) and build > 0 else None


def _fw_build(path: Path) -> int | None:
    """The build number in the manifest at `path` (a folder root owns), or None when it is missing or not one."""
    try:
        return _fw_build_of(path.read_bytes())
    except OSError:
        return None


def _reader_fw(ex: _Exec) -> None:
    """Stage the signed Printer Station firmware a release ships (resources/reader: firmware.bin and its manifest.json)
    in the Hub's reader-fw folder, which the Hub serves to the readers. A release without the pair stages nothing; a
    build in the folder that is the same or newer (one the owner published) stays. The Hub's own user can write the
    state folder, so as root the folder is opened without following a link and the files are made, set and renamed
    through that open folder (safe_fs): a link in the way is refused, never followed. OSError when it is refused."""
    from .. import safe_fs
    src = config.paths().opt / "resources" / "reader"
    dest = config.paths().state / "reader-fw"
    shipped = _fw_build(src / "manifest.json")
    if shipped is None or not (src / "firmware.bin").is_file():
        return
    if ex.dry or not safe_fs.supported():        # nothing is written, or no descriptors to work through (Windows tests)
        return _reader_fw_plain(ex, src, dest, shipped)
    dfd = safe_fs.open_dir_of(dest, create=True)
    try:
        try:
            with os.fdopen(safe_fs.open_file(dfd, "manifest.json", os.O_RDONLY), "rb") as fh:
                raw = fh.read(65536)
        except FileNotFoundError:
            raw = b""
        except safe_fs.Refused:
            raw = b""                            # a link there is replaced by the rename below, or refused by it
        have = _fw_build_of(raw)
        if have is not None and have >= shipped:
            return
        print("\n==> The readers' firmware")
        root = os.geteuid() == 0 if hasattr(os, "geteuid") else False
        gid = None
        if root:
            import grp
            gid = grp.getgrnam(hostlayout.HUB_GROUP).gr_gid
        rfd = safe_fs.reopen_dir(dfd, dest)          # the walk's descriptor is search-only: owner and mode need a real one
        try:
            if root:
                os.fchown(rfd, 0, gid)
            os.fchmod(rfd, 0o750)
        finally:
            os.close(rfd)
        for name in ("firmware.bin", "manifest.json"):        # the manifest last: a reader never sees it before its image
            tmp = f"{name}.{os.urandom(6).hex()}.tmp"
            fd = safe_fs.open_file(dfd, tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, where=dest / tmp)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write((src / name).read_bytes())
                    fh.flush()
                    os.fchmod(fh.fileno(), 0o640)
                    if root:
                        os.fchown(fh.fileno(), 0, gid)
                safe_fs.replace(dfd, tmp, name, where=dest / name)
            except BaseException:
                try:
                    os.unlink(tmp, dir_fd=dfd)
                except OSError:
                    pass
                raise
        print(f"staged reader firmware build {shipped}")
    finally:
        os.close(dfd)


def _reader_fw_plain(ex: _Exec, src: Path, dest: Path, shipped: int) -> None:
    """`_reader_fw` where directory descriptors do not exist (the tests on Windows): by name, owner and mode as is."""
    have = _fw_build(dest / "manifest.json")
    if have is not None and have >= shipped:
        return
    print("\n==> The readers' firmware")
    if ex.dry:
        print(f"would stage reader firmware build {shipped} in {dest}")
        return
    dest.mkdir(parents=True, exist_ok=True)
    for name in ("firmware.bin", "manifest.json"):
        part = dest / (name + ".tmp")
        part.write_bytes((src / name).read_bytes())
        os.replace(part, dest / name)
    print(f"staged reader firmware build {shipped}")


def _web_state(ex: _Exec) -> None:
    """The web unit as its own user: stop it, copy its files to its folder (once), the shared files, its kit
    token, its ACLs (web_access.py). Before the unit is (re)started with the new user."""
    from .. import datastore_mode, web_access
    print("\n==> The web unit's own user and files")
    if ex.dry:
        print(f"would copy the web unit's files to {config.paths().web} and grant {config.WEB_USER} its files")
        return
    try:
        import pwd
        web = pwd.getpwnam(config.WEB_USER)
    except (ImportError, KeyError):
        raise ApplyError(f"the user {config.WEB_USER} does not exist (the user step makes it)") from None
    from .. import moved_store
    if moved_store.in_database("C17"):
        _web_state_database(web)
        return
    web_access.guard_migration()
    state = config.paths().state
    state.mkdir(parents=True, exist_ok=True)
    kit = os.stat(state)
    web_access.guard_migration()
    ex.ok(["systemctl", "stop", WEB_UNIT])          # it must not write the old place while its files are copied
    copied = web_access.migrate(web.pw_uid, web.pw_gid)
    if copied:
        print(f"copied to {config.paths().web} (the originals stay for a rollback): {', '.join(copied)}")
    web_access.shared_files(kit.st_uid, kit.st_gid)
    try:
        web_access.mark_web_device()              # a pairing from before roles: the web-only routes serve it
        web_access.pair(web.pw_uid, web.pw_gid)
    except Exception as e:  # noqa: BLE001 - the web unit says how to pair later; the rest of the apply goes on
        refused = datastore_mode.refusal_from(e)
        if refused is not None:
            raise refused
        print(f"the web unit could not be paired with the kit server now ({type(e).__name__}); "
              "the next `sudo spoolwarden modules apply` tries again")
    web_access.grant(web.pw_uid, kit.st_uid)


def _web_state_database(web) -> None:
    """web_state in ENTERPRISE_PG (root): the web unit's stores are rows (C17 reader tokens, its pairing C13, its sealed
    keys), read through its own database role (pg_ident maps its user to web_r; the cluster step writes that map). No
    store file is copied, guarded or re-owned and the unit is not stopped. What is left: its own folder, the lock files,
    its pairing (helper_w on devices.paired_device) and its read grants on the settings and database.xml."""
    from .. import datastore_mode, nofollow, web_access
    p = config.paths()
    p.web.mkdir(parents=True, exist_ok=True)
    wfd = nofollow.open_dir(p.web)
    try:
        os.fchown(wfd, web.pw_uid, web.pw_gid)
        os.fchmod(wfd, 0o750)
    finally:
        os.close(wfd)
    p.state.mkdir(parents=True, exist_ok=True)
    kit = os.stat(p.state)
    web_access.shared_files(kit.st_uid, kit.st_gid)
    try:
        web_access.mark_web_device()
        web_access.pair(web.pw_uid, web.pw_gid)
    except Exception as e:  # noqa: BLE001 - as in _web_state: pairing later is said; a refusal or database error stops
        refused = datastore_mode.refusal_from(e)
        if refused is not None:
            raise refused
        if isinstance(e, OSError):
            raise           # moved_store.Unreachable: the database did not answer; never read as "paired"
        print(f"the web unit could not be paired with the Hub server now ({type(e).__name__}); "
              "the next `sudo spoolwarden modules apply` tries again")
    web_access.grant(web.pw_uid, kit.st_uid)


def enterprise_was_on(root: Path = Path("/")) -> bool:
    """Whether the last apply left Enterprise on. Its database drop-ins are written while it is on and removed by the
    apply that turns it off, after the events are carried; so with the module off they mark that one apply."""
    return any(_under(root, tmpl.format(unit=unit)).exists()
               for unit in ENTERPRISE_DB_UNITS for tmpl in (ENTERPRISE_DB_DROPIN, ENTERPRISE_DB_REMOTE_DROPIN))


SWITCH_OFF_MARK = "switch-off-unfinished"    # beside database.xml from a switch off's first step to its last


def _switch_off_mark(root: Path) -> Path:
    from ..enterprise.store import cluster
    return _under(root, str(cluster.database_xml_path().with_name(SWITCH_OFF_MARK)))


def switch_off_unfinished(root: Path = Path("/")) -> bool:
    """Whether a switch off began and did not reach its end, also after the drop-ins went. False when not to be seen."""
    try:
        return _switch_off_mark(root).exists()
    except OSError:
        return False


def _enterprise_db_prep(ex: _Exec) -> None:
    """Prepare /etc/postgresql-common/createcluster.d/50-spoolwarden.conf before apt installs PostgreSQL (§7.2#1)."""
    from ..enterprise.store import cluster
    if ex.dry:
        print("would prepare /etc/postgresql-common/createcluster.d/50-spoolwarden.conf")
        return
    try:
        ex.pg_prep = cluster.snapshot_preexisting_pg(run=ex._run, root=ex.root)
        cluster.ensure_createcluster_conf(root=ex.root, run=ex._run)
    except cluster.ClusterError as e:
        raise ApplyError(str(e)) from e


def _regrant_web_access() -> None:
    """Re-grant web_access ACLs when the web user exists (e.g. after database.xml is written)."""
    try:
        import pwd

        web = pwd.getpwnam(config.WEB_USER)
    except (ImportError, KeyError):
        return
    from .. import web_access

    state = config.paths().state
    try:
        kit_uid = os.stat(state).st_uid if state.exists() else (config.uid_of(config.KIT_USER) or 0)
    except OSError:
        kit_uid = config.uid_of(config.KIT_USER) or 0
    web_access.grant(web.pw_uid, kit_uid)


def _remake_empty_certificate(ex: _Exec) -> None:
    """The system's self-made certificate, which a new cluster uses, left empty by a cut: the system's own tool makes
    it again. A certificate with content is left alone."""
    files = [_under(ex.root, f) for f in SNAKEOIL]
    if any(f.is_file() and f.stat().st_size == 0 for f in files):
        print("The system's snake-oil certificate is empty: making it new.")
        ex.cmd(["make-ssl-cert", "generate-default-snakeoil", "--force-overwrite"])


def _relay_emptied_packages(ex: _Exec) -> None:
    """PostgreSQL package files left empty by a cut: apt lays those packages again. Settings files are kept."""
    from ..enterprise.store import cluster
    emptied = cluster.emptied_packages(root=ex.root)
    if emptied:
        print(f"Empty PostgreSQL package files: installing again: {', '.join(emptied)}")
        dpkg.finish_cut(ex)
        ex.cmd([*APT, "install", "--reinstall", "-y", "-q", *emptied])
        _write_out_system(ex)


def _write_out_system(ex: _Exec) -> None:
    """What a package install put down is written out at once, so that a cut after it leaves fewer files empty."""
    from .. import safe_fs
    if ex.dry:
        return
    safe_fs.flush_filesystems([_under(ex.root, folder) for folder in ("/usr", "/etc", "/var/lib")])


def _write_out_hub_packages(ex: _Exec) -> None:
    """What pip put into the Hub's own program is written out before the database record can change: a cut just after
    the switch otherwise leaves the database client's files empty. A failure is told and the run goes on."""
    from .. import safe_fs
    if ex.dry:
        return
    try:
        safe_fs.flush_filesystems([_under(ex.root, hostlayout.OPT_DIR)])
    except OSError as e:
        print(f"warning: the installed packages could not be written out to the disk ({e}); check df -h and "
              "journalctl -k")


def _enterprise_db(ex: _Exec, state: str | bool, *, resolve: Callable[[str], list[str]] = default_resolve,
                   after_recompute: list[Callable[[], None]] | None = None) -> None:
    """Provision/migrate/import Enterprise PostgreSQL on enable, or carry events, stop cluster & clean drop-ins on disable."""
    from ..enterprise.store import cluster, event_import, trail_word

    on = state == "on" or state is True
    if ex.dry:
        print("would set up the Enterprise PostgreSQL database and drop-ins" if on
              else "would stop the Enterprise PostgreSQL cluster (not at boot either), carry event IDs and remove "
                   "DB/key drop-ins")
        return

    from .. import datastore_mode

    # A plan can outlive the mode it was prepared in. Recheck under the transition lock.
    current = datastore_mode.read_mode(_under(ex.root, str(datastore_mode.record_path())))
    if not on:
        if current.mode == datastore_mode.ENTERPRISE_PG:
            print("Warning: PostgreSQL remains the active database. Use the uninstall flow to turn Enterprise off "
                  "after the move to PostgreSQL.")
            return
        if modules.enterprise_disable_blocked(current):
            raise current.refusal()
        # only the apply that turns Enterprise off carries the events: a later apply with the module still off leaves
        # the file store's chain head as it is. The drop-ins mark that apply, or the database does: a switch on cut
        # before it wrote them left the trail open. The database is asked only after a switch on that left its mark
        was_on = enterprise_was_on(ex.root)
        has_db_xml = cluster.database_xml_path().is_file()
        info = cluster.cluster_info(root=ex.root, run=ex._run)
        from ..enterprise.store import audit_spool
        split = current.mode == datastore_mode.LEGACY_SPLIT    # the event files take over from the database
        database = has_db_xml or info is not None    # there is one to carry from
        try:
            carrying = database and (was_on or cluster.switch_on_mark().is_file() and cluster.trail_left_open())
            if was_on or carrying:
                ex.write(str(cluster.database_xml_path().with_name(SWITCH_OFF_MARK)), b"", int(FileMode.PUBLIC_FILE))
            if carrying:
                cluster.carry_events_to_files()
                if split:
                    audit_spool.drain_to_files()    # before any writer goes to the files: the waiting events first
        except cluster.ClusterError as e:
            raise ApplyError(str(e)) from e
        _write_enterprise_db_dropins(ex, on=False)    # from here every writer's events go to the files
        if split:
            audit_spool.drain_to_files()    # spooled since the first pass, or left by an apply that was cut
        if info is not None:
            ex.ok(["systemctl", "disable", "--now", cluster.cluster_unit(info.major)])
        _write_enterprise_key_dropins(ex, False)
        _write_web_key_dropin(ex, False)
        if info is not None:
            # an `auto` cluster starts with postgresql.service at boot; `manual` keeps the kept cluster down. The
            # folder is postgres's: a refused or failed write is a warning, and the rest of the apply goes on
            try:
                cluster.set_start_conf(info.major, "manual", root=ex.root)
            except OSError as e:
                print(f"warning: {cluster.start_conf_path(info.major, root=ex.root)} was not set to manual, so the "
                      f"Enterprise cluster may still start at boot ({type(e).__name__}: {e}); make it a plain file "
                      f"and {_AGAIN}")
        cluster.switch_on_mark().unlink(missing_ok=True)
        _switch_off_mark(ex.root).unlink(missing_ok=True)
        return

    print("\n==> Enterprise database")
    _ensure_service_spool_parent()
    _ensure_root_audit_spool()
    # off to on: the drop-ins below are written only by this action and removed only by the off one
    was_off = _enterprise_db_was_off(ex)
    migration = {}
    if current.mode == datastore_mode.ENTERPRISE_PG:
        log_retired_store("import_from_files")
        migration["import_events"] = False
    try:
        db_cfg = cluster.read_database_config()
        if db_cfg is not None and db_cfg.get("mode") == "remote":
            from ..enterprise.store import remote as store_remote
            eff_cfg = dict(db_cfg)
            if not eff_cfg.get("hostaddr") and eff_cfg.get("host"):
                addrs = resolve(str(eff_cfg["host"]))
                if not addrs:
                    raise ApplyError(f"cannot resolve remote PostgreSQL host {eff_cfg['host']!r}")
                eff_cfg["hostaddr"] = addrs[0]
            remote_dropins = store_remote.render_remote_dropins(eff_cfg)
            render_check = getattr(store_remote, "render_check_remote_dropin", None)    # absent in test doubles
            if render_check is not None:
                remote_dropins = {**remote_dropins, **render_check(eff_cfg)}
            remote_dropins = {**remote_dropins, **inventory_remote_dropins(ex, eff_cfg)}
            _server_ca(db_cfg)     # before the first connection: every one trusts this copy
            cluster.migrate_and_import_events(db_cfg=eff_cfg, end_sessions=was_off,
                                              run_self_check=after_recompute is None, **migration)
            dropins = dict(local=False, remote_dropins=remote_dropins)
        else:
            from ..enterprise.store import server_ca
            server_ca.remove()
            _relay_emptied_packages(ex)      # before the cluster is made with their programs
            _remake_empty_certificate(ex)    # before the cluster is made: it uses the system's own certificate
            ask = functools.partial(_refuse_over_a_restore, was_off) if current.mode in datastore_mode.FILE_MODES else None
            info, _changed = cluster.provision_local_cluster(
                root=ex.root,
                run=ex._run,
                preexisting_packages=ex.pg_prep.get("preexisting_packages", ()),
                preexisting_main_clusters=ex.pg_prep.get("preexisting_main_clusters"),   # None: prep did not run, no drop
                before_bootstrap=ask,
            )
            cluster.migrate_and_import_events(end_sessions=was_off, run_self_check=after_recompute is None,
                                              **migration)
            dropins = dict(major=info.major, local=True)
        trail_word.unmark_stopped()

        deferred = after_recompute is not None

        def finish_enable() -> None:
            try:
                if deferred:
                    cluster.check_helper_health()
                _write_enterprise_db_dropins(ex, on=True, **dropins)
                _regrant_web_access()
            except RuntimeError as e:
                raise ApplyError(str(e)) from e

        # The first enable still says HOME until the record follows database.xml. Keep the
        # helper guarded and publish the drop-ins only after its connection has succeeded.
        if after_recompute is None:
            finish_enable()
        else:
            after_recompute.append(finish_enable)
    except ApplyError:
        raise
    except event_import.SwitchOnStopped as e:
        if was_off:
            # no unit has the database's group yet: saved as on, every page would ask a database it cannot reach
            trail_word.mark_stopped()
            modules.save_enterprise(False)
            print("Enterprise is off again in the settings until the word is given. The Hub goes on as before.")
        raise ApplyError(str(e)) from e
    except RuntimeError as e:
        from ..enterprise.store.errors import role_refusal
        raise (database_failed(e) if role_refusal(e) else ApplyError(str(e))) from e
    except Exception as e:     # the driver's own errors: no answer, no password, a CA that is not trusted
        from ..enterprise.store.errors import translate_db_error
        if translate_db_error(e) is None:
            raise
        raise database_failed(e) from e


def _refuse_over_a_restore(was_off: bool) -> None:
    """A switch on from the files stops before the database is changed when a database restore left something in it, it
    holds a cutover row, or it cannot be asked. No hold is written: the Hub goes on with its files."""
    from ..enterprise.store.restore import situation
    why, command, again = situation.switch_on_stop()
    if not why:
        return
    if was_off:    # saved as on, every page would ask a database that was not set up
        modules.save_enterprise(False)
        why += ". Enterprise is off again in the settings"
        if again:
            why += " and the Hub goes on with its files"
            if command:    # what a restore left is found again at a start, now that database.xml says where to look
                why += " until it next starts, which holds it until that is done"
    stopped, then = (("Enterprise was not switched on", "switch Enterprise on again") if was_off else
                     ("The Enterprise database was not set up again", "run `sudo spoolwarden modules apply` again"))
    first = f"run `sudo spoolwarden {command}`" if command else "make PostgreSQL answer"
    error = ApplyError(f"{stopped} and nothing in its database was changed: {why}.",
                       fix=f"{first}, then {then}" if again else first)
    # a finished move this record does not show: no command needs a database.xml this run made, and it would hold the Hub
    error.drop_new_database_xml = not again
    if was_off and not again:    # once that file is removed, no command finds the row
        error.fix_once_dropped = ("there is nothing to run: the Hub is free again and goes on with its files. "
                                  "Keep that database")
    raise error


def database_failed(e: Exception) -> ApplyError:
    """What the database refused or did not do, with the one remedy for it; the installer says the same."""
    from ..enterprise.store import errors as store_errors, refused
    from ..locations_cli import text as say

    rights = store_errors.role_refusal(e)
    if rights:
        return ApplyError(f"{refused.what_of(str(rights))}.", fix=refused.fix_of(rights.check))
    return ApplyError(say("cli_ent_db_apply_failed", why=" ".join(str(e).split()).rstrip(".")),
                      fix=say("cli_ent_db_apply_failed_fix", command="spoolwarden"))


def _server_ca(db_cfg: dict | None) -> None:
    """A remote database's CA file, copied where every account that connects may read it (store/server_ca.py)."""
    if db_cfg is not None and db_cfg.get("mode") == "remote":
        from ..enterprise.store import server_ca
        server_ca.sync(str(db_cfg.get("sslrootcert") or ""))


def _ensure_service_spool_parent() -> None:
    """Provision the service-owned parent before either database setup can encounter an outage."""
    from .. import perms, safe_fs
    from ..enterprise.store import audit_spool

    if os.name == "nt":  # The Windows Hub has no Enterprise service installation.
        return
    spool = audit_spool.spool_dir("service")
    audit_spool.guard_spool_buffer("E10", spool)
    key = "state/enterprise"
    if not safe_fs.supported() or (safe_fs.really_root() and -1 in perms.ids(perms.get(key))):
        raise ApplyError("Cannot safely provision the Enterprise service folder. Check the service account.")
    try:
        directory = safe_fs.open_dir_of(spool.parent, create=True)
        try:
            fd = safe_fs.reopen_dir(directory, spool.parent)
            try:
                perms.apply(key, fd)
            finally:
                os.close(fd)
        finally:
            os.close(directory)
    except (OSError, safe_fs.Refused) as exc:
        raise ApplyError(f"Cannot provision the Enterprise service folder: {exc}") from exc


def _keep_service_spool_parent() -> None:
    """Every apply leaves the folder there, Enterprise or not: the first switch on from the page keeps its event in the
    spool under it, and neither the page's helper (read-only there) nor the server makes it."""
    from .. import datastore_mode
    try:
        _ensure_service_spool_parent()
    except (ApplyError, datastore_mode.DatastoreRefused) as e:
        print(f"warning: {e}")


def _ensure_root_audit_spool() -> None:
    """Root's audit spool folder (settings folder, enterprise/audit-spool) made before a unit needs it: the backup unit
    lists it writable with "-", which skips a folder that is not there when the unit starts, and its parent stays
    read-only there, so the spool could not make it then."""
    from ..enterprise.store import audit_spool
    try:
        audit_spool._ensure_spool_dir(audit_spool.spool_dir("root"))
    except OSError as e:
        print(f"warning: the Enterprise audit spool folder could not be made ({e})")


def _enterprise_db_was_off(ex: _Exec) -> bool:
    """Whether the Enterprise module is going from off to on: no unit has its Enterprise database drop-in, which
    the "on" action writes and the "off" action removes (a first enable counts as well)."""
    return not any(
        _under(ex.root, tmpl.format(unit=unit)).exists()
        for unit in ENTERPRISE_DB_UNITS
        for tmpl in (ENTERPRISE_DB_DROPIN, ENTERPRISE_DB_REMOTE_DROPIN)
    )


def _enterprise_key_mode(ex: _Exec) -> bool:
    """The master key where the switch puts it (I13): the credential with the units' drop-ins, or the key file
    without them. A credential is never left without its drop-ins, and a drop-in never names a missing credential
    (the unit would not start). A failure keeps the key where it was and says so. True when anything changed."""
    from ..enterprise import secrets_store
    if ex.dry:
        print("would put the enterprise master key where `enterprise key-mode` says")
        return False
    setting = secrets_store.key_mode_setting()
    mode = secrets_store.effective_key_mode(setting)
    if setting == "credential" and mode != "credential":
        print("warning: enterprise key-mode is credential, but this host's systemd cannot load encrypted credentials "
              f"(it needs systemd {secrets_store.CREDENTIAL_MIN_SYSTEMD} or later with systemd-creds); the key file "
              "stays")
    try:
        if mode == "credential":
            moved = secrets_store.use_credential()
        else:
            moved = secrets_store.use_key_file()
            moved = secrets_store.ensure_key_file() or moved
    except (secrets_store.SecretsError, OSError) as e:
        print(f"warning: the enterprise master key stays where it is ({e})")
        moved = False
    have = os.path.lexists(secrets_store.credential_path())
    changed = _write_enterprise_key_dropins(ex, have)
    try:
        moved = secrets_store.refresh_web_key() or moved
    except (secrets_store.SecretsError, OSError) as e:
        print(f"warning: the web unit's key was not written ({e})")
    changed = _write_web_key_dropin(ex, True) or changed
    if moved:
        print("Enterprise master key: " + ("an encrypted systemd credential (no key file is kept)" if have
                                           else f"the key file {secrets_store._master_key_path()}"))
    return moved or changed


def _require_key_or_none(ex: _Exec) -> None:
    """ApplyError when the master key is missing and would have to be made again."""
    from ..enterprise import secrets_store
    try:
        secrets_store.check_may_make_key(root=ex.root)
    except (secrets_store.SecretsError, OSError) as e:
        raise ApplyError(str(e)) from e


def require_key_before_change(*, run: Callable[[list[str]], None] = run_checked, root: Path = Path("/")) -> None:
    """`_require_key_or_none` before anything is changed: a database that cannot be asked only because the program has
    no client yet is asked with one in a folder of its own."""
    ex = _Exec(run, Path("."), Path(root))
    if ex.dry:
        return
    try:
        _require_key_or_none(ex)
    except ApplyError as e:
        if not isinstance(e.__cause__.__cause__, ImportError):
            raise
        with _client_of_its_own(ex):
            _require_key_or_none(ex)


@contextlib.contextmanager
def _client_of_its_own(ex: _Exec):
    """The database client in a temporary folder, on the import path while root asks and removed afterwards: nothing is
    added to the program. Only the system's libpq, where there is none, is installed ahead of everything else."""
    with tempfile.TemporaryDirectory(prefix="spoolwarden-client-") as folder:
        print("\n==> Fetching the database client to ask the database (into a folder of its own, removed afterwards)")
        if not ex.ok([*enterprise_pip_command(), "--no-cache-dir", "--target", folder]):
            raise ApplyError("the database client could not be fetched, so the database could not be asked whether a "
                             "master key was made before. Nothing was changed. See the messages above (the network?), "
                             "then run the command again")
        if ctypes.util.find_library("pq") is None:
            print("==> Installing the database client's system library (libpq5), ahead of every other step")
            dpkg.finish_cut(ex)
            ex.ok([*APT, "install", "-y", "-q", "libpq5"])
        sys.path.append(folder)      # last: what the program already has stays in use
        importlib.invalidate_caches()
        try:
            yield
        finally:
            sys.path.remove(folder)
            for name, module in list(sys.modules.items()):
                if str(getattr(module, "__file__", None) or "").startswith(folder + os.sep):
                    del sys.modules[name]
            importlib.invalidate_caches()


def _running(ex: _Exec, actions: list[Action]) -> list[str]:
    """The units this apply names, and the web app, that run now."""
    named = [a.arg for a in actions if a.kind in ("enable", "disable", "install_unit") and isinstance(a.arg, str)]
    return [u for u in dict.fromkeys([*named, WEB_UNIT]) if ex.probe(["systemctl", "is-active", "--quiet", u])]


def _start_again(ex: _Exec, units: list[str] | None = None) -> None:
    """After a refusal in the middle of an apply: what ran before it (or `units` of that) runs again."""
    units = ex.ran_before if units is None else units
    ex.ok(["systemctl", "daemon-reload"])
    for unit in units:
        if not ex.ok(["systemctl", "start", unit]):
            print(f"warning: {unit} ran before and did not start again: sudo systemctl start {unit}")
    if WEB_UNIT in units:
        ex.web_stopped = False


def _web_again(ex: _Exec) -> None:
    """After a failed apply: the web app that web_state stopped runs again, unless the record holds the Hub."""
    from .. import datastore_mode
    if not ex.web_stopped:
        return
    state = datastore_mode.read_mode(_under(ex.root, str(datastore_mode.record_path())))
    if state.ok and state.mode in (*datastore_mode.FILE_MODES, *datastore_mode.POSTGRES_ONLY):
        _start_again(ex, [WEB_UNIT])


def _save_enterprise_off(ex: _Exec, refused: ApplyError) -> None:
    """A switch on that the missing key stops is not left saved; Enterprise that was on before stays on."""
    from .. import datastore_mode
    try:
        if ("enterprise" not in modules.enabled(config.load()) or datastore_mode.postgres_bound()
                or not _enterprise_db_was_off(ex)):
            return
        modules.save_enterprise(False)
    except Exception as e:  # noqa: BLE001 - the refusal is what has to be said
        print(f"warning: Enterprise could not be saved as off ({type(e).__name__}: {e})")
        return
    print("Enterprise is saved as off.")
    refused.fix = "do what the message above says, then run `sudo spoolwarden features on enterprise`"


def refresh_enterprise_key_mode(*, run: Callable[[list[str]], None] = run_checked, root: Path = Path("/")) -> bool:
    """`enterprise key-mode` and `key-import`: the key where the switch puts it, systemd reloaded and the units that
    hold the key restarted, so every one has the same key. True when anything changed."""
    ex = _Exec(run, Path("."), Path(root))
    _require_key_or_none(ex)
    changed = _enterprise_key_mode(ex)
    try:
        ex.cmd(["systemctl", "daemon-reload"])
        # a server without the web feature has no web unit, and systemctl fails on a unit it does not know
        web = [WEB_UNIT] if _under(ex.root, f"/etc/systemd/system/{WEB_UNIT}").exists() else []
        ex.cmd(["systemctl", "try-restart", "filament-kit.service", *web])
    except (subprocess.CalledProcessError, OSError) as e:
        raise ApplyError(f"enterprise master key: {e}") from e
    return changed


def _datastore_record(ex: _Exec, recompute: bool) -> None:
    """The shared root function of the database mode (datastore_mode.establish), as an executor Action: skipped in
    a dry run and on Windows. A leftover ENTERPRISE_PG, MIGRATING or RECOVERY_REQUIRED record with Enterprise not
    installed stops the apply, in the first Action only, before anything has run: the recompute
    late in the plan never refuses. A failed record write stops it with its reason."""
    from .. import datastore_mode, datastore_status
    if ex.dry or datastore_mode.windows():
        return
    try:
        out = datastore_mode.establish(recompute=recompute, path=_under(ex.root, str(datastore_mode.record_path())),
                                       refuse_leftover=not recompute)
    except datastore_mode.DatastoreRefused as e:
        action = datastore_status.refusal_fields(e)["action"]
        raise ApplyError(f"{e}; {action}" if action and action not in str(e) else str(e)) from e
    except datastore_mode.RecordWriteError as e:
        raise ApplyError(f"the database mode record: {e}") from e
    if out.written or not out.state.ok:
        print(f"Database mode: {out.message}" + (f" ({out.state.reason}: {out.state.detail})" if out.state.reason else ""))


NO_FRESH_ACTIVATION = "SPOOLWARDEN_NO_FRESH_ACTIVATION"  # set by `install.sh --restore`: this apply never activates
CONVERT_ACTION = "sudo spoolwarden datastore migrate"  # the conversion every interface offers a split Hub with data


def _fresh_census() -> frozenset[str] | None:
    """Plan 5.2: whether no store that T03/T04 move holds user data (the T06-1 census, conversion_preflight
    .read_sources): the lines of the records an install writes itself that the conversion leaves out
    (import_registry.SEEDED), or None when there is data. A store that cannot be read, a census that fails, or a
    record that would stop the conversion or be left out unseeded counts as data: "empty" is never decided from what
    could not be read."""
    from ..enterprise.store import conversion_preflight, import_registry
    from ..import_adapters import core
    try:
        source = core.Source.installed()
        seeded = import_registry.Seeded(source)
        user_data, stopping, listed = conversion_preflight.read_sources(source, seeded=seeded)
    except Exception as e:  # noqa: BLE001 - an unreadable Hub is not an empty one
        print(f"The stores could not be read ({type(e).__name__}): they count as holding data.")
        return None
    if user_data or stopping or not set(listed) <= seeded.lines:
        return None
    return frozenset(seeded.lines)


def _convert_empty(lock, seeded: frozenset[str] = frozenset()) -> None:
    """The T06 phases with empty inputs and activation steps 5.1.1-5.1.4 (`conversion_recovery.start`), then the
    archive of step 5.1.5 alone (`archive_sources`: no unit started, snapshot and run file kept), both under the held
    `lock`, which stays this apply's. The only place the apply calls them; `_finish_activation` ends the run.
    `seeded`: the census lines of the install's own records the conversion leaves out, the only ones accepted."""
    from ..enterprise.store import activation_archive, conversion_recovery
    from ..import_adapters import core
    live = core.Source.installed()
    conversion_recovery.start(live, accept=lambda report: set(report.listed) <= seeded, confirm=lambda lines: not lines,
                              activate=activation_archive.activate, lock=lock)
    for line in activation_archive.archive_sources(lock, live):
        print(line)


def _after_activation(rest: list[Action]) -> list[Action]:
    """The rest of the plan once the record says ENTERPRISE_PG: filtered as an ENTERPRISE_PG plan is, with the
    listener planned again from the database's client list (I06), as plan() does there. The listener actions planned
    from the local file are dropped (bound_actions); the new drop-in is written and reloaded before Phase 2 starts it,
    after the native inventory. The backup timer is on in ENTERPRISE_PG whatever the settings say (plan
    BOUND_MODULES): when Backup is off this plan did not install or start it, so it is installed and started here."""
    from .. import inventory_api_clients
    from .. import moonraker_takeover as takeover
    from .systemd_units import _unit_files
    try:
        install, start = takeover.listener_actions(config.load(), inventory_api_clients.load())
    except Exception as e:  # noqa: BLE001 - an unread list must not switch the listener off
        raise ApplyError(f"the printer listener's client list could not be read from the database "
                         f"({type(e).__name__}: {e}); start the database, then {_AGAIN}") from e
    kept = bound_actions(rest)
    backup = [u for u in modules.MODULES["backup"].units if Action("enable", u) not in kept]  # Backup off: not planned
    units = [*install, *(Action("install_unit", f) for u in backup for f in _unit_files(u))]
    head = [LISTENER_SOURCE, *([] if install else [Action("disable", takeover.UNIT),
                                                   Action("remove_file", takeover.DROPIN)]),
            *units, *([Action("daemon_reload")] if units else [])]
    at = next((n + 1 for n, a in enumerate(kept) if a.kind == "retire_spoolman"), 0)
    return [*head, *kept[:at], *start, *kept[at:], *(Action("enable", u) for u in backup)]


def _archive_left_run(ex: _Exec, lock) -> None:
    """Step 5.1.5 of a run an earlier apply (or `datastore migrate`) left unfinished, under the held lock and before
    Phase 2 starts a unit: a fresh activation's run names no unit for the archive to stop, so a unit started first
    would be running while its folders are moved. Repeatable: the archive's journal says what is moved already.
    `_finish_activation` still ends the run after Phase 2."""
    from .. import datastore_mode
    from ..enterprise.store import activation_archive, conversion_freeze
    if ex.dry or lock is None or datastore_mode.windows():
        return
    if not os.path.lexists(conversion_freeze.run_file(_under(ex.root, str(datastore_mode.record_path())))):
        return
    try:
        for line in activation_archive.archive_sources(lock):
            print(line)
    except Exception as e:  # noqa: BLE001 - FreezeRefused and the rest: nothing is started on unmoved folders
        _fail(Action("datastore_activate_fresh"),
              ApplyError(f"the old files of the unfinished move to the database were not archived: {e}; see "
                         "`sudo spoolwarden datastore show`, then `sudo spoolwarden datastore migrate --resume`"))


def _finish_activation(ex: _Exec) -> None:
    """Steps 5.1.6-5.1.7 and the end of the run, after Phase 2 and with the transition lock released
    (`activation_archive.finish` takes it itself): only when the record says ENTERPRISE_PG and an activated run is
    unfinished. That is this apply's fresh activation, or one an earlier apply or `datastore migrate` left after a
    failure; `sudo spoolwarden datastore migrate --resume` finishes it as well."""
    from .. import datastore_mode
    from ..enterprise.store import conversion_freeze
    if ex.dry or datastore_mode.windows():
        return
    record = _under(ex.root, str(datastore_mode.record_path()))
    if not os.path.lexists(conversion_freeze.run_file(record)):
        return
    datastore_mode.forget_cache()
    if datastore_mode.read_mode(record).mode != datastore_mode.ENTERPRISE_PG:
        return      # MIGRATING or earlier: the conversion tool's run, not one to finish here
    from ..enterprise.store import activation_archive
    print("\n==> Starting the Hub on its database")
    try:
        for line in activation_archive.finish():
            print(line)
    except datastore_mode.TransitionBusy:
        # the updater (or another root parent) handed this apply the lock and still holds it until it ends; a
        # standalone apply or the installer's exec had the only copy, so there finish() got it and ran
        print("The transition lock is still held by the process that started this apply, so the move to the database "
              "is not finished here. The Hub runs on PostgreSQL; the next `sudo spoolwarden modules apply` or "
              "`sudo spoolwarden datastore migrate --resume` finishes it.")
    except Exception as e:  # noqa: BLE001 - FreezeRefused("ready") and the rest: the run file stays for --resume
        _fail(Action("datastore_activate_fresh"),
              ApplyError(f"{e}. The Hub stays on PostgreSQL; `sudo spoolwarden datastore show`, then "
                         "`sudo spoolwarden datastore migrate --resume` or this apply again, finishes it"))


def _datastore_activate_fresh(ex: _Exec, lock, eligible: bool) -> bool:
    """Plan 5.2 `datastore_activate_fresh`: the apply that turned Enterprise on, where no store holds user data, runs
    the T06 phases with empty inputs and activation steps 5.1.1-5.1.5 under the transition lock it already holds.
    Steps 5.1.6-5.1.7 are left to Phase 2 of this apply. A Hub with user data stays LEGACY_SPLIT with the conversion
    offered. `eligible`: the record was HOME or absent when the apply began and the Enterprise database was off
    before this apply's `enterprise_db`. True when the record is ENTERPRISE_PG afterwards."""
    from .. import datastore_mode
    if ex.dry:
        print("would activate an empty Enterprise database when this apply turns it on and no store holds data")
        return False
    if datastore_mode.windows() or lock is None:
        return False
    record = _under(ex.root, str(datastore_mode.record_path()))
    if envnames.env_first(NO_FRESH_ACTIVATION, NO_FRESH_ACTIVATION, ""):
        print("The backup being restored decides the database: no fresh activation in this apply.")
        return False
    if not eligible or datastore_mode.read_mode(record).mode != datastore_mode.LEGACY_SPLIT:
        return False        # a later apply, an existing split Hub, or a mode only the conversion tool changes
    print("\n==> Enterprise database: first enable")
    seeded = _fresh_census()
    if seeded is None:
        print("This Hub holds data in its own files, so it stays LEGACY_SPLIT until it is converted: "
              f"{CONVERT_ACTION}")
        return False
    try:
        _convert_empty(lock, seeded)
    except Exception as e:  # noqa: BLE001 - FreezeRefused, an import or source that stopped: the mode decides
        datastore_mode.forget_cache()
        if datastore_mode.read_mode(record).mode != datastore_mode.LEGACY_SPLIT:
            raise ApplyError(f"the first activation stopped: {e}; see `sudo spoolwarden datastore show`") from e
        print(f"The empty database was not activated ({e}); the Hub stays LEGACY_SPLIT: {CONVERT_ACTION}")
        return False
    datastore_mode.forget_cache()
    return datastore_mode.read_mode(record).mode == datastore_mode.ENTERPRISE_PG


def _step(ex: _Exec, a: Action) -> None:
    k, arg = a.kind, a.arg
    if k in ("datastore_record", "datastore_recompute"):
        _datastore_record(ex, recompute=k == "datastore_recompute")
    elif k == "datastore_check_enable":
        # enabled, not started here: the writer units restarted below want it and order after it
        if not datastore_mode_windows():
            ex.cmd(["systemctl", "enable", hostlayout.DATASTORE_CHECK_UNIT])
    elif k == "user":
        _user(ex, arg)
    elif k == "native_init":
        _native_init(ex, arg)
    elif k == "install_unit":
        ex.write(f"/etc/systemd/system/{arg}", (ex.resources / "systemd" / arg).read_bytes(), int(FileMode.PUBLIC_FILE))
        _inventory_access(ex, arg)      # a migration's run installs the unit and starts it outside this plan
    elif k == "install_file":
        dest, content, mode, owner = arg
        old = _read_text(_under(ex.root, dest)) if dest == DROPIN else None
        ex.write(dest, content.encode("utf-8"), int(mode, 8), owner)
        if dest == DROPIN and not ex.dry:
            _dropin_says(old, content)
    elif k == "remove_file":
        f = _under(ex.root, arg)
        if f.exists():
            f.unlink()
    elif k == "server_setup":
        _server_setup(ex, arg)
    elif k == "reader_fw":
        try:  # a nicety like the voice: the readers keep the firmware they have when it cannot be staged
            _reader_fw(ex)
        except (OSError, ApplyError, subprocess.CalledProcessError) as e:
            print(f"warning: the readers' firmware was not staged ({type(e).__name__}: {e}); {_AGAIN}")
    elif k == "tmpfiles":
        ex.cmd(["systemd-tmpfiles", "--create", arg])
    elif k == "web_state":
        _web_state(ex)
    elif k == "listener_source":
        pass    # a mark for bound_actions: the listener actions after it were planned from PostgreSQL (I06)
    elif k == "udev_reload":
        ex.cmd(["udevadm", "control", "--reload"])
        ex.cmd(["udevadm", "trigger", "--subsystem-match=hidraw"])
    elif k == "remove_pkg":
        if ex.probe(["dpkg", "-s", arg]):
            dpkg.finish_cut(ex)
            ex.cmd([*APT, "remove", "-y", "-q", arg])
    elif k == "disable_ext":
        if ex.probe(["systemctl", "is-enabled", arg]):
            ex.cmd(["systemctl", "disable", "--now", arg])
    elif k == "mask_sleep":
        ex.cmd(["systemctl", "mask", *SLEEP_TARGETS])
    elif k == "alsa_unmute":
        _alsa_unmute(ex)
    elif k == "disable":
        # A unit that was never installed needs nothing; asking systemd anyway prints
        # "Failed to disable unit ... does not exist" on every apply. Its failure stays harmless.
        if _under(ex.root, f"/etc/systemd/system/{arg}").exists():
            ex.ok(["systemctl", "disable", "--now", arg])
        _inventory_access(ex, arg, on=False)
    elif k == "native_meta_init":
        _native_init(ex, arg, meta=True)
    elif k == "retire_spoolman":
        _retire_spoolman(ex)
    elif k == "daemon_reload":
        ex.cmd(["systemctl", "daemon-reload"])
    elif k == "enable":
        _inventory_access(ex, arg)      # the enterprise folder of a first install exists by now
        _enable(ex, arg)
    elif k == "wait_http":
        _wait_http(ex, arg)
    elif k == "remote_install":
        _remote_install(ex, arg)
    elif k == "remote_unpin":
        f = _under(ex.root, remote.TIMER_DROPIN)
        if f.exists():
            f.unlink()
            print("remote.acme_window is unset: removed the certbot timer drop-in.")
    elif k == "remote_route":
        _remote_route(ex, arg[0], arg[1])
    elif k == "remote_off":
        _remote_off(ex, arg)
    elif k == "remote_print":
        _remote_print(ex, arg)
    elif k == "ensure_fields":
        ex.cmd([WRAPPER, "ensure-fields"])  # the wrapper runs it as the filament-kit user
    elif k == "library_fetch":
        # The first download happens when the library is switched on. No network, a private or unpublished
        # repository: a warning, never a failure (the daily timer tries again).
        print("\n==> Downloading the filament library")
        if not ex.ok([WRAPPER, "library", "update"]):
            print("warning: the library could not be downloaded now; it is tried again every day "
                  "(or run: sudo spoolwarden library update)")
    elif k == "station_pairing_owner":
        _station_pairing_owner(ex)
    elif k == "station_voice":
        try:  # the voice is a nicety: nothing in it may stop the install or the services after it
            _station_voice(ex, arg)
        except Exception as e:  # noqa: BLE001
            print(f"warning: the Piper voice step failed ({type(e).__name__}: {e}); the panel speaks with espeak-ng")
    elif k == "enterprise_deps":
        try:
            try:
                _enterprise_deps(ex)
            except ApplyError:
                raise
            except Exception:  # noqa: BLE001 - a package cut in two breaks the step itself: lay it new, then once more
                if ex.dry or not packages.repair():
                    raise
                _enterprise_deps(ex)
        except ApplyError:
            raise                  # the pins cannot be met: Enterprise cannot work, so apply stops here
        except Exception as e:  # noqa: BLE001
            print(f"warning: the Enterprise dependency step failed ({type(e).__name__}: {e})")
        _write_out_hub_packages(ex)    # the last install into the Hub's program; the record changes after it
    elif k == "enterprise_egress_dropin":
        _enterprise_egress_dropin(ex, arg)
    elif k == "enterprise_key_mode":
        if not ex.dry:
            importlib.invalidate_caches()   # enterprise_deps may only now have installed the database client
            try:
                _require_key_or_none(ex)
            except ApplyError as e:       # the database changed since the question before the first step
                _save_enterprise_off(ex, e)
                _start_again(ex)
                raise
        _enterprise_key_mode(ex)
    elif k == "enterprise_db_prep":
        _enterprise_db_prep(ex)
    elif k == "enterprise_db":
        _enterprise_db(ex, arg)
    elif k == "first_build":
        # Before the PC sync has uploaded the Bambu Studio presets this only prints what to do next;
        # it never stops apply.
        print("\n==> Building presets")
        ex.ok([WRAPPER, "profiles", "build"])
    else:
        raise ApplyError(f"unknown action {k!r}")


def _label(a: Action) -> str:
    if isinstance(a.arg, tuple):
        return f"{a.kind} {a.arg[0]}"
    return f"{a.kind} {a.arg}".rstrip()


def _fail(a: Action, e: Exception) -> None:
    print(f"FAIL {_label(a)}")
    arg = a.arg if isinstance(a.arg, str) else ""
    hint = _HINTS.get(a.kind, f"see the messages above, then {_AGAIN}").replace("<arg>", arg)  # the step's own
    print(f"     fix: {getattr(e, 'fix', '') or hint}")
    raise ApplyError(f"{_label(a)}: {e}") from e


def step_name(a: Action) -> str:
    """The sentence of the job step an action belongs to (the design, components 8.4): the actions of the plan, grouped by what
    the person is waiting for."""
    k, arg = a.kind, a.arg
    if k in ("apt", "apt_lean", "enterprise_db_prep"):
        return "Installing the packages the features need"
    from ..inventory_backends import NATIVE_UNIT, NATIVE_URL
    if (k, arg) in (("enable", NATIVE_UNIT), ("wait_http", NATIVE_URL + "/api/v1/info")):
        return "Starting native inventory"
    if k == "wait_http":
        return "Starting the listener for printers"
    if k == "ensure_fields" or (k == "enable" and arg in ("filament-kit.service", "filament-kit-setup.socket")):
        return "Restarting the Hub service"
    if k in ("enable", "remote_route", "remote_print"):
        return "Starting the other services"
    if k == "library_fetch":
        return "Downloading the Filament Catalog"
    if k == "first_build":
        return "Building the presets"
    return "Writing the service files and settings"


def step_names(actions: list[Action]) -> list[str]:
    """The steps `execute` tells its `step` about, in order: a new one starts where the sentence changes."""
    return [n for i, n in enumerate(map(step_name, actions)) if i == 0 or n != step_name(actions[i - 1])]


def execute(actions: list[Action], *, run: Callable[[list[str]], None] = run_checked,
            resources: Path | None = None, root: Path = Path("/"),
            step: Callable[[str], None] | None = None) -> None:
    """Run `actions` in order; stop at the first failure with `FAIL <step>` / `fix: <hint>` (ApplyError).

    `resources` defaults to config.paths().opt / "resources" (what install.sh copies there). `step(sentence)` is told
    when each of step_names(actions) starts (steps.py)."""
    # a master key that is gone and cannot be made again stops the apply before it changes anything (D778)
    check = _Exec(run, Path("."), Path(root))
    keyed = not check.dry and any(a.kind == "enterprise_key_mode" for a in actions)   # this run may make a key
    if keyed:
        try:
            require_key_before_change(run=run, root=root)
        except ApplyError as e:
            print(e)
            _save_enterprise_off(check, e)     # the page saves the switch before it starts this run
            _fail(Action("enterprise_key_mode"), e)
    demo.stop()                  # the system is not configured, restarted or installed into in the demo
    if resources is None:
        resources = config.paths().opt / "resources"
    ex = _Exec(run, Path(resources), Path(root))
    if keyed:
        ex.ran_before = _running(ex, actions)
    lock = _apply_lock(ex, actions)
    umask = os.umask(0o022)     # what this makes is readable by the service accounts, whatever the caller's umask
    try:
        # _activating: until the run is ended, the status does not call it stopped
        with _switching_on(ex, actions), _activating(ex, actions, lock):
            try:
                # the mark goes once everything is written out: a run cut before that has the next one check the packages
                with contextlib.nullcontext() if ex.dry else packages.marked(packages.mark_path(ex.root)):
                    _execute(ex, actions, step, lock)
                    if not ex.dry:
                        _write_out(ex)
            finally:
                if lock is not None:
                    lock.release()
            if lock is not None:
                _finish_activation(ex)
    except Exception:
        _web_again(ex)             # after the lock is freed and the switch-on mark is ended
        raise
    finally:
        os.umask(umask)


def _write_out(ex: _Exec) -> None:
    """What the run put down is on the disk when it ends (the program is already marked installed): the packages pip
    added, the unit files and their links, the firmware."""
    from .. import safe_fs
    folders = (hostlayout.OPT_DIR, "/etc/systemd/system", hostlayout.STATE_DIR)    # where a run puts files
    try:
        safe_fs.flush_filesystems([_under(ex.root, folder) for folder in folders])
    except OSError as e:
        print("FAIL writing the installed files out to the disk")
        print(f"     fix: check df -h and journalctl -k, then {_AGAIN}")
        raise ApplyError(f"writing the installed files out to the disk: {e}") from e


@contextlib.contextmanager
def _switching_on(ex: _Exec, actions: list[Action]):
    """While a run turns the Enterprise database on, a database that is not there is said to be starting
    (datastore_mode.switch_on_refusal). A run with the database step takes the page's mark too, and ends it."""
    from .. import datastore_mode
    database = [a for a in actions if a.kind == "enterprise_db"]    # the database step of this run, if it has one
    if ex.dry or not database:
        yield
        return
    starts = any(a.arg in ("on", True) for a in database) and (
        _enterprise_db_was_off(ex) or datastore_mode.read_mode().mode == datastore_mode.HOME)
    mine = datastore_mode.claim_switch_on(starts)
    ok = False
    try:
        yield
        ok = True
    finally:
        if mine:
            datastore_mode.end_switch_on(ok)


@contextlib.contextmanager
def _activating(ex: _Exec, actions: list[Action], lock):
    """A fresh activation's run goes on from this apply's Phase 1 through the end of Phase 2. A run lock that another
    command holds ends the apply before its first step, with the transition lock freed."""
    from .. import datastore_mode, datastore_status
    from ..enterprise.store.conversion_freeze import FreezeRefused
    if lock is None or not any(a.kind == "datastore_activate_fresh" for a in actions):
        yield
        return
    with contextlib.ExitStack() as held:
        try:
            held.enter_context(datastore_status.running(_under(ex.root, str(datastore_mode.record_path()))))
        except FreezeRefused as e:
            lock.release()
            raise ApplyError(e.message) from e
        yield


def datastore_mode_windows() -> bool:
    from .. import datastore_mode
    return datastore_mode.windows()


def _apply_lock(ex: _Exec, actions: list[Action]):
    """`modules apply` holds the transition lock for the whole run: handed down by a named root parent
    (install.sh, the updater), or taken without waiting; refused while a migration has the installation. Only a
    real run with the record Action or a standalone database shutdown takes it (not a dry run, not Windows)."""
    from .. import datastore_mode, datastore_status
    if ex.dry or datastore_mode.windows() or not any(
            a.kind == "datastore_record" or (a.kind == "enterprise_db" and a.arg in ("off", False))
            for a in actions):
        return None
    try:
        return datastore_mode.apply_transition_lock(_under(ex.root, str(datastore_mode.record_path())))
    except datastore_mode.TransitionBusy as e:
        _fail(Action("apply_lock", None), ApplyError("another Spoolwarden apply, update or migration is running; "
                                                     "nothing was changed"))
    except datastore_mode.DatastoreRefused as e:
        action = datastore_status.refusal_fields(e)["action"]
        _fail(Action("datastore_record", None), ApplyError(f"{e}; {action}" if action else str(e)))
    except datastore_mode.RecordWriteError as e:
        _fail(Action("datastore_record", None), ApplyError(f"the transition lock: {e}"))
    return None


def _execute(ex: _Exec, actions: list[Action], step: Callable[[str], None] | None, lock=None) -> None:
    from .. import datastore_mode, datastore_status

    # Plan 5.2: only an apply that began on HOME (or with no record, a first install) and turns the Enterprise
    # database on may activate a fresh one.
    fresh_eligible = False
    # Filter a stale full plan under the transition lock. Standalone operations keep their own guards.
    if any(a.kind == "datastore_record" for a in actions):
        current = datastore_mode.read_mode(_under(ex.root, str(datastore_mode.record_path())))
        if current.mode == datastore_mode.ENTERPRISE_PG:
            actions = bound_actions(actions)
            _archive_left_run(ex, lock)
        fresh_eligible = current.mode == datastore_mode.HOME or current.reason == "record_missing"
    # A Hub without the copy of a remote server's CA (an update) gets it before any action connects; a file that
    # cannot be used is refused by enterprise_db itself, so the rest of the apply is not held up here.
    if not ex.dry and any(a.kind == "enterprise_db" and a.arg in ("on", True) for a in actions):
        from ..enterprise.store import cluster
        try:
            _server_ca(cluster.read_database_config())
        except RuntimeError:
            pass
    after_recompute: list[Callable[[], None]] = []
    i = 0
    while i < len(actions):
        a = actions[i]
        if step is not None and (i == 0 or step_name(a) != step_name(actions[i - 1])):
            step(step_name(a))
        if a.kind in ("apt", "apt_lean"):
            # one batched install for consecutive apt actions of the same kind; apt_lean skips recommended packages
            # (espeak-ng would otherwise pull in a whole audio stack)
            pkgs = []
            while i < len(actions) and actions[i].kind == a.kind:
                pkgs.append(actions[i].arg)
                i += 1
            flags = ["--no-install-recommends"] if a.kind == "apt_lean" else []
            try:
                dpkg.finish_cut(ex)    # a failure there is dpkg's: not the step's network hint
                ex.cmd([*APT, "install", "-y", "-q", *flags, *pkgs])
                _write_out_system(ex)
            except (subprocess.CalledProcessError, OSError, ApplyError) as e:
                _fail(Action(a.kind, " ".join(pkgs)), e)
            continue
        try:
            if a.kind == "enterprise_db" and a.arg in ("on", True) and not ex.dry:
                fresh_eligible = fresh_eligible and _enterprise_db_was_off(ex)   # before this action writes them
            elif a.kind == "enterprise_db":
                fresh_eligible = False
            if a.kind == "web_state" and not ex.dry:    # asked before the step stops it
                ex.web_stopped = ex.probe(["systemctl", "is-active", "--quiet", WEB_UNIT])
            if (a.kind == "enterprise_db" and a.arg in ("on", True)
                    and any(next_action.kind == "datastore_recompute" for next_action in actions[i + 1:])):
                _enterprise_db(ex, a.arg, after_recompute=after_recompute)
            elif a.kind == "datastore_activate_fresh":
                if _datastore_activate_fresh(ex, lock, fresh_eligible):
                    # The executor filtered for ENTERPRISE_PG once, at the start: the rest of the plan is filtered
                    # again now, so no later action opens a store this activation sealed and archived.
                    actions = [*actions[:i + 1], *_after_activation(actions[i + 1:])]
            else:
                _step(ex, a)
            if a.kind == "datastore_recompute":
                for finish_enable in after_recompute:
                    a = Action("enterprise_db", "on")  # Report the database hint for a failed helper check.
                    finish_enable()
                after_recompute.clear()
        except datastore_mode.DatastoreRefused as e:
            fields = datastore_status.refusal_fields(e)
            _fail(a, ApplyError(f"{fields['message']} ({e.reason}). {fields['action']}"))
        except (subprocess.CalledProcessError, OSError, ApplyError) as e:
            _fail(a, e)
        i += 1
    # Spec section 5: the station's system changes stay when the module is turned off; say so once.
    station_on = any(a.kind == "install_file" and a.arg[0] == UDEV_RULE for a in actions)
    if not station_on and (_under(ex.root, UDEV_RULE).exists() or _under(ex.root, OLD_UDEV_RULE).exists()):
        print("Station is off: brltty removal, ModemManager, suspend masking and audio levels "
              "were left as they are.")


def app_url(cfg: dict) -> str:
    """Where a phone downloads the Android app from this server: the first address of the pairing link (its IPs),
    else the mDNS name."""
    ips = pairing.local_ips()
    host = ips[0] if ips else f"{pairing.short_hostname()}.local"
    return f"https://{host}{hubport.url_port(cfg.get('port', 8710))}/app.apk"


def _show_app(cfg: dict, tty: bool) -> bool:
    """The Android app's download QR code (when the server has the app), then a wait until it is installed.
    Without a terminal: the link as text, no wait. Returns False when the person skips pairing."""
    from .. import cli  # cli imports apply; import here, not at module load
    if not (config.paths().opt / "app" / "filament-kit.apk").is_file():
        return True
    url = app_url(cfg)
    if not tty:
        print(f"\n==> Android app: download it on the phone from {url}")
        return True
    from .. import output
    with output.shown():            # the context of the question below: seen even where --quiet drops the results
        print("\n==> Android app: scan this code with the phone's camera to download it")
        print(cli._qr_text(url))
        print(f"It downloads spoolwarden.apk from this server ({url}); the browser warns about the kit's own "
              "certificate: continue, then open the file to install the app.")
    answer = _ask("Press Enter when the app is installed and you're ready to pair (or s to skip) ")
    return answer.strip()[:1] not in ("s", "S")


def _wait_for_server(port: int, root: Path = Path("/")) -> None:
    """Wait for the kit's own API. At a terminal a person reads what `status` says next, so a silent server only ends the
    wait. With none (the updater, the setup page's jobs, a provisioning script) nobody does: ApplyError, so an update
    whose server does not start fails and the updater puts the earlier version back."""
    tty = _is_tty()
    print("\n==> Waiting for Spoolwarden to start")
    seconds = SERVER_WAIT_TERMINAL if tty else SERVER_WAIT_NO_TERMINAL
    from .. import datastore_mode

    current = datastore_mode.read_mode(_under(root, str(datastore_mode.record_path())))
    endpoint = "ready" if current.mode == datastore_mode.ENTERPRISE_PG else "info"
    for _ in range(seconds):
        if _https_local_ok(f"https://127.0.0.1:{port}/api/{endpoint}"):
            return
        time.sleep(1)
    if not tty:
        raise ApplyError(f"Spoolwarden did not answer on port {port} within {seconds} s; "
                         f"see: journalctl -u {hostlayout.HUB_UNIT.removesuffix('.service')}")


def finish(cfg: dict, *, run: Callable[[list[str]], None] = run_checked, pairing: bool = True,
           root: Path = Path("/")) -> None:
    """install.sh step 8, for the modules that are on: status, the app's download code, the pairing code, the
    closing line. Without a terminal both links are printed as text and nothing waits but the server's start, which
    raises ApplyError if it does not come.

    `pairing=False` (modules set/enable/disable, config menu) prints the status only, no QR code."""
    demo.stop()                  # no wait for the server, no unit started in the demo
    ex = _Exec(run, Path("."), Path(root))
    if not ex.dry:
        _keep_service_spool_parent()
    on = modules.enabled(cfg)
    host = socket.gethostname()
    if "server" in on:
        port = int(cfg.get("port", 8710))
        if not ex.dry:
            if ex.root == Path("/"):
                _wait_for_server(port)
            else:
                _wait_for_server(port, root=ex.root)
        print("\n==> Status")
        from .. import status
        with status.as_found():    # this run still holds its lock: its own last look is not to wait for itself
            healthy = ex.ok([WRAPPER, "status"])
        if not healthy:
            print("Some checks failed; follow the 'fix:' lines above.")
        if pairing and not _guided():       # Guided Setup: the page has the app and the pairing
            tty = _can_ask()
            if not _show_app(cfg, tty):
                print("\nPairing skipped: pair a phone later with: sudo spoolwarden pair")
            elif tty:
                print("\n==> Pair a phone: open the Spoolwarden app and scan this code")
                ex.ok([WRAPPER, "pair", "--no-wait"])
            else:
                # no terminal (the updater, a provisioning script): the output goes to a log, so no pairing token
                print("\nPair a phone at a terminal: sudo spoolwarden pair  (pairing links are not written to logs)")
    if "station" in on:
        from ..station import server_api
        lines = server_api.pairing_lines()
        if not lines[0].startswith("OK"):  # e.g. an upgrade from v0.2.0: that station never called the server
            print("\n==> The intake station's button flow")
            print("\n".join(lines))
    parts = ["Done."]
    guided = _guided() and "server" in on
    if "server" in on and not guided:
        parts.append("Pair another phone: sudo spoolwarden pair")
    if "station" in on:
        st = config._merge(config.DEFAULTS["station"], cfg.get("station") or {})
        parts.append(f"Station: {_station_address(host, st['port'])}")
    print("\n" + "   ".join(parts))
    if "server" in on and pairing and guided:
        _setup_line(cfg)                    # Guided Setup ends with the address, then the firewall line
    if not ex.dry:
        from .. import apply
        apply._firewall_note(cfg, set(on))
    if "server" in on and pairing and not guided:
        _setup_line(cfg)


def _station_address(host: str, port) -> str:
    """The address the Weigh Station answers: https, with no port on 443 (hubport.url_port); plain http only for a
    station that told the Hub it could not make its certificate."""
    try:
        plain = bool(pairing.station_plain_reason())
    except (OSError, ValueError):
        plain = False
    return f"{'http' if plain else 'https'}://{host}.local{hubport.url_port(port)}/state"


def _firewall_note(cfg: dict, on: set) -> None:
    """When ufw is on and has no rule for a port the kit's modules need: the lines to open it. Printed only, like every
    firewall text of the kit's: the owner opens ports. Nothing is said once a port has its rule."""
    if not shutil.which("ufw"):
        return
    try:
        status = subprocess.run(["ufw", "status"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                timeout=10, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return
    if not status.startswith("Status: active"):
        return
    ports = []
    if "server" in on:
        ports += hubport.firewall_ports(cfg)
    if "remote" in on:        # nginx's; the web unit listens on 127.0.0.1 only
        ports.append("443/tcp")
    words = status.split()      # whole rule words: a rule for 8443/tcp is not one for 443/tcp; "443" alone covers both
    missing = [p for p in ports if p not in words and p.split("/")[0] not in words]
    if missing:
        print("\nThe ufw firewall is on, and the kit does not change it. For other devices to reach this computer, run:")
        for p in missing:
            print(f"  sudo ufw allow {p}")


def _setup_line(cfg: dict) -> None:
    """The setup page's address, with its code only at a terminal: an install log must not carry the code."""
    from .. import setup_code
    guided = _guided()
    url = setup_code.base_url(cfg) if guided else setup_code.page_url(cfg)
    code = setup_code.read() if _can_ask() else None
    if code:
        print(f"\nOpen {url}  (setup code: {setup_code.shown(code)})")
        if guided:
            print("Guided Setup starts there.")
    else:
        print(f"\nSetup page: {url}  (its setup code, at a terminal: sudo spoolwarden setup-code)")
