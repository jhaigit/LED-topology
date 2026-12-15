"""TCP and UDP transport for LTP protocol."""

import asyncio
import inspect
import logging
import socket
from abc import ABC, abstractmethod
from typing import Any, Awaitable, Callable, Union

import numpy as np

from libltp.addr import (
    address_family,
    create_dual_stack_tcp_socket,
    create_dual_stack_udp_socket,
    dual_stack_bind_address,
    format_address_port,
    normalize_ipv6,
)
from libltp.protocol import DataPacket, Message, ProtocolError
from libltp.types import ColorFormat, Encoding, ErrorCode, MAX_CHUNK_PIXELS, MAX_PACKET_SIZE

logger = logging.getLogger(__name__)


# TCP keep-alive for a control connection that a subscription lives on. Once
# the stream runs, nothing more is said on that connection, so a peer that
# restarts or loses power without closing it - a microcontroller does both -
# would never be noticed: the subscriber would wait for frames for ever.
# With keep-alive the kernel asks after KEEPALIVE_IDLE_S of silence. A peer
# that has restarted answers that it knows no such connection (within about
# KEEPALIVE_IDLE_S); one that is gone is given up after KEEPALIVE_PROBES
# unanswered probes KEEPALIVE_INTERVAL_S apart (5 + 3 x 2 = 11 s in all).
KEEPALIVE_IDLE_S = 5
KEEPALIVE_INTERVAL_S = 2
KEEPALIVE_PROBES = 3


def enable_keepalive(sock: socket.socket) -> None:
    """Have the kernel notice a peer that has gone without closing the connection.

    The three timings are Linux's and macOS's socket options; where one is
    missing the system's own timing stands, which is hours, and is logged.
    """
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    # macOS calls the idle time TCP_KEEPALIVE.
    idle_option = getattr(socket, "TCP_KEEPIDLE", getattr(socket, "TCP_KEEPALIVE", None))
    timings = [
        (idle_option, KEEPALIVE_IDLE_S),
        (getattr(socket, "TCP_KEEPINTVL", None), KEEPALIVE_INTERVAL_S),
        (getattr(socket, "TCP_KEEPCNT", None), KEEPALIVE_PROBES),
    ]
    for option, value in timings:
        if option is None:
            logger.warning("TCP keep-alive timing cannot be set here: the system's default applies")
            return
        sock.setsockopt(socket.IPPROTO_TCP, option, value)


# Type aliases for callbacks
# MessageHandler can be sync or async
MessageHandler = Callable[[Message], Union[Message, None, Awaitable[Message | None]]]
DataHandler = Callable[[DataPacket], None]


class ControlConnection:
    """A single TCP control channel connection."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        handler: MessageHandler | None = None,
    ):
        self.reader = reader
        self.writer = writer
        self.handler = handler
        self._closed = False
        self._peer: tuple | None = None

        # Handlers may take (message) or (message, connection) — the latter
        # lets device-auth guards learn the peer for data-plane binding.
        self._handler_wants_conn = False
        if handler is not None:
            try:
                params = inspect.signature(handler).parameters
                self._handler_wants_conn = len(params) >= 2
            except (TypeError, ValueError):
                pass

        # Get peer info
        try:
            self._peer = writer.get_extra_info("peername")
        except Exception:
            pass

    @property
    def peer_ip(self) -> str | None:
        """Peer IP address without port (None if unknown)."""
        return self._peer[0] if self._peer else None

    @property
    def peer(self) -> str:
        """Get peer address string."""
        if self._peer:
            return format_address_port(self._peer[0], self._peer[1])
        return "unknown"

    @property
    def is_closed(self) -> bool:
        return self._closed

    async def send(self, message: Message) -> None:
        """Send a message."""
        if self._closed:
            raise ConnectionError("Connection closed")

        data = message.to_bytes()
        self.writer.write(data)
        await self.writer.drain()
        logger.debug(f"Sent to {self.peer}: {message.type.value}")

    async def receive(self) -> Message | None:
        """Receive a single message."""
        if self._closed:
            return None

        try:
            line = await self.reader.readline()
            if not line:
                return None
            return Message.from_bytes(line)
        except Exception as e:
            logger.error(f"Error receiving from {self.peer}: {e}")
            return None

    async def handle_messages(self) -> None:
        """Handle incoming messages until connection closes."""
        logger.info(f"Handling messages from {self.peer}")

        try:
            while not self._closed:
                message = await self.receive()
                if message is None:
                    break

                logger.debug(f"Received from {self.peer}: {message.type.value}")

                if self.handler:
                    try:
                        # Support both sync and async handlers
                        if self._handler_wants_conn:
                            result = self.handler(message, self)
                        else:
                            result = self.handler(message)
                        if asyncio.iscoroutine(result):
                            response = await result
                        else:
                            response = result
                        if response:
                            await self.send(response)
                    except Exception as e:
                        logger.error(f"Handler error: {e}")
                        # Send error response
                        error_msg = Message(
                            message.type,
                            message.seq,
                            status="error",
                            error=str(e),
                        )
                        await self.send(error_msg)

        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Connection error with {self.peer}: {e}")
        finally:
            await self.close()

    async def close(self) -> None:
        """Close the connection."""
        if self._closed:
            return

        self._closed = True
        try:
            self.writer.close()
            await self.writer.wait_closed()
        except Exception:
            pass
        logger.info(f"Connection closed: {self.peer}")


class ControlServer:
    """TCP server for control channel connections."""

    def __init__(
        self,
        host: str | None = None,
        port: int = 0,
        handler: MessageHandler | None = None,
    ):
        self.host = host if host is not None else dual_stack_bind_address()
        self.port = port
        self.handler = handler

        self._server: asyncio.Server | None = None
        self._connections: list[ControlConnection] = []
        self._on_connect: Callable[[ControlConnection], None] | None = None
        self._on_disconnect: Callable[[ControlConnection], None] | None = None

    @property
    def actual_port(self) -> int:
        """Get the actual bound port."""
        if self._server and self._server.sockets:
            return self._server.sockets[0].getsockname()[1]
        return self.port

    @property
    def connections(self) -> list[ControlConnection]:
        """Get active connections."""
        return [c for c in self._connections if not c.is_closed]

    def on_connect(self, callback: Callable[[ControlConnection], None]) -> None:
        """Set callback for new connections."""
        self._on_connect = callback

    def on_disconnect(self, callback: Callable[[ControlConnection], None]) -> None:
        """Set callback for disconnections."""
        self._on_disconnect = callback

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Handle a new client connection."""
        conn = ControlConnection(reader, writer, self.handler)
        self._connections.append(conn)

        if self._on_connect:
            self._on_connect(conn)

        await conn.handle_messages()

        # Connection may already be removed by stop()
        if conn in self._connections:
            self._connections.remove(conn)
            if self._on_disconnect:
                self._on_disconnect(conn)

    async def start(self) -> None:
        """Start the server."""
        sock = create_dual_stack_tcp_socket(self.host, self.port)
        self._server = await asyncio.start_server(self._handle_client, sock=sock)
        logger.info(
            f"Control server listening on {format_address_port(self.host, self.actual_port)}"
        )

    async def stop(self) -> None:
        """Stop the server."""
        # Close all connections FIRST to unblock handlers waiting on readline().
        # Iterate over a copy: each closed handler removes itself from the
        # list, which made a loop over the list itself skip every second
        # connection; wait_closed() below (Python 3.12+) then waited for that
        # client to hang up (30 s restarting the radar source, 2026-12-09).
        for conn in list(self._connections):
            await conn.close()
        self._connections.clear()

        # Now stop accepting new connections and wait for cleanup
        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

        logger.info("Control server stopped")

    async def broadcast(self, message: Message) -> None:
        """Send a message to all connected clients."""
        for conn in self.connections:
            try:
                await conn.send(message)
            except Exception as e:
                logger.warning(f"Broadcast to {conn.peer} failed: {e}")


class ControlClient:
    """TCP client for control channel connections."""

    def __init__(
        self,
        host: str,
        port: int,
        handler: MessageHandler | None = None,
        keepalive: bool = False,
    ):
        """keepalive: for a connection that is held open and mostly silent,
        such as the one a subscription lives on. is_connected then turns
        False within seconds of the peer restarting or vanishing; without it,
        only when the peer closes the connection or something is sent."""
        self.host = host
        self.port = port
        self.handler = handler
        self.keepalive = keepalive

        self._connection: ControlConnection | None = None
        self._seq = 0
        self._pending: dict[int, asyncio.Future[Message]] = {}
        self._reader_task: asyncio.Task | None = None

    @property
    def is_connected(self) -> bool:
        return self._connection is not None and not self._connection.is_closed

    @property
    def peer_ip(self) -> str | None:
        """Address of the server this client is connected to."""
        return self._connection.peer_ip if self.is_connected and self._connection else None

    def _next_seq(self) -> int:
        """Get next sequence number."""
        self._seq += 1
        return self._seq

    async def connect(self, timeout: float = 5.0) -> None:
        """Connect to the server.

        A timeout bounds the TCP handshake: a host that advertises but
        blackholes the port (firewall, dead Wi-Fi) would otherwise hang here
        for the full kernel SYN-retry period (~2 minutes), and any caller
        holding a lock across connect() would stall for that whole time.
        """
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), timeout=timeout
        )
        if self.keepalive:
            enable_keepalive(writer.get_extra_info("socket"))
        self._connection = ControlConnection(reader, writer, self._handle_response)
        logger.info(f"Connected to {self.host}:{self.port}")

        # Start message handler. Keep a reference: a bare create_task() may be
        # garbage-collected mid-stream per the asyncio docs.
        self._reader_task = asyncio.create_task(self._connection.handle_messages())

    def _handle_response(self, message: Message) -> None:
        """Handle incoming response messages."""
        if message.seq is not None and message.seq in self._pending:
            future = self._pending.pop(message.seq)
            future.set_result(message)
        else:
            logger.debug(
                f"Unsolicited/unmatched message: type={message.type.value} seq={message.seq} "
                f"pending_seqs={list(self._pending.keys())}"
            )
            if self.handler:
                self.handler(message)

    async def request(self, message: Message, timeout: float = 5.0) -> Message:
        """Send a request and wait for response."""
        if not self.is_connected:
            raise ConnectionError("Not connected")

        # Set sequence number
        message.seq = self._next_seq()

        # Create future for response
        future: asyncio.Future[Message] = asyncio.Future()
        self._pending[message.seq] = future

        try:
            await self._connection.send(message)
            return await asyncio.wait_for(future, timeout)
        except asyncio.TimeoutError:
            self._pending.pop(message.seq, None)
            raise
        except Exception:
            self._pending.pop(message.seq, None)
            raise

    async def send(self, message: Message) -> None:
        """Send a message without waiting for response."""
        if not self.is_connected:
            raise ConnectionError("Not connected")
        await self._connection.send(message)

    async def close(self) -> None:
        """Close the connection."""
        if self._connection:
            await self._connection.close()
            self._connection = None


class DataSender:
    """UDP sender for pixel data."""

    def __init__(self, host: str, port: int):
        self.host = host
        self.port = port

        self._transport: asyncio.DatagramTransport | None = None
        self._protocol: asyncio.DatagramProtocol | None = None
        self._sequence = 0

    async def start(self) -> None:
        """Start the sender."""
        loop = asyncio.get_event_loop()

        class Protocol(asyncio.DatagramProtocol):
            pass

        target_host = normalize_ipv6(self.host)
        self._transport, self._protocol = await loop.create_datagram_endpoint(
            Protocol, remote_addr=(target_host, self.port)
        )
        logger.info(f"Data sender targeting {format_address_port(target_host, self.port)}")

    async def stop(self) -> None:
        """Stop the sender."""
        if self._transport:
            self._transport.close()
            self._transport = None
            self._protocol = None

    def send_bytes(self, data: bytes) -> None:
        """Send a pre-encoded packet as a single UDP datagram.

        Used by senders (e.g. scalar sources) that build their own packet
        bytes rather than pixel arrays.
        """
        if not self._transport:
            raise RuntimeError("Sender not started")
        self._transport.sendto(data)

    def send(
        self,
        pixels: np.ndarray,
        color_format: ColorFormat = ColorFormat.RGB,
        encoding: Encoding = Encoding.RAW,
    ) -> None:
        """Send pixel data, chunking large frames to avoid IP fragmentation.

        Frames with more than MAX_CHUNK_PIXELS pixels are split into
        multiple UDP packets.  Each chunk carries a chunk_index in the
        packet header's reserved byte (0 for the first chunk, 1, 2, …).
        The receiver multiplies chunk_index * MAX_CHUNK_PIXELS to get the
        pixel offset for placement.

        Converts RGB input to grayscale or mono_packed as needed.
        """
        if not self._transport:
            raise RuntimeError("Sender not started")

        self._sequence = (self._sequence + 1) & 0xFFFFFFFF

        # Compute pixel_count from input (always RGB at entry)
        pixel_count = pixels.shape[0] if pixels.ndim > 1 else len(pixels) // 3

        # Convert RGB to grayscale if needed
        if color_format == ColorFormat.GRAYSCALE and pixels.ndim == 2 and pixels.shape[1] == 3:
            luma = (
                pixels[:, 0].astype(np.uint16) * 77
                + pixels[:, 1].astype(np.uint16) * 150
                + pixels[:, 2].astype(np.uint16) * 29
            ) >> 8
            pixels = luma.astype(np.uint8)
        # Convert RGB to mono packed if needed
        elif color_format == ColorFormat.MONO_PACKED and pixels.ndim == 2 and pixels.shape[1] == 3:
            luma = (
                pixels[:, 0].astype(np.uint16) * 77
                + pixels[:, 1].astype(np.uint16) * 150
                + pixels[:, 2].astype(np.uint16) * 29
            ) >> 8
            pixels = np.packbits((luma >= 128).astype(np.uint8), bitorder="big")

        if color_format == ColorFormat.MONO_PACKED:
            # MONO_PACKED data is tiny (e.g. 360 bytes for 2880 pixels).
            # Chunking packed bit arrays by pixel offset is not supported;
            # the entire frame always fits in one UDP packet.
            assert (
                len(pixels) <= MAX_PACKET_SIZE
            ), f"MONO_PACKED frame too large: {len(pixels)} bytes"
            packet = DataPacket(
                sequence=self._sequence,
                color_format=color_format,
                pixel_data=pixels,
                encoding=encoding,
                chunk_index=0,
                pixel_count_override=pixel_count,
            )
            self._transport.sendto(packet.to_bytes())
        elif pixel_count <= MAX_CHUNK_PIXELS:
            # Single packet — fast path
            packet = DataPacket(
                sequence=self._sequence,
                color_format=color_format,
                pixel_data=pixels,
                encoding=encoding,
                chunk_index=0,
            )
            self._transport.sendto(packet.to_bytes())
        else:
            # Chunk into multiple MTU-safe packets
            chunk_idx = 0
            for offset in range(0, pixel_count, MAX_CHUNK_PIXELS):
                end = min(offset + MAX_CHUNK_PIXELS, pixel_count)
                chunk = pixels[offset:end]
                packet = DataPacket(
                    sequence=self._sequence,
                    color_format=color_format,
                    pixel_data=chunk,
                    encoding=encoding,
                    chunk_index=chunk_idx,
                )
                self._transport.sendto(packet.to_bytes())
                chunk_idx += 1


class DataReceiver:
    """UDP receiver for pixel data."""

    def __init__(self, host: str | None = None, port: int = 0):
        self.host = host if host is not None else dual_stack_bind_address()
        self.port = port
        self.handler: DataHandler | None = None
        # When set (device-auth data-plane binding, proposal §2.6), only
        # datagrams from these source IPs are processed; all others are
        # dropped. None = accept from anyone (Level 0 behavior).
        self.allowed_sources: set[str] | None = None
        self._drop_logged: set[str] = set()

        self._transport: asyncio.DatagramTransport | None = None
        self._protocol: "DataReceiverProtocol | None" = None

    def bind_source(self, ip: str | None) -> None:
        """Restrict accepted datagrams to one source IP (None clears)."""
        if ip is None:
            self.allowed_sources = None
        else:
            self.allowed_sources = {ip, normalize_ipv6(ip)}
        self._drop_logged.clear()

    @property
    def actual_port(self) -> int:
        """Get the actual bound port."""
        if self._transport:
            return self._transport.get_extra_info("sockname")[1]
        return self.port

    async def start(self) -> None:
        """Start the receiver."""
        loop = asyncio.get_event_loop()

        receiver = self

        class DataReceiverProtocol(asyncio.DatagramProtocol):
            def datagram_received(self, data: bytes, addr: tuple) -> None:
                allowed = receiver.allowed_sources
                if allowed is not None:
                    src = addr[0]
                    # Dual-stack sockets report IPv4 peers as ::ffff:a.b.c.d
                    if src.startswith("::ffff:"):
                        src = src[7:]
                    if src not in allowed and addr[0] not in allowed:
                        if src not in receiver._drop_logged:
                            receiver._drop_logged.add(src)
                            logger.warning(
                                f"Dropping pixel data from unbound source {src} "
                                "(stream is bound to its owner)"
                            )
                        return
                try:
                    packet = DataPacket.from_bytes(data)
                    if receiver.handler:
                        receiver.handler(packet)
                except ProtocolError as e:
                    logger.warning(
                        f"Invalid packet from {format_address_port(addr[0], addr[1])}: {e}"
                    )
                except Exception as e:
                    logger.error(
                        f"Error processing packet from {format_address_port(addr[0], addr[1])}: {e}"
                    )

        sock = create_dual_stack_udp_socket(self.host, self.port)
        self._transport, self._protocol = await loop.create_datagram_endpoint(
            DataReceiverProtocol,
            sock=sock,
        )
        logger.info(
            f"Data receiver listening on {format_address_port(self.host, self.actual_port)}"
        )

    async def stop(self) -> None:
        """Stop the receiver."""
        if self._transport:
            self._transport.close()
            self._transport = None
            self._protocol = None


class StreamManager:
    """Manages active data streams."""

    def __init__(self) -> None:
        self._streams: dict[str, dict[str, Any]] = {}
        self._next_id = 0

    def create_stream(
        self,
        sender: DataSender | None = None,
        receiver: DataReceiver | None = None,
        color_format: ColorFormat = ColorFormat.RGB,
        encoding: Encoding = Encoding.RAW,
    ) -> str:
        """Create a new stream and return its ID."""
        self._next_id += 1
        stream_id = f"stream-{self._next_id:04d}"

        self._streams[stream_id] = {
            "id": stream_id,
            "sender": sender,
            "receiver": receiver,
            "color_format": color_format,
            "encoding": encoding,
            "active": False,
            "frames_sent": 0,
            "frames_received": 0,
        }

        logger.info(f"Created stream {stream_id}")
        return stream_id

    def get_stream(self, stream_id: str) -> dict[str, Any] | None:
        """Get stream info by ID."""
        return self._streams.get(stream_id)

    def start_stream(self, stream_id: str) -> None:
        """Mark a stream as active."""
        if stream_id in self._streams:
            self._streams[stream_id]["active"] = True
            logger.info(f"Started stream {stream_id}")

    def stop_stream(self, stream_id: str) -> None:
        """Mark a stream as inactive."""
        if stream_id in self._streams:
            self._streams[stream_id]["active"] = False
            logger.info(f"Stopped stream {stream_id}")

    def delete_stream(self, stream_id: str) -> None:
        """Delete a stream."""
        if stream_id in self._streams:
            del self._streams[stream_id]
            logger.info(f"Deleted stream {stream_id}")

    def is_active(self, stream_id: str) -> bool:
        """Check if a stream is active."""
        stream = self._streams.get(stream_id)
        return stream is not None and stream["active"]

    def record_frame_sent(self, stream_id: str) -> None:
        """Record a frame was sent."""
        if stream_id in self._streams:
            self._streams[stream_id]["frames_sent"] += 1

    def record_frame_received(self, stream_id: str) -> None:
        """Record a frame was received."""
        if stream_id in self._streams:
            self._streams[stream_id]["frames_received"] += 1

    @property
    def active_streams(self) -> list[str]:
        """Get list of active stream IDs."""
        return [sid for sid, s in self._streams.items() if s["active"]]
