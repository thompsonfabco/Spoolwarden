"""RTA-X0258: the distribution's default PostgreSQL major is best effort: a supported-versions helper that hangs past
its time limit is "unknown", not an exception out of the Enterprise health snapshot."""
from __future__ import annotations

import subprocess

from spoolwarden.enterprise.store.health import probes


def test_x0258_a_supported_versions_helper_that_hangs_is_unknown(monkeypatch, tmp_path):
    helper = tmp_path / "supported-versions"
    helper.write_text("#!/bin/sh\n")
    real = probes.Path

    def where(p, *rest):
        mapped = {"/usr/share/postgresql-common/supported-versions": helper, "/etc/os-release": tmp_path / "none"}
        return real(mapped.get(str(p), p), *rest)

    def hangs(*a, **kw):
        raise subprocess.TimeoutExpired(a[0] if a else "supported-versions", kw.get("timeout", 5))

    monkeypatch.setattr(probes, "Path", where)
    monkeypatch.setattr(subprocess, "run", hangs)
    assert probes._distro_default_pg_major() is None
