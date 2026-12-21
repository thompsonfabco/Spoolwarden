"""W01 T08-5 (AT08-7): the drill of a converted Hub's archive proves it against its manifest, raises the live epoch
only, never binds its target, and refuses a target that is or may be the live database. No database server: the connection,
the throwaway cluster and the load are stand-ins."""
from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from spoolwarden import backup, backup_crypt, datastore_mode as dm
from spoolwarden.enterprise.store import datastore_epoch, drill, restore
from spoolwarden.enterprise.store.errors import StoreError
from spoolwarden.enterprise.store.restore import verifier

LIVE = "live-system"        # made-up system identifier of the live cluster
SCRATCH = "scratch-system"  # made-up system identifier of the drill's cluster
BLOB = "a" * 64             # made-up artifact digest
RUN = "1" * 32              # made-up identity of this drill run


class Target:
    """The throwaway cluster as the SQL reads of the drill see it."""

    def __init__(self, system=SCRATCH, row=False, loaded=("cut-1", 4)):
        self.system = system    # what pg_control_system answers
        self.row = row          # a cutover row before the load
        self.loaded = loaded    # the copied cutover row after it
        self.held = RUN         # the run identity the server was started with
        self.asked = ""         # the last statement
        self.statements = []    # every statement, to show none writes

    def cursor(self):
        return nullcontext(self)

    def close(self):
        pass

    def rollback(self):
        pass

    def execute(self, statement, params=None):
        self.asked = statement
        self.statements.append(statement)

    def fetchone(self):
        if "pg_control_system" in self.asked:
            return (self.system,)
        if "current_setting" in self.asked:
            return (self.held,)
        return self.loaded


def _manifest(**over):
    values = {"mode": dm.ENTERPRISE_PG, "cutover_id": "cut-1", "epoch": 4, "pg_major": 17,
              "artifact_blobs": ((BLOB, 3),)}
    return SimpleNamespace(**{**values, **over})


def _live(monkeypatch, system=LIVE):
    state = SimpleNamespace(mode=dm.ENTERPRISE_PG, record=SimpleNamespace(system_identifier=system))
    monkeypatch.setattr(dm, "read_mode", lambda: state)


@pytest.fixture
def archive(monkeypatch):
    """The stand-ins of verify_drill_archive; `seen` records the load."""
    seen = SimpleNamespace(target=Target(), loads=[], blobs={BLOB: "ok"})
    _live(monkeypatch)
    monkeypatch.setattr(verifier, "_connect", lambda conninfo, autocommit: seen.target)
    monkeypatch.setattr(verifier, "_cutover_refusal", lambda cur: "has a row" if seen.target.row else "")
    monkeypatch.setattr(verifier, "inspect_dumped_blobs", lambda dump, expected, pg_major: seen.blobs)
    load = SimpleNamespace(load=lambda conn, dump, manifest, work: seen.loads.append(dump))
    monkeypatch.setitem(__import__("sys").modules, restore.__name__ + ".load", load)
    monkeypatch.setattr(restore, "load", load, raising=False)
    return seen


def test_an_archive_is_loaded_into_a_separate_cluster_and_only_read_back(archive, tmp_path):
    verifier.verify_drill_archive("target", tmp_path / "d.dump", _manifest(), tmp_path / "work", run_id=RUN)
    assert archive.loads == [tmp_path / "d.dump"]
    assert all(statement.startswith("SELECT ") for statement in archive.target.statements)


@pytest.mark.parametrize("system,live,row", [
    (LIVE, LIVE, False),     # a live alias
    (SCRATCH, "", False),    # the live cluster cannot be told apart
    (SCRATCH, LIVE, True),   # already holds a cutover row
])
def test_a_live_or_unproven_target_is_refused_before_loading(archive, monkeypatch, tmp_path, system, live, row):
    archive.target = Target(system=system, row=row)
    _live(monkeypatch, live)
    with pytest.raises(StoreError, match="drill target refused"):
        verifier.verify_drill_archive("target", tmp_path / "d.dump", _manifest(), tmp_path / "work", run_id=RUN)
    assert archive.loads == []


def test_a_loading_connection_that_reaches_another_server_loads_nothing(archive, tmp_path):
    archive.target.held = None
    with pytest.raises(StoreError, match="drill target refused"):
        verifier.verify_drill_archive("target", tmp_path / "d.dump", _manifest(), tmp_path / "work", run_id=RUN)
    assert archive.loads == []


def test_a_target_substituted_during_the_load_is_refused(archive, monkeypatch, tmp_path):
    def swap(conn, dump, manifest, work):
        archive.target.system = "other-system"

    monkeypatch.setattr(restore.load, "load", swap)
    with pytest.raises(StoreError, match="not the cluster this drill loaded"):
        verifier.verify_drill_archive("target", tmp_path / "d.dump", _manifest(), tmp_path / "work", run_id=RUN)


@pytest.mark.parametrize("loaded,state,message", [
    (("cut-1", 5), "ok", "cutover and epoch"),
    (("cut-2", 4), "ok", "cutover and epoch"),
    (("cut-1", 4), "digest_mismatch", "artifacts are not whole"),
])
def test_a_changed_cutover_row_or_artifact_fails(archive, tmp_path, loaded, state, message):
    archive.target, archive.blobs = Target(loaded=loaded), {BLOB: state}
    with pytest.raises(StoreError, match=message):
        verifier.verify_drill_archive("target", tmp_path / "d.dump", _manifest(), tmp_path / "work", run_id=RUN)


@pytest.fixture
def run(monkeypatch, tmp_path):
    """drill._drill with no cluster; `calls` records what it did to the target and the live database."""
    calls = []
    _live(monkeypatch)
    monkeypatch.setenv("SPOOLWARDEN_DRILL_TMP", str(tmp_path / "base"))
    dump = tmp_path / "d.dump"
    dump.write_bytes(b"x")
    restore.manifest_sidecar_path(dump).write_bytes(b"x")
    manifest = _manifest()
    monkeypatch.setattr(drill, "last_result", lambda: None)
    monkeypatch.setattr(drill, "_save_last_result", lambda result: calls.append(("saved", result.ok)))
    monkeypatch.setattr(drill, "_make_socket_dir", lambda drill_dir: drill_dir / "sock")
    monkeypatch.setattr(drill, "_bootstrap_throwaway_cluster",
                        lambda d, s, run_id: calls.append(("cluster", "")) or (d / "pgdata", "host", 5432, False))
    monkeypatch.setattr(drill, "_stop_throwaway_cluster", lambda pgdata, as_postgres: None)
    for name, value in {
        "default_live_conninfo": lambda role: "live",
        "pending_marker": lambda: None,
        "_restore_pending_row_state": lambda conninfo: False,
        "read_dump_manifest": lambda sidecar: manifest,
        "make_conninfo": lambda **params: params["user"],
        "verify_drill_identity": lambda target, run_id: None,
        "verify_drill_archive": lambda target, path, found, work, run_id: calls.extend(
            [("load", target), ("dump", path.parent == work and path.read_bytes())]),
        "verify_drill_audit_chain": lambda target: None,
        "verify_drill_self_check": lambda target: None,
        "verify_drill_rls_samples": lambda target, restore_event: 5,
        "record_drill_event": lambda **event: calls.append(("event", event["reason"])),
        "run": lambda *args, **kwargs: calls.append(("restore", kwargs["target_conninfo"]))
        or SimpleNamespace(ok=False, details="older path"),
    }.items():
        monkeypatch.setattr(restore, name, value)
    monkeypatch.setattr(datastore_epoch, "record_epoch", lambda required: calls.append(("raise live", required)))
    return SimpleNamespace(calls=calls, dump=dump, manifest=manifest, monkeypatch=monkeypatch)


def test_the_drill_of_a_converted_archive_raises_the_live_epoch_and_never_restores_or_binds(run):
    result, restored = drill._drill(run.dump)
    assert result.ok, result.reason
    assert restored is None and result.removed_by_never_wider == {}
    assert "live datastore epoch was raised" in result.reason
    assert run.calls == [("cluster", ""), ("load", "postgres"), ("dump", b"x"), ("raise live", True),
                         ("saved", True), ("event", result.reason)]


def test_a_sealed_dump_is_opened_into_the_drill_folder(run):
    run.monkeypatch.setattr(backup, "read_password", lambda: "made-up-password")
    plain = run.dump.with_name("plain")
    plain.write_bytes(b"opened bytes")
    backup_crypt.encrypt_file(plain, run.dump, "made-up-password")
    plain.unlink()
    beside = sorted(run.dump.parent.iterdir())
    result, _restored = drill._drill(run.dump)
    assert result.ok, result.reason
    assert ("dump", b"opened bytes") in run.calls
    assert [p for p in sorted(run.dump.parent.iterdir()) if p.name != "base"] == beside


def test_a_failed_epoch_raise_after_a_good_drill_does_not_speak_of_a_dump(run):
    def fail(required):
        try:
            raise OSError("record not writable")
        except OSError as exc:
            raise StoreError("the epoch could not be raised; no dump was made") from exc

    run.monkeypatch.setattr(datastore_epoch, "record_epoch", fail)
    result, _restored = drill._drill(run.dump)
    assert not result.ok and "live epoch could not be raised" in result.reason
    assert "record not writable" in result.reason and "no dump" not in result.reason


def test_a_refused_target_fails_the_drill_without_a_live_raise(run):
    def refuse(*args, **kwargs):
        raise StoreError("drill target refused: live alias")

    run.monkeypatch.setattr(restore, "verify_drill_archive", refuse)
    result, _restored = drill._drill(run.dump)
    assert not result.ok and "live alias" in result.reason and result.failures_in_a_row == 1
    assert [name for name, _ in run.calls] == ["cluster", "saved", "event"]


@pytest.mark.parametrize("mode,message", [
    (dm.ENTERPRISE_PG, "no never-wider preview"),
    ("", "from before the move"),
])
def test_a_preview_on_a_converted_hub_is_refused_before_the_cluster_and_not_recorded(run, mode, message):
    run.manifest.mode = mode
    result, _restored = drill._drill(run.dump, preview=True)
    assert not result.ok and message in result.reason and result.failures_in_a_row == 0
    assert run.calls == []


def test_an_older_archive_on_a_converted_hub_is_named_as_from_before_the_move(run):
    run.manifest.mode = ""
    result, _restored = drill._drill(run.dump)
    assert not result.ok and "from before the move" in result.reason
    assert "The next backup can be tested." in result.reason
    assert [name for name, _ in run.calls] == ["saved", "event"]


def test_an_older_archive_still_goes_through_the_restore(run):
    run.manifest.mode = ""
    state = SimpleNamespace(mode=dm.LEGACY_SPLIT, record=None)    # not converted
    run.monkeypatch.setattr(dm, "read_mode", lambda: state)
    result, _restored = drill._drill(run.dump)
    assert not result.ok and "older path" in result.reason
    assert [name for name, _ in run.calls] == ["cluster", "restore", "saved", "event"]
