"""Proving tests: the E22(a) device marker is a server-issued random token whose only authority is its live
`auth.network_marker` row (F-067 / F-068). A marker the client chose is never recorded, and a marker whose row
`revoke_device_markers` deleted stops counting as known."""
from __future__ import annotations

import hashlib

import pytest

from spoolwarden.enterprise import users
from spoolwarden.enterprise.store.errors import PermissionDenied


def test_no_signing_key_or_signed_marker_remains():
    for name in ("_device_signing_key", "_FALLBACK_DEVICE_KEY", "_FALLBACK_DEVICE_KEY_LOCK", "sign_device_marker",
                 "verify_device_marker", "_SIGNED_DEVICE_RE"):
        assert not hasattr(users, name), name
    from spoolwarden.enterprise.users import roles_binding as users_roles_binding
    marker = users.issue_device_marker()
    assert marker != users.issue_device_marker()
    assert users.clean_device_marker(marker) == marker
    key = users_roles_binding._known_device_key("usr_a", marker)
    assert key == "known:usr_a|dev:" + hashlib.sha256(marker.encode("utf-8")).hexdigest()
    assert marker not in key


def test_a_client_chosen_marker_is_never_recorded(pg_store):
    chosen = "client-chosen-marker-0123456789"
    assert users.clean_device_marker(chosen) == chosen
    with pg_store["service"].write.task("signin") as tx:
        issued = users.remember_network("usr_a", "192.0.2.10", chosen, tx=tx)
        assert issued and issued != chosen
        assert users.device_marker_known(tx, "usr_a", chosen) is False
        assert users.device_marker_known(tx, "usr_a", issued) is True
        # Presenting the chosen value again still records nothing for it.
        again = users.remember_network("usr_a", "192.0.2.10", chosen, tx=tx)
        assert again not in (chosen, issued)
        assert users.device_marker_known(tx, "usr_a", chosen) is False
        # A marker known for another user is not taken over by this one.
        other = users.remember_network("usr_b", "192.0.2.11", issued, tx=tx)
        assert other != issued
        assert users.device_marker_known(tx, "usr_b", issued) is False
        # A known marker is kept.
        assert users.remember_network("usr_a", "192.0.2.10", issued, tx=tx) == issued


def test_a_marker_deleted_by_revoke_device_markers_stops_counting_as_known(pg_store):
    with pg_store["service"].write.task("signin") as tx:
        mine = users.remember_network("usr_a", "192.0.2.10", "", tx=tx)
        theirs = users.remember_network("usr_b", "192.0.2.11", "", tx=tx)
        assert users.device_marker_known(tx, "usr_a", mine) is True
    # Sign-in never deletes markers by prefix; revocation runs in its own maintenance transaction, as the password,
    # role and deletion paths call it.
    with pytest.raises(PermissionDenied):
        with pg_store["service"].write.task("signin") as tx:
            users.revoke_device_markers("usr_a", tx=tx)
    assert users.revoke_device_markers("usr_a") >= 1
    with pg_store["service"].write.task("signin") as tx:
        assert users.device_marker_known(tx, "usr_a", mine) is False
        assert users.device_marker_known(tx, "usr_b", theirs) is True
        # The revoked marker is not reused: the next full sign-in gets a fresh one.
        assert users.remember_network("usr_a", "192.0.2.10", mine, tx=tx) != mine
