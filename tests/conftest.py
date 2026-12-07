import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for p in (ROOT, ROOT / "tools", ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if sys.platform == "win32":
    os.environ.setdefault("QT_QPA_FONTDIR", r"C:\Windows\Fonts")



import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _offer_simulated_sources(monkeypatch):
    """The UI offers simulated sources only under --simulate; the tests build their sources from them."""
    from app.ui.context import AppContext
    monkeypatch.setattr(AppContext, "simulate", True)


@pytest.fixture(autouse=True)
def _destroy_leftover_widgets(request):
    """Windows a test leaves open are destroyed after the test, while the QApplication exists; freed late, Qt can crash on exit.
    The web-view tests manage their own windows and menus (a menu running its own event loop), so they are left alone."""
    yield
    if "PyQt6.QtWidgets" not in sys.modules or request.module.__name__ == "test_web_view":
        return
    import gc
    from PyQt6 import QtWidgets
    app = QtWidgets.QApplication.instance()
    if app is None:
        return
    for w in QtWidgets.QApplication.topLevelWidgets():
        w.close()
        w.deleteLater()
    gc.collect()
    app.processEvents()


# ----------------------------------------------------------------------------------------------------- shared fixtures of the scripting tests
@pytest.fixture(scope="module")
def app():
    """The Qt application (one per test module)."""
    pytest.importorskip("PyQt6")
    from ui_harness import get_app
    return get_app()


@pytest.fixture
def host(app, tmp_path):
    """A script host (``QtHost``) on a context with no devices, bound as the host of the ``ampersift`` module; stopped and closed afterwards."""
    from ui_harness import make_ctx
    from app.scripting import runtime
    from app.scripting.host import QtHost
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    h = QtHost(ctx)
    runtime.bind_host(h)
    yield h
    runtime.bind_host(None)
    runtime.stop_all(3.0)
    h.close()
    ctx.shutdown()


@pytest.fixture
def capture_rig(host, tmp_path):
    """A connected simulated scope, a published signal and a folder for the files: ``(ctx, scope, signal, folder)``."""
    from app.scripting import install_module
    ap = install_module()
    scope = ap.add_device("scope", simulated=True, connect=True)
    scope.stop()                                                                   # (a simulated scope starts running when it connects)
    sig = ap.signal("level", "A")
    sig.set(0.01)
    return host.ctx, scope, sig, tmp_path / "caps"


@pytest.fixture
def power_rig(tmp_path):
    """A script host with no devices: ``(ampersift, ctx, sleep)`` where ``sleep(seconds)`` runs the Qt event loop meanwhile."""
    pytest.importorskip("PyQt6")
    import time
    from ui_harness import get_app, make_ctx
    from app.scripting import install_module, runtime
    from app.scripting.host import QtHost
    from PyQt6 import QtWidgets
    ap = install_module()
    get_app()
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    host = QtHost(ctx)
    runtime.bind_host(host)

    def sleep(seconds):
        end = time.time() + seconds
        while time.time() < end:
            QtWidgets.QApplication.processEvents()
            time.sleep(0.02)
    yield ap, ctx, sleep
    runtime.bind_host(None)
    runtime.stop_all(3.0)
    host.close()
    ctx.shutdown()
