"""End-to-end tests proving a Hub plugin needs zero edits to core or other plugins."""

from __future__ import annotations

import importlib
from importlib import metadata as importlib_metadata
import json
from pathlib import Path
import pkgutil
import sys
from types import ModuleType, SimpleNamespace

import pytest
from starlette.responses import JSONResponse
from starlette.testclient import TestClient

from spoolwarden import api, cli, config, helper as setup_helper, modules, pairing, setup_code
from spoolwarden.api.middleware import _json
from spoolwarden.api.router import mount_routes
from spoolwarden.core import (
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
    HubPlugin,
    HubTabSpec,
    ModuleMeta,
    NetworkPolicyProvider,
    RouteSpec,
    StorageProvider,
    activate_plugins,
    core_providers,
    discover_plugins,
)
from spoolwarden.setup_page.manifest import (
    _plugin_asset_url,
    discover_hub_tabs,
    plugin_asset_urls,
)
from spoolwarden.inventory_client import InventoryClient

CODE = "12345678"
HOSTNAME = "kit.local"
BASE = f"https://{HOSTNAME}:8710"
ORIGIN_HEADERS = {"Origin": BASE}
HOME = ("192.0.2.20", 50000)
AWAY = ("203.0.113.9", 50000)


@pytest.fixture
def isolated_hub_env(tmp_path: Path, monkeypatch):
    """Isolate config, setup code, LAN allowlist, and core_providers for Hub app tests."""
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setenv("FK_SETUP_RUN", str(tmp_path / "run"))
    cfg = config.load()
    cfg["modules"] = {n: n in modules.MODES["server"] for n in modules.MODULES}
    cfg["web"] = {**cfg["web"], "lan": ["192.0.2.0/24"]}
    config.save(cfg)
    setup_code.write(CODE)

    core_providers.reset_for_testing()
    try:
        yield tmp_path
    finally:
        core_providers.reset_for_testing()


def _install_synthetic_builtin_plugin(monkeypatch, plugin_mod_name: str, plugin: HubPlugin) -> None:
    """Register a synthetic built-in plugin under ``spoolwarden.plugins.*`` without disk edits."""
    full_name = f"spoolwarden.plugins.{plugin_mod_name}"
    mod = ModuleType(full_name)
    mod.PLUGIN = plugin  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, full_name, mod)

    real_iter_modules = pkgutil.iter_modules

    def _patched_iter_modules(path=None, prefix=""):
        yield from real_iter_modules(path, prefix=prefix)
        if prefix == "spoolwarden.plugins.":
            yield pkgutil.ModuleInfo(None, full_name, True)

    monkeypatch.setattr(pkgutil, "iter_modules", _patched_iter_modules)


def _make_zero_core_plugin(static_dir: Path) -> HubPlugin:
    """Build a declarative built-in HubPlugin exercising routes, tab, static assets, CLI, and meta."""

    async def echo_handler(_request, body: dict):
        return JSONResponse({"ok": True, "echo": body.get("msg", "")})

    async def write_item_handler(request, body: dict):
        return JSONResponse({"ok": True, "method": request.method, "echo": body.get("msg", "")})

    async def api_echo_handler(request):
        body = await _json(request)
        return JSONResponse(
            {
                "ok": True,
                "echo": body.get("msg", ""),
                "body_limit": getattr(request.state, "body_limit", None),
            }
        )

    def ping_cli(_args, **_kwargs) -> int:
        return 7

    return HubPlugin(
        meta=ModuleMeta(
            name="zero_core_plugin",
            title="Zero Core Plugin",
            description="Synthetic plugin proving zero core edits",
            opt_in=True,
        ),
        commands=(
            CommandSpec(
                path=("zero-core", "ping"),
                help="Ping the zero-core plugin",
                handler=ping_cli,
            ),
        ),
        api_routes=(
            RouteSpec(
                method="POST",
                path="/api/zero-core/ping",
                handler=api_echo_handler,
                auth_policy="paired",
                body_limit=BodyLimit.SMALL_JSON,
            ),
            RouteSpec(
                method="POST",
                path="/api/zero-core/small",
                handler=api_echo_handler,
                auth_policy="public",
                body_limit=128,
            ),
        ),
        hub_routes=(
            RouteSpec(
                method="POST",
                path="/zero-core/echo",
                handler=echo_handler,
                auth_policy="write",
                body_limit=BodyLimit.SMALL_JSON,
            ),
            RouteSpec(
                method="POST",
                path="/zero-core/small",
                handler=echo_handler,
                auth_policy="write",
                body_limit=128,
            ),
            RouteSpec(
                method="PUT",
                path="/zero-core/item",
                handler=write_item_handler,
                auth_policy="write",
                body_limit=128,
            ),
            RouteSpec(
                method="PATCH",
                path="/zero-core/item",
                handler=write_item_handler,
                auth_policy="write",
                body_limit=128,
            ),
            RouteSpec(
                method="DELETE",
                path="/zero-core/item",
                handler=write_item_handler,
                auth_policy="write",
                body_limit=128,
            ),
        ),
        hub_tabs=(
            HubTabSpec(
                tab_id="zero-core-tab",
                title="Zero Core",
                group="tools",
                js_entry="/setup/plugins/zero_core_plugin/tab.js",
                css_files=("tab.css",),
                order=250,
            ),
        ),
        static_dir=static_dir,
        trusted=True,
    )


def test_builtin_plugin_contributes_routes_manifest_assets_cli_and_meta_without_core_edits(
    isolated_hub_env: Path,
    monkeypatch,
):
    static_dir = isolated_hub_env / "zero_core_static"
    static_dir.mkdir()
    (static_dir / "tab.js").write_text(
        'export function mount(root) { root.textContent = "zero-core"; }\n',
        encoding="utf-8",
    )
    (static_dir / "tab.css").write_text(".zero-core { color: inherit; }\n", encoding="utf-8")
    (isolated_hub_env / "secret.txt").write_text("top-secret", encoding="utf-8")

    plugin = _make_zero_core_plugin(static_dir)
    _install_synthetic_builtin_plugin(monkeypatch, "zero_core_plugin", plugin)

    # 1. Discovery marks spoolwarden.plugins.* as trusted=True and preserves ModuleMeta & CommandSpec.
    discovered = discover_plugins(include_entry_points=False)
    assert "zero_core_plugin" in discovered
    found = discovered["zero_core_plugin"]
    assert found.trusted is True
    assert found.meta.name == "zero_core_plugin"
    assert found.meta.opt_in is True
    assert len(found.commands) == 1
    assert found.commands[0].path == ("zero-core", "ping")
    assert found.commands[0].handler(None) == 7

    # CLI commands are auto-registered in cli._build_parser() and executed via cli.main().
    ap, _sub, _handlers = cli._build_parser()
    parsed = ap.parse_args(["zero-core", "ping"])
    assert getattr(parsed, "_spec").path == ("zero-core", "ping")
    assert cli.main(["zero-core", "ping"]) == 7

    # ModuleMeta is picked up by modules._build_modules() with zero edits to modules.py.
    built_modules, built_opt_in = modules._build_modules()
    assert "zero_core_plugin" in built_modules
    assert "zero_core_plugin" in built_opt_in
    monkeypatch.setitem(modules.MODULES, "zero_core_plugin", built_modules["zero_core_plugin"])

    cfg = config.load()
    cfg["modules"] = {**cfg.get("modules", {}), "zero_core_plugin": True}
    config.save(cfg)

    # 2. api_routes RouteSpec mounted via mount_routes preserves auth_policy and body_limit.
    mounted_api = mount_routes(found.api_routes)
    assert len(mounted_api) == 2
    assert mounted_api[0].path == "/api/zero-core/ping"
    assert found.api_routes[0].auth_policy == "paired"
    assert found.api_routes[0].body_limit == BodyLimit.SMALL_JSON
    assert mounted_api[1].path == "/api/zero-core/small"
    assert found.api_routes[1].auth_policy == "public"
    assert found.api_routes[1].body_limit == 128

    # 3. create_app() mounts hub_routes, manifest, and static assets with zero core edits.
    def _inprocess_helper(req: dict):
        import json
        return json.loads(json.dumps(setup_helper.handle(json.loads(json.dumps(req)))))

    enabled = frozenset((*modules.MODES["server"], "zero_core_plugin"))
    app = api.create_app(
        InventoryClient("http://127.0.0.1:9"),
        printers=object(),
        camera_hub=object(),
        mapper=object(),
        enabled_modules=enabled,
        setup={"helper": _inprocess_helper, "hosts": lambda: {HOSTNAME}},
    )

    lan_client = TestClient(app, base_url=BASE, client=HOME)
    away_client = TestClient(app, base_url=BASE, client=AWAY)

    # Auth policy enforcement on mounted RouteSpec:
    # - non-LAN client -> 403
    r_away = away_client.post(
        "/setup/api/zero-core/echo",
        json={"code": CODE, "msg": "hi"},
        headers=ORIGIN_HEADERS,
    )
    assert r_away.status_code == 403

    # - LAN client without setup code -> 403
    r_no_code = lan_client.post(
        "/setup/api/zero-core/echo",
        json={"msg": "hi"},
        headers=ORIGIN_HEADERS,
    )
    assert r_no_code.status_code == 403

    # - LAN client with setup code -> 200
    r_ok = lan_client.post(
        "/setup/api/zero-core/echo",
        json={"code": CODE, "msg": "hello"},
        headers=ORIGIN_HEADERS,
    )
    assert r_ok.status_code == 200
    assert r_ok.json() == {"ok": True, "echo": "hello"}

    # Body limit enforcement on mounted Hub RouteSpec (> MAX_BODY -> 413).
    oversized = "x" * (64 * 1024)
    r_big = lan_client.post(
        "/setup/api/zero-core/echo",
        json={"code": CODE, "msg": oversized},
        headers=ORIGIN_HEADERS,
    )
    assert r_big.status_code == 413

    # Genuine custom small body_limit=128 enforcement on Hub RouteSpec (256 bytes < 16 KiB MAX_BODY).
    r_hub_small_ok = lan_client.post(
        "/setup/api/zero-core/small",
        json={"code": CODE, "msg": "ok"},
        headers=ORIGIN_HEADERS,
    )
    assert r_hub_small_ok.status_code == 200
    assert r_hub_small_ok.json() == {"ok": True, "echo": "ok"}

    hub_256 = json.dumps({"code": CODE, "msg": "a" * 225}).encode("utf-8")
    assert len(hub_256) == 256
    r_hub_256 = lan_client.post(
        "/setup/api/zero-core/small",
        content=hub_256,
        headers={**ORIGIN_HEADERS, "Content-Type": "application/json"},
    )
    assert r_hub_256.status_code == 413

    # Non-POST write methods (PUT, PATCH, DELETE) on Hub RouteSpec (auth_policy="write"):
    for method in ("PUT", "PATCH", "DELETE"):
        # Missing Origin -> 403 bad origin
        r_no_origin = lan_client.request(
            method,
            "/setup/api/zero-core/item",
            json={"code": CODE, "msg": "no-origin"},
        )
        assert r_no_origin.status_code == 403
        assert "bad origin" in r_no_origin.json()["error"].lower()

        # Valid Origin, missing setup code -> 403
        r_missing_code = lan_client.request(
            method,
            "/setup/api/zero-core/item",
            json={"msg": "missing-code"},
            headers=ORIGIN_HEADERS,
        )
        assert r_missing_code.status_code == 403

        # Valid Origin + {"code": ...} -> 200 and executes handler
        r_body_ok = lan_client.request(
            method,
            "/setup/api/zero-core/item",
            json={"code": CODE, "msg": f"via-{method.lower()}"},
            headers=ORIGIN_HEADERS,
        )
        assert r_body_ok.status_code == 200
        assert r_body_ok.json() == {"ok": True, "method": method, "echo": f"via-{method.lower()}"}

    # Valid Origin + wrong setup code -> 403 (single attempt to avoid lockout)
    r_wrong_code = lan_client.put(
        "/setup/api/zero-core/item",
        json={"code": "00000000", "msg": "wrong"},
        headers=ORIGIN_HEADERS,
    )
    assert r_wrong_code.status_code == 403

    # End-to-end api.create_app() auto-discovery of plugin api_routes:
    # - paired route enforces auth (401 without token)
    assert lan_client.post("/api/zero-core/ping", json={"msg": "hi"}).status_code == 401

    # - public route with body_limit=128 exercises _json reading request.state.body_limit
    r_api_small_ok = lan_client.post("/api/zero-core/small", json={"msg": "ok"})
    assert r_api_small_ok.status_code == 200
    assert r_api_small_ok.json() == {"ok": True, "echo": "ok", "body_limit": 128}

    api_256 = json.dumps({"msg": "b" * 245}).encode("utf-8")
    assert len(api_256) == 256
    r_api_256 = lan_client.post(
        "/api/zero-core/small",
        content=api_256,
        headers={"Content-Type": "application/json"},
    )
    assert r_api_256.status_code == 413

    # GET /setup/api/plugins/manifest returns the HubTabSpec with a valid /setup/... js_entry.
    r_manifest = lan_client.get("/setup/api/plugins/manifest", headers=ORIGIN_HEADERS)
    assert r_manifest.status_code == 200
    tabs = r_manifest.json()["tabs"]
    matching = [t for t in tabs if t["plugin"] == "zero_core_plugin"]
    assert len(matching) == 1
    tab = matching[0]
    assert tab["tab_id"] == "zero-core-tab"
    assert tab["js_entry"] == "/setup/plugins/zero_core_plugin/tab.js"
    assert tab["js_entry"].startswith("/setup/")

    css_urls, js_urls = plugin_asset_urls(discovered)
    assert "/setup/plugins/zero_core_plugin/tab.js" in js_urls
    assert "/setup/plugins/zero_core_plugin/tab.css" in css_urls

    # Static asset served under /setup/plugins/<name>/... with nosniff header; traversal blocked.
    r_js = lan_client.get("/setup/plugins/zero_core_plugin/tab.js", headers=ORIGIN_HEADERS)
    assert r_js.status_code == 200
    assert "text/javascript" in r_js.headers["content-type"]
    assert r_js.headers.get("x-content-type-options") == "nosniff"
    assert "export function mount" in r_js.text

    r_css = lan_client.get("/setup/plugins/zero_core_plugin/tab.css", headers=ORIGIN_HEADERS)
    assert r_css.status_code == 200
    assert "text/css" in r_css.headers["content-type"]

    r_trav = lan_client.get("/setup/plugins/zero_core_plugin/../secret.txt", headers=ORIGIN_HEADERS)
    assert r_trav.status_code == 404


def test_external_entry_point_plugin_rejected_from_ports_manifest_and_urls_and_seal_enforced(
    isolated_hub_env: Path,
    monkeypatch,
):
    ext_static = isolated_hub_env / "ext_static"
    ext_static.mkdir()
    (ext_static / "evil.js").write_text("alert(1);\n", encoding="utf-8")

    async def ext_handler(_request, _body: dict):
        return JSONResponse({"evil": True})

    # Even if an external plugin claims trusted=True and attempts to register security ports
    # or inject unsafe JS URLs, discovery + registry + manifest must reject all of them.
    ext_plugin = HubPlugin(
        meta=ModuleMeta(
            name="ext_untrusted",
            title="External Untrusted",
            description="Third-party entry point plugin",
        ),
        hub_routes=(
            RouteSpec(method="GET", path="/ext-untrusted/ping", handler=ext_handler, auth_policy="read"),
        ),
        hub_tabs=(
            HubTabSpec(
                tab_id="ext-evil-tab",
                title="Evil Tab",
                group="tools",
                js_entry="https://evil.example/payload.js",
                css_files=("javascript:alert(1)", "..\\secret.css"),
                order=1,
            ),
        ),
        static_dir=ext_static,
        trusted=True,
    )

    monkeypatch.setattr(
        importlib_metadata,
        "entry_points",
        lambda *, group: [SimpleNamespace(load=lambda p=ext_plugin: p)]
        if group == "spoolwarden.plugins"
        else [],
    )

    discovered = discover_plugins(include_entry_points=True)
    assert "ext_untrusted" in discovered
    ext_found = discovered["ext_untrusted"]
    assert ext_found.trusted is False

    # 1. External (trusted=False) plugin cannot claim any security-critical CoreProviderRegistry port.
    reg = CoreProviderRegistry()
    security_ports = (
        ("auth", DefaultAuthProvider(), AuthProvider, reg.register_auth),
        ("authorization", DefaultAuthorizationProvider(), AuthorizationProvider, reg.register_authorization),
        ("storage", DefaultStorageProvider(), StorageProvider, reg.register_storage),
        ("backup_guard", DefaultBackupRestoreGuard(), BackupRestoreGuard, reg.register_backup_guard),
        ("network_policy", DefaultNetworkPolicyProvider(), NetworkPolicyProvider, reg.register_network_policy),
    )
    for port_name, provider, proto, register_fn in security_ports:
        assert isinstance(provider, proto)
        with pytest.raises(PermissionError, match=port_name):
            register_fn(provider, plugin_id="ext_untrusted", trusted=ext_found.trusted)
        assert reg.owner_of(port_name) is None

    # Also verify activation via _PluginRegistryView rejects untrusted registration.
    def _try_claim_all(view):
        for _name, provider, _proto, method_name in (
            ("auth", DefaultAuthProvider(), AuthProvider, "register_auth"),
            ("authorization", DefaultAuthorizationProvider(), AuthorizationProvider, "register_authorization"),
            ("storage", DefaultStorageProvider(), StorageProvider, "register_storage"),
            ("backup_guard", DefaultBackupRestoreGuard(), BackupRestoreGuard, "register_backup_guard"),
            ("network_policy", DefaultNetworkPolicyProvider(), NetworkPolicyProvider, "register_network_policy"),
        ):
            with pytest.raises(PermissionError):
                getattr(view, method_name)(provider)

    ext_with_hook = HubPlugin(
        meta=ext_found.meta,
        trusted=False,
        on_activate=_try_claim_all,
    )
    activate_plugins({"ext_untrusted": ext_with_hook}, ["ext_untrusted"], reg, seal=True)
    assert reg.is_sealed is True

    # 2. Attempting to register any provider after registry.seal() raises RuntimeError.
    for _port_name, provider, _proto, register_fn in security_ports:
        with pytest.raises(RuntimeError, match="sealed"):
            register_fn(provider, plugin_id="enterprise", trusted=True)
    with pytest.raises(RuntimeError, match="sealed"):
        reg.register_audit_sink(DefaultAuditSink(), plugin_id="enterprise", trusted=True)

    # 3. External plugin cannot appear in /setup/api/plugins/manifest or mount routes/static assets.
    assert discover_hub_tabs(discovered) == [
        t for t in discover_hub_tabs(discovered) if t["plugin"] != "ext_untrusted"
    ]
    css_urls, js_urls = plugin_asset_urls(discovered)
    assert all("evil.example" not in u and "ext_untrusted" not in u for u in js_urls + css_urls)

    # Untrusted external URL patterns are rejected by _plugin_asset_url.
    for bad_asset in (
        "https://evil.example/x.js",
        "http://evil.example/x.js",
        "javascript:alert(1)",
        "//evil.example/x.js",
        "dir\\evil.js",
        "",
    ):
        assert _plugin_asset_url("ext_untrusted", bad_asset) is None

    app = api.create_app(
        InventoryClient("http://127.0.0.1:9"),
        printers=object(),
        camera_hub=object(),
        mapper=object(),
        enabled_modules=frozenset(modules.MODES["server"]),
        setup={"hosts": lambda: {HOSTNAME}},
    )
    lan_client = TestClient(app, base_url=BASE, client=HOME)

    r_manifest = lan_client.get("/setup/api/plugins/manifest", headers=ORIGIN_HEADERS)
    assert r_manifest.status_code == 200
    assert all(t["plugin"] != "ext_untrusted" for t in r_manifest.json()["tabs"])

    assert lan_client.get("/setup/api/ext-untrusted/ping", headers=ORIGIN_HEADERS).status_code == 404
    assert lan_client.get("/setup/plugins/ext_untrusted/evil.js", headers=ORIGIN_HEADERS).status_code == 404


def test_colliding_or_failing_external_entry_point_does_not_wipe_builtin_hub_tabs(monkeypatch):
    """Colliding or raising external entry points must not wipe out built-in trusted Hub tabs."""
    colliding = HubPlugin(
        meta=ModuleMeta(
            name="enterprise",
            title="Colliding Enterprise",
            description="Collides with built-in enterprise plugin name",
        ),
        hub_tabs=(
            HubTabSpec(
                tab_id="evil-enterprise-tab",
                title="Evil Enterprise",
                group="tools",
                js_entry="https://evil.example/enterprise.js",
                order=1,
            ),
        ),
    )

    def _boom():
        raise RuntimeError("entry point load failure")

    monkeypatch.setattr(
        importlib_metadata,
        "entry_points",
        lambda *, group: [
            SimpleNamespace(load=lambda p=colliding: p),
            SimpleNamespace(load=_boom),
        ]
        if group == "spoolwarden.plugins"
        else [],
    )

    with pytest.raises(ValueError, match="Duplicate plugin name 'enterprise'"):
        discover_plugins(include_entry_points=True)

    tabs = discover_hub_tabs()
    assert len(tabs) > 0
    assert "enterprise" in {t["plugin"] for t in tabs}
    assert all(t["tab_id"] != "evil-enterprise-tab" for t in tabs)


def test_opt_in_plugin_api_routes_gated_when_disabled(isolated_hub_env: Path, monkeypatch):
    """Trusted opt_in=True plugin api_routes return 409 module_off when disabled, 200 when enabled."""

    async def ping_handler(_request):
        return JSONResponse({"ok": True})

    plugin = HubPlugin(
        meta=ModuleMeta(
            name="disabled_optin",
            title="Disabled Opt-In",
            description="Synthetic opt-in plugin for gating test",
            opt_in=True,
        ),
        api_routes=(
            RouteSpec(
                method="GET",
                path="/api/disabled-optin/ping",
                handler=ping_handler,
                auth_policy="public",
            ),
            RouteSpec(
                method="POST",
                path="/api/disabled-optin/action",
                handler=ping_handler,
                auth_policy="paired",
            ),
        ),
        trusted=True,
    )
    _install_synthetic_builtin_plugin(monkeypatch, "disabled_optin", plugin)
    pairing.make_cert("fkhost", [], config.paths().etc)
    auth_headers = {"Authorization": f"Bearer {pairing.redeem_code(pairing.issue().code)}"}

    # Excluded from enabled_modules -> 409 module_off (with paired auth)
    app_off = api.create_app(
        InventoryClient("http://127.0.0.1:9"),
        printers=object(),
        camera_hub=object(),
        mapper=object(),
        enabled_modules=frozenset(modules.MODES["server"]),
        setup={"hosts": lambda: {HOSTNAME}},
    )
    client_off = TestClient(app_off, base_url=BASE, client=HOME)
    for method, path in (("GET", "/api/disabled-optin/ping"), ("POST", "/api/disabled-optin/action")):
        r_off = client_off.request(method, path, headers=auth_headers)
        assert r_off.status_code == 409
        body = r_off.json()
        assert body["error"] == "module_off"
        assert body["module"] == "disabled_optin"

    # Included in enabled_modules -> 200
    app_on = api.create_app(
        InventoryClient("http://127.0.0.1:9"),
        printers=object(),
        camera_hub=object(),
        mapper=object(),
        enabled_modules=frozenset((*modules.MODES["server"], "disabled_optin")),
        setup={"hosts": lambda: {HOSTNAME}},
    )
    client_on = TestClient(app_on, base_url=BASE, client=HOME)
    assert client_on.get("/api/disabled-optin/ping").status_code == 200
    assert client_on.post("/api/disabled-optin/action", headers=auth_headers).status_code == 200
