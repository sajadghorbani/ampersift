"""Export the application icon (the exact artwork the window, taskbar and dialogs use) for packaging.

    python tools/make_icon.py [output_dir]      ->  ampersift.png (256), ampersift.ico (16..256)
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PyQt6 import QtGui  # noqa: E402

from app.ui.icons import _app_pixmap  # noqa: E402


def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd()
    out.mkdir(parents=True, exist_ok=True)
    app = QtGui.QGuiApplication.instance() or QtGui.QGuiApplication([])
    _app_pixmap(256).save(str(out / "ampersift.png"), "PNG")
    big = _app_pixmap(256).toImage()
    ok = big.save(str(out / "ampersift.ico"), "ICO")          # Qt's ICO writer stores the image it is given
    print("wrote", out / "ampersift.png", "and", out / "ampersift.ico" if ok else "(no ICO writer available; use the PNG)")
    del app


if __name__ == "__main__":
    main()
