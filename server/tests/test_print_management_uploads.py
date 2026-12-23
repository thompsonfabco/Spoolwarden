"""Owner-scoped quarantine and audited download through the production API."""
import hashlib
import io
import stat
import sys
import zipfile
from uuid import uuid4

import pytest
from starlette.testclient import TestClient

from fakes.hub_settings import NATIVE
from spoolwarden import config
from spoolwarden.api import create_app
from spoolwarden.plugins.print_management import artifact_store
from test_print_management_ownership import _login

_LINUX_INTAKE = pytest.mark.skipif(  # Matches the intake's Linux-only gate in artifact_store._write_tx (503 elsewhere).
    sys.platform != "linux", reason="upload intake runs only on Linux")


@pytest.fixture
def uploads(pg_store, pg_role_conn, tmp_path, monkeypatch, request):
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _, alice = _login(cur, "upload-alice", "operator")
        _, bob = _login(cur, "upload-bob", "operator")
        _, viewer = _login(cur, "upload-viewer", "viewer")
    root = tmp_path / "state"
    root.mkdir(exist_ok=True)
    monkeypatch.setenv("FK_STATE", str(root))
    config.save({**NATIVE, "modules": {"server": True, "enterprise": True, "print_management": True},
                 "print_management": {"profile": getattr(request, "param", "manual_core")}})
    with TestClient(create_app(sm=object(), printers=object())) as client:
        def call(token, method, path, **kwargs):
            headers = kwargs.pop("headers", {})
            if token:
                headers["Authorization"] = "Bearer " + token
            return client.request(method, "/api/production/v1/" + path, headers=headers, **kwargs)
        yield call, owner, alice, bob, viewer


def declaration(data):
    return {"filename": "fixture.gcode", "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


@_LINUX_INTAKE
def test_upload_resume_and_audited_private_download(uploads):
    call, db, alice, bob, viewer = uploads
    data = b"; reference only\n; spool A\n"
    create = call(alice, "POST", "uploads", json=declaration(data))
    assert create.status_code == 201, create.text
    upload = "uploads/" + create.json()["upload_id"]
    chunk = upload + "/chunks"
    final = upload + "/finalize"
    missing = "uploads/" + str(uuid4())

    assert call(alice, "PUT", chunk, content=data[:10], headers={"Upload-Offset": "0"}).json()["offset"] == 10
    assert call(alice, "POST", final).status_code == 409
    for method, route, kwargs in (("PUT", "/chunks", {"content": data[10:], "headers": {"Upload-Offset": "10"}}),
                                  ("POST", "/finalize", {})):
        foreign = call(bob, method, upload + route, **kwargs)
        unknown = call(bob, method, missing + route, **kwargs)
        assert foreign.status_code == unknown.status_code == 404
        assert foreign.json() == unknown.json()
    assert call(alice, "PUT", chunk, content=data[10:], headers={"Upload-Offset": "11"}).status_code == 409
    second = call(alice, "PUT", chunk, content=data[10:], headers={"Upload-Offset": "10"})
    assert second.status_code == 200 and second.json()["offset"] == len(data)
    result = call(alice, "POST", final)
    assert result.status_code == 200, result.text
    assert call(alice, "POST", final, json={"cancel": True}).status_code == 409
    artifact_id = result.json()["artifact_id"]
    assert call(alice, "POST", final).json()["artifact_id"] == artifact_id
    artifact = "artifacts/" + artifact_id
    assert call(alice, "GET", artifact).json()["bytes"] == len(data)
    assert call(bob, "GET", artifact).status_code == 404
    assert call(bob, "GET", artifact + "/download").status_code == 404
    assert call(viewer, "GET", artifact + "/download").status_code == 403
    reply = call(alice, "GET", artifact + "/download")
    assert reply.status_code == 200 and reply.content == data
    assert db.execute("SELECT count(*) FROM production.artifact_access WHERE artifact_id=%s",
                      (artifact_id,)).fetchone() == (1,)
    for table in ("job", "attempt", "command_intent"):
        assert db.execute("SELECT count(*) FROM production." + table).fetchone() == (0,)


@_LINUX_INTAKE
def test_cancel_incomplete_upload_is_owned_idempotent_and_never_a_job_command(uploads):
    call, db, alice, bob, viewer = uploads
    data = b"; cancel this reference"
    declared = call(alice,"POST","uploads",json=declaration(data))
    assert declared.status_code == 201
    route = "uploads/" + declared.json()["upload_id"]
    assert call(alice,"PUT",route+"/chunks",content=data[:3],headers={"Upload-Offset":"0"}).status_code == 200
    cancel = {"cancel":True}
    assert call(None,"POST",route+"/finalize",json=cancel).status_code in (401,403)
    assert call(viewer,"POST",route+"/finalize",json=cancel).status_code == 403
    foreign = call(bob,"POST",route+"/finalize",json=cancel)
    unknown = call(bob,"POST","uploads/"+str(uuid4())+"/finalize",json=cancel)
    assert foreign.status_code == unknown.status_code == 404 and foreign.json() == unknown.json()
    for malformed in ({"cancel":1},{"cancel":"true"},{"cancel":False},{"cancel":True,"extra":1}):
        assert call(alice,"POST",route+"/finalize",json=malformed).status_code == 422
    for raw in (b'{"cancel":false,"cancel":true}', b'{"cancel":true,"cancel":false}'):
        reply = call(alice,"POST",route+"/finalize",content=raw,headers={"Content-Type":"application/json"})
        assert reply.status_code == 422
    assert db.execute("SELECT state,received FROM production.upload_session WHERE upload_id=%s",
                      (declared.json()["upload_id"],)).fetchone() == ("open",3)
    reply = call(alice,"POST",route+"/finalize",json=cancel)
    assert reply.status_code == 200 and reply.json()["state"] == "cancelled"
    assert call(alice,"POST",route+"/finalize",json=cancel).json() == reply.json()
    assert call(alice,"POST",route+"/finalize").status_code == 409
    assert call(alice,"PUT",route+"/chunks",content=data[3:],headers={"Upload-Offset":"3"}).status_code == 409
    for table in ("artifact", "job", "attempt", "command_intent"):
        assert db.execute("SELECT count(*) FROM production."+table).fetchone() == (0,)


@_LINUX_INTAKE
def test_drain_freezes_owner_upload_cancellation_until_manual_intake_resumes(uploads):
    call,db,alice,_,_ = uploads
    opened = call(alice,"POST","uploads",json=declaration(b"; incomplete"))
    assert opened.status_code == 201
    ident = opened.json()["upload_id"]
    cfg = config.load_raw()
    cfg["print_management"]["draining"] = True
    config.save(cfg)
    reply = call(alice,"POST","uploads/"+ident+"/finalize",json={"cancel":True})
    assert reply.status_code == 503 and reply.json()["error"] == "unavailable"
    assert db.execute("SELECT state,received FROM production.upload_session WHERE upload_id=%s",
                      (ident,)).fetchone() == ("open",0)


@_LINUX_INTAKE
def test_upload_rejects_invalid_or_oversize_payloads(uploads):
    call, db, alice, _, viewer = uploads
    data = b"; private\n"
    body = declaration(data)
    assert call(None, "POST", "uploads", json=body).status_code in (401, 403)
    assert call(viewer, "POST", "uploads", json=body).status_code == 403
    for change in ({"owner_id": "other"}, {"size": True}, {"filename": "../private.gcode"}, {"sha256": "bad"}):
        assert call(alice, "POST", "uploads", json={**body, **change}).status_code == 422
    assert call(alice, "POST", "uploads", content=b" " * 4097).status_code == 413
    result = call(alice, "POST", "uploads", json={**body, "sha256": "0" * 64})
    assert result.status_code == 201, result.text
    upload = "uploads/" + result.json()["upload_id"]
    chunk = upload + "/chunks"
    assert call(alice, "PUT", chunk, content=data).status_code == 422
    assert call(alice, "PUT", chunk, content=data, headers={"Upload-Offset": "-1"}).status_code == 422
    assert call(alice, "PUT", chunk, content=iter([b"a" * artifact_store.CHUNK_BYTES, b"x"]),
                headers={"Upload-Offset": "0"}).status_code == 413
    assert call(alice, "PUT", chunk, content=data, headers={"Upload-Offset": "0"}).status_code == 200
    assert call(alice, "POST", upload + "/finalize").status_code == 422
    assert db.execute("SELECT count(*) FROM production.artifact").fetchone() == (0,)


@_LINUX_INTAKE
def test_upload_reservations_follow_owner_quota_and_profile(uploads):
    call, db, alice, bob, _ = uploads
    body = declaration(b"; sample\n")
    assert call(alice, "POST", "uploads", json={**body, "project": "unassigned"}).status_code in (403, 404)
    for _ in range(4):
        response = call(alice, "POST", "uploads", json=body)
        assert response.status_code == 201, response.text
    assert call(alice, "POST", "uploads", json=body).status_code == 429
    assert call(bob, "POST", "uploads", json=body).status_code == 201
    assert db.execute("SELECT count(*) FROM production.upload_session").fetchone() == (5,)


@pytest.mark.parametrize("uploads", ["observe_only"], indirect=True)
def test_observe_only_refuses_upload_before_creating_state(uploads):
    call, db, alice, _, _ = uploads
    response = call(alice, "POST", "uploads", json=declaration(b"; sample\n"))
    assert response.status_code == 503 and response.json()["error"] == "unavailable"
    assert db.execute("SELECT count(*) FROM production.upload_session").fetchone() == (0,)

def _package(case):
    model = "<model/>"
    if case == "xml-entity":
        model = '<!DOCTYPE model [<!ENTITY label "sample">]><model>&label;</model>'
    elif case == "expansion":
        model = "<model>" + (" " * 131072) + "</model>"
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("3D/3dmodel.model", model)
        if case == "traversal":
            archive.writestr("../outside.model", b"<model/>")
        if case == "link":
            link = zipfile.ZipInfo("Metadata/plate_1.gcode")
            link.create_system = 3
            link.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(link, b"local-fixture")
        if case == "unknown-macro":
            archive.writestr("Metadata/plate_1.gcode", b"UNKNOWN_FIXTURE_MACRO\n")
    return stream.getvalue()


@pytest.mark.parametrize("case", ["traversal", "expansion", "xml-entity", "link", "unknown-macro"])
@_LINUX_INTAKE
def test_archive_policy_through_upload(uploads, case, tmp_path):
    call, db, alice, _, _ = uploads
    data = _package(case)
    result = call(alice, "POST", "uploads", json={**declaration(data), "filename": "fixture.3mf"})
    assert result.status_code == 201, result.text
    upload = "uploads/" + result.json()["upload_id"]
    assert call(alice, "PUT", upload + "/chunks", content=data, headers={"Upload-Offset": "0"}).status_code == 200
    response = call(alice, "POST", upload + "/finalize")
    if case == "unknown-macro":
        assert response.status_code == 200, response.text
        assert response.json()["disposition"] == "held"
        assert db.execute("SELECT quarantined FROM production.artifact_reference WHERE artifact_id=%s",
                          (response.json()["artifact_id"],)).fetchone() == (True,)
    else:
        assert response.status_code == 422, response.text
        assert db.execute("SELECT count(*) FROM production.artifact").fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM production.artifact_approval").fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM production.command_intent").fetchone() == (0,)
    assert not list(tmp_path.rglob("outside.model"))


@_LINUX_INTAKE
def test_quarantine_io_failure_returns_private_service_error(uploads, monkeypatch):
    call, db, alice, _, _ = uploads

    def inaccessible():
        raise PermissionError("private host filesystem path")

    monkeypatch.setattr(artifact_store, "_directories", inaccessible)
    response = call(alice, "POST", "uploads", json=declaration(b"; sample\n"))
    assert response.status_code == 503 and response.json() == {"error": "unavailable"}
    assert db.execute("SELECT count(*) FROM production.artifact").fetchone() == (0,)


@_LINUX_INTAKE
def test_a_file_too_large_to_check_in_time_says_so(uploads, monkeypatch):
    call, db, alice, _, _ = uploads

    def out_of_time(*_args):
        raise artifact_store.artifact_parser.InspectionTooLarge("artifact inspection time limit")

    monkeypatch.setattr(artifact_store.artifact_parser, "inspect_file", out_of_time)
    data = b"; sample\n"
    upload = "uploads/" + call(alice, "POST", "uploads", json=declaration(data)).json()["upload_id"]
    assert call(alice, "PUT", upload + "/chunks", content=data, headers={"Upload-Offset": "0"}).status_code == 200
    response = call(alice, "POST", upload + "/finalize")
    assert response.status_code == 422 and response.json()["error"] == "inspection_too_large"
    assert "too large for this Hub to check in time" in response.json()["message"]
    assert "sending the same file again may work" in response.json()["message"]
    assert db.execute("SELECT state FROM production.upload_session").fetchone() == ("rejected",)
    assert db.execute("SELECT count(*) FROM production.artifact").fetchone() == (0,)


@_LINUX_INTAKE
@pytest.mark.parametrize("late", [True, False], ids=["out-of-wall-time", "no-sandbox"])
def test_a_check_that_could_not_run_says_why_only_when_out_of_time(uploads, monkeypatch, late):
    call, _db, alice, _, _ = uploads
    parser = artifact_store.artifact_parser

    def unchecked(*_args):
        raise (parser.InspectionTimedOut if late else parser.ParserUnavailable)("not checked")

    monkeypatch.setattr(parser, "inspect_file", unchecked)
    data = b"; sample\n"
    upload = "uploads/" + call(alice, "POST", "uploads", json=declaration(data)).json()["upload_id"]
    assert call(alice, "PUT", upload + "/chunks", content=data, headers={"Upload-Offset": "0"}).status_code == 200
    response = call(alice, "POST", upload + "/finalize")
    assert response.status_code == 503 and response.json()["error"] == "inspection_unavailable"
    assert ("Send it again later" in response.json().get("message", "")) is late
