"""F100: on a Hub whose database is PostgreSQL, every installed unit whose program reads it may read it, and no more.
Also the status row of a preset build that could not record its own failure, and the sign-in page's way back (F3).

Which units read the database is found by running each unit's own program with the database's door watched, not from
a list of names. Root units are left out: root reads everything it needs."""
from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import status
from spoolwarden.apply import systemd_units
from spoolwarden.enterprise.store import remote
from spoolwarden.setup_console.enterprise import routes_auth

REPO = Path(__file__).resolve().parents[2]                              # the checkout
UNITS = REPO / "install" / "systemd"                                    # the shipped unit files
AUTH_JS = REPO / "server/spoolwarden/setup_static/setup_enterprise_auth.js"    # the sign-in card
OPENED = 42                                                             # the probe's exit code: the database was asked for

# Runs one unit's program with the Hub on PostgreSQL; ends with OPENED at the first use of the database.
PROBE = """
import os, runpy, sys
from spoolwarden import datastore_mode
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store import conninfo

def opened(*a, **kw):
    os._exit(%d)

datastore_mode.read_mode = lambda *a, **kw: datastore_mode.ModeState(datastore_mode.ENTERPRISE_PG)
datastore_mode.guard_store = lambda *a, **kw: None
conninfo.load_config = conninfo.require_config = store.open_store = store.get = opened
kind, sys.argv = sys.argv[1], sys.argv[2:]
if kind == "module":
    runpy.run_module(sys.argv[0], run_name="__main__", alter_sys=True)
else:
    from spoolwarden.cli import main
    sys.exit(main(sys.argv[1:]))
""" % OPENED


def _values(text: str, key: str) -> list[str]:
    return [line.split("=", 1)[1] for line in text.splitlines() if line.startswith(key + "=")]


def _account_units() -> dict[str, str]:
    """Every shipped service that runs as an account of its own, not as root: name -> unit file text."""
    texts = {p.name: p.read_text(encoding="utf-8") for p in sorted(UNITS.glob("*.service"))}
    return {name: text for name, text in texts.items() if _values(text, "User") not in ([], ["root"])}


def _probe_argv(unit_text: str, folder: Path) -> list[str]:
    words = shlex.split(_values(unit_text, "ExecStart")[0])
    if "--legacy-policy" in words:      # root's takeover record: it picks routes, not where the data lives
        at = words.index("--legacy-policy")
        del words[at:at + 2]
    words = [str(folder / w.lstrip("/")) if w.startswith(("/var/", "/etc/")) else w for w in words]
    if words[0].endswith("/python"):
        assert words[1:3] == ["-I", "-m"], words
        return ["module", *words[3:]]
    assert words[0].endswith("/filament-kit"), words
    return ["cli", "filament-kit", *words[1:]]


def _reads_database(unit_text: str, folder: Path) -> bool:
    probe = folder / "probe.py"
    probe.write_text(PROBE, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("FK_", "SPOOLWARDEN_"))}
    env.update(FK_ETC=str(folder / "etc"), FK_STATE=str(folder / "state"), FK_BACKUPS=str(folder / "backups"),
               FK_NO_SYSTEMD="1", PYTHONPATH=str(REPO / "server"))
    for name in ("etc", "state", "backups", "var/lib/spoolwarden-inventory"):
        (folder / name).mkdir(parents=True, exist_ok=True)
    try:
        done = subprocess.run([sys.executable, str(probe), *_probe_argv(unit_text, folder)], env=env,
                              cwd=folder, capture_output=True, timeout=30, check=False)
    except subprocess.TimeoutExpired:
        return False        # it runs on without the database
    return done.returncode == OPENED


@pytest.fixture(scope="module")
def readers(tmp_path_factory) -> dict[str, str]:
    """The account units whose program asks for the database."""
    if os.name == "nt":
        pytest.skip("the units are Linux's")
    return {name: text for name, text in _account_units().items()
            if _reads_database(text, tmp_path_factory.mktemp("unit"))}


def test_the_probe_finds_the_programs_that_read(readers):
    """The watch itself: these are known to read, so a probe that sees nothing fails here and not silently."""
    assert {"filament-kit.service", "filament-kit-web.service", "filament-kit-build.service",
            "filament-kit-library.service", "filament-kit-inventory.service",
            "filament-kit-moonraker-inventory.service"} <= set(readers)


def _local_dropins(root: Path) -> None:
    def put(dest, data, mode):
        path = root / dest.lstrip("/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    systemd_units._write_enterprise_db_dropins(SimpleNamespace(root=root, dry=False, write=put), on=True,
                                               local=True, major=16)


def test_every_unit_that_reads_the_database_has_the_socket_s_group(readers, tmp_path):
    _local_dropins(tmp_path)
    without = []
    for name, text in readers.items():
        dropin = tmp_path / f"etc/systemd/system/{name}.d/40-enterprise-db.conf"
        full = text + (dropin.read_text(encoding="utf-8") if dropin.exists() else "")
        if "spoolwarden-db" not in " ".join(_values(full, "SupplementaryGroups")).split():
            without.append(name)
    assert not without


def test_the_jobs_start_after_the_database(tmp_path):
    _local_dropins(tmp_path)
    for name in ("filament-kit-build.service", "filament-kit-library.service"):
        text = (tmp_path / f"etc/systemd/system/{name}.d/40-enterprise-db.conf").read_text(encoding="utf-8")
        assert _values(text, "After") == _values(text, "Wants") == ["postgresql@16-spoolwarden.service"]


def test_the_group_goes_to_no_unit_that_does_not_read(readers, tmp_path):
    _local_dropins(tmp_path)
    given = {p.parent.name[:-2] for p in tmp_path.rglob("40-enterprise-db.conf")
             if "SupplementaryGroups=spoolwarden-db" in p.read_text(encoding="utf-8")}
    assert given <= set(readers)


@pytest.mark.parametrize("auth", ["cert", "scram-sha-256"])
def test_every_unit_that_reads_a_remote_database_has_its_login_and_address(readers, auth):
    cfg = {"mode": "remote", "host": "db.example.test", "hostaddr": "10.20.0.15", "port": 5432, "dbname": "spoolwarden",
           "sslmode": "verify-full", "sslrootcert": "/etc/filament-kit/enterprise/db-ca.pem", "auth": auth}
    dropins = {**remote.render_remote_dropins(cfg),
               **remote.render_inventory_dropins(cfg, systemd_units.INVENTORY_DB_UNITS, lambda _src: True)}
    by_unit = {path.parent.name[:-2]: text for path, text in dropins.items()}
    secret = "crt" if auth == "cert" else "pass"
    for name in readers:
        text = by_unit.get(name, "")
        assert re.search(rf"^LoadCredential=(db|inventory)_r\.{secret}:", text, re.M), name
        assert "IPAddressAllow=10.20.0.15/32" in text, name
    for name in ("filament-kit-build.service", "filament-kit-library.service"):     # the Hub's logins, no other
        assert by_unit[name] == by_unit["filament-kit.service"]


@pytest.mark.parametrize("unit_state, failed", [("failed", True), ("inactive", False)])
def test_status_says_a_build_failed_that_could_not_record_it(monkeypatch, unit_state, failed):
    from spoolwarden.profiles import builds

    monkeypatch.delenv("FK_NO_SYSTEMD", raising=False)
    monkeypatch.delenv("SPOOLWARDEN_NO_SYSTEMD", raising=False)
    monkeypatch.setattr(status, "_library_safe", lambda: iter(()))
    monkeypatch.setattr(builds, "status", lambda: {})
    asked = []      # the commands the row ran

    def run(cmd, **kw):
        asked.append(cmd)
        return SimpleNamespace(stdout=unit_state + "\n")

    monkeypatch.setattr(status.subprocess, "run", run)
    row = next(r for r in status._profile_rows() if r.key == "slicer-presets.build")
    assert ["systemctl", "is-failed", "filament-kit-build.service"] in asked
    if failed:
        assert row.state == status.FAIL
        assert row.text == ("Slicer presets: last build failed: the build service stopped with an error; "
                            "no good build yet")
    else:
        assert row.text == "Slicer presets: no build yet (waiting for Slicer Sync)"


def _login_link(**query) -> str:
    page = asyncio.run(routes_auth.login_page(None, SimpleNamespace(query_params=query)))
    return re.search(r"href='([^']*)'", page.body.decode("utf-8")).group(1)


def test_the_sign_in_page_keeps_where_the_user_came_from():
    assert _login_link(next="/intake") == "/setup?next=%2Fintake#login"


@pytest.mark.parametrize("elsewhere", ["https://example.test/", "//example.test", "/\\example.test",
                                       "/\t/example.test", "intake", "/" + "a" * 300])
def test_the_sign_in_page_keeps_own_pages_only(elsewhere):
    assert _login_link(next=elsewhere) == "/setup#login"


JS_DRIVER = """
let went = "", redrawn = 0;
const location = { search: process.argv[1], hash: "#login", assign: (to) => { went = to; } };
const refreshHook = async () => { redrawn += 1; };
const say = () => {}, SW = { t: (k) => k };
%s
handleSignInOutcome(JSON.parse(process.argv[2]), null, {}).then(() => console.log(JSON.stringify([went, redrawn])));
"""


@pytest.mark.parametrize("search, data, went", [
    ("?next=%2Fintake", {}, "/intake"),
    ("", {}, ""),
    ("?next=%2F%2Fexample.test", {}, ""),
    ("?next=%2F%5Cexample.test", {}, ""),
    ("?next=https%3A%2F%2Fexample.test", {}, ""),
    ("?next=%2F%09%2Fexample.test", {}, ""),
    ("?next=%2Fintake", {"mfa_enroll_required": True}, ""),
    ("?next=%2Fintake", {"mfa_required": True}, ""),
])
def test_a_finished_sign_in_goes_back_to_its_own_page(search, data, went):
    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    source = AUTH_JS.read_text(encoding="utf-8")
    part = source[source.index("// The page the sign-in was asked for"):source.index("function buildPasswordChangeForm")]
    done = subprocess.run([node, "-e", JS_DRIVER % part, "--", search, json.dumps(data)],
                          capture_output=True, text=True, timeout=30, check=False)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == f'["{went}",{0 if went else 1}]'
