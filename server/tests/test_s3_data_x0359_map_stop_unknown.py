"""RTA-X0359: stopping the slot mapping of a printer that is not in the registry answers 404 like every other printer
route, not 200 ok; a known printer still answers 200 and an abort is passed on only for it."""
from __future__ import annotations

from test_api_bridge2 import SERIAL, client, fk_env, mapper, mgr, sm  # noqa: F401 - fixtures of the bridge route tests, and the known serial

UNKNOWN = "0948AD999999999"      # a printer that was never added


def test_map_stop_of_an_unknown_printer_is_not_found(client, mapper, monkeypatch):  # noqa: F811
    stopped = []     # the aborts passed on to the mapper
    monkeypatch.setattr(mapper, "abort", lambda serial, pending=True: stopped.append(serial))
    r = client.post(f"/api/printers/{UNKNOWN}/map/stop")
    assert r.status_code == 404, r.text
    assert stopped == []
    assert client.post(f"/api/printers/{SERIAL}/map/stop").status_code == 200
    assert stopped == [SERIAL]
