"""The Enterprise guide says which Hub its statements about the inventory roles describe."""
from pathlib import Path

GUIDE = Path(__file__).resolve().parents[2] / "docs" / "enterprise.md"  # the operator guide


def test_inventory_roles_are_told_apart_by_hub():
    guide = " ".join(GUIDE.read_text(encoding="utf-8").split())
    assert "nothing connects with them yet" not in guide
    assert "it has no inventory tables to write yet" not in guide
    assert "Until you convert the Hub, the inventory service keeps its records in its own SQLite file" in guide
    assert "On a converted Hub (Checks shows the database mode PostgreSQL) the records are in PostgreSQL" in guide
