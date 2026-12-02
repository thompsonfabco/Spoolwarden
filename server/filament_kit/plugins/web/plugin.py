"""Declarative plugin descriptor for ``web`` (Web access and Phone Web App)."""
from __future__ import annotations

from filament_kit.core.plugins import ApplyHookSpec, HubPlugin, HubTabSpec, ModuleMeta


def _hub_routes(page):
    from filament_kit.setup_console import webapp_tab

    return webapp_tab.routes(page)


META = ModuleMeta(
    name="web",
    title="Web access",
    description="Browser UI and the MCP endpoint, on top of the server",
    units=("filament-kit-web.service",),
    depends=("server",),
    opt_in=True,
)

WEBAPP_TAB = HubTabSpec(
    tab_id="webapp",
    title="Phone Web App",
    group="devices",
    order=40,
)

APPLY_HOOK = ApplyHookSpec(
    name="web",
    units=("filament-kit-web.service",),
)

PLUGIN = HubPlugin(
    meta=META,
    hub_routes=(_hub_routes,),
    hub_tabs=(WEBAPP_TAB,),
    apply_hooks=(APPLY_HOOK,),
    trusted=True,
)
