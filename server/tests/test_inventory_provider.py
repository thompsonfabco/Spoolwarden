"""Inventory semantic provider compatibility and domain query routing."""
from spoolwarden.inventory import queries
from spoolwarden.inventory.provider import inventory_provider, SpoolmanInventory


class Client:
    def get(self, path):
        return [{"id": 1, "name": "Test", "empty_spool_weight": 100}] if path == "vendor" else path

    def patch(self, path, body):
        return path, body


def test_legacy_transport():
    provider = inventory_provider(Client())
    assert provider.list_spools(archived=True) == "spool?allow_archived=true"
    assert provider.update_spool(1, {"location": "A"}) == ("spool/1", {"location": "A"})


def test_semantic_provider_passes_through():
    provider = SpoolmanInventory(Client())
    assert inventory_provider(provider) is provider
    assert queries.vendors(provider)[0]["name"] == "Test"

def test_usage_and_filament_compatibility():
    class UsageClient:
        def get(self, path):
            return path

        def use(self, spool_id, grams):
            return spool_id, grams

    provider = inventory_provider(UsageClient())
    assert provider.get_filament(7) == "filament/7"
    assert provider.record_usage(7, -12.5) == (7, -12.5)
