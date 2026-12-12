"""Server wave 3, auth group: the Hub page asks the same Enterprise right for a job as the helper does (RTA-X0251)."""
from __future__ import annotations

import pytest

from spoolwarden.helper import _access_floors
from spoolwarden.setup_console import jobs


@pytest.mark.parametrize("name", sorted(_access_floors._JOB_PERMISSIONS))
def test_x0251_the_page_asks_the_same_right_for_a_job_as_the_helper(name):
    assert jobs._JOB_PERMISSIONS.get(name, "system.features") == _access_floors._JOB_PERMISSIONS[name][0]
