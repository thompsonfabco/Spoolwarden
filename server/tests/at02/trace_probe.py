"""Linux trace plumbing smoke, explicitly invoked apart from the acceptance cases."""
from pathlib import Path
import runpy
import subprocess
import sys

import pytest


@pytest.mark.skipif(sys.platform != "linux", reason="Linux strace smoke only")
def test_trace_readers(tmp_path, at02_trace):
    parent = tmp_path / "probe-parent.txt"
    child = tmp_path / "probe-child.txt"
    for path in (parent, child):
        path.write_bytes(b"ok")
    with at02_trace():
        assert parent.read_bytes() == b"ok"
        subprocess.run([sys.executable, "-I", "-S", "-B", "-c",
                        "import sys; sys.exit(open(sys.argv[1], 'rb').read() != b'ok')", str(child)],
                       stdin=subprocess.DEVNULL, check=True, timeout=15)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux strace smoke only")
def test_trace_guard_list():
    """Exercise the same pinned mixed-root paths and exceptions the parent applies to the trace."""
    trace = runpy.run_path(str(Path(__file__).resolve().parents[3] / "tools/at02/trace.py"))
    files = trace["guarded_files"]()
    prefixes = trace["_guarded_prefixes"](files)
    roots = [("/etc", "etc"), ("/backups", "backups"), ("/state", "state")]

    def group(path):
        return trace["_classify"]("/" + path, roots, prefixes)[0]

    for _, store in files:
        if store.startswith(("etc/", "backups/")):
            assert group(store) in ("authority", "sqlite"), store
    for path in ("etc/enterprise/last-drill.xml", "etc/enterprise/.last-drill.xml.abc.tmp",
                 "etc/.github_token.abc.tmp", "backups/.klipper-follow-queue.work.abc.tmp",
                 "backups/inventory-file.tmp", "etc/enterprise/audit-spool/unexpected"):
        assert group(path) == "authority"
    assert group("etc/config.xml") == "settings"
    assert group("backups/backup.tar.gz") == "archive"
    assert group("state/enterprise/audit-spool/.lock") == "spool"
    assert group("etc/enterprise/audit-spool/.chain-head.xml") == "spool"
