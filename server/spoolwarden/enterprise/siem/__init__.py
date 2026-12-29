"""SIEM forwarding (RFC 5424 syslog over TLS/TCP, HTTPS webhook) and the hash-chained audit export."""
from __future__ import annotations

from datetime import datetime

from . import config as _config
from . import formatters as _formatters
from . import pump as _pump_mod
from . import transport as _transport
from .transport import (
    _ORIG_URLOPEN,
    _build_https_opener,
    _ssl_context,
    _validate_webhook_url,
)
from .config import (
    _ALERT_AFTER,
    _BACKLOG_MAX,
    _BATCH,
    _POLL_S,
    _QUARANTINE_AFTER,
    _RETRY_BASE_S,
    _RETRY_MAX_S,
    _TIMEOUT_S,
    _WEBHOOK_RETRIES,
    AUDIT_SWITCH_FIELDS,
    CERT_FIELDS,
    CURSOR_NOTE,
    DELIVERY_POLICY_FIELDS,
    DELIVERY_SECRETS,
    FLUSH_TIMEOUT_S,
    HEARTBEAT_S,
    NON_DELIVERY_POLICY_FIELDS,
    NON_DELIVERY_SECTIONS,
    POLICY_SECTIONS,
    SECRET_FIELDS,
    URL_FIELDS,
    CursorUnreadable,
    SectionError,
    SiemError,
)
from .formatters import (
    AUDIT_KEEP_FLOOR_DAYS,
    CHAIN_COLUMNS,
    EXPORT_COLUMNS,
    FORMATTERS,
    OUTSIDE_CHAIN,
    UNEXPLAINED_PARTITION,
    anchor_time,
    chain_hash_v2,
    export_cells,
    failing_rows,
    payload_v2,
    policy_changes,
    usable_anchor_times,
    verify_chain,
    word_records,
)


def dropped_count() -> int:
    return _pump_mod.dropped_count()


def start() -> None:
    _pump_mod.start()


def stop(timeout: float = 5.0) -> None:
    _pump_mod.stop(timeout=timeout)


def enqueue(event_dict: dict | None = None) -> None:
    _pump_mod.enqueue(event_dict)


def mark_start() -> None:
    _pump_mod.mark_start()


def _pump(upto: int | None = None) -> bool:
    return _pump_mod._pump(upto=upto)


def flush(upto: int | None = None, timeout: float = FLUSH_TIMEOUT_S) -> bool:
    return _pump_mod.flush(upto=upto, timeout=timeout)


def notice(setting: str, state: str, changes: str | None, *, subject_id: str = "enterprise",
           to: dict | None = None, via: tuple[str, int] | None | bool = True,
           timeout: float = FLUSH_TIMEOUT_S) -> dict | None:
    return _pump_mod.notice(setting, state, changes, subject_id=subject_id, to=to, via=via, timeout=timeout)


def notice_module_change(old_cfg: dict | None, new_cfg: dict) -> dict | None:
    return _pump_mod.notice_module_change(old_cfg, new_cfg)


def notice_module_switched_off(before: dict) -> dict | None:
    return _pump_mod.notice_module_switched_off(before)


def notice_restore(before: dict) -> dict | None:
    return _pump_mod.notice_restore(before)


def notice_delivery_change(before: dict, after: dict) -> dict | None:
    return _pump_mod.notice_delivery_change(before, after)


def notice_secret_change(name: str) -> dict | None:
    return _pump_mod.notice_secret_change(name)


def status() -> dict:
    return _pump_mod.status()


def test_siem(cfg: dict | None = None) -> dict:
    return _transport.test_siem(cfg)


def check_target(siem_cfg: dict) -> None:
    _config.check_target(siem_cfg)


def policy_updates(req: dict) -> dict[str, dict]:
    return _config.policy_updates(req)


def merged_policy(cur: dict, updates: dict[str, dict]) -> dict:
    return _config.merged_policy(cur, updates)


def effective_policy(cur: dict, req: dict) -> dict:
    return _config.effective_policy(cur, req)


def audit_state(cfg: dict | None = None) -> dict:
    return _config.audit_state(cfg)


def delivery_changes(before: dict, after: dict) -> list[str]:
    return _config.delivery_changes(before, after)
