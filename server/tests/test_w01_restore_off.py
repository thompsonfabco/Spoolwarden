"""A backup made with Enterprise off, restored while it is on: the restore's own apply switches Enterprise off and
takes the waiting events to the event files, while the restore holds the audit spools. That apply is let through the
hold; nobody else is.

Real code: the restore, the spool, the file store, the drain to the files and the command's start. Stands in for the
apply: a `run` that does the drain as `features apply` with Enterprise off does."""
import sys

import pytest

from test_backup import kit  # noqa: F401
from test_restore_retained_predecessors import _old, _prepare, _private_paths  # noqa: F401 - fixtures and their setup
from spoolwarden import backup, backup_io as bio, config, events
from spoolwarden.core import hooks
from spoolwarden.enterprise.store import audit_spool as spool, event_import

# The tests of the handed-on hold, which needs Linux descriptors
posix_only = pytest.mark.skipif(spool.fcntl is None, reason="the hold is handed on by descriptor, which is Linux's")


@pytest.fixture(autouse=True)
def _default_providers():
    """The restore guard _prepare expects: an earlier test of the same worker may have left a plugin's loaded."""
    hooks.get_providers().reset_for_testing()


def _wait(source: str, mark: str) -> None:
    spool.spool_event(source=source, kind="device.paired", severity="info", actor={"type": "hub"},
                      subject={"type": "hub", "id": mark}, data={"kind": "phone"})


def _filed() -> list[str]:
    return [e["subject"]["id"] for e in event_import._read_all_file_events(events.EventStore())
            if e["kind"] == "device.paired"]


def _drain_with_the_apply(cmd, ran):
    """What the restore runs: its apply drains both spools to the event files."""
    if "apply" not in cmd:
        return 0
    ran.append(cmd)
    _wait("root", "during")
    try:
        spool.drain_to_files()
    except OSError:
        return 1
    _wait("service", "late")    # spooled after the drain: it waits for the next apply
    return 0


@posix_only
@pytest.mark.parametrize("waiting", [(), ("root",), ("service",), ("root", "service")])
def test_the_restores_own_apply_is_let_through(kit, provision_audit_parent, waiting):
    saved, root, service = _prepare(kit, provision_audit_parent)
    for source in waiting:
        _wait(source, f"before-{source}")
    said, ran = [], []    # what the restore tells and the applies it starts
    assert backup.restore(saved, yes=True, run=lambda cmd: _drain_with_the_apply(cmd, ran), out=said.append) == 0, said
    assert len(ran) == 1
    assert sorted(_filed()) == sorted([f"before-{source}" for source in waiting] + ["during"])
    assert spool.backlog_count() == 1 and not _old(root).exists() and not _old(service).exists()
    assert spool.lent_fds() == ()
    spool.drain_to_files()    # no hold is left
    assert _filed().count("late") == 1 and len(_filed()) == len(waiting) + 2


@posix_only
def test_a_carried_event_that_is_nowhere_keeps_the_earlier_folders(kit, provision_audit_parent):
    saved, root, _service = _prepare(kit, provision_audit_parent)
    _wait("root", "before")

    def lose(cmd):
        if "apply" in cmd:
            for path in spool.spool_dir("root").glob("*.xml"):
                if not path.name.startswith("."):
                    path.unlink()
        return 0

    said: list = []
    assert backup.restore(saved, yes=True, run=lose, out=said.append) == 1
    assert "cleanup is incomplete" in " ".join(said) and _old(root).exists()


# What the stand-in apply process runs: 0 let through, 3 refused by the hold
_CHILD = """
import sys
from spoolwarden.enterprise.store import audit_spool
try:
    audit_spool.drain_to_files()
except OSError as exc:
    sys.exit(3 if "a restore holds" in str(exc) else 4)
"""


@posix_only
def test_only_a_command_that_was_handed_the_hold_gets_through(kit, provision_audit_parent, monkeypatch):
    provision_audit_parent()
    config.paths().state.mkdir(parents=True, exist_ok=True)
    child = [sys.executable, "-c", _CHILD]    # another process, as the apply is
    _wait("root", "one")
    with spool.restore_guard():
        assert bio.run(child) == 3    # a command beside the restore
        with monkeypatch.context() as patch:    # the name without the descriptor
            patch.setenv(spool._RESTORE_HOLD_ENV, "0")
            assert bio.run(child) == 3
        assert _filed() == []
        with spool.lend_restore_hold():
            assert bio.run(child) == 0
        assert bio.run(child) == 3
        with pytest.raises(OSError):    # the hold is still the restore's alone
            spool.drain_to_files()
    assert _filed() == ["one"]
