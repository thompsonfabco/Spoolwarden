"""Server wave 2, auth group: the SAML metadata import takes a typical IdP's metadata (RTA-X0165, page half)."""
from __future__ import annotations

from spoolwarden.setup_console import enterprise
from spoolwarden.setup_page.app import MAX_BODY

METADATA = ("/enterprise/saml/idp-metadata", "POST")   # the route that takes an IdP's metadata XML
SAML_CAP = 512 * 1024                                  # the declared size of that XML


class _Page:
    """A page stand-in that records the body limit each guarded route was given."""

    def __init__(self):
        self.limits = {}   # (path, method) -> body_limit passed to guard

    def guard(self, fn, write=False, raw=False, body_limit=None):
        self.limits[fn.__name__] = body_limit
        return fn


def test_metadata_import_route_takes_the_declared_saml_size():
    page = _Page()
    table = enterprise.routes(page)
    handler = next(h for path, h, method in table if (path, method) == METADATA)
    limit = page.limits[handler.__name__]
    assert limit is not None and limit >= SAML_CAP > MAX_BODY


def test_other_routes_keep_the_default_cap():
    page = _Page()
    enterprise.routes(page)
    table = enterprise.routes(page)
    handler = next(h for path, h, method in table if (path, method) == ("/enterprise/oidc", "POST"))
    assert page.limits[handler.__name__] is None
