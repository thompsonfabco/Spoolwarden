"""X0010: an optional whole-number body field of the wrong type is a 400 naming the field, not a KeyError (500)."""
import pytest

from spoolwarden.api.middleware import BadRequest, _opt


@pytest.mark.parametrize("bad", ["7125", 7125.5, True])
def test_a_port_that_is_not_a_whole_number_is_refused_by_name(bad):
    with pytest.raises(BadRequest) as e:
        _opt({"port": bad}, "port", int, 7125)
    assert "port" in str(e.value)


def test_a_whole_number_port_and_an_absent_one_still_pass():
    assert _opt({"port": 7126}, "port", int, 7125) == 7126
    assert _opt({}, "port", int, 7125) == 7125
