"""A test file outside the rootdir, named beside one inside it, keeps its fixtures to itself.

With server/pyproject.toml as the configuration, pytest gives a file such as tests/test_update_migration.py an empty
node id, and every fixture in it then counts for all tests: its `hub` replaced the one of the server's tests."""
import os

import pytest


@pytest.hookimpl
def pytest_collectstart(collector):
    if isinstance(collector, pytest.Module) and not collector.nodeid:
        # pytest has no public way to set this; the fixtures are registered under it when the module is collected
        collector._nodeid = os.path.relpath(collector.path, collector.config.rootpath).replace(os.sep, "/")
