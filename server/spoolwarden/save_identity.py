"""Who sends a save and which one it is: the two parts that tell a repeated Add from a new one.

Responsibility: the checked save id and the scope of its sender. The scope comes from the signed-in caller and never from
the request's own fields, so one client can neither repeat nor occupy another client's save. It does not own the records
(`inventory.save_records`) or the saving (`inventory.save_replay`).

How to extend in 2 steps:
1. Add a scope function for the new kind of sender here, with a prefix no other scope has.
2. Pass it with the id to `inventory.save_replay.save_once`."""
from __future__ import annotations

from uuid import UUID, uuid4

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


def hub_save() -> tuple[str, str]:
    """(scope, id) of one request of a client that sends no id: it protects against a stop, not against a repeat."""
    return HUB_SCOPE, str(uuid4())
