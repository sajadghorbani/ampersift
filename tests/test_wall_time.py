"""Wall-clock text must never raise: a cursor or axis tick can fall on a time the C library cannot convert (before 1970 on Windows,
NaN, infinity, absurdly large values), for example in a recording whose clock anchor is 0."""
import math
import time
import types

import pytest

pytest.importorskip("PyQt6")

from app.core.clock import SessionClock, wall_text  # noqa: E402


def test_wall_text_formats_like_strftime_with_truncated_decimals():
    w = 1_700_000_000.9996
    text = wall_text(w, "%H:%M:%S", 3)
    assert text == time.strftime("%H:%M:%S", time.localtime(1_700_000_000)) + ".999"       # no carry into the seconds
    assert wall_text(w, "%H:%M:%S", 0) == time.strftime("%H:%M:%S", time.localtime(1_700_000_000))
    assert wall_text(1_700_000_000.0, "%Y-%m-%d %H:%M:%S", 2).endswith(".00")


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, 1e30])
def test_wall_text_is_empty_for_times_that_never_convert(bad):
    assert wall_text(bad) == ""


@pytest.mark.parametrize("early", [-1.0, -1e6, -86400 * 365.0])
def test_wall_text_never_raises_before_1970(early):
    text = wall_text(early)                 # Windows cannot convert these (empty text), other platforms can
    assert isinstance(text, str)


def test_power_chart_timestamp_survives_a_negative_wall_clock():
    from app.ui.panels.power_chart import PowerChartPanel
    stub = types.SimpleNamespace(time_mode="wall", _clock_wall0=lambda: -5_000_000.0)
    text = PowerChartPanel.format_timestamp(stub, 1.25)
    assert isinstance(text, str) and text                                # the traceback of the report: OSError [Errno 22]
    stub2 = types.SimpleNamespace(time_mode="wall", _clock_wall0=lambda: math.nan)
    assert PowerChartPanel.format_timestamp(stub2, 1.0)


def test_summary_and_marker_text_survive_a_clock_anchored_at_zero():
    from app.ui.panels.summary import wall_text as summary_wall_text
    sess = types.SimpleNamespace(clock=SessionClock(t0_perf_ns=0, t0_wall_ns=0))
    assert isinstance(summary_wall_text(sess, -3e12), str)               # a time before 1970
    assert summary_wall_text(sess, 5e9)
