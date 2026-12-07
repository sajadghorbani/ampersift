"""A Prometheus scrape endpoint: ``GET /metrics`` returns the application's numbers (``collector``) in the text exposition format, so that Prometheus - and
Grafana on top of it - can chart channels, device states and counters without any glue. It listens on this computer only unless told otherwise and may ask for a
bearer token (``authorization: credentials`` in the scrape config). ``/health`` answers ``ok``. Read-only: it never changes anything."""
from __future__ import annotations

import hmac
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional

from . import collector

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
LOOPBACK = ("127.0.0.1", "localhost")


class MetricsServer:
    kind = "prometheus"

    def __init__(self, host, port: int = 9109, bind: str = "127.0.0.1", token: Optional[str] = None) -> None:
        if token is not None and len(token) < 8:
            raise ValueError("the token is at least 8 characters")
        if token is None and bind not in LOOPBACK:
            raise ValueError("a metrics endpoint that listens on the network needs a token (it shows what is being measured)")
        self.host, self.bind, self.token = host, bind, token
        self.requests = 0
        self.errors = 0
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            server_version = "Ampersift"

            def log_message(self, *_a) -> None:                                  # (a scrape every few seconds must not fill a console)
                pass

            def _reply(self, code: int, body: bytes, ctype: str = "text/plain; charset=utf-8", extra: Optional[Dict[str, str]] = None) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def do_HEAD(self) -> None:
                self.do_GET()

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                if path == "/health":
                    return self._reply(200, b"ok\n")
                if path not in ("/metrics", "/"):
                    return self._reply(404, b"not found: the metrics are at /metrics\n")
                if owner.token is not None:
                    given = self.headers.get("Authorization", "")
                    if not hmac.compare_digest(given.encode("utf-8"), f"Bearer {owner.token}".encode("utf-8")):
                        return self._reply(401, b"a bearer token is needed\n", extra={"WWW-Authenticate": "Bearer"})
                owner.requests += 1
                try:
                    text = collector.prometheus_text(owner.host.call_gui(collector.collect, owner.host.ctx))
                except Exception as exc:                                            # noqa: BLE001  (the application is closing, or a snapshot failed)
                    owner.errors += 1
                    return self._reply(500, f"cannot collect the metrics: {type(exc).__name__}: {exc}\n".encode("utf-8"))
                self._reply(200, text.encode("utf-8"), CONTENT_TYPE)

        self._server = ThreadingHTTPServer((bind, int(port)), Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self.id = f"prometheus-{self.port}"
        self._thread: Optional[threading.Thread] = None

    @property
    def url(self) -> str:
        shown = "127.0.0.1" if self.bind in ("0.0.0.0", "") else self.bind
        return f"http://{shown}:{self.port}/metrics"

    def start(self) -> "MetricsServer":
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.2}, name=f"metrics:{self.port}", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(5.0)

    def stats(self) -> Dict[str, Any]:
        return {"id": self.id, "kind": "prometheus", "url": self.url, "bind": self.bind, "requests": self.requests, "errors": self.errors, "token": self.token is not None}
