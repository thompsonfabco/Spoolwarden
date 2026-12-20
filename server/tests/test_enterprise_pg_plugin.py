"""Proving tests for the PostgreSQL test cluster plugin (sw_pg), dependency pinning, and no-skip guard."""
from __future__ import annotations

import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tomllib
import xml.etree.ElementTree as ET

import pytest

from spoolwarden import apply
from spoolwarden.apply import egress as apply_egress

REPO = Path(__file__).resolve().parents[2]
PLUGIN_DIR = REPO / "tools" / "testenv_plugin"
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

import enterprise_no_skip  # noqa: E402
import sw_pg  # noqa: E402


# ---------------------------------------------------------------- Lazy import & discovery (cross-platform)

def test_importing_sw_pg_and_conftest_does_not_load_psycopg():
    """Importing the plugin or conftest must never eagerly import psycopg (Invariant 12)."""
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(PLUGIN_DIR)!r})\n"
        f"sys.path.insert(0, {str(REPO / 'server')!r})\n"
        f"sys.path.insert(0, {str(REPO / 'server' / 'tests')!r})\n"
        "import sw_pg\n"
        "import conftest\n"
        "assert 'psycopg' not in sys.modules, 'sw_pg or conftest eagerly imported psycopg'\n"
        "assert 'psycopg_pool' not in sys.modules, 'sw_pg or conftest eagerly imported psycopg_pool'\n"
        "print('lazy-ok')\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0 and proc.stdout.strip() == "lazy-ok", proc.stdout + proc.stderr


def test_find_pg_bin_windows_without_override_returns_none():
    assert sw_pg.find_pg_bin(env={}, platform="win32") is None


def test_find_pg_bin_linux_missing_fails_hard(tmp_path, monkeypatch):
    monkeypatch.setattr(sw_pg.shutil, "which", lambda _name: None)
    with pytest.raises(RuntimeError, match="PostgreSQL 16-18 binaries"):
        sw_pg.find_pg_bin(env={}, platform="linux", pg_root=tmp_path)


def test_find_pg_bin_picks_highest_supported_major(tmp_path, monkeypatch):
    for ver in ("15", "16", "18"):
        bdir = tmp_path / ver / "bin"
        bdir.mkdir(parents=True)
        for tool in ("initdb", "pg_ctl", "psql"):
            (bdir / tool).write_text("", encoding="utf-8")
            (bdir / f"{tool}.exe").write_text("", encoding="utf-8")
    monkeypatch.setattr(sw_pg, "probe_pg_major", lambda d: int(d.parent.name))
    found = sw_pg.find_pg_bin(env={}, platform="linux", pg_root=tmp_path)
    assert found == (tmp_path / "18" / "bin", 18)


def test_find_pg_bin_env_override_validates_directory_and_version(tmp_path, monkeypatch):
    bad_dir = tmp_path / "empty"
    bad_dir.mkdir()
    with pytest.raises(RuntimeError, match="SPOOLWARDEN_PG_BIN"):
        sw_pg.find_pg_bin(env={"SPOOLWARDEN_PG_BIN": str(bad_dir)}, platform="win32")

    good_dir = tmp_path / "pg16"
    good_dir.mkdir()
    for tool in ("initdb", "pg_ctl", "psql"):
        (good_dir / tool).write_text("", encoding="utf-8")
        (good_dir / f"{tool}.exe").write_text("", encoding="utf-8")
    monkeypatch.setattr(sw_pg, "probe_pg_major", lambda _d: 16)
    assert sw_pg.find_pg_bin(env={"SPOOLWARDEN_PG_BIN": str(good_dir)}, platform="win32") == (good_dir, 16)

    monkeypatch.setattr(sw_pg, "probe_pg_major", lambda _d: 15)
    with pytest.raises(RuntimeError, match="version 16\\+"):
        sw_pg.find_pg_bin(env={"SPOOLWARDEN_PG_BIN": str(good_dir)}, platform="linux")


def test_render_and_write_database_xml(tmp_path):
    cluster = sw_pg.PgCluster(
        socket_dir=tmp_path / "sock",
        port=54399,
        bin_dir=tmp_path / "bin",
        major=16,
        log_path=tmp_path / "pg.log",
    )
    out = sw_pg.write_database_xml(tmp_path / "etc", cluster, "t_42")
    assert out == tmp_path / "etc" / "enterprise" / "database.xml"
    root = ET.fromstring(out.read_text(encoding="utf-8"))
    assert root.tag == "enterprise-database"
    assert root.attrib["version"] == "1"
    srv = root.find("server")
    assert srv is not None
    assert srv.attrib["mode"] == "local"
    assert srv.attrib["major"] == "16"
    assert srv.attrib["port"] == "54399"
    assert srv.attrib["dbname"] == "t_42"
    assert srv.attrib["socket_dir"] == str(cluster.socket_dir)
    roles = root.find("roles")
    assert roles is not None
    assert set(roles.attrib.values()) == set(sw_pg.ALL_ROLES)


# ---------------------------------------------------------------- No-skip extension & F-083 (cross-platform)

def test_enterprise_no_skip_psycopg_and_postgresql_rules():
    node = "tests/test_enterprise_pg_plugin.py::test_example"
    win_reason = sw_pg.WINDOWS_SKIP_REASON
    assert not enterprise_no_skip.must_fail(win_reason, node, platform="win32")
    assert not enterprise_no_skip.must_fail(f"Skipped: {win_reason}", node, platform="win32")
    assert enterprise_no_skip.must_fail(win_reason, node, platform="linux")
    assert enterprise_no_skip.must_fail(f"Skipped: {win_reason}", node, platform="linux")

    for bad in (
        "no psycopg",
        "could not import 'psycopg': No module named 'psycopg'",
        "postgresql not installed",
        "PostgreSQL binaries missing",
        "Windows only: no psycopg",
        "Windows only: no postgresql",
        "no pyjwt",
    ):
        assert enterprise_no_skip.must_fail(bad, node, platform="linux"), bad
        assert enterprise_no_skip.must_fail(bad, node, platform="win32"), bad


def test_f083_helper_module_swallowed_import_fails_on_linux(tmp_path):
    """F-083: a test_enterprise_*.py test passing after a helper module in server/tests caught ImportError fails."""
    tests_dir = Path(__file__).resolve().parent
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(tests_dir)!r})\n"
        "from enterprise_no_skip import (\n"
        "    pytest_make_collect_report,\n"
        "    pytest_runtest_call,\n"
        "    pytest_runtest_makereport,\n"
        "    pytest_runtest_setup,\n"
        ")  # noqa: F401\n"
        "import pytest\n"
        "import helper_swallow\n"
        "@pytest.fixture\n"
        "def bad_setup_fixture():\n"
        "    helper_swallow.try_import_missing()\n"
        "    return True\n",
        encoding="utf-8",
    )
    (tmp_path / "helper_swallow.py").write_text(
        "def try_import_missing():\n"
        "    try:\n"
        "        import fk_no_such_module_f083  # noqa: F401\n"
        "    except ImportError:\n"
        "        return False\n"
        "    return True\n",
        encoding="utf-8",
    )
    (tmp_path / "test_enterprise_probe_f083.py").write_text(
        "import helper_swallow\n"
        "def test_call_helper_swallows_import():\n"
        "    if not helper_swallow.try_import_missing():\n"
        "        return\n"
        "    assert False\n"
        "def test_setup_helper_swallows_import(bad_setup_fixture):\n"
        "    assert bad_setup_fixture\n",
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    proc = subprocess.run(
        [
            sys.executable, "-m", "pytest", "-q", "-rA",
            "-p", "no:cacheprovider", "-p", "no:randomly",
            "-c", str(tmp_path / "pytest.ini"), "--rootdir", str(tmp_path), str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
        cwd=tmp_path,
    )
    out = proc.stdout + proc.stderr
    if sys.platform.startswith("linux"):
        assert re.search(r"^FAILED test_enterprise_probe_f083\.py::test_call_helper_swallows_import\b", out, re.M), out
        assert re.search(r"^FAILED test_enterprise_probe_f083\.py::test_setup_helper_swallows_import\b", out, re.M), out
    else:
        assert proc.returncode == 0, out


# ---------------------------------------------------------------- Packaging, pinning & CI/testenv wiring

def test_enterprise_requirements_pins_psycopg_pool_pyjwt_and_no_downgrades():
    reqs_path = REPO / "server" / "spoolwarden" / "enterprise-requirements.txt"
    text = reqs_path.read_text(encoding="utf-8")
    joined = re.sub(r"\\\s*\n\s*", " ", "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#")))
    pins: dict[str, tuple[str, list[str]]] = {}
    for line in filter(None, (ln.strip() for ln in joined.splitlines())):
        m = re.fullmatch(
            r"([A-Za-z0-9_.-]+)==([0-9][A-Za-z0-9.]*)(?:\s*;[^-]*)?((?:\s+--hash=sha256:[0-9a-f]{64})+)",
            line,
        )
        assert m, f"invalid pin line: {line[:120]}"
        pins[m[1].lower()] = (m[2], re.findall(r"sha256:([0-9a-f]{64})", m[3]))

    for pkg in ("psycopg", "psycopg-pool", "pyjwt", "typing-extensions"):
        assert pkg in pins, f"{pkg} missing from enterprise-requirements.txt"
        assert pins[pkg][1], f"{pkg} has no sha256 hashes"
    assert apply_egress.enterprise_downgrades(reqs_path) == []


def test_pyproject_package_data_includes_store_assets():
    data = tomllib.loads((REPO / "server" / "pyproject.toml").read_text(encoding="utf-8"))
    pkg_data = set(data["tool"]["setuptools"]["package-data"]["spoolwarden"])
    for asset in (
        "enterprise/store/manifest.xml",
        "enterprise/store/schema.xml",
        "enterprise/store/bootstrap.sql",
        "enterprise/store/migrations/*.sql",
    ):
        assert asset in pkg_data, asset


def test_testenv_scripts_and_workflow_wire_pg_plugin_and_root_tests():
    sh = (REPO / "tools" / "testenv.sh").read_text(encoding="utf-8")
    assert "-p sw_pg" in sh
    for node_id in (
        "tests/test_enterprise_c2_a_rootfs.py::test_f062_root_written_alerts_files_keep_the_state_folders_owner",
        "tests/test_enterprise_c2_a_rootfs.py::test_f062_a_folder_of_another_owner_renamed_in_as_events_is_refused",
        "tests/test_enterprise_c2_a_rootfs.py::test_p1_root_commands_and_helper_ops_touch_service_folders_only_through_the_wrappers[real-root]",
        "tests/test_enterprise_c2_a_rootfs.py::test_p1_modules_apply_steps_and_pairing_touch_service_folders_only_through_the_wrappers[real-root]",
        "tests/test_enterprise_pg_root_install.py",
    ):
        assert node_id in sh, node_id

    ps1 = (REPO / "tools" / "testenv.ps1").read_text(encoding="utf-8")
    assert "testenv_plugin" in ps1
    assert "-p sw_pg" in ps1

    yml = (REPO / ".github" / "workflows" / "server.yml").read_text(encoding="utf-8")
    assert "postgresql-16" in yml
    assert "create_main_cluster = false" in yml


# ---------------------------------------------------------------- Live throwaway PostgreSQL cluster tests

def test_pg_cluster_private_socket_and_settings(pg_cluster):
    import psycopg

    assert pg_cluster.major >= 16
    assert pg_cluster.log_path.is_file()
    if not sys.platform.startswith("win"):
        mode = stat.S_IMODE(pg_cluster.socket_dir.stat().st_mode)
        assert mode == 0o700, oct(mode)
    with psycopg.connect(pg_cluster.conninfo(dbname="postgres", user="postgres"), autocommit=True) as conn:
        assert conn.execute("SHOW fsync").fetchone()[0] == "off"
        assert conn.execute("SHOW timezone").fetchone()[0] == "UTC"
        assert conn.execute("SHOW log_statement").fetchone()[0] == "none"
        assert conn.execute("SHOW log_parameter_max_length").fetchone()[0] == "0"
        assert int(conn.execute("SHOW max_connections").fetchone()[0]) == 60


def test_pg_template_db_bootstraps_11_roles_and_schema(pg_cluster, pg_template_db):
    import psycopg

    assert pg_template_db == "sw_template"
    with psycopg.connect(pg_cluster.conninfo(dbname="postgres", user="postgres"), autocommit=True) as conn:
        rows = conn.execute(
            "SELECT rolname, rolcanlogin, rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls "
            "FROM pg_catalog.pg_roles WHERE rolname = ANY(%s)",
            (list(sw_pg.ALL_ROLES),),
        ).fetchall()
    by_name = {r[0]: r[1:] for r in rows}
    assert set(by_name) == set(sw_pg.ALL_ROLES)
    for role in sw_pg.LOGIN_ROLES:
        can_login, *privs = by_name[role]
        assert can_login is True, role
        assert not any(privs), (role, privs)
    for role in sw_pg.NOLOGIN_ROLES:
        can_login, *privs = by_name[role]
        assert can_login is False, role
        assert not any(privs), (role, privs)


def test_pg_db_isolates_database_and_writes_database_xml(pg_cluster, pg_db):
    assert pg_db.startswith("t_")
    db_xml = Path(os.environ["FK_ETC"]) / "enterprise" / "database.xml"
    assert db_xml.is_file()
    root = ET.fromstring(db_xml.read_text(encoding="utf-8"))
    srv = root.find("server")
    assert srv is not None
    assert srv.attrib["dbname"] == pg_db
    assert int(srv.attrib["port"]) == pg_cluster.port


def test_pg_role_conn_supports_all_11_roles(pg_role_conn):
    for role in sw_pg.ALL_ROLES:
        conn = pg_role_conn(role)
        who = conn.execute("SELECT current_user").fetchone()[0]
        assert who == role, (role, who)
        tz = conn.execute("SHOW timezone").fetchone()[0]
        assert tz == "UTC", (role, tz)
        if role in ("sw_service_r", "sw_web_r", "sw_helper_r", "sw_backup"):
            ro = conn.execute("SHOW default_transaction_read_only").fetchone()[0]
            assert ro == "on", (role, ro)

    with pytest.raises(ValueError, match="unknown"):
        pg_role_conn("sw_not_a_real_role")


def test_pg_ro_db_is_accessible_module_clone(pg_ro_db, pg_role_conn):
    assert pg_ro_db.startswith("ro_")
    conn = pg_role_conn("sw_owner", dbname=pg_ro_db)
    assert conn.execute("SELECT current_database()").fetchone()[0] == pg_ro_db


def test_pg_db_clone_and_drop_lifecycle(pg_cluster, pg_template_db):
    import psycopg
    from psycopg import sql

    scratch = "t_plugin_drop_check"
    sw_pg._clone_database(pg_cluster, pg_template_db, scratch, psycopg, sql)
    with psycopg.connect(pg_cluster.conninfo(dbname="postgres", user="postgres"), autocommit=True) as conn:
        exists = conn.execute("SELECT 1 FROM pg_catalog.pg_database WHERE datname = %s", (scratch,)).fetchone()
    assert exists is not None
    sw_pg._drop_database(pg_cluster, scratch, psycopg, sql)
    with psycopg.connect(pg_cluster.conninfo(dbname="postgres", user="postgres"), autocommit=True) as conn:
        gone = conn.execute("SELECT 1 FROM pg_catalog.pg_database WHERE datname = %s", (scratch,)).fetchone()
    assert gone is None


def test_a_database_keeps_what_was_committed_just_before_an_immediate_stop(pg_cluster, pg_template_db):
    """Some tests stop the server as a crash would. The clone's REVOKE and GRANT must be there after the start: with the
    REVOKE kept and the GRANT lost, no service can connect."""
    import psycopg
    from psycopg import sql

    scratch = "t_plugin_stop_check"

    def query(dbname, text, *values):
        with psycopg.connect(pg_cluster.conninfo(dbname=dbname, user="postgres"), autocommit=True) as conn:
            return conn.execute(text, values).fetchall()

    rights = "SELECT array_to_string(datacl, ' ') FROM pg_catalog.pg_database WHERE datname = %s"
    try:
        for i in range(5):
            sw_pg._clone_database(pg_cluster, pg_template_db, scratch, psycopg, sql)
            pg_cluster.stop()
            pg_cluster.start()
            assert query("postgres", rights, scratch) == query("postgres", rights, pg_template_db), f"round {i}"
            sw_pg._drop_database(pg_cluster, scratch, psycopg, sql)
    finally:
        if not pg_cluster.is_running():
            pg_cluster.start()
        sw_pg._drop_database(pg_cluster, scratch, psycopg, sql)


def test_pg_store_provides_all_five_process_handles(pg_store):
    assert set(pg_store) == set(sw_pg.PROCESS_NAMES)
    assert pg_store["service"].read is not None and pg_store["service"].write is not None
    assert pg_store["helper"].read is not None and pg_store["helper"].write is not None
    assert pg_store["owner"].read is not None and pg_store["owner"].write is not None
    assert pg_store["web"].read is not None and pg_store["web"].write is None
    assert pg_store["backup"].read is not None and pg_store["backup"].write is None
