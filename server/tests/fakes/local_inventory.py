"""The real inventory service in the test's own process, behind the Hub's real client.

Responsibility: an inventory file with one filament, and a client whose requests a test can watch, refuse or lose. It does
not stand in for the service: `create_app` is the product's.

How to extend in 2 steps:
1. Add a hook beside `before` and `after` in `Local`.
2. Use it from the test; a hook that raises is what the caller of the client sees."""
import sqlite3
from contextlib import closing

from spoolwarden.inventory_client import InventoryClient, InventoryError
from spoolwarden.inventory_database import import_inventory

API = "/api/v1/"  # where the service answers


def make_inventory(path):
    with closing(sqlite3.connect(path)) as conn:
        import_inventory(conn, vendors=[], spools=[], filaments=[{"id": 1, "name": "Synthetic", "material": "PLA",
                                                                 "density": 1.24, "diameter": 1.75, "weight": 1000}])
    return path


class Local(InventoryClient):
    """The real client's methods over a service in this process (`service`: its test client)."""

    inventory_backend_key = "native"  # what the configured client of the built-in inventory says

    def __init__(self, service):
        super().__init__("http://localhost")
        self.service = service  # the test client of the service
        self.before = self.after = lambda method, path, body: None  # called around each request

    def _request(self, method, path, body=None):
        self.before(method, path, body)
        reply = self.service.request(method, API + path, json=body)
        self.after(method, path, body)
        if reply.status_code >= 400:
            raise InventoryError(reply.text, status=reply.status_code, body=reply.json())
        return reply.json()
