"""Acquisition profiles: the sources and UART rules saved under a name (Acquisition > Profiles).

``save`` keeps the present sources and rules, ``load`` replaces the present sources by a profile's (nothing is connected: use
``ampersift.connect_all()``), ``delete`` forgets one.
"""
from __future__ import annotations

from typing import List

from .runtime import ScriptError, current_host


def names() -> List[str]:
    """The saved profiles, sorted."""
    return current_host().ctx.settings.profile_names()


def _save(ctx, name: str) -> None:
    ctx.settings.save_profile(name, list(ctx.manager.specs.values()), ctx.rules)
    ctx.active_profile = name
    ctx.save_settings()


def save(name: str) -> None:
    """Save the sources and rules as profile ``name`` (replacing one of that name)."""
    host = current_host()
    if not str(name).strip():
        raise ScriptError("a profile needs a name")
    host.call_gui(_save, host.ctx, str(name).strip())


def _install(ctx, name: str, specs, rules) -> None:
    for spec in specs:
        ctx.manager.add(spec)
    ctx.set_rules(rules)
    ctx.active_profile = name
    ctx.sources_changed.emit()
    ctx.save_settings()


def load(name: str) -> List[str]:
    """Replace the present sources (they are disconnected and removed; recorded data stays) and rules by those of profile ``name``.
    Returns the names of the sources it made."""
    host = current_host()
    ctx = host.ctx
    if name not in ctx.settings.data["profiles"]:
        raise ScriptError(f"there is no profile {name!r}; the profiles are {', '.join(map(repr, names())) or 'none'}")
    specs, rules = ctx.settings.load_profile(name)
    for sid in list(ctx.manager.specs):
        ctx.manager.remove(sid)
    host.call_gui(_install, ctx, name, specs, rules)
    return [s.name for s in specs]


def delete(name: str) -> None:
    """Delete profile ``name``."""
    host = current_host()

    def drop(ctx) -> None:
        ctx.settings.delete_profile(name)
        ctx.save_settings()
    host.call_gui(drop, host.ctx)
