import sys

from .main import run

if __name__ == "__main__":              # (a multiprocessing child re-imports this module: it must not start the GUI)
    sys.exit(run())
