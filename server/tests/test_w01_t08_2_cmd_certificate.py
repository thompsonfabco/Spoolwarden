"""A restore onto a new machine says, before the confirmation, that it has its own certificate (D547)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from spoolwarden.enterprise.store.restore import command


def test_the_notice_gives_this_machines_fingerprint_to_compare(tmp_path, monkeypatch):
    (tmp_path / "cert.pem").write_bytes(b"synthetic")
    monkeypatch.setattr(command.config, "paths", lambda: SimpleNamespace(etc=tmp_path))
    monkeypatch.setattr(command.pairing, "fingerprint", lambda _pem: "ab" * 32)
    lines = command._certificate_lines()
    assert "paired again" in lines[1] and "Compare this fingerprint" in lines[1]
    assert "".join(lines[2:]).replace(" ", "") == "ab" * 32


def test_the_notice_is_shown_before_a_confirmation_given_by_yes():
    said: list[str] = []                                            # what the owner was shown
    found = SimpleNamespace(host="h", created="c", kit="k", summary=lambda: {"files": 1})
    assert command._confirmed(None, found, yes=True, lost=False, ask=lambda _p: "", out=said.append,
                              certificate=["own certificate"])
    assert "own certificate" in said


@pytest.mark.parametrize("new_machine", [True, False])
def test_a_resume_shows_the_notice_on_a_new_machine_only(monkeypatch, new_machine):
    said: list[str] = []                                            # what the owner was shown
    monkeypatch.setattr(command, "_unfinished_restore", lambda: None)
    monkeypatch.setattr(command, "_step", lambda _word, run_word: run_word)    # the facts are not read here
    monkeypatch.setattr(command.restore_journal, "load", lambda *_a, **_k: SimpleNamespace(host_files=False))
    monkeypatch.setattr(command.files, "is_new_machine", lambda _journal: new_machine)
    monkeypatch.setattr(command.bound_run, "resume", lambda _connect: ["finished"])
    monkeypatch.setattr(command, "_certificate_lines", lambda: ["own certificate"])
    monkeypatch.setattr(command, "_with_services_stopped", lambda step, _run, out: [out(x) for x in step()] and 0)
    monkeypatch.setattr(command.leftovers, "remove", lambda: None)
    assert command.resume(out=said.append) == 0
    assert said == ["finished", "own certificate"] if new_machine else said == ["finished"]
