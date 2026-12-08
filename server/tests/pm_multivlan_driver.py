"""Isolated Linux-only 3-VLAN dual-stack harness for print-management boundary tests."""
from __future__ import annotations

import argparse
import contextlib
from email.parser import BytesParser
from email.policy import default as email_policy
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import secrets
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request


# Documentation-only prefixes; only the private router forwards between these VLANs.
NETWORKS = {
    "hub": (101, "192.0.2.2/27", "192.0.2.1", "fd00:109:1::2/64", "fd00:109:1::1"),
    "client": (102, "192.0.2.66/27", "192.0.2.65", "fd00:109:2::2/64", "fd00:109:2::1"),
    "device": (103, "198.51.100.2/27", "198.51.100.1", "fd00:109:3::2/64", "fd00:109:3::1"),
}
SCRIPT = str(Path(__file__).resolve())  # Absolute path to this driver script for namespace re-exec.
VALID_MODES = ("at033", "at034", "at055", "at042")  # Supported isolated multi-VLAN test modes.
DEVICE_LOCAL_IPS = frozenset({"127.0.0.1", "::1", "198.51.100.2", "fd00:109:3::2"})  # Allowed callers for local external_start.
CANONICAL_SETTINGS = {"printer": {"kinematics": "corexy"}}  # Deterministic Klipper settings for config digesting.
CANONICAL_BACKEND = {"job_queue": {"automatic_transition": False, "load_on_startup": False}}  # Deterministic Moonraker backend config.
KLIPPER_VERSION = "v0.12.0-fixture"  # Mock Klipper software version reported on /printer/info.
MOONRAKER_VERSION = "v0.8.0-fixture"  # Mock Moonraker software version reported on /server/info.


def run(*args, data=None, timeout=15):
    """Run a host/namespace command and return stdout text."""
    return subprocess.run(
        list(map(str, args)),
        input=data,
        text=True,
        check=True,
        stdout=subprocess.PIPE,
        timeout=timeout,
    ).stdout


def topology(ns):
    """Create the 802.1Q VLAN-filtered bridge, veth trunks, and router/role namespaces."""
    def ip(name, *args):
        return run("ip", "-n", ns[name], *args)

    run("ip", "link", "add", "fabric", "type", "bridge", "vlan_filtering", "1", "vlan_default_pvid", "0")
    run("ip", "link", "set", "fabric", "up")
    for idx, name in enumerate(ns):
        run("ip", "netns", "add", ns[name])
        host = "trunk" + str(idx)
        run("ip", "link", "add", host, "type", "veth", "peer", "name", "line0")
        run("ip", "link", "set", "line0", "netns", ns[name])
        run("ip", "link", "set", host, "master", "fabric")
        run("ip", "link", "set", host, "up")
        ip(name, "link", "set", "lo", "up")
        ip(name, "link", "set", "line0", "up")
        for role, (vid, ipv4, gw4, ipv6, gw6) in NETWORKS.items():
            if name not in ("router", role):
                continue
            iface = "v" + str(vid)
            run("bridge", "vlan", "add", "dev", host, "vid", vid)
            ip(name, "link", "add", "link", "line0", "name", iface, "type", "vlan", "id", vid)
            ip(name, "addr", "add", gw4 + "/27" if name == "router" else ipv4, "dev", iface)
            ip(name, "-6", "addr", "add", gw6 + "/64" if name == "router" else ipv6, "dev", iface, "nodad")
            ip(name, "link", "set", iface, "up")
            if name != "router":
                for other, (_, addr4, _, addr6, _) in NETWORKS.items():
                    if other != role:
                        ip(name, "route", "add", str(ipaddress.ip_interface(addr4).network), "via", gw4)
                        ip(name, "-6", "route", "add", str(ipaddress.ip_interface(addr6).network), "via", gw6)
    run(
        "ip", "netns", "exec", ns["router"], "sysctl", "-qw",
        "net.ipv4.ip_forward=1", "net.ipv6.conf.all.forwarding=1",
    )
    for name in ns:
        for family in ("-4", "-6"):
            if ip(name, family, "route", "show", "default").strip():
                raise RuntimeError("unexpected default route")


def install_rules(ns):
    """Install deny-by-default nftables forward rules with named counters in router namespace."""
    rules = [
        "table inet pm_mvlan {",
        "chain forward { type filter hook forward priority 0; policy drop;",
        "ct state established,related accept",
    ]
    for af, prefix in (("ip", "4"), ("ip6", "6")):
        for port in (7125, 8080, 8883):
            rules.append(
                f'iifname "v102" oifname "v103" meta nfproto ipv{prefix} '
                f'tcp dport {port} counter drop comment "deny{prefix}_{port}"'
            )
        hub, _, dev = (str(ipaddress.ip_interface(row[1 if af == "ip" else 3]).ip) for row in NETWORKS.values())
        rules.append(
            f'iifname "v102" oifname "v101" {af} daddr {hub} tcp dport 8765 counter accept comment "hub{prefix}"'
        )
        rules.append(
            f'iifname "v101" oifname "v103" {af} saddr {hub} {af} daddr {dev} '
            f'tcp dport 7125 counter accept comment "adapter{prefix}"'
        )
        rules.append(
            f'iifname "v101" oifname "v103" {af} saddr {hub} {af} daddr {dev} '
            f'tcp dport 8080 counter accept comment "cam{prefix}"'
        )
    rules += ['counter drop comment "other"', "}", "}"]
    run("ip", "netns", "exec", ns["router"], "nft", "-f", "-", data="\n".join(rules) + "\n")


class _DeviceState:
    """Thread-safe stateful mock device backing :7125 Moonraker and :8080 camera."""

    def __init__(self, mode: str) -> None:
        self.lock = threading.Lock()  # Guards printer state and stored gcode files.
        self.state = "printing" if mode == "at033" else "standby"  # Active print_stats.state.
        self.filename = "at033_fixture.gcode" if mode == "at033" else ""  # Active print_stats.filename.
        self.progress = 0.37 if mode == "at033" else 0.0  # Active display_status.progress.
        self.files: dict[str, bytes] = {}  # Stored gcode payloads keyed by filename.


def _parse_multipart(content_type: str, body: bytes) -> dict[str, tuple[str | None, bytes]]:
    """Parse multipart/form-data upload body into {field_name: (filename, bytes)}."""
    msg = BytesParser(policy=email_policy).parsebytes(
        f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("ascii") + body
    )
    parts: dict[str, tuple[str | None, bytes]] = {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if name:
            parts[name] = (part.get_filename(), part.get_payload(decode=True) or b"")
    return parts


def _run_alt_port_listener(port: int) -> None:
    """Run a dual-stack TCP accept listener on an alternate control port (e.g. 8883)."""
    sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
    sock.bind(("::", port))
    sock.listen(16)

    def _serve():
        while True:
            try:
                conn, _ = sock.accept()
                conn.close()
            except OSError:
                break

    threading.Thread(target=_serve, daemon=True).start()


def backend(mode: str) -> None:
    """Run dual-stack stateful mock device servers in the device VLAN on :7125, :8080, :8883."""
    dev_state = _DeviceState(mode)

    class DeviceHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"  # Enable clean streaming and Content-Length responses.

        def log_message(self, *_args):
            pass

        def _send_json(self, code: int, payload: object) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_bytes(self, code: int, content_type: str, data: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _read_body(self) -> bytes:
            length = int(self.headers.get("Content-Length") or "0")
            return self.rfile.read(length) if length > 0 else b""

        def _query_payload(self) -> dict:
            with dev_state.lock:
                st = dev_state.state
                fn = dev_state.filename
                prog = dev_state.progress
            return {
                "fixture": "pm109-read-only",
                "observed_at": time.time(),
                "result": {
                    "status": {
                        "print_stats": {"state": st, "filename": fn},
                        "display_status": {"progress": prog},
                        "virtual_sdcard": {"progress": prog, "is_active": st == "printing"},
                        "extruder": {"temperature": 210.0, "target": 210.0},
                        "heater_bed": {"temperature": 60.0, "target": 60.0},
                        "webhooks": {"state": "ready"},
                        "configfile": {"settings": dict(CANONICAL_SETTINGS), "warnings": []},
                    }
                },
            }

        def do_GET(self):
            port = self.server.server_port
            path = self.path.split("?", 1)[0]
            if port == 8080:
                if path == "/status":
                    self._send_json(200, {"camera": "fixture"})
                    return
                if path == "/stream":
                    self.send_response(200)
                    self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    frame = b"--frame\r\nContent-Type: image/jpeg\r\n\r\nFAKEJPEG\r\n"
                    try:
                        while True:
                            self.wfile.write(frame)
                            self.wfile.flush()
                            time.sleep(0.15)
                    except OSError:
                        return
                self.send_error(404)
                return

            if port != 7125:
                self.send_error(404)
                return
            if path == "/server/info":
                self._send_json(200, {
                    "result": {
                        "klippy_state": "ready",
                        "moonraker_version": MOONRAKER_VERSION,
                        "components": ["file_manager", "job_queue"],
                    }
                })
            elif path == "/printer/info":
                self._send_json(200, {"result": {"state": "ready", "software_version": KLIPPER_VERSION}})
            elif path == "/server/config":
                self._send_json(200, {"result": {"config": dict(CANONICAL_BACKEND)}})
            elif path == "/server/job_queue/status":
                self._send_json(200, {"result": {"queued_jobs": [], "queue_state": "paused"}})
            elif path == "/printer/objects/query":
                self._send_json(200, self._query_payload())
            elif path == "/server/files/roots":
                self._send_json(200, {"result": [{"name": "gcodes", "path": "/tmp/gcodes", "permissions": "rw"}]})
            elif path == "/server/files/list":
                with dev_state.lock:
                    items = [{"path": name, "size": len(raw)} for name, raw in dev_state.files.items()]
                self._send_json(200, {"result": items})
            elif path.startswith("/server/files/gcodes/"):
                name = path.removeprefix("/server/files/gcodes/")
                with dev_state.lock:
                    raw = dev_state.files.get(name)
                if raw is None:
                    self.send_error(404)
                else:
                    self._send_bytes(200, "application/octet-stream", raw)
            else:
                self.send_error(404)

        def do_POST(self):
            if self.server.server_port != 7125:
                self.send_error(404)
                return
            path = self.path.split("?", 1)[0]
            body = self._read_body()
            if path == "/printer/objects/query":
                self._send_json(200, self._query_payload())
                return
            if path == "/server/files/upload":
                ctype = self.headers.get("Content-Type", "")
                parts = _parse_multipart(ctype, body)
                if "file" not in parts:
                    self.send_error(400)
                    return
                fname, content = parts["file"]
                fname = fname or "upload.gcode"
                digest = hashlib.sha256(content).hexdigest()
                with dev_state.lock:
                    dev_state.files[fname] = content
                self._send_json(201, {
                    "print_started": False,
                    "print_queued": False,
                    "item": {"root": "gcodes", "path": fname, "size": len(content)},
                    "sha256": digest,
                })
                return
            if path == "/printer/print/start":
                payload = json.loads(body or b"{}")
                with dev_state.lock:
                    dev_state.state = "printing"
                    dev_state.filename = str(payload.get("filename") or "")
                self._send_json(200, {"result": "ok"})
                return
            if path == "/printer/print/pause":
                with dev_state.lock:
                    dev_state.state = "paused"
                self._send_json(200, {"result": "ok"})
                return
            if path == "/printer/print/resume":
                with dev_state.lock:
                    dev_state.state = "printing"
                self._send_json(200, {"result": "ok"})
                return
            if path == "/printer/print/cancel":
                with dev_state.lock:
                    dev_state.state = "cancelled"
                self._send_json(200, {"result": "ok"})
                return
            if path == "/__fixture__/external_start":
                peer = self.client_address[0]
                if peer.startswith("::ffff:"):
                    peer = peer.removeprefix("::ffff:")
                if peer not in DEVICE_LOCAL_IPS:
                    self._send_json(403, {"error": "device_local_only"})
                    return
                with dev_state.lock:
                    dev_state.state = "printing"
                    dev_state.filename = "external_local_job.gcode"
                self._send_json(200, {
                    "result": "ok",
                    "state": "printing",
                    "filename": "external_local_job.gcode",
                })
                return
            self.send_error(404)

    class Dual(ThreadingHTTPServer):
        address_family = socket.AF_INET6  # Accept both IPv4 and IPv6 fixture protocols.

        def server_bind(self):
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            super().server_bind()

    for port in (7125, 8080):
        server = Dual(("::", port), DeviceHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
    _run_alt_port_listener(8883)
    signal.pause()


def probe(mode: str) -> None:
    """Verify device-local connectivity succeeds (allow) or client->device is dropped (deny)."""
    for family, ip in ((socket.AF_INET, "198.51.100.2"), (socket.AF_INET6, "fd00:109:3::2")):
        for port in (7125, 8080, 8883):
            with socket.socket(family, socket.SOCK_STREAM) as sock:
                sock.settimeout(1)
                try:
                    sock.connect((ip, port))
                except TimeoutError:
                    if mode != "deny":
                        raise
                else:
                    if mode == "deny":
                        raise RuntimeError(f"direct access succeeded on {ip}:{port}")


def discovery(action: str, iface: str, marker: str) -> None:
    """Verify mDNS queries do not reflect across router from client VLAN into device VLAN."""
    if action == "capture":
        found = set()
        with socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3)) as capture:
            capture.bind((iface, 0))
            capture.settimeout(0.2)
            print("ready", flush=True)
            until = time.monotonic() + 4
            while time.monotonic() < until:
                try:
                    packet = capture.recv(65535)
                except TimeoutError:
                    continue
                for label in ("allow4", "allow6", "deny4", "deny6"):
                    if (marker + label).encode() in packet:
                        found.add(label)
        if found != {"allow4", "allow6"}:
            raise RuntimeError("discovery witness failed: " + str(sorted(found)))
        return
    for proto, group, version in ((socket.AF_INET, "224.0.0.251", "4"), (socket.AF_INET6, "ff02::fb", "6")):
        with socket.socket(proto, socket.SOCK_DGRAM) as out:
            out.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, iface.encode() + b"\0")
            if proto == socket.AF_INET6:
                out.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_IF, socket.if_nametoindex(iface))
                target = (group, 5353, 0, socket.if_nametoindex(iface))
            else:
                target = (group, 5353)
            label = ("_" + marker + action + version).encode()
            qname = bytes([len(label)]) + label + b"\x04_udp\x05local\x00"
            query = bytes.fromhex("000000000001000000000000") + qname + bytes.fromhex("000c0001")
            out.sendto(query, target)


def inject_external_start() -> None:
    """Trigger POST /__fixture__/external_start from inside the device namespace."""
    req = urllib.request.Request("http://198.51.100.2:7125/__fixture__/external_start", data=b"{}", method="POST")
    with urllib.request.urlopen(req, timeout=3) as resp:
        if resp.status != 200:
            raise RuntimeError(f"external_start failed with HTTP {resp.status}")


def terminate(process) -> None:
    """Terminate a child process group cleanly."""
    if process.poll() is None:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=2)


def fixture(opts) -> dict:
    """Provision the 3-VLAN topology inside the disposable namespace and execute the selected mode."""
    run("mount", "--make-rprivate", "/")
    netns = Path("/run/netns")
    if not netns.is_dir():
        with tempfile.TemporaryDirectory(prefix="pmmvlan-run-") as old:
            run("mount", "--bind", "/run", old)
            run("mount", "-t", "tmpfs", "tmpfs", "/run")
            try:
                for entry in Path(old).iterdir():
                    target = Path("/run", entry.name)
                    if entry.is_symlink():
                        target.symlink_to(os.readlink(entry))
                    else:
                        if entry.is_dir():
                            target.mkdir(exist_ok=True)
                        else:
                            target.touch()
                        run("mount", "--bind", entry, target)
                netns.mkdir(exist_ok=True)
            finally:
                run("umount", old)
    run("mount", "-t", "tmpfs", "tmpfs", str(netns))
    ns = {role: "pmv-" + role for role in ("router", *NETWORKS)}
    with tempfile.TemporaryDirectory(prefix="pmmvlan-") as tmp, contextlib.ExitStack() as stack:
        hosts = Path(tmp, "hosts")
        hosts.write_text(
            "127.0.0.1 localhost\n::1 localhost\n"
            "192.0.2.2 hub.pm109.test\nfd00:109:1::2 hub.pm109.test\n"
            "198.51.100.2 printer.pm109.test\nfd00:109:3::2 printer.pm109.test\n"
        )
        run("mount", "--bind", hosts, "/etc/hosts")
        topology(ns)
        install_rules(ns)

        def command(name, *args):
            return ["ip", "netns", "exec", ns[name], *args]

        def sidecar(argv):
            uid = os.environ.get("SUDO_UID")
            if uid and uid != "0":
                return ["setpriv", "--reuid", uid, "--regid", os.environ["SUDO_GID"], "--init-groups", "--", *argv]
            return argv

        def launch(name, args, stdout=subprocess.DEVNULL):
            child = subprocess.Popen(command(name, *args), stdout=stdout, start_new_session=True, text=True)
            stack.callback(terminate, child)
            return child

        def wait_listener(name, address, port, child):
            check = "import socket,sys; socket.create_connection((sys.argv[1],int(sys.argv[2])),.3).close()"
            until = time.monotonic() + 35
            while time.monotonic() < until and child.poll() is None:
                p = subprocess.run(
                    command(name, sys.executable, "-c", check, address, str(port)),
                    stderr=subprocess.DEVNULL,
                    timeout=2,
                )
                if p.returncode == 0:
                    return
                time.sleep(0.15)
            raise RuntimeError(f"{name} listener :{port} did not start")

        device = launch("device", [sys.executable, SCRIPT, "backend", opts.mode])
        for port in (7125, 8080, 8883):
            wait_listener("device", "198.51.100.2", port, device)
        run(*command("device", sys.executable, SCRIPT, "probe", "allow"))
        run(*command("client", sys.executable, SCRIPT, "probe", "deny"))

        discovery_note = "not requested for mode"
        if opts.mode == "at033":
            marker = "pmmv" + secrets.token_hex(5)
            capture = launch("device", [sys.executable, SCRIPT, "capture", "v103", marker], subprocess.PIPE)
            if not select.select([capture.stdout], [], [], 4)[0] or capture.stdout.readline().strip() != "ready":
                raise RuntimeError("capture did not start")
            for name, iface, action in (("router", "v103", "allow"), ("client", "v102", "deny")):
                run(*command(name, sys.executable, SCRIPT, action, iface, marker))
            if capture.wait(timeout=6):
                raise RuntimeError("discovery witness failed")
            discovery_note = "IPv4 and IPv6 local controls captured; client markers absent"

        hub = launch("hub", sidecar(json.loads(opts.hub_argv)))
        wait_listener("hub", "192.0.2.2", 8765, hub)

        if opts.mode == "at042":
            dispatch_argv = json.loads(opts.hub_argv)
            dispatch_argv[2] = "dispatch"
            run(*command("hub", *sidecar([*dispatch_argv, "--phase", "pre"])), timeout=30)
            pre_raw = run(*command("client", *sidecar([*json.loads(opts.client_argv), "--phase", "pre"])), timeout=50)
            pre_data = json.loads(pre_raw.strip().splitlines()[-1])
            run(*command("device", sys.executable, SCRIPT, "inject-external-start"), timeout=10)
            run(*command("hub", *sidecar([*dispatch_argv, "--phase", "post"])), timeout=30)
            post_raw = run(*command("client", *sidecar([*json.loads(opts.client_argv), "--phase", "post"])), timeout=50)
            post_data = json.loads(post_raw.strip().splitlines()[-1])
            client_data = {"pre": pre_data, "post": post_data}
        else:
            raw = run(*command("client", *sidecar(json.loads(opts.client_argv))), timeout=80)
            client_data = json.loads(raw.strip().splitlines()[-1])

        rules = json.loads(run(*command("router", "nft", "-j", "list", "table", "inet", "pm_mvlan")))
        counters = {}
        for row in rules["nftables"]:
            rule = row.get("rule", {})
            if "comment" in rule:
                counters[rule["comment"]] = next(e["counter"]["packets"] for e in rule["expr"] if "counter" in e)
        expected = {f"deny{version}_{port}" for version in ("4", "6") for port in (7125, 8080, 8883)}
        expected.update(("hub4", "hub6", "adapter4"))
        if opts.mode == "at055":
            expected.add("cam4")
        if any(counters.get(name, 0) < 1 for name in expected):
            raise RuntimeError("missing observed flow: " + str(counters))
        return {
            "mode": opts.mode,
            "client": client_data,
            "vlan_ids": [101, 102, 103],
            "no_default_routes": True,
            "discovery": discovery_note,
            "counters": counters,
        }


def main():
    """CLI entrypoint for namespace driver and internal subcommands."""
    if len(sys.argv) > 1 and sys.argv[1] in ("allow", "deny", "capture"):
        return discovery(*sys.argv[1:])
    if sys.argv[1:2] == ["backend"]:
        return backend(sys.argv[2] if len(sys.argv) > 2 else "at033")
    if sys.argv[1:2] == ["probe"]:
        return probe(sys.argv[2])
    if sys.argv[1:2] == ["inject-external-start"]:
        return inject_external_start()

    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=VALID_MODES, required=True)
    parser.add_argument("--hub-argv", required=True)
    parser.add_argument("--client-argv", required=True)
    parser.add_argument("--report")
    parser.add_argument("--inside", action="store_true")
    options = parser.parse_args()
    if options.inside:
        if Path("/proc/self/ns/net").stat().st_ino == int(os.environ["PM_MVLAN_PARENT_NET"]):
            raise RuntimeError("private network namespace required")
        print(json.dumps(fixture(options)))
        return

    env = dict(os.environ, PM_MVLAN_PARENT_NET=str(Path("/proc/self/ns/net").stat().st_ino))
    command = [
        "unshare", "--net", "--mount", "--pid", "--fork", "--kill-child", "--mount-proc",
        sys.executable, SCRIPT, *sys.argv[1:], "--inside",
    ]
    command = ["timeout", "--kill-after=5", "160", *command]
    if os.geteuid():
        keep = [
            f"{k}={v}" for k, v in env.items()
            if k.startswith(("FK_", "PG", "PM_MVLAN_")) or k in ("PYTHONPATH", "LD_LIBRARY_PATH", "PATH")
        ]
        command = ["sudo", "-n", "env", *keep, *command]
    result = subprocess.run(command, env=env, stdout=subprocess.PIPE, text=True, timeout=165)
    if result.returncode:
        raise SystemExit(result.returncode)
    data = json.loads(result.stdout)
    data["cleanup"] = "private mount, network and PID namespace process exited"
    if options.report:
        Path(options.report).write_text(json.dumps(data, indent=2) + "\n")
    print(json.dumps(data))


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        import traceback

        frame = traceback.extract_tb(exc.__traceback__)
        origin = next((item for item in reversed(frame) if item.filename == SCRIPT and item.name != "run"), frame[-1])
        print(f"Fixture command failed at {origin.name}:{origin.lineno} (exit {exc.returncode})", file=sys.stderr)
        raise SystemExit(1) from None
