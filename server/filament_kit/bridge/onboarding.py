"""Safe extension-printer discovery and onboarding.

The provider performs its own authenticated connection checks under existing
egress policy. The API accepts opaque candidate IDs only, never a URL, IP,
credential or arbitrary native command. Onboarding must reverify the candidate
against the provider's own configured discovery scope and not write state.
"""
from __future__ import annotations

from dataclasses import dataclass
import re

from . import family, registry

_MAX_FOUND = 100
_KEY = re.compile(r"[A-Za-z0-9_-]{1,64}")


@dataclass(frozen=True)
class Candidate:
    id: str  # opaque provider-scoped identity
    name: str
    model: str = ""


def _text(value, limit):
    return isinstance(value, str) and len(value) <= limit and (not value or value.isprintable())


def _provider(printers, name, operation):
    if not isinstance(printers, family.Printers):
        raise family.ModuleOff(name)
    provider = printers.extension_provider(name)
    method = getattr(provider, operation, None)
    if not callable(method):
        raise family.NotSupported(f"this printer family does not support {operation}")
    return method


def discover(printers, name):
    """Return bounded, explicitly selected metadata, never native discovery payloads."""
    rows = _provider(printers, name, "discover")()
    if not isinstance(rows, (list, tuple)) or len(rows) > _MAX_FOUND:
        raise ValueError("invalid discovery response")
    seen = set()
    found = []
    for row in rows:
        if (type(row) is not Candidate or not isinstance(row.id, str) or not _KEY.fullmatch(row.id)
                or row.id in seen or not _text(row.name, 64) or not _text(row.model, 100)):
            raise ValueError("invalid discovery candidate")
        seen.add(row.id)
        found.append({"id": row.id, "name": row.name, "model": row.model, "family": name})
    return found


def onboard(printers, name, candidate, label=None):
    if (not isinstance(candidate, str) or not _KEY.fullmatch(candidate)
            or (label is not None and (not _text(label, 64) or not label.strip()))):
        raise ValueError("invalid printer candidate or name")
    p = _provider(printers, name, "onboard")(candidate)
    if (type(p) is not registry.Printer or p.family != name or not _text(p.model, 100)
            or not _text(p.host, 253) or type(p.port) is not int or not 1 <= p.port <= 65535):
        raise ValueError("invalid provider printer record")
    if label is not None:
        from dataclasses import replace

        p = replace(p, name=label.strip())
    return registry.add_extension(p)
