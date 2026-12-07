"""A small MQTT 3.1.1 publisher: connects to a broker over TCP (or TLS), publishes with QoS 0 or 1 and a last will, keeps the connection alive and reconnects.

Only what a publisher needs - CONNECT / CONNACK, PUBLISH / PUBACK, PINGREQ, DISCONNECT - written against the specification, so that the application needs
no MQTT library. ``MqttPublisher`` is the thread that takes a ``collector`` snapshot every ``interval`` seconds and sends the channels and device states, the events
as they happen and each finished capture of a capture rule. Messages that cannot be sent while the broker is away are dropped and counted.
"""
from __future__ import annotations

import collections
import json
import socket
import ssl
import struct
import threading
import time
from typing import Any, Deque, Dict, Optional, Tuple

from ..core.events import Event
from . import collector

CONNECT, CONNACK, PUBLISH, PUBACK, PINGREQ, PINGRESP, DISCONNECT = 1, 2, 3, 4, 12, 13, 14
CONNACK_REASONS = {1: "unacceptable protocol version", 2: "client identifier rejected", 3: "server unavailable", 4: "bad user name or password", 5: "not authorised"}
MAX_BACKOFF_S = 30.0
EVENT_QUEUE = 1000


class MqttError(Exception):
    """The broker cannot be reached or refused us; the message says why."""


def encode_length(n: int) -> bytes:
    """MQTT's variable-length integer (7 bits per byte, the top bit says more follow)."""
    out = bytearray()
    while True:
        digit, n = n % 128, n // 128
        out.append(digit | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _utf8(text: str) -> bytes:
    raw = text.encode("utf-8")
    if len(raw) > 65535:
        raise MqttError("a string is too long for MQTT")
    return struct.pack(">H", len(raw)) + raw


def connect_packet(client_id: str, keepalive: int, username: Optional[str] = None, password: Optional[str] = None,
                   will: Optional[Tuple[str, bytes, bool]] = None) -> bytes:
    """The CONNECT packet (clean session; ``will`` is ``(topic, payload, retain)``)."""
    flags = 0x02
    payload = _utf8(client_id)
    if will is not None:
        flags |= 0x04 | (0x20 if will[2] else 0)
        payload += _utf8(will[0]) + struct.pack(">H", len(will[1])) + will[1]
    if username is not None:
        flags |= 0x80
        payload += _utf8(username)
        if password is not None:
            flags |= 0x40
            payload += struct.pack(">H", len(password.encode("utf-8"))) + password.encode("utf-8")
    body = _utf8("MQTT") + bytes([4, flags]) + struct.pack(">H", keepalive) + payload
    return bytes([CONNECT << 4]) + encode_length(len(body)) + body


def publish_packet(topic: str, payload: bytes, retain: bool = False, qos: int = 0, packet_id: int = 0) -> bytes:
    body = _utf8(topic) + (struct.pack(">H", packet_id) if qos else b"") + payload
    return bytes([(PUBLISH << 4) | (qos << 1) | (1 if retain else 0)]) + encode_length(len(body)) + body


def read_packet(sock: socket.socket) -> Tuple[int, int, bytes]:
    """``(type, flags, body)`` of the next packet; ``MqttError`` when the connection ends."""
    def need(n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise MqttError("the broker closed the connection")
            buf += chunk
        return buf
    first = need(1)[0]
    length, shift = 0, 0
    while True:
        b = need(1)[0]
        length |= (b & 0x7F) << shift
        if not b & 0x80:
            break
        shift += 7
        if shift > 21:
            raise MqttError("a malformed packet length")
    return first >> 4, first & 0x0F, need(length) if length else b""


class MqttClient:
    """One connection to a broker. Not thread safe: one thread uses it."""

    def __init__(self, host: str, port: int = 1883, client_id: str = "ampersift", username: Optional[str] = None, password: Optional[str] = None, keepalive: int = 30,
                 tls: bool = False, will: Optional[Tuple[str, bytes, bool]] = None, timeout: float = 10.0) -> None:
        self.host, self.port, self.client_id, self.username, self.password = host, port, client_id, username, password
        self.keepalive, self.tls, self.will, self.timeout = max(5, int(keepalive)), tls, will, timeout
        self.sock: Optional[socket.socket] = None
        self._last_send = 0.0
        self._next_id = 0

    @property
    def connected(self) -> bool:
        return self.sock is not None

    def connect(self) -> None:
        self.close()
        try:
            raw = socket.create_connection((self.host, self.port), self.timeout)
            if self.tls:
                raw = ssl.create_default_context().wrap_socket(raw, server_hostname=self.host)
            raw.settimeout(self.timeout)
            raw.sendall(connect_packet(self.client_id, self.keepalive, self.username, self.password, self.will))
            kind, _flags, body = read_packet(raw)
        except (OSError, MqttError, ssl.SSLError) as exc:
            self.close()
            raise MqttError(f"cannot connect to {self.host}:{self.port}: {exc}") from None
        if kind != CONNACK or len(body) < 2:
            raw.close()
            raise MqttError(f"{self.host}:{self.port} did not answer like an MQTT broker")
        if body[1] != 0:
            raw.close()
            raise MqttError(f"the broker refused the connection: {CONNACK_REASONS.get(body[1], f'code {body[1]}')}")
        self.sock = raw
        self._last_send = time.monotonic()

    def _send(self, data: bytes) -> None:
        if self.sock is None:
            raise MqttError("not connected")
        try:
            self.sock.sendall(data)
            self._last_send = time.monotonic()
        except (OSError, ssl.SSLError) as exc:
            self.close()
            raise MqttError(f"the connection to the broker was lost: {exc}") from None

    def publish(self, topic: str, payload: bytes, retain: bool = False, qos: int = 0) -> None:
        """Send one message; with ``qos=1`` wait for the broker's acknowledgement."""
        if qos not in (0, 1):
            raise ValueError("qos is 0 or 1")
        if qos == 0:
            self._send(publish_packet(topic, payload, retain))
            self._drain()
            return
        self._next_id = self._next_id % 65535 + 1
        self._send(publish_packet(topic, payload, retain, 1, self._next_id))
        try:
            while True:
                kind, _f, body = read_packet(self.sock)
                if kind == PUBACK and len(body) >= 2 and struct.unpack(">H", body[:2])[0] == self._next_id:
                    return
        except (OSError, MqttError) as exc:
            self.close()
            raise MqttError(f"no acknowledgement from the broker: {exc}") from None

    def _drain(self) -> None:
        """Read and drop what the broker sent meanwhile (PINGRESP), so its answers never pile up."""
        if self.sock is None:
            return
        self.sock.setblocking(False)
        try:
            while True:
                if not self.sock.recv(4096):
                    self.close()
                    raise MqttError("the broker closed the connection")
        except (BlockingIOError, ssl.SSLWantReadError):
            pass
        except OSError as exc:
            self.close()
            raise MqttError(f"the connection to the broker was lost: {exc}") from None
        finally:
            if self.sock is not None:
                self.sock.settimeout(self.timeout)

    def keep_alive(self) -> None:
        """Send a PINGREQ when the connection has been quiet for half the keep-alive time."""
        if self.sock is not None and time.monotonic() - self._last_send >= self.keepalive / 2:
            self._send(bytes([PINGREQ << 4, 0]))
            self._drain()

    def close(self, say_goodbye: bool = False) -> None:
        sock, self.sock = self.sock, None
        if sock is not None:
            try:
                if say_goodbye:
                    sock.sendall(bytes([DISCONNECT << 4, 0]))
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass


def parse_broker(spec: str, tls: bool = False) -> Tuple[str, int, bool]:
    """``"host"``, ``"host:1883"``, ``"mqtt://host"`` or ``"mqtts://host:8883"`` as ``(host, port, tls)``; ``ValueError`` for anything else."""
    text = str(spec).strip()
    if not text:
        raise ValueError("the broker is a host name, optionally with :port (mqtt://host:1883, mqtts://host for TLS)")
    if "://" in text:
        scheme, text = text.split("://", 1)
        if scheme.lower() not in ("mqtt", "mqtts", "tcp", "ssl"):
            raise ValueError(f"unknown broker scheme {scheme!r}; use mqtt:// or mqtts://")
        tls = tls or scheme.lower() in ("mqtts", "ssl")
    text = text.rstrip("/")
    host, _, port = text.rpartition(":") if text.count(":") == 1 else (text, "", "")
    if not host:
        host, port = text, ""
    if not host or "/" in host:
        raise ValueError(f"not a broker address: {spec!r}")
    try:
        number = int(port) if port else (8883 if tls else 1883)
    except ValueError:
        raise ValueError(f"not a port: {port!r}") from None
    if not 0 < number < 65536:
        raise ValueError("the port is between 1 and 65535")
    return host, number, tls


class MqttPublisher:
    """The thread that publishes the application's numbers to a broker: the snapshot of ``collector`` every ``interval`` seconds under ``<topic>/channel/...`` and
    ``<topic>/device/...``, every new event as JSON under ``<topic>/event``, each finished capture under ``<topic>/capture``, and ``<topic>/status`` (``online`` -
    ``offline`` when the connection ends: the last will)."""

    kind = "mqtt"

    def __init__(self, host, broker: str, topic: str = "ampersift", interval: float = 1.0, username: Optional[str] = None, password: Optional[str] = None,
                 tls: bool = False, retain: bool = False, qos: int = 0, events: bool = True, captures: bool = True, client_id: Optional[str] = None) -> None:
        h, port, use_tls = parse_broker(broker, tls)
        if not float(interval) >= 0.05:
            raise ValueError("the interval is at least 0.05 seconds")
        if qos not in (0, 1):
            raise ValueError("qos is 0 or 1")
        self.topic = topic.strip("/") or "ampersift"
        if any(ch in self.topic for ch in "+#\x00"):
            raise ValueError("a topic has no + or # in it")
        self.host, self.interval, self.retain, self.qos = host, float(interval), bool(retain), qos
        self.want_events, self.want_captures = bool(events), bool(captures)
        self.address = f"{h}:{port}" + (" (TLS)" if use_tls else "")
        self.id = f"mqtt-{h}-{port}-{self.topic}"
        self.client = MqttClient(h, port, client_id or f"ampersift-{int(time.time()) % 100000}-{id(self) % 1000}", username, password, tls=use_tls,
                                 will=(f"{self.topic}/status", b"offline", True))
        self.published = 0
        self.dropped = 0
        self.errors = 0
        self.reconnects = 0
        self.last_error = ""
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._events: Deque[Event] = collections.deque(maxlen=EVENT_QUEUE)
        self._seen_capture = 0
        self._connected_before = False
        self._listener = None

    # ---- life
    def start(self) -> "MqttPublisher":
        ctx = self.host.ctx
        if self.want_events:
            self._listener = lambda what, ev: self._events.append(ev) if what == "add" and not self._stop.is_set() else None
            ctx.live.events.add_listener(self._listener)
        self._seen_capture = ctx.captures.count() if hasattr(ctx, "captures") else 0
        self._thread = threading.Thread(target=self._run, name=f"mqtt:{self.address}", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._listener is not None:
            self.host.ctx.live.events.remove_listener(self._listener)
            self._listener = None
        self._join(5.0)
        if self.client.connected:
            try:
                self.client._send(publish_packet(f"{self.topic}/status", b"offline", True))
            except MqttError:
                pass
        self.client.close(say_goodbye=True)

    def _join(self, timeout: float) -> None:
        """Wait for the thread to end. On the GUI thread the publisher may be waiting for that very thread (it asks it for the snapshot): let the queued call run meanwhile."""
        t = self._thread
        if t is None or t is threading.current_thread():
            return
        bridge = getattr(self.host, "_bridge", None) if getattr(self.host, "on_gui_thread", lambda: False)() else None
        end = time.monotonic() + timeout
        while t.is_alive() and time.monotonic() < end:
            if bridge is not None:
                from PyQt6 import QtCore
                QtCore.QCoreApplication.sendPostedEvents(bridge, 0)
            t.join(0.02)

    def stats(self) -> Dict[str, Any]:
        return {"id": self.id, "kind": "mqtt", "broker": self.address, "topic": self.topic, "connected": self.client.connected, "published": self.published,
                "dropped": self.dropped, "errors": self.errors, "reconnects": self.reconnects, "last_error": self.last_error, "interval": self.interval}

    # ---- the loop
    def _send(self, topic: str, payload: bytes, retain: Optional[bool] = None) -> None:
        self.client.publish(topic, payload, self.retain if retain is None else retain, self.qos)
        self.published += 1

    def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            if not self.client.connected:
                try:
                    self.client.connect()
                    self._send(f"{self.topic}/status", b"online", True)
                    self.reconnects += 1 if self._connected_before else 0
                    self._connected_before = True
                    backoff = 1.0
                except MqttError as exc:
                    self.errors += 1
                    self.last_error = str(exc)
                    self._stop.wait(backoff)
                    backoff = min(MAX_BACKOFF_S, backoff * 2)
                    continue
            try:
                self.publish_once()
            except MqttError as exc:
                self.errors += 1
                self.last_error = str(exc)
                self._stop.wait(1.0)                                            # (a broker that accepts and drops must not make a tight loop)
                continue
            except Exception as exc:                                        # noqa: BLE001  (the application is closing, or a snapshot failed: try again at the next beat)
                self.errors += 1
                self.last_error = f"{type(exc).__name__}: {exc}"
            self._stop.wait(self.interval)

    def publish_once(self) -> int:
        """Take a snapshot and send it and what is new; returns the number of messages sent (``MqttError`` when the connection is lost)."""
        before = self.published
        snap = self.host.call_gui(collector.collect, self.host.ctx)
        try:
            for topic, payload in collector.mqtt_messages(snap, self.topic):
                self._send(topic, payload)
            while self._events:
                ev = self._events.popleft()
                self._send(f"{self.topic}/event", json.dumps({"t": ev.t_ns / 1e9, "kind": ev.kind, "label": ev.label, "source": ev.source_id, "data": ev.data}, default=str).encode("utf-8"),
                           False)
            ctx = self.host.ctx
            if self.want_captures and hasattr(ctx, "captures"):
                for h in ctx.captures.history(50):
                    if h["n"] > self._seen_capture and h["state"] in ("done", "error", "skipped"):
                        self._seen_capture = h["n"]
                        self._send(f"{self.topic}/capture", json.dumps({k: h[k] for k in ("n", "name", "cause", "t", "state", "scope", "frames", "files", "error")}).encode("utf-8"), False)
            self.client.keep_alive()
        except MqttError:
            self.dropped += max(0, len(snap.channels) + len(snap.devices))
            raise
        return self.published - before
