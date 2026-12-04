#!/usr/bin/env python3
"""Arduino telemetry collector, local decision engine, and durable Pi outbox."""

import argparse
import copy
import hashlib
import hmac
import json
import math
import os
import select
import shutil
import signal
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from camera_ai import Camera, access_decision, public_settings, validate_profiles, validate_window


SENSOR_FIELDS = {
    'temperature_humidity': ('tempC', 'humidity'),
    'imu': ('ax', 'ay', 'az', 'gx', 'gy', 'gz'),
    'light': ('light',),
    'pir': ('motion',),
}
FAULT_TARGETS = ('serial', 'camera', *SENSOR_FIELDS)
POLICIES = ('Open Anytime', 'Open Periodic', 'Closed Anytime', 'Closed Periodic', 'Closed')
RULES = ('temperature_c', 'humidity_percent', 'acceleration_delta', 'light')
DEFAULTS = {
    'config_version': 'initial',
    'role': 'unassigned',
    'timezone': 'UTC',
    'method_id': 'pir-edge-observer',
    'pir_events': True,
    'thresholds': {},
    'window_samples': 5,
    'access_policy': 'Closed',
    'access_window': ['09:00', '17:00'],
    'people': [],
    'decommissioned': False,
}
MANAGED_SETTINGS = set(DEFAULTS) - {'config_version'}


def compact(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def finite(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def json_input(raw):
    def reject_constant(value):
        raise ValueError(f'Non-finite JSON value: {value}')

    def parse_float(value):
        result = float(value)
        return result if math.isfinite(result) else reject_constant(value)

    return json.loads(raw, parse_constant=reject_constant, parse_float=parse_float)


def boot_identity():
    try:
        return Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    except OSError:
        return str(uuid.uuid4())


def validated_settings(settings):
    if settings['role'] not in ('fixed', 'mobile', 'unassigned'):
        raise ValueError('role must be fixed, mobile or unassigned')
    if settings['access_policy'] not in POLICIES:
        raise ValueError('unknown access policy')
    if type(settings['timezone']) is not str:
        raise ValueError('timezone must be an IANA name')
    try:
        ZoneInfo(settings['timezone'])
    except (KeyError, ValueError, OSError) as exc:
        raise ValueError('timezone must be an installed IANA name') from exc
    for key in ('config_version', 'method_id'):
        if type(settings[key]) is not str or not 1 <= len(settings[key]) <= 100:
            raise ValueError(f'{key} must be a nonempty string')
    for key in ('decommissioned', 'pir_events'):
        if type(settings[key]) is not bool:
            raise ValueError(f'{key} must be boolean')
    if type(settings['window_samples']) is not int or not 1 <= settings['window_samples'] <= 60:
        raise ValueError('window_samples must be between 1 and 60')
    validate_window(settings['access_window'])
    validate_profiles(settings['people'])
    thresholds = settings['thresholds']
    if not isinstance(thresholds, dict) or thresholds.keys() - set(RULES):
        raise ValueError('unknown threshold rule')
    for name, limits in thresholds.items():
        if not isinstance(limits, dict) or set(limits) != {'recover', 'warning', 'alarm'}:
            raise ValueError(f'{name} requires recover, warning and alarm')
        values = [limits[key] for key in ('recover', 'warning', 'alarm')]
        if not all(finite(value) for value in values) or not values[0] < values[1] < values[2]:
            raise ValueError(f'{name} limits must be finite and ordered recover < warning < alarm')
    return copy.deepcopy(settings)


class Store:
    def __init__(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.lock = threading.Lock()
        self.error = None
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=4)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript('''
            PRAGMA journal_mode = WAL;
            PRAGMA synchronous = FULL;
            CREATE TABLE IF NOT EXISTS records (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                record_id TEXT UNIQUE NOT NULL,
                body TEXT NOT NULL,
                acked INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS pending ON records(acked, seq);
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, body TEXT NOT NULL);
        ''')

    def save(self, records, settings=None):
        with self.lock:
            try:
                with self.conn:
                    self.conn.executemany(
                        'INSERT INTO records(record_id, body) VALUES(?, ?)',
                        [(record['record_id'], compact(record)) for record in records],
                    )
                    if settings is not None:
                        self.conn.execute(
                            'INSERT INTO settings VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET body=excluded.body',
                            ('managed', compact(settings)),
                        )
            except sqlite3.Error as exc:
                self.error = str(exc)
                raise
            self.error = None

    def managed_settings(self):
        with self.lock:
            row = self.conn.execute('SELECT body FROM settings WHERE key=?', ('managed',)).fetchone()
            return json.loads(row['body']) if row else None

    def record_by_id(self, record_id):
        with self.lock:
            row = self.conn.execute('SELECT body FROM records WHERE record_id=?', (record_id,)).fetchone()
            return json.loads(row['body']) if row else None

    def pending(self, limit):
        with self.lock:
            rows = self.conn.execute('SELECT body FROM records WHERE acked=0 ORDER BY seq LIMIT ?', (limit,))
            return [json.loads(row['body']) for row in rows]

    def count_pending(self):
        with self.lock:
            return self.conn.execute('SELECT COUNT(*) FROM records WHERE acked=0').fetchone()[0]

    def ack(self, ids):
        with self.lock, self.conn:
            placeholders = ','.join('?' for _ in ids)
            cursor = self.conn.execute(
                f'UPDATE records SET acked=1 WHERE acked=0 AND record_id IN ({placeholders})', ids
            )
            return cursor.rowcount


class SerialInput:
    """One exclusive descriptor for the demo's newline-delimited JSON stream."""

    def __init__(self, config):
        self.path = config.get('serial_path')
        self.baud = config.get('serial_baud')
        self.identity = config.get('serial_expected_identity')
        self.settle_s = float(config.get('serial_settle_s', 3))
        self.start_command = config.get('serial_start_command')
        self.buffer = bytearray()
        self.discard_prefix = True

    def open(self):
        import fcntl
        import termios

        if type(self.baud) is not int:
            raise ValueError('serial_baud requires a firmware-confirmed integer')
        speed = getattr(termios, f'B{self.baud}', None)
        if not speed:
            raise ValueError(f'unsupported serial baud: {self.baud}')
        if self.identity and os.path.basename(self.path) != self.identity:
            raise ValueError('serial path differs from the configured stable identity')
        mode = os.O_RDWR if self.start_command else os.O_RDONLY
        fd = os.open(self.path, mode | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.ioctl(fd, termios.TIOCEXCL)
            attrs = termios.tcgetattr(fd)
            attrs[0:6] = [termios.IGNPAR, 0, termios.CLOCAL | termios.CREAD | termios.CS8, 0, speed, speed]
            attrs[6][termios.VMIN] = 0
            attrs[6][termios.VTIME] = 0
            termios.tcsetattr(fd, termios.TCSAFLUSH, attrs)
        except BaseException:
            os.close(fd)
            raise
        self.buffer.clear()
        self.discard_prefix = False
        return fd

    def request_stream(self, fd):
        if self.start_command:
            command = self.start_command.encode('ascii')
            if os.write(fd, command) != len(command):
                raise OSError('firmware stream command write was incomplete')

    def poll(self, fd, wait=0.5):
        ready, _, _ = select.select([fd], [], [], wait)
        if not ready:
            return []
        try:
            chunk = os.read(fd, 8192)
        except BlockingIOError:
            return []
        if not chunk:
            raise OSError('serial device disconnected')
        self.buffer.extend(chunk)
        fragments = self.buffer.split(b'\n')
        self.buffer = bytearray(fragments.pop())
        if len(self.buffer) > 16384:
            self.buffer.clear()
            self.discard_prefix = True
        if self.discard_prefix and fragments:
            fragments.pop(0)
            self.discard_prefix = False
        return fragments


def read_sensor(line):
    if not line or len(line) > 16384:
        raise ValueError('serial frame empty or too large')
    raw = json_input(line)
    if not isinstance(raw, dict):
        raise ValueError('serial frame is not a JSON object')
    cleaned = {}
    for name in ('tempF', *(field for fields in SENSOR_FIELDS.values() for field in fields)):
        value = raw.get(name)
        valid = type(value) is bool if name == 'motion' else finite(value)
        if valid:
            cleaned[name] = value
    if not cleaned:
        raise ValueError('no recognized sensor fields in serial frame')
    return raw, cleaned


class Decisions:
    def __init__(self):
        self.settings = None
        self.previous_motion = None
        self.acceleration_reference = None
        self.history = {}
        self.levels = {}

    def process(self, values, settings, sensor_id):
        if settings != self.settings:
            self.__init__()
            self.settings = settings
        if settings['decommissioned']:
            return []
        events = []
        motion = values.get('motion')
        if settings['pir_events'] and motion is True and self.previous_motion is False:
            events.append({'event_type': 'pir_motion_observed', 'severity': 'info', 'source_sensor_id': sensor_id})
        self.previous_motion = motion

        axes = [values.get(axis) for axis in ('ax', 'ay', 'az')]
        magnitude = math.hypot(*axes) if all(finite(axis) for axis in axes) else None
        delta = None
        if magnitude is not None and finite(magnitude):
            if self.acceleration_reference is None:
                self.acceleration_reference = magnitude
            delta = abs(magnitude - self.acceleration_reference)
        readings = {
            'temperature_c': values.get('tempC'),
            'humidity_percent': values.get('humidity'),
            'acceleration_delta': delta,
            'light': values.get('light'),
        }
        for name, limits in settings['thresholds'].items():
            window = self.history.setdefault(name, deque(maxlen=settings['window_samples']))
            value = readings[name]
            if value is None:
                window.clear()
                continue
            window.append(value)
            if len(window) < window.maxlen:
                continue
            estimate = statistics.median(window)
            previous = self.levels.get(name, 'normal')
            level = previous
            if estimate >= limits['alarm']:
                level = 'alarm'
            elif previous == 'alarm' and estimate <= limits['recover']:
                level = 'normal'
            elif previous != 'alarm' and estimate >= limits['warning']:
                level = 'warning'
            elif estimate <= limits['recover']:
                level = 'normal'
            if level != previous:
                self.levels[name] = level
                events.append({
                    'event_type': f'{name}_state', 'severity': level, 'previous_level': previous,
                    'source_sensor_id': sensor_id, 'value': estimate, 'limits': limits,
                    'window_samples': window.maxlen, 'calibration_verified': False,
                })
        return events


class SensorDemonstration:
    """A short-lived, locally measured filming profile with its own calibration."""

    LIMITS = {
        'light': (12.0, 32.0), 'tempC': (0.45, 1.25), 'humidity': (3.0, 8.0),
        'motion': (1.0, None), 'imu': (1.2, 3.0),
    }
    BASELINE_FRAMES = 8
    METHOD = 'ambient-delta-median-v1'

    def __init__(self, command_id, sensor, seconds):
        self.command_id = command_id
        self.sensor = sensor
        self.until = time.monotonic() + seconds
        self.baseline_values = []
        self.baseline = None
        self.warning = self.alarm = None
        self.level = 'normal'
        self.history = deque(maxlen=1 if sensor == 'motion' else 3)
        self.recent = None
        self.raw_signal = None
        self.raw_active = False
        self.raw_hits = 0
        self.filtered_hits = 0
        self.samples = 0
        self.transitions = {'normal': 0, 'warning': 0, 'alarm': 0}
        self.last_event = None
        self.driver = None

    def reading(self, values):
        if self.sensor == 'imu':
            axes = tuple(values.get(axis) for axis in ('ax', 'ay', 'az'))
            return axes if all(finite(axis) for axis in axes) else None
        value = values.get(self.sensor)
        if self.sensor == 'motion':
            return int(value) if type(value) is bool else None
        return float(value) if finite(value) else None

    def difference(self, reading):
        if self.sensor == 'imu':
            return math.dist(reading, self.baseline)
        if self.sensor == 'light':
            return abs(reading - self.baseline)
        return max(0.0, reading - self.baseline)

    def observe(self, sample):
        reading = self.reading(sample)
        if reading is None:
            self.history.clear()
            return None
        self.samples += 1
        if self.baseline is None:
            if self.sensor == 'motion' and reading:
                self.baseline_values.clear()
                return None
            self.baseline_values.append(reading)
            if len(self.baseline_values) < self.BASELINE_FRAMES:
                return None
            self.baseline = (tuple(map(statistics.median, zip(*self.baseline_values)))
                             if self.sensor == 'imu' else statistics.median(self.baseline_values))
            variation = statistics.median(map(self.difference, self.baseline_values))
            warn, alarm = self.LIMITS[self.sensor]
            scale = abs(self.baseline) if self.sensor == 'light' else 0
            self.warning = round(max(warn, scale * 0.12, variation * 4), 3)
            self.alarm = round(max(alarm, scale * 0.32, self.warning * 1.75, variation * 6), 3) if alarm else None
            return 'calibrated', None
        self.raw_signal = self.difference(reading)
        raw_active = self.raw_signal >= self.warning
        self.raw_hits += int(raw_active and not self.raw_active)
        self.raw_active = raw_active
        self.history.append(self.raw_signal)
        if len(self.history) < self.history.maxlen:
            return None
        self.recent = round(statistics.median(self.history), 3)
        previous = self.level
        alarm_limit = self.alarm
        if alarm_limit is not None and self.recent >= alarm_limit * (0.75 if previous == 'alarm' else 1):
            level = 'alarm'
        elif self.recent >= self.warning * (0.58 if previous != 'normal' else 1):
            level = 'warning'
        else:
            level = 'normal'
        if level == previous:
            return None
        self.level = level
        self.filtered_hits += int(previous == 'normal' and level != 'normal')
        self.transitions[level] += 1
        return 'transition', previous

    def view(self):
        return {
            'command_id': self.command_id, 'sensor': self.sensor, 'method_id': self.METHOD,
            'phase': 'armed' if self.baseline is not None else 'calibrating',
            'baseline_frames': len(self.baseline_values), 'baseline_target': self.BASELINE_FRAMES,
            'baseline': self.baseline, 'warning': self.warning, 'alarm': self.alarm,
            'level': self.level, 'signal': self.recent, 'samples': self.samples,
            'raw_signal': self.raw_signal, 'raw_hits': self.raw_hits, 'filtered_hits': self.filtered_hits,
            'transitions': dict(self.transitions), 'last_event': self.last_event, 'driver': self.driver,
        }


class BoxGPIO:
    """Outputs from the lab1 alarm package, held by one owner."""

    COLORS = {
        'normal': (False, True, False), 'warning': (True, True, False),
        'alarm': (True, False, False),
    }
    FILM_COLORS = {
        'green': COLORS['normal'], 'amber': COLORS['warning'],
        'red': COLORS['alarm'], 'blue': (False, False, True),
    }
    FILM_BUZZER_MS = 180

    def __init__(self, enabled):
        self.lock = threading.Lock()
        self.outputs = []
        self.error = None
        self.state = None
        self.preview = None
        self.clear_timer = None
        self.preview_timers = []
        self.sensor_output = None
        self.sensor_timers = []
        self.sensor_pulse_token = None
        if not enabled:
            return
        try:
            from gpiozero import OutputDevice

            for bcm, active_high in ((17, True), (27, True), (22, True), (8, False)):
                self.outputs.append(OutputDevice(bcm, active_high=active_high, initial_value=False))
        except Exception as exc:
            self.error = str(exc)[:250]
            self.close()

    def indicate(self, level):
        with self.lock:
            if len(self.outputs) == 4 and level in self.COLORS:
                if self.preview is None and self.sensor_output is None:
                    self._color(self.COLORS[level])
                self.state = level

    def _color(self, color):
        for output, enabled in zip(self.outputs[:3], color):
            output.value = enabled

    def test(self, buzzer):
        with self.lock:
            if len(self.outputs) != 4:
                raise RuntimeError(self.error or 'GPIO outputs are not enabled')
            if self.preview or self.sensor_output:
                raise RuntimeError('Filming already owns the GPIO outputs')
            try:
                self._color((True, True, True))
                if buzzer:
                    self.outputs[3].on()
                time.sleep(0.15)
            finally:
                self.outputs[3].off()
                self._color(self.COLORS.get(self.state, (False, False, False)))

    @staticmethod
    def timer(seconds, callback, command_id):
        timer = threading.Timer(seconds, callback, (command_id,))
        timer.daemon = True
        timer.start()
        return timer

    def preview_start(self, command_id, color, seconds, buzzer, pulses=1):
        with self.lock:
            if len(self.outputs) != 4:
                raise RuntimeError(self.error or 'GPIO outputs are not enabled')
            if self.preview or self.sensor_output:
                raise RuntimeError('Another filming output is already active')
            self.preview = {
                'command_id': command_id, 'color': color, 'hold_seconds': seconds,
                'buzzer_pulse_ms': self.FILM_BUZZER_MS if buzzer else 0,
                'pulses': pulses if buzzer else 0,
            }
            try:
                self._color(self.FILM_COLORS[color])
                if buzzer:
                    self.outputs[3].on()
                    pulse = self.FILM_BUZZER_MS / 1000
                    self.preview_timers.append(self.timer(pulse, self.silence, command_id))
                    if pulses == 2:
                        self.preview_timers.append(self.timer(0.32, self.preview_sound, command_id))
                        self.preview_timers.append(self.timer(0.32 + pulse, self.silence, command_id))
                self.preview.update(
                    started_at=utc_now(),
                    gpio_values={name: bool(output.value)
                                 for name, output in zip(('red', 'green', 'blue', 'buzzer'), self.outputs)},
                )
                self.clear_timer = self.timer(seconds, self.preview_end, command_id)
                return dict(self.preview)
            except Exception:
                self.restore_locked()
                raise

    def silence(self, command_id):
        with self.lock:
            if self.preview and self.preview['command_id'] == command_id:
                self.outputs[3].off()

    def preview_sound(self, command_id):
        with self.lock:
            if self.preview and self.preview['command_id'] == command_id:
                self.outputs[3].on()

    def preview_end(self, command_id):
        with self.lock:
            if not self.preview or self.preview['command_id'] != command_id:
                return False
            self.restore_locked()
            return True

    def restore_locked(self):
        for timer in (*self.preview_timers, self.clear_timer):
            if timer:
                timer.cancel()
        self.preview_timers.clear()
        self.clear_timer = None
        self.preview = None
        if len(self.outputs) == 4:
            self.outputs[3].off()
            self._color(self.COLORS.get(self.state, (False, False, False)))

    def sensor_level(self, command_id, level):
        with self.lock:
            if len(self.outputs) != 4 or self.preview:
                raise RuntimeError('Sensor demonstration GPIO outputs are unavailable')
            self.stop_sensor_timers_locked()
            self.sensor_output = {'command_id': command_id, 'level': level}
            pulse_token = object()
            self.sensor_pulse_token = pulse_token
            self._color(self.COLORS[level])
            pulses = {'normal': 0, 'warning': 1, 'alarm': 2}[level]
            if pulses:
                self.outputs[3].on()
                self.sensor_timers.append(self.timer(0.11, self.sensor_pulse_off, pulse_token))
            if pulses == 2:
                self.sensor_timers.append(self.timer(0.23, self.sensor_pulse_on, pulse_token))
                self.sensor_timers.append(self.timer(0.36, self.sensor_pulse_off, pulse_token))
            return {'result': 'gpio_command_accepted', 'pulses': pulses, 'level': level,
                    'drive_applied_at': utc_now(), 'physical_response_verified': False}

    def sensor_pulse_on(self, token):
        with self.lock:
            if self.sensor_pulse_token is token:
                self.outputs[3].on()

    def sensor_pulse_off(self, token):
        with self.lock:
            if self.sensor_pulse_token is token:
                self.outputs[3].off()

    def stop_sensor_timers_locked(self):
        self.sensor_pulse_token = None
        for timer in self.sensor_timers:
            timer.cancel()
        self.sensor_timers.clear()
        if len(self.outputs) == 4:
            self.outputs[3].off()

    def clear_sensor(self, command_id):
        with self.lock:
            if self.sensor_output and self.sensor_output['command_id'] == command_id:
                self.stop_sensor_timers_locked()
                self.sensor_output = None
                self._color(self.COLORS.get(self.state, (False, False, False)))

    def close(self):
        with self.lock:
            self.stop_sensor_timers_locked()
            self.sensor_output = None
            self.restore_locked()
            for output in self.outputs:
                try:
                    output.off()
                finally:
                    output.close()
            self.outputs.clear()

    def status(self):
        with self.lock:
            if self.error:
                return {'status': 'gpio_error', 'error': self.error}
            if len(self.outputs) == 4:
                return {'status': 'gpio_ready_physical_response_unverified', 'led_state': self.state,
                        'rgb_pins_bcm': [17, 27, 22], 'buzzer_pin_bcm': 8,
                        'filming_supported': True, 'filming_output': self.preview,
                        'sensor_output': self.sensor_output}
            return {'status': 'unconfigured', 'filming_supported': False}


class Edge:
    def __init__(self, config, db, replay=None):
        self.config = config
        self.store = Store(db)
        self.device_id = config['device_id']
        self.boot_id = boot_identity()
        self.process_id = str(uuid.uuid4())
        self.version = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        self.lock = threading.Lock()
        self.film_lock = threading.Lock()
        self.demo_lock = threading.Lock()
        self.sensor_demo = None
        self.replay = replay
        self.mode = 'replay' if replay else 'real_hardware'
        self.running = threading.Event()
        self.running.set()
        self.serial = SerialInput(config)
        self.decisions = Decisions()
        self.gpio = BoxGPIO(config.get('gpio_enabled', False) and not replay)
        self.current = validated_settings({**DEFAULTS, **{key: config[key] for key in DEFAULTS if key in config}})
        stored = self.store.managed_settings()
        if stored:
            self.current = validated_settings({**self.current, **stored})
        self.faults = {}
        self.last_fields = {group: (None, False) for group in SENSOR_FIELDS}
        self.latest_sensor = None
        self.previous_sample_time = None
        self.sample_intervals = deque(maxlen=99)
        self.bad_frames = 0
        self.valid_frames = 0
        self.serial_state = 'not_configured' if not self.serial.path else 'starting'
        self.serial_state_since = time.monotonic()
        self.serial_error = None
        self.serial_firmware_error = None
        self.sample_stabilizes_at = 0.0
        self.camera_read = {'status': 'not_checked', 'checked_at': None}
        self.sampler = threading.Thread(target=self.read_loop, name='sensor-collector', daemon=True)
        self.heartbeat = threading.Thread(target=self.heartbeat_loop, name='health-heartbeat', daemon=True)
        self.vision = Camera(self, config['vision']) if config.get('vision') and not replay else None
        camera_job = self.vision.loop if self.vision else self.camera_loop
        self.camera = threading.Thread(target=camera_job, name='camera-health', daemon=True)

    def start(self):
        self.sampler.start()
        self.heartbeat.start()
        if self.config.get('camera_capture_check') and not self.replay:
            self.camera.start()

    def record(self, kind, **values):
        record_id = str(uuid.uuid4())
        return {
            'record_id': record_id, 'kind': kind, 'device_id': self.device_id, 'boot_id': self.boot_id,
            'process_id': self.process_id, 'wall_time': utc_now(), 'monotonic_ns': time.monotonic_ns(),
            'clock_id': f'{self.device_id}:{self.boot_id}', 'execution_mode': self.mode,
            'stimulus_kind': 'recorded' if self.replay else 'physical',
            'compute_placement': 'edge' if not self.replay else 'replay_host',
            'actuator_placement': 'edge' if self.config.get('gpio_enabled') and not self.replay else 'none',
            'method_id': self.current['method_id'], 'config_version': self.current['config_version'],
            **values,
        }

    def health(self):
        now = time.monotonic()
        stale_s = float(self.config.get('sensor_stale_s', 5))
        with self.lock:
            last = self.latest_sensor
            serial_state = self.serial_state
            active_faults = {key: val for key, val in self.faults.items() if val['until_monotonic'] > now}
            if serial_state == 'waiting_for_frames' and now - self.serial_state_since > stale_s:
                serial_state = 'no_frames'
            if serial_state == 'streaming' and self.previous_sample_time is not None:
                if now - self.previous_sample_time > stale_s:
                    serial_state = 'stale'
            if 'serial' in active_faults:
                serial_state = active_faults['serial']['mode']
            result = {
                'device_id': self.device_id, 'boot_id': self.boot_id, 'process_id': self.process_id,
                'edge_version': self.version, 'method_id': self.current['method_id'],
                'applied_config_version': self.current['config_version'], 'role': self.current['role'],
                'applied_config_sha256': hashlib.sha256(compact(dict(sorted(self.current.items()))).encode()).hexdigest(),
                'timezone': self.current['timezone'], 'access_policy': self.current['access_policy'],
                'access_evaluation': 'local_camera_trial' if self.vision else 'unavailable',
                'camera_access_window': self.current['access_window'],
                'camera_personnel': [person['name'] for person in self.current['people']],
                'decommissioned': self.current['decommissioned'], 'execution_mode': self.mode,
                'wall_time': utc_now(), 'monotonic_ns': time.monotonic_ns(),
                'serial': {'state': serial_state, 'error': self.serial_error, 'path': self.serial.path,
                           'firmware_error': self.serial_firmware_error, 'baud': self.serial.baud,
                           'stable_identity': self.serial.identity,
                           'valid_frames': self.valid_frames, 'invalid_frames': self.bad_frames,
                           'observed_median_interval_s': statistics.median(self.sample_intervals)
                           if self.sample_intervals else None},
                'latest_sensor': last, 'sensors': {},
                'faults': active_faults,
            }
            for group, (seen, complete) in self.last_fields.items():
                status = 'unknown'
                if seen is not None:
                    status = 'stale' if now - seen > stale_s else ('live' if complete else 'degraded')
                if serial_state == 'disconnected':
                    status = 'disconnected'
                if serial_state == 'firmware_error':
                    status = 'read_error' if group == 'imu' else 'unknown'
                fault = result['faults'].get(group) or result['faults'].get('serial')
                if fault:
                    status = fault['mode']
                result['sensors'][group] = {'status': status, 'age_s': now - seen if seen is not None else None,
                                             'fault_injected': bool(fault)}
        camera_path = self.config.get('camera_path')
        camera_fault = result['faults'].get('camera')
        camera = self.vision.view() if self.vision else {**self.camera_read, 'recognition': 'not_configured'}
        if not camera_path or not Path(camera_path).exists():
            camera['status'] = 'unavailable'
        elif camera['status'] == 'not_checked':
            camera['status'] = 'detected_unverified'
        if camera_fault:
            camera['status'] = camera_fault['mode']
        result['camera'] = {**camera, 'path': camera_path, 'fault_injected': bool(camera_fault)}
        result['actuator'] = self.gpio.status()
        with self.demo_lock:
            result['sensor_demo_supported'] = True
            result['sensor_demo'] = self.sensor_demo.view() if self.sensor_demo else None
        try:
            result['storage'] = {'status': 'write_error' if self.store.error else 'ready',
                                 'free_bytes': shutil.disk_usage(self.store.path.parent).free,
                                 'error': self.store.error}
            result['pending'] = self.store.count_pending()
        except (sqlite3.Error, OSError) as exc:
            result['storage'] = {'status': 'read_error', 'error': str(exc)}
            result['pending'] = None
        return result

    def ingest(self, line):
        try:
            raw, values = read_sensor(line)
        except (ValueError, UnicodeError) as exc:
            with self.lock:
                self.bad_frames += 1
                self.serial_error = f'invalid frame: {exc}'[:250]
            return
        now = time.monotonic()
        captured_ns = time.monotonic_ns()
        with self.lock:
            self.valid_frames += 1
            self.serial_error = None
            self.serial_state = 'replay' if self.replay else 'streaming'
            if self.previous_sample_time is not None:
                self.sample_intervals.append(now - self.previous_sample_time)
            self.previous_sample_time = now
            active_faults = {key: val for key, val in self.faults.items() if val['until_monotonic'] > now}
            decision_input = values.copy()
            for group, fields in SENSOR_FIELDS.items():
                complete = all(field in values for field in fields)
                previous, _ = self.last_fields[group]
                self.last_fields[group] = (now if complete else previous, complete)
                if group in active_faults or 'serial' in active_faults:
                    for field in fields:
                        decision_input.pop(field, None)
            current = self.current
            stabilized = now >= self.sample_stabilizes_at
        sensor = self.record('sensor', data=values, raw=raw, fault_targets=list(active_faults),
                             method_id=current['method_id'], config_version=current['config_version'],
                             monotonic_ns=captured_ns, stabilized=stabilized)
        next_decisions = copy.deepcopy(self.decisions)
        predictions = next_decisions.process(decision_input, current, sensor['record_id']) if stabilized else []
        events = []
        for data in predictions:
            record = self.record('event', **data, method_id=current['method_id'], config_version=current['config_version'])
            record['event_id'] = record['record_id']
            record['ingest_to_decision_ns'] = record['monotonic_ns'] - captured_ns
            events.append(record)
        self.store.save([sensor, *events])
        self.decisions = next_decisions
        with self.lock:
            self.latest_sensor = sensor
        for event in events:
            self.actuate(event)
        if stabilized and not current['decommissioned']:
            self.observe_sensor_demo(decision_input, sensor)

    def sensor_demo_action(self, request, stop=False):
        try:
            command_id = str(uuid.UUID(request.get('command_id', '')))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError('A UUID sensor demonstration command_id is required') from exc
        with self.demo_lock:
            demo = self.sensor_demo
            if stop:
                return {'command_id': command_id, 'cleared': self.stop_demo_locked(command_id, 'stopped')}
            sensor, seconds = request.get('sensor'), request.get('seconds')
            if sensor not in SensorDemonstration.LIMITS or type(seconds) is not int or not 12 <= seconds <= 100:
                raise ValueError('A valid sensor and a 12–100 second filming window are required')
            if demo:
                if demo.command_id == command_id and demo.sensor == sensor:
                    return demo.view()
                raise ValueError('Another sensor demonstration is active')
            if self.replay or self.current['decommissioned'] or not self.gpio.status().get('filming_supported'):
                raise ValueError('Sensor demonstration requires an active box with GPIO outputs')
            self.store.save([self.record('operator_action', action='sensor_demo_start', command_id=command_id,
                                         sensor=sensor, seconds=seconds, method_id=SensorDemonstration.METHOD)])
            self.sensor_demo = SensorDemonstration(command_id, sensor, seconds)
            try:
                self.sensor_demo.driver = self.gpio.sensor_level(command_id, 'normal')
            except Exception as exc:
                self.stop_demo_locked(command_id, 'initial_gpio_failed')
                raise ValueError(f'Sensor demonstration GPIO startup failed: {exc}') from exc
            return self.sensor_demo.view()

    def stop_demo_locked(self, command_id, reason):
        demo = self.sensor_demo
        if not demo or demo.command_id != command_id:
            return False
        try:
            self.gpio.clear_sensor(command_id)
        finally:
            self.sensor_demo = None
        self.store.save([self.record('operator_action', action='sensor_demo_stop', reason=reason,
                                     **demo.view())])
        return True

    def observe_sensor_demo(self, values, sensor_record):
        with self.demo_lock:
            demo = self.sensor_demo
            if demo is None:
                return
            if time.monotonic() >= demo.until:
                self.stop_demo_locked(demo.command_id, 'expired')
                return
            changed = demo.observe(values)
            if not changed:
                return
            kind, previous = changed
            event = self.record(
                'event', event_type=f'sensor_film_{kind}', severity='info' if kind == 'calibrated' else demo.level,
                demo_id=demo.command_id, demo_sensor=demo.sensor, previous_level=previous,
                demo_value=demo.recent, demo_baseline=demo.baseline, warning=demo.warning, alarm=demo.alarm,
                source_sensor_id=sensor_record['record_id'], sample_wall_time=sensor_record['wall_time'],
                method_id=demo.METHOD,
            )
            event['event_id'] = event['record_id']
            self.store.save([event])
            demo.last_event = {'id': event['record_id'], 'wall_time': event['wall_time'],
                               'level': demo.level, 'sample_wall_time': sensor_record['wall_time']}
            try:
                demo.driver = self.gpio.sensor_level(demo.command_id, demo.level)
            except Exception as exc:
                demo.driver = {'result': 'gpio_command_failed', 'error': str(exc)[:250]}
            self.store.save([self.record(
                'operator_action', action='sensor_demo_gpio', event_id=event['record_id'], command_id=demo.command_id,
                method_id=demo.METHOD, **demo.driver,
            )])

    def actuate(self, event):
        if event['severity'] not in BoxGPIO.COLORS or not self.config.get('gpio_enabled') or self.replay:
            return
        record = self.record('operator_action', action='local_alarm_led', event_id=event['event_id'],
                             severity=event['severity'], hardware_response_verified=False)
        try:
            if len(self.gpio.outputs) != 4:
                raise RuntimeError(self.gpio.error or 'GPIO outputs are not enabled')
            level = max(self.decisions.levels.values(), key=('normal', 'warning', 'alarm').index)
            self.gpio.indicate(level)
            record.update(result='gpio_command_accepted', output_level=level)
        except Exception as exc:
            record.update(result='gpio_command_failed', error=str(exc)[:250])
        self.store.save([record])

    def gpio_test(self, request):
        buzzer = request.get('buzzer', False)
        if type(buzzer) is not bool:
            raise ValueError('buzzer must be boolean')
        evidence = self.record('operator_action', action='gpio_diagnostic', buzzer_requested=buzzer,
                               pulse_ms=150, hardware_response_verified=False)
        started = evidence.copy()
        started.update(result='requested')
        self.store.save([started])
        try:
            self.gpio.test(buzzer)
            outcome = self.record('operator_action', action='gpio_diagnostic_result', result='gpio_command_accepted',
                                  request_id=started['record_id'], hardware_response_verified=False)
        except Exception as exc:
            outcome = self.record('operator_action', action='gpio_diagnostic_result', result='gpio_command_failed',
                                  request_id=started['record_id'], hardware_response_verified=False,
                                  error=str(exc)[:250])
        self.store.save([outcome])
        return outcome

    def gpio_film(self, request, cancel=False):
        try:
            command_id = str(uuid.UUID(request.get('command_id', '')))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError('A UUID filming command_id is required') from exc
        with self.film_lock:
            if cancel:
                return {'command_id': command_id, 'cleared': self.gpio.preview_end(command_id)}
            color = request.get('color')
            seconds = request.get('seconds')
            buzzer = request.get('buzzer', False)
            pulses = request.get('pulses', 1)
            if color not in BoxGPIO.FILM_COLORS or not finite(seconds) or not 0.5 <= seconds <= 4:
                raise ValueError('Filming output requires a valid color and a 0.5–4 second hold')
            if type(buzzer) is not bool:
                raise ValueError('buzzer must be boolean')
            if type(pulses) is not int or pulses not in (1, 2) or (pulses == 2 and seconds < 0.6):
                raise ValueError('filming supports one or two buzzer pulses')
            relay = request.get('relay')
            if relay is not None:
                if not isinstance(relay, dict) or set(relay) != {'id', 'hop', 'source', 'upstream_record_id'}:
                    raise ValueError('invalid relay message')
                hop, source, prior = relay['hop'], relay['source'], relay['upstream_record_id']
                expected = {1: ('A', None), 2: ('B', 'A'), 3: ('A', 'B')}
                if type(hop) is not int or expected.get(hop) != (self.device_id, source):
                    raise ValueError('relay message sent to the wrong box or hop')
                if expected[hop][1] is None:
                    if prior is not None:
                        raise ValueError('first relay hop needs no upstream record')
                elif str(uuid.UUID(str(prior))) != prior:
                    raise ValueError('relay message needs the upstream event ID')
                if str(uuid.UUID(str(relay['id']))) != relay['id']:
                    raise ValueError('invalid relay exchange ID')
            result_id = str(uuid.uuid5(uuid.UUID(command_id), 'gpio-film-result'))
            if previous := self.store.record_by_id(result_id):
                previous_request = self.store.record_by_id(command_id)
                if (previous_request.get('color'), previous_request.get('seconds'), previous_request.get('buzzer'),
                    previous_request.get('pulses', 1), previous_request.get('relay')) != (color, seconds, buzzer, pulses, relay):
                    raise ValueError('A filming command ID may not be reused with changed parameters')
                return previous
            if self.store.record_by_id(command_id):
                raise ValueError('Previous filming request has no confirmed outcome')
            started = self.record('operator_action', record_id=command_id, action='filming_gpio_requested',
                                  color=color, seconds=seconds, buzzer=buzzer, pulses=pulses, relay=relay)
            self.store.save([started])
            outcome = self.record('operator_action', record_id=result_id, action='filming_gpio_result',
                                  command_id=command_id, hardware_response_verified=False, relay=relay)
            try:
                preview = self.gpio.preview_start(command_id, color, seconds, buzzer, pulses)
                outcome.update(result='gpio_command_accepted', **preview)
                self.store.save([outcome])
            except Exception as exc:
                self.gpio.preview_end(command_id)
                outcome.update(result='gpio_command_failed', error=str(exc)[:250])
                self.store.save([outcome])
            return outcome

    def serial_status(self, state, error=None):
        with self.lock:
            self.serial_state = state
            self.serial_state_since = time.monotonic()
            self.serial_error = error
            if state in ('disconnected', 'error', 'starting'):
                self.previous_sample_time = None
                self.decisions = Decisions()

    def read_loop(self):
        if self.replay:
            self.serial_status('replay')
            with Path(self.replay).open('rb') as source:
                for line in source:
                    if not self.running.is_set():
                        break
                    self.store_sample(line.strip())
                    time.sleep(float(self.config.get('replay_interval_s', 0.5)))
            self.serial_status('replay_complete')
            return
        if not self.serial.path:
            return
        backoff = 0.5
        while self.running.is_set():
            fd = None
            try:
                fd = self.serial.open()
                self.serial_status('stabilizing')
                with self.lock:
                    self.serial_firmware_error = None
                settled_at = time.monotonic() + self.serial.settle_s
                self.sample_stabilizes_at = settled_at + float(self.config.get('sensor_settle_s', 2.5))
                stream_requested = False
                while self.running.is_set():
                    lines = self.serial.poll(fd)
                    settled = time.monotonic() >= settled_at
                    for line in lines:
                        line = line.strip()
                        if b'failed to find mpu6050 chip' in line.lower():
                            error = line.decode('utf-8', errors='replace')[:250]
                            with self.lock:
                                self.serial_firmware_error = error
                            self.serial_status('firmware_error', error)
                        elif settled and line:
                            self.store_sample(line)
                    if settled and not stream_requested:
                        self.serial.request_stream(fd)
                        if self.serial_state == 'stabilizing':
                            self.serial_status('waiting_for_frames')
                        stream_requested = True
                    backoff = 0.5
            except (OSError, ImportError, ValueError) as exc:
                self.serial_status('disconnected', str(exc)[:250])
            finally:
                if fd is not None:
                    os.close(fd)
            time.sleep(backoff)
            backoff = min(8, backoff * 2)

    def store_sample(self, line):
        try:
            self.ingest(line)
        except sqlite3.Error as exc:
            print(f'Edge sample write failed: {exc}', file=sys.stderr, flush=True)

    def camera_loop(self):
        camera_path = self.config.get('camera_path')
        while self.running.is_set() and camera_path:
            result = {'checked_at': utc_now(), 'status': 'unavailable'}
            if Path(camera_path).exists():
                try:
                    process = subprocess.run(
                        ['v4l2-ctl', '-d', camera_path, '--stream-mmap=3', '--stream-count=4', '--stream-to=/dev/null'],
                        timeout=7, capture_output=True, check=False,
                    )
                    progress = process.stderr.count(b'<')
                    if process.returncode == 0 and progress >= 4:
                        result.update(status='frame_read_confirmed', frames_read=4, media_stored=False)
                    else:
                        result.update(status='read_error', error=process.stderr.decode(errors='replace').strip()[:250])
                except (OSError, subprocess.TimeoutExpired) as exc:
                    result.update(status='read_error', error=str(exc)[:250])
            self.camera_read = result
            for _ in range(20):
                if not self.running.is_set():
                    break
                time.sleep(1)

    def heartbeat_loop(self):
        next_heartbeat = 0
        while self.running.is_set():
            now = time.monotonic()
            try:
                with self.lock:
                    expired = [target for target, fault in self.faults.items() if fault['until_monotonic'] <= now]
                    for target in expired:
                        self.update_fault_locked(target, 'reset', 0, 'expired')
                with self.demo_lock:
                    if self.sensor_demo and now >= self.sensor_demo.until:
                        self.stop_demo_locked(self.sensor_demo.command_id, 'expired')
                if now >= next_heartbeat:
                    self.store.save([self.record('health', health=self.health())])
                    next_heartbeat = now + 10
            except sqlite3.Error as exc:
                print(f'Edge health write failed: {exc}', file=sys.stderr, flush=True)
            time.sleep(0.25 if expired else 1)

    def update_fault_locked(self, target, mode, duration, source):
        record = self.record('operator_action', action='sensor_fault', target=target,
                             fault_layer='edge_application_sensor_adapter', mode=mode, duration_s=duration,
                             source=source, stimulus_kind='software_fault_injection',
                             previous_mode=self.faults.get(target, {}).get('mode'))
        self.store.save([record])
        if mode == 'reset':
            self.faults.pop(target, None)
            return {'target': target, 'mode': mode}
        self.faults[target] = {'mode': mode, 'until_monotonic': time.monotonic() + duration,
                               'record_id': record['record_id'], 'started_at': record['wall_time']}
        return {'target': target, **self.faults[target]}

    def fault(self, request):
        target, mode = request.get('target'), request.get('mode')
        duration = request.get('duration_s', 30)
        if target not in (*FAULT_TARGETS, 'all') or mode not in ('reset', 'stale', 'read_error', 'disconnected'):
            raise ValueError('unknown sensor fault target or mode')
        if target == 'all' and mode != 'reset':
            raise ValueError('all may only be used with reset')
        if mode != 'reset' and (type(duration) is not int or not 1 <= duration <= 300):
            raise ValueError('duration_s must be between 1 and 300')
        with self.lock:
            if target == 'all':
                return {'faults': [self.update_fault_locked(key, mode, 0, 'request') for key in list(self.faults)]}
            return self.update_fault_locked(target, mode, 0 if mode == 'reset' else duration, 'request')

    def configure(self, request, ota=False):
        version = request.get('version')
        changes = request.get('settings')
        if not isinstance(changes, dict) or changes.keys() - MANAGED_SETTINGS:
            raise ValueError('settings contains unrecognized managed settings')
        if ota:
            checksum = request.get('sha256')
            expected = hashlib.sha256(compact(dict(sorted(changes.items()))).encode()).hexdigest()
            if not isinstance(checksum, str) or not checksum.isascii() or not hmac.compare_digest(checksum, expected):
                self.store.save([self.record('ota', action='config_update_rejected', candidate_version=version,
                                             reason='checksum_mismatch')])
                raise ValueError('configuration SHA-256 mismatch')
        with self.lock:
            previous = self.current['config_version']
            candidate = validated_settings({**self.current, **changes, 'config_version': version})
            if previous == version:
                if candidate != self.current:
                    raise ValueError('an applied version cannot be reused with different settings')
                return self.config_status()
            audit = self.record('ota' if ota else 'operator_action',
                                action='config_update_applied' if ota else 'settings_applied',
                                previous_config_version=previous, applied_config_version=version,
                                changed_keys=sorted(changes), verified_scope='validated_declarative_settings')
            self.store.save([audit], settings=candidate)
            self.current = candidate
            return self.config_status()

    def config_status(self):
        return {'applied_config_version': self.current['config_version'], 'settings': public_settings(self.current),
                'access_evaluation': 'local_camera_trial' if self.vision else 'unavailable'}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        return

    def reply(self, status, data):
        payload = compact(data).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        edge = self.server.edge
        url = urlsplit(self.path)
        try:
            if url.path in ('/health', '/ping'):
                return self.reply(200, edge.health())
            if url.path in ('/records', '/outbox'):
                limit = int(parse_qs(url.query).get('limit', ['200'])[0])
                if not 1 <= limit <= 1000:
                    raise ValueError('limit must be between 1 and 1000')
                return self.reply(200, {'device_id': edge.device_id, 'records': edge.store.pending(limit)})
            if url.path == '/config':
                with edge.lock:
                    data = edge.config_status()
                return self.reply(200, data)
            if url.path == '/camera/frame' and edge.vision:
                return self.reply(200, {'device_id': edge.device_id, **edge.vision.view(frame=True)})
            if url.path == '/camera/policy-check' and edge.vision:
                cases = []
                for policy in POLICIES:
                    settings = {**edge.current, 'access_policy': policy, 'timezone': 'UTC', 'access_window': ['09:00', '17:00']}
                    for known in (True, False):
                        for inside in (True, False):
                            t = datetime(2026, 1, 1, 12 if inside else 20, tzinfo=timezone.utc)
                            allowed, reason = access_decision(settings, 'test profile' if known else None, t)
                            cases.append({'policy': policy, 'known': known, 'inside': inside, 'allowed': allowed, 'reason': reason})
                return self.reply(200, {'device_id': edge.device_id, 'cases': cases, 'scope': 'policy_input_test'})
            return self.reply(404, {'error': 'unknown endpoint'})
        except (ValueError, TypeError) as exc:
            return self.reply(400, {'error': str(exc)})
        except sqlite3.Error as exc:
            return self.reply(503, {'error': str(exc)})

    def do_POST(self):
        edge = self.server.edge
        try:
            if self.headers.get_content_type() != 'application/json':
                return self.reply(415, {'error': 'Content-Type must be application/json'})
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 262144:
                raise ValueError('invalid body size')
            request = json_input(self.rfile.read(length))
            if not isinstance(request, dict):
                raise ValueError('expected a JSON object')
            url = urlsplit(self.path)
            if url.path == '/ack':
                ids = request.get('record_ids')
                if not isinstance(ids, list) or not 1 <= len(ids) <= 1000 or any(
                    not isinstance(item, str) or len(item) != 36 for item in ids
                ):
                    raise ValueError('record_ids must list 1-1000 record IDs')
                return self.reply(200, {'acked': edge.store.ack(ids)})
            if url.path == '/fault':
                return self.reply(200, edge.fault(request))
            if url.path == '/gpio/test':
                result = edge.gpio_test(request)
                return self.reply(200 if result['result'] == 'gpio_command_accepted' else 503, result)
            if url.path == '/gpio/film':
                result = edge.gpio_film(request)
                return self.reply(200 if result['result'] == 'gpio_command_accepted' else 503, result)
            if url.path == '/gpio/film/cancel':
                return self.reply(200, edge.gpio_film(request, cancel=True))
            if url.path == '/sensor-demo':
                return self.reply(200, edge.sensor_demo_action(request))
            if url.path == '/sensor-demo/stop':
                return self.reply(200, edge.sensor_demo_action(request, stop=True))
            if url.path == '/config':
                return self.reply(200, edge.configure(request))
            if url.path == '/ota/config':
                return self.reply(200, edge.configure(request, ota=True))
            if url.path == '/camera/control' and edge.vision:
                return self.reply(200, edge.vision.control(request))
            if url.path == '/camera/enroll' and edge.vision:
                return self.reply(200, edge.vision.enrollment())
            return self.reply(404, {'error': 'unknown endpoint'})
        except (ValueError, TypeError, OverflowError) as exc:
            return self.reply(400, {'error': str(exc)})
        except sqlite3.Error as exc:
            return self.reply(503, {'error': str(exc)})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--db', required=True, type=Path)
    parser.add_argument('--port', type=int, default=8766)
    parser.add_argument('--device-id')
    parser.add_argument('--replay', type=Path)
    args = parser.parse_args()
    config = json_input(args.config.read_text(encoding='utf-8-sig'))
    if not isinstance(config, dict):
        parser.error('config must be a JSON object')
    if args.device_id:
        config['device_id'] = args.device_id
    if not isinstance(config.get('device_id'), str) or not config['device_id'].strip():
        parser.error('device_id is required')
    if args.replay and not args.replay.is_file():
        parser.error('replay file does not exist')
    if config.get('serial_start_command') not in (None, 's\n'):
        parser.error('only the verified sensor_demo.py stream command is supported')
    for key in ('gpio_enabled', 'camera_capture_check'):
        if type(config.get(key, False)) is not bool:
            parser.error(f'{key} must be boolean')
    if config.get('vision'):
        system_packages = '/usr/lib/python3/dist-packages'
        if system_packages not in sys.path and Path(system_packages).is_dir():
            sys.path.append(system_packages)

    def stop(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    edge = Edge(config, args.db, args.replay)
    try:
        with ThreadingHTTPServer(('127.0.0.1', args.port), Handler) as server:
            server.edge = edge
            edge.start()
            print(f'Edge {edge.device_id} listening at http://127.0.0.1:{server.server_port}', flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        edge.running.clear()
        edge.gpio.close()


if __name__ == '__main__':
    main()
