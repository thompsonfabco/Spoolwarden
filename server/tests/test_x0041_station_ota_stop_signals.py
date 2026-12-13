"""RTA-X0041 (root service): a stop at any point of the update still answers and still restarts the station.

The root service (station/ota_apply.py) runs the update the station asked for; when a restart was asked for while the
update waited, it restarts the station after the update, whatever the outcome. Only the install step of the update
turned a stop signal (SIGTERM, SIGHUP: `systemctl stop`, the unit's time limit) into an orderly end, so a stop while
the release was downloaded, verified or checked before the install killed the service outright: no answer (the
station showed "updating" for up to an hour) and no restart. Now the root service handles a stop over the whole
update: the answer is written as an error and the restart done exactly once; a stop during the restart or the answer
is only logged. SIGKILL cannot be handled by any process (systemd's ExecStopPost starts the units again then).

Each case runs the root service in its own process, which sends the stop to itself at the named point; the test only
ever signals that process."""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap

import pytest

from spoolwarden.profiles import statexml
from spoolwarden.station import ota

from test_mr_w4_x0041_station_ota_result import _queue_update, station  # noqa: F401

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")  # SIGTERM to oneself: POSIX only

CHILD = textwrap.dedent('''
    import os, signal, sys, time
    from pathlib import Path
    from spoolwarden import updates
    from spoolwarden.station import ota_apply

    phase, out = sys.argv[1], Path(sys.argv[2])

    def stop():
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(5)                       # the work the stop interrupts
        raise AssertionError("the stop did not end the update")

    def update(cfg):
        if phase == "install":
            with updates._sigterm_exits():  # the install's own handler, inside the root service's
                stop()
        elif phase != "restart":            # download, verify, preflight: no handler of the update's own
            stop()
        return 0
    updates.update = update

    def run(cmd):
        with open(out / "restarts", "a", encoding="utf-8") as fh:
            fh.write(" ".join(cmd) + "\\n")
        if phase == "restart":
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.2)
        return 0
    ota_apply._run = run
    rc = ota_apply.main()
    (out / "handler").write_text(str(signal.getsignal(signal.SIGTERM) is signal.SIG_DFL), encoding="utf-8")
    sys.exit(rc)
''')  # the root service with the update replaced, stopped at the phase named in argv[1]


def _run_root_service(station, tmp_path, phase):
    """Queue an update with a restart after it, run the root service in a child stopped at `phase`; (rc, answer,
    restarts, handler put back)."""
    _queue_update()
    assert ota.trigger_restart()[0] == 202
    out = tmp_path / "out"
    out.mkdir()
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(p for p in sys.path if p))
    proc = subprocess.run([sys.executable, "-c", CHILD, phase, str(out)], env=env, capture_output=True, text=True,
                          timeout=60)
    answer = statexml.loads((station / "result.xml").read_bytes(), "result")
    restarts = (out / "restarts").read_text(encoding="utf-8").splitlines() if (out / "restarts").exists() else []
    handler = (out / "handler").read_text(encoding="utf-8") if (out / "handler").exists() else None
    return proc.returncode, answer, restarts, handler, proc.stderr


@pytest.mark.parametrize("phase", ["download", "verify", "preflight", "install"])
def test_a_stop_during_the_update_is_answered_and_the_restart_still_happens(station, tmp_path, phase):
    rc, answer, restarts, handler, err = _run_root_service(station, tmp_path, phase)
    assert rc == 1, err
    assert answer["action"] == "update" and answer["state"] == "error" and "stopped" in answer["error"]
    assert len(restarts) == 1 and restarts[0].startswith("systemctl restart ")
    assert handler == "True"                                    # the stop handling is put back afterwards


def test_a_stop_during_the_restart_is_only_logged(station, tmp_path):
    rc, answer, restarts, handler, err = _run_root_service(station, tmp_path, "restart")
    assert rc == 0, err
    assert answer["action"] == "update" and answer["state"] == "done"
    assert len(restarts) == 1
    assert handler == "True"
