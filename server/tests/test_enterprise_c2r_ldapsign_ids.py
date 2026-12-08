"""RG-026: an LDAP account's stable-id subject is lossless. objectGUID and any other binary value become the
lower-case hex of the raw bytes, entryUUID is lower-cased, any other configured attribute is kept exactly; the id
search filter finds the entry the subject names. Each test fails on bf961a308 for the reason in its docstring."""
from __future__ import annotations

import uuid

from spoolwarden.enterprise import ldap_auth


class _Attr:
    def __init__(self, values, raw=None):
        self.values = list(values)
        self.value = self.values[0] if self.values else None
        if raw is not None:
            self.raw_values = list(raw)


class _Entry:
    def __init__(self, dn: str, attrs: dict):
        self.entry_dn = dn
        self._attrs = attrs

    def __getitem__(self, name):
        return self._attrs[name]


DN = "uid=alice,ou=people,dc=example,dc=test"


def _subject(attr: str, value, *, raw=None) -> str:
    entry = _Entry(DN, {attr: _Attr([value], raw=raw)})
    return ldap_auth.entry_subject(entry, DN, {"id_attribute": attr})


def test_a_sixteen_byte_text_id_is_kept_as_it_is():
    """Before: any 16-byte value became a GUID, so `employee12345678` was stored as a UUID string."""
    assert _subject("employeeNumber", "employee12345678", raw=[b"employee12345678"]) == \
        "employeeNumber:employee12345678"


def test_uuid_like_text_in_a_custom_attribute_keeps_its_case():
    """Before: UUID-like text was recased (and braces dropped), so two different values met in one subject."""
    text = "ABCDEF01-2345-4678-9ABC-DEF012345678"
    assert _subject("customId", text, raw=[text.encode()]) == f"customId:{text}"
    assert _subject("customId", "{" + text + "}", raw=[("{" + text + "}").encode()]) == "customId:{" + text + "}"


def test_object_guid_is_the_hex_of_its_raw_bytes_and_its_filter_finds_those_bytes():
    """Before: objectGUID became its GUID text form."""
    raw = bytes(range(16))
    subj = _subject("objectGUID", uuid.UUID(bytes_le=raw), raw=[raw])
    assert subj == "objectGUID:" + raw.hex()
    assert ldap_auth._id_filter(subj) == "(objectGUID=" + "".join(f"\\{b:02x}" for b in raw) + ")"


def test_other_binary_ids_are_hex_and_entryuuid_is_lower_case():
    """Before: an undecodable 16-byte value became a GUID; entryUUID kept the directory's case only by accident of the
    GUID form."""
    raw = b"\xff\xfe" + bytes(14)
    assert _subject("customBin", "x", raw=[raw]) == "customBin:" + raw.hex()
    assert _subject("entryUUID", "ABCDEF01-2345-4678-9ABC-DEF012345678",
                    raw=[b"ABCDEF01-2345-4678-9ABC-DEF012345678"]) == "entryUUID:abcdef01-2345-4678-9abc-def012345678"


def test_the_renamed_entry_fallback_matches_a_custom_id():
    """Before: the stored subject (GUID form) never equalled the entry's id, so a renamed entry read as gone."""
    entry = _Entry(DN, {"employeeNumber": _Attr(["employee12345678"], raw=[b"employee12345678"])})
    assert ldap_auth._entry_id_values(entry, "employeeNumber") == ["employee12345678"]
    assert ldap_auth._id_filter("employeeNumber:employee12345678") == "(employeeNumber=employee12345678)"
