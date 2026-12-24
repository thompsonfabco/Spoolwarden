"""Label Reader, local-intake, and recently-added CLI commands."""
from __future__ import annotations

from spoolwarden.inventory_backends import configured_client

import argparse
import contextlib
import copy
import sys
import time
from pathlib import Path

from .. import config, datastore_mode, datastore_status, demo, modules, output, secret_input, steps
from .. import status as status_rows
from ..spoolman import Spoolman, SpoolmanError
from . import common, context
from .common import KEY_FILE, _err_line, _input_ended
from .intake_corrections import (
    _guard_corrections,
    cmd_local_intake_corrections_list,
    cmd_local_intake_corrections_package,
    cmd_local_intake_corrections_remove,
    cmd_local_intake_corrections_retry,
    cmd_local_intake_corrections_send,
)
from .intake_recent import (
    _history_charge,
    _rec_value,
    cmd_recent,
    cmd_recent_edit,
    cmd_recent_revise,
    cmd_recent_show,
    cmd_recent_undo,
)
from .modules_menu import _KEY_OF
from .registry import ArgSpec, CommandSpec

_ENGINE_NAMES = {"local": "On this Hub", "cloud": "Cloud (Claude)"}
_READ_LEVEL_WORD = {"high": "high", "medium": "medium", "low": "low: check this", "not_on_label": "not on label"}
_READ_ROWS = (
    ("Brand", "vendor"),
    ("Name", "name"),
    ("Material", "material"),
    ("Colour", "color_hex"),
    ("Net weight", "net"),
    ("Price per kg", "price_per_kg"),
)


def _label_reader_row_lines(rows) -> list[str]:
    lines = []
    for r in rows:
        if r.state == status_rows.DETAIL:
            lines += output.status_row("", r.text.strip())
        else:
            lines += output.status_row(status_rows._WORDS[r.state], status_rows._fours(r.text), r.fix if r.state == status_rows.FAIL else "")
    return lines


def cmd_local_intake_status() -> int:
    from .. import intake

    cfg = config.load()
    order = intake.reader_order(cfg)
    if not order:
        output.error("the Label Reader is off, so no engine reads labels.", "turn an engine on first:", cmd="sudo spoolwarden features on label-reader")
        return output.FAILED
    on = modules.enabled(cfg)
    rows: list = []
    with output.wait("Checking…", programs=True):
        if "ai_intake" in on:
            rows += list(status_rows._key_rows(context._default_client, True))
            rows.append(
                status_rows.Row(
                    status_rows.INFO,
                    f"Reads used today: {context._reads_today()} of {cfg['reads_per_day']}",
                    group="Label Reader",
                    key="label-reader.reads-today",
                )
            )
        if "local_intake" in on:
            rows += [r for r in status_rows.local_reader_rows(cfg) if not r.text.startswith("label reading:")]
    engine = ", then ".join(_ENGINE_NAMES[r] for r in order)
    if output.json_mode():
        output.emit({"engine_order": order, "rows": status_rows.row_dicts(rows), "summary": status_rows.summary_counts(rows)})
        return 0 if not any(r.state == status_rows.FAIL for r in rows) else 1
    lines = [output.paint("Label Reader", "bold", sys.stdout), *output.status_row("on", f"Engine order: {engine}"), *_label_reader_row_lines(rows)]
    output.out_lines(lines)
    return 0 if not any(r.state == status_rows.FAIL for r in rows) else 1


def cmd_local_intake_plan(fetcher=None) -> int:
    from .. import local_intake_install as lii

    try:
        p = lii.plan(config.load(), fetcher=fetcher)
    except lii.InstallError as e:
        _err_line(str(e))
        return 1
    output.emit(p)
    for line in lii.plan_text(p):
        print(line)
    lii.save_plan(p)
    return 0


def _resolve_install_plan(cfg: dict, lii, local_reader, tier: str | None, version: str | None, planned: bool, fetcher):
    if planned:
        sp = lii.saved_plan()
        if sp is None or not sp["fresh"]:
            _err_line("no plan from the last hour: check for the release again on the page, then install")
            return None, tier, version
        if sp["plan"].get("downgrade"):
            _err_line(f"the planned {sp['plan']['version']} is older than the installed one: nothing was installed")
            return None, tier, version
        version, tier = sp["plan"]["version"], sp["plan"]["tier"]
    if tier is not None and tier not in local_reader.TIERS:
        _err_line(f"--tier must be one of {', '.join(local_reader.TIERS)}")
        return None, tier, version
    try:
        return lii.plan(cfg, tier=tier, version=version, fetcher=fetcher), tier, version
    except lii.InstallError as e:
        _err_line(str(e))
        return None, tier, version


def cmd_local_intake_install(tier: str | None, version: str | None, yes: bool, fetcher=None, run=None, planned: bool = False) -> int:
    from .. import local_intake_install as lii, local_reader

    if not context._require_root():
        return output.NEEDS_SUDO
    cfg = config.load()
    named_version = version is not None and not planned
    p, tier, version = _resolve_install_plan(cfg, lii, local_reader, tier, version, planned, fetcher)
    if p is None:
        return 1
    with output.shown() if not yes else contextlib.nullcontext():
        for line in lii.plan_text(p):
            print(line)
    if p["tier"] not in p["tiers"]:
        return 1
    if not yes and output.json_mode():
        return output.no_terminal("installing the local label reader", context._sudo_command("sudo spoolwarden local-intake install") + " --yes")
    if not yes:
        a = common._ask("Go ahead? [y/N] ")
        if not a or a.strip().lower() not in ("y", "yes"):
            print("Nothing was installed.")
            return output.CANCELLED
    try:
        rec = lii.install(cfg, tier=p["tier"], version=p["version"], fetcher=fetcher, run=run, allow_downgrade=named_version, say=lambda s: print(s, flush=True))
    except lii.InstallError as e:
        _err_line(str(e))
        return 1
    cfg = config.load()
    before = copy.deepcopy(cfg)
    cfg.setdefault("modules", {n: True for n in modules.enabled(cfg)})["local_intake"] = True
    li = cfg.setdefault("local_intake", {})
    li["url"] = f"http://127.0.0.1:{rec['port']}"
    if tier is not None and not planned:
        li["tier"] = tier
    rc = context._save_and_apply(cfg, [f"The local label reader {rec['version']} is installed; local_intake is on."], before=before)
    if rc != 0:
        return rc
    h = lii.wait_healthy(config.load())
    if not h["ok"]:
        _err_line(f"installed, but the reader does not answer yet: {h['error']}. Check: spoolwarden local-intake status")
        return 1
    print(f"The reader answers: version {h['version'] or '?'}, API {h['api_version']}.")
    return 0


def cmd_local_intake_remove(yes: bool, run=None) -> int:
    demo.stop()
    from .. import local_intake_install as lii

    if not context._require_root():
        return output.NEEDS_SUDO
    cfg = config.load()
    before = copy.deepcopy(cfg)
    have = lii.installed()
    on = modules.enabled(cfg)
    if have is None and "local_intake" not in on:
        print("The local label reader is not installed and local_intake is off: nothing to do.")
        return 0
    new_on, notes = modules.toggle(on, "local_intake") if "local_intake" in on else (on, [])
    stop = context._confirm(
        ("Remove the local label reader " + have["version"] + " from this machine?" if have else "Switch local_intake off? No reader is installed on this machine.")
        + " Its settings are kept."
        + (" " + " ".join(notes) if notes else ""),
        "removing the local label reader",
        yes=yes,
    )
    if stop is not None:
        return stop
    if have is not None:
        try:
            lii.remove(run=run, say=lambda s: print(s, flush=True))
        except lii.InstallError as e:
            _err_line(str(e))
            return 1
    cfg["modules"] = modules.module_map(new_on, cfg)
    return context._save_and_apply(cfg, ["The local label reader is removed." if have else "local_intake is off."],
                                   before=before)


def cmd_local_intake_share(value: str | None = None, delete_waiting: bool = False, status: bool = False, run=None, wait=None) -> int:
    from .. import local_reader, share_corrections as sc

    def failed(what: str, **doc) -> int:
        output.emit({"ok": False, "error": what, "fix": None, **doc})
        output.error(what)
        return output.FAILED

    if status:
        cfg = config.load()
        _guard_corrections(cfg)
        st = sc.state(cfg)
        output.emit({"ok": True, **st})
        output.out(
            f"Share corrections is {'on' if st['saved'] else 'off'} on this Hub; the reader is "
            + ("not known" if st["actual"] is None else "on" if st["actual"] else "off")
            + (f" ({st['reason'].replace('_', ' ')})" if st["reason"] else "")
            + (": it is set differently." if st["differs"] else ".")
        )
        return output.SUCCESS
    if not context._require_root():
        return output.NEEDS_SUDO
    deleted = None
    cfg = config.load()
    # Even after disabling local intake, the installed reader may still need its switch changed.
    local_reader._token_in_database()
    previous = copy.deepcopy(cfg)
    if value is not None:
        want = value == "on"
        why = sc.refusal(cfg) if want else None
        if why:
            return failed(why)
        if delete_waiting and not want and sc.saved(cfg):
            try:
                deleted = sc.delete_waiting(cfg)
            except sc.DeleteRefused as exc:
                fields = datastore_status.refusal_fields(exc)
                return failed(f"{exc.progress()} The setting was not changed. "
                              f"{fields['message']} ({exc.reason}). {fields['action']}",
                              changed=False, deleted=exc.done, waiting=exc.total - exc.done, fix=fields["action"], **fields)
            except sc.DeleteFailed as e:
                return failed(f"{e}. The setting was NOT changed: run it again to delete the rest.", deleted=e.done, waiting=e.total - e.done)
            except local_reader.LocalReaderError as e:
                return failed(f"nothing was deleted and nothing was changed: the waiting corrections could not be read ({e})", deleted=0)
            output.out(f"Deleted {deleted} waiting corrections.")
        with config.editing():      # read again: the deleting above took its time
            previous = config.load()
            cfg = copy.deepcopy(previous)
            cfg.setdefault("label_reader", {})["share_corrections"] = want
            config.save(cfg)
    extra = {"deleted": deleted} if deleted is not None else {}
    job = steps.Steps(4)
    try:
        got = sc.apply(config.load(), run=run, wait=wait, step=job.next, say=output.out)
    except datastore_mode.DatastoreRefused as exc:
        fields = datastore_status.refusal_fields(exc)
        applied = isinstance(exc, sc.AppliedButUnverified)
        if value is not None and not applied:
            config.put_back(cfg, previous)
        outcome = "The reader was set, but verification failed. " if applied else "The setting was not changed. "
        if deleted:
            outcome += f"{deleted} waiting corrections were deleted. "
        return failed(f"{outcome}{fields['message']} ({exc.reason}). {fields['action']}",
                      changed=applied, fix=fields["action"], **fields, **extra)
    except sc.ShareError as e:
        return failed((f"{deleted} waiting corrections were deleted and the setting is saved, but " if deleted else "") + str(e), **extra)
    output.emit({"ok": True, "share": got["want"], "changed": got["changed"], **extra})
    return output.SUCCESS


def cmd_local_intake_token(remove: bool) -> int:
    from .. import local_reader

    if not context._is_root() and not context._no_systemd():
        return output.need_sudo(context._sudo_command("sudo spoolwarden local-intake token"))
    local_reader._token_in_database()
    if remove:
        print("Reader token removed." if local_reader.remove_token() else "No reader token was set.")
        return 0
    try:
        token = secret_input.ask("The local reader's token (hidden): ")
    except EOFError:
        return _input_ended()
    try:
        local_reader._token_in_database()
        local_reader.write_token(token)
    except ValueError as e:
        _err_line(f"{e}; nothing was changed")
        return 1
    print("Reader token saved; it goes with each read and revise.")
    return 0


def _read_item_lines(it: dict) -> list[str]:
    levels = it.get("confidence_levels") or {}
    values = []
    for label, field in _READ_ROWS:
        value = _rec_value(field, it.get(field))
        if field == "color_hex" and it.get("color_hex") and it.get("color_name"):
            value += f" ({it['color_name']})"
        values.append((label, value, levels.get(field)))
    lw = max(len(v) for _, v, _l in values)
    limit = output.width() - 1
    lines = []
    for label, value, level in values:
        word = _READ_LEVEL_WORD.get(level)
        shown = output.state(word) if word else ""
        head = f"  {label:<13} {value}"
        if not word:
            lines.append(head)
        elif len(head) + 2 + 2 + len(word) + 2 <= limit and 2 + 13 + 1 + lw + 2 + 2 + len(word) + 1 <= limit:
            lines.append(f"{head}{' ' * (lw - len(value) + 2)}{shown}")
        else:
            lines += [head, f"      {shown}"]
    return lines


def cmd_local_intake_test(photos: list[str], engine: str | None = None, yes: bool = False) -> int:
    from .. import intake

    cfg = config.load()
    order = intake.reader_order(cfg)
    want = {"cloud": "ai_intake", "local": "local_intake"}.get(engine or "")
    if engine and want not in modules.enabled(cfg):
        output.error(f"{_ENGINE_NAMES[engine]} is not installed.", "turn it on first:", cmd="sudo spoolwarden features on " + _KEY_OF[want])
        return output.FAILED
    if not order:
        output.error("the Label Reader is off, so no engine reads labels.", "turn an engine on first:", cmd="sudo spoolwarden features on label-reader")
        return output.FAILED
    readers = [engine] if engine else order
    if "cloud" in readers:
        context._key_in_database()      # refuses a sealed key file; nothing to refuse in the database
    if "local" in readers:
        _guard_corrections(cfg)
    try:
        images = intake.check_photos([(p, Path(p).read_bytes()) for p in photos])
    except OSError as e:
        output.error(f"there is no readable file at {e.filename}.", "give the path of a JPEG photo of a label.")
        return output.USAGE
    except intake.PhotoError as e:
        _err_line(str(e))
        return 1
    names = " then ".join(_ENGINE_NAMES[r] for r in readers)
    charged: list[bool] = []
    charge = _history_charge()

    def counted():
        charged.append(True)
        return charge()

    started = time.monotonic()
    try:
        with output.wait(f"Reading {len(images)} photo{'' if len(images) == 1 else 's'} with {names}…"):
            out = intake._call(configured_client(cfg, default=Spoolman), images, "", None, None, readers=readers, charge=counted)
    except (intake.CapReached, intake.ReadError) as e:
        _err_line(str(e))
        return 1
    except SpoolmanError as e:
        _err_line(f"Spoolman: {e}")
        return 1
    output.emit({"ok": True, **out})
    by = _ENGINE_NAMES.get(out.get("reader"), "the Label Reader")
    tier = f" (tier: {out['tier']})" if out.get("tier") else ""
    output.out(f"Read by {by}{tier} in {round(time.monotonic() - started)} s. Nothing was added.")
    for n, it in enumerate(out["items"], 1):
        output.out()
        if len(out["items"]) > 1:
            output.out(f"Item {n} of {len(out['items'])}")
        output.out_lines(_read_item_lines(it))
    for q in out.get("questions") or []:
        output.out(f"Question: {q}")
    if charged and out.get("reader") == "cloud":
        output.note(f"this used 1 of today's {cfg['reads_per_day']} reads.")
    return 0


def _recent_specs(name: str, *, alias: bool) -> tuple[CommandSpec, ...]:
    from_arg = ArgSpec(("--from",), {"dest": "show_from", "action": "store_true", "help": "add the FROM column on a wide terminal"})
    return (
        CommandSpec(
            path=(name,),
            help="the old spelling of recent" if alias else "Recently added: the last spool additions, their photos and revisions",
            args=() if alias else (from_arg,),
            handler=None if alias else (lambda a, **_kw: cmd_recent(show_from=getattr(a, "show_from", False))),
        ),
        CommandSpec(
            path=(name, "history"),
            help="the newest records first (what recent alone shows)",
            args=(ArgSpec(("--from",), {"dest": "show_from", "action": "store_true", "default": argparse.SUPPRESS, "help": "add the FROM column on a wide terminal"}),),
            handler=lambda a, **_kw: cmd_recent(show_from=getattr(a, "show_from", False)),
        ),
        CommandSpec(
            path=(name, "show"),
            help="one record: its fields, revisions and photos",
            args=(
                ArgSpec(("record",), {"help": "its ID, as recent shows it"}),
                ArgSpec(("--photos",), {"action": "store_true", "help": "also list the photos' file paths on the Hub"}),
            ),
            handler=lambda a, **_kw: cmd_recent_show(a.record, photos=a.photos),
        ),
        CommandSpec(
            path=(name, "revise"),
            help="ask the Label Reader again with a note, e.g. --note 'brand is Polymaker'",
            args=(
                ArgSpec(("record",), {"help": "its ID"}),
                ArgSpec(("--note",), {"required": True, "help": "what is wrong"}),
                ArgSpec(("--item",), {"type": int, "default": None, "help": "the item to ask about, as recent show numbers it (from 1)"}),
                ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "apply the suggestion without asking"}),
            ),
            handler=lambda a, **_kw: cmd_recent_revise(a.record, a.note, item=a.item, yes=a.yes),
        ),
        CommandSpec(
            path=(name, "edit"),
            help="change saved values by hand: field=value ...",
            args=(
                ArgSpec(("record",), {"help": "its ID"}),
                ArgSpec(("values",), {"nargs": "+", "metavar": "field=value"}),
                ArgSpec(("--item",), {"type": int, "default": None, "help": "the item to change, as recent show numbers it (from 1)"}),
                ArgSpec(("--spools",), {"default": None, "help": "only these of the item's spools, e.g. 41,42 (default: all)"}),
            ),
            handler=lambda a, **_kw: cmd_recent_edit(a.record, a.values, item=a.item, spools=a.spools),
        ),
        CommandSpec(
            path=(name, "undo"),
            help="undo the record's newest revision",
            args=(ArgSpec(("record",), {"help": "its ID"}),),
            handler=lambda a, **_kw: cmd_recent_undo(a.record),
        ),
    )


COMMANDS: tuple[CommandSpec, ...] = (
    *_recent_specs("recent", alias=False),
    *_recent_specs("intake", alias=True),
    CommandSpec(path=("label-reader",), help="the Label Reader: its engines and their health; read photos to test"),
    CommandSpec(path=("label-reader", "status"), help="the engine order and how each engine is doing", handler=lambda _a, **_kw: cmd_local_intake_status()),
    CommandSpec(
        path=("label-reader", "test"),
        help="read label photos and print the fields (nothing is added, no record is made)",
        args=(
            ArgSpec(("photos",), {"nargs": "+", "help": "JPEG photos of one or more labels"}),
            ArgSpec(("--engine",), {"choices": ("cloud", "local"), "default": None, "help": "read with this engine only (default: the engine order)"}),
        ),
        handler=lambda a, **_kw: cmd_local_intake_test(a.photos, getattr(a, "engine", None)),
    ),
    CommandSpec(path=("label-reader", "corrections"), help="the corrections waiting to be shared: list, remove, retry, package, send", handler=lambda _a, **_kw: cmd_local_intake_corrections_list()),
    CommandSpec(path=("label-reader", "corrections", "list"), help="the corrections waiting to be shared (the default)", handler=lambda _a, **_kw: cmd_local_intake_corrections_list()),
    CommandSpec(path=("label-reader", "corrections", "remove"), help="take corrections out of the list; nothing is sent", args=(ArgSpec(("ids",), {"nargs": "+", "help": "the ids `list` shows"}),), requires_root=True, handler=lambda a, **_kw: cmd_local_intake_corrections_remove(a.ids)),
    CommandSpec(path=("label-reader", "corrections", "retry"), help="queue the corrections of records again that `list` shows as not waiting", args=(ArgSpec(("records",), {"nargs": "+", "help": "the record ids `list` shows"}),), requires_root=True, handler=lambda a, **_kw: cmd_local_intake_corrections_retry(a.records)),
    CommandSpec(path=("label-reader", "corrections", "package"), help="save the exact zip that send would send, to look at it first", args=(ArgSpec(("file",), {"help": "a file name, or a folder"}),), handler=lambda a, **_kw: cmd_local_intake_corrections_package(a.file)),
    CommandSpec(path=("label-reader", "corrections", "send"), help="look at the corrections waiting, then have the Label Reader send exactly those", args=(ArgSpec(("--reviewed",), {"metavar": "CODE", "default": None, "help": "send the list that `list` showed with this code, without asking"}), ArgSpec(("--pending",), {"action": "store_true", "help": argparse.SUPPRESS})), requires_root=True, handler=lambda a, **_kw: cmd_local_intake_corrections_send(a.reviewed, a.pending)),
    CommandSpec(path=("local-intake",), help="the local label reader (local_intake module): status, test a photo"),
    CommandSpec(path=("local-intake", "status"), help="does the local reader answer, which tiers it can use, the reader order", handler=lambda _a, **_kw: cmd_local_intake_status()),
    CommandSpec(
        path=("local-intake", "install"),
        help="install or upgrade the local reader from its signed release on this machine (root; sizes are shown first)",
        args=(
            ArgSpec(("--tier",), {"choices": ["auto", "cpu", "gpu"], "help": "default: local_intake.tier (auto)"}),
            ArgSpec(("--version",), {"help": "a release version instead of the latest"}),
            ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "do not ask (the sizes are still printed)"}),
            ArgSpec(("--planned",), {"action": "store_true", "help": "the version and tier the last `local-intake plan` saved"}),
        ),
        requires_root=True,
        handler=lambda a, **_kw: cmd_local_intake_install(a.tier, a.version, a.yes, planned=a.planned),
    ),
    CommandSpec(
        path=("local-intake", "update"),
        help="upgrade the local reader to its latest signed release (root; sizes are shown first)",
        args=(
            ArgSpec(("--tier",), {"choices": ["auto", "cpu", "gpu"], "help": "default: local_intake.tier (auto)"}),
            ArgSpec(("--version",), {"help": "a release version instead of the latest"}),
            ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "do not ask (the sizes are still printed)"}),
            ArgSpec(("--planned",), {"action": "store_true", "help": "the version and tier the last `local-intake plan` saved"}),
        ),
        requires_root=True,
        handler=lambda a, **_kw: cmd_local_intake_install(a.tier, a.version, a.yes, planned=a.planned),
    ),
    CommandSpec(
        path=("local-intake", "share-corrections"),
        help="Share corrections: `on` / `off` sets it (root); --status shows both",
        args=(
            ArgSpec(("value",), {"nargs": "?", "choices": ["on", "off"], "help": "switch it on or off"}),
            ArgSpec(("--delete-waiting",), {"action": "store_true", "help": "with off: first delete the corrections waiting on the reader"}),
            ArgSpec(("--status",), {"action": "store_true", "help": "the saved setting and the reader's own state, no root"}),
        ),
        handler=lambda a, **_kw: cmd_local_intake_share(a.value, a.delete_waiting, a.status),
    ),
    CommandSpec(
        path=("local-intake", "token"),
        help="set the local reader's bearer token (root; asked hidden, never shown)",
        args=(ArgSpec(("--remove",), {"action": "store_true", "help": "remove it instead"}),),
        requires_root=True,
        handler=lambda a, **_kw: cmd_local_intake_token(a.remove),
    ),
    CommandSpec(path=("local-intake", "plan"), help="what installing the latest reader release needs, per tier", handler=lambda _a, **_kw: cmd_local_intake_plan()),
    CommandSpec(
        path=("local-intake", "remove"),
        help="uninstall the local reader from this machine and switch local_intake off (root; its settings are kept)",
        args=(ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "do not ask"}),),
        requires_root=True,
        handler=lambda a, **_kw: cmd_local_intake_remove(a.yes),
    ),
    CommandSpec(
        path=("local-intake", "test"),
        help="read photos with the local reader only (no Claude) and print the result",
        args=(
            ArgSpec(("photos",), {"nargs": "+", "help": "JPEG photos of one or more labels"}),
            ArgSpec(("--engine",), {"choices": ("cloud", "local"), "default": None, "help": argparse.SUPPRESS}),
        ),
        handler=lambda a, **_kw: cmd_local_intake_test(a.photos, getattr(a, "engine", "local") or "local"),
    ),
)
