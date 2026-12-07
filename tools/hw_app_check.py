"""End-to-end check of the real application stack with one real PPK2 (ampere mode, read-only).

    python tools/hw_app_check.py COM4 [seconds]

SourceManager -> PowerWorker -> PowerStream -> Recorder -> reopen the recording -> analysis,
then compares the recorded samples with an independent capture decoded by the stock library.
"""
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.analysis.segments import segment_activity  # noqa: E402
from app.devices.manager import SourceManager  # noqa: E402
from app.devices.specs import KIND_PPK2, Ppk2Params, SourceSpec  # noqa: E402
from app.storage.recording import Recorder, open_recording  # noqa: E402
from app.storage.session import Session  # noqa: E402


def main(port: str, seconds: float) -> int:
    tmp = Path(tempfile.mkdtemp(prefix="ippk_hw_"))
    sess = Session("hw", retention_s=30.0)
    mgr = SourceManager(sess)
    spec = SourceSpec.new(KIND_PPK2, f"PPK2@{port}")
    spec.params = Ppk2Params(port=port, mode="ampere").to_dict()
    mgr.add(spec)
    rec = Recorder(sess, tmp, "hw", sources_config=lambda: [spec.to_dict()], hub=mgr.hub)
    mgr.connect(spec.id)
    t0 = time.time()
    while time.time() - t0 < 10 and mgr.snapshot()[spec.id].state.value != "running":
        time.sleep(0.1)
    print("state:", mgr.snapshot()[spec.id].state.value)
    rec.start()
    time.sleep(seconds)
    snap = mgr.snapshot()[spec.id]
    print(f"live: rate {snap.rate_hz:,.0f} Sa/s, samples {snap.samples_total:,}, dropped exact {snap.dropped_exact}, "
          f"estimated {snap.dropped_estimated}, counter {snap.notes.get('counter')}, queue {snap.queue_fill:.0%}")
    mgr.disconnect(spec.id)
    path = rec.stop()
    errs = [e for e in sess.errors.snapshot() if e.level in ("warning", "error")]
    print("warnings/errors:", [(e.code, e.message) for e in errs] or "none")
    mgr.shutdown()

    rs = open_recording(path)
    st = rs.streams[spec.id]
    a, b = st.time_range()
    stats = st.stats(a, b)
    raw = st.read_raw_idx(0, st.total_samples)
    print(f"recording: {st.total_samples:,} samples, runs {len(st.runs)}, span {(b - a) / 1e9:.3f} s "
          f"(samples/rate = {st.total_samples / st.rate_hz:.3f} s)")
    print(f"stats: mean {stats.mean_ua:.4f} uA, std {stats.std_ua:.4f}, min {stats.min_ua:.3f}, max {stats.max_ua:.3f}, "
          f"lost {stats.n_lost}")
    print(f"pyramid stats vs numpy on raw: mean diff {abs(stats.mean_ua - raw.astype(np.float64).mean()):.2e}, "
          f"std diff {abs(stats.std_ua - raw.astype(np.float64).std()):.2e}")
    env = st.query_envelope(a, b, 1000)[0]
    print(f"envelope: {len(env.t_ns)} columns, min {np.nanmin(env.mn):.3f}, max {np.nanmax(env.mx):.3f} "
          f"(raw min {raw.min():.3f}, max {raw.max():.3f})")
    res = segment_activity(st, a, b)
    print("sleep/active on idle noise:", res.note or f"{len(res.periods)} periods")
    rs.close()
    ok = (snap.dropped_exact == 0 and not errs and abs(stats.mean_ua - raw.astype(np.float64).mean()) < 1e-6)
    print("RESULT:", "OK" if ok else "CHECK ABOVE")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], float(sys.argv[2]) if len(sys.argv) > 2 else 15.0))
