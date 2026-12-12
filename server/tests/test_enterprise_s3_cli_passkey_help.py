"""Server wave 3, auth group: every form the help table gives for `enterprise passkey` is one the command line takes
(RTA-X0261)."""
from __future__ import annotations

import itertools
import re

import pytest

from spoolwarden import cli
from spoolwarden.cli import help_text

PLACEHOLDERS = {"<username>": "alice", "<credential_id>": "cr_1111222233334444"}   # sample values for the table words


def _forms(span):
    """Each command the span names: an optional `[word]` both left out and written."""
    words = span.split()
    optional = [i for i, w in enumerate(words) if re.fullmatch(r"\[[a-z-]+\]", w)]
    for keep in itertools.product((False, True), repeat=len(optional)):
        kept = dict(zip(optional, keep))
        out = []
        for i, w in enumerate(words):
            if i in kept:
                if kept[i]:
                    out.append(w.strip("[]"))
                continue
            out.append(PLACEHOLDERS.get(w, w))
        yield out


SPANS = [sp for row in help_text._COMMAND_TABLE for sp in re.findall(r"`([^`]+)`", row[0])
         if sp.startswith("enterprise passkey")]   # the table's passkey commands


def test_x0261_the_table_names_the_passkey_commands():
    assert SPANS


@pytest.mark.parametrize("span", SPANS)
def test_x0261_every_documented_passkey_form_parses(span):
    ap, _, _ = cli._build_parser()
    for argv in _forms(span):
        try:
            ap.parse_args(argv)
        except SystemExit as e:
            pytest.fail(f"{' '.join(argv)!r} (from the help table) exits {e.code}")
