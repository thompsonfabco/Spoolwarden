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

def validate_config(cfg: dict) -> None:
    # Local import: modules discovers plugin descriptors during its own import.
    from filament_kit.modules import ModuleError

    if not (cfg.get("orders") or {}).get("file"):
        raise ModuleError("orders needs orders.file (the order history file)")


APPLY_HOOK = ApplyHookSpec(name="orders")

PLUGIN = HubPlugin(
    meta=META,
    apply_hooks=(APPLY_HOOK,),
    config_validators=(validate_config,),
    trusted=True,
)
