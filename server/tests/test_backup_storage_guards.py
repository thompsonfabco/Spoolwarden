"""Native storage authority at actual member access and nightly cleanup on refusal."""
import os

import pytest

from spoolwarden import backup, backup_io as bio, datastore_mode, nofollow, safe_fs, storage
from spoolwarden.backup import archive
from test_backup import kit  # noqa: F401
from test_backup_storage_pair import XML, _capture, _create_list


@pytest.mark.skipif(os.name == "nt", reason="Windows uses fixed HOME without seal decisions")
@pytest.mark.parametrize("plain", [False, True])
@pytest.mark.parametrize("nightly", [False, True])
@pytest.mark.parametrize("after_open", [False, True])
def test_seal_at_storage_access(kit, monkeypatch, plain, nightly, after_open):
    _create_list()
    path = storage._file()
    original = path.read_bytes()
    prior = backup.create()
    keep = prior.read_bytes()
    seal = datastore_mode.seal_path(path)
    calls = []
    real_excluded = archive._excluded
    real_open = bio.plain_open_file if plain else nofollow.open_node

    def excluded(root, rel):
        if f"{root}/{rel}" == XML and not after_open:
            seal.write_text("before")
        return real_excluded(root, rel)

    def opening(name, *args, **kwargs):
        result = real_open(name, *args, **kwargs)
        if name == (path if plain else path.name):
            calls.append("opened")
            if after_open:
                seal.write_text("after")
        return result

    def stream(self, root, rel, *args, **kwargs):
        if f"{root}/{rel}" == XML:
            pytest.fail("sealed storage.xml reached the archive writer")
        return real_file(self, root, rel, *args, **kwargs)

    writer = archive._TarWriter if nightly else archive._Writer
    real_file = writer.file
    monkeypatch.setattr(writer, "file", stream)
    monkeypatch.setattr(archive, "_excluded", excluded)
    if plain:
        monkeypatch.setattr(safe_fs, "supported", lambda: False)
        monkeypatch.setattr(bio, "plain_open_file", opening)
    else:
        assert safe_fs.supported()
        monkeypatch.setattr(nofollow, "open_node", opening)
    with pytest.raises(datastore_mode.DatastoreRefused) as refused:
        _capture(kit, nightly)
    assert refused.value.reason == "sealed_source" and refused.value.detail.startswith("I08:")
    assert calls == (["opened"] if after_open else [])
    assert seal.exists() and path.read_bytes() == original
    assert prior.read_bytes() == keep and list(prior.parent.iterdir()) == [prior]
    assert not (kit / "today.tar.gz").exists()


@pytest.mark.parametrize("close_error", [False, True])
def test_nightly_closes_before_sink_on_refusal(kit, monkeypatch, close_error):
    real_writer = bio.tar_writer
    observed = []
    failure = backup.BackupError("capture refused")

    def writer(fh):
        tf = real_writer(fh)
        gzip = tf.fileobj
        close = tf.close

        def closing():
            close()
            observed.append((fh.closed, tf.closed, gzip.closed))
            if close_error:
                raise OSError("secondary close failure")

        monkeypatch.setattr(tf, "close", closing)
        return tf

    def refuse(*args):
        raise failure

    monkeypatch.setattr(bio, "tar_writer", writer)
    monkeypatch.setattr(archive, "_capture_inventory_and_state", refuse)
    with pytest.raises(backup.BackupError) as refused:
        _capture(kit, True)
    assert refused.value is failure
    assert observed == [(False, True, True)]
    assert not (kit / "today.tar.gz").exists()
