"""AT-033 integration with the isolated dual-stack network harness and a disposable Unix-socket database."""
from datetime import datetime, timedelta, timezone
import ipaddress
import json
import os
import re
from pathlib import Path
import subprocess
import sys

import pytest
from starlette.testclient import TestClient

from spoolwarden import config
from spoolwarden.api import create_app
from spoolwarden.bridge import registry
from spoolwarden.bridge.family import Printers
from spoolwarden.enterprise import policy
from test_print_management_ownership import _login


def _private_file(path, data):
    with os.fdopen(os.open(path, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600), "wb") as out:
        out.write(data)


def _tls(root):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    now = datetime.now(timezone.utc)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "AT-033 temporary root")])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name).public_key(ca_key.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(minutes=5))
          .not_valid_after(now+timedelta(hours=2)).add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
          .add_extension(x509.KeyUsage(False,False,False,False,False,True,True,False,False), True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), False)
          .sign(ca_key, hashes.SHA256()))
    (root/"ca.pem").write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "hub.pm109.test")])
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(ca_name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(minutes=5))
            .not_valid_after(now+timedelta(hours=1)).add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
            .add_extension(x509.KeyUsage(True,False,False,False,False,False,False,False,False), True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("hub.pm109.test"),
                x509.IPAddress(ipaddress.ip_address("192.0.2.2")), x509.IPAddress(ipaddress.ip_address("fd00:109:1::2"))]), False)
            .sign(ca_key, hashes.SHA256()))
    _private_file(root/"key.pem", key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                   serialization.NoEncryption()))
    (root/"cert.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))


def _failure(result):
    # Traceback source lines, command arguments and process environments may include credentials.
    # Emit only symbolic exception classes, source locations and structured fixture status.
    details = []
    for line in (result.stderr+"\n"+result.stdout).splitlines():
        line = line.strip()
        if re.fullmatch(r"AT033_PROCESS_ERROR (?:hub|client|setup) [\w.]+ [\w.]+:\d+ errno=(?:None|\d+) [ a-z]+", line):
            details.append(line)
        elif match := re.fullmatch(r'File "[^"]*[/\\]([\w.-]+\.py)", line (\d+), in ([\w.<>]+)', line):
            details.append(f"{match[1]}:{match[2]} {match[3]}")
        elif match := re.match(r"^([\w.]+(?:Error|Exception|Timeout)):", line):
            details.append(match[1])
        elif re.fullmatch(r"Fixture command failed at [\w]+:\d+ \(exit -?\d+\)", line):
            details.append(line)
        elif line.startswith("RTNETLINK answers:") or "Operation not permitted" in line:
            details.append("network namespace operation refused")
    return "AT-033 harness exited "+str(result.returncode)+"; "+" | ".join(dict.fromkeys(details))


@pytest.mark.skipif(sys.platform != "linux" or "FK_PM109_VLAN_DRIVER" not in os.environ,
                    reason="requires the explicitly selected, isolated AT-033 Linux VLAN fixture")
def test_qualified_gateway_boundary(pg_role_conn, pg_store, tmp_path, monkeypatch):
    driver = Path(os.environ["FK_PM109_VLAN_DRIVER"]).resolve(strict=True)
    root = tmp_path/"network-fixture"
    root.mkdir(mode=0o700)
    with pg_store["helper"].write.helper() as tx:
        policy.save_policy(policy.load_policy(tx=tx, apply_break_glass=False), tx=tx)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        uid, token = _login(cur, "net-fixture-owner", "administrator")
        _, foreign = _login(cur, "net-fixture-other", "administrator")
    monkeypatch.setenv("FK_STATE", str(tmp_path/"pm109-state"))
    config.save({"modules": {"server": True, "enterprise": True, "klipper": True, "print_management": True}})
    device = "pm109-fixture"
    registry.upsert(registry.Printer(serial=device, name="Fixture", family="klipper", host="198.51.100.2", configured=True))
    owner.execute("INSERT INTO production.printer_profile(printer_id,owner_id,registry_generation,revision,config_digest) "
                  "VALUES(%s,%s,1,1,%s)", (device, uid, "3"*64))
    route = "/api/production/v1/gateway/endpoints"
    headers = {"Authorization": "Bearer "+token}
    with TestClient(create_app(sm=object(), printers=Printers(), mapper=object())) as app:
        review = app.post(route, headers=headers, json={"review": True, "printer_id": device})
        assert review.status_code == 200, review.status_code
        endpoint = app.post(route, headers=headers, json={"slug": "boundary-fixture", "display_name": "Boundary fixture",
                            "printer_id": device, "binding_digest": review.json()["binding_digest"]})
        assert endpoint.status_code == 201, endpoint.status_code
        assert endpoint.json()["enabled"] is False
    context = root/"client.json"
    _private_file(context, json.dumps({"endpoint": endpoint.json()["id"], "token": token, "foreign": foreign}).encode())
    (root/"parent-namespace").write_text(str(os.stat("/proc/self/ns/net").st_ino))
    _tls(root)
    worker = Path(__file__).resolve().with_name("pm109_gateway_process.py")
    args = [sys.executable, str(driver),
            "--hub-argv", json.dumps([sys.executable, str(worker), "hub", str(context)]),
            "--client-argv", json.dumps([sys.executable, str(worker), "client", str(context)])]
    if report := os.environ.get("FK_PM109_EVIDENCE_PATH"):
        args.extend(["--report", report])
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([str(worker.parents[1]), env.get("PYTHONPATH", "")])
    result = subprocess.run(args, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=150)
    if result.returncode:
        pytest.fail(_failure(result), pytrace=False)
    evidence = json.loads(result.stdout.strip().splitlines()[-1])
    assert evidence["client"]["hub_tls_verified"]
    assert {check["family"] for check in evidence["client"]["gateway"]} == {"ipv4", "ipv6"}
    assert all((check["status"], check["stream"], check["anonymous"], check["foreign"]) == (200,200,401,404)
               for check in evidence["client"]["gateway"])
