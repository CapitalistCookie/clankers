// live.js — Live Sessions fleet, the open session (Chat and Terminal, its message box),
// Desktop Split View, account slots & New Session modal.
// Companion modules (loaded before live.js via <script defer>):
//   utils.js, livewatch.js, reader.js, sysmon.js, tiled.js, orch.js
// Keeps top-level bindings + graceful fallbacks so Node VM tests loading only
// livewatch.js + live.js run cleanly without a full browser DOM.

let liveWs = null, liveSession = null;
let statusInterval = null, waitingSessions = [];
let _lastStatusText = null, _lastStatusChangeAt = 0, _lastStatusSessions = null;   // A5: change-detect + cadence state

// ── Pure fallbacks when ClankerUtils isn't loaded (e.g. minimal Node VM harness) ──
function _escapeHtml(s) {
  if (typeof ClankerUtils !== 'undefined' && ClankerUtils.escapeHtml) return ClankerUtils.escapeHtml(s);
  if (s == null) return '';
  return String(s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}
function _escapeJs(s) {
  if (typeof ClankerUtils !== 'undefined' && ClankerUtils.escapeJsSingle) return ClankerUtils.escapeJsSingle(s);
  if (s == null) return '';
  return String(s)
    .replace(/\\/g, '\\\\').replace(/'/g, '\\x27').replace(/"/g, '&quot;')
    .replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/&/g, '&amp;')
    .replace(/\r/g, '\\r').replace(/\n/g, '\\n');
}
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
  if (typeof ClankerUtils !== 'undefined' && ClankerUtils.XTERM_THEME) return ClankerUtils.XTERM_THEME;
  return { background: '#0C0A09', foreground: '#FAFAF9', cursor: '#C2410C' };
}
function _filterPtyHover(data, state) {
  if (typeof ClankerUtils !== 'undefined' && ClankerUtils.filterPtyHover) {
    return ClankerUtils.filterPtyHover(data, state);
  }
  return data;
}
function _renderAnsiList(ansiText) {
  if (typeof ClankerUtils !== 'undefined' && ClankerUtils.renderAnsiToLineList) {
    return ClankerUtils.renderAnsiToLineList(ansiText, todosHidden, !!window.directOn && window.directOn());
  }
  return String(ansiText || '').split('\n').map(l => ({ cls: 'tline', inner: _escapeHtml(l) || '&nbsp;' }));
}

// ─── Browser Notifications (explicit user toggle only — never prompted on load!) ───
function browserNotifsEnabled() {
  return localStorage.getItem('clanker_browser_notifs') === '1';
}
function updateNotifBtn() {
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
  if (!('Notification' in window)) return;
  if (Notification.permission === 'granted') {
    const next = !browserNotifsEnabled();
    localStorage.setItem('clanker_browser_notifs', next ? '1' : '0');
    updateNotifBtn();
    return;
  }
  if (Notification.permission === 'default') {
    Promise.resolve(Notification.requestPermission()).then(perm => {
      localStorage.setItem('clanker_browser_notifs', perm === 'granted' ? '1' : '0');
      updateNotifBtn();
    }).catch(() => {});
  } else {
    updateNotifBtn();
  }
}

// ─── Live-First Layout, Quick-Jump Tabs, Search, Filter Pills & Grouping ───
let livePanelEl = null;
let liveViewTab = localStorage.getItem('clanker_view_tab') || 'all';   // 'all' | 'live' | 'analytics'
let liveFilter = 'all';                                                // 'all' | 'waiting' | 'working' | 'done' | 'cc' | 'agy'
let liveSearch = '';
let liveGroup = localStorage.getItem('clanker_live_group') || 'flat';  // 'flat' | 'project' | 'host'

function setViewTab(tab) {
  liveViewTab = (tab === 'live' || tab === 'analytics') ? tab : 'all';
  try { localStorage.setItem('clanker_view_tab', liveViewTab); } catch (e) {}
  applyViewTab();
}
function applyViewTab() {
  const liveSlot = document.getElementById('live-slot');
  const analytics = document.getElementById('analytics-section');
  if (liveSlot) liveSlot.style.display = liveViewTab === 'analytics' ? 'none' : '';
  if (analytics) analytics.style.display = liveViewTab === 'live' ? 'none' : '';
  document.querySelectorAll('.view-tab-btn[data-view-tab]').forEach(b => {
    b.classList.toggle('active', b.dataset.viewTab === liveViewTab);
  });
}

function setLiveFilter(f) {
  liveFilter = f || 'all';
  updateLiveFilterUI();
  if (_lastStatusSessions) renderLiveSessions(_lastStatusSessions);
}
function setLiveSearch(q) {
  liveSearch = q == null ? '' : String(q);
  const clr = document.getElementById('live-search-clear');
  if (clr) clr.style.display = liveSearch ? '' : 'none';
  if (_lastStatusSessions) renderLiveSessions(_lastStatusSessions);
}
function clearLiveSearch() {
  liveSearch = '';
  const inp = document.getElementById('live-search');
  if (inp) { inp.value = ''; inp.focus(); }
  const clr = document.getElementById('live-search-clear');
  if (clr) clr.style.display = 'none';
  if (_lastStatusSessions) renderLiveSessions(_lastStatusSessions);
}
function setLiveGroup(g) {
  liveGroup = (g === 'project' || g === 'host') ? g : 'flat';
  try { localStorage.setItem('clanker_live_group', liveGroup); } catch (e) {}
  updateLiveGroupUI();
  if (_lastStatusSessions) renderLiveSessions(_lastStatusSessions);
}

function updateLiveFilterUI() {
  document.querySelectorAll('.live-pill[data-live-filter]').forEach(b => {
    b.classList.toggle('active', b.dataset.liveFilter === liveFilter);
  });
}
function updateLiveGroupUI() {
  document.querySelectorAll('.live-grp-btn[data-live-group]').forEach(b => {
    b.classList.toggle('active', b.dataset.liveGroup === liveGroup);
  });
}

(function injectLivePanel() {
  // Dock #notif-badge cleanly inside the header slot (never overlaps .header-meta or + New Session)
  const notifSlot = document.getElementById('header-notif-slot');
  const notifBadge = document.getElementById('notif-badge');
  if (notifSlot && notifBadge && notifBadge.parentNode !== notifSlot) {
    notifSlot.appendChild(notifBadge);
  }

  // Quick-jump bar (Live Fleet / Analytics / All)
  const navSlot = document.getElementById('live-nav-slot');
  if (navSlot) {
    navSlot.innerHTML = `
      <div class="view-tabs" role="tablist" aria-label="Dashboard view">
        <button type="button" class="view-tab-btn" data-view-tab="all" onclick="setViewTab('all')">All</button>
        <button type="button" class="view-tab-btn" data-view-tab="live" onclick="setViewTab('live')">Live Fleet <span class="tab-count" id="tab-live-count"></span></button>
        <button type="button" class="view-tab-btn" data-view-tab="analytics" onclick="setViewTab('analytics')">Analytics</button>
      </div>
    `;
  }

  // Live-first placement: mount inside #live-slot (above analytics on desktop & mobile),
  // falling back to before the first .grid-3 for legacy templates.
  const liveSlot = document.getElementById('live-slot');
  const fallbackGrid3 = document.querySelectorAll('.grid-3')[0];
  if (!liveSlot && !fallbackGrid3) return;

  const livePanel = document.createElement('div');
  livePanel.className = 'grid live-panel';
  livePanel.style.cssText = 'grid-template-columns:1fr; margin-bottom:16px;';
  livePanel.innerHTML = `
    <div class="panel" data-label="LIVE">
      <div class="panel-head">
        <h2>Live Sessions <span class="sub" id="live-count"></span></h2>
        <div class="panel-actions">
          <button type="button" class="hdr-action-btn primary" onclick="openNewSession()">+ New Session</button>
          <button type="button" class="hdr-action-btn" onclick="openTiledView()">Tiled View</button>
          <button type="button" class="hdr-action-btn" onclick="openOrch()">Orchestration</button>
          <button type="button" class="hdr-action-btn icon-btn" id="notif-perm-btn" onclick="toggleBrowserNotifications()" title="Browser notifications"></button>
        </div>
      </div>
      <div id="account-usage"></div>
      <div class="live-toolbar" id="live-toolbar">
        <div class="live-search-wrap">
          <input type="search" id="live-search" class="live-search" placeholder="Filter sessions…" autocomplete="off" autocapitalize="off" spellcheck="false" aria-label="Filter live sessions">
          <button type="button" id="live-search-clear" class="live-search-clear" onclick="clearLiveSearch()" title="Clear search" aria-label="Clear search" style="display:none">&times;</button>
        </div>
        <div class="live-pills" id="live-pills" role="group" aria-label="Filter by state or agent">
          <button type="button" class="live-pill active" data-live-filter="all" onclick="setLiveFilter('all')">All <span class="pill-n" data-pill-count="all">0</span></button>
          <button type="button" class="live-pill" data-live-filter="waiting" onclick="setLiveFilter('waiting')">Needs You <span class="pill-n" data-pill-count="waiting">0</span></button>
          <button type="button" class="live-pill" data-live-filter="working" onclick="setLiveFilter('working')">Working <span class="pill-n" data-pill-count="working">0</span></button>
          <button type="button" class="live-pill" data-live-filter="done" onclick="setLiveFilter('done')">Done <span class="pill-n" data-pill-count="done">0</span></button>
          <button type="button" class="live-pill" data-live-filter="cc" onclick="setLiveFilter('cc')">cc <span class="pill-n" data-pill-count="cc">0</span></button>
          <button type="button" class="live-pill" data-live-filter="agy" onclick="setLiveFilter('agy')">agy <span class="pill-n" data-pill-count="agy">0</span></button>
        </div>
        <div class="live-group-wrap" role="group" aria-label="Group sessions">
          <button type="button" class="live-grp-btn" data-live-group="flat" onclick="setLiveGroup('flat')">Flat</button>
          <button type="button" class="live-grp-btn" data-live-group="project" onclick="setLiveGroup('project')">Project</button>
          <button type="button" class="live-grp-btn" data-live-group="host" onclick="setLiveGroup('host')">Host</button>
        </div>
      </div>
      <div id="live-sessions"></div>
    </div>`;
  livePanelEl = livePanel;
  if (liveSlot) liveSlot.appendChild(livePanel);
  else fallbackGrid3.parentNode.insertBefore(livePanel, fallbackGrid3);

  const searchInp = document.getElementById('live-search');
  if (searchInp) searchInp.addEventListener('input', () => setLiveSearch(searchInp.value));

  updateNotifBtn();
  updateLiveFilterUI();
  updateLiveGroupUI();
  applyViewTab();
  fetchStatus().finally(() => { scheduleStatus(); openFromUrl(); });
})();

async function fetchStatus() {
  try {
    const r = await fetch('/api/status');
    if (r.status === 401) { window.location = '/auth/login'; return; }
    const text = await r.text();
    if (text === _lastStatusText) return;
    _lastStatusText = text;
    _lastStatusChangeAt = Date.now();
    let data; try { data = JSON.parse(text); } catch (e) { return; }
    _lastStatusSessions = data.sessions;
    accountsEnabled = !!data.accounts;
    renderAccountUsage(data.account_usage);
    renderLiveSessions(data.sessions);
    updateTerminalAccount();
    updateTermState();
    updateNotifications(data.sessions);
  } catch (e) {}
}

function scheduleStatus() {
  if (statusInterval) clearTimeout(statusInterval);
  const ov = document.getElementById('terminal-overlay');
  const termOpen = !!(ov && ov.classList && ov.classList.contains('open'));
  const recentlyChanged = Date.now() - _lastStatusChangeAt < 60000;
  const delay = (termOpen || recentlyChanged) ? 5000 : 20000;
  statusInterval = setTimeout(async () => {
    if (!document.hidden) { await fetchStatus(); checkEnded(); }
    scheduleStatus();
  }, delay);
}

// ─── Favourites (per-browser, localStorage) — favourited sessions sort to the top ───
let favSessions = new Set(JSON.parse(localStorage.getItem('clanker_fav_sessions') || '[]'));
function saveFavs() { localStorage.setItem('clanker_fav_sessions', JSON.stringify([...favSessions])); }
function toggleFav(name, ev) {
  if (ev) ev.stopPropagation();
  favSessions.has(name) ? favSessions.delete(name) : favSessions.add(name);
  saveFavs();
  if (_lastStatusSessions) renderLiveSessions(_lastStatusSessions);
  else fetchStatus();
}
const STATE_RANK = { waiting: 0, working: 1, done: 2, idle: 3 };
function favStateSort(a, b) {
  const fa = favSessions.has(a.session) ? 0 : 1, fb = favSessions.has(b.session) ? 0 : 1;
  if (fa !== fb) return fa - fb;
  return (STATE_RANK[a.state] ?? 3) - (STATE_RANK[b.state] ?? 3);
}
function favStar(name) {
  const on = favSessions.has(name);
  return `<button type="button" class="fav-star ${on ? 'on' : ''}" title="Favourite" aria-label="${on ? 'Unfavourite' : 'Favourite'} ${_escapeHtml(name)}" onclick="toggleFav('${_escapeJs(name)}', event)">${on ? '★' : '☆'}</button>`;
}

// Attention priority: blocking decision > error > limit > waiting > subagents > compacting > working > done
function attentionRank(s) {
  const sub = s.substate;
  if (sub === 'decision') return 0;
  if (sub === 'error') return 1;
  if (sub === 'limit') return 2;
  if (s.state === 'waiting') return 3;
  if (sub === 'subagents') return 4;
  if (sub === 'compacting') return 5;
  if (s.state === 'done') return 7;
  return (s.agent === 'shell' || s.kept) && s.state === 'idle' ? 8 : 6;
}
function agoShort(sec) {
  if (typeof sec !== 'number') return '';
  if (sec < 60) return Math.round(sec) + 's';
  if (sec < 3600) return Math.floor(sec / 60) + 'm';
  if (sec < 86400) return Math.floor(sec / 3600) + 'h';
  return Math.floor(sec / 86400) + 'd';
}
const STATE_TITLE = {
  waiting: 'needs you: it asks you something, stopped on a limit or error, or has not started',
  working: 'working', done: 'done: finished its turn, asks nothing', idle: 'idle',
};
function attentionSort(a, b) {
  const fa = favSessions.has(a.session) ? 0 : 1, fb = favSessions.has(b.session) ? 0 : 1;
  if (fa !== fb) return fa - fb;
  const ra = attentionRank(a), rb = attentionRank(b);
  if (ra !== rb) return ra - rb;
  return a.session.localeCompare(b.session);
}

function shortModelName(m) {
  if (!m) return '';
  return String(m)
    .replace(/^claude-/i, '')
    .replace(/^models\//i, '')
    .replace(/-\d{8}$/, '')
    .slice(0, 26);
}

function sessionChips(s) {
  const chips = [];
  const sub = s.substate;
  if (s.agent === 'agy') {
    chips.push('<span class="s-chip agent-agy" title="Antigravity CLI on ' + _escapeHtml(s.host || '?') + ' (attached over ssh)">agy</span>');
    if (s.host) {
      chips.push('<span class="s-chip host-chip" title="Remote host">@' + _escapeHtml(s.host) + '</span>');
    }
  } else if (s.agent === 'shell') {
    chips.push('<span class="s-chip" title="A bare shell on this box">shell</span>');
  } else {
    chips.push('<span class="s-chip agent-cc" title="Claude Code on this box">cc</span>');
  }
  const a = s.account;
  if (a && !a.single) {
    chips.push(a.slot === '?'
      ? '<span class="s-chip red" title="config dir matches no account slot">? account</span>'
      : '<span class="s-chip acct" title="account slot">' + _escapeHtml(a.slot) + '</span>');
  }
  if (s.model && s.agent === 'agy') {
    chips.push('<span class="s-chip model-chip" title="' + _escapeHtml(s.model) + '">' + _escapeHtml(shortModelName(s.model)) + '</span>');
  }
  if (s.managed && !s.lease)
    chips.push('<span class="s-chip dim" title="started by clanker, but holds no account lease (the dashboard reconciler retries hourly)">no lease</span>');
  if (s.kept) chips.push('<span class="s-chip" title="agy has exited: its shell is left">shell</span>');
  if (sub === 'decision') chips.push('<span class="s-chip red">! decision</span>');
  else if (sub === 'question') chips.push('<span class="s-chip amber" title="its last message asks you something">? asks you</span>');
  else if (sub === 'error') chips.push('<span class="s-chip red">error</span>');
  else if (sub === 'limit') chips.push('<span class="s-chip amber">limit</span>');
  else if (sub === 'subagents') {
    const n = s.agents || 1;
    chips.push('<span class="s-chip green">' + n + ' subagent' + (n > 1 ? 's' : '') + '</span>');
  } else if (sub === 'tasks') {
    const n = s.tasks || 1;
    chips.push('<span class="s-chip green">' + n + ' task' + (n > 1 ? 's' : '') + '</span>');
  } else if (sub === 'compacting') chips.push('<span class="s-chip dim">compacting</span>');
  // Show running subagents / background tasks badges even if another substate took priority
  if (sub !== 'subagents' && typeof s.agents === 'number' && s.agents > 0) {
    chips.push('<span class="s-chip green">' + s.agents + ' subagent' + (s.agents > 1 ? 's' : '') + '</span>');
  }
  if (sub !== 'tasks' && typeof s.tasks === 'number' && s.tasks > 0) {
    chips.push('<span class="s-chip green">' + s.tasks + ' task' + (s.tasks > 1 ? 's' : '') + '</span>');
  }
  if (!s.target) chips.push(s.open === 'read'
    ? '<span class="s-chip dim" title="It runs in a terminal outside tmux: you can read it here, not type into it">read only</span>'
    : '<span class="s-chip dim" title="A background session (claude --bg)">background</span>');
  if (typeof s.ctx === 'number') {
    const ctxPct = Math.max(0, Math.min(100, Math.round(s.ctx)));
    const cls = ctxPct >= 85 ? 'red' : ctxPct >= 70 ? 'amber' : '';
    chips.push('<span class="s-chip ctx-chip ' + cls + '" title="Context window ' + ctxPct + '%">'
      + '<span class="ctx-mini"><span style="width:' + ctxPct + '%"></span></span>'
      + 'ctx ' + ctxPct + '%</span>');
  }
  if (typeof s.b5h === 'number')
    chips.push('<span class="s-chip ' + (s.b5h >= 80 ? 'amber' : '') + '">5h ' + s.b5h + '%</span>');
  if (typeof s.b7d === 'number')
    chips.push('<span class="s-chip ' + (s.b7d >= 80 ? 'amber' : '') + '">7d ' + s.b7d + '%</span>');
  return chips.length ? '<div class="session-chips">' + chips.join('') + '</div>' : '';
}

function _sessionMatchesFilter(s) {
  if (liveFilter === 'waiting' && s.state !== 'waiting') return false;
  if (liveFilter === 'working' && s.state !== 'working') return false;
  if (liveFilter === 'done' && s.state !== 'done') return false;
  if (liveFilter === 'cc' && (s.agent === 'agy' || s.agent === 'shell')) return false;
  if (liveFilter === 'agy' && s.agent !== 'agy') return false;
  const q = liveSearch.trim().toLowerCase();
  if (q) {
    const hay = [s.session, s.project, s.host, s.model, s.preview, s.detail, s.agent, s.state, s.substate]
      .filter(Boolean).join(' ').toLowerCase();
    if (hay.indexOf(q) === -1) return false;
  }
  return true;
}

// The name a session is opened by: its tmux name, or the server's id for one without a
// tmux pane (`open`: 'attach' = a background session, 'read' = its transcript only).
function _openKey(s) { return s.target ? s.session : (s.open_id || ''); }
function _sessionByKey(key) {
  return key ? (_lastStatusSessions || []).find(s => _openKey(s) === key) : undefined;
}
let liveReadOnly = false;

function _renderSessionCard(s) {
  const key = _openKey(s);
  const isActive = !!(liveName && liveName === key);
  const cls = 'session-card' + (key ? '' : ' no-terminal') + (isActive ? ' active-session' : '');
  const clickAttr = key ? `onclick="openTerminal('${_escapeJs(key)}')"` : '';
  const ageStr = s.since_s != null ? ' ' + agoShort(s.since_s) : '';
  return `
    <div class="${cls}" data-session="${_escapeHtml(key || s.session)}" ${clickAttr}>
      ${favStar(s.session)}
      <div class="session-info">
        <div class="session-name">${key ? '<button type="button" class="session-open">' + _escapeHtml(s.session) + '</button>'
          : _escapeHtml(s.session)}</div>
        <div class="session-preview">${_escapeHtml(s.preview)}</div>
        ${sessionChips(s)}
      </div>
      <span class="session-badge ${_escapeHtml(s.state)}" title="${_escapeHtml(STATE_TITLE[s.state] || s.state)}">${_escapeHtml(s.state)}${ageStr}</span>
      ${s.agent === 'shell' || s.kept ? `<button type="button" class="session-end" title="End this shell" aria-label="End the shell ${_escapeHtml(s.session)}" onclick="endShell('${_escapeJs(s.session)}', event)">End</button>` : ''}
    </div>`;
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

function _updateLiveCounts(all) {
  const counts = {
    all: all.length,
    waiting: all.filter(s => s.state === 'waiting').length,
    working: all.filter(s => s.state === 'working').length,
    done: all.filter(s => s.state === 'done').length,
    cc: all.filter(s => s.agent !== 'agy' && s.agent !== 'shell').length,
    agy: all.filter(s => s.agent === 'agy').length,
  };
  document.querySelectorAll('[data-pill-count]').forEach(el => {
    const k = el.dataset.pillCount;
    if (k in counts) el.textContent = String(counts[k]);
  });
  const lc = document.getElementById('live-count');
  if (lc) lc.textContent = '(' + counts.all + ')';
  const tc = document.getElementById('tab-live-count');
  if (tc) tc.textContent = counts.all ? String(counts.all) : '';
}

function renderLiveSessions(sessions) {
  const el = document.getElementById('live-sessions');
  if (!el) return;
  // The cards are drawn anew: keep the keyboard on the card it was on.
  const at = document.activeElement;
  const held = at && at.classList && at.classList.contains('session-open') && at.closest('.session-card');
  _drawLiveSessions(el, sessions);
  const again = held && [...el.querySelectorAll('.session-card')].find(c => c.dataset.session === held.dataset.session);
  if (again) again.querySelector('.session-open').focus({ preventScroll: true });
}

function _drawLiveSessions(el, sessions) {
  const list = (sessions || []).filter(s => s.command === 'claude' || s.agent === 'agy' || s.agent === 'shell');
  _updateLiveCounts(list);

  const visible = list.filter(_sessionMatchesFilter).sort(attentionSort);
  if (!visible.length) {
    const emptyMsg = list.length ? 'No sessions match the current filter' : 'No active sessions';
    el.innerHTML = '<div class="no-data">' + emptyMsg + '</div>';
    return;
  }

  if (liveGroup === 'project' || liveGroup === 'host') {
    const groups = new Map();
    visible.forEach(s => {
      const key = liveGroup === 'host'
        ? (s.agent === 'agy' ? ('@' + (s.host || 'remote')) : 'local')
        : (s.project || 'other');
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(s);
    });
    const sortedGroups = [...groups.entries()].sort((a, b) => {
      const ra = Math.min(...a[1].map(attentionRank));
      const rb = Math.min(...b[1].map(attentionRank));
      if (ra !== rb) return ra - rb;
      return a[0].localeCompare(b[0]);
    });
    el.innerHTML = sortedGroups.map(([gname, items]) => `
      <div class="live-group">
        <div class="live-group-head"><span>${_escapeHtml(gname)}</span><span class="live-group-n">${items.length}</span></div>
        ${items.map(_renderSessionCard).join('')}
      </div>
    `).join('');
  } else {
    el.innerHTML = visible.map(_renderSessionCard).join('');
  }
}

// One browser notification for each time a session starts to need you, with the reason in
// its key. Kept in the browser: a reload or a second tab does not say it again.
let _notified = {};
try { _notified = JSON.parse(localStorage.getItem('clanker_notified')) || {}; } catch (e) {}
function _notifyWaiting(waiting) {
  const now = {}, fresh = [];
  waiting.forEach(s => {
    const key = _openKey(s) || s.session, why = s.substate || 'waiting';
    const inView = key === liveName || !!(window.ClankerTiles && window.ClankerTiles.has(key));
    if (_notified[key] !== why && !inView) fresh.push(s.session);
    now[key] = why;
  });
  if (JSON.stringify(now) !== JSON.stringify(_notified)) {
    _notified = now;
    try { localStorage.setItem('clanker_notified', JSON.stringify(now)); } catch (e) {}
  }
  if (fresh.length && browserNotifsEnabled() && 'Notification' in window && Notification.permission === 'granted') {
    new Notification('Clanker: Input needed', { body: fresh.join(', '), tag: 'clanker-input', renotify: true });
  }
}

function updateNotifications(sessions) {
  const waiting = (sessions || []).filter(s => s.state === 'waiting');
  const badge = document.getElementById('notif-badge');
  waitingSessions = waiting;
  if (window.tiledStatus) window.tiledStatus(sessions);
  _notifyWaiting(waiting);
  if (!badge) return;
  badge.classList.toggle('visible', waiting.length > 0);
  if (waiting.length) badge.textContent = waiting.length + ' need' + (waiting.length > 1 ? '' : 's') + ' you';
}

function openWaitingSession() {
  const s = waitingSessions.find(_openKey);
  if (s) openTerminal(_openKey(s));
}

// ─── The open session: Chat or Terminal ───
let liveTerm = null, liveFit = null, liveResizeHandler = null;
let liveMode = null;   // 'reader' = Chat · Terminal = 'pty' (xterm, desktop) or 'view' (the screen as text, touch)
let livePre = null;    // the <pre> element of 'view'
let liveName = null;   // the open session (kept for a reconnect)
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
  el.textContent = liveLink || (liveReadOnly ? 'read only' : !s ? ''
    : s.state + (s.since_s != null ? ' ' + agoShort(s.since_s) : ''));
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
  const end = setTimeout(() => { lose(); shut(); }, up.pending() ? ACK_TIMEOUT_MS : ACK_LATE_MS);
  ws.onmessage = (e) => {
    if (typeof e.data !== 'string') return;
    let msg; try { msg = JSON.parse(e.data); } catch (err) { return; }
    if (msg.type !== 'ack') return;
    _settle(up, msg);
    if (!up.pending()) { clearTimeout(end); shut(); }
  };
  ws.onclose = () => { clearTimeout(end); lose(); };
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
    if (typeof e.data !== 'string') { if (liveTerm) liveTerm.write(new Uint8Array(e.data)); return; }
    let msg; try { msg = JSON.parse(e.data); } catch (err) { return; }
    if (msg.type === 'content') {
      if (livePre) { viewPending = msg.data || ''; viewCursor = msg.cursor || null; _viewSchedule(); }
      if (liveMode === 'reader' && window.readerFrame) window.readerFrame(msg.data || '');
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
function connectView(name) { _connect('view/' + encodeURIComponent(name)); }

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

// ── The address: #s=<name>. Back closes the session, a reload or a link opens it. ──
function _urlSession() {
  const m = /^#s=(.+)$/.exec(location.hash || '');
  try { return m ? decodeURIComponent(m[1]) : ''; } catch (e) { return ''; }
}
function _urlOpen(name) {
  const st = history.state || {}, bare = location.pathname + location.search;
  if (st.s === name && _urlSession() === name) return;               // a reload, Back or Forward
  const go = { s: name }, url = '#s=' + encodeURIComponent(name);
  if (st.s || st.spare) { history.replaceState(go, '', url); return; }
  if (_urlSession()) history.replaceState(null, '', bare);           // a link: Back leads to the list
  history.pushState(go, '', url);
}
// The X keeps the entry as a spare for the next session, so that they do not pile up.
function _urlClose() {
  if ((history.state || {}).s) history.replaceState({ spare: true }, '', location.pathname + location.search);
}
function openFromUrl() {
  const name = _urlSession();
  if (name && name !== liveName) openTerminal(name);
}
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
      fontFamily: 'JetBrains Mono, ui-monospace, monospace',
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
let viewLineCache = [];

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
  const list = _renderAnsiList(viewPending);
  viewRows = list.map(l => l.row);
  _patchViewLines(livePre, list);
  if (atBottom) livePre.scrollTop = livePre.scrollHeight;
  viewPending = null;
  if (window.termCursor) window.termCursor(viewCursor);
}

function _patchViewLines(container, list) {
  const prev = viewLineCache, n = list.length;
  const keys = new Array(n);
  const SEP = String.fromCharCode(0);
  for (let i = 0; i < n; i++) keys[i] = list[i].cls + SEP + list[i].inner;
  for (let i = 0; i < n; i++) {
    if (i < prev.length && prev[i] === keys[i]) continue;
    const div = document.createElement('div');
    div.className = list[i].cls;
    div.innerHTML = list[i].inner;
    const cur = container.children[i];
    if (cur) container.replaceChild(div, cur);
    else container.appendChild(div);
  }
  while (container.children.length > n) container.removeChild(container.lastElementChild);
  viewLineCache = keys;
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
  const onMove = (e) => {
    if (!viewIsTui || tY == null) return;
    if (e.touches.length > 1) { drop(); return; }                      // pinch zoom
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
try { Object.entries(JSON.parse(sessionStorage.getItem('clanker_drafts') || '{}')).forEach(([n, d]) => { boxes[n] = { draft: d }; }); } catch (e) {}
function _box(name) { return boxes[name] || (boxes[name] = { draft: '', failed: null }); }
function _setDraft(name, text) {
  _box(name).draft = text;
  const inp = composeInput();
  if (name === liveName && inp && inp.value !== text) { inp.value = text; composeGrow(); }
  try {
    sessionStorage.setItem('clanker_drafts', JSON.stringify(Object.fromEntries(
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
let accountsEnabled = false;
let accountsInfo = null;

function pctTxt(v) { return (typeof v === 'number') ? Math.round(v * 100) + '%' : '?'; }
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
  if (!accountsEnabled || !a || a.single) { el.textContent = ''; btn.style.display = 'none'; return; }
  const host = a.agent === 'agy' ? s.host : undefined;      // the strip's row has every window
  el.textContent = slotLine(accountRows.find(r => r.id === a.slot && (r.host || undefined) === host) || a);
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

// ─── Account Usage Strip ───
function untilTxt(ts) {
  if (!ts) return '';
  const t = (typeof ts === 'number') ? ts : Date.parse(ts) / 1000;
  const d = Math.floor(t - Date.now() / 1000);
  if (!(d > 0)) return '';
  if (d < 3600) return '↻' + Math.floor(d / 60) + 'm';
  if (d < 86400) return '↻' + Math.floor(d / 3600) + 'h' + String(Math.floor(d % 3600 / 60)).padStart(2, '0');
  return '↻' + Math.floor(d / 86400) + 'd' + Math.floor(d % 86400 / 3600) + 'h';
}
const FIGURE_FRESH_S = 300;    // an older figure says its age
// The windows to show: what the data names (lib/usage_figures.py), so a new limit shows by itself.
function shownWindows(a) {
  const ws = (a.windows || []).filter(w => w.state !== 'none');
  return ws.length ? ws : [{ label: '5h', used: a.five_hour }, { label: '7d', used: a.seven_day }];
}
function ageTxt(s) {
  if (s < 3600) return Math.max(1, Math.floor(s / 60)) + ' min ago';
  if (s < 86400) return Math.floor(s / 3600) + ' h ago';
  const d = Math.floor(s / 86400);
  return d + (d === 1 ? ' day ago' : ' days ago');
}
function clockTxt(iso) {
  const d = new Date(iso);
  const hm = String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0');
  return d.toDateString() === new Date().toDateString() ? hm
    : d.toLocaleDateString('en-GB', { day: 'numeric', month: 'short' }) + ' ' + hm;
}
// What the number is worth: its age when it is not from the last minutes, or that it is not known.
function windowNote(w) {
  if (w.state === 'old') return 'not known since ' + clockTxt(w.at) + ' (was ' + pctTxt(w.last) + ')';
  if (w.state === 'rolled') return 'reset ' + clockTxt(w.rolled_at);
  return w.age_s > FIGURE_FRESH_S ? ageTxt(w.age_s) : '';
}
function figureTxt(a) {
  const src = a.stale ? '' : (a.figure_source || '').replace('mirror:', '');
  if (a.agent !== 'agy') return src || (a.figure_at ? '' : 'no figure yet');
  const first = (a.warnings && a.warnings[0]) ? a.warnings[0].split(':')[0] : 'no figure yet';
  return [src || (a.figure_at ? '' : first), a.email || ''].filter(Boolean).join(' · ');
}
function usageMeter(w) {
  const v = w.used, label = w.label, reset = w.resets_at, note = windowNote(w);
  const p = (typeof v === 'number') ? Math.round(v * 100) : null;
  const cls = p == null ? '' : p >= 95 ? 'red' : p >= 80 ? 'amber' : '';
  return '<span class="acct-meter ' + cls + '"><span class="acct-lbl">' + _escapeHtml(label) + '</span>'
    + '<span class="acct-bar"><span style="width:' + Math.min(100, p || 0) + '%"></span></span>'
    + '<span class="acct-pct">' + (p == null ? '?' : p + '%') + '</span>'
    + '<span class="acct-reset">' + _escapeHtml(untilTxt(reset)) + '</span>'
    + (note ? '<span class="acct-note">' + _escapeHtml(note) + '</span>' : '') + '</span>';
}
let accountRows = [];
function renderAccountUsage(list) {
  accountRows = list || [];
  const el = document.getElementById('account-usage');
  if (!el) return;
  if (!list || !list.length) { el.innerHTML = ''; return; }
  el.innerHTML = list.map(a => {
    if (!a.usable) {
      return '<div class="acct-row off"><span class="acct-id">' + _escapeHtml(a.id) + '</span><span class="acct-why">'
        + _escapeHtml(a.why) + '</span></div>';
    }
    const where = a.agent === 'agy'
      ? '<span class="acct-host" title="Antigravity login on ' + _escapeHtml(a.host || '?') + '">@' + _escapeHtml(a.host || '?') + '</span>' : '';
    return '<div class="acct-row' + (a.agent === 'agy' ? ' agy' : '') + '"><span class="acct-id">' + _escapeHtml(a.id)
      + (a.home ? '*' : '') + where + '</span>'
      + '<span class="acct-plan">' + _escapeHtml(a.plan || '') + '</span>'
      + shownWindows(a).map(usageMeter).join('')
      + '<span class="acct-n">' + a.sessions + ' session' + (a.sessions === 1 ? '' : 's') + '</span>'
      + '<span class="acct-src" title="where this figure comes from">' + _escapeHtml(figureTxt(a)) + '</span></div>';
  }).join('');
}
