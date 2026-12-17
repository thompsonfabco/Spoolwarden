"""RTA-X0378: a client body is refused (422) for a negative price or weight, as Spoolman refuses it, and still accepted for
the values the clients send today (zero, positive, null to clear). Blank vendor names are refused."""
from __future__ import annotations

import pytest

from spoolwarden.inventory_client import InventoryError
from spoolwarden.native_inventory_service import clean_client_body

REFUSED = [      # (kind, body) a client may no longer send: a negative amount
    ("vendor", {"name": "Acme", "empty_spool_weight": -1}),
    ("filament", {"density": 1.2, "diameter": 1.75, "price": -5}),
    ("filament", {"density": 1.2, "diameter": 1.75, "weight": -1000}),
    ("filament", {"density": 1.2, "diameter": 1.75, "spool_weight": -2}),
    ("spool", {"filament_id": 1, "price": -0.01}),
    ("spool", {"filament_id": 1, "initial_weight": -1}),
    ("spool", {"filament_id": 1, "remaining_weight": -1}),
]
ACCEPTED = [     # what stays accepted, so no client is broken
    ("vendor", {"name": "Acme", "empty_spool_weight": 0}),
    ("filament", {"density": 1.2, "diameter": 1.75, "price": 0, "weight": 1000, "spool_weight": None}),
    ("spool", {"filament_id": 1, "price": 19.9, "remaining_weight": 0, "used_weight": 12.5, "comment": ""}),
]


@pytest.mark.parametrize("creating", [True, False])
@pytest.mark.parametrize("name", ["", "   ", " \t\u2003", None, 5])
def test_blank_vendor_names_are_refused(creating, name):
    with pytest.raises(InventoryError) as exc:
        clean_client_body("vendor", {"name": name}, creating=creating)
    assert exc.value.status == 422


def test_vendor_patch_preserves_unspecified_and_nonblank_names():
    for body in ({"comment": "restocked"}, {"name": "  Original  "}):
        assert clean_client_body("vendor", body, creating=False) == body


@pytest.mark.parametrize("kind,body", REFUSED)
def test_a_negative_amount_is_refused(kind, body):
    with pytest.raises(InventoryError) as e:
        clean_client_body(kind, body, creating=True)
    assert e.value.status == 422


@pytest.mark.parametrize("kind,body", ACCEPTED)
def test_what_clients_send_today_stays_accepted(kind, body):
    assert clean_client_body(kind, body, creating=True)
