// utils.js — Shared pure helpers, lazy vendor loaders, ANSI renderer,
// reusable AudioContext chime, and central modal/Escape stack.
// Classic script (no ES import/export) so node --check passes without package.json
// and <script defer> preserves exact load order.
(function (root) {
  'use strict';

  // ── Pure HTML & attribute escaping (safe in browsers and Node VM sandboxes) ──
  function escapeHtml(s) {
    if (s == null) return '';
    return String(s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  // Safe inside single-quoted JS string literals placed inside double-quoted
  // HTML attributes (e.g. onclick="openTerminal('...')" — plain identifiers
  // like 'orch-MS-9' stay literal while quotes/tags/backslashes are neutralized).
  function escapeJsSingle(s) {
    if (s == null) return '';
    return String(s)
      .replace(/\\/g, '\\\\')
      .replace(/'/g, '\\x27')
      .replace(/"/g, '&quot;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/&/g, '&amp;')
      .replace(/\r/g, '\\r')
      .replace(/\n/g, '\\n');
  }

  // ── Lazy vendor asset loaders (cached singletons with failure retry) ──
  const _cssLoaded = {};
  function ensureCss(href, id) {
    if (typeof document === 'undefined') return Promise.resolve();
    if (id && document.getElementById(id)) return Promise.resolve();
    if (_cssLoaded[href]) return _cssLoaded[href];
    const p = new Promise((resolve) => {
      const link = document.createElement('link');
      link.rel = 'stylesheet';
      link.href = href;
      if (id) link.id = id;
      link.onload = () => resolve();
      link.onerror = () => resolve(); // CSS fail is non-fatal
      document.head.appendChild(link);
    });
    _cssLoaded[href] = p;
    return p;
  }

  const _scriptPromises = {};
  function ensureScript(src) {
    if (typeof document === 'undefined') return Promise.resolve();
    if (_scriptPromises[src]) return _scriptPromises[src];
    const p = new Promise((resolve, reject) => {
      const s = document.createElement('script');
      s.src = src;
      s.async = false;
      s.onload = () => resolve();
      s.onerror = () => {
        delete _scriptPromises[src];
        reject(new Error('failed to load ' + src));
      };
      document.head.appendChild(s);
    });
    _scriptPromises[src] = p;
    return p;
  }

  let _xtermPromise = null;
  function ensureXterm() {
    if (typeof window !== 'undefined' && window.Terminal && window.FitAddon &&
        window.WebglAddon && window.WebLinksAddon) {
      ensureCss('/vendor/xterm.min.css', 'vendor-xterm-css');
      return Promise.resolve();
    }
    if (_xtermPromise) return _xtermPromise;
    ensureCss('/vendor/xterm.min.css', 'vendor-xterm-css');
    const p = ensureScript('/vendor/xterm.min.js')
      .then(() => ensureScript('/vendor/addon-fit.min.js'))
      .then(() => ensureScript('/vendor/addon-web-links.min.js'))
      .then(() => ensureScript('/vendor/addon-webgl.min.js'))
      .then(() => {
        if (typeof window !== 'undefined' && !window.Terminal) {
          throw new Error('xterm failed to initialize');
        }
      });
    p.catch(() => { if (_xtermPromise === p) _xtermPromise = null; });
    _xtermPromise = p;
    return p;
  }

  let _markedPromise = null;
  function ensureMarked() {
    if (typeof window !== 'undefined' && window.marked && window.DOMPurify) {
      return Promise.resolve();
    }
    if (_markedPromise) return _markedPromise;
    const p = ensureScript('/vendor/marked.min.js')
      .then(() => ensureScript('/vendor/purify.min.js'));
    p.catch(() => { if (_markedPromise === p) _markedPromise = null; });
    _markedPromise = p;
    return p;
  }

  // ── Shared AudioContext chime (reused singleton; never leaks AudioContext) ──
  let _audioCtx = null;
  function playChime() {
    try {
      const AC = typeof window !== 'undefined' &&
        (window.AudioContext || window.webkitAudioContext);
      if (!AC) return;
      if (!_audioCtx || _audioCtx.state === 'closed') _audioCtx = new AC();
      if (_audioCtx.state === 'suspended' && _audioCtx.resume) {
        _audioCtx.resume().catch(() => {});
      }
      const now = _audioCtx.currentTime;
      const osc = _audioCtx.createOscillator();
      const gain = _audioCtx.createGain();
      osc.connect(gain);
      gain.connect(_audioCtx.destination);
      osc.frequency.setValueAtTime(880, now);
      osc.frequency.setValueAtTime(1100, now + 0.1);
      gain.gain.setValueAtTime(0.25, now);
      gain.gain.exponentialRampToValueAtTime(0.001, now + 0.3);
      osc.start(now);
      osc.stop(now + 0.3);
      osc.onended = () => {
        try { osc.disconnect(); gain.disconnect(); } catch (e) {}
      };
    } catch (e) {}
  }

  // ── Shared Xterm Theme & ANSI Renderer ──
  // The colours come from the palette on the server (lib/palette.py): --ansi-0 to --ansi-15.
  function xtermTheme() {
    const css = getComputedStyle(document.documentElement);
    const theme = {};
    const take = (key, name) => { const v = css.getPropertyValue('--ansi-' + name).trim(); if (v) theme[key] = v; };
    ['background', 'foreground', 'cursor'].forEach(k => take(k, k));
    ['black', 'red', 'green', 'yellow', 'blue', 'magenta', 'cyan', 'white'].forEach((c, i) => {
      take(c, i);
      take('bright' + c[0].toUpperCase() + c.slice(1), i + 8);
    });
    return theme;
  }

  function color256(n) {
    if (n < 16) return 'var(--ansi-' + n + ')';
    if (n < 232) {
      const level = (v) => (v ? 55 + v * 40 : 0);        // the steps of xterm's colour cube
      const i = n - 16;
      return 'rgb(' + level(Math.floor(i / 36)) + ',' + level(Math.floor((i % 36) / 6)) + ',' + level(i % 6) + ')';
    }
    const v = (n - 232) * 10 + 8;
    return 'rgb(' + v + ',' + v + ',' + v + ')';
  }

  const ANSI_COLORS = {}, ANSI_BG_COLORS = {};
  for (let i = 0; i < 16; i++) {
    ANSI_COLORS[(i < 8 ? 30 : 82) + i] = color256(i);
    ANSI_BG_COLORS[(i < 8 ? 40 : 92) + i] = color256(i);
  }

  // a terminal link (OSC 8) and any other OSC: its text stays, the code goes
  const OSC_RE = /\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/g;
  // `from`: the colours and styles that are on where the text begins. They come back as `.end`.
  const PLAIN = { fg: null, bg: null, bold: false, italic: false, underline: false, dim: false };
  function parseAnsiToSegments(text, from) {
    const segments = [];
    let { fg, bg, bold, italic, underline, dim } = from || PLAIN;
    const parts = String(text || '').replace(OSC_RE, '').split('\u001b[');
    if (parts[0]) {
      segments.push({ text: parts[0], fg, bg, bold, italic, underline, dim });
    }
    for (let i = 1; i < parts.length; i++) {
      const termMatch = parts[i].match(/^([0-9;]*)([A-Za-z])/);
      if (!termMatch) {
        segments.push({ text: parts[i], fg, bg, bold, italic, underline, dim });
        continue;
      }
      if (termMatch[2] !== 'm') {
        const rest = parts[i].substring(termMatch[0].length);
        if (rest) segments.push({ text: rest, fg, bg, bold, italic, underline, dim });
        continue;
      }
      const mIdx = termMatch[0].length - 1;
      const codes = parts[i].substring(0, mIdx).split(';');
      const rest = parts[i].substring(mIdx + 1);
      for (let j = 0; j < codes.length; j++) {
        const c = codes[j];
        if (c === '0' || c === '') { fg = null; bg = null; bold = false; italic = false; underline = false; dim = false; }
        else if (c === '1') bold = true;
        else if (c === '2') dim = true;
        else if (c === '3') italic = true;
        else if (c === '4') underline = true;
        else if (c === '22') { bold = false; dim = false; }
        else if (c === '23') italic = false;
        else if (c === '24') underline = false;
        else if (c === '39') fg = null;
        else if (c === '49') bg = null;
        else if (ANSI_COLORS[c]) fg = ANSI_COLORS[c];
        else if (ANSI_BG_COLORS[c]) bg = ANSI_BG_COLORS[c];
        else if (c === '38' && codes[j + 1] === '5') { fg = color256(parseInt(codes[j + 2], 10)); j += 2; }
        else if (c === '48' && codes[j + 1] === '5') { bg = color256(parseInt(codes[j + 2], 10)); j += 2; }
        else if (c === '38' && codes[j + 1] === '2') { fg = 'rgb(' + codes[j + 2] + ',' + codes[j + 3] + ',' + codes[j + 4] + ')'; j += 4; }
        else if (c === '48' && codes[j + 1] === '2') { bg = 'rgb(' + codes[j + 2] + ',' + codes[j + 3] + ',' + codes[j + 4] + ')'; j += 4; }
      }
      if (rest) segments.push({ text: rest, fg, bg, bold, italic, underline, dim });
    }
    segments.end = { fg, bg, bold, italic, underline, dim };
    return segments;
  }

  function segmentsToHTML(segments) {
    let html = '';
    for (const seg of segments) {
      if (!seg.text) continue;
      let style = '';
      if (seg.fg) style += 'color:' + seg.fg + ';';
      if (seg.bg) style += 'background:' + seg.bg + ';';
      if (seg.bold) style += 'font-weight:700;';
      if (seg.dim) style += 'opacity:0.65;';
      if (seg.italic) style += 'font-style:italic;';
      if (seg.underline) style += 'text-decoration:underline;';
      const escaped = escapeHtml(seg.text);
      html += style ? '<span style="' + style + '">' + escaped + '</span>' : escaped;
    }
    return html;
  }
  function renderAnsiToHTML(ansiText) { return segmentsToHTML(parseAnsiToSegments(ansiText)); }

  const RULE_CHARS = new Set([
    '─','━','│','┃','┄','┅','┆','┇',
    '┈','┉','┊','┋','═','║','╌','╍',
    '╭','╮','╯','╰','╱','╴','╶','╸','╺',
    '├','┤','┬','┴','┼','▀','▁','▔',
    '-','—','–','_','=','·','⎯','•',
  ]);

  function isRuleLine(visible) {
    const t = (visible || '').trim();
    if (t.length < 10) return false;
    let rule = 0, other = 0;
    for (const ch of t) {
      if (ch === ' ') continue;
      if (RULE_CHARS.has(ch)) rule++;
      else other++;
    }
    return rule >= 8 && other <= Math.max(2, rule * 0.12);
  }

  const TODO_ROW_RE = /^\s*(?:⎿\s*)?[☐☒☑◻◼✓✔]/;
  const TODO_TRAILER_RE = /^\s*(?:…|\.{3})?\s*\+\d+\s+completed\b/;

  // One line of a screen. `memo` has the lines of the screen before it: most of them come again.
  function screenLine(line, from, memo, next) {
    const key = JSON.stringify(from) + line;
    let r = next.get(key) || memo.get(key);
    if (!r) {
      const segs = parseAnsiToSegments(line, from);
      let visible = '';
      for (const s of segs) visible += s.text;
      r = { visible, inner: segmentsToHTML(segs), cls: isRuleLine(visible) ? 'tline rule' : 'tline', end: segs.end };
    }
    next.set(key, r);
    return r;
  }

  // `whole`: leave no row out (somebody types into this screen). `row`: its place on the screen.
  // `memo`: an object that the caller keeps for this screen.
  function renderAnsiToLineList(ansiText, hideTodos, whole, memo) {
    const before = (memo && memo.lines) || new Map(), next = new Map();
    let state = PLAIN;
    const rows = String(ansiText || '').replace(OSC_RE, '').split('\n').map(line => {
      const r = screenLine(line, state, before, next);
      state = r.end;
      return { visible: r.visible, inner: r.inner, cls: r.cls };
    });
    if (memo) memo.lines = next;

    let ruleBot = -1, ruleTop = -1;
    for (let i = rows.length - 1; i >= 0; i--) {
      if (rows[i].cls.indexOf('rule') < 0) continue;
      if (ruleBot < 0) ruleBot = i;
      else { ruleTop = i; break; }
    }
    const tuiBottom = ruleBot >= 0 && ruleTop >= 0 && (ruleBot - ruleTop) <= 8 &&
                      (rows.length - 1 - ruleBot) <= 16;

    const skip = new Set();
    let todoSummaryAt = -1, todoCount = 0;
    const collapseTodos = hideTodos === undefined
      ? (typeof window !== 'undefined' && !!window.todosHidden)
      : !!hideTodos;

    if (tuiBottom && !whole) {
      const foot = [];
      for (let i = ruleBot + 1; i < rows.length; i++) {
        if (rows[i].visible.trim()) foot.push(i);
      }
      // the options of a question form are no status bar: each one stays
      if (foot.length > 0 && foot.length <= 5 && !foot.some(i => /^\s*(?:[❯›>]\s*)?\d+[.)]\s/.test(rows[i].visible))) {
        for (let i = ruleBot + 1; i < rows.length; i++) {
          if (!rows[i].visible.trim()) { skip.add(i); continue; }
          if (foot.indexOf(i) < 3) rows[i].cls += ' tfoot';
          else skip.add(i);
        }
      }
      if (collapseTodos) {
        let i = ruleTop - 1;
        while (i >= 0 && !rows[i].visible.trim()) i--;
        const end = i;
        let t = 0;
        while (i >= 0 && t < 2 && TODO_TRAILER_RE.test(rows[i].visible)) { i--; t++; }
        while (i >= 0 && TODO_ROW_RE.test(rows[i].visible)) { todoCount++; i--; }
        if (!todoCount) {                    // agy: its "1/3 steps" line stays, the steps below it go
          while (i >= 0 && /^\s{2,}\S/.test(rows[i].visible)) i--;
          todoCount = i >= 0 && /\b\d+\/\d+ steps\b/.test(rows[i].visible) ? end - i : 0;
        }
        if (todoCount > 0) {
          for (let k = i + 1; k <= end; k++) skip.add(k);
          todoSummaryAt = end;
        }
      }
    }

    const out = [];
    for (let i = 0; i < rows.length; i++) {
      if (skip.has(i)) {
        if (i === todoSummaryAt) {
          out.push({
            cls: 'tline todo-sum', row: i,
            inner: '☐ ' + todoCount + ' todo' + (todoCount > 1 ? 's' : '') + ' hidden · hold esc',
          });
        }
        continue;
      }
      out.push({ cls: rows[i].cls, row: i, inner: rows[i].inner || '&nbsp;' });
    }
    return out;
  }

  // The text of a screen from a frame of /ws/view: `data`, or `d`, made from the screen before it
  // (lib/serve.py screen_delta): a text is a new line, [first, n] are lines that were there.
  function screenOf(before, frame) {
    if (!frame.d) return frame.data || '';
    const was = before.split('\n');
    return [].concat(...frame.d.map(x => (typeof x === 'string' ? x : was.slice(x[0], x[0] + x[1])))).join('\n');
  }

  // Makes the children of `box` the lines `list`; `was`: the keys of the lines that it has. Returns the new
  // keys. A line that only moved keeps its node: a screen that goes up by one line gets one new node.
  function patchLines(box, was, list) {
    const keys = list.map(l => l.cls + '|' + l.inner);
    let old = 0, at = box.firstElementChild;
    const drop = () => { const n = at; at = at.nextElementSibling; box.removeChild(n); old++; };
    keys.forEach((key, i) => {
      if (was[old] !== key && list[i].inner !== '&nbsp;') {
        for (let n = was.indexOf(key, old) - old; n > 0; n--) drop();
      }
      if (at && was[old] === key) { at = at.nextElementSibling; old++; return; }
      const div = document.createElement('div');
      div.className = list[i].cls;
      div.innerHTML = list[i].inner;
      box.insertBefore(div, at);
    });
    while (at) drop();
    return keys;
  }

  function renderAnsiToLines(ansiText, hideTodos) {
    return renderAnsiToLineList(ansiText, hideTodos)
      .map(r => '<div class="' + r.cls + '">' + r.inner + '</div>').join('');
  }

  // ── PTY ?1003h mouse hover motion throttle ──
  // Pure mouse hover (SGR button 35: ESC[<35;col;rowM) fires at 60-120Hz whenever
  // the pointer glides across an alt-screen TUI like `agy`. Throttle pure hover
  // frames so SSH/WAN isn't flooded while clicks/drags/wheel/keys pass intact.
  const SGR_HOVER_ONLY_RE = /^(?:\x1b\[<35;\d+;\d+[Mm])+$/;
  const SGR_HOVER_SEQ_RE = /\x1b\[<35;\d+;\d+[Mm]/g;
  function filterPtyHover(data, state, minIntervalMs) {
    if (!data || data.indexOf('\x1b[<35;') === -1) return data;
    const interval = minIntervalMs == null ? 100 : minIntervalMs;
    const now = Date.now();
    if (SGR_HOVER_ONLY_RE.test(data)) {
      if (state && (now - (state.lastHoverAt || 0)) < interval) return '';
      if (state) state.lastHoverAt = now;
      // Keep only the latest coordinate if multiple hover sequences batched
      const matches = data.match(SGR_HOVER_SEQ_RE);
      return matches ? matches[matches.length - 1] : '';
    }
    // Mixed payload (e.g. hover interleaved with a click or keypress): strip hover noise
    return data.replace(SGR_HOVER_SEQ_RE, '');
  }

  // ── One draft per session: a text you began in a tile or in the session's own box ──
  // The store is the message box of live.js.
  function draft(session, text) {
    if (text !== undefined) _setDraft(session, text);
    return _box(session).draft;
  }

  // ── Overlays ──
  // An overlay opens and closes by its class `open`; whoever changes it calls updateFab().
  // That one call gives every overlay the same manners: the page behind does not scroll,
  // the focus goes in and comes back to where it was, Tab stays inside, Escape closes the
  // top one. A docked terminal (split view) is no overlay: the page beside it stays usable.
  const CLOSERS = {                      // front to back, for overlays that open together
    'acct-overlay': 'closeAccountSwitch',
    'newsess-overlay': 'closeNewSession',
    'orch-overlay': 'closeOrch',
    'sysmon-overlay': 'closeSysmon',
    'terminal-overlay': 'closeTerminal',
    'tiled-overlay': 'closeTiledView',
  };
  const OVERLAY_IDS = Object.keys(CLOSERS);
  const _stack = [];                     // [{id, el, opener, card}], the top one last

  function isOpen(id) {
    if (typeof document === 'undefined') return false;
    const el = document.getElementById(id);
    return !!(el && el.classList && el.classList.contains('open'));
  }
  const _has = (el, x) => !!(el && x && (el === x || (el.contains && el.contains(x))));
  const _docked = (o) => o.id === 'terminal-overlay' && document.body.classList.contains('split-view-active');

  function updateFab() {
    if (typeof document === 'undefined' || !document.body) return;
    let closed = null;
    for (let i = _stack.length - 1; i >= 0; i--) {
      if (!isOpen(_stack[i].id)) closed = _stack.splice(i, 1)[0];
    }
    let opened = null;
    for (const id of OVERLAY_IDS.slice().reverse()) {
      if (!isOpen(id) || _stack.some(o => o.id === id)) continue;
      const from = document.activeElement;
      const card = from && from.closest && from.closest('.session-card[data-session]');
      opened = { id, el: document.getElementById(id), opener: from, card: card ? card.dataset.session : null };
      _stack.push(opened);
    }
    document.body.classList.toggle('overlay-open', _stack.length > 0);
    document.body.classList.toggle('overlay-modal', _stack.some(o => o.id !== 'terminal-overlay'));
    if (opened) _focusIn(opened);
    else if (closed) _focusBack(closed);
  }
  function _focusIn(o) {
    if (_has(o.el, document.activeElement) || !o.el.focus) return;
    o.el.setAttribute('tabindex', '-1');
    o.el.focus({ preventScroll: true });
  }
  function _focusBack(o) {
    const now = document.activeElement;
    if (now && now !== document.body && !_has(o.el, now)) return;      // you are already elsewhere
    let to = o.opener;
    if (to && to.isConnected === false) {                              // the cards are drawn anew
      to = o.card && document.querySelector('.session-card[data-session="' + CSS.escape(o.card) + '"] .session-open');
    }
    if (to && to !== document.body && to.focus) to.focus({ preventScroll: true });
  }
  function _focusable(el) {
    return [...el.querySelectorAll('a[href], button, input, select, textarea, [tabindex]')]
      .filter(x => !x.disabled && x.tabIndex >= 0 && x.getClientRects().length);
  }
  function _keepTabInside(e) {
    const top = _stack[_stack.length - 1];
    if (e.key !== 'Tab' || e.defaultPrevented || !top || _docked(top)) return;
    const all = _focusable(top.el), now = document.activeElement;
    const first = all[0], last = all[all.length - 1];
    const out = !_has(top.el, now) || now === top.el;
    if (first && !out && now !== (e.shiftKey ? first : last)) return;
    e.preventDefault();
    if (first) (e.shiftKey ? last : first).focus();
  }
  if (typeof document !== 'undefined' && document.addEventListener) document.addEventListener('keydown', _keepTabInside);

  function isXtermFocused() {
    if (typeof document === 'undefined') return false;
    const ae = document.activeElement;
    if (!ae) return false;
    if (ae.classList && ae.classList.contains('xterm-helper-textarea')) return true;
    return !!(ae.closest && ae.closest('.xterm'));
  }

  function bindBackdropDismiss(overlayOrId, closeFn) {
    if (typeof document === 'undefined' || typeof closeFn !== 'function') return;
    const el = typeof overlayOrId === 'string' ? document.getElementById(overlayOrId) : overlayOrId;
    if (!el || !el.addEventListener || el.__clankerBackdropBound) return;
    el.__clankerBackdropBound = true;
    let downOnBackdrop = false;
    const onDown = (e) => { downOnBackdrop = !!(e && e.target === el); };
    el.addEventListener('pointerdown', onDown);
    el.addEventListener('mousedown', onDown);
    el.addEventListener('click', (e) => {
      if (downOnBackdrop && e && e.target === el) {
        downOnBackdrop = false;
        closeFn();
      } else {
        downOnBackdrop = false;
      }
    });
  }

  // Escape goes to the top overlay. An overlay with something of its own to close first
  // says so: `tiledEscape()` / `terminalEscape(e)` return true when they used the key.
  function handleEscapeKey(e) {
    if (!e || e.key !== 'Escape' || e.isComposing || typeof window === 'undefined') return false;
    updateFab();
    const top = _stack[_stack.length - 1];
    if (!top) return false;
    const call = (name) => (typeof window[name] === 'function' ? window[name](e) : false);
    if (top.id === 'tiled-overlay' && call('tiledEscape')) return true;
    if (top.id === 'terminal-overlay') {
      if (call('terminalEscape')) return true;
      // Reader search open -> close search first, keep terminal open.
      if (call('isReaderSearchOpen')) { call('closeReaderSearch'); return true; }
      // Focus inside xterm -> let Escape pass through to agy/claude.
      if (isXtermFocused()) return false;
    }
    call(CLOSERS[top.id]);
    return true;
  }

  // ── Crisp inline SVG icons (zero platform emoji tofu) ──
  const ICONS = {
    bell: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/></svg>',
    bellOff: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13.73 21a2 2 0 0 1-3.46 0"/><path d="M18.63 13A17.89 17.89 0 0 1 18 8"/><path d="M6.26 6.26A5.86 5.86 0 0 0 6 8c0 7-3 9-3 9h14"/><path d="M18 8a6 6 0 0 0-9.33-5"/><line x1="1" y1="1" x2="23" y2="23"/></svg>',
    search: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>',
  };

  const api = {
    escapeHtml,
    escapeJsSingle,
    ensureCss,
    ensureScript,
    ensureXterm,
    ensureMarked,
    playChime,
    xtermTheme,
    ANSI_COLORS,
    ANSI_BG_COLORS,
    color256,
    parseAnsiToSegments,
    renderAnsiToHTML,
    renderAnsiToLineList,
    screenOf,
    patchLines,
    renderAnsiToLines,
    filterPtyHover,
    draft,
    OVERLAY_IDS,
    isOpen,
    updateFab,
    isXtermFocused,
    bindBackdropDismiss,
    handleEscapeKey,
    ICONS,
  };

  if (typeof module === 'object' && module.exports) module.exports = api;
  if (root) {
    root.ClankerUtils = api;
    // Convenient global aliases for sibling scripts
    root.escapeHtml = escapeHtml;
    root.renderAnsiToHTML = renderAnsiToHTML;
    root.renderAnsiToLineList = renderAnsiToLineList;
    root.renderAnsiToLines = renderAnsiToLines;
    root.ensureXterm = ensureXterm;
    root.ensureMarked = ensureMarked;
    root.playChime = playChime;
    root.updateFab = updateFab;
    root.bindBackdropDismiss = bindBackdropDismiss;
  }
})(typeof self !== 'undefined' ? self : (typeof globalThis !== 'undefined' ? globalThis : null));
