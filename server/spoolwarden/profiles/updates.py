"""Presets already in the slicers are never replaced (the owner's rule, 2026-11-06); updates to them are listed and
written only once the owner accepts them (decision 2026-11-07: "list them, apply on request").

Each build compares every preset it generated with the PC's live upload it was made from (Bambu Studio's
`live/user/base`, Orca Slicer's `live/orca/user`) and records the result in `builds/<stamp>/SLICER.json`
({"base"|"orca": {name: {status, keys, file?}}}):
  new      not in the slicer (no file of that name, no other .json holding that preset `name`): the PC adds it
  same     in the slicer with the generated values
  update   in the slicer with other values (`keys`: the keys that differ, bookkeeping aside)
Names are compared after Unicode NFC + casefold (`fold`), as the PC sync's installer does. `file` names the live
file when it is not the preset's own (another file name, also one that differs only in letter case: on Linux that
is another path; the PC keeps no snapshot copy of it and nothing diffs it); `root: true` marks a preset of that
name in Bambu Studio's filament/ folder itself (where the owner's inheriting presets live): the PC never writes
over it, so it is never listed as an update to apply (`updates_view` `yours`). The live copy of each `same` /
`update` preset found under its own file name is kept as `builds/<stamp>/held/<tree>/<name>.json`: the PC leaves
that file as it is, so it, not the build's copy, is what the slicer holds afterwards.

The PC reports the presets it wrote (`installed.json` `written` for the base tree, `orca_written` for the Orca
tree's build; summed over installs of the same build). The in-app edit snapshot of the next build (`view`) is what
the slicer holds: the build's copy of a preset the PC wrote, the held copy of one it kept, none of one that lives
under another file name. An install report without `written` (an older PC sync, which wrote every preset) leaves
the snapshot the build as it is; names reported later for that build (`also_written`) only end their updates.

The owner's accepted updates (`profiles/updates.json` {"accepted": {"base"|"orca": {name: hash}}}, written by
`sudo spoolwarden presets accept-updates`) hold the hash of the generated preset the owner approved
(`preset_hash`); an acceptance counts only while the current build's preset has that hash, so new values go back
to pending. They are sent to the PC in the sync state (`accepted_updates`);
the next sync writes them over the existing presets and the install report clears them. An update is pending
while the current build lists it and the PC has not written it for that build. The owner's in-app edits win as
always: they are recorded values the generated preset (and so an accepted update) already carries.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import unicodedata
from pathlib import Path

from .. import config, datastore_mode, demo, moved_store, safe_fs
from . import generate, inapp as inapp_mod, statexml, store_tx

log = logging.getLogger(__name__)
_told: set = set()                      # round-0 updates.json files already logged (path, content)

SLICER = "SLICER.json"
HELD = "held"
TREES = ("base", generate.ORCA)
TARGET = {"base": generate.BAMBU_STUDIO, generate.ORCA: generate.ORCA}
# what the apps write on their own; never a difference
STATUS_IGNORE = {"updated_time", "setting_id", "user_id", "base_id", "is_custom_defined", "instantiation"}


def _in_old_builds(path: Path) -> bool:
    """Whether `path`, as named or as its symlinks resolve, is the file store's build folder or inside it."""
    old = config.paths().state / "profiles" / "builds"
    roots = (Path(os.path.abspath(old)), safe_fs.seal_target(old))
    return any(p == root or root in p.parents
               for p in (Path(os.path.abspath(path)), safe_fs.seal_target(path)) for root in roots)


def guard(code: str, path: Path) -> None:
    """The guard of a live or build store. Once the store is in PostgreSQL, `path` is a local copy or scratch with
    nothing to seal, except that the old file build folder stays closed (C04, M18). Else the file store's own."""
    if not moved_store.in_database(code) or (code in ("C04", "M18") and _in_old_builds(path)):
        datastore_mode.guard_store(code, path)


def guard_build(folder: Path) -> Path:
    """The build stamp is the authority even while its output is still in a .tmp folder."""
    if folder.parent.name == "builds":
        guard("C04", folder.parent)
        if folder.name.endswith(".tmp"):
            guard("C04", folder.with_name(folder.name.split(".", 1)[0]))
    guard("C04", folder)
    return folder


def _guard_held(path: Path) -> None:
    """Held files have their own seals inside the build being assembled or read."""
    if path.parent.parent.name == HELD:
        guard_build(path.parents[2])
        guard("M18", path.parent.parent)
    guard("M18", path.parent)
    guard("M18", path)


def _read_state(path: Path):
    """A state file of this module (SLICER, updates), by its JSON name: its XML form when there is one."""
    return statexml.read(path)


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def _norm(v):
    return json.dumps(v, sort_keys=True)


def differs(generated: dict, live: dict) -> list[str]:
    """The keys whose values differ between a generated preset and the slicer's copy (sorted)."""
    keys = (set(generated) | set(live)) - STATUS_IGNORE
    return sorted(k for k in keys if k not in generated or k not in live or _norm(generated[k]) != _norm(live[k]))


def fold(name: str) -> str:
    """How preset names are compared (the PC sync's installer.fold): Unicode NFC, then casefolded."""
    return unicodedata.normalize("NFC", name).casefold()


def preset_hash(path: Path) -> str | None:
    """The hash of a generated preset's values (bookkeeping keys aside), or None when unreadable."""
    guard_build(path.parent.parent)
    cfg = _read_json(path)
    if not isinstance(cfg, dict):
        return None
    body = {k: v for k, v in cfg.items() if k not in STATUS_IGNORE}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _guard_live(folder: Path) -> None:
    """A slicer subtree or a private build copy still belongs to the live store."""
    canonical = demo.where(config.paths().state / "profiles", "profiles") / "live"
    guard("C02", canonical)
    if folder != canonical:
        guard("C02", folder)


def _live_index(live: Path | None) -> tuple[dict[str, str], dict[str, str]]:
    """({folded file stem: real file name}, {folded preset `name`: real file name}), as the PC's installer reads."""
    by_file, by_name = {}, {}
    if live is not None:
        _guard_live(live)
    if live is None or not live.is_dir():
        return by_file, by_name
    for p in sorted(live.iterdir()):
        if not (p.is_file() and p.suffix.casefold() == ".json"):
            continue
        by_file.setdefault(fold(p.stem), p.name)
        _guard_live(live)
        cfg = _read_json(p)
        n = cfg.get("name") if isinstance(cfg, dict) else None
        if isinstance(n, str) and n:
            by_name.setdefault(fold(n), p.name)
    return by_file, by_name


def _hold(src: Path, dest: Path, gen, now) -> None:
    """Keep the slicer's copy as the next build's in-app snapshot. The owner's note lines the build carried (below
    MARK in the generated copy) are moved below MARK in it, as in a copy the PC installed: they stay theirs, and
    come back after an app reset."""
    mine = []
    if isinstance(gen, dict):
        lines = inapp_mod.notes_text(gen.get("filament_notes")).splitlines()
        if inapp_mod.MARK in lines:
            mine = [x for x in lines[lines.index(inapp_mod.MARK) + 1:] if not x.startswith(inapp_mod.IDS_PREFIXES)]
    from .. import pairing
    if not mine or not isinstance(now, dict):
        _guard_held(dest)
        _guard_live(src.parent)
        data = src.read_bytes()
        _guard_held(dest)
        pairing._write_atomic(dest, data, 0o644)
        return
    have = [x for x in inapp_mod.notes_text(now.get("filament_notes")).splitlines()
            if x != inapp_mod.MARK and x not in mine]
    cfg = dict(now, filament_notes="\n".join(have + [inapp_mod.MARK] + mine))
    _guard_held(dest)
    pairing._write_atomic(dest, json.dumps(cfg, indent=4, ensure_ascii=False).encode("utf-8"), 0o644)


def classify(out_tree: Path, live: Path | None, held: Path, root: Path | None = None) -> dict[str, dict]:
    """Every generated preset in `out_tree` against the live folder `live` (None: no upload, all new) and, for Bambu
    Studio, its filament/ folder `root`; the live copies of the ones found under their own file name go to `held`."""
    guard_build(out_tree.parent)
    guard("M18", held)
    by_file, by_name = _live_index(live)
    top_file, top_name = _live_index(root)
    out: dict[str, dict] = {}
    if not out_tree.is_dir():
        return out
    for p in sorted(out_tree.iterdir()):
        if not (p.is_file() and p.suffix.casefold() == ".json"):
            continue
        name, key = p.stem, fold(p.stem)
        folder, fname = live, by_file.get(key) or by_name.get(key)
        if fname is None and (key in top_file or key in top_name):
            folder, fname = root, top_file.get(key) or top_name.get(key)
        if fname is None:
            out[name] = {"status": "new"}
            continue
        guard_build(out_tree.parent)
        _guard_live(folder)
        gen, now = _read_json(p), _read_json(folder / fname)
        keys = differs(gen, now) if isinstance(gen, dict) and isinstance(now, dict) else ["(unreadable)"]
        row = {"status": "update" if keys else "same", "keys": keys}
        if folder == root:
            row.update(file=fname, root=True)
        elif fname == f"{name}.json":           # its own file (as the PC: exactly <name>.json)
            _guard_held(held / f"{name}.json")
            held.mkdir(parents=True, exist_ok=True)
            _hold(live / fname, held / f"{name}.json", gen, now)
        else:
            row["file"] = fname
        out[name] = row
    return out


def record(build_dir: Path, live: Path | None, orca_live: Path | None, orca: bool) -> dict:
    """Classify a build's trees (before it is renamed in place) and write its SLICER.json. `live`: the uploaded
    Bambu Studio user filament folder (its base/ and the folder itself)."""
    guard_build(build_dir)
    rec = {"base": classify(build_dir / "base", live / "base" if live is not None else None,
                            build_dir / HELD / "base", root=live)}
    if orca:
        rec[generate.ORCA] = classify(build_dir / generate.ORCA, orca_live, build_dir / HELD / generate.ORCA)
    guard_build(build_dir)
    statexml.write_plain(build_dir / SLICER, rec, also_json=True)       # both forms stay for one release
    return rec


def slicer(build_dir: Path) -> dict[str, dict]:
    """A build's SLICER.json ({} for a build made before it)."""
    d = _read_state(guard_build(build_dir) / SLICER)
    if not isinstance(d, dict):
        return {}
    return {t: v for t, v in d.items() if t in TREES and isinstance(v, dict)}


def view(build_dir: Path, tree: str, written, dest: Path) -> Path:
    """The in-app edit snapshot of `tree`: the build as the slicer holds it after the PC's installs (`written`: the
    names it wrote; None = an older PC sync that wrote every preset, then the build itself is returned)."""
    rows = slicer(build_dir).get(tree)
    if written is None or rows is None:
        return build_dir
    done = {fold(n) for n in written if isinstance(n, str)}
    guard_build(build_dir)
    guard_build(dest)
    shutil.copytree(build_dir, dest, ignore=lambda d, names: [n for n in names if Path(d) == build_dir
                                                              and n in (HELD, SLICER)])
    for name, row in rows.items():
        if not isinstance(row, dict) or row.get("status") not in ("same", "update"):
            continue
        target = dest / tree / f"{name}.json"
        held = build_dir / HELD / tree / f"{name}.json"
        guard_build(dest)
        if row.get("file") is not None:         # lives under another file name: not ours to diff
            target.unlink(missing_ok=True)
            (dest / tree / f"{name}.info").unlink(missing_ok=True)
        elif fold(name) in done:
            continue                            # the PC wrote the build's copy (an accepted update)
        else:
            _guard_held(held)
            if held.is_file():
                shutil.copyfile(held, target)
            else:
                target.unlink(missing_ok=True)
    return dest


# ---------- the list and the owner's acceptance ----------

def _accepted_path(profiles_dir: Path) -> Path:
    path = profiles_dir / "updates.json"
    guard("C07", statexml.xml_path(path))
    return path


def accepted(profiles_dir: Path) -> dict[str, dict[str, str]]:
    """{tree: {preset name: hash of the generated preset the owner accepted}}. ENTERPRISE_PG: the record `updates`."""
    path = _accepted_path(profiles_dir)
    d = store_tx.document("updates") if moved_store.in_database("C07") else _read_state(path)
    acc = d.get("accepted") if isinstance(d, dict) else None
    acc = acc if isinstance(acc, dict) else {}
    old = {t: [n for n in acc[t] if isinstance(n, str)] for t in TREES if isinstance(acc.get(t), list)}
    if any(old.values()):               # the first format (names, no hashes): not carried, said once
        key = (str(_accepted_path(profiles_dir)), json.dumps(old, sort_keys=True))
        if key not in _told:
            _told.add(key)
            log.warning("profiles/updates.json is in an older format (accepted names without the accepted values); "
                        "these acceptances are dropped, accept them again with "
                        "'sudo spoolwarden presets accept-updates': %s",
                        "; ".join(f"{t}: {', '.join(v)}" for t, v in sorted(old.items()) if v))
    return {t: {n: h for n, h in acc[t].items() if isinstance(n, str) and isinstance(h, str)}
            if isinstance(acc.get(t), dict) else {} for t in TREES}


def save_accepted(profiles_dir: Path, acc: dict[str, dict[str, str]], write) -> None:
    write(_accepted_path(profiles_dir), {"accepted": {t: dict(sorted(acc.get(t, {}).items())) for t in TREES}})


def is_accepted(acc: dict[str, dict[str, str]], tree: str, name: str, build_dir: Path) -> bool:
    """The owner accepted exactly this build's values of the preset (names folded)."""
    key = fold(name)
    hashes = {h for n, h in acc.get(tree, {}).items() if fold(n) == key}
    return bool(hashes) and preset_hash(build_dir / tree / f"{name}.json") in hashes


def pending(build_dir: Path, manifest: dict, written: dict[str, list[str] | None],
            acc: dict[str, dict[str, str]]) -> list[dict]:
    """The current build's updates the PC has not written yet: [{name, target, line_id, keys, accepted, file?}]
    (sorted by target, line, name). `written`: per tree, what the PC wrote of this build (None: not installed)."""
    lines = {}
    for row in manifest.get("presets") or []:
        if isinstance(row, dict) and isinstance(row.get("name"), str):
            lines[(row.get("target", generate.BAMBU_STUDIO), row["name"])] = row.get("line_id")
    out = []
    for tree, rows in slicer(build_dir).items():
        done = {fold(n) for n in (written.get(tree) or [])}
        for name, row in sorted(rows.items()):
            if not isinstance(row, dict) or row.get("status") != "update" or row.get("root") or fold(name) in done:
                continue
            item = {"name": name, "target": TARGET[tree], "line_id": lines.get((TARGET[tree], name)),
                    "keys": list(row.get("keys") or []), "accepted": is_accepted(acc, tree, name, build_dir)}
            if row.get("file") is not None:
                item["file"] = row["file"]
            out.append(item)
    out.sort(key=lambda u: (u["target"], str(u["line_id"]), u["name"]))
    return out


def new_count(build_dir: Path, written: dict[str, list[str] | None]) -> int:
    """Presets of this build the slicers do not have yet (nor were written by the PC since)."""
    n = 0
    for tree, rows in slicer(build_dir).items():
        done = {fold(x) for x in (written.get(tree) or [])}
        n += sum(1 for name, row in rows.items() if isinstance(row, dict) and row.get("status") == "new"
                 and fold(name) not in done)
    return n


def yours(build_dir: Path) -> list[str]:
    """Generated presets that differ from a preset of the same name in Bambu Studio's filament/ folder: the
    owner's, never written over (no update to apply)."""
    rows = slicer(build_dir).get("base") or {}
    return sorted(n for n, r in rows.items() if isinstance(r, dict) and r.get("root") and r.get("status") == "update")


def summary(items: list[dict]) -> dict:
    return {"count": len(items), "lines": len({u["line_id"] for u in items}),
            "accepted": sum(1 for u in items if u["accepted"])}


def tree_of(target: str) -> str:
    return "base" if target == generate.BAMBU_STUDIO else generate.ORCA
