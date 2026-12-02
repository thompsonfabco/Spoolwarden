"""Core contracts, constants, provider ports, and plugin lifecycle for Spoolwarden.

What lives here & how to extend:
    Re-exports the stable Wave 0 core API from ``constants``, ``hooks``, and
    ``plugins``. New core modules should be re-exported here via ``__all__``
    only when they form part of the stable plugin/core boundary.
"""

from __future__ import annotations

from filament_kit.core.constants import BodyLimit, FileMode, Role, Timeouts
from filament_kit.core.hooks import (
    AuditSink,
    AuthProvider,
    AuthorizationProvider,
    BackupRestoreGuard,
    CoreProviderRegistry,
    DefaultAuditSink,
    DefaultAuthProvider,
    DefaultAuthorizationProvider,
    DefaultBackupRestoreGuard,
    DefaultNetworkPolicyProvider,
    DefaultStorageProvider,
    NetworkPolicyProvider,
    PluginRegistryView,
    StorageProvider,
    core_providers,
    get_providers,
)
from filament_kit.core.plugins import (
    AccessRule,
    ApplyHookSpec,
    CommandSpec,
    HubPlugin,
    HubTabSpec,
    ModuleMeta,
    OpSpec,
    RouteSpec,
    SettingFieldSpec,
    SettingGroupSpec,
    activate_plugins,
    bootstrap_core_providers,
    discover_plugins,
    validate_plugin_dependencies,
)

__all__ = [
    "AccessRule",
    "ApplyHookSpec",
    "AuditSink",
    "AuthProvider",
    "AuthorizationProvider",
    "BackupRestoreGuard",
    "BodyLimit",
    "CommandSpec",
    "CoreProviderRegistry",
    "DefaultAuditSink",
    "DefaultAuthProvider",
    "DefaultAuthorizationProvider",
    "DefaultBackupRestoreGuard",
    "DefaultNetworkPolicyProvider",
    "DefaultStorageProvider",
    "FileMode",
    "HubPlugin",
    "HubTabSpec",
    "ModuleMeta",
    "NetworkPolicyProvider",
    "OpSpec",
    "PluginRegistryView",
    "Role",
    "RouteSpec",
    "SettingFieldSpec",
    "SettingGroupSpec",
    "StorageProvider",
    "Timeouts",
    "activate_plugins",
    "bootstrap_core_providers",
    "core_providers",
    "discover_plugins",
    "get_providers",
    "validate_plugin_dependencies",
]
