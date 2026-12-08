"""Native-install end-to-end scenarios V1-V3, V6 and V6b (plan 7.1): fresh native installs, and a previous native release updated
(or failed to update).

Every install of this checkout names no old-inventory module. The scenarios that import from the fixture (V5, V7, V8) are in
scenarios_import.py. The commands used are the ones of INTERFACES-wave1.md and INTERFACES-wave1-builder2.md section 3.
"""
from __future__ import annotations

import os
import re
import select
import signal
import subprocess
import time
from pathlib import Path

from tools.e2e import fixtures as fx

CLI = "/usr/local/bin/spoolwarden"           # the Hub's command
GUIDED_ANSWERS = (
    (r"Guided Setup\)\? \[[Yy]/[Nn]\] $", "n"),       # "Finish setting up in your browser?": no, ask here
    (r"Install mode: .*\[1\] $", "1"),                # the install mode menu: server
    (r"Port for the Hub \[\d+\]: $", ""),             # the run holds 443, so the installer asks which port: the offered one
    (r"phone app \(any text\) \[.*\]: $", ""),        # the Hub's display name: the host name offered
    (r"default storage locations\? \[Y/n\]: $", ""),   # first-time setup: the default storage
    (r"\(or s to skip\) $", "s"),                      # the Android app install step: skipped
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
    import pty      # here, not at the top: pty needs termios (POSIX), and tools.e2e is also loaded on Windows by tests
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


FINAL_EXEC = "\nexec /usr/local/bin/spoolwarden modules apply"     # install.sh's last command: it replaces the shell, so nothing after it runs


def break_install(copy: Path) -> None:
    """Make the install.sh of the release tree `copy` fail after the program install: the failure goes in before its final
    exec (a line appended after the exec would never run)."""
    path = copy / "install" / "install.sh"
    head, tail = path.read_text(encoding="utf-8").rsplit(FINAL_EXEC, 1)
    path.write_text(head + '\necho "e2e: forced failure after the program install" >&2\nexit 1' + FINAL_EXEC + tail,
                    encoding="utf-8", newline="\n")


def guided_args(api: str, version: str) -> list[str]:
    """The get.sh arguments of V1's main leg: no --modules and no --set (either one makes install.sh skip its questions), so
    the installer asks and GUIDED_ANSWERS answers: the browser question, the install mode, the port, name, storage, app step."""
    return ["--api", api, "--repo", fx.OWNER_REPO, "--version", version]


class NativeScenariosMixin:
    """V1-V3, V6 and V6b with the helpers the import scenarios share, mixed into E2E."""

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
        """Nothing of the old inventory on the host, native in the config, no old-inventory row in status."""
        run = self.run
        left = fx.old_inventory_leftovers()
        run.check(sc, f"{what}: no old-inventory user, path, unit or download", not left, ", ".join(left))
        cfg = fx.read_cfg()
        on = {k for k, v in (cfg.get("modules") or {}).items() if v}
        run.check(sc, f"{what}: the config has no {fx.OLD_NAME} module and names the native inventory",
                  fx.OLD_NAME not in on and (cfg.get("inventory_backend") == "native" or not expect_inventory),
                  f"modules {sorted(on)} backend {cfg.get('inventory_backend')!r}")
        st = self._cli("status", name="status-native")
        run.check(sc, f"{what}: status exits 0 and has no old-inventory row",
                  st.returncode == 0 and not fx.names_old_inventory(st.stdout + st.stderr), st.stdout[-1500:])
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
        code, text = run_in_pty(["bash", str(self.rel.tree / "get.sh"), *guided_args(self.rel.api, self.v1)], env=env, timeout=3600)
        (run.logs / "v1-guided-install.log").write_text(text, encoding="utf-8")
        run.check(sc, "the guided install on a terminal finishes", code == 0, text[-1500:])
        run.check(sc, "the guided install's transcript never names the old inventory",
                  not fx.names_old_inventory(text), "\n".join(x for x in text.splitlines() if fx.names_old_inventory(x))[:600])
        if code:
            raise fx.Fail("the guided install failed; see the log")
        self.installed = True
        self._wait_hub()
        self._native_state_checks(sc, "after the guided install")
        c, spools = fx.inventory("GET", "/spool?allow_archived=true")
        run.check(sc, "the inventory starts empty", c == 200 and spools == [], f"{c} {str(spools)[:200]}")
        # the one spool is added through the Hub API, the route the Android app uses; no other interface adds one here
        auth = self._pair()
        code, added = fx.jhttp("POST", f"{fx.KIT}/api/intake/add", headers=auth,
                               body={"items": [fx.SEED_ITEM], "dry_run": False, "tag": fx.UID})
        run.check(sc, "a first spool added through the Hub API answers one spool id",
                  code == 200 and isinstance(added, dict) and len(added.get("spool_ids") or []) == 1, f"{code} {added}")
        c, spools = fx.inventory("GET", "/spool?allow_archived=true")
        run.check(sc, "the inventory then holds exactly that spool", c == 200 and isinstance(spools, list) and len(spools) == 1)
        code, body = fx.http("GET", f"{fx.KIT}/intake")
        run.check(sc, "the phone web app page is served at /intake (no spool is added through it here)",
                  code == 200 and b"data-base='/intake'" in body)
        r = self._cli("add", name="cli-add")
        run.check(sc, "spoolwarden add exits 0 and prints the web app address (it adds nothing itself)",
                  r.returncode == 0 and "/intake" in r.stdout, r.stdout[-400:])
        run.skip(sc, "a first spool added from the setup console, the phone web app and the Android app",
                 "they need a browser and an emulator, which this harness does not drive")

    # ---- V2) fresh non-interactive and custom list
    def v2_fresh_flags(self, sc="v2") -> None:
        run = self.run
        for label, args in (("--mode server", ["--mode", "server"]),
                            ("--modules server,printers (a custom list)", ["--modules", "server,printers"])):
            r = self._fresh_install(sc, "v2-install", *args)
            text = r.stdout + r.stderr
            run.check(sc, f"{label}: installs with no terminal and no question", r.returncode == 0, text[-1500:])
            run.check(sc, f"{label}: the output never names the old inventory", not fx.names_old_inventory(text),
                      "\n".join(x for x in text.splitlines() if fx.names_old_inventory(x))[:600])
            if r.returncode:
                raise fx.Fail("install failed; see the log")
            self.installed = True
            self._wait_hub()
            self._native_state_checks(sc, label)
        run.skip(sc, "the custom feature checklist", "it is drawn on /dev/tty with cursor keys; the --modules list stands in for it")

    # ---- V3) all-in-one, station-only, Enterprise
    def v3_modes(self, sc="v3") -> None:
        run = self.run
        for label, args, hub in (("all-in-one", ["--mode", "all-in-one"], True),
                                 ("station-only", ["--mode", "station", "--server", fx.STATION_SERVER], False),
                                 ("Enterprise", ["--modules", "server,enterprise"], True)):
            r = self._fresh_install(sc, "v3-install", *args)
            text = r.stdout + r.stderr
            run.check(sc, f"{label}: fresh install succeeds", r.returncode == 0, text[-1500:])
            run.check(sc, f"{label}: the install output never names the old inventory", not fx.names_old_inventory(text),
                      "\n".join(x for x in text.splitlines() if fx.names_old_inventory(x))[:600])
            if r.returncode:
                continue
            self.installed = True
            if hub:
                self._wait_hub()
            self._native_state_checks(sc, label, expect_inventory=hub)

    # ---- V6) the previous native release updated to this checkout
    def v6_native_update(self, sc="v6") -> None:
        run, rel = self.run, self.rel
        if not self.previous:
            raise fx.Skip("needs --previous with a tag of 0.7.7 or later")
        if fx.nothing_installed():
            fx.uninstall(run, rel, "v6-uninstall")
        self.foreign_install = True
        tree, old, dist = rel.build_previous(self.previous)
        if fx.version_tuple(old) < fx.NATIVE_SINCE:
            raise fx.Skip(f"{self.previous} is {old}: older than the first release with a native inventory")
        repo = "e2e/native-update"
        rel.publish(old, repo=repo, dist=dist)
        if rel.server is None:
            rel.serve()
        r = run.sh(["bash", str(tree / "get.sh"), "--api", rel.api, "--repo", repo, "--modules", fx.PREVIOUS_KLIPPER_MODULES,
                    "--set", f"web.public_url={fx.PUBLIC_URL}"], name="v6-get-previous", timeout=3600)
        run.check(sc, f"{old} installs", r.returncode == 0 and fx.installed_version() == old, r.stderr[-800:])
        if r.returncode:
            raise fx.Fail("install of the previous release failed")
        self._previous_native(sc, old)
        self._wait_hub()
        auth = self._pair()
        code, added = fx.jhttp("POST", f"{fx.KIT}/api/intake/add", headers=auth, body={"items": [fx.SEED_ITEM], "dry_run": False})
        run.check(sc, f"{old}: a spool is added", code == 200, f"{code} {added}")
        before = subprocess.run([str(fx.VENV_PY), "-I", "-c", DUMP_TABLES, str(STORE)], capture_output=True, text=True).stdout
        run.check(sc, f"{old}: the store holds rows to compare", bool(before.strip()) and before.strip() != "{}")
        run.check(sc, f"{old}: there is no meta file yet", not META.exists(), str(META))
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
        run.check(sc, "the meta file was created by the update", META.is_file(), str(META))
        left = fx.old_program_leftovers()
        run.check(sc, "the old inventory's program and unit are gone after the update", not left, ", ".join(left))
        run.check(sc, "its data folder is kept until the owner removes it (D16)", fx.OLD_SPOOLMAN_PATHS[1].is_dir(),
                  str(fx.OLD_SPOOLMAN_PATHS[1]))
        self._v6_going_back(sc, tree, old, repo)

    # ---- V6b) a previous native release updated by a release whose install.sh fails
    def v6b_update_fails(self, sc="v6b") -> None:
        run, rel = self.run, self.rel
        if not self.previous:
            raise fx.Skip("needs --previous with a tag of 0.7.7 or later")
        if fx.nothing_installed():
            fx.uninstall(run, rel, "v6b-uninstall")
        self.foreign_install = True
        tree, old, dist = rel.build_previous(self.previous)
        if fx.version_tuple(old) < fx.NATIVE_SINCE:
            raise fx.Skip(f"{self.previous} is {old}: older than the first release with a native inventory")
        major, minor, patch = (int(x) for x in self.v2.split("."))
        bad = f"{major}.{minor}.{patch + 1}"          # a release newer than v2, built with an install.sh that fails at its end

        rel.build(bad, mutate=break_install)
        repo = "e2e/native-update-fails"
        rel.publish(old, repo=repo, dist=dist)
        if rel.server is None:
            rel.serve()
        r = run.sh(["bash", str(tree / "get.sh"), "--api", rel.api, "--repo", repo, "--modules", fx.PREVIOUS_MODULES,
                    "--set", f"web.public_url={fx.PUBLIC_URL}"], name="v6b-get-previous", timeout=3600)
        run.check(sc, f"{old} installs", r.returncode == 0 and fx.installed_version() == old, r.stderr[-800:])
        if r.returncode:
            raise fx.Fail("install of the previous release failed")
        self._previous_native(sc, old)
        self._wait_hub()
        auth = self._pair()
        code, added = fx.jhttp("POST", f"{fx.KIT}/api/intake/add", headers=auth, body={"items": [fx.SEED_ITEM], "dry_run": False})
        run.check(sc, f"{old}: a spool is added", code == 200, f"{code} {added}")
        before = subprocess.run([str(fx.VENV_PY), "-I", "-c", DUMP_TABLES, str(STORE)], capture_output=True, text=True).stdout
        cfg = fx.read_cfg()
        cfg["updates"] = {"api": rel.api, "repo": repo}
        fx.write_cfg(cfg)
        rel.publish(bad, repo=repo)
        self._retained_backup(sc, "v6b-backup")
        r = self._update(name="v6b-update", timeout=3600)
        run.check(sc, "the update with the failing install.sh exits non-zero", r.returncode != 0, r.stdout[-800:] + r.stderr[-800:])
        run.check(sc, f"the updater put {old} back", fx.installed_version() == old, str(fx.installed_version()))
        self._wait_hub()
        act = fx.wait_for(lambda: (lambda a: a if set(a.values()) == {"active"} else None)(
            fx.units_active(fx.INVENTORY_UNIT, "filament-kit.service")), 90, 2)
        run.check(sc, "the inventory and Hub units are active again", bool(act))
        code, spools = fx.inventory("GET", "/spool")
        run.check(sc, "the inventory works and still holds the spool", code == 200 and isinstance(spools, list) and len(spools) == 1,
                  f"{code} {str(spools)[:200]}")
        after = subprocess.run([str(fx.VENV_PY), "-I", "-c", DUMP_TABLES, str(STORE)], capture_output=True, text=True).stdout
        run.check(sc, "the store's tables are unchanged", after == before)
        r = self._cli("backup", "create", name="v6b-backup-after")
        run.check(sc, "a backup can be made afterwards", r.returncode == 0, r.stderr[-400:])
