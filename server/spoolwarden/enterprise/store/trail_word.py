"""Breaks in the event trail that nothing explains, the word that lets the Hub go on past exactly those, and the
records that name events the files or their notes show and the trail does not hold. Nothing here repairs a trail."""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Iterable

from ... import datastore_mode as dm

WORD_FILE = "trail-word.json"       # the given word and who gave it, root's alone, beside the mode record
WORD_AGE_S = 3600                   # a word nothing used is dropped after this
UNEXPLAINED = "events-unexplained"  # record partition: a break the word let pass
PASSED = "events-passed"            # record partition: file events that were not taken into the trail
LOST = "events-lost"                # record partition: events a note or a head names and the trail does not hold
MEANING = "These events may have been removed by someone, and nobody can tell afterwards."    # said before the word is given
BEFORE_MIGRATION, FIRST_MIGRATION = 38, 40   # the last schema of the released version, and the first after it


# ---------------------------------------------------------------- the word

def code_of(breaks: Iterable[dict]) -> str:
    """The word for exactly these breaks, as XXXXX-XXXXX."""
    listed = sorted([b["first"], b["last"], b["before"], b["after"]] for b in breaks)
    digest = hashlib.sha256(json.dumps(listed, separators=(",", ":")).encode("ascii")).hexdigest().upper()
    return f"{digest[:5]}-{digest[5:10]}"


def _path() -> Path:
    return dm.record_path().parent / WORD_FILE


def give(word: str, who: str) -> None:
    """Keep `word` for the next import or conversion."""
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    clear()
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as handle:
        json.dump({"word": word.strip().upper(), "who": who}, handle)


def given() -> tuple[str, str]:
    """(word, who), ("", "") without one. A file another account owns or can write, or an old one, is none."""
    try:
        path = _path()
        info = path.lstat()
        euid = getattr(os, "geteuid", lambda: info.st_uid)()
        if info.st_uid != euid or (os.name == "posix" and info.st_mode & 0o022) or time.time() - info.st_mtime > WORD_AGE_S:
            return "", ""
        data = json.loads(path.read_text(encoding="utf-8"))
        return str(data["word"]), str(data["who"])
    except (OSError, ValueError, KeyError, TypeError):
        return "", ""


def clear() -> None:
    _path().unlink(missing_ok=True)


def records(breaks: Iterable[dict], word: str, who: str) -> list[dict[str, str]]:
    """The values of the `audit.pruned` record of each break the word lets pass."""
    return [{"partition": UNEXPLAINED, "first_id": str(b["first"]), "below_id": str(b["last"]),
             "before_hash": b["before"], "anchor_hash": b["after"], "by": who, "word": word} for b in breaks]


def during(word: str | None, run):
    """`run()` with the word the command line was given, which is dropped afterwards whatever happens."""
    if not word:
        return run()
    give(word, os.environ.get("SUDO_USER") or "root")
    try:
        return run()
    finally:
        clear()


def listing(breaks: list[dict], command: str) -> str:
    """What a person reads before giving the word to `command`; the page reads the same lines."""
    if not breaks:
        return ""
    lines = []      # one per break
    for b in breaks:
        ids = f"events {b['first']} to {b['last']}" if b["first"] <= b["last"] else f"no number, before event {b['first']}"
        lines.append(f"  not explained: {ids}; {b['from'] or 'start'} to {b['to']}")
    return ("\nNothing was changed. Not explained:\n" + "\n".join(lines) + f"\n{MEANING}\n"
            "To go on all the same, with this kept in the event trail, give the word for exactly this list:\n"
            f"  sudo spoolwarden {command} --trail-word {code_of(breaks)}")


# ---------------------------------------------------------------- what is named

def _ids(ranges: str) -> set[int]:
    out: set[int] = set()
    for span in ranges.split(","):
        first, _, last = span.partition("-")
        if first.isdigit():
            out.update(range(int(first), int(last or first) + 1))
    return out


def passed_over(connection: Any) -> set[int]:
    """Ids of the file events a switch on did not take and named in the trail."""
    row = connection.execute(
        "SELECT string_agg(value_values[array_position(value_names, 'ids')], ',') FROM audit.event WHERE"
        " kind = 'audit.pruned' AND value_values[array_position(value_names, 'partition')] = %s", (PASSED,)).fetchone()
    return _ids(row[0] or "") if row else set()


def _old_gaps(cur: Any, last_id: int, explained: set[str], merged: set[tuple]) -> list[dict[str, str]]:
    """Gaps the database held before this version wrote to it: named as an older version's."""
    from ...import_adapters.events import id_ranges

    cur.execute("SELECT version, applied_at FROM ops.schema_migration WHERE version IN (%s, %s)",
                (BEFORE_MIGRATION, FIRST_MIGRATION))
    applied = {int(v): at for v, at in cur.fetchall()}
    # a database this version made took every migration in one transaction
    if len(applied) != 2 or applied[FIRST_MIGRATION] <= applied[BEFORE_MIGRATION]:
        return []
    # an older version's rows lie below the first one stored after the update: a later break is no older version's
    cur.execute("SELECT coalesce(min(id), %s) FROM audit.event WHERE stored_at >= %s",
                (last_id + 1, applied[FIRST_MIGRATION]))
    below = min(int(cur.fetchone()[0]), last_id + 1)
    cur.execute(
        "SELECT b_id, b_hash, id, prev_hash FROM (SELECT id, prev_hash, stored_at, lag(id) OVER w AS b_id,"
        " lag(hash) OVER w AS b_hash FROM audit.event WHERE hash IS NOT NULL WINDOW w AS (ORDER BY id)) x"
        " WHERE prev_hash IS DISTINCT FROM b_hash AND id < %s AND stored_at < %s ORDER BY id",
        (below, applied[FIRST_MIGRATION]))
    found = cur.fetchall()
    cur.execute("SELECT coalesce(max(below_id), 0), array_agg(encode(anchor_hash, 'hex')) FROM audit.prune_log")
    pruned, anchors = cur.fetchone()
    out = []
    for before_id, before, ident, after in found:
        start = before is None      # the trail's first chained event: what it follows is not there
        first = int(pruned if start else before_id) + 1
        last = int(ident) - 1
        before = "0" * 64 if start else bytes(before).hex()
        anchor = bytes(after).hex()
        cur.execute("SELECT id FROM audit.event WHERE id >= %s AND id <= %s ORDER BY id", (first, last))
        kept = [int(r[0]) for r in cur.fetchall()]
        removed = last - first + 1 - len(kept)
        if removed <= 0 or anchor in explained or (before, anchor) in merged \
                or (start and (anchor == "0" * 64 or anchor in (anchors or []))):
            continue
        values = {"anchor_hash": anchor, "before_hash": before, "below_id": str(last),
                  "first_id": str(first), "keep_days": "0", "partition": "events-old", "removed": str(removed)}
        if kept:
            values["unchained"] = id_ranges(kept)
        out.append(values)
    return out


def named_records(cur: Any, files: Iterable[tuple[int, str | None]], heads: Iterable[tuple[int, str]],
                  last_id: int) -> list[dict[str, str]]:
    """The values of the records that name what would otherwise be passed over without a word. `files`: (id, chain
    hash) of every kept file event; `heads`: (id, hash) the notes and heads name; `last_id`: the database's newest id
    before the import."""
    from ...import_adapters.events import id_ranges

    cur.execute("SELECT value_names, value_values FROM audit.event WHERE kind IN ('audit.pruned', 'audit.chain_merge')")
    told = [dict(zip(names, values)) for names, values in cur.fetchall()]
    explained = {data["anchor_hash"] for data in told if data.get("anchor_hash")}
    named = {i for data in told if data.get("partition") in (PASSED, LOST) for i in _ids(data.get("ids", ""))}
    cur.execute("SELECT coalesce(max(below_id), 0) FROM audit.prune_log")
    pruned = int(cur.fetchone()[0])
    merged = set()      # (database head, file base) of the breaks a chain merge accounts for: its base is there, or was pruned
    for data in told:
        base, base_id = data.get("file_base_hash", ""), data.get("file_base_id", "")
        if not base:
            continue
        cur.execute("SELECT 1 FROM audit.event WHERE hash = %s", (bytes.fromhex(base),))
        if cur.fetchone() is not None or (base_id.isdigit() and 0 < int(base_id) <= pruned):
            merged.add((data.get("db_head_hash"), base))
    out = _old_gaps(cur, last_id, explained, merged) if last_id else []
    files = list(files)

    def held(ident: int, entry_hash: str | None) -> bool:
        if entry_hash is None:
            cur.execute("SELECT 1 FROM audit.event WHERE id = %s", (ident,))
        else:
            cur.execute("SELECT 1 FROM audit.event WHERE id = %s AND hash = %s", (ident, bytes.fromhex(entry_hash)))
        return cur.fetchone() is not None

    passed = sorted({i for i, h in files if pruned < i <= last_id and i not in named and not held(i, h)})
    if passed:
        out.append({"partition": PASSED, "ids": id_ranges(passed)})
    coming = {h for i, h in files if i > last_id}       # what a conversion has yet to put in
    lost: set[int] = set()      # ids a note or head names that nothing holds
    for ident, entry_hash in heads:
        if ident <= pruned or ident in named or ident in passed or entry_hash in coming or held(ident, entry_hash):
            continue
        cur.execute("SELECT coalesce(max(id), 0) FROM audit.event WHERE id < %s", (ident,))
        below = max([int(cur.fetchone()[0]), pruned] + [i for i, _h in files if i < ident])
        lost.update(range(below + 1, ident + 1))
    if lost - named:
        out.append({"partition": LOST, "ids": id_ranges(sorted(lost - named))})
    return out


def claimed_heads(root: Path) -> list[tuple[int, str]]:
    """(id, hash) of every chained event the notes and heads of the event folder `root` name."""
    import xml.etree.ElementTree as ET

    out = []
    for name, tag, id_name, hash_name in (("db-high.xml", None, "chain-id", "hash"),
                                          ("chain-head.xml", None, "id", "hash"),
                                          ("pruned.xml", "database", "id", "hash")):
        try:
            top = ET.parse(root / name).getroot()
        except (OSError, ET.ParseError, ValueError):
            continue
        for el in ([top] if tag is None else top.findall(tag)):
            ident, entry_hash = el.get(id_name, ""), el.get(hash_name, "")
            if ident.isdigit() and int(ident) and len(entry_hash) == 64 and set(entry_hash) <= set("0123456789abcdef") \
                    and set(entry_hash) != {"0"}:
                out.append((int(ident), entry_hash))
    return out
