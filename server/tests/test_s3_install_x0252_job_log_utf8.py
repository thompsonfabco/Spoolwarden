"""RTA-X0252: the whole job log is handed out in pieces cut between characters, never inside one, so no replacement
marks appear at the 64 KiB boundaries."""
from __future__ import annotations

from spoolwarden.setup_console import jobs


def test_x0252_the_whole_log_is_cut_between_characters(monkeypatch, tmp_path):
    log = tmp_path / "job.log"
    body = "==> running a backup\n" + "€" * (jobs.MAX_LOG + 10) + "\n==> finished (exit 0)\n"
    log.write_bytes(body.encode("utf-8"))
    monkeypatch.setattr(jobs.helper, "job_log", lambda: log)
    got, start, parts = "", 0, 0
    while True:
        v = jobs.view(start, whole=True)
        if v["next"] == start:
            break
        got += v["text"]
        start = v["next"]
        parts += 1
        assert parts < 10
    assert parts > 1 and "�" not in got
    assert got == body
