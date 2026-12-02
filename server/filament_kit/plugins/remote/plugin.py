"""Declarative plugin descriptor for ``remote`` (Remote access via nginx/certbot)."""
from __future__ import annotations

from filament_kit.core.plugins import ApplyHookSpec, HubPlugin, ModuleMeta

META = ModuleMeta(
    name="remote",
    title="Remote access",
    description="Public https name for the web UI (nginx, certbot)",
    depends=("web",),
    apt=("nginx", "certbot"),
    opt_in=True,
)

APPLY_HOOK = ApplyHookSpec(
    name="remote",
    apt=("nginx", "certbot"),
)

PLUGIN = HubPlugin(
    meta=META,
    apply_hooks=(APPLY_HOOK,),
    trusted=True,
)
