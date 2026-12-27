"""The MCP tools of the `web` process (ports of filament-ops vm/server.py's tools, same names and arguments).

`Tools` holds the plain, synchronous implementations; the phone web app (intake_app.py) calls the same methods.
`register(mcp, tools)` publishes them on an MCPServer: each runs in a worker thread and returns indented JSON.
A deliberate refusal (`Problem`, a ValueError, a tag conflict, Spoolman's own error) reaches Claude as a tool error
with its text; anything else is a crash, logged here and shown as a generic failure (the SDK's rule).

They call the kit in-process: inventory (adds, links, opens), tagsources (the readers' last tap), profiles (preset
lines and builds), and the slot service or the kit's bridge for printer slots (slots.py). `instructions(cfg)` is
the connector's instructions: config `web_instructions`, else a text built from the owner's placement, locations
and tare hints (ops instructions.txt is the model).
"""
from __future__ import annotations

import json
import logging
from typing import Annotated, Callable

import anyio
from pydantic import BaseModel, Field

from .. import config, demo, event_sink, inventory, modules, placement, storage, storage_api, tags, tagsources
from ..inventory import AddFailed, TagConflict, save_request
from ..profiles.errors import ProfileError
from ..spoolman import Spoolman, SpoolmanError
from ..station.page import say
from . import presets, slots
from .errors import HubRefusal, Problem, TapChanged

log = logging.getLogger(__name__)

MAX_FILAMENTS = 60
OLD_TAP = 900  # seconds: a tap this old may not be the spool the user is holding


def ago(s) -> str:
    s = int(s or 0)
    return f"{s} s ago" if s < 60 else f"{s // 60} min ago" if s < 3600 else f"{s // 3600} h ago"


class SpoolItem(BaseModel):
    vendor: str
    name: Annotated[str, Field(description="e.g. 'High Speed PLA+ 2.0 Grey'; reuse an existing filament's exact name")]
    material: str
    net: Annotated[float, Field(description="net filament grams")]
    tare: Annotated[float, Field(description="empty spool grams")]
    density: float
    count: int
    color_hex: Annotated[str | None, Field(description="no #")] = None
    nozzle: int | None = None
    bed: int | None = None
    lot: str | None = None
    nozzle_range: Annotated[str | None, Field(description="e.g. '200-230'")] = None
    bed_range: str | None = None
    price_per_kg: float | None = None
    price_line: Annotated[str | None, Field(description="'Price: $X/kg - <source>'")] = None
    note: Annotated[str | None, Field(description="label facts and which values are estimates")] = None
    location: Annotated[str | None, Field(description="default: the sealed-stock location")] = None
    sealed: Annotated[bool | None, Field(description="false = already out of its bag/box: no SEALED comment")] = None
    gross: Annotated[float | None, Field(description="opened spool's scale weight incl. spool (count 1): "
                                                     "remaining = gross - tare")] = None
    spool_note: Annotated[str | None, Field(description="appended to each spool's comment")] = None
    line: Annotated[str | None, Field(description="only for a new filament: its product line without the colour, "
                                                    "e.g. 'PLA+ 2.0' (ignored for an existing filament)")] = None
    bambu_parent: Annotated[str | None, Field(description="only for a new filament: the Bambu Studio base preset "
                                                            "for its new line (ignored for an existing filament)")] = None
    existing_filament_id: Annotated[int | None, Field(description="the number of an existing filament to join, as "
                                                                   "find_spools or a read gives it")] = None  # filament the add joins


def _num(v) -> float | int | None:
    """A whole float as int, so Spoolman and the add's validation see what a JSON body would carry."""
    return int(v) if isinstance(v, float) and v.is_integer() else v


def item_dict(it: SpoolItem) -> dict:
    d = it.model_dump(exclude_none=True)
    return {k: _num(v) if k in ("net", "tare", "gross", "price_per_kg") else v for k, v in d.items()}


class Tools:
    def __init__(self, sm: Spoolman, *, kit_api=None, load_config: Callable[[], dict] = config.load,
                 kit_writes: bool = False, hub_saves: bool = False):
        self.sm = sm
        self._kit = kit_api
        # the web unit (build_app): preset/line writes go to the kit API, which owns profiles/ (the web unit's user may not write it)
        self.kit_writes = kit_writes
        self._hub_saves = hub_saves  # the web unit: the Hub adds and opens spools for it (`asks_hub`)
        self._load = load_config

    def cfg(self) -> dict:
        return self._load()

    def _rules(self):
        if self._load is config.load:
            return storage.current()
        return storage.migrate(self.cfg())              # a config handed in (tests, a dev copy): its old keys

    def storage_list(self):
        """The storage list as this unit may read it: storage.xml, never written from here (the web unit's user may
        not), else the old keys built in memory; a config handed in (tests, a dev copy) is built from its old keys."""
        if self._load is config.load:
            return storage.peek()
        return storage.migrate(self.cfg())

    def _need(self, module: str) -> None:
        if module not in modules.enabled(self.cfg()):
            raise Problem(f"the {module} module is off on this server")

    # ---------- inventory ----------

    def find_spools(self, query: str = "", sealed_only: bool = False, location: str | None = None,
                    offset: int = 0, limit: int = MAX_FILAMENTS) -> dict:
        """Filaments matching every word of `query` (vendor, name, material), with their spools; a `query` that is one
        spool number also finds that spool, emptied or not (`inventory.spool_number`). `offset` and
        `limit` page through them (`total`, `offset` and `has_more` in the reply say what is left)."""
        words = (query or "").lower().split()
        out: dict[int, dict] = {}
        named = inventory.spool_number(query or "")  # the one spool found by number, the only archived one shown
        for s in self.sm.get("spool" if named is None else "spool?allow_archived=true"):
            f = s.get("filament") or {}
            vendor = (f.get("vendor") or {}).get("name") or ""
            hay = f"{vendor} {f.get('name') or ''} {f.get('material') or ''}".lower()
            sealed = inventory.SEALED_COMMENT in (s.get("comment") or "")
            unmatched = s["id"] != named and (s.get("archived") or any(w not in hay for w in words))
            if unmatched or (sealed_only and not sealed):
                continue
            if location and location.lower() not in (s.get("location") or "").lower():
                continue
            e = out.setdefault(f.get("id"), {"filament_id": f.get("id"), "vendor": vendor, "name": f.get("name"),
                                             "material": f.get("material"), "net_g": f.get("weight"),
                                             "tare_g": f.get("spool_weight"), "color_hex": f.get("color_hex"),
                                             "spools": []})
            e["spools"].append({"spool_id": s["id"], "location": s.get("location"),
                                "remaining_g": s.get("remaining_weight"), "sealed": sealed, "lot": s.get("lot_nr"),
                                "tagged": bool(tags.stored(s)), **({"empty": True} if inventory.state_of(s) == "empty" else {})})
        res = sorted(out.values(), key=lambda e: (str(e["vendor"]).lower(), str(e["name"] or "").lower()))
        for e in res:
            e["spools"].sort(key=lambda s: s["spool_id"])
        rows, paging = inventory.page(res, offset, limit)
        return {"matches": len(res), "filaments": rows, "truncated": paging["has_more"], **paging}

    def add_spools(self, items: list[dict], dry_run: bool = True, link_tag: str | None = None, *,
                   new_filaments_only_lines: bool = False, ai_note: bool = False, via_hub: bool = False,
                   save=None) -> dict:
        """Add spools (vendor + name reuse an existing filament). `link_tag` (the web app): the tag a label read
        saw; nothing is added when it is no longer the readers' last tap (checked while the inventory is locked).
        `new_filaments_only_lines` (the MCP path, ): `line` / `bambu_parent` are dropped from items that
        match an existing filament, so a routine add never moves that filament to another preset line (the web
        app sends the label read's own line, which is the filament's, and keeps them).
        `ai_note` (the MCP path): a dry run ends with the instruction to call again with dry_run=false, which is
        text for an AI client, so the web app's preview leaves it out.
        `via_hub` (the connector, with `kit_writes` and the Enterprise module on): the add is the Hub's `POST /api/intake/add` with this unit's
        token, so the Hub's role check for the web unit decides it, not this process writing Spoolman.
        `save` (the Hub's own page): writes a real add in the place of `inventory.add_and_link`, with the save's record."""
        notes: list[str] = []
        if new_filaments_only_lines and isinstance(items, list):
            items = self._drop_lines_of_existing(items)
        if self.asks_hub():
            return self.add_by_hub({"items": items, "dry_run": bool(dry_run), "link_tag": link_tag}, ai_note=ai_note)
        if via_hub and self._through_hub():
            res = self.kit().post("/api/intake/add", {"items": items, "dry_run": bool(dry_run)})
            if res.get("dry") and ai_note:
                notes.append("dry run: nothing written. Show the user, then call again with dry_run=false.")
            return {"output": "\n".join([*(res.get("lines") or []), *notes]), "exit_code": 0,
                    "spool_ids": res.get("spool_ids") or [], "dry": bool(res.get("dry")), "items": res.get("items") or []}
        uid = tags.normalize_uid(str(link_tag)) if link_tag else None
        tag_check = self._still_on_reader(uid) if uid else None
        if save is not None and not dry_run:
            r = save(self.sm, items, self._rules(), uid, tag_check)
        else:
            r = inventory.add_and_link(self.sm, items, self._rules(), bool(dry_run), uid, tag_check=tag_check)
            if r.dry and uid and r.lines and r.lines[-1] == f"would link tag {uid}":    # the readers are asked without the lock
                if (found := tagsources.still_there(self.cfg(), uid)) != "same":
                    r.tag_refused = say(f"save_tag_{found}")
                    r.lines[-1] = f"tag not linked: {r.tag_refused}"
        if r.dry and ai_note:
            notes.append("dry run: nothing written. Show the user, then call again with dry_run=false.")
        return {"output": "\n".join(r.lines + notes), "exit_code": 0, "spool_ids": r.spool_ids, "dry": r.dry,
                "items": r.items, **({"tag_text": r.tag_refused} if r.dry and r.tag_refused else {})}

    def add_once(self, items, dry_run: bool, link_tag: str | None, *, body: dict, scope: str, history: dict) -> dict:
        """The Hub's own Add for a page: with the save's record, the history and what the page may do with its id. `body`:
        the request as `save_identity.unpack` gives it; `scope`: its sender; `history`: who is named in the history."""
        if dry_run:
            return {**self.add_spools(items, True, link_tag), **save_request.offer(self.sm, scope)}
        asked, told = save_request.asked(body, scope), {}

        def save(sm, items, rules, uid, tag_check):
            r = save_request.save(sm, items, rules, uid, save=asked, tag_check=tag_check, history={**history, "tag": uid})
            told.update(save_request.notes(r), **({"history_id": r.history_id} if r.history_id else {}))
            return r
        return {**self.add_spools(items, False, link_tag, save=save), **told}

    def asks_hub(self) -> bool:
        """Adding and opening spools is the Hub's work: for the web unit on a Hub without a sign-in, which is where the Hub
        takes the two from it (`api.middleware._web_save_may`). Then this unit never writes them itself."""
        from .. import datastore_mode, enterprise
        return (self._hub_saves and datastore_mode.read_mode().mode == datastore_mode.HOME
                and not enterprise.auth_enabled(self.cfg()))

    def asks_hub_to_add(self) -> bool:
        """The page's Add is the Hub's: as `asks_hub`, and in ENTERPRISE_PG with and without a sign-in, because only the
        Hub writes the records of saves there."""
        from .. import datastore_mode
        return self.asks_hub() or (self._hub_saves and datastore_mode.read_mode().mode == datastore_mode.ENTERPRISE_PG)

    def add_by_hub(self, fields: dict, *, save: dict | None = None, ai_note: bool = False,
                   person: tuple[str, str] | None = None) -> dict:
        """The Hub's answer to an add. `save`: the page's `save_id` and `save_sender`. `person`: (session token,
        browser address) of a signed-in visitor, so that the Hub judges and records the add as theirs."""
        body = {**fields, "by": self._who()}
        out = self._ask_hub("/api/web/add", {"save_replay_v1": {**body, **save}} if save else body, keyed=save is not None,
                            person=person)
        return self._with_note(out, ai_note, "dry run: nothing written. Show the user, then call again with dry_run=false.")

    @staticmethod
    def _who() -> str:
        from . import event_outbox
        return "page" if event_sink.current_actor().get("id") == event_outbox.ACTOR_PHONE["id"] else "connector"

    @staticmethod
    def _with_note(out: dict, ai_note: bool, note: str) -> dict:
        return {**out, "output": f"{out.get('output') or ''}\n{note}".strip()} if ai_note and out.get("dry") else out

    def _ask_hub(self, path: str, body: dict, *, keyed: bool = False, person: tuple[str, str] | None = None) -> dict:
        """HubRefusal when the Hub refuses, is older, or does not answer in time. A save with an id then says `save_state`:
        what the Hub said, else "open", so that the page keeps it."""
        try:
            kit = self.kit()
            if person is None:
                return kit.post(path, body)
            token, client = person      # this unit's own token vouches for the browser's address
            return kit.post(path, body, bearer=token, headers={"X-Forwarded-For": client, "X-Spoolwarden-Web-Unit": kit._token()})
        except slots.SlotError as e:
            dry = body.get("dry_run", False) is True
            fields = {k: v for k, v in e.reply.items() if k != "by_hub"} or (dict(e.body) if isinstance(e.body, dict) else {})
            if keyed:
                fields.setdefault("save_state", save_request.OPEN)
            if e.http is None and e.code == "unreachable":
                say_ = "save_hub_silent" if keyed or dry else "save_hub_silent_plain"
                raise HubRefusal(say(say_), 503, {"error": "hub_unreachable", **fields}) from e
            if e.http in ((404, 405) if person else (403, 404, 405)) and not e.reply.get("by_hub"):
                raise HubRefusal(say("save_hub_old"), 503, {**fields, "error": "hub_too_old"}) from e
            raise HubRefusal(str(e), e.http if e.http and (e.http != 401 or person) else 502, {"error": e.code or "refused", **fields}) from e

    def _still_on_reader(self, uid: str):
        """The check that a spool's tag is still the readers' last tap: TapChanged with what the person sees."""
        def check() -> None:
            found = tagsources.still_there(self.cfg(), uid)
            if found != "same":
                raise TapChanged(say(f"save_tag_{found}"), "tap_changed" if found != "silent" else "tag_reader_silent")
        return check

    def _through_hub(self) -> bool:
        """The connector's spool writes go through the Hub (api.ENTERPRISE_WEB_ROUTES) when this unit writes through
        the kit API and the Enterprise module is on; otherwise it writes Spoolman itself, as before."""
        if not self.kit_writes:
            return False
        from .. import datastore_mode
        # Read the mode first so damaged settings cannot divert a write away from the Hub's RBAC.
        return datastore_mode.enterprise_auth_forced() or "enterprise" in modules.enabled(self.cfg())

    def _drop_lines_of_existing(self, items: list) -> list:
        have = {(str((f.get("vendor") or {}).get("name") or "").lower(), str(f.get("name") or "").lower())
                for f in self.sm.get("filament")}
        out = []
        for it in items:
            if isinstance(it, dict) and (str(it.get("vendor", "")).lower(), str(it.get("name", "")).lower()) in have:
                it = {k: v for k, v in it.items() if k not in ("line", "bambu_parent")}
            out.append(it)
        return out

    def tag_state(self) -> dict:
        """The newest tap on any reader, the spool it is linked to, and spools whose tag is one byte apart."""
        t = tagsources.latest(self.cfg())
        if not t:
            return {"nfc_id": None, "spool": None, "near": [],
                    "text": "No tag read on any reader yet: tap one."}
        uid = _uid(t["nfc_id"])
        base = {"nfc_id": uid or t["nfc_id"], "read_at_unix": t.get("read_at_unix"),
                "age_seconds": t["age_seconds"], "reader": t["reader"], "held": t.get("held", False)}
        when = f"{ago(t['age_seconds'])} on the {t['reader']} reader"
        if uid is None:
            return {**base, "spool": None, "near": [], "text": f"last tag: {t['nfc_id']} {when} (not a tag UID)"}
        owner = inventory.by_tag(self.sm, uid)
        near = inventory.tag_neighbours(self.sm, uid)
        text = [f"last tag: {uid}  {when}"]
        text.append(f"  linked in Spoolman: {inventory.describe(owner)}" if owner
                    else "  not linked to any spool yet (a new tag): ready to link")
        near = [i for i in near if not owner or i != owner["id"]]
        if near:
            text.append(f"  note: tags from one batch differ in a single byte; don't confuse it with spool(s) {near}")
        return {**base, "spool": _spool_view(owner) if owner else None, "near": near, "text": "\n".join(text)}

    def open_spool(self, spool: int | None = None, filament: int | None = None, location: str | None = None,
                   gross: float | None = None, remaining: float | None = None, humidity: float | None = None,
                   force: bool = False, dry_run: bool = True, ai_note: bool = False,
                   nfc_id: str | None = None, read_at: float | None = None, check_tap: bool = False,
                   via_hub: bool = False) -> dict:
        """Link the readers' last tap to a spool (or a filament's lowest-id sealed spool) and mark it opened.
        `ai_note`: the MCP path adds the call-again instruction to a dry run (see add_spools). `nfc_id` / `read_at` (the web
        app, optional): the tap the caller looked at; the call is refused when the last tap is another one. With `check_tap` the
        two are compared even when they are None (the caller saw no tag: a tap that has appeared since is refused)."""
        if (spool is None) == (filament is None):
            raise Problem("give exactly one of spool or filament")
        if self.asks_hub():
            out = self._ask_hub("/api/web/open", {
                "spool": spool, "filament": filament, "location": location or None, "gross": _num(gross), "remaining": _num(remaining),
                "humidity": _num(humidity), "force": bool(force), "dry_run": bool(dry_run), "nfc_id": nfc_id, "read_at": read_at,
                "check_tap": bool(check_tap), "by": self._who()})
            return self._with_note(out, ai_note, "dry run: nothing changed. Show the user, then call again with dry_run=false.")
        t = tagsources.latest(self.cfg())
        if not t:
            raise Problem("No tag read on any reader yet: tap the tag on a reader first.")
        uid = _uid(t["nfc_id"])
        if uid is None:
            raise Problem(f"the last tap {t['nfc_id']!r} is not a tag UID: tap again")
        if check_tap or nfc_id is not None or read_at is not None:
            if (check_tap or nfc_id is not None) and _uid(nfc_id) != uid:
                raise TapChanged("A new tag was tapped. Preview again.")
            if (check_tap or read_at is not None) and t.get("read_at_unix") != read_at:
                raise TapChanged("The tag was tapped again. Preview again.", "tap_again")
        if spool is None:
            spool = inventory.pick_sealed(self.sm, filament)
            if spool is None:
                raise Problem(f"filament {filament} has no sealed spool; give the spool id instead")
        notes = []
        if t["age_seconds"] > OLD_TAP and not t.get("held"):
            notes.append(f"note: the last tap was {ago(t['age_seconds'])}; if the user just tapped this spool, "
                         "the reader may have missed it")
        near = inventory.tag_neighbours(self.sm, uid)
        if near:
            notes.append(f"note: spool(s) {near} carry a tag one byte apart from {uid} (same batch)")
        if via_hub and self._through_hub():  # the connector: the Hub links it, under the web unit's role (add_spools)
            out = self.kit().post(f"/api/spools/{int(spool)}/link", {
                "tag": uid, "gross": _num(gross), "location": location or None, "force": bool(force),
                "dry_run": bool(dry_run), "humidity": _num(humidity), "remaining": _num(remaining)})["spool"]
        else:
            out = inventory.open_spool(self.sm, int(spool), uid, self._rules(), gross=_num(gross),
                                       location=location or None, force=bool(force), dry=bool(dry_run),
                                       humidity=_num(humidity), remaining=_num(remaining),
                                       tag_check=self._still_on_reader(uid))
        head = (f"{'would link' if dry_run else 'linked'} tag {uid} ({ago(t['age_seconds'])} on the {t['reader']} "
                f"reader) to {inventory.describe(out)}")
        if dry_run and ai_note:
            notes.append("dry run: nothing changed. Show the user, then call again with dry_run=false.")
        return {"output": "\n".join([head, *notes]), "exit_code": 0, "spool": _spool_view(out), "dry": bool(dry_run),
                "nfc_id": uid, "read_at": t.get("read_at_unix")}     # the tap this answer is about: a page sends it back to link exactly that

    # ---------- presets ----------

    def preset_status(self) -> dict:
        self._need("presets")
        return presets.status(self.sm)

    def list_lines(self, vendor: str | None = None) -> dict:
        self._need("presets")
        return presets.list_lines(vendor)

    def find_parents(self, text: str) -> dict:
        self._need("presets")
        return presets.find_parents(text)

    def kit(self):
        if self._kit is None:
            self._kit = slots.KitApi()
        return self._kit

    def add_filaments_to_line(self, line: str, filament_ids: list[int]) -> dict:
        self._need("presets")
        if self.kit_writes:
            return self.kit().post("/api/profiles/web/line_add", {"line": line, "ids": filament_ids})
        return presets.add_ids(self.sm, line, filament_ids)

    def add_line(self, name: str, vendor: str, filament_ids: list[int], orca_parent: str, bs_template: str) -> dict:
        self._need("presets")
        if self.kit_writes:
            return self.kit().post("/api/profiles/web/line_new", {
                "name": name, "vendor": vendor, "ids": filament_ids, "orca_parent": orca_parent,
                "bs_template": bs_template})
        return presets.add_line(self.sm, name, vendor, filament_ids, orca_parent, bs_template)

    def generate(self) -> dict:
        self._need("presets")
        if self.kit_writes:
            return self.kit().post("/api/profiles/web/generate", {})
        return presets.generate()

    # the phone page's "presets in your slicers can be updated" (not MCP tools: register() does not publish them)
    def preset_updates(self) -> dict:
        self._need("presets")
        from ..profiles import builds
        return builds.updates_view()

    def accept_preset_updates(self, stamp, names) -> dict:
        self._need("presets")
        body = {"stamp": stamp, "names": names}
        if self.kit_writes:
            return self.kit().post("/api/profiles/web/updates_accept", body)
        from .. import profiles_api
        return profiles_api.accept_updates(body, "web", "web preset updates accept")

    def restore_deleted_presets(self) -> dict:
        self._need("presets")
        if self.kit_writes:
            return self.kit().post("/api/profiles/web/restore_deleted", {})
        from .. import profiles_api
        return profiles_api.restore_deleted("web", "web restore deleted")

    # ---------- printer slots ----------

    def kit_bridge(self):
        """The kit server's API (slots.KitApi): the printer slot tools and the reader API, with the printers module
        on. (A `slot_service` left in config.json from the old standalone scanner is ignored.)"""
        if "printers" not in modules.enabled(self.cfg()):
            raise Problem("no printer slots on this server: the printers module is off")
        if self._kit is None:
            self._kit = slots.KitApi()
        return self._kit

    def printer_slots(self, printer: str | None = None) -> dict:
        return slots.bridge_slots(self.kit_bridge(), printer)

    def printer_set_slot(self, spool: int, slot: str, dry_run: bool = True, printer: str | None = None,
                         ai_note: bool = False) -> dict:
        return slots.bridge_set_slot(self.kit_bridge(), spool, slot, dry_run, printer, ai_note=ai_note)


def _uid(v) -> str | None:
    try:
        return tags.normalize_uid(str(v))
    except (ValueError, TypeError):
        return None


def _spool_view(s: dict) -> dict:
    f = s.get("filament") or {}
    return {"id": s.get("id"), "filament_id": f.get("id"), "vendor": (f.get("vendor") or {}).get("name"),
            "name": f.get("name"), "material": f.get("material"), "location": s.get("location"),
            "remaining_g": s.get("remaining_weight"), "first_used": s.get("first_used"), "nfc_id": tags.stored(s),
            "sealed": inventory.SEALED_COMMENT in (s.get("comment") or ""), "extra": s.get("extra") or {}}


def error_text(e: BaseException) -> str | None:
    """The text a caller may see for a deliberate refusal; None for a crash (logged, not shown)."""
    from .. import datastore_mode
    if isinstance(e, slots.SlotError) and e.http == 503 and e.code == datastore_mode.REFUSAL_CODE:
        return str(e)  # The Hub client already rendered the safe reason, action and any spools added by the Hub.
    refused = datastore_mode.refusal_from(e)    # a database mode refusal: its sentence and the action (NV13)
    if refused is not None:
        text = f"{datastore_mode.REASONS.get(refused.reason, refused.reason)} {refused.action}".strip()
        partial = getattr(e, "partial", None)   # an add that stopped part-way: the spools it already made
        return f"{text} (spools already added: {partial.spool_ids})" if partial is not None else text
    if isinstance(e, TagConflict):
        return f"{e} (force moves it; ask the user first)" if e.reason == "tag_on_other_spool" else str(e)
    if isinstance(e, AddFailed):
        return f"{e.shown} (spools already added: {e.partial.spool_ids})"
    if isinstance(e, SpoolmanError):
        return "The inventory is not reachable" if e.status is None else e.shown
    if isinstance(e, ProfileError):
        return e.message
    if isinstance(e, demo.DemoError):    # a stop of the demo ("Not in the demo.")
        return e.message
    if isinstance(e, ValueError):        # Problem, and the validation in inventory / intake / tags
        return str(e) or type(e).__name__
    return None


# ---------- instructions ----------

def _place_name(x) -> str:
    """A place as the connector's text names it: a containers location as its numbered names."""
    if x.type == storage.CONTAINERS:
        return f"'{x.container_prefix()}NN' (01-{x.count:02d})"
    return f"'{x.name}'"


def _placement_text(st) -> str:
    """Where a spool with no location goes, from the storage list: each material a location names, then the rest."""
    by_name = {x.name: x for x in st.locations}
    parts = []
    for m in storage_api.view(st, {})["order_by_material"]:
        parts.append(f"{m['material']} goes to " + ", then ".join(_place_name(by_name[n]) for n in m["locations"]))
    rest = ", then ".join(_place_name(by_name[n]) for n in placement.order(st))
    return "; ".join(parts + [("other materials go to " if parts else "every material goes to ") + rest])


def instructions(cfg: dict, st=None) -> str:
    """The connector's instructions. `st` is the storage list (Tools.storage_list); none = built from cfg's old keys."""
    own = cfg.get("web_instructions")
    if isinstance(own, str) and own.strip():
        return own.strip()
    st = st if st is not None else storage.migrate(cfg)
    sealed = st.sealed_location().name
    locs = ", ".join(f"'{x.name}'" for x in st.locations)
    hints = (cfg.get("intake") or {}).get("tare_hints") or {}
    hint_text = ", ".join(f"{v} {g}" for v, g in sorted(hints.items(), key=lambda kv: str(kv[0]).lower()))
    tares = (f"Tares: {hint_text}, else the printed or a sibling filament's, else 200 marked as an estimate."
             if hint_text else "Tares: the printed spool weight or a sibling filament's, else 200 marked as an "
                               "estimate.")
    place = _placement_text(st)
    return "\n".join([
        "Filament inventory (Spoolman) and slicer presets for the user's printers.",
        "NEW SPOOLS from label photos: find_spools first (same vendor + product + colour already there? then reuse "
        "its exact vendor+name so spools join it). Then add_spools with dry_run=true, show the user, then "
        f"dry_run=false. A spool already out of its bag/box: sealed=false (no SEALED comment; {place}). Name new "
        "colours like their siblings ('<Line> <Colour>'); material PLA for every PLA variant. Set line (and "
        "bambu_parent) only for a new filament; a reused filament keeps its own line. " + tares +
        " Densities: PLA 1.24, PETG 1.27, ABS 1.04, ASA 1.07, TPU 1.21, PC 1.20. "
        f"Storage locations: {locs} ('{sealed}' is the default for sealed spools). Then refresh presets (below).",
        "OPENING A SPOOL: the user taps its NFC tag on a reader first, then sends name/photo, weight, location, "
        "humidity; wait until they're done. tag_state shows the last tap; open_spool dry_run=true then false. A bare "
        f"weight from the user is GROSS (pass gross). With no location, {place}. If the tag belongs to another "
        "spool, ask before force.",
        "PRESETS after new filaments: preset_status (filaments no line records yet; each joins a line by its name "
        "at the next build) -> add_filaments_to_line when that line would be wrong, or find_parents then add_line "
        "for a new brand or product line -> generate. The desktop installs each build by itself the next time the "
        "slicers are closed (preset_status shows waiting_for_desktop). Never delete presets here.",
        "PRINTER SLOTS: printer_slots shows what each AMS slot holds and its assigned spool. To put a spool in a "
        "slot (the user loaded it): find_spools for its spool id, then printer_set_slot dry_run=true, show the "
        "user the preset it picked, then dry_run=false. no_preset means the filament needs a preset line first "
        "(PRESETS), then generate, and the desktop must install it.",
        "Never connect to a printer directly; the printer tools go through the server.",
    ])


# ---------- MCP registration ----------

# module level: the tools' annotations are evaluated in this module's globals (postponed annotations)
SLOT_ARG = ("a slot label from printer_slots: A1-A4, B1 ... for 4-slot AMS units, HT-A, HT-B ... for AMS HT units, "
            "Ext or Ext-L / Ext-R for the external spool holders. The H2D's old names still work: '1'-'4' (first "
            "AMS), 'HT1', 'HT2' ..., 'EXT-L' / 'EXT-R'")

def register(mcp, tools: Tools) -> None:
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp_types import ToolAnnotations

    read = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    write = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)

    async def call(fn, *args, **kw) -> str:
        try:
            res = await anyio.to_thread.run_sync(lambda: fn(*args, **kw))
        except Exception as e:  # noqa: BLE001 - a refusal becomes a tool error with its text
            text = error_text(e)
            if text is None:
                log.exception("tool %s failed", getattr(fn, "__name__", fn))
                raise
            raise ToolError(text) from None
        return json.dumps(res, indent=1, ensure_ascii=False)

    @mcp.tool(annotations=read)
    async def find_spools(query: Annotated[str, Field(description="words that must all appear in vendor/name/material, "
                                                      "or one spool number (10 or #10), emptied or not")] = "",
                          sealed_only: bool = False, location: str | None = None) -> str:
        """Search Spoolman: matching filaments with their spools (id, location, remaining g, sealed, lot, tagged)."""
        return await call(tools.find_spools, query, sealed_only, location)

    @mcp.tool(annotations=write)
    async def add_spools(items: list[SpoolItem], dry_run: bool = True) -> str:
        """Add new spools. A filament with the same vendor + name is reused, otherwise created (with its vendor).
        Run with dry_run=true, show the user, then dry_run=false. New filaments then join a preset line
        (preset_status)."""
        return await call(tools.add_spools, [item_dict(i) for i in items], dry_run, None,
                          new_filaments_only_lines=True, ai_note=True, via_hub=True)

    @mcp.tool(annotations=read)
    async def tag_state() -> str:
        """Last NFC tag tapped on any of the server's readers (the newest tap wins) and the Spoolman spool it is
        linked to, if any."""
        return await call(tools.tag_state)

    @mcp.tool(annotations=write)
    async def open_spool(spool: Annotated[int | None, Field(description="spool id")] = None,
                         filament: Annotated[int | None, Field(description="filament id: uses its lowest-id sealed spool")] = None,
                         location: str | None = None,
                         gross: Annotated[float | None, Field(description="scale weight incl. spool (a bare weight from the user)")] = None,
                         remaining: Annotated[float | None, Field(description="filament grams only")] = None,
                         humidity: Annotated[float | None, Field(description="box hygrometer %")] = None,
                         force: Annotated[bool, Field(description="move a tag linked to another spool; ask the user first")] = False,
                         dry_run: bool = True) -> str:
        """Link the last tapped NFC tag to a spool and mark it opened (first_used, location, weight, humidity;
        removes SEALED). Give spool or filament. With no weight it stays full; with no location it goes where the
        server's placement rules say (see the instructions)."""
        return await call(tools.open_spool, spool, filament, location, gross, remaining, humidity, force, dry_run, ai_note=True,
                          via_hub=True)

    @mcp.tool(annotations=read)
    async def preset_status() -> str:
        """Spoolman filament ids not in any preset line yet (with the lines that brand has), the last build, and
        whether the desktop has installed it yet."""
        return await call(tools.preset_status)

    @mcp.tool(annotations=read)
    async def list_lines(vendor: str | None = None) -> str:
        """Preset lines (one per brand + product line) with their Spoolman filament ids and parents."""
        return await call(tools.list_lines, vendor)

    @mcp.tool(annotations=read)
    async def find_parents(text: str) -> str:
        """Search Bambu Studio system presets (and Orca '@System' parents) to build a line on, e.g. 'PETG-CF'.
        Prefer the maker's own preset."""
        return await call(tools.find_parents, text)

    @mcp.tool(annotations=write)
    async def add_filaments_to_line(line: str, filament_ids: list[int]) -> str:
        """Put Spoolman filament ids into an existing preset line (same brand). This moves a filament out of any
        other line it is in, and pins it here by setting its Spoolman extra.line to this line (later builds keep
        it here). Refuses a filament already in this line or of another brand."""
        return await call(tools.add_filaments_to_line, line, filament_ids)

    @mcp.tool(annotations=write)
    async def add_line(name: Annotated[str, Field(description="'<Brand> <Line>'")], vendor: str,
                       filament_ids: list[int],
                       orca_parent: Annotated[str, Field(description="from find_parents")],
                       bs_template: Annotated[str, Field(description="from find_parents")]) -> str:
        """Create a preset line for a new brand or product line (PLA variants use PLA parents)."""
        return await call(tools.add_line, name, vendor, filament_ids, orca_parent, bs_template)

    @mcp.tool(annotations=write)
    async def generate() -> str:
        """Request a build of all presets from Spoolman + the lines, keeping the user's in-app edits. The desktop
        installs the build the next time the slicers are closed."""
        return await call(tools.generate)

    slots_doc = ("Every printer's AMS and external slots (any printer, any number of AMS units): the slot label, "
                 "what the printer has loaded (type, colour, present) and the Spoolman spool assigned to it, plus "
                 "the printer state. printer = an id or name to show only that printer.")
    set_doc = ("Set a printer AMS slot to a spool, exactly like tapping its NFC tag: the printer gets the user's "
               "own preset for that filament (never Generic; refused with no_preset if none exists), and Spoolman "
               "records the spool in that slot, releasing the spool that was there. Run with dry_run=true, show the "
               "user, then dry_run=false.")

    async def _slots(printer: Annotated[str | None, Field(description="printer id or name; default all")] = None
                     ) -> str:
        return await call(tools.printer_slots, printer)

    async def _set(spool: Annotated[int, Field(description="Spoolman spool id (find_spools)")],
                   slot: Annotated[str, Field(description=SLOT_ARG)], dry_run: bool = True,
                   printer: Annotated[str | None, Field(description="printer id or name, when several are set up")] = None
                   ) -> str:
        return await call(tools.printer_set_slot, spool, slot, dry_run, printer, ai_note=True)

    mcp.tool(name="printer_slots", description=slots_doc, annotations=read)(_slots)
    mcp.tool(name="printer_set_slot", description=set_doc, annotations=write)(_set)
