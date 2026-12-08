"""The updater and installer files of the two-wheel release: the Piper pin is found through the `spoolwarden` dist
first, the schema check finds the Enterprise schema in either wheel or at the top of the release folder, and the
variables the updater and the station step read accept the new name as well as the old one."""
import importlib.metadata
import io
import tarfile
import zipfile
from pathlib import Path

import pytest

from spoolwarden import updates
from spoolwarden.apply import station_sync

SCHEMA = b'<schema version="7" compatible_from="3"/>\n'          # the made-up schema every release in these tests carries
PIPER = "piper-tts==1.8.0"                                         # the pin the program dist's [station-tts] extra holds


def _dist_info(site: Path, name: str, version: str, requires: list[str], extras: list[str]) -> None:
    """A dist-info folder under `site` that importlib.metadata finds when `site` is on the path."""
    info = site / f"{name.replace('-', '_')}-{version}.dist-info"
    info.mkdir(parents=True)
    lines = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
    lines += [f"Provides-Extra: {e}" for e in extras] + [f"Requires-Dist: {r}" for r in requires]
    (info / "METADATA").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_the_piper_pin_comes_from_spoolwarden_when_both_dists_are_installed(tmp_path, monkeypatch):
    site = tmp_path / "site"
    _dist_info(site, "spoolwarden", "2.0.0", [f'{PIPER} ; extra == "station-tts"', "starlette>=0.46"], ["station-tts"])
    _dist_info(site, "filament-kit", "2.0.0", ["spoolwarden==2.0.0"], [])            # the stub: no extra
    monkeypatch.syspath_prepend(str(site))
    asked = []
    real = importlib.metadata.requires
    monkeypatch.setattr(importlib.metadata, "requires", lambda name: asked.append(name) or real(name))
    assert station_sync._tts_requirements() == [PIPER]
    assert asked == ["spoolwarden"]                      # the stub is not asked when the program dist answers


def test_the_piper_pin_falls_back_to_filament_kit_only_when_spoolwarden_is_missing(tmp_path, monkeypatch):
    site = tmp_path / "site"
    _dist_info(site, "filament-kit", "0.7.6", [f'{PIPER} ; extra == "station-tts"'], ["station-tts"])   # the old program
    monkeypatch.syspath_prepend(str(site))
    asked = []
    real = importlib.metadata.requires

    def requires(name):
        asked.append(name)
        if name == "spoolwarden":
            raise importlib.metadata.PackageNotFoundError(name)
        return real(name)
    monkeypatch.setattr(importlib.metadata, "requires", requires)
    assert station_sync._tts_requirements() == [PIPER]
    assert asked == ["spoolwarden", "filament-kit"]

    def nothing_installed(name):
        raise importlib.metadata.PackageNotFoundError(name)
    monkeypatch.setattr(importlib.metadata, "requires", nothing_installed)
    assert station_sync._tts_requirements() == []        # neither installed: no pin, as before


def _tarball(top: str, members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in members.items():
            info = tarfile.TarInfo(f"{top}/{name}")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _wheel(path_in_wheel: str | None) -> bytes:
    """A wheel with the schema file at `path_in_wheel` (or none), as bytes."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("some/module.py", "X = 1\n")
        if path_in_wheel:
            z.writestr(path_in_wheel, SCHEMA)
    return buf.getvalue()


@pytest.fixture
def kept(tmp_path, monkeypatch):
    """`write(members)` stores a release tarball and points the updater's reader at it (signature checks are not
    what these tests are about)."""
    def write(members: dict[str, bytes]) -> None:
        tar = tmp_path / "kept.tar.gz"
        tar.write_bytes(_tarball("spoolwarden-9.9.9", members))
        monkeypatch.setattr(updates.release, "verify_dir", lambda folder, target: tar)
    monkeypatch.setattr(updates, "store", lambda: tmp_path / "releases")
    return write


@pytest.mark.parametrize("members", [
    # the two-wheel release: the stub wheel holds the file at the old package path, as the 0.7.x updaters expect
    {"filament_kit-9.9.9-py3-none-any.whl": _wheel("filament_kit/enterprise/store/schema.xml"),
     "spoolwarden-9.9.9-py3-none-any.whl": _wheel(None), "schema.xml": SCHEMA},
    # the program wheel alone holds it, at the new package path
    {"spoolwarden-9.9.9-py3-none-any.whl": _wheel("spoolwarden/enterprise/store/schema.xml"),
     "filament_kit-9.9.9-py3-none-any.whl": _wheel(None)},
    # only the top-level file
    {"spoolwarden-9.9.9-py3-none-any.whl": _wheel(None), "filament_kit-9.9.9-py3-none-any.whl": _wheel(None),
     "schema.xml": SCHEMA},
    # a one-wheel release, as before
    {"filament_kit-9.9.9-py3-none-any.whl": _wheel("filament_kit/enterprise/store/schema.xml")},
], ids=["stub-wheel", "program-wheel", "top-level-file", "one-wheel"])
def test_the_schema_requirement_is_found_in_every_release_shape(kept, members):
    kept(members)
    assert updates._target_schema_requirement("9.9.9") == (7, 3)


def test_a_release_without_the_schema_anywhere_has_no_requirement(kept):
    kept({"spoolwarden-9.9.9-py3-none-any.whl": _wheel(None), "filament_kit-9.9.9-py3-none-any.whl": _wheel(None)})
    assert updates._target_schema_requirement("9.9.9") is None


@pytest.mark.parametrize("env, expect", [
    ({"SPOOLWARDEN_NO_SYSTEMD": "1"}, True),
    ({"FK_NO_SYSTEMD": "1"}, True),
    ({}, False),
    ({"SPOOLWARDEN_NO_SYSTEMD": "0", "FK_NO_SYSTEMD": "1"}, False),      # the new name wins when both are set
])
def test_the_updater_reads_no_systemd_by_either_name(monkeypatch, env, expect):
    """Not root and not under the no-systemd switch: the updater asks for sudo; the switch, by either name, skips it."""
    import os
    for name in ("FK_NO_SYSTEMD", "SPOOLWARDEN_NO_SYSTEMD"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    asked = []
    monkeypatch.setattr(updates.output, "need_sudo", lambda *a, **k: asked.append(a))
    assert updates._require_root() is expect
    assert bool(asked) is (not expect)
    ran = []
    updates._systemctl(ran.append, "start", ["a.service"])
    assert bool(ran) is (not expect)                      # systemctl is skipped under the switch, by either name


@pytest.mark.parametrize("name", ["FK_STATION_TTS", "SPOOLWARDEN_STATION_TTS"])
def test_the_station_voice_step_reads_the_tts_choice_by_either_name(monkeypatch, capsys, name):
    for var in ("FK_STATION_TTS", "SPOOLWARDEN_STATION_TTS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv(name, "espeak")

    def boom():
        raise AssertionError("the Piper requirements are not looked up when espeak is chosen")
    monkeypatch.setattr(station_sync, "_tts_requirements", boom)
    station_sync._station_voice(None, "en_US-test")
    assert "the panel speaks with espeak-ng (no Piper voice)" in capsys.readouterr().out


@pytest.mark.parametrize("env, expect", [
    ({"SPOOLWARDEN_GITHUB_TOKEN": "new"}, "new"),
    ({"FK_GITHUB_TOKEN": "old"}, "old"),
    ({"SPOOLWARDEN_GITHUB_TOKEN": "new", "FK_GITHUB_TOKEN": "old"}, "new"),
    ({"SPOOLWARDEN_GITHUB_TOKEN": "", "FK_GITHUB_TOKEN": "old"}, None),      # set but empty still wins
    ({}, None),
])
def test_release_reads_the_token_by_either_name(monkeypatch, env, expect):
    from spoolwarden import release
    for name in ("SPOOLWARDEN_GITHUB_TOKEN", "FK_GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert release.read_token(None) == expect


def test_release_finds_the_demo_marker_under_either_state_name(tmp_path, monkeypatch):
    from spoolwarden import release
    new, old = tmp_path / "new", tmp_path / "old"
    for root in (new, old):
        (root / "demo").mkdir(parents=True)
    (old / "demo" / "demo.xml").write_text("<demo/>", encoding="utf-8")
    monkeypatch.delenv("SPOOLWARDEN_STATE", raising=False)
    monkeypatch.setenv("FK_STATE", str(old))
    assert release._demo_on() is True
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(new))          # the new name wins: its folder has no marker
    assert release._demo_on() is False


# every shell read of a variable that has a new name: (file, the expansion as written there, new name, old name, default)
SHELL_READS = [
    ("install/install.sh", "${SPOOLWARDEN_SYSTEMD_DIR:-${FK_SYSTEMD_DIR:-/etc/systemd/system}}", "SPOOLWARDEN_SYSTEMD_DIR",
     "FK_SYSTEMD_DIR", "/etc/systemd/system"),
    ("install/install.sh", "${SPOOLWARDEN_ETC:-${FK_ETC:-$ETC}}", "SPOOLWARDEN_ETC", "FK_ETC", "/etc/filament-kit"),
    ("install/install.sh", "${SPOOLWARDEN_NO_SYSTEMD:-${FK_NO_SYSTEMD:-}}", "SPOOLWARDEN_NO_SYSTEMD", "FK_NO_SYSTEMD", ""),
    ("install/uninstall.sh", "${SPOOLWARDEN_ETC:-${FK_ETC:-/etc/filament-kit}}", "SPOOLWARDEN_ETC", "FK_ETC",
     "/etc/filament-kit"),
    ("get.sh", "${SPOOLWARDEN_STATE:-${FK_STATE:-/var/lib/filament-kit}}", "SPOOLWARDEN_STATE", "FK_STATE",
     "/var/lib/filament-kit"),
]


def test_the_shell_texts_carry_the_nested_form_at_every_site():
    root = Path(__file__).resolve().parents[2]
    install = (root / "install/install.sh").read_text(encoding="utf-8")
    assert install.count("${SPOOLWARDEN_SYSTEMD_DIR:-${FK_SYSTEMD_DIR:-/etc/systemd/system}}") == 2
    assert install.count("${SPOOLWARDEN_NO_SYSTEMD:-${FK_NO_SYSTEMD:-}}") == 3
    assert install.count("${SPOOLWARDEN_ETC:-${FK_ETC:-$ETC}}") == 1
    assert "${FK_SYSTEMD_DIR:-/etc/systemd/system}" in install            # the pin in test_hostlayout stays a substring
    assert 'FK_ETC="$SAVED_DIR" SPOOLWARDEN_ETC="$SAVED_DIR"' in install   # a child process gets both names
    assert "FK_NO_SYSTEMD=1 SPOOLWARDEN_NO_SYSTEMD=1" in install
    uninstall = (root / "install/uninstall.sh").read_text(encoding="utf-8")
    assert 'DB_XML="${SPOOLWARDEN_ETC:-${FK_ETC:-/etc/filament-kit}}/enterprise/database.xml"' in uninstall
    assert uninstall.count("FK_ETC") == 1                                   # no read under the old name alone
    get = (root / "get.sh").read_text(encoding="utf-8")
    assert 'local state="${SPOOLWARDEN_STATE:-${FK_STATE:-/var/lib/filament-kit}}"' in get
    assert "SPOOLWARDEN_GITHUB_TOKEN" in get and get.count("_env_first(") == 3    # the definition and its two uses


@pytest.mark.parametrize("case, env, which", [
    ("new only", {"NEW": "n"}, "n"), ("old only", {"OLD": "o"}, "o"), ("both, new wins", {"NEW": "n", "OLD": "o"}, "n"),
    ("new empty, old used", {"NEW": "", "OLD": "o"}, "o"), ("neither, default", {}, None),
])
@pytest.mark.parametrize("rel, expr, new, old, default", SHELL_READS)
def test_each_shell_read_takes_the_new_name_first(rel, expr, new, old, default, case, env, which):
    import shutil
    import subprocess
    sh = shutil.which("sh")
    if not sh:
        pytest.skip("needs sh")
    names = {"NEW": new, "OLD": old}
    child = {names[k]: v for k, v in env.items()}
    want = {"n": child.get(new), "o": child.get(old), None: default}[which]
    r = subprocess.run([sh, "-c", f'ETC=/etc/filament-kit; printf %s "{expr}"'], env={"PATH": "/usr/bin:/bin", **child},
                       capture_output=True, text=True)
    assert r.stdout == want, (case, r.stdout)
