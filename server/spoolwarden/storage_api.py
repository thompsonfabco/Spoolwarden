"""The storage list over HTTP: the data of `GET api/storage` and its web twin, and the whole-list
save of the Hub page (`POST settings/storage`), with its preview of an unsaved list and the rename job.

    view(st, taken)        {locations, order_by_material, everything_else, notices}: ONE function, so the app token's
                           route, the web app's twin and `spoolwarden locations --json` give the same data
    preview(sm, body)      the same for an unsaved list, plus `errors` (a list not ready to save is still drawn)
    save(sm, body)         validates the whole list and the change against the spools, renames the spools of a renamed
                           location, writes storage.xml; refusals raise StorageRefused (`errors` per row and field)
    job_state()            the rename job of a save that touches more than RENAME_JOB spools

An `error` of the refusal is {row, id, name, field, error, fix}: `row` is the position (0-based) in the submitted list,
None for the list as a whole; `fix` is the second line of the Error/Fix pair.
"""
from __future__ import annotations

import logging
import re
import secrets
import threading
from collections import Counter

from . import datastore_mode, event_sink, inventory, placement, storage
from .inventory_port import inventory_provider, peek_bound_spools
from .spoolman import SpoolmanError
from .inventory_client import InventoryError
from .storage import BULK, CONTAINERS, MATERIALS, Location, Problem, Storage

log = logging.getLogger("spoolwarden.storage")

JOB_STEPS_ABOVE = inventory.RENAME_BATCH       # up to this many renamed spools: done inside the save's own answer
JOB_ID = re.compile(r"[0-9a-f]{32}")           # the form of a job's id: 128 random bits in hex


class StorageRefused(ValueError):
    """The list was not saved. `status` is 400 (the list or change is wrong), 409 (a rename is running) or 502.
    `told` is the message for a person when it holds the inventory service's own sentence, which `str()` must not: the
    rename job logs its failure."""

    def __init__(self, message: str, errors: list[dict], status: int = 400, *, inventory_reason: str | None = None,
                 told: str | None = None):
        super().__init__(message)
        self.errors, self.status = errors, status
        self.inventory_reason = inventory_reason
        self.told = told              # the message with the service's sentence, None when there is none

    @property
    def shown(self) -> str:
        """The text for a person."""
        return self.told or str(self)


# ---------------------------------------------------------------- the messages the server sends

# Every error, fix and notice text of the storage list API, under its key in strings/en.json. The catalogue holds
# exactly the same text, first letter included (test_the_storage_messages_are_the_catalogue_texts keeps them equal), so
# a client that wants the text in another language finds it by the key. {name} holes are filled by `say`.
MESSAGES = {
    "guide_inventory": "Check that the configured inventory address matches the inventory service. Review its service log for startup or connection errors.",
    "restart_reload": "Reload the page",
    "storage_error_list_shape": "Send the whole list as locations.",
    "storage_fix_list_shape": "Send {locations: [...]}, every location in fill order.",
    "storage_error_job_id": "The save has a job ID in the wrong form. Nothing was saved. Reload the page, then try again.",
    "storage_error_row_object": "Each location must be an object.",
    "storage_fix_row_object": "Send name, type, fill and the other fields.",
    "storage_error_id_type": "The id must be text or null.",
    "storage_error_id_unknown": "That location is not in the saved list.",
    "storage_fix_id_new": "Leave the id empty for a new location.",
    "storage_error_whole": "Enter a whole number, 1 or more.",
    "storage_fix_whole": "Use digits only, or leave it empty.",
    "storage_error_materials_list": "Materials must be a list of names.",
    "storage_fix_materials_list": "Send the names as a list, e.g. [\"PLA\"].",
    "storage_error_flag": "{field} must be true or false.",
    "storage_fix_flag": "Send true or false.",
    "storage_error_type_fixed": "Move the spools out to change the type.",
    "storage_fix_type_fixed": "Move the spools in {name} to another location first.",
    "storage_error_container_in_use": "{name} holds spools. Move it first, or keep at least {least}.",
    "storage_error_containers_in_use": "{names} hold spools. Move them first, or keep at least {least}.",
    "storage_fix_containers_in_use": "Move the spools out of the containers above {count}, or enter {least} or more.",
    "storage_warn_container_name": "Same name as a container in {set}.",
    "storage_error_remove_default_overflow": "Make another location the default overflow first.",
    "storage_fix_remove_default_overflow": "Mark another overflow location as the default, then remove {name}.",
    "storage_error_remove_sealed": "Choose another location for sealed spools first.",
    "storage_fix_remove_sealed": "Mark another Bulk storage location for sealed spools, then remove {name}.",
    "storage_error_inventory_identity": "The Hub could not verify the inventory or the affected spools.",
    "storage_error_inventory_mismatch": "The inventory or a spool no longer matches the recorded rename.",
    "storage_fix_review_inventory": "Ask an administrator to compare the original inventory and spool records with the current locations before saving. If the rename cannot be finished, use Discard rename in Checks: the spools stay where they are.",
    "storage_error_rename_unfinished": "A rename of storage locations is not finished.",
    "storage_fix_rename_unfinished": "Save the storage locations again; the Hub finishes the rename first. If that fails, use Discard rename in Checks: the spools stay where they are.",
    "storage_error_resume_failed": "The unfinished rename of storage locations could not be finished ({reason}).",
    "storage_fix_resume_failed": "Check that the inventory is running, then save again. Nothing else was saved.",
    "storage_fix_refused": "Save again when that is settled. Nothing else was saved.",
    "storage_error_busy": "Another change to the storage locations is still running. Try again when it is done.",
    "storage_nothing_saved": "Nothing was saved.",
    "storage_nothing_more_saved": "Nothing more was saved.",
    "storage_error_spoolman_unreachable": "The inventory is not reachable",
}


def say(key: str, **fill) -> str:
    text = MESSAGES[key]
    return text.format(**fill) if fill else text


# ---------------------------------------------------------------- the data every interface shows

def _container_clashes(st: Storage) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for x in st.locations:
        if x.type == CONTAINERS or not isinstance(x.name, str):
            continue
        for st_ in st.locations:
            if st_ is not x and st_.type == CONTAINERS and storage.is_container_name(st_, x.name):
                out.append((x.name, st_.name))
                break
    return out


def notices(st: Storage) -> list[dict]:
    """What the list says about itself, {code, text}: shown under it by the Hub page (warn notice) and by the command
    line (`Note:` line). `converted`: the migration kept two roles apart; `default_overflow_no_limit`: the default overflow cannot hold a limit while it takes everything."""
    out = []
    if st.converted:
        out.append({"code": "converted", "text": storage.NOTICE})
    try:
        if storage.default_overflow_starves_others(st):
            out.append({"code": "default_overflow_no_limit", "text": storage.DEFAULT_OVERFLOW_NOTE})
    except StopIteration:                  # a list not saved yet may have no default overflow: the errors say so
        pass
    for loc_name, set_name in _container_clashes(st):
        out.append({
            "code": "container_name_clash",
            "location": loc_name,
            "set": set_name,
            "text": f"{loc_name}: {say('storage_warn_container_name', set=set_name)}",
        })
    return out


def view(st: Storage, taken) -> dict:
    """The answer of `GET api/storage`: the locations in fill order (`Storage.describe`), `order_by_material` (one entry
    for each material a location names, in the order the list first names them: the places it is tried at, as
    `placement.order`), `everything_else` (the same for a material no location names), `notices` and
    `counts_unavailable` (false; true with `taken` None: Spoolman did not answer, so every count is null, not 0)."""
    seen: dict[str, str] = {}
    for x in st.locations:
        if x.fill == MATERIALS:
            for m in x.materials:
                if m.strip():
                    seen.setdefault(m.strip().casefold(), m.strip())
    return {"locations": st.describe(taken),
            "order_by_material": [{"material": m, "locations": placement.order(st, m)} for m in seen.values()],
            "everything_else": placement.order(st), "notices": notices(st), "counts_unavailable": taken is None}


def _base() -> Storage:
    """The list a page or a save works on: the saved list, with the unfinished rename (if any) applied, so a person
    never has to retype it and a save does not rename the places back."""
    st = storage.peek()
    return storage.apply_plan(st, st.rename_plan) if st.rename_plan is not None else st


def _bound(plan):
    return plan is not None and ("authority" in plan or "registered" in plan)


def _read_positions(sm, plan):
    rows = peek_bound_spools(sm, plan) if _bound(plan) else inventory_provider(sm).list_spools()
    return {sp["id"]: sp.get("location") for sp in rows}


def _project_positions(positions, plan):
    """Only a spool still at its recorded source moves. Never follow a destination through a chain."""
    for sid, source, dest in plan["spools"]:
        if positions.get(sid) == source:
            positions[sid] = dest


def taken_or_unknown(sm, *, plan=None, positions=None, physical=False, why: list | None = None):
    """The spools per location, or None when Spoolman does not answer: the list is the Hub's own data and is still
    shown, the counts are unknown (a Spoolman that is down is not an empty one)."""
    try:
        if plan is not None and positions is not None:
            positions.update({s["id"]: s.get("location") for s in inventory_provider(sm).list_spools()})
            # A recorded arrival at B from A cannot constrain the outgoing B row in a swap.
            # The locked plan check applies its count to A using the exact recorded destination.
            moved = {(sid, new) for sid, _, new in plan["spools"]}
            return Counter(text for sid, text in positions.items() if text and (sid, text) not in moved)
        if plan is not None:
            # The displayed list already has the pending names. Count arrivals as well as outstanding moves.
            here = _read_positions(sm, plan)
            if not physical:
                _project_positions(here, plan)
            return Counter(text for text in here.values() if text)
        return inventory._used_locations(sm)
    except InventoryError as exc:
        refused = datastore_mode.refusal_from(exc)
        if refused is not None:
            raise refused from None
        if why is not None:
            why.append(exc)     # for a caller that says why the spools could not be counted
        return None


def _inventory_reason(exc: storage.InventoryChanged) -> str:
    return "mismatch" if isinstance(exc, storage.InventoryMismatch) else "unverified"


def _read_view(sm, st: Storage | None, *, allow_refusal: bool) -> dict:
    # An explicit list describes physical locations, even if it carries a pending plan.
    physical = st is not None
    plan = st.rename_plan if physical and _bound(st.rename_plan) else None
    if st is None:
        st = _base()
        plan = st.rename_plan
    try:
        taken = taken_or_unknown(sm, plan=plan, physical=physical) if plan is not None else taken_or_unknown(sm)
    except storage.InventoryChanged as exc:
        kind = _inventory_reason(exc)
        reason = "storage_error_inventory_mismatch" if kind == "mismatch" else "storage_error_inventory_identity"
        return {**view(st, None), "counts_refusal": {
            "code": "inventory_identity", "inventory_reason": kind, "message": say(reason),
            "reason": say("storage_error_rename_unfinished"), "action": say("storage_fix_review_inventory"),
        }}
    except datastore_mode.DatastoreRefused as exc:
        if not allow_refusal:
            raise
        return {**view(st, None), "counts_refusal": datastore_mode.refusal_fields(exc)}
    return view(st, taken)


def current_view(sm, st: Storage | None = None) -> dict:
    return _read_view(sm, st, allow_refusal=False)


def display_view(sm, st: Storage | None = None) -> dict:
    """Keep the list visible when only its counts are refused, including after a successful save."""
    return _read_view(sm, st, allow_refusal=True)


# ---------------------------------------------------------------- reading a submitted list

def _whole(v) -> tuple[bool, int | None]:
    """(ok, value) of a number field: None is empty; a whole number or its digits."""
    if v is None or v == "":
        return True, None
    if isinstance(v, bool):
        return False, None
    if isinstance(v, int):
        return True, v
    if isinstance(v, str) and v.strip().isdigit():
        return True, int(v.strip())
    return False, None


def parse(body, before: Storage) -> tuple[Storage, list[Problem]]:
    """The submitted `{locations: [...]}` as a Storage built on `before` (ids kept for rows that carry one, the
    prefix of an existing set kept, a renamed set following its name), and the problems of its shape."""
    problems: list[Problem] = []
    rows = body.get("locations") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        return Storage([], before.next_id), [Problem(None, "locations", say("storage_error_list_shape"),
                                                     say("storage_fix_list_shape"))]
    old = {x.id: x for x in before.locations if x.id}
    out: list[Location] = []
    for i, r in enumerate(rows):
        def bad(fld, error, fix):
            problems.append(Problem(i, fld, error, fix))
        if not isinstance(r, dict):
            bad("row", say("storage_error_row_object"), say("storage_fix_row_object"))
            out.append(Location(""))
            continue
        loc = Location(name=r["name"] if isinstance(r.get("name"), str) else "",
                       type=r["type"] if isinstance(r.get("type"), str) else BULK if r.get("type") is None else "?")
        ident = r.get("id")
        if ident is not None and not isinstance(ident, str):
            bad("id", say("storage_error_id_type"), say("storage_fix_id_new"))
        elif ident is not None and ident not in old:
            bad("id", say("storage_error_id_unknown"), say("storage_fix_id_new"))
        else:
            loc.id = ident
        for key, fld in (("limit", "limit"), ("count", "count")):
            ok, n = _whole(r.get(key))
            if not ok:
                bad(fld, say("storage_error_whole"), say("storage_fix_whole"))
            elif key == "limit" and loc.type == BULK:
                loc.limit = n
            elif key == "count" and loc.type == CONTAINERS:
                loc.count = n
        loc.fill = r.get("fill", storage.NONE) if isinstance(r.get("fill", storage.NONE), str) else "?"
        mats = r.get("materials", [])
        if isinstance(mats, str):
            mats = mats.split(",")
        if not isinstance(mats, list) or not all(isinstance(m, str) for m in mats):
            bad("materials", say("storage_error_materials_list"), say("storage_fix_materials_list"))
            mats = []
        if loc.fill == MATERIALS:
            loc.materials = [m.strip() for m in mats if m.strip()]
        for key in ("overflow", "default_overflow", "sealed"):
            v = r.get(key, False)
            if not isinstance(v, bool):
                bad(key, say("storage_error_flag", field=key), say("storage_fix_flag"))
            else:
                setattr(loc, key, v)
        if loc.id in old and old[loc.id].type == CONTAINERS and loc.type == CONTAINERS:
            loc.prefix = old[loc.id].prefix                      # the exact text before the number stays
        out.append(loc)
    after = Storage(out, before.next_id)
    storage.follow_names(before, after)
    return after, problems


def _above(prefix_of: Location, count: int, taken) -> list[tuple[int, str]]:
    """The containers of `prefix_of` that hold spools and are numbered above `count`: [(number, name)] ascending."""
    out = []
    pre = prefix_of.container_prefix()
    for text, n in storage.counts_of(taken).items():
        if n > 0 and storage.is_container_name(prefix_of, text):
            num = int(text[len(pre):])
            if num > count:
                out.append((num, text))
    return sorted(out)


def _and(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def check_change(before: Storage, after: Storage, taken) -> list[Problem]:
    """What the spools and the saved list forbid about this change: fewer containers than the highest
    in use, the type while spools are in it, and removing the default overflow or the sealed-spools location."""
    out: list[Problem] = []
    old = {x.id: x for x in before.locations if x.id}
    kept = set()
    counts = storage.counts_of(taken)
    for i, x in enumerate(after.locations):
        o = old.get(x.id) if x.id else None
        if o is None:
            continue
        kept.add(x.id)
        if o.type != x.type and x.type in (BULK, CONTAINERS):
            holds = (counts.get(o.name, 0) > 0 if o.type == BULK
                     else any(storage.is_container_name(o, t) and n > 0 for t, n in counts.items()))
            if holds:
                out.append(Problem(i, "type", say("storage_error_type_fixed"),
                                   say("storage_fix_type_fixed", name=o.name)))
        elif o.type == CONTAINERS and x.type == CONTAINERS and isinstance(x.count, int):
            over = _above(o, x.count, counts)
            if over:
                least = over[-1][0]
                text = (say("storage_error_container_in_use", name=over[0][1], least=least) if len(over) == 1 else
                        say("storage_error_containers_in_use", names=_and([t for _, t in over]), least=least))
                out.append(Problem(i, "count", text, say("storage_fix_containers_in_use", count=x.count, least=least)))
    for o in before.locations:
        if o.id in kept:
            continue
        if o.default_overflow and not any(x.default_overflow for x in after.locations):
            out.append(Problem(None, "default_overflow", say("storage_error_remove_default_overflow"),
                               say("storage_fix_remove_default_overflow", name=o.name)))
        if o.sealed and not any(x.sealed for x in after.locations):
            out.append(Problem(None, "sealed", say("storage_error_remove_sealed"),
                               say("storage_fix_remove_sealed", name=o.name)))
    return out


def problems_of(before: Storage, after: Storage, shape: list[Problem], taken) -> list[Problem]:
    """Every problem of a submitted list: its shape, `storage.validate`, and the change against the spools. The
    refusals about a removed role replace the general "exactly one" line of validate for the same field."""
    changes = check_change(before, after, taken)
    roles = {p.field for p in changes if p.row is None}
    found = [*shape, *(p for p in storage.validate(after.locations, before.locations) if not (p.row is None and p.field in roles)),
             *changes]
    seen, out = set(), []
    for p in found:
        if (p.row, p.field, p.error) not in seen:
            seen.add((p.row, p.field, p.error))
            out.append(p)
    return sorted(out, key=lambda p: (p.row is None, p.row or 0))


def errors_of(problems: list[Problem], after: Storage) -> list[dict]:
    rows = after.locations
    return [{"row": p.row, "id": rows[p.row].id if p.row is not None and p.row < len(rows) else None,
             "name": rows[p.row].name if p.row is not None and p.row < len(rows) else None,
             "field": p.field, "error": p.error, "fix": p.fix} for p in problems]


# ---------------------------------------------------------------- preview and save

def _refusal(problems: list[Problem], after: Storage) -> StorageRefused:
    return StorageRefused(f"{problems[0].error} {say('storage_nothing_saved')}", errors_of(problems, after))


def _capacity_problem(exc: storage.ContainerFull, row: int | None) -> Problem:
    return Problem(row, "count", say("storage_error_container_in_use", name=exc.text, least=exc.number),
                   say("storage_fix_containers_in_use", count=exc.count, least=exc.number))


def preview(sm, body) -> dict:
    """The view of an unsaved list with its `errors` (empty = it could be saved): the panel "Where a new spool goes",
    the how-full of each row and the notices, before anything is written. Writes nothing, renames nothing."""
    snapshot = storage.peek()
    pending = snapshot.rename_plan
    before = storage.apply_plan(snapshot, pending) if pending else snapshot
    try:
        positions = _read_positions(sm, pending)
    except storage.InventoryChanged as exc:
        raise StorageRefused(_inventory_message(True, False, exc), [], 409, inventory_reason=_inventory_reason(exc)) from None
    after, shape = parse(body, before)
    renames = storage.renames(before, after)
    capacity = None
    mismatch = False
    if pending:
        try:
            storage.check_move_counts(snapshot, before, pending, positions)
        except storage.ContainerFull as exc:
            capacity = exc
        except storage.StorageChanged:
            mismatch = True
        # Save finishes recorded moves before validating the new draft. Project only outstanding moves.
        _project_positions(positions, pending)
    taken = Counter(text for text in positions.values() if text)
    problems = problems_of(before, after, shape, taken)
    if mismatch:
        problems.append(Problem(None, "base_locations", say("storage_nothing_saved"), say("restart_reload")))
    if not problems and not capacity and renames:
        plan = {"renames": [[r.old, r.new, r.containers] for r in renames],
                "spools": [[sid, source, new] for sid, source in positions.items()
                           if (new := inventory._renamed(source or "", renames)) is not None]}
        try:
            storage.check_move_counts(before, after, plan, positions)
        except storage.ContainerFull as exc:
            capacity = exc
    if capacity:
        row = next((i for i, loc in enumerate(after.locations) if loc.id == capacity.ident), None)
        if not any(p.field == "count" and p.row == row for p in problems):
            problems.append(_capacity_problem(capacity, row))
    return {"ok": not problems, "dry_run": True, **view(after, taken), "errors": errors_of(problems, after),
            "renames": [{"from": r.label[0], "to": r.label[1]} for r in renames]}


UNFINISHED = f"Error: {say('storage_error_rename_unfinished')}\nFix: {say('storage_fix_rename_unfinished')}"

_lock = threading.Lock()          # one save at a time; a running rename job keeps it
_job: dict | None = None


def unfinished_rename() -> dict:
    """{rename_unfinished: "save" | "review"} while a rename is recorded and no save works on it, else {}: the list
    already shows the new names, so a reader must be told that spools may still have the old ones. "save": the next
    save finishes it; "review": its inventory has to be checked first."""
    if _lock.locked():
        return {}
    plan = inventory.pending_rename()
    if plan is None:
        return {}
    return {"rename_unfinished": "review" if "authority" in plan or "registered" in plan else "save"}


def job_state() -> dict:
    """The rename job of the last save that needed one: {id, state: none | running | done | failed, step, progress,
    text, error}. A datastore refusal adds the public refusal fields. `step` is {index, count, text} of the newest
    batch; `progress` runs 0 to 1. `id` is the one in the answer to the save; a state that is not of a job this
    process ran (none, or a rename left unfinished before a restart) has none."""
    if _job:
        return dict(_job)
    plan = inventory.pending_rename()
    if plan is not None:
        error = UNFINISHED
        if "authority" in plan or "registered" in plan:
            # After restart the saved plan alone cannot establish why the job stopped.
            error = f"Error: {say('storage_error_rename_unfinished')}\nFix: {say('storage_fix_review_inventory')}"
        return {"state": "failed", "step": None, "progress": None, "text": "", "error": error}
    return {"state": "none", "step": None, "progress": None, "text": "", "error": None}


def _steps_for(sm, items) -> int:
    """How many job steps the spools under the names of `items` need (0 up to JOB_STEPS_ABOVE spools)."""
    n = sum(1 for sp in sm.get("spool") if inventory._renamed(sp.get("location") or "", items) is not None)
    return 0 if n <= JOB_STEPS_ABOVE else -(-n // inventory.RENAME_BATCH)


def _finish_recorded(sm, step, before: Storage, made: Storage) -> dict:
    """Finish the rename a failed save recorded, from the plan alone (no names asked), then write the list it was
    making. A failure (Spoolman down) keeps the plan and refuses with Error and Fix; the next save tries again."""
    try:
        done = inventory.rename_locations(sm, [], step=step, publication=(before, made))
    except SpoolmanError as e:
        refused = datastore_mode.refusal_from(e)
        if refused is not None:
            raise refused from None
        def text(why: str, fix: str = "storage_fix_resume_failed") -> str:
            return f"Error: {say('storage_error_resume_failed', reason=why)}\nFix: {say(fix)}"

        if e.status is None:
            raise StorageRefused(text(say("storage_error_spoolman_unreachable")), [], 502) from None
        raise StorageRefused(text(str(e)), [], 502, told=text(e.shown, "storage_fix_refused") if e.said else None) from e
    log.info("storage locations: unfinished rename finished; %s", done["text"])
    return done


def _write(sm, before: Storage, after: Storage, items, step=None) -> dict:
    """Rename the spools of the renamed locations, then write the list. A rename that fails part-way leaves the list
    as it was and the plan stays recorded (`inventory.pending_rename`); the next save finishes it first."""
    after.converted = False            # the person has seen the list and saved it: the converted notice is spent
    done = inventory.rename_locations(sm, items, step=step, publication=(before, after))
    log.info("storage locations saved: %d locations%s", len(after.locations), f"; {done['text']}" if done["text"] else "")
    return done


def _save_all(sm, body, before: Storage, step=None, *, on_resumed=None) -> dict:
    """The work of one save: finish the recorded rename (if any), then validate and apply the submitted list on the
    list as it now is saved. Answers {updated, text}: the sentences of every rename done, the resumed one first."""
    texts, updated = [], 0
    resumed = before.rename_pending
    if resumed:
        made = storage.apply_plan(before, before.rename_plan)
        done = _finish_recorded(sm, step, before, made)
        if on_resumed is not None:
            on_resumed()
        texts.append(done["text"])
        updated += done["updated"]
        before = made
    taken = inventory._used_locations(sm)
    after, shape = parse(body, before)
    problems = problems_of(before, after, shape, taken)
    if problems:
        refusal = _refusal(problems, after)
        if resumed:
            refusal.args = (refusal.args[0].replace(say("storage_nothing_saved"), say("storage_nothing_more_saved")),)
        raise refusal
    done = _write(sm, before, after, storage.renames(before, after), step)
    if done["text"]:
        texts.append(done["text"])
    return {"updated": updated + done["updated"], "text": " ".join(texts)}


def _check_baseline(before: Storage, rows) -> None:
    """Compare only ordered editable fields, excluding transient usage and computed display values."""
    keys = ("id", "name", "type", "limit", "count", "fill", "materials", "overflow", "default_overflow", "sealed")
    if not isinstance(rows, list) or any(not isinstance(row, dict) or not all(k in row for k in keys) for row in rows):
        raise StorageRefused(say("storage_error_list_shape"), [])
    current = before.describe(None)
    if len(rows) != len(current) or any(
        type(row[k]) is not type(saved[k]) or row[k] != saved[k]
        for row, saved in zip(rows, current) for k in keys
    ):
        raise _conflict()


def _inventory_message(pending: bool | None, resumed: bool, failure: storage.InventoryChanged) -> str:
    reason = say("storage_error_inventory_identity")
    if pending:
        if isinstance(failure, storage.InventoryMismatch):
            reason = say("storage_error_inventory_mismatch")
        reason += " " + say("storage_error_rename_unfinished")
        return f"Error: {reason}\nFix: {say('storage_fix_review_inventory')}"
    if pending is False:
        reason += " " + (say("storage_nothing_more_saved") if resumed else say("storage_nothing_saved"))
    return f"Error: {reason}\nFix: {say('guide_inventory')}"


def _pending_after_conflict(before: Storage, resumed: bool) -> bool | None:
    """The binding check can fail before a plan is written or after moves have begun."""
    try:
        current = storage.peek()
        pending = current.rename_pending
        if not pending and not resumed and storage.to_xml(current) != storage.to_xml(before):
            pending = None  # A concurrent writer changed the list. Do not infer what was saved.
    except storage.StorageError:
        pending = None
    return pending


def inventory_conflict(before: Storage, failure: storage.InventoryChanged, *, resumed: bool = False) -> str:
    return _inventory_message(_pending_after_conflict(before, resumed), resumed, failure)


def _conflict() -> StorageRefused:
    message = say("storage_nothing_saved")
    return StorageRefused(message, [{"field": "base_locations", "row": None, "error": message}], 409)


def _job_id(body) -> str:
    """The id of the job that this save may start: the one the caller sent, so that it can ask about its own job even
    when the answer to the save is lost, or a new one. It only tells jobs apart: it gives no right and names no file."""
    sent = body.get("job_id") if isinstance(body, dict) else None
    if sent is None:
        return secrets.token_hex(16)
    if not isinstance(sent, str) or not JOB_ID.fullmatch(sent):
        raise StorageRefused(say("storage_error_job_id"), [])
    return sent


def save(sm, body) -> dict:
    """Save the whole submitted list. A rename a failed save left half-done is finished first, from its recorded plan,
    and the submitted list is applied on the list that rename was making. Answers {ok, saved: true, text, updated,
    **view} (`text` is the rename sentence "Renamed Rack 1 to PLA rack 1. 18 spools updated." once per rename, or ""),
    or, when more than JOB_STEPS_ABOVE spools are renamed, {ok, saved: false, job: {id, steps}}: the save is finished by
    the job (`job_state`), and a second save is refused (409) while it runs. Raises StorageRefused with `errors` per
    row and field."""
    global _job
    job_id = _job_id(body)
    if not _lock.acquire(blocking=False):
        raise StorageRefused(say("storage_error_busy"), [], 409)
    release = True
    resumed = False

    def completed_prior() -> None:
        nonlocal resumed
        resumed = True

    try:
        snapshot = storage.peek()
        plan = snapshot.rename_plan
        before = storage.apply_plan(snapshot, plan) if plan is not None else snapshot
        if isinstance(body, dict) and "base_locations" in body:
            _check_baseline(before, body["base_locations"])
        after, shape = parse(body, before)
        if plan is None:
            problems = problems_of(before, after, shape, inventory._used_locations(sm))
            if problems:
                raise _refusal(problems, after)
        steps = inventory.rename_steps(sm, []) if plan is not None else 0
        items = storage.renames(before, after)
        steps += _steps_for(sm, items) if items else 0
        if steps:
            actor = event_sink.current_actor()
            _job = {"id": job_id, "state": "running", "step": None, "progress": 0.0, "text": "", "error": None, "steps": steps}

            def run() -> None:
                n = [0]

                def step(text: str) -> None:
                    n[0] += 1
                    _job.update(step={"index": n[0], "count": steps, "text": text},
                                progress=min(1.0, (n[0] - 1) / steps))
                try:
                    with event_sink.acting(actor):
                        done = _save_all(sm, body, snapshot, step, on_resumed=completed_prior)
                    _job.update(state="done", progress=1.0, text=done["text"])
                except Exception as e:  # noqa: BLE001 - the page gets the reason, the log the trace
                    refused = datastore_mode.refusal_from(e)
                    pending = None
                    if refused is None and isinstance(e, storage.StorageChanged):
                        try:
                            if isinstance(e, storage.InventoryChanged):
                                pending = _pending_after_conflict(snapshot, resumed)
                            else:
                                pending = inventory.pending_rename() is not None
                        except (storage.StorageError, datastore_mode.DatastoreRefused) as read_error:
                            refused = datastore_mode.refusal_from(read_error)
                    if refused is not None:
                        fields = datastore_mode.refusal_fields(refused)
                        error = f"{fields['message']} ({fields['reason']}). {fields['action']}"
                        log.warning("storage rename job refused: %s", refused.reason)
                        _job.update(state="failed", error=error, **fields)
                    elif isinstance(e, storage.InventoryChanged):
                        _job.update(state="failed", error=_inventory_message(pending, resumed, e))
                    elif isinstance(e, storage.StorageChanged):
                        message = say("storage_nothing_more_saved" if resumed else "storage_nothing_saved")
                        if pending:
                            error = UNFINISHED
                        elif isinstance(e, storage.ContainerFull):
                            problem = _capacity_problem(e, None)
                            error = f"Error: {problem.error} {message}\nFix: {problem.fix}"
                        else:
                            error = f"Error: {message}\nFix: {say('restart_reload')}"
                        _job.update(state="failed", error=error)
                    elif isinstance(e, StorageRefused) and e.errors:
                        # The pending rename finished, but the newly submitted list failed validation.
                        problem = e.errors[0]
                        error = f"Error: {problem['error']} {say('storage_nothing_more_saved')}"
                        if problem.get("fix"):
                            error += f"\nFix: {problem['fix']}"
                        _job.update(state="failed", error=error)
                    else:
                        log.exception("storage rename job")
                        error = UNFINISHED
                        if isinstance(e, InventoryError) or (isinstance(e, StorageRefused) and e.status == 502):
                            error = f"Error: The inventory service may be down.\nFix: {say('storage_fix_resume_failed')}"
                            # the service said why: no guess that it is down
                            if isinstance(e, InventoryError) and e.said:
                                error = f"Error: {e.said}\nFix: {say('storage_fix_refused')}"
                            elif isinstance(e, StorageRefused) and e.told:
                                error = e.told
                        _job.update(state="failed", error=error)
                finally:
                    _lock.release()
            threading.Thread(target=run, name="storage-rename", daemon=True).start()
            release = False
            return {"ok": True, "saved": False, "job": {"id": job_id, "steps": steps}}
        _job = None                    # an older job's end is not this save's state
        done = _save_all(sm, body, snapshot, on_resumed=completed_prior)
        return {"ok": True, "saved": True, "text": done["text"], "updated": done["updated"],
                **display_view(sm, storage.current())}
    except storage.InventoryChanged as failure:
        raise StorageRefused(inventory_conflict(snapshot, failure, resumed=resumed), [], 409) from None
    except storage.StorageChanged:
        raise _conflict() from None
    finally:
        if release:
            _lock.release()
