"""The controller's HTTP(S) server: Werkzeug's threaded server, made robust to
clients that connect and then stall.

Werkzeug wraps the *listening* socket in TLS, so every handshake runs inside
``accept()`` on the one serving thread. A client that opens a connection and
does not finish its handshake — a phone's speculative preconnect, a radio
going to sleep, a plain-HTTP request to the HTTPS port — blocks every other
client until it gives up (measured on block, 2026-12-06: one idle TCP
connection held the whole web UI for 10-15 s; Android reported resets).

Here the listening socket stays plain; each accepted connection is handed to
its worker thread first, and the handshake runs there with a timeout. A
stalled client then holds only its own thread. A connection whose first byte
is not a TLS record is answered with a redirect to the https:// URL, so a
phone that typed ``host:port`` (Chrome sends that over http) lands on the UI
instead of seeing a reset.
"""

from __future__ import annotations

import logging
import re
import socket
import ssl
from typing import Any

from werkzeug.serving import ThreadedWSGIServer, load_ssl_context

logger = logging.getLogger(__name__)

# A client has this long to send its first byte and finish the TLS handshake.
# Generous for a phone on weak Wi-Fi; short enough that abandoned sockets
# don't pile up threads.
HANDSHAKE_TIMEOUT_S = 10.0
# Once connected, a connection idle this long is closed (keep-alive sockets
# a phone abandoned when its screen went off). Werkzeug treats the timeout as
# a dropped connection.
IDLE_TIMEOUT_S = 120.0
# First byte of a TLS record carrying a handshake message (ClientHello).
TLS_HANDSHAKE_RECORD = 0x16
# Upper bound on a plain-HTTP request head we read to build the redirect.
MAX_PLAIN_HEAD = 8192
_HOST_RE = re.compile(r"^[A-Za-z0-9.\-:\[\]]{1,255}$")


class ControllerWSGIServer(ThreadedWSGIServer):
    """ThreadedWSGIServer with the TLS handshake moved into the worker thread."""

    def __init__(
        self,
        host: str,
        port: int,
        app: Any,
        ssl_context: Any = None,
        handshake_timeout: float = HANDSHAKE_TIMEOUT_S,
        idle_timeout: float = IDLE_TIMEOUT_S,
    ) -> None:
        # Build the plain server, then attach the context ourselves: Werkzeug
        # reads ``self.ssl_context`` only to decide the URL scheme and how to
        # report SSL errors, so setting it without wrapping the listening
        # socket keeps every request seen as https.
        super().__init__(host, port, app, ssl_context=None)
        if isinstance(ssl_context, tuple):
            ssl_context = load_ssl_context(*ssl_context)
        self.ssl_context: ssl.SSLContext | None = ssl_context
        self.handshake_timeout = handshake_timeout
        self.idle_timeout = idle_timeout

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        # Runs in the worker thread (ThreadingMixIn.process_request).
        if self.ssl_context is None:
            request.settimeout(self.idle_timeout)
            super().process_request_thread(request, client_address)
            return
        try:
            request.settimeout(self.handshake_timeout)
            first = request.recv(1, socket.MSG_PEEK)
            if not first:
                self.shutdown_request(request)
                return
            if first[0] != TLS_HANDSHAKE_RECORD:
                self._redirect_plain_http(request)
                self.shutdown_request(request)
                return
            tls = self.ssl_context.wrap_socket(request, server_side=True)
        except (OSError, ValueError) as e:  # ssl.SSLError and timeouts are OSError
            logger.debug(f"TLS handshake with {client_address[0]} failed: {e}")
            self.shutdown_request(request)
            return
        tls.settimeout(self.idle_timeout)
        super().process_request_thread(tls, client_address)

    def _redirect_plain_http(self, request: socket.socket) -> None:
        """Answer an http:// request on the TLS port with a redirect to https://."""
        head = b""
        while b"\r\n\r\n" not in head and len(head) < MAX_PLAIN_HEAD:
            chunk = request.recv(MAX_PLAIN_HEAD - len(head))
            if not chunk:
                break
            head += chunk
        lines = head.split(b"\r\n")
        parts = lines[0].split(b" ") if lines else []
        if len(parts) < 2 or not parts[1].startswith(b"/"):
            return
        path = parts[1].decode("latin-1")
        host = ""
        for line in lines[1:]:
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"host":
                host = value.strip().decode("latin-1")
                break
        if not _HOST_RE.match(host) or any(c in path for c in "\r\n "):
            return
        location = f"https://{host}{path}"
        body = f'Use HTTPS: <a href="{location}">{location}</a>\n'.encode()
        request.sendall(
            b"HTTP/1.1 301 Moved Permanently\r\n"
            + f"Location: {location}\r\n".encode("latin-1")
            + b"Content-Type: text/html\r\nConnection: close\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
