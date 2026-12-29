"""The intake station's button flow, server side: look up a tapped tag, recognise a spool from one photo, save.

The station runs the flow (its buttons, lamps, display, camera and scale are local); these calls are stateless.
Every answer carries `display`: ready-made lines for the station's screen (a title of TITLE_WIDTH characters and
up to two lines of DISPLAY_WIDTH; the station keeps its last rows for its own hints and the temperature line).
The tag, recognise and save answers also carry `speak`: the first two lines' words with the material spelled for the
voice (spoken.py); the station says it when it is there, else the display lines.

Recognition: `intake.read_labels` with the server's readers (`intake.reader_order`): the local reader
(local_intake) and Claude (ai_intake), by default the local one first and Claude when it is unsure or fails; with
neither on, nothing ("use phone"). The daily cap is taken only for a Claude read.

Saving a new spool: the photo's sealed / opened decides; when the photo can't tell (sealed_reason 'unsure') or
no recogniser read it, the weight decides: within SEALED_TOLERANCE g of a full spool (net + tare) is sealed. An
opened spool gets remaining = gross - tare and its location from the placement rules; a sealed one keeps its
net weight. The tag is linked either way (a sealed spool's link leaves it sealed). An existing spool (its tag
already linked) only gets its weight: remaining = gross - its tare.
"""
from __future__ import annotations

import logging
import textwrap
import unicodedata

from . import datastore_mode, intake, inventory, spoken, tags
from .inventory import save_replay, save_request
from .inventory.save_replay import SaveError
from .inventory_client import InventoryError
from .inventory_port import inventory_provider
from .station.page import catalogue_text as _t

log = logging.getLogger(__name__)

# the Weigh Station's texts for a checked-out spool: the string catalogue's, the English as the fallback
TEXT_RETURNED = _t("station_returned", "Returned")
TEXT_HOME = _t("station_home", "Home: {home}")
TEXT_HOME_NONE = _t("station_home_none", "not recorded")
TEXT_RETURN_TO = _t("station_return_to", "to {location}")
TEXT_RETURN_LEFT = _t("station_return_left", "{grams} g left")
TEXT_WOULD_RETURN = _t("station_would_return", "Would return")
TEXT_NOT_CHECKED_OUT = _t("station_not_checked_out", "Not checked out")
SAID_RETURNED_TO = _t("station_said_returned_to", "Returned to {location}.")
SAID_RETURNED = _t("station_said_returned", "Returned.")

# SSD1306 128x64: a bold title row (~16 chars), body rows of 21 chars; the station uses body rows 3-4 itself
DISPLAY_LINES, TITLE_WIDTH, DISPLAY_WIDTH = 3, 16, 21
SEALED_TOLERANCE = 20  # g: a gross weight this close to net + tare is a full (sealed) spool


class FlowError(Exception):
    """A refusal the station shows: `code` for the station's logic, `display` for its screen."""

    def __init__(self, status: int, code: str, message: str, display: list[str], **extra):
        super().__init__(message)
        self.status, self.code, self.display, self.extra = status, code, display, extra


def _ascii(s: str) -> str:
    """The screen's character set: printable ASCII (accents dropped, anything else gone)."""
    return "".join(c for c in unicodedata.normalize("NFKD", str(s)) if " " <= c <= "~")


def lines(title: str, *parts: str) -> list[str]:
    """Screen lines: the title (cut to TITLE_WIDTH), then the parts wrapped to DISPLAY_WIDTH; DISPLAY_LINES in all
    (the station keeps its last body rows for its own hints and the temperature line)."""
    out = [_ascii(title)[:TITLE_WIDTH]]
    for p in parts:
        if p:
            out += textwrap.wrap(_ascii(p), DISPLAY_WIDTH, break_long_words=True)
    return out[:DISPLAY_LINES]


SOURCE = {"local": "local", "cloud": "claude"}       # the station's names for the readers


def recognizers(cfg: dict) -> list[str]:
    """The recognisers this server would try, in order ("local", "claude")."""
    return [SOURCE[r] for r in intake.reader_order(cfg)]


def _read_spool(sm, spool_id) -> dict:
    """One spool through the inventory provider. A read the provider drops because the inventory changed under it
    (`ValueError`) is an inventory that failed (`InventoryError`), never a weight problem (422 `weight_out_of_range`)."""
    try:
        return inventory_provider(sm).get_spool(spool_id)
    except ValueError as e:
        raise InventoryError(str(e)) from e


def _spool_view(s: dict) -> dict:
    f = s.get("filament") or {}
    return {"id": s["id"], "vendor": (f.get("vendor") or {}).get("name"), "name": f.get("name"),
            "material": f.get("material"), "colour_hex": f.get("color_hex"),
            "remaining_g": s.get("remaining_weight"),
            "spool_weight_g": s.get("spool_weight") or f.get("spool_weight"), "location": s.get("location"),
            "sealed": inventory.SEALED_COMMENT in (s.get("comment") or "")}


def tag_info(sm, uid: str) -> dict:
    """What the station shows after a tap: the linked spool, or a new tag."""
    uid = tags.normalize_uid(uid)
    s = inventory.by_tag(sm, uid)
    if s is None:
        return {"known": False, "uid": uid, "display": lines("New Tag Scanned"),
                "speak": spoken.speak("New Tag Scanned")}
    v = _spool_view(s)
    out = inventory.spool_view(s)
    # a checked-out spool (loaded into a printer, not yet returned) is coming back: the station weighs it and returns it,
    # or returns it unweighed; `slot` is the slot's label while the Hub still has the spool there
    v = {**v, "checked_out": out["checked_out"], "home": out["home"], "slot": (out["loaded"] or {}).get("slot")}
    speak = spoken.speak(v["name"] or "Spool", v["vendor"], spoken.material(v["material"]), mat=v["material"])
    if v["checked_out"]:
        return {"known": True, "uid": uid, "spool": v, "speak": speak,
                "display": lines(v["name"] or "Spool", TEXT_HOME.format(home=v["home"] or TEXT_HOME_NONE))}
    left = f"{v['remaining_g']:.0f} g left" if isinstance(v["remaining_g"], (int, float)) else ""
    return {"known": True, "uid": uid, "spool": v, "speak": speak,
            "display": lines(v["name"] or "Spool", f"{v['vendor'] or ''} {v['material'] or ''}".strip(),
                             f"{left} {v['location'] or ''}".strip())}


def _confidence(item: dict, questions: list) -> str:
    unsure = (item.get("sealed_reason") == "unsure" or item.get("vendor") == "Unknown" or bool(questions)
              or any(e in (item.get("estimates") or []) for e in ("vendor", "name", "material")))
    return "low" if unsure else "high"


def recognize(sm, cfg: dict, image: bytes | list[bytes], claude=None, cap=None, device=None) -> dict:
    """Read spool photo(s) with the first recogniser that answers. Raises FlowError (no recogniser, or the read
    failed) and lets intake.CapReached through (the API answers 429)."""
    images = [bytes(image)] if isinstance(image, (bytes, bytearray)) else [bytes(x) for x in image]
    order = intake.reader_order(cfg)
    if not order:
        raise FlowError(409, "no_recognizer", "no local reader (local_intake) and no Claude (ai_intake) on this server",
                        lines("No AI on server", "use phone"))

    def charge():
        if cap is None:
            return None
        ticket = cap.take(device)
        return lambda: intake.refund_quietly(cap, ticket, device)
    try:
        # no station weight and no reader tap: the photo alone decides sealed (the tap would force opened)
        ctx = intake.read_context(cfg, sm, None, app_tag=True)
        out = intake.read_labels(sm, images, "", None, claude, **ctx, readers=order, charge=charge)
    except intake.ReadError as e:
        if e.refund is not None and e.code in ("unreachable", "api_error"):
            e.refund()
        raise FlowError(502, "read_failed", str(e), lines("Read failed", "try again, or", "use the phone")) from e
    source = SOURCE.get(out.get("reader"), "claude")
    if not out or not out.get("items"):
        raise FlowError(422, "nothing_read", "no spool found in the photo", lines("No spool seen", "try again"))
    item = dict(out["items"][0])
    item.pop("gross", None)
    if out.get("read_id"):
        item["read_id"] = out["read_id"]    # sent back with the save: the history keeps this read's photo
    conf = _confidence(item, out.get("questions") or [])
    state = {True: "sealed", False: "opened"}.get(None if item.get("sealed_reason") == "unsure"
                                                  else item.get("sealed"), "?")
    mark = "?" if conf == "low" else ""
    return {"source": source, "item": item, "confidence": conf, "questions": out.get("questions") or [],
            "speak": spoken.speak(f"{item.get('name', '')}{mark}", f"{item.get('vendor', '')}{mark}",
                                  spoken.material(item.get("material")), mat=item.get("material")),
            "display": lines(f"{item.get('name', '')}{mark}", f"{item.get('vendor', '')}{mark} {item.get('material', '')}",
                             state)}


def _number(v, what: str) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise FlowError(400, "bad_request", f"{what} must be a number", lines("Bad request", what))
    return float(v)


def sealed_by_weight(item: dict, gross: float) -> bool:
    """Sealed when the scale reads at least a bare full spool (net + tare) less SEALED_TOLERANCE. Heavier counts as
    sealed too, on purpose: a spool still in its bag or box (desiccant, cardboard) weighs more than a bare full one;
    only a reading clearly under full means some filament was used."""
    full = (item.get("net") or 0) + (item.get("tare") or 0)
    return full > 0 and gross >= full - SEALED_TOLERANCE


def _returner(sm, rules, returner):
    """The function that sends a spool back: the caller's (the Hub's route, which tells a Klipper printer too), else the
    inventory's (the Hub's record only)."""
    return returner or (lambda sid, **kw: inventory.return_spool(sm, sid, rules=rules, **kw))


def _not_checked_out() -> FlowError:
    return FlowError(409, "not_checked_out", inventory.NOT_CHECKED_OUT, [_ascii(TEXT_NOT_CHECKED_OUT)[:TITLE_WIDTH]])


def returned_answer(name: str, out: dict, grams=None, dry: bool = False) -> dict:
    """What the station shows and says after a return: ["Returned", name, "to <location>", "<n> g left"] (a row only when it
    has something to say: the place the Hub's answer gives, the weight when it was weighed); `location` is None when the
    rules place the spool nowhere (then "Returned.")."""
    where = (out.get("view") or {}).get("location") or None
    rows = [name or ""]
    if where:
        rows.append(TEXT_RETURN_TO.format(location=where))
    if isinstance(grams, (int, float)) and not isinstance(grams, bool):
        rows.append(TEXT_RETURN_LEFT.format(grams=f"{grams:.0f}"))
    title = TEXT_WOULD_RETURN if dry else TEXT_RETURNED
    return {"location": where, "speak": SAID_RETURNED_TO.format(location=where) if where else SAID_RETURNED,
            "display": [_ascii(title)[:TITLE_WIDTH], *[_ascii(r)[:DISPLAY_WIDTH] for r in rows]],
            **({"event_id": out["event_id"]} if out.get("event_id") is not None else {}),
            **({"printer_notified": False} if out.get("printer_notified") is False else {})}


def return_spool(sm, rules: dict, body: dict, returner=None) -> dict:
    """`POST /api/station/return {uid, spool_id}`: a checked-out spool goes back without a weighing (the long press)."""
    if not isinstance(body, dict):
        raise FlowError(400, "bad_request", "body must be an object", lines("Bad request"))
    uid = body.get("uid")
    if not isinstance(uid, str) or not uid.strip():
        raise FlowError(400, "bad_request", "uid is required", lines("No tag", "scan a tag first"))
    sid = body.get("spool_id")
    if not isinstance(sid, int) or isinstance(sid, bool):
        raise FlowError(400, "bad_request", "spool_id must be a whole number", lines("Bad request"))
    uid = tags.normalize_uid(uid)
    linked = inventory.by_tag(sm, uid)
    if linked is None or linked["id"] != sid:
        raise FlowError(409, "tag_mismatch", f"tag {uid} is not linked to spool {sid}", lines("Tag mismatch", "scan again"))
    if not inventory.checked_out(linked):
        raise _not_checked_out()
    try:
        out = _returner(sm, rules, returner)(sid)
    except inventory.NotCheckedOut:
        raise _not_checked_out() from None
    return {"spool_id": sid, **returned_answer(_spool_view(linked)["name"], out)}


def _tag_reserved(e: inventory.TagReserved) -> FlowError:
    """Another save still has to link this tag."""
    return FlowError(409, e.reason, str(e), lines("Tag in use", "by another save", "try again soon"))


def save_lines(e: SaveError) -> list[str]:
    """What the station shows when a save with an id was not answered with its spool."""
    if isinstance(e, save_replay.SaveNoSpace):
        return lines("Hub disk is full", "nothing saved", "try again later")
    if isinstance(e, save_replay.SavePending) and e.spool_ids:
        return lines(f"Saved #{e.spool_ids[0]}", "the Hub is finishing", "do not add it again")
    if isinstance(e, save_replay.SavePending | save_replay.SaveUnavailable):
        return lines("No answer yet", "hold yellow to retry")
    return lines("Check the list", "this save was not repeated")


def save(sm, rules: dict, body: dict, returner=None, *, keyed: tuple[str, str] | None = None) -> dict:
    """The long press: update the tag's spool's weight, or add a new spool and link the tag. `return: true` (a checked-out
    spool) weighs it and then sends it back (409 not_checked_out, before anything is written, if it is not). `keyed`: the
    (scope, id) of a new spool's save: the same one again is answered with its spool, never taken for a weighing."""
    if not isinstance(body, dict):
        raise FlowError(400, "bad_request", "body must be an object", lines("Bad request"))
    uid = body.get("uid")
    if not isinstance(uid, str) or not uid.strip():
        raise FlowError(400, "bad_request", "uid is required", lines("No tag", "scan a tag first"))
    uid = tags.normalize_uid(uid)
    if keyed and (body.get("spool_id") is not None or body.get("return") is not None):
        raise FlowError(400, "bad_request", "a save id is for a new spool only", lines("Bad request"))
    gross = _number(body.get("gross_g"), "gross_g")
    dry = body.get("dry_run") is True
    back = body.get("return")
    if back is not None and not isinstance(back, bool):
        raise FlowError(400, "bad_request", "return must be true or false", lines("Bad request", "return"))
    if gross <= 0:
        raise FlowError(422, "no_weight", "no weight on the scale", lines("No weight", "put the spool on the scale"))
    linked = None if keyed else inventory.by_tag(sm, uid)
    if body.get("spool_id") is not None or linked is not None:
        sid = body.get("spool_id") if body.get("spool_id") is not None else linked["id"]
        if linked is not None and linked["id"] != sid:
            raise FlowError(409, "tag_mismatch", f"tag {uid} is not linked to spool {sid}",
                            lines("Tag mismatch", "scan again"))
        if back and (linked is None or not inventory.checked_out(linked)):
            raise _not_checked_out()
        sealed_now = False
        if linked is None:
            # the retry after `tag_not_linked`: that save made spool `sid` but its link failed. Link the free tag to
            # it now (as the first save would have: a sealed one stays sealed), so a second long press never adds a
            # second spool. A spool with another tag is refused.
            if not isinstance(sid, int) or isinstance(sid, bool):
                raise FlowError(400, "bad_request", "spool_id must be a whole number", lines("Bad request"))
            try:
                target = _read_spool(sm, sid)
                sealed_now = inventory.SEALED_COMMENT in (target.get("comment") or "")
                inventory.link_tag(sm, sid, uid, force=False, dry=dry, keep_sealed=sealed_now)  # opened: first_used
            except inventory.TagReserved as e:
                raise _tag_reserved(e) from e
            except inventory.TagConflict as e:
                raise FlowError(409, "tag_mismatch", str(e), lines("Tag mismatch", "scan again")) from e
            except RuntimeError as e:
                raise FlowError(502, "tag_not_linked", str(e), lines(f"Saved #{sid}", "tag not linked:",
                                                                     "link it on the phone"), spool_id=sid) from e
        try:
            # a sealed spool keeps its net weight (its bag weighs too), as when it was first saved. With `return` the weight is
            # only checked here (dry); the return writes it under its own lock, after its checked-out check and before its
            # event, so the return's Undo stays possible and a spool that stopped being checked out between the check above
            # and the lock is refused with nothing written
            s = _read_spool(sm, sid) if sealed_now else inventory.update_spool(sm, sid, gross=gross, dry=dry or bool(back))
        except ValueError as e:
            raise FlowError(422, "weight_out_of_range", str(e), lines("Weight too low", "check the scale")) from e
        v = _spool_view(s)
        if back:    # weighed, now sent back: the answer is the return's, with the weight (and the place it went to)
            try:
                out = _returner(sm, rules, returner)(sid, grams=v["remaining_g"], dry=dry,
                                                     **({} if dry or sealed_now else {"gross": gross}))
            except inventory.NotCheckedOut:
                raise _not_checked_out() from None
            return {"spool_id": sid, "created": False, "dry": dry, "returned": True, "remaining_g": v["remaining_g"],
                    **returned_answer(v["name"], out, v["remaining_g"], dry)}
        return {"spool_id": sid, "created": False, "dry": dry, "remaining_g": v["remaining_g"],
                "location": v["location"], "speak": spoken.speak("Saved" if not dry else "Would save", v["name"], mat=v["material"]),
                "display": lines("Saved" if not dry else "Would save", v["name"] or "",
                                 f"{v['remaining_g']:.0f} g left {v['location'] or ''}".strip())}
    item = body.get("item") if body.get("item") is not None else body.get("filament")  # the panel sends "filament"
    if not isinstance(item, dict):
        raise FlowError(409, "no_filament", "a new tag needs a recognised spool (item)",
                        lines("New tag", "show the spool to the camera first"))
    it = {k: v for k, v in item.items() if k in intake.ITEM_PROPS or k in ("price_per_kg", "price_line", "order")}
    it["count"] = 1
    unsure = it.get("sealed_reason") == "unsure" or not isinstance(it.get("sealed"), bool)
    sealed = sealed_by_weight(it, gross) if unsure else it["sealed"]
    it["sealed"] = sealed
    if unsure:
        it["sealed_reason"] = f"{'full' if sealed else 'partial'} weight {gross:.0f} g (photo unsure)"
    if not sealed:
        it["gross"] = gross
    try:
        # one inventory lock around the tag check, the add and the link (a sealed spool's link keeps it sealed)
        if dry:
            r = inventory.add_and_link(sm, [it], rules, True, uid, keep_sealed=sealed)
        else:
            r = save_request.save(sm, [it], rules, uid, save=keyed, keep_sealed=sealed, history={
                "source": "station", "device": "intake station", "read_id": item.get("read_id"), "tag": uid, "weight": gross})
    except inventory.TagReserved as e:
        raise _tag_reserved(e) from e
    except inventory.TagConflict as e:
        raise FlowError(409, "tag_in_use", str(e), lines("Tag in use", "linked to another spool")) from e
    except inventory.AddFailed as e:  # Spoolman failed part-way: say which spool exists, so nobody saves it twice
        if datastore_mode.refusal_from(e) is not None:
            raise
        if e.partial.spool_ids:
            sid = e.partial.spool_ids[0]
            raise FlowError(502, "tag_not_linked", e.shown, lines(f"Saved #{sid}", "tag not linked:",
                                                                 "link it on the phone"), spool_id=sid) from e
        raise FlowError(502, "spoolman_error", e.shown, lines("Save failed", "Spoolman error, try again")) from e
    except ValueError as e:
        raise FlowError(422, "invalid", str(e), lines("Can't save:", str(e))) from e
    if dry:
        return {"spool_id": None, "created": True, "dry": True, "sealed": sealed, "lines": r.lines,
                "speak": spoken.speak("Would save", f"{it['vendor']} {it['name']}", mat=it.get("material")),
                "display": lines("Would save", f"{it['vendor']} {it['name']}", "sealed" if sealed else "opened")}
    if getattr(r, "tag_refused", None):
        raise FlowError(502, "tag_not_linked", r.tag_refused, lines(f"Saved #{r.spool_ids[0]}", "tag not linked:",
                                                                    "link it on the phone"), spool_id=r.spool_ids[0])
    v = _spool_view(_read_spool(sm, r.spool_ids[0]))
    return {"spool_id": v["id"], "created": True, "dry": False, "sealed": sealed, "remaining_g": v["remaining_g"],
            "location": v["location"], "speak": spoken.speak("Saved", v["name"], mat=v["material"]),
            "display": lines("Saved", v["name"] or "",
                             f"{'sealed' if sealed else format(v['remaining_g'], '.0f') + ' g left'} {v['location'] or ''}".strip())}
