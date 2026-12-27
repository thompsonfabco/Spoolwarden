"""A Weigh Station finds the port of its Hub when it asks to be paired (lab L6, finding 3)."""
from __future__ import annotations

import pytest

from spoolwarden.station import pair_request


@pytest.mark.parametrize("configured, hub, asked", [(8710, 443, [8710, 443]), (9000, 9000, [9000]),
                                                    (5000, 8710, [5000, 443, 8710])])
def test_the_request_goes_to_the_port_the_hub_uses(monkeypatch, configured, hub, asked):
    tried, codes = [], []

    def run_once(host, port, name, *, on_code=None):
        tried.append(port)
        if port != hub:
            return "failed"
        on_code("123456")
        return "approved"

    monkeypatch.setattr(pair_request, "run_once", run_once)
    assert pair_request.run_any("kit.local", configured, "s", on_code=codes.append) == "approved"
    assert tried == asked and codes == ["123456"]


def test_a_hub_that_took_the_request_is_not_left_for_another_port(monkeypatch):
    tried = []

    def run_once(host, port, name, *, on_code=None):
        tried.append(port)
        on_code("123456")
        return "failed"             # it stopped answering after the code was shown

    monkeypatch.setattr(pair_request, "run_once", run_once)
    assert pair_request.run_any("kit.local", 8710, "s") == "failed" and tried == [8710]
