"""B3: the server's environment reads take the SPOOLWARDEN_ name first and the old FK_ / FILAMENT_KIT_ name second.

Each reader is checked three ways: only the old name set (it still works, as every unit file sets the old names), only the
new name set, and both set with different values (the new one wins)."""
from pathlib import Path

import pytest

from spoolwarden import config, intake, languages, local_intake_install, steps
from spoolwarden.backup import policy
from spoolwarden.enterprise import secrets_store
from spoolwarden.enterprise.auth import providers
from spoolwarden.enterprise.store import drill
from spoolwarden.enterprise.store.restore import models
from spoolwarden.envnames import new_name
from spoolwarden.helper import _jobs


def _set(monkeypatch, old: str, old_value: str | None, new_value: str | None) -> None:
    """Put `old` and its SPOOLWARDEN_ name in the environment as given (None removes it)."""
    for name, value in ((old, old_value), (new_name(old), new_value)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


@pytest.mark.parametrize("old, field", [("FK_ETC", "etc"), ("FK_STATE", "state"), ("FK_BACKUPS", "backups"),
                                        ("FK_OPT", "opt")])
def test_config_paths_read_both_names(monkeypatch, tmp_path, old, field):
    monkeypatch.delenv("FK_WEB_STATE", raising=False)
    monkeypatch.delenv("SPOOLWARDEN_WEB_STATE", raising=False)
    _set(monkeypatch, old, str(tmp_path / "old"), None)
    assert getattr(config.paths(), field) == tmp_path / "old"
    _set(monkeypatch, old, None, str(tmp_path / "new"))
    assert getattr(config.paths(), field) == tmp_path / "new"
    _set(monkeypatch, old, str(tmp_path / "old"), str(tmp_path / "new"))
    assert getattr(config.paths(), field) == tmp_path / "new"


def test_config_web_state_reads_both_names(monkeypatch, tmp_path):
    _set(monkeypatch, "FK_STATE", None, None)
    _set(monkeypatch, "FK_WEB_STATE", str(tmp_path / "web-old"), None)
    assert config.paths().web == tmp_path / "web-old"
    _set(monkeypatch, "FK_WEB_STATE", str(tmp_path / "web-old"), str(tmp_path / "web-new"))
    assert config.paths().web == tmp_path / "web-new"
    _set(monkeypatch, "FK_WEB_STATE", None, None)       # beside the state folder, whichever name gives it
    _set(monkeypatch, "FK_STATE", str(tmp_path / "st"), None)
    assert config.paths().web == tmp_path / "st-web"
    _set(monkeypatch, "FK_STATE", None, str(tmp_path / "stn"))
    assert config.paths().web == tmp_path / "stn-web"


def test_steps_owner_is_read_under_either_name(monkeypatch):
    monkeypatch.delenv("SPOOLWARDEN_STEPS_OWNER", raising=False)
    monkeypatch.setenv(steps.ENV, "4141")                      # the name the program writes for its children
    monkeypatch.setattr(steps, "_made_here", False)
    assert steps.Steps(3).quiet is True
    monkeypatch.delenv(steps.ENV, raising=False)
    monkeypatch.setenv("SPOOLWARDEN_STEPS_OWNER", "4242")
    monkeypatch.setattr(steps, "_made_here", False)
    assert steps.Steps(3).quiet is True


def test_backup_policy_env_reads(monkeypatch, tmp_path):
    _set(monkeypatch, "FK_SPOOLMAN_DB", str(tmp_path / "a.db"), None)
    assert policy.spoolman_db() == tmp_path / "a.db"
    _set(monkeypatch, "FK_SPOOLMAN_DB", str(tmp_path / "a.db"), str(tmp_path / "b.db"))
    assert policy.spoolman_db() == tmp_path / "b.db"
    _set(monkeypatch, "FK_NATIVE_INVENTORY_DB", None, str(tmp_path / "n.db"))
    assert policy.native_db() == tmp_path / "n.db"
    _set(monkeypatch, "FK_NO_SYSTEMD", "1", None)
    assert policy._no_systemd() is True
    _set(monkeypatch, "FK_NO_SYSTEMD", "1", "0")
    assert policy._no_systemd() is False
    _set(monkeypatch, "FK_NO_SYSTEMD", None, "1")
    assert policy._no_systemd() is True


def test_strings_dir_and_failed_dir(monkeypatch, tmp_path):
    _set(monkeypatch, "FK_STRINGS_DIR", str(tmp_path / "s-old"), None)
    assert languages._strings_dir() == (tmp_path / "s-old").resolve()
    _set(monkeypatch, "FK_STRINGS_DIR", str(tmp_path / "s-old"), str(tmp_path / "s-new"))
    assert languages._strings_dir() == (tmp_path / "s-new").resolve()
    _set(monkeypatch, "FK_FAILED_DIR", str(tmp_path / "f-old"), None)
    assert intake._failed_dir() == tmp_path / "f-old"
    _set(monkeypatch, "FK_FAILED_DIR", str(tmp_path / "f-old"), str(tmp_path / "f-new"))
    assert intake._failed_dir() == tmp_path / "f-new"
    _set(monkeypatch, "FK_FAILED_DIR", "", "")                 # empty counts as unset here, as before
    assert intake._failed_dir() == config.paths().state / "failed"


def test_helper_job_env_reads(monkeypatch):
    _set(monkeypatch, "FK_SETUP_RUN", "/run/old", None)
    assert _jobs.run_dir() == Path("/run/old")
    _set(monkeypatch, "FK_SETUP_RUN", "/run/old", "/run/new")
    assert _jobs.run_dir() == Path("/run/new")
    _set(monkeypatch, "FK_NO_SYSTEMD", None, "1")
    assert _jobs._no_systemd() is True


def test_enterprise_env_reads(monkeypatch, tmp_path):
    _set(monkeypatch, "FK_CREDSTORE", str(tmp_path / "c-old"), str(tmp_path / "c-new"))
    assert secrets_store.credential_path().parent == tmp_path / "c-new"
    _set(monkeypatch, "FK_CREDSTORE", str(tmp_path / "c-old"), None)
    assert secrets_store.credential_path().parent == tmp_path / "c-old"
    _set(monkeypatch, "FK_DRILL_TMP", None, str(tmp_path / "d-new"))
    assert drill._drill_base_dir() == tmp_path / "d-new"
    _set(monkeypatch, "FK_DRILL_TMP", str(tmp_path / "d-old"), None)
    assert drill._drill_base_dir() == tmp_path / "d-old"
    (tmp_path / "pg").mkdir()
    (tmp_path / "pg" / "psql").write_text("", encoding="utf-8")
    _set(monkeypatch, "FK_PG_BIN", None, str(tmp_path / "pg"))
    assert models.find_pg_binary("psql") == tmp_path / "pg" / "psql"
    _set(monkeypatch, "FK_PG_BIN", str(tmp_path / "pg"), None)
    assert models.find_pg_binary("psql") == tmp_path / "pg" / "psql"


def test_local_intake_install_env_reads(monkeypatch, tmp_path):
    _set(monkeypatch, "FK_LOCAL_INTAKE_STORE", str(tmp_path / "s-old"), None)
    assert local_intake_install.store() == tmp_path / "s-old"
    _set(monkeypatch, "FK_LOCAL_INTAKE_STORE", str(tmp_path / "s-old"), str(tmp_path / "s-new"))
    assert local_intake_install.store() == tmp_path / "s-new"
    _set(monkeypatch, "FK_VISION_SERVER_PATHS", None, None)
    assert local_intake_install._conflicting_server_install() is None
    present = tmp_path / "vision-server"
    present.mkdir()
    for old_value, new_value in ((str(present), None), (str(tmp_path / "absent"), str(present)), (None, str(present))):
        _set(monkeypatch, "FK_VISION_SERVER_PATHS", old_value, new_value)
        assert local_intake_install._conflicting_server_install() is not None
    _set(monkeypatch, "FK_VISION_SERVER_PATHS", str(present), str(tmp_path / "absent"))      # the new name wins
    assert local_intake_install._conflicting_server_install() is None


def test_process_is_helper_when_either_name_says_so(monkeypatch):
    _set(monkeypatch, "FK_PROCESS", "helper", "other")
    assert providers.in_helper_context() is True
    _set(monkeypatch, "FK_PROCESS", "other", "helper")
    assert providers.in_helper_context() is True


def test_an_empty_new_name_falls_through_to_the_old_name(monkeypatch, tmp_path):
    old, other = str(tmp_path / "old"), str(tmp_path / "new")
    (tmp_path / "old").mkdir()
    _set(monkeypatch, "FK_WEB_STATE", old, "")
    assert config.paths().web == tmp_path / "old"
    _set(monkeypatch, "FK_WEB_STATE", None, None)
    _set(monkeypatch, "FK_STATE", old, "")
    assert config.paths().web == tmp_path / "old-web"
    _set(monkeypatch, "FK_FAILED_DIR", old, "")
    assert intake._failed_dir() == tmp_path / "old"
    _set(monkeypatch, "FK_STRINGS_DIR", old, "")
    assert languages._strings_dir() == (tmp_path / "old").resolve()
    _set(monkeypatch, "FK_DRILL_TMP", old, "")
    assert drill._drill_base_dir() == tmp_path / "old"
    _set(monkeypatch, "FK_LOCAL_INTAKE_STORE", old, "")
    assert local_intake_install.store() == tmp_path / "old"
    (tmp_path / "old" / "psql").write_text("", encoding="utf-8")
    _set(monkeypatch, "FK_PG_BIN", old, "")
    assert models.find_pg_binary("psql") == tmp_path / "old" / "psql"
    _set(monkeypatch, "FK_VISION_SERVER_PATHS", old, "")
    assert local_intake_install._conflicting_server_install() is not None
    _set(monkeypatch, "FK_NO_SYSTEMD", "1", "")
    assert _jobs._no_systemd() is True
    for old_name, value in (("FK_FAILED_DIR", other), ("FK_LOCAL_INTAKE_STORE", other)):     # a non-empty new name still wins
        _set(monkeypatch, old_name, old, value)
    assert intake._failed_dir() == tmp_path / "new"
    assert local_intake_install.store() == tmp_path / "new"
