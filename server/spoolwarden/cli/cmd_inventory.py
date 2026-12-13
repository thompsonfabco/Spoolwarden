"""Inventory CLI commands (plan 5.2): `inventory import --pending`, `klipper-compat --pending`, `inventory old-data
[remove]`, `inventory report`, `inventory fields ...`, `inventory set currency`, `inventory vendor edit`,
`inventory delete`, and `demo start`.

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
    if (rc := output.confirm(f"Run the pending {word} now?", yes=yes, doing=f"the pending {word}",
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
        output.error(f"the field was not saved: {e}")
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
        output.error(f"the currency was not saved: {e}")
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
    try:
        _client().patch(f"vendor/{vendor_id}", body)
    except SpoolmanError as e:
        output.error("no such vendor." if e.status == 404 else f"the vendor was not changed: {e}")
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
        else:
            output.error(f"{kind} {record_id} was not deleted: {e}")
        return output.FAILED
    context._hub_audit(f"{kind} {record_id} deleted")
    output.emit({"ok": True})
    output.result(f"Deleted {kind} {record_id}.")
    return 0


def _station_schema_status(client):
    from ..station_p4 import DIGEST
    from ..inventory_client import InventoryError

    value = client.get("station-actions/status")
    if (not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] not in (1, 2, 3)
            or not isinstance(value.get("store"), str) or not DIGEST.fullmatch(value["store"])):
        raise InventoryError("native station schema status unavailable", status=503)
    return value


def _run_station_schema_upgrade(path, store, flag):
    import subprocess
    import sys

    # The service account, not root, owns the SQLite database and its sidecars.
    subprocess.run(["runuser", "-u", inventory_migration.USER, "--", sys.executable, "-m",
                    "spoolwarden.native_inventory_service", flag,
                    "--db", str(path), "--expected-store", store], check=True, timeout=120)


def _migrate_station_store(path, store):
    _run_station_schema_upgrade(path, store, "--upgrade-station-receipts")


def _migrate_station_effects(path, store):
    _run_station_schema_upgrade(path, store, "--upgrade-station-effects")


def enable_station_receipts(client):
    return _enable_station_schema(client, target=2, migrate=_migrate_station_store)


def enable_station_effects(client):
    return _enable_station_schema(client, target=3, migrate=_migrate_station_effects)


def _enable_station_schema(client, *, target, migrate):
    from .. import backup, inventory
    from ..backup.assurance import inspect_retained
    from ..backup.policy import native_db
    from ..station_p4 import Refused, receipt_authority

    with inventory._LOCK, inventory_migration.leases():
        authority = receipt_authority(client)
        if authority is None:
            raise Refused(503, "The selected inventory must be the local native service")
        status = _station_schema_status(client)
        if status["version"] >= target:
            return {"version": status["version"], "already_enabled": True}
        if target == 3 and status["version"] != 2:
            raise Refused(409, "Enable station receipts before enabling station effects")
        archive = backup.create()
        assurance = inspect_retained(archive.name, drill=True)
        if (assurance.get("integrity") != "verified" or assurance.get("drill") != "isolated"
                or assurance.get("inventory") != "native" or assurance.get("generation") != authority):
            raise Refused(503, "Pre-migration backup verification failed; inventory unchanged")
        if receipt_authority(client) != authority or _station_schema_status(client) != status:
            raise Refused(409, "Inventory changed after backup; migration refused")
        migrate(native_db(), status["store"])
        if receipt_authority(client) != authority or _station_schema_status(client) != {"version": target, "store": status["store"]}:
            raise Refused(503, "Migration outcome unresolved; retain the verified backup")
        return {"version": target, "already_enabled": False, "backup": archive.name}


def cmd_station_enable(yes: bool, *, effects=False) -> int:
    import subprocess
    from .. import backup, work_admission
    from ..inventory_client import InventoryError
    from ..station_p4 import Refused

    if not context._require_root():
        return output.NEEDS_SUDO
    if demo.is_on():
        output.error("Station receipt migration is unavailable in demo mode.")
        return output.FAILED
    feature = "effects" if effects else "receipts"
    if (rc := output.confirm(
            f"Enable native station {feature}? A verified backup is retained first. Older releases cannot open "
            "the upgraded database. Stop printing before continuing. Type upgrade to proceed:",
            yes=yes, doing=f"enabling station {feature}", word="upgrade",
            rerun=f"sudo spoolwarden inventory enable-station-{feature} --yes")) is not None:
        return rc
    try:
        result = (enable_station_effects if effects else enable_station_receipts)(_client())
    except (Refused, InventoryError, backup.BackupError, work_admission.WorkBusy, OSError, ValueError,
            subprocess.SubprocessError) as exc:
        output.error(f"Station receipt migration not confirmed: {type(exc).__name__}. Check the inventory and retained backups.")
        return output.FAILED
    context._hub_audit(f"native station {feature} schema enabled")
    output.emit(result)
    output.result(f"Native station {feature} are enabled." if result["already_enabled"] else
                  f"Native station {feature} enabled; verified backup: {result['backup']}")
    return 0


def cmd_station_effects(limit: int, after: int) -> int:
    from ..station_effects import effect_page
    from ..station_p4 import Refused

    if not context._require_root():
        return output.NEEDS_SUDO
    try:
        page = effect_page(_client(), limit=limit, after=after)
    except (Refused, ValueError, OSError) as exc:
        output.error(str(exc))
        return output.FAILED
    # Do not dump stored label evidence into console logs.
    rows = [{k: row[k] for k in ("seq", "device", "action_id", "kind", "state", "spool_id")} for row in page["effects"]]
    output.emit({"effects": rows, "next": page["next"]})
    for row in rows:
        output.out(f"{row['seq']}  {row['device']}/{row['action_id']}  spool #{row['spool_id']}  {row['kind']}  {row['state']}")
    if not rows:
        output.out("No station effects on this page.")
    if page["next"] is not None:
        output.note(f"Next page: sudo spoolwarden inventory station-effects --after {page['next']}")
    return 0


def cmd_station_pending(limit: int, after: str | None) -> int:
    from ..station_p4 import Refused, pending_station_receipts

    if not context._require_root():
        return output.NEEDS_SUDO
    if demo.is_on():
        output.error("Pending station receipts are unavailable in demo mode.")
        return output.FAILED
    try:
        page = pending_station_receipts(_client(), limit=limit, after=after)
    except (Refused, ValueError, OSError) as exc:
        output.error(str(exc))
        return output.FAILED
    output.emit(page)
    if not page["receipts"]:
        output.out("No pending station receipts on this page.")
    for row in page["receipts"]:
        output.out(f"{row['device']}/{row['action_id']}  spool #{row['spool_id']}  {row['outcome']}")
    if page["next"]:
        output.note(f"Next page: sudo spoolwarden inventory station-pending --after {page['next']}")
    return 0


def cmd_station_reconcile(device: str, action_id: str, yes: bool) -> int:
    """After checking the physical spool and current inventory, close an unresolved station action."""
    import re
    from .. import pairing
    from ..station_p4 import Refused, fence_missing_action, identifier

    if not context._require_root():
        return output.NEEDS_SUDO
    if demo.is_on() or not re.fullmatch(r"[a-f0-9]{12}", device) or not identifier(action_id):
        output.error("Give a paired station ID and the exact action ID shown on its screen, outside demo mode.")
        return output.USAGE
    if not any(row["id"] == device and row.get("type") == "station" for row in pairing.devices()):
        output.error("No paired station has that ID.")
        return output.FAILED
    if (rc := output.confirm(
            "Have you checked the physical spool and the Hub's inventory? A missing action will be permanently "
            "closed against future submission. An existing receipt is preserved. Type fence to continue:",
            yes=yes, doing="reconciling the station action", word="fence",
            rerun=f"sudo spoolwarden inventory reconcile-station {device} {action_id} --yes")) is not None:
        return rc
    try:
        receipt = fence_missing_action(_client(), device, action_id)
    except (Refused, ValueError, OSError) as exc:
        output.error(str(exc))
        return output.FAILED
    context._hub_audit(f"station action reconciled: {device}/{action_id}, {receipt['outcome']}")
    output.emit(receipt)
    output.result(receipt.get("message") or f"Station receipt: {receipt['outcome']}.")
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
    CommandSpec(path=("inventory", "enable-station-receipts"), help="enable station receipts after a verified backup (root)",
                args=(YES,), requires_root=True, handler=lambda a, **_kw: cmd_station_enable(a.yes)),
    CommandSpec(path=("inventory", "enable-station-effects"), help="enable durable station effects after a verified backup (root)",
                args=(YES,), requires_root=True, handler=lambda a, **_kw: cmd_station_enable(a.yes, effects=True)),
    CommandSpec(path=("inventory", "station-effects"), help="list recorded station effect states (root)",
                args=(ArgSpec(("--limit",), {"type": int, "default": 50, "help": "page size (1-50)"}),
                      ArgSpec(("--after",), {"type": int, "default": 0, "help": "previous effect sequence"})),
                requires_root=True, handler=lambda a, **_kw: cmd_station_effects(a.limit, a.after)),
    CommandSpec(path=("inventory", "station-pending"), help="list durable station receipts with pending follow-up (root)",
                args=(ArgSpec(("--limit",), {"type": int, "default": 50, "help": "page size (1-100)"}),
                      ArgSpec(("--after",), {"help": "the previous page's device/action cursor"})),
                requires_root=True, handler=lambda a, **_kw: cmd_station_pending(a.limit, a.after)),
    CommandSpec(path=("inventory", "reconcile-station"), help="close a missing station action after checking inventory (root)",
                args=(ArgSpec(("device",), {"help": "paired station ID"}),
                      ArgSpec(("action_id",), {"help": "exact action ID shown by the station"}), YES),
                requires_root=True, handler=lambda a, **_kw: cmd_station_reconcile(a.device, a.action_id, a.yes)),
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
