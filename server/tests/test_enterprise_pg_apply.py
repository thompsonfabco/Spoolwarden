"""Proving tests for Enterprise PostgreSQL apply plan/exec, cluster provisioning, perms.TABLE, systemd units, and uninstall."""
from __future__ import annotations

import configparser
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import apply, config, hostlayout, modules, perms, pg_release
from spoolwarden.apply import Action
from spoolwarden.enterprise.store import cluster
from spoolwarden.apply import executor as apply_executor
from spoolwarden.apply import systemd_units as apply_systemd_units

ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "install"
UNITS = INSTALL / "systemd"


def _cfg(**over):
    return config._merge(config.DEFAULTS, over)


def _of(actions, kind):
    return [a.arg for a in actions if a.kind == kind]


def _unit(name: str) -> configparser.ConfigParser:
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.optionxform = str
    cp.read_string((UNITS / name).read_text(encoding="utf-8"))
    return cp


@pytest.fixture(autouse=True)
def _ubuntu_24_04(monkeypatch):
    """These tests are a 24.04 host's (PostgreSQL 16) with no Hub cluster of its own, whatever runs them; a test that
    names a file, a root or a major says so. The computer's own /etc/postgresql is not read: another run's real-cluster
    test puts a PostgreSQL 18 cluster there for a few seconds."""
    found = pg_release.cluster_major
    monkeypatch.setattr(pg_release, "cluster_major",
                        lambda *, root=Path("/"): None if root == Path("/") else found(root=root))
    real = pg_release.distro_major
    monkeypatch.setattr(pg_release, "distro_major",
                        lambda os_release=None, **kw: 16 if os_release in (None, Path("/etc/os-release"))
                        else real(os_release=os_release))


class FakeRunner:
    """Injectable command runner for cluster.py and apply.execute."""

    def __init__(self, *, lsclusters: list[str] | None = None, dbs: list[str] | None = None,
                 installed_pkgs: set[str] | None = None, has_group: bool = False):
        self.calls: list[list[str]] = []
        self.lsclusters = list(lsclusters or [])
        self.dbs = list(dbs or ["postgres", "template0", "template1"])
        self.installed_pkgs = set(installed_pkgs or ())
        self.has_group = has_group

    def __call__(self, cmd: list[str], *, check: bool = True, capture_output: bool = False, text: bool = True):
        self.calls.append(list(cmd))
        if cmd[:2] == ["pg_lsclusters", "--no-header"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="\n".join(self.lsclusters) + ("\n" if self.lsclusters else ""), stderr="")
        if "dpkg" in cmd and "-s" in cmd:
            rc = 0 if cmd[-1] in self.installed_pkgs else 1
            if check and rc != 0:
                raise subprocess.CalledProcessError(rc, cmd)
            out = "Status: install ok installed\n" if rc == 0 else ""  # dpkg -s answer for a present package
            err = "" if rc == 0 else f"package '{cmd[-1]}' is not installed"  # and for an absent one
            return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr=err)
        if cmd[:2] == ["getent", "group"]:
            rc = 0 if self.has_group else 2
            if check and rc != 0:
                raise subprocess.CalledProcessError(rc, cmd)
            return subprocess.CompletedProcess(cmd, rc, stdout="spoolwarden-db:x:999:\n" if self.has_group else "", stderr="")
        if cmd[0] == "groupadd":
            self.has_group = True
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "pg_createcluster":
            major, name = cmd[1], cmd[2]
            self.lsclusters.append(
                f"{major} {name} 5433 online postgres /var/lib/postgresql/{major}/{name} /var/log/postgresql/pg.log"
            )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "pg_dropcluster":
            major, name = cmd[2], cmd[3]
            self.lsclusters = [ln for ln in self.lsclusters if not ln.startswith(f"{major} {name} ")]
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:4] == ["runuser", "-u", "postgres", "--"] and "-c" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="\n".join(self.dbs) + "\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


# ---------------------------------------------------------------- modules.py & apply.plan()


def test_enterprise_module_declares_pg_packages_and_db_maint_timer():
    mod = modules.MODULES["enterprise"]
    assert mod.apt == ("postgresql-common", "libpq5")   # apply.plan adds the versioned ones
    assert "filament-kit-egress.timer" in mod.units
    assert "filament-kit-db-maint.timer" in mod.units
    assert apply._unit_files("filament-kit-db-maint.timer") == [
        "filament-kit-db-maint.timer",
        "filament-kit-db-maint.service",
    ]


def test_plan_module_off_has_zero_pg_packages_or_db_actions():
    for mode in (None, "server", "station", "all-in-one"):
        cfg = {} if mode is None else modules.set_mode(_cfg(), mode)
        if mode == "station":
            cfg["station"]["allow"] = ["hub.example.lan"]
        acts = apply.plan(cfg, resolve=lambda h: [h])
        apts = set(_of(acts, "apt"))
        assert not apts & set(pg_release.packages(16))
        assert not [a for a in acts if a.kind in ("enterprise_db_prep", "enterprise_db")]
        assert "filament-kit-db-maint.timer" not in _of(acts, "install_unit")
        assert "filament-kit-db-maint.timer" not in _of(acts, "enable")


def test_plan_enterprise_on_orders_prep_apt_deps_db_daemon_reload_and_timers():
    cfg = modules.set_mode(_cfg(), "server")
    cfg["modules"]["enterprise"] = True
    acts = apply.plan(cfg)
    kinds = [a.kind for a in acts]
    assert "enterprise_db_prep" in kinds
    assert kinds.index("enterprise_db_prep") < kinds.index("apt")
    for pkg in ("postgresql-common", "postgresql-16", "postgresql-client-16", "libpq5"):
        assert pkg in _of(acts, "apt")
    assert kinds.index("enterprise_deps") < kinds.index("enterprise_db")
    assert kinds.index("enterprise_db") < kinds.index("enterprise_egress_dropin")
    assert kinds.index("enterprise_db") < kinds.index("daemon_reload")
    assert Action("enterprise_db", "on") in acts
    assert "filament-kit-db-maint.timer" in _of(acts, "install_unit")
    assert "filament-kit-db-maint.service" in _of(acts, "install_unit")
    assert "filament-kit-db-maint.timer" in _of(acts, "enable")
    assert acts.index(Action("enable", "filament-kit-db-maint.timer")) > kinds.index("daemon_reload")


def test_plan_enterprise_explicitly_off_disables_timer_and_emits_db_off():
    cfg = modules.set_mode(_cfg(), "server")
    cfg["modules"]["enterprise"] = False
    acts = apply.plan(cfg)
    assert Action("enterprise_db", "off") in acts
    assert "enterprise_db_prep" not in [a.kind for a in acts]
    assert "postgresql-16" not in _of(acts, "apt")
    dis = _of(acts, "disable")
    assert "filament-kit-db-maint.timer" in dis
    assert "filament-kit-db-maint.service" in dis
    assert "filament-kit-egress.timer" in dis


# ---------------------------------------------------------------- ENTERPRISE_KEY_UNITS & drop-ins


def test_enterprise_key_units_excludes_backup_service():
    assert "filament-kit-backup.service" not in apply_systemd_units.ENTERPRISE_KEY_UNITS
    assert apply_systemd_units.ENTERPRISE_KEY_UNITS == (
        "filament-kit.service",
        "filament-kit-setup@.service",
        "filament-kit-setup-job@.service",
        hostlayout.BUILD_UNIT,
    )


def test_the_preset_build_gets_the_key_and_loses_it_again_and_the_library_job_never_does(tmp_path):
    ex = apply_executor._Exec(lambda argv: None, tmp_path, tmp_path)
    build, library = (tmp_path / apply_systemd_units.ENTERPRISE_KEY_DROPIN.format(unit=u).lstrip("/")
                      for u in (hostlayout.BUILD_UNIT, hostlayout.LIBRARY_UNIT))
    assert apply_systemd_units._write_enterprise_key_dropins(ex, True)
    assert "LoadCredentialEncrypted=enterprise_master_key:" in build.read_text(encoding="utf-8") and not library.exists()
    assert apply_systemd_units._write_enterprise_key_dropins(ex, False)
    assert not build.exists()


def test_local_db_dropin_text_has_wants_after_supplementary_group_and_limit_core():
    for unit in ("filament-kit.service", "filament-kit-web.service"):
        text = apply_systemd_units.enterprise_db_dropin_text(unit, major=16, local=True)
        assert "Wants=postgresql@16-spoolwarden.service\n" in text
        assert "After=postgresql@16-spoolwarden.service\n" in text
        assert "SupplementaryGroups=spoolwarden-db\n" in text
        assert "LimitCORE=0\n" in text
        assert "Requires=" not in text

    helper_text = apply_systemd_units.enterprise_db_dropin_text("filament-kit-setup@.service", major=16, local=True)
    assert "After=postgresql@16-spoolwarden.service\n" in helper_text
    assert "LimitCORE=0\n" in helper_text
    assert "SupplementaryGroups=" not in helper_text
    assert "Wants=" not in helper_text

    assert apply_systemd_units.postgres_core_dropin_text() == "[Service]\nLimitCORE=0\n"


def test_execute_enterprise_db_on_local_provisions_migrates_imports_and_writes_dropins(tmp_path, monkeypatch):
    monkeypatch.delenv("FK_NO_SYSTEMD", raising=False)
    root = tmp_path / "root"
    runner = FakeRunner(installed_pkgs=set(), has_group=False)
    migrated: list[tuple] = []
    bootstrapped: list[int] = []

    monkeypatch.setattr(cluster, "distro_default_major", lambda **kw: 16)
    monkeypatch.setattr(cluster, "run_bootstrap", lambda port, **kw: bootstrapped.append(port))
    monkeypatch.setattr(cluster, "migrate_and_import_events", lambda **kw: migrated.append(kw) or (4, 12))

    apply.execute([Action("enterprise_db_prep"), Action("enterprise_db", "on")],
                  run=runner, resources=INSTALL, root=root)

    # createcluster.d written before apt
    cc = root / "etc/postgresql-common/createcluster.d/50-spoolwarden.conf"
    assert cc.read_text(encoding="utf-8") == "create_main_cluster = false\n"
    # tmpfiles + group + cluster created
    assert (root / "etc/tmpfiles.d/spoolwarden-db.conf").read_text(encoding="utf-8") == cluster.TMPFILES_TEXT
    assert ["groupadd", "--system", "spoolwarden-db"] in runner.calls
    assert any(c[0] == "pg_createcluster" and c[2] == "spoolwarden" for c in runner.calls)
    assert bootstrapped == [5433]
    assert len(migrated) == 1
    # database.xml written in FK_ETC
    db_xml = config.paths().etc / "enterprise" / "database.xml"
    assert db_xml.is_file()
    xml_text = db_xml.read_text(encoding="utf-8")
    assert 'mode="local"' in xml_text and 'port="5433"' in xml_text and 'socket_dir="/run/spoolwarden-db"' in xml_text
    # drop-ins written
    for unit in ("filament-kit.service", "filament-kit-web.service", "filament-kit-setup@.service"):
        p = root / f"etc/systemd/system/{unit}.d/40-enterprise-db.conf"
        assert p.is_file() and "LimitCORE=0" in p.read_text(encoding="utf-8")
    for unit in apply_systemd_units.INVENTORY_DB_UNITS:
        text = (root / f"etc/systemd/system/{unit}.d/40-enterprise-db.conf").read_text(encoding="utf-8")
        assert text.startswith("[Service]\nSupplementaryGroups=spoolwarden-db\nLimitCORE=0\n")
        assert "Wants=" not in text and "After=" not in text      # the inventory starts without a database
    pg_drop = root / "etc/systemd/system/postgresql@16-spoolwarden.service.d/40-spoolwarden.conf"
    assert pg_drop.read_text(encoding="utf-8") == "[Service]\nLimitCORE=0\n"

    # Second run is idempotent: no pg_createcluster and no cluster restart when config matches
    before = len(runner.calls)
    apply.execute([Action("enterprise_db", "on")], run=runner, resources=INSTALL, root=root)
    second_calls = runner.calls[before:]
    assert not any(c[0] == "pg_createcluster" for c in second_calls)
    assert not any(c[:2] == ["systemctl", "restart"] for c in second_calls)


@pytest.fixture
def systemd_on(monkeypatch):
    monkeypatch.delenv("FK_NO_SYSTEMD", raising=False)


def test_execute_enterprise_db_on_remote_writes_remote_dropins(tmp_path, monkeypatch, systemd_on):
    from spoolwarden.enterprise.store import server_ca
    monkeypatch.setattr(server_ca, "sync", lambda source: None)    # no CA file behind this stand-in (D676)
    root = tmp_path / "root"
    ent = config.paths().etc / "enterprise"
    ent.mkdir(parents=True, exist_ok=True)
    (ent / "database.xml").write_text(
        '<enterprise-database version="1">\n'
        '  <server mode="remote" host="pg1.corp.example" hostaddr="10.20.0.15" port="5432" dbname="sw_hub"\n'
        '          sslmode="verify-full" sslrootcert="/etc/filament-kit/enterprise/db/ca.pem" auth="cert"/>\n'
        '  <roles service_r="hub_r" service_w="hub_w" web_r="hub_web" helper_r="hub_hr" helper_w="hub_hw"\n'
        '         owner="hub_owner" backup="hub_bk" views="hub_v" ctx="hub_c" mint="hub_m" api="hub_a"/>\n'
        '</enterprise-database>\n',
        encoding="utf-8",
    )

    fake_dropins = {
        Path("/etc/systemd/system/filament-kit.service.d/41-enterprise-db-remote.conf"): (
            "[Service]\nLoadCredential=db_r.crt:/etc/filament-kit/enterprise/db/service_r.crt\n"
        ),
        Path("/etc/systemd/system/filament-kit-setup@.service.d/41-enterprise-db-remote.conf"): (
            "[Service]\nPrivateNetwork=no\nIPAddressDeny=any\nIPAddressAllow=10.20.0.15/32\n"
        ),
    }
    import spoolwarden.enterprise.store as ent_store

    seen_cfg: list[dict] = []
    fake_remote_mod = SimpleNamespace(render_remote_dropins=lambda cfg: seen_cfg.append(cfg) or fake_dropins)
    monkeypatch.setitem(sys.modules, "spoolwarden.enterprise.store.remote", fake_remote_mod)
    monkeypatch.setattr(ent_store, "remote", fake_remote_mod, raising=False)
    monkeypatch.setattr(cluster, "migrate_and_import_events", lambda **kw: (4, 0))

    runner = FakeRunner()
    apply.execute([Action("enterprise_db", "on")], run=runner, resources=INSTALL, root=root)

    assert len(seen_cfg) == 1 and seen_cfg[0]["hostaddr"] == "10.20.0.15"
    assert not any(c[0] == "pg_createcluster" for c in runner.calls)
    kit_remote = root / "etc/systemd/system/filament-kit.service.d/41-enterprise-db-remote.conf"
    assert "LoadCredential=db_r.crt" in kit_remote.read_text(encoding="utf-8")
    kit_core = root / "etc/systemd/system/filament-kit.service.d/40-enterprise-db.conf"
    assert kit_core.read_text(encoding="utf-8") == "[Service]\nLimitCORE=0\n"


def test_inventory_dropins_follow_the_layout_the_credentials_and_the_switch(tmp_path, monkeypatch, systemd_on):
    """Remote: credentials whose source exists, the pinned address and no socket group. Local: the group and no remote
    drop-in. Off: nothing left. The inventory units are never restarted: nothing uses the credentials yet."""
    from spoolwarden.enterprise.store import server_ca
    monkeypatch.setattr(server_ca, "sync", lambda source: None)    # no CA file behind this stand-in (D676)
    root, folder = tmp_path / "root", f"{hostlayout.ETC_DIR}/enterprise"
    ent = config.paths().etc / "enterprise"
    ent.mkdir(parents=True, exist_ok=True)
    (ent / "database.xml").write_text(
        '<enterprise-database version="1"><server mode="remote" host="pg1.corp.example" hostaddr="10.20.0.15" port="5432" '
        f'dbname="sw_hub" sslmode="verify-full" sslrootcert="{folder}/db/ca.pem" auth="cert"/>'
        "</enterprise-database>\n", encoding="utf-8")
    monkeypatch.setattr(cluster, "database_xml_path", lambda: Path(f"{folder}/database.xml"))
    real_read = cluster.read_database_config
    monkeypatch.setattr(cluster, "read_database_config", lambda *a: real_read(ent / "database.xml"))
    monkeypatch.setattr(cluster, "migrate_and_import_events", lambda **kw: (40, 0))
    source = root / folder.lstrip("/")
    (source / "db").mkdir(parents=True)
    for name in ("database.xml", "db/inventory_r.crt", "db/inventory_r.key"):       # no certificate for the writer yet
        (source / name).write_text("x", encoding="utf-8")
    units = [root / f"etc/systemd/system/{unit}.d" for unit in apply_systemd_units.INVENTORY_DB_UNITS]

    runner = FakeRunner()
    apply.execute([Action("enterprise_db", "on")], run=runner, resources=INSTALL, root=root)
    for unit in units:
        core = (unit / "40-enterprise-db.conf").read_text(encoding="utf-8")
        assert core == ("[Service]\nLimitCORE=0\n"
                        "RuntimeDirectory=spoolwarden-inventory\nRuntimeDirectoryPreserve=yes\n"
                        f"LoadCredential=database.xml:{folder}/database.xml\n"
                        "SetCredential=database.xml:spoolwarden-missing\n")
        wide = (unit / "41-enterprise-db-remote.conf").read_text(encoding="utf-8")
        assert "IPAddressAllow=10.20.0.15/32\n" in wide and "inventory_w" not in wide
        for suffix in ("crt", "key"):
            assert (f"LoadCredential=inventory_r.{suffix}:{folder}/db/inventory_r.{suffix}\n"
                    f"SetCredential=inventory_r.{suffix}:spoolwarden-missing\n") in wide
    assert not any("inventory" in " ".join(map(str, call)) for call in runner.calls)

    # the next apply without the source names it no more
    (source / "database.xml").unlink()
    apply.execute([Action("enterprise_db", "on")], run=runner, resources=INSTALL, root=root)
    assert "Credential" not in (units[0] / "40-enterprise-db.conf").read_text(encoding="utf-8")

    def put(dest, data):
        path = root / dest.lstrip("/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    ex = SimpleNamespace(root=root, dry=False, write=lambda dest, data, mode: put(dest, data))
    assert apply_systemd_units._write_enterprise_db_dropins(ex, on=True, local=True, major=16)
    for unit in units:
        assert "SupplementaryGroups=spoolwarden-db\n" in (unit / "40-enterprise-db.conf").read_text(encoding="utf-8")
        assert not (unit / "41-enterprise-db-remote.conf").exists()
    assert apply_systemd_units._write_enterprise_db_dropins(ex, on=False)
    assert not any(unit.joinpath("40-enterprise-db.conf").exists() for unit in units)


def test_execute_enterprise_db_off_carries_events_stops_cluster_and_removes_dropins(tmp_path, monkeypatch):
    monkeypatch.delenv("FK_NO_SYSTEMD", raising=False)
    root = tmp_path / "root"
    # Plant key drop-ins (including retired backup unit), DB drop-ins, remote drop-ins, and PG core drop-in
    planted = [
        root / "etc/systemd/system/filament-kit.service.d/30-enterprise-master-key.conf",
        root / "etc/systemd/system/filament-kit-setup@.service.d/30-enterprise-master-key.conf",
        root / "etc/systemd/system/filament-kit-setup-job@.service.d/30-enterprise-master-key.conf",
        root / "etc/systemd/system/filament-kit-backup.service.d/30-enterprise-master-key.conf",
        root / "etc/systemd/system/filament-kit.service.d/40-enterprise-db.conf",
        root / "etc/systemd/system/filament-kit-web.service.d/40-enterprise-db.conf",
        root / "etc/systemd/system/filament-kit-setup@.service.d/40-enterprise-db.conf",
        root / "etc/systemd/system/filament-kit.service.d/41-enterprise-db-remote.conf",
        root / "etc/systemd/system/postgresql@16-spoolwarden.service.d/40-spoolwarden.conf",
    ]
    for p in planted:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("[Service]\nLimitCORE=0\n", encoding="utf-8")

    order: list[str] = []

    class OrderedRunner(FakeRunner):
        def __call__(self, cmd, **kw):
            if cmd[:3] == ["systemctl", "disable", "--now"]:
                order.append(f"disable:{cmd[3]}")
            return super().__call__(cmd, **kw)

    runner = OrderedRunner(
        lsclusters=["16 spoolwarden 5433 online postgres /var/lib/postgresql/16/spoolwarden /var/log/pg.log"]
    )
    monkeypatch.setattr(cluster, "carry_events_to_files", lambda **kw: order.append("carry") or 99)

    apply.execute([Action("enterprise_db", "off")], run=runner, resources=INSTALL, root=root)

    # Event ID carry MUST happen before stopping the cluster
    assert order == ["carry", "disable:postgresql@16-spoolwarden.service"]
    for p in planted:
        assert not p.exists(), p
    # Cluster itself is never dropped on disable
    assert not any(c[0] == "pg_dropcluster" for c in runner.calls)


def _subprocess_run_of(runner):
    """A stand-in for subprocess.run that accepts only what the real one does and answers from `runner`."""
    def fake_run(cmd, *, check=False, capture_output=False, text=False, input=None, stdin=None, env=None, **kw):
        assert not kw, kw
        return runner(cmd, check=check, capture_output=capture_output, text=text)
    return fake_run


def test_execute_enterprise_db_on_with_the_real_runner_sees_the_cluster_it_creates(tmp_path, monkeypatch):
    """F-17: apply's own run_checked took only the command, so every pg_lsclusters answer was empty, the cluster was
    never found after pg_createcluster and the step failed with `did not appear in pg_lsclusters`. Here apply.execute
    runs with its default runner and only subprocess.run is replaced."""
    monkeypatch.setattr(apply_systemd_units, "_no_systemd", lambda: False)
    root = tmp_path / "root"
    runner = FakeRunner()
    monkeypatch.setattr(subprocess, "run", _subprocess_run_of(runner))
    monkeypatch.setattr(cluster, "distro_default_major", lambda **kw: 16)
    monkeypatch.setattr(cluster, "run_bootstrap", lambda port, **kw: None)
    monkeypatch.setattr(cluster, "migrate_and_import_events", lambda **kw: (4, 12))
    apply.execute([Action("enterprise_db_prep"), Action("enterprise_db", "on")], resources=INSTALL, root=root)
    assert sum(c[0] == "pg_createcluster" for c in runner.calls) == 1
    assert "mode=\"local\"" in (config.paths().etc / "enterprise" / "database.xml").read_text(encoding="utf-8")
    before = len(runner.calls)
    apply.execute([Action("enterprise_db", "on")], resources=INSTALL, root=root)           # the cluster is seen now
    assert not any(c[0] == "pg_createcluster" for c in runner.calls[before:])


def test_execute_enterprise_db_off_with_the_real_runner_finds_the_cluster(tmp_path, monkeypatch):
    monkeypatch.setattr(apply_systemd_units, "_no_systemd", lambda: False)
    root = tmp_path / "root"
    runner = FakeRunner(lsclusters=["16 spoolwarden 5433 online postgres /var/lib/postgresql/16/spoolwarden /var/log/pg.log"])
    monkeypatch.setattr(subprocess, "run", _subprocess_run_of(runner))
    monkeypatch.setattr(cluster, "carry_events_to_files", lambda **kw: 1)
    apply.execute([Action("enterprise_db", "off")], resources=INSTALL, root=root)
    assert ["systemctl", "disable", "--now", "postgresql@16-spoolwarden.service"] in runner.calls


def test_run_checked_captures_output_and_feeds_input():
    done = apply.run_checked([sys.executable, "-c", "import sys; print(sys.stdin.read().upper())"],
                             capture_output=True, input="abc")
    assert done.stdout.strip() == "ABC" and done.returncode == 0


def test_a_runner_that_cannot_capture_output_fails_loudly():
    """F-17: the silent `run(cmd)` fallback turned a runner without the keywords into `no cluster` and no SQL."""
    def plain(cmd):
        return None
    with pytest.raises(TypeError):
        cluster.list_clusters(run=plain)
    with pytest.raises(TypeError):
        cluster._call_run(plain, ["true"], check=False, capture=True)


MAIN_16 = "16 main 5432 online postgres /var/lib/postgresql/16/main /var/log/pg.log"   # the cluster apt makes by default


class _AptMakesMain(FakeRunner):
    """A FakeRunner whose apt-get run creates the `16 main` cluster (what the package step does without our config)."""

    def __init__(self, *, main_line: str = MAIN_16, **kw):
        super().__init__(**kw)
        self.main_line = main_line                # how pg_lsclusters shows the cluster apt creates

    def __call__(self, cmd, **kw):
        if cmd[0] == "apt-get":
            self.calls.append(list(cmd))
            self.lsclusters.append(self.main_line)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return super().__call__(cmd, **kw)


def _db_on_real_runner(tmp_path, monkeypatch, runner, actions, major=16):
    """apply.execute(actions) with its own run_checked; only subprocess.run is replaced. Returns the pg_dropcluster calls."""
    monkeypatch.setattr(apply_systemd_units, "_no_systemd", lambda: False)
    monkeypatch.setattr(subprocess, "run", _subprocess_run_of(runner))
    monkeypatch.setattr(cluster, "distro_default_major", lambda **kw: major)
    monkeypatch.setattr(cluster, "run_bootstrap", lambda port, **kw: None)
    monkeypatch.setattr(cluster, "migrate_and_import_events", lambda **kw: (4, 12))
    apply.execute(actions, resources=INSTALL, root=tmp_path / "root")
    return [c for c in runner.calls if c[0] == "pg_dropcluster"]


PREP_APT_DB = [Action("enterprise_db_prep"), Action("apt", "postgresql-16"), Action("enterprise_db", "on")]   # install steps for enterprise Postgres: prep, apt package, switch on


def test_an_existing_main_cluster_gets_no_warning_and_no_drop(tmp_path, monkeypatch, capsys):
    """The owner's own PostgreSQL: its `main` is in the snapshot taken before the package step, whatever it holds."""
    runner = FakeRunner(lsclusters=[MAIN_16], dbs=["postgres", "template0", "template1", "shop"])
    assert _db_on_real_runner(tmp_path, monkeypatch, runner, PREP_APT_DB) == []
    assert "pg_dropcluster" not in capsys.readouterr().out


def test_the_main_cluster_apt_made_gets_a_warning_with_the_exact_command_and_no_drop(tmp_path, monkeypatch, capsys):
    runner = _AptMakesMain()
    assert _db_on_real_runner(tmp_path, monkeypatch, runner, PREP_APT_DB) == []
    out = capsys.readouterr().out
    assert "warning: a PostgreSQL cluster 16/main (port 5432) appeared while this install added its packages" in out
    assert "The Hub does not use it" in out and "may hold your own data" in out
    assert "made its own" not in out and "this install made" not in out         # no claim about who made it
    check, drop = "sudo -u postgres psql -p 5432 -l", "sudo pg_dropcluster --stop 16 main"
    assert check in out and drop in out and out.index(check) < out.index(drop)    # the check comes before the removal
    assert sum(c[0] == "pg_createcluster" for c in runner.calls) == 1             # the Hub's own cluster is made beside it


def test_the_warning_covers_every_major_version(tmp_path, monkeypatch, capsys):
    """Ubuntu 26.04 ships PostgreSQL 18: the stray cluster is named and its command filled in with 18, not 16."""
    runner = _AptMakesMain(main_line="18 main 5432 online postgres /var/lib/postgresql/18/main /var/log/pg.log")
    assert _db_on_real_runner(tmp_path, monkeypatch, runner, PREP_APT_DB, major=18) == []
    assert "sudo pg_dropcluster --stop 18 main" in capsys.readouterr().out


def test_a_failed_snapshot_gives_no_warning_and_no_drop(tmp_path, monkeypatch, capsys):
    """pg_lsclusters fails before the package step: nothing shows the cluster that is there afterwards is new."""
    class Failing(_AptMakesMain):
        def __call__(self, cmd, **kw):
            if cmd[:2] == ["pg_lsclusters", "--no-header"] and not any(c[0] == "apt-get" for c in self.calls):
                self.calls.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
            return super().__call__(cmd, **kw)
    runner = Failing(main_line="18 main 5432 online postgres /var/lib/postgresql/18/main /var/log/pg.log")
    assert _db_on_real_runner(tmp_path, monkeypatch, runner, PREP_APT_DB, major=18) == []
    assert "pg_dropcluster" not in capsys.readouterr().out


def test_no_snapshot_because_the_prep_did_not_run_gives_no_warning_and_no_drop(tmp_path, monkeypatch, capsys):
    runner = FakeRunner(lsclusters=[MAIN_16])
    assert _db_on_real_runner(tmp_path, monkeypatch, runner, [Action("enterprise_db", "on")]) == []
    assert "pg_dropcluster" not in capsys.readouterr().out


def test_the_listing_tells_a_failed_command_from_no_clusters():
    def missing(cmd, **kw):
        raise FileNotFoundError(cmd[0])
    assert cluster.list_clusters_checked(run=missing) == []                         # no PostgreSQL yet: none
    assert cluster.list_clusters_checked(run=missing, missing_is_empty=False) is None   # the snapshot says nothing
    def no_listing(cmd, **kw):
        if "dpkg" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "package is not installed")
        return missing(cmd)
    assert cluster.snapshot_preexisting_pg(run=no_listing)["preexisting_main_clusters"] is None
    assert cluster.list_clusters_checked(run=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "")) is None
    assert cluster.list_clusters_checked(run=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", "")) == []
    assert cluster.snapshot_preexisting_pg(run=lambda cmd, **kw: subprocess.CompletedProcess(
        cmd, 1, "", "package is not installed"))["preexisting_main_clusters"] is None


# The only lines that may name pg_dropcluster, by file and exact content: two owner-run commands on the Hub's own
# cluster (the database upgrade after its dump; uninstall --purge) and the warning that tells the owner the command.
PG_DROPCLUSTER_LINES = {
    ("enterprise/store/admin_ops.py", '["pg_dropcluster", "--stop", str(major), cluster_name],'),
    ("enterprise/store/admin_ops.py",
     "raise AdminOpError(f\"pg_dropcluster {major} {cluster_name} failed: {err or f'exit {res.returncode}'}\")"),
    ("enterprise/store/cluster.py",
     "f\"If it is not needed, you can remove it with: sudo pg_dropcluster --stop {c['major']} {c['name']}\""),
    ("uninstall.sh", "if command -v pg_dropcluster >/dev/null 2>&1; then"),
    ("uninstall.sh", 'pg_dropcluster --stop "$1" spoolwarden || true      # what is left says whether it worked, not its status'),
    ("uninstall.sh", "if ! command -v pg_dropcluster >/dev/null 2>&1 || ! command -v pg_conftool >/dev/null 2>&1; then"),
    ("uninstall.sh", 'by_hand=${missing:-"When its data is deleted, run: pg_dropcluster $1 spoolwarden"}'),
}


def _unlisted_pg_dropcluster_lines(texts: dict[str, str]) -> list[str]:
    """`file:line: text` for every line naming pg_dropcluster that is not one of PG_DROPCLUSTER_LINES exactly."""
    return [f"{rel}:{n}: {line.strip()}" for rel, text in sorted(texts.items())
            for n, line in enumerate(text.splitlines(), 1)
            if "pg_dropcluster" in line and (rel, line.strip()) not in PG_DROPCLUSTER_LINES]


def test_nothing_in_the_program_or_the_installer_calls_pg_dropcluster_except_what_the_owner_runs():
    """The installer never drops a cluster: pg_dropcluster is named only on the lines of PG_DROPCLUSTER_LINES."""
    texts = {}
    for base in (ROOT / "server" / "spoolwarden", ROOT / "install"):
        for path in sorted(base.rglob("*")):
            if path.is_file() and path.suffix in (".py", ".sh", ""):
                texts[path.relative_to(base).as_posix()] = path.read_text(encoding="utf-8", errors="replace")
    assert _unlisted_pg_dropcluster_lines(texts) == []
    for rel, line in PG_DROPCLUSTER_LINES:                                            # every pinned line still exists
        assert any(line == ln.strip() for ln in texts[rel].splitlines()), (rel, line)


def test_a_new_pg_dropcluster_line_in_a_listed_file_is_found():
    """The listing is by content, not by file: one more call in admin_ops.py or uninstall.sh fails the scan."""
    texts = {rel: (ROOT / base / rel).read_text(encoding="utf-8")
             for base, rel in (("server/spoolwarden", "enterprise/store/admin_ops.py"), ("install", "uninstall.sh"))}
    assert _unlisted_pg_dropcluster_lines(texts) == []
    texts["enterprise/store/admin_ops.py"] += '\nrun(["pg_dropcluster", "--stop", "16", "main"])\n'
    texts["uninstall.sh"] += "\npg_dropcluster --stop 16 main\n"
    assert len(_unlisted_pg_dropcluster_lines(texts)) == 2


def test_a_missing_pg_lsclusters_before_the_package_step_gives_no_warning_and_no_drop(tmp_path, monkeypatch, capsys):
    """Without postgresql-common the createcluster.d file stops apt making a main, so one listed afterwards is an
    owner's leftover: the snapshot is None and nothing is printed."""
    class Missing(_AptMakesMain):
        def __call__(self, cmd, **kw):
            if cmd[:2] == ["pg_lsclusters", "--no-header"] and not any(c[0] == "apt-get" for c in self.calls):
                raise FileNotFoundError("pg_lsclusters")
            return super().__call__(cmd, **kw)
    runner = Missing()
    assert _db_on_real_runner(tmp_path, monkeypatch, runner, PREP_APT_DB) == []
    out = capsys.readouterr().out
    assert "pg_dropcluster" not in out and "appeared while this install" not in out


# ---------------------------------------------------------------- cluster.py unit tests


def test_cluster_conf_table_wal_level_replica_and_no_socket_group():
    keys = [k for k, _ in cluster.CLUSTER_CONFIG_TABLE]
    assert len(keys) == len(set(keys))
    assert "unix_socket_group" not in keys
    conf = cluster.render_cluster_conf()
    assert "unix_socket_group" not in conf
    assert "listen_addresses = ''" in conf
    assert "unix_socket_directories = '/run/spoolwarden-db'" in conf
    assert "unix_socket_permissions = 0770" in conf
    assert "wal_level = replica" in conf
    assert "archive_mode = off" in conf
    assert "max_wal_senders = 0" in conf
    assert "max_replication_slots = 0" in conf
    assert "log_statement = 'none'" in conf
    assert "log_parameter_max_length = 0" in conf
    assert "timezone = 'UTC'" in conf


def test_pg_hba_and_pg_ident_rules():
    hba = cluster.render_pg_hba()
    for role in ("sw_service_r", "sw_service_w", "sw_web_r", "sw_helper_r", "sw_helper_w", "sw_owner", "sw_backup",
                 "sw_inventory_r", "sw_inventory_w"):
        assert f"local   spoolwarden   {role}" in hba
        assert "peer map=spoolwarden" in hba
    assert "local   all           all                       reject" in hba
    assert "host    all           all           0.0.0.0/0   reject" in hba
    assert "host    all           all           ::/0        reject" in hba

    ident = cluster.render_pg_ident()
    assert "spoolwarden    filament-kit        sw_service_r" in ident
    assert "spoolwarden    filament-kit        sw_service_w" in ident
    assert "spoolwarden    filament-kit-web    sw_web_r" in ident
    for root_role in ("sw_helper_r", "sw_helper_w", "sw_owner", "sw_backup"):
        assert f"spoolwarden    root                {root_role}" in ident
    for role in ("sw_inventory_r", "sw_inventory_w"):
        assert [line.split()[1] for line in ident.splitlines() if line.endswith(role)] == ["spoolwarden-inventory"]


def test_stray_main_warning_names_only_clusters_made_since_the_snapshot(capsys):
    runner = FakeRunner(lsclusters=["15 main 5432 online postgres /d/15 /l", "16 main 5433 online postgres /d/16 /l",
                                    "16 spoolwarden 5434 online postgres /d/16s /l"])
    assert cluster.warn_stray_main_clusters({(15, "main")}, run=runner) == [(16, "main")]
    assert "sudo pg_dropcluster --stop 16 main" in capsys.readouterr().out
    assert cluster.warn_stray_main_clusters(None, run=runner) == []                 # no snapshot: nothing is said
    assert not any(c[0] == "pg_dropcluster" for c in runner.calls)


def test_coexistence_major_selection(tmp_path):
    os_24 = tmp_path / "os-24"
    os_24.write_text('ID=ubuntu\nVERSION_ID="24.04"\n', encoding="utf-8")
    os_26 = tmp_path / "os-26"
    os_26.write_text('ID=ubuntu\nVERSION_ID="26.04"\n', encoding="utf-8")

    # Nothing installed -> distro default
    assert cluster.choose_major(root=tmp_path, os_release=os_24) == 16
    assert cluster.choose_major(root=tmp_path, os_release=os_26) == 18

    # Only 17 installed -> uses highest installed supported major (17)
    (tmp_path / "usr/lib/postgresql/17/bin").mkdir(parents=True)
    (tmp_path / "usr/lib/postgresql/17/bin/initdb").write_text("", encoding="utf-8")
    assert cluster.choose_major(root=tmp_path, os_release=os_24) == 17

    # Distro default (16) also installed -> prefers distro default
    (tmp_path / "usr/lib/postgresql/16/bin").mkdir(parents=True)
    (tmp_path / "usr/lib/postgresql/16/bin/initdb").write_text("", encoding="utf-8")
    assert cluster.choose_major(root=tmp_path, os_release=os_24) == 16


def test_cluster_info_start_stop_ensure_running_and_drift(tmp_path, monkeypatch):
    root = tmp_path / "root"
    runner = FakeRunner(
        lsclusters=[
            "16 main 5432 online postgres /var/lib/postgresql/16/main /var/log/main.log",
            "16 spoolwarden 5433 down postgres /var/lib/postgresql/16/spoolwarden /var/log/sw.log",
        ]
    )
    cluster.write_marker(16, installed_packages=["postgresql-16"], preexisting_packages=["postgresql-common"], root=root)
    info = cluster.cluster_info(root=root, run=runner)
    assert info is not None
    assert info.major == 16 and info.name == "spoolwarden" and info.port == 5433
    assert info.running is False and info.installed_by_kit is True

    cluster.ensure_running(root=root, run=runner)
    assert ["systemctl", "start", "postgresql@16-spoolwarden.service"] in runner.calls

    cluster.stop_cluster(major=16, root=root, run=runner)
    assert ["systemctl", "stop", "postgresql@16-spoolwarden.service"] in runner.calls

    # Config drift detection & rewrite + check.failed event
    cluster._apply_managed_config(16, root=root, initial=True, emit_drift=False)
    if os.name != "nt":
        assert cluster.check_config_drift(major=16, root=root) == []
    hba_path = cluster.cluster_etc_dir(16, root=root) / "pg_hba.conf"
    hba_path.write_text("# tampered\n", encoding="utf-8")
    assert "pg_hba.conf" in cluster.check_config_drift(major=16, root=root)

    events_seen: list[list[str]] = []
    monkeypatch.setattr(cluster, "_emit_drift_event", lambda drifted: events_seen.append(list(drifted)))
    cluster.reapply_config(major=16, root=root, run=runner, emit_drift=True, restart_if_changed=True)
    assert events_seen == [["pg_hba.conf"]]
    assert hba_path.read_text(encoding="utf-8") == cluster.render_pg_hba()
    assert ["systemctl", "restart", "postgresql@16-spoolwarden.service"] in runner.calls


def test_the_previous_releases_access_files_are_an_upgrade_and_one_changed_byte_is_drift(tmp_path, monkeypatch):
    root = tmp_path / "root"
    cluster._apply_managed_config(16, root=root, initial=True, emit_drift=False)
    folder = cluster.cluster_etc_dir(16, root=root)
    current = {name: (folder / name).read_text(encoding="utf-8") for name in ("pg_hba.conf", "pg_ident.conf")}
    earlier = {name: "".join(line for line in text.splitlines(keepends=True) if "sw_inventory_" not in line)
               for name, text in current.items()}
    seen: list[list[str]] = []
    monkeypatch.setattr(cluster, "_emit_drift_event", lambda drifted: seen.append(list(drifted)))

    def reapply(texts):
        for name, text in texts.items():
            (folder / name).write_bytes(text.encode("utf-8"))
        runner = FakeRunner()
        cluster.reapply_config(major=16, root=root, run=runner)
        assert {name: (folder / name).read_text(encoding="utf-8") for name in current} == current
        return ["systemctl", "restart", "postgresql@16-spoolwarden.service"] in runner.calls

    assert earlier != current and reapply(earlier) and seen == []       # the restart stays, the drift event does not
    assert reapply({"pg_hba.conf": earlier["pg_hba.conf"] + "\n"}) and seen == [["pg_hba.conf"]]


# ---------------------------------------------------------------- perms.py (Plan Review 2 change 9.4)


def test_perms_table_kept_removed_and_added_pg_entries():
    # Kept pre-existing entries
    assert perms.get("etc/root-mfa") == perms.Perm("root", "root", 0o700)
    assert perms.get("etc/root-mfa/mfa.key") == perms.Perm("root", "root", 0o600)
    assert perms.get("etc/enterprise/key_mode") == perms.Perm("root", "root", 0o600)
    assert perms.get("etc/enterprise/master.key") == perms.Perm("root", config.KIT_USER, 0o640)
    assert perms.get("etc/enterprise/setup_code_fallback") == perms.Perm("root", config.KIT_USER, 0o640)

    # Removed moved Enterprise XML entries
    removed = (
        "etc/enterprise/session_seals.xml",
        "etc/enterprise/enterprise.xml",
        "etc/enterprise/roles.xml",
        "etc/enterprise/users.xml",
        "etc/enterprise/secrets.xml",
        "etc/enterprise/service_accounts.xml",
        "state/enterprise/sessions.xml",
        "state/enterprise/lockouts.xml",
        "state/enterprise/mfa_state.xml",
        "state/enterprise/mfa_enrol_codes.xml",
        "state/enterprise/ext_users.xml",
        "state/enterprise/federated_ids.xml",
        "state/enterprise/sa_disabled.xml",
        "state/enterprise/sa_usage.xml",
        "state/enterprise/oidc_states.xml",
        "state/enterprise/saml_requests.xml",
        "state/enterprise/acme_account.key",
        "state/enterprise/acme_account.pem",
        "state/enterprise/forwarded_loopback.xml",
        "state/enterprise/oidc_logout_jti.xml",
        "state/enterprise/session_revocations.xml",
    )
    for key in removed:
        assert perms.lookup(key) is None, f"{key} should have been removed from perms.TABLE"

    # Added PG-era entries
    assert perms.get("etc/enterprise/database.xml") == perms.Perm("root", config.KIT_USER, 0o640)
    assert perms.get("etc/enterprise/break-glass.xml") == perms.Perm("root", config.KIT_USER, 0o640)
    assert perms.get("etc/enterprise/restore-pending.xml") == perms.Perm("root", config.KIT_USER, 0o640)
    assert perms.get("etc/enterprise/db") == perms.Perm("root", "root", 0o700)
    assert perms.get("etc/enterprise/db/service_r.key") == perms.Perm("root", "root", 0o600)
    assert perms.get("etc/enterprise/audit-spool") == perms.Perm("root", "root", 0o700)
    assert perms.get("etc/enterprise/audit-spool/2026-11-29.xml") == perms.Perm("root", "root", 0o600)
    assert perms.get("state/enterprise/audit-spool") == perms.Perm(config.KIT_USER, config.KIT_USER, 0o700)
    assert perms.get("state/enterprise/audit-spool/2026-11-29.xml") == perms.Perm(config.KIT_USER, config.KIT_USER, 0o600)
    assert perms.get("state/enterprise/db/spool.tmp") == perms.Perm(config.KIT_USER, config.KIT_USER, 0o600)

    # Owner invariant preserved across entire TABLE
    for key, perm in perms.TABLE:
        if key.startswith("state/"):
            assert perm.owner == config.KIT_USER, key
        if key.startswith("etc"):
            assert perm.owner == "root", key


# ---------------------------------------------------------------- Systemd units & shell scripts


def test_db_maint_service_and_timer_and_egress_hardening():
    svc = _unit("filament-kit-db-maint.service")["Service"]
    assert svc["Type"] == "oneshot"
    assert svc["ExecStart"] == "/opt/filament-kit/venv/bin/filament-kit enterprise db maintain"
    assert svc["ProtectSystem"] == "strict"
    assert svc["ProtectHome"] == "yes"
    assert svc["NoNewPrivileges"] == "yes"
    assert svc["PrivateTmp"] == "yes"
    assert svc["LimitCORE"] == "0"
    rw_paths = svc["ReadWritePaths"].split()
    assert rw_paths == ["/etc/filament-kit", "-/var/backups/filament-kit", "-/var/lib/filament-kit",
                        "-/etc/spoolwarden-authority"]
    assert not any(p.lstrip("-").startswith("/var/lib/filament-kit/") for p in rw_paths)

    tmr = _unit("filament-kit-db-maint.timer")
    assert tmr["Timer"]["OnUnitActiveSec"] == "15min"
    assert tmr["Install"]["WantedBy"] == "timers.target"

    egress = _unit("filament-kit-egress.service")["Service"]
    assert egress["ProtectSystem"] == "strict"
    assert egress["NoNewPrivileges"] == "yes"
    assert egress["LimitCORE"] == "0"
    assert "/etc/systemd/system" in egress["ReadWritePaths"].split()
    assert not any(p.lstrip("-").startswith("/var/lib/filament-kit/") for p in egress["ReadWritePaths"].split())


def test_ldap_sync_service_and_timer_run_the_root_pass():
    """The scheduled LDAP pass changes accounts, which are the helper role's (pg_ident: root): a root timer runs the
    root command, and the kit service's own loop no longer does."""
    svc = _unit("filament-kit-ldap-sync.service")["Service"]
    assert svc["Type"] == "oneshot"
    assert svc["ExecStart"] == "/opt/filament-kit/venv/bin/filament-kit enterprise ldap-sync --scheduled"
    assert "User" not in svc
    assert svc["ProtectSystem"] == "strict"
    assert svc["NoNewPrivileges"] == "yes"
    assert svc["PrivateTmp"] == "yes"
    assert svc["LimitCORE"] == "0"
    rw_paths = svc["ReadWritePaths"].split()
    assert "/etc/filament-kit" in rw_paths
    assert not any(p.lstrip("-").startswith("/var/lib/filament-kit/") for p in rw_paths)
    tmr = _unit("filament-kit-ldap-sync.timer")
    assert tmr["Timer"]["OnUnitActiveSec"] == "1h"
    assert tmr["Install"]["WantedBy"] == "timers.target"
    assert "filament-kit-ldap-sync.timer" in modules.MODULES["enterprise"].units
    assert apply._unit_files("filament-kit-ldap-sync.timer") == [
        "filament-kit-ldap-sync.timer",
        "filament-kit-ldap-sync.service",
    ]


def test_uninstall_sh_enterprise_db_rules_and_fallback_units():
    text = (INSTALL / "uninstall.sh").read_text(encoding="utf-8")
    units_line = next(ln for ln in text.splitlines() if ln.strip().startswith('UNITS="filament-kit'))
    assert "filament-kit-db-maint.timer" in units_line
    assert "filament-kit-db-maint.service" in units_line
    assert "filament-kit-ldap-sync.timer" in units_line
    assert "filament-kit-ldap-sync.service" in units_line
    assert "postgresql@${v}-spoolwarden.service" in text
    assert ".fk-installed" in text
    assert "pg_dropcluster --stop" in text
    assert "filament-kit*.service.d" in text
    assert "spoolwarden-enterprise-master-key" in text
    assert "render_dba_drop_script" in text
    # Existing remote block slice stays intact
    remote_block = text[text.index("# remote:"):text.index("rm -rf /opt/filament-kit")]
    assert "OTHER_ROUTES" in remote_block and "pg_dropcluster" not in remote_block


@pytest.mark.skipif(sys.platform == "win32", reason="Windows: bash script execution tests run on Linux")
def test_uninstall_enterprise_db_blocks_keep_purge_and_remote_dba(tmp_path):
    text = (INSTALL / "uninstall.sh").read_text(encoding="utf-8")
    check_block = text[text.index("# BEGIN enterprise-db check"):text.index("# END enterprise-db check")]
    purge_block = text[text.index("# BEGIN enterprise-db purge"):text.index("# END enterprise-db purge")]

    # Stub commands to record calls cleanly
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "cmds.log"
    for tool in ("systemctl", "pg_dropcluster", "apt-get", "groupdel"):
        script = bin_dir / tool
        script.write_text(f"#!/usr/bin/env bash\necho '{tool} '\"$*\" >> '{log}'\n", encoding="utf-8")
        os.chmod(script, 0o755)
    getent = bin_dir / "getent"
    getent.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    os.chmod(getent, 0o755)

    # Plant two clusters: 16/spoolwarden WITH .fk-installed, 17/spoolwarden WITHOUT .fk-installed
    pg_etc = tmp_path / "etc/postgresql"
    (pg_etc / "16/spoolwarden").mkdir(parents=True)
    (pg_etc / "16/spoolwarden/.fk-installed").write_text(
        "cluster=spoolwarden\nmajor=16\ninstalled_packages=postgresql-16 postgresql-client-16\n"
        "preexisting_packages=postgresql-common\n",
        encoding="utf-8",
    )
    (pg_etc / "17/spoolwarden").mkdir(parents=True)
    sysd = tmp_path / "etc/systemd/system"
    (sysd / "filament-kit.service.d").mkdir(parents=True)
    (sysd / "filament-kit.service.d/40-enterprise-db.conf").write_text("[Service]\nLimitCORE=0\n", encoding="utf-8")
    (sysd / "filament-kit-web.service.d").mkdir(parents=True)
    (sysd / "filament-kit-web.service.d/40-enterprise-db.conf").write_text("[Service]\nLimitCORE=0\n", encoding="utf-8")
    (sysd / "postgresql@16-spoolwarden.service.d").mkdir(parents=True)
    (sysd / "postgresql@16-spoolwarden.service.d/40-spoolwarden.conf").write_text("[Service]\nLimitCORE=0\n", encoding="utf-8")
    cred = tmp_path / "etc/credstore.encrypted"
    cred.mkdir(parents=True)
    (cred / "spoolwarden-enterprise-master-key").write_bytes(b"enc")
    tmpf = tmp_path / "etc/tmpfiles.d"
    tmpf.mkdir(parents=True)
    (tmpf / "spoolwarden-db.conf").write_text(cluster.TMPFILES_TEXT, encoding="utf-8")
    fk_etc = tmp_path / "etc/filament-kit"
    (fk_etc / "enterprise").mkdir(parents=True)
    (fk_etc / "enterprise/database.xml").write_text(
        '<enterprise-database version="1">'
        '<server mode="remote" host="pg.example" dbname="sw_remote"/>'
        '<roles owner="sw_r_owner" service_r="sw_r_sr"/>'
        '</enterprise-database>\n',
        encoding="utf-8",
    )

    env = dict(os.environ)
    env.update(
        {
            "PATH": f"{bin_dir}:{env.get('PATH', '')}",
            "PG_ETC": str(pg_etc),
            "PG_COMMON_DIR": str(tmp_path / "etc/postgresql-common"),
            "FK_ETC": str(fk_etc),
            "SYSTEMD_DIR": str(sysd),
            "CREDSTORE_DIR": str(cred),
            "TMPFILES_DIR": str(tmpf),
            "RUN_DB_DIR": str(tmp_path / "run/spoolwarden-db"),
        }
    )

    # 1. Default check block stops/disables clusters and captures remote DBA drop script; drops nothing
    res_check = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", check_block + '\nprintf "DBA:%s\\n" "$REMOTE_DBA_DROP"\n'],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "sw_remote" in res_check.stdout
    assert "sw_r_owner" in res_check.stdout
    cmds_default = log.read_text(encoding="utf-8")
    assert "systemctl disable --now postgresql@16-spoolwarden.service" in cmds_default
    assert "pg_dropcluster" not in cmds_default
    assert (cred / "spoolwarden-enterprise-master-key").exists()

    # 2. Purge block drops ONLY 16/spoolwarden (has .fk-installed), removes ONLY kit-installed pkgs, removes drop-ins & cred
    res_purge = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", check_block + "\n" + purge_block],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Left PostgreSQL cluster 17/spoolwarden" in res_purge.stdout
    cmds_purge = log.read_text(encoding="utf-8")
    assert "pg_dropcluster --stop 16 spoolwarden" in cmds_purge
    assert "pg_dropcluster --stop 17 spoolwarden" not in cmds_purge
    assert "postgresql-16 postgresql-client-16" in cmds_purge
    assert "postgresql-common" not in cmds_purge
    assert "groupdel spoolwarden-db" in cmds_purge
    assert not (sysd / "filament-kit.service.d").exists()
    assert not (sysd / "filament-kit-web.service.d").exists()
    assert not (sysd / "postgresql@16-spoolwarden.service.d").exists()
    assert not (cred / "spoolwarden-enterprise-master-key").exists()
    assert not (tmpf / "spoolwarden-db.conf").exists()
