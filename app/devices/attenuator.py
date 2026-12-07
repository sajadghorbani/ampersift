"""Mini-Circuits RC4DAT / RC8DAT multi-channel programmable attenuators (RC4DAT-6G-30 / -6G-60 / -6G-95 / -8G-95 / -8G-120H,
RC8DAT-8G-95) over Ethernet: 4 or 8 independent channels, 0-30 ... 0-120 dB in 0.25 dB (0.05 dB) steps.

Commands are HTTP GET requests whose path is the command and whose body is the reply (Mini-Circuits "Programmable Attenuators -
Programming Manual", RC4DAT & RC8DAT section 2.4; the same strings work over Telnet):

    :MN?                           -> MN=RC4DAT-6G-60        :SN?  -> SN=<serial>
    :ATT?                          -> "15.0 25.25 10.0 57.75" (one value per channel)
    :CHAN:2:SETATT:15.75           -> 1 (success) / 0 (failed or invalid)
    :CHAN:1:3:4:SETATT:10          -> 1                       (several channels to one value)
    :SetAttPerChan:1:10_2:20.5     -> 1                       (several channels to different values; "channel:dB" pairs joined by _)

The model is configured in the source (its channel count decides what is recorded) and read from the device when it connects: its
range and step then come from the model the device reports. The device's HTTP port is 80 by default and no password is needed
unless one was set on the device. Not tried on a real attenuator here.
"""
from __future__ import annotations

from typing import Dict, List, Tuple

from ..core.errors import DeviceProtocolError
from ..storage.series_stream import Channel
from .scpi_links import SimLink
from .specs import ATT_CHANNELS, KIND_ATT, AttModel, AttParams, att_model


class Rc4dat:
    kind = KIND_ATT
    CHANNELS = [Channel(f"CH{i}", "dB") for i in range(1, ATT_CHANNELS + 1)]            # the four channels of the commonest model

    @staticmethod
    def channels_for(params: AttParams) -> List[Channel]:
        """The channels a source with these parameters records (before it is connected)."""
        return [Channel(f"CH{i}", "dB") for i in range(1, att_model(params.model).channels + 1)]

    def __init__(self, link, params: AttParams) -> None:
        self.link, self.params = link, params
        self.info: Dict[str, str] = {}
        self.model: AttModel = att_model(params.model)           # replaced by the model the device reports when it connects
        self.count = self.model.channels                         # the channels the source records (fixed by the configured model)
        self._att: List[float] = [float("nan")] * self.count

    def channels(self) -> List[Channel]:
        return [Channel(f"CH{i}", "dB") for i in range(1, self.count + 1)]

    def open(self) -> None:
        self.link.open()
        try:
            model = self.link.query(":MN?").split("=", 1)[-1].strip()
            if "DAT" not in model.upper():
                raise DeviceProtocolError(f"{self.params.host} answered {model!r}, which is not a Mini-Circuits attenuator",
                                          hint="Check the IP address of the attenuator.")
            serial = self.link.query(":SN?").split("=", 1)[-1].strip()
            self.info = {"device": model, "serial": serial}
            seen = att_model(model)
            if seen.key == model.strip().lower():                 # a model of the family (in the table, or read from its name)
                if seen.channels != self.count:
                    raise DeviceProtocolError(
                        f"{model} has {seen.channels} channels but this source is set up for {self.count} ({self.model.label})",
                        hint="Choose the right model in the attenuator's settings (its channels are recorded under that model).")
                self.model = seen
            else:
                self.info["note"] = f"{model} is not a model this application knows: range and step are assumed from the configured {self.model.label}"
            self.info["range"] = f"0-{self.model.max_db:g} dB, {self.model.step_db:g} dB steps"
            self.read()
        except Exception:
            self.link.close()
            raise

    def close(self) -> None:
        self.link.close()

    def read(self) -> Tuple[float, ...]:
        parts = self.link.query(":ATT?").split()
        try:
            vals = [float(p) for p in parts[:self.count]]
        except ValueError:
            vals = []
        if len(vals) != self.count:
            raise DeviceProtocolError(f"Unexpected answer to :ATT?: {' '.join(parts)!r}")
        self._att = vals
        return tuple(vals)

    # ------------------------------------------------------------------ control (user actions only)
    def _check(self, db: float) -> float:
        if not 0.0 <= db <= self.model.max_db:
            raise DeviceProtocolError(f"{db:g} dB is outside 0-{self.model.max_db:g} dB")
        return self.model.snap(db)

    def set_attenuation(self, channel: int, db: float) -> float:
        if channel not in range(1, self.count + 1):
            raise DeviceProtocolError(f"channel {channel} does not exist (1-{self.count})")
        db = self._check(float(db))
        if self.link.query(f":CHAN:{channel}:SETATT:{db:g}").strip() != "1":
            raise DeviceProtocolError(f"The attenuator refused {db:g} dB on channel {channel}")
        self._att[channel - 1] = db
        return db

    def set_all(self, db: float) -> float:
        db = self._check(float(db))
        chans = ":".join(str(c) for c in range(1, self.count + 1))
        if self.link.query(f":CHAN:{chans}:SETATT:{db:g}").strip() != "1":
            raise DeviceProtocolError(f"The attenuator refused {db:g} dB")
        self._att = [db] * self.count
        return db

    def set_many(self, values: Dict[int, float]) -> Dict[int, float]:
        """Several channels to different values in one command (``:SetAttPerChan:1:10_2:20``); channels not named keep their value.
        A device that refuses the combined command gets one command per channel."""
        if not values:
            return {}
        snapped = {}
        for ch, db in values.items():
            if int(ch) not in range(1, self.count + 1):
                raise DeviceProtocolError(f"channel {ch} does not exist (1-{self.count})")
            snapped[int(ch)] = self._check(float(db))
        pairs = "_".join(f"{ch}:{db:g}" for ch, db in snapped.items())
        if self.link.query(f":SetAttPerChan:{pairs}").strip() != "1":
            for ch, db in snapped.items():
                self.set_attenuation(ch, db)
        else:
            for ch, db in snapped.items():
                self._att[ch - 1] = db
        return snapped

    def state(self) -> Dict[str, object]:
        return {"att": list(self._att), "channels": self.count, "max_db": self.model.max_db, "step_db": self.model.step_db,
                "model": self.model.label}


class SimAttLink(SimLink):
    """A simulated RC4DAT / RC8DAT (``model`` is the name it reports, default the RC4DAT-6G-95): its channels start at maximum
    attenuation; it answers the commands the driver sends and refuses values outside its range."""

    def __init__(self, seed: int = 1, model: str = "RC4DAT-6G-95") -> None:
        super().__init__(seed)
        self.model_name = model
        self.m = att_model(model)
        self.att = [self.m.max_db] * self.m.channels

    def _exec(self, cmd: str):
        c = cmd.strip()
        if c == ":MN?":
            return f"MN={self.model_name}"
        if c == ":SN?":
            return "SN=SIM0005"
        if c == ":ATT?":
            return " ".join(f"{a:.2f}" for a in self.att)
        if c.startswith(":CHAN:") and ":SETATT:" in c:
            chans, value = c[6:].split(":SETATT:")
            try:
                v = float(value)
                idx = [int(x) for x in chans.split(":")]
            except ValueError:
                return "0"
            if not 0.0 <= v <= self.m.max_db or any(i not in range(1, self.m.channels + 1) for i in idx):
                return "0"
            for i in idx:
                self.att[i - 1] = self.m.snap(v)
            return "1"
        if c.lower().startswith(":setattperchan:"):
            try:
                pairs = [p.split(":") for p in c[len(":SetAttPerChan:"):].split("_")]
                new = {int(ch): float(db) for ch, db in pairs}
            except ValueError:
                return "0"
            if any(i not in range(1, self.m.channels + 1) or not 0.0 <= v <= self.m.max_db for i, v in new.items()):
                return "0"
            for i, v in new.items():
                self.att[i - 1] = self.m.snap(v)
            return "1"
        return None
