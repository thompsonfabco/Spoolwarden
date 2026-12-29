"""T03-1: the storage port of the native inventory. The service works the same through the built-in SQLite provider and
through a separate adapter, and the domain code asks the store for no SQL."""
from __future__ import annotations

from contextlib import contextmanager
import shutil
import sqlite3

import pytest
from starlette.testclient import TestClient

from spoolwarden import datastore_mode as dm, inventory_meta, native_inventory_service as nis
from spoolwarden.inventory import repository
from spoolwarden.inventory.sqlite_repository import SqliteStoreProvider
from spoolwarden.inventory_database import NativeInventory, create_empty

# one script over the routes of the service: reads, writes, refusals, lists, metadata
SCRIPT = (
    ("post", "vendor", {"name": "Workshop"}),
    ("post", "filament", {"name": "PLA Black", "vendor_id": 1, "density": 1.24, "diameter": 1.75, "weight": 1000}),
    ("post", "spool", {"filament_id": 1, "location": "Shelf A", "extra": {"nfc_id": "\"04AABBCC\""}}),
    ("post", "spool", {"filament_id": 1, "location": "shelf b"}),
    ("put", "spool/1/use", {"use_weight": 12.5}),
    ("put", "spool/1/use", {"use_length": 100}),
    ("patch", "spool/2", {"archived": True}),
    ("get", "spool", None),
    ("get", "spool?allow_archived=true&sort=id:desc&limit=1", None),
    ("get", "spool?sort=name:asc,remaining_weight:desc", None),
    ("get", "spool/1", None),
    ("get", "spool/99", None),
    ("get", "filament/1", None),
    ("delete", "vendor/1", None),
    ("post", "spool", {"filament_id": 99}),
    ("get", "field/spool", None),
    ("post", "field/spool/shade", {"field_type": "text", "name": "Shade"}),
    ("post", "field/spool/shade", {"field_type": "integer"}),
    ("get", "setting/currency", None),
    ("post", "setting/currency", {"value": "USD"}),
    ("get", "info", None),
    ("get", "export/spools", None),
    ("get", "health", None),
)


@pytest.fixture(params=[dm.HOME, dm.LEGACY_SPLIT])
def mode(request, tmp_path, monkeypatch):
    """A mode record in which the files are the authority."""
    path = tmp_path / "authority" / dm.RECORD_NAME
    path.parent.mkdir()
    path.write_bytes(dm.render(dm.Record(mode=request.param)))
    monkeypatch.setattr(dm, "record_path", lambda: path)
    dm.forget_cache()
    yield request.param
    dm.forget_cache()


class Recorder:
    """A repository that passes every call on and notes its name."""

    def __init__(self, inner, calls: list):
        self._inner, self._calls = inner, calls     # the repository behind, and where the names go

    def __getattr__(self, name):
        found = getattr(self._inner, name)

        def call(*args, **kwargs):
            self._calls.append(name)
            return found(*args, **kwargs)
        return call


class Adapter:
    """A provider that is not the built-in one: it wraps the SQLite provider and records what the service asks."""

    unavailable = SqliteStoreProvider.unavailable    # errors that mean the store cannot be used
    rejected = SqliteStoreProvider.rejected          # errors that mean a record was refused

    def __init__(self, database):
        self.inner = SqliteStoreProvider(database, database.with_name(inventory_meta.PATH.name))  # the real store
        self.calls: list[str] = []                   # names of the calls, in order

    @contextmanager
    def open(self):
        self.calls.append("open")
        with self.inner.open() as repo:
            yield Recorder(repo, self.calls)

    @contextmanager
    def open_read_only(self):
        self.calls.append("open_read_only")
        with self.inner.open_read_only() as repo:
            yield Recorder(repo, self.calls)

    def probe(self):
        self.calls.append("probe")
        self.inner.probe()

    def meta_exists(self):
        return self.inner.meta_exists()

    @contextmanager
    def open_meta(self, *, write):
        self.calls.append("open_meta")
        with self.inner.open_meta(write=write) as repo:
            yield Recorder(repo, self.calls)


def _store(folder):
    folder.mkdir()
    path = folder / "inventory.db"
    create_empty(path)
    inventory_meta.create(folder / inventory_meta.PATH.name)
    return path


def _without_times(value):
    if isinstance(value, dict):
        return {k: _without_times(v) for k, v in value.items() if k not in ("registered", "first_used", "last_used")}
    if isinstance(value, list):
        return [_without_times(v) for v in value]
    return value


def _replay(app, base):
    answers = []
    with TestClient(app, base_url="http://localhost") as client:
        for method, path, body in SCRIPT:
            answer = client.request(method.upper(), base + path, json=body)
            if path.startswith("export/"):      # CSV carries the times in its columns
                payload = len(answer.text.splitlines())
            else:
                payload = _without_times(answer.json()) if answer.content else None
            answers.append((method, path, answer.status_code, payload, answer.headers.get("x-total-count")))
    return answers


@pytest.fixture
def opens(monkeypatch):
    """The SQLite files opened, as (folder-less file name and mode)."""
    seen: list[str] = []
    real = sqlite3.connect

    def connect(target, *args, **kwargs):
        seen.append(str(target).rsplit("/", 1)[-1].rsplit("\\", 1)[-1])
        return real(target, *args, **kwargs)
    monkeypatch.setattr(sqlite3, "connect", connect)
    return seen


@pytest.mark.datastore_record      # the `mode` fixture writes a record of its own
def test_a_separate_adapter_answers_as_the_built_in_provider_does(tmp_path, inventory_api, opens, mode):
    built_in = _store(tmp_path / "a")
    shutil.copytree(tmp_path / "a", tmp_path / "b")
    other = tmp_path / "b" / "inventory.db"
    opens.clear()
    first = _replay(nis.create_app(built_in), inventory_api)
    first_opens = list(opens)
    opens.clear()
    adapter = Adapter(other)
    second = _replay(nis.create_app(other, provider=adapter), inventory_api)
    assert second == first
    assert opens == first_opens     # the same files, the same modes, in the same order
    assert {"open", "open_meta", "insert", "update", "select", "count", "write", "snapshot",
            "check_readable", "add_field", "put_setting"} <= set(adapter.calls)
    assert [status for _, _, status, _, _ in first].count(200) >= 15    # the script did work, not only refusals


def test_the_adapter_is_the_only_way_to_the_records(tmp_path, inventory_api):
    path = _store(tmp_path / "a")

    class Down(Adapter):
        @contextmanager
        def open(self):
            raise sqlite3.OperationalError("gone")
            yield

    with TestClient(nis.create_app(path, provider=Down(path)), base_url="http://localhost") as client:
        answer = client.get(inventory_api + "spool")
    assert (answer.status_code, answer.json()) == (503, {"message": "inventory database unavailable"})


def test_a_refused_record_is_422_and_a_failed_write_leaves_nothing(tmp_path, inventory_api):
    path = _store(tmp_path / "a")

    class Refusing(Adapter):
        @contextmanager
        def open(self):
            with super().open() as repo:
                real = repo._inner.insert

                def insert(kind, values):
                    real(kind, values)
                    raise sqlite3.IntegrityError("refused")
                repo._inner.insert = insert
                yield repo

    with TestClient(nis.create_app(path, provider=Refusing(path)), base_url="http://localhost") as client:
        assert client.post(inventory_api + "vendor", json={"name": "Workshop"}).status_code == 422
    with TestClient(nis.create_app(path), base_url="http://localhost") as client:
        assert client.get(inventory_api + "vendor").json() == []


def test_the_sqlite_classes_satisfy_the_port(tmp_path):
    path = _store(tmp_path / "a")
    provider = SqliteStoreProvider(path, path.with_name(inventory_meta.PATH.name))
    with provider.open() as repo:
        assert isinstance(repo, repository.InventoryRepository)
    with provider.open_meta(write=False) as meta:
        assert isinstance(meta, repository.MetaRepository)
    with provider.open_read_only() as repo, pytest.raises(sqlite3.OperationalError):
        NativeInventory(repo).create_vendor({"name": "Workshop"})


def test_a_list_asks_the_store_with_names_and_values_not_with_sql(tmp_path):
    path = _store(tmp_path / "a")
    asked = []
    with SqliteStoreProvider(path, path).open() as repo:
        real = repo.select

        def select(kind, selection, **page):
            asked.append(selection)
            return real(kind, selection, **page)
        repo.select = select
        inventory = NativeInventory(repo)
        inventory.page("spool", filters={"location": '"Shelf A",b,', "filament.id": "1,2"}, sort="filament.name:desc")
        inventory.page("spool", allow_archived=True, sort="name")
    order, match = repository.SortKey, repository.Match
    assert asked[0] == repository.Selection(
        matches=(match("filament.id", (("number", 1), ("number", 2))),
                 match("location", (("equals", "Shelf A"), ("contains", "b"), ("empty", None)))),
        order=(order("filament.name", descending=True, empty_last=True),), active_only=True)
    assert asked[1] == repository.Selection(order=(order("filament.name", nocase=True),))
