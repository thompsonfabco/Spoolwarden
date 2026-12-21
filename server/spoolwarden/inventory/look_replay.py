"""T06-5c: the replay of the API reads (DB-01 T06 plan 5.1 phase 6), one question of the look (import_look).

The native inventory service's API reads (the routes the T01 goldens capture: info, vendors, filaments, spools, one
spool, an unknown spool, extra fields, the currency, the exports) are replayed in this process, with no service
started, once against the snapshot's copy and once against the imported database, and the answers (status and body)
are compared. The file side is the service as LEGACY_SPLIT builds it, over the copy's inventory files. The database
side is the same service over `_ReadOnlyProvider`, built here explicitly (not chosen by the mode) on the look's
read-only owner connection: no binding check, as no cutover row exists yet. Only the look imports this module; no
service code may (a test asserts it)."""
from __future__ import annotations

import contextlib
import json
from pathlib import Path
from typing import Any

BASE = "http://localhost"   # the service only answers its own host names (TrustedHostMiddleware)
READS = ("/api/v1/info", "/api/v1/vendor", "/api/v1/filament", "/api/v1/spool", "/api/v1/field/vendor",
         "/api/v1/field/filament", "/api/v1/field/spool", "/api/v1/setting/currency",
         "/api/v1/export/spools?fmt=csv", "/api/v1/export/filaments?fmt=csv",
         "/api/v1/export/spools?fmt=json")      # the reads replayed on both sides, in this order
SPOOL = "/api/v1/spool/{}"  # one spool: the first the file side lists, and one id past the highest (not found)
BY_DESIGN = {"GET /api/v1/info": ("db_type",)}  # answer -> body fields the two services give differently by design
NOTE = "replayed spools"    # Side.notes entry: the spool ids the file side chose; None: the snapshot has no inventory


class _ReadOnlyProvider:
    """The service's StoreProvider over one read-only connection: only the look builds it. Every write refuses."""

    backend = "postgresql"      # the class of store, for the database mode guard
    keyed = True                # as the service's own PostgreSQL provider

    def __init__(self, connection: Any):
        from ..enterprise.store.errors import ConstraintViolation, StoreError

        self.connection = connection            # the look's owner connection, its session read only
        self.unavailable = (StoreError,)        # the database cannot be used now
        self.rejected = (ConstraintViolation,)  # the database refused the record

    @contextlib.contextmanager
    def open_read_only(self):
        from ..enterprise.store.inventory_repo.records import PostgresRepository

        class _LookRepository(PostgresRepository):
            """The service's reads inside the look's own transaction: no snapshot transaction of its own."""

            @contextlib.contextmanager
            def snapshot(self):    # the service's ends the transaction the look holds (psycopg refuses)
                self._cache = {}
                try:
                    yield
                finally:
                    self._cache = None

        yield _LookRepository(self.connection)

    open_reads = open_read_only     # the service's GET requests

    @contextlib.contextmanager
    def open(self):
        from .import_look import LookFailed
        raise LookFailed("api replay", "a replayed read asked to write")
        yield   # never reached: it makes this a generator, as contextmanager needs

    open_observations = open        # observations are written only: refused as well

    @contextlib.contextmanager
    def open_meta(self, *, write: bool):
        from ..enterprise.store.inventory_repo.metadata import PostgresMetaRepository
        from .import_look import LookFailed
        if write:
            raise LookFailed("api replay", "a replayed read asked to write")
        yield PostgresMetaRepository(self.connection)

    def meta_exists(self) -> bool:
        return True

    def probe(self) -> None:
        with self.open_read_only() as repo:
            repo.check_readable()


def _app(side: Any):
    from ..native_inventory_service import create_app
    from .import_look import FILES

    if side.kind == FILES:
        folder: Path = side.source.inventory
        return create_app(folder / "inventory.db", meta=folder / "inventory-meta.db")
    return create_app(Path("/nonexistent/inventory.db"), provider=_ReadOnlyProvider(side.connection))


def _answer(name: str, response: Any) -> dict:
    kind = response.headers.get("content-type", "")
    if "json" in kind:
        try:
            body = response.json()
        except ValueError:
            body = response.text
    else:
        body = response.text
    if isinstance(body, dict):
        body = {k: v for k, v in body.items() if k not in BY_DESIGN.get(name, ())}
    return {"status": response.status_code, "body": body}


def replay(side: Any) -> dict:
    """GET path -> its status and body, on the side asked. The client never runs the app's startup (which seeds
    fields), so only the replayed reads reach the store."""
    from starlette.testclient import TestClient

    from .import_look import FILES

    from .import_look import LookFailed

    if side.kind == FILES:
        if not (side.source.inventory / "inventory.db").exists():
            side.notes[NOTE] = None     # no native inventory in the snapshot (the inventory question compares that)
            return {}
    elif NOTE not in side.notes:
        raise LookFailed("api replay", "the file side was not asked")
    elif side.notes[NOTE] is None:
        return {}
    client = TestClient(_app(side), base_url=BASE, raise_server_exceptions=True)
    names = [f"GET {path}" for path in READS]
    out = {name: _answer(name, client.get(path)) for name, path in zip(names, READS)}
    if side.kind == FILES:
        spools = out["GET /api/v1/spool"]["body"]
        ids = sorted(s["id"] for s in spools if isinstance(s, dict) and type(s.get("id")) is int) \
            if isinstance(spools, list) else []
        side.notes[NOTE] = (ids[0], ids[-1] + 1) if ids else (1,)
    for spool in side.notes[NOTE]:
        name = f"GET {SPOOL.format(spool)}"
        out[name] = _answer(name, client.get(SPOOL.format(spool)))
    return json.loads(json.dumps(out, default=str))
