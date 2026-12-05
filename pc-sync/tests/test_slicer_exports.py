"""Explicit archive negotiation rejects mismatches and unsafe filenames."""
import hashlib
import io
import json
import zipfile

import pytest
from fksync.slicer_exports import read_archive


def archive(name="PLA.ini", data=b"temperature = 205\n", target="prusa", version=1):
    manifest = json.dumps({"version": version, "target": target, "format": "ini", "schema_version": 1,
                           "files": [{"name": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}]}).encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("EXPORT.json", manifest)
        z.writestr(name, data)
    return buf.getvalue(), hashlib.sha256(manifest).hexdigest()


def read(data, digest):
    return read_archive(data, target="prusa", format="ini", schema_version=1, manifest_sha256=digest)


def test_read_export():
    data, digest = archive()
    assert read(data, digest) == {"PLA.ini": b"temperature = 205\n"}


@pytest.mark.parametrize("kw", [{"name": "../x.ini"}, {"name": "CON.ini"}, {"target": "other"}, {"version": 2}])
def test_reject_invalid(kw):
    with pytest.raises(ValueError):
        read(*archive(**kw))


def test_digest_mismatch():
    data, _ = archive()
    with pytest.raises(ValueError):
        read(data, "0" * 64)
