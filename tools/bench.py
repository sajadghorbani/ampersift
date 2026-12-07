"""Benchmarks of the decoder, display queries and long-recording analysis.  Run:  python tools/bench.py [minutes_of_recording]

Measures
  1. PPK2 decode throughput: stock ppk2-api get_samples vs this project's numpy decoder
  2. Latency of the display-decimated envelope query on one second of one device
  3. Display query / statistics / peak-search latency on a long recording (default 10 min @ 100 kSa/s)
"""
from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from app.analysis.peaks import find_peaks  # noqa: E402
from app.devices.ppk2_decode import Calibration, Ppk2Decoder  # noqa: E402
from app.storage.power_stream import PowerStream  # noqa: E402
from app.storage.recording import PowerWriter, open_recording, _atomic_json  # noqa: E402


def timeit(fn, n=5):
    best = 1e9
    for _ in range(n):
        t = time.perf_counter()
        fn()
        best = min(best, time.perf_counter() - t)
    return best


def bench_decode():
    from test_ppk2_decode import fake_api, make_raw
    rng = np.random.default_rng(0)
    api = fake_api()
    n = 200_000
    buf = make_raw(rng, n, range_stay=5000).tobytes()
    dec = Ppk2Decoder(Calibration.from_api(api))
    t_np = timeit(lambda: dec.decode(buf), 3)
    api2 = fake_api()
    t_stock = timeit(lambda: api2.get_samples(buf), 2)
    print("1. decode 200k samples (realistic range changes)")
    print(f"     stock ppk2-api get_samples : {n / t_stock / 1e6:6.2f} MSa/s   ({100e3 / (n / t_stock) * 100:.1f} % of one core at 100 kSa/s)")
    print(f"     numpy decoder              : {n / t_np / 1e6:6.2f} MSa/s   ({100e3 / (n / t_np) * 100:.2f} % of one core)")


def bench_display_query():
    n = 100_000
    x = np.random.default_rng(1).random(n).astype(np.float32)
    s = PowerStream("b", "b", 100_000.0, retention_s=30)
    s.begin_run(0)
    s.append(x, None, 0)
    t_env = timeit(lambda: s.query_envelope(0, 1e9, 2000), 20)
    env = s.query_envelope(0, 1e9, 2000)[0]
    print("2. one second of one device at 100 kSa/s")
    print(f"     decimated envelope : {t_env * 1000:7.2f} ms, {len(env.t_ns)} columns")


def bench_long(minutes: float):
    n = int(minutes * 60 * 100_000)
    tmp = Path(tempfile.mkdtemp(prefix="ippk_bench_"))
    d = tmp / "bench"
    (d / "power").mkdir(parents=True)
    (d / "uart").mkdir()
    s = PowerStream("p", "Bench", 100_000.0, retention_s=1.0, with_logic=True)
    w = PowerWriter(d / "power", s, print)
    s.add_listener(w)
    rng = np.random.default_rng(5)
    s.begin_run(0)
    chunk = 1_000_000
    t0 = time.perf_counter()
    for pos in range(0, n, chunk):
        m = min(chunk, n - pos)
        x = (3.0 + rng.normal(0, 0.1, m)).astype(np.float32)
        # a 6 ms, 8 mA burst every 2 s
        for st in range((-pos) % 200_000, m, 200_000):
            x[st:st + 600] = 8000.0
        lg = np.zeros(m, np.uint8)
        s.append(x, lg, int(pos * 1e4))
    w.close()
    gen = time.perf_counter() - t0
    _atomic_json(d / "manifest.json", {"format": "ippk-recording", "format_version": 1, "app_version": "bench", "name": "bench",
                                     "status": "complete", "clock": {"t0_wall_ns": 0, "t0_perf_ns": 0},
                                     "sources": [{"id": "p", "kind": "ppk2", "name": "Bench", "color": "#4aa3ff",
                                                  "power": {"rate_hz": 100000.0, "with_logic": True}}]})
    size = (d / "power" / "p.f32").stat().st_size / 1e6
    t = time.perf_counter()
    sess = open_recording(d)
    t_open = time.perf_counter() - t
    st = sess.streams["p"]
    a, b = st.time_range()
    t_env_full = timeit(lambda: st.query_envelope(a, b, 2000), 10)
    t_env_zoom = timeit(lambda: st.query_envelope(a + 60e9, a + 60.05e9, 2000), 10)
    t_stats_full = timeit(lambda: st.stats(a, b), 10)
    t_peaks = timeit(lambda: find_peaks(st, a, b, 1000.0), 1)
    pk = len(find_peaks(st, a, b, 1000.0))
    print(f"3. {minutes:g}-minute recording at 100 kSa/s ({n / 1e6:.0f} M samples, {size:.0f} MB raw; written in {gen:.1f} s)")
    print(f"     open (pyramid on disk, memory-mapped): {t_open * 1000:8.1f} ms")
    print(f"     whole-recording envelope, 2000 columns: {t_env_full * 1000:8.2f} ms")
    print(f"     50 ms zoom inside it                  : {t_env_zoom * 1000:8.2f} ms")
    print(f"     exact statistics over the whole file  : {t_stats_full * 1000:8.2f} ms")
    print(f"     peak search ({pk} events, block-skipping): {t_peaks * 1000:8.1f} ms")
    sess.close()


if __name__ == "__main__":
    mins = float(sys.argv[1]) if len(sys.argv) > 1 else 10.0
    bench_decode()
    bench_display_query()
    bench_long(mins)
