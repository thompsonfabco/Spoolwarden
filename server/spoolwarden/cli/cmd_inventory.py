"""Inventory CLI commands (plan 5.2): `inventory import --pending`, `klipper-compat --pending`, `inventory old-data
[remove]`, `inventory report`, `inventory fields ...`, `inventory set currency`, `inventory vendor edit`,
`inventory delete`, `inventory not-sent [seen]` (D457), `inventory klipper-jobs go-on|seen`,
`inventory end-save`, and `demo start`.

The root commands run the pending request NI-5's helper jobs write (`inventory_migration.run_pending()`,
`remove_old_data()`) and return their exit status; the others call the inventory service as the Hub's pages do.
"""
from __future__ import annotations

import json

from spoolwarden.inventory_backends import configured_client

from .. import config, demo, inventory_migration, output
from ..spoolman import Spoolman, SpoolmanError
from . import context
from .registry import ArgSpec, CommandSpec

YES = ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "answer yes to the question this command asks"})   # the standard -y/--yes flag
ENTITIES = ("spool", "filament", "vendor")      # who owns a field definition


def _client():
    return configured_client(config.load(), default=Spoolman)


def _run_pending(word: str, yes: bool) -> int:
    """Run the pending import or Klipper request the console or `get.sh` left (root)."""
    if not context._require_root():
        return output.NEEDS_SUDO
    question = f"Run the pending {word} now?"
    if word == "klipper-compat" and inventory_migration.pending_writes_printers():
        from ..moonraker_takeover import HOME_NOTE

        question += " " + HOME_NOTE
    if (rc := output.confirm(question, yes=yes, doing=f"the pending {word}",
                             rerun=f"sudo spoolwarden {word} --pending --yes")) is not None:
        return rc
    return int(inventory_migration.run_pending())


def cmd_import(args) -> int:
    """`--from-url` or `--from-file` run the import in the foreground (NI-5's `run_cli_import`); `--pending` runs the request
    the console left."""
    url, path = getattr(args, "from_url", None), getattr(args, "from_file", None)
    if url or path:
        return int(inventory_migration.run_cli_import(url=url, path=path, trust_cert=getattr(args, "trust_cert", None),
                                                     import_anyway=bool(getattr(args, "import_anyway", False)),
                                                     yes=bool(args.yes), out=output.out))
    if not args.pending:
        output.error("say what to import: --from-url, --from-file, or --pending (runs the request the console left).",
                     "run: sudo spoolwarden inventory import --from-url URL --yes")
        return output.USAGE
    return _run_pending("inventory import", args.yes)


def cmd_klipper_compat(args) -> int:
    if getattr(args, "follow", False):
        return _follow_registry(args.yes)
    if not args.pending:
        output.error("--pending runs the request the console left; --follow makes the listener follow the printers.",
                     "run: sudo spoolwarden klipper-compat --pending")
        return output.USAGE
    return _run_pending("klipper-compat", args.yes)


def _refresh_report() -> None:
    """Write the report's printers list again, so the status row and the report stop naming a printer `--follow` resolved."""
    from .. import inventory_migration
    try:
        inventory_migration.refresh_printers_pending()
    except (OSError, ValueError):
        pass  # an unreadable or unwritable report must not fail a follow that worked; the next job writes it again


def _follow_registry(yes: bool) -> int:
    """Admit every registered Klipper printer that qualifies to the listener and drop the ones that are gone (root)."""
    from .. import moonraker_takeover as takeover
    if not context._require_root():
        return output.NEEDS_SUDO
    if (rc := output.confirm("Make the Klipper compatibility listener follow the registered Klipper printers now?", yes=yes,
                             doing="the Klipper listener following the printers",
                             rerun="sudo spoolwarden klipper-compat --follow --yes")) is not None:
        return rc
    try:
        result = takeover.follow_now(config.load())
    except takeover.TakeoverError as e:
        output.error(str(e))
        return 1
    _refresh_report()
    if result is None:
        output.result("No Klipper printer is registered: the listener keeps no printer.")
        return 0
    output.result(f"The Klipper compatibility listener is on for {len(result.policy.clients)} printers.")
    for skip in result.skipped:
        output.note(f"{skip.name} is not admitted: {takeover.REASON_TEXT[skip.reason]}.")
    for line in result.instructions:
        output.note(f"On {line.name}, set: {line.line}")
    if result.instructions:
        output.note(takeover.RESTART_NOTE)
    return 0


def _size(n: int | None) -> str:
    if n is None:
        return "size unknown"
    return f"{n / 1e6:.1f} MB" if n >= 1e6 else f"{n / 1e3:.1f} kB" if n >= 1e3 else f"{n} B"


def cmd_old_data() -> int:
    """List the old data kept on this machine, by name, date and size."""
    from ..setup_console import inventory_state as inv
    items = inv.old_data()
    output.emit({"old_data": items})
    if not items:
        output.out("No old inventory data is kept on this machine.")
        return 0
    output.out_lines([f"{i['name']}  {i['kind']}  {i['date']}  {_size(i['size'])}" for i in items])
    output.out("Remove it, after a final archive, with: sudo spoolwarden inventory old-data remove")
    return 0


def cmd_old_data_remove(yes: bool) -> int:
    """D16: archive the old data, verify the archive, then delete it (root)."""
    if not context._require_root():
        return output.NEEDS_SUDO
    if (rc := output.confirm("Remove the old Spoolman data? A final archive is made first. Type remove to go on:", yes=yes,
                             doing="removing the old data", rerun="sudo spoolwarden inventory old-data remove --yes",
                             word="remove")) is not None:
        return rc
    return int(inventory_migration.remove_old_data())


def cmd_end_save(number: str) -> int:
    """End a Weigh Station save that did not finish, as Give up in Checks does: the spool stays and its tag is free."""
    from .. import datastore_mode, datastore_status
    from ..inventory import save_intent
    from ..station.page import catalogue_text
    if not context._require_root():
        return output.NEEDS_SUDO
    rerun = f"sudo spoolwarden inventory end-save {number}"
    try:
        ended = save_intent.give_up(number)
    except save_intent.Unwritten:
        output.error(catalogue_text("check_station_save_unwritten", "The save was not ended: its history and activity cannot be written now"),
                     "check that the Hub's database answers and its state folder is writable, then run it again.", cmd=rerun)
        return output.FAILED
    except datastore_mode.DatastoreRefused as exc:
        fields = datastore_status.refusal_fields(exc)
        output.error(f"{fields['message']} ({exc.reason})", fields["action"])
        return output.FAILED
    except Exception as exc:    # the inventory or its database does not answer
        reason = str(getattr(exc, "reason", "") or type(exc).__name__)
        output.error(catalogue_text("check_station_saves_unknown", "The Hub could not look for unfinished Weigh Station saves ({reason})", reason=reason),
                     "run it again when the Hub's database answers.", cmd=rerun)
        return output.FAILED
    if not ended:
        output.error(catalogue_text("check_saves_none", "This save is finished or gone."), "look at the unfinished saves with: spoolwarden status",
                     cmd="spoolwarden status")
        return output.FAILED
    context._hub_audit(f"save {number} of new spools given up")
    output.emit({"given_up": number})
    output.result(catalogue_text("check_station_save_linked", "The save is ended. The spool stays and has its tag.")
                  if ended == save_intent.LINKED else
                  catalogue_text("check_station_save_ended", "The save is ended. The spool stays and its tag is free."))
    return 0


def cmd_not_sent(seen: bool) -> int:
    """D457: how many inventory changes the Hub kept before a restore were never sent to the restored inventory and are
    not marked as seen; with `seen`, mark them as seen (they stay in the Hub's records). A database that does not answer
    is an error, never a count of 0."""
    from .. import datastore_mode, datastore_status
    from ..inventory import outbox
    from ..station.page import catalogue_text
    try:
        count = outbox.not_sent_count()
        if seen and count:
            outbox.mark_seen()
    except datastore_mode.DatastoreRefused as exc:
        fields = datastore_status.refusal_fields(exc)
        output.error(f"{fields['message']} ({exc.reason})", fields["action"])
        return output.FAILED
    except Exception as exc:    # Unreachable, or a database this user may not open: the count is unknown
        reason = str(getattr(exc, "reason", "") or type(exc).__name__)
        output.error(catalogue_text("check_not_sent_unknown", "The Hub could not count the unconfirmed inventory changes from before the restore ({reason})", reason=reason),
                     "run it with sudo when the Hub's database answers.", cmd=f"sudo spoolwarden inventory not-sent{' seen' if seen else ''}")
        return output.FAILED
    if seen and count:
        context._hub_audit(f"{count} inventory changes not sent after a restore marked as seen")
    output.emit({"not_sent": 0 if seen else count, "marked": count if seen else 0})
    if not count:
        output.out(catalogue_text("check_not_sent_none", "No inventory change from before the restore is waiting to be seen."))
    elif seen:
        output.result(catalogue_text("check_not_sent_marked", "Marked as seen. They stay in the Hub's records."))
    else:
        output.out(catalogue_text("check_not_sent", "{count} inventory changes made before the restore were not confirmed and are not sent again", count=str(count)))
        output.out("Mark them as seen with: sudo spoolwarden inventory not-sent seen")
    return 0


def cmd_klipper_jobs_go_on() -> int:
    """`inventory klipper-jobs go-on`: the Checks button for Klipper jobs, through the running Hub."""
    from .. import spools_cli
    from ..station.page import catalogue_text
    from ..web.slots import SlotError
    api = context._server_api()
    if api is None:
        return spools_cli.down()
    try:
        answer = api.post("/api/inventory/klipper-jobs/go-on", {})
    except SlotError as e:
        return spools_cli.fail(e)
    output.emit(answer)
    if not answer["printers"]:
        output.out(catalogue_text("check_klipper_none_waiting", "No Klipper jobs are waiting."))
        return 0
    context._hub_audit(f"Klipper jobs of {answer['printers']} printers: recording goes on past a gap in Moonraker's history")
    output.result(catalogue_text("check_klipper_going_on", "The Hub records what Moonraker still holds within a few minutes. Jobs it no longer holds stay out of the usage history; check those spools' weights."))
    return 0


def cmd_klipper_jobs_seen() -> int:
    """`inventory klipper-jobs seen`: the Checks button for counted Klipper jobs, through the running Hub."""
    from .. import spools_cli
    from ..station.page import catalogue_text
    from ..web.slots import SlotError
    api = context._server_api()
    if api is None:
        return spools_cli.down()
    try:
        answer = api.post("/api/inventory/klipper-jobs/seen", {})
    except SlotError as e:
        return spools_cli.fail(e)
    output.emit(answer)
    if not answer["jobs"]:
        output.out(catalogue_text("check_klipper_none_counted", "Checks counts no Klipper job."))
        return 0
    context._hub_audit(f"{answer['jobs']} Klipper jobs not in the usage history marked as seen")
    output.result(catalogue_text("check_klipper_seen_done", "Marked as seen. Checks no longer counts those jobs."))
    return 0


def cmd_report() -> int:
    """The newest import report."""
    from ..setup_console import inventory_state as inv
    data = inv.report_dict()
    if data is None:
        output.emit({"report": None})
        output.out("There is no import report: nothing was imported on this Hub.")
        return 0
    output.emit({"report": data})
    counts = data.get("counts") or {}
    lines = [f"Imported {data.get('finished', '')}: " + ", ".join(f"{counts[k]} {k}" for k in ("vendors", "filaments", "spools") if k in counts)]
    anomalies = data.get("anomalies") or {}
    for key, label in (("null_initial_weight", "spools with no starting weight"),
                       ("used_over_initial", "spools used beyond their starting weight"),
                       ("shared_nfc", "tags shared by several spools")):
        if anomalies.get(key):
            lines.append(f"  {label}: {len(anomalies[key])}")
    if data.get("difference"):
        lines.append("  imported anyway, the source changed: " + str(data["difference"]))
    pending = data.get("printers_pending") or []
    if pending:
        lines.append(f"  {len(pending)} Klipper printers still on another address: " + ", ".join(p.get("name", "") for p in pending))
        lines.append("  Fix: sudo spoolwarden klipper-compat --follow --yes")
    for note in data.get("notes") or ():
        lines.append("  " + str(note))
    output.out_lines(lines)
    return 0


FIELD_TYPES = ("text", "integer", "float", "boolean", "datetime", "choice")   # the types a new field may have


def _entity(name: str) -> str | None:
    if name in ENTITIES:
        return name
    output.error(f"'{name}' is not one of: {', '.join(ENTITIES)}.")
    return None


def _lost(what: str, where: str, cmd: str | None = None) -> None:
    """The error for a write whose result is not known (`e.unsure`): the inventory may have stored it, so it is not "not saved"."""
    output.error(f"The result is unknown: the inventory did not confirm the {what}, and it may have been stored.",
                 f"look at {where} before you try again.", cmd=cmd)


def cmd_fields_list(entity: str) -> int:
    if _entity(entity) is None:
        return output.USAGE
    try:
        fields = _client().get(f"field/{entity}")
    except SpoolmanError as e:
        output.error(f"the inventory did not answer: {e}")
        return output.FAILED
    output.emit({"fields": fields})
    output.out_lines([f"{f.get('key')}  {f.get('name')}  {f.get('field_type')}  order {f.get('order', 0)}" for f in fields]
                     or ["No field definitions."])
    return 0


def cmd_fields_set(entity: str, key: str, name: str, order: int | None, field_type: str | None = None) -> int:
    """Add a field (its type is required), or rename or reorder one; never delete one or change its type."""
    if _entity(entity) is None:
        return output.USAGE
    body: dict = {"name": name}
    if order is not None:
        body["order"] = order
    if field_type:
        body["field_type"] = field_type
    try:
        _client().post(f"field/{entity}/{key}", body)
    except SpoolmanError as e:
        if e.unsure:
            _lost("save of the field", "the field list", f"spoolwarden inventory fields list {entity}")
            return output.FAILED
        output.error(f"the field was not saved: {e.said or e}")
        return output.FAILED
    context._hub_audit(f"{entity} field {key} saved")
    output.emit({"ok": True})
    output.result(f"Saved {entity} field {key}.")
    return 0


def cmd_set_currency(code: str) -> int:
    if len(code) != 3 or not code.isalpha():
        output.error("a currency is a three-letter code, like EUR.")
        return output.USAGE
    try:
        _client().post("setting/currency", {"value": json.dumps(code.upper())})
    except SpoolmanError as e:
        if e.unsure:
            _lost("save of the currency", "Inventory: Currency in the console")
            return output.FAILED
        output.error(f"the currency was not saved: {e.said or e}")
        return output.FAILED
    context._hub_audit("currency changed")
    output.emit({"ok": True, "currency": code.upper()})
    output.result(f"The currency is {code.upper()}.")
    return 0


def cmd_vendor_edit(vendor_id: int, name: str | None, comment: str | None) -> int:
    body = {k: v for k, v in (("name", name), ("comment", comment)) if v is not None}
    if not body:
        output.error("give --name or --comment.")
        return output.USAGE
    if name is not None and not name.strip():      # as the console and the Hub API refuse it
        output.error("a vendor name cannot be empty.")
        return output.USAGE
    try:
        _client().patch(f"vendor/{vendor_id}", body)
    except SpoolmanError as e:
        if e.unsure:
            _lost("change of the vendor", "the vendor in the console")
            return output.FAILED
        output.error("no such vendor." if e.status == 404 else f"the vendor was not changed: {e.said or e}")
        return output.FAILED
    context._hub_audit(f"vendor {vendor_id} changed")
    output.emit({"ok": True})
    output.result(f"Saved vendor {vendor_id}.")
    return 0


def cmd_delete(kind: str, record_id: int, yes: bool) -> int:
    """Delete a filament or vendor nothing uses; a record in use is refused by the service."""
    if (rc := output.confirm(f"Delete {kind} {record_id}?", yes=yes, doing=f"deleting {kind} {record_id}",
                             rerun=f"spoolwarden inventory delete {kind} {record_id} --yes")) is not None:
        return rc
    try:
        client = _client()
        client.delete(f"{kind}/{record_id}")
    except SpoolmanError as e:
        if e.status == 409:
            output.error(f"{kind} {record_id} is still used by other records, so it was not deleted.")
        elif e.status == 404:
            output.error(f"no such {kind}.")
        elif e.unsure:
            _lost("delete", f"the {kind} list in the console")
        else:
            output.error(f"{kind} {record_id} was not deleted: {e.said or e}")
        return output.FAILED
    context._hub_audit(f"{kind} {record_id} deleted")
    output.emit({"ok": True})
    output.result(f"Deleted {kind} {record_id}.")
    return 0


def cmd_demo_start() -> int:
    """Start the demo on an empty Hub: the sample data to look around in (root)."""
    if not context._require_root():
        return output.NEEDS_SUDO
    try:
        demo.start()
    except demo.DemoError as e:
        output.error(e.message)
        return output.FAILED
    output.emit({"demo": True, "ok": True})
    output.result("The demo is on. Leave it in the Hub console (Settings, Leave demo) or in the web app.")
    return 0


COMMANDS: tuple[CommandSpec, ...] = (   # the inventory commands this module registers
    CommandSpec(path=("inventory",), help="the inventory: import, old data, report, fields, currency, vendors"),
    CommandSpec(path=("inventory", "import"), help="import an old inventory from an address or a file, or run the pending import (root)",
                args=(ArgSpec(("--pending",), {"action": "store_true", "help": "run the pending request"}),
                      ArgSpec(("--from-url",), {"dest": "from_url", "help": "the address of the inventory to import"}),
                      ArgSpec(("--from-file",), {"dest": "from_file", "help": "the database file to import"}),
                      ArgSpec(("--trust-cert",), {"dest": "trust_cert", "help": "the certificate fingerprint to accept (64 hex digits)"}),
                      ArgSpec(("--import-anyway",), {"dest": "import_anyway", "action": "store_true", "help": "import although the source changed while it was read"}),
                      YES),
                requires_root=True, handler=lambda a, **_kw: cmd_import(a)),
    CommandSpec(path=("klipper-compat",), help="run the pending Klipper compatibility request the console left (root)",
                args=(ArgSpec(("--pending",), {"action": "store_true", "help": "run the pending request"}),
                      ArgSpec(("--follow",), {"action": "store_true", "help": "admit the registered Klipper printers and drop the removed ones"}), YES),
                requires_root=True, handler=lambda a, **_kw: cmd_klipper_compat(a)),
    CommandSpec(path=("inventory", "old-data"), help="list the old inventory data kept on this machine",
                handler=lambda _a, **_kw: cmd_old_data()),
    CommandSpec(path=("inventory", "old-data", "remove"), help="archive, then delete the old data (root)", args=(YES,),
                requires_root=True, handler=lambda a, **_kw: cmd_old_data_remove(a.yes)),
    CommandSpec(path=("inventory", "report"), help="the newest import report", handler=lambda _a, **_kw: cmd_report()),
    CommandSpec(path=("inventory", "not-sent"), help="the inventory changes kept before a restore and never sent",
                handler=lambda _a, **_kw: cmd_not_sent(False)),
    CommandSpec(path=("inventory", "not-sent", "seen"), help="mark the changes never sent after a restore as seen",
                handler=lambda _a, **_kw: cmd_not_sent(True)),
    CommandSpec(path=("inventory", "klipper-jobs"), help="Klipper jobs that Checks names"),
    CommandSpec(path=("inventory", "klipper-jobs", "go-on"), help="record the waiting jobs Moonraker still holds (root)",
                requires_root=True, handler=lambda _a, **_kw: cmd_klipper_jobs_go_on()),
    CommandSpec(path=("inventory", "klipper-jobs", "seen"), help="mark the counted Klipper jobs as seen (root)",
                requires_root=True, handler=lambda _a, **_kw: cmd_klipper_jobs_seen()),
    CommandSpec(path=("inventory", "end-save"), help="end an unfinished Weigh Station save; the spool stays (root)",
                args=(ArgSpec(("number",), {"help": "the number Checks gives the save"}),), requires_root=True,
                handler=lambda a, **_kw: cmd_end_save(a.number)),
    CommandSpec(path=("inventory", "fields"), help="field definitions: list, set"),
    CommandSpec(path=("inventory", "fields", "list"), help="the field definitions of spool, filament or vendor",
                args=(ArgSpec(("entity",), {"help": "spool, filament or vendor"}),),
                handler=lambda a, **_kw: cmd_fields_list(a.entity)),
    CommandSpec(path=("inventory", "fields", "set"), help="add a field, or rename or reorder one",
                args=(ArgSpec(("entity",), {"help": "spool, filament or vendor"}), ArgSpec(("key",), {"help": "the field's key"}),
                      ArgSpec(("--name",), {"required": True, "help": "the name shown"}),
                      ArgSpec(("--order",), {"type": int, "help": "its place in the list"}),
                      ArgSpec(("--type",), {"dest": "field_type", "choices": FIELD_TYPES, "help": "the type of a new field (required for a new key)"})),
                handler=lambda a, **_kw: cmd_fields_set(a.entity, a.key, a.name, a.order, a.field_type)),
    CommandSpec(path=("inventory", "set"), help="inventory settings: currency"),
    CommandSpec(path=("inventory", "set", "currency"), help="set the currency",
                args=(ArgSpec(("code",), {"help": "a three-letter code, like EUR"}),),
                handler=lambda a, **_kw: cmd_set_currency(a.code)),
    CommandSpec(path=("inventory", "vendor"), help="vendors: edit"),
    CommandSpec(path=("inventory", "vendor", "edit"), help="rename a vendor or change its comment",
                args=(ArgSpec(("id",), {"type": int}), ArgSpec(("--name",), {}), ArgSpec(("--comment",), {})),
                handler=lambda a, **_kw: cmd_vendor_edit(a.id, a.name, a.comment)),
    CommandSpec(path=("inventory", "delete"), help="delete a filament or vendor nothing uses",
                args=(ArgSpec(("kind",), {"choices": ("filament", "vendor")}), ArgSpec(("id",), {"type": int}), YES),
                handler=lambda a, **_kw: cmd_delete(a.kind, a.id, a.yes)),
    CommandSpec(path=("demo",), help="the demo: made-up data to look around in"),
    CommandSpec(path=("demo", "start"), help="start the demo on an empty Hub (root)", requires_root=True,
                handler=lambda _a, **_kw: cmd_demo_start()),
)
