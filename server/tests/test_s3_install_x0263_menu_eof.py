"""RTA-X0263: the printer menu's secret questions (Moonraker API key, Access Code) end the menu at the end of input,
as its other questions do, instead of an EOFError traceback."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from spoolwarden import secret_input
from spoolwarden.cli import common as cli_common, printer_menu


@pytest.fixture
def no_more_input(monkeypatch):
    def ended(prompt):
        raise EOFError
    monkeypatch.setattr(secret_input, "ask", ended)
    monkeypatch.setattr(printer_menu.registry, "display_name", lambda p: "Workshop")


@pytest.mark.parametrize("family", ["klipper", "bambu"])
def test_x0263_end_of_input_at_a_secret_question_ends_the_menu(no_more_input, family):
    p = SimpleNamespace(family=family, serial="SERIAL1", lane_data="auto")
    with pytest.raises(cli_common._Ended):
        printer_menu._printer_do_auth_or_remove(p, "k")


def test_x0263_end_of_input_at_the_access_code_of_a_new_printer_ends_the_menu(no_more_input):
    p = SimpleNamespace(family="bambu", serial="SERIAL1", configured=False, host="192.0.2.5", port=8883)
    with pytest.raises(cli_common._Ended):
        printer_menu._printer_do(p, "u")
