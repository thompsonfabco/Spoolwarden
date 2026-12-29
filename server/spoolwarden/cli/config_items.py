"""Configuration item definitions, group metadata, and validation helpers."""
from __future__ import annotations

from .. import alerts, alerts_api, apply, security_limits, security_view, voice_cli
from .common import _cli_text

_THEMES = (
    ("console", "Console (dense and technical)"),
    ("workbench", "Workbench (calm cards)"),
    ("palette", "Palette (colourful and roomy)"),
    ("panes", "Panes (simple lists)"),
)
_ENGINES = (
    ("auto", "Automatic: On this Hub first, Cloud (Claude) when it is unsure or fails"),
    ("local-then-cloud", "On this Hub, then Cloud (Claude)"),
    ("cloud-then-local", "Cloud (Claude), then On this Hub"),
    ("cloud", "Cloud (Claude) only"),
    ("local", "On this Hub only"),
)
_TIERS = (("auto", "Automatic"), ("cpu", "Processor (CPU)"), ("gpu", "Graphics card (GPU)"))
_VOICES = (("auto", "Piper (natural; a 60-80 MB download)"), ("espeak", "espeak-ng (robotic; no download)"))
FEATURES_ROW = 12
_APPLY_KEYS = ("station.tts", "web.public_url", "station.url", "spoolman_url", "web.lan")  # keys whose save runs the apply step


class _Item:
    """One setting of the menu: its label, the kind of answer and the key ``config set`` knows it by."""

    def __init__(
        self,
        id,
        label,
        kind,
        key,
        *,
        choices=(),
        sep="",
        low=0,
        high=0,
        words="",
        restarts=False,
        keep_spaces=False,
        alert="",
        voice="",
        security="",
    ):
        self.id, self.label, self.kind, self.key = id, label, kind, key
        self.choices, self.sep, self.low, self.high, self.words = choices, sep, low, high, words
        self.restarts, self.keep_spaces = restarts, keep_spaces
        self.alert = alert
        self.voice = voice
        self.security = security    # the id of its row in security_table.xml, for an item of the Security group


def _security(id, row, kind, key, **more) -> _Item:
    """An item of the Security group, labelled as its row of the table."""
    return _Item(id, _cli_text(security_view.row(row)["label"]), kind, key, security=row, **more)


_SCHEDULES = tuple((v, _cli_text("settings_security_update_schedule_" + v))     # the choices of the update check
                   for v in security_view.row("update_schedule")["choices"].split(","))


_ITEMS = {  # every setting of the menu, by id
    i.id: i
    for i in (
        _Item("theme", "Theme for new devices", "choice", "appearance.theme", choices=_THEMES),
        _Item("name", "Display name", "text", "server_name"),
        _Item("spoolman", "Inventory address", "text", "spoolman_url"),
        _Item("printer_edits", "Spool edits from printer web pages", "bool", "inventory_printer_edits"),
        _Item("reader_only", "Tag readers only look up tags", "bool", "inventory_reader_only"),
        _Item("storage", "Storage locations", "storage", None),
        *[_Item("alert_" + k, alerts_api.say("alerts_type_" + k), "bool", None, alert="type:" + k) for k in alerts.KEYS],
        _Item("alert_last", "Only when it is the last spool of that filament", "bool", None, alert="last_spool_only"),
        _Item(
            "alert_low",
            "Running low under",
            "int",
            None,
            low=alerts.LOW_G_MIN,
            high=alerts.LOW_G_MAX,
            words="of grams, 10 to 2000",
            alert="running_low_g",
        ),
        _Item(
            "alert_warn",
            "Storage warning at",
            "int",
            None,
            low=1,
            high=99,
            words="of % used, 1 to 99",
            alert="storage_warn_percent",
        ),
        _Item("engine", "Engine order", "choice", "intake.reader", choices=_ENGINES),
        _Item("apikey", "Anthropic API key", "secret", "anthropic_key"),
        _Item("model", "Claude model", "text", "model", restarts=True),
        _Item("reads", "Reads per day", "int", "reads_per_day", low=1, high=100000, words="from 1", restarts=True),
        _Item("address", "Address", "text", "local_intake.url"),
        _Item("tier", "Tier", "choice", "local_intake.tier", choices=_TIERS),
        _Item("keep", "Records kept", "int", "intake.history_keep", low=0, high=500, words="0 to 500"),
        _Item("share_corrections", "Share corrections", "bool", "label_reader.share_corrections"),
        _Item("days", "Keep nightly backups for", "int", "backup.keep_days", low=1, high=365, words="1 to 365"),
        _Item("public", "Public address", "text", "web.public_url"),
        _Item("station", "Weigh Station address", "text", "station.url"),
        _Item(
            "station_page_from",
            "Weigh Station page access",
            "choice",
            "station.page_from",
            choices=tuple((mode, mode) for mode in apply.PAGE_FROM),
        ),
        _Item("station_allow", "Weigh Station allow-list", "list", "station.allow", sep=" "),
        _security("trusted", "trusted", "bool", None),
        _security("lan", "lan", "list", "web.lan", sep=" "),
        _security("hosts", "hosts", "list", "setup.hosts", sep=" "),
        _security("changes", "public_changes", "bool", "web.public_changes"),
        _security("passphrase", "passphrase", "secret", "web_passphrase"),
        _security("push", "push", "bool", "web.push"),
        _security("schedule", "update_schedule", "choice", "updates.schedule", choices=_SCHEDULES),
        _Item("voice", "Voice", "choice", "station.tts", choices=_VOICES),
        _Item("voice_speech", "Speak", "bool", None, voice="speech"),
        _Item(
            "voice_speaker",
            "Speaker",
            "int",
            None,
            low=0,
            high=voice_cli.SPEAKER_MAX,
            words=f"from 0 to {voice_cli.SPEAKER_MAX}",
            voice="speaker",
        ),
        _Item(
            "voice_speed",
            "Speed",
            "int",
            None,
            low=voice_cli.SPEED_MIN,
            high=voice_cli.SPEED_MAX,
            words=f"from {voice_cli.SPEED_MIN} to {voice_cli.SPEED_MAX} in steps of {voice_cli.SPEED_STEP}",
            voice="speed",
        ),
        _Item("voice_volume", "Volume", "int", None, low=0, high=100, words="from 0 to 100", voice="volume"),
    )
}

_GROUPS = (  # the menu's groups, in the order of the list
    ("appearance", "Appearance"),
    ("general", "General"),
    ("storage", "Storage locations"),
    ("alerts", "Alerts"),
    ("reader", "Label Reader"),
    ("backups", "Backups and restore"),
    ("network", "Network and addresses"),
    ("security", "Security"),
    ("catalog", "Filament Catalog"),
    ("voice", "Weigh Station voice"),
)
_GROUP_ITEMS = {  # the items of each group, in order
    "appearance": ("theme",),
    "general": ("name", "printer_edits", "reader_only"),      # (no inventory address row: the inventory is built into the Hub)
    "storage": ("storage",),
    "alerts": tuple("alert_" + k for k in alerts.KEYS) + ("alert_last", "alert_low", "alert_warn"),
    "reader": ("engine", "apikey", "model", "reads", "address", "tier", "keep", "share_corrections"),
    "backups": ("days",),
    "network": ("public", "station"),
    "security": ("trusted", "lan", "hosts", "changes", "passphrase", "push", "schedule"),     # in the table's order
    "catalog": (),
    "voice": ("voice", "voice_speech", "voice_speaker", "voice_speed", "voice_volume"),
}


def _has_readers(cfg: dict) -> bool:
    """A tag reader is admitted by its address: only then is its switch listed."""
    return cfg.get("inventory_backend") == "native" and bool((cfg.get("native_moonraker") or {}).get("nfc_readers"))


def _general_value(cfg: dict, key: str):
    from .. import helper

    if key == "backup.keep_days":
        from .. import backup
        return backup.keep_days(cfg)
    if key == "inventory_printer_edits":
        from .. import moonraker_takeover
        return moonraker_takeover.printer_edits(cfg)      # absent: on; false or anything that is not a bool: off (D7)
    if key == "inventory_reader_only":
        from .. import moonraker_takeover
        return moonraker_takeover.reader_only(cfg)        # on unless it is the bool false
    return helper.general_value(cfg, key)


def _alert_value(settings: dict, field: str):
    return settings["types"][field[5:]] if field.startswith("type:") else settings[field]


def _set_path(cfg: dict, key: str, value) -> None:
    if key == security_limits.PUBLIC_CHANGES_KEY:
        security_limits.put_public_changes(cfg, key, value)
        return
    parts = key.split(".")
    cur = cfg
    for part in parts[:-1]:
        if not isinstance(cur.get(part), dict):
            cur[part] = {}
        cur = cur[part]
    cur[parts[-1]] = value


def _check_general(it: _Item, raw):
    from .. import helper
    from ..helper import ops_storage

    if it.key in helper.GENERAL:
        return helper.GENERAL[it.key][0](raw)
    if it.key == "backup.keep_days":
        return ops_storage._whole(raw, 1, 365)
    return raw


def _item_note(it: _Item) -> str:
    return {
        "text": "Enter to type a new value; an empty answer keeps it.",
        "int": f"A whole number {it.words}. Enter to change it." if it.alert else f"A whole number, {it.words}. Enter to change it.",
        "list": "Separate the entries with " + ("commas." if it.sep == "," else "spaces."),
        "choice": "Enter to choose.",
        "bool": "Enter switches it on or off.",
        "secret": "Typed hidden. It is never shown back.",
    }[it.kind]


def _group_note(gid: str) -> str:
    return {
        "appearance": "How new devices look.",
        "general": "The Hub's name and its Spoolman.",
        "storage": "Where spools are put away.",
        "alerts": "What Spoolwarden warns you about.",
        "reader": "Reads a spool's label from a photo.",
        "backups": "One zip with everything the kit keeps.",
        "network": "How the Hub is reached.",
        "security": "Who can reach and change the Hub.",
        "catalog": "Known filaments and their settings.",
        "voice": "The voice the Weigh Station speaks with.",
    }[gid]


def _history_hint() -> str:
    from .. import datastore_mode, datastore_status

    try:
        use = _history_use()
    except datastore_mode.DatastoreRefused as exc:
        fields = datastore_status.refusal_fields(exc)
        return f"  {fields['message']} ({exc.reason}). {fields['action']}"
    return f"  Now {use['count']} record{'' if use['count'] == 1 else 's'}, {use['photo_bytes'] / 1e6:.1f} MB of photos"


def _history_use() -> dict:
    from .. import datastore_mode, intake_history, moved_store

    try:
        d = intake_history.list_records(False)
        return {"count": d["count"], "photo_bytes": d["photo_bytes"]}
    except (datastore_mode.DatastoreRefused, moved_store.Unreachable):
        raise                   # never a count of 0 for a database that does not answer
    except Exception:  # noqa: BLE001
        return {"count": 0, "photo_bytes": 0}
