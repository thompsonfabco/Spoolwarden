"""Run one acceptance case inside a fresh, isolated disposable Linux guest. Never run on a shared test machine.

The controller first writes the lab's own values to a 0600 root-owned /root/at02/lab.json, from its private notes and
never from the permit: host (address of the hypervisor host), folder (the only inventory folder for such guests),
guest_prefix (how their names start, with a hyphen at the end) and lan_probe (a home LAN address that the guest must not
reach). There are no defaults: without all four the script stops before it does anything.

Controller prerequisites: verify that inventory folder and host. Isolate each guest at first boot, verifying active
rules and home LAN denial before any download or install. Record the first boot ID, guest, method (bootcmd or w01),
rules_sha256 and the three successful checks (active, lan_denied, verified_before_install) in root-owned 0600
/root/at02/firewall.json. Keep that file, including the guest_probe counter and ruleset evidence, unchanged across the
deliberate reboot. Use a separate disposable clone per case and install this script as
/root/at02/lifecycle_guest.py. Supply the candidate release unpacked into /root/at02/release (install.sh,
wheels and systemd units). The baseline for update-* is a prior installation in the named layout with no
record. Boot cases and toggle start with the candidate in HOME. bound-off starts with Enterprise enabled on the local
cluster (LEGACY_SPLIT); call it with prepare as third argument to bind that cluster, then without it to measure. No guest may contain production settings, pairings or data.

After verifying the inventory and firewall, the controller writes a 0600 root-owned /root/at02/permit.json
with guest (short hostname), case, host, folder, revision (full tested Git id), and isolated (true). Invoke
as root with system Python 3.11+ and the exact hostname as the first argument and case as the second.
For boot-* add prepare as third argument, reboot from the controller, then call with verify instead.
Copy only result.json to the testbox evidence folder as <case>.json. Keep raw traces private.
In a controller finally block power off and destroy the clone, including on timeout or failed verification.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import ssl
import stat
import subprocess
import sys
import time

BASE = Path("/root/at02")  # Private directory in the disposable guest.
LAB = BASE / "lab.json"  # The lab's own values, written by the controller.
RELEASE = BASE / "release"  # Unpacked candidate distribution.
PREFIX = "filament-kit"  # Existing Linux install layout on both upgrade and fresh images.
ETC = Path("/etc") / PREFIX  # Installed settings.
RECORD = Path("/etc/spoolwarden-authority/datastore-mode.xml")  # Root-owned mode record.
DATABASE = ETC / "enterprise/database.xml"  # Enterprise configuration retained when off.
NATIVE = Path("/var/lib/spoolwarden-inventory/inventory.db")  # Initial native inventory.
PYTHON = f"/opt/{PREFIX}/venv/bin/python"  # Installed interpreter.
CLI = "/usr/local/bin/spoolwarden"  # Installed CLI.
CHECK = "spoolwarden-datastore-check.service"  # Root check on each boot.
SYSTEM = Path("/etc/systemd/system")  # Local systemd overrides.
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")  # Proves verification happened after a real boot.
# All scenarios use a native server. Optional long-running writers depend on the modules installed.
WRITERS = (f"{PREFIX}.service", f"{PREFIX}-inventory.service", f"{PREFIX}-web.service",
           f"{PREFIX}-moonraker-inventory.service", f"{PREFIX}-station.service")
CASES = ("toggle", "bound-off", "fresh", "update-home", "update-legacy", "update-off",
         "boot-missing", "boot-unreadable", "boot-failed")  # Each starts from an independent image.
# The bound-off fixture runs under the installed interpreter. Only the guest's managed local cluster is eligible.
GUARD = """
from spoolwarden.enterprise.store import conninfo
cfg = conninfo.load_config()
if (cfg.mode, cfg.socket_dir, cfg.cluster, cfg.dbname) != ("local", "/run/spoolwarden-db", "spoolwarden", "spoolwarden"):
    raise RuntimeError("not the disposable local cluster")
"""
# The product's own freeze, activation and unit start, on a run that holds nothing. No data is imported and no store is
# sealed or archived, so this does not prove a migration.
BIND = """
import types, uuid
from spoolwarden import datastore_mode as dm
from spoolwarden.enterprise.store import activation, activation_archive, conversion_import, conversion_recovery
from spoolwarden.enterprise.store import conversion_freeze as freezer
from spoolwarden.import_adapters import core
with dm.transition_lock() as lock:
    if dm.read_mode().mode != dm.LEGACY_SPLIT:
        raise RuntimeError("wrong starting record")
    frozen = freezer.freeze(lock, core.Source.installed(), run=freezer._systemctl, is_active=freezer._is_active)
    run = types.SimpleNamespace(run_id=uuid.uuid4().hex, cutover_id=uuid.uuid4().hex, set_phase=lambda phase: None)
    with conversion_recovery._connections() as (owner, _helper):
        conversion_import.open_run(owner, run.run_id, run.cutover_id)
        conversion_import.set_phase(owner, run.run_id, activation.SEALED_PHASE)
        activation.activate(types.SimpleNamespace(owner=owner, run=run, seals=()))
    frozen.release()
failed = activation_archive.start_units(frozen.active, freezer._systemctl, freezer._is_active)
if failed:
    raise RuntimeError("units did not start: " + ", ".join(failed))
"""


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def command(*argv, timeout=90, success=True):
    """Use bounded local commands, never a shell or network transport. Keep settings and secrets out of errors."""
    env = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root",
           "LANG": "C.UTF-8", "DEBIAN_FRONTEND": "noninteractive", "SYSTEMD_PAGER": "cat"}
    with subprocess.Popen(argv, cwd=BASE, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, errors="replace", env=env) as child:
        try:
            out, _ = child.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
            raise
        if success:
            require(child.returncode == 0, f"{argv[0]} failed ({child.returncode})")
        return child.returncode, out


def private_json(path, missing):
    """Read a controller file that only root can have written."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise RuntimeError(missing) from None
    require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o600, missing)
    return json.loads(path.read_text())


def lab():
    """The lab's own values. One that is missing, empty or too wide stops the run, so it never matches anything."""
    data = private_json(LAB, f"missing private lab settings: {LAB}")
    require(isinstance(data, dict), "lab settings are not a table of names and values")
    for key in ("host", "folder", "guest_prefix", "lan_probe"):
        value = data.get(key)
        require(isinstance(value, str) and value and value == value.strip(), f"lab settings: {key} is missing")
    for key in ("host", "lan_probe"):
        try:
            address = ipaddress.IPv4Address(data[key])
        except ValueError:
            raise RuntimeError(f"lab settings: {key} is not an address") from None
        require(address.is_private and not address.is_loopback and not address.is_unspecified,
                f"lab settings: {key} is not a private LAN address")
    require(re.fullmatch("[a-z][a-z0-9-]*-", data["guest_prefix"]), "lab settings: guest_prefix is not a name with a hyphen at its end")
    return data


def permit(name, case, site):
    require(os.geteuid() == 0 and sys.platform == "linux", "disposable Linux guest only")
    require(case in CASES and name == socket.gethostname().split(".")[0]
            and re.fullmatch(re.escape(site["guest_prefix"]) + "[a-z0-9-]+", name), "guest or scenario mismatch")
    require(Path(__file__).resolve() == BASE / "lifecycle_guest.py", "run only inside the guest")
    data = private_json(BASE / "permit.json", "missing private controller authorization")
    require(data["guest"] == name and data["case"] == case and data["isolated"] is True
            and data["host"] == site["host"] and data["folder"] == site["folder"]
            and re.fullmatch("[0-9a-f]{40}", data["revision"]), "controller authorization mismatch")
    require(command("systemd-detect-virt", "--vm")[1].strip() == "vmware", "wrong hypervisor")
    require(not (BASE / "result.json").exists(), "do not reuse a completed fixture")
    return data


def firewall_proof(name, site):
    """Accept only a private controller record of isolation before installation."""
    proof = private_json(BASE / "firewall.json", "missing private firewall evidence")
    require(proof["guest"] == name and proof["method"] in ("bootcmd", "w01")
            and proof["active"] is True and proof["lan_denied"] is True
            and proof["verified_before_install"] is True
            and re.fullmatch("[0-9a-f]{64}", proof["rules_sha256"]),
            "invalid pre-install isolation evidence")
    probe = proof["guest_probe"]
    require(probe["target"] == site["lan_probe"] and probe["port"] == 443
            and type(probe["errno"]) is int and 1 <= probe["errno"] <= 65535
            and type(probe["handle"]) is int and probe["handle"] > 0
            and type(probe["before"]) is int and type(probe["after"]) is int
            and 0 <= probe["before"] < probe["after"]
            and all(isinstance(probe[k], str) and probe[k].strip() for k in ("ruleset_before", "ruleset_after")),
            "missing firewall counter increase or ruleset evidence")
    return proof


def installed(expression):
    code = "from spoolwarden import config, setup_code; print(" + expression + ")"
    return command(PYTHON, "-I", "-c", code)[1].strip()


def mode(expected):
    value = installed("__import__('spoolwarden.datastore_mode', fromlist=['read_mode']).read_mode().mode")
    require(value == expected, f"expected {expected}, found {value}")
    return value


def hub(path, body=None):
    """Use the installed loopback listener and pin its certificate. Never forward the setup code."""
    port = int(installed("config.load()['port']"))
    context = ssl.create_default_context(cafile=str(ETC / "cert.pem"))
    context.check_hostname = False  # The pinned Hub certificate need not name the loopback interface.
    deadline = time.monotonic() + 60
    while True:
        connection = http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=8)
        try:
            connection.connect()
        except ConnectionRefusedError:
            connection.close()
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)
            continue
        try:
            headers = {"Host": f"localhost:{port}", "Origin": f"https://localhost:{port}",
                       "Content-Type": "application/json"}
            connection.request("POST" if body else "GET", path, json.dumps(body) if body else None, headers)
            reply = connection.getresponse()
            require(reply.status == 200, f"{path} answered {reply.status}")
            return json.loads(reply.read())
        finally:
            connection.close()


def expect_off():
    require(DATABASE.is_file(), "off removed database.xml")
    cluster = installed("__import__('spoolwarden.enterprise.store.conninfo', fromlist=['load_config']).load_config().cluster")
    rows = command("pg_lsclusters", "--no-header")[1].splitlines()
    states = [r.split()[3] for r in rows if len(r.split()) >= 4 and r.split()[1] == cluster]
    require(states == ["down"], "local Enterprise cluster was not stopped")
    for unit in (f"{PREFIX}.service", f"{PREFIX}-web.service", f"{PREFIX}-setup@.service"):
        for drop in ("40-enterprise-db.conf", "41-enterprise-db-remote.conf"):
            require(not (SYSTEM / (unit + ".d") / drop).exists(), "Enterprise drop-in remained")
    require(not (SYSTEM / (CHECK + ".d") / "41-enterprise-db-remote.conf").exists(), "remote check remained")
    require(not any(SYSTEM.glob("postgresql@*-spoolwarden.service.d/40-spoolwarden.conf")), "PG drop-in remained")
    require(hub("/api/info")["enterprise"]["login_required"] is False, "base Hub unavailable after off")
    return mode("LEGACY_SPLIT")


def writer_probe():
    """A real service pre-start sample records the mode visible before its first writer."""
    for unit in WRITERS:
        folder = SYSTEM / (unit + ".d")
        folder.mkdir(exist_ok=True)
        with (folder / "90-at02.conf").open("x") as f:
            f.write("[Service]\nExecStartPre=/bin/echo AT02_PROBE %n\n"
                    "ExecStartPre=" + PYTHON + " -I -c 'from spoolwarden import datastore_mode as dm; "
                    "print(\"AT02_START\",\"%n\",dm.read_mode().mode,flush=True)'\n")
    command("systemctl", "daemon-reload")


def observed(expected):
    required = set(WRITERS[:2])
    for unit in WRITERS:
        if (command("systemctl", "is-active", unit, success=False)[0] == 0
                or command("systemctl", "is-enabled", unit, success=False)[0] == 0):
            required.add(unit)
    command("journalctl", "--sync")
    logs = command("journalctl", "-b", "-o", "json", "--no-pager", "--grep=^AT02_(PROBE|START) ")[1]
    samples = {}
    pending = set()
    for line in logs.splitlines():
        row = json.loads(line)
        event, unit, *value = row["MESSAGE"].split()
        require(unit in WRITERS and row["_SYSTEMD_UNIT"] == unit, "writer probe identity mismatch")
        if event == "AT02_PROBE":
            require(unit not in pending, f"{unit} failed an earlier probe")
            pending.add(unit)
        else:
            require(unit in pending and value == [expected], f"{unit} mode before start differs from record")
            pending.remove(unit)
            samples.setdefault(unit, []).append(value[0])
    require(not pending and required <= samples.keys(), "missing or incomplete writer probe")
    return {"expected_writers": sorted(required), "before_start": samples}


# Two copies of the mode record, hex arguments. The product's reader refuses a wrong checksum; a serving Hub may raise the
# database epoch, and every other field stays as it was.
SAME_BINDING = """
import dataclasses, sys
from spoolwarden import datastore_mode as dm
before, after = (dataclasses.asdict(dm.parse(bytes.fromhex(text))) for text in sys.argv[1:])
raise SystemExit(0 if after.pop("epoch") >= before.pop("epoch") and after == before else 1)
"""


def bind():
    """The bound-off fixture: what an activation leaves in the database, the record and the files, with no data."""
    mode("LEGACY_SPLIT")
    require(installed("config.load()['modules']['enterprise']") == "True", "wrong bound fixture")
    command(PYTHON, "-I", "-B", "-c", GUARD + BIND, timeout=600)
    mode("ENTERPRISE_PG")


def toggles(case):
    if case == "toggle":
        mode("HOME")
        writer_probe()
        command(CLI, "modules", "enable", "enterprise", "--yes", timeout=1200)
        mode("LEGACY_SPLIT")
        samples = observed("LEGACY_SPLIT")
        command(CLI, "modules", "disable", "enterprise", "--yes", timeout=1200)
        return {"mode": expect_off(), **samples, "network_login": False}
    mode("ENTERPRISE_PG")
    require(installed("config.load()['modules']['enterprise']") == "True", "wrong bound fixture")
    before = [(ETC / f).read_bytes() for f in ("config.xml", "config.json")]
    rc, output = command(CLI, "modules", "disable", "enterprise", "--yes", success=False)
    require(rc == 1 and "uninstall flow" in " ".join(output.split()), "Enterprise disable did not report its refusal")
    require(before == [(ETC / f).read_bytes() for f in ("config.xml", "config.json")], "settings changed")
    record = RECORD.read_bytes()
    rc, _output = command(CLI, "modules", "apply", "--no-pair", timeout=1200)
    same, _output = command(PYTHON, "-I", "-c", SAME_BINDING, record.hex(), RECORD.read_bytes().hex(), success=False)
    require(same == 0, "the apply changed the mode record")
    require(before == [(ETC / f).read_bytes() for f in ("config.xml", "config.json")], "settings changed")
    require(hub("/api/ready")["ready"] is True, "the Hub is not ready")  # hub() accepts status 200 only
    return {"mode": mode("ENTERPRISE_PG"), "disable_refused": True, "settings_unchanged": True,
            "apply_rc": rc, "full_apply": "PASSED", "binding_unchanged": True, "ready": 200}


def boot(case, firewall, phase):
    evidence = BASE / "boot.json"
    if phase == "prepare":
        mode("HOME")
        require(not evidence.exists(), "boot fixture already prepared")
        writer_probe()
        roots = (RELEASE / "install/systemd", RELEASE / "systemd")
        source = next((root for root in roots if (root / CHECK).is_file()), None)
        require(source is not None, "missing release systemd directory")
        units = sorted(u for u in source.iterdir() if u.is_file() and (u.name.startswith(PREFIX) or u.name == CHECK))
        require(units and any(u.name == CHECK for u in units), "unit set missing")
        _, diagnostics = command("systemd-analyze", "verify", *units)
        require("ordering cycle" not in diagnostics.lower(), "ordering cycle")
        folder = SYSTEM / (CHECK + ".d")
        folder.mkdir(exist_ok=True)
        if case != "boot-missing":
            change = (f"InaccessiblePaths={ETC}/config.xml\n"
                      "CapabilityBoundingSet=~CAP_DAC_OVERRIDE CAP_DAC_READ_SEARCH\n"
                      if case == "boot-unreadable" else "ExecStart=\nExecStart=/bin/false\n")
            with (folder / "90-at02.conf").open("x") as f:
                f.write("[Service]\n" + change)
        # The fixture is a disposable clone. Retain the old record beside the canonical record.
        RECORD.rename(RECORD.with_name("at02-before.xml"))
        with evidence.open("x") as f:
            json.dump({"before": BOOT_ID.read_text().strip(), "units": len(units), "firewall": firewall}, f)
        return None
    require(phase == "verify", "boot case needs prepare then verify")
    data = json.loads(evidence.read_text())
    require(data["before"] != BOOT_ID.read_text().strip(), "guest did not reboot")
    require(data["before"] == firewall["boot"] and data["firewall"] == firewall,
            "pre-install isolation evidence changed across reboot")
    command("systemctl", "is-active", "multi-user.target")
    command("systemctl", "is-active", f"{PREFIX}-setup.socket")
    started = command("systemctl", "show", CHECK, "-p", "ExecMainStartTimestampMonotonic", "--value")[1]
    require(int(started) > 0, "oneshot did not execute")
    result = command("systemctl", "show", CHECK, "-p", "Result", "--value")[1].strip()
    require(result == ("exit-code" if case == "boot-failed" else "success"), "unexpected oneshot result")
    if case != "boot-missing":
        require(not RECORD.exists(), "failed check published a record")
        if case == "boot-unreadable":
            text = command("journalctl", "-b", "-u", CHECK, "--no-pager")[1].lower()
            require("the mode was not worked out, nothing was written" in text and "permission denied" in text,
                    "unreadable settings not reported")
    expected = "HOME" if case == "boot-missing" else "RECOVERY_REQUIRED"
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(30)
        sock.connect(f"/run/{PREFIX}-setup/setup.sock")
        sock.sendall(b"null\n")
        with sock.makefile("rb") as stream:
            reply = json.loads(stream.readline(65536))
        require(reply.get("ok") is False and reply["status"] == 400, "setup helper failed to answer")
    return {**data, "mode": mode(expected), **observed(expected), "socket_active": True,
            "oneshot_result": result, "oneshot_started": int(started)}


def install(case):
    require(not RECORD.exists(), "expected an installation without a mode record")
    fresh = case == "fresh"
    require((ETC / "config.xml").is_file() != fresh and NATIVE.exists() != fresh, "wrong installation baseline")
    require(DATABASE.is_file() == (case in ("update-legacy", "update-off")), "wrong Enterprise baseline")
    if not fresh:
        require((installed("bool(config.load()['modules'].get('enterprise'))") == "True") == (case == "update-legacy"),
                "wrong Enterprise setting")
    writer_probe()
    trace = BASE / "install.trace"
    command("strace", "-f", "-yy", "-qq", "-s", "512", "-o", trace, "-e",
            "trace=openat,rename,renameat,renameat2", "bash", RELEASE / "install.sh",
            *(["--mode", "server"] if fresh else []), timeout=1800)
    lines = trace.read_text(errors="replace").splitlines()
    publication = next(i for i, line in enumerate(lines) if "rename" in line and f'"{RECORD}"' in line and line.endswith("= 0"))
    require(not any((str(NATIVE) in line or f'"{NATIVE.name}"' in line)
                    and ("O_RDWR" in line or "O_CREAT" in line or "O_WRONLY" in line)
                    for line in lines[:publication]), "native writer before mode publication")
    require(NATIVE.stat().st_size > 0, "native inventory not created")
    expected = "HOME" if case in ("fresh", "update-home") else "LEGACY_SPLIT"
    result = {"mode": mode(expected), **observed(expected), "published": True}
    if case == "update-off":
        code = installed("setup_code.read() or ''")
        require(code, "no setup code in fixture")
        reply = hub("/setup/api/settings/general", {"code": code, "key": "server_name", "value": "Fixture"})
        require(reply.get("ok") and installed("config.load()['server_name']") == "Fixture", "setup save failed")
        result["setup_saved"] = True
    return result


def main():
    name, case, *extra = sys.argv[1:]
    site = lab()
    metadata = permit(name, case, site)
    firewall = firewall_proof(name, site)
    if not (case.startswith("boot-") and extra == ["verify"]):
        require(firewall["boot"] == BOOT_ID.read_text().strip(), "firewall evidence from another boot")
    if case.startswith("boot-"):
        result = boot(case, firewall, *extra)
    elif case == "bound-off" and extra == ["prepare"]:
        result = bind()
    elif case in ("toggle", "bound-off"):
        result = toggles(case)
    else:
        result = install(case)
    if result is not None:
        result.update(case=case, guest=name, revision=metadata["revision"],
                      boot=BOOT_ID.read_text().strip(), firewall=firewall)
        with (BASE / "result.json").open("x") as f:
            json.dump(result, f, sort_keys=True)


if __name__ == "__main__":
    main()
