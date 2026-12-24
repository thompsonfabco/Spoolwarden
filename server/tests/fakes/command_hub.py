"""The running Hub as `spoolwarden import spools` reaches it, in the test's own process.

Responsibility: the product's app on a real socket, and the command line's own client of it, pairing included. It does
not stand in for the Hub: the app and the API client are the product's.

How to extend in 2 steps:
1. Give `create_app` what the test's Hub needs more of.
2. Use the client it yields wherever the command takes `api`."""
from contextlib import contextmanager

from fakes import serving

from spoolwarden import config, pairing
from spoolwarden.api import create_app
from spoolwarden.web import slots


@contextmanager
def command_hub(sm, folder):
    """The command line's API client of a Hub whose inventory is `sm`; `folder`: where its pairing token is kept."""
    etc = config.paths().etc
    if not (etc / "cert.pem").exists():      # pairing needs the Hub's certificate
        etc.mkdir(parents=True, exist_ok=True)
        pairing.make_cert("fkhost", [], etc)
    running = serving.start(create_app(sm=sm), proxy_headers=False, access_log=False)
    try:
        yield slots.KitApi(running.url, token_file=folder / "cli-token", device=slots.CLI_DEVICE)
    finally:
        running.stop()
