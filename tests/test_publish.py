"""Publishing to Prometheus and MQTT: the snapshot and its text formats, the MQTT client against a fake broker, the scrape endpoint over real HTTP, the
``ampersift.publish`` functions and the ``--metrics`` / ``--mqtt`` options. Simulated devices only; the broker is a thread of this test on 127.0.0.1."""
import json
import os
import re
import socket
import struct
import subprocess
import sys
import textwrap
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

pytest.importorskip("PyQt6")


from app import launch, main  # noqa: E402
from app.core.events import KIND_MARKER, Event, EventStore  # noqa: E402
from app.publish import collector, mqtt  # noqa: E402
from app.scripting import install_module  # noqa: E402
from app.scripting.runtime import ScriptError  # noqa: E402
from test_capture import pump_until  # noqa: E402

ap = install_module()
ROOT = Path(__file__).resolve().parent.parent


# ===================================================================================================== a broker to talk to
class FakeBroker:
    """Accepts MQTT 3.1.1 connections, answers CONNECT with ``rc``, acknowledges QoS 1 and PINGREQ, and records what arrives."""

    def __init__(self, rc=0, port=0):
        self.rc = rc
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", port))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.connects = []
        self.messages = []                                               # (topic, payload, retain, qos)
        self.pings = 0
        self.disconnects = 0
        self.lock = threading.Lock()
        self.conns = []
        self.closing = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self.closing:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            self.conns.append(c)
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _serve(self, c):
        try:
            while True:
                kind, flags, body = mqtt.read_packet(c)
                if kind == mqtt.CONNECT:
                    self._connect(body)
                    c.sendall(bytes([0x20, 2, 0, self.rc]))
                    if self.rc:
                        return
                elif kind == mqtt.PUBLISH:
                    n = struct.unpack(">H", body[:2])[0]
                    topic, rest, qos = body[2:2 + n].decode(), body[2 + n:], (flags >> 1) & 3
                    if qos:
                        pid, rest = rest[:2], rest[2:]
                        c.sendall(bytes([0x40, 2]) + pid)
                    with self.lock:
                        self.messages.append((topic, rest, bool(flags & 1), qos))
                elif kind == mqtt.PINGREQ:
                    self.pings += 1
                    c.sendall(bytes([0xD0, 0]))
                elif kind == mqtt.DISCONNECT:
                    self.disconnects += 1
                    return
        except (mqtt.MqttError, OSError):
            pass

    def _connect(self, body):
        def take(at):
            n = struct.unpack(">H", body[at:at + 2])[0]
            return body[at + 2:at + 2 + n], at + 2 + n
        _, at = take(0)
        level, flags, keepalive = body[at], body[at + 1], struct.unpack(">H", body[at + 2:at + 4])[0]
        client, at = take(at + 4)
        info = {"client": client.decode(), "flags": flags, "keepalive": keepalive, "level": level}
        if flags & 0x04:
            will, at = take(at)
            payload, at = take(at)
            info["will"] = (will.decode(), payload, bool(flags & 0x20))
        if flags & 0x80:
            user, at = take(at)
            info["user"] = user.decode()
        if flags & 0x40:
            pw, at = take(at)
            info["password"] = pw.decode()
        self.connects.append(info)

    def topics(self, prefix=""):
        with self.lock:
            return [m for m in self.messages if m[0].startswith(prefix)]

    def drop_clients(self):
        for c in self.conns:
            try:
                c.shutdown(socket.SHUT_RDWR)
                c.close()
            except OSError:
                pass
        self.conns = []

    def close(self):
        self.closing = True
        self.drop_clients()
        self.sock.close()


@pytest.fixture
def broker():
    b = FakeBroker()
    yield b
    b.close()


def wait(cond, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


# ===================================================================================================== the protocol
def test_a_broker_address_is_host_port_and_tls():
    assert mqtt.parse_broker("localhost") == ("localhost", 1883, False)
    assert mqtt.parse_broker("broker.lan:1884") == ("broker.lan", 1884, False)
    assert mqtt.parse_broker("mqtt://10.0.0.5") == ("10.0.0.5", 1883, False)
    assert mqtt.parse_broker("mqtts://secure.example.com") == ("secure.example.com", 8883, True)
    assert mqtt.parse_broker("mqtts://secure.example.com:9000") == ("secure.example.com", 9000, True)
    assert mqtt.parse_broker("host", tls=True) == ("host", 8883, True)
    for bad in ("", "  ", "http://host", "host:abc", "host:0", "host:70000"):
        with pytest.raises(ValueError):
            mqtt.parse_broker(bad)


def test_the_remaining_length_is_the_variable_length_integer_of_the_specification():
    assert mqtt.encode_length(0) == b"\x00" and mqtt.encode_length(127) == b"\x7f" and mqtt.encode_length(128) == b"\x80\x01"
    assert mqtt.encode_length(16383) == b"\xff\x7f" and mqtt.encode_length(16384) == b"\x80\x80\x01" and mqtt.encode_length(2097151) == b"\xff\xff\x7f"
    pk = mqtt.publish_packet("a/b", b"x" * 200, retain=True)
    assert pk[0] == 0x31 and pk[1:3] == b"\xcd\x01"                      # PUBLISH, retain; 205 bytes = 0xcd 0x01
    assert mqtt.publish_packet("t", b"", qos=1, packet_id=7)[0] == 0x32 and mqtt.publish_packet("t", b"", qos=1, packet_id=7)[-2:] == b"\x00\x07"


def test_a_client_connects_with_a_will_and_credentials_and_publishes_both_qos_levels(broker):
    c = mqtt.MqttClient("127.0.0.1", broker.port, "unit", "me", "secret", will=("a/status", b"offline", True))
    c.connect()
    assert c.connected
    c.publish("a/x", b"1")
    c.publish("a/y", b"22", retain=True, qos=1)
    c.keep_alive()                                                       # (nothing yet: the connection is young)
    c.close(say_goodbye=True)
    assert wait(lambda: len(broker.messages) == 2 and broker.disconnects == 1)
    assert broker.connects[0]["client"] == "unit" and broker.connects[0]["user"] == "me" and broker.connects[0]["password"] == "secret" and broker.connects[0]["level"] == 4
    assert broker.connects[0]["will"] == ("a/status", b"offline", True) and broker.connects[0]["flags"] & 0x02
    assert broker.messages == [("a/x", b"1", False, 0), ("a/y", b"22", True, 1)]


def test_a_ping_goes_out_when_the_connection_has_been_quiet(broker):
    c = mqtt.MqttClient("127.0.0.1", broker.port, "ping", keepalive=5)
    c.connect()
    c._last_send -= 10
    c.keep_alive()
    assert wait(lambda: broker.pings == 1)
    c.close()


def test_a_refused_connection_says_why_and_so_does_one_that_cannot_be_made():
    b = FakeBroker(rc=4)
    try:
        with pytest.raises(mqtt.MqttError, match="bad user name or password"):
            mqtt.MqttClient("127.0.0.1", b.port, "x", "u", "p").connect()
    finally:
        b.close()
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    with pytest.raises(mqtt.MqttError, match="cannot connect"):
        mqtt.MqttClient("127.0.0.1", port, "x", timeout=1.0).connect()


def test_a_publish_on_a_lost_connection_raises_and_the_client_says_it_is_disconnected(broker):
    c = mqtt.MqttClient("127.0.0.1", broker.port, "gone")
    c.connect()
    broker.drop_clients()
    time.sleep(0.2)
    with pytest.raises(mqtt.MqttError):
        for _ in range(5):                                               # (the first send after a close may still be accepted by the stack)
            c.publish("a", b"x" * 1000)
            time.sleep(0.1)
    assert not c.connected


# ===================================================================================================== the snapshot
def make_rig(host):
    ap.add_device("ppk2", simulated=True, connect=True)
    sig = ap.signal("level", "A")
    sig.set(0.25)
    return host.ctx, sig


def test_the_snapshot_has_the_devices_the_channels_and_the_counters(host):
    ctx, sig = make_rig(host)
    assert pump_until(lambda: any(d["up"] for d in collector.collect(ctx).devices))
    snap = collector.collect(ctx)
    names = {s.name for s in snap.samples}
    assert {"ampersift_up", "ampersift_info", "ampersift_device_up", "ampersift_device_samples_total", "ampersift_channel_value", "ampersift_channel_age_seconds"} <= names
    mine = [c for c in snap.channels if c["channel"] == "level"]
    assert len(mine) == 1 and mine[0]["value"] == pytest.approx(0.25) and mine[0]["unit"] == "A" and mine[0]["source"] == "Script"
    assert any(d["kind"] == "ppk2" and d["up"] and d["state"] in ("running", "stalled") for d in snap.devices)
    assert pump_until(lambda: next(s.value for s in collector.collect(ctx).samples if s.name == "ampersift_device_samples_total") > 0)


def test_prometheus_text_has_help_type_once_per_metric_labels_escaped_and_special_values():
    snap = collector.Snapshot(samples=[
        collector.Sample("m_a", {"source": 'He said "hi"\\n', "unit": "A"}, 1.5, "a help text"),
        collector.Sample("m_a", {"source": "other"}, float("inf")),
        collector.Sample("m_b", {}, float("nan"), "", "counter"),
        collector.Sample("m_b", {}, float("-inf"), "", "counter")])
    text = collector.prometheus_text(snap)
    lines = text.splitlines()
    assert lines[0] == "# HELP m_a a help text" and lines[1] == "# TYPE m_a gauge" and sum(1 for l in lines if l.startswith("# TYPE m_a")) == 1
    assert 'm_a{source="He said \\"hi\\"\\\\n",unit="A"} 1.5' in lines and 'm_a{source="other"} +Inf' in lines
    assert "# TYPE m_b counter" in lines and "m_b NaN" in lines and "m_b -Inf" in lines and text.endswith("\n")
    for l in lines:
        assert l.startswith("#") or re.fullmatch(r'[a-z_]+(\{.*\})? \S+', l), l


def test_an_mqtt_topic_has_no_wildcards_or_separators_in_a_name():
    assert collector.topic_part("a/b+c#d") == "a_b_c_d" and collector.topic_part("  ") == "_" and collector.topic_part("PPK2 #1") == "PPK2 _1"
    snap = collector.Snapshot(t=12.5, channels=[{"source": "Script", "channel": "a/b", "unit": "V", "kind": "series", "value": 2.0, "age": 0.1, "source_id": "script"}],
                              devices=[{"source": "PPK 1", "id": "x", "kind": "ppk2", "state": "running", "up": True}])
    msgs = dict(collector.mqtt_messages(snap, "lab/bench"))
    assert json.loads(msgs["lab/bench/channel/Script/a_b"]) == {"value": 2.0, "unit": "V", "t": 12.5, "age": 0.1, "source": "Script", "channel": "a/b", "kind": "series"}
    assert msgs["lab/bench/device/PPK 1/state"] == b"running"


# ===================================================================================================== the scrape endpoint
def scrape(url, token=None, timeout=10):
    """GET ``url`` from a thread while the Qt loop runs (the endpoint asks the GUI thread for the snapshot); ``(status, headers, body)``."""
    out = {}

    def go():
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"} if token else {})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                out["r"] = (r.status, dict(r.headers), r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            out["r"] = (exc.code, dict(exc.headers), exc.read().decode("utf-8"))
        except Exception as exc:                                         # noqa: BLE001
            out["r"] = (0, {}, repr(exc))
    t = threading.Thread(target=go, daemon=True)
    t.start()
    assert pump_until(lambda: "r" in out, timeout + 2)
    t.join(2)
    return out["r"]


def test_the_endpoint_serves_the_metrics_over_http_and_health(host):
    ctx, sig = make_rig(host)
    info = ap.publish.prometheus(port=0)
    assert info["kind"] == "prometheus" and info["url"].startswith("http://127.0.0.1:") and info["url"].endswith("/metrics") and info["token"] is False
    status, headers, body = scrape(info["url"])
    assert status == 200 and headers["Content-Type"].startswith("text/plain; version=0.0.4")
    assert "# TYPE ampersift_up gauge" in body and "ampersift_up 1.0" in body and 'ampersift_info{version="' in body
    assert re.search(r'ampersift_channel_value\{source="Script",source_id="script",channel="level",unit="A",kind="[a-z]+"\} 0\.25', body), body
    assert 'ampersift_device_up{source="' in body and "ampersift_recording_active 0.0" in body
    assert scrape(info["url"].replace("/metrics", "/health"))[::2] == (200, "ok\n")
    assert scrape(info["url"].replace("/metrics", "/nothing"))[0] == 404
    assert ap.publish.all()[0]["requests"] >= 1
    assert ap.publish.stop(info["id"]) == 1 and ap.publish.all() == []
    assert scrape(info["url"], timeout=2)[0] == 0                        # (nothing listens any more)


def test_a_token_is_checked_and_the_network_needs_one(host):
    make_rig(host)
    info = ap.publish.prometheus(port=0, token="s3cret-token")
    assert info["token"] is True
    assert scrape(info["url"])[0] == 401 and scrape(info["url"], token="wrong-token")[0] == 401
    status, _h, body = scrape(info["url"], token="s3cret-token")
    assert status == 200 and "ampersift_up" in body
    with pytest.raises(ScriptError, match="needs a token"):
        ap.publish.prometheus(port=0, bind="0.0.0.0")
    with pytest.raises(ScriptError, match="at least 8"):
        ap.publish.prometheus(port=0, token="short")
    assert ap.publish.prometheus(port=0, bind="127.0.0.2", token="long-enough-token")["bind"] == "127.0.0.2"
    assert ap.publish.stop() == 2


def test_the_same_port_cannot_be_served_twice_and_an_unknown_id_is_said(host):
    first = ap.publish.prometheus(port=0)
    port = int(first["url"].split(":")[2].split("/")[0])
    with pytest.raises(ScriptError, match="already running"):
        ap.publish.prometheus(port=port)
    with pytest.raises(ScriptError, match="no publisher 'prometheus-1'"):
        ap.publish.stop("prometheus-1")
    ap.publish.stop()


# ===================================================================================================== the MQTT publisher
def test_the_publisher_sends_status_channels_devices_events_and_goes_offline_on_stop(host, broker):
    ctx, sig = make_rig(host)
    info = ap.publish.mqtt(f"127.0.0.1:{broker.port}", topic="lab/bench", interval=0.1, username="u", password="p")
    assert info["kind"] == "mqtt" and info["topic"] == "lab/bench" and "password" not in json.dumps(info)
    assert pump_until(lambda: broker.topics("lab/bench/channel/Script/level"), 15)
    assert broker.topics("lab/bench/status")[0] == ("lab/bench/status", b"online", True, 0)
    msg = json.loads(broker.topics("lab/bench/channel/Script/level")[-1][1])
    assert msg["value"] == pytest.approx(0.25) and msg["unit"] == "A" and msg["channel"] == "level" and msg["source"] == "Script" and msg["age"] >= 0
    assert pump_until(lambda: broker.topics("lab/bench/device/"), 5) and broker.topics("lab/bench/device/")[0][1] in (b"running", b"stalled")
    assert broker.connects[0]["user"] == "u" and broker.connects[0]["password"] == "p" and broker.connects[0]["will"][:2] == ("lab/bench/status", b"offline")
    ap.marker("door opened")
    assert pump_until(lambda: broker.topics("lab/bench/event"), 10)
    ev = json.loads(broker.topics("lab/bench/event")[0][1])
    assert ev["kind"] == "marker" and ev["label"] == "door opened" and ev["t"] >= 0
    sig.set(0.5)
    assert pump_until(lambda: any(json.loads(m[1])["value"] == 0.5 for m in broker.topics("lab/bench/channel/Script/level")), 10)
    row = ap.publish.all()[0]
    assert row["connected"] and row["published"] > 3 and row["errors"] == 0 and row["id"] == info["id"]
    assert ap.publish.stop(info["id"]) == 1
    assert wait(lambda: broker.topics("lab/bench/status")[-1][1] == b"offline" and broker.disconnects == 1)
    assert broker.topics("lab/bench/status")[-1][2] is True
    published = len(broker.messages)
    pump_until(lambda: False, 0.4)
    assert len(broker.messages) == published                             # (stopped means stopped)


def test_retain_and_qos_one_are_passed_on_and_events_can_be_left_out(host, broker):
    make_rig(host)
    ap.publish.mqtt(f"127.0.0.1:{broker.port}", topic="t", interval=0.1, retain=True, qos=1, events=False)
    assert pump_until(lambda: broker.topics("t/channel/"), 15)
    m = broker.topics("t/channel/")[0]
    assert m[2] is True and m[3] == 1
    ap.marker("ignored")
    pump_until(lambda: False, 0.5)
    assert broker.topics("t/event") == []
    ap.publish.stop()


def test_the_publisher_keeps_trying_while_the_broker_is_down_and_reconnects_after_a_drop(host):
    make_rig(host)
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    info = ap.publish.mqtt(f"127.0.0.1:{port}", topic="down", interval=0.1)
    assert pump_until(lambda: ap.publish.all()[0]["errors"] >= 1, 10) and ap.publish.all()[0]["connected"] is False and "cannot connect" in ap.publish.all()[0]["last_error"]
    broker = FakeBroker(port=port)
    try:
        assert pump_until(lambda: broker.topics("down/channel/"), 20)                       # (the pause between attempts grows: 1 s, 2 s)
        assert ap.publish.all()[0]["connected"] and ap.publish.all()[0]["reconnects"] == 0
        n = len(broker.connects)
        broker.drop_clients()
        assert pump_until(lambda: len(broker.connects) > n, 20)
        assert pump_until(lambda: ap.publish.all()[0]["reconnects"] >= 1 and ap.publish.all()[0]["connected"], 10)
    finally:
        ap.publish.stop(info["id"])
        broker.close()


def test_a_finished_capture_is_published_once(host, broker, tmp_path):
    ctx, sig = make_rig(host)
    ap.publish.mqtt(f"127.0.0.1:{broker.port}", topic="c", interval=0.1)
    assert pump_until(lambda: broker.topics("c/status"), 15)
    rule = ap.captures.add("manual", channel=sig.channel, above=100, folder=tmp_path / "caps")
    entry = ctx.captures.begin(ctx.captures.find(rule), 1.5, "fired by hand")
    pump_until(lambda: False, 0.5)
    assert broker.topics("c/capture") == []                               # (still capturing: not announced yet)
    ctx.captures.update(entry, state="done", frames=3, files=["a.csv"], scope="Scope 1")
    assert pump_until(lambda: broker.topics("c/capture"), 20)
    pump_until(lambda: False, 0.5)
    got = broker.topics("c/capture")
    assert len(got) == 1
    body = json.loads(got[0][1])
    assert body["name"] == "manual" and body["state"] == "done" and body["n"] == 1 and body["frames"] == 3 and body["files"] == ["a.csv"] and body["cause"] == "fired by hand"
    assert body["t"] == 1.5 and body["scope"] == "Scope 1"
    ap.publish.stop()


def test_wrong_mqtt_options_are_said_before_anything_starts(host):
    for kwargs, why in (({"broker": "http://x"}, "scheme"), ({"broker": "x", "interval": 0.001}, "interval"), ({"broker": "x", "qos": 2}, "qos"),
                        ({"broker": "x", "topic": "a/#"}, "topic")):
        with pytest.raises(ScriptError, match=why):
            ap.publish.mqtt(**kwargs)
    assert ap.publish.all() == []
    ap.publish.mqtt("127.0.0.1:9", topic="dup", interval=1.0)
    with pytest.raises(ScriptError, match="already running"):
        ap.publish.mqtt("127.0.0.1:9", topic="dup", interval=2.0)
    ap.publish.stop()


def test_the_application_shutdown_stops_the_publishers(host, broker):
    make_rig(host)
    ap.publish.mqtt(f"127.0.0.1:{broker.port}", topic="bye", interval=0.1)
    ap.publish.prometheus(port=0)
    assert len(ap.publish.all()) == 2
    host.close()                                                          # (what the window does before it shuts the context down)
    host.ctx.shutdown()
    assert host.ctx.publishers == {} and wait(lambda: broker.disconnects == 1)


def test_the_event_store_lets_a_listener_go():
    store = EventStore()
    seen = []

    def fn(what, ev):
        seen.append(ev.label)
    store.add_listener(fn)
    store.add(Event(1, KIND_MARKER, "a"))
    store.remove_listener(fn)
    store.remove_listener(fn)                                             # (twice is fine)
    store.add(Event(2, KIND_MARKER, "b"))
    assert seen == ["a"]


# ===================================================================================================== the command line
def parse(*argv):
    return main.parse_args(list(argv))


def test_the_publishing_options_are_checked_and_turned_into_specs(tmp_path, monkeypatch):
    for k in ("AMPERSIFT_METRICS_TOKEN", "AMPERSIFT_MQTT_PASSWORD"):
        monkeypatch.delenv(k, raising=False)
    a = parse("--metrics", "--mqtt", "broker.lan", "--mqtt-topic", "/lab/", "--mqtt-interval", "2.5", "--mqtt-retain")
    assert launch.problems(a) == []
    assert launch.publish_specs(a) == [{"kind": "prometheus", "port": 9109, "bind": "127.0.0.1", "token": None},
                                       {"kind": "mqtt", "broker": "broker.lan", "topic": "lab", "interval": 2.5, "username": None, "password": None, "tls": False, "retain": True}]
    assert launch.publish_specs(parse("--run", "x.py")) == [] and launch.publish_specs(parse("--metrics", "0"))[0]["port"] == 0
    pw = tmp_path / "pw.txt"
    pw.write_text("hunter22\nignored\n")
    tok = tmp_path / "tok.txt"
    tok.write_text("a-long-token\n")
    a = parse("--metrics", "9200", "--metrics-host", "0.0.0.0", "--metrics-token-file", str(tok), "--mqtt", "mqtts://b", "--mqtt-user", "me", "--mqtt-password-file", str(pw))
    spec = launch.publish_specs(a)
    assert spec[0]["token"] == "a-long-token" and spec[0]["bind"] == "0.0.0.0" and spec[1]["password"] == "hunter22" and spec[1]["username"] == "me" and spec[1]["broker"] == "mqtts://b"
    monkeypatch.setenv("AMPERSIFT_METRICS_TOKEN", "from-the-env")
    assert launch.publish_specs(parse("--metrics", "--metrics-host", "0.0.0.0"))[0]["token"] == "from-the-env"
    monkeypatch.delenv("AMPERSIFT_METRICS_TOKEN")
    for argv, why in ((("--metrics", "--metrics-host", "0.0.0.0"), "needs a token"), (("--metrics", "--metrics-token", "short"), "8 characters"), (("--metrics", "70000"), "between 0"),
                      (("--mqtt", "ftp://x"), "scheme"), (("--mqtt", "x", "--mqtt-topic", "a/+"), "without"), (("--mqtt", "x", "--mqtt-interval", "0.001"), "0.05"),
                      (("--mqtt", "x", "--mqtt-password-file", str(pw)), "needs --mqtt-user"), (("--metrics", "--metrics-token-file", str(tmp_path / "none")), "cannot read")):
        with pytest.raises(ValueError, match=why):
            launch.publish_specs(parse(*argv))
    assert any("--metrics-*" in p for p in launch.problems(parse("--metrics-token", "abcdefgh1")))
    assert any("--mqtt-*" in p for p in launch.problems(parse("--mqtt-topic", "x")))
    assert launch.problems(parse("--serve", "--metrics", "--mqtt", "x")) == []


def run_app(tmp_path, script_text, *opts, timeout=180):
    script = tmp_path / "pub.py"
    script.write_text(textwrap.dedent(script_text), encoding="utf-8")
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    env.pop("AMPERSIFT_METRICS_TOKEN", None)
    return subprocess.run([sys.executable, "-m", "app", "--config-dir", str(tmp_path / "cfg"), "--simulate", *opts, "--run", str(script)], cwd=str(ROOT), env=env,
                          capture_output=True, text=True, timeout=timeout)


def test_a_run_with_metrics_publishes_while_the_script_runs_and_says_where(tmp_path):
    p = run_app(tmp_path, """
        import time, urllib.request
        import ampersift as ap
        info = ap.publish.all()[0]
        time.sleep(1.0)
        body = urllib.request.urlopen(info["url"], timeout=15).read().decode()
        print("SCRAPED", "ampersift_up 1.0" in body, "ampersift_device_up" in body)
    """, "--metrics", "0")
    assert p.returncode == 0, p.stderr
    assert "SCRAPED True True" in p.stdout and re.search(r"Metrics: http://127\.0\.0\.1:\d+/metrics", p.stderr)


def test_a_run_that_cannot_publish_exits_2_and_says_why(tmp_path):
    p = run_app(tmp_path, "print('never')", "--mqtt", "host:abc")
    assert p.returncode == 2 and "not a port" in p.stderr
    assert "never" not in p.stdout
    held = socket.socket()
    held.bind(("127.0.0.1", 0))
    held.listen(1)
    try:
        q = run_app(tmp_path, "print('never')", "--metrics", str(held.getsockname()[1]))
    finally:
        held.close()
    assert q.returncode == 2 and "publishing could not start" in q.stderr and "never" not in q.stdout
