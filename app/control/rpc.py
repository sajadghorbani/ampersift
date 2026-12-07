"""The JSON-RPC 2.0 layer of the control API: one ``Session`` per connection, serving the ``ampersift`` module to a remote caller.

A request names what to call and gives its arguments; the answer is the result in the encoding of ``codec.py``:

* ``"devices"``, ``"scope"``, ``"workspace.panel"``, ``"sweep.run"`` ... - a function of the ``ampersift`` module (or of one of its namespaces);
  ``params`` is a list (positional) or an object (keywords), or ``{"args": [...], "kwargs": {...}}``;
* ``"@7.measure"`` - a method (or, without a call, a property) of the object behind handle 7 that an earlier result returned;
* ``"rpc.info"``, ``"rpc.methods"``, ``"rpc.release"``, ``"rpc.subscribe"``, ``"rpc.unsubscribe"``, ``"rpc.run_script"``, ``"rpc.stop_script"``,
  ``"rpc.script_status"``, ``"rpc.ping"`` - the API's own.

Calls of one connection run on a small pool, so a long ``wait_frame`` does not block the next request; each runs as a script of its own (``RemoteRun``): its
auto-connect choice is the connection's, and it is stopped when the connection ends. The server pushes ``rpc.notify`` messages for subscriptions
(channel values, events, scope frames) and for the output and state of a script started with ``rpc.run_script``.
"""
from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, Optional, Tuple

from .. import __app_name__, __version__
from ..scripting import api as facade
from ..scripting import channels as _channels
from ..scripting import devices as _devices
from ..scripting import eyes as _eyes
from ..scripting import runtime
from ..scripting import signals as _signals
from ..scripting import sweep as _sweep
from ..scripting import workspace as _workspace
from . import codec

PROTOCOL = 1
BLOCKED = frozenset({"context", "manager", "call_gui", "thread", "script_path", "script_dir", "log", "checkpoint"})     # (raw access and what makes no sense remotely)

# JSON-RPC error codes
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = -32700, -32600, -32601, -32602, -32603
APP_ERROR, TIMEOUT, STOPPED, READ_ONLY, UNAUTHORISED = -32000, -32001, -32002, -32003, -32004

#: with ``read_only`` a connection may look but not change anything: these functions, the methods named in READ_METHODS and every property
READ_FUNCTIONS = frozenset({
    "devices", "device", "ppk2", "otii", "uart", "meter", "psu", "attenuator", "chamber", "scope", "luxprobe", "channels", "channel", "read", "signals", "events",
    "now", "stopped", "resolve_path",
    "recording.state", "recording.active", "recording.folder", "recording.path", "recording.stats", "recording.list_recordings",
    "sweep.targets", "sweep.target", "sweep.parse",
    "workspace.tabs", "workspace.current_tab", "workspace.presets", "workspace.panel_types", "workspace.panels", "workspace.layouts",
    "workspace.eye_metrics", "rules.all", "profiles.names", "captures.all", "captures.history", "captures.wait", "power.states", "power.battery_life",
    "power.what_if", "power.compare", "power.event_energy", "power.cycle", "power.battery_models", "power.battery_runtime",
    "report.cases", "report.metrics", "report.summary", "publish.all", "unattended.status", "vision.decoders", "vision.cameras", "vision.demo_profile"})
READ_METHODS = frozenset({
    "channel", "channels", "errors", "info", "latest", "activity", "current", "peaks", "power", "stats", "voltage", "fields", "lines", "tail", "measure",
    "read", "get", "status", "temperature", "frame", "settings", "alive", "age", "window", "values", "wait", "metrics", "density", "x_axis", "y_axis", "mask_test",
    "properties", "regions", "profile", "value", "wait_for", "wait_change"})
READ_BUILTINS = frozenset({"rpc.info", "rpc.methods", "rpc.release", "rpc.subscribe", "rpc.unsubscribe", "rpc.ping"})

FACADE_CLASSES = (_devices.Device, _channels.Channel, _signals.Signal, _eyes.Eye, _sweep.SweepRun, _workspace.Plot)
MAX_SUBSCRIPTIONS = 32
MAX_SCRIPTS = 4
TICK_S = 0.02


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Optional[dict] = None) -> None:
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


class RemoteRun(runtime.ScriptRun):
    """The 'script' every call of a connection runs as: it carries the host and the options (auto-connect ...) and is the stop point - set when the
    connection ends, so that a call waiting on a device ends too."""

    def __init__(self, host, name: str) -> None:
        super().__init__(host, "", f"<remote {name}>", name=name, argv=[])
        self.open = True

    @property
    def alive(self) -> bool:
        return self.open

    def stop(self) -> None:
        self.open = False
        self.stop_event.set()


def is_facade_object(value: Any) -> bool:
    return isinstance(value, FACADE_CLASSES)


def facade_methods() -> Dict[str, Any]:
    """What a caller may name: ``{"functions": [...], "namespaces": {name: [...]}}`` - the functions of the module (not the raw-access ones)."""
    import inspect
    top = [n for n in facade.__all__ if n not in BLOCKED and inspect.isfunction(getattr(facade, n, None))]
    spaces = {}
    for ns in facade.SUBMODULES:
        mod = getattr(facade, ns)
        spaces[ns] = [n for n, f in vars(mod).items() if inspect.isfunction(f) and not n.startswith("_") and f.__module__ == mod.__name__]
    return {"functions": top, "namespaces": spaces}


def resolve_facade(path: str) -> Callable:
    import inspect
    parts = path.split(".")
    if parts[0] in BLOCKED or parts[0] not in facade.__all__:
        raise RpcError(METHOD_NOT_FOUND, f"there is no method {path!r}")
    obj = getattr(facade, parts[0], None)
    if len(parts) == 1:
        if inspect.isfunction(obj):
            return obj
    elif len(parts) == 2 and parts[0] in facade.SUBMODULES and not parts[1].startswith("_"):
        fn = getattr(obj, parts[1], None)
        if inspect.isfunction(fn) and fn.__module__ == obj.__name__:
            return fn
    raise RpcError(METHOD_NOT_FOUND, f"there is no method {path!r}")


def split_params(params: Any) -> Tuple[list, dict]:
    if params is None:
        return [], {}
    if isinstance(params, list):
        return list(params), {}
    if isinstance(params, dict):
        if params and set(params) <= {"args", "kwargs"} and isinstance(params.get("args", []), list) and isinstance(params.get("kwargs", {}), dict):
            return list(params.get("args", [])), dict(params.get("kwargs", {}))
        return [], dict(params)
    raise RpcError(INVALID_PARAMS, "params must be a list or an object")


def error_object(exc: BaseException) -> Dict[str, Any]:
    if isinstance(exc, RpcError):
        err = {"code": exc.code, "message": exc.message}
        if exc.data:
            err["data"] = exc.data
        return err
    if isinstance(exc, runtime.ScriptStopped):
        return {"code": STOPPED, "message": "stopped: the connection ended or the call was stopped", "data": {"type": "ScriptStopped"}}
    if isinstance(exc, TimeoutError):
        return {"code": TIMEOUT, "message": str(exc) or "timed out", "data": {"type": "TimeoutError"}}
    if isinstance(exc, codec.CodecError):
        return {"code": INVALID_PARAMS, "message": str(exc), "data": {"type": "CodecError"}}
    if isinstance(exc, TypeError):
        return {"code": INVALID_PARAMS, "message": str(exc), "data": {"type": "TypeError"}}
    if isinstance(exc, runtime.ScriptError):
        data = {"type": type(exc).__name__}
        if isinstance(exc, runtime.DeviceError):
            data.update(message=exc.message, hint=exc.hint)
        return {"code": APP_ERROR, "message": str(exc), "data": data}
    return {"code": INTERNAL_ERROR, "message": f"{type(exc).__name__}: {exc}", "data": {"type": type(exc).__name__}}


class _Subscription:
    def __init__(self, sub_id: int, topic: str, rate: float, state: dict, poll: Callable) -> None:
        self.id, self.topic, self.period, self.state, self.poll = sub_id, topic, 1.0 / rate, state, poll
        self.due = 0.0


class Session:
    """One connection's view of the application. ``send(obj)`` writes a JSON message to the peer; ``read_only`` limits it to looking."""

    def __init__(self, host, send: Callable[[dict], None], read_only: bool = False, name: str = "remote") -> None:
        self.host, self._send, self.read_only = host, send, read_only
        self.run = RemoteRun(host, name)
        self.encoder = codec.Encoder(is_facade_object)
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix=f"control:{name}")
        self.closed = False
        self._subs: Dict[int, _Subscription] = {}
        self._sub_lock = threading.Lock()
        self._sub_thread: Optional[threading.Thread] = None
        self._next_sub = 1
        self._scripts: Dict[int, runtime.ScriptRun] = {}
        self._next_script = 1

    # ------------------------------------------------------------------------------------------------- requests
    def handle_message(self, text: str) -> None:
        """One message from the peer: parse it and answer (on the pool); a bad message is answered at once."""
        try:
            msg = json.loads(text)
        except ValueError:
            self._send({"jsonrpc": "2.0", "id": None, "error": {"code": PARSE_ERROR, "message": "the message is not JSON"}})
            return
        if not isinstance(msg, dict) or not isinstance(msg.get("method"), str):
            self._send({"jsonrpc": "2.0", "id": msg.get("id") if isinstance(msg, dict) else None,
                        "error": {"code": INVALID_REQUEST, "message": "a request is an object with a method (batches are not supported)"}})
            return
        self.pool.submit(self._serve, msg)

    def _serve(self, msg: dict) -> None:
        self.run.adopt_current_thread()
        rid, notification = msg.get("id"), "id" not in msg
        try:
            result = self.invoke(msg["method"], msg.get("params"))
            reply = {"jsonrpc": "2.0", "id": rid, "result": result}
        except BaseException as exc:                                           # noqa: BLE001  (ScriptStopped is one)
            reply = {"jsonrpc": "2.0", "id": rid, "error": error_object(exc)}
        if notification or self.closed:
            return
        try:
            self._send(reply)
        except ValueError as exc:                                              # (a result JSON cannot hold)
            try:
                self._send({"jsonrpc": "2.0", "id": rid, "error": {"code": INTERNAL_ERROR, "message": f"the result cannot be sent: {exc}"}})
            except Exception:                                                  # noqa: BLE001
                pass
        except Exception:                                                      # noqa: BLE001  (the peer went: nothing to tell)
            pass

    def invoke(self, method: str, params: Any) -> Any:
        args, kwargs = split_params(params)
        args = [codec.decode(a, self.encoder.handle) for a in args]
        kwargs = {k: codec.decode(v, self.encoder.handle) for k, v in kwargs.items()}
        if method.startswith("rpc."):
            if self.read_only and method not in READ_BUILTINS:
                raise RpcError(READ_ONLY, f"{method} is not allowed: this connection is read-only")
            return self._builtin(method, args, kwargs)
        if method.startswith("@"):
            return self.encoder.encode(self._call_handle(method[1:], args, kwargs))
        if self.read_only and method not in READ_FUNCTIONS:
            raise RpcError(READ_ONLY, f"{method} is not allowed: this connection is read-only (it may look, not change)")
        return self.encoder.encode(resolve_facade(method)(*args, **kwargs))

    def _call_handle(self, target: str, args: list, kwargs: dict) -> Any:
        number, _dot, name = target.partition(".")
        try:
            obj = self.encoder.handle(int(number))
        except (KeyError, ValueError):
            raise RpcError(INVALID_PARAMS, f"there is no handle {number!r} on this connection (it was released, or never made)") from None
        kind = codec.members(type(obj), obj).get(name)
        if kind is None:
            raise RpcError(METHOD_NOT_FOUND, f"{type(obj).__name__} has no member {name!r}")
        if kind == "method" and self.read_only and name not in READ_METHODS:
            raise RpcError(READ_ONLY, f"{type(obj).__name__}.{name} is not allowed: this connection is read-only")
        attr = getattr(obj, name)
        if kind == "property":
            if args or kwargs:
                raise RpcError(INVALID_PARAMS, f"{name} is a property: read it without arguments")
            return attr
        return attr(*args, **kwargs)

    # ----------------------------------------------------------------------------------------------- the API's own
    def _builtin(self, method: str, args: list, kwargs: dict) -> Any:
        fn = {"rpc.ping": lambda: "pong", "rpc.info": self._info, "rpc.methods": facade_methods, "rpc.release": self._release,
              "rpc.subscribe": self._subscribe, "rpc.unsubscribe": self._unsubscribe, "rpc.run_script": self._run_script,
              "rpc.stop_script": self._stop_script, "rpc.script_status": self._script_status}.get(method)
        if fn is None:
            raise RpcError(METHOD_NOT_FOUND, f"there is no method {method!r}")
        return self.encoder.encode(fn(*args, **kwargs))

    def _info(self) -> dict:
        return {"app": __app_name__, "version": __version__, "api": facade.API_VERSION, "protocol": PROTOCOL, "read_only": self.read_only,
                "handles": self.encoder.count(), "subscriptions": len(self._subs), "scripts": len(self._scripts)}

    def _release(self, handle: int) -> bool:
        return self.encoder.release(int(handle))

    # ------------------------------------------------------------------------------------------------- scripts
    def _run_script(self, source: str, args: Optional[list] = None, name: str = "") -> dict:
        if not isinstance(source, str):
            raise RpcError(INVALID_PARAMS, "source is the text of the script")
        live = [r for r in self._scripts.values() if r.alive]
        if len(live) >= MAX_SCRIPTS:
            raise RpcError(APP_ERROR, f"{MAX_SCRIPTS} scripts of this connection are running: stop one first")
        try:
            compile(source, "<remote script>", "exec")
        except SyntaxError as exc:
            raise RpcError(INVALID_PARAMS, f"the script has a syntax error at line {exc.lineno}: {exc.msg}", {"line": exc.lineno}) from None
        from ..scripting import install_module
        install_module()
        rid = self._next_script
        self._next_script += 1

        def output(stream: str, text: str) -> None:
            self.notify({"topic": "script", "run": rid, "event": "output", "stream": stream, "text": text})

        def state(st: str) -> None:
            failure = self._scripts[rid].failure if rid in self._scripts else None
            payload = {"topic": "script", "run": rid, "event": "state", "state": st}
            if failure is not None:
                payload["failure"] = {"type": failure.kind, "message": failure.message, "line": failure.line, "traceback": failure.text}
            self.notify(payload)

        run = runtime.ScriptRun(self.host, source, f"<remote script {rid}>", name=name or f"remote-{rid}", on_output=output, on_state=state,
                                argv=["<remote>", *[str(a) for a in (args or [])]])
        self._scripts[rid] = run
        run.start()
        return {"run": rid}

    def _script(self, run: int) -> runtime.ScriptRun:
        try:
            return self._scripts[int(run)]
        except (KeyError, ValueError):
            raise RpcError(INVALID_PARAMS, f"there is no script {run!r} on this connection") from None

    def _stop_script(self, run: int) -> bool:
        r = self._script(run)
        was = r.alive
        r.stop()
        return was

    def _script_status(self, run: int) -> dict:
        r = self._script(run)
        out = {"run": int(run), "state": r.state, "alive": r.alive, "seconds": round(r.elapsed_s, 3), "stdout": r.stdout_text, "stderr": r.stderr_text}
        if r.failure is not None:
            out["failure"] = {"type": r.failure.kind, "message": r.failure.message, "line": r.failure.line, "traceback": r.failure.text}
        return out

    # ------------------------------------------------------------------------------------------- subscriptions
    def notify(self, params: dict) -> None:
        if self.closed:
            return
        try:
            self._send({"jsonrpc": "2.0", "method": "rpc.notify", "params": self.encoder.encode(params)})
        except Exception:                                                      # noqa: BLE001
            pass

    def _subscribe(self, topic: str, rate: float = 5.0, **options) -> dict:
        rate = min(max(float(rate), 0.1), 50.0)
        make = {"channel": self._poll_channel, "events": self._poll_events, "frame": self._poll_frame}.get(topic)
        if make is None:
            raise RpcError(INVALID_PARAMS, f"unknown topic {topic!r}; the topics are channel, events and frame")
        with self._sub_lock:
            if len(self._subs) >= MAX_SUBSCRIPTIONS:
                raise RpcError(APP_ERROR, f"{MAX_SUBSCRIPTIONS} subscriptions are open on this connection")
            sid = self._next_sub
            self._next_sub += 1
        state: dict = {}
        poll = make(sid, state, options)                                       # (validates the options: errors reach the caller)
        with self._sub_lock:
            self._subs[sid] = _Subscription(sid, topic, rate, state, poll)
            if self._sub_thread is None:
                self._sub_thread = threading.Thread(target=self._sub_loop, name="control-subscriptions", daemon=True)
                self._sub_thread.start()
        return {"sub": sid, "topic": topic, "rate": rate}

    def _unsubscribe(self, sub: int) -> bool:
        with self._sub_lock:
            return self._subs.pop(int(sub), None) is not None

    def _sub_loop(self) -> None:
        self.run.adopt_current_thread()
        while not self.closed:
            now = time.monotonic()
            with self._sub_lock:
                due = [s for s in self._subs.values() if s.due <= now]
            for s in due:
                s.due = now + s.period
                try:
                    s.poll()
                except runtime.ScriptStopped:
                    return
                except Exception as exc:                                       # noqa: BLE001  (said once per change of the message)
                    msg = f"{type(exc).__name__}: {exc}"
                    if s.state.get("error") != msg:
                        s.state["error"] = msg
                        self.notify({"topic": s.topic, "sub": s.id, "error": msg})
                else:
                    s.state.pop("error", None)
            time.sleep(TICK_S)

    def _poll_channel(self, sid: int, state: dict, options: dict) -> Callable:
        target = options.get("channel")
        if target is None:
            raise RpcError(INVALID_PARAMS, "subscribe to a channel with channel=<label, key or handle>")
        ch = target if isinstance(target, _channels.Channel) else facade.channel(str(target))

        def poll() -> None:
            value, age = ch.latest(), ch.age()
            last = state.get("last")
            if value != last or time.monotonic() - state.get("sent", 0.0) >= 1.0:
                if value is not None and (value != last or age is not None):
                    state["last"], state["sent"] = value, time.monotonic()
                    self.notify({"topic": "channel", "sub": sid, "channel": ch.label, "key": ch.key, "unit": ch.unit, "value": value, "age": age})
        return poll

    def _poll_events(self, sid: int, state: dict, options: dict) -> Callable:
        kinds = options.get("kinds")
        state["seen"] = len(facade.events(kinds))                               # (only what comes after the subscription)

        def poll() -> None:
            evs = facade.events(kinds)
            if len(evs) < state["seen"]:
                state["seen"] = 0
            for e in evs[state["seen"]:][:200]:
                self.notify({"topic": "events", "sub": sid, "event": e})
            state["seen"] = len(evs)
        return poll

    def _poll_frame(self, sid: int, state: dict, options: dict) -> Callable:
        dev = options.get("device")
        scope = dev if isinstance(dev, _devices.Scope) else facade.scope(dev)
        channel = options.get("channel")
        measure = options.get("measure")
        data = bool(options.get("data", False))
        last = scope.frame()
        state["seq"] = -1 if last is None else last.seq                         # (frames after the subscription)

        def poll() -> None:
            f = scope.frame()
            if f is None or f.seq <= state["seq"]:
                return
            state["seq"] = f.seq
            out: Dict[str, Any] = {"topic": "frame", "sub": sid, "device": scope.name, "seq": f.seq, "t_ns": f.t_ns, "sample_rate": f.sample_rate,
                                   "triggered": f.triggered}
            if measure:
                chans = [channel] if channel else list(f.channels)
                out["measure"] = {c: scope.measure(c, list(measure), frame=f) for c in chans if c in f.channels}
            if data:
                out["frame"] = f
            self.notify(out)
        return poll

    # ------------------------------------------------------------------------------------------------- the end
    def close(self) -> None:
        """The connection ended: stop what it started."""
        if self.closed:
            return
        self.closed = True
        self.run.stop()
        for r in list(self._scripts.values()):
            r.stop()
        with self._sub_lock:
            self._subs.clear()
        self.pool.shutdown(wait=False, cancel_futures=True)
