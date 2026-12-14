"""Typed core provider ports and sealed boot registry (Option 1).

What lives here & how to extend:
    Defines the 6 ``@runtime_checkable`` ``Protocol`` ports that decouple core
    from heavy cross-cutting modules (auth, authorization, storage, audit,
    backup/restore guards, network policy), along with fail-closed default
    implementations and ``CoreProviderRegistry``.

    To add a new cross-cutting extension point:
    1. Define a ``@runtime_checkable`` ``Protocol`` and a safe/fail-closed
       ``Default*`` implementation here.
    2. Add the port slot and ``register_*`` method to ``CoreProviderRegistry``.
    3. If the port is security-critical, enforce ``trusted=True`` and the
       single-authority lock so duplicate or untrusted plugins cannot override it.
"""

from __future__ import annotations

import os
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class AuthProvider(Protocol):
    """Port for request authentication, login routes, and step-up verification."""

    def authenticate_request(self, request: Any) -> dict[str, Any] | None: ...

    def login_routes(self) -> tuple[Any, ...]: ...

    def verify_step_up(self, request: Any, action: str) -> bool: ...


@runtime_checkable
class AuthorizationProvider(Protocol):
    """Port for API route and privileged helper authorization decisions."""

    def check_api_access(self, caller: dict[str, Any] | None, rule: Any) -> tuple[bool, str]: ...

    def check_helper_access(
        self, caller: dict[str, Any] | None, op: str, req: dict[str, Any]
    ) -> tuple[bool, str]: ...


@runtime_checkable
class StorageProvider(Protocol):
    """Port for event store backend selection and storage health reporting.

    Contract (DB-01-T02, amended): the provider must agree with the database mode
    (``spoolwarden.datastore_mode``), which root states in the mode record and every process reads. It never
    selects a store on its own: ``backend_name`` must be one that
    ``datastore_mode.storage_backend_allowed(mode, backend_name)`` accepts (HOME: sqlite; LEGACY_SPLIT: either;
    ENTERPRISE_PG: postgresql; MIGRATING and RECOVERY_REQUIRED: none), and where the mode refuses a store the
    provider raises ``datastore_mode.DatastoreRefused`` instead of falling back to another store. The shape of the
    port is unchanged, so existing providers still conform; making each provider follow the mode is a guard change
    of its own (T02-5).
    """

    backend_name: str

    def open_event_store(self, *args: Any, **kwargs: Any) -> Any: ...

    def health_check(self) -> dict[str, Any]: ...


@runtime_checkable
class AuditSink(Protocol):
    """Port for structured security and operational audit event emission."""

    def emit(self, event_type: str, actor: str, details: dict[str, Any]) -> None: ...


@runtime_checkable
class BackupRestoreGuard(Protocol):
    """Port for pre- and post-restore validation and state hooks."""

    def pre_restore(self, archive_meta: dict[str, Any]) -> None: ...

    def post_restore(self, context: dict[str, Any]) -> None: ...


@runtime_checkable
class NetworkPolicyProvider(Protocol):
    """Port for egress firewall rules and extra systemd units."""

    def egress_rules(self) -> tuple[Any, ...]: ...

    def extra_units(self) -> tuple[str, ...]: ...


class DefaultAuthProvider:
    """Fail-closed default authentication provider when no auth plugin is active."""

    def authenticate_request(self, request: Any) -> dict[str, Any] | None:
        return None

    def login_routes(self) -> tuple[Any, ...]:
        return ()

    def verify_step_up(self, request: Any, action: str) -> bool:
        # Why: Step-up verification must never succeed without an active auth provider.
        return False


class DefaultAuthorizationProvider:
    """Fail-closed default authorization provider.

    Why: Privileged, RBAC-gated, step-up, or enterprise-only operations must be
    denied by default when no enterprise authorization provider is registered,
    unless the caller/rule is explicitly local, paired, or public.
    """

    _ALLOWED_DEFAULT_POLICIES = frozenset({"paired", "local", "public"})
    _ALLOWED_RULE_KEYS = frozenset(
        {
            "auth_policy",
            "enterprise_only",
            "min_role",
            "step_up",
            "allow_local_setup",
            "allow_setup_code",
        }
    )

    @classmethod
    def _normalize_rule(cls, rule: Any) -> dict[str, Any] | None:
        from spoolwarden.core.plugins import AccessRule, OpSpec, RouteSpec

        if isinstance(rule, OpSpec):
            rule = rule.access

        if isinstance(rule, AccessRule):
            return {
                "enterprise_only": False,
                "auth_policy": "paired",
                "min_role": rule.min_role,
                "step_up": rule.step_up,
                "allow_local_setup": rule.allow_local_setup,
                "allow_setup_code": rule.allow_setup_code,
            }
        if isinstance(rule, RouteSpec):
            return {
                "enterprise_only": False,
                "auth_policy": rule.auth_policy,
                "min_role": None,
                "step_up": False,
                "allow_local_setup": False,
                "allow_setup_code": False,
            }
        if isinstance(rule, dict):
            if not rule or not set(rule.keys()).issubset(cls._ALLOWED_RULE_KEYS):
                return None
            return {
                "enterprise_only": bool(rule.get("enterprise_only", False)),
                "auth_policy": rule.get("auth_policy", "paired"),
                "min_role": rule.get("min_role"),
                "step_up": bool(rule.get("step_up", False)),
                "allow_local_setup": bool(rule.get("allow_local_setup", False)),
                "allow_setup_code": bool(rule.get("allow_setup_code", False)),
            }
        return None

    def check_api_access(self, caller: dict[str, Any] | None, rule: Any) -> tuple[bool, str]:
        normalized = self._normalize_rule(rule)
        if normalized is None:
            return (False, "unsupported_rule")

        auth_policy = normalized["auth_policy"]
        if not isinstance(auth_policy, str):
            return (False, "unsupported_rule")
        if (
            normalized["enterprise_only"]
            or normalized["min_role"] is not None
            or normalized["step_up"]
            or auth_policy not in self._ALLOWED_DEFAULT_POLICIES
        ):
            return (False, "enterprise_auth_required")

        if auth_policy == "public":
            return (True, "public")
        if auth_policy == "local" and not (
            isinstance(caller, dict) and caller.get("local") is True
        ):
            return (False, "local_required")

        if isinstance(caller, dict):
            if caller.get("setup_code") is True and not normalized["allow_setup_code"]:
                return (False, "setup_code_disabled")
            if caller.get("setup") is True and not normalized["allow_local_setup"]:
                return (False, "local_setup_disabled")
            if caller.get("setup_code") is True:
                return (True, "setup_code")
            if caller.get("setup") is True:
                return (True, "local_setup")

        if auth_policy == "local":
            return (True, "local")
        if isinstance(caller, dict) and (
            caller.get("local") is True or caller.get("paired") is True
        ):
            return (True, "local_or_paired")
        return (False, "authentication_required")

    def check_helper_access(
        self, caller: dict[str, Any] | None, op: str, req: dict[str, Any]
    ) -> tuple[bool, str]:
        """Fail-closed helper access check when no Enterprise authorization provider is active.

        Privileged prefixes/operations (enterprise_*, session_seals_*, cert_*, acme_*, session_unseal,
        restore_host_files, and with_host_files=True) are unconditionally denied even when
        caller={"root": True}.
        """
        if not isinstance(op, str):
            return (False, "invalid_op")
        op = op.strip()
        if not op:
            return (False, "invalid_op")
        if (
            op.startswith(("enterprise_", "session_seals_", "cert_", "acme_"))
            or op in {"session_unseal", "restore_host_files"}
            or (isinstance(req, dict) and req.get("with_host_files") is True)
            or (op == "job" and isinstance(req, dict) and req.get("name") == "restore_host_files")
        ):
            return (False, "enterprise_auth_required")
        if not isinstance(caller, dict):
            return (False, "helper_requires_local_or_root")
        if caller.get("root") is True:
            return (True, "root")
        if caller.get("local") is True and not caller.get("paired"):
            return (True, "local")
        return (False, "helper_requires_local_or_root")


class DefaultStorageProvider:
    """Default local SQLite storage provider descriptor."""

    backend_name: str = "sqlite"

    def open_event_store(self, *args: Any, **kwargs: Any) -> Any:
        return None

    def health_check(self) -> dict[str, Any]:
        return {"backend": self.backend_name, "ok": True}


class DefaultAuditSink:
    """No-op audit sink used when no audit plugin is registered."""

    def emit(self, event_type: str, actor: str, details: dict[str, Any]) -> None:
        return None


class DefaultBackupRestoreGuard:
    """No-op backup/restore guard used when no guard plugin is registered."""

    def pre_restore(self, archive_meta: dict[str, Any]) -> None:
        return None

    def post_restore(self, context: dict[str, Any]) -> None:
        return None


class DefaultNetworkPolicyProvider:
    """Empty network policy provider used when no policy plugin is registered."""

    def egress_rules(self) -> tuple[Any, ...]:
        return ()

    def extra_units(self) -> tuple[str, ...]:
        return ()


_ALL_PORTS: tuple[str, ...] = (
    "auth",
    "authorization",
    "storage",
    "audit_sink",
    "backup_guard",
    "network_policy",
)

_PROTECTED_REGISTRY_ATTRS: frozenset[str] = frozenset(
    {*_ALL_PORTS, *(f"_{port}" for port in _ALL_PORTS), "_sealed", "_owners", "is_sealed", "sealed"}
)


class CoreProviderRegistry:
    """Registry holding the 6 active core provider ports with boot sealing.

    Why: All 6 ports enforce ``trusted=True``, a non-empty ``plugin_id``, and a
    single-authority lock so no rogue, untrusted, or duplicate plugin can
    silently replace policy or handlers. Calling ``seal()`` after plugin
    activation locks the registry against runtime tampering, and
    ``__setattr__``/``__delattr__`` block direct attribute mutation at all times.
    """

    __slots__ = (
        "_auth",
        "_authorization",
        "_storage",
        "_audit_sink",
        "_backup_guard",
        "_network_policy",
        "_owners",
        "_sealed",
    )

    def __init__(self) -> None:
        self._init_defaults()

    def _init_defaults(self) -> None:
        object.__setattr__(self, "_sealed", False)
        object.__setattr__(self, "_owners", {port: None for port in _ALL_PORTS})
        object.__setattr__(self, "_auth", DefaultAuthProvider())
        object.__setattr__(self, "_authorization", DefaultAuthorizationProvider())
        object.__setattr__(self, "_storage", DefaultStorageProvider())
        object.__setattr__(self, "_audit_sink", DefaultAuditSink())
        object.__setattr__(self, "_backup_guard", DefaultBackupRestoreGuard())
        object.__setattr__(self, "_network_policy", DefaultNetworkPolicyProvider())

    def __setattr__(self, name: str, value: Any) -> None:
        if getattr(self, "_sealed", False):
            raise RuntimeError("CoreProviderRegistry is sealed")
        if name in _PROTECTED_REGISTRY_ATTRS:
            raise AttributeError(
                f"Cannot directly set protected attribute {name!r}; use register_*()"
            )
        object.__setattr__(self, name, value)

    def __delattr__(self, name: str) -> None:
        if getattr(self, "_sealed", False):
            raise RuntimeError("CoreProviderRegistry is sealed")
        if name in _PROTECTED_REGISTRY_ATTRS:
            raise AttributeError(f"Cannot directly delete protected attribute {name!r}")
        object.__delattr__(self, name)

    @property
    def auth(self) -> AuthProvider:
        """Return the active ``AuthProvider``."""
        return self._auth

    @property
    def authorization(self) -> AuthorizationProvider:
        """Return the active ``AuthorizationProvider``."""
        return self._authorization

    @property
    def storage(self) -> StorageProvider:
        """Return the active ``StorageProvider``."""
        return self._storage

    @property
    def audit_sink(self) -> AuditSink:
        """Return the active ``AuditSink``."""
        return self._audit_sink

    @property
    def backup_guard(self) -> BackupRestoreGuard:
        """Return the active ``BackupRestoreGuard``."""
        return self._backup_guard

    @property
    def network_policy(self) -> NetworkPolicyProvider:
        """Return the active ``NetworkPolicyProvider``."""
        return self._network_policy

    @property
    def is_sealed(self) -> bool:
        """Return True once boot activation has sealed the registry."""
        return self._sealed

    @property
    def sealed(self) -> bool:
        """Alias for ``is_sealed``."""
        return self._sealed

    def owner_of(self, port: str) -> str | None:
        """Return the ``plugin_id`` that claimed a port, or None."""
        return self._owners.get(port)

    def _require_unsealed(self) -> None:
        # Why: Runtime registration after boot could allow privilege escalation.
        if self._sealed:
            raise RuntimeError("CoreProviderRegistry is sealed")

    def _register_port(
        self,
        port: str,
        provider: Any,
        protocol: type,
        *,
        plugin_id: str,
        trusted: bool,
    ) -> None:
        self._require_unsealed()
        if not isinstance(plugin_id, str) or not plugin_id.strip():
            raise ValueError("plugin_id must be a non-empty string")
        # Why: External/untrusted entry-point plugins must not own core provider ports.
        if trusted is not True:
            raise PermissionError(
                f"Untrusted plugin {plugin_id!r} cannot register port {port!r}"
            )
        if not isinstance(provider, protocol):
            raise TypeError(f"Provider for {port!r} does not implement {protocol.__name__}")
        # Why: Single-authority lock prevents a second plugin from overriding a port.
        existing = self._owners[port]
        if existing is not None:
            raise RuntimeError(
                f"Port {port!r} already registered by {existing!r}; "
                f"cannot override with {plugin_id!r}"
            )
        object.__setattr__(self, f"_{port}", provider)
        self._owners[port] = plugin_id

    def register_auth(
        self, provider: AuthProvider, *, plugin_id: str, trusted: bool = False
    ) -> None:
        """Register the sole trusted ``AuthProvider`` before boot seal."""
        self._register_port("auth", provider, AuthProvider, plugin_id=plugin_id, trusted=trusted)

    def register_authorization(
        self, provider: AuthorizationProvider, *, plugin_id: str, trusted: bool = False
    ) -> None:
        """Register the sole trusted ``AuthorizationProvider`` before boot seal."""
        self._register_port(
            "authorization",
            provider,
            AuthorizationProvider,
            plugin_id=plugin_id,
            trusted=trusted,
        )

    def register_storage(
        self, provider: StorageProvider, *, plugin_id: str, trusted: bool = False
    ) -> None:
        """Register the sole trusted ``StorageProvider`` before boot seal."""
        self._register_port(
            "storage", provider, StorageProvider, plugin_id=plugin_id, trusted=trusted
        )

    def register_audit_sink(
        self, sink: AuditSink, *, plugin_id: str, trusted: bool = False
    ) -> None:
        """Register the sole trusted ``AuditSink`` before boot seal."""
        self._register_port(
            "audit_sink", sink, AuditSink, plugin_id=plugin_id, trusted=trusted
        )

    def register_backup_guard(
        self, guard: BackupRestoreGuard, *, plugin_id: str, trusted: bool = False
    ) -> None:
        """Register the sole trusted ``BackupRestoreGuard`` before boot seal."""
        self._register_port(
            "backup_guard", guard, BackupRestoreGuard, plugin_id=plugin_id, trusted=trusted
        )

    def register_network_policy(
        self, policy: NetworkPolicyProvider, *, plugin_id: str, trusted: bool = False
    ) -> None:
        """Register the sole trusted ``NetworkPolicyProvider`` before boot seal."""
        self._register_port(
            "network_policy",
            policy,
            NetworkPolicyProvider,
            plugin_id=plugin_id,
            trusted=trusted,
        )

    def seal(self) -> None:
        """Lock the registry so no further provider registrations are accepted."""
        object.__setattr__(self, "_sealed", True)

    def reset_for_testing(self) -> None:
        """Reset all providers, ownership locks, and seal state for pytest isolation."""
        if "PYTEST_CURRENT_TEST" not in os.environ:
            raise RuntimeError("reset_for_testing() may only be called under pytest")
        self._init_defaults()


class _PluginRegistryView:
    """Scoped capability wrapper passed to ``HubPlugin.on_activate``.

    Why: Prevents a plugin from calling ``seal()``, ``reset_for_testing()``,
    spoofing ``plugin_id``, or elevating ``trusted=True`` when it was
    discovered as untrusted, and holds no reference to the raw registry.
    """

    __slots__ = ("_plugin_id", "_trusted", "_register_cb")

    def __init__(
        self,
        registry: CoreProviderRegistry,
        *,
        plugin_id: str,
        trusted: bool,
    ) -> None:
        bound_id = plugin_id
        bound_trusted = bool(trusted)

        def register_bound_port(
            port: str,
            provider: Any,
            protocol: type,
        ) -> None:
            registry._register_port(
                port,
                provider,
                protocol,
                plugin_id=bound_id,
                trusted=bound_trusted,
            )

        object.__setattr__(self, "_plugin_id", bound_id)
        object.__setattr__(self, "_trusted", bound_trusted)
        object.__setattr__(self, "_register_cb", register_bound_port)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("_PluginRegistryView is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("_PluginRegistryView is immutable")

    def register_auth(self, provider: AuthProvider) -> None:
        self._register_cb("auth", provider, AuthProvider)

    def register_authorization(self, provider: AuthorizationProvider) -> None:
        self._register_cb("authorization", provider, AuthorizationProvider)

    def register_storage(self, provider: StorageProvider) -> None:
        self._register_cb("storage", provider, StorageProvider)

    def register_audit_sink(self, sink: AuditSink) -> None:
        self._register_cb("audit_sink", sink, AuditSink)

    def register_backup_guard(self, guard: BackupRestoreGuard) -> None:
        self._register_cb("backup_guard", guard, BackupRestoreGuard)

    def register_network_policy(self, policy: NetworkPolicyProvider) -> None:
        self._register_cb("network_policy", policy, NetworkPolicyProvider)


PluginRegistryView = _PluginRegistryView


core_providers = CoreProviderRegistry()


def get_providers() -> CoreProviderRegistry:
    """Return the process-wide ``CoreProviderRegistry`` singleton."""
    return core_providers
