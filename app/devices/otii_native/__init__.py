"""Vendored Qoitech Otii drivers (native, no Otii desktop application).

Two independent drivers for the two Otii product generations live here, copied
from the ``otii-native`` reference toolkit so that Ampersift can talk to an Otii
directly instead of going through the Otii desktop application's TCP server:

``arc_serial`` (``ARC_PROTOCOL.md``)
    The **Otii 2** Arc serial text protocol over its USB CDC port
    (VID 0x0FCE / PID 0xD1E6, 115200 8N1, LF-terminated lines).  This is a real
    *direct USB* driver: no Otii software and no licence are involved.  It only
    speaks for the older firmware generation (hw 1.0-1.3, fw 1.1.x).

``core`` (``OTII3_PROTOCOL.md``)
    The **Otii 3** console JSON protocol of ``otii_core.exe`` (API 5, project
    format 14).  Otii 3 devices use a binary USB packet transport that Qoitech
    has not published, so ``otii_core.exe`` is the supported bridge to them; the
    core needs no desktop application and reserves no Automation Toolbox
    licence.  Live sample frames (``samples_view_binary``) are decoded in
    :mod:`app.devices.otii_direct`.

The two protocol documents next to the modules are the reference write-ups for
the wire formats.  Keep the copied files as close to upstream as possible:
:mod:`app.devices.otii_direct` is the adapter layer and is the only place that
should import these modules.
"""
from __future__ import annotations

from . import arc_serial, core

__all__ = ["arc_serial", "core"]
