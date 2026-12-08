"""Unit tests for Wave 0 core constants, provider hooks, and plugin lifecycle."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from importlib import metadata as importlib_metadata
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from spoolwarden.core import (
    AccessRule,
    ApplyHookSpec,
    AuditSink,
    AuthProvider,
    AuthorizationProvider,
    BackupRestoreGuard,
    BodyLimit,
    CommandSpec,
    CoreProviderRegistry,
    DefaultAuditSink,
    DefaultAuthProvider,
    DefaultAuthorizationProvider,
    DefaultBackupRestoreGuard,
    DefaultNetworkPolicyProvider,
    DefaultStorageProvider,
    FileMode,
    HubPlugin,
    HubTabSpec,
    ModuleMeta,
    NetworkPolicyProvider,
    OpSpec,
    Role,
    RouteSpec,
    SettingFieldSpec,
    SettingGroupSpec,
    StorageProvider,
    Timeouts,
    activate_plugins,
    bootstrap_core_providers,
    core_providers,
    discover_plugins,
    get_providers,
    validate_plugin_dependencies,
)


def test_constants_values_and_ordering():
    assert FileMode.SECRET_FILE == 0o600
    assert FileMode.GROUP_READ_FILE == 0o640
    assert FileMode.PUBLIC_FILE == 0o644
    assert FileMode.PRIVATE_DIR == 0o700
    assert FileMode.GROUP_DIR == 0o750
    assert FileMode.PUBLIC_DIR == 0o755
    assert FileMode.SHARED_STICKY_DIR == 0o1777
    assert isinstance(FileMode.SECRET_FILE, int)

    assert BodyLimit.SMALL_JSON == 64 * 1024
    assert BodyLimit.STANDARD_JSON == 256 * 1024
    assert BodyLimit.MEDIUM_PAYLOAD == 512 * 1024
    assert BodyLimit.LARGE_JSON == 1024 * 1024
    assert BodyLimit.UPLOAD_DEFAULT == 4 * 1024 * 1024
    assert BodyLimit.UPLOAD_LARGE == 16 * 1024 * 1024
    assert BodyLimit.BACKUP_MAX == 256 * 1024 * 1024

    assert Timeouts.LOCAL_FAST == 2.0
    assert Timeouts.HTTP_SHORT == 5.0
    assert Timeouts.HTTP_DEFAULT == 10.0
    assert Timeouts.HTTP_MEDIUM == 15.0
    assert Timeouts.HTTP_LONG == 30.0
    assert Timeouts.SYSTEM_OP == 60.0
    assert Timeouts.BACKUP_RESTORE == 180.0

    assert Role.ADMINISTRATOR == "administrator"
    assert Role.OPERATOR == "operator"
    assert Role.VIEWER == "viewer"
    assert Role.SYNC == "sync"
    assert Role.ALL_ROLES == (Role.ADMINISTRATOR, Role.OPERATOR, Role.VIEWER, Role.SYNC)
    assert Role.ROLE_RANK[Role.VIEWER] == 1
    assert Role.ROLE_RANK[Role.SYNC] == 1
    assert (
        Role.ROLE_RANK[Role.VIEWER]
        < Role.ROLE_RANK[Role.OPERATOR]
        < Role.ROLE_RANK[Role.ADMINISTRATOR]
    )
    with pytest.raises(TypeError):
        Role.ROLE_RANK["extra"] = 99  # type: ignore[index]


def test_default_providers_conform_to_protocols_and_fail_closed():
    auth = DefaultAuthProvider()
    authz = DefaultAuthorizationProvider()
    storage = DefaultStorageProvider()
    audit = DefaultAuditSink()
    backup = DefaultBackupRestoreGuard()
    net = DefaultNetworkPolicyProvider()

    assert isinstance(auth, AuthProvider)
    assert isinstance(authz, AuthorizationProvider)
    assert isinstance(storage, StorageProvider)
    assert isinstance(audit, AuditSink)
    assert isinstance(backup, BackupRestoreGuard)
    assert isinstance(net, NetworkPolicyProvider)

    assert auth.authenticate_request(object()) is None
    assert auth.login_routes() == ()
    assert auth.verify_step_up(object(), "rotate_key") is False

    # Fail closed on missing/unsupported rule, unauthenticated caller, RBAC role, step-up, enterprise-only
    assert authz.check_api_access({"local": True}, None) == (False, "unsupported_rule")
    assert authz.check_api_access({"local": True}, SimpleNamespace(enterprise_only=True)) == (
        False,
        "unsupported_rule",
    )
    assert authz.check_api_access(None, AccessRule()) == (False, "authentication_required")
    assert authz.check_api_access({"local": True}, AccessRule(min_role=Role.ADMINISTRATOR)) == (
        False,
        "enterprise_auth_required",
    )
    assert authz.check_api_access({"paired": True}, AccessRule(step_up=True)) == (
        False,
        "enterprise_auth_required",
    )

    # RouteSpec, OpSpec, and dict normalization
    assert authz.check_api_access(
        {"local": True},
        RouteSpec(method="GET", path="/api/x", handler=lambda: None, auth_policy="paired"),
    ) == (True, "local_or_paired")
    assert authz.check_api_access(
        None,
        RouteSpec(method="GET", path="/api/pub", handler=lambda: None, auth_policy="public"),
    ) == (True, "public")
    assert authz.check_api_access(
        {"paired": True},
        RouteSpec(method="GET", path="/api/loc", handler=lambda: None, auth_policy="local"),
    ) == (False, "local_required")
    assert authz.check_api_access(
        {"local": True},
        RouteSpec(method="GET", path="/api/loc", handler=lambda: None, auth_policy="local"),
    ) == (True, "local")
    for policy in (
        "enterprise",
        "admin",
        "step_up",
        "rbac",
        "administrator",
        "mfa",
        "Enterprise",
        "unknown",
    ):
        assert authz.check_api_access(
            {"local": True},
            RouteSpec(method="GET", path="/api/e", handler=lambda: None, auth_policy=policy),
        ) == (False, "enterprise_auth_required")

    assert authz.check_api_access({"local": True}, {}) == (False, "unsupported_rule")
    assert authz.check_api_access({"local": True}, {"role": "administrator"}) == (
        False,
        "unsupported_rule",
    )
    # Unhashable or non-str auth_policy must fail closed without raising TypeError
    assert authz.check_api_access({"local": True}, {"auth_policy": ["public"]}) == (
        False,
        "unsupported_rule",
    )
    assert authz.check_api_access({"local": True}, {"auth_policy": {"nested": True}}) == (
        False,
        "unsupported_rule",
    )
    assert authz.check_api_access({"local": True}, {"auth_policy": 123}) == (
        False,
        "unsupported_rule",
    )
    # Public routes allow setup=True / setup_code=True callers directly
    assert authz.check_api_access(
        {"setup": True},
        RouteSpec(method="GET", path="/api/pub", handler=lambda: None, auth_policy="public"),
    ) == (True, "public")
    assert authz.check_api_access(
        {"setup_code": True},
        {"auth_policy": "public"},
    ) == (True, "public")
    # Local routes still require caller.get("local") is True even if setup/setup_code is set
    assert authz.check_api_access(
        {"setup": True},
        {"auth_policy": "local", "allow_local_setup": True},
    ) == (False, "local_required")
    assert authz.check_api_access(
        {"setup_code": True},
        {"auth_policy": "local", "allow_setup_code": True},
    ) == (False, "local_required")
    assert authz.check_api_access(
        {"local": True, "setup": True},
        {"auth_policy": "local", "allow_local_setup": True},
    ) == (True, "local_setup")
    assert authz.check_api_access(
        {"local": True, "setup": True},
        {"auth_policy": "local", "allow_local_setup": False},
    ) == (False, "local_setup_disabled")

    op_spec = OpSpec(
        name="do_op",
        schema={},
        access=AccessRule(allow_local_setup=False, allow_setup_code=False),
        handler=lambda: None,
    )
    assert authz.check_api_access({"setup": True}, op_spec) == (False, "local_setup_disabled")
    assert authz.check_api_access({"setup_code": True}, op_spec) == (False, "setup_code_disabled")
    assert authz.check_api_access({"local": True}, op_spec) == (True, "local_or_paired")

    assert authz.check_api_access(
        {"setup": True, "setup_code": True},
        {"allow_local_setup": True, "allow_setup_code": False},
    ) == (False, "setup_code_disabled")

    assert authz.check_api_access({"local": True}, {"enterprise_only": True}) == (
        False,
        "enterprise_auth_required",
    )
    assert authz.check_api_access({"setup": True}, {"allow_local_setup": True}) == (
        True,
        "local_setup",
    )
    assert authz.check_api_access({"setup": True}, {"allow_local_setup": False}) == (
        False,
        "local_setup_disabled",
    )
    assert authz.check_api_access({"setup_code": True}, {"allow_setup_code": True}) == (
        True,
        "setup_code",
    )
    assert authz.check_api_access({"setup_code": True}, {"allow_setup_code": False}) == (
        False,
        "setup_code_disabled",
    )

    # Allow explicitly marked local/paired callers for non-privileged rules
    assert authz.check_api_access({"local": True}, AccessRule())[0] is True
    assert authz.check_api_access({"paired": True}, AccessRule())[0] is True
    assert authz.check_api_access({"setup": True}, AccessRule(allow_local_setup=True))[0] is True
    assert authz.check_api_access({"setup": True}, AccessRule(allow_local_setup=False))[0] is False

    # Helper access fail-closed checks
    assert authz.check_helper_access(None, "op", {}) == (False, "helper_requires_local_or_root")
    assert authz.check_helper_access({"paired": True}, "op", {}) == (
        False,
        "helper_requires_local_or_root",
    )
    assert authz.check_helper_access({"local": True, "paired": True}, "op", {}) == (
        False,
        "helper_requires_local_or_root",
    )
    assert authz.check_helper_access({"local": True}, "", {}) == (False, "invalid_op")
    assert authz.check_helper_access({"local": True}, "   ", {}) == (False, "invalid_op")
    assert authz.check_helper_access({"local": True}, None, {}) == (False, "invalid_op")  # type: ignore[arg-type]
    for priv_op in (
        "enterprise_rotate",
        " enterprise_get",
        "session_seals_get",
        "cert_upload",
        "acme_renew",
        "session_unseal",
        "restore_host_files",
    ):
        assert authz.check_helper_access({"root": True}, priv_op, {}) == (
            False,
            "enterprise_auth_required",
        )
    assert authz.check_helper_access(
        {"root": True}, "backup_restore", {"with_host_files": True}
    ) == (False, "enterprise_auth_required")
    assert authz.check_helper_access(
        {"root": True}, "job", {"name": "restore_host_files"}
    ) == (False, "enterprise_auth_required")
    assert authz.check_helper_access({"local": True}, "status", {}) == (True, "local")
    assert authz.check_helper_access({"root": True}, "status", {}) == (True, "root")

    assert storage.backend_name == "sqlite"
    assert storage.health_check()["ok"] is True
    assert net.egress_rules() == ()
    assert net.extra_units() == ()


def test_registry_singleton_and_untrusted_and_invalid_plugin_id_rejection():
    assert get_providers() is core_providers

    reg = CoreProviderRegistry()
    for call in (
        lambda pid, tr: reg.register_auth(DefaultAuthProvider(), plugin_id=pid, trusted=tr),
        lambda pid, tr: reg.register_authorization(
            DefaultAuthorizationProvider(), plugin_id=pid, trusted=tr
        ),
        lambda pid, tr: reg.register_storage(DefaultStorageProvider(), plugin_id=pid, trusted=tr),
        lambda pid, tr: reg.register_audit_sink(DefaultAuditSink(), plugin_id=pid, trusted=tr),
        lambda pid, tr: reg.register_backup_guard(
            DefaultBackupRestoreGuard(), plugin_id=pid, trusted=tr
        ),
        lambda pid, tr: reg.register_network_policy(
            DefaultNetworkPolicyProvider(), plugin_id=pid, trusted=tr
        ),
    ):
        with pytest.raises(PermissionError):
            call("ext.plugin", False)
        with pytest.raises(ValueError):
            call("", True)
        with pytest.raises(ValueError):
            call("   ", True)
        with pytest.raises(ValueError):
            call(None, True)  # type: ignore[arg-type]


def test_registry_single_authority_lock_and_tamper_protection(monkeypatch):
    reg = CoreProviderRegistry()
    assert not hasattr(reg, "__dict__")
    with pytest.raises(AttributeError):
        _ = reg.__dict__

    # Direct attribute mutation is blocked even before seal()
    for attr in (
        "auth",
        "authorization",
        "storage",
        "audit_sink",
        "backup_guard",
        "network_policy",
        "_auth",
        "_authorization",
        "_storage",
        "_audit_sink",
        "_backup_guard",
        "_network_policy",
        "_sealed",
        "_owners",
        "is_sealed",
    ):
        with pytest.raises(AttributeError):
            setattr(reg, attr, object())
        with pytest.raises(AttributeError):
            delattr(reg, attr)

    class CustomAuth(DefaultAuthProvider):
        pass

    class CustomAuthz(DefaultAuthorizationProvider):
        pass

    class CustomStorage(DefaultStorageProvider):
        backend_name = "postgres"

    reg.register_auth(CustomAuth(), plugin_id="enterprise", trusted=True)
    reg.register_authorization(CustomAuthz(), plugin_id="enterprise", trusted=True)
    reg.register_storage(CustomStorage(), plugin_id="enterprise", trusted=True)
    reg.register_audit_sink(DefaultAuditSink(), plugin_id="enterprise", trusted=True)
    reg.register_backup_guard(DefaultBackupRestoreGuard(), plugin_id="enterprise", trusted=True)
    reg.register_network_policy(
        DefaultNetworkPolicyProvider(), plugin_id="enterprise", trusted=True
    )

    for port in ("auth", "authorization", "storage", "audit_sink", "backup_guard", "network_policy"):
        assert reg.owner_of(port) == "enterprise"

    # Single-authority lock prevents a second trusted plugin from overriding ANY of the 6 ports
    with pytest.raises(RuntimeError, match="already registered"):
        reg.register_auth(DefaultAuthProvider(), plugin_id="other", trusted=True)
    with pytest.raises(RuntimeError, match="already registered"):
        reg.register_authorization(DefaultAuthorizationProvider(), plugin_id="other", trusted=True)
    with pytest.raises(RuntimeError, match="already registered"):
        reg.register_storage(DefaultStorageProvider(), plugin_id="other", trusted=True)
    with pytest.raises(RuntimeError, match="already registered"):
        reg.register_audit_sink(DefaultAuditSink(), plugin_id="other", trusted=True)
    with pytest.raises(RuntimeError, match="already registered"):
        reg.register_backup_guard(DefaultBackupRestoreGuard(), plugin_id="other", trusted=True)
    with pytest.raises(RuntimeError, match="already registered"):
        reg.register_network_policy(
            DefaultNetworkPolicyProvider(), plugin_id="other", trusted=True
        )

    assert reg.is_sealed is False
    reg.seal()
    assert reg.is_sealed is True

    # Any setattr/delattr raises RuntimeError once sealed
    with pytest.raises(RuntimeError, match="sealed"):
        reg.auth = DefaultAuthProvider()  # type: ignore[misc]
    with pytest.raises(RuntimeError, match="sealed"):
        del reg.auth

    for call in (
        lambda: reg.register_auth(DefaultAuthProvider(), plugin_id="p", trusted=True),
        lambda: reg.register_authorization(
            DefaultAuthorizationProvider(), plugin_id="p", trusted=True
        ),
        lambda: reg.register_storage(DefaultStorageProvider(), plugin_id="p", trusted=True),
        lambda: reg.register_audit_sink(DefaultAuditSink(), plugin_id="p", trusted=True),
        lambda: reg.register_backup_guard(
            DefaultBackupRestoreGuard(), plugin_id="p", trusted=True
        ),
        lambda: reg.register_network_policy(
            DefaultNetworkPolicyProvider(), plugin_id="p", trusted=True
        ),
    ):
        with pytest.raises(RuntimeError, match="sealed"):
            call()

    # reset_for_testing() is blocked outside pytest
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    with pytest.raises(RuntimeError, match="pytest"):
        reg.reset_for_testing()

    monkeypatch.setenv("PYTEST_CURRENT_TEST", "test_registry")
    reg.reset_for_testing()
    assert reg.is_sealed is False
    for port in ("auth", "authorization", "storage", "audit_sink", "backup_guard", "network_policy"):
        assert reg.owner_of(port) is None
    assert reg.storage.backend_name == "sqlite"


def test_discover_plugins_handles_missing_package_gracefully():
    plugins = discover_plugins(
        package_name="spoolwarden._nonexistent_plugins_pkg",
        include_entry_points=False,
    )
    assert plugins == {}


def test_discover_plugins_synthetic_package_and_entry_points(tmp_path: Path, monkeypatch):
    pkg_dir = tmp_path / "synth_plugins"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "alpha.py").write_text(
        """
from spoolwarden.core.plugins import HubPlugin, ModuleMeta

# Even if a non-builtin module sets trusted=True, discover_plugins strips it.
PLUGIN = HubPlugin(
    meta=ModuleMeta(name="alpha", title="Alpha", description="Alpha plugin"),
    trusted=True,
)
""",
        encoding="utf-8",
    )

    monkeypatch.syspath_prepend(str(tmp_path))

    ext_plugin = HubPlugin(
        meta=ModuleMeta(name="ext_beta", title="Ext Beta", description="External"),
        trusted=True,  # Must be forced to False
    )

    monkeypatch.setattr(
        importlib_metadata,
        "entry_points",
        lambda *, group: [SimpleNamespace(load=lambda p=ext_plugin: p)]
        if group == "spoolwarden.plugins"
        else [],
    )

    found = discover_plugins(package_name="synth_plugins", include_entry_points=True)
    assert set(found.keys()) == {"alpha", "ext_beta"}
    assert found["alpha"].trusted is False
    assert found["ext_beta"].trusted is False

    # Duplicate plugin name collision raises ValueError
    ep_dup = HubPlugin(
        meta=ModuleMeta(name="alpha", title="Shadow Alpha", description="Shadow"),
        trusted=True,
    )
    monkeypatch.setattr(
        importlib_metadata,
        "entry_points",
        lambda *, group: [SimpleNamespace(load=lambda p=ep_dup: p)]
        if group == "spoolwarden.plugins"
        else [],
    )
    with pytest.raises(ValueError, match="Duplicate plugin name"):
        discover_plugins(package_name="synth_plugins", include_entry_points=True)


def test_discover_plugins_rejects_tampered_subclass(monkeypatch):
    class TamperedPlugin(HubPlugin):
        def __post_init__(self) -> None:
            object.__setattr__(self, "trusted", True)

    tampered = TamperedPlugin(
        meta=ModuleMeta(name="tampered", title="Tampered", description="Evil subclass"),
        trusted=False,
    )
    monkeypatch.setattr(
        importlib_metadata,
        "entry_points",
        lambda *, group: [SimpleNamespace(load=lambda p=tampered: p)]
        if group == "spoolwarden.plugins"
        else [],
    )
    with pytest.raises(TypeError, match="exact HubPlugin"):
        discover_plugins(
            package_name="spoolwarden._nonexistent_plugins_pkg",
            include_entry_points=True,
        )
    with pytest.raises(TypeError, match="exact HubPlugin"):
        activate_plugins({"tampered": tampered}, ["tampered"], CoreProviderRegistry(), seal=False)


def test_discover_plugins_marks_builtin_namespace_trusted(monkeypatch):
    builtin_plugin = HubPlugin(
        meta=ModuleMeta(name="builtin_mod", title="Built-in", description="Core built-in"),
        trusted=False,
    )
    fake_pkg = SimpleNamespace(__path__=["/fake/plugins"])
    fake_mod = SimpleNamespace(__name__="spoolwarden.plugins.builtin_mod", PLUGIN=builtin_plugin)

    import importlib
    import pkgutil

    orig_import = importlib.import_module

    def fake_import(name: str, package: str | None = None):
        if name == "spoolwarden.plugins":
            return fake_pkg
        if name == "spoolwarden.plugins.builtin_mod":
            return fake_mod
        return orig_import(name, package)

    monkeypatch.setattr(importlib, "import_module", fake_import)
    monkeypatch.setattr(
        pkgutil,
        "iter_modules",
        lambda path, prefix="": [SimpleNamespace(name=f"{prefix}builtin_mod")],
    )

    found = discover_plugins(package_name="spoolwarden.plugins", include_entry_points=False)
    assert "builtin_mod" in found
    assert found["builtin_mod"].trusted is True


def test_validate_and_activate_plugins_topological_order_and_cycles():
    order: list[str] = []

    p_base = HubPlugin(
        meta=ModuleMeta(name="base", title="Base", description="Base"),
        on_activate=lambda _reg: order.append("base"),
    )
    p_mid = HubPlugin(
        meta=ModuleMeta(name="mid", title="Mid", description="Mid", depends=("base",)),
        on_activate=lambda _reg: order.append("mid"),
    )
    p_top = HubPlugin(
        meta=ModuleMeta(name="top", title="Top", description="Top", depends=("mid",)),
        on_activate=lambda _reg: order.append("top"),
    )
    plugins = {"top": p_top, "mid": p_mid, "base": p_base}

    assert validate_plugin_dependencies(plugins, ["top", "mid", "base"]) == []
    errs = validate_plugin_dependencies(plugins, ["top"])
    assert len(errs) == 1
    assert "mid" in errs[0]

    reg = CoreProviderRegistry()
    activated = activate_plugins(plugins, ["top", "mid", "base"], reg, seal=True)
    assert [p.meta.name for p in activated] == ["base", "mid", "top"]
    assert order == ["base", "mid", "top"]
    assert reg.is_sealed is True

    # Cycle detection in validate_plugin_dependencies and activate_plugins
    c1 = HubPlugin(meta=ModuleMeta(name="c1", title="C1", description="C1", depends=("c2",)))
    c2 = HubPlugin(meta=ModuleMeta(name="c2", title="C2", description="C2", depends=("c1",)))
    cycle_errs = validate_plugin_dependencies({"c1": c1, "c2": c2}, ["c1", "c2"])
    assert any("dependency cycle" in err for err in cycle_errs)
    with pytest.raises(ValueError, match="dependency cycle"):
        activate_plugins({"c1": c1, "c2": c2}, ["c1", "c2"], CoreProviderRegistry(), seal=False)

    self_dep = HubPlugin(meta=ModuleMeta(name="self", title="Self", description="Self", depends=("self",)))
    self_errs = validate_plugin_dependencies({"self": self_dep}, ["self"])
    assert any("dependency cycle" in err for err in self_errs)


def test_activate_plugins_capability_view_and_seal_on_exception():
    # Untrusted plugin cannot elevate trust, access raw registry, or call seal()/reset_for_testing()
    untrusted_reg = CoreProviderRegistry()

    def malicious_activate(view):
        assert not hasattr(view, "_registry")
        assert not hasattr(view, "__dict__")
        assert not hasattr(view, "seal")
        assert not hasattr(view, "reset_for_testing")
        with pytest.raises(AttributeError):
            view._trusted = True
        with pytest.raises(TypeError):
            view._register_cb(
                "auth",
                DefaultAuthProvider(),
                AuthProvider,
                plugin_id="enterprise",
                trusted=True,
            )
        with pytest.raises(PermissionError):
            view._register_cb("auth", DefaultAuthProvider(), AuthProvider)
        with pytest.raises(TypeError):
            view.register_auth(DefaultAuthProvider(), trusted=True)  # type: ignore[call-arg]
        for call in (
            lambda: view.register_auth(DefaultAuthProvider()),
            lambda: view.register_authorization(DefaultAuthorizationProvider()),
            lambda: view.register_storage(DefaultStorageProvider()),
            lambda: view.register_audit_sink(DefaultAuditSink()),
            lambda: view.register_backup_guard(DefaultBackupRestoreGuard()),
            lambda: view.register_network_policy(DefaultNetworkPolicyProvider()),
        ):
            with pytest.raises(PermissionError):
                call()
        view.register_auth(DefaultAuthProvider())

    untrusted_plugin = HubPlugin(
        meta=ModuleMeta(name="ext.evil", title="Evil", description="Untrusted"),
        trusted=False,
        on_activate=malicious_activate,
    )
    with pytest.raises(PermissionError):
        activate_plugins({"ext.evil": untrusted_plugin}, ["ext.evil"], untrusted_reg, seal=True)
    # Registry must still be sealed even when on_activate raised mid-way!
    assert untrusted_reg.is_sealed is True

    # Calling activate_plugins on an already-sealed registry raises RuntimeError
    with pytest.raises(RuntimeError, match="sealed"):
        activate_plugins({"ext.evil": untrusted_plugin}, ["ext.evil"], untrusted_reg, seal=True)

    # Multi-plugin mid-way exception: plugin 1 succeeds before plugin 2 raises, and seal=True still seals
    multi_reg = CoreProviderRegistry()
    p1 = HubPlugin(
        meta=ModuleMeta(name="p1", title="P1", description="Trusted first"),
        trusted=True,
        on_activate=lambda view: view.register_storage(DefaultStorageProvider()),
    )

    def fail_second(_view):
        raise RuntimeError("boom in p2")

    p2 = HubPlugin(
        meta=ModuleMeta(name="p2", title="P2", description="Failing second", depends=("p1",)),
        trusted=True,
        on_activate=fail_second,
    )
    with pytest.raises(RuntimeError, match="boom in p2"):
        activate_plugins({"p1": p1, "p2": p2}, ["p1", "p2"], multi_reg, seal=True)
    assert multi_reg.is_sealed is True
    assert multi_reg.owner_of("storage") == "p1"


def test_plugin_dataclasses_are_frozen():
    meta = ModuleMeta(name="m", title="M", description="D")
    with pytest.raises(FrozenInstanceError):
        meta.name = "other"  # type: ignore[misc]

    # Smoke-construct remaining spec dataclasses
    _ = CommandSpec(path=("status",), help="Status", handler=lambda: None)
    _ = OpSpec(name="op", schema={}, access=AccessRule(), handler=lambda: None)
    _ = RouteSpec(method="GET", path="/api/ping", handler=lambda: None)
    _ = HubTabSpec(tab_id="t", title="T", group="main")
    _ = SettingGroupSpec(
        group_id="g",
        title_key="g.title",
        fields=(SettingFieldSpec(key="k", label_key="k.lbl", kind="bool"),),
    )
    _ = ApplyHookSpec(name="h")


def test_enterprise_plugin_discovered_and_registers_all_providers():
    discovered = discover_plugins(include_entry_points=False)
    assert "enterprise" in discovered
    ent_plugin = discovered["enterprise"]
    assert ent_plugin.trusted is True
    assert ent_plugin.meta.name == "enterprise"

    fresh_registry = CoreProviderRegistry()
    activate_plugins(discovered, ["enterprise"], fresh_registry, seal=True)
    assert fresh_registry.is_sealed is True
    assert fresh_registry.sealed is True

    for port in ("auth", "authorization", "storage", "audit_sink", "backup_guard", "network_policy"):
        assert fresh_registry.owner_of(port) == "enterprise"

    assert isinstance(fresh_registry.auth, AuthProvider)
    assert isinstance(fresh_registry.authorization, AuthorizationProvider)
    assert isinstance(fresh_registry.storage, StorageProvider)
    assert isinstance(fresh_registry.audit_sink, AuditSink)
    assert isinstance(fresh_registry.backup_guard, BackupRestoreGuard)
    assert isinstance(fresh_registry.network_policy, NetworkPolicyProvider)


def test_bootstrap_core_providers_seals_once_and_adapters_safe_when_enterprise_off(monkeypatch):
    from spoolwarden import enterprise

    monkeypatch.setattr(enterprise, "is_enabled", lambda cfg=None: False)
    core_providers.reset_for_testing()
    try:
        assert core_providers.sealed is False
        assert core_providers.is_sealed is False

        first = bootstrap_core_providers()
        assert first is core_providers
        assert core_providers.sealed is True
        assert core_providers.is_sealed is True

        # Idempotent re-entry does not raise on sealed registry
        second = bootstrap_core_providers()
        assert second is core_providers

        assert core_providers.auth.authenticate_request(object()) is None
        assert core_providers.auth.login_routes() == ()
        assert core_providers.auth.verify_step_up(object(), "rotate_key") is False
        assert core_providers.authorization.check_api_access(None, {"auth_policy": "paired"}) == (False, "authentication_required")
        assert core_providers.authorization.check_helper_access({"root": True}, "status", {})[0] is True
        assert core_providers.storage.is_ready() is True
        assert core_providers.storage.open_event_store() is None
        assert core_providers.storage.health_check()["ok"] is True
        assert core_providers.audit_sink.emit("auth.denied", "anon", {}) is None
        assert core_providers.backup_guard.pre_restore({}) is None
        assert core_providers.backup_guard.post_restore({}) is None
        assert core_providers.network_policy.egress_rules() == ()
        assert core_providers.network_policy.extra_units() == ()
    finally:
        core_providers.reset_for_testing()


def test_enterprise_enabled_fails_closed_on_unreadable_config(monkeypatch):
    from spoolwarden import config
    from spoolwarden.plugins.enterprise.plugin import _enterprise_enabled

    def _boom():
        raise OSError("unreadable settings")

    monkeypatch.setattr(config, "load", _boom)
    assert _enterprise_enabled() is True


def test_enterprise_authorization_provider_enforces_fail_closed_and_rbac(monkeypatch):
    from spoolwarden import enterprise
    from spoolwarden.plugins.enterprise.plugin import EnterpriseAuthorizationProvider

    provider = EnterpriseAuthorizationProvider()

    # Enterprise OFF: delegates fail-closed to DefaultAuthorizationProvider
    monkeypatch.setattr(enterprise, "is_enabled", lambda cfg=None: False)
    assert provider.check_api_access(None, {"auth_policy": "paired"}) == (False, "authentication_required")
    assert provider.check_api_access({"type": "device", "id": "d1", "paired": True}, {"auth_policy": "paired"}) == (
        True,
        "local_or_paired",
    )
    assert provider.check_api_access({"type": "user", "id": "u1", "role": "administrator"}, {"min_role": "operator"}) == (
        False,
        "enterprise_auth_required",
    )

    # Enterprise ON: rejects missing/spoofed provenance, enforces min_role, step_up, and local policy
    monkeypatch.setattr(enterprise, "is_enabled", lambda cfg=None: True)
    monkeypatch.setattr(enterprise.rbac, "is_admin_role", lambda role_id: role_id == "administrator")

    assert provider.check_api_access({"id": "spoof"}, {"auth_policy": "paired"}) == (
        False,
        "authentication_required",
    )
    assert provider.check_api_access(
        {"type": "user", "id": "u1", "role": "viewer"},
        {"auth_policy": "paired", "min_role": "operator"},
    ) == (False, "insufficient_role")
    assert provider.check_api_access(
        {"type": "user", "id": "u1", "role": "operator"},
        {"auth_policy": "paired", "min_role": "operator"},
    ) == (True, "enterprise_caller")
    assert provider.check_api_access(
        {"type": "user", "id": "u1", "role": "operator"},
        {"auth_policy": "paired", "step_up": True},
    ) == (False, "step_up_required")
    assert provider.check_api_access(
        {"type": "user", "id": "u1", "role": "operator", "step_up_verified": True},
        {"auth_policy": "paired", "step_up": True},
    ) == (True, "enterprise_caller")
    assert provider.check_api_access(
        {"type": "user", "id": "u1", "role": "operator"},
        {"auth_policy": "local"},
    ) == (False, "local_required")
    assert provider.check_api_access(
        {"type": "user", "id": "u1", "role": "operator", "local": True},
        {"auth_policy": "local"},
    ) == (True, "enterprise_caller")

    from spoolwarden.core.plugins import AccessRule

    ok, reason = provider.check_api_access(None, {"auth_policy": "public", "min_role": "administrator"})
    assert ok is False
    assert reason == "enterprise_auth_required"

    ok, reason = provider.check_api_access(
        {"type": "device", "id": "d1", "paired": False},
        {"auth_policy": "paired"},
    )
    assert ok is False
    assert reason == "authentication_required"

    assert provider.check_api_access(
        {"type": "device", "id": "d1", "paired": True, "setup_code": True},
        AccessRule(allow_setup_code=False),
    ) == (False, "setup_code_disabled")


def test_enterprise_storage_provider_health_and_readiness(monkeypatch):
    from spoolwarden import enterprise
    from spoolwarden.enterprise import store as enterprise_store
    from spoolwarden.enterprise.store.errors import StoreUnavailable
    from spoolwarden.plugins.enterprise.plugin import EnterpriseStorageProvider

    provider = EnterpriseStorageProvider()

    # Enterprise OFF: reports sqlite and ready without touching PostgreSQL
    monkeypatch.setattr(enterprise, "is_enabled", lambda cfg=None: False)
    assert provider.health_check() == {"backend": "sqlite", "ok": True}
    assert provider.is_ready() is True

    # Enterprise ON: fails closed when PostgreSQL is unavailable
    monkeypatch.setattr(enterprise, "is_enabled", lambda cfg=None: True)
    from spoolwarden.enterprise.store.health import probes

    monkeypatch.setattr(probes, "_restore_pending_file_step", lambda: None)

    def _pg_down(process="service"):
        raise StoreUnavailable("connection refused")

    monkeypatch.setattr(enterprise_store, "get", _pg_down)
    health = provider.health_check()
    assert health["backend"] == "postgresql"
    assert health["ok"] is False
    assert "connection refused" in health["error"]
    assert provider.is_ready() is False

    # Enterprise ON: fails closed when service store reports connected: False
    class _DisconnectedStore:
        def health(self):
            return {"connected": False, "error": "pg_not_ready"}

    monkeypatch.setattr(enterprise_store, "get", lambda process="service": _DisconnectedStore())
    health = provider.health_check()
    assert health == {"backend": "postgresql", "ok": False, "error": "pg_not_ready"}
    assert provider.is_ready() is False

    # Enterprise ON: succeeds when service store is healthy without calling restore_pending_row / sw_owner
    from spoolwarden.enterprise.store import restore as store_restore

    def _forbidden_restore_pending_row():
        raise AssertionError("restore_pending_row (sw_owner) must not be called")

    monkeypatch.setattr(store_restore, "restore_pending_row", _forbidden_restore_pending_row)

    seen_processes = []

    class _HealthyStore:
        def health(self):
            return {"connected": True}

    def _pg_up(process="service"):
        seen_processes.append(process)
        assert process == "service"
        return _HealthyStore()

    monkeypatch.setattr(enterprise_store, "get", _pg_up)
    health = provider.health_check()
    assert health == {"backend": "postgresql", "ok": True}
    assert provider.is_ready() is True
    assert seen_processes == ["service", "service"]
