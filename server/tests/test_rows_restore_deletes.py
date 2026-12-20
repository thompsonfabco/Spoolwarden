"""A second restore must not delete the folders that an unfinished one left with the earlier data."""
import pytest

from spoolwarden import backup, config
from spoolwarden.backup import policy
from test_backup import kit  # noqa: F401


@pytest.mark.parametrize("where", ["etc", "state"])
def test_second_restore_keeps_the_earlier_data(kit, where):  # noqa: F811
    saved = backup.create()
    live = getattr(config.paths(), where)
    old = live.with_name(live.name + policy.OLD)
    old.mkdir()
    (old / "only-copy").write_text("earlier data")
    current = (live / ("cert.pem" if where == "etc" else "devices.json")).read_bytes()
    said = []
    rc = backup.restore(saved, yes=True, run=lambda cmd: 0, out=said.append)
    kept = [f for f in kit.rglob("only-copy") if f.read_text() == "earlier data"]
    print("SECOND RESTORE", where, "rc", rc, "kept", kept, said)
    assert kept == [old / "only-copy"], "the only copy of the earlier data was deleted"
    assert rc != 0 and str(old) in " ".join(said)
    assert (live / ("cert.pem" if where == "etc" else "devices.json")).read_bytes() == current
