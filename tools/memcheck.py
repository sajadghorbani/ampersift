"""Process memory helper (no psutil dependency) and a standalone long-run memory check.

    python tools/memcheck.py [seconds]

Runs 4 simulated PPK2 (100 kSa/s each) + 2 UART sources with a recording active and prints the
resident-set size over time, to show that live memory is bounded.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path


_WIN = None


def _win_setup():
    import ctypes
    from ctypes import wintypes

    class PMC(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]

    k32, psapi = ctypes.WinDLL("kernel32"), ctypes.WinDLL("psapi")
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    return PMC, k32, psapi


def rss_mb() -> float:
    """Resident set size of this process in MB."""
    global _WIN
    if sys.platform == "win32":
        import ctypes
        if _WIN is None:
            _WIN = _win_setup()          # define the ctypes types once, not on every call
        PMC, k32, psapi = _WIN
        pmc = PMC()
        pmc.cb = ctypes.sizeof(PMC)
        if not psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
            raise OSError("GetProcessMemoryInfo failed")
        return pmc.WorkingSetSize / 1e6
    with open("/proc/self/statm") as fh:
        return int(fh.read().split()[1]) * 4096 / 1e6


def run(seconds: float = 40.0, retention_s: float = 5.0, record: bool = True, tmp: Path | None = None,
        max_log_lines: int = 2000):
    import tempfile
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from app.devices.manager import SourceManager
    from app.devices.specs import KIND_PPK2, KIND_UART, SimParams, SourceSpec
    from app.storage.recording import Recorder
    from app.storage.session import Session

    tmp = tmp or Path(tempfile.mkdtemp(prefix="ippk_mem_"))
    sess = Session("mem", retention_s=retention_s, max_log_lines=max_log_lines)
    mgr = SourceManager(sess)
    specs = []
    for i in range(4):
        s = SourceSpec.new(KIND_PPK2, f"P{i}", simulated=True)
        s.sim = SimParams(seed=i + 1, period_s=0.25).to_dict()
        specs.append(s)
    for i in range(2):
        s = SourceSpec.new(KIND_UART, f"U{i}", simulated=True)
        s.sim = SimParams(seed=i + 1, period_s=0.05).to_dict()      # chatty: many lines
        specs.append(s)
    for s in specs:
        mgr.add(s)
    rec = Recorder(sess, tmp, "mem", sources_config=lambda: [s.to_dict() for s in specs], hub=mgr.hub) if record else None
    mgr.connect_all()
    if rec:
        rec.start()
    series = []
    t_end = time.time() + seconds
    while time.time() < t_end:
        time.sleep(2.0)
        series.append((time.time() - (t_end - seconds), rss_mb(), sum(s.total_samples for s in sess.streams.values()),
                       len(sess.log)))
    snap = mgr.snapshot()
    mgr.disconnect_all()
    path = rec.stop() if rec else None
    mgr.shutdown()
    return series, snap, path


if __name__ == "__main__":
    secs = float(sys.argv[1]) if len(sys.argv) > 1 else 40.0
    series, snap, path = run(secs)
    print(f"{'t(s)':>6} {'RSS MB':>8} {'samples':>12} {'log rows':>9}")
    for t, rss, n, lines in series:
        print(f"{t:6.0f} {rss:8.1f} {n:12,} {lines:9,}")
    print("recording:", path)
