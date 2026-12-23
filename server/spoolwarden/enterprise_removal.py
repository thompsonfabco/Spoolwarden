"""The durable state of `spoolwarden enterprise remove`: its journal, putting a removal back, and finishing or
undoing at boot one that stopped halfway (T07-9, D565).

The journal is written beside the datastore-mode record before anything is stopped or moved, and records what was
found, so that either the command or `check-start` can put it back. It stays until the removal is complete or
everything has been put back."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
from typing import Callable, Iterable

from . import backup, backup_io as bio, datastore_mode, modules, safe_fs

BACKUP_NAME_PREFIX = "database-removed-"    # prefix of the moved database.xml inside backups_dir
MAX_CONFIG_BYTES = 64 * 1024                # upper bound when reading database.xml
MAX_JOURNAL_BYTES = 64 * 1024               # a larger file is not a removal journal
_ROOT_TAG = "enterprise-remove"             # the journal's XML root element
_RERUN = "sudo spoolwarden datastore check-start"    # the command that looks at an unfinished removal again


def write(path: Path, data: dict[str, str]) -> Path:
    """Atomically persist the removal journal (mode 0600) with file and folder fsync."""
    datastore_mode.ensure_folder(path.parent)
    root = bio.Element(_ROOT_TAG, version="1")
    for key, value in sorted(data.items()):
        child = bio.SubElement(root, key)
        child.text = str(value)
    bio.indent(root)
    payload = bio.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0))
    fd = os.open(tmp, flags, 0o600)
    try:
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb", closefd=False) as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _sync_folder(path.parent)
    return path


def read(path: Path) -> dict[str, str]:
    """The journal's values. OSError or ValueError when it cannot be read as one."""
    data = bio.read_bytes(path, MAX_JOURNAL_BYTES + 1)
    if len(data) > MAX_JOURNAL_BYTES:
        raise ValueError("the removal journal is unexpectedly large")
    try:
        root = bio.parse_xml(data)
    except Exception as exc:  # noqa: BLE001 - any parser error means this is not a journal
        raise ValueError(f"not a removal journal ({type(exc).__name__})") from None
    if root.tag != _ROOT_TAG:
        raise ValueError("not a removal journal")
    return {child.tag: child.text or "" for child in root}


def clear(path: Path) -> None:
    """Remove a finished journal and sync its folder."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        return
    _sync_folder(path.parent)


def _sync_folder(folder: Path) -> None:
    if hasattr(safe_fs, "fsync_dir"):
        try:
            safe_fs.fsync_dir(folder)
        except OSError:
            pass


def _systemctl(cmd: list[str]):
    return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, check=False)


def unit_state(run: Callable | None = None) -> tuple[list[str], list[str]]:
    """The Enterprise units that are (enabled, active) now."""
    enabled: list[str] = []
    active: list[str] = []
    module = modules.MODULES.get("enterprise")
    if module is None or (run is None and not shutil.which("systemctl")):
        return enabled, active
    runner = run or _systemctl
    for unit in module.units:
        if runner(["systemctl", "is-enabled", "--quiet", unit]).returncode == 0:
            enabled.append(unit)
        if runner(["systemctl", "is-active", "--quiet", unit]).returncode == 0:
            active.append(unit)
    return enabled, active


def start_conf_mode(major: int) -> str:
    """The local cluster's start.conf word, or "" when it cannot be read."""
    from .enterprise.store import cluster

    try:
        return cluster._start_mode(cluster.start_conf_path(major).read_bytes())
    except OSError:
        return ""


def restore_services(data: dict[str, str]) -> list[str]:
    """Put the cluster and the units back as `data` says they were found; returns what could not be put back."""
    from .enterprise.store import cluster

    problems: list[str] = []
    if data.get("cluster_major"):
        try:
            major = int(data["cluster_major"])
            if data.get("start_conf") in ("auto", "manual"):
                cluster.set_start_conf(major, data["start_conf"])
            if data.get("cluster_was_running") == "true":
                cluster.start_cluster(major=major)
            else:
                cluster.stop_cluster(major=major)
        except Exception as exc:  # noqa: BLE001 - reported, the rest is still put back
            problems.append(f"the PostgreSQL cluster ({type(exc).__name__}: {exc})")
    # `--no-block`: at boot these units wait for the unit that is running this
    for key, verb in (("units_enabled", ["enable"]), ("units_active", ["start", "--no-block"])):
        for unit in data.get(key, "").split():
            try:
                res = _systemctl(["systemctl", *verb, unit])
            except (OSError, subprocess.SubprocessError) as exc:
                problems.append(f"{unit} ({verb[0]}: {type(exc).__name__})")
                continue
            if res.returncode != 0:
                problems.append(f"{unit} ({verb[0]} failed)")
    return problems


def file_state(path: Path, sha256: str, limit: int = MAX_CONFIG_BYTES) -> str:
    """"ok" (a plain file with that digest), "absent", or "other"."""
    if not os.path.lexists(path):
        return "absent"
    if os.path.islink(path) or not path.is_file():
        return "other"
    try:
        data = bio.read_bytes(path, limit + 1)
    except OSError:
        return "other"
    return "ok" if len(data) <= limit and hashlib.sha256(data).hexdigest() == sha256 else "other"


def _restore_file(src: Path, dest: Path, data: dict[str, str]) -> None:
    """database.xml written again from its verified copy, with the mode and owner it had."""
    mode = int(data.get("db_xml_mode") or "600", 8)
    bio.write_file(src, bio.read_bytes(dest, MAX_CONFIG_BYTES + 1), mode)
    os.chmod(src, mode)
    if hasattr(os, "chown") and os.geteuid() == 0 and data.get("db_xml_uid") and data.get("db_xml_gid"):
        os.chown(src, int(data["db_xml_uid"]), int(data["db_xml_gid"]))


def put_back(data: dict[str, str]) -> list[str]:
    """Restore the split configuration a removal started from: database.xml first, then the cluster and the units.
    Returns what could not be put back. A file at database.xml's place is never overwritten."""
    src, dest = Path(data["source_db_xml"]), Path(data["dest_db_xml"])
    sha = data["db_xml_sha256"]
    if not os.path.lexists(src):
        if file_state(dest, sha) != "ok":
            return [f"{src} is gone and {dest} is not its verified copy; the services were left stopped"]
        try:
            _restore_file(src, dest, data)
        except OSError as exc:
            return [f"{src} could not be written ({exc.strerror or exc}); its copy is {dest}; "
                    "the services were left stopped"]
    if file_state(src, sha) == "ok" and file_state(dest, sha) == "ok":
        try:
            bio.unlink(dest)
        except OSError:
            pass    # a second copy left behind loses nothing
    return restore_services(data)


def _disagreement(data: dict[str, str], record: datastore_mode.ModeState) -> str:
    """Why this journal does not describe this installation ("" when it does)."""
    from .enterprise.store import cluster

    needed = ("prior_generation", "source_db_xml", "dest_db_xml", "db_xml_sha256", "backup_path", "backup_sha256")
    if data.get("prior_mode") != datastore_mode.LEGACY_SPLIT or not all(data.get(k) for k in needed):
        return "the journal is incomplete"
    if Path(data["source_db_xml"]) != cluster.database_xml_path():
        return "it names another database configuration file"
    dest = Path(data["dest_db_xml"])
    if dest.parent != backup.backups_dir() or not dest.name.startswith(BACKUP_NAME_PREFIX):
        return "it names a copy outside the backup folder"
    try:
        prior = int(data["prior_generation"])
    except ValueError:
        return "the journal is incomplete"
    rec = record.record
    if rec is None or (rec.mode, rec.generation) not in (
            (datastore_mode.LEGACY_SPLIT, prior), (datastore_mode.HOME, prior + 1)):
        return f"the database mode record ({record.mode}) has changed since"
    return ""


def resolve(record_path: Path, journal: Path, *, path: Path | None = None,
            probe: Callable[[Path], tuple[str, str]] | None = None,
            roots: Iterable[Path] | None = None) -> tuple[bool, str]:
    """An unfinished removal, seen at start under the transition lock. It is finished only when the recorded backup
    and both file paths check out, else put back, else reported. Returns (whether the datastore record may be
    written, one line)."""
    head = "an Enterprise removal is unfinished"
    by_hand = (f"nothing was changed. Check database.xml and its copy, put database.xml back if Enterprise is still "
               f"wanted, then delete {journal} and run `{_RERUN}`")
    try:
        data = read(journal)
    except (OSError, ValueError) as exc:
        return False, f"{head} and its journal {journal} cannot be read ({exc}); {by_hand}"
    datastore_mode.forget_cache()
    why = _disagreement(data, datastore_mode.read_mode(record_path))
    if why:
        return False, f"{head} and {why}; {by_hand}"
    src, dest = Path(data["source_db_xml"]), Path(data["dest_db_xml"])
    at_src, at_dest = file_state(src, data["db_xml_sha256"]), file_state(dest, data["db_xml_sha256"])
    if "other" in (at_src, at_dest) or (at_src, at_dest) == ("absent", "absent"):
        return False, (f"{head} and its files disagree with the journal ({src}: {at_src}; {dest}: {at_dest}; "
                       f"backup {data['backup_path']}); {by_hand}")
    reason = "database.xml had not been moved"
    if at_src == "absent":
        backup_path = Path(data["backup_path"])
        if _backup_matches(backup_path, data["backup_sha256"]):
            out = datastore_mode.establish(recompute=True, path=path, probe=probe, roots=roots, refuse_leftover=False)
            if out.state.mode == datastore_mode.HOME:
                _audit_removed(backup_path.name, dest.name)
                clear(journal)
                return True, f"the unfinished Enterprise removal was completed (database.xml is kept at {dest})"
            reason = f"the mode could not become HOME ({out.state.mode})"
        else:
            reason = f"the backup {backup_path} is missing or changed"
    problems = put_back(data)
    if not problems:
        clear(journal)
        return True, f"the unfinished Enterprise removal was undone: {reason}"
    return os.path.lexists(src), (f"{head}; {reason}, and it could not be fully put back: {'; '.join(problems)}. "
                                  f"Fix that, then run `{_RERUN}`")


def _backup_matches(path: Path, sha256: str) -> bool:
    """The archive is still the one that was decrypted and verified."""
    if os.path.islink(path) or not path.is_file():
        return False
    try:
        return bio.sha256_file(path) == sha256
    except OSError:
        return False


def _audit_removed(backup_name: str, moved_name: str) -> None:
    from .cli.enterprise_ops import _enterprise_audit

    try:
        _enterprise_audit("enterprise.removed",
                          {"backup": backup_name, "moved_database_xml": moved_name, "mode": datastore_mode.HOME})
    except Exception as exc:  # noqa: BLE001 - the removal is complete; the boot is never failed by its event
        datastore_mode.log.error("datastore check-start: the removal was not audited: %s", exc)
