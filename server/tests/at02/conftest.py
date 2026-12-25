"""Marker protocol for tools/at02/trace.py. Only explicit AT02 cases request this fixture."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
import uuid

import pytest

from spoolwarden.envnames import new_name

# The older names of the path settings a case pins, by the part that follows their prefix.
_PINNED = {name.removeprefix("FK_"): name for name in (
    "FK_ETC", "FK_STATE", "FK_WEB_STATE", "FK_OPT", "FK_BACKUPS", "FK_SETUP_RUN",
    "FK_NO_SYSTEMD", "FK_FAILED_DIR", "FK_NATIVE_INVENTORY_DB")}


@pytest.fixture(autouse=True)
def _isolate_paths(monkeypatch, tmp_path, _no_real_kit_paths, _state_dir):
    """Keep the parent harness's FK paths and record hook. Discard higher-priority host overrides."""
    for key in ("ETC", "STATE", "OPT", "WEB_STATE", "BACKUPS", "SETUP_RUN", "FAILED_DIR", "NATIVE_INVENTORY_DB"):
        monkeypatch.delenv("SPOOLWARDEN_" + key, raising=False)
    for name in ("FK_WEB_STATE", "FK_FAILED_DIR"):  # older names a host may still set; readers fall back to them
        monkeypatch.delenv(name, raising=False)
    for name, relative in (("FK_BACKUPS", "kit-backups"), ("FK_SETUP_RUN", "kit-run"),  # older names, so that a case's
                           ("FK_NATIVE_INVENTORY_DB", "kit-native/inventory.db")):      # own new-name setting still wins
        monkeypatch.setenv(name, str(tmp_path / relative))


@pytest.fixture
def at02_paths(monkeypatch):
    """Pin both generations of path settings for product readers and their child processes."""
    def pin(key, value):
        for name in (_PINNED[key], new_name(_PINNED[key])):
            monkeypatch.setenv(name, str(value))

    return pin


@pytest.fixture
def at02_apply_record(tmp_path, monkeypatch):
    """Run only the record action, with command execution forbidden and a temporary authority."""
    def apply_record():
        from spoolwarden import datastore_mode as dm
        from spoolwarden.apply import executor
        from spoolwarden.apply.plan import Action

        record = dm.record_path()
        assert record.is_absolute() and record.resolve().is_relative_to(tmp_path.resolve())
        # The patched record already includes tmp_path. Do not prepend the harness sysroot again.
        with monkeypatch.context() as apply_env:
            for name in ("FK_NO_SYSTEMD", new_name("FK_NO_SYSTEMD")):
                apply_env.setenv(name, "0")
            executor.execute([Action("datastore_record", None)], root=Path(record.anchor), resources=tmp_path,
                             run=lambda cmd: pytest.fail(str(cmd)))

    return apply_record


@pytest.fixture
def at02_trace(request):
    """Bracket only production activity. Test setup, teardown and evidence writing are outside the window."""
    count = 0

    @contextmanager
    def window(*, profile="blocked", roots=None, allow_spool=False):
        nonlocal count
        if sys.platform != "linux":
            yield
            return
        from spoolwarden import config
        from spoolwarden.envnames import env_for_old

        if "AT02_TRACE_DIR" not in os.environ:
            pytest.fail("Linux trace cases require tools/at02/trace.py")
        if profile not in ("blocked", "home", "legacy"):
            raise ValueError("unknown AT02 trace profile")
        if allow_spool:
            from spoolwarden import datastore_mode
            assert profile == "blocked" and datastore_mode.read_mode().mode == datastore_mode.ENTERPRISE_PG

        base = Path(os.environ["AT02_TRACE_DIR"])
        paths = config.paths()
        stores = {key: getattr(paths, key) for key in ("etc", "state", "web", "backups")}
        # env_for_old takes the older name and reads the current one first.
        stores["inventory"] = Path(env_for_old("FK_NATIVE_INVENTORY_DB", "/var/lib/spoolwarden-inventory/inventory.db")).parent
        stores["failed"] = Path(env_for_old("FK_FAILED_DIR") or paths.state / "failed")
        if roots:
            stores.update(roots)
        count += 1
        key = uuid.uuid4().hex
        meta = {"name": f"{request.node.nodeid}#{count}", "profile": profile, "spool": bool(allow_spool),
                "roots": {k: str(Path(v).absolute()) for k, v in stores.items()}}
        (base / (key + ".json")).write_text(json.dumps(meta), encoding="utf-8")
        (base / (key + ".begin")).mkdir()
        try:
            yield
        finally:
            (base / (key + ".end")).mkdir()

    yield window
    if sys.platform == "linux" and not count:
        pytest.fail("AT02 case requested tracing but produced no evidence window")
