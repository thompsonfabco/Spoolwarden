"""The last mends of stage 1: one view context per spool list, what a kept copy and a nightly without a name say,
a mounted single file, a deadlocked trail shut, and an LDAP pass during an update."""
from __future__ import annotations

import argparse
import contextlib
import tarfile

import pytest

from spoolwarden import backup, datastore_mode, inventory
from spoolwarden.backup import restore_flow
from spoolwarden.cli import cmd_enterprise
from spoolwarden.enterprise import scheduler
from spoolwarden.enterprise.store import cluster
from spoolwarden.enterprise.store.errors import SchemaIncompatibleError
from test_backup import Runner, kit  # noqa: F401 - kit is a fixture
from test_hub_page_audit import hub_app  # noqa: F401 - a fixture
from test_hub_spools_checked_out import get, made  # noqa: F401 - a fixture and its helper

NIGHT = "2026-11-09.tar.gz"  # the nightly file's name


def test_a_spool_list_reads_the_registry_and_alert_settings_once(hub_app, made, monkeypatch):  # noqa: F811
    reads, real = [], inventory.view_context       # one entry per context built
    monkeypatch.setattr(inventory, "view_context", lambda: (reads.append(1), real())[1])
    answer = get(hub_app, "spools")
    assert answer.status_code == 200 and len(answer.json()["spools"]) > 1, answer.text
    assert len(reads) == 1


def _unnamed_nightly(root):
    """A nightly as an earlier release wrote it: no machine and no version in its first member."""
    night = root / "backups" / NIGHT
    night.parent.mkdir(mode=0o700, exist_ok=True)
    night.touch(mode=0o600)
    backup.archive.nightly_tar(night, night.parent, night)
    old = root / "old.tar.gz"
    with tarfile.open(night) as src, tarfile.open(old, "w:gz") as dst:
        for m in src:
            m.pax_headers = {k: v for k, v in m.pax_headers.items() if "spoolwarden." not in k}
            dst.addfile(m, src.extractfile(m) if m.isfile() else None)
    return old


def test_a_nightly_that_names_no_machine_or_version_says_not_recorded(kit):  # noqa: F811
    zipped = kit / "converted.zip"
    with zipped.open("wb") as fh:
        backup.from_daily(_unnamed_nightly(kit), fh)
    m = backup.verify(zipped)
    assert (m.host, m.kit) == ("", "") and restore_flow.refusal(m) is None
    said: list[str] = []
    assert backup.restore(zipped, yes=True, run=Runner(), out=said.append) == 0, said
    text = "\n".join(said)
    assert "machine: not recorded" in text and "Spoolwarden version: not recorded" in text, text
    assert restore_flow.MAYBE_OLD_HUB_LINE in text and restore_flow.OLD_HUB_LINE not in text, text


def test_the_kept_copy_leaves_out_the_web_key_and_session_seals(kit):  # noqa: F811
    ent = kit / "etc" / "enterprise"
    ent.mkdir(exist_ok=True)
    for name in ("web.key", "session_seals.xml", "kept.xml"):
        (ent / name).write_text("x\n")
    (kit / "native" / "inventory.db").write_bytes(b"not a database")
    kept = restore_flow._keep_as_is([kit / "etc", kit / "state"])
    names = {p.name for p in kept.rglob("*")}
    assert "kept.xml" in names and not names & {"web.key", "session_seals.xml"}, names


def test_a_mounted_single_file_gets_its_own_steps(kit):  # noqa: F811
    single = kit / "state" / "devices.json"
    text = restore_flow._mount_refusal([single])
    assert f"sudo cp -p {single} {single}.mounted && sudo umount {single} && sudo mv {single}.mounted {single}" in text, text
    assert "sudo install -d" not in text, text


class _Trail:
    """A connection whose first statement fails with `sqlstate`; `begun` counts the transactions opened."""

    def __init__(self, sqlstate):
        self.sqlstate, self.begun = sqlstate, 0    # the failure to raise once; transactions so far

    def transaction(self):
        self.begun += 1
        return contextlib.nullcontext()

    def cursor(self):
        return contextlib.nullcontext(self)

    def execute(self, _sql):
        if self.begun == 1:
            error = RuntimeError(self.sqlstate)
            error.sqlstate = self.sqlstate
            raise error


@pytest.mark.parametrize("sqlstate,begun", [("40P01", 2), ("55P03", 1)])
def test_shutting_the_event_trail_runs_once_more_after_a_deadlock_only(sqlstate, begun):
    conn = _Trail(sqlstate)
    with contextlib.nullcontext() if sqlstate == "40P01" else pytest.raises(RuntimeError):
        cluster._close_event_trail(conn)
    assert conn.begun == begun


@pytest.mark.parametrize("actual,quiet", [(1, True), (3, False)])
def test_a_scheduled_ldap_pass_over_an_older_schema_ends_quietly(actual, quiet, monkeypatch):
    def older(_pol):
        try:
            raise SchemaIncompatibleError("schema", actual=actual, required=2)
        except SchemaIncompatibleError as exc:
            raise RuntimeError("unreachable") from exc

    monkeypatch.setattr(datastore_mode, "postgres_bound", lambda: True)
    monkeypatch.setattr(scheduler, "_sync_ldap_users", older)
    args = argparse.Namespace(scheduled=True)
    with contextlib.nullcontext() if quiet else pytest.raises(RuntimeError):
        assert cmd_enterprise._ldap_sync(args, argparse.Namespace(load_policy=dict)) == 0
