"""Save identities come from the authenticated request, never its posted fields."""
from uuid import UUID


def station_scope(request) -> str | None:
    device = getattr(request.state, "paired_device_id", None)
    if device and getattr(request.state, "paired_device_scope", None) == "station":
        return f"station:{device}"
    return None


def save_scope(request) -> str:
    device = getattr(request.state, "paired_device_id", None)
    if device:
        return f"device:{device}"
    principal = getattr(request.state, "principal", None)
    caller = getattr(request.state, "rbac_caller", None) or {}
    kind = getattr(principal, "type", None) or caller.get("type") or "user"
    identity = getattr(principal, "id", None) or caller.get("id")
    if not identity:
        raise ValueError("A save ID requires an authenticated producer")
    return f"{kind}:{identity}"


def save_id(value: str) -> str:
    """Canonicalize equivalent UUID spellings before journal lookup."""
    if not isinstance(value, str):
        raise ValueError("save_id must be a UUID")
    try:
        return str(UUID(value))
    except ValueError:
        raise ValueError("save_id must be a UUID") from None


def unpack(body: dict) -> dict:
    """Only a version-aware endpoint may interpret the nested commit as an addition."""
    if "save_replay_v1" not in body:
        return body
    commit = body["save_replay_v1"]
    if (len(body) != 1 or not isinstance(commit, dict) or "save_replay_v1" in commit
            or "save_id" not in commit or commit.get("dry_run", False) is not False):
        raise ValueError("Invalid save_replay_v1 request")
    return {**commit, "save_id": save_id(commit["save_id"]), "dry_run": False}
