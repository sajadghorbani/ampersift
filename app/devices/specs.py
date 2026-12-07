"""Serialisable configuration of acquisition sources."""
from __future__ import annotations

import dataclasses
import re
import math
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

KIND_PPK2 = "ppk2"
KIND_UART = "uart"
KIND_METER = "meter"                # OWON XDM1041 multimeter (SCPI over USB serial)
KIND_PSU = "psu"                    # OWON SPE6053 programmable power supply (SCPI over USB serial)
KIND_OTII = "otii"                  # Qoitech Otii Arc / Arc Pro (through the Otii desktop application)
KIND_ATT = "attenuator"             # Mini-Circuits RC4DAT four-channel programmable RF attenuator (Ethernet)
KIND_CHAMBER = "chamber"            # Vötsch VT 4002 climate chamber (ASCII protocol over RS-232)
KIND_SCOPE = "scope"                # oscilloscope (OWON VDS1022 / VDS1022I through the ``vds1022`` package; Hantek 6022BE / BL natively)
KIND_AWG = "funcgen"                # function / arbitrary waveform generator (UNI-T UTG932E): its settings are the "readings"
KIND_LUXPROBE = "luxprobe"          # LuxProbe: a camera that reads displays, lamps, dials ... and publishes what it reads as device properties
INSTRUMENT_KINDS = (KIND_METER, KIND_PSU, KIND_ATT, KIND_CHAMBER, KIND_AWG)
POWER_KINDS = (KIND_PPK2, KIND_OTII)  # sources whose data is a current sample train (a PowerStream)
SCOPE_KINDS = (KIND_SCOPE,)           # sources whose data is waveform frames (a ScopeStore)
VISION_KINDS = (KIND_LUXPROBE,)       # sources whose data is the values read from camera pictures (a SeriesStream of properties)
KIND_LABELS = {KIND_PPK2: "PPK2", KIND_UART: "UART", KIND_METER: "Multimeter", KIND_PSU: "Power supply", KIND_OTII: "Otii Arc",
               KIND_ATT: "RF attenuator", KIND_CHAMBER: "Climate chamber", KIND_SCOPE: "Oscilloscope", KIND_LUXPROBE: "LuxProbe",
               KIND_AWG: "Function generator"}

# models of the multimeter and power-supply kinds
METER_MODELS = {"xdm1041": "OWON XDM1041", "dmm6500": "Keithley DMM6500"}
PSU_MODELS = {                       # label, highest voltage (V), highest current (A), usual serial baud rate, has an output on / off switch
    "spe6053": {"label": "OWON SPE6053", "max_v": 60.0, "max_a": 5.0, "baud": 115200, "output_switch": True},
    "kd3005p": {"label": "Korad KD3005P", "max_v": 30.0, "max_a": 5.0, "baud": 9600, "output_switch": True},
    "etp1503a": {"label": "East Tester ETP1503A", "max_v": 15.0, "max_a": 3.0, "baud": 9600, "output_switch": False},
    "etp1506a": {"label": "East Tester ETP1506A", "max_v": 15.0, "max_a": 6.0, "baud": 9600, "output_switch": False},
    "etp3003a": {"label": "East Tester ETP3003A", "max_v": 30.0, "max_a": 3.0, "baud": 9600, "output_switch": False},
    "etp3005a": {"label": "East Tester ETP3005A", "max_v": 30.0, "max_a": 5.0, "baud": 9600, "output_switch": False},
    "etp3010a": {"label": "East Tester ETP3010A", "max_v": 30.0, "max_a": 10.0, "baud": 9600, "output_switch": False},
    "etp6003a": {"label": "East Tester ETP6003A", "max_v": 60.0, "max_a": 3.0, "baud": 9600, "output_switch": False},
    "etp6005a": {"label": "East Tester ETP6005A", "max_v": 60.0, "max_a": 5.0, "baud": 9600, "output_switch": False},
}
NO_OUTPUT_SWITCH = ("The ETP supplies have no output switch: the output is on while the supply is powered. "
                    "Use its power button.")
CHAMBER_MODELS = {                   # label, default temperature limits (°C), usual serial baud rate
    "vt4002": {"label": "Vötsch VT 4002", "min_c": -40.0, "max_c": 180.0, "baud": 9600},
}

# function generators: UNI-T UTG900E series (SCPI over USB / LAN / VISA; the command set is the one of the "UTG Series Programmable Signal Source" manual)
AWG_WAVES = (("SINe", "Sine"), ("SQUare", "Square"), ("PULSe", "Pulse"), ("RAMP", "Ramp"), ("ARB", "Arbitrary"), ("NOISe", "Noise"), ("DC", "DC"))
AWG_MODULATIONS = (("CONTINUE", "Continuous"), ("AM", "AM"), ("FM", "FM"), ("PM", "PM"), ("FSK", "FSK"), ("Line", "Linear sweep"),
                   ("Log", "Log sweep"))
AWG_MOD_WAVES = (("SINe", "Sine"), ("SQUare", "Square"), ("UPRamp", "Up ramp"), ("DNRamp", "Down ramp"), ("ARB", "Arbitrary"), ("NOISe", "Noise"))
AWG_UNITS = (("VPP", "Vpp"), ("VRMS", "Vrms"), ("DBM", "dBm"))
AWG_MODELS = {                       # label, channels, highest frequency per waveform (Hz; the datasheet's: the instrument has the last word), highest amplitude (Vpp)
    "utg932e": {"label": "UNI-T UTG932E", "channels": 2, "max_vpp": 20.0, "baud": 115200,
                "max_hz": {"SINe": 30e6, "SQUare": 15e6, "PULSe": 15e6, "RAMP": 400e3, "ARB": 6e6, "NOISe": 30e6, "DC": 0.0}},
}

# reference palette: PPK2 devices green / blue / orange ..., UARTs purple / cyan ...
PPK_COLORS = ["#35d07f", "#3b8bff", "#f5a524", "#22d3ee", "#ff6fb5", "#ffd23f", "#7ee0c3", "#a66cff"]
UART_COLORS = ["#a66cff", "#22d3ee", "#ff6fb5", "#ffd23f", "#7ee0c3", "#f5a524", "#3b8bff", "#35d07f"]
INSTRUMENT_COLORS = ["#ffd23f", "#ff6fb5", "#7ee0c3", "#f5a524", "#22d3ee", "#a66cff", "#3b8bff", "#35d07f"]
PALETTE = PPK_COLORS


def next_color(kind: str, used) -> str:
    pal = UART_COLORS if kind == KIND_UART else INSTRUMENT_COLORS if kind in INSTRUMENT_KINDS + SCOPE_KINDS + VISION_KINDS else PPK_COLORS
    used = set(used)
    for c in pal:
        if c not in used:
            return c
    return pal[len(used) % len(pal)]

PPK2_SAMPLE_RATE_HZ = 100_000.0     # fixed by the PPK2 hardware/firmware
OTII_ARC_SAMPLE_RATE_HZ = 4000.0    # the Arc's ``mc`` stream: 4 samples per 1000 Hz ``d:`` line (direct serial path)


def _from_dict(cls, d: Optional[Dict[str, Any]]):
    names = {f.name for f in dataclasses.fields(cls)}
    return cls(**{k: v for k, v in (d or {}).items() if k in names})


@dataclass
class Ppk2Params:
    port: str = ""
    mode: str = "ampere"              # "ampere" (external supply) | "source" (PPK2 powers the DUT)
    source_mv: int = 3300             # source mode: DUT supply voltage, 800..5000 mV
    reference_mv: int = 3300          # ampere mode: value handed to the library for calibration
    energy_voltage_mv: Optional[float] = None   # ampere mode: user-assumed supply voltage for energy
    spike_filter: bool = True         # PPK2 library's range-switch spike filter
    dut_power_on_start: bool = True   # source mode: switch DUT supply on when connecting
    dut_power_on_stop: str = "off"    # "off" | "keep" when disconnecting
    decoder: str = "numpy"            # "numpy" (fast, verified vs library) | "stock" (library per-sample)
    isolate_reader: bool = True       # read the serial port in a separate process (immune to UI load / the GIL)
    stall_timeout_s: float = 3.0

    @classmethod
    def from_dict(cls, d): return _from_dict(cls, d)

    def to_dict(self): return dataclasses.asdict(self)

    def energy_basis(self):
        """(voltage_mv, basis) used for energy figures, or (None, None) if unknown."""
        if self.mode == "source":
            return float(self.source_mv), "set"
        if self.energy_voltage_mv:
            return float(self.energy_voltage_mv), "assumed"
        return None, None


@dataclass
class UartParams:
    port: str = ""
    baudrate: int = 115200
    bytesize: int = 8
    parity: str = "N"                 # N E O M S
    stopbits: float = 1.0
    xonxoff: bool = False
    rtscts: bool = False
    dsrdtr: bool = False
    encoding: str = "utf-8"
    eol: str = "auto"                 # "auto" (\r\n, \n or \r) | "lf" | "crlf" | "cr"
    partial_flush_ms: int = 250       # emit an unterminated line after this idle time (prompts)
    max_line_bytes: int = 4096
    strip_ansi: bool = True           # remove ANSI colour escapes (common in RTOS log output)
    stall_timeout_s: float = 0.0      # 0 = a quiet UART is normal; >0 flags a stall

    @classmethod
    def from_dict(cls, d): return _from_dict(cls, d)

    def to_dict(self): return dataclasses.asdict(self)

    @property
    def bits_per_char(self) -> float:
        return 1 + self.bytesize + (0 if self.parity == "N" else 1) + self.stopbits


@dataclass
class OtiiParams:
    """Qoitech Otii Arc / Arc Pro.

    ``connection`` selects how the device is driven: ``app`` goes through the Otii desktop application's TCP server (needs an
    Automation Toolbox licence), while ``arc`` / ``core`` talk to the hardware directly - ``arc`` on the Arc's own USB serial
    port (Otii 2 generation firmware) and ``core`` through Qoitech's headless ``otii_core.exe`` (Otii 3 generation, the Arc /
    Ace USB packet transport).  ``auto`` prefers the serial port when one is present and otherwise uses the core."""
    connection: str = "app"           # "app" (through the Otii application) | "auto" | "arc" (direct USB serial) | "core" (otii_core.exe)
    host: str = "127.0.0.1"
    port: int = 1905
    device: str = ""                  # part of the Arc's name when several are connected; empty = the first Arc
    serial_port: str = ""             # native Arc path: the Arc's COM port; empty = find the first Arc automatically
    core_exe: str = ""                # native core path: path to otii_core.exe; empty = the environment / the usual install location
    project_dir: str = ""             # native core path: Otii 3 project folder; empty = a fresh temporary folder per connect
    main_voltage_v: float = 3.3       # output voltage, 0.5-5 V (the supply of the unit limits what is reachable)
    max_current_a: float = 0.5
    samplerate: int = 4000            # main-current samples per second the Arc records
    range_mode: str = "auto"          # "auto" (Otii "low": automatic ranging) | "high" (forced high range)
    power_on_start: bool = False      # switch the output on when connecting (default: never; the user does it)
    power_off_on_stop: bool = False   # switch the output off when disconnecting (default: leave it as it is)
    stall_timeout_s: float = 0.0      # 0 = a silent Arc (output off) is normal
    uart_log: bool = False            # capture the Arc's UART log (the target's serial output) into the UART Logs panel
    uart_baudrate: int = 115200       # baud rate of that UART capture (the Arc's own default is 230400)
    uart_eol: str = "auto"            # "auto" (\r\n, \n or \r) | "lf" | "crlf" | "cr" - only used by the Otii 2 serial path
    uart_encoding: str = "utf-8"
    uart_strip_ansi: bool = True

    @classmethod
    def from_dict(cls, d): return _from_dict(cls, d)

    def to_dict(self): return dataclasses.asdict(self)


@dataclass
class MeterParams:
    """A multimeter: OWON XDM1041 (SCPI over its USB serial port) or Keithley DMM6500 (SCPI over LAN or VISA/USB)."""
    model: str = "xdm1041"            # "xdm1041" | "dmm6500"
    port: str = ""
    baudrate: int = 115200
    connection: str = "serial"        # "serial" | "tcp" (raw socket SCPI, DMM6500 port 5025) | "visa" (pyvisa resource string)
    host: str = ""
    tcp_port: int = 5025
    visa_resource: str = ""
    function: str = "VOLT:DC"         # VOLT:DC VOLT:AC CURR:DC CURR:AC RES FRES FREQ PER CAP DIOD CONT TEMP
    range: str = "AUTO"               # "AUTO" or the range value in the function's base unit (e.g. "5" for the 5 V range)
    speed: str = "M"                  # F fast, M middle, L slow
    poll_s: float = 0.0               # 0 = as fast as the meter answers
    stall_timeout_s: float = 5.0

    @classmethod
    def from_dict(cls, d): return _from_dict(cls, d)

    def to_dict(self): return dataclasses.asdict(self)


@dataclass
class PsuParams:
    """A programmable power supply on a serial port: OWON SPE6053 (0-60 V, 0-5 A), Korad KD3005P (0-30 V, 0-5 A) or one of the
    East Tester ETP3000A series (no output switch). Connecting only reads; the output is never switched by connecting."""
    model: str = "spe6053"            # a key of PSU_MODELS
    port: str = ""
    baudrate: int = 115200
    poll_s: float = 0.3               # the supply refreshes its measurement about every 0.3 s
    stall_timeout_s: float = 5.0

    @classmethod
    def from_dict(cls, d): return _from_dict(cls, d)

    def to_dict(self): return dataclasses.asdict(self)

    def limits(self) -> tuple:
        """(highest voltage in V, highest current in A) of this model."""
        m = PSU_MODELS.get(self.model, PSU_MODELS["spe6053"])
        return m["max_v"], m["max_a"]

    def output_switch(self) -> bool:
        """Whether this model has an output on / off switch the application can operate (False: the output is on while it is powered)."""
        return bool(PSU_MODELS.get(self.model, PSU_MODELS["spe6053"]).get("output_switch", True))


@dataclass
class AttParams:
    """Mini-Circuits RC4DAT / RC8DAT programmable attenuator on the network (HTTP, default port 80). ``model`` (a key of ``ATT_MODELS``)
    says how many channels it has (the recorded channels depend on it) and, until the device is connected and reports its own model,
    its range and step."""
    model: str = "rc4dat-6g-60"
    host: str = ""
    http_port: int = 80
    poll_s: float = 1.0
    stall_timeout_s: float = 8.0

    @classmethod
    def from_dict(cls, d): return _from_dict(cls, d)

    def to_dict(self): return dataclasses.asdict(self)


@dataclass
class AwgParams:
    """A function generator (UNI-T UTG932E): over its USB port (a serial port, or VISA), the network (a raw socket) or VISA. Connecting
    only reads; an output is switched on only by an explicit user action. ``poll_s`` is how often the settings are read back."""
    model: str = "utg932e"
    connection: str = "serial"        # "serial" | "tcp" | "visa"
    port: str = ""
    baudrate: int = 115200
    host: str = ""
    tcp_port: int = 5025
    visa_resource: str = ""
    poll_s: float = 0.5
    stall_timeout_s: float = 10.0

    @classmethod
    def from_dict(cls, d): return _from_dict(cls, d)

    def to_dict(self): return dataclasses.asdict(self)


@dataclass
class ChamberParams:
    """A Vötsch climate chamber (VT 4002) on an RS-232 port. Connecting only reads; the chamber is started only by an explicit
    user action. ``min_c`` / ``max_c`` are the setpoints this application allows (the chamber has protection limits of its own)."""
    model: str = "vt4002"
    port: str = ""
    baudrate: int = 9600
    address: int = 0                  # chamber address 00-99 (set on the chamber's controller)
    poll_s: float = 2.0
    stall_timeout_s: float = 20.0
    min_c: float = -40.0
    max_c: float = 180.0

    @classmethod
    def from_dict(cls, d): return _from_dict(cls, d)

    def to_dict(self): return dataclasses.asdict(self)

    def limits(self) -> tuple:
        """(lowest, highest) setpoint in °C accepted by this application."""
        return float(self.min_c), float(self.max_c)

    @property
    def label(self) -> str:
        return CHAMBER_MODELS.get(self.model, CHAMBER_MODELS["vt4002"])["label"]


ATT_CHANNELS = 4                     # the channels of the commonest model (a model's own count is ``AttModel.channels``)
ATT_MAX_DB = 95.0
ATT_STEP_DB = 0.25


@dataclass(frozen=True)
class AttModel:
    """One model of the Mini-Circuits RC4DAT / RC8DAT family: multi-channel USB / Ethernet programmable attenuators controlled with the
    same SCPI commands (``:CHAN:<n>:SETATT:<dB>``, ``:ATT?``)."""
    key: str
    label: str
    channels: int
    max_db: float
    step_db: float = 0.25
    mhz: Tuple[float, float] = (1.0, 6000.0)
    coarse_above_db: float = 0.0         # above this the step is ``coarse_step_db`` (0: one step over the whole range)
    coarse_step_db: float = 0.0

    def snap(self, db: float) -> float:
        """``db`` limited to the range and rounded to the step of this model."""
        db = max(0.0, min(float(db), self.max_db))
        if self.coarse_above_db and db > self.coarse_above_db:
            return round(round(db / self.coarse_step_db) * self.coarse_step_db, 4)
        return round(round(db / self.step_db) * self.step_db, 4)

    @property
    def decimals(self) -> int:
        return 2 if min(self.step_db, self.coarse_step_db or self.step_db) < 0.1 else 2

    @property
    def spec_text(self) -> str:
        return f"{self.channels} ch · 0-{self.max_db:g} dB · {self.step_db:g} dB steps · {self.mhz[0]:g}-{self.mhz[1]:g} MHz"


ATT_MODELS = {
    "rc4dat-6g-30": AttModel("rc4dat-6g-30", "RC4DAT-6G-30", 4, 30.0, 0.25, (1, 6000)),
    "rc4dat-6g-60": AttModel("rc4dat-6g-60", "RC4DAT-6G-60", 4, 63.0, 0.25, (1, 6000)),
    "rc4dat-6g-95": AttModel("rc4dat-6g-95", "RC4DAT-6G-95", 4, 95.0, 0.25, (1, 6000)),
    "rc4dat-8g-95": AttModel("rc4dat-8g-95", "RC4DAT-8G-95", 4, 95.0, 0.25, (1, 8000)),
    "rc4dat-8g-120h": AttModel("rc4dat-8g-120h", "RC4DAT-8G-120H", 4, 120.0, 0.05, (200, 8000), 105.0, 0.1),
    "rc8dat-8g-95": AttModel("rc8dat-8g-95", "RC8DAT-8G-95", 8, 95.0, 0.25, (1, 8000)),
}


def att_model(name: str) -> AttModel:
    """The model for a key (``rc4dat-6g-60``) or the name a device reports (``MN=RC4DAT-6G-60`` / ``RC4DAT-6G-60``). A model of
    the family that is not in the table is read from its name (RC4DAT / RC8DAT = 4 / 8 channels, the number at the end = the
    range in dB, 0.25 dB steps); anything else falls back to the RC4DAT-6G-95 (the first model this application knew)."""
    key = str(name or "").strip().split("=", 1)[-1].strip().lower()
    if key in ATT_MODELS:
        return ATT_MODELS[key]
    m = re.match(r"^rc([48])dat-(\d+)g-(\d+)(h?)$", key)
    if m:
        top = float(m.group(3))
        step = 0.05 if m.group(4) else 0.25
        return AttModel(key, key.upper(), int(m.group(1)), 63.0 if top == 60 else top, step, (1.0, float(m.group(2)) * 1000))
    return ATT_MODELS["rc4dat-6g-95"]

PSU_MAX_V = 60.0
PSU_MAX_A = 5.0


# ================================================================================================= oscilloscope
SCOPE_MODELS = {                     # label, highest input voltage with a x1 probe (V), galvanically isolated inputs, hardware profile
    "vds1022": {"label": "OWON VDS1022", "max_input_v": 40.0, "isolated": False, "hw": "owon", "family": "owon"},
    "vds1022i": {"label": "OWON VDS1022I", "max_input_v": 400.0, "isolated": True, "hw": "owon", "family": "owon"},
    "hantek6022be": {"label": "Hantek 6022BE", "max_input_v": 35.0, "isolated": False, "hw": "hantek6022", "family": "hantek"},
    "hantek6022bl": {"label": "Hantek 6022BL", "max_input_v": 35.0, "isolated": False, "hw": "hantek6022", "family": "hantek"},
    "usbscope50": {"label": "Elan USBscope50", "max_input_v": 40.0, "isolated": True, "hw": "usbscope50", "family": "usbscope50"},
    "dpo4034": {"label": "Tektronix DPO4034", "max_input_v": 300.0, "isolated": False, "hw": "tek4000", "family": "visa"},
}
SCOPE_CHANNELS = ("CH1", "CH2")
SCOPE_TRIGGER_SOURCES = ("CH1", "CH2", "EXT")      # EXT = the MULTI port used as trigger input (TTL)
SCOPE_SAMPLES = 5000                 # samples per channel and frame
SCOPE_ADC_COUNTS = 250               # 8-bit ADC steps over the full screen height (-125 ... +125)
SCOPE_DIVS_X = 10                    # a frame is 10 time divisions
SCOPE_DIVS_Y = 10                    # ``range_v`` is 10 volt divisions (the ADC span)
SCOPE_BASE_RATE = 100e6              # sample rates are 100 MSa/s divided by an integer
SCOPE_MIN_RATE = 2.5
SCOPE_ROLL_RATE = 2500.0             # roll "auto": roll mode at this sample rate and below (frames of 2 s and longer)
SCOPE_VOLT_RANGES = (0.05, 0.1, 0.2, 0.5, 1.0, 2.0, 5.0, 10.0, 20.0, 50.0)   # full screen at the input (x1 probe), V
SCOPE_PROBES = (1.0, 10.0, 100.0)                    # offered in the UI
SCOPE_PROBES_ALL = (1.0, 10.0, 20.0, 50.0, 100.0, 500.0)
SCOPE_COUPLINGS = ("DC", "AC", "GND")
SCOPE_TRIGGER_MODES = ("edge", "slope", "pulse")
SCOPE_EDGES = ("rise", "fall")
SCOPE_COMPARES = (">", "=", "<")                     # pulse / slope width condition
SCOPE_SWEEPS = ("auto", "normal", "once")
SCOPE_ROLL_MODES = ("auto", "on", "off")
SCOPE_MULTI_MODES = ("trigger_out", "trigger_in", "out_low", "out_high", "comp_off", "comp_on")     # comp_*: the USBscope50's reference output
SCOPE_RUN_STATES = ("run", "stop", "single")
SCOPE_HOLDOFF_RANGE = (100e-9, 10.0)
SCOPE_WIDTH_RANGE = (30e-9, 10.0)
SCOPE_TIME_PER_DIV = tuple(float(f"{m}e{e}") for e in range(-6, 3) for m in (1, 2, 5)
                           if 5e-6 <= float(f"{m}e{e}") <= 200.0)        # 5 µs/div ... 200 s/div (1-2-5)


@dataclass(frozen=True)
class ScopeHardware:
    """What differs between oscilloscope families, as far as settings are concerned: which sample rates, full-screen ranges, couplings,
    trigger modes and MULTI-port modes exist. ``rates`` is the exact set of sample rates (None: ``base_rate`` divided by an integer, as
    the OWON does). ``ranges`` are the full-screen volts at the input with a x1 probe (the ADC span)."""
    key: str
    ranges: tuple
    rates: Optional[tuple] = None
    base_rate: float = 100e6
    min_rate: float = 2.5
    adc_counts: int = 250
    couplings: tuple = ("DC", "AC", "GND")
    trigger_modes: tuple = ("edge", "slope", "pulse")
    trigger_sources: tuple = ("CH1", "CH2", "EXT")
    multi_modes: tuple = ("trigger_out", "trigger_in", "out_low", "out_high")      # empty: the scope has no MULTI port
    peak: bool = True                                    # peak detect exists
    roll_rate: float = 2500.0
    holdoff_range: tuple = (100e-9, 10.0)
    width_range: tuple = (30e-9, 10.0)
    channels: tuple = ("CH1", "CH2")                     # analog input channels
    record_lengths: tuple = (SCOPE_SAMPLES,)             # points per channel and frame the scope can be set to (one: fixed)
    tpd_list: Optional[tuple] = None                     # explicit time-per-division steps (a scope whose timebase is not a rate divider)
    acq_modes: tuple = ("sample",)                       # acquisition modes: sample, peak, hires, average, envelope
    bandwidth_limits: tuple = ("full",)                  # per-channel bandwidth limits: full, 250m, 20m
    has_roll: bool = True                                # a roll mode the application delivers (continuous chunks)
    has_calibrate: bool = True                           # the zero calibration of the application's own driver exists
    has_flash: bool = True                               # a calibration flash / EEPROM backup exists
    has_autoset: bool = True
    measurements: tuple = ()                             # the scope's own measurement types (empty: none)

    @property
    def max_rate(self) -> float:
        return max(self.rates) if self.rates else self.base_rate

    @property
    def lowest_rate(self) -> float:
        return min(self.rates) if self.rates else self.min_rate

    def snap_rate(self, rate: float, samples: int = SCOPE_SAMPLES) -> float:
        """The sample rate the scope really uses for a requested one."""
        rate = max(float(rate), 1e-9)
        if self.tpd_list:
            return samples / (self.snap_timebase(samples / rate, samples))
        if self.rates:
            return min(self.rates, key=lambda r: abs(math.log(r / rate)))
        rate = min(max(rate, self.min_rate), self.base_rate)
        return self.base_rate / max(1, round(self.base_rate / rate))

    def ranges_for(self, probe: float) -> tuple:
        """The full-screen ranges (V at the probe tip) available with a probe ratio."""
        return tuple(round(r * float(probe), 6) for r in self.ranges)

    def snap_range(self, range_v: float, probe: float) -> float:
        """The smallest available range that shows ``range_v`` (the largest when none does)."""
        ranges = self.ranges_for(probe)
        for r in ranges:
            if r >= float(range_v) * (1 - 1e-6):
                return r
        return ranges[-1]

    def snap_timebase(self, timebase_s: float, samples: int = SCOPE_SAMPLES) -> float:
        """The frame duration (10 divisions) the scope really uses for a requested one."""
        if self.tpd_list:
            tpd = max(float(timebase_s), 1e-15) / SCOPE_DIVS_X
            return min(self.tpd_list, key=lambda t: abs(math.log(t / tpd))) * SCOPE_DIVS_X
        return samples / self.snap_rate(samples / max(float(timebase_s), 1e-12), samples)

    def time_per_div(self, samples: int = SCOPE_SAMPLES) -> tuple:
        """The time-per-division choices: 1-2-5 values for a scope with arbitrary sample rates, else the exact ones its rates give."""
        if self.tpd_list:
            return tuple(self.tpd_list)
        if self.rates:
            return tuple(sorted({round(samples / r / SCOPE_DIVS_X, 12) for r in self.rates}))
        return SCOPE_TIME_PER_DIV

    def max_frame_s_for(self, samples: int = SCOPE_SAMPLES) -> float:
        return max(self.tpd_list) * SCOPE_DIVS_X if self.tpd_list else samples / self.lowest_rate

    def min_frame_s_for(self, samples: int = SCOPE_SAMPLES) -> float:
        return min(self.tpd_list) * SCOPE_DIVS_X if self.tpd_list else samples / self.max_rate

    @property
    def max_frame_s(self) -> float:
        return self.max_frame_s_for()

    @property
    def min_frame_s(self) -> float:
        return self.min_frame_s_for()

    @property
    def has_multi(self) -> bool:
        return bool(self.multi_modes)


OWON_HW = ScopeHardware(key="owon", ranges=SCOPE_VOLT_RANGES)
#: Hantek 6022BE / 6022BL: two 8-bit channels over a Cypress FX2 (USB 2.0 streaming, no hardware trigger, no MULTI port, no peak
#: detect). The ADC span is chosen by a gain of x1, x2, x5 or x10 (+-5 V, +-2.5 V, +-1 V, +-0.5 V); the two smallest ranges are the +-0.5 V
#: span zoomed in software. Rates above 1 MSa/s are real ADC rates (16, 8, 4 MSa/s) or those divided by an integer; lower rates are
#: obtained by averaging (decimating) a continuous stream. DC coupling only (AC needs a hardware modification of the scope).
HANTEK_6022_HW = ScopeHardware(
    key="hantek6022", ranges=(0.2, 0.5, 1.0, 2.0, 5.0, 10.0),
    rates=(16e6, 8e6, 4e6, 2e6, 1e6, 500e3, 200e3, 100e3, 50e3, 20e3, 10e3, 5e3, 2e3, 1e3, 500.0, 200.0, 100.0, 50.0, 20.0, 10.0),
    adc_counts=255, couplings=("DC",), trigger_modes=("edge",), trigger_sources=("CH1", "CH2"), multi_modes=(), peak=False,
    holdoff_range=(1e-6, 10.0), width_range=(1e-6, 10.0))
#: Tektronix DPO4034 (MSO / DPO4000 series, 350 MHz, 4 channels, 2.5 GSa/s, record lengths 1 k ... 10 M) driven through VISA. The vertical
#: scale is 1 mV/div ... 10 V/div (a full screen of 10 divisions: 0.01 ... 100 V at the probe tip with a x1 probe), the horizontal one a
#: 1-2-4 series (with the 5s of 1-2-5 so that whichever the scope rounds to is a listed step) from 400 ps/div (the scope interpolates beyond its real-time rate), DC / AC / GND coupling, edge, rise/fall time ("slope")
#: and pulse width triggers, acquisition modes sample / peak detect / hi-res / average / envelope. No MULTI port.
_TEK_TPD = tuple(float(f"{m}e{e}") for e in range(-10, 3) for m in (1, 2, 4, 5) if 4e-10 <= float(f"{m}e{e}") <= 100.0)
TEK_DPO4000_HW = ScopeHardware(
    key="tek4000", channels=("CH1", "CH2", "CH3", "CH4"),
    ranges=tuple(round(10 * v, 6) for v in (1e-3, 2e-3, 5e-3, 1e-2, 2e-2, 5e-2, 0.1, 0.2, 0.5, 1.0, 2.0, 5.0, 10.0)),
    tpd_list=_TEK_TPD, base_rate=2.5e9, min_rate=0.1, adc_counts=256, couplings=("DC", "AC", "GND"),
    trigger_modes=("edge", "slope", "pulse"), trigger_sources=("CH1", "CH2", "CH3", "CH4"), multi_modes=(), peak=False, has_roll=False,
    roll_rate=0.0, holdoff_range=(20e-9, 8.0), width_range=(4e-9, 8.0),
    record_lengths=(1000, 10000, 100000, 1000000, 5000000, 10000000),
    acq_modes=("sample", "peak", "hires", "average", "envelope"), bandwidth_limits=("full", "250m", "20m"),
    has_calibrate=False, has_flash=False,
    measurements=("freq", "period", "pk2pk", "amplitude", "mean", "rms", "max", "min", "high", "low", "rise", "fall", "pwidth", "nwidth",
                  "pduty", "nduty", "povershoot", "novershoot", "cmean", "crms"))
#: Elan USBscope50 (docs/protocols/usbscope50.md): one 8-bit channel behind a CP210x VCP, driven natively at 921600 8N1. Real-time
#: rates from the vendor DLL's decimation-ratio codes (50 MSa/s .. 125 Sa/s), a fixed 3000-point record, full-screen ranges 0.6 / 6 / 60 V
#: (the hardware's +-0.3 / +-3 / +-30 V: the vendor software shows (code - 128) * 0.3 * 10^gain / 127 volts). 300 V CAT II isolated inputs. No MULTI port, no peak detect, no software roll and no
#: average / peak acquisition modes; DC coupling confirmed, AC/GND and the voltage calibration are still being reproduced from the
#: vendor DLL, so the first version delivers free-running untriggered frames and says so in the device info.
_USBSCOPE50_RATES = tuple(50e6 / r for r in (1, 2, 4, 10, 20, 40, 100, 200, 400, 1000, 2000, 4000, 10000, 20000, 40000,
                                             100000, 200000, 400000))
USBCSCOPE50_HW = ScopeHardware(
    key="usbscope50", ranges=(0.6, 6.0, 60.0), rates=_USBSCOPE50_RATES, adc_counts=255,
    couplings=("DC",), trigger_modes=("edge",), trigger_sources=("CH1",), multi_modes=("comp_off", "comp_on"), peak=False,
    holdoff_range=(1e-6, 10.0), width_range=(1e-6, 10.0), channels=("CH1",), record_lengths=(3000,),
    has_roll=False, roll_rate=0.0, has_calibrate=False, has_flash=False, has_autoset=True)
SCOPE_HARDWARE = {"owon": OWON_HW, "hantek6022": HANTEK_6022_HW, "tek4000": TEK_DPO4000_HW, "usbscope50": USBCSCOPE50_HW}


def scope_hw(model: str) -> ScopeHardware:
    """The hardware profile of a scope model (unknown models are treated as the OWON VDS1022)."""
    return SCOPE_HARDWARE[SCOPE_MODELS.get(model, SCOPE_MODELS["vds1022"])["hw"]]


def scope_rate(rate: float, hw: Optional[ScopeHardware] = None) -> float:
    """The sample rate the scope really uses for a requested one: for the OWON 100 MSa/s divided by the nearest integer,
    2.5 Sa/s ... 100 MSa/s; for a scope with a fixed set of rates the nearest of those."""
    return (hw or OWON_HW).snap_rate(rate)


def scope_ranges(probe: float, hw: Optional[ScopeHardware] = None) -> tuple:
    """The full-screen ranges (V at the probe tip) available with a probe ratio."""
    return (hw or OWON_HW).ranges_for(probe)


def snap_scope_range(range_v: float, probe: float, hw: Optional[ScopeHardware] = None) -> float:
    """The smallest available range that shows ``range_v`` (the largest when none does)."""
    return (hw or OWON_HW).snap_range(range_v, probe)


@dataclass
class ScopeChannel:
    enabled: bool = True
    coupling: str = "DC"              # "DC" | "AC" | "GND"
    probe: float = 10.0               # probe ratio (x1, x10, x100; x20, x50, x500 accepted)
    range_v: float = 10.0             # full screen (10 divisions = the ADC span) in volts at the probe tip
    offset: float = 0.5               # where 0 V sits on the screen height: 0 = bottom, 0.5 = centre, 1 = top
    invert: bool = False              # done in software on the acquired data (the trigger sees the input signal)
    label: str = ""
    bandwidth: str = "full"           # bandwidth limit: "full" | "250m" | "20m" (scopes that have them)

    @classmethod
    def from_dict(cls, d): return _from_dict(cls, d)

    def to_dict(self): return dataclasses.asdict(self)

    def ylim(self) -> tuple:
        """(lowest, highest) volt on the screen."""
        return -self.offset * self.range_v, (1.0 - self.offset) * self.range_v

    @property
    def volts_per_div(self) -> float:
        return self.range_v / SCOPE_DIVS_Y


@dataclass
class ScopeTrigger:
    source: str = "CH1"               # "CH1" | "CH2" | "EXT"
    mode: str = "edge"                # "edge" | "slope" | "pulse" (EXT: edge only)
    condition: str = "rise"           # "rise" | "fall": edge direction, pulse polarity (positive / negative pulse), slope direction
    compare: str = ">"                # pulse / slope: width ">" | "=" (within 5 %) | "<" than ``width_s``
    level: float = 1.5                # V at the probe tip; the high level of a slope
    level_low: float = 0.0            # slope only: the low level
    position: float = 0.5             # trigger point on the frame: 0 = left edge, 0.5 = centre, 1 = right edge
    width_s: float = 1e-3             # pulse width / slope time for pulse and slope triggers
    holdoff_s: float = 100e-9         # shortest time between two triggers
    sweep: str = "auto"               # "auto" (free-runs without trigger) | "normal" (waits) | "once" (one frame, then stop)

    @classmethod
    def from_dict(cls, d): return _from_dict(cls, d)

    def to_dict(self): return dataclasses.asdict(self)


def _default_scope_channels(names: tuple = ("CH1", "CH2")) -> Dict[str, ScopeChannel]:
    ranges = {"CH1": (10.0, 0.3), "CH2": (5.0, 0.5), "CH3": (5.0, 0.5), "CH4": (5.0, 0.5)}
    return {n: ScopeChannel(range_v=ranges.get(n, (5.0, 0.5))[0], offset=ranges.get(n, (5.0, 0.5))[1], enabled=n in ("CH1", "CH2"))
            for n in names}


def _deep_merge(base: dict, extra: dict) -> dict:
    out = dict(base)
    for k, v in (extra or {}).items():
        out[k] = _deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


@dataclass
class ScopeSettings:
    """What an oscilloscope acquires: channels, timebase, acquisition mode, trigger and the MULTI port. Saved in the source's
    spec (``ScopeParams.settings``) and applied on every connect. ``model`` names the scope the settings are for (its hardware
    profile decides which rates, ranges, couplings and trigger modes exist). ``merge`` returns a changed copy and refuses invalid
    values; ``normalised`` snaps values to what the hardware offers."""
    channels: Dict[str, ScopeChannel] = field(default_factory=_default_scope_channels)
    timebase_s: float = 5e-3          # frame duration (10 divisions); the sample rate is 5000 / timebase_s
    roll: str = "auto"                # "auto" | "on" | "off": roll mode = continuous data instead of triggered frames
    peak: bool = False                # peak detect: sample pairs are (min, max) of their interval
    trigger: ScopeTrigger = field(default_factory=ScopeTrigger)
    multi: str = "trigger_out"        # MULTI port: "trigger_out" | "trigger_in" (forced while the source is EXT) | "out_low" | "out_high"
    run_state: str = "run"            # "run" | "stop" | "single" (the last one used; see ScopeParams.run_on_connect)
    model: str = "vds1022"            # a key of SCOPE_MODELS
    record_length: int = SCOPE_SAMPLES    # points per channel and frame (a scope with a fixed length: SCOPE_SAMPLES); sample rate = this / timebase
    acq_mode: str = "sample"          # "sample" | "peak" | "hires" | "average" | "envelope" (scopes that have them)
    averages: int = 16                # number of acquisitions averaged in the "average" mode (2 ... 512, powers of two)

    @classmethod
    def from_dict(cls, d) -> "ScopeSettings":
        d = dict(d or {})
        model = d.get("model") if d.get("model") in SCOPE_MODELS else "vds1022"
        chans = _default_scope_channels(scope_hw(model).channels)
        given = d.get("channels")
        for name, cd in (given.items() if isinstance(given, dict) else ()):
            if name in chans and isinstance(cd, dict):
                chans[name] = ScopeChannel.from_dict(_deep_merge(chans[name].to_dict(), cd))
        s = _from_dict(cls, {k: v for k, v in d.items() if k not in ("channels", "trigger")})
        s.channels = chans
        hw = scope_hw(model)
        if int(s.record_length) not in hw.record_lengths:                 # (merge refuses a value the user asks for that is not offered)
            s.record_length = min(hw.record_lengths, key=lambda n: abs(math.log(n / max(float(s.record_length or 1), 1.0))))
        s.trigger = ScopeTrigger.from_dict(d.get("trigger") if isinstance(d.get("trigger"), dict) else None)
        if s.model not in SCOPE_MODELS:
            s.model = "vds1022"
        if "multi" not in d:                                             # (the default "trigger_out" is not a mode of every scope)
            s.multi = (hw.multi_modes or ("trigger_out",))[0]
        return s

    def to_dict(self) -> dict:
        return {"channels": {n: c.to_dict() for n, c in self.channels.items()}, "timebase_s": self.timebase_s, "roll": self.roll,
                "peak": self.peak, "trigger": self.trigger.to_dict(), "multi": self.multi, "run_state": self.run_state, "model": self.model,
                "record_length": self.record_length, "acq_mode": self.acq_mode, "averages": self.averages}

    @property
    def hw(self) -> ScopeHardware:
        return scope_hw(self.model)

    # ------------------------------------------------------------------ derived values
    @property
    def sample_rate(self) -> float:
        return self.hw.snap_rate(self.samples / self.timebase_s, self.samples)

    @property
    def samples(self) -> int:
        """Points per channel in a frame."""
        return int(self.record_length)

    @property
    def time_per_div(self) -> float:
        return self.timebase_s / SCOPE_DIVS_X

    @property
    def roll_active(self) -> bool:
        if not self.hw.has_roll:
            return False
        return self.roll == "on" or (self.roll == "auto" and self.sample_rate <= self.hw.roll_rate)

    def enabled(self) -> List[str]:
        return [n for n in self.hw.channels if n in self.channels and self.channels[n].enabled]

    def ylim(self, channel: str) -> tuple:
        return self.channels[channel].ylim()

    # ------------------------------------------------------------------ checking / changing
    def problems(self) -> List[str]:
        """What is wrong with these settings (empty = they can be applied)."""
        out: List[str] = []
        tr = self.trigger
        hw = self.hw
        for name, c in self.channels.items():
            if c.coupling not in hw.couplings:
                out.append(f"{name}: unknown coupling {c.coupling!r} (one of {', '.join(hw.couplings)})")
            if not float(c.probe) >= 1.0:
                out.append(f"{name}: probe ratio must be 1 or more")
            if not 0.0 <= float(c.offset) <= 1.0:
                out.append(f"{name}: offset must be between 0 and 1")
            if not float(c.range_v) > 0:
                out.append(f"{name}: range must be above 0 V")
            if c.bandwidth not in hw.bandwidth_limits:
                out.append(f"{name}: unknown bandwidth limit {c.bandwidth!r} (one of {', '.join(hw.bandwidth_limits)})")
        if not self.enabled():
            out.append("switch at least one channel on")
        lo, hi = hw.min_frame_s_for(self.samples), hw.max_frame_s_for(self.samples)
        if not lo * (1 - 1e-9) <= float(self.timebase_s) <= hi * (1 + 1e-9):
            out.append(f"the frame duration must be between {lo * 1e6:g} µs and {hi:g} s")
        if self.peak and not hw.peak:
            out.append("this scope has no peak detect")
        if int(self.record_length) not in hw.record_lengths:
            out.append(f"the record length must be one of {', '.join(str(n) for n in hw.record_lengths)}")
        if self.acq_mode not in hw.acq_modes:
            out.append(f"unknown acquisition mode {self.acq_mode!r} (one of {', '.join(hw.acq_modes)})")
        for key, value, allowed in (("roll", self.roll, SCOPE_ROLL_MODES), ("multi", self.multi, hw.multi_modes or ("trigger_out",)),
                                    ("run_state", self.run_state, SCOPE_RUN_STATES), ("trigger source", tr.source, hw.trigger_sources),
                                    ("trigger mode", tr.mode, hw.trigger_modes), ("trigger condition", tr.condition, SCOPE_EDGES),
                                    ("trigger compare", tr.compare, SCOPE_COMPARES), ("sweep", tr.sweep, SCOPE_SWEEPS)):
            if value not in allowed:
                out.append(f"unknown {key} {value!r} (one of {', '.join(allowed)})")
        if tr.source == "EXT" and tr.mode != "edge":
            out.append("the EXT input triggers on edges only")
        if tr.source == "EXT" and self.multi in ("out_low", "out_high"):
            out.append("the MULTI port is the trigger input while the trigger source is EXT")
        if tr.source in self.channels and not self.channels[tr.source].enabled:
            out.append(f"the trigger source {tr.source} is switched off")
        if not 0.0 <= float(tr.position) <= 1.0:
            out.append("the trigger position must be between 0 and 1")
        if float(tr.width_s) <= 0 or float(tr.holdoff_s) < 0:
            out.append("trigger width and holdoff must be positive")
        return out

    def merge(self, changes: Dict[str, Any]) -> "ScopeSettings":
        """A copy with ``changes`` (a partial dict like ``to_dict()``, e.g. ``{"channels": {"CH1": {"range_v": 5}}}``; also
        ``sample_rate`` (Sa/s) or ``time_per_div`` (s) instead of ``timebase_s``) applied and normalised. Raises ValueError with
        all problems when the result cannot be applied."""
        changes = dict(changes or {})
        changes.pop("model", None)                                    # a scope's model is not a setting
        hw = self.hw
        if "record_length" in changes and int(changes["record_length"]) not in hw.record_lengths:
            raise ValueError(f"the record length must be one of {', '.join(str(n) for n in hw.record_lengths)}")
        samples = int(changes.get("record_length", self.record_length))
        if "sample_rate" in changes:
            changes["timebase_s"] = hw.snap_timebase(samples / float(changes.pop("sample_rate")), samples)
        if "time_per_div" in changes:
            changes["timebase_s"] = float(changes.pop("time_per_div")) * SCOPE_DIVS_X
        unknown = set(changes) - {"channels", "timebase_s", "roll", "peak", "trigger", "multi", "run_state", "record_length", "acq_mode",
                                  "averages"}
        unknown |= {f"channels.{n}" for n in (changes.get("channels") or {}) if n not in hw.channels}
        if unknown:
            raise ValueError(f"unknown scope setting(s): {', '.join(sorted(unknown))}")
        try:
            new = ScopeSettings.from_dict(_deep_merge(self.to_dict(), changes))
            probs = new.problems()
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid scope setting: {exc}")
        if probs:
            raise ValueError("; ".join(probs))
        return new.normalised()

    def normalised(self) -> "ScopeSettings":
        """A copy snapped to the hardware: available probe ratios and ranges, the scope's sample rates, the trigger levels
        inside the source channel's screen, holdoff / width in the hardware's span; unknown choices fall back to defaults."""
        s = ScopeSettings.from_dict(self.to_dict())
        hw = s.hw
        for c in s.channels.values():
            c.enabled = bool(c.enabled)
            c.invert = bool(c.invert)
            c.coupling = c.coupling if c.coupling in hw.couplings else hw.couplings[0]
            c.probe = min(SCOPE_PROBES_ALL, key=lambda p: abs(p - float(c.probe or 1.0)))
            c.range_v = hw.snap_range(max(float(c.range_v), 1e-9), c.probe)
            c.offset = min(1.0, max(0.0, float(c.offset)))
            c.label = str(c.label or "")
            c.bandwidth = c.bandwidth if c.bandwidth in hw.bandwidth_limits else hw.bandwidth_limits[0]
        s.record_length = min(hw.record_lengths, key=lambda n: abs(math.log(n / max(float(s.record_length or 1), 1.0))))
        s.acq_mode = s.acq_mode if s.acq_mode in hw.acq_modes else hw.acq_modes[0]
        s.averages = min((2 ** k for k in range(1, 10)), key=lambda n: abs(n - int(s.averages or 16)))
        s.timebase_s = hw.snap_timebase(s.timebase_s, s.samples)
        s.roll = s.roll if s.roll in SCOPE_ROLL_MODES and hw.has_roll else ("auto" if hw.has_roll else "off")
        s.peak = bool(s.peak) and hw.peak
        s.multi = s.multi if s.multi in (hw.multi_modes or ("trigger_out",)) else (hw.multi_modes or ("trigger_out",))[0]
        s.run_state = s.run_state if s.run_state in SCOPE_RUN_STATES else "run"
        tr = s.trigger
        tr.source = tr.source if tr.source in hw.trigger_sources else "CH1"
        tr.mode = tr.mode if tr.mode in hw.trigger_modes else "edge"
        if tr.source == "EXT":
            tr.mode = "edge"
            s.multi = "trigger_in"
        elif s.multi == "trigger_in":
            s.multi = "trigger_out"
        tr.condition = tr.condition if tr.condition in SCOPE_EDGES else "rise"
        tr.compare = tr.compare if tr.compare in SCOPE_COMPARES else ">"
        tr.sweep = tr.sweep if tr.sweep in SCOPE_SWEEPS else "auto"
        tr.position = min(1.0, max(0.0, float(tr.position)))
        tr.width_s = min(hw.width_range[1], max(hw.width_range[0], float(tr.width_s)))
        tr.holdoff_s = min(hw.holdoff_range[1], max(hw.holdoff_range[0], float(tr.holdoff_s)))
        if tr.source in s.channels:
            lo, hi = s.channels[tr.source].ylim()
            margin = (hi - lo) * 10 / hw.adc_counts             # the hardware needs 10 ADC steps of hysteresis room
            tr.level = min(hi - margin, max(lo + margin, float(tr.level)))
            tr.level_low = min(hi - margin, max(lo + margin, float(tr.level_low)))
        return s


@dataclass
class ScopeParams:
    """An oscilloscope on USB. OWON VDS1022 / VDS1022I natively over USB (``link="native"``, ``devices/owon_native.py``) or through the
    ``vds1022`` Python package installed by the user (``link="package"``): the FPGA firmware is uploaded at every power-up from
    ``firmware`` (a file or a folder; empty = the firmware bundled with the application). Hantek 6022BE / 6022BL natively (``devices/hantek6022.py``, no package): ``firmware`` is the Cypress FX2 firmware file
    (Intel HEX or raw .fw) or a folder to search for it, ``firmware_flavour`` says which firmware family it is (its sample-rate
    codes differ). Tektronix DPO4034 through PyVISA (``devices/tek_dpo4000.py``): ``resource`` is the VISA resource string (empty = the first
    Tektronix DPO4000 found by ``ResourceManager.list_resources()``), ``timeout_s`` the I/O timeout. ``settings`` is a
    ``ScopeSettings.to_dict()``."""
    model: str = "vds1022"            # a key of SCOPE_MODELS: "vds1022" | "vds1022i" | "hantek6022be" | "hantek6022bl"
    firmware: str = ""                # empty = the firmware bundled in app/assets/firmware
    link: str = "native"              # OWON: "native" (own USB driver) | "package" (the vds1022 Python package); Hantek is always native
    resource: str = ""                # VISA scopes (Tektronix): the resource string (USB0::0x0699::...::INSTR, TCPIP0::host::INSTR); "" = detect
    timeout_s: float = 10.0           # VISA scopes: I/O timeout (waveform transfers need 10 s or more)
    firmware_flavour: str = "auto"    # Hantek: "auto" (from the file's name) | "sigrok" (also the original Hantek firmware) | "openhantek"
    fps: float = 10.0                 # frames per second the worker aims for
    record_frames: bool = True        # write frames to a recording (roll data is always written)
    record_fps: float = 5.0           # at most this many frames per second go to a recording
    stall_timeout_s: float = 5.0      # running free (auto sweep / roll) without a frame for this long = stalled
    run_on_connect: bool = True       # connecting starts the acquisition; False = the stored run state
    settings: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d): return _from_dict(cls, d)

    def to_dict(self): return dataclasses.asdict(self)

    def acquisition(self) -> ScopeSettings:
        return ScopeSettings.from_dict(dict(self.settings or {}, model=self.model)).normalised()

    @property
    def hw(self) -> ScopeHardware:
        return scope_hw(self.model)

    @property
    def family(self) -> str:
        return SCOPE_MODELS.get(self.model, SCOPE_MODELS["vds1022"])["family"]

    @property
    def label(self) -> str:
        return SCOPE_MODELS.get(self.model, SCOPE_MODELS["vds1022"])["label"]

    @property
    def max_input_v(self) -> float:
        return float(SCOPE_MODELS.get(self.model, SCOPE_MODELS["vds1022"])["max_input_v"])


LUXPROBE_BACKENDS = {"qt": "Camera (Qt)", "opencv": "Camera (OpenCV)", "file": "Picture or video file"}


@dataclass
class LuxProbeParams:
    """A LuxProbe: the camera (``backend`` and ``camera``) and the profile of what it reads (``probe``: the hardware plane's four corners
    and the regions with their decoders, see ``luxprobe.ProbeConfig``).

    ``backend`` "qt" uses the camera through Qt Multimedia (``camera`` is its id, empty for the default camera), "opencv" through OpenCV
    (``camera`` is the index, or a stream address), "file" reads a picture, a folder of pictures or a video file (``camera`` is its path).
    ``width`` / ``height`` / ``fps`` are what is asked of the camera (0: its own default); ``lock_exposure`` fixes exposure and gain at
    ``exposure`` milliseconds so that a changing light does not make the picture hunt (0: take the camera's current setting)."""
    backend: str = "qt"
    camera: str = ""
    width: int = 0
    height: int = 0
    fps: float = 0.0
    lock_exposure: bool = False
    exposure: float = 0.0
    stall_timeout_s: float = 5.0
    probe: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d): return _from_dict(cls, d)

    def to_dict(self): return dataclasses.asdict(self)


@dataclass
class SimParams:
    """Simulated device: scenario + fault plan. Same scenario + seed => same event schedule."""
    seed: int = 1
    rate_hz: float = 100_000.0
    sleep_ua: float = 3.2
    active_ma: float = 6.5
    period_s: float = 2.0
    active_ms: float = 40.0
    tx_ma: float = 14.0
    tx_ms: float = 3.0
    spike_ma: float = 9.0
    noise_pct: float = 4.0
    phase_s: float = 0.5
    uart_latency_ms: float = 2.0
    logic: bool = True
    # faults: [{"kind": "disconnect"|"drop"|"delay"|"garbage", "at_s": float, "duration_s": float, "samples": int}]
    faults: List[Dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d): return _from_dict(cls, d)

    def to_dict(self): return dataclasses.asdict(self)


@dataclass
class SourceSpec:
    id: str
    kind: str                         # KIND_PPK2 | KIND_UART
    name: str
    color: str = "#4aa3ff"
    simulated: bool = False
    auto_reconnect: bool = True
    auto_connect: bool = False
    params: Dict[str, Any] = field(default_factory=dict)
    sim: Dict[str, Any] = field(default_factory=dict)

    @staticmethod
    def new(kind: str, name: str, color: str = "", simulated: bool = False, **params) -> "SourceSpec":
        return SourceSpec(id=f"{kind}-{uuid.uuid4().hex[:6]}", kind=kind, name=name,
                          color=color or next_color(kind, ()),
                          simulated=simulated, params=params)

    @classmethod
    def from_dict(cls, d): return _from_dict(cls, d)

    def to_dict(self): return dataclasses.asdict(self)

    def ppk2(self) -> Ppk2Params:
        return Ppk2Params.from_dict(self.params)

    def uart(self) -> UartParams:
        return UartParams.from_dict(self.params)

    def otii(self) -> OtiiParams:
        return OtiiParams.from_dict(self.params)

    def meter(self) -> MeterParams:
        return MeterParams.from_dict(self.params)

    def psu(self) -> PsuParams:
        return PsuParams.from_dict(self.params)

    def att(self) -> AttParams:
        return AttParams.from_dict(self.params)

    def awg(self) -> AwgParams:
        return AwgParams.from_dict(self.params)

    def chamber(self) -> ChamberParams:
        return ChamberParams.from_dict(self.params)

    def scope(self) -> ScopeParams:
        return ScopeParams.from_dict(self.params)

    def luxprobe(self) -> LuxProbeParams:
        return LuxProbeParams.from_dict(self.params)

    @property
    def is_instrument(self) -> bool:
        return self.kind in INSTRUMENT_KINDS

    @property
    def is_scope(self) -> bool:
        return self.kind in SCOPE_KINDS

    @property
    def is_vision(self) -> bool:
        return self.kind in VISION_KINDS

    def sim_params(self) -> SimParams:
        return SimParams.from_dict(self.sim)

    @property
    def nominal_rate_hz(self) -> float:
        if self.kind == KIND_PPK2:
            return self.sim_params().rate_hz if self.simulated else PPK2_SAMPLE_RATE_HZ
        if self.kind == KIND_OTII:
            p = self.otii()
            if not self.simulated and p.connection == "arc":
                return OTII_ARC_SAMPLE_RATE_HZ        # the direct serial ``d:`` stream is fixed at 4 kSa/s
            return float(p.samplerate)
        return 0.0
