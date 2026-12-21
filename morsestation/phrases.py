"""Common phrases: fill-in fields, default phrases and the phrase editor."""

import re
import tkinter as tk
from tkinter import messagebox, ttk

from .common import MONO_FONT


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
