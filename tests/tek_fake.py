"""A simulated Tektronix DPO4034 and a simulated ``pyvisa`` module, for testing ``app/devices/tek_dpo4000.py`` end to end.

The instrument parses what the driver sends the way the programmer manual describes it (abbreviated mnemonics in any case, several
commands in one message with an inherited path, ``HEADer OFF`` answers), keeps the state of channels, timebase, acquisition and
trigger, and produces binary ``CURVe?`` blocks with a consistent ``WFMOutpre`` preamble from CH1 a 1 kHz 0 - 3.3 V square wave,
CH2 a 1 kHz sine of 0.9 V amplitude, CH3 a 1 kHz triangle of 0.6 V amplitude and CH4 1.2 V DC with a 2.5 kHz sine. It limits the
timebase by the record length (2.5 GSa/s), rounds the scale to its 1-2-4 steps and refuses a probe gain it does not allow, so that
what the driver reads back differs from what it asked for, as on the real scope. It checks the driver against the manual's command
syntax as read here; it does not show that a real DPO4034 behaves so.
"""
from __future__ import annotations

import math
import re
import time
from typing import List, Optional

import numpy as np

CANON = """
*IDN? *CLS *ESR? *OPC? *OPC *WAI ALLEv? EVMsg? HEADer VERBose
ACQuire:MAXSamplerate? ACQuire:MODe ACQuire:NUMAVg ACQuire:STATE ACQuire:STOPAfter ACQuire:NUMACq?
HORizontal:RECOrdlength HORizontal:SCAle HORizontal:POSition HORizontal:SAMPLERate HORizontal:DELay:MODe
DATa:ENCdg DATa:SOUrce DATa:STARt DATa:STOP DATa:INIT
WFMOutpre:BYT_Nr WFMOutpre:XINcr WFMOutpre:XZEro WFMOutpre:YMUlt WFMOutpre:YOFf WFMOutpre:YZEro WFMOutpre:NR_Pt WFMOutpre:PT_Fmt
CURVe
TRIGger:STATE TRIGger TRIGger:A:MODe TRIGger:A:TYPe TRIGger:A:EDGE:SOUrce TRIGger:A:EDGE:SLOpe TRIGger:A:HOLDoff:TIMe
TRIGger:A:PULse:CLAss TRIGger:A:PULSEWidth:SOUrce TRIGger:A:PULSEWidth:POLarity TRIGger:A:PULSEWidth:WHEn TRIGger:A:PULSEWidth:WIDth
TRIGger:A:TRANsition:SOUrce TRIGger:A:TRANsition:POLarity TRIGger:A:TRANsition:WHEn TRIGger:A:TRANsition:DELTatime
MEASUrement:IMMed:SOUrce1 MEASUrement:IMMed:TYPe MEASUrement:IMMed:VALue MEASUrement:IMMed:UNIts
AUTOSet
""".split()
for _x in range(1, 5):
    CANON += [f"SELect:CH{_x}", f"CH{_x}:SCAle", f"CH{_x}:POSition", f"CH{_x}:OFFSet", f"CH{_x}:COUPling", f"CH{_x}:BANdwidth",
              f"CH{_x}:INVert", f"CH{_x}:PRObe:GAIN", f"CH{_x}:TERmination", f"TRIGger:A:LEVel:CH{_x}",
              f"TRIGger:A:UPPerthreshold:CH{_x}", f"TRIGger:A:LOWerthreshold:CH{_x}"]

CANON = [c.rstrip('?') for c in CANON]

VISA_TIMEOUT = -1073807339
VISA_CONN_LOST = -1073807194


class VisaIOError(Exception):
    def __init__(self, msg: str, error_code: int = 0) -> None:
        super().__init__(msg)
        self.error_code = error_code


def _min_abbrev(spec: str) -> str:
    out = ""
    for ch in spec:
        if ch.islower() and not out.endswith("_"):
            break
        out += ch
    return out.upper()


def _node_match(tok: str, spec: str) -> bool:
    tok, full = tok.upper(), spec.upper()
    return full.startswith(tok) and tok.startswith(_min_abbrev(spec)) if _min_abbrev(spec) else full.startswith(tok)


def canon(path: str) -> Optional[str]:
    nodes = [n for n in path.strip(":").split(":") if n]
    for spec in CANON:
        sn = spec.split(":")
        if len(sn) == len(nodes) and all(_node_match(t, s) for t, s in zip(nodes, sn)):
            return spec.upper()
    return None


def nr3(x: float) -> str:
    return f"{x:.4E}"


class FakeTek:
    def __init__(self, model: str = "DPO4034", serial: str = "C012345", time_scale: float = 1.0, probe_settable: bool = True,
                 max_rate: float = 2.5e9) -> None:
        self.model, self.serial, self.time_scale = model, serial, time_scale
        self.probe_settable, self.max_rate = probe_settable, max_rate
        self.header, self.verbose = True, True
        self.ch = {i: {"on": i in (1,), "scale": 1.0, "pos": 0.0, "coup": "DC", "bw": 350e6, "gain": 1.0, "inv": 0, "offs": 0.0} for i in range(1, 5)}
        self.rl, self.hscale, self.hpos = 10000, 1e-3, 50.0
        self.acq_mode, self.numavg, self.state, self.stopafter = "SAMPLE", 16, 1, "RUNSTOP"
        self.trig = {"mode": "AUTO", "type": "EDGE", "klass": "WIDTH", "src": "CH1", "slope": "RISE", "holdoff": 20e-9,
                     "level": {i: 0.0 for i in range(1, 5)}, "pw_src": "CH1", "pw_pol": "POSITIVE", "pw_when": "MORETHAN", "pw_w": 4e-9,
                     "tr_src": "CH1", "tr_pol": "POSITIVE", "tr_when": "SLOWER", "tr_dt": 4e-9,
                     "upper": {i: 1.4 for i in range(1, 5)}, "lower": {i: 0.0 for i in range(1, 5)}}
        self.data = {"enc": "SRIBINARY", "src": "CH1", "start": 1, "stop": 10, "bytes": 1}
        self.meas = {"src": "CH1", "type": "FREQUENCY"}
        self.errors: List[tuple] = []
        self.esr = 0
        self.log: List[str] = []
        self.timeouts: List[int] = []                        # the VISA timeout in force at every CURVe?
        self.unplugged = False
        self.fail_timeout = 0                                # make the next n queries time out
        self.t_run = time.monotonic()
        self.t_arm = time.monotonic()
        self.acq_hz = 40.0
        self.curve_requests = 0
        self.numacq_value: Optional[int] = None              # force a value (tests)

    # ------------------------------------------------------------------ helpers
    def now(self) -> float:
        return time.monotonic()

    def err(self, code: int, text: str, bit: int = 16) -> None:
        self.errors.append((code, text))
        self.esr |= bit

    def _round_scale(self, s: float) -> float:
        steps = [m * 10 ** e for e in range(-10, 3) for m in (1, 2, 4)]
        return min(steps, key=lambda x: abs(math.log(x / max(s, 1e-12))))

    def sample_rate(self) -> float:
        return self.rl / (10.0 * self.hscale)

    _frozen = 0

    def numacq(self) -> int:
        if self.numacq_value is not None:
            return self.numacq_value
        if not self.state:
            return self._frozen
        if self.trigger_possible() is None and self.trig["mode"] == "NORMAL":
            return 0
        n = int((self.now() - self.t_arm) * self.acq_hz * self.time_scale)
        if self.stopafter == "SEQUENCE":
            if n >= 1:
                self.state, self.stopafter, self._frozen = 0, "RUNSTOP", 1
                return 1
            return 0
        self._frozen = n
        return n

    def trigger_source(self) -> int:
        t = self.trig
        name = {"EDGE": t["src"], "PULSE": t["pw_src"] if t["klass"] == "WIDTH" else t["tr_src"]}.get(t["type"], t["src"])
        return int(name[2:]) if name.startswith("CH") else 1

    def trigger_level(self) -> float:
        t = self.trig
        i = self.trigger_source()
        if t["type"] == "PULSE" and t["klass"] == "TRANSITION":
            return 0.5 * (t["upper"][i] + t["lower"][i])
        return t["level"][i]

    @staticmethod
    def signal(i: int, t: np.ndarray) -> np.ndarray:
        ph = np.mod(t, 1e-3)
        if i == 1:
            return np.where(ph < 0.5e-3, 3.3, 0.0)
        if i == 2:
            return 0.9 * np.sin(2 * np.pi * 1000.0 * t)
        if i == 3:
            return 0.6 * (4.0 * np.abs(ph / 1e-3 - 0.5) - 1.0)
        return 1.2 + 0.4 * np.sin(2 * np.pi * 2500.0 * t)

    def trigger_possible(self) -> Optional[float]:
        """Phase (s within the 1 ms period) at which the trigger source crosses the level in the set direction; None if it never does."""
        i = self.trigger_source()
        level = self.trigger_level()
        t = self.trig
        fall = (t["slope"] == "FALL") if t["type"] == "EDGE" else ((t["pw_pol"] if t["klass"] == "WIDTH" else t["tr_pol"]) == "NEGATIVE")
        if i == 1:
            if not 0.0 < level < 3.3:
                return None
            return 0.5e-3 if fall else 0.0
        if i == 2:
            if abs(level) >= 0.9:
                return None
            a = math.asin(level / 0.9) / (2 * math.pi * 1000.0)
            return (0.5e-3 - a) % 1e-3 if fall else a % 1e-3
        if i == 3:
            if abs(level) >= 0.6:
                return None
            rise = (level + 0.6) / 2.4 * 1e-3 + 0.0                      # rising flank of the triangle from its minimum at 0.5 ms
            return (1e-3 - 0.5e-3 + rise - 0.5e-3 * 0) % 1e-3 if not fall else (0.5e-3 - (level + 0.6) / 2.4 * 1e-3) % 1e-3
        return None if not 0.8 < level < 1.6 else 0.0

    def trigger_state(self) -> str:
        if not self.state:
            return "SAVE"
        if self.trigger_possible() is not None:
            return "TRIGGER" if self.trig["mode"] == "NORMAL" else "READY"
        return "AUTO" if self.trig["mode"] == "AUTO" else "ARMED"

    # ------------------------------------------------------------------ waveform
    def preamble(self, src: int) -> dict:
        c = self.ch[src]
        n = self.data["bytes"]
        ymult8 = c["scale"] / 25.0
        yoff8 = c["pos"] * 25.0
        xinc = 10.0 * self.hscale / self.rl
        pos = self.hpos / 100.0
        return {"xinc": xinc, "xzero": -pos * self.rl * xinc, "ymult": ymult8 / (256.0 if n == 2 else 1.0),
                "yoff": yoff8 * (256.0 if n == 2 else 1.0), "yzero": 0.0, "nr": self.rl,
                "fmt": "ENV" if self.acq_mode == "ENVELOPE" else "Y"}

    def curve(self, src: int) -> bytes:
        p = self.preamble(src)
        n = p["nr"]
        phase = self.trigger_possible()
        now = self.now() * self.time_scale
        if phase is None:
            te = now - 0.5 * n * p["xinc"]
        else:
            k = math.floor((now - 3 * n * 0 - phase) / 1e-3) - 1
            te = phase + k * 1e-3
        trig_idx = -p["xzero"] / p["xinc"]
        t = te + (np.arange(n) - trig_idx) * p["xinc"]
        v = self.signal(src, t) + np.random.default_rng(1).normal(0, 0.002, n)
        if self.ch[src]["coup"] == "GND":
            v = np.zeros(n)
        elif self.ch[src]["coup"] == "AC":
            v = v - float(np.mean(self.signal(src, np.arange(1000) * 1e-6)))
        raw = np.rint(v / p["ymult"] + p["yoff"])
        wide = self.data["bytes"] == 2
        lo, hi = (-32768, 32767) if wide else (-128, 127)
        raw = np.clip(raw, lo, hi).astype("<i2" if wide else "<i1")
        if p["fmt"] == "ENV":
            raw = np.repeat(raw, 2)
            raw[::2] = np.clip(raw[::2] + (4 if not wide else 1024), lo, hi).astype(raw.dtype)
        body = raw.tobytes()
        ndig = len(str(len(body)))
        return b"#" + str(ndig).encode() + str(len(body)).encode() + body + b"\n"

    # ------------------------------------------------------------------ measurements
    def measure(self) -> tuple:
        i = int(self.meas["src"][2:])
        t = np.arange(20000) * 1e-6
        v = self.signal(i, t)
        kind = self.meas["type"]
        if not self.ch[i]["on"]:
            self.err(2225, "Measurement error, No waveform to measure", 16)
            return 9.9e37, '"?"'
        table = {"FREQUENCY": (1000.0, "Hz"), "PERIOD": (1e-3, "s"), "PK2PK": (float(v.max() - v.min()), "V"), "AMPLITUDE": (float(v.max() - v.min()), "V"),
                 "MEAN": (float(v.mean()), "V"), "RMS": (float(np.sqrt(np.mean(v ** 2))), "V"), "MAXIMUM": (float(v.max()), "V"),
                 "MINIMUM": (float(v.min()), "V"), "HIGH": (float(v.max()), "V"), "LOW": (float(v.min()), "V"), "RISE": (1.5e-6, "s"),
                 "FALL": (1.5e-6, "s"), "PWIDTH": (0.5e-3, "s"), "NWIDTH": (0.5e-3, "s"), "PDUTY": (50.0, "%"), "NDUTY": (50.0, "%"),
                 "POVERSHOOT": (2.0, "%"), "NOVERSHOOT": (1.0, "%"), "CMEAN": (float(v.mean()), "V"), "CRMS": (float(np.sqrt(np.mean(v ** 2))), "V")}
        if kind not in table:
            return 9.9e37, '"?"'
        if kind == "FREQUENCY" and i == 4:
            return 2500.0, '"Hz"'
        val, unit = table[kind]
        return val, f'"{unit}"'

    # ------------------------------------------------------------------ SCPI
    def execute(self, message: str) -> List[bytes]:
        """Run one message (possibly several commands); the answers, one per query."""
        if self.unplugged:
            raise VisaIOError("connection lost", VISA_CONN_LOST)
        self.log.append(message)
        out: List[bytes] = []
        prefix = ""
        first = True
        for part in [p for p in re.split(r";(?=(?:[^\"]*\"[^\"]*\")*[^\"]*$)", message) if p.strip()]:
            part = part.strip()
            m = re.match(r"^(:?[*A-Za-z0-9_:]+\??)\s*(.*)$", part)
            if not m:
                self.err(101, "Invalid character", 32)
                continue
            head, arg = m.group(1), m.group(2).strip()
            if head.startswith(":"):
                path = head
            elif first or head.startswith("*"):
                path = head
            else:
                path = prefix + head
            if not head.startswith("*"):
                base = path.rstrip("?")
                prefix = base[:base.rfind(":") + 1] if ":" in base else ""
            first = False
            ans = self.command(path, arg)
            if ans is not None:
                out.append(ans if isinstance(ans, bytes) else (ans + "\n").encode())
        return out

    def command(self, path: str, arg: str):
        query = path.endswith("?")
        key = canon(path.rstrip("?"))
        if query:
            key = canon(path.rstrip("?") + ("" if path.rstrip("?")[-1].isalnum() else ""))
        if key is None and not path.startswith("*"):
            self.err(113, f"Undefined header; {path}", 32)
            return None
        if path.startswith("*"):
            key = path.rstrip("?").upper() + ("?" if query else "")
            key = key.rstrip("?")
            if key == "*IDN":
                return f"TEKTRONIX,{self.model},{self.serial},CF:91.1CT FV:v1.20"
            if key == "*CLS":
                self.errors.clear()
                self.esr = 0
                return None
            if key == "*ESR":
                v, self.esr = self.esr, 0
                return str(v)
            if key == "*OPC":
                return "1" if query else None
            return None
        arg_u = arg.upper().strip('"')

        def num() -> float:
            try:
                return float(arg)
            except ValueError:
                self.err(102, f"Syntax error; {path} {arg}", 32)
                raise

        try:
            return self._dispatch(key, query, arg, arg_u, num)
        except ValueError:
            return None

    def _dispatch(self, key: str, query: bool, arg: str, arg_u: str, num):
        s = key
        if s == "ALLEV":
            if not self.errors:
                return '0,"No events to report - queue empty"'
            text = ",".join(f'{c},"{t};"' for c, t in self.errors)
            self.errors.clear()
            return text
        if s == "HEADER":
            if query:
                return "0"
            self.header = arg_u in ("ON", "1")
            return None
        if s == "VERBOSE":
            return "1" if query else None
        if s == "ACQUIRE:MAXSAMPLERATE":
            return nr3(self.max_rate)
        if s == "ACQUIRE:MODE":
            if query:
                return self.acq_mode
            self.acq_mode = {"SAM": "SAMPLE", "PEA": "PEAKDETECT", "HIR": "HIRES", "AVE": "AVERAGE", "ENV": "ENVELOPE"}[arg_u[:3]]
            self.t_arm = self.now()
            return None
        if s == "ACQUIRE:NUMAVG":
            if query:
                return str(self.numavg)
            self.numavg = int(num())
            return None
        if s == "ACQUIRE:STATE":
            if query:
                self.numacq()
                return str(self.state)
            self.state = 0 if arg_u in ("STOP", "OFF", "0") else 1
            if self.state:
                self.t_arm = self.now()
            return None
        if s == "ACQUIRE:STOPAFTER":
            if query:
                return "SEQUENCE" if self.stopafter == "SEQUENCE" else "RUNSTOP"
            self.stopafter = "SEQUENCE" if arg_u.startswith("SEQ") else "RUNSTOP"
            return None
        if s == "ACQUIRE:NUMACQ":
            return str(self.numacq())
        if s.startswith("SELECT:CH"):
            i = int(s[-1])
            if query:
                return "1" if self.ch[i]["on"] else "0"
            self.ch[i]["on"] = arg_u in ("ON", "1")
            self.t_arm = self.now()
            return None
        m = re.match(r"^CH(\d):(.*)$", s)
        if m:
            i, sub = int(m.group(1)), m.group(2)
            c = self.ch[i]
            if sub == "SCALE":
                if query:
                    return nr3(c["scale"])
                c["scale"] = float(f"{float(num()):.3g}")
                return None
            if sub == "POSITION":
                if query:
                    return nr3(c["pos"])
                c["pos"] = max(-8.0, min(8.0, num()))
                return None
            if sub == "OFFSET":
                if query:
                    return nr3(c["offs"])
                c["offs"] = num()
                return None
            if sub == "COUPLING":
                if query:
                    return c["coup"]
                c["coup"] = arg_u
                return None
            if sub == "BANDWIDTH":
                if query:
                    return nr3(c["bw"])
                c["bw"] = {"FUL": 350e6, "TWO": 250e6, "TWE": 20e6}.get(arg_u[:3], 350e6)
                return None
            if sub == "INVERT":
                if query:
                    return str(c["inv"])
                c["inv"] = 1 if arg_u in ("ON", "1") else 0
                return None
            if sub == "PROBE:GAIN":
                if query:
                    return nr3(c["gain"])
                if not self.probe_settable:
                    self.err(222, "Data out of range; probe gain is set by the attached probe")
                    return None
                c["gain"] = num()
                return None
            if sub == "TERMINATION":
                return "1.0000E+06" if query else None
        if s == "HORIZONTAL:RECORDLENGTH":
            if query:
                return str(self.rl)
            self.rl = int(num())
            self.t_arm = self.now()
            return None
        if s == "HORIZONTAL:SCALE":
            if query:
                return nr3(self._effective_hscale())
            self.hscale = self._round_scale(num())
            self.t_arm = self.now()
            return None
        if s == "HORIZONTAL:POSITION":
            if query:
                return nr3(self.hpos)
            self.hpos = max(0.0, min(100.0, num()))
            return None
        if s == "HORIZONTAL:SAMPLERATE":
            return nr3(self.rl / (10.0 * self._effective_hscale()))
        if s == "HORIZONTAL:DELAY:MODE":
            return "0" if query else None
        if s == "DATA:ENCDG":
            if query:
                return self.data["enc"]
            self.data["enc"] = arg_u
            return None
        if s == "DATA:SOURCE":
            if query:
                return self.data["src"]
            self.data["src"] = arg_u
            return None
        if s == "DATA:START":
            if query:
                return str(self.data["start"])
            self.data["start"] = int(num())
            return None
        if s == "DATA:STOP":
            if query:
                return str(self.data["stop"])
            self.data["stop"] = int(num())
            return None
        if s == "WFMOUTPRE:BYT_NR":
            if query:
                return str(self.data["bytes"])
            self.data["bytes"] = int(num())
            return None
        if s.startswith("WFMOUTPRE:"):
            p = self.preamble(int(self.data["src"][2:]))
            return {"XINCR": nr3(p["xinc"]), "XZERO": nr3(p["xzero"]), "YMULT": nr3(p["ymult"]), "YOFF": nr3(p["yoff"]), "YZERO": nr3(p["yzero"]),
                    "NR_PT": str(p["nr"]), "PT_FMT": p["fmt"]}[s.split(":")[1]]
        if s == "CURVE":
            self.curve_requests += 1
            self.timeouts.append(self.cur_timeout)
            if self.data["stop"] < self.rl or self.data["start"] != 1:
                self.err(2200, "Waveform transfer range is shorter than the record")
            return self.curve(int(self.data["src"][2:]))
        if s == "TRIGGER":
            if arg_u.startswith("FORC"):
                self.t_arm = self.now() - 1.0 / self.acq_hz
            return None
        if s == "TRIGGER:STATE":
            return self.trigger_state()
        if s.startswith("TRIGGER:A:LEVEL:CH"):
            i = int(s[-1])
            if query:
                return nr3(self.trig["level"][i])
            self.trig["level"][i] = num()
            self.t_arm = self.now()
            return None
        if s.startswith("TRIGGER:A:UPPERTHRESHOLD:CH") or s.startswith("TRIGGER:A:LOWERTHRESHOLD:CH"):
            i = int(s[-1])
            d = self.trig["upper" if "UPPER" in s else "lower"]
            if query:
                return nr3(d[i])
            d[i] = num()
            return None
        simple = {"TRIGGER:A:MODE": "mode", "TRIGGER:A:TYPE": "type", "TRIGGER:A:EDGE:SOURCE": "src", "TRIGGER:A:EDGE:SLOPE": "slope",
                  "TRIGGER:A:PULSE:CLASS": "klass", "TRIGGER:A:PULSEWIDTH:SOURCE": "pw_src", "TRIGGER:A:PULSEWIDTH:POLARITY": "pw_pol",
                  "TRIGGER:A:PULSEWIDTH:WHEN": "pw_when", "TRIGGER:A:TRANSITION:SOURCE": "tr_src", "TRIGGER:A:TRANSITION:POLARITY": "tr_pol",
                  "TRIGGER:A:TRANSITION:WHEN": "tr_when"}
        if s in simple:
            k = simple[s]
            if query:
                return str(self.trig[k])
            self.trig[k] = {"EDG": "EDGE", "PULS": "PULSE", "WID": "WIDTH", "TRAN": "TRANSITION", "NORM": "NORMAL", "RIS": "RISE", "POS": "POSITIVE",
                            "NEG": "NEGATIVE", "MOR": "MORETHAN", "LES": "LESSTHAN", "SLO": "SLOWER", "FAS": "FASTER"}.get(arg_u[:4] if arg_u[:4] == "TRAN" else arg_u[:3], arg_u)
            if k in ("mode", "type", "slope"):
                self.trig[k] = {"AUTO": "AUTO", "NORMAL": "NORMAL", "EDGE": "EDGE", "PULSE": "PULSE", "RISE": "RISE", "FALL": "FALL"}.get(self.trig[k], self.trig[k])
            self.t_arm = self.now()
            return None
        if s == "TRIGGER:A:HOLDOFF:TIME":
            if query:
                return nr3(self.trig["holdoff"])
            self.trig["holdoff"] = num()
            return None
        if s == "TRIGGER:A:PULSEWIDTH:WIDTH":
            if query:
                return nr3(self.trig["pw_w"])
            self.trig["pw_w"] = num()
            return None
        if s == "TRIGGER:A:TRANSITION:DELTATIME":
            if query:
                return nr3(self.trig["tr_dt"])
            self.trig["tr_dt"] = num()
            return None
        if s == "MEASUREMENT:IMMED:SOURCE1":
            if query:
                return self.meas["src"]
            self.meas["src"] = arg_u
            return None
        if s == "MEASUREMENT:IMMED:TYPE":
            if query:
                return self.meas["type"]
            self.meas["type"] = {"FREQ": "FREQUENCY", "PERI": "PERIOD", "PK2P": "PK2PK", "AMPL": "AMPLITUDE", "MAXI": "MAXIMUM", "MINI": "MINIMUM",
                                 "PWID": "PWIDTH", "NWID": "NWIDTH", "POVE": "POVERSHOOT", "NOVE": "NOVERSHOOT", "CMEA": "CMEAN", "CRMS": "CRMS"}.get(arg_u[:4], arg_u)
            return None
        if s == "MEASUREMENT:IMMED:VALUE":
            return nr3(self.measure()[0])
        if s == "MEASUREMENT:IMMED:UNITS":
            return self.measure()[1]
        if s == "AUTOSET":
            for i in (1, 2):
                self.ch[i]["on"] = True
                self.ch[i]["pos"] = 0.0
            self.ch[1]["scale"], self.ch[2]["scale"] = 0.5, 0.2
            self.hscale = 4e-4
            self.trig.update(type="EDGE", mode="AUTO", src="CH1", slope="RISE")
            self.trig["level"][1] = 1.65
            self.t_arm = self.now()
            return None
        self.err(113, f"Undefined header; {s}", 32)
        return None

    def _effective_hscale(self) -> float:
        """The timebase limit of the record length: the sample rate cannot exceed ``max_rate``."""
        low = self.rl / (self.max_rate * 10.0)
        if self.hscale >= low * (1 - 1e-9):
            return self.hscale
        steps = sorted(m * 10 ** e for e in range(-10, 3) for m in (1, 2, 4))
        return next(x for x in steps if x >= low * (1 - 1e-9))

    cur_timeout = 0


class FakeInstrument:
    def __init__(self, dev: Optional[FakeTek], resource: str, idn: str = "") -> None:
        self.dev, self.resource, self.idn = dev, resource, idn
        self.timeout = 2000
        self.read_termination = None
        self.write_termination = None
        self.chunk_size = 20480
        self.closed = False
        self._answers: List[bytes] = []

    def _check(self) -> None:
        if self.closed:
            raise VisaIOError("invalid session", -1073807346)
        if self.dev is not None and self.dev.unplugged:
            raise VisaIOError("connection lost", VISA_CONN_LOST)

    def write(self, cmd: str) -> None:
        self._check()
        if self.dev is None:
            self._answers = [(self.idn + "\n").encode()] if cmd.strip().upper() == "*IDN?" else []
            return
        self.dev.cur_timeout = self.timeout
        answers = self.dev.execute(cmd)
        if len(answers) > 1 and not any(x.startswith(b"#") for x in answers):          # several queries answer in one message
            answers = [(";".join(x.decode().rstrip("\n") for x in answers) + "\n").encode()]
        self._answers = answers

    def read_raw(self, size=None) -> bytes:
        self._check()
        if self.dev is not None and self.dev.fail_timeout > 0:
            self.dev.fail_timeout -= 1
            raise VisaIOError("Timeout expired before operation completed", VISA_TIMEOUT)
        if not self._answers:
            raise VisaIOError("Timeout expired before operation completed", VISA_TIMEOUT)
        return self._answers.pop(0)

    def read(self) -> str:
        return self.read_raw().decode().rstrip("\n")

    def query(self, cmd: str) -> str:
        self.write(cmd)
        return self.read()

    def close(self) -> None:
        self.closed = True


class FakeResourceManager:
    def __init__(self, module: "FakePyvisa") -> None:
        self.m = module

    def list_resources(self):
        return tuple(self.m.resources)

    def open_resource(self, name: str):
        if name in self.m.broken:
            raise VisaIOError("Insufficient location information or the device or resource is not present in the system.", -1073807343)
        self.m.opened.append(name)
        if name == self.m.tek_resource:
            return FakeInstrument(self.m.tek, name)
        return FakeInstrument(None, name, self.m.others.get(name, ""))

    def close(self) -> None:
        pass


class FakePyvisa:
    """The part of ``pyvisa`` the driver uses."""

    def __init__(self, tek: Optional[FakeTek] = None, tek_resource: str = "USB0::0x0699::0x0410::C012345::INSTR", extra=(), others=None) -> None:
        self.tek, self.tek_resource = tek if tek is not None else FakeTek(), tek_resource
        self.resources = ["ASRL1::INSTR", "USB0::0x1AB1::0x04CE::DS1ZA2::INSTR", tek_resource, *extra]
        self.others = {"USB0::0x1AB1::0x04CE::DS1ZA2::INSTR": "RIGOL TECHNOLOGIES,DS1054Z,DS1ZA2,00.04.04"}
        self.others.update(others or {})
        self.broken: set = set()
        self.opened: List[str] = []
        self.backends: List[Optional[str]] = []
        self.fail_default_backend = False

    def ResourceManager(self, backend: Optional[str] = None):
        self.backends.append(backend)
        if backend is None and self.fail_default_backend:
            raise OSError("no VISA library found")
        return FakeResourceManager(self)
