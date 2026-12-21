"""`StoreProvider` of the native inventory service on PostgreSQL, over the `inventory` process's two roles."""
from __future__ import annotations

from contextlib import contextmanager
import threading

from spoolwarden.enterprise.store.errors import ConstraintViolation, StoreError

from .metadata import PostgresMetaRepository, PostgresObservations
from .records import PostgresRepository


class PostgresStoreProvider:

    backend = "postgresql"                  # the class of store, for the database mode guard
    keyed = True                            # writes may carry an idempotency key
    unavailable = (StoreError,)             # the database cannot be used now
    rejected = (ConstraintViolation,)       # the database refused the record

    def __init__(self, store=None, *, read_only=False):
        self.read_only = read_only      # the NFC reader: the read role only
        self._store = store     # an opened `inventory` Store; None opens the process's own on first use
        self._opening = threading.Lock()    # so that two first requests open one set of pools

    @property
    def store(self):
        with self._opening:
            if self._store is None:
                from spoolwarden.enterprise.store.pool import open_store

                self._store = open_store("inventory", writer=not self.read_only)
        return self._store

    def close(self):
        """Close the pools this provider opened."""
        if self._store is not None:
            self._store.close()

    @contextmanager
    def _connection(self, *, write: bool):
        # The handles give scoped transactions of the Hub's roles; the inventory roles have plain grants, so the
        # repository takes the connection itself. Errors raised inside are translated by the connector.
        handle = self.store.write if write else self.store.read
        with handle._connector.connection() as connection:
            try:
                yield connection
            finally:
                connection.rollback()

    @contextmanager
    def open(self):
        with self._connection(write=not self.read_only) as connection:
            yield PostgresRepository(connection)

    @contextmanager
    def open_read_only(self):
        with self._connection(write=False) as connection:
            yield PostgresRepository(connection)

    open_reads = open_read_only     # the service's GET requests: a slow list holds no writer's connection

    def probe(self):
        with self.open() as repo:
            repo.check_readable()

    def meta_exists(self):
        return True     # the tables come with the schema

    @contextmanager
    def open_meta(self, *, write):
        with self._connection(write=write) as connection:
            yield PostgresMetaRepository(connection)

    @contextmanager
    def open_observations(self):
        with self._connection(write=True) as connection:
            yield PostgresObservations(connection)
