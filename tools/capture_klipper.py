"""Record a Klipper printer's Moonraker answers for Spoolwarden (read only: GET requests only, no gcode).

Use it to fill in a printer model in klipper_hardware.xml (e.g. the Sovol M1D when it arrives) or to make test
fixtures. It writes into --out:
    objects.json  info.json  server_info.json  status.json  webcams.json  history.json (last 3 jobs)
    spoolman_status.json  server_config.json  db_namespaces.json  lane_data.json (only if present)
status.json holds print_stats, toolhead, every extruder*, heater_bed, virtual_sdcard, every gcode_macro whose name has
SPOOL / TOOL / T<n>, every AFC* object and mmu. Any key named like *key*, *token*, *password* or *secret* is dropped
from every file. The host name, IPv4/IPv6 addresses, local-network host names (*.local, *.lan, *.arpa ...), the
host part of absolute URLs (webcams, spoolman), dict keys with such values and the user name in home paths are
replaced too (printer.example, 192.0.2.1, 2001:db8::1, user); --keep-addresses turns that off. Skim the
files once before sharing anyway: free text (macro names, file names) is not touched.

    python tools/capture_klipper.py --host printer.home.arpa [--port 7125] [--keep-addresses] --out DIR
(an API key, when Moonraker wants one, is read from the FK_MOONRAKER_KEY environment variable, never an argument)

Listener log: `--log-listener FILE` instead records what is sent to the Hub's printer listener, so a
recording step can see which requests Moonraker, Mainsail/Fluidd and other clients make there. It listens on
--listener-port (the port the Hub's listener uses: see `spoolwarden status`) for --listener-seconds (default 600) and writes one JSON line per request (time, client,
method, path, query, headers without secret-named ones, the first 4 KB of the body), scrubbed like the capture unless
--keep-addresses. It answers 404 {"detail": "Not Found"} to everything, or passes each request on to
--listener-forward URL (a real server to record against), with the client's headers and the answer's headers
(X-Total-Count and the rest) passed through. A forwarded request reaches that server from the address of the machine
running this tool, not the printer's, so a server that checks the peer address answers as it would to this machine; do
not use forwarding to learn what an allowed printer gets. The log itself shows each client's own address. Needs no --host.
"""
from __future__ import annotations

import argparse
import ipaddress
import http.server
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SECRET = re.compile(r"key|token|password|secret|passwd", re.I)
HEADER_SECRET = re.compile(r"key|token|password|secret|passwd|authorization|cookie", re.I)     # request headers never logged
HOST_OUT, IP_OUT, IP6_OUT, USER_OUT = "printer.example", "192.0.2.1", "2001:db8::1", "user"
_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_IPV4 = re.compile(rf"(?<![\w.]){_OCTET}(?:\.{_OCTET}){{3}}(?![\w.])")
_URL_HOST = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://(?:[^/@\s]*@)?)(\[[0-9a-f:]+\]|[^/:?#\s]+)")
_IPV6 = re.compile(r"(?i)(?<![\w:.])[0-9a-f:]*:[0-9a-f:]*(?![\w:.])")     # candidates; ipaddress decides
_LOCAL_NAME = re.compile(r"(?i)(?<![\w-])(?:[a-z0-9-]+\.)+(?:local(?:domain)?|lan|arpa|home|internal|intranet|corp)(?!\.?[\w-])")
_HOME = re.compile(r"(?i)(/home/|/Users/|[A-Z]:\\Users\\|[A-Z]:/Users/)([^/\\\s\"']+)")
MACRO = re.compile(r"gcode_macro .*(SPOOL|TOOL|\bT\d+\b)", re.I)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None     # the API key must not go wherever a redirect points; the 3xx stops the capture


OPENER = urllib.request.build_opener(NoRedirect)


def _ipv6_out(m) -> str:
    try:
        ok = ":" in m.group(0) and isinstance(ipaddress.ip_address(m.group(0)), ipaddress.IPv6Address)
    except ValueError:
        ok = False      # a time, a version, a C++ scope: not an address
    return IP6_OUT if ok else m.group(0)


def scrub_text(s: str, host: str | None = None) -> str:
    """An address-free copy of a string: the capture host, URL hosts, IPv4/IPv6 addresses, local-network host names
    (*.local, *.lan, *.arpa ...), the user in home paths."""
    if host:
        s = re.sub(r"(?<![A-Za-z0-9_-])" + re.escape(host) + r"(?![A-Za-z0-9_-])", HOST_OUT, s, flags=re.I)
    s = _URL_HOST.sub(lambda m: m.group(1) + HOST_OUT, s)
    s = _IPV4.sub(IP_OUT, s)
    s = _IPV6.sub(_ipv6_out, s)
    s = _LOCAL_NAME.sub(HOST_OUT, s)
    return _HOME.sub(lambda m: m.group(1) + USER_OUT, s)


def scrub(v, host: str | None = None, addresses: bool = True, key: str = ""):
    """Drops secret-named keys; with `addresses` also scrubs strings and any `hostname` value."""
    if isinstance(v, dict):
        return {(scrub_text(str(k), host) if addresses and isinstance(k, str) else k): scrub(x, host, addresses, str(k))
                for k, x in v.items() if not SECRET.search(str(k))}
    if isinstance(v, list):
        return [scrub(x, host, addresses, key) for x in v]
    if addresses and isinstance(v, str):
        return HOST_OUT if key.lower() in ("hostname", "host_name") else scrub_text(v, host)
    return v


HOP_BY_HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "proxy-authorization",
               "proxy-authenticate", "host", "content-length"}       # headers never copied between client and upstream
BODY_LIMIT = 4096          # bytes of a request body kept in the listener log


def listener_entry(method: str, target: str, client: str, headers: dict, body: bytes, host: str | None = None,
                   addresses: bool = True) -> dict:
    """One listener-log record: what a client sent, with secret-named headers dropped and addresses scrubbed."""
    parts = urllib.parse.urlsplit(target)
    entry = {"time": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()), "client": client, "method": method,
             "path": parts.path, "query": parts.query, "headers": dict(headers),
             "body": body[:BODY_LIMIT].decode("utf-8", "replace")}
    entry["headers"] = {k: v for k, v in entry["headers"].items() if not HEADER_SECRET.search(k)}
    entry["query"] = urllib.parse.urlencode([(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
                                             if not SECRET.search(k)])      # secret-named query parameters dropped
    return scrub(entry, host, addresses) if addresses else entry


def serve_listener(log_path: Path, port: int, bind: str = "127.0.0.1", forward: str | None = None,
                   seconds: float = 600, addresses: bool = True, ready: threading.Event | None = None) -> int:
    """Log every request to `port` into `log_path` (JSON lines) for `seconds`; returns how many were logged."""
    count = [0]       # requests logged so far

    class Handler(http.server.BaseHTTPRequestHandler):
        def _handle(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            entry = listener_entry(self.command, self.path, self.client_address[0], dict(self.headers.items()), body,
                                   addresses=addresses)
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, sort_keys=True) + "\n")
            count[0] += 1
            status, data, out_headers = 404, b'{"detail": "Not Found"}', [("Content-Type", "application/json")]
            if forward:
                up = {k: v for k, v in self.headers.items() if k.lower() not in HOP_BY_HOP}
                req = urllib.request.Request(forward.rstrip("/") + self.path, data=body or None, method=self.command, headers=up)
                try:
                    with OPENER.open(req, timeout=10) as r:
                        status, data, out_headers = r.status, r.read(), list(r.headers.items())
                except urllib.error.HTTPError as e:
                    status, data, out_headers = e.code, e.read(), list(e.headers.items())
                except (urllib.error.URLError, OSError):
                    status, data, out_headers = 502, b'{"detail": "upstream unreachable"}', [("Content-Type", "application/json")]
            self.send_response(status)
            for k, v in out_headers:
                if k.lower() not in HOP_BY_HOP:
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = _handle

        def log_message(self, *_a):
            pass

    server = http.server.ThreadingHTTPServer((bind, port), Handler)
    server.timeout = 0.5
    Path(log_path).parent.mkdir(parents=True, exist_ok=True)
    Path(log_path).touch()
    if ready is not None:
        ready.set()
    deadline = time.monotonic() + seconds
    try:
        while time.monotonic() < deadline:
            server.handle_request()
    finally:
        server.server_close()
    return count[0]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host")
    ap.add_argument("--log-listener", metavar="FILE", help="record requests to the Hub's printer listener into FILE")
    ap.add_argument("--listener-port", type=int, help="the Hub listener's port (required with --log-listener)")
    ap.add_argument("--listener-bind", default="127.0.0.1", help="address to listen on (0.0.0.0 to be reached by a printer)")
    ap.add_argument("--listener-forward", metavar="URL", help="pass each request on to this server and return its answer")
    ap.add_argument("--listener-seconds", type=float, default=600)
    ap.add_argument("--port", type=int, default=7125)
    ap.add_argument("--out")
    ap.add_argument("--keep-addresses", action="store_true",
                    help="keep the host name, addresses, webcam URLs and user paths (default: replace them)")
    a = ap.parse_args(argv)
    if a.log_listener:
        if not a.listener_port:
            ap.error("--log-listener needs --listener-port")
        n = serve_listener(Path(a.log_listener), a.listener_port, a.listener_bind, a.listener_forward,
                           a.listener_seconds, not a.keep_addresses)
        print(f"logged {n} request(s) on port {a.listener_port} into {a.log_listener}")
        return 0
    if not a.host or not a.out:
        ap.error("--host and --out are required (or --log-listener FILE)")
    base = f"http://{a.host}:{a.port}"
    headers = {"Accept": "application/json", "User-Agent": "spoolwarden capture"}
    if os.environ.get("FK_MOONRAKER_KEY"):
        headers["X-Api-Key"] = os.environ["FK_MOONRAKER_KEY"]

    def get(path, query=None):
        url = base + path + ("?" + urllib.parse.urlencode(query, safe=",") if query else "")
        with OPENER.open(urllib.request.Request(url, headers=headers), timeout=10) as r:
            return json.loads(r.read())["result"]

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)

    def save(name, data):
        (out / name).write_text(json.dumps(scrub(data, a.host, not a.keep_addresses), indent=2, sort_keys=True) + "\n", encoding="utf-8")

    try:
        objects = get("/printer/objects/list")["objects"]
    except (urllib.error.URLError, OSError) as e:
        print(f"error: cannot reach Moonraker at {base}: {e}", file=sys.stderr)
        return 1
    save("objects.json", {"objects": objects})
    save("info.json", get("/printer/info"))
    save("server_info.json", get("/server/info"))
    wanted = [o for o in objects
              if o in ("print_stats", "toolhead", "heater_bed", "virtual_sdcard", "webhooks", "mmu")
              or o.startswith("extruder") or o.startswith("AFC") or MACRO.match(o)]
    save("status.json", get("/printer/objects/query", {o: "" for o in wanted})["status"])
    save("webcams.json", get("/server/webcams/list"))
    save("history.json", get("/server/history/list", {"limit": 3, "order": "desc"}))
    for name, path in (("spoolman_status.json", "/server/spoolman/status"), ("server_config.json", "/server/config")):
        try:
            data = get(path)
        except urllib.error.HTTPError as e:
            data = {"error": e.code}
        save(name, data.get("config", data) if name == "server_config.json" else data)
    ns = get("/server/database/list").get("namespaces", [])
    save("db_namespaces.json", {"namespaces": ns})
    if "lane_data" in ns:
        save("lane_data.json", get("/server/database/item", {"namespace": "lane_data"}))
    print(f"captured {len(wanted)} objects from {base} into {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
