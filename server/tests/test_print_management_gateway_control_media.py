"""Tests for Stage 3 gateway status stream, typed commands, media relay, and AT-036..AT-039/AT-062/AT-065/AT-098."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import time
from types import SimpleNamespace
from uuid import uuid4

from spoolwarden.enterprise.store.repos.production_gateway_status import Binding
from spoolwarden.plugins.print_management import service
from spoolwarden.plugins.print_management.companion.auth import PrincipalProof
from spoolwarden.plugins.print_management.gateway import commands, media_relay, status_stream
from spoolwarden.plugins.print_management.gateway.parser import ParserRejection
from spoolwarden.plugins.print_management.gateway_status import StatusBroker

ENDPOINT_ID = str(uuid4())  # Test endpoint UUID.
ATTEMPT_ID = str(uuid4())  # Test attempt UUID.
OP_KEY = str(uuid4())  # Test operation idempotency UUID.


def _obs(revision: int, *, connectivity: str = "online", execution: str = "printing", percent: int = 25):
    now = time.time()
    return SimpleNamespace(
        revision=revision,
        generation=1,
        session="sess_1",
        connectivity=connectivity,
        execution=execution,
        reported_at=now,
        sampled_at=now,
        percent=percent,
        slot_presence=(True,),
        slots_reported=True,
        remaining_min=10,
        layer=5,
        total_layers=20,
        temperatures=(210.0, 60.0, 35.0),
    )


def _binding(revision: int = 1) -> Binding:
    return Binding(
        endpoint=ENDPOINT_ID,
        revision=revision,
        source="printer_priv_1",
        generation=1,
        epoch="epoch_1",
        scope=("operator", 1),
        enrollment=1,
        reason=None,
    )


def test_at036_at037_at038_status_stream_transition_revision_reset_and_revocation():
    """AT-036/AT-037/AT-038: Status stream emits critical offline transition, resets on revision bump, and closes on revoke."""
    broker = StatusBroker()
    b1 = _binding(1)
    broker.publish("printer_priv_1", "epoch_1", "col_1", 1, _obs(1, connectivity="online", execution="printing", percent=40))

    async def _run_transition():
        frames = []
        calls = [0]

        def _resolve():
            calls[0] += 1
            if calls[0] == 2:
                broker.publish("printer_priv_1", "epoch_1", "col_1", 1, _obs(2, connectivity="online", execution="paused", percent=40))
            return b1

        async for item in status_stream.stream_status_frames(
            broker=broker,
            proof_pair=(b"t" * 32, "usr_1"),
            initial_binding=b1,
            resolve_binding_fn=_resolve,
            profile_id="orca-moonraker",
            poll_interval_s=0.01,
            max_frames=2,
            now_fn=lambda: time.monotonic() + calls[0] * 3.0,
        ):
            frames.append(item)
        return frames

    frames = asyncio.run(_run_transition())
    assert len(frames) == 2
    assert frames[0]["data"]["method"] == "notify_status_update"
    assert frames[1]["event"] == "delta"

    # AT-037: revision bump -> reset
    async def _run_reset():
        out = []
        calls = [0]

        def _resolve():
            calls[0] += 1
            return b1 if calls[0] == 1 else replace(b1, revision=2)

        async for item in status_stream.stream_status_frames(
            broker=broker,
            proof_pair=(b"t" * 32, "usr_1"),
            initial_binding=b1,
            resolve_binding_fn=_resolve,
            poll_interval_s=0.01,
            now_fn=lambda: time.monotonic() + calls[0] * 3.0,
        ):
            out.append(item)
        return out

    reset_frames = asyncio.run(_run_reset())
    assert reset_frames[-1]["event"] == "reset"
    assert reset_frames[-1]["data"]["reason"] == "snapshot_required"

    # AT-038: revocation -> revoked & closed
    async def _run_revoke():
        out = []
        calls = [0]

        def _resolve():
            calls[0] += 1
            return b1 if calls[0] == 1 else None

        async for item in status_stream.stream_status_frames(
            broker=broker,
            proof_pair=(b"t" * 32, "usr_1"),
            initial_binding=b1,
            resolve_binding_fn=_resolve,
            poll_interval_s=0.01,
            now_fn=lambda: time.monotonic() + calls[0] * 3.0,
        ):
            out.append(item)
        return out

    rev_frames = asyncio.run(_run_revoke())
    assert rev_frames[-1]["event"] == "revoked"


def test_at039_at062_commands_rejects_raw_gcode_and_enforces_approval(monkeypatch):
    """AT-039/AT-062: Gateway commands reject raw G-code/motion fields and preserve approval holds."""
    for bad_field in ("gcode", "script", "raw_gcode", "heater", "motion"):
        try:
            commands.validate_command_payload({
                "action": "start",
                "attempt_id": ATTEMPT_ID,
                "attempt_revision": 1,
                "operation_key": OP_KEY,
                bad_field: "M104 S220",
            })
            raise AssertionError(f"Expected rejection for {bad_field}")
        except ParserRejection as exc:
            assert exc.status_code == 403
            assert exc.error_code == "raw_gcode_denied"

    valid_cmd = commands.validate_command_payload({
        "action": "start",
        "attempt_id": ATTEMPT_ID,
        "attempt_revision": 1,
        "operation_key": OP_KEY,
    })
    monkeypatch.setattr(
        commands.companion_auth,
        "scoped_write_tx",
        lambda *_a, **kw: kw["callback"](object(), {"actor_id": "usr_1"}),
    )
    monkeypatch.setattr(
        commands.companion_auth,
        "resolve_companion_actor",
        lambda *_a, **_kw: {"actor_id": "usr_1"},
    )
    principal = PrincipalProof(b"a" * 32, "user", "usr_1", "usr_1", "127.0.0.1", True)
    status, payload = commands.dispatch_gateway_command(
        principal,
        ENDPOINT_ID,
        valid_cmd,
        enqueue_fn=lambda *_a, **_kw: {"outcome": "approval_required"},
        epoch_fn=lambda: str(uuid4()),
    )
    assert status == 409
    assert payload["error"] == "approval_required"


def test_at065_media_relay_rejects_query_tokens_and_stops_on_revocation(monkeypatch):
    """AT-065: Media relay rejects query credentials, hides backend URLs, and stops <=5s on revocation."""
    monkeypatch.setattr(service, "capability_enabled", lambda _cap: True, raising=False)
    req = SimpleNamespace(
        query_params={"ticket": "leak_in_url"},
        path_params={"id": ENDPOINT_ID},
        method="GET",
        headers={},
    )
    resp = asyncio.run(media_relay.handle(req))
    assert resp.status_code == 422

    async def _frames():
        for idx in range(5):
            yield f"frame-{idx}".encode()

    checks = [0]

    def _verify():
        checks[0] += 1
        return checks[0] <= 1

    async def _collect():
        out = []
        async for chunk in media_relay.relay_camera_frames(
            frame_iter=_frames(),
            verify_fn=_verify,
            poll_interval_s=0.0,
        ):
            out.append(chunk)
        return out

    relayed = asyncio.run(_collect())
    assert relayed == [b"frame-0"]


def test_at098_commands_and_media_return_404_when_disabled(monkeypatch):
    """AT-098: commands.handle and media_relay.handle return 404 not_found when native_slicer disabled."""
    monkeypatch.setattr(service, "capability_enabled", lambda _cap: False, raising=False)
    req = SimpleNamespace(
        state=SimpleNamespace(token="tok", user={"id": "usr_1", "type": "user"}),
        path_params={"id": ENDPOINT_ID},
        query_params={},
        headers={},
        method="POST",
    )
    assert asyncio.run(commands.handle(req)).status_code == 404
    assert asyncio.run(media_relay.handle(req)).status_code == 404


def test_s3_commands_resume_perm_mtls_and_denied_mapping(monkeypatch):
    """S3-#3B: resume checks production.execution.start, enforces SA mTLS, and maps denied to 403."""
    seen_actions = []
    monkeypatch.setattr(
        commands.companion_auth,
        "scoped_write_tx",
        lambda *_a, **kw: kw["callback"](object(), {"actor_id": "usr_1"}),
    )

    def _resolve(_tx, *, action, **_kw):
        seen_actions.append(action)
        return {"actor_id": "usr_1"}

    monkeypatch.setattr(commands.companion_auth, "resolve_companion_actor", _resolve)
    resume_cmd = commands.validate_command_payload({
        "action": "resume",
        "attempt_id": ATTEMPT_ID,
        "attempt_revision": 1,
        "operation_key": OP_KEY,
    })
    user_proof = PrincipalProof(b"a" * 32, "user", "usr_1", "usr_1", "127.0.0.1", True)
    st, payload = commands.dispatch_gateway_command(
        user_proof,
        ENDPOINT_ID,
        resume_cmd,
        enqueue_fn=lambda *_a, **_kw: {"outcome": "denied"},
        epoch_fn=lambda: str(uuid4()),
    )
    assert seen_actions == ["production.execution.start"]
    assert st == 403
    assert payload["error"] == "denied"

    sa_no_mtls = PrincipalProof(b"b" * 32, "service_account", "sa_1", "usr_1", "127.0.0.1", False)
    st_mtls, payload_mtls = commands.dispatch_gateway_command(
        sa_no_mtls,
        ENDPOINT_ID,
        resume_cmd,
        binding_meta={"enabled": True, "revoked_at": None, "require_mtls": True, "max_requests_per_min": 60},
    )
    assert st_mtls == 403
    assert payload_mtls["error"] == "mtls_required"


def test_s3_media_relay_stalled_source_timeout_closes_on_revocation():
    """S3-#9: relay_camera_frames bounds stalled frame_iter and closes on revocation within poll interval."""
    async def _stalled():
        yield b"frame-0"
        await asyncio.sleep(5.0)
        yield b"frame-1"

    checks = [0]

    def _verify():
        checks[0] += 1
        return checks[0] <= 1

    async def _collect():
        out = []
        async for chunk in media_relay.relay_camera_frames(
            frame_iter=_stalled(),
            verify_fn=_verify,
            poll_interval_s=0.05,
        ):
            out.append(chunk)
        return out

    relayed = asyncio.run(asyncio.wait_for(_collect(), timeout=2.0))
    assert relayed == [b"frame-0"]
    assert checks[0] >= 2
