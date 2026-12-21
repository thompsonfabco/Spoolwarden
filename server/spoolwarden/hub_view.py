"""The Hub at a glance: the data behind `GET /api/hub`, one read-only answer for the apps' Hub screen.

    {name, version, newest: {version, checked_at}?, update_available, checks: [{group, state, text, fix?}],
     getting_started: {done, total, hidden, finished}, features: [{id, name, on}], catalog: {version?, checked_at?},
     backup: {last_at?, nightly}, reader: {engine, key_set}, devices: [{name, kind, version?, last_seen?,
     out_of_date, this}], records_kept, console: {screens: {key: hash}}, hub_page?}

Everything is redacted as the Overview is for a locked page (`redact`): no addresses, serial numbers or secrets; a
check's text and fix are cleaned, the devices are names only. Looking costs no network call but the checks' own (the
Overview's rows). A source that cannot be read leaves its part out or at its empty value: the answer never fails for
one of them. `console.screens` (`CONSOLE_SCREENS`) names the setup console screens the apps' hand-off buttons open: each is
`hub_page` plus its hash; off the home network (`hub_page` absent) the apps show their `handoff_off_home` text instead.
The Getting started counts come from the caller (`getting_started`: the first-run panel's counts);
without them the panel is hidden, which is what an unreadable panel means.
"""
from __future__ import annotations

import datetime
import logging
import re
import subprocess

from . import __version__, config, datastore_mode, modules, redact

log = logging.getLogger(__name__)

HUB_PAGE_PATH = "/setup/"
CONSOLE_SCREENS: dict[str, str] = {            # hand-off key -> the setup console's hash (INTERFACES-wave1-builder2.md, 1)
    "import": "#inventory/import",             # import from a Spoolman address or file
    "report": "#inventory/report",             # import report and printers pending
    "old_data": "#inventory/old-data",         # old inventory data, remove old Spoolman data
    "restore": "#backup/restore",              # restore, including restore with import
    "klipper": "#inventory/klipper",           # Klipper compatibility switch
    "fields": "#inventory/fields",             # field definitions
    "currency": "#inventory/currency",         # currency
    "vendors": "#inventory/vendors",           # vendor edit, delete unused filament/vendor
    "api_clients": "#inventory/api-clients",   # the compatible API client list (D12, NI-14)
}
CHECK_STATES = {"ok": "ok", "fail": "look", "info": "note"}     # status.Row.state -> the contract's; detail rows go
KINDS = ("phone", "pc", "station", "web", "reader", "home-assistant", "builtin")
CLIENT_KINDS = {"android": "phone", "slicer-sync": "pc", "weigh-station": "station", "web": "web",
                "home-assistant": "home-assistant"}
BACKUP_PAGES = 20                                               # pages of 1000 events read for the last backup
_HOST = re.compile(r"[A-Za-z0-9.\-]{1,253}|\[[0-9A-Fa-f:.]{2,45}\]")


def _phone_offer() -> str | None:
    """The phone app on offer, as its dotted versionName. version.txt may hold the APK's whole-number versionCode
    (major * 10000 + minor * 100 + patch); that is turned into the name here, and the file is left as it is."""
    try:
        text = (config.paths().opt / "app" / "version.txt").read_text(encoding="utf-8").strip() or None
    except OSError:
        return None
    if text and text.isdigit():
        code = int(text)
        return f"{code // 10000}.{code // 100 % 100}.{code % 100}"
    return text


def iso(t) -> str | None:
    """An epoch number or an ISO text as ISO 8601 with an offset (UTC for a number); None when it is neither."""
    if isinstance(t, bool):
        return None
    if isinstance(t, (int, float)):
        try:
            return datetime.datetime.fromtimestamp(float(t), datetime.timezone.utc).isoformat(timespec="seconds")
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(t, str) and t.strip():
        try:
            d = datetime.datetime.fromisoformat(t.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return (d if d.tzinfo else d.replace(tzinfo=datetime.timezone.utc)).isoformat(timespec="seconds")
    return None


def version_tuple(v) -> tuple[int, ...] | None:
    """'0.7.0' -> (0, 7, 0); a leading 'v' and a suffix after the numbers ('0.7.0-rc1') are ignored; None otherwise."""
    m = re.match(r"\s*v?(\d+(?:\.\d+)*)", v) if isinstance(v, str) else None
    return tuple(int(p) for p in m.group(1).split(".")) if m else None


def older(version, than) -> bool:
    """`version` is lower than `than`; False when either is not known (a device that sends nothing is never called
    out of date)."""
    a, b = version_tuple(version), version_tuple(than)
    if a is None or b is None:
        return False
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) < b + (0,) * (n - len(b))


def _safe(what: str, fn, default, *, failures=None, group="Hub"):
    try:
        return fn()
    except datastore_mode.DatastoreRefused as exc:
        fields = datastore_mode.refusal_fields(exc)
        if failures is not None:
            row = {"group": group, "state": "look", "text": f"{fields['message']} ({exc.reason})",
                   "fix": fields["action"]}
            if row not in failures:
                failures.append(row)
        log.warning("hub view: cannot read %s (%s). %s", what, exc.reason, fields["action"])
        return default
    except Exception:  # noqa: BLE001 - one source must not take the answer down
        log.warning("hub view: cannot read %s", what, exc_info=True)
        return default


def _host(host) -> str | None:
    """The host the caller used (no port, no scheme), or None when it is not a plain host name or address."""
    if not isinstance(host, str):
        return None
    h = host.strip()
    return h if _HOST.fullmatch(h) else None


def hub_page(host: str | None) -> str | None:
    host = _host(host)
    return f"https://{host}{HUB_PAGE_PATH}" if host else None


def checks(cfg: dict, client_factory=None) -> list[dict]:
    """The Overview's rows as `{group, state, text, fix?}`, redacted; the detail rows (continuations) are left out."""
    from . import status
    known = redact.known_values(cfg)
    out = []
    for r in status.collect(cfg, client_factory):
        state = CHECK_STATES.get(r.state)
        if state is None:
            continue
        row = {"group": r.group, "state": state, "text": redact.text(r.text, known)}
        if r.fix and state != "ok":         # a check that passed offers no repair, as in the Overview and `spoolwarden status`
            row["fix"] = redact.text(r.fix, known)
        out.append(row)
    return out


def features(cfg: dict) -> list[dict]:
    on = modules.enabled(cfg)
    return [{"id": m.name, "name": m.title, "on": m.name in on} for m in modules.MODULES.values()]


def catalog() -> dict:
    from . import library
    st = library.status()
    out: dict = {}
    if st.get("source") != "none":
        out["version"] = st.get("version")
    lc = st.get("last_check") or {}
    at = iso(lc.get("at"))
    if at:
        out["checked_at"] = at
    return out


def last_backup() -> str | None:
    """When the last backup finished (the Hub's event store: the backup folder is root's alone)."""
    from . import events
    last, since = None, 0
    for _ in range(BACKUP_PAGES):
        page = events.read(since, 1000, ["backup.finished"])
        for e in page.get("events") or []:
            last = e.get("at") or last
        if not page.get("events") or page["next"] <= since:
            break
        since = page["next"]
    return iso(last)


def reader(cfg: dict, *, failures=None) -> dict:
    """{engine, key_set}: which label reader answers first ("local", "cloud" or "off") and whether the Anthropic key is
    set. Never the key."""
    from . import cli, intake
    order = intake.reader_order(cfg)

    def key_present():
        from .cli import context
        if context._key_in_database():
            return bool(context.read_key())
        path = config.paths().etc / cli.KEY_FILE
        try:
            return path.stat().st_size > 0
        except OSError:
            return False

    key_set = _safe("the label reader key", key_present, False, failures=failures, group="Label Reader")
    return {"engine": order[0] if order else "off", "key_set": key_set}


def devices(cfg: dict, this_device: str | None = None, hub_version: str | None = None, paired: list | None = None,
            readers: list | None = None, *, failures=None) -> list[dict]:
    """Names, kind, version and last seen of what is paired, and the Tag Readers: no ids, no addresses.

    `paired` is `pairing.devices()` (each row may also carry `kind` and `version` where the pairing keeps them);
    `readers` is `reader_tokens.readers()`. A row with no kind has the name alone. Out of date means a Weigh
    Station or a Slicer Sync PC below the Hub's version; a Tag Reader below the firmware on offer; a phone only when
    the pairing says so (`out_of_date`)."""
    from . import pairing, reader_tokens
    hub_version = hub_version or __version__
    rows = []
    for d in paired if paired is not None else pairing.devices():
        raw_kind = CLIENT_KINDS.get(d.get("kind"), d.get("kind"))
        kind = raw_kind if raw_kind in KINDS else ("station" if d.get("type") == "station" else ("home-assistant" if d.get("role") == "viewer" else None))
        version = d.get("version") if isinstance(d.get("version"), str) and d.get("version") else None
        offer = _phone_offer() if kind == "phone" else (hub_version if kind in ("station", "pc") else None)
        late = bool(offer and older(version, offer))
        rows.append({"name": redact.text(str(d.get("name") or ""), redact.known_values(cfg)), "kind": kind,
                     **({"version": version} if version else {}), "last_seen": iso(d.get("last_seen")),
                     "out_of_date": bool(late or d.get("out_of_date") is True), "this": d.get("id") == this_device})

    def tag_readers():
        datastore_mode.guard_store("C17", reader_tokens.token_file())
        datastore_mode.guard_store("C18", reader_tokens.seen_file())
        return reader_tokens.readers()

    if readers is None:
        readers = _safe("the tag readers", tag_readers, [], failures=failures, group="Devices")
    for r in readers:
        seen = r.get("last_seen")
        if isinstance(seen, str) and reader_tokens.seen_time(seen) is None:      # damaged, or from a Hub clock that was ahead
            seen = None
        rows.append({"name": r["name"], "kind": "reader", **({"version": str(r["build"])} if r.get("build") else {}),
                     "last_seen": iso(seen), "out_of_date": bool(r.get("out_of_date")), "this": False})
    return rows


def records_kept(cfg: dict) -> int:
    """How many "Recently added" records the Hub keeps (Settings > Label Reader, Records kept)."""
    from . import intake_history
    return intake_history.keep(cfg)


def nightly_enabled(cfg: dict) -> bool:
    """Whether nightly backups are on, from the backup timer's state (never the root-only backups folder)."""
    from . import cli
    if cli._no_systemd():
        return "backup" in modules.enabled(cfg)
    try:
        r = subprocess.run(["systemctl", "is-enabled", "filament-kit-backup.timer"],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5, check=False)
        msg = ((r.stdout or "") + (r.stderr or "")).lower()
        if r.returncode != 0 and ("not-found" in msg or "no such file" in msg):
            return "backup" in modules.enabled(cfg)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return "backup" in modules.enabled(cfg)


def getting_started_counts(cfg: dict | None = None) -> dict:
    """The first-run panel's counts for `GET /api/hub`, using `last_backup()` from the event store so the root-only
    backups folder is never listed."""
    from . import getting_started
    cfg = cfg if cfg is not None else config.load()
    done_backup = bool(_safe("the last backup", last_backup, None))
    return _safe("getting started", lambda: getting_started.view(cfg, backup_done=done_backup), {})


def build(cfg: dict | None = None, *, host: str | None = None, this_device: str | None = None,
          getting_started: dict | None = None, client_factory=None, paired: list | None = None,
          readers: list | None = None) -> dict:
    """The answer of `GET /api/hub`. `host`: the host name the caller used for the Hub (None on the public address:
    `hub_page` is then absent). `this_device`: the caller's pairing id
    (marks its row). `getting_started`: {done, total, hidden, finished} of the first-run panel."""
    from . import updates
    cfg = cfg if cfg is not None else config.load()
    up = _safe("the update state", updates.summary, {}) or {}
    newest_at = iso(up.get("checked_at"))
    out: dict = {"name": str(cfg.get("server_name") or "Hub"), "version": up.get("installed") or __version__}
    if up.get("latest"):
        out["newest"] = {"version": up["latest"], "checked_at": newest_at}
    out["update_available"] = bool(up.get("newer"))
    out["checks"] = _safe("the checks", lambda: checks(cfg, client_factory), [])
    gs = getting_started or {}
    out["getting_started"] = {"done": int(gs.get("done") or 0), "total": int(gs.get("total") or 0),
                              "hidden": bool(gs.get("hidden", True)), "finished": bool(gs.get("finished", False))}
    out["features"] = _safe("the features", lambda: features(cfg), [])
    out["catalog"] = _safe("the catalog", catalog, {})
    last = _safe("the last backup", last_backup, None)
    out["backup"] = {**({"last_at": last} if last else {}),
                     "nightly": _safe("the backup timer", lambda: nightly_enabled(cfg), False)}
    out["reader"] = _safe("the label reader", lambda: reader(cfg, failures=out["checks"]),
                          {"engine": "off", "key_set": False},
                          failures=out["checks"], group="Label Reader")
    out["devices"] = _safe("the devices", lambda: devices(cfg, this_device, out["version"], paired, readers,
                                                                 failures=out["checks"]), [],
                           failures=out["checks"], group="Devices")
    out["records_kept"] = records_kept(cfg)
    out["console"] = {"screens": dict(CONSOLE_SCREENS)}
    from . import demo, languages
    out["demo"] = _safe("the demo state", demo.is_on, False)
    out["language"] = languages.hub_code()
    page = hub_page(host)
    if page:
        out["hub_page"] = page
    return out
