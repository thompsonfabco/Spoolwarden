"""Slicer presets Hub plugin descriptor."""
from __future__ import annotations

import re

from ...core.plugins import ApplyHookSpec, HubPlugin, HubTabSpec, ModuleMeta
from ...alerts import AlertType
from ...event_kinds import Kind
from ...profiles import prusa
from ...profiles.exports import ExportTarget

CLI_MODULE = "filament_kit.cli.cmd_catalog_presets"
HELPER_MODULE = "filament_kit.helper.ops_system"
API_MODULE = "filament_kit.profiles_api"


def _hub_routes(page):
    from ...setup_console import presets_tab
    return presets_tab.routes(page)


def _export_failure_message(event):
    data = event.get("data")
    target = data.get("target") if isinstance(data, dict) else None
    if not isinstance(target, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", target):
        return "Preset export failed", "The slicer presets may be out of date."
    name = {"prusa": "PrusaSlicer", "superslicer": "SuperSlicer"}.get(target, target)
    return f"{name} preset export failed", "The slicer presets may be out of date."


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
    alert_types=(AlertType("extension.presets.export_failed", "Preset export failed",
                            ("extension.presets.export_failed",), hub_only=True, message=_export_failure_message),),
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
