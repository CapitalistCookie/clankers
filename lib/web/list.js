// list.js — draws the session list. The server puts this file and the first list into the HTML of the
// page (lib/webpage.py), so the cards are there before any other file has come. live.js keeps the list
// new and does what a tap asks for. Both run in the global scope; nothing here may need live.js at load.

let liveName = null;          // the open session (kept for a reconnect)
let _lastStatusSessions = null, accountsEnabled = false;
let clockSkew = 0;            // s: this clock minus the server's
let _ageRows = [], _ageTimer = null;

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
// The browser lays the page out again for a text that is written, also when it is the same one.
function setText(el, text) { if (el && el.textContent !== text) el.textContent = text; }

// ─── What of the list is shown: view tabs, filter, search, groups ───
let liveViewTab = (typeof location !== 'undefined' && location.hash === '#ntfy')
  ? 'ntfy'
  : (localStorage.getItem('clanker_view_tab') || 'all');               // 'all' | 'live' | 'analytics' | 'ntfy'
if (liveViewTab !== 'live' && liveViewTab !== 'analytics' && liveViewTab !== 'ntfy') liveViewTab = 'all';
let liveFilter = 'all';                                                // 'all' | 'waiting' | 'working' | 'done' | 'cc' | 'agy'
let liveSearch = '';
let liveGroup = localStorage.getItem('clanker_live_group') || 'flat';  // 'flat' | 'project' | 'host'

function setViewTab(tab, fromUrl) {
  liveViewTab = (tab === 'live' || tab === 'analytics' || tab === 'ntfy') ? tab : 'all';
  try { localStorage.setItem('clanker_view_tab', liveViewTab); } catch (e) {}
  if (!fromUrl && typeof history !== 'undefined' && history.replaceState && typeof location !== 'undefined') {
    if (liveViewTab === 'ntfy' && typeof FOREIGN === 'undefined' && !/^#s=/.test(location.hash || '')) {
      history.replaceState(history.state, '', '#ntfy');
    } else if (liveViewTab !== 'ntfy' && location.hash === '#ntfy') {
      history.replaceState(history.state, '', (location.pathname || '/') + (location.search || ''));
    }
  }
  applyViewTab();
}
function applyViewTab() {
  const liveSlot = document.getElementById('live-slot');
  const analytics = document.getElementById('analytics-section');
  const ntfy = document.getElementById('ntfy-section');
  if (liveSlot) liveSlot.style.display = (liveViewTab === 'analytics' || liveViewTab === 'ntfy') ? 'none' : '';
  if (analytics) analytics.style.display = (liveViewTab === 'live' || liveViewTab === 'ntfy') ? 'none' : '';
  if (ntfy) ntfy.style.display = (liveViewTab === 'live' || liveViewTab === 'analytics') ? 'none' : '';
  if (typeof loadAnalytics === 'function') loadAnalytics();
  if (typeof ensureNtfySetup === 'function') ensureNtfySetup();
  document.querySelectorAll('.view-tab-btn[data-view-tab]').forEach(b => {
    const on = b.dataset.viewTab === liveViewTab;
    b.classList.toggle('active', on);
    if (b.setAttribute) b.setAttribute('aria-selected', on ? 'true' : 'false');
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

// How long a session has its state, in s. `since` is a moment on the server's clock;
// /api/status gives an age as it was when it answered.
function ageOf(s) {
  if (s.since == null) return s.since_s;
  return Math.max(0, Math.floor(Date.now() / 1000 - clockSkew - s.since));
}
// Writes the ages that have changed, and comes again when the next one does.
function paintAges() {
  clearTimeout(_ageTimer);
  if (document.hidden) return;
  let next = Infinity;
  const due = (s) => {
    if (!s || s.since == null) return;
    const a = ageOf(s), unit = a < 60 ? 5 : a < 3600 ? 60 : 3600;         // s: how fine an age is shown
    next = Math.min(next, unit - a % unit);
  };
  _ageRows.forEach(([el, s]) => {
    setText(el, stateWithAge(s));
    due(s);
  });
  if (liveName) { updateTermState(); due(_sessionByKey(liveName)); }
  if (next < Infinity) _ageTimer = setTimeout(paintAges, next * 1000);
}
function stateWithAge(s) { const a = ageOf(s); return s.state + (a != null ? ' ' + agoShort(a) : ''); }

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
const _cardHtml = new WeakMap();     // a card -> what it was drawn from, its HTML without the age
function _bareCard(s) {
  const from = favSessions.has(s.session) + ' ' + (liveName === _openKey(s));
  let made = _cardHtml.get(s);
  if (!made || made[0] !== from) _cardHtml.set(s, made = [from, _renderSessionCard(s, '')]);
  return made[1];
}
function _renderSessionCard(s, word) {
  const key = _openKey(s);
  const isActive = !!(liveName && liveName === key);
  const cls = 'session-card' + (key ? '' : ' no-terminal') + (isActive ? ' active-session' : '');
  const clickAttr = key ? `onclick="openTerminal('${_escapeJs(key)}')"` : '';
  return `
    <div class="${cls}" data-session="${_escapeHtml(key || s.session)}" ${clickAttr}>
      ${favStar(s.session)}
      <div class="session-info">
        <div class="session-name">${key ? '<button type="button" class="session-open">' + _escapeHtml(s.session) + '</button>'
          : _escapeHtml(s.session)}</div>
        <div class="session-preview">${_escapeHtml(s.preview)}</div>
        ${sessionChips(s)}
      </div>
      <span class="session-badge ${_escapeHtml(s.state)}" title="${_escapeHtml(STATE_TITLE[s.state] || s.state)}">${_escapeHtml(word == null ? stateWithAge(s) : word)}</span>
      ${s.agent === 'shell' || s.kept ? `<button type="button" class="session-end" title="End this shell" aria-label="End the shell ${_escapeHtml(s.session)}" onclick="endShell('${_escapeJs(s.session)}', event)">End</button>` : ''}
    </div>`;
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
    if (k in counts) setText(el, String(counts[k]));
  });
  setText(document.getElementById('live-count'), '(' + counts.all + ')');
  setText(document.getElementById('tab-live-count'), counts.all ? String(counts.all) : '');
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
    _place(el, ['<div class="no-data">' + emptyMsg + '</div>']);
    _ageRows = [];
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
    visible.length = 0;
    sortedGroups.forEach(g => visible.push(...g[1]));
    const group = ([gname, items], draw) => `
      <div class="live-group">
        <div class="live-group-head"><span>${_escapeHtml(gname)}</span><span class="live-group-n">${items.length}</span></div>
        ${items.map(draw).join('')}
      </div>`;
    _place(el, sortedGroups.map(g => group(g, _bareCard)), () => sortedGroups.map(g => group(g, s => _renderSessionCard(s))));
  } else {
    _place(el, visible.map(_bareCard), () => visible.map(s => _renderSessionCard(s)));
  }
  _ageRows = [...el.querySelectorAll('.session-badge')].map((b, i) => [b, visible[i]]);
  paintAges();
}

// Makes the children of `el` those of `htmls`. A child whose HTML is the same stays or is moved, so a
// change of one card costs one card. `first`: the HTML when all is new.
function _place(el, htmls, first) {
  const old = new Map();
  for (const n of el.children) if (n._html) old.set(n._html, [...(old.get(n._html) || []), n]);
  if (!old.size) {
    el.innerHTML = (first ? first() : htmls).join('');
    [...el.children].forEach((n, i) => { n._html = htmls[i]; });
    return;
  }
  const make = document.createElement('template');
  htmls.forEach((h, i) => {
    let n = (old.get(h) || []).shift();
    if (!n) { make.innerHTML = h.trim(); n = make.content.firstElementChild; n._html = h; }
    const at = el.children[i];
    if (at === n) return;
    if (at && at.nextElementSibling === n) el.appendChild(at);       // it goes away, or down the list
    else el.insertBefore(n, at || null);
  });
  while (el.children.length > htmls.length) el.lastElementChild.remove();
}

function pctTxt(v) { return (typeof v === 'number') ? Math.round(v * 100) + '%' : '?'; }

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
  const age = w.age_s != null ? w.age_s : Date.now() / 1000 - clockSkew - Date.parse(w.at) / 1000;
  return age > FIGURE_FRESH_S ? ageTxt(age) : '';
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
  const html = (list || []).map(a => {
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
  if (el._html !== html) el.innerHTML = el._html = html;
}

// "2 need you" in the header.
function paintNeeds(n) {
  const badge = document.getElementById('notif-badge');
  if (!badge) return;
  badge.classList.toggle('visible', n > 0);
  if (n) setText(badge, n + ' need' + (n > 1 ? '' : 's') + ' you');
}

// ─── The first view ───
// `f` is what the first frame of /ws/sessions is: {now, all: {key: card}, top}. null: the server did not
// have it in time, and live.js gets it.
function firstList(f) {
  document.getElementById('live-search').addEventListener('input', (e) => setLiveSearch(e.target.value));
  updateLiveFilterUI();
  updateLiveGroupUI();
  applyViewTab();
  if (!f) return;
  clockSkew = Date.now() / 1000 - f.now;
  _lastStatusSessions = Object.values(f.all);
  accountsEnabled = !!f.top.accounts;
  renderAccountUsage(f.top.account_usage);
  renderLiveSessions(_lastStatusSessions);
  paintNeeds(_lastStatusSessions.filter(s => s.state === 'waiting').length);
}

// A tap on something whose code is not here yet is kept, and done when it is (live.js, at its end).
let earlyTap = null;
document.addEventListener('click', (e) => {
  const at = e.target.closest && e.target.closest('[onclick]');
  const name = at && /^\w+/.exec(at.getAttribute('onclick'))[0];
  if (!at || typeof window[name] === 'function') return;
  earlyTap = at;
  e.preventDefault();
  e.stopPropagation();
}, true);
