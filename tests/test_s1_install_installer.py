"""The installer and uninstaller (RTA-X0268): an empty list of units to stop is no error; the settings and systemd
folders are the ones the run was given; the remote files the uninstaller removes come back when nginx does not accept
the configuration without them; and a certificate accepted with --trust-cert is checked on every connection of the
update's preflight, not once after its reads."""
from __future__ import annotations

import datetime
import hashlib
import http.server
import json
import ssl
import subprocess
import threading
from pathlib import Path

import pytest

from test_update_migration import (  # noqa: F401  (the fake root and the cut-out install.sh functions)
    BASH, INSTALL_SH, ROOT, _stub, box, calls, harness, pf, unix)

UNINSTALL = ROOT / "install" / "uninstall.sh"  # the uninstaller under test
INFO = "/info"  # the route the test asks for (the test server answers every GET)
SOURCE_NAME = "old inventory"  # the name the test server gives in its answer


# ---------------------------------------------------------------- 1. an empty list of units


@unix
def test_x0268_a_hub_with_no_service_or_timer_to_stop_goes_on(box, harness):  # noqa: F811
    _stub(box, "systemctl", 'echo "systemctl $*" >> "$BOX_LOG"; if [ "$1" = stop ] && [ $# -lt 2 ]; then '
                            'echo "Too few arguments." >&2; exit 1; fi; exit 0')
    _stub(box, "python3", "exit 0")                      # the preflight's check passes
    _stub(box, "hubcli", 'echo "cli $*" >> "$BOX_LOG"')
    venv = box.root / "venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "python").write_text("#!/bin/bash\nexit 0\n")      # lists no unit, records the version
    (venv / "python").chmod(0o755)
    f = harness("migrate_before_install")
    p = subprocess.run([BASH, str(f)], capture_output=True, text=True, timeout=60, env=box.env)
    assert p.returncode == 0, p.stderr
    assert "systemctl stop" not in calls(box)            # no bare stop, which systemd refuses


# ---------------------------------------------------------------- 2. the folders the run was given


def test_x0268_install_sh_reads_and_owns_the_settings_folder_it_was_given():
    text = INSTALL_SH.read_text(encoding="utf-8")
    after = text[text.index('SAVED_DIR="${SPOOLWARDEN_ETC:-'):]
    assert '"$ETC/config.' not in after and '"$ETC/$cf"' not in after


def test_x0268_uninstall_sh_names_the_systemd_folder_only_through_systemd_dir():
    lines = [ln for ln in UNINSTALL.read_text(encoding="utf-8").splitlines()
             if "/etc/systemd/system" in ln and not ln.lstrip().startswith("#")]
    assert all("${SYSTEMD_DIR:-/etc/systemd/system}" in ln for ln in lines), lines


# ---------------------------------------------------------------- 3. nginx keeps what it still needs


def _remote_block() -> str:
    text = UNINSTALL.read_text(encoding="utf-8")
    if "# BEGIN remote-files removal" not in text:
        pytest.fail("the uninstaller's remote-file removal cannot be run against a fake root: it deletes the nginx and "
                    "router files under /etc with no way back")
    return text[text.index("# BEGIN remote-files removal"):text.index("# END remote-files removal")]


def _run_remote_block(tmp_path: Path, nginx_ok: bool):
    nginx, router, sd, bin_ = tmp_path / "nginx", tmp_path / "mcp-router", tmp_path / "systemd", tmp_path / "bin"
    for d in (nginx / "mcp.d", nginx / "conf.d", router, sd / "nginx.service.d", bin_):
        d.mkdir(parents=True)
    route = nginx / "mcp.d" / "spoolwarden.conf"
    route.write_text("# written by filament-kit mcp-route\nlocation /x {}\n")
    (router / "kit-routes").write_text("spoolwarden\n")
    conf = nginx / "conf.d" / "filament-kit-router.conf"
    conf.write_text("include mcp.d/*.conf;\n")
    for name, body in (("nginx", f"exit {0 if nginx_ok else 1}"), ("systemctl", 'echo "systemctl $*" >> "$LOG"; exit 0')):
        (bin_ / name).write_text(f"#!/bin/bash\n{body}\n")
        (bin_ / name).chmod(0o755)
    script = tmp_path / "remote.sh"
    script.write_text(f"""set -euo pipefail
SYSTEMD_DIR={sd.as_posix()}
NGINX_DIR={nginx.as_posix()}
MCP_ROUTER_DIR={router.as_posix()}
{_remote_block()}
""", newline="\n")
    p = subprocess.run([BASH, str(script)], capture_output=True, text=True, timeout=60,
                       env={"PATH": f"{bin_}:/usr/bin:/bin", "LOG": str(tmp_path / "calls.log")})
    return p, (route, router / "kit-routes", conf)


@unix
def test_x0268_the_remote_files_come_back_when_nginx_does_not_accept_what_is_left(tmp_path):
    p, files = _run_remote_block(tmp_path, nginx_ok=False)
    assert p.returncode == 0, p.stderr
    assert all(f.is_file() for f in files) and "put back" in p.stdout


@unix
def test_x0268_the_remote_files_go_when_nginx_accepts_what_is_left(tmp_path):
    p, files = _run_remote_block(tmp_path, nginx_ok=True)
    assert p.returncode == 0, p.stderr
    assert not any(f.exists() for f in files) and "own remote files" in p.stdout


# ---------------------------------------------------------------- 4. the confirmed certificate, on every connection


def _self_signed(folder: Path, name: str) -> tuple[Path, Path, str]:
    """A self-signed certificate for 127.0.0.1: (cert file, key file, its SHA-256 fingerprint)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    import ipaddress
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .sign(key, hashes.SHA256()))
    c, k = folder / f"{name}.pem", folder / f"{name}.key"
    c.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    k.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption()))
    return c, k, hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()


class _Info(http.server.BaseHTTPRequestHandler):
    """An old inventory's answer to any GET."""

    def do_GET(self):  # noqa: N802
        body = json.dumps({"name": SOURCE_NAME, "version": "0.22.1"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def tls(tmp_path):
    """The old inventory over HTTPS on 127.0.0.1 with a self-signed certificate: (its address, its fingerprint)."""
    cert, key, fp = _self_signed(tmp_path, "served")
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Info)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"https://127.0.0.1:{srv.server_address[1]}", fp
    finally:
        srv.shutdown()
        srv.server_close()


def _accepted(url: str, trust: str):
    """A source whose certificate was accepted with --trust-cert `trust` (the context probe() sets then)."""
    src = pf.Source(url, trust)
    src.ctx = ssl.create_default_context()
    src.ctx.check_hostname = False
    src.ctx.verify_mode = ssl.CERT_NONE
    return src


def test_x0268_a_read_through_another_certificate_than_the_confirmed_one_is_refused(tls, tmp_path):
    url, served = tls
    other = _self_signed(tmp_path, "confirmed")[2]
    with pytest.raises(pf.READ_ERRORS) as e:
        _accepted(url, other).get(INFO)
    assert pf._cert_error(e.value)
    info, _ = _accepted(url, served).get(INFO)        # the confirmed one reads
    assert info["name"] == SOURCE_NAME
