"""Filament Catalog (library) Hub plugin descriptor."""
from __future__ import annotations

from ...core.plugins import ApplyHookSpec, HubPlugin, HubTabSpec, ModuleMeta

CLI_MODULE = "filament_kit.cli.cmd_catalog_presets"
HELPER_MODULE = "filament_kit.helper.ops_system"
API_MODULE = "filament_kit.setup_console.library_tab"


def _hub_routes(page):
    from ...setup_console import library_tab
    return library_tab.routes(page)


PLUGIN = HubPlugin(
    meta=ModuleMeta(
        name="library",
        title="Filament Catalog",
        description="Filament spec library: downloaded on request, then a daily update",
        units=("filament-kit-library.timer",),
        opt_in=True,
    ),
    hub_routes=(_hub_routes,),
    hub_tabs=(
        HubTabSpec(
            tab_id="library",
            title="Catalog",
            group="data",
            order=50,
        ),
    ),
    apply_hooks=(
        ApplyHookSpec(
            name="library",
            units=("filament-kit-library.timer",),
        ),
    ),
    trusted=True,
)
