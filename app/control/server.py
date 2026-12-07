"""The control API server: a WebSocket endpoint that lets another program - or a script on another computer - drive the application through
the ``ampersift`` module (JSON-RPC 2.0, see ``rpc.py``).

Security, because whatever can connect can switch supplies and write files:

* it listens on 127.0.0.1 unless told otherwise, and says so when the address is open to the network without TLS;
* every connection must give the token (``Authorization: Bearer <token>`` or ``?token=`` in the URL on the handshake, or ``rpc.auth`` as the first
  message); a wrong one is refused after a short delay, and an address that fails five times in a minute is locked out for a minute;
* a browser's ``Origin`` is accepted only from this computer (``http://localhost...``) or from ``origins`` - a page on another site cannot use a
  visitor's local server even if it somehow had the token;
* ``read_only`` limits a connection to looking; the raw ``context()`` / ``manager()`` / ``call_gui`` of the module are not reachable;
* at most ``max_connections`` connections and ``max_message`` bytes a message.
"""
from __future__ import annotations

import hmac
import json
import secrets
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

from ..web.auth import password_problem
from . import wsproto
from .rpc import UNAUTHORISED, Session

LOOPBACK = ("127.0.0.1", "localhost", "::1")
LOCKOUT_FAILS, LOCKOUT_S, AUTH_DELAY_S, FIRST_MESSAGE_S = 5, 60.0, 0.5, 5.0


@dataclass
class ControlOptions:
    port: int = 8766
    host: str = "127.0.0.1"
    token: str = ""
    read_only: bool = False
    cert: Optional[str] = None
    key: Optional[str] = None
    origins: Tuple[str, ...] = ()
    max_connections: int = 8
    max_message: int = wsproto.DEFAULT_MAX_MESSAGE


def token_problem(token: str) -> str:
    """What is wrong with a token (the rules of the browser view's password), or an empty string."""
    problem = password_problem(token)
    return problem.replace("password", "token") if problem else ""


def origin_allowed(origin: str, allowed: Tuple[str, ...]) -> bool:
    """A browser's ``Origin`` header: from this computer, or one of ``allowed``."""
    if origin in allowed or "*" in allowed:
        return True
    host = urlsplit(origin).hostname or ""
    return host in ("localhost", "127.0.0.1", "::1")


def _http_reply(sock, status: str, body: str, extra: Optional[Dict[str, str]] = None) -> None:
    data = body.encode("utf-8")
    lines = [f"HTTP/1.1 {status}", "Content-Type: text/plain; charset=utf-8", f"Content-Length: {len(data)}", "Connection: close"]
    lines += [f"{k}: {v}" for k, v in (extra or {}).items()]
    try:
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + data)
    except OSError:
        pass


class ControlServer:
    def __init__(self, host, opts: ControlOptions) -> None:
        self.generated_token = ""
        token = opts.token
        if not token:
            token = self.generated_token = secrets.token_urlsafe(18)
        problem = token_problem(token)
        if problem:
            raise ValueError(problem)
        if bool(opts.cert) != bool(opts.key):
            raise ValueError("the certificate and the key must be given together")
        self.host_obj, self.opts, self.token = host, opts, token
        self.tls: Optional[ssl.SSLContext] = None
        if opts.cert:
            self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self.tls.load_cert_chain(opts.cert, opts.key)
        family = socket.AF_INET6 if ":" in opts.host else socket.AF_INET
        self.sock = socket.create_server((opts.host, opts.port), family=family)
        self.port = self.sock.getsockname()[1]
        self._sessions: List[Session] = []
        self._lock = threading.Lock()
        self._fails: Dict[str, List[float]] = {}
        self._stopping = False
        self._thread: Optional[threading.Thread] = None

    # ---------------------------------------------------------------------------------------------------- lifecycle
    def start(self) -> None:
        self._thread = threading.Thread(target=self._accept_loop, name="control-accept", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stopping = True
        try:
            self.sock.close()
        except OSError:
            pass
        with self._lock:
            sessions = list(self._sessions)
        for s in sessions:
            s.close()
            ws = getattr(s, "ws", None)
            if ws is not None:
                ws.close(1001, "the application is closing")

    def urls(self) -> List[str]:
        scheme = "wss" if self.tls else "ws"
        host = self.opts.host
        if host in ("0.0.0.0", "::"):
            try:
                host = socket.gethostbyname(socket.gethostname())
            except OSError:
                host = "127.0.0.1"
        return [f"{scheme}://{host}:{self.port}/"]

    def warnings(self) -> List[str]:
        out = []
        if not self.tls and self.opts.host not in LOOPBACK:
            out.append("Not encrypted: the token and everything the connection does cross the network in clear text. Use a trusted network or --api-cert / --api-key.")
        if not self.opts.read_only and self.opts.host not in LOOPBACK:
            out.append("The API can drive every device and write files on this computer, and it is open to the network: consider --api-read-only.")
        return out

    @property
    def connections(self) -> int:
        with self._lock:
            return len(self._sessions)

    # ------------------------------------------------------------------------------------------------------ accepting
    def _accept_loop(self) -> None:
        while not self._stopping:
            try:
                conn, addr = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn, addr), name="control-connection", daemon=True).start()

    def _locked_out(self, ip: str) -> bool:
        now = time.monotonic()
        with self._lock:
            recent = [t for t in self._fails.get(ip, []) if now - t < LOCKOUT_S]
            self._fails[ip] = recent
            return len(recent) >= LOCKOUT_FAILS

    def _failed(self, ip: str) -> None:
        with self._lock:
            self._fails.setdefault(ip, []).append(time.monotonic())
        time.sleep(AUTH_DELAY_S)

    def _token_ok(self, given: str) -> bool:
        return hmac.compare_digest(given.encode("utf-8"), self.token.encode("utf-8"))

    def _first_message_ok(self, ws):
        """``(ok, message)``: whether the first message of a connection that gave no token on the handshake is ``rpc.auth`` with the right one."""
        try:
            first = json.loads(ws.recv())
        except (ValueError, wsproto.Closed, wsproto.WsError, OSError):
            return False, None
        params = first.get("params") if isinstance(first, dict) else None
        token = str(params.get("token", "")) if isinstance(params, dict) else ""
        return isinstance(first, dict) and first.get("method") == "rpc.auth" and self._token_ok(token), first

    def _handle(self, conn: socket.socket, addr) -> None:
        ip = addr[0]
        ws = None
        session = None
        try:
            conn.settimeout(10.0)
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if self.tls is not None:
                conn = self.tls.wrap_socket(conn, server_side=True)
            request, headers = wsproto.read_http_head(conn)
            parts = request.split(" ")
            if len(parts) < 2 or parts[0] != "GET":
                _http_reply(conn, "405 Method Not Allowed", "This is the Ampersift control API: connect with a WebSocket.")
                return
            if headers.get("upgrade", "").lower() != "websocket":
                _http_reply(conn, "426 Upgrade Required", "This is the Ampersift control API: connect with a WebSocket.", {"Upgrade": "websocket"})
                return
            origin = headers.get("origin")
            if origin is not None and not origin_allowed(origin, self.opts.origins):
                _http_reply(conn, "403 Forbidden", "This origin may not use the control API (start it with --api-origin to allow it).")
                return
            if self._locked_out(ip):
                _http_reply(conn, "429 Too Many Requests", "Too many wrong tokens: try again in a minute.")
                return
            with self._lock:
                full = len(self._sessions) >= self.opts.max_connections
            if full:
                _http_reply(conn, "503 Service Unavailable", f"At most {self.opts.max_connections} connections.")
                return
            given = ""
            auth = headers.get("authorization", "")
            if auth.lower().startswith("bearer "):
                given = auth[7:].strip()
            if not given:
                given = (parse_qs(urlsplit(parts[1]).query).get("token") or [""])[0]
            if given and not self._token_ok(given):
                self._failed(ip)
                _http_reply(conn, "401 Unauthorized", "Wrong token.")
                return
            ws = wsproto.accept(conn, headers, max_size=self.opts.max_message)
            conn.settimeout(None)
            if not given:                                                       # the token is the first message
                conn.settimeout(FIRST_MESSAGE_S)
                ok, first = self._first_message_ok(ws)
                if not ok:
                    self._failed(ip)
                    try:
                        ws.send(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": UNAUTHORISED, "message": "the first message must be rpc.auth with the token"}}))
                    except wsproto.Closed:
                        pass
                    ws.close(4401, "unauthorised")
                    return
                ws.send(json.dumps({"jsonrpc": "2.0", "id": first.get("id"), "result": True}))
                conn.settimeout(None)
            session = Session(self.host_obj, lambda obj: ws.send(json.dumps(obj, allow_nan=False)), read_only=self.opts.read_only, name=f"{ip}")
            session.ws = ws                                                     # (stop() closes it)
            with self._lock:
                self._sessions.append(session)
            while True:
                data = ws.recv()
                if isinstance(data, str):
                    session.handle_message(data)
        except (wsproto.Closed, wsproto.WsError, ssl.SSLError, OSError, socket.timeout):
            pass
        finally:
            if session is not None:
                session.close()
                with self._lock:
                    if session in self._sessions:
                        self._sessions.remove(session)
            if ws is not None:
                ws.close()
            else:
                try:
                    conn.close()
                except OSError:
                    pass
