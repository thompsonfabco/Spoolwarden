"""Core end-to-end scenarios (a, d, c, b, e): install, manual add, fake printer, updater, and station."""
from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import time
from pathlib import Path

from tools.e2e import fixtures as fx


class CoreScenariosMixin:
    """Core e2e scenario methods mixed into E2E."""

    # ---- a) fake release server and get.sh
    def a_install(self, sc="a") -> None:
        rel, run = self.rel, self.run
        rel.publish(self.v1)
        self.v1_published = True
        rel.publish(self.v1, repo="e2e/tampered", tamper_tarball=True)
        rel.publish(self.v1, repo="e2e/badsig", foreign_sig=True)
        rel.serve()
        for repo, what in (("e2e/tampered", "tampered tarball"), ("e2e/badsig", "bad signature")):
            r = rel.get_sh(["--repo", repo, "--modules", "server"], f"get-{repo.split('/')[1]}")
            run.check(sc, f"{what}: get.sh refuses", r.returncode != 0 and "nothing was installed" in r.stderr,
                      r.stderr)
            left = fx.nothing_installed()
            run.check(sc, f"{what}: nothing installed", not left, ", ".join(left))
        r = rel.get_sh(["--repo", fx.OWNER_REPO, "--modules", fx.NATIVE_MODULES,
                        "--set", f"web.public_url={fx.PUBLIC_URL}"], "get-install")
        run.check(sc, f"get.sh installs {self.v1} (server,printers,web, no terminal)",
                  r.returncode == 0 and f"verified Spoolwarden {self.v1}" in r.stderr, r.stdout[-1500:] + r.stderr)
        if r.returncode:
            raise fx.Fail("install failed; see the log")
        self.installed = True
        act = fx.units_active(*fx.HUB_UNITS)
        run.check(sc, "inventory, filament-kit and filament-kit-web active", set(act.values()) == {"active"}, str(act))
        # the services may still be binding their ports right after get.sh: a refused connection is retried
        code, info = fx.wait_for(
            lambda: (lambda c: c if c[0] == 200 else None)(fx.jhttp("GET", f"{fx.KIT}/api/info")),
            60,
            1,
            "the kit API",
        ) or (0, None)
        run.check(sc, "kit API answers with the installed version",
                  code == 200 and isinstance(info, dict) and info.get("version") == self.v1, str(info))
        code, _ = fx.wait_for(
            lambda: (lambda c: c if c[0] == 200 else None)(fx.inventory("GET", f"/info")),
            120,
            2,
            "the inventory",
        ) or (0, b"")
        run.check(sc, "the native inventory answers", code == 200)
        left = fx.old_inventory_leftovers()
        run.check(sc, "no old-inventory user, program, data or unit is on the host", not left, ", ".join(left))
        # active isn't listening yet: the web unit takes a moment to bind its port
        code, body = fx.wait_for(
            lambda: (lambda c: c if c[0] == 200 else None)(fx.http("GET", f"{fx.WEB}/health")),
            60,
            1,
            "the web unit's /health",
        ) or (0, b"")
        run.check(sc, "web unit answers /health", code == 200 and body.strip() == b"ok", body[:200].decode())
        # the phone web app is the kit server's own (the user's decision, 2026-11-09): no web module needed for it
        code, body = fx.http("GET", f"{fx.KIT}/intake")
        run.check(sc, "the kit server serves the phone web app at /intake", code == 200 and b"data-base='/intake'" in body,
                  body[:300].decode(errors="replace"))
        code, plist = fx.jhttp("GET", f"{fx.KIT}/intake/api/printers")
        run.check(sc, "its Printers tab reaches this server's API over the loopback with its own pairing",
                  code == 200, str(plist)[:300])
        st = run.sh(["/usr/local/bin/spoolwarden", "status"], name="status-after-install")
        run.check(sc, "spoolwarden status exits 0", st.returncode == 0, st.stdout[-1500:])
        kept = fx.OPT / "releases" / self.v1
        run.check(sc, "verified release kept for rollback",
                  sorted(os.listdir(kept)) == ["SHA256SUMS", "SHA256SUMS.sig", f"spoolwarden-{self.v1}.tar.gz"]
                  if kept.is_dir() else False, str(kept))

    # ---- d) manual add without AI
    def d_manual_add(self, sc="d") -> None:
        run = self.run
        cfg = fx.read_cfg()
        on = {k for k, v in (cfg.get("modules") or {}).items() if v}
        run.check(sc, "ai_intake is off and there is no API key",
                  "ai_intake" not in on and not (fx.ETC / "anthropic_key").exists(), str(sorted(on)))
        r = fx.kit_python("from spoolwarden import pairing; print(pairing.issue('e2e').code)")
        code_txt = r.stdout.strip()
        if r.returncode or not re.fullmatch(r"\d{6}", code_txt):
            raise fx.Fail(f"cannot issue a pairing code: {r.stderr[-400:]}")
        code, body = fx.jhttp("POST", f"{fx.KIT}/api/pair", body={"code": code_txt})
        if code != 200 or not isinstance(body, dict) or not body.get("token"):
            raise fx.Fail(f"pairing refused: {code}")
        self.token = body["token"]
        auth = {"Authorization": f"Bearer {self.token}"}
        code, body = fx.jhttp("POST", f"{fx.KIT}/api/intake/read", headers=auth, raw=b"--x--\r\n",
                              ctype="multipart/form-data; boundary=x")
        run.check(sc, "AI label reading is off: /api/intake/read answers module_off",
                  code == 409 and isinstance(body, dict) and body.get("module") == "ai_intake", f"{code} {body}")
        item = fx.SEED_ITEM

        def spool_count() -> int:
            c, spools = fx.inventory("GET", f"/spool?allow_archived=true")
            if c != 200 or not isinstance(spools, list):
                raise fx.Fail(f"cannot list the inventory's spools: {c}")
            return len(spools)

        n_before = spool_count()
        code, dry = fx.jhttp("POST", f"{fx.KIT}/api/intake/add", headers=auth, body={"items": [item], "dry_run": True})
        n_after = spool_count()
        run.check(sc, "dry run answers dry and adds no spool to the inventory",
                  code == 200 and isinstance(dry, dict) and dry.get("dry") is True and n_after == n_before,
                  f"{code} {dry} spools {n_before} -> {n_after}")
        code, added = fx.jhttp("POST", f"{fx.KIT}/api/intake/add", headers=auth,
                               body={"items": [item], "dry_run": False, "tag": fx.UID})
        ok = code == 200 and isinstance(added, dict) and len(added.get("spool_ids") or []) == 1
        ok = ok and any("linked tag" in x for x in added.get("lines") or [])
        run.check(sc, "manual add of an opened spool with a tag answers one spool id, tag linked", ok,
                  f"{code} {added}")
        if not ok:
            raise fx.Fail("manual add failed")
        sid = added["spool_ids"][0]
        code, sp = fx.inventory("GET", f"/spool/{sid}")
        f = (sp or {}).get("filament") or {} if isinstance(sp, dict) else {}
        run.check(sc, "the spool is in the inventory with its filament, vendor and tag",
                  code == 200 and f.get("name") == "E2E PLA Red" and (f.get("vendor") or {}).get("name") ==
                  "E2E Test Co" and json.loads(((sp.get("extra") or {}).get("nfc_id")) or "null") == fx.UID,
                  json.dumps(sp)[:600])
        self.spool = sp

    # ---- c) fake 16-unit printer through the reader API
    def c_printer(self, sc="c") -> None:
        run = self.run
        if self.spool is None:
            raise fx.Skip("needs the spool scenario d adds")
        import fake_printer
        code = secrets.token_hex(4)                  # a throwaway Access Code for the fake printer only
        self.printer = fake_printer.Broker(fx.SERIAL, code, self.run.work / "printer-certs")
        # what `spoolwarden config` -> Printers -> add printer does (registry.upsert of a fresh, configured entry)
        r = fx.kit_python("import os\nfrom spoolwarden.bridge import registry\n"
                          f"registry.upsert(registry.Printer({fx.SERIAL!r}, 'E2E H2D', 'O1D', '127.0.0.1', "
                          "os.environ['SPOOLWARDEN_E2E_CODE'], True))", env_extra={"SPOOLWARDEN_E2E_CODE": code})
        if r.returncode:
            raise fx.Fail(f"cannot add the printer: {r.stderr[-400:]}")
        # the reader token, made as the docs say: sudo spoolwarden reader token
        r = run.sh(["/usr/local/bin/filament-kit", "reader", "token", "--name", "e2e"], name="reader-token",
                   log=False)
        token = fx.parse_reader_token(r.stdout)
        run.check(sc, "sudo spoolwarden reader token makes a token", r.returncode == 0 and token is not None,
                  r.stderr[-400:])
        if not token:
            raise fx.Fail("no reader token")
        rt = {"X-Auth-Token": token}
        reader = f"{fx.KIT}/reader"

        def connected():
            c, lst = fx.jhttp("GET", f"{reader}/printers", headers=rt)
            if c != 200 or not any(p.get("id") == fx.SERIAL for p in lst):
                return None
            c, slots = fx.jhttp("GET", f"{reader}/printers/{fx.SERIAL}/slots", headers=rt)
            return slots if c == 200 and isinstance(slots, list) and len(slots) > 2 else None

        slots = fx.wait_for(connected, 90, 2)
        run.check(sc, "the kit connects to the fake printer (TLS, pinned leaf, Access Code)",
                  bool(slots) and self.printer.connects >= 1,
                  f"connects={self.printer.connects} auth_failures={self.printer.auth_failures}")
        if not slots:
            raise fx.Fail("no slots from the reader API")
        code, plist = fx.jhttp("GET", f"{reader}/printers", headers=rt)
        run.check(sc, "GET reader/printers lists the printer", code == 200 and
                  [p.get("id") for p in plist] == [fx.SERIAL] and plist[0].get("name") == "E2E H2D", str(plist))
        labels = [s.get("label") for s in slots if s.get("label")]
        run.check(sc, "GET .../slots: 16 AMS x 4 + 8 HT + 2 externals = 74 slots, every one labelled",
                  len(slots) == 74 and len(labels) == 74, f"{len(slots)} entries, {len(labels)} labels: {labels}")
        run.check(sc, "every slot label is unique (also ignoring case) and at most 40 bytes",
                  len({x.lower() for x in labels}) == len(labels) and all(len(x.encode()) <= 40 for x in labels),
                  str(labels))
        run.check(sc, "labels run A1..P4, HT-A..HT-H, Ext-L, Ext-R",
                  labels[:2] == ["A1", "A2"] and "P4" in labels and "HT-H" in labels and labels[-2:] ==
                  ["Ext-L", "Ext-R"], str(labels))
        self._seed_preset()
        before = len(self.printer.writes())
        code, res = fx.jhttp("POST", f"{reader}/scan", headers=rt,
                             body={"uid": fx.UID, "printer": fx.SERIAL, "slot": fx.SLOT, "dry_run": False}, timeout=30)
        run.check(sc, f"POST reader/scan into {fx.SLOT} answers set", code == 200 and isinstance(res, dict) and
                  res.get("status") == "set", f"{code} {res}")
        time.sleep(8)                # confirmation, the pushall after the command, any retry would show by now
        writes = self.printer.writes()[before:]
        run.check(sc, "the printer got exactly one ams_filament_setting", len(writes) == 1, json.dumps(writes)[:800])
        if writes:
            w = writes[0]
            run.check(sc, f"... for AMS {fx.SLOT_ADDR[0]} tray {fx.SLOT_ADDR[1]} with the preset's filament id",
                      (int(w["ams_id"]), int(w["tray_id"])) == fx.SLOT_ADDR and w.get("tray_info_idx") == self.fid,
                      json.dumps(w))
        code, sp = fx.inventory("GET", f"/spool/{self.spool['id']}")
        run.check(sc, f"the inventory shows the spool in the printer's {fx.SLOT}",
                  code == 200 and str((sp or {}).get("location") or "").endswith(f"AMS {fx.SLOT}"),
                  str((sp or {}).get("location")))
        # the CLI asks the running server, which holds the printer (a live bug: its own second connection got nothing)
        r = run.sh(["/usr/local/bin/filament-kit", "printer", "report", fx.SERIAL], name="printer-report-cli")
        run.check(sc, "spoolwarden printer report goes through the running server", r.returncode == 0
                  and "Printer report saved:" in r.stdout and "could not be reached" not in r.stdout,
                  r.stdout[-800:] + r.stderr[-400:])

    def _seed_preset(self) -> None:
        """A one-preset build for the spool's filament, as the PC sync and `profiles build` would leave it (the
        reader loads only with the user's exact preset)."""
        fil = self.spool["filament"]
        self.fid = "P0e2e001"
        stamp = "20261103-000000"
        line = "e2e-test-co--pla"
        name = "E2E Test Co PLA @Bambu Lab H2D 0.4 nozzle"
        build = {
            "stamp": stamp,
            "presets": [{
                "line_id": line,
                "target": "bambu_studio",
                "printer": "Bambu Lab H2D",
                "nozzle": "0.4",
                "filament_id": self.fid,
                "name": name,
                "filament_type": "PLA",
                "nozzle_temp_min": 190,
                "nozzle_temp_max": 230,
            }],
            "lines": {line: {"vendor": "E2E Test Co", "product": "PLA", "filament_id": self.fid}},
            "filaments": {str(fil["id"]): line},
        }
        prof = fx.STATE / "profiles"
        (prof / "builds" / stamp).mkdir(parents=True, exist_ok=True)
        (prof / "builds" / stamp / "BUILD.json").write_text(json.dumps(build), encoding="utf-8")
        (prof / "current.json").write_text(
            json.dumps({"stamp": stamp, "created": time.time(), "presets": 1, "problems": []}),
            encoding="utf-8",
        )
        subprocess.run(["chown", "-R", "filament-kit:filament-kit", str(prof)], check=True)

    def _update(self, *args: str, name: str, timeout: float = 1800, fk: str = "/usr/local/bin/filament-kit"):
        """`filament-kit update ARGS`; --yes only when the installed command line has it (no terminal to ask on)."""
        h = self.run.sh([fk, "update", "--help"], name=name + "-help", log=False)
        yes = ["--yes"] if fx.knows_yes(h.stdout) else []
        return self.run.sh([fk, "update", *args, *yes], name=name, timeout=timeout)

    def _retained_backup(self, sc: str, name: str) -> None:
        r = self.run.sh(["/usr/local/bin/filament-kit", "backup", "create"], name=name)
        self.run.check(sc, "create a retained backup of the current inventory", r.returncode == 0, r.stderr)
        if r.returncode:
            raise fx.Fail("cannot create the recovery point for the version change")

    # ---- b) updater and the hardware data feed
    def b_updater(self, sc="b") -> None:
        run, rel = self.run, self.rel
        cfg = fx.read_cfg()
        cfg["updates"] = {"api": rel.api, "repo": fx.OWNER_REPO}
        fx.write_cfg(cfg)
        fk = "/usr/local/bin/filament-kit"
        r = run.sh([fk, "update", "--check"], name="update-check-same")
        run.check(sc, "update --check: up to date", r.returncode == 0 and "up to date" in r.stdout, r.stdout + r.stderr)
        hw = (rel.built[self.v2] / "bambu_hardware.xml").read_bytes()
        hw11 = hw.replace(b'<bambu-hardware version="1">', b'<bambu-hardware version="1.1">', 1)
        assert hw11 != hw
        rel.publish(self.v2, hardware=hw11)
        r = run.sh([fk, "update", "--check"], name="update-check-newer")
        run.check(sc, f"update --check sees {self.v2}", r.returncode == 0 and fx.update_check_sees(r.stdout, self.v2),
                  r.stdout + r.stderr)
        r = self._update(name="update-without-backup", timeout=3600)
        run.check(sc, "updating the local inventory requires a recent verified backup",
                  r.returncode != 0 and "verified backup" in r.stderr and fx.installed_version() == self.v1,
                  r.stdout + r.stderr)
        self._retained_backup(sc, "backup-before-update")
        r = self._update(name="update", timeout=3600)
        run.check(sc, f"update installs {self.v2}", r.returncode == 0 and fx.installed_version() == self.v2,
                  r.stdout[-1500:] + r.stderr[-800:])
        act = fx.wait_for(
            lambda: (lambda a: a if set(a.values()) == {"active"} else None)(
                fx.units_active(*fx.HUB_UNITS)
            ),
            60,
            2,
        )
        run.check(sc, "services active again after the update", bool(act))
        code, info = fx.jhttp("GET", f"{fx.KIT}/api/info")
        run.check(sc, "kit API answers the new version", code == 200 and info.get("version") == self.v2, str(info))
        ov = fx.ETC / "bambu_hardware.xml"
        run.check(sc, "hardware feed: release's newer file (1.1) installed as the override",
                  ov.is_file() and ov.read_bytes() == hw11, r.stdout[-600:])
        hw12 = hw.replace(b'<bambu-hardware version="1">', b'<bambu-hardware version="1.2">', 1)
        rel.publish(self.v2, hardware=hw12)
        r = self._update(name="update-feed-1.2")
        run.check(sc, "hardware feed: a newer valid file (1.2) swaps in, the old one kept as .previous",
                  r.returncode == 0 and ov.read_bytes() == hw12 and
                  (fx.ETC / "bambu_hardware.xml.previous").read_bytes() == hw11, r.stdout + r.stderr)
        bad = hw.replace(b'<bambu-hardware version="1">', b'<bambu-hardware version="1.3">', 1) \
            .replace(b'name="H2D"', b'name=""', 1)
        rel.publish(self.v2, hardware=bad)
        r = self._update(name="update-feed-invalid")
        run.check(sc, "hardware feed: an invalid (signed) file is refused, the installed one stays",
                  r.returncode == 1 and "not installed" in r.stderr and ov.read_bytes() == hw12, r.stdout + r.stderr)
        rel.publish(self.v2, hardware=hw12)               # leave a good release in place
        r = self._update("--rollback", name="rollback", timeout=3600)
        run.check(sc, f"update --rollback restores {self.v1}", r.returncode == 0 and fx.installed_version() == self.v1,
                  r.stdout[-1500:] + r.stderr[-800:])
        code, info = fx.wait_for(
            lambda: (lambda c: c if c[0] == 200 else None)(fx.jhttp("GET", f"{fx.KIT}/api/info")),
            60,
            2,
        ) or (0, {})
        run.check(sc, "kit API answers the old version after the rollback",
                  code == 200 and info.get("version") == self.v1, str(info))
        r = run.sh([fk, "update", "--check"], name="update-check-held")
        run.check(sc, "update --check: the rolled-back version is held from the timer",
                  r.returncode == 0 and ("rolled back earlier" in r.stdout                   # the old text
                                         or f"{self.v2} was rolled back" in r.stdout),
                  r.stdout + r.stderr)

    # ---- e) station upgraded by the updater keeps its server address
    def e_station(self, sc="e") -> None:
        run, rel = self.run, self.rel
        fx.uninstall(run, rel, "uninstall-server")
        left = fx.nothing_installed()
        run.check(sc, "the server install is purged first", not left, ", ".join(left))
        r = rel.get_sh(["--repo", fx.OWNER_REPO, "--version", self.v1, "--mode", "station", "--server", fx.STATION_SERVER],
                       "get-station")
        run.check(sc, f"get.sh installs {self.v1} in station mode", r.returncode == 0,
                  r.stdout[-1500:] + r.stderr[-800:])
        if r.returncode:
            raise fx.Fail("station install failed")
        cfg = fx.read_cfg()
        run.check(sc, "station.allow is the server address", (cfg.get("station") or {}).get("allow") ==
                  [fx.STATION_SERVER], str(cfg.get("station")))
        cfg["updates"] = {"api": rel.api, "repo": fx.OWNER_REPO}
        fx.write_cfg(cfg)
        r = self._update(name="update-station", timeout=3600)
        run.check(sc, f"update installs {self.v2} on the station", r.returncode == 0 and fx.installed_version() == self.v2,
                  r.stdout[-1500:] + r.stderr[-800:])
        cfg = fx.read_cfg()
        on = sorted(k for k, v in (cfg.get("modules") or {}).items() if v)
        run.check(sc, "after the update: still station mode with the same server address",
                  on == ["station"] and (cfg.get("station") or {}).get("allow") == [fx.STATION_SERVER], f"{on} {cfg}")
        drop = Path("/etc/systemd/system/filament-kit-station.service.d")
        text = "".join(p.read_text() for p in drop.glob("*.conf")) if drop.is_dir() else ""
        run.check(sc, "the station unit's allow list still names the server", fx.STATION_SERVER in text, text[-600:])
