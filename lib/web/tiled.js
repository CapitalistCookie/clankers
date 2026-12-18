// tiled.js — Tiled multi-session monitor & interactive xterm view.
// Supports both `cc` and `agy` sessions, balanced Grid math (2x2 for 4 panes),
// leak-free Focus layout, dead-tile pruning, JSON control-frame filtering,
// ?cols=&rows= initial PTY sizing, keepalive pings, and shared AudioContext chime.
(function (root) {
  'use strict';

  let tiledActive = false;
  let tiledTerminals = {};
  let tileXtermPending = new Set();
  let tiledInterval = null;
  let prevTiledStates = {};
  let tiledSelectedSessions = new Set();
  let tiledLayout = 'grid';
  let allSessions = [];

  function esc(s) {
    if (typeof ClankerUtils !== 'undefined' && ClankerUtils.escapeHtml) return ClankerUtils.escapeHtml(s);
    if (s == null) return '';
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function escJs(s) {
    if (typeof ClankerUtils !== 'undefined' && ClankerUtils.escapeJsSingle) return ClankerUtils.escapeJsSingle(s);
    return esc(s);
  }
  function _updateFab() {
    if (typeof ClankerUtils !== 'undefined' && ClankerUtils.updateFab) ClankerUtils.updateFab();
    else if (typeof updateFab === 'function') updateFab();
  }
  function _playChime() {
    if (typeof ClankerUtils !== 'undefined' && ClankerUtils.playChime) ClankerUtils.playChime();
  }
  function _ensureXterm() {
    if (typeof ClankerUtils !== 'undefined' && ClankerUtils.ensureXterm) return ClankerUtils.ensureXterm();
    if (typeof ensureXterm === 'function') return ensureXterm();
    return Promise.reject(new Error('ensureXterm unavailable'));
  }
  function _theme() {
    return (typeof ClankerUtils !== 'undefined' && ClankerUtils.XTERM_THEME) || (typeof XTERM_THEME !== 'undefined' ? XTERM_THEME : {});
  }
  function _filterHover(data, state) {
    if (typeof ClankerUtils !== 'undefined' && ClankerUtils.filterPtyHover) {
      return ClankerUtils.filterPtyHover(data, state);
    }
    return data;
  }

  function closeTilePicker() {
    const tp = document.getElementById('tile-picker');
    if (tp) tp.classList.remove('open');
    _updateFab();
  }

  function openTiledView() {
    const tp = document.getElementById('tile-picker');
    if (tp) tp.classList.add('open');
    _updateFab();
    fetch('/api/status').then(r => r.json()).then(data => {
      const sortFn = typeof favStateSort === 'function' ? favStateSort : (a, b) => a.session.localeCompare(b.session);
      allSessions = (data.sessions || [])
        .filter(s => (s.command === 'claude' || s.agent === 'agy') && s.target)
        .sort(sortFn);
      let saved = [];
      try { saved = JSON.parse(localStorage.getItem('clanker_tiled_sessions') || '[]'); } catch (e) {}
      const list = document.getElementById('picker-list');
      if (!list) return;
      list.innerHTML = allSessions.map(s => {
        const checked = saved.length === 0 || saved.includes(s.session) ? 'checked' : '';
        const star = typeof favStar === 'function' ? favStar(s.session) : '';
        const agentTag = s.agent === 'agy' ? '<span class="s-chip agent-agy">agy</span>' : '';
        return `<label class="picker-item"><input type="checkbox" value="${esc(s.session)}" ${checked}>
          ${star}
          <span class="picker-name">${esc(s.session)}</span>
          ${agentTag}
          <span class="picker-badge ${esc(s.state)}">${esc(s.state)}</span></label>`;
      }).join('') || '<div class="no-data">No active sessions with panes</div>';
    }).catch(() => {});
  }

  function launchTiledView() {
    const selected = Array.from(document.querySelectorAll('#picker-list input:checked')).map(c => c.value);
    try { localStorage.setItem('clanker_tiled_sessions', JSON.stringify(selected)); } catch (e) {}
    const tp = document.getElementById('tile-picker');
    if (tp) tp.classList.remove('open');
    tiledActive = true;
    tiledSelectedSessions = new Set(selected);
    const ov = document.getElementById('tiled-overlay');
    if (ov) ov.classList.add('open');
    _updateFab();
    const grid = document.getElementById('tiled-grid');
    if (grid) grid.innerHTML = '';
    tiledLayout = localStorage.getItem('clanker_tile_layout_mode') || 'grid';
    updateLayoutButtons();
    fetchTiledPanes();
    if (tiledInterval) clearInterval(tiledInterval);
    tiledInterval = setInterval(() => { if (!document.hidden && tiledActive) fetchTiledPanes(); }, 2000);
  }

  function closeTiledView() {
    tiledActive = false;
    const ov = document.getElementById('tiled-overlay');
    if (ov) ov.classList.remove('open');
    _updateFab();
    if (tiledInterval) { clearInterval(tiledInterval); tiledInterval = null; }
    Object.keys(tiledTerminals).forEach(s => disconnectTile(s));
    tiledTerminals = {};
    tileXtermPending.clear();
    prevTiledStates = {};
  }

  async function fetchTiledPanes() {
    try {
      const sel = [...tiledSelectedSessions];
      const q = sel.length ? ('?sessions=' + sel.map(encodeURIComponent).join(',')) : '';
      const r = await fetch('/api/panes' + q);
      if (!r.ok) return;
      const panes = await r.json();
      allSessions = Array.isArray(panes) ? panes : [];
      renderTiles(allSessions);
    } catch (e) {}
  }

  function _tileOptionsHtml(selectedSession) {
    return allSessions.map(s => {
      const suffix = s.agent === 'agy' ? ' (agy)' : '';
      return `<option value="${esc(s.session)}" ${s.session === selectedSession ? 'selected' : ''}>${esc(s.session)}${suffix} [${esc(s.state)}]</option>`;
    }).join('');
  }

  function _monitorText(p) {
    if (p.content) return p.content;
    if (p.agent === 'agy') {
      const where = p.host ? ' on @' + p.host : '';
      const sub = p.substate ? ' (' + p.substate + ')' : '';
      return 'agy session' + where + ' · ' + (p.state || 'idle') + sub + '\nClick "connect" to attach interactive terminal.';
    }
    return '';
  }

  function renderTiles(panes) {
    const grid = document.getElementById('tiled-grid');
    if (!grid) return;
    const liveByName = new Map(panes.map(p => [p.session, p]));

    // Prune dead tiles (sessions that closed or disappeared from /api/panes)
    const existingTiles = Array.from(grid.querySelectorAll('.tile'));
    existingTiles.forEach(tile => {
      const sess = tile.dataset.session;
      if (!sess || !liveByName.has(sess) || !tiledSelectedSessions.has(sess)) {
        disconnectTile(sess);
        tile.remove();
        delete prevTiledStates[sess];
        tiledSelectedSessions.delete(sess);
      }
    });

    const filtered = panes.filter(p => tiledSelectedSessions.has(p.session));
    filtered.forEach(p => {
      let tile = document.getElementById('tile-' + p.session);
      if (!tile) {
        tile = document.createElement('div');
        tile.id = 'tile-' + p.session;
        tile.className = 'tile';
        tile.dataset.session = p.session;
        tile.innerHTML = buildTileHTML(p);
        grid.appendChild(tile);
      }
      const badge = tile.querySelector('.tile-badge');
      if (badge) { badge.className = 'tile-badge ' + esc(p.state); badge.textContent = p.state; }
      const prev = prevTiledStates[p.session];
      if ((p.state === 'waiting' || p.state === 'done') && prev === 'working') {
        tile.classList.add('flash');
        _playChime();
        const notifsOk = typeof browserNotifsEnabled === 'function' ? browserNotifsEnabled() : true;
        if (notifsOk && 'Notification' in window && Notification.permission === 'granted') {
          new Notification(p.session + (p.state === 'done' ? ' is done' : ' needs you'), {
            tag: 'tile-' + p.session, renotify: true,
          });
        }
      } else if (p.state === 'working') {
        tile.classList.remove('flash');
      }
      prevTiledStates[p.session] = p.state;

      if (!tiledTerminals[p.session]) {
        const pre = tile.querySelector('.tile-monitor');
        if (pre) pre.textContent = _monitorText(p);
      }
      const btn = tile.querySelector('.tile-connect');
      if (btn) btn.textContent = tiledTerminals[p.session] ? 'disconnect' : 'connect';

      // Keep dropdown session list fresh (unless user currently has it focused)
      const sel = tile.querySelector('.tile-select');
      if (sel && document.activeElement !== sel) {
        const optsHtml = _tileOptionsHtml(p.session);
        if (sel.dataset.optsKey !== optsHtml) {
          sel.innerHTML = optsHtml;
          sel.dataset.optsKey = optsHtml;
        }
        if (sel.value !== p.session) sel.value = p.session;
      }
    });

    if (grid.querySelectorAll('.tile').length > 0) applyLayout(tiledLayout);
    Object.values(tiledTerminals).forEach(t => {
      try { if (t.fitAddon) t.fitAddon.fit(); } catch (e) {}
    });
  }

  function buildTileHTML(p) {
    const opts = _tileOptionsHtml(p.session);
    const agyTag = p.agent === 'agy' ? '<span class="s-chip agent-agy">agy</span>' : '';
    return `<div class="tile-header">
        <select class="tile-select" onchange="switchTileSession('${escJs(p.session)}', this.value, this)" onmousedown="event.stopPropagation()">${opts}</select>
        ${agyTag}
        <span class="tile-badge ${esc(p.state)}">${esc(p.state)}</span>
        <button type="button" class="tile-connect" onclick="toggleTileTerminal('${escJs(p.session)}')">connect</button>
      </div>
      <div class="tile-body" id="tile-body-${esc(p.session)}">
        <pre class="tile-monitor">${esc(_monitorText(p))}</pre>
      </div>`;
  }

  function setLayout(mode) {
    tiledLayout = mode;
    try { localStorage.setItem('clanker_tile_layout_mode', mode); } catch (e) {}
    updateLayoutButtons();
    applyLayout(mode);
    setTimeout(() => {
      Object.values(tiledTerminals).forEach(t => { try { if (t.fitAddon) t.fitAddon.fit(); } catch (e) {} });
    }, 100);
  }

  function updateLayoutButtons() {
    document.querySelectorAll('.layout-btn').forEach(b => {
      b.classList.toggle('active', b.dataset.layout === tiledLayout);
    });
  }

  // Compute balanced Grid columns: 4 panes -> 2x2 (not 3x2!).
  function computeGridDims(n) {
    const cols = Math.max(1, Math.ceil(Math.sqrt(n)));
    const rows = Math.max(1, Math.ceil(n / cols));
    return { cols, rows };
  }

  function applyLayout(mode) {
    const grid = document.getElementById('tiled-grid');
    if (!grid) return;

    // Pull tiles back out of any existing .focus-strip and remove stale strips
    // (fixes the 2s .focus-strip DOM leak bug!).
    const oldStrips = Array.from(grid.querySelectorAll('.focus-strip'));
    oldStrips.forEach(strip => {
      Array.from(strip.children).forEach(ch => grid.appendChild(ch));
      strip.remove();
    });

    const tiles = Array.from(grid.querySelectorAll('.tile'));
    if (!tiles.length) return;
    const n = tiles.length;
    const gap = 2;

    tiles.forEach(t => { t.style.cssText = ''; });

    switch (mode) {
      case 'grid': {
        const dims = computeGridDims(n);
        grid.style.display = 'grid';
        grid.style.gridTemplateColumns = `repeat(${dims.cols}, 1fr)`;
        grid.style.gridTemplateRows = `repeat(${dims.rows}, 1fr)`;
        grid.style.gap = gap + 'px';
        tiles.forEach(t => { t.style.minHeight = '0'; t.style.minWidth = '0'; });
        break;
      }
      case 'master': {
        grid.style.display = 'grid';
        grid.style.gap = gap + 'px';
        if (n === 1) {
          grid.style.gridTemplateColumns = '1fr';
          grid.style.gridTemplateRows = '1fr';
        } else {
          grid.style.gridTemplateColumns = '3fr 2fr';
          grid.style.gridTemplateRows = `repeat(${n - 1}, 1fr)`;
          tiles[0].style.gridRow = `1 / ${n}`;
        }
        tiles.forEach(t => { t.style.minHeight = '0'; t.style.minWidth = '0'; });
        break;
      }
      case 'columns': {
        grid.style.display = 'grid';
        grid.style.gridTemplateColumns = `repeat(${n}, 1fr)`;
        grid.style.gridTemplateRows = '1fr';
        grid.style.gap = gap + 'px';
        tiles.forEach(t => { t.style.minHeight = '0'; t.style.minWidth = '0'; });
        break;
      }
      case 'rows': {
        grid.style.display = 'grid';
        grid.style.gridTemplateColumns = '1fr';
        grid.style.gridTemplateRows = `repeat(${n}, 1fr)`;
        grid.style.gap = gap + 'px';
        tiles.forEach(t => { t.style.minHeight = '0'; t.style.minWidth = '0'; });
        break;
      }
      case 'focus': {
        grid.style.display = 'grid';
        grid.style.gap = gap + 'px';
        if (n === 1) {
          grid.style.gridTemplateColumns = '1fr';
          grid.style.gridTemplateRows = '1fr';
        } else {
          grid.style.gridTemplateColumns = '1fr';
          grid.style.gridTemplateRows = '1fr 120px';
          tiles[0].style.gridColumn = '1';
          tiles[0].style.gridRow = '1';
          tiles[0].style.minHeight = '0';
          tiles[0].style.minWidth = '0';
          const sub = document.createElement('div');
          sub.className = 'focus-strip';
          sub.style.cssText = `display:flex;gap:${gap}px;grid-column:1;grid-row:2;overflow-x:auto;`;
          tiles.slice(1).forEach(t => {
            t.style.minWidth = '250px';
            t.style.minHeight = '0';
            t.style.flex = '1';
            sub.appendChild(t);
          });
          grid.appendChild(sub);
        }
        break;
      }
    }
  }

  function switchTileSession(oldSession, newSession, selectEl) {
    if (oldSession === newSession) return;
    disconnectTile(oldSession);
    const tile = document.getElementById('tile-' + oldSession);
    if (!tile) return;

    tile.id = 'tile-' + newSession;
    tile.dataset.session = newSession;
    const body = tile.querySelector('.tile-body');
    if (body) { body.id = 'tile-body-' + newSession; body.innerHTML = '<pre class="tile-monitor">Loading…</pre>'; }
    const btn = tile.querySelector('.tile-connect');
    if (btn) btn.setAttribute('onclick', "toggleTileTerminal('" + escJs(newSession) + "')");
    if (selectEl) selectEl.setAttribute('onchange', "switchTileSession('" + escJs(newSession) + "', this.value, this)");
    tiledSelectedSessions.delete(oldSession);
    tiledSelectedSessions.add(newSession);
  }

  function toggleTileTerminal(session) {
    tiledTerminals[session] ? disconnectTile(session) : connectTile(session);
  }

  function connectTile(session) {
    const body = document.getElementById('tile-body-' + session);
    if (!body || tiledTerminals[session] || tileXtermPending.has(session)) return;
    tileXtermPending.add(session);
    body.innerHTML = '<pre class="tile-monitor">loading terminal…</pre>';
    _ensureXterm().then(() => {
      tileXtermPending.delete(session);
      const body2 = document.getElementById('tile-body-' + session);
      if (!body2 || tiledTerminals[session] || !tiledActive) return;
      body2.innerHTML = '';

      const term = new Terminal({
        theme: _theme(),
        fontFamily: 'JetBrains Mono, ui-monospace, monospace',
        fontSize: 11,
        cursorBlink: false,
        scrollback: 2000,
        allowProposedApi: true,
      });
      const fitAddon = new FitAddon.FitAddon();
      term.loadAddon(fitAddon);
      term.open(body2);
      try {
        const gl = new WebglAddon.WebglAddon();
        gl.onContextLoss(() => { try { gl.dispose(); } catch (e) {} });
        term.loadAddon(gl);
      } catch (e) {}
      try { fitAddon.fit(); } catch (e) {}

      const cols = Math.max(20, term.cols || 80);
      const rows = Math.max(10, term.rows || 24);
      const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
      const ws = new WebSocket(`${proto}//${location.host}/ws/terminal/${encodeURIComponent(session)}?cols=${cols}&rows=${rows}`);
      ws.binaryType = 'arraybuffer';

      const kaTimer = setInterval(() => {
        if (document.hidden) return;
        if (ws.readyState === WebSocket.OPEN) {
          try { ws.send(JSON.stringify({ type: 'ping' })); } catch (e) {}
        } else {
          clearInterval(kaTimer);
        }
      }, 25000);

      function sendResize() {
        if (ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: 'resize', cols: term.cols, rows: term.rows }));
        }
      }

      ws.onopen = () => {
        const tile = document.getElementById('tile-' + session);
        const btn = tile && tile.querySelector('.tile-connect');
        if (btn) btn.textContent = 'disconnect';
        try { fitAddon.fit(); } catch (e) {}
        sendResize();
      };
      ws.onmessage = (e) => {
        // Text frames are JSON control messages (hb / meta / ack / pong) —
        // NEVER write them raw into xterm!
        if (typeof e.data === 'string') return;
        term.write(new Uint8Array(e.data));
      };
      ws.onclose = () => {
        clearInterval(kaTimer);
        const tile = document.getElementById('tile-' + session);
        const btn = tile && tile.querySelector('.tile-connect');
        if (btn) btn.textContent = 'connect';
      };

      const hoverState = { lastHoverAt: 0 };
      term.onData(d => {
        if (ws.readyState !== WebSocket.OPEN) return;
        const filtered = _filterHover(d, hoverState);
        if (filtered) ws.send(JSON.stringify({ type: 'input', data: filtered }));
      });
      term.onResize(() => sendResize());

      tiledTerminals[session] = { ws, term, fitAddon, kaTimer };
    }).catch(() => {
      tileXtermPending.delete(session);
      const body2 = document.getElementById('tile-body-' + session);
      if (body2) body2.innerHTML = '<pre class="tile-monitor">terminal failed to load</pre>';
    });
  }

  function disconnectTile(session) {
    const t = tiledTerminals[session];
    if (!t) return;
    if (t.kaTimer) clearInterval(t.kaTimer);
    if (t.ws && t.ws.readyState <= 1) { try { t.ws.close(); } catch (e) {} }
    if (t.term) { try { t.term.dispose(); } catch (e) {} }
    delete tiledTerminals[session];
    const body = document.getElementById('tile-body-' + session);
    if (body) body.innerHTML = '<pre class="tile-monitor">Disconnected</pre>';
    const tile = document.getElementById('tile-' + session);
    const btn = tile && tile.querySelector('.tile-connect');
    if (btn) btn.textContent = 'connect';
  }

  async function connectAllTiles() {
    for (const tile of document.querySelectorAll('.tile')) {
      const session = tile.dataset.session;
      if (session && !tiledTerminals[session]) {
        connectTile(session);
        await new Promise(r => setTimeout(r, 600));
      }
    }
  }

  function disconnectAllTiles() {
    Object.keys(tiledTerminals).forEach(s => disconnectTile(s));
  }

  if (typeof ClankerUtils !== 'undefined' && ClankerUtils.bindBackdropDismiss) {
    ClankerUtils.bindBackdropDismiss('tile-picker', closeTilePicker);
  }

  if (root) {
    root.openTiledView = openTiledView;
    root.closeTilePicker = closeTilePicker;
    root.launchTiledView = launchTiledView;
    root.closeTiledView = closeTiledView;
    root.fetchTiledPanes = fetchTiledPanes;
    root.renderTiles = renderTiles;
    root.setLayout = setLayout;
    root.applyLayout = applyLayout;
    root.computeGridDims = computeGridDims;
    root.switchTileSession = switchTileSession;
    root.toggleTileTerminal = toggleTileTerminal;
    root.connectTile = connectTile;
    root.disconnectTile = disconnectTile;
    root.connectAllTiles = connectAllTiles;
    root.disconnectAllTiles = disconnectAllTiles;
  }
})(typeof window !== 'undefined' ? window : null);
