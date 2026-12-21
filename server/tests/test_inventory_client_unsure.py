"""A write that reached the service and got no answer may be stored: the inventory client marks it `unsure`."""
import socket
import threading

import pytest

from spoolwarden.inventory_client import InventoryClient, InventoryError


def _read_request(conn) -> None:
    """Take the whole request off the connection, so that closing it does not look like a failed send."""
    got = b""
    while b"\r\n\r\n" not in got:
        got += conn.recv(65536) or b"\r\n\r\n"
    head, _, body = got.partition(b"\r\n\r\n")
    length = next((int(line.split(b":")[1]) for line in head.lower().split(b"\r\n")
                   if line.startswith(b"content-length:")), 0)
    while len(body) < length:
        body += conn.recv(65536) or bytes(length)


@pytest.mark.parametrize("method, unsure", [("POST", True), ("PATCH", True), ("PUT", True), ("DELETE", True), ("GET", False)])
def test_a_request_that_gets_no_answer_is_unsure_only_for_a_write(method, unsure):
    with socket.create_server(("127.0.0.1", 0)) as door:
        door.settimeout(10)

        def serve():
            conn, _ = door.accept()
            with conn:
                conn.settimeout(5)
                _read_request(conn)

        server = threading.Thread(target=serve, daemon=True)
        server.start()
        client = InventoryClient(f"http://127.0.0.1:{door.getsockname()[1]}")
        with pytest.raises(InventoryError) as raised:
            client._request(method, "/x", None if method in ("GET", "DELETE") else {"a": 1})
        server.join(10)
    assert raised.value.unsure is unsure and raised.value.unsent is False
