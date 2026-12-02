"""Declarative plugin descriptor for ``orders`` (Order history)."""
from __future__ import annotations

from filament_kit.core.plugins import ApplyHookSpec, HubPlugin, ModuleMeta

META = ModuleMeta(
    name="orders",
    title="Order history",
    description="Order history file for the shop tools",
    depends=("ai_intake",),
    needs_text="order matching needs the Claude reader",
    opt_in=True,
)

APPLY_HOOK = ApplyHookSpec(name="orders")

PLUGIN = HubPlugin(
    meta=META,
    apply_hooks=(APPLY_HOOK,),
    trusted=True,
)
