"""Test harness only (DB-01-T02 plan 4.9): Python runs this at start-up in a child process whose PYTHONPATH holds
this folder (the conftest puts it there). It installs the record hook, then runs the environment's own
sitecustomize, if there is one, so nothing that one does is lost."""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))  # this folder, left out when looking for the next sitecustomize


def _chain():
    import importlib.machinery
    import importlib.util
    rest = [p for p in sys.path if os.path.abspath(p or os.curdir) != _HERE]
    spec = importlib.machinery.PathFinder.find_spec("sitecustomize", rest)
    if spec is None or spec.loader is None:
        return
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)


sys.path.insert(0, _HERE)
try:
    import spoolwarden_record_hook
    spoolwarden_record_hook.install()
finally:
    sys.path.remove(_HERE)
_chain()
