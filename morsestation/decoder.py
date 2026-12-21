"""Receive: decode Morse from an audio input."""

import math
import queue
import threading

import numpy as np
import sounddevice as sd

from .common import _rates
from .morse import REVERSE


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
