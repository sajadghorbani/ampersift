"""Command-line helpers for the launch modes of ``python -m app``: one tab or one card only, and the headless script runner.

Qt-free, so they can be tested without a display. The window side is ``MainWindow.show_focus`` (one tab or one card, nothing else), the script
side ``runner.run_script``.
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional, Sequence


def parse_settings(items: Optional[Sequence[str]]) -> Dict[str, Any]:
    """``["channel=CH2", "bit_rate=1e6", "ui_span=3", "pinned=true", 'keys=["a","b"]']`` -> ``{"channel": "CH2", "bit_rate": 1000000.0, ...}``:
    the value is read as JSON (numbers, true / false / null, lists, objects) and is the text itself when it is not JSON. ValueError for an
    item that is not ``key=value``."""
    out: Dict[str, Any] = {}
    for item in items or ():
        key, sep, value = str(item).partition("=")
        key = key.strip()
        if not sep or not key:
            raise ValueError(f"--set wants KEY=VALUE, not {item!r}")
        try:
            out[key] = json.loads(value)
        except ValueError:
            out[key] = value
    return out


def problems(args) -> List[str]:
    """What is wrong with the combination of options in ``args`` (an ``argparse`` namespace of ``app.main.parse_args``); empty when fine."""
    out: List[str] = []
    focus = bool(args.tab or args.panel)
    if args.tab and args.panel:
        out.append("--tab and --panel cannot be used together: a window shows one tab or one card")
    if args.set and not args.panel:
        out.append("--set sets the options of the card of --panel")
    if args.run:
        for flag, on in (("--tab", args.tab), ("--panel", args.panel), ("--web", args.web is not None), ("--open", args.open),
                         ("--sidebar", args.sidebar), ("--fullscreen", args.fullscreen)):
            if on:
                out.append(f"--run has no window: it cannot be combined with {flag}")
        if args.timeout is not None and args.timeout <= 0:
            out.append("--timeout is a number of seconds above 0")
    api_flags = (args.api_host != "127.0.0.1", args.api_token, args.api_token_file, args.api_read_only, args.api_cert, args.api_key, args.api_origin)
    if any(api_flags) and args.api is None and not args.serve:
        out.append("the --api-* options need --api (or --serve)")
    if args.serve:
        for flag, on in (("--run", args.run), ("--tab", args.tab), ("--panel", args.panel), ("--web", args.web is not None), ("--open", args.open),
                         ("--sidebar", args.sidebar), ("--fullscreen", args.fullscreen), ("--timeout", args.timeout is not None), ("--report", args.report)):
            if on:
                out.append(f"--serve has no window and no script: it cannot be combined with {flag}")
    if not args.run:
        if args.script_args:
            out.append(f"unexpected arguments: {' '.join(args.script_args)} (arguments after the script go with --run)")
        if args.timeout is not None:
            out.append("--timeout belongs to --run")
        if args.report:
            out.append("--report belongs to --run")
    if (args.metrics is None) and (args.metrics_host != "127.0.0.1" or args.metrics_token or args.metrics_token_file):
        out.append("the --metrics-* options need --metrics")
    if not args.mqtt and (args.mqtt_topic or args.mqtt_interval is not None or args.mqtt_user or args.mqtt_password_file or args.mqtt_tls or args.mqtt_retain):
        out.append("the --mqtt-* options need --mqtt")
    if (args.record is not None or args.reconnect is not None) and not args.serve:
        out.append("--record and --reconnect belong to --serve (a window records with its Record button, a script with ampersift.recording / ampersift.unattended)")
    if args.record is None and (args.record_every is not None or args.record_keep is not None):
        out.append("--record-every and --record-keep need --record")
    if args.sidebar and not focus:
        out.append("--sidebar shows the device list in a --tab or --panel window (the full window always has it)")
    return out


def control_options(args):
    """The control API's ``ControlOptions`` from ``--api`` / ``--serve`` and the ``--api-*`` options (the token also from ``--api-token-file`` or the
    environment variable AMPERSIFT_API_TOKEN); None when the API is not wanted; ``ValueError`` for a wrong option."""
    if args.api is None and not args.serve:
        return None
    from .control import ControlOptions, token_problem
    token = args.api_token or ""
    if not token and args.api_token_file:
        try:
            with open(args.api_token_file, encoding="utf-8") as fh:
                token = fh.readline().strip()
        except OSError as exc:
            raise ValueError(f"cannot read --api-token-file: {exc}") from None
    if not token:
        token = os.environ.get("AMPERSIFT_API_TOKEN", "")
    if token:
        problem = token_problem(token)
        if problem:
            raise ValueError(problem)
    if bool(args.api_cert) != bool(args.api_key):
        raise ValueError("--api-cert and --api-key must be given together")
    for f in (args.api_cert, args.api_key):
        if f and not os.path.isfile(f):
            raise ValueError(f"file not found: {f}")
    port = 8766 if args.api is None else args.api
    if not 0 <= port <= 65535:
        raise ValueError("--api PORT must be between 0 and 65535")
    return ControlOptions(port=port, host=args.api_host, token=token, read_only=args.api_read_only, cert=args.api_cert, key=args.api_key,
                          origins=tuple(args.api_origin or ()))


def _first_line(path: str, what: str) -> str:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.readline().strip()
    except OSError as exc:
        raise ValueError(f"cannot read {what}: {exc}") from None


def publish_specs(args) -> List[Dict[str, Any]]:
    """What ``--metrics`` and ``--mqtt`` ask for, as the keyword arguments of ``publish.start_prometheus`` / ``start_mqtt`` plus ``kind`` (the token and the password also
    from files or AMPERSIFT_METRICS_TOKEN / AMPERSIFT_MQTT_PASSWORD); empty when neither is given; ``ValueError`` for a wrong option."""
    out: List[Dict[str, Any]] = []
    if args.metrics is not None:
        if not 0 <= args.metrics <= 65535:
            raise ValueError("--metrics PORT must be between 0 and 65535")
        token = args.metrics_token or ""
        if not token and args.metrics_token_file:
            token = _first_line(args.metrics_token_file, "--metrics-token-file")
        token = token or os.environ.get("AMPERSIFT_METRICS_TOKEN", "")
        if token and len(token) < 8:
            raise ValueError("the metrics token is at least 8 characters")
        if not token and args.metrics_host not in ("127.0.0.1", "localhost"):
            raise ValueError("--metrics-host other than 127.0.0.1 needs a token (--metrics-token, --metrics-token-file or AMPERSIFT_METRICS_TOKEN)")
        out.append({"kind": "prometheus", "port": args.metrics, "bind": args.metrics_host, "token": token or None})
    if args.mqtt:
        from .publish.mqtt import parse_broker
        parse_broker(args.mqtt, args.mqtt_tls)                                      # (ValueError says what is wrong with it)
        interval = 1.0 if args.mqtt_interval is None else args.mqtt_interval
        if not interval >= 0.05:
            raise ValueError("--mqtt-interval is at least 0.05 seconds")
        topic = (args.mqtt_topic or "ampersift").strip("/")
        if not topic or any(ch in topic for ch in "+#"):
            raise ValueError("--mqtt-topic is a topic prefix without + or #")
        password = _first_line(args.mqtt_password_file, "--mqtt-password-file") if args.mqtt_password_file else os.environ.get("AMPERSIFT_MQTT_PASSWORD", "")
        if password and not args.mqtt_user:
            raise ValueError("an MQTT password needs --mqtt-user")
        out.append({"kind": "mqtt", "broker": args.mqtt, "topic": topic, "interval": interval, "username": args.mqtt_user or None, "password": password or None,
                    "tls": bool(args.mqtt_tls), "retain": bool(args.mqtt_retain)})
    return out


def unattended_options(args) -> Optional[Dict[str, Any]]:
    """What ``--record`` and ``--reconnect`` ask for: ``{"record": {"name", "every_hours", "keep"} or None, "reconnect": seconds or None}``; None when neither is given;
    ``ValueError`` for a wrong option."""
    if args.record is None and args.reconnect is None:
        return None
    out: Dict[str, Any] = {"record": None, "reconnect": None}
    if args.record is not None:
        every = 24.0 if args.record_every is None else args.record_every
        keep = 0 if args.record_keep is None else args.record_keep
        if every < 0 or (every and every * 3600.0 < 60.0):
            raise ValueError("--record-every is a number of hours: 0 for never, otherwise at least a minute (0.0167)")
        if keep < 0:
            raise ValueError("--record-keep is a number of recordings (0 keeps them all)")
        if not args.record.strip():
            raise ValueError("--record NAME: the name of the recordings")
        out["record"] = {"name": args.record.strip(), "every_hours": every, "keep": keep}
    if args.reconnect is not None:
        if not args.reconnect >= 1.0:
            raise ValueError("--reconnect SECONDS is at least 1")
        out["reconnect"] = args.reconnect
    return out


def find_device(specs, name: str):
    """The source spec called ``name`` (or with that id; case does not matter when it is unambiguous), or None."""
    pool = list(specs.values()) if hasattr(specs, "values") else list(specs)
    for s in pool:
        if s.id == name or s.name == name:
            return s
    low = [s for s in pool if s.name.lower() == str(name).lower()]
    return low[0] if len(low) == 1 else None
