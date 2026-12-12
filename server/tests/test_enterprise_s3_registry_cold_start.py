"""Server wave 3, auth group: a lookup that races the first load of the built-in sign-in providers waits for them
(RTA-X0241)."""
from __future__ import annotations

import threading

import pytest

from spoolwarden.enterprise.auth import providers, registry


@pytest.fixture
def cold_registry():
    registry.reset_for_tests(mark_loaded=False)
    yield
    registry.reset_for_tests(mark_loaded=False)
    registry.ensure_builtins_loaded()


def test_x0241_a_second_thread_sees_every_built_in_provider(monkeypatch, cold_registry):
    loading = threading.Event()   # set once the first thread is inside the built-in registration
    release = threading.Event()   # holds the first thread there until the second thread has looked
    real = providers.register_builtins

    def slow_register():
        loading.set()
        release.wait(5)
        return real()

    monkeypatch.setattr(providers, "register_builtins", slow_register)
    first = threading.Thread(target=registry.ensure_builtins_loaded)
    first.start()
    assert loading.wait(5)
    seen = []   # the provider ids the racing thread got
    second = threading.Thread(target=lambda: seen.extend(p.id for p in registry.all_providers()))
    second.start()
    second.join(0.3)
    release.set()
    first.join(5)
    second.join(5)
    assert sorted(seen) == sorted(p.id for p in providers.BUILTIN_PROVIDERS)


def test_x0241_registering_the_built_ins_never_waits_for_the_load(monkeypatch, cold_registry):
    """The providers module registers them when it is imported; an import in another thread while the first load
    runs must not wait for that load (it would hold the import lock the load needs)."""
    loading = threading.Event()   # set once the first thread is inside the built-in registration
    release = threading.Event()   # holds the first thread there
    real = providers.register_builtins
    monkeypatch.setattr(providers, "register_builtins", lambda: (loading.set(), release.wait(5), real())[-1])
    first = threading.Thread(target=registry.ensure_builtins_loaded)
    first.start()
    assert loading.wait(5)
    other = threading.Thread(target=real)
    other.start()
    other.join(2)
    stuck = other.is_alive()
    release.set()
    first.join(5)
    other.join(5)
    assert not stuck


def test_x0241_the_loading_thread_itself_does_not_wait_for_itself(cold_registry):
    registry.ensure_builtins_loaded()
    assert {p.id for p in providers.BUILTIN_PROVIDERS} <= {p.id for p in registry.all_providers()}
