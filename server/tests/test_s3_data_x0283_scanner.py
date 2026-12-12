"""RTA-X0283: the schema scan in test_enterprise_c2_b_helper follows the request however a handler passes it on:
by position, by keyword, through another name, and through each of several lambdas in one source."""
from test_enterprise_c2_b_helper import _fields_read


def _reads_positional(r):
    return r.get("pos_field")


def _reads_keyword(*, data):
    return data.get("kw_field")


def _reads_alias(req):
    r = req
    return r.get("alias_field"), r["alias_sub"]


def _by_position(req):
    return _reads_positional(req)


def _by_keyword(req):
    return _reads_keyword(data=req)


def _by_alias(req):
    other = req
    return _reads_positional(other)


TWO = (lambda req: req.get("first_lambda"), lambda req: req.get("second_lambda"))   # two lambdas, one source line


def test_x0283_positional_control():
    assert _fields_read(_by_position) == {"pos_field"}


def test_x0283_a_request_passed_by_keyword_is_followed():
    assert _fields_read(_by_keyword) == {"kw_field"}


def test_x0283_a_request_under_another_name_is_followed():
    assert _fields_read(_reads_alias) == {"alias_field", "alias_sub"}
    assert _fields_read(_by_alias) == {"pos_field"}


def test_x0283_each_lambda_in_one_source_is_read():
    assert {"second_lambda"} <= _fields_read(TWO[1])
