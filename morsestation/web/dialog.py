"""The "Web access..." window."""

import tkinter as tk
from tkinter import messagebox, ttk

from ..common import MONO_FONT
from .server import (
    ADAPTER_ALL, ADAPTER_LOOPBACK, WEB_DEFAULT_PORT, hash_password, list_network_adapters,
    local_addresses, make_web_certificate, resolve_web_bind, web_cert_fingerprint,
)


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
