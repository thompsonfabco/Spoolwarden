"""Optional upstream v0.27.0 transport evidence under the PostgreSQL account authority."""
import pytest

from test_enterprise_environment_visibility import exercise_drying_visibility
from test_enterprise_users_sessions import enterprise_env  # noqa: F401 -- isolated account authority
from test_nested_inventory_visibility import selected_workshop, upstream_workshop  # noqa: F401


@pytest.mark.parametrize("selected_workshop", ["spoolman"], indirect=True)
def test_upstream_drying_visibility_and_revocation(enterprise_env, selected_workshop, monkeypatch):
    exercise_drying_visibility(selected_workshop, monkeypatch)
