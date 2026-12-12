"""Server wave 3, group install, RTA-X0203: with Enterprise off its PostgreSQL cluster does not start at boot.

postgresql-common's generator puts every cluster whose start.conf says `auto` under postgresql.service, which the
package enables, so disabling postgresql@<major>-spoolwarden alone does not keep the kept cluster down at boot. Off sets
the Enterprise cluster's own start.conf to `manual` (systemctl can still start it); on sets it back to `auto`. No other
cluster and not postgresql.service as a whole is touched."""
from __future__ import annotations

import os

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
