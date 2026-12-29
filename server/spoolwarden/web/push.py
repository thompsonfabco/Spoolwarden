"""Web Push for the phone web app. Imported only when `web.push` is true (default false); with it off no code in this
module runs and the page shows no push control. It sends the Hub's alert events: one notification per event, a
condition once while it lasts, and an alert that ends is replaced by the ending event's own quiet notification.

Needs internet egress from the web unit to the browsers' push services (Apple / Google / Mozilla / Windows): the
owner decides that; the kit changes no firewall rule. Subscriptions are kept in `FK_STATE/web/push.xml` (0600; the
phones of the old push.json are read into it once), only for endpoints on the allow-list below (the same as the h2d-filament-scanner remote's). Sending uses the optional
`pywebpush` package (extra `push`), imported when the first alert goes out; the VAPID key is made on first use
(`FK_STATE/web/vapid.pem`, 0600).
"""
from __future__ import annotations

import base64
import copy
import errno
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import quote, urlencode, urlparse

from .. import alert_delivery, config, datastore_mode, demo, events, moved_store
from .errors import UnknownSubscription

log = logging.getLogger(__name__)

PUSH_HOSTS = ("push.apple.com", "fcm.googleapis.com", "push.services.mozilla.com", "notify.windows.com")
MAX_SUBS = 10
FEED_WAIT = 20.0        # seconds one wait on the Hub's events may last (the channel to the Hub times out at 30)
REPLACE_TTL = 3600      # seconds a replacement (the notification of an ended alert) may wait: a day-late ending is noise
FEED_RETRY = 10.0       # seconds before asking again after the Hub did not answer
TEST_EVERY = 30.0       # seconds between "test" alerts
TEST_BUDGET = 20.0      # seconds the test alert may take in all, however many subscriptions
REPLACED_BY_ENDING = ("print-paused", "device-down")   # the conditions whose ending is news: not storage, not low
TAG_CONDITION, TAG_EVENT = "sw-condition-", "sw-event-"   # the notification tags alerts.js uses, so the page can tidy up
NO_TOPIC: set[str] = set()   # push services (host) that refused the Topic header: it is left out for them from then on
# the error when pywebpush is missing; it names the dist whose pyproject defines the `push` extra
NOT_INSTALLED = "pywebpush is not installed on the server (pip install 'spoolwarden[push]'); alerts cannot be sent"


def available() -> bool:
    import importlib.util
    return importlib.util.find_spec("pywebpush") is not None


def endpoint_ok(endpoint) -> bool:
    """https only, and a host that is one of the push services or a subdomain of one (never a look-alike)."""
    if not isinstance(endpoint, str) or len(endpoint) > 1000:
        return False
    u = urlparse(endpoint)
    host = (u.hostname or "").lower()
    return u.scheme == "https" and any(host == h or host.endswith("." + h) for h in PUSH_HOSTS)


def _same_auth(stored: dict, given: dict) -> bool:
    """True when both key sets carry one `auth` secret: only the subscribed browser has it."""
    return hmac.compare_digest(stored["auth"].encode("utf-8", "surrogatepass"),
                               given["auth"].encode("utf-8", "surrogatepass"))


def state_dir() -> Path:
    return config.paths().web


def _guard_vapid(path: Path) -> None:
    if moved_store.in_database("O17"):     # the key is a sealed row: there is no file to guard
        return
    datastore_mode.guard_store("O17", path)
    datastore_mode.guard_store("C35", path)


class Store:
    """endpoint -> {"info": {endpoint, keys}, "created"}; kept in `push.xml` (the web unit's folder, 0600), written
    atomically through a new file, under a lock, never through a symbolic link (the same rules as events.py). The
    first time `push.xml` is missing the phones in the old `push.json` beside it are read, once, into it; the old
    file is never written, read again or removed."""

    def __init__(self, path: Path | str, legacy: Path | str | None = None):
        self.path = Path(path)
        self.legacy = Path(legacy) if legacy else None
        self.lock = threading.Lock()
        self._mem: dict | None = None    # the migrated list while push.xml could not be written
        self._bad = False                # push.xml exists and could not be read: a save keeps it aside

    def _guard(self) -> None:
        datastore_mode.guard_store("O16", self.path)
        datastore_mode.guard_store("C34", self.path)

    def _read_xml(self) -> dict | None:
        """The subscriptions in push.xml; None when the file does not exist; ValueError when it cannot be used."""
        try:
            self._guard()
            raw = events._read_bytes(self.path)
        except FileNotFoundError:
            return None
        except (OSError, events.EventError) as e:
            raise ValueError(str(e)) from None
        try:
            root = ET.fromstring(raw)
        except ET.ParseError as e:
            raise ValueError(f"not valid XML ({e})") from None
        subs: dict = {}
        if root.get("version", "1") not in ("1", "2"):
            raise ValueError("unknown push store version")
        for el in root.findall("sub"):
            ep, p256dh, auth = el.get("endpoint"), el.get("p256dh"), el.get("auth")
            if endpoint_ok(ep) and p256dh and auth:
                try:
                    created = float(el.get("created") or 0)
                except ValueError:
                    created = 0.0
                subs[ep] = {"info": {"endpoint": ep, "keys": {"p256dh": p256dh, "auth": auth}}, "created": created,
                            "lang": language_ok(el.get("lang"))}
                if el.findtext("delivery"):
                    state = json.loads(el.findtext("delivery"))
                    if not isinstance(state, dict):
                        raise ValueError("invalid subscription delivery settings")
                    subs[ep]["delivery"] = state
        return subs

    def _read_legacy(self) -> dict:
        try:
            self._guard()
            d = json.loads(self.legacy.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        subs = d.get("subs") if isinstance(d, dict) else None
        out: dict = {}
        for ep, sub in (subs.items() if isinstance(subs, dict) else ()):
            try:
                info = check_subscription(sub["info"])
                created = float(sub.get("created") or 0)
            except (KeyError, TypeError, ValueError):
                continue
            out[info["endpoint"]] = {"info": info, "created": created}
        return out

    def _load(self) -> dict:
        try:
            subs = self._read_xml()
        except ValueError as e:
            if not self._bad:
                log.warning("push.xml cannot be used (%s); no phone gets alerts until it is fixed or a phone "
                            "subscribes again (the file is kept as push.xml.unreadable)", e)
            self._bad = True
            return {}
        self._bad = False
        if subs is not None:
            self._mem = None
            return subs
        if self._mem is not None:
            return copy.deepcopy(self._mem)
        if self.legacy is None:
            return {}
        subs = self._read_legacy()          # the old file, read this once: from now on push.xml is the list
        if subs:
            try:
                self._save(subs)
            except (OSError, events.EventError) as e:
                log.warning("push.xml could not be written (%s); the phones of push.json are kept in memory", e)
                self._mem = copy.deepcopy(subs)
        return subs

    def _save(self, subs: dict) -> None:
        self._guard()
        demo.stop()             # a phone's subscription is not kept in the demo (push.xml is the real Hub's)
        root = ET.Element("push", version="2")
        for ep, sub in subs.items():
            k = sub["info"]["keys"]
            el = ET.SubElement(root, "sub", endpoint=events._text(ep), p256dh=events._text(k["p256dh"]),
                               auth=events._text(k["auth"]), created=f"{sub.get('created') or 0:.0f}")
            if sub.get("lang"):                  # the language in use on that phone
                el.set("lang", sub["lang"])
            if sub.get("delivery"):
                ET.SubElement(el, "delivery").text = json.dumps(sub["delivery"], separators=(",", ":"))
        data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        f = self.path
        self._guard()
        f.parent.mkdir(parents=True, exist_ok=True)
        self._guard()
        with events._FileLock(f.with_name("push.lock"), needed=True):
            self._guard()
            events._refuse_link(f)
            if self._bad:
                self._guard()
                os.replace(f, f.with_name(f.name + ".unreadable"))
                self._bad = False
            for _ in range(20):
                tmp = events._tmp_name(f)
                try:
                    self._guard()
                    fd = events._open(tmp, events._NEW, 0o600)
                    break
                except FileExistsError:
                    continue
            else:
                raise OSError(errno.EEXIST, "no free name for the temporary file")
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
                self._guard()
                events._replace(tmp, f)
                events._sync_dir(f.parent)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        self._mem = None

    def subs(self) -> dict:
        with self.lock:
            return dict(self._load())

    def add(self, info: dict) -> None:
        with self.lock:
            d = self._load()
            if info["endpoint"] not in d and len(d) >= MAX_SUBS:
                raise ValueError(f"too many subscribed phones ({MAX_SUBS}); unsubscribe one first")
            old = d.get(info["endpoint"], {})
            if old and not _same_auth(old["info"]["keys"], info["keys"]):
                raise ValueError("Subscription is unavailable.")    # the endpoint alone does not take a phone over
            if old and old["info"]["keys"] != info["keys"]:
                old = {}  # Rotated subscription keys get fresh preferences and no earlier journal.
            d[info["endpoint"]] = {**old, "info": {"endpoint": info["endpoint"], "keys": info["keys"]},
                                   "created": time.time(), "lang": language_ok(info.get("lang"))}
            self._save(d)

    def preferences(self, info: dict, updates: dict) -> dict:
        """Only the browser holding the subscription and its keys can manage delivery."""
        with self.lock:
            subs = self._load()
            sub = subs.get(info["endpoint"])
            if not sub or sub["info"]["keys"] != info["keys"]:
                raise UnknownSubscription("Subscription is unavailable.")
            state = sub.setdefault("delivery", {})
            if updates:
                alert_delivery.change(state, updates, time.time())
                self._save(subs)
            return {"schedule": state.get("schedule") or alert_delivery.schedule({}),
                    "conditions": [k for k, v in state.get("entries", {}).items()
                                   if k.startswith("c:") and not v.get("cleared")]}

    def recipients(self, event: dict, *, notify=True, targets=None) -> dict:
        """Consume suppressed events immediately; an outgoing alert needs a delivery receipt."""
        with self.lock:
            subs = self._load()
            now = time.time()
            selected = {}
            receipts = {}
            changed = False
            for ep, sub in subs.items():
                keys = sub["info"]["keys"]
                if targets is not None and keys != targets.get(ep):
                    continue
                original = sub.get("delivery", {})
                candidate = copy.deepcopy(original)
                if alert_delivery.eligible(candidate, event, now) and notify:
                    selected[ep] = keys
                    ref = "c:" + event["condition"]["key"] if event.get("condition") else "e:" + str(event["id"])
                    receipts[ep] = (ref, candidate["entries"][ref])
                    if candidate["entries"][ref].get("cleared"):
                        entry = original["entries"][ref]
                        if entry.get("pending_clear", -1) < event["id"]:
                            entry["pending_clear"] = event["id"]
                            changed = True
                elif candidate != original:
                    sub["delivery"] = candidate
                    changed = True
            if changed:
                self._save(subs)
            return selected, receipts

    def confirmed(self, ep, keys, receipt):
        with self.lock:
            subs = self._load()
            sub = subs.get(ep)
            if sub and sub["info"]["keys"] == keys:
                entries = sub.setdefault("delivery", {}).setdefault("entries", {})
                ref, observed = receipt
                current = entries.get(ref, {})
                if current.get("id", -1) >= observed["id"]:
                    return
                entries.pop(ref, None)
                entries[ref] = observed
                while len(entries) > alert_delivery.MAX_KEYS:
                    entries.pop(next(iter(entries)))
                self._save(subs)

    def delivered_digest(self, endpoint: str, keys: dict, count: int) -> None:
        with self.lock:
            subs = self._load()
            if endpoint in subs and subs[endpoint]["info"]["keys"] == keys:
                state = subs[endpoint].setdefault("delivery", {})
                state["pending"] = max(0, state.get("pending", 0) - count)
                self._save(subs)

    def language_of(self, endpoint: str) -> str | None:
        """The language code the phone sent with its subscription (None: it sent none)."""
        with self.lock:
            return (self._load().get(endpoint) or {}).get("lang") or None

    def remove(self, *endpoints: str) -> None:
        with self.lock:
            d = self._load()
            for ep in endpoints:
                d.pop(ep, None)
            self._save(d)

    def unsubscribe(self, info: dict) -> None:
        """A phone taking itself off: nothing happens unless its `auth` is the stored one."""
        with self.lock:
            d = self._load()
            sub = d.get(info["endpoint"])
            if sub and _same_auth(sub["info"]["keys"], info["keys"]):
                del d[info["endpoint"]]
                self._save(d)


HUB_PATHS = {  # the Hub's routes that keep the subscriptions in ENTERPRISE_PG (api/routes_push.py), written out
    "add": "/api/push/web/add", "preferences": "/api/push/web/preferences", "remove": "/api/push/web/remove",
    "subs": "/api/push/web/subs", "recipients": "/api/push/web/recipients", "confirmed": "/api/push/web/confirmed",
    "digest": "/api/push/web/digest",
}


UNIT = object()  # `person=` of a call this unit makes for itself (its sender), not for a person on the page


class HubStore:
    """ENTERPRISE_PG: the subscriptions are the Hub's (delivery.push_subscription, endpoint and keys sealed under O16,
    opened in the Hub only). Every call asks the Hub through this unit's pairing; nothing is kept here, not even in
    memory. With the Hub away a call fails with the catalogue's `common_hub_no_answer` and nothing is changed.

    `person`: the signed-in person's own session token (None on a page without sign-in), sent as `session` as the
    approver check sends it; the Hub verifies it and reaches only that person's subscriptions. UNIT: this unit's
    sender, which serves every phone."""

    def __init__(self, kit):
        self._kit = kit  # the unit's channel to the Hub (see slots), or a callable giving it

    def _guard(self) -> None:
        datastore_mode.guard_store("O16", backend="postgresql")

    def _ask(self, op: str, body: dict) -> dict:
        from .slots import SlotError
        self._guard()
        kit = self._kit() if callable(self._kit) else self._kit
        try:
            reply = kit.post(HUB_PATHS[op], body)
        except SlotError as e:
            if e.http is None and e.code == "unreachable":
                from ..station.page import say
                raise SlotError(say("common_hub_no_answer"), code="hub_unreachable", http=503) from None
            raise
        if not isinstance(reply, dict):
            raise SlotError("the Hub sent an answer this unit does not understand", code="invalid_response", http=502)
        return reply

    @staticmethod
    def _who(person, body: dict) -> dict:
        return body if person is UNIT else {**body, "session": person if isinstance(person, str) and person else None}

    def subs(self, *, person=UNIT) -> dict:
        subs = self._ask("subs", self._who(person, {})).get("subs")
        return subs if isinstance(subs, dict) else {}

    def add(self, info: dict, *, person=None) -> None:
        self._ask("add", self._who(person, {"subscription": {"endpoint": info["endpoint"], "keys": info["keys"]},
                                            "lang": language_ok(info.get("lang"))}))

    def preferences(self, info: dict, updates: dict, *, person=None) -> dict:
        return self._ask("preferences", self._who(person, {
            "subscription": {"endpoint": info["endpoint"], "keys": info["keys"]}, "updates": updates}))

    def recipients(self, event: dict, *, notify=True, targets=None):
        reply = self._ask("recipients", {"event": event, "notify": bool(notify), "targets": targets})
        receipts = {ep: (r[0], r[1]) for ep, r in (reply.get("receipts") or {}).items()}
        return reply.get("selected") or {}, receipts

    def confirmed(self, ep, keys, receipt):
        ref, observed = receipt
        self._ask("confirmed", {"endpoint": ep, "keys": keys, "receipt": [ref, observed]})

    def delivered_digest(self, endpoint: str, keys: dict, count: int) -> None:
        self._ask("digest", {"endpoint": endpoint, "keys": keys, "count": count})

    def language_of(self, endpoint: str) -> str | None:
        return (self.subs().get(endpoint) or {}).get("lang") or None

    def remove(self, *endpoints: str, person=UNIT) -> None:
        self._ask("remove", self._who(person, {"endpoints": list(endpoints)}))

    def unsubscribe(self, info: dict, *, person=None) -> None:
        from .slots import SlotError
        try:
            self._ask("remove", self._who(person, {"subscription": {"endpoint": info["endpoint"], "keys": info["keys"]}}))
        except SlotError as e:
            if e.http != 400:
                raise
            # a Hub not yet updated takes only addresses: the `auth` is checked here instead
            sub = self.subs(person=person).get(info["endpoint"])
            if sub and _same_auth(sub["info"]["keys"], info["keys"]):
                self.remove(info["endpoint"], person=person)


class Subscriptions:
    """What the web app uses: `push.xml` (`Store`) in HOME and LEGACY_SPLIT, the Hub (`HubStore`) in ENTERPRISE_PG,
    chosen again on every call (the mode can change while the unit runs)."""

    def __init__(self, files: Store, kit):
        self.files = files  # today's file store, kept whole in HOME and LEGACY_SPLIT
        self.hub = HubStore(kit)  # the Hub's store in ENTERPRISE_PG

    def which(self):
        from .. import moved_store
        return self.hub if moved_store.in_database("O16") else self.files

    def __getattr__(self, name):
        return getattr(self.which(), name)

    # The page's calls for a person: the Hub gets who it is; push.xml has no owners, so the files ignore it.
    def subs(self, *, person=UNIT) -> dict:
        store = self.which()
        return store.subs(person=person) if store is self.hub else store.subs()

    def add(self, info: dict, *, person=None) -> None:
        store = self.which()
        return store.add(info, person=person) if store is self.hub else store.add(info)

    def preferences(self, info: dict, updates: dict, *, person=None) -> dict:
        store = self.which()
        return store.preferences(info, updates, person=person) if store is self.hub else store.preferences(info, updates)

    def remove(self, *endpoints: str, person=UNIT) -> None:
        store = self.which()
        return store.remove(*endpoints, person=person) if store is self.hub else store.remove(*endpoints)

    def unsubscribe(self, info: dict, *, person=None) -> None:
        store = self.which()
        return store.unsubscribe(info, person=person) if store is self.hub else store.unsubscribe(info)


LANGUAGE = re.compile(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})?")


def language_ok(code) -> str | None:
    """A language code as the Hub names them (`en`, `de`, `pt-BR`), or None."""
    return code if isinstance(code, str) and LANGUAGE.fullmatch(code) else None


def check_subscription(sub) -> dict:
    """The subscription object the browser made -> {endpoint, keys}; ValueError for anything else."""
    if not isinstance(sub, dict) or not endpoint_ok(sub.get("endpoint")):
        raise ValueError("unsupported push service")
    keys = sub.get("keys")
    if not isinstance(keys, dict) or not isinstance(keys.get("p256dh"), str) or not keys["p256dh"] \
            or not isinstance(keys.get("auth"), str) or not keys["auth"]:
        raise ValueError("subscription has no keys")
    return {"endpoint": sub["endpoint"], "keys": {"p256dh": keys["p256dh"], "auth": keys["auth"]}}


def _public_key(key) -> str:
    """The applicationServerKey of a private key, base64url."""
    from cryptography.hazmat.primitives import serialization
    pub = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return base64.urlsafe_b64encode(pub).rstrip(b"=").decode()


def _database_vapid() -> tuple[str, str]:
    """`vapid()` from the database: the private key stays in memory, as base64url DER. The Hub's processes make it on
    first use; the web unit only reads it (it has no write role)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from ..enterprise import secrets_store
    from ..enterprise.store.repos import intake_state_c
    web = secrets_store._loaded_web_key() is not None     # only the web unit is given the web key
    with moved_store.reading("web" if web else None) as tx:
        pem = intake_state_c.secret(tx, "O17")
    if pem is None:
        if web:
            raise OSError("the Hub has not made the push signing key yet")
        demo.stop()             # no key is made in the demo
        with moved_store.transaction("vapid") as tx:
            pem = intake_state_c.secret(tx, "O17")
            if pem is None:
                pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
                    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption()).decode("ascii")
                intake_state_c.set_secret(tx, "O17", pem)
    key = serialization.load_pem_private_key(pem.encode("ascii"), None)
    der = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    return base64.urlsafe_b64encode(der).rstrip(b"=").decode(), _public_key(key)


def vapid() -> tuple[str, str]:
    """(what the sender signs with, applicationServerKey as base64url); generated on first use. The first is the
    private key's PEM path, or with the database the key itself."""
    if moved_store.in_database("O17"):
        return _database_vapid()
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    path = state_dir() / "vapid.pem"
    _guard_vapid(path)
    if not path.exists():
        demo.stop()             # no key is made in the demo
        _guard_vapid(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        key = ec.generate_private_key(ec.SECP256R1())
        tmp = path.with_name("vapid.pem.tmp")
        _guard_vapid(path)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
            _guard_vapid(path)
            os.replace(tmp, path)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
    _guard_vapid(path)
    return str(path), _public_key(serialization.load_pem_private_key(path.read_bytes(), None))


def topic_of(tag: str) -> str:
    """The Topic header for a tag: at most 32 characters of URL-safe base64 (a hash, so any tag fits). A push service
    that honours it replaces a message it still holds with the same Topic by the newer one."""
    return base64.urlsafe_b64encode(hashlib.sha256(tag.encode("utf-8")).digest()).rstrip(b"=").decode()[:32]


def webpush_sender(subject: str):
    """sender(info, payload, topic=None, ttl=None) -> HTTP status, through pywebpush (imported here, so a missing
    package only fails when an alert is sent)."""
    def send(info: dict, payload: str, topic: str | None = None, ttl: int | None = None) -> int:
        demo.stop()             # nothing goes to a push service in the demo
        from pywebpush import WebPushException, webpush
        try:
            r = webpush(info, payload, vapid_private_key=vapid()[0], ttl=ttl or 6 * 3600, vapid_claims={"sub": subject},
                        headers={"Urgency": "high", **({"Topic": topic} if topic else {})}, timeout=10)
            return int(getattr(r, "status_code", 201))
        except WebPushException as e:
            return int(getattr(e.response, "status_code", 0) or 0)
    return send


def _topic_refused(code: int) -> bool:
    """A 4xx that may be the push service refusing the Topic header (not 'gone' 404/410, not 'slow down' 429)."""
    return 400 <= code < 500 and code not in (404, 410, 429)


def send_all(store: Store, title: str, body: str, tag: str, *, sender, url: str = "",
             budget: float | None = None, replace: bool = False, texts=None, recipients=None, confirmed=None) -> dict:
    """Send one alert to every subscription; the ones the push service says are gone (404 / 410) are dropped.
    {"sent": how many the push services took, "failed": [what went wrong, one line each], "removed": how many were
    dropped}. `budget` is the most seconds to spend, counted from when the subscriptions have been read: the
    subscriptions left after it are not tried, but the first one always is. `replace`: the notification of an ended
    alert: same tag, silent, no new alert sound (`renotify` false), a short TTL. Every push carries a Topic made from
    its tag; a service that answers 4xx to it gets the push once more without it and, when that is taken, is not sent
    the Topic again. `texts(lang)`: the (title, body) in a phone's language, asked once per language among the
    subscriptions that sent one; when it fails or gives nothing, those phones get `title` and `body`."""
    demo.stop()                 # no push in the demo: not even the subscriptions are read
    subs = store.subs()
    if recipients is not None:
        subs = {ep: sub for ep, sub in subs.items() if sub["info"]["keys"] == recipients.get(ep)}
    deadline = None if budget is None else time.monotonic() + budget
    payloads: dict = {}

    def payload_for(lang):
        if lang not in payloads:
            t, b = title, body
            if lang and texts:
                try:
                    got = texts(lang)
                    if got:
                        t, b = got
                except datastore_mode.DatastoreRefused:
                    raise
                except Exception as e:  # noqa: BLE001 - the Hub's own words are sent instead
                    log.warning("alert texts in %s: %s", lang, type(e).__name__)
            payloads[lang] = json.dumps({"title": t, "body": b, "tag": tag, "url": url,
                                         **({"silent": True, "renotify": False} if replace else {})})
        return payloads[lang]
    topic, ttl = topic_of(tag), (REPLACE_TTL if replace else None)
    dead = []
    sent, failed = 0, []
    for n, (ep, sub) in enumerate(subs.items()):
        if n and deadline is not None and time.monotonic() > deadline:
            failed.append(f"{urlparse(ep).hostname} not tried: out of time")
            continue
        host = (urlparse(ep).hostname or "").lower()
        payload = payload_for(sub.get("lang") if texts else None)
        try:
            use = None if host in NO_TOPIC else topic
            store._guard()
            _guard_vapid(state_dir() / "vapid.pem")
            code = sender(sub["info"], payload, topic=use, ttl=ttl)
            if use and _topic_refused(code):
                store._guard()
                _guard_vapid(state_dir() / "vapid.pem")
                again = sender(sub["info"], payload, topic=None, ttl=ttl)
                if 200 <= again < 300:
                    NO_TOPIC.add(host)
                    log.info("push service %s refused the Topic header: left out for it from now on", host)
                code = again
        except datastore_mode.DatastoreRefused:
            raise
        except Exception as e:  # noqa: BLE001 - one dead service must not stop the rest
            log.warning("push to %s failed: %s", urlparse(ep).hostname, type(e).__name__)
            failed.append(f"cannot reach {urlparse(ep).hostname} ({type(e).__name__})")
            continue
        if code in (404, 410):
            dead.append(ep)
        elif not 200 <= code < 300:
            log.warning("push to %s answered %s", urlparse(ep).hostname, code)
            failed.append(f"{urlparse(ep).hostname} answered {code}" if code else f"no answer from {urlparse(ep).hostname}")
        else:
            sent += 1
            if confirmed:
                confirmed(ep, sub["info"]["keys"])
    if dead:
        store.remove(*dead)
    return {"sent": sent, "failed": failed, "removed": len(dead)}


def event_text(event: dict) -> tuple[str, str]:
    """(title, one body line) of an alert event. STUB until the batch: it reads the `title` and `text` the Hub's
    GET api/events builds for each event (EA3's function does it there); swap to EA3's own text function then."""
    title = event.get("title") or event.get("kind") or "Alert"
    return str(title), str(event.get("text") or "")


def event_url(base: str, event: dict) -> str:
    """The place that fixes it, as an address under the web app's `base`. STUB for the places the phone web app does
    not have (EA7 decides): the printer's page for `printer`, the app's home for any other."""
    action = event.get("action") or {}
    if action.get("place") == "printer" and action.get("id"):
        return f"{base}/#printers/{quote(str(action['id']), safe='')}"
    return base + "/"


class Feed(threading.Thread):
    """Waits on the Hub's events (GET api/events, through the web unit's channel to the Hub) and sends each alert to
    the subscriptions. It starts from the newest event the Hub has, kept in memory: history is never replayed."""

    def __init__(self, kit, store: Store, sender, url: str, wait: float = FEED_WAIT, retry: float = FEED_RETRY):
        super().__init__(name="push-feed", daemon=True)
        self.kit, self.store, self.sender, self.url, self.wait, self.retry = kit, store, sender, url, wait, retry
        self.last: int | None = None
        self.pending = {}  # Transiently failed event deliveries and their original subscriptions.
        self.stop_flag = threading.Event()

    def newest(self) -> int:
        """The id of the newest event the Hub has (read in pages: the answer has no last-id field)."""
        since = 0
        while True:
            r = self.kit.get("/api/events?" + urlencode({"since": since, "limit": 1000}))
            nxt = r.get("next")
            if not r.get("events") or not isinstance(nxt, int) or nxt <= since:
                return since
            since = nxt

    def send(self, event: dict) -> None:
        """One notification for one alert event; a condition that is already raised at that severity sends nothing.
        A condition that ends sends the ending event's own notification in place of the alert's (print paused or
        runout, device down); nothing for any other ending, and no push that shows nothing."""
        if demo.is_on():        # the demo's alerts are for its own page: no phone is told
            return
        cond = event.get("condition") or {}
        key = cond.get("key") if isinstance(cond, dict) else None
        ending = bool(key and cond.get("state") != "raised")
        notify = (key.split(":")[0] in REPLACED_BY_ENDING and bool(event.get("title"))) if ending else event.get("alert") is True
        if not ending and not notify:
            return
        targets = self.pending.get(event["id"], (None, None))[1]
        try:
            recipients, receipts = self.store.recipients(event, notify=notify, targets=targets)
        except datastore_mode.DatastoreRefused:
            raise
        except Exception as e:
            status = getattr(e, "http", None)
            if getattr(e, "code", None) == "unpaired" or (status is not None and 400 <= status < 500):
                self.pending.pop(event["id"], None)    # the Hub refuses it: asking again changes nothing
            else:
                self.keep(event, targets)    # no answer or a 5xx: who to tell is not known yet, ask again
            raise
        if not recipients:
            self.pending.pop(event["id"], None)
            return
        outstanding = dict(recipients)

        def confirmed(ep, keys):
            self.store.confirmed(ep, keys, receipts[ep])
            outstanding.pop(ep, None)

        title, body = event_text(event)
        try:
            send_all(self.store, title, body, TAG_CONDITION + key if key else f"{TAG_EVENT}{event['id']}",
                     sender=self.sender, url=event_url(self.url.rstrip("/"), event), replace=ending,
                     recipients=recipients, confirmed=confirmed, texts=lambda lang: self.texts_in(event, lang))
        finally:
            # The cursor may already be past this event. Keep only targets without a saved receipt.
            if outstanding:
                self.keep(event, outstanding)
            else:
                self.pending.pop(event["id"], None)

    def keep(self, event: dict, targets: dict | None) -> None:
        """Hold `event` for another try, to `targets` (None: not asked yet, so whoever is subscribed then)."""
        self.pending[event["id"]] = (event, targets)
        while len(self.pending) > alert_delivery.MAX_KEYS:
            self.pending.pop(next(iter(self.pending)))

    def texts_in(self, event: dict, lang: str) -> tuple[str, str] | None:
        """(title, body) of `event` in a phone's language: the same event asked of the Hub again with `lang` (the Hub
        writes its texts in the language asked, `?lang=<code>`). A Hub that does not translate yet answers its own words, and
        None (no such event in the answer) leaves the texts already built."""
        eid = event.get("id")
        if not isinstance(eid, int):
            return None
        r = self.kit.get("/api/events?" + urlencode({"since": eid - 1, "limit": 1, "lang": lang}))
        for ev in r.get("events") or []:
            if isinstance(ev, dict) and ev.get("id") == eid and ev.get("title"):
                return event_text(ev)
        return None

    def tick(self) -> None:
        if self.last is None:
            self.last = self.newest()
        t0 = time.monotonic()
        r = self.kit.get("/api/events?" + urlencode({"since": self.last, "wait": self.wait}))
        if not r.get("events") and time.monotonic() - t0 < 1.0:
            self.stop_flag.wait(1.0)        # an answer that came at once without news: do not spin
        retries = tuple(self.pending.values())
        for ev in r.get("events") or []:
            if not isinstance(ev, dict) or not isinstance(ev.get("id"), int) or ev["id"] <= self.last:
                continue
            try:
                self.send(ev)
            except datastore_mode.DatastoreRefused:
                raise
            except Exception as e:  # noqa: BLE001 - one bad event must not stop the rest
                log.warning("push of event %s: %s: %s", ev.get("id"), type(e).__name__, e)
            self.last = ev["id"]
        if not demo.is_on():
            for event, _ in retries:
                if event["id"] in self.pending:
                    try:
                        self.send(event)
                    except datastore_mode.DatastoreRefused:
                        raise
                    except Exception as e:  # noqa: BLE001 - it stays in `pending`; the others still go
                        log.warning("push of event %s: %s: %s", event["id"], type(e).__name__, e)
            self.flush_digests()

    def flush_digests(self) -> None:
        for ep, sub in self.store.subs().items():
            state = sub.get("delivery", {})
            count = state.get("pending", 0)
            if count and not alert_delivery.quiet(state.get("schedule", {}), time.time()):
                result = send_all(self.store, "Quiet hours ended", f"Alerts during quiet hours: {count}",
                                  "sw-quiet-digest", sender=self.sender, url=self.url, recipients={ep: sub["info"]["keys"]})
                if result["sent"]:
                    self.store.delivered_digest(ep, sub["info"]["keys"], count)

    def run(self) -> None:
        while not self.stop_flag.is_set():
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001 - the Hub is down or restarting: ask again soon
                log.warning("push feed: %s: %s", type(e).__name__, e)
                self.stop_flag.wait(self.retry)
