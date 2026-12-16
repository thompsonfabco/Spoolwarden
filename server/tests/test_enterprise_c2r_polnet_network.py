"""The network controls in a database outage and the home-network gate's policy read (RG-007, RG-008, RG-034).

- RG-007: with no network-lkg.xml (an upgraded Hub before any policy save, or a zip restore) and the store down, the
  admin allow-list and the trusted proxies are unknown: admin paths are refused and a forwarded request has no
  address, never "every address" or "no proxies". `modules apply` writes the file.
- RG-008: with the store down the server takes `mtls_enabled` from the last known network policy, not from whether
  `mtls_ca.pem` exists (the same file holds any CA bundle).
- RG-034: `_lan` reads no policy itself: the read is cached with the trusted proxies and refreshed in a worker thread,
  never on the event loop.
"""
from __future__ import annotations

import asyncio
import ssl

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.testclient import TestClient

from spoolwarden import cli, config, pairing, helper as setup_helper, setup_page
from spoolwarden import apply
from spoolwarden.cli import context
from spoolwarden.enterprise import policy
from spoolwarden.enterprise.auth.signin import factor_dispatch as signin_fd
from spoolwarden.enterprise.store import break_glass, network_lkg
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.setup_page import SetupPage

BASE = "https://workshop-hub:8710"


@pytest.fixture
def ent_on(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    return tmp_path


def _store_down(monkeypatch):
    def down(*a, **k):
        raise StoreUnavailable("the Enterprise database is unreachable", reason="unreachable")
    monkeypatch.setattr(policy, "load_policy", down)
    monkeypatch.setattr(policy, "get_toggles", down)


def _req(peer: str, xff: str | None = None) -> Request:
    headers = [(b"host", b"workshop-hub")] + ([(b"x-forwarded-for", xff.encode())] if xff else [])
    return Request({"type": "http", "method": "GET", "path": "/setup/api/x", "headers": headers,
                    "client": (peer, 40000), "query_string": b""})


# ---------------------------------------------------------------- RG-007


def test_rg007_no_last_known_file_refuses_admin_paths_under_break_glass(ent_on, monkeypatch):
    """B-145's stated test: with network-lkg.xml unlinked, `_load_admin_allowlist()` under break-glass is not [].
    Before: it was [], which allows every address."""
    break_glass.set_login_off(reason="database down", actor="pytest")
    assert network_lkg.read() is None
    _store_down(monkeypatch)
    # D125: no HTTP fallback. The last-known policy remains conservative on its own.
    with pytest.raises(StoreUnavailable):
        setup_page._load_admin_allowlist()
    allowlist = network_lkg.fallback()["admin_allowlist"]
    assert allowlist is None and allowlist != []
    assert SetupPage._admin_ip_allowed(_req("192.168.1.20"), allowlist) is False
    assert network_lkg.fallback()["trusted_proxies"] is None


def test_rg007_no_last_known_file_leaves_the_proxies_unknown(ent_on, monkeypatch):
    """Before: the proxies were [] (none), so the listed reverse proxy's address became every client's address."""
    _store_down(monkeypatch)
    setup_page._proxy_cache.update({"until": 0.0, "nets": None, "last": None})
    assert SetupPage._effective_client_ip(_req("10.0.0.5", "203.0.113.50")) == ""
    assert SetupPage._effective_client_ip(_req("192.168.1.20")) == "192.168.1.20"     # not forwarded: its own


def test_rg007_the_last_known_file_still_holds_through_the_outage(ent_on, monkeypatch):
    network_lkg.write({"toggles": {}, "network": {"admin_allowlist": ["10.9.0.0/16"], "trusted_proxies": ["10.0.0.0/8"]}})
    break_glass.set_login_off(reason="database down", actor="pytest")
    _store_down(monkeypatch)
    with pytest.raises(StoreUnavailable):
        setup_page._load_admin_allowlist()
    assert network_lkg.fallback()["admin_allowlist"] == ["10.9.0.0/16"]
    setup_page._proxy_cache.update({"until": 0.0, "nets": None, "last": None})
    assert SetupPage._effective_client_ip(_req("10.0.0.5", "203.0.113.50")) == "203.0.113.50"


def test_rg007_the_hub_page_refuses_an_admin_path_with_the_allow_list_unknown(ent_on, monkeypatch):
    """Before: the guard read [] and let every address through to the admin path."""
    break_glass.set_login_off(reason="database down", actor="pytest")
    _store_down(monkeypatch)
    page = SetupPage(helper=setup_helper.handle, hosts=lambda: {"workshop-hub"})
    c = TestClient(Starlette(routes=page.routes()), client=("192.168.1.20", 1234), base_url=BASE)
    r = c.post("/setup/api/printers", json={}, headers={"Origin": BASE})
    assert r.status_code == 503 and r.json().get("error") == "ent_db_unavailable", (r.status_code, r.text[:200])


def test_rg007_modules_apply_writes_the_last_known_network_policy(ent_on, monkeypatch, capsys):
    """An upgraded Hub has no network-lkg.xml until a policy save; the installer's `modules apply` now writes it.
    Before: nothing wrote it on apply or upgrade."""
    monkeypatch.setattr(cli.context, "_require_root", lambda: True)
    monkeypatch.setattr(apply, "plan", lambda cfg: [])
    monkeypatch.setattr(apply, "execute", lambda actions, step=None: None)
    monkeypatch.setattr(apply, "finish", lambda cfg, pairing=True: None)
    pol = policy._normalize_policy({"network": {"admin_allowlist": ["10.9.0.0/16"], "trusted_proxies": ["10.0.0.0/8"]},
                                    "toggles": {"mtls_enabled": True}})
    seen: list[dict] = []
    monkeypatch.setattr(policy, "load_policy", lambda **kw: seen.append(kw) or pol)
    assert network_lkg.read() is None
    assert context._run_apply(pairing=False) == 0, capsys.readouterr().err
    assert seen and seen[0].get("apply_break_glass") is False
    assert network_lkg.read() == {"mtls_enabled": True, "admin_allowlist": ["10.9.0.0/16"],
                                  "trusted_proxies": ["10.0.0.0/8"]}


def test_rg007_modules_apply_with_the_store_down_leaves_the_file(ent_on, monkeypatch, capsys):
    monkeypatch.setattr(cli.context, "_require_root", lambda: True)
    monkeypatch.setattr(apply, "plan", lambda cfg: [])
    monkeypatch.setattr(apply, "execute", lambda actions, step=None: None)
    monkeypatch.setattr(apply, "finish", lambda cfg, pairing=True: None)
    network_lkg.write({"toggles": {}, "network": {"admin_allowlist": ["10.9.0.0/16"]}})
    _store_down(monkeypatch)
    assert context._run_apply(pairing=False) == 0
    assert network_lkg.read()["admin_allowlist"] == ["10.9.0.0/16"]
    assert "not written" in capsys.readouterr().err


def test_rg007_modules_apply_on_a_base_install_writes_nothing(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    config.save({"placement": {"box_count": 2}, "modules": {"server": True}})
    monkeypatch.setattr(cli.context, "_require_root", lambda: True)
    monkeypatch.setattr(apply, "plan", lambda cfg: [])
    monkeypatch.setattr(apply, "execute", lambda actions, step=None: None)
    monkeypatch.setattr(apply, "finish", lambda cfg, pairing=True: None)
    reads: list[int] = []
    monkeypatch.setattr(policy, "load_policy", lambda **kw: reads.append(1) or {})
    assert context._run_apply(pairing=False) == 0
    assert reads == [] and not (tmp_path / "etc" / "enterprise").exists()


# ---------------------------------------------------------------- RG-008


def _serve_with_store_down(monkeypatch):
    from spoolwarden import __main__ as kit_main
    monkeypatch.setattr(signin_fd, "_spool_store_state", lambda down, reason: None)
    monkeypatch.setitem(signin_fd._STORE_STATE, "down", False)
    _store_down(monkeypatch)
    return kit_main.serve_options(config.load(), config.paths().etc)


def _ca_file() -> None:
    etc = config.paths().etc
    (etc / "enterprise").mkdir(parents=True, exist_ok=True)
    (etc / "enterprise" / "mtls_ca.pem").write_text("-----BEGIN CERTIFICATE-----\nX\n-----END CERTIFICATE-----\n")


def test_rg008_a_ca_bundle_with_mtls_off_does_not_require_client_certificates(ent_on, monkeypatch):
    """B-151's stated test: a CA file plus a last known network policy with mTLS off gives no ssl_cert_reqs.
    Before: client certificates were required whenever mtls_ca.pem existed (an LDAPS or OIDC CA bundle)."""
    _ca_file()
    network_lkg.write({"toggles": {"mtls_enabled": False}, "network": {}})
    opts = _serve_with_store_down(monkeypatch)
    assert "ssl_cert_reqs" not in opts and "ssl_ca_certs" not in opts


def test_rg008_the_last_known_mtls_on_keeps_client_certificates_required(ent_on, monkeypatch):
    _ca_file()
    network_lkg.write({"toggles": {"mtls_enabled": True}, "network": {}})
    opts = _serve_with_store_down(monkeypatch)
    assert opts["ssl_cert_reqs"] == ssl.CERT_REQUIRED


def test_rg008_no_last_known_file_keeps_the_ca_rule(ent_on, monkeypatch):
    _ca_file()
    opts = _serve_with_store_down(monkeypatch)
    assert opts["ssl_cert_reqs"] == ssl.CERT_REQUIRED


def test_rg008_the_last_known_mtls_on_without_the_ca_refuses_to_start(ent_on, monkeypatch):
    network_lkg.write({"toggles": {"mtls_enabled": True}, "network": {}})
    with pytest.raises(RuntimeError, match="mtls_ca.pem"):
        _serve_with_store_down(monkeypatch)


# ---------------------------------------------------------------- RG-034


def test_rg034_the_home_network_gate_reads_no_policy_itself(ent_on, monkeypatch):
    """Before: every `_lan` call (every guarded route and asset) read the policy from PostgreSQL."""
    reads: list[int] = []
    pol = policy._normalize_policy({})
    monkeypatch.setattr(policy, "load_policy", lambda *a, **k: reads.append(1) or pol)
    page = SetupPage.__new__(SetupPage)
    setup_page.trusted_proxy_nets()                 # the refresh a route runs in a worker thread first
    reads.clear()
    for _ in range(5):
        assert page._lan(_req("192.168.1.20")) is True
    assert reads == []


def test_rg034_the_gate_still_refuses_on_an_unreadable_policy(ent_on, monkeypatch):
    def corrupt(*a, **k):
        raise policy.PolicyError("corrupt")
    monkeypatch.setattr(policy, "load_policy", corrupt)
    page = SetupPage.__new__(SetupPage)
    assert page._lan(_req("192.168.1.20")) is False


def test_rg034_the_gate_raises_store_down_without_break_glass(ent_on, monkeypatch):
    _store_down(monkeypatch)
    page = SetupPage.__new__(SetupPage)
    with pytest.raises(StoreUnavailable):
        page._lan(_req("192.168.1.20"))
    break_glass.set_login_off(reason="database down", actor="pytest")
    setup_page._proxy_cache["until"] = 0.0
    with pytest.raises(StoreUnavailable):
        page._lan(_req("192.168.1.20"))


@pytest.mark.parametrize("path", ["/setup/setup.css", "/setup", "/setup/api/printers"])
def test_rg034_no_policy_read_on_the_event_loop(ent_on, monkeypatch, path):
    """Before: the page and the assets read the policy synchronously on the event loop."""
    on_loop: list[bool] = []
    pol = policy._normalize_policy({})

    def load(*a, **k):
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return pol
    monkeypatch.setattr(policy, "load_policy", load)
    page = SetupPage(helper=setup_helper.handle, hosts=lambda: {"workshop-hub"})
    c = TestClient(Starlette(routes=page.routes()), client=("192.168.1.20", 1234), base_url=BASE)
    if path.startswith("/setup/api/"):
        c.post(path, json={}, headers={"Origin": BASE})
    else:
        c.get(path)
    assert on_loop and True not in on_loop, on_loop


def test_rg034_reads_are_cached_between_requests(ent_on, monkeypatch):
    reads: list[int] = []
    pol = policy._normalize_policy({})
    monkeypatch.setattr(policy, "load_policy", lambda *a, **k: reads.append(1) or pol)
    page = SetupPage(helper=setup_helper.handle, hosts=lambda: {"workshop-hub"})
    c = TestClient(Starlette(routes=page.routes()), client=("192.168.1.20", 1234), base_url=BASE)
    for _ in range(4):
        assert c.get("/setup/setup.css").status_code == 200
    assert len(reads) == 1


def test_rg034_module_off_reads_nothing(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    config.save({"placement": {"box_count": 2}, "modules": {"server": True}})
    reads: list[int] = []
    monkeypatch.setattr(policy, "load_policy", lambda *a, **k: reads.append(1) or {})
    page = SetupPage.__new__(SetupPage)
    assert page._lan(_req("192.168.1.20")) is True
    assert setup_page.policy_read_state() == (None, False)
    assert reads == []
