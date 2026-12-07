"""Timestamp accuracy of the device-clock mapper under jitter, drift, stalls and loss."""
import numpy as np
import pytest

from app.devices.clock_sync import ClockMapper

RATE = 100_000.0
DT = 1e9 / RATE


def simulate(duration_s=60.0, *, drift_ppm=0.0, jitter_ms=(0.2, 4.0), chunk=1000, stall_at=None,
             stall_s=0.2, loss_at=None, loss_samples=0, seed=0):
    """Yield (arrival_ns, start_idx, n, true_first_ns) for a device with a drifting clock."""
    rng = np.random.default_rng(seed)
    T0 = 7_000_000_000
    k = 1.0 + drift_ppm * 1e-6
    idx = 0                 # device sample index (what the host counts)
    dev = 0                 # device sample counter (includes lost samples)
    t_arr_prev = 0
    out = []
    n_chunks = int(duration_s * RATE / chunk)
    for c in range(n_chunks):
        dev_first = dev
        if loss_at is not None and c == int(loss_at * RATE / chunk):
            dev += loss_samples                      # samples vanish before the host sees them
            dev_first = dev
        true_end = T0 + (dev_first + chunk) * DT * k
        arrival = true_end + rng.uniform(*jitter_ms) * 1e6
        if stall_at is not None and abs(c - int(stall_at * RATE / chunk)) < int(stall_s * RATE / chunk):
            # host is stalled: data is delivered late, bursting afterwards
            arrival = T0 + (int(stall_at * RATE / chunk) + int(stall_s * RATE / chunk) + 1) * chunk * DT * k
        arrival = max(arrival, t_arr_prev + 1)
        t_arr_prev = arrival
        out.append((int(arrival), idx, chunk, T0 + dev_first * DT * k))
        idx += chunk
        dev += chunk
    return out


def run(chunks, **kw):
    m = ClockMapper(RATE, **kw)
    errs, losses = [], []
    for arrival, idx, n, true_first in chunks:
        t, loss = m.update(arrival, idx, n)
        errs.append(t - true_first)
        if loss:
            losses.append((arrival, loss))
    return np.array(errs), losses


def test_jitter_is_removed_by_the_lower_envelope():
    errs, losses = run(simulate(60.0, jitter_ms=(0.2, 4.0)))
    assert not losses
    steady = errs[200:]
    # arrival jitter is up to 4 ms; the mapped time must be far tighter than that
    assert np.abs(steady).max() < 700_000          # < 0.7 ms
    assert abs(np.median(steady)) < 300_000


def test_device_clock_drift_is_tracked_over_long_runs():
    for ppm in (-80.0, 60.0, 120.0):
        errs, losses = run(simulate(120.0, drift_ppm=ppm, jitter_ms=(0.1, 2.0)))
        assert not losses, f"drift {ppm} ppm was mistaken for loss"
        assert np.abs(errs[500:]).max() < 1_500_000


def test_a_host_stall_is_not_reported_as_loss():
    errs, losses = run(simulate(30.0, stall_at=10.0, stall_s=0.5, jitter_ms=(0.1, 2.0)))
    assert not losses


@pytest.mark.parametrize("lost_ms", [80, 250, 1000])
def test_silent_sample_loss_is_detected_and_quantified(lost_ms):
    lost = int(lost_ms * RATE / 1000)
    chunks = simulate(40.0, jitter_ms=(0.1, 1.5), loss_at=12.0, loss_samples=lost)
    errs, losses = run(chunks)
    assert len(losses) == 1
    arrival, loss = losses[0]
    assert abs(loss.missing_samples - lost) / lost < 0.03          # within 3 %
    # detected within the 3 s persistence window (+ margin) of the event
    assert 12.0 * 1e9 <= (arrival - 7_000_000_000) <= 16.5 * 1e9
    # after re-basing, timestamps are right again
    assert np.abs(errs[-500:]).max() < 1_500_000


def test_no_false_alarm_with_heavy_jitter_and_no_loss():
    errs, losses = run(simulate(90.0, jitter_ms=(0.0, 12.0), seed=3))
    assert not losses


def test_startup_backlog_seen_on_real_hardware_is_not_reported_as_loss():
    """A start-up backlog (arrival offset climbing ~300 ms over ~1 s after start, then draining in ~2 s) is not reported as loss."""
    rng = np.random.default_rng(1)
    chunks = []
    T0 = 7_000_000_000
    idx = 0
    for c in range(int(40.0 * RATE / 512)):                      # real devices send 512-sample packets
        t_dev = T0 + (idx + 512) * DT
        t = t_dev / 1e9 - T0 / 1e9
        if t < 1.0:
            lag_ms = 16 + 292 * t                                # backlog building
        elif t < 2.6:
            lag_ms = 308 * max(0.0, 1 - (t - 1.0) / 1.6) + 2     # ...draining
        else:
            lag_ms = 2.0
        arrival = t_dev + (lag_ms + rng.uniform(0, 2.5)) * 1e6
        chunks.append((int(arrival), idx, 512, T0 + idx * DT))
        idx += 512
    errs, losses = run(chunks)
    assert not losses
    assert np.abs(errs[1200:]).max() < 4_000_000                  # settled to a few ms once the backlog drained


def test_loss_detection_can_be_made_to_see_a_loss_during_warmup_only_after_it():
    """A loss right at the start is still found once warm-up has passed."""
    chunks = simulate(40.0, jitter_ms=(0.1, 1.0), loss_at=2.0, loss_samples=20_000)
    _errs, losses = run(chunks)
    assert len(losses) == 1 and abs(losses[0][1].missing_samples - 20_000) / 20_000 < 0.05
