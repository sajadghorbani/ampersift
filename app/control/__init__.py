"""The control API: drive the application from another program over a WebSocket (see server.py, rpc.py and docs/CONTROL_API.md)."""
from __future__ import annotations

from typing import List

from .server import ControlOptions, ControlServer, token_problem


def describe(server: ControlServer) -> List[str]:
    """Lines that say where a started server listens, the generated token (never one the user chose), whether it is read-only, and the warnings."""
    lines = ["Control API (WebSocket, JSON-RPC 2.0):"]
    lines += [f"  {u}" for u in server.urls()]
    if server.generated_token:
        lines.append(f"  token: {server.generated_token}   (generated; pass --api-token to choose your own)")
    if server.opts.read_only:
        lines.append("  read-only: connections may look, not change anything")
    lines += [f"  warning: {w}" for w in server.warnings()]
    return lines


def start_control(host, opts: ControlOptions) -> ControlServer:
    """Start the control server for the application whose ``QtHost`` is ``host`` (call it on the GUI thread); ``ValueError`` / ``OSError`` when it cannot."""
    from ..scripting import install_module
    install_module()                                                           # (a script run through the API says ``import ampersift`` too)
    server = ControlServer(host, opts)
    server.start()
    return server


__all__ = ["ControlOptions", "ControlServer", "describe", "start_control", "token_problem"]
