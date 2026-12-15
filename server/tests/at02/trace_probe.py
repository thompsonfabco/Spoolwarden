"""Linux trace plumbing smoke, explicitly invoked apart from the acceptance cases."""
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
