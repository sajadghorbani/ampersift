"""The control API (app/control): the WebSocket protocol, the JSON encoding, the JSON-RPC session over the ``ampersift`` module, the server's security
(token, origin, lock-out, read-only, limits) and the client - against simulated sources only, over loopback sockets."""
import json
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pytest

pytest.importorskip("PyQt6")

from ui_harness import get_app, make_ctx  # noqa: E402
from app import launch, main  # noqa: E402
from app.control import ControlOptions, ControlServer, client, codec, describe, rpc, token_problem, wsproto  # noqa: E402
from app.devices.scope import ScopeFrame  # noqa: E402
from app.devices.specs import KIND_SCOPE, SourceSpec  # noqa: E402
from app.scripting import runtime  # noqa: E402
from app.scripting.host import host_for  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "secret-token-123"


@pytest.fixture(scope="module")
def app():
    return get_app()


def pump_until(app, cond, timeout=15.0):
    end = time.time() + timeout
    while time.time() < end:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return False


# ===================================================================================================== the WebSocket protocol
def pair():
    a, b = socket.socketpair()
    return wsproto.WebSocket(a, True), wsproto.WebSocket(b, False)


def test_the_accept_key_is_the_one_of_the_rfc():
    assert wsproto.accept_key("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="


@pytest.mark.parametrize("n", [0, 5, 125, 126, 300, 65535, 65536, 300000])
def test_messages_of_every_length_cross_in_both_directions(n):
    cl, sv = pair()
    text = "é" * n
    sender = threading.Thread(target=lambda: cl.send(text))
    sender.start()
    assert sv.recv() == text
    sender.join()
    blob = bytes(range(256)) * (n // 256 + 1)
    sender = threading.Thread(target=lambda: sv.send(blob[:n]))
    sender.start()
    assert cl.recv() == blob[:n]
    sender.join()
    cl.close()
    sv.close()


def test_a_fragmented_message_is_put_together_and_pings_are_answered():
    cl, sv = pair()
    wsproto.write_frame(cl.sock, wsproto.OP_TEXT, b"Hel", mask=True, fin=False)
    wsproto.write_frame(cl.sock, wsproto.OP_PING, b"are you there", mask=True)
    wsproto.write_frame(cl.sock, wsproto.OP_CONT, b"lo ", mask=True, fin=False)
    wsproto.write_frame(cl.sock, wsproto.OP_CONT, "wörld".encode(), mask=True)
    assert sv.recv() == "Hello wörld"
    fin, opcode, payload, masked = wsproto.read_frame(cl.sock, 1000)                          # (the pong came back, unmasked)
    assert (fin, opcode, payload, masked) == (True, wsproto.OP_PONG, b"are you there", False)
    cl.close()
    sv.close()


def test_close_frames_are_answered_and_end_the_receive():
    cl, sv = pair()
    cl.close(1000, "bye")
    with pytest.raises(wsproto.Closed) as e:
        sv.recv()
    assert e.value.code == 1000 and e.value.reason == "bye" and sv.closed
    sv.close()


@pytest.mark.parametrize("what", ["unmasked", "too_big", "control_fragmented", "continuation_alone", "bad_opcode", "extension", "bad_utf8"])
def test_a_peer_that_breaks_the_protocol_is_refused_and_closed(what):
    a, b = socket.socketpair()
    sv = wsproto.WebSocket(b, False, max_size=1000)
    if what == "unmasked":
        wsproto.write_frame(a, wsproto.OP_TEXT, b"hi", mask=False)
    elif what == "too_big":
        wsproto.write_frame(a, wsproto.OP_TEXT, b"x" * 2000, mask=True)
    elif what == "control_fragmented":
        wsproto.write_frame(a, wsproto.OP_PING, b"x", mask=True, fin=False)
    elif what == "continuation_alone":
        wsproto.write_frame(a, wsproto.OP_CONT, b"x", mask=True)
    elif what == "bad_opcode":
        wsproto.write_frame(a, 0x3, b"x", mask=True)
    elif what == "extension":
        a.sendall(bytes([0x80 | 0x40 | wsproto.OP_TEXT, 0x80 | 1]) + b"\x00\x00\x00\x00" + b"x")
    else:
        wsproto.write_frame(a, wsproto.OP_TEXT, b"\xff\xfe", mask=True)
    with pytest.raises(wsproto.WsError) as e:
        sv.recv()
    assert e.value.code in (1002, 1007, 1009) and sv.closed
    a.close()


def test_the_handshake_checks_what_it_must():
    a, b = socket.socketpair()
    good = {"upgrade": "websocket", "connection": "keep-alive, Upgrade", "sec-websocket-key": "dGhlIHNhbXBsZSBub25jZQ==", "sec-websocket-version": "13"}
    with pytest.raises(wsproto.WsError) as e:
        wsproto.accept(b, dict(good, upgrade="h2c"))
    assert e.value.code == 400
    with pytest.raises(wsproto.WsError) as e:
        wsproto.accept(b, dict(good, **{"sec-websocket-version": "8"}))
    assert e.value.code == 426
    ws = wsproto.accept(b, good)
    head, _headers = wsproto.read_http_head(a)
    assert head.startswith("HTTP/1.1 101") and _headers["sec-websocket-accept"] == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="
    ws.close()
    a.close()


# ===================================================================================================== the JSON encoding
def make_encoder():
    return codec.Encoder(rpc.is_facade_object)


def test_plain_values_arrays_frames_and_dataclasses_are_encoded_and_decoded():
    enc = make_encoder()
    assert enc.encode({"a": 1, "b": [1.5, None, "x", True], "n": np.float32(2.5), "i": np.int64(7), "t": (1, 2)}) == {"a": 1, "b": [1.5, None, "x", True],
                                                                                                                       "n": 2.5, "i": 7, "t": [1, 2]}
    assert enc.encode([float("nan"), float("inf"), -float("inf")]) == [None, None, None]                  # (JSON has no such numbers)
    assert enc.encode(Path("a/b")) == str(Path("a/b")) and enc.encode(b"\x00\x01") == {"$bytes": "AAE="}
    arr = np.arange(12, dtype=np.float32).reshape(3, 4)
    back = codec.decode(enc.encode(arr), enc.handle)
    assert back.dtype == np.float32 and back.shape == (3, 4) and np.array_equal(back, arr)
    big = np.linspace(0, 1, 5000)
    assert np.array_equal(codec.decode(json.loads(json.dumps(enc.encode(big))), enc.handle), big)
    frame = ScopeFrame(t_ns=5, sample_rate=1e6, trigger_index=3, channels={"CH1": np.arange(10, dtype=np.float32)}, seq=9)
    encoded = enc.encode(frame)
    assert "$frame" in encoded and encoded["$frame"]["seq"] == 9
    got = codec.decode(json.loads(json.dumps(encoded)), enc.handle)
    assert isinstance(got, ScopeFrame) and got.seq == 9 and got.sample_rate == 1e6 and np.array_equal(got.channels["CH1"], frame.channels["CH1"])
    from app.scripting.workspace import PanelInfo
    assert enc.encode(PanelInfo("p1", "eye", "Eye", "Tab")) == {"id": "p1", "type": "eye", "title": "Eye", "tab": "Tab"}


def test_what_cannot_be_encoded_or_decoded_is_refused_with_a_reason():
    enc = make_encoder()
    with pytest.raises(codec.CodecError, match="cannot send a object"):
        enc.encode(object())
    deep = []
    cur = deep
    for _ in range(20):
        cur.append([])
        cur = cur[0]
    with pytest.raises(codec.CodecError, match="nested too deeply"):
        enc.encode(deep)
    with pytest.raises(codec.CodecError, match="no handle 5"):
        codec.decode({"$handle": 5}, enc.handle)
    with pytest.raises(codec.CodecError, match="bad \\$ndarray"):
        codec.decode({"$ndarray": {"dtype": "float32", "shape": [2], "data": "AAAA"}}, enc.handle)
    with pytest.raises(codec.CodecError, match="unsupported dtype"):
        codec.decode({"$ndarray": {"dtype": "object", "shape": [1], "data": ""}}, enc.handle)
    with pytest.raises(codec.CodecError, match="bad \\$frame"):
        codec.decode({"$frame": {"nothing": 1}}, enc.handle)


def test_handles_are_numbered_once_released_and_limited():
    from app.scripting.eyes import Eye
    from app.analysis.eye import EyeAccumulator
    enc = codec.Encoder(rpc.is_facade_object, max_handles=3)
    eye = Eye(EyeAccumulator(), "CH1", None)
    h = enc.encode(eye)
    assert h["$handle"] == 1 and h["type"] == "Eye" and h["members"]["metrics"] == "method" and h["members"]["frames"] == "property"
    assert enc.encode(eye)["$handle"] == 1 and enc.handle(1) is eye and enc.count() == 1                         # (the same object, the same handle)
    others = [enc.encode(Eye(EyeAccumulator(), "CH1", None)) for _ in range(2)]
    assert [o["$handle"] for o in others] == [2, 3]
    with pytest.raises(codec.CodecError, match="too many handles"):
        enc.encode(Eye(EyeAccumulator(), "CH1", None))
    assert enc.release(2) and not enc.release(2) and enc.count() == 2
    with pytest.raises(KeyError):
        enc.handle(2)
    assert enc.encode(Eye(EyeAccumulator(), "CH1", None))["$handle"] == 4                                        # (numbers are not reused)


# ===================================================================================================== the JSON-RPC session
@pytest.fixture
def session(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=1, connect=True)
    sent = []
    s = rpc.Session(host_for(ctx), sent.append, read_only=False, name="test")
    s.run.adopt_current_thread()
    s.sent = sent
    yield ctx, s
    s.run.release_current_thread()
    s.close()
    runtime.stop_all(3.0)
    ctx.shutdown()


def test_params_are_positional_keyword_or_args_and_kwargs():
    assert rpc.split_params(None) == ([], {}) and rpc.split_params([1, 2]) == ([1, 2], {}) and rpc.split_params({"a": 1}) == ([], {"a": 1})
    assert rpc.split_params({"args": [1], "kwargs": {"b": 2}}) == ([1], {"b": 2}) and rpc.split_params({"args": [1]}) == ([1], {})
    assert rpc.split_params({"args": "text"}) == ([], {"args": "text"})                                            # (a keyword called args)
    with pytest.raises(rpc.RpcError) as e:
        rpc.split_params(5)
    assert e.value.code == rpc.INVALID_PARAMS


def test_a_session_calls_functions_namespaces_and_handles(app, session):
    ctx, s = session
    names = s.invoke("devices", [])
    assert [d["type"] for d in names] == ["PowerSource", "Uart"] and "state" in names[0]["members"]
    h = s.invoke("ppk2", ["PPK A"])
    assert h["type"] == "PowerSource" and s.invoke(f"@{h['$handle']}.name", []) == "PPK A"                           # (a property)
    assert s.invoke(f"@{h['$handle']}.id", []).startswith("ppk2-")
    assert s.invoke("rpc.ping", []) == "pong" and s.invoke("now", []) > 0
    with pytest.raises(runtime.ScriptError, match="no application window"):
        s.invoke("workspace.tabs", [])
    ch = s.invoke("channel", ["PPK A · I"])
    time.sleep(0.5)
    assert ch["type"] == "Channel" and isinstance(s.invoke(f"@{ch['$handle']}.latest", []), float)
    stats = s.invoke(f"@{h['$handle']}.stats", {"seconds": 0.3})
    assert stats["mean"] > 0 and "max" in stats


def test_unknown_and_blocked_names_and_bad_arguments_are_errors_with_codes(app, session):
    ctx, s = session
    for name in ("nothing", "context", "manager", "call_gui", "thread", "log", "workspace.nothing", "workspace.Plot", "devices.x", "Channel", "ScriptError", "__all__",
                 "sweep.run.x", "workspace._window"):
        with pytest.raises(rpc.RpcError) as e:
            s.invoke(name, [])
        assert e.value.code == rpc.METHOD_NOT_FOUND, name
    with pytest.raises(rpc.RpcError) as e:
        s.invoke("@99.name", [])
    assert e.value.code == rpc.INVALID_PARAMS and "no handle '99'" in e.value.message
    h = s.invoke("ppk2", ["PPK A"])["$handle"]
    for call, code in ((f"@{h}.nothing", rpc.METHOD_NOT_FOUND), (f"@{h}._wrap", rpc.METHOD_NOT_FOUND), (f"@{h}.name", None)):
        if code is None:
            assert s.invoke(call, []) == "PPK A"
            with pytest.raises(rpc.RpcError) as e:
                s.invoke(call, [1])
            assert e.value.code == rpc.INVALID_PARAMS and "property" in e.value.message
        else:
            with pytest.raises(rpc.RpcError) as e:
                s.invoke(call, [])
            assert e.value.code == code
    with pytest.raises(rpc.RpcError) as e:
        s.invoke("rpc.nothing", [])
    assert e.value.code == rpc.METHOD_NOT_FOUND


def test_errors_of_the_application_get_their_own_codes_and_data(app, session):
    ctx, s = session
    err = rpc.error_object(runtime.DeviceError("the scope is off", "Switch it on."))
    assert err["code"] == rpc.APP_ERROR and err["data"] == {"type": "DeviceError", "message": "the scope is off", "hint": "Switch it on."}
    assert rpc.error_object(runtime.ScriptError("no"))["data"]["type"] == "ScriptError"
    assert rpc.error_object(TimeoutError("no frame"))["code"] == rpc.TIMEOUT
    assert rpc.error_object(runtime.ScriptStopped())["code"] == rpc.STOPPED
    assert rpc.error_object(TypeError("bad arguments"))["code"] == rpc.INVALID_PARAMS
    assert rpc.error_object(ValueError("odd"))["code"] == rpc.INTERNAL_ERROR
    with pytest.raises(runtime.DeviceError, match="no .*named"):
        s.invoke("scope", ["nothing"])
    with pytest.raises(TypeError):
        s.invoke("scope", [1, 2, 3, 4, 5])


def test_a_read_only_session_may_look_but_not_change_anything(app, session):
    ctx, s = session
    ro = rpc.Session(host_for(ctx), lambda m: None, read_only=True, name="ro")
    ro.run.adopt_current_thread()
    try:
        assert len(ro.invoke("devices", [])) == 2 and ro.invoke("rpc.info", [])["read_only"] is True
        h = ro.invoke("ppk2", ["PPK A"])["$handle"]
        assert ro.invoke(f"@{h}.name", []) == "PPK A"
        ro.invoke(f"@{h}.stats", {"seconds": 0.2})                                                      # (a reading is allowed, whatever it returns)
        for call in ("add_device", "remove_device", "marker", "connect_all", "sweep.run", "workspace.add_panel", "rpc.run_script", "rpc.stop_script"):
            with pytest.raises(rpc.RpcError) as e:
                ro.invoke(call, [])
            assert e.value.code == rpc.READ_ONLY, call
        for call in (f"@{h}.set_voltage", f"@{h}.disconnect", f"@{h}.remove", f"@{h}.configure"):
            with pytest.raises(rpc.RpcError) as e:
                ro.invoke(call, [3.3])
            assert e.value.code == rpc.READ_ONLY, call
    finally:
        ro.run.release_current_thread()
        s.run.adopt_current_thread()
        ro.close()


def test_a_remote_script_runs_streams_its_output_and_can_be_stopped(app, session):
    ctx, s = session
    r = s.invoke("rpc.run_script", {"source": "import ampersift as ap\nprint('hello', ap.args()[1:])\nap.log('x')\n", "args": ["a", 3]})
    assert r == {"run": 1} and pump_until(app, lambda: s._scripts[1].state == "finished")
    events = [m["params"] for m in s.sent if m.get("method") == "rpc.notify" and m["params"].get("topic") == "script"]
    text = "".join(e.get("text", "") for e in events if e.get("event") == "output")
    assert "hello ['a', '3']" in text and [e["state"] for e in events if e["event"] == "state"] == ["running", "finished"]
    status = s.invoke("rpc.script_status", [1])
    assert status["state"] == "finished" and "hello" in status["stdout"] and "failure" not in status
    s.invoke("rpc.run_script", ["import ampersift as ap\nraise ValueError('nope')\n"])
    assert pump_until(app, lambda: s._scripts[2].state == "error")
    assert s.invoke("rpc.script_status", [2])["failure"]["type"] == "ValueError" and "nope" in s.invoke("rpc.script_status", [2])["failure"]["traceback"]
    s.invoke("rpc.run_script", ["import ampersift as ap\nwhile True:\n    ap.sleep(0.05)\n"])
    assert s.invoke("rpc.stop_script", [3]) is True and pump_until(app, lambda: s._scripts[3].state == "stopped")
    with pytest.raises(rpc.RpcError) as e:
        s.invoke("rpc.run_script", ["def f(:\n"])
    assert e.value.code == rpc.INVALID_PARAMS and e.value.data["line"] == 1
    with pytest.raises(rpc.RpcError, match="no script 9"):
        s.invoke("rpc.script_status", [9])


def test_subscriptions_push_channel_values_events_and_scope_frames(app, session):
    ctx, s = session
    sc = s.invoke("add_device", {"kind": "scope", "simulated": True, "connect": True})
    sub = s.invoke("rpc.subscribe", {"topic": "channel", "channel": "PPK A · I", "rate": 20})
    assert sub["sub"] == 1 and sub["topic"] == "channel"
    frames = s.invoke("rpc.subscribe", {"topic": "frame", "device": {"$handle": sc["$handle"]}, "measure": ["freq"], "rate": 20})
    s.invoke("rpc.subscribe", {"topic": "events", "rate": 20})
    s.invoke("marker", ["hello"])
    s.invoke(f"@{sc['$handle']}.run", [])

    def got(topic):
        return [m["params"] for m in s.sent if m.get("method") == "rpc.notify" and m["params"].get("topic") == topic]
    assert pump_until(app, lambda: got("channel") and got("frame") and got("events"), 15)
    c = got("channel")[0]
    assert c["sub"] == sub["sub"] and c["channel"] == "PPK A · I" and c["unit"] == "A" and isinstance(c["value"], float)
    f = got("frame")[0]
    assert f["sub"] == frames["sub"] and f["measure"]["CH1"]["freq"] == pytest.approx(1000.0, rel=0.05) and "frame" not in f
    assert got("events")[0]["event"]["label"] == "hello"
    assert s.invoke("rpc.unsubscribe", [sub["sub"]]) is True and s.invoke("rpc.unsubscribe", [sub["sub"]]) is False
    for bad, text in (({"topic": "nothing"}, "unknown topic"), ({"topic": "channel"}, "channel=")):
        with pytest.raises(rpc.RpcError, match=text):
            s.invoke("rpc.subscribe", bad)
    s.invoke(f"@{sc['$handle']}.stop", [])


def test_the_methods_list_names_the_functions_and_namespaces_but_not_the_raw_access(app, session):
    ctx, s = session
    m = s.invoke("rpc.methods", [])
    assert "devices" in m["functions"] and "eye" in m["functions"] and not {"context", "manager", "call_gui", "thread"} & set(m["functions"])
    assert "panel" in m["namespaces"]["workspace"] and "eye" in m["namespaces"]["workspace"] and set(m["namespaces"]) >= {"sweep", "recording", "export"}
    info = s.invoke("rpc.info", [])
    assert info["app"] == "Ampersift" and info["protocol"] == rpc.PROTOCOL and info["read_only"] is False


def test_every_name_of_the_read_only_lists_exists_in_the_facade():
    """A renamed or removed call must not leave a stale name in READ_FUNCTIONS / READ_METHODS (it would silently stop being allowed)."""
    known = rpc.facade_methods()
    functions = set(known["functions"]) | {f"{ns}.{n}" for ns, names in known["namespaces"].items() for n in names}
    assert sorted(rpc.READ_FUNCTIONS - functions) == []
    classes, todo = set(), list(rpc.FACADE_CLASSES)
    while todo:
        cls = todo.pop()
        if cls not in classes:
            classes.add(cls)
            todo.extend(cls.__subclasses__())
    methods = {name for cls in classes for name in codec.members(cls)}
    assert sorted(rpc.READ_METHODS - methods) == []


def test_messages_are_parsed_and_answered_on_the_pool(app, session):
    ctx, s = session
    s.handle_message("not json")
    s.handle_message(json.dumps([1, 2]))
    s.handle_message(json.dumps({"id": 4}))
    assert [m["error"]["code"] for m in s.sent] == [rpc.PARSE_ERROR, rpc.INVALID_REQUEST, rpc.INVALID_REQUEST] and s.sent[2]["id"] == 4
    s.handle_message(json.dumps({"jsonrpc": "2.0", "id": 5, "method": "rpc.ping"}))
    s.handle_message(json.dumps({"jsonrpc": "2.0", "id": 6, "method": "nothing"}))
    s.handle_message(json.dumps({"jsonrpc": "2.0", "method": "rpc.ping"}))                          # (a notification: no answer)
    assert pump_until(app, lambda: len(s.sent) >= 5)
    time.sleep(0.2)
    byid = {m.get("id"): m for m in s.sent[3:]}
    assert byid[5]["result"] == "pong" and byid[6]["error"]["code"] == rpc.METHOD_NOT_FOUND and len(s.sent) == 5


def test_closing_a_session_stops_what_a_call_is_waiting_for(app, session):
    ctx, s = session
    s.handle_message(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "sleep", "params": [60]}))                 # (a call that waits)
    time.sleep(0.4)
    assert not [m for m in s.sent if m.get("id") == 2]
    s.close()
    assert s.run.stop_event.is_set() and not s.run.alive
    assert pump_until(app, lambda: True)
    assert all(m.get("id") != 2 for m in s.sent)                                                    # (nothing is sent after the end)


# ===================================================================================================== the server
class Served:
    """A control server on a free loopback port over a context with a simulated PPK2, UART and scope; ``call`` runs client code on a thread while this
    thread keeps Qt's event loop going (the calls that touch the interface are carried to it)."""

    def __init__(self, app, tmp_path, **opts):
        self.app = app
        self.ctx = make_ctx(tmp_path, n_ppk=1, n_uart=1, connect=True)
        self.ctx.manager.add(SourceSpec.new(KIND_SCOPE, "Sim Scope", simulated=True, fps=30.0))
        self.ctx.sources_changed.emit()
        self.server = ControlServer(host_for(self.ctx), ControlOptions(port=0, token=opts.pop("token", TOKEN), **opts))
        self.server.start()
        self.url = f"ws://127.0.0.1:{self.server.port}/"

    def call(self, fn, timeout=60.0):
        with ThreadPoolExecutor(1) as pool:
            fut = pool.submit(fn)
            assert pump_until(self.app, fut.done, timeout), "the client call did not finish"
            return fut.result()

    def close(self):
        self.server.stop()
        runtime.stop_all(3.0)
        self.ctx.shutdown()


@pytest.fixture
def served(app, tmp_path):
    s = Served(app, tmp_path)
    yield s
    s.close()


def raw_get(port, text, timeout=5):
    sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    sock.sendall(text.encode("latin-1"))
    out = b""
    try:
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            out += chunk
    except OSError:
        pass
    sock.close()
    return out.decode("latin-1", "replace")


def test_the_token_is_checked_in_the_header_the_url_or_the_first_message(app, served):
    def attempts():
        out = {}
        with client.connect(served.url, TOKEN) as ap:
            out["header"] = ap.call("rpc.ping")
        with client.connect(served.url + "?token=" + TOKEN) as ap:
            out["query"] = ap.call("rpc.ping")
        with client.connect(served.url, TOKEN, via="message") as ap:
            out["message"] = ap.call("rpc.ping")
        for label, url, token in (("wrong header", served.url, "wrong-token-1"), ("wrong query", served.url + "?token=wrong-token-2", "")):
            try:
                client.connect(url, token)
                out[label] = "connected"
            except wsproto.WsError as exc:
                out[label] = str(exc)
        try:
            ap = client.connect(served.url, "wrong-token-3", via="message")
            out["wrong message"] = ap.call("rpc.ping")
        except Exception as exc:                                                            # noqa: BLE001
            out["wrong message"] = type(exc).__name__
        return out
    got = served.call(attempts)
    assert got["header"] == got["query"] == got["message"] == "pong"
    assert "401 Unauthorized" in got["wrong header"] and "401 Unauthorized" in got["wrong query"] and got["wrong message"] in ("ConnectionError", "RemoteError")


def test_five_wrong_tokens_lock_an_address_out_for_a_while(app, tmp_path, monkeypatch):
    from app.control import server as srv
    monkeypatch.setattr(srv, "AUTH_DELAY_S", 0.0)
    s = Served(app, tmp_path)
    try:
        def go():
            codes = []
            for i in range(7):
                try:
                    client.connect(s.url, f"wrong-token-{i}")
                    codes.append("ok")
                except wsproto.WsError as exc:
                    codes.append(str(exc).split(": ")[-1])
            try:
                client.connect(s.url, TOKEN)
                codes.append("ok")
            except wsproto.WsError as exc:                                                  # (even the right token waits while the address is locked out)
                codes.append(str(exc).split(": ")[-1])
            return codes
        codes = s.call(go)
        assert codes[:5] == ["HTTP/1.1 401 Unauthorized"] * 5 and codes[5:] == ["HTTP/1.1 429 Too Many Requests"] * 3
    finally:
        s.close()


def test_other_websites_cannot_use_the_server_and_plain_requests_get_a_hint(app, served):
    port = served.server.port
    head = f"GET /?token={TOKEN} HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
    assert "403 Forbidden" in raw_get(port, head + "Origin: https://evil.example\r\n\r\n")
    assert "101 Switching Protocols" in raw_get(port, head + "Origin: http://localhost:3000\r\n\r\n", timeout=1)                     # (this computer's pages are fine)
    assert "426 Upgrade Required" in raw_get(port, "GET / HTTP/1.1\r\nHost: x\r\n\r\n")
    assert "405 Method Not Allowed" in raw_get(port, "POST / HTTP/1.1\r\nHost: x\r\n\r\n")
    assert rpc.UNAUTHORISED == -32004
    from app.control import server as srv
    assert srv.origin_allowed("http://localhost:8080", ()) and srv.origin_allowed("http://127.0.0.1", ()) and srv.origin_allowed("https://[::1]:1", ())
    assert not srv.origin_allowed("https://evil.example", ()) and srv.origin_allowed("https://app.example", ("https://app.example",))
    assert srv.origin_allowed("https://anything.example", ("*",))


def test_an_allowed_origin_connects_and_the_connection_limit_holds(app, tmp_path):
    s = Served(app, tmp_path, origins=("https://app.example",), max_connections=2)
    try:
        port = s.server.port
        ok = f"GET /?token={TOKEN} HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
        assert "101 Switching Protocols" in raw_get(port, ok + "Origin: https://app.example\r\n\r\n", timeout=1)

        def go():
            a, b = client.connect(s.url, TOKEN), client.connect(s.url, TOKEN)
            time.sleep(0.3)
            try:
                client.connect(s.url, TOKEN)
                third = "connected"
            except wsproto.WsError as exc:
                third = str(exc)
            a.close()
            b.close()
            return third
        assert "503 Service Unavailable" in s.call(go)
    finally:
        s.close()


def test_a_message_over_the_limit_closes_the_connection(app, tmp_path):
    s = Served(app, tmp_path, max_message=2000)
    try:
        def go():
            ap = client.connect(s.url, TOKEN)
            try:
                ap.call("rpc.ping", "x" * 5000, _timeout=5)
            except ConnectionError:
                return "closed"
            return "answered"
        assert s.call(go) == "closed"
    finally:
        s.close()


def test_the_client_calls_devices_through_handles_and_gets_arrays_frames_and_errors(app, served):
    def go():
        with client.connect(served.url, TOKEN) as ap:
            out = {}
            out["info"] = ap.server_info()
            devs = ap.devices()
            out["names"] = [d.name for d in devs]
            ppk = ap.ppk2("PPK A")
            out["repr"] = repr(ppk)
            out["kind"], out["state"] = ppk.kind, ppk.state
            time.sleep(0.8)
            out["mean"] = ppk.stats(seconds=0.4)["mean"]
            out["member_error"] = None
            try:
                ppk.nothing
            except AttributeError as exc:
                out["member_error"] = str(exc)
            try:
                ppk.name = "x"
            except AttributeError as exc:
                out["readonly"] = str(exc)
            scope = ap.scope("Sim Scope")
            scope.run()
            frame = scope.wait_frame(timeout=10)
            out["frame"] = (type(frame).__name__, sorted(frame.channels), frame.channels["CH1"].shape, frame.channels["CH1"].dtype.name)
            out["measure"] = scope.measure("CH1", ["freq"], frame=frame)["freq"]
            eye = scope.eye(n=3, channel="CH1")
            out["eye"] = (round(eye.metrics()["bit_rate"]), eye.density(0.5).shape, eye.frames)
            out["devices_again_same_handle"] = ap.device("PPK A") == ppk
            try:
                ap.device("nothing")
            except client.RemoteError as exc:
                out["error"] = (exc.type, exc.code, "nothing" in str(exc))
            try:
                ap.context()
            except client.RemoteError as exc:
                out["blocked"] = exc.code
            try:
                ap.scope("a", "b", "c", "d")
            except client.RemoteError as exc:
                out["badargs"] = exc.code
            ppk.release()
            try:
                ppk.state
            except client.RemoteError as exc:
                out["released"] = exc.code
            out["methods"] = "eye" in ap.methods()["functions"]
            scope.stop()
            return out
    r = served.call(go)
    assert r["info"]["app"] == "Ampersift" and r["names"] == ["PPK A", "UART A", "Sim Scope"] and r["repr"].startswith("<remote <PowerSource 'PPK A'")
    assert r["kind"] == "ppk2" and r["state"] == "running" and r["mean"] > 0 and "has no member 'nothing'" in r["member_error"] and "read-only" in r["readonly"]
    assert r["frame"] == ("Frame", ["CH1", "CH2"], (5000,), "float32") and r["measure"] == pytest.approx(1000.0, rel=0.05)
    assert r["eye"][0] == pytest.approx(2000, rel=0.03) and r["eye"][1] == (180, 240) and r["eye"][2] == 3
    assert r["devices_again_same_handle"] is True and r["error"] == ("DeviceError", rpc.APP_ERROR, True)
    assert r["blocked"] == rpc.METHOD_NOT_FOUND and r["badargs"] == rpc.INVALID_PARAMS and r["released"] == rpc.INVALID_PARAMS and r["methods"] is True


def test_the_client_subscribes_runs_scripts_and_sees_the_connection_end(app, served):
    def go():
        out = {}
        ap = client.connect(served.url, TOKEN)
        seen = []
        sub = ap.subscribe("channel", callback=seen.append, channel="PPK A · I", rate=20)
        queued = ap.subscribe("channel", channel="PPK A · I", rate=20)
        time.sleep(0.8)
        out["pushed"] = len(seen) > 0 and seen[0]["sub"] == sub.id and queued.get(timeout=2)["sub"] == queued.id
        sub.close()
        n = len(seen)
        time.sleep(0.4)
        out["stopped"] = len(seen) - n <= 1
        chunks = []
        job = ap.run_script("import ampersift as ap\nprint('from the script', ap.args()[1:])\n", args=["x"], on_output=lambda stream, text: chunks.append((stream, text)))
        out["finished"] = job.wait(15)
        out["state"], out["output"], out["chunks"] = job.state, job.output, bool(chunks)
        bad = ap.run_script("import ampersift as ap\nraise KeyError('k')\n")
        bad.wait(15)
        try:
            bad.raise_for_failure()
        except client.RemoteError as exc:
            out["failure"] = (exc.type, bad.state)
        loop = ap.run_script("import ampersift as ap\nwhile True:\n    ap.sleep(0.05)\n")
        time.sleep(0.5)
        loop.stop()
        out["stopped_script"] = (loop.wait(15), loop.state)
        try:
            ap.call("sleep", 5, _timeout=0.2)
        except TimeoutError as exc:
            out["timeout"] = "no answer" in str(exc)
        ap.close()
        try:
            ap.call("rpc.ping")
        except ConnectionError:
            out["closed"] = True
        return out
    r = served.call(go)
    assert r["pushed"] and r["stopped"] and r["finished"] and r["state"] == "finished" and r["chunks"]
    assert r["output"] == "from the script ['x']\n" and r["failure"] == ("KeyError", "error") and r["stopped_script"] == (True, "stopped")
    assert r.get("timeout") is True and r["closed"] is True


def test_a_read_only_server_lets_the_client_look_and_not_touch(app, tmp_path):
    s = Served(app, tmp_path, read_only=True)
    try:
        def go():
            with client.connect(s.url, TOKEN) as ap:
                out = {"names": [d.name for d in ap.devices()], "info": ap.server_info()["read_only"]}
                ppk = ap.ppk2("PPK A")
                out["name"] = ppk.name
                for label, fn in (("add", lambda: ap.add_device("psu", simulated=True)), ("marker", lambda: ap.marker("x")),
                                  ("set", lambda: ppk.set_voltage(3.3)), ("script", lambda: ap.run_script("print(1)"))):
                    try:
                        fn()
                        out[label] = "allowed"
                    except client.RemoteError as exc:
                        out[label] = exc.code
                return out
        r = s.call(go)
        assert r["names"] == ["PPK A", "UART A", "Sim Scope"] and r["info"] is True and r["name"] == "PPK A"
        assert [r[k] for k in ("add", "marker", "set", "script")] == [rpc.READ_ONLY] * 4
    finally:
        s.close()


def test_two_connections_have_their_own_handles_and_options_and_a_long_call_does_not_block_the_next(app, served):
    def go():
        a, b = client.connect(served.url, TOKEN), client.connect(served.url, TOKEN)
        ha, hb = a.ppk2("PPK A"), b.ppk2("PPK A")
        out = {"same_number": ha._number == hb._number, "same_device": ha.id == hb.id}
        a.auto_connect(False)
        out["options"] = (a.auto_connect(), b.auto_connect())
        scope = a.scope("Sim Scope")
        t0 = time.time()
        waiter = ThreadPoolExecutor(1).submit(lambda: a.call("rpc.ping") and scope.wait_frame(timeout=3))     # (a long call on a: not started, so it waits)
        out["quick"] = a.call("rpc.ping") == "pong" and (time.time() - t0) < 2.0
        try:
            waiter.result(timeout=20)
        except Exception as exc:                                                            # noqa: BLE001
            out["wait_error"] = type(exc).__name__
        a.close()
        b.close()
        return out
    r = served.call(go)
    assert r["same_number"] is True and r["same_device"] is True and r["options"] == (False, True) and r["quick"] is True
    assert r.get("wait_error") in ("RemoteError", None)


def test_a_dropped_connection_stops_its_remote_script(app, served):
    def go():
        ap = client.connect(served.url, TOKEN)
        ap.run_script("import ampersift as ap\nwhile True:\n    ap.sleep(0.05)\n")
        time.sleep(0.5)
        ap.close()
    served.call(go)
    assert pump_until(app, lambda: served.server.connections == 0, 10)
    assert pump_until(app, lambda: not any(r.name.startswith("remote-") for r in runtime.active_runs()), 10)


# ===================================================================================================== options and the command line
def test_tokens_are_checked_and_described_and_options_validated(tmp_path):
    assert token_problem("short") and "token" in token_problem("short") and token_problem("long-enough-token") == ""
    with pytest.raises(ValueError, match="token"):
        ControlServer(None, ControlOptions(port=0, token="abc"))
    with pytest.raises(ValueError, match="together"):
        ControlServer(None, ControlOptions(port=0, token="long-enough-token", cert="x.pem"))
    class Fake:
        generated_token, tls, port = "abc", None, 1234
        opts = ControlOptions(read_only=True, host="0.0.0.0")
        def urls(self): return ["ws://10.0.0.5:1234/"]
        def warnings(self): return ["Not encrypted"]
    lines = describe(Fake())
    assert lines[0].startswith("Control API") and "ws://10.0.0.5:1234/" in lines[1] and any("token: abc" in x for x in lines) and any("read-only" in x for x in lines)
    assert any("warning: Not encrypted" in x for x in lines)


def parse(*argv):
    return main.parse_args(list(argv))


def test_the_api_options_are_parsed_combined_and_checked(tmp_path, monkeypatch):
    assert launch.control_options(parse()) is None and launch.problems(parse("--api")) == []
    o = launch.control_options(parse("--api", "--api-token", "long-enough-token"))
    assert (o.port, o.host, o.token, o.read_only, o.origins) == (8766, "127.0.0.1", "long-enough-token", False, ())
    o = launch.control_options(parse("--api", "9000", "--api-host", "0.0.0.0", "--api-read-only", "--api-origin", "https://a", "--api-origin", "https://b"))
    assert (o.port, o.host, o.read_only, o.origins, o.token) == (9000, "0.0.0.0", True, ("https://a", "https://b"), "")
    assert launch.control_options(parse("--serve")).port == 8766
    f = tmp_path / "token.txt"
    f.write_text("a-token-from-a-file\nsecond line\n")
    assert launch.control_options(parse("--api", "--api-token-file", str(f))).token == "a-token-from-a-file"
    monkeypatch.setenv("AMPERSIFT_API_TOKEN", "a-token-from-the-env")
    assert launch.control_options(parse("--api")).token == "a-token-from-the-env"
    assert launch.control_options(parse("--api", "--api-token", "the-argument-wins")).token == "the-argument-wins"
    monkeypatch.delenv("AMPERSIFT_API_TOKEN")
    for argv, text in ((("--api", "--api-token", "short"), "token"), (("--api", "--api-token-file", str(tmp_path / "none")), "cannot read"),
                       (("--api", "--api-cert", "a.pem"), "together"), (("--api", "--api-cert", "a.pem", "--api-key", "b.pem"), "file not found"),
                       (("--api", "70000"), "between 0 and 65535")):
        with pytest.raises(ValueError, match=text):
            launch.control_options(parse(*argv))
    cases = ((("--api-read-only",), "need --api"), (("--api-token", "x"), "need --api"), (("--serve", "--tab", "scope"), "--serve has no window"),
             (("--serve", "--panel", "eye"), "--serve has no window"), (("--serve", "--web"), "--serve has no window"), (("--serve", "--timeout", "5"), "--serve has no window"),
             (("--serve", "--run", "x.py"), "--serve has no window"))
    for argv, text in cases:
        assert any(text in line for line in launch.problems(parse(*argv))), argv
    assert launch.problems(parse("--api", "--tab", "scope")) == [] and launch.problems(parse("--api", "--run", "x.py")) == []


def test_tools_remote_control_starts_the_api_with_a_token_on_the_clipboard_and_stops_it(app, tmp_path, monkeypatch):
    from PyQt6 import QtWidgets
    from app.ui.main_window import MainWindow
    shown, asked = [], []
    monkeypatch.setattr(QtWidgets.QMessageBox, "exec", lambda self: shown.append(self.text()) or 0)
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", staticmethod(lambda *a, **k: asked.append(a[2]) or QtWidgets.QMessageBox.StandardButton.No))
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=0, connect=True)
    win = MainWindow(ctx, restore_workspace=False)
    try:
        assert win.control is None and win.a_api.text().startswith("Remote control")
        win.toggle_api()
        server = win.control
        assert server is not None and server.opts.host == "127.0.0.1" and server.opts.read_only is False
        token = QtWidgets.QApplication.clipboard().text()
        assert token == server.generated_token and not token_problem(token) and shown
        assert token in shown[0] and any(url in shown[0] for url in server.urls())
        with client.connect(server.urls()[0], token) as ap:                                          # (what the window started really answers)
            assert ap.server_info()["app"] == "Ampersift"
        win.toggle_api()                                                                             # (running: it offers to stop; "No" keeps it)
        assert win.control is server and asked and "Stop it?" in asked[-1]
        monkeypatch.setattr(QtWidgets.QMessageBox, "question", staticmethod(lambda *a, **k: QtWidgets.QMessageBox.StandardButton.Yes))
        win.toggle_api()
        assert win.control is None
        with pytest.raises(OSError):
            client.connect(server.urls()[0], token, timeout=2)
        win.toggle_api()
        second = win.control
        win.close()                                                                                  # (closing the window ends the API too)
        assert second is not None and win.control is None
    finally:
        win.stop_api()
        win.close()
        ctx.shutdown()


def test_serve_runs_the_api_without_a_window_and_a_client_drives_it(tmp_path):
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    proc = subprocess.Popen([sys.executable, "-m", "app", "--config-dir", str(tmp_path / "cfg"), "--serve", "--simulate", "--api", "0", "--api-token", TOKEN,
                             "--api-read-only"], cwd=str(ROOT), env=env, stderr=subprocess.PIPE, text=True)
    try:
        lines, url = [], None
        end = time.time() + 60
        while time.time() < end and url is None:
            line = proc.stderr.readline()
            if not line:
                break
            lines.append(line.strip())
            if "ws://" in line:
                url = line.strip()
        assert url and any("read-only" in x for x in lines[1:]) or url, lines
        with client.connect(url, TOKEN) as ap:
            assert ap.server_info()["read_only"] is True
            assert sorted(d.name for d in ap.devices()) == ["Sim PPK A", "Sim PPK B", "Sim UART A", "Sim UART B"]
            with pytest.raises(client.RemoteError) as e:
                ap.marker("no")
            assert e.value.code == rpc.READ_ONLY
    finally:
        proc.terminate()
        try:
            proc.wait(15)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_a_wrong_api_option_ends_the_command_with_exit_code_2(tmp_path):
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    for argv, text in ((("--api-read-only",), "need --api"), (("--serve", "--api-token", "short"), "token"), (("--serve", "--tab", "scope"), "--serve has no window")):
        p = subprocess.run([sys.executable, "-m", "app", "--config-dir", str(tmp_path / "cfg"), *argv], cwd=str(ROOT), env=env, capture_output=True, text=True,
                           timeout=120)
        assert p.returncode == 2 and text in p.stderr, (argv, p.stderr)
