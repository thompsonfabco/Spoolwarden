"""Later builds go in after the Hub refused an install report, and the owner's edit stays.

The real PC client and installer talk HTTPS to a Hub that runs in its own process. `older` = a Hub that refuses the
report of an Orca Slicer only install and has no record per slicer. SPOOLWARDEN_OLDER_HUB names a checkout of an older
release; its own code is then the older Hub (without it, this Hub answers as the older one did).
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve()  # this tests folder, for loading a sibling test module
REPO = HERE.parents[2]  # repository root, for the pc-sync sources
REPLY = "HUB "                      # starts each answer line of the Hub process
MAX_BODY = 64 << 10                 # the older Hub's limit of an install report
RUN_EVERY = 600                     # seconds between two runs of the PC's scheduled task


# ---------- the Hub process ----------

def _as_older(app):
    """This Hub as the older one answered: no Orca-only report, at most MAX_BODY of it, one install record."""
    async def older(scope, receive, send):
        path = scope.get("path")
        if path not in ("/api/sync/installed", "/api/sync/state"):
            return await app(scope, receive, send)
        from starlette.requests import Request
        from starlette.responses import JSONResponse
        body = await Request(scope, receive).body()
        if path.endswith("installed"):
            if len(body) > MAX_BODY:
                return await JSONResponse({"error": "too_large", "message": "too large"}, 413)(scope, receive, send)
            if "base" not in (json.loads(body).get("trees") or ["base"]):
                return await JSONResponse({"error": "bad_request", "message": "trees"}, 400)(scope, receive, send)
        sent = []

        async def again():
            return {"type": "http.request", "body": body, "more_body": False}

        async def keep(message):
            sent.append(message)
        await app(scope, again, keep)
        data = b"".join(m.get("body", b"") for m in sent)
        if path.endswith("state") and sent[0]["status"] == 200:
            data = json.dumps({k: v for k, v in json.loads(data).items() if k != "installed_trees"}).encode()
        return await JSONResponse(json.loads(data), sent[0]["status"])(scope, receive, send)
    return older


def _hub(tree: Path, older: bool) -> None:
    sys.path[:0] = [str(tree / "server"), str(tree / "server" / "tests")]
    import test_generate
    import test_generate_orca
    from fakes import serving
    from spoolwarden import config, library, pairing
    from spoolwarden.api import create_app
    from spoolwarden.bridge import registry
    from spoolwarden.profiles import builds
    from test_builds import SUNLU, FakeSm
    etc = config.paths().etc
    library.load = test_generate.make_lib
    inventory = FakeSm(SUNLU)
    if not (etc / "cert.pem").exists():
        pairing.make_cert("hub", [], etc)
        registry.upsert(registry.Printer("S1", "H2D", "O1D", "10.0.0.5", "", True))
    app = create_app(sm=inventory)
    running = serving.start(_as_older(app) if older else app, ssl_certfile=str(etc / "cert.pem"),
                            ssl_keyfile=str(etc / "key.pem"), lifespan="off")

    def printers(count, label):
        rows = [dict(test_generate_orca.SV08, name=f"Sovol {n}", label=f"{label} {n}") for n in range(count)]
        config.save({"placement": {"box_count": 2}, "slicer_printers": rows})

    def build():
        result = builds.run_build(inventory)
        return {"ok": result["ok"], "stamp": result["stamp"], "error": result.get("error")}

    def preset(stamp, name):
        path = config.paths().state / "profiles" / "builds" / stamp / "orca" / f"{name}.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None

    def density(value):
        for row in inventory.filaments:
            row["density"] = value

    def updates():
        return {row["name"]: [row["keys"], row["accepted"]] for row in builds.updates_view()["updates"]}

    actions = {"printers": printers, "density": density, "updates": updates,
               "accept": lambda: len(builds.apply_updates(all_=True)["chosen"]), "build": build, "preset": preset,
               "code": lambda kind: pairing.issue(kind).code, "redeem": pairing.redeem_code}
    print(REPLY + json.dumps(running.port), flush=True)
    for line in sys.stdin:
        name, *args = json.loads(line)
        print(REPLY + json.dumps(actions[name](*args)), flush=True)
    running.stop()


if __name__ == "__main__":
    _hub(Path(sys.argv[1]), sys.argv[2] == "older")
    sys.exit()


# ---------- the PC and the scenarios ----------

import io  # noqa: E402
import time  # noqa: E402

import pytest  # noqa: E402
import test_generate_orca as TGO  # noqa: E402
from test_pcsync_e2e import LID, _fake_appdata, sunlu, system_copy  # noqa: E402,F401  (the first is a fixture for every test)

from sw_sync import __main__ as cli  # noqa: E402
from sw_sync import client, installer, store, studio, sync, sync_io  # noqa: E402

sys.path.insert(0, str(REPO / "pc-sync" / "tests"))
import orca_fixture  # noqa: E402
import studio_fixture  # noqa: E402

EDITED = "SUNLU PLA+ 2.0 @SV08 MAX no. 0 0.4"      # the Orca Slicer preset the owner edits
DELETED = "SUNLU PLA+ 2.0 @SV08 MAX no. 0 1.0"     # the one the owner deletes
KEY = "nozzle_temperature"              # what the owner changes
VALUE = ["233"]                         # to this
LABEL = "SV08 MAX no."                  # the printers' name in the presets, before their number
FULL = 170                              # printers: 510 Orca Slicer presets
LONG = "Sovol SV08 MAX " + "in the long row " * 7 + "no."      # with this name their report is over the older 64 KB limit
LONG_NAMES = pytest.mark.skipif(os.name == "nt", reason="a preset file of 150 characters under the test folder is over the 260-character path limit of Windows")   # the tests whose presets carry LONG


class Hub:
    """The Hub process; `older` = the older release (or this Hub answering like it)."""

    def __init__(self, root: Path, older: bool):
        env = dict(os.environ)
        for part in ("etc", "state", "opt"):
            (root / part).mkdir(parents=True, exist_ok=True)
            env[f"SPOOLWARDEN_{part.upper()}"] = str(root / part)
        real = os.environ.get("SPOOLWARDEN_OLDER_HUB") if older else None
        self.log = open(root / "hub.log", "a", encoding="utf-8")
        self.process = subprocess.Popen([sys.executable, str(HERE), real or str(REPO), "older" if older and not real else "now"],
                                        env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log, text=True)
        self.port = self._answer()

    def _answer(self):
        for line in self.process.stdout:
            if line.startswith(REPLY):
                return json.loads(line[len(REPLY):])
        raise AssertionError(f"the Hub process ended: {Path(self.log.name).read_text(encoding='utf-8')[-3000:]}")

    def __call__(self, *command):
        self.process.stdin.write(json.dumps(command) + "\n")
        self.process.stdin.flush()
        return self._answer()

    def build(self) -> str:
        result = self("build")
        assert result["ok"], result
        return result["stamp"]

    def stop(self) -> None:
        self.process.stdin.close()
        self.process.stdout.read()
        assert self.process.wait(timeout=30) == 0
        self.log.close()


class Pc:
    """A PC with Orca Slicer and Bambu Studio; counts what it asks the Hub for."""

    def __init__(self, root: Path, hub: Hub, monkeypatch):
        self.dirs, self.now, self.asked, self.downloads = store.data_dirs(root / "local"), time.time(), 0, 0
        appdata = root / "pc"
        self.bambu = studio_fixture.make(appdata, system_src=system_copy(root))
        self.orca = orca_fixture.make(appdata, install=root / "pf", opc=orca_fixture.opc_blob(orca_fixture.LIBRARY),
                                      system={f"{name}.json": cfg for name, cfg in TGO.orca_bbl().items()})
        self.dirs.ensure()
        monkeypatch.setattr(sys, "stdin", io.StringIO(f"127.0.0.1:{hub.port}\ny\n{hub('code', 'pc')}\n"))
        assert cli.cmd_pair(self.dirs) == 0
        self.connect(hub)

    def connect(self, hub: Hub) -> None:
        """(Re)connect: an updated Hub process has another port."""
        self.client = client.Client({**store.load_config(self.dirs), "port": hub.port}, store.load_token(self.dirs))
        rebuild, build = self.client.rebuild, self.client.build

        def counted_rebuild(*args):
            self.asked += 1
            return rebuild(*args)

        def counted_build(*args):
            self.downloads += 1
            return build(*args)
        self.client.rebuild, self.client.build = counted_rebuild, counted_build

    def run(self, after: float = RUN_EVERY) -> str:
        self.now += after
        return sync.run_once(self.client, self.bambu, self.dirs, running=lambda: False, now=self.now, orca=self.orca,
                             orca_running=lambda: False)

    def read(self, name: str) -> dict | None:
        path = self.orca.user_filament / f"{name}.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None

    def edit(self, name: str = EDITED, value=VALUE) -> None:
        (self.orca.user_filament / f"{name}.json").write_text(json.dumps({**self.read(name), KEY: value}), encoding="utf-8")

    def held(self) -> list[dict]:
        return sync_io.held_reports(sync_io.load_state(self.dirs))


@pytest.fixture
def start(tmp_path, monkeypatch):
    """start(older, both, printers) -> (hub, pc) with the first build installed; start.hub(older) restarts the Hub."""
    hubs = []

    def hub(older):
        if hubs:
            hubs.pop().stop()
        hubs.append(Hub(tmp_path / "hub", older))
        return hubs[-1]

    def started(older, both, printers, label=LABEL):
        running = hub(older)
        running("printers", printers, label)
        pc = Pc(tmp_path, running, monkeypatch)
        assert pc.run() == "uploaded"
        if not both:
            pc.bambu = None             # removed after the first upload: the Hub has its system presets
        running.build()
        assert pc.run() == "installed"
        assert pc.read(EDITED.replace(LABEL, label)).get(KEY) != VALUE
        return running, pc
    started.hub = hub
    yield started
    for running in hubs:
        running.process.kill()
        running.process.wait()
        running.log.close()


def test_older_hub(start):
    hub, pc = start(True, False, 3)                     # one deleted preset of three would count as an app reset
    assert [row["trees"] for row in pc.held()] == [["orca"]]
    asked = pc.asked
    pc.edit()
    (pc.orca.user_filament / f"{DELETED}.json").unlink()
    assert pc.run() == "rebuild_requested"
    outcomes = []
    for count in range(4, 15):                          # 11 builds, each with a new printer's presets
        hub("printers", count, LABEL)
        stamp = hub.build()
        assert hub("preset", stamp, EDITED).get(KEY) != VALUE       # this Hub cannot know the edit
        outcomes.append(pc.run())
        assert pc.read(EDITED)[KEY] == VALUE and pc.read(DELETED) is None
        assert pc.read(f"SUNLU PLA+ 2.0 @SV08 MAX no. {count - 1} 0.4"), (outcomes, count)
    assert outcomes == ["installed"] * 11
    downloads = pc.downloads
    for _ in range(6 * 3600 // RUN_EVERY):              # six hours; the Hub builds whenever it is asked
        before = pc.asked
        pc.run()
        if pc.asked > before:
            hub.build()
    assert pc.asked == asked + 1 and pc.downloads == downloads
    assert pc.read(EDITED)[KEY] == VALUE and pc.read(DELETED) is None

    other = "SUNLU PLA+ 2.0 @SV08 MAX no. 1 0.4"                   # another edit: one more build is asked for, and no more
    pc.edit(other)
    for _ in range(12):
        before = pc.asked
        pc.run()
        if pc.asked > before:
            hub.build()
    assert pc.asked == asked + 2 and pc.read(other)[KEY] == VALUE

    hub = start.hub(False)                              # the Hub is updated: it takes the report, then knows the edits
    pc.connect(hub)
    pc.run()
    assert not pc.held()
    hub("printers", 15, LABEL)
    stamp = hub.build()
    assert hub("preset", stamp, EDITED)[KEY] == VALUE and hub("preset", stamp, other)[KEY] == VALUE
    assert hub("preset", stamp, DELETED) is None
    assert pc.run() == "installed"
    state = sync_io.load_state(pc.dirs)
    assert not installer.read_record(pc.dirs)["edits"] and "unknown_installs" not in state and not pc.held()
    assert pc.read(EDITED)[KEY] == VALUE and pc.read(other)[KEY] == VALUE and pc.read(DELETED) is None


def test_a_build_that_never_comes_is_asked_for_once(start):
    hub, pc = start(True, False, 1)
    asked = pc.asked
    pc.edit()
    outcomes = [pc.run() for _ in range(6 * 3600 // RUN_EVERY)]
    assert pc.asked == asked + 1 and outcomes[0] == "rebuild_requested" and outcomes[-1] == "up_to_date"


def _bambu_parent(hub, pc) -> None:
    """The line gets a Bambu Studio parent from a paired phone, so that the builds have Bambu Studio presets too."""
    phone = client.Client({**store.load_config(pc.dirs), "port": hub.port}, hub("redeem", hub("code", "phone")))
    phone._request("PATCH", f"/api/profiles/lines/{LID}", b'{"bambu_parent": "Generic PLA"}', "application/json")


@LONG_NAMES
@pytest.mark.parametrize("both", [False, True], ids=["orca", "both"])
def test_large_library(start, both):
    hub, pc = start(False, both, FULL, LONG)
    if both:
        _bambu_parent(hub, pc)
        hub.build()
        assert pc.run() == "installed" and (pc.bambu.user_filament / "base" / f"{sunlu('0.4')}.json").is_file()
    names = [path.stem for path in pc.orca.user_filament.glob("*.json")]
    assert len(names) >= 3 * FULL and len(json.dumps(names)) > MAX_BODY
    assert not pc.held()
    edited = EDITED.replace(LABEL, LONG)
    pc.edit(edited)
    assert pc.run() == "rebuild_requested"
    hub("printers", FULL + 1, LONG)
    stamp = hub.build()
    assert hub("preset", stamp, edited)[KEY] == VALUE
    assert pc.run() == "installed" and not pc.held()
    assert pc.read(f"SUNLU PLA+ 2.0 @{LONG} {FULL} 0.4") and pc.read(edited)[KEY] == VALUE


@LONG_NAMES
def test_large_library_with_an_older_hub(start):
    """Its limit refuses the report of both slicers, so it knows neither install: edits in both stay."""
    hub, pc = start(True, True, 1)
    _bambu_parent(hub, pc)
    hub("printers", FULL, LONG)
    hub.build()
    assert pc.run() == "installed" and pc.held()[-1]["trees"] == ["base", "orca"] and "413" in pc.held()[-1]["error"]
    bambu = pc.bambu.user_filament / "base" / f"{sunlu('0.4')}.json"
    bambu.write_text(json.dumps({**json.loads(bambu.read_text(encoding="utf-8")), KEY: VALUE}), encoding="utf-8")
    edited = EDITED.replace(LABEL, LONG)
    pc.edit(edited)
    asked = pc.asked
    assert pc.run() == "rebuild_requested"
    for count in (FULL + 1, FULL + 2):
        hub("printers", count, LONG)
        hub.build()
        assert pc.run() == "installed" and pc.read(f"SUNLU PLA+ 2.0 @{LONG} {count - 1} 0.4")
        assert pc.read(edited)[KEY] == VALUE and json.loads(bambu.read_text(encoding="utf-8"))[KEY] == VALUE
        pc.run()
    assert pc.asked == asked + 1


# ---------- the Bambu Studio folder changes while an Orca Slicer update waits ----------

PLAIN = "SUNLU PLA+ 2.0 @SV08 MAX no. 0 0.6"       # an Orca Slicer preset the owner never touches


def _density(pc, name=PLAIN):
    return float(pc.read(name)["filament_density"][0])


@pytest.mark.parametrize("proof", [True, False], ids=["proof", "no proof"])
@pytest.mark.parametrize("older", [False, True], ids=["hub", "older hub"])
def test_another_bambu_folder_while_an_update_waits(start, tmp_path, older, proof):
    """Without a `proof` (the snapshot is lost) the old values and the edit stay until the owner accepts the update."""
    hub, pc = start(older, True, 3)
    _bambu_parent(hub, pc)
    for value in (1.24, 1.3):
        hub("density", value)
        hub.build()
        assert pc.run() == "installed"
        if value == 1.24:
            hub("accept")
            pc.run()
        assert _density(pc) == 1.24
    assert "filament_density" in hub("updates")[PLAIN][0]
    pc.edit()
    pc.run()
    if not proof:
        shutil.rmtree(pc.dirs.installed)
    pc.bambu = studio_fixture.make(tmp_path / "pc", variant="BambuStudio", system_src=system_copy(tmp_path / "other"))
    pc.run()                                            # the first sync of the other folder
    pc.run()                                            # the Hub forgot Orca Slicer's presets too: sent again
    for value in (1.35, 1.4):
        hub("density", value)
        stamp = hub.build()
        pc.run()
        assert _density(pc) == (1.24 if value == 1.35 else 1.35)
        assert (pc.read(EDITED).get(KEY) == VALUE) is (proof or value == 1.35)
        assert float(hub("preset", stamp, PLAIN)["filament_density"][0]) == value
        assert "filament_density" in hub("updates")[PLAIN][0]       # offered to the owner
        assert hub("accept") > 0
        pc.run()
        assert _density(pc) == _density(pc, EDITED) == value and (pc.read(EDITED).get(KEY) == VALUE) is proof
