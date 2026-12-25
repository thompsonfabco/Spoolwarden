"""The offline queue and its folder watch: queue once, remove, hash once, delete the queue's own copies."""
from __future__ import annotations

from pathlib import Path

import pytest

from sw_sync import __main__ as cli, submit_queue, submit_store
from test_companion_submit import MockSubmitHub, _client_for


def _queue_command(monkeypatch, sdirs, sc, *words: str) -> int:
    """`submit-queue ...` as the command line reads it, on these folders and this client."""
    monkeypatch.setattr(cli, "_build_submit_client", lambda _dirs: (sdirs, sc))
    monkeypatch.setattr(submit_store.SubmitDirs, "from_base", lambda _base: sdirs)
    return cli.cmd_submit_queue(None, cli._parser().parse_args(["submit-queue", *words]))


def _folders(tmp_path: Path) -> tuple[submit_store.SubmitDirs, Path]:
    folder = tmp_path / "exports"
    folder.mkdir()
    return submit_store.SubmitDirs.from_base(tmp_path / "data"), folder


def test_watch_once_queues_what_is_in_the_folder(tmp_path, monkeypatch):
    sdirs, folder = _folders(tmp_path)
    (folder / "a.gcode").write_bytes(b"G28\n")
    with MockSubmitHub(tmp_path) as hub:
        assert _queue_command(monkeypatch, sdirs, _client_for(hub), "watch", str(folder), "--once",
                              "--interval", "0.01") == 0
    assert [r.filename for r in submit_store.list_records(sdirs)] == ["a.gcode"]


CONTEXT = {"admission_context_id": "c", "admission_epoch": "e", "idempotency_key": "k"}  # a context issued earlier


def _refused(sdirs, artifact: Path, status: str) -> submit_store.SubmitRecord:
    """A queued item the Hub did not take."""
    rec = submit_queue.enqueue(sdirs, None, artifact, context=CONTEXT)
    return submit_store.update_record(sdirs, rec.queue_id, lambda r: setattr(r, "status", status))


def _watch(sdirs, sc, folder: Path, said: list[str], ticks: int = 3) -> None:
    submit_queue.watch_folder(sdirs, sc, folder, poll_interval=0.02, settle_seconds=0.01, max_ticks=ticks,
                              say=said.append)


@pytest.mark.parametrize("status", ["failed", "reconciliation_required", "pending"])
def test_a_queued_item_can_be_removed_and_a_corrected_file_follows(tmp_path, monkeypatch, status):
    sdirs, folder = _folders(tmp_path)
    artifact = folder / "a.gcode"
    artifact.write_bytes(b"G28\n")
    old = _refused(sdirs, artifact, status)
    artifact.write_bytes(b"G28\nG1 X1\n")
    said: list[str] = []
    with MockSubmitHub(tmp_path) as hub:
        sc = _client_for(hub)
        _watch(sdirs, sc, folder, said)
        assert f"submit-queue remove {old.queue_id}" in " ".join(said)
        assert ("waits until" in " ".join(said)) == (status == "pending")  # a refused item is never sent
        assert _queue_command(monkeypatch, sdirs, None, "remove", old.queue_id, "--yes") == 0
        _watch(sdirs, sc, folder, said)
    assert [r.status for r in submit_store.list_records(sdirs)] == ["superseded", "pending"]
    assert artifact.read_bytes() == b"G28\nG1 X1\n"


def test_remove_leaves_a_sent_item_and_a_late_answer_reopens_nothing(tmp_path, monkeypatch):
    sdirs, folder = _folders(tmp_path)
    (folder / "a.gcode").write_bytes(b"G28\n")
    rec = _refused(sdirs, folder / "a.gcode", "pending")
    submit_queue.remove(sdirs, rec.queue_id)
    late = submit_store.update_record(sdirs, rec.queue_id, lambda r: setattr(r, "status", "failed"))
    assert late.status == "superseded"
    sent = _refused(sdirs, folder / "a.gcode", "submitted")
    assert _queue_command(monkeypatch, sdirs, None, "remove", sent.queue_id, "--yes") == 1
    assert submit_store.get_record(sdirs, sent.queue_id).status == "submitted"
    assert _queue_command(monkeypatch, sdirs, None, "remove", "no-such-id", "--yes") == 1


def test_the_watch_reads_an_unchanged_file_once(tmp_path, monkeypatch):
    sdirs, folder = _folders(tmp_path)
    held = folder / "held.gcode"
    held.write_bytes(b"G28\n")
    _refused(sdirs, held, "failed")
    held.write_bytes(b"G28\nG1 X1\n")  # a new version that stays held back
    (folder / "new.gcode").write_bytes(b"G28\nG1 Y1\n")
    real, read = submit_store.sha256_file, []

    def hashed(path):
        read.append(Path(path).name)
        return real(path)

    monkeypatch.setattr(submit_store, "sha256_file", hashed)
    with MockSubmitHub(tmp_path) as hub:
        _watch(sdirs, _client_for(hub), folder, [], ticks=8)
    assert read.count("held.gcode") == 1
    assert read.count("new.gcode") == 2  # the look, and once more right before it is sent
