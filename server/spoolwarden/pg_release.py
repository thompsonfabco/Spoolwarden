"""Which PostgreSQL this Ubuntu has, and the apt packages that go with it: the one place that says so.

Standard library only, no imports of the program: install/migrate_preflight.py loads this file by its path.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

SUPPORTED_MAJORS: tuple[int, ...] = (16, 17, 18)  # the PostgreSQL versions a Hub runs on
# VERSION_ID -> the major Ubuntu's `postgresql` package depends on there; any other release: apt is asked
UBUNTU_MAJORS: dict[str, int] = {"24.04": 16, "24.10": 16, "25.04": 17, "25.10": 17, "26.04": 18}
BASE_PACKAGES: tuple[str, ...] = ("postgresql-common", "libpq5")  # the packages whose names carry no version


def apt_major(*, timeout: float = 30) -> int | None:
    """The major apt's `postgresql` package depends on here; None when apt does not say."""
    try:
        res = subprocess.run(["apt-cache", "depends", "postgresql"], capture_output=True, text=True,
                             timeout=timeout, check=False, env=dict(os.environ, LC_ALL="C"))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    found = re.search(r"^\s*\|?Depends:\s*postgresql-(\d+)\s*$", res.stdout or "", re.M)
    return int(found.group(1)) if res.returncode == 0 and found else None


def distro_major(*, os_release: Path = Path("/etc/os-release"), timeout: float = 30) -> int | None:
    """This system's default PostgreSQL major: the table for the Ubuntu releases in it, else apt's answer."""
    try:
        text = Path(os_release).read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    fields = dict(re.findall(r'^(ID|VERSION_ID)="?([^"\n]*)"?\s*$', text, re.M))  # the two lines that name the release
    if fields.get("ID") == "ubuntu" and fields.get("VERSION_ID") in UBUNTU_MAJORS:
        return UBUNTU_MAJORS[fields["VERSION_ID"]]
    return apt_major(timeout=timeout)


def cluster_major(*, root: Path = Path("/")) -> int | None:
    """The major of the Hub's own cluster on this computer (the highest of several); None without one."""
    found = [int(conf.parent.parent.name) for conf in (Path(root) / "etc/postgresql").glob("*/spoolwarden/postgresql.conf")
             if conf.parent.parent.name.isdigit()]
    return max(found, default=None)


def package_major(*, root: Path = Path("/"), os_release: Path = Path("/etc/os-release")) -> int | None:
    """The major whose packages this computer needs: its cluster's, which is never changed here, else the default."""
    return cluster_major(root=root) or distro_major(os_release=os_release)


def packages(major: int | None) -> tuple[str, ...]:
    """The apt packages of Enterprise; without a major, only those whose names carry none."""
    if major is None:
        return BASE_PACKAGES
    return ("postgresql-common", f"postgresql-{major}", f"postgresql-client-{major}", "libpq5")


def refusal(major: int | None) -> str:
    """Why PostgreSQL cannot be installed for `major`; empty when it can."""
    if major in SUPPORTED_MAJORS:
        return ""
    supported = ", ".join(str(m) for m in SUPPORTED_MAJORS)  # as the sentence lists them
    if major is None:
        return ("cannot tell which PostgreSQL this system has (`apt-cache depends postgresql` names none); PostgreSQL "
                "was not installed. Run `sudo apt-get update`, then `sudo spoolwarden modules apply` again")
    return (f"this system offers PostgreSQL {major}, and this release of Spoolwarden supports {supported}; PostgreSQL "
            "was not installed. Update Spoolwarden, then run `sudo spoolwarden modules apply` again")
