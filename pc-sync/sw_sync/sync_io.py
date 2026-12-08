"""Safe state, marker, backup, partial-build, and folder-record I/O for sw_sync."""

import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Callable

from . import installer, statexml, store


def format_age(seconds: float) -> str:
    """Format an elapsed duration in hours or days."""
    hours = int(seconds // 3600)
    return f"{hours} hours" if hours < 48 else f"{hours // 24} days"


def format_timestamp(ts: float) -> str:
    """Format a POSIX timestamp as a local YYYY-MM-DD HH:MM:SS string."""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def format_backup_stamp(ts: float) -> str:
    """Format a POSIX timestamp as a compact YYYYMMDD-HHMMSS backup directory stamp."""
    return time.strftime("%Y%m%d-%H%M%S", time.localtime(ts))


def marker_path(dirs: store.AppDirs) -> Path:
    """Return the path to the installing marker (stored as installing.xml alongside JSON name)."""
    return dirs.base / "installing.json"


def read_marker(dirs: store.AppDirs) -> dict | None:
    """Read the installing marker if present and valid."""
    m = statexml.read(marker_path(dirs))
    return m if isinstance(m, dict) and isinstance(m.get("stamp"), str) else None


def read_valid_marker_or_clear(dirs: store.AppDirs) -> dict | None:
    """Read the installing marker, clearing a corrupt/unparseable marker file if present."""
    m = statexml.read(marker_path(dirs))
    if m is None:
        if statexml.exists(marker_path(dirs)):
            clear_marker(dirs)
        return None
    return m if isinstance(m, dict) and isinstance(m.get("stamp"), str) else None


def write_marker(
    dirs: store.AppDirs,
    stamp: str,
    backup: Path,
    with_orca: bool,
    now: float,
    accept: dict | None = None,
) -> None:
    """Write the installing marker atomically before modifying slicer presets."""
    m = {"stamp": stamp, "backup": backup.name, "at": now, "orca": with_orca}
    if accept:
        m["accept"] = accept
    statexml.write(marker_path(dirs), m, old_format={})


def clear_marker(dirs: store.AppDirs) -> None:
    """Remove the installing marker if it exists."""
    statexml.unlink(marker_path(dirs))


def move_marker(src: store.AppDirs, dst: store.AppDirs) -> None:
    """Move the installing marker (both JSON and XML forms) from `src` to `dst`."""
    for a, b in (
        (marker_path(src), marker_path(dst)),
        (statexml.xml_path(marker_path(src)), statexml.xml_path(marker_path(dst))),
    ):
        if a.exists():
            os.replace(a, b)


def load_state(dirs: store.AppDirs) -> dict:
    """Load state.xml (migrating an older Sync's state.json once); return {} when absent."""
    return statexml.read(dirs.state) or {}


def save_state(dirs: store.AppDirs, st: dict) -> None:
    """Persist sync state atomically to state.xml."""
    statexml.write(dirs.state, st)


def read_bytes(path: Path) -> bytes | None:
    """Read raw bytes from `path`, returning None if the file does not exist."""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def keep_partial(dirs: store.AppDirs, st: dict, stamp: str, build_dir: Path, now: float) -> None:
    """Atomically store a half-installed build in `dirs.partial` and record it in state."""
    tmp = Path(tempfile.mkdtemp(prefix=".partial.", suffix=".tmp", dir=dirs.base))
    try:
        shutil.copytree(build_dir, tmp / "partial")
        shutil.rmtree(dirs.partial, ignore_errors=True)
        (tmp / "partial").rename(dirs.partial)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    st["partial"] = {"stamp": stamp, "at": now}
    save_state(dirs, st)


def clear_partial(dirs: store.AppDirs, st: dict) -> None:
    """Remove `dirs.partial` and clear its state entry."""
    shutil.rmtree(dirs.partial, ignore_errors=True)
    st.pop("partial", None)


def held_dir(sd: store.AppDirs) -> Path:
    """Return a secondary's directory holding the build's version of differing presets."""
    return sd.base / "differing"


def keep_build_copies(sd: store.AppDirs, build_dir: Path, names: list[str]) -> None:
    """Save the build's copy of each differing preset for `apply-updates --folder`."""
    held = held_dir(sd)
    shutil.rmtree(held, ignore_errors=True)
    if not names:
        return
    held.mkdir(parents=True)
    for name in names:
        for suffix in (".json", ".info"):
            src = Path(build_dir) / "base" / f"{name}{suffix}"
            if src.is_file():
                shutil.copyfile(src, held / src.name)


def folder_keys(dirs: store.AppDirs) -> list[str]:
    """Return the secondary folder keys kept under `dirs.base / 'folders'`."""
    base = dirs.base / "folders"
    if not base.is_dir():
        return []
    return sorted(d.name for d in base.iterdir() if d.is_dir() and not d.name.startswith("unknown-"))


def apply_folder_updates(
    dirs: store.AppDirs,
    key: str,
    names: list[str] | None,
    *,
    dry_run: bool,
    running: Callable[[], bool],
    now: float,
    echo: Callable[[str], None],
) -> int:
    """Write the build's copy over presets listed as differing in a secondary folder."""
    keys = folder_keys(dirs)
    if key not in keys:
        echo(
            f"No other Bambu Studio folder {key!r} is synced here. Folders: {', '.join(keys) or 'none'}. (The "
            "primary's updates are accepted on the server: sudo spoolwarden profiles apply-updates.)"
        )
        return 1
    sd = store.AppDirs(dirs.base / "folders" / key)
    rec = load_state(sd)
    listed = [n for n in rec.get("differing") or [] if isinstance(n, str)]
    if names is None:
        chosen = list(listed)
    else:
        by = {installer.fold(n): n for n in listed}
        missing = [n for n in names if installer.fold(n) not in by]
        if missing:
            echo(f"Not listed as differing in {key}: {', '.join(missing)}. Listed: {', '.join(listed) or 'none'}.")
            return 1
        chosen = [by[installer.fold(n)] for n in names]
    held = held_dir(sd)
    chosen = [n for n in chosen if (held / f"{n}.json").is_file()]
    if not chosen:
        echo(f"Nothing to write in {key}.")
        return 0
    if dry_run:
        echo(f"Would write the build's copy of {len(chosen)} presets in {key}: {', '.join(chosen)}")
        return 0
    if running():
        echo("Bambu Studio is running; close Bambu Studio, then run this again.")
        return 1
    root, user = rec.get("root"), rec.get("user_id")
    if not (isinstance(root, str) and isinstance(user, str)):
        echo(f"The record of {key} does not name its folder; run the sync once first.")
        return 1
    user_filament = Path(root) / "user" / user / "filament"
    base = user_filament / "base"
    if not base.is_dir():
        echo(f"{base} does not exist.")
        return 1
    try:
        backup = installer._backup(user_filament, sd.backups, format_backup_stamp(now))
    except installer.Refused as e:
        echo(e.reason)
        return 1
    by_file, by_name = installer._existing(base)
    kept = installer._read_kept(sd.installed)
    written, skipped = [], []
    for name in chosen:
        fname = by_file.get(installer.fold(name)) or by_name.get(installer.fold(name))
        if fname is None:
            skipped.append(name)
            continue
        installer.write_preset(base, fname, held / f"{name}.json", held / f"{name}.info", user)
        if fname == f"{name}.json":
            (sd.installed / "base").mkdir(parents=True, exist_ok=True)
            shutil.copyfile(base / fname, sd.installed / "base" / fname)
        written.append(name)
        for suffix in (".json", ".info"):
            (held / f"{name}{suffix}").unlink(missing_ok=True)
    if kept is not None:
        statexml.write(sd.installed / installer.KEPT, {"base": sorted(kept - set(written))}, 0o644, old_format={})
    rec["differing"] = [n for n in listed if n not in written]
    save_state(sd, rec)
    msg = (
        f"wrote the build's copy of {len(written)} presets in {key} (backup {backup.name}): "
        f"{', '.join(written) or 'none'}"
    )
    if skipped:
        msg += f"; not written (no longer in its base folder, or your own preset in filament/): {', '.join(skipped)}"
    store.log(dirs, msg)
    echo(msg)
    return 0


def migrate_primary_records(
    dirs: store.AppDirs,
    st: dict,
    old_key: str | None,
    old_folder,
    new_folder,
    new_folder_rec: dict,
    now: float,
) -> None:
    """Move top-level install records to `old_key`'s secondary dir and prepare `new_folder` as primary."""
    folders = dirs.base / "folders"
    if old_key:
        dest = store.AppDirs(folders / old_key)
        shutil.rmtree(dest.base, ignore_errors=True)
        dest.ensure()
        for src, dst in ((dirs.installed, dest.installed), (dirs.backups, dest.backups)):
            if src.exists():
                os.replace(src, dst)
        move_marker(dirs, dest)
        rec = {
            "variant": old_folder.variant if old_folder else None,
            "user_id": old_folder.user_id if old_folder else None,
            "root": str(old_folder.root) if old_folder else None,
            "differing": list(st.get("differing") or []),
        }
        inst = st.get("installed")
        if isinstance(inst, dict) and inst.get("stamp"):
            rec["installed"] = {"stamp": inst["stamp"], "at": inst.get("at")}
        save_state(dest, rec)
    else:
        dest = store.AppDirs(folders / f"unknown-{format_backup_stamp(now)}")
        dest.ensure()
        if dirs.installed.exists():
            os.replace(dirs.installed, dest.installed)
        move_marker(dirs, dest)
        inst = st.get("installed")
        save_state(dest, {"installed": inst} if isinstance(inst, dict) else {})

    new_dir = store.AppDirs(folders / new_folder_rec["key"])
    if new_dir.base.is_dir():
        if new_dir.backups.is_dir():
            dirs.backups.mkdir(parents=True, exist_ok=True)
            for b in sorted(new_dir.backups.iterdir()):
                if not (dirs.backups / b.name).exists():
                    os.replace(b, dirs.backups / b.name)
        shutil.rmtree(new_dir.base, ignore_errors=True)

    clear_partial(dirs, st)
    for key in ("installed", "stale", "live_owed", "requested", "differing"):
        st.pop(key, None)
    st["fresh_owed"] = True
    st["folder"] = new_folder_rec
    save_state(dirs, st)

