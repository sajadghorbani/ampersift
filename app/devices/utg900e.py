"""UNI-T UTG900E series function / arbitrary waveform generators (UTG932E: 30 MHz, two channels) over SCPI.

The command set is the one of UNI-T's "UTG Series Programmable Signal Source" programming manual (the file UNI-T / Batronix distribute as the
UTG900E programming manual); lines end with LF, replies are read up to LF, numbers come back in scientific notation (``2e+3``), switches as
``0`` / ``1``, choices as their keyword (``SINe``):

    *IDN?   *RST
    :CHANnel<n>:OUTPut | :INVersion | :OUTPut:SYNC | :LIMit:ENABle | :LIMit:LOWer | :LIMit:UPPer | :AMPLitude:UNIT {VPP|VRMS|DBM} | :LOAD <ohm, 10000 = high Z>
    :CHANnel<n>:BASE:WAVe {SINe|SQUare|PULSe|RAMP|ARB|NOISe|DC}  :BASE:FREQuency | :PERiod | :PHASe | :AMPLitude | :OFFSet | :HIGH | :LOW | :DUTY
    :CHANnel<n>:RAMP:SYMMetry   :PULSe:RISe   :PULSe:FALL
    :CHANnel<n>:MODe {CONTINUE|AM|PM|FM|FSK|Line|Log}   :MODulate:WAVe | :FREQuency | :DEPTh | :ARB:INDex | :ARB:SOURce
    :CHANnel<n>:FM:FREQuency:DEV   :PM:PHASe:DEV   :FSK:HOPPing:FREQuency   :SWEep:FREQuency:STARt | :STOP   :SWEep:TIMe   :ARB:INDex | :SOURce
    :SYSTem:LOCK | :PHASe:MODe | :BEEP | :BRIGhtness | :SLEEP:TIMe | :LANGuage | :CYMometer (+ :FREQuency? :PERiod? :DUTY?)

Not used: ``:WARB`` (writing an arbitrary waveform: the file format is not in the manual), ``:DISPlay?`` (a binary screen dump) and ``:KEY``.
The driver has not been tried on a real instrument here; ``SimUtgLink`` answers the way the manual says, so the sequences are tested.

What the source records: per channel its frequency (Hz) and amplitude (Vpp, only while the instrument's amplitude unit is Vpp), and the
frequency counter's reading (Hz, only while the counter is on); the rest of the settings are in ``state()``.
"""
from __future__ import annotations

import copy
import math
from typing import Dict, List, Optional, Tuple

from ..core.errors import DeviceProtocolError
from ..storage.series_stream import Channel
from .scpi_links import SimLink, parse_bool
from .specs import AWG_MODELS, AWG_MODULATIONS, AWG_MOD_WAVES, AWG_UNITS, AWG_WAVES, KIND_AWG, AwgParams

HIGH_Z = 10000.0                               # the load the instrument calls "high impedance"
CHOICES = {"wave": tuple(k for k, _l in AWG_WAVES), "mode": tuple(k for k, _l in AWG_MODULATIONS),
           "mod_wave": tuple(k for k, _l in AWG_MOD_WAVES), "amp_unit": tuple(k for k, _l in AWG_UNITS),
           "arb_source": ("INTernal", "EXTernal"), "mod_arb_source": ("INTernal", "EXTernal")}

# key -> (command below :CHANnel<n>, type); type is "bool", "num", "int" or a key of CHOICES
CH_SETTINGS: Dict[str, Tuple[str, str]] = {
    "output": (":OUTPut", "bool"), "invert": (":INVersion", "bool"), "sync": (":OUTPut:SYNC", "bool"),
    "limit_enabled": (":LIMit:ENABle", "bool"), "limit_low": (":LIMit:LOWer", "num"), "limit_high": (":LIMit:UPPer", "num"),
    "amp_unit": (":AMPLitude:UNIT", "amp_unit"), "load": (":LOAD", "num"),
    "wave": (":BASE:WAVe", "wave"), "frequency": (":BASE:FREQuency", "num"), "phase": (":BASE:PHASe", "num"),
    "amplitude": (":BASE:AMPLitude", "num"), "offset": (":BASE:OFFSet", "num"), "high": (":BASE:HIGH", "num"), "low": (":BASE:LOW", "num"),
    "duty": (":BASE:DUTY", "num"), "symmetry": (":RAMP:SYMMetry", "num"), "rise": (":PULSe:RISe", "num"), "fall": (":PULSe:FALL", "num"),
    "arb_index": (":ARB:INDex", "int"), "arb_source": (":ARB:SOURce", "arb_source"),
    "mode": (":MODe", "mode"), "mod_wave": (":MODulate:WAVe", "mod_wave"), "mod_frequency": (":MODulate:FREQuency", "num"),
    "mod_depth": (":MODulate:DEPTh", "num"), "mod_arb_index": (":MODulate:ARB:INDex", "int"), "mod_arb_source": (":MODulate:ARB:SOURce", "mod_arb_source"),
    "fm_deviation": (":FM:FREQuency:DEV", "num"), "pm_deviation": (":PM:PHASe:DEV", "num"), "fsk_hop": (":FSK:HOPPing:FREQuency", "num"),
    "sweep_start": (":SWEep:FREQuency:STARt", "num"), "sweep_stop": (":SWEep:FREQuency:STOP", "num"), "sweep_time": (":SWEep:TIMe", "num"),
}
SYS_SETTINGS: Dict[str, Tuple[str, str]] = {
    "phase_mode": (":SYSTem:PHASe:MODe", "phase_mode"), "lock": (":SYSTem:LOCK", "bool"), "beep": (":SYSTem:BEEP", "bool"),
    "brightness": (":SYSTem:BRIGhtness", "int"), "sleep": (":SYSTem:SLEEP:TIMe", "sleep"), "counter": (":SYSTem:CYMometer", "bool"),
}
CHOICES.update(phase_mode=("INDependent", "SYNChronization"), sleep=("CLOSe", "1", "5", "15", "30", "60"))
# the order a set of changes is sent in: what changes the meaning of the others first, the output last
ORDER = ("amp_unit", "load", "wave", "mode", "mod_wave", "frequency", "phase", "amplitude", "offset", "high", "low", "duty", "symmetry", "rise", "fall",
         "arb_source", "arb_index", "mod_frequency", "mod_depth", "mod_arb_source", "mod_arb_index", "fm_deviation", "pm_deviation", "fsk_hop",
         "sweep_start", "sweep_stop", "sweep_time", "limit_low", "limit_high", "limit_enabled", "invert", "sync", "output")
# the numbers: (low, high, unit) the manual gives (frequency / amplitude limits depend on the waveform and model: see ``validate``)
RANGES = {"phase": (-360.0, 360.0, "°"), "duty": (0.0, 100.0, "%"), "symmetry": (0.0, 100.0, "%"), "mod_depth": (0.0, 100.0, "%"),
          "pm_deviation": (0.0, 360.0, "°"), "sweep_time": (1e-3, 500.0, "s"), "load": (1.0, HIGH_Z, "Ω"), "mod_frequency": (1e-6, 1e6, "Hz"),
          "rise": (0.0, 1e3, "s"), "fall": (0.0, 1e3, "s"), "brightness": (10, 100, "%")}
MIN_HZ = 1e-6


def canonical(key: str, value) -> str:
    """The keyword the instrument uses for a choice (``"sine"`` -> ``"SINe"``); ``ValueError`` when it is not one of them."""
    text = str(value).strip()
    for c in CHOICES[key]:
        if text.upper() == c.upper() or text.upper() == "".join(ch for ch in c if ch.isupper()):
            return c
    labels = {"wave": AWG_WAVES, "mode": AWG_MODULATIONS, "mod_wave": AWG_MOD_WAVES, "amp_unit": AWG_UNITS}.get(key, ())
    for k, label in labels:
        if text.lower() == label.lower():
            return k
    raise ValueError(f"{value!r} is not a choice of {key}: {', '.join(CHOICES[key])}")


def validate(model: str, wave: str, key: str, value) -> object:
    """The value as the instrument takes it, or ``ValueError`` saying why not. ``wave`` is the channel's waveform (frequency limits depend on it)."""
    kind = (CH_SETTINGS.get(key) or SYS_SETTINGS.get(key) or (None, None))[1]
    if kind is None:
        raise ValueError(f"unknown setting {key!r}")
    if kind == "bool":
        if isinstance(value, str):
            return parse_bool(value)
        return bool(value)
    if kind in CHOICES:
        return canonical(kind, value)
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a number, not {value!r}")
    if not math.isfinite(v):
        raise ValueError(f"{key} must be a finite number")
    spec = AWG_MODELS.get(model) or next(iter(AWG_MODELS.values()))
    if key in ("frequency", "sweep_start", "sweep_stop", "fsk_hop", "fm_deviation"):
        top = spec["max_hz"].get(wave, 30e6) if key == "frequency" else max(spec["max_hz"].values())
        lo = 0.0 if key in ("fm_deviation",) else MIN_HZ
        if not lo <= v <= top:
            raise ValueError(f"{v:g} Hz is outside the range of {key.replace('_', ' ')} ({lo:g} Hz to {top:g} Hz)")
    elif key == "amplitude":
        if v < 1e-3:                                          # (the largest depends on the load and the unit: the instrument limits it)
            raise ValueError(f"{v:g} is below the smallest amplitude (1 mV)")
    elif key in RANGES:
        lo, hi, unit = RANGES[key]
        if not lo <= v <= hi:
            raise ValueError(f"{v:g} {unit} is outside the range of {key.replace('_', ' ')} ({lo:g} to {hi:g} {unit})")
    if kind == "int":
        return int(round(v))
    return v


def relevant(ch: Dict[str, object]) -> List[str]:
    """The settings that mean something for a channel as it is set up (the waveform and modulation decide)."""
    keys = ["output", "invert", "sync", "amp_unit", "load", "wave", "mode", "limit_enabled", "limit_low", "limit_high"]
    wave = ch.get("wave")
    if wave in ("SINe", "SQUare", "PULSe", "RAMP", "ARB", "NOISe"):
        keys += ["frequency", "phase", "amplitude", "offset", "high", "low"]
    else:
        keys += ["offset"]
    if wave in ("SQUare", "PULSe"):
        keys.append("duty")
    if wave == "RAMP":
        keys.append("symmetry")
    if wave == "PULSe":
        keys += ["rise", "fall"]
    if wave == "ARB":
        keys += ["arb_index", "arb_source"]
    mode = ch.get("mode")
    if mode in ("AM", "FM", "PM", "FSK"):
        keys += ["mod_wave", "mod_frequency"]
        keys += {"AM": ["mod_depth"], "FM": ["fm_deviation"], "PM": ["pm_deviation"], "FSK": ["fsk_hop"]}[mode]
        if ch.get("mod_wave") == "ARB":
            keys += ["mod_arb_index", "mod_arb_source"]
    elif mode in ("Line", "Log"):
        keys += ["sweep_start", "sweep_stop", "sweep_time"]
    return keys


def describe(ch: Dict[str, object]) -> str:
    """A channel in one line (the sidebar card, events): ``"1 kHz sine 2 Vpp"``."""
    from ..core.units import format_quantity
    if not ch:
        return ""
    wave = {k: label for k, label in AWG_WAVES}.get(ch.get("wave"), str(ch.get("wave", "")))
    if ch.get("wave") == "DC":
        text = f"DC {format_quantity(float(ch.get('offset', 0.0)), 'V', 3)}"
    else:
        f, a = ch.get("frequency"), ch.get("amplitude")
        unit = {"VPP": "Vpp", "VRMS": "Vrms", "DBM": "dBm"}.get(ch.get("amp_unit", "VPP"), "Vpp")
        text = f"{format_quantity(float(f), 'Hz', 4) if f is not None and f == f else '?'} {wave.lower()} " \
               f"{('%.4g' % float(a)) + ' ' + unit if a is not None and a == a else ''}".strip()
    mode = ch.get("mode")
    if mode and mode != "CONTINUE":
        text += f" {mode}"
    return text + ("" if ch.get("output") else " (off)")


class Utg900e:
    kind = KIND_AWG

    def __init__(self, link, params: AwgParams) -> None:
        self.link, self.params = link, params
        self.spec = AWG_MODELS.get(params.model) or next(iter(AWG_MODELS.values()))
        self.count = int(self.spec["channels"])
        self.info: Dict[str, str] = {}
        self._ch: Dict[int, Dict[str, object]] = {n: {} for n in range(1, self.count + 1)}
        self._sys: Dict[str, object] = {}
        self._todo: List[Tuple[int, str]] = []                  # settings still to read back in the background rounds

    # ------------------------------------------------------------------------------------------------ channels recorded
    @staticmethod
    def channels_for(params: AwgParams) -> List[Channel]:
        n = int((AWG_MODELS.get(params.model) or next(iter(AWG_MODELS.values())))["channels"])
        out: List[Channel] = []
        for i in range(1, n + 1):
            out += [Channel(f"CH{i} freq", "Hz"), Channel(f"CH{i} amp", "Vpp")]
        return out + [Channel("Counter", "Hz")]

    def channels(self) -> List[Channel]:
        return self.channels_for(self.params)

    # ------------------------------------------------------------------------------------------------ connection
    def open(self) -> None:
        self.link.open()
        try:
            idn = self.link.query("*IDN?")
            if "UTG" not in idn.upper() and "UNI-T" not in idn.upper():
                raise DeviceProtocolError(f"The instrument answered {idn!r}, which is not a UNI-T UTG function generator",
                                          hint="Choose the port (or the network address) of the generator, not another device's.")
            parts = [p.strip() for p in idn.split(",")]
            self.info = {"device": " ".join(parts[:2]), "serial": parts[2] if len(parts) > 2 else "", "firmware": parts[3] if len(parts) > 3 else ""}
            self.refresh_all()
        except Exception:
            self.link.close()
            raise

    def close(self) -> None:
        self.link.close()

    # ------------------------------------------------------------------------------------------------ reading
    def _query(self, cmd: str) -> str:
        return self.link.query(cmd)

    def _get(self, n: Optional[int], key: str):
        """Read one setting back (``n`` None: a system setting) and keep it."""
        cmd, kind = (CH_SETTINGS if n is not None else SYS_SETTINGS)[key]
        text = self._query((f":CHANnel{n}{cmd}?" if n is not None else f"{cmd}?"))
        if kind == "bool":
            v: object = parse_bool(text)
        elif kind in ("num", "int"):
            try:
                v = float(text.strip().split(",")[0])
            except ValueError:
                raise DeviceProtocolError(f"Unexpected answer to {cmd}?: {text!r}")
            v = int(round(v)) if kind == "int" else v
        else:
            try:
                v = canonical(kind, text)
            except ValueError:
                v = text.strip()
        (self._ch[n] if n is not None else self._sys)[key] = v
        return v

    def refresh_all(self) -> None:
        """Read every setting that matters now (opening the connection; the Refresh button)."""
        for key in SYS_SETTINGS:
            self._get(None, key)
        for n in range(1, self.count + 1):
            for key in ("wave", "mode", "amp_unit"):               # (what decides which of the others there are)
                self._get(n, key)
            for key in relevant(self._ch[n]):
                if key not in ("wave", "mode", "amp_unit"):
                    self._get(n, key)

    def _background(self, steps: int) -> None:
        """A few more settings read back per poll, so that a change made on the front panel shows up within seconds."""
        for _ in range(steps):
            if not self._todo:
                self._todo = [(None, k) for k in SYS_SETTINGS] + [(n, k) for n in range(1, self.count + 1) for k in relevant(self._ch[n])]
            n, key = self._todo.pop(0)
            if n is None or key in relevant(self._ch[n]):
                self._get(n, key)

    def read(self) -> Tuple[float, ...]:
        vals: List[float] = []
        for n in range(1, self.count + 1):
            f = self._get(n, "frequency")
            a = self._get(n, "amplitude")
            vals += [float(f), float(a) if self._ch[n].get("amp_unit", "VPP") == "VPP" else math.nan]
        counter = math.nan
        if not self._sys.get("counter"):
            self._sys.pop("counter_hz", None)
        else:
            try:
                counter = float(self._query(":SYSTem:CYMometer:FREQuency?").split(",")[0])
            except ValueError:
                counter = math.nan
            self._sys["counter_hz"] = counter
        vals.append(counter)
        self._background(3)
        return tuple(vals)

    def state(self) -> dict:
        return {"model": self.params.model, "channels": copy.deepcopy(self._ch), "system": copy.deepcopy(self._sys), "info": dict(self.info),
                "count": self.count}

    # ------------------------------------------------------------------------------------------------ commands
    def _check_channel(self, ch) -> int:
        n = int(ch)
        if not 1 <= n <= self.count:
            raise DeviceProtocolError(f"{self.params.model.upper()} has channels 1 to {self.count}, not {ch}")
        return n

    def _put(self, n: Optional[int], key: str, value) -> None:
        cmd, kind = (CH_SETTINGS if n is not None else SYS_SETTINGS)[key]
        if kind == "bool":
            arg = "ON" if value else "OFF"
        elif kind == "int":
            arg = str(int(value))
        elif kind == "num":
            arg = f"{float(value):.12g}"
        else:
            arg = str(value)
        self.link.write(f":CHANnel{n}{cmd} {arg}" if n is not None else f"{cmd} {arg}")

    def set_channel(self, channel, changes: Dict[str, object]) -> Dict[str, object]:
        """Send ``changes`` ({setting key: value}, see ``CH_SETTINGS``) to a channel in a sensible order and return what the instrument
        reports for them afterwards (it may have limited a value)."""
        n = self._check_channel(channel)
        bad = [k for k in changes if k not in CH_SETTINGS]
        if bad:
            raise DeviceProtocolError(f"unknown generator setting {bad[0]!r}; the settings are {', '.join(CH_SETTINGS)}")
        try:
            wave = canonical("wave", changes["wave"]) if changes.get("wave") else self._ch[n].get("wave", "SINe")
            clean = {k: validate(self.params.model, wave, k, v) for k, v in changes.items()}
        except ValueError as exc:
            raise DeviceProtocolError(str(exc))
        keys = [k for k in ORDER if k in clean]
        for k in keys:
            self._put(n, k, clean[k])
        shown = {**self._ch[n], **{k: clean[k] for k in ("wave", "mode") if k in clean}}
        if "wave" in clean or "mode" in clean:                        # (a new waveform / mode has other settings: read them too)
            keys += [dep for dep in relevant(shown) if dep not in keys]
        for k in keys:
            self._get(n, k)
        return {k: self._ch[n][k] for k in keys}

    def set_system(self, changes: Dict[str, object]) -> Dict[str, object]:
        bad = [k for k in changes if k not in SYS_SETTINGS]
        if bad:
            raise DeviceProtocolError(f"unknown generator system setting {bad[0]!r}; they are {', '.join(SYS_SETTINGS)}")
        try:
            clean = {k: validate(self.params.model, "SINe", k, v) for k, v in changes.items()}
        except ValueError as exc:
            raise DeviceProtocolError(str(exc))
        for k, v in clean.items():
            self._put(None, k, v)
        for k in clean:
            self._get(None, k)
        return {k: self._sys[k] for k in clean}

    def set_channel_output(self, channel, on: bool) -> bool:
        return bool(self.set_channel(channel, {"output": bool(on)})["output"])

    def refresh(self) -> dict:
        self.refresh_all()
        return self.state()

    def reset(self) -> dict:
        """Factory settings (``*RST``): the outputs go off and every setting returns to its default; the state is read again."""
        self.link.write("*RST")
        self.refresh_all()
        return self.state()


# ================================================================================================= simulated instrument
class SimUtgLink(SimLink):
    """A UTG932E as the manual describes it: the same lines in, the same replies out (numbers in scientific notation)."""

    def __init__(self, seed: int = 1, model: str = "utg932e") -> None:
        super().__init__(seed)
        self.model = AWG_MODELS.get(model) or AWG_MODELS["utg932e"]
        self.reset_state()

    def reset_state(self) -> None:
        one = {"output": False, "invert": False, "sync": False, "limit_enabled": False, "limit_low": -10.0, "limit_high": 10.0, "amp_unit": "VPP",
               "load": 10000.0, "wave": "SINe", "frequency": 1000.0, "phase": 0.0, "amplitude": 1.0, "offset": 0.0, "high": 0.5, "low": -0.5,
               "duty": 50.0, "symmetry": 50.0, "rise": 1e-8, "fall": 1e-8, "arb_index": 1, "arb_source": "INTernal", "mode": "CONTINUE",
               "mod_wave": "SINe", "mod_frequency": 100.0, "mod_depth": 100.0, "mod_arb_index": 1, "mod_arb_source": "INTernal",
               "fm_deviation": 100.0, "pm_deviation": 90.0, "fsk_hop": 2000.0, "sweep_start": 100.0, "sweep_stop": 10000.0, "sweep_time": 1.0}
        self.ch = {n: dict(one) for n in range(1, int(self.model["channels"]) + 1)}
        self.sys = {"phase_mode": "INDependent", "lock": False, "beep": True, "brightness": 50, "sleep": "CLOSe", "counter": False}
        self.counter_hz = 1000.0

    @staticmethod
    def _match(token: str, keyword: str) -> bool:
        t, k = token.upper(), keyword.upper()
        return len(t) >= 3 and k.startswith(t) or t == k

    def _find(self, tokens: List[str], table: Dict[str, Tuple[str, str]], prefix: str = "") -> Optional[str]:
        for key, (cmd, _kind) in table.items():
            words = [w for w in (prefix + cmd).split(":") if w]
            if len(words) == len(tokens) and all(self._match(t, w) for t, w in zip(tokens, words)):
                return key
        return None

    def _fmt(self, kind: str, v) -> str:
        if kind == "bool":
            return "1" if v else "0"
        if kind == "int":
            return str(int(v))
        if kind == "num":
            return f"{float(v):.3e}"
        return str(v)

    def _exec(self, cmd: str):
        c = cmd.strip()
        if not c:
            return None
        if c.upper() == "*IDN?":
            return f"UNI-T Technologies,{self.model['label'].split()[-1]},SIM00001,00.00.01"
        if c.upper() == "*RST":
            self.reset_state()
            return None
        query = c.endswith("?")
        head, _sp, arg = c.rstrip("?").partition(" ")
        tokens = [t for t in head.split(":") if t]
        if not tokens:
            return None
        if tokens[0].upper().startswith("CHAN") and tokens[0][-1].isdigit():
            n = int("".join(ch for ch in tokens[0] if ch.isdigit()))
            if n not in self.ch:
                return None
            key = self._find(tokens[1:], CH_SETTINGS)
            if key is None:
                return None
            kind = CH_SETTINGS[key][1]
            if query:
                return self._fmt(kind, self.ch[n][key])
            self.ch[n][key] = self._parse(kind, arg, key, self.ch[n])
            return None
        key = self._find(tokens, SYS_SETTINGS)
        if key is not None:
            kind = SYS_SETTINGS[key][1]
            if query:
                return self._fmt(kind, self.sys[key])
            self.sys[key] = self._parse(kind, arg, key, self.sys)
            return None
        if [t.upper()[:4] for t in tokens][:2] == ["SYST", "CYMO"] and query and len(tokens) == 3:
            last = tokens[2].upper()
            f = self.counter_hz * (1 + self.rng.uniform(-1e-5, 1e-5))
            return f"{f:.3e}" if last.startswith("FREQ") else f"{1 / f:.3e}" if last.startswith("PER") else "5.000e+01"
        return None

    def _parse(self, kind: str, arg: str, key: str, store: dict):
        a = arg.strip()
        if kind == "bool":
            return a.upper() in ("1", "ON")
        if kind == "int":
            return int(round(float(a)))
        if kind == "num":
            v = float(a)
            if key == "frequency":
                v = min(max(v, MIN_HZ), float(self.model["max_hz"].get(store.get("wave"), 30e6)) or v)
            elif key == "amplitude":
                v = min(max(v, 1e-3), float(self.model["max_vpp"]))
            elif key in RANGES:
                v = min(max(v, RANGES[key][0]), RANGES[key][1])
            return v
        for c in CHOICES[kind]:
            if self._match(a, c) or a.upper() == c.upper():
                return c
        return store.get(key)
