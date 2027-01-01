"""Compare a synthetic export with both real endpoints. No installation or selection.

Only the two named v1 fixtures have a positive oracle. Negative observations are
distinct from a successful fresh read after recovery. Never infer equivalence
from two matching failures or from two implementations agreeing with each other.
"""
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
import json
from zipfile import ZipFile


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _require(condition, field):
    if not condition:
        raise ValueError(f"export fixture diverged: {field}")


@dataclass(frozen=True)
class Example:
    target: str  # negotiated native slicer
    build: str  # synthetic build stamp
    name: str  # single generated preset
    payload: bytes  # exact INI including final newline

    def manifest(self):
        sources = {"filament_type": "inventory.material", "filament_colour": "inventory.color_hex",
                   "filament_diameter": "inventory.diameter", "temperature": "inventory.settings_extruder_temp"}
        trace = dict(inventory_id=7, fields=sources, parent="not_applicable", catalog_revision="not_applicable")
        item = dict(name=self.name, size=len(self.payload), sha256=sha256(self.payload).hexdigest(), lineage=trace)
        return _json(dict(version=1, target=self.target, format="ini", schema_version=1,
                          lineage=dict(version=1, build_id=self.build), files=[item]))

    def discovery(self):
        return dict(version=1, target=self.target, format="ini", schema_version=1, files=1,
                    manifest_sha256=sha256(self.manifest()).hexdigest())


def example(target, version=1):
    """Independent expected bytes for the public inventory example."""
    _require(type(version) is int and version == 1, "fixture version")
    _require(target in ("prusa", "superslicer"), "target")
    return Example(target, "20261205-123456", "Spoolwarden 7 PETG.ini",
                   b"filament_type = PETG\nfilament_colour = #C0FFEE\nfilament_diameter = 1.75\ntemperature = 235\n")


def compare(target, discovery, archive, read_archive):
    """Check one real or substitute delivery against v1 and the supplied reader."""
    expected = example(target)
    _require(type(discovery) is list and len(discovery) == 1 and type(discovery[0]) is dict
             and _json(discovery) == _json([expected.discovery()]), "discovery")
    _require(type(archive) is bytes and 0 < len(archive) <= 36 << 20, "archive size")
    with ZipFile(BytesIO(archive)) as bundle:
        _require(bundle.namelist() == ["EXPORT.json", expected.name], "member order or count")
        for info, value in zip(bundle.infolist(), (expected.manifest(), expected.payload), strict=True):
            _require(info.orig_filename == info.filename and info.file_size == len(value)
                     and bundle.read(info) == value, "member contents")
    digest = discovery[0]["manifest_sha256"]
    result = read_archive(archive, target=target, format="ini", schema_version=1,
                          manifest_sha256=digest, expected_build=expected.build)
    _require(isinstance(result, dict) and list(result) == [expected.name]
             and type(result[expected.name]) is bytes and result[expected.name] == expected.payload, "payload")
    _require(result.digests == {expected.name: sha256(expected.payload).hexdigest()}, "member digest")
    lineage = dict(version=1, build_id=expected.build, target=target, manifest_sha256=digest)
    _require(_json(result.lineage) == _json(lineage), "lineage")
    return result


def compare_recovery(target, provider, registry, folder, read_archive):
    """Exercise the real publication boundary within a caller-owned fresh build."""
    expected = example(target)
    directory = folder / "exports" / target
    preset = directory / expected.name
    original = provider.archive(folder, target, registry)
    compare(target, provider.available(folder, registry), original, read_archive)
    _require(not preset.is_symlink() and preset.resolve(strict=True) == preset
             and preset.stat().st_nlink == 1, "unsafe fixture")
    # Keep the known good file untouched while simulating interrupted replacement.
    saved = directory / "previous"
    _require(not saved.exists() and not saved.is_symlink(), "existing recovery copy")
    preset.rename(saved)
    try:
        with preset.open("xb") as stream:
            stream.write(b"!" * len(expected.payload))
        _require(provider.available(folder, registry) == [], "damaged export visible")
        try:
            provider.archive(folder, target, registry)
        except provider.ProfileError as exc:
            _require((exc.status, exc.code) == (404, "not_found"), "refusal")
        else:
            raise ValueError("damaged export served")
    finally:
        saved.replace(preset)
    recovered = provider.archive(folder, target, registry)
    _require(recovered == original, "recovered archive")
    compare(target, provider.available(folder, registry), recovered, read_archive)


def _check_reader(target, discovery, archive, reader, role):
    """An exact refusal must be followed by a complete independent good read."""
    expected = example(target)
    options = dict(target=target, format="ini", schema_version=1, expected_build=expected.build,
                   manifest_sha256=expected.discovery()["manifest_sha256"])
    good = [compare(target, discovery, archive, reader)]
    for field, invalid, message in (
        ("manifest_sha256", "0" * 64, "export manifest integrity mismatch"),
        ("expected_build", "20261205-123457", "invalid export build lineage"),
    ):
        label = f"{role} {field}"
        try:
            reader(archive, **(options | {field: invalid}))
        except ValueError as exc:
            _require(type(exc) is ValueError and exc.args == (message,), f"{label} wrong refusal")
        else:
            raise ValueError(f"{label} accepted mismatch")

        recovered = compare(target, discovery, archive, reader)
        for previous in good:
            _require(recovered is not previous and recovered.digests is not previous.digests
                     and recovered.lineage is not previous.lineage, f"{label} reused mutable result")
        good.append(recovered)


def compare_substitute(target, provider, registry, folder, read_archive, discovery, archive, reader):
    """Compare reader behavior on one supplied delivery, without qualifying its producer."""
    reference = provider.archive(folder, target, registry)
    _check_reader(target, provider.available(folder, registry), reference, read_archive, "reference")
    _require(archive == reference, "archive bytes")
    _check_reader(target, discovery, archive, reader, "candidate")
