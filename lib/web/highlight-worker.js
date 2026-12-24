// highlight-worker.js — which part of a code text has which colour. highlight.js asks it.
// It runs in a Worker: the page does not wait for it, and its memory goes when it ends. The vendored
// highlight.js reads the text; it says which part is what, and none of its HTML is used.

(function () {
  'use strict';

  const SIZE_MAX = 20000;       // characters; a longer block stays plain
  const NL = String.fromCharCode(10);

  // ── Which language ──
  const MORE = { pyi: 'python', cfg: 'ini', conf: 'ini', env: 'ini', service: 'ini', timer: 'ini',
    jsonl: 'json', htm: 'xml', vue: 'xml', sqlite: 'sql' };
  function known(name) {
    const n = String(name || '').toLowerCase();
    if (n in {}) return '';                      // "constructor" is a word in both tables
    const lang = MORE[n] || n;
    return n && self.hljs && self.hljs.getLanguage(lang) ? lang : '';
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

  // ── Which colour a part has: the innermost name in this table, else that of the text around it ──
  const [RED, ORANGE, YELLOW, GREEN, AQUA, BLUE, PURPLE, GREY1, GREY2] = [1, 2, 3, 4, 5, 6, 7, 8, 9];    // their places in COLOURS of highlight.js
  const KEYWORD = 10, SELECTOR = 11, META_KEYWORD = 12;       // red, red, purple; orange on the green of a diff
  const PART = {};
  [['keyword', KEYWORD], ['selector-tag', SELECTOR], ['doctag template-tag deletion', RED],
    ['operator tag name section selector-pseudo property attribute', ORANGE],
    ['type class attr built_in selector-class selector-id', YELLOW], ['title addition', GREEN],
    ['string regexp code link', AQUA], ['variable template-variable bullet', BLUE],
    ['number literal symbol meta char', PURPLE], ['comment quote', GREY1],
  ].forEach(([names, c]) => names.split(' ').forEach(n => { PART[n] = c; }));
  // The last colour, by the row of a diff that it is in: '', 'd-add' or 'd-del'.
  function shade(c, row) {
    if (c === GREY1 && row) return GREY2;
    if (c < KEYWORD) return c;
    return row === 'd-add' ? ORANGE : c === META_KEYWORD ? PURPLE : RED;       // red on green is under 4.5 : 1
  }

  // What highlight.js tells while it reads: here a list [length, colour, length, colour, …].
  class Parts {
    constructor() { this.out = []; this.open = [0]; this.metas = [false]; }
    get colour() { return this.open[this.open.length - 1]; }
    get meta() { return this.metas[this.metas.length - 1]; }
    addText(t) { if (t) this.out.push(t.length, this.colour); }
    startScope(scope) {
      const name = scope.split('.')[0];
      this.open.push(name === 'keyword' && this.meta ? META_KEYWORD : PART[name] || this.colour);
      this.metas.push(this.meta || name === 'meta');
    }
    endScope() { if (this.open.length > 1) { this.open.pop(); this.metas.pop(); } }
    openNode(scope) { this.startScope(scope); }
    closeNode() { this.endScope(); }
    __addSublanguage(other) {
      other.out.forEach((v, i) => this.out.push(i % 2 === 0 ? v : v === KEYWORD && this.meta ? META_KEYWORD : v || this.colour));
    }
    finalize() { return true; }
    toHTML() { return ''; }
  }

  // The colours of a text as [from, to, colour, from, to, colour, …]; null when it stays plain.
  let ours = null;
  function runs(text, lang) {
    if (!lang || !self.hljs || text.length > SIZE_MAX) return null;
    if (ours !== self.hljs) (ours = self.hljs).configure({ __emitter: Parts });
    let parts;
    try { parts = self.hljs.highlight(text, { language: lang, ignoreIllegals: true })._emitter.out; } catch (e) { return null; }
    const out = [];
    let at = 0;
    for (let i = 0; i < parts.length; i += 2) {
      const end = at + parts[i], c = parts[i + 1], n = out.length;
      if (c) { if (n && out[n - 1] === c && out[n - 2] === at) out[n - 2] = end; else out.push(at, end, c); }
      at = end;
    }
    return at === text.length ? out : null;
  }

  const diffKind = (line) => (/^\+(?!\+\+ )/.test(line) ? 'd-add' : /^-(?!-- )/.test(line) ? 'd-del' : '');
  function diffRuns(text) {
    const out = runs(text, 'diff');
    for (let i = 0; out && i < out.length; i += 3) {
      const from = text.lastIndexOf(NL, out[i] - 1) + 1, end = text.indexOf(NL, from);
      out[i + 2] = shade(out[i + 2], diffKind(text.slice(from, end < 0 ? text.length : end)));
    }
    return out;
  }

  // The runs of a joined text, given to its lines: [[runs of the line], …] with places in the line.
  function byLine(out, lines) {
    const mine = lines.map(() => []);
    let k = 0, start = 0;                               // the line at `start` is lines[k]
    for (let i = 0; i < out.length; i += 3) {
      for (let from = out[i]; from < out[i + 1];) {
        while (from > start + lines[k].length) { start += lines[k].length + 1; k++; }
        const end = Math.min(out[i + 1], start + lines[k].length);
        if (end > from) mine[k].push(from - start, end - start, out[i + 2]);
        from = end + 1;
      }
    }
    return mine;
  }

  // What a Read gives: "12<tab>code". The numbers are no part of the code.
  const NUMBER = /^\s*\d+(?:\t|→)/;
  function numbered(text, lang) {
    const src = text.split(NL), nums = src.map(l => (l.match(NUMBER) || [''])[0].length);
    if (!nums[0]) return runs(text, lang);
    const code = src.map((l, i) => l.slice(nums[i])), all = runs(code.join(NL), lang);
    if (!all) return null;
    const out = [];
    let at = 0;
    byLine(all, code).forEach((line, i) => {
      if (nums[i]) out.push(at, at + nums[i], GREY1);
      for (let j = 0; j < line.length; j += 3) out.push(at + nums[i] + line[j], at + nums[i] + line[j + 1], line[j + 2]);
      at += src[i].length + 1;
    });
    return out;
  }

  // ── The questions of the page ──
  // {text, name, path, numbers}: `name` is the word of the fence. The answer is {runs, diff}.
  function block(q) {
    if (q.name && !known(q.name)) return {};
    const lang = known(q.name) || ofPath(q.path) || guess(q.text);
    if (lang === 'diff') return { diff: true, runs: diffRuns(q.text) };
    return { runs: q.numbers ? numbered(q.text, lang) : runs(q.text, lang) };
  }
  // {path, rows: [[kind, text], …]}: a hunk of a diff. Its old side and its new side are each a text.
  function hunk(q) {
    const lang = ofPath(q.path), got = q.rows.map(() => null);
    for (const other of lang ? ['d-add', 'd-del'] : []) {        // the old side, then the new one
      const side = [...q.rows.keys()].filter(i => q.rows[i][0] !== other), text = side.map(i => q.rows[i][1]);
      const all = runs(text.join(NL), lang);
      if (all) byLine(all, text).forEach((line, i) => { got[side[i]] = [q.rows[side[i]][0], line]; });
    }
    return { rows: got.map(r => r && final(r[1], r[0] === 'd-same' ? '' : r[0])) };
  }
  const final = (out, row) => out && out.map((v, i) => (i % 3 === 2 ? shade(v, row) : v));
  function answer(q) {
    if (q.rows) return hunk(q);
    const a = block(q);
    return { diff: a.diff, runs: final(a.runs, '') };
  }

  if (typeof importScripts === 'function') {
    importScripts('/vendor/highlight.min.js');
    self.onmessage = (e) => self.postMessage(e.data.map(answer));
  } else self.ColourWorker = { guess, known, ofPath, runs, shade, diffRuns, numbered, byLine, answer };
})();
