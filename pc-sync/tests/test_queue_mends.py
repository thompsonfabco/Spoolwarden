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


def _copies(sdirs) -> list[str]:
    """The names of the queue's own copies."""
    return sorted(p.name for p in sdirs.staged_dir.iterdir())


def test_the_copy_of_a_sent_item_is_deleted_and_the_users_file_is_not(tmp_path):
    sdirs, folder = _folders(tmp_path)
    artifact = folder / "a.gcode"
    artifact.write_bytes(b"G28\n")
    with MockSubmitHub(tmp_path) as hub:
        sc = _client_for(hub)
        rec = submit_queue.enqueue(sdirs, sc, artifact)
        assert len(_copies(sdirs)) == 1
        assert submit_queue.process_item(sdirs, sc, rec.queue_id).status == "submitted"
        assert _copies(sdirs) == [] and artifact.read_bytes() == b"G28\n"
        Path(rec.staged_path).write_bytes(b"G28\n")  # as an older version left it
        assert submit_queue.retry_all(sdirs, sc) == []
        assert _copies(sdirs) == []
        assert [r.status for r in submit_store.list_records(sdirs)] == ["submitted"]

        again = submit_queue.new_order(sdirs, sc, rec.queue_id, confirm=True)  # made from the user's file
        assert _copies(sdirs) == [Path(again.staged_path).name]
        newer = submit_queue.new_order(sdirs, sc, again.queue_id, confirm=True)  # an unsent copy goes when replaced
        assert _copies(sdirs) == [Path(newer.staged_path).name]

        artifact.write_bytes(b"G28\nchanged\n")
        with pytest.raises(FileNotFoundError, match="submit FILE"):
            submit_queue.new_order(sdirs, sc, rec.queue_id, confirm=True)
    assert artifact.read_bytes() == b"G28\nchanged\n"


def test_a_watch_deletes_sent_copies_and_keeps_waiting_ones(tmp_path):
    sdirs, folder = _folders(tmp_path)
    for name in ("sent.gcode", "waiting.gcode"):
        (folder / name).write_bytes(name.encode())
    sent = _refused(sdirs, folder / "sent.gcode", "submitted")
    waiting = _refused(sdirs, folder / "waiting.gcode", "reconciliation_required")
    with MockSubmitHub(tmp_path) as hub:
        _watch(sdirs, _client_for(hub), folder, [])
    assert _copies(sdirs) == [Path(waiting.staged_path).name]
    assert (folder / "sent.gcode").exists() and submit_store.get_record(sdirs, sent.queue_id)


def test_remove_deletes_the_copy_only_of_what_the_hub_has(tmp_path):
    sdirs, folder = _folders(tmp_path)
    (folder / "a.gcode").write_bytes(b"a")
    (folder / "b.gcode").write_bytes(b"b")
    unsent = submit_queue.enqueue(sdirs, None, folder / "a.gcode", context=CONTEXT)
    stored = submit_queue.enqueue(sdirs, None, folder / "b.gcode", context={**CONTEXT, "artifact_id": "art"})
    for rec in (unsent, stored):
        submit_queue.remove(sdirs, rec.queue_id)
    assert _copies(sdirs) == [Path(unsent.staged_path).name]
    assert (folder / "b.gcode").exists()


def test_the_copy_of_a_replaced_item_goes_once_the_hub_has_the_content(tmp_path, monkeypatch):
    sdirs, folder = _folders(tmp_path)
    for name in ("a.gcode", "b.gcode", "c.gcode"):
        (folder / name).write_bytes(name.encode())
    stored = submit_queue.enqueue(sdirs, None, folder / "a.gcode", context={**CONTEXT, "artifact_id": "art"})
    unsent = submit_queue.enqueue(sdirs, None, folder / "b.gcode", context=CONTEXT)
    for rec in (stored, unsent):  # replaced, the copy left: an older version, or a kill before the unlink
        submit_store.update_record(sdirs, rec.queue_id, lambda r: setattr(r, "status", "superseded"))
    replaced = submit_queue.enqueue(sdirs, None, folder / "c.gcode", context=CONTEXT)  # not uploaded yet
    with MockSubmitHub(tmp_path) as hub:
        with monkeypatch.context() as killed:
            killed.setattr(submit_store, "drop_copy", lambda *_: None)
            new = submit_queue.new_order(sdirs, _client_for(hub), replaced.queue_id, confirm=True)
    submit_store.drop_sent_copies(sdirs, submit_store.list_records(sdirs))
    assert _copies(sdirs) == sorted(Path(r.staged_path).name for r in (unsent, new))


def test_new_order_copies_the_file_before_it_replaces_the_item(tmp_path, monkeypatch):
    sdirs, folder = _folders(tmp_path)
    (folder / "a.gcode").write_bytes(b"G28\n")
    old = submit_queue.enqueue(sdirs, None, folder / "a.gcode", context={**CONTEXT, "artifact_id": "art"})
    real = submit_store._stage_artifact_atomic

    def round_then_copy(src, dest):  # a watch's round between new-order's look and its copy
        rows = [submit_store.SubmitRecord(**r) for r in submit_store._load_journal_raw(sdirs)]  # the lock is held here
        submit_store.drop_sent_copies(sdirs, rows)
        assert [r.status for r in rows] == ["pending"]
        real(src, dest)

    monkeypatch.setattr(submit_store, "_stage_artifact_atomic", round_then_copy)
    with MockSubmitHub(tmp_path) as hub:
        new = submit_queue.new_order(sdirs, _client_for(hub), old.queue_id, confirm=True)
    assert [r.status for r in submit_store.list_records(sdirs)] == ["superseded", "pending"]
    assert _copies(sdirs) == [Path(new.staged_path).name]


def test_new_order_works_in_a_full_queue(tmp_path):
    sdirs, folder = _folders(tmp_path)
    for n in range(submit_store.DEFAULT_QUEUE_MAX_ITEMS):
        (folder / f"{n}.gcode").write_bytes(str(n).encode())
        last = submit_queue.enqueue(sdirs, None, folder / f"{n}.gcode", context=CONTEXT)
    with MockSubmitHub(tmp_path) as hub:
        assert submit_queue.new_order(sdirs, _client_for(hub), last.queue_id, confirm=True).status == "pending"


@pytest.mark.parametrize("older", [False, True])
def test_new_order_of_an_item_made_from_a_kept_copy_still_finds_the_users_file(tmp_path, older):
    sdirs, folder = _folders(tmp_path)
    artifact = folder / "a.gcode"
    artifact.write_bytes(b"G28\n")
    with MockSubmitHub(tmp_path) as hub:
        sc = _client_for(hub)
        first = submit_queue.enqueue(sdirs, sc, artifact)
        if older:  # the row an older version's new-order wrote: made from the copy, and naming it
            second = submit_store.stage_submission(
                sdirs, Path(first.staged_path), artifact_sha256=first.artifact_sha256, size_bytes=first.size_bytes,
                idempotency_key="k2", admission_context_id="c2", admission_epoch="e", artifact_id=first.artifact_id,
                context_issued_at=first.context_issued_at)
            submit_store.drop_copy(sdirs, first)
        else:
            second = submit_queue.new_order(sdirs, sc, first.queue_id, confirm=True)
        submit_store.update_record(sdirs, second.queue_id, lambda r: setattr(r, "status", "submitted"))
        submit_store.drop_sent_copies(sdirs, submit_store.list_records(sdirs))
        assert _copies(sdirs) == []
        third = submit_queue.new_order(sdirs, sc, second.queue_id, confirm=True)
    assert third.artifact_path == str(artifact)


def test_a_file_queued_by_a_relative_name_is_found_from_another_folder(tmp_path, monkeypatch):
    sdirs, folder = _folders(tmp_path)
    (folder / "rel.gcode").write_bytes(b"G28\n")
    with MockSubmitHub(tmp_path) as hub:
        sc = _client_for(hub)
        monkeypatch.chdir(folder)
        rec = submit_queue.enqueue(sdirs, sc, Path("rel.gcode"))
        assert submit_queue.process_item(sdirs, sc, rec.queue_id).status == "submitted"
        monkeypatch.chdir(tmp_path)
        assert submit_queue.new_order(sdirs, sc, rec.queue_id, confirm=True).status == "pending"
