"""Configuration CLI commands: ``config``, ``config show``, ``config set``, ``config theme``."""
from __future__ import annotations

import copy
import json
import os
import shlex
import stat
import sys
from pathlib import Path

from .. import apply, config, library, locations_cli, menu_ui, modules, output, secret_input, security_limits, setting_keys, storage, storage_api
from ..spoolman import SpoolmanError
from . import common, config_security, context
from .common import GroupMissing, _Ended, _Sentence, _changes_word, _cli_text, _lower_first
from .config_items import _APPLY_KEYS, _GROUP_ITEMS, _GROUPS, _ITEMS, _Item, _has_readers
from .config_menu import _ConfigMenu
from .registry import ArgSpec, CommandSpec

_FILE_LIMIT = 1_000_000   # the most bytes `config set --file` reads
_KEY_ALIASES = {"backups.keep_days": "backup.keep_days"}
_SECRET_WHERE = {"apikey": "Label Reader", "passphrase": "Security"}  # the menu group that sets each secret
_OLD_STORAGE_KEYS = (
    "locations",
    "placement.pla_location",
    "placement.box_prefix",
    "placement.box_count",
    "placement.overflow",
    "placement.sealed_location",
)
_THEME_WORDS = {
    "console": "dense and technical; the default",
    "workbench": "calm cards",
    "palette": "colourful and roomy",
    "panes": "simple lists",
}


def _storage_menu(cfg: dict) -> None:
    """The Storage locations screen on its own, for the installer's first-run question."""
    session = _ConfigMenu(copy.deepcopy(cfg), menu_ui.NumberedUi(common._ask, secret_input.ask))
    session.embedded = True
    try:
        session.group("storage")
    except _Ended:
        pass
    if "storage" in session.staged:
        try:
            session.storage_editor().save_rows(session.staged["storage"])
        except (storage_api.StorageRefused, storage.StorageError, ValueError, SpoolmanError, OSError) as e:
            output.error(
                f"the storage locations were not saved: {locations_cli.reason(e).rstrip('.')}.",
                "change them later with: sudo spoolwarden locations",
            )


def cmd_config(sm_factory=None) -> int:
    """Interactive settings menu."""
    if not output.numbered() and not menu_ui._stdin_tty():
        output.error(
            "config is a menu, and there is no terminal to ask on.",
            "run it again with --numbered, giving the answers on standard input.",
        )
        return output.USAGE
    if not context._no_systemd() and hasattr(os, "geteuid") and os.geteuid() != 0:
        return output.need_sudo(context._sudo_command("sudo spoolwarden config"))
    session = None
    try:
        with menu_ui.open_ui(common._ask, secret_input.ask) as ui:
            session = _ConfigMenu(config.load(), ui)
            session.sm_factory = sm_factory
            try:
                rc = session.run()
            except _Ended:
                n = len(session.staged)
                if n:
                    session.final.append(f"Input ended: {_changes_word(n)} not saved.")
                rc = 5 if n else 0
    except KeyboardInterrupt:
        n = len(session.staged) if session else 0
        if n:
            output.out(f"Left without saving {_changes_word(n)}.")
        return output.INTERRUPTED
    for line in session.final:
        output.out(line)
    return rc


def _menu_items(cfg: dict) -> list[tuple[str, list[_Item]]]:
    on = modules.enabled(cfg)
    out = []
    for gid, title in _GROUPS:
        items = []
        for iid in _GROUP_ITEMS[gid]:
            if iid == "spoolman" and not ("server" in on and "spoolman" not in on):
                continue
            if not config_security.applies(_ITEMS[iid], on):
                continue
            if iid == "reader_only" and not _has_readers(cfg):
                continue
            if gid == "reader" and iid in ("apikey", "model", "reads") and "ai_intake" not in on:
                continue
            if gid == "reader" and iid in ("address", "tier") and "local_intake" not in on:
                continue
            if gid == "reader" and iid == "engine" and not ("ai_intake" in on and "local_intake" in on):
                continue
            items.append(_ITEMS[iid])
        if gid == "voice" and "station" not in on:
            continue
        if items:
            out.append((title, items))
    return out


def _storage_show_lines(rows: list, sm_factory) -> list[str]:
    try:
        view = storage_api.display_view((sm_factory or locations_cli.default_spoolman)())
    except (SpoolmanError, OSError, KeyError):
        view = storage_api.view(storage.current(), None)
    locations = view["locations"]
    item = {"label": "Locations", "key": None, "value": locations}
    refusal = view.get("counts_refusal")
    if refusal:
        item["counts_refusal"] = refusal
    rows.append(item)
    width = max(len(r["name"]) for r in locations)
    lines = []
    for row in locations:
        detail = locations_cli.row_line(row, locations, counts_refused=bool(refusal))
        lines.append(f"  {row['position']:>2}  {row['name']:<{width}}  {detail}")
    if refusal:
        lines += output.wrap(locations_cli.counts_problem(refusal), indent=2, first=2)
    return lines


def cmd_config_show(sm_factory=None) -> int:
    """Print every setting in the menu's order."""
    from ..setup_console import general_tab

    cfg = config.load()
    menu = _ConfigMenu(cfg, None)
    groups = _menu_items(cfg)
    label_width = max(len(it.label) for _, items in groups for it in items)
    doc, lines = {"values": dict(general_tab._view()["values"]), "secrets": {}, "groups": []}, []
    for title, items in groups:
        lines.append(output.paint(title, "bold", sys.stdout))
        rows = []
        for it in items:
            if it.kind == "storage":
                lines += _storage_show_lines(rows, sm_factory)
                continue
            if it.alert or it.voice:
                if it.voice and menu.voice_view() is None:
                    continue
                value = menu.stored(it)
                rows.append({"label": it.label, "key": None, "value": value})
                lines.append(f"  {it.label}{' ' * (label_width - len(it.label) + 2)}{menu.show(it, value)}")
                continue
            if it.security and it.kind != "secret":
                value = menu.stored(it)
                state = config_security.state(it, value, cfg)
                shown = menu.show(it, value) or "not set" if state == "ok" else config_security.words(state)
                if menu.printers_only(it):
                    shown = _cli_text("settings_security_public_printers_only")
                if it.key:
                    doc["values"].setdefault(it.key, value)
                rows.append({"label": it.label, "key": it.key, "value": value if state == "ok" else None, "state": state})
                gap = " " * (label_width - len(it.label) + 2)
                lines += output.wrap(f"{it.label}{gap}{shown}", indent=2 + label_width + 2, first=2)
                continue
            if it.kind == "secret":
                is_set = menu.is_set(it)
                doc["secrets"][it.key] = {"set": is_set}
                shown = "set" if is_set else "not set"
            else:
                if it.id in ("printer_edits", "reader_only"):
                    doc["values"][it.key] = menu.stored(it)       # as the policy reads it: absent is on
                value = doc["values"].setdefault(it.key, menu.stored(it))
                text = value
                if it.id == "keep" and value is None:
                    from .. import intake_history
                    text = intake_history.keep(cfg)
                shown = (menu.show(it, text).split(" (")[0] if it.kind == "choice" else menu.show(it, text)) or "not set"
            rows.append({"label": it.label, "key": it.key, "value": {"set": is_set} if it.kind == "secret" else value})
            gap = " " * (label_width - len(it.label) + 2)
            lines += output.wrap(f"{it.label}{gap}{shown}", indent=2 + label_width + 2, first=2)
        doc["groups"].append({"group": title, "items": rows})
    output.emit(doc)
    output.out_lines(lines)
    return 0


def _set_keys() -> list[str]:
    menu = [
        it.key
        for it in _ITEMS.values()
        if it.kind not in ("secret", "storage") and not it.alert and not it.voice and it.id != "spoolman"
        and it.key and it.key not in setting_keys.KEYS     # no key: no `config set`; the others are listed once, below
    ]
    return menu + list(setting_keys.KEYS) + [_KEEP_DAYS_KEY]


def _config_set_value(it: _Item, raw: str):
    session = _ConfigMenu({}, None)
    if it.kind == "choice":
        word = raw.strip().lower()
        by_name = {words.split(" (")[0].split(":")[0].lower(): value for value, words in it.choices}
        value = word if word in dict(it.choices) else by_name.get(word)
        if value is None:
            names = ", ".join(dict(it.choices))       # the typed value is not printed back: it may be a file's content
            raise _Sentence(f"that is not a choice for {_lower_first(it.label)}; choose one of: {names}.")
        return value
    if it.kind == "bool":
        word = raw.strip().lower()
        if word in ("on", "true", "yes", "1"):
            return True
        if word in ("off", "false", "no", "0"):
            return False
        raise _Sentence(f"the {_lower_first(it.label)} is on or off.")
    return session.check(it, raw)


def _refresh_station_policy(cfg: dict) -> bool:
    try:
        apply.refresh_station(cfg)
    except (apply.ApplyError, modules.ModuleError) as e:
        output.error(f"the saved Weigh Station policy could not be applied ({e}).", cmd="sudo spoolwarden features apply")
        return False
    return True


def _key_names() -> str:
    return ", ".join("backups.keep_days" if k == "backup.keep_days" else k for k in _set_keys())


def _refuse_key(key: str) -> tuple[_Item | None, int]:
    """(the menu's item of `key`, 0); (None, the exit code) after saying why `key` is not one `config` takes."""
    if key in _OLD_STORAGE_KEYS:
        output.error("storage locations are a list now.", "spoolwarden locations")
        return None, output.USAGE
    if key in setting_keys.OTHER_WAYS:
        way = setting_keys.OTHER_WAYS[key]
        if way.startswith("sudo "):
            output.error(f"{key} is not changed with config set.", "to change it, run:", cmd=way)
        else:
            output.error(f"{key} is not changed with config set.", f"change it on {way}.")
        return None, output.USAGE
    item = next((it for it in _ITEMS.values() if it.key == key), None)
    if item is not None and item.kind == "secret":
        what = item.label if item.id == "apikey" else _lower_first(item.label)
        output.error(f"the {what} is a secret.", f"sudo spoolwarden config, {_SECRET_WHERE[item.id]}.")
        return None, output.USAGE
    if (item is not None and item.id == "spoolman") or key == "spoolman_url":
        output.error("the inventory is built into the Hub, so it has no address to set.",
                     "to bring in the inventory of another machine, run:", cmd="sudo spoolwarden inventory import --from-url URL --yes")
        return None, output.USAGE
    if item is None:
        output.error(f'there is no setting called "{key}".', f"the keys are {_key_names()}.")
        return None, output.USAGE
    return item, 0


def _root_needed(words: list[str]) -> int:
    """0 to go on; else the exit code after saying how to run `config set` again as root."""
    if context._no_systemd() or context._is_root():
        return 0
    return output.need_sudo(context._sudo_command("sudo spoolwarden config set " + shlex.join(words)))


def _changed_event(key: str) -> None:
    """The settings.changed event: who changed which key, never the value."""
    from .. import event_sink
    from .enterprise_ops import _cli_enterprise_actor
    event_sink.emit_stored("settings.changed", "hub", {"group": key.split(".")[0], "names": key},
                           actor=_cli_enterprise_actor())


def _load_error(cfg: dict) -> str | None:
    """What loading `cfg` would refuse, or None."""
    try:
        modules.validate(cfg)
    except modules.ModuleError as e:
        return str(e)
    return None


def _not_saved(e: Exception, key: str) -> None:
    """Say what a failed save left behind: nothing, or, after a commit with no answer, something unknown."""
    from ..enterprise.store.errors import CommitUnknown
    if isinstance(e, CommitUnknown):
        output.error("the database did not confirm the change, so it may or may not be saved.",
                     "check it with:", cmd="spoolwarden config " + ("theme" if key == "appearance.theme" else f"get {key}"))
    else:
        output.error(f"nothing was saved: {str(e).rstrip('.')}.")


def _set_database_key(key: str, raw: str) -> int:
    """Change a key of `setting_keys.KEYS`: checked as the code that loads it reads it, and as `modules.validate`."""
    from ..enterprise.store.errors import StoreError
    spec = setting_keys.KEYS[key]
    try:
        value = setting_keys.parse(key, raw)
        with config.editing():
            cfg = config.load()
            if value is not None:
                spec.check(value, cfg)
            default = setting_keys.value_of(config.DEFAULTS, key)
            if setting_keys.value_of(cfg, key) == (default if value is None else value):
                output.emit({"ok": True, "key": key, "changed": False})
                output.result(f"Unchanged: {key}.")
                return 0
            new = copy.deepcopy(cfg)
            setting_keys.put(new, key, value)
            err = _load_error(new)
            if err and err != _load_error(cfg):     # a problem the saved settings already have does not block
                output.error(f"nothing was saved: {err.rstrip('.')}.")
                return output.FAILED
            try:
                config.save(new)
            except (GroupMissing, ValueError, library.LibraryError, modules.ModuleError, OSError, StoreError) as e:
                _not_saved(e, key)
                return output.FAILED
    except setting_keys.Refused as e:
        output.error(f"nothing was saved: {key}: {e}")
        return output.USAGE
    except StoreError as e:                                  # reading the saved policy
        _not_saved(e, key)
        return output.FAILED
    except ValueError as e:
        output.error(f"nothing was saved: {key}: expected {str(e).rstrip('.')}.")
        return output.USAGE
    context._hub_audit(f"setting {key} changed")
    _changed_event(key)
    after = spec.off_after if value is False and spec.off_after else spec.after
    said = setting_keys.WARNING if (spec.warn and value not in (None, False)) or (
        spec.warn_off and value is False) else spec.off_warning if value is False else ""
    warning = {"warning": said} if said else {}
    output.emit({"ok": True, "key": key, "changed": True, "next": after, **warning})
    output.result(f"Saved: {key}. Read it back with: spoolwarden config get {key}")
    if warning:
        output.result(said)
    output.result(after)
    return 0


_KEEP_DAYS_KEY = "print_files.keep_days"  # Print Management's setting that lives in its database, not the settings.


def _print_files_ready() -> str | None:
    """Why the print file setting cannot be read or changed here, or None."""
    if "print_management" not in modules.enabled(config.load()):
        return "Print Management is not installed."
    return None


def _set_keep_days(raw: str) -> int:
    """How many days after their last use print files are removed; 0 keeps them for ever."""
    from ..enterprise import store
    from ..enterprise.store.errors import StoreError
    from ..enterprise.store.repos import production_retention
    from ..plugins.print_management import file_cleanup

    days = int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 5 else None
    if days is None or not file_cleanup.valid(days):
        output.error(f"nothing was saved: {_KEEP_DAYS_KEY}: expected {file_cleanup.LIMITS}, counted in days since "
                     "a file was last used.")
        return output.USAGE
    if why := _print_files_ready():
        output.error(f"nothing was saved: {why}")
        return output.FAILED
    try:
        with store.get("helper").write.helper() as tx:
            row = production_retention.read_as_helper(tx)
            before = row[0] if row else 0
            if days != before:
                production_retention.save_as_helper(tx, days)
    except StoreError as e:
        _not_saved(e, _KEEP_DAYS_KEY)
        return output.FAILED
    if days == before:
        output.emit({"ok": True, "key": _KEEP_DAYS_KEY, "changed": False})
        output.result(f"Unchanged: {_KEEP_DAYS_KEY}.")
        return 0
    context._hub_audit(f"setting {_KEEP_DAYS_KEY} changed")
    _changed_event(_KEEP_DAYS_KEY)
    after = ("Print files are kept for ever." if not days else
             f"Print files are removed {days} days after their last use, by the daily clean-up. A removed file "
             "cannot be brought back.")
    output.emit({"ok": True, "key": _KEEP_DAYS_KEY, "changed": True, "next": after})
    output.result(f"Saved: {_KEEP_DAYS_KEY}. Read it back with: spoolwarden config get {_KEEP_DAYS_KEY}")
    output.result(after)
    return 0


def cmd_config_set(key: str, raw: str | None, file: str | None = None) -> int:
    """Change one setting, checked as the menu checks it."""
    key = _KEY_ALIASES.get(key, key)
    if (raw is None) == (file is None):
        output.error("give the value or --file with it, one of the two.", "spoolwarden config set <key> <value>")
        return output.USAGE
    words = [key, raw] if file is None else [key, "--file", file]     # the command as typed, for the sudo line
    if file is not None:
        try:
            if not stat.S_ISREG(os.stat(file).st_mode):      # a pipe would never end
                output.error(f"nothing was saved: {file} is not a regular file.")
                return output.USAGE
            with open(file, "rb") as stream:
                data = stream.read(_FILE_LIMIT + 1)
            if len(data) > _FILE_LIMIT:
                output.error(f"nothing was saved: {file} is larger than 1 MB.")
                return output.USAGE
            raw = data.decode("utf-8-sig").replace("\r\n", "\n").strip()
        except (OSError, UnicodeError) as e:
            output.error(f"nothing was saved: {file} could not be read ({getattr(e, 'strerror', None) or 'not UTF-8 text'}).")
            return output.USAGE
    if key == _KEEP_DAYS_KEY:
        return _root_needed(words) or _set_keep_days(raw)
    if key in setting_keys.KEYS:
        return _root_needed(words) or _set_database_key(key, raw)
    if key == security_limits.PRINTER_CHANGES_KEY:
        return _root_needed(words) or _set_printer_changes(raw)
    item, rc = _refuse_key(key)
    if item is None:
        return rc
    if setting_keys.unstorable(raw):
        output.error(f"nothing was saved: {key}: expected text without control characters.")
        return output.USAGE
    if rc := _root_needed(words):
        return rc
    lock, held = config.editing(), [True]     # held from the read of the settings until they are saved

    def saved() -> None:
        if held:
            held.pop()
            lock.release()

    lock.acquire()
    try:
        return _set_menu_item(item, raw, saved)
    finally:
        saved()


def _set_printer_changes(raw: str) -> int:
    """`config set web.printer_changes`, the old name, taken for one release: on is printers only, off is both off."""
    key = security_limits.PRINTER_CHANGES_KEY
    try:
        on = _config_set_value(_ITEMS["changes"], raw)
    except (_Sentence, ValueError) as e:
        output.error(str(e))
        return output.USAGE
    from ..enterprise.store.errors import StoreError
    try:
        with config.editing():
            cfg = config.load()
            before = copy.deepcopy(cfg)
            security_limits.put_public_changes(cfg, key, on)
            config.save(cfg)
    except (GroupMissing, ValueError, library.LibraryError, OSError, StoreError) as e:
        _not_saved(e, key)
        return 1
    changed = security_limits.public_state(before) != security_limits.public_state(cfg)
    if changed:
        context._hub_audit(f"setting {key} changed")
        _changed_event(key)
    now = "on for printers only" if on else "off for printers, alerts and voice"
    output.result(f"Saved: changes from the public address are {now}; {key} is now {security_limits.PUBLIC_CHANGES_KEY}.")
    output.emit({"ok": True, "key": key, "changed": changed, "restarts": False, "applies": False})
    return 0


def _set_menu_item(item: _Item, raw: str, saved) -> int:
    """Change a setting the menu has too; `saved` releases the settings for the next change."""
    try:
        # `null` takes the public address back; a Feature that needs it refuses when the settings are checked.
        value = None if item.key == "web.public_url" and raw.strip() == "null" else _config_set_value(item, raw)
    except (_Sentence, ValueError) as e:
        output.error(str(e))
        return output.USAGE
    if item.id == "station" and "station" not in modules.enabled(config.load()):
        output.error('the "Weigh Station" Feature is off.',
                     "for a station on its own device, set its address in the web page under Settings > Network; to run "
                     "the station on this Hub, turn the Feature on:", cmd="sudo spoolwarden features on weigh-station")
        return output.FAILED
    session = _ConfigMenu(config.load(), None)
    shown = session.show(item, value).split(" (")[0] if item.kind == "choice" else session.show(item, value)
    sentence = f"Nightly backups are kept for {shown} days." if item.id == "days" else f"{item.label} is {shown}."
    station_policy = item.key in ("station.page_from", "station.allow")
    refresh_station = station_policy and "station" in modules.enabled(session.cfg) and not context._no_systemd()
    if value == session.stored(item) and not session.printers_only(item):
        saved()             # the apply may save too
        if refresh_station and not _refresh_station_policy(session.cfg):
            return output.FAILED
        if item.key == "inventory_reader_only":      # a rewrite that failed before is made now
            from ..helper import ops_storage
            from ..helper.protocol import Refused
            try:
                ops_storage._rewrite_listener_policy(session.cfg, value, value, item.key)
            except Refused as e:
                output.error(str(e))
                return output.FAILED
        output.emit({"ok": True, "key": item.key, "changed": False})
        output.result(f"Unchanged: {sentence}")
        return 0
    return _commit_config_set(session, item, value, sentence, station_policy=station_policy,
                              refresh_station=refresh_station, saved=saved)


def _commit_config_set(session: _ConfigMenu, item: _Item, value, sentence: str, *, station_policy: bool, refresh_station: bool,
                       saved=lambda: None) -> int:
    session.staged[item.id] = value
    new = copy.deepcopy(session.cfg)
    err = session.build(new)
    if not err and station_policy:
        err = context._plan_error(new)
    if err:
        output.error(f"nothing was saved: {err.rstrip('.')}.")
        return 1
    from ..enterprise.store.errors import StoreError
    try:
        config.save(new)
    except (GroupMissing, ValueError, library.LibraryError, OSError, StoreError) as e:
        _not_saved(e, item.key)
        return 1
    saved()                                 # before the apply and the restart, which may save too
    context._hub_audit(f"setting {item.key} changed")
    _changed_event(item.key)
    if item.key in ("inventory_printer_edits", "inventory_reader_only"):
        from ..helper import ops_storage
        from ..helper.protocol import Refused
        try:
            ops_storage._rewrite_listener_policy(new, session.cfg.get(item.key), bool(value), item.key)
        except Refused as e:
            output.error(str(e))
            return output.FAILED
    if refresh_station and not _refresh_station_policy(new):
        return output.FAILED
    output.result(f"Saved: {sentence}")
    if item.key in _APPLY_KEYS:
        rc = context._run_apply(pairing=False)
        if rc:
            return rc
    if item.restarts and not context._no_systemd():
        with output.wait("The Hub is restarting…", programs=True):
            ok = context._restart_service()
        if not ok:
            return output.FAILED
        output.result("The Hub is back.")
    output.emit({"ok": True, "key": item.key, "changed": True, "restarts": item.restarts, "applies": item.key in _APPLY_KEYS or refresh_station})
    return 0


def _get_keep_days() -> int:
    from ..enterprise.store.errors import StoreError
    from ..plugins.print_management import file_cleanup

    if why := _print_files_ready():
        output.error(why)
        return output.FAILED
    try:
        value = file_cleanup.current()["keep_days"]
    except StoreError:
        output.error(f"{_KEEP_DAYS_KEY} could not be read: the database does not answer.")
        return output.FAILED
    output.emit({"ok": True, "key": _KEEP_DAYS_KEY, "value": value})
    output.result(str(value))
    return 0


def cmd_config_get(key: str) -> int:
    """Print one setting's value as `config set` takes it: text as it is, anything else as JSON."""
    key = _KEY_ALIASES.get(key, key)
    if key == _KEEP_DAYS_KEY:
        return _get_keep_days()
    if key in (security_limits.PUBLIC_CHANGES_KEY, security_limits.PRINTER_CHANGES_KEY):
        cfg = config.load()
        value = (security_limits.public_changes(cfg) if key == security_limits.PUBLIC_CHANGES_KEY
                 else setting_keys.value_of(cfg, key))
    elif key in setting_keys.KEYS or key in setting_keys.READ_ONLY:
        value = setting_keys.value_of(config.load(), key)
    else:
        item, rc = _refuse_key(key)
        if item is None:
            return rc
        cfg = config.load()
        # a Security key reads as stored, not with the default the menu shows for it
        value = setting_keys.value_of(cfg, key) if item.security else _ConfigMenu(cfg, None).stored(item)
        if item.id == "keep" and value is None:
            from .. import intake_history
            value = intake_history.keep(cfg)
    output.emit({"ok": True, "key": key, "value": value})
    output.result(value if isinstance(value, str) else json.dumps(value))
    return 0


def cmd_config_theme(raw: str | None) -> int:
    """Show or set the theme for new devices."""
    line = lambda val: f"Theme for new devices: {val.capitalize()} ({_THEME_WORDS[val]})."
    if raw is None:
        value = config.look(config.load())
        output.emit({"theme": value})
        output.result(line(value))
        return 0
    value = raw.strip().lower()
    if value not in _THEME_WORDS:
        output.error(
            f'there is no theme called "{raw.strip()}".',
            "choose console, workbench, palette or panes. Light and dark are chosen on each device, in Settings > Appearance.",
        )
        return output.USAGE
    if not context._no_systemd() and not context._is_root():
        return output.need_sudo(context._sudo_command("sudo spoolwarden config theme " + shlex.join([value])))
    with config.editing():
        session = _ConfigMenu(config.load(), None)
        if value == config.look(session.cfg):
            output.emit({"ok": True, "key": "appearance.theme", "changed": False})
            output.result("Unchanged: " + line(value))
            return 0
        session.staged["theme"] = value
        new = copy.deepcopy(session.cfg)
        err = session.build(new)
        if err:
            output.error(f"nothing was saved: {err.rstrip('.')}.")
            return 1
        from ..enterprise.store.errors import StoreError
        try:
            config.save(new)
        except (GroupMissing, ValueError, library.LibraryError, OSError, StoreError) as e:
            _not_saved(e, "appearance.theme")
            return 1
    context._hub_audit("setting appearance.theme changed")
    _changed_event("appearance.theme")
    output.emit({"ok": True, "key": "appearance.theme", "changed": True, "restarts": False, "applies": False})
    output.result(line(value))
    output.result("Devices that already chose a theme keep theirs.")
    return 0


COMMANDS: tuple[CommandSpec, ...] = (
    CommandSpec(
        path=("config",),
        help="the settings menu; config get and config set read and change one setting",
        handler=lambda _a, sm_factory=None, **_kw: cmd_config(sm_factory),
    ),
    CommandSpec(
        path=("config", "show"),
        help="every setting in the menu's order; secrets as set or not set",
        handler=lambda _a, sm_factory=None, **_kw: cmd_config_show(sm_factory),
    ),
    CommandSpec(
        path=("config", "theme"),
        help="show or set the theme for new devices (setting it needs root)",
        args=(ArgSpec(("theme",), {"nargs": "?", "help": "console, workbench, palette or panes, in any case"}),),
        handler=lambda a, **_kw: cmd_config_theme(a.theme),
    ),
    CommandSpec(
        path=("config", "set"),
        help="change one setting, checked as the menu checks it (root)",
        args=(
            ArgSpec(("key",), {"help": "the setting's key, e.g. server_name"}),
            ArgSpec(("value",), {"nargs": "?", "help": "its new value; a list or an object as JSON; null takes an optional one back"}),
            ArgSpec(("--file",), {"help": "read the value from this file instead"}),
        ),
        requires_root=True,
        handler=lambda a, **_kw: cmd_config_set(a.key, a.value, a.file),
    ),
    CommandSpec(
        path=("config", "get"),
        help="one setting's value, as config set takes it",
        args=(ArgSpec(("key",), {"help": "the setting's key, e.g. slicer_printers"}),),
        handler=lambda a, **_kw: cmd_config_get(a.key),
    ),
)
