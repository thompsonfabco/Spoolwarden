"""Installation receipts update only the slicer snapshots that actually went in."""

from spoolwarden import config
from spoolwarden.profiles import builds, updates

import test_generate as TG
from test_api_profiles import auth, built, c, fk_env, put_zip, sm, token  # noqa: F401
from test_builds_orca import SV08, orca_system_zip


def _build(c, tok, sm):
    config.save({"placement": {"box_count": 2}, "slicer_printers": [SV08], "presets_orca": True})
    assert put_zip(c, tok, "system", orca_system_zip(), "?target=orca").status_code == 200
    return built(c, tok, sm)


def _report(c, tok, stamp, written):
    body = {"stamp": stamp, "trees": list(written), "written": written}
    return c.post("/api/sync/installed", json=body, headers=auth(tok))


def test_first_orca_install_does_not_create_a_bambu_snapshot(c, sm):
    tok = token()
    stamp = _build(c, tok, sm)
    response = _report(c, tok, stamp, {"orca": ["SV08"]})
    assert response.status_code == 200
    assert response.json() == {"installed": None, "orca_stamp": stamp}
    saved = builds._installed()
    assert saved["orca_stamp"] == stamp and saved["orca_written"] == ["SV08"]
    assert saved.get("stamp") is None and saved.get("at") is None and not saved.get("written")
    view = c.get("/api/sync/state", headers=auth(tok)).json()
    assert view["orca_stamp"] == stamp and view["installed"] is None
    assert builds.run_build(sm, now=TG.NOW + 60)["ok"]


def test_orca_install_preserves_bambu_recovery_and_pending_updates(c, sm):
    tok = token()
    stamp = _build(c, tok, sm)
    root = config.paths().state / "profiles"
    edits = {"stamp": None, "inapp": {"H2D": {"density": "1.2"}}, "notes": {"H2D": "keep"}}
    builds._write_json(root / "owner-edits.json", dict(edits, orca_inapp={}, orca_notes={}))
    builds._write_json(root / "live" / "meta.json", dict(builds.meta(), partial=stamp, orca_partial=stamp))
    updates.save_accepted(root, {"base": {"H2D": "a"}, "orca": {"SV08": "b"}}, builds._write_json)

    assert _report(c, tok, stamp, {"orca": ["SV08"]}).status_code == 200
    assert builds.meta()["partial"] == stamp and "orca_partial" not in builds.meta()
    assert builds._owner_edits() == edits
    assert updates.accepted(root) == {"base": {"H2D": "a"}, "orca": {}}


def test_single_tree_reports_preserve_the_other_snapshot(c, sm):
    tok = token()
    first = _build(c, tok, sm)
    second = builds.run_build(sm, now=TG.NOW + 60)["stamp"]
    assert second != first
    assert _report(c, tok, first, {"base": ["H2D"], "orca": ["SV08"]}).status_code == 200
    both = builds._installed()
    assert both["stamp"] == both["orca_stamp"] == first
    assert both["written"] == ["H2D"] and both["orca_written"] == ["SV08"]

    assert _report(c, tok, second, {"orca": ["SV08 new"]}).status_code == 200
    updated = builds._installed()
    assert updated["orca_stamp"] == second and updated["orca_written"] == ["SV08 new"]
    for key in ("stamp", "at", "written"):
        assert updated[key] == both[key]
    view = c.get("/api/sync/state", headers=auth(tok)).json()
    assert view["orca_stamp"] == second and view["installed"]["stamp"] == first

    assert _report(c, tok, second, {"base": ["H2D new"]}).status_code == 200
    final = builds._installed()
    assert final["stamp"] == second and final["written"] == ["H2D new"]
    for key in ("orca_stamp", "orca_at", "orca_written"):
        assert final[key] == updated[key]


def test_orca_receipt_for_base_only_build_cannot_change_status(c, sm):
    tok = token()
    stamp = built(c, tok, sm)
    assert _report(c, tok, stamp, {"base": ["H2D"]}).status_code == 200
    before = builds._installed()
    rejected = _report(c, tok, stamp, {"orca": ["SV08"]})
    assert rejected.status_code == 400 and rejected.json()["error"] == "bad_request"
    assert builds._installed() == before
