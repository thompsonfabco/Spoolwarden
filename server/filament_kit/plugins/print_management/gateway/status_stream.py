"""WSS/protocol push adapter over existing StatusBroker with <=5s revocation disconnect."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import time

CRITICAL_STATES = frozenset({"error", "cancelled", "paused", "offline", "stale"})  # Immediate-flush printer states.
STATUS_RATE_CAP_S = 1.0  # 1 Hz coalescing cap on non-critical status updates.
REAUTH_MAX_INTERVAL_S = 2.0  # Re-verify authorization at least every 2s (<=5s revocation SLA).


@dataclass
class StreamCursorState:
    """Tracks last emitted sequence, epoch, and printer state for coalescing."""

    last_cursor: str | None = None  # Last signed StatusBroker cursor.
    last_sent_at: float = 0.0  # Monotonic timestamp of last emitted frame.
    last_state: str | None = None  # Last observed printer_state or connection_state.
    closed: bool = False  # True once stream has been closed or revoked.


def format_protocol_frame(profile_id: str, frame: dict) -> dict:
    """Project a normalized StatusBroker frame into a protocol-specific envelope."""
    if profile_id == "orca-moonraker":
        temps = frame.get("temperatures_c") or {}
        progress = frame.get("progress_percent")
        return {
            "jsonrpc": "2.0",
            "method": "notify_status_update",
            "params": [
                {
                    "print_stats": {"state": frame.get("printer_state") or "unknown"},
                    "display_status": {"progress": progress / 100.0 if progress is not None else None},
                    "extruder": {"temperature": temps.get("nozzle")},
                    "heater_bed": {"temperature": temps.get("bed")},
                },
                frame.get("sequence", 0),
            ],
        }
    if profile_id in ("orca-host", "prusa-octo", "cura-octo"):
        return {
            "current": {
                "state": {"text": frame.get("printer_state") or "unknown"},
                "progress": {"completion": frame.get("progress_percent")},
                "temps": [frame.get("temperatures_c") or {}],
            }
        }
    if profile_id == "prusa-link":
        temps = frame.get("temperatures_c") or {}
        return {
            "printer": {
                "state": (frame.get("printer_state") or "unknown").upper(),
                "temp_nozzle": temps.get("nozzle"),
                "temp_bed": temps.get("bed"),
            }
        }
    return dict(frame)


async def stream_status_frames(
    *,
    broker,
    proof_pair: tuple[bytes, str],
    initial_binding,
    resolve_binding_fn,
    profile_id: str = "orca-sw-agent",
    previous_cursor: str | None = None,
    poll_interval_s: float = 0.5,
    max_frames: int | None = None,
    now_fn=time.monotonic,
):
    """Async generator yielding coalesced, reauth-verified protocol status events.

    Closes within <=5s on revocation, binding revision bump, or cursor mismatch.
    """
    state = StreamCursorState(last_cursor=previous_cursor)
    emitted = 0
    last_reauth = 0.0
    while not state.closed:
        now = now_fn()
        if now - last_reauth >= REAUTH_MAX_INTERVAL_S or state.last_sent_at == 0.0:
            current = resolve_binding_fn()
            last_reauth = now
            if current is None:
                state.closed = True
                yield {"event": "revoked", "data": {"reason": "unauthorized"}}
                return
            if current != initial_binding:
                state.closed = True
                yield {"event": "reset", "data": {"reason": "snapshot_required"}}
                return
        frame = broker.snapshot(initial_binding)
        cursor = broker.cursor(proof_pair, initial_binding, frame["collector_epoch"], frame["sequence"])
        cur_state = f"{frame.get('connection_state')}:{frame.get('printer_state')}"
        is_critical = (
            frame.get("connection_state") in CRITICAL_STATES
            or frame.get("printer_state") in CRITICAL_STATES
        ) and cur_state != state.last_state

        if state.last_cursor is not None:
            try:
                pos = broker.position(state.last_cursor, proof_pair, initial_binding, frame)
            except ValueError:
                state.closed = True
                yield {"event": "reset", "data": {"reason": "snapshot_required"}}
                return
            changed = pos < frame["sequence"]
        else:
            changed = True

        if changed and (is_critical or state.last_sent_at == 0.0 or (now - state.last_sent_at) >= STATUS_RATE_CAP_S):
            state.last_cursor = cursor
            state.last_sent_at = now
            state.last_state = cur_state
            event_kind = "snapshot" if emitted == 0 and previous_cursor is None else "delta"
            emitted += 1
            yield {
                "event": event_kind,
                "cursor": cursor,
                "data": format_protocol_frame(profile_id, frame),
            }
            if max_frames is not None and emitted >= max_frames:
                return
        await asyncio.sleep(min(poll_interval_s, REAUTH_MAX_INTERVAL_S))
