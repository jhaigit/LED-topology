"""ControlServer.stop() must close every connection, however many.

stop() closed connections in a loop over the list each handler removes
itself from, so every second one was skipped; asyncio's wait_closed()
(Python 3.12+) then waited for that client to hang up. On 3pi
(2026-12-09) `systemctl restart ltp-radar-source` took 30 s that way,
until the controller gave up on its side.
"""

import asyncio
import time

import pytest

from libltp.transport import ControlServer


@pytest.mark.parametrize("clients", [1, 2, 3, 5])
async def test_stop_closes_every_connection_promptly(clients):
    server = ControlServer(host="127.0.0.1")
    await server.start()
    port = server.actual_port
    # Clients that never hang up, as a controller's keep-alive does not.
    conns = [await asyncio.open_connection("127.0.0.1", port) for _ in range(clients)]
    for _ in range(100):
        if len(server.connections) == clients:
            break
        await asyncio.sleep(0.01)
    assert len(server.connections) == clients

    t0 = time.monotonic()
    await asyncio.wait_for(server.stop(), 5.0)
    assert time.monotonic() - t0 < 2.0

    # Every client sees its connection closed by the server.
    for reader, writer in conns:
        assert await asyncio.wait_for(reader.read(), 2.0) == b""
        writer.close()
