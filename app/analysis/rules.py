"""UART-derived events: configurable text-pattern / regex rules."""
from __future__ import annotations

import re
import uuid
from dataclasses import asdict, dataclass, field
from typing import Callable, Dict, List, Optional, Sequence

from ..core.events import KIND_PATTERN, Event
from ..storage.log_store import LogStoreBase


@dataclass
class PatternRule:
    name: str
    pattern: str
    regex: bool = False
    case: bool = False
    source_ids: Optional[List[str]] = None      # None = every UART source
    color: str = "#ffd23f"
    enabled: bool = True
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:6])

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict) -> "PatternRule":
        names = {"name", "pattern", "regex", "case", "source_ids", "color", "enabled", "id"}
        return PatternRule(**{k: v for k, v in d.items() if k in names})

    def compile(self) -> Optional[Callable[[str], Optional[re.Match]]]:
        try:
            if self.regex:
                rx = re.compile(self.pattern, 0 if self.case else re.IGNORECASE)
            else:
                rx = re.compile(re.escape(self.pattern), 0 if self.case else re.IGNORECASE)
        except re.error:
            return None
        return rx.search


class RuleEngine:
    """Applies rules to log lines and yields events (used live and for offline scans)."""

    def __init__(self, rules: Sequence[PatternRule] = ()) -> None:
        self.set_rules(rules)

    def set_rules(self, rules: Sequence[PatternRule]) -> None:
        compiled = []
        for r in rules:
            if not r.enabled or not r.pattern:
                continue
            fn = r.compile()
            if fn is not None:
                compiled.append((r, fn))
        self._compiled = compiled
        self.rules = list(rules)

    def apply(self, source_id: str, text: str, t_ns: int) -> List[Event]:
        out: List[Event] = []
        for rule, fn in self._compiled:
            if rule.source_ids is not None and source_id not in rule.source_ids:
                continue
            m = fn(text)
            if m:
                data: Dict = {"rule": rule.id, "text": text}
                if m.groupdict():
                    data["groups"] = m.groupdict()
                out.append(Event(t_ns=t_ns, kind=KIND_PATTERN, label=rule.name, source_id=source_id,
                                 color=rule.color, data=data))
        return out

    def first_match_color(self, source_id: str, text: str) -> Optional[str]:
        """Colour of the first matching rule (cheap per-row check for table highlighting)."""
        for rule, fn in self._compiled:
            if rule.source_ids is not None and source_id not in rule.source_ids:
                continue
            if fn(text):
                return rule.color
        return None

    def scan(self, store: LogStoreBase, a: Optional[int] = None, b: Optional[int] = None,
             cancel: Optional[Callable[[], bool]] = None, chunk: int = 20_000) -> List[Event]:
        """Offline: evaluate every rule over [a, b) of a log store."""
        a = store.start if a is None else a
        b = store.end if b is None else b
        out: List[Event] = []
        pos = a
        while pos < b:
            if cancel is not None and cancel():
                break
            end = min(b, pos + chunk)
            times = store.times(pos, end)
            srcs = store.source_indices(pos, end)
            for i, text in enumerate(store.texts(pos, end)):
                sid = store.source_ids[int(srcs[i])]
                out.extend(self.apply(sid, text, int(times[i])))
            pos = end
        return out
