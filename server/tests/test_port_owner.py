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
    monkeypatch.setattr(takeover, "_answer_is_ours", lambda: True)      # the proof of the answer has its own tests below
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
@pytest.mark.parametrize("uid, answers, shown, reason", [(990, True, "listener", ""), (990, False, "other", "unconfirmed"),
                                                         (1000, True, "other", "foreign")])
def test_another_user_shows_the_unit_only_for_the_units_own_socket(proc, monkeypatch, uid, answers, shown, reason):
    """The display of a user that cannot see the unit's process: a replayed answer on somebody else's socket is `other`."""
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(takeover, "_unit_uid", lambda: 990)
    monkeypatch.setattr(takeover, "_answers_as_listener", lambda: answers)
    assert takeover._port_holder() == "free"
    proc.listen(500, uid=uid)
    assert takeover._port_holder() == shown
    assert takeover._port_look() == takeover.PortLook(shown, reason)        # a program is named only when one was seen
    assert takeover._port_reason(shown) == reason


@POSIX
def test_a_unit_user_that_does_not_exist_leaves_the_holder_unconfirmed_not_foreign(proc, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(takeover, "_unit_uid", lambda: None)
    proc.listen(500, uid=1000)
    assert takeover._port_look() == takeover.PortLook("other", "unconfirmed")


@POSIX
@pytest.mark.parametrize("error", [OSError("no /proc"), ValueError("bad row")])
def test_a_display_that_cannot_read_the_tables_says_free_not_another_program(proc, monkeypatch, error):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    def broken():
        raise error

    monkeypatch.setattr(takeover, "_port_sockets", broken)
    assert takeover._port_look() == takeover.PortLook("free") and takeover._port_reason("free") == ""


@POSIX
@pytest.mark.parametrize("reason", ["unseen", "unreadable", "stopped", "unproven"])
def test_the_state_carries_what_the_root_check_knows(proc, monkeypatch, reason):
    """Root's reasons reach the display as they are: only `foreign` names a program."""
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(takeover, "_look", lambda: takeover.PortLook("other", reason))
    assert takeover._port_reason("other") == reason
    monkeypatch.setattr(takeover, "_look", lambda: takeover.PortLook("free"))
    assert takeover._port_reason("other") == ""         # it settled in between: nothing is known


# ---------- a redirect of the port: the unit holds the socket, the traffic goes to another program ----------

@POSIX
def test_a_port_that_is_redirected_is_refused_before_the_arming_not_before_the_start(proc, monkeypatch):
    """NAT (a container publishing the port without a proxy, a firewall rule) leaves the unit as the only holder, and the
    answer comes from the program the traffic is sent to."""
    proc.listen(500)
    proc.process(40, UNIT_GROUP, 500)
    monkeypatch.setattr(takeover, "_answer_is_ours", lambda: False)
    takeover.require_port_owner()                       # before the start: nothing to prove yet
    refused = _refused(serving=True)
    assert refused.reason == "unproven"
    assert "redirect" in str(refused) and str(takeover.PORT) in str(refused)


@POSIX
def test_a_redirect_is_refused_at_once_not_after_ten_looks(proc, monkeypatch):
    proc.listen(500)
    proc.process(40, UNIT_GROUP, 500)
    asked = []      # how often the answer was asked for
    monkeypatch.setattr(takeover, "_answer_is_ours", lambda: asked.append(1) or False)
    _refused(serving=True)
    assert len(asked) == 1


def test_the_proof_is_asked_only_by_the_check_before_the_arming(proc, monkeypatch):
    proc.listen(500)
    proc.process(40, UNIT_GROUP, 500)
    monkeypatch.setattr(takeover, "_answer_is_ours", lambda: pytest.fail("the proof was asked"))
    assert takeover._look().holder == "listener"        # the display never asks for it
    takeover.require_port_owner()


@contextmanager
def _unit_answering(tmp_path, monkeypatch, *, key, proving=True, replay=None):
    """A program on a port of its own that answers the challenge as the unit does (with `key`), or, with `replay`, always with
    that body. The secret file of the made unit is `key` (None: no file)."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            nonce = self.path.partition("nonce=")[2]
            body = replay if replay is not None else {"name": takeover.NAME}
            if replay is None and proving and key is not None:
                body["proof"] = takeover.ready_proof(key, nonce)
            raw = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    secret = tmp_path / "ready-key"
    if key is not None:
        secret.write_text(key, encoding="ascii")
    monkeypatch.setattr(takeover, "READY_KEY", secret)
    monkeypatch.setattr(takeover, "_lan_hosts", lambda: [])         # the network side has its own tests below
    monkeypatch.setattr(takeover, "_nat_redirects", lambda: False)  # and so have the NAT rules
    _serve_on(monkeypatch, server.server_address[1])
    try:
        yield
    finally:
        server.shutdown()
        server.server_close()


KEY = "ab" * 32     # a secret of one start


def test_an_answer_with_the_proof_of_the_secret_is_ours(tmp_path, monkeypatch):
    with _unit_answering(tmp_path, monkeypatch, key=KEY):
        assert takeover._answer_is_ours() is True


@pytest.mark.parametrize("replay", [{"name": takeover.NAME}, {"name": takeover.NAME, "proof": "0" * 64},
                                    {"name": takeover.NAME, "proof": takeover.ready_proof(KEY, "1" * 32)}],
                         ids=["no-proof", "made-up-proof", "proof-captured-for-another-challenge"])
def test_a_foreign_answer_that_copies_the_unit_is_not_ours(tmp_path, monkeypatch, replay):
    with _unit_answering(tmp_path, monkeypatch, key=KEY, replay=replay):
        assert takeover._answer_is_ours() is False


def test_an_answer_with_another_secret_is_not_ours(tmp_path, monkeypatch):
    with _unit_answering(tmp_path, monkeypatch, key=KEY) as _:
        monkeypatch.setattr(takeover, "READY_KEY", tmp_path / "other-key")
        (tmp_path / "other-key").write_text("cd" * 32, encoding="ascii")
        assert takeover._answer_is_ours() is False


@pytest.mark.parametrize("text", [None, "", "short", "zz" * 32, "ab" * 33])
def test_without_a_well_formed_secret_nothing_is_ours(tmp_path, monkeypatch, text):
    with _unit_answering(tmp_path, monkeypatch, key=KEY):
        if text is None:
            (tmp_path / "ready-key").unlink()
        else:
            (tmp_path / "ready-key").write_text(text, encoding="ascii")
        assert takeover._answer_is_ours() is False


def test_an_answer_that_is_not_json_or_does_not_come_is_not_ours(tmp_path, monkeypatch):
    with _unit_answering(tmp_path, monkeypatch, key=KEY, replay=["not", "a", "mapping"]):
        assert takeover._answer_is_ours() is False
    _serve_on(monkeypatch, 1)       # nothing listens there
    assert takeover._answer_is_ours() is False


def _on(address: str, port: int, body_of):
    """A program that answers on `address`:`port` with `body_of(nonce)`; yields the server (shut down by the caller)."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            raw = json.dumps(body_of(self.path.partition("nonce=")[2])).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer((address, port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@POSIX
@pytest.mark.parametrize("lan_is_ours", [True, False])
def test_the_answer_on_this_computers_own_network_address_is_proved_too(tmp_path, monkeypatch, lan_is_ours):
    """A redirect of the traffic to this computer's network address (not to 127.0.0.1) leaves the loopback proof intact: the
    network address is challenged as well. 127.0.0.2 stands for it: the same computer, another address."""
    unit = lambda nonce: {"name": takeover.NAME, "proof": takeover.ready_proof(KEY, nonce)}     # noqa: E731
    foreign = lambda nonce: {"name": takeover.NAME}                                              # noqa: E731
    first = _on("127.0.0.1", 0, unit)
    port = first.server_address[1]
    try:
        second = _on("127.0.0.2", port, unit if lan_is_ours else foreign)
    except OSError:
        first.shutdown()
        pytest.skip("this computer has no 127.0.0.2")
    (tmp_path / "ready-key").write_text(KEY, encoding="ascii")
    monkeypatch.setattr(takeover, "READY_KEY", tmp_path / "ready-key")
    monkeypatch.setattr(takeover, "_lan_hosts", lambda: ["127.0.0.2"])
    monkeypatch.setattr(takeover, "_nat_redirects", lambda: False)
    _serve_on(monkeypatch, port)
    try:
        assert takeover._answer_is_ours() is lan_is_ours
    finally:
        for server in (first, second):
            server.shutdown()
            server.server_close()


NFT = """table ip nat {
\tchain prerouting {
\t\ttype nat hook prerouting priority dstnat; policy accept;
\t\tiifname "br-lan" tcp dport %s dnat to 192.0.2.9:80
\t}
}"""     # a redirect that only traffic from the network meets, as nft lists it
IPT = "-A PREROUTING -i eth0 -p tcp -m tcp --dport %s -j DNAT --to-destination 192.0.2.9:80"     # the same, as iptables lists it


@pytest.mark.parametrize("listing, redirected", [
    (NFT % takeover.PORT, True), (IPT % takeover.PORT, True), (IPT % (takeover.PORT + 1), False), (IPT % (takeover.PORT * 10 + 1), False),
    (IPT % f"{takeover.PORT - 5}:{takeover.PORT + 5}", True), (IPT % f"{takeover.PORT + 1}:{takeover.PORT + 9}", False),
    ("-A POSTROUTING -s 192.0.2.0/24 -j MASQUERADE", False), ("-A PREROUTING -p tcp -m tcp --dport 80 -j REDIRECT --to-ports 8080", False),
    (f"-A INPUT -p tcp --dport {takeover.PORT} -j ACCEPT", False), ("", False)],
    ids=["nft", "iptables", "other-port", "longer-number", "range-with-it", "range-without", "masquerade", "other-redirect", "accept", "empty"])
def test_a_nat_rule_for_the_port_is_seen_in_a_listing(listing, redirected):
    assert takeover._redirects_port(listing) is redirected


@pytest.mark.parametrize("listing", [
    "-A DOCKER ! -i docker0 -p tcp -m tcp --dport 8080 -j DNAT --to-destination 172.17.0.2:8080",
    "-A DOCKER -p tcp -m tcp --dport 8123 -j DNAT --to-destination 172.18.0.5:8123",
    "\t\ttcp dport 9000 dnat to 192.168.1.20:9000",
    "\t\ttcp dport 8000 dnat ip to 10.0.0.250:8000",
    f"\t\ttcp dport 80 redirect to :{takeover.PORT}",
], ids=["docker", "home-assistant", "nft", "nft-ip", "onto-the-port"])
def test_the_target_of_a_port_forward_is_not_taken_for_a_port_range(listing):
    assert takeover._redirects_port(listing) is False


def _nft(*blocks: str) -> str:
    return "table ip nat {\n" + "\n".join(blocks) + "\n}"


PRE = "chain prerouting {\n type nat hook prerouting priority dstnat; policy accept;\n %s\n}"     # an nft chain with one rule
AWAY = "chain away {\n dnat to 192.0.2.9:80\n}"                                                 # one that redirects all it gets


@pytest.mark.parametrize("listing, redirected", [
    (_nft("set ports {\n type inet_service\n elements = { 80,\n %s }\n}" % takeover.PORT, PRE % "tcp dport @ports dnat to 192.0.2.9:80"), True),
    (_nft("set ports {\n type inet_service\n elements = { 80, 81 }\n}", PRE % "tcp dport @ports dnat to 192.0.2.9:80"), False),
    (_nft(PRE % ("tcp dport { 80, %s } dnat to 192.0.2.9:80" % takeover.PORT)), True),
    (_nft(PRE % ("tcp dport %s jump away" % takeover.PORT), AWAY), True),
    (_nft(PRE % ("tcp dport %s jump away" % (takeover.PORT + 1)), AWAY), False),
    (_nft(PRE % ("tcp dport vmap { %s : jump away, 80 : accept }" % takeover.PORT), AWAY), True),
    (_nft(PRE % ("dnat ip to tcp dport map { %s : 192.0.2.9 . 80 }" % takeover.PORT)), True),
    (f"-A PREROUTING -p tcp -m tcp --dport {takeover.PORT} -j R4AWAY\n-A R4AWAY -p tcp -j DNAT --to-destination 192.0.2.9:80", True),
    (f"-A PREROUTING -p tcp --dport {takeover.PORT} -j ONE\n-A ONE -j TWO\n-A TWO -j REDIRECT --to-ports 80", True),
    (f"-A PREROUTING -p tcp -m multiport --dports 80,{takeover.PORT} -j DNAT --to-destination 192.0.2.9", True),
    (f"-A PREROUTING -p tcp --dport {takeover.PORT} -j QUIET\n-A QUIET -j RETURN", False),
], ids=["named-set", "named-set-without", "written-set", "nft-jump", "nft-jump-other-port", "verdict-map", "map",
        "iptables-jump", "two-jumps", "multiport", "jump-to-no-redirect"])
def test_an_indirect_rule_for_the_port_is_seen(listing, redirected):
    assert takeover._redirects_port(listing) is redirected


PORT_SET = "set ports {\n type inet_service\n elements = { 80,\n %s }\n}"  # a named set of an nft listing


@pytest.mark.parametrize("listing", [
    _nft(PORT_SET % f"{takeover.PORT} counter packets 0 bytes 0", PRE % "tcp dport @ports dnat to 192.0.2.9:80"),
    _nft(PORT_SET % f"{takeover.PORT} timeout 1h expires 59m", PRE % "tcp dport @ports dnat to 192.0.2.9:80"),
    _nft(PRE % ("tcp dport . ip daddr { %s . 192.0.2.5 } dnat to 192.0.2.9:80" % takeover.PORT)),
    _nft("set pairs {\n type inet_service . ipv4_addr\n elements = { %s . 192.0.2.5 }\n}" % takeover.PORT,
         PRE % "tcp dport . ip daddr @pairs dnat to 192.0.2.9:80"),
], ids=["element-counter", "element-timeout", "port-first", "port-first-named"])
def test_a_port_in_a_set_element_with_extras_or_before_an_address_is_seen(listing):
    assert takeover._redirects_port(listing) is True


@pytest.mark.parametrize("comment", ['"dnat for the web shop"', '"redirect \\"old\\""', "tproxy"],
                         ids=["quoted", "with-quotes", "bare"])
def test_a_comment_that_names_an_action_does_not_hide_the_port(comment):
    listing = f"-A PREROUTING -p tcp -m comment --comment {comment} -m tcp --dport {takeover.PORT} -j DNAT --to-destination 192.0.2.9"
    assert takeover._redirects_port(listing) is True


def test_the_nat_rules_of_the_computer_are_read_with_every_tool_there_is(monkeypatch):
    ran = []        # the commands asked

    def run(command, **kw):
        ran.append(tuple(command))
        if command[0] == "nft":
            raise FileNotFoundError(command[0])           # not installed: shows nothing
        return types.SimpleNamespace(stdout=IPT % takeover.PORT if command[0] == "ip6tables" else "")

    monkeypatch.setattr(subprocess, "run", run)
    assert takeover._nat_redirects() is True and [c[0] for c in ran] == ["nft", "iptables", "ip6tables"]
    monkeypatch.setattr(subprocess, "run", lambda command, **kw: types.SimpleNamespace(stdout=""))
    assert takeover._nat_redirects() is False


def test_a_tool_that_times_out_shows_nothing(monkeypatch):
    def run(command, **kw):
        raise subprocess.TimeoutExpired(command, 5)

    monkeypatch.setattr(subprocess, "run", run)
    assert takeover._nat_redirects() is False


def test_a_nat_rule_for_the_port_means_the_answer_is_not_ours(tmp_path, monkeypatch):
    with _unit_answering(tmp_path, monkeypatch, key=KEY):
        assert takeover._answer_is_ours() is True
        monkeypatch.setattr(takeover, "_nat_redirects", lambda: True)
        assert takeover._answer_is_ours() is False


@pytest.mark.parametrize("bind, hosts", [("0.0.0.0", ["192.0.2.5"]), ("127.0.0.1", []), (None, ["192.0.2.5"])])
def test_the_network_addresses_are_challenged_only_when_the_listener_binds_them(monkeypatch, bind, hosts):
    from spoolwarden import pairing
    monkeypatch.setattr(pairing, "local_ips", lambda: ["192.0.2.5"])
    monkeypatch.setattr(takeover, "read_admission", lambda path=None: (None if bind is None else takeover.Policy(bind, ("127.0.0.1",)), True))
    assert takeover._lan_hosts() == hosts


def test_an_unreadable_policy_still_has_the_network_addresses_challenged(monkeypatch):
    from spoolwarden import pairing
    monkeypatch.setattr(pairing, "local_ips", lambda: ["192.0.2.5"])
    def broken(path=None):
        raise OSError("gone")

    monkeypatch.setattr(takeover, "read_admission", broken)
    assert takeover._lan_hosts() == ["192.0.2.5"]


def test_a_client_list_makes_a_loopback_policy_listen_on_the_network(monkeypatch):
    from spoolwarden import pairing
    monkeypatch.setattr(pairing, "local_ips", lambda: ["192.0.2.5"])
    monkeypatch.setattr(takeover, "read_admission", lambda path=None: (takeover.Policy("127.0.0.1", ("127.0.0.1",)), True))
    monkeypatch.setattr(takeover, "_api_clients", lambda: types.SimpleNamespace(clients=("one",), bind=None))
    assert takeover._lan_hosts() == ["192.0.2.5"]


@POSIX
def test_a_secret_is_made_for_each_start_for_the_units_user_alone(tmp_path, monkeypatch):
    import pwd
    me = pwd.getpwuid(os.getuid())
    monkeypatch.setattr(pwd, "getpwnam", lambda name: me if name == takeover.UNIT_USER else pytest.fail(name))
    target = tmp_path / "ready-key"
    takeover.prepare_ready_key(target)
    first = takeover.read_ready_key(target)
    takeover.prepare_ready_key(target)
    assert first is not None and takeover.read_ready_key(target) not in (None, first)
    assert target.stat().st_mode & 0o777 == 0o400 and not list(tmp_path.glob("*.new"))


def test_the_unit_makes_the_secret_before_it_starts_and_owns_the_folder():
    unit = (Path(takeover.__file__).parents[2] / "install" / "systemd" / takeover.UNIT).read_text(encoding="utf-8")
    pre = [row for row in unit.splitlines() if row.startswith("ExecStartPre=+") and "prepare_ready_key" in row]
    assert len(pre) == 1 and unit.index(pre[0]) < unit.index("ExecStart=/")
    assert "RuntimeDirectory=" + takeover.READY_KEY.parent.name in unit and "RuntimeDirectoryMode=0700" in unit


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
            if args == ("restart", takeover.UNIT):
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
    # on stdin: plain Node with no browser, so no script file that would count as a browser driver
    run = subprocess.run([node, "--input-type=module"], input=script, cwd=tmp_path, capture_output=True,
                         encoding="utf-8", timeout=60)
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
const show = (on, port_holder, port_reason) => klipperBlock({ listener: { on, port_holder, port_reason } });
console.log(JSON.stringify([show(true, "other", "foreign"), show(true, "listener", ""), show(false, "other", "foreign"),
                            show(true, "other", "unconfirmed"), show(true, "other", ""), show(true, "other", "unseen")]));
""")
    assert out[0].startswith("warn:inv_klipper_port_taken") and "inv_klipper_on" not in out[0]
    assert out[1].startswith("inv_klipper_on") and out[2].startswith("inv_klipper_off")
    assert [o.split("|")[0].split(":") for o in out[3:]] == [["warn", "inv_klipper_port_unconfirmed"]] * 3     # nothing seen: not "another program"


def test_the_console_screen_says_the_port_is_taken(tmp_path):
    out = _node(tmp_path, """
const said = [];
const T = (key) => key, line = (text) => text, hubText = (text) => text, startJob = () => {}, settingAct = () => {};
const h = () => ({ replaceChildren() {} }), sbox = () => ({}), block = (...kids) => kids;
const say = (box, text, ok) => said.push([text, ok]);
const SW = { btn: () => null };
let holder, on = true, reason = "foreign";
const api = () => Promise.resolve({ printers: [], listener: { on, port_holder: holder, port_reason: reason } });
""" + _function("setup_static/setup_inventory_screens.js", "klipperScreen") + """
const out = {};
for (holder of ["other", "listener", "free"]) {
  said.length = 0;
  klipperScreen({});
  await new Promise((done) => setTimeout(done, 0));
  out[holder] = [...said];
}
on = false;     // the switch is off: the program on the port is no news
holder = "other";
said.length = 0;
klipperScreen({});
await new Promise((done) => setTimeout(done, 0));
out.off = [...said];
on = true;      // on, a program on the port that nobody was seen to run
reason = "unconfirmed";
said.length = 0;
klipperScreen({});
await new Promise((done) => setTimeout(done, 0));
out.unconfirmed = [...said];
console.log(JSON.stringify(out));
""")
    assert out == {"other": [["inv_klipper_port_taken", False]], "listener": [], "free": [], "off": [], "unconfirmed": [["inv_klipper_port_unconfirmed", False]]}


def test_the_refusal_names_its_three_missed_forms_as_examples():
    assert "for example" in takeover.PORT_REASON_TEXT["unproven"]
