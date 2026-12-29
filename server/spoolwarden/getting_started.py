"""Getting started: which steps there are, which are done, and the object `GET start` answers.

What cannot be computed is kept in firstrun.py (hidden, finished, and the name, storage and features questions that were
answered). Everything else is read where it lives at the moment the view is asked: the features, the reader's install
state, the key, printers and their slot maps, devices, the passphrase, backups and the inventory's spools. A step whose state
cannot be read counts as not done; this module never raises.

`view()` is what `spoolwarden status` prints (its block and `--json` key `getting_started`) and what the Hub page's
route `GET start` serves (calls `view()`; the route adds nothing but the HTTP).

    {show, hidden, finished, restore_offer, done, total, steps: [{id, state: done|next|open, line, target}], first_run}

`first_run` is null while the inventory holds a spool (or cannot be asked), and while it is empty the ways to start:
`{options: [{id: add|sample, line, target, command}]}`. `target` is where the console's button goes (`web:add` is the
phone web app); `command` is what the command line does.

`show` is true while the panel is drawn: the first-run file says shown and not finished (a file that is missing or
unreadable reads as hidden, firstrun.load). The Restore row is not a step: `restore_offer` is true while the panel
shows and no step is done. `target` is where the step's button goes on the Hub page: `#settings/general` and the like
(a `web:` target is the phone web app).
"""
from __future__ import annotations

from spoolwarden.inventory_backends import configured_client

import contextvars
import logging

from . import config, firstrun, modules
from .address_texts import say
from .station.page import catalogue_text

log = logging.getLogger("spoolwarden.getting_started")

STEP_IDS = ("name", "storage", "features", "reader", "key", "printer", "slots", "phone", "passphrase", "pc", "spool",
            "backup")

TARGETS = {"name": "#settings/general", "storage": "#settings/storage", "features": "#features",
           "reader": "#settings/label-reader", "key": "#settings/label-reader", "printer": "#printers/add",
           "slots": "#printers//map", "phone": "#devices/pair", "passphrase": "#settings/passphrase", "pc": "#devices/pair",
           "spool": "web:add", "backup": "#settings/backups"}

# The command that does each step, under the line of the Next step in `status`: `{command}` is the program.
COMMANDS = {"name": "sudo {command} config", "storage": "sudo {command} locations", "features": "sudo {command} features",
            "reader": "sudo {command} local-intake install", "key": "sudo {command} config",
            "printer": "sudo {command} printer add", "slots": 'sudo {command} printer map "{printer}"',
            "phone": "sudo {command} pair", "passphrase": "sudo {command} web passphrase",
            "pc": "sudo {command} pair --slicer-sync", "spool": "{command} add", "backup": "sudo {command} backup create"}


def _loopback(url: str) -> bool:
    from urllib.parse import urlparse
    return (urlparse(url).hostname or "") in ("127.0.0.1", "localhost", "::1")


def reader_install_pending(cfg: dict) -> bool:
    """Label Reader: On this Hub is on, its address is this machine's, and the reader is not installed: the case of the
    Checks row "The Label Reader is switched on but not installed." and of the Next step "Install the Label Reader". A
    reader at another machine's address has nothing to install here."""
    from . import local_intake_install, local_reader
    try:
        if "local_intake" not in modules.enabled(cfg) or not _loopback(local_reader.settings(cfg)["url"]):
            return False
        return local_intake_install.installed() is None
    except Exception as e:      # noqa: BLE001 - a check that cannot be made is no row
        log.warning("reader install state not read: %s", e)
        return False


def _printers() -> list:
    from .bridge import registry
    return [p for p in registry.load().values() if p.configured]


def _slot_map_saved(p) -> bool:
    from .bridge import ams
    if p.family == "klipper":       # a Klipper printer keeps no map file: what `printer detect` found is its model
        return bool(p.model)
    return bool(ams.load_map(p.serial).slots)


def _phones() -> int:
    """Paired devices that are phones: not a Weigh Station, not the Hub's own pairings, not the Slicer Sync PC."""
    from . import pairing
    from .profiles import builds
    from .web.slots import CLI_DEVICE, DEVICE_NAME, INTAKE_DEVICE
    owner = builds.owner()
    return sum(1 for d in pairing.devices()
               if not d.get("type") and d["name"] not in (INTAKE_DEVICE, CLI_DEVICE, DEVICE_NAME) and d["id"] != owner)


def _has_spools(cfg: dict) -> bool | None:
    from .spoolman import Spoolman, SpoolmanError
    try:
        return bool(configured_client(cfg, timeout=3, default=Spoolman).get("spool?limit=1"))     # the client adds /api/v1 (F30)
    except (SpoolmanError, OSError, ValueError, KeyError):
        return None


def _step(sid: str, cfg: dict, fr: firstrun.FirstRun, backup_done: bool | None = None) -> tuple[bool, str] | None:
    """(done, the line) for step `sid`, or None when the step is not shown on this Hub. `backup_done`: see `view`."""
    from . import backup, storage
    on = modules.enabled(cfg)
    if sid == "name":
        return "name" in fr.answered, say("start_line_name", name=cfg.get("server_name") or "Hub")
    if sid == "storage":
        n = len(storage.current().locations)
        return "storage" in fr.answered, say("start_line_storage", count=n)
    if sid == "features":
        return "features" in fr.answered, say("start_line_features", count=len(on))
    if sid == "reader":
        if "local_intake" not in on:
            return None
        from . import local_intake_install, local_reader
        url = local_reader.settings(cfg)["url"]
        if not _loopback(url):
            return True, say("start_line_reader_remote", address=url.split("//", 1)[-1])
        have = local_intake_install.installed()
        return (True, say("start_line_reader_done", version=have["version"])) if have else \
            (False, say("start_line_reader_open"))
    if sid == "key":
        if "ai_intake" not in on:
            return None
        from . import cli, moved_store
        try:
            if moved_store.in_database("S08"):
                from .cli import context
                has = context.key_stored()
            else:
                has = (config.paths().etc / cli.KEY_FILE).stat().st_size > 0
        except moved_store.Unreachable:
            return None                                 # not known, so the step is not shown
        except OSError:
            has = False
        return has, say("start_line_key_done" if has else "start_line_key_open")
    if sid in ("printer", "slots"):
        if not on & {"printers", "klipper"}:
            return None
        printers = _printers()
        if sid == "printer":
            return (True, say("start_line_printer_done", count=len(printers))) if printers else \
                (False, say("start_line_printer_open"))
        if not printers:
            return False, say("start_line_slots_no_printer")
        mapped = any(_slot_map_saved(p) for p in printers)
        return mapped, say("start_line_slots_done" if mapped else "start_line_slots_open")
    if sid == "phone":
        from . import cli
        if _phones():
            return True, say("start_line_phone_done")
        if (config.paths().etc / cli.WEB_PASSPHRASE).is_file():
            return True, say("start_line_phone_passphrase")
        return False, say("start_line_phone_open")
    if sid == "passphrase":
        if "web" not in on:
            return None
        from . import cli
        has = (config.paths().etc / cli.WEB_PASSPHRASE).is_file()
        return has, say("start_line_passphrase_done" if has else "start_line_passphrase_open")
    if sid == "pc":
        if "presets" not in on:
            return None
        from .profiles import builds
        has = builds.owner() is not None
        return has, say("start_line_pc_done" if has else "start_line_pc_open")
    if sid == "spool":
        has = _spools(cfg)
        if has is None:
            return False, catalogue_text("start_line_inventory_unknown", "The inventory did not answer.")
        return has, (catalogue_text("start_line_inventory_done", "The inventory has spools.") if has
                     else catalogue_text("start_line_inventory_open", "The inventory has no spools yet."))
    if sid == "backup":
        has = backup_done if backup_done is not None else _backup_made()
        return has, say("start_line_backup_done" if has else "start_line_backup_open")
    raise ValueError(sid)


def _backup_made(helper=None) -> bool:
    """Whether a backup other than one made before a restore exists. Who may read the backups folder (root) lists it;
    anyone else, as `spoolwarden status` without sudo runs as the Hub's service account, asks the root helper (D6),
    whose `backup_last` says only when the newest was made. `helper` stands in for the helper's client (a test)."""
    import os
    from . import backup
    folder = backup.backups_dir()
    if not folder.is_dir() or os.access(folder, os.R_OK | os.X_OK):
        return any(e.kind != "pre-restore" for e in backup.listing(folder))
    if helper is None:
        from .setup_page import HelperClient
        helper = HelperClient(timeout=10)
    try:
        r = helper({"op": "backup_last"})
    except Exception as e:  # noqa: BLE001 - the step is open when no one can tell
        log.warning("getting started: the root helper did not say when the last backup was made: %s", e)
        return False
    return bool(r.get("ok") and r.get("last"))


_ASKED: contextvars.ContextVar = contextvars.ContextVar("getting_started_asked", default=None)   # the answer of one `view`: the inventory is asked once


def _spools(cfg: dict) -> bool | None:
    """`_has_spools`, asked once inside one `view` (the spool step and the first run both need it)."""
    memo = _ASKED.get()
    if memo is None:
        return _has_spools(cfg)
    if "has" not in memo:
        memo["has"] = _has_spools(cfg)
    return memo["has"]


def first_run(cfg: dict) -> dict | None:
    """The empty-inventory first run (plan 5.1(5)): the ways to start, or None while the inventory holds a spool or
    cannot be asked. The console shows them as buttons, the command line as lines under the Next step. The sample data
    is named only where the demo can be switched on (`demo.MOUNTABLE`)."""
    from . import demo

    if _spools(cfg) is not False:
        return None
    options = [{"id": "add", "line": catalogue_text("first_run_add", "Add your first spool"), "target": "web:add",
                "command": "sudo {command} add"}]
    if demo.MOUNTABLE:
        options.append({"id": "sample", "line": catalogue_text("first_run_sample", "Try with sample data"),
                        "target": "#start/sample", "command": "sudo {command} demo start"})
    return {"options": options}


def view(cfg: dict | None = None, *, backup_done: bool | None = None) -> dict:
    """The object of `GET start`. Never raises. `backup_done`: whether a backup (other than one made before a restore)
    exists, as the root helper says; the Hub page's service gives it, since it cannot list the root-only backups folder.
    None (the command line): the folder is listed here when it can be read, else the root helper is asked."""
    cfg = cfg if cfg is not None else config.load()
    token = _ASKED.set({})
    try:
        return _view(cfg, backup_done)
    finally:
        _ASKED.reset(token)


def _view(cfg: dict, backup_done: bool | None) -> dict:
    fr = firstrun.load()
    steps = []
    for sid in STEP_IDS:
        try:
            got = _step(sid, cfg, fr, backup_done)
        except Exception as e:      # noqa: BLE001 - a step that cannot be read is open, the rest still shows
            log.warning("getting started step %s not read: %s", sid, e)
            got = (False, "")
        if got is not None:
            if not got[0] and sid in fr.done:
                got = (True, say("start_line_marked_done"))
            steps.append({"id": sid, "state": "done" if got[0] else "open", "line": got[1], "target": TARGETS[sid]})
    nxt = next((s for s in steps if s["state"] == "open"), None)
    if nxt:
        nxt["state"] = "next"
    done = sum(1 for s in steps if s["state"] == "done")
    try:
        first = first_run(cfg)
    except Exception as e:      # noqa: BLE001 - the three ways to start are a convenience, the steps still show
        log.warning("getting started first run not read: %s", e)
        first = None
    return {"show": fr.shows, "hidden": fr.hidden, "finished": fr.finished, "restore_offer": fr.shows and done == 0,
            "done": done, "total": len(steps), "steps": steps, "first_run": first}
