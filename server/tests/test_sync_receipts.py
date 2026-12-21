"""The install report of the PC sync (builds.record_installed): each installation has its own ID, a report changes only
the slicers it names, and only a report of the current build settles the owner's approvals."""
import io
import json

import anyio
import pytest
import test_builds as TB
import test_builds_orca as TBO
import test_generate as TG
from test_builds_orca import env, orca_cfg  # noqa: F401  (fixtures)

from spoolwarden import config, pairing, profiles_api
from spoolwarden.profiles import builds, errors, statexml, updates

ID_A = "a" * 32         # one installation's ID
ID_B = "b" * 32         # another installation's ID


def _installed():
    return statexml.read(TB.profiles_dir() / "installed.json")


def _names(stamp, target):
    return sorted(p["name"] for p in builds.manifest(stamp)["presets"] if p["target"] == target)


def _build(sm, seconds=0, density=None):
    """One build; `density` changes every generated value."""
    if density is not None:
        sm.filaments = [dict(f, density=density) for f in TB.SUNLU]
        TB.tick()
        builds.request_rebuild("density")
    result = builds.run_build(sm, now=TG.NOW + seconds)
    assert result["ok"], result
    return result["stamp"]


@pytest.fixture
def both(orca_cfg):  # noqa: F811
    """A Hub whose builds have presets for both slicers."""
    TB.synced(orca_cfg)
    TBO.orca_synced()
    return orca_cfg


# ---------- the installation ID ----------

def test_a_repeated_delivery_changes_nothing(both):
    stamp = _build(both)
    names = _names(stamp, "orca")
    first = builds.record_installed(stamp, "a", ["base", "orca"], {"base": [], "orca": names[:1]}, install_id=ID_A)
    before = _installed()
    builds.store_upload("orca_live", io.BytesIO(TB.zip_of({"a.json": "{}"})), device_id="a", partial=stamp)
    TB.tick()
    assert builds.record_installed(stamp, "a", ["base", "orca"], {"base": [], "orca": names}, install_id=ID_A) == first
    assert _installed() == before and builds.meta()["orca_partial"] == stamp
    # the same build installed again is another installation
    builds.record_installed(stamp, "a", ["orca"], {"orca": names[1:2]}, install_id=ID_B)
    after = _installed()
    assert after["orca_at"] > before["orca_at"] and after["at"] == before["at"]
    assert after["orca_written"] == sorted(names[:2]) and after["install_ids"] == [ID_A, ID_B]


def test_a_known_id_is_answered_after_its_build_is_gone(both, monkeypatch):
    stamp = _build(both)
    first = builds.record_installed(stamp, "a", ["base"], install_id=ID_A)
    exists = statexml.exists
    monkeypatch.setattr(statexml, "exists", lambda p: p.name != "BUILD.json" and exists(p))
    assert builds.record_installed(stamp, "a", ["base"], install_id=ID_A) == first
    with pytest.raises(errors.ProfileError) as e:
        builds.record_installed(stamp, "a", ["base"], install_id=ID_B)
    assert e.value.status == 404


def test_only_the_last_ids_are_kept_and_none_without_one(both):
    stamp = _build(both)
    builds.record_installed(stamp, "a")                     # an older PC sync
    assert "install_ids" not in _installed()
    ids = [f"{n:032d}" for n in range(builds.MAX_INSTALL_IDS + 3)]
    for install_id in ids:
        builds.record_installed(stamp, "a", ["base"], install_id=install_id)
    assert _installed()["install_ids"] == ids[-builds.MAX_INSTALL_IDS:]
    builds.record_installed(stamp, "a")                     # keeps them
    assert _installed()["install_ids"] == ids[-builds.MAX_INSTALL_IDS:]


@pytest.mark.parametrize("bad", ["", "short", "x" * 65, "a" * 31 + "/", 12345678, ["a" * 32]])
def test_a_bad_id_is_refused(both, bad):
    stamp = _build(both)
    with pytest.raises(errors.ProfileError) as e:
        builds.record_installed(stamp, "a", ["base"], install_id=bad)
    assert e.value.status == 400 and _installed() is None


def test_another_pc_is_refused_before_its_id_is_looked_up(both):
    TB.pair("a", "b")
    stamp = _build(both)
    builds.record_installed(stamp, "a", ["base"], install_id=ID_A)
    with pytest.raises(builds.OtherPc):
        builds.record_installed(stamp, "b", ["base"], install_id=ID_A)


# ---------- what a report proves ----------

def test_an_orca_report_says_nothing_about_bambu_studio(both):
    stamp = _build(both)
    view = builds.record_installed(stamp, "a", ["orca"], {"orca": []}, install_id=ID_A)
    inst = _installed()
    assert "stamp" not in inst and "at" not in inst and inst["orca_stamp"] == stamp
    assert view == {"stamp": stamp, "at": inst["orca_at"]} == builds.state_view("a")["installed"]
    assert builds.state_view("a")["installed_trees"] == {"base": None, "orca": view}
    assert {row["state"] for row in builds.preset_lineage("bambu_studio")["presets"]} == {"unconfirmed"}
    # the next build needs no Bambu Studio upload after this install, and keeps the installed Orca build
    TB.tick()
    last = [_build(both, 60 * n, 1.25 + n / 100) for n in range(1, builds.KEEP + 2)][-1]
    assert last != stamp and (TB.profiles_dir() / "builds" / stamp).is_dir()


def test_the_view_prefers_the_current_build(both):
    old = _build(both)
    builds.record_installed(old, "a", ["base", "orca"])
    new = _build(both, 60, 1.31)
    builds.record_installed(new, "a", ["base"])
    TB.tick()
    builds.record_installed(old, "a", ["orca"], {"orca": []})       # Orca Slicer still holds the old one
    trees = builds.state_view("a")["installed_trees"]
    assert trees["base"]["stamp"] == new and trees["orca"]["stamp"] == old and trees["orca"]["at"] > trees["base"]["at"]
    assert builds.state_view("a")["installed"] == trees["base"]


def test_a_late_report_does_not_move_a_slicer_back(both):
    old = _build(both)
    new = _build(both, 60, 1.31)
    builds.record_installed(new, "a", ["base"], {"base": []}, install_id=ID_A)
    before = _installed()
    builds.record_installed(old, "a", ["base", "orca"], {"base": _names(old, "bambu_studio"), "orca": []}, install_id=ID_B)
    after = _installed()
    assert {k: after[k] for k in ("stamp", "at", "written")} == {k: before[k] for k in ("stamp", "at", "written")}
    assert after["orca_stamp"] == old and after["install_ids"] == [ID_A, ID_B]


def test_an_interrupted_orca_install_outlives_a_bambu_report(both):
    old = _build(both)
    new = _build(both, 60, 1.31)
    for kind in ("live", "orca_live"):
        builds.store_upload(kind, io.BytesIO(TB.zip_of({"a.json": "{}"})), device_id="a", partial=old)
    builds.record_installed(new, "a", ["base"], {"base": []})
    assert "partial" not in builds.meta() and builds.meta()["orca_partial"] == old
    builds.record_installed(new, "a", ["orca"], {"orca": []})
    assert "orca_partial" not in builds.meta()


def test_an_orca_report_keeps_the_bambu_owner_edits(both):
    stamp = _build(both)
    kept = {"stamp": None, "inapp": {"x": {"k": "v"}}, "notes": {"x": ["mine"]}, "orca_inapp": {}, "orca_notes": {}}
    statexml.write(TB.profiles_dir() / builds.OWNER_EDITS, kept)
    builds.record_installed(stamp, "a", ["orca"], {"orca": []})
    left = statexml.read(TB.profiles_dir() / builds.OWNER_EDITS)
    assert left["inapp"] == kept["inapp"] and left["notes"] == kept["notes"] and "orca_inapp" not in left
    # another PC takes over: the Orca part comes from the installed build, the Bambu Studio part stays
    TB.pair("b")
    builds.store_upload("live", io.BytesIO(TB.zip_of({"a.json": "{}"})), device_id="b", user_id="1")
    left = statexml.read(TB.profiles_dir() / builds.OWNER_EDITS)
    assert left["stamp"] == stamp and left["inapp"] == kept["inapp"] and "orca_inapp" in left
    assert builds.state_view("b")["installed"] is None
    builds.record_installed(stamp, "b", ["base", "orca"])
    assert not statexml.exists(TB.profiles_dir() / builds.OWNER_EDITS)


def test_names_before_and_after_a_report_without_names(both):
    stamp = _build(both)
    names = _names(stamp, "bambu_studio")
    builds.record_installed(stamp, "a", ["base"], {"base": names[:1]})
    builds.record_installed(stamp, "a")                     # an older PC sync: it wrote every preset
    assert "written" not in _installed() and _installed()["also_written"] == names[:1]
    builds.record_installed(stamp, "a", ["base"], {"base": names[1:2]})
    assert "written" not in _installed() and _installed()["also_written"] == sorted(names[:2])
    new = _build(both, 60, 1.31)
    builds.record_installed(new, "a", ["base"], {"base": []})
    assert _installed()["written"] == [] and "also_written" not in _installed()


# ---------- the owner's approvals ----------

def test_only_the_current_builds_report_settles_an_approval(both):
    first = _build(both)
    builds.record_installed(first, "a", ["base", "orca"])
    TB.tick()
    builds.store_upload("live", io.BytesIO(TB._live_zip_of(first)), device_id="a", user_id="1")
    builds.store_upload("orca_live", io.BytesIO(TBO._orca_live_zip_of(first)), device_id="a", user_id=TBO.OUSER)
    second = _build(both, 60, 1.31)
    third = _build(both, 120, 1.33)
    assert builds.apply_updates(all_=True, expect_stamp=third)["chosen"]
    approved = updates.accepted(TB.profiles_dir())
    names = _names(second, "bambu_studio")
    assert set(names) <= set(approved["base"])
    builds.record_installed(second, "a", ["base"], {"base": names})         # other values than the approved ones
    assert updates.accepted(TB.profiles_dir()) == approved
    builds.record_installed(third, "a", ["base"], {"base": names[:1], "orca": _names(third, "orca")})
    left = updates.accepted(TB.profiles_dir())
    assert left["base"] == {n: h for n, h in approved["base"].items() if n != names[0]}
    assert left["orca"] == approved["orca"]                 # `orca` was not among the trees


def test_an_approval_of_other_values_is_not_settled(both):
    stamp = _build(both)
    names = _names(stamp, "bambu_studio")
    updates.save_accepted(TB.profiles_dir(), {"base": {names[0]: "0" * 64}}, builds._write_json)
    builds.record_installed(stamp, "a", ["base"], {"base": names})
    assert updates.accepted(TB.profiles_dir())["base"] == {names[0]: "0" * 64}


# ---------- what the status says ----------

def test_an_orca_report_ends_a_reported_wait_and_failure(both):
    stamp = _build(both)
    builds.record_heartbeat("a", "error_crash", None, None)
    assert builds.status()["pc"]["failure"]["class"] == "error_crash"
    TB.tick()
    builds.record_installed(stamp, "a", ["orca"], {"orca": []})
    assert "failure" not in builds.status()["pc"]
    TB.tick()
    builds.record_heartbeat("a", "studio_running", None, "Orca Slicer")
    assert "waiting" in builds.status()["pc"]
    TB.tick()
    builds.record_installed(stamp, "a", ["orca"], {"orca": []})
    assert "waiting" not in builds.status()["pc"]


def test_the_route_passes_the_id_on(both):
    from starlette.testclient import TestClient
    from test_api_profiles import auth, put_zip, token

    from spoolwarden.api import create_app
    stamp = _build(both)
    TB.pair()
    pairing.make_cert("fkhost", [], config.paths().etc)
    tok = token()
    client = TestClient(create_app(sm=both))
    # the new PC claims the Hub with its first upload
    assert put_zip(client, tok, "live", TB.zip_of({"a.json": "{}"})).status_code == 200
    body = {"stamp": stamp, "trees": ["orca"], "written": {"orca": []}, "install_id": ID_A}
    first = client.post("/api/sync/installed", json=body, headers=auth(tok))
    assert first.status_code == 200, first.text
    again = client.post("/api/sync/installed", json=body, headers=auth(tok))
    assert again.json() == first.json() and _installed()["install_ids"] == [ID_A]
    state = client.get("/api/sync/state", headers=auth(tok)).json()
    assert state["installed_trees"] == {"base": None, "orca": state["installed"]} and "T" in state["installed"]["at"]
    bad = client.post("/api/sync/installed", json={**body, "install_id": "no"}, headers=auth(tok))
    assert bad.status_code == 400
    # the largest library fits: every preset of both slicers, each with the longest name a build gives
    names = [f"{n:05d}" + "x" * (builds.generate.MAX_FILE_NAME - 10) for n in range(builds.MAX_WRITTEN)]
    full = {"stamp": stamp, "trees": ["base", "orca"], "written": {"base": names, "orca": names}, "install_id": ID_B}
    assert client.post("/api/sync/installed", json=full, headers=auth(tok)).status_code == 200
    assert len(_installed()["orca_written"]) == builds.MAX_WRITTEN
    more = {**full, "written": {"orca": [*names, "one more"]}, "install_id": "c" * 32}
    assert client.post("/api/sync/installed", json=more, headers=auth(tok)).status_code == 400
    much = {**full, "written": {"orca": names * 3}, "install_id": "c" * 32}
    assert client.post("/api/sync/installed", json=much, headers=auth(tok)).status_code == 413


# ---------- the body of a report ----------

class Post:
    """One install report sent in chunks to the app itself, so that a test sees which of them the Hub reads."""

    def __init__(self, app, token, chunks, length=None, hold=None):
        self.app, self.chunks, self.hold = app, list(chunks), hold
        self.read, self.started, self.status, self.body = 0, anyio.Event(), None, b""
        headers = [(b"authorization", f"Bearer {token}".encode()), (b"content-type", b"application/json"),
                   (b"host", b"127.0.0.1")]
        if length is not None:
            headers.append((b"content-length", str(length).encode()))
        self.scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
                      "path": "/api/sync/installed", "raw_path": b"/api/sync/installed", "query_string": b"",
                      "root_path": "", "scheme": "https", "headers": headers, "client": ("127.0.0.1", 5), "server": ("127.0.0.1", 8710)}

    async def _receive(self):
        if not self.chunks:
            await anyio.sleep_forever()
        if self.read and self.hold is not None:
            self.started.set()
            await self.hold.wait()
        self.read += 1
        chunk = self.chunks.pop(0)
        return {"type": "http.request", "body": chunk, "more_body": bool(self.chunks)}

    async def _send(self, message):
        if message["type"] == "http.response.start":
            self.status = message["status"]
        self.body += message.get("body", b"")

    async def send(self):
        with anyio.fail_after(60):
            await self.app(self.scope, self._receive, self._send)
        return self.status


@pytest.fixture
def report(both):
    """(app, the sync PC's token, another paired device's token, the report of the current build as bytes)"""
    from starlette.testclient import TestClient
    from test_api_profiles import put_zip, token

    from spoolwarden.api import create_app
    stamp = _build(both)
    TB.pair()
    pairing.make_cert("fkhost", [], config.paths().etc)
    app, pc, phone = create_app(sm=both), token(), token()
    assert put_zip(TestClient(app), pc, "live", TB.zip_of({"a.json": "{}"})).status_code == 200
    names = [f"{n:05d}" + "x" * 100 for n in range(1000)]
    return app, pc, phone, json.dumps({"stamp": stamp, "trees": ["orca"], "written": {"orca": names}}).encode()


def test_another_devices_report_is_refused_before_it_is_read(report):
    app, pc, phone, data = report
    for length in (len(data), None):
        post = Post(app, phone, [data], length)
        assert anyio.run(post.send) == 409 and post.read == 0
    post = Post(app, pc, [data], len(data))
    assert anyio.run(post.send) == 200 and post.read == 1


def test_a_report_without_a_length_stops_at_the_limit(report):
    app, pc, _, _ = report
    post = Post(app, pc, [b"[" * (1 << 20)] * 20)
    assert anyio.run(post.send) == 413 and post.read == (profiles_api.INSTALLED_BODY_MAX >> 20) + 1


def test_one_large_report_is_read_at_a_time(report):
    app, pc, _, data = report
    small = json.dumps({**json.loads(data), "written": {"orca": []}}).encode()

    async def scenario():
        go_on = anyio.Event()
        first = Post(app, pc, [data[:70000], data[70000:]], len(data), go_on)
        others = [Post(app, pc, [data], length) for length in (len(data), None)]
        with anyio.fail_after(60):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(first.send)
                await first.started.wait()
                for post in others:
                    assert await post.send() == 503 and json.loads(post.body)["error"] == "busy"
                    assert post.read == 1                   # taken off the line, so the sender gets the answer
                assert await Post(app, pc, [small], len(small)).send() == 200
                go_on.set()
        assert first.status == 200
        assert await Post(app, pc, [data], len(data)).send() == 200      # the place is free again
    anyio.run(scenario)


def test_a_report_that_does_not_arrive_gives_its_place_back(report, monkeypatch):
    app, pc, _, data = report
    monkeypatch.setattr(profiles_api, "LARGE_REPORT_S", 0.2, raising=False)
    assert anyio.run(Post(app, pc, [data[:70000], data[70000:]], len(data), anyio.Event()).send) == 408
    assert anyio.run(Post(app, pc, [data], len(data)).send) == 200
