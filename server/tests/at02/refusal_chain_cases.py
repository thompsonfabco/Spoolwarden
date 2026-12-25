"""External Linux HOME fixture. Not a second run of the endpoint selectors."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import xml.etree.ElementTree as ET

import test_t02_endpoint_decisions as prior
from test_t02_endpoint_decisions import inventory  # retained synthetic inventory only

CLASS = "com.thompsonfabco.spoolwarden.net.RefusalChainTest"  # the Android test that this case runs through Gradle
PUBLIC = dict(reason="sealed_source", mode="HOME",  # what a sealed store tells a client, to the byte of the message
              message="This store's content has moved to PostgreSQL; it is sealed.",
              action="use the verified target: this store has moved to PostgreSQL")


def snapshot(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT id,payload FROM spool ORDER BY id").fetchall()
        edits = db.execute("SELECT grams FROM observed_update ORDER BY rowid").fetchall()
    return rows, edits


def test_android_chain(inventory, monkeypatch):
    assert os.name == "posix" and prior.dm.read_mode().mode == prior.dm.HOME
    android = Path.cwd().parent / "android"
    test = android / "app/src/test/java/com/thompsonfabco/spoolwarden/net/RefusalChainTest.kt"
    assert test.is_file()
    reports = android / "app/build/test-results/testDebugUnitTest"
    assert not reports.exists()
    seal = prior.dm.seal_path(inventory)
    assert not seal.exists()
    errors = prior._track_edits(inventory, "seal", monkeypatch)
    initial = snapshot(inventory)
    assert len(initial[0]) == 1 and initial[1] == []
    native, wire = prior._observe(inventory)
    # Same test-only synthetic peer as the approved endpoint fixture. No persistent registration.
    monkeypatch.setattr(prior.pairing, "authorize", lambda token, client=None:
                        ("test-phone", None) if token == "synthetic" else None)
    with prior._listen(native) as service:
        url = str(service.base_url).rstrip("/")
        monkeypatch.setattr(prior.inventory_backends, "NATIVE_URL", url)
        prior.config.save({**prior.native_at(url), "modules": {"server": True, "enterprise": False}})
        generation = prior.inventory_identity.authority_id(prior.config.load())
        attempts, withheld = prior._intercept_patch(inventory, "seal", monkeypatch, url)
        app = prior._hub()
        methods, results = [], []
        expected = ["GET", "PATCH", "GET", "PATCH", "GET"]

        async def observe(scope, receive, send):
            if scope["type"] != "http":
                return await app(scope, receive, send)
            method = scope["method"]
            methods.append(method)
            assert scope["path"] == prior.API and methods == expected[:len(methods)]
            n = len(methods)
            if n == 3:
                assert seal.is_file() and snapshot(inventory) == initial
                seal.unlink()  # synthetic test fault withdrawal only
            messages = []

            async def capture(message):
                messages.append(message)

            await app(scope, receive, capture)
            head = messages[0]
            status = head["status"]
            body = json.loads(b"".join(m.get("body", b"") for m in messages[1:]))
            if n == 2:
                assert status == 503 and dict(head["headers"])[b"cache-control"] == b"no-store"
                assert body == dict(PUBLIC, error="datastore_refused")
                assert snapshot(inventory) == initial
            else:
                assert status == 200
                grams = 300 if n < 4 else 260
                assert body["spool"]["id"] == 1
                assert body["spool"]["remaining_weight"] == body["view"]["remaining_g"] == grams
                if n == 4:
                    assert body["dry"] is False and body["before"]["remaining_g"] == 300
                    assert snapshot(inventory)[1] == [(260,)]
            results.append(status)
            print("HUB", n, method, status, body.get("reason"), body.get("action"), flush=True)
            for message in messages:
                await send(message)

        with prior._listen(observe) as hub:
            assert hub.base_url.host == "127.0.0.1"
            env = dict(os.environ, W4_LOOPBACK_PORT=str(hub.base_url.port))
            cmd = ["bash", "gradlew", "--offline", "--no-daemon", "--no-build-cache",
                   "--console=plain", "--max-workers=1", ":app:testDebugUnitTest",
                   "--tests", CLASS + ".refusalThenReadback"]
            run = subprocess.run(cmd, cwd=android, env=env, timeout=600)
        print("HUB summary", methods, results, "native attempts", attempts, flush=True)
        assert methods == expected and results == [200, 503, 200, 200, 200]
        assert attempts == [280, 260] and not withheld and not errors
        patches = [r for r in wire if r[3] == "PATCH"]
        assert len(patches) == 2
        refused, saved = patches
        assert refused[0] == saved[0] == "/api/v1/spool/1"
        assert refused[1] == 503 and refused[4] == b"no-store"
        assert json.loads(refused[2]) == dict(PUBLIC, code="datastore_refused")
        assert saved[1] == 200 and json.loads(saved[2])["remaining_weight"] == 260
        print("NATIVE", refused[1], PUBLIC["reason"], PUBLIC["action"], saved[1])
        prior._reopen(inventory, generation, 260, [260])
        assert run.returncode == 0
        report, = reports.glob("TEST-*.xml")
        suite = ET.parse(report).getroot()
        case, = suite.iter("testcase")
        assert case.get("classname") == CLASS and case.get("name") == "refusalThenReadback"
        assert not any(c.tag in {"skipped", "failure", "error"} for c in case)
        observations = [s for s in suite.findtext("system-out", "").splitlines() if s.startswith("W4 ")]
        print("ANDROID", observations)
        assert observations == ["W4 read 300.0", "W4 refused sealed_source | " + PUBLIC["action"],
                                "W4 read 300.0", "W4 uncertain offline", "W4 read 260.0",
                                "W4 complete GET PATCH GET PATCH GET"]

