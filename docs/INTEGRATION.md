# Integrating Ampersift

Ampersift can be driven, watched and left alone. Which door to use depends on what the other side is:

| You want to ... | Use | Where |
|---|---|---|
| **drive** the application from your own program, on this computer or another | the control API and the Python client (`ampersift-client`) | [CONTROL_API.md](CONTROL_API.md), below |
| **watch** its numbers in Grafana, alert on them | Prometheus metrics (`--metrics`) | below |
| feed its numbers to **Node-RED, Home Assistant, a logger** | MQTT (`--mqtt`) | below |
| run a **test in CI** and get JUnit XML | `--run script.py --report result.xml` | below, [SCRIPTING.md](SCRIPTING.md#test-results-for-ci-apreport) |
| leave a **rig running for weeks** | `--serve` with `--record`, `--reconnect`, `--metrics` | below |

All of it is the scripting module under another name: whatever a script can do, a client of the control API can; the publishers are `ampersift.publish`; the unattended
options are `ampersift.unattended`. Files for the examples below are in [`examples/integration/`](../examples/integration/).

## The Python client

```bash
pip install clients/python            # the package ampersift-client: no dependency (NumPy when present, for scope frames and arrays)
python -m app --serve --api-token-file token.txt          # on the rig
```

```python
from ampersift_client import connect

with connect("ws://rig.lan:8766", token=open("token.txt").read().strip()) as ap:
    print([d.name for d in ap.devices()])
    ap.scope("DPO4034").run()
    print(ap.power.states("PPK A", seconds=10)["mean"])
```

[`python_client.py`](../examples/integration/python_client.py) is a fuller walk (devices, markers, live events, a script run inside the application). The package is
`app/control/client.py` and `wsproto.py`, kept identical by `tools/sync_client.py`. Security (token, loopback, TLS, read-only) is in [CONTROL_API.md](CONTROL_API.md): give the
token only to what you would let run code on that computer.

## Prometheus and Grafana

```bash
python -m app --serve --metrics 9109                                   # http://127.0.0.1:9109/metrics, this computer only
python -m app --serve --metrics 9109 --metrics-host 0.0.0.0 --metrics-token-file metrics.token     # for another computer: a token is required
```

The metrics, their labels and what they mean are in [SCRIPTING.md](SCRIPTING.md#publishing-appublish). [`prometheus.yml`](../examples/integration/prometheus.yml) is a scrape
configuration and [`alerts.yml`](../examples/integration/alerts.yml) alert rules (a source stopped delivering, readings lost, a channel went quiet, a current above a limit, a
capture rule fired). Queries to start a Grafana panel from:

| | PromQL |
|---|---|
| a channel | `ampersift_channel_value{source="PPK A", channel="I"}` (amps) |
| the average over a minute | `avg_over_time(ampersift_channel_value{source="PPK A", channel="I"}[1m])` |
| which sources are up | `ampersift_device_up` |
| readings per second of a source | `rate(ampersift_device_samples_total[1m])` |
| how stale a channel is | `ampersift_channel_age_seconds` |
| capture rules that fired | `increase(ampersift_capture_fires_total[1h])` |

A scrape is a snapshot, taken when Prometheus asks: it shows the newest value of each channel, not every sample (a PPK2 delivers 100 000 a second). For the detail use a
recording, a capture rule or `ap.power.states`; for the trend, this.

## MQTT, Node-RED and Home Assistant

```bash
python -m app --serve --mqtt broker.lan --mqtt-topic lab/bench1 --mqtt-user rig --mqtt-password-file mqtt.pw
python -m app --serve --mqtt mqtts://broker.lan --mqtt-retain          # TLS; the broker keeps the latest message of every topic
```

The topics (`<topic>/status`, `/channel/<source>/<channel>`, `/device/<source>/state`, `/event`, `/capture`) and payloads are in
[SCRIPTING.md](SCRIPTING.md#publishing-appublish). `<topic>/status` is `online` while Ampersift is connected to the broker and `offline` when it is not - also when it was
killed, because the broker publishes the last will.

* **Node-RED**: import [`node-red-flow.json`](../examples/integration/node-red-flow.json) (menu ▸ Import). The first tab subscribes to `ampersift/#` and routes channel values,
  events and captures, source states and an example alarm; the second drives the control API over a WebSocket (add a marker, list the devices, subscribe to events) - put your
  token in the URL of its `websocket-client` node.
* **Home Assistant**: [`home-assistant-mqtt.yaml`](../examples/integration/home-assistant-mqtt.yaml) shows a channel as a sensor (the payload is JSON, `value` is the number), the
  state of a source, and the availability from the last will.
* A different dashboard or logger: subscribe to `<topic>/#`; a payload is JSON with `value`, `unit`, `t` (Unix seconds of the snapshot) and `age` (how old the value was).

## CI

```bash
python -m app --simulate --report result.xml --timeout 600 --run production_test.py
```

The script records cases (`ap.report.case`) and values (`ap.report.metric`); `scopetest.sequence` records each step of a scope test; the file is JUnit XML (`.xml`) or JSON;
the exit code is 0 when everything passed, **3** when a case failed, 1 when the script raised, 124 on a timeout. A GitHub Actions step, a GitLab job or a Jenkins
`junit` step reads the XML as it is - for instance with `actions/upload-artifact` or a test-report action pointed at `result.xml`. A bench with real instruments is a
self-hosted runner that starts the same command without `--simulate`.

## An unattended rig

```bash
python -m app --serve --api 8766 --api-token-file token.txt \
    --metrics 9109 --metrics-host 0.0.0.0 --metrics-token-file metrics.token \
    --mqtt broker.lan --mqtt-topic lab/bench1 --mqtt-user rig --mqtt-password-file mqtt.pw \
    --record rig --record-every 24 --record-keep 14 --reconnect 30
```

No window, and: the sources that are saved with *connect at start* connect; the control API, the metrics and the MQTT publisher run; every source is recorded, in a new
recording each day, and only the newest 14 of the recordings that `--record` made are kept (nothing else in the recordings folder is ever deleted); a source that failed and
gave up is connected again every 30 seconds. The sources, the UART event rules and the capture rules are the ones saved in the configuration (`--config-dir` chooses another),
so a restart - the computer rebooted, the service was restarted - begins where the last run ended. Ctrl+C ends it cleanly; a kill leaves the last recording without its final
manifest (it is still readable, as after a crash).

* **Linux**: [`ampersift.service`](../examples/integration/ampersift.service) is a systemd unit (secrets in an environment file, `Restart=on-failure`).
* **Windows**: a scheduled task that runs at start-up, as the user that owns the instruments:
  `schtasks /Create /TN Ampersift /SC ONSTART /RU <user> /TR "\"C:\Ampersift\.venv\Scripts\python.exe\" -m app --serve --metrics 9109 --record rig --record-every 24 --record-keep 14 --reconnect"`
  (set the tokens as machine environment variables, `AMPERSIFT_API_TOKEN` and friends, rather than on the command line).
* What to alert on: `up{job="ampersift"} == 0` (the process does not answer), `ampersift_device_up == 0`, `ampersift_channel_age_seconds` high, `ampersift_device_dropped_total`
  growing, free space on the recordings disk (not measured by Ampersift).

## What has been checked

The publishers are tested against a fake MQTT broker (the protocol bytes, the last will, QoS 1, reconnection after a drop) and the scrape endpoint over real HTTP; the control
client from a process that has only the package installed; the option lines of this page and of the example files are parsed by the application's own option parser in the
test suite (`tests/test_integration_files.py`). The Node-RED flow and the Home Assistant, Prometheus and Grafana files follow those programs' documented formats but have **not
been run in them** - import, look at the debug output, and adjust the names of the sources and channels to your own. TLS to a broker uses the system's certificate
authorities and has not been tried against a real broker.
