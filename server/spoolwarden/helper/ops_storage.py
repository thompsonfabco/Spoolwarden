"""General Hub configuration and setting helper ops (`setting`, `general`, `general_group`)."""

from __future__ import annotations

import ipaddress
import re

from spoolwarden import config, hostaddr, lan, logging_cfg, modules
from spoolwarden.setting_changes import setting_changes
from spoolwarden.core.plugins import AccessRule, OpSpec

from . import _jobs
from .ops_printers import station_url_error
from .ops_system import _HOSTNAME, _plan_error, _restart_kit, _restart_web
from .protocol import Refused, _n_flag, _n_obj, _n_raw, _n_text, _n_value, _text
from .tx import _emit_settings_changed, _is_enterprise_request

SETTINGS = ("web.public_url", "station.url")
SHARE_KEY = "label_reader.share_corrections"


def _one_line(value, limit: int, *, keep_spaces: bool = False):
    if not isinstance(value, str):
        raise ValueError("must be text")
    text = value if keep_spaces else value.strip()
    if not text.strip() or len(text) > limit or not text.isprintable():
        raise ValueError(f"must be one line of at most {limit} characters")
    return text


def _whole(value, low: int, high: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise ValueError(f"must be a whole number from {low} to {high}")
    return value


def _idle_days(value) -> int:
    if type(value) is int and value == 0:
        return value
    try:
        return _whole(value, 7, 730)
    except ValueError:
        raise ValueError("must be 0 (off) or a whole number from 7 to 730") from None


def _model(value) -> str:
    text = _one_line(value, 100)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*", text):
        raise ValueError("must be a model name, with no spaces")
    return text


def _hosts(value) -> list[str]:
    if isinstance(value, str):
        value = [v for v in re.split(r"[\s,]+", value) if v]
    if not isinstance(value, list) or len(value) > 20:
        raise ValueError("must be at most 20 names")
    out = []
    for v in value:
        name = v.strip().lower().rstrip(".") if isinstance(v, str) else ""
        if not _HOSTNAME.fullmatch(name) or name.replace(".", "").isdigit():
            raise ValueError(f"{v!r} is not a DNS name")
        if name not in out:
            out.append(name)
    return out


def _cidrs(value, *, allow_empty: bool) -> list[str] | None:
    if value is None:
        if allow_empty:
            return None
        raise ValueError("must have at least one CIDR range")
    if isinstance(value, str):
        value = [v for v in re.split(r"[\s,]+", value) if v]
    if not isinstance(value, list):
        raise ValueError("must be a list of CIDR ranges")
    if not value:
        if allow_empty:
            return None
        raise ValueError("must have at least one CIDR range")
    if len(value) > 32:
        raise ValueError("must be at most 32 CIDR ranges")
    out: list[str] = []
    for v in value:
        raw = v.strip() if isinstance(v, str) else ""
        if not raw:
            raise ValueError(f"{v!r} is not a CIDR range")
        try:
            net = ipaddress.ip_network(raw, strict=False)
        except ValueError:
            raise ValueError(f"{v!r} is not a CIDR range") from None
        if net.prefixlen == 0:
            raise ValueError(f"{v!r} is too broad (prefix length 0 is not allowed)")
        text = str(net)
        if text not in out:
            out.append(text)
    return out


def _bool(value) -> bool:
    if not isinstance(value, bool):
        raise ValueError("must be true or false")
    return value


def _reader(value) -> str:
    from spoolwarden import intake
    if value not in intake.READER_CHOICES:
        raise ValueError("must be one of: " + ", ".join(intake.READER_CHOICES))
    return value


def _reader_url(value) -> str:
    from spoolwarden import local_reader
    text = _one_line(value, 200)
    err = local_reader.check_url(text)
    if err:
        raise ValueError(f"is not usable: {err}")
    return text.rstrip("/")


def _reader_tier(value) -> str:
    from spoolwarden import local_reader
    if value not in local_reader.TIERS:
        raise ValueError("must be one of: " + ", ".join(local_reader.TIERS))
    return value


def _look(value) -> str:
    if value not in config.LOOKS:
        raise ValueError("must be one of: " + ", ".join(config.LOOKS))
    return value


def _tts(value) -> str:
    if value not in ("auto", "espeak"):
        raise ValueError("must be auto or espeak")
    return value


def _voice(value):
    """A Piper voice the Hub knows (station/voice.py VOICES), or None for the default voice."""
    from spoolwarden.station import voice
    if value is None:
        return None
    if not isinstance(value, str) or value not in voice.VOICES:
        raise ValueError("must be one of: " + ", ".join(voice.VOICES))
    return value


def _log_level(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("invalid log level")
    level = logging_cfg.normalize(value)
    if level is None:
        raise ValueError("invalid log level")
    return level


def _code_tries(value) -> int:
    from spoolwarden import security_limits as limits
    if not limits.code_tries_ok(value):
        raise ValueError(f"must be 0, or a whole number from {limits.CODE_TRIES_MIN} to {limits.CODE_TRIES_MAX}")
    return value


def _trusted_days(value) -> int:
    from spoolwarden import security_limits as limits
    return _whole(value, limits.TRUSTED_DAYS_MIN, limits.TRUSTED_DAYS_MAX)


def _login_tries(value) -> int:
    from spoolwarden import security_limits as limits
    if not limits.login_tries_ok(value):
        raise ValueError(f"must be 0, or a whole number from {limits.LOGIN_TRIES_MIN} to {limits.LOGIN_TRIES_MAX}")
    return value


def _connector_days(value) -> int:
    from spoolwarden import security_limits as limits
    return _whole(value, limits.CONNECTOR_DAYS_MIN, limits.CONNECTOR_DAYS_MAX)


def _schedule(value) -> str:
    from spoolwarden import updates
    if not isinstance(value, str) or value not in updates.SCHEDULES:
        raise ValueError("must be one of: " + ", ".join(updates.SCHEDULES))
    return value


GENERAL = {
    "server_name": (lambda v: _one_line(v, 100), None),
    "model": (_model, "restart"),
    "reads_per_day": (lambda v: _whole(v, 1, 100000), "restart"),
    "intake.history_keep": (lambda v: _whole(v, 0, 500), None),
    "station.tts": (_tts, "apply"),
    "station.voice": (_voice, "apply"),
    "appearance.theme": (_look, None),
    "setup.hosts": (_hosts, None),
    "web.public_changes": (_bool, None),         # writes both public flags (security_limits.put_public_changes)
    "web.printer_changes": (_bool, None),        # the old name: on = printers only, off = both off
    "web.lan": (lambda v: _cidrs(v, allow_empty=False), "apply"),
    "security.private_only": (_bool, "apply"),   # the apply writes or removes the Hub's any-address drop-in
    "security.mdns": (_bool, "apply"),           # the apply writes or removes the network advert
    "intake.reader": (_reader, None),
    "local_intake.url": (_reader_url, None),
    "local_intake.tier": (_reader_tier, None),
    "label_reader.share_corrections": (_bool, None),
    "log_level": (_log_level, None),
    "inventory_printer_edits": (_bool, None),    # D7: spool edits from printer web pages (the listener reads it from its policy file)
    "inventory_reader_only": (_bool, None),      # tag readers only look up (the listener reads it from its policy file)
    "web.push": (_bool, "restart_web"),          # the web unit reads it when it starts
    "updates.schedule": (_schedule, None),       # read at each timer run
    "security.require_code": (_bool, None),      # read at each request; counts while Enterprise is off
    "security.code_tries": (_code_tries, None),  # read at each try
    "trusted.days": (_trusted_days, None),       # read at each use of a trusted computer
    "security.passphrase_required": (_bool, None),       # read by the web unit at each sign-in
    "security.login_tries": (_login_tries, None),        # read at each sign-in
    "security.connector_days": (_connector_days, None),  # read at each token
    "security.device_idle_days": (_idle_days, None),     # read at each 5-minute round of the Hub
}


PRINTER_EDITS_KEY = "inventory_printer_edits"     # the D7 switch: its saved value reaches the listener through the policy file


READER_ONLY_KEY = "inventory_reader_only"     # tag readers only look up: reaches the listener as the D7 switch does


def _policy_differs(cfg: dict) -> bool:
    """True when the native listener is set up and its policy file does not say what the saved switches say. Compared
    with the file, not with the value before the save: a save repeated after one whose rewrite did not happen (the
    first answered 500) must still rewrite it."""
    from spoolwarden import moonraker_takeover as takeover
    if takeover.for_config(cfg) is None:
        return False
    return (takeover.read_printer_edits(takeover.POLICY) != takeover.printer_edits(cfg)
            or takeover.reader_switch_differs(cfg))


def _rewrite_listener_policy(cfg: dict, before, now: bool, key: str = PRINTER_EDITS_KEY) -> None:
    """After the switch `key` changes on the command line (root), run the action that rewrites the listener's policy file;
    nothing when the effective value did not change or the native listener is not set up. The page's helper cannot
    write that file (it is outside its unit's writable folders): it starts the apply job instead (`_policy_differs`)."""
    from spoolwarden import apply, moonraker_takeover as takeover
    read = takeover.reader_only if key == READER_ONLY_KEY else takeover.printer_edits
    if read({} if before is None else {key: before}) == read({key: now}):
        # a reader switch saved again after a rewrite that failed still has to reach the file
        if not (key == READER_ONLY_KEY and takeover.reader_switch_differs(cfg)):
            return
    action = takeover.printer_edits_action(cfg)
    if action is None:
        return
    try:
        apply.execute([action])
    except Exception as e:      # noqa: BLE001 - the setting is saved; say that the listener did not take it
        raise Refused(500, f"the setting was saved, but the listener's policy was not rewritten: {e}") from None


_PUBLIC_KEYS = ("web.public_changes", "web.printer_changes")   # one choice stored as two flags


def general_value(cfg: dict, key: str):
    if key == "web.public_changes":
        from spoolwarden import security_limits
        return security_limits.public_changes(cfg)
    cur = cfg
    for part in key.split("."):
        cur = cur.get(part) if isinstance(cur, dict) else None
    return cur


def _open_refusal(cfg: dict, value) -> str | None:
    if value is False and hostaddr.enterprise_holds(cfg):
        return "cannot be turned off while Enterprise is on"
    return None


def _share_refusal(cfg: dict, value) -> str | None:
    from spoolwarden import share_corrections
    return share_corrections.refusal(cfg) if value is True else None


def _require_code_refusal(key: str, value) -> str | None:
    """With Enterprise on the page does not turn the setup code off: the policy decides, and a value saved now would
    count once Enterprise is removed."""
    if key == "security.require_code" and value is False and _is_enterprise_request():
        return "is set by Enterprise policy"
    return None


LOOPBACK_CLIENT = "loopback"   # what the setup page names the client when the request came from a loopback address


def _lan_lockout_refusal(req: dict, new_lan: list[str]) -> str | None:
    client = req.get("client")
    if not isinstance(client, str) or not client.strip():
        return None
    if client.strip().lower() == LOOPBACK_CLIENT:    # a loopback browser is always home: no list can shut it out
        return None
    if not lan.is_lan(client.strip(), lan.parse_lan(new_lan)):
        return "would lock out your current address"
    return None


def _set_nested(cfg: dict, key: str, value) -> None:
    if key in _PUBLIC_KEYS:
        from spoolwarden import security_limits
        security_limits.put_public_changes(cfg, key, value)
        return
    parts = key.split(".")
    cur = cfg
    for part in parts[:-1]:
        if not isinstance(cur.get(part), dict):
            cur[part] = {}
        cur = cur[part]
    cur[parts[-1]] = value


def _setting(req: dict) -> dict:
    key = req.get("key")
    if key not in SETTINGS:
        raise Refused(400, "key must be one of: " + ", ".join(SETTINGS), field="key")
    value = _text(req, "value", 300, word=True, blank=True)
    if value:
        err = modules.check_setting(key, value) if key == "web.public_url" else station_url_error(value)
        if err:
            raise Refused(400, err, field="value")
    _jobs._not_applying()
    with config.editing():
        cfg = config.load()
        modules.set_setting(cfg, key, value.rstrip("/") if key == "station.url" and value else (value or None))
        try:
            modules.validate(cfg)
        except modules.ModuleError as e:
            raise Refused(400, str(e)) from None
        err = _plan_error(cfg)
        if err:
            raise Refused(400, err)
        config.save(cfg)
    _emit_settings_changed(group=key.split(".")[0], names=key)
    _jobs._start_apply(checked=True)
    return {}


def _general(req: dict) -> dict:
    key = req.get("key")
    if not isinstance(key, str) or key not in GENERAL:
        raise Refused(400, "key must be one of: " + ", ".join(GENERAL), field="key")
    check, then = GENERAL[key]
    try:
        value = check(req.get("value"))
    except ValueError as e:
        raise Refused(400, f"{key} {e}", field="value") from None
    _jobs._not_applying()
    with config.editing():
        cfg = config.load()
        if key == SHARE_KEY and (why := _share_refusal(cfg, value)):
            raise Refused(400, f"{key} {why}", field="value")
        if key == "web.lan" and (why := _lan_lockout_refusal(req, value)):
            raise Refused(400, f"{key} {why}", field="value")
        if why := _require_code_refusal(key, value):
            raise Refused(400, f"{key} {why}", field="value")
        if key == "security.private_only" and (why := _open_refusal(cfg, value)):
            raise Refused(400, f"{key} {why}", field="value")
        audited = _PUBLIC_KEYS if key in _PUBLIC_KEYS else (key,)
        before = {k: general_value(cfg, k) for k in audited}
        _set_nested(cfg, key, value)
        after = {k: general_value(cfg, k) for k in audited}
        if key in (PRINTER_EDITS_KEY, READER_ONLY_KEY) and _policy_differs(cfg):
            then = "apply"          # the apply job rewrites the listener's policy file as root
        if then == "apply" and (err := _plan_error(cfg)):
            raise Refused(400, err)
        if req.get("dry_run") is True:
            return {"key": key, "dry_run": True}
        config.save(cfg)
    _emit_settings_changed(group="general", names=key, **setting_changes(before, after))
    if then == "apply":
        _jobs._start_apply(checked=True)
    elif then == "restart":
        _restart_kit()
    elif then == "restart_web":
        _restart_web()
    out = {"key": key, "restarts": then == "restart", "applies": then == "apply"}
    if key == SHARE_KEY and (before[key] is True) != value:
        _jobs._start_job("local_intake_share", checked=True)
        out["jobs"] = ["local_intake_share"]
    return out


def _general_group(req: dict) -> dict:
    values = req.get("values")
    if not isinstance(values, dict) or not values:
        raise Refused(400, "values must hold at least one setting", field="values")
    errors, checked = {}, {}
    for key, raw in values.items():
        if not isinstance(key, str) or key not in GENERAL:
            errors[str(key)[:100]] = "not a setting this page may change"
            continue
        try:
            checked[key] = GENERAL[key][0](raw)
        except ValueError as e:
            errors[key] = f"{key} {e}"
    if all(key in checked for key in _PUBLIC_KEYS):     # one choice under two names: the order would decide it
        errors["web.printer_changes"] = "web.printer_changes cannot be saved together with web.public_changes"
    if errors:
        raise Refused(400, "nothing was changed: " + "; ".join(errors.values()), errors=errors)
    _jobs._not_applying()
    with config.editing():
        cfg = config.load()
        share = SHARE_KEY in checked and (general_value(cfg, SHARE_KEY) is True) != checked[SHARE_KEY]
        if why := _share_refusal(cfg, checked.get(SHARE_KEY)):
            errors = {SHARE_KEY: f"{SHARE_KEY} {why}"}
            raise Refused(400, f"nothing was changed: {errors[SHARE_KEY]}", errors=errors)
        if "web.lan" in checked and (why := _lan_lockout_refusal(req, checked["web.lan"])):
            errors = {"web.lan": f"web.lan {why}"}
            raise Refused(400, f"nothing was changed: {errors['web.lan']}", errors=errors)
        if why := _require_code_refusal("security.require_code", checked.get("security.require_code")):
            errors = {"security.require_code": f"security.require_code {why}"}
            raise Refused(400, f"nothing was changed: {errors['security.require_code']}", errors=errors)
        if why := _open_refusal(cfg, checked.get("security.private_only")):
            errors = {"security.private_only": f"security.private_only {why}"}
            raise Refused(400, f"nothing was changed: {errors['security.private_only']}", errors=errors)
        audited = set(checked) | (set(_PUBLIC_KEYS) if set(checked) & set(_PUBLIC_KEYS) else set())
        before = {key: general_value(cfg, key) for key in audited}
        for key, value in checked.items():
            _set_nested(cfg, key, value)
        after = {key: general_value(cfg, key) for key in audited}
        applies = any(GENERAL[k][1] == "apply" for k in checked)
        if (PRINTER_EDITS_KEY in checked or READER_ONLY_KEY in checked) and _policy_differs(cfg):
            applies = True          # the apply job rewrites the listener's policy file as root
        restarts = any(GENERAL[k][1] == "restart" for k in checked)
        if applies and (err := _plan_error(cfg)):
            raise Refused(400, f"nothing was changed: {err}")
        if req.get("dry_run") is True:
            return {"keys": list(checked), "dry_run": True}
        config.save(cfg)
    _emit_settings_changed(group="general", names=",".join(sorted(checked)), **setting_changes(before, after))
    if applies:
        _jobs._start_apply(checked=True)
    if restarts:
        _restart_kit()
    if any(GENERAL[k][1] == "restart_web" and before[k] != value for k, value in checked.items()):
        _restart_web()
    out = {"keys": list(checked), "restarts": restarts, "applies": applies}
    if share:
        _jobs._start_job("local_intake_share", checked=True)
        out["jobs"] = ["local_intake_share"]
    return out


_SET_RULE = AccessRule(min_role="system.settings", allow_local_setup=True, step_up=False, allow_setup_code=True)

OP_SPECS: tuple[OpSpec, ...] = (
    OpSpec("setting", {"key": _n_text(64), "value": _n_raw(300)}, _SET_RULE, _setting, "settings.changed"),
    OpSpec("general", {"key": _n_text(100), "value": _n_value, "dry_run": _n_flag}, _SET_RULE, _general, "settings.changed"),
    OpSpec("general_group", {"values": _n_obj, "dry_run": _n_flag}, _SET_RULE, _general_group, "settings.changed"),
)
