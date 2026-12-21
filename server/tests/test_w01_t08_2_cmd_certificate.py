"""A restore onto a new machine says, before the confirmation, that it has its own certificate (D547)."""
from __future__ import annotations

from types import SimpleNamespace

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
