"""The offline queue and its folder watch: queue once, remove, hash once, delete the queue's own copies."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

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
