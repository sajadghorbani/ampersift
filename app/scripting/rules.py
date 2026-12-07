"""UART event rules: text patterns that turn matching UART lines into events (the rules of Tools > UART event rules).

A rule has a ``name`` (the label of its events), a ``pattern`` (text, or a regular expression with ``regex``), optionally ``case`` matching,
the UART ``source`` it applies to (default every UART) and a ``color``. Matching lines become ``pattern`` events on the timeline: see
``ampersift.events(kinds="pattern")`` and ``ampersift.wait_event``.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from ..analysis.rules import PatternRule
from .runtime import ScriptError, current_host


def all() -> List[Dict[str, Any]]:                                    # noqa: A001 - ampersift.rules.all
    """The rules in force, as dicts (``id``, ``name``, ``pattern``, ``regex``, ``case``, ``source_ids``, ``color``, ``enabled``)."""
    return [r.to_dict() for r in current_host().ctx.rules]


def _apply(ctx, rules: List[PatternRule]) -> None:
    ctx.set_rules(rules)
    ctx.save_settings()


def add(name: str, pattern: str, regex: bool = False, case: bool = False, source=None, color: str = "#ffd23f",
        enabled: bool = True) -> Dict[str, Any]:
    """Add a rule; returns it as a dict. ``source`` (a UART device, its name or id) limits it to one UART."""
    host = current_host()
    ids = None
    if source is not None:
        from . import devices
        ids = [devices.device(source).id]
    rule = PatternRule(str(name), str(pattern), bool(regex), bool(case), ids, color, bool(enabled))
    if rule.compile() is None:
        raise ScriptError(f"the pattern {pattern!r} is not a valid regular expression")
    host.call_gui(_apply, host.ctx, list(host.ctx.rules) + [rule])
    return rule.to_dict()


def remove(rule) -> bool:
    """Delete a rule (its name, its id or the dict ``add`` returned); False when there is none."""
    host = current_host()
    key = rule.get("id") if isinstance(rule, dict) else rule
    keep = [r for r in host.ctx.rules if key not in (r.id, r.name)]
    if len(keep) == len(host.ctx.rules):
        return False
    host.call_gui(_apply, host.ctx, keep)
    return True


def clear() -> None:
    """Delete every rule."""
    host = current_host()
    host.call_gui(_apply, host.ctx, [])


def set_enabled(rule, enabled: bool) -> bool:
    """Switch a rule (its name, id or dict) on or off; False when there is none."""
    host = current_host()
    key = rule.get("id") if isinstance(rule, dict) else rule
    found: Optional[PatternRule] = next((r for r in host.ctx.rules if key in (r.id, r.name)), None)
    if found is None:
        return False
    updated = [PatternRule.from_dict({**r.to_dict(), "enabled": bool(enabled)}) if r is found else r for r in host.ctx.rules]
    host.call_gui(_apply, host.ctx, updated)
    return True
