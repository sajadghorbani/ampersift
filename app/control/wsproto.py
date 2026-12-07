"""A small WebSocket (RFC 6455) implementation for the control API - the handshake, frames, fragmentation, ping / pong and close - on plain
(or TLS-wrapped) sockets, with no dependency. Both ends use it: ``accept`` for a server, ``connect`` for the client (which masks its frames).

Only what the control API needs: text and binary messages, no extensions, no sub-protocols. A message larger than ``max_size`` closes the
connection (code 1009); a frame that breaks the protocol closes it with 1002.
"""
from __future__ import annotations

import base64
import hashlib
import os
import socket
import ssl
import struct
import threading
from typing import Dict, Optional, Tuple
from urllib.parse import urlsplit

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OP_CONT, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA
MAX_HEADER = 16 * 1024
DEFAULT_MAX_MESSAGE = 16 * 1024 * 1024


class WsError(Exception):
    """A protocol violation or a failed handshake; ``code`` is the close code to answer with."""

    def __init__(self, message: str, code: int = 1002) -> None:
        super().__init__(message)
        self.code = code


class Closed(Exception):
    """The connection ended (the peer closed it or the socket failed)."""

    def __init__(self, code: int = 1006, reason: str = "") -> None:
        super().__init__(f"connection closed ({code}{': ' + reason if reason else ''})")
        self.code, self.reason = code, reason


def accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + GUID).encode("ascii")).digest()).decode("ascii")


def _unmask(data: bytes, mask: bytes) -> bytes:
    n = len(data)
    if not n:
        return data
    key = (mask * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(key, "big")).to_bytes(n, "big")


def read_exact(sock, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        try:
            chunk = sock.recv(min(n - len(buf), 1 << 20))
        except (OSError, ssl.SSLError) as exc:
            raise Closed(1006, str(exc)) from None
        if not chunk:
            raise Closed(1006, "the peer ended the connection")
        buf += chunk
    return bytes(buf)


def read_http_head(sock) -> Tuple[str, Dict[str, str]]:
    """The request line (or status line) and the headers (names in lower case) of an HTTP message head."""
    data = bytearray()
    while b"\r\n\r\n" not in data:
        if len(data) > MAX_HEADER:
            raise WsError("the HTTP header is too long", 431)
        try:
            chunk = sock.recv(4096)
        except (OSError, ssl.SSLError) as exc:
            raise Closed(1006, str(exc)) from None
        if not chunk:
            raise Closed(1006, "the peer ended the connection")
        data += chunk
    head = bytes(data).split(b"\r\n\r\n", 1)[0].decode("latin-1")
    lines = head.split("\r\n")
    headers: Dict[str, str] = {}
    for line in lines[1:]:
        name, _sep, value = line.partition(":")
        if _sep:
            headers[name.strip().lower()] = value.strip()
    return lines[0], headers


def write_frame(sock, opcode: int, payload: bytes = b"", mask: bool = False, fin: bool = True) -> None:
    head = bytearray([(0x80 if fin else 0) | opcode])
    n = len(payload)
    flag = 0x80 if mask else 0
    if n < 126:
        head.append(flag | n)
    elif n < 1 << 16:
        head += bytes([flag | 126]) + struct.pack("!H", n)
    else:
        head += bytes([flag | 127]) + struct.pack("!Q", n)
    if mask:
        key = os.urandom(4)
        head += key
        payload = _unmask(payload, key)
    try:
        sock.sendall(bytes(head) + payload)
    except (OSError, ssl.SSLError) as exc:
        raise Closed(1006, str(exc)) from None


def read_frame(sock, max_size: int) -> Tuple[bool, int, bytes, bool]:
    """``(fin, opcode, payload, masked)`` of the next frame."""
    b1, b2 = read_exact(sock, 2)
    if b1 & 0x70:
        raise WsError("a frame uses an extension this endpoint did not agree to")
    fin, opcode, masked, n = bool(b1 & 0x80), b1 & 0x0F, bool(b2 & 0x80), b2 & 0x7F
    if n == 126:
        (n,) = struct.unpack("!H", read_exact(sock, 2))
    elif n == 127:
        (n,) = struct.unpack("!Q", read_exact(sock, 8))
    if opcode >= 8 and (n > 125 or not fin):
        raise WsError("a control frame is too long or fragmented")
    if n > max_size:
        raise WsError(f"a message larger than {max_size} bytes", 1009)
    mask = read_exact(sock, 4) if masked else b""
    payload = read_exact(sock, n) if n else b""
    return fin, opcode, (_unmask(payload, mask) if masked else payload), masked


class WebSocket:
    """One end of an open connection: ``recv()`` the next message (text as ``str``, binary as ``bytes``; ping, pong and close are handled here),
    ``send()`` one (thread safe), ``close()``."""

    def __init__(self, sock, is_client: bool, max_size: int = DEFAULT_MAX_MESSAGE) -> None:
        self.sock, self.is_client, self.max_size = sock, is_client, max_size
        self._send_lock = threading.Lock()
        self.closed = False
        self.close_code, self.close_reason = 1006, ""

    def send(self, data) -> None:
        if self.closed:
            raise Closed(self.close_code, self.close_reason)
        text = isinstance(data, str)
        with self._send_lock:
            write_frame(self.sock, OP_TEXT if text else OP_BINARY, data.encode("utf-8") if text else bytes(data), mask=self.is_client)

    def _control(self, opcode: int, payload: bytes) -> None:
        with self._send_lock:
            write_frame(self.sock, opcode, payload, mask=self.is_client)

    def recv(self):
        """The next message; ``Closed`` when the connection ends (a close frame is answered first), ``WsError`` for a broken peer."""
        parts, kind = [], None
        size = 0
        while True:
            try:
                fin, opcode, payload, masked = read_frame(self.sock, self.max_size)
            except WsError as exc:
                self._fail(exc.code, str(exc))
                raise
            if masked == self.is_client:
                exc = WsError("a frame is masked the wrong way (clients mask, servers do not)")
                self._fail(exc.code, str(exc))
                raise exc
            if opcode == OP_PING:
                try:
                    self._control(OP_PONG, payload)
                except Closed:
                    pass
                continue
            if opcode == OP_PONG:
                continue
            if opcode == OP_CLOSE:
                code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else 1005
                reason = payload[2:].decode("utf-8", "replace") if len(payload) > 2 else ""
                if not self.closed:
                    try:
                        self._control(OP_CLOSE, payload[:2])
                    except Closed:
                        pass
                self._mark_closed(code, reason)
                raise Closed(code, reason)
            if opcode in (OP_TEXT, OP_BINARY):
                if kind is not None:
                    exc = WsError("a new message started inside a fragmented one")
                    self._fail(exc.code, str(exc))
                    raise exc
                kind = opcode
            elif opcode == OP_CONT:
                if kind is None:
                    exc = WsError("a continuation frame without a message")
                    self._fail(exc.code, str(exc))
                    raise exc
            else:
                exc = WsError(f"unknown opcode {opcode}")
                self._fail(exc.code, str(exc))
                raise exc
            parts.append(payload)
            size += len(payload)
            if size > self.max_size:
                exc = WsError(f"a message larger than {self.max_size} bytes", 1009)
                self._fail(exc.code, str(exc))
                raise exc
            if fin:
                data = b"".join(parts)
                if kind == OP_TEXT:
                    try:
                        return data.decode("utf-8")
                    except UnicodeDecodeError:
                        exc = WsError("a text message is not UTF-8", 1007)
                        self._fail(exc.code, str(exc))
                        raise exc from None
                return data

    def _mark_closed(self, code: int, reason: str) -> None:
        self.closed = True
        self.close_code, self.close_reason = code, reason

    def _fail(self, code: int, reason: str) -> None:
        self.close(code, reason[:100])

    def close(self, code: int = 1000, reason: str = "") -> None:
        if not self.closed:
            self._mark_closed(code, reason)
            try:
                self._control(OP_CLOSE, struct.pack("!H", code) + reason.encode("utf-8")[:120])
            except Closed:
                pass
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


# ------------------------------------------------------------------------------------------------------------- handshakes
def accept(sock, headers: Dict[str, str], extra_headers: Optional[Dict[str, str]] = None, max_size: int = DEFAULT_MAX_MESSAGE) -> WebSocket:
    """Answer the upgrade request whose headers are ``headers`` (already read and checked by the caller) and return the open connection."""
    key = headers.get("sec-websocket-key", "")
    if headers.get("upgrade", "").lower() != "websocket" or "upgrade" not in headers.get("connection", "").lower() or not key:
        raise WsError("not a WebSocket upgrade request", 400)
    if headers.get("sec-websocket-version") != "13":
        raise WsError("only WebSocket version 13 is supported", 426)
    lines = ["HTTP/1.1 101 Switching Protocols", "Upgrade: websocket", "Connection: Upgrade", f"Sec-WebSocket-Accept: {accept_key(key)}"]
    lines += [f"{k}: {v}" for k, v in (extra_headers or {}).items()]
    try:
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
    except (OSError, ssl.SSLError) as exc:
        raise Closed(1006, str(exc)) from None
    return WebSocket(sock, is_client=False, max_size=max_size)


def connect(url: str, headers: Optional[Dict[str, str]] = None, timeout: float = 10.0, ssl_context: Optional[ssl.SSLContext] = None,
            max_size: int = DEFAULT_MAX_MESSAGE) -> WebSocket:
    """Open a client connection to ``ws://host:port/path`` or ``wss://...``; ``WsError`` / ``OSError`` when it cannot be made."""
    parts = urlsplit(url)
    if parts.scheme not in ("ws", "wss"):
        raise WsError("the URL must start with ws:// or wss://", 400)
    host = parts.hostname or "127.0.0.1"
    port = parts.port or (443 if parts.scheme == "wss" else 80)
    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if parts.scheme == "wss":
            ctx = ssl_context or ssl.create_default_context()
            sock = ctx.wrap_socket(sock, server_hostname=host)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        lines = [f"GET {path} HTTP/1.1", f"Host: {host}:{port}", "Upgrade: websocket", "Connection: Upgrade", f"Sec-WebSocket-Key: {key}",
                 "Sec-WebSocket-Version: 13"]
        lines += [f"{k}: {v}" for k, v in (headers or {}).items()]
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        status, got = read_http_head(sock)
        if " 101 " not in status + " ":
            raise WsError(f"the server refused the connection: {status}", 1002)
        if got.get("sec-websocket-accept") != accept_key(key):
            raise WsError("the server's handshake answer is wrong", 1002)
        sock.settimeout(None)
        return WebSocket(sock, is_client=True, max_size=max_size)
    except BaseException:
        try:
            sock.close()
        except OSError:
            pass
        raise
