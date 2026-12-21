"""Transmit: play Morse as an audio tone, or key a radio through a serial port."""

import bisect
import ctypes
import sys
import threading
import time

import numpy as np
import sounddevice as sd

try:
    import serial
    import serial.tools.list_ports
except ImportError:  # keying is unavailable, audio still works
    serial = None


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
