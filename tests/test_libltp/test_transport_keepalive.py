"""A control client asked to keep its connection alive notices a peer that
has gone, without anything being sent.

Why it exists: see tests/test_controller/test_route_source_restart.py. What is
checked here is the part below the route: that the kernel is asked to probe a
silent connection with the timings in libltp.transport, that it then does, and
that a connection the kernel reports dead shows as not connected.

Not checked: a peer that answers nothing at all (powered off). Taking a
machine off the network needs privileges a test does not have; that the
kernel gives such a connection up after the probes it was told to send is
taken on trust.
"""

import asyncio
import socket
import struct
import sys

import pytest

from libltp import ControlClient
from libltp.transport import KEEPALIVE_IDLE_S, KEEPALIVE_INTERVAL_S, KEEPALIVE_PROBES

HOST = "127.0.0.1"

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"),
                                reason="reads Linux's socket options and TCP_INFO")

# struct tcp_info (linux/tcp.h): eight bytes of flags, then 32-bit counters, of
# which the thirteenth is tcpi_last_ack_recv, ms since the peer last
# acknowledged anything.
TCP_INFO_FLAG_BYTES = 8
TCP_INFO_LAST_ACK_RECV_INDEX = 12


class Peer:
    """A server that accepts connections, says nothing, and can reset them."""

    async def __aenter__(self):
        self.writers = []
        self._server = await asyncio.start_server(self._serve, HOST, 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self._server.close()
        self.reset()

    async def _serve(self, reader, writer):
        self.writers.append(writer)

    def reset(self):
        for writer in self.writers:
            writer.transport.abort()
        self.writers.clear()


def socket_of(client):
    return client._connection.writer.get_extra_info("socket")


def ms_since_last_ack(sock):
    info = sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_INFO, 104)
    offset = TCP_INFO_FLAG_BYTES + 4 * TCP_INFO_LAST_ACK_RECV_INDEX
    return struct.unpack_from("I", info, offset)[0]


@linux_only
async def test_keepalive_is_set_with_the_timings_meant():
    async with Peer() as peer:
        client = ControlClient(HOST, peer.port, keepalive=True)
        await client.connect()
        try:
            sock = socket_of(client)
            assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) == 1
            assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE) == KEEPALIVE_IDLE_S
            assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL) == KEEPALIVE_INTERVAL_S
            assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT) == KEEPALIVE_PROBES
        finally:
            await client.close()


@linux_only
async def test_it_is_not_set_unless_asked_for():
    """Short-lived and pooled connections are as they were."""
    async with Peer() as peer:
        client = ControlClient(HOST, peer.port)
        await client.connect()
        try:
            assert socket_of(client).getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) == 0
        finally:
            await client.close()


@linux_only
@pytest.mark.parametrize("keepalive", [True, False], ids=["kept alive", "not kept alive"])
async def test_a_silent_connection_is_probed(keepalive):
    """After more silence than KEEPALIVE_IDLE_S the peer has been asked, and
    has answered: its last acknowledgement is recent. Without keep-alive the
    last one is as old as the connection."""
    silence_s = KEEPALIVE_IDLE_S + KEEPALIVE_INTERVAL_S
    async with Peer() as peer:
        client = ControlClient(HOST, peer.port, keepalive=keepalive)
        await client.connect()
        try:
            await asyncio.sleep(silence_s)
            last_ack_ms = ms_since_last_ack(socket_of(client))
            # A probe went out at KEEPALIVE_IDLE_S; the next is due only at the
            # end of the wait.
            probed = last_ack_ms < (silence_s - KEEPALIVE_IDLE_S) * 1000 + 500
            assert probed == keepalive, f"last acknowledgement {last_ack_ms} ms ago"
            assert client.is_connected
        finally:
            await client.close()


async def test_a_connection_the_peer_resets_shows_as_not_connected():
    """What a restarted device does to a keep-alive probe."""
    async with Peer() as peer:
        client = ControlClient(HOST, peer.port, keepalive=True)
        await client.connect()
        try:
            while not peer.writers:
                await asyncio.sleep(0.01)
            assert client.is_connected
            peer.reset()
            async with asyncio.timeout(2.0):
                while client.is_connected:
                    await asyncio.sleep(0.01)
        finally:
            await client.close()
