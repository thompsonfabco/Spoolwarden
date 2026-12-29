"""F100: on a Hub whose database is PostgreSQL, every installed unit whose program reads it may read it, and no more.
Also the status rows of a preset build and a catalog update that failed, the build woken again when the database is
back (F100), and the sign-in page's way back (F3).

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
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from moved_store_fixtures import moved_pg  # noqa: F401 - the Hub on a real database

from spoolwarden import config, database_ask, datastore_mode, status, watch
from spoolwarden.apply import systemd_units
from spoolwarden.enterprise import store as store_mod
from spoolwarden.enterprise.store import admin_ops, cluster, pool, remote, render, restore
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


def test_the_jobs_start_after_the_database_and_do_not_start_it(tmp_path):
    _local_dropins(tmp_path)
    pg = ["postgresql@16-spoolwarden.service"]      # the database's unit
    for name in systemd_units.HUB_JOB_DB_UNITS:
        text = (tmp_path / f"etc/systemd/system/{name}.d/40-enterprise-db.conf").read_text(encoding="utf-8")
        assert _values(text, "After") == pg and not _values(text, "Wants") + _values(text, "Requires")
    for name in ("filament-kit.service", "filament-kit-web.service"):    # the Hub itself still starts it
        text = (tmp_path / f"etc/systemd/system/{name}.d/40-enterprise-db.conf").read_text(encoding="utf-8")
        assert _values(text, "Wants") == _values(text, "After") == pg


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


def test_a_burst_of_wakes_cannot_stop_the_build_s_path_unit_for_good():
    """A service that hits its start limit fails the path unit that starts it (unit-start-limit-hit)."""
    unit = (UNITS / "filament-kit-build.service").read_text(encoding="utf-8")
    assert _values(unit.split("[Service]")[0], "StartLimitIntervalSec") == ["0"]


T = 1_800_000_030.0     # half a minute past, so a rounded clock keeps the minute; the time the made-up failed run started
CATALOG_NEXT = "Sat 2027-01-16 00:00:00 UTC"    # what systemd says of the catalog's timer


def _job_status(monkeypatch, *, failed=(), build=None, check=None, waiting=False, schedule="daily", next_try=CATALOG_NEXT):
    """The build and catalog rows on a Hub whose `failed` units ran from T to T + 60."""
    from spoolwarden import library
    from spoolwarden.profiles import builds

    for name in ("FK_NO_SYSTEMD", "SPOOLWARDEN_NO_SYSTEMD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(builds, "status", lambda: build or {})
    monkeypatch.setattr(builds, "request_waiting", lambda: waiting)
    monkeypatch.setattr(library, "status", lambda: {"version": 7, "skipped": None, "source": "x", "url": "x",
                                                    "local": False, "last_check": check})
    monkeypatch.setattr(library, "schedule", lambda cfg: schedule)
    boot = time.time() - time.monotonic()       # systemd counts from boot

    def run(cmd, **kw):
        assert cmd[:2] == ["systemctl", "show"], cmd
        if cmd[2].endswith(".timer"):
            out = f"NextElapseUSecRealtime={next_try}\n"
        else:
            out = (f"ActiveState={'failed' if cmd[2] in failed else 'inactive'}\n"
                   f"ExecMainStartTimestampMonotonic={int((T - boot) * 1e6)}\n"
                   f"InactiveEnterTimestampMonotonic={int((T + 60 - boot) * 1e6)}\n")
        return SimpleNamespace(stdout=out)

    monkeypatch.setattr(status.subprocess, "run", run)
    rows = {r.key: r for r in status._profile_rows()}
    return rows.get("slicer-presets.build"), rows.get("filament-catalog.update")


def _said(at: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(at))


def _build_state(ok: bool, at: float) -> dict:
    return {"last_attempt": {"at": at, "ok": ok, "error": None if ok else "ValueError: boom"}}


ASKED_NEXT = ("The next change from Slicer Sync or the Filament Catalog tries it again; now: sudo spoolwarden presets "
              "build")  # what follows a failed build that no request waits for
UNIT_BUILD = "Slicer presets: last build failed: the build service stopped with an error; no good build yet. "  # unit's row


@pytest.mark.parametrize("build", [None, _build_state(True, T - 100), _build_state(False, T - 100)])
def test_status_says_a_build_failed_that_could_not_record_it(monkeypatch, build):
    row, _ = _job_status(monkeypatch, failed=("filament-kit-build.service",), build=build)
    assert row.state == status.FAIL
    assert row.text == UNIT_BUILD + f"Failed {_said(T + 60)}. " + ASKED_NEXT


def test_status_says_a_recorded_failure_when_and_what_happens_next(monkeypatch):
    row, _ = _job_status(monkeypatch, failed=("filament-kit-build.service",), build=_build_state(False, T + 5),
                         waiting=True)
    assert row.state == status.FAIL
    assert row.text == (f"Slicer presets: last build failed: ValueError: boom; no good build yet. Failed {_said(T + 5)}. "
                        "The Hub tries it again when the database is back or when the Hub restarts; now: sudo "
                        "spoolwarden presets build")


def test_status_forgets_a_failed_unit_after_a_later_good_build(monkeypatch):
    """A good build by the command leaves systemd's unit failed."""
    row, _ = _job_status(monkeypatch, failed=("filament-kit-build.service",), build=_build_state(True, T + 600))
    assert row is None or row.state != status.FAIL


def test_status_says_nothing_of_a_unit_that_is_not_failed(monkeypatch):
    build, catalog = _job_status(monkeypatch)
    assert build.text == "Slicer presets: no build yet (waiting for Slicer Sync)" and catalog is None


TIMER_NEXT = f"Next try by the daily timer: {CATALOG_NEXT}; now: sudo spoolwarden catalog update"  # with a timer


@pytest.mark.parametrize("check", [None, {"at": T - 100, "ok": True, "error": None},
                                   {"at": T - 100, "ok": False, "error": "HTTP 404"}])
def test_status_says_a_catalog_run_that_could_not_record_its_failure(monkeypatch, check):
    _, row = _job_status(monkeypatch, failed=("filament-kit-library.service",), check=check)
    assert row.state == status.FAIL
    assert row.text == (f"Filament Catalog update: the update service stopped with an error. Failed {_said(T + 60)}. "
                        + TIMER_NEXT)


def test_status_says_a_recorded_catalog_failure_and_a_later_good_check_ends_it(monkeypatch):
    unit = ("filament-kit-library.service",)
    _, row = _job_status(monkeypatch, failed=unit, check={"at": T + 5, "ok": False, "error": "HTTP 404"})
    assert row.state == status.INFO
    assert row.text == f"Filament Catalog update: HTTP 404. Failed {_said(T + 5)}. " + TIMER_NEXT
    assert _job_status(monkeypatch, failed=unit, check={"at": T + 600, "ok": True, "error": None})[1] is None


@pytest.mark.parametrize("schedule, next_try, said", [
    ("off", CATALOG_NEXT, "Scheduled updates are off; to try again: sudo spoolwarden catalog update"),
    ("daily", "", "No next try is planned (the update timer is not running); now: sudo spoolwarden catalog update"),
])
def test_status_names_no_next_try_that_is_not_coming(monkeypatch, schedule, next_try, said):
    _, row = _job_status(monkeypatch, check={"at": T, "ok": False, "error": "HTTP 404"}, schedule=schedule,
                         next_try=next_try)
    assert row.text.endswith(said)


@pytest.fixture
def woken(monkeypatch):
    """The builds the Hub woke: one entry each."""
    from spoolwarden.profiles import builds

    woken = []
    monkeypatch.setattr(builds, "_woken_at", None)
    monkeypatch.setattr(builds, "_wake_builder", lambda: woken.append(1))
    return woken


def _hub_loop(monkeypatch) -> watch.Loop:
    """The Hub's own 5-minute loop with nothing to look at but the database."""
    from spoolwarden import __main__ as hub

    monkeypatch.setattr("spoolwarden.events.sink.enterprise_log", lambda: True)
    monkeypatch.setattr(hub.event_sink, "set_sink", lambda sink: None)
    monkeypatch.setattr(hub.event_sink, "set_weight_hook", lambda hook: None)
    for name in ("_HEARD", "_LAST"):    # what an earlier test left of this process's answers
        monkeypatch.setattr(database_ask, name, [])
    monkeypatch.setattr(pool, "_POOLED_ASK", {})
    loop = hub.event_parts(None)[1]
    loop._sink = SimpleNamespace(conditions=lambda: [], write=lambda *a, **kw: None, keep=lambda *a, **kw: True)
    loop.watcher = loop._rows = None
    loop._check_devices = loop._check_humidity = loop._prune = lambda: None
    monkeypatch.setattr(watch, "check_disk", lambda *_a: None)
    return loop


def _ticks_until_read(loop) -> None:
    """Rounds until one reads the database again: a restarted server is not reached by the pool at once."""
    deadline = time.monotonic() + 60
    loop.tick()
    while loop._away and time.monotonic() < deadline:
        time.sleep(0.5)
        loop.tick()
    assert not loop._away


def test_the_hub_wakes_a_recorded_build_once_for_each_return_of_the_database(
        moved_pg, pg_cluster, woken, monkeypatch):
    from spoolwarden.profiles import builds

    loop = _hub_loop(monkeypatch)
    builds.request_rebuild("test")
    woken.clear()                       # the request's own wake: its build is what the outage stops
    builds.wake_pending()               # the Hub's start
    loop.tick()
    loop.tick()
    assert len(woken) == 1              # once, however many rounds
    # the database flaps; the second time it had answered a moment before, so the round's question counts as answered
    for returns, just_heard in ((2, False), (3, True)):
        pg_cluster.stop(mode="fast")
        if just_heard:
            database_ask.heard()
        else:
            database_ask._HEARD.clear()
        try:
            loop.tick()
            loop.tick()
            assert len(woken) == returns - 1    # nothing while it is away
        finally:
            pg_cluster.start()
        _ticks_until_read(loop)
        loop.tick()
        assert len(woken) == returns
    builds._set_state(handled={"started": time.time()})    # a build has handled the request
    pg_cluster.stop(mode="fast")
    try:
        loop.tick()
    finally:
        pg_cluster.start()
    _ticks_until_read(loop)
    loop.tick()
    assert len(woken) == 3


def test_no_build_is_woken_without_a_database(woken, monkeypatch, tmp_path):
    from spoolwarden.profiles import builds

    monkeypatch.setenv("FK_STATE", str(tmp_path))
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path))
    monkeypatch.setattr(datastore_mode, "read_mode", lambda path=None: datastore_mode.ModeState(datastore_mode.HOME))
    loop = _hub_loop(monkeypatch)
    builds.request_rebuild("test")
    assert builds._pending_request() is not None
    loop.tick()
    loop.tick()
    assert not woken


@pytest.mark.parametrize("fails", [False, True])
def test_a_database_upgrade_holds_the_jobs_back_and_starts_them_again(tmp_path, monkeypatch, fails):
    etc = tmp_path / "etc"
    (etc / "enterprise").mkdir(parents=True)
    db_xml = etc / "enterprise" / "database.xml"
    db_xml.write_text('<enterprise-database version="1"><server mode="local" cluster="spoolwarden" major="16" '
                      'socket_dir="/run/spoolwarden-db" port="5433" dbname="spoolwarden"/></enterprise-database>\n',
                      encoding="utf-8")
    monkeypatch.setattr(config, "paths",
                        lambda: SimpleNamespace(etc=etc, state=tmp_path / "state", web=tmp_path / "web"))
    steps: list[str] = []       # the commands run

    def fake_run(cmd, **kw):
        steps.append(" ".join(cmd))
        code = 1 if fails and cmd[0] == "pg_upgradecluster" else 0
        return SimpleNamespace(returncode=code, stdout="", stderr="no")

    monkeypatch.setattr(cluster, "cluster_info", lambda: cluster.ClusterInfo(
        16, "spoolwarden", Path("/run/spoolwarden-db"), 5433, Path("/var/lib/postgresql/16/spoolwarden"), True, True))
    for name in ("ensure_running", "reapply_config"):
        monkeypatch.setattr(cluster, name, lambda: None)
    monkeypatch.setattr(cluster, "check_config_drift", lambda: [])
    monkeypatch.setattr(restore, "dump_to_file", lambda out, *, conn=None: out.write_bytes(b"PGDMP") and None)
    monkeypatch.setattr(render, "apply_manifest", lambda conn: None)
    monkeypatch.setattr(render, "check_rls_gate", lambda conn: None)
    monkeypatch.setattr(store_mod, "reset_for_tests", lambda: None)
    monkeypatch.setattr(store_mod, "get", lambda proc="helper": SimpleNamespace(
        health=lambda: {"connected": True, "closed": False, "error": None}, write=None))
    monkeypatch.setattr(admin_ops, "_emit_root_event", lambda kind, data, **kw: None)

    def upgrade():
        conn = SimpleNamespace(commit=lambda: None, rollback=lambda: None, close=lambda: None)
        admin_ops.db_upgrade(target_major=18, backups_dir=tmp_path / "backups", database_xml=db_xml, run=fake_run,
                             installed_majors_fn=lambda: [16, 18], owner_conn=conn,
                             list_clusters_fn=lambda: [{"major": 16, "name": "spoolwarden", "port": 5433,
                                                        "status": "online"}])

    if fails:
        with pytest.raises(admin_ops.AdminOpError):
            upgrade()
    else:
        upgrade()
    upgraded = next(i for i, s in enumerate(steps) if s.startswith("pg_upgradecluster"))
    for unit in ("filament-kit-build.path", "filament-kit-library.timer"):
        assert steps.index(f"systemctl stop {unit}") < upgraded < steps.index(f"systemctl start {unit}")
    if fails:   # the Hub stays stopped, as before
        assert "systemctl start filament-kit.service" not in steps
    else:       # the path unit watches before the Hub's start wakes a build
        assert steps.index("systemctl start filament-kit-build.path") < steps.index("systemctl start filament-kit.service")


def _login_link(**query) -> str:
    page = asyncio.run(routes_auth.login_page(None, SimpleNamespace(query_params=query)))
    return re.search(r"href='([^']*)'", page.body.decode("utf-8")).group(1)


def test_the_sign_in_page_keeps_where_the_user_came_from():
    assert _login_link(next="/intake") == "/setup?next=%2Fintake#login"


@pytest.mark.parametrize("elsewhere", ["https://example.test/", "//example.test", "/\\example.test",
                                       "/\t/example.test", "intake", "/" + "a" * 300])
def test_the_sign_in_page_keeps_own_pages_only(elsewhere):
    assert _login_link(next=elsewhere) == "/setup#login"


# Node script: runs the page's sign-in outcome handler; prints where it went and how often it redrew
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
