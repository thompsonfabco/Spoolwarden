"""Declarative plugin descriptor for ``local_intake`` (Local label reader)."""
from __future__ import annotations

from filament_kit.core.plugins import ApplyHookSpec, HubPlugin, HubTabSpec, ModuleMeta


def _hub_routes(page):
    from filament_kit.setup_console import corrections_tab

    return corrections_tab.routes(page)


META = ModuleMeta(
    name="local_intake",
    title="Label Reader: On this Hub",
    description="A label reader on your own network reads spool photos, no cloud",
    depends=("server",),
    needs_text="the local reader service (local_intake.url)",
    optional_ai=True,
    opt_in=True,
)

CORRECTIONS_TAB = HubTabSpec(
    tab_id="corrections",
    title="Share corrections",
    group="label_reader",
    order=30,
)

APPLY_HOOK = ApplyHookSpec(name="local_intake")

PLUGIN = HubPlugin(
    meta=META,
    hub_routes=(_hub_routes,),
    hub_tabs=(CORRECTIONS_TAB,),
    apply_hooks=(APPLY_HOOK,),
    trusted=True,
)
