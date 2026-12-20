"""Standalone PrinterAgentBase-compatible Spoolwarden agent for Orca Slicer."""
from __future__ import annotations

import queue
import re
import ssl
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .client import AgentAuthRefused, AgentHttpError, SpoolwardenHttpClient, _seg
from .status_map import clear_stale_state, map_gateway_status, start_at_zero
from .tls import validate_https_origin

AGENT_ID = "spoolwarden"  # unique PrinterAgentBase identifier for Spoolwarden
ERR_OK = 0  # success return code for native Orca agent methods
ERR_UNSUPPORTED_GCODE = -7010  # return code when raw G-code execution is requested
ERR_UNSUPPORTED_CONTROL = -7020  # unsupported motion/heater control or resume requiring a circuit
ERR_APPROVAL_HELD = -7030  # non-zero return code when print start is held for Hub approval
ERR_PERMISSION_DENIED = -7040  # non-zero return code when plugin network permission is denied or needs re-enroll
ERR_CONNECTION_FAILED = -7050  # non-zero return code when TLS or Hub connection fails
ERR_ATTEMPT_UNKNOWN = -7060  # non-zero return code when a print command names no known gateway attempt (nothing sent)
DEFAULT_QUEUE_SIZE = 64  # bounded capacity for off-UI-thread worker queue
HELD_STATES = frozenset({
    "held",
    "approval_required",
    "quarantine_only",
    "quarantined",
    "awaiting_approval",
})  # Hub states and outcomes that must fail closed as ERR_APPROVAL_HELD
STARTED_STATES = frozenset({
    "started",
    "running",
    "printing",
    "created",
})  # Hub states and outcomes confirming print execution started

NO_ATTEMPT_MESSAGE = (
    "The Hub shows no print on this printer that Orca can control. Use the Hub to control it."
)  # refusal text when the status has no attempt this agent may see (RTA-X0083)
OLD_HUB_MESSAGE = (
    "This Hub is too old for Orca to control prints. Update the Hub."
)  # refusal text when the status has no `attempt` key at all, as a 0.8.1 Hub answers (RTA-X0083)
NOT_OBSERVED_MESSAGE = (
    "The Hub has not seen this print running yet. Try again in a moment, or use the Hub."
)  # refusal text when the attempt has no run observation yet (RTA-X0083)
RESUME_ON_HUB_MESSAGE = (
    "Orca cannot resume this print. Resume it on the Hub."
)  # the Hub needs circuit details the agent cannot supply for a resume (RTA-X0026)
ATTEMPT_CHANGED_MESSAGE = (
    "The print on this printer changed since Orca showed it. Refresh and try again."
)  # refusal text when the caller's attempt is no longer the Hub's current one (RTA-X0083)
JOB_UNCONFIRMED_MESSAGE = (
    "This Hub cannot confirm which job is printing. Update the Hub, or send the command without naming a job."
)  # refusal text when a command names a job and the status `attempt` has no job_id to check it (RTA-X0083, D32)

_PLACEHOLDER_PIN_RE = re.compile(r"^[0-9]{8}$")  # 8-digit preset placeholder password pattern to reject
_VALID_TOKEN_RE = re.compile(r"^[!-~]{12,512}$")  # printable ASCII service-account token pattern


def _uuid_text(value: object) -> str | None:
    """`value` as a canonical UUID string, or None when it is not one."""
    if value is None:
        return None
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        return None


def _control_attempt(snapshot: object) -> tuple[tuple[str, int, str] | None, str]:
    """The (attempt_id, attempt_revision, observation_id) a pause, resume or cancel names, read from the endpoint
    status `attempt` block, or (None, plain refusal text). The block is null when no attempt is active or the
    caller may not see its project (RTA-X0083); a Hub whose status has no `attempt` key is too old to name it."""
    if isinstance(snapshot, dict) and "attempt" not in snapshot:
        return None, OLD_HUB_MESSAGE
    block = snapshot.get("attempt") if isinstance(snapshot, dict) else None
    if not isinstance(block, dict):
        return None, NO_ATTEMPT_MESSAGE
    attempt_id = _uuid_text(block.get("attempt_id"))
    revision = block.get("attempt_revision")
    if attempt_id is None or type(revision) is not int or revision < 1:
        return None, NO_ATTEMPT_MESSAGE
    observation_id = _uuid_text(block.get("observation_id"))
    if observation_id is None:
        return None, NOT_OBSERVED_MESSAGE
    return (attempt_id, revision, observation_id), ""


def validate_credential(secret: str) -> str:
    """Reject 8-digit preset placeholder passwords and malformed tokens; return validated token."""
    text = (secret or "").strip()
    if not text or _PLACEHOLDER_PIN_RE.fullmatch(text):
        raise ValueError("8-digit placeholder passwords are forbidden; use a scoped fka_ service-account token")
    if not _VALID_TOKEN_RE.fullmatch(text):
        raise ValueError("invalid service-account credential format")
    return text


def register_agent(registry: dict[str, Any], agent: "SpoolwardenOrcaAgent") -> None:
    """Register the agent under AGENT_ID after checking for ID collisions."""
    if AGENT_ID in registry:
        raise ValueError(f"agent ID collision: {AGENT_ID!r} is already registered")
    registry[AGENT_ID] = agent


@dataclass(frozen=True)
class EndpointBinding:
    """Per-endpoint isolated origin and state container."""

    endpoint_id: str  # canonical Hub gateway endpoint UUID
    origin_url: str  # unique per-endpoint HTTPS URL/origin


class SpoolwardenOrcaAgent:
    """Off-UI-thread, strict-TLS PrinterAgentBase implementation for Orca Slicer."""

    agent_id: str = AGENT_ID  # unique plugin agent identifier

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        ca_file: str | Path | None = None,
        client_cert: str | Path | None = None,
        client_key: str | Path | None = None,
        max_queue_size: int = DEFAULT_QUEUE_SIZE,
    ):
        self.base_origin = validate_https_origin(base_url)
        self._ca_file = ca_file
        self._client_cert = client_cert
        self._client_key = client_key
        self._token = validate_credential(token)
        self._client = SpoolwardenHttpClient(
            self.base_origin,
            self._token,
            ca_file=ca_file,
            client_cert=client_cert,
            client_key=client_key,
        )
        self._lock = threading.RLock()
        self._generation_id: int = 0
        self._active_endpoint_id: str | None = None
        self._detached: bool = False
        self._permission_state: str = "granted"
        self._ui_callback: Callable[[dict], None] | None = None
        self._endpoint_states: dict[str, dict] = {}
        self._ended: dict[str, bool] = {}  # per endpoint: no reading of a print since the last one ended
        self._canceled_uploads: set[str] = set()
        self.last_envelope: dict = clear_stale_state(reason="uninitialized")
        self._queue: queue.Queue[tuple[int, Callable[[], None]] | None] = queue.Queue(maxsize=max_queue_size)
        self._stop_event = threading.Event()
        self._worker = threading.Thread(target=self._worker_loop, name="spoolwarden-orca-worker", daemon=True)
        self._worker.start()

    @property
    def generation_id(self) -> int:
        """Current selection/attach generation counter."""
        with self._lock:
            return self._generation_id

    @property
    def permission_state(self) -> str:
        """Current plugin network permission state ('granted', 'denied', or 'reinstall_required')."""
        with self._lock:
            return self._permission_state

    def endpoint_origin(self, endpoint_id: str) -> str:
        """Return a unique per-endpoint HTTPS origin/URL so two endpoints never share identity."""
        clean_id = (endpoint_id or "").strip()
        if not clean_id or "/" in clean_id or ".." in clean_id:
            raise ValueError("invalid endpoint_id")
        return f"{self.base_origin}/api/production/v1/gateway/endpoints/{clean_id}"

    def bind_endpoint(self, endpoint_id: str) -> EndpointBinding:
        """Create an isolated EndpointBinding for a specific endpoint ID."""
        return EndpointBinding(endpoint_id=endpoint_id, origin_url=self.endpoint_origin(endpoint_id))

    def select_endpoint(self, endpoint_id: str, callback: Callable[[dict], None] | None = None) -> int:
        """Switch active endpoint, bump generation_id, and clear stale state before new updates."""
        with self._lock:
            self._generation_id += 1
            self._detached = False
            self._active_endpoint_id = endpoint_id
            self._ui_callback = callback
            self.last_envelope = clear_stale_state(reason="endpoint_switched")
            return self._generation_id

    def detach(self) -> int:
        """Detach UI callbacks, bump generation_id, and clear stale printer state."""
        with self._lock:
            self._generation_id += 1
            self._detached = True
            self._active_endpoint_id = None
            self._ui_callback = None
            self.last_envelope = clear_stale_state(reason="detached")
            return self._generation_id

    def shutdown(self) -> None:
        """Detach and stop the background worker thread cleanly."""
        self.detach()
        self._stop_event.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        self._worker.join(timeout=2.0)

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            item = self._queue.get()
            if item is None:
                self._queue.task_done()
                break
            gen, task = item
            try:
                if gen == self.generation_id:
                    task()
            except Exception:   # noqa: BLE001 - one failed job must not end the worker and every later refresh (RTA-X0267)
                with self._lock:
                    self.last_envelope = clear_stale_state(reason="agent_error")
            finally:
                self._queue.task_done()

    def _enqueue(self, fn: Callable[[], None]) -> bool:
        """Queue work off the UI thread; returns False if the bounded queue is full."""
        gen = self.generation_id
        try:
            self._queue.put_nowait((gen, fn))
            return True
        except queue.Full:
            return False

    def _deliver_ui(self, expected_gen: int, endpoint_id: str, envelope: dict) -> None:
        with self._lock:
            if expected_gen != self._generation_id or self._detached or self._active_endpoint_id != endpoint_id:
                return
            envelope, self._ended[endpoint_id] = start_at_zero(envelope, self._ended.get(endpoint_id, False))
            self._endpoint_states[endpoint_id] = envelope
            self.last_envelope = envelope
            cb = self._ui_callback
        if cb is not None:
            cb(envelope)

    def refresh_status_async(self, endpoint_id: str) -> bool:
        """Queue an off-UI-thread status refresh for endpoint_id."""
        with self._lock:
            if self._permission_state != "granted" or self._client is None:
                self.last_envelope = clear_stale_state(reason=self._permission_state)
                return False
            expected_gen = self._generation_id
            http_client = self._client

        def _job() -> None:
            try:
                snap = http_client.get_status(endpoint_id)
                env = map_gateway_status(snap)
            except ValueError:   # not a usable endpoint id: nothing was sent (RTA-X0267)
                env = clear_stale_state(reason="invalid_endpoint")
            except AgentAuthRefused:
                # The Hub refused this read for this endpoint (RTA-X0176). It does not lock the agent: the status
                # route still answers 401 to agent tokens that submit accepts (X0011), and 403 can be one printer.
                env = clear_stale_state(reason="credential_refused")
            except PermissionError:
                self.on_permission_denied()
                return
            except AgentHttpError as exc:
                # 401/403: the Hub was reached and refused this token (RTA-X0011), not a network fault
                env = clear_stale_state(reason="credential_refused" if exc.status in (401, 403) else "connection_error")
            except (OSError, ssl.SSLError):
                env = clear_stale_state(reason="connection_error")
            self._deliver_ui(expected_gen, endpoint_id, env)

        return self._enqueue(_job)

    def handle_status_snapshot(self, expected_gen: int, endpoint_id: str, snapshot: dict) -> None:
        """Apply a received status snapshot only if generation_id and active endpoint still match."""
        self._deliver_ui(expected_gen, endpoint_id, map_gateway_status(snapshot))

    def verify_job(self, job_spec: dict | None = None, callback: Callable[[int, str], None] | None = None) -> int:
        """No-op readiness probe: never creates Hub artifacts or jobs, and tolerates callback=None."""
        with self._lock:
            if self._permission_state != "granted":
                rc, msg = ERR_PERMISSION_DENIED, self._permission_state
            elif not self._active_endpoint_id:
                rc, msg = ERR_CONNECTION_FAILED, "no_endpoint_selected"
            else:
                rc, msg = ERR_OK, "ready"
        if callback is not None:
            callback(rc, msg)
        return rc

    def start_print(
        self,
        endpoint_id: str,
        payload: dict,
        *,
        idempotency_key: str | None = None,
    ) -> tuple[int, dict]:
        """Submit/start a job; fails closed with ERR_APPROVAL_HELD on any non-started or held outcome."""
        with self._lock:
            if self._permission_state != "granted" or self._client is None:
                return ERR_PERMISSION_DENIED, {"error": self._permission_state}
            http_client = self._client
        key = idempotency_key or str(uuid.uuid4())
        body = {**payload, "idempotency_key": key}
        try:
            res = http_client.submit_job(endpoint_id, body)
        except ValueError as exc:   # not a usable endpoint id: refused before any request (RTA-X0267)
            return ERR_CONNECTION_FAILED, {"error": "invalid_endpoint", "message": str(exc)}
        except AgentAuthRefused as exc:   # refused for this print only; the agent stays usable (RTA-X0176)
            return ERR_CONNECTION_FAILED, {"error": str(exc)}
        except PermissionError:
            self.on_permission_denied()
            return ERR_PERMISSION_DENIED, {"error": "permission_denied"}
        except AgentHttpError as exc:
            if exc.code.lower() in HELD_STATES:
                return ERR_APPROVAL_HELD, {"error": exc.code, "message": exc.message}
            return ERR_CONNECTION_FAILED, {"error": str(exc)}
        except (OSError, ssl.SSLError) as exc:
            return ERR_CONNECTION_FAILED, {"error": str(exc)}

        state = str(res.get("state") or "").strip().lower()
        outcome = str(res.get("outcome") or "").strip().lower()
        if (
            res.get("quarantine_only") is True
            or res.get("approval_required") is True
            or state in HELD_STATES
            or outcome in HELD_STATES
            or (state not in STARTED_STATES and outcome not in STARTED_STATES)
        ):
            return ERR_APPROVAL_HELD, res
        return ERR_OK, res

    def cancel_upload(self, upload_id: str) -> dict:
        """Cancel a local/staging upload without issuing any physical printer cancel command."""
        self._canceled_uploads.add(upload_id)
        return {"upload_id": upload_id, "canceled": True, "printer_canceled": False}

    def pause_print(self, endpoint_id: str, *, attempt_id: str | None = None, attempt_revision: int | None = None,
                    job_id: str | None = None) -> tuple[int, dict]:
        """Pause the print the Hub's status shows on this endpoint (see _control_print)."""
        return self._control_print(endpoint_id, "pause", attempt_id, attempt_revision, job_id)

    def resume_print(self, endpoint_id: str, *, attempt_id: str | None = None, attempt_revision: int | None = None,
                     job_id: str | None = None) -> tuple[int, dict]:
        """Resume the paused print the Hub's status shows; resume confirms the intervention (see _control_print)."""
        return self._control_print(endpoint_id, "resume", attempt_id, attempt_revision, job_id)

    def cancel_print(self, endpoint_id: str, *, attempt_id: str | None = None, attempt_revision: int | None = None,
                     job_id: str | None = None) -> tuple[int, dict]:
        """Explicitly request physical print cancellation via the typed Hub command endpoint (see _control_print)."""
        return self._control_print(endpoint_id, "cancel", attempt_id, attempt_revision, job_id)

    def _control_print(self, endpoint_id: str, action: str, attempt_id: str | None, attempt_revision: int | None,
                       job_id: str | None) -> tuple[int, dict]:
        """Send pause, resume or cancel for the attempt the endpoint status shows, read right before the send: its
        attempt id, current revision and run observation id (RTA-X0083). A job id is not an attempt id; with no
        attempt in the status, or no observation yet, the command is refused here and nothing is sent. A caller that
        names an attempt (and revision), or a job, gets a refusal when the Hub's current attempt is a different one
        (D29); a revision without its attempt id is refused too. The job is checked against the block's `job_id`;
        when the Hub does not serve it (0.8.2) or serves null, a command that names a job is refused (D32). A command
        that names nothing acts on the current attempt. A Hub 409 (the print changed after the read) is a refusal.
        A 422 circuit_required on resume directs the user to the Hub. Older Hubs may accept the same request."""
        with self._lock:
            if self._permission_state != "granted" or self._client is None:
                return ERR_PERMISSION_DENIED, {"error": self._permission_state}
            http_client = self._client
        try:
            _seg(endpoint_id)
        except ValueError as exc:   # not a usable endpoint id: refused before any request (RTA-X0267)
            return ERR_CONNECTION_FAILED, {"error": "invalid_endpoint", "message": str(exc)}
        try:
            snapshot = http_client.get_status(endpoint_id)
        except AgentAuthRefused as exc:   # refused for this command only; the agent stays usable (RTA-X0176)
            return ERR_PERMISSION_DENIED, {"error": exc.code, "message": exc.message}
        except ValueError as exc:   # the status answer was not JSON
            return ERR_CONNECTION_FAILED, {"error": "bad_response", "message": str(exc)}
        except (OSError, ssl.SSLError, AgentHttpError) as exc:
            return ERR_CONNECTION_FAILED, {"error": str(exc)}
        ids, refusal = _control_attempt(snapshot)
        if ids is None:
            return ERR_ATTEMPT_UNKNOWN, {"error": "attempt_unknown", "job_id": job_id, "message": refusal}
        shown_job = _uuid_text(snapshot["attempt"].get("job_id"))   # None: this Hub does not name the job
        if ((attempt_id is not None and _uuid_text(attempt_id) != ids[0])
                or (attempt_revision is not None and (attempt_id is None or attempt_revision != ids[1]))):
            return ERR_ATTEMPT_UNKNOWN, {"error": "attempt_unknown", "job_id": job_id,
                                         "message": ATTEMPT_CHANGED_MESSAGE}
        if job_id is not None and shown_job is None:   # D32: the job cannot be confirmed, so it is not acted on
            return ERR_ATTEMPT_UNKNOWN, {"error": "attempt_unknown", "job_id": job_id,
                                         "message": JOB_UNCONFIRMED_MESSAGE}
        if job_id is not None and _uuid_text(job_id) != shown_job:
            return ERR_ATTEMPT_UNKNOWN, {"error": "attempt_unknown", "job_id": job_id,
                                         "message": ATTEMPT_CHANGED_MESSAGE}
        try:
            res = http_client.send_command(endpoint_id, action, attempt_id=ids[0], attempt_revision=ids[1],
                                           observation_id=ids[2],
                                           confirm_intervention=True if action == "resume" else None)
            return ERR_OK, res
        except ValueError as exc:   # not a gateway attempt id / revision / observation: refused before any request
            return ERR_ATTEMPT_UNKNOWN, {"error": "attempt_unknown", "job_id": job_id, "message": str(exc)}
        except AgentAuthRefused as exc:   # refused for this command only; the agent stays usable (RTA-X0176, X0267)
            return ERR_PERMISSION_DENIED, {"error": exc.code, "message": exc.message}
        except AgentHttpError as exc:
            if action == "resume" and exc.status == 422 and exc.code == "circuit_required":
                return ERR_UNSUPPORTED_CONTROL, {"error": exc.code, "message": RESUME_ON_HUB_MESSAGE}
            if exc.status == 409:   # the attempt or its revision moved on between the status read and the send
                return ERR_ATTEMPT_UNKNOWN, {"error": "attempt_unknown", "job_id": job_id,
                                             "message": ATTEMPT_CHANGED_MESSAGE}
            return ERR_CONNECTION_FAILED, {"error": str(exc)}
        except (OSError, ssl.SSLError) as exc:
            return ERR_CONNECTION_FAILED, {"error": str(exc)}

    # --- Raw G-code / motion / heating overrides (AT-062) ---------------------------------------

    def send_gcode(self, command: str) -> int:
        """Deny raw G-code execution at the agent boundary."""
        return ERR_UNSUPPORTED_GCODE

    def move_axis(self, axis: str, distance: float, feedrate: float = 0.0) -> int:
        """Deny raw axis motion commands at the agent boundary."""
        return ERR_UNSUPPORTED_CONTROL

    def set_nozzle_temp(self, temp_c: float) -> int:
        """Deny raw nozzle heater commands at the agent boundary."""
        return ERR_UNSUPPORTED_CONTROL

    def set_bed_temp(self, temp_c: float) -> int:
        """Deny raw bed heater commands at the agent boundary."""
        return ERR_UNSUPPORTED_CONTROL

    def set_fan_speed(self, percent: int) -> int:
        """Deny raw fan commands at the agent boundary."""
        return ERR_UNSUPPORTED_CONTROL

    # --- Permission denial & reinstall state machine (AT-061) -----------------------------------

    def on_permission_denied(self, reason: str = "permission_denied") -> None:
        """Handle OS/plugin network permission denial, or the Hub refusing the token (`reason` credential_refused),
        cleanly without fallback or deadlock; re_enroll() leaves it."""
        with self._lock:
            self._generation_id += 1
            self._permission_state = "denied"
            self.last_envelope = clear_stale_state(reason=reason)

    def on_reinstall(self) -> None:
        """Handle plugin reinstall by clearing credential and requiring explicit re-enrollment."""
        with self._lock:
            self._generation_id += 1
            self._permission_state = "reinstall_required"
            self._token = ""
            self._client = None
            self._active_endpoint_id = None
            self._ui_callback = None
            self.last_envelope = clear_stale_state(reason="reinstall_required")

    def re_enroll(self, new_token: str) -> None:
        """Explicitly re-enroll with a validated service-account token after denial or reinstall."""
        validated = validate_credential(new_token)
        with self._lock:
            self._token = validated
            self._client = SpoolwardenHttpClient(
                self.base_origin,
                validated,
                ca_file=self._ca_file,
                client_cert=self._client_cert,
                client_key=self._client_key,
            )
            self._permission_state = "granted"
            self._generation_id += 1
