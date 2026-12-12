"""Server wave 3, group install, RTA-X0203: with Enterprise off its PostgreSQL cluster does not start at boot.

postgresql-common's generator puts every cluster whose start.conf says `auto` under postgresql.service, which the
package enables, so disabling postgresql@<major>-spoolwarden alone does not keep the kept cluster down at boot. Off sets
the Enterprise cluster's own start.conf to `manual` (systemctl can still start it); on sets it back to `auto`. No other
cluster and not postgresql.service as a whole is touched."""
from __future__ import annotations

import os
import subprocess

import pytest
from test_enterprise_pg_apply import INSTALL, FakeRunner

from spoolwarden import apply
from spoolwarden.apply import Action
from spoolwarden.apply import systemd_units as apply_systemd_units
from spoolwarden.enterprise.store import cluster

ONLINE = "16 spoolwarden 5433 online postgres /var/lib/postgresql/16/spoolwarden /var/log/pg.log"   # running cluster
DOWN = "16 spoolwarden 5433 down postgres /var/lib/postgresql/16/spoolwarden /var/log/pg.log"      # stopped (0.8.1 off)
MAIN = "16 main 5432 online postgres /var/lib/postgresql/16/main /var/log/pg-main.log"            # someone else's
PKG_START_CONF = "# Automatic startup configuration\n#   auto: automatically start the cluster\n\nauto\n"  # as packaged


def _start_conf(root, name="spoolwarden"):
    return root / "etc/postgresql/16" / name / "start.conf"


def _plant(root, name="spoolwarden", text=PKG_START_CONF):
    p = _start_conf(root, name)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _mode(path):
    return [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")]


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(apply_systemd_units, "_no_systemd", lambda: False)     # the systemctl steps run (faked)
    monkeypatch.setattr(cluster, "carry_events_to_files", lambda **kw: 0)
    return tmp_path / "root"


@pytest.mark.parametrize("line", [ONLINE, DOWN], ids=["switched-off", "already-off-on-upgrade"])
def test_x0203_off_keeps_the_enterprise_cluster_from_starting_at_boot(root, line):
    mine, other = _plant(root), _plant(root, "main")
    runner = FakeRunner(lsclusters=[line, MAIN])
    apply.execute([Action("enterprise_db", "off")], run=runner, resources=INSTALL, root=root)
    assert _mode(mine) == ["manual"]
    assert other.read_text(encoding="utf-8") == PKG_START_CONF
    assert not any("postgresql.service" in c for c in runner.calls), runner.calls
    assert not any(c[0] in ("pg_dropcluster", "pg_createcluster") for c in runner.calls)


def test_x0203_on_again_starts_it_at_boot_with_its_data(root, monkeypatch):
    mine, other = _plant(root, text="manual\n"), _plant(root, "main")
    monkeypatch.setattr(cluster, "run_bootstrap", lambda port, **kw: None)
    monkeypatch.setattr(cluster, "migrate_and_import_events", lambda **kw: (4, 0))
    runner = FakeRunner(lsclusters=[DOWN, MAIN], has_group=True)
    apply.execute([Action("enterprise_db", "on")], run=runner, resources=INSTALL, root=root)
    assert _mode(mine) == ["auto"]
    assert other.read_text(encoding="utf-8") == PKG_START_CONF
    assert ["systemctl", "enable", "postgresql@16-spoolwarden.service"] in runner.calls
    assert not any(c[0] in ("pg_dropcluster", "pg_createcluster") for c in runner.calls)


@pytest.mark.skipif(os.name == "nt", reason="needs symbolic links and descriptors")
def test_x0203_a_linked_start_conf_is_replaced_not_followed(root, tmp_path):
    outside = tmp_path / "outside.conf"
    outside.write_text("auto\n", encoding="utf-8")
    link = _start_conf(root)
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside)
    apply.execute([Action("enterprise_db", "off")], run=FakeRunner(lsclusters=[ONLINE]), resources=INSTALL, root=root)
    assert outside.read_text(encoding="utf-8") == "auto\n"
    assert not link.is_symlink() and _mode(link) == ["manual"]


def test_x0203_a_cluster_without_a_config_folder_is_left_alone(root):
    apply.execute([Action("enterprise_db", "off")], run=FakeRunner(lsclusters=[ONLINE]), resources=INSTALL, root=root)
    assert not _start_conf(root).exists()


class _StartFails(FakeRunner):
    """A cluster that cannot start: `systemctl start|restart` of it fails."""

    def __call__(self, cmd, **kw):
        if cmd[:2] in (["systemctl", "start"], ["systemctl", "restart"]):
            self.calls.append(list(cmd))
            raise subprocess.CalledProcessError(1, cmd)
        return super().__call__(cmd, **kw)


def _off_then_reload(root, runner):
    apply.execute([Action("enterprise_db", "off"), Action("daemon_reload")], run=runner, resources=INSTALL, root=root)
    assert ["systemctl", "daemon-reload"] in runner.calls      # the apply went on past the cluster step


@pytest.mark.skipif(os.name == "nt", reason="needs descriptors")
def test_x0203_off_with_a_folder_planted_at_start_conf_warns_and_goes_on(root, capsys):
    planted = _start_conf(root)
    planted.mkdir(parents=True)
    _off_then_reload(root, FakeRunner(lsclusters=[ONLINE]))
    assert planted.is_dir()
    out = capsys.readouterr().out
    assert "warning:" in out and str(planted) in out and "modules apply" in out


@pytest.mark.skipif(os.name == "nt", reason="needs symbolic links and descriptors")
def test_x0203_off_with_a_linked_cluster_folder_warns_and_writes_nothing_through_it(root, tmp_path, capsys):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "start.conf").write_text("auto\n", encoding="utf-8")
    folder = _start_conf(root).parent
    folder.parent.mkdir(parents=True)
    folder.symlink_to(elsewhere, target_is_directory=True)
    _off_then_reload(root, FakeRunner(lsclusters=[DOWN]))
    assert (elsewhere / "start.conf").read_text(encoding="utf-8") == "auto\n"
    assert sorted(p.name for p in elsewhere.iterdir()) == ["start.conf"]
    out = capsys.readouterr().out
    assert "warning:" in out and str(_start_conf(root)) in out


@pytest.mark.skipif(os.name == "nt", reason="needs descriptors")
def test_x0203_on_with_a_folder_at_start_conf_warns_when_the_cluster_starts(root, monkeypatch, capsys):
    _start_conf(root).mkdir(parents=True)
    monkeypatch.setattr(cluster, "run_bootstrap", lambda port, **kw: None)
    monkeypatch.setattr(cluster, "migrate_and_import_events", lambda **kw: (4, 0))
    runner = FakeRunner(lsclusters=[DOWN], has_group=True)
    apply.execute([Action("enterprise_db", "on")], run=runner, resources=INSTALL, root=root)
    assert any(c[:2] == ["systemctl", v] and c[2] == "postgresql@16-spoolwarden.service"
               for c in runner.calls for v in ("start", "restart"))
    out = capsys.readouterr().out
    assert "warning:" in out and str(_start_conf(root)) in out


@pytest.mark.skipif(os.name == "nt", reason="needs descriptors")
def test_x0203_on_still_fails_when_the_cluster_cannot_start(root, monkeypatch):
    _start_conf(root).mkdir(parents=True)
    monkeypatch.setattr(cluster, "run_bootstrap", lambda port, **kw: None)
    monkeypatch.setattr(cluster, "migrate_and_import_events", lambda **kw: (4, 0))
    with pytest.raises(apply.ApplyError):
        apply.execute([Action("enterprise_db", "on")], run=_StartFails(lsclusters=[DOWN], has_group=True),
                      resources=INSTALL, root=root)
