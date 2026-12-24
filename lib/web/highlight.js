// highlight.js — the colours of code and paths in Chat (lib/web/reader.js).
// Chat draws its text plain. This file colours what comes near the screen, a few ms at a time:
// code blocks, commands, file text, diffs, file paths. It adds only <span>s with a colour, so no
// line changes its height or its width. The vendored highlight.js comes at the first code.
// Its HTML goes through DOMPurify like all transcript text. Colours: .hljs-* in app.css.

(function (root) {
  'use strict';

  const SIZE_MAX = 20000;       // characters; a longer block stays plain
  const SLICE_MS = 8;           // work in one go
  const REST_MS = 80;           // and the pause after it: each go costs the page one new layout
  const AHEAD = '700px 0px';    // how far from the screen "near" is
  const NL = String.fromCharCode(10);

  // ── Which language ──
  const MORE = { pyi: 'python', cfg: 'ini', conf: 'ini', env: 'ini', service: 'ini', timer: 'ini',
    jsonl: 'json', htm: 'xml', vue: 'xml', sqlite: 'sql' };
  function known(name) {
    const n = String(name || '').toLowerCase();
    if (n in {}) return '';                      // "constructor" is a word in both tables
    const lang = MORE[n] || n;
    return n && root.hljs && root.hljs.getLanguage(lang) ? lang : '';
  }
  function ofPath(path) {
    const file = String(path || '').split('/').pop();
    if (/^(Dockerfile|Containerfile)/.test(file)) return 'dockerfile';
    if (/^\.(bash|zsh|profile)/.test(file)) return 'bash';
    return file.includes('.') ? known(file.split('.').pop()) : '';
  }
  // Text without a language: only what is certain. Plain text is better than wrong colours.
  function guess(text) {
    const t = text.trim();
    if (/^diff --git /m.test(t) || /^@@ -\d[\d,]* \+\d[\d,]* @@/m.test(t)) return 'diff';
    if (/^[[{]/.test(t)) { try { JSON.parse(t); return 'json'; } catch (e) { /* not JSON */ } }
    if (/^#!.*\b(?:ba|z|da)?sh\b/.test(t)) return 'bash';
    if (/^#!.*\bpython/.test(t)) return 'python';
    if (/^\$ \S/.test(t)) return 'shell';
    if (/^(?:<!doctype html|<html|<\?xml)\b/i.test(t)) return 'xml';
    if (/^(?:async )?(?:def|class) \w+.*:\s*$/m.test(t) && /^\s+\S/m.test(t)) return 'python';
    return '';
  }

  // ── Text to coloured HTML: '' when it stays plain ──
  function html(text, lang) {
    if (!lang || !root.hljs || !root.DOMPurify || text.length > SIZE_MAX) return '';
    try {
      return root.DOMPurify.sanitize(root.hljs.highlight(text, { language: lang, ignoreIllegals: true }).value);
    } catch (e) { return ''; }
  }
  // The same HTML as one piece per line; a span that goes over a line end is closed and opened again.
  function lines(h) {
    const open = [], out = [];
    let line = '';
    h.split(/(<span[^>]*>|<\/span>|\n)/).forEach(p => {
      if (p === NL) { out.push(line + '</span>'.repeat(open.length)); line = open.join(''); return; }
      if (p === '</span>') open.pop();
      else if (p.startsWith('<span')) open.push(p);
      line += p;
    });
    out.push(line);
    return out;
  }

  // Each line of a diff text is a row with its own background; the text stays the same.
  function diffRows(text) {
    const h = html(text, 'diff');
    if (!h) return '';
    const src = text.split(NL), out = lines(h);
    return out.map((l, i) => {
      const end = i < out.length - 1 ? NL : '';
      if (!l && !end) return '';
      const kind = /^\+(?!\+\+ )/.test(src[i]) ? ' d-add' : /^-(?!-- )/.test(src[i]) ? ' d-del' : '';
      return '<span class="d-row' + kind + '">' + l + end + '</span>';
    }).join('');
  }

  // What a Read gives: "12<tab>code". The numbers are no part of the code.
  const NUMBER = /^\s*\d+(?:\t|→)/;
  function numbered(text, lang) {
    const src = text.split(NL), nums = src.map(l => (l.match(NUMBER) || [''])[0]);
    if (!nums[0]) return html(text, lang);
    const h = html(src.map((l, i) => l.slice(nums[i].length)).join(NL), lang);
    return h && lines(h).map((l, i) => (nums[i] ? '<span class="d-no">' + nums[i] + '</span>' : '') + l).join(NL);
  }

  function block(el, lang) {
    const text = el.textContent;
    if (text.length > SIZE_MAX) return;
    lang = lang || guess(text);
    const h = lang === 'diff' ? diffRows(text) : el.dataset.path ? numbered(text, lang) : html(text, lang);
    if (h) el.innerHTML = h;
  }

  // The rows of one hunk (built by diff() below): the old side and the new side are each a text.
  function hunk(el, lang) {
    if (!lang) return;
    const rows = [...el.children];
    for (const other of ['d-add', 'd-del']) {        // the old side, then the new one
      const side = rows.filter(r => !r.classList.contains(other));
      const h = html(side.map(r => r.textContent).join(NL), lang);
      if (h) lines(h).forEach((l, i) => { if (other === 'd-del' || side[i].classList.contains('d-del')) side[i].innerHTML = l; });
    }
  }

  // ── File paths in ordinary text ──
  const NAME = '[\\w.@+-]*[\\w@+-]';
  const PATH = '(?:(?:~|\\.{1,2})?(?:/' + NAME + '){2,}|(?:~|\\.{1,2})/' + NAME + '|(?:' + NAME + '/)+[\\w.@+-]*\\.[A-Za-z]\\w{0,7}' +
    '|[\\w-][\\w.-]*\\.(?:py|jsx|tsx?|json|jsonl|ya?ml|toml|sh|md|css|html|sql|rs|go|cpp|ini|cfg|txt|log|csv))(?:/|:\\d+)?';
  const IN_TEXT = new RegExp('(^|[\\s([{"\'“‘,;=])(' + PATH + ')(?![\\w/])', 'g');
  const WHOLE = new RegExp('^' + PATH + '$');
  function pathsIn(text) {                       // [[from, to]]
    const out = [];
    for (const m of text.matchAll(IN_TEXT)) out.push([m.index + m[1].length, m.index + m[0].length]);
    return out;
  }
  function paths(md) {
    md.querySelectorAll('code').forEach(c => {
      if (!c.closest('pre') && WHOLE.test(c.textContent)) c.classList.add('r-path');
    });
    const walk = document.createTreeWalker(md, NodeFilter.SHOW_TEXT), found = [];
    for (let n; (n = walk.nextNode());) {
      if (!/[/.]/.test(n.nodeValue) || n.parentNode.closest('pre, code, a, button')) continue;
      const at = pathsIn(n.nodeValue);
      if (at.length) found.push([n, at]);
    }
    found.forEach(([n, at]) => at.reverse().forEach(([from, to]) => {
      n.splitText(to);
      const span = document.createElement('span');
      span.className = 'r-path';
      const word = n.splitText(from);
      word.replaceWith(span);
      span.appendChild(word);
    }));
  }

  // ── A diff that the agent's program made: {path, hunks: [{old, at, lines}]}; `free`: at an unknown line ──
  // The number and the sign of a row are drawn by CSS: a copy of the rows is the code.
  function diff(d, from, to) {
    const box = document.createDocumentFragment();
    let n = 0;
    d.hunks.forEach((h, k) => {
      let old = h.old, at = h.at;
      const el = document.createElement('div');
      el.className = 'd-hunk' + (k ? ' d-next' : '');
      el.dataset.path = d.path;
      h.lines.forEach(l => {
        const sign = l[0], no = sign === '-' ? old : at;
        if (sign !== '+') old++;
        if (sign !== '-') at++;
        if (n++ < from || n > to) return;
        const row = document.createElement('div');
        row.className = sign === '+' ? 'd-add' : sign === '-' ? 'd-del' : 'd-same';
        row.dataset.n = d.free ? '' : no;
        row.textContent = l.slice(1);
        el.appendChild(row);
      });
      if (el.children.length) box.appendChild(el);
    });
    return box;
  }

  // ── What is near the screen gets its colours, once ──
  function jobs(unit) {
    const out = [];
    const all = (q) => [...(unit.matches(q) ? [unit] : []), ...unit.querySelectorAll(q)].filter(e => !e._coloured);
    all('.r-md').forEach(e => out.push({ e, run: () => paths(e) }));
    all('.r-md pre code').forEach(e => {
      const m = /(?:^|\s)language-(\S+)/.exec(e.className);
      out.push({ e, code: true, run: () => { if (!m || known(m[1])) block(e, m && known(m[1])); } });
    });
    all('.r-cmd').forEach(e => out.push({ e, code: true, run: () => block(e, 'bash') }));
    all('.r-out').forEach(e => out.push({ e, code: true, run: () => block(e, ofPath(e.dataset.path)) }));
    all('.d-hunk').forEach(e => out.push({ e, code: true, run: () => hunk(e, ofPath(e.dataset.path)) }));
    return out;
  }

  // `marks`: {off(unit), on()} takes the marks of the search away and sets them again.
  function start(feed, marks) {
    if (typeof IntersectionObserver !== 'function') return { add() {}, stop() {} };
    const near = new Set();
    let busy = false, stopped = false, noCode = false, last = 0;
    const io = new IntersectionObserver(es => {
      es.forEach(e => { if (e.isIntersecting) near.add(e.target); else near.delete(e.target); });
      kick();
    }, { root: feed, rootMargin: AHEAD });
    function kick() {
      if (busy || stopped || !near.size) return;
      busy = true;
      setTimeout(() => requestAnimationFrame(work), Math.max(0, last + REST_MS - performance.now()));
    }
    function work() {
      const t0 = performance.now();
      let unmarked = false, late = false;
      busy = false;
      if (stopped) return;
      for (const unit of near) {
        for (const j of jobs(unit)) {
          if ((late = performance.now() - t0 > SLICE_MS)) break;
          if (j.code && !root.hljs && !noCode) {
            busy = true;
            root.ClankerUtils.ensureHighlighter().catch(() => { noCode = true; }).then(() => { busy = false; kick(); });
            break;
          }
          if (unit.querySelector('mark.rs-hit')) { marks.off(unit); unmarked = true; }
          j.e._coloured = true;
          j.run();
        }
        if (late || busy) break;
        near.delete(unit);
        io.unobserve(unit);
      }
      if (unmarked) marks.on();
      last = performance.now();
      kick();
    }
    return {
      add: (node) => io.observe(node),
      stop: () => { stopped = true; io.disconnect(); near.clear(); },
    };
  }

  const api = { start, diff, guess, known, ofPath, html, lines, diffRows, numbered, pathsIn, SIZE_MAX };
  if (root) root.ChatColours = api;
  if (typeof module === 'object' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : (typeof globalThis !== 'undefined' ? globalThis : null));
