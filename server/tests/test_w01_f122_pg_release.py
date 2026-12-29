"""F122: the PostgreSQL packages follow this Ubuntu (24.04 has 16, 26.04 has 18) in every list, from one place; a Hub's
own cluster keeps its version; an unknown version is told before anything is installed."""
from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from spoolwarden import apply, config, modules, pg_release
from spoolwarden.apply import Action, ApplyError
from spoolwarden.apply import systemd_units as units
from spoolwarden.enterprise.store import cluster
from spoolwarden.enterprise.store.health import probes

from test_enterprise_pg_apply import FakeRunner, INSTALL

REPO = Path(__file__).resolve().parents[2]  # repository root
RELEASES = [("24.04", 16), ("26.04", 18)]  # the two Ubuntu LTS a Hub runs on, with their PostgreSQL


def _names(major: int) -> set[str]:
    return {"postgresql-common", f"postgresql-{major}", f"postgresql-client-{major}", "libpq5"}


def _host(monkeypatch, tmp_path, version: str, apt: str | None = None) -> None:
    """This computer says it is Ubuntu `version`; apt-cache names `apt` as what `postgresql` depends on."""
    os_release = tmp_path / "os-release"
    os_release.write_text(f'NAME="Ubuntu"\nID=ubuntu\nVERSION_ID="{version}"\n', encoding="utf-8")
    real = pg_release.distro_major
    monkeypatch.setattr(pg_release, "distro_major", lambda **kw: real(os_release=os_release))

    def run(cmd, **kw):
        assert cmd == ["apt-cache", "depends", "postgresql"] and kw["env"]["LC_ALL"] == "C"
        out = f"postgresql\n  Depends: postgresql-{apt}\n |Depends: debconf\n" if apt else ""  # apt-cache's words
        return subprocess.CompletedProcess(cmd, 0 if apt else 100, stdout=out, stderr="")

    monkeypatch.setattr(pg_release.subprocess, "run", run)


def _cluster(root: Path, major: int) -> None:
    conf = root / f"etc/postgresql/{major}/spoolwarden/postgresql.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text("", encoding="utf-8")


def _planned() -> set[str]:
    cfg = modules.set_mode(config._merge(config.DEFAULTS, {}), "server")
    cfg["modules"]["enterprise"] = True
    return {a.arg for a in apply.plan(cfg) if a.kind == "apt" and ("postgresql" in a.arg or a.arg == "libpq5")}


def _preflight(path: Path = REPO / "install" / "migrate_preflight.py"):
    spec = importlib.util.spec_from_file_location("f122_preflight", path)
    mod = importlib.util.module_from_spec(spec)
    import sys
    sys.modules[spec.name] = mod    # its dataclass looks itself up there
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize(("version", "major"), [*RELEASES, ("24.10", 16), ("25.04", 17), ("25.10", 17)])
def test_an_ubuntu_in_the_table_needs_no_answer_from_apt(monkeypatch, tmp_path, version, major):
    _host(monkeypatch, tmp_path, version)
    assert cluster.distro_default_major() == major


def test_a_newer_ubuntu_takes_what_apt_offers_and_no_guess(monkeypatch, tmp_path):
    _host(monkeypatch, tmp_path, "28.04", apt="17")
    assert cluster.distro_default_major() == 17
    _host(monkeypatch, tmp_path, "28.04")
    assert cluster.distro_default_major() is None


@pytest.mark.parametrize(("version", "major"), RELEASES)
def test_the_plan_asks_apt_for_this_ubuntus_packages(monkeypatch, tmp_path, version, major):
    _host(monkeypatch, tmp_path, version)
    assert _planned() == _names(major)


def test_a_hub_moved_to_26_04_keeps_its_16(monkeypatch, tmp_path):
    _host(monkeypatch, tmp_path, "26.04")
    _cluster(tmp_path, 16)
    real = pg_release.cluster_major
    monkeypatch.setattr(pg_release, "cluster_major", lambda **kw: real(root=tmp_path))
    assert _planned() == _names(16)
    runner = FakeRunner(installed_pkgs=_names(16))
    assert set(cluster.snapshot_preexisting_pg(run=runner, root=tmp_path)["preexisting_packages"]) == _names(16)


@pytest.mark.parametrize(("version", "major"), RELEASES)
def test_the_record_names_the_packages_of_the_version_installed(monkeypatch, tmp_path, version, major):
    monkeypatch.delenv("FK_NO_SYSTEMD", raising=False)
    _host(monkeypatch, tmp_path, version)
    monkeypatch.setattr(cluster, "run_bootstrap", lambda port, **kw: None)
    monkeypatch.setattr(cluster, "migrate_and_import_events", lambda **kw: (0, 0))
    runner = FakeRunner(installed_pkgs={"libpq5"})
    root = tmp_path / "root"  # the host's files, as the apply sees them
    apply.execute([Action("enterprise_db_prep"), Action("enterprise_db", "on")], run=runner, resources=INSTALL, root=root)
    record = dict(line.split("=", 1) for line in cluster.marker_path(major, root=root).read_text().splitlines())
    assert set(record["installed_packages"].split()) == _names(major) - {"libpq5"}
    assert record["preexisting_packages"] == "libpq5"


@pytest.mark.parametrize(("apt", "words"), [(None, "cannot tell which PostgreSQL"), ("19", "offers PostgreSQL 19")])
def test_an_unknown_version_is_told_before_anything_is_installed(monkeypatch, tmp_path, apt, words):
    _host(monkeypatch, tmp_path, "28.04", apt=apt)
    runner = FakeRunner()
    with pytest.raises((ApplyError, cluster.ClusterError), match=words):
        apply.execute([Action("enterprise_db_prep"), Action("apt", "libpq5"), Action("enterprise_db", "on")],
                      run=runner, resources=INSTALL, root=tmp_path / "root")
    assert not [c for c in runner.calls if c[0] in ("apt-get", "pg_createcluster")]


@pytest.mark.parametrize(("version", "major"), RELEASES)
def test_the_disk_estimate_budgets_this_ubuntus_packages(monkeypatch, tmp_path, version, major):
    _host(monkeypatch, tmp_path, version)
    pf = _preflight()
    release = pf.pg_release()  # the module the preflight loads by path
    monkeypatch.setattr(release, "package_major", lambda **kw: pg_release.distro_major())
    monkeypatch.setattr(pf, "pg_release", lambda: release)
    missing = pf.missing_packages({"enterprise"}, installed=lambda n: n in pf.BASE_PACKAGES)
    assert set(missing) == _names(major)
    needs = pf.disk_needs(lib=tmp_path, opt=tmp_path, state=tmp_path / "none", db_bytes=0, release_dir=None,
                          packages=[f"postgresql-{major}", f"postgresql-client-{major}"], program=True)
    assert {what: size for what, _, size in needs}["the packages"] == (512 + 64) * pf.MIB


def test_the_release_carries_the_file_the_preflight_loads(tmp_path):
    assert 'cp "server/$pkg/pg_release.py" "$stage/install/"' in (REPO / "tools/make_release.sh").read_text("utf-8")
    shutil.copy(REPO / "install" / "migrate_preflight.py", tmp_path)
    shutil.copy(REPO / "server" / "spoolwarden" / "pg_release.py", tmp_path)
    assert _preflight(tmp_path / "migrate_preflight.py").pg_release().UBUNTU_MAJORS == pg_release.UBUNTU_MAJORS


def test_the_health_check_reads_the_same_place(monkeypatch):
    monkeypatch.setattr(pg_release, "distro_major", lambda **kw: 17)
    assert probes._distro_default_pg_major() == 17


def test_the_advice_after_a_failed_install_says_how_to_find_the_missing_package(capsys):
    with pytest.raises(ApplyError):
        apply.executor._fail(Action("apt", "postgresql-18 libpq5"), OSError("no"))
    assert "`apt-get -s install postgresql-18 libpq5`" in capsys.readouterr().out
    assert "<arg>" in units._HINTS["apt"]


@pytest.mark.skipif(not shutil.which("apt-cache"), reason="needs apt")
def test_apt_on_this_computer_knows_the_packages_the_hub_asks_for():
    """apt's own answer: the default is what `postgresql` depends on, and every name can be installed (simulated)."""
    major = pg_release.distro_major()
    assert major == pg_release.apt_major()
    res = subprocess.run(["apt-get", "-s", "install", *pg_release.packages(major)], capture_output=True, text=True,
                         env=dict(os.environ, LC_ALL="C"), check=False)
    assert res.returncode == 0, res.stderr
