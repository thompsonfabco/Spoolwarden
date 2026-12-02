"""Nightly backup Hub plugin descriptor."""
from __future__ import annotations

from ...core.plugins import ApplyHookSpec, HubPlugin, HubTabSpec, ModuleMeta

CLI_MODULE = "filament_kit.cli.cmd_backup"
HELPER_MODULE = "filament_kit.helper.ops_backup"
API_MODULE = "filament_kit.setup_console.backup_tab"


def _hub_routes(page):
    from ...setup_console import backup_tab
    return backup_tab.routes(page)


PLUGIN = HubPlugin(
    meta=ModuleMeta(
        name="backup",
        title="Nightly backup",
        description="Nightly backup of Spoolman db, settings and state",
        units=("filament-kit-backup.timer",),
        opt_in=False,
    ),
    hub_routes=(_hub_routes,),
    hub_tabs=(
        HubTabSpec(
            tab_id="backup",
            title="Backup",
            group="system",
            order=60,
        ),
    ),
    apply_hooks=(
        ApplyHookSpec(
            name="backup",
            units=("filament-kit-backup.timer",),
        ),
    ),
    trusted=True,
)
