"""Real Hub and Sync export endpoints against independent v1 controls."""
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from zipfile import ZipFile, ZipInfo

import pytest


@pytest.fixture
def endpoints(monkeypatch):
    root = Path(__file__).resolve().parents[1]
    for directory in ("server", "pc-sync", "tools"):
        monkeypatch.syspath_prepend(str(root / directory))
    from qualification import contracts
    from spoolwarden.profiles import exports
    from spoolwarden.plugins.presets.plugin import PLUGIN
    from sw_sync import slicer_exports

    for module, directory in ((contracts, "tools"), (exports, "server"), (slicer_exports, "pc-sync")):
        assert Path(module.__file__).resolve().is_relative_to(root / directory)
    return contracts, exports, PLUGIN.slicer_exports, slicer_exports.read_archive


def _generate(endpoints, folder, target):
    contracts, provider, targets, read = endpoints
    selected = tuple(item for item in targets if item.key == target)
    assert len(selected) == 1
    registry = provider.build_registry(selected)
    records = [{"id": 7, "material": "PETG", "color_hex": "c0ffee", "diameter": 1.75,
                "settings_extruder_temp": 235}, {"id": 8, "material": "PLA\nstart_gcode = invalid"}]
    assert provider.generate_all(folder, records, [], registry, stamp=contracts.example(target).build) == []
    return contracts, provider, registry, read


@pytest.mark.parametrize("target", ["prusa", "superslicer"])
def test_real_refusal_and_recovery(endpoints, tmp_path, target):
    contracts, provider, registry, read = _generate(endpoints, tmp_path, target)
    contracts.compare_recovery(target, provider, registry, tmp_path.resolve(), read)


@pytest.mark.parametrize("version", [True, 0, 2, "1"])
def test_unknown_version(endpoints, version):
    with pytest.raises(ValueError, match="fixture version"):
        endpoints[0].example("prusa", version)


@pytest.mark.parametrize("target", ["prusa", "superslicer"])
def test_candidate_divergence(endpoints, tmp_path, target):
    contracts, provider, registry, read = _generate(endpoints, tmp_path, target)
    args = (target, provider, registry, tmp_path, read)
    discovery = provider.available(tmp_path, registry)
    archive = provider.archive(tmp_path, target, registry)
    contracts.compare_substitute(*args, discovery, archive, read)
    with pytest.raises(ValueError, match="archive bytes"):
        contracts.compare_substitute(*args, discovery, archive + b"junk", read)
    for change in ({"version": True}, {"extra": 0}, {"files": 2}, {"manifest_sha256": "0" * 64}):
        with pytest.raises(ValueError, match="discovery"):
            contracts.compare_substitute(*args, [discovery[0] | change], archive, read)

    for field in ("payload", "member digest", "lineage"):
        def divergent(*values, **options):
            result = read(*values, **options)
            if field == "payload":
                result.clear()
            elif field == "member digest":
                result.digests.clear()
            else:
                result.lineage.clear()
            return result

        with pytest.raises(ValueError, match=field):
            contracts.compare_substitute(*args, discovery, archive, divergent)


@pytest.mark.parametrize("target", ["prusa", "superslicer"])
def test_each_reader_rejects_then_recovers(endpoints, tmp_path, target):
    contracts, provider, registry, read = _generate(endpoints, tmp_path, target)
    discovery = provider.available(tmp_path, registry)
    archive = provider.archive(tmp_path, target, registry)
    calls = []

    def observe(role):
        def reader(data, **options):
            assert data == archive and options["target"] == target
            calls.append((role, options["manifest_sha256"], options["expected_build"]))
            return read(data, **options)
        return reader

    contracts.compare_substitute(target, provider, registry, tmp_path, observe("reference"),
                                 discovery, archive, observe("candidate"))
    digest = discovery[0]["manifest_sha256"]
    build = "20261205-123456"
    expected = [(digest, build), ("0" * 64, build), (digest, build),
                (digest, "20261205-123457"), (digest, build)]
    assert calls == [(role, value, stamp) for role in ("reference", "candidate") for value, stamp in expected]


@pytest.mark.parametrize("target", ["prusa", "superslicer"])
@pytest.mark.parametrize("field", ["manifest_sha256", "expected_build"])
@pytest.mark.parametrize("role", ["reference", "candidate", "both"])
@pytest.mark.parametrize("fault,reason", [
    ("ignore", "accepted mismatch"), ("other", "wrong refusal"),
    ("stuck", "reader unavailable"), ("damaged", "member digest"), ("cached", "reused mutable result"),
])
def test_refusal_divergence(endpoints, tmp_path, target, field, role, fault, reason):
    contracts, provider, registry, read = _generate(endpoints, tmp_path, target)
    discovery = provider.available(tmp_path, registry)
    archive = provider.archive(tmp_path, target, registry)
    valid = {"manifest_sha256": discovery[0]["manifest_sha256"], "expected_build": "20261205-123456"}
    refused = False
    previous = None

    def broken(data, **options):
        nonlocal refused, previous
        if options[field] != valid[field]:
            if fault == "ignore":
                return read(data, **(options | {field: valid[field]}))
            if fault == "other":
                raise ValueError("unrelated failure")
            refused = True
            return read(data, **options)
        if refused and fault == "stuck":
            raise ValueError("reader unavailable")
        result = read(data, **options)
        if refused and fault == "damaged":
            result.digests.clear()
        if refused and fault == "cached":
            return previous
        previous = result
        return result

    reference = read if role == "candidate" else broken
    candidate = read if role == "reference" else broken
    with pytest.raises(ValueError, match=reason):
        contracts.compare_substitute(target, provider, registry, tmp_path, reference,
                                     discovery, archive, candidate)


@pytest.mark.parametrize("files", [{}, {"../bad.ini": b"x"}, {"CON.ini": b"x"},
                                   {"a.ini": b"x", "A.ini": b"y"}, {"a.ini": b"\x00"}])
def test_failed_generator_isolated(endpoints, tmp_path, files):
    _, provider, _, _ = endpoints
    invalid = provider.ExportTarget("bad", "ini", 1, lambda *_: files)
    good = provider.ExportTarget("good", "ini", 1, lambda *_: {"ok.ini": b"x"})
    registry = provider.build_registry((invalid, good))
    assert provider.generate_all(tmp_path, [], [], registry) == ["bad: export unavailable (ValueError)"]
    assert not (tmp_path / "exports" / "bad").exists()
    assert [item["target"] for item in provider.available(tmp_path, registry)] == ["good"]


def _archive(files, *, fields=None, record=None, manifest_size=None, raw_size=None):
    items = [dict(name=name, size=len(data), sha256=sha256(data).hexdigest()) for name, data in files]
    if record:
        items[0].update(record)
    manifest = dict(version=1, schema_version=1, target="prusa", format="ini", files=items)
    manifest.update(fields or {})
    raw = json.dumps(manifest).encode().ljust(manifest_size or 0, b" ")
    members = [("EXPORT.json", raw), *files]
    # Stored ASCII entries use 30 local and 46 central header bytes, plus one 22-byte trailer.
    padding = 0 if raw_size is None else raw_size - 22 - sum(
        76 + 2 * len(name) + len(data) for name, data in members)
    output = BytesIO()
    with ZipFile(output, "w") as bundle:
        for name, data in members:
            info = ZipInfo(name)
            info.comment = b"x" * min(padding, 65535)
            padding -= len(info.comment)
            bundle.writestr(info, data)
    assert padding == 0
    if raw_size is not None:
        assert output.tell() == raw_size
    return output.getvalue(), dict(target="prusa", format="ini", schema_version=1,
                                   manifest_sha256=sha256(raw).hexdigest())


@pytest.mark.parametrize("limit,error", [
    ("count", "entry count"), ("file", "filename or size"), ("total", "archive size"),
    ("manifest", "manifest size"), ("wire", "invalid export negotiation"),
])
@pytest.mark.parametrize("over", [0, 1])
def test_exact_limits(endpoints, limit, error, over):
    _, provider, _, read = endpoints
    files = [("one.ini", b"x")]
    options = {}
    if limit == "count":
        files = [(f"{index}.ini", b"x") for index in range(5000 + over)]
    elif limit == "file":
        files = [("one.ini", b"x" * ((4 << 20) + over))]
    elif limit == "total":
        files = [(f"{index}.ini", b"x" * (4 << 20)) for index in range(8)]
        if over:
            files.append(("more.ini", b"x"))
    elif limit == "manifest":
        options["manifest_size"] = (2 << 20) + over
    else:
        files = [(f"{index}.ini", b"x" * (1 << 19)) for index in range(64)]
        options.update(manifest_size=2 << 20, raw_size=(36 << 20) + over)
    if limit in ("count", "file", "total"):
        target = provider.ExportTarget("prusa", "ini", 1, lambda *_: dict(files))
        if over:
            with pytest.raises(ValueError, match="collection|payload|size limit"):
                provider._encode(target, dict(files))
        else:
            assert provider._encode(target, dict(files))[1] == dict(files)
    data, negotiation = _archive(files, **options)
    if over:
        with pytest.raises(ValueError, match=error):
            read(data, **negotiation)
    else:
        assert read(data, **negotiation) == dict(files)


@pytest.mark.parametrize("fields", [{"version": 2}, {"target": "superslicer"},
                                    {"format": "json"}, {"schema_version": 2}, {"files": []}])
def test_incompatible_fields(endpoints, fields):
    data, options = _archive([("one.ini", b"x")], fields=fields)
    with pytest.raises(ValueError, match="incompatible export manifest"):
        endpoints[-1](data, **options)


@pytest.mark.parametrize("record,error", [({"size": 2}, "size mismatch"),
                                          ({"sha256": "0" * 64}, "file integrity mismatch"),
                                          ({"name": "two.ini"}, "unlisted")])
def test_record_refusal(endpoints, record, error):
    data, options = _archive([("one.ini", b"x")], record=record)
    with pytest.raises(ValueError, match=error):
        endpoints[-1](data, **options)


def test_digest_build_and_collisions(endpoints):
    read = endpoints[-1]
    data, options = _archive([("one.ini", b"x")], fields={"lineage": dict(version=1, build_id="20261205-123456")})
    with pytest.raises(ValueError, match="build lineage"):
        read(data, expected_build="20261205-123457", **options)
    options["manifest_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="manifest integrity mismatch"):
        read(data, **options)
    for name in ("ONE.ini", "EXPORT.JSON"):
        data, options = _archive([("one.ini", b"x"), (name, b"y")])
        with pytest.raises(ValueError, match="invalid export entry"):
            read(data, **options)


@pytest.mark.parametrize("over", [0, 1])
def test_provider_manifest_read_limit(endpoints, tmp_path, over):
    _, provider, registry, read = _generate(endpoints, tmp_path, "prusa")
    path = tmp_path / "exports" / "prusa" / "EXPORT.json"
    raw = path.read_bytes().ljust((2 << 20) + over, b" ")
    path.write_bytes(raw)
    if over:
        assert provider.available(tmp_path, registry) == []
        with pytest.raises(provider.ProfileError) as failure:
            provider.archive(tmp_path, "prusa", registry)
        assert (failure.value.status, failure.value.code) == (404, "not_found")
    else:
        data = provider.archive(tmp_path, "prusa", registry)
        assert read(data, target="prusa", format="ini", schema_version=1,
                    manifest_sha256=sha256(raw).hexdigest()) == {
                        "Spoolwarden 7 PETG.ini": endpoints[0].example("prusa").payload}


def test_interrupted_manifest_write_then_retry(endpoints, tmp_path, monkeypatch):
    _, provider, _, _ = endpoints
    target = provider.ExportTarget("prusa", "ini", 1, lambda *_: {"one.ini": b"new"})
    registry = provider.build_registry((target,))
    original = Path.write_bytes
    folder = tmp_path / "exports" / "prusa"

    def interrupt(path, data):
        if path == folder / "EXPORT.json":
            assert (folder / "one.ini").read_bytes() == b"new"
            original(path, data[:4])
            raise OSError("interrupted manifest")
        return original(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_bytes", interrupt)
        assert provider.generate_all(tmp_path, [], [], registry) == ["prusa: export unavailable (OSError)"]
    assert not folder.exists()
    assert provider.available(tmp_path, registry) == []
    assert provider.generate_all(tmp_path, [], [], registry) == []
    before = provider.archive(tmp_path, "prusa", registry)
    assert provider.generate_all(tmp_path, [], [], registry) == ["prusa: export unavailable (FileExistsError)"]
    assert provider.archive(tmp_path, "prusa", registry) == before
