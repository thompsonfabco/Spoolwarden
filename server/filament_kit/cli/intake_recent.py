"""Recently-added intake record CLI commands (``recent`` / ``intake``)."""
from __future__ import annotations

from filament_kit.inventory_backends import configured_client

import re
import sys

from .. import config, output
from ..spoolman import Spoolman
from . import context

_REC_FIELDS = (
    ("vendor", "Brand", "Identity"),
    ("name", "Name", "Identity"),
    ("material", "Material", "Identity"),
    ("color_hex", "Colour", "Identity"),
    ("net", "Net weight", "Weights"),
    ("tare", "Empty spool weight", "Weights"),
    ("density", "Density", "Weights"),
    ("nozzle", "Nozzle", "Temperatures"),
    ("bed", "Bed", "Temperatures"),
    ("nozzle_range", "Nozzle range", "Temperatures"),
    ("bed_range", "Bed range", "Temperatures"),
    ("price_per_kg", "Price per kg", "Other"),
    ("line", "Line", "Other"),
)
_REC_LABEL = {f: label for f, label, _ in _REC_FIELDS}
_REC_GROUPS = ("Identity", "Weights", "Temperatures", "Other")
_REC_KEYS = {
    "brand": "vendor",
    "vendor": "vendor",
    "name": "name",
    "material": "material",
    "colour": "color_hex",
    "color": "color_hex",
    "color-hex": "color_hex",
    "net-weight": "net",
    "net": "net",
    "empty-spool-weight": "tare",
    "spool-weight": "tare",
    "tare": "tare",
    "density": "density",
    "nozzle": "nozzle",
    "bed": "bed",
    "nozzle-range": "nozzle_range",
    "bed-range": "bed_range",
    "price-per-kg": "price_per_kg",
    "line": "line",
}
_REC_KEY_LIST = (
    "brand, name, material, colour, net-weight, empty-spool-weight, density, nozzle, bed, nozzle-range, "
    "bed-range, price-per-kg, line"
)
_REC_STATE = {"detected": "as detected", "revised_ai": "revised by AI", "edited": "edited by hand"}
_REC_FROM = {"phone": "phone photo", "web": "web app", "station": "Weigh Station", "cli": "command line"}
_REC_FROM_SENTENCE = {
    "phone photo": "from a phone photo",
    "web app": "from the web app",
    "Weigh Station": "from the Weigh Station",
    "by hand": "added by hand",
    "command line": "from the command line",
}
_REC_LEVELS = {
    "low": ("low: check this", "error", "bad"),
    "medium": ("medium", "look", "warn"),
    "not_on_label": ("not on label", "off", "muted"),
}
_REC_EDIT_NOTHING = "nothing to change"


def _num_text(v) -> str:
    return str(int(v)) if isinstance(v, float) and v.is_integer() else str(v)


def _rec_value(field: str, v) -> str:
    if v is None or v == "":
        return "(empty)"
    if field == "color_hex":
        return "#" + str(v).lstrip("#").upper()
    if field in ("net", "tare"):
        return f"{_num_text(v)} g"
    if field == "density":
        return f"{_num_text(v)} g/cm" + ("³" if output.unicode_glyphs() else "3")
    if field in ("nozzle", "bed"):
        return f"{_num_text(v)}{output.sym('degree')}"
    if field in ("nozzle_range", "bed_range"):
        return str(v) if re.search(r"[Cc]\s*$", str(v)) else f"{v}{output.sym('degree')}"
    return _num_text(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else str(v)


def _rec_when(at) -> str:
    return (at or "")[:16].replace("T", " ")


def _rec_from(r: dict) -> str:
    if r.get("source") in ("station", "cli"):
        return _REC_FROM[r["source"]]
    return _REC_FROM.get(r.get("source"), "phone photo") if r.get("photos") else "by hand"


def _rec_filament_text(r: dict) -> str:
    seen: dict[str, int] = {}
    for sp in r.get("spools") or []:
        name = f"{sp.get('vendor')} {sp.get('name')}"
        seen[name] = seen.get(name, 0) + 1
    return ", ".join(n + (f" x{c}" if c > 1 else "") for n, c in seen.items()) or "(no spools)"


def _paint_in(lines: list[str], text: str, token: str) -> list[str]:
    painted = output.paint(text, token, sys.stdout)
    if painted == text:
        return lines
    return [ln.replace(text, painted) for ln in lines]


def _history_error(e, rid: str | None = None) -> int:
    from .. import intake_history

    if rid is not None and e.code == "not_found" and str(e) == "no such intake record":
        output.error(
            f'"{rid}" is not a record in Recently added; only the newest {intake_history.keep()} are kept.',
            "use an ID from spoolwarden recent.",
        )
        return output.USAGE
    output.error(str(e))
    return output.USAGE if e.status in (400, 404) else output.FAILED


def cmd_recent(show_from: bool = False) -> int:
    from .. import intake, intake_history

    ai = intake.reading_on(config.load())
    d = intake_history.list_records(ai)
    output.emit(d)
    n = d["count"]
    if not d["keep"]:
        output.out("Recently added keeps no records. Set how many to keep with spoolwarden config (Records kept).")
    else:
        output.out(
            f"Recently added: {n} record{'s' if n != 1 else ''}, keeping {d['keep']}, "
            f"{d['photo_bytes'] / 1048576:.1f} MB of photos."
        )
    if not ai:
        output.note("the Label Reader is off on this Hub, so corrections are by hand only.")
    if not n:
        if d["keep"]:
            output.out("No spool has been added since the history started.")
        return 0
    wide = output.width() >= 100 or not output._is_tty(sys.stdout) or output.plain()
    with_from = show_from and wide
    head = ["ID", "Added", "State", "Spools"] + (["From"] if with_from else []) + ["Filament"]
    rows = [
        [
            r["id"],
            _rec_when(r.get("at")),
            _REC_STATE.get(r.get("state"), r.get("state")),
            ", ".join(str(sp["spool_id"]) for sp in r["spools"]),
        ]
        + ([_rec_from(r)] if with_from else [])
        + [_rec_filament_text(r)]
        for r in d["records"]
    ]
    output.out()
    output.out_lines(_paint_in(output.table(head, rows, long=len(head) - 1), "revised by AI", "info"))
    low = [r["id"] for r in d["records"] if (r.get("confidence") or {}).get("low")]
    if low:
        glyph = output.paint(output.glyph("look"), "warn", sys.stdout)
        output.out()
        output.out(
            (glyph + " " if glyph else "")
            + (
                f"{low[0]} has fields read with low confidence: spoolwarden recent show {low[0]}"
                if len(low) == 1
                else f"{len(low)} records have fields read with low confidence, the newest: spoolwarden recent show {low[0]}"
            )
        )
    return 0


def _rec_reading(r: dict, item: int) -> dict | None:
    read = r.get("read") if isinstance(r.get("read"), dict) else {}
    items = read.get("items") or []
    it = items[item] if 0 <= item < len(items) and isinstance(items[item], dict) else None
    if not it or not it.get("confidence_levels"):
        return None
    rated = read.get("confidence_rated") is not False
    return {
        "levels": {k: (None if v == "high" and not rated else v) for k, v in it["confidence_levels"].items()},
        "rated": rated,
        "filled": it.get("confidence_filled") or [],
    }


def _rec_changed(r: dict) -> set:
    return {c["field"] for rv in r.get("revisions") or [] if not rv.get("undone") for c in rv.get("changes") or []}


def _rec_change_text(c: dict) -> str:
    f = c["field"]
    return f"{_REC_LABEL.get(f, f)} {_rec_value(f, c['old'])} {output.sym('arrow')} {_rec_value(f, c['new'])}"


def _rec_changes(rv: dict) -> list[dict]:
    seen: set = set()
    return [c for c in rv.get("changes") or [] if not (c["field"] in seen or seen.add(c["field"]))]


def _rec_item_lines(r: dict, s: dict) -> list[str]:
    reading, changed = _rec_reading(r, s["item"]), _rec_changed(r)
    shown = {f: _rec_value(f, s["values"].get(f)) for f, _, _ in _REC_FIELDS}
    room = min(max(len(v) for v in shown.values()), 30)
    lines: list[str] = []
    for group in _REC_GROUPS:
        lines.append(group)
        for field, label, g in _REC_FIELDS:
            if g != group:
                continue
            value, mark, painted = shown[field], "", ""
            lv = reading["levels"].get(field) if reading and field not in changed else None
            if lv in _REC_LEVELS:
                word, glyph, _ = _REC_LEVELS[lv]
                painted = (output.glyph(glyph) + " " if not output.plain() else "") + word
                mark = painted + (": filled in by the Hub" if lv == "medium" and field in reading["filled"] else "")
            text = value.ljust(room + 3) + mark if mark and len(value) <= room else value + ("  " + mark if mark else "")
            body = output.wrap(text.rstrip(), indent=22)
            body[0] = f"  {label:<20}" + body[0][22:]
            lines += _paint_in(body, painted, _REC_LEVELS[lv][2]) if mark else body
    if reading:
        lines.append(
            "Read confidence is high unless marked."
            if reading["rated"]
            else "This reader does not say how sure it is. Check the values against the label."
        )
    return lines


def _print_revisions(r: dict, sep: str) -> None:
    revs = r.get("revisions") or []
    if not revs:
        output.out("Revisions: none.")
        return
    output.out("Revisions:")
    for rv in revs:
        by = "by the Label Reader" if rv.get("by") == "ai" else "by hand"
        line = f"  {rv['n']}  {_rec_when(rv.get('at'))}  {by}  " + "; ".join(_rec_change_text(c) for c in _rec_changes(rv))
        fl = rv.get("filaments") or {}
        gone = (fl.get("orphaned_by_undo") if rv.get("undone") else fl.get("orphaned")) or []
        if rv.get("note"):
            line += f"{sep}note: {rv['note']}"
        if gone:
            line += f"{sep}filament {', '.join(str(g) for g in gone)} has no spools left (not deleted)"
        lines = output.wrap(line.lstrip() + (" (undone)" if rv.get("undone") else ""), indent=5, first=2)
        output.out_lines(_paint_in(lines[::-1], "(undone)", "muted")[::-1] if rv.get("undone") else lines)


def cmd_recent_show(rid: str, photos: bool = False) -> int:
    from .. import intake_history, setup_code

    try:
        r = intake_history.get(rid)
    except intake_history.HistoryError as e:
        return _history_error(e, rid)
    output.emit(r)
    sep = output.sym("sep")
    state = _REC_STATE.get(r.get("state"), str(r.get("state")))
    head = output.wrap(f"Record {r['id']}{sep}{_rec_when(r.get('at'))}{sep}{_REC_FROM_SENTENCE[_rec_from(r)]}{sep}{state}")
    output.out_lines(_paint_in(head, state, "info") if r.get("state") == "revised_ai" else head)
    ids = [str(sp["spool_id"]) for sp in r["spools"]]
    items = r["saved"]
    eng = (r.get("engine") or {}).get("reader")
    facts = [(f"Spool {ids[0]}" if len(ids) == 1 else f"Spools {', '.join(ids)}") if ids else "No spools"]
    if len(items) == 1 and items[0].get("filament_id") is not None:
        facts.append(f"filament {items[0]['filament_id']}")
    if r.get("photos"):
        facts.append(f"{r['photos']} photo{'s' if r['photos'] != 1 else ''}")
    if eng in ("cloud", "local"):
        facts.append("read by " + ("Cloud (Claude)" if eng == "cloud" else "On this Hub"))
    output.out(sep.join(facts))
    if not items:
        output.out()
        output.out("This record has no spools to edit now.")
    for s in items:
        output.out()
        if len(items) > 1:
            some = ", ".join(str(x) for x in s["spool_ids"])
            output.out(f"Item {s['item'] + 1}: spool{'s' if len(s['spool_ids']) > 1 else ''} {some} (filament {s['filament_id']}); changes apply to all of them")
        output.out_lines(_rec_item_lines(r, s))
    output.out()
    _print_revisions(r, sep)
    paths = intake_history.photo_paths(rid)
    if paths:
        output.out("Photos open on the Hub page: " + setup_code.page_url(config.load()) + f"#recent/{rid}")
        if photos:
            output.out("Photo files on the Hub:")
            output.out_lines(["  " + p for p in paths])
    else:
        output.out("No photo: this spool was added by hand." if _rec_from(r) == "by hand" else "No photo was taken for this addition.")
    return 0


def _rec_filament_sentences(rv: dict, *, undone: bool = False) -> list[str]:
    fl = rv.get("filaments") or {}
    out = []
    if not undone and fl.get("to") is not None and fl.get("to") != fl.get("from"):
        out.append(f"The spools now use filament {fl['to']}" + (" (new)." if fl.get("created") else "."))
    gone = (fl.get("orphaned_by_undo") if undone else fl.get("orphaned")) or []
    if gone:
        out.append(f"Filament {', '.join(str(g) for g in gone)} has no spools left; it was not deleted.")
    return out


def _say_revision(r: dict, *, detail: bool = True) -> int:
    output.emit({"ok": True, **r})
    rv = r["revisions"][-1]
    changes = _rec_changes(rv)
    what = (
        "; ".join(_rec_change_text(c) for c in changes)
        if detail
        else ", ".join(_REC_LABEL.get(c["field"], c["field"]) for c in changes)
    )
    output.result(f"Saved as revision {rv['n']}: {what}.")
    for sentence in _rec_filament_sentences(rv):
        output.result(sentence)
    return 0


def _rec_item_arg(item: int | None) -> int | None | bool:
    if item is None:
        return None
    if item < 1:
        output.error("item numbers start at 1.", "use --item 1 for the first item, as spoolwarden recent show numbers them.")
        return False
    return item - 1


def _history_audit(rid: str, what: str) -> None:
    context._hub_audit(f"recently added record {rid} {what}")


def _history_charge():
    from .. import intake

    cap = intake.ReadCap(config.paths().state / "reads.json", config.load()["reads_per_day"])

    def charge():
        ticket = cap.take("command line")
        return lambda: intake.refund_quietly(cap, ticket, "command line")

    return charge


def cmd_recent_revise(rid: str, note: str, item: int | None = None, yes: bool = False) -> int:
    from .. import intake, intake_history

    index = _rec_item_arg(item)
    if index is False:
        return output.USAGE
    try:
        intake_history.get(rid)
        if not intake.reading_on(config.load()):
            output.error("the Label Reader is off on this Hub, so only edits by hand work.", cmd=f'sudo spoolwarden recent edit {rid} name="{output.sym("ellipsis")}"')
            return output.FAILED
        if not yes and not output.terminal():
            return output.no_terminal("applying the revision", context._sudo_command("sudo spoolwarden <command>") + " --yes")
        sm = configured_client(config.load(), default=Spoolman)
        with output.wait("Asking the Label Reader… (up to a minute)"):
            p = intake_history.revise(sm, rid, note, index, charge=_history_charge())
        _history_audit(rid, "revision asked of the AI")
        if p.get("no_photo"):
            output.note("no photo was kept for this record; the Label Reader worked from the saved values and your note.")
        if not p["changes"]:
            output.result("The Label Reader changed nothing.")
            return 0
        output.out("The Label Reader suggests:")
        limit, arrow = output.width() - 1, output.sym("arrow")
        for k in p["changes"]:
            label, old, new = _REC_LABEL.get(k, k), _rec_value(k, p["before"].get(k)), _rec_value(k, p["after"].get(k))
            one = f"  {label}: {old} {arrow} {new}"
            output.out_lines([one] if len(one) <= limit else [f"  {label}: {old}", f"     {arrow} {new}"])
        stop = context._confirm("Accept these changes?", "applying the revision", yes=yes)
        if stop is not None:
            return stop
        r = intake_history.apply(sm, rid, proposal=p["proposal"], device="command line")
        _history_audit(rid, "revised")
        return _say_revision(r, detail=False)
    except intake_history.HistoryError as e:
        return _history_error(e, rid)
    except intake.CapReached as e:
        output.error(str(e), "wait until a read is 24 hours old, or raise Reads per day in spoolwarden config.")
        return output.FAILED
    except intake.ReadError as e:
        output.error(str(e))
        return output.FAILED


def _rec_number(field: str, text: str, what: str, unit: str, whole: bool = False):
    t = text.strip()
    if not t:
        return None
    m = re.fullmatch(r"([0-9]+(?:[.,][0-9]+)?)\s*(?:" + unit + r")?", t, re.I)
    if not m:
        raise ValueError(f"{_REC_LABEL[field]} must be {what}.")
    n = float(m.group(1).replace(",", "."))
    if whole and not n.is_integer():
        raise ValueError(f"{_REC_LABEL[field]} must be {what}.")
    return int(n) if n.is_integer() else n


def _rec_edit_value(field: str, text: str):
    if field in ("net", "tare"):
        return _rec_number(field, text, "a number of grams, like 1000 or 1000 g", "g")
    if field == "density":
        return _rec_number(field, text, "a number in g/cm³, like 1.24", r"g/cm[³3]")
    if field in ("nozzle", "bed"):
        return _rec_number(field, text, "whole degrees, like 210", r"°\s*c|c", whole=True)
    if field == "price_per_kg":
        return _rec_number(field, text, "a number, like 24.5", "")
    return text.strip() or None


def cmd_recent_edit(rid: str, pairs: list[str], item: int | None = None, spools: str | None = None) -> int:
    from .. import intake_history

    values: dict = {}
    for kv in pairs:
        key, sep, text = kv.partition("=")
        if not sep:
            output.error(f'"{kv}" is not field=value.', "write each change as field=value, for example nozzle=230.")
            return output.USAGE
        field = _REC_KEYS.get(key.strip().lower().replace("_", "-"))
        if field is None:
            output.error(f'"{key.strip()}" is not a field of a record.', "use one of: " + _REC_KEY_LIST + ".")
            return output.USAGE
        try:
            values[field] = _rec_edit_value(field, text)
        except ValueError as e:
            output.error(str(e))
            return output.USAGE
    ids = None
    if spools:
        try:
            ids = [int(x) for x in spools.split(",") if x.strip()]
        except ValueError:
            ids = []
        if not ids:
            output.error("--spools takes spool ids.", "give them like --spools 41,42.")
            return output.USAGE
    index = _rec_item_arg(item)
    if index is False:
        return output.USAGE
    try:
        sm = configured_client(config.load(), default=Spoolman)
        r = intake_history.apply(sm, rid, item=index, values=values, spool_ids=ids, device="command line")
        _history_audit(rid, "revised")
        return _say_revision(r)
    except intake_history.HistoryError as e:
        if str(e).startswith(_REC_EDIT_NOTHING):
            output.result("Nothing changed.")
            return 0
        return _history_error(e, rid)


def cmd_recent_undo(rid: str) -> int:
    from .. import intake_history

    try:
        newest = next((rv for rv in reversed(intake_history.get(rid)["revisions"]) if not rv.get("undone")), None)
        r = intake_history.undo(configured_client(config.load(), default=Spoolman), rid, newest["n"] if newest else None)
    except intake_history.HistoryError as e:
        return _history_error(e, rid)
    _history_audit(rid, "revision undone")
    output.emit({"ok": True, **r})
    output.result(f"Undone: revision {newest['n']}. Record {rid} is {_REC_STATE.get(r['state'], r['state'])} again.")
    for sentence in _rec_filament_sentences(r["revisions"][newest["n"] - 1], undone=True):
        output.result(sentence)
    return 0
