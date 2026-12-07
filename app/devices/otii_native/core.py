"""Otii 3 core console client.

Speaks the line-based console protocol of ``otii_core.exe`` (Otii 3.5.5, API 5,
project format 14) over TCP.  The same protocol is used by the Otii 3 desktop
UI and the bundled ``otii_server.exe``.

Wire facts verified live against otii_core.exe 3.5.5:

- commands are newline-terminated UTF-8 text lines,
- responses are one JSON object per line followed by an optional raw binary
  frame (``minmax_view_binary`` / ``samples_view_binary`` + Float32 payload +
  one extra terminating ``\\n``),
- any command may be prefixed ``transaction <id> ``; the core answers with
  ``{"type":"transaction_done","data":{"id":"<id>"}}`` or
  ``{"type":"transaction_failed","data":{"id":"<id>","error":"..."}}``,
- core messages seen: actions, activities, alert, attributes, channel_stats,
  client_data, minmax_view(_binary), samples_view(_binary), digital_view,
  digital_view_events, devices, energy, log_view, machine, monitor, outline,
  preview, project, state_complete, transaction_done, transaction_failed,
  status, version.
"""
# otii3-note: stdlib only, no third-party dependencies
from __future__ import annotations

import atexit
import glob
import json
import os
import random
import socket
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

__all__ = [
    'CoreClient', 'Device', 'MeasurementSession', 'BatteryProfilerHandle',
    'BatteryScriptHandle', 'BatterySimulatorHandle', 'IVSimulatorHandle',
    'TransactionError', 'CoreProtocolError', 'launch_core', 'find_core_exe',
]

_CREATIONFLAGS = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0


class CoreProtocolError(Exception):
    pass


class TransactionError(CoreProtocolError):
    def __init__(self, tid, error):
        super().__init__('transaction %s failed: %s' % (tid, error))
        self.transaction_id = tid
        self.error = error


def _squirrel_core_exes(local_app_data: str) -> List[str]:
    """``otii_core.exe`` under the Squirrel per-user install, newest version first.

    The installer keeps each release in its own ``%LOCALAPPDATA%\\otii3\\app-<version>\\resources`` folder, so there is
    no fixed path to list."""
    if not local_app_data:
        return []

    def version_key(path: str):
        name = os.path.basename(os.path.dirname(os.path.dirname(path)))[len('app-'):]
        return tuple(int(part) if part.isdigit() else 0 for part in name.replace('-', '.').split('.'))

    found = glob.glob(os.path.join(glob.escape(local_app_data), 'otii3', 'app-*', 'resources', 'otii_core.exe'))
    return sorted(found, key=version_key, reverse=True)


def find_core_exe(extra_hints: Sequence[str] = ()) -> Optional[str]:
    """Locate ``otii_core.exe``. Order: ``OTII_CORE_EXE`` env; hints; the
    install directory of the sibling download bundle; common install paths,
    including the Squirrel per-user install (``%LOCALAPPDATA%\\otii3\\app-<version>``)."""
    env = os.environ.get('OTII_CORE_EXE')
    if env:
        return env
    cands: List[str] = list(extra_hints)
    here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    cands.append(os.path.join(here, 'resources', 'otii_core.exe'))
    la = os.environ.get('LOCALAPPDATA', '')
    cands += [
        r'C:\Program Files\Qoitech\Otii 3\resources\otii_core.exe',
        r'C:\Program Files\Qoitech\Otii 3\otii_core.exe',
        os.path.join(la, 'Programs', 'Qoitech Otii 3', 'resources', 'otii_core.exe'),
        os.path.join(la, 'otii3', 'resources', 'otii_core.exe'),
        r'C:\Program Files\Qoitech\Otii\resources\otii_core.exe',
    ]
    cands += _squirrel_core_exes(la)
    for c in cands:
        if os.path.isfile(c):
            return c
    return None


def _free_port() -> int:
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _killpid(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            proc.kill()
        except Exception:
            pass


class _Txn:
    def __init__(self):
        self.event = threading.Event()
        self.failed: Optional[str] = None
        self.done: bool = False


CHANNEL_DISPLAY = {
    # renderer module measurementNames map (UI display labels)
    'mc': 'Main current', 'mv': 'Main voltage', 'mp': 'Main power',
    'ac': 'ADC current', 'av': 'ADC voltage', 'ap': 'ADC power',
    'sn': 'Sense- voltage', 'sp': 'Sense+ voltage', 'vb': 'VBUS',
    'vj': 'DC-jack', 'tp': 'Temperature', 'tm': 'Temperature MCU',
    'gpi1': 'GPI 1', 'gpi2': 'GPI 2', 'rx': 'UART log',
    # simulator extended channels (no UI entry; names inferred)
    'ec': 'Exp current', 'ev': 'Exp voltage', 'ep': 'Exp power',
}


class CoreClient:
    """Console client for ``otii_core.exe`` (and any other Otii 3 core)."""

    def __init__(self):
        self.sock: Optional[socket.socket] = None
        self._buf = b''
        self._bin_pending = 0
        self._bin_parts: List[bytes] = []
        self._bin_meta: Optional[dict] = None
        self._tid = 500
        self._tid_lock = threading.Lock()
        self._txn_waiters: Dict[str, _Txn] = {}
        self._handlers: List[Callable[[dict], Any]] = []
        self._state_event = threading.Event()
        self._state_rev = 0
        self.stop = threading.Event()
        self._rx_thread: Optional[threading.Thread] = None
        # live state
        self.version: Optional[dict] = None
        self.machine: dict = {}
        self.name = 'python-otii3'
        self.monitor_rate = 2
        self.devices: Dict[str, dict] = {}
        self.project: dict = {}
        self.activities: Dict[str, dict] = {}
        self.actions: List[str] = []
        self.attributes: dict = {}
        self.client_data: dict = {}
        self.alerts: List[dict] = []
        self.status: dict = {}
        self.outline: dict = {}
        self.monitor: Dict[str, Dict[Any, Any]] = {}
        self.binary_frames: List[Tuple[dict, bytes]] = []
        self.is_recording = False
        self.log_file: Optional[str] = None
        self._log_fh = None
        self._log_fh_path: Optional[str] = None

    # ------------------------------------------------------------- lifecycle
    def connect(self, host='127.0.0.1', port=1905, name=None, monitor_rate=None,
                timeout=12.0) -> 'CoreClient':
        deadline = time.time() + timeout
        err = None
        while time.time() < deadline and self.sock is None:
            try:
                self.sock = socket.create_connection((host, port), timeout=3.0)
            except OSError as e:
                err = e
                time.sleep(0.3)
        if self.sock is None:
            raise CoreProtocolError('cannot connect to core %s:%d (%s)' % (host, port, err))
        if name:
            self.name = name
        if monitor_rate is not None:
            self.monitor_rate = monitor_rate
        self.sock.settimeout(0.2)
        self._rx_thread = threading.Thread(target=self._rx_loop, daemon=True,
                                           name='otii3-console-rx')
        self._rx_thread.start()
        # handshake exactly as the Otii 3 renderer does
        self.raw('version')
        self.raw('session listen state')
        self.raw('session listen monitor')
        self.raw('session listen alerts')
        self.raw('monitor rate %d' % self.monitor_rate)
        self.raw('session visibility filter ')
        self.raw('session name %s' % self.name)
        self.raw('session binary')
        # the UI's connected() does exactly this (module order):
        #   selection add mainselection / selection add projectselection /
        #   selection projectselection project / viewport auto.
        # These are fire-and-forget commands (no transaction ack).
        self.raw('selection add mainselection')
        self.raw('selection add projectselection')
        self.raw('selection projectselection project')
        self.raw('viewport auto')
        self._state_event.wait(6.0)
        return self

    def close(self):
        self.stop.set()
        fh, self._log_fh = self._log_fh, None
        if fh is not None:
            try:
                fh.close()
            except (OSError, ValueError):
                pass
        s = self.sock
        self.sock = None
        if s is not None:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ------------------------------------------------------------ low level
    def raw(self, line: str) -> str:
        """Send one line (no transaction bookkeeping)."""
        if self.sock is None:
            raise CoreProtocolError('not connected')
        data = line.rstrip('\n') + '\n'
        self.sock.sendall(data.encode('utf-8'))
        self._log('C->  ' + line)
        return line

    def txn(self, cmd: str, timeout: float = 10.0, **_ignored) -> bool:
        """Send ``transaction <n> <cmd>`` and block for its ack."""
        with self._tid_lock:
            self._tid += 1
            tid = str(self._tid)
        w = _Txn()
        self._txn_waiters[tid] = w
        self.raw('transaction %s %s' % (tid, cmd))
        if not w.event.wait(timeout):
            self._txn_waiters.pop(tid, None)
            raise CoreProtocolError('transaction %s timed out (%r)' % (tid, cmd))
        self._txn_waiters.pop(tid, None)
        if w.failed is not None:
            raise TransactionError(tid, w.failed)
        return True

    def add_handler(self, fn: Callable[[dict], Any]):
        self._handlers.append(fn)

    def remove_handler(self, fn: Callable[[dict], Any]):
        if fn in self._handlers:
            self._handlers.remove(fn)

    def _log(self, text: str):
        if self.log_file:
            try:
                fh = self._log_fh
                if fh is None or self._log_fh_path != self.log_file:     # one handle, not an open()/close() per message
                    if fh is not None:
                        fh.close()
                    fh = self._log_fh = open(self.log_file, 'a', encoding='utf-8', buffering=1)
                    self._log_fh_path = self.log_file
                fh.write(text + '\n')
            except (OSError, ValueError):
                self._log_fh = None

    # -------------------------------------------------------------- rx pump
    def _rx_loop(self):
        sock = self.sock
        while not self.stop.is_set() and sock is not None:
            try:
                chunk = sock.recv(262144)
            except socket.timeout:
                continue
            except OSError:
                break
            if not chunk:
                break
            self._buf += chunk
            self._consume_buf()
        self.stop.set()

    def _consume_buf(self):
        # Index-based parse: slicing the remainder off the front per line is O(n^2) for a chunk holding many messages.
        buf = self._buf
        pos, n = 0, len(buf)
        try:
            while pos < n:
                if self._bin_pending:
                    take = min(self._bin_pending, n - pos)
                    self._bin_parts.append(buf[pos:pos + take])      # a frame can span several reads: keep every part
                    pos += take
                    self._bin_pending -= take
                    if self._bin_pending == 0:
                        payload = b''.join(self._bin_parts)
                        self._bin_parts = []
                        msg = dict(self._bin_meta or {})
                        msg['_binary'] = payload
                        self._bin_meta = None
                        self.binary_frames.append((msg, payload))
                        del self.binary_frames[:-64]                 # (was unbounded: every frame ever received was kept)
                        self._dispatch(msg)
                        if pos < n and buf[pos] == 0x0A:
                            pos += 1
                    continue
                nl = buf.find(b'\n', pos)
                if nl < 0:
                    if n - pos > 8_000_000:
                        pos = n   # safety valve
                    break
                raw = buf[pos:nl]
                pos = nl + 1
                text = raw.decode('utf-8', 'replace').strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except ValueError:
                    self._log('S->?? ' + text[:200])
                    continue
                t = msg.get('type')
                if t in ('minmax_view_binary', 'samples_view_binary'):
                    size = ((msg.get('data') or {}).get('data') or {}).get('size')
                    if size:
                        self._bin_pending = int(size)
                        self._bin_parts = []
                        self._bin_meta = msg
                        continue
                    # some views announce zero size: fall through as normal msg
                self._dispatch(msg)
        finally:
            self._buf = buf[pos:]

    def _dispatch(self, msg: dict):
        t = msg.get('type')
        d = msg.get('data')
        if t == 'version':
            self.version = d
        elif t == 'machine':
            self.machine = d
        elif t == 'devices' and isinstance(d, list):
            for dev in d:
                self.devices[dev.get('id')] = dev
        elif t == 'project' and isinstance(d, dict):
            self.project = d
        elif t == 'activities' and isinstance(d, list):
            for a in d:
                self.activities[a.get('type', '?') + ':' + str(a.get('id', '?'))] = a
        elif t == 'alert':
            self.alerts.append(d)
        elif t == 'attributes':
            self.attributes = d or {}
        elif t == 'client_data':
            self.client_data = d or {}
        elif t == 'monitor' and isinstance(d, dict):
            vals = d.get('channels') or []
            perdev = self.monitor.setdefault(d.get('device_id'), {})
            for i in range(0, len(vals) - 1, 2):
                perdev[vals[i]] = vals[i + 1]
        elif t == 'status':
            self.status = d or {}
            self.is_recording = bool((d or {}).get('is_recording'))
        elif t == 'outline':
            self.outline = d or {}
        elif t == 'state_complete':
            self._state_rev += 1
            self._state_event.set()
        elif t == 'transaction_done':
            w = self._txn_waiters.get(str((d or {}).get('id')))
            if w:
                w.done = True
                w.event.set()
        elif t == 'transaction_failed':
            w = self._txn_waiters.get(str((d or {}).get('id')))
            if w:
                w.failed = (d or {}).get('error')
                w.event.set()
        # ampersift: the upstream line json-dumps the whole message, which raises on the raw bytes carried by the
        # samples_view_binary / minmax_view_binary frames (that path is unexercised upstream). Keep the bytes out.
        try:
            self._log('S->  ' + json.dumps({k: v for k, v in msg.items() if k != '_binary'})[:500])
        except (TypeError, ValueError):
            self._log('S->  <binary frame, %d bytes>' % len(msg.get('_binary') or b''))
        for h in list(self._handlers):
            try:
                h(msg)
            except Exception:
                pass

    # ------------------------------------------------------------ state API
    def wait_state(self, timeout=3.0, idle_only=True) -> dict:
        """Wait for a state_complete after now and return the snapshot."""
        rev = self._state_rev
        deadline = time.time() + timeout
        while time.time() < deadline and self._state_rev <= rev:
            time.sleep(0.05)
        return self.snapshot()

    def snapshot(self) -> dict:
        return {
            'version': self.version,
            'devices': dict(self.devices),
            'project': self.project,
            'activities': dict(self.activities),
            'monitor': dict(self.monitor),
            'alerts': list(self.alerts),
            'status': self.status,
            'is_recording': self.is_recording,
        }

    def wait_for(self, predicate: Callable[['CoreClient'], bool], timeout=10.0,
                 poll=0.1) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate(self):
                return True
            time.sleep(poll)
        return bool(predicate(self))

    # -------------------------------------------------------------- devices
    def get_device(self, key) -> Optional['Device']:
        for dev in self.devices.values():
            if key in (dev.get('id'), dev.get('hw_id'), dev.get('hw_path')):
                return Device(self, dev)
        return None

    def wait_device(self, hw_id, timeout=10.0) -> Optional['Device']:
        self.wait_for(lambda c: c.get_device(hw_id) is not None, timeout)
        return self.get_device(hw_id)

    def devices_by_type(self, dtype: str) -> List['Device']:
        return [Device(self, d) for d in self.devices.values() if d.get('type') == dtype]

    def simulator_devices(self) -> List['Device']:
        return self.devices_by_type('Simulator')

    def device_add(self, hw_id, timeout=8.0, settle=0.25) -> 'Device':
        try:
            self.txn('device add %s' % hw_id, timeout=timeout)
        except TransactionError as e:
            if 'already assigned' not in str(e.error):
                raise
        # ampersift: upstream waits up to 3 s here for a `state_complete` the core never sends for a device add (the
        # transaction ack is the authoritative completion signal), so the full timeout was always burned.  The device
        # is normally already enumerated; a bounded settle leaves room for a real state push if one arrives.
        self.wait_state(timeout=settle)
        dev = self.get_device(hw_id)
        if dev is None:
            dev = self.wait_device(hw_id, timeout=5.0)
        if dev is None:
            raise CoreProtocolError('device add %r: no device appeared' % hw_id)
        return dev

    def device_rm(self, dev) -> None:
        self.raw('device rm %s' % self._devid(dev))

    def device_assign(self, dev, project_id) -> None:
        self.raw('device assign %s %s' % (self._devid(dev), project_id))

    def device_attach(self, dev_from, dev_to) -> None:
        """Merge a detached copy back onto the project copy (UI ' reconnect')."""
        self.raw('device attach %s %s' % (self._devid(dev_from), self._devid(dev_to)))

    @staticmethod
    def _devid(dev) -> str:
        return dev.id if isinstance(dev, Device) else str(dev)

    def activity(self, atype: str, device_id=None) -> Optional[dict]:
        """Find an activity entry by type (and optionally device)."""
        for key, a in self.activities.items():
            if not key.startswith(atype + ':'):
                continue
            if device_id is not None:
                devs = a.get('devices') or []
                if a.get('device') == device_id or any(
                        (dd.get('device') if isinstance(dd, dict) else dd) == device_id
                        for dd in devs):
                    return a
            return a
        return None

    # ------------------------------------------------------------- selection
    def add_selection(self, name: str) -> None:
        self.raw('selection add %s' % name)

    def select(self, name: str, what='project', range_us=None) -> None:
        """what: 'project' | 'viewport' | 'range'."""
        if what == 'range':
            a, b = range_us or (0, 0)
            self.raw('selection %s range %d %d' % (name, int(a), int(b)))
        else:
            self.raw('selection %s %s' % (name, what))

    # -------------------------------------------------------------- session
    def set_client_data(self, key, value) -> None:
        self.txn('client_data set %s "%s"'
                 % (key, json.dumps(value).replace('"', '\\"')))

    def set_attribute(self, key, sub, value) -> None:
        self.raw('attributes set %s %s "%s"'
                 % (key, sub, json.dumps(value).replace('"', '\\"')))

    def session(self, cmd: str) -> None:
        self.raw('session %s' % cmd)

    def new_session(self, device, channel_names=('mc',)) -> 'MeasurementSession':
        return MeasurementSession(self, device, channel_names)

    def battery_profiler(self) -> 'BatteryProfilerHandle':
        return BatteryProfilerHandle(self)

    def battery_script(self) -> 'BatteryScriptHandle':
        return BatteryScriptHandle(self)

    def battery_simulator(self, device) -> 'BatterySimulatorHandle':
        return BatterySimulatorHandle(self, self._devid(device))

    def iv_simulator(self, device) -> 'IVSimulatorHandle':
        return IVSimulatorHandle(self, self._devid(device))


class Device:
    """View of one device (Arc / Ace / Simulator / Uart / ArcText / ArcDfu)."""

    def __init__(self, client: CoreClient, meta: dict):
        self.client = client
        self.id = meta.get('id')
        self._channels_by_name: Dict[str, dict] = {}
        self._apply(meta)

    def _apply(self, meta: dict):
        self.meta = meta
        self.type = meta.get('type')
        self.hw_id = meta.get('hw_id')
        self.hw_path = meta.get('hw_path')
        self.hw_type = meta.get('hw_type')
        self.status = meta.get('status')
        self.capabilities = list(meta.get('capabilities') or [])
        settings = meta.get('settings') or {}
        self.properties = dict(settings.get('properties') or {})
        self.property_attributes = dict(settings.get('attributes') or {})
        state = meta.get('state') or {}
        self.state_properties = dict(state.get('properties') or {})
        self.state_attributes = dict(state.get('attributes') or {})
        channels = meta.get('channels') or {}
        self._channels_by_name = {}
        for group in tuple(channels.get('outputs') or ()) + tuple(channels.get('inputs') or ()):
            self._channels_by_name[group.get('name')] = group
        self.associated_uart = meta.get('associated_uart')

    def refresh(self) -> 'Device':
        meta = self.client.devices.get(self.id)
        if meta is not None:
            self._apply(meta)
        return self

    # ---- introspection
    def channel(self, name: str) -> Optional[dict]:
        return self._channels_by_name.get(name)

    def channel_names(self) -> List[str]:
        return list(self._channels_by_name)

    def channel_id(self, name: str):
        ch = self.channel(name)
        return None if ch is None else ch.get('id')

    def property_range(self, name: str):
        a = (self.property_attributes.get(name) or {}).get('range')
        if a and 'min' in a:
            return (a['min'], a['max'])
        return None

    def has_capability(self, name: str) -> bool:
        return name in self.capabilities

    # ---- commands (fire and forget)
    def raw_cmd(self, sub: str) -> None:
        self.client.raw('device %s %s' % (self.id, sub))

    # ---- powers / properties:  console set_* uses SI floats (V, A, ohm)
    def set_float(self, prop: str, value: float) -> None:
        self.raw_cmd('set_float %s %r' % (prop, float(value)))

    def set_bool(self, prop: str, on: bool) -> None:
        self.raw_cmd('set_bool %s %s' % (prop, 'on' if on else 'off'))

    def set_string(self, prop: str, value: str) -> None:
        value = str(value).replace('"', '\\"')
        self.raw_cmd('set_string %s "%s"' % (prop, value))

    def set_int(self, prop: str, value: int) -> None:
        self.raw_cmd('set_int %s %d' % (prop, int(value)))

    def set_int_vec(self, prop: str, values) -> None:
        self.raw_cmd('set_int_vec %s [%s]' % (prop, ','.join(str(v) for v in values)))

    def set_name(self, name: str) -> None:
        self.set_string('name', name)

    @property
    def main_voltage(self):
        return self.properties.get('mainvolt')

    @main_voltage.setter
    def main_voltage(self, volts: float):
        self.set_float('mainvolt', volts)

    @property
    def max_current(self):
        return self.properties.get('maxcur')

    @max_current.setter
    def max_current(self, amps: float):
        self.set_float('maxcur', amps)

    @property
    def main_on(self):
        return self.state_properties.get('main')

    @main_on.setter
    def main_on(self, on: bool):
        self.set_bool('main', on)

    @property
    def exp_voltage(self):
        return self.properties.get('expvolt')

    @exp_voltage.setter
    def exp_voltage(self, volts: float):
        self.set_float('expvolt', volts)

    @property
    def expout_voltage(self):
        return self.properties.get('expoutvolt')

    @expout_voltage.setter
    def expout_voltage(self, volts: float):
        self.set_float('expoutvolt', volts)

    @property
    def adc_resistor(self):
        return self.properties.get('adcres')

    @adc_resistor.setter
    def adc_resistor(self, ohms: float):
        self.set_float('adcres', ohms)

    @property
    def use_4wire(self):
        return self.properties.get('4wire')

    @use_4wire.setter
    def use_4wire(self, on: bool):
        self.set_bool('4wire', on)

    @property
    def highrange(self):
        return self.properties.get('highrange')

    @highrange.setter
    def highrange(self, on: bool):
        self.set_bool('highrange', on)

    @property
    def main_speed_mode(self):
        return self.properties.get('mainsrccurrmode')

    @main_speed_mode.setter
    def main_speed_mode(self, mode: str):
        self.set_string('mainsrccurrmode', str(mode))

    @property
    def power_regulation(self):
        return self.properties.get('pwrreg')

    @power_regulation.setter
    def power_regulation(self, mode: str):
        self.set_string('pwrreg', str(mode))

    @property
    def baudrate(self):
        return self.properties.get('baudrate')

    @baudrate.setter
    def baudrate(self, baud: int):
        self.set_int('baudrate', int(baud))

    def set_gpo(self, index: int, on: bool) -> None:
        self.set_bool('gpo%d' % index, on)

    def uart_enable(self) -> None:
        self.set_bool('uart', True)

    def source_current_limit_enabled(self, on: bool) -> None:
        self.raw_cmd('srccurlimit %s' % ('on' if on else 'off'))

    def set_offline_license(self, blob_b64: str) -> None:
        self.set_string('ols', blob_b64)

    def write_tx(self, data) -> None:
        """Send bytes over the UART: device <id> write_byte_vec tx [b, b, ...]"""
        if isinstance(data, str):
            data = data.encode()
        self.raw_cmd('write_byte_vec tx [%s]' % ','.join(str(b) for b in bytes(data)))

    # ---- lifecycle
    def commit(self, timeout: float = 15.0) -> None:
        self.txn_cmd('commit', timeout=timeout)

    def calibrate(self, timeout: float = 120.0) -> None:
        self.txn_cmd('calibrate', timeout=timeout)

    def upgrade_firmware(self, package_path: str, timeout: float = 900.0) -> None:
        """Upload a 'Qoitech ... firmware package' to the device.

        Verified on a real Arc: send the path BARE — surrounding
        quote characters break the core's file-size precheck
        (``WARN async: post failed - file_size: unknown error:
        "\"...bin\"\"``) after which the transaction is never answered.
        The upgrade transaction does not complete even on success
        (OTII3_PROTOCOL.md §11); track the device list with
        :meth:`wait_device_gone` / :meth:`wait_device_back` instead.
        (Paths without spaces were verified; for spaced paths copy the
        package to a plain path first.)"""
        self.txn_cmd('upgrade_firmware %s' % str(package_path), timeout=timeout)

    def txn_cmd(self, sub: str, timeout: float = 15.0) -> bool:
        return self.client.txn('device %s %s' % (self.id, sub), timeout=timeout)

    # ---- monitor
    def monitor_value(self, channel_name: str):
        ch = self.channel(channel_name)
        vals = self.client.monitor.get(self.id) or {}
        if ch is None:
            return vals.get(channel_name)  # allow raw ids too
        return vals.get(ch.get('id'))

    def monitor_all(self) -> Dict[str, Any]:
        """channel name -> latest monitored value (booleans for digital)."""
        vals = self.client.monitor.get(self.id) or {}
        out = {}
        for name, ch in self._channels_by_name.items():
            out[name] = vals.get(ch.get('id'))
        return out

    def __repr__(self):
        return '<Device %s hw=%r status=%s>' % (self.type, self.hw_id, self.status)


class MeasurementSession:
    """Measurement + recording workflow on one device.

    Channel uses NAME ('mc', 'mv', 'mp', 'ac', 'av', 'ap', ...) exactly as the
    UI does.  `measurement add <device> <name>` is fire&forget-acknowledged via
    transaction; the 'visible' attribute makes it appear in the project.
    """

    def __init__(self, client: CoreClient, device, channel_names: Sequence[str],
                 name: str = 'otii3', color_index: int = 2, visible: bool = True,
                 auto_power_companion: bool = True):
        self.client = client
        self.dev = device if isinstance(device, Device) else client.get_device(device)
        if self.dev is None:
            raise CoreProtocolError('unknown device %r' % (device,))
        self.device_id = self.dev.id
        self.base_names: List[str] = list(channel_names)
        self.name = name
        self.color_index = color_index
        self.visible = visible
        self.auto_power_companion = auto_power_companion
        self.measurement_ids: List[str] = []       # uuids in add order
        self.measurement_names: List[str] = []     # raw '<id>:<channel>' pairs
        self.measurement_pairs: List[tuple] = []   # (id, channel, is_companion)
        self.recording_id: Optional[str] = None

    def _wait_project(self, timeout=2.5):
        rev = self.client._state_rev
        deadline = time.time() + timeout
        while time.time() < deadline and self.client._state_rev <= rev:
            time.sleep(0.05)

    def _wait_measurement(self, channel, before, timeout=2.5, poll=0.02) -> Optional[dict]:
        """Return the project entry a ``measurement add`` just created (or ``None`` on timeout).

        ampersift: upstream sleeps a fixed ``_wait_project`` (2.5 s) after each add, but the core pushes no
        ``state_complete`` for a measurement add, so that padding always ran in full (5 s for ``mc`` + its power
        companion).  The project reflects the new measurement within microseconds of the transaction ack, so poll for
        the concrete entry instead."""
        deadline = time.time() + timeout
        while True:
            for m in self.client.project.get('measurements') or []:
                if m.get('id') in before:
                    continue
                src = m.get('source') or {}
                if src.get('device') == self.device_id and src.get('name') == channel:
                    return m
            if time.time() >= deadline:
                return None
            time.sleep(poll)

    def add_measurements(self) -> 'MeasurementSession':
        """`measurement add <devid> <channel>` per channel.

        Auto power companions (mc->mp, ac->ap) are added exactly like the UI:
        INVISIBLE (``measurement.visible false``).  A *visible* mp corrupts
        later `project export` ('failed to change project')."""
        names = list(self.base_names)
        companions = set()
        if self.auto_power_companion:
            extra = {'mc': 'mp', 'ac': 'ap'}
            extra_names = [extra.get(n) for n in names if extra.get(n)]
            companions = {n for n in extra_names if n not in self.base_names}
            names += extra_names
        for ch in names:
            before = {m.get('id') for m in self.client.project.get('measurements') or []}
            visible = (ch not in companions) and self.visible
            self.client.txn('measurement add %s %s attributes: measurement.visible %s'
                            % (self.device_id, ch, 'true' if visible else 'false'))
            m = self._wait_measurement(ch, before)
            if m is not None:
                self.measurement_ids.append(m['id'])
                self.measurement_names.append('%s:%s' % (m['id'], ch))
                self.measurement_pairs.append((m['id'], ch, ch in companions))
        return self

    def arm(self, on: bool = True) -> 'MeasurementSession':
        verb = 'arm' if on else 'unarm'
        for mid in list(self.measurement_ids):
            self.client.txn('measurement %s %s' % (verb, mid))
        return self

    def set_sample_rate(self, rate: int, measurement_id=None) -> 'MeasurementSession':
        """Set samples/s for one (or the first) measurement."""
        mid = measurement_id or (self.measurement_ids[0] if self.measurement_ids else None)
        if mid:
            self.client.txn('measurement %s set_sample_rate %d' % (mid, int(rate)))
        return self

    def list_sample_rates(self, channel_name='mc') -> List[int]:
        ch = self.dev.channel(channel_name)
        return list((ch or {}).get('supported_sample_rates') or [])

    def start(self, timeout: float = 20.0) -> 'MeasurementSession':
        attrs = ('attributes: recording.colorIndex %d recording.name "%s" '
                 'recording.visible %s') % (self.color_index, self.name,
                                            'true' if self.visible else 'false')
        self.client.txn('recording start %s' % attrs, timeout=timeout)
        deadline = time.time() + 3.0
        while time.time() < deadline and self.recording_id is None:
            recs = (self.client.project or {}).get('recordings') or []
            ids = [r.get('id') for r in recs if isinstance(r, dict)]
            if ids:
                self.recording_id = ids[-1]
                break
            time.sleep(0.02)
        # ampersift: upstream ends with a fixed 1 s `_wait_project`.  Return as soon as the recording's range is
        # published instead - it is what the live sample window needs - so nothing is burned when it is already there.
        deadline = time.time() + 1.0
        while time.time() < deadline:
            done = False
            for state in (self.client.project, self.client.outline):
                for r in (state or {}).get('recordings') or []:
                    if (isinstance(r, dict) and r.get('id') == self.recording_id
                            and (r.get('range') or {}).get('to') is not None):
                        done = True
                        break
                if done:
                    break
            if done:
                break
            time.sleep(0.02)
        return self

    def stop(self, timeout: float = 30.0) -> 'MeasurementSession':
        if self.client.is_recording:
            self.client.txn('recording stop', timeout=timeout)
        # ampersift: return once the core reports the stop instead of sleeping a fixed 1.5 s (unchanged on timeout).
        deadline = time.time() + 1.5
        while time.time() < deadline and self.client.is_recording:
            time.sleep(0.02)
        return self

    def wait(self, seconds: float) -> 'MeasurementSession':
        end = time.time() + seconds
        while time.time() < end:
            time.sleep(0.25)
        return self

    def active_recording(self) -> Optional[str]:
        return self.client.status.get('active_recording') if self.client.status else None

    def recordings(self) -> List[dict]:
        """Active + finished recordings (project state, then outline)."""
        recs = list((self.client.project or {}).get('recordings') or [])
        if not recs:
            recs = list((self.client.outline or {}).get('recordings') or [])
        return recs

    def export_csv(self, folder: str, columns: Sequence[str] = ('relative',),
                   selection: str = 'projectselection', timeout: float = 120.0) -> bool:
        """CSV export, mirroring the exact UI syntax::

            project export <selection> "<folder>" columns: <cols>
            recordings: <ids> measurements: "<id>:<Display name>" ...
            energies: "<id>:<Energy name>" ...

        Wire rules (verified live against core 3.5.5):

        - the display name of a pair BECOMES the CSV file/column name
          ("Main current - default simulator.csv"); the UI composes
          ``<Channel display name> - <device name>`` (CHANNEL_DISPLAY map),
        - the companion power measurement (invisible ``mp``/``ap`` added with
          ``mc``/``ac``) must NOT be listed under ``measurements:`` (core
          answers "failed to change project"); it goes under ``energies:``
          ("power" renamed to "energy"), exactly like the UI,
        - ``selection`` names a selection object on the core:
          ``projectselection`` (created at connect with ``selection ... project``)
          exports the whole project; the UI's "Export selection" variant uses
          ``mainselection`` scoped by ``selection mainselection range <us> <us>``,
        - the output folder must be empty/non-existent (UI ensureEmptyDir)."""
        if not os.path.isdir(folder):
            os.makedirs(folder, exist_ok=True)
        else:
            for f in os.listdir(folder):
                p = os.path.join(folder, f)
                os.remove(p) if os.path.isfile(p) else None
        cols = ' '.join(list(columns)) if columns else ''
        recs = ' '.join(self._rec_ids()) or ''
        dev_name = (self.dev.refresh().properties or {}).get('name') or ''
        mains, companions = [], []
        for mid, ch, comp in self.measurement_pairs:
            label = '%s - %s' % (CHANNEL_DISPLAY.get(ch, ch), dev_name)
            if comp:
                companions.append((mid, label.replace('power', 'energy')))
            else:
                mains.append((mid, label))
        mseg = ' '.join('"%s:%s"' % (i, n) for i, n in mains)
        eseg = ' '.join('"%s:%s"' % (i, n) for i, n in companions)
        cmd = ('project export %s "%s" columns: %s recordings: %s '
               'measurements: %s energies: %s'
               % (selection, folder, cols, recs, mseg, eseg))
        self.client.txn(cmd, timeout=timeout)
        return os.path.isdir(folder) and bool(os.listdir(folder))

    def _ensure_selection(self, name: str) -> None:
        """Create + scope the selection so ``project export <name>`` works
        (core answers 'could not find selection <name>' otherwise).  Both
        commands are fire-and-forget on the wire (no transaction ack)."""
        self.client.raw('selection add %s' % name)
        self.client.raw('selection %s project' % name)

    def _rec_ids(self) -> List[str]:
        recs = self.recordings()
        if self.recording_id:
            ids = [r.get('id') for r in recs if isinstance(r, dict)]
            if self.recording_id in ids:
                return [self.recording_id]
            return [self.recording_id]
        return [r.get('id') for r in recs if isinstance(r, dict)]

    def export_paths(self, folder: str) -> List[str]:
        return [os.path.join(folder, n) for n in sorted(os.listdir(folder))] \
            if os.path.isdir(folder) else []


class BatteryProfilerHandle:
    """`battery_profiler` activity driver.

    Wire facts (UI module + live): ALL battery_profiler verbs are
    *fire-and-forget* (no transaction ack): `add <devid>` / `rm <devid>` /
    `set_script <json>` / `start [record attributes: ...]` / `stop`.
    Per-agent export is transactional: `battery_profiler <agentId> export
    "<folder>"`.  The agent id is the id of the battery_profiler activity
    entry (arrives via the `activities` message).
    """

    def __init__(self, client: CoreClient):
        self.client = client

    def add_device(self, device) -> None:
        self.client.raw('battery_profiler add %s'
                        % (device if isinstance(device, str) else device.id))

    def remove_device(self, device) -> None:
        self.client.raw('battery_profiler rm %s'
                        % (device if isinstance(device, str) else device.id))

    def set_script(self, script: dict) -> None:
        self.client.raw('battery_profiler set_script %s' % json.dumps(script, separators=(',', ':')))

    def start(self, create_recording=False, name='battery_profile',
              color_index=1) -> None:
        cmd = 'battery_profiler start'
        if create_recording:
            cmd += ' record attributes: recording.colorIndex %d recording.name "%s" recording.visible true' % (
                color_index, name)
        self.client.raw(cmd)

    def stop(self) -> None:
        self.client.raw('battery_profiler stop')

    def status(self, device_id=None) -> Optional[str]:
        a = self.client.activity('battery_profiler', device_id)
        return a.get('status') if a else None

    def wait_for_status(self, statuses, device_id=None, timeout=180.0,
                        poll=0.5) -> Optional[str]:
        statuses = {statuses} if isinstance(statuses, str) else set(statuses)
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            last = self.status(device_id)
            if last in statuses:
                return last
            time.sleep(poll)
        return last

    def agent_id(self, device_id=None) -> Optional[str]:
        a = self.client.activity('battery_profiler', device_id)
        return a.get('id') if a else None

    def export(self, folder: str, device_id=None, timeout=60.0) -> bool:
        agent = self.agent_id(device_id)
        if agent is None:
            raise CoreProtocolError('no battery_profiler activity yet')
        if not os.path.isdir(folder):
            os.makedirs(folder, exist_ok=True)
        try:
            self.client.txn('battery_profiler %s export "%s"' % (agent, folder),
                            timeout=timeout)
            return True
        except TransactionError:
            # e.g. 'failed to export battery profile' when no profile resulted
            return False


class BatteryScriptHandle:
    """`battery_script` driver (UI: 'Battery Script').

    Wire facts (UI module + live): ALL battery_script verbs are
    fire-and-forget (no transaction ack): `set <scriptjson>`,
    `add_device <devid>`, `remove_device <devid>`,
    `start [record attributes: ...]`, `stop`.  Progress arrives via the
    battery_script activity entry (status + data.updates per device).
    """

    def __init__(self, client: CoreClient):
        self.client = client

    def set_script(self, script: dict) -> None:
        self.client.raw('battery_script set %s' % json.dumps(script, separators=(',', ':')))

    def add_device(self, device) -> None:
        self.client.raw('battery_script add_device %s'
                        % (device if isinstance(device, str) else device.id))

    def remove_device(self, device) -> None:
        self.client.raw('battery_script remove_device %s'
                        % (device if isinstance(device, str) else device.id))

    def start(self, create_recording=False, name='battery_script') -> None:
        cmd = 'battery_script start'
        if create_recording:
            cmd += ' record attributes: recording.colorIndex 4 recording.name "%s" recording.visible true' % name
        self.client.raw(cmd)

    def stop(self) -> None:
        self.client.raw('battery_script stop')

    def activity(self, device_id=None) -> Optional[dict]:
        return self.client.activity('battery_script', device_id)

    def device_updates(self, device_id) -> dict:
        a = self.activity(device_id)
        updates = {}
        if a:
            for d in a.get('devices') or []:
                if (d.get('device') if isinstance(d, dict) else d) == device_id:
                    updates = d.get('data') if isinstance(d, dict) else None
        return updates or {}


class BatterySimulatorHandle:
    """`battery_simulator <activity-id> ...` (UI: 'Battery Emulator').

    Live-verified on Arc 3.1.3 hardware (OTII3_PROTOCOL.md §9):

    - The core creates a per-device activity skeleton when the device is
      assigned (``device_add``); its id is ``<device-id>-battery-sim`` and it
      arrives through the regular ``activities`` broadcast.  All verbs take
      THIS id, not the bare device id (a bare device id logs
      ``ERROR main: could not find <id>`` and is ignored).
    - ``set_profile`` takes a *quoted file path* to a battery profile JSON
      (the desktop builds its ids from the same files under
      ``<user-data>\\batteryprofiles``; see ``resources/batteryprofiles``).
    - ``set_soc <x>`` is 0..100 **percent**, verified: 100 -> table top OCV
      (CR123A: 3.212 V), 50 -> mid-curve voltage, 1 -> near-cutoff ~2.09 V.
    - ``set_used_capacity <x>`` matches the simulator's internal store:
      soc% = ``(1 - x / (3.6 * capacity_mAh)) * 100`` (internal unit is
      mAs; verified exactly on CR123A and on a synthetic profile).
      This is the same computation the reference application performs.
    - ``set_mode follow|fixed``: 'follow' (default) tracks SoC changes from
      driven voltages/currents; 'fixed' holds the table position until a
      verb changes it.
    - ``config series <n> parallel <n>`` scales the stack before start.
    - ``update_profile "<path>" keep_soc|reset`` swaps the profile while
      keeping or resetting the SoC state.
    """

    ACTIVITY_SUFFIX = '-battery-sim'

    def __init__(self, client: CoreClient, device_id: str):
        self.client = client
        self.device_id = device_id

    def _act_id(self) -> str:
        """Task id as broadcast by the core (<device-id>-battery-sim)."""
        a = self.activity()
        if a and a.get('id'):
            return str(a['id'])
        return str(self.device_id) + self.ACTIVITY_SUFFIX

    def _cmd(self, sub: str, txn: bool = False, **kw):
        """Per the reference application: config/set/verbs are
        fire-and-forget; start/stop are transactional."""
        line = 'battery_simulator %s %s' % (self._act_id(), sub)
        return self.client.txn(line, **kw) if txn else self.client.raw(line)

    def start(self, wait: float = 3.0, **kw):
        """Start device-side battery emulation and observe the status.

        Polls the activity for up to ``wait`` seconds and returns the
        resulting status ('running' when the driver engaged).  With a
        profile loaded this *does* drive the device output (mainvolt
        follows the simulated battery) - on Arc 3.1.3 this was observed
        within the first 2 s after 'start'."""
        self._cmd('start', txn=True, **kw)
        if wait and wait > 0:
            deadline = time.time() + wait
            while time.time() < deadline:
                st = self.status()
                if st and st != 'idle':
                    return st
                time.sleep(0.2)
        return self.status()

    def stop(self, **kw):
        return self._cmd('stop', txn=True, **kw)

    def config(self, series=1, parallel=1, **kw):
        return self._cmd('config series %d parallel %d' % (series, parallel), **kw)

    def set_profile(self, path: str, **kw):
        """Load a profile from a quoted file path (battery profile JSON)."""
        return self._cmd('set_profile "%s"' % path, **kw)

    def update_profile(self, path: str, soc_mode='keep_soc', **kw):
        """Swap profile during a run: soc_mode 'keep_soc' or 'reset'."""
        return self._cmd('update_profile "%s" %s' % (path, soc_mode), **kw)

    def set_soc(self, soc: float, **kw):
        """Set SoC in **percent** (0..100), verified form."""
        soc = float(soc)
        if not 0.0 <= soc <= 100.0:
            raise ValueError('set_soc takes percent (0..100), got %r' % soc)
        return self._cmd('set_soc %s' % soc, **kw)

    def set_used_capacity(self, value: float, **kw):
        """SoC via consumed capacity (internal unit: mAs; see class docs)."""
        value = float(value)
        if value < 0.0:
            raise ValueError('used capacity must be >= 0, got %r' % value)
        return self._cmd('set_used_capacity %s' % repr(value), **kw)

    def set_mode(self, mode: str, **kw):
        if str(mode) not in ('follow', 'fixed'):
            raise ValueError("mode must be 'follow' or 'fixed'")
        return self._cmd('set_mode %s' % mode, **kw)

    def activity(self) -> Optional[dict]:
        return self.client.activity('battery_simulator', self.device_id)

    def status(self) -> Optional[str]:
        a = self.activity()
        return a.get('status') if a else None

    def per_device_data(self) -> dict:
        """Per-device row (status/soc/capacity) from the activity."""
        a = self.activity()
        if a:
            for d in a.get('devices') or []:
                if (d.get('device') if isinstance(d, dict) else d) == self.device_id:
                    return d if isinstance(d, dict) else {}
        return {}


class IVSimulatorHandle:
    """`iv_simulator <deviceid> ...` (UI: 'IV Emulator').

    profile JSON: the full IV-curve object as served by the Qoitech cloud
    (getIvCurve): {id, product_id, version, created, user_id, public,
    manufacturer, model, tables, unit}.
    """

    def __init__(self, client: CoreClient, device_id: str):
        self.client = client
        self.device_id = device_id

    def _cmd(self, sub: str, **kw):
        return self.client.txn('iv_simulator %s %s' % (self.device_id, sub), **kw)

    def start(self, **kw):
        return self._cmd('start', **kw)

    def stop(self, **kw):
        return self._cmd('stop', **kw)

    def config(self, series=1, parallel=1, **kw):
        return self._cmd('config series %d parallel %d' % (series, parallel), **kw)

    def profile(self, curve_obj: dict, **kw):
        """curve_obj: the whole IV-curve object (tables + unit), JSON-encoded."""
        self.client.raw('iv_simulator %s profile %s'
                        % (self.device_id, json.dumps(curve_obj, separators=(',', ':'))))

    def table(self, intensity: float, temperature=None, **kw):
        cmd = 'table %r' % float(intensity)
        if temperature is not None:
            cmd += ' %r' % float(temperature)
        return self._cmd(cmd, **kw)

    def activity(self):
        return self.client.activity('iv_simulator', self.device_id)

    def status(self):
        a = self.activity()
        return a.get('status') if a else None


def launch_core(simulators: int = 1, project_dir: Optional[str] = None,
                port: Optional[int] = None, disable_undo_redo: bool = True,
                init_mode: str = 'save', core_exe: Optional[str] = None,
                extra_args: Sequence[str] = (),
                console_log: Optional[str] = None) -> Tuple['CoreClient', subprocess.Popen, dict]:
    """Start a headless ``otii_core.exe`` and connect a console client.

    Verified CLI options: --init restore|save|continue, --project <dir> (fresh
    non-existing dir + --init save auto-creates data/, meta/, versions/),
    --listen-port <n> --listen-addr 127.0.0.1, --simulators <n>,
    --disable-undo-redo, --import-otii2 <otii2 project>, --device-init-delay.

    Returns (client, process, info={'port', 'project', 'fresh'}).
    The caller owns the process; close() the client and kill() the process.
    """
    exe = core_exe or find_core_exe()
    if not exe or not os.path.isfile(exe):
        raise CoreProtocolError('otii_core.exe not found (set OTII_CORE_EXE or '
                                'pass core_exe=)')
    fresh = not (project_dir and os.path.exists(project_dir))
    if project_dir is None:
        base = os.environ.get('OTII_PROJECT_ROOT') or os.environ.get('TEMP') or '.'
        project_dir = os.path.join(base, 'otii3_core_py_%04x' % random.getrandbits(16))
    if port is None:
        port = _free_port()
    args = [exe, '--init', init_mode, '--project', str(project_dir),
            '--listen-port', str(port), '--listen-addr', '127.0.0.1']
    if disable_undo_redo:
        args.append('--disable-undo-redo')
    if simulators:
        args += ['--simulators', str(simulators)]
    args += list(extra_args)
    # Without a log file nobody reads the pipe: it would fill up and stall the core, so discard the output instead.
    proc = subprocess.Popen(args, stdout=subprocess.PIPE if console_log else subprocess.DEVNULL,
                            stderr=subprocess.STDOUT, creationflags=_CREATIONFLAGS)
    atexit.register(_killpid, proc)
    if console_log:
        threading.Thread(target=_drain_procout, args=(proc, console_log),
                         daemon=True).start()
    client = CoreClient()
    client.log_file = os.path.join(console_log, 'console.log') if os.path.isdir(console_log or '') \
        else (console_log if console_log and console_log.endswith('.log') else console_log)
    client.connect('127.0.0.1', port, name='python-otii3')
    return client, proc, {'port': port, 'project': project_dir, 'fresh': fresh,
                          'exe': exe, 'args': args}


def _drain_procout(proc: subprocess.Popen, path: str) -> None:
    try:
        with open(path, 'w', encoding='utf-8') as f:
            for raw in proc.stdout:
                f.write(raw.decode('utf-8', 'replace'))
                f.flush()
    except Exception:
        pass
