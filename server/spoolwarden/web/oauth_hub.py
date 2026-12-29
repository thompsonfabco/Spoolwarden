"""The web unit's side of `api/routes_oauth.py`: the connector sign-ins in ENTERPRISE_PG.

Every call asks the Hub through this unit's pairing; nothing is kept here between requests. With the Hub away a call
fails with the catalogue's `common_hub_no_answer`; no answer never reads as "no sign-ins"."""
from __future__ import annotations

from typing import Any

STATE_PATH, CHANGE_PATH = "/api/oauth/web/state", "/api/oauth/web/change"  # the Hub's routes


class HubState:
    def __init__(self, kit):
        self._kit = kit  # the unit's channel to the Hub (see slots), or a callable giving it

    def _ask(self, path: str, body: dict) -> Any:
        from .slots import SlotError
        kit = self._kit() if callable(self._kit) else self._kit
        try:
            return kit.post(path, body)
        except SlotError as e:
            if e.http is None and e.code == "unreachable":
                from ..station.page import say
                raise SlotError(say("common_hub_no_answer"), code="hub_unreachable", http=503) from None
            raise

    def read(self, names: tuple[str, ...]) -> dict[str, dict[str, Any]]:
        """The state with every one of `names`; a SlotError for an answer without them."""
        from .slots import SlotError
        reply = self._ask(STATE_PATH, {})
        if not isinstance(reply, dict) or not all(isinstance(reply.get(name), dict) for name in names):
            raise SlotError("the Hub sent an answer this unit does not understand", code="invalid_response", http=502)
        return {name: reply[name] for name in names}

    def change(self, put: dict, remove: dict, *, revocation: bool = False) -> None:
        self._ask(CHANGE_PATH, {"put": put, "remove": remove, **({"revocation": True} if revocation else {})})
