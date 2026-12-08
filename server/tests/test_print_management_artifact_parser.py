"""Focused coverage for the bounded quarantine parser and its inert reference policy."""
import io
import subprocess
import sys
import zipfile

import pytest

from spoolwarden.plugins.print_management import artifact_parser


def _bundle(extra=None):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("3D/3dmodel.model", "<model/>")
        for key, data in (extra or {}).items():
            archive.writestr(key, data)
    out.seek(0)
    return out


@pytest.mark.skipif(sys.platform != "linux", reason="the constrained worker is Linux-only")
def test_reference_and_execution_are_distinct():
    inert = artifact_parser.inspect_file(io.BytesIO(b"; local reference only\n"), "sample.gcode")
    assert (inert["disposition"], inert["reason"]) == ("validated", "inert_comment_reference")
    for line in (b"UNQUALIFIED_MACRO\n", b"G90\n", b"; local reference\nM105\n"):
        evidence = artifact_parser.inspect_file(io.BytesIO(line), "sample.gcode")
        assert evidence["disposition"] == "held"
        assert evidence["reason"] == "executable_policy_unqualified"
        assert evidence["policy_revision"] == 1


@pytest.mark.skipif(sys.platform != "linux", reason="the constrained worker is Linux-only")
def test_3mf_source_attachment_stays_held():
    result = artifact_parser.inspect_file(_bundle(), "model.3mf")
    assert result["format"] == "3mf"
    assert result["disposition"] == "held"


@pytest.mark.parametrize("member", ["../", "/document", "3D/private.note", "a\\b", "3d/3dMODEL.model"])
def test_rejects_unexpected_and_ambiguous_inventory(member):
    with pytest.raises(ValueError):
        artifact_parser._archive(_bundle({member: ""}))


def test_structure_and_expansion_budgets(monkeypatch):
    monkeypatch.setattr(artifact_parser, "_MAX_MEMBER", 2)
    with pytest.raises(ValueError, match="expansion"):
        artifact_parser._archive(_bundle())
    monkeypatch.setattr(artifact_parser, "_MAX_ENTRIES", 1)
    with pytest.raises(ValueError, match="entry limit"):
        artifact_parser._archive(_bundle())


def test_symlink_metadata_is_rejected():
    import stat

    bundle = _bundle()
    entry = zipfile.ZipInfo("metadata/plate_1.gcode")
    entry.create_system = 3
    entry.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(bundle, "a") as archive:
        archive.writestr(entry, b"")
    bundle.seek(0)
    with pytest.raises(ValueError, match="invalid archive entry"):
        artifact_parser._archive(bundle)


def test_no_dtd_or_external_relationships():
    for xml in (b"<!DOCTYPE model><model/>", b'<Relationship TargetMode="External"/>'):
        with pytest.raises(ValueError, match="unsafe XML"):
            artifact_parser._xml(io.BytesIO(xml))


def test_read_errors_and_record_bounds():
    for data in (b"", b";" + b"a"*8193, b"; split\rcommand\n", b"\x00"):
        with pytest.raises(ValueError):
            artifact_parser._gcode(io.BytesIO(data))


@pytest.mark.skipif(sys.platform != "linux", reason="POSIX file descriptors")
def test_quarantine_descriptor_is_reused_read_only(tmp_path, monkeypatch):
    source = tmp_path / "sample.gcode"
    source.write_bytes(b"; fixture\\n")
    def unexpected_copy(*args, **kwargs):
        pytest.fail("a seekable quarantine input must not allocate a staging copy")
    monkeypatch.setattr(artifact_parser.tempfile, "NamedTemporaryFile", unexpected_copy)
    with source.open("rb") as stream:
        with artifact_parser._source(stream) as received:
            assert received.fileno() == stream.fileno()
            assert received.read() == source.read_bytes()
        assert stream.tell() == 0


def test_unsupported_format_or_platform_fails_closed(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(artifact_parser.ParserUnavailable):
        artifact_parser.inspect_file(io.BytesIO(b";"), "x.gcode")


def test_unsupported_intake_host_refuses_before_disk_and_database(monkeypatch):
    from spoolwarden.plugins.print_management import artifact_store

    monkeypatch.setattr(sys, "platform", "win32")
    def unexpected(*args, **kwargs):
        pytest.fail("unsupported intake must not open storage")
    monkeypatch.setattr(artifact_store, "_directories", unexpected)
    monkeypatch.setattr(artifact_store.service, "require_capability", unexpected)
    with pytest.raises(artifact_store.UploadError) as refused:
        artifact_store.create(None,size=1,sha256="0"*64,filename="sample.gcode")
    assert refused.value.status == 503
    artifact_store.sweep_expired()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux seccomp fixture")
def test_worker_denies_new_file_and_socket(tmp_path):
    import os

    sentinel = tmp_path / "harmless"
    sentinel.write_bytes(b"local")
    # Request only an existing harmless fixture and an unconnected socket after the filter loads.
    probe = """
import os, runpy, socket, sys
module = runpy.run_path(sys.argv[1])
module['_sandbox']()
for operation in (lambda: os.open(sys.argv[2], os.O_RDONLY), socket.socket):
    try:
        operation()
    except PermissionError:
        continue
    sys.exit(3)
"""
    child = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", probe, artifact_parser.__file__, str(sentinel)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=8, env={"LD_LIBRARY_PATH": os.path.join(sys.base_prefix, "lib")})
    assert child.returncode == 0

