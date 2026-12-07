"""Elan USBscope50: the register protocol against a simulated scope, the hardware profile, the driver's settings and acquisitions,
and the make_scope wiring.

The simulated scope follows the vendor library's behaviour and what the real unit does at the bench, not the driver's assumptions: the
byte sequences asserted below (front-end register values, the 18-byte arm packet, the whole-ring read from the halt pointer) were taken by
running Elan's own ``USBscope50Drvr`` DLL against a fake serial layer and against the real scope (docs/protocols/usbscope50.md). The
sample memory is a 3072-sample ring; a burst from reg 0x0B delivers ``2 * reg 0x0F`` bytes (0 means 512) and advances the read
pointer (regs 5/6); reg 0x00 bit 0 stays set while an acquisition runs; the halt pointer (regs 0x14/0x15) says where it stopped.
Two bench facts are modelled because the first driver missed both: **an acquisition only finishes when the run register carries the
master bits 0x80 and 0x40**, and the trace follows the offset DAC (reg 3 = 1, reg 4) by about 1.6 codes per step, the input grounded (reg
0x02 = 0x04) reads a flat line, and the unit powers up with the DAC at a byte that rails the trace. The trigger is modelled the way
the bench showed it: reg 1 bits 0-1 pick the type (0 less than, 1 greater than, 2 falling edge, 3 rising edge), the threshold DAC (reg 3 = 2, reg
4) sets the level (one byte = one step of the offset DAC = 1.6 codes), a triggered acquisition (run register bit 4) finishes only when the signal does what the type says, and
the trigger pointer lands one sample after the first sample past the threshold, ``pre-trigger depth - 1`` samples into the record."""
import numpy as np
import pytest
import serial

from app.core.clock import SessionClock
from app.core.errors import DeviceOpenError, DeviceProtocolError
from app.devices import usbscope50 as us
from app.devices.scope import make_scope
from app.devices.specs import (SCOPE_MODELS, ScopeParams, ScopeSettings, SourceSpec, scope_hw)

RATE = 50e6            # the profile's top rate: ratio 1, the fastest (and shortest) test frame
RING = 3072            # six 512-byte blocks of sample memory
HALT = 1000            # where the fake acquisition "stopped": the oldest sample is at HALT + 1
DAC_ZERO = 139         # offset DAC byte that puts 0 V on code 128 (the tested unit)
DAC_SLOPE = 1.6        # codes per DAC step, as measured
DAC_RAIL = 96          # at or below this byte the trace sits on code 0 whatever the signal is
TRIG_ZERO_TRUE = 145.0                                         # the threshold DAC byte of 0 V on the tested unit (a grounded trace flips "less than" there)
TRIG_CODES_TRUE = 1.6                                          # ADC codes per threshold DAC byte, on every range


@pytest.fixture(autouse=True)
def fast_relays(monkeypatch):
    """The real front end needs ~50 ms to settle after a range change: not in the tests (one test puts it back)."""
    monkeypatch.setattr(us, "FRONT_SETTLE_S", 0.0)
    monkeypatch.setattr(us, "DAC_SETTLE_S", 0.0)
    monkeypatch.setattr(us, "APPLY_SETTLE_S", 0.0)


class FakeScope50:
    """The register file + the sample ring, in the confirmed wire language (no headers, no checksums)."""

    def __init__(self, amplitude=100.0, mid=128.0, halt=HALT, busy_polls=2):
        self.regs = bytearray(0x40)
        self.regs[0x09], self.regs[0x0E] = 0xE4, 0x22        # status: detected, untriggered; controller revision
        t = np.arange(RING)
        # the physical signal in time order, oldest sample first (the newest is the one written just before the halt pointer)
        self.timeline = np.clip(np.round(mid + amplitude * np.sin(2 * np.pi * t / 500.0)), 0, 255).astype(np.uint8)
        self.halt = halt
        self.regs[0x14], self.regs[0x15] = halt & 0xFF, halt >> 8
        self.regs[0x18], self.regs[0x19] = 0x34, 0x12         # a trigger pointer the driver must not trust for free-run frames
        self.busy_polls = busy_polls                         # reads of reg 0x00 before the run bit drops
        self._polls_left = 0
        self._running = False
        self.ptr = 0
        self.tx_log = []
        self.dac = 0                                         # the offset DAC byte (reg 3 = 1, reg 4): power-up leaves the trace railed low
        self.refreshes = 0                                   # acquisitions the hardware really ran (the sample memory was rewritten)
        self.period = 500                                    # samples per period of ``timeline`` (a triggered acquisition sees it repeat)
        self.trig_byte = 0                                   # the threshold DAC byte (reg 3 = 2, reg 4)
        self._record = None                                  # the record of the last triggered acquisition (None: ``timeline``, free run)
        self._started = False

    @property
    def dac_bias(self) -> int:
        """Codes the offset DAC adds to the trace: zero at byte 139, about 1.6 codes per step, railed low below ~100."""
        return int(round(DAC_SLOPE * (self.dac - DAC_ZERO)))

    @property
    def grounded(self) -> bool:
        return self.regs[0x02] == 0x04

    @property
    def ring(self) -> np.ndarray:
        """The sample memory as the hardware lays it out: timeline[n] sits at address (halt + 1 + n) % 3072."""
        mem = np.empty(RING, np.uint8)
        mem[(self.halt + 1 + np.arange(RING)) % RING] = self.timeline if self._record is None else self._record
        return mem

    def signal(self) -> np.ndarray:
        """One period of the signal at the input, in codes (the offset DAC not yet added)."""
        return np.full(1, 128, np.int16) if self.grounded else self.timeline[:self.period].astype(np.int16)

    def threshold_code(self) -> float:
        """The trigger threshold in ADC codes."""
        return 128.0 + (self.trig_byte - TRIG_ZERO_TRUE) * TRIG_CODES_TRUE

    def _begin(self, value: int) -> bool:
        """A run starts (the arm packet wrote the run bit): False when it is a triggered one whose trigger never comes."""
        if not value & 0x10:                                 # free run: the record is whatever ``timeline`` says
            self._record = None
            return True
        pre = max(2, self.regs[0x16] | (self.regs[0x17] << 8))
        base = self.signal() + (self.dac_bias if self.dac > DAC_RAIL else -1000)
        prev, thr, typ = np.roll(base, 1), self.threshold_code(), self.regs[1] & 3
        hit = (base <= thr) if typ == 0 else (base >= thr) if typ == 1 else ((prev >= thr) & (base < thr)) if typ == 2 else \
            ((prev < thr) & (base >= thr))
        if not hit.any():
            return False
        first = int(np.argmax(hit))                          # the first sample past the threshold
        sig = self.signal().astype(np.uint8)
        self._record = sig[(first + np.arange(RING) - (pre - 2)) % len(sig)]       # it sits at record index pre - 2
        trig = (self.halt + 1 + pre - 1) % RING              # the pointer is one sample later
        self.regs[0x18], self.regs[0x19] = trig & 0xFF, trig >> 8
        return True

    # -------------------------------------------------------------------------------------------- the wire
    def rx(self, data: bytes) -> bytes:
        out = bytearray()
        i = 0
        while i < len(data):
            b = data[i]
            op, reg = b >> 5, b & 0x1F
            if op in (0, 1):                                 # write pair: (reg | 0x20, value); the arm packet also carries bare regs
                self._write(reg, data[i + 1])
                i += 2
            elif op == 2:                                    # burst read
                out += self._burst(reg)
                i += 1
            else:                                            # read single
                out.append(self._read(reg))
                i += 1
        return bytes(out)

    def _write(self, reg: int, value: int) -> None:
        self.tx_log.append(("w", reg, value))
        self.regs[reg] = value
        if reg in (5, 6):                                    # SetPtr: the read pointer pair
            self.ptr = (self.regs[5] | (self.regs[6] << 8)) % RING
        if reg == 0 and value & 1:                           # run bit: an acquisition starts ...
            if (value & 0xC0) == 0xC0 and not self._started:  # ... but only a master unit with the trigger master bit ever finishes one
                self._started = True                         # (the arm packet writes the run bit several times: one acquisition)
                self._polls_left = self.busy_polls
                self.refreshes += 1
                self._running = self._begin(value)           # False: a trigger that never comes keeps the run bit set
        if reg == 0 and not value & 1:
            self._running = self._started = False
        if reg == 4 and self.regs[3] == 1:
            self.dac = value
        if reg == 4 and self.regs[3] == 2:
            self.trig_byte = value

    def _read(self, reg: int) -> int:
        self.tx_log.append(("r", reg))
        if reg == 0 and self._running:
            if self._polls_left <= 0:
                self._running = False
                self.regs[0] &= 0xFE                         # the hardware drops the run bit when the buffer is full
            else:
                self._polls_left -= 1
        return self.regs[reg]

    def _burst(self, reg: int) -> bytes:
        n = (2 * self.regs[0x0F]) or 512                     # reg 0x0F: burst length in 2-byte units, 0 = 256 units
        self.tx_log.append(("b", reg, n))
        if reg == 0x0B:
            addr = (self.ptr + np.arange(n)) % RING
            sig = np.full(RING, 128, np.int16) if self.grounded else self.ring.astype(np.int16)
            bias = self.dac_bias if self.dac > DAC_RAIL else -1000
            out = np.clip(sig[addr] + bias, 0, 255).astype(np.uint8).tobytes()
            self.ptr = (self.ptr + n) % RING
            return out
        return bytes((self.regs[reg],)) * n


class FakePort:
    """A pyserial stand-in: writes go to the fake scope, its replies queue up for the reads."""

    def __init__(self, scope=None, port="COM7", baudrate=921600, **kw):
        self.portname, self.baud = port, baudrate
        self.scope = scope
        self.rx_buf = bytearray()
        self.closed = False
        self.writes = []

    def write(self, data):
        if self.closed or self.scope is None:
            raise serial.SerialException("port is gone")
        self.rx_buf += self.scope.rx(bytes(data))
        self.writes.append(bytes(data))
        return len(data)

    def read(self, n=1):
        take, self.rx_buf = self.rx_buf[:max(n, 1)], self.rx_buf[max(n, 1):]
        return bytes(take)

    def flush(self):
        pass

    def reset_input_buffer(self):
        self.rx_buf.clear()

    def close(self):
        self.closed = True


class SilentPort(FakePort):
    """Writes are lost: the device is gone or is another 921600-mute thing (the pre-baud-sweep COM port)."""

    def write(self, data):
        self.writes.append(bytes(data))
        return len(data)


def make_device(scope=None, port="COM7", model="usbscope50", settings=None, **kw) -> us.UsbScope50Device:
    scope = scope or FakeScope50()
    made = FakePort(scope, port=port)
    factory = lambda **k: made
    p = ScopeParams(model=model, settings=settings or {})
    dev = us.UsbScope50Device(p, SessionClock(), port=port, factory=factory)
    return dev, scope, made


def settings_for(**changes) -> dict:
    d = {"model": "usbscope50", "timebase_s": 3000 / RATE, "trigger": {"source": "CH1", "sweep": "auto", "level": 1.0},
         "channels": {"CH1": {"probe": 1.0, "range_v": 6.0, "offset": 0.5}}}      # 6 V full screen = the hardware's +-3 V range
    for k, v in changes.items():
        d[k] = v
    return d


def reg_writes(scope, reg):
    return [e[2] for e in scope.tx_log if e[0] == "w" and e[1] == reg]


@pytest.fixture
def opened():
    dev, scope, port = make_device(settings=settings_for())
    dev.open()
    dev.apply(dev.settings)
    yield dev, scope, port
    dev.close()


# ================================================================================================= discovery and profile
def test_scope50_ports_are_found_by_vid_pid(monkeypatch):
    class P:
        def __init__(self, device, vid, pid):
            self.device, self.vid, self.pid = device, vid, pid
            self.description, self.hwid = f"CP210x ({device})", f"USB\\VID_{vid:04X}\\{device}"
    monkeypatch.setattr(us, "comports", lambda: [P("COM3", 0x10C4, 0xEA60), P("COM12", 0x10C4, 0xF001),
                                                 P("COM13", 0x10C4, 0xF001), P("COM9", 0x0699, 0x0401)])
    assert us.find_ports() == ["COM12", "COM13"]
    assert us.ports_info()[0][0] == "COM12"


def test_scope50_hardware_profile():
    hw = scope_hw("usbscope50")
    assert hw.key == "usbscope50" and hw.channels == ("CH1",) and hw.record_lengths == (3000,)
    # the hardware ranges are +-0.3 / +-3 / +-30 V (vendor manual, and the vendor software's 0.3 * 10^g / 127 volts per code):
    # the application's range is the full screen height, peak to peak
    assert hw.ranges == (0.6, 6.0, 60.0) and hw.max_rate == 50e6 and hw.lowest_rate == 125.0
    assert not hw.has_roll and not hw.peak and "DC" in hw.couplings
    assert hw.multi_modes == ("comp_off", "comp_on")                           # no MULTI port: the "multi" setting is the reference (COMP) output
    assert SCOPE_MODELS["usbscope50"]["family"] == "usbscope50"


def test_arm_packet_is_the_vendor_one():
    # AcquisitionStart of the vendor DLL as the master channel with the trigger master bit (shadow 0xE0 = 0x80 + 0x40 + free run 0x20),
    # pre-trigger depth 0, post-trigger depth 0xBF6: captured from the library running on the real scope
    assert us.RUN_SHADOW == 0xE0
    assert us._arm_packet(0, us.RUN_SHADOW).hex(" ") == "20 e8 16 00 17 00 27 f6 28 0b 20 ec 20 ef 20 cf 20 ef"
    assert us._arm_packet(0, 0x20).hex(" ") == "20 28 16 00 17 00 27 f6 28 0b 20 2c 20 2f 20 0f 20 2f"
    assert us._arm_packet(0, 0x00).hex(" ") == "20 08 16 00 17 00 27 f6 28 0b 20 0c 20 0f 20 0f 20 0f"
    # the two depths always add up to 0xBF6 (3062): pre 0x123 -> post 0xAD3
    assert us._arm_packet(0x123, 0xE0).hex(" ") == "20 e8 16 23 17 01 27 d3 28 0a 20 ec 20 ef 20 cf 20 ef"


def test_ratio_codes_mirror_the_vendor_dll():
    # the table of SetDecimationRatio (disassembled; 100 -> 8, 200 -> 9, 400 -> 10, there is no ratio 60); at the bench a frame at ratio
    # 100 / 200 / 400 / 1000 took 6.4 / 12.8 / 26 / 63 ms, i.e. 3062 samples at 50 MSa/s / ratio, and the internal 1 kHz source measured 1000.0 Hz
    for ratio, code in ((1, 0), (2, 1), (4, 2), (10, 4), (20, 5), (40, 6), (100, 8), (200, 9), (400, 10), (1000, 12),
                        (2000, 13), (4000, 14), (10000, 16), (20000, 17), (40000, 18), (100000, 20), (200000, 21), (400000, 22)):
        assert us.UsbScope50Device._ratio_code(ratio) == code
        assert ratio in us.RATIO_CODES
    assert len(us.RATIO_CODES) == len(us.RATIO_OF_CODE) == 18
    with pytest.raises(StopIteration):
        us.UsbScope50Device._ratio_code(3)                                      # no 3: not in the vendor table
    with pytest.raises(StopIteration):
        us.UsbScope50Device._ratio_code(60)
    from app.devices.specs import _USBSCOPE50_RATES
    assert sorted(_USBSCOPE50_RATES) == sorted(50e6 / r for r in us.RATIO_CODES)  # the hardware profile offers exactly these rates


# ================================================================================================= open / close / identify
def test_open_identifies_the_controller():
    dev, scope, port = make_device()
    dev.open()
    assert dev.info["port"] == "COM7" and dev.info["controller"] == "0x22" and dev.info["warning"]
    dev.close()
    assert scope.regs[us.REG_RUN] == 0x00 and port.closed                       # close stops a pending run


def test_open_makes_the_unit_master_and_trigger_master_then_zeroes_the_trace():
    dev, scope, port = make_device()
    dev.open()
    # InitScope writes 0x80 (master channel), SetTrigMaster adds 0x40, SetNormTrig(0) adds the free-run bit 0x20: the library's shadow
    assert reg_writes(scope, us.REG_RUN)[:3] == [0x80, 0xC0, 0xE0] and dev._shadow == 0xE0
    assert scope.regs[us.REG_LED] == 0x20                                       # LED mode 1 as the vendor sets it, calibration source off
    # and the offset DAC was calibrated: the grounded trace sits on mid-scale, the byte is kept and in effect
    assert dev._dac_zero == scope.dac == DAC_ZERO
    assert dev.info["zero_dac"] == str(DAC_ZERO) and "calibration" not in dev.info
    # the trigger comparator's zero: the byte where the grounded trace flips "less than"
    assert dev._trig_off == TRIG_ZERO_TRUE and dev.info["trigger_offset"] == "145"
    dev.close()


def test_open_switches_a_left_over_calibration_source_off():
    scope = FakeScope50()
    scope.regs[us.REG_LED] = 0xA3                                               # bit 7 = the internal 1 kHz source, another program left it on
    dev, _, _ = make_device(scope=scope)
    dev.open()
    assert scope.regs[us.REG_LED] == 0x23                                       # source off, LED mode 1, the other bits untouched
    dev.close()


def test_an_acquisition_needs_the_master_bits_to_finish():
    """The bug of the first driver: shadow 0x20 (no 0x80 / 0x40) arms fine but the scope never finishes, the run bit stays set and the
    sample memory is never refreshed. The vendor library's own flow does the same on the real unit until InitScope + SetTrigMaster ran."""
    dev, scope, port = make_device(settings=settings_for())
    dev.open()
    dev.apply(dev.settings)
    n = scope.refreshes
    dev._shadow = 0x20
    assert dev.acquire(0.05) is None and scope.refreshes == n                   # armed, never completes
    dev._end_acquisition()
    dev._shadow = us.RUN_SHADOW
    assert dev.acquire(1.0) is not None and scope.refreshes == n + 1
    dev.close()


def test_open_survives_a_unit_that_never_finishes_an_acquisition(monkeypatch):
    monkeypatch.setattr(us, "CAL_TIMEOUT_S", 0.03)
    dev, scope, port = make_device(scope=FakeScope50(busy_polls=10 ** 9))
    dev.open()
    assert dev.info["calibration"].startswith("failed:") and dev._link is not None   # connected, just not zeroed
    dev.close()


def test_open_rejects_silence_with_a_hint(monkeypatch):
    dev, scope, port = make_device(port="COM9")
    fake = lambda **k: SilentPort(None, **k)                                    # writes go nowhere: no replies
    monkeypatch.setattr(us.UsbScope50Link, "open", lambda self: setattr(self, "s", fake(port=self.port, baudrate=self.baud)))
    with pytest.raises(DeviceOpenError, match="does not answer like a USBscope50") as e:
        dev.open()
    assert "CP210x" in (e.value.hint or "")


def test_open_rejects_a_wrong_device():
    scope = FakeScope50()
    scope.regs[0x0E] = 0x00                                                     # no controller revision
    dev, _, _ = make_device(scope=scope, port="COM7")
    with pytest.raises(DeviceOpenError, match="is not a USBscope50"):
        dev.open()
    assert dev._link is None


def test_open_without_any_port_finds_none(monkeypatch):
    monkeypatch.setattr(us, "comports", lambda: [])
    dev, _, _ = make_device(port="")
    with pytest.raises(DeviceOpenError, match="No USBscope50"):
        dev.open()


# ================================================================================================= settings
def test_apply_sets_the_front_end_and_the_clock(opened):
    dev, scope, port = opened
    # vendor SetUpFrontEnd(mode 1, DC): the register is written 0x18 (mode bit + 0x10 + DC 0x08, low bits cleared), then 0x1A. Bit 3
    # is DC coupling: without it the input is AC coupled (3.4 Hz high-pass) and every DC level reads zero.
    assert scope.regs[us.REG_FRONT] == 0x1A
    assert reg_writes(scope, us.REG_FRONT)[-2:] == [0x18, 0x1A]
    assert scope.regs[us.REG_CLOCK] == 0x00                                     # 50 MSa/s = ratio 1 = code 0
    assert dev.sample_rate == RATE and dev._timebase_ratio == 1
    assert scope.dac == DAC_ZERO and reg_writes(scope, us.REG_DAC_DATA)[-3] == DAC_ZERO     # the calibrated zero is applied with it (the trigger byte follows)
    assert [e for e in scope.tx_log if e[0] == "r" and e[1] == us.REV_REGISTER] == [("r", us.REV_REGISTER)]  # no extra reads: the vendor has none


@pytest.mark.parametrize("range_v, first, final", [(0.6, 0x18, 0x19), (6.0, 0x18, 0x1A), (60.0, 0x18, 0x1C)])
def test_front_end_bytes_of_every_range_equal_the_vendors(range_v, first, final):
    dev, scope, port = make_device(settings=settings_for(channels={"CH1": {"probe": 1.0, "range_v": range_v, "offset": 0.5}}))
    dev.open()
    dev.apply(dev.settings)
    assert reg_writes(scope, us.REG_FRONT)[-2:] == [first, final]
    dev.close()


def test_front_end_waits_for_the_relays_only_when_it_changes(monkeypatch):
    dev, scope, port = make_device(settings=settings_for())
    dev.open()
    dev.apply(dev.settings)
    monkeypatch.setattr(us, "FRONT_SETTLE_S", 0.05)
    sleeps = []
    monkeypatch.setattr(us.time, "sleep", lambda s: sleeps.append(s))
    dev.apply(ScopeSettings.from_dict(settings_for(channels={"CH1": {"probe": 1.0, "range_v": 60.0, "offset": 0.5}})).normalised())
    assert sleeps.count(0.05) == 1                                              # the range changed: the relays need their time
    sleeps.clear()
    dev.apply(dev.settings)                                                     # the same settings again: nothing moved
    assert 0.05 not in sleeps
    dev.close()


def test_apply_snaps_the_rate_onto_the_decimation_ladder(opened):
    dev, scope, port = opened
    s = ScopeSettings.from_dict(settings_for(timebase_s=6.0))                   # 500 Sa/s requested
    dev.apply(s.normalised())
    assert dev.sample_rate == 500.0 and dev._timebase_ratio == 100000           # ratio code 20
    assert scope.regs[us.REG_CLOCK] == (20 << 2) & 0xFF


def test_apply_rejects_ch1_disabled():
    """The hardware profile normalises CH2 away, so the reachable error is 'CH1 disabled'."""
    dev, scope, port = make_device()
    dev.open()
    bad = settings_for(channels={"CH1": {"enabled": False}})
    with pytest.raises(DeviceProtocolError, match="exactly CH1"):
        dev.apply(ScopeSettings.from_dict(bad).normalised())
    dev.close()


# ================================================================================================= acquisition
def test_acquire_delivers_one_channel_of_volts(opened):
    dev, scope, port = opened
    dev.force()                                                                 # a free-running frame: the data are the timeline as it is
    frame = dev.acquire(1.0)
    assert frame.seq == 1 and not frame.triggered and frame.trigger_index == 0
    y = frame.channels["CH1"]
    assert len(y) == 3000 and frame.sample_rate == RATE
    codes = scope.timeline[:3000].astype(np.float32)
    # the vendor software shows (code - 128) * 0.3 * 10^gain / 127 volts: +-127 codes are +-3 V on the middle range (gain 1)
    assert np.allclose(y, (codes - 128.0) * 0.3 * 10 / 127.0, atol=1e-5)
    assert abs(float(np.max(y))) < 6.0 / 2 * 1.05                               # a 100-code sine stays on screen
    full = (255 - 128) * 0.3 * 10 / 127.0
    assert full == pytest.approx(3.0)                                           # the top code is the +3 V end of the 3 V range


def test_acquire_reads_the_ring_from_the_halt_pointer_in_time_order(opened):
    dev, scope, port = opened
    dev.force()
    frame = dev.acquire(1.0)
    codes = np.rint(frame.channels["CH1"] / (0.3 * 10 / 127.0) + 128.0).astype(np.uint8)
    assert np.array_equal(codes, scope.timeline[:3000])                         # oldest sample first, no seam inside the frame
    log = scope.tx_log
    start = max(i for i, e in enumerate(log) if e == ("w", 0x0F, 0x00))
    # what the vendor GetBufferBlocks does: burst length 512, halt pointer, read pointer = halt + 1, six bursts of reg 0x0B
    assert log[start:start + 5] == [("w", 0x0F, 0x00), ("r", 0x14), ("r", 0x15), ("w", 5, (HALT + 1) & 0xFF), ("w", 6, (HALT + 1) >> 8)]
    assert [e for e in log[start + 5:] if e[0] == "b"] == [("b", 0x0B, 512)] * 6
    assert not port.rx_buf                                                      # every byte the scope sent was consumed


def test_acquire_waits_for_the_run_bit_to_drop():
    dev, scope, port = make_device(scope=FakeScope50(busy_polls=5), settings=settings_for())
    dev.open()
    dev.apply(dev.settings)
    frame = dev.acquire(2.0)
    assert frame is not None and frame.triggered
    log = scope.tx_log
    arm = max(i for i, e in enumerate(log) if e == ("w", 0x00, 0xFF))           # the last run-register write of the (triggered) arm packet
    first_burst = next(i for i, e in enumerate(log) if i > arm and e[0] == "b")
    polls = [e for e in log[arm:first_burst] if e == ("r", 0x00)]
    assert len(polls) == 6                                                      # five busy answers, then the run bit was clear
    assert ("w", 0x00, 0xF0) in log[arm:first_burst]                            # AcquisitionEnd before the buffer is read
    dev.close()


def test_acquire_returns_none_while_the_acquisition_runs_and_does_not_rearm():
    scope = FakeScope50()
    dev, _, port = make_device(scope=scope, settings=settings_for())
    dev.open()
    dev.apply(dev.settings)
    scope.busy_polls = 10 ** 9                                                  # a slow timebase: still running
    n = len(port.writes)
    assert dev.acquire(0.02) is None and dev.acquire(0.02) is None
    arms = [w for w in port.writes[n:] if w == us._arm_packet(dev._pre, 0xF0)]
    assert len(arms) == 1                                                       # waiting is polling, not re-arming
    scope.busy_polls, scope._polls_left = 0, 0
    assert dev.acquire(1.0) is not None
    dev.close()


def test_apply_after_a_frame_is_not_poisoned_by_stale_bytes(opened):
    """A frame must leave no unread bytes behind: the next register read-modify-write would take a sample for the register."""
    dev, scope, port = opened
    dev.acquire(1.0)
    assert not port.rx_buf
    dev.apply(ScopeSettings.from_dict(settings_for(channels={"CH1": {"probe": 1.0, "range_v": 60.0, "offset": 0.5}},
                                                   timebase_s=6.0)).normalised())
    assert scope.regs[us.REG_FRONT] == 0x1C                                     # (1 << 2) | 0x10 | 0x08, the +-30 V range
    assert scope.regs[us.REG_CLOCK] == (20 << 2)                                # ratio 100000 = code 20, base clock bits kept at 0


def test_acquire_ignores_a_stale_trigger_pointer():
    scope = FakeScope50()
    scope.regs[0x18], scope.regs[0x19] = 0x34, 0x12                             # a pointer of 0x1234
    dev, _, _ = make_device(scope=scope, settings=settings_for())
    dev.open()
    dev.apply(dev.settings)
    dev.force()
    frame = dev.acquire(1.0)
    assert frame.trigger_index == 0 and not frame.triggered                     # untriggered frames stay at 0
    dev.close()


def test_force_rearms():
    dev, scope, port = make_device(settings=settings_for())
    dev.open()
    dev.apply(dev.settings)
    n = len(port.writes)
    dev.force()
    assert us._arm_packet(0, us.RUN_SHADOW) in port.writes[n:]
    dev.close()


# ================================================================================================= trigger
def trig_settings(**trig) -> dict:
    t = {"source": "CH1", "mode": "edge", "condition": "rise", "level": 1.0, "position": 0.5, "sweep": "auto"}
    t.update(trig)
    return settings_for(trigger=t)


def triggered_device(**trig):
    dev, scope, port = make_device(settings=trig_settings(**trig))
    dev.open()
    dev.apply(dev.settings)
    return dev, scope, port


def test_trigger_byte_follows_the_measured_scale():
    dev, scope, port = make_device()
    assert dev._trigger_byte(0.0, 1.0, 0) == dev._trigger_byte(0.0, 1.0, 2) == 145          # uncalibrated: the tested unit's byte of 0 V
    dev._trig_off = 140.0
    assert dev._trigger_byte(0.0, 1.0, 1) == 140                                # the same byte of 0 V on every range
    assert dev._trigger_byte(0.15, 1.0, 0) == round(140 + 63.5 / 1.6)           # half way up the 0.3 V range: 63.5 codes, 1.6 codes a byte
    assert dev._trigger_byte(1.0, 1.0, 1) == round(140 + 127 / 3 / 1.6)
    assert dev._trigger_byte(3.0, 1.0, 1) == dev._trigger_byte(30.0, 10.0, 1) == round(140 + 127 / 1.6)   # the probe ratio divides the level
    assert dev._trigger_byte(99.0, 1.0, 1) == dev._trigger_byte(3.0, 1.0, 1)    # beyond the range: the end of the range
    assert dev._trigger_byte(-3.0, 1.0, 1) == round(140 - 127 / 1.6)
    assert 0 <= dev._trigger_byte(-1e9, 1.0, 2) <= dev._trigger_byte(1e9, 1.0, 2) <= 255


def test_trigger_registers_follow_the_settings():
    dev, scope, port = triggered_device(condition="fall", level=1.0, position=0.25)
    assert scope.regs[us.REG_TRIG_TYPE] & 3 == 2                                # falling edge
    assert scope.trig_byte == dev._trigger_byte(1.0, 1.0, 1) == round(145 + 127 / 3 / 1.6)
    assert reg_writes(scope, us.REG_DAC_SEL)[-1] == 2 and reg_writes(scope, us.REG_DAC_DATA)[-1] == scope.trig_byte
    assert reg_writes(scope, us.REG_DAC_DATA)[-2] == 0                          # the threshold is always approached from below (the DAC has a hysteresis)
    assert dev._pre == 750
    dev.apply(ScopeSettings.from_dict(trig_settings(condition="rise")).normalised())
    assert scope.regs[us.REG_TRIG_TYPE] & 3 == 3                                # rising edge; the other bits of reg 1 are not touched
    dev.close()


@pytest.mark.parametrize("condition", ["rise", "fall"])
def test_a_triggered_frame_is_locked_to_the_edge(condition):
    dev, scope, port = triggered_device(condition=condition, level=1.0)
    for _ in range(3):
        frame = dev.acquire(1.0)
        assert frame.triggered and frame.trigger_index == 1498                  # position 0.5: pre-trigger depth 1500, index 1500 - 2
        y, ti = frame.channels["CH1"], frame.trigger_index
        assert abs(float(y[ti]) - 1.0) < 0.06                                   # the first sample past the level
        assert (y[ti - 1] < y[ti]) if condition == "rise" else (y[ti - 1] > y[ti])
        assert (y[ti - 1] < 1.0 <= y[ti] + 0.03) if condition == "rise" else (y[ti - 1] > 1.0 >= y[ti] - 0.03)
    assert not port.rx_buf
    dev.close()


@pytest.mark.parametrize("position, index", [(0.0, 14), (0.2, 598), (0.8, 2398), (1.0, 2998)])
def test_the_trigger_position_sets_the_pre_trigger_depth(position, index):
    dev, scope, port = triggered_device(position=position)
    frame = dev.acquire(1.0)
    assert frame.triggered and frame.trigger_index == index                     # the depth is clamped to 16 .. 3000 samples
    assert us._arm_packet(max(16, round(position * 3000)), 0xF0) in port.writes
    # the frame's own clock: the newest sample of the ring was written when the run bit dropped, the trigger sample (3071 - ti) samples earlier
    assert frame.t_ns == pytest.approx(dev._t_done - (3071 - index) * 1e9 / frame.sample_rate, abs=1)
    dev.close()


def test_the_auto_sweep_free_runs_when_no_trigger_comes():
    dev, scope, port = triggered_device(level=2.9)                              # above the top of the sine: no rising edge ever crosses it
    dev._auto_wait_s = 0.02
    n = len(port.writes)
    frame = dev.acquire(2.0)
    assert not frame.triggered and frame.trigger_index == 0
    assert np.array_equal(np.rint(frame.channels["CH1"] / (6.0 / 254) + 128).astype(np.uint8), scope.timeline[:3000])
    sent = port.writes[n:]
    assert us._arm_packet(dev._pre, 0xF0) in sent and us._arm_packet(0, 0xE0) in sent    # a triggered arm, then the free-running one
    assert sent.index(us._arm_packet(dev._pre, 0xF0)) < sent.index(us._arm_packet(0, 0xE0))
    dev.close()


def test_the_normal_sweep_waits_for_a_trigger():
    dev, scope, port = triggered_device(level=2.9, sweep="normal")
    n = len(port.writes)
    assert dev.acquire(0.05) is None and dev.acquire(0.05) is None
    assert len([w for w in port.writes[n:] if w == us._arm_packet(dev._pre, 0xF0)]) == 1    # waiting is polling, not re-arming
    assert us._arm_packet(0, 0xE0) not in port.writes[n:]                       # and it never free-runs
    dev.force()                                                                 # a forced trigger gives an untriggered frame
    frame = dev.acquire(1.0)
    assert frame is not None and not frame.triggered
    dev.close()


def test_the_trigger_comes_back_after_a_forced_frame():
    dev, scope, port = triggered_device()
    dev.force()
    assert not dev.acquire(1.0).triggered
    assert dev.acquire(1.0).triggered                                           # the next arm is a triggered one again
    dev.close()


def test_the_first_arm_after_new_settings_waits_for_the_analog_parts(monkeypatch):
    monkeypatch.setattr(us, "APPLY_SETTLE_S", 0.3)
    dev, scope, port = make_device(settings=trig_settings())
    dev.open()
    dev.apply(dev.settings)
    slept, now = [], [us.time.monotonic()]                                      # a clock that only moves when the driver sleeps
    monkeypatch.setattr(us.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(us.time, "sleep", lambda s: (slept.append(s), now.__setitem__(0, now[0] + s)))
    dev.acquire(1.0)
    assert slept and 0.29 < slept[0] <= 0.3                                     # the arm sleeps out the rest of the settle time
    slept.clear()
    dev.acquire(1.0)
    assert all(x < 0.01 for x in slept)                                         # later arms do not wait any more (only the poll pauses)
    dev.close()


# ================================================================================================= other device actions
def test_autoset_picks_the_range_from_the_frame(opened):
    dev, scope, port = opened
    scope.timeline = np.clip(np.round(128 + 60 * np.sin(2 * np.pi * np.arange(RING) / 300.0)), 0, 255).astype(np.uint8)
    new = dev.autoset()
    assert new.channels["CH1"].range_v == 6.0                                   # 120 codes peak to peak = 2.8 V on the 6 V screen
    assert new.trigger.level == pytest.approx(0.0, abs=0.4)                     # the sine is centred on 0 V


def test_not_implemented_actions_state_why(opened):
    dev, scope, port = opened
    with pytest.raises(DeviceProtocolError, match="flash"):
        dev.read_flash()
    with pytest.raises(DeviceProtocolError, match="comp_on or comp_off"):
        dev.set_multi("trigger_out")                                            # no MULTI port: only the reference output


def test_calibrate_walks_the_offset_dac_until_the_grounded_trace_is_on_mid_scale(opened):
    dev, scope, port = opened
    dev._dac_zero = None                                                        # a fresh unit: no DAC byte yet
    scope.dac = 0                                                               # and it powers up with the trace railed
    dev.calibrate()
    dev._trig_off = None
    dev.calibrate()
    assert dev._dac_zero == scope.dac == DAC_ZERO                               # the loop found the 0 V byte
    assert dev._trig_off == TRIG_ZERO_TRUE and scope.trig_byte == dev._trigger_byte(1.0, 1.0, 1)   # and the trigger comparator's zero
    assert dev.info["zero_dac"] == str(DAC_ZERO) and dev.info["zero_error"].startswith(("+0.", "-0."))
    assert not port.rx_buf                                                      # and left nothing unread behind
    assert scope.regs[us.REG_FRONT] == 0x1A                                     # the app's front end is back (the input was grounded meanwhile)


def test_calibrate_jumps_out_of_the_rails_and_keeps_the_best_byte(monkeypatch):
    """A search that starts railed (byte 0: trace on code 0) cannot read the slope: it jumps by 24 until the trace is in range."""
    monkeypatch.setattr(us, "DAC_START", 0)
    dev, scope, port = make_device(settings=settings_for())
    dev.open()
    assert dev._dac_zero == DAC_ZERO and scope.dac == DAC_ZERO
    dev.close()
    scope2 = FakeScope50()
    scope2.dac = 255                                                            # railed high instead: a frame full of code 255
    dev2, _, _ = make_device(scope=scope2, settings=settings_for())
    monkeypatch.setattr(us, "DAC_START", 255)
    dev2.open()
    assert dev2._dac_zero == DAC_ZERO
    dev2.close()


# ================================================================================================= reference (COMP) output
def test_the_reference_output_follows_the_multi_setting():
    scope = FakeScope50()
    scope.regs[us.REG_LED] = 0x03                                               # bits 0-1: not ours, they must survive
    dev, _, port = make_device(scope=scope, settings=settings_for())
    dev.open()
    assert scope.regs[us.REG_LED] == 0x23                                       # LED mode 1, the reference output off (the default)
    dev.apply(ScopeSettings.from_dict(settings_for(multi="comp_on")).normalised())
    assert scope.regs[us.REG_LED] == 0xA3                                       # bit 7 only
    dev.apply(ScopeSettings.from_dict(settings_for(multi="comp_on", timebase_s=6e-3)).normalised())
    assert scope.regs[us.REG_LED] == 0xA3                                       # applying other settings does not switch it off
    dev.apply(ScopeSettings.from_dict(settings_for(multi="comp_off")).normalised())
    assert scope.regs[us.REG_LED] == 0x23
    dev.close()


def test_the_reference_output_is_restored_on_connect_and_switched_by_set_multi():
    dev, scope, port = make_device(settings=settings_for(multi="comp_on"))
    dev.open()
    assert scope.regs[us.REG_LED] & 0x80                                        # the saved state comes back with the connection
    dev.set_multi("comp_off")
    assert not scope.regs[us.REG_LED] & 0x80 and scope.regs[us.REG_LED] & 0x60 == 0x20
    dev.set_multi("comp_on")
    assert scope.regs[us.REG_LED] & 0x80
    with pytest.raises(DeviceProtocolError, match="comp_on or comp_off"):
        dev.set_multi("out_high")
    dev.close()


def test_the_multi_setting_of_a_usbscope50_is_the_reference_output():
    assert ScopeSettings.from_dict({"model": "usbscope50"}).multi == "comp_off"                     # the default is a mode of this scope
    assert ScopeSettings.from_dict({"model": "usbscope50", "multi": "trigger_out"}).normalised().multi == "comp_off"
    s = ScopeSettings.from_dict(settings_for()).normalised()
    assert s.merge({"multi": "comp_on"}).multi == "comp_on"
    with pytest.raises(ValueError, match="multi"):
        s.merge({"multi": "out_high"})                                          # no MULTI port
    assert ScopeSettings.from_dict({"model": "vds1022"}).multi == "trigger_out"                    # the other scopes are not touched
    assert ScopeSettings.from_dict({"model": "hantek6022be"}).normalised().multi == "trigger_out"


# ================================================================================================= wiring
def test_make_scope_dispatches_the_usbscope50():
    spec = SourceSpec.new("scope", "USBscope50", model="usbscope50")
    dev = make_scope(spec, SessionClock())
    assert isinstance(dev, us.UsbScope50Device)
