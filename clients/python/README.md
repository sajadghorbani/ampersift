# ampersift-client

A Python client for the control API of [Ampersift](../../README.md): it drives a running application - the window, or `python -m app --serve` on a rig - from
another program or computer over a WebSocket (JSON-RPC 2.0). It has no dependency (NumPy is used when it is installed: oscilloscope frames and arrays then come back as
arrays, otherwise as nested lists).

```bash
pip install clients/python                 # from a checkout of the Ampersift repository; add [numpy] for arrays
python -m app --serve --api-token-file token.txt          # on the rig: the application, no window
```

```python
from ampersift_client import connect

with connect("ws://rig.lan:8766", token=open("token.txt").read().strip()) as ap:
    print([d.name for d in ap.devices()])
    ppk = ap.ppk2("PPK A")
    print(ppk.stats(seconds=5)["mean"])
    scope = ap.scope("DPO4034")
    scope.run()
    frame = scope.wait_frame(timeout=5)
    print(scope.measure("CH1", ["freq", "pk2pk"], frame=frame))
    sub = ap.subscribe("channel", channel="PPK A · I", callback=print)          # live values pushed by the application
    job = ap.run_script("import ampersift as ap\nprint(ap.devices())", on_output=lambda stream, text: print(text, end=""))
    job.wait()
```

Every function of the scripting module (`docs/SCRIPTING.md`) is a method of the connection - `ap.sweep.run(...)`, `ap.power.states(...)`,
`ap.captures.add(...)`, `ap.publish.mqtt(...)` - and what they return are handles to objects in the application. The protocol, the token, TLS and read-only mode are described in
[docs/CONTROL_API.md](../../docs/CONTROL_API.md); the whole integration picture (Prometheus, MQTT, Node-RED, CI) in [docs/INTEGRATION.md](../../docs/INTEGRATION.md).

`ampersift_client/client.py` and `wsproto.py` are copies of `app/control/client.py` and `app/control/wsproto.py`: edit those and run `python tools/sync_client.py`
(`--check` in a test fails when they differ).
