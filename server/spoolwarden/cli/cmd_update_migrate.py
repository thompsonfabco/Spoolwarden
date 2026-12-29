"""`spoolwarden update-migrate`: the 0.8.0 steps of the owner-started update to the built-in inventory (root).

install.sh --migrate runs them from its own release folder; they are not for use by hand.
"""
from __future__ import annotations

from .. import config, demo
from .common import _err_line
from .registry import ArgSpec, CommandSpec

_ANSWERS = (  # the owner's answers, the same flags get.sh forwards
    ArgSpec(("--import-anyway",), {"action": "store_true", "help": "accept a source that changed between the two reads"}),
    ArgSpec(("--trust-cert",), {"metavar": "SHA256", "default": None, "help": "accept the one certificate with this fingerprint"}),
    ArgSpec(("--repoint-printers",), {"action": "store_true", "help": "move Klipper printers on a separate Spoolman to this Hub (an idle printer's Klipper restarts and has to home again)"}),
)


def _handle_run(args, **_kw) -> int:
    demo.stop()  # the update changes the host, never the demo's folder
    from .. import update_migration as um
    from .cmd_datastore import establish_first

    if establish_first("the update") != 0:      # the record first, before any store is touched
        return 1
    flags = um.Flags(import_anyway=args.import_anyway, trust_cert=args.trust_cert, repoint_printers=args.repoint_printers)
    try:
        um.run(flags)
    except um.UpdateMigrationError as exc:
        _err_line(f"the update did not finish: {exc}")
        print(um.failure_line(config.load_raw()), flush=True)  # one unwrapped line: it is copied by hand
        return 1
    return 0


def _handle_finish(args, **_kw) -> int:
    demo.stop()  # the update changes the host, never the demo's folder
    from .. import update_migration as um

    try:
        um.finish()
    except (OSError, ValueError) as exc:
        _err_line(f"the update's rollback state could not be cleared: {exc}")
        return 1
    return 0


def _handle_recover(args, **_kw) -> int:
    demo.stop()  # the update changes the host, never the demo's folder
    from .. import datastore_mode
    from .. import update_migration as um

    try:            # the record first; a leftover record does not stop the clean-up, a failed write does
        datastore_mode.establish(refuse_leftover=False)
    except datastore_mode.RecordWriteError as e:
        _err_line(f"the leftovers of the update were not cleared: the database mode record was not written: {e}")
        return 1

    try:
        um.recover()
    except um.UpdateMigrationError as exc:
        _err_line(f"the leftovers of the update could not be cleared: {exc}")
        return 1
    return 0


def _handle_failing(args, **_kw) -> int:
    demo.stop()  # the update changes the host, never the demo's folder
    from .. import update_migration as um

    print(um.failing_units())
    return 0


COMMANDS: tuple[CommandSpec, ...] = (  # the `update-migrate` commands this module registers
    CommandSpec(path=("update-migrate",), help="the 0.8.0 steps of the update to the built-in inventory (root; run by install.sh)"),
    CommandSpec(path=("update-migrate", "run"), help="read the inventory, build the new one and switch the settings",
                args=_ANSWERS, requires_root=True, handler=_handle_run),
    CommandSpec(path=("update-migrate", "finish"), help="clear the updater's rollback state and print the report",
                requires_root=True, handler=_handle_finish),
    CommandSpec(path=("update-migrate", "recover"), help="after a failed run: clear its staging and set a stray store aside",
                requires_root=True, handler=_handle_recover),
    CommandSpec(path=("update-migrate", "failing"), help="the Hub units that are enabled but not running (root; run by install.sh)",
                requires_root=True, handler=_handle_failing),
)
