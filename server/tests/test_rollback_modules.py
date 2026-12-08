"""A config written by this release still passes 0.3.0's `modules.validate` after `update --rollback`
(final review of release-v040, finding 1). 0.3.0 refuses any module name it does not know, even when it is false,
and its install.sh ends with `modules apply`, so one stray `"klipper": false` stopped a rollback half done."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from fakes.hub_settings import NATIVE
from spoolwarden import apply, cli, config, modules, updates
from spoolwarden.cli import modules_menu
from test_updates import Runner, _cfg, _state, env, key, srv  # noqa: F401  (fixtures)

OLD_SRC = Path(__file__).parent / "data" / "v0.3.0" / "modules.py.txt"   # v0.3.0:server/spoolwarden/modules.py


@pytest.fixture(scope="module")
def old():
    """0.3.0's modules.py, loaded as its own module (it imports nothing from the kit)."""
    loader = importlib.machinery.SourceFileLoader("modules_v030", str(OLD_SRC))
    spec = importlib.util.spec_from_loader("modules_v030", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod            # dataclasses look the module up by name
    spec.loader.exec_module(mod)
    yield mod
    sys.modules.pop(spec.name, None)


def _for_0_3_0(cfg):
    """The settings as 0.3.0 reads them: it has no built-in inventory, so a server there needs another one's address.
    This test is about module names, not the inventory (the way back to 0.7.7 is tested below)."""
    out = {k: v for k, v in cfg.items() if k not in ("inventory_backend", "inventory_url")}
    out["spoolman_url"] = "http://spoolman.example.lan:7912"
    return out


def test_the_frozen_copy_is_v0_3_0s_file():
    git = shutil.which("git")
    root = Path(__file__).resolve().parents[2]
    if not git:
        pytest.skip("no git")
    got = subprocess.run([git, "-C", str(root), "show", "v0.3.0:server/spoolwarden/modules.py"],
                         capture_output=True)
    if got.returncode:
        pytest.skip("tag v0.3.0 is not in this checkout (a shallow clone)")
    assert got.stdout.replace(b"\r\n", b"\n") == OLD_SRC.read_bytes().replace(b"\r\n", b"\n")


def test_the_only_module_0_3_0_lacks_is_listed_for_the_rollback(old):
    assert set(modules.MODULES) - set(old.MODULES) == set(modules.NEWER)


@pytest.mark.parametrize("mode", sorted(modules.MODES))
def test_every_mode_written_here_passes_0_3_0(old, mode):
    cfg = modules.set_mode({**NATIVE, "station": {"allow": ["192.0.2.10"]}}, mode, say=None)   # station: the server's address
    assert "klipper" not in cfg["modules"]
    old.validate(_for_0_3_0(cfg))


def test_switching_a_module_writes_no_name_0_3_0_lacks(old):
    cfg = modules.set_mode({}, "server", say=None)
    cfg = modules_menu._with_modules(cfg, modules.enabled(cfg) | {"updates"})
    assert cfg["modules"]["updates"] is True and "klipper" not in cfg["modules"]
    old.validate(_for_0_3_0(cfg))
    cfg = modules_menu._with_modules(cfg, modules.enabled(cfg) - {"updates"})
    assert cfg["modules"]["updates"] is False          # modules 0.3.0 knows are still written true/false ...
    old.validate(_for_0_3_0(cfg))


def test_an_opt_in_module_switched_off_still_has_its_units_disabled():
    """... so `apply` still disables an opt-in module's units (it does that only for a configured one)."""
    cfg = modules.set_mode({}, "server", say=None)
    on = modules_menu._with_modules(cfg, modules.enabled(cfg) | {"updates"})
    off = modules_menu._with_modules(on, modules.enabled(on) - {"updates"})
    units = {u for unit in modules.MODULES["updates"].units for u in apply._unit_files(unit)}
    assert units
    disabled = {a.arg for a in apply.plan(off, resolve=lambda h: ["192.0.2.1"]) if a.kind == "disable"}
    assert units <= disabled


def _write(env, cfg):
    config.save(cfg)            # both forms: the rollback reads config.xml first


def _read(env):
    return config.load_raw()


def test_klipper_switched_off_here_is_dropped_before_a_rollback_to_0_3_0(env, old, capsys):
    cfg = modules.set_mode({}, "server", say=None)
    cfg = modules_menu._with_modules(cfg, modules.enabled(cfg) | {"klipper"})
    cfg = modules_menu._with_modules(cfg, modules.enabled(cfg) - {"klipper"})
    assert cfg["modules"]["klipper"] is False
    with pytest.raises(old.ModuleError, match="unknown module 'klipper'"):
        old.validate(_for_0_3_0(cfg))                   # the review's failure, without the guard
    _write(env, cfg)
    assert updates._modules_fit("0.3.0")
    after = _read(env)
    assert "klipper" not in after["modules"]
    old.validate(_for_0_3_0(after))
    assert "Removed klipper" in capsys.readouterr().out


def test_klipper_on_refuses_a_rollback_to_0_3_0(env, capsys):
    cfg = modules.set_mode({}, "server", say=None)
    cfg = modules_menu._with_modules(cfg, modules.enabled(cfg) | {"klipper"})
    _write(env, cfg)
    assert not updates._modules_fit("0.3.0")
    assert "`sudo spoolwarden modules disable klipper` first" in capsys.readouterr().err
    assert _read(env) == cfg                            # nothing changed


def test_a_release_that_knows_klipper_keeps_the_entry(env):
    cfg = {"modules": {"server": True, "klipper": False}}
    _write(env, cfg)
    assert updates._modules_fit("0.4.0") and updates._modules_fit("0.5.1")
    assert _read(env) == cfg


def test_rollback_to_0_3_0_stops_before_installing_when_klipper_is_on(env, srv, key, monkeypatch, capsys):
    srv.add("0.3.0")
    srv.add("0.4.0")
    monkeypatch.setattr(updates, "current_version", lambda: "0.3.0")
    _cfg(env, on=("updates",))
    config.save({k: v for k, v in config.load_raw().items() if k not in ("inventory_backend", "inventory_url")})      # settings from before the built-in inventory (no Hub service, so no old inventory is named): only such a Hub can go back to 0.3.0
    cfg = config.load()
    assert updates.update(cfg, fetcher=srv.fetcher(), run=Runner()) == 0
    monkeypatch.setattr(updates, "current_version", lambda: "0.4.0")
    raw = _read(env)
    raw["modules"] = dict(raw.get("modules") or {}, klipper=True)
    _write(env, raw)
    run = Runner()
    assert updates.rollback(cfg, run=run) == 1 and run.cmds == []
    assert _state(env)["previous"] == "0.3.0"           # still kept, so it can be tried again
    raw["modules"]["klipper"] = False
    _write(env, raw)
    capsys.readouterr()
    assert updates.rollback(cfg, run=Runner()) == 0
    assert "klipper" not in _read(env)["modules"]


# ---------- the way back to 0.7.7: what this release writes must pass 0.7.7's own checks ----------

V077_TAG = "v0.7.7"  # the one release the way back restores (plan 2.3)
V077_TREE_ENV = "SPOOLWARDEN_V077_TREE"  # a folder holding the tag's server/ tree, for a copy of the checkout with no git
_V077_CHECK = """
import json, sys
cfg = json.load(sys.stdin)
from spoolwarden import modules
out = {}
try:
    modules.validate(cfg)
    out["validate"] = "ok"
except Exception as exc:
    out["validate"] = str(exc)
if cfg.get("native_moonraker") is not None:
    from spoolwarden import moonraker_takeover
    try:
        moonraker_takeover.Policy.parse(cfg["native_moonraker"])
        out["policy"] = "ok"
    except Exception as exc:
        out["policy"] = str(exc)
print(json.dumps(out))
"""  # runs inside 0.7.7's own package: its modules.validate and its listener Policy.parse


@pytest.fixture(scope="module")
def v077(tmp_path_factory):
    """The tag's server/spoolwarden tree: from SPOOLWARDEN_V077_TREE, else `git archive` of the tag, else skipped."""
    import io
    import os
    import tarfile

    given = os.environ.get(V077_TREE_ENV)
    if given and (Path(given) / "server" / "spoolwarden" / "modules.py").is_file():
        return Path(given)
    git = shutil.which("git")
    if not git:
        pytest.skip("no git and no " + V077_TREE_ENV)
    root = Path(__file__).resolve().parents[2]
    got = subprocess.run([git, "-C", str(root), "archive", "--format=tar", V077_TAG, "server/spoolwarden"],
                         capture_output=True)
    if got.returncode:
        pytest.skip(f"tag {V077_TAG} is not in this checkout and {V077_TREE_ENV} is not set")
    dest = tmp_path_factory.mktemp("v077")
    with tarfile.open(fileobj=io.BytesIO(got.stdout)) as tar:
        tar.extractall(dest, filter="data")
    return dest


def _v077_says(tree, cfg, work):
    """What 0.7.7's `modules.validate` (and `Policy.parse` for a listener policy) say about `cfg`."""
    import os

    env = {**os.environ, "PYTHONPATH": str(tree / "server"), "FK_NO_SYSTEMD": "1", "SPOOLWARDEN_NO_SYSTEMD": "1"}
    done = subprocess.run([sys.executable, "-c", _V077_CHECK], input=json.dumps(cfg), env=env, cwd=work,
                          capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_the_fixture_really_runs_0_7_7(v077, tmp_path):
    """Not vacuous: 0.7.7 refuses a name it does not know, and a server with no inventory of its own."""
    assert _v077_says(v077, {"modules": {"nope": True}}, tmp_path)["validate"] != "ok"
    assert _v077_says(v077, {"modules": {"server": True}, "spoolman_url": "http://127.0.0.1:7912"},
                      tmp_path)["validate"] != "ok"


@pytest.mark.parametrize("mode", ["server", "all-in-one"])
def test_a_0_8_config_validates_under_0_7_7(env, v077, tmp_path, mode):
    cfg = modules.set_mode({}, mode, say=None)
    cfg["inventory_printer_edits"] = True        # the D7 switch: a key 0.7.7 has never heard of
    _write(env, cfg)
    saved = _read(env)
    assert saved["inventory_url"] == saved["spoolman_url"] == "http://127.0.0.1:7913"    # both keys, one value (D10)
    assert saved["inventory_backend"] == "native" and "spoolman" not in saved["modules"]
    assert _v077_says(v077, saved, tmp_path) == {"validate": "ok"}


def test_a_config_that_names_the_old_feature_as_off_still_validates_under_0_7_7_and_here(env, v077, tmp_path):
    cfg = modules.set_mode({}, "server", say=None)
    cfg["modules"]["spoolman"] = False              # what a 0.7.5 to 0.7.7 native Hub has on disk
    assert _v077_says(v077, cfg, tmp_path) == {"validate": "ok"}
    modules.validate(cfg)
    assert "spoolman" not in modules.module_map(modules.enabled(cfg), cfg)    # and the next save drops the name


def test_the_listener_policy_written_here_passes_0_7_7s_policy_parse(env, v077, tmp_path):
    from spoolwarden import moonraker_takeover as takeover

    policy = takeover.Policy.parse({"bind": "0.0.0.0", "clients": ["192.168.1.20", "192.168.1.21"],
                                    "nfc_readers": ["192.168.1.21"]})
    cfg = modules.set_mode({}, "server", say=None)
    cfg["native_moonraker"] = policy.config()
    assert takeover.for_config(cfg) == policy
    assert _v077_says(v077, cfg, tmp_path) == {"validate": "ok", "policy": "ok"}


def test_save_keeps_both_address_keys_equal_and_the_changed_one_wins(env):
    here = {"modules": {"server": True}, "inventory_backend": "native"}
    _write(env, {**here, "spoolman_url": "http://127.0.0.1:7913"})                     # a 0.7.x file: one key
    assert (_read(env)["inventory_url"], _read(env)["spoolman_url"]) == ("http://127.0.0.1:7913",) * 2
    _write(env, {**_read(env), "inventory_url": "http://127.0.0.1:9"})                  # the new key changed
    assert (_read(env)["inventory_url"], _read(env)["spoolman_url"]) == ("http://127.0.0.1:9",) * 2
    _write(env, {**_read(env), "spoolman_url": "http://127.0.0.1:8"})                   # the old key changed
    assert (_read(env)["inventory_url"], _read(env)["spoolman_url"]) == ("http://127.0.0.1:8",) * 2
    _write(env, {"modules": {"station": True}})                                         # neither key present: none added
    assert "inventory_url" not in _read(env)
