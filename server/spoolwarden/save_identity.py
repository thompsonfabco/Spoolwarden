"""Who sends a save and which one it is: the two parts that tell a repeated Add from a new one.

Responsibility: the checked save id and the scope of its sender. The scope comes from the signed-in caller and never from
the request's own fields, so one client can neither repeat nor occupy another client's save. It does not own the records
(`inventory.save_records`) or the saving (`inventory.save_replay`).

How to extend in 2 steps:
1. Add a scope function for the new kind of sender here, with a prefix no other scope has.
2. Pass it with the id to `inventory.save_replay.save_once`."""
from __future__ import annotations

import hashlib
from uuid import UUID, uuid4

PAGE_SCOPE = "page"  # the Hub's own page without a sign-in: it knows no sender, and the id itself cannot be guessed
WEB_UNIT_SCOPE = "web-unit"  # the separate web page service without a sign-in: as PAGE_SCOPE, and it outlives a new pairing
HUB_SCOPE = "hub"  # the sender of the ids the Hub makes itself, for a client that sends none


def station_scope(request) -> str | None:
    """The paired Weigh Station that sent the request, or None."""
    device = getattr(request.state, "paired_device_id", None)
    if device and getattr(request.state, "paired_device_scope", None) == "station":
        return f"station:{device}"
    return None


def save_scope(request) -> str:
    """The paired device or the signed-in caller that sent the request."""
    device = getattr(request.state, "paired_device_id", None)
    if device:
        return f"device:{device}"
    principal = getattr(request.state, "principal", None)
    caller = getattr(request.state, "rbac_caller", None) or {}
    identity = getattr(principal, "id", None) or caller.get("id")
    if not identity:
        raise ValueError("a save id needs a signed-in sender")
    return f"{getattr(principal, 'type', None) or caller.get('type') or 'user'}:{identity}"


def save_id(value) -> str:
    """The id in its one spelling. ValueError when it is not a UUID."""
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("save_id must be a UUID") from None


def sender_mark(scope: str) -> str:
    """What a client keeps beside its id, so that a save sent again under another pairing or sign-in is noticed. It tells
    nothing about the sender."""
    return hashlib.sha256(b"save-sender:" + scope.encode()).hexdigest()[:16]


def unpack(body: dict) -> dict:
    """The fields of a request. A save with an id comes whole inside `save_replay_v1`: a Hub that does not know ids then
    finds nothing to add in it, instead of adding the spools without the id."""
    if "save_replay_v1" not in body:
        if "save_id" in body:
            raise ValueError("a save_id is sent inside save_replay_v1")
        return body
    fields = body["save_replay_v1"]
    if len(body) != 1 or not isinstance(fields, dict) or fields.get("dry_run", False) is not False:
        raise ValueError("save_replay_v1 must hold one whole save")
    return {**fields, "save_id": save_id(fields.get("save_id")), "dry_run": False}


def hub_save() -> tuple[str, str]:
    """(scope, id) of one request of a client that sends no id: it protects against a stop, not against a repeat."""
    return HUB_SCOPE, str(uuid4())
