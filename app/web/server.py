"""The HTTP side of the browser view (standard library only): login, an MJPEG stream of the application, an input endpoint.

Security model, in short: one shared password (PBKDF2, constant-time comparison, lock-out after repeated failures); a random
session token in an ``HttpOnly; SameSite=Strict`` cookie (``Secure`` over TLS); every page except the login needs it;
``/input`` additionally needs a custom header and a same-origin ``Origin``; request sizes are capped; the number of
simultaneous viewers is capped. Without TLS (``--web-cert`` / ``--web-key``) everything, the password included, crosses the
network in clear text - use a trusted LAN, an SSH tunnel or TLS.
"""
from __future__ import annotations

import http.cookies
import json
import socket
import ssl
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

from .auth import Auth, Locked
from .capture import FrameHub, ScreenSource, validate_events
from .pages import CSS, JS, LOGIN, VIEWER

COOKIE = "ampersift_session"
MAX_BODY = 64 * 1024
MAX_VIEWERS = 4
HEADERS = {
    "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin",       # not no-referrer: that makes browsers send "Origin: null" on form posts
    "Content-Security-Policy": "default-src 'none'; img-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
}


def local_addresses(timeout: float = 1.5) -> list:
    """This computer's IPv4 addresses, for the URLs to print. Never blocks for long: a name lookup can take many seconds
    on a machine whose DNS is slow, so it runs in a thread with a time limit."""
    found = {"127.0.0.1"}
    try:                                                    # the address of the default route: no traffic is sent
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            found.add(s.getsockname()[0])
    except OSError:
        pass
    box: list = []

    def lookup() -> None:
        try:
            box.extend(socket.gethostbyname_ex(socket.gethostname())[2])
        except OSError:
            pass
    t = threading.Thread(target=lookup, daemon=True)
    t.start()
    t.join(timeout)
    found |= {a for a in box if "." in a}
    return sorted(found, key=lambda a: (a.startswith("127."), a))


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 16


class WebServer:
    def __init__(self, source: ScreenSource, hub: FrameHub, auth: Auth, host: str = "127.0.0.1", port: int = 8765,
                 cert: Optional[str] = None, key: Optional[str] = None, fps: float = 8.0) -> None:
        self.source, self.hub, self.auth = source, hub, auth
        self.host, self.fps = host, fps
        self._closing = threading.Event()                  # set by stop(): open /stream connections end
        self.tls = bool(cert and key)
        outer = self

        class Handler(_Handler):
            web = outer
        self.httpd = _Server((host, port), Handler)
        if self.tls:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(cert, key)
            self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True, do_handshake_on_connect=False)   # (handshake in the request's own thread: a silent client must not block accept())
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, name="web-view", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._closing.set()
        self.hub.wake_all()
        try:
            if self._thread.is_alive():                    # (shutdown() waits for serve_forever, which must be running)
                self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass

    def log(self, message: str) -> None:
        """Security-relevant events (failed logins, lock-outs, refused requests) go to stderr with a time stamp."""
        print(f"[web {time.strftime('%H:%M:%S')}] {message}", file=sys.stderr, flush=True)

    def urls(self) -> list:
        scheme = "https" if self.tls else "http"
        if self.host in ("0.0.0.0", "::", ""):
            return [f"{scheme}://{a}:{self.port}" for a in local_addresses()]
        return [f"{scheme}://{self.host}:{self.port}"]


class _Handler(BaseHTTPRequestHandler):
    web: WebServer
    protocol_version = "HTTP/1.1"
    server_version = "Ampersift"
    sys_version = ""
    timeout = 60                                            # idle / stalled connections release their thread (also bounds slow-loris reads)

    def log_message(self, *a) -> None:                      # (no per-request console noise)
        pass

    # ------------------------------------------------------------------ helpers
    def _token(self) -> Optional[str]:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        try:
            c = http.cookies.SimpleCookie(raw)
        except http.cookies.CookieError:
            return None
        m = c.get(COOKIE)
        return m.value if m else None

    def _authed(self) -> bool:
        return self.web.auth.valid(self._token())

    def _send(self, status: int, body: bytes, ctype: str, extra: Optional[dict] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in {**HEADERS, **(extra or {})}.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _html(self, status: int, html: str, extra: Optional[dict] = None) -> None:
        self._send(status, html.encode("utf-8"), "text/html; charset=utf-8", extra)

    def _login_page(self, message: str = "", status: int = 200, extra: Optional[dict] = None) -> None:
        from html import escape
        self._html(status, LOGIN.replace("__MESSAGE__", escape(message)), extra)

    def _deny(self) -> None:
        self._send(401, b'{"error":"sign in required"}', "application/json")

    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:
            return True                                     # non-browser clients; the cookie + custom header still apply
        host = self.headers.get("Host", "")
        return urllib.parse.urlparse(origin).netloc == host

    # ------------------------------------------------------------------ routes
    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        if path == "/viewer.css":
            return self._send(200, CSS.encode(), "text/css; charset=utf-8")
        if path == "/viewer.js":
            if not self._authed():
                return self._deny()
            return self._send(200, JS.encode(), "application/javascript; charset=utf-8")
        if path == "/":
            if not self._authed():
                return self._login_page()
            mode = "interactive" if self.web.source.interactive else "view only"
            html = VIEWER.replace("__MODE__", mode).replace("__MODECLASS__", "live" if self.web.source.interactive else "view")
            return self._html(200, html)
        if not self._authed():
            return self._deny()
        if path == "/status":
            w, h = self.web.hub.size
            body = json.dumps({"width": w, "height": h, "viewers": self.web.hub.viewers, "fps": self.web.fps,
                               "interactive": self.web.source.interactive}).encode()
            return self._send(200, body, "application/json")
        if path == "/frame.jpg":
            _seq, jpg = self.web.hub.fresh()
            if not jpg:
                return self._send(503, b"no frame yet", "text/plain")
            return self._send(200, jpg, "image/jpeg")
        if path == "/stream":
            return self._stream()
        self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        if not self._same_origin():
            self.web.log(f"refused {path} from {self.client_address[0]}: Origin={self.headers.get('Origin')!r} Host={self.headers.get('Host')!r}")
            return self._send(403, b"cross-origin request refused", "text/plain")
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = -1
        if n < 0 or n > MAX_BODY:
            self.close_connection = True
            return self._send(413, b"request too large", "text/plain")
        body = self.rfile.read(n) if n else b""
        if path == "/login":
            return self._login(body)
        if path == "/logout":
            self.web.auth.logout(self._token())
            return self._send(303, b"", "text/plain", {"Location": "/", "Set-Cookie": self._cookie("", 0)})
        if path == "/input":
            return self._input(body)
        self._send(404, b"not found", "text/plain")

    def _cookie(self, value: str, max_age: int) -> str:
        flags = "HttpOnly; SameSite=Strict; Path=/; Max-Age=%d" % max_age
        return f"{COOKIE}={value}; {flags}" + ("; Secure" if self.web.tls else "")

    def _login(self, body: bytes) -> None:
        ip = self.client_address[0]
        form = urllib.parse.parse_qs(body.decode("utf-8", "replace"))
        given = (form.get("password") or [""])[0]
        try:
            token = self.web.auth.login(ip, given)
        except Locked as exc:
            self.web.log(f"login refused for {ip}: locked for another {int(exc.seconds) + 1} s")
            return self._login_page(f"Too many attempts. Try again in {int(exc.seconds) + 1} s.", 429,
                                    {"Retry-After": str(int(exc.seconds) + 1)})
        if token is None:
            self.web.log(f"wrong password from {ip}")
            return self._login_page("Wrong password.", 401)
        self.web.log(f"signed in: {ip}")
        self._send(303, b"", "text/plain", {"Location": "/", "Set-Cookie": self._cookie(token, int(self.web.auth.ttl))})

    def _input(self, body: bytes) -> None:
        if not self._authed():
            return self._deny()
        if self.headers.get("X-Requested-With") != "ampersift":
            return self._send(403, b"missing header", "text/plain")
        if not self.web.source.interactive:
            return self._send(403, b"this view is read-only", "text/plain")
        try:
            events = validate_events(json.loads(body.decode("utf-8")))
        except (ValueError, UnicodeDecodeError):
            events = None
        if events is None:
            return self._send(400, b"bad input", "text/plain")
        self.web.source.push_events(events)
        self._send(204, b"", "text/plain")

    def _stream(self) -> None:
        hub = self.web.hub
        if hub.viewers >= MAX_VIEWERS:
            return self._send(503, b"too many viewers", "text/plain")
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        for k, v in HEADERS.items():
            self.send_header(k, v)
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        hub.enter()
        try:
            seq, jpg = 0, hub.jpeg
            token = self._token()
            while not self.web._closing.is_set():
                if not self.web.auth.valid(token):
                    break
                if jpg:
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(jpg))
                    self.wfile.write(jpg)
                    self.wfile.write(b"\r\n")
                    self.wfile.flush()
                nxt = hub.wait_next(seq, 2.0)
                if nxt is None:                              # keep-alive: repeat the last frame
                    seq, jpg = hub.seq, hub.jpeg
                else:
                    seq, jpg = nxt
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, ssl.SSLError, OSError):
            pass
        finally:
            hub.leave()
