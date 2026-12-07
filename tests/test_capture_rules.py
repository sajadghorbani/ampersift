"""Capture rules, the pure part: validation, when a channel rule or an event rule fires, the holdoff and the limits. No Qt, no devices."""
import numpy as np

from app.analysis import capture_rules as cr
from app.analysis.capture_rules import CaptureRule, RuleState
from app.core.events import KIND_EXTERNAL, KIND_MARKER, KIND_PATTERN, Event

S = 1_000_000_000


def channel_rule(**kw):
    return CaptureRule(**{"name": "spike", "channel": "PPK A · I", "above": 0.05, **kw})


def readings(values, t0=1.0, step=0.01):
    """Readings with no envelope: ``(t_ns, lo, hi)`` of equally spaced values."""
    v = np.asarray(values, dtype=float)
    return (t0 * S + np.arange(len(v)) * int(step * S)).astype(np.int64), v, v


# ===================================================================================================== the rule
def test_a_rule_is_checked_and_describes_itself():
    assert channel_rule().problems() == [] and CaptureRule("e", when="event", event="ERROR").problems() == []
    cases = (
        (dict(name=" "), "needs a name"),
        (dict(when="sometimes"), "'when' is 'sometimes'"),
        (dict(channel=""), "needs a channel"),
        (dict(above=None, below=None), "needs 'above' or 'below'"),
        (dict(above=1.0, below=2.0), "'below' (2) must be less than 'above' (1)"),
        (dict(arm="fire"), "'arm' is 'fire'"),
        (dict(frames=0), "'frames' must be between 1 and 50"),
        (dict(frames=51), "'frames' must be between 1 and 50"),
        (dict(hold_s=-1.0), "cannot be negative"),
        (dict(max_fires=-1), "'max_fires'"),
    )
    for changes, text in cases:
        got = channel_rule(**changes).problems()
        assert any(text in p for p in got), (changes, got)
    ev = CaptureRule("e", when="event", event="(", regex=True, kinds=["pattern", "nonsense"])
    assert any("not a valid regular expression" in p for p in ev.problems()) and any("unknown event kind" in p for p in ev.problems())
    assert any("at least one kind" in p for p in CaptureRule("e", when="event", kinds=[]).problems())
    assert channel_rule(below=0.001, hold_s=0.5).describe() == "PPK A · I > 0.05 or < 0.001 for 0.5 s"
    assert CaptureRule("e", when="event", event="boot").describe() == "pattern event containing 'boot'"
    assert CaptureRule("e", when="event", event="E\\d+", regex=True, kinds=["pattern", "marker"]).describe() == "pattern/marker event matching /E\\d+/"


def test_a_rule_is_saved_and_loaded_as_a_dict_and_ignores_unknown_keys():
    r = channel_rule(scope="DPO4034", frames=3, folder="C:/x", below=0.0, kinds=["pattern", "marker"])
    d = r.to_dict()
    assert cr.CaptureRule.from_dict(d) == r
    again = cr.CaptureRule.from_dict({**d, "future_option": 1})
    assert again == r and again is not r and again.kinds == ["pattern", "marker"]
    assert len({channel_rule().id for _ in range(20)}) == 20


# ===================================================================================================== channels
def test_a_spike_fires_once_at_its_first_reading_and_a_new_excursion_fires_again():
    rule, st = channel_rule(holdoff_s=0.0), RuleState()
    t, lo, hi = readings([0.01, 0.01, 0.2, 0.3, 0.2, 0.01, 0.01, 0.1, 0.01])
    got = cr.feed_channel(rule, st, t, lo, hi)
    assert got == [int(t[2]), int(t[7])] and st.fires == 2 and st.since_ns is None


def test_a_reading_from_an_earlier_poll_is_not_looked_at_twice():
    rule, st = channel_rule(), RuleState()
    t, lo, hi = readings([0.01, 0.2, 0.2])
    assert cr.feed_channel(rule, st, t, lo, hi) == [int(t[1])]
    assert cr.feed_channel(rule, st, t, lo, hi) == []                           # (the same window again: nothing new)
    t2, lo2, hi2 = readings([0.01, 0.01], t0=1.5)
    assert cr.feed_channel(rule, st, np.concatenate([t, t2]), np.concatenate([lo, lo2]), np.concatenate([hi, hi2])) == []
    assert cr.feed_channel(rule, st, t[:0], lo[:0], hi[:0]) == [] and st.fires == 1


def test_an_excursion_that_goes_on_across_polls_fires_once():
    rule, st = channel_rule(holdoff_s=0.0), RuleState()
    a = readings([0.01, 0.2, 0.2], t0=1.0)
    b = readings([0.2, 0.2, 0.01], t0=1.03)
    assert cr.feed_channel(rule, st, *a) == [int(a[0][1])]
    assert cr.feed_channel(rule, st, *b) == [] and st.fires == 1 and st.since_ns is None


def test_the_hold_time_is_the_length_of_the_excursion_that_makes_a_rule_fire():
    rule, st = channel_rule(hold_s=0.05, holdoff_s=0.0), RuleState()
    t, lo, hi = readings([0.01, 0.2, 0.2, 0.01, 0.2, 0.2, 0.2, 0.2, 0.2, 0.2, 0.2, 0.01])      # (a 20 ms blip, then 70 ms out)
    assert cr.feed_channel(rule, st, t, lo, hi) == [int(t[4])] and st.fires == 1
    short = channel_rule(hold_s=0.5)
    assert cr.feed_channel(short, RuleState(), *readings([0.2] * 10)) == []                      # (90 ms is not 500 ms)


def test_below_and_above_together_make_a_window_and_nan_is_never_a_violation():
    rule = channel_rule(above=3.6, below=3.0, holdoff_s=0.0)
    t, lo, hi = readings([3.3, 3.3, 2.9, 3.3, 3.7, np.nan, 3.3])
    assert cr.feed_channel(rule, RuleState(), t, lo, hi) == [int(t[2]), int(t[4])]
    only_nan = readings([np.nan, np.nan, 3.3])
    assert cr.feed_channel(rule, RuleState(), *only_nan) == []


def test_an_envelope_catches_a_spike_that_the_mean_does_not_show():
    rule, st = channel_rule(above=0.05), RuleState()
    t = (1 * S + np.arange(5) * 10_000_000).astype(np.int64)
    mean = np.full(5, 0.01)
    hi = np.array([0.01, 0.01, 0.08, 0.01, 0.01])                                # (one column holds a 0.08 A peak, its mean is 0.01)
    assert cr.feed_channel(rule, st, t, mean, hi) == [int(t[2])]
    below = channel_rule(above=None, below=0.002)
    lo = np.array([0.01, 0.01, 0.0005, 0.01, 0.01])
    assert cr.feed_channel(below, RuleState(), t, lo, mean) == [int(t[2])]


def test_the_holdoff_ignores_an_excursion_that_begins_inside_it_even_if_it_goes_on():
    rule, st = channel_rule(holdoff_s=1.0), RuleState()
    a = readings([0.2, 0.01], t0=1.0)
    assert cr.feed_channel(rule, st, *a) == [int(a[0][0])]
    b = readings([0.2, 0.2, 0.2, 0.2], t0=1.5)                                  # begins 0.5 s after the capture: ignored ...
    assert cr.feed_channel(rule, st, *b) == []
    c = readings([0.2, 0.2, 0.01, 0.2], t0=3.0)                                 # ... however long it lasts; the next one is a new excursion
    assert cr.feed_channel(rule, st, *c) == [int(c[0][3])] and st.fires == 2


def test_a_rule_that_is_spent_never_fires_again():
    rule, st = channel_rule(holdoff_s=0.0, max_fires=2), RuleState()
    t, lo, hi = readings([0.2, 0.01] * 5)
    assert len(cr.feed_channel(rule, st, t, lo, hi)) == 2 and st.fires == 2
    assert not cr.ready(rule, st, 100 * S)


# ===================================================================================================== events
def event(label, kind=KIND_PATTERN, t=1.0, data=None):
    return Event(t_ns=int(t * S), kind=kind, label=label, data=data or {})


def test_an_event_rule_matches_kind_and_text_and_never_its_own_marker():
    rule = CaptureRule("watchdog", when="event", event="watchdog", kinds=["pattern", "marker"])
    assert cr.matches_event(rule, event("WATCHDOG reset")) and cr.matches_event(rule, event("my watchdog", KIND_MARKER))
    assert not cr.matches_event(rule, event("watchdog", KIND_EXTERNAL)) and not cr.matches_event(rule, event("boot"))
    assert not cr.matches_event(rule, event("watchdog", KIND_MARKER, data={cr.DATA_KEY: rule.id}))      # (its own capture marker)
    any_label = CaptureRule("any", when="event", kinds=["external"])
    assert cr.matches_event(any_label, event("anything", KIND_EXTERNAL)) and not cr.matches_event(any_label, event("x", KIND_PATTERN))
    rx = CaptureRule("rx", when="event", event=r"E-?\d{3}", regex=True)
    assert cr.matches_event(rx, event("fault E-042 raised")) and not cr.matches_event(rx, event("fault e 42"))
    assert not cr.matches_event(CaptureRule("bad", when="event", event="(", regex=True), event("(")) and not cr.matches_event(channel_rule(), event("x"))
    rule.enabled = False
    assert not cr.matches_event(rule, event("watchdog"))


def test_event_rules_apply_the_holdoff_and_the_limit():
    rule, st = CaptureRule("e", when="event", event="x", holdoff_s=2.0, max_fires=2), RuleState()
    assert cr.feed_event(rule, st, event("x", t=1.0)) and not cr.feed_event(rule, st, event("x", t=2.0))
    assert not cr.feed_event(rule, st, event("other", t=9.0)) and st.fires == 1
    assert cr.feed_event(rule, st, event("x", t=3.5)) and not cr.feed_event(rule, st, event("x", t=30.0)) and st.fires == 2
