"""RTA-X0302 (owner): a reader config rewritten by a command run as root stays the Hub's.

The reader config (state/reader-config.xml, 0600) is rewritten through a temp file and a rename. Run as root (`sudo
spoolwarden devices show` / `devices set` work in the command's own process), the new file belonged to root and the
Hub's service user could no longer read it; the one-time cleanup of a non-IPv4 Hub IP an older Hub saved made a read
do that too. Now the new file is handed to the state folder's owner before the rename, as other state files are.
The first test fakes root and records the owner calls; the second needs a real root run (sudo .../pytest -k root)."""
from __future__ import annotations

import os
import stat
import sys

import pytest

from spoolwarden import config, envnames, reader_config

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX owners and modes")  # owners: POSIX only
ROOT = hasattr(os, "geteuid") and os.geteuid() == 0     # a real root run can check real owners
HUB_UID = 54322                                         # the Hub's service user in the root test (any other uid)
TID = "r1"                                              # a reader id in the token store's id form
BAD = ('<?xml version="1.0" encoding="utf-8"?>\n<reader-config version="1"><reader id="r1" config-version="3" '
       'ota-now="0" reboot-now="0"><setting id="hub_ip" value="hub.local" /></reader></reader-config>')  # older Hub


@pytest.fixture
def state(tmp_path, monkeypatch):
    """A kit whose state folder holds a reader config with a value the cleanup drops; returns the state folder."""
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(envnames.NEW_PREFIX + name.upper(), str(tmp_path / name))
    st = config.paths().state
    (st / reader_config.FILE).write_text(BAD, encoding="utf-8")
    os.chmod(st / reader_config.FILE, 0o600)
    return st


@pytest.mark.skipif(ROOT, reason="fakes root; the real root run is the next test")
def test_a_rewrite_as_root_hands_the_file_to_the_state_folders_owner(state, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    chowned = []
    monkeypatch.setattr(os, "fchown", lambda fd, uid, gid: chowned.append((uid, gid)))
    monkeypatch.setattr(os, "chown", lambda path, uid, gid, **k: chowned.append((uid, gid)))
    hub = (state.stat().st_uid, state.stat().st_gid)
    assert reader_config.effective(TID)["hub_ip"] == ""               # the read that drops the value rewrites
    assert chowned and set(chowned) == {hub}
    chowned.clear()
    reader_config.update(TID, {"dim_after_s": 90})                     # `devices set` writes the same way
    assert chowned and set(chowned) == {hub}
    assert stat.S_IMODE((state / reader_config.FILE).stat().st_mode) == 0o600


@pytest.mark.skipif(not ROOT, reason="owners: run as root (sudo)")
def test_as_root_the_file_keeps_the_hubs_owner_and_mode(state):
    os.chown(state, HUB_UID, HUB_UID)
    os.chown(state / reader_config.FILE, HUB_UID, HUB_UID)
    assert reader_config.effective(TID)["hub_ip"] == ""
    s = os.stat(state / reader_config.FILE)
    assert (s.st_uid, s.st_gid, stat.S_IMODE(s.st_mode)) == (HUB_UID, HUB_UID, 0o600)
    assert reader_config.pending(TID)["config_version"] == 4
    reader_config.update(TID, {"dim_after_s": 90})
    s = os.stat(state / reader_config.FILE)
    assert (s.st_uid, s.st_gid, stat.S_IMODE(s.st_mode)) == (HUB_UID, HUB_UID, 0o600)
