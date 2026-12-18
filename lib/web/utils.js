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
  const XTERM_THEME = {
    background: '#0C0A09', foreground: '#FAFAF9', cursor: '#C2410C',
    black: '#1C1917', red: '#EF4444', green: '#84CC16', yellow: '#F59E0B',
    blue: '#60A5FA', magenta: '#A855F7', cyan: '#22D3EE', white: '#C6C0B8',
    brightBlack: '#78716C', brightRed: '#F87171', brightGreen: '#A3E635',
    brightYellow: '#FBBF24', brightBlue: '#93C5FD', brightMagenta: '#C084FC',
    brightCyan: '#67E8F9', brightWhite: '#FAFAF9',
  };

  const ANSI_COLORS = {
    '30': '#1C1917', '31': '#EF4444', '32': '#84CC16', '33': '#F59E0B',
    '34': '#60A5FA', '35': '#A855F7', '36': '#22D3EE', '37': '#C6C0B8',
    '90': '#A39D94', '91': '#F87171', '92': '#A3E635', '93': '#FBBF24',
    '94': '#93C5FD', '95': '#C084FC', '96': '#67E8F9', '97': '#FAFAF9',
  };
  const ANSI_BG_COLORS = {
    '40': '#1C1917', '41': '#DC2626', '42': '#65A30D', '43': '#D97706',
    '44': '#2563EB', '45': '#9333EA', '46': '#0891B2', '47': '#A8A29E',
    '100': '#57534E', '101': '#EF4444', '102': '#84CC16', '103': '#F59E0B',
    '104': '#3B82F6', '105': '#A855F7', '106': '#06B6D4', '107': '#FAFAF9',
  };

  function color256(n) {
    if (n < 16) {
      const basic = [
        '#1C1917', '#EF4444', '#84CC16', '#F59E0B', '#60A5FA', '#A855F7', '#22D3EE', '#C6C0B8',
        '#A39D94', '#F87171', '#A3E635', '#FBBF24', '#93C5FD', '#C084FC', '#67E8F9', '#FAFAF9',
      ];
      return basic[n] || '#FAFAF9';
    }
    if (n < 232) {
      const i = n - 16;
      const r = Math.floor(i / 36) * 51;
      const g = Math.floor((i % 36) / 6) * 51;
      const b = (i % 6) * 51;
      return 'rgb(' + r + ',' + g + ',' + b + ')';
    }
    const v = (n - 232) * 10 + 8;
    return 'rgb(' + v + ',' + v + ',' + v + ')';
  }

  function parseAnsiToSegments(text) {
    const segments = [];
    let fg = null, bg = null, bold = false, italic = false, underline = false, dim = false;
    const parts = String(text || '').split('\u001b[');
    if (parts[0]) {
      segments.push({ text: parts[0], fg: null, bg: null, bold: false, italic: false, underline: false, dim: false });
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
    return segments;
  }

  function renderAnsiToHTML(ansiText) {
    const segments = parseAnsiToSegments(ansiText);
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

  function renderAnsiToLineList(ansiText, hideTodos) {
    const segments = parseAnsiToSegments(ansiText);
    const lines = [[]];
    for (const seg of segments) {
      const parts = (seg.text || '').split('\n');
      for (let k = 0; k < parts.length; k++) {
        if (k > 0) lines.push([]);
        if (parts[k]) lines[lines.length - 1].push(Object.assign({}, seg, { text: parts[k] }));
      }
    }
    const rows = lines.map(line => {
      let visible = '', inner = '';
      for (const seg of line) {
        visible += seg.text;
        let style = '';
        if (seg.fg) style += 'color:' + seg.fg + ';';
        if (seg.bg) style += 'background:' + seg.bg + ';';
        if (seg.bold) style += 'font-weight:700;';
        if (seg.dim) style += 'opacity:0.65;';
        if (seg.italic) style += 'font-style:italic;';
        if (seg.underline) style += 'text-decoration:underline;';
        const escaped = escapeHtml(seg.text);
        inner += style ? '<span style="' + style + '">' + escaped + '</span>' : escaped;
      }
      return { visible, inner, cls: isRuleLine(visible) ? 'tline rule' : 'tline' };
    });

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

    if (tuiBottom) {
      const foot = [];
      for (let i = ruleBot + 1; i < rows.length; i++) {
        if (rows[i].visible.trim()) foot.push(i);
      }
      if (foot.length > 0 && foot.length <= 5) {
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
            cls: 'tline todo-sum',
            inner: '☐ ' + todoCount + ' todo' + (todoCount > 1 ? 's' : '') + ' hidden · hold esc',
          });
        }
        continue;
      }
      out.push({ cls: rows[i].cls, inner: rows[i].inner || '&nbsp;' });
    }
    return out;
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

  // ── Central Overlay Stack, FAB visibility & Escape dispatcher ──
  const OVERLAY_IDS = [
    'acct-overlay',
    'newsess-overlay',
    'tile-picker',
    'orch-overlay',
    'sysmon-overlay',
    'tiled-overlay',
    'terminal-overlay',
  ];

  function isOpen(id) {
    if (typeof document === 'undefined') return false;
    const el = document.getElementById(id);
    return !!(el && el.classList && el.classList.contains('open'));
  }

  function updateFab() {
    if (typeof document === 'undefined' || !document.body) return;
    const any = OVERLAY_IDS.some(isOpen);
    document.body.classList.toggle('overlay-open', any);
  }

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

  function handleEscapeKey(e) {
    if (!e || e.key !== 'Escape') return false;
    if (isOpen('acct-overlay')) {
      if (typeof window !== 'undefined' && typeof window.closeAccountSwitch === 'function') window.closeAccountSwitch();
      return true;
    }
    if (isOpen('newsess-overlay')) {
      if (typeof window !== 'undefined' && typeof window.closeNewSession === 'function') window.closeNewSession();
      return true;
    }
    if (isOpen('tile-picker')) {
      if (typeof window !== 'undefined' && typeof window.closeTilePicker === 'function') window.closeTilePicker();
      else {
        const tp = document.getElementById('tile-picker');
        if (tp) tp.classList.remove('open');
        updateFab();
      }
      return true;
    }
    if (isOpen('orch-overlay')) {
      if (typeof window !== 'undefined' && typeof window.closeOrch === 'function') window.closeOrch();
      return true;
    }
    if (isOpen('sysmon-overlay')) {
      if (typeof window !== 'undefined' && typeof window.closeSysmon === 'function') window.closeSysmon();
      return true;
    }
    if (isOpen('tiled-overlay')) {
      // If typing inside an xterm tile, let Escape go to the terminal app.
      if (isXtermFocused()) return false;
      if (typeof window !== 'undefined' && typeof window.closeTiledView === 'function') window.closeTiledView();
      return true;
    }
    if (isOpen('terminal-overlay')) {
      // Reader search open -> close search first, keep terminal open.
      if (typeof window !== 'undefined' && typeof window.isReaderSearchOpen === 'function' && window.isReaderSearchOpen()) {
        if (typeof window.closeReaderSearch === 'function') window.closeReaderSearch();
        return true;
      }
      // Focus inside xterm -> let Escape pass through to agy/claude.
      if (isXtermFocused()) return false;
      if (typeof window !== 'undefined' && typeof window.closeTerminal === 'function') window.closeTerminal();
      return true;
    }
    return false;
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
    XTERM_THEME,
    ANSI_COLORS,
    ANSI_BG_COLORS,
    color256,
    parseAnsiToSegments,
    renderAnsiToHTML,
    renderAnsiToLineList,
    renderAnsiToLines,
    filterPtyHover,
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
    root.XTERM_THEME = XTERM_THEME;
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
