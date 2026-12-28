"""The Hub says it started once per start, and a webhook address its own network block refuses is named."""
import asyncio
import ipaddress
from pathlib import Path
import socket
import subprocess
import threading
import time

import pytest
import uvicorn

from spoolwarden import __main__ as hub_main, config, event_sink, hostlayout, webhooks

UNIT_FILE = Path(__file__).resolve().parents[2] / "install" / "systemd" / hostlayout.HUB_UNIT  # the Hub's unit
UNIT = hostlayout.HUB_UNIT.removesuffix(".service")  # the unit as the warning names it


def _start(monkeypatch, emit, started=True):
    """The Hub server's start-up, its port bound or not; `emit` stands for the event writer."""
    async def bound(server, sockets=None):
        server.started = started

    monkeypatch.setattr(uvicorn.Server, "startup", bound)
    monkeypatch.setattr(hub_main.hub_jobs, "start", lambda: None)
    monkeypatch.setattr(hub_main.database_ask, "started", lambda: None)
    monkeypatch.setattr(event_sink, "emit_stored", emit)
    server = hub_main._Server(uvicorn.Config(lambda scope, receive, send: None), lambda: None)
    asyncio.run(server.startup())
    for thread in threading.enumerate():
        if thread.name == "hub-started":
            thread.join(5)


def test_a_start_says_once_that_the_hub_started(monkeypatch):
    sent = []
    _start(monkeypatch, lambda *a, **k: sent.append(a))
    assert sent == [("hub.started", "hub", {"version": hub_main.__version__})]


@pytest.mark.parametrize("started, short", [(False, False), (True, True)], ids=["port in use", "database away"])
def test_no_event_from_a_start_that_does_not_stand(monkeypatch, started, short):
    sent = []
    if short:                       # this process is ended and started again once the settings read
        monkeypatch.setattr(config, "START_SHORT", threading.Event())
        config.START_SHORT.set()
    _start(monkeypatch, lambda *a, **k: sent.append(a), started)
    assert sent == []


def test_a_start_neither_waits_for_the_event_nor_fails_with_it(monkeypatch):
    release, entered = threading.Event(), threading.Event()

    def slow(*_a, **_k):
        entered.set()
        release.wait(20)
        raise RuntimeError("receiver away")

    async def bound(server, sockets=None):
        server.started = True

    monkeypatch.setattr(uvicorn.Server, "startup", bound)
    monkeypatch.setattr(hub_main.hub_jobs, "start", lambda: None)
    monkeypatch.setattr(hub_main.database_ask, "started", lambda: None)
    monkeypatch.setattr(event_sink, "emit_stored", slow)
    server = hub_main._Server(uvicorn.Config(lambda scope, receive, send: None), lambda: None)
    asyncio.run(server.startup())
    assert entered.wait(5) and not release.is_set()
    release.set()


def _resolve(monkeypatch, address):
    def lookup(host, port, *a, **k):
        if address is None:
            raise socket.gaierror("no such name")
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 0, "", (address, port or 0))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)


def _unit(monkeypatch, allowed):
    """What `systemctl show` says the Hub's unit allows."""
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "0")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=allowed + "\n"))


CLOSED = "127.0.0.0/8 ::1/128 10.0.0.0/8 192.168.0.0/16"  # as systemd shows the packaged unit's list
ADD = {"url": "https://hooks.example.test/delivery", "kinds": ["backup.finished"]}  # the webhook the tests save


def test_a_public_address_is_named_when_saved_and_in_the_list(monkeypatch):
    _resolve(monkeypatch, "93.184.216.34")
    _unit(monkeypatch, CLOSED)
    saved = webhooks.configure(dict(ADD))
    assert saved["signing_key"] and saved.get("blocked") == UNIT, saved
    assert webhooks.view().get("blocked") == {saved["id"]: UNIT}


def test_an_opened_unit_gives_no_warning(monkeypatch):
    _resolve(monkeypatch, "93.184.216.34")
    _unit(monkeypatch, "0.0.0.0/0 ::/0")
    assert "blocked" not in webhooks.configure(dict(ADD))
    assert "blocked" not in webhooks.view()


def test_a_name_that_no_longer_resolves_gives_no_claim(monkeypatch):
    _resolve(monkeypatch, "93.184.216.34")
    _unit(monkeypatch, CLOSED)
    webhooks.configure(dict(ADD))
    _resolve(monkeypatch, None)
    assert "blocked" not in webhooks.view()


def test_a_private_address_gives_no_warning(monkeypatch):
    _resolve(monkeypatch, "192.168.1.9")
    _unit(monkeypatch, CLOSED)
    saved = webhooks.configure({**ADD, "private_ip": "192.168.1.9"})
    assert "blocked" not in saved, saved


def test_every_network_of_the_hubs_unit_counts_as_reachable():
    lines = [line.partition("=")[2].split() for line in UNIT_FILE.read_text(encoding="utf-8").splitlines()
             if line.startswith("IPAddressAllow=")]
    for text in (entry for line in lines for entry in line if entry != "localhost"):
        assert webhooks._reaches(ipaddress.ip_network(text)[1]), text


def test_the_list_waits_two_seconds_at_most_for_names_that_do_not_answer(monkeypatch):
    _resolve(monkeypatch, "93.184.216.34")
    _unit(monkeypatch, CLOSED)
    for name in ("one", "two", "three"):
        webhooks.configure({**ADD, "url": f"https://{name}.example.test/h"})
    release = threading.Event()

    def silent(*_a, **_k):                  # a name server that never answers
        release.wait(30)
        raise socket.gaierror("no answer")

    monkeypatch.setattr(socket, "getaddrinfo", silent)
    began = time.monotonic()
    listed = webhooks.view()
    took = time.monotonic() - began
    release.set()
    assert len(listed["rules"]) == 3 and "blocked" not in listed, listed
    assert took < 3, f"the list took {took:.1f} s"
