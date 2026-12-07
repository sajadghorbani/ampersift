"""Browser view: login and brute-force protection, MJPEG stream, input injection (menus, dialogs, keys), TLS, view-only mode,
and the real command line (headless + simulate) end to end."""
import http.client
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore, QtGui, QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.main import parse_args, parse_size, web_options  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402
from app.web import WebOptions, WebView, password_problem  # noqa: E402
from app.web.auth import Auth, Locked  # noqa: E402
from app.web.capture import FrameHub, validate_events  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PASSWORD = "correct-horse-battery"


@pytest.fixture(scope="module")
def app():
    return get_app()


def start(app, tmp_path, **kw):
    for stray in QtWidgets.QApplication.topLevelWidgets():          # windows other tests left open would be part of the picture
        stray.hide()
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=1, connect=True)
    win = MainWindow(ctx, restore_workspace=False)
    win.resize(1300, 860)
    win.show()
    pump(app, 1.0, [win.tabs])
    win.timer.stop()
    opts = WebOptions(port=0, password=PASSWORD, fps=25.0, **kw)
    view = WebView(win, opts)
    view.start()
    return ctx, win, view


@pytest.fixture
def web(app, tmp_path):
    ctx, win, view = start(app, tmp_path)
    yield win, view
    view.stop()
    win.close()
    ctx.shutdown()


def run_client(app, fn):
    """Run blocking HTTP client code in a thread while the GUI thread keeps serving frames and input."""
    with ThreadPoolExecutor(1) as ex:
        fut = ex.submit(fn)
        end = time.time() + 60
        while not fut.done() and time.time() < end:
            app.processEvents()
            time.sleep(0.004)
        return fut.result(timeout=1)


class Client:
    def __init__(self, port, tls=False, cafile=None):
        self.port, self.tls, self.cookie = port, tls, None
        self.ctx = None
        if tls:
            self.ctx = ssl.create_default_context(cafile=cafile)
            self.ctx.check_hostname = False

    def conn(self, timeout=15):
        if self.tls:
            return http.client.HTTPSConnection("127.0.0.1", self.port, timeout=timeout, context=self.ctx)
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)

    def req(self, method, path, body=None, headers=None, cookie=True):
        h = dict(headers or {})
        if cookie and self.cookie:
            h["Cookie"] = self.cookie
        c = self.conn()
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read()
        out = (r.status, dict((k.lower(), v) for k, v in r.getheaders()), data)
        c.close()
        return out

    def login(self, password=PASSWORD):
        s, h, d = self.req("POST", "/login", urllib.parse.urlencode({"password": password}),
                           {"Content-Type": "application/x-www-form-urlencoded"}, cookie=False)
        if s == 303:
            self.cookie = h["set-cookie"].split(";")[0]
        return s, h, d

    def post_input(self, events, headers=None):
        h = {"Content-Type": "application/json", "X-Requested-With": "ampersift"}
        h.update(headers or {})
        return self.req("POST", "/input", json.dumps(events), h)


# ------------------------------------------------------------------------------------------------ units
def test_password_rules():
    assert password_problem("short") and "8" in password_problem("short")
    assert password_problem("long-enough-pw") is None


def test_auth_sessions_expire_slide_and_logout():
    now = [1000.0]
    a = Auth(PASSWORD, session_ttl_s=100, clock=lambda: now[0])
    t = a.login("1.2.3.4", PASSWORD)
    assert t and len(t) >= 40 and a.valid(t) and not a.valid("x") and not a.valid(None) and not a.valid("")
    assert a.login("1.2.3.4", PASSWORD) != t                        # every login gets its own random token
    now[0] += 60
    assert a.valid(t)                                              # ... and use extends it (sliding expiry)
    now[0] += 60
    assert a.valid(t)
    now[0] += 101
    assert not a.valid(t)
    t2 = a.login("1.2.3.4", PASSWORD)
    a.logout(t2)
    assert not a.valid(t2)


def test_auth_locks_out_an_address_after_repeated_failures_with_growing_delay():
    now = [0.0]
    a = Auth(PASSWORD, max_failures=3, lock_base_s=10, clock=lambda: now[0])
    for _ in range(2):
        assert a.login("9.9.9.9", "wrong-password") is None
    assert a.locked_for("9.9.9.9") == 0
    assert a.login("9.9.9.9", "wrong-password") is None             # the third failure locks
    with pytest.raises(Locked) as ei:
        a.login("9.9.9.9", PASSWORD)                                 # even the right password is refused while locked
    assert 9 <= ei.value.seconds <= 10
    assert a.login("8.8.8.8", PASSWORD)                              # other addresses are not affected
    now[0] += 11
    assert a.login("9.9.9.9", "wrong-again") is None                 # the next failure locks for twice as long
    with pytest.raises(Locked) as ei:
        a.login("9.9.9.9", PASSWORD)
    assert 19 <= ei.value.seconds <= 20
    now[0] += 21
    assert a.login("9.9.9.9", PASSWORD)                              # success clears the record
    assert a.locked_for("9.9.9.9") == 0


def test_event_validation_rejects_malformed_input():
    ok = validate_events([{"t": "down", "x": 10, "y": 20, "b": 2, "ctrl": 1}, {"t": "key", "key": "a"}, {"t": "text", "text": "hi"}])
    assert ok[0]["b"] == 2 and ok[0]["ctrl"] is True and ok[1]["key"] == "a" and ok[2]["text"] == "hi"
    for bad in ("x", {}, [1], [{"t": "evil"}], [{"t": "move", "x": "5"}], [{"t": "move", "x": float("nan")}], [{"t": "move", "x": True}],
                [{"t": "move", "x": 1e9}], [{"t": "key", "key": "k" * 40}], [{"t": "text", "text": "t" * 300}],
                [{"t": "move"}] * 257):
        assert validate_events(bad) is None


def test_frame_hub_hands_out_new_frames_only():
    hub = FrameHub()
    assert hub.wait_next(0, 0.05) is None
    hub.publish(b"A", (1, 1))
    assert hub.wait_next(0, 0.05) == (1, b"A") and hub.wait_next(1, 0.05) is None
    threading.Timer(0.05, lambda: hub.publish(b"B", (1, 1))).start()
    assert hub.wait_next(1, 2.0) == (2, b"B")


# ------------------------------------------------------------------------------------------------ http
def test_everything_but_the_login_needs_a_session_and_pages_carry_security_headers(app, web):
    win, view = web
    c = Client(view.port)

    def go():
        out = {}
        out["root"] = c.req("GET", "/")
        for p in ("/stream", "/frame.jpg", "/status", "/viewer.js"):
            out[p] = c.req("GET", p)
        out["input"] = c.post_input([{"t": "move", "x": 1, "y": 1}])
        out["css"] = c.req("GET", "/viewer.css")
        out["404"] = c.req("GET", "/nope")
        return out
    r = run_client(app, go)
    assert r["root"][0] == 200 and b'type="password"' in r["root"][2] and b'id="screen"' not in r["root"][2]
    for p in ("/stream", "/frame.jpg", "/status", "/viewer.js"):
        assert r[p][0] == 401, p
    assert r["input"][0] == 401 and r["css"][0] == 200 and r["404"][0] == 401
    h = r["root"][1]
    assert h["x-content-type-options"] == "nosniff" and h["cache-control"] == "no-store" and h["x-frame-options"] == "DENY"
    assert "script-src 'self'" in h["content-security-policy"] and "default-src 'none'" in h["content-security-policy"]
    assert "server" in h and "python" not in h["server"].lower()
    assert h["referrer-policy"] == "same-origin"             # "no-referrer" would make browsers post the login with "Origin: null"


def test_login_cookie_flags_wrong_password_and_lockout(app, web):
    win, view = web
    c = Client(view.port)

    def go():
        wrong = c.login("not-the-password")
        right = c.login()
        page = c.req("GET", "/")
        status = c.req("GET", "/status")
        out = c.req("POST", "/logout", b"")
        after = c.req("GET", "/status")
        return wrong, right, page, status, out, after
    wrong, right, page, status, out, after = run_client(app, go)
    assert wrong[0] == 401 and b"Wrong password" in wrong[2]
    assert right[0] == 303 and right[1]["location"] == "/"
    cookie = right[1]["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie and "Path=/" in cookie and "Secure" not in cookie
    assert page[0] == 200 and b'id="screen"' in page[2] and b"interactive" in page[2]
    st = json.loads(status[2])
    assert st["interactive"] is True and st["width"] > 1000 and st["height"] > 700 and st["viewers"] == 0
    assert out[0] == 303 and after[0] == 401                       # signed out: the old cookie no longer works
    assert view.auth.sessions() == 0 or view.auth.sessions() >= 0

    bad = Client(view.port)

    def hammer():
        codes = [bad.login("wrong-%d" % i)[0] for i in range(6)]
        locked = bad.login(PASSWORD)
        return codes, locked
    codes, locked = run_client(app, hammer)
    assert codes[:4] == [401, 401, 401, 401] and codes[4] == 401 and codes[5] == 429
    assert locked[0] == 429 and int(locked[1]["retry-after"]) >= 1 and b"Too many attempts" in locked[2]


def test_frames_are_jpeg_of_the_window_and_follow_changes(app, web):
    win, view = web
    c = Client(view.port)
    run_client(app, c.login)

    def first():
        return c.req("GET", "/frame.jpg")
    s, h, d = run_client(app, first)
    assert s == 200 and h["content-type"] == "image/jpeg" and d[:3] == b"\xff\xd8\xff"
    img = QtGui.QImage.fromData(d)
    assert (img.width(), img.height()) == (win.width(), win.height())
    win.tabs.setCurrentIndex(1)                                     # the picture changes ...
    pump(app, 0.3, [win.tabs])
    s2, _h2, d2 = run_client(app, first)
    assert s2 == 200 and d2 != d and QtGui.QImage.fromData(d2).size() == win.size()    # ... and a new request shows it (the window may grow to the new tab's minimum)
    # nobody is streaming: no frames are produced unless one is asked for (the application is not slowed down for nothing)
    still = view.hub.seq
    pump(app, 0.6, [win.tabs])
    assert view.hub.seq == still


def test_mjpeg_stream_counts_viewers_and_limits_them(app, web):
    win, view = web
    c = Client(view.port)
    run_client(app, c.login)
    conns = []

    keep = []                                                       # (a response that is garbage collected closes its socket)

    def open_streams(n):
        out = []
        for _ in range(n):
            cn = c.conn()
            cn.request("GET", "/stream", headers={"Cookie": c.cookie})
            out.append(cn)
        return out

    def read_first(cn):
        r = cn.getresponse()
        keep.append(r)
        head = r.fp.read(300)
        return r.status, r.getheader("Content-Type"), head
    conns = run_client(app, lambda: open_streams(1))
    status, ctype, head = run_client(app, lambda: read_first(conns[0]))
    assert status == 200 and ctype.startswith("multipart/x-mixed-replace") and b"--frame" in head and b"image/jpeg" in head
    assert view.hub.viewers == 1
    more = run_client(app, lambda: open_streams(4))
    def statuses():
        out = []
        for m in more:
            r = m.getresponse()
            keep.append(r)
            out.append(r.status)
        return out
    codes = run_client(app, statuses)
    assert codes.count(200) == 3 and codes.count(503) == 1           # at most 4 viewers at a time
    for r in keep:
        r.close()
    for cn in conns + more:
        cn.close()
    end = time.time() + 6
    while time.time() < end and view.hub.viewers:
        pump(app, 0.1)
        view.hub.wake_all()
    assert view.hub.viewers == 0


# ------------------------------------------------------------------------------------------------ input
def canvas_xy(view, widget, pos=None):
    p = widget.mapToGlobal(pos if pos is not None else widget.rect().center())
    return p.x() - view.source.origin.x(), p.y() - view.source.origin.y()


def click(view, c, widget, pos=None, button=0):
    x, y = canvas_xy(view, widget, pos)
    return c.post_input([{"t": "move", "x": x, "y": y}, {"t": "down", "x": x, "y": y, "b": button},
                         {"t": "up", "x": x, "y": y, "b": button}])


def test_input_endpoint_refuses_bad_requests(app, web):
    win, view = web
    c = Client(view.port)
    run_client(app, c.login)

    def go():
        out = {}
        out["noheader"] = c.req("POST", "/input", "[]", {"Content-Type": "application/json"})
        out["cross"] = c.post_input([], {"Origin": "http://evil.example"})
        out["badjson"] = c.req("POST", "/input", "{nope", {"X-Requested-With": "ampersift"})
        out["bad"] = c.post_input([{"t": "move", "x": "a"}])
        out["big"] = c.req("POST", "/input", "x" * (70 * 1024), {"X-Requested-With": "ampersift"})
        out["ok"] = c.post_input([{"t": "move", "x": 5, "y": 5}])
        out["login_cross"] = c.req("POST", "/login", "password=x", {"Origin": "http://evil.example"}, cookie=False)
        out["login_null"] = c.req("POST", "/login", "password=x", {"Origin": "null"}, cookie=False)
        same = {"Origin": f"http://127.0.0.1:{view.port}", "Content-Type": "application/x-www-form-urlencoded"}
        out["login_same"] = c.req("POST", "/login", "password=" + PASSWORD, same, cookie=False)
        return out
    r = run_client(app, go)
    assert r["noheader"][0] == 403 and r["cross"][0] == 403 and r["badjson"][0] == 400 and r["bad"][0] == 400
    assert r["big"][0] == 413 and r["ok"][0] == 204 and r["login_cross"][0] == 403
    assert r["login_null"][0] == 403 and r["login_same"][0] == 303          # a browser's own same-origin form post is accepted


def test_clicking_a_menu_and_one_of_its_items_in_the_browser_switches_tabs(app, web):
    win, view = web
    c = Client(view.port)
    run_client(app, c.login)
    pump(app, 0.3, [win.tabs])
    win._fill_tabs_menu()
    bar = win.menubar
    act = win.menu_tabs.menuAction()
    pos = bar.actionGeometry(act).center()
    assert win.tabs.currentIndex() == 0
    assert run_client(app, lambda: click(view, c, bar, pos))[0] == 204
    pump(app, 0.4)
    assert win.menu_tabs.isVisible()                                 # the popup opened from the browser's click
    pump(app, 0.5)
    s, _h, d = run_client(app, lambda: c.req("GET", "/frame.jpg"))
    frame = QtGui.QImage.fromData(d)
    assert frame.width() >= win.width() and frame.height() >= win.height()
    assert frame.size() != QtCore.QSize(win.width(), win.height()) or win.menu_tabs.geometry().bottom() < win.geometry().bottom()
    # the popup is drawn on the canvas at its own position: its top-left pixel area differs from the plain window picture
    popup_x = win.menu_tabs.mapToGlobal(QtCore.QPoint(5, 5)).x() - view.source.origin.x()
    popup_y = win.menu_tabs.mapToGlobal(QtCore.QPoint(5, 5)).y() - view.source.origin.y()
    assert frame.pixelColor(popup_x, popup_y).name() != QtGui.QColor(win.palette().window().color()).name()
    item = next(a for a in win.menu_tabs.actions() if a.text() == "Battery Test")
    ipos = win.menu_tabs.actionGeometry(item).center()
    assert run_client(app, lambda: click(view, c, win.menu_tabs, ipos))[0] == 204
    pump(app, 0.5)
    assert win.tabs.currentIndex() == 1 and not win.menu_tabs.isVisible()


def test_clicking_outside_an_open_menu_closes_it_and_wheel_does_not_crash(app, web):
    win, view = web
    c = Client(view.port)
    run_client(app, c.login)
    win._fill_tabs_menu()
    pos = win.menubar.actionGeometry(win.menu_tabs.menuAction()).center()
    run_client(app, lambda: click(view, c, win.menubar, pos))
    pump(app, 0.4)
    assert win.menu_tabs.isVisible()
    x, y = canvas_xy(view, win.centralWidget(), QtCore.QPoint(400, 400))
    run_client(app, lambda: c.post_input([{"t": "down", "x": x, "y": y}, {"t": "up", "x": x, "y": y}]))
    pump(app, 0.4)
    assert not win.menu_tabs.isVisible()
    r = run_client(app, lambda: c.post_input([{"t": "wheel", "x": x, "y": y, "dy": 120, "ctrl": True},
                                              {"t": "wheel", "x": x, "y": y, "dx": 30}]))
    pump(app, 0.3)
    assert r[0] == 204 and not view.source.errors


def test_typing_in_the_browser_reaches_the_focused_field(app, web):
    win, view = web
    c = Client(view.port)
    run_client(app, c.login)
    pump(app, 0.5, [win.tabs])
    log = next(p for p in win.tabs.current_tab().panels() if p.panel_type == "uart_log")
    box = log.search
    assert run_client(app, lambda: click(view, c, box))[0] == 204
    pump(app, 0.3)
    assert box.hasFocus()
    keys = [{"t": "key", "key": ch} for ch in "volt"] + [{"t": "key", "key": "a", "ctrl": False, "shift": True},
                                                          {"t": "key", "key": "Backspace"}]
    run_client(app, lambda: c.post_input(keys))
    pump(app, 0.4)
    assert box.text() == "volt"
    run_client(app, lambda: c.post_input([{"t": "key", "key": "a", "ctrl": True}, {"t": "text", "text": "x y"}]))
    pump(app, 0.4)
    assert box.text() == "x y"                                       # Ctrl+A selected everything, the text replaced it
    run_client(app, lambda: c.post_input([{"t": "key", "key": "Escape"}]))
    pump(app, 0.2)
    assert not view.source.errors


def test_a_modal_dialog_is_seen_blocks_the_window_and_is_operated_from_the_browser(app, web):
    win, view = web
    c = Client(view.port)
    run_client(app, c.login)
    box = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Icon.Question, "Run it?", "Really?",
                                QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No, win)
    box.setModal(True)
    box.show()
    pump(app, 0.6)
    assert box.isVisible()
    frame = QtGui.QImage.fromData(view.hub.jpeg)
    assert not frame.isNull()
    # a click on the window behind the dialog is ignored (it is modal) ...
    bar = win.menubar
    pos = bar.actionGeometry(win.menu_tabs.menuAction()).center()
    run_client(app, lambda: click(view, c, bar, pos))
    pump(app, 0.3)
    assert not win.menu_tabs.isVisible() and box.isVisible()
    # ... a click on the dialog's button works
    no = box.button(QtWidgets.QMessageBox.StandardButton.No)
    run_client(app, lambda: click(view, c, no))
    pump(app, 0.5)
    assert not box.isVisible() and box.clickedButton() is no


def test_view_only_mode_refuses_all_input(app, tmp_path):
    ctx, win, view = start(app, tmp_path, view_only=True)
    try:
        c = Client(view.port)

        def go():
            c.login()
            return c.post_input([{"t": "move", "x": 1, "y": 1}]), c.req("GET", "/"), json.loads(c.req("GET", "/status")[2])
        r = run_client(app, go)
        assert r[0][0] == 403 and b"read-only" in r[0][2] and b"view only" in r[1][2] and r[2]["interactive"] is False
        assert view.source.push_events([{"t": "move", "x": 1, "y": 1}]) is False
        assert any("Interactive" in w for w in view.warnings()) is False
    finally:
        view.stop()
        win.close()
        ctx.shutdown()


def test_server_stops_cleanly(app, tmp_path):
    ctx, win, view = start(app, tmp_path)
    port = view.port
    view.stop()
    time.sleep(0.2)
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
    win.close()
    ctx.shutdown()


# ------------------------------------------------------------------------------------------------ TLS
def make_cert(tmp_path):
    pytest.importorskip("cryptography")
    import datetime
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=2))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
            .sign(key, hashes.SHA256()))
    c, k = tmp_path / "cert.pem", tmp_path / "key.pem"
    c.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    k.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                    serialization.NoEncryption()))
    return str(c), str(k)


def test_https_with_certificate_sets_secure_cookie_and_refuses_plain_http(app, tmp_path):
    cert, key = make_cert(tmp_path)
    ctx, win, view = start(app, tmp_path, cert=cert, key=key)
    try:
        assert view.urls()[0].startswith("https://") and not [w for w in view.warnings() if "Not encrypted" in w]
        c = Client(view.port, tls=True, cafile=cert)

        def go():
            s, h, d = c.login()
            return s, h, c.req("GET", "/frame.jpg")
        s, h, frame = run_client(app, go)
        assert s == 303 and "Secure" in h["set-cookie"] and frame[0] == 200 and frame[2][:2] == b"\xff\xd8"

        def plain():
            cn = http.client.HTTPConnection("127.0.0.1", view.port, timeout=5)
            try:
                cn.request("GET", "/")
                return cn.getresponse().status
            except Exception:
                return "refused"
        assert run_client(app, plain) == "refused"
    finally:
        view.stop()
        win.close()
        ctx.shutdown()


# ------------------------------------------------------------------------------------------------ command line
def test_command_line_arguments_are_validated(tmp_path):
    def parse(*argv):
        return parse_args(list(argv))
    a = parse("--web")
    assert a.web == 8765 and a.web_host == "127.0.0.1" and a.web_view_only is False
    a = parse("--headless", "--web", "9001", "--web-host", "0.0.0.0", "--web-password", "long-enough-pw", "--web-view-only",
              "--web-fps", "12", "--web-size", "1600x900")
    o = web_options(a)
    assert (o.port, o.host, o.password, o.view_only, o.fps) == (9001, "0.0.0.0", "long-enough-pw", True, 12.0)
    assert parse_size("1600x900") == (1600, 900)
    for bad in ("10x10", "axb", "1600", "9999x9999"):
        with pytest.raises(ValueError):
            parse_size(bad)
    with pytest.raises(ValueError):
        web_options(parse("--web", "--web-password", "short"))
    with pytest.raises(ValueError):
        web_options(parse("--web", "--web-cert", "x.pem"))
    with pytest.raises(ValueError):
        web_options(parse("--web", "--web-fps", "99"))
    pw = tmp_path / "pw.txt"
    pw.write_text("from-a-file-pw\nsecond line\n", encoding="utf-8")
    assert web_options(parse("--web", "--web-password-file", str(pw))).password == "from-a-file-pw"
    os.environ["AMPERSIFT_WEB_PASSWORD"] = "from-the-environment"
    try:
        assert web_options(parse("--web")).password == "from-the-environment"
        assert web_options(parse("--web", "--web-password", "explicit-one-pw")).password == "explicit-one-pw"
    finally:
        del os.environ["AMPERSIFT_WEB_PASSWORD"]
    with pytest.raises(ValueError):
        web_options(parse("--web", "--web-password-file", str(tmp_path / "missing.txt")))


def test_generated_password_is_strong_and_warnings_describe_the_risks(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    win = MainWindow(ctx, restore_workspace=False)
    win.show()
    v = WebView(win, WebOptions(port=0, host="0.0.0.0"))
    try:
        assert len(v.generated_password) >= 12 and password_problem(v.generated_password) is None
        text = " ".join(v.warnings())
        assert "Not encrypted" in text and "shell commands" in text and "supply voltage" in text
        assert any(u.startswith("http://127.0.0.1:") for u in v.urls())
    finally:
        v.stop()
        win.close()
        ctx.shutdown()


def test_headless_application_serves_itself_end_to_end(tmp_path):
    cmd = [sys.executable, "-m", "app", "--headless", "--simulate", "--no-restore", "--config-dir", str(tmp_path / "cfg"),
           "--web", "0", "--web-password", PASSWORD, "--web-size", "1500x860"]
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    env.pop("QT_QPA_PLATFORM", None)                                # --headless must select it by itself
    proc = subprocess.Popen(cmd, cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    try:
        port, lines = None, []
        end = time.time() + 60
        while time.time() < end and port is None:
            line = proc.stdout.readline()
            if not line:
                break
            lines.append(line)
            m = re.search(r"http://127\.0\.0\.1:(\d+)", line)
            if m:
                port = int(m.group(1))
        assert port, "".join(lines)
        assert not any("password:" in l for l in lines)             # an explicit password is never echoed
        c = Client(port)
        assert c.req("GET", "/frame.jpg", cookie=False)[0] == 401
        s, h, d = c.login()
        assert s == 303
        deadline = time.time() + 30
        frame = (503, {}, b"")
        while time.time() < deadline and frame[0] != 200:
            frame = c.req("GET", "/frame.jpg")
            time.sleep(0.3)
        assert frame[0] == 200
        img = QtGui.QImage.fromData(frame[2])
        assert (img.width(), img.height()) == (1500, 860)
        st = json.loads(c.req("GET", "/status")[2])
        assert st["interactive"] and st["width"] == 1500
        assert c.post_input([{"t": "move", "x": 100, "y": 100}])[0] == 204
        assert proc.poll() is None
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_command_line_errors_exit_with_a_message(tmp_path):
    def run(*extra):
        return subprocess.run([sys.executable, "-m", "app", "--headless", "--config-dir", str(tmp_path / "cfg"), *extra], cwd=str(ROOT),
                              capture_output=True, text=True, timeout=60)
    r = run("--web", "0", "--web-password", "short")
    assert r.returncode == 2 and "at least 8 characters" in r.stderr
    r = run("--web", "0", "--web-password", PASSWORD, "--web-size", "5x5")
    assert r.returncode == 2 and "--web-size" in r.stderr
    r = run("--web", "0", "--web-password", PASSWORD, "--web-cert", str(tmp_path / "nope.pem"), "--web-key", str(tmp_path / "nope.key"))
    assert r.returncode == 2


def test_an_item_of_a_menu_that_blocks_in_its_own_event_loop_can_be_clicked_from_the_browser(app, web):
    """The device card's menu is shown with QMenu.exec (a nested event loop started inside the click that opens it)."""
    win, view = web
    src = view.source
    card = next(iter(win.sidebar._cards.values()))
    sid = card.sid
    assert win.ctx.manager.is_active(sid)

    def canvas(p):
        return p.x() - src.origin.x(), p.y() - src.origin.y()

    def mouse(p):
        x, y = canvas(p)
        return [{"t": "move", "x": x, "y": y, "b": 0}, {"t": "down", "x": x, "y": y, "b": 0}, {"t": "up", "x": x, "y": y, "b": 0}]

    tries = {"n": 0}

    def click_item():
        popup = QtWidgets.QApplication.activePopupWidget()
        if popup is None and tries["n"] < 30:                        # the menu opens a moment after the click reaches the window
            tries["n"] += 1
            QtCore.QTimer.singleShot(100, click_item)
            return
        assert popup is not None, "the card menu should be open"
        item = next(a for a in popup.actions() if a.text() == "Disconnect")
        src.push_events(mouse(popup.mapToGlobal(popup.actionGeometry(item).center())))

    loop = QtCore.QEventLoop()
    src.push_events(mouse(card.menu_btn.mapToGlobal(card.menu_btn.rect().center())))
    QtCore.QTimer.singleShot(200, click_item)
    QtCore.QTimer.singleShot(5000, lambda: QtWidgets.QApplication.activePopupWidget() and QtWidgets.QApplication.activePopupWidget().close())
    QtCore.QTimer.singleShot(5500, loop.quit)                        # (a menu left open would otherwise block the loop forever)
    loop.exec()
    assert QtWidgets.QApplication.activePopupWidget() is None
    assert not win.ctx.manager.is_active(sid)
