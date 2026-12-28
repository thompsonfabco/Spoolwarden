"""A build from unstable (last part 90 or higher) is never published: nothing fetches a release of its number or names one (D951)."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import spoolwarden
from spoolwarden import config, hub_view, klipper_cli, release, updates
from spoolwarden.backup import verifier
from spoolwarden.setup_console import device_tab
from test_release_files import _bash, _wrapper_half
from test_updates import Runner, _cfg, env, key, srv  # noqa: F401 - the fixtures
from test_w01_t07_4_downgrade import run_check

ROOT = Path(__file__).resolve().parents[2]  # the repository
RUNNING = spoolwarden.__version__          # the number this tree ships
UNSTABLE = "0.9.90"                        # the number unstable takes after 0.9.0


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _words(text: str) -> str:
    return " ".join(text.split())    # the messages are wrapped to the terminal


def test_an_unstable_number_is_never_published_and_the_shipped_release_number_is():
    assert release.unpublished(UNSTABLE) and not release.unpublished(RUNNING)
    assert release.unpublished("0.8.90") and release.unpublished("1.0.99")
    assert not release.unpublished("0.8.89") and not release.unpublished("0.9.0") and not release.unpublished("0.90.0")


def test_failed_update_without_a_kept_copy_fetches_no_release_of_the_running_number(env, srv, monkeypatch, capsys):
    monkeypatch.setattr(updates, "current_version", lambda: UNSTABLE)
    srv.add("0.8.2")
    srv.add("0.10.0")
    asked, fetcher = [], srv.fetcher()
    answer = fetcher.release
    fetcher.release = lambda repo=release.REPO, version=None: asked.append(version) or answer(repo, version)
    run = Runner(rc=3)
    assert updates.update(_cfg(env), fetcher=fetcher, run=run) == 1
    assert run.installed == ["spoolwarden-0.10.0"]
    assert UNSTABLE not in asked and "0.8.2" not in asked, asked
    assert not (env / "opt" / "releases" / "0.8.2").exists()
    err = _words(capsys.readouterr().err)
    assert config.FROM_FOLDER in err and "--version" not in err and "warning:" not in err, err


def test_an_unstable_hub_is_offered_the_coming_release_and_never_the_published_one(env, srv, monkeypatch):
    monkeypatch.setattr(updates, "current_version", lambda: UNSTABLE)
    srv.add("0.10.0")
    assert updates.check_info(_cfg(env), fetcher=srv.fetcher())["newer"] is True
    srv.add("0.8.2")    # now the latest, as it is today
    assert updates.check_info(_cfg(env), fetcher=srv.fetcher())["newer"] is False
    run = Runner()
    assert updates.update(_cfg(env), fetcher=srv.fetcher(), run=run) == 0
    assert run.installed == []


def test_a_cut_install_of_an_unstable_build_names_its_folder(env, capsys, monkeypatch):
    (env / "opt" / "venv").mkdir()
    (env / "opt" / "installing-release").write_text(UNSTABLE + "\n")
    assert updates.half_install() == config.FOLDER_COMMAND
    assert updates.summary()["half_install_from_folder"] is True
    monkeypatch.setattr(updates, "check_info", lambda cfg, fetcher=None: {"installed": UNSTABLE, "latest": "0.8.2",
                                                                         "newer": False, "held": None})
    assert updates.check(_cfg(env)) == 0
    out = _words(capsys.readouterr().out)
    assert config.FROM_FOLDER in out and "get.sh" not in out, out
    # a published release half in place is still repaired by get.sh
    (env / "opt" / "installing-release").write_text("0.10.0\n")
    assert updates.half_install() == config.GET_COMMAND + " --version 0.10.0"
    assert updates.summary()["half_install_from_folder"] is False


def test_a_newer_published_backup_is_still_repaired_by_get_sh():
    said = verifier.refusal(SimpleNamespace(kit="1.0.0"))
    assert f"{config.GET_COMMAND} --version 1.0.0" in said
    said = verifier.refusal(SimpleNamespace(kit="1.0.90"))
    assert config.FROM_FOLDER in said and "get.sh" not in said


@pytest.mark.skipif(not _bash(), reason="needs bash")
def test_the_wrapper_names_the_folder_after_a_cut_install_of_an_unstable_build(tmp_path):
    rc, _out, err = _wrapper_half(tmp_path, program=False,
                                  after=lambda releases: (releases.parent / "installing-release").write_text(UNSTABLE + "\n"))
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
    assert '[ -n "$version" ] || sw_refuse_older "${root##*-}" || {' in _read("get.sh")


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
    for rel in ("server/spoolwarden/__init__.py", "pc-sync/sw_sync/__init__.py"):  # a tree with that number
        (tmp_path / rel).parent.mkdir(parents=True)
        (tmp_path / rel).write_text(f'__version__ = "{UNSTABLE}"\n')
    env_vars = {**os.environ, "GITHUB_REF_NAME": "v" + UNSTABLE, "GITHUB_OUTPUT": str(tmp_path / "out")}
    done = subprocess.run([_bash(), "-eo", "pipefail", "-c", "\n".join(lines)], cwd=tmp_path, env=env_vars,
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 1 and "it is never published" in done.stdout, done.stdout + done.stderr
    assert f'-ge {release.UNSTABLE_PATCH} ]' in text


def _function(script: str, name: str) -> str:
    text = _read(script)
    start = text.index(f"\n{name}() {{") + 1
    return text[start:text.index("\n}\n", start) + 3]


def test_the_add_on_of_an_unstable_build_is_the_newest_published_one(env, srv, key, monkeypatch, capsys):
    monkeypatch.setattr(updates, "current_version", lambda: "0.8.90")
    srv.add("0.8.2", extra={klipper_cli.PACK: b"pack"})
    assert klipper_cli.pack(_cfg(env), fetcher=srv.fetcher()) == 0
    out = capsys.readouterr().out
    assert f"/releases/download/v0.8.2/{klipper_cli.PACK}" in out and "v0.8.90" not in out
    assert "published release 0.8.2." in _words(out) and "(0.8.90)" in _words(out)
    info = klipper_cli.pack_info("0.8.90", _cfg(env), fetcher=srv.fetcher())
    assert (info["version"], info["instead_of"]) == ("0.8.2", "0.8.90")
    # a number that was asked for by name stays as it is
    assert "instead_of" not in klipper_cli.pack_info("0.8.2", _cfg(env), fetcher=srv.fetcher())
    with pytest.raises(release.ReleaseError):
        klipper_cli.pack_info("0.9.90", _cfg(env), fetcher=srv.fetcher())


def test_a_client_on_the_newest_published_release_is_not_out_of_date(env, monkeypatch):
    monkeypatch.setattr(device_tab, "__version__", "0.8.90")
    paired = [{"id": "a", "name": "PC", "kind": "slicer-sync", "version": "0.8.2"},
              {"id": "b", "name": "old", "kind": "weigh-station", "version": "0.8.1"}]

    def rows():
        found = hub_view.devices({}, hub_version="0.8.90", paired=paired, readers=[])
        return {r["name"]: r["out_of_date"] for r in found}

    # before any check the last published release is the one judged by
    assert rows() == {"PC": False, "old": True} and not device_tab._judge("pc", "0.8.2")["out_of_date"]
    updates._write_state(latest={"version": "0.8.2"})
    assert rows() == {"PC": False, "old": True}
    assert not device_tab._judge("pc", "0.8.2")["out_of_date"]
    assert not device_tab._judge("station", "0.8.2")["out_of_date"]
    old = device_tab._judge("station", "0.8.1")
    assert old["newest_release"] is True and "the newest release is 0.8.2" in old["advice"], old
    # a published Hub judges by its own number, as before
    monkeypatch.setattr(device_tab, "__version__", "0.9.0")
    said = device_tab._judge("station", "0.8.2")
    assert said["advice"].startswith("Out of date (0.8.2; the Hub is 0.9.0).") and "newest_release" not in said


def test_an_unstable_hub_that_never_checked_judges_by_the_last_published_release(env, monkeypatch):
    built_in = updates.LAST_PUBLISHED
    assert not release.unpublished(built_in) and release.parse_version(built_in) < release.parse_version(RUNNING)
    monkeypatch.setattr(device_tab, "__version__", "0.8.90")

    def late(version):
        row = {"id": "a", "name": "PC", "kind": "slicer-sync", "version": version}
        rows = hub_view.devices({}, hub_version="0.8.90", paired=[row], readers=[])
        judged = [device_tab._judge(kind, version)["out_of_date"] for kind in ("pc", "station")]
        assert judged == [rows[0]["out_of_date"]] * 2, (version, judged, rows)
        return rows[0]["out_of_date"]

    assert late("0.6.2") and not late("0.8.2")
    updates._write_state(latest={"version": "0.8.3"})      # a stored check wins
    assert late("0.8.2") and updates.client_offer("0.8.90") == "0.8.3"
    assert updates.client_offer("0.9.0") == "0.9.0"        # a published Hub judges by its own number


@pytest.mark.skipif(not _bash() or os.name == "nt", reason="the fake installed program is a shell script")
def test_the_installer_names_the_way_back_after_an_older_release_went_over_the_hub(tmp_path):
    authority, venv, opt = tmp_path / "authority", tmp_path / "venv", tmp_path / "opt"
    packages = venv / "lib" / "python3.12" / "site-packages"
    for folder in (authority, opt, venv / "bin", packages / "spoolwarden", packages / "spoolwarden-0.8.2.dist-info"):
        folder.mkdir(parents=True)
    (authority / "datastore-mode.xml").write_text("<datastore-mode><mode>ENTERPRISE_PG</mode></datastore-mode>")
    program = venv / "bin" / "python"
    program.write_text("#!/bin/sh\nexit 1\n")      # 0.8.2 cannot answer: it has no datastore_mode
    program.chmod(0o755)
    script = (f"die() {{ printf 'error: %s\\n' \"$*\" >&2; exit 1; }}\nAUTHORITY_DIR={authority}\nVENV={venv}\n"
              f"OPT={opt}\n{_function('install/install.sh', 'refuse_held_restore')}refuse_held_restore\n")

    def said():
        return subprocess.run([_bash(), "-c", script], capture_output=True, text=True, timeout=30).stderr

    err = said()
    assert "sudo spoolwarden uninstall` (without --purge)" in err and "`sudo ./install.sh`" in err, err
    assert "datastore verify" not in err
    (packages / "spoolwarden" / "datastore_mode.py").write_text("")     # a program that knows the database
    assert "datastore verify" in said()
    notes = _read("release-notes/v0.9.0.md")
    assert "sudo spoolwarden uninstall" in notes and "without `--purge`" in notes


@pytest.mark.skipif(os.name == "nt", reason="the fake installed program is a shell script")
@pytest.mark.parametrize("installed, target, goes", [("0.8.90", "0.8.2", False), ("0.8.90", "0.9.0", True),
                                                     ("0.8.91", "0.8.90", True), ("0.9.1", "0.9.0", True)])
def test_get_sh_compares_with_the_installed_build_from_unstable(tmp_path, installed, target, goes):
    done = run_check(tmp_path, "ENTERPRISE_PG", target, installed=installed, minimum="0.8.2")
    assert (done.returncode == 0) is goes, done.stderr
    assert goes or f"older than {installed}" in done.stderr


def test_a_halfway_update_is_given_the_repair_status_names(env, capsys):
    (env / "opt" / "venv").mkdir()
    (env / "opt" / "installing-release").write_text("0.9.0\n")
    assert updates._restore(_cfg(env), "0.8.90", False, None, Runner()) == 1
    err = _words(capsys.readouterr().err)
    assert updates.half_install() in err and "--version 0.9.0" in err and config.FROM_FOLDER not in err, err


@pytest.mark.skipif(not _bash(), reason="needs bash")
def test_a_refused_get_sh_leaves_no_fetched_release(tmp_path):
    for name in ("0.8.1", "0.8.2"):
        (tmp_path / name).mkdir()
    drop = _function("get.sh", "sw_drop_fetched")
    # 0.8.1 was there before the download, 0.8.2 is what this run fetched
    for version in ("0.8.2", "0.8.1"):
        done = subprocess.run([_bash(), "-c", f"{drop}sw_drop_fetched . {version} 0.8.1"], cwd=tmp_path,
                              capture_output=True, text=True, timeout=30)
        assert done.returncode == 0, done.stderr
    assert [p.name for p in tmp_path.iterdir()] == ["0.8.1"]
    assert 'sw_drop_fetched "$SW_RELEASES" "${root##*-}" "$had"; exit 1; }' in _read("get.sh")
