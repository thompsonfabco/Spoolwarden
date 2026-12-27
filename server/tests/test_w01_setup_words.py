"""Small installer and wording mends that need no database."""
from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import datastore_mode as dm, modules, pairing, report
from spoolwarden.apply import executor
from spoolwarden.enterprise.store import cluster, conversion_preflight, conversion_recovery
from spoolwarden.enterprise.store.restore import situation

ROOT = Path(__file__).resolve().parents[2]  # the repository


def test_the_report_lists_versions_in_number_order(monkeypatch):
    devices = [{"version": "0.10.0"}, {"version": "0.9.0"}]  # two clients of one kind
    monkeypatch.setattr(pairing, "devices", lambda: devices)
    monkeypatch.setattr(pairing, "device_type", lambda d: "pc")
    assert report._devices_section() == ["pc: 2 (versions: 0.9.0, 0.10.0)"]
