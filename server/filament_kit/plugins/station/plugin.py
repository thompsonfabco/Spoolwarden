"""Weigh Station Hub plugin descriptor."""
from __future__ import annotations

from ...core.plugins import ApplyHookSpec, HubPlugin, HubTabSpec, ModuleMeta

CLI_MODULE = "filament_kit.station_client"
HELPER_MODULE = "filament_kit.helper.ops_system"
API_MODULE = "filament_kit.setup_console.station_tab"


def _hub_routes(page):
    from ...setup_console import station_tab
    return station_tab.routes(page)


PLUGIN = HubPlugin(
    meta=ModuleMeta(
        name="station",
        title="Weigh Station",
        description="USB scale and PN532 reader, read-only HTTP",
        units=("filament-kit-station.service", "filament-kit-station-pair.path"),
        apt=("alsa-utils", "libnss-mdns"),
        apt_lean=("espeak-ng", "ffmpeg"),
        opt_in=False,
    ),
    hub_routes=(_hub_routes,),
    hub_tabs=(
        HubTabSpec(
            tab_id="station",
            title="Weigh Station",
            group="hardware",
            order=70,
        ),
    ),
    apply_hooks=(
        ApplyHookSpec(
            name="station",
            units=("filament-kit-station.service", "filament-kit-station-pair.path"),
            apt=("alsa-utils", "libnss-mdns"),
            apt_lean=("espeak-ng", "ffmpeg"),
        ),
    ),
    trusted=True,
)
