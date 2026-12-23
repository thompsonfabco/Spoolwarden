"""ReadHandle and WriteHandle context managers opening exactly one ctx.begin_* per transaction."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Literal, Protocol

from .errors import PermissionDenied, StoreUnavailable, translate_db_error
from .tx import Tx
from .types import (
    Consistency,
    DeviceKind,
    PublicPolicyRow,
    ServiceAccountAuthRow,
    UserRow,
)

_VALID_CONSISTENCY = ("fresh", "lagging")


class _Connector(Protocol):
    @contextmanager
    def connection(self) -> Iterator[Any]: ...


def _check_consistency(consistency: Consistency) -> None:
    if consistency not in _VALID_CONSISTENCY:
        raise ValueError(f"invalid consistency {consistency!r}; expected 'fresh' or 'lagging'")


def _require_bytes(value: bytes, name: str) -> bytes:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    raise ValueError(f"{name} must be bytes")


def _build_user_row(row: tuple[Any, ...]) -> UserRow:
    return UserRow(
        session_id=str(row[0]),
        user_id=str(row[1]),
        username=str(row[2]),
        source=row[3],
        role_id=str(row[4]),
        role_admin_class=bool(row[5]),
        kind=row[6],
        client_type=str(row[7]),
        auth_method=row[8],
        amr=tuple(str(v) for v in (row[9] or ())),
        aal=int(row[10]),
        phishing_resistant=bool(row[11]),
        auth_time=row[12],
        expires_at=row[13],
        abs_expires_at=row[14],
        has_second_factor=bool(row[15]),
        sealed=bool(row[16]),
        restrictions=tuple(str(v) for v in (row[17] or ())),
        policy_version=int(row[18]),
    )


class ReadHandle:
    """Read-only database handle; both 'fresh' and 'lagging' target the primary for now."""

    def __init__(self, connector: _Connector, *, process: str) -> None:
        self._connector = connector
        self._process = process

    @contextmanager
    def _open_read_tx(self, *, consistency: Consistency = "fresh") -> Iterator[tuple[Any, Any]]:
        _check_consistency(consistency)
        try:
            with self._connector.connection() as conn:
                with conn.cursor() as cur:
                    try:
                        yield conn, cur
                    finally:
                        try:
                            conn.rollback()
                        except Exception:
                            pass
        except Exception as exc:
            translated = translate_db_error(exc)
            if translated is not None and translated is not exc:
                raise translated from exc
            raise

    @contextmanager
    def plain(self) -> Iterator[Tx]:
        """A read transaction with no context, for tables whose grant alone decides (access="direct")."""
        with self._open_read_tx() as (_conn, cur):
            yield Tx(cur, read_only=True, context_kind="none")

    def production_drain_clear(self) -> bool:
        """With no production schema there can be no production work. Otherwise require the owner verdict."""
        with self._open_read_tx(consistency="fresh") as (_conn, cur):
            cur.execute("SELECT pg_catalog.to_regnamespace('production') IS NOT NULL")
            row = cur.fetchone()
            if row is None:
                raise StoreUnavailable("cannot inspect the production schema", reason="schema_unknown")
            if row[0] is False:
                return True
            cur.execute("SELECT ctx.production_drain_clear()")
            verdict = cur.fetchone()
            return verdict is not None and verdict[0] is True

    def public_policy(self) -> PublicPolicyRow:
        """Query ctx.public_policy() without a user context (pre-sign-in gate)."""
        with self._open_read_tx(consistency="fresh") as (_conn, cur):
            cur.execute(
                "SELECT version, toggles_on, admins_local_only, active_admin_exists "
                "FROM ctx.public_policy()"
            )
            row = cur.fetchone()
            if row is None:
                raise StoreUnavailable("ctx.public_policy() returned no policy row", reason="policy_missing")
            return PublicPolicyRow(
                version=int(row[0]),
                toggles_on=frozenset(str(t) for t in (row[1] or ())),
                admins_local_only=bool(row[2]),
                active_admin_exists=bool(row[3]),
            )

    @contextmanager
    def user(
        self,
        token_hash: bytes,
        *,
        consistency: Consistency = "fresh",
    ) -> Iterator[tuple[Tx, UserRow | None]]:
        """Open a read transaction bound to a live session via ctx.begin_user."""
        raw_hash = _require_bytes(token_hash, "token_hash")
        with self._open_read_tx(consistency=consistency) as (_conn, cur):
            cur.execute(
                "SELECT session_id, user_id, username, source, role_id, role_admin_class, "
                "kind, client_type, auth_method, amr, aal, phishing_resistant, auth_time, "
                "expires_at, abs_expires_at, has_second_factor, sealed, restrictions, "
                "policy_version FROM ctx.begin_user(%s)",
                (raw_hash,),
            )
            row = cur.fetchone()
            user_row = _build_user_row(row) if row is not None else None
            tx = Tx(cur, read_only=True, context_kind="user")
            yield tx, user_row

    @contextmanager
    def service_account(
        self,
        token_hash: bytes,
        ip: str | None,
        *,
        consistency: Consistency = "fresh",
    ) -> Iterator[tuple[Tx, ServiceAccountAuthRow | None]]:
        """Open a read transaction bound to a service account via ctx.begin_service_account."""
        raw_hash = _require_bytes(token_hash, "token_hash")
        norm_ip = str(ip).strip() if ip else ""
        ip_param: str | None = norm_ip or None
        with self._open_read_tx(consistency=consistency) as (_conn, cur):
            cur.execute(
                "SELECT service_account_id, role_id FROM ctx.begin_service_account(%s, %s::inet)",
                (raw_hash, ip_param),
            )
            row = cur.fetchone()
            auth_row = (
                ServiceAccountAuthRow(service_account_id=str(row[0]), role_id=str(row[1]))
                if row is not None
                else None
            )
            tx = Tx(cur, read_only=True, context_kind="service_account")
            yield tx, auth_row

    @contextmanager
    def setup_code(
        self,
        grant_hash: bytes,
        client: str,
        *,
        consistency: Consistency = "fresh",
    ) -> Iterator[tuple[Tx, bool]]:
        """Open a read transaction bound to a per-request setup-code grant issued to `client`."""
        raw_hash = _require_bytes(grant_hash, "grant_hash")
        with self._open_read_tx(consistency=consistency) as (_conn, cur):
            cur.execute("SELECT ctx.begin_setup_code(%s, %s)", (raw_hash, str(client or "")))
            row = cur.fetchone()
            ok = bool(row[0]) if row is not None else False
            tx = Tx(cur, read_only=True, context_kind="setup_code")
            yield tx, ok

    @contextmanager
    def device(
        self,
        kind: DeviceKind,
        *,
        consistency: Consistency = "fresh",
    ) -> Iterator[tuple[Tx, str | None]]:
        """Open a read transaction bound to a configured device kind."""
        with self._open_read_tx(consistency=consistency) as (_conn, cur):
            cur.execute("SELECT ctx.begin_device(%s)", (str(kind),))
            row = cur.fetchone()
            role_id = str(row[0]) if row is not None and row[0] is not None else None
            tx = Tx(cur, read_only=True, context_kind="device")
            yield tx, role_id

    @contextmanager
    def task(
        self,
        task: str,
        *,
        consistency: Consistency = "fresh",
    ) -> Iterator[Tx]:
        """Open a read transaction bound to an allowed ops.task_grant task."""
        with self._open_read_tx(consistency=consistency) as (_conn, cur):
            cur.execute("SELECT ctx.begin_task(%s)", (str(task),))
            row = cur.fetchone()
            if not (row is not None and bool(row[0])):
                raise PermissionDenied(f"task context denied: {task}")
            tx = Tx(cur, read_only=True, context_kind="task")
            yield tx

    @contextmanager
    def helper(self) -> Iterator[Tx]:
        """Open a helper read transaction via ctx.begin_task('maintenance')."""
        with self.task("maintenance", consistency="fresh") as tx:
            yield tx


class WriteHandle:
    """Read-write database handle (always primary) with commit-time event queue flushing."""

    def __init__(self, connector: _Connector, *, process: str, reader: ReadHandle | None = None) -> None:
        self._connector = connector
        self._process = process
        self._reader = reader
        self._spool_source: Literal["root", "service"] = (
            "root" if process in ("helper", "owner") else "service"
        )

    def _committed_chain(self, last_id: int) -> tuple[int, str] | None:
        from .repos import events

        if self._reader is None or self._process not in ("service", "helper"):
            return None
        context = self._reader.helper() if self._process == "helper" else self._reader.task("siem", consistency="fresh")
        with context as read_tx:
            head = events.chain_head(read_tx)
        # A concurrent security event may already have advanced the chain past our last ID.
        if head.last_id == last_id and 0 < head.chain_id <= last_id:
            return head.chain_id, head.chain_hash.hex()
        return None

    def _publish_high_note(self, tx: Tx) -> None:
        last_id = tx._high_note
        if last_id is None:
            return
        tx._high_note = None
        try:
            from .repos import events

            if tx._read_committed_chain is None:
                events.write_db_high_note(last_id, read_chain=lambda: self._committed_chain(last_id))
            else:
                # The sink also needs this fresh row for the returned event, even when throttled.
                try:
                    anchor = tx._read_committed_chain(last_id)
                except Exception:
                    anchor = None
                chain_id, digest = anchor or (None, None)
                events.write_db_high_note(last_id, chain_id=chain_id, chain_hash_hex=digest)
        except Exception:
            # A best-effort note must never turn a durable commit into an apparent failure.
            pass

    @contextmanager
    def _open_write_tx(self, *, context_kind: str) -> Iterator[tuple[Any, Tx]]:
        tx: Tx | None = None
        try:
            with self._connector.connection() as conn:
                with conn.cursor() as cur:
                    tx = Tx(
                        cur,
                        read_only=False,
                        context_kind=context_kind,
                        spool_source=self._spool_source,
                    )
                    try:
                        yield tx.cur, tx
                        tx._flush_events()
                        # PostgreSQL accepts COMMIT in an aborted transaction as a rollback.
                        if tx._high_note is not None:
                            status = getattr(getattr(conn, "info", None), "transaction_status", None)
                            if getattr(status, "name", None) != "INTRANS":
                                tx._high_note = None
                        conn.commit()
                    except BaseException:
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                        raise
        except Exception as exc:
            translated = translate_db_error(exc)
            error = exc if translated is None else translated
            if tx is not None and tx.spooled:
                error.external_effect = True    # read by retry.is_retryable
            if error is not exc:
                raise error from exc
            raise
        self._publish_high_note(tx)
        if self._process == "service":
            # the store takes the service's writes again: events it spooled meanwhile go in now (design 10.3)
            try:
                from . import audit_spool
                audit_spool.after_service_write()
            except Exception:  # noqa: BLE001 - the write is committed; the next write or tick drains
                pass

    @contextmanager
    def user(
        self,
        token_hash: bytes,
        *,
        expected_session_id: str | None = None,
        expected_user_id: str | None = None,
    ) -> Iterator[tuple[Tx, UserRow]]:
        """Open a write transaction via ctx.begin_user; refuse with PermissionDenied on rejection or mismatch."""
        raw_hash = _require_bytes(token_hash, "token_hash")
        with self._open_write_tx(context_kind="user") as (cur, tx):
            cur.execute(
                "SELECT session_id, user_id, username, source, role_id, role_admin_class, "
                "kind, client_type, auth_method, amr, aal, phishing_resistant, auth_time, "
                "expires_at, abs_expires_at, has_second_factor, sealed, restrictions, "
                "policy_version FROM ctx.begin_user(%s)",
                (raw_hash,),
            )
            row = cur.fetchone()
            if row is None:
                raise PermissionDenied("session rejected by ctx.begin_user")
            user_row = _build_user_row(row)
            if expected_session_id is not None and user_row.session_id != expected_session_id:
                raise PermissionDenied(
                    "session_id changed between read and write ctx.begin_user"
                )
            if expected_user_id is not None and user_row.user_id != expected_user_id:
                raise PermissionDenied(
                    "user_id changed between read and write ctx.begin_user"
                )
            yield tx, user_row

    @contextmanager
    def service_account(
        self,
        token_hash: bytes,
        ip: str | None,
    ) -> Iterator[tuple[Tx, ServiceAccountAuthRow]]:
        """Open a write transaction bound to a service account; refuse with PermissionDenied if rejected."""
        raw_hash = _require_bytes(token_hash, "token_hash")
        norm_ip = str(ip).strip() if ip else ""
        ip_param: str | None = norm_ip or None
        with self._open_write_tx(context_kind="service_account") as (cur, tx):
            cur.execute(
                "SELECT service_account_id, role_id FROM ctx.begin_service_account(%s, %s::inet)",
                (raw_hash, ip_param),
            )
            row = cur.fetchone()
            if row is None:
                raise PermissionDenied("service account rejected by ctx.begin_service_account")
            auth_row = ServiceAccountAuthRow(
                service_account_id=str(row[0]),
                role_id=str(row[1]),
            )
            yield tx, auth_row

    @contextmanager
    def setup_code(self, grant_hash: bytes, client: str) -> Iterator[Tx]:
        """Open a write transaction bound to a per-request setup-code grant issued to `client`."""
        raw_hash = _require_bytes(grant_hash, "grant_hash")
        with self._open_write_tx(context_kind="setup_code") as (cur, tx):
            cur.execute("SELECT ctx.begin_setup_code(%s, %s)", (raw_hash, str(client or "")))
            row = cur.fetchone()
            if not (row is not None and bool(row[0])):
                raise PermissionDenied("setup code grant rejected by ctx.begin_setup_code")
            yield tx

    @contextmanager
    def device(self, kind: DeviceKind) -> Iterator[tuple[Tx, str]]:
        """Open a write transaction bound to a configured non-admin device kind."""
        with self._open_write_tx(context_kind="device") as (cur, tx):
            cur.execute("SELECT ctx.begin_device(%s)", (str(kind),))
            row = cur.fetchone()
            if row is None or row[0] is None:
                raise PermissionDenied(f"device context rejected: {kind}")
            yield tx, str(row[0])

    @contextmanager
    def task(self, task: str) -> Iterator[Tx]:
        """Open a write transaction bound to an allowed ops.task_grant task."""
        with self._open_write_tx(context_kind="task") as (cur, tx):
            cur.execute("SELECT ctx.begin_task(%s)", (str(task),))
            row = cur.fetchone()
            if not (row is not None and bool(row[0])):
                raise PermissionDenied(f"task context denied: {task}")
            yield tx

    @contextmanager
    def look(self, task: str) -> Iterator[Tx]:
        """A read that needs the write role's grant: rolled back, never committed, so no commit can be lost."""
        with ReadHandle(self._connector, process=self._process).task(task) as tx:
            yield tx

    @contextmanager
    def helper(self) -> Iterator[Tx]:
        """Open a helper write transaction via ctx.begin_task('maintenance')."""
        with self.task("maintenance") as tx:
            yield tx


__all__ = ["ReadHandle", "WriteHandle"]
