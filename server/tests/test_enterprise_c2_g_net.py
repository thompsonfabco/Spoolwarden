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
    ("enterprise/policy.py", "validate_policy_change"): "checks each configured host with egress.host_refused",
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


# Outbound primitives: socket, urllib, http.client, httpx, ldap3 (calls, class bases, `from ... import`, ldap3 loads)
_PRIMITIVES = {"create_connection", "getaddrinfo", "gethostbyname", "gethostbyname_ex", "urlopen", "build_opener",
               "OpenerDirector", "HTTPConnection", "HTTPSConnection", "Server", "Connection", "Client", "AsyncClient"}
_OUTBOUND_MODULES = {"socket", "urllib.request", "http.client", "httpx", "ldap3", "requests", "aiohttp"}
# The Enterprise module's outbound code: every primitive there is classified by (file, owner), and checked below
ENTERPRISE_FILES = ("enterprise/", "setup_console/enterprise_tab.py")
ENTERPRISE_SITES = {
    ("enterprise/egress.py", "create_connection"): "the filter: _refuse_literal and proxy_address before the socket",
    ("enterprise/egress.py", "proxy_address"): "the filter: every DNS answer for the proxy through refused_address",
    ("enterprise/ldap_auth.py", "_server_class"): "the filter: ldap3's resolved addresses through refused_address",
    ("enterprise/ldap_auth.py", "_open_connection"): "a Server made by _build_server (filtered at connect)",
    ("enterprise/ldap_auth.py", "_import_ldap3"): "the import only",
    ("enterprise/acme_client.py", "_PinnedHTTPSConnection"): "connect() is egress.create_connection",
    ("enterprise/acme_client.py", "_build_https_opener"): "its only HTTPS handler opens _PinnedHTTPSConnection",
    ("enterprise/acme_client.py", "_resolve_and_pin_ip"): "pins an address connected to by egress.create_connection",
    ("enterprise/acme_client.py", "_http_request"): "urlopen only while a test replaced it (the _ORIG_URLOPEN seam)",
    ("enterprise/oidc_auth.py", "_PinnedHTTPSConnection"): "connect() is egress.create_connection",
    ("enterprise/oidc_auth.py", "_build_default_opener"): "its only HTTPS handler opens _PinnedHTTPSConnection",
    ("enterprise/oidc_auth.py", "_resolve_and_pin_ip"): "pins an address connected to by egress.create_connection",
    ("enterprise/siem.py", "_PinnedHTTPSConnection"): "connect() is egress.create_connection",
    ("enterprise/siem.py", "_build_https_opener"): "its only HTTPS handler opens _PinnedHTTPSConnection",
    ("enterprise/siem.py", "_validate_syslog_host"): "pins an address connected to by egress.create_connection",
    ("enterprise/siem.py", "_validate_webhook_url"): "pins an address connected to by egress.create_connection",
    ("enterprise/siem.py", "_send_webhook"): "urlopen only while a test replaced it (the _ORIG_URLOPEN seam)",
    ("setup_console/enterprise_tab.py", "_run_unsigned"): "siem's pinned opener; urlopen only while a test replaced it",
}
# Everything else that opens connections is not Enterprise egress: the kit's own LAN, loopback and release traffic
NOT_ENTERPRISE = {
    "__main__.py": "uvicorn's Server: the Hub's listener", "_vendor/segno/__init__.py": "vendored QR library",
    "api.py": "the Hub's own clients (Spoolman, readers)", "apply.py": "apply-time health checks and resolve()",
    "bridge/": "printers on the LAN (MQTT, FTPS, camera, Moonraker)", "cli.py": "the command line's local checks",
    "csv_io.py": "Spoolman export", "hostaddr.py": "this machine's addresses", "klipper_cli.py": "Moonraker on the LAN",
    "library.py": "the filament library download", "local_reader.py": "the label reader on the LAN",
    "pairing.py": "this machine's addresses", "release.py": "the signed release download",
    "setup_console/station_tab.py": "the Weigh Station on the LAN", "setup_console/voice_tab.py": "this machine",
    "setup_page.py": "this machine's names", "spoolman.py": "Spoolman", "station/": "the station's Hub and voices",
    "station_client.py": "the Weigh Station", "station_requests.py": "the Weigh Station", "tagsources.py": "tag sources",
    "web/": "the web unit's Hub calls",
}


def _owner_map(tree):
    owners = {}

    def walk(node, owner):
        for ch in ast.iter_child_nodes(node):
            inner = ch.name if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else owner
            owners[ch] = inner
            walk(ch, inner)
    walk(tree, "<module>")
    return owners


def _outbound_sites(path: Path):
    """(owner, what) for each outbound primitive in `path`; owner is the innermost function or class."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    owners = _owner_map(tree)
    for node in ast.walk(tree):
        what = None
        if isinstance(node, ast.Call):
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
            base = getattr(getattr(f, "value", None), "id", "")
            if isinstance(f, ast.Attribute) and base == "egress":
                continue                                          # egress.create_connection: the filter itself
            if name in _PRIMITIVES or base in {"httpx", "requests", "aiohttp"}:
                what = name
            elif name == "connect" and node.args and isinstance(node.args[0], ast.Tuple):
                what = "socket.connect"
        elif isinstance(node, ast.Attribute) and getattr(node.value, "id", "") == "ldap3" and node.attr in (
                "Server", "Connection") and isinstance(node.ctx, ast.Load):
            what = f"ldap3.{node.attr}"
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            mods = [node.module] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names]
            if any(m in _OUTBOUND_MODULES - {"socket", "urllib.request", "http.client"} for m in mods if m):
                what = f"import {mods[0]}"
        elif isinstance(node, ast.ClassDef):
            if any(getattr(b, "attr", "") in ("HTTPConnection", "HTTPSConnection") for b in node.bases):
                what = "class(HTTPSConnection)"
                yield node.name, what
                continue
        if what:
            yield owners.get(node, "<module>"), what


def test_every_outbound_client_of_the_enterprise_module_meets_the_filter_at_connect_time():
    """The refuter: LDAP (ldap3 resolves and connects itself) bypassed the one filter, and the walk saw only
    `socket.<attr>` calls in three files. Every outbound primitive (socket, urllib, http.client, httpx, ldap3) in
    every file of filament_kit is found; in the Enterprise module each site is listed in ENTERPRISE_SITES with the way
    it meets egress.refused_address at connect time, and every other file is listed in NOT_ENTERPRISE (E8e)."""
    sites, unlisted_files = set(), []
    for path in sorted(PKG.rglob("*.py")):
        rel = path.relative_to(PKG).as_posix()
        got = set(_outbound_sites(path))
        if not got:
            continue
        if rel.startswith(ENTERPRISE_FILES):
            sites |= {(rel, owner) for owner, _ in got}
        elif not any(rel == k or (k.endswith("/") and rel.startswith(k)) for k in NOT_ENTERPRISE):
            unlisted_files.append(rel)
    assert unlisted_files == [], unlisted_files
    assert sorted(sites - set(ENTERPRISE_SITES)) == [], sorted(sites - set(ENTERPRISE_SITES))
    assert sorted(set(ENTERPRISE_SITES) - sites) == [], "listed but gone: " + repr(sorted(set(ENTERPRISE_SITES) - sites))
    # the claims of the table that code can check
    for rel in ("enterprise/acme_client.py", "enterprise/oidc_auth.py", "enterprise/siem.py"):
        tree = ast.parse((PKG / rel).read_text(encoding="utf-8"))
        cls = next(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == "_PinnedHTTPSConnection")
        connect = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "connect")
        assert any(isinstance(n, ast.Attribute) and n.attr == "create_connection" and getattr(n.value, "id", "") ==
                   "egress" for n in ast.walk(connect)), rel
    ldap_tree = ast.parse((PKG / "enterprise/ldap_auth.py").read_text(encoding="utf-8"))
    fns = {n.name: n for n in ast.walk(ldap_tree) if isinstance(n, ast.FunctionDef)}
    assert "refused_address" in _called(fns["_check_host"]) and "_check_host" in _called(fns["_build_server"])
    assert "_server_class" in _called(fns["_build_server"])


LDAP_ATTACKS = ["ldap://127.0.0.1:7912", "ldaps://[fd00:ec2::254]:80", "ldaps://169.254.169.254:80",
                "ldaps://[fe80::1]:636", "ldaps://localhost:636", "ldaps://0x7f000001:636"]


@pytest.mark.parametrize("url", LDAP_ATTACKS)
def test_ldap_to_a_refused_address_opens_no_socket(url, monkeypatch):
    """The refuter's attack: ldap_auth.test_connection opened sockets to each of these (ldap3 connects by itself)."""
    from filament_kit.enterprise import ldap_auth
    seen = []
    real = socket.socket.connect

    class Watch(socket.socket):
        def connect(self, address):
            seen.append(address)
            raise OSError("recorded")
    monkeypatch.setattr(socket, "socket", Watch)
    with pytest.raises(ldap_auth.LdapError):
        ldap_auth.test_connection({**{"base_dn": "dc=x"}, "url": url, "allow_insecure_ldap": True}, bind_pw="pw")
    assert seen == [], seen
    del real


def test_an_ldap_name_answering_a_refused_address_is_never_connected(monkeypatch):
    """A DNS answer of 127.0.0.1 for the directory's name: ldap3's own lookup is filtered, so nothing connects."""
    from filament_kit.enterprise import ldap_auth
    import threading
    srv = socket.create_server(("127.0.0.1", 0))
    srv.settimeout(3)
    port = srv.getsockname()[1]
    came = []

    def serve():
        try:
            conn, peer = srv.accept()
        except OSError:
            return
        came.append(peer)
        conn.close()                                          # an old tree connects: answered, then closed
    t = threading.Thread(target=serve, daemon=True)
    t.start()
    real_gai = socket.getaddrinfo

    def gai(host, *a, **k):
        if host == "dc.corp.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
        return real_gai(host, *a, **k)
    monkeypatch.setattr(socket, "getaddrinfo", gai)
    with pytest.raises(ldap_auth.LdapError):
        ldap_auth.test_connection({"base_dn": "dc=x", "url": f"ldaps://dc.corp.example:{port}"}, bind_pw="pw")
    t.join(5)
    srv.close()
    assert came == [], came                                   # nothing connected


@pytest.mark.parametrize("url", ["ldaps://169.254.169.254", "ldaps://127.0.0.1", "ldaps://localhost",
                                 "ldaps://[fe80::1]"])
def test_a_policy_naming_a_refused_ldap_host_is_refused(url):
    admins = [{"id": "u1", "username": "boss", "role": "administrator", "active": True}]
    with pytest.raises(policy.PolicyError, match="ldap.url"):
        policy.validate_policy_change(_pol(toggles={"ldap_sso": True}, ldap={"url": url}), admins)
    policy.validate_policy_change(_pol(toggles={"ldap_sso": True}, ldap={"url": "ldaps://10.1.2.3"}), admins)


def _egress_writer(tmp_path, monkeypatch):
    events = []
    monkeypatch.setattr(event_sink, "emit_stored", lambda kind, subject, data=None, **k: events.append(data))
    policy.save_policy(_pol(toggles={"ldap_sso": True}, ldap={"url": "ldaps://dc.corp.example"}))
    ex = apply._Exec(lambda cmd: None, tmp_path, tmp_path)
    monkeypatch.setattr(ex, "dry", False)
    return ex, events, tmp_path / apply.ENTERPRISE_EGRESS_DROPIN.lstrip("/")


def test_the_order_of_the_answers_is_no_change(tmp_path, monkeypatch):
    """The refuter: answers [a, b], [b, a], [a, b] rewrote the drop-in, restarted the kit and logged an event 3 times."""
    ex, events, _ = _egress_writer(tmp_path, monkeypatch)
    changed = []
    for answer in (["10.1.1.2", "10.1.1.1"], ["10.1.1.1", "10.1.1.2"], ["10.1.1.2", "10.1.1.1"]):
        changed.append(apply._write_enterprise_egress(ex, True, resolve=lambda h, a=answer: a, discover=False))
    assert changed == [True, False, False] and len(events) == 1, (changed, events)


def test_a_failed_lookup_keeps_the_last_drop_in_and_says_so(tmp_path, monkeypatch):
    """The refuter: one `Temporary failure in name resolution` deleted the drop-in, restarted the kit and logged
    "removed": the timer turned a DNS blip into an outage."""
    ex, events, dropin = _egress_writer(tmp_path, monkeypatch)
    assert apply._write_enterprise_egress(ex, True, resolve=lambda h: ["10.1.1.1"], discover=False)

    def blip(host):
        raise OSError("Temporary failure in name resolution")
    assert apply._write_enterprise_egress(ex, True, resolve=blip, discover=False) is False
    assert apply.egress_allowed(dropin.read_text(encoding="utf-8")) == ["10.1.1.1"]
    assert [e["state"] for e in events] == ["changed", "lookup_failed"], events
    assert "dc.corp.example" in events[1]["changes"] and "10.1.1.1" in events[1]["changes"]


# ---------------------------------------------------------------- F-110: a same-host proxy that is not trusted

def _request(peer: str, **headers):
    return SimpleNamespace(client=SimpleNamespace(host=peer),
                           headers=Headers(raw=[(k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()]))


@pytest.fixture
def note_reset(monkeypatch):
    from filament_kit.enterprise import forwarded
    monkeypatch.setattr(forwarded, "_last_note", 0.0)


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
    if kind == "cli":               # E8b: a role a command-line pairing holds cannot be made administrator-class
        with pytest.raises(rbac.RoleError, match="devices.cli_role"):
            rbac.update_role("helper", functions={"spools.inventory": rbac.RO, "system.settings": rbac.RW})
        return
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


SECURITY_OFF = {"types": {"setup_code": False, "admin_login_lost": False}}


def _multiuser_legacy(allowlist=None):
    users.create_user("boss", "administrator", password=ADMIN_PW)
    pol = policy.load_policy()
    pol["toggles"].update(multiuser_login=True, allow_legacy_device_tokens=True)
    if allowlist is not None:
        pol["network"]["admin_allowlist"] = allowlist
    policy.save_policy(pol)


@pytest.mark.parametrize("who", ["phone", "intake"])
def test_a_device_cannot_switch_off_the_security_alerts(sm, who):
    """The refuter (E8a): a legacy phone (and the web unit's and phone web app's roles, X-g3-02) switched off the
    setup_code and admin_login_lost alerts with `PATCH /api/alerts` (200), the I4 detection control included."""
    from filament_kit import alerts_api
    from filament_kit.web.slots import INTAKE_DEVICE
    assert set(alerts_api.security_types()) == {"setup_code", "admin_login_lost"}
    tok = _device("Pixel") if who == "phone" else _device(INTAKE_DEVICE, role=pairing.WEB_ROLE)
    _multiuser_legacy(["10.99.0.0/16"])
    c = TestClient(create_app(sm=sm), raise_server_exceptions=False)
    h = {"Authorization": f"Bearer {tok}"}
    r = c.patch("/api/alerts", headers=h, json=SECURITY_OFF)
    assert r.status_code == 403 and "system.settings" in r.json()["message"], r.text
    on = {t["key"]: t["on"] for t in c.get("/api/alerts", headers=h).json()["types"]}
    assert on["setup_code"] and on["admin_login_lost"]
    # its own alert settings stay its own: the other types, and the security ones sent back unchanged
    r = c.patch("/api/alerts", headers=h, json={"types": {"finished": True, "setup_code": True}})
    assert r.status_code == 200, r.text


def test_an_administrator_switches_the_security_alerts_from_the_allow_list_only(sm):
    _multiuser_legacy()
    c = TestClient(create_app(sm=sm), raise_server_exceptions=False)
    tok = c.post("/api/auth/login", json={"username": "boss", "password": ADMIN_PW, "client": "pc-sync"}).json()["token"]
    h = {"Authorization": f"Bearer {tok}"}
    assert c.patch("/api/alerts", headers=h, json=SECURITY_OFF).status_code == 200
    pol = policy.load_policy()
    pol["network"]["admin_allowlist"] = ["10.99.0.0/16"]
    policy.save_policy(pol)
    r = c.patch("/api/alerts", headers=h, json={"types": {"setup_code": True}})
    assert r.status_code == 403 and r.json()["error"] == "admin_ip_denied", r.text


def test_a_custom_user_role_with_devices_alerts_cannot_switch_the_security_alerts(sm):
    _multiuser_legacy()
    rbac.create_role("notifier", "Notifier", {}, {"devices.alerts": rbac.RW, "spools.inventory": rbac.RO})
    users.create_user("nina", "notifier", password="Nq3-amber-falcon-27")
    c = TestClient(create_app(sm=sm), raise_server_exceptions=False)
    tok = c.post("/api/auth/login", json={"username": "nina", "password": "Nq3-amber-falcon-27",
                                          "client": "pc-sync"}).json()["token"]
    h = {"Authorization": f"Bearer {tok}"}
    assert c.patch("/api/alerts", headers=h, json=SECURITY_OFF).status_code == 403
    assert c.patch("/api/alerts", headers=h, json={"types": {"finished": True}}).status_code == 200


def test_a_device_role_cannot_be_made_administrator_class_afterwards():
    """The refuter's R4: cli_role=helper, then `update_role` added devices.paired RW: no refusal (E8b)."""
    rbac.create_role("helper", "Helper", {}, {"spools.inventory": rbac.RO})
    policy.save_policy(_pol(devices={"cli_role": "helper"}))
    with pytest.raises(rbac.RoleError, match="devices.cli_role"):
        rbac.update_role("helper", functions={"spools.inventory": rbac.RO, "devices.paired": rbac.RW})
    assert not rbac.is_admin_role("helper")
    rbac.update_role("helper", functions={"spools.inventory": rbac.RW})        # a non-admin change stays allowed


def test_an_unknown_device_role_is_refused_and_cannot_be_created_admin_class_later():
    """The refuter's R5: web_role="future" (no such role) was accepted; creating `future` with system.settings RW
    afterwards left an administrator-class web role."""
    admins = [{"id": "u1", "username": "boss", "role": "administrator", "active": True}]
    with pytest.raises(policy.PolicyError, match="devices.web_role"):
        policy.validate_policy_change(_pol(devices={"web_role": "future"}), admins)
    policy.save_policy(_pol(devices={"web_role": "future"}))                   # a file written before the rule
    with pytest.raises(rbac.RoleError, match="devices.web_role"):
        rbac.create_role("future", "Future", {}, {"system.settings": rbac.RW})


def test_an_administrator_class_role_on_a_cli_token_is_refused_at_use(sm, monkeypatch):
    """The refuter's R4 at request time: the CLI token's `DELETE /api/pair` went 403 -> 200 with the default empty
    allow-list once its role was made administrator-class. Whatever made it so, the kind refuses it (E8b)."""
    from filament_kit.web.slots import CLI_DEVICE
    _multiuser_legacy()
    rbac.create_role("helper", "Helper", {}, {"printers.manage": rbac.RW})
    pol = policy.load_policy()
    pol["devices"]["cli_role"] = "helper"
    policy.save_policy(pol)
    tok = _device(CLI_DEVICE)
    monkeypatch.setattr(rbac, "_refuse_admin_device_role", lambda rid, role: None, raising=False)  # a hand-edited file
    rbac.update_role("helper", functions={"printers.manage": rbac.RW, "devices.paired": rbac.RW})
    c = TestClient(create_app(sm=sm), raise_server_exceptions=False)
    r = c.delete("/api/pair", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 403, r.text


# ---------------------------------------------------------------- F-083: the no-skip guard

def test_a_custom_reason_skip_fails_and_a_platform_skip_stays():
    from enterprise_no_skip import must_fail
    node = "tests/test_enterprise_x.py::t"
    assert must_fail("safe_fs is the fix", node, platform="linux")      # the reviewer's case
    assert must_fail("safe_fs is the fix", node, platform="win32")
    assert must_fail("GNU tar", node, platform="linux")
    assert not must_fail("POSIX links, owners and modes", node, platform="win32")
    assert not must_fail("Windows: the root helper is Linux-only (fcntl file locks)", node, platform="win32")
    assert not must_fail("Windows only: no fchown", node, platform="linux")
    assert must_fail("Windows only", "tests/test_enterprise_sso.py::test_saml_x", platform="linux")


@pytest.mark.parametrize("why", ["POSIX: safe_fs is the fix", "needs root", "needs root (fchown)", "Linux only",
                                 "POSIX links, owners and modes"])
def test_on_linux_a_skip_holds_only_for_another_platform(why):
    """The refuter: `skipif(..., reason="POSIX: safe_fs is the fix")` and `reason="needs root"` stayed SKIPPED on Linux,
    where neither is a real platform skip and no as-root job runs the Enterprise tests (E8c)."""
    from enterprise_no_skip import must_fail
    assert must_fail(why, "tests/test_enterprise_x.py::t", platform="linux")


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


@pytest.mark.skipif(True, reason="POSIX: safe_fs is the fix")
def test_posix_words_on_linux():
    pass


@pytest.mark.skipif(True, reason="needs root")
def test_needs_root():
    pass


@pytest.mark.skipif(True, reason="Windows only: no fchown here")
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
    failing = ["test_marker_after_a_caught_import", "test_skip_inside_an_import_handler"]
    if sys.platform.startswith("linux"):
        failing += ["test_posix_words_on_linux", "test_needs_root"]
    for name in failing:
        # a skipif marker is decided at setup: the guard's failure then reads ERROR
        assert re.search(rf"^(FAILED|ERROR) test_enterprise_probe_c2\.py::{name}\b", out, re.M), (name, out[-3000:])
    assert re.search(r"^SKIPPED .*test_enterprise_probe_c2\.py:\d+: Windows only", out, re.M), out[-3000:]


# (file, line text) of an import handler that does not re-raise, with the reason it is not a silent pass
IMPORT_GUARDS_ALLOWED = {
    ("test_enterprise_c2_g_net.py", "except ImportError:"): "probes of the guard itself (a skip raised in the handler)",
}


def _swallowing_handlers(path: Path):
    """Every `except ImportError` / `ModuleNotFoundError` (alone, in a tuple, or bare `except:` around an import) in
    `path` whose body never raises: the code after it runs on whether a module is there (a stand-in, a `return`)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try):
            continue
        imports = any(isinstance(n, (ast.Import, ast.ImportFrom)) for b in node.body for n in ast.walk(b))
        for h in node.handlers:
            names = ([h.type] if not isinstance(h.type, ast.Tuple) else list(h.type.elts)) if h.type else []
            catches = (h.type is None and imports) or any(
                getattr(n, "id", getattr(n, "attr", "")) in ("ImportError", "ModuleNotFoundError") for n in names)
            if catches and not any(isinstance(n, ast.Raise) for b in h.body for n in ast.walk(b)):
                yield h.lineno


def test_no_enterprise_test_swallows_an_import_error():
    """The refuter (and X-g-01): `except ImportError: return` in test_enterprise_sso.py passed without the extra, and
    test_enterprise_ciso_regression.py swapped in a fake lxml and signxml. A handler that does not re-raise in a
    test_enterprise_*.py file is a failure unless listed in IMPORT_GUARDS_ALLOWED with its reason (E8c)."""
    found = []
    for path in sorted(Path(__file__).resolve().parent.glob("test_enterprise_*.py")):
        lines = path.read_text(encoding="utf-8").splitlines()
        for lineno in _swallowing_handlers(path):
            key = (path.name, lines[lineno - 1].strip().split("#")[0].strip())
            if key not in IMPORT_GUARDS_ALLOWED:
                found.append(f"{path.name}:{lineno}")
    assert found == [], found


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
