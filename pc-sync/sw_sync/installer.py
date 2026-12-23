"""Installs a downloaded build into the live Bambu Studio user folder, and its Orca Slicer tree into the live
Orca Slicer user folder (port of install.py).

A build holds `base/` (Bambu Studio, installed into <user filament>/base) and may hold `orca/` (Orca Slicer,
installed flat into Orca's user filament folder). The Orca tree is installed only when this PC has Orca
Slicer (`orca` given); otherwise it is left out, also from the snapshot. Each target gets the same checks.

Order (each check runs before anything is written):
  1. the staged names come from build_dir/base and build_dir/orca;
  2. untrusted G-code: for Bambu Studio every value of a key containing "gcode" must equal a value from this
     PC's system filament presets, a value of the installed snapshot (dirs.installed: this PC accepted it
     once, e.g. the owner's G-code edit carried after an app reset), or the live preset's current value; for
     Orca Slicer (whose presets inherit their G-code from `@System`) a "gcode" key is only allowed with the
     live preset's current value (the builder never writes G-code of its own);
  3. a preset edited or deleted in the app after the build was made refuses the install
     (unless more than a quarter of the installed presets vanished at once: an app reset); a live
     value equal to the copy in dirs.partial (a build whose install stopped part-way, ) was
     written by that install, not typed in the app, so it is not an edit (the server agrees); nor is
     a live value equal to the build's own record of the in-app values it carried (BUILD.json
     `inapp`, `orca_inapp` for Orca: the build saw it, e.g. a "nil" it filled in); a preset the build
     brought back on `profiles restore-deleted` (BUILD.json `restored`, `orca_restored`) is not a deletion;
     into a secondary folder (`secondary`, another Bambu Studio folder of this PC, which cannot ask for a
     rebuild) nothing is refused here: a preset edited there since its last install is held (never written over,
     accepted or not) and one deleted there is skipped (not written again);
     for a slicer whose last install report the Hub refused (`keep`) nothing is refused either: the Hub cannot know
     such an edit, so every later build would lack it. The preset stays as the owner has it, an accepted update is
     written with the owner's values in it, a deleted preset is not written again, and the rest goes in. These
     edits are returned (`edits`) and passed in again next time, because the snapshot then holds them. With no
     snapshot of that slicer nothing tells an edit from a value written here: each value that is not the build's stays
     too, but as `unproven`, and the next acceptance of the preset's update replaces it (_settle_unproven);
  4. Bambu Studio (and Orca Slicer, when its tree is installed) must not be running; this is checked again
     right before the first write, and if one runs then nothing is written, not even the backup;
  5. the user filament folders (which must exist) are backed up to dirs.backups/<stamp> and
     dirs.orca_backups/<same name> (the 5 newest of each are kept); a backup that fails part-way is removed
     and the install refused;
  6. only presets the slicer does not have yet are copied in (the owner's rule, 2026-11-06: never replace one
     that exists, only add new ones). A preset exists when its file is there (names compared NFC + casefolded) or
     another .json there holds the same preset `name` (for Bambu Studio also in filament/ itself, where the owner's
     inheriting presets live: those are never written over); it is left exactly as it is (`kept`, `kept_orca`) unless
     the owner accepted its update on the server (`accept`, {"base"|"orca": [names]}): then it is written over
     that existing file (after the backup); this is the only path that overwrites a preset. Each written .json
     gets its .info, keeping a live cloud setting_id; every file goes to a sibling `.<name>.fktmp` first and is
     renamed over the target, so a crash never leaves a half-written preset (leftover temp files are removed at
     the start of this phase);
     The kept presets whose live copy differs from the build's (inapp.diff, either way; an inheriting preset in
     filament/ always) are returned as `differing`, to be listed;
  7. nothing is ever deleted: presets no longer built but still live are returned as `stale` /
     `stale_orca` (they are deleted in the app, never on disk);
  8. dirs.installed is replaced with what the slicers now hold (temp dir + rename): the build, with a kept
     preset's own live .json in place of the build's copy (the owner's file: its G-code counts as theirs) and no
     copy at all of a preset that lives under another file name (it is not ours to diff); an orca/ tree not
     installed this time keeps the previous snapshot's orca/ (B-I1: Orca edits are still diffed against what
     Orca holds).
"""
import hashlib
import json
import os
import shutil
import tempfile
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import inapp, statexml, studio
from .store import AppDirs, plain_text, win_long_path
from .studio import OrcaFolders, StudioFolders

KEEP_BACKUPS = 5
STUDIO_RUNNING = "Bambu Studio is running"
ORCA_RUNNING = "Orca Slicer is running"
TMP_SUFFIX = ".fktmp"
KEPT = "KEPT.json"              # dirs.installed/KEPT.json {"base": [names]}: snapshot copies that are the folder's own
EDITS = "EDITS.json"            # dirs.installed/EDITS.xml: the snapshot's copy of dirs.edits (read_record)
ANY = object()                  # _write_live: write over whatever is there
BAMBU, ORCA = "Bambu Studio", "Orca Slicer"
UNSEEN = "unseen"               # `accepted` of an unproven edit that no install has dealt with yet
# keys the Hub leaves out of the hash of an accepted update (its profiles.updates STATUS_IGNORE)
HASH_IGNORE = {"updated_time", "setting_id", "user_id", "base_id", "is_custom_defined", "instantiation"}


class Refused(Exception):
    """The install was not done; nothing was written. `.reason` says why, `.code` is a short tag."""

    def __init__(self, reason: str, code: str = "refused"):
        super().__init__(reason)
        self.reason = reason
        self.code = code


@dataclass
class InstallResult:
    installed: list[str]        # written this time (new, or an accepted update)
    stale: list[str]
    backup: Path | None
    installed_orca: list[str] = field(default_factory=list)
    stale_orca: list[str] = field(default_factory=list)
    backup_orca: Path | None = None
    kept: list[str] = field(default_factory=list)          # already in the slicer: left as they are
    kept_orca: list[str] = field(default_factory=list)
    differing: list[str] = field(default_factory=list)     # kept Bambu Studio presets that differ from the build's
    skipped: list[str] = field(default_factory=list)       # secondary: deleted there since its install, not re-added
    skipped_orca: list[str] = field(default_factory=list)  # secondary: deleted in Orca since its install, not re-added
    edits: dict = field(default_factory=dict)              # {tree: {"edited": {name: {key: the build's value}}, "deleted": [names], "unproven": ...}}: not in the build
    holding: dict = field(default_factory=dict)            # {tree: [names]}: kept, the build's copy apart from those edits


def read_info(path: Path) -> dict:
    d = {}
    plp = win_long_path(path)
    if plp.exists():
        try:
            text = plp.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            text = plp.read_text(encoding="utf-8", errors="replace")
        for line in text.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                d[k.strip()] = v.strip()
    return d


def _key(v) -> str:
    return json.dumps(v, sort_keys=True)


def _names(folder: Path) -> list[str]:
    flp = win_long_path(folder, tree=True)
    if not flp.is_dir():
        return []
    return sorted(p.stem for p in flp.iterdir() if p.suffix.casefold() == ".json" and p.is_file())


def _load_or_none(path: Path) -> dict | None:
    """The preset at path, None when missing; Refused when present but unreadable."""
    plp = win_long_path(path)
    if not plp.exists():
        return None
    try:
        return inapp.load(plp)
    except (OSError, UnicodeDecodeError, ValueError) as e:
        raise Refused(f"could not read {path}: {plain_text(e)}") from None


def _bytes_or_none(path: Path) -> bytes | None:
    try:
        return win_long_path(path).read_bytes()
    except FileNotFoundError:
        return None


def read_record(dirs: AppDirs) -> dict | None:
    """{"stamps": {tree: the installed build}, "edits": as InstallResult.edits}: the owner's edits that the installed
    build lacks. Saved before an install writes to a slicer, and again in the snapshot: the copy there counts when
    the file is missing or not readable. None without either (nothing installed, or by an older Sync, which installs
    no build that lacks an edit). `unproven` (only when there are any): {name: {"keys": [those of `edited` that may as
    well be values written here], "accepted": the hash of the update whose acceptance is older than this entry}}."""
    raw = None
    for path in (dirs.edits, dirs.installed / EDITS):
        raw = raw or statexml.read(path, keep_old_form=False)
    if raw is None:
        return None
    stamps, edits = (raw.get(key) if isinstance(raw.get(key), dict) else {} for key in ("stamps", "edits"))
    out = {"stamps": {tree: stamp for tree, stamp in stamps.items() if isinstance(stamp, str)}, "edits": {}}
    for tree, rec in edits.items():
        edited, deleted = (rec.get("edited"), rec.get("deleted")) if isinstance(rec, dict) else (None, None)
        out["edits"][tree] = {
            "edited": {n: keys for n, keys in edited.items() if isinstance(keys, dict)} if isinstance(edited, dict) else {},
            "deleted": [n for n in deleted if isinstance(n, str)] if isinstance(deleted, list) else []}
        known = out["edits"][tree]["edited"]
        unproven = _read_unproven(rec.get("unproven") if isinstance(rec, dict) else None, known)
        if unproven:
            out["edits"][tree]["unproven"] = unproven
    return out


def _read_unproven(raw, edited: dict) -> dict:
    """The `unproven` part of a record. One saved without it has no value of the build for such a key."""
    if not isinstance(raw, dict):
        raw = {n: {"keys": [k for k, v in keys.items() if v is None], "accepted": UNSEEN} for n, keys in edited.items()}
    out = {}
    for name, row in raw.items():
        keys = row.get("keys") if isinstance(row, dict) else None
        keys = [k for k in keys if k in edited.get(name, {})] if isinstance(keys, list) else []
        if keys:
            accepted = row.get("accepted")
            out[name] = {"keys": keys, "accepted": accepted if isinstance(accepted, str) else None}
    return out


def _write_record(path: Path, record: dict) -> None:
    edits = {tree: {"unproven": {}, **rec} for tree, rec in record["edits"].items()}
    statexml.write(path, {**record, "edits": edits}, keep_old_form=False)


def save_record(dirs: AppDirs, record: dict, snapshot: bool = False) -> None:
    """`snapshot`: its copy too (an install writes that one with the snapshot)."""
    _write_record(dirs.edits, record)
    if snapshot and win_long_path(dirs.installed).is_dir():
        _write_record(dirs.installed / EDITS, record)


def recover_snapshot(dirs: AppDirs) -> None:
    """A stop between the two renames of _replace_installed left no snapshot: the finished one is put in place."""
    installed_lp = win_long_path(dirs.installed)
    for work in sorted(win_long_path(dirs.base, tree=True).glob(".installed.*.tmp")):
        if (work / "old").is_dir() and (work / "installed").is_dir() and not installed_lp.exists():
            (work / "installed").rename(installed_lp)
        shutil.rmtree(work, ignore_errors=True)


def drop_snapshot_tree(dirs: AppDirs, tree: str) -> None:
    """Remove one slicer's part of the snapshot, in one step."""
    tree_lp = win_long_path(dirs.installed / tree)
    if tree_lp.is_dir():
        work = Path(tempfile.mkdtemp(prefix=".installed.", suffix=".tmp", dir=win_long_path(dirs.base, tree=True)))
        tree_lp.rename(win_long_path(work / tree))
        shutil.rmtree(win_long_path(work), ignore_errors=True)
    if tree == "base":
        statexml.unlink(dirs.installed / KEPT)


def trusted_gcode(system_filament: Path, *more: Path) -> set[str]:
    """Every G-code value in this PC's Bambu Studio system filament presets (and in the `more` folders, e.g. the
    installed snapshot's base/: the builds this PC accepted, and the owner's own presets it kept). A kept preset's
    G-code counts because it is the owner's own file, already in their slicer: a build can only repeat G-code the
    owner has, never bring new G-code in."""
    ok = set()
    for folder in (system_filament, *more):
        flp = win_long_path(folder, tree=True)
        if not flp.is_dir():
            continue
        for f in flp.iterdir():
            if f.suffix.casefold() == ".json" and f.is_file():
                try:
                    d = inapp.load(win_long_path(f))
                except (OSError, UnicodeDecodeError, ValueError):
                    continue
                ok.update(_key(v) for k, v in d.items() if "gcode" in k.lower())
    return ok


def _build_meta(build_dir: Path, prefix: str = "") -> tuple[dict[str, dict], set[str]]:
    """(BUILD.json `<prefix>inapp`: {preset: {key: value}}, casefolded `<prefix>restored` names); empty when absent."""
    m = statexml.read(build_dir / "BUILD.json")         # BUILD.xml, or an older Hub's BUILD.json
    if not isinstance(m, dict):
        return {}, set()
    rec = m.get(f"{prefix}inapp")
    rec = {n: v for n, v in rec.items() if isinstance(n, str) and isinstance(v, dict)} if isinstance(rec, dict) else {}
    restored = m.get(f"{prefix}restored")
    restored = {n.casefold() for n in restored if isinstance(n, str)} if isinstance(restored, list) else set()
    return rec, restored


def untrusted_gcode(new: dict, live: dict | None, trusted: set[str]) -> list[str]:
    """G-code keys of a staged preset whose value is neither a trusted one nor the live copy's."""
    keys = [k for k, v in new.items() if "gcode" in k.lower() and _key(v) not in trusted]
    if keys and live is not None:
        keys = [k for k in keys if _key(live.get(k)) != _key(new[k])]
    return keys


def _backup(user_filament: Path, backups: Path, stamp: str, prune: bool = True) -> Path:
    """Copy user_filament to backups/<stamp>[-n]; `prune` then keeps the KEEP_BACKUPS newest."""
    win_long_path(backups).mkdir(parents=True, exist_ok=True)
    dest, n = backups / stamp, 1
    while win_long_path(dest).exists():
        n += 1
        dest = backups / f"{stamp}-{n}"
    try:
        shutil.copytree(win_long_path(user_filament, tree=True), win_long_path(dest, tree=True))
    except OSError as e:
        shutil.rmtree(win_long_path(dest, tree=True), ignore_errors=True)  # a partial backup must not count as one of the 5
        raise Refused(f"could not back up {user_filament} to {dest} ({plain_text(e)}); nothing was installed") from None
    if prune:
        _prune(backups)
    return dest


def _prune(backups: Path) -> None:
    for old in sorted(p for p in win_long_path(backups, tree=True).iterdir() if p.is_dir())[:-KEEP_BACKUPS]:
        shutil.rmtree(win_long_path(old, tree=True))


def _write_live(target: Path, data: bytes, expected=ANY) -> bool:
    """Write target via a sibling temp file + os.replace, so a live preset is never half-written. `expected`: the
    content the install was planned with (None: no file); when the file holds something else by now, it stays, and
    the result is False."""
    tmp = target.with_name(f".{target.name}{TMP_SUFFIX}")
    tmp_lp, target_lp = win_long_path(tmp), win_long_path(target)
    try:
        with open(tmp_lp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if expected is not ANY and _bytes_or_none(target) != expected:
            tmp_lp.unlink()
            return False
        os.replace(tmp_lp, target_lp)
        return True
    except BaseException:
        try:
            tmp_lp.unlink()
        except OSError:
            pass
        raise


def _info_bytes(d: dict) -> bytes:
    return "".join(f"{k} = {v}\n" for k, v in d.items()).encode("utf-8")


def _remove_leftover_tmp(live: Path) -> None:
    """Temp files a crashed earlier run left behind (only ours: dot-prefixed, .fktmp)."""
    for p in win_long_path(live, tree=True).iterdir():
        if p.name.startswith(".") and p.name.endswith(TMP_SUFFIX) and p.is_file():
            p.unlink()


def _replace_installed(build_dir: Path, dirs: AppDirs, skip: tuple[str, ...] = (), targets=(),
                       record: dict | None = None) -> None:
    """dirs.installed becomes what the slicers hold now: a copy of the build, with each target's kept presets
    swapped for their live copy as the install read it, so a later edit shows as one (or dropped when they live
    under another file name); a `skip`ped tree (not
    installed here) keeps the previous snapshot's copy, if any: it is still what the app holds (the server's
    Orca snapshot too, ). `record`: the record of the owner's edits, saved with it."""
    dirs.ensure()
    work = Path(tempfile.mkdtemp(prefix=".installed.", suffix=".tmp", dir=win_long_path(dirs.base, tree=True)))
    try:
        new = work / "installed"
        top = win_long_path(build_dir, tree=True)
        shutil.copytree(top, win_long_path(new), ignore=lambda d, names: [n for n in names if Path(d) == top and n in skip])
        for tree in skip:
            prev_tree = win_long_path(dirs.installed / tree, tree=True)
            if prev_tree.is_dir():
                shutil.copytree(prev_tree, win_long_path(new / tree))
        for t in targets:
            for name, data in t.merged.items():
                win_long_path(new / t.tree / f"{name}.json").write_bytes(data)
            for name in t.deleted:                          # the owner's deletion, kept in the sync's own record
                for suffix in (".json", ".info"):
                    win_long_path(new / t.tree / f"{name}{suffix}").unlink(missing_ok=True)
            for name, fname in sorted(t.write.items()):    # an accepted update written over another file
                if not _own_copy(name, fname):
                    for suffix in (".json", ".info"):
                        win_long_path(new / t.tree / f"{name}{suffix}").unlink(missing_ok=True)
            for name, fname in sorted(t.kept.items()):
                for suffix in (".json", ".info"):
                    win_long_path(new / t.tree / f"{name}{suffix}").unlink(missing_ok=True)
                if _own_copy(name, fname) and fname in t.seen:
                    win_long_path(new / t.tree / fname).write_bytes(t.seen[fname])
        for t in targets:                                   # whose each snapshot copy is (an accepted update may
            if t.tree == "base":                            # only replace one the kit wrote, in a secondary)
                own = sorted(n for n in t.kept if n not in t.proven)
                statexml.write(new / KEPT, {"base": own}, 0o644, old_format={})    # v0.6.2: compact json.dumps; hash recorded
        if record is not None:
            _write_record(new / EDITS, record)
        old = work / "old"
        installed_lp, old_lp, new_lp = win_long_path(dirs.installed), win_long_path(old), win_long_path(new)
        if installed_lp.exists():
            installed_lp.rename(old_lp)
        try:
            new_lp.rename(installed_lp)
        except OSError:
            if old_lp.exists() and not installed_lp.exists():
                old_lp.rename(installed_lp)
            raise
    finally:
        shutil.rmtree(win_long_path(work), ignore_errors=True)


@dataclass
class _Target:
    app: str                    # BAMBU or ORCA
    tree: str                   # "base" or "orca": the build's and the snapshot's folder
    stage: Path
    live: Path                  # where the presets go
    snap: Path
    half: Path
    staged: list[str] = field(default_factory=list)
    new: dict = field(default_factory=dict)
    stale: list[str] = field(default_factory=list)
    write: dict = field(default_factory=dict)       # name -> the live file stem it is written to
    kept: dict = field(default_factory=dict)        # name -> the live file stem that holds it (left as it is)
    hold: set = field(default_factory=set)          # secondary: edited there since its install (never written over)
    proven: set = field(default_factory=set)        # unchanged since the kit wrote it (the snapshot says so)
    gone: set = field(default_factory=set)          # secondary: deleted there since its install (not brought back)
    skipped: list = field(default_factory=list)
    keep_edits: bool = False                        # the Hub has no report of the last install: its builds lack edits
    edited: dict = field(default_factory=dict)      # name -> {key of the owner's value that this build lacks: the build's value}
    unproven: dict = field(default_factory=dict)    # name -> {"keys", "accepted"}: the part of `edited` without a proof (read_record)
    deleted: set = field(default_factory=set)       # deleted by the owner, still in this build (not brought back)
    merged: dict = field(default_factory=dict)      # name -> an accepted update with the owner's values in it (bytes)
    seen: dict = field(default_factory=dict)        # live file name -> its content as the checks read it


def fold(name: str) -> str:
    """How preset names are compared: Unicode NFC, then casefolded (the server's profiles.updates does the same)."""
    return unicodedata.normalize("NFC", name).casefold()


def _existing(folder: Path) -> tuple[dict[str, str], dict[str, str]]:
    """({folded file stem: real file name}, {folded preset `name`: real file name}) of the .json files in a folder."""
    by_file, by_name = {}, {}
    flp = win_long_path(folder, tree=True)
    if not flp.is_dir():
        return by_file, by_name
    for p in sorted(flp.iterdir()):
        if p.suffix.casefold() != ".json" or not p.is_file():
            continue
        by_file.setdefault(fold(p.stem), p.name)
        try:
            n = inapp.load(win_long_path(p)).get("name")
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if isinstance(n, str) and n:
            by_name.setdefault(fold(n), p.name)
    return by_file, by_name


ROOT = "\0root"                 # t.kept value: the preset lives in Bambu Studio's filament/ root, never written


def _seen(t: _Target, name: str, fname: str) -> bool:
    """The content of the live file that an accepted update replaces is known. The checks read `<name>.json`; another
    file of the same preset is read here."""
    if fname not in t.seen and not _own_copy(name, fname):
        raw = _bytes_or_none(t.live / fname)
        if raw is not None:
            t.seen[fname] = raw
    return fname in t.seen


def _live_preset(t: _Target, name: str) -> dict | None:
    """The live preset, None when missing; its content is kept in t.seen. Refused when it is not readable."""
    path = t.live / f"{name}.json"
    try:
        raw = _bytes_or_none(path)
        if raw is None:
            return None
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
    except (OSError, UnicodeDecodeError, ValueError) as e:
        raise Refused(f"could not read {path}: {plain_text(e)}") from None
    t.seen[path.name] = raw
    return data


def _plan(t: _Target, accept: dict | None, root: Path | None = None, secondary: bool = False) -> None:
    """Step 6's plan for one target: what is written (new presets, accepted updates) and what is kept. `root`:
    Bambu Studio's filament/ folder, where the user presets that inherit a system preset live (base/ holds the
    flattened ones it writes): a preset of the same name there is the owner's and is never written over, accepted
    or not (a base/ copy would make two presets of one name)."""
    ok = {fold(n) for n in (accept or {}).get(t.tree, []) if isinstance(n, str)}
    by_file, by_name = _existing(t.live)
    top_file, top_name = _existing(root) if root is not None else ({}, {})
    for name in t.staged:
        key = fold(name)
        fname = by_file.get(key) or by_name.get(key)
        if name in t.gone:
            t.skipped.append(name)
        elif fname is None and (key in top_file or key in top_name):
            t.kept[name] = ROOT
        elif fname is None:
            t.write[name] = f"{name}.json"
        elif key in ok and name not in t.hold and (not secondary or name in t.proven) and _seen(t, name, fname):
            t.write[name] = fname           # in a secondary only over a preset the kit wrote there (never the owner's)
        else:
            t.kept[name] = fname


def _read_kept(installed: Path) -> set[str] | None:
    """The snapshot's KEPT.json names (copies that are the folder's own files, not the kit's); None for a snapshot
    from before that record (in a secondary that proves nothing; in the primary a copy equal to the live file
    counts as the kit's)."""
    d = statexml.read(installed / KEPT)
    if d is None:
        return None
    names = d.get("base") if isinstance(d, dict) else None
    return {n for n in names if isinstance(n, str)} if isinstance(names, list) else None


def _differing(t: _Target) -> list[str]:
    """The kept presets whose live copy differs from the build's (by inapp.diff, either way; the owner's own
    inheriting preset in filament/ counts as differing): listed, never written."""
    out = []
    for name, fname in t.kept.items():
        if fname == ROOT:
            out.append(name)
            continue
        try:
            live = inapp.load(win_long_path(t.live / fname))
        except (OSError, UnicodeDecodeError, ValueError):
            out.append(name)
            continue
        new = t.new.get(name) or {}
        if inapp.diff(new, live) or inapp.diff(live, new):
            out.append(name)
    return sorted(out)


def _own_copy(name: str, fname: str) -> bool:
    """The live file is the preset's own (exactly `<name>.json`, the path every later check reads): the snapshot
    keeps it under that name. Any other file (another name, a case-only difference in the name or the suffix, the
    filament/ root) is not ours to diff: no snapshot copy, so nothing reads it as edited or deleted (on Linux a
    case-only difference is another path)."""
    return fname == f"{name}.json"


def _fitted_to(snap: dict, new: dict, name: str) -> tuple[list[str] | None, set[tuple[str, ...]]]:
    """Where the variants the Hub fitted `name`'s carried values to can be read: (the installed snapshot's list, the
    distinct lists of the build's other presets for the same printer, same compatible_printers). The Hub writes the
    printer's variants on every preset it generates and only a carried edit replaces them (with the owner's longer
    list), so after a fitted install the snapshot holds the carried list (F2, rework 1) and the other presets hold the
    printer's list beside any other carried ones (rework 2); _carried picks by length."""
    own = snap.get("filament_extruder_variant")
    compat = inapp.norm(new.get(name, {}).get("compatible_printers"))
    lists = {tuple(str(x) for x in cfg["filament_extruder_variant"]) for other, cfg in new.items()
             if other != name and isinstance(cfg.get("filament_extruder_variant"), list)
             and inapp.norm(cfg.get("compatible_printers")) == compat}
    return ([str(x) for x in own] if isinstance(own, list) else None), lists


def _carried(built, live_value, live: dict, targets: tuple[list[str] | None, set[tuple[str, ...]]]) -> bool:
    """The build (or its in-app record) holds the owner's live value: equal, or equal once the live value is fitted to
    the printer's extruder variants as the Hub fits a carried value (inapp.fit_variants; finding F2). The variants:
    the snapshot's list when its length is the built value's, else the one other-preset list of that length (a carried
    list never has it: the Hub leaves a value that already fits). None, or two of that length that disagree: not
    fitted."""
    if inapp.norm(built) == inapp.norm(live_value):
        return True
    if not isinstance(built, list):
        return False
    snap_list, others = targets
    if snap_list is not None and len(snap_list) == len(built):
        names = snap_list
    else:
        same = [list(x) for x in others if len(x) == len(built)]
        if len(same) != 1:
            return False
        names = same[0]
    fitted = inapp.fit_variants(live_value, live.get("filament_extruder_variant"), names)
    return fitted is not None and inapp.norm(fitted) == inapp.norm(built)


def _check(t: _Target, trusted: set[str], record: dict, restored: set[str], unsafe: list, stop: list,
           secondary: bool = False, known: dict | None = None) -> None:
    """Steps 1-3 for one target: load the staged presets, collect untrusted G-code and late app changes (`secondary`:
    those are not refusals but t.hold / t.gone: a secondary folder cannot ask for a rebuild; t.keep_edits: they are
    t.edited / t.deleted). `known`: the edits an earlier install kept although its build lacked them. With
    t.keep_edits and no snapshot of the slicer nothing proves what was written here: each other value is an edit then
    (t.unproven)."""
    known = known or {}
    lost = t.keep_edits and not win_long_path(t.snap).is_dir()
    known_edits, known_deleted = known.get("edited") or {}, set(known.get("deleted") or [])
    known_unproven = known.get("unproven") or {}
    for name in t.staged:
        try:
            t.new[name] = inapp.load(win_long_path(t.stage / f"{name}.json"))
        except (OSError, UnicodeDecodeError, ValueError) as e:
            raise Refused(f"build preset {name} is not valid JSON: {plain_text(e)}") from None
    before = _names(t.snap)
    live_names = _names(t.live)
    owners = _read_kept(t.snap.parent) if t.tree == "base" else set()
    reset = inapp.is_reset(set(before) - known_deleted, set(live_names))
    label = "" if t.app == BAMBU else f"{ORCA} "
    for name in t.staged:
        now = _live_preset(t, name)
        unsafe += [f"{label}{name}: {k}" for k in untrusted_gcode(t.new[name], now, trusted)]
        if now is None and name in known_deleted and name.casefold() not in restored:
            t.deleted.add(name)
            t.gone.add(name)
            continue
        old = _load_or_none(t.snap / f"{name}.json")
        doubt = known_unproven.get(name) or {"keys": [], "accepted": UNSEEN}
        if old is None:
            if lost and now is not None and (other := inapp.diff(t.new[name], now)):
                was = known_edits.get(name) or {}
                t.edited[name] = {**dict.fromkeys(other), **was}
                if keys := sorted(k for k in other if k not in was or k in doubt["keys"]):
                    t.unproven[name] = {**doubt, "keys": keys}
            continue
        if now is None:
            if not reset and name.casefold() not in restored:
                if secondary:
                    t.gone.add(name)
                elif t.keep_edits:
                    t.deleted.add(name)
                    t.gone.add(name)
                else:
                    stop.append(f"{name}: deleted in {t.app} after the build was made")
            continue
        part = _load_or_none(t.half / f"{name}.json") if win_long_path(t.half).is_dir() else None
        seen = record.get(name, {})
        targets = _fitted_to(old, t.new, name)
        was = known_edits.get(name) or {}           # an edit that the owner took back is none any more
        undone = {k for k, v in was.items() if v is not None and k in now and inapp.norm(now[k]) == inapp.norm(v)
                  and not _carried(t.new[name].get(k), old.get(k), old, targets)}
        late = [k for k, v in inapp.diff(old, now).items() if not _carried(t.new[name].get(k), v, now, targets)
                and not (part is not None and k in part and _carried(part[k], v, now, targets))
                and not (k in seen and _carried(seen[k], v, now, targets)) and k not in undone]
        still = [k for k in was if k in now and k not in late and k not in undone
                 and not _carried(t.new[name].get(k), now[k], now, targets)]
        # proven: unchanged since the kit wrote it. A snapshot without KEPT.json cannot tell the kit's copies from
        # the owner's own kept files, so in a secondary it proves nothing (the preset is listed as differing and
        # `apply-updates --folder` takes the build's copy on request); the primary keeps the equality rule.
        if not inapp.diff(old, now) and (name not in owners if owners is not None else not secondary):
            t.proven.add(name)
        if late and secondary:
            t.hold.add(name)
        elif (late and t.keep_edits) or (still and not late):
            t.edited[name] = {k: was[k] if k in was else old.get(k) for k in sorted(late + still)}
            if keys := [k for k in still if k in doubt["keys"]]:        # one changed again (late) is the owner's
                t.unproven[name] = {**doubt, "keys": keys}
        elif late:
            stop.append(f"{name}: edited in {t.app} after the build was made ({', '.join(late)})")
    if t.keep_edits:                    # not in this build at all: a later one may have the preset again
        t.edited.update({n: dict(keys) for n, keys in known_edits.items() if n not in t.staged})
        t.unproven.update({n: row for n, row in known_unproven.items() if n not in t.staged})
        t.deleted |= {n for n in known_deleted if n not in t.staged and n not in live_names}
    staged_cf = {n.casefold() for n in t.staged}
    live_cf = {n.casefold() for n in live_names}
    t.stale = [n for n in before if n.casefold() not in staged_cf and n.casefold() in live_cf]


def _generated_notes(preset: dict) -> list[str]:
    """The note lines of a preset without the list of filament ids, which changes with the inventory."""
    notes = preset.get("filament_notes")
    text = "\n".join(str(x) for x in notes) if isinstance(notes, list) else str(notes or "")
    return [line for line in text.splitlines() if "filament ids:" not in line]


def _values_hash(preset: dict) -> str:
    """What an acceptance covers: the same for two builds when the Hub keeps the acceptance from one to the next."""
    body = {k: v for k, v in preset.items() if k not in HASH_IGNORE}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _settle_unproven(t: _Target) -> None:
    """After _plan: an accepted update replaces the unproven values of its preset. Not when the acceptance was there
    before they were found (also in a later build with the same values): the owner did not decide about them yet, so
    the preset stays as it is and the update waits."""
    for name, row in list(t.unproven.items()):
        if name not in t.new:
            continue
        values = _values_hash(t.new[name]) if name in t.write else None
        if values is None or row["accepted"] in (UNSEEN, values):
            t.unproven[name] = {**row, "accepted": values}
            if name in t.write:
                t.kept[name] = t.write.pop(name)
            continue
        del t.unproven[name]
        t.edited[name] = {k: v for k, v in t.edited[name].items() if k not in row["keys"]}
        if not t.edited[name]:
            del t.edited[name]


def _merge_edits(t: _Target) -> list[str]:
    """After _plan: prepare the accepted updates of edited presets (t.merged: the build's copy with the owner's
    values). Returns the edited presets that stay as they are and differ from the build's copy in nothing but the
    edits: the Hub may take the build's copy as the one installed, and then sees the edits. Not with unproven ones: the
    Hub would carry them into each build and offer no update."""
    holding = []
    for name, keys in sorted(t.edited.items()):
        if name not in t.new:
            continue
        new, now = t.new[name], json.loads(t.seen[f"{name}.json"])
        if name in t.write:
            merged, variants = dict(new), new.get("filament_extruder_variant")
            for key in keys:
                fitted = None if "filament_extruder_variant" in keys else inapp.fit_variants(
                    now[key], now.get("filament_extruder_variant"), variants)
                merged[key] = now[key] if fitted is None else fitted
            t.merged[name] = json.dumps(merged, indent=4, ensure_ascii=False).encode("utf-8")
        elif name not in t.unproven and {*inapp.diff(new, now), *inapp.diff(now, new)} <= set(keys) and _generated_notes(new) == _generated_notes(now):
            holding.append(name)
    return holding


def local_info(info: dict, user_id: str) -> dict:
    """The .info of a fresh local preset of this folder, as Bambu Studio saves one: its own user id, no cloud
    setting_id (Studio uploads such a preset under the signed-in account itself), no base_id (the preset is
    flattened), no sync_info. Only updated_time is kept from the build's."""
    out = {"sync_info": "", "user_id": user_id, "setting_id": "", "base_id": ""}
    out["updated_time"] = info.get("updated_time") or "0"
    return out


def write_preset(live: Path, fname: str, src_json: Path, src_info: Path, own_user: str | None = None,
                 data: bytes | None = None, expected=ANY) -> bool:
    """Write one preset (`src_json` + `src_info`) as live/<fname>, merging .info so a live cloud setting_id is kept;
    each file goes to a temp file next to it, then is renamed over it. `own_user` (a secondary folder): the build's
    .info is the primary's, so the preset gets that folder's own local .info instead (its user id; never the
    primary's cloud setting_id, only the folder's own one when the preset already had it). `data`: written in place
    of `src_json`'s content. `expected` and the result: as _write_live (False: nothing was written)."""
    stem = Path(fname).stem
    src_bytes = win_long_path(src_json).read_bytes() if data is None else data
    info, old_info = read_info(src_info), read_info(live / f"{stem}.info")
    if own_user is not None:
        info = local_info(info, own_user)
    if old_info.get("setting_id") and not info.get("setting_id"):  # synced to the cloud since the build
        info.update(setting_id=old_info["setting_id"], base_id=old_info.get("base_id", ""), sync_info="update")
    return _write_live(live / fname, src_bytes, expected) and _write_live(live / f"{stem}.info", _info_bytes(info))


def _copy_in(t: _Target, own_user: str | None = None) -> None:
    """Step 6 for one target: copy the presets planned for writing (write_preset). One that was changed, made or
    deleted in the slicer since the checks read it stays so (t.kept): the next run sees it as a change."""
    win_long_path(t.live).mkdir(parents=True, exist_ok=True)
    _remove_leftover_tmp(t.live)
    for name, fname in list(t.write.items()):
        if not write_preset(t.live, fname, t.stage / f"{name}.json", t.stage / f"{name}.info", own_user,
                            t.merged.get(name), t.seen.get(fname)):
            t.kept[name] = t.write.pop(name)
            t.merged.pop(name, None)
            t.proven.discard(name)


def _record(known: dict, targets: list[_Target], stamp: str | None, done: bool) -> dict:
    """The record for read_record. Before the first write (not `done`) it has the earlier edits and the new ones, so
    it is right wherever the install stops; after it, the edits that this build lacks."""
    stamps = {**known["stamps"], **({t.tree: stamp for t in targets} if stamp else {})}
    edits = dict(known["edits"])
    for t in targets:
        before = edits.pop(t.tree, {"edited": {}, "deleted": []})
        edited, deleted = {n: dict(keys) for n, keys in t.edited.items()}, set(t.deleted)
        unproven = dict(t.unproven)
        if done:
            for name in edited.keys() & t.write.keys():     # the accepted update went in around the owner's values
                edited[name] = {k: t.new[name].get(k) for k in edited[name]}
        else:
            edited = {n: {**before["edited"].get(n, {}), **edited.get(n, {})} for n in {*before["edited"], *edited}}
            deleted |= set(before["deleted"])
            unproven = {**(before.get("unproven") or {}), **unproven}
        if edited or deleted:
            edits[t.tree] = {"edited": edited, "deleted": sorted(deleted), **({"unproven": unproven} if unproven else {})}
    return {"stamps": stamps, "edits": edits}


def install(build_dir: Path, folders: StudioFolders | None, dirs: AppDirs, *,
            running: Callable[[], bool], stamp_now: str,
            before_write: Callable[[Path], None] | None = None,
            orca: OrcaFolders | None = None, orca_running: Callable[[], bool] | None = None,
            accept: dict | None = None, secondary: bool = False,
            trusted_extra: tuple[Path, ...] = (), keep: tuple[str, ...] = ()) -> InstallResult:
    """before_write(backup_dir) runs after the backups and before the first live write (the sync
    records it so an interrupted install can be told apart from later in-app edits). `folders`: None for
    Orca-only mode. `orca`: this PC's Orca Slicer folders (None: the build's orca/ tree is not installed).
    `accept`: the updates the owner accepted, {"base"|"orca": [preset names]}: the only existing presets that
    are written over. `secondary`: `folders` is another Bambu Studio folder of this PC (not the one the server
    builds from): step 3 refuses nothing; a preset edited there since its last install is never written over
    (accepted or not) and one deleted there is not written again (`skipped`). `trusted_extra`: more system
    preset folders whose G-code is trusted (a secondary trusts the primary's: same PC, its Bambu Studio version
    may differ). `keep`: the trees ("base", "orca") whose last install the Hub does not know: step 3 refuses nothing
    there, and the owner's edits stay (read_record)."""
    build_dir = Path(build_dir)
    orca_running = orca_running or studio.orca_running
    if folders is not None and running():
        raise Refused(STUDIO_RUNNING, "studio_running")

    bambu = (_Target(BAMBU, "base", build_dir / "base", folders.user_filament / "base", dirs.installed / "base",
                     dirs.partial / "base", staged=_names(build_dir / "base"))
             if folders is not None else None)
    targets = [bambu] if bambu is not None else []
    o = None
    if orca is not None and win_long_path(build_dir / "orca").is_dir():
        o = _Target(ORCA, "orca", build_dir / "orca", orca.user_filament, dirs.installed / "orca",
                    dirs.partial / "orca", staged=_names(build_dir / "orca"))
        targets.append(o)
        if orca_running():
            raise Refused(ORCA_RUNNING, "studio_running")

    for t in targets:
        t.keep_edits = t.tree in keep and not secondary
    known = (None if secondary else read_record(dirs)) or {"stamps": {}, "edits": {}}
    edits = known["edits"]

    # 1. staged names
    if not any(t.staged for t in targets):
        raise Refused(f"build {build_dir} has no presets", "empty_build")   # RTA-X0158: someone must act

    # 2. untrusted G-code, 3. edited / deleted after the build
    unsafe, stop = [], []
    if bambu is not None:
        _check(bambu, trusted_gcode(folders.system_filament, bambu.snap, *trusted_extra), *_build_meta(build_dir),
               unsafe, stop, secondary=secondary, known=edits.get("base"))
    if o is not None:
        _check(o, set(), *_build_meta(build_dir, "orca_"), unsafe, stop, secondary=secondary,
               known=edits.get("orca"))                 # Orca: only the live copy's G-code
    if unsafe:
        raise Refused(f"{len(unsafe)} presets carry G-code that is neither from a Bambu Studio system preset nor "
                      "already in your live copy (Orca Slicer presets: only the live copy's) (the build may have "
                      "been tampered with): " + "; ".join(unsafe[:20]), "untrusted_gcode")
    if stop:
        apps = " / ".join(t.app for t in targets)
        raise Refused(f"the build is older than your latest {apps} changes; a rebuild is asked for: "
                      + "; ".join(stop[:20]), "stale_build")

    if folders is not None and not win_long_path(folders.user_filament).is_dir():
        raise Refused(f"the Bambu Studio user filament folder {folders.user_filament} does not exist; open Bambu "
                      "Studio once (and sign in, if you use an account), then run the sync again")
    if o is not None and not win_long_path(orca.user_filament).is_dir():
        raise Refused(f"the Orca Slicer user filament folder {orca.user_filament} does not exist; open Orca "
                      "Slicer once, then run the sync again")

    for t in targets:                   # what step 6 writes and keeps (read before anything is written)
        _plan(t, accept, root=folders.user_filament if t is bambu and folders is not None else None,
              secondary=secondary)
        _settle_unproven(t)
    holding = {t.tree: _merge_edits(t) for t in targets}

    # 4. right before the first write
    if folders is not None and running():
        raise Refused(STUDIO_RUNNING, "studio_running")
    if o is not None and orca_running():
        raise Refused(ORCA_RUNNING, "studio_running")

    meta = statexml.read(build_dir / "BUILD.json")
    stamp = meta.get("stamp") if isinstance(meta, dict) and isinstance(meta.get("stamp"), str) else None

    def protect() -> None:
        """The record of the owner's edits is on disk before a slicer file changes; else nothing is installed."""
        if secondary:
            return
        try:
            save_record(dirs, _record(known, targets, stamp, done=False))
        except OSError as e:
            raise Refused(f"could not save the record of your own preset changes ({plain_text(e)}); nothing was installed") from None

    # 5. backups (the Orca one under the same name, so a marker naming one finds both)
    #    old backups are pruned only once both exist, so a failed Orca backup costs no Bambu one
    if folders is not None:
        backup = _backup(folders.user_filament, dirs.backups, stamp_now, prune=False)
        backup_orca = None
        if o is not None:
            shutil.rmtree(win_long_path(dirs.orca_backups / backup.name, tree=True), ignore_errors=True)  # ours, from an attempt in the same second
            try:
                backup_orca = _backup(orca.user_filament, dirs.orca_backups, backup.name, prune=False)
            except Refused:
                shutil.rmtree(win_long_path(backup, tree=True), ignore_errors=True)
                raise
            _prune(dirs.orca_backups)
        _prune(dirs.backups)
        protect()
        if before_write is not None:
            before_write(backup)
    else:
        backup = None
        backup_orca = _backup(orca.user_filament, dirs.orca_backups, stamp_now, prune=True)
        protect()
        if before_write is not None:
            before_write(backup_orca)

    # 6. copy the new presets and the accepted updates
    for t in targets:
        _copy_in(t, folders.user_id if secondary and t is bambu and folders is not None else None)

    # 7. nothing deleted; 8. snapshot (without any tree that was not installed here)
    skip = tuple(t for t, present in (("base", bambu is not None), ("orca", o is not None)) if not present)
    record = None if secondary else _record(known, targets, stamp, done=True)
    _replace_installed(build_dir, dirs, skip=skip, targets=targets, record=record)
    if record is not None:
        try:
            save_record(dirs, record)
        except OSError:                 # the one saved before protects the same edits, and some more
            pass
    return InstallResult(installed=list(bambu.write) if bambu else [],
                         stale=bambu.stale if bambu else [],
                         backup=backup,
                         installed_orca=list(o.write) if o else [],
                         stale_orca=o.stale if o else [],
                         backup_orca=backup_orca,
                         kept=list(bambu.kept) if bambu else [],
                         kept_orca=list(o.kept) if o else [],
                         differing=_differing(bambu) if bambu else [],
                         skipped=list(bambu.skipped) if bambu else [],
                         skipped_orca=list(o.skipped) if o else [],
                         edits={} if record is None else record["edits"],
                         holding=holding)


__all__ = ["Refused", "InstallResult", "install", "write_preset", "local_info", "KEEP_BACKUPS", "KEPT",
           "STUDIO_RUNNING", "ORCA_RUNNING"]
