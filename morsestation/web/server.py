"""Web access: HTTPS server, login and the API the phone page uses."""

import hashlib
import hmac
import http.server
import json
import os
import queue
import secrets
import socket
import ssl
import threading
import time
from http.cookies import SimpleCookie

from ..phrases import FIELD_KEYS
from ..settings import settings_path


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


# the phone page: plain files in the page folder next to this module
_PAGE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'page')


def _page(name):
    with open(os.path.join(_PAGE_DIR, name), encoding='utf-8') as f:
        return f.read()


WEB_PAGE_HTML = _page('index.html')
WEB_PAGE_CSS = _page('app.css')
WEB_PAGE_JS = _page('app.js')
