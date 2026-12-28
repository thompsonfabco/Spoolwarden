"""The 0.8.0 side of the update-time migration (plan 2.7 steps 5 to 7), run by `spoolwarden update-migrate`.

install.sh --migrate has already checked, made the 0.7.7 backup, stopped the Hub's units and installed this program. Here
the installed code reads the Spoolman inventory once (`capture`), builds and verifies the native store beside the target
(`stage`) and cuts over (`cutover`: units, rename, `config.save` as the commit), taking its own leases. `modules apply`
then finishes the switch (install.sh runs it), and `finish` clears the updater's rollback state.

The importers are NI-5's (`inventory_migration`) and are imported inside the functions: nothing here changes how they work.
The end result of a failed run is read from the settings on disk, never from the step that was reached (plan 2.5, 2.7).
"""
from __future__ import annotations

import sqlite3
import subprocess
from contextlib import ExitStack
from dataclasses import dataclass

from . import config, datastore_mode, modules, steps, work_admission

REPAIR_LINE = "sudo spoolwarden modules apply"  # finishes a switch the settings already name (NI-4 holds the same text)
FROM_VERSION = "0.7.7"  # the only version the update to 0.8.0 starts from, recorded as the updater's `migrated_from`
STEP_COUNT = 5  # steps counted on the progress lines of one `update-migrate run`
HAND_NOTE = "Set by hand: "  # how a report note that names a printer --repoint-printers could not set begins
WHY_NOT_SET = {  # why --repoint-printers left a printer to the owner, by moonraker_takeover's reason
    "no_address": "its address does not resolve",
    "several_addresses": "its name resolves to several addresses",
    "not_private": "its address is not a private one, so the Hub's Klipper port does not admit it",
    "outside_lan": "its address is outside the Hub's local network (web.lan), so the Hub's Klipper port does not admit it",
    "not_admitted": "the Hub's Klipper port does not admit its address",
    "not_written": "its Moonraker settings could not be written",
    "unreachable": "it could not be reached",
    "failed": "the update could not set it",
}


class UpdateMigrationError(RuntimeError):
    """The run stopped; the message is one sentence for the owner."""


@dataclass(frozen=True)
class Flags:
    """The owner's answers, as the command line passes them (the same three as `Answers` of the importers)."""

    import_anyway: bool = False  # --import-anyway: accept a source that changed between the two reads
    trust_cert: str | None = None  # --trust-cert: the SHA-256 of the one certificate accepted
    repoint_printers: bool = False  # --repoint-printers: printers on a separate Spoolman are moved to the Hub


def names_spoolman(raw: dict) -> bool:
    """True when saved settings name Spoolman: the one rule of `inventory_backends.names_spoolman` (and the same as
    install/migrate_preflight.py); `raw` is config.load_raw(), config.xml first and config.json only when it is newer,
    which the preflight reads the same way."""
    from .inventory_backends import names_spoolman as rule

    return rule(raw)


def failure_line(raw: dict) -> str:
    """The one line a failed run ends with, from the settings on disk: native named means the switch was committed (finish
    it), Spoolman named means this program cannot run it (go back to 0.7.7)."""
    if not names_spoolman(raw):
        return REPAIR_LINE
    from .inventory_backends import RECOVERY_LINE

    return RECOVERY_LINE


def _migration():
    """The importers' module, imported when needed (its capture/stage/cutover are NI-5's)."""
    from . import inventory_migration

    return inventory_migration


def _errors() -> tuple[type[BaseException], ...]:
    """What a run may raise that is turned into one sentence."""
    from . import apply, backup

    return (_migration().MigrationError, backup.BackupError, apply.ApplyError, modules.ModuleError, OSError, ValueError,
            sqlite3.Error, subprocess.SubprocessError, work_admission.WorkBusy)


def pick_source(raw: dict):
    """The Spoolman to read, by the decision the preflight makes (`inventory_migration.choose_source`): the Hub-managed one,
    else the saved address, a foreign Spoolman on this computer included (F-06b-2). `raw` is config.load_raw()."""
    im = _migration()
    saved = raw.get("modules")
    choice = im.choose_source(raw.get("spoolman_url"), saved if isinstance(saved, dict) else {}, isinstance(saved, dict),
                              im.SOURCE_MARKER.is_file())
    if choice.kind == "none":
        raise UpdateMigrationError(choice.why)
    if choice.kind == "managed":
        return im.Source("managed", "The Spoolman this Hub installed", choice.url)
    return im.Source("url", "The configured Spoolman address", choice.url)


def candidate(raw: dict, cfg: dict, policy) -> dict:
    """The settings the commit saves: native backend, both URL keys (D10), no Spoolman module, the listener policy."""
    from .inventory_backends import NATIVE_URL

    result = {**raw, "modules": modules.module_map(modules.enabled(cfg) - {"spoolman"}, raw),
              "inventory_backend": "native", "spoolman_url": NATIVE_URL, "inventory_url": NATIVE_URL}
    if policy is not None:
        result["native_moonraker"] = policy.config()
    else:
        result.pop("native_moonraker", None)
    modules.validate({**cfg, **result})
    return result


def listener_policy(cfg: dict, source, flags: Flags):
    """The 7912 listener policy for the registered Klipper printers: for a Hub-managed Spoolman (they already report to
    port 7912) and when `--repoint-printers` moves the others; otherwise None. Printers that do not resolve are skipped."""
    if source.kind != "managed" and not flags.repoint_printers:
        return None
    from . import moonraker_takeover as takeover
    from .bridge import registry

    klipper = {key: p for key, p in registry.load().items() if p.family == "klipper"}
    if not klipper:
        return None
    return takeover.for_printers(cfg, klipper)[0]


def repoint_printers(policy, *, out=print) -> None:
    """After the commit, with the listener up: set every registered Klipper printer that reports to another Spoolman to
    report to this Hub (`--repoint-printers`, plan 2.7). Every printer it could not set (no address, several addresses, not
    admitted by the Hub's Klipper port, not written, not reachable, or any failure) is named, with the line to set by hand, in the
    output and in the report; nothing here fails the finished update. Only a real run calls it: the preflight changes
    nothing."""
    from . import moonraker_takeover as takeover
    from .bridge import registry

    try:
        off = {o.printer_id: o.reason for o in takeover.printers_off_hub(config.load())
               if o.reason in ("elsewhere", "unreachable")}
        chosen = {k: p for k, p in registry.load().items() if p.family == "klipper" and k in off}
    except (OSError, ValueError, registry.RegistryError) as exc:
        out(f"The printers could not be read ({type(exc).__name__}); the Hub page's Checks list every Klipper printer that "
            "still reports to another address, with the line to set on it.")
        return
    if not chosen:
        return

    def line(printer) -> str:
        """The line to set by hand; a placeholder for the Hub's address when even that cannot be worked out."""
        try:
            return takeover.hand_line(printer)
        except (OSError, ValueError, takeover.TakeoverError):
            return f"[{takeover.SECTION}] server: http://<this Hub's address>:{takeover.PORT}"

    hand = [takeover.Instruction(k, p.name or k, line(p), "unreachable") for k, p in chosen.items() if off[k] == "unreachable"]
    reachable = {k: p for k, p in chosen.items() if off[k] != "unreachable"}
    written, tell = (), ()
    if reachable:
        out(takeover.HOME_NOTE)
    try:
        written, instructions, tell = takeover.point_at_hub(reachable, policy, write=True, every=True)
        hand += instructions
    except (OSError, ValueError, takeover.TakeoverError):
        hand += [takeover.Instruction(k, p.name or k, line(p), "failed") for k, p in reachable.items()]
    try:
        _migration().refresh_printers_pending()
    except (OSError, ValueError):
        pass
    # one whose Moonraker did not restart still runs with the old address: its line is below, it is not counted
    running = len(written) - sum(takeover.MOONRAKER_NOT_RESTARTED in said for said in tell)
    if running:
        out(f"{running} printers now report to this Hub.")
    notes = []
    for item in hand:
        out(f"{item.name} was not set to report to this Hub: {WHY_NOT_SET.get(item.reason, WHY_NOT_SET['failed'])}.")
        out(f"On {item.name}, set: {item.line}")
        notes.append(f"{HAND_NOTE}{item.name}: {WHY_NOT_SET.get(item.reason, WHY_NOT_SET['failed'])}; "
                     f"on it, set: {item.line}")
    for said in tell:
        out(said)
        notes.append(said)
    if hand:
        out(takeover.RESTART_NOTE)
        notes.append(takeover.RESTART_NOTE)
    if notes:
        try:
            _migration().add_report_notes(notes)
        except (OSError, ValueError):
            out("The report could not be written; the lines above are the ones to set.")


def leases(*, prepare: bool = True):
    """The printer and inventory leases the run holds from the cleanup to the end of the cutover. With `prepare` the
    service user and its data folder are made after the printer lease and before the inventory lock (the lock takes its
    owner from the folder); without it the inventory lock is skipped while the folder is not there, so a recovery on a
    Hub that goes back leaves nothing new behind."""
    from .backup.policy import native_db

    stack = ExitStack()
    try:
        stack.enter_context(work_admission.lease(work_admission.printer_lock(), exclusive=True))
        if prepare:
            _migration().prepare_native_folder()
        if prepare or native_db().parent.is_dir():
            stack.enter_context(work_admission.lease(work_admission.inventory_lock(native_db()), exclusive=True))
    except BaseException:
        stack.close()
        raise
    return stack


def run(flags: Flags, *, out=print) -> None:
    """Step 5: capture, stage, cutover. Raises UpdateMigrationError with one sentence when the run stops."""
    from . import updates

    im = _migration()
    try:
        raw, cfg = config.load_raw(), config.load()
        if not names_spoolman(raw):
            raise UpdateMigrationError("This Hub's settings do not name Spoolman; there is nothing to move.")
        step = steps.Steps(STEP_COUNT).next
        answers = im.Answers(import_anyway=flags.import_anyway, trust_cert=flags.trust_cert,
                             repoint_printers=flags.repoint_printers)
        with im.capture_transition(), leases(), ExitStack() as cleanup:
            # Refuse before staging or retiring the rollback target of the unchanged inventory.
            im._require_no_slot_rename()
            step("Removing what an earlier run left behind")
            for note in im.cleanup_at_start(cfg):
                out(note)
            source = pick_source(raw)
            step("Reading the inventory")
            if source.kind == "managed":
                cleanup.callback(im.release_freeze)  # also release on failed staging, before either lease is dropped
            snapshot = im.capture(source, answers)
            step("Building and checking the new inventory")
            staged = im.stage(snapshot)
            policy = listener_policy(cfg, source, flags)
            units = [im.HUB] + ([im.WEB] if "web" in modules.enabled(cfg) else [])
            # the 0.7.7 the installer recorded for a half install is needed only until here: cleared BEFORE the settings are
            # saved, so no stop leaves a native Hub with a rollback target that cannot read its data
            updates._write_state(previous=None)
            step("Switching the Hub to the new inventory")
            im.cutover(staged, raw, candidate(raw, cfg, policy), units=units, policy=policy, step=step)
            try:
                updates._write_state(**{updates.MIGRATED: FROM_VERSION})   # the update's own record, for the rollback check
            except OSError:
                pass  # `finish` writes it again; nothing here may fail a committed switch
        if flags.repoint_printers:
            repoint_printers(policy, out=out)
    except datastore_mode.DatastoreRefused as exc:
        raise UpdateMigrationError(im.refusal_text(exc)) from exc
    except UpdateMigrationError:
        raise
    except _errors() as exc:
        raise UpdateMigrationError(str(exc) or type(exc).__name__) from exc
    out("The settings now select the built-in inventory.")


def finish(*, out=print) -> None:
    """After `modules apply` worked: clear `previous` and `failed` in the updater's state (so `update --rollback` says there
    is nothing to roll back to, plan 2.4(1)) and print the report (step 7)."""
    from . import updates

    updates._write_state(previous=None, failed=None, **{updates.MIGRATED: FROM_VERSION})
    try:
        _migration().write_missing_report()  # a cut between the save and the report write left no report (F-07-2)
    except _errors():
        pass
    report = _migration().read_report()
    for line in report_lines(report):
        out(line)


def report_lines(report) -> list[str]:
    """The result for the terminal: counts, fields, anomalies, and for a source that keeps running that it will diverge."""
    if report is None:
        return ["The migration report was not written; the Hub's inventory page shows what was moved."]
    counts = report.counts
    lines = [f"Moved {counts.vendors} vendors, {counts.filaments} filaments and {counts.spools} spools."]
    fields = report.fields
    lines.append(f"Fields: {len(fields.added)} added, {len(fields.merged)} merged, {len(fields.conflicts)} kept as the Hub types them.")
    an = report.anomalies
    for label, items in (("spools without an initial weight", an.null_initial_weight),
                         ("spools used beyond their initial weight", an.used_over_initial),
                         ("tags shared by several active spools", an.shared_nfc)):
        if items:
            lines.append(f"Check {len(items)} {label}: the first write to them changes their numbers.")
    if report.difference:
        lines.append(f"The source changed while it was read; imported anyway: {report.difference}")
    if getattr(report.identity, "kind", "") != "managed":
        lines.append("The source Spoolman was left running and untouched; it keeps its own data and will diverge from this Hub.")
    pending = _migration().pending_now(getattr(report, "printers_pending", ()))   # the listener as it is now, not at the cutover
    lines.extend(_migration().listener_off_lines(pending))  # printers on this Hub's 7912 with the listener off (F-06b-3)
    other = [p for p in pending if getattr(p, "reason", "") != "listener_off"]
    if other:
        lines.append(f"{len(other)} printers still need their Spoolman address set to this Hub.")
    lines += [note for note in getattr(report, "notes", ()) if note.startswith(HAND_NOTE)]
    return lines


def failing_units() -> str:
    """The Hub units the switch enables that are not running, as `unit (state)` joined by commas, "" when none: what the
    failed update's last line names (F-07-3). Only reads systemd."""
    im = _migration()
    found = []
    for unit in (im.NATIVE_UNIT, im.HUB, im.WEB):
        if im._unit_says("is-enabled", unit) == "enabled" and (state := im._unit_says("is-active", unit)) != "active":
            found.append(f"{unit} ({state})")
    return ", ".join(found)


def recover(*, out=print) -> None:
    """After a failed run whose settings still name Spoolman: 2.5 rule 2 (a renamed store is moved aside, staging folders
    removed) so the retry after going back to 0.7.7 is accepted. Starts and enables nothing."""
    cfg = config.load()
    if not names_spoolman(config.load_raw()):
        return
    im = _migration()
    try:
        with leases(prepare=False):
            for note in im.cleanup_at_start(cfg):
                out(note)
    except datastore_mode.DatastoreRefused as exc:
        raise UpdateMigrationError(im.refusal_text(exc)) from exc
    except _errors() as exc:
        raise UpdateMigrationError(str(exc) or type(exc).__name__) from exc
