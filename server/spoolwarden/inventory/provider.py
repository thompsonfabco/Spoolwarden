"""Compatibility import for the semantic inventory port.

The independent port avoids circular imports in consumers of profiles and bridge
services. Existing imports continue to resolve to the same interface.
"""
from ..inventory_port import InventoryProvider, SpoolmanInventory, inventory_provider

__all__ = ["InventoryProvider", "SpoolmanInventory", "inventory_provider"]
