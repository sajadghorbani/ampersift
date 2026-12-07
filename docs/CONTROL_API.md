# Control API: drive Ampersift from another program

A WebSocket that lets another program - a Python script on another computer, a test rig, a web page of your own, Node-RED - do what a script in the
Scripts tab can do: add and connect devices, read channels, run sweeps and recordings, capture scope frames, compute eye diagrams, put cards in tabs.
It is **the `ampersift` module over the wire** ([SCRIPTING.md](SCRIPTING.md)): every function of the module is a method, the objects it returns are
*handles*, and a script can be sent to run inside the application. Code: `app/control/`; tests `tests/test_control.py`.

* [Starting it](#starting-it) - the window, `--api`, `--serve`
* [Security](#security) - read this before opening it to a network
* [Python client](#python-client)
* [The protocol](#the-protocol) - for any other language
* [Subscriptions and scripts](#subscriptions-and-scripts)
* [Limits and troubleshooting](#limits-and-troubleshooting)

## Starting it

```bash
python -m app --api                                  # the window as usual, and the API on port 8766 of this computer
python -m app --serve --simulate                     # no window at all: the API only (demo sources); Ctrl+C ends it
python -m app --serve --api 9000 --api-token-file token.txt --api-read-only
python -m app --run nightly.py --api                 # a headless script run that can be watched and steered from outside
```

*Tools ▸ Remote control (WebSocket)…* starts it from the window on this computer only (a fresh random token, copied to the clipboard); the same item
stops it. Started from the command line it prints where it listens and - when you did not choose one - the token:

```
Control API (WebSocket, JSON-RPC 2.0):
  ws://127.0.0.1:8766/
  token: Qx3...   (generated; pass --api-token to choose your own)
```

| Option | |
|---|---|
| `--api [PORT]` | start the API (default 8766; 0 = any free port, printed) |
| `--serve` | no window and no script, just the API (implies `--api`); the saved sources are loaded, `--simulate` adds the demo set, `--config-dir` uses another configuration |
| `--api-host ADDR` | where to listen: `127.0.0.1` (this computer, the default), `0.0.0.0` (the network) |
| `--api-token TOKEN`, `--api-token-file FILE`, `AMPERSIFT_API_TOKEN` | the token (at least 8 characters; the file's first line); the file or the variable keeps it out of the process list |
| `--api-read-only` | connections may look, not change anything |
| `--api-cert FILE`, `--api-key FILE` | TLS: serve `wss://` |
| `--api-origin ORIGIN` | a browser origin that may connect besides this computer's pages (repeat; `*` = any) |

## Security

The API can switch supplies, write files and run Python in the application, so it is closed by default and every connection proves itself:

* **It listens on 127.0.0.1** unless you say otherwise. With `--api-host 0.0.0.0` and no TLS it warns that the token and everything else cross the
  network in clear text: use a trusted network, an SSH tunnel (`ssh -L 8766:127.0.0.1:8766 host`), or `--api-cert` / `--api-key`.
* **A token is always needed** - given in the handshake (`Authorization: Bearer <token>`, or `?token=` in the URL) or as the first message
  (`rpc.auth`, for a server whose logs would show the URL). A wrong token is refused after half a second; an address with five wrong tokens in a minute is
  locked out for a minute (HTTP 429).
* **Web pages of other sites cannot use it.** A browser sends an `Origin`; pages of this computer (`http://localhost...`) pass, any other origin is
  refused (403) unless `--api-origin` names it - and even then it needs the token.
* **Read-only** (`--api-read-only`): a connection may call the functions that look - `devices`, `channels`, `events`, `recording.state`, `workspace.panels`,
  `workspace.eye_metrics`, `sweep.targets` ... - and the methods that read (`latest`, `stats`, `frame`, `window`, `status`, `metrics`, a LuxProbe's `properties`, `value`, `wait_for` ... and every property);
  everything that changes a device, a file or the layout answers error -32003. It cannot run scripts.
* **Not reachable at all**: the raw `context()`, `manager()` and `call_gui` of the module, and `thread`.
* **Limits**: 8 connections, 16 MB a message, 2000 handles, 32 subscriptions and 4 scripts a connection.
* A connection that ends stops what it started: the calls waiting on a device, its scripts, its subscriptions.

A script run through the API is ordinary Python with the rights of the application: give the token only to what you would let run code on this computer.

## Python client

The client is `app/control/client.py` and `wsproto.py` next to it - nothing else (NumPy is used when present). To use it from another computer or project install the
package `ampersift-client` (`pip install clients/python` from this repository; it is those two files, kept identical by `tools/sync_client.py`), or copy the two files.

```python
from ampersift_client import connect                         # inside this repository also: app.control.client

ap = connect("ws://192.168.1.20:8766/", token="Qx3...")        # wss:// with ssl_context=... for a TLS server
print(ap.server_info())                                      # app, version, API version, read_only
scope = ap.scope("DPO4034")                                  # a handle: methods and properties of ampersift.Scope
scope.run()
frame = scope.wait_frame(timeout=5)                          # a Frame: .channels (NumPy arrays), .sample_rate, .trigger_index, .times_s()
print(scope.measure("CH1", ["freq", "pk2pk"], frame=frame), scope.state)
eye = scope.eye(n=20, channel="CH1")                         # computed in the application; eye.metrics(), eye.density()
ap.workspace.eye(scope, channel="CH1", tab=ap.workspace.tab("Eye"))      # namespaces as in a script (a window must exist)

sub = ap.subscribe("channel", channel="PPK A · I", rate=10, callback=lambda m: print(m["value"]))
job = ap.run_script("import ampersift as ap\nprint(ap.devices())", on_output=lambda stream, text: print(text, end=""))
job.wait()
sub.close()
ap.close()
```

* Every function of the module is a method of the connection (`ap.devices()`, `ap.sweep.run(...)`, `ap.workspace.panel(...)`); `ap.methods()` lists them.
* What comes back as an object - a device, a channel, a signal, an eye, a plot, a sweep run - is a **handle**: `handle.method(...)` calls it, `handle.property`
  reads it, `handle.release()` lets the application forget it; handles can be passed back as arguments. The same device keeps one handle.
* Arguments and results are JSON, with NumPy arrays and scope frames carried compactly (see below). A failure in the application is a `RemoteError` with
  `code`, `type` (`DeviceError`, `ScriptError`, ...), `message` and `hint`; no answer in time is `TimeoutError`, a lost link `ConnectionError`.
* `connect(..., timeout=60)` is how long a call may take (`call(..., _timeout=...)` per call). Calls of one connection run side by side, so a long
  `wait_frame` does not block the next call.
* Each connection has its own `auto_connect` choice (`ap.auto_connect(False)` for strict mode), as each script has.

## The protocol

JSON-RPC 2.0 in WebSocket text messages (RFC 6455, no extensions). Requests:

```json
{"jsonrpc": "2.0", "id": 1, "method": "scope", "params": ["DPO4034"]}
{"jsonrpc": "2.0", "id": 2, "method": "@7.measure", "params": {"channel": "CH1", "kinds": ["freq"]}}
{"jsonrpc": "2.0", "id": 3, "method": "workspace.panel", "params": {"args": ["eye"], "kwargs": {"channel": "CH1"}}}
```

`method` is a function of the module (`devices`, `scope`, `workspace.panel`, `sweep.run`; `GET`-style names are exactly the ones in SCRIPTING.md), or `@<handle>.<name>`
for a method (called) or property (read, no arguments) of a handle, or one of the API's own `rpc.*`. `params` is a list (positional), an object (keywords) or
`{"args": [...], "kwargs": {...}}`. The answer has `result`, or `error` `{code, message, data}`:

| Code | Meaning |
|---|---|
| -32700 / -32600 / -32601 / -32602 / -32603 | JSON-RPC: parse error / invalid request / no such method (also a blocked one) / bad parameters (also a wrong handle) / internal error |
| -32000 | the application refused: `data.type` is `ScriptError`, `DeviceError` (with `message` and `hint`) ... |
| -32001 | timed out (`TimeoutError`) |
| -32002 | stopped (the connection ended, or the script was stopped) |
| -32003 | read-only connection |
| -32004 | unauthorised (a first message that was not `rpc.auth` with the token) |

**Encoding.** Numbers, text, booleans, null, lists, objects as they are (NaN and infinity become `null`); paths become text; dataclasses (`PanelInfo`, `EventInfo`)
objects of their fields. And, in both directions:

| | |
|---|---|
| `{"$ndarray": {"dtype": "float32", "shape": [5000], "data": "<base64 of the little-endian bytes>"}}` | a NumPy array (integers, unsigned, floats, booleans) |
| `{"$frame": {"sample_rate", "trigger_index", "t_ns", "triggered", "seq", "peak", "channels": {"CH1": <ndarray>}}}` | an oscilloscope frame |
| `{"$handle": 7, "type": "Scope", "repr": "...", "members": {"measure": "method", "state": "property"}}` | an object that stays in the application; pass `{"$handle": 7}` back |
| `{"$bytes": "<base64>"}` | bytes (results only) |

**The API's own methods**

| Method | |
|---|---|
| `rpc.auth` (`token`) | the first message of a connection that gave no token in the handshake |
| `rpc.info` | `{app, version, api, protocol, read_only, handles, subscriptions, scripts}` |
| `rpc.methods` | `{functions: [...], namespaces: {name: [...]}}`: what may be called |
| `rpc.release` (`handle`) | forget a handle |
| `rpc.subscribe` (`topic`, `rate`, ...), `rpc.unsubscribe` (`sub`) | live messages, below |
| `rpc.run_script` (`source`, `args`, `name`), `rpc.stop_script` (`run`), `rpc.script_status` (`run`) | run Python in the application, below |
| `rpc.ping` | `"pong"` |

A browser (or Node 22+) in JavaScript:

```js
const ws = new WebSocket("ws://127.0.0.1:8766/?token=Qx3...");
ws.onopen = () => ws.send(JSON.stringify({jsonrpc: "2.0", id: 1, method: "devices"}));
ws.onmessage = (e) => console.log(JSON.parse(e.data));          // {"id": 1, "result": [{"$handle": 1, "type": "PowerSource", "repr": "...", ...}]}
```

## Subscriptions and scripts

`rpc.subscribe` returns `{"sub": 3, ...}`; the application then pushes `{"jsonrpc": "2.0", "method": "rpc.notify", "params": {"topic": ..., "sub": 3, ...}}`
at most `rate` times a second (0.1 to 50):

| Topic | Options | Pushed |
|---|---|---|
| `channel` | `channel` (a label, key or handle) | the newest value when it changes, and at least once a second: `channel`, `key`, `unit`, `value`, `age` |
| `events` | `kinds` | each new event (marker, annotation, rule hit, device event) as it appears: `event` |
| `frame` | `device` (name, id or handle), `channel`, `measure` (a list), `data` (true: the frame too) | each new scope frame: `device`, `seq`, `t_ns`, `sample_rate`, `triggered`, `measure`, `frame` |

An error that stops a subscription's source (the channel went away) is pushed once as `{"topic", "sub", "error"}`; the subscription goes on.

`rpc.run_script` runs the text as a script, as the Scripts tab does (`import ampersift as ap`, off the GUI thread, stoppable) and returns `{"run": n}`;
its output and state come as `{"topic": "script", "run": n, "event": "output", "stream": "stdout", "text": "..."}` and `{"event": "state", "state": "running" | "finished" |
"stopped" | "error", "failure": {type, message, line, traceback}}`. `ap.args()` in it gives `["<remote>", ...args]`. A script ends with its connection.

## Limits and troubleshooting

| | |
|---|---|
| `401 Unauthorized` on connect | the token is wrong (`rpc.auth` first message: close code 4401); five wrong ones lock the address out for a minute (429) |
| `403 Forbidden` | a browser page of another origin: `--api-origin https://your.page` |
| `no method 'x'` (-32601) | the function does not exist or is raw access (`context`, `manager`, `call_gui`, `thread`); `rpc.methods` lists the names |
| `read-only` (-32003) | the server was started with `--api-read-only` |
| `There is no application window` | `--serve` and `--run` have no window: the `workspace` calls need the window (start the application normally with `--api`) |
| A call hangs | it waits as the same call in a script would (`wait_frame`, a device that is connecting); give it a `timeout`, or end the connection to stop it |
| Large arrays are slow | base64 costs a third more than the bytes: ask for less (`scope.measure`, `eye.metrics()`, `Channel.stats`) or a shorter window |
| Calls of the interface wait | `workspace` calls and a few more go through the GUI thread: a modal dialog open in the window holds them until it is closed |
