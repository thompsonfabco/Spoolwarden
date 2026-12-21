"""AT04-7: a sealed secret is read only by the roles the manifest names, the web role only its own stores, and the
dump `sw_backup` takes holds no secret in clear."""
from __future__ import annotations

import subprocess

import sw_pg
from moved_store_fixtures import moved_pg  # noqa: F401

from spoolwarden import moved_store
from spoolwarden.enterprise.store.repos import forms
from spoolwarden.enterprise.store.restore import pg_dump_restore

STORES = ("O16", "O17", "O20", "O42", "O43", "S04", "S08", "S09", "S26", "C15", "C29")     # every sealed store
WEB_STORES = ("O17", "S08", "S09")                                                         # what the web unit reads
# roles the manifest lets read ops.sealed_secret
READERS = {"sw_owner", "sw_helper_r", "sw_backup", "sw_service_r", "sw_service_w", "sw_helper_w", "sw_web_r"}


def _plain(store: str) -> str:
    return f"clear-text-of-{store}"


def _seal_all() -> None:
    with moved_store.write("helper") as tx:
        for store in STORES:
            forms.Sealed(store).put(tx, "k", _plain(store), actor="test")


def test_only_the_named_roles_can_read_the_secrets(moved_pg, pg_role_conn):
    _seal_all()
    with pg_role_conn("postgres", autocommit=True) as connection:
        readers = {role for role in sw_pg.ALL_ROLES if connection.execute(
            "SELECT has_any_column_privilege(%s, 'ops.sealed_secret', 'SELECT')", (role,)).fetchone()[0]}
    assert readers == READERS


def test_the_web_role_reads_only_its_own_stores(moved_pg):
    _seal_all()
    with moved_store.read("web") as tx:
        seen = {store: forms.Sealed(store).keys(tx) for store in STORES}
        for store in WEB_STORES:
            assert forms.Sealed(store).get(tx, "k") == _plain(store)
    assert seen == {store: (["k"] if store in WEB_STORES else []) for store in STORES}


def test_the_backup_dump_holds_no_secret_in_clear(moved_pg, tmp_path):
    _seal_all()
    out = tmp_path / "secrets.dump"
    pg_dump_restore.dump_to_file(out)     # no connection given: it dumps as sw_backup
    text = subprocess.run([str(pg_dump_restore.find_pg_binary("pg_restore")), "-f", "-", str(out)],
                          capture_output=True, check=True, timeout=120).stdout.decode("utf-8")
    assert text.count("enc:v1:") >= len(STORES)     # the rows are in the dump
    for store in STORES:
        assert _plain(store) not in text, store
