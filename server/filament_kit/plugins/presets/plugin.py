"""Slicer presets Hub plugin descriptor."""
from __future__ import annotations

from ...core.plugins import ApplyHookSpec, HubPlugin, HubTabSpec, ModuleMeta
from ...event_kinds import Kind
from ...profiles import prusa
from ...profiles.exports import ExportTarget

CLI_MODULE = "filament_kit.cli.cmd_catalog_presets"
HELPER_MODULE = "filament_kit.helper.ops_system"
API_MODULE = "filament_kit.profiles_api"


def _hub_routes(page):
    from ...setup_console import presets_tab
    return presets_tab.routes(page)


PLUGIN = HubPlugin(
    meta=ModuleMeta(
        name="presets",
        title="Slicer presets",
        description="Bambu Studio preset builds and PC sync",
        units=("filament-kit-build.path",),
        depends=("server",),
        opt_in=False,
    ),
    hub_routes=(_hub_routes,),
    event_specs=(Kind("extension.presets.export_failed", ("warn",), ("target",)),),
    slicer_exports=(ExportTarget("prusa", "ini", 1, prusa.generate),
                   ExportTarget("superslicer", "ini", 1, prusa.generate)),
    hub_tabs=(
        HubTabSpec(
            tab_id="presets",
            title="Presets",
            group="slicer",
            order=40,
        ),
    ),
    apply_hooks=(
        ApplyHookSpec(
            name="presets",
            units=("filament-kit-build.path",),
        ),
    ),
    trusted=True,
)
