"""ENTERPRISE_PG: the Hub's own small documents in `ops.hub_document` (the Getting started panel M12, the language
state M16, the voice values M22: one row each) and its one-value secrets in `ops.sealed_secret` (the push signing
key O17, the Anthropic key S08, the label reader's token S09, the GitHub token S26).

Every function takes the transaction from `spoolwarden.moved_store`."""
from __future__ import annotations

from typing import Any

from . import forms

DOCUMENTS = forms.Document("ops.hub_document", ("name",), body="doc", version="version", flag="unreadable")  # one row each
SINGLE = ""  # the key of a store that holds one secret


def read(tx: Any, name: str) -> dict | None:
    """The document `name`, None when none is stored. ValueError when it cannot be read, as for a broken file."""
    try:
        got = DOCUMENTS.read(tx, name)
    except forms.UnreadableDocument as exc:
        raise ValueError(str(exc)) from None
    if got is None:
        return None
    if not isinstance(got[0], dict):
        raise ValueError(f"the stored {name} document is not an object")
    return got[0]


def save(tx: Any, name: str, document: dict) -> None:
    """Store `document` over what is there. The caller holds the store's lock (`moved_store.transaction`)."""
    row = DOCUMENTS.get(tx, name, lock=True)
    if not DOCUMENTS.save(tx, name, document=document, expect=None if row is None else row["version"]):
        raise OSError(f"the {name} document was changed by another writer")


def secret(tx: Any, code: str) -> str | None:
    """The secret of store `code`, None when none is stored."""
    return forms.Sealed(code).get(tx, SINGLE)


def has_secret(tx: Any, code: str) -> bool:
    """True when a secret of store `code` is stored. It is not opened: one that does not open is stored too."""
    from ...secrets_store import set_aside
    row = forms.Sealed(code).records.get(tx, SINGLE)
    return row is not None and not set_aside(row["value_enc"])


def set_secret(tx: Any, code: str, value: str) -> None:
    from ....event_sink import actor_ref    # not at the top: the repositories load before the event sink
    forms.Sealed(code).put(tx, SINGLE, value, actor=actor_ref(default="hub"))    # the person or device acting


def delete_secret(tx: Any, code: str) -> bool:
    """Remove the secret of store `code`; False when there was none."""
    store = forms.Sealed(code)
    if SINGLE not in store.keys(tx):
        return False
    store.delete(tx, SINGLE)
    return True
