"""Preset/profile diffing, snapshot matching, and accepted-update filtering for sw_sync."""

from pathlib import Path

from . import inapp, installer, statexml, store, sync_io, sync_slicers
from .studio import OrcaFolders, StudioFolders


def tree_changed(snap: Path, live: Path) -> bool:
    """Return True if any generated preset in `snap` differs from `live` by `inapp.diff` or is missing."""
    if not store.win_long_path(snap).is_dir():
        return False
    for p in sorted(store.win_long_path(snap, tree=True).glob("*.json")):
        try:
            old = inapp.load(p)
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        target = live / p.name
        if not store.win_long_path(target).exists():
            return True
        try:
            now = inapp.load(target)
        except (OSError, UnicodeDecodeError, ValueError):
            return True
        if inapp.diff(old, now):
            return True
    return False


def changed_since_install(
    dirs: store.AppDirs,
    folders: StudioFolders | None,
    orca: OrcaFolders | None,
    *,
    orca_on: bool,
    check_orca: bool = True,
) -> bool:
    """Return True if a generated preset differs from its live copy or is gone."""
    bambu = sync_slicers.get_adapter("bambu")
    if folders is not None and tree_changed(
        sync_slicers.snapshot_preset_dir(bambu, dirs.installed),
        sync_slicers.live_preset_dir(bambu, folders.user_filament),
    ):
        return True
    if check_orca and orca_on and orca is not None:
        orca_adapter = sync_slicers.get_adapter("orca")
        return tree_changed(
            sync_slicers.snapshot_preset_dir(orca_adapter, dirs.installed),
            sync_slicers.live_preset_dir(orca_adapter, orca.user_filament),
        )
    return False


def snapshot_owner(
    dirs: store.AppDirs,
    primary: StudioFolders,
    others: list[StudioFolders],
) -> StudioFolders | None:
    """Return the folder that owns the install snapshot, or None if no folder holds any of its presets."""
    bambu = sync_slicers.get_adapter("bambu")
    snap = sync_slicers.snapshot_preset_dir(bambu, dirs.installed)
    files = sorted(store.win_long_path(snap, tree=True).glob("*.json")) if store.win_long_path(snap).is_dir() else []
    if not files or not others:
        return primary

    def score(folder: StudioFolders) -> tuple[int, int]:
        same = present = 0
        live_dir = sync_slicers.live_preset_dir(bambu, folder.user_filament)
        for p in files:
            live = live_dir / p.name
            if not store.win_long_path(live).is_file():
                continue
            present += 1
            try:
                a, b = inapp.load(p), inapp.load(live)
            except (OSError, UnicodeDecodeError, ValueError):
                continue
            same += not inapp.diff(a, b) and not inapp.diff(b, a)
        return same, present

    mine = score(primary)
    best = max(others, key=score)
    top = score(best)
    if mine >= top and mine[1] > 0:
        return primary
    return best if top[1] > 0 else None


def accepted_hashes(state: dict, here: str, kind: str = "live") -> set[str]:
    """Return live hashes that mean 'built from exactly these live presets'."""
    out = {here}
    rec = (state.get("uploaded") or {}).get(kind) or {}
    if rec.get("local") == here and rec.get("server"):
        out.add(rec["server"])
    return out


def accepted_updates_for_stamp(
    server: dict,
    stamp: str,
    *,
    has_bambu: bool,
    orca_on: bool,
) -> dict[str, list[str]]:
    """Return the owner-accepted updates for `stamp`, filtered to active trees."""
    acc = server.get("accepted_updates")
    if not isinstance(acc, dict) or acc.get("stamp") != stamp:
        return {}
    out: dict[str, list[str]] = {}
    for tree in ("base", "orca"):
        names = acc.get(tree)
        if tree == "base" and not has_bambu:
            continue
        if tree == "orca" and not orca_on:
            continue
        if isinstance(names, list) and any(isinstance(n, str) for n in names):
            out[tree] = sorted(n for n in names if isinstance(n, str))
    return out


def without_held(state: dict, stamp: str, accept: dict[str, list[str]]) -> dict[str, list[str]]:
    """Filter `accept` down to updates not written yet: the Hub still lists those of a report it refused."""
    done = {tree: {n for row in sync_io.unknown_installs(state) if row["stamp"] == stamp
                   for n in (row.get("written") or {}).get(tree) or []} for tree in accept}
    left = {tree: [n for n in names if n not in done[tree]] for tree, names in accept.items()}
    return {tree: names for tree, names in left.items() if names}


def without_unproven(dirs: store.AppDirs, stamp: str, accept: dict[str, list[str]]) -> dict[str, list[str]]:
    """Filter `accept` down to updates that are not known to wait: the install of `stamp` left these presets as they
    are, because the acceptance is older than the edits it found there (installer._settle_unproven)."""
    record = installer.read_record(dirs) or {"stamps": {}, "edits": {}}
    wait = {tree: {n for n, row in (record["edits"].get(tree, {}).get("unproven") or {}).items() if row["accepted"]
                   and row["accepted"] != installer.UNSEEN and record["stamps"].get(tree) == stamp} for tree in accept}
    left = {tree: [n for n in names if n not in wait[tree]] for tree, names in accept.items()}
    return {tree: names for tree, names in left.items() if names}


stamp_key = sync_io.stamp_key       # order of build stamps


def installed_here(state: dict, server: dict, dirs: store.AppDirs, stamp: str, tree: str) -> bool:
    """Return True if build `stamp` is installed in `tree` ("base" or "orca"): the Hub has its report, or refused
    it (this PC knows that the build is in). An older Hub has one stamp for both slicers; then this PC's own record
    says whether Orca Slicer has it."""
    if any(row["stamp"] == stamp and tree in row["trees"] for row in sync_io.unknown_installs(state)):
        return True
    rows = server.get("installed_trees")
    if isinstance(rows, dict):
        return (rows.get(tree) or {}).get("stamp") == stamp
    return (server.get("installed") or {}).get("stamp") == stamp and (
        tree == "base" or orca_went_in(state, dirs, stamp))


def installs_unknown_to_hub(state: dict, server: dict, dirs: store.AppDirs) -> set[str]:
    """The trees whose last install the Hub does not know: its report was refused, or the Hub names no build there or
    an older one than this PC's record (the PC stopped, or lost its state, before the report)."""
    out = set(sync_io.unknown_stamps(state))
    record = installer.read_record(dirs)
    stamps = record["stamps"] if record is not None else {}
    if record is None and not state.get("installed"):           # an older Sync's install, and its state is gone
        meta = statexml.read(dirs.installed / "BUILD.json")
        stamp = meta.get("stamp") if isinstance(meta, dict) else None
        stamps = {t: stamp for t in sync_io.TREES if isinstance(stamp, str) and store.win_long_path(dirs.installed / t).is_dir()}
    rows = server.get("installed_trees")
    for tree, stamp in stamps.items():
        row = rows.get(tree) if isinstance(rows, dict) else server.get("installed")
        known = row.get("stamp") if isinstance(row, dict) else None
        if not isinstance(known, str) or stamp_key(known) < stamp_key(stamp):
            out.add(tree)
    return out


def orca_went_in(state: dict, dirs: store.AppDirs, stamp: str) -> bool:
    """Return True if this PC already installed build `stamp`'s orca/ tree."""
    inst = state.get("installed") or {}
    if inst.get("stamp") == stamp and isinstance(inst.get("trees"), list):
        return "orca" in inst["trees"] or inst.get("orca_synced") is True
    return store.win_long_path(dirs.installed / "orca").is_dir()


def unapplied_secondary_accepted(state: dict, stamp: str, accept: dict[str, list[str]]) -> dict[str, list[str]]:
    """Filter `accept` down to updates not yet recorded in `state['local_accepted']` for `stamp`."""
    done = state.get("local_accepted") or {}
    done_for_stamp = done if isinstance(done, dict) and done.get("stamp") == stamp else {}
    unapplied = {
        tree: [n for n in names if n not in set(done_for_stamp.get(tree) or ())]
        for tree, names in accept.items()
    }
    return {tree: names for tree, names in unapplied.items() if names}


def find_edited_presets(build_tree: Path, live_tree: Path, backup_tree: Path | None) -> list[str]:
    """Return stems of presets in `build_tree` modified in `live_tree` since `backup_tree`."""
    edited: list[str] = []
    for p in sorted(store.win_long_path(build_tree, tree=True).glob("*.json")):
        now = sync_io.read_bytes(live_tree / p.name)
        if now == p.read_bytes():
            continue
        if backup_tree is not None and store.win_long_path(backup_tree).is_dir() and now == sync_io.read_bytes(backup_tree / p.name):
            continue
        edited.append(p.stem)
    return edited
