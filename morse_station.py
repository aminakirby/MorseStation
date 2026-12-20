#!/usr/bin/env python3
"""
Morse Station - decode Morse code from an audio input and send typed text
as Morse, either as an audio tone or by keying a radio in CW mode through
the DTR or RTS line of a serial port (e.g. the FT-991A "Standard COM Port").

Runs on Windows and Linux (including Raspberry Pi 4/5).

Requirements:  pip install numpy sounddevice pyserial
               (Linux also needs: sudo apt install python3-tk libportaudio2)
Run:           python morse_station.py
"""

import bisect
import ctypes
import json
import math
import os
import queue
import re
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox
from tkinter.scrolledtext import ScrolledText

try:
    import numpy as np
    import sounddevice as sd
except ImportError:
    print("Missing dependencies. Install them with:\n    pip install numpy sounddevice pyserial")
    sys.exit(1)

try:
    import serial
    import serial.tools.list_ports
except ImportError:  # keying is unavailable, audio still works
    serial = None

IS_WINDOWS = sys.platform == 'win32'
MONO_FONT = 'Consolas' if IS_WINDOWS else 'DejaVu Sans Mono'
SAMPLE_RATES = (48000, 44100)  # tried if a device refuses its default rate


def _rates(info):
    """Sample rates to try for a device: its default first, then common ones."""
    rates = [int(info['default_samplerate'])]
    return rates + [r for r in SAMPLE_RATES if r not in rates]


# --------------------------------------------------------------------------
# Morse tables
# --------------------------------------------------------------------------

MORSE = {
    'A': '.-', 'B': '-...', 'C': '-.-.', 'D': '-..', 'E': '.', 'F': '..-.',
    'G': '--.', 'H': '....', 'I': '..', 'J': '.---', 'K': '-.-', 'L': '.-..',
    'M': '--', 'N': '-.', 'O': '---', 'P': '.--.', 'Q': '--.-', 'R': '.-.',
    'S': '...', 'T': '-', 'U': '..-', 'V': '...-', 'W': '.--', 'X': '-..-',
    'Y': '-.--', 'Z': '--..',
    '0': '-----', '1': '.----', '2': '..---', '3': '...--', '4': '....-',
    '5': '.....', '6': '-....', '7': '--...', '8': '---..', '9': '----.',
    '.': '.-.-.-', ',': '--..--', '?': '..--..', "'": '.----.', '!': '-.-.--',
    '/': '-..-.', '(': '-.--.', ')': '-.--.-', '&': '.-...', ':': '---...',
    ';': '-.-.-.', '=': '-...-', '+': '.-.-.', '-': '-....-', '_': '..--.-',
    '"': '.-..-.', '$': '...-..-', '@': '.--.-.',
}
REVERSE = {v: k for k, v in MORSE.items()}
REVERSE.update({
    '...-.-': '<SK>', '-.-.-': '<KA>', '........': '<HH>', '...-.': '<SN>',
    '.-.-': '<AA>', '-.--.': '(',
})


def tokenize(text):
    """Split text into (morse_code | None-for-word-space, start_idx, end_idx).
    Prosigns can be written as <AR>, <SK>, etc. (letters sent with no gap)."""
    tokens = []
    up = text.upper()
    i = 0
    while i < len(up):
        ch = up[i]
        if ch.isspace():
            j = i
            while j < len(up) and up[j].isspace():
                j += 1
            tokens.append((None, i, j))
            i = j
            continue
        if ch == '<':
            j = up.find('>', i)
            if j > i + 1:
                code = ''.join(MORSE.get(c, '') for c in up[i + 1:j])
                if code:
                    tokens.append((code, i, j + 1))
                i = j + 1
                continue
        code = MORSE.get(ch)
        if code:
            tokens.append((code, i, i + 1))
        i += 1
    return tokens


def key_segments(text, wpm, eff_wpm):
    """Turn text into Morse timing: a list of (key_down, seconds, (text_start, text_end) | None).
    The text span is set on the first element of each character."""
    unit = 1.2 / wpm
    if eff_wpm < wpm:
        # ARRL Farnsworth timing: characters at `wpm`, extra spacing to reach `eff_wpm`
        ta = (60.0 * wpm - 37.2 * eff_wpm) / (eff_wpm * wpm)
        char_gap, word_gap = 3.0 * ta / 19.0, 7.0 * ta / 19.0
    else:
        char_gap, word_gap = 3.0 * unit, 7.0 * unit

    segs = []          # (is_tone, seconds, mark_info or None)
    pending_gap = 0.0
    for code, a, b in tokenize(text):
        if code is None:
            if pending_gap:
                pending_gap = word_gap
            continue
        if pending_gap:
            segs.append((False, pending_gap, None))
        for k, el in enumerate(code):
            if k:
                segs.append((False, unit, None))
            segs.append((True, unit if el == '.' else 3 * unit, (a, b) if k == 0 else None))
        pending_gap = char_gap
    segs.append((False, 0.15, None))  # short tail
    return segs


def build_audio(text, fs, wpm, eff_wpm, freq, volume, rise_ms):
    """Render text to a float32 numpy array of Morse audio.
    Returns (audio, marks) where marks = [(sample_start, sample_end, text_start, text_end)]."""
    segs = key_segments(text, wpm, eff_wpm)
    rise = max(1, int(rise_ms / 1000.0 * fs))
    out, marks = [], []
    n0 = 0
    cur = None
    for tone, sec, mark in segs:
        n = int(round(sec * fs))
        if mark is not None:
            if cur:
                marks.append((cur[0], n0, cur[1], cur[2]))
            cur = (n0, mark[0], mark[1])
        if tone:
            idx = np.arange(n0, n0 + n)
            s = np.sin(2 * np.pi * freq * idx / fs)
            r = min(rise, n // 2)
            if r > 0:
                ramp = 0.5 - 0.5 * np.cos(np.pi * np.arange(r) / r)
                s[:r] *= ramp
                s[n - r:] *= ramp[::-1]
            out.append((s * volume).astype(np.float32))
        else:
            out.append(np.zeros(n, np.float32))
        n0 += n
    if cur:
        marks.append((cur[0], n0, cur[1], cur[2]))
    audio = np.concatenate(out) if out else np.zeros(0, np.float32)
    return audio, marks


# --------------------------------------------------------------------------
# Decoder
# --------------------------------------------------------------------------

class Decoder:
    HOP_S = 0.005  # analysis step (5 ms)

    def __init__(self, out_q):
        self.out_q = out_q
        # user settings (written from the GUI thread)
        self.pitch = 700.0
        self.auto_pitch = True
        self.wpm = 20.0
        self.auto_wpm = True
        self.bandwidth = 120.0
        self.squelch_db = 10.0
        self.space_units = 5.0
        # status (read by the GUI thread)
        self.snr_db = 0.0
        self.thr_db = 0.0
        self.key = False
        self.est_wpm = 20.0
        self.running = False
        self.stream = None
        self.thread = None
        self._reset_req = False
        self.fs = 48000
        self._init_state()

    # ---- control -------------------------------------------------------
    def request_timing_reset(self):
        self._reset_req = True

    def start(self, device):
        self.stop()
        info = sd.query_devices(device, 'input')
        self.audio_q = queue.Queue()
        # Some devices (e.g. Linux ALSA "hw:" devices) only open in stereo or at
        # certain rates: try mono at the default rate first, then the others.
        chans = [1] + ([int(info['max_input_channels'])] if info['max_input_channels'] > 1 else [])
        last_err = None
        for fs in _rates(info):
            for ch in chans:
                try:
                    self.stream = sd.InputStream(device=device, channels=ch, samplerate=fs,
                                                 dtype='float32', callback=self._audio_cb)
                    break
                except sd.PortAudioError as e:
                    last_err = e
            if self.stream is not None:
                break
        if self.stream is None:
            raise last_err
        self.fs = fs
        self._init_state()
        self.running = True
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        self.stream.start()

    def stop(self):
        self.running = False
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None
        if self.thread is not None:
            self.thread.join(timeout=1.0)
            self.thread = None
        self.key = False
        self.snr_db = 0.0

    # ---- internals -----------------------------------------------------
    def _init_state(self):
        self.t = 0.0
        self.noise = 1e-4
        self.peak = 1e-4
        self.key = False
        self.cand_count = 0
        self.last_change = 0.0
        self.code = ''
        self.need_space = False
        self._ref_key = None
        self._buf = np.zeros(0, np.float32)
        self._spec_buf = np.zeros(0, np.float32)
        self._spec_count = 0
        self._pitch_cand = None
        self._reset_timing()

    def _reset_timing(self):
        u = 1.2 / max(1.0, self.wpm)
        self.dit_avg = u
        self.dah_avg = 3 * u
        self.est_wpm = self.wpm
        self._reset_req = False

    def _audio_cb(self, indata, frames, time_info, status):
        self.audio_q.put(indata[:, 0].copy())

    def _run(self):
        while self.running:
            try:
                data = self.audio_q.get(timeout=0.1)
            except queue.Empty:
                continue
            self.feed(data)

    def feed(self, data):
        """Process a block of mono float32 samples."""
        if self._reset_req:
            self._reset_timing()
        fs = self.fs
        # auto pitch: periodic spectrum analysis
        if self.auto_pitch:
            n_fft = 1 << int(math.ceil(math.log2(fs * 0.085)))
            self._spec_buf = np.concatenate([self._spec_buf, data])[-n_fft:]
            self._spec_count += len(data)
            if self._spec_count >= fs * 0.1 and len(self._spec_buf) == n_fft:
                self._spec_count = 0
                self._analyze_pitch(self._spec_buf)

        self._buf = np.concatenate([self._buf, data])
        hop = max(1, int(fs * self.HOP_S))
        win = max(32, int(1.5 * fs / max(20.0, self.bandwidth)))
        dt = hop / fs
        while len(self._buf) >= max(win, hop):
            self._process(self._buf[:win], dt)
            self._buf = self._buf[hop:]

    def _analyze_pitch(self, x):
        X = np.abs(np.fft.rfft(x * np.hanning(len(x)))) ** 2
        lo = int(200 * len(x) / self.fs)
        hi = int(1500 * len(x) / self.fs)
        band = X[lo:hi]
        if len(band) < 3:
            return
        k = int(np.argmax(band))
        if band[k] < 30 * np.median(band):
            self._pitch_cand = None
            return
        i = lo + k
        a, b, c = (np.log(X[i - 1] + 1e-20), np.log(X[i] + 1e-20),
                   np.log(X[i + 1] + 1e-20))
        denom = a - 2 * b + c
        off = 0.5 * (a - c) / denom if denom != 0 else 0.0
        f = (i + off) * self.fs / len(x)
        if self._pitch_cand is not None and abs(f - self._pitch_cand) < 25:
            if abs(f - self.pitch) > self.bandwidth / 2:
                self.pitch = f
            else:
                self.pitch += 0.3 * (f - self.pitch)
        self._pitch_cand = f

    def _process(self, frame, dt):
        win = len(frame)
        key = (round(self.pitch, 1), win)
        if key != self._ref_key:
            n = np.arange(win)
            w = np.hanning(win)
            self._ref = (w * np.exp(-2j * np.pi * key[0] * n / self.fs)).astype(np.complex64)
            self._ref_norm = 2.0 / w.sum()
            self._ref_key = key
        mag = abs(np.dot(frame, self._ref)) * self._ref_norm + 1e-9

        # track noise floor and signal peak
        if mag < self.noise:
            self.noise += (mag - self.noise) * 0.05
        else:
            # adapt quickly during the first 0.5 s so the floor settles fast
            self.noise += (mag - self.noise) * (0.05 if self.t < 0.5 else 0.0015)
        if mag > self.peak:
            self.peak += (mag - self.peak) * 0.5
        else:
            self.peak += (mag - self.peak) * 0.002

        rng = self.peak - self.noise
        hi = self.noise + 0.5 * rng
        lo = self.noise + 0.4 * rng
        sq = self.noise * 10 ** (self.squelch_db / 20.0)
        if self.t < 0.5:
            raw = False  # warming up
        else:
            raw = (mag > lo) if self.key else (mag > hi and mag > sq)

        self.snr_db = 20 * math.log10(mag / self.noise)
        self.thr_db = 20 * math.log10(max(hi, sq) / self.noise)

        # debounce: need 2 consecutive hops in the new state
        if raw != self.key:
            self.cand_count += 1
            if self.cand_count >= 2:
                self.key = raw
                self.cand_count = 0
                edge_t = self.t - dt
                dur = edge_t - self.last_change
                self.last_change = edge_t
                if not raw:
                    self._mark(dur)
        else:
            self.cand_count = 0

        if not self.key:
            self._check_gap()
        self.t += dt

    def _unit(self):
        if self.auto_wpm:
            return (self.dit_avg + self.dah_avg / 3.0) / 2.0
        return 1.2 / max(1.0, self.wpm)

    def _mark(self, dur):
        if dur < max(0.008, 0.25 * (self.dit_avg if self.auto_wpm else self._unit())):
            return  # glitch
        if self.auto_wpm:
            thr = (self.dit_avg + self.dah_avg) / 2.0
        else:
            thr = 2.0 * self._unit()
        if dur < thr:
            self.code += '.'
            if self.auto_wpm:
                self.dit_avg += 0.25 * (dur - self.dit_avg)
                self.dah_avg = min(max(self.dah_avg, 2 * self.dit_avg), 4 * self.dit_avg)
        else:
            self.code += '-'
            if self.auto_wpm:
                d = min(dur, 2 * self.dah_avg)
                self.dah_avg += 0.25 * (d - self.dah_avg)
                self.dit_avg = min(max(self.dit_avg, self.dah_avg / 4), self.dah_avg / 2)
        if self.auto_wpm:
            # keep within 5..60 WPM
            self.dit_avg = min(max(self.dit_avg, 1.2 / 60), 1.2 / 5)
            self.dah_avg = min(max(self.dah_avg, 3.6 / 60), 3.6 / 5)
            self.est_wpm = 1.2 / self._unit()
        else:
            self.est_wpm = self.wpm
        if len(self.code) > 9:
            self._flush_char()

    def _check_gap(self):
        gap = self.t - self.last_change
        u = self._unit()
        if self.code and gap > 2.0 * u:
            self._flush_char()
        if self.need_space and gap > self.space_units * u:
            self.out_q.put(' ')
            self.need_space = False

    def _flush_char(self):
        self.out_q.put(REVERSE.get(self.code, '*'))
        self.code = ''
        self.need_space = True


# --------------------------------------------------------------------------
# Player
# --------------------------------------------------------------------------

class Player:
    def __init__(self):
        self.stream = None
        self.buf = np.zeros(0, np.float32)
        self.pos = 0
        self.marks = []
        self.done = True

    def play(self, audio, fs, device, marks):
        self.stop()
        info = sd.query_devices(device, 'output')
        ch = max(1, min(2, int(info['max_output_channels'])))
        self.buf, self.pos, self.marks, self.done = audio, 0, marks, False
        self.stream = sd.OutputStream(device=device, samplerate=fs, channels=ch,
                                      dtype='float32', callback=self._cb,
                                      finished_callback=self._finished)
        self.stream.start()

    def _cb(self, outdata, frames, time_info, status):
        chunk = self.buf[self.pos:self.pos + frames]
        n = len(chunk)
        outdata[:n] = chunk[:, None]
        outdata[n:] = 0
        self.pos += frames
        if n < frames:
            raise sd.CallbackStop()

    def _finished(self):
        self.done = True

    def current_mark(self):
        starts = [m[0] for m in self.marks]
        i = bisect.bisect_right(starts, self.pos) - 1
        if 0 <= i < len(self.marks) and self.pos < self.marks[i][1]:
            return self.marks[i]
        return None

    def stop(self):
        if self.stream is not None:
            try:
                self.stream.abort()
                self.stream.close()
            except Exception:
                pass
            self.stream = None
        self.done = True


# --------------------------------------------------------------------------
# Keyer (serial DTR/RTS keying of a radio in CW mode)
# --------------------------------------------------------------------------

def list_serial_ports():
    """[(device, label)] for the serial ports on this computer."""
    if serial is None:
        return []
    out = []
    for p in sorted(serial.tools.list_ports.comports(), key=lambda p: p.device):
        desc = p.description or ''
        # Yaesu radios (FT-991A and others) use a CP2105 chip with two ports. Windows
        # names them "Enhanced" and "Standard"; on Linux the name can be missing, so
        # tell them apart by USB interface: 0 = Enhanced (CAT), 1 = Standard (keying).
        if (p.vid, p.pid) == (0x10C4, 0xEA70) and not any(
                w in desc.lower() for w in ('standard', 'enhanced')):
            loc = p.location or ''
            if loc.endswith('.1'):
                desc += ' - Standard Com Port'
            elif loc.endswith('.0'):
                desc += ' - Enhanced Com Port'
        out.append((p.device, f"{p.device}: {desc}"))
    return out


class Keyer:
    """Keys a transmitter by switching the DTR or RTS line of a serial port.
    The radio does the rest (CW mode, break-in on, PC keying set to that line).
    Timing runs on a schedule fixed at the start, so small delays don't add up."""

    def __init__(self):
        self.ser = None
        self.port = None
        self.line = 'DTR'
        self.thread = None
        self._stop_ev = threading.Event()
        self.marks = []
        self.t0 = 0.0
        self.done = True
        self.error = None

    # ---- port ----------------------------------------------------------
    def open(self, port, line):
        if self.ser is not None and self.ser.is_open and port == self.port:
            if line != self.line:
                self._release()
                self.line = line
            return
        self.close()
        s = serial.Serial()
        s.port = port
        # pyserial raises DTR and RTS on open by default: keep both low so the
        # radio is not keyed (or put into transmit) by opening the port
        s.dtr = False
        s.rts = False
        s.open()
        self.ser, self.port, self.line = s, port, line
        self._release()

    def close(self):
        self.stop()
        if self.ser is not None:
            try:
                self._release()
                self.ser.close()
            except Exception:
                pass
        self.ser, self.port = None, None

    def _set(self, down):
        if self.line == 'RTS':
            self.ser.rts = down
        else:
            self.ser.dtr = down

    def _release(self):
        self.ser.dtr = False
        self.ser.rts = False

    # ---- sending -------------------------------------------------------
    def send(self, segs):
        """Key the segments from key_segments() in a background thread."""
        self.stop()
        edges, marks = [], []
        t, cur = 0.0, None
        for down, sec, mark in segs:
            if mark is not None:
                if cur:
                    marks.append((cur[0], t, cur[1], cur[2]))
                cur = (t, mark[0], mark[1])
            edges.append((t, down))
            t += sec
        if cur:
            marks.append((cur[0], t, cur[1], cur[2]))
        edges.append((t, False))
        self.marks, self.done, self.error = marks, False, None
        self._stop_ev.clear()
        self.t0 = time.perf_counter()
        self.thread = threading.Thread(target=self._run, args=(edges,), daemon=True)
        self.thread.start()
        return t

    def _run(self, edges):
        fine_timer = _fine_timer(True)
        old_switch = sys.getswitchinterval()
        sys.setswitchinterval(0.0005)  # don't wait long for the GIL at an edge
        _boost_thread_priority()
        state = False
        try:
            self.t0 = time.perf_counter()
            for t, down in edges:
                if not self._wait_until(self.t0 + t):
                    break
                if down != state:
                    self._set(down)
                    state = down
        except Exception as e:
            self.error = str(e)
        finally:
            try:
                self._release()
            except Exception:
                pass
            sys.setswitchinterval(old_switch)
            if fine_timer:
                _fine_timer(False)
            self.done = True

    def _wait_until(self, target):
        """Sleep, then spin for the last ~2 ms. False if stopped."""
        while True:
            if self._stop_ev.is_set():
                return False
            left = target - time.perf_counter()
            if left <= 0:
                return True
            if left > 0.003:
                time.sleep(min(left - 0.002, 0.05))

    def current_mark(self):
        pos = time.perf_counter() - self.t0
        starts = [m[0] for m in self.marks]
        i = bisect.bisect_right(starts, pos) - 1
        if 0 <= i < len(self.marks) and pos < self.marks[i][1]:
            return self.marks[i]
        return None

    def stop(self):
        self._stop_ev.set()
        if self.thread is not None:
            self.thread.join(timeout=1.0)
            self.thread = None
        self.done = True


def _fine_timer(on):
    """Ask Windows for 1 ms timer resolution while keying."""
    if sys.platform != 'win32':
        return False
    try:
        if on:
            ctypes.windll.winmm.timeBeginPeriod(1)
        else:
            ctypes.windll.winmm.timeEndPeriod(1)
        return True
    except Exception:
        return False


def _boost_thread_priority():
    if sys.platform == 'win32':
        try:
            k = ctypes.windll.kernel32
            k.SetThreadPriority(k.GetCurrentThread(), 2)  # THREAD_PRIORITY_HIGHEST
        except Exception:
            pass


# --------------------------------------------------------------------------
# Common phrases
# --------------------------------------------------------------------------

# Fill-in fields a phrase can use as {KEY}: (key, label, entry width)
FIELDS = [
    ('CALL', 'Their call', 9), ('NAME', 'Their name', 9), ('RST', 'RST', 5),
    ('MYCALL', 'My call', 9), ('MYNAME', 'My name', 9),
    ('QTH', 'QTH', 12), ('RIG', 'Rig', 12), ('PWR', 'Power', 6),
    ('ANT', 'Antenna', 12), ('WX', 'WX', 16),
]
FIELD_KEYS = [k for k, _, _ in FIELDS]
FIELD_LABELS = {k: l for k, l, _ in FIELDS}

DEFAULT_FIELDS = {'RST': '599'}
DEFAULT_PHRASES = [
    {'name': 'QRL?', 'text': 'QRL?'},
    {'name': 'CQ', 'text': 'CQ CQ CQ DE {MYCALL} {MYCALL} {MYCALL} K'},
    {'name': 'Answer CQ', 'text': '{CALL} DE {MYCALL} {MYCALL} K'},
    {'name': 'Report', 'text': '{CALL} DE {MYCALL} TNX FER CALL <BT> UR RST {RST} {RST} <BT> '
                               'NAME {MYNAME} {MYNAME} <BT> QTH {QTH} {QTH} <BT> '
                               'HW? <AR> {CALL} DE {MYCALL} <KN>'},
    {'name': 'Rig', 'text': 'RIG {RIG} <BT> PWR {PWR} <BT> ANT {ANT} <BT>'},
    {'name': 'Weather', 'text': 'WX {WX} <BT>'},
    {'name': '73', 'text': 'TNX FER QSO {NAME} 73 <SK> {CALL} DE {MYCALL} TU'},
    {'name': 'AGN?', 'text': 'AGN? AGN?'},
    {'name': 'QRZ?', 'text': 'QRZ? DE {MYCALL} K'},
    {'name': '', 'text': ''},
]
PHRASE_SLOTS = 10  # always exactly this many phrase buttons


def fit_slots(phrases):
    """Pad (or trim) the phrase list to exactly PHRASE_SLOTS slots; empty slots are blank."""
    phrases = list(phrases)[:PHRASE_SLOTS]
    return phrases + [{'name': '', 'text': ''} for _ in range(PHRASE_SLOTS - len(phrases))]

_FIELD_RE = re.compile(r'\{\s*([A-Za-z]+)\s*\}')


def fill_phrase(text, values):
    """Replace {FIELD} with its value. Returns (text, missing_fields, unknown_fields)."""
    missing, unknown = [], []

    def sub(m):
        key = m.group(1).upper()
        if key not in FIELD_LABELS:
            if m.group(0) not in unknown:
                unknown.append(m.group(0))
            return m.group(0)
        val = values.get(key, '').strip()
        if not val and key not in missing:
            missing.append(key)
        return val

    return _FIELD_RE.sub(sub, text), missing, unknown


def settings_path():
    """Windows: %APPDATA%\\MorseStation\\settings.json
    Linux:   ~/.config/MorseStation/settings.json"""
    if IS_WINDOWS:
        base = os.environ.get('APPDATA') or os.path.expanduser('~')
    else:
        base = os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config')
    return os.path.join(base, 'MorseStation', 'settings.json')


def legacy_settings_path():
    """Where an earlier version saved phrases: next to MorseStation.exe or this script."""
    if getattr(sys, 'frozen', False):
        base = os.path.dirname(sys.executable)
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, 'MorseStation_phrases.json')


class PhraseEditor(tk.Toplevel):
    """Edit, clear and reorder the 10 phrase slots."""

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.title("Edit phrases")
        self.geometry("720x420")
        self.minsize(600, 360)
        self.transient(app)
        self.sel = 0  # slot being edited

        left = ttk.Frame(self)
        left.pack(side='left', fill='y', padx=(8, 4), pady=8)
        self.lst = tk.Listbox(left, width=22, exportselection=False)
        self.lst.pack(fill='y', expand=True)
        self.lst.bind('<<ListboxSelect>>', lambda e: self._load_selected())
        mv = ttk.Frame(left)
        mv.pack(fill='x', pady=(4, 0))
        self.move_btns = [ttk.Button(mv, text="▲ Up", width=7, command=lambda: self._move(-1)),
                          ttk.Button(mv, text="▼ Down", width=7, command=lambda: self._move(1))]
        self.move_btns[0].pack(side='left')
        self.move_btns[1].pack(side='left', padx=4)

        right = ttk.Frame(self)
        right.pack(side='left', fill='both', expand=True, padx=(4, 8), pady=8)
        ttk.Label(right, text="Button name").pack(anchor='w')
        self.name_var = tk.StringVar()
        ttk.Entry(right, textvariable=self.name_var).pack(fill='x')
        ttk.Label(right, text="Text to send").pack(anchor='w', pady=(8, 0))
        self.txt = tk.Text(right, height=6, wrap='word', font=(MONO_FONT, 12))
        self.txt.pack(fill='both', expand=True)
        self.txt.bind('<<Modified>>', self._text_modified)
        self.name_var.trace_add('write', lambda *a: self._update_preview())
        fields = '  '.join('{' + k + '}' for k in FIELD_KEYS)
        ttk.Label(right, text=f"Fill-in fields: {fields}\nProsigns: <AR> <SK> <BT> <KN>",
                  style='Hint.TLabel', wraplength=440, justify='left').pack(anchor='w', pady=(4, 0))
        self.preview = ttk.Label(right, text='', style='Preview.TLabel', wraplength=440, justify='left')
        self.preview.pack(anchor='w', pady=(4, 0))

        btns = ttk.Frame(right)
        btns.pack(fill='x', pady=(8, 0))
        ttk.Button(btns, text="Save", command=self._save).pack(side='left')
        ttk.Button(btns, text="Clear", command=self._clear).pack(side='left', padx=4)
        ttk.Button(btns, text="Close", command=self.destroy).pack(side='right')

        self._fill_list()
        self._select(0)
        app.theme_widget_tree(self)

    def _fill_list(self):
        self.lst.delete(0, 'end')
        for n, p in enumerate(self.app.phrases):
            self.lst.insert('end', f"{n + 1}. {p['name'] or '(empty)'}")

    def _select(self, i):
        self.lst.selection_clear(0, 'end')
        self.lst.selection_set(i)
        self.lst.see(i)
        self._load_selected()

    def _load_selected(self):
        cur = self.lst.curselection()
        if not cur:
            return
        self.sel = cur[0]
        p = self.app.phrases[self.sel]
        self.name_var.set(p['name'])
        self.txt.delete('1.0', 'end')
        self.txt.insert('1.0', p['text'])
        self._update_preview()

    def _text_modified(self, e):
        self.txt.edit_modified(False)
        self._update_preview()

    def _update_preview(self):
        text = self.txt.get('1.0', 'end-1c').strip()
        filled, missing, unknown = fill_phrase(text, self.app.field_values())
        msg = f"Preview: {filled}" if text else ''
        if unknown:
            msg += f"\n⚠ Unknown field: {' '.join(unknown)}"
        if missing:
            msg += f"\n(Blank for now: {', '.join(FIELD_LABELS[k] for k in missing)})"
        self.preview.config(text=msg)

    def _save(self):
        name = self.name_var.get().strip()
        text = ' '.join(self.txt.get('1.0', 'end-1c').split())
        if not name or not text:
            messagebox.showwarning("Missing", "Give the phrase a button name and some text.", parent=self)
            return
        _, _, unknown = fill_phrase(text, {})
        if unknown:
            messagebox.showwarning(
                "Unknown field",
                f"{' '.join(unknown)} isn't a fill-in field.\n\nUse one of: "
                + ' '.join('{' + k + '}' for k in FIELD_KEYS), parent=self)
            return
        i = self.sel
        self.app.phrases[i] = {'name': name, 'text': text}
        self.app.phrases_changed()
        self._fill_list()
        self._select(i)

    def _clear(self):
        p = self.app.phrases[self.sel]
        if not p['name'] and not p['text']:
            return
        if not messagebox.askyesno("Clear slot", f"Clear slot {self.sel + 1} (\"{p['name']}\")?",
                                   parent=self):
            return
        self.app.phrases[self.sel] = {'name': '', 'text': ''}
        self.app.phrases_changed()
        self._fill_list()
        self._select(self.sel)

    def _move(self, d):
        j = self.sel + d
        ph = self.app.phrases
        if not 0 <= j < len(ph):
            return
        ph[self.sel], ph[j] = ph[j], ph[self.sel]
        self.app.phrases_changed()
        self._fill_list()
        self._select(j)


# --------------------------------------------------------------------------
# Light / dark theme
# --------------------------------------------------------------------------

THEME_LIGHT, THEME_DARK = "Light", "Dark"
THEME_SYSTEM = "Match Windows" if IS_WINDOWS else "Match system"
THEMES = [THEME_LIGHT, THEME_DARK, THEME_SYSTEM]
SYSTEM_THEME_NAMES = ("Match Windows", "Match system")  # either may be in saved settings

DARK = {
    'bg': '#202124', 'field': '#2b2c30', 'button': '#34363b', 'active': '#3f4248',
    'fg': '#e8e8e8', 'muted': '#9aa0a6', 'disabled': '#6b6f75', 'border': '#45484e',
    'select': '#264f78', 'preview': '#6cb4ff',
}


def system_uses_dark():
    """True if the desktop is set to a dark theme (Windows, or Linux GNOME/GTK)."""
    if not IS_WINDOWS:
        return _linux_uses_dark()
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            return winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0
    except Exception:
        return False


def _linux_uses_dark():
    import subprocess

    def gsetting(key):
        try:
            r = subprocess.run(['gsettings', 'get', 'org.gnome.desktop.interface', key],
                               capture_output=True, text=True, timeout=1)
            return r.stdout.strip().strip("'").lower()
        except Exception:
            return ''

    if gsetting('color-scheme') == 'prefer-dark':
        return True
    names = [gsetting('gtk-theme')]
    try:  # GTK settings file (used by Raspberry Pi OS and others)
        ini = os.path.join(os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config'),
                           'gtk-3.0', 'settings.ini')
        with open(ini, encoding='utf-8') as f:
            for line in f:
                k, _, v = line.partition('=')
                k, v = k.strip(), v.strip().lower()
                if k == 'gtk-application-prefer-dark-theme' and v in ('1', 'true'):
                    return True
                if k == 'gtk-theme-name':
                    names.append(v)
    except OSError:
        pass
    # e.g. "Adwaita-dark", or "PiXnoir" (Raspberry Pi OS dark theme)
    return any('dark' in n or 'noir' in n for n in names)


def set_dark_title_bar(window, dark):
    """Ask Windows 10/11 to draw this window's title bar dark (or light)."""
    if sys.platform != 'win32':
        return
    try:
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        val = ctypes.c_int(1 if dark else 0)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (newer, older builds)
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val),
                                                          ctypes.sizeof(val)) == 0:
                break
        # redraw the frame now: SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER
        ctypes.windll.user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x20 | 0x2 | 0x1 | 0x4)
    except Exception:
        pass


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------

class App(tk.Tk):
    METHOD_AUDIO = "Audio tone (sound card)"
    METHOD_KEY = "Key radio (serial, CW mode)"

    def __init__(self):
        super().__init__()
        self.title("Morse Station")
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w, h = min(860, sw), min(880, sh - 60)  # leave room for a taskbar
        self.geometry(f"{w}x{h}")
        self.minsize(min(760, w), min(720, h))

        self.rx_q = queue.Queue()
        self.decoder = Decoder(self.rx_q)
        self.player = Player()
        self.keyer = Keyer()
        self.tx_active = self.player
        self.playing = False
        self.in_devs, self.out_devs, self.ports = [], [], []
        self.tx_highlight = True
        self.editor = None
        self._load_settings()
        self._init_theme()

        self._build_ui()
        self._restore_settings()
        self._apply_theme()
        self._refresh_devices()
        self._refresh_ports()
        self._tx_method_changed()
        self._apply_rx()
        self._watch_settings()
        self.after(40, self._poll)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---- helpers -------------------------------------------------------
    @staticmethod
    def _get(var, default):
        try:
            return var.get()
        except (tk.TclError, ValueError):
            return default

    def _spin(self, parent, label, var, lo, hi, inc, width=6, col=0, row=0):
        ttk.Label(parent, text=label).grid(row=row, column=col, sticky='e', padx=(8, 2), pady=2)
        sb = ttk.Spinbox(parent, from_=lo, to=hi, increment=inc, textvariable=var, width=width)
        sb.grid(row=row, column=col + 1, sticky='w', pady=2)
        return sb

    # ---- layout --------------------------------------------------------
    def _build_ui(self):
        pad = dict(padx=8, pady=4)

        # Theme
        top = ttk.Frame(self)
        top.pack(fill='x', padx=8, pady=(6, 0))
        self.theme_combo = ttk.Combobox(top, state='readonly', width=15, values=THEMES)
        self.theme_combo.set(THEME_LIGHT)
        self.theme_combo.pack(side='right')
        self.theme_combo.bind('<<ComboboxSelected>>', lambda e: (self._apply_theme(),
                                                                self._schedule_save()))
        ttk.Label(top, text="Theme").pack(side='right', padx=(0, 4))

        # Devices
        dev = ttk.LabelFrame(self, text="Audio devices")
        dev.pack(fill='x', **pad)
        ttk.Label(dev, text="Input:").grid(row=0, column=0, sticky='e', padx=4, pady=2)
        self.in_combo = ttk.Combobox(dev, state='readonly', width=60)
        self.in_combo.grid(row=0, column=1, sticky='we', pady=2)
        self.in_combo.bind('<<ComboboxSelected>>', lambda e: (self._remember_device('input'),
                                                            self._restart_rx_if_running()))
        ttk.Label(dev, text="Output:").grid(row=1, column=0, sticky='e', padx=4, pady=2)
        self.out_combo = ttk.Combobox(dev, state='readonly', width=60)
        self.out_combo.bind('<<ComboboxSelected>>', lambda e: self._remember_device('output'))
        self.out_combo.grid(row=1, column=1, sticky='we', pady=2)
        ttk.Button(dev, text="Refresh", command=lambda: self._refresh_devices(rescan=True)).grid(
            row=0, column=2, rowspan=2, padx=8)
        dev.columnconfigure(1, weight=1)

        # Receive
        rx = ttk.LabelFrame(self, text="Receive (decode)")
        rx.pack(fill='both', expand=True, **pad)
        ctl = ttk.Frame(rx)
        ctl.pack(fill='x')

        self.rx_pitch = tk.DoubleVar(value=700)
        self.rx_auto_pitch = tk.BooleanVar(value=True)
        self.rx_wpm = tk.DoubleVar(value=20)
        self.rx_auto_wpm = tk.BooleanVar(value=True)
        self.rx_bw = tk.DoubleVar(value=120)
        self.rx_sq = tk.DoubleVar(value=10)
        self.rx_space = tk.DoubleVar(value=5)

        self._spin(ctl, "Pitch (Hz)", self.rx_pitch, 200, 1500, 10, col=0)
        ttk.Checkbutton(ctl, text="Auto", variable=self.rx_auto_pitch).grid(row=0, column=2, sticky='w')
        self._spin(ctl, "WPM", self.rx_wpm, 5, 60, 1, col=3)
        ttk.Checkbutton(ctl, text="Auto", variable=self.rx_auto_wpm).grid(row=0, column=5, sticky='w')
        self._spin(ctl, "Bandwidth (Hz)", self.rx_bw, 30, 500, 10, col=6)
        self._spin(ctl, "Squelch (dB)", self.rx_sq, 0, 40, 1, col=0, row=1)
        self._spin(ctl, "Word gap (units)", self.rx_space, 3, 10, 0.5, col=3, row=1)

        for v in (self.rx_pitch, self.rx_auto_pitch, self.rx_wpm, self.rx_auto_wpm,
                  self.rx_bw, self.rx_sq, self.rx_space):
            v.trace_add('write', lambda *a: self._apply_rx())
        self.rx_wpm.trace_add('write', lambda *a: self.decoder.request_timing_reset())
        self.rx_auto_wpm.trace_add('write', lambda *a: self.decoder.request_timing_reset())

        status = ttk.Frame(rx)
        status.pack(fill='x', pady=4)
        self.rx_btn = ttk.Button(status, text="Start listening", command=self._toggle_rx)
        self.rx_btn.pack(side='left', padx=8)
        self.led = tk.Canvas(status, width=18, height=18, highlightthickness=0)
        self.led.pack(side='left')
        self.led_item = self.led.create_oval(2, 2, 16, 16, fill='#444', outline='#222')
        self.meter = tk.Canvas(status, width=220, height=16, bg='#222', highlightthickness=0)
        self.meter.pack(side='left', padx=8)
        self.meter_bar = self.meter.create_rectangle(0, 0, 0, 16, fill='#3a3', width=0)
        self.meter_thr = self.meter.create_line(0, 0, 0, 16, fill='#f44', width=2)
        self.rx_stat = ttk.Label(status, text="Stopped")
        self.rx_stat.pack(side='left', padx=8)
        ttk.Button(status, text="Clear", command=lambda: self.rx_text.delete('1.0', 'end')).pack(
            side='right', padx=8)

        self.rx_text = ScrolledText(rx, height=10, wrap='word', font=(MONO_FONT, 13))
        self.rx_text.pack(fill='both', expand=True, padx=6, pady=(0, 6))

        # Transmit
        tx = ttk.LabelFrame(self, text="Transmit (play)")
        tx.pack(fill='both', expand=True, **pad)
        tctl = ttk.Frame(tx)
        tctl.pack(fill='x')

        self.tx_wpm = tk.DoubleVar(value=20)
        self.tx_eff = tk.DoubleVar(value=20)
        self.tx_pitch = tk.DoubleVar(value=700)
        self.tx_rise = tk.DoubleVar(value=5)
        self.tx_vol = tk.DoubleVar(value=50)

        self._spin(tctl, "Char WPM", self.tx_wpm, 5, 60, 1, col=0)
        self._spin(tctl, "Effective WPM", self.tx_eff, 3, 60, 1, col=2)
        pitch_sb = self._spin(tctl, "Pitch (Hz)", self.tx_pitch, 200, 1500, 10, col=4)
        rise_sb = self._spin(tctl, "Rise (ms)", self.tx_rise, 1, 20, 1, col=6, width=4)
        ttk.Label(tctl, text="Volume").grid(row=1, column=0, sticky='e', padx=(8, 2))
        vol_sc = ttk.Scale(tctl, from_=0, to=100, variable=self.tx_vol, orient='horizontal',
                           length=200)
        vol_sc.grid(row=1, column=1, columnspan=3, sticky='w')

        kctl = ttk.Frame(tx)
        kctl.pack(fill='x', pady=(4, 0))
        ttk.Label(kctl, text="Send via").grid(row=0, column=0, sticky='e', padx=(8, 2))
        self.tx_method = ttk.Combobox(kctl, state='readonly', width=24,
                                      values=[self.METHOD_AUDIO, self.METHOD_KEY])
        self.tx_method.current(0)
        self.tx_method.grid(row=0, column=1, sticky='w')
        self.tx_method.bind('<<ComboboxSelected>>', lambda e: self._tx_method_changed())
        ttk.Label(kctl, text="Port").grid(row=0, column=2, sticky='e', padx=(10, 2))
        self.port_combo = ttk.Combobox(kctl, state='readonly', width=34)
        self.port_combo.bind('<<ComboboxSelected>>', lambda e: self._remember_port())
        self.port_combo.grid(row=0, column=3, sticky='we')
        ttk.Label(kctl, text="Line").grid(row=0, column=4, sticky='e', padx=(10, 2))
        self.tx_line = ttk.Combobox(kctl, state='readonly', width=5, values=['DTR', 'RTS'])
        self.tx_line.current(0)
        self.tx_line.grid(row=0, column=5, sticky='w')
        self.port_btn = ttk.Button(kctl, text="Refresh", command=self._refresh_ports)
        self.port_btn.grid(row=0, column=6, padx=8)
        kctl.columnconfigure(3, weight=1)
        self.audio_only = [pitch_sb, rise_sb, vol_sc]  # not used when keying the radio
        self.key_only = [self.port_combo, self.tx_line, self.port_btn]

        self._build_phrases(tx)

        self.tx_text = tk.Text(tx, height=4, wrap='word', font=(MONO_FONT, 13))
        self.tx_text.pack(fill='both', expand=True, padx=6, pady=4)
        self.tx_text.tag_configure('cur', background='#ffd54f', foreground='#000000')
        self.tx_text.bind('<Control-Return>', lambda e: (self._play(), 'break')[1])

        tbtn = ttk.Frame(tx)
        tbtn.pack(fill='x', pady=(0, 6))
        self.play_btn = ttk.Button(tbtn, text="▶ Play", command=self._play)
        self.play_btn.pack(side='left', padx=6)
        ttk.Button(tbtn, text="■ Stop", command=self._stop_play).pack(side='left')
        ttk.Button(tbtn, text="Clear", command=self._clear_tx).pack(side='right', padx=8)
        self.tx_stat = ttk.Label(tbtn, text="Ctrl+Enter to play.  Prosigns: <AR> <SK> <BT>")
        self.tx_stat.pack(side='left', padx=10)

    # ---- common phrases ------------------------------------------------
    def _build_phrases(self, parent):
        box = ttk.LabelFrame(parent, text="Common phrases")
        box.pack(fill='x', padx=6, pady=(6, 0))

        flds = ttk.Frame(box)
        flds.pack(fill='x')
        self.field_vars = {}
        for n, (key, label, width) in enumerate(FIELDS):
            r, c = divmod(n, 5)
            var = tk.StringVar(value=self.saved_fields.get(key, ''))
            self.field_vars[key] = var
            ttk.Label(flds, text=label).grid(row=r, column=2 * c, sticky='e', padx=(8, 2), pady=2)
            ttk.Entry(flds, textvariable=var, width=width).grid(
                row=r, column=2 * c + 1, sticky='we', pady=2)
            flds.columnconfigure(2 * c + 1, weight=1)

        self.phrase_btns = ttk.Frame(box)
        self.phrase_btns.pack(fill='x', padx=4, pady=(4, 2))

        bottom = ttk.Frame(box)
        bottom.pack(fill='x', pady=(0, 4))
        ttk.Checkbutton(bottom, text="Send immediately on click (otherwise just put it in the text below)",
                        variable=self.send_now, command=self._schedule_save).pack(side='left', padx=8)
        ttk.Button(bottom, text="Edit phrases…", command=self._edit_phrases).pack(side='right', padx=8)
        self._rebuild_phrase_buttons()

    def _rebuild_phrase_buttons(self):
        for w in self.phrase_btns.winfo_children():
            w.destroy()
        per_row = 5
        for n, p in enumerate(self.phrases):
            r, c = divmod(n, per_row)
            b = ttk.Button(self.phrase_btns, text=p['name'],
                           command=lambda i=n: self._use_phrase(i))
            if not p['text']:
                b.state(['disabled'])  # empty slot
            b.grid(row=r, column=c, sticky='we', padx=2, pady=2)
        for c in range(per_row):
            self.phrase_btns.columnconfigure(c, weight=1, uniform='ph')

    def field_values(self):
        return {k: v.get() for k, v in self.field_vars.items()}

    def _use_phrase(self, i):
        p = self.phrases[i]
        if not p['text']:
            return
        text, missing, unknown = fill_phrase(p['text'], self.field_values())
        if unknown:
            messagebox.showwarning("Unknown field",
                                   f"\"{p['name']}\" uses {' '.join(unknown)}, which isn't a "
                                   f"fill-in field. Fix it in Edit phrases.")
            return
        if missing:
            messagebox.showwarning("Fill in first",
                                   f"\"{p['name']}\" needs: "
                                   + ', '.join(FIELD_LABELS[k] for k in missing))
            return
        if self.playing:
            self.tx_stat.config(text="Still sending. Wait, or press Stop.")
            return
        # replace the transmit text with the phrase, so you can see what is sent
        self.tx_text.delete('1.0', 'end')
        self.tx_text.insert('1.0', text)
        self.tx_text.mark_set('insert', 'end')
        self.tx_text.focus_set()
        if self.send_now.get():
            self._play()  # sends the box, highlighting each character as it goes

    def _edit_phrases(self):
        if self.editor is not None and self.editor.winfo_exists():
            self.editor.lift()
            self.editor.focus_set()
            return
        self.editor = PhraseEditor(self)

    def phrases_changed(self):
        self._rebuild_phrase_buttons()
        self._save_settings()

    # ---- saved settings ------------------------------------------------
    def _load_settings(self):
        """Read settings before the window is built. Missing parts keep their defaults."""
        self.phrases = fit_slots(dict(p) for p in DEFAULT_PHRASES)
        self.saved_fields = dict(DEFAULT_FIELDS)
        self.send_now = tk.BooleanVar(value=False)
        self.saved = {}
        self.pref = {'input': '', 'output': '', 'port': ''}
        self._save_job = None
        path = settings_path()
        if not os.path.exists(path):
            path = legacy_settings_path()  # phrases saved by the previous version
            if not os.path.exists(path):
                return
        try:
            with open(path, encoding='utf-8') as f:
                data = json.load(f)
            if 'phrases' in data:
                self.phrases = fit_slots({'name': str(p['name']), 'text': str(p['text'])}
                                         for p in data['phrases'])
            self.saved_fields.update({k: str(v) for k, v in data.get('fields', {}).items()
                                      if k in FIELD_LABELS})
            self.send_now.set(bool(data.get('send_now', False)))
            self.saved = data
            dev, key = data.get('devices', {}), data.get('keying', {})
            self.pref = {'input': str(dev.get('input', '')), 'output': str(dev.get('output', '')),
                         'port': str(key.get('port', ''))}
        except Exception as e:
            # keep the unreadable file instead of overwriting it
            bad = path + '.unreadable'
            try:
                os.replace(path, bad)
            except OSError:
                bad = path
            messagebox.showwarning("Settings not loaded",
                                   f"Couldn't read the saved settings ({e}).\n"
                                   f"The file was kept as:\n{bad}\n\nStarting with the defaults.")

    def _setting_vars(self):
        return {'rx_pitch': self.rx_pitch, 'rx_auto_pitch': self.rx_auto_pitch,
                'rx_wpm': self.rx_wpm, 'rx_auto_wpm': self.rx_auto_wpm, 'rx_bw': self.rx_bw,
                'rx_squelch': self.rx_sq, 'rx_word_gap': self.rx_space,
                'tx_char_wpm': self.tx_wpm, 'tx_eff_wpm': self.tx_eff, 'tx_pitch': self.tx_pitch,
                'tx_rise': self.tx_rise, 'tx_volume': self.tx_vol}

    def _restore_settings(self):
        """Put saved values into the controls (devices and ports are matched on refresh)."""
        values = self.saved.get('values', {})
        for key, var in self._setting_vars().items():
            if key in values:
                try:
                    var.set(values[key])
                except (tk.TclError, ValueError):
                    pass
        theme = self.saved.get('theme')
        if theme in SYSTEM_THEME_NAMES:
            self.theme_combo.set(THEME_SYSTEM)
        elif theme in THEMES:
            self.theme_combo.set(theme)
        key = self.saved.get('keying', {})
        if key.get('method') in (self.METHOD_AUDIO, self.METHOD_KEY):
            self.tx_method.set(key['method'])
        if key.get('line') in ('DTR', 'RTS'):
            self.tx_line.set(key['line'])

    def _watch_settings(self):
        """Save shortly after anything changes, so a crash doesn't lose settings."""
        for var in list(self._setting_vars().values()) + list(self.field_vars.values()):
            var.trace_add('write', lambda *a: self._schedule_save())
        for combo in (self.tx_method, self.tx_line):
            combo.bind('<<ComboboxSelected>>', lambda e: self._schedule_save(), add='+')

    def _schedule_save(self):
        if self._save_job is not None:
            self.after_cancel(self._save_job)
        self._save_job = self.after(800, self._save_settings)

    def _remember_device(self, which):
        """Called when you pick a device: that becomes the one to use next time,
        even if it is missing (radio off) when the app next starts."""
        combo = self.in_combo if which == 'input' else self.out_combo
        self.pref[which] = combo.get().split(': ', 1)[-1]
        self._schedule_save()

    def _remember_port(self):
        self.pref['port'] = self.port_combo.get()
        self._schedule_save()

    def _save_settings(self):
        self._save_job = None
        values = {}
        for key, var in self._setting_vars().items():
            v = self._get(var, None)
            if v is not None:
                values[key] = v
        data = {'phrases': self.phrases,
                'fields': self.field_values(),
                'send_now': bool(self.send_now.get()),
                'theme': self.theme_combo.get(),
                'values': values,
                # the devices and port you chose, kept even while the radio is off
                'devices': {'input': self.pref['input'], 'output': self.pref['output']},
                'keying': {'method': self.tx_method.get(), 'port': self.pref['port'],
                           'line': self.tx_line.get()}}
        path = settings_path()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, path)
        except OSError as e:
            self.tx_stat.config(text=f"Couldn't save settings: {e}")

    # ---- theme ---------------------------------------------------------
    def _init_theme(self):
        """Remember how light mode looks today, so switching back restores it exactly."""
        self.style = ttk.Style(self)
        if not IS_WINDOWS and 'clam' in self.style.theme_names():
            self.style.theme_use('clam')  # Linux's built-in "default" look is dated
        self._light_ttk = self.style.theme_use()
        probe = {'Text': tk.Text(self), 'Listbox': tk.Listbox(self),
                 'Canvas': tk.Canvas(self), 'Frame': tk.Frame(self)}
        keys = ('background', 'foreground', 'insertbackground', 'selectbackground',
                'selectforeground', 'highlightbackground', 'highlightcolor')
        self._light_tk = {}
        for cls, w in probe.items():
            self._light_tk[cls] = {k: w.cget(k) for k in keys if k in w.keys()}
            w.destroy()
        self._light_tk['root'] = self.cget('background')
        self._dark_now = None
        self.after(3000, self._theme_poll)

    def _want_dark(self):
        choice = self.theme_combo.get()
        if choice == THEME_SYSTEM:
            return system_uses_dark()
        return choice == THEME_DARK

    def _theme_poll(self):
        """With Match Windows, follow changes to the Windows setting while running."""
        if self.theme_combo.get() == THEME_SYSTEM and self._want_dark() != self._dark_now:
            self._apply_theme()
        self.after(3000, self._theme_poll)

    def _apply_theme(self):
        dark = self._want_dark()
        self._dark_now = dark
        st = self.style
        if dark:
            c = DARK
            st.theme_use('clam')
            st.configure('.', background=c['bg'], foreground=c['fg'], fieldbackground=c['field'],
                         bordercolor=c['border'], lightcolor=c['border'], darkcolor=c['border'],
                         troughcolor=c['field'], selectbackground=c['select'],
                         selectforeground=c['fg'], insertcolor=c['fg'], arrowcolor=c['fg'],
                         focuscolor=c['border'])
            st.map('.', foreground=[('disabled', c['disabled'])])
            st.configure('TButton', background=c['button'], padding=(4, 3))
            st.map('TButton', background=[('disabled', c['bg']), ('pressed', c['select']),
                                          ('active', c['active'])])
            for w in ('TEntry', 'TSpinbox', 'TCombobox'):
                st.map(w, fieldbackground=[('disabled', c['bg']), ('readonly', c['field'])],
                       foreground=[('disabled', c['disabled'])],
                       selectbackground=[('readonly', c['field'])],
                       selectforeground=[('readonly', c['fg'])],
                       background=[('active', c['active'])])
            st.configure('TCheckbutton', indicatorbackground=c['field'],
                         indicatorforeground=c['fg'])
            st.map('TCheckbutton', background=[('active', c['bg'])],
                   indicatorbackground=[('disabled', c['bg']), ('pressed', c['active'])])
            st.configure('TScale', background='#6b6f75', troughcolor='#3a3d42')
            st.map('TScale', background=[('disabled', c['bg']), ('active', c['active'])])
            st.configure('TLabelframe', background=c['bg'], bordercolor=c['border'])
            st.configure('TLabelframe.Label', background=c['bg'], foreground=c['fg'])
            st.configure('Hint.TLabel', foreground=c['muted'])
            st.configure('Preview.TLabel', foreground=c['preview'])
        else:
            st.theme_use(self._light_ttk)
            st.configure('Hint.TLabel', foreground='#555')
            st.configure('Preview.TLabel', foreground='#06c')
        self.theme_widget_tree(self)
        if self.editor is not None and self.editor.winfo_exists():
            self.theme_widget_tree(self.editor)

    def theme_widget_tree(self, top):
        """Recolor the plain tk widgets (text boxes, lists, frames) that ttk styles don't reach."""
        dark = bool(self._dark_now)
        c = DARK
        stack = [top]
        while stack:
            w = stack.pop()
            stack.extend(w.winfo_children())
            cls = w.winfo_class()
            if cls in ('Tk', 'Toplevel'):
                w.configure(background=c['bg'] if dark else self._light_tk['root'])
                set_dark_title_bar(w, dark)
            elif cls in ('Text', 'Listbox'):
                if dark:
                    w.configure(background=c['field'], foreground=c['fg'],
                                selectbackground=c['select'], selectforeground=c['fg'],
                                highlightbackground=c['border'], highlightcolor=c['border'],
                                **({'insertbackground': c['fg']} if cls == 'Text' else {}))
                else:
                    w.configure(**self._light_tk[cls])
            elif cls == 'Frame':
                w.configure(background=c['bg'] if dark else self._light_tk['Frame']['background'])
            elif cls == 'Canvas' and w is getattr(self, 'meter', None):
                # outline the level meter so it shows against the dark background
                w.configure(highlightthickness=1 if dark else 0, highlightbackground=c['border'])
            elif cls == 'Canvas':
                w.configure(background=c['bg'] if dark else self._light_tk['Canvas']['background'])
            elif cls == 'TCombobox':
                self._theme_combo_list(w, dark)
        for b in getattr(top, 'move_btns', []):
            b.configure(width=9 if dark else 7)  # the dark style needs a little more room

    def _theme_combo_list(self, combo, dark):
        """The drop-down list of a combobox is a plain listbox: recolor it too."""
        try:
            pd = combo.tk.eval(f'ttk::combobox::PopdownWindow {combo}')
            lb = f'{pd}.f.l'
            if dark:
                combo.tk.call(lb, 'configure', '-background', DARK['field'], '-foreground',
                              DARK['fg'], '-selectbackground', DARK['select'],
                              '-selectforeground', DARK['fg'])
            else:
                d = self._light_tk['Listbox']
                combo.tk.call(lb, 'configure', '-background', d['background'], '-foreground',
                              d['foreground'], '-selectbackground', d['selectbackground'],
                              '-selectforeground', d['selectforeground'])
        except tk.TclError:
            pass

    # ---- devices -------------------------------------------------------
    def _refresh_devices(self, rescan=False):
        was_rx = False
        if rescan:
            # PortAudio lists devices only once, when it starts. Restart it so a
            # radio plugged in or switched on after the app started shows up.
            # Open streams must be closed first.
            was_rx = self.decoder.running
            self.decoder.stop()
            if self.playing and self.tx_active is self.player:
                self.player.stop()
            try:
                sd._terminate()
                sd._initialize()
            except Exception:
                pass
        try:
            devs = sd.query_devices()
            apis = sd.query_hostapis()
        except Exception as e:
            messagebox.showerror("Audio error", str(e))
            return
        self.in_devs, self.out_devs = [], []
        for i, d in enumerate(devs):
            label = f"{i}: {d['name']} ({apis[d['hostapi']]['name']})"
            if d['max_input_channels'] > 0:
                self.in_devs.append((i, label))
            if d['max_output_channels'] > 0:
                self.out_devs.append((i, label))
        self.in_combo['values'] = [l for _, l in self.in_devs]
        self.out_combo['values'] = [l for _, l in self.out_devs]
        try:
            din, dout = sd.default.device
        except Exception:
            din, dout = -1, -1
        self._select(self.in_combo, self.in_devs, din, self.pref['input'])
        self._select(self.out_combo, self.out_devs, dout, self.pref['output'])
        if was_rx:
            self._start_rx()

    @staticmethod
    def _select(combo, devs, default, preferred=''):
        """Pick the device you chose before if it's there, else keep the current
        one, else the Windows default."""
        if not devs:
            combo.set('')
            return
        # match by name and driver, since the index can change after a rescan
        name = lambda l: l.split(': ', 1)[-1]
        for want in (preferred, name(combo.get())):
            for k, (i, l) in enumerate(devs):
                if want and name(l) == want:
                    combo.current(k)
                    return
        for k, (i, l) in enumerate(devs):
            if i == default:
                combo.current(k)
                return
        combo.current(0)

    def _device(self, combo, devs):
        k = combo.current()
        return devs[k][0] if 0 <= k < len(devs) else None

    # ---- serial keying -------------------------------------------------
    def _refresh_ports(self):
        cur = self.port_combo.get()
        self.ports = list_serial_ports()
        labels = [l for _, l in self.ports]
        self.port_combo['values'] = labels
        pref = self.pref['port']
        same_com = [l for l in labels if pref and l.split(':')[0] == pref.split(':')[0]]
        if pref in labels:
            self.port_combo.set(pref)
        elif cur in labels:
            self.port_combo.set(cur)
        elif same_com:
            self.port_combo.set(same_com[0])
        elif labels:
            # FT-991A and similar Yaesu radios: CW keying is on the "Standard" port
            std = [k for k, l in enumerate(labels) if 'standard' in l.lower()]
            self.port_combo.current(std[0] if std else 0)
        else:
            self.port_combo.set('')

    def _keying(self):
        return self.tx_method.get() == self.METHOD_KEY

    def _tx_method_changed(self):
        keying = self._keying()
        for w in self.audio_only:
            w.state(['disabled'] if keying else ['!disabled'])
        for w in self.key_only:
            w.state(['!disabled'] if keying else ['disabled'])
        self.port_combo.state(['readonly'])
        self.tx_line.state(['readonly'])
        self.play_btn.config(text="▶ Send" if keying else "▶ Play")
        if keying and serial is None:
            self.tx_stat.config(text="Keying needs pyserial:  pip install pyserial")
        elif keying:
            self.tx_stat.config(text="Radio: CW mode, BK-IN on, PC KEYING = this line.")
        else:
            self.tx_stat.config(text="Ctrl+Enter to play.  Prosigns: <AR> <SK> <BT>")

    # ---- receive -------------------------------------------------------
    def _apply_rx(self):
        d = self.decoder
        new_pitch = float(self._get(self.rx_pitch, d.pitch))
        d.auto_pitch = bool(self._get(self.rx_auto_pitch, True))
        if not d.auto_pitch or abs(new_pitch - getattr(self, '_last_rx_pitch', new_pitch)) > 0.5:
            d.pitch = new_pitch
        self._last_rx_pitch = new_pitch
        d.wpm = float(self._get(self.rx_wpm, d.wpm))
        d.auto_wpm = bool(self._get(self.rx_auto_wpm, True))
        d.bandwidth = float(self._get(self.rx_bw, d.bandwidth))
        d.squelch_db = float(self._get(self.rx_sq, d.squelch_db))
        d.space_units = float(self._get(self.rx_space, d.space_units))

    def _toggle_rx(self):
        if self.decoder.running:
            self.decoder.stop()
            self.rx_btn.config(text="Start listening")
            self.rx_stat.config(text="Stopped")
        else:
            self._start_rx()

    def _start_rx(self):
        dev = self._device(self.in_combo, self.in_devs)
        if dev is None:
            messagebox.showwarning("No input", "Select an input device first.")
            return
        try:
            self._apply_rx()
            self.decoder.start(dev)
            self.rx_btn.config(text="Stop listening")
        except Exception as e:
            self.decoder.stop()
            messagebox.showerror("Could not open input", str(e))

    def _restart_rx_if_running(self):
        if self.decoder.running:
            self.decoder.stop()
            self._start_rx()

    # ---- transmit ------------------------------------------------------
    def _play(self, text=None):
        """Send the transmit box, or `text` (a phrase) without touching the box."""
        if self.playing:
            return
        self.tx_highlight = text is None
        if text is None:
            text = self.tx_text.get('1.0', 'end-1c')
        if not text.strip():
            return
        wpm = max(3.0, float(self._get(self.tx_wpm, 20)))
        eff = min(max(1.0, float(self._get(self.tx_eff, wpm))), wpm)
        if self._keying():
            started = self._send_keyed(text, wpm, eff)
        else:
            started = self._send_audio(text, wpm, eff)
        if started:
            self.playing = True
            if self.tx_highlight:
                self.tx_text.config(state='disabled')

    def _send_audio(self, text, wpm, eff):
        dev = self._device(self.out_combo, self.out_devs)
        if dev is None:
            messagebox.showwarning("No output", "Select an output device first.")
            return False
        try:
            last_err = None
            for fs in _rates(sd.query_devices(dev, 'output')):
                audio, marks = build_audio(
                    text, fs, wpm, eff,
                    float(self._get(self.tx_pitch, 700)),
                    float(self._get(self.tx_vol, 50)) / 100.0,
                    float(self._get(self.tx_rise, 5)))
                if not marks:
                    self.tx_stat.config(text="Nothing sendable in that text.")
                    return False
                try:
                    self.player.play(audio, fs, dev, marks)
                    break
                except sd.PortAudioError as e:  # device refused this rate: try the next
                    last_err = e
            else:
                raise last_err
        except Exception as e:
            messagebox.showerror("Could not play", str(e))
            return False
        self.tx_active = self.player
        self.tx_stat.config(text=f"Playing… ({len(audio) / fs:.1f} s)")
        return True

    def _send_keyed(self, text, wpm, eff):
        if serial is None:
            messagebox.showerror("pyserial missing",
                                 "Keying a radio needs pyserial:\n    pip install pyserial")
            return False
        k = self.port_combo.current()
        if not 0 <= k < len(self.ports):
            messagebox.showwarning("No port", "Select the radio's serial port first.")
            return False
        port, line = self.ports[k][0], self.tx_line.get()
        segs = key_segments(text, wpm, eff)
        if not any(m for _, _, m in segs):
            self.tx_stat.config(text="Nothing sendable in that text.")
            return False
        try:
            self.keyer.open(port, line)
            total = self.keyer.send(segs)
        except Exception as e:
            self.keyer.close()
            msg = f"{port}: {e}"
            if not IS_WINDOWS and ('Permission denied' in str(e) or 'Errno 13' in str(e)):
                msg += ("\n\nOn Linux your user needs to be in the \"dialout\" group:\n"
                        "    sudo usermod -aG dialout $USER\n"
                        "then log out and back in (or reboot).")
            messagebox.showerror("Could not open port", msg)
            return False
        self.tx_active = self.keyer
        note = "  (above ~30 WPM timing may be uneven)" if wpm > 30 else ""
        self.tx_stat.config(text=f"Keying {port} {line}… ({total:.1f} s){note}")
        return True

    def _clear_tx(self):
        if self.playing and self.tx_highlight:
            self.tx_stat.config(text="Still sending this text. Press Stop first to clear it.")
            return
        self.tx_text.delete('1.0', 'end')
        self.tx_text.focus_set()

    def _stop_play(self):
        self.player.stop()
        self.keyer.stop()

    def _finish_play(self):
        self.tx_active.stop()
        self.playing = False
        self.tx_text.config(state='normal')
        self.tx_text.tag_remove('cur', '1.0', 'end')
        err = self.keyer.error if self.tx_active is self.keyer else None
        if err:
            self.keyer.close()
            self.tx_stat.config(text=f"Keying stopped: {err}")
        else:
            self.tx_stat.config(text="Done.")

    # ---- periodic update ----------------------------------------------
    def _poll(self):
        # decoded characters
        chunks = []
        try:
            while True:
                chunks.append(self.rx_q.get_nowait())
        except queue.Empty:
            pass
        if chunks:
            self.rx_text.insert('end', ''.join(chunks))
            self.rx_text.see('end')

        # meter + status
        d = self.decoder
        if d.running:
            w = 220
            snr = min(max(d.snr_db, 0), 40) / 40 * w
            thr = min(max(d.thr_db, 0), 40) / 40 * w
            self.meter.coords(self.meter_bar, 0, 0, snr, 16)
            self.meter.coords(self.meter_thr, thr, 0, thr, 16)
            self.meter.itemconfig(self.meter_bar, fill='#4c4' if d.key else '#777')
            self.led.itemconfig(self.led_item, fill='#3f3' if d.key else '#444')
            self.rx_stat.config(text=f"{d.est_wpm:4.1f} WPM  @ {d.pitch:4.0f} Hz   SNR {d.snr_db:4.1f} dB")
        else:
            self.meter.coords(self.meter_bar, 0, 0, 0, 16)
            self.led.itemconfig(self.led_item, fill='#444')

        # playback progress
        if self.playing:
            if self.tx_active.done:
                self._finish_play()
            else:
                m = self.tx_active.current_mark() if self.tx_highlight else None
                self.tx_text.tag_remove('cur', '1.0', 'end')
                if m:
                    self.tx_text.tag_add('cur', f'1.0+{m[2]}c', f'1.0+{m[3]}c')

        self.after(40, self._poll)

    def _on_close(self):
        if self._save_job is not None:
            self.after_cancel(self._save_job)
        self._save_settings()
        self.player.stop()
        self.keyer.close()
        self.decoder.stop()
        self.destroy()


if __name__ == '__main__':
    App().mainloop()
