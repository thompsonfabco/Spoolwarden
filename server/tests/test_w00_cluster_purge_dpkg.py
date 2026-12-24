"""Unit tests for dpkg -s status parsing in snapshot_preexisting_pg (D388.2)."""
from __future__ import annotations

import subprocess

import pytest

from spoolwarden import pg_release
from spoolwarden.enterprise.store import cluster

TARGET_PKG = "postgresql-common"  # Package whose leftover conffiles triggered D388.2.
ABSENT = "dpkg-query: package '{}' is not installed and no information is available\n"  # dpkg's words for "no such"


@pytest.fixture(autouse=True)
def _known_postgresql(monkeypatch):
    """The snapshot needs to know which packages to ask about, also on a host without apt."""
    monkeypatch.setattr(pg_release, "distro_major", lambda **kw: 16)


def _make_runner(answer: tuple[int, str, str] | OSError):
    """dpkg answers `answer` for TARGET_PKG and "not installed" for every other package."""
    def run(cmd, **kw):
        if cmd[:4] == ["env", "LC_ALL=C", "dpkg", "-s"]:
            pkg = cmd[4]
            if pkg != TARGET_PKG:
                return subprocess.CompletedProcess(cmd, 1, "", ABSENT.format(pkg))
            if isinstance(answer, OSError):
                raise answer
            return subprocess.CompletedProcess(cmd, *answer)
        if cmd[:2] == ["pg_lsclusters", "--no-header"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        raise AssertionError(f"Unexpected command: {cmd}")

    return run


def _status(*states: str) -> tuple[int, str, str]:
    """A successful `dpkg -s` with one stanza per status."""
    return 0, "".join(f"Package: {TARGET_PKG}\nStatus: {s}\nPriority: optional\n\n" for s in states), ""


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (_status("install ok installed"), [TARGET_PKG]),
        (_status("hold ok installed"), [TARGET_PKG]),
        (_status("install ok half-configured"), [TARGET_PKG]),
        (_status("install ok unpacked"), [TARGET_PKG]),
        (_status("install ok triggers-pending"), [TARGET_PKG]),
        (_status("install ok triggers-awaited"), [TARGET_PKG]),
        (_status("deinstall ok installed"), [TARGET_PKG]),
        (_status("install reinstreq half-installed"), [TARGET_PKG]),
        (_status("deinstall ok config-files", "install ok installed"), [TARGET_PKG]),
        (_status("deinstall ok config-files"), []),
        (_status("purge ok not-installed"), []),
        ((1, "", ABSENT.format(TARGET_PKG)), []),
    ],
    ids=[
        "install_ok_installed",
        "held",
        "half_configured",
        "unpacked",
        "triggers_pending",
        "triggers_awaited",
        "deinstall_ok_installed",
        "reinstreq_half_installed",
        "second_architecture_installed",
        "deinstall_ok_config_files",
        "purge_ok_not_installed",
        "never_installed",
    ],
)
def test_snapshot_preexisting_pg_dpkg_status(answer: tuple[int, str, str], expected: list[str]) -> None:
    snap = cluster.snapshot_preexisting_pg(run=_make_runner(answer))
    assert snap["preexisting_packages"] == expected
    assert snap["preexisting_main_clusters"] == []


@pytest.mark.parametrize(
    "answer",
    [
        (2, "", "dpkg-query: error: parsing file '/var/lib/dpkg/status'"),
        (2, f"Package: {TARGET_PKG}\nStatus: install ok installed\n", ""),
        (1, "", "dpkg: error: something else"),
        (0, "", ""),
        (127, "", "env: 'dpkg': No such file or directory"),
        FileNotFoundError("env"),
    ],
    ids=["dpkg_failing", "nonzero_exit_code", "exit_1_other_error", "no_status_line", "dpkg_missing", "cannot_run"],
)
def test_snapshot_preexisting_pg_refuses_when_dpkg_cannot_say(answer: tuple[int, str, str] | OSError) -> None:
    with pytest.raises(cluster.ClusterError, match=f"cannot tell whether the package {TARGET_PKG}"):
        cluster.snapshot_preexisting_pg(run=_make_runner(answer))
