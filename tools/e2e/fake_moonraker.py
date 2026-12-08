"""A stdlib stand-in for Moonraker, for the e2e scenarios that register Klipper printers on a Hub (V5, V7, V8 printer legs).

It answers the read-only calls a Hub makes when it adds and checks a Klipper printer (printer and server info, the object
list and query, the history, the database namespaces, webcams and the server config). The config it reports has a
settings section whose server entry a scenario sets (the attribute below), which is what the Hub compares with its own listener.
It has no websocket: the Hub's live link to it never opens, so these printers only serve registration and policy checks.
It also takes the file-API calls a Hub makes to repoint it: an upload of a config file (kept as text, `files`), a read-back of
that text and a restart (`restarts`). The server line of the uploaded file's settings section takes effect at once (a real Moonraker
applies it after the restart; the fake does it at the upload so a read-back by either route agrees).
Built from the shapes in server/tests/fakes/fake_moonraker.py; whether the Hub's add accepts it is unverified until a run.
"""
from __future__ import annotations

import http.server
import email.parser
import json
import re
import threading
from urllib.parse import urlsplit


SECTION = "spoolman"       # the Moonraker config section a Hub repoints


def _upload(content_type: str, body: bytes) -> tuple[str | None, str]:
    """(file name, text) of the file part of a multipart upload; (None, "") when there is none."""
    head = b"Content-Type: " + content_type.encode() + b"\r\n\r\n"
    msg = email.parser.BytesParser().parsebytes(head + body)
    name, text = None, ""
    for part in msg.walk() if msg.is_multipart() else []:
        fname = part.get_filename()
        if fname:
            name = fname
            text = part.get_payload(decode=True).decode("utf-8", "replace")
    return name, text


class FakeMoonraker:
    """One fake printer's Moonraker, listening on `host`:`port`."""

    def __init__(self, host: str, port: int, hostname: str = "e2eprinter"):
        self.host, self.port, self.hostname = host, port, hostname       # where it listens and what the printer calls itself
        self.spoolman_server: str | None = None       # the server its config's settings section reports (None: no such section)
        self.requests: list[tuple[str, str]] = []     # (method, path) of every request, for the scenario's checks
        self.files: dict[str, str] = {"moonraker.conf": "[server]\nhost: 0.0.0.0\n"}       # config-root files: name -> text
        self.restarts = 0                             # how many restarts were asked for (server or service restart)
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _send(self, result, status: int = 200):
                body = json.dumps({"result": result} if status == 200 else {"error": {"code": status, "message": str(result)}}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                path = urlsplit(self.path).path
                fake.requests.append((self.command, path))
                if self.command == "POST" and path == "/server/files/upload":
                    name, text = _upload(self.headers.get("Content-Type", ""), body)
                    if name is None:
                        self._send("bad upload", 400)
                        return
                    fake.files[name] = text
                    m = re.search(rf"^\[{SECTION}\][^\[]*?^server:[ ]*(\S+)", text, re.M | re.S)
                    if m:
                        fake.spoolman_server = m.group(1)
                    self._send({"item": {"path": name, "root": "config", "permissions": "rw"}, "action": "create_file"})
                elif self.command == "GET" and path.startswith("/server/files/config/"):
                    name = path[len("/server/files/config/"):]
                    if name in fake.files:
                        raw = fake.files[name].encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "text/plain")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                    else:
                        self._send("Not Found", 404)
                elif path in ("/server/files/list", "/server/files/directory"):
                    self._send([{"path": n, "root": "config", "size": len(t)} for n, t in fake.files.items()]
                               if path.endswith("list") else {"dirs": [], "files": [{"filename": n} for n in fake.files]})
                elif self.command == "POST" and path in ("/server/restart", "/machine/services/restart"):
                    fake.restarts += 1
                    self._send("ok")
                elif path == "/printer/info":
                    self._send({"state": "ready", "state_message": "Printer is ready", "hostname": fake.hostname,
                                "software_version": "v0.12.0-e2e"})
                elif path == "/server/info":
                    self._send({"klippy_connected": True, "klippy_state": "ready", "components": [SECTION, "database"]})
                elif path == "/printer/objects/list":
                    self._send({"objects": ["webhooks", "print_stats", "toolhead", "extruder", "heater_bed", "virtual_sdcard"]})
                elif path == "/printer/objects/query":
                    self._send({"eventtime": 0.0, "status": {"print_stats": {"state": "standby", "filename": "", "info": {}},
                                                               "toolhead": {"extruder": "extruder"},
                                                               "extruder": {"temperature": 25.0, "target": 0.0},
                                                               "heater_bed": {"temperature": 24.0, "target": 0.0},
                                                               "virtual_sdcard": {"progress": 0.0}}})
                elif path == "/server/config":
                    cfg = {"server": {}}
                    shown = fake.spoolman_server
                    if shown is not None:
                        cfg[SECTION] = {"server": shown}
                    self._send({"config": cfg})
                elif path == "/server/spoolman/status":
                    self._send({"spoolman_connected": fake.spoolman_server is not None, "pending_reports": [],
                                "spool_id": None})
                elif path == "/server/spoolman/spool_id":
                    self._send({"spool_id": None})
                elif path == "/server/history/list":
                    self._send({"count": 0, "jobs": []})
                elif path == "/server/database/list":
                    self._send({"namespaces": [], "backups": []})
                elif path == "/server/webcams/list":
                    self._send({"webcams": []})
                else:
                    self._send("Not Found", 404)

            do_GET = do_POST = do_DELETE = _handle

            def log_message(self, *_a):
                pass

        self._server = http.server.ThreadingHTTPServer((host, port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def seed_conf(self, server: str | None, included: bool = False) -> None:
        """Make the printer's moonraker.conf and its reported config agree on `server`. With `included` the settings section
        is in the reported config only, as when Moonraker reads it from an included file (moonraker.conf has no section)."""
        text = "[server]\nhost: 0.0.0.0\n"
        if server is not None and not included:
            text += f"\n[{SECTION}]\nserver: {server}\n"
        self.files["moonraker.conf"] = text
        self.spoolman_server = server

    def close(self) -> None:
        """Stop answering and free the port."""
        self._server.shutdown()
        self._server.server_close()
