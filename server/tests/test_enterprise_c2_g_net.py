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
import asyncio
import http.client
import os
import re
import socket
import smtplib
import subprocess
import sys
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.datastructures import Headers
from starlette.testclient import TestClient
from test_console_core import owned  # noqa: F401
from test_setup_page import env  # noqa: F401

from fakes.hub_settings import NATIVE
from spoolwarden import apply, cli, config, event_sink, hub_view, modules, pairing, helper as setup_helper, status
from spoolwarden.cli import context, enterprise_ops
from spoolwarden.api import create_app
from spoolwarden.apply import egress as apply_egress
from spoolwarden.enterprise import egress, policy, rbac, sessions, users
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store.errors import ConstraintViolation
from spoolwarden.setup_page import SetupPage
from spoolwarden.spoolman import Spoolman
from spoolwarden.apply import egress as apply_egress, systemd_units as apply_systemd_units

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "server" / "spoolwarden"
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


def test_a_proxy_name_that_resolves_to_a_metadata_address_gets_no_connection(monkeypatch, pg_store):
    """A proxy given by name: the DNS answer is filtered too, so a name pointed at 169.254.169.254 reaches nothing."""
    policy.save_policy(_pol(network={"egress_proxy": "proxy.corp:3128"}))
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 0)),
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 0, 0, 0))])
    seen = _record_connects(monkeypatch)
    with pytest.raises(OSError) as e:
        egress.create_connection(("idp.example.com", 443), 5)
    assert seen == [] and "169.254.169.254" in str(e.value), (seen, e.value)


def test_a_proxy_name_connects_to_its_first_allowed_address(monkeypatch, pg_store):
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
    allow = apply_egress.egress_allowed(text)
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
    assert modules.MODULES["enterprise"].units == ("filament-kit-egress.timer", "filament-kit-db-maint.timer",
                                                   "filament-kit-ldap-sync.timer")
    assert apply._unit_files("filament-kit-egress.timer") == ["filament-kit-egress.timer",
                                                              "filament-kit-egress.service"]
    hub = {n: n in modules.MODES["server"] for n in modules.MODULES}
    cfg = config._merge(config.DEFAULTS, {**NATIVE, "modules": {**hub, "enterprise": True}})
    acts = [(a.kind, a.arg) for a in apply.plan(cfg)]
    assert ("install_unit", "filament-kit-egress.timer") in acts and ("install_unit", "filament-kit-egress.service") in acts
    assert ("enable", "filament-kit-egress.timer") in acts
    assert acts.index(("enable", "filament-kit-egress.timer")) > acts.index(("daemon_reload", ""))
    off = [(a.kind, a.arg) for a in apply.plan(config._merge(config.DEFAULTS, {**NATIVE, "modules": {**hub, "enterprise": False}}))]
    assert ("disable", "filament-kit-egress.timer") in off
    units_line = next(ln for ln in (ROOT / "install/uninstall.sh").read_text(encoding="utf-8").splitlines()
                      if ln.strip().startswith('UNITS="filament-kit'))
    assert "filament-kit-egress.timer" in units_line and "filament-kit-egress.service" in units_line


def test_a_change_of_the_allowed_addresses_is_an_audit_event(tmp_path, monkeypatch, pg_store):
    events = []
    monkeypatch.setattr(event_sink, "emit_stored", lambda kind, subject, data=None, **k: events.append((kind, data)))
    policy.save_policy(_pol(toggles={"ldap_sso": True}, ldap={"url": "ldaps://dc.corp.example"}))
    ex = apply._Exec(lambda cmd: None, tmp_path, tmp_path)
    monkeypatch.setattr(ex, "dry", False)
    answer = {"dc.corp.example": ["10.1.1.1"]}
    assert apply_egress._write_enterprise_egress(ex, True, resolve=lambda h: answer[h], discover=False)
    assert apply_egress._write_enterprise_egress(ex, True, resolve=lambda h: answer[h], discover=False) is False
    answer["dc.corp.example"] = ["10.1.1.2"]
    assert apply_egress._write_enterprise_egress(ex, True, resolve=lambda h: answer[h], discover=False)
    kinds = [(k, d["setting"], d["changes"]) for k, d in events]
    assert kinds == [("enterprise.policy_changed", "egress_addresses", "IPAddressAllow: none -> 10.1.1.1"),
                     ("enterprise.policy_changed", "egress_addresses", "IPAddressAllow: 10.1.1.1 -> 10.1.1.2")], kinds


def test_the_timer_run_says_nothing_when_nothing_changed(monkeypatch, capsys):
    c = config.load()
    c.setdefault("modules", {})["enterprise"] = True
    config.save(c)
    audits = []
    monkeypatch.setattr(enterprise_ops, "_enterprise_audit", lambda kind, data: audits.append(kind))
    runs = []
    monkeypatch.setattr(apply, "refresh_enterprise_egress", lambda **k: runs.append(1) or False)
    ap, _, _ = cli._build_parser()
    args = ap.parse_args(["enterprise", "egress", "--scheduled"])
    assert enterprise_ops._enterprise_egress(args, policy) == 0
    assert runs == [1] and audits == []                   # an unchanged hourly run writes no event
    assert context._cli_actor(args) == "hub"


# ---------------------------------------------------------------- P10 by construction (E15): one egress wrapper

# The network modules: whoever imports one (import, alias, from-import) or reaches one dynamically (__import__,
# importlib, getattr) can open a connection.
NET = ("socket", "ssl", "asyncio", "smtplib", "ftplib", "poplib", "imaplib", "telnetlib", "http.client",
       "urllib.request", "xmlrpc.client", "httpx", "requests", "aiohttp", "ldap3", "websockets", "paho", "selectors",
       "urllib3", "anthropic", "mcp", "pywebpush", "uvicorn", "zeroconf")
# Every third-party package spoolwarden imports, with what it is; a new one fails until it is placed here (the
# network-capable ones are in NET as well, so they meet the rules below)
THIRD_PARTY = {
    "httpx": "network: HTTP Digest authentication for the configured LAN PrusaLink printer",
    "certifi": "the CA bundle's file path (data only, no connection)",
    "PIL": "images", "anthropic": "network: the Claude label reader", "anyio": "threads and locks (its connect_*"
    " functions are refused in the Enterprise module)", "cryptography": "crypto", "defusedxml": "XML parsing",
    "fido2": "WebAuthn / FIDO2 assertion and attestation verification (offline, no network)",
    "importlib_metadata": "vendored segno's version lookup", "jwt": "OIDC ID token verification (PyJWT)",
    "ldap3": "network: LDAP, through egress.ldap_*",
    "lxml": "XML", "mcp": "network: the connector (web unit)", "mcp_types": "the connector's types", "nfc": "the NFC "
    "reader (USB)", "packaging": "version numbers", "paho": "network: printers' MQTT", "piper": "speech",
    "psycopg": "PostgreSQL driver for the Enterprise store",
    "psycopg_pool": "PostgreSQL connection pool for the Enterprise store",
    "pydantic": "the connector's models", "pywebpush": "network: web push", "segno": "QR codes", "serial": "USB "
    "serial", "signxml": "SAML signatures", "starlette": "the Hub's web framework", "uvicorn": "network: serving",
    "websockets": "network: Moonraker", "zeroconf": "network: Klipper discovery",
}
# Used only as a class base (a direct call would connect without the wrapper)
BASE_ONLY = {"http.client.HTTPSConnection", "urllib.request.HTTPSHandler", "urllib.request.HTTPRedirectHandler"}
# Method names that connect or resolve on any object (an event loop, anyio): refused in the Enterprise module
# except on `egress`
CONNECTING_METHODS = {"create_connection", "sock_connect", "getaddrinfo", "open_connection", "open_unix_connection",
                      "create_datagram_endpoint", "create_unix_connection", "connect_tcp", "connect_unix",
                      "create_tcp_listener", "start_server", "connect_ex"}
DYNAMIC = {"__import__", "import_module", "find_spec", "find_loader", "load_module", "spec_from_file_location"}
WRAPPER = "enterprise/egress.py"
ENTERPRISE = ("enterprise/", "setup_console/enterprise/")
# Inside the Enterprise module, outside the wrapper, only these names of a network module may be used; anything else
# (a call that connects, resolves, wraps a socket or opens a URL) fails. The seams named here are checked below.
ENTERPRISE_ALLOWED = {
    "socket": {"gaierror", "SOCK_STREAM", "timeout"},
    "ssl": {"SSLContext", "create_default_context", "CERT_REQUIRED", "CERT_NONE", "PROTOCOL_TLS_SERVER",
            "PROTOCOL_TLS_CLIENT", "SSLError", "Purpose", "TLSVersion", "DER_cert_to_PEM_cert", "PEM_cert_to_DER_cert"},
    "http.client": {"HTTPSConnection"},  # only as the base of _PinnedHTTPSConnection, whose connect() is egress's
    "urllib.request": {"Request", "OpenerDirector", "HTTPSHandler", "HTTPDefaultErrorHandler", "HTTPErrorProcessor",
                       "HTTPRedirectHandler", "UnknownHandler"},
    "ldap3": {"Tls", "NONE", "core"},    # Server and Connection only through egress.ldap_server / ldap_connection
    "asyncio": {"Lock", "Event", "Condition", "Semaphore", "sleep", "wait_for", "TimeoutError", "get_running_loop",
                "CancelledError", "Future", "shield", "create_task", "gather"},
}
# A few more names for single files, each with its reason (the seams are checked in test_the_allowed_seams_hold)
ENTERPRISE_PER_FILE = {
    "enterprise/scheduler.py": {"socket": {"socket", "AF_UNIX", "SHUT_WR"}},   # the root helper's unix socket
    "enterprise/sessions.py": {"socket": {"socket", "AF_UNIX", "SHUT_WR"}},    # the root helper's unix socket
    "enterprise/auth/helper_client.py": {"socket": {"socket", "AF_UNIX", "SHUT_WR"}},  # the root helper's unix socket
    "enterprise/store/drill.py": {"socket": {"socket", "AF_INET"}},            # binds 127.0.0.1:0 to pick a free port
    "enterprise/store/restore/stall.py": {"socket": {"socket", "SHUT_RDWR"}},  # shuts a stalled database socket
    "enterprise/siem/formatters.py": {"socket": {"gethostname"}},              # the syslog HOSTNAME field
    "enterprise/store/inventory_repo/window.py": {"socket": {"gethostname"}},  # names the maintenance window's holder
    "enterprise/siem/transport.py": {"socket": {"create_connection"},          # the test seam (compared, never
                                     "urllib.request": {"urlopen"}},           # called)
    "enterprise/acme_client.py": {"urllib.request": {"urlopen"}},              # the _ORIG_URLOPEN test seam
    "setup_console/enterprise/routes_audit_siem.py": {"urllib.request": {"urlopen"}},        # siem's _ORIG_URLOPEN test seam
}
# Outside the Enterprise module: what each file reaches (the Hub's own LAN, loopback and release traffic). None of it
# is Enterprise egress, whose filter refuses exactly what these need (Spoolman on 127.0.0.1, printers on the LAN).
# Reviewed network uses outside the Enterprise egress wrapper, with their destination or purpose.
OUTSIDE = {
    "progress.py": "the systemd notify socket of its own unit (AF_UNIX): asks for more time while work moves",
    "operations_assurance.py": "opt-in Hub diagnostics for the configured inventory endpoint",
    "webhook_transport.py": "validated HTTPS webhook delivery to a public destination pinned after DNS resolution",
    "webhooks.py": "HTTPException classification for outbound webhook delivery",
    "native_inventory_service.py": "loopback inventory or scoped Moonraker ingress (mTLS or registered private peers)",
    "inventory/observations.py": "the native inventory service on loopback (127.0.0.1), without environment proxies",
    "readiness.py": "the native inventory service's readiness on loopback (127.0.0.1), without environment proxies",
    "inventory_migration.py": "read-only capture and identity checks on fixed local inventory ports",
    "moonraker_takeover.py": "resolve registered printer names before validating and pinning one private IPv4 peer",
    "__main__.py": "uvicorn serving the Hub",
    "datastore_status.py": "asyncio tasks and events for the status sign-in lookups; no connection",
    "_vendor/segno/__init__.py": "vendored QR library",
    "apply/executor.py": "apply-time health checks and resolve()",
    "apply/station_sync.py": "Weigh Station sync checks",
    "backup/policy.py": "this machine's name",
    "bridge/camera.py": "printers on the LAN",
    "bridge/connection.py": "printers on the LAN",
    "bridge/prusalink.py": "operator-configured private printer addresses, without redirects or environment proxies",
    "bridge/discovery.py": "printers on the LAN",
    "bridge/ftps.py": "printers on the LAN",
    "bridge/klipper/discovery.py": "printers on the LAN",
    "bridge/klipper/moonraker.py": "printers on the LAN",
    "bridge/klipper/usage.py": "printers on the LAN",
    "reused_usage.py": "resolves the added Klipper printers' names to their addresses; no connection",
    "bridge/tlspin.py": "printers on the LAN",
    "cli/cmd_certs.py": "the command line's local certificate checks",
    "cli/context.py": "the command line's local HTTP checks",
    "cli/printer_ops.py": "the command line's local printer operations",
    "config.py": "this machine's name",
    "core/plugins.py": "plugin discovery (importlib)",
    "csv_io.py": "Spoolman export",
    "hostaddr.py": "this machine",
    "hub_jobs.py": "the Hub's unix socket for the catalog update job",
    "hubport.py": "a free local port",
    "intake.py": "the Claude label reader (Anthropic API)",
    "klipper_cli.py": "Moonraker on the LAN",
    "library.py": "the filament library download",
    "local_reader.py": "the label reader on the LAN",
    "pairing.py": "this machine's addresses and certificate",
    "plugins/print_management/dispatch.py": "printers on the LAN via Moonraker",
    "plugins/print_management/dispatch_ports.py": "printers on the LAN via Moonraker",
    "plugins/print_management/gateway/listener.py": "strict TLS SSLContext for the native protocol gateway listener",
    "plugins/print_management/gateway/media_relay.py": "local camera media relay stream for the Hub",
    "plugins/print_management/gateway/status_stream.py": "local gateway status stream asyncio queues for the Hub",
    "plugins/print_management/gateway_status_api.py": "local gateway status stream for the Hub",
    "plugins/print_management/usage_cutover.py": "local client CA certificate validation during usage cutover",
    "plugins/print_management/webhooks.py": "egress-validated HTTPS webhook deliveries for opt-in print management subscriptions",
    "release.py": "the signed release download",
    "report.py": "this machine's name",
    "setup_console/voice_tab.py": "the Hub page's local checks",
    "helper/_jobs.py": "pinned HTTPS readiness probe to 127.0.0.1 /setup without proxies or redirects",
    "helper/ops_certs.py": "the root helper's ACME/certificate checks",
    "helper/protocol.py": "the root helper's unix socket",
    "helper/server.py": "the root helper's unix socket",
    "port_handoff.py": "temporary inbound job status on 0.0.0.0 at the old port with private socketpair control",
    "inventory_client.py": "the inventory service",      # the client moved here from spoolman.py
    "setup_page/proxy.py": "this machine",
    "station/__main__.py": "the Weigh Station",
    "station/flow.py": "the Weigh Station",
    "station/http.py": "the Weigh Station",
    "station/pair_request.py": "the Weigh Station",
    "station/panel_net.py": "the Weigh Station",
    "station/server_api.py": "the Weigh Station",
    "station/voice.py": "the Weigh Station",
    "station_client.py": "the Weigh Station",
    "tagsources.py": "tag sources",
    "updates.py": "the signed release download",
    "web/__main__.py": "the web unit",
    "web/app.py": "the web unit",
    "web/auth.py": "the web unit",
    "web/mcp_tools.py": "the web unit",
    "web/push.py": "the web unit",
    "web/slots.py": "the web unit",
}


def _net_of(dotted: str) -> str | None:
    for net in sorted(NET, key=len, reverse=True):
        if dotted == net or dotted.startswith(net + "."):
            return net
    return None


def net_uses(source: str) -> list[tuple[int, str]]:
    """(line, use) for every use of a network module: `import <net>`, a dotted name it resolves to through any alias
    or from-import ("socket.create_connection"), "dynamic import" and "getattr <target>"."""
    tree = ast.parse(source)
    alias: dict[str, str] = {}
    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if _net_of(a.name):
                    out.append((node.lineno, f"import {_net_of(a.name)}"))
                alias[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.module == "importlib" or node.module.startswith("importlib."):
                out.append((node.lineno, "dynamic import"))
            for a in node.names:
                full = f"{node.module}.{a.name}"
                alias[a.asname or a.name] = full
                if _net_of(full) and full == _net_of(full):
                    out.append((node.lineno, f"import {full}"))     # from urllib import request
                elif _net_of(node.module):
                    out.append((node.lineno, f"import {_net_of(node.module)}"))
    parents = {ch: n for n in ast.walk(tree) for ch in ast.iter_child_nodes(n)}
    bases = {id(b) for n in ast.walk(tree) if isinstance(n, ast.ClassDef) for b in n.bases}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
            if name in DYNAMIC:
                out.append((node.lineno, "dynamic import"))
            elif name == "getattr" and node.args:
                target = ast.unparse(node.args[0])
                head = target.split(".")[0]
                if _net_of(alias.get(head, head) + target[len(head):]):
                    out.append((node.lineno, f"getattr {target}"))
        if isinstance(node, (ast.Attribute, ast.Name)) and isinstance(getattr(node, "ctx", None), ast.Load):
            if isinstance(parents.get(node), ast.Attribute):
                continue                                      # the outermost dotted name only
            text = ast.unparse(node)
            head = text.split(".")[0]
            if head not in alias:
                continue
            full = alias[head] + text[len(head):]
            net = _net_of(full)
            if net and full != net:
                out.append((node.lineno, full + (" (base)" if id(node) in bases else "")))
    return out


_NET_TOPS = {n.split(".")[0] for n in NET} - {"http", "urllib", "xmlrpc"}


def enterprise_extra_reports(rel: str, source: str) -> list[str]:
    """The one-level indirect forms (E19, the refuter's T1) in an Enterprise module: a network module reached through
    another module (`egress.socket.create_connection`, `from .egress import socket`), `sys.modules`, a connecting
    method on any object but egress (`loop.create_connection`), and a third-party import outside THIRD_PARTY."""
    tree = ast.parse(source)
    bad = []
    parents = {ch: n for n in ast.walk(tree) for ch in ast.iter_child_nodes(n)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and not isinstance(parents.get(node), ast.Attribute):
            parts = ast.unparse(node).split(".")
            if any(seg in _NET_TOPS for seg in parts[1:]) and parts[0] not in _NET_TOPS:
                bad.append(f"{rel}:{node.lineno} {ast.unparse(node)} (a network module through another)")
        if isinstance(node, ast.Attribute) and ast.unparse(node).startswith("sys.modules"):
            bad.append(f"{rel}:{node.lineno} sys.modules")
        if isinstance(node, ast.ImportFrom):
            if any(a.name.split(".")[0] in _NET_TOPS for a in node.names) and not _net_of(node.module or ""):
                bad.append(f"{rel}:{node.lineno} from {node.module} import a network module")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in CONNECTING_METHODS:
            if ast.unparse(node.func.value) != "egress":
                bad.append(f"{rel}:{node.lineno} {ast.unparse(node.func)}")
    return bad


def third_party_reports(rel: str, source: str) -> list[str]:
    bad = []
    for node in ast.walk(ast.parse(source)):
        mods = ([a.name for a in node.names] if isinstance(node, ast.Import) else
                [node.module] if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module else [])
        for m in mods:
            top = m.split(".")[0]
            if top not in sys.stdlib_module_names and top != "spoolwarden" and top not in THIRD_PARTY:
                bad.append(f"{rel}:{node.lineno} import {m} (not in THIRD_PARTY)")
    return bad


def wrapper_reports(rel: str, source: str) -> list[str]:
    """What breaks the rule in one file: in the Enterprise module (outside the wrapper) a network module that is not
    allowed, a name of one outside ENTERPRISE_ALLOWED, a dynamic import or a getattr on one; elsewhere a file that
    uses a network module and is not in OUTSIDE, or a dynamic import of one."""
    if rel == WRAPPER:
        return []
    uses = net_uses(source)
    if not rel.startswith(ENTERPRISE):
        if not uses:
            return []
        if rel in OUTSIDE:              # one entry per module (E18): a new module is never covered by a folder
            return [f"{rel}:{ln} {u}" for ln, u in uses if u.startswith("getattr")]
        return [f"{rel}:{ln} {u}" for ln, u in uses if u.startswith(("import ", "getattr"))][:1] or [
            f"{rel}: uses a network module and is not in OUTSIDE"]
    bad = enterprise_extra_reports(rel, source)
    for ln, use in uses:
        base = use.endswith(" (base)")
        use = use[:-7] if base else use
        if use in BASE_ONLY or use.split("(")[0] in BASE_ONLY:
            if not base:
                bad.append(f"{rel}:{ln} {use} (only as a class base)")
            continue
        if use.startswith("import "):
            ok = use[7:] in ENTERPRISE_ALLOWED
        elif use == "dynamic import" or use.startswith("getattr"):
            ok = False
        else:
            net = _net_of(use)
            name = use[len(net) + 1:].split(".")[0].split("(")[0]
            ok = net in ENTERPRISE_ALLOWED and (name in ENTERPRISE_ALLOWED[net]
                                                or name in ENTERPRISE_PER_FILE.get(rel, {}).get(net, ()))
        if not ok:
            bad.append(f"{rel}:{ln} {use}")
    return bad


PROBE_FORMS = {      # the refuter's seven outbound forms (N1), each must be reported in an Enterprise module
    "socket.create_connection((h, 1))": "import socket\ndef f(h):\n    socket.create_connection((h, 1))\n",
    "socket.socket().connect": "import socket\ndef f(a):\n    s = socket.socket()\n    s.connect(a)\n",
    "from-import alias": "from socket import create_connection as cc\ndef f(h):\n    cc((h, 1))\n",
    "asyncio.open_connection": "import asyncio\nasync def f(h):\n    await asyncio.open_connection(h, 1)\n",
    "smtplib.SMTP": "import smtplib\ndef f(h):\n    smtplib.SMTP(h)\n",
    "getattr(socket, ...)": "import socket\ndef f(h):\n    getattr(socket, 'create_connection')((h, 1))\n",
    "ssl-wrapped socket": "import socket, ssl\ndef f(c, h):\n    c.wrap_socket(socket.socket()).connect((h, 1))\n",
    "importlib": "import importlib\ndef f(h):\n    importlib.import_module('socket').create_connection((h, 1))\n",
    "__import__": "def f(h):\n    __import__('socket').create_connection((h, 1))\n",
    "http.client": "import http.client\ndef f(h):\n    http.client.HTTPConnection(h).request('GET', '/')\n",
    "urllib": "from urllib import request\ndef f(u):\n    request.urlopen(u)\n",
    # round 3 (T1): allowed names used to connect, and one-level indirect forms
    "HTTPSConnection called": "import http.client\ndef f(h):\n    http.client.HTTPSConnection(h).request('GET', '/')\n",
    "plain HTTPSHandler": ("import urllib.request\ndef f(u):\n    o = urllib.request.OpenerDirector()\n"
                           "    o.add_handler(urllib.request.HTTPSHandler())\n    o.open(u)\n"),
    "egress.socket": "from . import egress\ndef f(h):\n    egress.socket.create_connection((h, 1))\n",
    "from .egress import socket": "from .egress import socket as s\ndef f(h):\n    s.create_connection((h, 1))\n",
    "sys.modules": "import sys\ndef f(h):\n    sys.modules['socket'].create_connection((h, 1))\n",
    "loop.create_connection": ("import asyncio\nasync def f(h):\n"
                               "    await asyncio.get_running_loop().create_connection(asyncio.Protocol, h, 1)\n"),
    "import urllib3": "import urllib3\ndef f(u):\n    urllib3.PoolManager().request('GET', u)\n",
    "import anthropic": "import anthropic\ndef f():\n    anthropic.Anthropic()\n",
}


@pytest.mark.parametrize("form", sorted(PROBE_FORMS))
def test_every_outbound_form_in_an_enterprise_module_is_reported(form):
    """The refuter's N1: a probe module with seven outbound forms; the walk found only one."""
    assert wrapper_reports("enterprise/zz_probe.py", PROBE_FORMS[form]), form


def test_outbound_network_access_is_only_in_the_egress_wrapper():
    """E15: every file of spoolwarden is walked. In the Enterprise module only egress.py (the wrapper) opens, resolves
    or wraps; the other modules use only the harmless names of ENTERPRISE_ALLOWED; every other file that uses a
    network module is listed in OUTSIDE with what it talks to. A new use anywhere fails here until it is placed."""
    bad = []
    for path in sorted(PKG.rglob("*.py")):
        rel = path.relative_to(PKG).as_posix()
        bad += wrapper_reports(rel, path.read_text(encoding="utf-8"))
    assert bad == [], bad
    stale = [k for k in OUTSIDE if not (PKG / k).is_file() or not net_uses((PKG / k).read_text(encoding="utf-8"))]
    assert stale == [], f"listed in OUTSIDE but no network use: {stale}"
    assert not [k for k in OUTSIDE if k.endswith("/")], "OUTSIDE entries are modules, never folders (E18)"
    unknown = [r for p in sorted(PKG.rglob("*.py"))
               for r in third_party_reports(p.relative_to(PKG).as_posix(), p.read_text(encoding="utf-8"))]
    assert unknown == [], unknown


# functions that may open an AF_INET socket only to bind 127.0.0.1 port 0 and read the free port back
LOOPBACK_PORT_SEAMS = {("enterprise/store/drill.py", "_loopback_port")}


# functions that may wrap an already open database socket only to shut it down (a stalled server never answers)
SHUTDOWN_SEAMS = {("enterprise/store/restore/stall.py", "cut")}


def test_the_allowed_seams_hold():
    """The names ENTERPRISE_ALLOWED lets through are harmless only as used: socket.socket with AF_UNIX (the root
    helper) or, in LOOPBACK_PORT_SEAMS only, AF_INET bound to 127.0.0.1 port 0, socket.create_connection never called, urlopen only beside the _ORIG_URLOPEN seam, every wrap_socket and
    HTTPSConnection subclass on a socket from egress.create_connection, and the wrapper's entry points filter."""
    for path in sorted(PKG.rglob("*.py")):
        rel = path.relative_to(PKG).as_posix()
        if not rel.startswith(ENTERPRISE) or rel == WRAPPER:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)]
            names = {ast.unparse(c.func) for c in calls}
            for c in calls:
                text = ast.unparse(c.func)
                if text == "socket.socket" and (rel, fn.name) in LOOPBACK_PORT_SEAMS:
                    # the drill's throwaway cluster listens on loopback TCP on Windows (no Unix socket folder
                    # there): a free port is found by binding 127.0.0.1 port 0; nothing is connected or sent
                    assert c.args and ast.unparse(c.args[0]) == "socket.AF_INET", (rel, fn.name)
                    binds = [b for b in calls if ast.unparse(b.func).endswith(".bind")]
                    assert binds and all(ast.unparse(b.args[0]) == "('127.0.0.1', 0)" for b in binds), (rel, fn.name)
                    assert not any(ast.unparse(b.func).split(".")[-1] in {"connect", "connect_ex", "send",
                                                                          "sendto", "sendall", "listen"}
                                   for b in calls), (rel, fn.name)
                elif text == "socket.socket" and (rel, fn.name) in SHUTDOWN_SEAMS:
                    assert not c.args and [k.arg for k in c.keywords] == ["fileno"], (rel, fn.name)
                    assert not any(ast.unparse(b.func).split(".")[-1] in {"connect", "connect_ex", "send", "sendto",
                                                                          "sendall", "recv", "bind", "listen"}
                                   for b in calls), (rel, fn.name)
                elif text == "socket.socket":
                    assert c.args and ast.unparse(c.args[0]) == "socket.AF_UNIX", (rel, fn.name)
                assert text != "socket.create_connection", (rel, fn.name)
                if text.endswith("urlopen"):
                    assert "_ORIG_URLOPEN" in ast.unparse(fn), (rel, fn.name)
                if text.endswith(".wrap_socket"):
                    assert "egress.create_connection" in names or fn.name == "connect", (rel, fn.name)
        for cls in [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]:
            if any(ast.unparse(b).endswith("HTTPSConnection") for b in cls.bases):
                connect = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "connect")
                assert "egress.create_connection" in ast.unparse(connect), (rel, cls.name)
    wrapper = ast.parse((PKG / WRAPPER).read_text(encoding="utf-8"))
    fns = {n.name: n for n in wrapper.body if isinstance(n, ast.FunctionDef)}
    filters = {"refused_address", "_refuse_literal", "proxy_address", "_connect_direct", "getaddrinfo",
               "_ldap_server_class"}
    for entry in ("create_connection", "getaddrinfo", "proxy_address", "ldap_server", "_connect_direct",
                  "_ldap_server_class"):
        called = {ast.unparse(c.func).split(".")[-1] for c in ast.walk(fns[entry]) if isinstance(c, ast.Call)}
        assert called & filters, f"egress.{entry} applies no filter"


REFUTER_ADDRESSES = [("127.0.0.1", 7912), ("fd00:ec2::254", 80), ("169.254.169.254", 80), ("fe80::1", 636)]


@pytest.mark.parametrize("rel", ["setup_console/zz_new.py", "web/zz_new.py", "bridge/zz_new.py", "station/zz_new.py"])
def test_a_new_module_in_a_listed_folder_is_not_covered(rel):
    """The refuter's T2: folder entries in OUTSIDE let a new module in setup_console/ or web/ connect unseen (E18)."""
    assert wrapper_reports(rel, "import socket\ndef f(h):\n    socket.create_connection((h, 1))\n")


# ---------------------------------------------------------------- P10 at run time (E19): an audit hook on connect

_CONNECTS: dict = {"on": False, "seen": []}


def _connect_hook(event, args):
    """Every socket.connect while a test drives an outbound path: the address, and whether the egress wrapper (or
    ldap3, whose Server only egress.ldap_server makes) is on the stack. The connect is then refused, so nothing leaves
    the test box."""
    if event != "socket.connect" or not _CONNECTS["on"]:
        return
    sock, address = args
    if getattr(sock, "family", None) == getattr(socket, "AF_UNIX", object()):
        return
    import traceback
    files = [f.filename.replace("\\", "/") for f in traceback.extract_stack()]
    wrapped = any(f.endswith("/enterprise/egress.py") or "/ldap3/" in f for f in files)
    _CONNECTS["seen"].append((str(address[0]).split("%")[0], int(address[1]), wrapped))
    raise OSError("connect refused by the test's audit hook")


@pytest.fixture
def connects(monkeypatch):
    """The audit hook (installed once per process; on only inside this fixture) and a resolver: `answer(ip)` makes
    every name resolve to ip. Yields the list of (address, port, through the wrapper) connects that were tried."""
    if not getattr(sys, "_fk_c2_connect_hook", False):
        sys.addaudithook(_connect_hook)
        sys._fk_c2_connect_hook = True
    state = {"ip": "93.184.215.14"}
    real = socket.getaddrinfo

    def fake(host, port, *a, **k):
        try:
            literal = egress.literal_address(str(host).strip("[]")) is not None
        except ValueError:
            literal = True
        if literal:
            return real(host, port, *a, **k)
        ip = state["ip"]
        fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
        sockaddr = (ip, int(port or 0), 0, 0) if fam == socket.AF_INET6 else (ip, int(port or 0))
        return [(fam, socket.SOCK_STREAM, 6, "", sockaddr)]
    monkeypatch.setattr(socket, "getaddrinfo", fake)
    _CONNECTS["seen"] = []
    _CONNECTS["on"] = True
    try:
        yield SimpleNamespace(seen=_CONNECTS["seen"], answer=lambda ip: state.__setitem__("ip", ip))
    finally:
        _CONNECTS["on"] = False


def _paths():
    """Every Enterprise outbound path (E19), each as host -> a call that reaches it: OIDC discovery, the token and
    JWKS fetches (the back-channel key fetch, when merged, is the same _fetch_json), ACME, SIEM webhook and syslog,
    LDAP, and the egress proxy by name. SCIM makes no outbound connection."""
    from spoolwarden.enterprise import acme_client, ldap_auth, oidc_auth
    from spoolwarden.enterprise.siem import transport as siem_transport

    def web(h):
        return f"[{h}]" if ":" in h else h
    return {
        "oidc discovery": lambda h: oidc_auth.discover(f"https://{web(h)}/t"),
        "oidc token": lambda h: oidc_auth._fetch_json(f"https://{web(h)}/token", data=b"x=1"),
        "oidc jwks": lambda h: oidc_auth._fetch_json(f"https://{web(h)}/jwks"),
        "acme": lambda h: acme_client._http_request("GET", f"https://{web(h)}/directory"),
        "siem webhook": lambda h: siem_transport._send_webhook({"kind": "x"}, {"webhook_url": f"https://{web(h)}/in"}),
        "siem syslog": lambda h: siem_transport._send_syslog({"kind": "x", "at": "2026-01-01T00:00:00Z"},
                                                   {"syslog_host": h, "syslog_port": 6514, "syslog_tls": False}),
        "ldap": lambda h: ldap_auth.test_connection({"url": f"ldaps://{web(h)}:636", "base_dn": "dc=x"}, bind_pw="pw"),
        "egress proxy": lambda h: (policy.save_policy(_pol(network={"egress_proxy": f"{web(h)}:3128"})),
                                   egress.create_connection(("idp.example.com", 443), 5)),
    }


PATHS = ["oidc discovery", "oidc token", "oidc jwks", "acme", "siem webhook", "siem syslog", "ldap", "egress proxy"]


def _drive(call, host):
    try:
        call(host)
    except Exception:  # noqa: BLE001 - every path fails here (the hook refuses the connect); what counts is `seen`
        pass


@pytest.mark.parametrize("path", PATHS)
def test_every_enterprise_outbound_path_connects_only_through_the_wrapper(path, connects, pg_store):
    """E19: driven against a name answering a public address (93.184.215.14; the hook stops the connect), each path tries exactly that address, from inside
    egress.py (or ldap3 for LDAP); against a name answering each refused address, and that address as a literal, it
    tries nothing."""
    call = _paths()[path]
    # fail closed: egress reads the saved policy at each connection, so a store with no policy connects to nothing
    policy.save_policy(_pol())
    _drive(call, "endpoint.example.com")
    assert connects.seen and all(ip == "93.184.215.14" and wrapped for ip, _, wrapped in connects.seen), connects.seen
    for ip, _port in REFUTER_ADDRESSES:
        connects.seen.clear()
        connects.answer(ip)
        _drive(call, "endpoint.example.com")
        _drive(call, ip)
        assert connects.seen == [], (path, ip, connects.seen)
        connects.answer("93.184.215.14")


RUNTIME_PROBES = {   # the refuter's forms, run: the hook sees each connect outside the wrapper
    "socket.create_connection": lambda h: socket.create_connection((h, 1), 2),
    "socket.socket().connect": lambda h: socket.socket().connect((socket.getaddrinfo(h, 1)[0][4][0], 1)),
    "http.client.HTTPSConnection": lambda h: http.client.HTTPSConnection(h, 1, timeout=2).request("GET", "/"),
    "OpenerDirector + HTTPSHandler": lambda h: _plain_opener().open(f"https://{h}:1/", timeout=2),
    "smtplib.SMTP": lambda h: smtplib.SMTP(h, 1, timeout=2),
    "asyncio.open_connection": lambda h: asyncio.run(asyncio.open_connection(h, 1)),
}


def _plain_opener():
    o = urllib.request.OpenerDirector()
    o.add_handler(urllib.request.HTTPSHandler())
    return o


@pytest.mark.parametrize("form", sorted(RUNTIME_PROBES))
def test_the_audit_hook_catches_the_probe_forms_at_run_time(form, connects):
    """A form the static walk would miss is still caught when a test drives it: a connect outside the wrapper."""
    connects.answer("127.0.0.1")
    _drive(RUNTIME_PROBES[form], "probe.example.com")
    assert connects.seen and not any(wrapped for _, _, wrapped in connects.seen), connects.seen




@pytest.mark.parametrize("addr", REFUTER_ADDRESSES, ids=[a for a, _ in REFUTER_ADDRESSES])
def test_a_name_in_direct_mode_is_resolved_and_filtered_inside_the_wrapper(addr, monkeypatch):
    """The refuter's N2: egress.create_connection handed a host NAME to socket.create_connection, whose own lookup is
    unfiltered: a name answering each of these was connected to."""
    ip, port = addr
    fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, *a, **k: [(fam, socket.SOCK_STREAM, 6, "", (ip, port))])
    seen = _record_connects(monkeypatch)
    with pytest.raises(OSError) as e:
        egress.create_connection(("evil.example", port), 5, proxy=None)
    assert seen == [] and ip in str(e.value), (seen, e.value)
    with pytest.raises(socket.gaierror):
        egress.getaddrinfo("evil.example", port)


def test_a_name_in_direct_mode_connects_to_its_allowed_answer_only(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.9", 443))])
    seen = _record_connects(monkeypatch)
    with pytest.raises(OSError, match="recorded"):
        egress.create_connection(("idp.example.com", 443), 5, proxy=None)
    assert seen == [("203.0.113.9", 443)]


def test_a_failed_oidc_discovery_keeps_the_discovered_endpoints(tmp_path, monkeypatch, pg_store):
    """The refuter's N3: with jwks_uri on another host, an hourly run whose discovery timed out rewrote the drop-in
    without that host, restarted the kit and logged "changed" (E8d: keep the last addresses, say lookup_failed)."""
    events = []
    monkeypatch.setattr(event_sink, "emit_stored", lambda kind, subject, data=None, **k: events.append(data))
    policy.save_policy(_pol(toggles={"oidc_sso": True}, oidc={"issuer_url": "https://login.example.com"}))
    ex = apply._Exec(lambda cmd: None, tmp_path, tmp_path)
    monkeypatch.setattr(ex, "dry", False)
    table = {"login.example.com": ["198.51.100.1"], "jwks.example.net": ["203.0.113.9"]}
    answer = {"doc": {"jwks_uri": "https://jwks.example.net/k"}}

    def discover(issuer):
        if isinstance(answer["doc"], Exception):
            raise answer["doc"]
        return answer["doc"]
    monkeypatch.setattr(apply_egress, "_oidc_discover", lambda pol: discover)
    assert apply_egress._write_enterprise_egress(ex, True, resolve=lambda h: table[h])
    answer["doc"] = OSError("timed out")
    assert apply_egress._write_enterprise_egress(ex, True, resolve=lambda h: table[h]) is False
    dropin = tmp_path / apply_systemd_units.ENTERPRISE_EGRESS_DROPIN.lstrip("/")
    assert apply_egress.egress_allowed(dropin.read_text(encoding="utf-8")) == ["198.51.100.1", "203.0.113.9"]
    assert [e["state"] for e in events] == ["changed", "lookup_failed"], events
    assert "oidc discovery login.example.com" in events[1]["changes"]


LDAP_ATTACKS = ["ldap://127.0.0.1:7912", "ldaps://[fd00:ec2::254]:80", "ldaps://169.254.169.254:80",
                "ldaps://[fe80::1]:636", "ldaps://localhost:636", "ldaps://0x7f000001:636"]


@pytest.mark.parametrize("url", LDAP_ATTACKS)
def test_ldap_to_a_refused_address_opens_no_socket(url, monkeypatch):
    """The refuter's attack: ldap_auth.test_connection opened sockets to each of these (ldap3 connects by itself)."""
    from spoolwarden.enterprise import ldap_auth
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
    from spoolwarden.enterprise import ldap_auth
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
    return ex, events, tmp_path / apply_systemd_units.ENTERPRISE_EGRESS_DROPIN.lstrip("/")


def test_the_order_of_the_answers_is_no_change(tmp_path, monkeypatch, pg_store):
    """The refuter: answers [a, b], [b, a], [a, b] rewrote the drop-in, restarted the kit and logged an event 3 times."""
    ex, events, _ = _egress_writer(tmp_path, monkeypatch)
    changed = []
    for answer in (["10.1.1.2", "10.1.1.1"], ["10.1.1.1", "10.1.1.2"], ["10.1.1.2", "10.1.1.1"]):
        changed.append(apply_egress._write_enterprise_egress(ex, True, resolve=lambda h, a=answer: a, discover=False))
    assert changed == [True, False, False] and len(events) == 1, (changed, events)


def test_a_failed_lookup_keeps_the_last_drop_in_and_says_so(tmp_path, monkeypatch, pg_store):
    """The refuter: one `Temporary failure in name resolution` deleted the drop-in, restarted the kit and logged
    "removed": the timer turned a DNS blip into an outage."""
    ex, events, dropin = _egress_writer(tmp_path, monkeypatch)
    assert apply_egress._write_enterprise_egress(ex, True, resolve=lambda h: ["10.1.1.1"], discover=False)

    def blip(host):
        raise OSError("Temporary failure in name resolution")
    assert apply_egress._write_enterprise_egress(ex, True, resolve=blip, discover=False) is False
    assert apply_egress.egress_allowed(dropin.read_text(encoding="utf-8")) == ["10.1.1.1"]
    assert [e["state"] for e in events] == ["changed", "lookup_failed"], events
    assert "dc.corp.example" in events[1]["changes"] and "10.1.1.1" in events[1]["changes"]


# ---------------------------------------------------------------- F-110: a same-host proxy that is not trusted

def _request(peer: str, **headers):
    return SimpleNamespace(client=SimpleNamespace(host=peer),
                           headers=Headers(raw=[(k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()]))


@pytest.fixture
def note_reset(monkeypatch):
    from spoolwarden.enterprise import forwarded
    monkeypatch.setattr(forwarded, "_last_note", 0.0)


def _ent_on():
    c = config.load()
    c["modules"]["enterprise"] = True
    config.save(c)
    return config.load()


def _rows(cfg):
    return [r for r in status.collect(cfg) if r.key == "hub.proxy-untrusted"]


def test_loopback_requests_carrying_x_forwarded_for_raise_a_status_row(owned, note_reset, pg_store):  # noqa: F811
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


def test_no_row_without_x_forwarded_for_for_the_web_units_hop_or_with_the_module_off(owned, note_reset, pg_store):  # noqa: F811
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
def sm(spoolman_url, monkeypatch, pg_store):
    from spoolwarden.enterprise.users import passwords as users_passwords
    monkeypatch.setattr(users_passwords, "SCRYPT", {"n": 2 ** 10, "r": 8, "p": 1, "maxmem": 2 ** 26})
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    pairing.make_cert("fkhost", [], config.paths().etc)
    sessions.clear_rate_limits()
    helper_client.set_transport(setup_helper.handle)
    try:
        s = Spoolman(spoolman_url)
        s.ensure_fields()
        yield s
    finally:
        helper_client.set_transport(None)
        sessions.clear_rate_limits()


def _device(name: str = "", **kw) -> str:
    return pairing.redeem_code(pairing.issue(name, **kw).code)


@pytest.mark.parametrize("kind", ["legacy", "cli"])
def test_an_administrator_class_device_role_meets_the_admin_allow_list_for_every_kind(sm, kind, monkeypatch):
    """Device roles (and every kind but legacy and Home Assistant) skipped the admin allow-list. No device kind may
    hold an administrator-class role (all seven are policy.NO_ADMIN_DEVICE_ROLE_KEYS): making the role so is refused
    for every kind, and a role that reads administrator-class anyway is refused at use, before any allow-list."""
    from spoolwarden.web.slots import CLI_DEVICE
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
    with pytest.raises(rbac.RoleError, match=f"devices.{kind}_role"):
        rbac.update_role("helper", functions={"spools.inventory": rbac.RO, "system.settings": rbac.RW})
    assert not rbac.is_admin_role("helper")
    # the store refuses the change too (policy.role_device_admin_guard), so only a damaged read can make it so
    real = rbac.is_admin_role
    monkeypatch.setattr(rbac, "is_admin_role", lambda rid, **kw: rid == "helper" or real(rid, **kw))
    r = c.get("/api/spools", headers=h)
    assert r.status_code == 403 and r.json()["error"] == "forbidden", r.text


@pytest.mark.parametrize("key", ["legacy_role", "web_role", "intake_role", "station_role", "cli_role", "ha_role",
                                 "reader_role"])
def test_device_role_settings_refuse_an_administrator_class_role(key, pg_store):
    """Reviewer A: devices.web_role=administrator was accepted (only the id's pattern was checked). The kinds are
    policy.NO_ADMIN_DEVICE_ROLE_KEYS."""
    admins = [{"id": "u1", "username": "boss", "role": "administrator", "active": True}]
    rbac.create_role("sysrw", "System RW", {}, {"system.settings": rbac.RW})
    for role in ("administrator", "sysrw"):
        pol = _pol(devices={key: role})
        with pytest.raises(policy.PolicyError, match=f"devices.{key}"):
            policy.validate_policy_change(pol, admins)
    policy.validate_policy_change(_pol(devices={key: "viewer"}), admins)
    # all seven device kinds are covered (legacy_role included)
    assert tuple(policy.NO_ADMIN_DEVICE_ROLE_KEYS) == tuple(policy.DEVICE_ROLE_KEYS) and len(policy.DEVICE_ROLE_KEYS) == 7


def test_the_command_line_refuses_an_administrator_class_device_role(monkeypatch, capsys, pg_store):
    monkeypatch.setattr(cli.context, "_is_root", lambda: True)
    ap, _, _ = cli._build_parser()
    assert enterprise_ops._enterprise_devices(ap.parse_args(["enterprise", "devices", "--role", "web=administrator"])) == 1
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
    from spoolwarden import alerts_api
    from spoolwarden.web.slots import INTAKE_DEVICE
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


def test_a_device_role_cannot_be_made_administrator_class_afterwards(pg_store):
    """The refuter's R4: cli_role=helper, then `update_role` added devices.paired RW: no refusal (E8b)."""
    rbac.create_role("helper", "Helper", {}, {"spools.inventory": rbac.RO})
    policy.save_policy(_pol(devices={"cli_role": "helper"}))
    with pytest.raises(rbac.RoleError, match="devices.cli_role"):
        rbac.update_role("helper", functions={"spools.inventory": rbac.RO, "devices.paired": rbac.RW})
    assert not rbac.is_admin_role("helper")
    rbac.update_role("helper", functions={"spools.inventory": rbac.RW})        # a non-admin change stays allowed


def test_an_unknown_device_role_is_refused_and_cannot_be_created_admin_class_later(pg_store):
    """The refuter's R5: web_role="future" (no such role) was accepted; creating `future` with system.settings RW
    afterwards left an administrator-class web role."""
    admins = [{"id": "u1", "username": "boss", "role": "administrator", "active": True}]
    with pytest.raises(policy.PolicyError, match="devices.web_role"):
        policy.validate_policy_change(_pol(devices={"web_role": "future"}), admins)
    # the store holds no device role that names a missing role (policy.device_role references policy.role), so an
    # older policy naming `future` cannot be saved either, and an administrator-class `future` made later is held by
    # no device
    # save_policy refuses with PolicyError (its callers' one error); the store's constraint is the cause
    with pytest.raises(policy.PolicyError, match="device_role_role_id_fkey") as refused:
        policy.save_policy(_pol(devices={"web_role": "future"}))
    assert isinstance(refused.value.__cause__, ConstraintViolation), repr(refused.value.__cause__)
    rbac.create_role("future", "Future", {}, {"system.settings": rbac.RW})
    assert policy.load_policy()["devices"]["web_role"] != "future"


def test_an_administrator_class_role_on_a_cli_token_is_refused_at_use(sm, monkeypatch):
    """The refuter's R4 at request time: the CLI token's `DELETE /api/pair` went 403 -> 200 with the default empty
    allow-list once its role was made administrator-class. Whatever made it so, the kind refuses it (E8b)."""
    from spoolwarden.web.slots import CLI_DEVICE
    _multiuser_legacy()
    rbac.create_role("helper", "Helper", {}, {"printers.manage": rbac.RW})
    pol = policy.load_policy()
    pol["devices"]["cli_role"] = "helper"
    policy.save_policy(pol)
    tok = _device(CLI_DEVICE)
    with pytest.raises(rbac.RoleError, match="devices.cli_role"):
        rbac.update_role("helper", functions={"printers.manage": rbac.RW, "devices.paired": rbac.RW})
    # the store refuses the change too (policy.role_device_admin_guard): only a damaged read can make it so
    real = rbac.is_admin_role
    monkeypatch.setattr(rbac, "is_admin_role", lambda rid, **kw: rid == "helper" or real(rid, **kw))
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


# this probe's own missing import is the point of it: the run-time rule of the guard leaves it alone
test_a_skip_raised_while_an_import_error_is_handled_fails_whatever_its_reason._fk_expects_import_error = True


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


def test_returns_after_an_import_failure():
    try:
        import filament_kit_no_such_module_c2  # noqa: F401,F811
    except Exception:
        return
    assert False
'''


def test_the_guard_fails_both_skips_in_a_real_run(tmp_path):
    tests = Path(__file__).resolve().parent
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(tests)!r})\n"
        "from enterprise_no_skip import pytest_make_collect_report, pytest_runtest_call, pytest_runtest_makereport"
        "  # noqa: F401\n",
        encoding="utf-8")
    (tmp_path / "test_enterprise_probe_c2.py").write_text(_PROBE, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-rA", "-p", "no:cacheprovider", "-p", "no:randomly",
                        "-c", str(tmp_path / "pytest.ini"), "--rootdir", str(tmp_path), str(tmp_path)],
                       capture_output=True, text=True, timeout=120, env=env, cwd=tmp_path)
    out = r.stdout + r.stderr
    failing = ["test_marker_after_a_caught_import", "test_skip_inside_an_import_handler"]
    if sys.platform.startswith("linux"):
        failing += ["test_posix_words_on_linux", "test_needs_root", "test_returns_after_an_import_failure"]
    for name in failing:
        # a skipif marker is decided at setup: the guard's failure then reads ERROR
        assert re.search(rf"^(FAILED|ERROR) test_enterprise_probe_c2\.py::{name}\b", out, re.M), (name, out[-3000:])
    assert re.search(r"^SKIPPED .*test_enterprise_probe_c2\.py:\d+: Windows only", out, re.M), out[-3000:]


# (file, line text) of an import handler that does not re-raise, with the reason it is not a silent pass
# (file, function) of an import-guard shape kept on purpose, with the reason
IMPORT_GUARDS_ALLOWED = {
    ("test_enterprise_c2_g_net.py", "test_a_skip_raised_while_an_import_error_is_handled_fails_whatever_its_reason"):
        "a probe of the guard itself: the skip it raises is caught and checked",
    ("test_enterprise_fix_g8_supply.py", "test_the_pins_the_base_install_is_held_to_satisfy_the_base_requirements"):
        "reads the installed distributions' Requires-Dist to check the lock's pins; no import is skipped or swallowed",
    ("test_enterprise_fix_g2_helper.py", "test_f002_a_sealed_administrator_session_reaches_root_operations"):
        "__import__('os') asks whether the platform has geteuid; os is always there",
    ("test_enterprise_fix_g2_helper.py", "test_f035_acme_install_takes_only_a_cert_for_roots_pending_key"):
        "__import__('os') asks whether the platform has geteuid; os is always there",
}
_DYNAMIC_CHECKS = {"find_spec", "import_module", "__import__", "find_loader", "load_module", "spec_from_file_location"}


def import_guards(source: str):
    """(function, line, shape) for every import-guard shape (E15): a try whose body imports (statement or dynamic call)
    with any handler that does not re-raise (ImportError, Exception, BaseException, a tuple or bare), a dynamic
    import or find_spec check, a `sys.modules` membership or get check, `except*` (TryStar), `contextlib.suppress`
    around an import, and an importlib.metadata probe (version, distribution, PackageNotFoundError) (E19)."""
    tree = ast.parse(source)
    owner: dict = {}

    def walk(node, name):
        for ch in ast.iter_child_nodes(node):
            inner = ch.name if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else name
            owner[ch] = inner
            walk(ch, inner)
    walk(tree, "<module>")

    def dynamic(n) -> bool:
        return isinstance(n, ast.Call) and ast.unparse(n.func).split(".")[-1] in _DYNAMIC_CHECKS

    def imports_in(body) -> bool:
        return any(isinstance(n, (ast.Import, ast.ImportFrom)) or dynamic(n) for b in body for n in ast.walk(b))

    tries = (ast.Try, getattr(ast, "TryStar", ast.Try))
    for node in ast.walk(tree):
        if isinstance(node, (ast.With, ast.AsyncWith)) and imports_in(node.body) and any(
                isinstance(i.context_expr, ast.Call) and ast.unparse(i.context_expr.func).split(".")[-1] == "suppress"
                for i in node.items):
            yield owner.get(node, "<module>"), node.lineno, "contextlib.suppress around an import"
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
            if any(n.startswith(("importlib.metadata", "importlib_metadata", "pkg_resources")) for n in names):
                yield owner.get(node, "<module>"), node.lineno, "importlib.metadata probe"
        if isinstance(node, ast.Attribute) and ast.unparse(node).startswith(("importlib.metadata", "pkg_resources")):
            yield owner.get(node, "<module>"), node.lineno, "importlib.metadata probe"
        if isinstance(node, tries):
            imports = imports_in(node.body)
            for h in node.handlers:
                if imports and not any(isinstance(n, ast.Raise) for b in h.body for n in ast.walk(b)):
                    yield owner.get(node, "<module>"), h.lineno, f"except {ast.unparse(h.type) if h.type else ''}"
        elif dynamic(node):
            yield owner.get(node, "<module>"), node.lineno, "dynamic import check"
        elif isinstance(node, ast.Compare) and any(isinstance(o, (ast.In, ast.NotIn)) for o in node.ops) and any(
                ast.unparse(c).endswith("sys.modules") for c in node.comparators):
            yield owner.get(node, "<module>"), node.lineno, "sys.modules check"
        elif isinstance(node, ast.Call) and ast.unparse(node.func).endswith("sys.modules.get"):
            yield owner.get(node, "<module>"), node.lineno, "sys.modules check"


GUARD_PROBES = {
    "except ImportError: return": "def t():\n    try:\n        import x\n    except ImportError:\n        return\n",
    "except Exception: return": "def t():\n    try:\n        import x\n    except Exception:\n        return\n",
    "except BaseException: pass": "def t():\n    try:\n        import x\n    except BaseException:\n        pass\n",
    "bare except": "def t():\n    try:\n        import x\n    except:\n        x = None\n",
    "tuple": "def t():\n    try:\n        import x\n    except (OSError, ImportError):\n        return\n",
    "find_spec": "import importlib.util\ndef t():\n    if importlib.util.find_spec('x') is None:\n        return\n",
    "import_module in try": ("import importlib\ndef t():\n    try:\n        importlib.import_module('x')\n"
                             "    except Exception:\n        return\n"),
    "sys.modules": "import sys\ndef t():\n    if 'x' not in sys.modules:\n        return\n",
    "sys.modules.get": "import sys\ndef t():\n    if sys.modules.get('x') is None:\n        return\n",
    # round 3 (T3)
    "contextlib.suppress": "import contextlib\ndef t():\n    with contextlib.suppress(ImportError):\n        import x\n",
    "except*": "def t():\n    try:\n        import x\n    except* ImportError:\n        return\n",
    "importlib.metadata": ("import importlib.metadata\ndef t():\n    try:\n        importlib.metadata.version('x')\n"
                           "    except importlib.metadata.PackageNotFoundError:\n        return\n"),
    "from importlib.metadata": ("from importlib.metadata import PackageNotFoundError, version\ndef t():\n"
                                "    try:\n        version('x')\n    except PackageNotFoundError:\n        return\n"),
}

@pytest.mark.parametrize("shape", sorted(GUARD_PROBES))
def test_every_import_guard_shape_is_found(shape):
    """The refuter's N4: `except Exception: return` around an import and a find_spec check passed unflagged."""
    assert list(import_guards(GUARD_PROBES[shape])), shape


def test_no_enterprise_test_swallows_an_import_error():
    """The refuter (and X-g-01): `except ImportError: return` in test_enterprise_sso.py passed without the extra, and
    test_enterprise_ciso_regression.py swapped in a fake lxml and signxml. Every import-guard shape in a
    test_enterprise_*.py file fails unless its (file, function) is in IMPORT_GUARDS_ALLOWED with a reason (E15)."""
    found, used = [], set()
    for path in sorted(Path(__file__).resolve().parent.glob("test_enterprise_*.py")):
        for fn, lineno, shape in import_guards(path.read_text(encoding="utf-8")):
            if (path.name, fn) in IMPORT_GUARDS_ALLOWED:
                used.add((path.name, fn))
            else:
                found.append(f"{path.name}:{lineno} {fn} {shape}")
    assert found == [], found
    assert used == set(IMPORT_GUARDS_ALLOWED), f"allowed but gone: {set(IMPORT_GUARDS_ALLOWED) - used}"


# ---------------------------------------------------------------- F-118: the lock never downgrades the base install

def test_a_pin_older_than_the_installed_base_copy_is_found():
    have = {"cryptography": "51.0.0", "cffi": "2.1.1", "certifi": "2025.1.1"}

    def installed(name):
        if name not in have:
            raise apply_egress.importlib.metadata.PackageNotFoundError(name)
        return have[name]
    found = apply_egress.enterprise_downgrades(installed=installed)
    assert [(n, h) for n, h, _ in found] == [("cryptography", "51.0.0")], found
    pins = {n: p for n, _, p in found}
    assert pins["cryptography"] in apply_egress.ENTERPRISE_REQUIREMENTS.read_text(encoding="utf-8")


def test_apply_refuses_to_install_a_lock_that_would_downgrade(tmp_path, monkeypatch, capsys):
    """Reviewer B: each `modules apply` reset cryptography, cffi and certifi to the lock's pins, possibly older than
    the base install's copies."""
    ran: list[list[str]] = []
    ex = apply._Exec(ran.append, tmp_path, tmp_path)
    monkeypatch.setattr(ex, "dry", False)
    monkeypatch.setattr(apply, "enterprise_downgrades", lambda *a, **k: [("cryptography", "51.0.0", "50.0.2")],
                        raising=False)
    with pytest.raises(apply.ApplyError) as e:        # the step stops apply: Enterprise cannot work without the pins
        apply_egress._enterprise_deps(ex)
    assert ran == [] and "cryptography 51.0.0 (pinned 50.0.2)" in str(e.value), (ran, str(e.value))


def test_apply_stops_with_the_error_and_installs_nothing_when_the_base_took_newer_than_the_pins(tmp_path, monkeypatch,
                                                                                                capsys):
    """Brief 22: Enterprise on (saved config or the menu, both reach this action) but the base install could not read
    the lock's pins and took the newest: `modules apply` stops at the dependency step, with the reason, before any pip
    or database command. Before, the step printed an error and apply went on to the database."""
    ran: list[list[str]] = []
    monkeypatch.setattr(apply, "enterprise_downgrades", lambda *a, **k: [("cryptography", "51.0.1", "50.0.2")],
                        raising=False)
    acts = [apply.Action("enterprise_deps", ""), apply.Action("enterprise_db", "on")]
    with pytest.raises(apply.ApplyError) as e:
        apply.execute(acts, run=ran.append, root=tmp_path, resources=tmp_path)
    assert ran == [], ran
    assert "enterprise_deps" in str(e.value) and "cryptography 51.0.1 (pinned 50.0.2)" in str(e.value)
    assert "FAIL enterprise_deps" in capsys.readouterr().out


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
