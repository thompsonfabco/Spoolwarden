"""As-root proving tests for the real local PostgreSQL cluster, setgid socket, peer/ident OS users, idempotent apply, and uninstall.

Non-root checks run everywhere; real-root tests are collected only when euid == 0 (`tools/testenv.sh --root`),
matching `test_enterprise_c2_a_rootfs.py` so `enterprise_no_skip.py` never sees a root skip on Linux.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from spoolwarden import apply, config
from spoolwarden.enterprise.store import cluster
from spoolwarden.apply import systemd_units as apply_systemd_units

ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "install"
AS_ROOT = os.geteuid() == 0 if hasattr(os, "geteuid") else False


@pytest.mark.skipif(sys.platform == "win32", reason="Windows: bash syntax check runs on Linux")
def test_install_and_uninstall_scripts_pass_bash_syntax_check():
    for name in ("install.sh", "uninstall.sh"):
        res = subprocess.run(["bash", "-n", str(INSTALL / name)], capture_output=True, text=True)
        assert res.returncode == 0, f"{name}: {res.stderr}"


def test_cluster_rendered_configs_have_no_control_chars_or_socket_group():
    conf = cluster.render_cluster_conf()
    assert "unix_socket_group" not in conf
    assert "wal_level = replica" in conf
    apply_systemd_units._check_unit_text(apply_systemd_units.enterprise_db_dropin_text("filament-kit.service", major=16, local=True))
    apply_systemd_units._check_unit_text(apply_systemd_units.enterprise_db_dropin_text("filament-kit-web.service", major=16, local=True))
    apply_systemd_units._check_unit_text(apply_systemd_units.enterprise_db_dropin_text("filament-kit-setup@.service", major=16, local=True))
    apply_systemd_units._check_unit_text(apply_systemd_units.postgres_core_dropin_text())


if AS_ROOT:
    import grp
    import pwd

    def _ensure_os_user(username: str) -> bool:
        """Ensure a system user exists for peer/ident tests; return True if created by this test."""
        try:
            pwd.getpwnam(username)
            return False
        except KeyError:
            subprocess.run(
                [
                    "useradd",
                    "--system",
                    "--user-group",
                    "--no-create-home",
                    "--home-dir",
                    "/nonexistent",
                    "--shell",
                    "/usr/sbin/nologin",
                    username,
                ],
                check=True,
                stdin=subprocess.DEVNULL,
            )
            return True

    def _psql_as(os_user: str, pg_role: str, port: int, *, socket_dir: Path = cluster.SOCKET_DIR,
                 extra_groups: list[str] | None = None, host: str | None = None) -> subprocess.CompletedProcess[str]:
        cmd = ["runuser", "-u", os_user]
        for g in extra_groups or ():
            cmd += ["-G", g]
        cmd += [
            "--",
            "psql",
            "-X",
            "-At",
            "-h",
            host if host is not None else socket_dir.as_posix(),
            "-p",
            str(port),
            "-U",
            pg_role,
            "-d",
            cluster.DATABASE_NAME,
            "-c",
            "SELECT current_user",
        ]
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True)

    def _cluster_files() -> set[Path]:
        """Every file and folder a cluster named spoolwarden has on this computer."""
        tops = [*Path("/etc/postgresql").glob("*/spoolwarden"), *Path("/var/lib/postgresql").glob("*/spoolwarden"),
                *Path("/var/log/postgresql").glob("postgresql-*-spoolwarden.log*")]
        return {path for top in tops for path in (top, *top.rglob("*"))}

    def _drop_what_was_made(before: set[Path], conf: bytes | None) -> None:
        """Remove the cluster this run made, whole or half made, and every file it added; what was there stays."""
        for c in cluster.list_clusters():
            if c["name"] == cluster.CLUSTER_NAME:
                subprocess.run(["systemctl", "disable", "--now", cluster.cluster_unit(c["major"])], check=False,
                               stdin=subprocess.DEVNULL)
                subprocess.run(["pg_dropcluster", "--stop", str(c["major"]), cluster.CLUSTER_NAME], check=False,
                               stdin=subprocess.DEVNULL)
        for path in sorted(_cluster_files() - before, key=lambda p: len(p.parts), reverse=True):    # deepest first
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
        if conf is None:
            cluster.CREATECLUSTER_CONF.unlink(missing_ok=True)
        else:
            cluster.CREATECLUSTER_CONF.write_bytes(conf)

    @pytest.mark.real_system_paths("verifies real local PostgreSQL cluster, setgid socket, peer/ident auth, and idempotency")
    def test_root_real_cluster_setgid_socket_peer_ident_and_idempotent_reapply(tmp_path, monkeypatch):
        missing: list[str] = []
        try:
            pwd.getpwnam("postgres")
        except KeyError:
            missing.append("OS user 'postgres'")
        for tool in ("pg_createcluster", "pg_lsclusters", "psql"):
            if shutil.which(tool) is None:
                missing.append(f"binary '{tool}'")
        if not cluster.installed_majors():
            missing.append("PostgreSQL 16-18 binaries under /usr/lib/postgresql/*/bin")
        if missing:
            pytest.fail(
                "Missing PostgreSQL 16-18 prerequisites ("
                + ", ".join(missing)
                + "); install apt packages: "
                + ", ".join(pg_release.packages(pg_release.package_major()))
            )

        created_users: list[str] = []
        existing = cluster.cluster_info()
        files_before = _cluster_files()  # what stays when the run ends
        conf_before = cluster.CREATECLUSTER_CONF.read_bytes() if cluster.CREATECLUSTER_CONF.is_file() else None
        had_socket_dir = cluster.SOCKET_DIR.exists()
        had_tmpfiles = cluster.TMPFILES_PATH.exists()
        try:
            grp.getgrnam(cluster.DB_GROUP)
            had_db_group = True
        except KeyError:
            had_db_group = False
        db_xml = tmp_path / "database.xml"

        try:
            for u in (config.KIT_USER, config.WEB_USER, "spoolwarden-inventory"):
                if _ensure_os_user(u):
                    created_users.append(u)

            # 1. Provision local cluster (creates if absent, idempotent if already present)
            info, _changed = cluster.provision_local_cluster(db_xml_path=db_xml)

            assert info.name == "spoolwarden"
            assert info.running is True
            assert info.installed_by_kit is True

            # 2. Verify setgid socket folder (2750 postgres:spoolwarden-db) and socket file group/mode
            sock_dir_st = os.lstat(cluster.SOCKET_DIR)
            pg_uid = pwd.getpwnam("postgres").pw_uid
            db_gid = grp.getgrnam(cluster.DB_GROUP).gr_gid
            assert stat.S_IMODE(sock_dir_st.st_mode) == 0o2750
            assert sock_dir_st.st_uid == pg_uid
            assert sock_dir_st.st_gid == db_gid

            sock_file = cluster.SOCKET_DIR / f".s.PGSQL.{info.port}"
            assert sock_file.exists(), f"socket {sock_file} missing"
            sock_st = os.lstat(sock_file)
            assert sock_st.st_gid == db_gid
            assert stat.S_IMODE(sock_st.st_mode) == 0o770

            # 3. Verify config files are root:postgres 0640 and match byte-for-byte
            assert cluster.check_config_drift(major=info.major) == []
            pg_gid = grp.getgrnam("postgres").gr_gid
            for rel in ("conf.d/50-spoolwarden.conf", "pg_hba.conf", "pg_ident.conf"):
                p = cluster.cluster_etc_dir(info.major) / rel
                st = os.lstat(p)
                assert (st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)) == (0, pg_gid, 0o640), rel

            # 4. Real OS user peer + pg_ident verification
            # filament-kit (with SupplementaryGroups=spoolwarden-db) can connect ONLY as sw_service_r/w
            for allowed_role in ("sw_service_r", "sw_service_w"):
                r = _psql_as(config.KIT_USER, allowed_role, info.port, extra_groups=[cluster.DB_GROUP])
                assert r.returncode == 0 and r.stdout.strip() == allowed_role, (allowed_role, r.stderr)
            for denied_role in ("sw_web_r", "sw_helper_r", "sw_helper_w", "sw_owner", "sw_backup", "sw_inventory_r",
                                "sw_inventory_w", "postgres"):
                r = _psql_as(config.KIT_USER, denied_role, info.port, extra_groups=[cluster.DB_GROUP])
                assert r.returncode != 0, f"{config.KIT_USER} must be refused as {denied_role}"

            # filament-kit-web can connect ONLY as sw_web_r
            r = _psql_as(config.WEB_USER, "sw_web_r", info.port, extra_groups=[cluster.DB_GROUP])
            assert r.returncode == 0 and r.stdout.strip() == "sw_web_r", r.stderr
            for denied_role in ("sw_service_r", "sw_service_w", "sw_helper_w", "sw_owner", "postgres"):
                r = _psql_as(config.WEB_USER, denied_role, info.port, extra_groups=[cluster.DB_GROUP])
                assert r.returncode != 0, f"{config.WEB_USER} must be refused as {denied_role}"

            # spoolwarden-inventory can connect ONLY as sw_inventory_r/w
            for allowed_role in ("sw_inventory_r", "sw_inventory_w"):
                r = _psql_as("spoolwarden-inventory", allowed_role, info.port, extra_groups=[cluster.DB_GROUP])
                assert r.returncode == 0 and r.stdout.strip() == allowed_role, (allowed_role, r.stderr)
            for denied_role in ("sw_service_r", "sw_service_w", "sw_web_r", "sw_helper_w", "sw_owner", "postgres"):
                r = _psql_as("spoolwarden-inventory", denied_role, info.port, extra_groups=[cluster.DB_GROUP])
                assert r.returncode != 0, f"spoolwarden-inventory must be refused as {denied_role}"

            # root can connect as sw_helper_r, sw_helper_w, sw_owner, sw_backup
            for root_role in ("sw_helper_r", "sw_helper_w", "sw_owner", "sw_backup"):
                r = _psql_as("root", root_role, info.port)
                assert r.returncode == 0 and r.stdout.strip() == root_role, (root_role, r.stderr)

            # Unmapped user without spoolwarden-db group is refused at socket dir permissions
            r_nobody = _psql_as("nobody", "sw_service_r", info.port)
            assert r_nobody.returncode != 0

            # TCP is refused (listen_addresses = '')
            r_tcp = _psql_as("root", "sw_owner", info.port, host="127.0.0.1")
            assert r_tcp.returncode != 0

            # 5. Second provision_local_cluster is completely idempotent (changed == False)
            info2, changed2 = cluster.provision_local_cluster(db_xml_path=db_xml)
            assert info2.port == info.port and changed2 is False

            # 6. Drift detection & repair on real files
            hba = cluster.cluster_etc_dir(info.major) / "pg_hba.conf"
            hba.write_text(hba.read_text(encoding="utf-8") + "# drift\n", encoding="utf-8")
            assert "pg_hba.conf" in cluster.check_config_drift(major=info.major)
            drift_events: list[list[str]] = []
            monkeypatch.setattr(cluster, "_emit_drift_event", lambda d: drift_events.append(list(d)))
            cluster.reapply_config(major=info.major, emit_drift=True, restart_if_changed=True)
            assert drift_events == [["pg_hba.conf"]]
            assert cluster.check_config_drift(major=info.major) == []
        finally:
            if existing is None:    # a Hub's own cluster, found here before, is left alone
                _drop_what_was_made(files_before, conf_before)
                if not had_socket_dir:
                    shutil.rmtree(cluster.SOCKET_DIR, ignore_errors=True)
            for u in created_users:
                subprocess.run(["userdel", u], check=False, stdin=subprocess.DEVNULL)
            if not had_tmpfiles:
                try:
                    cluster.TMPFILES_PATH.unlink(missing_ok=True)
                except OSError:
                    pass
            if not had_db_group:
                subprocess.run(["groupdel", cluster.DB_GROUP], check=False, stdin=subprocess.DEVNULL)
