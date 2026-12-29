"""Enterprise Hub plugin descriptor and CoreProviderRegistry adapters."""
from __future__ import annotations

from typing import Any

from spoolwarden import pg_release
from spoolwarden.core.hooks import DefaultAuthorizationProvider, PluginRegistryView
from spoolwarden.core.plugins import ApplyHookSpec, HubPlugin, HubTabSpec, ModuleMeta


def _enterprise_enabled() -> bool:
    from spoolwarden import enterprise

    try:
        return enterprise.auth_enabled()   # the database mode can force Enterprise rules
    except Exception:  # noqa: BLE001 - unreadable/corrupt config must fail closed as Enterprise ON
        return True


class EnterpriseAuthProvider:
    """Enterprise ``AuthProvider`` delegating to standard auth when Enterprise is OFF."""

    def authenticate_request(self, request: Any) -> dict[str, Any] | None:
        if not _enterprise_enabled():
            return None
        return None

    def login_routes(self) -> tuple[Any, ...]:
        if not _enterprise_enabled():
            return ()
        from spoolwarden.setup_console.enterprise import AUTH_ROUTE_SPECS

        return tuple(AUTH_ROUTE_SPECS)

    def verify_step_up(self, request: Any, action: str) -> bool:
        if not _enterprise_enabled():
            return False
        return False


class EnterpriseAuthorizationProvider:
    """Enterprise ``AuthorizationProvider`` preserving non-Enterprise access when OFF."""

    _default = DefaultAuthorizationProvider()

    def check_api_access(self, caller: dict[str, Any] | None, rule: Any) -> tuple[bool, str]:
        if not _enterprise_enabled():
            return self._default.check_api_access(caller, rule)

        normalized = self._default._normalize_rule(rule)
        if normalized is None:
            return (False, "unsupported_rule")

        auth_policy = normalized["auth_policy"]
        if not isinstance(auth_policy, str) or auth_policy not in self._default._ALLOWED_DEFAULT_POLICIES:
            return (False, "unsupported_rule")
        requires_enterprise_auth = (
            normalized["min_role"] is not None
            or normalized["step_up"]
            or normalized["enterprise_only"]
        )
        if auth_policy == "public" and not requires_enterprise_auth:
            return (True, "public")
        if auth_policy == "local" and not (
            isinstance(caller, dict) and caller.get("local") is True
        ):
            return (False, "local_required")

        if not (
            isinstance(caller, dict)
            and caller.get("type") in ("device", "user", "service", "service_account")
            and bool(caller.get("id"))
        ):
            return self._default.check_api_access(caller, rule)

        if caller.get("setup_code") is True and not normalized["allow_setup_code"]:
            return (False, "setup_code_disabled")
        if caller.get("setup") is True and not normalized["allow_local_setup"]:
            return (False, "local_setup_disabled")
        if caller.get("type") == "device" and not (
            caller.get("paired") is True or caller.get("local") is True
        ):
            return (False, "authentication_required")

        if normalized["step_up"] and not bool(
            caller.get("step_up_verified") or caller.get("step_up")
        ):
            return (False, "step_up_required")

        min_role = normalized["min_role"]
        if min_role is not None:
            from spoolwarden import enterprise
            from spoolwarden.core.constants import Role

            role_id = str(caller.get("role") or caller.get("role_id") or "")
            if not role_id:
                return (False, "enterprise_auth_required")
            if min_role == Role.ADMINISTRATOR:
                if not enterprise.rbac.is_admin_role(role_id):
                    return (False, "administrator_required")
            elif not enterprise.rbac.is_admin_role(role_id):
                if Role.ROLE_RANK.get(role_id, -1) < Role.ROLE_RANK.get(min_role, 99):
                    return (False, "insufficient_role")

        return (True, "enterprise_caller")

    def check_helper_access(
        self, caller: dict[str, Any] | None, op: str, req: dict[str, Any]
    ) -> tuple[bool, str]:
        if not _enterprise_enabled():
            return self._default.check_helper_access(caller, op, req)
        if not isinstance(op, str) or not op.strip():
            return (False, "invalid_op")
        if not isinstance(caller, dict):
            return (False, "helper_requires_local_or_root")
        if caller.get("root") is True or (caller.get("local") is True and not caller.get("paired")):
            return (True, "enterprise_helper")
        return (False, "helper_requires_local_or_root")


class EnterpriseStorageProvider:
    """Enterprise ``StorageProvider`` reporting SQLite when Enterprise is OFF."""

    @property
    def backend_name(self) -> str:
        return "postgresql" if _enterprise_enabled() else "sqlite"

    def open_event_store(self, *args: Any, **kwargs: Any) -> Any:
        return None

    def health_check(self) -> dict[str, Any]:
        if not _enterprise_enabled():
            return {"backend": "sqlite", "ok": True}
        try:
            from spoolwarden.enterprise import store as enterprise_store
            from spoolwarden.enterprise.store.health import probes

            if probes._restore_pending_file_step() is not None:
                return {"backend": "postgresql", "ok": False, "error": "restore_pending"}
            store = enterprise_store.get("service")
            info = store.health() or {}
            if not info.get("connected", False):
                return {
                    "backend": "postgresql",
                    "ok": False,
                    "error": str(info.get("error") or "postgresql_unavailable"),
                }
            return {"backend": "postgresql", "ok": True}
        except Exception as exc:  # noqa: BLE001 - fail closed on StoreUnavailable or any DB/config error
            return {"backend": "postgresql", "ok": False, "error": str(exc) or type(exc).__name__}

    def is_ready(self) -> bool:
        if not _enterprise_enabled():
            return True
        return bool(self.health_check().get("ok", False))


class EnterpriseAuditSink:
    """Enterprise ``AuditSink`` that is a safe no-op when Enterprise is OFF."""

    def emit(self, event_type: str, actor: str, details: dict[str, Any]) -> None:
        if not _enterprise_enabled():
            return None
        return None


class EnterpriseBackupRestoreGuard:
    """Enterprise ``BackupRestoreGuard`` delegating to safe defaults when OFF."""

    def pre_restore(self, archive_meta: dict[str, Any]) -> None:
        if not _enterprise_enabled():
            return None
        return None

    def post_restore(self, context: dict[str, Any]) -> None:
        if not _enterprise_enabled():
            return None
        return None


class EnterpriseNetworkPolicyProvider:
    """Enterprise ``NetworkPolicyProvider`` returning empty rules/units when OFF."""

    def egress_rules(self) -> tuple[Any, ...]:
        if not _enterprise_enabled():
            return ()
        return ()

    def extra_units(self) -> tuple[str, ...]:
        if not _enterprise_enabled():
            return ()
        return ()


def _hub_routes(page):
    from spoolwarden.setup_console import enterprise as enterprise_tab

    return enterprise_tab.routes(page)


def _register_hooks(registry: PluginRegistryView) -> None:
    registry.register_auth(EnterpriseAuthProvider())
    registry.register_authorization(EnterpriseAuthorizationProvider())
    registry.register_storage(EnterpriseStorageProvider())
    registry.register_audit_sink(EnterpriseAuditSink())
    registry.register_backup_guard(EnterpriseBackupRestoreGuard())
    registry.register_network_policy(EnterpriseNetworkPolicyProvider())


META = ModuleMeta(
    name="enterprise",
    title="Enterprise",
    description="Multi-user logins, custom roles, LDAP/LDAPS and SAML SSO, user activity tracking, and certificate management.",
    units=("filament-kit-egress.timer", "filament-kit-db-maint.timer", "filament-kit-ldap-sync.timer"),
    depends=("server",),
    apt=pg_release.BASE_PACKAGES,   # apply.plan adds the versioned ones
    opt_in=True,
)

PLUGIN = HubPlugin(
    meta=META,
    hub_routes=(_hub_routes,),
    hub_tabs=(
        HubTabSpec(
            tab_id="enterprise",
            title="Enterprise",
            group="system",
            order=90,
        ),
    ),
    apply_hooks=(
        ApplyHookSpec(
            name="enterprise",
            units=META.units,
            apt=META.apt,
        ),
    ),
    trusted=True,
    on_activate=_register_hooks,
)
