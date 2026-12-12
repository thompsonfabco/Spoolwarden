"""RTA-X0076: `undo`, `export`, `import` and `report` refuse unless run as root, so the wrapper must run them as root."""
import pytest
from test_cli_wrapper_routing import BASH, _route  # noqa: F401 - BASH feeds the skip mark below

pytestmark = pytest.mark.skipif(BASH is None, reason="the wrapper is a bash script for the Hub")  # skip where bash is missing

NEEDS_ROOT = [["undo"], ["undo", "12", "--yes"], ["export", "spools"], ["import", "spools", "a.csv"], ["report"]]  # commands that refuse a non-root caller
READ_ONLY = [["activity"], ["usage"], ["inventory", "report"], ["printer", "report", "x"]]  # commands that stay with the service user


@pytest.mark.parametrize("args", NEEDS_ROOT, ids=" ".join)
def test_x0076_root_only_history_commands_run_as_root(tmp_path, args):
    assert _route(tmp_path, args) == "AS-ROOT " + " ".join(args)


@pytest.mark.parametrize("args", READ_ONLY, ids=" ".join)
def test_x0076_other_commands_keep_the_service_user(tmp_path, args):
    assert _route(tmp_path, args).startswith("AS-USER ")
