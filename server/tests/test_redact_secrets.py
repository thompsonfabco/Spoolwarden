"""What `redact.secrets` takes out of a log that is shown, and what it leaves. The lines are the product's own log calls and
job output, with an invented secret where an error, an address or a setting is quoted. `HUSH` marks every part of a secret."""
from __future__ import annotations

import time

import pytest

from spoolwarden import datastore_mode, redact, secret_text
from spoolwarden.inventory_client import InventoryError

STAMP = "2026-12-20T08:00:00-0500 hub spoolwarden[123]: "     # what journalctl -o short-iso puts before a line
KEY = ("-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BHUSH1\nabcdHUSH2/+x0123456789\nHUSH3w==\n"
       "-----END PRIVATE KEY-----")     # the shape of a private key, not a key

# (a line or some lines, what must still be readable)
SECRET = [
    # the shapes that were missed before
    (KEY, ""),
    ("saml: cannot load the key:\n" + KEY + "\nINFO spoolwarden.x: next", "INFO spoolwarden.x: next"),
    (KEY.replace("PRIVATE KEY", "RSA PRIVATE KEY"), ""),
    (KEY.replace("PRIVATE KEY", "ENCRYPTED PRIVATE KEY"), ""),
    (KEY.replace("PRIVATE KEY", "OPENSSH PRIVATE KEY"), ""),
    ('settings: {"sp_key": "' + KEY.replace("\n", "\\n") + '", "entity": "hub"}', '"entity": "hub"'),
    (KEY.split("\n", 1)[1] + "\nINFO spoolwarden.x: next", "INFO spoolwarden.x: next"),       # its first line was cut off
    ('first-run file not read: {"user": "bob", "password": "HUSH", "port": 5432}', '"port": 5432'),
    ('{"password": "HUSH1 and HUSH2", "user": "bob"}', '"user": "bob"'),
    ('{"password": "HUSH1 \\" HUSH2", "user": "bob"}', '"user": "bob"'),
    ('body "{\\"password\\": \\"HUSH1 HUSH2\\", \\"user\\": \\"bob\\"}"', "bob"),
    ("settings {'password': 'HUSH1 HUSH2', 'port': 5432}", "'port': 5432"),
    ("settings {'password': b'HUSH', 'port': 5432}", "'port': 5432"),
    ("settings {'password': ['HUSH1', 'HUSH2']}", "settings"),
    ('connecting with password="HUSH" host=db', "host=db"),
    ("connecting with password='HUSH1 HUSH2' host=db", "host=db"),
    ("Admin password: HUSH1 HUSH2 HUSH3", "Admin password:"),
    ("passphrase: HUSH1 horse HUSH2 staple", "passphrase:"),
    ("password=HUSH1 HUSH2 dbname=spools", "dbname=spools"),
    ("DB_PASSWORD=HUSH", "DB_PASSWORD="),
    ("environment: HOME=/root DB_PASSWORD=HUSH LANG=C", "LANG=C"),
    ("PGPASSWORD=HUSH", "PGPASSWORD="),
    ("SPOOLWARDEN_BACKUP_PASS=HUSH", "BACKUP_PASS="),
    ("WIFI_PSK=HUSH", "WIFI_PSK="),
    ("client_secret=HUSH", "client_secret="),
    ("Command '['pg_dump', '--password', 'HUSH1 HUSH2', '--user', 'bob']' returned non-zero exit status 1.", "'--user', 'bob'"),
    ("running: mosquitto_sub --password HUSH --host printer", "--host printer"),
    ("running: mosquitto_sub --password=HUSH --host printer", "--host printer"),
    ("running: tool --api-key HUSH status", "status"),
    ("running: tool --token 'HUSH1 HUSH2' status", "status"),
    ("New password:\nHUSH1 HUSH2\nsaved", "saved"),
    ("New password:\n\nHUSH1 HUSH2\nsaved", "saved"),
    ("token:\nHUSH\nsaved", "saved"),
    ('password="HUSH1\nHUSH2 HUSH3\nHUSH4" host=db\nsaved', "host=db\nsaved"),
    ("wifi:\n  password: |\n    HUSH1\n    HUSH2\n  ssid: shop", "ssid: shop"),
    ("wifi:\n  password:\n    HUSH1\n    HUSH2\n  ssid: shop", "ssid: shop"),
    ("password: HUSH1 \\\nHUSH2\nsaved", "saved"),
    # values in the product's own log calls
    ("ERROR spoolwarden.web.push: push feed: URLError: http://bob:HUSH@hub.lan:8765/api", "hub.lan:8765/api"),
    ("WARNING spoolwarden.bridge: usage: printer A1: cannot list spools: http://bob:HUSH1@HUSH2@10.0.0.2:8765", "10.0.0.2:8765"),
    ("WARNING spoolwarden.enterprise.store: root audit spool could not be drained: postgresql://kit:HUSH@db:5432/kit", "db:5432/kit"),
    ("station: cannot reach kit:HUSH@station.lan", "station.lan"),
    ("local reader GET http://10.0.0.9:8710/v1/health?token=HUSH&full=1 -> HTTP 401 (code=-)", "full=1 -> HTTP 401 (code=-)"),
    ("camera: GET /camera.mjpeg?ticket=HUSH refused", "refused"),
    ("cloud label reader: 401 for sk-ant-api03-HUSH-x", "cloud label reader: 401 for"),
    ("library: 403 with Authorization: Bearer HUSH.HUSH from api", "from api"),
    ("library: headers {'Authorization': 'Basic HUSH==', 'Accept': '*/*'}", "'Accept': '*/*'"),
    ("library: bearer HUSH.x was refused", "was refused"),
    ("moonraker 10.0.0.7:7125 X-Api-Key: HUSH", "10.0.0.7:7125"),
    ("moonraker headers [('x-api-key', 'HUSH'), ('accept', 'json')]", "('accept', 'json')"),
    ("OIDC back-channel logout refused (ref 12ab): eyJhbGciOiJI.HUSH1.HUSH2", "(ref 12ab)"),
    ("session " + "fk" + "s_HUSHabcdefghijklmnop was refused", "was refused"),
    ("Cookie: __Host-sw_session=HUSH1; sw_setup_trusted=HUSH2", "Cookie:"),
    ("fk" + "it://pair?h=kit.local&p=8710&t=HUSH&fp=ab", ""),
    ("Open https://hub.lan/setup  (setup code: 1HUSH-5678)", "https://hub.lan/setup"),
    ("printer A1: access code: 12HUSH34 refused", "refused"),
    ("pairing_code=48HUSH", "pairing_code="),
    ("MFA enrolment code for 'bob': HUSH", "'bob'"),
    ("registry: <access_code>HUSH</access_code><model>A1</model>", "<model>A1</model>"),
    ("STATEMENT:  ALTER ROLE kit PASSWORD 'HUSH1 HUSH2'", "ALTER ROLE kit"),
    ("\u0130 password=HUSH", "password="),      # a letter that becomes two when it is made small
]

# lines that hold such a word and no secret: they must stay as they are
HARMLESS = [
    "password changed", "token expired", "the web passphrase is set", "a spool named \"key\" was added", "Spool key moved to Shelf 2",
    "WARNING spoolwarden.backup: nightly backup: the backup password file cannot be read (PermissionError); no backup was written",
    "nightly backup: a backup password is required while the Enterprise module is enabled; no backup was written",
    "Note: the backup is encrypted with your backup password: keep the password safe to restore it.",
    "/b/kit.dump could not be decrypted with this Hub's backup password: Wrong password, or the file is damaged. Nothing was changed.",
    "restore: the enterprise master key could not be read ([Errno 2] No such file or directory: '/etc/spoolwarden/enterprise.key')",
    "restore: could not put the enterprise key mode back (denied)", "restore: could not save backup password (denied)",
    "camera 01P: the printer's address, Access Code or pin changed; restarting",
    "10.0.0.5:990: certificate changed: pinned ab12, presented cd34; not sending the Access Code",
    "ftps 01P: TLS pin verified", "local reader TLS pin changed at 10.0.0.9:8710 (trust=pin)",
    "LDAP authentication failed for 'bob': bad credentials (empty DN)",
    "SAML SP private key is not configured for EncryptedAssertion decryption",
    "Reading unencrypted plaintext secret for 'ldap_bind'", "no backup password is set: /b/kit.dump stays unencrypted (owner only)",
    "setup helper: op=backup_password_set store refusal status=409 code=conflict",
    "http error status=403 code=token_required", "refused service account token from 10.0.0.4 held back (reason: expired)",
    "reader tokens refused (no reader is accepted until fixed): [Errno 13] Permission denied: '/etc/spoolwarden/reader_tokens.xml'",
    "setup: setup code grant refused (expired) from 10.0.0.4", "button panel on Wi-Fi from 10.0.0.8: wrong token",
    "the kit server refused its own phone web app's pairing token (the device 'web' was unpaired?); its Printers tab is off",
    "took the web unit's read off the old slot service token /etc/slots/token",
    "refresh token replay for client c1: all its tokens revoked; reconnect in Claude".replace(" in Claude", ""),
    "pairing code rejected: reason=spent", "pairing token rejected: reason=unknown_or_expired",
    "pairing code verified: device_id=d1 kind=phone", "pairing issued: device_id=d1 kind=phone",
    "login refused: wrong_passphrase", "oauth code refused: missing_or_expired",
    "local reader GET http://10.0.0.9:8710/v1/read (timeout=30.0s, auth=True)",
    "push to fcm.example.com answered 410", "camera_ticket spent", "Reader token r1 (bench). Remove it later with: sudo spoolwarden tag-reader revoke r1",
    "Moonraker wants an API key: add it with `spoolwarden klipper api-key`",
    "the local reader needs a token: set it on the setup page (Settings, Local label reader)",
    "Error: --clear and --api-key do not go together. use one of them.", "pass --token-file with a token made by: sudo spoolwarden tag-reader new-token",
    "the SCIM token: they are invalidated and must be issued again", "Catalog token: sudo spoolwarden catalog token",
    "Wrote /root/secrets.h (mode 600). It holds the token and the Wi-Fi password: delete it once the reader is flashed.",
    "Setup page: https://hub.lan/setup  (its setup code, at a terminal: sudo spoolwarden setup-code)",
    "cannot read /root/token.txt (No such file or directory)", "Printed password_reset_jig.3mf: 42.5 g from spool 2",
    "invalid SCIM bearer token", "ACME authorization fetch failed (timeout)", "SIEM webhook: authorization refused, cookie ignored",
    "settings {'password': None, 'api_key': '', 'port': 5432}", "password: not set", "api_key=None port=7125", "secret: (none)",
    "tokens=1200 cost=0.01", "spoolwarden-setup-job@apply.service: Deactivated successfully.",
    "-----BEGIN CERTIFICATE-----\nMIIBszCCAVmgAwIBAgIU\n-----END CERTIFICATE-----",
    "inventory: cannot list spools for printer slots: inventory GET /spool -> 503", "==> step 2 of 4 Checking its signature",
    "keyword: PETG", "monkey=1", "design=2 sign=3 signal=4", "bypass: on", "compass=N",
]


def test_the_lists_are_long_enough():
    assert len(SECRET) >= 40 and len(HARMLESS) >= 40


def _in_the_journal(text: str) -> str:
    return "\n".join(STAMP + line for line in text.split("\n"))


@pytest.mark.parametrize("place", [str, _in_the_journal], ids=["job", "journal"])
@pytest.mark.parametrize("text,stays", SECRET)
def test_a_secret_is_hidden_and_the_rest_stays(text, stays, place):
    out = redact.secrets(place(text))
    assert "HUSH" not in out
    for line in stays.split("\n"):
        assert line in out
    assert out.count("\n") == text.count("\n")      # every line stays a line, so a count of lines is right
    assert redact.secrets(out) == out               # a kept log is cleaned again when it is shown
    assert "HUSH" not in redact.text(place(text), [])


@pytest.mark.parametrize("place", [str, _in_the_journal], ids=["job", "journal"])
@pytest.mark.parametrize("text", HARMLESS)
def test_a_harmless_line_stays_as_it_is(text, place):
    assert redact.secrets(place(text)) == place(text)


@pytest.mark.parametrize("text", [line for line in HARMLESS if not any(s in line for s in ("10.0.0", ".lan", "example.com"))])
def test_a_harmless_line_without_an_address_stays_in_the_job_log_too(text):
    assert redact.text(text, []) == text


@pytest.mark.parametrize("place", [str, _in_the_journal], ids=["job", "journal"])
@pytest.mark.parametrize("cut", range(1, 83))
def test_a_key_whose_start_was_cut_goes_with_a_message_inside_it(cut, place):
    """A long key, with a line of another thread in it, and the part of a log that is read begins somewhere in the key."""
    message = "INFO spoolwarden.x: 3 spools read"
    lines = ["-----BEGIN PRIVATE KEY-----", *(f"HUSH{n:04}abcd" for n in range(80)), "-----END PRIVATE KEY-----", "next line"]
    lines.insert(41, message)
    out = redact.secrets(place("\n".join(lines[cut:])))
    assert "HUSH" not in out and out.endswith("next line") and (message in out) == (cut <= 41)


def test_a_sentence_of_the_command_line_stays_when_it_is_wrapped():
    """Only a job's own log has it like this: there the lines have nothing before them."""
    line = "Note: the backup is encrypted with your backup password: keep the\n      password safe to restore it.\nDone."
    assert redact.secrets(line) == redact.text(line, []) == line


@pytest.mark.parametrize("clean", [redact.secrets, lambda s: redact.text(s, [])], ids=["secrets", "text"])
def test_the_start_of_a_log_reads_the_same_when_the_log_grows(clean):
    """A page reads a running job's log in pieces, each from where the last one ended."""
    log = "==> spoolwarden update\n" + "\n".join(text for text, _ in SECRET if not text.startswith("MIIE")) + "\n"
    whole, at = clean(log), 0
    while at := log.find("\n", at) + 1:
        assert whole.startswith(clean(log[:at]))


@pytest.mark.parametrize("name", ["nas.lan.bob-house.local", "printer.home.smith.internal", "a.local.b.lan:8080", "x.example.home.arpa"])
def test_a_local_name_goes_up_to_its_last_end(name):
    assert redact.text(f"cannot reach {name}, again", []) == "cannot reach <hidden>, again"


def test_addresses_names_and_serials_stay_in_a_services_log():
    line = STAMP + "INFO spoolwarden.bridge: printer 00M09A123456789 at 10.20.30.11:8883 (bench.lan), http://hub.lan:8765/api, bob@example.org"
    assert redact.secrets(line) == line


@pytest.mark.parametrize("word,out", [
    ("http://bob:a@b:c/d@host:1/x", "http://host:1/x"), ("http://bob@host/x", "http://host/x"), ("http://host/x", "http://host/x"),
    ("http://a:b@one,https://c:d@two", "http://one,https://two"), ("(bob:pw@host)", "(host)"), ("bob@host", "bob@host")])
def test_the_user_of_an_address_goes_and_its_host_stays(word, out):
    assert redact.without_user(word) == out


# an address whose password has no plain `@` behind it, or a password beside the address
CUT_ADDRESSES = [
    ("cannot reach http://hub:HUSH", "cannot reach http://hub:<hidden>"),
    ("cannot reach http://hub:HUSH... again", "cannot reach http://hub:<hidden> again"),
    ('{"url": "http://hub:HUSH", "port": 5432}', '{"url": "http://hub:<hidden>", "port": 5432}'),
    ("redis://:HUSH", "redis://:<hidden>"),
    ("http://hub:80HUSH", "http://hub:<hidden>"),
    ("GET /login?next=http%3A%2F%2Fhub%3AHUSH%40host%2Fx&a=1", "GET /login?next=http%3A%2F%2Fhost%2Fx&a=1"),
    ("GET /login?next=http%3A//hub%3AHUSH%40host&a=1", "GET /login?next=http%3A//host&a=1"),
    ("next=http%253A%252F%252Fhub%253AHUSH%2540host", "next=http%253A%252F%252Fhost"),
    ("next=http%3A%2F%2Fhub%3AHUSH&a=1", "next=http%3A%2F%2Fhub%3A<hidden>&a=1"),
    ("postgresql://db/inv?user=hub&password=HUSH&a=1", "postgresql://db/inv?user=hub&password=<hidden>&a=1"),
    ("http://db/inv?api_key=HUSH", "http://db/inv?api_key=<hidden>"),
    ("cannot reach http://hub:HUSH HUSH@host:80/x", "cannot reach http://hub:<hidden>host:80/x"),
    ("http://hub:HUSH,x://HUSH@host", "http://hub:<hidden>"),
    ("http://hub:HUSH'x://HUSH@host", "http://hub:<hidden>'x://host"),
    ("http://hub:HUSH&#64;host/x", "http://host/x"),
    ("http://hub:HUSH&#x40;host/x", "http://host/x"),
    ("http://hub:HUSH\uff20host/x", "http://host/x"),
    ("hub:HUSH\uff20host", "host"),
    ("//HUSH@host/x", "//host/x"),
    ("host=db user=hub password=HUSH", "host=db user=hub password=<hidden>"),
    ('{"user": "hub", "password": "HUSH"}', '{"user": "hub", "password": "<hidden>"}'),
]


@pytest.mark.parametrize("line,out", CUT_ADDRESSES)
def test_a_password_goes_where_the_address_is_cut_or_written_in_another_way(line, out):
    assert redact.secrets(line) == out
    assert "HUSH" not in redact.text(line, [])


@pytest.mark.parametrize("line,out", CUT_ADDRESSES)
def test_a_sentence_of_the_inventory_is_cleaned_in_the_same_way(line, out):
    """Its own sentence for a refused change, and what it says to do while the database mode refuses."""
    assert InventoryError("x", 422, {"message": line}).said == out
    body = {"code": datastore_mode.REFUSAL_CODE, "reason": "sealed_source", "action": line}
    assert datastore_mode.refusal_from(InventoryError("x", 503, body)).action == out


@pytest.mark.parametrize("line", [
    "cannot reach http://hub:8765", "cannot reach http://hub:8765.", "cannot reach http://hub:8765...", "(http://hub:8765)", "http://hub:8765/x?a=b%40c",
    "http://hub:8765,http://host:80", "'http://hub:8765': refused", "http://hub:8765: refused", "http://[fe80::1]:80/x", "http://hub:<port>/setup",
    "http://hub:PORT/setup", "http://{host}:{port}/x", "http://$HOST:$PORT", "http://hub:${WEB_PORT}", "http://%s:%d/x", "http://hub:8765 bob@host",
    "GET /login?next=http%3A%2F%2Fhub%3A8765%2Fx", "GET /login?next=http%3A%2F%2Fhub%2Fsetup&a=1", "file:///C:/x", "// see @param", "a 100%40 b"])
def test_an_address_without_a_password_stays(line):
    assert redact.secrets(line) == line


@pytest.mark.parametrize("text,out", [
    ("password\n=\nHUSH\nnext", "password\n=\n<hidden>\nnext"),
    ("token \r\n: HUSH\r\nnext", "token \r\n: <hidden>\r\nnext"),
    ("authorization:\nbearer\nHUSH\nnext", "authorization:\nbearer\n<hidden>\nnext"),
    ("Authorization: Basic\nHUSH\nnext", "Authorization: Basic\n<hidden>\nnext"),
    ("password\u00a0: HUSH", "password\u00a0: <hidden>"),
    ("password:\u00a0HUSH", "password:<hidden>"),
    ("token\u202f=\u2003HUSH next", "token\u202f=\u2003<hidden> next"),
    ("password:\n\n\n\nHUSH\nnext", "password:\n\n\n\n<hidden>\nnext"),
    ("password:\n \u00a0\n\n\n\n\u00a0HUSH\nnext", "password:\n \u00a0\n\n\n\n\u00a0<hidden>\nnext"),
    ("The password\n============\nnext", "The password\n============\nnext"),
    ("set a password\nnext", "set a password\nnext")])
def test_the_parts_of_a_secret_can_stand_on_lines_of_their_own(text, out):
    assert redact.secrets(text) == out


@pytest.mark.parametrize("place", [str, _in_the_journal], ids=["job", "journal"])
@pytest.mark.parametrize("text,out", [
    ("restore: wrong password: HUSH\n  Fix: run: sudo spoolwarden certificate", "restore: wrong password: <hidden>\n  Fix: run: sudo spoolwarden certificate"),
    ("password: HUSH\n  Fix: sudo spoolwarden config \r\n  HUSH HUSH", "password: <hidden>\n  Fix: sudo spoolwarden config \r\n  <hidden>"),
    ("password: HUSH\n  HUSH\n  Fix: sudo spoolwarden catalog update\nnext", "password: <hidden>\n  <hidden>\n  Fix: sudo spoolwarden catalog update\nnext"),
    ("password: HUSH\n  Fix: run sudo spoolwarden x --password hush\n  HUSH HUSH", "password: <hidden>\n  <hidden>\n  <hidden>"),
    ("password: HUSH\n  Fix: run sudo spoolwarden correct horse battery", "password: <hidden>\n  <hidden>"),
    ("password: HUSH\n  Fix: sudo spoolwarden catalog update now", "password: <hidden>\n  <hidden>"),
    ("password: HUSH\n  Fix:  sudo spoolwarden catalog update", "password: <hidden>\n  <hidden>"),
    ("password: HUSH\n  Fix: HUSH HUSH", "password: <hidden>\n  <hidden>"),
    ("password: HUSH\n  Fix: run sudo spoolwarden HUSH", "password: <hidden>\n  <hidden>"),
    ("password: HUSH\n  Note: HUSH HUSH", "password: <hidden>\n  <hidden>"),
    ("password: HUSH \\\n  Fix: run sudo spoolwarden hush", "password: <hidden>\n  <hidden>"),
    ('password: "HUSH\n  Fix: run HUSH"', 'password: "<hidden>\n  <hidden>"'),
    ("password:\n  Fix: run HUSH", "password:\n  <hidden>")])
def test_the_hubs_own_advice_below_a_value_stays(text, out, place):
    assert redact.secrets(place(text)) == place(out)
    assert redact.secrets(place(out)) == place(out)


@pytest.mark.parametrize("text", ["Bearer \u00a0password:\nHUSH", 'token: \u00a0--password "HUSH"', "password:\n-----END PRIVATE KEY-----HUSH HUSH",
                                  "authorization:\u00a0passphrase: none HUSH HUSH", "passphrase: none \u00a0HUSH HUSH",
                                  "password:\n\n\n\n\\\npassword:\nHUSH", "--password\u2003=\u00a0http://bob:token,\"HUSH@host",
                                  "bearer = \u3000http://bob:token,\"HUSH@host",
                                  "http://bob:HUSH=#HUSH HUSH?Studio-----END PRIVATE KEY-----[@x",
                                  "--api-key\u2003=\u00a0bob:pw,\"HUSH@host", "--setup-code\u00a0postgres://bob:HUSH HUSH@host"])
def test_a_wider_reading_never_shows_more(text):
    assert "HUSH" not in redact.secrets(text)


def test_the_start_of_a_log_changes_later_only_for_a_key_whose_start_was_cut():
    """What the header of secret_text.py says: a longer log gives the same start, except for the rest of a cut key."""
    lines = ["token=HUSH0 x", "MIIEHUSH1abcd", "INFO next", "-----END PRIVATE KEY-----", "password:", "  HUSH2", "later"]
    whole = redact.secrets("\n".join(lines)).split("\n")
    for n in range(1, len(lines) + 1):
        start = redact.secrets("\n".join(lines[:n])).split("\n")
        assert [i for i in range(n) if start[i] != whole[i]] == ([1] if 2 <= n <= 3 else []), n
    assert "HUSH" not in "\n".join(whole)


@pytest.mark.parametrize("text,readings", [
    ("token=HUSH next\npassword:\n  HUSH\n" * 200, [False]),
    ("token=\u00a0HUSH", [False, True]),
    ("password:\n\n\n\n\nHUSH", [False, True]),
    ("seen at http://bob:x,\"HUSH@host", [False, True])])
def test_the_wide_reading_comes_only_when_it_can_find_more(monkeypatch, text, readings):
    made = []

    class Counted(secret_text._Values):
        def __init__(self, s, wide=False):
            made.append(wide)
            super().__init__(s, wide)
    monkeypatch.setattr(secret_text, "_Values", Counted)
    assert "HUSH" not in redact.secrets(text) and made == readings


def test_a_carriage_return_inside_a_line_does_not_end_it():
    assert redact.secrets("password: \rHUSH\nnext") == "password: \r<hidden>\nnext"


# pieces that make a pattern start again and again
PIECES = ["a", "a-", "a.", "A1", "password", "password ", "password: none ", "password=", 'password="', 'password="\\', "password:\n", "password: x\n  ",
          "token=x ", "--password ", "--a-", '\\"password\\": \\"x', "\\", "://", "a://", ":@", "a@", "a:b@", ",a://", "x=", "-", "eyJ",
          KEY.split("\n", 1)[0], KEY.split("\n", 1)[0] + "\n", "-----END PRIVATE KEY-----\n", "PRIVATE KEY\nabc\n", "1.", "::", " ", "\n", "/user/",
          "uid ", "fk" + "it://", "http://a:b", "http://1:1 ", "a://b:c d ", "http%3A//", "http%3A%2F%2Fa%3Ab", "%25", "//", "//a", "&#64;", "bearer ", "cookie:", "password for ", "x.local ", "a_", ",", "\r", "password:\r\n", STAMP]


# more pieces for the pairs: runs that two parts of one pattern can share
PAIRED = [*PIECES, '"', "'", "\t", "\\n", "=", "#", "password\n", "PRIVATE KEY", "Fix: run ", "\u00a0", ".lan"]


def _cpu(text: str) -> float:
    """The processor time of one cleaning, the best of three."""
    times = []
    for _ in range(3):
        begun = time.process_time()
        redact.text(text, [])
        times.append(time.process_time() - begun)
    return min(times)


@pytest.mark.parametrize("first", PAIRED)
def test_the_time_grows_with_the_size_only_for_pairs_of_pieces(first):
    """A pattern can need two pieces to start again and again: one that opens it and a long run of another. A pair that takes
    long is measured again with four times the size: that may take about four times as long, not sixteen times."""
    def texts(size):
        for second in PAIRED:
            yield second, first + second * (size // len(second)) + "done."
            yield second, (first + second) * (size // len(first + second))
    slow = []
    for number, (second, text) in enumerate(texts(6_000)):
        begun = time.process_time()
        redact.text(text, [])
        if time.process_time() - begun > 0.03:
            slow.append((number, second))
    for number, second in slow:
        small, large = (_cpu(list(texts(size))[number][1]) for size in (12_000, 48_000))
        assert large < 0.1 or large < 9 * small, (first, second, small, large)


@pytest.mark.parametrize("lines", ["password\n-----END PRIVATE KEY-----\n", "abc\n-----END PRIVATE KEY-----\nx y\n"])
def test_many_ends_of_keys_take_no_longer_than_their_size(lines):
    small, large = (_cpu(lines * (size // len(lines))) for size in (60_000, 240_000))
    assert large < 0.1 or large < 9 * small, (small, large)      # Windows counts CPU time in steps of about 16 ms


@pytest.mark.parametrize("piece", PIECES)
def test_the_time_grows_with_the_size_only(piece):
    """1 MB of each piece takes about a second at most on a busy computer. One pattern that starts again at every place takes hours."""
    text = piece * (1_000_000 // len(piece))
    begun = time.process_time()
    redact.text(text, [])
    assert time.process_time() - begun < 10
