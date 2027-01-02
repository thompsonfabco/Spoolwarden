"""Opt-in Hub checks using only the existing synthetic authority and per-test clones."""
import os
from pathlib import Path
import subprocess
import sys

import pytest

from spoolwarden import datastore_mode as dm

pytestmark = pytest.mark.skipif(  # enable explicitly in the admitted Server run
    os.environ.get("PRE010_ISOLATION") != "1", reason="requires disposable fixture qualification"
)


@pytest.fixture
def box(monkeypatch, tmp_path, request):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "tools"))
    from qualification.fixtures import isolated
    worker = os.environ.get("PYTEST_XDIST_WORKER", "serial")
    with isolated(tmp_path, worker=worker, mode=request.param) as context:
        yield context
    assert not context.root.exists()


def _check_child(box):
    original = dm.record_path()
    assert original != dm.AUTHORITY_DIR / dm.RECORD_NAME
    assert original == Path(os.environ["SPOOLWARDEN_TEST_DATASTORE_RECORD"])
    payload = original.read_bytes()
    assert dm.parse(payload).mode == box.mode
    assert dm.read_mode().ok and dm.read_mode().mode == box.mode
    server = Path(__file__).resolve().parents[1]
    with box.child() as child:
        env = child.environment()
        record = child.root / dm.RECORD_NAME
        record.write_bytes(payload)
        env.update(SPOOLWARDEN_TEST_DATASTORE_RECORD=str(record),
                   SPOOLWARDEN_ETC=str(child.root / "config"),
                   SPOOLWARDEN_STATE=str(child.root / "state"),
                   SPOOLWARDEN_OPT=str(child.root / "programs"))
        subprocess.run([sys.executable, "-I", "-B", "-c", """
import os, sys
from pathlib import Path
server, mode = sys.argv[1:]
sys.path.insert(0, str(Path(server) / "tests/datastore_harness"))
import spoolwarden_record_hook
spoolwarden_record_hook.install()
sys.path.insert(0, server)
from spoolwarden import datastore_mode as dm
assert dm.record_path() == Path.cwd() / dm.RECORD_NAME
assert dm.read_mode().mode == mode and dm.read_mode().ok
assert "PGDATABASE" not in os.environ and "SPOOLWARDEN_SECRETS_KEY" not in os.environ
dm.record_path().unlink()
assert not dm.record_path().exists()
""", str(server), child.mode], env=env, cwd=child.root, check=True, timeout=60)
    assert not child.root.exists()
    assert original.read_bytes() == payload and dm.record_path() == original


@pytest.mark.parametrize("box", [dm.HOME], indirect=True)
def test_home(box):
    _check_child(box)


@pytest.mark.datastore_legacy_split
@pytest.mark.skipif(os.name == "nt", reason="Windows Hub always reads HOME")
@pytest.mark.parametrize("box", [dm.LEGACY_SPLIT], indirect=True)
def test_split(box):
    _check_child(box)
    assert dm.storage_backend_allowed(box.mode, 'postgresql')


@pytest.mark.datastore_record
@pytest.mark.skipif(os.name == "nt", reason="Enterprise authority requires Linux Hub")
@pytest.mark.parametrize("box", [dm.ENTERPRISE_PG], indirect=True)
@pytest.mark.parametrize("iteration", [1, 2])
def test_enterprise_clone(box, epg, iteration):
    from psycopg.errors import InsufficientPrivilege

    assert epg.record.database_name == epg.dbname
    _check_child(box)
    # Commit the same sentinel in each clone. A shared or recycled clone must fail.
    with epg.connect() as admin:
        assert admin.execute("SELECT to_regnamespace('fixture_private')").fetchone() == (None,)
        admin.execute("CREATE SCHEMA fixture_private")
        admin.execute("REVOKE ALL ON SCHEMA fixture_private FROM PUBLIC")
        admin.execute("CREATE TABLE fixture_private.witness (sample integer)")
        admin.execute("INSERT INTO fixture_private.witness VALUES (%s)", (iteration,))
    with epg.connect("sw_service_r") as reader:
        assert reader.execute("SELECT current_database(), current_user").fetchone() == (epg.dbname, "sw_service_r")
        assert reader.execute("SELECT epoch FROM sw_meta.datastore_singleton").fetchone() == (epg.record.epoch,)
        with pytest.raises(InsufficientPrivilege):
            reader.execute("SELECT sample FROM fixture_private.witness")
        assert reader.execute("SELECT current_user").fetchone() == ("sw_service_r",)
    with epg.connect() as admin:
        assert admin.execute("SELECT sample FROM fixture_private.witness").fetchall() == [(iteration,)]
