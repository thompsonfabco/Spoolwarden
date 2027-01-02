"""`submit-queue watch` and the other submit commands as processes of their own, against a TLS stand-in Hub (D693).

The child's watch clock moves only when the watch sleeps (`--interval` seconds each time), so two days pass in
seconds; every sleep writes the time to a file the test reads."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import types
import uuid
from pathlib import Path

import pytest
from test_companion_submit import MockSubmitHub, _client_for

from sw_sync import store, submit_client, submit_queue, submit_store

PCSYNC = Path(__file__).resolve().parents[1]  # the source tree the child processes run
STEP = 900  # seconds of the watch's clock at each of its sleeps
HOUR = 3600.0  # seconds
WAIT = 90.0  # real seconds a test waits for a child to get somewhere
CHILD = r'''
import os, sys, time, types
sys.path.insert(0, os.environ["SW_PCSYNC"])
from sw_sync import submit_queue, submit_store
clock, now, start = os.environ.get("SW_CLOCK"), [0.0], time.time()
def sleep(seconds):
    now[0] += seconds
    with open(clock + ".new", "w") as fh:
        fh.write(str(now[0]))
    try:
        os.replace(clock + ".new", clock)
    except OSError:  # the test is reading it
        pass
    time.sleep(0.01)
    while os.path.exists(clock + ".hold"):  # the test changes files between two rounds, never during one
        open(clock + ".held", "w").close()
        time.sleep(0.01)
if clock:
    submit_queue.time = types.SimpleNamespace(monotonic=lambda: now[0], sleep=sleep)
    submit_store.wall = lambda: start + now[0]
if os.environ.get("SW_KILL_BEFORE_DROP"):
    submit_store.drop_upload = lambda *a: os._exit(9)
if os.environ.get("SW_LOCK_WAIT"):
    submit_store.JOURNAL_LOCK_WAIT = float(os.environ["SW_LOCK_WAIT"])
from sw_sync.__main__ import main
sys.exit(main())
'''  # the real command, with the watch's clock stepped and, on request, a kill after the journal write


def _soon(action) -> None:
    """Do something another process's open file can refuse for a moment."""
    end = time.monotonic() + WAIT
    while True:
        try:
            return action()
        except OSError:
            if time.monotonic() >= end:
                raise
            time.sleep(0.02)


class _Hub:
    """The stand-in Hub with cancel, a four-place quota and switchable trouble."""

    def __init__(self, tmp_path: Path):
        self.mock = MockSubmitHub(tmp_path)
        self.down = False  # no request is answered
        self.refuse: list[tuple[int, str]] = []  # one answer for each next context, the last one stays
        self.chunk_fails = False  # 503 to every chunk
        self.on_chunk = None  # called once, after the next chunk
        self.slow = 0.0  # seconds a create takes
        self.creates: list[str] = []  # sha256 of every upload made
        self.cancels = 0  # uploads cancelled
        self.contexts = 0  # contexts given
        self.requests = 0  # requests received
        self._real = self.mock.dispatch
        self.mock.dispatch = self.dispatch

    def open_uploads(self) -> int:
        return sum(1 for u in list(self.mock.uploads.values()) if not u["finalized"])

    def dispatch(self, method: str, path: str, headers, body: bytes) -> tuple[int, dict]:
        self.requests += 1
        if self.down:
            return -1, {}
        if method == "POST" and path == "/api/production/v1/uploads":
            time.sleep(self.slow)
            if self.open_uploads() >= 4:
                return 429, {"error": "upload_quota"}
            self.creates.append(json.loads(body)["sha256"])
        if path.startswith("/api/production/v1/uploads/"):
            upload = self.mock.uploads.get(path.split("/")[5])
            if upload is None:
                return 404, {"error": "not_found"}
            if body == b'{"cancel": true}':
                del self.mock.uploads[path.split("/")[5]]
                self.cancels += 1
                return 200, {}
            if path.endswith("/chunks") and self.chunk_fails:
                return 503, {"error": "unavailable"}
            if path.endswith("/finalize") and len(upload["buf"]) < upload["size"]:
                return 409, {"error": "upload_incomplete"}
        if path == "/api/production/v1/admission-contexts":
            if self.refuse:
                status, code = self.refuse[0] if len(self.refuse) == 1 else self.refuse.pop(0)
                return status, {"error": code}
            self.contexts += 1
        answer = self._real(method, path, headers, body)
        if path.endswith("/chunks") and self.on_chunk:
            then, self.on_chunk = self.on_chunk, None
            then()
        return answer


CLOSED = (409, "submission_reconciliation_required")  # the destination is not taken


class _Pc:
    """One PC: its data folder, watched folders and the processes started on it."""

    def __init__(self, tmp_path: Path, hub: _Hub):
        self.tmp, self.hub = tmp_path, hub
        self.local, self.folder = tmp_path / "pc-local", tmp_path / "exports"
        self.local.mkdir()
        self.folder.mkdir()
        self.dirs = submit_store.SubmitDirs.from_base(store.data_dirs(self.local))
        submit_store.save_submit_config(self.dirs, {
            "host": "127.0.0.1", "port": hub.mock.port, "ips": [], "tls_mode": "strict_ca_pinned",  # not "localhost": Windows tries ::1 first
            "ca_cert": str(hub.mock.cert_pem), "fp": hub.mock.fp})
        submit_store.save_submit_token(self.dirs, hub.mock.expected_token)
        self.child = tmp_path / "child.py"
        self.child.write_text(CHILD, encoding="utf-8")
        self.procs: list[subprocess.Popen] = []

    def start(self, *args: str, name: str = "", **env: str) -> subprocess.Popen:
        number = len(self.procs)
        out = self.tmp / f"out-{number}.txt"
        full = {**os.environ, "SW_PCSYNC": str(PCSYNC), "PYTHONIOENCODING": "utf-8", **env}
        full.pop("SW_CLOCK", None)
        if name:
            full["SW_CLOCK"] = str(self.tmp / f"clock-{name}")
        with open(out, "wb") as fh:
            proc = subprocess.Popen([sys.executable, str(self.child), "--localappdata", str(self.local), "--appdata",
                                     str(self.tmp / "pc-appdata"), *args], stdout=fh, stderr=subprocess.STDOUT, env=full)
        proc.out = out
        self.procs.append(proc)
        return proc

    def watch(self, folder: Path | None = None, *, name: str = "w", **env: str) -> subprocess.Popen:
        return self.start("submit-queue", "watch", str(folder or self.folder), "--interval", str(STEP), name=name, **env)

    def run(self, *args: str, **env: str) -> tuple[int, str]:
        proc = self.start(*args, **env)
        proc.wait(WAIT)
        return proc.returncode, self.said(proc)

    def said(self, proc: subprocess.Popen) -> str:
        return proc.out.read_text(encoding="utf-8", errors="replace")

    def clock(self, name: str = "w") -> float:
        try:
            return float((self.tmp / f"clock-{name}").read_text())
        except (OSError, ValueError):
            return 0.0

    def until(self, done, what: str, proc: subprocess.Popen | None = None) -> None:
        end = time.monotonic() + WAIT
        while not done():
            assert time.monotonic() < end, f"never: {what}; {self.said(self.procs[-1]) if self.procs else ''}"
            assert proc is None or proc.poll() is None, f"ended before: {what}; {self.said(proc)}"
            time.sleep(0.02)

    def passes(self, seconds: float, proc: subprocess.Popen, name: str = "w") -> None:
        end = self.clock(name) + seconds
        self.until(lambda: self.clock(name) >= end, f"{seconds} s passed", proc)

    @contextlib.contextmanager
    def held(self, proc: subprocess.Popen, name: str = "w"):
        """The watch stands still between two rounds while the test is inside."""
        gate, standing = self.tmp / f"clock-{name}.hold", self.tmp / f"clock-{name}.held"
        standing.unlink(missing_ok=True)
        gate.touch()
        try:
            self.until(standing.exists, "standing still", proc)
            yield
        finally:
            _soon(gate.unlink)

    def file(self, name: str, folder: Path | None = None, data: bytes = b"") -> str:
        data = data or f"; {name} {uuid.uuid4()}\n".encode()
        part = (folder or self.folder) / (name + ".part")
        part.write_bytes(data)
        _soon(lambda: os.replace(part, (folder or self.folder) / name))  # Windows: refused while the watch reads it
        return hashlib.sha256(data).hexdigest()

    def records(self) -> list[dict]:
        try:
            return json.loads(self.dirs.journal_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []

    def queued(self) -> list[str]:
        return sorted(r["filename"] for r in self.records())

    def staged(self) -> int:
        return len(list(self.dirs.staged_dir.iterdir())) if self.dirs.staged_dir.is_dir() else 0

    def stop(self) -> None:
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(WAIT)
        for proc in self.procs:
            assert "Traceback" not in self.said(proc), self.said(proc)


@pytest.fixture
def hub(tmp_path):
    hub = _Hub(tmp_path)
    with hub.mock:
        yield hub


@pytest.fixture
def pc(tmp_path, hub):
    pc = _Pc(tmp_path, hub)
    try:
        yield pc
    finally:
        pc.stop()


class _Unreadable:
    """A file another program holds (Windows), or one this user may not read (elsewhere)."""

    def __init__(self, path: Path):
        self.path = path
        if sys.platform == "win32":
            import msvcrt
            self.fh = open(path, "r+b")
            msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            if os.geteuid() == 0:
                pytest.skip("root reads every file")
            os.chmod(path, 0)

    def release(self) -> None:
        if sys.platform == "win32":
            import msvcrt
            self.fh.seek(0)
            msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            self.fh.close()
        else:
            os.chmod(self.path, 0o600)


def _delete(path: Path) -> None:
    """Deletes a file the watch may have open at this moment (Windows refuses that until it is closed)."""
    end = time.monotonic() + WAIT      # when the file has been held for too long to be a read
    while True:
        try:
            path.unlink()
            return
        except PermissionError:
            if time.monotonic() > end:
                raise
            time.sleep(0.05)


def test_a_destination_refused_for_40_hours_is_used_once_it_opens(pc, hub):
    for name in ("a.gcode", "b.gcode", "c.gcode"):
        pc.file(name)
    hub.refuse = [CLOSED]
    watch = pc.watch()
    pc.passes(40 * HOUR, watch)
    assert pc.queued() == [] and len(hub.creates) == 1 and pc.said(watch).count("not queued") == 1
    opened, hub.refuse = pc.clock(), []
    pc.until(lambda: len(pc.queued()) == 3, "three queued", watch)
    assert pc.clock() - opened <= HOUR + 2 * STEP and len(hub.creates) == 3


@pytest.mark.parametrize("answer", [(400, "invalid_request"), (422, "artifact_rejected")], ids=["400", "422"])
def test_a_question_refused_for_itself_passes_to_the_next_file(pc, hub, answer):
    pc.file("a.gcode")
    pc.file("b.gcode")
    hub.refuse = [CLOSED, answer, CLOSED]
    watch = pc.watch()
    pc.until(lambda: len(set(hub.creates)) == 2, "the second file asks", watch)
    hub.refuse = []
    pc.until(lambda: pc.queued() == ["b.gcode"], "b queued", watch)


@pytest.mark.parametrize("which", ["another file", "the asking file"])
def test_an_unreadable_file_holds_nobody_back(pc, hub, which):
    pc.file("a.gcode")
    hub.refuse = [CLOSED]
    watch = pc.watch()
    pc.until(lambda: len(hub.creates) == 1, "a asks", watch)
    pc.file("b.gcode")
    pc.file("c.gcode")
    pc.passes(2 * HOUR, watch)
    held = _Unreadable(pc.folder / ("c.gcode" if which == "another file" else "a.gcode"))
    try:
        if which == "another file":
            _delete(pc.folder / "a.gcode")
        hub.refuse = []
        want = ["b.gcode"] if which == "another file" else ["b.gcode", "c.gcode"]
        pc.until(lambda: pc.queued() == want, f"{want} queued", watch)
    finally:
        held.release()


def _one_of_each(pc, hub, digests: list[str]) -> None:
    assert sorted(hub.creates) == sorted(digests), "one copy of each"
    assert sorted(r["artifact_sha256"] for r in pc.records()) == sorted(digests), "one item of each"
    code, text = pc.run("submit-queue", "retry")
    assert code == 0, text
    assert len(hub.mock.jobs_by_key) == len(digests), "one job of each"


def test_two_watches_on_one_content_twenty_times(pc, hub):
    other = pc.tmp / "exports-2"
    other.mkdir()
    hub.slow = 0.05
    first, second = pc.watch(name="one"), pc.watch(other, name="two")
    pc.until(lambda: pc.clock("one") and pc.clock("two"), "both watch")
    digests = []
    for number in range(20):
        data = f"; {number} {uuid.uuid4()}\n".encode()
        digests.append(pc.file(f"f{number}.gcode", data=data))
        pc.file(f"f{number}.gcode", other, data)
        pc.until(lambda: len(pc.records()) > number, f"queued {number}", first)
        pc.passes(3 * STEP, first, "one")
        pc.passes(3 * STEP, second, "two")
    _one_of_each(pc, hub, digests)


def test_a_watch_beside_submit_queue_on_one_content_twenty_times(pc, hub):
    hub.slow = 0.05
    watch = pc.watch()
    pc.until(lambda: pc.clock(), "watching", watch)
    digests = []
    for number in range(20):
        digests.append(pc.file(f"f{number}.gcode"))
        time.sleep(0.02 * (number % 4))
        command = pc.start("submit", str(pc.folder / f"f{number}.gcode"), "--queue")
        command.wait(WAIT)
        said = pc.said(command)
        assert command.returncode == 0 or "already being sent" in said, said
        pc.until(lambda: len(pc.records()) > number, f"queued {number}", watch)
        pc.passes(3 * STEP, watch)
    assert hub.cancels == 0
    _one_of_each(pc, hub, digests)


def test_five_versions_during_a_fault_then_the_last_is_queued_within_an_hour(pc, hub):
    hub.chunk_fails = True
    watch = pc.watch()
    for number in range(5):
        with pc.held(watch):
            written = pc.clock()
            digest = pc.file("a.gcode", data=f"; version {number}\n".encode())
        pc.until(lambda: digest in hub.creates, f"version {number} tried", watch)
        assert pc.clock() - written <= 2 * HOUR, f"version {number} waited for an old upload's place"
    pc.passes(6 * HOUR, watch)
    assert pc.queued() == [] and hub.open_uploads() == 1 and hub.cancels == 4
    healed, hub.chunk_fails = pc.clock(), False
    pc.until(lambda: pc.queued() == ["a.gcode"], "queued", watch)
    assert pc.clock() - healed <= HOUR + 2 * STEP and pc.records()[0]["artifact_sha256"] == digest


def test_a_hub_away_for_48_hours_loses_nothing(pc, hub):
    hub.down = True
    pc.file("a.gcode")
    watch = pc.watch()
    pc.passes(48 * HOUR, watch)
    back, hub.down = pc.clock(), False
    pc.until(lambda: pc.queued() == ["a.gcode"], "queued", watch)
    said = pc.said(watch)
    assert pc.clock() - back <= HOUR + 2 * STEP and said.count("\n") == 1, said
    assert not re.search(r"\w+(Error|Exception|Disconnected|Read):", said), said


def test_a_kill_after_the_journal_write_then_a_second_order_makes_a_job(pc, hub):
    pc.file("a.gcode")
    watch = pc.watch(SW_KILL_BEFORE_DROP="1")
    watch.wait(WAIT)
    assert watch.returncode == 9 and pc.queued() == ["a.gcode"], pc.said(watch)
    assert submit_store.load_uploads(pc.dirs), "the row stayed"
    assert pc.run("submit-queue", "retry")[0] == 0 and len(hub.mock.jobs_by_key) == 1
    code, text = pc.run("submit", str(pc.folder / "a.gcode"), "--queue")
    assert code == 0 and "submitted" in text and len(hub.mock.jobs_by_key) == 2, text


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows refuses to replace a file another program has open")
def test_a_held_journal_for_ten_minutes_leaves_no_copy_more(pc, hub):
    pc.file("old.gcode")
    watch = pc.watch()
    pc.until(lambda: pc.queued() == ["old.gcode"], "old queued", watch)
    copies, sent = pc.staged(), hub.requests
    holder = open(pc.dirs.journal_file, "rb")
    try:
        pc.file("new.gcode")
        pc.passes(20 * STEP, watch)  # far more than ten minutes of tries
        assert pc.staged() == copies and hub.requests == sent, pc.said(watch)
    finally:
        holder.close()
    pc.until(lambda: pc.queued() == ["new.gcode", "old.gcode"], "new queued", watch)
    assert pc.staged() == copies + 1 and pc.said(watch).count("journal.json") == 1, pc.said(watch)


def test_a_new_version_waits_and_one_line_says_so(pc, hub):
    pc.file("a.gcode")
    watch = pc.watch()
    pc.until(lambda: pc.queued() == ["a.gcode"], "queued", watch)
    pc.file("a.gcode")
    pc.passes(8 * HOUR, watch)
    assert pc.said(watch).count("waits until the one already queued is sent") == 1, pc.said(watch)
    assert len(hub.creates) == 1


def test_a_file_written_over_during_its_upload_leaves_no_upload_open(pc, hub):
    big = submit_client.DEFAULT_CHUNK_BYTES * 2 + 10
    pc.file("a.gcode", data=b"a" * big)
    hub.on_chunk = lambda: (pc.folder / "a.gcode").write_bytes(b"shorter\n")
    watch = pc.watch()
    pc.until(lambda: pc.queued() == ["a.gcode"], "the new content queued", watch)
    assert hub.open_uploads() == 0 and hub.cancels == 1


def test_a_watch_that_finds_another_or_cannot_start_returns_not_0(pc, hub):
    first = pc.watch()
    pc.until(lambda: pc.clock(), "watching", first)
    code, text = pc.run("submit-queue", "watch", str(pc.folder), "--once")
    assert code == 1 and "already running" in text, text
    first.kill()
    first.wait(WAIT)
    _soon(lambda: shutil.rmtree(pc.dirs.queue_dir))  # Windows: the killed watch may hold its lock a moment longer
    pc.dirs.queue_dir.write_text("in the way", encoding="utf-8")
    code, text = pc.run("submit-queue", "watch", str(pc.folder), "--once")
    assert code == 1 and "cannot start" in text and "submit-queue" in text, text


@pytest.fixture
def ctrl_c_heard():
    """The programs this test starts hear Ctrl+C, also when the runner was started ignoring it (a background job)."""
    before = signal.signal(signal.SIGINT, signal.default_int_handler)  # a caught signal is the default one in a child
    yield
    signal.signal(signal.SIGINT, before)


@pytest.mark.skipif(sys.platform == "win32", reason="folder modes and SIGINT are POSIX")
def test_an_unreadable_folder_and_ctrl_c_end_without_a_traceback(pc, hub, ctrl_c_heard):
    if os.geteuid() == 0:
        pytest.skip("root reads every folder")
    os.chmod(pc.folder, 0)
    try:
        code, text = pc.run("submit-queue", "watch", str(pc.folder))
    finally:
        os.chmod(pc.folder, 0o700)
    assert code == 1 and "cannot start" in text and str(pc.folder) in text and "Error" not in text, text
    watch = pc.watch()
    pc.until(lambda: pc.clock(), "watching", watch)
    os.chmod(pc.folder, 0)
    try:
        pc.until(lambda: "cannot be read just now" in pc.said(watch), "said", watch)
    finally:
        os.chmod(pc.folder, 0o700)
    watch.send_signal(signal.SIGINT)
    watch.wait(WAIT)
    assert watch.returncode == 0 and "Watch stopped." in pc.said(watch), pc.said(watch)
    pc.file("a.gcode")
    hub.slow = 2.0
    command = pc.start("submit", str(pc.folder / "a.gcode"), "--queue")
    pc.until(lambda: hub.requests > 0, "uploading", command)
    command.send_signal(signal.SIGINT)
    command.wait(WAIT)
    assert command.returncode == 130 and pc.said(command).strip() == "Stopped.", pc.said(command)


def test_the_second_command_says_the_file_is_already_being_sent(pc, hub):
    digest = pc.file("a.gcode")
    cfg = submit_store.load_submit_config(pc.dirs)
    account = submit_client.SubmitClient(cfg, hub.mock.expected_token).account_key()
    with submit_store.content_lock(pc.dirs, account, digest, ""):
        for extra in (["--queue"], []):
            code, text = pc.run("submit", str(pc.folder / "a.gcode"), *extra)
            assert code == 1 and "already being sent" in text, text
        watch = pc.watch()
        pc.passes(8 * STEP, watch)
        assert pc.said(watch).count("already being sent") == 1 and hub.requests == 0, pc.said(watch)
    pc.until(lambda: pc.queued() == ["a.gcode"], "queued", watch)


COMMANDS = (("list",), ("retry",), ("reconcile",), ("new-order", "no-such-id", "--yes"), ("remove", "no-such-id", "--yes"), ("watch", "FOLDER", "--once"))  # all of submit-queue
NEEDS = {  # the commands (and `submit`) that read each queue file, so that they must name it
    "journal.json": {"list", "retry", "reconcile", "new-order", "remove", "watch", "submit"},
    "journal.lock": {"list", "retry", "reconcile", "new-order", "remove", "watch", "submit"},
    "uploads.json": {"watch", "submit"},
    "submit_config.json": {"retry", "reconcile", "new-order", "watch", "submit"},
}


@pytest.mark.parametrize("name", list(NEEDS))
@pytest.mark.parametrize("how", ["damaged", "folder", "closed"])
def test_every_command_with_a_damaged_queue_file(pc, hub, name, how):
    if name == "journal.lock" and how == "damaged":
        # The lock serialises access. An empty file is valid even when the journal has pending work.
        pc.dirs.ensure()
        lock = pc.dirs.queue_dir / submit_store.JOURNAL_LOCK
        lock.touch()
        assert lock.read_bytes() == b""
        digest = pc.file("a.gcode")
        source = pc.folder / "a.gcode"
        pending = submit_queue.enqueue(pc.dirs, None, source, context=_context())
        assert pending.status == "pending" and pending.artifact_sha256 == digest
        journal = pc.dirs.journal_file.read_bytes()
        code, text = pc.run("submit-queue", "list")
        assert code == 0 and pending.queue_id in text and "pending" in text and source.name in text, text
        again = submit_queue.enqueue(pc.dirs, None, source, context=_context())
        assert again.queue_id == pending.queue_id and pc.queued() == [source.name]
        assert pc.dirs.journal_file.read_bytes() == journal and lock.read_bytes() == b""
        assert pc.staged() == 1 and Path(pending.staged_path).read_bytes() == source.read_bytes()
        assert hub.requests == 0
        return
    path = pc.dirs.config if name == "submit_config.json" else pc.dirs.queue_dir / name
    pc.dirs.ensure()
    pc.file("a.gcode")
    held = None
    if how == "folder":
        path.unlink(missing_ok=True)
        path.mkdir()
    elif how == "damaged":
        path.write_text("{", encoding="utf-8")
    else:
        if not path.exists():
            path.write_text("[]", encoding="utf-8")
        held = _Unreadable(path)
    try:
        for command in (*COMMANDS, ("submit",)):
            args = [str(pc.folder) if a == "FOLDER" else a for a in command]
            code, text = (pc.run("submit", str(pc.folder / "a.gcode"), "--queue", SW_LOCK_WAIT="1")
                          if command == ("submit",) else pc.run("submit-queue", *args, SW_LOCK_WAIT="1"))
            assert "Traceback" not in text and not re.search(r"\w+(Error|Exception)\b", text), (command, text)
            if command[0] in NEEDS[name]:
                assert name in text, (command, code, text)
                assert code != 0 or command[0] == "watch", (command, text)
        assert hub.requests == 0 or name == "submit_config.json"
    finally:
        if held:
            held.release()


def test_two_folders_each_keep_their_own_question(pc, hub):
    other = pc.tmp / "exports-2"
    other.mkdir()
    for number in range(3):
        pc.file(f"a{number}.gcode")
        pc.file(f"b{number}.gcode", other)
    hub.refuse = [CLOSED]
    first, second = pc.watch(name="one"), pc.watch(other, name="two")
    pc.passes(10 * HOUR, first, "one")
    pc.passes(10 * HOUR, second, "two")
    assert len(hub.creates) == 2, "one stored file for each folder, however long"


# ---------- what no second process can time ----------

def _watch_here(monkeypatch, dirs, sender, folder: Path) -> None:
    """Two rounds of the watch in this process, with its clock stepped: the second one sends."""
    now = [0.0]
    monkeypatch.setattr(submit_queue, "time", types.SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda _seconds: now.__setitem__(0, now[0] + STEP)))
    submit_queue.watch_folder(dirs, sender, folder, max_ticks=2)


@pytest.mark.parametrize("when", ["while the file before it is sent", "during the first look", "right before its send"])
def test_a_file_exported_again_is_not_ordered_half_written(pc, hub, monkeypatch, when):
    pc.file("a.gcode")
    pc.file("b.gcode", data=b"; old\n" * 100)
    target, half = pc.folder / "b.gcode", b"; new and half written\n"
    real, looks = submit_store.sha256_file, []

    def write() -> None:
        target.write_bytes(half)

    def hashed(path):
        if Path(path) == target:
            looks.append(1)
            if len(looks) == {"during the first look": 1, "right before its send": 2}.get(when):
                write()
        return real(path)

    monkeypatch.setattr(submit_store, "sha256_file", hashed)
    if when == "while the file before it is sent":
        hub.on_chunk = write
    _watch_here(monkeypatch, pc.dirs, _client_for(hub.mock), pc.folder)
    assert pc.queued() == ["a.gcode"] and hashlib.sha256(half).hexdigest() not in hub.creates
    assert len(hub.creates) == 1


def test_a_refused_destination_is_marked_and_given_its_folder_in_one_write(pc, hub, monkeypatch):
    pc.file("a.gcode")
    hub.refuse = [CLOSED]
    real, marked = submit_store.put_upload, []

    def put(dirs, entry):
        if entry.get("refused"):
            marked.append(entry.get("folder"))
        real(dirs, entry)

    monkeypatch.setattr(submit_store, "put_upload", put)
    _watch_here(monkeypatch, pc.dirs, _client_for(hub.mock), pc.folder)
    assert marked and set(marked) == {os.path.realpath(pc.folder)}

def _context() -> dict:
    return {"admission_context_id": str(uuid.uuid4()), "admission_epoch": "e", "idempotency_key": str(uuid.uuid4())}


def test_the_look_under_the_journals_lock_and_a_watch_order_once(tmp_path):
    artifact = tmp_path / "part.gcode"
    artifact.write_bytes(b"G28\n")
    dirs = submit_store.SubmitDirs.from_base(tmp_path / "appdata")
    first = submit_queue.enqueue(dirs, None, artifact, context=_context())
    fields = {"artifact_sha256": first.artifact_sha256, "size_bytes": 4, "idempotency_key": "k2",
              "admission_context_id": "c2", "admission_epoch": "e", "context_issued_at": submit_store.utc_now_iso()}
    assert submit_store.stage_submission(dirs, artifact, once=True, **fields).queue_id == first.queue_id
    submit_store.update_record(dirs, first.queue_id, lambda r: setattr(r, "status", "submitted"))
    seen = submit_queue.enqueue(dirs, None, artifact, context=_context(), watching=True)
    assert seen.queue_id == first.queue_id and len(submit_store.list_records(dirs)) == 1
    again = submit_queue.enqueue(dirs, None, artifact, context=_context())  # a person orders it again
    assert again.queue_id != first.queue_id and len(submit_store.list_records(dirs)) == 2


@pytest.mark.parametrize("from_write", [1, 2], ids=["before-sending", "at-the-item"])
def test_a_journal_that_cannot_be_written_sends_nothing_and_keeps_no_copy(tmp_path, monkeypatch, from_write):
    real, writes = store._write_atomic, [0]

    def write(path, data, mode=0o600):
        if path.name == "journal.json":
            writes[0] += 1
            if writes[0] >= from_write:
                raise PermissionError(13, "Access is denied")
        real(path, data, mode)

    monkeypatch.setattr(store, "_write_atomic", write)
    artifact = tmp_path / "part.gcode"
    artifact.write_bytes(b"G28\n")
    dirs = submit_store.SubmitDirs.from_base(tmp_path / "appdata")
    with MockSubmitHub(tmp_path) as hub:
        sender = _client_for(hub)
        with pytest.raises(submit_store.QueueTrouble, match="journal.json"):
            submit_queue.enqueue(dirs, sender, artifact)
        assert (hub.requests == []) == (from_write == 1)
    assert list(dirs.staged_dir.iterdir()) == []


def test_retry_says_that_a_file_is_already_being_sent(tmp_path):
    artifact = tmp_path / "part.gcode"
    artifact.write_bytes(b"G28\n")
    dirs = submit_store.SubmitDirs.from_base(tmp_path / "appdata")
    queued = submit_queue.enqueue(dirs, None, artifact, context=_context())
    with MockSubmitHub(tmp_path) as hub:
        sender = _client_for(hub)
        with submit_store.content_lock(dirs, sender.account_key(), queued.artifact_sha256, ""):
            done = submit_queue.process_item(dirs, sender, queued.queue_id)
        assert hub.requests == []
    assert (done.status, done.last_error) == ("pending", f"busy: {submit_store.ALREADY_SENDING}")
