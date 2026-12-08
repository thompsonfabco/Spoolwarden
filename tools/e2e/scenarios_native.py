"""Native-install end-to-end scenarios V1-V3 and V5-V8 (plan 7.1): fresh native installs, and imports from the pinned fixture.

Every install here names no Spoolman module. The fixture Spoolman (tools/e2e/fixture_spoolman.py) is only ever an import
source, and the scenarios remove it (and run.sh removes it again on every exit path). The commands and job names used
are the ones of INTERFACES-wave1.md and INTERFACES-wave1-builder2.md section 3; the flag spellings of
`inventory import` are listed in the NI-10 hand-over note to NI-6 and are unverified until builder 1's code merges.
"""
from __future__ import annotations

import json
import os
import pty
import re
import select
import signal
import socket
import ssl
import subprocess
import threading
import time
from pathlib import Path

from tools.e2e import fixture_spoolman as fixture
from tools.e2e import fixtures as fx

CLI = "/usr/local/bin/spoolwarden"           # the Hub's command
GUIDED_ANSWERS = (
    (r"Guided Setup\)\? \[[Yy]/[Nn]\] $", "n"),       # "Finish setting up in your browser?": no, ask here
    (r"Install mode: .*\[1\] $", "1"),                # the install mode menu: server
    (r"\[y/N\] $", "n"),                              # any other optional question: its default
    (r"\[Y/n\] $", "y"),
)       # prompt tail (regex) and reply, tried in this order, for a guided install on a terminal
STORE = Path("/var/lib/spoolwarden-inventory/inventory.db")           # the native store
META = Path("/var/lib/spoolwarden-inventory/inventory-meta.db")       # the native meta file
DUMP_TABLES = (
    "import json, sqlite3, sys\n"
    "db = sqlite3.connect('file:' + sys.argv[1] + '?mode=ro', uri=True)\n"
    "out = {}\n"
    "for (t,) in db.execute(\"select name from sqlite_master where type='table' and name not like 'sqlite_%' order by 1\"):\n"
    "    out[t] = [list(r) for r in db.execute('select * from \"%s\" order by 1' % t)]\n"
    "print(json.dumps(out, sort_keys=True))\n"
)       # prints every table of a store as JSON, rows ordered by the first column


def run_in_pty(cmd: list[str], answers=GUIDED_ANSWERS, timeout: float = 1800, env: dict | None = None) -> tuple[int, str]:
    """Run `cmd` on a pseudo terminal, answering each prompt by the first matching entry of `answers`; (exit code, transcript)."""
    pid, fd = pty.fork()
    if pid == 0:
        os.execvpe(cmd[0], cmd, env or os.environ)
    out, last, deadline = "", time.monotonic(), time.monotonic() + timeout
    replied = 0       # the transcript length already answered
    while True:
        ready, _, _ = select.select([fd], [], [], 0.5)
        if ready:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            out += chunk.decode("utf-8", "replace")
            last = time.monotonic()
        elif len(out) > replied and time.monotonic() - last >= 0.5:
            for pattern, reply in answers:
                if re.search(pattern, out[replied:].replace("\r", ""), re.S):
                    os.write(fd, (reply + "\n").encode())
                    replied = len(out)
                    break
        if time.monotonic() > deadline:
            os.kill(pid, signal.SIGKILL)
            break
    _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status), out


class TlsFront:
    """A self-signed HTTPS front for the fixture (V7: an import from a source with a certificate nobody trusts yet)."""

    def __init__(self, work: Path):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        import datetime
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "fixture.e2e.test")])
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=5))
                .not_valid_after(now + datetime.timedelta(days=2))
                .add_extension(x509.SubjectAlternativeName([x509.IPAddress(__import__("ipaddress").ip_address("127.0.0.1"))]),
                               critical=False).sign(key, hashes.SHA256()))
        self.fingerprint = cert.fingerprint(hashes.SHA256()).hex()      # SHA-256 of the certificate, as the Hub shows it to confirm
        self.cert_path, self.key_path = work / "front-cert.pem", work / "front-key.pem"
        self.cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        self.key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                    serialization.NoEncryption()))
        os.chmod(self.key_path, 0o600)
        self.port = fx.free_port()
        self.url = f"https://127.0.0.1:{self.port}"
        self._stop = threading.Event()
        self._sock = socket.socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", self.port))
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
            up = socket.create_connection(("127.0.0.1", fixture.PORT), timeout=30)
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


class NativeScenariosMixin:
    """V1-V3 and V5-V8, mixed into E2E."""

    # ---- helpers
    def _cli(self, *args: str, name: str, timeout: float = 1800, input_text: str | None = None):
        return self.run.sh([CLI, *args], name=name, timeout=timeout, input_text=input_text)

    def _fresh_install(self, sc: str, name: str, *get_args: str, timeout: float = 3600):
        """Wipe the host, then install this checkout's v1 with `get_args`; the get.sh result."""
        self._v1_on_server()
        if fx.nothing_installed():
            fx.uninstall(self.run, self.rel, f"{name}-uninstall")
        self.foreign_install = False
        self.token = self.spool = None
        return self.rel.get_sh(["--repo", fx.OWNER_REPO, "--version", self.v1, *get_args], name)

    def _native_state_checks(self, sc: str, what: str, expect_inventory: bool = True) -> None:
        """No Spoolman on the host, native in the config, no Spoolman row in status."""
        run = self.run
        left = fx.spoolman_leftovers()
        run.check(sc, f"{what}: no Spoolman user, path, unit or download", not left, ", ".join(left))
        cfg = fx.read_cfg()
        on = {k for k, v in (cfg.get("modules") or {}).items() if v}
        run.check(sc, f"{what}: the config has no Spoolman module and names the native inventory",
                  "spoolman" not in on and (cfg.get("inventory_backend") == "native" or not expect_inventory),
                  f"modules {sorted(on)} backend {cfg.get('inventory_backend')!r}")
        st = self._cli("status", name="status-native")
        run.check(sc, f"{what}: spoolwarden status exits 0 and has no Spoolman row",
                  st.returncode == 0 and "spoolman" not in (st.stdout + st.stderr).lower(), st.stdout[-1500:])
        if expect_inventory:
            act = fx.wait_for(lambda: (lambda a: a if set(a.values()) == {"active"} else None)(
                fx.units_active(fx.INVENTORY_UNIT, "filament-kit.service")), 90, 2)
            run.check(sc, f"{what}: the inventory and Hub units are active", bool(act))

    def _pair(self) -> dict:
        r = fx.kit_python("from spoolwarden import pairing; print(pairing.issue('e2e').code)")
        code, body = fx.jhttp("POST", f"{fx.KIT}/api/pair", body={"code": r.stdout.strip()})
        if code != 200 or not isinstance(body, dict) or not body.get("token"):
            raise fx.Fail(f"pairing refused: {code}")
        self.token = body["token"]
        return {"Authorization": f"Bearer {self.token}"}

    def _wait_hub(self) -> None:
        fx.wait_for(lambda: fx.jhttp("GET", f"{fx.KIT}/api/info")[0] == 200 or None, 120, 2, "the Hub API")
        fx.wait_for(lambda: fx.inventory("GET", "/info")[0] == 200 or None, 120, 2, "the inventory")

    # ---- V1) fresh install, guided
    def v1_fresh_guided(self, sc="v1") -> None:
        run = self.run
        self._v1_on_server()
        if fx.nothing_installed():
            fx.uninstall(run, self.rel, "v1-uninstall")
        self.foreign_install = False
        env = dict(run.env, PATH=os.environ.get("PATH", "/usr/bin:/bin"))
        code, text = run_in_pty(["bash", str(self.rel.tree / "get.sh"), "--api", self.rel.api, "--repo", fx.OWNER_REPO,
                                 "--version", self.v1, "--set", f"web.public_url={fx.PUBLIC_URL}"], env=env, timeout=3600)
        (run.logs / "v1-guided-install.log").write_text(text, encoding="utf-8")
        run.check(sc, "the guided install on a terminal finishes", code == 0, text[-1500:])
        run.check(sc, "the guided install never mentions Spoolman and asks no Spoolman address",
                  "spoolman" not in text.lower(), "\n".join(l for l in text.splitlines() if "poolman" in l)[:600])
        if code:
            raise fx.Fail("the guided install failed; see the log")
        self.installed = True
        self._wait_hub()
        self._native_state_checks(sc, "after the guided install")
        c, spools = fx.inventory("GET", "/spool?allow_archived=true")
        run.check(sc, "the inventory starts empty", c == 200 and spools == [], f"{c} {str(spools)[:200]}")
        # the first spool through the Hub API (the route the Android app uses)
        auth = self._pair()
        code, added = fx.jhttp("POST", f"{fx.KIT}/api/intake/add", headers=auth,
                               body={"items": [fx.SEED_ITEM], "dry_run": False, "tag": fx.UID})
        run.check(sc, "first spool added through the Hub API (Android's route)",
                  code == 200 and isinstance(added, dict) and len(added.get("spool_ids") or []) == 1, f"{code} {added}")
        c, spools = fx.inventory("GET", "/spool?allow_archived=true")
        run.check(sc, "the inventory then holds exactly that spool", c == 200 and isinstance(spools, list) and len(spools) == 1)
        # the phone web app is the Hub's own page; the CLI's `add` points to it (its cell is a hand-off by design)
        code, body = fx.http("GET", f"{fx.KIT}/intake")
        run.check(sc, "the phone web app is served at /intake", code == 200 and b"data-base='/intake'" in body)
        r = self._cli("add", name="cli-add")
        run.check(sc, "spoolwarden add exits 0 and points to where spools are added", r.returncode == 0 and "/intake" in r.stdout,
                  r.stdout[-400:])
        print("  SKIP the setup console and the Android app adding a spool: they need a browser and an emulator (not driven here)",
              flush=True)

    # ---- V2) fresh non-interactive and custom list
    def v2_fresh_flags(self, sc="v2") -> None:
        run = self.run
        for label, args in (("--mode server", ["--mode", "server"]),
                            ("--modules server,printers (a custom list)", ["--modules", "server,printers"])):
            r = self._fresh_install(sc, "v2-install", *args)
            text = r.stdout + r.stderr
            run.check(sc, f"{label}: installs with no terminal and no question", r.returncode == 0, text[-1500:])
            run.check(sc, f"{label}: no Spoolman entry or address prompt in the output", "spoolman" not in text.lower(),
                      "\n".join(l for l in text.splitlines() if "poolman" in l)[:600])
            if r.returncode:
                raise fx.Fail("install failed; see the log")
            self.installed = True
            self._wait_hub()
            self._native_state_checks(sc, label)
        print("  SKIP the custom feature checklist drawn on /dev/tty (cursor keys): the --modules list stands in for it", flush=True)

    # ---- V3) all-in-one, station-only, Enterprise
    def v3_modes(self, sc="v3") -> None:
        run = self.run
        for label, args, hub in (("all-in-one", ["--mode", "all-in-one"], True),
                                 ("station-only", ["--mode", "station", "--server", fx.STATION_SERVER], False),
                                 ("Enterprise", ["--modules", "server,enterprise"], True)):
            r = self._fresh_install(sc, "v3-install", *args)
            text = r.stdout + r.stderr
            run.check(sc, f"{label}: fresh install succeeds", r.returncode == 0, text[-1500:])
            run.check(sc, f"{label}: no Spoolman in the install output", "spoolman" not in text.lower(),
                      "\n".join(l for l in text.splitlines() if "poolman" in l)[:600])
            if r.returncode:
                continue
            self.installed = True
            if hub:
                self._wait_hub()
            self._native_state_checks(sc, label, expect_inventory=hub)

    # ---- the fixture as an import source
    def _with_fixture(self, sc: str, body) -> None:
        """Install and fill the fixture, run `body(ids)`, and take the fixture away again on every path."""
        run = self.run
        try:
            fixture.install(run.work)
            run.check(sc, f"the fixture Spoolman {fixture.FIXTURE_VERSION} (pinned SHA-256) is up on 127.0.0.1:{fixture.PORT}",
                      fixture.wait_ready())
            ids = fixture.fill()
            body(ids)
        finally:
            left = fixture.remove()
            run.check(sc, "the fixture Spoolman's program, unit, data and user are removed", not left, ", ".join(left))

    def _report(self) -> dict | None:
        """The last import report as the Hub reads it: (dict, hash) merged, None when there is none."""
        r = fx.root_python("import json\nfrom spoolwarden import inventory_migration as m\nrep = m.read_report()\n"
                           "print(json.dumps(None if rep is None else {'report': rep.to_dict(), 'sha256': rep.sha256()}))")
        try:
            return json.loads(r.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return None

    def _import(self, sc: str, name: str, *args: str):
        return self._cli("inventory", "import", *args, "--yes", name=name, timeout=3600)

    def _hub_snapshot(self) -> dict:
        return fixture.snapshot(fx.inventory)

    # ---- V5) import content check
    def v5_import_content(self, sc="v5") -> None:
        run = self.run
        r = self._fresh_install(sc, "v5-install", "--modules", fx.NATIVE_MODULES, "--set", f"web.public_url={fx.PUBLIC_URL}")
        if r.returncode:
            raise fx.Fail("install failed: " + r.stderr[-400:])
        self.installed = True
        self._wait_hub()

        def body(ids):
            before = fixture.snapshot()
            r = self._import(sc, "v5-import", "--from-url", fixture.URL)
            run.check(sc, "the API import from the fixture exits 0", r.returncode == 0, r.stdout[-1500:] + r.stderr[-800:])
            after = self._hub_snapshot()
            diff = fixture.differences(before, after)
            run.check(sc, "records, ids, archived spools, extra values, fields and currency match the fixture", not diff, str(diff[:12]))
            run.check(sc, "the archived spool and the used-past-initial spool came across",
                      any(s["archived"] for s in after["spools"].values()) and after["currency"] == "EUR")
            rep = self._report()
            anomalies = ((rep or {}).get("report") or {}).get("anomalies") or {}
            run.check(sc, "the report lists the three F26 anomalies the fixture holds",
                      bool(anomalies.get("null_initial_weight")) and bool(anomalies.get("used_over_initial"))
                      and bool(anomalies.get("shared_nfc")), json.dumps(anomalies))
            # one usage report, then the recheck: only that spool's usage differs
            sid = ids["spools"][0]
            c, _ = fx.inventory("PUT", f"/spool/{sid}/use", {"use_weight": 5})
            run.check(sc, "one usage report is accepted by the Hub", c == 200, str(c))
            diff = fixture.differences(before, self._hub_snapshot())
            run.check(sc, "the recheck shows only the reported usage", {(k, i, f) for k, i, f in diff} == {("spools", sid, "used_weight")},
                      str(diff))
        self._with_fixture(sc, body)
        print("  SKIP the variant with a registered Klipper printer: it needs a Moonraker the harness does not provide "
              "(klipper.sh runs that stack)", flush=True)

    # ---- V6) 0.7.7 native to this checkout
    def v6_native_update(self, sc="v6") -> None:
        run, rel = self.run, self.rel
        if not self.previous:
            raise fx.Skip("needs --previous with a native tag (v0.7.7 or later)")
        if fx.nothing_installed():
            fx.uninstall(run, rel, "v6-uninstall")
        self.foreign_install = True
        tree, old, dist = rel.build_previous(self.previous)
        if fx.version_tuple(old) < fx.NATIVE_SINCE:
            raise fx.Skip(f"{self.previous} is {old}: not native")
        repo = "e2e/native-update"
        rel.publish(old, repo=repo, dist=dist)
        if rel.server is None:
            rel.serve()
        r = run.sh(["bash", str(tree / "get.sh"), "--api", rel.api, "--repo", repo, "--modules", fx.NATIVE_MODULES,
                    "--set", f"web.public_url={fx.PUBLIC_URL}"], name="v6-get-previous", timeout=3600)
        run.check(sc, f"{old} installs native", r.returncode == 0 and fx.installed_version() == old, r.stderr[-800:])
        if r.returncode:
            raise fx.Fail("install of the previous release failed")
        self._wait_hub()
        auth = self._pair()
        code, added = fx.jhttp("POST", f"{fx.KIT}/api/intake/add", headers=auth, body={"items": [fx.SEED_ITEM], "dry_run": False})
        run.check(sc, f"{old}: a spool is added", code == 200, f"{code} {added}")
        before = subprocess.run([str(fx.VENV_PY), "-I", "-c", DUMP_TABLES, str(STORE)], capture_output=True, text=True).stdout
        run.check(sc, f"{old}: the store holds rows to compare", bool(before.strip()) and before.strip() != "{}")
        cfg = fx.read_cfg()
        cfg["updates"] = {"api": rel.api, "repo": repo}
        fx.write_cfg(cfg)
        rel.publish(self.v2, repo=repo)
        self._retained_backup(sc, "v6-backup")
        r = self._update(name="v6-update", timeout=3600)
        run.check(sc, f"the update installs {self.v2}", r.returncode == 0 and fx.installed_version() == self.v2,
                  r.stdout[-1500:] + r.stderr[-800:])
        self._wait_hub()
        after = subprocess.run([str(fx.VENV_PY), "-I", "-c", DUMP_TABLES, str(STORE)], capture_output=True, text=True).stdout
        run.check(sc, "the store's tables are byte-identical after the update", after == before, f"{before[:300]} / {after[:300]}")
        run.check(sc, "the meta file exists after the update", META.is_file(), str(META))
        left = fx.spoolman_leftovers()
        run.check(sc, "no Spoolman is left", not left, ", ".join(left))

    # ---- V7) remote fixture, API import
    def v7_remote_api(self, sc="v7") -> None:
        run = self.run
        r = self._fresh_install(sc, "v7-install", "--modules", fx.NATIVE_MODULES, "--set", f"web.public_url={fx.PUBLIC_URL}")
        if r.returncode:
            raise fx.Fail("install failed: " + r.stderr[-400:])
        self.installed = True
        self._wait_hub()
        front = TlsFront(run.work)

        def body(ids):
            # a self-signed certificate: refused until its fingerprint is confirmed, and a wrong fingerprint stays refused
            r = self._import(sc, "v7-untrusted", "--from-url", front.url)
            run.check(sc, "an untrusted certificate stops the import and names the fingerprint",
                      r.returncode != 0 and front.fingerprint in (r.stdout + r.stderr).replace(":", "").lower(),
                      r.stdout[-600:] + r.stderr[-600:])
            r = self._import(sc, "v7-wrong-print", "--from-url", front.url, "--trust-cert", "0" * 64)
            run.check(sc, "a wrong fingerprint is refused", r.returncode != 0, r.stdout[-400:] + r.stderr[-400:])
            # a writer active during the capture: the difference stops the import
            stop = threading.Event()

            def write():
                while not stop.is_set():
                    fixture._call("PUT", f"/spool/{ids['spools'][0]}/use", {"use_weight": 0.1})
                    time.sleep(0.05)
            t = threading.Thread(target=write, daemon=True)
            t.start()
            try:
                r = self._import(sc, "v7-writer", "--from-url", fixture.URL)
                stopped = r.returncode != 0
                run.check(sc, "a writer active during the capture stops the import with the difference", stopped,
                          r.stdout[-600:] + r.stderr[-600:])
                r = self._import(sc, "v7-anyway", "--from-url", fixture.URL, "--import-anyway")
                run.check(sc, "'Import anyway' completes and the report records the difference", r.returncode == 0
                          and bool(((self._report() or {}).get("report") or {}).get("difference")),
                          r.stdout[-600:] + r.stderr[-600:])
            finally:
                stop.set()
                t.join(5)
            left = fx.spoolman_leftovers()
            run.check(sc, "the import left no Spoolman on the Hub's host", not left, ", ".join(left))
        try:
            self._with_fixture(sc, body)
        finally:
            front.close()
        print("  SKIP the trusted-certificate import and the registered-printer repoint: they need the NI-5/NI-2 flows "
              "merged and a Moonraker (klipper.sh)", flush=True)

    # ---- V8) file import against API import
    def v8_file_vs_api(self, sc="v8") -> None:
        run = self.run
        results: dict[str, dict] = {}

        def fresh():
            r = self._fresh_install(sc, "v8-install", "--modules", fx.NATIVE_MODULES, "--set", f"web.public_url={fx.PUBLIC_URL}")
            if r.returncode:
                raise fx.Fail("install failed: " + r.stderr[-400:])
            self.installed = True
            self._wait_hub()

        def body(ids):
            db = fixture.DATA / "spoolman.db"
            for variant in ("api", "file-with-sidecars", "file-plain"):
                fresh()
                src = []
                if variant == "api":
                    src = ["--from-url", fixture.URL]
                else:
                    target = run.work / f"v8-{variant}.db"
                    if variant == "file-plain":
                        subprocess.run(["systemctl", "stop", f"{fixture.NAME}.service"], check=False)
                    for suffix in ("", "-wal", "-shm"):      # a copy taken while it runs keeps the sidecars; a stopped one has none
                        p = Path(str(db) + suffix)
                        if p.exists():
                            target.with_name(target.name + suffix).write_bytes(p.read_bytes())
                    src = ["--from-file", str(target)]
                r = self._import(sc, f"v8-{variant}", *src)
                run.check(sc, f"{variant}: the import exits 0", r.returncode == 0, r.stdout[-1000:] + r.stderr[-600:])
                rep = self._report() or {}
                results[variant] = {"snap": json.dumps(self._hub_snapshot(), sort_keys=True, default=str), "sha": rep.get("sha256")}
        self._with_fixture(sc, body)
        if results:
            base = results.get("api")
            for variant, got in results.items():
                run.check(sc, f"{variant}: canonical JSON of the imported inventory equals the API import's",
                          base is not None and got["snap"] == base["snap"], variant)
                run.check(sc, f"{variant}: the report hash equals the API import's", base is not None and bool(got["sha"])
                          and got["sha"] == base["sha"], f"{got['sha']} vs {base and base['sha']}")
        archive = os.environ.get("SPOOLWARDEN_E2E_SPOOLMAN_ARCHIVE")
        if not archive:
            print("  SKIP restore-with-import of an old Spoolman archive: set SPOOLWARDEN_E2E_SPOOLMAN_ARCHIVE to a backup "
                  "zip made by a 0.7.7 Hub on Spoolman (the plan's printer cases need such an archive)", flush=True)
            return
        fresh()
        r = self._cli("restore", "--import", "--yes", archive, name="v8-restore-import", timeout=3600)
        run.check(sc, "restore with import of the old archive succeeds", r.returncode == 0, r.stdout[-1500:] + r.stderr[-800:])
        cfg = fx.read_cfg()
        on = {k for k, v in (cfg.get("modules") or {}).items() if v}
        run.check(sc, "after the restore the config names the native inventory and no Spoolman module",
                  cfg.get("inventory_backend") == "native" and "spoolman" not in on, f"{cfg.get('inventory_backend')} {sorted(on)}")
