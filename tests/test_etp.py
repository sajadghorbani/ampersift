"""East Tester ETP3000A series supplies (ETP3005A and the rest of the series): the command sequences of the driver, the tolerant reply
parser, the serial link on a fake port, the missing output switch in the driver / manager / Sweep / control page, the
worker and manager end to end, a recording round trip, the supply dialog and the sidebar card.
Simulated supplies and a fake serial port only - none of the real supplies was available."""
import time
import types

import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore, QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.core.errors import DeviceDisconnected, DeviceProtocolError, VoltageControlError  # noqa: E402
from app.devices import east_tester as etp_mod  # noqa: E402
from app.devices.east_tester import EtpLink, EtpSupply, SimEtpLink, parse_numbers  # noqa: E402
from app.devices.instruments import instrument_channels, make_instrument  # noqa: E402
from app.devices.manager import SourceManager  # noqa: E402
from app.devices.specs import KIND_PSU, NO_OUTPUT_SWITCH, PSU_MODELS, PsuParams, SourceSpec  # noqa: E402
from app.devices.voltage_program import Program, Segment, VoltageRunner, parse_text  # noqa: E402
from app.storage.recording import Recorder, open_recording  # noqa: E402
from app.storage.session import Session  # noqa: E402
from app.ui import dialogs  # noqa: E402
from app.ui.dialogs import InstrumentDialog  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402
from app.ui.panels import devicectl as dc  # noqa: E402
from app.ui.workspace import create_panel  # noqa: E402

from test_acquisition import wait_for  # noqa: E402

ETP_MODELS = {"etp1503a": (15.0, 3.0), "etp1506a": (15.0, 6.0), "etp3003a": (30.0, 3.0), "etp3005a": (30.0, 5.0),
              "etp3010a": (30.0, 10.0), "etp6003a": (60.0, 3.0), "etp6005a": (60.0, 5.0)}
Yes = QtWidgets.QMessageBox.StandardButton.Yes
Accepted = QtWidgets.QDialog.DialogCode.Accepted


def etp(model="etp3005a", layout="plain", load_ohm=10.0):
    link = SimEtpLink(seed=1, load_ohm=load_ohm, model=model, layout=layout)
    return EtpSupply(link, PsuParams(model=model, port="SIM", baudrate=9600)), link


# ------------------------------------------------------------------------------------------------- models table
def test_the_series_models_have_the_ratings_of_the_manual_and_no_output_switch():
    for key, (v, a) in ETP_MODELS.items():
        m = PSU_MODELS[key]
        assert (m["max_v"], m["max_a"], m["baud"], m["output_switch"]) == (v, a, 9600, False)
        assert m["label"] == "East Tester " + key.upper()
        p = PsuParams(model=key)
        assert p.limits() == (v, a) and not p.output_switch()
    assert PsuParams().output_switch() and PsuParams(model="kd3005p").output_switch()
    assert PsuParams(model="unknown").output_switch() and PSU_MODELS["spe6053"]["output_switch"] is True


# ------------------------------------------------------------------------------------------------- tolerant parser
@pytest.mark.parametrize("reply,expected", [
    ("12.34,1.234", [12.34, 1.234]),
    ("12.34V,1.234A", [12.34, 1.234]),
    ("12.34 V  1.234 A", [12.34, 1.234]),
    ("12340mV 1234mA", [12.34, 1.234]),
    ("V=12.34 I=1.234", [12.34, 1.234]),
    ("CH1 12.34,1.234", [12.34, 1.234]),
    ("+1.234E+01;+1.234e0", [12.34, 1.234]),
    ("-0.02, 0.000", [-0.02, 0.0]),
    ("12.34,1.234,15.23", [12.34, 1.234]),                        # only the first two are taken
])
def test_the_parser_takes_the_first_numbers_whatever_the_units_and_separators(reply, expected):
    assert parse_numbers(reply, 2, "READ:ALL?") == pytest.approx(expected)


@pytest.mark.parametrize("reply", ["", "OK", "12.34", "--,--", "ERR", "nan,nan", "12.34V"])
def test_a_reply_without_two_numbers_is_an_error_that_quotes_it(reply):
    with pytest.raises(DeviceProtocolError) as exc:
        parse_numbers(reply, 2, "READ:ALL?")
    assert repr(reply) in str(exc.value) and "READ:ALL?" in str(exc.value) and "--show-frames" in exc.value.hint


def test_a_single_value_query_needs_one_number():
    assert parse_numbers("30.00V", 1, "READ:SPEV?") == [30.0]
    with pytest.raises(DeviceProtocolError, match="expected 1 number"):
        parse_numbers("none", 1, "READ:SPEV?")


# ------------------------------------------------------------------------------------------------- driver sequences
def test_connecting_only_reads_with_the_documented_commands():
    drv, link = etp()
    drv.open()
    assert link.commands == ["*IDN?", "SOUR:VOLT?", "SOUR:CURR?", "READ:SPEV?", "READ:SPEI?"]
    assert drv.info["device"] == "EAST TESTER,ETP3005A,SIM00005,V1.0" and drv.info["rating"] == "30 V / 5 A"
    assert "note" not in drv.info and "warning" not in drv.info
    assert drv.state() == {"vset": 5.0, "iset": 1.0, "output": True}
    assert [c.name for c in drv.channels()] == ["V", "I", "P", "Vset"] and [c.unit for c in drv.channels()] == ["V", "A", "W", "V"]
    drv.close()


def test_a_reading_cycle_polls_read_all_and_every_third_cycle_the_setpoints():
    drv, link = etp(load_ohm=10.0)
    drv.open()
    link.commands.clear()
    seen = []
    for _ in range(7):
        v, i, p, vset = drv.read()
        assert p == pytest.approx(v * i) and vset == 5.0
        seen.append(list(link.commands))
        link.commands.clear()
    assert seen[0] == ["READ:ALL?", "SOUR:VOLT?", "SOUR:CURR?"]
    assert seen[1] == seen[2] == ["READ:ALL?"]
    assert seen[3] == ["READ:ALL?", "SOUR:VOLT?", "SOUR:CURR?"] and seen[4] == seen[5] == ["READ:ALL?"] and len(seen[6]) == 3


@pytest.mark.parametrize("layout", ["plain", "units"])
def test_both_reply_layouts_give_the_same_values(layout):
    drv, link = etp(layout=layout)
    drv.open()
    assert link.query("READ:ALL?").count(",") == 1
    assert ("V" in link.query("READ:ALL?")) == (layout == "units")
    assert drv.state()["vset"] == 5.0 and drv.state()["iset"] == 1.0
    drv.set_voltage(12.0)
    drv.set_current(2.5)
    for _ in range(25):
        v, i, p, vset = drv.read()
        time.sleep(0.02)
    assert vset == 12.0 and v == pytest.approx(10 * i, rel=0.05) and i <= 2.51 and v > 5.0 and p == pytest.approx(v * i)


def test_the_setters_are_range_checked_and_use_the_documented_commands_only():
    drv, link = etp()
    drv.open()
    link.commands.clear()
    assert drv.set_voltage(12.345) == 12.35 and drv.set_current(0.5) == 0.5
    assert link.commands == ["SOUR:VOLT 12.35", "SOUR:CURR 0.500"]
    assert drv.state() == {"vset": 12.35, "iset": 0.5, "output": True}
    for bad_v in (-0.01, 30.01, float("nan")):
        with pytest.raises(DeviceProtocolError, match="outside 0-30 V"):
            drv.set_voltage(bad_v)
    with pytest.raises(DeviceProtocolError, match="outside 0-5 A"):
        drv.set_current(5.01)
    assert len(link.commands) == 2                                  # nothing was sent for a refused value
    drv.set_voltage(30.0)
    drv.set_current(0.0)
    joined = " ".join(link.commands)
    assert not any(w in joined for w in ("M1", "M2", "M3", "APPLY", "*RST"))
    big, _ = etp("etp6005a")
    big.open()
    assert big.set_voltage(59.99) == 59.99
    with pytest.raises(DeviceProtocolError):
        etp("etp1503a")[0].set_voltage(15.5)


def test_there_is_no_output_switch_and_the_output_is_always_reported_on():
    drv, link = etp()
    drv.open()
    link.commands.clear()
    for on in (True, False):
        with pytest.raises(DeviceProtocolError) as exc:
            drv.set_output(on)
        assert str(exc.value) == NO_OUTPUT_SWITCH and "power button" in str(exc.value)
    assert link.commands == [] and drv.state()["output"] is True


def test_the_driver_flags_a_foreign_identity_and_a_rating_that_differs_from_the_model():
    class Other(SimEtpLink):
        def _reply(self, c):
            return "SOMETHING,ELSE,1,2" if c == "*IDN?" else super()._reply(c)
    drv = EtpSupply(Other(), PsuParams(model="etp3005a"))
    drv.open()
    assert drv.info["note"] == "the answer does not look like an East Tester ETP supply" and "warning" not in drv.info
    link = SimEtpLink()
    link.rating = (60.0, 5.0)
    drv = EtpSupply(link, PsuParams(model="etp3005a"))
    drv.open()
    assert "60 V" in drv.info["warning"] and "30 V" in drv.info["warning"] and "5 A" not in drv.info["warning"]
    link = SimEtpLink()
    link.rating = (30.5, 5.1)                                       # within 5 %
    d2 = EtpSupply(link, PsuParams(model="etp3005a"))
    d2.open()
    assert "warning" not in d2.info
    for word in ("EAST TESTER ETP3005A", "etp3005a", "Zhongchuang PSU"):
        class Named(SimEtpLink):
            def _reply(self, c, word=word):
                return word if c == "*IDN?" else super()._reply(c)
        d3 = EtpSupply(Named(), PsuParams(model="etp3005a"))
        d3.open()
        assert "note" not in d3.info


def test_a_rating_that_cannot_be_read_is_noted_but_connecting_works():
    class NoRating(SimEtpLink):
        def _reply(self, c):
            return "n/a" if c.startswith("READ:SPE") else super()._reply(c)
    drv = EtpSupply(NoRating(), PsuParams(model="etp3005a"))
    drv.open()
    assert "READ:SPEV?" in drv.info["warning"] and "'n/a'" in drv.info["warning"] and "rating" not in drv.info
    assert drv.read()[0] >= 0.0


def test_no_answer_to_the_identification_or_a_malformed_reading_is_an_error_with_the_raw_reply():
    class Mute(SimEtpLink):
        def _reply(self, c):
            return None
    with pytest.raises(DeviceProtocolError):
        EtpSupply(Mute(), PsuParams(model="etp3005a")).open()

    class Blank(SimEtpLink):
        def _reply(self, c):
            return "   " if c == "*IDN?" else super()._reply(c)
    link = Blank()
    with pytest.raises(DeviceProtocolError, match="did not answer"):
        EtpSupply(link, PsuParams(model="etp3005a")).open()
    assert link.opened is False                                     # a failed open closes the link

    class Odd(SimEtpLink):
        def _reply(self, c):
            return "ERR 05" if c == "READ:ALL?" else super()._reply(c)
    drv = EtpSupply(Odd(), PsuParams(model="etp3005a"))
    drv.open()
    with pytest.raises(DeviceProtocolError) as exc:
        drv.read()
    assert "'ERR 05'" in str(exc.value) and "READ:ALL?" in str(exc.value)


def test_a_value_far_outside_the_rating_is_refused_instead_of_recorded():
    class Millivolts(SimEtpLink):
        def _reply(self, c):
            return "12340,1234" if c == "READ:ALL?" else super()._reply(c)
    drv = EtpSupply(Millivolts(), PsuParams(model="etp3005a"))
    drv.open()
    with pytest.raises(DeviceProtocolError, match="Implausible reply to READ:ALL\\?: '12340,1234'"):
        drv.read()

    class BadSet(SimEtpLink):
        def _reply(self, c):
            return "3000" if c == "SOUR:VOLT?" else super()._reply(c)
    with pytest.raises(DeviceProtocolError, match="Implausible reply to SOUR:VOLT\\?: '3000'"):
        EtpSupply(BadSet(), PsuParams(model="etp3005a")).open()


def test_make_instrument_routes_the_series_to_its_driver_and_the_simulated_link():
    for key in ETP_MODELS:
        sim = make_instrument(SourceSpec.new(KIND_PSU, "S", simulated=True, model=key, baudrate=9600))
        assert isinstance(sim, EtpSupply) and isinstance(sim.link, SimEtpLink) and sim.link.model == key
        assert (sim.max_v, sim.max_a) == ETP_MODELS[key]
    real = make_instrument(SourceSpec.new(KIND_PSU, "R", model="etp3005a", port="COM9", baudrate=9600))
    assert isinstance(real.link, EtpLink) and (real.link.port, real.link.baudrate) == ("COM9", 9600)
    spec = SourceSpec.new(KIND_PSU, "L", simulated=True, model="etp3005a")
    spec.sim = {"layout": "units"}
    assert make_instrument(spec).link.layout == "units"
    assert [c.name for c in instrument_channels(SourceSpec.new(KIND_PSU, "S", model="etp3005a"))] == ["V", "I", "P", "Vset"]


# ------------------------------------------------------------------------------------------------- the serial link
class FakeSerial:
    """A serial port that answers the commands in ``replies`` (command -> bytes); a set command can be answered too."""
    instances = []

    def __init__(self, **kw):
        self.kw, self.queue, self.log, self.resets = kw, b"", [], []
        self.replies = {}
        FakeSerial.instances.append(self)

    def write(self, data):
        self.log.append((time.monotonic(), data))
        reply = self.replies.get(data.decode().strip())
        if reply is not None:
            self.queue += reply

    def reset_input_buffer(self):
        self.resets.append(len(self.log))
        self.queue = b""

    def read(self, n):
        data, self.queue = self.queue[:n], self.queue[n:]
        if not data:
            time.sleep(0.005)
        return data

    def close(self):
        pass


@pytest.fixture
def fake_serial(monkeypatch):
    FakeSerial.instances = []
    monkeypatch.setattr(etp_mod, "serial", types.SimpleNamespace(Serial=FakeSerial, SerialException=OSError))
    return FakeSerial


def test_the_link_opens_9600_8n1_and_sends_lf_terminated_commands(fake_serial):
    link = EtpLink("COM7", 9600)
    link.open()
    ser = fake_serial.instances[0]
    assert ser.kw["port"] == "COM7" and ser.kw["baudrate"] == 9600 and ser.kw["bytesize"] == 8
    assert ser.kw["parity"] == "N" and ser.kw["stopbits"] == 1
    ser.replies["READ:ALL?"] = b"12.34,1.234\r\n"
    ser.replies["*IDN?"] = b"EAST TESTER,ETP3005A\n"
    seen = []
    link.trace = lambda d, t: seen.append((d, t))
    assert link.query("READ:ALL?") == "12.34,1.234" and link.query("*IDN?") == "EAST TESTER,ETP3005A"
    assert [d for _t, d in ser.log] == [b"READ:ALL?\n", b"*IDN?\n"]
    assert seen == [("tx", "READ:ALL?\n"), ("rx", "12.34,1.234\r\n"), ("tx", "*IDN?\n"), ("rx", "EAST TESTER,ETP3005A\n")]
    link.close()
    assert link.ser is None


def test_the_link_keeps_a_gap_between_commands_and_discards_stale_input_before_a_query(fake_serial):
    link = EtpLink("COM7")
    link.open()
    ser = fake_serial.instances[0]
    ser.replies["SOUR:VOLT 5.00"] = b"OK\r\n"                         # a supply that answers a set command
    ser.replies["SOUR:VOLT?"] = b"5.00\r\n"
    link.write("SOUR:VOLT 5.00")
    link.write("SOUR:CURR 1.000")
    assert link.query("SOUR:VOLT?") == "5.00"                        # not the "OK" of the set command
    times = [t for t, _d in ser.log]
    assert [d for _t, d in ser.log] == [b"SOUR:VOLT 5.00\n", b"SOUR:CURR 1.000\n", b"SOUR:VOLT?\n"]
    assert all(b - a >= etp_mod.GAP_S - 0.005 for a, b in zip(times, times[1:]))
    assert ser.resets == [2]                                         # reset once, before the query was written, none before the sets
    ser.queue = b"stale line\r\n"                                    # something left from earlier
    assert link.query("SOUR:VOLT?") == "5.00"


def test_a_query_without_a_line_end_or_without_anything_is_a_protocol_error_with_the_cable_hint(fake_serial, monkeypatch):
    monkeypatch.setattr(etp_mod, "REPLY_TIMEOUT_S", 0.25)
    link = EtpLink("COM7")
    link.open()
    ser = fake_serial.instances[0]
    with pytest.raises(DeviceProtocolError) as exc:
        link.query("READ:ALL?")
    assert "No answer to 'READ:ALL?'" in str(exc.value)
    assert exc.value.hint == "Check the cable (RS-232 DB9: a USB-RS232 adapter), 9600 baud, and that the supply is switched on"
    ser.replies["READ:ALL?"] = b"12.34,1."                            # an unfinished line
    with pytest.raises(DeviceProtocolError, match="received '12.34,1.'"):
        link.query("READ:ALL?")
    ser.replies["READ:ALL?"] = b"\r\n"                                # an empty line
    with pytest.raises(DeviceProtocolError, match="No answer"):
        link.query("READ:ALL?")


def test_link_open_and_io_failures_are_reported_as_such(fake_serial, monkeypatch):
    with pytest.raises(Exception, match="No serial port is set"):
        EtpLink("").open()

    def boom(**kw):
        raise OSError("port busy")
    monkeypatch.setattr(etp_mod, "serial", types.SimpleNamespace(Serial=boom, SerialException=OSError))
    with pytest.raises(Exception, match="Cannot open COM7: port busy"):
        EtpLink("COM7").open()
    monkeypatch.setattr(etp_mod, "serial", types.SimpleNamespace(Serial=FakeSerial, SerialException=OSError))
    link = EtpLink("COM7")
    link.open()
    link.ser.write = lambda data: (_ for _ in ()).throw(OSError("gone"))
    with pytest.raises(DeviceDisconnected, match="Serial write failed"):
        link.write("SOUR:VOLT 1.00")


def test_a_driver_on_the_fake_port_reads_through_the_whole_sequence(fake_serial, monkeypatch):
    monkeypatch.setattr(etp_mod, "GAP_S", 0.0)
    link = EtpLink("COM7")
    drv = EtpSupply(link, PsuParams(model="etp3005a", port="COM7", baudrate=9600))
    orig = fake_serial.__init__

    def init(self, **kw):
        orig(self, **kw)
        self.replies = {"*IDN?": b"EAST TESTER ETP3005A V1\r\n", "SOUR:VOLT?": b"12.00\r\n", "SOUR:CURR?": b"1.500\r\n",
                        "READ:SPEV?": b"30.00\r\n", "READ:SPEI?": b"5.000\r\n", "READ:ALL?": b"11.98V,1.499A\r\n"}
    monkeypatch.setattr(fake_serial, "__init__", init)
    drv.open()
    assert drv.state() == {"vset": 12.0, "iset": 1.5, "output": True} and drv.info["rating"] == "30 V / 5 A"
    assert drv.read() == pytest.approx((11.98, 1.499, 11.98 * 1.499, 12.0))
    sent = [d for _t, d in fake_serial.instances[0].log]
    assert sent[:5] == [b"*IDN?\n", b"SOUR:VOLT?\n", b"SOUR:CURR?\n", b"READ:SPEV?\n", b"READ:SPEI?\n"]
    assert b"SOUR:VOLT 1" not in b"".join(sent)                        # connecting wrote no setter


# ------------------------------------------------------------------------------------------------- manager and worker
@pytest.fixture
def mgr():
    sess = Session("test", retention_s=30.0)
    m = SourceManager(sess)
    yield m
    m.shutdown()
    sess.close()


def sim_etp(name="ETP", model="etp3005a", **kw):
    return SourceSpec.new(KIND_PSU, name, simulated=True, model=model, baudrate=9600, poll_s=0.1, **kw)


def test_a_simulated_etp_streams_v_i_p_and_vset_and_follows_the_setpoint(mgr):
    s = mgr.add(sim_etp())
    mgr.connect(s.id)
    ser = mgr.session.series[s.id]
    assert wait_for(lambda: ser.n > 5, 6)
    assert [c.name for c in ser.channels] == ["V", "I", "P", "Vset"]
    h = mgr.snapshot()[s.id]
    assert h.state.value == "running" and h.notes["device"].startswith("EAST TESTER,ETP3005A") and h.notes["rating"] == "30 V / 5 A"
    assert mgr.instrument_state(s.id) == {"vset": 5.0, "iset": 1.0, "output": True}
    assert mgr.set_source_voltage(s.id, 12_000) == 12_000
    mgr.instrument_command(s.id, "set_current", 2.0)
    assert wait_for(lambda: ser.latest()[1][3] == 12.0 and ser.latest()[1][0] > 9.0, 8)
    t, v = ser.rows()
    assert v[-1][2] == pytest.approx(v[-1][0] * v[-1][1], rel=1e-6) and mgr.instrument_state(s.id)["iset"] == 2.0
    assert "12.00 V" in [e.label for e in mgr.session.events.all()]
    with pytest.raises(VoltageControlError, match="outside the range of ETP \\(0-30 V\\)"):
        mgr.set_source_voltage(s.id, 30_500)
    mgr.set_source_voltage(s.id, 30_000)
    assert mgr.instrument_state(s.id)["vset"] == 30.0


def test_the_manager_never_switches_a_supply_without_an_output_switch(mgr):
    s = mgr.add(sim_etp())
    with pytest.raises(VoltageControlError, match="no output switch"):             # even while it is not connected
        mgr.set_dut_power(s.id, True)
    mgr.connect(s.id)
    assert wait_for(lambda: mgr.session.series[s.id].n > 3, 6)
    link = mgr.workers[s.id].transport.link
    before = list(link.commands)
    events = len(mgr.session.events.all())
    for on in (True, False):
        with pytest.raises(VoltageControlError) as exc:
            mgr.set_dut_power(s.id, on)
        assert str(exc.value) == NO_OUTPUT_SWITCH
        with pytest.raises(VoltageControlError) as exc:
            mgr.instrument_command(s.id, "set_output", on)
        assert str(exc.value) == NO_OUTPUT_SWITCH
    assert len(mgr.session.events.all()) == events                                   # no "Output on / off" event
    assert not [c for c in link.commands[len(before):] if "OUT" in c.upper() or "SOUR:VOLT " in c]
    assert mgr.instrument_state(s.id)["output"] is True
    other = mgr.add(SourceSpec.new(KIND_PSU, "OWON", simulated=True))               # the supplies with a switch are unchanged
    mgr.connect(other.id)
    assert wait_for(lambda: mgr.session.series[other.id].n > 3, 6)
    mgr.set_dut_power(other.id, True)
    assert wait_for(lambda: mgr.instrument_state(other.id)["output"] is True, 3)
    assert "Output on" in [e.label for e in mgr.session.events.all()]


def test_a_voltage_program_runs_on_the_simulated_etp_by_setting_voltages(mgr):
    s = mgr.add(sim_etp())
    mgr.connect(s.id)
    assert wait_for(lambda: mgr.session.series[s.id].n > 3, 6)
    prog = parse_text("4V 2s, 9V 2s, 12V 2s")
    assert prog.problems(0, 30_000, "East Tester ETP3005A") == []
    assert Program([Segment(31_000, 2.0)]).problems(0, 30_000, "East Tester ETP3005A")
    runner = VoltageRunner(lambda mv: mgr.set_source_voltage(s.id, mv), time_scale=20.0)
    runner.start(prog, lo_mv=0, hi_mv=30_000, device="East Tester ETP3005A")
    end = time.time() + 10
    while time.time() < end and runner.active:
        time.sleep(0.02)
    assert runner.state == "finished", (runner.state, runner.error)
    assert wait_for(lambda: mgr.instrument_state(s.id)["vset"] == 12.0, 3)
    labels = [e.label for e in mgr.session.events.all() if e.data.get("voltage_step")]
    assert labels[-3:] == ["4.00 V", "9.00 V", "12.00 V"]


def test_a_supply_that_stops_answering_ends_the_connection_after_three_failures(mgr, monkeypatch):
    s = mgr.add(sim_etp())
    s.auto_reconnect = False
    mgr.connect(s.id)
    assert wait_for(lambda: mgr.session.series[s.id].n > 3, 6)
    link = mgr.workers[s.id].transport.link
    orig = link._reply
    link._reply = lambda c: None if c == "READ:ALL?" else orig(c)
    assert wait_for(lambda: mgr.snapshot()[s.id].state.value == "error", 10)
    assert "READ:ALL?" in mgr.snapshot()[s.id].last_error


def test_the_etp_readings_are_recorded_and_the_recording_reopens(tmp_path, mgr):
    s = mgr.add(sim_etp("Bench ETP", model="etp6005a"))
    rec = Recorder(mgr.session, tmp_path, "etp", sources_config=lambda: [x.to_dict() for x in mgr.specs.values()], hub=mgr.hub)
    mgr.connect(s.id)
    assert wait_for(lambda: mgr.session.series[s.id].n > 3, 6)
    rec.start()
    mgr.set_source_voltage(s.id, 20_000)
    assert wait_for(lambda: mgr.session.series[s.id].latest()[1][3] == 20.0, 6)
    time.sleep(0.5)
    mgr.disconnect_all()
    path = rec.stop()
    replay = open_recording(path)
    ser = replay.series[s.id]
    assert [c.name for c in ser.channels] == ["V", "I", "P", "Vset"] and ser.n > 3 and ser.latest()[1][3] == 20.0
    src = replay.sources[s.id]
    assert src.kind == "psu"
    spec = SourceSpec.from_dict(next(x for x in [y.to_dict() for y in mgr.specs.values()] if x["id"] == s.id))
    assert spec.psu().model == "etp6005a" and spec.psu().limits() == (60.0, 5.0) and not spec.psu().output_switch()
    assert "20.00 V" in [e.label for e in replay.events.all()]
    replay.close()


# ------------------------------------------------------------------------------------------------- UI
@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture(scope="module")
def bench(app, tmp_path_factory):
    ctx = make_ctx(tmp_path_factory.mktemp("etp"), n_ppk=0, n_uart=0, connect=False)
    ctx.set_live_window(20.0)
    ids = {}
    for key, spec in (("etp", SourceSpec.new(KIND_PSU, "ETP", simulated=True, model="etp3005a", baudrate=9600)),
                      ("etp60", SourceSpec.new(KIND_PSU, "ETP60", simulated=True, model="etp6005a", baudrate=9600)),
                      ("owon", SourceSpec.new(KIND_PSU, "OWON PSU", simulated=True))):
        ids[key] = ctx.manager.add(spec).id
    ctx.ids = ids
    ctx.sources_changed.emit()
    ctx.manager.connect_all()
    end = time.time() + 10
    while time.time() < end and not all(ctx.manager.snapshot()[i].state.value == "running" for i in ids.values()):
        app.processEvents()
        time.sleep(0.05)
    yield ctx
    ctx.shutdown()


def wait(app, cond, panel=None, seconds=8.0):
    end = time.time() + seconds
    while time.time() < end:
        if panel is not None:
            panel.refresh()
        app.processEvents()
        if cond():
            return True
        time.sleep(0.03)
    return False


def select(app, panel, sid):
    panel.combo.setCurrentIndex(panel.combo.findData(sid))
    pump(app, 0.3, [panel])


@pytest.fixture
def ctl(app, bench):
    p = create_panel(bench, "devicectl")
    p.resize(420, 320)
    p.show()
    pump(app, 0.2, [p])
    yield p
    p.cleanup()
    p.deleteLater()


@pytest.fixture
def volt(app, bench):
    p = create_panel(bench, "sweep")
    p.resize(560, 700)
    p.show()
    pump(app, 0.2, [p])
    yield p
    p.cleanup()
    p.deleteLater()


def ask_log(monkeypatch, answer=Yes):
    calls = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "question",
                        staticmethod(lambda parent, title, text, *a, **k: calls.append((title, text)) or answer))
    return calls


def test_the_control_page_of_an_etp_has_an_inert_output_button_and_no_confirmation(app, bench, ctl, monkeypatch):
    sid = bench.ids["etp"]
    select(app, ctl, sid)
    assert ctl.stack.currentIndex() == 3
    assert wait(app, lambda: ctl.p_volt.isEnabled() and ctl.p_v_lbl.text() != "--", ctl)
    assert ctl.p_volt.maximum() == 30.0 and ctl.p_cur.maximum() == 5.0 and ctl.p_volt.decimals() == 2
    assert "East Tester ETP3005A (0-30 V / 0-5 A)" in ctl.p_volt.toolTip()
    assert not ctl.p_out.isEnabled() and ctl.p_out.text() == "Output: always on"
    assert "no output switch" in ctl.p_out.toolTip() and "power button" in ctl.p_out.toolTip()
    assert "Output ON" not in ctl.p_status.text() and "Output OFF" not in ctl.p_status.text() and "set 5.00" in ctl.p_status.text()
    calls = ask_log(monkeypatch)
    dc._OUTPUT_CONFIRMED.discard(sid)
    ctl.p_out.click()                                                   # (disabled: nothing happens)
    ctl._toggle_output()                                                # ... and not even when called directly
    pump(app, 0.3, [ctl])
    assert not calls and sid not in dc._OUTPUT_CONFIRMED
    assert not any(e.label.startswith("Output") for e in bench.live.events.all() if e.source_id == sid)
    ctl.p_volt.setValue(12.5)                                           # the voltage and the current limit work as usual
    ctl.p_set_v.click()
    assert wait(app, lambda: bench.manager.instrument_state(sid)["vset"] == 12.5, ctl)
    ctl.p_cur.setValue(0.75)
    ctl.p_set_i.click()
    assert wait(app, lambda: bench.manager.instrument_state(sid)["iset"] == 0.75, ctl)
    assert not ctl.p_out.isEnabled()                                    # still inert after commands
    bench.manager.set_source_voltage(sid, 5000)
    bench.manager.instrument_command(sid, "set_current", 1.0)


def test_the_output_button_of_the_other_supplies_is_unchanged_and_the_page_switches_back(app, bench, ctl, monkeypatch):
    select(app, ctl, bench.ids["owon"])
    assert wait(app, lambda: ctl.p_out.isEnabled(), ctl)
    assert ctl.p_out.text() in ("Output: ON", "Output: OFF") and "no output switch" not in ctl.p_out.toolTip()
    assert "Output " in ctl.p_status.text() or ctl.p_status.text() == ""
    calls = ask_log(monkeypatch, QtWidgets.QMessageBox.StandardButton.No)
    dc._OUTPUT_CONFIRMED.discard(bench.ids["owon"])
    if ctl.p_out.text() == "Output: OFF":
        ctl.p_out.click()
        assert len(calls) == 1
    select(app, ctl, bench.ids["etp"])
    assert not ctl.p_out.isEnabled() and ctl.p_out.text() == "Output: always on"
    select(app, ctl, bench.ids["owon"])
    assert wait(app, lambda: ctl.p_out.isEnabled(), ctl) and ctl.p_out.text() in ("Output: ON", "Output: OFF")


def test_voltage_control_takes_the_etp_range_and_refuses_the_output_off_end_action(app, bench, volt, monkeypatch):
    sid = bench.ids["etp"]
    volt.set_target(f"{sid}|voltage")
    assert (volt._profile.lo, volt._profile.hi) == (0, 30000) and volt._profile.device == "East Tester ETP3005A" and not volt._profile.off_label
    assert "no output switch" in volt.mode_lbl.text() and "Device Control" not in volt.mode_lbl.text()
    assert "no output switch" in volt.text.toolTip()
    off = volt.end.findData("off")
    assert not volt.end.model().item(off).isEnabled() and "no output switch" in volt.end.itemData(off, QtCore.Qt.ItemDataRole.ToolTipRole)
    assert all(volt.end.model().item(i).isEnabled() for i in range(volt.end.count()) if i != off)
    volt.set_program(parse_text("4V 2s, 9V 2s, then off"))
    probs = volt._problems()
    assert len(probs) == 1 and "no output switch" in probs[0] and not volt.b_run.isEnabled()
    warned = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", staticmethod(lambda p, t, text, *a, **k: warned.append(text)))
    calls = ask_log(monkeypatch)
    volt.run()
    assert warned and "no output switch" in warned[0] and not calls and volt.runner is None
    volt.set_program(parse_text("4V 2s, 9V 2s, then keep"))
    assert volt._problems() == [] and volt.b_run.isEnabled()
    volt.set_target(f"{bench.ids['owon']}|voltage")                                # a supply with a switch offers it again
    assert volt._profile.off_label and all(volt.end.model().item(i).isEnabled() for i in range(volt.end.count()))
    assert "Device Control" in volt.mode_lbl.text()
    volt.set_program(parse_text("4V 2s, 9V 2s, then off"))
    assert volt._problems() == []


def test_a_program_runs_on_the_simulated_etp_from_the_panel(app, bench, volt, monkeypatch):
    sid = bench.ids["etp"]
    volt.set_target(f"{sid}|voltage")
    calls = ask_log(monkeypatch)
    volt.time_scale = 25.0
    volt.set_program(parse_text("4V 5s, 9V 5s, 12V 5s, then return"))
    volt.run()
    assert len(calls) == 1 and "East Tester ETP3005A, 0-30 V" in calls[0][1] and "up to 12.00 V" in calls[0][1]
    assert "OFF" not in calls[0][1]                                                # the output is never "off" on an ETP
    end = time.time() + 15
    while time.time() < end and volt.runner.active:
        volt.refresh()
        app.processEvents()
        time.sleep(0.02)
    assert volt.runner.state == "finished", (volt.runner.state, volt.runner.error)
    assert wait(app, lambda: bench.manager.instrument_state(sid)["vset"] == 4.0)   # "return" went back to the first step
    volt.refresh()
    assert " · off" not in volt.output_lbl.text()
    bench.manager.set_source_voltage(sid, 5000)


# ------------------------------------------------------------------------------------------------- dialog and card
@pytest.fixture
def win(app, tmp_path, monkeypatch):
    monkeypatch.setattr(dialogs, "serial_ports", lambda: [])
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    w = MainWindow(ctx, restore_workspace=False)
    w.show()
    yield w
    w.ctx.manager.disconnect_all()
    w.close()


def test_the_supply_dialog_lists_the_series_and_round_trips_an_etp(app, win):
    d = InstrumentDialog(win, SourceSpec.new(KIND_PSU, "PSU #1"))
    d.show()
    labels = [d.model.itemText(i) for i in range(d.model.count())]
    assert labels == [m["label"] for m in PSU_MODELS.values()]
    assert [lbl for lbl in labels if lbl.startswith("East Tester")] == ["East Tester " + k.upper() for k in ETP_MODELS]
    assert d.baud.currentText() == "115200"
    d.model.setCurrentIndex(d.model.findData("etp3005a"))
    assert d.baud.currentText() == "9600" and d.port_row.isVisible() and d.poll.isVisible()
    for w in (d.model, d.port, d.baud):
        tip = w.toolTip()
        assert "RS-232" in tip and "USB-RS232 adapter" in tip and "9600 baud" in tip and "no output switch" in tip
    assert "Normally 115200" not in d.baud.toolTip()
    d.port.setEditText("COM5")
    out = d.result_spec()
    assert out.psu() == PsuParams(model="etp3005a", port="COM5", baudrate=9600, poll_s=0.3, stall_timeout_s=5.0)
    d.model.setCurrentIndex(d.model.findData("spe6053"))
    assert d.baud.currentText() == "115200" and "Normally 115200" in d.baud.toolTip() and "no output switch" not in d.model.toolTip()
    d.close()
    again = InstrumentDialog(win, out)
    assert again.model.currentData() == "etp3005a" and again.baud.currentText() == "9600" and again.port.currentText() == "COM5"
    again.close()
    sim = InstrumentDialog(win, SourceSpec.new(KIND_PSU, "Sim PSU #1", simulated=True))
    sim.show()
    sim.model.setCurrentIndex(sim.model.findData("etp3010a"))                      # a simulated supply takes the model from the combo
    assert not sim.port_row.isVisible() and sim.result_spec().psu().model == "etp3010a" and sim.result_spec().psu().limits() == (30.0, 10.0)
    sim.close()


def test_the_add_menus_offer_the_etp_and_a_new_one_starts_with_its_defaults(app, win, monkeypatch):
    acq = next(a.menu() for a in win.menubar.actions() if "Acquisition" in a.text())
    add_menu = next(a.menu() for a in acq.actions() if a.text() == "Add source")
    btn = [b for b in win.sidebar.body.findChildren(QtWidgets.QToolButton) if b.text() == "Add"][0]
    for menu in (add_menu, btn.menu()):
        texts = [a.text() for a in menu.actions()]
        assert "Power supply (OWON, Korad, East Tester)…" in texts and "Power supply (East Tester ETP3005A)…" not in texts      # (one entry for the kind: the model is chosen in the dialog)
    seen = []
    connected = []
    monkeypatch.setattr(win.ctx.manager, "connect", lambda sid: connected.append(sid))

    models = []

    def fake_exec(self):
        seen.append((self.spec.kind, self.spec.name, dict(self.spec.params)))
        models.append([self.model.itemData(i) for i in range(self.model.count())])
        return Accepted
    monkeypatch.setattr(InstrumentDialog, "exec", fake_exec)
    next(a for a in btn.menu().actions() if a.text() == "Power supply (OWON, Korad, East Tester)…").trigger()
    assert seen == [(KIND_PSU, "PSU #1", {})] and not connected                          # (it opens on the first model)
    assert "etp3005a" in models[0] and "kd3005p" in models[0] and models[0][0] == "spe6053"      # (the East Tester supplies are in its Model box)


def test_the_sidebar_card_names_the_model_and_never_claims_the_output_is_off(app, win):
    mgr, sb = win.ctx.manager, win.sidebar
    real = mgr.add(SourceSpec.new(KIND_PSU, "Bench", model="etp3005a", port="COM5", baudrate=9600))
    sim = mgr.add(SourceSpec.new(KIND_PSU, "Sim", simulated=True, model="etp3005a", baudrate=9600, poll_s=0.1))
    owon = mgr.add(SourceSpec.new(KIND_PSU, "OWON", simulated=True, poll_s=0.1))
    win.ctx.sources_changed.emit()
    assert sb._cards[real.id].sub.text() == "COM5   ETP3005A" and sb._cards[sim.id].sub.text() == "simulated   ETP3005A"
    assert sb._cards[owon.id].sub.text() == "simulated"
    mgr.connect(sim.id)
    mgr.connect(owon.id)
    assert wait(app, lambda: (sb.update_status(), sb._cards[owon.id].badge.isVisibleTo(sb))[1])
    assert sb._cards[owon.id].badge.text() in ("ON", "OFF")
    assert wait(app, lambda: (sb.update_status(), sb._cards[sim.id].value.text().endswith(" V"))[1])
    assert not sb._cards[sim.id].badge.isVisibleTo(sb)                              # no ON / OFF pill for a supply without a switch
    assert "off" not in sb._cards[sim.id].value.text().lower()
