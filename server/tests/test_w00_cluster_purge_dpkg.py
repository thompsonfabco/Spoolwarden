"""Unit tests for dpkg -s status parsing in snapshot_preexisting_pg (D388.2)."""
from __future__ import annotations

import subprocess

import pytest

from spoolwarden.enterprise.store import cluster

TARGET_PKG = "postgresql-common"  # Package whose leftover conffiles triggered D388.2.


def _make_runner(dpkg_map: dict[str, tuple[int, str]]):
    def run(cmd, **kw):
        if cmd[:2] == ["dpkg", "-s"]:
            pkg = cmd[2]
            rc, stdout = dpkg_map.get(pkg, (1, ""))
            return subprocess.CompletedProcess(cmd, rc, stdout, "")
        if cmd[:2] == ["pg_lsclusters", "--no-header"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        raise AssertionError(f"Unexpected command: {cmd}")

    return run


@pytest.mark.parametrize(
    ("returncode", "stdout", "expected"),
    [
        (
            0,
            f"Package: {TARGET_PKG}\nStatus: install ok installed\nPriority: optional\n",
            [TARGET_PKG],
        ),
        (
            0,
            f"Package: {TARGET_PKG}\nStatus: deinstall ok config-files\nPriority: optional\n",
            [],
        ),
        (
            0,
            f"Package: {TARGET_PKG}\nStatus: purge ok not-installed\nPriority: optional\n",
            [],
        ),
        (
            1,
            f"Package: {TARGET_PKG}\nStatus: install ok installed\nPriority: optional\n",
            [],
        ),
    ],
    ids=[
        "install_ok_installed",
        "deinstall_ok_config_files",
        "purge_ok_not_installed",
        "nonzero_exit_code",
    ],
)
def test_snapshot_preexisting_pg_dpkg_status(returncode: int, stdout: str, expected: list[str]) -> None:
    snap = cluster.snapshot_preexisting_pg(run=_make_runner({TARGET_PKG: (returncode, stdout)}))
    assert snap["preexisting_packages"] == expected
    assert snap["preexisting_main_clusters"] == []
