"""The ``ampersift-client`` package (clients/python): its two modules are the application's client, it needs nothing of the application, it builds as a wheel, and a program
that imports only it can drive a ``--serve`` process. Simulated devices only."""
import os
import shutil
import subprocess
import sys
import textwrap
import time
import tomllib
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import sync_client  # noqa: E402

PKG = ROOT / "clients" / "python"
TOKEN = "client-pkg-token"


def test_the_packaged_modules_are_the_ones_of_the_application():
    assert sync_client.differing() == [], "run python tools/sync_client.py"
    assert sync_client.main(["--check"]) == 0


def test_the_sync_tool_notices_a_difference_and_a_missing_copy(tmp_path, monkeypatch):
    target = tmp_path / "ampersift_client"
    target.mkdir()
    for n in sync_client.FILES:
        shutil.copy(sync_client.SOURCE / n, target / n)
    monkeypatch.setattr(sync_client, "TARGET", target)
    assert sync_client.differing() == []
    (target / "client.py").write_text("# changed\n", encoding="utf-8")
    (target / "wsproto.py").unlink()
    assert sync_client.differing() == ["client.py", "wsproto.py"] and sync_client.main(["--check"]) == 1
    assert sync_client.main([]) == 0 and sync_client.differing() == []


def test_the_metadata_matches_the_application_and_asks_for_no_dependency():
    from app import __version__
    meta = tomllib.loads((PKG / "pyproject.toml").read_text(encoding="utf-8"))
    assert meta["project"]["name"] == "ampersift-client" and meta["project"]["version"] == __version__ and meta["project"]["dependencies"] == []
    assert "numpy" in meta["project"]["optional-dependencies"] and meta["tool"]["setuptools"]["packages"] == ["ampersift_client"]
    init = (PKG / "ampersift_client" / "__init__.py").read_text(encoding="utf-8")
    assert f'__version__ = "{__version__}"' in init


def test_the_package_imports_without_the_application_and_without_numpy(tmp_path):
    code = textwrap.dedent(f"""
        import sys
        sys.modules["numpy"] = None                                    # (import numpy now raises ImportError)
        sys.path.insert(0, {str(PKG)!r})
        import ampersift_client as c
        print(sorted(c.__all__), c.client.np is None, [m for m in sys.modules if m == "app" or m.startswith("app.")])
        """)
    p = subprocess.run([sys.executable, "-c", code], cwd=str(tmp_path), capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    assert "'connect'" in p.stdout and "True" in p.stdout and p.stdout.strip().endswith("[]")


def test_a_wheel_builds_and_holds_the_package_and_nothing_of_the_application(tmp_path):
    src = tmp_path / "src"
    shutil.copytree(PKG, src, ignore=shutil.ignore_patterns("__pycache__", "build", "*.egg-info"))
    out = tmp_path / "wheels"
    p = subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation", "-w", str(out), str(src)], capture_output=True, text=True, timeout=300)
    if p.returncode != 0 and ("No module named" in p.stderr or "setuptools" in p.stderr):
        pytest.skip(f"cannot build a wheel here: {p.stderr.strip().splitlines()[-1]}")
    assert p.returncode == 0, p.stderr
    wheel = next(out.glob("ampersift_client-*.whl"))
    names = zipfile.ZipFile(wheel).namelist()
    assert {"ampersift_client/__init__.py", "ampersift_client/client.py", "ampersift_client/wsproto.py"} <= set(names)
    assert not [n for n in names if n.startswith(("app/", "tests/")) or n.endswith(("server.py", "rpc.py"))]
    meta = next(n for n in names if n.endswith("METADATA"))
    text = zipfile.ZipFile(wheel).read(meta).decode("utf-8")
    assert "Name: ampersift-client" in text and "Provides-Extra: numpy" in text and "Requires-Dist: numpy" in text and "Requires-Python: >=3.11" in text


def test_a_program_with_only_the_package_drives_a_serve_process(tmp_path):
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    proc = subprocess.Popen([sys.executable, "-m", "app", "--config-dir", str(tmp_path / "cfg"), "--serve", "--simulate", "--api", "0", "--api-token", TOKEN],
                            cwd=str(ROOT), env=env, stderr=subprocess.PIPE, text=True)
    try:
        url = None
        end = time.time() + 60
        while time.time() < end and url is None:
            line = proc.stderr.readline()
            if not line:
                break
            if "ws://" in line:
                url = line.strip()
        assert url
        script = tmp_path / "other_program.py"
        script.write_text(textwrap.dedent(f"""
            import sys
            sys.path.insert(0, {str(PKG)!r})
            from ampersift_client import connect, RemoteError
            with connect({url!r}, {TOKEN!r}) as ap:
                print("DEVICES", sorted(d.name for d in ap.devices()))
                print("INFO", ap.server_info()["app"])
                ap.marker("from the client package")
                print("EVENTS", [e["label"] for e in ap.events()][-1:])
                try:
                    ap.scope("nothing")
                except RemoteError as exc:
                    print("ERROR", exc.type)
            print("APP IMPORTED", "app" in sys.modules)
            """), encoding="utf-8")
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        p = subprocess.run([sys.executable, str(script)], cwd=str(elsewhere), capture_output=True, text=True, timeout=120)
        assert p.returncode == 0, p.stderr
        assert "DEVICES ['Sim PPK A', 'Sim PPK B', 'Sim UART A', 'Sim UART B']" in p.stdout and "INFO Ampersift" in p.stdout
        assert "EVENTS ['from the client package']" in p.stdout and "ERROR " in p.stdout and "APP IMPORTED False" in p.stdout
    finally:
        proc.terminate()
        try:
            proc.wait(15)
        except subprocess.TimeoutExpired:
            proc.kill()
