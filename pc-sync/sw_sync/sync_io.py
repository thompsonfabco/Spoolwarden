"""Safe state, marker, backup, partial-build, and folder-record I/O for sw_sync."""

import os
import re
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


def drop_marker_accept(dirs: store.AppDirs, marker: dict, names: set[str] | None = None) -> None:
    """Rewrite the installing marker without the names accepted for its build, or without only `names`."""
    rest = {k: v for k, v in marker.items() if k != "accept"}
    if names is not None:
        left = [n for n in marker["accept"]["base"] if n not in names]  # still to be written
        if left:
            rest["accept"] = {**marker["accept"], "base": left}
    statexml.write(marker_path(dirs), rest, old_format={})


def clear_marker(dirs: store.AppDirs) -> None:
    """Remove the installing marker if it exists."""
    statexml.unlink(marker_path(dirs))


def move_marker(src: store.AppDirs, dst: store.AppDirs) -> None:
    """Move the installing marker (both JSON and XML forms) from `src` to `dst`."""
    for a, b in (
        (marker_path(src), marker_path(dst)),
        (statexml.xml_path(marker_path(src)), statexml.xml_path(marker_path(dst))),
    ):
        if store.win_long_path(a).exists():
            os.replace(store.win_long_path(a), store.win_long_path(b))


def load_state(dirs: store.AppDirs) -> dict:
    """Load state.xml (migrating an older Sync's state.json once); return {} when absent."""
    return statexml.read(dirs.state) or {}


def save_state(dirs: store.AppDirs, st: dict) -> None:
    """Persist sync state atomically to state.xml."""
    statexml.write(dirs.state, _plain(st))


def _plain(value):
    """A copy of `value` without the extended-length path prefix in any string: every stored error passes here."""
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return store.plain_text(value) if isinstance(value, str) else value


def read_bytes(path: Path) -> bytes | None:
    """Read raw bytes from `path`, returning None if the file does not exist."""
    try:
        return store.win_long_path(path).read_bytes()
    except FileNotFoundError:
        return None


FOLDER_KEY = re.compile(r"[A-Za-z0-9_-]+")  # a folder's directory name under `folders`
TREES = ("base", "orca")        # a build's folders: Bambu Studio's presets and Orca Slicer's


def partial_stamps(st: dict) -> dict[str, str]:
    """Per tree the build whose install stopped part-way; a record without `trees` (an older Sync's) means both."""
    rec = st.get("partial") if isinstance(st.get("partial"), dict) else {}
    trees = rec.get("trees") if isinstance(rec.get("trees"), dict) else {t: rec.get("stamp") for t in TREES}
    return {t: trees[t] for t in TREES if isinstance(trees.get(t), str)}


def held_reports(st: dict) -> list[dict]:
    """The install reports the Hub refused, oldest first: {stamp, trees, written, install_id, error,
    since (first refused), tried (last sent), old_hub (refused by a Hub without a record per slicer)}."""
    rows = st.get("held_reports")
    return [r for r in rows if isinstance(r, dict) and isinstance(r.get("stamp"), str)
            and isinstance(r.get("trees"), list)] if isinstance(rows, list) else []


def set_held_reports(st: dict, rows: list[dict]) -> None:
    """Keep the refused install reports in `st`; no entry when there are none."""
    if rows:
        st["held_reports"] = rows
    else:
        st.pop("held_reports", None)


def paused_trees(st: dict) -> set[str]:
    """The trees whose uploads a refused install report pauses (D64). One refused by an older Hub pauses nothing: it
    is taken after the Hub's update."""
    return {tree for row in held_reports(st) if not row.get("old_hub") for tree in row["trees"]}


def dismiss_reports(st: dict, shown: list[dict]) -> None:
    """Give up the refused reports `shown`, on the user's word: which build is in which slicer is kept, and the
    uploads they paused are owed."""
    def name(row: dict) -> tuple:
        return row["stamp"], row["trees"], row.get("install_id")

    names, left = [name(row) for row in shown], []
    for row in held_reports(st):
        if name(row) not in names:
            left.append(row)
            continue
        forget_report(st, row)
        for tree, owed in (("base", "live_owed"), ("orca", "orca_live_owed")):
            if tree in row["trees"]:
                st[owed] = True
    set_held_reports(st, left)


def unknown_installs(st: dict) -> list[dict]:
    """Installs on this PC that the Hub does not know: the refused reports, and those no longer sent (one row per
    tree, the newest build: {stamp, trees, written})."""
    return held_reports(st) + _unsent_installs(st)


def _unsent_installs(st: dict) -> list[dict]:
    rows = st.get("unknown_installs")
    return [r for r in rows if isinstance(r, dict) and isinstance(r.get("stamp"), str)
            and isinstance(r.get("trees"), list) and r["trees"]] if isinstance(rows, list) else []


def unknown_stamps(st: dict) -> dict[str, str]:
    """Per tree the newest build whose install the Hub does not know."""
    out: dict[str, str] = {}
    for row in unknown_installs(st):
        for tree in row["trees"]:
            out[tree] = max(out.get(tree, row["stamp"]), row["stamp"], key=stamp_key)
    return out


def forget_report(st: dict, report: dict) -> None:
    """A report that is not sent any more (dismissed, or its build is gone): keep only which build is in which slicer, and what was written."""
    rows = {row["trees"][0]: row for row in _unsent_installs(st)}
    for tree in report["trees"]:
        old, names = rows.get(tree), set((report.get("written") or {}).get(tree) or [])
        if old and stamp_key(old["stamp"]) > stamp_key(report["stamp"]):
            continue
        if old and old["stamp"] == report["stamp"]:
            names |= set((old.get("written") or {}).get(tree) or [])
        rows[tree] = {"stamp": report["stamp"], "trees": [tree], "written": {tree: sorted(names)}}
    if rows:
        st["unknown_installs"] = [rows[tree] for tree in sorted(rows)]


def install_known(st: dict, stamp: str, trees: list[str]) -> None:
    """The Hub took the report of build `stamp`: older installs in the same slicers no longer matter, so an older
    refused report loses those slicers, and goes when none is left. Another refused report of the same build
    stays, because its names count too."""
    rows = []
    for row in held_reports(st):
        if stamp_key(row["stamp"]) < stamp_key(stamp):
            row = {**row, "trees": [t for t in row["trees"] if t not in trees]}
        if row["trees"]:
            rows.append(row)
    set_held_reports(st, rows)
    left = [row for row in _unsent_installs(st)
            if not (row["trees"][0] in trees and stamp_key(row["stamp"]) <= stamp_key(stamp))]
    if left:
        st["unknown_installs"] = left
    else:
        st.pop("unknown_installs", None)


def stamp_key(stamp: str) -> tuple[str, int]:
    """Order of build stamps `YYYYMMDD-HHMMSS[-n]` (as the Hub's)."""
    number = stamp[16:]
    return stamp[:15], int(number) if number.isdigit() else 1


def forget_orca_proof(dirs: store.AppDirs, st: dict) -> None:
    """Orca Slicer uses another preset folder than at the last install: what was written there proves nothing here."""
    clear_partial(dirs, st, ("orca",))
    record = installer.read_record(dirs)
    if record is not None:
        record["edits"].pop("orca", None)
        installer.save_record(dirs, record, snapshot=True)
    installer.drop_snapshot_tree(dirs, "orca")


def keep_partial(dirs: store.AppDirs, st: dict, stamp: str, build_dir: Path, now: float,
                 trees: tuple[str, ...] = TREES) -> None:
    """Atomically store a half-installed build in `dirs.partial` and record it in state. `trees`: the ones its
    install wrote; an earlier half-installed build of the other one stays."""
    earlier = {t: s for t, s in partial_stamps(st).items() if t not in trees and store.win_long_path(dirs.partial / t).is_dir()}
    tmp = Path(tempfile.mkdtemp(prefix=".partial.", suffix=".tmp", dir=store.win_long_path(dirs.base, tree=True)))
    try:
        source = store.win_long_path(build_dir, tree=True)
        shutil.copytree(source, tmp / "partial", ignore=lambda d, names: [
            n for n in names if Path(d) == source and n in TREES and n not in trees])
        for tree in earlier:
            shutil.copytree(store.win_long_path(dirs.partial / tree, tree=True), tmp / "partial" / tree)
        shutil.rmtree(store.win_long_path(dirs.partial, tree=True), ignore_errors=True)
        (tmp / "partial").rename(store.win_long_path(dirs.partial))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    st["partial"] = {"stamp": stamp, "at": now, "trees": {**earlier, **{t: stamp for t in trees}}}
    save_state(dirs, st)


def clear_partial(dirs: store.AppDirs, st: dict, trees: tuple[str, ...] | list[str] = TREES) -> None:
    """Forget the half-installed build of `trees` (those a finished install wrote); the other tree's stays in
    `dirs.partial` and in the state."""
    left = {t: s for t, s in partial_stamps(st).items() if t not in trees and store.win_long_path(dirs.partial / t).is_dir()}
    if not left:
        shutil.rmtree(store.win_long_path(dirs.partial, tree=True), ignore_errors=True)
        st.pop("partial", None)
        return
    for tree in trees:
        shutil.rmtree(store.win_long_path(dirs.partial / tree, tree=True), ignore_errors=True)
    st["partial"] = {"stamp": next(iter(left.values())), "at": st["partial"].get("at"), "trees": left}


def held_dir(sd: store.AppDirs) -> Path:
    """Return a secondary's directory holding the build's version of differing presets."""
    return sd.base / "differing"


def keep_build_copies(sd: store.AppDirs, build_dir: Path, names: list[str]) -> None:
    """Save the build's copy of each differing preset for `apply-updates --folder`."""
    held = held_dir(sd)
    if store.win_long_path(held).exists():
        shutil.rmtree(store.win_long_path(held, tree=True))  # a copy that stays raises, and is named
    if not names:
        return
    store.win_long_path(held).mkdir(parents=True)
    for name in names:
        for suffix in (".json", ".info"):
            src = Path(build_dir) / "base" / f"{name}{suffix}"
            if store.win_long_path(src).is_file():
                shutil.copyfile(store.win_long_path(src), store.win_long_path(held / src.name))


def folder_keys(dirs: store.AppDirs) -> list[str]:
    """Return the secondary folder keys kept under `dirs.base / 'folders'`."""
    base = store.win_long_path(dirs.base / 'folders', tree=True)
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
            "primary's updates are accepted on the server: sudo spoolwarden presets accept-updates.)"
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
    chosen = [n for n in chosen if store.win_long_path(held / f"{n}.json").is_file()]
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
    if not store.win_long_path(base).is_dir():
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
            store.win_long_path(sd.installed / 'base').mkdir(parents=True, exist_ok=True)
            shutil.copyfile(store.win_long_path(base / fname), store.win_long_path(sd.installed / 'base' / fname))
        written.append(name)
        for suffix in (".json", ".info"):
            store.win_long_path(held / f"{name}{suffix}").unlink(missing_ok=True)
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


def _move_snapshot(dirs: store.AppDirs, dest: store.AppDirs, had_one: bool) -> None:
    """Give the old Bambu Studio folder's record its snapshot. The Orca Slicer part stays: it is the proof of what was
    written there, and Orca Slicer did not change. `had_one`: there was a Bambu Studio snapshot when the change began.

    What an earlier time left in the old folder's directory is removed first. While it cannot be removed this raises:
    the change stays unfinished, so what was left is not used and the snapshot is not given up for it."""
    have = store.win_long_path(dirs.installed / 'base').is_dir()
    if had_one and not have:
        installer.drop_snapshot_tree(dirs, "base")  # moved by a run that was stopped here
        return
    if store.win_long_path(dest.installed).exists():
        shutil.rmtree(store.win_long_path(dest.installed, tree=True))
    if not store.win_long_path(dirs.installed / 'orca').is_dir():
        if store.win_long_path(dirs.installed).exists():
            os.replace(store.win_long_path(dirs.installed), store.win_long_path(dest.installed))
        return
    source = store.win_long_path(dirs.installed, tree=True)
    shutil.copytree(source, store.win_long_path(dest.installed, tree=True),
                    ignore=lambda d, names: ["orca"] if Path(d) == source else [])
    installer.drop_snapshot_tree(dirs, "base")


def _backup_names(backups: Path) -> list[str]:
    """The names of the backups kept in `backups`."""
    if not store.win_long_path(backups).is_dir():
        return []
    return sorted(p.name for p in store.win_long_path(backups, tree=True).iterdir())


def _new_names(names: list[str], taken: list[str]) -> dict[str, str]:
    """{name: the name it gets where those in `taken` are in use}, numbered as `_move_backups` does."""
    used, out = set(taken), {}
    for name in names:
        new, n = name, 1
        while new in used:
            n += 1
            new = f"{name}-{n}"
        used.add(new)
        out[name] = new
    return out


def _move_backups(source: Path, target: Path, names: dict[str, str], together: bool = False) -> None:
    """Move every kept backup in `source` into `target`, under the name `names` has for it. None is overwritten or
    deleted: each is renamed into place, and one whose name is taken there gets the next number. `together`: when one cannot be moved, those already moved
    go back, so that an older Sync run now does not find them in a directory it removes."""
    if not store.win_long_path(source).is_dir():
        return
    store.win_long_path(target).mkdir(parents=True, exist_ok=True)
    moved = []  # (where it was, where it is now)
    try:
        for backup in sorted(store.win_long_path(source, tree=True).iterdir()):
            dest, n = target / names.get(backup.name, backup.name), 1
            while os.path.lexists(store.win_long_path(dest)):
                n += 1
                dest = target / f"{backup.name}-{n}"
            os.replace(backup, store.win_long_path(dest, tree=True))
            moved.append((backup, dest))
    except OSError:
        if together:
            for backup, dest in reversed(moved):
                if os.path.lexists(backup):
                    raise FileExistsError(f"backup reappeared during rollback: {backup}")
                os.replace(store.win_long_path(dest, tree=True), backup)
        raise


def _folder_key_of(st: dict) -> str | None:
    """The key of the first Bambu Studio folder as the state names it."""
    folder = st.get("folder")
    return folder.get("key") if isinstance(folder, dict) else None


def _is_key(value: object) -> bool:
    """True for a folder's directory name as `studio.folder_key` (or `unknown-<stamp>`) writes it."""
    return isinstance(value, str) and FOLDER_KEY.fullmatch(value) is not None


def _is_names(value: object) -> bool:
    """True for a note's backups of one folder: names, or {name: new name}, each a plain file name."""
    if not isinstance(value, (list, dict)):
        return False
    names = [*value, *value.values()] if isinstance(value, dict) else value
    return all(isinstance(n, str) and n not in ("", ".", "..") and Path(n).name == n for n in names)


def read_note(dirs: store.AppDirs, st: dict, now: float) -> dict | None:
    """The note of an unfinished change of folder, with every field this version reads. A field that is missing (an
    unreleased build did not write it) or of a wrong type is filled in. None when it does not name the new folder."""
    job = st.get("moving")
    if not isinstance(job, dict) or not isinstance(job.get("new"), dict) or not _is_key(job["new"].get("key")):
        return None
    new = job["new"]["key"]
    if not isinstance(job.get("old_moved"), bool):
        job["old_moved"] = _folder_key_of(st) == new    # the write that says so names the new folder
    if not (job.get("from") is None or _is_key(job["from"])):
        del job["from"]
    # The old folder is the one most often named, by the note and, while its records are not moved, by the state (first,
    # so it wins a tie). A name only one field has is never used: then the backups stay where they are.
    dest = job.get("dest")
    unknown = _is_key(dest) and dest.startswith("unknown-")
    named = [None if job["old_moved"] else _folder_key_of(st),
             None if unknown else dest, job.get("from"), job.get("old_key")]
    votes = [k for k in named if _is_key(k) and k != new]
    sure = [k for k in votes if votes.count(k) > 1]
    job["old_key"] = max(sure, key=sure.count) if sure else None
    job["dest"] = job["old_key"] or (dest if unknown else f"unknown-{format_backup_stamp(now)}")
    old = job.get("old") if isinstance(job.get("old"), dict) else {}
    job["old"] = {k: v for k, v in old.items() if v is None or isinstance(v, str)}
    for key in ("snapshot", "marked"):
        if not isinstance(job.get(key), bool):
            job[key] = True    # not known: what the old folder's directory already holds is then left
    folders = dirs.base / "folders"
    kept = job.get("backups") if isinstance(job.get("backups"), dict) else {}
    if not _is_names(kept.get("old")):
        kept["old"] = _backup_names(dirs.backups) if job["old_key"] and not job["old_moved"] else []
    if not _is_names(kept.get("new")):
        kept["new"] = _backup_names(folders / new / "backups")
    job["backups"] = {which: kept[which] if isinstance(kept[which], dict) else {n: n for n in kept[which]}
                      for which in ("old", "new")}
    return job


def move_still_holds(st: dict) -> bool:
    """True while the state names the first folder the note does: the one the change began from, or the new one once
    the old folder's records are moved. An older Sync does not know the note and may have changed the folder since."""
    job = st["moving"]
    if "from" not in job:               # a note of an unreleased build: either of its two folders
        return _folder_key_of(st) in (job["old_key"], job["new"]["key"])
    return _folder_key_of(st) == (job["new"]["key"] if job["old_moved"] else job["from"])


def _incoming(dirs: store.AppDirs, key: str) -> Path:
    """Outside both places v0.8.2 removes when changing the first folder."""
    if not _is_key(key):
        raise ValueError("invalid backup folder key")
    path = dirs.base / f".incoming-{key}"
    folder = store.win_long_path(path)
    if folder.is_symlink() or (hasattr(folder, "is_junction") and folder.is_junction()):
        raise OSError(f"redirected backup folder: {path}")
    return path


def recover_incoming(dirs: store.AppDirs, st: dict) -> None:
    """Drain a stopped handover before dropping or reconciling its note.

    An older Sync may have changed the first folder in either direction.
    Use the current owner, never a guessed source inferred from backup names.
    """
    job = st["moving"]
    key = job["new"]["key"]
    pending = _incoming(dirs, key)
    if not os.path.lexists(store.win_long_path(pending)):
        return
    primary = _folder_key_of(st) == key
    target = dirs.backups if primary else dirs.base / "folders" / key / "backups"
    _move_backups(pending, target, job["backups"]["new"] if primary else {})
    store.win_long_path(pending).rmdir()


def forget_gone_backups(dirs: store.AppDirs, st: dict) -> list[str]:
    """Take out of the note the backups that are neither where they were nor where the change puts them, and return
    each as "name (its folder)". Those moved with the old folder's records are not looked for again."""
    job = st["moving"]
    folders = dirs.base / "folders"
    new_backups = folders / job["new"]["key"] / "backups"
    if job["old_moved"]:
        pending = [("new", job["new"]["key"], new_backups, dirs.backups)]
    else:
        pending = [("old", job["dest"], dirs.backups, folders / job["dest"] / "backups"),
                   ("new", job["new"]["key"], new_backups, None)]   # none of these has moved yet
    gone = []
    for which, key, source, target in pending:
        names = job["backups"][which]
        for name in [n for n, to in names.items() if not store.win_long_path(source / n).exists()
                     and not (target and store.win_long_path(target / to).exists())]:
            del names[name]
            gone.append(f"{name} ({key})")
    return gone


def migrate_primary_records(
    dirs: store.AppDirs,
    st: dict,
    old_key: str | None,
    old_folder,
    new_folder,
    new_folder_rec: dict,
    now: float,
) -> None:
    """Move top-level install records to `old_key`'s secondary dir and prepare `new_folder` as primary. Only Bambu
    Studio's: what proves the content of Orca Slicer's folder stays.

    The state is written before anything is moved and holds what is under way (`moving`) until all is done. A run that
    finds it (and `move_still_holds`) finishes that change, whatever the other arguments say, and does not repeat a
    step over its own result. The write that says the old folder's records are moved names the new folder."""
    folders = dirs.base / "folders"
    job = read_note(dirs, st, now) if st.get("moving") else None
    if not job:
        pending = _incoming(dirs, new_folder_rec["key"])
        if os.path.lexists(store.win_long_path(pending)):
            raise FileExistsError(f"backup handover has no matching change record: {pending}")
        dest_name = old_key or f"unknown-{format_backup_stamp(now)}"  # the old folder's directory in `folders`
        own = _backup_names(dirs.backups)
        job = {
            "new": new_folder_rec,
            "old_key": old_key,
            "dest": dest_name,
            "from": _folder_key_of(st),   # the folder the state named when the change began
            "backups": {                  # each kept backup to move: {its name: the name it gets}
                "old": _new_names(own if old_key else [], _backup_names(folders / dest_name / "backups")),
                # backups of an unknown old folder stay where they are, so their names are taken
                "new": _new_names(_backup_names(folders / new_folder_rec["key"] / "backups"), [] if old_key else own),
            },
            "snapshot": store.win_long_path(dirs.installed / 'base').is_dir(),
            "old": {
                "variant": old_folder.variant if old_folder else None,
                "user_id": old_folder.user_id if old_folder else None,
                "root": str(old_folder.root) if old_folder else None,
            },
            "marked": read_marker(dirs) is not None,  # an install was interrupted
            "old_moved": False,           # the old folder's records are in its directory
        }
        st["moving"] = job
    save_state(dirs, st)  # a state that cannot be written: nothing is moved
    old_key, new_folder_rec = job["old_key"], job["new"]
    record = installer.read_record(dirs)
    if record is not None:
        installer.save_record(dirs, record)     # its copy in the snapshot moves away
    if not job["old_moved"]:
        dest = store.AppDirs(folders / job["dest"])
        dest.ensure()
        if store.win_long_path(held_dir(dest)).exists():  # while a copy stays, the change waits and names it
            shutil.rmtree(store.win_long_path(held_dir(dest), tree=True))
        # A downgrade must never see the new folder named as primary while
        # its only copies are still in the directory it will delete on return.
        # Take custody before disturbing the old records. A held backup leaves
        # the previous primary intact, including its normal retention history.
        incoming = folders / new_folder_rec["key"] / "backups"
        if old_key:
            _move_backups(incoming, _incoming(dirs, new_folder_rec["key"]), {}, together=True)
        try:
            _move_snapshot(dirs, dest, job["snapshot"])
            if not job["marked"]:
                clear_marker(dest)  # left from earlier
            # An interrupted install may have written to Orca Slicer too: its marker stays here for that part alone, and
            # one that an Orca Slicer run has finished since is not written again.
            marker = read_marker(dirs)
            if marker is not None and marker.get("trees") != ["orca"]:
                if marker.get("orca", True) is False:
                    move_marker(dirs, dest)
                else:
                    statexml.write(marker_path(dest), marker, old_format={})
                    statexml.write(marker_path(dirs), {**marker, "trees": ["orca"]}, old_format={})
            inst = st.get("installed")
            if old_key:
                _move_backups(dirs.backups, dest.backups, job["backups"]["old"], together=True)
                rec = {**job["old"], "differing": list(st.get("differing") or [])}
                if isinstance(inst, dict) and inst.get("stamp"):
                    rec["installed"] = {"stamp": inst["stamp"], "at": inst.get("at")}
            else:
                rec = {"installed": inst} if isinstance(inst, dict) else {}
            save_state(dest, rec)
        except BaseException:
            # On an orderly interruption give the incoming folder its own
            # history back. On process loss the durable note does this on retry.
            if old_key:
                recover_incoming(dirs, st)
            raise

    # The second test: an unreleased build noted the old records as moved before it named the new folder.
    if not job["old_moved"] or _folder_key_of(st) != new_folder_rec["key"]:
        clear_partial(dirs, st, ("base",))
        held = []                                   # a refused report of the old folder says nothing about the new one
        for row in held_reports(st):
            trees = [t for t in row["trees"] if t != "base"]
            written = row.get("written")
            if trees:
                held.append({**row, "trees": trees, "written": {t: v for t, v in written.items() if t in trees}
                             if isinstance(written, dict) else None})
        set_held_reports(st, held)
        st["unknown_installs"] = [row for row in _unsent_installs(st) if row["trees"] != ["base"]]
        if not st["unknown_installs"]:
            st.pop("unknown_installs")
        (st.get("owed_secondaries") or {}).pop(new_folder_rec["key"], None)  # its first sync: nothing is replaced
        (st.get("owed_secondaries_build") or {}).pop(new_folder_rec["key"], None)
        for key in ("installed", "stale", "live_owed", "requested", "differing"):
            st.pop(key, None)
        st["fresh_owed"] = True
        st["folder"] = new_folder_rec
        job["old_moved"] = True
        save_state(dirs, st)  # before the new folder's backups come in: the old ones are not looked for again

    recover_incoming(dirs, st)
    new_dir = store.AppDirs(folders / new_folder_rec["key"])
    if store.win_long_path(new_dir.base).is_dir():
        _move_backups(new_dir.backups, dirs.backups, job["backups"]["new"])  # raises before the folder goes if one stays behind
        shutil.rmtree(store.win_long_path(new_dir.base, tree=True), ignore_errors=True)

    if record is not None:
        installer.save_record(dirs, {key: {t: v for t, v in trees.items() if t != "base"} for key, trees in record.items()},
                              snapshot=True)
    st.pop("moving")
    save_state(dirs, st)

