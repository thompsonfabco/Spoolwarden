"""Focused coverage for the bounded quarantine parser and its inert reference policy."""
import io
import random
import re
import signal
import subprocess
import sys
import zipfile

import pytest

from spoolwarden.plugins.print_management import artifact_parser


def _bundle(extra=None, compression=zipfile.ZIP_STORED):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression) as archive:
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



def _line_by_line_gcode(source):
    """The check as it was, one record at a time: the block check must give the same answer."""
    any_record = False
    executable = False
    while line := source.readline(8192 + 1):
        if len(line) > 8192 or not re.fullmatch(rb"[\t\r\n -~]*\Z", line):
            raise ValueError("invalid G-code")
        line = line.removesuffix(b"\n").removesuffix(b"\r")
        if b"\r" in line:
            raise ValueError("invalid G-code")
        line = line.strip()
        if line:
            any_record = True
            executable |= not line.startswith(b";")
    if not any_record:
        raise ValueError("empty G-code")
    return executable


def _answer(check, data):
    try:
        return check(io.BytesIO(data))
    except ValueError as exc:
        return str(exc)


# Pieces that random records are made of: every byte class and line ending the check tells apart.
_PIECES = [b"G1 X1.5", b"M105", b"; note", b";", b" ", b"\t", b"\n", b"\n", b"\n", b"\r\n", b"\r\n", b"\r",
           b"a" * 40, b"\x00", b"\x0b", b"\x0c", b"\x7f", b"\xc3\xa9", b"~"]
# The pieces of a file that is accepted, so that many random cases pass the whole check.
_GOOD_PIECES = [b"G1 X1.5", b"; note", b" ", b"\t", b"\n", b"\n", b"\r\n", b";"]


def test_block_check_matches_line_check_at_every_cut(monkeypatch):
    chooser = random.Random(59)
    outcomes = set()
    for number in range(6000):
        pieces = _GOOD_PIECES if number % 2 else _PIECES
        data = b"".join(chooser.choice(pieces) for _ in range(chooser.randrange(0, 14)))
        if number % 5 == 0:
            data += chooser.choice((b"\r", b"\r\r", b"\n", b"  ", b""))
        expected = _answer(_line_by_line_gcode, data)
        outcomes.add(expected)
        for block in range(1, min(len(data), 48) + 2):
            monkeypatch.setattr(artifact_parser, "_GCODE_BLOCK", block)
            assert _answer(artifact_parser._gcode, data) == expected, (data, block)
    assert outcomes == {True, False, "invalid G-code", "empty G-code"}


def test_block_check_matches_line_check_at_the_line_limit(monkeypatch):
    cases = []
    for length in (8189, 8190, 8191, 8192, 8193, 8194, 16384, 24600):
        for lead in (b"", b"G1\n", b";x\r\n" * 3):
            for body in (b"a" * length, b";" + b"a" * (length - 1), b" " * length, b" " * (length - 1) + b"G"):
                for end in (b"", b"\n", b"\r\n", b"\r", b"\nG1\n", b"\n\x00\n"):
                    cases.append(lead + body + end)
    expected = [_answer(_line_by_line_gcode, data) for data in cases]
    assert {True, False, "invalid G-code", "empty G-code"} == set(expected)
    for block in (4095, 8191, 8192, 8193, 8194, 256 * 1024):
        monkeypatch.setattr(artifact_parser, "_GCODE_BLOCK", block)
        for data, answer in zip(cases, expected):
            assert _answer(artifact_parser._gcode, data) == answer, (len(data), data[:16], data[-8:], block)


def test_3mf_answers_match_on_good_damaged_and_hostile_bundles(monkeypatch):
    def answer(data):
        try:
            artifact_parser._archive(io.BytesIO(data))
            return "accepted"
        except OSError:
            return 2
        except Exception:
            return 1  # The worker's exit status for every other refusal.

    plates = [b"; plate\nG1 X1\n" * 400, b"; only\r\n" * 400, b"", b"\n\n", b"a" * 9000, b"; a\rb\n",
              b"G1\n" * 100 + b"\x00", b"G1\n" * 200000]
    bundles = [_bundle({"Metadata/plate_1.gcode": plate}).getvalue() for plate in plates]
    bundles += [_bundle({"Metadata/plate_1.gcode": plate}, zipfile.ZIP_DEFLATED).getvalue() for plate in plates]
    chooser = random.Random(60)
    good = [bundles[0], bundles[1], bundles[8]]
    for _ in range(1500):
        data = bytearray(chooser.choice(good))
        if chooser.random() < 0.3:
            del data[chooser.randrange(len(data)):]
        else:
            for _ in range(chooser.randrange(1, 4)):
                data[chooser.randrange(len(data))] ^= 1 << chooser.randrange(8)
        bundles.append(bytes(data))
    current = artifact_parser._gcode
    seen = set()
    for data in bundles:
        monkeypatch.setattr(artifact_parser, "_gcode", _line_by_line_gcode)
        expected = answer(data)
        monkeypatch.setattr(artifact_parser, "_gcode", current)
        assert answer(data) == expected
        seen.add(expected)
    assert {"accepted", 1} <= seen


def test_content_limits_are_unchanged():
    assert (artifact_parser._MAX_INPUT, artifact_parser._MAX_EXPANDED, artifact_parser._MAX_MEMBER,
            artifact_parser._MAX_ENTRIES, artifact_parser._MAX_RATIO, artifact_parser._MAX_LINE) == (
        512 * 1024 * 1024, 128 * 1024 * 1024, 32 * 1024 * 1024, 256, 100, 8192)


def test_time_grows_with_size_up_to_the_ceiling():
    mib = 1024 * 1024  # Bytes in one MiB.
    cpu = artifact_parser._cpu_seconds
    assert [cpu("gcode", size) for size in (1, 32 * mib, 32 * mib + 1, 512 * mib)] == [5, 5, 6, 20]
    assert [cpu("3mf", size) for size in (1, mib, 512 * mib)] == [5, 8, 8]
    assert artifact_parser._CPU_CEILING * artifact_parser._WALL_PER_CPU < 60  # The sender waits 60 s.


@pytest.mark.skipif(sys.platform != "linux", reason="Linux seccomp fixture")
@pytest.mark.parametrize("seconds", [None, 7])
def test_worker_sets_its_resource_limits(seconds):
    import os

    # The filter denies reading limits back, so record what the worker asks the kernel for.
    probe = """
import os, resource, runpy, sys
module = runpy.run_path(sys.argv[1])
real, asked = resource.setrlimit, []
def record(kind, limits):
    asked.append((kind, limits))
    real(kind, limits)
resource.setrlimit = record
module['_sandbox'](*map(int, sys.argv[2:]))
cpu = int(sys.argv[2]) if sys.argv[2:] else 4
expected = {resource.RLIMIT_CPU: (cpu, cpu + 1), resource.RLIMIT_AS: (256 * 1024 * 1024,) * 2,
            resource.RLIMIT_FSIZE: (4096, 4096), resource.RLIMIT_CORE: (0, 0)}
os.write(1, b'ok' if dict(asked) == expected else repr(asked).encode())
"""
    argv = [sys.executable, "-I", "-S", "-B", "-c", probe, artifact_parser.__file__]
    child = subprocess.run(argv + ([] if seconds is None else [str(seconds)]), capture_output=True, timeout=8,
                           env={"LD_LIBRARY_PATH": os.path.join(sys.base_prefix, "lib")})
    assert child.stdout == b"ok", child.stderr


def _write_repeated(path, record, size):
    """A file of whole records, at most `size` bytes."""
    block = record * (1024 * 1024 // len(record))
    with path.open("wb") as out:
        for _ in range(size // len(block)):
            out.write(block)
        out.write(record * ((size % len(block)) // len(record)))


@pytest.mark.skipif(sys.platform != "linux", reason="the constrained worker is Linux-only")
@pytest.mark.parametrize("record,reason", [(b"G1 X101.250 Y87.500 E0.04210\n", "executable_policy_unqualified"),
                                           (b"; sliced layer comment text\n", "inert_comment_reference")])
def test_the_largest_accepted_gcode_passes(tmp_path, record, reason):
    path = tmp_path / "large.gcode"
    _write_repeated(path, record, 512 * 1024 * 1024)
    try:
        with path.open("rb") as stream:
            assert artifact_parser.inspect_file(stream, "large.gcode")["reason"] == reason
    finally:
        path.unlink()


@pytest.mark.skipif(sys.platform != "linux", reason="the constrained worker is Linux-only")
def test_the_largest_expanded_3mf_passes():
    plate = b"".join(b"G1 X%d.%03d Y%d E0.0421\n" % (n % 300, n % 997, n % 251) for n in range(1_300_000))
    plate = plate[:plate.rfind(b"\n", 0, 31 * 1024 * 1024) + 1]
    bundle = _bundle({f"Metadata/plate_{n}.gcode": plate for n in range(1, 5)}, zipfile.ZIP_DEFLATED)
    assert artifact_parser.inspect_file(bundle, "large.3mf")["disposition"] == "held"


@pytest.mark.skipif(sys.platform != "linux", reason="the constrained worker is Linux-only")
def test_a_file_past_the_ceiling_has_its_own_refusal_and_leaves_no_process(tmp_path, monkeypatch):
    import os

    started = []  # Every worker the parent launched.

    class Recorded(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            started.append(self)

    monkeypatch.setattr(artifact_parser.subprocess, "Popen", Recorded)
    monkeypatch.setattr(artifact_parser, "_CPU_CEILING", 1)
    monkeypatch.setattr(artifact_parser, "_WALL_PER_CPU", 30)
    path = tmp_path / "dense.gcode"
    _write_repeated(path, b";\n", 512 * 1024 * 1024)  # A comment on every other byte is the slowest to check.
    try:
        with path.open("rb") as stream, pytest.raises(artifact_parser.InspectionTooLarge):
            artifact_parser.inspect_file(stream, "dense.gcode")
    finally:
        path.unlink()
    assert len(started) == 1 and started[0].returncode == -signal.SIGXCPU
    assert not os.path.exists(f"/proc/{started[0].pid}")
    assert not issubclass(artifact_parser.InspectionTooLarge, (ValueError, artifact_parser.ParserUnavailable))


@pytest.mark.skipif(sys.platform != "linux", reason="the constrained worker is Linux-only")
def test_the_parent_hands_the_worker_its_time_and_waits_that_long(tmp_path, monkeypatch):
    launched = []  # Each worker's command line and wall time.

    def run(argv, **kwargs):
        launched.append((argv[-2:], kwargs["timeout"]))
        return subprocess.CompletedProcess(argv, 1)

    monkeypatch.setattr(artifact_parser.subprocess, "run", run)
    path = tmp_path / "sized.gcode"
    with path.open("wb") as out:
        out.truncate(128 * 1024 * 1024)
    with path.open("rb") as stream, pytest.raises(ValueError):
        artifact_parser.inspect_file(stream, "sized.gcode")
    assert launched == [(["gcode", "8"], 16)]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux seccomp fixture")
def test_the_worker_runs_under_the_time_it_was_given():
    import os

    # Run the worker as the parent does, and report each limit it asks the kernel for on stderr.
    probe = """
import os, resource, runpy, sys
real = resource.setrlimit
def record(kind, limits):
    if kind == resource.RLIMIT_CPU:
        os.write(2, repr(limits).encode())
    real(kind, limits)
resource.setrlimit = record
path, sys.argv = sys.argv[1], sys.argv[1:]
runpy.run_path(path, run_name='__main__')
"""
    child = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", probe, artifact_parser.__file__, "gcode", "7"],
                           input=b"; fixture\n", capture_output=True, timeout=8,
                           env={"LD_LIBRARY_PATH": os.path.join(sys.base_prefix, "lib")})
    assert (child.returncode, child.stderr) == (0, b"(7, 8)"), child.stdout


@pytest.mark.skipif(sys.platform != "linux", reason="the constrained worker is Linux-only")
def test_the_worker_refuses_a_time_outside_its_range():
    import os

    codes = []  # The worker's exit code for each asked time.
    for seconds in (0, artifact_parser._CPU_CEILING, artifact_parser._CPU_CEILING + 1):
        child = subprocess.run([sys.executable, "-I", "-S", "-B", artifact_parser.__file__, "gcode", str(seconds)],
                               input=b"; fixture\n", capture_output=True, timeout=8,
                               env={"LD_LIBRARY_PATH": os.path.join(sys.base_prefix, "lib")})
        codes.append(child.returncode)
    assert codes == [1, 0, 1]


def test_a_line_without_an_end_stops_the_check_at_once():
    reads = []  # One entry for each block the check asked for.

    class Endless:
        def read(self, size):
            reads.append(size)
            return b"a" * size if len(reads) < 8 else b""

    with pytest.raises(ValueError):
        artifact_parser._gcode(Endless())
    assert len(reads) == 1


@pytest.mark.skipif(sys.platform != "linux", reason="the parser sandbox is Linux only")
def test_a_check_out_of_wall_time_is_told_apart(monkeypatch):
    def late(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(artifact_parser.subprocess, "run", late)
    with pytest.raises(artifact_parser.InspectionTimedOut):
        artifact_parser.inspect_file(io.BytesIO(b"; sample\n"), "part.gcode")
