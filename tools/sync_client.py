"""Keep the ``ampersift-client`` package (clients/python) identical to the client the application ships: its ``client.py`` and ``wsproto.py`` are copies of
``app/control/client.py`` and ``app/control/wsproto.py``.

    python tools/sync_client.py            # copy them over
    python tools/sync_client.py --check    # change nothing; exit code 1 when the copies differ (tests/test_client_package.py does the same)
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FILES = ("client.py", "wsproto.py")
SOURCE = ROOT / "app" / "control"
TARGET = ROOT / "clients" / "python" / "ampersift_client"


def text(path: Path) -> str:
    """The file's text with line endings normalised (a checkout may have either)."""
    return path.read_bytes().decode("utf-8").replace("\r\n", "\n")


def differing() -> list:
    """The names of the files whose copy is missing or differs."""
    return [n for n in FILES if not (TARGET / n).is_file() or text(TARGET / n) != text(SOURCE / n)]


def main(argv=None) -> int:
    check = "--check" in (sys.argv[1:] if argv is None else argv)
    bad = differing()
    if check:
        for n in bad:
            print(f"differs: clients/python/ampersift_client/{n}", file=sys.stderr)
        return 1 if bad else 0
    TARGET.mkdir(parents=True, exist_ok=True)
    for n in bad:
        (TARGET / n).write_bytes((SOURCE / n).read_bytes())
        print(f"copied {n}")
    if not bad:
        print("the client package is up to date")
    return 0


if __name__ == "__main__":
    sys.exit(main())
