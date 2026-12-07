"""Screenshots of the dialogs and the sidebar (to check that they stay uncluttered).

    python tools/shot_dialogs.py [output_dir]
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ui_harness import get_app, grab, pump  # noqa: E402

from app.config.settings import Settings  # noqa: E402
from app.devices.specs import KIND_PPK2, KIND_UART  # noqa: E402
from app.ui.annotations import SpanNoteDialog  # noqa: E402
from app.ui.automation import AutomationDialog  # noqa: E402
from app.ui.context import AppContext  # noqa: E402
from app.ui.dialogs import Ppk2Dialog, UartDialog  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402
from app.ui.portpicker import PortPickerDialog  # noqa: E402


def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.gettempdir())
    out.mkdir(parents=True, exist_ok=True)
    app = get_app()
    tmp = Path(tempfile.mkdtemp(prefix="ippk_dlg_"))
    settings = Settings(tmp / "settings.json")
    settings.prefs["recordings_dir"] = str(tmp / "rec")
    ctx = AppContext(settings)
    win = MainWindow(ctx, restore_workspace=False)
    win.resize(1536, 960)
    win.show()
    pump(app, 0.5)
    grab(win, str(out / "dlg_empty_main.png"))                         # empty sidebar states
    win.add_demo_sources()
    pump(app, 2.0)
    ppk = next(s for s in ctx.manager.specs.values() if s.kind == KIND_PPK2)
    uart = next(s for s in ctx.manager.specs.values() if s.kind == KIND_UART)
    dialogs = {
        "automation": AutomationDialog(win, {"caption": "Flash", "color": "#21c07a", "shell": "bash", "command": "echo hi"}),
        "span": SpanNoteDialog(win, "sending"),
        "ppk2": Ppk2Dialog(win, ppk),
        "uart": UartDialog(win, uart),
        "picker": PortPickerDialog(win, "Detect PPK2 devices", "Tick the PPK2 devices to add.", lambda: [], uart=False,
                                   names=lambda i: f"PPK2 #{i + 1}", configured=lambda: set(), details="(details)"),
    }
    for name, dlg in dialogs.items():
        dlg.show()
        pump(app, 0.4)
        grab(dlg, str(out / f"dlg_{name}.png"))
        dlg.close()
    print("wrote", out)


if __name__ == "__main__":
    main()
