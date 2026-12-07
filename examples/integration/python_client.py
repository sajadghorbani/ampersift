"""Drive a running Ampersift (window or --serve) from another Python program with the ampersift-client package (pip install clients/python).

    python python_client.py ws://127.0.0.1:8766 TOKEN
"""
import sys

from ampersift_client import connect

url, token = sys.argv[1], sys.argv[2]
with connect(url, token) as ap:
    info = ap.server_info()
    print("application:", info["app"], info["version"], "(read-only)" if info["read_only"] else "")
    for d in ap.devices():
        print(f"  {d.name:<20} {d.kind}")

    sub = ap.subscribe("events")                          # live: each new event as the application adds it (kept until get())
    ap.marker("python_client.py was here")
    pushed = sub.get(timeout=5)
    print("pushed:", pushed["event"]["label"])
    sub.close()

    for e in ap.events()[-3:]:
        print("event:", e["label"])

    job = ap.run_script("import ampersift as ap\nprint('devices in the application:', len(ap.devices()))", on_output=lambda stream, text: print(text, end=""))
    job.wait(timeout=30)
    job.raise_for_failure()
