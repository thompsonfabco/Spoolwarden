"""RTA-X0001 (server half): with the Enterprise module off (or never set up) every Enterprise console route answers the
documented module-off reply (409, code `module_off`, module `enterprise`) before its handler runs, never 503
`ent_db_unavailable` from a store that is not there; with the module on the route runs as before."""
from __future__ import annotations

from types import SimpleNamespace

import anyio
import pytest

from spoolwarden import config, modules
from spoolwarden.setup_console import enterprise
from spoolwarden.setup_page import Refused


class _Page:
    """A page stand-in: the guard hands the bound handler back as it is."""

    def guard(self, fn, write=False, raw=False, body_limit=None):
        return fn


@pytest.fixture
def hub(monkeypatch):
    """Enterprise routes whose handlers answer as a Hub without a store does (503), and the modules that are on."""
    ran = []

    async def no_store(ctx, request, body):
        ran.append(True)
        raise Refused(503, "Enterprise database is unavailable.", code="ent_db_unavailable")

    specs = tuple((path, no_store, method, write) for path, _fn, method, write in enterprise.ROUTE_SPECS)
    monkeypatch.setattr(enterprise, "ROUTE_SPECS", specs)

    def call(path, method, *on):
        monkeypatch.setattr(config, "load", lambda *a, **k: {})
        monkeypatch.setattr(modules, "enabled", lambda cfg: frozenset({"server", *on}))
        handler = next(h for p, h, m in enterprise.routes(_Page()) if (p, m) == (path, method))
        with pytest.raises(Refused) as got:
            anyio.run(handler, SimpleNamespace(state=SimpleNamespace()), {})
        return got.value, ran
    return call


@pytest.mark.parametrize("path,method", [("/enterprise/overview", "GET"), ("/enterprise/users", "GET"),
                                         ("/enterprise/toggles", "POST"), ("/enterprise/certs", "GET")])
def test_x0001_a_hub_without_enterprise_answers_module_off(hub, path, method):
    refused, ran = hub(path, method)
    assert refused.status == 409
    assert refused.extra.get("code") == "module_off" and refused.extra.get("module") == "enterprise"
    assert "Enterprise" in refused.message and "switched off" in refused.message
    assert ran == []                                  # the handler (and its store) is never reached


def test_x0001_with_enterprise_on_the_route_runs(hub):
    refused, ran = hub("/enterprise/overview", "GET", "enterprise")
    assert refused.status == 503 and ran == [True]     # the handler ran: its own answer stands
