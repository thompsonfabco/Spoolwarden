"""The listener port is armed only when the listener's own unit holds it (AX-10): what answers on the port proves nothing. The
kernel's tables are a made tree here; the cases with a running systemd are in the report of this change."""
from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import threading
import types
from contextlib import contextmanager
from pathlib import Path

import pytest

from spoolwarden import apply, config, inventory_migration as migration, moonraker_takeover as takeover

UNIT_GROUP = "/system.slice/" + takeover.UNIT       # where systemd keeps the listener unit
STRANGER_GROUP = "/system.slice/nginx.service"      # another program's unit
USER_GROUP = "/user.slice/user-1000.slice/user@1000.service/app.slice/" + takeover.UNIT     # a user's own unit of the same name
SPEC = {"bind": "0.0.0.0", "clients": ["192.168.50.18"]}        # a listener policy with one printer
STATIC = Path(takeover.__file__).parent     # the package, which holds both page scripts
POSIX = pytest.mark.skipif(os.name != "posix", reason="the made /proc tree needs links named socket:[n]")      # the tests that build one
HEAD = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"     # the first line of /proc/net/tcp


class Proc:
    """A /proc tree: `listen` adds a socket, `process` one that holds sockets."""

    def __init__(self, root: Path):
        self.root = root
        (root / "net").mkdir(parents=True)
        for name in ("tcp", "tcp6"):
            (root / "net" / name).write_text(HEAD, encoding="ascii")

    def listen(self, inode: int, *, table="tcp", port=takeover.PORT, state="0A", uid=990):
        address = "00000000" if table == "tcp" else "0" * 32
        with (self.root / "net" / table).open("a", encoding="ascii") as f:
            f.write(f"   0: {address}:{port:04X} {address}:0000 {state} 00000000:00000000 00:00000000 00000000   {uid}        0 {inode} 1\n")

    def process(self, pid: int, group: str, *inodes: int, name="python3", threads=None, v1=False) -> Path:
        folder = self.root / str(pid)
        for tid in threads or [pid]:
            fds = folder / "task" / str(tid) / "fd"
            fds.mkdir(parents=True)
            os.symlink("/dev/null", fds / "0")
            if threads is None or tid == threads[-1]:
                for n, inode in enumerate(inodes, 3):
                    os.symlink(f"socket:[{inode}]", fds / str(n))
        rows = f"12:cpu,cpuacct:/other\n1:name=systemd:{group}\n0::/\n" if v1 else f"0::{group}\n"
        (folder / "cgroup").write_text(rows, encoding="utf-8")
        (folder / "comm").write_text(name + "\n", encoding="utf-8")
        return folder


@pytest.fixture
def proc(tmp_path, monkeypatch):
    made = Proc(tmp_path / "proc")
    monkeypatch.setattr(takeover, "PROC", made.root)
    monkeypatch.setattr(takeover, "PORT_LOOK_WAIT_S", 0)
    monkeypatch.setattr(takeover, "_unit_cgroup", lambda: UNIT_GROUP)
    monkeypatch.setattr(takeover, "_answers_as_listener", lambda: pytest.fail("what answers was asked"))     # never evidence for root
    return made


def _refused(**kw) -> takeover.PortOwnerError:
    with pytest.raises(takeover.PortOwnerError) as caught:
        takeover.require_port_owner(**kw)
    assert caught.value.reason in takeover.PORT_REASONS
    return caught.value


# ---------- who holds the port ----------

@POSIX
@pytest.mark.parametrize("tables", [("tcp",), ("tcp6",), ("tcp", "tcp6")])
def test_the_unit_alone_on_ipv4_ipv6_or_both_passes(proc, tables):
    for n, table in enumerate(tables):
        proc.listen(500 + n, table=table)
    proc.process(40, UNIT_GROUP, *range(500, 500 + len(tables)))
    proc.process(41, STRANGER_GROUP, 999)       # another program with another socket
    takeover.require_port_owner()
    takeover.require_port_owner(serving=True)


@POSIX
@pytest.mark.parametrize("mine, strange", [("tcp", "tcp6"), ("tcp6", "tcp"), ("tcp", "tcp")])
def test_one_foreign_socket_next_to_the_units_own_is_refused(proc, mine, strange):
    proc.listen(500, table=mine)
    proc.listen(501, table=strange)
    proc.process(40, UNIT_GROUP, 500)
    proc.process(41, STRANGER_GROUP, 501, name="nginx")
    for serving in (False, True):
        error = _refused(serving=serving)
        assert error.reason == "foreign" and f"Another program is using port {takeover.PORT} (nginx, process 41)." in str(error)


@POSIX
def test_a_second_holder_outside_the_unit_is_refused_also_when_it_comes_later(proc):
    """A socket handed over, or kept by a child that left the unit: the first holder is the unit, the second is not."""
    proc.listen(500)
    proc.process(40, UNIT_GROUP, 500)
    proc.process(7000, STRANGER_GROUP, 500, name="helper")
    assert _refused(serving=True).reason == "foreign"


@POSIX
def test_a_socket_that_systemd_or_another_unit_still_holds_is_refused(proc):
    proc.listen(500)
    proc.process(1, "/init.scope", 500, name="systemd")
    proc.process(40, UNIT_GROUP, 500)
    assert "(systemd, process 1)" in str(_refused(serving=True))


@POSIX
def test_a_socket_held_by_one_thread_only_is_seen(proc):
    proc.listen(500)
    proc.process(41, STRANGER_GROUP, 500, name="nginx", threads=[41, 42])
    assert _refused().reason == "foreign"


@POSIX
@pytest.mark.parametrize("group", [USER_GROUP, UNIT_GROUP + "x", "/", "/system.slice", "/docker/abc" + UNIT_GROUP])
def test_a_group_that_only_looks_like_the_unit_is_refused(proc, group):
    proc.listen(500)
    proc.process(40, group, 500)
    assert _refused(serving=True).reason == "foreign"


@POSIX
def test_a_group_below_the_unit_and_cgroup_v1_pass(proc):
    proc.listen(500)
    proc.listen(501, table="tcp6")
    proc.process(40, UNIT_GROUP + "/worker", 500)
    proc.process(41, UNIT_GROUP, 501, v1=True)
    takeover.require_port_owner(serving=True)


@POSIX
def test_a_foreign_process_on_cgroup_v1_is_refused(proc):
    proc.listen(500)
    proc.process(41, STRANGER_GROUP, 500, v1=True)
    assert _refused().reason == "foreign"


@POSIX
def test_a_holder_is_foreign_while_the_unit_does_not_run(proc, monkeypatch):
    monkeypatch.setattr(takeover, "_unit_cgroup", lambda: "")
    proc.listen(500)
    proc.process(41, "/", 500, name="nginx")
    assert _refused().reason == "foreign"


@POSIX
def test_a_free_port_passes_before_the_start_and_fails_after_it(proc):
    proc.listen(500, port=7913)                 # the inventory's own port
    proc.listen(501, state="01")                # a connection, not a listener
    proc.process(41, STRANGER_GROUP, 500, 501)
    takeover.require_port_owner()
    assert _refused(serving=True).reason == "stopped"


@POSIX
def test_a_socket_nobody_is_seen_holding_is_refused(proc):
    """A container or another network namespace can hold it out of sight; the old answer check let this through."""
    proc.listen(500)
    proc.process(40, UNIT_GROUP, 501)
    assert _refused().reason == "unseen"
    assert _refused(serving=True).reason == "unseen"


@POSIX
def test_a_process_that_ends_during_the_look_is_looked_at_again(proc, monkeypatch):
    """A holder that is gone by the time it is read proves nothing: the next look decides."""
    proc.listen(500)
    old = proc.process(40, UNIT_GROUP, 500)
    real, looks = takeover._process_cgroup, []

    def ends(pid):
        looks.append(pid)
        if pid == 40:
            shutil.rmtree(old, ignore_errors=True)
            if len(looks) == 1:
                proc.process(50, UNIT_GROUP, 500)       # the restarted unit
        return real(pid)

    monkeypatch.setattr(takeover, "_process_cgroup", ends)
    takeover.require_port_owner(serving=True)
    assert looks == [40, 50]


@POSIX
def test_a_number_that_another_process_took_over_is_not_believed(proc, monkeypatch):
    """The descriptor is read again after the group: a process number used anew does not lend its group to the socket."""
    proc.listen(500)
    folder = proc.process(40, UNIT_GROUP, 500)
    real = takeover._process_cgroup

    def swapped(pid):
        fd = folder / "task" / "40" / "fd" / "3"
        fd.unlink(missing_ok=True)
        os.symlink("socket:[777]", fd)
        return real(pid)

    monkeypatch.setattr(takeover, "_process_cgroup", swapped)
    assert _refused(serving=True).reason == "unseen"


@POSIX
def test_a_socket_that_opens_during_the_look_leaves_it_unsettled(proc, monkeypatch):
    proc.listen(500)
    proc.process(40, UNIT_GROUP, 500)
    real, looks = takeover._unit_cgroup, []

    def later():
        looks.append(1)
        if len(looks) == 1:
            proc.listen(501, table="tcp6")
            proc.process(41, STRANGER_GROUP, 501, name="nginx")
        return real()

    monkeypatch.setattr(takeover, "_unit_cgroup", later)
    assert _refused(serving=True).reason == "foreign" and len(looks) == 2


@POSIX
def test_a_kernel_without_ipv6_is_read(proc):
    (proc.root / "net" / "tcp6").unlink()
    proc.listen(500)
    proc.process(40, UNIT_GROUP, 500)
    takeover.require_port_owner(serving=True)


@POSIX
def test_proc_that_cannot_be_read_is_refused(proc, monkeypatch):
    proc.listen(500)
    proc.process(40, UNIT_GROUP, 500)
    real = Path.iterdir

    def hidden(self):
        if self.name == "task" and self.parent.name == "77":
            raise PermissionError("hidden")
        return real(self)

    proc.process(77, STRANGER_GROUP)
    monkeypatch.setattr(Path, "iterdir", hidden)
    assert _refused(serving=True).reason == "unreadable"        # somebody out of sight may hold it too
    monkeypatch.setattr(Path, "iterdir", real)
    (proc.root / "net" / "tcp").unlink()
    for serving in (False, True):
        assert _refused(serving=serving).reason == "unreadable"


@POSIX
def test_systemd_that_does_not_answer_is_refused(proc, monkeypatch):
    def silent():
        raise OSError("systemctl show: exit 1")

    monkeypatch.setattr(takeover, "_unit_cgroup", silent)
    proc.listen(500)
    proc.process(40, UNIT_GROUP, 500)
    assert _refused(serving=True).reason == "unreadable"


def test_the_units_group_is_asked_from_systemd(monkeypatch):
    answer = types.SimpleNamespace(returncode=0, stdout=UNIT_GROUP + "\n")
    asked = []
    monkeypatch.setattr(takeover.subprocess, "run", lambda argv, **kw: (asked.append(argv), answer)[1])
    assert takeover._unit_cgroup() == UNIT_GROUP
    assert asked == [["systemctl", "show", "--property=ControlGroup", "--value", takeover.UNIT]]
    answer.returncode = 1
    with pytest.raises(OSError):
        takeover._unit_cgroup()

    def hangs(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 10)

    monkeypatch.setattr(takeover.subprocess, "run", hangs)
    with pytest.raises(OSError):
        takeover._unit_cgroup()


@POSIX
def test_the_programs_own_name_is_shown_without_control_characters(proc):
    proc.listen(500)
    proc.process(41, STRANGER_GROUP, 500, name="ng\x1b[31m\tinx")
    assert "(ng[31minx, process 41)" in str(_refused())


def test_every_reason_has_a_text_for_the_owner():
    assert set(takeover.PORT_REASON_TEXT) == set(takeover.PORT_REASONS)
    for reason in takeover.PORT_REASONS:
        text = takeover.PortLook("other", reason).text()
        assert "{" not in text and (str(takeover.PORT) in text or reason == "stopped")     # stopped: the unit's own port went quiet


@POSIX
@pytest.mark.parametrize("uid, answers, shown", [(990, True, "listener"), (990, False, "other"), (1000, True, "other")])
def test_another_user_shows_the_unit_only_for_the_units_own_socket(proc, monkeypatch, uid, answers, shown):
    """The display of a user that cannot see the unit's process: a replayed answer on somebody else's socket is `other`."""
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(takeover, "_unit_uid", lambda: 990)
    monkeypatch.setattr(takeover, "_answers_as_listener", lambda: answers)
    assert takeover._port_holder() == "free"
    proc.listen(500, uid=uid)
    assert takeover._port_holder() == shown


# ---------- AX-10: a foreign listener that answers, against the real /proc ----------

@contextmanager
def _answering(body: bytes):
    """A program outside the unit that answers 200 with `body` on a port of its own; yields (start, port). It listens only
    after start(), as one that wins the port while the unit starts."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler, bind_and_activate=False)
    server.server_bind()        # the port is known, nothing listens yet

    def start():
        server.server_activate()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        started.append(True)

    started: list[bool] = []    # whether serve_forever runs and has to be stopped
    try:
        yield start, server.server_address[1]
    finally:
        if started:
            server.shutdown()
        server.server_close()


BODIES = pytest.mark.parametrize("body", [b"ok", json.dumps({"name": takeover.NAME}).encode()],
                                 ids=["any-200", "replayed-answer"])       # a plain 200, and the real listener's captured answer


@pytest.fixture
def root_side(monkeypatch):
    """The root side with nothing real applied: what was applied, what was saved; `on_start` runs when the unit is enabled."""
    seen = types.SimpleNamespace(actions=[], raw={"modules": {}, "inventory_backend": "native"}, on_start=lambda: None)

    def execute(actions):
        for action in actions:
            seen.actions.append(action)
            if action.kind == "enable":
                seen.on_start()

    monkeypatch.setattr(apply, "execute", execute)
    monkeypatch.setattr(config, "load_raw", lambda: dict(seen.raw))
    monkeypatch.setattr(config, "save", lambda cfg: (seen.raw.clear(), seen.raw.update(cfg)))
    monkeypatch.setattr(takeover, "_api_clients", lambda: types.SimpleNamespace(clients=(), bind=None, allow_entries=lambda: ()))
    monkeypatch.setattr(takeover, "_unit_cgroup", lambda: UNIT_GROUP, raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    return seen


def _armed(actions) -> list:
    return [a for a in actions if a.kind == "install_file" and a.arg[0] == str(takeover.POLICY) and json.loads(a.arg[1])["armed"]]


def _serve_on(monkeypatch, port):
    monkeypatch.setattr(takeover, "PORT", port)
    monkeypatch.setattr(takeover, "URL", f"http://127.0.0.1:{port}")


@POSIX
@BODIES
def test_a_program_that_takes_the_port_during_the_start_is_never_armed(root_side, monkeypatch, body):
    """Both ways to switch the listener on: following the printers and the API clients."""
    for go in (lambda: takeover._apply_policy(dict(root_side.raw), takeover.Policy.parse(SPEC)),
               lambda: takeover.sync_clients({**root_side.raw, "native_moonraker": SPEC}, None)):
        with _answering(body) as (start, port):
            _serve_on(monkeypatch, port)
            root_side.actions.clear()
            root_side.on_start = start
            with pytest.raises(takeover.TakeoverError, match=f"Another program is using port {port} "):
                go()
            assert [a.arg for a in root_side.actions if a.kind == "enable"] == [takeover.UNIT]     # it got as far as the start
            assert not _armed(root_side.actions)
            assert "native_moonraker" not in root_side.raw


@POSIX
@BODIES
def test_a_program_that_is_there_before_the_start_stops_it(root_side, monkeypatch, body):
    with _answering(body) as (start, port):
        _serve_on(monkeypatch, port)
        start()
        with pytest.raises(takeover.TakeoverError, match=f"Another program is using port {port} "):
            takeover._apply_policy(dict(root_side.raw), takeover.Policy.parse(SPEC))
        assert root_side.actions == [] and "native_moonraker" not in root_side.raw


@POSIX
@BODIES
def test_a_migration_does_not_arm_a_program_that_took_the_port(root_side, monkeypatch, body):
    ran = []        # the systemctl calls
    with _answering(body) as (start, port):
        _serve_on(monkeypatch, port)

        def systemctl(*args):
            ran.append(args)
            if args == ("start", takeover.UNIT):
                start()

        monkeypatch.setattr(migration, "_systemctl", systemctl)
        monkeypatch.setattr(migration, "_wait_native", lambda: None)
        monkeypatch.setattr(migration, "_wait_takeover", lambda: None)      # it answered, as a replay does
        with pytest.raises(migration.MigrationError, match=f"Another program is using port {port} .*modules apply"):
            migration.finish({}, [migration.HUB], takeover.Policy.parse(SPEC), lambda _: None)
    assert not _armed(root_side.actions) and ("enable", takeover.UNIT) not in ran
    assert ran[-1] == ("start", migration.HUB)      # the Hub comes back all the same


# ---------- the order, and a start that is as before ----------

def test_the_unit_is_checked_before_the_start_and_again_before_the_arming(root_side, monkeypatch):
    order = []
    monkeypatch.setattr(takeover, "require_port_owner", lambda *, serving=False: order.append(("check", serving)))
    monkeypatch.setattr(apply, "execute", lambda actions: order.extend(a.kind if a.kind != "install_file" else Path(a.arg[0]).name for a in actions))
    takeover._apply_policy(dict(root_side.raw), takeover.Policy.parse(SPEC))
    policy = takeover.POLICY.name
    assert order[0] == ("check", False) and order[-3:] == ["wait_http", ("check", True), policy]
    assert order.count(("check", False)) == order.count(("check", True)) == 1


def test_a_start_that_fails_names_the_program_on_the_port_when_there_is_one(root_side, monkeypatch):
    def fails(actions):
        raise apply.ApplyError("wait_http", "did not answer", "see the log")

    looks = [takeover.PortLook("free"), takeover.PortLook("other", "foreign", "nginx, process 12")]
    monkeypatch.setattr(takeover, "_look", lambda: looks.pop(0))
    monkeypatch.setattr(apply, "execute", fails)
    with pytest.raises(takeover.TakeoverError, match=r"\(nginx, process 12\)"):
        takeover._apply_policy(dict(root_side.raw), takeover.Policy.parse(SPEC))
    assert "native_moonraker" not in root_side.raw


def test_a_hub_without_the_listener_never_looks_at_the_port(root_side, monkeypatch):
    monkeypatch.setattr(takeover, "_look", lambda: pytest.fail("the port was looked at"))
    monkeypatch.setattr(migration, "_systemctl", lambda *args: None)
    monkeypatch.setattr(migration, "_wait_native", lambda: None)
    takeover.sync_clients(dict(root_side.raw), None)
    migration.finish({}, [migration.HUB], None, lambda _: None)
    assert not _armed(root_side.actions)


# ---------- where the owner reads it ----------

def _node(tmp_path, script: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("needs Node")
    (tmp_path / "h.mjs").write_text(script, encoding="utf-8")
    run = subprocess.run([node, str(tmp_path / "h.mjs")], capture_output=True, encoding="utf-8", timeout=60)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def _function(path: str, name: str) -> str:
    js = (STATIC / path).read_text(encoding="utf-8")
    start = js.index(f"function {name}(")
    return js[start:js.index("\n}", start) + 2]


def test_the_web_app_says_the_port_is_taken(tmp_path):
    out = _node(tmp_path, """
const ft = (key) => key, handoff = () => "", note = (kind, text) => kind + ":" + text;
const h = (tag, props, ...kids) => kids.join(""), group = (title, ...kids) => kids.join("|");
""" + _function("web/static/app-inventory.js", "klipperBlock") + """
const show = (on, port_holder) => klipperBlock({ listener: { on, port_holder } });
console.log(JSON.stringify([show(true, "other"), show(true, "listener"), show(false, "other")]));
""")
    assert out[0].startswith("warn:inv_klipper_port_taken") and "inv_klipper_on" not in out[0]
    assert out[1].startswith("inv_klipper_on") and out[2].startswith("inv_klipper_off")


def test_the_console_screen_says_the_port_is_taken(tmp_path):
    out = _node(tmp_path, """
const said = [];
const T = (key) => key, line = (text) => text, hubText = (text) => text, startJob = () => {}, settingAct = () => {};
const h = () => ({ replaceChildren() {} }), sbox = () => ({}), block = (...kids) => kids;
const say = (box, text, ok) => said.push([text, ok]);
const SW = { btn: () => null };
let holder;
const api = () => Promise.resolve({ printers: [], listener: { on: true, port_holder: holder } });
""" + _function("setup_static/setup_inventory_screens.js", "klipperScreen") + """
const out = {};
for (holder of ["other", "listener", "free"]) {
  said.length = 0;
  klipperScreen({});
  await new Promise((done) => setTimeout(done, 0));
  out[holder] = [...said];
}
console.log(JSON.stringify(out));
""")
    assert out == {"other": [["inv_klipper_port_taken", False]], "listener": [], "free": []}
