"""Low-level Spoolman client helpers, locking, and shared inventory types."""
from __future__ import annotations

import datetime
import json
import logging
import math
import threading
from collections import Counter
from dataclasses import dataclass, field

from .. import config, library, locks, tags
from ..core.constants import Timeouts
from ..profiles import builds, lines as lines_mod
from ..spoolman import Spoolman, SpoolmanError
from .provider import InventoryProvider, inventory_provider

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT: float = Timeouts.HTTP_DEFAULT

SEALED_COMMENT = "SEALED - tag when opened"
NOT_CHECKED_OUT = "This spool is not checked out."
RETURNED_TEXT = "Returned {spool} from {slot} to {location}."      # the activity sentence of spool.returned
RETURNED_TEXT_NO_HOME = "Returned {spool} from {slot}."         # ... when the rules place it nowhere: no place

# serializes add + placement (in this process and the other one) so two adds never pick the same box
_LOCK = locks.ProcessLock(lambda: config.paths().state / "inventory.lock")

_SPOOL_LOCKS_GUARD = threading.Lock()
_SPOOL_LOCKS: dict[str, threading.Lock] = {}


@dataclass
class AddResult:
    spool_ids: list[int] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    dry: bool = False
    added: list[dict] = field(default_factory=list, repr=False)   # items that got at least one spool
    saved: list[dict] = field(default_factory=list, repr=False)   # [{values, spool_ids, filament_id}] (intake history)
    items: list[dict] = field(default_factory=list)               # one result per item given, in order (_item_result)
    finishing: bool = False         # the spools are there; the Hub still writes the history or the events (save_replay)
    tag_refused: str = ""           # why the tag of a save that is there was not linked (save_replay)
    history_id: str | None = None   # the intake history record of a save with an id (save_replay)
    waiting: bool = field(default=False, repr=False)              # a spool was sent and no usable answer came for it


@dataclass
class LinkResult:
    spool_id: int
    uid: str
    noop: bool = False
    dry: bool = False
    cleared: list[int] = field(default_factory=list)
    patch: dict = field(default_factory=dict)
    event_id: int | None = None
    event: dict | None = None


class AddFailed(Exception):
    """Spoolman failed part-way through an add; `partial` lists what was already created."""

    def __init__(self, message: str, partial: AddResult):
        super().__init__(message)
        self.partial = partial

    @property
    def shown(self) -> str:
        """The text for a person: the message, and the sentence of the service's refusal that caused it when it has one.
        `str()` has no such sentence, so a log line cannot hold it."""
        said = getattr(self.__cause__, "said", "")
        return f"{self}: {said}" if said else str(self)


class ItemsInvalid(ValueError):
    """The items are refused. `field` is the body key ("items"); `problems` lists every refusal as
    {item, field, message}: `item` is the item's index, `field` the item's own key."""

    def __init__(self, message: str, problems: list[dict]):
        super().__init__(message)
        self.field = "items"
        self.problems = problems


class PageError(ValueError):
    """`offset` or `limit` is not a whole number in range; `field` names it."""

    def __init__(self, message: str, field: str):
        super().__init__(message)
        self.field = field


class SpoolEditError(ValueError):
    """A spool change is refused; `field` names the body key it is about (`gross`, `remaining`, `empty`, `location`)."""

    def __init__(self, message: str, field: str):
        super().__init__(message)
        self.field = field


class NotCheckedOut(Exception):
    """The spool is not checked out (not loaded into a printer by the Hub): it cannot be returned and has no home to change."""

    def __init__(self, message: str = NOT_CHECKED_OUT):
        super().__init__(message)


class TagConflict(Exception):
    """reason "tag_on_other_spool": `other` is the spool holding the tag.
    reason "spool_has_other_tag": the target spool has a different tag; `other` is None."""

    def __init__(self, other: dict | None, message: str, reason: str = "tag_on_other_spool"):
        self.other = other
        self.reason = reason
        super().__init__(message)


class TagReserved(TagConflict):
    """reason "tag_save_pending": an unfinished save (`save_replay`) still has to link the tag; `other` is None."""

    def __init__(self, uid: str):
        from ..station.page import say
        self.uid = uid  # the tag
        super().__init__(None, say("save_tag_reserved"), reason="tag_save_pending")


class FilterError(ValueError):
    """`filter` is not one of FILTERS."""


class RenamePending(ValueError):
    """A rename job is unfinished and another one was asked for: finish (resume) the first one."""

    def __init__(self):
        super().__init__("Error: a rename of storage locations is not finished.\n"
                         "Fix: run it again with the same locations to finish it.")


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v) -> bool:
    """A real, finite number (not a bool; NaN and infinity would slip past every < and > check)."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _spool_lock(spool_id) -> threading.Lock:
    key = str(spool_id)
    with _SPOOL_LOCKS_GUARD:
        return _SPOOL_LOCKS.setdefault(key, threading.Lock())


def _used_locations(sm: Spoolman | InventoryProvider) -> Counter:
    """Spools per location text: every spool whose location is set, as today's "taken" set but counted."""
    return Counter(s["location"] for s in inventory_provider(sm).list_spools() if s.get("location"))


def _parent(it: dict) -> str | None:
    p = it.get("bambu_parent")
    return p.strip() if isinstance(p, str) and p.strip() else None


def _join_line(sm: Spoolman | InventoryProvider, f: dict, it: dict, result: AddResult, dry: bool) -> None:
    """The item's `line` names another line than the existing filament's own (`extra.line`, else the product
    derived from its name): it was edited in the app (the label read always sends the filament's own line), so
    set the filament's `extra.line` (other extra fields kept) and the filament moves to that line at the next
    grouping. The same line, no line, or no library to derive the filament's line from, writes nothing."""
    want = it.get("line").strip() if isinstance(it.get("line"), str) else ""
    if not want:
        return
    vendor = it["vendor"]
    try:
        have = lines_mod.product_of({**f, "vendor": {"name": vendor}}, library.load())
    except Exception:  # noqa: BLE001 - no library: only a set extra.line is known; else the line is unknown
        have = lines_mod._extra_line(f)
        if not have:
            return
    if lines_mod.line_id_for(vendor, want) == lines_mod.line_id_for(vendor, have):
        return
    fid = f"F{f['id']} " if f.get("id") is not None else ""
    if dry:
        result.lines.append(f"{fid}{vendor} {it['name']}: would set line to {want} (now {have})")
        return
    extra = {**(f.get("extra") or {}), "line": json.dumps(want)}
    inventory_provider(sm).update_filament(f['id'], {"extra": extra})
    f["extra"] = extra
    result.lines.append(f"{fid}{vendor} {it['name']}: line set to {want} (was {have})")


def _new_filament(sm: Spoolman | InventoryProvider, it: dict, vendor: dict, dry: bool) -> dict:
    extra = {k: json.dumps(it[k]) for k in ("nozzle_range", "bed_range") if it.get(k)}
    if isinstance(it.get("line"), str) and it["line"].strip():
        extra["line"] = json.dumps(it["line"].strip())
    note = it.get("note") or ""
    if it.get("price_line"):
        note = (note + " | " if note else "") + it["price_line"]
    body = {"name": it["name"], "vendor_id": vendor["id"], "material": it["material"], "density": it["density"],
            "diameter": 1.75, "weight": it["net"], "spool_weight": it["tare"], "comment": note, "extra": extra}
    for src, dst in (("color_hex", "color_hex"), ("nozzle", "settings_extruder_temp"),
                     ("bed", "settings_bed_temp")):
        if it.get(src):
            body[dst] = it[src]
    if it.get("price_per_kg"):
        body["price"] = round(it["price_per_kg"] * it["net"] / 1000, 2)
    return {"id": None, **body} if dry else inventory_provider(sm).create_filament(body)


def _read_back(sm: Spoolman | InventoryProvider, sid: int) -> dict:
    try:
        s = inventory_provider(sm).get_spool(sid)
    except SpoolmanError as e:
        raise RuntimeError(f"spool {sid} was not found after writing it") from e
    if not s or s.get("id") != sid:
        raise RuntimeError(f"spool {sid} was not found after writing it")
    return s


def _all_spools(sm: Spoolman | InventoryProvider) -> list[dict]:
    return inventory_provider(sm).list_spools(archived=True)


def by_tag(sm: Spoolman | InventoryProvider, uid: str) -> dict | None:
    uid = tags.normalize_uid(uid)
    return next((s for s in _all_spools(sm) if tags.stored(s) == uid), None)


def _record_lines(items: list[dict]) -> None:
    """Create or update each added item's line (with its bambu_parent) and request a rebuild. Never raises: the
    spools are in Spoolman already, and the next build groups them into lines anyway."""
    if not items:
        return
    try:
        lib = library.load()
        store = builds.system_store()
        with lines_mod.transaction() as ls:
            for it in items:
                vendor = it["vendor"].strip()
                product = (it.get("line") or "").strip() or lines_mod.product_of(
                    {"name": it["name"], "vendor": {"name": vendor}, "extra": {}}, lib) or it["material"].strip()
                lines_mod.ensure(ls, vendor, product, it["material"], bambu_parent=_parent(it), library=lib,
                                 store=store, used_fids=set())
        builds.request_rebuild("intake")
    except Exception as e:  # noqa: BLE001 - the add itself succeeded; a line problem shows at the next build
        log.warning("spools added, but recording their product lines failed: %s: %s", e.__class__.__name__, e)


def pick_sealed(sm: Spoolman | InventoryProvider, filament_id: int) -> int | None:
    """The spool to open for a filament: its lowest-id spool still carrying the SEALED marker, else None."""
    ids = [s["id"] for s in inventory_provider(sm).list_spools()
           if (s.get("filament") or {}).get("id") == filament_id and SEALED_COMMENT in (s.get("comment") or "")]
    return min(ids, default=None)


def known_locations(sm: Spoolman | InventoryProvider, configured: list[str]) -> list[str]:
    """The configured storage locations, then any other location a spool is at (the order GET locations gives)."""
    out = list(configured)
    for loc in sorted({s["location"] for s in inventory_provider(sm).list_spools() if s.get("location")}):
        if loc not in out:
            out.append(loc)
    return out
