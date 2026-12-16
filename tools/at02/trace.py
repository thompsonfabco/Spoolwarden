"""Run serial AT02 cases under a scoped Linux file-operation trace. Never retain raw trace data."""
from __future__ import annotations

import argparse
import ast
from collections import Counter
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time

# Trace only path operations. No execve arguments, environment, network packets or read/write buffers.
_CALLS = ("open", "openat", "openat2", "creat", "rename", "renameat", "renameat2", "unlink", "unlinkat",
          "mkdir", "mkdirat", "rmdir", "link", "linkat", "symlink", "symlinkat", "truncate", "chmod",
          "fchmodat", "chown", "lchown", "fchownat", "mknod", "mknodat", "utimensat")
# Quoted pathname, optionally preceded by a dirfd resolved by strace -yy.
_PATH = re.compile(r'(?:(?:AT_FDCWD|-?\d+)(?:<([^>]*)>)?, )?("(?:[^"\\]|\\.)*")')
_SQL = re.compile(r"\.(?:db|sqlite[0-9]*|db3|sqlite3db)(?:$|[-.])|-(?:journal|wal|shm|mj[0-9a-f]+)$", re.I)  # SQLite sidecars.
# The two append-only spool locations use the same generated entry, head and lock names.
_BUFFER = re.compile(r"(?:\.lock|\.chain-head\.xml|\d{8}T\d{6}(?:\d{6})?Z-[0-9a-f-]{36}\.xml)")
_LIMIT = 512 * 1024 * 1024  # Max raw trace bytes per invocation before rejecting evidence.
# Pin the reviewed census, including its prose descriptions and special-case path mappings.
_CENSUS = "0b572cb39b37b3dc3c768b64eaa710ac6ed82a38d6e1462ded3f363756218d5a"


class TraceRejected(ValueError):
    """Only messages safe for the evidence log may use this exception."""


def guarded_files():
    path = Path(os.environ["AT02_GUARD_LIST"])
    data = path.read_bytes()
    lf = data.replace(b"\r\n", b"\n")
    if not any(hashlib.sha256(b).hexdigest() == _CENSUS for b in (lf, lf.replace(b"\n", b"\r\n"))):
        raise TraceRejected("unexpected guard list revision")
    rows = csv.DictReader(io.StringIO(lf.decode("utf-8-sig")))
    return {(row["code"], row["store"]) for row in rows}


def _guarded_prefixes(files):
    """State, web, failed and inventory roots are guarded wholesale. Resolve the two mixed roots here."""
    prefixes = {"etc": set(), "backups": set()}
    for code, store in files:
        if code == "E13a":
            # This entry names the path relative to the settings directory and includes a prose suffix.
            store = "etc/" + store.partition(" (")[0]
        root, _, rel = store.partition("/")
        if root not in prefixes:
            continue
        # Match the copy family too (inventory-file.db, inventory-file.*), and hidden atomic replacements.
        if code == "I12":
            rel = rel.removesuffix(".db")
        parent, _, name = rel.rpartition("/")
        if not name or any(ch in rel for ch in " <>*"):
            raise TraceRejected(f"unresolved guard-list path for {code}")
        prefixes[root].update((rel, (parent + "/" if parent else "") + "." + name))
    if not all(prefixes.values()) or ("E10", "Root and service audit spools") not in files:
        raise TraceRejected("incomplete mixed-root guard list")
    return {key: tuple(names) for key, names in prefixes.items()}


def _audit_buffer(rel):
    prefix = "enterprise/audit-spool"
    if rel == prefix:
        return True
    if not rel.startswith(prefix + "/"):
        return False
    name = rel[len(prefix) + 1:]
    temp = re.fullmatch(r"\.(.*)\.[0-9a-f]{12}\.tmp", name)
    return bool(_BUFFER.fullmatch(temp[1] if temp else name))


def _result_shape(result):
    """Show structure only, even for unexpected annotations or unterminated strings."""
    shape = re.sub(r'"(?:[^"\\]|\\.)*(?:"|$)', '"..."', result[:512])
    shape = re.sub(r"<.*(?:>|$)", "<...>", shape)
    shape = re.sub(r"[A-Za-z_]+", lambda m: m[0] if m[0] in (
        "deleted", "ERESTARTSYS", "ERESTARTNOHAND", "ERESTARTNOINTR", "errno") else "x", shape)
    shape = re.sub(r"\d+", "#", shape)
    return re.sub(r'[^a-zA-Z#<>()[\] .,"?=:+-]', "*", shape)[:80]


def _paths(args, result, cwd):
    if '"...' in args:
        raise TraceRejected("truncated pathname")
    seen = set()
    for match in _PATH.finditer(args):
        # strace -x prints non-ASCII bytes as escapes. Decode on Linux's filesystem encoding.
        raw = os.fsdecode(ast.literal_eval("b" + match[2]))
        if raw:
            seen.add(os.path.normpath(os.path.join(match[1] or cwd, raw)))
    # -yy may decorate character/block devices and deleted paths, inside or outside the fd brackets.
    fd = re.fullmatch(r"\d+<(/.*?)(?:<\s*(?:char|block)\s+\d+:\d+>)?(?: \(deleted\))?>", result)
    if fd:
        seen.add(os.path.normpath(fd[1]))
    if not seen:
        raise TraceRejected("unresolved pathname")
    return seen


def _calls(path):
    partial = {}
    with path.open(encoding="utf-8", errors="surrogateescape") as stream:
        for number, line in enumerate(stream, 1):
            frame = re.fullmatch(r"(?:\[pid\s+(\d+)\]|(\d+))\s+(.+)", line.strip())
            if not frame or not line.endswith("\n"):
                raise TraceRejected(f"line {number}: incomplete or unrecognized trace framing")
            pid, body = frame[1] or frame[2], frame[3]
            if body.startswith("--- SIG") and body.endswith(" ---"):
                # Signal delivery does not finish an interrupted file call.
                continue
            if body.startswith("+++ exited with ") and body.endswith(" +++"):
                if pid in partial:
                    raise TraceRejected(f"line {number}: process exited during a file call")
                continue
            if body.startswith("+++ killed by "):
                raise TraceRejected(f"line {number}: traced process killed by signal")
            if body.startswith("<... "):
                resumed = re.fullmatch(r"<\.\.\. (\w+) resumed>(.*)", body)
                if not resumed or pid not in partial or not partial[pid].startswith(resumed[1] + "("):
                    raise TraceRejected(f"line {number}: unmatched syscall resumption")
                body = partial.pop(pid) + resumed[2]
            elif pid in partial:
                raise TraceRejected(f"line {number}: missing syscall resumption")
            call, sep, rest = body.partition("(")
            if not sep or call not in _CALLS:
                raise TraceRejected(f"line {number}: unexpected syscall or trace control record")
            if body.endswith("<unfinished ...>"):
                partial[pid] = body.removesuffix("<unfinished ...>")
                continue
            match = re.fullmatch(r"(.*)\)\s+=\s+(.+)", rest)
            if not match:
                raise TraceRejected(f"line {number}: incomplete {call} record")
            args, result = match.groups()
            if re.match(r"-1(?:\s|$)|\?\s+ERESTART", result):
                continue
            # Preserve the resolved path while normalizing annotations outside the descriptor.
            success = re.fullmatch(r"(\d+(?:<.*>)?)(?:\s*\(deleted\))?", result)
            if not success:
                raise TraceRejected(f"line {number}: unknown {call} result shape={_result_shape(result)}")
            result = success[1]
            yield number, pid, call, args, result
    if partial:
        raise TraceRejected(f"incomplete child trace: {len(partial)} pending")


def _roots(meta):
    prefix = "filament-kit"  # Existing Linux install layout, independent of the process under trace.
    names = {"etc": f"/etc/{prefix}", "state": f"/var/lib/{prefix}",
             "web": f"/var/lib/{prefix}-web", "inventory": "/var/lib/spoolwarden-inventory",
             "backups": f"/var/backups/{prefix}"}
    roots = {}
    for key, value in list(names.items()) + list(meta["roots"].items()):
        for root in (os.path.normpath(value), os.path.realpath(value)):
            if root == "/" or not root.startswith("/"):
                raise TraceRejected("unsafe root")
            roots[root] = key
    return sorted(roots.items(), key=lambda pair: -len(pair[0]))


def _classify(path, roots, prefixes):
    if _SQL.search(os.path.basename(path)) or "/.native-import-" in path:
        group = "sqlite"
    else:
        group = ""
    for root, key in roots:
        if path != root and not path.startswith(root + "/"):
            continue
        rel = path[len(root):].lstrip("/")
        if not group:
            if key in ("etc", "state") and _audit_buffer(rel):
                group = "spool"
            elif key in prefixes and not rel.startswith(prefixes[key]) and "audit-spool" not in rel:
                return ("settings" if key == "etc" else "archive"), key + "/" + rel
            group = group or "authority"
        return group, key + "/" + rel
    return group, path


def inspect(base, path, prefixes):
    markers = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in base.glob("*.json")}
    if not markers or path.stat().st_size > _LIMIT:
        raise TraceRejected("absent markers or oversized trace")
    active = None
    counts = Counter()
    print(f"AT02 tracing {len(markers)} windows, {path.stat().st_size} bytes", flush=True)
    for number, pid, call, args, result in _calls(path):
        if call in ("mkdir", "mkdirat") and str(base) in args:
            p = Path(ast.literal_eval(_PATH.search(args)[2]))
            if p.parent == base and p.suffix in (".begin", ".end"):
                if p.suffix == ".begin" and active is None:
                    active = p.stem
                    if active not in markers:
                        raise TraceRejected(f"line {number}: unknown or repeated marker")
                    meta = markers.pop(active)
                    probe = "trace_probe.py::test_trace_readers" in meta["name"]
                    owner = pid
                    readers = set()
                    roots = _roots(meta)
                    operations = 0
                elif p.suffix == ".end" and active == p.stem and operations:
                    if probe and readers != {"parent", "child"}:
                        raise TraceRejected(f"line {number}: probe missing parent or child read")
                    print(meta["name"], meta["profile"], operations, "file operations", flush=True)
                    active = None
                else:
                    raise TraceRejected(f"line {number}: empty, overlapping or mismatched trace window")
                continue
        if active is None:
            continue
        operations += 1
        writing = call not in ("open", "openat", "openat2") or bool(
            re.search(r"\bO_(?:WRONLY|RDWR|TRUNC|CREAT|TMPFILE)\b", args))
        try:
            targets = _paths(args, result, os.getcwd())
        except (SyntaxError, ValueError) as exc:
            raise TraceRejected(f"line {number}: cannot decode {call} path ({type(exc).__name__})") from None
        for target in targets:
            if probe and not writing:
                role = "parent" if pid == owner else "child"
                if target.endswith(f"/probe-{role}.txt"):
                    readers.add(role)
            group, rel = _classify(target, roots, prefixes)
            if not group:
                continue
            if meta["profile"] == "legacy" and "endpoint_cases.py::test_settings_loss[" in meta["name"]:
                # Local pairing files are permitted here. There is no pre-transition comparison window.
                if writing and group == "sqlite":
                    raise TraceRejected(f"{meta['name']}: {call} modified {group}")
            elif meta["profile"] == "blocked":
                if writing and group not in ("archive", "settings"):
                    if group == "spool" and meta["spool"] and call not in ("link", "linkat", "symlink", "symlinkat"):
                        continue
                    raise TraceRejected(f"{meta['name']}: {call} modified {group}")
            else:
                # Match successful store accesses including their multiplicity. Mode/marker stat calls,
                # the separate record directory and root's read-only PG probe are outside these stores.
                if not writing and rel.endswith(".moved-to-postgresql"):
                    continue
                canonical = re.sub(r"\.[A-Za-z0-9_-]{8,32}\.tmp$", ".<random>.tmp", rel)
                digest = hashlib.sha256(os.fsencode(canonical)).hexdigest()
                counts[f"{meta['profile']} {meta['name']} {call} {int(writing)} {digest}"] += 1
    if active or markers:
        raise TraceRejected(f"missing trace markers: active={bool(active)}, unopened={len(markers)}")
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=int, default=900)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--save-baseline", type=Path)
    group.add_argument("--baseline", type=Path)
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER)
    opts = parser.parse_args()
    args = opts.pytest_args
    if args and args[0] == "--":
        args = args[1:]
    if not args or not any("at02" in arg for arg in args) or not 0 < opts.timeout <= 3600:
        parser.error("supply explicit AT02 test modules and a bounded timeout")
    files = guarded_files()
    prefixes = _guarded_prefixes(files)
    print("Guarded authority files", flush=True)
    for code, store in sorted(files):
        print(code, store, flush=True)
    with tempfile.TemporaryDirectory(prefix="at02-", dir="/tmp") as tmp:
        base = Path(tmp)
        raw = base / "calls"
        cmd = ["strace", "-f", "-qq", "-yy", "-x", "-s", "4096", "-e", "trace=" + ",".join(_CALLS),
               "-o", str(raw), sys.executable, "-B", "-m", "pytest", *args, "-n", "0", "--tb=short"]
        def terminate(signum, frame):
            raise TimeoutError("wrapper interrupted")

        signal.signal(signal.SIGTERM, terminate)
        stop = time.monotonic() + opts.timeout
        proc = subprocess.Popen(cmd, env={**os.environ, "AT02_TRACE_DIR": tmp, "PYTHONDONTWRITEBYTECODE": "1",
                                     "AT02_TRACE_MODE": "reference" if opts.save_baseline else "candidate"},
                                start_new_session=True, stdin=subprocess.DEVNULL)
        try:
            while proc.poll() is None:
                if time.monotonic() > stop or (raw.exists() and raw.stat().st_size > _LIMIT):
                    raise TimeoutError("AT02 trace exceeded time or size budget")
                time.sleep(0.25)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        if proc.returncode:
            print(f"AT02 trace failed: strace/pytest status {proc.returncode}", flush=True)
            return proc.returncode
        counts = inspect(base, raw, prefixes)
        if opts.save_baseline:
            if not counts:
                raise TraceRejected("empty comparison baseline")
            with opts.save_baseline.open("x", encoding="utf-8") as fh:
                json.dump(counts, fh, sort_keys=True)
        elif opts.baseline:
            reference = Counter(json.loads(opts.baseline.read_text(encoding="utf-8")))
            if not counts or counts != reference:
                raise TraceRejected(f"trace differs: {sum((counts - reference).values())} added, "
                                 f"{sum((reference - counts).values())} missing")
        elif counts:
            raise TraceRejected("normal-mode trace requires --baseline or --save-baseline")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        # No raw syscall strings, paths or child arguments in the evidence log.
        print(f"AT02 trace rejected: {exc if type(exc) in (TraceRejected, TimeoutError) else type(exc).__name__}",
              flush=True)
        sys.exit(1)
