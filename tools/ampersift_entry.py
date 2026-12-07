"""Entry point of the packaged (PyInstaller) Ampersift.exe. Not used when running from source (``python -m app``).

* ``multiprocessing.freeze_support()`` first: the PPK2 reader is a ``spawn``-ed child process, and in a frozen program the
  child is this same executable started with ``--multiprocessing-fork ...``.
* A windowed executable has no console, so ``print`` would fail; when started from a terminal we attach to it, otherwise
  the output goes nowhere.
* ``--selftest`` checks the packaged program (imports, Qt, the reader child process, the JPEG encoder) and exits 0/1.
"""
import importlib
import multiprocessing
import os
import sys


def _attach_console() -> None:
    if not getattr(sys, "frozen", False) or sys.platform != "win32":
        return
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        import ctypes
        ok = ctypes.windll.kernel32.AttachConsole(-1)             # ATTACH_PARENT_PROCESS: the terminal that started us
    except Exception:
        ok = False
    for name, mode in (("stdout", "w"), ("stderr", "w")):
        if getattr(sys, name) is None:
            try:
                setattr(sys, name, open("CONOUT$" if ok else os.devnull, mode, encoding="utf-8", errors="replace", buffering=1))
            except OSError:
                setattr(sys, name, open(os.devnull, mode))
    if sys.stdin is None:
        sys.stdin = open(os.devnull)


def selftest() -> int:
    import time
    problems = []

    def check(name, fn):
        try:
            fn()
            print(f"  ok    {name}")
        except Exception as exc:                                   # noqa: BLE001
            problems.append(name)
            print(f"  FAIL  {name}: {type(exc).__name__}: {exc}")

    def imports():
        for name in ("numpy", "serial", "serial.tools.list_ports", "pyqtgraph", "ppk2_api.ppk2_api", "PyQt6.QtTest", "app.main",
                     "app.ui.main_window", "app.web", "app.devices.manager"):
            importlib.import_module(name)

    def reader_process():
        from app.devices.proc_reader import Ppk2ProcessTransport
        from app.devices.specs import Ppk2Params, SimParams
        tr = Ppk2ProcessTransport(Ppk2Params(port="SIM"), sim=SimParams(seed=3).to_dict())
        tr.open()
        try:
            got, end = 0, time.time() + 1.0
            while time.time() < end:
                got += len(tr.read_available())
            assert got > 200_000, f"only {got} bytes from the reader process in 1 s"
        finally:
            tr.close()

    def qt_and_jpeg():
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6 import QtCore, QtGui, QtWidgets
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        img = QtGui.QImage(64, 48, QtGui.QImage.Format.Format_RGB32)
        img.fill(0x336699)
        buf = QtCore.QBuffer()
        buf.open(QtCore.QIODevice.OpenModeFlag.WriteOnly)
        assert img.save(buf, "JPEG", 80) and buf.size() > 100, "no JPEG writer (Qt imageformats plugin missing)"
        from app.ui.icons import app_icon
        assert not app_icon().isNull()
        del app

    def scripting():
        from app.scripting import install_module, runtime
        install_module()
        run = runtime.run_script(runtime.Host(None), "import ampersift as ap\nprint(ap.API_VERSION)\n", timeout=10)
        assert run.state == runtime.FINISHED and run.stdout_text.strip() == ap_version(), run.stderr_text or run.state

    def ap_version():
        from app.scripting import API_VERSION
        return API_VERSION

    def luxprobe():
        importlib.import_module("PyQt6.QtMultimedia")                      # (the Qt camera of the LuxProbe)
        from app.luxprobe import Pipeline, synthetic
        pipe = Pipeline(synthetic.demo_config())
        pipe.warmup = False
        res = pipe.process(synthetic.CameraView(synthetic.DemoBoard(mux=False), noise=0.0).frame(3.0))
        assert res.properties["clock"].valid and res.properties["clock"].value.startswith("10:08"), res.properties["clock"].message
        from app.luxprobe import neural
        assert neural.load_model("").info()["outputs"] == 11                 # (the digit model that comes with LuxProbe was packed)

    print("Ampersift self-test")
    check("imports", imports)
    check("scripting (import ampersift)", scripting)
    check("PPK2 reader child process", reader_process)
    check("Qt + JPEG + icon", qt_and_jpeg)
    check("LuxProbe (a simulated panel read through a tilted camera)", luxprobe)
    print("PASSED" if not problems else "FAILED: " + ", ".join(problems))
    return 1 if problems else 0


if __name__ == "__main__":
    multiprocessing.freeze_support()
    _attach_console()
    if len(sys.argv) == 2 and sys.argv[1] == "--selftest":
        sys.exit(selftest())
    from app.main import run
    sys.exit(run())
