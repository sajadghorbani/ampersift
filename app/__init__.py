"""Ampersift - multi-device PPK2 power profiling and UART analysis (Python package: app)."""

__version__ = "2.0.0"
__app_name__ = "Ampersift"
__tagline__ = "Power & UART analyzer for the Nordic PPK2"

# NumPy loads some submodules lazily on first attribute access.  Doing that concurrently from several worker
# threads (simulated devices call np.random.default_rng right after connecting) can crash the interpreter on
# Windows, so they are imported here, once, on the importing (main) thread.
import importlib  # noqa: E402

for _module in ("numpy.random", "numpy.linalg"):
    importlib.import_module(_module)
