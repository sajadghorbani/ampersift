"""Build a single portable ``Ampersift.exe`` (Windows) with PyInstaller.

    python tools/build_exe.py                 # -> dist/Ampersift.exe   (no console window)
    python tools/build_exe.py --console       # keep a console window (see the log, Ctrl+C a --headless server)
    python tools/build_exe.py --clean         # delete build/ and dist/ first
    python tools/build_exe.py --no-test       # skip the self-test of the finished program

The result is one self-contained file: Python, Qt, numpy and everything else are inside it, nothing has to be installed on
the target computer (the PPK2 uses Windows' built-in USB serial driver). On start it unpacks itself to a temporary folder,
so the first launch takes a few seconds. Settings are still kept in ``%APPDATA%\\ippk`` - start it with
``--config-dir <folder>`` (for example a folder next to the exe on a USB stick) to keep everything in one place.

Needs: ``pip install pyinstaller`` (and the requirements of the application) in the same Python that runs this script.
Build on Windows for Windows - PyInstaller does not cross-compile.
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAME = "Ampersift"

# Modules the application never imports; leaving them out saves tens of MB.
EXCLUDES = [
    # other Qt bindings (PyInstaller refuses to bundle two) and big packages that may sit in a crowded Python installation
    "PyQt5", "PySide2", "PySide6", "numba", "llvmlite", "jinja2", "pygments", "win32com", "pythoncom", "pywintypes", "psutil",
    "sphinx", "docutils", "notebook", "jupyter", "sqlalchemy", "torch", "tensorflow", "cv2", "sklearn", "h5py", "yaml", "zmq",
    "tkinter", "matplotlib", "scipy", "pandas", "IPython", "PIL", "OpenGL", "pytest",
    "PyQt6.QtWebEngineCore", "PyQt6.QtWebEngineWidgets", "PyQt6.QtWebEngineQuick", "PyQt6.QtWebChannel", "PyQt6.QtWebSockets",
    "PyQt6.QtQml", "PyQt6.QtQuick", "PyQt6.QtQuick3D", "PyQt6.QtQuickWidgets", "PyQt6.Qt3DCore", "PyQt6.Qt3DRender",
    "PyQt6.QtMultimediaWidgets", "PyQt6.QtBluetooth", "PyQt6.QtNfc", "PyQt6.QtPositioning",
    "PyQt6.QtSensors", "PyQt6.QtSerialPort", "PyQt6.QtDesigner", "PyQt6.QtHelp", "PyQt6.QtPdf", "PyQt6.QtPdfWidgets",
    "PyQt6.QtSql", "PyQt6.QtCharts", "PyQt6.QtDataVisualization", "PyQt6.QtRemoteObjects", "PyQt6.QtSpatialAudio",
]
# Imported lazily (inside functions), so PyInstaller's static scan can miss them.
HIDDEN = ["PyQt6.QtTest", "PyQt6.QtSvg", "PyQt6.QtMultimedia", "serial.tools.list_ports", "serial.tools.list_ports_windows", "ppk2_api.ppk2_api"]       # (QtMultimedia: the LuxProbe camera)


def run(cmd: list, **kw) -> subprocess.CompletedProcess:
    print("+", " ".join(str(c) for c in cmd), flush=True)
    return subprocess.run([str(c) for c in cmd], **kw)


def make_icon(out_dir: Path) -> Path | None:
    """The exe's file icon: the very artwork the window uses (tools/make_icon.py)."""
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen"}
    r = run([sys.executable, ROOT / "tools" / "make_icon.py", out_dir], env=env, cwd=ROOT)
    ico = out_dir / "ampersift.ico"
    return ico if r.returncode == 0 and ico.exists() else None


def version_file(path: Path) -> Path:
    """Windows version resource (Properties > Details of the exe)."""
    sys.path.insert(0, str(ROOT))
    from app import __app_name__, __tagline__, __version__
    nums = (tuple(int(p) for p in __version__.split(".") if p.isdigit()) + (0, 0, 0, 0))[:4]
    path.write_text(f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={nums}, prodvers={nums}, mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', ''),
      StringStruct('FileDescription', {__tagline__!r}),
      StringStruct('FileVersion', {__version__!r}),
      StringStruct('InternalName', {__app_name__!r}),
      StringStruct('OriginalFilename', '{NAME}.exe'),
      StringStruct('ProductName', {__app_name__!r}),
      StringStruct('ProductVersion', {__version__!r})])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ])
""", encoding="utf-8")
    return path


def build_in_venv(args) -> int:
    venv = ROOT / ".build-venv"
    py = venv / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    if not py.exists():
        if run([sys.executable, "-m", "venv", venv]).returncode != 0:
            return 1
    reqs = [l.split("#")[0].strip() for l in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()]
    reqs = [r for r in reqs if r and not r.startswith("pytest")]
    if run([py, "-m", "pip", "install", "--upgrade", "pip", "pyinstaller", *reqs]).returncode != 0:
        return 1
    again = [a for a in sys.argv[1:] if a != "--venv"]
    return run([py, __file__, *again]).returncode


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--console", action="store_true", help="build with a console window (default: windowed)")
    ap.add_argument("--clean", action="store_true", help="remove build/ and dist/ first")
    ap.add_argument("--no-test", action="store_true", help="do not run the packaged program's --selftest afterwards")
    ap.add_argument("--venv", action="store_true",
                    help="build inside a fresh virtual environment (.build-venv, needs internet for pip): the cleanest, smallest result")
    ap.add_argument("--no-upx", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()

    if sys.platform != "win32":
        print("warning: this script is meant for Windows; the result will be a program for this platform", file=sys.stderr)
    if args.venv:
        return build_in_venv(args)
    if importlib.util.find_spec("PyInstaller") is None:
        print("PyInstaller is not installed:  pip install pyinstaller", file=sys.stderr)
        return 2

    os.environ["QT_API"] = "pyqt6"                  # (pyqtgraph's PyInstaller hook picks the binding from this)
    build, dist = ROOT / "build", ROOT / "dist"
    if args.clean:
        for d in (build, dist):
            shutil.rmtree(d, ignore_errors=True)
    work = Path(tempfile.mkdtemp(prefix="ampersift_build_"))
    try:
        ico = make_icon(work)
        cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--onefile", "--name", NAME,
               "--distpath", dist, "--workpath", build, "--specpath", build,
               "--paths", ROOT, "--version-file", version_file(work / "version.txt"),
               "--console" if args.console else "--windowed"]
        if ico:
            cmd += ["--icon", ico]
        for m in EXCLUDES:
            cmd += ["--exclude-module", m]
        for m in HIDDEN + (["otii_tcp_client", "otii_tcp_client.otii_client"] if importlib.util.find_spec("otii_tcp_client") else []) \
                + (["pypdf"] if importlib.util.find_spec("pypdf") else []) \
                + [m for m in ("pyvisa", "pyvisa_py") if importlib.util.find_spec(m)]:         # (pypdf: battery datasheet import; pyvisa: VISA scopes; optional)
            cmd += ["--hidden-import", m]
        cmd += ["--add-data", f"{ROOT / 'app' / 'battery' / 'library'}{os.pathsep}app/battery/library"]       # the built-in battery models
        cmd += ["--add-data", f"{ROOT / 'app' / 'assets' / 'firmware'}{os.pathsep}app/assets/firmware"]       # oscilloscope firmware
        cmd += ["--add-data", f"{ROOT / 'app' / 'luxprobe' / 'models'}{os.pathsep}app/luxprobe/models"]       # LuxProbe's built-in digit model
        cmd += ["--collect-submodules", "app", ROOT / "tools" / "ampersift_entry.py"]
        if run(cmd, cwd=ROOT).returncode != 0:
            print("build failed", file=sys.stderr)
            return 1
    finally:
        shutil.rmtree(work, ignore_errors=True)

    exe = dist / (NAME + (".exe" if sys.platform == "win32" else ""))
    if not exe.exists():
        print(f"expected {exe} but it is missing", file=sys.stderr)
        return 1
    print(f"\nbuilt {exe}  ({exe.stat().st_size / 1e6:.1f} MB)")
    if not args.no_test:
        print("running the self-test of the packaged program ...", flush=True)
        r = run([exe, "--selftest"], capture_output=True, text=True, timeout=180)
        out = (r.stdout or "") + (r.stderr or "")
        if not out.strip():
            out = "(no output - a windowed build prints only when started from a terminal; use --console to see it)\n"
        print(out)
        if r.returncode != 0:
            print("self-test FAILED", file=sys.stderr)
            return 1
        print("self-test passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
