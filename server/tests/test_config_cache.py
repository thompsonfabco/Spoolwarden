"""Unit tests for the stat-keyed cache in ``spoolwarden.config.load_raw``."""
from __future__ import annotations

import json
import os

import pytest

from spoolwarden import config
from spoolwarden.profiles import statexml


@pytest.fixture
def etc(tmp_path, monkeypatch):
    d = tmp_path / "etc"
    d.mkdir()
    monkeypatch.setenv("FK_ETC", str(d))
    config._invalidate_load_cache()
    yield d
    config._invalidate_load_cache()


def test_cache_hit_returns_fresh_copy(etc, monkeypatch):
    config.save({"port": 8710, "placement": {"box_count": 2}})
    first_raw = config.load_raw()
    assert first_raw["port"] == 8710

    reads = 0
    orig_read_xml = config._read_xml

    def counting_read_xml(xf):
        nonlocal reads
        reads += 1
        return orig_read_xml(xf)

    monkeypatch.setattr(config, "_read_xml", counting_read_xml)

    cached_raw = config.load_raw()
    assert reads == 0
    cached_raw["port"] = 9999
    cached_raw["placement"]["box_count"] = 77

    second_raw = config.load_raw()
    assert reads == 0
    assert second_raw["port"] == 8710
    assert second_raw["placement"]["box_count"] == 2

    loaded = config.load()
    loaded["port"] = 1111
    loaded["placement"]["box_count"] = 88
    assert config.load()["port"] == 8710
    assert config.load()["placement"]["box_count"] == 2


def test_cache_invalidates_on_save_and_external_rewrite_including_same_mtime(etc):
    config.save({"port": 8710})
    assert config.load_raw()["port"] == 8710

    # Save invalidates cache even if stat were unchanged.
    config.save({"port": 8711})
    assert config.load_raw()["port"] == 8711

    # External rewrite of config.json with identical mtime_ns but different size.
    jf = etc / "config.json"
    old_stat = jf.stat()
    jf.write_text(json.dumps({"port": 9000, "extra": "longer-payload"}), encoding="utf-8")
    os.utime(jf, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    assert config.load_raw()["port"] == 9000

    # External rewrite of config.xml with identical mtime_ns but different size/content.
    xf = etc / "config.xml"
    old_xstat = xf.stat()
    xml_bytes = statexml.dumps("config", {"port": 9123, "extra": "xml-updated-payload"})
    xf.write_bytes(xml_bytes)
    os.utime(xf, ns=(old_xstat.st_atime_ns, old_xstat.st_mtime_ns))
    assert config.load_raw()["port"] == 9123


def test_damaged_files_never_cached_and_clear_problems_on_repair(etc):
    jf = etc / "config.json"
    xf = etc / "config.xml"
    statexml.clear_problem(xf)

    # Damaged config.json with no config.xml raises and is not cached.
    jf.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ValueError):
        config.load_raw()

    jf.write_text(json.dumps({"port": 8801}), encoding="utf-8")
    assert config.load_raw()["port"] == 8801

    # Damaged config.xml falls back to config.json, records a problem, and is not cached.
    xf.write_bytes(b"<not-closed")
    assert config.load_raw()["port"] == 8801
    assert any(p.startswith(f"{xf} (") for p in statexml.problems())

    # Repairing config.xml immediately clears statexml.problems() on the next load_raw().
    xf.write_bytes(statexml.dumps("config", {"port": 8802}))
    assert config.load_raw()["port"] == 8802
    assert not any(p.startswith(f"{xf} (") for p in statexml.problems())


def test_fk_etc_switch_isolates_cache_and_bounds_size(tmp_path, monkeypatch):
    dir_a = tmp_path / "etc_a"
    dir_b = tmp_path / "etc_b"
    dir_a.mkdir()
    dir_b.mkdir()
    (dir_a / "config.json").write_text(json.dumps({"port": 8100}), encoding="utf-8")
    (dir_b / "config.json").write_text(json.dumps({"port": 8200}), encoding="utf-8")

    config._invalidate_load_cache()
    try:
        monkeypatch.setenv("FK_ETC", str(dir_a))
        assert config.load_raw()["port"] == 8100

        monkeypatch.setenv("FK_ETC", str(dir_b))
        assert config.load_raw()["port"] == 8200

        monkeypatch.setenv("FK_ETC", str(dir_a))
        assert config.load_raw()["port"] == 8100

        for idx in range(config._LOAD_CACHE_MAX + 6):
            d = tmp_path / f"etc_{idx}"
            d.mkdir()
            (d / "config.json").write_text(json.dumps({"port": 8300 + idx}), encoding="utf-8")
            monkeypatch.setenv("FK_ETC", str(d))
            assert config.load_raw()["port"] == 8300 + idx

        with config._LOAD_CACHE_LOCK:
            assert len(config._LOAD_CACHE) <= config._LOAD_CACHE_MAX
    finally:
        config._invalidate_load_cache()
