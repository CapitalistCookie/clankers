// live.js — keeps the session list new (list.js draws it), the open session (Chat and Terminal, its
// message box), Desktop Split View, account slots & New Session modal.
// It is one of the files of the page's script (lib/webpage.py has their order), after list.js.
// Keeps top-level bindings + graceful fallbacks so Node VM tests loading only
// list.js + livewatch.js + live.js run cleanly without a full browser DOM.

let liveWs = null, liveSession = null;
let statusInterval = null, waitingSessions = [];
let listWs = null, listCards = null, listTop = {}, listHeardAt = 0, listRetry = null, listDelay = 600;
let _lastStatusText = null, _lastStatusChangeAt = 0;   // A5: change-detect + cadence state

// ── Pure fallbacks when ClankerUtils isn't loaded (e.g. minimal Node VM harness) ──
if (typeof escapeHtml === 'undefined') {
  var escapeHtml = _escapeHtml;
}
function _updateFab() {
  if (typeof ClankerUtils !== 'undefined' && ClankerUtils.updateFab) {
    ClankerUtils.updateFab();
    return;
  }
  const ids = ['acct-overlay', 'newsess-overlay', 'orch-overlay',
    'sysmon-overlay', 'tiled-overlay', 'terminal-overlay'];
  const any = ids.some(id => {
    const el = document.getElementById(id);
    return !!(el && el.classList && el.classList.contains('open'));
  });
  if (document.body && document.body.classList) document.body.classList.toggle('overlay-open', any);
}
if (typeof updateFab === 'undefined') {
  var updateFab = _updateFab;
}
function _ensureXterm() {
  if (typeof ClankerUtils !== 'undefined' && ClankerUtils.ensureXterm) return ClankerUtils.ensureXterm();
  if (window.Terminal && window.FitAddon) return Promise.resolve();
  return Promise.reject(new Error('xterm loader unavailable'));
}
function _xtermTheme() {
  return typeof ClankerUtils !== 'undefined' && ClankerUtils.xtermTheme ? ClankerUtils.xtermTheme() : {};
}
function _filterPtyHover(data, state) {
  if (typeof ClankerUtils !== 'undefined' && ClankerUtils.filterPtyHover) {
    return ClankerUtils.filterPtyHover(data, state);
  }
  return data;
}
// ─── Browser Notifications & 1-Tap PWA Web Push (explicit user toggle only — never prompted on load!) ───
let _webPushActive = false, _webPushPending = null;

function browserNotifsEnabled() {
  return localStorage.getItem('clanker_browser_notifs') === '1';
}
function _urlBase64ToUint8Array(base64String) {
  const clean = String(base64String || '').trim().replace(/-/g, '+').replace(/_/g, '/');
  const padded = clean + '='.repeat((4 - (clean.length % 4)) % 4);
  if (typeof atob === 'function') {
    const raw = atob(padded);
    const out = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
    return out;
  }
  const chars = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
  const bytes = [];
  for (let i = 0; i < padded.length; i += 4) {
    const a = chars.indexOf(padded[i]), b = chars.indexOf(padded[i + 1]);
    const c = padded[i + 2] === '=' ? -1 : chars.indexOf(padded[i + 2]);
    const d = padded[i + 3] === '=' ? -1 : chars.indexOf(padded[i + 3]);
    if (a < 0 || b < 0) break;
    bytes.push((a << 2) | (b >> 4));
    if (c >= 0) bytes.push(((b & 15) << 4) | (c >> 2));
    if (d >= 0) bytes.push(((c & 3) << 6) | d);
  }
  return new Uint8Array(bytes);
}
function _openSessionFromUrl(rawUrl) {
  const str = String(rawUrl || '');
  const idx = str.indexOf('#');
  const hash = idx >= 0 ? str.slice(idx) : '';
  if (hash === '#signout') { openSignOut(); return; }
  if (hash === '#ntfy') { setViewTab('ntfy'); return; }
  const m = /^#s=(.+)$/.exec(hash) || /[?&]s=([^&#]+)/.exec(str);
  if (!m) return;
  let name = '';
  try { name = decodeURIComponent(m[1]); } catch (e) { name = m[1]; }
  if (name && name !== liveName) openTerminal(name);
}
function _bindServiceWorkerMessages() {
  if (!('serviceWorker' in navigator) || !navigator.serviceWorker || !navigator.serviceWorker.addEventListener) return;
  if (navigator.serviceWorker.__clankerMsgBound) return;
  navigator.serviceWorker.__clankerMsgBound = true;
  navigator.serviceWorker.addEventListener('message', (e) => {
    const d = (e && e.data) || {};
    if (d.type === 'clanker-open-session') _openSessionFromUrl(d.url || '/');
  });
}
function _disableWebPush() {
  _webPushActive = false;
  if (!('serviceWorker' in navigator) || !navigator.serviceWorker || !navigator.serviceWorker.getRegistration) return Promise.resolve(false);
  return Promise.resolve(navigator.serviceWorker.getRegistration('/')).then(reg => {
    if (reg && reg.pushManager && reg.pushManager.getSubscription) {
      return reg.pushManager.getSubscription().then(sub => {
        if (!sub) return false;
        const raw = typeof sub.toJSON === 'function' ? sub.toJSON() : sub;
        const ep = raw && raw.endpoint;
        const unsub = Promise.resolve(sub.unsubscribe()).catch(() => false);
        const drop = ep ? fetch('/api/webpush/unsubscribe', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ endpoint: ep }),
          keepalive: true,
        }).catch(() => null) : Promise.resolve(null);
        return Promise.all([unsub, drop]).then(() => true);
      });
    }
    return false;
  }).catch(() => false);
}
function _ensureWebPush() {
  if (!browserNotifsEnabled() || !('Notification' in window) || Notification.permission !== 'granted') {
    _webPushActive = false;
    return Promise.resolve(false);
  }
  if (typeof FOREIGN !== 'undefined') return Promise.resolve(false);
  if (!('serviceWorker' in navigator) || !navigator.serviceWorker || !('PushManager' in window)) {
    return Promise.resolve(false);
  }
  _bindServiceWorkerMessages();
  if (_webPushPending) return _webPushPending;
  _webPushPending = (async () => {
    try {
      const cfgResp = await fetch('/api/webpush/config');
      if (!cfgResp || !cfgResp.ok) { _webPushActive = false; return false; }
      const cfg = await cfgResp.json();
      if (!cfg || !cfg.enabled || !cfg.public_key) { _webPushActive = false; return false; }
      const reg = await navigator.serviceWorker.register('/sw.js', { scope: '/' });
      const readyReg = (reg && reg.pushManager) ? reg : await navigator.serviceWorker.ready;
      if (!readyReg || !readyReg.pushManager) { _webPushActive = false; return false; }
      const applicationServerKey = _urlBase64ToUint8Array(cfg.public_key);
      let sub = readyReg.pushManager.getSubscription ? await readyReg.pushManager.getSubscription() : null;
      if (sub && sub.options && sub.options.applicationServerKey) {
        const cur = new Uint8Array(sub.options.applicationServerKey);
        const same = cur.length === applicationServerKey.length && cur.every((v, i) => v === applicationServerKey[i]);
        if (!same && typeof sub.unsubscribe === 'function') { await sub.unsubscribe(); sub = null; }
      }
      if (!sub) {
        sub = await readyReg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey });
      }
      const rawSub = (sub && typeof sub.toJSON === 'function') ? sub.toJSON() : sub;
      const keys = (rawSub && rawSub.keys) || {};
      const subResp = await fetch('/api/webpush/subscribe', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          endpoint: rawSub && rawSub.endpoint,
          keys: { auth: keys.auth, p256dh: keys.p256dh },
        }),
      });
      if (!subResp || !subResp.ok) { _webPushActive = false; return false; }
      const res = await subResp.json();
      _webPushActive = !!(res && res.ok);
      return _webPushActive;
    } catch (e) {
      _webPushActive = false;
      return false;
    } finally {
      _webPushPending = null;
      if (typeof updateNtfyPushBtn === 'function') updateNtfyPushBtn();
    }
  })();
  return _webPushPending;
}
function updateNotifBtn() {
  if (typeof updateNtfyPushBtn === 'function') updateNtfyPushBtn();
  const btn = document.getElementById('notif-perm-btn');
  if (!btn) return;
  const supported = 'Notification' in window;
  const granted = supported && Notification.permission === 'granted';
  const denied = supported && Notification.permission === 'denied';
  const on = granted && browserNotifsEnabled();
  btn.classList.toggle('active', on);
  btn.disabled = !supported || denied;
  const ic = (typeof ClankerUtils !== 'undefined' && ClankerUtils.ICONS)
    ? (on ? ClankerUtils.ICONS.bell : ClankerUtils.ICONS.bellOff)
    : (on ? 'Notifs ON' : 'Notifs');
  btn.innerHTML = ic;
  btn.title = !supported ? 'Browser notifications unsupported'
    : denied ? 'Browser notifications blocked in browser settings'
    : on ? 'Browser notifications ON (click to mute)'
    : 'Enable browser notifications for waiting sessions';
  btn.setAttribute('aria-pressed', on ? 'true' : 'false');
}
function toggleBrowserNotifications() {
  if (!('Notification' in window)) return Promise.resolve(false);
  if (Notification.permission === 'granted') {
    const next = !browserNotifsEnabled();
    localStorage.setItem('clanker_browser_notifs', next ? '1' : '0');
    updateNotifBtn();
    if (next) return _ensureWebPush();
    _disableWebPush();
    return Promise.resolve(false);
  }
  if (Notification.permission === 'default') {
    return Promise.resolve(Notification.requestPermission()).then(perm => {
      const on = perm === 'granted';
      localStorage.setItem('clanker_browser_notifs', on ? '1' : '0');
      updateNotifBtn();
      if (on) return _ensureWebPush();
      return false;
    }).catch(() => false);
  }
  updateNotifBtn();
  return Promise.resolve(false);
}

// ─── Live-First Layout, Quick-Jump Tabs, Search, Filter Pills & Grouping ───
// ─── The list: a socket brings each change when it comes (lib/livelist.py has the frames) ───
// /api/status is the way back: it is asked while the socket does not bring the list.
const LIST_STALL_MS = 16000;     // the server says something every 10 s (pinned by test_serve_ws.py)
function listLive() { return !!(listCards && Date.now() - listHeardAt < LIST_STALL_MS); }

function connectList() {
  clearTimeout(listRetry);
  if (document.hidden || listWs) return;
  const ws = listWs = new WebSocket((location.protocol === 'https:' ? 'wss:' : 'ws:') + '//' + location.host + '/ws/sessions');
  listHeardAt = Date.now();
  ws.onmessage = (e) => {
    if (listWs !== ws) return;
    listHeardAt = Date.now();
    listDelay = 600;
    const f = JSON.parse(e.data);
    if (f.build) heardBuild(f.build);
    if (f.all || (f.now && listCards)) applyList(f);
  };
  ws.onclose = () => {
    if (listWs !== ws) return;
    leaveList();
    listRetry = setTimeout(connectList, listDelay);
    listDelay = Math.min(listDelay * 2, 60000);
  };
}
function leaveList() {
  const ws = listWs;
  listWs = listCards = null;
  clearTimeout(listRetry);
  if (ws) { try { ws.close(); } catch (e) {} }
}

// ── A new version of the page ──
// The list socket names the version that the server has. A deploy closes each socket, so an open page hears of a new version
// when it connects again, and never asks for it. It loads the new version when nothing of yours is in the page, else it shows
// a button.
let newBuild = '', heardBefore = false, reloadHelpsNot = false;
const leaving = new Set();              // sockets that still wait for the answer to your last message
function heardBuild(build) {
  const nav = performance.getEntriesByType('navigation')[0];
  newBuild = build === BUILD ? '' : build;
  if (newBuild && !heardBefore && nav && nav.type === 'reload') reloadHelpsNot = true;     // never again and again
  heardBefore = true;
  takeNewPage();
}
function pageInUse() {
  return !!liveName || document.body.classList.contains('overlay-open') || !!document.querySelector('dialog[open]')
    || leaving.size > 0 || Object.values(boxes).some(b => b.draft || b.stash || b.failed)
    || [...document.querySelectorAll('input, textarea')].some(i => i.value !== i.defaultValue && i.offsetParent);
}
// `closed`: you closed a session just now. At any other time a page that you touch does not go away under your finger.
function takeNewPage(closed) {
  const touched = !closed && !!(navigator.userActivation && navigator.userActivation.isActive);
  const wait = !!newBuild && (reloadHelpsNot || touched || pageInUse());
  // On a device that is not yours the page keeps no text over a reload: no button there.
  document.getElementById('new-version').classList.toggle('show', wait && typeof FOREIGN === 'undefined');
  if (newBuild && !wait) location.reload();
}
function loadNewPage() {
  if (leaving.size || (uplink && uplink.pending() > 0)) { setTimeout(loadNewPage, 100); return; }
  Object.entries(boxes).forEach(([n, b]) => { if (b.stash) _setDraft(n, b.draft ? b.stash + '\n' + b.draft : b.stash); });
  location.reload();
}

// A card is a new object when it changes: tiled.js compares it with the one before.
function applyList(f) {
  const skew = Date.now() / 1000 - f.now;
  if (f.all || Math.abs(skew - clockSkew) > 2) clockSkew = skew;
  if (f.all) { listCards = f.all; listTop = {}; }
  for (const k in f.set) listCards[k] = Object.assign({}, listCards[k], f.set[k]);
  for (const k in f.un) { const c = listCards[k] = Object.assign({}, listCards[k]); f.un[k].forEach(x => { delete c[x]; }); }
  (f.gone || []).forEach(k => { delete listCards[k]; });
  Object.assign(listTop, f.top);
  if (f.use) listTop.account_usage = listTop.account_usage.map((row, i) => f.use[i] || row);
  _lastStatusText = null;
  showStatus(Object.values(listCards), listTop, !!(f.all || f.set || f.un || f.gone), !!(f.top || f.use));
  checkEnded();
}
function showStatus(sessions, top, cards, rest) {
  _lastStatusChangeAt = Date.now();
  _lastStatusSessions = sessions;
  accountsEnabled = !!top.accounts;
  if (rest) renderAccountUsage(top.account_usage);
  if (cards) renderLiveSessions(sessions);
  updateTerminalAccount();
  updateTermState();
  if (cards) updateNotifications(sessions);
}

document.addEventListener('visibilitychange', () => {
  if (document.hidden) { leaveList(); return; }        // a page that nobody sees asks nothing
  listDelay = 600;
  connectList();
  paintAges();
});

// Something was done here that changes the list: look now.
async function fetchStatus() {
  if (listLive()) { try { listWs.send('{"type":"look"}'); return; } catch (e) {} }
  try {
    const r = await fetch('/api/status');
    if (r.status === 401) { window.location = '/auth/login'; return; }
    const text = await r.text();
    if (text === _lastStatusText) return;
    let data; try { data = JSON.parse(text); } catch (e) { return; }
    if (listLive()) return;                    // the socket was faster
    _lastStatusText = text;
    showStatus(data.sessions, data, true, true);
  } catch (e) {}
}

function scheduleStatus() {
  if (statusInterval) clearTimeout(statusInterval);
  const ov = document.getElementById('terminal-overlay');
  const termOpen = !!(ov && ov.classList && ov.classList.contains('open'));
  const recentlyChanged = Date.now() - _lastStatusChangeAt < 60000;
  const delay = (termOpen || recentlyChanged) ? 5000 : 20000;
  statusInterval = setTimeout(async () => {
    if (!document.hidden) {
      if (!listLive()) {
        if (listWs && Date.now() - listHeardAt > LIST_STALL_MS) { leaveList(); connectList(); }
        await fetchStatus();
      } else renderAccountUsage(accountRows);             // the times in it
      checkEnded();
      if (newBuild) takeNewPage();
    }
    scheduleStatus();
  }, delay);
}

async function endShell(name, ev, force) {
  if (ev) ev.stopPropagation();
  if (!force && !confirm('End the shell ' + name + '?')) return;
  try {
    const r = await fetch('/api/session/close', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session: name, force: !!force }),
    });
    const d = await r.json();
    if (!d.ok) {
      if (!force && (d.message || '').includes('other programs run in it')) {
        if (confirm('A program still runs in ' + name + '. End it too?')) return endShell(name, null, true);
        return;
      }
      alert('Not ended: ' + (d.message || r.status));
    }
  } catch (e) { alert('The request to end ' + name + ' failed: ' + e); }
  fetchStatus();
}

// One browser notification for each time a session starts to need you, with the reason in
// its key. Kept in the browser: a reload or a second tab does not say it again.
let _notified = {};
try { _notified = JSON.parse(localStorage.getItem('clanker_notified')) || {}; } catch (e) {}
function _notifyWaiting(waiting) {
  const now = {}, fresh = [], freshKeys = [];
  waiting.forEach(s => {
    const key = _openKey(s) || s.session, why = s.substate || 'waiting';
    const inView = key === liveName || !!(window.ClankerTiles && window.ClankerTiles.has(key));
    if (_notified[key] !== why && !inView) {
      fresh.push(s.session);
      if (_openKey(s)) freshKeys.push(_openKey(s));
    }
    now[key] = why;
  });
  if (JSON.stringify(now) !== JSON.stringify(_notified)) {
    _notified = now;
    try { localStorage.setItem('clanker_notified', JSON.stringify(now)); } catch (e) {}
  }
  if (!_webPushActive && fresh.length && browserNotifsEnabled() && 'Notification' in window && Notification.permission === 'granted') {
    const targetKey = freshKeys[0] || '';
    const n = new Notification('Clanker: Input needed', { body: fresh.join(', '), tag: 'clanker-input', renotify: true });
    if (n) {
      n.onclick = () => {
        try { if (window.focus) window.focus(); } catch (e) {}
        if (targetKey) openTerminal(targetKey);
        else openWaitingSession();
        try { if (typeof n.close === 'function') n.close(); } catch (e) {}
      };
    }
  }
}

function updateNotifications(sessions) {
  const waiting = (sessions || []).filter(s => s.state === 'waiting');
  waitingSessions = waiting;
  if (window.tiledStatus) window.tiledStatus(sessions);
  _notifyWaiting(waiting);
  paintNeeds(waiting.length);
}

function openWaitingSession() {
  const s = waitingSessions.find(_openKey);
  if (s) openTerminal(_openKey(s));
}

// ─── The open session: Chat or Terminal ───
let liveTerm = null, liveFit = null, liveResizeHandler = null;
let liveReadOnly = false;
let liveMode = null;   // 'reader' = Chat · Terminal = 'pty' (xterm, desktop) or 'view' (the screen as text, touch)
let livePre = null;    // the <pre> element of 'view'
let liveHost = null;   // the element of the Terminal; Chat stays beside it in #terminal-body, hidden
let liveEnded = null;  // set when the page has stopped connecting: { gone, at }
let reconnectTimer = null, reconnectDelay = 600;
let _ptyCleanup = null; // removes PTY touch/wheel listeners on teardown

// The header says what the session does; the link only when it is broken.
let liveLink = '';
function setTermState(s) { liveLink = s; updateTermState(); }
function updateTermState() {
  const el = document.getElementById('terminal-state');
  if (!el) return;
  const s = liveReadOnly ? null : _sessionByKey(liveName);
  setText(el, liveLink || (liveReadOnly ? 'read only' : !s ? '' : stateWithAge(s)));
  el.title = liveLink || !s ? '' : (STATE_TITLE[s.state] || '');
  el.className = 'session-state ' + (liveLink ? 'link-bad' : s ? 'st-' + s.state : '');
  if (liveName && _box(liveName).held) showVerdict();
}

function liveSocketDead() { return !liveWs || liveWs.readyState > 1; }
function canConnect() { return !!(liveMode && liveName && !liveReadOnly && !liveEnded); }
function reconnectLive() {
  if (!canConnect()) return;
  setTermState('reconnecting…');
  (liveMode === 'pty' ? connectPty : connectView)(liveName);
}

// ── A session that is over, or cannot be opened: say so and stop ──
const WS_GONE = 4404, WS_REFUSED = 4409;          // close codes of lib/serve.py
function stopConnecting(gone, why) {
  liveEnded = { gone, at: Date.now() };
  _leaveSocket();
  const bar = document.getElementById('terminal-end'), ov = document.getElementById('terminal-overlay');
  document.getElementById('terminal-end-text').textContent = gone ? 'This session has ended.' : 'Not opened: ' + (why || 'no reason given');
  document.getElementById('terminal-end-btn').textContent = gone ? 'Close' : 'Try again';
  if (bar) bar.classList.add('show');
  if (ov) ov.classList.add('no-input');
  setTermState(gone ? 'ended' : 'not open');
}
function clearEnded() {
  liveEnded = null;
  const bar = document.getElementById('terminal-end'), ov = document.getElementById('terminal-overlay');
  if (bar) bar.classList.remove('show');
  if (ov) ov.classList.toggle('no-input', liveReadOnly);
}
function endedAction() {
  if (liveEnded && liveEnded.gone) { closeTerminal(); return; }
  clearEnded(); reconnectDelay = 600; reconnectLive();
}
// The session list decides too: a read-only session has no socket that could tell, and one that
// is listed again some seconds after its end was resumed under the same name.
function checkEnded() {
  if (!liveName || !_lastStatusSessions) return;
  const listed = !!_sessionByKey(liveName);
  if (liveReadOnly && !listed && !liveEnded) stopConnecting(true);
  else if (liveEnded && liveEnded.gone && listed && Date.now() - liveEnded.at > 8000) { clearEnded(); setTermState(''); reconnectLive(); }
}

// ── Stream liveness: judged on DATA ARRIVING, not on readyState ──────────────
const STALL_MS = 30000;        // > 2x the server heartbeat (pinned by test_serve_ws.py)
const STALL_POLL_MS = 5000;
let liveWatch = null, liveWatchTimer = null;

// ── Uplink liveness ─────────────────────────────────────────────────────────
const ACK_TIMEOUT_MS = 9000;   // pinned by test_serve_ws.py & test_live_js.py
const ACK_DEAD_AFTER = 2;
const ACK_SWEEP_MS = 1000;
const ACK_LATE_MS = 20000;     // an old socket is still heard this long for a late answer
let uplink = null, uplinkTimer = null;

function _ackSweep() {
  if (!uplink) return;
  const lost = uplink.sweep();
  for (const entry of lost) onSendFailed(entry.meta, false);
  // A lost message, or two lost anything: the next one must not go the same way.
  if (uplink.dead() || lost.some(e => e.meta && e.meta.kind === 'compose')) forceReconnect();
}
function _settle(up, msg) {
  if (!up) return;
  const entry = up.settle(msg.seq), late = entry ? null : up.late(msg.seq);
  if (msg.type === 'pong') return;
  const meta = (entry || late || {}).meta;
  if (meta && meta.kind === 'take') { meta.done(msg.ok ? msg.took : { from: 'error', why: msg.err }); return; }
  if (msg.ok) onSendOk((entry || late || {}).meta);
  else if (entry && (up === uplink || (entry.meta && entry.meta.kind === 'compose'))) onSendFailed(entry.meta, !msg.maybe, msg.err || 'the server could not deliver it');
}

// `sure`: it was not delivered. Otherwise nobody knows.
function onSendFailed(meta, sure, why) {
  if (!meta || meta.kind === 'ping') return;
  if (meta.kind === 'compose') { messageFailed(meta, sure, why); return; }
  if (meta.kind === 'take') { meta.done({ from: 'error', why: 'No answer from the terminal yet. Press the up arrow again' }); return; }
  setTermState('key not delivered');
  setTimeout(() => { if (liveLink === 'key not delivered') setTermState(''); }, 4000);
}

function armLiveWatch() {
  uplink = window.ClankerLiveWatch.createUplinkTracker({
    now: () => Date.now(), timeoutMs: ACK_TIMEOUT_MS, deadAfter: ACK_DEAD_AFTER,
  });
  liveWatch = window.ClankerLiveWatch.createStallWatchdog({
    now: () => Date.now(), stallMs: STALL_MS, graceMs: 4000,
  });
  liveWatch.setHidden(document.hidden);
  liveWatchTimer = setInterval(() => {
    if (!canConnect() || !liveWatch) return;
    if (liveSocketDead()) { scheduleReconnect(); return; }
    if (liveWatch.stalled()) forceReconnect();
  }, STALL_POLL_MS);
  uplinkTimer = setInterval(_ackSweep, ACK_SWEEP_MS);
}

// Leave the present socket. While an answer is due on it, it is still heard: closing right
// after "send" (the usual way on a phone) or a change to Terminal is no failed send.
function _leaveSocket() {
  const ws = liveWs, up = uplink;
  liveWs = null; uplink = null; liveWatch = null;
  if (liveWatchTimer) { clearInterval(liveWatchTimer); liveWatchTimer = null; }
  if (uplinkTimer) { clearInterval(uplinkTimer); uplinkTimer = null; }
  const lose = () => { if (up) up.sweep(true).forEach(e => { if (e.meta && e.meta.kind === 'compose') onSendFailed(e.meta, false); }); };
  if (!ws) { lose(); return; }
  const shut = () => { try { ws.close(); } catch (e) {} };
  if (ws.readyState !== WebSocket.OPEN || !up || !(up.pending() || up.lost())) { lose(); shut(); return; }
  leaving.add(ws);
  const end = setTimeout(() => { lose(); shut(); }, up.pending() ? ACK_TIMEOUT_MS : ACK_LATE_MS);
  ws.onmessage = (e) => {
    if (typeof e.data !== 'string') return;
    let msg; try { msg = JSON.parse(e.data); } catch (err) { return; }
    if (msg.type !== 'ack') return;
    _settle(up, msg);
    if (!up.pending()) { clearTimeout(end); shut(); }
  };
  ws.onclose = () => { clearTimeout(end); lose(); leaving.delete(ws); };
}

function forceReconnect() {
  if (!canConnect()) return;
  if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
  reconnectDelay = 600;
  reconnectLive();
}
function scheduleReconnect() {
  if (!canConnect() || reconnectTimer || document.hidden) return;
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    if (liveSocketDead()) reconnectLive();
  }, reconnectDelay);
  reconnectDelay = Math.min(reconnectDelay * 2, 5000);
}

function _connect(path) {
  _leaveSocket();
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const ws = new WebSocket(`${proto}//${location.host}/ws/${path}`);
  ws.binaryType = 'arraybuffer';
  const inBlue = ClankerUtils.mineInBlue();
  liveWs = ws;
  armKeepalive(ws);
  armLiveWatch();
  ws.onopen = () => {
    if (liveWs !== ws) return;
    setTermState('');
    if (liveMode !== 'pty') { if (window.directOn && window.directOn()) _wsWrite({ type: 'cursor', on: true }); return; }
    try { if (liveFit) liveFit.fit(); } catch (e) {}
    liveSendResize();
    if (liveTerm) liveTerm.focus();
  };
  ws.onmessage = (e) => {
    if (liveWs !== ws) return;
    if (liveWatch) liveWatch.touch();
    reconnectDelay = 600;            // served, not merely accepted
    if (typeof e.data !== 'string') { const text = inBlue(e.data); if (liveTerm) liveTerm.write(text); return; }
    let msg; try { msg = JSON.parse(e.data); } catch (err) { return; }
    if (msg.type === 'content') {
      ws.screen = ClankerUtils.screenOf(ws.screen, msg);
      if (livePre) { viewPending = ws.screen; viewCursor = msg.cursor || null; _viewSchedule(); }
      if (liveMode === 'reader' && window.readerFrame) window.readerFrame(ws.screen);
    } else if (msg.type === 'meta') {
      if ('tui' in msg) { viewIsTui = !!msg.tui; if (livePre) livePre.classList.toggle('tui-view', viewIsTui); }
    } else if (msg.type === 'ack' || msg.type === 'pong') _settle(uplink, msg);
  };
  ws.onclose = (e) => {
    if (liveWs !== ws) return;
    const code = e && e.code;
    if (code === WS_GONE || code === WS_REFUSED) { stopConnecting(code === WS_GONE, e.reason); return; }
    _leaveSocket();
    setTermState('reconnecting…'); scheduleReconnect();
  };
}
function connectPty(name) {
  const cols = Math.max(20, (liveTerm && liveTerm.cols) || 120);
  const rows = Math.max(10, (liveTerm && liveTerm.rows) || 40);
  _connect(`terminal/${encodeURIComponent(name)}?cols=${cols}&rows=${rows}`);
}
function connectView(name) { _connect('view/' + encodeURIComponent(name) + '?lines=1'); }      // only what changed (screenOf)

function liveSendResize() {
  if (liveTerm && liveWs && liveWs.readyState === WebSocket.OPEN) {
    liveWs.send(JSON.stringify({ type: 'resize', cols: liveTerm.cols, rows: liveTerm.rows }));
  }
}

const PTYSEQ = {
  'Enter':  String.fromCharCode(13),
  'Escape': String.fromCharCode(27),
  'Tab':    String.fromCharCode(9),
  'BSpace': String.fromCharCode(127),
  'Up':     String.fromCharCode(27) + '[A',
  'Down':   String.fromCharCode(27) + '[B',
  'Left':   String.fromCharCode(27) + '[D',
  'Right':  String.fromCharCode(27) + '[C',
  'PPage':  String.fromCharCode(27) + '[5~',
  'NPage':  String.fromCharCode(27) + '[6~',
  'C-c':    String.fromCharCode(3),
  'C-d':    String.fromCharCode(4),
};

// A phone or a tablet: the finger is its main pointer. Never its width: a phone on its side is wide.
function isTouch() {
  const mq = (q) => window.matchMedia(q).matches;
  return mq('(pointer: coarse)') || (navigator.maxTouchPoints > 0 && !mq('(any-pointer: fine)'));
}
function isDesktopSplitEligible() { return window.matchMedia('(min-width: 1280px)').matches; }

let splitViewPref = localStorage.getItem('clanker_split_view') === '1';

function _safeVibrate(pat) {
  try {
    if (navigator.vibrate && (!navigator.userActivation || navigator.userActivation.hasBeenActive)) {
      navigator.vibrate(pat);
    }
  } catch (e) {}
}

// Every session opens in Chat. A change to Terminal holds for that session until it is closed.
const inTerminal = new Set();
function terminalKind() { return isTouch() ? 'view' : 'pty'; }
function setTerminalMode(mode) {
  if (!liveName || !liveMode || liveReadOnly) return;    // read only: there is just the transcript
  const m = mode === 'reader' ? 'reader' : terminalKind();
  if (m === liveMode) return;
  _safeVibrate(15);
  const sameSocket = liveMode !== 'pty' && m !== 'pty';
  if (m === 'reader') inTerminal.delete(liveName); else inTerminal.add(liveName);
  _dropTerminal();
  _showMode(m, sameSocket);
}

// Show Chat or Terminal of the open session. Chat stays in the page behind the Terminal.
let chatBuilt = false;
function _showMode(m, sameSocket) {
  const body = document.getElementById('terminal-body');
  liveMode = m;
  if (body) body.classList.toggle('chat-behind', m !== 'reader');
  if (m === 'reader') {
    // Chat gets no connect function when nothing can be typed: it then shows no live screen either.
    const connect = liveReadOnly ? null : () => { if (!sameSocket) connectView(liveName); };
    if (chatBuilt && !window.readerResume) connect();
    else if (!chatBuilt || !window.readerResume(liveName, connect)) window.buildReaderTerminal(liveName, connect);
    chatBuilt = true;
  } else {
    if (chatBuilt && window.readerSuspend) window.readerSuspend();
    liveHost = document.createElement('div');
    liveHost.className = 'term-host';
    body.appendChild(liveHost);
    if (m === 'pty') buildPtyTerminal(liveName); else buildViewTerminal(liveName, sameSocket);
  }
  // Chat may have asked for its few rows only (reader.js): the Terminal needs the whole screen.
  if (sameSocket && m !== 'reader') _wsWrite({ type: 'rows', n: 0 });
  updateModeBtn();
  updateBox();
  if (window.boxShown) window.boxShown();
}

function updateModeBtn() {
  document.querySelectorAll('.term-seg-btn[data-term-mode]').forEach(btn => {
    const on = (btn.dataset.termMode === 'reader') === (liveMode === 'reader');
    btn.classList.toggle('active', on);
    btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    btn.disabled = liveReadOnly && btn.dataset.termMode !== 'reader';
  });
}

// ─── Desktop Split View (>= 1280px) ───
function applySplitView() {
  const ov = document.getElementById('terminal-overlay');
  const open = !!(ov && ov.classList && ov.classList.contains('open'));
  const active = splitViewPref && isDesktopSplitEligible() && open;
  if (document.body && document.body.classList) {
    document.body.classList.toggle('split-view-active', active);
  }
  const btn = document.getElementById('terminal-split-btn');
  if (btn) {
    btn.classList.toggle('active', active);
    const lbl = btn.querySelector('.split-lbl');
    if (lbl) lbl.textContent = active ? 'Full' : 'Split';
    btn.title = active ? 'Expand terminal to full viewport' : 'Dock terminal beside Live Sessions';
  }
  if (active) resetTerminalViewport();
  else if (open) applyTerminalViewport();
  if (liveFit) {
    requestAnimationFrame(() => {
      try { liveFit.fit(); liveSendResize(); } catch (e) {}
    });
    setTimeout(() => {
      try { if (liveFit) { liveFit.fit(); liveSendResize(); } } catch (e) {}
    }, 80);
  }
}

function toggleSplitView() {
  splitViewPref = !splitViewPref;
  try { localStorage.setItem('clanker_split_view', splitViewPref ? '1' : '0'); } catch (e) {}
  applySplitView();
}

if (typeof window !== 'undefined' && window.matchMedia) {
  const splitMq = window.matchMedia('(min-width: 1280px)');
  const onSplitChange = () => applySplitView();
  if (splitMq.addEventListener) splitMq.addEventListener('change', onSplitChange);
  else if (splitMq.addListener) splitMq.addListener(onSplitChange);
}

function _dropTerminal() {
  if (viewAppScrolled) for (let i = 0; i < 16; i++) wsScrollKey('NPage');
  if (liveResizeHandler) { window.removeEventListener('resize', liveResizeHandler); liveResizeHandler = null; }
  if (_ptyCleanup) { try { _ptyCleanup(); } catch (e) {} _ptyCleanup = null; }
  if (liveTerm) { try { liveTerm.dispose(); } catch (e) {} liveTerm = null; }
  if (viewLatch) { viewLatch.clear(); viewLatch = null; }
  if (viewScroller) { viewScroller.stop(); viewScroller = null; }
  if (viewResizeObs) { viewResizeObs.disconnect(); viewResizeObs = null; }
  if (liveHost) { liveHost.remove(); liveHost = null; }
  jumpLiveBtn = null; toChatBtn = null; viewScrolledUp = false; viewAppScrolled = false; viewStickBottom = true;
  ClankerUtils.richStop(viewRich); viewRich = null;
  viewLineCache = []; liveFit = null; livePre = null;
}
function _teardownActiveSession() {
  _dropTerminal();
  if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
  _leaveSocket();
  if (chatBuilt && window.teardownReader) window.teardownReader();
  chatBuilt = false; clearEnded(); liveLink = '';
  liveMode = null; liveName = null; liveReadOnly = false;
  viewPending = null; viewLastFrame = null; viewIsTui = false;
}

// ── Sign out: the dialog of live.html ──
const _tabs = 'BroadcastChannel' in window ? new BroadcastChannel('clanker-tabs') : null;
function _eraseHere() { _disableWebPush(); try { localStorage.clear(); sessionStorage.clear(); } catch (e) {} }
if (_tabs) _tabs.addEventListener('message', (e) => {
  if ((e.data || {}).is === 'erase') { _eraseHere(); location.replace('/auth/login'); }
});
function openSignOut() { document.getElementById('signout').showModal(); }
// The ping for a new sign-in opens /#signout. The name leaves the address, so that a reload does not open it again.
function signOutFromUrl() {
  if (location.hash !== '#signout') return;
  history.replaceState(null, '', location.pathname + location.search);
  openSignOut();
}
function closeSignOut() { document.getElementById('signout').close(); }
async function signOut(e) {
  const btn = e.submitter, how = btn && btn.value;
  if (how === 'erase') {
    _eraseHere();
    if (_tabs) _tabs.postMessage({ is: 'erase' });
  } else if (how === 'others') {
    e.preventDefault();
    const say = btn.querySelector('span');
    try {
      const r = await fetch('/auth/logout', { method: 'POST', body: new URLSearchParams({ how }) });
      say.textContent = r.ok ? 'Done. Each other device must sign in again.' : 'Not done: the server answered ' + r.status + '.';
    } catch (err) { say.textContent = 'Not done: ' + err; }
  }
}

// ── The address: #s=<name>. Back closes the session, a reload or a link opens it. ──
function _urlSession() {
  const m = /^#s=(.+)$/.exec(location.hash || '') || /[?&]s=([^&#]+)/.exec(location.search || '');
  try { return m ? decodeURIComponent(m[1]) : ''; } catch (e) { return ''; }
}
function _urlOpen(name) {
  const st = history.state || {}, bare = location.pathname;
  if (window.oneTab) oneTab.sessionOpens();
  if (st.s === name && /^#s=/.test(location.hash || '') && _urlSession() === name && !/[?&]s=/.test(location.search || '')) return;
  const go = { s: name }, url = typeof FOREIGN === 'object' ? bare : '#s=' + encodeURIComponent(name);   // no name in a foreign history
  if (st.s || st.spare || (window.oneTab && oneTab.keepEntry()) || /[?&]s=/.test(location.search || '')) { history.replaceState(go, '', url); return; }
  if (_urlSession()) history.replaceState(null, '', bare);           // a link: Back leads to the list
  history.pushState(go, '', url);
}
// The X keeps the entry as a spare for the next session, so that they do not pile up.
function _urlClose() {
  if (window.oneTab) oneTab.sessionCloses();
  const rest = location.pathname + (liveViewTab === 'ntfy' && typeof FOREIGN === 'undefined' ? '#ntfy' : '');
  if ((history.state || {}).s || /^#s=/.test(location.hash || '')) history.replaceState({ spare: true }, '', rest);
}
function openFromUrl() {
  const name = _urlSession();
  if (name && name !== liveName) openTerminal(name);
}
function ntfyFromUrl() {
  if (location.hash === '#ntfy') setViewTab('ntfy', true);
}
window.addEventListener('hashchange', openFromUrl);
window.addEventListener('hashchange', signOutFromUrl);
window.addEventListener('hashchange', ntfyFromUrl);
window.addEventListener('popstate', () => { if (_urlSession()) openFromUrl(); else if (liveName) closeTerminal(); });

function openTerminal(name) {
  // Cleanly tear down any prior session (e.g. clicking another card in Split View)
  if (liveMode) _teardownActiveSession();
  liveSession = name; liveName = name;
  reconnectDelay = 600;
  const info = _sessionByKey(name);
  liveReadOnly = !!(info && info.open === 'read');
  const titleEl = document.getElementById('terminal-title');
  if (titleEl) titleEl.textContent = info ? info.session : name;
  updateTerminalAccount();
  setTermState('');
  const overlay = document.getElementById('terminal-overlay');
  if (overlay) {
    if (!overlay.classList.contains('open')) _pageScrollAt = window.scrollY || 0;
    overlay.classList.toggle('no-input', liveReadOnly);
    overlay.classList.toggle('touch', isTouch());
    overlay.classList.add('open');
  }
  _urlOpen(name);
  _updateFab();
  const bodyEl = document.getElementById('terminal-body');
  if (bodyEl) bodyEl.innerHTML = '';
  applySplitView();
  if (liveReadOnly && bodyEl) {
    const note = document.createElement('div');
    note.className = 'term-note';
    note.textContent = 'This session runs in a terminal outside tmux. You can read it here, but not type into it.';
    bodyEl.appendChild(note);
  }
  _loadBox();
  _showMode(!liveReadOnly && inTerminal.has(name) ? terminalKind() : 'reader', false);
  // Highlight active session card in Live Sessions list
  document.querySelectorAll('.session-card[data-session]').forEach(c => {
    c.classList.toggle('active-session', c.dataset.session === name);
  });
}

// ── Scrolling ──
// One rule for every terminal mode: the text moves as far as the wheel or the finger does.
// A terminal program scrolls by whole lines (measured 2026-12-23: Claude moves one line per
// wheel event), so pixels add up to lines here and the rest is kept for the next event.
// Before, each event sent 3 lines or more, and a trackpad sends dozens of 2-15 px events.
const FLING_MIN = 0.35;       // px/ms: a slower release does not glide
const FLING_STOP = 0.04;
const FLING_DECAY = 0.0035;   // per ms
// `absorb(px)`, when given, moves something else first and returns what is left over.
function createLineScroller(rowPx, emit, absorb) {
  let acc = 0, raf = null, glide = null, lastY = null, lastT = 0, v = 0;
  const flush = () => {
    raf = null;
    const row = rowPx() || 17;
    const n = Math.trunc(acc / row);
    if (n) { acc -= n * row; emit(n); }       // + = down, towards the newest
  };
  const push = (px) => {
    if (px && absorb) px = absorb(px);
    if (!px) return;
    if (acc && (px > 0) !== (acc > 0)) acc = 0; // turned round: answer at once
    acc += px;
    if (!raf) raf = requestAnimationFrame(flush);
  };
  const halt = () => { if (glide) { cancelAnimationFrame(glide); glide = null; } };
  return {
    wheel(e, rows) {
      halt();
      const d = e.deltaY || (e.shiftKey ? e.deltaX : 0) || 0;
      const unit = e.deltaMode === 1 ? rowPx() : e.deltaMode === 2 ? rowPx() * (rows || 24) : 1;
      push(d * unit * (e.shiftKey ? 4 : 1));
    },
    // `t` is the event's own time: on a busy page the handler runs late.
    touchStart(y, t) { halt(); acc = 0; lastY = y; lastT = t; v = 0; },
    touchMove(y, t) {
      if (lastY == null) return;
      const px = lastY - y, dt = Math.max(1, t - lastT);
      v = 0.7 * (px / dt) + 0.3 * v;
      lastY = y; lastT = t;
      push(px);
    },
    touchEnd(at) {
      const resting = lastY == null || at - lastT > 80;
      lastY = null;
      if (resting || Math.abs(v) < FLING_MIN) return;
      let t = Date.now();
      const step = () => {
        const now = Date.now(), dt = Math.max(1, now - t);
        t = now;
        v *= Math.exp(-FLING_DECAY * dt);
        if (Math.abs(v) < FLING_STOP) { glide = null; return; }
        push(v * Math.min(50, dt));          // a slow page glides less far, not longer
        glide = requestAnimationFrame(step);
      };
      glide = requestAnimationFrame(step);
    },
    stop() { halt(); if (raf) { cancelAnimationFrame(raf); raf = null; } acc = 0; lastY = null; },
  };
}

// The page behind the terminal never scrolls. The page itself is locked (app.css,
// body.overlay-open); beside a docked terminal it is not, so a wheel or a finger over the
// terminal that nothing in it can use ends here.
let _pageScrollAt = 0;
function _overlayTakesScroll(target, overlay) {
  for (let el = target; el && el !== overlay && el.nodeType === 1; el = el.parentElement) {
    if (el.scrollHeight > el.clientHeight + 1 && /auto|scroll/.test(getComputedStyle(el).overflowY)) return true;
    if (el.scrollWidth > el.clientWidth + 1 && /auto|scroll/.test(getComputedStyle(el).overflowX)) return true;
  }
  return false;
}
(function guardOverlayScroll() {
  const ov = document.getElementById('terminal-overlay');
  if (!ov || !ov.addEventListener) return;
  const guard = (e) => {
    if (e.touches && e.touches.length > 1) return;       // pinch zoom stays
    if (e.cancelable && !e.defaultPrevented && !_overlayTakesScroll(e.target, ov)) e.preventDefault();
  };
  ov.addEventListener('wheel', guard, { passive: false });
  ov.addEventListener('touchmove', guard, { passive: false });
})();

// ── PTY SGR wheel helper (wheel, touch, Shift+PgUp/PgDn) ──
function _ptyMouseTracking(term) {
  return !!(term && term.modes && term.modes.mouseTrackingMode && term.modes.mouseTrackingMode !== 'none');
}
function _ptyAltScreen(term) {
  return !!(term && term.buffer && term.buffer.active && term.buffer.active.type === 'alternate');
}
function _sendPtyWheelTicks(dir, ticks, col, row) {
  if (!liveTerm || !liveWs || liveWs.readyState !== WebSocket.OPEN) return false;
  const c = Math.max(1, Math.min(liveTerm.cols || 80, Math.round(col || (liveTerm.cols || 80) / 2)));
  const r = Math.max(1, Math.min(liveTerm.rows || 24, Math.round(row || (liveTerm.rows || 24) / 2)));
  const btn = dir === 'up' ? 64 : 65;
  const seq = '\x1b[<' + btn + ';' + c + ';' + r + 'M';
  const count = Math.max(1, Math.min(40, ticks || 1));
  return _wsWrite({ type: 'input', data: seq.repeat(count) });
}

// ── Interactive xterm.js over the PTY bridge ──
function buildPtyTerminal(name) {
  const container = liveHost;
  container.innerHTML = '<div class="term-loading">loading terminal…</div>';
  _ensureXterm().then(() => {
    if (liveHost !== container) return;
    container.innerHTML = '';
    const term = new Terminal({
      theme: _xtermTheme(),
      fontFamily: 'JetBrains Mono, JuliaMono, ui-monospace, monospace',
      fontSize: 13,
      cursorBlink: false,
      scrollback: 5000,
      macOptionClickForcesSelection: true,
      allowProposedApi: true,
    });
    const fit = new FitAddon.FitAddon();
    term.loadAddon(fit);
    try { term.loadAddon(new WebLinksAddon.WebLinksAddon()); } catch (e) {}
    term.open(container);
    try {
      const gl = new WebglAddon.WebglAddon();
      gl.onContextLoss(() => { try { gl.dispose(); } catch (e) {} });
      term.loadAddon(gl);
    } catch (e) {}
    // xterm keeps a picture of each character: one that it drew before its font came is drawn again.
    const fontCame = () => { if (liveTerm === term) term.clearTextureAtlas(); };
    if (document.fonts && document.fonts.addEventListener) {
      document.fonts.addEventListener('loadingdone', fontCame);
      ['─⏺❯', '∑λ⎛'].forEach(t => document.fonts.load('13px JuliaMono', t).catch(() => {}));
    }
    const rich = {};
    const drawRich = (r) => { if (liveTerm === term) r.pty(term, container); };
    term.onRender(({ start, end }) => {
      if (rich.rich) { drawRich(rich.rich); return; }
      const b = term.buffer.active, rows = [];
      for (let y = start; y <= end; y++) { const l = b.getLine(b.viewportY + y); if (l) rows.push(l.translateToString(true)); }
      ClankerUtils.richScreen(rich, name, rows, drawRich);
    });
    // Compute initial viewport geometry BEFORE opening WS so ?cols=&rows= matches byte 0
    try { fit.fit(); } catch (e) {}
    liveTerm = term; liveFit = fit;

    const hoverState = { lastHoverAt: 0 };
    term.onData(d => {
      if (!liveWs || liveWs.readyState !== WebSocket.OPEN) return;
      const filtered = _filterPtyHover(d, hoverState);
      if (filtered) liveWs.send(JSON.stringify({ type: 'input', data: filtered }));
    });
    term.onResize(() => liveSendResize());

    term.attachCustomKeyEventHandler(ev => {
      if (ev.type !== 'keydown') return true;
      if (window.ptyKey && window.ptyKey(ev)) { ev.preventDefault(); return false; }
      // Ctrl-C with a selection copies: the browser's own copy asks xterm for the text.
      if (ev.ctrlKey && !ev.shiftKey && !ev.altKey && !ev.metaKey && ev.key.toLowerCase() === 'c' && term.hasSelection()) {
        setTimeout(() => term.clearSelection(), 0);
        return false;
      }
      // Shift+PageUp / Shift+PageDown on the alt screen: the program scrolls, not xterm
      if (ev.shiftKey && (ev.key === 'PageUp' || ev.key === 'PageDown') && _ptyAltScreen(term)) {
        ev.preventDefault();
        const up = ev.key === 'PageUp';
        if (_ptyMouseTracking(term)) _sendPtyWheelTicks(up ? 'up' : 'down', 8);
        else wsScrollKey(up ? 'PPage' : 'NPage');
        return false;
      }
      return true;
    });

    // A program that takes the mouse gets the plain drag: tell how to select.
    let dragFrom = null, hintTimer = null;
    const onDown = (e) => { dragFrom = e.button === 0 ? e.clientX : null; };
    const onUp = (e) => {
      const far = dragFrom != null && Math.abs(e.clientX - dragFrom) > 20;
      dragFrom = null;
      if (!far || term.hasSelection() || !_ptyMouseTracking(term)) return;
      let hint = container.querySelector('.term-hint');
      if (!hint) { hint = document.createElement('div'); hint.className = 'term-hint'; container.appendChild(hint); }
      hint.textContent = (/Mac/.test(navigator.platform || '') ? 'Option' : 'Shift') + '+drag selects text, Ctrl+C copies it';
      clearTimeout(hintTimer);
      hintTimer = setTimeout(() => hint.remove(), 5000);
    };
    container.addEventListener('mousedown', onDown, true);
    container.addEventListener('mouseup', onUp, true);

    // On the alt screen (tmux always is) the program scrolls, not xterm: wheel and touch
    // become wheel events for it, or pages when it takes no mouse.
    const rowPx = () => {
      const scr = container.querySelector && container.querySelector('.xterm-screen');
      return (scr && scr.clientHeight && term.rows) ? scr.clientHeight / term.rows : 17;
    };
    let at = null, pageAcc = 0;
    const scroller = createLineScroller(rowPx, (n) => {
      if (liveTerm !== term) return;
      if (_ptyMouseTracking(term)) { _sendPtyWheelTicks(n < 0 ? 'up' : 'down', Math.abs(n), at && at.col, at && at.row); return; }
      pageAcc += n;
      const page = Math.max(4, Math.floor((term.rows || 24) / 2));
      while (Math.abs(pageAcc) >= page) {
        wsScrollKey(pageAcc < 0 ? 'PPage' : 'NPage');
        pageAcc -= Math.sign(pageAcc) * page;
      }
    });
    const place = (x, y) => {
      const rect = container.getBoundingClientRect();
      at = (rect.width > 0 && rect.height > 0) ? {
        col: Math.ceil(((x - rect.left) / rect.width) * (term.cols || 80)),
        row: Math.ceil(((y - rect.top) / rect.height) * (term.rows || 24)),
      } : null;
    };
    const appScrolls = () => liveMode === 'pty' && liveTerm === term && (_ptyMouseTracking(term) || _ptyAltScreen(term));
    const onWheel = (e) => {
      if (e.ctrlKey || !appScrolls()) return;             // ctrl+wheel is the browser's zoom
      e.preventDefault();
      e.stopPropagation();
      place(e.clientX, e.clientY);
      scroller.wheel(e, term.rows);
    };
    const onTouchStart = (e) => {
      if (!e.touches || e.touches.length !== 1) { scroller.stop(); return; }
      place(e.touches[0].clientX, e.touches[0].clientY);
      scroller.touchStart(e.touches[0].clientY, e.timeStamp);
    };
    const onTouchMove = (e) => {
      if (!e.touches || e.touches.length !== 1 || !appScrolls()) return;
      if (e.cancelable) e.preventDefault();               // every move, or the browser starts its own scroll
      scroller.touchMove(e.touches[0].clientY, e.timeStamp);
    };
    const onTouchEnd = (e) => scroller.touchEnd(e.timeStamp);

    container.addEventListener('wheel', onWheel, { passive: false, capture: true });
    container.addEventListener('touchstart', onTouchStart, { passive: true });
    container.addEventListener('touchmove', onTouchMove, { passive: false });
    container.addEventListener('touchend', onTouchEnd, { passive: true });
    container.addEventListener('touchcancel', scroller.stop, { passive: true });
    _ptyCleanup = () => {
      scroller.stop();
      ClankerUtils.richStop(rich);
      if (document.fonts && document.fonts.removeEventListener) document.fonts.removeEventListener('loadingdone', fontCame);
      container.removeEventListener('wheel', onWheel, { capture: true });
      container.removeEventListener('touchstart', onTouchStart);
      container.removeEventListener('touchmove', onTouchMove);
      container.removeEventListener('touchend', onTouchEnd);
      container.removeEventListener('touchcancel', scroller.stop);
    };

    liveResizeHandler = () => { try { fit.fit(); liveSendResize(); } catch (e) {} };
    window.addEventListener('resize', liveResizeHandler);
    connectPty(name);
    setTimeout(() => { try { fit.fit(); liveSendResize(); } catch (e) {} }, 60);
  }).catch(() => {
    if (liveHost === container) container.innerHTML = '<div class="term-loading">terminal failed to load — reopen to retry</div>';
  });
}

function armKeepalive(ws) {
  const iv = setInterval(() => {
    if (document.hidden) return;
    if (ws.readyState === WebSocket.OPEN) {
      if (ws === liveWs) _wsSendTracked({ type: 'ping' }, { kind: 'ping' });
    } else clearInterval(iv);
  }, 25000);
  ws.addEventListener('close', () => clearInterval(iv));
}

// ── Capture-pane view ──
let viewPending = null, viewLastFrame = null, viewCursor = null;
let viewRows = [];                 // for each line of the page: its row on the terminal's screen
let viewLatch = null;
function _viewPaintLatch() {
  if (!viewLatch) {
    viewLatch = window.ClankerLiveWatch.createPaintLatch({
      raf: (fn) => requestAnimationFrame(fn),
      cancelRaf: (h) => cancelAnimationFrame(h),
      now: () => Date.now(),
      staleMs: 1000,
    });
  }
  return viewLatch;
}
let jumpLiveBtn = null, toChatBtn = null, viewScrolledUp = false, viewIsTui = false;
let viewAppScrolled = false;
let viewStickBottom = true;
let viewResizeObs = null;
let viewLastCH = 0;
let viewLineCache = [];           // the keys of the lines of the page
let viewRich = null;              // the formulas on the page (rich.js), and the lines that they stand in
const viewMemo = {};              // the lines of the last screen, read

// Is the frame at its bottom, so that a redraw keeps it there? A full-screen program's frame
// is often only a few px too tall: with 24 px of slack each redraw put it back at the bottom
// and took the next 20 px of the finger (2026-12-23).
function _viewNearBottom(pre) {
  return pre.scrollHeight - pre.scrollTop - pre.clientHeight < (viewIsTui ? 2 : 24);
}

function _viewRenderNow() {
  if (viewPending == null || !livePre) return;
  viewLastFrame = viewPending;
  const atBottom = _viewNearBottom(livePre);
  const list = ClankerUtils.renderAnsiToLineList(viewPending, todosHidden, !!window.directOn && window.directOn(), viewMemo);
  viewRows = list.map(l => l.row);
  viewLineCache = ClankerUtils.patchLines(livePre, viewLineCache, list);
  if (viewRich) { viewRich.list = list; ClankerUtils.richScreen(viewRich, viewRich.name, list.map(l => l.text || ''), viewRich.draw); }
  if (atBottom) livePre.scrollTop = livePre.scrollHeight;
  viewPending = null;
  if (window.termCursor) window.termCursor(viewCursor);
}

function _viewSchedule() {
  if (document.hidden) return;
  _viewPaintLatch().schedule(_viewRenderNow);
}

function _setScrolled(v) {
  viewScrolledUp = v;
  if (jumpLiveBtn) jumpLiveBtn.classList.toggle('show', v);
  // Past the top of the frame only the program's own screen scrolls, for every viewer: the history is in Chat.
  if (toChatBtn) toChatBtn.classList.toggle('show', v && viewAppScrolled);
}

function viewScroll(dir) {
  if (liveMode === 'reader') {
    const feed = document.getElementById('reader-feed');
    if (feed) feed.scrollTop += (dir === 'up' ? -0.85 : 0.85) * feed.clientHeight;
    return;
  }
  if (liveMode === 'pty') {
    // Never call liveTerm.focus() on scroll button taps (prevents popping mobile keyboard!)
    if (_ptyMouseTracking(liveTerm)) _sendPtyWheelTicks(dir, 5);
    else wsScrollKey(dir === 'up' ? 'PPage' : 'NPage');
    return;
  }
  if (livePre) {
    const room = dir === 'up'
      ? livePre.scrollTop > 4
      : livePre.scrollHeight - livePre.scrollTop - livePre.clientHeight > 4;
    if (room) {
      livePre.scrollTop += (dir === 'up' ? -0.9 : 0.9) * livePre.clientHeight;
      return;
    }
  }
  wsScrollKey(dir === 'up' ? 'PPage' : 'NPage');
  if (dir === 'up') { viewAppScrolled = true; _setScrolled(true); }
}

function _viewSnapLive() {
  viewAppScrolled = false;
  viewStickBottom = true;
  if (livePre) livePre.scrollTop = livePre.scrollHeight;
  _setScrolled(false);
}

function jumpToLive() {
  if (viewAppScrolled) for (let i = 0; i < 14; i++) wsScrollKey('NPage');
  _viewSnapLive();
}

// View mode: the server turns lines into wheel events for the program in the pane.
let viewScroller = null;
function viewWheel(lines) {
  if (!viewIsTui || !_wsWrite({ type: 'wheel', lines })) return;
  if (lines < 0) { viewAppScrolled = true; _setScrolled(true); }
}

function buildViewTerminal(name, sameSocket) {
  viewLastCH = 0;
  const container = liveHost;
  const pre = document.createElement('pre');
  pre.className = 'live-terminal-pre';
  pre.id = 'live-pre';
  pre.classList.toggle('tui-view', viewIsTui);
  container.appendChild(pre);
  livePre = pre;
  const mine = viewRich = { name, list: [] };
  mine.draw = (rich) => {
    if (viewRich !== mine || livePre !== pre || pre.children.length !== mine.list.length) return;
    const atBottom = _viewNearBottom(pre);
    rich.view(pre, mine.list);
    if (atBottom) pre.scrollTop = pre.scrollHeight;
  };

  const chip = (cls, text, fn) => {
    const b = document.createElement('button');
    b.type = 'button'; b.className = cls; b.textContent = text;
    b.addEventListener('click', fn);
    container.appendChild(b);
    return b;
  };
  jumpLiveBtn = chip('jump-live', '↓ live', jumpToLive);
  toChatBtn = chip('jump-live to-chat', 'Open Chat for the history', () => setTerminalMode('reader'));
  chip('direct-chip', 'Type here', () => window.setDirect(true)).title = 'Type straight into the terminal';

  let tapY = null, tapT = 0, tapST = 0;

  pre.addEventListener('scroll', () => {
    if (pre.clientHeight !== viewLastCH) { viewLastCH = pre.clientHeight; return; }
    const nearBottom = _viewNearBottom(pre);
    viewStickBottom = nearBottom;
    if (!nearBottom) _setScrolled(true);
    else if (!viewAppScrolled) _setScrolled(false);
  }, { passive: true });

  viewResizeObs = new ResizeObserver(() => {
    viewLastCH = pre.clientHeight;
    if (viewStickBottom) pre.scrollTop = pre.scrollHeight;
  });
  viewResizeObs.observe(pre);

  const lineH = parseFloat(getComputedStyle(pre).lineHeight) || 17;
  // One movement: the visible frame first, then the program in the pane. The browser must
  // not scroll the frame itself: it would keep the finger, and the program would get nothing.
  const scroller = viewScroller = createLineScroller(() => lineH, viewWheel, (px) => {
    const max = Math.max(0, pre.scrollHeight - pre.clientHeight);
    const from = Math.min(max, Math.max(0, pre.scrollTop));
    const to = Math.min(max, Math.max(0, from + px));
    if (to !== from) pre.scrollTop = to;
    return px - (to - from);
  });
  pre.addEventListener('wheel', (e) => {
    if (!viewIsTui || e.ctrlKey) return;
    e.preventDefault();
    scroller.wheel(e);
  }, { passive: false });
  // A finger belongs to the element it first touched. Here that is a line of text, and a
  // redraw can replace it: its later moves then never reach `pre`. So the moves are read
  // from that element itself.
  let tY = null, held = null;
  let side = null;
  const onMove = (e) => {
    if (!viewIsTui || tY == null) return;
    if (e.touches.length > 1) { drop(); return; }                      // pinch zoom
    if (side) {                                                       // a wide table or formula (rich.js): the browser moves it
      const dx = Math.abs(e.touches[0].clientX - side.x), dy = Math.abs(e.touches[0].clientY - tY);
      side = null;
      if (dx > dy) { drop(); return; }
    }
    tY = e.touches[0].clientY;
    if (e.cancelable) e.preventDefault();
    scroller.touchMove(tY, e.timeStamp);
  };
  const letGo = () => {
    if (held) {
      held.removeEventListener('touchmove', onMove);
      held.removeEventListener('touchend', onEnd);
      held.removeEventListener('touchcancel', drop);
    }
    held = null; tY = null; tapY = null;
  };
  const drop = () => { scroller.stop(); letGo(); };
  const onEnd = (e) => {
    const t = e.changedTouches && e.changedTouches[0];
    if (t && tapY != null && Math.abs(t.clientY - tapY) < 8 &&
        Date.now() - tapT < 350 && Math.abs(pre.scrollTop - tapST) < 4) {
      const inp = window.directOn && window.directOn() ? document.getElementById('direct-input') : composeInput();
      if (inp) inp.focus({ preventScroll: true });
    }
    if (tY != null) scroller.touchEnd(e.timeStamp);
    letGo();
  };
  pre.addEventListener('touchstart', (e) => {
    letGo();
    if (e.touches.length > 1) { scroller.stop(); return; }
    held = e.target;
    held.addEventListener('touchmove', onMove, { passive: false });
    held.addEventListener('touchend', onEnd);
    held.addEventListener('touchcancel', drop);
    const box = held.closest && held.closest('.t-table, .t-block .katex-display');
    side = box && box.scrollWidth > box.clientWidth ? { x: e.touches[0].clientX } : null;
    tY = e.touches[0].clientY;
    tapY = tY; tapT = Date.now(); tapST = pre.scrollTop;
    scroller.touchStart(tY, e.timeStamp);
  }, { passive: true });

  if (!sameSocket) connectView(name);
}

function closeTerminal() {
  _teardownActiveSession();
  const ov = document.getElementById('terminal-overlay');
  const docked = !!(document.body && document.body.classList && document.body.classList.contains('split-view-active'));
  if (ov) ov.classList.remove('open');
  if (document.body && document.body.classList) document.body.classList.remove('split-view-active');
  _updateFab();
  // Back where the page was. Beside a docked terminal the page scrolls by itself.
  if (!docked && window.scrollTo && Math.abs((window.scrollY || 0) - _pageScrollAt) > 1) window.scrollTo(0, _pageScrollAt);
  liveSession = null;
  inTerminal.clear();
  _urlClose();
  updateBox();
  resetTerminalViewport();
  document.querySelectorAll('.session-card.active-session').forEach(c => c.classList.remove('active-session'));
  if (newBuild) takeNewPage(true);
}

// ── Unified verified input ──
const SEND_BUFFER_MAX = 512 * 1024;

function _wsWrite(obj) {
  if (!liveWs || liveWs.readyState !== WebSocket.OPEN) return false;
  if (liveWs.bufferedAmount > SEND_BUFFER_MAX) {
    forceReconnect();
    return false;
  }
  try { liveWs.send(JSON.stringify(obj)); return true; }
  catch (e) { return false; }
}

function _wsSendTracked(obj, meta) {
  if (!uplink) return false;
  const up = uplink, n = up.track(meta);
  const sent = _wsWrite(Object.assign({ seq: n }, obj));
  if (!sent) up.settle(n);
  return sent;
}

function sendText(text, meta) {
  if (!text) return false;
  const ok = _wsSendTracked({ type: liveMode === 'pty' ? 'input' : 'keys', data: text }, meta || { kind: 'text' });
  if (ok) _viewSnapLive();
  return ok;
}

function wsKey(key, meta) {
  if (liveMode !== 'pty') return _wsSendTracked({ type: 'key', data: key }, meta || { kind: 'key', key: key });
  const seq = PTYSEQ[key];
  if (seq == null) return false;
  const ok = _wsSendTracked({ type: 'input', data: seq }, meta || { kind: 'key', key: key });
  if (ok && liveTerm && key !== 'PPage' && key !== 'NPage') liveTerm.focus();
  return ok;
}

function sendNamed(key) {
  const ok = wsKey(key);
  if (key !== 'PPage' && key !== 'NPage') _viewSnapLive();
  return ok;
}

function wsScrollKey(key) {
  if (liveMode !== 'pty') return _wsWrite({ type: 'key', data: key });
  const seq = PTYSEQ[key];
  if (seq == null) return false;
  return _wsWrite({ type: 'input', data: seq }); // fire-and-forget, never focuses liveTerm
}

// ── The message box ──
// One draft per session, also over a reload; and per session the last message that failed.
const boxes = {};
// sessionStorage dies with the tab. On a phone and in the installed app a ping starts a new page, so there it is localStorage.
const draftStore = isTouch() || window.matchMedia('(display-mode: standalone)').matches ? localStorage : sessionStorage;
try { Object.entries(JSON.parse(draftStore.getItem('clanker_drafts') || '{}')).forEach(([n, d]) => { boxes[n] = { draft: d }; }); } catch (e) {}
function _box(name) { return boxes[name] || (boxes[name] = { draft: '', failed: null }); }
function _setDraft(name, text) {
  _box(name).draft = text;
  const inp = composeInput();
  if (name === liveName && inp && inp.value !== text) { inp.value = text; composeGrow(); }
  try {
    draftStore.setItem('clanker_drafts', JSON.stringify(Object.fromEntries(
      Object.entries(boxes).filter(([, b]) => b.draft).map(([n, b]) => [n, b.draft]))));
  } catch (e) {}
}
function _loadBox() {
  if (window.boxReset) window.boxReset();
  const inp = composeInput();
  if (inp) { inp.value = _box(liveName).draft; composeGrow(); }
  showVerdict();
}

// What this browser sent, per session: the newest 50, for the up arrow (keys.js).
let composeHist = {};
try { composeHist = JSON.parse(localStorage.getItem('clanker_sent') || '{}') || {}; } catch (e) {}
function _remember(name, text) {
  const mine = (composeHist[name] || []).filter(t => t !== text).concat(text).slice(-50);
  delete composeHist[name];                  // the last one used stands last; 40 sessions are kept
  composeHist = Object.fromEntries(Object.entries(composeHist).slice(-39).concat([[name, mine]]));
  try { localStorage.setItem('clanker_sent', JSON.stringify(composeHist)); } catch (e) {}
}

function composeInput() { return document.getElementById('compose-input'); }
// The box is there in Chat, and in the Terminal of a touch device; on the desktop you type into the terminal.
function updateBox() {
  const bar = document.getElementById('compose-bar'), inp = composeInput();
  if (!bar || !inp) return;
  const touch = isTouch();
  bar.classList.toggle('show', !!liveMode && liveMode !== 'pty');
  inp.placeholder = touch ? 'Message (Enter: new line)' : 'Message (Enter sends, Shift+Enter: new line)';
  inp.enterKeyHint = touch ? 'enter' : 'send';
  if (liveMode === 'reader' && !touch && !liveReadOnly) inp.focus({ preventScroll: true });
  composeGrow();
}
function composeGrow() {
  const inp = composeInput(); if (!inp) return;
  const vh = (window.visualViewport && window.visualViewport.height) || window.innerHeight || 800;
  inp.style.height = 'auto';
  inp.style.height = Math.min(inp.scrollHeight + 2, Math.max(96, Math.round(vh * 0.35))) + 'px';
}

// One verdict per message: nothing (delivered), "sending…" when it takes long, or why not, with Retry.
// While agy asks something, a message is its answer: it swallows the text and Enter takes the
// first option (agy 1.6.3: "Allow creation of this file?" was allowed so). Claude queues it.
const ASKS_FIRST = ' asks something: a message would pick an answer. Use the answer keys, or:';
function agyAsks(name) {
  const s = _sessionByKey(name);
  if (!s || s.agent !== 'agy') return false;
  return (s.state === 'waiting' && s.substate === 'decision')
    || (name === liveName && liveMode === 'reader' && !!window.readerAsks && !!window.readerAsks());
}
function showVerdict(sending) {
  const box = liveName && _box(liveName), f = box && box.failed;
  if (box && box.held && !agyAsks(liveName)) box.held = null;       // answered: the box is free again
  const held = box && box.held;
  const note = document.getElementById('compose-note'), bar = document.getElementById('compose-bar');
  if (!note) return;
  document.getElementById('compose-note-text').textContent = held ? 'agy' + ASKS_FIRST : f ? f.note : sending ? 'sending…' : (box && box.info) || '';
  document.getElementById('compose-retry').textContent = held ? 'Type anyway' : 'Retry';
  note.classList.toggle('show', !!(held || f || sending || (box && box.info)));
  note.classList.toggle('err', !!(held || f));
  if (bar) bar.classList.toggle('err', !!(held || f));
}
function messageFailed(meta, sure, why) {
  const box = _box(meta.name);
  box.failed = { meta, note: sure ? 'Not sent: ' + why + '.' : 'Not confirmed. It may have arrived: look before you send it again.' };
  if (!box.draft) _setDraft(meta.name, meta.text);
  if (meta.name !== liveName) return;
  if (window.readerSendFailed) window.readerSendFailed(meta.text);
  showVerdict();
  _safeVibrate([25, 40, 25]);
}
function onSendOk(meta) {
  if (!meta || meta.kind !== 'compose') return;
  meta.done = true;
  const box = _box(meta.name);
  if (box.failed && box.failed.meta === meta) {        // it had arrived after all
    box.failed = null;
    if (box.draft === meta.text) _setDraft(meta.name, '');
  }
  if (meta.name === liveName) showVerdict();
}
function _holdBack(how) {
  if (!agyAsks(liveName)) return false;
  _box(liveName).held = how;                 // what "Type anyway" goes on with
  showVerdict();
  return true;
}
// The server types the text and presses Enter: one frame, so one verdict.
// `now`: it does not wait until the agent has finished what it does.
function sendMessage(text, now) {
  const meta = { kind: 'compose', name: liveName, text, now };
  _box(liveName).failed = null; _box(liveName).info = '';
  if (!_wsSendTracked(now ? { type: 'message', data: text, now: true } : { type: 'message', data: text }, meta)) { messageFailed(meta, true, 'no connection'); return false; }
  showVerdict();
  setTimeout(() => { if (!meta.done && liveName === meta.name && !_box(meta.name).failed) showVerdict(true); }, 700);
  if (window.readerSent) window.readerSent(text);
  _viewSnapLive();
  _remember(liveName, text);
  if (window.commandSent) window.commandSent(text);
  return true;
}
function composeSend(anyway, now) {
  const inp = composeInput(); if (!inp || !liveName) return false;
  const text = inp.value.replace(/\n+$/, '');
  if (text && anyway !== true && _holdBack('send')) return false;
  if (window.boxReset) window.boxReset();
  _setDraft(liveName, '');
  return text ? sendMessage(text, now === true) : sendNamed('Enter');
}
function composeRetry() {
  if (!liveName) return;
  const box = _box(liveName), f = box.failed, held = box.held;
  box.held = null;
  if (held === 'send') { composeSend(true); return; }
  if (!f || (!held && _holdBack('retry'))) return;
  if (_box(liveName).draft === f.meta.text) _setDraft(liveName, '');
  sendMessage(f.meta.text, f.meta.now);
}
(function initCompose() {
  const inp = composeInput(); if (!inp) return;
  inp.addEventListener('input', () => { composeGrow(); if (liveName) _setDraft(liveName, inp.value); });
  inp.addEventListener('keydown', (e) => {
    if (window.boxKey && window.boxKey(e)) { e.preventDefault(); e.stopPropagation(); return; }
    // On a touch keyboard Enter is a new line, in whatever way it reports the key: the browser
    // puts it in, nothing here listens. 229 / isComposing: Enter that ends a composition.
    if (e.key === 'Enter') {
      if (isTouch() || e.shiftKey || e.isComposing || e.keyCode === 229) return;
      e.preventDefault(); composeSend();
    }
  });
  const on = (id, ev, fn) => { const b = document.getElementById(id); if (b) b.addEventListener(ev, fn); };
  on('compose-send', 'click', () => composeSend());
  on('compose-retry', 'click', composeRetry);
  on('terminal-end-btn', 'click', endedAction);
  // A button beside the box takes no focus: the phone's keyboard stays as it is.
  const keep = (e) => { if (e.target.closest && e.target.closest('button')) e.preventDefault(); };
  on('compose-bar', 'mousedown', keep); on('mobile-input', 'mousedown', keep); on('compose-note', 'mousedown', keep);

  // The arrows repeat while held, but never run ahead of the session (agy answers in a second).
  const HOLD_MS = 400, REPEAT_MS = 120, AHEAD = 3;
  for (const [id, go] of [['key-up', () => window.boxUp()], ['key-down', () => window.boxDown()]]) {
    let timer = null;
    const stop = () => { clearTimeout(timer); timer = null; };
    const again = () => {
      if (uplink && uplink.pending() < AHEAD) go();
      timer = setTimeout(again, REPEAT_MS);
    };
    on(id, 'pointerdown', (e) => { if (e.button) return; stop(); go(); timer = setTimeout(again, HOLD_MS); });
    ['pointerup', 'pointerleave', 'pointercancel'].forEach(ev => on(id, ev, stop));
    on(id, 'click', (e) => { if (e.detail === 0) go(); });    // from the keyboard
    on(id, 'contextmenu', e => e.preventDefault());
  }
  on('key-more', 'click', () => {
    const open = document.getElementById('mobile-input').classList.toggle('more');
    document.getElementById('key-more').setAttribute('aria-expanded', open ? 'true' : 'false');
  });
})();

// ── Todo-list visibility (display-only) ──
let todosHidden = localStorage.getItem('clanker_todos_hidden') === null
  ? isTouch() : localStorage.getItem('clanker_todos_hidden') === '1';
if (typeof window !== 'undefined') window.todosHidden = todosHidden;
function toggleTodos() {
  todosHidden = !todosHidden;
  if (typeof window !== 'undefined') window.todosHidden = todosHidden;
  localStorage.setItem('clanker_todos_hidden', todosHidden ? '1' : '0');
  _safeVibrate(15);
  if (viewLastFrame != null) { viewPending = viewLastFrame; _viewSchedule(); }
}
(() => {
  const b = document.getElementById('key-esc');
  if (!b) return;
  let t = null, held = false;
  b.addEventListener('pointerdown', () => {
    held = false; clearTimeout(t);
    t = setTimeout(() => { held = true; toggleTodos(); }, 550);
  });
  b.addEventListener('pointerup', () => { clearTimeout(t); if (!held) window.pressEscape(); held = false; });
  b.addEventListener('pointerleave', () => clearTimeout(t));
  b.addEventListener('pointercancel', () => clearTimeout(t));
  b.addEventListener('contextmenu', e => e.preventDefault());
})();

document.addEventListener('visibilitychange', () => {
  if (liveWatch) liveWatch.setHidden(document.hidden);
  if (document.hidden) return;
  if (canConnect() && liveSocketDead()) {
    if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
    reconnectDelay = 600;
    reconnectLive();
  } else if (liveMode) {
    if (viewLatch) viewLatch.clear();
    if (viewPending == null && viewLastFrame != null) viewPending = viewLastFrame;
    if (viewPending != null) _viewSchedule();
  }
  if (typeof window.onSysmonVisibilityChange === 'function') window.onSysmonVisibilityChange();
});
window.addEventListener('pageshow', () => {
  connectList();
  if (!canConnect()) return;
  if (liveWatch) liveWatch.setHidden(false);
  if (liveSocketDead()) { reconnectLive(); return; }
  if (viewLatch) viewLatch.clear();
  if (viewPending == null && viewLastFrame != null) viewPending = viewLastFrame;
  if (viewPending != null) _viewSchedule();
});

// ── Keep terminal above soft keyboard & refit xterm on visualViewport.resize ──
let _vvRefitTimer = null;
function applyTerminalViewport() {
  const vv = window.visualViewport;
  const ov = document.getElementById('terminal-overlay');
  if (!vv || !ov || !ov.classList.contains('open')) return;
  if (document.body && document.body.classList.contains('split-view-active')) return;
  ov.style.top = vv.offsetTop + 'px';
  ov.style.left = vv.offsetLeft + 'px';
  ov.style.height = vv.height + 'px';
  ov.style.width = vv.width + 'px';
  if (liveMode === 'pty' && liveFit) {
    if (_vvRefitTimer) clearTimeout(_vvRefitTimer);
    _vvRefitTimer = setTimeout(() => {
      _vvRefitTimer = null;
      try { if (liveFit) { liveFit.fit(); liveSendResize(); } } catch (e) {}
    }, 40);
  }
}
function resetTerminalViewport() {
  const ov = document.getElementById('terminal-overlay');
  if (!ov) return;
  ov.style.top = ov.style.left = ov.style.height = ov.style.width = '';
}
if (window.visualViewport) {
  window.visualViewport.addEventListener('resize', applyTerminalViewport);
  window.visualViewport.addEventListener('scroll', applyTerminalViewport);
}

// ── Global keyboard shortcuts ──
// Esc never closes the session (the X and Back do). In Chat it closes the search or the live
// panel; in Terminal it goes to the agent; beside a docked session it belongs to the page.
window.terminalEscape = function (e) {
  if (!liveName) return false;
  const at = document.activeElement;
  if (at && at !== document.body && !document.getElementById('terminal-overlay').contains(at)) return true;
  if (liveMode === 'reader') {
    if (window.isReaderSearchOpen && window.isReaderSearchOpen()) window.closeReaderSearch();
  } else if (!window.ClankerUtils.isXtermFocused()) { e.preventDefault(); sendNamed('Escape'); }
  return true;
};
document.addEventListener('keydown', (e) => {
  if ((e.ctrlKey || e.metaKey) && (e.key === 'f' || e.key === 'F')) {
    if (liveMode === 'reader' && typeof window.toggleReaderSearch === 'function') {
      e.preventDefault();
      window.toggleReaderSearch(true);
      return;
    }
  }
  // The agent's keys work in Chat also when the page has the focus and not the box.
  if (liveMode === 'reader' && !liveReadOnly && (e.ctrlKey || e.altKey || e.key === 'Escape') && !e.metaKey && window.boxKey) {
    const at = document.activeElement, wrap = document.querySelector('.reader-wrap');
    if ((!at || at === document.body || (wrap && wrap.contains(at) && !/^(INPUT|TEXTAREA)$/.test(at.tagName))) && window.boxKey(e)) { e.preventDefault(); return; }
  }
  if (e.key !== 'Escape' || e.isComposing) return;
  const U = window.ClankerUtils;
  if (U.OVERLAY_IDS.some(id => id !== 'terminal-overlay' && U.isOpen(id)) || !window.terminalEscape(e)) U.handleEscapeKey(e);
});

// ─── New Session (launch a fresh tmux instance from the WebUI) ───
function openNewSession() {
  document.getElementById('newsess-name').value = '';
  document.getElementById('newsess-newproj').value = '';
  document.getElementById('newsess-shell').checked = false;
  syncNewSessionAgent();
  document.getElementById('newsess-overlay').classList.add('open');
  _updateFab();
  setTimeout(() => document.getElementById('newsess-name').focus(), 60);
}
function closeNewSession() {
  document.getElementById('newsess-overlay').classList.remove('open');
  _updateFab();
}

async function createNewSession() {
  const go = document.getElementById('newsess-go');
  const agent = newSessionAgent();
  const name = document.getElementById('newsess-name').value.trim();
  const shell = agent === 'cc' && document.getElementById('newsess-shell').checked;
  const account = document.getElementById('newsess-account').value;
  const psel = document.getElementById('newsess-project');
  const newProject = !shell && psel.value === NEW_PROJECT;
  const project = newProject ? newProjectSlug() : psel.value;
  const host = (psel.selectedOptions && psel.selectedOptions[0] && psel.selectedOptions[0].dataset.host) || '';
  if (newProject && !project) { alert('Name the new project (letters, digits, - and _).'); return; }
  if (!shell && !project) { alert('Choose a project for the new session.'); return; }
  if (agent === 'cc' && !shell && accountsInfo && accountsInfo.enabled && !account) {
    alert('Choose an account for the new session.'); return;
  }
  go.disabled = true; go.textContent = newProject ? 'Creating project…' : agent === 'agy' ? 'Starting agy…' : 'Creating…';
  try {
    const r = await fetch('/api/session/new', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(Object.assign(agent === 'agy' ? { agent, name, project, host } : { name, shell, account, project },
        newProject ? { new_project: true } : {})),
    });
    const d = await r.json();
    if (!r.ok || d.error) {
      alert('Could not create session: ' + (d.error || r.status));
      if (d.project_created) await fillNewSessionProjects(d.project_created);
      return;
    }
    const warns = (d.message || '').split(String.fromCharCode(10)).filter(l => l.startsWith('warning:'));
    if (warns.length) alert('Session started with warnings:' + String.fromCharCode(10) + warns.join(String.fromCharCode(10)));
    closeNewSession();
    fetchStatus();
    openTerminal(d.session);
  } catch (e) { alert('create error'); }
  finally { go.disabled = false; go.textContent = 'Create & Open'; }
}

// ─── Account slots (docs/SESSION-ACCOUNTS.md) ───
let accountsInfo = null;

function slotLine(sl) {
  const ws = shownWindows(sl).map(w => w.label + ' ' + (w.state === 'old'
    ? 'not known since ' + clockTxt(w.at) : pctTxt(w.used)));
  return [sl.id || sl.slot, sl.plan || '', ...ws].filter(Boolean).join(' · ');
}
async function loadAccounts() {
  try {
    const r = await fetch('/api/accounts');
    if (r.status === 401) { window.location = '/auth/login'; return null; }
    accountsInfo = await r.json();
  } catch (e) { accountsInfo = { enabled: false, slots: [], error: 'unreachable' }; }
  return accountsInfo;
}

function currentSessionInfo() {
  return (_lastStatusSessions || []).find(x => x.session === liveName) || null;
}
function updateTerminalAccount() {
  const el = document.getElementById('terminal-account');
  const btn = document.getElementById('terminal-acct-btn');
  if (!el || !btn) return;
  const s = currentSessionInfo();
  const a = s && s.account;
  if (!accountsEnabled || !a || a.single) { setText(el, ''); btn.style.display = 'none'; return; }
  const host = a.agent === 'agy' ? s.host : undefined;      // the strip's row has every window
  setText(el, slotLine(accountRows.find(r => r.id === a.slot && (r.host || undefined) === host) || a));
  el.classList.toggle('unknown', a.slot === '?');
  btn.style.display = a.agent === 'agy' ? 'none' : '';
}

async function fillNewSessionAccounts() {
  const row = document.getElementById('newsess-account-row');
  const sel = document.getElementById('newsess-account');
  const note = document.getElementById('newsess-account-note');
  sel.innerHTML = '<option value="">— choose an account —</option>';
  note.textContent = 'loading accounts…';
  const info = await loadAccounts();
  if (newSessionAgent() === 'agy') { row.style.display = 'none'; return; }
  if (!info || !info.enabled) { row.style.display = 'none'; note.textContent = ''; return; }
  row.style.display = '';
  note.textContent = info.error ? ('accounts unavailable: ' + info.error) : '';
  (info.slots || []).forEach(sl => {
    const o = document.createElement('option');
    o.value = sl.id;
    o.textContent = slotLine(sl) + (sl.home ? ' (home login)' : '')
      + (sl.usable ? (sl.warnings && sl.warnings.length ? '  ! ' + sl.warnings.join('; ') : '') : '  — ' + sl.why);
    o.disabled = !sl.usable;
    sel.appendChild(o);
  });
  sel.value = '';
}
function syncNewSessionShell() {
  const shell = document.getElementById('newsess-shell').checked;
  document.getElementById('newsess-account').disabled = shell;
  document.getElementById('newsess-project').disabled = shell;
  document.getElementById('newsess-hint-shell').style.display = shell ? '' : 'none';
  document.getElementById('newsess-hint-cc').style.display = shell || newSessionAgent() === 'agy' ? 'none' : '';
  syncNewProject();
}
// "+ New project…" in the Project list: a name field, and what the name becomes (the CLI's slug rule).
const NEW_PROJECT = '+new';                      // never a project name: a name starts with a letter or digit
function newProjectSlug() {
  return document.getElementById('newsess-newproj').value.replace(/[^A-Za-z0-9_-]+/g, '-')
    .replace(/^-+|-+$/g, '').slice(0, 40);
}
function syncNewProject(focus) {
  const sel = document.getElementById('newsess-project');
  const on = sel.value === NEW_PROJECT && !document.getElementById('newsess-shell').checked;
  document.getElementById('newsess-newproj-row').style.display = on ? '' : 'none';
  if (!on) return;
  const opt = sel.selectedOptions && sel.selectedOptions[0];
  const host = (opt && opt.dataset.host) || '';
  document.getElementById('newsess-newproj-note').textContent = 'Creates '
    + (host ? 'the project ' + (newProjectSlug() || '…') + ' on ' + host : '~/projects/' + (newProjectSlug() || '…'))
    + ' as a git repo and starts the session in it.';
  if (focus) document.getElementById('newsess-newproj').focus();
}
function newSessionAgent() { return document.getElementById('newsess-agent').value; }
function syncNewSessionAgent() {
  const agy = newSessionAgent() === 'agy';
  if (agy) document.getElementById('newsess-shell').checked = false;
  document.getElementById('newsess-shell-row').style.display = agy ? 'none' : '';
  document.getElementById('newsess-hint-agy').style.display = agy ? '' : 'none';
  syncNewSessionShell();
  fillNewSessionProjects();
  if (agy) document.getElementById('newsess-account-row').style.display = 'none';
  else fillNewSessionAccounts();
}
let newsessProjectsSeq = 0;
async function fillNewSessionProjects(select) {
  const sel = document.getElementById('newsess-project');
  const agent = newSessionAgent();
  const seq = ++newsessProjectsSeq;
  sel.innerHTML = '<option value="">' + (agent === 'agy' ? '— reading the host… —' : '— choose a project —') + '</option>';
  try {
    const r = await fetch('/api/projects' + (agent === 'agy' ? '?agent=agy' : ''));
    if (r.status === 401) { window.location = '/auth/login'; return; }
    const d = await r.json();
    if (seq !== newsessProjectsSeq) return;
    const agyOpt = document.querySelector('#newsess-agent option[value="agy"]');
    if (agyOpt) agyOpt.hidden = !(d.agy_hosts && d.agy_hosts.length) && agent !== 'agy';
    const hosts = new Set((d.projects || []).map(p => p.host).filter(Boolean));
    sel.options[0].textContent = '— choose a project' + (agent === 'agy' && hosts.size === 1
      ? ' on ' + [...hosts][0] : '') + ' —';
    // agy creates on a host: one entry per host when there are several
    (agent === 'agy' ? (d.agy_hosts || []) : ['']).forEach((h, _i, all) => {
      const o = document.createElement('option');
      o.value = NEW_PROJECT; o.textContent = '+ New project' + (all.length > 1 ? ' on ' + h : '') + '…';
      if (h) o.dataset.host = h;
      sel.appendChild(o);
    });
    (d.projects || []).forEach(p => {
      const o = document.createElement('option');
      o.value = p.name; o.textContent = p.name + (p.host && hosts.size > 1 ? ' (on ' + p.host + ')' : '');
      if (p.host) o.dataset.host = p.host;
      sel.appendChild(o);
    });
    if (d.error) sel.options[0].textContent = '— projects unavailable: ' + d.error + ' —';
  } catch (e) { if (seq === newsessProjectsSeq) sel.options[0].textContent = '— projects unavailable —'; }
  sel.value = select || '';
  syncNewProject();
}

async function openAccountSwitch() {
  const s = currentSessionInfo();
  if (!s) return;
  document.getElementById('acct-overlay').classList.add('open');
  _updateFab();
  const cur = s.account ? s.account.slot : '?';
  document.getElementById('acct-current').textContent =
    'Session ' + s.session + ' runs on ' + cur + '. Claude exits and resumes the same conversation on the new account. Only an idle session moves.';
  const list = document.getElementById('acct-list');
  const res = document.getElementById('acct-result');
  res.textContent = '';
  list.textContent = 'loading accounts…';
  const info = await loadAccounts();
  list.textContent = '';
  if (!info || !info.enabled) { list.textContent = 'No account slots on this host.'; return; }
  if (info.error) { list.textContent = 'accounts unavailable: ' + info.error; return; }
  (info.slots || []).forEach(sl => {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'acct-choice';
    b.textContent = slotLine(sl) + (sl.id === cur ? '  (current)' : '')
      + (sl.usable ? (sl.warnings && sl.warnings.length ? '  ! ' + sl.warnings.join('; ') : '') : '  — ' + sl.why);
    b.disabled = !sl.usable || sl.id === cur;
    b.addEventListener('click', () => doAccountSwitch(s.session, sl.id));
    list.appendChild(b);
  });
}
function closeAccountSwitch() {
  document.getElementById('acct-overlay').classList.remove('open');
  _updateFab();
}

// Click/tap outside any floating modal dismisses it (ignores drags starting inside).
(() => {
  const bind = (id, fn) => {
    if (typeof ClankerUtils !== 'undefined' && ClankerUtils.bindBackdropDismiss) {
      ClankerUtils.bindBackdropDismiss(id, fn);
      return;
    }
    const el = document.getElementById(id);
    if (!el || !el.addEventListener || el.__clankerBackdropBound) return;
    el.__clankerBackdropBound = true;
    let downOnBackdrop = false;
    const onDown = (e) => { downOnBackdrop = !!(e && e.target === el); };
    el.addEventListener('pointerdown', onDown);
    el.addEventListener('mousedown', onDown);
    el.addEventListener('click', (e) => {
      if (downOnBackdrop && e && e.target === el) { downOnBackdrop = false; fn(); }
      else downOnBackdrop = false;
    });
  };
  bind('newsess-overlay', closeNewSession);
  bind('acct-overlay', closeAccountSwitch);
  bind('signout', closeSignOut);
})();

async function doAccountSwitch(session, slot, force) {
  if (!force && !confirm('Move ' + session + ' to account ' + slot + '?')) return;
  const res = document.getElementById('acct-result');
  const buttons = document.querySelectorAll('#acct-list button');
  buttons.forEach(b => { b.dataset.was = b.disabled ? '1' : ''; b.disabled = true; });
  res.textContent = 'switching… (Claude exits, the conversation is copied, Claude resumes)';
  let ok = false;
  try {
    const r = await fetch('/api/session/switch', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session, account: slot, force: !!force }),
    });
    const d = await r.json();
    ok = !!d.ok;
    if (!d.ok && !force && (d.message || d.error || '').indexOf('unsent text') >= 0) {
      buttons.forEach(b => { b.disabled = b.dataset.was === '1'; });
      if (confirm((d.message || d.error) + String.fromCharCode(10, 10) + 'Switch anyway and clear that text?')) {
        return doAccountSwitch(session, slot, true);
      }
    }
    res.textContent = (d.ok ? 'Done. ' : 'Not switched. ') + (d.message || d.error || ('HTTP ' + r.status));
    res.classList.toggle('bad', !d.ok);
    fetchStatus();
  } catch (e) {
    res.textContent = 'switch request failed: ' + e;
    res.classList.add('bad');
  } finally {
    buttons.forEach(b => { b.disabled = ok || b.dataset.was === '1'; });
  }
}

// ─── The analytics ───
// Two scripts of their own, the data and app.js. They come after the list, and only to a page that shows them.
let analyticsAsked = false;
function loadAnalytics() {
  const el = document.getElementById('analytics-section');
  if (analyticsAsked || liveViewTab === 'live' || liveViewTab === 'ntfy' || !el || !el.dataset.src) return;
  analyticsAsked = true;
  const [data, app] = el.dataset.src.split(' ');
  const go = () => ClankerUtils.ensureScript(data).then(() => ClankerUtils.ensureScript(app))
    .catch(() => { analyticsAsked = false; setTimeout(loadAnalytics, 5000); });
  if (window.requestIdleCallback) requestIdleCallback(go, { timeout: 1000 }); else setTimeout(go, 200);
}

// ─── ntfy Setup & Diagnostics Tab (#ntfy) ───
let _ntfySetupData = null, _ntfySetupAsked = false, _ntfySetupLoading = false;
let _ntfyPlat = 'android';
let _ntfyCopyValues = {};
let _ntfyToastTimer = null;
let _ntfyToastState = null;

function _isIosWebTab() {
  if (typeof navigator === 'undefined') return false;
  const ua = String(navigator.userAgent || '');
  const isIos = /\b(iPad|iPhone|iPod)\b/i.test(ua)
    || (navigator.platform === 'MacIntel' && (navigator.maxTouchPoints || 0) > 1);
  if (!isIos) return false;
  const standalone = (typeof window !== 'undefined' && window.matchMedia && window.matchMedia('(display-mode: standalone)').matches)
    || navigator.standalone === true;
  return !standalone && !('Notification' in window && 'PushManager' in window);
}

function ntfyBrowserPushState() {
  if (_isIosWebTab()) {
    return { btn: 'iOS: Add to Home Screen first', badge: 'iOS: Add to Home Screen first', cls: 'warn', active: false, disabled: true };
  }
  if (typeof window === 'undefined' || !('Notification' in window)) {
    return { btn: 'Enable Browser / PWA Push', badge: 'Browser push unsupported', cls: 'dim', active: false, disabled: true };
  }
  if (Notification.permission === 'denied') {
    return { btn: 'Blocked in browser settings', badge: 'Blocked in browser settings', cls: 'bad', active: false, disabled: true };
  }
  if (_webPushPending) {
    return { btn: 'Enrolling Web Push…', badge: 'Enrolling Web Push…', cls: 'warn', active: false, disabled: true };
  }
  if (Notification.permission === 'granted' && browserNotifsEnabled()) {
    return { btn: 'Active on this browser', badge: 'Active on this browser', cls: 'good', active: true, disabled: false };
  }
  return { btn: 'Enable Browser / PWA Push', badge: 'Enable Web Push', cls: 'idle', active: false, disabled: false };
}

function _ntfyAppDeepLink(pubUrl, topic) {
  const srv = String(pubUrl || '').trim().replace(/\/+$/, '');
  const top = String(topic || '').trim();
  if (!srv || !top || srv.charAt(0) === '<' || top.charAt(0) === '<') return '';
  const m = /^(https?):\/\/([A-Za-z0-9.-]+(?::\d+)?(?:\/[A-Za-z0-9._~/-]*)?)$/.exec(srv);
  if (!m) return '';
  const isHttp = m[1].toLowerCase() === 'http';
  return 'ntfy://' + m[2].replace(/\/+$/, '') + '/' + encodeURIComponent(top) + (isHttp ? '?secure=false' : '');
}

function updateNtfyPushBtn() {
  const st = ntfyBrowserPushState();
  const btn = document.getElementById('ntfy-webpush-btn');
  if (btn) {
    btn.textContent = st.btn;
    btn.disabled = st.disabled;
    btn.classList.toggle('active', st.active);
    btn.classList.toggle('primary', !st.active && !st.disabled);
    btn.setAttribute('aria-pressed', st.active ? 'true' : 'false');
  }
  const badge = document.getElementById('ntfy-push-state');
  if (badge) {
    badge.textContent = st.badge;
    badge.className = 'ntfy-state-pill ' + st.cls;
  }
}

function _showNtfyToast(msg, kind) {
  if (_ntfyToastTimer) { clearTimeout(_ntfyToastTimer); _ntfyToastTimer = null; }
  if (msg) {
    const stayMs = (kind === 'warn' || kind === 'bad') ? 12000 : 6000;
    _ntfyToastState = { msg: String(msg), kind: kind || 'info', until: Date.now() + stayMs };
    _ntfyToastTimer = setTimeout(() => {
      _ntfyToastState = null;
      const cur = document.getElementById('ntfy-toast');
      if (cur) cur.classList.remove('show');
    }, stayMs);
  } else {
    _ntfyToastState = null;
  }
  const el = document.getElementById('ntfy-toast');
  if (!el) return;
  el.textContent = msg || '';
  el.className = 'ntfy-toast' + (msg ? ' show ' + (kind || 'info') : '');
}

function ntfyToggleWebPush() {
  const st = ntfyBrowserPushState();
  if (st.disabled) {
    _showNtfyToast(st.badge, st.cls === 'bad' ? 'bad' : 'warn');
    return Promise.resolve(false);
  }
  const wasActive = st.active;
  const p = Promise.resolve(toggleBrowserNotifications());
  updateNtfyPushBtn();
  if (wasActive) {
    _showNtfyToast('Browser notifications muted on this device.', 'info');
    return p;
  }
  return p.then(ok => {
    updateNtfyPushBtn();
    if (ok) {
      _showNtfyToast('Web Push active on this browser for sessions & ops \u2713', 'good');
      refreshNtfySetup(false);
    } else if ('Notification' in window && Notification.permission === 'granted' && browserNotifsEnabled()) {
      _showNtfyToast('In-tab alerts enabled (VAPID Web Push unavailable; ops pings require ntfy app or VAPID).', 'warn');
    }
    return !!ok;
  });
}

function _ntfyLastPingTxt(ts) {
  if (typeof ts !== 'number' || !(ts > 0)) return 'Never';
  const sec = Math.max(0, Math.floor(Date.now() / 1000 - clockSkew - ts));
  return sec < 5 ? 'just now' : (agoShort(sec) + ' ago');
}

function _buildNtfyRunbook(d) {
  const configured = !!(d && d.configured);
  const srvInt = (configured && d.server_internal) ? d.server_internal : 'http://127.0.0.1:2586';
  const srvPub = (configured && d.server_public) ? d.server_public : '<https://ntfy.example.com>';
  const sessTop = (d && d.sessions_topic) ? d.sessions_topic : '<sessions_topic>';
  const opsTop = (d && d.ops_topic) ? d.ops_topic : '<ops_topic>';
  const muteCc = (d && d.mute_cc) ? d.mute_cc : 'fanned out';

  const step1 = [
    'base-url: "' + srvPub + '"',
    'listen-http: "127.0.0.1:2586"',
    'enable-metrics: true',
    'metrics-listen-http: "127.0.0.1:2587"',
    'manager-interval: "15s"',
    'auth-file: "/var/lib/ntfy/user.db"',
    'auth-default-access: "deny-all"',
    'auth-access-cache: true',
    'enable-login: true',
    'behind-proxy: true',
    'proxy-forwarded-header: "CF-Connecting-IP"',
    'visitor-request-limit-exempt-hosts: "127.0.0.1"',
    'web-push-public-key: "<from: ntfy webpush keys>"',
    'web-push-private-key: "<from: ntfy webpush keys>"',
    'web-push-file: "/var/lib/ntfy/webpush.db"',
    'web-push-email-address: "ops@example.com"',
    '# Generate VAPID keys & grant topic access:',
    "# ntfy webpush keys && ntfy access <user> '*' rw",
  ].join('\n');

  const step2 = [
    '[Service]',
    'Environment=CLANKER_NTFY_SERVER=' + srvInt,
    'Environment=CLANKER_NTFY_PUBLIC_URL=' + srvPub,
    'Environment=CLANKER_NTFY_METRICS_URL=http://127.0.0.1:2587/metrics',
    'Environment=CLANKER_NTFY_TOPIC=' + sessTop,
    'Environment=CLANKER_NTFY_OPS_TOPIC=' + opsTop,
    'Environment=CLANKER_NTFY_TOKEN_CMD=/etc/clanker/ntfy-token',
    'Environment="CLANKER_NTFY_MUTE=' + muteCc + '"',
    '# Apply changes:',
    '# systemctl daemon-reload && systemctl restart clanker-dashboard',
  ].join('\n');

  const step3 = [
    'clanker doctor --compat',
    'clanker alert check',
    'python3 lib/pingledger.py',
    'curl -s ' + srvInt + '/v1/health',
  ].join('\n');

  return { step1, step2, step3, srvInt, srvPub, sessTop, opsTop };
}

function renderNtfySetup(d) {
  const root = document.getElementById('ntfy-section');
  if (!root) return;
  _ntfySetupData = d || null;

  const openSteps = {};
  if (root.querySelectorAll) {
    root.querySelectorAll('details.ntfy-step[data-step]').forEach(det => {
      openSteps[det.dataset.step] = !!det.open;
    });
  }
  const stepOpenAttr = (k) => ((k in openSteps ? openSteps[k] : true) ? ' open' : '');

  const srvState = !d ? { txt: 'Checking…', cls: 'dim' }
    : !d.configured ? { txt: 'Not configured', cls: 'warn' }
    : d.ntfy_healthy ? { txt: 'Healthy', cls: 'good' }
    : { txt: 'Unreachable', cls: 'bad' };
  const tokState = !d ? { txt: '—', cls: 'dim' }
    : d.token_configured ? { txt: 'Configured', cls: 'good' } : { txt: 'None', cls: 'dim' };
  const splitState = !d ? { txt: '—', cls: 'dim' }
    : d.ops_split ? { txt: 'Active', cls: 'good' } : { txt: 'Single topic', cls: 'dim' };
  const vapidState = !d ? { txt: '—', cls: 'dim' }
    : d.webpush_enabled ? { txt: 'Ready', cls: 'good' } : { txt: 'Off', cls: 'dim' };
  const dueN = (d && d.ledger && typeof d.ledger.due_count === 'number') ? d.ledger.due_count : 0;
  const queueState = !d ? { txt: '—', cls: 'dim' }
    : { txt: dueN + ' due', cls: dueN > 0 ? 'warn' : 'good' };
  const lastTxt = !d ? '—' : _ntfyLastPingTxt(d.ledger && d.ledger.last_sent_at);

  const pubUrl = (d && d.server_public) ? d.server_public : '';
  const sessTopic = (d && d.sessions_topic) ? d.sessions_topic : '';
  const opsTopic = (d && d.ops_topic) ? d.ops_topic : '';
  const baseUrl = (d && d.base_url) ? d.base_url
    : ((typeof location !== 'undefined' && location.origin) ? location.origin : '<base_url>');

  const rb = _buildNtfyRunbook(d);
  _ntfyCopyValues = {
    server_public: pubUrl,
    sessions_topic: sessTopic,
    ops_topic: opsTopic,
    step1: rb.step1,
    step2: rb.step2,
    step3: rb.step3,
  };

  const dispPub = pubUrl || '<server_public>';
  const dispSess = sessTopic || '<sessions_topic>';
  const dispOps = opsTopic || '<ops_topic>';
  const pillOpsTxt = opsTopic ? (d && d.ops_split ? opsTopic : opsTopic + ' (shared)') : 'Not configured';
  const sessAppUrl = _ntfyAppDeepLink(pubUrl, sessTopic);
  const opsAppUrl = _ntfyAppDeepLink(pubUrl, opsTopic);
  const subWarn = (d && d.subscriber_warning) ? String(d.subscriber_warning) : '';
  const opsNeedsSub = !!(subWarn && d && d.ops_split && opsTopic && subWarn.indexOf(opsTopic) !== -1);
  const pushSt = ntfyBrowserPushState();

  const chip = (lbl, st) => '<div class="ntfy-chip ' + st.cls + '"><span class="k">' + escapeHtml(lbl)
    + '</span><span class="v">' + escapeHtml(st.txt) + '</span></div>';
  const copyPill = (lbl, valTxt, key, hasVal, appUrl, warnBorder) => '<div class="ntfy-copy-pill'
    + (hasVal ? '' : ' empty') + (warnBorder ? ' warn' : '') + '">'
    + '<div class="ntfy-copy-meta"><span class="ntfy-copy-lbl">' + escapeHtml(lbl) + '</span>'
    + '<code class="ntfy-copy-val" title="' + escapeHtml(valTxt) + '">' + escapeHtml(valTxt) + '</code></div>'
    + '<div class="ntfy-pill-btns">'
    + (appUrl ? '<a class="ntfy-copy-btn ntfy-app-btn" href="' + escapeHtml(appUrl)
        + '" title="Subscribe to ' + escapeHtml(valTxt) + ' on ' + escapeHtml(pubUrl)
        + ' in the native ntfy app">Open App</a>' : '')
    + '<button type="button" class="ntfy-copy-btn" data-ntfy-copy="' + key + '" onclick="copyNtfyText(\'' + key + '\', this)"'
    + (hasVal ? '' : ' disabled') + '>Copy</button></div></div>';

  const subWarnHtml = subWarn
    ? '<div class="ntfy-sub-warn" id="ntfy-sub-warn" role="alert">'
      + '<span class="ntfy-sub-warn-txt">' + escapeHtml(subWarn) + '</span>'
      + (opsAppUrl ? '<a class="ntfy-copy-btn ntfy-app-btn" href="' + escapeHtml(opsAppUrl) + '">Subscribe Ops in App</a>' : '')
      + '</div>'
    : '';

  const platBtn = (id, label) => '<button type="button" role="tab" class="ntfy-plat-btn'
    + (_ntfyPlat === id ? ' active' : '') + '" data-ntfy-plat="' + id
    + '" aria-selected="' + (_ntfyPlat === id ? 'true' : 'false')
    + '" onclick="setNtfyPlatform(\'' + id + '\')">' + escapeHtml(label) + '</button>';

  root.innerHTML =
    '<div class="grid ntfy-grid" style="grid-template-columns:1fr; margin-top:2px;">'
    + '<div class="panel ntfy-panel" data-label="NTFY">'
    + '<div class="panel-head">'
    + '<h2>ntfy Setup <span class="sub">2-topic delivery, 1-tap Web Push &amp; runbook</span></h2>'
    + '<span class="ntfy-state-pill ' + pushSt.cls + '" id="ntfy-push-state">' + escapeHtml(pushSt.badge) + '</span>'
    + '</div>'

    // Section 1 — Live Status & 1-Tap Actions
    + '<div class="ntfy-sec" id="ntfy-sec-status">'
    + '<h3 class="ntfy-sec-title">1. Live Status &amp; 1-Tap Actions</h3>'
    + '<div class="ntfy-chips" id="ntfy-chips">'
    + chip('Server', srvState)
    + chip('Auth Token', tokState)
    + chip('2-Topic Split', splitState)
    + chip('VAPID Web Push', vapidState)
    + chip('Queue', queueState)
    + chip('Last Ping', { txt: lastTxt, cls: lastTxt === 'Never' || lastTxt === '—' ? 'dim' : 'good' })
    + '</div>'
    + subWarnHtml
    + '<div class="ntfy-copy-grid">'
    + copyPill('Public Server URL', pubUrl || 'Not configured', 'server_public', !!pubUrl, '', false)
    + copyPill('Sessions Topic', sessTopic || 'Not configured', 'sessions_topic', !!sessTopic, sessAppUrl, false)
    + copyPill('Ops Topic', pillOpsTxt, 'ops_topic', !!opsTopic, opsAppUrl, opsNeedsSub)
    + '</div>'
    + '<div class="ntfy-actions">'
    + '<button type="button" class="hdr-action-btn' + (pushSt.active ? ' active' : (!pushSt.disabled ? ' primary' : ''))
    + '" id="ntfy-webpush-btn" onclick="ntfyToggleWebPush()"' + (pushSt.disabled ? ' disabled' : '')
    + ' aria-pressed="' + (pushSt.active ? 'true' : 'false') + '">' + escapeHtml(pushSt.btn) + '</button>'
    + '<button type="button" class="hdr-action-btn" id="ntfy-test-sessions" onclick="sendNtfyTest(\'sessions\')">Test Sessions Ping</button>'
    + '<button type="button" class="hdr-action-btn" id="ntfy-test-ops" onclick="sendNtfyTest(\'ops\')">Test Ops Ping</button>'
    + '<button type="button" class="hdr-action-btn" id="ntfy-refresh-btn" onclick="refreshNtfySetup(true)">Refresh Status</button>'
    + '</div>'
    + '<div class="ntfy-toast'
    + ((_ntfyToastState && _ntfyToastState.until > Date.now()) ? (' show ' + escapeHtml(_ntfyToastState.kind)) : '')
    + '" id="ntfy-toast" role="status" aria-live="polite">'
    + ((_ntfyToastState && _ntfyToastState.until > Date.now()) ? escapeHtml(_ntfyToastState.msg) : '')
    + '</div>'
    + '</div>'

    // Section 2 — Succinct Device Setup
    + '<div class="ntfy-sec" id="ntfy-sec-devices">'
    + '<div class="ntfy-sec-bar">'
    + '<h3 class="ntfy-sec-title">2. Device Setup</h3>'
    + '<div class="ntfy-plat-tabs" role="tablist" aria-label="Device platform">'
    + platBtn('android', 'Android')
    + platBtn('ios', 'iOS / iPad')
    + platBtn('desktop', 'Desktop')
    + '</div></div>'
    + '<div class="ntfy-plat-panel' + (_ntfyPlat === 'android' ? ' active' : '') + '" data-ntfy-plat-panel="android">'
    + '<ol class="ntfy-steps-list">'
    + '<li>In the <code>ntfy</code> app &rarr; <em>Settings &rarr; Manage users</em>, add <code>' + escapeHtml(dispPub) + '</code>.</li>'
    + '<li>Tap <em>Open App</em> above on <em>both</em> <code>' + escapeHtml(dispSess) + '</code> &amp; <code>' + escapeHtml(dispOps)
    + '</code> (if adding manually with <code>+</code>, check <em>Use another server</em> &rarr; <code>' + escapeHtml(dispPub)
    + '</code> so it does not subscribe to public <code>ntfy.sh</code>), with <em>Instant delivery ON</em>.</li>'
    + '<li>Set Android App Battery &rarr; <em>Unrestricted</em> (uncapped direct stream, bypasses <code>ntfy.sh</code>).</li>'
    + '</ol></div>'
    + '<div class="ntfy-plat-panel' + (_ntfyPlat === 'ios' ? ' active' : '') + '" data-ntfy-plat-panel="ios">'
    + '<ol class="ntfy-steps-list">'
    + '<li>In Safari, open <code>' + escapeHtml(baseUrl) + '</code> &rarr; <em>Share &rarr; Add to Home Screen</em>.</li>'
    + '<li>Open the Home Screen app &rarr; tap <em>Enable Browser / PWA Push</em> above (enrolls both <code>' + escapeHtml(dispSess)
    + '</code> &amp; <code>' + escapeHtml(dispOps) + '</code> automatically, uncapped VAPID push).</li>'
    + '<li>If using native iOS <code>ntfy</code> instead, tap <em>Open App</em> above on both topics (or select <em>Use another server</em> &rarr; <code>'
    + escapeHtml(dispPub) + '</code>; <code>: update</code> sends <code>Firebase: no</code> to save APNs wakes).</li>'
    + '</ol></div>'
    + '<div class="ntfy-plat-panel' + (_ntfyPlat === 'desktop' ? ' active' : '') + '" data-ntfy-plat-panel="desktop">'
    + '<ol class="ntfy-steps-list">'
    + '<li>Click <em>Enable Browser / PWA Push</em> above in Chrome, Edge, Firefox, or Safari.</li>'
    + '<li>Tapping any notification focuses/reuses a single Clanker tab (<code>onetab.js</code>).</li>'
    + '</ol></div>'
    + '</div>'

    // Section 3 — Deploy & Config Runbook
    + '<div class="ntfy-sec" id="ntfy-sec-runbook">'
    + '<h3 class="ntfy-sec-title">3. Deploy &amp; Config Runbook</h3>'
    + '<div class="ntfy-runbook-grid">'
    + '<details class="ntfy-step" data-step="1"' + stepOpenAttr('1') + '>'
    + '<summary><span>1. Self-Hosted ntfy (<code>/etc/ntfy/server.yml</code> + VAPID)</span></summary>'
    + '<div class="ntfy-code-wrap"><button type="button" class="ntfy-copy-btn code" data-ntfy-copy="step1" onclick="copyNtfyText(\'step1\', this)">Copy</button>'
    + '<pre class="ntfy-pre"><code>' + escapeHtml(rb.step1) + '</code></pre></div></details>'
    + '<details class="ntfy-step" data-step="2"' + stepOpenAttr('2') + '>'
    + '<summary><span>2. Clanker Service Env (<code>clanker-dashboard.service.d/ntfy.conf</code>)</span></summary>'
    + '<div class="ntfy-code-wrap"><button type="button" class="ntfy-copy-btn code" data-ntfy-copy="step2" onclick="copyNtfyText(\'step2\', this)">Copy</button>'
    + '<pre class="ntfy-pre"><code>' + escapeHtml(rb.step2) + '</code></pre></div></details>'
    + '<details class="ntfy-step" data-step="3"' + stepOpenAttr('3') + '>'
    + '<summary><span>3. Validate &amp; Diagnose Changes</span></summary>'
    + '<div class="ntfy-code-wrap"><button type="button" class="ntfy-copy-btn code" data-ntfy-copy="step3" onclick="copyNtfyText(\'step3\', this)">Copy</button>'
    + '<pre class="ntfy-pre"><code>' + escapeHtml(rb.step3) + '</code></pre></div></details>'
    + '</div></div>'

    + '</div></div>';
}

function setNtfyPlatform(plat) {
  if (plat !== 'android' && plat !== 'ios' && plat !== 'desktop') return;
  _ntfyPlat = plat;
  document.querySelectorAll('.ntfy-plat-btn[data-ntfy-plat]').forEach(b => {
    const on = b.dataset.ntfyPlat === plat;
    b.classList.toggle('active', on);
    if (b.setAttribute) b.setAttribute('aria-selected', on ? 'true' : 'false');
  });
  document.querySelectorAll('.ntfy-plat-panel[data-ntfy-plat-panel]').forEach(p => {
    p.classList.toggle('active', p.dataset.ntfyPlatPanel === plat);
  });
}

async function copyNtfyText(key, btn) {
  const val = _ntfyCopyValues[key];
  if (!val) return false;
  let copied = false;
  try {
    if (typeof navigator !== 'undefined' && navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(val);
      copied = true;
    }
  } catch (e) {}
  if (!copied && typeof document !== 'undefined' && document.createElement) {
    try {
      const ta = document.createElement('textarea');
      ta.value = val;
      ta.setAttribute('readonly', '');
      ta.style.cssText = 'position:fixed;top:0;left:0;width:1px;height:1px;opacity:0;';
      document.body.appendChild(ta);
      ta.select();
      copied = !!(document.execCommand && document.execCommand('copy'));
      ta.remove();
    } catch (e) {}
  }
  if (btn) {
    btn.textContent = 'Copied \u2713';
    if (btn.classList) btn.classList.add('copied');
    setTimeout(() => {
      if (btn) {
        btn.textContent = 'Copy';
        if (btn.classList) btn.classList.remove('copied');
      }
    }, 1600);
  }
  return copied;
}

async function refreshNtfySetup(manual) {
  if (_ntfySetupLoading) return _ntfySetupData;
  _ntfySetupLoading = true;
  _ntfySetupAsked = true;
  const rbtn = document.getElementById('ntfy-refresh-btn');
  if (rbtn && manual) { rbtn.disabled = true; rbtn.textContent = 'Refreshing…'; }
  try {
    const r = await fetch('/api/ntfy/setup');
    if (r.status === 401) { window.location = '/auth/login'; return null; }
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const d = await r.json();
    renderNtfySetup(d);
    if (manual) _showNtfyToast('Status refreshed \u2713', 'good');
    return d;
  } catch (e) {
    if (!_ntfySetupData) renderNtfySetup({ configured: false, ledger: { due_count: 0, last_sent_at: null } });
    if (manual) _showNtfyToast('Failed to load setup status: ' + (e.message || e), 'bad');
    return null;
  } finally {
    _ntfySetupLoading = false;
    const b2 = document.getElementById('ntfy-refresh-btn');
    if (b2) { b2.disabled = false; b2.textContent = 'Refresh Status'; }
  }
}

async function sendNtfyTest(kind) {
  const k = kind === 'ops' ? 'ops' : 'sessions';
  const btn = document.getElementById(k === 'ops' ? 'ntfy-test-ops' : 'ntfy-test-sessions');
  const orig = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = 'Sending…'; }
  try {
    const r = await fetch('/api/ntfy/test', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ kind: k }),
    });
    if (r.status === 401) { window.location = '/auth/login'; return null; }
    const d = await r.json();
    if (r.ok && d && d.ok) {
      if (d.warning) {
        _showNtfyToast('Published to ' + (d.topic || k) + ', but not received yet: ' + d.warning, 'warn');
      } else {
        const subs = typeof d.stream_subscribers === 'number'
          ? ' (' + d.stream_subscribers + ' live stream' + (d.stream_subscribers === 1 ? '' : 's') + ')'
          : '';
        _showNtfyToast('Test ' + k + ' ping delivered to ' + (d.topic || k) + subs + ' \u2713', 'good');
      }
      refreshNtfySetup(false);
    } else {
      _showNtfyToast('Test ' + k + ' ping failed: ' + ((d && d.error) || ('HTTP ' + r.status)), 'bad');
    }
    return d;
  } catch (e) {
    _showNtfyToast('Test ' + k + ' ping error: ' + (e.message || e), 'bad');
    return null;
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = orig || (k === 'ops' ? 'Test Ops Ping' : 'Test Sessions Ping'); }
  }
}

function initNtfySetup() {
  const root = document.getElementById('ntfy-section');
  if (!root) return;
  renderNtfySetup(_ntfySetupData);
  applyViewTab();
}

function ensureNtfySetup() {
  const root = document.getElementById('ntfy-section');
  if (!root) return;
  if (!root.innerHTML) renderNtfySetup(_ntfySetupData);
  if (!_ntfySetupAsked && (liveViewTab === 'ntfy' || liveViewTab === 'all')) {
    refreshNtfySetup(false);
  }
}

// ─── Start ───
initNtfySetup();
updateNotifBtn();
_bindServiceWorkerMessages();
if (browserNotifsEnabled() && 'Notification' in window && Notification.permission === 'granted') {
  _ensureWebPush();
}
connectList();
if (!_lastStatusSessions) fetchStatus();          // the page came without its list
scheduleStatus();
loadAnalytics();
Promise.resolve().then(() => {                    // when keys.js has run too
  ntfyFromUrl();
  openFromUrl();
  signOutFromUrl();
  if (earlyTap && earlyTap.isConnected) earlyTap.click();
  earlyTap = null;
});
