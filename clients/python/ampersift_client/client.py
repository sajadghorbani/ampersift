"""A client for the control API: drive a running Ampersift (window or ``--serve``) from another Python program or computer.

    from ampersift_client import connect            # pip install clients/python (docs/INTEGRATION.md); inside this repository: app.control.client
                                                    # the package is client.py + wsproto.py and nothing else (NumPy is used when present)

    ap = connect("ws://192.168.1.20:8766", token="...")      # the token the application printed (--api / --serve)
    scope = ap.scope("DPO4034")                              # a handle: its methods and properties are the ones of ampersift.Scope
    scope.run()
    frame = scope.wait_frame(timeout=5)                      # a Frame (channels as NumPy arrays)
    print(scope.measure("CH1", ["freq", "pk2pk"], frame=frame), scope.state)
    ap.workspace.eye(scope, channel="CH1")                   # namespaces work as in a script
    sub = ap.subscribe("channel", channel="DPO4034 · CH1", callback=print)       # live values
    job = ap.run_script("import ampersift as ap\\nprint(ap.devices())", on_output=lambda s, t: print(t, end=""))
    job.wait()
    ap.close()

Every function of the ``ampersift`` module (``docs/SCRIPTING.md``) is a method of the connection, and the objects it returns are handles.
"""
from __future__ import annotations

import json
import queue
import threading
from pathlib import PurePath
from typing import Any, Callable, Dict, List, Optional

from . import wsproto

try:                                                              # (the client works without NumPy: arrays come back as nested lists)
    import numpy as np
except ImportError:                                               # pragma: no cover
    np = None  # type: ignore


class RemoteError(Exception):
    """The application refused a call or it failed there: ``code`` (JSON-RPC), ``data`` (``type``, ``hint`` ...); ``type`` names the exception."""

    def __init__(self, code: int, message: str, data: Optional[dict] = None) -> None:
        super().__init__(message)
        self.code, self.message, self.data = code, message, data or {}

    @property
    def type(self) -> str:
        return str(self.data.get("type", ""))

    @property
    def hint(self) -> str:
        return str(self.data.get("hint", ""))


class Frame:
    """An oscilloscope frame: ``channels`` (name -> samples), ``sample_rate``, ``trigger_index``, ``t_ns``, ``triggered``, ``seq``, ``peak``."""

    def __init__(self, d: Dict[str, Any], channels: Dict[str, Any]) -> None:
        self.channels = channels
        self.sample_rate = float(d["sample_rate"])
        self.trigger_index = int(d["trigger_index"])
        self.t_ns = int(d.get("t_ns", 0))
        self.triggered = bool(d.get("triggered", True))
        self.seq = int(d.get("seq", 0))
        self.peak = bool(d.get("peak", False))

    def times_s(self):
        """The time of each sample in seconds from the trigger point (needs NumPy)."""
        n = len(next(iter(self.channels.values())))
        return (np.arange(n) - self.trigger_index) / self.sample_rate

    def __repr__(self) -> str:
        return f"<Frame seq {self.seq}: {', '.join(self.channels)} at {self.sample_rate:g} Sa/s>"


class _Bound:
    def __init__(self, remote: "Remote", method: str) -> None:
        self._remote, self._method = remote, method

    def __call__(self, *args, **kwargs):
        return self._remote.call(self._method, *args, **kwargs)

    def __repr__(self) -> str:
        return f"<remote {self._method}>"


class Handle:
    """An object that lives in the application (a device, a channel, an eye ...): methods are called, properties read, as on the object itself."""

    def __init__(self, remote: "Remote", number: int, kind: str, text: str, members: Dict[str, str]) -> None:
        object.__setattr__(self, "_remote", remote)
        object.__setattr__(self, "_number", number)
        object.__setattr__(self, "_kind", kind)
        object.__setattr__(self, "_text", text)
        object.__setattr__(self, "_members", members)

    def __getattr__(self, name: str):
        kind = self._members.get(name)
        if kind is None:
            raise AttributeError(f"{self._kind} has no member {name!r}")
        if kind == "property":
            return self._remote.call(f"@{self._number}.{name}")
        return _Bound(self._remote, f"@{self._number}.{name}")

    def __setattr__(self, name, value):
        raise AttributeError("a remote object's properties are read-only: use its methods to change it")

    def __dir__(self):
        return sorted(self._members)

    def __repr__(self) -> str:
        return f"<remote {self._text}>"

    def __eq__(self, other) -> bool:
        return isinstance(other, Handle) and other._remote is self._remote and other._number == self._number

    def __hash__(self) -> int:
        return hash((id(self._remote), self._number))

    def release(self) -> None:
        """Let the application forget the object (the handle stops working)."""
        self._remote.call("rpc.release", self._number)


class _Path:
    def __init__(self, remote: "Remote", path: str) -> None:
        self._remote, self._path = remote, path

    def __getattr__(self, name: str) -> "_Path":
        if name.startswith("_"):
            raise AttributeError(name)
        return _Path(self._remote, f"{self._path}.{name}")

    def __call__(self, *args, **kwargs):
        return self._remote.call(self._path, *args, **kwargs)

    def __repr__(self) -> str:
        return f"<remote {self._path}>"


class Subscription:
    """Pushed messages of one topic: given to ``callback`` (on the connection's reader thread), or - without one - kept for ``get()``."""

    def __init__(self, remote: "Remote", sub_id: int, topic: str, callback: Optional[Callable[[dict], None]]) -> None:
        self.remote, self.id, self.topic, self.callback = remote, sub_id, topic, callback
        self.messages: "queue.Queue[dict]" = queue.Queue()

    def get(self, timeout: Optional[float] = None) -> dict:
        """The next message; ``queue.Empty`` when none came within ``timeout`` seconds."""
        return self.messages.get(timeout=timeout)

    def close(self) -> None:
        self.remote.call("rpc.unsubscribe", self.id)
        self.remote._subs.pop(self.id, None)


class Script:
    """A script running in the application (``Remote.run_script``): ``state`` ("running", "finished", "stopped" or "error"), ``stdout`` / ``stderr``, ``failure``."""

    def __init__(self, remote: "Remote", run: int, on_output: Optional[Callable[[str, str], None]]) -> None:
        self.remote, self.run, self.on_output = remote, run, on_output
        self.state = "running"
        self.stdout: List[str] = []
        self.stderr: List[str] = []
        self.failure: Optional[dict] = None
        self._done = threading.Event()

    def _event(self, p: dict) -> None:
        if p.get("event") == "output":
            (self.stderr if p.get("stream") != "stdout" else self.stdout).append(p.get("text", ""))
            if self.on_output is not None:
                self.on_output(p.get("stream", "stdout"), p.get("text", ""))
        elif p.get("event") == "state":
            self.state = p.get("state", self.state)
            if "failure" in p:
                self.failure = p["failure"]
            if self.state in ("finished", "stopped", "error"):
                self._done.set()

    @property
    def output(self) -> str:
        return "".join(self.stdout)

    def wait(self, timeout: Optional[float] = None) -> bool:
        """Wait for the script to end; True when it has, False after ``timeout`` seconds. ``raise_for_failure()`` then tells how it ended."""
        return self._done.wait(timeout)

    def stop(self) -> None:
        self.remote.call("rpc.stop_script", self.run)

    def raise_for_failure(self) -> None:
        if self.failure is not None:
            raise RemoteError(-32000, f"the script failed: {self.failure.get('type')}: {self.failure.get('message')}", {"type": self.failure.get("type"),
                                                                                                                       "traceback": self.failure.get("traceback")})


def _decode_array(d: Dict[str, Any]):
    import base64
    raw = base64.b64decode(d["data"])
    if np is None:
        return {"dtype": d["dtype"], "shape": d["shape"], "bytes": raw}
    return np.frombuffer(raw, dtype=np.dtype(d["dtype"]).newbyteorder("<")).reshape(d["shape"]).copy()


class Remote:
    """A connection. ``call(method, *args, **kwargs)`` names a method as the module does (``"scope"``, ``"workspace.panel"``, ``"@7.measure"``); any
    other attribute is such a name, so ``ap.devices()`` and ``ap.workspace.panel(...)`` work."""

    def __init__(self, url: str, token: str = "", timeout: Optional[float] = 60.0, ssl_context=None, via: str = "header") -> None:
        headers = {}
        target = url
        if token and via == "header":
            headers["Authorization"] = f"Bearer {token}"
        self.url, self.timeout = url, timeout
        self._ws = wsproto.connect(target, headers=headers, ssl_context=ssl_context)
        self._lock = threading.Lock()
        self._next = 1
        self._pending: Dict[int, dict] = {}
        self._subs: Dict[int, Subscription] = {}
        self._scripts: Dict[int, Script] = {}
        self._reg = threading.RLock()                             # (guards the two tables and the notifications that came before their reply)
        self._early_scripts: Dict[int, List[dict]] = {}
        self._early_subs: Dict[int, List[dict]] = {}
        self.closed = False
        self._reader = threading.Thread(target=self._read_loop, name="ampersift-client", daemon=True)
        self._reader.start()
        if token and via != "header":
            self.call("rpc.auth", token=token)

    # ------------------------------------------------------------------------------------------------- the wire
    def _read_loop(self) -> None:
        try:
            while True:
                data = self._ws.recv()
                if not isinstance(data, str):
                    continue
                try:
                    msg = json.loads(data)
                except ValueError:
                    continue
                if msg.get("method") == "rpc.notify":
                    self._notified(self._decode(msg.get("params") or {}))
                    continue
                with self._lock:
                    slot = self._pending.get(msg.get("id"))
                if slot is not None:
                    slot["msg"] = msg
                    slot["event"].set()
        except (wsproto.Closed, wsproto.WsError, OSError):
            pass
        finally:
            self.closed = True
            with self._lock:
                for slot in self._pending.values():
                    slot.setdefault("msg", None)
                    slot["event"].set()

    def _notified(self, p: dict) -> None:
        try:
            with self._reg:
                if p.get("topic") == "script":
                    s = self._scripts.get(p.get("run"))
                    if s is None:                                              # (the script's first output can come before the reply that names it)
                        self._early_scripts.setdefault(p.get("run"), []).append(p)
                    else:
                        s._event(p)
                    return
                sub = self._subs.get(p.get("sub"))
                if sub is None:
                    self._early_subs.setdefault(p.get("sub"), []).append(p)
                else:
                    self._deliver(sub, p)
        except Exception:                                                      # noqa: BLE001  (a callback that raises must not end the connection)
            pass

    @staticmethod
    def _deliver(sub: "Subscription", p: dict) -> None:
        if sub.callback is not None:
            sub.callback(p)
        else:
            sub.messages.put(p)

    def _encode(self, value: Any) -> Any:
        if isinstance(value, Handle):
            return {"$handle": value._number}
        if isinstance(value, Frame):
            return {"$frame": {"sample_rate": value.sample_rate, "trigger_index": value.trigger_index, "t_ns": value.t_ns, "triggered": value.triggered,
                               "seq": value.seq, "peak": value.peak, "channels": {k: self._encode(v) for k, v in value.channels.items()}}}
        if np is not None and isinstance(value, np.ndarray):
            import base64
            a = np.ascontiguousarray(value)
            return {"$ndarray": {"dtype": a.dtype.name, "shape": list(a.shape), "data": base64.b64encode(a.astype(a.dtype.newbyteorder("<")).tobytes()).decode("ascii")}}
        if np is not None and isinstance(value, np.generic):
            return value.item()
        if isinstance(value, PurePath):
            return str(value)
        if isinstance(value, (list, tuple)):
            return [self._encode(v) for v in value]
        if isinstance(value, dict):
            return {str(k): self._encode(v) for k, v in value.items()}
        return value

    def _decode(self, value: Any) -> Any:
        if isinstance(value, dict):
            if "$handle" in value:
                return Handle(self, int(value["$handle"]), value.get("type", "object"), value.get("repr", ""), dict(value.get("members") or {}))
            if "$ndarray" in value:
                return _decode_array(value["$ndarray"])
            if "$frame" in value:
                f = value["$frame"]
                return Frame(f, {k: _decode_array(v["$ndarray"]) for k, v in f["channels"].items()})
            if "$bytes" in value:
                import base64
                return base64.b64decode(value["$bytes"])
            return {k: self._decode(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._decode(v) for v in value]
        return value

    # --------------------------------------------------------------------------------------------------- calling
    def call(self, method: str, *args, _timeout: Optional[float] = None, **kwargs) -> Any:
        """Call ``method`` in the application and return its (decoded) result; ``RemoteError`` for a refusal or a failure there,
        ``TimeoutError`` when no answer came within ``_timeout`` (default: the connection's ``timeout``), ``ConnectionError`` when the link is gone."""
        if self.closed:
            raise ConnectionError("the connection is closed")
        params: Any
        if args and kwargs:
            params = {"args": self._encode(list(args)), "kwargs": self._encode(kwargs)}
        elif kwargs:                                                           # (named parameters; wrapped only when a keyword is called args or kwargs)
            params = self._encode(kwargs) if not set(kwargs) <= {"args", "kwargs"} else {"args": [], "kwargs": self._encode(kwargs)}
        else:
            params = self._encode(list(args))
        with self._lock:
            rid = self._next
            self._next += 1
            slot = {"event": threading.Event()}
            self._pending[rid] = slot
        try:
            self._ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}))
        except wsproto.Closed as exc:
            with self._lock:
                self._pending.pop(rid, None)
            raise ConnectionError(str(exc)) from None
        wait = self.timeout if _timeout is None else _timeout
        if not slot["event"].wait(wait):
            with self._lock:
                self._pending.pop(rid, None)
            raise TimeoutError(f"no answer to {method!r} within {wait:g} s")
        with self._lock:
            self._pending.pop(rid, None)
        msg = slot.get("msg")
        if msg is None:
            raise ConnectionError("the connection ended before the answer came")
        if "error" in msg:
            e = msg["error"]
            raise RemoteError(int(e.get("code", -32603)), str(e.get("message", "")), e.get("data"))
        return self._decode(msg.get("result"))

    def __getattr__(self, name: str) -> _Path:
        if name.startswith("_"):
            raise AttributeError(name)
        return _Path(self, name)

    # ------------------------------------------------------------------------------------------------ the extras
    def server_info(self) -> dict:
        """The application, its version and API versions, and whether this connection is read-only."""
        return self.call("rpc.info")

    def methods(self) -> dict:
        """The functions this connection may call: ``{"functions": [...], "namespaces": {name: [...]}}``."""
        return self.call("rpc.methods")

    def subscribe(self, topic: str, callback: Optional[Callable[[dict], None]] = None, rate: float = 5.0, **options) -> Subscription:
        """Live messages: ``"channel"`` (``channel=<label or key>``: its newest value, up to ``rate`` times a second), ``"events"`` (new markers,
        annotations, rule hits ...; ``kinds=``) or ``"frame"`` (``device=``, ``channel=``, ``measure=[...]``, ``data=True``: each new scope frame)."""
        got = self.call("rpc.subscribe", topic, rate=rate, **options)
        sub = Subscription(self, int(got["sub"]), topic, callback)
        with self._reg:
            self._subs[sub.id] = sub
            for p in self._early_subs.pop(sub.id, []):
                self._deliver(sub, p)
        return sub

    def run_script(self, source: str, args: Optional[List[str]] = None, on_output: Optional[Callable[[str, str], None]] = None) -> Script:
        """Run a script (``import ampersift as ap`` ...) in the application, as in the Scripts tab; its output comes back as it prints."""
        reply = self.call("rpc.run_script", source, args=list(args or []))
        script = Script(self, int(reply["run"]), on_output)
        with self._reg:
            self._scripts[script.run] = script
            for p in self._early_scripts.pop(script.run, []):
                script._event(p)
        return script

    def close(self) -> None:
        self.closed = True
        self._ws.close()

    def __enter__(self) -> "Remote":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


def connect(url: str = "ws://127.0.0.1:8766", token: str = "", timeout: Optional[float] = 60.0, ssl_context=None, via: str = "header") -> Remote:
    """Connect to the control API of a running Ampersift (``--api`` or ``--serve``); ``token`` is the one it printed. ``via="message"`` sends the
    token as the first message instead of in the handshake header (for a server that logs request headers)."""
    return Remote(url, token, timeout, ssl_context, via)
