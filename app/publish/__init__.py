"""Publishing the application's numbers to other systems: a Prometheus scrape endpoint (``prometheus.py``) and an MQTT publisher (``mqtt.py``).

``collector.py`` takes the snapshot both send. The running publishers of an application are kept on its context (``ctx.publishers``): ``start_*`` makes and starts one,
``stop`` ends one or all, ``running`` describes them. They belong to the application, not to the script that started them - a script that ends leaves them running -
and ``AppContext.shutdown`` stops them. Used by ``ampersift.publish`` and by the ``--metrics`` / ``--mqtt`` command-line options.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional


def _registry(ctx) -> Dict[str, Any]:
    reg = getattr(ctx, "publishers", None)
    if reg is None:
        reg = ctx.publishers = {}
    return reg


def _add(ctx, pub):
    reg = _registry(ctx)
    if pub.id in reg:
        pub.stop()
        raise ValueError(f"{pub.id} is already running; stop it first")
    reg[pub.id] = pub
    return pub


def start_prometheus(host, port: int = 9109, bind: str = "127.0.0.1", token: Optional[str] = None):
    """Start the scrape endpoint on ``bind``:``port`` (0: any free port); ``ValueError`` for a wrong option, ``OSError`` when the port is taken."""
    from .prometheus import MetricsServer
    reg = _registry(host.ctx)
    if f"prometheus-{int(port)}" in reg and int(port):
        raise ValueError(f"the metrics endpoint on port {int(port)} is already running; stop it first")
    server = MetricsServer(host, port, bind, token)
    try:
        server.start()
    except Exception:
        server.stop()
        raise
    return _add(host.ctx, server)


def start_mqtt(host, broker: str, **options):
    """Start an MQTT publisher to ``broker`` (see ``mqtt.MqttPublisher`` for the options); ``ValueError`` for a wrong option. It connects in the background and keeps
    trying: a broker that is down is not an error here."""
    from .mqtt import MqttPublisher
    pub = MqttPublisher(host, broker, **options)
    if pub.id in _registry(host.ctx):
        raise ValueError(f"{pub.id} is already running; stop it first")
    pub.start()
    return _add(host.ctx, pub)


def running(ctx) -> List[Dict[str, Any]]:
    """What is running: one ``stats()`` dict per publisher."""
    return [p.stats() for p in list(_registry(ctx).values())]


def stop(ctx, which: Optional[str] = None) -> int:
    """Stop the publisher with this id (or every one); returns how many were stopped. ``KeyError`` for an id that is not running."""
    reg = _registry(ctx)
    if which is not None and which not in reg:
        raise KeyError(which)
    ids = [which] if which is not None else list(reg)
    for i in ids:
        pub = reg.pop(i)
        try:
            pub.stop()
        except Exception:                                                  # noqa: BLE001  (the rest must still stop)
            pass
    return len(ids)


def stop_all(ctx) -> None:
    stop(ctx)


def start_from_specs(host, specs: List[Dict[str, Any]]) -> List[Any]:
    """Start the publishers a command line asked for (``launch.publish_specs``); all or none - when one cannot start the ones before it are stopped and the error
    (``ValueError`` / ``OSError``) is raised."""
    started: List[Any] = []
    try:
        for spec in specs:
            opts = {k: v for k, v in spec.items() if k != "kind"}
            started.append(start_prometheus(host, **opts) if spec["kind"] == "prometheus" else start_mqtt(host, **opts))
    except Exception:
        for pub in started:
            stop(host.ctx, pub.id)
        raise
    return started


def describe(pub) -> List[str]:
    """Lines that say where a publisher sends to (the start-up message of the command line)."""
    s = pub.stats()
    if s["kind"] == "prometheus":
        return [f"Metrics: {s['url']}" + ("  (bearer token required)" if s["token"] else "")]
    return [f"MQTT: publishing to {s['broker']} under {s['topic']}/  every {s['interval']:g} s"]
