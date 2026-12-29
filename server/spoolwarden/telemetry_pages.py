"""Bounded copy-on-write pages for single-writer Hub telemetry history."""
from __future__ import annotations

import logging

from . import datastore_mode, operational_state, safe_fs

PAGE = 256
# Room for 20,000 retained samples, a 1,000-sample batch and a partial head.
SLOTS = 86


def page_path(path, slot):
    return path.with_name(f"{path.name}.page-{slot:02d}")


def unpack(raw):
    if not isinstance(raw, dict) or type(raw.get("version")) is not int:
        raise ValueError("invalid telemetry history")
    if raw["version"] == 1:
        tail = raw.get("samples")
        if not isinstance(tail, list) or len(tail) > 20000:
            raise ValueError("invalid telemetry snapshot")
        return [], tail
    pages, tail = raw.get("pages"), raw.get("tail")
    if (raw["version"] != 2 or not isinstance(pages, list) or len(pages) > 79
            or not isinstance(tail, list) or len(tail) >= PAGE):
        raise ValueError("invalid telemetry index")
    used = set()
    for ref in pages:
        if (not isinstance(ref, list) or len(ref) != 2
                or type(ref[0]) is not int or not 0 <= ref[0] < SLOTS or ref[0] in used
                or type(ref[1]) is not int or not 0 <= ref[1] < PAGE):
            raise ValueError("invalid telemetry page reference")
        used.add(ref[0])
    return pages, tail


def guarded_page(path, slot):
    datastore_mode.guard_store("O07", path)
    page = page_path(path, slot)
    datastore_mode.guard_store("O08", page)
    return page


def read_page(path, ref):
    slot, skip = ref
    rows = operational_state.read(guarded_page(path, slot), None)
    if not isinstance(rows, list) or len(rows) != PAGE:
        raise ValueError("invalid telemetry page")
    return rows[skip:]


def publish(path, pages, tail, capacity, *, cursors=None, rollups=None, write_projection=None):
    datastore_mode.guard_store("O07", path)
    # Never overwrite a page reachable from the last committed index, even
    # when this batch would evict it. Failed writes can safely reuse free slots.
    old_slots = {slot for slot, _ in pages}
    free = iter(i for i in range(SLOTS) if i not in old_slots)
    pages = [ref.copy() for ref in pages]
    overflow = max(0, sum(PAGE - skip for _, skip in pages) + len(tail) - capacity)
    while pages and overflow:
        count = PAGE - pages[0][1]
        if overflow < count:
            pages[0][1] += overflow
            overflow = 0
        else:
            pages.pop(0)
            overflow -= count
    evicted = old_slots.difference(ref[0] for ref in pages)
    for slot in evicted:
        guarded_page(path, slot)
    tail = tail[overflow:]
    complete = len(tail) // PAGE * PAGE
    for start in range(0, complete, PAGE):
        slot = next(free)
        operational_state.write(guarded_page(path, slot), tail[start:start + PAGE])
        pages.append([slot, 0])
    if complete:
        safe_fs.fsync_dir(path.parent)
    snapshot = ({"version": 2, "pages": pages, "tail": tail[complete:]} if pages
                else {"version": 1, "samples": tail})
    # Complete all page admission checks before creating the first projection for a source.
    if write_projection is not None:
        write_projection()
    if rollups:
        snapshot["observation_days"] = rollups
    if cursors:
        snapshot["observation_cursors"] = cursors
    datastore_mode.guard_store("O07", path)
    operational_state.write(path, snapshot)
    safe_fs.fsync_dir(path.parent)
    discard(path, evicted, committed=True)
    return pages  # the page references that the new index names


def discard(path, slots, *, committed=False):
    for slot in slots:
        try:
            safe_fs.unlink(guarded_page(path, slot), missing_ok=True)
        except datastore_mode.DatastoreRefused as exc:
            if not committed:
                raise
            # The new index is durable. Leave orphan pages alone without inviting a duplicate append.
            logging.getLogger(__name__).warning("Telemetry cleanup deferred: %s. %s", exc, exc.action)
            continue
        except OSError:
            # The index already committed. Reuse replaces the unreachable file.
            logging.getLogger(__name__).warning("Could not retire a telemetry page")
