"""The one error type the web tools raise on purpose: its text is shown to the caller as is (an MCP tool error or
the web app's `{"error": ...}`); anything else is logged and shown as a generic failure."""
from __future__ import annotations


class Problem(ValueError):
    """`field`: the request body's key the refusal is about, when it is about one (the web app's reply carries it).
    `param`: the same for the phone routes of /api/profiles, which name their own fields; the web replies ignore it."""

    def __init__(self, message: str = "", field: str | None = None, param: str | None = None):
        super().__init__(message)
        self.field = field
        self.param = param


class HubRefusal(Problem):
    """The Hub did not do what the web unit asked for. The page gives its `fields` on as they are, with its `status`."""
    def __init__(self, message: str, status: int, fields: dict):
        super().__init__(message)
        self.status, self.fields = status, {**fields, "message": message}  # the HTTP status, and the Hub's answer


class TapChanged(Problem):
    """The readers' last tap is no longer the one the caller looked at (a spool opened with `nfc_id` / `read_at`): the web app
    answers 409 with `code` "tap_changed" and shows the text at the tag line."""
    def __init__(self, message: str = "", code: str = "tap_changed"):
        super().__init__(message)
        self.code = code            # "tap_changed" (another tag), or "tap_again" (the same tag, tapped again)


class UnknownSubscription(ValueError):
    """No subscription with this address and these keys is kept here."""

    code = "unknown_subscription"     # what the page tells apart from every other refusal
