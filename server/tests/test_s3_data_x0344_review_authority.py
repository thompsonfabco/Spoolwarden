"""X0344: environment/review without the `authority` parameter said "Inventory authority changed" (409); a missing
parameter is a bad request (400) that names it. A stale authority is still 409."""
import pytest

from spoolwarden.plugins.environment_monitoring import review
from spoolwarden.setup_page import Refused


@pytest.mark.parametrize("params", [{}, {"authority": ""}])
def test_a_missing_authority_is_a_bad_request(monkeypatch, params):
    monkeypatch.setattr(review, "authority_id", lambda cfg: "inv-1")
    monkeypatch.setattr(review.config, "load", lambda: {})
    with pytest.raises(Refused) as e:
        review.report(None, params, None, False)
    assert e.value.status == 400 and "authority" in e.value.message


def test_a_stale_authority_is_still_a_conflict(monkeypatch):
    monkeypatch.setattr(review, "authority_id", lambda cfg: "inv-1")
    monkeypatch.setattr(review.config, "load", lambda: {})
    with pytest.raises(Refused) as e:
        review.report(None, {"authority": "inv-0"}, None, False)
    assert e.value.status == 409
