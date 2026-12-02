"""Declarative plugin descriptor for ``updates`` (Automatic updates)."""
from __future__ import annotations

from filament_kit.core.plugins import ApplyHookSpec, HubPlugin, HubTabSpec, ModuleMeta


def _hub_routes(page):
    from filament_kit.setup_console import updates_tab

    return updates_tab.routes(page)


META = ModuleMeta(
    name="updates",
    title="Automatic updates",
    description="Daily check for a new signed release; installs it and keeps the one before",
    units=("filament-kit-update.timer",),
    opt_in=True,
)

UPDATES_TAB = HubTabSpec(
    tab_id="updates",
    title="Updates",
    group="system",
    order=80,
)

APPLY_HOOK = ApplyHookSpec(
    name="updates",
    units=("filament-kit-update.timer",),
)

PLUGIN = HubPlugin(
    meta=META,
    hub_routes=(_hub_routes,),
    hub_tabs=(UPDATES_TAB,),
    apply_hooks=(APPLY_HOOK,),
    trusted=True,
)
