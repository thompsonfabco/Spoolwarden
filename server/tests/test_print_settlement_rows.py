"""The settlement's cases around a print: a damaged print id in a plan, what the list shows while a kept print is stored
and sent, a spool that changed before a kept print's amounts were known, and a print that the printer reports again.
A child process with the real inventory service does the first (`test_print_settlement.Hub`); the others run the real
Manager and Tracker here, with a pretend printer that connects, drops and reports as `test_usage` has it."""
import json

import pytest

import test_print_settlement as stops

A, B = stops.A, stops.B  # the spools in the two slots of the child process's printer


# ---------------------------------------------------------------- the print id inside a plan

@pytest.mark.parametrize("value", [None, 7, ["x"], {"a": 1}, "f" * 32], ids=["missing", "number", "list", "object", "another print's"])
def test_a_plan_whose_entry_names_no_or_another_print_is_set_aside(tmp_path, value):
    def edit(text):
        plan = json.loads(text)
        plan["rows"][0]["entry"]["print_id"] = value
        if value is None:
            del plan["rows"][0]["entry"]["print_id"]
        return json.dumps(plan)

    hub = stops.Hub(tmp_path)
    hub.run("print", cut="lost uncommitted")
    path, = (tmp_path / "state" / "printers" / stops.SERIAL / "usage").glob("settle-*.json")
    path.write_text(edit(path.read_text()))
    for seen in (hub.run("again"), hub.run("restart")):     # the next print goes on, and the list can be read
        assert hub.sent() == [A, B, A, B] and seen["used"] == {str(A): 21.92, str(B): 19.2}
        assert [name[-16:] for name in seen["files"]] == [".json.unreadable"] and seen["plans"] == 0
        assert ["fail", "printers.settlement-damaged"] in seen["rows"]
