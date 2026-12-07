"""Enterprise workshop operations over verified user transactions and immutable event references."""
from __future__ import annotations

import hashlib

from . import store
from .store.errors import PermissionDenied
from .store.repos import workshop as repo


def request(proof, user_id, body=None):
    if not proof or not user_id:
        raise PermissionDenied("A signed-in account is required.")
    digest = hashlib.sha256(proof.encode()).digest()
    service = store.get("service")
    activity = []
    if body is not None:
        if body.get("action") == "handoff":
            with service.read.user(digest, consistency="fresh") as (tx, user):
                if not user or user.user_id != user_id:
                    raise PermissionDenied("The workshop session expired.")
                _, _, printers, spools = repo._identity(tx)
                activity = repo._visible_activity(tx, printers, spools)
        with service.write.user(digest, expected_user_id=user_id) as (tx, _):
            repo._change(tx, body, activity)
    # The service reader owns the event views. Refresh the session and its permissions after the write commits.
    with service.read.user(digest, consistency="fresh") as (tx, user):
        if not user or user.user_id != user_id:
            raise PermissionDenied("The workshop session expired.")
        return repo._view(tx)
