"""Browser view: run the application (headless or not) and look at - and, if allowed, operate - it from a web browser."""
from __future__ import annotations

import secrets
from dataclasses import dataclass
from typing import List, Optional

from .auth import Auth, password_problem
from .capture import FrameHub, ScreenSource
from .server import WebServer

__all__ = ["WebOptions", "WebView", "start_web", "password_problem"]

LOOPBACK = ("127.0.0.1", "localhost", "::1")


@dataclass
class WebOptions:
    port: int = 8765
    host: str = "127.0.0.1"
    password: str = ""
    view_only: bool = False
    cert: Optional[str] = None
    key: Optional[str] = None
    fps: float = 8.0
    quality: int = 80


class WebView:
    def __init__(self, window, opts: WebOptions) -> None:
        self.generated_password = ""
        password = opts.password
        if not password:
            password = self.generated_password = secrets.token_urlsafe(9)
        problem = password_problem(password)
        if problem:
            raise ValueError(problem)
        self.opts = opts
        self.auth = Auth(password)
        self.hub = FrameHub()
        self.source = ScreenSource(window, self.hub, opts.fps, opts.quality, interactive=not opts.view_only)
        self.server = WebServer(self.source, self.hub, self.auth, opts.host, opts.port, opts.cert, opts.key, opts.fps)
        self.port = self.server.port

    def start(self) -> None:
        self.source.start()
        self.server.start()

    def stop(self) -> None:
        self.source.stop()
        self.server.stop()

    def urls(self) -> List[str]:
        return self.server.urls()

    def warnings(self) -> List[str]:
        out = []
        if not self.server.tls and self.opts.host not in LOOPBACK:
            out.append("Not encrypted: the password and the picture cross the network in clear text. Use a trusted network, "
                       "an SSH tunnel, or --web-cert / --web-key for HTTPS.")
        if not self.opts.view_only:
            out.append("Interactive: anyone who signs in can operate the instrument from the browser - start / stop sources, "
                       "run Automation buttons (they execute shell commands) and drive supply voltages and instrument outputs. "
                       "Use --web-view-only to look only.")
        return out


def start_web(window, opts: WebOptions) -> WebView:
    view = WebView(window, opts)
    view.start()
    return view
