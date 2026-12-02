"""Bambu Lab printers Hub plugin descriptor."""
from __future__ import annotations

from ...core.plugins import ApplyHookSpec, HubPlugin, HubTabSpec, ModuleMeta

CLI_MODULE = "filament_kit.cli.printer_ops"
HELPER_MODULE = "filament_kit.helper.ops_system"
API_MODULE = "filament_kit.api.routes_printers"


def _hub_routes(page):
    from ...setup_console import printer_live_tab, printers_tab
    return printers_tab.routes(page) + printer_live_tab.routes(page, sm=page.spoolman)


PLUGIN = HubPlugin(
    meta=ModuleMeta(
        name="printers",
        title="Bambu Lab printers",
        description="Bambu bridge: discovery, usage, slot mapping, camera",
        depends=("server",),
        apt=("ffmpeg",),
        opt_in=False,
    ),
    hub_routes=(_hub_routes,),
    hub_tabs=(
        HubTabSpec(
            tab_id="printers",
            title="Printers",
            group="hardware",
            order=20,
        ),
    ),
    apply_hooks=(
        ApplyHookSpec(
            name="printers",
            apt=("ffmpeg",),
        ),
    ),
    trusted=True,
)
