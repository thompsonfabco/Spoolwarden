"""Scenario runner and CLI entrypoint for tools/e2e."""
from __future__ import annotations

import argparse
import json
import re
import socket
import traceback
from pathlib import Path

from tools.e2e import fixtures as fx
from tools.e2e.registry import NEEDS, SCENARIOS
from tools.e2e.scenarios_core import CoreScenariosMixin
from tools.e2e.scenarios_enterprise import EnterpriseScenariosMixin
from tools.e2e.scenarios_import import ImportScenariosMixin
from tools.e2e.scenarios_native import NativeScenariosMixin


class E2E(CoreScenariosMixin, EnterpriseScenariosMixin, NativeScenariosMixin, ImportScenariosMixin):
    """End-to-end scenario runner coordinating host state and scenario execution."""

    def __init__(self, run: fx.Run, rel: fx.Releases, previous: str | None = None,
                 storage_previous: list[str] | None = None):
        self.run, self.rel = run, rel
        self.previous = previous
        self.storage_previous = storage_previous or []
        self.v1 = rel.base_version()
        major, minor, patch = (int(x) for x in self.v1.split("."))
        self.v2 = f"{major}.{minor}.{patch + 1}"
        self.token: str | None = None          # the kit API token (paired in d)
        self.spool: dict | None = None         # the spool d added (with the tag c scans)
        self.printer = None
        self.installed = False                 # a) installed the kit (the later scenarios need it)
        self.v1_published = False              # v1 is on the fake release server under OWNER_REPO
        # f installs another build (the --previous tag's, then a rollback to it). Its version can be this checkout's
        # own (main still says 0.5.2 after v0.5.2 is tagged), so the version alone cannot tell the known state: after f
        # the next scenario always reinstalls it (and forgets the pairing, the spool and the printer of the old one).
        self.foreign_install = False
        # Another web server on this machine, holding 443 the whole run: a first install then takes 8710, which is where
        # every scenario but i looks for the Hub (KIT). Scenario i lets go of it to see the installer take 443.
        self._port443: socket.socket | None = None
        self._discovery_socks: list[socket.socket] = []

    def hold443(self) -> None:
        if self._port443 is None:
            s = socket.socket()
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("0.0.0.0", 443))
            s.listen()
            self._port443 = s

    def release443(self) -> None:
        if self._port443 is not None:
            self._port443.close()
            self._port443 = None

    def hold_discovery(self) -> None:
        """Bind Bambu SSDP ports without SO_REUSEADDR so real LAN printers do not enter printers.xml during e2e."""
        if self._discovery_socks:
            return
        for port in (2021, 1990):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.bind(("0.0.0.0", port))
            except OSError:
                s.close()
                continue
            self._discovery_socks.append(s)

    def release_discovery(self) -> None:
        for s in self._discovery_socks:
            s.close()
        self._discovery_socks.clear()

    # ---- the host state a scenario starts from
    # Scenarios leave the host as they end: e leaves a station, f the previous release, b a held rollback. So each
    # scenario names the state it needs (NEEDS) and prepare() brings the host there first, rebuilding only what is
    # missing: in the order a,d,c,b,e nothing is rebuilt, after e or f the next scenario gets a fresh install.
    def _v1_on_server(self) -> None:
        if not self.v1_published:
            self.rel.publish(self.v1)
            self.v1_published = True
        if self.rel.server is None:
            self.rel.serve()

    def _is_server_v1(self) -> bool:
        if self.foreign_install or fx.installed_version() != self.v1:
            return False
        try:
            cfg = fx.read_cfg()
        except (OSError, ValueError):
            return False
        return bool((cfg.get("modules") or {}).get("server")) and cfg.get("inventory_backend") != fx.OLD_NAME

    def _token_works(self) -> bool:
        if self.token is None or self.spool is None:
            return False
        code, spools = fx.jhttp("GET", f"{fx.KIT}/api/spools", headers={"Authorization": f"Bearer {self.token}"})
        return code == 200 and isinstance(spools, dict) and \
            self.spool.get("id") in [s.get("id") for s in spools.get("spools", [])]

    def prepare(self, key: str) -> None:
        need = NEEDS.get(key)
        run, rel = self.run, self.rel
        if need is None:
            return
        if need == "clean":
            if fx.nothing_installed():
                print("  (known state: no kit; uninstalling what the last scenario left)", flush=True)
                fx.uninstall(run, rel, f"known-state-{key}-uninstall")
            return
        self._v1_on_server()
        if need == "release":
            return
        if not self._is_server_v1():
            print(f"  (known state: {self.v1} installed by get.sh; the host has {fx.installed_version() or 'no kit'})",
                  flush=True)
            if fx.nothing_installed():
                fx.uninstall(run, rel, f"known-state-{key}-uninstall")
            r = rel.get_sh(["--repo", fx.OWNER_REPO, "--version", self.v1, "--modules", fx.NATIVE_MODULES,
                            "--set", f"web.public_url={fx.PUBLIC_URL}"], f"known-state-{key}-install")
            if r.returncode == 0:
                self.foreign_install = False        # v1 is what is installed now: the check below may say so
            run.check(key, f"known state: get.sh installs {self.v1} (server,printers,web)",
                      r.returncode == 0 and self._is_server_v1(), r.stdout[-1500:] + r.stderr[-800:])
            if r.returncode:
                raise fx.Fail("could not bring the host to the known state; see the log")
            self.installed = True
            self.token = self.spool = None          # the pairing and the spool went with the old install
            if self.printer is not None:            # and the printer entry: g then has none to compare
                self.printer.close()
                self.printer = None
            fx.wait_for(lambda: fx.inventory("GET", f"/info")[0] == 200 or None, 120, 2)
            fx.wait_for(lambda: fx.jhttp("GET", f"{fx.KIT}/api/info")[0] == 200 or None, 90, 2)
        if need == "seeded" and not self._token_works():
            print("  (known state: pairing the e2e phone and adding its spool with the tag)", flush=True)
            self._seed(key)

    def _seed(self, sc: str) -> None:
        """What d leaves for c and g: a paired token and one opened spool whose filament has the tag UID."""
        r = fx.kit_python("from spoolwarden import pairing; print(pairing.issue('e2e').code)")
        code, body = fx.jhttp("POST", f"{fx.KIT}/api/pair", body={"code": r.stdout.strip()})
        if code != 200 or not isinstance(body, dict) or not body.get("token"):
            raise fx.Fail(f"known state: pairing refused: {code}")
        self.token = body["token"]
        auth = {"Authorization": f"Bearer {self.token}"}
        code, added = fx.jhttp("POST", f"{fx.KIT}/api/intake/add", headers=auth,
                               body={"items": [fx.SEED_ITEM], "dry_run": False, "tag": fx.UID})
        if code != 200 or not isinstance(added, dict) or len(added.get("spool_ids") or []) != 1:
            raise fx.Fail(f"known state: adding the spool failed: {code} {added}")
        code, sp = fx.inventory("GET", f"/spool/{added['spool_ids'][0]}")
        self.spool = sp if code == 200 and isinstance(sp, dict) else None
        self.run.check(sc, "known state: paired, one spool with the tag", self._token_works(), f"{code}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", required=True)
    ap.add_argument("--only", default="a,d,c,b,e")
    ap.add_argument("--previous", help="a tag of this repo, vX.Y.Z: adds scenario f")
    ap.add_argument("--storage-previous", help="tags of this repo, vX.Y.Z[,vX.Y.Z]: adds scenario h, one run per tag")
    args = ap.parse_args()
    storage_tags = [t for t in (args.storage_previous or "").split(",") if t]
    if any(not re.fullmatch(r"v\d+\.\d+\.\d+", t) for t in storage_tags):
        ap.error("--storage-previous takes tags like v0.6.2,v0.6.1")
    if args.previous and not re.fullmatch(r"v\d+\.\d+\.\d+", args.previous):
        ap.error("--previous takes a tag like v0.4.0")
    run = fx.Run(Path(args.work))
    rel = fx.Releases(run)
    e2e = E2E(run, rel, args.previous, storage_tags)
    e2e.hold443()
    e2e.hold_discovery()
    want = [s for s in args.only.split(",") if s]
    if args.previous and "f" not in want:
        want.append("f")
    if storage_tags and "h" not in want:
        want.append("h")
    status: dict[str, str] = {}
    try:
        print(f"==> building releases {e2e.v1} and {e2e.v2} (throwaway key)", flush=True)
        rel.build(e2e.v1)
        rel.build(e2e.v2)
        for key in want:
            title, meth = SCENARIOS[key]
            print(f"\n==> {title}", flush=True)
            if key not in ("a", "f", "h", "i") and not key.startswith("v") and "a" in want and not e2e.installed:     # f and h install their own
                status[key] = "skip: the install (a) failed"
                print(f"  SKIP {status[key]}")
                continue
            n = len(run.results)
            try:
                e2e.prepare(key)
                getattr(e2e, meth)()
                bad = [r for r in run.results[n:] if not r["ok"]]
                skipped = [r for r in run.results[n:] if r.get("skipped")]
                status[key] = "fail" if bad else (f"pass ({len(skipped)} leg(s) skipped)" if skipped else "pass")
            except fx.Skip as e:
                status[key] = f"skip: {e}"
                print(f"  SKIP {e}")
            except Exception as e:  # noqa: BLE001 - one scenario's crash is its failure, the others still run
                status[key] = "fail"
                run.check(key, f"{type(e).__name__}: {e}", False, traceback.format_exc())
    finally:
        if e2e.printer is not None:
            e2e.printer.close()
        e2e.release_discovery()
        e2e.release443()
        rel.stop()
        (run.work / "results.json").write_text(
            json.dumps({"scenarios": status, "checks": run.results}, indent=2),
            encoding="utf-8",
        )
    print("\n==> results")
    for key in want:
        print(f"  {key}: {status.get(key, 'not run')}")
    return 0 if all(not s.startswith("fail") and s != "not run" for s in (status.get(k, "not run") for k in want)) \
        else 1
