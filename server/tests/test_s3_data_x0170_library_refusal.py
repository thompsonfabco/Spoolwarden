"""RTA-X0170: adding to or removing from the local library through the intake routes answers the Hub's refusal as the Hub
gave it (its status and code), not as a generic 400."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from spoolwarden.web import intake as web_intake
from spoolwarden.web.slots import SlotError


class _Req:
    """A request stand-in carrying only what the two routes read."""

    path_params = {"id": "e1"}      # the library entry id of the remove route


def _app(error: SlotError):
    """An intake app whose Hub refuses every write with `error`."""
    def refuse(*a, **kw):
        raise error

    async def body(request, cap=0):
        return {}

    app = object.__new__(web_intake.IntakeApp)
    app._kit = SimpleNamespace(post=refuse, delete=refuse)
    app._body = body
    return app


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["library_add", "library_remove"])
@pytest.mark.parametrize("http,code", [(404, "not_found"), (409, "in_use"), (None, None)])
async def test_library_write_refusal_keeps_the_hub_status(route, http, code):
    app = _app(SlotError("refused by the hub", code=code, http=http))
    res = await getattr(app, route)(_Req())
    assert res.status_code == (http or 502)
