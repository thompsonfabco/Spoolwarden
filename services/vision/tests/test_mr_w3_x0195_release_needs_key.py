"""RTA-X0195: `update-models --release-version` without `--key-file` is refused before any work.

The updater ran tools/build_release.py without `--key-file`, which that script requires (argparse exit 2), so the run
ended in CalledProcessError after the ingest (and the training, when not skipped). It now refuses up front, and the CLI
says why with exit code 2."""
from __future__ import annotations

import subprocess

import pytest

from spoolwarden_vision.service import cli, updater


def _strict_build_release(calls):
    def run(cmd, check=False, cwd=None, **kw):
        calls.append(cmd)
        if "--key-file" not in cmd:  # tools/build_release.py: ap.add_argument("--key-file", required=True)
            raise subprocess.CalledProcessError(2, cmd)
        return subprocess.CompletedProcess(cmd, 0)
    return run


def test_release_without_key_is_refused_before_any_work(tmp_path, monkeypatch):
    calls: list = []
    monkeypatch.setattr(subprocess, "run", _strict_build_release(calls))
    with pytest.raises(ValueError, match="--key-file"):
        updater.run_one_click_update(
            source_dirs=[tmp_path / "in"], force=True, skip_train=True, skip_benchmark=True,
            archive_dir=tmp_path / "arch", feedback_xml=tmp_path / "fb.xml", feedback_images_dir=tmp_path / "img",
            release_version="9.9.9", key_file=None,
        )
    assert calls == []


def test_cli_says_why_and_exits_2(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(subprocess, "run", _strict_build_release([]))
    rc = cli.main(["update-models", "--source", str(tmp_path / "in"), "--release-version", "9.9.9"])
    assert rc == 2
    assert "--key-file" in capsys.readouterr().err
