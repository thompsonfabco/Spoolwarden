"""Run the same inventory contract under the PostgreSQL datastore harness."""

from contextlib import closing

from spoolwarden.inventory_database import NativeInventory
from test_inventory_provider_contract import _catalogue_and_stock


def test_postgres_provider(pg_db):
    from spoolwarden.enterprise.store.inventory_repo import PostgresStoreProvider

    with closing(PostgresStoreProvider()) as store, store.open() as repo:
        _catalogue_and_stock(NativeInventory(repo))
