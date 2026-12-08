"""Import end-to-end scenarios V5, V7, V7b and V8 (plan 7.1): imports from the pinned fixture Spoolman, the only place it is used.

The fixture (tools/e2e/fixture_spoolman.py) is an import source and nothing else: it is installed here, filled, imported
from and removed again on every path. The commands are the CLI cells of INTERFACES-wave1.md: `inventory import --from-url URL
[--trust-cert HEX] [--import-anyway] --yes`, `inventory import --from-file PATH --yes` and `restore --import ARCHIVE [--check]`.
A refusal is exit status 1 with one line; here it is accepted only as exit 1 with its reason in the message, and a usage error
(exit 2, "unrecognized arguments") fails the check. The registered-printer legs use fake Moonrakers (tools/e2e/fake_moonraker.py)
on this host's private address; whether the Hub's printer add accepts them is unverified until a run. Printers on a restored copy
are forgotten at the end (a copy never keeps printers it could drive).

Remote source: the harness has one host, so a "remote" import is made by address, not by machine: the fixture listens on this
host's own non-loopback address and the Hub imports from that address. A source on another machine is recorded as skipped.
There is no U8 (rehearsal on a copy of a real Hub) scenario in this harness.
"""
from __future__ import annotations

import datetime
import hashlib
import ipaddress
import json
import os
import re
import socket
import sqlite3
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from tools.e2e import fixture_spoolman as fixture
from tools.e2e import fixtures as fx
from tools.e2e.fake_moonraker import FakeMoonraker
from tools.e2e.scenarios_native import CLI

LISTENER_PORT = 7912       # the Hub's printer listener port (a printer's `[spoolman] server` names it)
FAULT_ENV = "SPOOLWARDEN_TEST_FAULT"       # NI-5's test-only fault switch for foreground CLI runs
FAULT_POINT = "restore_after_swap"       # the one fault point: raised right after the restore's folder swap
FAULT_FILE = Path("/etc/filament-kit/test-fault")       # the root-owned file that arms it for helper jobs (never created here)
ARCHIVE_FILAMENT ="E2E archive PLA"       # the filament of the spool put on the previous Hub before its backup
ARCHIVE_SPOOL_COMMENT = "e2e-archive-spool"       # that spool's comment: how the scenario finds it again after the restore
GONE_NAME = "e2e-gone.test"       # a host name the scenario maps in /etc/hosts and then removes: a printer that stops resolving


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
    """V5, V7, V7b and V8, mixed into E2E (they use NativeScenariosMixin's helpers)."""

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

    def _fresh_native(self, sc: str, name: str, modules: str = fx.NATIVE_MODULES) -> None:
        r = self._fresh_install(sc, name, "--modules", modules, "--set", f"web.public_url={fx.PUBLIC_URL}")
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
        """`spoolwarden inventory import ARGS --yes` (INTERFACES-wave1.md, CLI cells): --from-url URL [--trust-cert HEX]
        [--import-anyway], or --from-file PATH. A refusal is exit 1 with one line."""
        return self._cli("inventory", "import", *args, "--yes", name=name, timeout=3600)

    def _hub_snapshot(self) -> dict:
        return fixture.snapshot(fx.inventory)

    def _config_names_native(self, sc: str, when: str) -> None:
        """The config names the native inventory at this step and no old-inventory module (plan V8: at every step)."""
        cfg = fx.read_cfg()
        on = {k for k, v in (cfg.get("modules") or {}).items() if v}
        self.run.check(sc, f"{when}: the config names the native inventory and no {fx.OLD_NAME} module",
                       cfg.get("inventory_backend") == "native" and fx.OLD_NAME not in on, f"{cfg.get('inventory_backend')} {sorted(on)}")

    # ---- printers on the Hub, backed by fake Moonrakers
    def _lan_ips(self) -> list[str]:
        """This host's private IPv4 addresses (what a registered printer must resolve to)."""
        r = subprocess.run(["hostname", "-I"], capture_output=True, text=True)
        found = [x for x in r.stdout.split() if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", x) and ipaddress.ip_address(x).is_private
                 and not x.startswith("127.")]
        return found

    def _fake_printer(self, ip: str, name: str, spoolman_server: str | None) -> FakeMoonraker:
        fake = FakeMoonraker(ip, fx.free_port(), hostname=name.lower().replace(" ", ""))
        fake.seed_conf(spoolman_server)
        return fake

    def _add_printer(self, sc: str, name: str, address: str, port: int):
        r = self._cli("printer", "add", "--klipper", "--address", address, "--port", str(port), "--name", name,
                      name=f"add-{name.replace(' ', '-')}")
        self.run.check(sc, f"registers the Klipper printer {name} ({address}:{port})", r.returncode == 0,
                       r.stdout[-400:] + r.stderr[-400:])
        return r

    def _listener_state(self) -> dict:
        """The Hub's listener state and the printers not pointing at it, as the Hub computes them (read only)."""
        r = fx.root_python("import json\nfrom spoolwarden import config, moonraker_takeover as t\ncfg = config.load()\n"
                           "s = t.state(cfg)\noff = t.printers_off_hub(cfg)\n"
                           "print(json.dumps({'on': s.on, 'clients': sorted(s.clients), "
                           "'off': [[o.name, o.reason, o.server, o.printer_id] for o in off]}))")
        try:
            return json.loads(r.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return {"error": (r.stdout + r.stderr)[-400:]}

    def _takeover(self, action: str, names: list[str] | None = None, write_printer_config: bool = False) -> dict:
        """NI-2's `moonraker_takeover` as root (INTERFACES-wave1.md, NI-2): `enable` for the printers called `names` or `disable`.
        (action 'state' only reads.) Returns {'error': TakeoverError text or None, 'ids' (the printer ids asked for), 'written' (printer ids), 'skipped',
        'instructions' (lines), 'instruction_ids', 'policy' (the policy file's text or None), 'state': {...}}."""
        ids = [o[3] for o in self._listener_state().get("off", []) if o[0] in (names or [])]
        code = ("import json\nfrom spoolwarden import config, moonraker_takeover as t\n"
                "out = {'error': None, 'written': [], 'skipped': [], 'instructions': [], 'instruction_ids': []}\ntry:\n"
                f"    if {action!r} == 'enable':\n"
                f"        r = t.enable(config.load(), {ids!r}, write_printer_config={write_printer_config!r})\n"
                "        out.update(written=list(r.written), skipped=[s.name for s in r.skipped], "
                "instructions=[i.line for i in r.instructions], instruction_ids=[i.printer_id for i in r.instructions])\n"
                f"    elif {action!r} == 'disable':\n        t.disable(config.load())\nexcept t.TakeoverError as e:\n    out['error'] = str(e)\n"
                "out['policy'] = t.POLICY.read_text() if t.POLICY.exists() else None\n"
                "s = t.state(config.load())\nout['state'] = {'on': s.on, 'armed': s.armed, 'port_holder': s.port_holder, "
                "'clients': sorted(s.clients), 'printer_edits': s.printer_edits}\nprint(json.dumps(out))")
        r = fx.root_python(code)
        try:
            return {**json.loads(r.stdout.strip().splitlines()[-1]), "ids": ids}
        except (ValueError, IndexError):
            return {"error": "no result: " + (r.stdout + r.stderr)[-400:], "state": {}, "ids": ids}

    # ---- V5) import content check
    def v5_import_content(self, sc="v5") -> None:
        run = self.run
        self._fresh_native(sc, "v5-install")

        def body(ids, base):
            before = fixture.snapshot(fixture.caller(base))
            r = self._import("v5-import", "--from-url", fixture.URL)
            run.check(sc, "the API import from the fixture exits 0", r.returncode == 0, r.stdout[-1500:] + r.stderr[-800:])
            self._content_checks(sc, ids, before)
            self._config_names_native(sc, "after the import")
            self._v5_printer_leg(sc, base)
        self._with_fixture(sc, body)

    def _content_checks(self, sc: str, ids: dict, before: dict) -> None:
        """Content match, anomalies and the usage recheck of V5, against the fixture snapshot taken before the import."""
        run = self.run
        after = self._hub_snapshot()
        diff = fixture.differences(before, after)
        run.check(sc, "records, ids, archived spools, extra values, fields and currency match the fixture", not diff, str(diff[:12]))
        run.check(sc, "the archived spool is archived, the over-used spool keeps its used weight, the currency is the fixture's",
                  any(s["archived"] for s in after["spools"].values())
                  and after["spools"][ids["spools"][2]]["used_weight"] == fixture.DATASET["spools"][2]["used_weight"]
                  and after["currency"] == fixture.DATASET["currency"])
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

    def _v5_printer_leg(self, sc: str, base: str) -> None:
        """V5 with a registered Klipper printer that already points at this Hub: the import leaves it not listed as pending."""
        run = self.run
        ips = self._lan_ips()
        if not ips:
            run.skip(sc, "V5 with a registered Klipper printer", "this host has no private IPv4 address a printer could resolve to")
            return
        hub = f"http://{ips[0]}:{LISTENER_PORT}"
        fake = self._fake_printer(ips[0], "E2E Printer A", hub)
        try:
            self._fresh_native(sc, "v5-printer-install", fx.NATIVE_KLIPPER_MODULES)
            self._add_printer(sc, "E2E Printer A", ips[0], fake.port)
            before = fixture.snapshot(fixture.caller(base))
            r = self._import("v5-printer-import", "--from-url", fixture.URL)
            diff = fixture.differences(before, self._hub_snapshot()) if r.returncode == 0 else ["import failed"]
            run.check(sc, "with a registered printer the import exits 0 and the records match", r.returncode == 0 and not diff,
                      f"{diff[:8]} {r.stdout[-400:]} {r.stderr[-400:]}")
            st = self._listener_state()
            run.check(sc, "the printer that points at this Hub is not listed as pending", st.get("off") == [], str(st))
            self._config_names_native(sc, "after the import with a printer")
        finally:
            fake.close()

    # ---- V7) a source reached by address: clean import, active writer, self-signed certificate, printer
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
            # 3. a self-signed certificate: refused with its fingerprint; a wrong one is refused; only the confirmed one imports
            self._fresh_native(sc, "v7-cert-install")
            ok, text = refusal(self._import("v7-untrusted", "--from-url", front.url), r"not trusted|fingerprint")
            run.check(sc, "a self-signed source without --trust-cert is refused (exit 1) and the line carries its fingerprint",
                      ok and front.fingerprint in text.lower(), text)
            ok, text = refusal(self._import("v7-wrong-print", "--from-url", front.url, "--trust-cert", "0" * 64),
                               r"changed since you confirmed")
            run.check(sc, "a wrong fingerprint is refused: the certificate changed since it was confirmed (exit 1)", ok, text)
            c, spools = fx.inventory("GET", "/spool?allow_archived=true")
            run.check(sc, "nothing was imported by the refusals", c == 200 and spools == [], str(spools)[:200])
            expected = fixture.snapshot(fixture.caller(base))      # again: the writer leg changed the source since the first one
            r = self._import("v7-trusted", "--from-url", front.url, "--trust-cert", front.fingerprint)
            diff = fixture.differences(expected, self._hub_snapshot()) if r.returncode == 0 else ["import failed"]
            run.check(sc, "with the confirmed fingerprint the import completes and the records match", r.returncode == 0 and not diff,
                      f"{diff[:8]} {r.stdout[-600:]} {r.stderr[-600:]}")
            self._v7_printer_leg(sc, remote)
        try:
            self._with_fixture(sc, body, bind=ip)
        finally:
            front.close()
        run.skip(sc, "an import across two machines", "the harness has one host: the source is this host's own non-loopback address")

    def _v7_printer_leg(self, sc: str, remote: str) -> None:
        """A registered printer pointed at the remote source is listed as pending after the import (elsewhere)."""
        run = self.run
        ips = self._lan_ips()
        if not ips:
            run.skip(sc, "V7 with a registered printer pointed at the remote source", "no private IPv4 address on this host")
            return
        fake = self._fake_printer(ips[0], "E2E Printer R", remote)
        try:
            self._fresh_native(sc, "v7-printer-install", fx.NATIVE_KLIPPER_MODULES)
            self._add_printer(sc, "E2E Printer R", ips[0], fake.port)
            r = self._import("v7-printer-import", "--from-url", remote)
            run.check(sc, "with a printer pointed at the remote source the import exits 0", r.returncode == 0,
                      r.stdout[-400:] + r.stderr[-400:])
            st = self._listener_state()
            run.check(sc, "the printer pointed at the remote source is listed as pending ('elsewhere')",
                      any(o[0] == "E2E Printer R" and o[1] == "elsewhere" for o in st.get("off", [])), str(st))
            rep = json.dumps(((self._report() or {}).get("report") or {}).get("printers_pending"))
            run.check(sc, "the import report lists it too", "E2E Printer R" in rep, rep)
            self._v7_repoint(sc, fake, ips)
        finally:
            fake.close()

    def _v7_repoint(self, sc: str, fake: FakeMoonraker, ips: list[str]) -> None:
        """Plan V7, "repointed": enable(..., write_printer_config=True) writes `[spoolman] server` into the fake's config through
        its file API and restarts it; afterwards the fake names this Hub and the Hub no longer lists the printer. Only the fake."""
        run = self.run
        before = len(fake.requests)
        res = self._takeover("enable", ["E2E Printer R"], write_printer_config=True)
        run.check(sc, "enable with write_printer_config succeeds and reports the printer as written",
                  res["error"] is None and bool(res["ids"]) and res["written"] == res["ids"], str(res))
        calls = fake.requests[before:]
        run.check(sc, "the Hub uploaded the printer's config through the file API and restarted its Moonraker",
                  ("POST", "/server/files/upload") in calls and fake.restarts >= 1, str(calls))
        host = (fake.spoolman_server or "").removeprefix("http://").rsplit(":", 1)
        run.check(sc, "the printer's [spoolman] server now names this Hub's listener",
                  len(host) == 2 and host[1] == str(LISTENER_PORT) and host[0] in self._lan_ips(),
                  f"{fake.spoolman_server} {fake.files}")
        st = self._listener_state()
        run.check(sc, "the Hub no longer lists the printer as pointing elsewhere",
                  not any(o[0] == "E2E Printer R" for o in st.get("off", [])) and st.get("on") is True, str(st))
        self._takeover("disable")
        # the setting that comes only from an included file is not this file's to edit: instructions, nothing uploaded
        inc = self._fake_printer(ips[0], "E2E Printer I", fake.spoolman_server)
        try:
            inc.seed_conf(f"http://192.0.2.88:{LISTENER_PORT}", included=True)
            self._add_printer(sc, "E2E Printer I", ips[0], inc.port)
            res = self._takeover("enable", ["E2E Printer I"], write_printer_config=True)
            run.check(sc, "a printer whose setting comes from an included file ends in the instructions, not in written",
                      res["error"] is None and bool(res["ids"]) and res["instruction_ids"] == res["ids"] and not res["written"],
                      str(res))
            run.check(sc, "nothing was uploaded to it and it was not restarted",
                      ("POST", "/server/files/upload") not in inc.requests and inc.restarts == 0, str(inc.requests))
            self._takeover("disable")
        finally:
            inc.close()

    # ---- V6 leg "going back": the listener policy of 0.8.0 with the D7 switch on, then 0.7.7 put back over it
    def _v6_going_back(self, sc: str, tree: Path, old: str, repo: str) -> None:
        """Rollback leg of V6: the listener is enabled with the D7 switch on (so 0.8.0 writes `printer_edits` into its policy
        file), then the previous release's own get.sh reinstalls `old` and its `modules apply` runs. The policy file must come
        out rewritten without `printer_edits` (0.7.7's Policy.parse accepts that file) and the listener must be active: the
        unit is active and the port answers. The printer is a fake Moonraker."""
        run = self.run
        ips = self._lan_ips()
        if not ips:
            run.skip(sc, "going back to the previous release with the listener on", "no private IPv4 address on this host")
            return
        fake = self._fake_printer(ips[0], "E2E Printer G", None)
        try:
            self._add_printer(sc, "E2E Printer G", ips[0], fake.port)
            cfg = fx.read_cfg()
            cfg["inventory_printer_edits"] = True       # the D7 switch
            fx.write_cfg(cfg)
            res = self._takeover("enable", ["E2E Printer G"])
            run.check(sc, "before going back: the listener is on and its policy file carries printer_edits",
                      res["error"] is None and res["state"].get("on") is True and self._policy_edits(res["policy"]) is True,
                      str(res))
            r = run.sh(["bash", str(tree / "get.sh"), "--api", self.rel.api, "--repo", repo, "--version", old],
                       name="v6-go-back", timeout=3600)
            run.check(sc, f"{old}'s own get.sh puts {old} back", r.returncode == 0 and fx.installed_version() == old,
                      r.stdout[-800:] + r.stderr[-800:])
            r = run.sh(["/usr/local/bin/spoolwarden", "modules", "apply"], name="v6-go-back-apply", timeout=1800)
            run.check(sc, f"{old}'s modules apply succeeds", r.returncode == 0, r.stdout[-400:] + r.stderr[-400:])
            code = ("import json\nfrom spoolwarden import moonraker_takeover as t\n"
                    "info = json.loads(t.POLICY.read_text())\npolicy, armed = t.read_policy(t.POLICY)\n"
                    "print(json.dumps({'edits': 'printer_edits' in info, 'armed': armed, 'clients': list(policy.clients)}))")
            after = fx.root_python(code)
            try:
                parsed = json.loads(after.stdout.strip().splitlines()[-1])
            except (ValueError, IndexError):
                parsed = {"error": (after.stdout + after.stderr)[-400:]}
            run.check(sc, f"{old}'s own read_policy parses the policy file: no printer_edits, armed, the printer's address in it",
                      parsed.get("edits") is False and parsed.get("armed") is True and ips[0] in parsed.get("clients", []), str(parsed))
            # the previous release's listener serves only its readiness path (and the tag lookup): the old inventory's /info is
            # not routed there (404), so the readiness path, which reads the policy file, is what answers a 200 here
            names = fx.root_python("from spoolwarden import moonraker_takeover as t; print(t.UNIT, t.READY)").stdout.split()
            name, ready = names[0], names[1]
            unit = subprocess.run(["systemctl", "is-active", name], capture_output=True, text=True).stdout.strip()
            run.check(sc, "the listener unit is active after going back", unit == "active", unit)
            status = self._http_status(f"http://127.0.0.1:{LISTENER_PORT}{ready}")
            run.check(sc, "the listener answers its readiness path with a 200 (503 means it refused its policy)",
                      self._listener_serves(status), f"{status} {self._listener_diag('127.0.0.1', ready)}")
        finally:
            fake.close()

    @staticmethod
    def _listener_diag(ip: str, path: str) -> str:
        """What answers on the listener port: the answer's body and the processes holding the port (for a failed check)."""
        try:
            with urllib.request.urlopen(f"http://{ip}:{LISTENER_PORT}{path}", timeout=10) as r:
                body = r.read(300)
        except urllib.error.HTTPError as e:
            body = e.read(300)
        except OSError as e:
            body = str(e).encode()
        holders = subprocess.run(["ss", "-Hltnp", f"sport = :{LISTENER_PORT}"], capture_output=True, text=True).stdout.strip()
        return f"body={body!r} holders={holders!r}"

    @staticmethod
    def _policy_edits(text: str) -> bool | None:
        """Whether a listener policy file's text carries `printer_edits: true` (None when it is not a policy file)."""
        try:
            info = json.loads(text or "")
        except ValueError:
            return None
        return info.get("printer_edits") is True if isinstance(info, dict) and "clients" in info else None

    @staticmethod
    def _http_status(url: str) -> int | None:
        """The HTTP status of a GET (an error status is returned, not raised); None when nothing answers."""
        try:
            with urllib.request.urlopen(url, timeout=10) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code
        except OSError:
            return None

    @staticmethod
    def _listener_serves(status: int | None) -> bool:
        """Only a real 200 counts: a listener that refused its policy answers 503 and stays up."""
        return status == 200

    # ---- V7b) a foreign process on the listener port
    def v7b_foreign_listener(self, sc="v7b") -> None:
        """Plan V7b: with another process holding 7912 the import works and the listener switch is refused until it is freed.
        The switch is NI-2's `moonraker_takeover.enable` called as root, not the console request (which needs a fresh-proof
        session this harness cannot open): it must raise TakeoverError, report the holder as `other`, leave the listener off
        and write no policy. After the port is freed, enable succeeds and disable undoes it."""
        run = self.run
        ips = self._lan_ips()
        if not ips:
            run.skip(sc, "V7b listener switch", "this host has no private IPv4 address a printer could resolve to")
            return
        fake = self._fake_printer(ips[0], "E2E Printer L", None)
        holder = socket.socket()

        def body(ids, base):
            self._fresh_native(sc, "v7b-install", fx.NATIVE_KLIPPER_MODULES)
            self._add_printer(sc, "E2E Printer L", ips[0], fake.port)
            res_before = self._takeover("state")
            holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            holder.bind(("0.0.0.0", LISTENER_PORT))
            holder.listen(4)
            r = self._import("v7b-import", "--from-url", fixture.URL)
            run.check(sc, "the import works while another process holds the listener port", r.returncode == 0,
                      r.stdout[-600:] + r.stderr[-400:])
            res = self._takeover("enable", ["E2E Printer L"])
            policy_before = res_before["policy"]
            run.check(sc, "enable is refused while the port is held, with the port sentence",
                      f"Another program is using port {LISTENER_PORT}" in (res["error"] or ""), str(res))
            st = res["state"]
            run.check(sc, "the port holder is reported as 'other' and the listener is off",
                      st.get("port_holder") == "other" and st.get("on") is False and st.get("armed") is False, str(st))
            run.check(sc, "no listener policy was written: no config key, and the policy file is absent or unchanged",
                      not fx.read_cfg().get("native_moonraker") and res["policy"] == policy_before, str(res["policy"]))
            holder.close()
            res = self._takeover("enable", ["E2E Printer L"])
            run.check(sc, "after the port is freed enable succeeds and the Hub's listener holds it",
                      res["error"] is None and res["state"].get("on") is True and res["state"].get("port_holder") == "listener",
                      str(res))
            res = self._takeover("disable")
            run.check(sc, "disable switches the listener off again and drops the policy",
                      res["state"].get("on") is False and not fx.read_cfg().get("native_moonraker"), str(res))
        try:
            self._with_fixture(sc, body)
        finally:
            holder.close()
            fake.close()

    # ---- V8) file import against API import, and restore-with-import with printers
    def _wal_copy(self, src: Path, dest: Path) -> list[Path]:
        """Copy a database so that its records live in the -wal file: a working database is put in WAL mode with no automatic
        checkpoint *before* sqlite3's backup API writes into it, and while that connection is open its three files are copied
        to `dest`, `dest`-wal and `dest`-shm. Returns those three paths; `dest` alone lacks the records the -wal holds."""
        live = dest.with_name(dest.name + ".live")
        out = sqlite3.connect(live)
        out.execute("PRAGMA journal_mode=WAL")
        out.execute("PRAGMA wal_autocheckpoint=0")
        con = sqlite3.connect(src)
        con.backup(out)
        con.close()
        out.commit()
        made = [dest]
        dest.write_bytes(live.read_bytes())
        for suffix in ("-wal", "-shm"):
            side = live.with_name(live.name + suffix)
            if side.exists():
                dest.with_name(dest.name + suffix).write_bytes(side.read_bytes())
                made.append(dest.with_name(dest.name + suffix))
        out.close()
        live.unlink(missing_ok=True)
        return made

    @staticmethod
    def _spool_rows_in_main_file_alone(db: Path, scratch: Path) -> int:
        """Spool rows in a copy of `db` made without its sidecars (0 when the table is not there)."""
        scratch.mkdir(exist_ok=True)
        alone = scratch / "main-alone.db"
        alone.write_bytes(db.read_bytes())
        try:
            con = sqlite3.connect(alone)
            try:
                return con.execute("select count(*) from spool").fetchone()[0]
            finally:
                con.close()
        except sqlite3.Error:
            return 0

    def v8_file_vs_api(self, sc="v8") -> None:
        run = self.run
        results: dict[str, str] = {}      # variant -> canonical JSON of the records it imported

        def body(ids, base):
            db = fixture.DATA / "spoolman.db"
            for variant in ("api", "file-with-sidecars", "file-plain"):
                self._fresh_native(sc, f"v8-{variant}-install")
                if variant == "api":
                    src = ["--from-url", fixture.URL]
                    target = None
                elif variant == "file-with-sidecars":
                    target = run.work / "v8-sidecars.db"
                    made = self._wal_copy(db, target)
                    run.check(sc, "file-with-sidecars: the copy was made in WAL mode with a -wal and a -shm file beside it",
                              len(made) == 3 and made[1].stat().st_size > 0, str(made))
                    run.check(sc, "file-with-sidecars: the main file alone has no spool row (the records are in the -wal)",
                              self._spool_rows_in_main_file_alone(target, run.work / "v8-alone") == 0)
                    src = ["--from-file", str(target)]
                else:
                    subprocess.run(["systemctl", "stop", f"{fixture.NAME}.service"], check=False)
                    target = run.work / "v8-plain.db"
                    target.write_bytes(db.read_bytes())
                    run.check(sc, "file-plain: the copy of the stopped fixture's database has no sidecars",
                              not target.with_name(target.name + "-wal").exists())
                    src = ["--from-file", str(target)]
                digest = hashlib.sha256(target.read_bytes()).hexdigest() if target else None
                r = self._import(f"v8-{variant}", *src)
                run.check(sc, f"{variant}: the import exits 0", r.returncode == 0, r.stdout[-1000:] + r.stderr[-600:])
                if target:
                    run.check(sc, f"{variant}: the given file is not changed by the import",
                              hashlib.sha256(target.read_bytes()).hexdigest() == digest)
                results[variant] = json.dumps(self._hub_snapshot(), sort_keys=True, default=str)
                self._config_names_native(sc, f"{variant}: after the import")
        self._with_fixture(sc, body)
        for variant, got in results.items():
            run.check(sc, f"{variant}: the canonical JSON of the imported records equals the API import's",
                      "api" in results and got == results["api"], variant)
        self._v8_archive_legs(sc)

    def _old_hub_archive(self, sc: str, fakes: dict[str, FakeMoonraker], ip: str) -> Path | None:
        """A backup zip of a Hub on the previous release (old inventory, three Klipper printers): the plan's "archive from a Hub
        with other printers". Printer C is registered by a host name that this function maps in /etc/hosts."""
        run, rel = self.run, self.rel
        if fx.nothing_installed():
            fx.uninstall(run, rel, "v8-archive-uninstall")
        self.foreign_install = True
        tree, old, dist = rel.build_previous(self.previous)
        repo = "e2e/v8-archive"
        rel.publish(old, repo=repo, dist=dist)
        if rel.server is None:
            rel.serve()
        r = run.sh(["bash", str(tree / "get.sh"), "--api", rel.api, "--repo", repo, "--modules", fx.PREVIOUS_KLIPPER_MODULES,
                    "--set", f"web.public_url={fx.PUBLIC_URL}"], name="v8-get-previous", timeout=3600)
        run.check(sc, f"{old} installs (the source Hub of the archive)", r.returncode == 0, r.stderr[-600:])
        if r.returncode:
            return None
        fx.wait_for(lambda: fx.jhttp("GET", f"{fx.KIT}/api/info")[0] == 200 or None, 120, 2, "the Hub API")
        for name, fake in fakes.items():
            address = GONE_NAME if name == "C" else ip
            self._add_printer(sc, f"E2E Printer {name}", address, fake.port)
        c, fil = fx.inventory("POST", "/filament", body={"name": ARCHIVE_FILAMENT, "density": 1.24, "diameter": 1.75})
        c2, spool = fx.inventory("POST", "/spool", body={"filament_id": fil.get("id") if isinstance(fil, dict) else None,
                                                         "comment": ARCHIVE_SPOOL_COMMENT})
        run.check(sc, "a spool is added on the previous Hub before its backup", c in (200, 201) and c2 in (200, 201), f"{c} {c2} {spool}")
        out_dir = run.work / "backup-v8"
        out_dir.mkdir(exist_ok=True)
        r = self._cli("backup", "create", "--out", str(out_dir), name="v8-backup-create")
        zips = sorted(out_dir.glob("*.zip"))
        run.check(sc, "the previous Hub's backup is written", r.returncode == 0 and len(zips) == 1, r.stderr[-400:])
        return zips[0] if zips else None

    @staticmethod
    def _c_skipped(rep: dict, text: str) -> bool:
        """Printer C is named in a skipped list of the report (any key containing 'skip') or on a line that says skipped."""
        in_report = any("E2E Printer C" in json.dumps(v) for k, v in rep.items() if "skip" in k)
        on_line = any("skip" in ln.lower() and "E2E Printer C" in ln for ln in text.splitlines())
        return in_report or on_line

    @staticmethod
    def _report_shown(text: str, expected: dict) -> bool:
        """The check output names the report's source kind and every count of it, each number beside its label either way round."""
        low = text.lower()
        if str(expected.get("kind", "archive")).lower() not in low:
            return False
        counts = expected.get("counts") or {}
        return bool(counts) and all(re.search(rf"{k}\W{{1,4}}{v}|{v}\W{{1,4}}{k}", low) for k, v in counts.items())

    def _v8_archive_legs(self, sc: str) -> None:
        """Restore with import of an old archive from a Hub with other printers (plan V8, second half)."""
        run = self.run
        ips = self._lan_ips()
        if not self.previous or not ips:
            run.skip(sc, "restore-with-import of an archive from a Hub with other printers",
                     "needs --previous (0.7.7 or later) and a private IPv4 address on this host")
            return
        ip = ips[0]
        hub = f"http://{ip}:{LISTENER_PORT}"
        fakes = {"A": self._fake_printer(ip, "E2E Printer A", hub), "B": self._fake_printer(ip, "E2E Printer B", hub),
                 "C": self._fake_printer(ip, "E2E Printer C", hub)}
        hosts = Path("/etc/hosts")
        marker = f"{ip} {GONE_NAME}\n"
        try:
            hosts.write_text(hosts.read_text(encoding="utf-8") + marker, encoding="utf-8")
            archive = self._old_hub_archive(sc, fakes, ip)
            if archive is None:
                raise fx.Fail("no archive; see the log")
            fx.uninstall(run, self.rel, "v8-before-restore")
            self._fresh_native(sc, "v8-restore-install")
            self._config_names_native(sc, "before the check step")
            pre = fx.root_python("import sys, json, tempfile\nfrom pathlib import Path\nfrom spoolwarden.backup import restore_flow as f\n"
                                 "with tempfile.TemporaryDirectory() as d:\n    _, rep = f.convert_spoolman_archive(Path(sys.argv[1]), Path(d))\n"
                                 "    print(json.dumps({'hash': rep.sha256(), 'kind': rep.to_dict()['kind'], "
                                 "'counts': rep.to_dict()['counts']}))\n".replace("sys.argv[1]", repr(str(archive))))
            try:
                expected = json.loads(pre.stdout.strip().splitlines()[-1])
            except (ValueError, IndexError):
                expected = {"hash": "", "kind": "archive", "counts": {}}
            checked = expected["hash"]
            r = self._cli("restore", "--import", str(archive), "--check", name="v8-restore-check", timeout=3600)
            text = r.stdout + r.stderr
            run.check(sc, "the check step exits 0 and prints the report's source kind and counts (as the same archive converts)",
                      r.returncode == 0 and self._report_shown(text, expected), f"{expected} / {text[-600:]}")
            c, spools = fx.inventory("GET", "/spool?allow_archived=true")
            run.check(sc, "after the check step the inventory is still empty", c == 200 and spools == [], str(spools)[:200])
            self._config_names_native(sc, "after the check step")
            # between the check and the restore: printer C stops resolving (it was already unresolvable by name) and
            # printer B's Moonraker setting changes to another address
            hosts.write_text(hosts.read_text(encoding="utf-8").replace(marker, ""), encoding="utf-8")
            fakes["B"].seed_conf(f"http://192.0.2.77:{LISTENER_PORT}")
            r = self._cli("restore", "--import", str(archive), "--yes", name="v8-restore", timeout=3600)
            text = r.stdout + r.stderr
            run.check(sc, "the restore with import is not refused", r.returncode == 0, text[-1200:])
            run.check(sc, "the report hash equals the check step's hash of the same archive",
                      bool(checked) and (self._report() or {}).get("sha256") == checked, checked)
            rep = (self._report() or {}).get("report") or {}
            run.check(sc, "the printer that no longer resolves (C) is in the restore report's skipped list, not in a failure line",
                      self._c_skipped(rep, text) and r.returncode == 0, json.dumps(rep)[:600])
            r = self._cli("printer", "list", name="v8-printer-list-before-forget")
            run.check(sc, "C is not among the printers on the restored Hub", "E2E Printer C" not in r.stdout, r.stdout[-400:])
            st = self._listener_state()
            run.check(sc, "the listener policy lists the restored printers' address and not the skipped printer",
                      st.get("on") is True and st.get("clients") == [ip], str(st))
            run.check(sc, "printers pending are computed after the restore: B (changed setting) is listed, A is not",
                      any(o[0] == "E2E Printer B" and o[1] == "elsewhere" for o in st.get("off", []))
                      and not any(o[0] == "E2E Printer A" for o in st.get("off", [])), str(st))
            self._config_names_native(sc, "after the restore")
            c, spools = fx.inventory("GET", "/spool?allow_archived=true")
            run.check(sc, "the spool added on the previous Hub is in the restored inventory",
                      c == 200 and isinstance(spools, list) and any(ARCHIVE_SPOOL_COMMENT in str(x.get("comment")) for x in spools),
                      str(spools)[:300])
            # a restored copy never keeps printers it could drive: forget them all (never --repoint-printers on a copy)
            for name in ("A", "B"):
                r = self._cli("printer", "forget", f"E2E Printer {name}", "--yes", name=f"v8-forget-{name}")
                run.check(sc, f"the restored copy forgets E2E Printer {name}", r.returncode == 0, r.stdout[-300:] + r.stderr[-300:])
            r = self._cli("printer", "list", name="v8-printer-list")
            run.check(sc, "no printer is left on the restored copy", r.returncode == 0 and "E2E Printer" not in r.stdout, r.stdout[-400:])
            self._restore_fails_after_swap(sc, archive)
        finally:
            FAULT_FILE.unlink(missing_ok=True)       # never leave the fault armed for a helper job
            try:
                hosts.write_text(hosts.read_text(encoding="utf-8").replace(marker, ""), encoding="utf-8")
            except OSError:
                pass
            for fake in fakes.values():
                fake.close()
    def _restore_fails_after_swap(self, sc: str, archive: Path) -> None:
        """Plan 7.1, V8: an import-mode restore forced to fail right after the folder swap puts back the previous native store
        and settings, and `modules apply` runs. The fault is NI-5's `restore_after_swap` (INTERFACES-wave1.md), armed through the
        environment of this one CLI run only; the root-owned fault file for helper jobs is never created, and removed if present."""
        run = self.run
        store_before = json.dumps(self._hub_snapshot(), sort_keys=True, default=str)
        cfg_before = fx.read_cfg()
        env = {**run.env, FAULT_ENV: FAULT_POINT}
        r = run.sh([CLI, "restore", "--import", str(archive), "--yes"], name="v8-restore-fault", timeout=3600, env=env)
        text = r.stdout + r.stderr
        run.check(sc, "the restore with the fault armed fails (non-zero exit) and names the injected fault",
                  r.returncode != 0 and FAULT_POINT in text, text[-800:])
        self._wait_hub()
        run.check(sc, "the previous native store is back: the same records as before the failed restore",
                  json.dumps(self._hub_snapshot(), sort_keys=True, default=str) == store_before)
        cfg_after = fx.read_cfg()
        run.check(sc, "the previous settings are back: the config is the one from before the failed restore",
                  cfg_after == cfg_before, str(sorted(k for k in set(cfg_before) | set(cfg_after) if cfg_before.get(k) != cfg_after.get(k))))
        self._config_names_native(sc, "after the failed restore")
        # before this harness runs apply itself: the restore's own failure path must have run it (its output says so; the exact
        # wording is NI-5's, so any mention of apply counts) and the Hub's units must already be active
        run.check(sc, "the restore's own output shows its apply ran", "apply" in text.lower(), text[-800:])
        inactive = [u for u in fx.HUB_UNITS
                    if subprocess.run(["systemctl", "is-active", "--quiet", u]).returncode != 0]
        run.check(sc, "the inventory and Hub units are active before any apply of this harness", not inactive, ", ".join(inactive))
        r = run.sh(["/usr/local/bin/spoolwarden", "modules", "apply"], name="v8-modules-apply", timeout=1800)
        run.check(sc, "`modules apply` runs after the failed restore", r.returncode == 0, r.stdout[-400:] + r.stderr[-400:])
        r = self._cli("printer", "list", name="v8-printer-list-after-fault")
        run.check(sc, "the failed restore added no printer to the Hub", r.returncode == 0 and "E2E Printer" not in r.stdout, r.stdout[-300:])
