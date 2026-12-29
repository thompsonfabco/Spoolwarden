"""The small faults of the updater's review (D1119): a second update, the questions before the download, a stop during
the last question and a full disk."""
from __future__ import annotations

import errno

import pytest

from spoolwarden import datastore_mode, release, update_preflight, updates, work_admission
from spoolwarden.bridge import registry


@pytest.mark.parametrize("mode, moving", [(datastore_mode.HOME, False), (datastore_mode.MIGRATING, True)])
def test_a_second_update_is_told_that_the_database_moves_only_when_it_does(monkeypatch, mode, moving):
    monkeypatch.setattr(datastore_mode, "read_mode", lambda: type("R", (), {"mode": mode})())
    refusal = datastore_mode.DatastoreRefused.__new__(datastore_mode.DatastoreRefused)
    Exception.__init__(refusal, "The database is being moved (maintenance window).")
    said = updates._held_words(refusal)
    assert ("database is being moved" in said) == moving
    assert moving or "another update" in said


@pytest.mark.parametrize("what", ["printer", "backup", "space", "unknown", None])
def test_what_refuses_an_update_is_asked_before_the_download(monkeypatch, what):
    def fail(error):
        def raising(*_a, **_k):
            raise error
        return raising

    monkeypatch.setattr(registry, "peek", lambda: {})
    monkeypatch.setattr(work_admission, "refresh", fail(work_admission.PrinterBusy("waiting for Prn")) if what == "printer"
                        else fail(OSError("cannot tell")) if what == "unknown" else lambda *_a: None)
    monkeypatch.setattr(update_preflight, "require_backup", fail(release.ReleaseError("no backup")) if what == "backup"
                        else lambda *_a: None)
    monkeypatch.setattr(update_preflight, "_program_space", fail(update_preflight.Unready("no room")) if what == "space"
                        else lambda: None)
    if what in ("printer", "backup", "space"):
        with pytest.raises(release.ReleaseError, match={"printer": "Prn", "backup": "backup", "space": "room"}[what]):
            update_preflight.ask_first({}, "0.9.0")
    else:
        update_preflight.ask_first({}, "0.9.0")


def test_a_full_disk_while_the_release_is_fetched_is_a_sentence(monkeypatch, tmp_path):
    def full(*_a, **_k):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(updates, "store", lambda: tmp_path)
    monkeypatch.setattr(release, "fetch", full)
    with pytest.raises(release.ReleaseError, match="No space left on device"):
        updates._download(None, "r", "0.9.0")


def test_a_full_disk_while_the_release_is_unpacked_is_a_sentence_and_not_a_failed_release(monkeypatch, tmp_path):
    def full(*_a, **_k):
        raise OSError(errno.ENOSPC, "No space left on device")

    refused: list = []    # the calls that note a release as failed
    monkeypatch.setattr(updates, "store", lambda: tmp_path)
    monkeypatch.setattr(updates.event_sink, "load_writer", lambda: None)
    monkeypatch.setattr(release, "verify_dir", lambda *_a: tmp_path / "t")
    monkeypatch.setattr(release, "extract", full)
    with pytest.raises(update_preflight.Unready, match="No space left on device"):
        with updates._unpacked("0.9.0", lambda: refused.append(1)):
            pass
    assert not refused


def test_a_stop_during_the_last_question_is_marked_as_nothing_changed(monkeypatch, tmp_path):
    def stopped():
        raise SystemExit(143)

    monkeypatch.setattr(updates, "store", lambda: tmp_path)
    monkeypatch.setattr(updates, "_units", lambda cfg: ([], []))
    monkeypatch.setattr(updates, "_mode_unfit_text", lambda v: None)
    monkeypatch.setattr(updates, "_take_transition_lock", lambda: None)
    with pytest.raises(SystemExit) as end:
        updates._install({}, "0.9.0", lambda cmd: 0, ready=tmp_path, last_check=stopped)
    assert getattr(end.value, "nothing_changed", False)
