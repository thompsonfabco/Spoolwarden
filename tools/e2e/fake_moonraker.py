"""A stdlib stand-in for Moonraker, for the e2e scenarios that register Klipper printers on a Hub (V5, V7, V8 printer legs).

It answers the read-only calls a Hub makes when it adds and checks a Klipper printer (printer and server info, the object
list and query, the history, the database namespaces, webcams and the server config). The config it reports has a
`[spoolman] server` entry that a scenario sets (`spoolman_server`), which is what the Hub compares with its own listener.
It has no websocket: the Hub's live link to it never opens, so these printers only serve registration and policy checks.
Built from the shapes in server/tests/fakes/fake_moonraker.py; whether the Hub's add accepts it is unverified until a run.
"""
from __future__ import annotations

import http.server
import json
import threading
from urllib.parse import urlsplit


class FakeMoonraker:
    """One fake printer's Moonraker, listening on `host`:`port`."""

    def __init__(self, host: str, port: int, hostname: str = "e2eprinter"):
        self.host, self.port, self.hostname = host, port, hostname       # where it listens and what the printer calls itself
        self.spoolman_server: str | None = None       # the `[spoolman] server` its config reports (None: no such section)
        self.requests: list[tuple[str, str]] = []     # (method, path) of every request, for the scenario's checks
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
                if length:
                    self.rfile.read(length)
                path = urlsplit(self.path).path
                fake.requests.append((self.command, path))
                if path == "/printer/info":
                    self._send({"state": "ready", "state_message": "Printer is ready", "hostname": fake.hostname,
                                "software_version": "v0.12.0-e2e"})
                elif path == "/server/info":
                    self._send({"klippy_connected": True, "klippy_state": "ready", "components": ["spoolman", "database"]})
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
                    if fake.spoolman_server is not None:
                        cfg["spoolman"] = {"server": fake.spoolman_server}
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

    def close(self) -> None:
        """Stop answering and free the port."""
        self._server.shutdown()
        self._server.server_close()
