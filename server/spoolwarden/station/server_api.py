"""The station's calls to the kit server for the button flow (server side: spoolwarden/station_flow.py).

Pairing: `sudo spoolwarden pair --station` on the server prints an fkit://pair link; `sudo spoolwarden station pair`
on the station PC takes it, shows the server's certificate fingerprint for the owner to compare, and writes
/etc/filament-kit-station/station_server.xml (address, port, fingerprint) and .../station_token (0600, the
station user's). Calls go to https://<ip>:<port> by IP (the unit allows only the server's address: no DNS, no
mDNS), with the certificate pinned by its SHA-256 and `Authorization: Bearer <token>`.

Each call returns (http_status, json); status 0 means no answer (json carries `display`): `unreachable` (no address
accepted the connection: the next address is tried only then) or `timeout` (the request went out, so it is never
sent again to another address: the server may have done it).
"""
from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import re
import ssl
import threading
import time
import uuid
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

from .. import config

log = logging.getLogger("intake-station")
_save_lock = threading.Lock()  # protect the pending request across overlapping panel and reader threads

TIMEOUT = 90  # s: a Claude read takes 3-15 s; the station drops a late answer when red was pressed
CONNECT_TIMEOUT = 5  # s per address: the link lists every server address, some (container bridges) unreachable
_TOKEN = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
_FP = re.compile(r"^[0-9a-fA-F]{64}$")
UNREACHABLE = ["Server offline", "check the network"]
NO_ANSWER = ["No answer", "server timed out"]  # the request was sent: it may have worked


def refused_save(status: int, result: dict) -> bool:
    """Only an explicit terminal outcome lets the station forget an unconfirmed submission."""
    error = result.get("error")
    return ((status == 409 and error in ("tag_in_use", "tag_mismatch", "save_conflict", "no_filament"))
            or (status == 422 and error in ("invalid", "no_weight", "weight_out_of_range"))
            or (status == 400 and error == "bad_request"))


@dataclass
class Link:
    host: str
    port: int
    token: str
    fp: str
    ips: list[str]


def parse_link(text: str) -> Link:
    """`fkit://pair?h=<host>&p=<port>&t=<token>&fp=<sha256>&ip=<ip>...` (as `spoolwarden pair --station` prints)."""
    u = urllib.parse.urlsplit((text or "").strip())
    if u.scheme.lower() not in ("fkit", "spoolwarden") or u.netloc.lower() != "pair":
        raise ValueError("not a Spoolwarden pairing link")
    q = urllib.parse.parse_qs(u.query)

    def one(k: str) -> str:
        v = q.get(k) or [""]
        if len(v) != 1 or not v[0]:
            raise ValueError(f"the pairing link has no single '{k}'")
        return v[0]
    port = one("p")
    if not port.isdigit() or not 1 <= int(port) <= 65535:
        raise ValueError("the pairing link has an invalid port")
    if not _TOKEN.match(one("t")):
        raise ValueError("the pairing link has an invalid token")
    if not _FP.match(one("fp")):
        raise ValueError("the pairing link has an invalid certificate fingerprint")
    return Link(one("h"), int(port), one("t"), one("fp").lower(), [i for i in q.get("ip", []) if i])


def pairing_dir() -> Path:
    """/etc/filament-kit-station: the station's own folder (root:filament-kit-station 0750). Not /etc/filament-kit,
    which is root:filament-kit 2750 and closed to the station's service user. Beside FK_ETC in tests."""
    etc = config.paths().etc
    return etc.parent / f"{etc.name}-station"


def server_file() -> Path:
    return pairing_dir() / "station_server.xml"


def old_server_file() -> Path:
    """The JSON form of the server file: read when the XML form is absent, kept as it was for one release."""
    return pairing_dir() / "station_server.json"


def _old_sha_file() -> Path:
    return old_server_file().with_name(old_server_file().name + ".sha256")


def _newer_old_server() -> dict | None:
    """The data of station_server.json when an older release changed it after this code wrote it (a rollback: the
    sidecar holds the hash of what was written), else None. Reads only."""
    try:
        want = _old_sha_file().read_text(encoding="ascii").strip()
        raw = old_server_file().read_bytes()
        if hashlib.sha256(raw).hexdigest() == want:
            return None
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_server() -> dict:
    """The server file's data: the XML form, else the old JSON form; an old JSON that an older release changed after
    this code wrote it wins over the XML (it is the newer pairing). Raises OSError/ValueError when neither can be
    read. Only reads: the station's user cannot write the folder, so the move is `move_server_file`."""
    from ..profiles import statexml
    try:
        raw = server_file().read_bytes()
    except FileNotFoundError:
        data = json.loads(old_server_file().read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("station_server.json is not an object")
        return data
    data = statexml.loads(raw, "station-server")
    newer = _newer_old_server()
    return data if newer is None or newer == data else newer


def move_server_file() -> None:
    """Root's one-time move: write the XML form from the old JSON file when there is only that, or when an older release
    changed that file after this code wrote it (the newer pairing wins once). The JSON file stays as it was. Silent when
    there is nothing to move or the folder is not writable."""
    if not old_server_file().is_file():
        return
    try:
        if server_file().exists():
            from ..profiles import statexml
            data = _newer_old_server()
            if data is None or data == statexml.loads(server_file().read_bytes(), "station-server"):
                return
        else:
            data = json.loads(old_server_file().read_text(encoding="utf-8"))
        if isinstance(data, dict):
            _write_server(data, old=False)
            _note_old_sha()
    except (OSError, ValueError):
        pass


def _note_old_sha() -> None:
    from .. import pairing
    sha = _old_sha_file()
    pairing._write_atomic(sha, (hashlib.sha256(old_server_file().read_bytes()).hexdigest() + "\n").encode("ascii"), 0o644)


def _write_server(data: dict, old: bool = True) -> None:
    """The XML form (0644), then, when `old`, the old file in v0.6.2's shape (json.dumps indent=1 + newline) and its hash,
    for a rollback: the station user cannot write this folder, so root's writer keeps it current (save_pairing chowns
    them all)."""
    from .. import pairing
    from ..profiles import statexml
    pairing._write_atomic(server_file(), statexml.dumps("station-server", data), 0o644)
    if old:
        pairing._write_atomic(old_server_file(), (json.dumps(data, indent=1) + "\n").encode("utf-8"), 0o644)
        _note_old_sha()


def token_file() -> Path:
    return pairing_dir() / "station_token"


def _context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # trust is the pinned fingerprint, checked before anything is sent
    return ctx


class _Pinned(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, fp: str, timeout: float):
        super().__init__(host, port, timeout=timeout, context=_context())
        self._fp = fp

    def connect(self):
        full, self.timeout = self.timeout, min(self.timeout, CONNECT_TIMEOUT)
        try:
            super().connect()
        finally:
            self.timeout = full
        self.sock.settimeout(full)
        got = hashlib.sha256(self.sock.getpeercert(binary_form=True) or b"").hexdigest()
        if got != self._fp:
            self.sock.close()
            raise ssl.SSLError(f"server certificate changed (fingerprint {got[:16]}..., expected {self._fp[:16]}...)")


def peer_fingerprint(ip: str, port: int, timeout: float = 10) -> str:
    """The fingerprint the server presents (handshake only), for the owner to compare while pairing."""
    c = http.client.HTTPSConnection(ip, port, timeout=timeout, context=_context())
    try:
        c.connect()
        return hashlib.sha256(c.sock.getpeercert(binary_form=True) or b"").hexdigest()
    finally:
        c.close()


def save_pairing(link: Link, owner: str | None = "filament-kit-station", first: str | None = None) -> None:
    """Write the server file (0644) and the token (0600, owned by the station's service user when run as root) into
    pairing_dir() (0750, group of the station user). `first`: the address that answered while pairing, tried first
    from then on."""
    d = pairing_dir()
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o750)
    ips = link.ips or [link.host]
    if first:
        ips = [first] + [i for i in ips if i != first]
    _write_server({"ips": ips, "port": link.port, "fp": link.fp, "host": link.host})
    tok = token_file()
    fd = os.open(tok, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(link.token + "\n")
    os.chmod(tok, 0o600)
    if owner and hasattr(os, "geteuid") and os.geteuid() == 0:
        import pwd
        try:
            pw = pwd.getpwnam(owner)
        except KeyError:
            return
        os.chown(d, 0, pw.pw_gid)          # root:filament-kit-station 0750: the service can read, others can't
        os.chown(server_file(), 0, pw.pw_gid)
        os.chown(old_server_file(), 0, pw.pw_gid)
        os.chown(_old_sha_file(), 0, pw.pw_gid)
        os.chown(tok, pw.pw_uid, pw.pw_gid)


PAIR_STEPS = ("on the Hub: sudo spoolwarden pair --station, "
              "then on the station PC: sudo spoolwarden station pair")


def pairing_state() -> str:
    """Is the button flow paired, as one line with no secret in it: `paired <address>:<port>`, `unpaired`, or
    `unchecked` (this user can't read the pairing). The token is the station user's and its folder is closed to the
    service user `filament-kit`, so the answer has to come from root: `station pairing-state`, which the wrapper
    runs for `sudo spoolwarden status`; the console's Overview gets it from the setup helper the same way."""
    try:
        token_file().read_bytes()
    except PermissionError:
        return "unchecked"
    except OSError:
        pass
    api = ServerApi()
    return f"paired {api.ips[0]}:{api.port}" if api.paired else "unpaired"


def pairing_lines(state: str | None = None) -> list[str]:
    """`spoolwarden status` and the install's finish, on a machine with the station on: is the button flow paired
    with the kit server? (An upgrade from v0.2.0 leaves it unpaired: that station never called the server.)
    `state`: what pairing_state() answered for root; with none, this process looks for itself."""
    state = pairing_state() if state is None else state
    if state == "unchecked":
        return ["--   station pairing not checked: run it with sudo"]
    if state == "unpaired":
        return ['--   station button flow not paired with the Hub: a tag tap shows "Not paired"',
                f"     fix: {PAIR_STEPS}"]
    m = re.fullmatch(r"paired (\S+)", state)
    if m:
        return [f"OK   station paired with the Hub ({m.group(1)})"]
    return ["--   station pairing could not be checked; see: sudo spoolwarden station pairing-state"]


@dataclass
class PairResult:
    """What pair_with_link did. `status`: `paired`, `paired_not_restarted` (saved, but the station still needs
    `modules apply`), `declined` (confirm said no) or `failed`; only the first two saved anything. `message` is
    for the owner and never holds the token."""
    status: str
    message: str


def pair_with_link(link: Link, confirm=None, step=None) -> PairResult:
    """Pair this station from a link: reach the server, check the certificate it presents against the link, claim
    the token, save the pairing, update the station's unit. Needs root; prompts for nothing, so `station pair` and
    the console's helper job share it. `confirm(fingerprint) -> bool`: the owner's own comparison, asked after the
    link's check; with none (the link came from this machine), the link's check is the decision. `step(sentence)` is
    told when each of the three steps of the pairing job starts (steps.py)."""
    from .. import apply, modules, pairing
    step = step or (lambda _text: None)
    step("Asking the Hub")
    cfg = config.load()
    on = modules.enabled(cfg)
    if "server" in on:  # the server is on this machine: talk to it over loopback first (the link lists LAN IPs)
        link.ips = ["127.0.0.1"] + [i for i in link.ips or [link.host] if i != "127.0.0.1"]
    seen = first = None
    for ip in link.ips or [link.host]:
        try:
            seen, first = peer_fingerprint(ip, link.port, timeout=CONNECT_TIMEOUT), ip
            break
        except OSError:
            continue
    if seen is None:
        return PairResult("failed", f"the server is not reachable at {', '.join(link.ips or [link.host])} "
                                    f"port {link.port}")
    if seen != link.fp:
        return PairResult("failed", "the server presents a different certificate than the link names; pair again")
    if confirm is not None and not confirm(seen):
        return PairResult("declined", "Not paired.")
    # one authenticated call claims the token now (unclaimed, it lapses TOKEN_TTL after `pair --station`); it runs
    # before anything is saved, so a failed re-pair leaves the station's working pairing as it was
    status, body = ServerApi.from_link(link, first=first, timeout=15).hello()
    if status != 200:
        again = "run `sudo spoolwarden pair --station` on the server again, then `sudo spoolwarden station pair`"
        if status == 401:
            why = f"the link has expired (it works for {pairing.TOKEN_TTL // 60} minutes) or was used already"
        elif status == 0:
            why = f"the server did not answer ({body.get('message') or body.get('error')})"
        else:
            why = f"the server answered {status} ({body.get('message') or body.get('error')})"
        return PairResult("failed", f"not paired: {why}.\nfix: {again} within {pairing.TOKEN_TTL // 60} minutes")
    step("Saving the pairing")
    save_pairing(link, first=first)
    if "station" not in on:
        return PairResult("paired", "Paired. Switch the station module on to use it: "
                                    "sudo spoolwarden modules enable station")
    step("Restarting the Weigh Station service")
    try:  # the station's unit lets only listed addresses through: add the server's, then restart it
        done = apply.refresh_station(cfg)
    except (apply.ApplyError, modules.ModuleError) as e:
        return PairResult("paired_not_restarted",
                          f"Paired, but the station could not be updated ({e}). Run: sudo spoolwarden modules apply")
    return PairResult("paired", {"restarted": "Paired. The station was restarted and uses the server now.",
                                 "started": "Paired. The station was started and uses the server now.",
                                 }.get(done, "Paired. The station uses the server now; no restart was needed."))


class ServerApi:
    """The flow's three calls (and hello, for pairing). Built from the pairing files; `paired` is False until `spoolwarden station pair`."""

    def __init__(self, timeout: float = TIMEOUT):
        self.timeout = timeout
        try:
            cfg = read_server()
            self.ips, self.port, self.fp = list(cfg["ips"]), int(cfg["port"]), str(cfg["fp"])
            self.token = token_file().read_text(encoding="utf-8").strip()
            self.paired = bool(self.ips and self.token)
        except (OSError, ValueError, KeyError, TypeError):
            self.ips, self.port, self.fp, self.token, self.paired = [], 0, "", "", False

    @classmethod
    def from_link(cls, link: "Link", first: str | None = None, timeout: float = TIMEOUT) -> "ServerApi":
        """A client for a pairing link before it is saved (station pair checks it first)."""
        api = cls.__new__(cls)
        ips = link.ips or [link.host]
        if first:
            ips = [first] + [i for i in ips if i != first]
        api.timeout, api.ips, api.port, api.fp, api.token = timeout, ips, link.port, link.fp, link.token
        api.paired = bool(ips and link.token)
        return api

    def _call(self, method: str, path: str, body: bytes | None = None, ctype: str | None = None) -> tuple[int, dict]:
        if not self.paired:
            return 0, {"error": "not_paired", "display": ["Not paired", "sudo spoolwarden station pair"]}
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        if ctype:
            headers["Content-Type"] = ctype
        last = None
        for ip in self.ips:
            c = _Pinned(ip, self.port, self.fp, self.timeout)
            try:
                try:  # only a failed connect (nothing sent yet) moves on to the next address
                    c.connect()
                except ssl.SSLError as e:
                    if "certificate changed" in str(e):
                        return 0, {"error": "cert_changed", "message": str(e),
                                   "display": ["Server changed", "pair the station again"]}
                    last = e
                    continue
                except (OSError, http.client.HTTPException) as e:
                    last = e
                    continue
                try:  # the request went out: a timeout or reset now is final, never re-sent (a save twice)
                    c.request(method, path, body=body, headers=headers)
                    r = c.getresponse()
                    raw = r.read()
                except (OSError, http.client.HTTPException) as e:
                    return 0, {"error": "timeout", "message": str(e), "display": list(NO_ANSWER)}
                try:
                    data = json.loads(raw or b"{}")
                except ValueError:
                    data = {"error": "bad_answer"}
                if not isinstance(data, dict):
                    data = {"error": "bad_answer"}
                if r.status == 401:
                    data.setdefault("display", ["Not paired", "pair the station again"])
                return r.status, data
            finally:
                c.close()
        return 0, {"error": "unreachable", "message": str(last), "display": list(UNREACHABLE)}

    def send_air(self, epoch: str) -> tuple[int, dict] | None:
        """Report one existing local panel observation only when explicitly enrolled by the paired Hub. Returns the
        Hub's answer (status, body) so a refusal is seen by the caller, or None when there was no fresh reading."""
        from .air import observation
        sample = observation(epoch)
        if sample is None:
            return None
        return self._call("POST", "/api/station/telemetry",
                          json.dumps({"environment_observation": sample}, allow_nan=False).encode(), "application/json")

    def hello(self, values: dict | None = None) -> tuple[int, dict]:
        """One authenticated call: `station pair` makes it so the token is claimed at once (an unclaimed one lapses 10
        minutes after `pair --station`). `values`: what the station tells the Hub about itself (`fp`, `port`,
        `version`: see announce), sent as the query of the call."""
        return self._call("GET", "/api/station/hello" + ("?" + urllib.parse.urlencode(values) if values else ""))

    def tag_lookup(self, uid: str) -> tuple[int, dict]:
        return self._call("GET", "/api/station/tag/" + urllib.parse.quote(uid, safe="") + "?save_replay_v1=1")

    def recognize(self, image: bytes | list[bytes] | tuple[bytes, ...], uid: str | None = None) -> tuple[int, dict]:
        images = [bytes(image)] if isinstance(image, (bytes, bytearray)) else [bytes(x) for x in image]
        b = uuid.uuid4().hex
        parts = []
        for i, jpeg in enumerate(images, 1):
            fname = "station.jpg" if len(images) == 1 else f"station-{i}.jpg"
            parts.append(
                f"--{b}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"{fname}\"\r\n"
                f"Content-Type: image/jpeg\r\n\r\n".encode() + jpeg + b"\r\n"
            )
        if uid:
            parts.append(f"--{b}\r\nContent-Disposition: form-data; name=\"uid\"\r\n\r\n{uid}\r\n".encode())
        body = b"".join(parts) + f"--{b}--\r\n".encode()
        return self._call("POST", "/api/station/recognize", body, f"multipart/form-data; boundary={b}")

    def _save_path(self, uid: str) -> Path:
        from .. import tags
        key = hashlib.sha256(json.dumps([self.fp, self.token, tags.normalize_uid(uid)]).encode()).hexdigest()
        return config.paths().state / "station-saves" / (key + ".xml")

    def pending_save(self, uid: str) -> dict | None:
        if not self.paired:  # No pairing identity exists to own a pending request.
            return None
        from ..profiles import statexml
        try:
            raw = self._save_path(uid).read_bytes()
        except FileNotFoundError:
            return None
        pending = statexml.loads(raw, "station-save")
        if not pending.get("save_id") or "gross_g" not in pending or not pending.get("filament"):
            raise ValueError("invalid pending save")
        return pending

    def save(self, body: dict) -> tuple[int, dict]:
        if not body.get("save_id") or not self.paired:
            return self._call("POST", "/api/station/save", json.dumps(body).encode(), "application/json")
        from .. import pairing
        from ..profiles import statexml

        try:
            with _save_lock:
                path = self._save_path(body["uid"])
                previous = self.pending_save(body["uid"])
                if previous is None:
                    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    pairing._write_atomic(path, statexml.dumps("station-save", body), 0o600)
                elif previous != body:
                    return 409, {"error": "tag_save_pending", "display": ["Retry previous save"]}
        except (OSError, ValueError):
            return 0, {"error": "save_unavailable", "display": ["Cannot store save"]}
        from . import state
        with state.lock:
            seq = state.flow["seq"]
        envelope = {"save_replay_v1": body}
        status, result = self._call("POST", "/api/station/save", json.dumps(envelope).encode(), "application/json")
        if (refused_save(status, result) or (status == 200 and result.get("spool_id"))
                or (result.get("error") == "tag_not_linked" and result.get("spool_id"))):
            try:
                with _save_lock, state.lock:
                    if state.flow["seq"] == seq and self.pending_save(body["uid"]) == body:
                        path.unlink()
            except (OSError, ValueError):
                log.warning("Could not clear the resolved station save")
        return status, result

    def return_spool(self, uid: str, spool_id) -> tuple[int, dict]:
        """A checked-out spool goes back to its home without a weighing (409 `not_checked_out` if it is not)."""
        return self._call("POST", "/api/station/return", json.dumps({"uid": uid, "spool_id": spool_id}).encode(),
                          "application/json")


def hello_values(fp: str | None, port: int, plain: str | None = None) -> dict:
    """The three values of the hello call: the SHA-256 of the station's certificate, its port, and
    the station software's version. The Hub keeps them with the station's pairing (pairing.record_station_hello).
    A station that could not make its certificate (`fp` None) sends `plain=<reason>` instead of `fp`: its plain-HTTP
    port, and why, so the Hub can tell "plain by necessity" from an older station that says nothing."""
    from .. import __version__
    if fp:
        return {"fp": fp, "port": port, "version": __version__}
    return {"port": port, "version": __version__, "plain": " ".join(str(plain or "no certificate").split())[:120]}


def take_voice(body) -> None:
    """The `voice` of the Hub's hello answer (speech, speaker, speed, volume) goes live in the station (speech.py)."""
    from . import speech
    try:
        speech.apply_hello(body)
    except Exception:  # noqa: BLE001 - the hello is taken either way
        log.exception("hello: voice")


def announce(api_of, fp: str | None, port: int, tries: int = 20, wait: float = 30, sleep=time.sleep,
             plain: str | None = None) -> bool:
    """Tell the Hub the three values once the station has started (and so after its port or certificate changed). An
    unpaired station does nothing (it tells the Hub when pairing restarts it); a Hub that does not answer is asked
    again after 3, 6, 12, 24 s and then every `wait` seconds, `tries` times. `api_of()` gives the current ServerApi. True when the Hub took it."""
    for n in range(tries):
        api = api_of()
        if not api.paired:
            return False
        status, body = api.hello(hello_values(fp, port, plain))
        if status == 200:
            take_voice(body)
            return True
        log.info("telling the Hub about this station: %s %s", status, body.get("error") or "")
        if status == 401:       # the token is no good: pairing again is the way out, not asking
            return False
        if n + 1 < tries:
            sleep(min(wait, 3 * 2 ** n))     # 3, 6, 12, 24 s, then `wait`: a Hub starting beside it is found quickly
    return False



CHECKIN_SECONDS = 300  # the Hub's "last seen" for a station means "running", not "last used"


def checkin(api_of, fp: str | None, port: int, every: float = CHECKIN_SECONDS, sleep=time.sleep, rounds: int | None = None,
            plain: str | None = None) -> int:
    """The station's check-in: its hello call again every `every` seconds (5 minutes) with the same three values as
    `announce` (no new Hub route), so the Hub sees the station running and its version as it is now. Waits first (the
    start's own hello is `announce`); an unpaired station or a Hub that does not answer is skipped until the next round and
    never ends the loop. `rounds` bounds the loop (tests); the count of calls the Hub took is returned."""
    taken, n = 0, 0
    while rounds is None or n < rounds:
        sleep(every)
        n += 1
        try:
            api = api_of()
            if not api.paired:
                continue
            status, body = api.hello(hello_values(fp, port, plain))
        except Exception:  # noqa: BLE001 - one bad round must not end the check-ins for the rest of the run
            log.exception("check-in")
            continue
        if status == 200:
            take_voice(body)
            enrollment = body.get("environment")
            if isinstance(enrollment, dict) and isinstance(enrollment.get("epoch"), str):
                try:
                    sent = api.send_air(enrollment["epoch"])
                except (OSError, ValueError):
                    log.warning("environmental observation unavailable")
                else:
                    if sent is not None and sent[0] != 200:       # the Hub refused it (a 400 after a station update, a 401, no answer): say so
                        log.warning("environmental observation refused by the Hub: %s %s", sent[0], sent[1].get("error") or "")
            taken += 1
        else:
            log.info("check-in with the Hub: %s %s", status, body.get("error") or "")
    return taken


def proof_key() -> bytes | None:
    """The key of the Hub's proofs (page.py), from this station's pairing token; None when it is not paired."""
    from . import page
    try:
        token = token_file().read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return page.token_key(token) if token else None
