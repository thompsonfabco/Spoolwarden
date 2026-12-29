"""T04-8 group C: the Hub's own documents and one-value secrets in PostgreSQL (M12, M16, M22, O17, S08, S09, S26).
One round trip through each module's own functions and one unreachable case for each."""
from __future__ import annotations

import base64
import contextlib
import copy

import pytest

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401
from spoolwarden import config, firstrun, intake, languages, library, local_reader, moved_store, voice_state
from spoolwarden.cli import context
from spoolwarden.enterprise import secrets_store
from spoolwarden.enterprise.store.errors import PermissionDenied
from spoolwarden.enterprise.store.repos import intake_state_c
from spoolwarden.setup_page import shell_html
from spoolwarden.web import push


@pytest.fixture(autouse=True)
def folders(monkeypatch, tmp_path):
    """This test's own state and settings folders: what the moved stores must not write."""
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path / "etc"))


@contextlib.contextmanager
def _as_root():
    """The calls inside use root's role, as the helper and `sudo spoolwarden` do."""
    before = moved_store._NAMED  # the name to go back to
    moved_store.name_process("helper")
    try:
        yield
    finally:
        moved_store.name_process(before)


def _sealed_value(store: str) -> str:
    with moved_store.read() as tx:
        tx.cur.execute("SELECT value_enc FROM ops.sealed_secret WHERE store = %s AND key = ''", (store,))
        return tx.cur.fetchone()[0]


def test_first_run_round_trip(moved_pg):
    assert firstrun.load().present is False
    assert firstrun.install_first(["name"]) is True
    assert firstrun.install_first() is False
    firstrun.mark_done("storage")
    got = firstrun.load()
    assert got.shows and got.answered == {"name"} and got.done == {"storage"}
    assert not (config.paths().state / firstrun.FILE).exists()


def test_first_run_unreachable(moved_unreachable):
    assert firstrun.load() == firstrun.FirstRun()
    assert firstrun.set_hidden(True) is False


def test_language_round_trip(moved_pg):
    code = next(x["code"] for x in languages.status()["languages"] if x["code"] != "en")
    assert languages.set_hub_language(code)["hub"] == code
    assert languages.status()["hub"] == code
    assert not (config.paths().state / languages.STATE_FILE).exists()


def test_language_unreachable(moved_unreachable):
    with pytest.raises(OSError):
        languages.status()
    assert languages.hub_code() is None


def test_voice_round_trip(moved_pg):
    cfg = copy.deepcopy(config.DEFAULTS)
    assert voice_state.save({"volume": 30}, cfg) is True
    assert voice_state.save({"speech": False}, cfg) is True
    assert voice_state.stored(cfg) == {"volume": 30, "speech": False}
    assert not (config.paths().state / voice_state.FILE).exists()


def test_voice_unreachable(moved_unreachable):
    cfg = copy.deepcopy(config.DEFAULTS)
    assert voice_state.save({"volume": 30}, cfg) is False
    assert voice_state.stored(cfg) == {}


def test_anthropic_key_round_trip(moved_pg):
    with _as_root():
        context.write_key("synthetic-key")
    assert context.read_key() == "synthetic-key"
    assert "synthetic-key" not in _sealed_value("S08")
    assert not (config.paths().etc / context.KEY_FILE).exists()
    with _as_root():
        assert context.remove_key() is True
        assert context.remove_key() is False
    assert context.read_key() == ""


def test_anthropic_key_unreachable(moved_unreachable):
    with pytest.raises(OSError):
        context.read_key()
    assert context.check_key() == (False, "Anthropic key not read: the database does not answer")


def test_reader_token_round_trip(moved_pg):
    with _as_root():
        local_reader.write_token("synthetic-token")
    assert local_reader._token() == "synthetic-token"
    assert "synthetic-token" not in _sealed_value("S09")
    assert not (config.paths().etc / local_reader.TOKEN_FILE).exists()
    with _as_root():
        assert local_reader.remove_token() is True
    assert local_reader._token() == ""


def test_reader_token_unreachable(moved_unreachable):
    with pytest.raises(OSError):
        local_reader._token()


def test_github_token_round_trip(moved_pg):
    with _as_root():
        library.write_token("synthetic-token")
    assert library._token() == "synthetic-token"
    assert "synthetic-token" not in _sealed_value("S26")
    assert not (config.paths().etc / library.TOKEN_FILE).exists()
    with _as_root():
        assert library.remove_token() is True
    assert library._token() is None


def test_github_token_unreachable(moved_unreachable):
    with pytest.raises(OSError):
        library._token()


def test_push_key_round_trip(moved_pg):
    signer, public = push.vapid()
    assert push.vapid() == (signer, public)
    stored = _sealed_value("O17")
    assert stored.startswith("enc:v1:") and "PRIVATE KEY" not in stored and signer not in stored
    assert not (push.state_dir() / "vapid.pem").exists()


def test_push_key_unreachable(moved_unreachable):
    with pytest.raises(OSError):
        push.vapid()


def test_pg_the_setup_page_sees_the_stored_secrets(moved_pg):
    names = ("anthropic_key", "local_intake_token", "github_token")
    assert not any(shell_html._present(name) for name in names)
    with _as_root():
        context.write_key("synthetic-key")
        local_reader.write_token("synthetic-token")
        library.write_token("synthetic-token")
    assert all(shell_html._present(name, strict=True) for name in names)


def test_the_setup_page_does_not_read_no_key_without_a_database(moved_unreachable):
    assert shell_html._present("anthropic_key") is False
    with pytest.raises(moved_store.Unreachable):
        shell_html._present("anthropic_key", strict=True)


def test_pg_the_web_unit_reads_its_secrets_with_the_web_role_and_the_web_key(moved_pg, monkeypatch, tmp_path):
    with _as_root():
        context.write_key("synthetic-key")
        local_reader.write_token("synthetic-token")
    made = push.vapid()
    credentials = tmp_path / "credentials"
    credentials.mkdir()
    web_key = secrets_store.derive_web_key(base64.b64decode("A" * 43 + "="))   # of moved_pg's master key
    (credentials / secrets_store.WEB_CREDENTIAL_NAME).write_bytes(base64.b64encode(web_key))
    monkeypatch.delenv("SPOOLWARDEN_SECRETS_KEY")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(credentials))
    monkeypatch.setattr(moved_store, "_NAMED", None)
    moved_store.name_process("web")     # as web/__main__.py does at the unit's start
    with moved_store.reading() as tx:
        tx.cur.execute("SELECT current_user")
        assert tx.cur.fetchone()[0] == "sw_web_r"
    assert context.read_key() == "synthetic-key"
    assert local_reader._token() == "synthetic-token"
    assert push.vapid() == made


def test_pg_a_secret_that_does_not_open_is_set_and_unreadable_not_absent(moved_pg, monkeypatch):
    with _as_root():
        context.write_key("synthetic-key")
        local_reader.write_token("synthetic-token")
        library.write_token("synthetic-token")
    monkeypatch.setenv("SPOOLWARDEN_SECRETS_KEY", base64.b64encode(b"\x01" * 32).decode("ascii"))   # another key
    assert context.key_stored()
    assert all(shell_html._present(name, strict=True) for name in ("anthropic_key", "local_intake_token", "github_token"))
    assert context.check_key() == (False, "Anthropic key not read: the stored key cannot be opened")
    with pytest.raises(intake.ReadError) as got:
        intake._api_key()
    assert got.value.code == "bad_key" and "could not be read" in str(got.value)
    with pytest.raises(library.LibraryError):
        library._token()


@pytest.mark.parametrize("code", ["S08", "S09", "S26"])
def test_pg_the_service_role_reads_a_root_secret_and_cannot_change_it(moved_pg, code):
    with _as_root(), moved_store.write() as tx:
        intake_state_c.set_secret(tx, code, "synthetic-key")
    made = _sealed_value(code)
    with moved_store.reading() as tx:
        assert intake_state_c.secret(tx, code) == "synthetic-key"
    with pytest.raises(PermissionDenied), moved_store.write() as tx:
        intake_state_c.set_secret(tx, code, "other-key")      # an insert, also over the row that is there
    with moved_store.write() as tx:                           # the policies hide the row from a change
        tx.cur.execute("UPDATE ops.sealed_secret SET updated_by = 'x' WHERE store = %s", (code,))
        assert tx.cur.rowcount == 0
        tx.cur.execute("DELETE FROM ops.sealed_secret WHERE store = %s", (code,))
        assert tx.cur.rowcount == 0
    assert _sealed_value(code) == made


def test_pg_setting_a_secret_again_works_over_a_row_that_does_not_open(moved_pg, monkeypatch):
    with _as_root():
        context.write_key("synthetic-key")
        local_reader.write_token("synthetic-token")
        library.write_token("synthetic-token")
    monkeypatch.setenv("SPOOLWARDEN_SECRETS_KEY", base64.b64encode(b"\x01" * 32).decode("ascii"))   # another key
    with _as_root():
        context.write_key("other-key")
        local_reader.write_token("other-token")
        library.write_token("other-token")
    assert context.read_key() == "other-key"
    assert local_reader._token() == "other-token"
    assert library._token() == "other-token"


def test_no_keep_days_is_given_when_the_setting_cannot_be_read(moved_unreachable, capsys):
    from spoolwarden.backup.__main__ import main
    assert main(["keep-days"]) == 1
    assert capsys.readouterr().out == ""


def test_a_command_says_the_database_is_unreachable(moved_unreachable, monkeypatch, capsys):
    from spoolwarden import cli
    from spoolwarden.enterprise import store
    from spoolwarden.enterprise.store.errors import StoreUnavailable

    def refused(process="service"):    # the reason the pool gives when nothing answers the connect
        raise StoreUnavailable("no database", reason="connect_failed")

    monkeypatch.setattr(store, "get", refused)
    assert cli.main(["catalog", "status"]) == 1
    out = capsys.readouterr()
    assert "database unreachable" in out.out + out.err and "Traceback" not in out.err
