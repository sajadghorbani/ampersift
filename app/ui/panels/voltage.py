"""Voltage Control is now the Sweep (``sweep.py``): the same card, for a voltage and for everything else that can be swept.

This module only keeps the old names importable for scripts written against them.
"""
from . import sweep as _sweep

globals().update({name: value for name, value in vars(_sweep).items() if not name.startswith("_")})        # every public name of the Sweep module, as ``from .sweep import *`` gave
VoltagePanel = _sweep.SweepPanel
