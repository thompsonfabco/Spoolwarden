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

from . import config, modules, steps, work_admission

REPAIR_LINE = "sudo spoolwarden modules apply"  # finishes a switch the settings already name (NI-4 holds the same text)
STEP_COUNT = 5  # steps counted on the progress lines of one `update-migrate run`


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
    report to this Hub (`--repoint-printers`, plan 2.7). A printer that cannot be written is named with the line to set by
    hand; nothing here fails the finished update. Only a real run calls it: the preflight changes nothing."""
    if policy is None:
        return
    from . import moonraker_takeover as takeover
    from .bridge import registry

    try:
        elsewhere = {o.printer_id for o in takeover.printers_off_hub(config.load()) if o.reason == "elsewhere"}
        chosen = {k: p for k, p in registry.load().items() if p.family == "klipper" and k in elsewhere}
        if not chosen:
            return
        written, instructions = takeover.point_at_hub(chosen, policy, write=True)
        _migration().refresh_printers_pending()
    except (OSError, ValueError, registry.RegistryError, takeover.TakeoverError) as exc:
        out(f"The printers could not be pointed at this Hub ({type(exc).__name__}); set them by hand from the Klipper page.")
        return
    if written:
        out(f"{len(written)} printers now report to this Hub.")
    for line in instructions:
        out(f"On {line.name}, set: {line.line}")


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
    im = _migration()
    try:
        raw, cfg = config.load_raw(), config.load()
        if not names_spoolman(raw):
            raise UpdateMigrationError("This Hub's settings do not name Spoolman; there is nothing to move.")
        step = steps.Steps(STEP_COUNT).next
        answers = im.Answers(import_anyway=flags.import_anyway, trust_cert=flags.trust_cert,
                             repoint_printers=flags.repoint_printers)
        with leases():
            step("Removing what an earlier run left behind")
            for note in im.cleanup_at_start(cfg):
                out(note)
            source = pick_source(raw)
            step("Reading the inventory")
            snapshot = im.capture(source, answers)
            step("Building and checking the new inventory")
            staged = im.stage(snapshot)
            policy = listener_policy(cfg, source, flags)
            units = [im.HUB] + ([im.WEB] if "web" in modules.enabled(cfg) else [])
            step("Switching the Hub to the new inventory")
            im.cutover(staged, raw, candidate(raw, cfg, policy), units=units, policy=policy, step=step)
        if flags.repoint_printers:
            repoint_printers(policy, out=out)
    except UpdateMigrationError:
        raise
    except _errors() as exc:
        raise UpdateMigrationError(str(exc) or type(exc).__name__) from exc
    out("The settings now select the built-in inventory.")


def finish(*, out=print) -> None:
    """After `modules apply` worked: clear `previous` and `failed` in the updater's state (so `update --rollback` says there
    is nothing to roll back to, plan 2.4(1)) and print the report (step 7)."""
    from . import updates

    updates._write_state(previous=None, failed=None)
    try:
        _migration().write_missing_report()  # a cut between the save and the report write left no report (F-07-2)
    except _errors():
        pass
    report = _migration().read_report()
    for line in report_lines(report):
        out(line)


def clear_old_rollback() -> bool:
    """Settings native and the updater's `previous` older than 0.8.0 (what the update records before the program install):
    after the switch it is no rollback target, so clear it as `finish` does. For a switch finished by `modules apply` after
    a stop between the save and `finish`. True when it was cleared."""
    from . import release, updates

    prev = updates._read_state().get("previous")
    if not isinstance(prev, str) or names_spoolman(config.load_raw()):
        return False
    try:
        if release.parse_version(prev) >= (0, 8, 0):
            return False
    except release.ReleaseError:
        return False
    updates._write_state(previous=None, failed=None)
    return True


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
    pending = getattr(report, "printers_pending", ())
    lines.extend(_migration().listener_off_lines(pending))  # printers on this Hub's 7912 with the listener off (F-06b-3)
    other = [p for p in pending if getattr(p, "reason", "") != "listener_off"]
    if other:
        lines.append(f"{len(other)} printers still need their Spoolman address set to this Hub.")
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
    try:
        with leases(prepare=False):
            for note in _migration().cleanup_at_start(cfg):
                out(note)
    except _errors() as exc:
        raise UpdateMigrationError(str(exc) or type(exc).__name__) from exc
