"""The test harness's temporary HOME record, in this process and in child processes."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from spoolwarden import datastore_mode as dm

SERVER = Path(__file__).resolve().parents[1]    # the folder that holds the spoolwarden package
HARNESS = Path(__file__).resolve().parent / "datastore_harness"    # the conftest's child hook folder
PRINT_PATH = ("import sys; sys.path.insert(0, %r); from spoolwarden import datastore_mode as dm; "
              "print(dm.record_path())") % str(SERVER)    # a child that prints the record path it sees


def _run(args, env=None):
    r = subprocess.run([sys.executable, *args], capture_output=True, text=True, timeout=60,
                       env=env if env is not None else dict(os.environ))
    assert r.returncode == 0, r.stderr
    return r.stdout.strip().splitlines()


def test_every_test_reads_a_temporary_home_record():
    p = dm.record_path()
    assert p != dm.AUTHORITY_DIR / dm.RECORD_NAME and p.is_file()
    assert dm.parse(p.read_bytes()).mode == dm.HOME
    assert os.environ["SPOOLWARDEN_TEST_DATASTORE_RECORD"] == str(p)
    if os.name != "nt":
        assert dm.read_mode().mode == dm.HOME and dm.read_mode().ok


def test_each_test_gets_its_own_record(tmp_path):
    assert str(tmp_path) not in str(dm.record_path())  # outside the test's own tmp_path: listings there are unchanged


def test_a_child_process_reads_the_same_record():
    assert _run(["-c", PRINT_PATH])[-1] == str(dm.record_path())


def test_the_environments_own_sitecustomize_still_runs(tmp_path):
    other = tmp_path / "site"
    other.mkdir()
    (other / "sitecustomize.py").write_text("import os\nos.environ['SPOOLWARDEN_TEST_CHAINED'] = 'yes'\n", encoding="utf-8")
    env = dict(os.environ, PYTHONPATH=os.environ["PYTHONPATH"] + os.pathsep + str(other))
    out = _run(["-c", PRINT_PATH + "; import os; print(os.environ.get('SPOOLWARDEN_TEST_CHAINED'))"], env)
    assert out[-2:] == [str(dm.record_path()), "yes"]


def test_an_isolated_child_needs_its_named_launch_line():
    assert _run(["-I", "-B", "-c", PRINT_PATH])[-1] == str(dm.AUTHORITY_DIR / dm.RECORD_NAME)    # -I ignores PYTHONPATH
    line = (f"import sys; sys.path.insert(0, {str(HARNESS)!r}); import spoolwarden_record_hook; spoolwarden_record_hook.install(); "
            + PRINT_PATH)
    assert _run(["-I", "-B", "-c", line])[-1] == str(dm.record_path())


def test_a_child_without_the_variable_is_left_alone():
    env = {k: v for k, v in os.environ.items() if k != "SPOOLWARDEN_TEST_DATASTORE_RECORD"}
    assert _run(["-c", PRINT_PATH], env)[-1] == str(dm.AUTHORITY_DIR / dm.RECORD_NAME)


@pytest.mark.datastore_record
def test_the_mark_opts_out():
    assert dm.record_path() == dm.AUTHORITY_DIR / dm.RECORD_NAME
    assert "SPOOLWARDEN_TEST_DATASTORE_RECORD" not in os.environ
    assert str(HARNESS) not in os.environ.get("PYTHONPATH", "")


@pytest.mark.skipif(os.name == "nt", reason="the Windows Hub reads HOME whatever the record says (fixed in code)")
@pytest.mark.datastore_legacy_split
def test_an_enterprise_test_reads_a_legacy_split_record():
    """The conftest gives a test with the datastore_legacy_split mark a LEGACY_SPLIT record (both stores
    allowed, as today), in this process and in a child."""
    assert dm.read_mode().mode == dm.LEGACY_SPLIT
    assert dm.storage_backend_allowed(dm.read_mode().mode, "postgresql")
    line = "from spoolwarden import datastore_mode as dm; print(dm.read_mode().mode)"
    assert _run(["-c", "import sys; sys.path.insert(0, %r); " % str(SERVER) + line])[-1] == dm.LEGACY_SPLIT


def test_the_legacy_split_list_names_existing_enterprise_files_only():
    from conftest import _legacy_split_files
    names = _legacy_split_files()
    here = Path(__file__).resolve().parent
    assert "test_enterprise_pg_remote.py" in names and "test_print_management_webhooks_rows.py" in names
    assert not {"test_datastore_harness.py", "test_datastore_mode.py", "test_datastore_wiring.py"} & names   # own records
    assert all((here / n).is_file() for n in names)
    record_tests = {"test_datastore_harness.py", "test_datastore_mode.py", "test_datastore_wiring.py"}
    missing = sorted(p.name for p in here.glob("test_*.py")
                     if p.name not in names | record_tests and _uses_postgresql_fixture(p))
    assert not missing, f"PostgreSQL tests not on legacy_split_files.txt: {missing}"


_PG_FIXTURES = {"pg_data_root", "pg_cluster", "pg_template_db", "pg_db", "pg_ident_db", "pg_ro_db", "pg_store",
                "pg_role_conn", "pg_web_db", "pg_hub_db"}      # the PostgreSQL fixtures of tools/testenv_plugin/sw_pg.py


def _uses_postgresql_fixture(path: Path) -> bool:
    """Static: the file takes a sw_pg fixture (as an argument, or by name in usefixtures) or imports `enterprise_env`."""
    import ast
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and \
                {a.arg for a in n.args.args + n.args.kwonlyargs} & _PG_FIXTURES:
            return True
        if isinstance(n, ast.ImportFrom) and any(a.name == "enterprise_env" for a in n.names):
            return True
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value in _PG_FIXTURES:
            return True
    return False
