"""The main window."""

import json
import os
import queue
import threading
import tkinter as tk
from tkinter import messagebox, ttk
from tkinter.scrolledtext import ScrolledText

import sounddevice as sd

from .common import IS_WINDOWS, MONO_FONT, _rates
from .decoder import Decoder
from .morse import build_audio, key_segments
from .phrases import (
    DEFAULT_FIELDS, DEFAULT_PHRASES, FIELDS, FIELD_LABELS, PhraseEditor, fill_phrase,
    fit_slots,
)
from .settings import legacy_settings_path, settings_path
from .theme import (
    DARK, SYSTEM_THEME_NAMES, THEMES, THEME_DARK, THEME_LIGHT, THEME_SYSTEM,
    set_dark_title_bar, system_uses_dark,
)
from .transmit import Keyer, Player, list_serial_ports, serial
from .web.dialog import WebDialog
from .web.server import WEB_DEFAULT_PORT, WEB_FIELDS, WEB_SETTINGS, WebServer, resolve_web_bind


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


def main():
    App().mainloop()
