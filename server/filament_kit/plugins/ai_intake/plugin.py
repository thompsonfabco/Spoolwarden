"""Declarative plugin descriptor for ``ai_intake`` (Cloud label reader)."""
from __future__ import annotations

from filament_kit.core.plugins import ApplyHookSpec, HubPlugin, HubTabSpec, ModuleMeta


def _hub_routes(page):
    from filament_kit.setup_console import intake_tab

    return intake_tab.routes(page)


META = ModuleMeta(
    name="ai_intake",
    title="Label Reader: Cloud (Claude)",
    description="Claude reads spool labels from photos (needs an Anthropic API key)",
    depends=("server",),
    needs_text="an Anthropic API key",
    optional_ai=True,
    opt_in=True,
)

INTAKE_TAB = HubTabSpec(
    tab_id="intake",
    title="Intake",
    group="label_reader",
    order=20,
)

APPLY_HOOK = ApplyHookSpec(name="ai_intake")

PLUGIN = HubPlugin(
    meta=META,
    hub_routes=(_hub_routes,),
    hub_tabs=(INTAKE_TAB,),
    apply_hooks=(APPLY_HOOK,),
    trusted=True,
)
