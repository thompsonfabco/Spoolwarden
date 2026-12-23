"""Inspect quarantined bytes in a resource-limited, filesystem- and network-denied worker."""
from __future__ import annotations

import codecs
from contextlib import contextmanager
import io
import ctypes
import errno
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from xml.parsers import expat


_MAX_INPUT = 512 * 1024 * 1024  # Hard cap on uploaded bytes inspected in one process.
_MAX_EXPANDED = 128 * 1024 * 1024  # Aggregate uncompressed byte budget.
_MAX_MEMBER = 32 * 1024 * 1024  # Individual archive member byte budget.
_MAX_ENTRIES = 256  # Bound central directory work and duplicate tracking.
_MAX_RATIO = 100  # Cap compression amplification independently of absolute size.
_MAX_LINE = 8192  # Bound individual G-code records.
_CHUNK = 64 * 1024  # Working buffer for copying and streaming.
_GCODE_BLOCK = 256 * 1024  # G-code is checked this many bytes at a time; a line at a time is too slow.
_TEXT_BYTES = b"\t\r\n" + bytes(range(32, 127))  # Everything else is a binary or control character.
_RECORD = re.compile(rb"[^\t\r\n ]")  # Any byte of a line that is not blank.
_FIRST_COMMAND = re.compile(rb"[\t ]*[^\t\r\n ;]")  # The block's first line is neither blank nor a comment.
_LATER_COMMAND = re.compile(rb"\n[\t ]*[^\t\r\n ;]")  # The same for every later line of the block.
_CPU_BASE = 4  # CPU seconds every check gets, whatever the file's size.
_CPU_BYTES_PER_SECOND = 32 * 1024 * 1024  # One further CPU second for each this many bytes to check.
_CPU_CEILING = 20  # Most CPU seconds one check gets.
_WALL_PER_CPU = 2  # Wall seconds allowed for each CPU second.
_COMPONENT = re.compile(r"[A-Za-z0-9_.\[\]-][A-Za-z0-9_.\[\] -]{0,127}\Z")  # Portable package paths.
_ARCHIVE_XML = {"[content_types].xml", "_rels/.rels", "3d/3dmodel.model"}  # Basic 3MF package members.


def _sandbox(cpu=_CPU_BASE):
    # This runs in a newly exec'd isolated interpreter, before any artifact bytes are read.
    import resource

    # The soft CPU limit ends the worker with SIGXCPU, which tells the parent that time ran out.
    resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
    for kind, maximum in ((resource.RLIMIT_AS, 256 * 1024 * 1024), (resource.RLIMIT_FSIZE, 4096),
                          (resource.RLIMIT_CORE, 0)):
        resource.setrlimit(kind, (maximum, maximum))
    if os.geteuid() == 0:
        # Root-operated deployments still parse under the unprivileged numeric nobody identity.
        os.setgroups([])
        os.setgid(65534)
        os.setuid(65534)
    for encoding in ("utf-8", "ascii", "cp437"):
        codecs.lookup(encoding)
    # Warm trusted XML and ZIP paths that initialize codecs/modules before closing filesystem access.
    expat.ParserCreate().Parse(b"<model/>", True)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS.
        raise ValueError("sandbox unavailable")
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    context = lib.seccomp_init(0x00050000 | errno.EPERM)  # SCMP_ACT_ERRNO on every unspecified syscall.
    if not context:
        raise ValueError("sandbox unavailable")
    try:
        for name in ("read", "write", "close", "fstat", "lseek", "brk", "mmap", "mmap2", "munmap",
                     "mremap", "mprotect", "madvise", "futex", "futex_time64", "clock_gettime",
                     "clock_gettime64", "rt_sigreturn", "exit", "exit_group"):
            number = lib.seccomp_syscall_resolve_name(name.encode("ascii"))
            if number >= 0 and lib.seccomp_rule_add(context, 0x7FFF0000, number, 0) != 0:
                raise ValueError("sandbox unavailable")
        if lib.seccomp_load(context) != 0:
            raise ValueError("sandbox unavailable")
    finally:
        lib.seccomp_release(context)


def _gcode(source):
    """Check G-code in blocks of whole lines. Return True when any line is more than a comment."""
    any_record = False
    executable = False
    carry = b""  # The start of a line that the last read cut off.
    while True:
        data = source.read(_GCODE_BLOCK)
        block = carry + data
        if data:
            end = block.rfind(b"\n") + 1
            block, carry = block[:end], block[end:]
            if len(carry) > _MAX_LINE:
                raise ValueError("invalid G-code")
        if block.translate(None, _TEXT_BYTES):
            raise ValueError("invalid G-code")
        # CR is only a line terminator. Reject multiple records hidden inside a comment line.
        # A bare CR may only end the file: every block but the last one ends in LF.
        body = block.removesuffix(b"\r")
        if body.count(b"\r") != body.count(b"\r\n"):
            raise ValueError("invalid G-code")
        start = 0  # Every line before this offset fits the line limit, its LF included.
        while len(block) - start > _MAX_LINE:
            start = block.rfind(b"\n", start, start + _MAX_LINE) + 1 or -1
            if start < 0:
                raise ValueError("invalid G-code")
        any_record = any_record or _RECORD.search(block) is not None
        if any_record and not executable:
            executable = bool(_FIRST_COMMAND.match(block) or _LATER_COMMAND.search(block))
        if not data:
            break
    if not any_record:
        raise ValueError("empty G-code")
    return executable


def _xml(source):
    depth = 0
    elements = 0

    def reject(*_):
        raise ValueError("unsafe XML")

    def start(name, attrs):
        nonlocal depth, elements
        depth += 1
        elements += 1
        if depth > 64 or elements > 100000 or len(attrs) > 128:
            reject()
        if name.rsplit("}", 1)[-1] == "Relationship" and attrs.get("TargetMode", "").lower() == "external":
            reject()

    def end(_name):
        nonlocal depth
        depth -= 1

    parser = expat.ParserCreate(namespace_separator="}")
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.StartDoctypeDeclHandler = reject
    parser.EntityDeclHandler = reject
    parser.ExternalEntityRefHandler = reject
    parser.ProcessingInstructionHandler = reject
    while data := source.read(_CHUNK):
        parser.Parse(data, False)
    parser.Parse(b"", True)


def _archive(source):
    seen = set()
    expanded = 0
    with zipfile.ZipFile(source) as archive:
        entries = archive.infolist()
        if not entries or len(entries) > _MAX_ENTRIES:
            raise ValueError("archive entry limit")
        for entry in entries:
            raw = entry.orig_filename
            parts = raw.removesuffix("/").split("/")
            if (len(raw) > 256 or len(parts) > 16 or any(not _COMPONENT.fullmatch(p)
                    or p in (".", "..") or p.endswith((".", " ")) for p in parts)):
                raise ValueError("invalid archive path")
            key = "/".join(parts).lower()
            kind = stat.S_IFMT(entry.external_attr >> 16)
            if key in seen or kind not in (0, stat.S_IFREG, stat.S_IFDIR) or entry.flag_bits & 1:
                raise ValueError("invalid archive entry")
            if kind and (kind == stat.S_IFDIR) != entry.is_dir():
                raise ValueError("invalid archive entry")
            seen.add(key)
            expanded += entry.file_size
            if (entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or entry.file_size > _MAX_MEMBER or expanded > _MAX_EXPANDED
                    or entry.file_size > _MAX_RATIO * max(1, entry.compress_size)):
                raise ValueError("archive expansion limit")
            if entry.is_dir():
                if entry.file_size or key not in ("_rels", "3d", "metadata"):
                    raise ValueError("unexpected archive directory")
                continue
            with archive.open(entry) as member:
                if key in _ARCHIVE_XML:
                    _xml(member)
                elif re.fullmatch(r"metadata/plate_[1-9][0-9]{0,2}\.gcode", key):
                    _gcode(member)
                else:
                    raise ValueError("unexpected archive content")
    if "3d/3dmodel.model" not in seen or "[content_types].xml" not in seen:
        raise ValueError("incomplete 3MF")


class ParserUnavailable(RuntimeError):
    """The host could not establish the isolation required to inspect an upload."""


class InspectionTimedOut(ParserUnavailable):
    """The check did not end in its wall time, as on a busy host."""


class InspectionTooLarge(RuntimeError):
    """The check used all the CPU time its file size earns. The content is neither accepted nor refused."""


def _cpu_seconds(kind, size):
    """CPU seconds for one check: more for a larger file, never more than the ceiling."""
    # A 3MF is checked expanded, and the accepted ratio and total bound what that can be.
    work = min(size * _MAX_RATIO, _MAX_EXPANDED) if kind == "3mf" else size
    return min(_CPU_CEILING, _CPU_BASE - (-work // _CPU_BYTES_PER_SECOND))


@contextmanager
def _source(stream):
    import fcntl

    try:
        fd = stream.fileno()
    except (AttributeError, io.UnsupportedOperation):
        fd = None
    if fd is not None:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_INPUT:
            raise ValueError("artifact input limit")
        if fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY:
            stream.seek(0)
            try:
                yield stream
            finally:
                stream.seek(0)
            return
    # In-memory callers lack a read-only OS descriptor. The normal quarantine path never copies the upload.
    with tempfile.NamedTemporaryFile() as fallback:
        size = 0
        while chunk := stream.read(_CHUNK):
            size += len(chunk)
            if size > _MAX_INPUT:
                raise ValueError("artifact input limit")
            fallback.write(chunk)
        fallback.flush()
        with open(fallback.name, "rb") as source:
            yield source


def _worker(kind, cpu):
    try:
        _sandbox(cpu)
    except Exception as exc:
        raise ParserUnavailable("sandbox unavailable") from exc
    source = sys.stdin.buffer
    if kind == "gcode":
        held = _gcode(source)
        verdict = b"held" if held else b"inert"
    else:
        _archive(source)
        verdict = b"attachment"
    sys.stdout.buffer.write(verdict)
    sys.stdout.buffer.flush()


def inspect_file(stream, filename):
    """Inspect the original byte stream. A validated inert reference confers no execution approval."""
    ext = Path(filename).suffix.lower() if isinstance(filename, str) else ""
    if sys.platform != "linux":
        raise ParserUnavailable("sandbox unavailable")
    if ext not in (".gcode", ".3mf"):
        raise ValueError("unsupported artifact format")
    kind = ext[1:]
    # Supply only the runtime's own library directory for bundled Python installations.
    env = {"LD_LIBRARY_PATH": str(Path(sys.base_prefix, "lib")), "LC_ALL": "C"}
    try:
        with _source(stream) as source, tempfile.TemporaryFile() as result:
            cpu = _cpu_seconds(kind, os.fstat(source.fileno()).st_size)
            proc = subprocess.run([sys.executable, "-I", "-S", "-B", str(Path(__file__).resolve()), kind, str(cpu)],
                                  stdin=source, stdout=result, stderr=subprocess.DEVNULL, env=env,
                                  close_fds=True, cwd="/", timeout=cpu * _WALL_PER_CPU, check=False)
            if proc.returncode == -signal.SIGXCPU:
                raise InspectionTooLarge("artifact inspection time limit")
            if proc.returncode == 1:
                raise ValueError("artifact rejected")
            if proc.returncode:
                raise ParserUnavailable("artifact worker unavailable")
            result.seek(0)
            verdict = result.read(32)
            # Treat parser output as untrusted. Only fixed tokens may cross into stored policy evidence.
            if kind == "3mf" and verdict == b"attachment":
                reason = "printer_specific_bundle_unqualified"
            elif kind == "gcode" and verdict == b"held":
                reason = "executable_policy_unqualified"
            elif kind == "gcode" and verdict == b"inert":
                reason = "inert_comment_reference"
            else:
                raise ParserUnavailable("invalid worker result")
            return {"format": kind, "policy": "inert-reference", "policy_revision": 1,
                    "parser_revision": "quarantine/1", "disposition": "validated" if verdict == b"inert" else "held",
                    "reason": reason}
    except subprocess.TimeoutExpired as exc:
        raise InspectionTimedOut("artifact inspection timed out") from exc
    except OSError as exc:
        raise ParserUnavailable("artifact inspection unavailable") from exc


if __name__ == "__main__":
    try:
        if len(sys.argv) != 3 or sys.argv[1] not in ("gcode", "3mf") or not 1 <= int(sys.argv[2]) <= _CPU_CEILING:
            raise ValueError("unsupported format")
        _worker(sys.argv[1], int(sys.argv[2]))
    except (ParserUnavailable, OSError):
        sys.exit(2)
    except Exception:
        # Do not expose untrusted names, XML, commands or process details in logs/errors.
        sys.exit(1)



