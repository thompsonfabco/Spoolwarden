"""Two edits that place a spool by the storage rule at the same time never fill a place past its limit (RTA-X0142)."""
import threading

from spoolwarden import inventory, storage
from spoolwarden.storage import ANY, BULK, Location, Storage


class RacingSm:
    """The inventory's `get`/`patch` over plain dicts. The move's own listing (a thread's second) waits up to a second
    for the other thread's, so both read the places in use before either has written its own."""

    def __init__(self, n):
        self.spools = [{"id": i, "location": None, "filament": {"material": "PLA"},
                        "remaining_weight": 800, "initial_weight": 1000} for i in range(1, n + 1)]
        self.gate = threading.Barrier(2)             # both movers meet here, or the first goes on after the wait
        self.seen = threading.local()                # per thread: how many listings it has made

    def get(self, path):
        if path == "spool":
            self.seen.count = getattr(self.seen, "count", 0) + 1
            if self.seen.count == 2:                 # the listing the move itself makes just before it writes
                try:
                    self.gate.wait(timeout=1.0)
                except threading.BrokenBarrierError:
                    pass
            return [dict(s) for s in self.spools]
        return dict(next(s for s in self.spools if s["id"] == int(path.split("/")[1])))

    def patch(self, path, body):
        sid = int(path.split("/")[1])
        next(s for s in self.spools if s["id"] == sid).update(body)
        return self.get(path)


def test_concurrent_auto_placements_get_one_place_with_room(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    rules = Storage([Location("Rack", BULK, limit=1, fill=ANY),
                     Location("Sealed", BULK, sealed=True),
                     Location("Over", BULK, overflow=True, default_overflow=True)])
    storage.save(rules)
    sm = RacingSm(2)
    out = {}

    def edit(sid):
        try:
            out[sid] = inventory.edit_spool(sm, sid, auto_location=True, rules=storage.current(), dry=False)
        except Exception as e:  # noqa: BLE001
            out[sid] = repr(e)

    threads = [threading.Thread(target=edit, args=(sid,)) for sid in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    places = [s["location"] for s in sm.spools]
    assert sorted(places) == ["Over", "Rack"], (places, out)
    assert not any(isinstance(v, str) for v in out.values()), out
