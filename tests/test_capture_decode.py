"""Capture rules that read the scope's own decoder: a UART text or an I2C transaction in a frame fires the rule, and that frame is the first one captured.
Synthetic UART and I2C waveforms (the signals a scope would sample); simulated scope for the full flow."""
import numpy as np
import pytest

pytest.importorskip("PyQt6")

from app.analysis import capture_rules as cr  # noqa: E402
from app.analysis.capture_rules import CaptureRule, RuleState  # noqa: E402
from app.devices.scope import ScopeFrame  # noqa: E402
from test_capture import finished, pump_until  # noqa: E402

RATE = 200_000.0
BAUD = 9600.0


def uart_wave(text, baud=BAUD, rate=RATE, parity=None, break_parity=False, high=3.3, low=0.0, pad=3):
    """The samples of ``text`` sent as 8N1 (or with ``parity`` "E" / "O"): idle high, a start bit, eight data bits LSB first, the stop bit; ``pad`` idle bits around."""
    bits = [1] * pad
    for ch in text.encode("latin-1"):
        data = [(ch >> i) & 1 for i in range(8)]
        bits += [0] + data
        if parity:
            p = sum(data) % 2
            bit = p if parity == "E" else 1 - p
            bits.append(bit ^ 1 if break_parity else bit)
        bits.append(1)
    bits += [1] * pad
    t = np.arange(int(len(bits) * rate / baud)) / rate
    return np.where(np.array(bits)[np.minimum((t * baud).astype(int), len(bits) - 1)] == 1, high, low).astype(np.float32)


def i2c_wave(address=0x50, data=(0x12,), read=False, nack_at=None, per_phase=8, high=3.3, low=0.0):
    """SCL and SDA of one transaction: START, the address byte with its R/W bit, then ``data`` bytes, each acknowledged by the slave (low on the ninth clock) except
    the one at ``nack_at``; STOP."""
    scl, sda = [], []

    def put(c, d, n=per_phase):
        scl.extend([c] * n)
        sda.extend([d] * n)
    put(1, 1)
    put(1, 0)                                                                    # START: SDA falls while SCL is high
    put(0, 0)
    sequence = [((address << 1) | (1 if read else 0), 0)] + [(b, k + 1) for k, b in enumerate(data)]
    for byte, k in sequence:
        for i in range(8):
            bit = (byte >> (7 - i)) & 1
            put(0, bit)
            put(1, bit)
            put(1, bit)
            put(0, bit)
        ack = 0 if nack_at != k else 1                                           # (the slave pulls SDA low to acknowledge)
        put(0, ack)
        put(1, ack)
        put(1, ack)
        put(0, ack)
    put(0, 0)
    put(1, 0)
    put(1, 1)                                                                    # STOP: SDA rises while SCL is high
    put(1, 1)
    vs = lambda a: np.where(np.array(a) == 1, high, low).astype(np.float32)      # noqa: E731
    return vs(scl), vs(sda)


def frame_of(**channels):
    return ScopeFrame(t_ns=1_000_000_000, sample_rate=RATE, trigger_index=0, channels=channels)


def uart_rule(**kw):
    return CaptureRule(**{"name": "serial", "when": "decode", "channel": "CH1", "baud": BAUD, "event": "ERROR 42", "holdoff_s": 0.0, **kw})


# ===================================================================================================== reading a frame
def test_the_text_of_a_uart_frame_is_read_with_its_settings_and_a_bad_byte_shows_as_a_question_mark():
    rule = uart_rule()
    assert cr.decode_text(rule, frame_of(CH1=uart_wave("ERROR 42\n"))) == "ERROR 42\n"
    assert cr.decode_text(uart_rule(baud=19200.0), frame_of(CH1=uart_wave("hi", baud=19200.0))) == "hi"
    assert cr.decode_text(uart_rule(parity="E"), frame_of(CH1=uart_wave("ok", parity="E"))) == "ok"
    assert cr.decode_text(uart_rule(parity="E"), frame_of(CH1=uart_wave("ok", parity="E", break_parity=True))) == "??"
    assert cr.decode_text(uart_rule(), frame_of(CH1=np.full(5000, 3.3, dtype=np.float32))) == ""                    # (an idle line: nothing)
    assert cr.decode_text(uart_rule(), frame_of(CH2=uart_wave("x"))) is None and cr.decode_text(uart_rule(baud=1e6), frame_of(CH1=uart_wave("x"))) is None
    inv = uart_wave("RS232", high=-6.0, low=6.0)                                                                       # (RS-232 levels: idle low, inverted)
    assert cr.decode_text(uart_rule(idle_high=False), frame_of(CH1=inv)) == "RS232"
    assert cr.decode_text(uart_rule(msb_first=True), frame_of(CH1=uart_wave("A"))) != "A"


def test_an_i2c_transaction_reads_as_text_with_acks_and_nacks():
    scl, sda = i2c_wave(0x50, (0x12, 0x34))
    rule = CaptureRule("bus", when="decode", protocol="i2c", channel="CH1", channel2="CH2")
    assert cr.decode_text(rule, frame_of(CH1=scl, CH2=sda)) == "START ADDR 0x50 W ACK DATA 0x12 ACK DATA 0x34 ACK STOP"
    scl, sda = i2c_wave(0x68, (0xAB,), read=True)
    assert cr.decode_text(rule, frame_of(CH1=scl, CH2=sda)) == "START ADDR 0x68 R ACK DATA 0xAB ACK STOP"
    scl, sda = i2c_wave(0x50, (0x12, 0x34), nack_at=2)
    assert cr.decode_text(rule, frame_of(CH1=scl, CH2=sda)).endswith("DATA 0x34 NACK STOP")
    assert cr.decode_text(rule, frame_of(CH1=scl)) is None and cr.decode_text(rule, frame_of(CH2=sda)) is None
    assert cr.decode_text(rule, frame_of(CH1=np.full(500, 3.3, dtype=np.float32), CH2=np.full(500, 3.3, dtype=np.float32))) == ""


def test_a_decoded_message_must_match_the_pattern_and_the_holdoff_and_limit_apply():
    rule = uart_rule()
    assert cr.matches_decoded(rule, "boot ok\nerror 42 at 0x10\n") and not cr.matches_decoded(rule, "boot ok") and not cr.matches_decoded(rule, "") and not cr.matches_decoded(rule, None)
    assert cr.matches_decoded(uart_rule(event=""), "anything") and not cr.matches_decoded(uart_rule(event=""), "")
    rx = uart_rule(event=r"ERROR \d+", regex=True)
    assert cr.matches_decoded(rx, "x ERROR 7 y") and not cr.matches_decoded(rx, "error seven") and not cr.matches_decoded(uart_rule(event="(", regex=True), "(")
    assert not cr.matches_decoded(uart_rule(enabled=False), "ERROR 42") and not cr.matches_decoded(CaptureRule("e", when="event", event="ERROR"), "ERROR")
    st, held = RuleState(), uart_rule(holdoff_s=2.0, max_fires=2)
    S = 10**9
    assert cr.feed_decoded(held, st, 1 * S, "ERROR 42") and not cr.feed_decoded(held, st, 2 * S, "ERROR 42") and not cr.feed_decoded(held, st, 9 * S, "fine")
    assert cr.feed_decoded(held, st, 4 * S, "ERROR 42") and not cr.feed_decoded(held, st, 30 * S, "ERROR 42") and st.fires == 2


def test_a_decode_rule_is_checked_described_and_older_saved_rules_still_load():
    assert uart_rule().problems() == [] and CaptureRule("b", when="decode", protocol="i2c", channel="CH1", channel2="CH2").problems() == []
    cases = ((uart_rule(protocol="spi"), "'protocol' is 'spi'"), (uart_rule(channel=""), "needs the scope channel"), (uart_rule(baud=0.0), "baud rate above 0"),
             (uart_rule(bits=4), "5 to 9 data bits"), (uart_rule(parity="Q"), "'parity' is 'Q'"), (uart_rule(stop=3.0), "1, 1.5 or 2 stop bits"),
             (uart_rule(event="(", regex=True), "not a valid regular expression"),
             (CaptureRule("b", when="decode", protocol="i2c", channel="CH1"), "needs the SDA channel"),
             (CaptureRule("b", when="decode", protocol="i2c", channel="CH1", channel2="CH1"), "must be different channels"))
    for rule, text in cases:
        assert any(text in p for p in rule.problems()), (text, rule.problems())
    assert uart_rule().describe() == "UART 9600 baud on CH1 containing 'ERROR 42'" and uart_rule(event="").describe() == "UART 9600 baud on CH1"
    assert uart_rule(event="E\\d", regex=True).describe() == "UART 9600 baud on CH1 matching /E\\d/"
    assert CaptureRule("b", when="decode", protocol="i2c", channel="CH1", channel2="CH2", event="0x50").describe() == "I2C on CH1 / CH2 containing '0x50'"
    old = {"name": "old", "when": "event", "event": "x", "kinds": ["pattern"], "scope": "", "arm": "next", "frames": 1, "id": "abc123"}                # (saved before decode rules)
    loaded = CaptureRule.from_dict(old)
    assert loaded.protocol == "uart" and loaded.baud == 0.0 and loaded.bits == 8 and loaded.parity == "N" and loaded.problems() == []
    keep = uart_rule(parity="O", stop=2.0, id="fixed1")
    assert CaptureRule.from_dict(keep.to_dict()) == keep


# ===================================================================================================== the flow
def push(ctx, scope, **channels):
    """A frame arrives at the scope's store as the worker thread would deliver it."""
    store = ctx.live.scopes[scope.id]
    last = store.latest()
    store.append(ScopeFrame(t_ns=int(ctx.live.clock.now()), sample_rate=RATE, trigger_index=0, channels=channels, seq=(last.seq if last else 0) + 1))


def test_a_uart_message_in_a_frame_captures_that_frame_without_touching_the_scope(capture_rig):
    import ampersift as ap
    ctx, scope, sig, folder = capture_rig
    rule = ap.captures.add("error 42", when="decode", channel="CH1", baud=BAUD, event="error 42", scope=scope, frames=1, folder=folder, holdoff=0.0)
    assert rule["when"] == "decode" and rule["baud"] == 9600.0 and rule["protocol"] == "uart" and rule["channel2"] == ""
    ctx.captures.poll()                                                                                       # (the first look attaches the listener to the scope)
    assert scope.id in ctx.captures._listened
    push(ctx, scope, CH1=uart_wave("boot ok\n"))
    ctx.captures.poll()
    assert not ctx.captures.history()                                                                         # (a message that is not the one: nothing)
    wave = uart_wave("ERROR 42 at 0x10\n")
    push(ctx, scope, CH1=wave)
    ctx.captures.poll()
    assert pump_until(finished(ctx))
    (h,) = ctx.captures.history()
    assert h["state"] == "done" and h["frames"] == 1 and h["cause"].startswith("UART message 'ERROR 42 at 0x10") and scope.status()["run"] == "stop"
    rows = open(h["files"][0], encoding="utf-8").read().splitlines()
    assert rows[1].startswith("time_s,CH1_V") and len(rows) == 2 + len(wave) and float(rows[2].split(",")[1]) == pytest.approx(float(wave[0]), abs=1e-6)
    (mark,) = ap.events("marker")
    assert mark.label == "error 42" and mark.data["files"] == h["files"] and ap.captures.all()[0]["fires"] == 1
    ap.captures.set_enabled("error 42", False)
    ctx.captures.poll()
    assert not ctx.captures._listened                                                                         # (a rule that is off lets go of the scope)


def test_an_i2c_nack_captures_the_failing_frame_and_more_frames_are_waited_for(capture_rig):
    import ampersift as ap
    ctx, scope, sig, folder = capture_rig
    ap.captures.add("nack", when="decode", protocol="i2c", channel="CH1", channel2="CH2", event="NACK", scope=scope.name, frames=3, folder=folder, holdoff=0.0)
    ctx.captures.poll()
    ok_scl, ok_sda = i2c_wave(0x50, (0x12,))
    push(ctx, scope, CH1=ok_scl, CH2=ok_sda)
    ctx.captures.poll()
    assert not ctx.captures.history()
    bad_scl, bad_sda = i2c_wave(0x50, (0x12,), nack_at=1)
    push(ctx, scope, CH1=bad_scl, CH2=bad_sda)
    ctx.captures.poll()
    assert pump_until(finished(ctx))
    (h,) = ctx.captures.history()
    assert h["state"] == "done", h["error"]
    assert h["frames"] == 3 and len(h["files"]) == 3 and "I2C message" in h["cause"] and "NACK" in h["cause"]
    first = open(h["files"][0], encoding="utf-8").read().splitlines()
    assert len(first) == 2 + len(bad_scl) and "CH2_V" in first[1]                                              # (the first file is the frame that held the NACK, both channels)
    assert scope.status()["run"] == "stop"                                                                     # (found stopped, left stopped)


def test_decode_rules_are_refused_with_their_reasons_and_a_rule_for_another_scope_is_not_fired(capture_rig):
    import ampersift as ap
    ctx, scope, sig, folder = capture_rig
    for kw, text in (({"baud": 0.0}, "baud rate above 0"), ({"channel": None}, "needs the scope channel"), ({"parity": "Q"}, "'parity' is 'Q'"), ({"protocol": "spi"}, "'protocol' is 'spi'")):
        args = dict(name="d", when="decode", channel="CH1", baud=9600.0, scope=scope, folder=folder)
        args.update(kw)
        with pytest.raises(ap.ScriptError, match="cannot work.*" + text):
            ap.captures.add(**args)
    other = ap.add_device("scope", name="Other", simulated=True, connect=True)
    other.stop()
    ap.captures.add("only-other", when="decode", channel="CH1", baud=BAUD, event="ERROR", scope=other, folder=folder, holdoff=0.0)
    ctx.captures.poll()
    push(ctx, scope, CH1=uart_wave("ERROR 1\n"))                                                              # (the frame comes from the first scope)
    ctx.captures.poll()
    assert not ctx.captures.history()
    push(ctx, other, CH1=uart_wave("ERROR 1\n"))
    ctx.captures.poll()
    assert pump_until(finished(ctx)) and ctx.captures.history()[0]["scope"] == "Other"


def test_the_rule_dialog_edits_a_decode_rule_for_uart_and_for_i2c(capture_rig, monkeypatch):
    from PyQt6 import QtWidgets
    from app.ui.capture_dialog import CaptureRuleDialog, CaptureRulesDialog
    ctx, scope, sig, folder = capture_rig
    shown = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", staticmethod(lambda parent, title, text, *a, **k: shown.append(text)))
    dlg = CaptureRuleDialog(None, ctx, CaptureRule("Capture", id="r1"))
    assert dlg.when.count() == 3 and dlg.when.findData("decode") == 2 and not dlg.decode_box.isVisibleTo(dlg)
    dlg.when.setCurrentIndex(dlg.when.findData("decode"))
    assert dlg.decode_box.isVisibleTo(dlg) and not dlg.channel_box.isVisibleTo(dlg) and not dlg.event_box.isVisibleTo(dlg)
    assert dlg.baud.isVisibleTo(dlg) and not dlg.d_channel2.isVisibleTo(dlg) and dlg.d_channel_label.text() == "Data channel"
    dlg._ok()
    assert "baud rate above 0" in shown[-1] and dlg.result() == 0
    dlg.baud.setText("115200")
    dlg.parity.setCurrentIndex(dlg.parity.findData("E"))
    dlg.stop.setCurrentIndex(dlg.stop.findData(2.0))
    dlg.bits.setValue(7)
    dlg.idle_high.setChecked(False)
    dlg.msb_first.setChecked(True)
    dlg.d_event.setText("boom")
    dlg.d_regex.setChecked(True)
    dlg.frames.setValue(2)
    r = dlg.result_rule()
    assert (r.when, r.protocol, r.channel, r.channel2, r.baud, r.bits, r.parity, r.stop, r.idle_high, r.msb_first, r.event, r.regex, r.frames, r.id) == (
        "decode", "uart", "CH1", "", 115200.0, 7, "E", 2.0, False, True, "boom", True, 2, "r1")
    dlg.protocol.setCurrentIndex(dlg.protocol.findData("i2c"))
    assert not dlg.baud.isVisibleTo(dlg) and dlg.d_channel2.isVisibleTo(dlg) and dlg.d_channel_label.text() == "SCL channel"
    dlg.d_channel.setCurrentText("CH1")
    dlg.d_channel2.setCurrentText("CH1")
    dlg._ok()
    assert "must be different channels" in shown[-1]
    dlg.d_channel2.setCurrentText("CH2")
    dlg._ok()
    i2c = dlg.result_rule()
    assert dlg.result() == 1 and (i2c.protocol, i2c.channel, i2c.channel2) == ("i2c", "CH1", "CH2")
    again = CaptureRuleDialog(None, ctx, r)                                                                   # (a saved decode rule comes back as it was)
    assert again.when.currentData() == "decode" and again.baud.text() == "115200" and again.parity.currentData() == "E" and again.stop.currentData() == 2.0
    assert again.bits.value() == 7 and not again.idle_high.isChecked() and again.msb_first.isChecked() and again.d_event.text() == "boom" and again.d_regex.isChecked()
    ctx.captures.set_rules([r, i2c])
    table = CaptureRulesDialog(None, ctx)
    assert [table.table.item(i, 2).text() for i in range(2)] == ["UART 115200 baud on CH1 matching /boom/", "I2C on CH1 / CH2 matching /boom/"]
    table.close()
