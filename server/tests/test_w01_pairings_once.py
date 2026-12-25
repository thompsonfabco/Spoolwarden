"""An export into a new Hub: the Hub's own pairings are listed once each and their tokens work there; an unpaired one
does not come back."""
from __future__ import annotations

import json
import shutil

import pytest

from spoolwarden import config, datastore_mode as dm, pairing
from spoolwarden.api.routes_intake import INTAKE_TOKEN
from spoolwarden.cli import cmd_certs
from spoolwarden.cli.common import CLI_TOKEN
from spoolwarden.enterprise.store import reverse_export as rx
from spoolwarden.web import slots
from test_w01_t07_3 import (  # noqa: F401  (fixtures)
    _convert, _empty_live, _export, connection, posix,
)

# the Hub's own pairings: (root, token file, the device name it signs in as)
OWN = (("web", "kit_token", slots.DEVICE_NAME), ("state", INTAKE_TOKEN, slots.INTAKE_DEVICE),
       ("state", CLI_TOKEN, slots.CLI_DEVICE))


def _hub(monkeypatch, folder) -> None:
    """Point the program at one Hub's folders."""
    for name, variable in (("etc", "ETC"), ("state", "STATE"), ("web", "WEB_STATE"), ("backups", "BACKUPS")):
        (folder / name).mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv(f"SPOOLWARDEN_{variable}", str(folder / name))
    assert cmd_certs.cmd_cert() == 0     # pairing needs the Hub's certificate


def _pair_own(folder) -> dict[str, str]:
    """Each of the Hub's own processes pairs itself, as it does when its token file is missing: {file: token}."""
    return {name: slots.pair_token(folder / root / name, name=device) for root, name, device in OWN}


def _old_hub(monkeypatch, tmp_path):
    """A Hub's folders with its own pairings made."""
    live = _empty_live(tmp_path)
    (live.etc / "config.xml").write_bytes(b"<config/>")
    _hub(monkeypatch, tmp_path / "live")
    return live, _pair_own(tmp_path / "live")


def _converted_export(connection, live, tmp_path):
    """Convert the Hub to the database and export it again."""
    shutil.copytree(tmp_path / "live", tmp_path / "copy")    # converted from: nothing writes into it
    _convert(connection, type(live)(*(tmp_path / "copy" / name for name in rx.ROOTS)))
    out = tmp_path / "out"
    _export(connection, live, out)
    return out


@posix
@pytest.mark.datastore_record    # the new Hub has a mode record of its own
def test_the_hub_s_own_pairings_work_on_the_new_hub_and_are_listed_once(connection, monkeypatch, tmp_path):
    live, old = _old_hub(monkeypatch, tmp_path)
    phone = pairing.issue("test phone").token
    assert pairing.check(phone)
    out = _converted_export(connection, live, tmp_path)

    new = tmp_path / "new"
    _hub(monkeypatch, new)
    monkeypatch.setattr(dm, "record_path", lambda: tmp_path / "new-record" / dm.RECORD_NAME)    # never converted
    (tmp_path / "new-record").mkdir()
    with dm.record_lock():                             # as the install's boot check leaves a new Hub
        dm.forget_cache()
        dm.write_record(dm.transition(dm.read_mode().record, dm.HOME))
    _pair_own(new)      # a new install has paired its own processes before the files are copied over it
    for name in rx.ROOTS:
        shutil.copytree(out / name, new / name, dirs_exist_ok=True)
    for root, name, device in OWN:      # a process whose token is refused drops it and is paired again
        token = (new / root / name).read_text(encoding="utf-8").strip()
        if pairing.check(token) is None:
            slots.pair_token(new / root / name, name=device)

    assert sorted(d["name"] for d in pairing.devices()) == sorted([*(device for _, _, device in OWN), "test phone"])
    for root, name, device in OWN:
        token = (new / root / name).read_text(encoding="utf-8").strip()
        assert token == old[name]
        assert pairing.check(token) in {d["id"] for d in pairing.devices() if d["name"] == device}
    assert pairing.check(phone)


@posix
@pytest.mark.parametrize("case", ["unpaired", "another device's token", "a link"])
def test_a_token_that_is_not_that_device_s_stays_behind(connection, monkeypatch, tmp_path, case):
    live, old = _old_hub(monkeypatch, tmp_path)
    token_file = live.web / "kit_token"
    if case == "unpaired":      # the file is left behind: the unit has not been refused yet
        assert pairing.revoke(pairing.check(old["kit_token"]))
    elif case == "another device's token":
        token_file.write_text(old[CLI_TOKEN] + "\n", encoding="utf-8")
    else:
        (tmp_path / "elsewhere").write_text(old["kit_token"] + "\n", encoding="utf-8")
        token_file.unlink()
        token_file.symlink_to(tmp_path / "elsewhere")
    out = _converted_export(connection, live, tmp_path)

    assert not (out / "web" / "kit_token").exists()
    assert (out / "state" / CLI_TOKEN).read_text(encoding="utf-8").strip() == old[CLI_TOKEN]
    names = [d["name"] for d in json.loads((out / "state" / "devices.json").read_text(encoding="utf-8"))]
    assert names.count(slots.DEVICE_NAME) == (0 if case == "unpaired" else 1)
