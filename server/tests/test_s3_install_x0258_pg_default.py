"""RTA-X0258: the distribution's default PostgreSQL major is best effort: an apt-cache that hangs past its time limit is
"unknown", not an exception out of the Enterprise health snapshot."""
from __future__ import annotations

import subprocess

from spoolwarden import pg_release
from spoolwarden.enterprise.store.health import probes


def test_x0258_an_apt_cache_that_hangs_is_unknown(monkeypatch, tmp_path):
    real = pg_release.distro_major
    monkeypatch.setattr(pg_release, "distro_major",                 # a release outside the table: apt is asked
                        lambda **kw: real(os_release=tmp_path / "none", **kw))

    def hangs(*a, **kw):
        raise subprocess.TimeoutExpired(a[0], kw["timeout"])

    monkeypatch.setattr(subprocess, "run", hangs)
    assert probes._distro_default_pg_major() is None
