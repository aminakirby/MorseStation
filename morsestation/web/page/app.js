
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
