"""docs/INTEGRATION.md and examples/integration/ against the code: the option lines of the documents parse with the application's own parser, the metric names and MQTT topics
they use are the ones the publishers produce, the example files are well formed, and the Python client example runs against a ``--serve`` process. Simulated devices only."""
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app import launch, main
from app.publish import collector

ROOT = Path(__file__).resolve().parent.parent
EX = ROOT / "examples" / "integration"
DOCS = ("README.md", "docs/SCRIPTING.md", "docs/INTEGRATION.md", "docs/CONTROL_API.md", "docs/ARCHITECTURE.md", "clients/python/README.md")


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8").replace("\r\n", "\n")


def doc_commands():
    """Every ``python -m app ...`` line of a fenced block of the documents, as ``(file, argv)`` (continuation lines joined, trailing comments dropped)."""
    out = []
    for rel in DOCS:
        for block in re.findall(r"```(?:bash|sh|console)?\n(.*?)```", read(rel), flags=re.S):
            for line in block.replace("\\\n", " ").split("\n"):
                line = line.strip()
                if line.startswith("python -m app"):
                    out.append((rel, shlex.split(re.sub(r"\s+#.*$", "", line))[3:]))
    return out


# ===================================================================================================== the documents against the option parser
def test_every_command_line_of_the_documents_is_accepted_by_the_option_parser(capsys):
    cmds = doc_commands()
    assert len(cmds) > 20
    bad = []
    for rel, argv in cmds:
        try:
            args = main.parse_args(argv)
        except SystemExit:
            bad.append((rel, argv, capsys.readouterr().err.strip().splitlines()[-1:]))
            continue
        problems = launch.problems(args)
        if problems:
            bad.append((rel, argv, problems))
    assert not bad, bad


def test_the_publishing_and_unattended_lines_of_the_documents_make_sense_together(monkeypatch):
    monkeypatch.setenv("AMPERSIFT_METRICS_TOKEN", "an-example-token")
    monkeypatch.setattr(launch, "_first_line", lambda path, what: "a-secret-from-" + path)                 # (the files the lines name are the reader's own)
    seen = 0
    for rel, argv in doc_commands():
        if not any(a.startswith(("--metrics", "--mqtt", "--record", "--reconnect")) for a in argv):
            continue
        args = main.parse_args(argv)
        launch.publish_specs(args)
        launch.unattended_options(args)
        seen += 1
    assert seen >= 6


def test_the_systemd_unit_starts_the_application_with_options_that_exist(monkeypatch):
    monkeypatch.setenv("AMPERSIFT_METRICS_TOKEN", "an-example-token")
    monkeypatch.setenv("AMPERSIFT_MQTT_PASSWORD", "an-example-password")
    unit = (EX / "ampersift.service").read_text(encoding="utf-8")
    exec_start = re.search(r"^ExecStart=(.*?)(?=^\w+=|\Z)", unit, flags=re.S | re.M).group(1).replace("\\\n", " ")
    argv = shlex.split(exec_start)
    assert argv[1:3] == ["-m", "app"]
    args = main.parse_args(argv[3:])
    assert launch.problems(args) == [] and args.serve and args.record == "rig" and args.reconnect == 30.0 and args.metrics == 9109
    assert [s["kind"] for s in launch.publish_specs(args)] == ["prometheus", "mqtt"] and launch.unattended_options(args)["record"]["keep"] == 14
    assert "EnvironmentFile=" in unit and "Restart=on-failure" in unit


# ===================================================================================================== the names
def known_metrics():
    src = (ROOT / "app" / "publish" / "collector.py").read_text(encoding="utf-8")
    return set(re.findall(r'"(ampersift_[a-z_]+)"', src))


def test_the_metric_names_in_the_documents_and_examples_are_published():
    known = known_metrics()
    assert {"ampersift_up", "ampersift_channel_value", "ampersift_device_up", "ampersift_capture_fires_total"} <= known
    texts = {rel: read(rel) for rel in DOCS}
    for f in ("alerts.yml", "prometheus.yml", "home-assistant-mqtt.yaml"):
        texts[f] = (EX / f).read_text(encoding="utf-8")
    unknown = {}
    for name, text in texts.items():
        used = set(re.findall(r"\bampersift_[a-z_]+\b", text)) - {"ampersift_client"}
        used = {u for u in used if not u.endswith("_py")}
        for u in used - known:
            unknown.setdefault(name, []).append(u)
    assert not unknown, unknown


def test_every_published_metric_is_described_in_the_scripting_guide():
    text = read("docs/SCRIPTING.md")
    missing = [m for m in known_metrics() if m not in text]
    assert not missing, missing


def test_the_topics_of_the_examples_are_the_ones_the_publisher_makes():
    snap = collector.Snapshot(t=1.0, channels=[{"source": "Sim PPK A", "channel": "I", "unit": "A", "kind": "power", "value": 1e-5, "age": 0.1, "source_id": "x"}],
                              devices=[{"source": "Sim PPK A", "id": "x", "kind": "ppk2", "state": "running", "up": True}])
    topics = [t for t, _p in collector.mqtt_messages(snap, "ampersift")]
    assert topics == ["ampersift/channel/Sim PPK A/I", "ampersift/device/Sim PPK A/state"]
    ha = (EX / "home-assistant-mqtt.yaml").read_text(encoding="utf-8")
    state_topics = re.findall(r'state_topic: "([^"]+)"', ha)
    assert state_topics and set(state_topics) <= set(topics) | {"ampersift/device/Sim PPK A/state"}
    assert 'availability_topic: "ampersift/status"' in ha and 'payload_available: "online"' in ha and 'payload_not_available: "offline"' in ha
    mq = (ROOT / "app" / "publish" / "mqtt.py").read_text(encoding="utf-8")
    assert 'b"online"' in mq and 'b"offline"' in mq and '"{self.topic}/event"' in mq.replace("f\"", "\"") and '"{self.topic}/capture"' in mq.replace("f\"", "\"")


# ===================================================================================================== the files
NODE_RED_TYPES = {"tab", "mqtt-broker", "mqtt in", "function", "debug", "websocket-client", "websocket in", "websocket out", "inject", "json"}


def test_the_node_red_flow_is_well_formed_and_wired():
    flow = json.loads((EX / "node-red-flow.json").read_text(encoding="utf-8"))
    ids = [n["id"] for n in flow]
    assert len(ids) == len(set(ids)) and {n["type"] for n in flow} <= NODE_RED_TYPES
    tabs = {n["id"] for n in flow if n["type"] == "tab"}
    configs = {n["id"] for n in flow if n["type"] in ("mqtt-broker", "websocket-client")}
    for n in flow:
        if n["type"] in ("tab", "mqtt-broker", "websocket-client"):
            continue
        assert n["z"] in tabs, n["id"]
        for out in n.get("wires", []):
            assert set(out) <= set(ids), n["id"]
        if n["type"] == "function":
            assert len(n["wires"]) == n["outputs"], n["id"]
        for ref in ("broker", "client"):
            if n.get(ref):
                assert n[ref] in configs, n["id"]
    mqtt_in = next(n for n in flow if n["type"] == "mqtt in")
    assert mqtt_in["topic"] == "ampersift/#"
    route = next(n for n in flow if n["id"] == "ampersift_route")["func"]
    for level in ("channel", "event", "capture", "device"):
        assert f'"{level}"' in route
    for n in flow:
        if n["type"] == "inject" and n["payload"].startswith("{"):
            request = json.loads(n["payload"])
            assert request["jsonrpc"] == "2.0" and request["method"] and isinstance(request["id"], int)
    assert any("?token=" in n.get("path", "") for n in flow if n["type"] == "websocket-client")


def test_the_yaml_files_parse_and_the_rules_are_complete():
    yaml = pytest.importorskip("yaml")
    alerts = yaml.safe_load((EX / "alerts.yml").read_text(encoding="utf-8"))
    rules = alerts["groups"][0]["rules"]
    assert len(rules) >= 5 and all({"alert", "expr"} <= set(r) for r in rules) and len({r["alert"] for r in rules}) == len(rules)
    prom = yaml.safe_load((EX / "prometheus.yml").read_text(encoding="utf-8"))
    assert prom["scrape_configs"][0]["job_name"] == "ampersift" and prom["rule_files"] == ["alerts.yml"]
    ha = yaml.safe_load((EX / "home-assistant-mqtt.yaml").read_text(encoding="utf-8"))
    assert {"sensor", "binary_sensor"} <= set(ha["mqtt"])


# ===================================================================================================== the client example, for real
def test_the_python_client_example_runs_against_a_serve_process(tmp_path):
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    token = "integration-token"
    proc = subprocess.Popen([sys.executable, "-m", "app", "--config-dir", str(tmp_path / "cfg"), "--serve", "--simulate", "--api", "0", "--api-token", token],
                            cwd=str(ROOT), env=env, stderr=subprocess.PIPE, text=True)
    try:
        url = None
        end = time.time() + 60
        while time.time() < end and url is None:
            line = proc.stderr.readline()
            if not line:
                break
            if "ws://" in line:
                url = line.strip()
        assert url
        run_env = dict(env, PYTHONPATH=str(ROOT / "clients" / "python"))
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        p = subprocess.run([sys.executable, str(EX / "python_client.py"), url, token], cwd=str(elsewhere), env=run_env, capture_output=True, text=True, timeout=120)
        assert p.returncode == 0, p.stderr
        assert "application: Ampersift" in p.stdout and "Sim PPK A" in p.stdout and "pushed: python_client.py was here" in p.stdout
        assert "event: python_client.py was here" in p.stdout and "devices in the application: 4" in p.stdout
    finally:
        proc.terminate()
        try:
            proc.wait(15)
        except subprocess.TimeoutExpired:
            proc.kill()
