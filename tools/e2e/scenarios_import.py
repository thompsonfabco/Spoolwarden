"""Import end-to-end scenarios V5, V7 and V8 (plan 7.1): imports from the pinned fixture Spoolman, the only place it is used.

The fixture (tools/e2e/fixture_spoolman.py) is an import source and nothing else: it is installed here, filled, imported
from and removed again on every path. The `inventory import` / `restore --import` flag spellings are the ones in the NI-10
hand-over to NI-5 and are unverified until builder 1's code merges. A refusal is accepted only as exit status 1 with its
reason in the message; a usage error (exit 2, "unrecognized arguments") fails the check.

Remote source: the harness has one host, so a "remote" import is made by address, not by machine: the fixture listens on this
host's own non-loopback address and the Hub imports from that address. The leg that needs a different machine (a source the
Hub reaches over the network, with its own routing) stays unverified.
"""
from __future__ import annotations

import datetime
import ipaddress
import json
import os
import re
import socket
import ssl
import subprocess
import threading
import time
from pathlib import Path

from tools.e2e import fixture_spoolman as fixture
from tools.e2e import fixtures as fx


def refusal(result, *reasons: str) -> tuple[bool, str]:
    """(True, text) when `result` is a refusal: exit status 1, no usage error, and every regex in `reasons` found in the message."""
    text = (result.stdout or "") + (result.stderr or "")
    low = text.lower()
    usage = result.returncode == 2 or "usage:" in low or "unrecognized arguments" in low or "invalid choice" in low
    return (result.returncode == 1 and not usage and all(re.search(x, low) for x in reasons)), text[-800:]


class TlsFront:
    """A self-signed HTTPS front for the fixture (V7: a source whose certificate nobody trusts yet)."""

    def __init__(self, work: Path, host: str):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "fixture.e2e.test")])
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=5))
                .not_valid_after(now + datetime.timedelta(days=2))
                .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(host))]), critical=False)
                .sign(key, hashes.SHA256()))
        self.fingerprint = cert.fingerprint(hashes.SHA256()).hex()      # SHA-256 of the certificate, as the Hub shows it to confirm
        self.host = host                                    # the address it listens on and the fixture listens on
        self.cert_path, self.key_path = work / "front-cert.pem", work / "front-key.pem"
        self.cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        self.key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                    serialization.NoEncryption()))
        os.chmod(self.key_path, 0o600)
        self.port = fx.free_port()
        self.url = f"https://{host}:{self.port}"
        self._stop = threading.Event()
        self._sock = socket.socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((host, self.port))
        self._sock.listen(8)
        self._sock.settimeout(0.5)
        self._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._ctx.load_cert_chain(self.cert_path, self.key_path)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except (TimeoutError, OSError):
                continue
            threading.Thread(target=self._pipe, args=(conn,), daemon=True).start()

    def _pipe(self, conn: socket.socket) -> None:
        """One TLS client to the fixture's plain port, byte for byte."""
        try:
            tls = self._ctx.wrap_socket(conn, server_side=True)
            up = socket.create_connection((self.host, fixture.PORT), timeout=30)
        except (OSError, ssl.SSLError):
            conn.close()
            return

        def copy(src, dst):
            try:
                while (data := src.recv(65536)):
                    dst.sendall(data)
            except (OSError, ssl.SSLError):
                pass
            finally:
                for s in (src, dst):
                    try:
                        s.close()
                    except OSError:
                        pass
        threading.Thread(target=copy, args=(up, tls), daemon=True).start()
        copy(tls, up)

    def close(self) -> None:
        self._stop.set()
        self._sock.close()


class ImportScenariosMixin:
    """V5, V7 and V8, mixed into E2E (they use NativeScenariosMixin's helpers)."""

    def _with_fixture(self, sc: str, body, bind: str = fixture.LOOPBACK) -> None:
        """Install and fill the fixture on `bind`, run `body(ids, base)`, and take the fixture away on every path."""
        run = self.run
        base = f"{fixture.url_for(bind)}/api/v1"
        try:
            fixture.install(run.work, bind)
            run.check(sc, f"the fixture {fixture.FIXTURE_VERSION} (pinned SHA-256) answers on {bind}:{fixture.PORT}",
                      fixture.wait_ready(base=base))
            body(fixture.fill(base=base), base)
        finally:
            left = fixture.remove()
            run.check(sc, "the fixture's program, unit, data and user are removed", not left, ", ".join(left))

    def _fresh_native(self, sc: str, name: str) -> None:
        r = self._fresh_install(sc, name, "--modules", fx.NATIVE_MODULES, "--set", f"web.public_url={fx.PUBLIC_URL}")
        if r.returncode:
            raise fx.Fail("install failed: " + r.stderr[-400:])
        self.installed = True
        self._wait_hub()

    def _report(self) -> dict | None:
        """The last import report as the Hub reads it: {'report': dict, 'sha256': hash}, None when there is none."""
        r = fx.root_python("import json\nfrom spoolwarden import inventory_migration as m\nrep = m.read_report()\n"
                           "print(json.dumps(None if rep is None else {'report': rep.to_dict(), 'sha256': rep.sha256()}))")
        try:
            return json.loads(r.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return None

    def _import(self, name: str, *args: str):
        return self._cli("inventory", "import", *args, "--yes", name=name, timeout=3600)

    def _hub_snapshot(self) -> dict:
        return fixture.snapshot(fx.inventory)

    # ---- V5) import content check
    def v5_import_content(self, sc="v5") -> None:
        run = self.run
        self._fresh_native(sc, "v5-install")

        def body(ids, base):
            before = fixture.snapshot(fixture.caller(base))
            r = self._import("v5-import", "--from-url", fixture.URL)
            run.check(sc, "the API import from the fixture exits 0", r.returncode == 0, r.stdout[-1500:] + r.stderr[-800:])
            after = self._hub_snapshot()
            diff = fixture.differences(before, after)
            run.check(sc, "records, ids, archived spools, extra values, fields and currency match the fixture", not diff, str(diff[:12]))
            run.check(sc, "the archived spool is archived, the over-used spool keeps its used weight, the currency is EUR",
                      any(s["archived"] for s in after["spools"].values())
                      and after["spools"][ids["spools"][2]]["used_weight"] == fixture.DATASET["spools"][2]["used_weight"]
                      and after["currency"] == "EUR")
            rep = self._report()
            anomalies = ((rep or {}).get("report") or {}).get("anomalies") or {}
            run.check(sc, "the report lists the three F26 anomalies the fixture holds",
                      bool(anomalies.get("null_initial_weight")) and bool(anomalies.get("used_over_initial"))
                      and bool(anomalies.get("shared_nfc")), json.dumps(anomalies))
            sid = ids["spools"][0]       # one usage report, then the recheck: only that spool's usage differs
            c, _ = fx.inventory("PUT", f"/spool/{sid}/use", {"use_weight": 5})
            run.check(sc, "one usage report is accepted by the Hub", c == 200, str(c))
            diff = fixture.differences(before, self._hub_snapshot())
            run.check(sc, "the recheck shows only the reported usage", set(diff) == {("spools", sid, "used_weight")}, str(diff))
        self._with_fixture(sc, body)
        print("  SKIP the V5 variant with a registered Klipper printer: it needs a Moonraker the harness does not provide "
              "(klipper.sh runs that stack)", flush=True)

    # ---- V7) a source reached by address: clean import, active writer, self-signed certificate
    def v7_remote_api(self, sc="v7") -> None:
        run = self.run
        ip = fx.primary_ip()
        if ip is None:
            raise fx.Skip("this host has no non-loopback address to import from by address")
        front = TlsFront(run.work, ip)

        def body(ids, base):
            remote = fixture.url_for(ip)
            expected = fixture.snapshot(fixture.caller(base))
            # 1. a clean import by address
            self._fresh_native(sc, "v7-clean-install")
            r = self._import("v7-clean", "--from-url", remote)
            diff = fixture.differences(expected, self._hub_snapshot()) if r.returncode == 0 else ["import failed"]
            run.check(sc, "a clean import from the remote address exits 0 and the records match", r.returncode == 0 and not diff,
                      f"{diff[:8]} {r.stdout[-600:]} {r.stderr[-600:]}")
            run.check(sc, "its report says it came from a URL", ((self._report() or {}).get("report") or {}).get("kind") == "url")
            # 2. a writer active during the capture: the difference stops it; "Import anyway" records it
            self._fresh_native(sc, "v7-writer-install")
            stop = threading.Event()

            def write():
                while not stop.is_set():
                    fixture._call("PUT", f"/spool/{ids['spools'][0]}/use", {"use_weight": 0.1}, base=base)
                    time.sleep(0.05)
            t = threading.Thread(target=write, daemon=True)
            t.start()
            try:
                ok, text = refusal(self._import("v7-writer", "--from-url", remote), r"differ|chang")
                run.check(sc, "a writer active during the capture stops the import with the difference (exit 1, reason named)", ok, text)
                r = self._import("v7-anyway", "--from-url", remote, "--import-anyway")
                run.check(sc, "'Import anyway' completes and the report records the difference", r.returncode == 0
                          and bool(((self._report() or {}).get("report") or {}).get("difference")),
                          r.stdout[-600:] + r.stderr[-600:])
            finally:
                stop.set()
                t.join(5)
            # 3. a self-signed certificate: refused until its fingerprint is given, and only the right one is accepted
            self._fresh_native(sc, "v7-cert-install")
            ok, text = refusal(self._import("v7-untrusted", "--from-url", front.url), r"certificate|fingerprint")
            run.check(sc, "an untrusted certificate stops the import (exit 1) and the message shows its fingerprint",
                      ok and front.fingerprint in re.sub(r"[^0-9a-f]", "", text.lower()), text)
            ok, text = refusal(self._import("v7-wrong-print", "--from-url", front.url, "--trust-cert", "0" * 64),
                               r"fingerprint|certificate")
            run.check(sc, "a wrong fingerprint is refused (exit 1, reason named)", ok, text)
            c, spools = fx.inventory("GET", "/spool?allow_archived=true")
            run.check(sc, "nothing was imported by the refusals", c == 200 and spools == [], str(spools)[:200])
            expected = fixture.snapshot(fixture.caller(base))      # again: the writer leg changed the source since the first one
            r = self._import("v7-trusted", "--from-url", front.url, "--trust-cert", front.fingerprint)
            diff = fixture.differences(expected, self._hub_snapshot()) if r.returncode == 0 else ["import failed"]
            run.check(sc, "with the right fingerprint the import completes and the records match", r.returncode == 0 and not diff,
                      f"{diff[:8]} {r.stdout[-600:]} {r.stderr[-600:]}")
        try:
            self._with_fixture(sc, body, bind=ip)
        finally:
            front.close()
        print("  SKIP the V7 leg with a registered printer pointed at the remote fixture (listed and repointed): it needs a "
              "Moonraker the harness does not provide", flush=True)
        print("  UNVERIFIED the remote source is this host's own non-loopback address; an import across two machines is "
              "not exercised", flush=True)

    # ---- V8) file import against API import of the same data
    def v8_file_vs_api(self, sc="v8") -> None:
        run = self.run
        results: dict[str, str] = {}      # variant -> canonical JSON of the records it imported

        def body(ids, base):
            db = fixture.DATA / "spoolman.db"
            for variant in ("api", "file-with-sidecars", "file-plain"):
                self._fresh_native(sc, f"v8-{variant}-install")
                if variant == "api":
                    src = ["--from-url", fixture.URL]
                else:
                    target = run.work / f"v8-{variant}.db"
                    if variant == "file-plain":
                        subprocess.run(["systemctl", "stop", f"{fixture.NAME}.service"], check=False)
                        run.check(sc, "file-plain: the stopped fixture left no -wal/-shm beside its database",
                                  not Path(str(db) + "-wal").exists() and not Path(str(db) + "-shm").exists())
                    for suffix in ("", "-wal", "-shm"):
                        p = Path(str(db) + suffix)
                        if p.exists():
                            target.with_name(target.name + suffix).write_bytes(p.read_bytes())
                    if variant == "file-with-sidecars":
                        run.check(sc, "file-with-sidecars: the copy includes a -wal and a -shm file",
                                  target.with_name(target.name + "-wal").exists() and target.with_name(target.name + "-shm").exists())
                    src = ["--from-file", str(target)]
                r = self._import(f"v8-{variant}", *src)
                run.check(sc, f"{variant}: the import exits 0", r.returncode == 0, r.stdout[-1000:] + r.stderr[-600:])
                results[variant] = json.dumps(self._hub_snapshot(), sort_keys=True, default=str)
        self._with_fixture(sc, body)
        for variant, got in results.items():
            run.check(sc, f"{variant}: the canonical JSON of the imported records equals the API import's",
                      "api" in results and got == results["api"], variant)
        archive = os.environ.get("SPOOLWARDEN_E2E_SPOOLMAN_ARCHIVE")
        if not archive:
            print("  SKIP restore-with-import of an old archive: set SPOOLWARDEN_E2E_SPOOLMAN_ARCHIVE to a backup zip made "
                  "by a 0.7.7 Hub on the old inventory (the plan's printer cases need such an archive)", flush=True)
            return
        self._fresh_native(sc, "v8-archive-install")
        r = self._cli("restore", "--import", "--check", archive, name="v8-restore-check", timeout=3600)
        checked = (self._report() or {}).get("sha256")
        run.check(sc, "the archive's check step exits 0 and leaves a report", r.returncode == 0 and bool(checked),
                  r.stdout[-800:] + r.stderr[-800:])
        r = self._cli("restore", "--import", "--yes", archive, name="v8-restore-import", timeout=3600)
        run.check(sc, "restore with import of the old archive succeeds (not refused)", r.returncode == 0,
                  r.stdout[-1500:] + r.stderr[-800:])
        run.check(sc, "the report hash is equal at the check step and the restore step of the same archive",
                  bool(checked) and (self._report() or {}).get("sha256") == checked, f"{checked}")
        cfg = fx.read_cfg()
        on = {k for k, v in (cfg.get("modules") or {}).items() if v}
        run.check(sc, "after the restore the config names the native inventory and no old-inventory module",
                  cfg.get("inventory_backend") == "native" and fx.OLD_NAME not in on, f"{cfg.get('inventory_backend')} {sorted(on)}")
