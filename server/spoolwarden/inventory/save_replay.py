"""Durable HOME intake receipts. Callers hold the process-shared inventory lock."""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import asdict

from .. import config, demo, inventory_identity, tags
from ..inventory_backends import NATIVE_URL
from ..profiles import statexml
from ..spoolman import SpoolmanError
from .spoolman_client import AddResult, TagConflict, _LOCK


class SaveUnavailable(Exception):
    """Replay safety cannot be checked. Keep the original save for a retry."""

    code = "save_unavailable"  # A temporary failure must not discard the client's save ID.


class SaveConflict(ValueError):
    """A request cannot safely continue an existing save."""

    def __init__(self, message="save_conflict"):
        self.code = "tag_save_pending" if message == "tag_save_pending" else "save_conflict"
        super().__init__(message)


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()).hexdigest()


def _path(key):
    # Reservation pointers come from persistent state. Never interpret them as paths.
    if not isinstance(key, str) or len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
        raise SaveUnavailable()
    return config.paths().state / "intake-saves" / (key + ".json")


def _read(key):
    path = _path(key)
    try:
        if not statexml.exists(path):
            return None
        data = statexml.read(path, tag="intake-save", mode=0o600, keep_old_form=False)
    except OSError as exc:
        raise SaveUnavailable() from exc
    if not data:
        raise SaveUnavailable()
    return data


def _write(key, data):
    try:
        statexml.write(_path(key), data, tag="intake-save", mode=0o600, keep_old_form=False)
    except OSError as exc:
        raise SaveUnavailable() from exc


def supported(sm) -> bool:
    """Probe the active native listener without creating state during preview."""
    if (getattr(sm, "inventory_backend_key", None) != "native"
            or getattr(sm, "base_url", None) != NATIVE_URL or demo.is_on()):
        return False
    try:
        info = sm.get("info?save_replay_v1=true")
    except SpoolmanError:
        return False
    return isinstance(info, dict) and info.get("save_replay_v1") is True


def _identity(sm, scope, save_id):
    if not isinstance(scope, str) or not scope.strip() or not isinstance(save_id, str):
        raise ValueError("A save requires an authenticated producer and UUID.")
    canonical = str(uuid.UUID(save_id))
    if not supported(sm):
        raise SaveUnavailable()
    authority = inventory_identity.client_authority(sm)
    if not authority:
        raise SaveUnavailable()
    namespace = "home-web" if scope.startswith("home-web:") else scope
    return _hash(["save", namespace, canonical]), authority


def _pending(authority, uid):
    if uid:
        reservation = _read(_hash(["tag", authority, uid]))
        if reservation:
            key = reservation.get("key")
            data = _read(key)
            if not data or data.get("authority") != authority or data.get("uid") != uid or not data.get("producer"):
                raise SaveUnavailable()
            if not data.get("complete") and not data.get("conflicted"):
                return key
    return None


def lookup(sm, save_scope, save_id, uid, *, spool_id=None):
    """Check before treating a station repeat as a weighing or a fresh intake."""
    with _LOCK:
        if save_id is None:
            if not uid or getattr(sm, "inventory_backend_key", None) != "native" or demo.is_on():
                return False
            key, authority = None, inventory_identity.client_authority(sm)
            if not authority:
                raise SaveUnavailable()
        else:
            key, authority = _identity(sm, save_scope, save_id)
        pending = _pending(authority, tags.normalize_uid(uid) if uid else None)
        if pending:
            data = _read(pending)
            if (data["producer"] != _hash(save_scope) or (key and pending != key)
                    or (spool_id is not None and data.get("result", {}).get("spool_ids") != [spool_id])):
                raise SaveConflict("tag_save_pending")
            return True
        data = _read(key) if key else None
        if data and data.get("authority") != authority:
            raise SaveUnavailable()
        if data and data["producer"] != _hash(save_scope):
            raise SaveConflict()
        return bool(data)


def finish_link(sm, save_scope, uid, spool_id, *, conflicted=False):
    """Resolve a delivered 502 through the existing explicit-spool continuation."""
    with _LOCK:
        if not lookup(sm, save_scope, None, uid, spool_id=spool_id):
            return
        key = _pending(inventory_identity.client_authority(sm), tags.normalize_uid(uid))
        data = _read(key)
        # Keep the failed receipt so its original save ID cannot recreate or reclaim the spool.
        data["conflicted" if conflicted else "complete"] = True
        _write(key, data)


def note_history(result, history_id):
    if not result.receipt_key:
        return
    with _LOCK:
        data = _read(result.receipt_key)
        if not data or data.get("history_id") not in (None, history_id):
            raise SaveConflict("The receipt already has different history.")
        data["history_id"] = result.history_id = history_id
        _write(result.receipt_key, data)


class Receipt:
    def __init__(self, sm, scope, save_id, items, uid, keep_sealed, weight):
        self.key, self.authority = _identity(sm, scope, save_id)
        self.uid = uid
        self.digest = _hash([items, uid, keep_sealed, weight])
        pending = _pending(self.authority, uid)
        if pending and pending != self.key:
            raise SaveConflict("tag_save_pending")
        data = _read(self.key)
        if data and data.get("authority") != self.authority:
            raise SaveUnavailable()
        if data and (data["producer"] != _hash(scope) or data["digest"] != self.digest):
            raise SaveConflict()
        if data and data.get("conflicted"):
            raise TagConflict(None, "This save ended in a tag conflict.")
        self.data = data or {"authority": self.authority, "digest": self.digest, "producer": _hash(scope),
                             "uid": uid, "items": items}

    def prepare(self, placed):
        if "placed" not in self.data:
            self.data["placed"] = placed
            _write(self.key, self.data)
        if self.uid:
            _write(_hash(["tag", self.authority, self.uid]), {"key": self.key})

    def refuse_link(self):
        """Retire only this receipt's pending link after a definitive tag conflict."""
        if _pending(self.authority, self.uid) == self.key:
            self.data["conflicted"] = True
            _write(self.key, self.data)

    def create(self, provider, body, ordinal):
        operation = _hash([self.authority, self.key, ordinal])
        return provider.save_spool_once(body, operation, self.digest, self.uid)

    def result(self):
        if "result" in self.data:
            result = AddResult(**self.data["result"])
            result.replayed = bool(self.data.get("complete"))
            result.history_id = self.data.get("history_id")
            return result
        return None

    def remember(self, result, *, complete):
        result.receipt_key = self.key
        self.data.update(result=asdict(result), complete=complete)
        _write(self.key, self.data)
