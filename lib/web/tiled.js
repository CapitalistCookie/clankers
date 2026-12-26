// tiled.js — the wall. Every tile shows the newest lines of one session; ONE tile, the
// selected one, takes what you type. A tile reads the session through the View stream
// (/ws/view: `keys`, `key`, `wheel`), so it never changes the size of a session.
//
// Which sessions: those that need you, then favourites, then working ones, as many as fit.
// It follows: a session that starts to need you takes the place of the least important
// tile. A tile that you pinned, selected, wrote in or point at never goes away or moves.
// On a phone it is a list of all sessions, and the selected one fills the screen.
(function (root) {
  'use strict';

  const U = root.ClankerUtils;
  const TILE_W = 440, TILE_H = 300;   // px: below this a tile is hard to read
  const MAX_TILES = 9;                // the server serves 48 viewers in all
  const PAINT_MS = 100;               // an unselected tile is redrawn at most this often
  const TICK_MS = 4000;
  const ACK_MS = 9000;                // agy is an ssh round trip away
  const STALL_MS = 30000;             // three server heartbeats
  const GONE_MS = 8000;               // one failed tmux read must not empty the wall
  const SETTLE_MS = 600;              // a click this soon after tiles moved was meant for the old one
  const HASH = '#tiles';

  const el = (id) => document.getElementById(id);
  const esc = U.escapeHtml;
  const store = {
    get(k, d) { try { const v = JSON.parse(localStorage.getItem(k)); return v == null ? d : v; } catch (e) { return d; } },
    set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) {} },
  };

  let isOpen = false, covered = false, list = false, pushed = false;
  let sessions = [];                  // the session list as live.js has it
  let tiles = [];                     // in the order of their places
  let selected = null, hovered = null;
  let movedAt = 0, timer = null, seen = null, watchView = null, listTop = 0;
  let pins = new Set(store.get('clanker_tiles_pinned', []));
  let follow = store.get('clanker_tiles_follow', true);
  let wanted = store.get('clanker_tiles_n', null);    // null: as many as fit
  let box = null;

  // ── which sessions ──
  const keyOf = (s) => s.target ? s.session : (s.open_id || '');
  const canTile = (s) => !!keyOf(s) && s.open !== 'read';
  const needsYou = (s) => !!s && s.state === 'waiting';
  const asks = (s) => needsYou(s) && s.substate === 'decision';
  function rank(s) {
    if (!s) return 99;
    if (needsYou(s)) return typeof attentionRank === 'function' ? attentionRank(s) : 0;
    if (typeof favSessions !== 'undefined' && favSessions.has(s.session)) return 10;
    return s.state === 'working' ? 20 : s.state === 'done' ? 30 : 40;
  }
  function byRank(a, b) {
    const age = (s) => ageOf(s) ?? 1e9;
    return rank(a) - rank(b) || age(a) - age(b) || a.session.localeCompare(b.session);
  }
  const info = (key) => sessions.find(s => keyOf(s) === key);
  const tileOf = (key) => tiles.find(t => t.key === key);
  const isTouch = () => matchMedia('(hover: none) and (pointer: coarse)').matches;

  function fits() {
    const g = el('tiled-grid'), w = g.clientWidth, h = g.clientHeight;
    return Math.min(MAX_TILES, Math.max(1, Math.floor(w / TILE_W)) * Math.max(1, Math.floor(h / TILE_H)));
  }
  // The columns that give n tiles the most readable shape.
  function columnsFor(n, w, h) {
    let best = 1, bestScore = -1;
    for (let c = 1; c <= n; c++) {
      const r = Math.ceil(n / c);
      const score = Math.min(w / c / TILE_W, h / r / TILE_H) - 0.05 * (c * r - n);
      if (score > bestScore + 1e-9) { best = c; bestScore = score; }
    }
    return best;
  }

  const kept = (t) => t.key === selected || pins.has(t.key) || !!U.draft(t.key) || t.sending
    || t === hovered || (document.activeElement && t.el.contains(document.activeElement));

  // Which session has which place. Called for every new status.
  function arrange() {
    if (!isOpen || covered) return;
    const now = Date.now(), had = tiles.length;
    const ready = sessions.filter(canTile).sort(byRank);
    const spare = ready.filter(s => !tileOf(keyOf(s)));
    let moved = false;
    for (const t of tiles.slice()) {
      if (info(t.key)) { t.goneAt = 0; continue; }
      t.goneAt = t.goneAt || now;
      if (now - t.goneAt < GONE_MS || t.key === selected || t === hovered) continue;
      const next = list ? null : spare.shift();
      if (next) replace(t, next); else drop(t);
      moved = true;
    }
    const room = list ? ready.length : Math.max(1, wanted || fits());
    // A pinned session always gets a place; the places themselves go by importance.
    const pinned = (x) => pins.has(keyOf(x)) ? 0 : 1;
    const chosen = spare.slice().sort((a, b) => pinned(a) - pinned(b)).slice(0, Math.max(0, room - tiles.length));
    for (const x of chosen.sort(byRank)) { add(x); spare.splice(spare.indexOf(x), 1); moved = true; }
    if (!list) {
      for (const t of tiles.slice().sort((a, b) => rank(info(b.key)) - rank(info(a.key)))) {
        if (tiles.length <= room) break;
        if (!kept(t)) { drop(t); moved = true; }
      }
      for (const s of follow ? spare.filter(needsYou) : []) {
        const t = leastImportant();
        if (!t || needsYou(info(t.key))) break;
        replace(t, s); moved = true;
      }
    }
    if (moved) { movedAt = had ? now : 0; layout(); }
    drawAll();
  }
  const leastImportant = () => tiles.filter(t => !kept(t))
    .sort((a, b) => rank(info(b.key)) - rank(info(a.key)))[0];

  function layout() {
    const g = el('tiled-grid'), n = tiles.length;
    g.classList.toggle('list', list);
    g.classList.toggle('one', list && !!selected);
    if (list || !n) { g.style.gridTemplateColumns = g.style.gridTemplateRows = ''; return; }
    const c = columnsFor(n, g.clientWidth, g.clientHeight), r = Math.ceil(n / c);
    g.style.gridTemplateColumns = 'repeat(' + c + ', minmax(0, 1fr))';
    g.style.gridTemplateRows = 'repeat(' + r + ', minmax(0, 1fr))';
    tiles.forEach((t, i) => { t.el.style.gridColumn = i === n - 1 && c * r > n ? 'span ' + (c * r - n + 1) : ''; });
  }

  // ── a tile ──
  function add(s) {
    const t = make(s);
    tiles.push(t);
    el('tiled-grid').appendChild(t.el);
    if (watchView) watchView.observe(t.el); else t.visible = true;
    connect(t);
    return t;
  }
  function replace(old, s) {
    const t = make(s);
    tiles[tiles.indexOf(old)] = t;
    old.el.replaceWith(t.el);
    end(old);
    if (watchView) watchView.observe(t.el); else t.visible = true;
    connect(t);
    return t;
  }
  function drop(t) {
    tiles = tiles.filter(x => x !== t);
    U.richStop(t.rich);
    t.el.remove();
    end(t);
  }
  function end(t) {
    if (watchView) watchView.unobserve(t.el);
    if (hovered === t) hovered = null;
    disconnect(t);
  }

  function make(s) {
    const key = keyOf(s);
    const t = { key, ws: null, wsDelay: 600, frame: null, lines: [], stick: true, up: 0, seq: 0,
                acks: new Map(), visible: !watchView, note: null, sending: false, heardAt: 0, goneAt: 0 };
    const e = t.el = document.createElement('section');
    e.className = 'tile';
    e.tabIndex = 0;
    e.dataset.session = key;
    e.setAttribute('role', 'group');
    e.innerHTML = `
      <header class="tile-header">
        <span class="tile-name"></span><span class="tile-where"></span>
        <span class="session-badge"></span>
        <button type="button" class="tile-btn tile-pin">Pin</button>
        <button type="button" class="tile-btn tile-open">Open</button>
      </header>
      <div class="tile-body"><pre class="tile-pre"></pre>
        <div class="tile-wait">connecting…</div>
        <button type="button" class="jump-live">↓ newest</button></div>
      <div class="tile-note" role="status"></div>`;
    const q = (c) => e.querySelector(c);
    t.pre = q('.tile-pre');
    q('.tile-open').addEventListener('click', () => openFull(key));
    q('.tile-pin').addEventListener('click', () => {
      pins.has(key) ? pins.delete(key) : pins.add(key);
      store.set('clanker_tiles_pinned', [...pins]);
      drawTile(t);
    });
    q('.jump-live').addEventListener('click', () => newest(t));
    e.addEventListener('click', (ev) => {
      if (ev.target.closest('button, .tile-box')) return;
      if (Date.now() - movedAt < SETTLE_MS) return;
      const sel = window.getSelection && String(window.getSelection());
      if (sel) return;                                   // you are copying, not choosing
      select(key);
    });
    e.addEventListener('pointerenter', (ev) => { if (ev.pointerType !== 'touch') hovered = t; });
    e.addEventListener('pointerleave', () => {
      if (hovered === t) hovered = null;
      if (key !== selected && !t.stick) newest(t);
    });
    t.pre.addEventListener('scroll', () => {
      t.stick = t.pre.scrollHeight - t.pre.scrollTop - t.pre.clientHeight < 4;
      drawJump(t);
    }, { passive: true });
    // Only the selected tile scrolls the program itself: everyone else sees that too.
    const rowPx = () => parseFloat(getComputedStyle(t.pre).lineHeight) || 15;
    t.scroller = typeof createLineScroller === 'function' ? createLineScroller(rowPx, (n) => {
      if (!raw(t, { type: 'wheel', lines: n })) return;
      t.up = Math.max(0, t.up - n);
      drawJump(t);
    }, (px) => {
      const max = t.pre.scrollHeight - t.pre.clientHeight, from = t.pre.scrollTop;
      const to = Math.min(max, Math.max(0, from + px));
      if (to !== from) t.pre.scrollTop = to;
      return px - (to - from);
    }) : null;
    t.pre.addEventListener('wheel', (ev) => {
      if (key !== selected || !t.tui || !t.scroller || ev.ctrlKey) return;
      ev.preventDefault();
      t.scroller.wheel(ev);
    }, { passive: false });
    drawTile(t);
    return t;
  }

  const AGENT = { agy: 'agy', shell: 'shell' };
  function drawTile(t) {
    const s = info(t.key), e = t.el, q = (c) => e.querySelector(c);
    const on = t.key === selected, state = s ? s.state : 'ended';
    if (s) t.name = s.session;
    if (t.note && t.note.asks && !agyAsks(t.key)) t.note = null;      // answered
    const word = !s ? state : needsYou(s) ? stateWithAge(s).replace(s.state, 'needs you') : stateWithAge(s);
    e.classList.toggle('sel', on);
    e.classList.toggle('needs', needsYou(s));
    e.setAttribute('aria-label', t.name + ', ' + word + (on ? ', selected' : ''));
    q('.tile-name').textContent = t.name;
    const where = !s ? '' : [s.agent === 'agy' ? 'agy @' + s.host : AGENT[s.agent] || 'cc',
      s.project && s.project !== t.name ? s.project : '', s.target ? '' : 'background'].filter(Boolean).join(' · ');
    q('.tile-where').textContent = where;
    const b = q('.session-badge');
    b.className = 'session-badge ' + state;
    b.textContent = word;
    const pin = q('.tile-pin'), pinned = pins.has(t.key);
    pin.setAttribute('aria-pressed', String(pinned));
    pin.textContent = pinned ? 'Pinned' : 'Pin';
    pin.title = pinned ? 'This tile stays. Press to let it go' : 'Keep this tile where it is';
    q('.tile-open').title = 'Open ' + t.name + ' in full';
    const wait = q('.tile-wait');
    wait.textContent = !s ? 'This session has ended.'
      : t.why || (t.frame != null ? 'reconnecting…' : s.target ? 'connecting…' : 'opening the background session…');
    wait.classList.toggle('show', !s || (!t.live && (t.frame == null || Date.now() - t.heardAt > 2000)));
    const note = q('.tile-note');
    note.classList.toggle('show', !!t.note);
    note.textContent = t.note ? t.note.text : '';
    if (t.note && t.note.act) {
      const a = document.createElement('button');
      a.type = 'button'; a.className = 'tile-btn'; a.textContent = t.note.label;
      a.addEventListener('click', t.note.act);
      note.appendChild(a);
    }
    drawJump(t);
    if (on) drawBox(t);
  }
  function drawJump(t) { t.el.querySelector('.jump-live').classList.toggle('show', !t.stick || t.up > 0); }

  // ── its screen ──
  function paint(t) {
    if (t.frame == null || document.hidden || covered) return;
    const rows = t.frame.split('\n');
    while (rows.length && !rows[rows.length - 1].replace(/\x1b\[[0-9;]*m/g, '').trim()) rows.pop();
    const list = t.list = U.renderAnsiToLineList(rows.join('\n'), false, false, t.memo || (t.memo = {}));
    t.lines = U.patchLines(t.pre, t.lines, list);
    if (!t.rich) t.rich = {};
    U.richScreen(t.rich, t.key, list.map(l => l.text || ''), (rich) => {
      if (t.lines.length !== t.pre.children.length || rich !== t.rich.rich) return;
      rich.view(t.pre, t.list);
      if (t.stick) t.pre.scrollTop = t.pre.scrollHeight;
    });
  }
  // All tiles that have news are drawn in one frame, and then each goes to its end: the browser
  // lays the page out one time, not one time for each tile.
  const due = new Set();
  function paintDue() {
    const now = [...due];
    due.clear();
    now.forEach(t => { t.painting = false; t.paintAt = Date.now(); paint(t); });
    now.forEach(t => { if (t.stick && t.frame != null) t.pre.scrollTop = t.pre.scrollHeight; });
  }
  function schedule(t) {
    if (t.painting) return;
    t.painting = true;
    const go = () => { if (!due.size) requestAnimationFrame(paintDue); due.add(t); };
    const wait = t.key === selected ? 0 : PAINT_MS - (Date.now() - (t.paintAt || 0));
    if (wait > 0) setTimeout(go, wait); else go();
  }
  function newest(t) {
    t.stick = true;
    t.pre.scrollTop = t.pre.scrollHeight;
    if (t.scroller) t.scroller.stop();
    for (let n = Math.min(16, Math.ceil(t.up / 10)); n > 0; n--) raw(t, { type: 'key', data: 'NPage' });
    t.up = 0;
    drawJump(t);
  }

  // ── its connection ──
  const running = () => isOpen && !covered && !document.hidden;
  function connect(t) {
    if (t.ws || !t.visible || !running()) return;
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const ws = t.ws = new WebSocket(proto + '//' + location.host + '/ws/view/' + encodeURIComponent(t.key) + '?lines=1');
    t.heardAt = Date.now();
    ws.onmessage = (e) => {
      if (t.ws !== ws) return;
      t.heardAt = Date.now();
      let m; try { m = JSON.parse(e.data); } catch (err) { return; }
      if (m.type === 'content') {
        t.frame = ws.screen = U.screenOf(ws.screen, m);
        t.wsDelay = 600;
        if (!t.live) { t.live = true; t.why = ''; drawTile(t); }
        schedule(t);
      } else if (m.type === 'meta') t.tui = !!m.tui;
      else if (m.type === 'ack') settle(t, m.seq, { ok: !!m.ok, err: m.err, lost: !m.ok && !!m.maybe });
    };
    ws.onclose = (e) => {
      if (t.ws !== ws) return;
      t.why = (e && e.reason) || '';
      disconnect(t);
      drawTile(t);
      t.retry = setTimeout(() => connect(t), t.wsDelay);
      t.wsDelay = Math.min(t.wsDelay * 2, 8000);
    };
  }
  function disconnect(t) {
    clearTimeout(t.retry);
    const ws = t.ws;
    t.ws = null; t.live = false;
    if (ws) { try { ws.close(); } catch (e) {} }
    for (const seq of [...t.acks.keys()]) settle(t, seq, { ok: false, lost: true });
  }
  function refreshConnections() {
    for (const t of tiles) {
      if (running() && t.visible) { if (!t.ws) { clearTimeout(t.retry); connect(t); } else if (t.frame != null) schedule(t); }
      else if (!t.sending) { if (t.up) newest(t); disconnect(t); }
    }
  }
  function raw(t, msg) {
    if (!t.ws || t.ws.readyState !== 1) return false;
    try { t.ws.send(JSON.stringify(msg)); return true; } catch (e) { return false; }
  }
  // {ok}, or {ok: false, err} when it did not arrive, or {ok: false, lost: true} when nobody can say.
  function post(t, msg) {
    return new Promise((done) => {
      const seq = ++t.seq;
      if (!raw(t, Object.assign({ seq }, msg))) { done({ ok: false, err: 'not connected' }); return; }
      t.acks.set(seq, { done, timer: setTimeout(() => settle(t, seq, { ok: false, lost: true }), ACK_MS) });
    });
  }
  function settle(t, seq, verdict) {
    const a = t.acks.get(seq);
    if (!a) return;
    t.acks.delete(seq);
    clearTimeout(a.timer);
    a.done(verdict);
  }

  // ── typing: one box, in the selected tile ──
  const ANSWERS = [['1', '1'], ['2', '2'], ['3', '3'], ['Up', '↑'], ['Down', '↓'], ['Enter', 'Enter'], ['Escape', 'Esc']];
  function makeBox() {
    box = document.createElement('div');
    box.className = 'tile-box';
    box.innerHTML = `
      <div class="tile-keys" role="group" tabindex="-1">
        <span class="tile-keys-label"></span>
        ${ANSWERS.map(([k, l]) => `<button type="button" class="tile-key" data-key="${k}">${l}</button>`).join('')}
      </div>
      <div class="tile-to"></div>
      <div class="tile-write">
        <textarea rows="1" autocomplete="on" autocapitalize="sentences" spellcheck="true"></textarea>
        <button type="button" class="tile-send">Send</button>
      </div>`;
    const ta = box.querySelector('textarea');
    const mine = () => tileOf(box.dataset.session);
    ta.addEventListener('input', () => { U.draft(box.dataset.session, ta.value); grow(); });
    ta.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter' || e.shiftKey || e.isComposing || isTouch()) return;
      e.preventDefault();
      if (!e.repeat) send(mine());
    });
    box.querySelector('.tile-send').addEventListener('click', () => { send(mine()); if (!isTouch()) ta.focus(); });
    const keys = box.querySelector('.tile-keys');
    keys.addEventListener('click', (e) => { const b = e.target.closest('[data-key]'); if (b) answer(mine(), b.dataset.key); });
    // On the keyboard as in the terminal: a digit, or arrows and Enter. Enter counts only
    // after an arrow, so the Enter that brought you here, pressed twice, answers nothing.
    let chose = false;
    keys.addEventListener('focus', () => { chose = false; });
    keys.addEventListener('keydown', (e) => {
      if (e.target !== keys || e.ctrlKey || e.metaKey || e.altKey) return;
      const arrow = { ArrowUp: 'Up', ArrowDown: 'Down' }[e.key];
      const key = arrow || (/^[1-9]$/.test(e.key) || (e.key === 'Enter' && chose) ? e.key : '');
      if (!key) return;
      e.preventDefault();
      e.stopPropagation();
      if (e.repeat && !arrow) return;
      chose = !!arrow;
      answer(mine(), key);
    });
  }
  function grow() {
    const ta = box.querySelector('textarea');
    ta.style.height = 'auto';
    ta.style.height = Math.min(ta.scrollHeight + 2, 110) + 'px';
  }
  function drawBox(t) {
    const s = info(t.key), ta = box.querySelector('textarea');
    if (box.parentNode !== t.el) t.el.appendChild(box);
    if (box.dataset.session !== t.key) {
      box.dataset.session = t.key;
      ta.value = U.draft(t.key);
    }
    box.querySelector('.tile-to').innerHTML = 'To <b>' + esc(t.name) + '</b>';
    ta.setAttribute('aria-label', 'Message to ' + t.name);
    ta.placeholder = s && s.agent === 'shell' ? 'Command' : 'Message';
    ta.enterKeyHint = isTouch() ? 'enter' : 'send';
    ta.readOnly = t.sending;
    ta.disabled = !s;
    const go = box.querySelector('.tile-send');
    go.disabled = !s || t.sending;
    go.textContent = t.sending ? 'Sending' : 'Send';
    const keys = box.querySelector('.tile-keys');
    keys.classList.toggle('show', asks(s));
    keys.setAttribute('aria-label', 'Answer ' + t.name);
    keys.querySelector('.tile-keys-label').textContent = t.name + ' asks';
    keys.querySelectorAll('button').forEach(b => { b.disabled = !!t.answering; });
    grow();
  }
  function tell(t, note) { t.note = note; drawTile(t); }

  async function send(t, anyway) {
    if (!t || t.sending || !info(t.key)) return;
    const text = U.draft(t.key).replace(/\n+$/, '');
    if (!text) return;
    if (!anyway && agyAsks(t.key)) { tell(t, { text: t.name + ASKS_FIRST, label: 'Type anyway', act: () => send(t, true), asks: true }); return; }
    t.sending = true;
    t.note = null;
    if (t.up) newest(t);
    drawTile(t);
    // One frame: the server types the text, as a paste when it has several lines, then presses Enter.
    const r = await post(t, { type: 'message', data: text });
    t.sending = false;
    if (r.ok) {
      U.draft(t.key, '');
      if (box.dataset.session === t.key) box.querySelector('textarea').value = '';
    } else t.note = { text: r.lost ? 'Not confirmed. It may have arrived: look at the tile before you send it again.'
      : 'Not sent: ' + (r.err || 'unknown error') + '. Your text is still here.' };
    drawTile(t);
    look();
  }
  async function answer(t, key) {
    if (!t || t.answering) return;
    t.answering = true;
    t.note = null;
    drawTile(t);
    const r = await post(t, /^[1-9]$/.test(key) ? { type: 'keys', data: key } : { type: 'key', data: key });
    t.answering = false;
    tell(t, r.ok ? null : { text: r.lost ? 'Not confirmed: look at the tile before you press it again.' : 'Not sent: ' + r.err });
    look();
  }
  // The state changes a moment after what you sent.
  function look() { [700, 2600].forEach(ms => setTimeout(() => { if (running()) refresh(); }, ms)); }
  const refresh = () => { if (!listLive()) fetchStatus(); };

  // ── choosing a tile ──
  function select(key, quiet) {
    const t = tileOf(key), was = tileOf(selected);
    if (!t) return;
    if (list && !selected) listTop = el('tiled-grid').scrollTop;
    selected = key;
    if (was && was !== t) { if (was.up) newest(was); drawTile(was); }
    layout();
    t.stick = true;
    drawTile(t);
    drawBar();
    paint(t);
    if (quiet) return;
    if (asks(info(key))) box.querySelector('.tile-keys').focus({ preventScroll: true });
    else if (!isTouch()) box.querySelector('textarea').focus({ preventScroll: true });
  }
  function deselect() {
    const t = tileOf(selected);
    selected = null;
    if (!t) return;
    if (t.up) newest(t);
    if (box.parentNode) box.remove();
    delete box.dataset.session;
    layout();
    drawTile(t);
    drawBar();
    if (list) el('tiled-grid').scrollTop = listTop;
    t.el.focus({ preventScroll: true });
  }
  // A session that has no tile gets one, and keeps it.
  function show(key) {
    const s = info(key);
    if (!s) return;
    if (!canTile(s)) { openFull(key); return; }
    if (!tileOf(key)) {
      const t = leastImportant();
      if (t && !list) replace(t, s); else add(s);
      pins.add(key);
      store.set('clanker_tiles_pinned', [...pins]);
      layout();
    }
    drawAll();
    select(key);
  }
  function nextNeedsYou() {
    const all = sessions.filter(needsYou).filter(s => keyOf(s)).sort(byRank).map(keyOf);
    if (all.length) show(all[(all.indexOf(selected) + 1) % all.length]);
  }

  // ── the bar ──
  function drawBar() {
    const n = sessions.filter(s => needsYou(s) && keyOf(s)).length;
    const b = el('tiled-needs');
    b.textContent = n ? n + (n === 1 ? ' needs you' : ' need you') : 'Nobody needs you';
    b.disabled = !n;
    b.classList.toggle('on', n > 0);
    el('tiled-back').classList.toggle('show', list && !!selected);
    el('tiled-count').textContent = String(tiles.length);
    el('tiled-follow').setAttribute('aria-pressed', String(!!follow));
    const rest = list ? [] : sessions.filter(s => keyOf(s) && !tileOf(keyOf(s))).sort(byRank);
    const html = rest.map(s => `<button type="button" class="tiled-chip ${esc(s.state)}" data-key="${esc(keyOf(s))}"
      title="${esc(s.session + ': ' + (needsYou(s) ? 'needs you' : s.state) + (canTile(s) ? '. Show it as a tile' : '. Outside tmux: open its transcript'))}">${esc(s.session)}</button>`).join('');
    const strip = el('tiled-rest');
    if (strip.dataset.html !== html) { strip.dataset.html = html; strip.innerHTML = html; }
  }
  function drawAll() { tiles.forEach(drawTile); drawBar(); el('tiled-empty').classList.toggle('show', !!seen && !tiles.length); }
  function setCount(n) {
    wanted = Math.min(MAX_TILES, Math.max(1, n));
    store.set('clanker_tiles_n', wanted);
    arrange();
    movedAt = 0;                                         // you moved them yourself
  }

  // ── open, close, cover ──
  // Called with every new session list (live.js, updateNotifications).
  function tiledStatus(all) {
    const now = new Map((all || []).filter(s => keyOf(s)).map(s => [keyOf(s), s]));
    if (isOpen && seen && [...now.values()].some(s => needsYou(s) && seen.has(keyOf(s)) && !needsYou(seen.get(keyOf(s))))) U.playChime();
    sessions = [...now.values()];
    if (!isOpen) return;
    seen = now;
    arrange();
  }
  function mode() {
    const g = el('tiled-grid'), was = list;
    list = g.clientWidth < 700;
    if (list && !watchView && typeof IntersectionObserver === 'function') {
      watchView = new IntersectionObserver((es) => {
        for (const e of es) { const t = tiles.find(x => x.el === e.target); if (t) t.visible = e.isIntersecting; }
        refreshConnections();
      }, { root: g, rootMargin: '80px' });
      tiles.forEach(t => watchView.observe(t.el));
    } else if (!list && watchView) {
      watchView.disconnect(); watchView = null;
      tiles.forEach(t => { t.visible = true; });
    }
    return was !== list;
  }
  function openTiledView() {
    if (isOpen) return;
    isOpen = true;
    if (!box) makeBox();
    el('tiled-overlay').classList.add('open');
    U.updateFab();
    fitViewport();
    mode();
    pushed = location.hash !== HASH;
    if (pushed) history.pushState(null, '', HASH);
    if (typeof _lastStatusSessions !== 'undefined' && _lastStatusSessions) tiledStatus(_lastStatusSessions);
    refresh();
    timer = setInterval(tick, TICK_MS);
    if (tiles[0] && !isTouch()) tiles[0].el.focus({ preventScroll: true });
  }
  function closeTiledView() {
    if (!isOpen) return;
    if (selected) deselect();
    isOpen = false;
    clearInterval(timer);
    tiles.slice().forEach(drop);
    if (watchView) { watchView.disconnect(); watchView = null; }
    seen = null; movedAt = 0;
    el('tiled-overlay').classList.remove('open');
    U.updateFab();
    if (location.hash !== HASH) return;
    if (pushed) history.back(); else history.replaceState(null, '', location.pathname + location.search);
  }
  function tick() {
    if (!running()) return;
    refresh();
    arrange();                                           // drops what has been gone for long enough
    for (const t of tiles) if (t.ws && Date.now() - t.heardAt > STALL_MS) { disconnect(t); connect(t); drawTile(t); }
  }
  function openFull(key) { if (typeof openTerminal === 'function') openTerminal(key); }
  // The session in full lies over the wall. The wall waits below as it was, without traffic.
  function onCover() {
    const now = isOpen && el('terminal-overlay').classList.contains('open');
    document.body.classList.toggle('tiles-under', now);
    if (now === covered) return;
    covered = now;
    refreshConnections();
    if (covered || !isOpen) return;
    if ((history.state || {}).spare) history.back();     // live.js left an empty step above the wall
    delete box.dataset.session;                          // the draft may have changed in the full view
    fitViewport(); refresh(); arrange();
  }
  function tiledEscape() {
    if (!selected) return false;
    deselect();
    return true;
  }
  // Keep the box above a phone's keyboard.
  function fitViewport() {
    const vv = window.visualViewport, o = el('tiled-overlay');
    if (!isOpen || !vv) return;
    o.style.top = vv.offsetTop + 'px';
    o.style.height = vv.height + 'px';
    const t = tileOf(selected);
    if (t && t.stick) t.pre.scrollTop = t.pre.scrollHeight;
  }
  function onResize() {
    if (!isOpen || covered) return;
    fitViewport();
    mode();
    arrange();
    layout();
    tiles.forEach(t => { if (t.stick) t.pre.scrollTop = t.pre.scrollHeight; });
  }
  function onBack() {
    if (!isOpen || location.hash === HASH || location.hash.startsWith('#s=')) return;
    const inFull = covered, inTile = list && selected;
    if (inFull && typeof closeTerminal === 'function') closeTerminal();
    else if (inTile) deselect();
    else { closeTiledView(); return; }
    history.pushState(null, '', HASH);
  }
  function onKey(e) {
    const t = tiles.find(x => x.el === e.target);
    if (!t || e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.key === 'Enter') { e.preventDefault(); if (!e.repeat) select(t.key); return; }
    const c = list ? 1 : columnsFor(tiles.length, el('tiled-grid').clientWidth, el('tiled-grid').clientHeight);
    const step = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -c, ArrowDown: c }[e.key];
    if (!step) return;
    e.preventDefault();
    const at = tiles.indexOf(t), last = tiles.length - 1;
    const to = at + step > last && Math.floor(at / c) < Math.floor(last / c) ? last : at + step;
    if (tiles[to]) tiles[to].el.focus();
  }

  if (el('tiled-overlay') && window.addEventListener) {
    el('tiled-grid').addEventListener('keydown', onKey);
    el('tiled-needs').addEventListener('click', nextNeedsYou);
    el('tiled-back').addEventListener('click', deselect);
    el('tiled-fewer').addEventListener('click', () => setCount(tiles.length - 1));
    el('tiled-more').addEventListener('click', () => setCount(tiles.length + 1));
    el('tiled-follow').addEventListener('click', () => { follow = !follow; store.set('clanker_tiles_follow', follow); arrange(); drawBar(); });
    el('tiled-rest').addEventListener('click', (e) => { const b = e.target.closest('[data-key]'); if (b) show(b.dataset.key); });
    document.addEventListener('visibilitychange', () => { if (isOpen) { refreshConnections(); tick(); } });
    window.addEventListener('resize', onResize);
    window.addEventListener('popstate', onBack);
    if (window.visualViewport) ['resize', 'scroll'].forEach(n => window.visualViewport.addEventListener(n, fitViewport));
    if (typeof MutationObserver === 'function') {
      new MutationObserver(onCover).observe(el('terminal-overlay'), { attributes: true, attributeFilter: ['class'] });
    }
    if (location.hash === HASH) window.addEventListener('load', openTiledView);
  }

  Object.assign(root, { openTiledView, closeTiledView, tiledStatus, tiledEscape });
  root.ClankerTiles = { columnsFor, has: (key) => isOpen && !covered && !!tileOf(key) };
})(typeof window !== 'undefined' ? window : null);
