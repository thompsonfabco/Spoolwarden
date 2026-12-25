"""A build from unstable (0.8.90) is never published: nothing fetches a release of its number or names one (D951)."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import spoolwarden
from spoolwarden import config, release, updates
from spoolwarden.backup import verifier
from test_release_files import _bash, _wrapper_half
from test_updates import Runner, _cfg, env, key, srv  # noqa: F401 - the fixtures

ROOT = Path(__file__).resolve().parents[2]  # the repository
RUNNING = spoolwarden.__version__          # the number this tree ships


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _words(text: str) -> str:
    return " ".join(text.split())    # the messages are wrapped to the terminal


def test_the_shipped_number_is_one_that_is_never_published():
    assert release.unpublished(RUNNING)
    assert release.unpublished("0.8.90") and release.unpublished("1.0.99")
    assert not release.unpublished("0.8.89") and not release.unpublished("0.9.0") and not release.unpublished("0.90.0")


def test_failed_update_without_a_kept_copy_fetches_no_release_of_the_running_number(env, srv, monkeypatch, capsys):
    monkeypatch.setattr(updates, "current_version", lambda: RUNNING)
    srv.add("0.8.2")
    srv.add("0.9.0")
    asked, fetcher = [], srv.fetcher()
    answer = fetcher.release
    fetcher.release = lambda repo=release.REPO, version=None: asked.append(version) or answer(repo, version)
    run = Runner(rc=3)
    assert updates.update(_cfg(env), fetcher=fetcher, run=run) == 1
    assert run.installed == ["spoolwarden-0.9.0"]
    assert RUNNING not in asked and "0.8.2" not in asked, asked
    assert not (env / "opt" / "releases" / "0.8.2").exists()
    err = _words(capsys.readouterr().err)
    assert config.FROM_FOLDER in err and "--version" not in err and "warning:" not in err, err


def test_an_unstable_hub_is_offered_the_coming_release_and_never_the_published_one(env, srv, monkeypatch):
    monkeypatch.setattr(updates, "current_version", lambda: RUNNING)
    srv.add("0.9.0")
    assert updates.check_info(_cfg(env), fetcher=srv.fetcher())["newer"] is True
    srv.add("0.8.2")    # now the latest, as it is today
    assert updates.check_info(_cfg(env), fetcher=srv.fetcher())["newer"] is False
    run = Runner()
    assert updates.update(_cfg(env), fetcher=srv.fetcher(), run=run) == 0
    assert run.installed == []


def test_a_cut_install_of_an_unstable_build_names_its_folder(env, capsys, monkeypatch):
    (env / "opt" / "venv").mkdir()
    (env / "opt" / "installing-release").write_text(RUNNING + "\n")
    assert updates.half_install() == config.FOLDER_COMMAND
    assert updates.summary()["half_install_from_folder"] is True
    monkeypatch.setattr(updates, "check_info", lambda cfg, fetcher=None: {"installed": RUNNING, "latest": "0.8.2",
                                                                         "newer": False, "held": None})
    assert updates.check(_cfg(env)) == 0
    out = _words(capsys.readouterr().out)
    assert config.FROM_FOLDER in out and "get.sh" not in out, out
    # a published release half in place is still repaired by get.sh
    (env / "opt" / "installing-release").write_text("0.9.0\n")
    assert updates.half_install() == config.GET_COMMAND + " --version 0.9.0"
    assert updates.summary()["half_install_from_folder"] is False


def test_a_newer_published_backup_is_still_repaired_by_get_sh():
    said = verifier.refusal(SimpleNamespace(kit="1.0.0"))
    assert f"{config.GET_COMMAND} --version 1.0.0" in said
    said = verifier.refusal(SimpleNamespace(kit="1.0.90"))
    assert config.FROM_FOLDER in said and "get.sh" not in said


@pytest.mark.skipif(not _bash(), reason="needs bash")
def test_the_wrapper_names_the_folder_after_a_cut_install_of_an_unstable_build(tmp_path):
    rc, _out, err = _wrapper_half(tmp_path, program=False,
                                  after=lambda releases: (releases.parent / "installing-release").write_text(RUNNING + "\n"))
    assert rc == 1 and "from the folder it was unpacked in" in err and err.endswith(f"  {config.FOLDER_COMMAND}\n"), err
    assert "get.sh" not in err


@pytest.mark.skipif(not _bash(), reason="needs bash")
@pytest.mark.parametrize("version, again", [("0.8.90", "sudo ./install.sh, in the folder it was unpacked in"),
                                            ("0.9.0", "get.sh")])
def test_the_installer_of_an_unstable_build_names_its_folder(version, again):
    line = next(x for x in _read("install/install.sh").splitlines() if x.startswith('case "${WHEEL##*/}" in'))
    script = f"AGAIN=get.sh\nWHEEL=/x/spoolwarden-{version}-py3-none-any.whl\n{line}\nprintf '%s' \"$AGAIN\"\n"
    done = subprocess.run([_bash(), "-c", script], capture_output=True, text=True, timeout=30)
    assert done.stdout == again, done.stderr


def test_get_sh_checks_the_latest_release_as_it_checks_a_named_one():
    assert '[ -n "$version" ] || sw_refuse_older "${root##*-}" || exit 1' in _read("get.sh")


@pytest.mark.skipif(not _bash() or os.name == "nt", reason="runs the workflow's own shell step")
def test_the_release_workflow_refuses_an_unstable_tag(tmp_path):
    text = _read(".github/workflows/release.yml")
    step = text[text.index("- name: Check the tag against __version__"):]
    block = step[step.index("run: |\n") + len("run: |\n"):]
    lines = []
    for line in block.splitlines():
        if line.strip() and not line.startswith(" " * 10):
            break
        lines.append(line[10:])
    env_vars = {**os.environ, "GITHUB_REF_NAME": "v" + RUNNING, "GITHUB_OUTPUT": str(tmp_path / "out")}
    done = subprocess.run([_bash(), "-eo", "pipefail", "-c", "\n".join(lines)], cwd=ROOT, env=env_vars,
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 1 and "it is never published" in done.stdout, done.stdout + done.stderr
    assert f'-ge {release.UNSTABLE_PATCH} ]' in text
