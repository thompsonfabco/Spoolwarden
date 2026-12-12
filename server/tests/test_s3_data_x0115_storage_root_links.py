"""X0115 (storage root writer): as root, storage.xml is written through descriptors. A link at storage.xml is refused
and a link planted at a temporary name is never followed: the writer takes another name, as the non-root writer does
(test_storage's link test pins that for the non-root path)."""
import os

import pytest

from spoolwarden import storage
from spoolwarden.storage import StorageError
from test_storage import etc, full_list, state  # noqa: F401  (fixtures and the sample list)

pytestmark = pytest.mark.skipif(os.name == "nt" or not hasattr(os, "fchown"),   # the root writer is POSIX only
                                reason="POSIX root writer")


@pytest.fixture()
def as_root(monkeypatch):
    """Root as the command line runs it; owners recorded, not changed."""
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "fchown", lambda fd, uid, gid: None)
    assert storage._root_safe()


def test_as_root_a_link_at_storage_xml_is_refused(etc, state, as_root):
    state.mkdir(parents=True)
    victim = etc.parent / "victim.txt"
    victim.write_text("keep", encoding="utf-8")
    (state / "storage.xml").symlink_to(victim)
    with pytest.raises(StorageError) as e:
        storage.save(full_list())
    assert "symbolic link" in str(e.value) and victim.read_text(encoding="utf-8") == "keep"


def test_as_root_a_link_at_the_temp_name_is_passed_over(etc, state, as_root, monkeypatch):
    state.mkdir(parents=True)
    victim = etc.parent / "victim.txt"
    victim.write_text("keep", encoding="utf-8")
    (state / "storage.xml.planted.tmp").symlink_to(victim)
    names_ = iter(["storage.xml.planted.tmp"])
    real = storage._tmp_name
    monkeypatch.setattr(storage, "_tmp_name", lambda f: f.with_name(n) if (n := next(names_, None)) else real(f))
    storage.save(full_list())
    assert victim.read_text(encoding="utf-8") == "keep" and (state / "storage.xml.planted.tmp").is_symlink()
    assert not (state / "storage.xml").is_symlink() and storage.load().locations
