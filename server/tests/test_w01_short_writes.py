"""Short writes must not publish a torn usage record or a different, still valid port."""
import os

import pytest

from spoolwarden.bridge import usage
from spoolwarden.helper import ops_system


def _limit_writes(monkeypatch, payload, stall):
    """Write four real bytes at a time. Fail fast if a writer spins after zero progress."""
    write = os.write
    calls = []

    def limited(fd, data):
        if not calls and bytes(data) != payload:
            return write(fd, data)
        if calls and fd != calls[0]:
            return write(fd, data)
        calls.append(fd)
        assert len(calls) <= len(payload) + 1, "writer failed to make progress"
        if stall and len(calls) > 1:
            return 0
        return write(fd, data[:4])

    monkeypatch.setattr(os, "write", limited)
    return calls


@pytest.mark.parametrize("pending", [True, False], ids=["pending", "rollback"])
@pytest.mark.parametrize("stall", [False, True], ids=["short", "short_then_zero"])
def test_usage_append_keeps_complete_lines(tmp_path, monkeypatch, pending, stall):
    serial = "0948ZZ0A0000001"
    monkeypatch.setattr(usage, "_dir", lambda _: tmp_path)
    monkeypatch.setattr(usage, "_report", lambda *_: None)
    folder = tmp_path / usage.DIR
    folder.mkdir()
    path = folder / usage.PENDING if pending else tmp_path / usage.FILE
    previous = b'{"id":"first"}\n'
    path.write_bytes(previous)
    record = {"id": "second", "grams": 12.5}
    line = usage._line(record)

    with monkeypatch.context() as patch:
        calls = _limit_writes(patch, line, stall)
        if pending:
            if stall:
                with pytest.raises(OSError):
                    usage._pend(serial, record)
            else:
                usage._pend(serial, record)
        else:
            assert usage._old_form(serial, record) is (not stall)

    assert calls
    assert path.read_bytes() == (previous if stall else previous + line)


@pytest.mark.parametrize("stall", [False, True], ids=["short", "short_then_zero"])
def test_pending_port_never_publishes_valid_prefix(tmp_path, monkeypatch, stall):
    path = tmp_path / "pending_port"
    monkeypatch.setattr(ops_system, "_pending_port_path", lambda: path)
    path.write_bytes(b"8123\n")
    # The initial four bytes alone would pass the consumer's port range check.
    with monkeypatch.context() as patch:
        calls = _limit_writes(patch, b"12345\n", stall)
        if stall:
            with pytest.raises(OSError):
                ops_system._write_pending_port(12345)
        else:
            assert ops_system._write_pending_port(12345) == path

    assert calls
    assert path.read_bytes() == (b"8123\n" if stall else b"12345\n")
    assert not list(tmp_path.glob(".pending_port.*.tmp"))
    assert ops_system._consume_pending_port() == (8123 if stall else 12345)
