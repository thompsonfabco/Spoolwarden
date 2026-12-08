"""Cross-tag, storage migration, backup/restore, and port selection e2e scenarios (f, h, g, i)."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import subprocess
import zipfile
from pathlib import Path

from tools.e2e import fixtures as fx
import storage_e2e as se


class EnterpriseScenariosMixin:
    """Cross-tag, storage, backup/restore, and install-port e2e scenario methods mixed into E2E."""

    # ---- f) a real update from the last released tag, and a real rollback to it
    def _still_works(self, sc: str, when: str, auth: dict, spool_id: int, version: str) -> None:
        run = self.run
        act = fx.wait_for(
            lambda: (lambda a: a if set(a.values()) == {"active"} else None)(
                fx.units_active(*fx.HUB_UNITS)
            ),
            90,
            2,
        )
        run.check(sc, f"{when}: services active", bool(act))
        code, info = fx.wait_for(
            lambda: (lambda c: c if c[0] == 200 else None)(fx.jhttp("GET", f"{fx.KIT}/api/info")),
            90,
            2,
        ) or (0, {})
        run.check(sc, f"{when}: kit API answers {version}", code == 200 and info.get("version") == version, str(info))
        code, body = fx.jhttp("GET", f"{fx.KIT}/api/printers", headers=auth)
        run.check(sc, f"{when}: the paired phone's token still works", code == 200, f"{code} {body}")
        code = fx.wait_for(lambda: fx.inventory("GET", f"/spool/{spool_id}")[0] == 200, 60, 2)
        run.check(sc, f"{when}: the spool is still in the inventory", bool(code))

    def _owned_state(self, auth: dict) -> dict:
        """What an owner would not forgive an update for losing, as the kit's own API and config answer it
        (no Access Code, no key: names, example addresses, ids)."""
        code, pr = fx.jhttp("GET", f"{fx.KIT}/api/printers", headers=auth)
        printers = sorted(
            (p.get("id"), p.get("name"), p.get("ip"), p.get("configured"))
            for p in pr.get("printers", [])
        ) if isinstance(pr, dict) else [code]
        code, hist = fx.jhttp("GET", f"{fx.KIT}/api/intake/history", headers=auth)
        records = sorted(
            (r.get("id"), r.get("source"), r.get("state"), tuple(s.get("spool_id") for s in r.get("spools") or []))
            for r in hist.get("records", [])
        ) if isinstance(hist, dict) else [code]
        return {
            "printers": printers,
            "history_keep": (fx.read_cfg().get("intake") or {}).get("history_keep"),
            "history": records,
        }

    def _console_page(self, sc: str) -> None:
        """GET /setup serves the Console page: the shared tokens and components and every section script it links load."""
        run = self.run
        code, page = fx.http("GET", f"{fx.KIT}/setup")
        text = page.decode("utf-8", "replace")
        run.check(sc, "after the update: GET /setup answers 200 with the page shell", code == 200 and "<div id=app>" in text, f"{code}")
        links = re.findall(r"(?:src|href)='(/setup/[^']+)'", text)
        for need in ("/setup/shared/tokens.css", "/setup/shared/components.css", "/setup/shared/components.js",
                     "/setup/setup_overview.js"):
            run.check(sc, f"the page links {need}", need in links, str(links))
        bad = {}
        for path in sorted(set(links)):
            c, body = fx.http("GET", f"{fx.KIT}{path}")
            if c != 200 or not body:
                bad[path] = c
        run.check(sc, f"all {len(set(links))} linked files load with 200 and a body", bool(links) and not bad, str(bad))

    @staticmethod
    def _installed_unit_descriptions(unit_dir: Path = Path("/etc/systemd/system"), run_cmd=subprocess.run) -> dict[str, str]:
        """Description= of each installed filament-kit* unit file (never uninstalled units, which systemctl returns bare)."""
        out: dict[str, str] = {}
        if not unit_dir.is_dir():
            return out
        for path in sorted(unit_dir.glob("filament-kit*")):
            if not path.is_file():
                continue
            desc = ""
            if "@" not in path.name:
                r = run_cmd(["systemctl", "show", "-p", "Description", "--value", path.name],
                            capture_output=True, text=True, check=False, timeout=15)
                val = (r.stdout or "").strip()
                if r.returncode == 0 and val and val != path.name:
                    desc = val
            if not desc:
                for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
                    if ln.startswith("Description="):
                        desc = ln[len("Description="):]
                        break
            out[path.name] = desc
        return out

    def f_cross_tag(self, sc="f") -> None:
        run, rel = self.run, self.rel
        if not self.previous:
            raise fx.Skip("no --previous tag given")
        if fx.nothing_installed():
            fx.uninstall(run, rel, "uninstall-before-cross-tag")
        self.foreign_install = True                 # from here the host holds the --previous tag's build, not v1
        left = fx.nothing_installed()
        run.check(sc, "starts from a host with no kit on it", not left, ", ".join(left))
        tree, old, dist = rel.build_previous(self.previous)
        if fx.version_tuple(old) >= fx.version_tuple(self.v2):
            raise fx.Fail(f"{self.previous} is {old}, not older than this checkout's {self.v2}")
        if fx.version_tuple(old) < fx.NATIVE_SINCE:
            raise fx.Skip(f"{self.previous} is {old}: older than the first release with a native inventory "
                          f"({'.'.join(map(str, fx.NATIVE_SINCE))}); this harness has no native baseline for it")
        repo = "e2e/cross-tag"
        rel.publish(old, repo=repo, dist=dist)
        if rel.server is None:
            rel.serve()
        r = run.sh(["bash", str(tree / "get.sh"), "--api", rel.api, "--repo", repo, "--modules", fx.PREVIOUS_MODULES,
                    "--set", f"web.public_url={fx.PUBLIC_URL}"], name="get-previous", timeout=3600)
        run.check(sc, f"{self.previous}'s own get.sh installs {old}", r.returncode == 0 and fx.installed_version() == old,
                  r.stdout[-1500:] + r.stderr[-800:])
        if r.returncode:
            raise fx.Fail("install of the previous release failed; see the log")
        self._previous_native(sc, old)
        old_descs = self._installed_unit_descriptions()
        r = fx.kit_python("from spoolwarden import pairing; print(pairing.issue('e2e').code)")
        code, body = fx.jhttp("POST", f"{fx.KIT}/api/pair", body={"code": r.stdout.strip()})
        if code != 200 or not isinstance(body, dict) or not body.get("token"):
            raise fx.Fail(f"pairing on {old} refused: {code}")
        auth = {"Authorization": f"Bearer {body['token']}"}
        fx.wait_for(lambda: fx.inventory("GET", f"/info")[0] == 200, 60, 2)
        code, fil = fx.inventory("POST", f"/filament", body={"name": "E2E cross-tag PLA", "density": 1.24, "diameter": 1.75})
        code2, spool = fx.inventory("POST", f"/spool", body={"filament_id": fil.get("id") if isinstance(fil, dict) else None})
        if code != 200 or code2 != 200 or not isinstance(spool, dict):
            raise fx.Fail(f"cannot add a spool on {old}: {code} {code2}")
        # what an owner has built up on the old release: a printer, a General setting, one intake-history record
        import fake_printer
        if self.printer is not None:
            self.printer.close()
        access_code = secrets.token_hex(4)
        self.printer = fake_printer.Broker(fx.CT_PRINTER_SERIAL, access_code, run.work / "cross-tag-printer-certs",
                                          host=fx.CT_PRINTER_IP)
        r = fx.kit_python("import os\nfrom spoolwarden.bridge import registry\n"
                          f"registry.add_bambu({fx.CT_PRINTER_SERIAL!r}, {fx.CT_PRINTER_NAME!r}, 'C11', "
                          f"{fx.CT_PRINTER_IP!r}, os.environ['SPOOLWARDEN_E2E_CODE'])", env_extra={"SPOOLWARDEN_E2E_CODE": access_code})
        run.check(sc, f"{old}: a printer is added (example name, {fx.CT_PRINTER_IP})", r.returncode == 0, r.stderr[-400:])
        cfg = fx.read_cfg()
        cfg.setdefault("intake", {})["history_keep"] = fx.CT_HISTORY_KEEP      # the default is 20
        fx.write_cfg(cfg)
        code, added = fx.jhttp("POST", f"{fx.KIT}/api/intake/add", headers=auth,
                               body={"items": [{**fx.SEED_ITEM, "name": "E2E cross-tag history"}], "dry_run": False})
        run.check(sc, f"{old}: an intake add leaves a history record",
                  code == 200 and isinstance(added, dict) and bool(added.get("history_id")), f"{code} {added}")
        owned_before = self._owned_state(auth)
        run.check(sc, f"{old}: the printer, the setting and the record are all there before the update",
                  bool(owned_before["printers"]) and owned_before["history_keep"] == fx.CT_HISTORY_KEEP and
                  bool(owned_before["history"]), json.dumps(owned_before))
        cfg = fx.read_cfg()
        cfg["updates"] = {"api": rel.api, "repo": repo}
        fx.write_cfg(cfg)
        modules_before = cfg.get("modules")
        rel.publish(self.v2, repo=repo)
        fk = "/usr/local/bin/filament-kit"
        r = self._update(name="cross-tag-update", timeout=3600)
        run.check(sc, f"{old}'s own updater installs {self.v2}", r.returncode == 0 and fx.installed_version() == self.v2,
                  r.stdout[-1500:] + r.stderr[-800:])
        new_descs = self._installed_unit_descriptions()
        old_prod = re.compile(r"(?<![\w/.\-`])filament-kit(?![\w\-]|\.[a-z])")
        old_words = re.compile(r"\b(?:kit server|setup page|module updates|web UI)\b")
        bad_descs = {u: d for u, d in new_descs.items()
                     if "Spoolwarden" not in d or old_prod.search(d) or old_words.search(d)}
        run.check(sc, "after the update: installed units' Description lines read the new names",
                  bool(new_descs) and not bad_descs, f"bad={bad_descs}")
        rename_line = "filament-kit is now called Spoolwarden. The command is spoolwarden; filament-kit still works for now."
        want_count = 1 if fx.version_tuple(old) < (0, 6, 1) else 0
        got_count = (r.stdout or "").count(rename_line)
        run.check(sc, f"once-only new-name line appears {want_count} time(s) updating from {old}",
                  got_count == want_count, f"got={got_count}")
        self._still_works(sc, f"after the update to {self.v2}", auth, spool["id"], self.v2)
        run.check(sc, "after the update: the same modules are on", fx.read_cfg().get("modules") == modules_before,
                  str(fx.read_cfg().get("modules")))
        owned_after = self._owned_state(auth)
        run.check(sc, "after the update: the printer, the General setting and the intake-history record are unchanged",
                  owned_after == owned_before, f"before {json.dumps(owned_before)} after {json.dumps(owned_after)}")
        self._console_page(sc)
        self._retained_backup(sc, "backup-before-cross-tag-rollback")
        r = self._update("--rollback", name="cross-tag-rollback", timeout=3600)
        run.check(sc, f"this checkout's rollback restores {old}", r.returncode == 0 and fx.installed_version() == old,
                  r.stdout[-1500:] + r.stderr[-800:])
        rb_descs = self._installed_unit_descriptions()
        run.check(sc, f"after the rollback: installed units' Description lines match {old}",
                  rb_descs == old_descs, f"before={old_descs} after={rb_descs}")
        self._still_works(sc, f"after the rollback to {old}", auth, spool["id"], old)
        r = run.sh([fk, "update", "--check"], name="cross-tag-check")
        run.check(sc, f"{old} still runs its own commands after the rollback", r.returncode == 0, r.stdout + r.stderr)

    # ---- h) storage locations: the old release's five settings become storage.xml and place the same spools
    def _save_cfg(self, cfg: dict) -> None:
        """config.json as the kit's own config.save writes it (mode, owner and the web unit's read ACL stay as the
        kit leaves them; write_cfg's plain replace drops that ACL)."""
        r = fx.root_python(f"import json\nfrom spoolwarden import config\nconfig.save(json.loads({json.dumps(cfg)!r}))")
        if r.returncode:
            raise fx.Fail(f"cannot save config.json through the kit: {r.stderr[-400:]}")

    def _old_settings(self, sc: str, tag: str, variant: dict) -> None:
        """A variant's settings on the old release: `config set` for the five it knows, then the six keys written
        as they are (sealed_location has no `config set` key, and the old command line may trim a prefix of spaces)."""
        run = self.run
        refused = []
        for key, value in se.cli_args(variant):
            r = run.sh(["/usr/local/bin/filament-kit", "config", "set", key, value], name=f"old-config-set-{key}")
            if r.returncode:
                refused.append(f"{key}: {(r.stdout + r.stderr).strip()[-120:]}")
        cli_only = se.old_keys_of(fx.read_cfg())
        want = se.old_keys_of(se.cfg_with(fx.read_cfg(), variant))
        self._save_cfg(se.cfg_with(fx.read_cfg(), variant))
        trimmed = sorted(k for k in want if cli_only.get(k) != want[k] and k != "sealed_location")
        print(f"  (info: {tag} `config set` took {5 - len(refused)} of 5 settings; refused: {refused or 'none'}; "
              f"not as given: {trimmed or 'none'}; the six keys were then written as given)", flush=True)
        run.check(sc, f"{tag}: {variant['name']}: the six old keys are in config.json as set",
                  se.old_keys_of(fx.read_cfg()) == want, f"{se.old_keys_of(fx.read_cfg())} != {want}")

    def _add_fixed(self, auth: dict, items: list[dict]) -> tuple[list[tuple[str, int, str]], list[int]]:
        """Add the fixed list one item at a time through the kit API; (placements read back from the inventory, spool ids)."""
        places, ids = [], []
        for it in items:
            code, added = fx.jhttp("POST", f"{fx.KIT}/api/intake/add", headers=auth, body={"items": [it], "dry_run": False})
            if code != 200 or not isinstance(added, dict) or len(added.get("spool_ids") or []) != it["count"]:
                raise fx.Fail(f"adding {it['name']} failed: {code} {added}")
            for n, sid in enumerate(added["spool_ids"], 1):
                c, sp = fx.inventory("GET", f"/spool/{sid}")
                if c != 200 or not isinstance(sp, dict):
                    raise fx.Fail(f"cannot read spool {sid} from the inventory: {c}")
                places.append((it["name"], n, sp.get("location") or ""))
                ids.append(sid)
        return places, ids

    @staticmethod
    def _delete_spools(ids: list[int]) -> None:
        for sid in ids:
            code, _ = fx.inventory("PATCH", f"/spool/{sid}", {"archived": True})
            if code != 200:
                raise fx.Fail(f"cannot archive spool {sid} in the inventory: {code}")

    @staticmethod
    def _owner_mode(path: Path) -> tuple[str, str, int]:
        """(owner, group, mode) of a file or folder."""
        r = subprocess.run(["stat", "-c", "%U %G %a", str(path)], capture_output=True, text=True)
        return se.parse_stat(r.stdout)

    def _storage_file_check(self, sc: str, when: str) -> None:
        """storage.xml is in the Hub's state folder, owned like it, mode 644 and read by the web unit's user; and
        nothing of storage is in /etc."""
        run = self.run
        f = fx.STATE / "storage.xml"
        if not fx.wait_for(lambda: f.is_file(), 60, 1, str(f)):
            run.check(sc, f"{when}: storage.xml exists in {fx.STATE}", False, str(f))
            return
        problems = se.state_file_problems(self._owner_mode(fx.STATE), self._owner_mode(f))
        run.check(sc, f"{when}: storage.xml is in the state folder with its owner and group and mode 644",
                  not problems, f"{problems}; storage.xml {self._owner_mode(f)}; state {self._owner_mode(fx.STATE)}")
        r = subprocess.run(["runuser", "-u", "filament-kit-web", "--", "cat", str(f)], capture_output=True, text=True)
        run.check(sc, f"{when}: the web unit's user can read it", r.returncode == 0 and "<storage" in r.stdout,
                  r.stderr[-300:])
        run.check(sc, f"{when}: there is no storage.xml in {fx.ETC}", not (fx.ETC / "storage.xml").exists())

    @staticmethod
    def _hub_main_pid() -> str:
        r = subprocess.run(["systemctl", "show", "-p", "MainPID", "--value", "filament-kit.service"],
                           capture_output=True, text=True)
        return r.stdout.strip()

    def _hub_did_not_crash_loop(self, sc: str, what: str) -> None:
        """The upgrade crash-loop: the Hub's user cannot write /etc (read-only to it), and its start must not fail."""
        run = self.run
        r = subprocess.run(["runuser", "-u", "filament-kit", "--", "touch", str(fx.ETC / "e2e-probe")],
                           capture_output=True, text=True)
        run.check(sc, f"{what}: /etc/filament-kit is not writable by the Hub's user (the case that crash-looped)",
                  r.returncode != 0, r.stdout + r.stderr)
        n = subprocess.run(["systemctl", "show", "-p", "NRestarts", "--value", "filament-kit.service"],
                           capture_output=True, text=True).stdout.strip()
        run.check(sc, f"{what}: the Hub service has not restarted since its start (no crash loop)", n == "0",
                  f"NRestarts={n!r}")

    def _root_locations_add(self, sc: str, what: str, auth: dict) -> None:
        """`sudo spoolwarden locations add`: root writes the file itself, with the Hub's owner and mode, and the
        RUNNING Hub (same process, no restart) answers with the new location."""
        run = self.run
        sw = "/usr/local/bin/spoolwarden"
        pid = self._hub_main_pid()
        r = run.sh([sw, "locations", "add", "E2E extra shelf"], name="locations-add-root")
        run.check(sc, f"{what}: `sudo spoolwarden locations add` succeeds", r.returncode == 0,
                  r.stdout + r.stderr[-400:])
        self._storage_file_check(sc, f"{what}: after `locations add` as root")
        got = fx.wait_for(
            lambda: (lambda c: c if c[0] == 200 and "E2E extra shelf" in [
                x["name"] for x in c[1].get("locations", [])] else None)(self._storage_view(auth)),
            15,
            1,
        )
        run.check(sc, f"{what}: the running Hub lists the new location at once (GET api/storage, no restart)",
                  bool(got), str(self._storage_view(auth))[:400])
        run.check(sc, f"{what}: the Hub is the same process (it was not restarted)",
                  bool(pid) and pid != "0" and self._hub_main_pid() == pid,
                  f"before {pid}, after {self._hub_main_pid()}")
        r = run.sh([sw, "locations", "remove", "E2E extra shelf", "--yes"], name="locations-remove-root")
        run.check(sc, f"{what}: `locations remove` puts the list back", r.returncode == 0,
                  r.stdout + r.stderr[-400:])

    def _backup_rollback_checks(self, sc: str, tag: str, what: str, variant: dict, auth: dict, repo: str) -> None:
        """The backup holds storage.xml; a restore of a backup without it migrates from the restored config; a
        rollback leaves it and the update after it does not migrate again."""
        run, fk = self.run, "/usr/local/bin/filament-kit"
        f = fx.STATE / "storage.xml"
        out = run.work / f"backup-h-{tag}"
        out.mkdir(exist_ok=True)
        r = run.sh([fk, "backup", "create", "--out", str(out)], name=f"storage-backup-with-{tag}")
        with_zip = sorted(out.glob("filament-kit-backup-*.zip"))
        names = zipfile.ZipFile(with_zip[-1]).namelist() if with_zip else []
        run.check(sc, f"{what}: the backup holds storage.xml",
                  r.returncode == 0 and "files/var/lib/filament-kit/storage.xml" in names, (r.stdout + r.stderr)[-400:])
        f.unlink()                                                    # a backup made without it, as an older kit's
        r = run.sh([fk, "backup", "create", "--out", str(out)], name=f"storage-backup-without-{tag}")
        zips = sorted(set(out.glob("filament-kit-backup-*.zip")) - set(with_zip))
        names = zipfile.ZipFile(zips[-1]).namelist() if zips else []
        run.check(sc, f"{what}: a backup made without storage.xml does not hold it",
                  r.returncode == 0 and bool(zips) and "files/var/lib/filament-kit/storage.xml" not in names,
                  (r.stdout + r.stderr)[-400:])
        if not zips:
            return
        r = run.sh([fk, "restore", "--yes", str(zips[-1])], name=f"storage-restore-without-{tag}", timeout=3600)
        run.check(sc, f"{what}: restoring it succeeds", r.returncode == 0 and "Restored." in r.stdout,
                  (r.stdout + r.stderr)[-800:])
        self._wait_kit()
        self._storage_file_check(sc, f"{what}: after restoring a backup without storage.xml (migrated at the start)")
        code, view = self._storage_view(auth)
        rows = view.get("locations") if isinstance(view, dict) else None
        problems = se.structure_problems(rows, variant) if isinstance(rows, list) else ["no list"]
        run.check(sc, f"{what}: the list migrated from the restored config is the settings' list", not problems,
                  f"{problems} {str(view)[:600]}")
        # rollback: the old release ignores the file; the update after it must not migrate again
        before = f.read_bytes() if f.exists() else b""
        self._retained_backup(sc, f"backup-before-storage-rollback-{tag}")
        r = self._update("--rollback", name=f"storage-rollback-{tag}", timeout=3600)
        run.check(sc, f"{what}: the rollback restores {tag}'s release",
                  r.returncode == 0 and fx.installed_version() != self.v2, (r.stdout + r.stderr)[-800:])
        run.check(sc, f"{what}: the rollback leaves storage.xml as it was", f.exists() and f.read_bytes() == before)
        r = run.sh(["/usr/local/bin/filament-kit", "config", "set", "locations", "Rolled back shelf"],
                   name=f"storage-old-config-set-{tag}")
        run.check(sc, f"{what}: the old release still edits its own `locations` key", r.returncode == 0,
                  (r.stdout + r.stderr)[-300:])
        cfg = fx.read_cfg()
        cfg["updates"] = {"api": self.rel.api, "repo": repo}
        self._save_cfg(cfg)
        r = self._update(name=f"storage-update-again-{tag}", timeout=3600)
        run.check(sc, f"{what}: updating again installs {self.v2}",
                  r.returncode == 0 and fx.installed_version() == self.v2, (r.stdout + r.stderr)[-800:])
        self._wait_kit()
        run.check(sc, f"{what}: the update after the rollback did not migrate again (storage.xml unchanged)",
                  f.exists() and f.read_bytes() == before)
        code, view = self._storage_view(auth)
        run.check(sc, f"{what}: the list does not hold the key edited while rolled back",
                  code == 200 and "Rolled back shelf" not in [x["name"] for x in view.get("locations", [])],
                  str(view)[:400])

    def _storage_view(self, auth: dict) -> tuple[int, object]:
        return fx.jhttp("GET", f"{fx.KIT}/api/storage", headers=auth)

    def _previous_native(self, sc: str, old: str) -> None:
        """An older release installs with its own inventory program (0.7.7 defaults to it); its own migration then makes the
        inventory native, so the update under test starts from a native Hub. The migration needs the Hub up first."""
        fx.wait_for(lambda: fx.jhttp("GET", f"{fx.KIT}/api/info")[0] == 200 or None, 120, 2, "the Hub API")
        r = fx.make_previous_native(self.run)
        self.run.check(sc, f"{old}: its own migration makes the inventory native", r.returncode == 0,
                       r.stdout[-800:] + r.stderr[-800:])
        if r.returncode:
            raise fx.Fail("the previous release could not be made native; see the log")

    def _wait_kit(self) -> None:
        fx.wait_for(lambda: fx.jhttp("GET", f"{fx.KIT}/api/info")[0] == 200 or None, 90, 2, "the kit API")

    def _migrated_checks(self, sc: str, what: str, variant: dict, auth: dict, old_places: list) -> list[int]:
        """The list as the new release answers it for a variant: its structure, and the fixed list added again going to
        the same places. Returns the spool ids it added (the caller removes them)."""
        run = self.run
        code, view = self._storage_view(auth)
        rows = view.get("locations") if isinstance(view, dict) else None
        run.check(sc, f"{what}: GET api/storage answers the list", code == 200 and isinstance(rows, list), f"{code} {view}")
        if not isinstance(rows, list):
            raise fx.Fail("no storage list")
        problems = se.structure_problems(rows, variant)
        run.check(sc, f"{what}: the migrated list holds the roles, the PLA place and the containers", not problems,
                  f"{problems} {json.dumps(rows)[:1500]}")
        texts = se.location_texts(rows)
        run.check(sc, f"{what}: every place the old release used is a location or a container of the list",
                  all(loc in texts for _, _, loc in old_places), str(sorted({loc for _, _, loc in old_places} - texts)))
        places, ids = self._add_fixed(auth, se.fixed_spools())
        diffs = se.compare_placements(old_places, places)
        run.check(sc, f"{what}: the fixed list ({len(places)} spools) goes to the same places and container names",
                  not diffs, "; ".join(diffs))
        return ids

    def _web_unit_first(self, sc: str, what: str, auth: dict) -> None:
        """The first migration when the web unit is the first to read the list: the Hub is stopped and storage.xml
        removed (the state right after an update, before the Hub has started), the web unit restarted and asked. The
        web unit may not write /etc: it answers from the old keys in memory, the same list; the Hub, started after it,
        writes the file."""
        run = self.run
        f = fx.STATE / "storage.xml"
        code, before = self._storage_view(auth)
        run.sh(["systemctl", "stop", "filament-kit.service"], name="stop-hub")
        f.unlink(missing_ok=True)
        run.sh(["systemctl", "restart", "filament-kit-web.service"], name="restart-web")
        up = fx.wait_for(lambda: fx.http("GET", f"{fx.WEB}/health")[0] == 200 or None, 60, 1, "the web unit's /health")
        run.check(sc, f"{what}: web unit first: it is up while the Hub is stopped and storage.xml is gone",
                  bool(up) and not f.exists())
        wcode, wview = fx.jhttp("GET", f"{fx.WEB}/intake/api/storage")
        run.check(sc, f"{what}: web unit first: GET intake/api/storage answers with no storage.xml (list in memory)",
                  wcode == 200 and isinstance(wview, dict), f"{wcode} {str(wview)[:400]}")
        run.check(sc, f"{what}: web unit first: it is the same list the Hub answered (names, roles, how full)",
                  code == 200 and wview == before, f"web {json.dumps(wview)[:900]} hub {json.dumps(before)[:900]}")
        run.check(sc, f"{what}: web unit first: it wrote no storage.xml (it cannot write the state folder)", not f.exists(), str(f))
        run.sh(["systemctl", "start", "filament-kit.service"], name="start-hub")
        self._wait_kit()
        self._storage_file_check(sc, f"{what}: web unit first, then the Hub starts")
        code2, after = self._storage_view(auth)
        run.check(sc, f"{what}: web unit first: the Hub's list from the file is the one the web unit answered",
                  code2 == 200 and after == wview, f"hub {json.dumps(after)[:900]} web {json.dumps(wview)[:900]}")

    def h_storage(self, sc="h") -> None:
        if not self.storage_previous:
            raise fx.Skip("no --storage-previous tag given")
        for tag in self.storage_previous:
            self._storage_pair(sc, tag)

    def _storage_pair(self, sc: str, tag: str) -> None:
        run, rel = self.run, self.rel
        fk, sw = "/usr/local/bin/filament-kit", "/usr/local/bin/spoolwarden"
        print(f"\n  -- storage: {tag} -> this checkout ({self.v2})", flush=True)
        if fx.nothing_installed():
            fx.uninstall(run, rel, f"uninstall-before-storage-{tag}")
        self.foreign_install = True                 # from here the host holds the old tag's build, then v2
        left = fx.nothing_installed()
        run.check(sc, f"{tag}: starts from a host with no kit on it", not left, ", ".join(left))
        tree, old, dist = rel.build_previous(tag)
        if fx.version_tuple(old) >= fx.version_tuple(self.v2):
            raise fx.Fail(f"{tag} is {old}, not older than this checkout's {self.v2}")
        if fx.version_tuple(old) < fx.NATIVE_SINCE:
            raise fx.Skip(f"{tag} is {old}: older than the first release with a native inventory "
                          f"({'.'.join(map(str, fx.NATIVE_SINCE))}); this harness has no native baseline for it")
        repo = f"e2e/storage-{tag}"
        rel.publish(old, repo=repo, dist=dist)
        if rel.server is None:
            rel.serve()
        r = run.sh(["bash", str(tree / "get.sh"), "--api", rel.api, "--repo", repo, "--modules",
                    fx.PREVIOUS_MODULES, "--set", f"web.public_url={fx.PUBLIC_URL}"],
                   name=f"get-storage-{tag}", timeout=3600)
        run.check(sc, f"{tag}'s own get.sh installs {old}", r.returncode == 0 and fx.installed_version() == old,
                  r.stdout[-1500:] + r.stderr[-800:])
        if r.returncode:
            raise fx.Fail("install of the old release failed; see the log")
        self._previous_native(sc, old)
        fx.wait_for(lambda: fx.jhttp("GET", f"{fx.KIT}/api/info")[0] == 200 or None, 90, 2, "the kit API")
        r = fx.kit_python("from spoolwarden import pairing; print(pairing.issue('e2e').code)")
        code, body = fx.jhttp("POST", f"{fx.KIT}/api/pair", body={"code": r.stdout.strip()})
        if code != 200 or not isinstance(body, dict) or not body.get("token"):
            raise fx.Fail(f"pairing on {old} refused: {code}")
        auth = {"Authorization": f"Bearer {body['token']}"}
        fx.wait_for(lambda: fx.inventory("GET", f"/info")[0] == 200 or None, 120, 2, "the inventory")
        run.check(sc, f"{tag}: the old release has no storage.xml", not (fx.ETC / "storage.xml").exists())
        # the old release places the fixed list under each variant's settings; the main variant's spools stay
        items = se.fixed_spools()
        old_places: dict[str, list] = {}
        main_ids: list[int] = []
        for v in se.variants_main_last():
            self._old_settings(sc, tag, v)
            places, ids = self._add_fixed(auth, items)
            diffs = se.compare_placements(se.old_rule(items, v), places)
            run.check(sc, f"{tag}: {v['name']}: the old release places the {len(places)} spools by its own rule "
                      f"(the harness's oracle)", not diffs, f"{'; '.join(diffs)} {places}")
            old_places[v["name"]] = places
            if v["main"]:
                main_ids = ids
            else:
                self._delete_spools(ids)
        main = next(v for v in se.VARIANTS if v["main"])
        keys_before = se.old_keys_of(fx.read_cfg())
        cfg = fx.read_cfg()
        cfg["updates"] = {"api": rel.api, "repo": repo}
        self._save_cfg(cfg)
        rel.publish(self.v2, repo=repo)
        r = self._update(name=f"storage-update-{tag}", timeout=3600)
        run.check(sc, f"{tag}'s own updater installs {self.v2}", r.returncode == 0 and fx.installed_version() == self.v2,
                  r.stdout[-1500:] + r.stderr[-800:])
        if r.returncode:
            j = subprocess.run(["journalctl", "-u", "filament-kit.service", "-n", "60", "--no-pager"],
                               capture_output=True, text=True).stdout
            print("  (the Hub's journal after the failed update)\n" + j[-6000:], flush=True)
            raise fx.Fail("the update failed; see the log")
        act = fx.wait_for(
            lambda: (lambda a: a if set(a.values()) == {"active"} else None)(
                fx.units_active(*fx.HUB_UNITS)
            ),
            90,
            2,
        )
        run.check(sc, f"{tag} -> {self.v2}: services active after the update", bool(act))
        self._wait_kit()
        what = f"{tag} -> {self.v2}: {main['name']}"
        # the upgrade itself: the Hub's first start of this version writes the file
        self._storage_file_check(sc, what)
        self._hub_did_not_crash_loop(sc, what)
        run.check(sc, f"{what}: the six old keys are still in config.json, untouched",
                  se.old_keys_of(fx.read_cfg()) == keys_before, f"{se.old_keys_of(fx.read_cfg())} != {keys_before}")
        code, view = self._storage_view(auth)
        rows = view.get("locations") if isinstance(view, dict) else None
        run.check(sc, f"{what}: GET api/storage answers the migrated list", code == 200 and isinstance(rows, list),
                  f"{code} {view}")
        if not isinstance(rows, list):
            raise fx.Fail("no storage list after the update")
        problems = se.structure_problems(rows, main)
        run.check(sc, f"{what}: the list holds the roles, the PLA place and the containers", not problems,
                  f"{problems} {json.dumps(rows)[:1500]}")
        want_used = se.expected_used(rows, old_places[main["name"]])
        got_used = {row["name"]: row["used"] for row in rows}
        run.check(sc, f"{what}: the spools the old release placed are counted in the right locations (how full)",
                  want_used == got_used, f"expected {want_used}, answered {got_used}")
        texts = se.location_texts(rows)
        run.check(sc, f"{what}: every place the old release used is a location or a container of the list",
                  all(loc in texts for _, _, loc in old_places[main["name"]]),
                  str(sorted({loc for _, _, loc in old_places[main["name"]]} - texts)))
        r = run.sh([sw, "locations", "--json"], name=f"locations-json-{tag}")
        try:
            cli_view = json.loads(r.stdout)
        except ValueError:
            cli_view = None
        run.check(sc, f"{what}: `spoolwarden locations --json` lists the same as GET api/storage",
                  r.returncode == 0 and cli_view == view, f"rc {r.returncode} {r.stdout[-600:]} {r.stderr[-300:]}")
        for key, _ in se.cli_args(main):
            r = run.sh([fk, "config", "set", key, "Changed"], name=f"old-key-set-{key}")
            said = r.stdout + r.stderr
            run.check(sc, f"{what}: `config set {key}` is refused",
                      r.returncode != 0 and "storage locations are a list now" in said, f"rc {r.returncode} {said[-300:]}")
        run.check(sc, f"{what}: the refused `config set` changed nothing in config.json",
                  se.old_keys_of(fx.read_cfg()) == keys_before)
        # the spools came through the upgrade; now the list added again on empty shelves
        self._delete_spools(main_ids)
        ids = self._migrated_checks(sc, what, main, auth, old_places[main["name"]])
        self._root_locations_add(sc, what, auth)
        self._web_unit_first(sc, what, auth)
        self._delete_spools(ids)
        # the other variants: their old keys put back in config.json, no storage.xml, the Hub restarted (first start)
        for v in (x for x in se.VARIANTS if not x["main"]):
            self._save_cfg(se.cfg_with(fx.read_cfg(), v))
            (fx.STATE / "storage.xml").unlink(missing_ok=True)
            run.sh(["systemctl", "restart", "filament-kit.service"], name=f"restart-hub-{tag}")
            self._wait_kit()
            where = f"{tag} -> {self.v2}: {v['name']}"
            self._storage_file_check(sc, where)
            ids = self._migrated_checks(sc, where, v, auth, old_places[v["name"]])
            self._delete_spools(ids)
        last = [x for x in se.VARIANTS if not x["main"]][-1]
        self._backup_rollback_checks(sc, tag, f"{tag} -> {self.v2}: {last['name']}", last, auth, repo)

    # ---- g) a backup zip brings the kit back on a wiped, freshly installed machine
    def _kit_state(self, auth: dict) -> dict:
        """What has to be the same after a restore, as the kit's own API, the inventory and its files answer it."""
        out: dict = {"modules": sorted(k for k, v in (fx.read_cfg().get("modules") or {}).items() if v)}
        out["cert"] = hashlib.sha256((fx.ETC / "cert.pem").read_bytes()).hexdigest() if (fx.ETC / "cert.pem").exists() else None
        code, spools = fx.jhttp("GET", f"{fx.KIT}/api/spools", headers=auth)
        out["paired"] = code
        out["spools"] = sorted(s.get("id") for s in spools.get("spools", [])) if isinstance(spools, dict) else spools
        code, tag = fx.jhttp("GET", f"{fx.KIT}/api/tags/{fx.UID}", headers=auth)
        out["tag"] = (code, (tag or {}).get("spool", {}).get("id") if isinstance(tag, dict) else None)
        code, printers = fx.jhttp("GET", f"{fx.KIT}/api/printers", headers=auth)
        out["printers"] = sorted(p.get("id") for p in printers.get("printers", [])) if isinstance(printers, dict) else code
        return out

    def g_backup_restore(self, sc="g") -> None:
        run, rel = self.run, self.rel
        if self.token is None or self.spool is None:
            raise fx.Skip("needs the pairing and the spool of scenario d")
        auth = {"Authorization": f"Bearer {self.token}"}
        fk = "/usr/local/bin/filament-kit"
        version = fx.installed_version()
        r = fx.root_python("from spoolwarden import setup_code, trusted\n"
                           "print(setup_code.ensure())\nprint(trusted.add('e2e browser', '192.0.2.20')[1])")
        lines = r.stdout.split()
        if r.returncode or len(lines) != 2:
            raise fx.Fail(f"cannot read the setup code or trust a computer: {r.stderr[-400:]}")
        code, trust = lines
        before = self._kit_state(auth)
        run.check(sc, "before: paired, the spool and its tag answer", before["paired"] == 200 and
                  self.spool["id"] in (before["spools"] or []) and before["tag"][0] == 200, json.dumps(before))
        out_dir = run.work / "backup-g"
        out_dir.mkdir(exist_ok=True)
        r = run.sh([fk, "backup", "create", "--out", str(out_dir)], name="backup-create")
        zips = sorted(out_dir.glob("filament-kit-backup-*.zip"))
        run.check(sc, "sudo spoolwarden backup create writes one standard zip",
                  r.returncode == 0 and len(zips) == 1 and zipfile.is_zipfile(zips[0]), r.stdout + r.stderr[-600:])
        if not zips:
            raise fx.Fail("no backup zip")
        with zipfile.ZipFile(zips[0]) as zf:
            names = zf.namelist()
        run.check(sc, "the zip holds the manifest, the inventory store and the kit's folders",
                  {"manifest.xml", "files/etc/filament-kit/config.json",
                   "files/etc/filament-kit/cert.pem", "files/var/lib/filament-kit/devices.json"} <= set(names)
                  and any(n.endswith("inventory.db") for n in names) and any(n.endswith("inventory-meta.db") for n in names),
                  str(names[:40]))
        fx.uninstall(run, rel, "uninstall-before-restore")
        left = fx.nothing_installed()
        run.check(sc, "the machine is wiped (uninstall --purge)", not left, ", ".join(left))
        r = rel.get_sh(["--repo", fx.OWNER_REPO, "--version", version, "--modules", "server"],
                       "get-fresh-for-restore")
        run.check(sc, f"a fresh install of {version} (server)", r.returncode == 0, r.stderr[-1500:])
        if r.returncode:
            raise fx.Fail("the fresh install failed")
        fresh = self._kit_state(auth)
        run.check(sc, "the fresh install does not know the phone", fresh["paired"] == 401, json.dumps(fresh))
        r = run.sh([fk, "restore", "--yes", str(zips[0])], name="restore", timeout=3600)
        run.check(sc, "sudo spoolwarden restore --yes <zip> succeeds", r.returncode == 0 and "Restored." in r.stdout,
                  r.stdout[-2500:] + r.stderr[-1500:])
        act = fx.wait_for(
            lambda: (lambda a: a if set(a.values()) == {"active"} else None)(
                fx.units_active(*fx.HUB_UNITS)
            ),
            120,
            2,
        )
        run.check(sc, "after the restore: inventory, filament-kit and filament-kit-web active", bool(act),
                  str(fx.units_active(*fx.HUB_UNITS)))
        fx.wait_for(lambda: fx.jhttp("GET", f"{fx.KIT}/api/info")[0] == 200 or None, 90, 2)
        after = fx.wait_for(lambda: (lambda s: s if s["paired"] == 200 else None)(self._kit_state(auth)), 90, 2) \
            or self._kit_state(auth)
        for key, what in (("modules", "the same modules"), ("cert", "the same certificate (phones pair as before)"),
                          ("paired", "the phone's token works without pairing again"), ("spools", "the same spools"),
                          ("tag", "the tag finds its spool"), ("printers", "the same printers")):
            run.check(sc, f"after the restore: {what}", after[key] == before[key],
                      f"before {before[key]!r}, after {after[key]!r}")
        r = fx.root_python("import sys\nfrom spoolwarden import setup_code, trusted\n"
                           f"print(bool(setup_code.check({code!r})), trusted.status({trust!r})['trusted'])")
        run.check(sc, "after the restore: the same setup code, and the trusted computer is still trusted",
                  r.stdout.split() == ["True", "True"], r.stdout + r.stderr[-400:])
        st = run.sh([fk, "status"], name="status-after-restore")
        run.check(sc, "spoolwarden status exits 0", st.returncode == 0, st.stdout[-1500:])
        kept = sorted(Path("/var/backups/filament-kit").glob("pre-restore-*.zip"))
        run.check(sc, "what the fresh install had is kept as a pre-restore zip", len(kept) == 1, str(kept))
        if self.printer is not None:
            code_, plist = fx.wait_for(
                lambda: (lambda c: c if c[0] == 200 and c[1].get("printers") else None)(
                    fx.jhttp("GET", f"{fx.KIT}/api/printers", headers=auth)
                ),
                60,
                2,
            ) or (0, {})
            run.check(sc, "after the restore: the printer is back in the kit", code_ == 200 and
                      fx.SERIAL in [p.get("id") for p in plist.get("printers", [])], str(plist)[:400])

    # ---- i) the installer's port: 443 when free, 8710 when taken
    def i_install_port(self, sc="i") -> None:
        rel, run = self.rel, self.run
        self._v1_on_server()
        args = ["--repo", fx.OWNER_REPO, "--version", self.v1, "--modules", "server,printers"]
        dropin = Path("/etc/systemd/system/filament-kit.service.d/port.conf")
        self.release443()
        try:
            self._i_scenario(sc, args, dropin)
        finally:
            self.hold443()

    def _i_scenario(self, sc: str, args: list[str], dropin: Path) -> None:
        rel, run = self.rel, self.run

        # 1. a fresh install, 443 free: the Hub takes 443, with the capability drop-in
        r = rel.get_sh(args, "port-free-install")
        run.check(sc, "443 free: get.sh installs the Hub with no question", r.returncode == 0,
                  r.stdout[-1500:] + r.stderr[-800:])
        if r.returncode:
            raise fx.Fail("install failed; see the log")
        self.installed = True
        cfg = fx.read_cfg()
        run.check(sc, "443 free: config.json holds port 443", cfg.get("port") == 443, str(cfg.get("port")))
        run.check(sc, "443 free: the unit's capability drop-in is written",
                  dropin.is_file() and "AmbientCapabilities=CAP_NET_BIND_SERVICE" in dropin.read_text(), str(dropin))
        code, info = fx.wait_for(
            lambda: (lambda c: c if c[0] == 200 else None)(fx.jhttp("GET", "https://127.0.0.1:443/api/info")),
            90,
            2,
            "the kit API on 443",
        ) or (0, None)
        run.check(sc, "443 free: the Hub answers on https://127.0.0.1:443", code == 200, str(info))
        caps = fx.hub_caps()
        run.check(sc, "443 free: the Hub has only CAP_NET_BIND_SERVICE and NoNewPrivileges",
                  caps.get("CapEff") == caps.get("CapBnd") == caps.get("CapAmb") == fx.CAP_NET_BIND_SERVICE_BIT
                  and caps.get("NoNewPrivs") == 1, str(caps))
        fr = fx.STATE / "firstrun.xml"
        run.check(sc, "443 free: firstrun.xml is in the state folder, owned by the Hub's user, panel not hidden",
                  fr.is_file() and 'hidden="false"' in fr.read_text() and fx._user_name(fr.stat().st_uid) == "filament-kit",
                  fr.read_text() if fr.is_file() else "missing")
        advert = Path("/etc/avahi/services/filament-kit.service")
        run.check(sc, "443 free: the network advert carries port 443",
                  advert.is_file() and "<port>443</port>" in advert.read_text(), str(advert))
        code, _ = fx.http("GET", "https://127.0.0.1:443/setup")
        run.check(sc, "443 free: the setup page is served on 443", code == 200, str(code))

        # 2. a fresh install with 443 taken: 8710, no drop-in, and the line that says so
        fx.uninstall(run, rel, "port-free-uninstall")
        run.check(sc, "443 free: the uninstall leaves nothing", not fx.nothing_installed(), ", ".join(fx.nothing_installed()))
        self.hold443()                               # another web server on this machine
        r = rel.get_sh(args, "port-taken-install")
        run.check(sc, "443 taken: get.sh installs the Hub with no question", r.returncode == 0,
                  r.stdout[-1500:] + r.stderr[-800:])
        if r.returncode:
            raise fx.Fail("install failed; see the log")
        out = r.stdout + r.stderr
        run.check(sc, "443 taken: the installer says the Hub uses 8710",
                  "Port 443 is in use on this machine, so the Hub uses port 8710." in out, out[-800:])
        cfg = fx.read_cfg()
        run.check(sc, "443 taken: config.json holds port 8710", cfg.get("port") == 8710, str(cfg.get("port")))
        run.check(sc, "443 taken: no capability drop-in", not dropin.exists(), str(dropin))
        code, info = fx.wait_for(
            lambda: (lambda c: c if c[0] == 200 else None)(fx.jhttp("GET", f"{fx.KIT}/api/info")),
            90,
            2,
            "the kit API on 8710",
        ) or (0, None)
        run.check(sc, "443 taken: the Hub answers on 8710", code == 200, str(info))
        caps = fx.hub_caps()
        run.check(sc, "443 taken: the Hub keeps empty capability sets and NoNewPrivileges",
                  caps.get("CapEff") == caps.get("CapBnd") == caps.get("CapAmb") == 0
                  and caps.get("NoNewPrivs") == 1, str(caps))
        run.check(sc, "443 taken: the other listener still holds 443", fx.ss_listening(443), "443 is not listening")
        self.release443()

        # 3. an apply does not move an existing Hub: the port stays 8710 although 443 is free now
        r = run.sh(["/usr/local/bin/spoolwarden", "modules", "apply"], name="port-reapply", timeout=1800)
        run.check(sc, "an apply with 443 free does not move an existing Hub",
                  r.returncode == 0 and fx.read_cfg().get("port") == 8710, r.stdout[-800:] + r.stderr[-400:])
