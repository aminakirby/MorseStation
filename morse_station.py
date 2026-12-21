#!/usr/bin/env python3
"""
Morse Station - decode Morse code from an audio input and send typed text
as Morse, either as an audio tone or by keying a radio in CW mode through
the DTR or RTS line of a serial port (e.g. the FT-991A "Standard COM Port").

Runs on Windows and Linux (including Raspberry Pi 4/5).

Requirements:  pip install numpy sounddevice pyserial cryptography
               (Linux also needs: sudo apt install python3-tk libportaudio2)
Run:           python morse_station.py
"""

import bisect
import ctypes
import hashlib
import hmac
import http.server
import json
import math
import os
import queue
import re
import secrets
import socket
import ssl
import sys
import threading
import time
import tkinter as tk
from http.cookies import SimpleCookie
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
# Web access (HTTPS, login) for phones and other devices
# --------------------------------------------------------------------------

WEB_DEFAULT_PORT = 8443
WEB_SESSION_SECONDS = 12 * 3600      # a login lasts 12 hours
WEB_MAX_FAILS = 5                    # wrong passwords before logins pause
WEB_LOCK_SECONDS = 5 * 60            # how long logins pause
WEB_MAX_BODY = 16 * 1024             # largest request body accepted
WEB_FIELDS = tuple(FIELD_KEYS)       # fill-in fields the phone can edit
# station settings the phone can change: name -> (low, high); None = on/off.
# The names match App._setting_vars(). Audio devices, "Send via" and volume stay at the station.
WEB_SETTINGS = {
    'rx_pitch': (200, 1500), 'rx_auto_pitch': None, 'rx_wpm': (5, 60), 'rx_auto_wpm': None,
    'rx_bw': (30, 500), 'rx_squelch': (0, 40), 'rx_word_gap': (3, 10),
    'tx_pitch': (200, 1500), 'tx_rise': (1, 20),
}


def hash_password(password, salt=None):
    """scrypt hash of a password: (salt_hex, hash_hex). The password itself is never stored."""
    salt = salt if salt is not None else secrets.token_bytes(16)
    h = hashlib.scrypt(password.encode('utf-8'), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return salt.hex(), h.hex()


def local_addresses():
    """This computer's IPv4 addresses on the local network, most likely one first."""
    ips = []
    try:  # the address used to reach other networks (no packet is actually sent)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('10.255.255.255', 1))
        ips.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return [ip for ip in ips if not ip.startswith('127.')]


ADAPTER_ALL = '__ALL__'            # special choice: listen on every adapter
ADAPTER_LOOPBACK = '__LOOPBACK__'  # special choice: this computer only


def list_network_adapters():
    """IPv4 addresses per network adapter, for choosing where web access listens.
    Each item: {'name', 'ip', 'net', 'up', 'label'}; one item per address."""
    out = []
    try:
        import psutil
        import ipaddress
        stats = psutil.net_if_stats()
        for name, addrs in psutil.net_if_addrs().items():
            up = bool(stats.get(name) and stats[name].isup)
            for a in addrs:
                if a.family != socket.AF_INET or not a.address:
                    continue
                try:
                    net = str(ipaddress.ip_interface(f"{a.address}/{a.netmask}").network)
                except ValueError:
                    net = ''
                out.append({'name': name, 'ip': a.address, 'net': net, 'up': up})
    except ImportError:  # without psutil: addresses only, no adapter names
        out = [{'name': '(adapter)', 'ip': ip, 'net': '', 'up': True} for ip in local_addresses()]
    loop = [a for a in out if a['ip'].startswith('127.')]
    others = [a for a in out if not a['ip'].startswith('127.')]
    others.sort(key=lambda a: (not a['up'], a['name'].lower(), a['ip']))
    for a in others:
        a['label'] = f"{a['name']}: {a['ip']}" + (f" ({a['net']})" if a['net'] else '') + \
                     ("" if a['up'] else ", down")
    # loopback is always offered, for testing on this computer
    lo = {'name': ADAPTER_LOOPBACK, 'ip': '127.0.0.1', 'net': '127.0.0.0/8', 'up': True,
          'label': "This computer only (loopback): 127.0.0.1"}
    if loop and loop[0]['name'] != ADAPTER_LOOPBACK:
        lo['label'] = f"This computer only ({loop[0]['name']}): 127.0.0.1"
    alls = {'name': ADAPTER_ALL, 'ip': '0.0.0.0', 'net': '', 'up': True,
            'label': "All adapters (0.0.0.0)"}
    return [a for a in others if a['up']] + [lo] + [a for a in others if not a['up']] + [alls]


def resolve_web_bind(cfg):
    """The IP address web access should listen on, from the saved adapter choice.
    Returns (ip, error). Never falls back to all adapters on its own."""
    name, ip = cfg.get('iface'), cfg.get('bind_ip')
    if not name:
        return None, "Choose a network adapter in Web access… first."
    if name == ADAPTER_ALL:
        return '0.0.0.0', None
    if name == ADAPTER_LOOPBACK:
        return '127.0.0.1', None
    mine = [a for a in list_network_adapters() if a['name'] == name]
    for a in mine:
        if a['ip'] == ip and a['up']:
            return ip, None
    up = [a for a in mine if a['up']]
    if up:  # the adapter is there but its address changed (e.g. a new DHCP lease)
        return up[0]['ip'], None
    return None, (f"The network adapter \"{name}\" isn't available (missing or down), so web "
                  f"access wasn't turned on. Choose an adapter in Web access….")


def web_cert_paths():
    d = os.path.dirname(settings_path())
    return os.path.join(d, 'web_cert.pem'), os.path.join(d, 'web_key.pem')


def make_web_certificate():
    """Create the self-signed certificate the web server uses (kept with the settings)."""
    import datetime
    import ipaddress
    from cryptography import x509
    from cryptography.x509.oid import NameOID, ExtendedKeyUsageOID
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    cert_path, key_path = web_cert_paths()
    os.makedirs(os.path.dirname(cert_path), exist_ok=True)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Morse Station')])
    host = socket.gethostname() or 'localhost'
    sans = [x509.DNSName(host), x509.DNSName('localhost'),
            x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]
    ips = {a['ip'] for a in list_network_adapters() if a['name'] != ADAPTER_ALL} | set(local_addresses())
    ips.discard('127.0.0.1')
    sans += [x509.IPAddress(ipaddress.ip_address(ip)) for ip in sorted(ips)]
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder()
            .subject_name(name).issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=825))
            .add_extension(x509.SubjectAlternativeName(sans), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(key, hashes.SHA256()))
    key_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    # the private key is readable only by you
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'wb') as f:
        f.write(key_pem)
    with open(cert_path, 'wb') as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))


def web_cert_fingerprint():
    """SHA-256 fingerprint of the certificate, as browsers show it (AB:CD:…), or ''."""
    cert_path, _ = web_cert_paths()
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes
        with open(cert_path, 'rb') as f:
            cert = x509.load_pem_x509_certificate(f.read())
        return ':'.join(f'{b:02X}' for b in cert.fingerprint(hashes.SHA256()))
    except Exception:
        return ''


class _WebHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        pass  # bad requests and failed TLS handshakes are simply dropped


class WebServer:
    """HTTPS server for the phone page. Runs in background threads; anything that
    touches the radio or the window is handed to the app's own thread to carry out."""

    def __init__(self, app):
        self.app = app
        self.httpd = None
        self.thread = None
        self.port = None
        self.bind_ip = None
        self.lock = threading.Lock()
        self.sessions = {}      # token -> {'expires', 'csrf', 'ip', 'seen'}
        self.fails = 0
        self.locked_until = 0.0

    @property
    def running(self):
        return self.httpd is not None

    def start(self, port, bind_ip='0.0.0.0'):
        self.stop()
        cert_path, key_path = web_cert_paths()
        if not (os.path.exists(cert_path) and os.path.exists(key_path)):
            make_web_certificate()
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(cert_path, key_path)
        httpd = _WebHTTPServer((bind_ip, port), _WebHandler)
        # handshake later, in each connection's own thread, so one slow client can't stall others
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True,
                                       do_handshake_on_connect=False)
        httpd.ms = self
        self.httpd, self.port, self.bind_ip = httpd, port, bind_ip
        self.thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        httpd, self.httpd = self.httpd, None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        self.disconnect_all()

    # ---- login and sessions --------------------------------------------
    def check_login(self, username, password):
        """Returns (ok, error message)."""
        cfg = self.app.web_cfg
        if not cfg.get('user') or not cfg.get('hash'):
            return False, "No login is set up at the station."
        with self.lock:
            wait = self.locked_until - time.time()
        if wait > 0:
            return False, f"Too many wrong passwords. Try again in {int(wait // 60) + 1} min."
        # always hash, so a wrong username takes as long as a wrong password
        _, h = hash_password(password, bytes.fromhex(cfg['salt']))
        ok = hmac.compare_digest(username.encode('utf-8'), cfg['user'].encode('utf-8'))
        ok = hmac.compare_digest(h, cfg['hash']) and ok
        with self.lock:
            if ok:
                self.fails = 0
                return True, ''
            self.fails += 1
            if self.fails >= WEB_MAX_FAILS:
                self.fails = 0
                self.locked_until = time.time() + WEB_LOCK_SECONDS
                return False, "Too many wrong passwords. Logins are paused for 5 minutes."
        return False, "Wrong username or password."

    def new_session(self, ip):
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = time.time()
        with self.lock:
            self._prune(now)
            self.sessions[token] = {'expires': now + WEB_SESSION_SECONDS, 'csrf': csrf,
                                    'ip': ip, 'seen': now}
        return token, csrf

    def get_session(self, token):
        now = time.time()
        with self.lock:
            s = self.sessions.get(token or '')
            if s is None or s['expires'] < now:
                self.sessions.pop(token or '', None)
                return None
            s['seen'] = now
            return dict(s)

    def end_session(self, token):
        with self.lock:
            self.sessions.pop(token or '', None)

    def disconnect_all(self):
        with self.lock:
            self.sessions.clear()

    def device_count(self):
        """Devices active in the last 15 seconds."""
        now = time.time()
        with self.lock:
            return len({s['ip'] for s in self.sessions.values()
                        if s['expires'] > now and now - s['seen'] < 15})

    def _prune(self, now):
        for t in [t for t, s in self.sessions.items() if s['expires'] < now]:
            del self.sessions[t]

    # ---- handing actions to the app ------------------------------------
    def call(self, cmd, **kw):
        """Run a command on the app's own thread and wait for its answer."""
        reply = queue.Queue()
        self.app.web_cmds.put((cmd, kw, reply))
        try:
            return reply.get(timeout=5)
        except queue.Empty:
            return {'error': "The station didn't respond. Is a dialog box open on it?"}


class _WebHandler(http.server.BaseHTTPRequestHandler):
    server_version = 'MorseStation'
    sys_version = ''
    protocol_version = 'HTTP/1.1'
    timeout = 30

    def log_message(self, *args):
        pass  # no console in the built app

    def handle(self):
        try:
            super().handle()
        except (OSError, ssl.SSLError):
            pass  # dropped connections, plain-HTTP requests to the HTTPS port, etc.

    # ---- helpers -------------------------------------------------------
    @property
    def ms(self):
        return self.server.ms

    def _send(self, code, body, ctype, extra=None):
        data = body if isinstance(body, bytes) else body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Content-Security-Policy',
                         "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.send_header('Strict-Transport-Security', 'max-age=31536000')
        for k, v in (extra or []):
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(data)

    def _json(self, code, obj, extra=None):
        self._send(code, json.dumps(obj), 'application/json; charset=utf-8', extra)

    def _token(self):
        c = SimpleCookie()
        try:
            c.load(self.headers.get('Cookie', ''))
        except Exception:
            return None
        m = c.get('ms_session')
        return m.value if m else None

    def _cookie(self, token, max_age):
        return ('Set-Cookie', f'ms_session={token}; Path=/; Max-Age={max_age}; '
                              'Secure; HttpOnly; SameSite=Strict')

    def _body(self):
        """The JSON body of a POST, or None if it isn't acceptable."""
        if self.headers.get('Content-Type', '').split(';')[0].strip() != 'application/json':
            return None
        try:
            n = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            return None
        if n < 0 or n > WEB_MAX_BODY:
            return None
        try:
            obj = json.loads(self.rfile.read(n) or b'{}')
        except (ValueError, UnicodeDecodeError):
            return None
        return obj if isinstance(obj, dict) else None

    def _same_origin(self):
        origin = self.headers.get('Origin')
        return origin is None or origin == f"https://{self.headers.get('Host', '')}"

    # ---- routes --------------------------------------------------------
    def do_GET(self):
        path, _, query = self.path.partition('?')
        if path == '/':
            return self._send(200, WEB_PAGE_HTML, 'text/html; charset=utf-8')
        if path == '/app.js':
            return self._send(200, WEB_PAGE_JS, 'text/javascript; charset=utf-8')
        if path == '/app.css':
            return self._send(200, WEB_PAGE_CSS, 'text/css; charset=utf-8')
        if path == '/api/state':
            s = self.ms.get_session(self._token())
            if s is None:
                return self._json(401, {'error': 'Please log in.'})
            try:
                since = int(dict(p.partition('=')[::2] for p in query.split('&')).get('since', -1))
            except ValueError:
                since = -1
            state = self.ms.app.web_state(since)
            state['csrf'] = s['csrf']
            return self._json(200, state)
        return self._json(404, {'error': 'Not found.'})

    do_HEAD = do_GET

    def do_POST(self):
        path = self.path.partition('?')[0]
        if not self._same_origin():
            return self._json(403, {'error': 'Request from another site refused.'})
        body = self._body()
        if body is None:
            return self._json(400, {'error': 'Bad request.'})
        ip = self.client_address[0]

        if path == '/api/login':
            ok, err = self.ms.check_login(str(body.get('username', ''))[:64],
                                          str(body.get('password', ''))[:256])
            if not ok:
                return self._json(403, {'error': err})
            token, csrf = self.ms.new_session(ip)
            self.ms.app.web_cmds.put(('notice', {'text': f"Web login from {ip}"}, None))
            return self._json(200, {'csrf': csrf}, [self._cookie(token, WEB_SESSION_SECONDS)])

        token = self._token()
        s = self.ms.get_session(token)
        if s is None:
            return self._json(401, {'error': 'Please log in.'})
        if not hmac.compare_digest(self.headers.get('X-CSRF-Token', ''), s['csrf']):
            return self._json(403, {'error': 'Session check failed. Reload the page.'})

        if path == '/api/logout':
            self.ms.end_session(token)
            return self._json(200, {'ok': True}, [self._cookie('', 0)])
        if path == '/api/stop':
            return self._json(200, self.ms.call('stop'))
        if path == '/api/send':
            text = str(body.get('text', ''))
            if len(text) > 2000:
                return self._json(400, {'error': 'That text is too long (2000 characters max).'})
            return self._reply(self.ms.call('send', text=text, ip=ip))
        if path == '/api/phrase':
            try:
                index = int(body.get('index'))
            except (TypeError, ValueError):
                return self._json(400, {'error': 'Bad request.'})
            return self._reply(self.ms.call('phrase', index=index))
        if path == '/api/fields':
            fields = {k: str(body[k])[:40] for k in WEB_FIELDS if k in body}
            return self._reply(self.ms.call('fields', fields=fields))
        if path == '/api/settings':
            values = {}
            for k, rng in WEB_SETTINGS.items():
                if k not in body:
                    continue
                v = body[k]
                if rng is None:
                    if not isinstance(v, bool):
                        return self._json(400, {'error': 'Bad request.'})
                elif isinstance(v, bool) or not isinstance(v, (int, float)):
                    return self._json(400, {'error': 'Settings must be numbers.'})
                values[k] = v
            return self._reply(self.ms.call('settings', values=values))
        if path == '/api/listen':
            return self._reply(self.ms.call('listen', on=bool(body.get('on')), ip=ip))
        if path == '/api/sendnow':
            return self._reply(self.ms.call('sendnow', on=bool(body.get('on'))))
        if path == '/api/wpm':
            try:
                char, eff = float(body.get('char')), float(body.get('eff'))
            except (TypeError, ValueError):
                return self._json(400, {'error': 'Speeds must be numbers.'})
            return self._reply(self.ms.call('wpm', char=char, eff=eff))
        return self._json(404, {'error': 'Not found.'})

    def _reply(self, result):
        return self._json(409 if 'error' in result else 200, result)


WEB_PAGE_HTML = r'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>Morse Station</title>
<link rel="stylesheet" href="/app.css">
</head>
<body>
<div id="login" class="card narrow hidden">
  <h1>Morse Station</h1>
  <form id="loginForm">
    <label>Username <input id="lu" autocomplete="username" autocapitalize="none" required></label>
    <label>Password <input id="lp" type="password" autocomplete="current-password" required></label>
    <button type="submit" class="primary">Log in</button>
    <p id="loginMsg" class="msg"></p>
  </form>
</div>

<div id="main" class="hidden">
  <header>
    <h1>Morse Station</h1>
    <span id="conn" class="dot" title="Connection"></span>
    <button id="logout" class="small">Log out</button>
  </header>

  <section class="card">
    <h2>Receive</h2>
    <div class="row buttons"><button id="listen">Start listening</button></div>
    <div class="grid3">
      <div class="pair">
        <label>Pitch (Hz) <input data-set="rx_pitch" type="number" min="200" max="1500" step="10" inputmode="numeric"></label>
        <label class="check"><input type="checkbox" data-set="rx_auto_pitch"> Auto</label>
      </div>
      <div class="pair">
        <label>WPM <input data-set="rx_wpm" type="number" min="5" max="60" step="1" inputmode="numeric"></label>
        <label class="check"><input type="checkbox" data-set="rx_auto_wpm"> Auto</label>
      </div>
      <label>Bandwidth (Hz) <input data-set="rx_bw" type="number" min="30" max="500" step="10" inputmode="numeric"></label>
      <label>Squelch (dB) <input data-set="rx_squelch" type="number" min="0" max="40" step="1" inputmode="numeric"></label>
      <label>Word gap (units) <input data-set="rx_word_gap" type="number" min="3" max="10" step="0.5" inputmode="decimal"></label>
    </div>
    <div class="meter"><div id="bar"></div></div>
    <p id="rxStat" class="muted"></p>
    <pre id="rx"></pre>
    <button id="rxClear" class="small">Clear</button>
  </section>

  <section class="card">
    <h2>Transmit</h2>
    <p id="txWarn" class="warn hidden">Remote transmit is off at the station.</p>
    <div class="grid">
      <label>Char WPM <input id="cwpm" type="number" min="5" max="60" step="1" inputmode="numeric"></label>
      <label>Effective WPM <input id="ewpm" type="number" min="3" max="60" step="1" inputmode="numeric"></label>
      <label>Pitch (Hz) <input data-set="tx_pitch" class="audio" type="number" min="200" max="1500" step="10" inputmode="numeric"></label>
      <label>Rise (ms) <input data-set="tx_rise" class="audio" type="number" min="1" max="20" step="1" inputmode="numeric"></label>
    </div>
    <h3>Common phrases</h3>
    <div id="fields" class="grid"></div>
    <div id="phrases" class="phrases"></div>
    <label class="check"><input type="checkbox" id="sendNow"> Send immediately on tap (otherwise just put it in the text below)</label>
    <textarea id="tx" rows="3" autocapitalize="characters" autocomplete="off" spellcheck="false"
              placeholder="Type text, or tap a phrase"></textarea>
    <p id="sending" class="sending hidden"></p>
    <div class="row buttons">
      <button id="send" class="primary">Send</button>
      <button id="stop" class="danger">&#9632; Stop</button>
      <button id="txClear">Clear</button>
    </div>
    <p id="txStat" class="muted"></p>
  </section>
</div>
<script src="/app.js"></script>
</body>
</html>
'''

WEB_PAGE_CSS = r'''
:root { --bg:#f4f5f7; --card:#fff; --fg:#1d1f23; --muted:#5f6670; --border:#d5d8dd;
        --field:#fff; --accent:#2b6cb0; --danger:#c53030; --hl:#ffd54f; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#17181b; --card:#202124; --fg:#e8e8e8; --muted:#9aa0a6; --border:#45484e;
          --field:#2b2c30; --accent:#4a8fdb; --danger:#e05252; }
}
* { box-sizing: border-box; }
body { margin:0; padding:12px; background:var(--bg); color:var(--fg);
       font:16px/1.4 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
h1 { font-size:1.3rem; margin:0; }
h2 { font-size:1.05rem; margin:0 0 8px; }
h3 { font-size:.95rem; margin:10px 0 6px; }
header { display:flex; align-items:center; gap:10px; margin-bottom:12px; }
header h1 { flex:1; }
.card { background:var(--card); border:1px solid var(--border); border-radius:10px;
        padding:12px; margin:0 auto 12px; max-width:900px; }
.narrow { max-width:360px; margin-top:15vh; }
.hidden { display:none !important; }
label { display:flex; flex-direction:column; font-size:.85rem; color:var(--muted); gap:3px; flex:1; min-width:0; }
label.short { flex:0 0 70px; }
label.check { flex-direction:row; align-items:center; gap:8px; font-size:.9rem; margin:0 0 10px; }
label.check input { width:auto; transform:scale(1.3); margin:0 4px; }
input, textarea { font:inherit; color:var(--fg); background:var(--field); border:1px solid var(--border);
                  border-radius:6px; padding:8px; width:100%; }
textarea, pre { font-family: ui-monospace, "Cascadia Mono", Consolas, "DejaVu Sans Mono", monospace; }
button { font:inherit; padding:10px 14px; border-radius:8px; border:1px solid var(--border);
         background:var(--field); color:var(--fg); cursor:pointer; }
button:disabled { opacity:.45; cursor:default; }
button.small { padding:5px 10px; font-size:.85rem; }
button.primary { background:var(--accent); border-color:var(--accent); color:#fff; }
button.danger { background:var(--danger); border-color:var(--danger); color:#fff; font-weight:600; }
#loginForm { display:flex; flex-direction:column; gap:10px; margin-top:12px; }
#loginForm button { margin-top:20px; }
.row { display:flex; gap:8px; margin-bottom:8px; }
.grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(130px, 1fr)); gap:8px; margin-bottom:8px; align-items:end; }
.grid label.check { margin:0; padding-bottom:10px; }
/* receive settings: 3 per row, like the app (Pitch+Auto, WPM+Auto, Bandwidth / Squelch, Word gap) */
.grid3 { display:grid; grid-template-columns:repeat(3, minmax(0, 1fr)); gap:8px; margin-bottom:8px; align-items:end; }
.pair { display:flex; gap:4px; align-items:end; min-width:0; }
.pair label.check { flex:0 0 auto; margin:0; padding-bottom:10px; font-size:.85rem; }
#fields { grid-template-columns:repeat(5, minmax(0, 1fr)); gap:6px; }  /* 2 rows of 5, like the app */
#fields input { padding:8px 6px; }
#listen.on { background:var(--accent); border-color:var(--accent); color:#fff; }
#txClear { flex:0 0 auto; }
.buttons button { flex:1; padding:14px; font-size:1.05rem; }
.phrases { display:grid; grid-template-columns:repeat(5, minmax(0, 1fr)); gap:6px; margin:4px 0 10px; }
.phrases button { padding:9px 4px; font-size:.9rem; min-width:0; overflow-wrap:anywhere; }
pre#rx { background:var(--field); border:1px solid var(--border); border-radius:6px; padding:8px;
         height:30vh; min-height:120px; overflow-y:auto; white-space:pre-wrap; word-break:break-word; margin:6px 0; }
.meter { height:10px; background:#333; border-radius:5px; overflow:hidden; }
#bar { height:100%; width:0; background:#777; transition:width .15s; }
#bar.key { background:#4c4; }
.muted { color:var(--muted); font-size:.85rem; margin:6px 0; }
.warn { background:#fff3cd; color:#664d03; border-radius:6px; padding:8px; margin:0 0 8px; }
.msg { color:var(--danger); min-height:1.2em; margin:0; }
#tx, .sending { display:block; margin:0 0 12px; }
/* while sending, this box stands in for the text box, looking the same, with the current letter marked */
.sending { font:inherit; font-family: ui-monospace, "Cascadia Mono", Consolas, "DejaVu Sans Mono", monospace;
           background:var(--field); border:1px solid var(--border); border-radius:6px; padding:8px;
           white-space:pre-wrap; word-break:break-word; opacity:.85; }
.sending mark { background:var(--hl); color:#000; }
.dot { width:12px; height:12px; border-radius:50%; background:#888; }
.dot.ok { background:#3c3; } .dot.bad { background:#d33; }
'''

WEB_PAGE_JS = r'''
'use strict';
const $ = id => document.getElementById(id);
let csrf = '', since = -1, timer = null, phraseKey = '', fieldKey = '', live = false;

async function api(path, body) {
  const opt = body === undefined ? { credentials: 'same-origin' } : {
    method: 'POST', credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
    body: JSON.stringify(body) };
  const r = await fetch(path, opt);
  if (r.status === 401) { showLogin(); throw new Error('login'); }
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || ('Error ' + r.status));
  return j;
}

function showLogin(msg) {
  live = false; clearTimeout(timer); timer = null;
  $('main').classList.add('hidden'); $('login').classList.remove('hidden');
  $('loginMsg').textContent = msg || '';
}

$('loginForm').addEventListener('submit', async e => {
  e.preventDefault();
  $('loginMsg').textContent = '';
  try {
    const r = await fetch('/api/login', { method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username: $('lu').value, password: $('lp').value }) });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) { $('loginMsg').textContent = j.error || 'Login failed.'; return; }
    $('lp').value = ''; csrf = j.csrf; since = -1; $('rx').textContent = '';
    start();
  } catch (err) { $('loginMsg').textContent = 'Could not reach the station.'; }
});

function start() { live = true; clearTimeout(timer); poll(); }

async function poll() {
  if (!live && timer !== null) return;
  try {
    const s = await api('/api/state?since=' + since);
    if (!live) { live = true; }
    $('login').classList.add('hidden'); $('main').classList.remove('hidden');
    render(s);
    $('conn').className = 'dot ok';
  } catch (e) {
    if (e.message === 'login') return;
    $('conn').className = 'dot bad';
  }
  timer = setTimeout(poll, document.hidden ? 2000 : 500);
}

function setIfIdle(el, v) { if (document.activeElement !== el && el.value !== String(v)) el.value = v; }

function render(s) {
  csrf = s.csrf;
  // receive
  const rx = $('rx');
  const atBottom = rx.scrollTop + rx.clientHeight >= rx.scrollHeight - 20;
  if (s.reset) rx.textContent = s.rx; else if (s.rx) rx.textContent += s.rx;
  if (rx.textContent.length > 8000) rx.textContent = rx.textContent.slice(-6000);
  if (atBottom) rx.scrollTop = rx.scrollHeight;
  since = s.seq;
  $('bar').style.width = (Math.max(0, Math.min(40, s.snr)) / 40 * 100) + '%';
  $('bar').className = s.key ? 'key' : '';
  $('rxStat').textContent = s.listening
    ? `${s.wpm.toFixed(1)} WPM @ ${s.pitch} Hz   SNR ${s.snr.toFixed(1)} dB`
    : 'Not listening.';
  $('listen').textContent = s.listening ? 'Stop listening' : 'Start listening';
  $('listen').classList.toggle('on', s.listening);
  for (const el of document.querySelectorAll('[data-set]')) {
    const v = s.settings[el.dataset.set];
    if (v === undefined || document.activeElement === el) continue;
    if (el.type === 'checkbox') el.checked = !!v; else setIfIdle(el, v);
  }
  // pitch and rise only matter for the audio tone: hide them when the station keys the radio
  for (const el of document.querySelectorAll('input.audio')) el.closest('label').classList.toggle('hidden', s.keying);
  // transmit
  $('txWarn').classList.toggle('hidden', s.remote_tx);
  $('send').disabled = !s.remote_tx || s.tx.playing;
  setIfIdle($('cwpm'), s.char_wpm); setIfIdle($('ewpm'), s.eff_wpm);
  if (document.activeElement !== $('sendNow')) $('sendNow').checked = !!s.send_now;
  const fk = JSON.stringify(s.field_list);
  if (fk !== fieldKey) { fieldKey = fk; buildFields(s.field_list); }
  for (const [k] of s.field_list) setIfIdle($('f' + k), s.fields[k] || '');
  const key = JSON.stringify(s.phrases);
  if (key !== phraseKey) { phraseKey = key; buildPhrases(s.phrases); }
  const sending = $('sending'), tx = $('tx');
  if (s.tx.playing && s.tx.text) {
    if (sending.classList.contains('hidden'))  // take the text box's place at its size
      sending.style.minHeight = tx.offsetHeight + 'px';
    sending.replaceChildren();
    const t = s.tx.text, m = s.tx.mark;
    if (m) {
      sending.append(t.slice(0, m[0]));
      const mk = document.createElement('mark'); mk.textContent = t.slice(m[0], m[1]); sending.append(mk);
      sending.append(t.slice(m[1]));
    } else sending.append(t);
    sending.classList.remove('hidden'); tx.classList.add('hidden');
  } else { sending.classList.add('hidden'); tx.classList.remove('hidden'); }
  $('txStat').textContent = s.tx.status || '';
}

function buildFields(list) {
  const box = $('fields'); box.replaceChildren();
  for (const [k, label] of list) {
    const lab = document.createElement('label'), inp = document.createElement('input');
    inp.id = 'f' + k; inp.autocomplete = 'off'; inp.spellcheck = false;
    if (k !== 'NAME' && k !== 'MYNAME') inp.setAttribute('autocapitalize', 'characters');
    if (k === 'RST') inp.inputMode = 'numeric';
    inp.addEventListener('change', () => act('/api/fields', { [k]: inp.value }));
    lab.append(label + ' ', inp); box.append(lab);
  }
}

function buildPhrases(list) {
  const box = $('phrases'); box.replaceChildren();
  list.forEach((p, i) => {
    const b = document.createElement('button');
    b.textContent = p.name || '—'; b.disabled = p.empty;
    b.addEventListener('click', async () => {
      let r;
      try { r = await api('/api/phrase', { index: i }); $('tx').value = r.text; $('txStat').textContent = ''; }
      catch (e) { if (e.message !== 'login') $('txStat').textContent = e.message; return; }
      // like the station: fill the box first so it's visible, then send it
      if ($('sendNow').checked) act('/api/send', { text: r.text }, 'Sending…');
    });
    box.append(b);
  });
}

async function act(path, body, msg) {
  try { await api(path, body); if (msg) $('txStat').textContent = msg; }
  catch (e) { if (e.message !== 'login') $('txStat').textContent = e.message; }
}

$('send').addEventListener('click', () => {
  const text = $('tx').value.trim();
  if (text) act('/api/send', { text: text }, 'Sending…');
});
$('stop').addEventListener('click', () => act('/api/stop', {}, 'Stopped.'));
$('rxClear').addEventListener('click', () => { $('rx').textContent = ''; });
$('logout').addEventListener('click', async () => {
  try { await api('/api/logout', {}); } catch (e) {}
  showLogin('Logged out.');
});
for (const id of ['cwpm', 'ewpm'])
  $(id).addEventListener('change', () =>
    act('/api/wpm', { char: Number($('cwpm').value), eff: Number($('ewpm').value) }));
for (const el of document.querySelectorAll('[data-set]'))
  el.addEventListener('change', () => {
    if (el.type !== 'checkbox' && (el.value === '' || isNaN(Number(el.value)))) return;
    act('/api/settings', { [el.dataset.set]: el.type === 'checkbox' ? el.checked : Number(el.value) });
  });
$('listen').addEventListener('click', () =>
  act('/api/listen', { on: !$('listen').classList.contains('on') }));
$('txClear').addEventListener('click', () => { $('tx').value = ''; $('tx').focus(); });
$('sendNow').addEventListener('change', () => act('/api/sendnow', { on: $('sendNow').checked }));

poll();
'''


class WebDialog(tk.Toplevel):
    """Set up web access: login, port, on/off, and what to open on the phone."""

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.title("Web access")
        self.resizable(True, False)
        self.transient(app)
        cfg = app.web_cfg
        pad = dict(padx=8, pady=4)

        login = ttk.LabelFrame(self, text="Login")
        login.pack(fill='x', **pad)
        self.login_note = ttk.Label(login, style='Hint.TLabel')
        self.login_note.grid(row=0, column=0, columnspan=2, sticky='w', padx=8, pady=(4, 2))
        self.user_var = tk.StringVar(value=cfg.get('user', ''))
        self.pw1, self.pw2 = tk.StringVar(), tk.StringVar()
        for r, (label, var, show) in enumerate([("Username", self.user_var, ''),
                                                ("New password", self.pw1, '•'),
                                                ("Confirm password", self.pw2, '•')], start=1):
            ttk.Label(login, text=label).grid(row=r, column=0, sticky='e', padx=(8, 4), pady=2)
            ttk.Entry(login, textvariable=var, show=show, width=28).grid(row=r, column=1, sticky='we',
                                                                         padx=(0, 8), pady=2)
        ttk.Button(login, text="Save login", command=self._save_login).grid(
            row=4, column=1, sticky='w', pady=(2, 6))
        login.columnconfigure(1, weight=1)

        srv = ttk.LabelFrame(self, text="Server")
        srv.pack(fill='x', **pad)
        ttk.Label(srv, text="Port").grid(row=0, column=0, sticky='e', padx=(8, 4), pady=4)
        self.port_var = tk.IntVar(value=int(cfg.get('port', WEB_DEFAULT_PORT)))
        ttk.Spinbox(srv, from_=1, to=65535, textvariable=self.port_var, width=7).grid(
            row=0, column=1, sticky='w')
        self.auto_var = tk.BooleanVar(value=bool(cfg.get('autostart', False)))
        ttk.Checkbutton(srv, text="Start web access when the app opens", variable=self.auto_var,
                        command=self._save_auto).grid(row=1, column=0, columnspan=3, sticky='w',
                                                      padx=8, pady=2)
        self.toggle_btn = ttk.Button(srv, command=self._toggle)
        self.toggle_btn.grid(row=0, column=2, padx=8, sticky='w')
        ttk.Label(srv, text="Network adapter").grid(row=2, column=0, sticky='e', padx=(8, 4), pady=4)
        self.adapter_combo = ttk.Combobox(srv, state='readonly', width=52)
        self.adapter_combo.grid(row=2, column=1, columnspan=2, sticky='we', pady=4)
        self.adapter_combo.bind('<<ComboboxSelected>>', lambda e: self._adapter_chosen())
        ttk.Button(srv, text="Refresh", command=self._load_adapters).grid(row=2, column=3, padx=8)
        ttk.Label(srv, text="Web access is offered only on this adapter's address.",
                  style='Hint.TLabel').grid(row=3, column=1, columnspan=3, sticky='w')
        self.status = ttk.Label(srv, text='')
        self.status.grid(row=4, column=0, columnspan=4, sticky='w', padx=8, pady=(2, 6))
        srv.columnconfigure(1, weight=1)
        self.adapters = []
        self._load_adapters(refresh=False)  # the address display below doesn't exist yet

        conn = ttk.LabelFrame(self, text="Web address")
        conn.pack(fill='x', **pad)
        self.addr_box = ttk.Frame(conn)
        self.addr_box.pack(fill='x', padx=8, pady=(4, 2))
        ttk.Label(conn, text="Certificate fingerprint (SHA-256). The browser shows "
                             "the same in the certificate details:",
                  style='Hint.TLabel', wraplength=460, justify='left').pack(anchor='w', padx=8)
        self.fp_var = tk.StringVar()
        ttk.Entry(conn, textvariable=self.fp_var, state='readonly', width=60,
                  font=(MONO_FONT, 8)).pack(fill='x', padx=8, pady=2)
        ttk.Button(conn, text="New certificate", command=self._new_cert).pack(anchor='w', padx=8,
                                                                              pady=(2, 6))
        ttk.Label(self, text="The first time, the browser warns that the connection isn't private: "
                             "the certificate is self-signed. Check the fingerprint, then continue.",
                  style='Hint.TLabel', wraplength=480, justify='left').pack(anchor='w', padx=10)
        ttk.Button(self, text="Close", command=self.destroy).pack(anchor='e', padx=8, pady=8)

        self.refresh()
        app.theme_widget_tree(self)

    def refresh(self):
        cfg, web = self.app.web_cfg, self.app.web
        self.login_note.config(text=f"Login set for \"{cfg['user']}\". Enter a new password to change it."
                               if cfg.get('hash') else "No login yet. Set a username and password "
                                                       "(at least 8 characters) to turn web access on.")
        self.toggle_btn.config(text="Turn off" if web.running else "Turn on")
        if web.running:
            self.status.config(text=f"ON at {web.bind_ip}, port {web.port}  ·  "
                                    f"{web.device_count()} device(s) active")
        else:
            self.status.config(text="OFF")
        self._addr_vars = []  # kept here: Tk clears an entry whose variable is thrown away
        for w in self.addr_box.winfo_children():
            w.destroy()
        port = web.port if web.running else self._port()
        bind = web.bind_ip if web.running else resolve_web_bind(cfg)[0]
        if bind == '0.0.0.0':
            ips = local_addresses() or ['<this computer\'s IP address>']
        elif bind:
            ips = [bind]
        else:
            ips = ['<choose a network adapter above>']
        for ip in ips:
            v = tk.StringVar(value=f"https://{ip}:{port}" if port != 443 else f"https://{ip}")
            self._addr_vars.append(v)
            ttk.Entry(self.addr_box, textvariable=v, state='readonly', width=40).pack(anchor='w', pady=1)
        self.fp_var.set(web_cert_fingerprint() or "(created when web access is first turned on)")
        self.app.theme_widget_tree(self.addr_box)

    def _load_adapters(self, refresh=True):
        """Fill the adapter list and select the saved choice."""
        cfg = self.app.web_cfg
        self.adapters = list_network_adapters()
        self.adapter_combo['values'] = [a['label'] for a in self.adapters]
        pick = None
        for i, a in enumerate(self.adapters):  # same adapter and address, else same adapter
            if a['name'] == cfg.get('iface') and (a['ip'] == cfg.get('bind_ip') or pick is None):
                pick = i
        if pick is None and cfg.get('iface') and cfg['iface'] not in (ADAPTER_ALL, ADAPTER_LOOPBACK):
            # the saved adapter isn't here now: show it, so it isn't silently replaced
            self.adapters.insert(0, {'name': cfg['iface'], 'ip': cfg.get('bind_ip', ''), 'net': '',
                                     'up': False, 'label': f"{cfg['iface']}: {cfg.get('bind_ip', '')}, "
                                                           f"not available"})
            self.adapter_combo['values'] = [a['label'] for a in self.adapters]
            pick = 0
        if pick is None:
            self.adapter_combo.set('')
        else:
            self.adapter_combo.current(pick)
        if refresh:
            self.refresh()

    def _adapter_chosen(self):
        i = self.adapter_combo.current()
        if not 0 <= i < len(self.adapters):
            return
        a = self.adapters[i]
        self.app.web_cfg['iface'], self.app.web_cfg['bind_ip'] = a['name'], a['ip']
        self.app._save_settings()
        if self.app.web.running:  # move to the new adapter now
            self.app.web_stop()
            err = self.app.web_start()
            if err:
                messagebox.showerror("Web access", err, parent=self)
        self.refresh()

    def _port(self):
        try:
            p = int(self.port_var.get())
        except (tk.TclError, ValueError):
            return WEB_DEFAULT_PORT
        return p if 1 <= p <= 65535 else WEB_DEFAULT_PORT

    def _save_login(self):
        user = self.user_var.get().strip()
        p1, p2 = self.pw1.get(), self.pw2.get()
        if not user or len(user) > 32 or any(c.isspace() for c in user):
            messagebox.showwarning("Login", "Username: 1 to 32 characters, no spaces.", parent=self)
            return
        if not p1 and self.app.web_cfg.get('hash') and user != self.app.web_cfg.get('user'):
            messagebox.showwarning("Login", "Enter the password again to change the username.",
                                   parent=self)
            return
        if not p1 and self.app.web_cfg.get('hash'):
            return  # nothing changed
        if len(p1) < 8:
            messagebox.showwarning("Login", "The password needs at least 8 characters.", parent=self)
            return
        if p1 != p2:
            messagebox.showwarning("Login", "The two passwords don't match.", parent=self)
            return
        salt, h = hash_password(p1)
        self.app.web_cfg.update({'user': user, 'salt': salt, 'hash': h})
        self.pw1.set('')
        self.pw2.set('')
        self.app.web.disconnect_all()  # anyone logged in with the old login is logged out
        self.app._save_settings()
        self.refresh()
        messagebox.showinfo("Login", "Login saved. Anyone already connected has been logged out.",
                            parent=self)

    def _save_auto(self):
        self.app.web_cfg['autostart'] = bool(self.auto_var.get())
        self.app._save_settings()

    def _toggle(self):
        if self.app.web.running:
            self.app.web_stop()
        else:
            port = self._port()
            self.app.web_cfg['port'] = port
            self.app._save_settings()
            err = self.app.web_start()
            if err:
                messagebox.showerror("Web access", err, parent=self)
        self.refresh()

    def _new_cert(self):
        if not messagebox.askyesno("New certificate",
                                   "Create a new certificate? Phones will show the warning again "
                                   "and need to accept the new one.", parent=self):
            return
        try:
            make_web_certificate()
        except Exception as e:
            messagebox.showerror("New certificate", str(e), parent=self)
            return
        if self.app.web.running:  # restart so the new certificate is used
            self.app.web_stop()
            err = self.app.web_start()
            if err:
                messagebox.showerror("Web access", err, parent=self)
        self.refresh()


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
        # web access: commands from web threads, and what the phone page shows
        self.web = WebServer(self)
        self.web_cmds = queue.Queue()
        self.web_lock = threading.Lock()
        self.web_snapshot = {}
        self.web_rx_buf, self.web_rx_total = '', 0
        self.web_dialog = None
        self._web_origin = None   # set while carrying out a send from the web
        self._web_error = None
        self._web_tick = 0
        self._load_settings()
        # remote transmit is always off when the app starts
        self.allow_remote_tx = tk.BooleanVar(value=False)
        self._init_theme()

        self._build_ui()
        self._restore_settings()
        self._apply_theme()
        self._refresh_devices()
        self._refresh_ports()
        self._tx_method_changed()
        self._apply_rx()
        self._watch_settings()
        self._web_refresh_status()
        if self.web_cfg.get('autostart') and self.web_cfg.get('hash'):
            self.after(300, self._web_autostart)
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
        ttk.Button(top, text="Web access…", command=self._open_web_dialog).pack(side='left')
        self.web_disc_btn = ttk.Button(top, text="Disconnect all", command=self._web_disconnect_all)
        self.web_disc_btn.pack(side='left', padx=(6, 0))
        self.web_status = ttk.Label(top, text="Web: OFF")
        self.web_status.pack(side='left', padx=8)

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
        self.remote_tx_chk = ttk.Checkbutton(tbtn, text="Allow remote transmit",
                                             variable=self.allow_remote_tx)
        self.remote_tx_chk.pack(side='right', padx=4)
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
        self.phrase_btns.pack(fill='x', padx=4, pady=(14, 2))  # gap after the fields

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
        self.web_cfg = {'port': WEB_DEFAULT_PORT, 'autostart': False}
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
            w = data.get('web', {})
            if isinstance(w, dict):
                for k in ('user', 'salt', 'hash', 'iface', 'bind_ip'):
                    if isinstance(w.get(k), str):
                        self.web_cfg[k] = w[k]
                if isinstance(w.get('port'), int) and 1 <= w['port'] <= 65535:
                    self.web_cfg['port'] = w['port']
                self.web_cfg['autostart'] = bool(w.get('autostart', False))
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
                'web': self.web_cfg,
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
            self._alert(messagebox.showwarning, "No input", "Select an input device first.")
            return
        try:
            self._apply_rx()
            self.decoder.start(dev)
            self.rx_btn.config(text="Stop listening")
        except Exception as e:
            self.decoder.stop()
            self._alert(messagebox.showerror, "Could not open input", str(e))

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
            self._alert(messagebox.showwarning, "No output", "Select an output device first.")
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
            self._alert(messagebox.showerror, "Could not play", str(e))
            return False
        self.tx_active = self.player
        self.tx_stat.config(text=f"Playing… ({len(audio) / fs:.1f} s)")
        return True

    def _send_keyed(self, text, wpm, eff):
        if serial is None:
            self._alert(messagebox.showerror, "pyserial missing",
                        "Keying a radio needs pyserial:\n    pip install pyserial")
            return False
        k = self.port_combo.current()
        if not 0 <= k < len(self.ports):
            self._alert(messagebox.showwarning, "No port", "Select the radio's serial port first.")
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
            self._alert(messagebox.showerror, "Could not open port", msg)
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

    # ---- web access ----------------------------------------------------
    def _alert(self, box, title, msg):
        """Show an error, or, during a web request, hand it back to the phone instead."""
        if self._web_origin is not None:
            self._web_error = msg
        else:
            box(title, msg)

    def _open_web_dialog(self):
        if self.web_dialog is not None and self.web_dialog.winfo_exists():
            self.web_dialog.refresh()
            self.web_dialog.lift()
            return
        self.web_dialog = WebDialog(self)

    def web_start(self):
        """Turn web access on. Returns an error message, or None."""
        if not self.web_cfg.get('hash'):
            return "Set a username and password first."
        port = int(self.web_cfg.get('port', WEB_DEFAULT_PORT))
        bind_ip, err = resolve_web_bind(self.web_cfg)
        if err:
            return err
        try:
            self.web.start(port, bind_ip)
        except ImportError:
            return ("Web access needs the 'cryptography' package:\n"
                    "    pip install cryptography")
        except OSError as e:
            if not IS_WINDOWS and port < 1024:
                return f"Port {port} needs administrator rights on Linux. Use 1024 or higher (e.g. 8443)."
            return (f"Couldn't start on {bind_ip}, port {port}: {e}\n"
                    f"Is another program using that port, or has the adapter's address changed?")
        except Exception as e:
            return f"Couldn't start web access: {e}"
        self._web_refresh_status()
        return None

    def web_stop(self):
        self.web.stop()
        self.allow_remote_tx.set(False)
        self._web_refresh_status()

    def _web_autostart(self):
        err = self.web_start()
        if err:
            self.web_status.config(text="Web: OFF (couldn't start)")
            messagebox.showwarning("Web access", err)

    def _web_disconnect_all(self):
        self.web.disconnect_all()
        self._web_refresh_status()

    def _web_refresh_status(self):
        on = self.web.running
        self.web_status.config(text=f"Web: ON · {self.web.bind_ip}:{self.web.port} · "
                                    f"{self.web.device_count()} device(s)"
                               if on else "Web: OFF")
        self.web_disc_btn.state(['!disabled'] if on else ['disabled'])
        self.remote_tx_chk.state(['!disabled'] if on else ['disabled'])
        if self.web_dialog is not None and self.web_dialog.winfo_exists() and self._web_tick % 75 == 0:
            self.web_dialog.refresh()

    def _web_update_snapshot(self):
        """Gather what the phone page shows (runs on the app's own thread)."""
        d = self.decoder
        show = self.playing and self.tx_highlight
        m = self.tx_active.current_mark() if show else None
        snap = {
            'listening': d.running, 'wpm': round(float(d.est_wpm), 1),
            'pitch': int(round(d.pitch)), 'snr': round(float(d.snr_db), 1) if d.running else 0.0,
            'key': bool(d.key) if d.running else False,
            'tx': {'playing': self.playing, 'text': self.tx_text.get('1.0', 'end-1c') if show else '',
                   'mark': [m[2], m[3]] if m else None, 'status': self.tx_stat.cget('text')},
            'remote_tx': bool(self.allow_remote_tx.get()),
            'char_wpm': self._get(self.tx_wpm, 20), 'eff_wpm': self._get(self.tx_eff, 20),
            'fields': {k: self.field_vars[k].get() for k in WEB_FIELDS},
            'field_list': [[k, FIELD_LABELS[k]] for k in WEB_FIELDS],
            'settings': {k: v for k, v in ((k, self._get(var, None)) for k, var
                                           in self._setting_vars().items() if k in WEB_SETTINGS)
                         if v is not None},
            'keying': self._keying(),
            'phrases': [{'name': p['name'], 'empty': not p['text']} for p in self.phrases],
            'send_now': bool(self.send_now.get()),
        }
        with self.web_lock:
            self.web_snapshot = snap

    def web_state(self, since):
        """State for a phone (called from a web thread): the snapshot plus new decoded text."""
        with self.web_lock:
            state = dict(self.web_snapshot)
            buf, total = self.web_rx_buf, self.web_rx_total
        new = total - since
        if since < 0 or new < 0 or new > len(buf):
            state['rx'], state['reset'] = buf[-4000:], True
        else:
            state['rx'], state['reset'] = (buf[-new:] if new else ''), False
        state['seq'] = total
        return state

    def _web_handle(self, cmd, kw):
        """Carry out a request from a phone (runs on the app's own thread)."""
        if cmd == 'notice':
            self.web_status.config(text=kw['text'])
            return None
        if cmd == 'stop':  # always allowed
            self._stop_play()
            return {'ok': True}
        if cmd == 'phrase':
            i = kw['index']
            if not 0 <= i < len(self.phrases) or not self.phrases[i]['text']:
                return {'error': 'That phrase slot is empty.'}
            text, missing, unknown = fill_phrase(self.phrases[i]['text'], self.field_values())
            if unknown:
                return {'error': f"This phrase uses {' '.join(unknown)}, which isn't a fill-in field."}
            if missing:
                return {'error': 'Fill in first: ' + ', '.join(FIELD_LABELS[k] for k in missing)}
            return {'text': text}
        if cmd == 'fields':
            for k, v in kw['fields'].items():
                self.field_vars[k].set(v.strip())
            return {'ok': True}
        if cmd == 'settings':
            vars_ = self._setting_vars()
            for k, v in kw['values'].items():
                rng = WEB_SETTINGS[k]
                if rng is not None and not rng[0] <= v <= rng[1]:
                    return {'error': f'That value must be {rng[0]} to {rng[1]}.'}
            for k, v in kw['values'].items():
                vars_[k].set(v if WEB_SETTINGS[k] is None else round(float(v), 1))
            return {'ok': True}
        if cmd == 'listen':
            if kw['on'] == self.decoder.running:
                return {'ok': True}
            if not kw['on']:
                self._toggle_rx()
                return {'ok': True}
            self._web_origin, self._web_error = kw['ip'], None
            try:
                self._start_rx()
            finally:
                self._web_origin = None
            if not self.decoder.running:
                return {'error': self._web_error or 'Could not start listening.'}
            return {'ok': True}
        if cmd == 'sendnow':  # the same setting as the station's checkbox
            self.send_now.set(kw['on'])
            self._schedule_save()
            return {'ok': True}
        if cmd == 'wpm':
            char, eff = kw['char'], kw['eff']
            if not (5 <= char <= 60 and 3 <= eff <= 60):
                return {'error': 'Char WPM must be 5 to 60, and Effective WPM 3 to 60.'}
            self.tx_wpm.set(round(char, 1))
            self.tx_eff.set(round(eff, 1))
            return {'ok': True}
        if cmd == 'send':
            if not self.allow_remote_tx.get():
                return {'error': 'Remote transmit is off at the station.'}
            if self.playing:
                return {'error': 'Already sending. Wait, or press Stop.'}
            text = kw['text'].strip()
            if not text:
                return {'error': 'Nothing to send.'}
            # show it in the station's transmit box, then send it from there
            self.tx_text.delete('1.0', 'end')
            self.tx_text.insert('1.0', text)
            self._web_origin, self._web_error = kw['ip'], None
            try:
                self._play()
            finally:
                self._web_origin = None
            if not self.playing:
                return {'error': self._web_error or self.tx_stat.cget('text')}
            self.tx_stat.config(text=f"From web ({kw['ip']}): {self.tx_stat.cget('text')}")
            return {'ok': True}
        return {'error': 'Unknown request.'}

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
            text = ''.join(chunks)
            self.rx_text.insert('end', text)
            self.rx_text.see('end')
            with self.web_lock:  # decoded text for the phone page
                self.web_rx_buf = (self.web_rx_buf + text)[-20000:]
                self.web_rx_total += len(text)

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

        # web access: carry out requests from phones, and update what they see
        while True:
            try:
                cmd, kw, reply = self.web_cmds.get_nowait()
            except queue.Empty:
                break
            try:
                result = self._web_handle(cmd, kw)
            except Exception as e:
                result = {'error': str(e)}
            if reply is not None:
                reply.put(result)
        if self.web.running:
            self._web_update_snapshot()
        self._web_tick += 1
        if self._web_tick % 25 == 0:  # about once a second
            self._web_refresh_status()

        self.after(40, self._poll)

    def _on_close(self):
        self.web.stop()
        if self._save_job is not None:
            self.after_cancel(self._save_job)
        self._save_settings()
        self.player.stop()
        self.keyer.close()
        self.decoder.stop()
        self.destroy()


if __name__ == '__main__':
    App().mainloop()
