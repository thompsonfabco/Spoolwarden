"""Test harness only (DB-01-T02 plan 4.9): point `spoolwarden.datastore_mode.record_path()` at the temporary HOME
record of the parent test, in a child Python process.

The product has no override for the record's path; this module is loaded only by the test-only `sitecustomize.py`
beside it (children that get this folder on PYTHONPATH) or, for a named `python -I` launch line, imported by that
line itself. It replaces the function once `spoolwarden.datastore_mode` is imported, and does nothing when the parent
set no record (the variable below is missing)."""
import os
import sys

ENV = "SPOOLWARDEN_TEST_DATASTORE_RECORD"   # the parent's temporary record path; absent = do nothing
TARGET = "spoolwarden.datastore_mode"       # the module whose record_path() is replaced


def _patch(module):
    from pathlib import Path
    path = Path(os.environ[ENV])
    module.record_path = lambda: path


class _Finder:
    """Wraps the loader of TARGET so the replacement happens right after the module body ran."""

    def find_spec(self, name, path=None, target=None):
        if name != TARGET:
            return None
        import importlib.util
        sys.meta_path.remove(self)                  # once: the real finders find the module, this one steps aside
        spec = importlib.util.find_spec(name)
        if spec is None or spec.loader is None:
            return spec
        run = spec.loader.exec_module

        def exec_module(module):
            run(module)
            _patch(module)
        spec.loader.exec_module = exec_module
        return spec


def install():
    """Replace record_path() in this process (now, or when the module is first imported)."""
    if not os.environ.get(ENV):
        return
    if TARGET in sys.modules:
        _patch(sys.modules[TARGET])
    elif not any(isinstance(f, _Finder) for f in sys.meta_path):
        sys.meta_path.insert(0, _Finder())
