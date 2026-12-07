"""More bench instruments: Korad KD3005P power supply, Keithley DMM6500 multimeter, Mini-Circuits RC4DAT attenuator. Drivers run on
simulated links; the TCP, HTTP, VISA and Korad serial links are exercised against small in-process stand-ins (a socket server, an HTTP
server, a fake ``pyvisa``, a fake ``serial.Serial``). None of the real instruments was available."""
import http.server
import socket
import socketserver
import threading
import time
import types

import pytest

from app.core.errors import DeviceDisconnected, DeviceOpenError, DeviceProtocolError, SourceState, VoltageControlError
from app.devices import korad as korad_mod
from app.devices import scpi_links
from app.devices.attenuator import Rc4dat, SimAttLink
from app.devices.instruments import instrument_channels, make_instrument, meter_ranges
from app.devices.keithley import Dmm6500, SimDmmLink
from app.devices.korad import Kd3005p, KoradLink, SimKoradLink
from app.devices.manager import SourceManager
from app.devices.scpi_links import HttpLink, TcpScpi, VisaScpi
from app.devices.specs import (KIND_ATT, KIND_METER, KIND_PSU, AttParams, MeterParams, PsuParams, SourceSpec)
from app.storage.recording import Recorder, open_recording
from app.storage.session import Session

from test_acquisition import wait_for


# ------------------------------------------------------------------------------------------------- Korad KD3005P
def korad():
    link = SimKoradLink(seed=1, load_ohm=10.0)
    writes = []
    orig = link.write
    link.write = lambda cmd: (writes.append(cmd), orig(cmd))[1]
    return Kd3005p(link, PsuParams(model="kd3005p", port="SIM", baudrate=9600)), link, writes


def test_kd3005p_connecting_only_reads_and_it_controls_within_30_v():
    drv, link, writes = korad()
    drv.open()
    assert writes == [] and not link.out and drv.info["device"].startswith("KORAD KD3005P") and drv.info["serial"] == "SIM00003"
    assert drv.state() == {"vset": 5.0, "iset": 1.0, "output": False}
    assert drv.set_voltage(12.0) == 12.0 and drv.set_current(0.5) == 0.5 and drv.set_output(True) is True
    assert writes == ["VSET1:12.00", "ISET1:0.500", "OUT1"]
    for _ in range(20):
        v, i, p, vset = drv.read()
        time.sleep(0.03)
    assert vset == 12.0 and p == pytest.approx(v * i) and v < 6.0 and i <= 0.51          # constant-current mode into 10 ohm
    with pytest.raises(DeviceProtocolError):
        drv.set_voltage(30.5)
    with pytest.raises(DeviceProtocolError):
        drv.set_current(5.5)
    drv.set_output(False)
    assert link.out is False and drv.state()["output"] is False
    drv.close()


def test_kd3005p_refuses_a_port_that_is_not_a_korad():
    class Other(SimKoradLink):
        def _exec(self, cmd):
            return "SOMETHING ELSE" if cmd == "*IDN?" else None
    with pytest.raises(DeviceProtocolError, match="not a Korad"):
        Kd3005p(Other(), PsuParams(model="kd3005p")).open()


def test_the_korad_serial_link_sends_bare_commands_with_a_pause_and_collects_unterminated_replies(monkeypatch):
    sent = []

    class FakeSerial:
        def __init__(self, **kw):
            self.kw, self.out, self.queue = kw, [], []

        def write(self, data):
            sent.append(data)
            if data == b"VOUT1?":
                self.queue = [b"12.", b"10"]                       # a reply arrives in pieces and has no terminator

        def reset_input_buffer(self):
            self.queue = []

        def read(self, n):
            return self.queue.pop(0) if self.queue else b""

        def close(self):
            pass
    fake = types.SimpleNamespace(Serial=FakeSerial, SerialException=OSError)
    monkeypatch.setattr(korad_mod, "serial", fake)
    link = KoradLink("COMX", 9600)
    link.open()
    assert link.ser.kw["baudrate"] == 9600 and link.ser.kw["port"] == "COMX"
    t0 = time.monotonic()
    assert link.query("VOUT1?") == "12.10"
    assert sent == [b"VOUT1?"] and time.monotonic() - t0 >= korad_mod.GAP_S
    with pytest.raises(DeviceProtocolError, match="No answer"):
        link.query("IOUT1?")
    link.close()


# ------------------------------------------------------------------------------------------------- Keithley DMM6500
def dmm(**kw):
    link = SimDmmLink(seed=1)
    writes = []
    orig = link.write
    link.write = lambda cmd: (writes.append(cmd), orig(cmd))[1]
    return Dmm6500(link, MeterParams(model="dmm6500", connection="tcp", host="SIM", **kw)), link, writes


def test_dmm6500_identifies_configures_with_scpi_and_reads():
    drv, link, writes = dmm(function="CURR:DC", range="AUTO", speed="F")
    drv.open()
    assert drv.info["device"] == "DMM6500" and drv.info["serial"] == "SIM0004" and "warning" not in drv.info
    assert writes[:3] == [':SENS:FUNC "CURR:DC"', ":SENS:CURR:RANG:AUTO ON", ":SENS:CURR:NPLC 0.01"]
    assert drv.channels()[0].unit == "A"
    (v,) = drv.read()
    assert 0.0 < v < 0.1
    drv.set_function("VOLT:DC", "10")
    assert writes[-3:] == [':SENS:FUNC "VOLT:DC"', ":SENS:VOLT:RANG 10", ":SENS:VOLT:NPLC 0.01"] and drv.channels()[0].name == "DCV"
    before = len(writes)
    drv.set_function("FREQ")
    assert writes[before:] == [':SENS:FUNC "FREQ"']                           # frequency has neither a range nor NPLC
    link.function = "RES"                                                      # somebody turns to resistance on the front panel
    for _ in range(8):
        drv.read()
    assert drv.function == "RES" and drv.channels()[0].unit == "Ω"
    with pytest.raises(DeviceProtocolError):
        drv.set_function("BOGUS")
    drv.close()


def test_dmm6500_in_its_tsp_command_set_is_configured_and_read_with_tsp_commands():
    """The meter is delivered in TSP mode, where the SCPI commands are syntax errors: the source used to end and retry forever."""
    link = SimDmmLink(seed=1, language="TSP")
    writes = []
    orig = link.write
    link.write = lambda cmd: (writes.append(cmd), orig(cmd))[1]
    drv = Dmm6500(link, MeterParams(model="dmm6500", connection="tcp", host="SIM", function="CURR:DC", range="AUTO", speed="F"))
    drv.open()
    assert drv.tsp and drv.info["command set"] == "TSP" and drv.info["device"] == "DMM6500" and "warning" not in drv.info
    assert writes[:3] == ["dmm.measure.func = dmm.FUNC_DC_CURRENT", "dmm.measure.autorange = dmm.ON", "dmm.measure.nplc = 0.01"]
    (v,) = drv.read()
    assert 0.0 < v < 0.1
    drv.set_function("VOLT:DC", "10")
    assert writes[-3:] == ["dmm.measure.func = dmm.FUNC_DC_VOLTAGE", "dmm.measure.range = 10", "dmm.measure.nplc = 0.01"]
    before = len(writes)
    drv.set_function("FREQ")
    assert writes[before:] == ["dmm.measure.func = dmm.FUNC_ACV_FREQUENCY"]               # no range, no NPLC
    link.function = "RES"                                                                 # somebody turns to resistance on the front panel
    for _ in range(8):
        drv.read()
    assert drv.function == "RES" and drv.channels()[0].unit == "Ω"
    assert link.errors == [] and drv.drain_errors() == []                                  # not one SCPI command reached the meter
    drv.close()


def test_the_tsp_error_queue_reports_errors_and_skips_notices():
    link = SimDmmLink(seed=1, language="TSP")
    link.errors = ["4917\tReading buffer defbuffer1 is 0% filled\t4\t2\t1\t2", '-222\tParameter data out of range\t1\t2\t1\t2']
    drv = Dmm6500(link, MeterParams(model="dmm6500", function="CURR:DC", range="7"))
    drv.open()
    assert drv.info["warning"] == '-222,"Parameter data out of range"'


def test_a_wrong_command_in_tsp_mode_lands_in_the_error_queue_of_the_simulated_meter():
    link = SimDmmLink(language="TSP")
    link.write(':SENS:FUNC "VOLT:DC"')
    assert link.query("print(errorqueue.next())").startswith("-285\t")
    assert link.query("print(errorqueue.next())").startswith("0\t")


def test_dmm6500_with_rejected_settings_says_so():
    class Picky(SimDmmLink):
        errs = ['-222,"Parameter data out of range"']

        def _exec(self, cmd):
            if cmd.upper() == ":SYST:ERR?":
                return self.errs.pop(0) if self.errs else '0,"No error"'
            return super()._exec(cmd)
    drv = Dmm6500(Picky(), MeterParams(model="dmm6500", function="CURR:DC", range="7"))
    drv.open()
    assert "-222" in drv.info["warning"]                                      # reported, the connection stays up


def test_the_ranges_of_each_model_come_from_one_table():
    assert [v for _l, v in meter_ranges("xdm1041", "VOLT:DC")] == ["0.5", "5", "50", "500", "1000"]
    assert meter_ranges("dmm6500", "CURR:DC")[0] == ("10 µA", "1E-5") and meter_ranges("dmm6500", "FREQ") == []
    assert [v for _l, v in meter_ranges("xdm1041", "FRES")] == ["500", "5000", "50000"]


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def test_the_tcp_link_talks_scpi_to_a_socket_server_and_reports_a_dead_one():
    sim = SimDmmLink(seed=2)

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            for raw in self.rfile:
                reply = sim._exec(raw.decode().strip())
                if reply is not None:
                    self.wfile.write(reply.encode() + b"\n")
    srv = _Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        drv = Dmm6500(TcpScpi("127.0.0.1", srv.server_address[1], timeout_s=2.0), MeterParams(model="dmm6500", function="VOLT:DC"))
        drv.open()
        assert drv.info["device"] == "DMM6500" and 3.0 < drv.read()[0] < 3.6
        drv.close()
    finally:
        srv.shutdown()
        srv.server_close()
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    with pytest.raises(DeviceOpenError, match="Cannot connect"):
        TcpScpi("127.0.0.1", port, timeout_s=0.5).open()
    with pytest.raises(DeviceOpenError, match="No network address"):
        TcpScpi("").open()


def test_the_visa_link_uses_pyvisa_and_explains_when_it_is_missing(monkeypatch):
    opened = {}

    class Inst:
        def query(self, cmd):
            return {"*IDN?": "KEITHLEY INSTRUMENTS,MODEL DMM6500,1,2\n"}.get(cmd, "0\n")

        def write(self, cmd):
            pass

        def close(self):
            opened["closed"] = True

    class RM:
        def open_resource(self, res):
            opened["res"] = res
            return Inst()

        def close(self):
            pass
    fake = types.SimpleNamespace(ResourceManager=RM)
    link = VisaScpi("USB0::0x05E6::0x6500::123::INSTR", module=fake)
    link.open()
    assert opened["res"].startswith("USB0::") and link.query("*IDN?").startswith("KEITHLEY")
    link.close()
    assert opened["closed"]
    monkeypatch.setitem(__import__("sys").modules, "pyvisa", None)
    with pytest.raises(DeviceOpenError, match="pyvisa is not installed"):
        VisaScpi("USB0::x").open()
    with pytest.raises(DeviceOpenError, match="No VISA resource"):
        VisaScpi("").open()
    with pytest.raises(DeviceOpenError, match="over the network or VISA"):
        make_instrument(SourceSpec.new(KIND_METER, "K", model="dmm6500", connection="serial")).open()


# ------------------------------------------------------------------------------------------------- Mini-Circuits RC4DAT
def test_rc4dat_reads_and_sets_channels_in_quarter_db_steps():
    link = SimAttLink()
    drv = Rc4dat(link, AttParams(host="SIM"))
    drv.open()
    assert drv.info["device"] == "RC4DAT-6G-95" and drv.info["serial"] == "SIM0005" and drv.read() == (95.0, 95.0, 95.0, 95.0)
    assert drv.set_attenuation(2, 15.8) == 15.75 and link.att == [95.0, 15.75, 95.0, 95.0]
    assert drv.set_all(10) == 10 and drv.read() == (10.0,) * 4 and drv.state()["att"] == [10.0] * 4
    for ch, db in ((0, 5), (5, 5), (1, -1), (1, 95.5)):
        with pytest.raises(DeviceProtocolError):
            drv.set_attenuation(ch, db)
    assert [c.name for c in drv.channels()] == ["CH1", "CH2", "CH3", "CH4"] and drv.channels()[0].unit == "dB"
    drv.close()


def test_rc4dat_refuses_something_that_is_not_an_attenuator_and_an_unexpected_reply():
    class Other(SimAttLink):
        def _exec(self, cmd):
            return "MN=SOMETHING" if cmd == ":MN?" else super()._exec(cmd)
    with pytest.raises(DeviceProtocolError, match="not a Mini-Circuits"):
        Rc4dat(Other(), AttParams()).open()

    class Garbled(SimAttLink):
        def _exec(self, cmd):
            return "1 2" if cmd == ":ATT?" else super()._exec(cmd)
    with pytest.raises(DeviceProtocolError, match="Unexpected answer"):
        Rc4dat(Garbled(), AttParams()).open()


def test_the_http_link_gets_the_command_as_the_path_and_the_body_is_the_reply():
    seen = []
    sim = SimAttLink()

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            body = (sim._exec(self.path[1:]) or "").encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        drv = Rc4dat(HttpLink("127.0.0.1", srv.server_address[1], timeout_s=2.0), AttParams(host="127.0.0.1"))
        drv.open()
        drv.set_attenuation(3, 20)
        assert drv.read()[2] == 20.0
        assert "/:MN?" in seen and "/:CHAN:3:SETATT:20" in seen and "/:ATT?" in seen
        drv.close()
    finally:
        srv.shutdown()
        srv.server_close()
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    with pytest.raises(DeviceOpenError, match="Cannot reach"):
        HttpLink("127.0.0.1", port, timeout_s=0.5).open() or HttpLink("127.0.0.1", port, timeout_s=0.5).query(":MN?")
    with pytest.raises(DeviceOpenError, match="No network address"):
        HttpLink("").open()


# ------------------------------------------------------------------------------------------------- manager and recording
@pytest.fixture
def mgr():
    sess = Session("test", retention_s=30.0)
    m = SourceManager(sess)
    yield m
    m.shutdown()
    sess.close()


def test_a_korad_is_a_power_supply_with_a_30_v_limit_and_a_dmm6500_a_multimeter(mgr):
    k = mgr.add(SourceSpec.new(KIND_PSU, "Korad", simulated=True, model="kd3005p", baudrate=9600))
    d = mgr.add(SourceSpec.new(KIND_METER, "Keithley", simulated=True, model="dmm6500", connection="tcp", speed="F"))
    mgr.connect(k.id)
    mgr.connect(d.id)
    assert wait_for(lambda: mgr.session.series[k.id].n > 4 and mgr.session.series[d.id].n > 10, 6)
    assert mgr.snapshot()[k.id].notes["device"].startswith("KORAD KD3005P") and mgr.snapshot()[d.id].notes["device"] == "DMM6500"
    assert mgr.set_source_voltage(k.id, 12_000) == 12_000
    with pytest.raises(VoltageControlError, match="outside the range"):
        mgr.set_source_voltage(k.id, 31_000)
    mgr.set_dut_power(k.id, True)
    assert wait_for(lambda: mgr.instrument_state(k.id).get("output") is True and mgr.instrument_state(k.id)["vset"] == 12.0, 4)
    mgr.instrument_command(d.id, "set_function", "CURR:DC", "AUTO")
    assert wait_for(lambda: mgr.session.series[d.id].channels[0].unit == "A", 4)


def test_an_attenuator_records_its_settings_and_changes_are_events(tmp_path, mgr):
    a = mgr.add(SourceSpec.new(KIND_ATT, "Atten", simulated=True, poll_s=0.1))
    assert instrument_channels(a)[0].name == "CH1"
    rec = Recorder(mgr.session, tmp_path, "att", sources_config=lambda: [s.to_dict() for s in mgr.specs.values()], hub=mgr.hub)
    mgr.connect(a.id)
    assert wait_for(lambda: mgr.session.series[a.id].n > 3, 6)
    with pytest.raises(VoltageControlError, match="not an attenuator"):
        mgr.set_attenuation("nope", 1, 10)
    rec.start()
    assert mgr.set_attenuation(a.id, 2, 33.3) == 33.25
    assert mgr.set_attenuation(a.id, None, 10) == 10
    assert wait_for(lambda: mgr.session.series[a.id].latest()[1][0] == 10.0, 4)
    assert mgr.instrument_state(a.id)["att"] == [10.0] * 4
    assert "CH2 33.25 dB" in [e.label for e in mgr.session.events.all()]
    time.sleep(0.4)
    mgr.disconnect_all()
    path = rec.stop()
    replay = open_recording(path)
    ser = replay.series[a.id]
    assert [c.name for c in ser.channels] == ["CH1", "CH2", "CH3", "CH4"] and ser.n > 3
    assert ser.latest()[1][0] == 10.0 and replay.sources[a.id].kind == "attenuator"
    replay.close()
    assert mgr.snapshot()[a.id].state in (SourceState.IDLE, SourceState.STOPPING)
    assert not isinstance(DeviceDisconnected("x"), VoltageControlError) and scpi_links.parse_number("9.9E37") != 9.9e37
