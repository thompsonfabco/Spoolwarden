"""Apply package: planner, executor, systemd units, egress, and station sync."""
from __future__ import annotations

from ..core.plugins import ApplyHookSpec
from .egress import (
    _egress_addresses_event,
    _enterprise_egress_dropin,
    enterprise_downgrades,
    enterprise_egress_text,
    refresh_enterprise_egress,
)
from .executor import (
    _firewall_note,
    _tty,
    execute,
    finish,
    refresh_enterprise_key_mode,
    require_key_before_change,
    step_name,
    step_names,
)
from .plan import Action, plan
from .station_sync import PAGE_FROM, _remote_install, page_ranges, refresh_station, station_dropin
from .systemd_units import (
    _ENTERPRISE_EGRESS_TOGGLES,
    DROPIN,
    WEB_UNIT,
    ApplyError,
    _Exec,
    _unit_files,
    run_checked,
    spoolman_open,
    write_avahi,
    write_hub_dropin,
    write_hub_open_dropin,
)

__all__ = [
    "Action",
    "ApplyError",
    "ApplyHookSpec",
    "DROPIN",
    "PAGE_FROM",
    "WEB_UNIT",
    "enterprise_downgrades",
    "enterprise_egress_text",
    "execute",
    "finish",
    "page_ranges",
    "plan",
    "refresh_enterprise_egress",
    "refresh_enterprise_key_mode",
    "refresh_station",
    "require_key_before_change",
    "run_checked",
    "spoolman_open",
    "station_dropin",
    "step_name",
    "step_names",
    "write_avahi",
    "write_hub_dropin",
    "write_hub_open_dropin",
]
