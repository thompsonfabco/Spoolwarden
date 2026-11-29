"""Enterprise egress, device roles, the no-skip guard and the release gate (cycle 2, group g).

P10 (F-082, F-096): one address-class filter, egress.refused_address, for every enterprise egress address: the proxy
parser, the proxy's resolved address at connect time, a literal address a client connects to, and the addresses the
drop-in allows; the drop-in is rewritten at each apply and hourly by filament-kit-egress.timer, with an audit event when
its addresses change. F-110: a same-host reverse proxy left out of the trusted proxies is a status row. F-081 / I17 and
F-109: no device role is administrator-class, an administrator-class role meets the admin allow-list for every device
kind, and the web, intake, station and command-line kinds refuse one. F-083: the no-skip guard. F-118: the enterprise
lock never downgrades the base install. F-119: the release jobs need the server tests.
"""
from __future__ import annotations

import ast
import os
import re
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.datastructures import Headers
from starlette.testclient import TestClient
from test_console_core import owned  # noqa: F401
from test_setup_page import env  # noqa: F401

from filament_kit import apply, cli, config, event_sink, hub_view, modules, pairing, status
from filament_kit.api import create_app
from filament_kit.enterprise import egress, policy, rbac, users
from filament_kit.setup_page import SetupPage
from filament_kit.spoolman import Spoolman

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "server" / "filament_kit"
ADMIN_PW = "Tq7-zebra-lantern-91"


def _pol(**over) -> dict:
    pol = policy._normalize_policy({})
    for section, values in over.items():
        pol[section].update(values)
    return pol


# ---------------------------------------------------------------- F-082: the egress proxy address

REFUSED_PROXIES = ["169.254.169.254:80", "127.0.0.1:3128", "127.1:3128", "0x7f000001:3128", "2130706433:3128",
                   "0177.0.0.1:3128", "[::1]:3128", "localhost:3128", "proxy.localhost:3128", "[fe80::1]:3128",
                   "224.0.0.1:3128", "255.255.255.255:3128", "[::ffff:169.254.169.254]:80", "100.100.100.200:80",
                   "[fd00:ec2::254]:80", "168.63.129.16:80", "[64:ff9b::7f00:1]:3128"]


@pytest.mark.parametrize("value", REFUSED_PROXIES)
def test_the_egress_proxy_refuses_loopback_link_local_multicast_and_metadata(value):
    """Reviewer A: parse_proxy("169.254.169.254:80") was accepted, put into the unit's allow-list and sent CONNECT."""
    with pytest.raises(ValueError):
        egress.parse_proxy(value)
    with pytest.raises(policy.PolicyError, match="egress_proxy"):
        policy._normalize_policy({"network": {"egress_proxy": value}})


@pytest.mark.parametrize("value", ["10.0.0.5:3128", "proxy.corp:3128", "[2001:db8::5]:8080", "192.0.2.10:3128"])
def test_a_proxy_on_the_company_network_stays_allowed(value):
    assert egress.parse_proxy(value) is not None


def _record_connects(monkeypatch):
    seen = []

    def record(address, *a, **k):
        seen.append(address)
        raise OSError("recorded")
    monkeypatch.setattr(socket, "create_connection", record)
    return seen


def test_a_proxy_name_that_resolves_to_a_metadata_address_gets_no_connection(monkeypatch):
    """A proxy given by name: the DNS answer is filtered too, so a name pointed at 169.254.169.254 reaches nothing."""
    policy.save_policy(_pol(network={"egress_proxy": "proxy.corp:3128"}))
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 0)),
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 0, 0, 0))])
    seen = _record_connects(monkeypatch)
    with pytest.raises(OSError) as e:
        egress.create_connection(("idp.example.com", 443), 5)
    assert seen == [] and "169.254.169.254" in str(e.value), (seen, e.value)


def test_a_proxy_name_connects_to_its_first_allowed_address(monkeypatch):
    policy.save_policy(_pol(network={"egress_proxy": "proxy.corp:3128"}))
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.20.30.40", 0))])
    seen = _record_connects(monkeypatch)
    with pytest.raises(OSError, match="recorded"):
        egress.create_connection(("idp.example.com", 443), 5)
    assert seen == [("10.20.30.40", 3128)]


@pytest.mark.parametrize("host", ["169.254.169.254", "127.0.0.1", "0x7f000001", "::1", "fe80::1", "224.0.0.1",
                                  "::ffff:169.254.169.254"])
def test_a_literal_address_of_a_refused_class_gets_no_direct_connection(host, monkeypatch):
    seen = _record_connects(monkeypatch)
    with pytest.raises(egress.EgressError):
        egress.create_connection((host, 443), 5, proxy=None)
    assert seen == []


# ---------------------------------------------------------------- F-096: resolved names in the drop-in

REFUSED_ANSWERS = ["169.254.169.254", "127.0.0.1", "::1", "fe80::1", "ff02::1", "fd00:ec2::254", "0.0.0.0", "::",
                   "::ffff:127.0.0.1", "100.100.100.200"]


def test_a_name_resolving_to_a_metadata_address_is_left_out_of_the_drop_in():
    """Reviewer B: a DNS answer (or a host in the IdP's discovery document) could add 169.254.169.254."""
    pol = _pol(toggles={"ldap_sso": True, "oidc_sso": True}, ldap={"url": "ldaps://dc.corp.example"},
               oidc={"issuer_url": "https://login.example.com"})
    table = {"dc.corp.example": ["10.1.1.1", *REFUSED_ANSWERS], "login.example.com": ["198.51.100.1"],
             "jwks.evil.example": ["169.254.169.254"]}
    text, notes = apply.enterprise_egress_text(pol, resolve=lambda h: table[h],
                                               discover=lambda i: {"jwks_uri": "https://jwks.evil.example/k"})
    allow = apply.egress_allowed(text)
    assert allow == ["10.1.1.1", "198.51.100.1"], allow
    assert any("169.254.169.254 (link-local)" in n for n in notes), notes
    assert any("jwks.evil.example" in n for n in notes), notes


def test_only_refused_addresses_mean_no_drop_in():
    pol = _pol(toggles={"siem_forwarding": True}, siem={"syslog_host": "siem.example.net"})
    text, notes = apply.enterprise_egress_text(pol, resolve=lambda h: ["169.254.169.254", "127.0.0.1"])
    assert text is None and notes


def test_the_drop_in_is_refreshed_hourly_by_a_root_timer_of_the_enterprise_module():
    """Before: only `modules apply` or `enterprise egress` rewrote it, so an endpoint that moved stopped working."""
    timer = (ROOT / "install/systemd/filament-kit-egress.timer").read_text(encoding="utf-8")
    svc = (ROOT / "install/systemd/filament-kit-egress.service").read_text(encoding="utf-8")
    assert "OnUnitActiveSec=1h" in timer and "WantedBy=timers.target" in timer
    assert "ExecStart=/opt/filament-kit/venv/bin/filament-kit enterprise egress --scheduled" in svc
    assert not re.search(r"^User=", svc, re.M)           # root: it writes the drop-in under /etc/systemd/system
    assert modules.MODULES["enterprise"].units == ("filament-kit-egress.timer",)
    assert apply._unit_files("filament-kit-egress.timer") == ["filament-kit-egress.timer",
                                                              "filament-kit-egress.service"]
    hub = {n: n in modules.MODES["server"] for n in modules.MODULES}
    cfg = config._merge(config.DEFAULTS, {"modules": {**hub, "enterprise": True}})
    acts = [(a.kind, a.arg) for a in apply.plan(cfg)]
    assert ("install_unit", "filament-kit-egress.timer") in acts and ("install_unit", "filament-kit-egress.service") in acts
    assert ("enable", "filament-kit-egress.timer") in acts
    assert acts.index(("enable", "filament-kit-egress.timer")) > acts.index(("daemon_reload", ""))
    off = [(a.kind, a.arg) for a in apply.plan(config._merge(config.DEFAULTS, {"modules": {**hub, "enterprise": False}}))]
    assert ("disable", "filament-kit-egress.timer") in off
    units_line = next(ln for ln in (ROOT / "install/uninstall.sh").read_text(encoding="utf-8").splitlines()
                      if ln.strip().startswith('UNITS="filament-kit'))
    assert "filament-kit-egress.timer" in units_line and "filament-kit-egress.service" in units_line


def test_a_change_of_the_allowed_addresses_is_an_audit_event(tmp_path, monkeypatch):
    events = []
    monkeypatch.setattr(event_sink, "emit_stored", lambda kind, subject, data=None, **k: events.append((kind, data)))
    policy.save_policy(_pol(toggles={"ldap_sso": True}, ldap={"url": "ldaps://dc.corp.example"}))
    ex = apply._Exec(lambda cmd: None, tmp_path, tmp_path)
    monkeypatch.setattr(ex, "dry", False)
    answer = {"dc.corp.example": ["10.1.1.1"]}
    assert apply._write_enterprise_egress(ex, True, resolve=lambda h: answer[h], discover=False)
    assert apply._write_enterprise_egress(ex, True, resolve=lambda h: answer[h], discover=False) is False
    answer["dc.corp.example"] = ["10.1.1.2"]
    assert apply._write_enterprise_egress(ex, True, resolve=lambda h: answer[h], discover=False)
    kinds = [(k, d["setting"], d["changes"]) for k, d in events]
    assert kinds == [("enterprise.policy_changed", "egress_addresses", "IPAddressAllow: none -> 10.1.1.1"),
                     ("enterprise.policy_changed", "egress_addresses", "IPAddressAllow: 10.1.1.1 -> 10.1.1.2")], kinds


def test_the_timer_run_says_nothing_when_nothing_changed(monkeypatch, capsys):
    c = config.load()
    c.setdefault("modules", {})["enterprise"] = True
    config.save(c)
    audits = []
    monkeypatch.setattr(cli, "_enterprise_audit", lambda kind, data: audits.append(kind))
    runs = []
    monkeypatch.setattr(apply, "refresh_enterprise_egress", lambda **k: runs.append(1) or False)
    ap, _ = cli._build_parser()
    args = ap.parse_args(["enterprise", "egress", "--scheduled"])
    assert cli._enterprise_egress(args, policy) == 0
    assert runs == [1] and audits == []                   # an unchanged hourly run writes no event
    assert cli._cli_actor(args) == "hub"


# ---------------------------------------------------------------- P10: every egress address passes the one filter

FILTER_CALLS = {"refused_address", "_refuse_literal", "proxy_address"}
# (file, function) -> why its addresses need no filter call of its own
ROUTED = {
    ("enterprise/acme_client.py", "_resolve_and_pin_ip"): "pins an address it connects to through egress.create_connection",
    ("enterprise/oidc_auth.py", "_resolve_and_pin_ip"): "pins an address it connects to through egress.create_connection",
    ("enterprise/siem.py", "_validate_syslog_host"): "pins an address it connects to through egress.create_connection",
    ("enterprise/siem.py", "_validate_webhook_url"): "pins an address it connects to through egress.create_connection",
    ("apply.py", "default_resolve"): "the resolver: enterprise_egress_text filters each answer it gives",
    ("enterprise/egress.py", "proxy_from_policy"): "parse_proxy, which filters",
    ("enterprise/egress.py", "current_proxy"): "proxy_from_policy, which filters",
    ("enterprise/egress.py", "via_proxy"): "only asks whether a proxy is set",
    ("enterprise/policy.py", "_normalize_policy"): "parse_proxy, which filters",
    ("setup_helper.py", "_egress_inputs"): "compares what the drop-in is made from; no address",
}
# (file, function) that produce egress addresses and must call the filter themselves
FILTERED = {("enterprise/egress.py", "parse_proxy"), ("enterprise/egress.py", "proxy_address"),
            ("enterprise/egress.py", "create_connection"), ("enterprise/egress.py", "_refuse_literal"),
            ("apply.py", "enterprise_egress_text")}
_SOCKET_CALLS = {"getaddrinfo", "gethostbyname", "gethostbyname_ex", "create_connection"}
_EGRESS_SOURCES = {"endpoints", "proxy_from_policy", "parse_proxy", "current_proxy"}


def _functions(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node


def _called(fn) -> set[str]:
    out = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            f = node.func
            out.add(f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", ""))
    return out


def _socket_calls(fn) -> set[str]:
    return {n.func.attr for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and isinstance(n.func.value, ast.Name) and n.func.value.id == "socket" and n.func.attr in _SOCKET_CALLS}


def test_every_place_that_produces_an_egress_address_calls_the_one_filter():
    """The class (P10): every function of the enterprise package, apply.py and the root helper that resolves a name,
    opens a socket or takes the proxy or the endpoints is either filtered (calls refused_address, or a function of
    egress.py that does) or listed in ROUTED with the reason it needs none. A new one fails here until classified."""
    files = sorted((PKG / "enterprise").glob("*.py")) + [PKG / "apply.py", PKG / "setup_helper.py"]
    found = {}
    for path in files:
        rel = path.relative_to(PKG).as_posix()
        for fn in _functions(path):
            if fn.name in FILTER_CALLS - {"refused_address"} and rel == "enterprise/egress.py":
                found[(rel, fn.name)] = fn
                continue
            if (rel, fn.name) in FILTERED or _socket_calls(fn) or _called(fn) & _EGRESS_SOURCES:
                found[(rel, fn.name)] = fn
    unclassified = sorted(set(found) - FILTERED - set(ROUTED))
    assert unclassified == [], unclassified
    for key in FILTERED:
        assert key in found, key                          # still a producer (the list stays true)
        assert _called(found[key]) & FILTER_CALLS, f"{key} does not call the egress filter"
    for key in ROUTED:
        assert key in found, f"{key} is listed but no longer resolves or connects: drop it from ROUTED"
    # a pinned address of the HTTPS and syslog clients reaches only egress.create_connection, never a bare socket
    for path in files:
        rel = path.relative_to(PKG).as_posix()
        if rel.startswith("enterprise/") and rel != "enterprise/egress.py":
            for fn in _functions(path):
                assert "create_connection" not in _socket_calls(fn), (rel, fn.name)


# ---------------------------------------------------------------- F-110: a same-host proxy that is not trusted

def _request(peer: str, **headers):
    return SimpleNamespace(client=SimpleNamespace(host=peer),
                           headers=Headers(raw=[(k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()]))


@pytest.fixture
def note_reset(monkeypatch):
    try:
        from filament_kit.enterprise import forwarded
        monkeypatch.setattr(forwarded, "_last_note", 0.0)
    except ImportError:
        pass


def _ent_on():
    c = config.load()
    c["modules"]["enterprise"] = True
    config.save(c)
    return config.load()


def _rows(cfg):
    return [r for r in status.collect(cfg) if r.key == "hub.proxy-untrusted"]


def test_loopback_requests_carrying_x_forwarded_for_raise_a_status_row(owned, note_reset):  # noqa: F811
    """Reviewer A: loopback always counts as the home network, so a same-host proxy left out of trusted_proxies makes
    every client local to the setup, sign-in and SCIM gates; nothing said so."""
    cfg = _ent_on()
    assert not _rows(cfg)
    assert SetupPage._effective_client_ip(_request("127.0.0.1", x_forwarded_for="203.0.113.50")) == "127.0.0.1"
    text = status.address_texts.say("check_proxy_untrusted")
    (row,) = _rows(cfg)
    assert row.state == status.FAIL and row.text == text and "127.0.0.1/32" in row.fix
    assert any(c["group"] == "Hub" and c["state"] == "look" and c["text"].startswith(text[:40])   # the apps' checks
               for c in hub_view.checks(cfg))                                                # (addresses redacted)
    pol = policy.load_policy()
    pol["network"]["trusted_proxies"] = ["127.0.0.1/32"]
    policy.save_policy(pol)
    assert not _rows(cfg)                                 # trusted now: the walk uses the forwarded address


def test_no_row_without_x_forwarded_for_for_the_web_units_hop_or_with_the_module_off(owned, note_reset):  # noqa: F811
    cfg = _ent_on()
    SetupPage._effective_client_ip(_request("127.0.0.1"))
    SetupPage._effective_client_ip(_request("127.0.0.1", x_forwarded_for="203.0.113.50",
                                            x_spoolwarden_web_unit="tok"))
    SetupPage._effective_client_ip(_request("192.0.2.7", x_forwarded_for="203.0.113.50"))
    assert not _rows(cfg)
    c = config.load()
    c["modules"]["enterprise"] = False
    config.save(c)
    SetupPage._effective_client_ip(_request("127.0.0.1", x_forwarded_for="203.0.113.50"))
    assert not _rows(_ent_on())


def test_the_row_texts_are_in_every_catalogue():
    import json
    for lang in ("en", "de", "ru"):
        data = json.loads((ROOT / f"strings/{lang}.json").read_text(encoding="utf-8"))
        assert data.get("check_proxy_untrusted") and data.get("check_proxy_untrusted_fix"), lang


# ---------------------------------------------------------------- F-081 / I17, F-109, X-g3-02: device roles

def test_no_device_role_is_administrator_class():
    """I17: the default role for allowed legacy devices held system.settings RW (admin-class); so did the web unit's
    and the phone web app's (X-g3-02). Every device role, the legacy default first, holds nothing admin-class."""
    assert policy.DEFAULTS["devices"]["legacy_role"] == "device"
    for rid in rbac.DEVICE_ROLES:
        assert not rbac.is_admin_role(rid), rid
        assert not any(rbac.allows(rid, fn, rbac.RW) for fn in rbac.ALL_FUNCTIONS
                       if fn.startswith(("system.", "enterprise.")) or fn == "devices.paired"), rid
    assert rbac.route_permission("PATCH", "/api/alerts") == ("devices.alerts", rbac.RW)
    assert rbac.allows("device", "devices.alerts", rbac.RW)                 # the phone app's alert settings
    for role, level in (("operator", rbac.RO), ("viewer", rbac.NA), ("sync", rbac.NA), ("administrator", rbac.RW)):
        assert rbac.effective_permissions(role)["devices.alerts"] == level, role   # as system.settings gave them


@pytest.fixture
def sm(spoolman_url, monkeypatch):
    monkeypatch.setattr(users, "SCRYPT", {"n": 2 ** 10, "r": 8, "p": 1, "maxmem": 2 ** 26})
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    pairing.make_cert("fkhost", [], config.paths().etc)
    s = Spoolman(spoolman_url)
    s.ensure_fields()
    return s


def _device(name: str = "", **kw) -> str:
    return pairing.redeem_code(pairing.issue(name, **kw).code)


@pytest.mark.parametrize("kind", ["legacy", "cli"])
def test_an_administrator_class_device_role_meets_the_admin_allow_list_for_every_kind(sm, kind):
    """Device roles (and every kind but legacy and Home Assistant) skipped the admin allow-list. A role made
    administrator-class after it was given to a device now meets it like any other caller."""
    from filament_kit.web.slots import CLI_DEVICE
    users.create_user("boss", "administrator", password=ADMIN_PW)
    rbac.create_role("helper", "Helper", {}, {"spools.inventory": rbac.RO})
    pol = policy.load_policy()
    pol["toggles"].update(multiuser_login=True, allow_legacy_device_tokens=True)
    pol["devices"][f"{kind}_role"] = "helper"
    pol["network"]["admin_allowlist"] = ["10.99.0.0/16"]
    policy.save_policy(pol)
    tok = _device(CLI_DEVICE if kind == "cli" else "Pixel")
    c = TestClient(create_app(sm=sm), raise_server_exceptions=False)
    h = {"Authorization": f"Bearer {tok}"}
    assert c.get("/api/spools", headers=h).status_code == 200
    rbac.update_role("helper", functions={"spools.inventory": rbac.RO, "system.settings": rbac.RW})
    assert rbac.is_admin_role("helper")
    r = c.get("/api/spools", headers=h)
    assert r.status_code == 403 and r.json()["error"] == "admin_ip_denied", r.text


@pytest.mark.parametrize("key", ["web_role", "intake_role", "station_role", "cli_role"])
def test_device_role_settings_refuse_an_administrator_class_role(key):
    """Reviewer A: devices.web_role=administrator was accepted (only the id's pattern was checked). The kinds are
    policy.NO_ADMIN_DEVICE_ROLE_KEYS."""
    admins = [{"id": "u1", "username": "boss", "role": "administrator", "active": True}]
    rbac.create_role("sysrw", "System RW", {}, {"system.settings": rbac.RW})
    for role in ("administrator", "sysrw"):
        pol = _pol(devices={key: role})
        with pytest.raises(policy.PolicyError, match=f"devices.{key}"):
            policy.validate_policy_change(pol, admins)
    policy.validate_policy_change(_pol(devices={key: "viewer"}), admins)
    policy.validate_policy_change(_pol(devices={"legacy_role": "administrator"}), admins)  # allow-listed instead
    assert tuple(policy.NO_ADMIN_DEVICE_ROLE_KEYS) == ("web_role", "intake_role", "station_role", "cli_role")


def test_the_command_line_refuses_an_administrator_class_device_role(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_is_root", lambda: True)
    ap, _ = cli._build_parser()
    assert cli._enterprise_devices(ap.parse_args(["enterprise", "devices", "--role", "web=administrator"])) == 1
    assert "administrator-class" in capsys.readouterr().err
    assert policy.load_policy()["devices"]["web_role"] == "device-web"


# ---------------------------------------------------------------- F-083: the no-skip guard

def test_a_custom_reason_skip_fails_and_a_platform_skip_stays():
    from enterprise_no_skip import must_fail
    node = "tests/test_enterprise_x.py::t"
    assert must_fail("safe_fs is the fix", node, platform="linux")      # the reviewer's case
    assert must_fail("safe_fs is the fix", node, platform="win32")
    assert must_fail("GNU tar", node, platform="linux")
    assert not must_fail("POSIX links, owners and modes", node, platform="win32")
    assert not must_fail("Windows: the root helper is Linux-only (fcntl file locks)", node, platform="win32")
    assert not must_fail("needs root (fchown)", node, platform="linux")
    assert must_fail("Windows only", "tests/test_enterprise_sso.py::test_saml_x", platform="linux")


def test_a_skip_raised_while_an_import_error_is_handled_fails_whatever_its_reason():
    from enterprise_no_skip import must_fail
    try:
        try:
            import filament_kit_no_such_module_c2  # noqa: F401
        except ImportError:
            pytest.skip("POSIX only: words of its own")
    except pytest.skip.Exception as e:
        skip = e
    assert must_fail("POSIX only: words of its own", "tests/test_enterprise_x.py::t", platform="win32", exc=skip)
    assert not must_fail("POSIX only", "tests/test_enterprise_x.py::t", platform="win32",
                         exc=pytest.skip.Exception("POSIX only"))


_PROBE = '''
import pytest

try:
    import filament_kit_no_such_module_c2
except ImportError:
    filament_kit_no_such_module_c2 = None


@pytest.mark.skipif(filament_kit_no_such_module_c2 is None, reason="safe_fs is the fix")
def test_marker_after_a_caught_import():
    pass


def test_skip_inside_an_import_handler():
    try:
        import filament_kit_no_such_module_c2  # noqa: F811
    except ImportError:
        pytest.skip("POSIX only: says a platform")


@pytest.mark.skipif(True, reason="POSIX only: no symlinks or fchown on Windows")
def test_platform_skip():
    pass
'''


def test_the_guard_fails_both_skips_in_a_real_run(tmp_path):
    tests = Path(__file__).resolve().parent
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(tests)!r})\n"
        "from enterprise_no_skip import pytest_make_collect_report, pytest_runtest_makereport  # noqa: F401\n",
        encoding="utf-8")
    (tmp_path / "test_enterprise_probe_c2.py").write_text(_PROBE, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-rA", "-p", "no:cacheprovider", "-p", "no:randomly",
                        "-c", str(tmp_path / "pytest.ini"), "--rootdir", str(tmp_path), str(tmp_path)],
                       capture_output=True, text=True, timeout=120, env=env, cwd=tmp_path)
    out = r.stdout + r.stderr
    for name in ("test_marker_after_a_caught_import", "test_skip_inside_an_import_handler"):
        # a skipif marker is decided at setup: the guard's failure then reads ERROR
        assert re.search(rf"^(FAILED|ERROR) test_enterprise_probe_c2\.py::{name}\b", out, re.M), (name, out[-3000:])
    assert re.search(r"^SKIPPED .*test_enterprise_probe_c2\.py:\d+: POSIX only", out, re.M), out[-3000:]


# ---------------------------------------------------------------- F-118: the lock never downgrades the base install

def test_a_pin_older_than_the_installed_base_copy_is_found():
    have = {"cryptography": "51.0.0", "cffi": "2.1.1", "certifi": "2025.1.1"}

    def installed(name):
        if name not in have:
            raise apply.importlib.metadata.PackageNotFoundError(name)
        return have[name]
    found = apply.enterprise_downgrades(installed=installed)
    assert [(n, h) for n, h, _ in found] == [("cryptography", "51.0.0")], found
    pins = {n: p for n, _, p in found}
    assert pins["cryptography"] in apply.ENTERPRISE_REQUIREMENTS.read_text(encoding="utf-8")


def test_apply_refuses_to_install_a_lock_that_would_downgrade(tmp_path, monkeypatch, capsys):
    """Reviewer B: each `modules apply` reset cryptography, cffi and certifi to the lock's pins, possibly older than
    the base install's copies."""
    ran: list[list[str]] = []
    ex = apply._Exec(ran.append, tmp_path, tmp_path)
    monkeypatch.setattr(ex, "dry", False)
    monkeypatch.setattr(apply, "enterprise_downgrades", lambda *a, **k: [("cryptography", "51.0.0", "50.0.2")],
                        raising=False)
    apply._enterprise_deps(ex)
    out = capsys.readouterr().out
    assert ran == [] and "error" in out and "cryptography 51.0.0 (pinned 50.0.2)" in out, (ran, out)


# ---------------------------------------------------------------- F-119: the release needs the server tests

def _jobs(text: str) -> dict[str, str]:
    body = text.split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([\w-]+):[ \t]*$", body, flags=re.M)
    return dict(zip(parts[1::2], parts[2::2]))


def _needs(job_text: str) -> set[str]:
    m = re.search(r"^    needs: (?:\[([^\]]*)\]|(\S+))\s*$", job_text, re.M)
    if not m:
        return set()
    return {n.strip() for n in (m[1] or m[2]).split(",") if n.strip()}


def test_every_release_job_needs_the_server_tests():
    """Reviewer B: the release jobs needed only `version`; test gating rested on branch protection the tree does
    not show. Every job but `version` and the tests themselves now needs them (directly or through another job)."""
    release = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    server = (ROOT / ".github/workflows/server.yml").read_text(encoding="utf-8")
    jobs = _jobs(release)
    assert re.search(r"^    uses: \./\.github/workflows/server\.yml\s*$", jobs["tests"], re.M)
    assert re.search(r"^  workflow_call:\s*$", server, re.M)
    for name, text in jobs.items():
        if name in ("version", "tests"):
            continue
        seen, todo = set(), list(_needs(text))
        while todo:
            n = todo.pop()
            if n not in seen:
                seen.add(n)
                todo += list(_needs(jobs.get(n, "")))
        assert "tests" in seen, name
    for name in ("server", "sync", "sync-linux", "publish"):
        assert "tests" in _needs(jobs[name]), name
