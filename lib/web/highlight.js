// highlight.js — the colours of code and paths in Chat (lib/web/reader.js).
// Chat draws its text plain. This file colours what comes near the screen: code blocks, commands, file
// text, diffs, file paths. A Worker (highlight-worker.js) says which part has which colour. The text
// keeps its nodes and its layout: a colour is a range of it in a CSS highlight (`::highlight(c-red)` in
// app.css), and only what is near the screen has ranges. A browser without them gets <span>s.

(function (root) {
  'use strict';

  const SIZE_MAX = 20000;       // characters; a longer block stays plain
  const SLICE_MS = 8;           // work in one go, when the page has no time left between its frames
  const LATE_MS = 200;          // so long it waits for such a time
  const AHEAD = '700px 0px';    // how far from the screen "near" is
  const AT_ONCE = 12;           // units in one question to the Worker
  const IDLE_MS = 20000;        // then the Worker ends; the next code starts it again
  const NL = String.fromCharCode(10);
  const COLOURS = ['', 'red', 'orange', 'yellow', 'green', 'aqua', 'blue', 'purple', 'grey1', 'grey2'];

  // Each line of a diff text is a row with its own background; the text stays the same.
  const diffKind = (line) => (/^\+(?!\+\+ )/.test(line) ? 'd-add' : /^-(?!-- )/.test(line) ? 'd-del' : '');
  function diffRows(el, text) {
    const box = document.createDocumentFragment(), src = text.split(NL);
    src.forEach((l, i) => {
      const end = i < src.length - 1 ? NL : '';
      if (!l && !end) return;
      const row = document.createElement('span');
      row.className = ('d-row ' + diffKind(l)).trim();
      row.textContent = l + end;
      box.appendChild(row);
    });
    el.textContent = '';
    el.appendChild(box);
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
    const out = [];
    texts(md).forEach(([base, n]) => {
      if (!/[/.]/.test(n.nodeValue) || n.parentNode.closest('pre, code, a')) return;
      pathsIn(n.nodeValue).forEach(([from, to]) => out.push(base + from, base + to, COLOURS.indexOf('aqua')));
    });
    return out;
  }

  // The text nodes of an element as [[place of its first character, node], …]. "Copy" is no text of it.
  function texts(el) {
    const walk = document.createTreeWalker(el, NodeFilter.SHOW_TEXT), out = [];
    for (let n, base = 0; (n = walk.nextNode());) {
      if (n.parentNode.tagName === 'BUTTON') continue;
      out.push([base, n]);
      base += n.nodeValue.length;
    }
    return out;
  }

  // ── The two ways to show the runs of an element ──
  // Highlights: ranges of its text. The marks of the search keep their own colour.
  let layers = null;
  function ranges(el, all, got) {
    const nodes = texts(el);
    for (let i = 0, k = 0; i < all.length; i += 3) {
      for (let from = all[i]; k < nodes.length && from < all[i + 1];) {
        const [base, n] = nodes[k], end = base + n.nodeValue.length, to = Math.min(end, all[i + 1]);
        if (from >= end) { k++; continue; }
        if (n.parentNode.tagName !== 'MARK') {
          const layer = layers[all[i + 2]];
          const r = new StaticRange({ startContainer: n, startOffset: from - base, endContainer: n, endOffset: to - base });
          layer.add(r);
          got.push(layer, r);
        }
        from = to;
      }
    }
  }
  function unrange(got) { for (let i = 0; i < got.length; i += 2) got[i].delete(got[i + 1]); }
  // Spans: the text nodes are cut, the last piece first, because splitText keeps the front.
  function spans(el, all) {
    const nodes = texts(el);
    for (let i = all.length - 3, k = nodes.length - 1; i >= 0; i -= 3) {
      for (let to = all[i + 1]; to > all[i];) {
        while (nodes[k][0] >= to) k--;
        const [base, n] = nodes[k], from = Math.max(base, all[i]);
        if (to - base < n.nodeValue.length) n.splitText(to - base);
        const word = from > base ? n.splitText(from - base) : n, span = document.createElement('span');
        span.className = 'c-' + COLOURS[all[i + 2]];
        word.replaceWith(span);
        span.appendChild(word);
        to = from;
      }
    }
  }
  // The highlights are used only when the browser shows them with the colours of the palette.
  function highlights() {
    if (layers || !(root.CSS && root.CSS.highlights) || typeof Highlight !== 'function') return layers;
    const probe = document.body.appendChild(document.createElement('span'));
    const have = getComputedStyle(probe, '::highlight(c-red)').color;
    probe.className = 'c-red';
    const works = have === getComputedStyle(probe).color;
    probe.remove();
    if (!works) return null;
    layers = COLOURS.map(c => { const h = new Highlight(); if (c) root.CSS.highlights.set('c-' + c, h); return h; });
    return layers;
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

  // ── The Worker: a list of questions, one list of answers ──
  let worker = null, workerEnd = null, asked = [];
  function ask(questions) {
    clearTimeout(workerEnd);
    workerEnd = setTimeout(endWorker, IDLE_MS);
    return new Promise(done => {
      if (!worker) {
        worker = new Worker('/app/highlight-worker.js?v=' + BUILD);
        worker.onmessage = (e) => asked.shift()(e.data);
        worker.onerror = () => { asked.splice(0).forEach(f => f(null)); endWorker(); };
      }
      asked.push(done);
      worker.postMessage(questions);
    });
  }
  function endWorker() {
    if (asked.length) { workerEnd = setTimeout(endWorker, IDLE_MS); return; }
    if (worker) worker.terminate();
    worker = null;
  }

  // ── What is near the screen has its colours ──
  // The code in a unit, each with its question.
  function codes(unit) {
    const out = [];
    const all = (q, how) => [...(unit.matches(q) ? [unit] : []), ...unit.querySelectorAll(q)].forEach(e => {
      if (e._coloured) return;
      e._coloured = true;
      const about = how(e);
      if (about.rows || (about.text = e.textContent).length <= SIZE_MAX) out.push([e, about]);
    });
    all('.r-md pre code', e => ({ name: (/(?:^|\s)language-(\S+)/.exec(e.className) || [])[1] }));
    all('.r-cmd', () => ({ name: 'bash' }));
    all('.r-out', e => ({ path: e.dataset.path, numbers: !!e.dataset.path }));
    all('.d-hunk', e => ({ path: e.dataset.path, rows: [...e.children].map(r => [r.className, r.textContent]) }));
    return out;
  }
  function answers(e, a) {                        // [[element, runs], …]
    if (a.rows) return [...e.children].map((row, i) => [row, a.rows[i]]);
    if (a.diff && a.runs) diffRows(e, e.textContent);
    return [[e, a.runs]];
  }

  // `marks`: {off(unit), on()} takes the marks of the search away and sets them again.
  function start(feed, marks) {
    if (typeof IntersectionObserver !== 'function') return { add() {}, stop() {}, marked() {} };
    const near = new Set();               // the units near the screen
    const todo = new Set();               // those of them that nobody asked about yet
    const ready = new Map();              // a unit -> the answers about it, not in the page yet
    const made = new WeakMap();           // a unit -> [[element, runs], …]
    const shown = new Map();              // a unit -> its ranges: [layer, range, layer, range, …]
    const ranged = !!highlights();
    let waits = false, busy = false, stopped = false;
    const io = new IntersectionObserver(es => {
      es.forEach(({ target, isIntersecting }) => {
        if (!isIntersecting) { near.delete(target); todo.delete(target); hide(target); return; }
        near.add(target);
        if (made.has(target)) ready.set(target, ready.get(target) || []); else todo.add(target);
      });
      question();
      kick();
    }, { root: feed, rootMargin: AHEAD });
    function hide(unit) { unrange(shown.get(unit) || []); shown.delete(unit); }
    function show(unit) {
      const got = [];
      hide(unit);
      (made.get(unit) || []).forEach(([e, all]) => ranges(e, all, got));
      if (got.length) shown.set(unit, got);
    }
    // One question at a time: what has left the screen until then is not asked.
    function question() {
      if (waits || stopped || !todo.size) return;
      const list = [];
      for (const unit of [...todo].slice(-AT_ONCE)) {
        todo.delete(unit);
        made.set(unit, []);
        const mine = codes(unit);
        if (mine.length) list.push(...mine.map(m => [unit, ...m]));
        if (!mine.length || unit.querySelector('.r-md')) ready.set(unit, []);        // the paths need no answer
      }
      if (list.length) {
        waits = true;
        ask(list.map(l => l[2])).then(got => {
          waits = false;
          if (stopped) return;
          if (got) list.forEach(([unit, e], i) => { ready.set(unit, [...(ready.get(unit) || []), [e, got[i]]]); });
          question();
          kick();
        });
      } else question();
    }
    function kick() {
      if (busy || stopped || !ready.size) return;
      busy = true;
      if (root.requestIdleCallback) root.requestIdleCallback(work, { timeout: LATE_MS }); else setTimeout(work, 30);
    }
    function work(idle) {
      const t0 = performance.now();
      const over = () => (idle && !idle.didTimeout ? idle.timeRemaining() < 1 : performance.now() - t0 > SLICE_MS);
      let unmarked = false;
      busy = false;
      if (stopped) return;
      for (const [unit, got] of ready) {
        if (over()) break;
        ready.delete(unit);
        const md = [...(unit.matches('.r-md') ? [unit] : []), ...unit.querySelectorAll('.r-md')].filter(e => !e._paths);
        if ((got.length || md.length) && unit.querySelector('mark.rs-hit')) { marks.off(unit); unmarked = true; }
        const all = got.flatMap(([e, a]) => answers(e, a));
        md.forEach(e => { e._paths = true; all.push([e, paths(e)]); });
        const mine = all.filter(([, out]) => out && out.length);
        if (!ranged) { mine.forEach(([e, out]) => spans(e, out)); continue; }
        made.get(unit).push(...mine);
        if (near.has(unit)) show(unit);
      }
      if (unmarked) marks.on();
      kick();
    }
    return {
      add: (node) => io.observe(node),
      marked: () => { if (ranged) near.forEach(show); },          // the marks have cut the text in other places
      stop: () => { stopped = true; io.disconnect(); shown.forEach(unrange); shown.clear(); near.clear(); todo.clear(); ready.clear(); },
    };
  }

  root.ChatColours = { start, diff, pathsIn, COLOURS, SIZE_MAX };
})(window);
