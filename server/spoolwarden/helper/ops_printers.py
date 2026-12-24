"""Printer station, USB tag reader, local-intake token, and Spoolman URL helper ops."""

from __future__ import annotations

import re
from urllib.parse import urlparse

from spoolwarden import config, modules
from spoolwarden.core.plugins import AccessRule, OpSpec

from . import _jobs
from .ops_system import _plan_error
from .protocol import Refused, _n_raw, _n_text, _text
from .tx import _emit_settings_changed


def station_url_error(value: str) -> str | None:
    """Why `value` is not a station address (http(s)://<host>[:port], nothing else), or None."""
    try:
        u = urlparse(value)
        u.port
    except ValueError:
        return "give the Weigh Station's address, e.g. http://station.local:5003"
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.query or u.fragment \
            or u.path not in ("", "/"):
        return "give the Weigh Station's address, e.g. http://station.local:5003"
    return None


def _spoolman_url(req: dict) -> dict:
    url = _text(req, "url", 300, word=True).rstrip("/")
    with config.editing():
        cfg = config.load()
        on = modules.enabled(cfg)
        if "server" not in on or "spoolman" in on:
            raise Refused(409, "this machine runs its own Spoolman: turn the Spoolman Feature off first")
        err = modules.check_setting("spoolman_url", url)
        if err:
            raise Refused(400, err, field="url")
        _jobs._not_applying()
        cfg["spoolman_url"] = url
        try:
            modules.validate(cfg)
        except modules.ModuleError as e:
            raise Refused(400, str(e)) from None
        err = _plan_error(cfg)
        if err:
            raise Refused(400, err)
        config.save(cfg)
    _emit_settings_changed(group="spoolman", names="spoolman_url")
    _jobs._start_apply(checked=True)
    return {}


def _station_pairing(req: dict) -> dict:
    from spoolwarden.station import server_api
    return {"state": server_api.pairing_state()}


def _local_intake_token_set(req: dict) -> dict:
    from spoolwarden import local_reader
    try:
        local_reader.write_token(_text(req, "token", 400, word=True))
    except ValueError as e:
        raise Refused(400, str(e)) from None
    _emit_settings_changed(group="label_reader", names="local_intake_token")
    return {}


def _local_intake_token_remove(req: dict) -> dict:
    from spoolwarden import local_reader
    removed = local_reader.remove_token()
    if removed:
        _emit_settings_changed(group="label_reader", names="local_intake_token")
    return {"removed": removed}


def _reader_usb(req: dict) -> dict:
    from spoolwarden import reader_flash, reader_setup
    ssid, password = req.get("ssid"), req.get("pass")
    if not isinstance(ssid, str) or not isinstance(password, str):
        raise Refused(400, "the Wi-Fi name and password are needed")
    buzzer = req.get("buzzer", "high")
    if buzzer not in ("high", "low"):
        raise Refused(400, "buzzer must be high or low")
    name = req.get("name") or "printer-station"
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9 _.-]{1,64}", name):
        raise Refused(400, "the name may hold letters, digits, space . _ - (at most 64)")
    printer = req.get("printer") or ""
    try:
        if not isinstance(printer, str):
            raise reader_setup.SetupError(reader_setup.UNKNOWN_PRINTER)
        reader_setup.check_printer(printer)
        reader_setup.secrets_h(ssid, password, "https://x/reader", "x" * 43, reader_setup.PLACEHOLDER_KEY)
    except reader_setup.SetupError as e:
        raise Refused(400, str(e)) from None
    if reader_flash.bundled_image() is None:
        raise Refused(409, "this Hub has no Tag Reader firmware bundled; update Spoolwarden")
    try:
        reader_setup.reader_base(config.load())
    except reader_setup.SetupError as e:
        raise Refused(409, str(e)) from None
    ports = [r.port for r in reader_setup.find_readers()]
    port = req.get("port")
    if port is not None and port not in ports:
        raise Refused(409, "that board is no longer plugged in; look again")
    if port is None and not ports:
        raise Refused(409, "no ESP32 board on this Hub's USB: plug the Tag Reader in with a data cable")
    if port is None and len(ports) > 1:
        raise Refused(409, "there are several ESP32 boards on this Hub's USB: pick one")
    _jobs._not_applying()
    try:
        reader_flash.write_pending({"ssid": ssid, "pass": password, "buzzer": buzzer, "port": port or ports[0],
                                    "name": name, "printer": printer})
        _jobs._start_job("reader_setup", checked=True)
    except BaseException:
        reader_flash.drop_pending()
        raise
    return {"name": "reader_setup"}


def _klipper_listener(req: dict) -> dict:
    """Admit (`add`: also a moved or scanned-in printer) or follow the removal of (`remove`) ONE registered Klipper printer in
    the Klipper compatibility listener. The caller has passed `_access` (the setup code, a trusted computer or an Enterprise
    session with printers.manage). It takes the printer's id only: the address is never the caller's. This process has no
    network and no write to the system folders, so it only queues the change and starts the existing `klipper_compat`
    job unit, which looks the printer's name up, applies the private-network rule and writes the policy; changes queued
    within its settle time are one policy write and one restart. A printer that cannot be admitted is a note in the job's
    log, not an error."""
    from spoolwarden import inventory_migration as mig
    from spoolwarden import moonraker_takeover as takeover
    from spoolwarden.bridge import registry

    change, pid = req.get("change"), req.get("id")
    if change not in ("add", "remove"):
        raise Refused(400, "the change is add or remove", field="change")
    if not isinstance(pid, str) or not pid:
        raise Refused(400, "give the id of the printer", field="id")
    if not registry.SERIAL.fullmatch(pid):     # the registry's own id rule: the id becomes a line of the follow queue
        raise Refused(400, "that is not a printer id", field="id")
    cfg = config.load()
    if cfg.get("inventory_backend") != "native":
        return {"notes": []}
    if cfg.get("native_moonraker") is None:        # the listener is off: nothing to change, a new printer gets the offer
        return {"notes": takeover.follow_printer(cfg, pid, added=change == "add")}
    if change == "add" and not any(k == pid and p.family == "klipper" for k, p in registry.peek().items()):
        raise Refused(404, "That is not a registered Klipper printer.", field="id")
    running = _jobs._not_applying_but("klipper_compat")
    try:
        mig.queue_follow(pid, change)
    except mig.MigrationError as exc:       # the queue is full: nothing was written
        raise Refused(409, str(exc)) from None
    _jobs._start_job("klipper_compat", checked=True, running=running)
    _jobs._kick_later("klipper_compat", mig.follow_queue_path())     # the job may be ending: started again if the queue is still there
    return {"notes": [takeover.FOLLOWING_NOTE if change == "add" else takeover.UNFOLLOWING_NOTE]}


_STN_RULE = AccessRule(min_role="devices.stations", allow_local_setup=True, step_up=True, allow_setup_code=True)
_DEV_RULE = AccessRule(min_role="devices.paired", allow_local_setup=True, step_up=True, allow_setup_code=True)
_PRN_RULE = AccessRule(min_role="printers.manage", allow_local_setup=True, step_up=False, allow_setup_code=True)    # who may register a printer: the setup code, a trusted computer or an Enterprise session
_SET_RULE = AccessRule(min_role="system.settings", allow_local_setup=True, step_up=False, allow_setup_code=True)

OP_SPECS: tuple[OpSpec, ...] = (
    OpSpec("spoolman_url", {"url": _n_raw(300)}, _SET_RULE, _spoolman_url, "settings.changed"),
    OpSpec("station_pairing", {}, _STN_RULE, _station_pairing),
    OpSpec("reader_usb", {"ssid": _n_raw(64), "pass": _n_raw(128), "buzzer": _n_text(8), "port": _n_raw(256),
                          "name": _n_raw(64), "printer": _n_raw(200)}, _STN_RULE, _reader_usb),
    OpSpec("klipper_listener", {"id": _n_text(64), "change": _n_text(8)}, _PRN_RULE, _klipper_listener),
    OpSpec("local_intake_token_set", {"token": _n_raw(400)}, _DEV_RULE, _local_intake_token_set, "settings.changed"),
    OpSpec("local_intake_token_remove", {}, _DEV_RULE, _local_intake_token_remove, "settings.changed"),
)
