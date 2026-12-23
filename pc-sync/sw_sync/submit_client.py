"""HTTPS client for companion job submissions with strict CA + optional fingerprint pinning.

Uses the dedicated submit service-account credential (`submit_token.bin`) and never reads
preset sync tokens. Supports strict CA verification (`CERT_REQUIRED` + `check_hostname=True`),
optional leaf-certificate SHA-256 pinning, and optional mTLS client certificates.
"""
from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import os
import re
import ssl
import urllib.parse
import uuid
from pathlib import Path
from typing import Callable

from . import __version__, client, submit_store
from .store import win_long_path

DEFAULT_CHUNK_BYTES = 1024 * 1024  # 1 MiB chunk size for resumable artifact uploads
SUBMIT_CLIENT_HEADER = f"spoolwarden-submit/{__version__}"  # client identifier header for Hub audit logs
VALID_TLS_MODES = ("strict_ca", "pinned", "strict_ca_pinned")  # supported TLS verification modes
ADMISSION_SCHEMA_VERSION = 2  # Hub production admission payload schema version
DEFAULT_PLATES = ({"plate_index": 1, "copies": 1},)  # default single-plate admission spec
UPLOAD_ID = re.compile(r"[A-Za-z0-9_-]+")  # an upload id goes into the request path: nothing else is taken
UPLOAD_QUOTA_MSG = ("The Hub has no room for this upload now; wait and try again. Room is held by uploads still running "
                    "or left unfinished (at most four per user, freed after 24 hours) and by stored files, which count "
                    "against the user's and the project's space and the Hub's disk.")  # Words for 429 upload_quota.
TRUSTED_SECONDS = 23 * 3600.0  # this long after its create the Hub still knows a stored upload (it keeps it 24 h)
REFUSAL_WORDS = {  # PC Sync's words, by code, for a refusal the Hub sends without any.
    "invalid_declaration": "The Hub does not take this file: only .gcode and .3mf files with a plain name, up to the "
                           "Hub's size limit.",
    "artifact_rejected": "The Hub checked the file and rejected its content.",
    "inspection_busy": "The Hub is busy checking other files.",
    "inspection_in_progress": "The Hub is still checking this file.",
    "inspection_unavailable": "The Hub could not check the file just now.",
    "storage_unavailable": "The Hub's storage is not available just now.",
    "unavailable": "The Hub is not available for this just now.",
    "submission_reconciliation_required": "The Hub does not take this submission now: it does not know the printer or "
                                          "pool, is not taking submissions, or holds it for a person to decide.",
    "offset_conflict": "The Hub holds another part of this upload than expected.",
    "upload_closed": "The Hub has closed this upload.",
    "upload_incomplete": "The Hub does not have the whole file yet.",
    "not_found": "The Hub does not know it.",
    "forbidden": "This sign-in is not allowed to do that.",
    "denied": "This sign-in is not allowed to do that.",
    "invalid_request": "The Hub does not take this request.",
    "request_too_large": "The request is too large for the Hub.",
}
NO_WORDS = "The Hub gave no reason."  # for a code that has no words above


class ReconciliationRequired(client.ApiError):
    """Raised on HTTP 409 submission_reconciliation_required so callers hold without re-minting."""

    def __init__(self, status: int, code: str, message: str, reconciliation_id: str | None = None):
        super().__init__(status, code, message)
        self.reconciliation_id = reconciliation_id


class _UploadGone(Exception):
    """A remembered upload that the Hub no longer takes."""


def _stamp(path: Path) -> tuple[int, int] | None:
    """Size and write time of a file, or None when it cannot be asked."""
    try:
        st = win_long_path(path).stat()
    except OSError:
        return None
    return st.st_size, st.st_mtime_ns


class _TlsConnection(http.client.HTTPSConnection):
    """HTTPSConnection enforcing strict CA verification and/or leaf fingerprint pinning before any send."""

    def __init__(
        self,
        addr: str,
        port: int,
        *,
        server_hostname: str,
        ssl_context: ssl.SSLContext,
        expected_fp: str | None,
        timeout: float,
    ):
        super().__init__(addr, port, timeout=timeout, context=ssl_context)
        self._server_hostname = server_hostname
        self._expected_fp = expected_fp

    def connect(self) -> None:
        raw = http.client.socket.create_connection((self.host, self.port), self.timeout, self.source_address)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self._server_hostname)
        except BaseException:
            raw.close()
            raise
        if self._expected_fp:
            actual = client.leaf_fingerprint(self.sock)
            if actual != self._expected_fp:
                self.sock.close()
                self.sock = None
                raise client._Mismatch(actual)


def build_ssl_context(
    *,
    tls_mode: str = "strict_ca",
    ca_cert: str | Path | None = None,
    client_cert: str | Path | None = None,
    client_key: str | Path | None = None,
) -> ssl.SSLContext:
    """Construct an SSLContext for companion submission according to tls_mode."""
    if tls_mode not in VALID_TLS_MODES:
        raise ValueError(f"unsupported tls_mode {tls_mode!r}")
    if tls_mode == "pinned":
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    else:
        cafile = str(win_long_path(ca_cert)) if ca_cert else None
        ctx = ssl.create_default_context(cafile=cafile)
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    if client_cert:
        ctx.load_cert_chain(certfile=str(win_long_path(client_cert)),
                            keyfile=str(win_long_path(client_key)) if client_key else None)
    return ctx


class SubmitClient:
    """Authenticated HTTPS client for `/api/production/v1/` companion job submissions."""

    def __init__(
        self,
        cfg: dict,
        token: str,
        *,
        timeout: float = 60,
        log: Callable[[str], None] | None = None,
    ):
        self.host = str(cfg["host"])
        self.port = int(cfg.get("port") or client.DEFAULT_PORT)
        self.ips = [ip for ip in (cfg.get("ips") or []) if ip]
        self.tls_mode = str(cfg.get("tls_mode") or ("pinned" if cfg.get("fp") and not cfg.get("ca_cert") else "strict_ca"))
        self.fp = str(cfg["fp"]).lower() if cfg.get("fp") else None
        if self.tls_mode in ("pinned", "strict_ca_pinned") and not self.fp:
            raise ValueError("certificate fingerprint 'fp' is required for pinned TLS mode")
        if not token or not client._TOKEN.match(token):
            raise ValueError("invalid submit token; run 'spoolwarden-sync submit-enroll'")
        self._token = token
        self.timeout = timeout
        self._log = log
        self._good: str | None = None
        self._ssl_ctx = build_ssl_context(
            tls_mode=self.tls_mode,
            ca_cert=cfg.get("ca_cert"),
            client_cert=cfg.get("client_cert"),
            client_key=cfg.get("client_key"),
        )

    def __repr__(self) -> str:
        return f"SubmitClient({self.host}:{self.port}, tls_mode={self.tls_mode})"

    def _addresses(self) -> list[str]:
        addrs: list[str] = []
        for candidate in [self._good, self.host, *self.ips]:
            if candidate and candidate not in addrs:
                addrs.append(candidate)
        return addrs

    def _request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        *,
        ctype: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict:
        mismatch, offline = None, []
        for addr in self._addresses():
            conn = _TlsConnection(
                addr,
                self.port,
                server_hostname=self.host,
                ssl_context=self._ssl_ctx,
                expected_fp=self.fp if self.tls_mode in ("pinned", "strict_ca_pinned") else None,
                timeout=self.timeout,
            )
            try:
                conn.connect()
            except client._Mismatch as exc:
                mismatch = mismatch or exc.actual
                conn.close()
                continue
            except (OSError, ssl.SSLError) as exc:
                offline.append(f"{addr}: {client._broken(exc, False)}")
                conn.close()
                continue

            headers = {
                "Accept": "application/json",
                "Connection": "close",
                "X-Spoolwarden-Client": SUBMIT_CLIENT_HEADER,
                "Authorization": f"Bearer {self._token}",
            }
            if ctype:
                headers["Content-Type"] = ctype
            if extra_headers:
                headers.update(extra_headers)
            try:
                conn.request(method, path, body=body, headers=headers)
                resp = conn.getresponse()
                data = resp.read()
                status = resp.status
            except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
                raise client.Offline(f"{addr}:{self.port}: {client._broken(exc, True)}") from None
            finally:
                conn.close()

            self._good = addr
            return self._parse_response(status, data)

        if mismatch:
            raise client.CertChanged(self.fp or "", mismatch)
        raise client.Offline(f"could not reach the Hub ({'; '.join(offline) or 'no address'})")

    @staticmethod
    def _parse_response(status: int, data: bytes) -> dict:
        if status >= 400:
            code, message, rec_id = f"http_{status}", "", None
            try:
                parsed = json.loads(data)
                if isinstance(parsed, dict):
                    code = str(parsed.get("code") or parsed.get("error") or code)
                    message = str(parsed.get("message") or "")
                    rec_id = parsed.get("reconciliation_id")
            except ValueError:
                pass
            if not message:
                message = (UPLOAD_QUOTA_MSG if status == 429 and code == "upload_quota"
                           else REFUSAL_WORDS.get(code, NO_WORDS))
            if status == 409 and code == "submission_reconciliation_required":
                raise ReconciliationRequired(status, code, message, reconciliation_id=rec_id)
            raise client.ApiError(status, code, message)
        try:
            parsed = json.loads(data) if data else {}
        except ValueError:
            raise client.ApiError(status, "bad_response", "Hub response is not valid JSON") from None
        if not isinstance(parsed, dict):
            raise client.ApiError(status, "bad_response", "Hub response must be a JSON object")
        return parsed

    def create_upload(self, *, size: int, sha256: str, filename: str, project: str = "") -> dict:
        """Initiate a resumable artifact upload via POST /api/production/v1/uploads."""
        payload: dict[str, object] = {"size": size, "sha256": sha256.lower(), "filename": filename}
        if project:
            payload["project"] = project
        return self._request(
            "POST",
            "/api/production/v1/uploads",
            json.dumps(payload).encode("utf-8"),
            ctype="application/json",
        )

    def upload_chunk(self, upload_id: str, offset: int, data: bytes) -> dict:
        """Upload a single byte range via PUT /api/production/v1/uploads/{id}/chunks."""
        return self._request(
            "PUT",
            f"/api/production/v1/uploads/{upload_id}/chunks",
            data,
            ctype="application/octet-stream",
            extra_headers={"Upload-Offset": str(offset), "Content-Length": str(len(data))},
        )

    def finalize_upload(self, upload_id: str) -> dict:
        """Finalize an uploaded artifact via POST /api/production/v1/uploads/{id}/finalize."""
        return self._request(
            "POST",
            f"/api/production/v1/uploads/{upload_id}/finalize",
            b"{}",
            ctype="application/json",
        )

    def account_key(self) -> str:
        """Which Hub and sign-in a remembered upload belongs to (a digest: the token is not kept)."""
        return hashlib.sha256(f"{self.host}:{self.port}:{self._token}".encode("utf-8")).hexdigest()[:16]

    def cancel_upload(self, upload_id: str) -> None:
        """Free an unfinished upload's place; one the Hub no longer holds open is left as it is."""
        try:
            self._request("POST", f"/api/production/v1/uploads/{upload_id}/finalize", b'{"cancel": true}',
                          ctype="application/json")
        except client.ApiError as exc:
            if exc.status != 404 and exc.code != "upload_closed":
                raise

    def discard_upload(self, dirs: submit_store.SubmitDirs, entry: dict) -> None:
        """Cancel a remembered upload that is not finished, then forget it. One of another account is only forgotten."""
        upload_id = str(entry.get("upload_id") or "")
        if not entry.get("artifact_id") and entry.get("account") == self.account_key() and UPLOAD_ID.fullmatch(upload_id):
            try:
                self.cancel_upload(upload_id)
            except client.ApiError as exc:
                if exc.status not in (400, 422):  # an id the Hub cannot take: there is nothing to cancel
                    raise
        submit_store.drop_upload(dirs, entry.get("account"), entry.get("sha256"), entry.get("project"))

    def upload_file(
        self,
        path: Path,
        *,
        sha256: str | None = None,
        project: str = "",
        chunk_size: int = DEFAULT_CHUNK_BYTES,
        remember: submit_store.SubmitDirs | None = None,
    ) -> dict:
        """Create, stream chunks for, and finalize an artifact upload.

        With `remember`, a content has at most one upload at the Hub for this pairing and project, whatever file holds
        it: a try that stopped is taken up again with the same upload, and a stored one is not sent again. What is
        about to be made is written down first; when that cannot be written, nothing is sent."""
        file_path = Path(path)
        size = win_long_path(file_path).stat().st_size
        if sha256 is None:
            digest = hashlib.sha256()
            with open(win_long_path(file_path), "rb") as fh:
                while block := fh.read(chunk_size):
                    digest.update(block)
            sha256 = digest.hexdigest()

        entry = {"account": self.account_key(), "sha256": sha256, "project": project, "upload_id": "", "offset": 0,
                 "artifact_id": "", "made": submit_store.wall(), "asked": submit_store.wall()}  # the row kept for it
        if remember is not None:
            old = submit_store.find_upload(remember, entry["account"], sha256, project)
            if old is not None:
                done = self._take_up(file_path, size, old, chunk_size, remember)
                if done is not None:
                    return done
            submit_store.put_upload(remember, entry)

        created = self.create_upload(size=size, sha256=sha256, filename=file_path.name, project=project)
        upload_id = str(created.get("upload_id") or created.get("id") or "")
        if not upload_id:
            raise client.ApiError(200, "bad_response", "missing upload_id in upload response")
        if not UPLOAD_ID.fullmatch(upload_id):
            raise client.ApiError(200, "bad_response", "the Hub sent an upload id that cannot be used "
                                                       "(only letters, digits, - and _ are taken)")
        offset = created.get("offset", 0)
        if type(offset) is not int or not 0 <= offset <= size:
            raise client.ApiError(200, "bad_response", "the Hub sent an upload position that cannot be used")
        entry.update(upload_id=upload_id, offset=offset)
        if remember is not None:
            try:
                submit_store.put_upload(remember, entry)
            except OSError:  # it cannot be taken up again, so it is cancelled while its id is in hand
                with contextlib.suppress(client.Offline, client.ApiError, client.CertChanged):
                    self.cancel_upload(upload_id)
                raise
        return self._send_upload(file_path, size, entry, chunk_size, remember, resumed=False)

    def _take_up(self, file_path: Path, size: int, old: dict, chunk_size: int,
                 remember: submit_store.SubmitDirs) -> dict | None:
        """Go on with a remembered upload; None when a new one is needed (the old row is then replaced)."""
        upload_id, offset, artifact_id = str(old.get("upload_id") or ""), old.get("offset"), old.get("artifact_id")
        submit_store.put_upload(remember, old)  # a row that cannot be written: nothing is asked or sent
        if artifact_id:
            made = old.get("made")
            if not isinstance(artifact_id, str) or not UPLOAD_ID.fullmatch(upload_id):
                return None
            try:  # a finished upload answers again with its artifact, for as long as the Hub keeps it
                return {"artifact_id": client.hub_text(self.finalize_upload(upload_id).get("artifact_id") or "")
                        or artifact_id}
            except client.ApiError as exc:
                if exc.status != 404 and exc.code != "upload_closed":
                    raise
            young = isinstance(made, (int, float)) and submit_store.wall() - made < TRUSTED_SECONDS
            return None if young else {"artifact_id": artifact_id}  # later the Hub no longer says either way
        if not (UPLOAD_ID.fullmatch(upload_id) and type(offset) is int and 0 <= offset <= size):
            return None
        try:
            return self._send_upload(file_path, size, dict(old), chunk_size, remember, resumed=True)
        except _UploadGone:
            return None

    def _send_upload(self, file_path: Path, size: int, entry: dict, chunk_size: int,
                     remember: submit_store.SubmitDirs | None, *, resumed: bool) -> dict:
        """Send what the Hub does not have yet and finalize. _UploadGone: a taken-up upload cannot be used any more."""
        upload_id, offset = entry["upload_id"], entry["offset"]
        skip = resumed  # the reply to the last chunk may be what was lost: the Hub then holds one chunk more
        before = _stamp(file_path)
        try:
            with open(win_long_path(file_path), "rb") as fh:
                fh.seek(offset)
                while offset < size and (chunk := fh.read(chunk_size)):
                    try:
                        self.upload_chunk(upload_id, offset, chunk)
                    except client.ApiError as exc:
                        if not (skip and exc.code == "offset_conflict"):
                            raise
                    skip = False
                    offset += len(chunk)
                    if remember is not None:
                        submit_store.put_upload(remember, {**entry, "offset": offset})
            done = self.finalize_upload(upload_id)
        except client.ApiError as exc:
            lost = exc.status == 404 or exc.code == "upload_closed"
            unusable = resumed and exc.code in ("offset_conflict", "upload_incomplete")
            refused = exc.status in (400, 413, 422)
            if remember is not None and (lost or unusable or refused):
                self.discard_upload(remember, entry)
            elif remember is not None and (before is None or before[0] != size or _stamp(file_path) != before):
                with contextlib.suppress(client.Offline, client.ApiError, client.CertChanged):
                    self.discard_upload(remember, entry)  # written over during its upload: no file asks for it
            if resumed and (lost or unusable):
                raise _UploadGone from None
            raise
        artifact_id = client.hub_text(done.get("artifact_id") or "")
        if remember is not None and artifact_id:
            submit_store.put_upload(remember, {**entry, "offset": offset, "artifact_id": artifact_id})
        return done

    def create_admission_context(
        self,
        artifact_id: str,
        *,
        project_id: str = "",
        pool_id: str | None = None,
        printer_id: str | None = None,
        plates: list[dict[str, object]] | None = None,
        schema_version: int = ADMISSION_SCHEMA_VERSION,
        idempotency_key: str = "",
    ) -> dict:
        """Mint an epoch-bound admission context via POST /api/production/v1/admission-contexts."""
        plate_list = [dict(p) for p in plates] if plates else [dict(p) for p in DEFAULT_PLATES]
        payload: dict[str, object] = {
            "schema_version": int(schema_version),
            "artifact_id": artifact_id,
            "plates": plate_list,
        }
        if project_id:
            payload["project_id"] = project_id
        if pool_id:
            payload["pool_id"] = pool_id
        elif printer_id:
            payload["printer_id"] = printer_id
        if idempotency_key:
            payload["idempotency_key"] = idempotency_key
        return self._request(
            "POST",
            "/api/production/v1/admission-contexts",
            json.dumps(payload).encode("utf-8"),
            ctype="application/json",
        )

    def submit_job(
        self,
        *,
        artifact_id: str,
        admission_context_id: str,
        admission_epoch: str,
        idempotency_key: str,
        project_id: str = "",
        pool_id: str | None = None,
        printer_id: str | None = None,
        plates: list[dict[str, object]] | None = None,
        schema_version: int = ADMISSION_SCHEMA_VERSION,
    ) -> dict:
        """Submit a context-bound job order via POST /api/production/v1/jobs."""
        plate_list = [dict(p) for p in plates] if plates else [dict(p) for p in DEFAULT_PLATES]
        payload: dict[str, object] = {
            "schema_version": int(schema_version),
            "artifact_id": artifact_id,
            "plates": plate_list,
            "admission_context_id": admission_context_id,
            "admission_epoch": admission_epoch,
            "idempotency_key": idempotency_key,
        }
        if project_id:
            payload["project_id"] = project_id
        if pool_id:
            payload["pool_id"] = pool_id
        elif printer_id:
            payload["printer_id"] = printer_id
        return self._request(
            "POST",
            "/api/production/v1/jobs",
            json.dumps(payload).encode("utf-8"),
            ctype="application/json",
        )

    def get_submission_reconciliation(self, *, key: str | None = None, project: str | None = None) -> dict:
        """Query reconciliation status via GET /api/production/v1/submission-reconciliation."""
        params: dict[str, str] = {}
        if key:
            params["key"] = key
        if project:
            params["project"] = project
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        return self._request("GET", f"/api/production/v1/submission-reconciliation{query}")
