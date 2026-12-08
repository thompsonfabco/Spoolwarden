"""envnames.env_first: the new name wins, else the old name, else the default; a variable counts as set when it is
present, even with an empty value (how the path variables are read today)."""
import pytest

from spoolwarden import envnames


def test_only_the_new_name_set(monkeypatch):
    monkeypatch.delenv("FK_ENVNAMES_T", raising=False)
    monkeypatch.setenv("SPOOLWARDEN_ENVNAMES_T", "new")
    assert envnames.env_first("SPOOLWARDEN_ENVNAMES_T", "FK_ENVNAMES_T") == "new"


def test_only_the_old_name_set(monkeypatch):
    monkeypatch.delenv("SPOOLWARDEN_ENVNAMES_T", raising=False)
    monkeypatch.setenv("FK_ENVNAMES_T", "old")
    assert envnames.env_first("SPOOLWARDEN_ENVNAMES_T", "FK_ENVNAMES_T") == "old"


def test_both_set_the_new_name_wins(monkeypatch):
    monkeypatch.setenv("SPOOLWARDEN_ENVNAMES_T", "new")
    monkeypatch.setenv("FK_ENVNAMES_T", "old")
    assert envnames.env_first("SPOOLWARDEN_ENVNAMES_T", "FK_ENVNAMES_T", "dflt") == "new"


def test_neither_set_gives_the_default(monkeypatch):
    monkeypatch.delenv("SPOOLWARDEN_ENVNAMES_T", raising=False)
    monkeypatch.delenv("FK_ENVNAMES_T", raising=False)
    assert envnames.env_first("SPOOLWARDEN_ENVNAMES_T", "FK_ENVNAMES_T") is None
    assert envnames.env_first("SPOOLWARDEN_ENVNAMES_T", "FK_ENVNAMES_T", "dflt") == "dflt"
    assert envnames.env_first("SPOOLWARDEN_ENVNAMES_T", "FK_ENVNAMES_T", "") == ""


def test_environ_argument_is_read_instead_of_os_environ(monkeypatch):
    monkeypatch.setenv("SPOOLWARDEN_ENVNAMES_T", "from-os")
    monkeypatch.setenv("FK_ENVNAMES_T", "from-os-old")
    assert envnames.env_first("SPOOLWARDEN_ENVNAMES_T", "FK_ENVNAMES_T", environ={}) is None
    assert envnames.env_first("SPOOLWARDEN_ENVNAMES_T", "FK_ENVNAMES_T", "d", environ={}) == "d"
    assert envnames.env_first("SPOOLWARDEN_ENVNAMES_T", "FK_ENVNAMES_T", environ={"FK_ENVNAMES_T": "m"}) == "m"
    assert envnames.env_first("SPOOLWARDEN_ENVNAMES_T", "FK_ENVNAMES_T",
                              environ={"SPOOLWARDEN_ENVNAMES_T": "n", "FK_ENVNAMES_T": "m"}) == "n"


def test_os_environ_is_read_at_call_time(monkeypatch):
    monkeypatch.delenv("SPOOLWARDEN_ENVNAMES_T", raising=False)
    monkeypatch.delenv("FK_ENVNAMES_T", raising=False)
    assert envnames.env_first("SPOOLWARDEN_ENVNAMES_T", "FK_ENVNAMES_T", "d") == "d"
    monkeypatch.setenv("FK_ENVNAMES_T", "later")
    assert envnames.env_first("SPOOLWARDEN_ENVNAMES_T", "FK_ENVNAMES_T", "d") == "later"


def test_an_empty_value_counts_as_set():
    new_empty = {"SPOOLWARDEN_X": "", "FK_X": "old"}
    assert envnames.env_first("SPOOLWARDEN_X", "FK_X", "d", new_empty) == ""     # the empty new value hides the old one
    old_empty = {"FK_X": ""}
    assert envnames.env_first("SPOOLWARDEN_X", "FK_X", "d", old_empty) == ""     # an empty old value hides the default


def test_empty_value_matches_a_plain_environ_get_with_a_default():
    env = {"FK_STATE": ""}
    assert envnames.env_first("SPOOLWARDEN_STATE", "FK_STATE", "/var/lib/filament-kit", env) == env.get(
        "FK_STATE", "/var/lib/filament-kit")


@pytest.mark.parametrize("old,new", [("FK_STATE", "SPOOLWARDEN_STATE"), ("FK_NO_SYSTEMD", "SPOOLWARDEN_NO_SYSTEMD"),
                                     ("FILAMENT_KIT_ACTOR", "SPOOLWARDEN_ACTOR"), ("FK_GITHUB_TOKEN", "SPOOLWARDEN_GITHUB_TOKEN")])
def test_new_name_maps_the_old_prefixes(old, new):
    assert envnames.new_name(old) == new


@pytest.mark.parametrize("bad", ["SPOOLWARDEN_X", "FK_", "FILAMENT_KIT_", "PATH", "", "XFK_X"])
def test_new_name_refuses_other_names(bad):
    with pytest.raises(ValueError):
        envnames.new_name(bad)


def test_env_for_old_reads_both_names():
    assert envnames.env_for_old("FK_STATE", "d", {}) == "d"
    assert envnames.env_for_old("FK_STATE", "d", {"FK_STATE": "o"}) == "o"
    assert envnames.env_for_old("FK_STATE", "d", {"FK_STATE": "o", "SPOOLWARDEN_STATE": "n"}) == "n"
    assert envnames.env_for_old("FILAMENT_KIT_ACTOR", environ={"SPOOLWARDEN_ACTOR": "hub"}) == "hub"


def test_env_for_old_reads_os_environ_at_call_time(monkeypatch):
    monkeypatch.delenv("SPOOLWARDEN_ENVNAMES_T", raising=False)
    monkeypatch.setenv("FK_ENVNAMES_T", "o")
    assert envnames.env_for_old("FK_ENVNAMES_T") == "o"
    monkeypatch.setenv("SPOOLWARDEN_ENVNAMES_T", "n")
    assert envnames.env_for_old("FK_ENVNAMES_T") == "n"
