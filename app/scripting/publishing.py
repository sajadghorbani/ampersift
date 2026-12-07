"""Publishing the application's numbers to other systems: ``publish.prometheus()`` serves them for Prometheus (and Grafana) to scrape, ``publish.mqtt()`` sends them
to an MQTT broker (Node-RED, Home Assistant, a data logger ...).

What is published: the newest value of every channel (``ampersift_channel_value`` / ``<topic>/channel/<source>/<channel>``), the state of every source, counters of
samples, lines, dropped readings, scope frames and capture-rule firings, and over MQTT also each event as it happens and each finished capture. A publisher belongs to
the application, not to the script that started it: it keeps running when the script ends, until ``publish.stop()`` or the application closes. Both are also command-line
options (``--metrics``, ``--mqtt``), so an unattended ``--serve`` can publish from the start.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from .. import publish as _publish
from .runtime import ScriptError, check_stop, current_host


def prometheus(port: int = 9109, bind: str = "127.0.0.1", token: Optional[str] = None) -> Dict[str, Any]:
    """Serve ``GET /metrics`` (Prometheus text format) on ``bind``:``port`` (0: any free port). ``bind`` ``"127.0.0.1"`` is this computer only; anything else needs a
    ``token`` (at least 8 characters) that the scraper sends as ``Authorization: Bearer ...``. Returns ``{"id", "kind", "url", "bind", "requests", "errors", "token"}``;
    the ``url`` has the port that was chosen. ``ScriptError`` when the port is taken."""
    check_stop()
    try:
        pub = _publish.start_prometheus(current_host(), int(port), str(bind), token)
    except ValueError as exc:
        raise ScriptError(str(exc)) from None
    except OSError as exc:
        raise ScriptError(f"cannot listen on {bind}:{port}: {exc.strerror or exc}") from None
    return pub.stats()


def mqtt(broker: str, topic: str = "ampersift", interval: float = 1.0, username: Optional[str] = None, password: Optional[str] = None, tls: bool = False,
         retain: bool = False, qos: int = 0, events: bool = True, captures: bool = True) -> Dict[str, Any]:
    """Publish to an MQTT broker (``"host"``, ``"host:1883"``, ``"mqtts://host"`` for TLS) in the background: every ``interval`` seconds the channels under
    ``<topic>/channel/<source>/<channel>`` (JSON with ``value``, ``unit``, ``t``, ``age``) and the state of each source under ``<topic>/device/<source>/state``;
    with ``events`` each event as JSON under ``<topic>/event``, with ``captures`` each finished capture under ``<topic>/capture``; ``<topic>/status`` is ``online``,
    and ``offline`` when the connection ends (the last will, retained). ``retain`` keeps the latest message of each topic at the broker, ``qos`` is 0 or 1. A broker that
    is down is retried with a growing pause, not an error. Returns ``{"id", "kind", "broker", "topic", "connected", "published", "dropped", "errors", "reconnects",
    "last_error", "interval"}`` - call ``publish.all()`` for the current numbers."""
    check_stop()
    try:
        pub = _publish.start_mqtt(current_host(), broker, topic=topic, interval=interval, username=username, password=password, tls=tls, retain=retain, qos=qos,
                                  events=events, captures=captures)
    except ValueError as exc:
        raise ScriptError(str(exc)) from None
    return pub.stats()


def stop(id: Optional[str] = None) -> int:
    """Stop the publisher with this ``id`` (as ``prometheus()`` / ``mqtt()`` returned it) or, without one, all of them; returns how many were stopped."""
    check_stop()
    try:
        return _publish.stop(current_host().ctx, id)
    except KeyError:
        raise ScriptError(f"no publisher {id!r} is running (publish.all() lists them)") from None


def all() -> List[Dict[str, Any]]:                                    # noqa: A001 - ampersift.publish.all
    """The publishers that are running, each as the dict ``prometheus()`` / ``mqtt()`` returns, with its current counters."""
    check_stop()
    return _publish.running(current_host().ctx)
