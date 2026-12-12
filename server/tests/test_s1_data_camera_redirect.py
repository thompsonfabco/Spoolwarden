"""A Klipper webcam stream URL that redirects is not followed (RTA-X0103): the Hub only reads the address it was given."""
import time

import pytest
from fakes import serving
from starlette.applications import Starlette
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from spoolwarden.bridge import camera, registry


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    for name in ("state",):
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))


def test_a_redirecting_stream_url_is_not_followed():
    hits: list[str] = []                                  # the paths the second server was asked for

    async def inner(request):
        hits.append(request.url.path)
        return Response(b"--frame\r\n\r\n" + b"\xff\xd8" + b"x" * 20 + b"\xff\xd9", media_type="image/jpeg")

    async def outer(request):
        return RedirectResponse(f"{target.url}/inner".replace("127.0.0.1", "localhost"), status_code=302)   # another host name

    target = serving.start(Starlette(routes=[Route("/inner", inner)]))
    front = serving.start(Starlette(routes=[Route("/webcam/", outer)]))
    p = registry.Printer("k1", family="klipper", host="127.0.0.1", configured=True)
    src = camera.HttpMjpegSource(p, None, f"{front.url}/webcam/")
    src.start()
    try:
        time.sleep(1.0)
        assert hits == [] and src.frame()[1] is None
    finally:
        src.stop()
        front.stop(5)
        target.stop(5)


def test_a_redirect_to_the_same_host_is_followed():
    async def inner(request):
        return Response(b"--frame\r\n\r\n" + b"\xff\xd8" + b"x" * 20 + b"\xff\xd9", media_type="image/jpeg")

    async def outer(request):
        return RedirectResponse("/inner", status_code=301)       # a trailing-slash style hop on the printer's own host

    front = serving.start(Starlette(routes=[Route("/webcam/", outer), Route("/inner", inner)]))
    p = registry.Printer("k1", family="klipper", host="127.0.0.1", configured=True)
    src = camera.HttpMjpegSource(p, None, f"{front.url}/webcam/")
    src.start()
    try:
        deadline = time.monotonic() + 5
        while src.frame()[1] is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert src.frame()[1] is not None
    finally:
        src.stop()
        front.stop(5)
