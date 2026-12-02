"""Klipper printers Hub plugin descriptor."""
from __future__ import annotations

from ...core.plugins import ApplyHookSpec, HubPlugin, HubTabSpec, ModuleMeta

CLI_MODULE = "filament_kit.klipper_cli"
HELPER_MODULE = "filament_kit.helper.ops_system"
API_MODULE = "filament_kit.api.routes_printers"


def _hub_routes(page):
    from ...setup_console import printers_tab
    return printers_tab.routes(page)


PLUGIN = HubPlugin(
    meta=ModuleMeta(
        name="klipper",
        title="Klipper printers",
        description="Moonraker bridge: discovery, spool loads, usage log, camera",
        depends=("server",),
        opt_in=True,
    ),
    hub_routes=(_hub_routes,),
    hub_tabs=(
        HubTabSpec(
            tab_id="klipper",
            title="Klipper",
            group="hardware",
            order=25,
        ),
    ),
    apply_hooks=(
        ApplyHookSpec(name="klipper"),
    ),
    trusted=True,
)
