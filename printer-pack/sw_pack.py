#!/usr/bin/env python3
"""Spoolwarden printer pack: the on-printer side of Spoolwarden for Klipper printers (spec §7).

Run on the printer as its normal user (not root): `./fk-printer-pack.sh install | status | uninstall`.
Python 3.9+, standard library only.

Parts (install asks for each; --parts picks them without asking which):
  spool      config/filament-kit/fk_spool.cfg: per-tool spools (SW_SET_TOOL_SPOOL, _SW_TOOL_CHANGED), scan feedback
             hooks; plus fk_active_spool.cfg (SET_ACTIVE_SPOOL / CLEAR_ACTIVE_SPOOL) only if the printer has none
  check      spool check at print start (SW_SPOOL_CHECK, _SW_SPOOL_CHECK); needs gcode_shell_command
  loadtemp   the active spool's load temperature (_SW_LOAD_LOOKUP); needs gcode_shell_command
  nfc        nfc2klipper (bofh69) at the pinned commit + the kit's patches; an existing ~/nfc2klipper is ADOPTED
             (compared, never changed)
  lasttag    the read-only :5002 last-tag service the kit's tag sources read (needs nfc)
  moonraker  moonraker.conf: [spoolman] server -> the Hub's inventory address, [zeroconf] on (each its own question)

Macro names: the pack's macros start with SW_ / _SW_; each name of an earlier pack (FK_ / _FK_) stays as a thin
alias, and the tool spools and the spool-check setting are kept under both names (macro variables and save_variables),
so an earlier Hub, an earlier pack's scripts and your own macros that use the earlier names keep working. What the pack
writes into files it does not own, or tells you to put in your own macros (nfc2klipper's gcode, the tool-change and
SET_ACTIVE_SPOOL lines), still uses the earlier names: an earlier pack, after a rollback, defines only those.

Install and uninstall can be run again and again: the manifest lists each file and service once, a service the pack
installed but you keep stays in it (with its files), and an nfc2klipper the pack started installing is finished by
the next install.

Rules: it never overwrites a file it did not write (config/filament-kit/.manifest lists what it wrote). Its only
edits to your own files are one `[include filament-kit/*.cfg]` line in printer.cfg and the moonraker.conf sections
above, each shown as a diff and asked y/N, with a timestamped backup. A restart of Klipper (a macro changed) or of
Moonraker (moonraker.conf changed) is offered only while the printer is idle (print_stats standby / complete /
cancelled / error), each only when you say yes.
"""
import argparse
import datetime
import difflib
import ipaddress
import json
import os
import re
import shutil
import shlex
import socket
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PARTS = ("spool", "check", "loadtemp", "nfc", "lasttag", "moonraker")
UPDATE_REPO = "thompsonfabco/Spoolwarden"
UPDATE_SECTION = "update_manager spoolwarden-printer-pack"
UPDATE_ASSET = "spoolwarden-printer-pack.zip"
UPDATE_BEGIN = "# BEGIN Spoolwarden printer pack updater"
UPDATE_END = "# END Spoolwarden printer pack updater"
SCRIPT_MOONRAKER = 'MOONRAKER = "http://localhost:7125"'    # the line in scripts/*.py that install replaces
INCLUDE = "[include filament-kit/*.cfg]"
SAVE_CONFIG = "#*# <---------------------- SAVE_CONFIG ---------------------->"
IDLE = ("standby", "complete", "cancelled", "error")
# Moonraker v0.10.0 and v0.11.0 forget how far the filament had been fed when they restart and Klipper does not.
RESTART_NOTE = ("After Moonraker has restarted, also after an update, restart Klipper (`RESTART` in the console) when no "
                "print is running and before you choose another spool. Otherwise that spool is charged for all filament "
                "fed since Klipper started.")
NFC_REPO = "https://github.com/bofh69/nfc2klipper.git"
PY39_PINS = ["requests<2.33", "gunicorn==23.0.0"]   # nfc2klipper's pins need Python 3.10+
SPOOLMAN_URL = re.compile(r"https?://[^\s\"'`$;&|<>()\\]+")      # one line of moonraker.conf: no spaces, no shell
SERVICE = re.compile(r"[A-Za-z0-9_.-]{1,64}")            # a manifest service entry: a plain unit name, nothing else
SERVICE_FILES = {"lasttag": ("lasttag/lasttag.py", "lasttag/allow")}   # files a kept service still needs
LASTTAG_PORT = 5002                  # an existing lasttag keeps it; a new install may take 443
LASTTAG_HTTPS_PORT = 443
LASTTAG_CAPS = "CapabilityBoundingSet=CAP_NET_BIND_SERVICE\nAmbientCapabilities=CAP_NET_BIND_SERVICE\n"
EMPTY = {"files": [], "include": False, "services": [], "asvc": [], "moonraker": [], "nfc": None, "managed_updates": False}
# The prefix of the macro names the pack writes into files it does not own (nfc2klipper.cfg) or tells the owner to put
# in their own macros: the earlier names, aliases every pack defines, so they still work after a rollback
# of the pack (until the owner-facing names move, package F).
OWN_PREFIX = "_FK_"


class PackError(Exception):
    pass


def _port_free(port):
    """True when nothing on this machine answers on `port` (a connect is refused)."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            return False
    except OSError:
        return True


def stamp():
    return datetime.datetime.now().strftime("%Y%m%d-%H%M%S")


class Pack:
    def __init__(self, data, moonraker="http://localhost:7125", home=None, ask=None, out=None, run=None,
                 klipper_dir=None, units_dir="/etc/systemd/system", prompt=None, port_free=None):
        self.units_dir = units_dir
        self.port_free = port_free or _port_free
        self.data = os.path.abspath(os.path.expanduser(data))
        self.cfg = os.path.join(self.data, "config")
        self.dest = os.path.join(self.cfg, "filament-kit")
        self.moonraker = moonraker.rstrip("/")
        self.home = home or os.path.expanduser("~")
        self.klipper_dir = klipper_dir or os.path.join(self.home, "klipper")
        self.ask = ask or (lambda q: input(q + " [y/N] ").strip().lower() in ("y", "yes"))
        self.prompt = prompt or _read_line
        self.out = out or print
        self.run = run or (lambda cmd, **kw: subprocess.run(cmd, check=True, **kw))
        self.manifest_path = os.path.join(self.dest, ".manifest")
        self.payload = HERE
        # This directory is replaced by Moonraker. It must contain no device
        # config, credentials, mutable state or unrelated files.
        self.update_dir = os.path.abspath(os.path.join(self.home, "spoolwarden-printer-pack"))
        self.managed = False
        self.changed = False      # a Klipper config file was written or edited: a restart is needed
        self.moonraker_changed = False      # moonraker.conf was edited: Moonraker reads it only when it starts

    # --- Moonraker -------------------------------------------------------------------------------------------------
    def _get(self, path):
        with urllib.request.urlopen(self.moonraker + path, timeout=5) as r:
            return json.load(r)["result"]

    def objects(self):
        try:
            return set(self._get("/printer/objects/list")["objects"])
        except Exception as e:
            raise PackError("cannot reach Moonraker at {} ({}); is this the printer?".format(self.moonraker, e))

    def print_state(self):
        """print_stats.state; "busy" while gcode runs without a print (idle_timeout), "unknown" when either can't be read."""
        try:
            status = self._get("/printer/objects/query?print_stats=state&idle_timeout=state")["status"]
            state, running = status["print_stats"]["state"], status["idle_timeout"]["state"]
        except Exception:
            return "unknown"
        return "busy" if state in IDLE and running not in ("Idle", "Ready") else state

    # --- the manifest ----------------------------------------------------------------------------------------------
    def heating(self):
        """Whether a heater has a target: a restart of Klipper would switch it off. True when it cannot be read."""
        try:
            status = self._get("/printer/objects/query?heaters=available_heaters")["status"]
            names = status.get("heaters", {}).get("available_heaters") or []
            if not names:
                return False
            asked = "&".join("{}=target".format(urllib.parse.quote(name)) for name in names)
            status = self._get("/printer/objects/query?" + asked)["status"]
            return any(status[name]["target"] > 0 for name in names)
        except Exception:
            return True

    def manifest(self):
        """The pack's manifest. The folder is writable through Moonraker's file API, so every entry is checked:
        files are relative paths inside the pack's folder, services plain unit names; others are dropped (said)."""
        try:
            with open(self.manifest_path, encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, ValueError):
            raw = {}
        m = json.loads(json.dumps(EMPTY))
        if not isinstance(raw, dict):
            return m
        for key in ("files", "services", "asvc", "moonraker"):
            for v in raw.get(key) or []:
                if not isinstance(v, str) or v in m[key]:
                    continue
                if key == "files" and not self._inside(v):
                    self.out("  manifest: ignoring the file entry {!r} (not inside the pack's folder)".format(v))
                    continue
                if key in ("services", "asvc") and not SERVICE.fullmatch(v):
                    self.out("  manifest: ignoring the service entry {!r} (not a plain unit name)".format(v))
                    continue
                m[key].append(v)
        m["include"] = raw.get("include") is True
        m["managed_updates"] = raw.get("managed_updates") is True
        nfc = raw.get("nfc")
        if isinstance(nfc, dict) and nfc.get("dir") == self.nfc_dir() and nfc.get("state") in ("started", "done"):
            m["nfc"] = {"dir": nfc["dir"], "state": nfc["state"]}
        return m

    def _inside(self, rel):
        if os.path.isabs(rel) or not rel or "\\" in rel:
            return False
        full = os.path.normpath(os.path.join(self.dest, rel))
        return full.startswith(os.path.normpath(self.dest) + os.sep)

    @staticmethod
    def _add(lst, v):
        if v not in lst:
            lst.append(v)

    def save_manifest(self, m):
        os.makedirs(self.dest, exist_ok=True)
        with open(self.manifest_path, "w", encoding="utf-8") as f:
            json.dump(m, f, indent=1)

    def _target(self, m, rel):
        path = os.path.join(self.dest, rel)
        root = os.path.realpath(self.cfg) + os.sep
        if not self._inside(rel) or not os.path.realpath(os.path.dirname(path)).startswith(root):
            raise PackError("pack file is outside printer configuration")
        if os.path.lexists(path) and rel not in m["files"]:
            raise PackError("{} exists and was not written by the pack; not overwriting it".format(path))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        return path

    def write(self, m, rel, text, mode=0o644):
        """Replace an owned file atomically; never write through a managed symlink."""
        path = self._target(m, rel)
        try:
            with open(path, encoding="utf-8") as f:
                same = not os.path.islink(path) and f.read() == text
        except OSError:
            same = False
        if not same and rel.endswith(".cfg"):
            self.changed = True
        with tempfile.TemporaryDirectory(prefix=".fk-file-", dir=os.path.dirname(path)) as staged:
            temp = os.path.join(staged, "new")
            with open(temp, "w", encoding="utf-8") as f:
                f.write(text)
            os.chmod(temp, mode)
            os.replace(temp, path)
        self._add(m["files"], rel)

    def link_payload(self, m, rel, source):
        path = self._target(m, rel)
        published = os.path.join(self.payload, source)
        if not os.path.isfile(published):
            raise PackError("the managed printer pack is missing " + source)
        if not os.path.islink(path) or os.readlink(path) != published:
            with tempfile.TemporaryDirectory(prefix=".fk-link-", dir=os.path.dirname(path)) as staged:
                temp = os.path.join(staged, "new")
                os.symlink(published, temp)
                os.replace(temp, path)
            if rel.endswith(".cfg"):
                self.changed = True
        self._add(m["files"], rel)

    def _read_pack(self, rel):
        with open(os.path.join(self.payload, rel), encoding="utf-8") as f:
            return f.read()

    def prepare_updates(self):
        """Stage a reviewed payload once; a reinstall must not downgrade it."""
        if not release_metadata(HERE):
            raise PackError("use the verified release tarball, not a source checkout, for managed updates")
        dest = self.update_dir
        home = os.path.abspath(self.home)
        if ("\n" in dest or "\r" in dest or not os.path.isdir(home)
                or os.path.commonpath([os.path.realpath(dest), os.path.realpath(self.data)])
                in (os.path.realpath(dest), os.path.realpath(self.data))):
            raise PackError("choose a printer data directory separate from the Moonraker-managed pack")
        if os.path.lexists(dest):
            if os.path.islink(dest) or not release_metadata(dest):
                raise PackError("the managed pack path already contains unrelated software")
        else:
            with tempfile.TemporaryDirectory(prefix=".spoolwarden-pack-", dir=home) as temp:
                staged = os.path.join(temp, "payload")
                shutil.copytree(HERE, staged, ignore=shutil.ignore_patterns("tests", "__pycache__", "*.pyc", ".git"))
                os.rename(staged, dest)
        self.payload, self.managed = dest, True

    def updater_block(self, m):
        services = []
        if m["include"] and any(rel.endswith(".cfg") for rel in m["files"]):
            services.append("klipper")
        if "lasttag" in m["services"]:
            services.append("lasttag")
        line = "managed_services: {}\n".format(", ".join(services)) if services else ""
        return ("{}\n[{}]\ntype: zip\nchannel: stable\nrepo: {}\n"
                "path: {}\nis_system_service: False\n{}{}\n").format(
                    UPDATE_BEGIN, UPDATE_SECTION, UPDATE_REPO, self.update_dir, line, UPDATE_END)

    def owns_updater(self, block):
        return block in (self.updater_block({"include": k, "files": ["managed.cfg"],
                                            "services": ["lasttag"] if l else []})
                         for k in (True, False) for l in (True, False))

    def updater_config(self):
        path = os.path.join(self.cfg, "moonraker.conf")
        with open(path, encoding="utf-8") as file:
            text = file.read()
        try:
            effective = self._get("/server/config")["config"]
        except (KeyError, OSError, ValueError, TypeError):
            raise PackError("cannot read Moonraker's effective config; updater not registered") from None
        if not isinstance(effective, dict):
            raise PackError("Moonraker's effective config was not readable")
        current = updater_span(text)
        if current is None and (has_section(text, UPDATE_SECTION) or UPDATE_SECTION in effective):
            raise PackError("a printer-pack updater is already configured outside the pack's managed block")
        if current is not None and not self.owns_updater(current.group()):
            raise PackError("the printer-pack updater block was edited locally; leaving it alone")
        return path, text, current, effective

    def register_updates(self, m):
        path, text, current, effective = self.updater_config()
        block = self.updater_block(m)
        if current:
            left, right = current.span()
            new = text[:left] + block + text[right:]
        else:
            lead = "" if has_section(text, "update_manager") or "update_manager" in effective else "[update_manager]\n\n"
            new = text.rstrip("\n") + "\n\n" + lead + block
        if new == text or self.edit(path, new, "Register the Spoolwarden printer pack with Moonraker's Update Manager"):
            m["managed_updates"] = True
            self.moonraker_changed |= new != text
            self.out("  Spoolwarden printer pack will appear in Moonraker's software updates")
        else:
            self.out("  software updates not registered; run install --managed-updates again to finish")

    def unregister_updates(self, m):
        if not m["managed_updates"]:
            return False
        path = os.path.join(self.cfg, "moonraker.conf")
        with open(path, encoding="utf-8") as file:
            text = file.read()
        span = updater_span(text)
        if span is None:
            return False
        if not self.owns_updater(span.group()):
            self.out("  Moonraker updater was edited locally; remove it by hand if desired")
            return True
        start, end = span.span()
        if self.edit(path, text[:start] + text[end:], "Remove the pack's Moonraker update entry"):
            self.out("  managed payload kept at {}; restart Moonraker to remove the entry".format(self.update_dir))
            self.out(RESTART_NOTE)
            return False
        return True

    # --- edits to the owner's files -----------------------------------------------------------------------------
    def edit(self, path, new_text, why):
        """Show a diff of `path` → new_text and ask; on yes back the file up and write it. True when written."""
        try:
            with open(path, encoding="utf-8") as f:
                old = f.read()
        except FileNotFoundError:
            old = ""
        if old == new_text:
            return False
        diff = "".join(difflib.unified_diff(old.splitlines(True), new_text.splitlines(True), path, path + " (new)"))
        self.out("{}:\n{}".format(why, diff))
        if not self.ask("Change {}?".format(os.path.basename(path))):
            self.out("  left as it is")
            return False
        if old:
            base = "{}.bak-fk-{}".format(path, stamp())
            backup, n = base, 0
            while os.path.lexists(backup):
                n += 1
                backup = "{}-{}".format(base, n)
            shutil.copy2(path, backup)
        with open(path, "w", encoding="utf-8") as f:
            f.write(new_text)
        return True

    def add_include(self, m):
        path = os.path.join(self.cfg, "printer.cfg")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        if INCLUDE in text:
            m["include"] = True
            return
        line = INCLUDE + "\n"
        if SAVE_CONFIG in text:
            i = text.index(SAVE_CONFIG)
            new = text[:i].rstrip("\n") + "\n\n" + line + "\n" + text[i:]
        else:
            new = text.rstrip("\n") + "\n\n" + line
        if self.edit(path, new, "printer.cfg needs one include line for the pack's macros"):
            m["include"] = True
            self.changed = True

    # --- parts -----------------------------------------------------------------------------------------------------
    def part_spool(self, m, objs, scan_ok, scan_unknown):
        text = self._read_pack("runtime/fk_scan_feedback.cfg" if self.managed else "cfg/fk_spool.cfg")
        text = text.replace("@SCAN_OK@", scan_ok or 'M118 Spool {params.ID|default("?")} scanned')
        text = text.replace("@SCAN_UNKNOWN@", scan_unknown or 'RESPOND TYPE=error MSG="Tag matches no spool"')
        if self.managed:
            if not scan_ok and not scan_unknown:
                text = self.current_scan_feedback(self.saved_scan_feedback(m)) or text
            self.link_payload(m, "fk_spool.cfg", "runtime/fk_spool.cfg")
            self.write(m, "fk_scan_feedback.cfg", text)
        else:
            self.write(m, "fk_spool.cfg", text)
            if "fk_scan_feedback.cfg" in m["files"]:
                path = self._target(m, "fk_scan_feedback.cfg")
                if os.path.lexists(path):
                    os.unlink(path)
                m["files"].remove("fk_scan_feedback.cfg")
        if {"gcode_macro SET_ACTIVE_SPOOL", "gcode_macro CLEAR_ACTIVE_SPOOL"} & objs and \
                "fk_active_spool.cfg" not in m["files"]:
            self.out("  SET_ACTIVE_SPOOL / CLEAR_ACTIVE_SPOOL already present: the printer's own are kept")
        elif self.managed:
            self.link_payload(m, "fk_active_spool.cfg", "cfg/fk_active_spool.cfg")
        else:
            self.write(m, "fk_active_spool.cfg", self._read_pack("cfg/fk_active_spool.cfg"))
        self.out("  spool macros written. For a multi-tool printer, add this line at the end of your tool-change "
                 "macro (T0, T1 ...):\n    " + OWN_PREFIX + "TOOL_CHANGED T=<the tool number>")

    def saved_scan_feedback(self, m):
        for rel in ("fk_scan_feedback.cfg", "fk_spool.cfg"):
            if rel not in m["files"]:
                continue
            path = os.path.join(self.dest, rel)
            try:
                with open(path, encoding="utf-8") as file:
                    text = file.read()
            except OSError:
                continue
            if rel == "fk_scan_feedback.cfg":
                return text
            for ok, on_set in (("[gcode_macro _SW_SCAN_OK]", "[gcode_macro _SW_ON_SPOOL_SET]"),
                               ("[gcode_macro _FK_SCAN_OK]", "[gcode_macro _FK_ON_SPOOL_SET]")):
                start, end = text.find(ok), text.find(on_set)
                if 0 <= start < end:
                    return text[start:end]
        return None

    def current_scan_feedback(self, saved):
        """Saved scan feedback in this pack's names: feedback an earlier pack wrote holds its macros under the earlier
        names (_FK_SCAN_OK, _FK_SCAN_UNKNOWN); they become _SW_ ones, and the earlier names become this pack's
        aliases, so the owner's gcode is kept and both names work."""
        if saved is None or "[gcode_macro _SW_SCAN_OK]" in saved:
            return saved
        text = saved
        for name in ("SCAN_OK", "SCAN_UNKNOWN"):
            text = text.replace("[gcode_macro _FK_{}]".format(name), "[gcode_macro _SW_{}]".format(name))
        pack = self._read_pack("runtime/fk_scan_feedback.cfg")
        start = pack.find("[gcode_macro _FK_SCAN_OK]")
        aliases = pack[start:] if start >= 0 else ""
        return text.rstrip("\n") + "\n\n\n" + aliases if aliases else text

    def has_shell_command(self):
        return os.path.exists(os.path.join(self.klipper_dir, "klippy", "extras", "gcode_shell_command.py"))

    def _script(self, rel):
        """A pack script as it is installed: talking to this printer's Moonraker (--moonraker), not the default."""
        text = self._read_pack(rel)
        if SCRIPT_MOONRAKER not in text:
            raise PackError("{} in the pack does not name its Moonraker".format(rel))
        return text.replace(SCRIPT_MOONRAKER, "MOONRAKER = {}".format(json.dumps(self.moonraker)))

    def part_scripts(self, m, which):
        if not self.has_shell_command():
            self.out("  {}: skipped, Klipper has no gcode_shell_command extra (install it with KIAUH first)".format(
                which))
            return False
        base = "fk_spool_check" if which == "check" else "fk_load_temp"
        scripts = [base + ".py"] + ([base + ".sh"] if which == "loadtemp" else [])
        for script in scripts:
            rel = "scripts/" + script
            if self.managed:
                self.link_payload(m, rel, rel)
            else:
                self.write(m, rel, self._script(rel) if rel.endswith(".py") else self._read_pack(rel), 0o755)
        if self.managed:
            self.link_payload(m, base + ".cfg", "runtime/" + base + ".cfg")
            glue = self._read_pack("runtime/" + base + "_command.cfg")
            glue = glue.replace("command: ", "command: env SPOOLWARDEN_PACK_MOONRAKER={0} FK_PACK_MOONRAKER={0} ".format(
                shlex.quote(self.moonraker)), 1)         # both names: an earlier pack's scripts read only the old one
            self.write(m, base + "_command.cfg", glue.replace("@PACK@", shlex.quote(self.dest)))
        else:
            self.write(m, base + ".cfg", self._read_pack("cfg/" + base + ".cfg").replace("@PACK@", shlex.quote(self.dest)))
            rel = base + "_command.cfg"
            if rel in m["files"]:
                path = self._target(m, rel)
                if os.path.lexists(path):
                    os.unlink(path)
                m["files"].remove(rel)
        if which == "check":
            self.out("  spool check written: call _SW_SPOOL_CHECK FILAMENT=... VENDOR=... in your print start macro")
        else:
            self.out("  load temperature written: _SW_LOAD_LOOKUP.temp holds the active spool's temperature")
            self.say_load_temp_trigger(m)
        return True

    def say_load_temp_trigger(self, m):
        """The lookup runs from _SW_ON_SPOOL_SET (or its earlier name), which only the pack's SET_ACTIVE_SPOOL calls. A printer's own macro is
        the owner's to change: say what it takes, unless it's there already."""
        if "fk_active_spool.cfg" in m["files"]:
            return
        if "fk_spool.cfg" not in m["files"]:
            self.out("  the lookup runs when the pack's spool part sets a spool: install that part too")
            return
        if "gcode_macro SET_ACTIVE_SPOOL" not in self.objects():
            return
        try:
            settings = self._get("/printer/objects/query?configfile=settings")["status"]["configfile"]["settings"]
            own = settings["gcode_macro set_active_spool"]["gcode"]
        except Exception:       # can't read it: it's still the printer's own, and the advice still holds
            own = ""
        if "_sw_on_spool_set" not in own.lower() and "_fk_on_spool_set" not in own.lower():
            self.out("  this printer's own SET_ACTIVE_SPOOL won't trigger the lookup; add this line to that macro:\n"
                     "    " + OWN_PREFIX + "ON_SPOOL_SET ID={params.ID}")

    def nfc_dir(self):
        return os.path.join(self.home, "nfc2klipper")

    def patches(self):
        d = os.path.join(self.payload, "nfc2klipper", "patches")
        return [os.path.join(d, p) for p in sorted(os.listdir(d)) if p.endswith(".patch")]

    def pin(self):
        with open(os.path.join(self.payload, "nfc2klipper", "PIN"), encoding="utf-8") as f:
            return f.read().strip()

    def nfc_status(self):
        """(present, lines) about an nfc2klipper checkout: its commit against the PIN and each patch's state."""
        d = self.nfc_dir()
        if not os.path.isdir(os.path.join(d, ".git")):
            return False, ["nfc2klipper: not installed"]
        def git(*a):
            return subprocess.run(["git", "-C", d, *a], capture_output=True, text=True)
        head = git("rev-parse", "HEAD").stdout.strip()
        lines = ["nfc2klipper: present at {} ({})".format(d, "the pinned commit" if head == self.pin()
                                                           else "commit {}, the pack pins {}".format(head[:7],
                                                                                                    self.pin()[:7]))]
        for p in self.patches():
            name = os.path.basename(p)
            if git("apply", "--check", "--reverse", p).returncode == 0:
                lines.append("  {}: applied".format(name))
            elif git("apply", "--check", p).returncode == 0:
                lines.append("  {}: not applied".format(name))
            else:
                lines.append("  {}: differs from the local changes (left as they are)".format(name))
        return True, lines

    def nfc_will_install(self, m):
        """Whether part_nfc is going to install or finish a reader, and so write its config: the same test it uses."""
        d = self.nfc_dir()
        nfc = m.get("nfc") or {}
        if self.nfc_status()[0]:
            return nfc.get("dir") == d and nfc.get("state") == "started"
        return not os.path.exists(d)

    def part_nfc(self, m, device, spoolman, web):
        d = self.nfc_dir()
        services = ["nfc2klipper_backend"] + (["nfc2klipper_api"] if web else [])
        mine = (m.get("nfc") or {}).get("dir") == d
        present, lines = self.nfc_status()
        if present and not (mine and m["nfc"]["state"] == "started"):
            self.out("  adopted, nothing changed:" if not mine else "  installed by the pack earlier:")
            for line in lines:
                self.out("  " + line)
            missing = [s for s in services if not os.path.exists(self.unit_path(s))
                       and os.path.exists(os.path.join(d, s + ".service"))]
            if missing:
                self.out("  its service(s) {} are not installed".format(", ".join(missing)))
                self.install_services(m, d, missing)
            return
        if os.path.exists(d) and not present:
            self.out("  {} exists but is not a git checkout of nfc2klipper; left alone (move it away to install)"
                     .format(d))
            return
        m["nfc"] = {"dir": d, "state": "started"}
        self.save_manifest(m)                 # a failure below is finished by the next install, never "adopted"
        if present:
            self.out("  finishing the nfc2klipper install the pack started in {}".format(d))
        else:
            self.out("  installing nfc2klipper into {}".format(d))
            self.run(["git", "clone", "-q", NFC_REPO, d])
        self.run(["git", "-C", d, "checkout", "-q", self.pin()])
        for p in self.patches():
            applied = subprocess.run(["git", "-C", d, "apply", "--check", "--reverse", p],
                                     capture_output=True).returncode == 0 if present else False
            if not applied:
                self.run(["git", "-C", d, "apply", p])
        self.run([sys.executable, "-m", "venv", os.path.join(d, "venv")])
        pip = [os.path.join(d, "venv", "bin", "pip"), "install", "-q", "-r", os.path.join(d, "requirements.txt")]
        if sys.version_info < (3, 10):
            cons = os.path.join(d, "constraints-fk.txt")
            with open(cons, "w", encoding="utf-8") as f:
                f.write("\n".join(PY39_PINS) + "\n")
            pip += ["-c", cons]
        self.run(pip)
        cfg_dir = os.path.join(self.home, ".config", "nfc2klipper")
        os.makedirs(cfg_dir, exist_ok=True)
        with open(os.path.join(d, "nfc2klipper.cfg"), encoding="utf-8") as f:
            upstream = f.read()
        target = os.path.join(cfg_dir, "nfc2klipper.cfg")
        if os.path.exists(target):          # someone's own config (or an earlier run's): never overwritten
            target += ".sw-new"
            self.out("  {} exists; the pack's version is in {} for you to compare".format(target[:-7], target))
        with open(target, "w", encoding="utf-8") as f:
            f.write(nfc_config(upstream, device, spoolman, self.moonraker, web))
        if not spoolman:
            self.out("  no inventory address given, so {} keeps the example's spoolman-url and tag lookups won't reach the "
                     "kit; set it there (--inventory sets it on an install)".format(target))
        self.install_services(m, d, services)
        m["nfc"]["state"] = "done"

    def _stage(self, name, text):
        """A unit file staged for `sudo install` in a private temp folder (not printer_data, which Moonraker's
        file API can write), so what is installed is exactly what the pack wrote."""
        d = tempfile.mkdtemp(prefix="fk-pack-")
        path = os.path.join(d, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def _unstage(self, path):
        shutil.rmtree(os.path.dirname(path), ignore_errors=True)

    def install_services(self, m, d, services):
        user = os.environ.get("USER") or os.path.basename(self.home)
        for s in services:
            if self.foreign_unit(m, s):
                continue
            with open(os.path.join(d, s + ".service"), encoding="utf-8") as f:
                unit = f.read()
            unit = re.sub(r"(?m)^User=.*$", "User=" + user, unit).replace("/home/pi/", self.home + "/")
            if not self.ask("Install the {} service (sudo systemctl enable --now)?".format(s)):
                continue
            tmp = self._stage(s + ".service", unit)
            try:
                self.run(["sudo", "install", "-m", "644", tmp, self.unit_path(s)])
            finally:
                self._unstage(tmp)
            self.run(["sudo", "systemctl", "daemon-reload"])
            self.run(["sudo", "systemctl", "enable", "--now", s])
            self._add(m["services"], s)
            self.asvc_add(m, s)

    def unit_path(self, service):
        return os.path.join(self.units_dir, service + ".service")

    def foreign_unit(self, m, service):
        """A systemd unit of that name that the pack did not install: adopted as it is, never replaced."""
        if os.path.exists(self.unit_path(service)) and service not in m["services"]:
            self.out("  {} is already installed (not by the pack): left as it is".format(service))
            return True
        return False

    def asvc_add(self, m, service):
        path = os.path.join(self.data, "moonraker.asvc")
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except FileNotFoundError:
            text = ""
        if service in text.split():
            return
        with open(path, "a", encoding="utf-8") as f:
            f.write(("" if text.endswith("\n") or not text else "\n") + service + "\n")
        self._add(m["asvc"], service)

    def part_lasttag(self, m, allow):
        if not os.path.isdir(self.nfc_dir()):
            self.out("  lasttag: skipped, it needs nfc2klipper")
            return
        if self.foreign_unit(m, "lasttag"):
            return
        if self.managed:
            self.link_payload(m, "lasttag/lasttag.py", "lasttag/lasttag.py")
        else:
            self.write(m, "lasttag/lasttag.py", self._read_pack("lasttag/lasttag.py"))
        allow_path = os.path.join(self.dest, "lasttag", "allow")
        try:
            with open(allow_path, encoding="utf-8") as f:
                before = f.read()
        except OSError:
            before = None
        if allow or before is None or "lasttag/allow" not in m["files"]:
            self.write(m, "lasttag/allow", "\n".join(["127.0.0.1"] + [a for a in allow if a]) + "\n")
        else:
            self.out("  lasttag: keeping its allow list (give --allow to change it)")
        with open(allow_path, encoding="utf-8") as f:
            changed = before is not None and f.read() != before
        unit = self._read_pack("lasttag/lasttag.service").replace("@USER@", os.environ.get("USER") or
                                                                  os.path.basename(self.home))
        unit = unit.replace("@PYTHON@", os.path.join(self.nfc_dir(), "venv", "bin", "python"))
        unit = unit.replace("@LASTTAG@", os.path.join(self.dest, "lasttag", "lasttag.py"))
        if "lasttag" in m["services"] and os.path.exists(self.unit_path("lasttag")):
            if self.lasttag_unit_update(unit):
                return
            if changed and self.ask("lasttag's allow list changed; restart it to use the new one?"):
                self.run(["sudo", "systemctl", "restart", "lasttag"])
            return
        port = LASTTAG_PORT
        if self.port_free(LASTTAG_HTTPS_PORT) and self.ask(
                "Serve the lasttag service on port 443, so its address needs no port? (no: port 5002)"):
            port = LASTTAG_HTTPS_PORT
            unit = self.lasttag_port(unit, port)
        if self.ask("Install the lasttag service (port {}, read only)?".format(port)):
            tmp = self._stage("lasttag.service", unit)
            try:
                self.run(["sudo", "install", "-m", "644", tmp, self.unit_path("lasttag")])
            finally:
                self._unstage(tmp)
            self.run(["sudo", "systemctl", "daemon-reload"])
            self.run(["sudo", "systemctl", "enable", "--now", "lasttag"])
            self._add(m["services"], "lasttag")
            self.asvc_add(m, "lasttag")

    @staticmethod
    def lasttag_port(unit, port):
        """The unit text for a lasttag that serves `port` (LASTTAG_PORT is what the service reads). Below 1024 it
        gets exactly CAP_NET_BIND_SERVICE, as the kit's own units do."""
        unit = unit.replace("(port {})".format(LASTTAG_PORT), "(port {})".format(port))
        if port == LASTTAG_PORT:
            return unit
        extra = "Environment=LASTTAG_PORT={}\n".format(port) + (LASTTAG_CAPS if port < 1024 else "")
        unit = unit.replace("\r\n", "\n")
        if "[Service]\n" not in unit:
            raise ValueError("the lasttag service template has no [Service] section")
        return unit.replace("[Service]\n", "[Service]\n" + extra, 1)

    def lasttag_unit_update(self, unit):
        """An existing lasttag install made before the service served HTTPS: its unit has no StateDirectory, so the
        service could not keep a certificate and answers plain HTTP. Rewrite the unit (keeping the port it had) and
        restart it, once asked. True when it did; False when the unit is already the new kind (or the owner said no)."""
        try:
            with open(self.unit_path("lasttag"), encoding="utf-8") as f:
                old = f.read()
        except OSError:
            return False
        if re.search(r"(?m)^StateDirectory=", old):
            return False
        ports = [port for line in re.findall(r"(?m)^Environment=(.*)$", old)
                 for port in re.findall(r'(?:^|\s)"?LASTTAG_PORT=(\d+)"?(?=\s|$)', line)]
        unit = self.lasttag_port(unit, int(ports[-1]) if ports else LASTTAG_PORT)
        self.out("  lasttag: its service file is from before it served HTTPS (it answers plain HTTP)")
        if not self.ask("Update the lasttag service so it serves HTTPS (it restarts)?"):
            return False
        tmp = self._stage("lasttag.service", unit)
        try:
            self.run(["sudo", "install", "-m", "644", tmp, self.unit_path("lasttag")])
        finally:
            self._unstage(tmp)
        self.run(["sudo", "systemctl", "daemon-reload"])
        self.run(["sudo", "systemctl", "restart", "lasttag"])
        return True

    def part_moonraker(self, m, spoolman):
        path = os.path.join(self.cfg, "moonraker.conf")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        if spoolman:
            new = set_section(text, "spoolman", {"server": spoolman})
            if self.edit(path, new, "moonraker.conf: report filament usage to the Hub's inventory"):
                self._add(m["moonraker"], "[spoolman] server: " + spoolman)
                self.moonraker_changed = True
                text = new
        else:
            self.out("  no inventory address given, so [spoolman] is left as it is; usage only reaches the kit if it already "
                     "points there (--inventory sets it)")
        if not has_section(text, "zeroconf"):
            new = text.rstrip("\n") + "\n\n[zeroconf]\n"
            if self.edit(path, new, "moonraker.conf: announce Moonraker on the LAN so Spoolwarden finds it"):
                self._add(m["moonraker"], "[zeroconf]")
                self.moonraker_changed = True

    def ask_spoolman(self):
        """The Hub's inventory address from the person installing, "" to leave it (--yes answers nothing: also ""). A wrong
        answer is asked again, not written into a config file."""
        for _ in range(3):
            url = self.prompt("The Hub's inventory address as this printer reaches it, e.g. "
                              "http://filament.home.arpa:7912 (empty: leave it)").strip()
            if not url or SPOOLMAN_URL.fullmatch(url):
                return url
            self.out("  that isn't an http:// or https:// URL")
        return ""

    # --- the commands ----------------------------------------------------------------------------------------------
    def install(self, parts, scan_ok="", scan_unknown="", nfc_device="tty:USB0:pn532", spoolman="", web=False,
                allow=(), managed_updates=False):
        if spoolman and not SPOOLMAN_URL.fullmatch(spoolman):
            raise PackError("the inventory address must be one http:// or https:// address")
        for a in allow:
            try:
                ipaddress.ip_address(a)
            except ValueError:      # lasttag compares the caller's address with the list as text: a name never matches
                raise PackError("--allow takes IP addresses, not names: {}".format(a)) from None
        objs = self.objects()
        if not os.path.isfile(os.path.join(self.cfg, "printer.cfg")):
            raise PackError("no printer.cfg in {}; give --data <printer_data folder>".format(self.cfg))
        m = self.manifest()
        if managed_updates or m["managed_updates"]:
            if not SPOOLMAN_URL.fullmatch(self.moonraker) or "#" in self.moonraker:
                raise PackError("the local Moonraker URL is not safe for managed helper commands")
            if self.print_state() not in IDLE:
                raise PackError("finish the current print and confirm Klipper is idle before installing a managed update")
            self.updater_config()
            self.prepare_updates()
            conversion = {"spool": "fk_spool.cfg", "check": "fk_spool_check.cfg",
                          "loadtemp": "fk_load_temp.cfg", "lasttag": "lasttag/lasttag.py"}
            # An existing installation can opt in without selecting new parts.
            parts = list(parts) + [part for part, rel in conversion.items()
                                   if rel in m["files"] and part not in parts]
        if not spoolman and ("moonraker" in parts or ("nfc" in parts and self.nfc_will_install(m))):
            spoolman = self.ask_spoolman()
        self.changed = False
        self.moonraker_changed = False
        for part in parts:
            self.out("[{}]".format(part))
            if part == "spool":
                self.part_spool(m, objs, scan_ok, scan_unknown)
            elif part in ("check", "loadtemp"):
                self.part_scripts(m, part)
            elif part == "nfc":
                self.part_nfc(m, nfc_device, spoolman, web)
                nfc = m.get("nfc") or {}        # the pack's own reader, this run's or an earlier one's; never an adopted one
                if nfc.get("dir") == self.nfc_dir() and nfc.get("state") == "done" and "fk_spool.cfg" not in m["files"]:
                    self.save_manifest(m)       # the reader is in, whatever the spool part says about its file
                    self.out("  the reader's gcode uses the spool part's macros: installing them too")
                    self.part_spool(m, objs, scan_ok, scan_unknown)
            elif part == "lasttag":
                self.part_lasttag(m, allow)
            elif part == "moonraker":
                self.part_moonraker(m, spoolman)
            self.save_manifest(m)
        if any(f.endswith(".cfg") for f in m["files"]):
            self.add_include(m)
        if self.managed:
            self.register_updates(m)
        self.save_manifest(m)
        restart_klipper = self.changed and m["include"]
        if restart_klipper or self.moonraker_changed:
            state = self.print_state()      # once: while Klipper restarts, the state can't be read
            if state in IDLE and self.heating():
                state = "heating"
            if self.moonraker_changed:
                self.offer_moonraker_restart(state, restart_klipper)
            else:
                self.offer_restart(state)
        return 0

    def offer_moonraker_restart(self, state, macros):
        """Klipper restarts first, then Moonraker, on an idle printer after one question; the one Klipper restart also
        loads changed macros. Whenever that doesn't happen, RESTART_NOTE is said."""
        later = "sudo systemctl restart moonraker"
        if state not in IDLE:
            if macros:
                self.offer_restart(state)
            self.out("Moonraker must restart to use its new settings; the printer is {}, so restart it yourself later "
                     "({})".format(state, later))
            self.out(RESTART_NOTE)
            return
        if not self.ask("Restart Klipper and then Moonraker now to use the new settings? The printer has to home again."):
            if macros:
                self.out("  restart Klipper later to load the macros (RESTART in the console)")
            self.out("  restart Moonraker later ({})".format(later))
            self.out(RESTART_NOTE)
            return
        klipper = self._restart("/printer/restart", "Klipper", "RESTART in the console")
        if not (self._restart("/server/restart", "Moonraker", later) and klipper):
            self.out(RESTART_NOTE)

    def _restart(self, path, what, later):
        req = urllib.request.Request(self.moonraker + path, data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req, timeout=10).read()
        except ConnectionError:     # not wrapped in URLError: it was sent, and a server may hang up as it restarts
            pass
        except OSError as e:
            self.out("  could not ask {} to restart ({}): restart it yourself ({})".format(what, e, later))
            return False
        self.out("  {} is restarting".format(what))
        return True

    def offer_restart(self, state):
        if state not in IDLE:
            self.out("Klipper must restart to load the macros; the printer is {}, so restart it yourself later "
                     "(RESTART in the console)".format(state))
            return
        if not self.ask("Restart Klipper now to load the macros?"):
            self.out("  restart it later (RESTART in the console)")
            return
        self._restart("/printer/restart", "Klipper", "RESTART in the console")

    def status(self):
        objs = self.objects()
        m = self.manifest()
        self.out("Spoolwarden printer pack in {}".format(self.dest))
        self.out("  Moonraker updates: {}".format("registered" if m["managed_updates"] else "not registered"))
        self.out("  files: {}".format(", ".join(m["files"]) or "none"))
        self.out("  include line in printer.cfg: {}".format("yes" if m["include"] else "no"))
        for name in ("SET_ACTIVE_SPOOL", "CLEAR_ACTIVE_SPOOL", "SW_SET_TOOL_SPOOL", "SW_SPOOL_CHECK",
                     "_SW_LOAD_LOOKUP"):
            self.out("  {}: {}".format(name, "present" if "gcode_macro " + name in objs else "absent"))
        self.out("  gcode_shell_command: {}".format("present" if self.has_shell_command() else "absent"))
        for line in self.nfc_status()[1]:
            self.out("  " + line)
        if m["services"]:
            self.out("  services installed by the pack: " + ", ".join(m["services"]))
        return 0

    def _try(self, cmd):
        """Run a command of the uninstall; a failure (a unit already gone ...) is said, and the uninstall goes on."""
        try:
            self.run(cmd)
            return True
        except (subprocess.CalledProcessError, OSError) as e:
            self.out("  {} failed ({}); going on".format(" ".join(cmd), e))
            return False

    def uninstall(self):
        m = self.manifest()
        keep_updater = self.unregister_updates(m)
        kept = []
        for s in m["services"]:
            if not self.ask("Remove the {} service the pack installed?".format(s)):
                kept.append(s)
                self.out("  {} kept (still listed in the pack's manifest)".format(s))
                continue
            self._try(["sudo", "systemctl", "disable", "--now", s])
            self._try(["sudo", "rm", "-f", self.unit_path(s)])
        if len(kept) < len(m["services"]):
            self._try(["sudo", "systemctl", "daemon-reload"])
        keep_files = [f for s in kept for f in SERVICE_FILES.get(s, ())]
        for rel in m["files"]:
            p = os.path.join(self.dest, rel)
            if rel not in keep_files and os.path.lexists(p):
                os.remove(p)
        asvc = os.path.join(self.data, "moonraker.asvc")
        gone = [a for a in m["asvc"] if a not in kept]
        if gone and os.path.exists(asvc):
            with open(asvc, encoding="utf-8") as f:
                left = [l for l in f.read().splitlines() if l.strip() not in gone]
            with open(asvc, "w", encoding="utf-8") as f:
                f.write("\n".join(left) + "\n")
        if m["include"]:
            path = os.path.join(self.cfg, "printer.cfg")
            with open(path, encoding="utf-8") as f:
                text = f.read()
            new = re.sub(r"\n*" + re.escape(INCLUDE) + r"\n", "\n", text, count=1)
            self.edit(path, new, "printer.cfg: the pack's include line goes")
        if m["moonraker"]:
            self.out("moonraker.conf keeps what the pack changed (remove it by hand if you want): " +
                     "; ".join(m["moonraker"]))
        for d in (os.path.join(self.dest, "scripts"), os.path.join(self.dest, "lasttag")):
            if os.path.isdir(d) and not os.listdir(d):
                os.rmdir(d)
        if kept or keep_updater:
            left = json.loads(json.dumps(EMPTY))
            left.update(files=keep_files, services=kept, asvc=[a for a in m["asvc"] if a in kept],
                        managed_updates=keep_updater)
            self.save_manifest(left)
            self.out("the pack's manifest keeps what you kept: " + ", ".join(kept))
        elif os.path.exists(self.manifest_path):
            os.remove(self.manifest_path)
        if os.path.isdir(self.dest) and not os.listdir(self.dest):
            os.rmdir(self.dest)
        self.out("printer pack removed; restart Klipper (RESTART) to unload its macros")
        return 0


def updater_span(text):
    pattern = r"^" + re.escape(UPDATE_BEGIN) + r"\n.*?^" + re.escape(UPDATE_END) + r"\n"
    return re.search(pattern, text, flags=re.MULTILINE | re.DOTALL)


def release_metadata(path):
    try:
        with open(os.path.join(path, "release_info.json"), encoding="utf-8") as file:
            info = json.load(file)
    except (OSError, ValueError):
        return None
    if (isinstance(info, dict)
            and f"{info.get('project_owner')}/{info.get('project_name')}" == UPDATE_REPO
            and info.get("asset_name") == UPDATE_ASSET
            and re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+(?:[-.][A-Za-z0-9.-]+)?", str(info.get("version")))
            and os.path.isfile(os.path.join(path, "runtime", "fk_spool.cfg"))):
        return info
    return None


def _read_line(question):
    try:
        return input(question + ": ")
    except (EOFError, OSError):         # no terminal: nobody to answer
        return ""


def _is_header(line, section):
    """A `[section]` line, a trailing comment allowed; a commented-out one is not."""
    return re.fullmatch(r"\s*\[{}\]\s*([#;].*)?\s*".format(re.escape(section)), line) is not None


def has_section(text, section):
    return any(_is_header(line, section) for line in text.splitlines())


def set_section(text, section, values):
    """`text` (a Klipper/Moonraker config) with `values` set in `[section]` (added when missing)."""
    lines = text.splitlines(True)
    start = next((i for i, l in enumerate(lines) if _is_header(l, section)), None)
    if start is None:
        return text.rstrip("\n") + "\n\n[{}]\n".format(section) + "".join(
            "{}: {}\n".format(k, v) for k, v in values.items())
    end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
    todo = dict(values)
    for i in range(start + 1, end):
        mm = re.match(r"\s*([A-Za-z0-9_]+)\s*[:=]", lines[i])
        if mm and mm.group(1) in todo:
            lines[i] = "{}: {}\n".format(mm.group(1), todo.pop(mm.group(1)))
    insert = "".join("{}: {}\n".format(k, v) for k, v in todo.items())
    return "".join(lines[:end]).rstrip("\n") + "\n" + insert + ("\n" if end < len(lines) else "") + "".join(lines[end:])


def _set_key(text, section, key, value):
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(True)
    key_re = re.compile(r"\s*" + re.escape(key) + r"\s*=")
    in_triple = False
    header_idx = None
    in_section = False
    for i, line in enumerate(lines):
        triple_count = line.count('"""')
        if in_triple:
            if triple_count % 2 == 1:
                in_triple = False
            continue
        if _is_header(line, section):
            if header_idx is None:
                header_idx = i
                in_section = True
            else:
                in_section = False
        elif in_section and re.match(r"\s*\[", line):
            in_section = False
            break
        elif in_section and key_re.match(line):
            eol = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
            lines[i] = "{} = {}{}".format(key, value, eol)
            return "".join(lines)
        if triple_count % 2 == 1:
            in_triple = True
    if header_idx is not None:
        if not lines[header_idx].endswith("\n"):
            lines[header_idx] += nl
        lines.insert(header_idx + 1, "{} = {}{}".format(key, value, nl))
        return "".join(lines)
    prefix = "" if not text or text.endswith("\n") else nl
    return text + prefix + "[{}]{}{} = {}{}".format(section, nl, key, value, nl)


def nfc_config(upstream, device, spoolman, moonraker, web):
    """nfc2klipper.cfg from the upstream example: the reader, the inventory address, Moonraker and the kit's gcode."""
    t = upstream
    t = _set_key(t, "webserver", "disable_web_server", "false" if web else "true")
    t = _set_key(t, "nfc", "nfc-device", json.dumps(device))
    if spoolman:
        t = _set_key(t, "spoolman", "spoolman-url", json.dumps(spoolman))
    t = _set_key(t, "moonraker", "moonraker-url", json.dumps(moonraker))
    t = _set_key(t, "moonraker", "always-send", "true")
    # the earlier names (OWN_PREFIX): an earlier pack never rewrites this file, so after a rollback of the pack
    # nfc2klipper must still call names that pack defines
    t = re.sub(r'(?ms)^setting_gcode = """.*?"""', 'setting_gcode = """\n' + OWN_PREFIX + 'TAG_SPOOL ID={spool}\n'
               + OWN_PREFIX + 'SCAN_OK ID={spool}\n"""', t, count=1)
    t = re.sub(r'(?ms)^clearing_gcode = """.*?"""', 'clearing_gcode = """\n"""', t, count=1)
    return t


def main(argv=None):
    ap = argparse.ArgumentParser(prog="fk-printer-pack.sh", description="Spoolwarden printer pack")
    ap.add_argument("command", choices=("install", "status", "uninstall"))
    ap.add_argument("--data", default="~/printer_data", help="the printer_data folder (default ~/printer_data)")
    ap.add_argument("--moonraker", default="http://localhost:7125")
    ap.add_argument("--klipper", default="", help="the Klipper folder (default ~/klipper; gcode_shell_command is looked "
                                                  "for in its klippy/extras)")
    ap.add_argument("--parts", help="comma list of " + ",".join(PARTS) + " (default: asked one by one)")
    ap.add_argument("--scan-ok", default="", help="gcode for a known tag (e.g. your LED macro, {params.ID} = spool)")
    ap.add_argument("--scan-unknown", default="", help="gcode for an unknown tag")
    ap.add_argument("--nfc-device", default="tty:USB0:pn532", help="nfcpy device of the reader")
    ap.add_argument("--inventory", "--spoolman", dest="inventory", default="",
                    help="the Hub's inventory URL, e.g. http://filament.home.arpa:7912 (--spoolman is the earlier name)")
    ap.add_argument("--web", action="store_true", help="turn on nfc2klipper's web page (port 5001, no password)")
    ap.add_argument("--allow", default="", help="lasttag: comma list of IP addresses that may read it (the kit server)")
    ap.add_argument("--managed-updates", action="store_true", help="register verified release assets with Moonraker")
    ap.add_argument("--yes", action="store_true", help="answer yes to every question (for scripted installs)")
    a = ap.parse_args(argv)
    if os.geteuid() == 0 if hasattr(os, "geteuid") else False:
        print("run this as the printer's normal user, not root (it uses sudo where it must)", file=sys.stderr)
        return 1
    pack = Pack(a.data, a.moonraker, ask=(lambda q: True) if a.yes else None,
                prompt=(lambda q: "") if a.yes else None,
                klipper_dir=os.path.abspath(os.path.expanduser(a.klipper)) if a.klipper else None)
    try:
        if a.command == "status":
            return pack.status()
        if a.command == "uninstall":
            return pack.uninstall()
        if a.parts:
            parts = [p.strip() for p in a.parts.split(",") if p.strip()]
            bad = [p for p in parts if p not in PARTS]
            if bad:
                print("unknown part(s): " + ", ".join(bad), file=sys.stderr)
                return 1
        else:
            parts = [p for p in PARTS if pack.ask("Install part '{}'?".format(p))]
        managed = a.managed_updates or (release_metadata(HERE) and pack.ask(
            "Manage the printer pack through Moonraker's software updates?"))
        return pack.install(parts, a.scan_ok, a.scan_unknown, a.nfc_device, a.inventory, a.web,
                            [x.strip() for x in a.allow.split(",") if x.strip()], managed_updates=managed)
    except PackError as e:
        print("error: {}".format(e), file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as e:      # a git, pip or sudo step; what was done stays, install finishes it
        step = " ".join(str(x) for x in (e.cmd if isinstance(e.cmd, (list, tuple)) else [e.cmd])[:4])
        print("error: {} failed (exit {}){}".format(step, e.returncode,
                                                  "; run install again to finish" if a.command == "install" else ""),
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
