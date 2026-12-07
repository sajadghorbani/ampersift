"""Drive a running Ampersift from Python - another program, another computer, a test rig.

    from ampersift_client import connect

    ap = connect("ws://192.168.1.20:8766", token="...")      # the token the application printed (python -m app --api / --serve)
    scope = ap.scope("DPO4034")
    scope.run()
    print(scope.measure("CH1", ["freq", "pk2pk"], frame=scope.wait_frame(timeout=5)))
    ap.close()

Every function of the ``ampersift`` scripting module is a method of the connection and the objects it returns are handles. The modules ``client.py`` and ``wsproto.py``
are copies of ``app/control/`` in the Ampersift repository (``tools/sync_client.py`` keeps them identical); the protocol is in ``docs/CONTROL_API.md`` there.
"""
from .client import Frame, Handle, Remote, RemoteError, Script, Subscription, connect

__version__ = "2.0.0"
__all__ = ["connect", "Remote", "Handle", "Frame", "Script", "Subscription", "RemoteError"]
