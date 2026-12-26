// rich.js — formulas and HTML in what a session writes: typeset in Chat, and in their place on the
// screen of a terminal. The page asks for it at the first text that has some (utils.js: ensureRich).
//
//   split(text)          the LaTeX of a markdown text, taken out before markdown can change it
//   render(box, text)    a message in Chat: markdown, HTML, formulas
//   screen(name, again)  the terminal of a session. Claude Code prints LaTeX and HTML raw, agy draws a
//                        formula in rows of characters. What the session wrote (its transcript, from
//                        /api/reader) tells which characters of the screen are a formula, and what its
//                        source is. So `$PATH`, a diff or a listing never becomes one.
//
// KaTeX draws the formulas (/vendor/katex.min.js, 0.27 MB: only when there is one). docs/RICH-TEXT.md.

(function (root) {
  'use strict';

  const OPEN = '\uE000', CLOSE = '\uE001', CODE = '\uE002', GAP = '\uE003';   // marks that no text has
  const PLACE = /\uE000(\d+)\uE001/g;
  const MAX = 6000;                 // characters of one formula
  const utils = () => root.ClankerUtils || {};
  const esc = (t) => utils().escapeHtml(t);

  // ── LaTeX in markdown ──
  const NEXT = /^[ \t>]*(?:(?:[-*+]|\d+[.)])[ \t]+)*(`{3,}|~{3,})(.*)$|`+|\\begin\{([a-zA-Z]+\*?)\}|\\[\s\S]|\$\$?/gm;
  const ENV = /^(?:equation|align|alignat|gather|multline|aligned|alignedat|gathered|cases|rcases|split|array|[pbvBV]?matrix|smallmatrix|CD)\*?$/;
  const STRONG = /\\[a-zA-Z]|[\^_]/;

  function balanced(t) {
    let n = 0;
    for (const c of t.replace(/\\[\s\S]/g, '')) {
      if (c === '{') n++;
      else if (c === '}' && --n < 0) return false;
    }
    return n === 0;
  }

  // Is this a formula, or a price, a shell variable, two dollars in a sentence?
  function looks(t) {
    if (t.length > MAX || !t.trim() || !balanced(t) || /["`]|;;|&&|:\/\/|\$\(/.test(t)) return false;
    if (/^\{?[A-Z]{2,}(?:_[A-Z0-9]+)*\}?[/|:=]/.test(t) && !/\\/.test(t)) return false;       // $HOME/$USER
    return STRONG.test(t) || (t.length <= 60 && !/[A-Za-z]{2,}[ ,]+[A-Za-z]{2,}/.test(t));
  }

  // {text, math, bare}: `text` with a mark in the place of each formula; `math`: [{tex, display, raw}];
  // `bare`: the same without its code (code can show a dollar or a tag, and means it).
  function split(source) {
    const src = String(source == null ? '' : source).replace(/[\uE000-\uE003]/g, ''), math = [];
    let text = '', bare = '', at = 0, m;
    const same = (to) => { const t = src.slice(at, to); text += t; bare += t; at = to; };
    const code = (to) => { text += src.slice(at, to); bare += CODE; at = to; };
    const put = (to, tex, display) => {
      const mark = OPEN + (math.push({ tex: tex.trim(), display, raw: src.slice(at, to) }) - 1) + CLOSE;
      text += mark; bare += mark; at = to;
    };
    const blank = /\n[ \t>]*\n/g;
    const paragraph = (from) => { blank.lastIndex = from; const b = blank.exec(src); return b ? b.index : src.length; };
    const dollar = (from, sign) => {
      for (let i = from; i < src.length; i++) {
        if (src[i] === '\\') i++;
        else if (src.startsWith(sign, i)) return i;
      }
      return -1;
    };
    NEXT.lastIndex = 0;
    while ((m = NEXT.exec(src))) {
      const hit = m[0], from = m.index, to = from + hit.length;
      same(from);
      if (m[1]) {
        const end = new RegExp('^[ \\t>]*' + m[1][0] + '{' + m[1].length + ',}[ \\t]*$', 'gm');
        end.lastIndex = to;
        const e = end.exec(src), body = e ? src.slice(to, e.index) : '';
        if (/^\s*math\b/.test(m[2]) && body.trim()) {
          same(from + hit.indexOf(m[1]));
          put(e.index + e[0].length, body, true);
          math[math.length - 1].raw = body;
        } else code(e ? e.index + e[0].length : src.length);
      } else if (hit[0] === '`') {
        const run = /`+/g, stop = paragraph(to);
        let r;
        run.lastIndex = to;
        while ((r = run.exec(src)) && r.index < stop && r[0].length !== hit.length);
        if (r && r.index < stop) code(r.index + r[0].length); else same(to);
      } else if (m[3]) {
        const stop = '\\end{' + m[3] + '}', e = ENV.test(m[3]) ? src.indexOf(stop, to) : -1;
        if (e > 0 && e - from < MAX) put(e + stop.length, src.slice(from, e + stop.length), true); else same(to);
      } else if (hit === '\\(' || hit === '\\[') {
        const e = src.indexOf(hit === '\\(' ? '\\)' : '\\]', to), body = src.slice(to, e);
        if (e > to && e < paragraph(to) && looks(body)) put(e + 2, body, hit === '\\['); else same(to);
      } else if (hit === '$$') {
        const e = dollar(to, '$$'), body = src.slice(to, e);
        if (e > to && e <= paragraph(to) && body.trim() && body.length < MAX && balanced(body)) {
          const before = src.slice(src.lastIndexOf('\n', from - 1) + 1, from), after = src.slice(e + 2).match(/^[^\n]*/)[0];
          put(e + 2, body, /^[ \t>]*(?:(?:[-*+]|\d+[.)])[ \t]+)?$/.test(before) && !after.trim());
        } else same(to);
      } else if (hit === '$') {
        const e = dollar(to, '$'), body = src.slice(to, e), next = src[e + 1] || '';
        const ok = e > to && e < paragraph(to) && !/[\w$]/.test(src[from - 1] || '') && !/^\s|\s$/.test(body) &&
          !/[\d$]/.test(next) && (!/\w/.test(next) || /\\[a-zA-Z]|[\^_]|^[A-Za-z]$/.test(body)) && looks(body);
        if (ok) put(e + 1, body, false); else same(to);
      } else same(to);                                  // an escape: \$ is a dollar
      NEXT.lastIndex = at;
    }
    same(src.length);
    return { text, math, bare };
  }

  // ── Formulas ──
  const drawn = new Map();          // source -> HTML, or null when KaTeX cannot read it
  let late = [], loading = null;
  const told = new Set();           // who wants to know that KaTeX came

  function ensureMath() {
    if (root.katex) return Promise.resolve();
    if (loading) return loading;
    utils().ensureCss('/vendor/katex.min.css', 'vendor-katex-css');
    loading = utils().ensureScript('/vendor/katex.min.js').then(() => {
      const wait = late;
      late = [];
      wait.forEach(([node, item]) => typeset(node, item));
      told.forEach(fn => fn());
    });
    loading.catch(() => { loading = null; });
    return loading;
  }

  function html(tex, display) {
    const key = (display ? 'D' : 'I') + tex;
    if (!drawn.has(key)) {
      let h = null;
      try {
        h = root.katex.renderToString(tex, { displayMode: display, throwOnError: true, strict: false, trust: false, output: 'html', maxSize: 30, maxExpand: 500 });
      } catch (e) { /* not LaTeX, or a command that KaTeX does not have: its source stays */ }
      if (drawn.size > 3000) drawn.clear();
      drawn.set(key, h);
    }
    return drawn.get(key);
  }

  function typeset(node, item) {
    const h = html(item.tex, item.display);
    node.classList.toggle('raw', h == null);
    if (h != null) node.innerHTML = h; else node.textContent = item.raw;
    if (h != null && item.chat) fitSoon(node);
  }

  function mathNode(item) {
    const n = document.createElement('span');
    n.className = 'r-math' + (item.display ? ' disp' : '');
    n.setAttribute('role', 'img');
    n.setAttribute('aria-label', item.tex);
    if (root.katex) typeset(n, item);
    else { n.textContent = item.raw; late.push([n, item]); ensureMath().catch(() => {}); }
    return n;
  }

  // ── A message in Chat ──
  // A tag that HTML does not have is a word of the text: `<session>` in a sentence must not go.
  const TAGS = new Set(('a abbr b blockquote br caption center code dd del details dfn div dl dt em figcaption figure font h1 h2 h3 h4 h5 h6 ' +
    'hr i img ins kbd li mark ol p pre q s samp small span strike strong sub summary sup table tbody td tfoot th thead tr tt u ul var wbr').split(' '));
  const literal = (h) => h.replace(/<\/?([a-zA-Z][^\s/>]*)[^>]*>?/g, (t, name) => (TAGS.has(name.toLowerCase()) ? t : esc(t)));
  const CLEAN = { ADD_ATTR: ['target'], FORBID_ATTR: ['id', 'name'], FORBID_TAGS: ['style', 'form', 'button', 'textarea', 'select', 'dialog', 'svg', 'math', 'audio', 'video'] };
  const ALERT = /^\s*\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*/i;

  let parser = null;
  function markdown(text) {
    if (!parser) {
      const link = (href, title, inner) => {
        const tip = title ? ' title="' + esc(title) + '"' : '';
        if (!/^file:/i.test(href || '')) return '<a href="' + esc(href) + '"' + tip + ' target="_blank" rel="noopener noreferrer">' + inner + '</a>';
        let path = href.replace(/^file:\/\//i, '');     // a file of the machine of the session: a browser cannot open it
        try { path = decodeURIComponent(path); } catch (e) { /* as it is */ }
        return '<span class="r-path" title="' + esc(path) + '">' + inner + '</span>';
      };
      parser = root.marked.Marked ? new root.marked.Marked({ gfm: true, breaks: false, renderer: { html: literal, link } }) : root.marked;
    }
    return parser.parse(text);
  }

  // The marks of split() become formulas. In code they become their source again.
  function fill(box, math) {
    const walk = document.createTreeWalker(box, 4), found = [];
    while (walk.nextNode()) if (walk.currentNode.data.includes(OPEN)) found.push(walk.currentNode);
    found.forEach(node => {
      const parent = node.parentElement, code = parent.closest('code, pre'), inCode = !!code && box.contains(code), out = document.createDocumentFragment();
      const alone = parent.tagName === 'P' && parent.childNodes.length === 1;
      node.data.split(/(\uE000\d+\uE001)/).forEach(part => {
        const item = part[0] === OPEN ? math[parseInt(part.slice(1), 10)] : null;
        if (!item) { if (part) out.appendChild(document.createTextNode(part)); return; }
        item.chat = item.display;
        out.appendChild(inCode ? document.createTextNode(item.raw) : mathNode(item));
        if (alone && item.display && !node.data.replace(PLACE, '').trim()) parent.classList.add('r-formula');
      });
      node.replaceWith(out);
    });
  }

  // A formula that is a little too wide for the page gets smaller, before the page is drawn; a much wider one scrolls.
  let fresh = [];
  function fitSoon(node) {
    if (typeof requestAnimationFrame !== 'function') return;
    if (!fresh.length) requestAnimationFrame(() => {
      const now = fresh.filter(n => n.isConnected);
      fresh = [];
      fitAll(now);
      fontsCame(() => fitAll(now));
    });
    fresh.push(node);
  }
  function fitAll(nodes) {
    nodes.map(n => { const d = n.querySelector('.katex-display'); return [n, d ? d.clientWidth / (d.scrollWidth || 1) : 0]; }).forEach(([n, by]) => {
      if (by <= 0 || by >= 1) return;
      n._fit = Math.max(0.72, (n._fit || 1) * by * 0.99);
      n.style.fontSize = n._fit.toFixed(3) + 'em';
    });
  }
  // The first formulas are measured before their fonts are there.
  const fontsCame = (fn) => { if (document.fonts && document.fonts.status === 'loading') document.fonts.ready.then(fn); };

  function render(box, text) {
    const s = split(text);
    let h = markdown(s.text);
    if (s.math.length) h = h.replace(/<[^>]*\uE000[^>]*>/g, tag => tag.replace(PLACE, (all, n) => esc(s.math[n].raw)));   // in an address
    box.innerHTML = root.DOMPurify.sanitize(h, CLEAN);
    box.querySelectorAll('[style]').forEach(n => ['position', 'z-index'].forEach(p => n.style.removeProperty(p)));
    if (s.math.length) fill(box, s.math);
    box.querySelectorAll('blockquote').forEach(q => {
      const p = q.firstElementChild, t = p && p.firstChild, m = t && t.nodeType === 3 && ALERT.exec(t.data);
      if (!m) return;
      const kind = m[1].toLowerCase(), head = document.createElement('div');
      t.data = t.data.slice(m[0].length);
      q.classList.add('r-alert', 'r-al-' + kind);
      head.className = 'r-alert-head';
      head.textContent = kind[0].toUpperCase() + kind.slice(1);
      q.insertBefore(head, p);
    });
    box.querySelectorAll('li input').forEach(i => { const li = i.closest('li'); if (li) li.classList.add('r-task'); });
  }

  const hasMath = (text) => /[$\\]/.test(text || '') && split(text).math.length > 0;

  // ── What a terminal shows raw ──
  // Claude Code drops a backslash before a sign, and the stars and lines of bold text; a terminal breaks a
  // row where it is full. So both sides are compared without these characters.
  const norm = (t) => t.replace(/[\s\\*_`▎]+/g, '');
  const PAIR = /<(sub|sup|b|strong|i|em|u|s|del|ins|mark|kbd|small|code)>([^<>\n\uE000-\uE002]{1,200})<\/\1>/gi;
  const LONE = /<br\s*\/?>|<\/?(?:details|summary|p|div|span|center|font)\b[^<>\n]*>/gi;
  const STRIKE = /~~([^~\n\uE000-\uE002]{1,200})~~/g;
  const CALLOUT = /^[ \t]*>[ \t]*(\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\])[ \t]*$/gim;
  const HR = /^[ \t]*(?:-{3,}|\*{3,}|_{3,})[ \t]*$/m;
  const TABLE = /^[ \t]*\|?.*\|.*\n[ \t]*\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*(?:\n.*\|.*)*/gm;
  const TASK = /^[ \t>]*(?:[-*+]|\d+[.)])[ \t]+(\[[ xX]\])[ \t]+\S/gm;
  const TAG = { '<br': '<span class="t-br">↵</span>', '<summary': '▾ ', '</summary': '  ' };
  const SHORT = 12;                 // characters beside a short piece that must be there too

  function beside(bare, i, back) {
    const t = back ? bare.slice(Math.max(0, i - 60), i) : bare.slice(i, i + 60);
    const parts = t.split(/[|\n\uE000-\uE002<>~]/), n = norm(back ? parts[parts.length - 1] : parts[0]);
    return back ? n.slice(-SHORT) : n.slice(0, SHORT);
  }

  // What to look for of these texts. `by`: pieces that stand raw on the screen, by their first two characters;
  // `rows`: formulas that agy draws in rows; `loose`: formulas of a line that agy changed, by what stands
  // beside them; `tables`; `hr`: they have a line of three dashes.
  function pieces(texts) {
    const by = new Map(), rows = [], loose = [], tables = [], seen = new Set();
    let hr = false;
    const add = (p) => {
      const id = [p.raw, p.pre, p.post].join(GAP);
      if (p.raw.length < 2 || seen.has(id)) return;
      seen.add(id);
      p.id = seen.size;
      const k = p.raw.slice(0, 2);
      by.set(k, (by.get(k) || []).concat(p));
    };
    texts.forEach(text => {
      const { math, bare } = split(text);
      math.forEach(m => {
        const p = { raw: norm(m.raw), pre: '', post: '', math: m };
        if (m.raw[0] === '$' || p.raw.length > 9) add(p);        // `\(x\)` is only (x) there: see below
        if (m.display) rows.push(p);
      });
      hr = hr || HR.test(bare);
      for (const m of text.replace(/\r/g, '').matchAll(TABLE)) tables.push({ table: m[0], raw: m[0] });
      const near = (i, n, p) => { p.pre = beside(bare, i, true); p.post = beside(bare, i + n, false); if (p.pre || p.post || /detail|summar/.test(p.raw)) add(p); };
      for (const m of bare.matchAll(PLACE)) {
        const item = math[+m[1]], p = { math: item, raw: norm(item.raw), pre: beside(bare, m.index, true), post: beside(bare, m.index + m[0].length, false) };
        if (item.display || p.pre.length + p.post.length < 5 || !p.pre || !p.post) continue;
        if (item.raw[0] !== '$' && p.raw.length <= 9) add(Object.assign({}, p));
        loose.push(p);
      }
      for (const m of bare.matchAll(CALLOUT)) add({ raw: norm(m[1]), pre: '', post: '', html: '<b>' + m[2][0] + m[2].slice(1).toLowerCase() + '</b>' });
      for (const m of bare.matchAll(PAIR)) add({ raw: norm(m[0]), pre: '', post: '', html: '<' + m[1] + '>' + esc(m[2]) + '</' + m[1] + '>' });
      for (const m of bare.matchAll(STRIKE)) add({ raw: norm(m[0]), pre: '', post: '', html: '<s>' + esc(m[1]) + '</s>' });
      for (const m of bare.matchAll(LONE)) near(m.index, m[0].length, { raw: norm(m[0]), html: TAG[(m[0].match(/^<\/?[a-z]+/i) || [''])[0].toLowerCase()] || '' });
      for (const m of bare.matchAll(TASK)) {
        const i = m.index + m[0].indexOf(m[1]);
        near(i, 3, { raw: norm(m[1]), html: /x/i.test(m[1]) ? '☑' : '☐' });
      }
    });
    return { by, rows, loose, tables, hr };
  }

  const skipped = (c) => c === 32 || c === 92 || c === 42 || c === 95 || c === 96 || c === 160 || c === 9 || c === 9614;      // as norm()
  const WIDE = /[\u1100-\u115f\u2e80-\ua4cf\uac00-\ud7a3\uf900-\ufaff\ufe30-\ufe6f\uff00-\uff60\uffe0-\uffe6]/g;     // two cells
  const bars = (t) => {
    const out = [];
    for (const bar of '│┃') for (let i = t.indexOf(bar); i >= 0; i = t.indexOf(bar, i + 1)) out.push(i);
    return out;
  };

  // The characters of the screen in reading order (a table: cell after cell), and the place of each.
  function stream(rows) {
    let text = '';
    const at = [];
    const push = (r, a, b) => {
      const row = rows[r];
      for (let c = a; c < b; c++) {
        if (skipped(row.charCodeAt(c))) continue;
        text += row[c];
        at.push(r, c);
      }
    };
    const gap = () => { text += GAP; at.push(-1, -1); };
    for (let r = 0; r < rows.length; r++) {
      const cols = bars(rows[r]);
      if (!cols.length) {
        if (rows[r].trim()) push(r, 0, rows[r].length); else gap();
        continue;
      }
      let end = r + 1;
      while (end < rows.length && String(bars(rows[end])) === String(cols)) end++;
      for (let c = 0; c <= cols.length; c++) {
        gap();
        for (let k = r; k < end; k++) push(k, c ? cols[c - 1] + 1 : 0, c < cols.length ? cols[c] : rows[k].length);
      }
      gap();
      r = end - 1;
    }
    return { text, at };
  }

  // Letters and digits of a formula, without their place: P̂⎛Tₖ | x⎞ and \hat{P}(T_k \mid x) have the same.
  const signs = new Map();
  function sign(t) {
    if (!signs.has(t)) {
      const n = new Map();
      for (const c of t.normalize('NFKD')) if (/[\p{L}\p{N}∑∏∫√∞]/u.test(c)) n.set(c, (n.get(c) || 0) + 1);
      if (signs.size > 2000) signs.clear();
      signs.set(t, n);
    }
    return signs.get(t);
  }
  const size = (n) => { let s = 0; n.forEach(v => { s += v; }); return s; };
  function alike(a, b) {
    let both = 0;
    a.forEach((v, c) => { both += Math.min(v, b.get(c) || 0); });
    const all = size(a) + size(b);
    return all ? 2 * both / all : 0;
  }
  function textOf(p) {
    if (p.shown == null) {
      const h = html(p.math.tex, true), n = document.createElement('span');
      n.innerHTML = h || '';
      p.shown = n.textContent || '';
    }
    return p.shown;
  }

  // What to change on a screen: Map row -> {cuts: [{a, b, p, first}]} | {block: p, n, a} | {off: true}
  // `width`: the columns that the page has room for (a wider table becomes a table of the page).
  const LINES = /^[\s─━│┃┄┈═║┌┐└┘├┤┬┴┼╭╮╯╰╞╪╡╒╤╕╘╧╛╟╢╫╠╬╣╔╦╗╚╩╝┏┓┗┛┠┨┯┷┿┝┥┢┪┡┩╇]+$/;
  const BORDER = /[┌┐└┘├┤┬┴┼╭╮╯╰╞╪╡╤╧╪╬╇┿]/;
  function plan(rows, known, width) {
    const out = new Map();
    if (!known.by.size && !known.rows.length && !known.loose.length && !(width && known.tables.length)) return out;
    if (width && known.tables.length) wide(rows, known, width, out);
    const { text, at } = stream(rows);
    const start = (r) => rows[r].length - rows[r].trimStart().length, end = (r) => rows[r].trimEnd().length;
    const cut = (r, c) => { if (!out.has(r)) out.set(r, { cuts: [] }); out.get(r).cuts.push(c); };
    for (let i = 0; i + 1 < text.length; i++) {
      const list = known.by.get(text[i] + text[i + 1]);
      if (!list) continue;
      let p = null;
      list.forEach(q => {
        if ((!p || q.raw.length > p.raw.length) && text.startsWith(q.raw, i) &&
            text.slice(Math.max(0, i - q.pre.length), i) === q.pre && text.startsWith(q.post, i + q.raw.length)) p = q;
      });
      if (!p || out.has(at[2 * i]) && !out.get(at[2 * i]).cuts || (p.math && (!root.katex || html(p.math.tex, p.math.display) == null))) continue;
      const last = i + p.raw.length - 1;
      place(p, i, last);
      i = last;
    }
    if (root.katex) known.loose.forEach(p => {
      for (let i = text.indexOf(p.pre); i >= 0; i = text.indexOf(p.pre, i + 1)) {
        const from = i + p.pre.length, to = text.indexOf(p.post, from + 1);
        if (to < 0) return;
        const got = text.slice(from, to), r = at[2 * from];
        if (r < 0 || got.length > p.raw.length * 1.2 + 4 || got.includes(GAP) || rows[r].includes('⎛') || taken(from, to) ||
            html(p.math.tex, false) == null || alike(sign(got), sign(textOf(p))) < 0.7) continue;
        place(p, from, to - 1, true);
      }
    });
    if (known.hr) rows.forEach((t, r) => {
      if (t.trim() === '---' && !out.has(r)) cut(r, { a: start(r), b: end(r), p: { raw: '---', html: '<span class="t-hr"></span>' }, first: true });
    });

    function taken(from, to) {
      for (let k = from; k < to; k++) {
        const x = at[2 * k] >= 0 && out.get(at[2 * k]);
        if (x && (!x.cuts || x.cuts.some(c => at[2 * k + 1] >= c.a && at[2 * k + 1] < c.b))) return true;
      }
      return false;
    }
    // `all`: the signs that the stream leaves out belong to it too, up to its neighbours
    function place(p, i, last, all) {
      const r0 = at[2 * i], r1 = at[2 * last];
      let a = at[2 * i + 1], b = at[2 * last + 1] + 1;
      if (all) {
        while (a > 0 && /[\\*_]/.test(rows[r0][a - 1]) && !(at[2 * i - 2] === r0 && at[2 * i - 1] >= a - 1)) a--;
        while (/[\\*_]/.test(rows[r1][b] || '')) b++;
      }
      const table = bars(rows[r0]).length > 0;
      if (p.math && p.math.display && !table && a === start(r0) && b === end(r1)) {
        out.set(r0, { block: p, n: r1 - r0 + 1, a });
        for (let r = r0 + 1; r <= r1; r++) out.set(r, { off: true });
        return;
      }
      let first = true;
      for (let r = r0; r <= r1; r++) {
        let from = -1, to = -1;
        for (let k = i; k <= last; k++) if (at[2 * k] === r) { if (from < 0) from = at[2 * k + 1]; to = at[2 * k + 1] + 1; }
        if (from < 0) continue;
        if (r === r0) from = a;
        if (r === r1) to = b;
        if (!table && r > r0) {                          // a backslash is not in the stream
          from = start(r);
          while (r === r1 && rows[r][to] === ' ' && rows[r].slice(to).trim()) to++;
        }
        if (!table && r < r1) to = end(r);
        cut(r, { a: from, b: to, p, first });
        first = false;
      }
    }
    if (known.rows.length && root.katex) {
      for (let r = 0; r < rows.length; r++) {
        if (!rows[r].trim() || out.has(r)) continue;
        let e = r;
        while (e < rows.length && rows[e].trim() && !out.has(e)) e++;
        const mine = sign(rows.slice(r, e).join(' ')), n = size(mine);
        let best = null, score = 0.9;
        if (n > 3 && e - r < 16) known.rows.forEach(p => { const s = alike(mine, sign(textOf(p))); if (s > score) { best = p; score = s; } });
        if (best) {
          let a = Infinity;
          for (let k = r; k < e; k++) a = Math.min(a, start(k));
          out.set(r, { block: best, n: e - r, a });
          for (let k = r + 1; k < e; k++) out.set(k, { off: true });
        }
        r = e;
      }
    }
    return out;
  }

  // The rows of a table that are on the screen, when its start or its end is not: a table of these rows.
  function part(lines, tables) {
    const cross = lines.filter(t => BORDER.test(t) && LINES.test(t)).length, mine = [];
    let open = false;
    lines.forEach(t => {
      if (LINES.test(t) && t.trim()) { if (!bars(t).length || BORDER.test(t)) open = false; return; }
      const first = t.split(/[│┃]/).find(c => c.trim() || c.length > 4) || '';
      if (open && (cross > 3 || !first.trim())) mine[mine.length - 1] += ' ' + t;
      else mine.push(t);
      open = true;
    });
    let best = null, most = Math.max(1, mine.length * 0.6);
    tables.forEach(p => {
      const all = p.table.split('\n').filter((t, i) => i !== 1), hit = [];
      mine.forEach(t => { const i = all.findIndex(row => alike(sign(t), sign(row)) >= 0.85); if (i >= 0) hit.push(i); });
      if (hit.length < most) return;
      most = hit.length + 0.5;
      const a = Math.max(1, Math.min(...hit)), b = Math.max(...hit) + 1;
      const table = p.table.split('\n').slice(0, 2).concat(all.slice(a, b)).join('\n');
      best = { table, raw: table };
    });
    return best;
  }

  // Tables that are wider than the page: a phone breaks each of their rows, and nobody can read them.
  function wide(rows, known, width, out) {
    for (let r = 0; r < rows.length; r++) {
      if (!BORDER.test(rows[r]) || !LINES.test(rows[r])) continue;
      let top = r, e = r + 1, most = 0;
      while (top > 0 && bars(rows[top - 1]).length && !out.has(top - 1)) top--;
      while (e < rows.length && (bars(rows[e]).length || (LINES.test(rows[e]) && rows[e].trim()))) e++;
      for (let k = top; k < e; k++) most = Math.max(most, rows[k].trimEnd().length);
      if (most > width) {
        const mine = sign(rows.slice(top, e).join(' '));
        let best = null, score = 0.85;
        known.tables.forEach(p => { const s = alike(mine, sign(p.table)); if (s >= score) { best = p; score = s; } });
        if (!best) best = part(rows.slice(top, e), known.tables);
        if (best) {
          out.set(top, { block: best, n: e - top, a: 0 });
          for (let k = top + 1; k < e; k++) out.set(k, { off: true });
        }
      }
      r = e - 1;
    }
  }

  const same = (x) => !x ? '' : x.off ? 'off' : x.block ? 'B' + x.block.raw + '|' + x.n + '|' + x.a
    : x.cuts.map(c => [c.a, c.b, c.first ? c.p.raw : ''].join(',')).join(';');

  // ── One row of a screen, with its pieces in their place ──
  function range(row, a, b) {
    const walk = document.createTreeWalker(row, 4), r = document.createRange();
    let n = 0, begun = false;
    while (walk.nextNode()) {
      const t = walk.currentNode, end = n + t.length;
      if (!begun && a < end) { r.setStart(t, a - n); begun = true; }
      if (begun && b <= end) { r.setEnd(t, b - n); return r; }
      n = end;
    }
    if (!begun) return null;
    r.setEnd(row, row.childNodes.length);
    return r;
  }

  function pieceNode(c) {
    if (!c.first) return null;
    if (c.p.math) return mathNode(Object.assign({}, c.p.math, { display: false }));
    if (!c.p.html) return null;
    const n = document.createElement('span');
    n.className = 't-html';
    n.innerHTML = c.p.html;
    return n;
  }

  // `row` has the text of the screen row. The rest of a line moves to the left; a table keeps its columns.
  function dress(row, text, cuts) {
    const cols = bars(text), nodes = [];
    const put = (box, c, off) => {
      const r = range(box, c.a - off, c.b - off), n = pieceNode(c);
      if (!r) return;
      r.deleteContents();
      if (n) { r.insertNode(n); nodes.push([n, c]); }
    };
    cuts = cuts.slice().sort((x, y) => y.a - x.a);
    if (!cols.length) { cuts.forEach(c => put(row, c, 0)); return nodes; }
    for (let k = cols.length; k >= 0; k--) {
      const a = k ? cols[k - 1] + 1 : 0, b = k < cols.length ? cols[k] : text.length, mine = cuts.filter(c => c.a >= a && c.b <= b);
      if (!mine.length) continue;
      const r = range(row, a, b), cell = document.createElement('span');
      if (!r) continue;
      cell.className = 't-cell';
      cell.style.setProperty('--n', b - a + (text.slice(a, b).match(WIDE) || []).length);
      cell.appendChild(r.extractContents());
      r.insertNode(cell);
      mine.forEach(c => put(cell, c, a));
    }
    return nodes;
  }

  function block(row, x) {
    row.textContent = '';
    row.style.setProperty('--n', x.n);
    row.style.setProperty('--a', x.a);
    if (x.block.math) return row.appendChild(mathNode(Object.assign({}, x.block.math, { display: true })));
    const n = row.appendChild(document.createElement('div'));
    n.className = 't-table';
    render(n, x.block.table);
    return n;
  }

  // ── The terminal of a session ──
  const KEEP = 80, ASK_MS = 3000, ASK_MAX = 15000;

  function screen(name, again) {
    let known = pieces([]), texts = [], offset = null, src = '', busy = false, gone = false;
    let askedAt = 0, wait = ASK_MS, timer = null, version = 0, formulas = false, tries = 0, last = '';
    const news = () => { version++; if (!gone) again(); };

    async function ask() {
      busy = true;
      askedAt = Date.now();
      let got = 0;
      try {
        const q = offset == null ? '' : '?offset=' + offset + '&src=' + encodeURIComponent(src);
        const resp = await fetch('/api/reader/' + encodeURIComponent(name) + q);
        const d = resp.ok ? await resp.json() : null;
        if (d && !d.error) {
          if (d.reset || offset == null) texts = [];
          offset = d.offset;
          src = d.src || '';
          const said = (d.units || []).filter(u => u.role === 'assistant' && u.text).map(u => u.text);
          got = said.length;
          if (got) {
            texts = texts.concat(said).slice(-KEEP);
            known = pieces(texts);
            formulas = texts.some(hasMath);
          }
        }
      } catch (e) { /* the screen stays as the program drew it */ }
      busy = false;
      wait = got ? ASK_MS : Math.min(ASK_MAX, wait * 2);
      if (gone) return;
      if (formulas && !root.katex) { told.add(news); ensureMath().catch(() => {}); }
      if (got) news();
      else if (tries++ < 5) later(wait);                    // the screen is there before the transcript
    }
    const later = (ms) => { if (!timer) timer = setTimeout(() => { timer = null; if (!gone) again(); }, ms); };

    // Rows that look raw and are not known: the transcript may have more by now.
    function check(rows, out) {
      if (busy || timer || gone) return;
      const open = rows.filter((t, r) => !out.has(r) && utils().RAW.test(t)).join('\n');
      if (!open) return;
      if (open !== last) { last = open; tries = 0; } else if (tries >= 5) return;
      if (offset != null && root.katex == null && formulas) return;                  // KaTeX is on its way
      const left = askedAt ? askedAt + wait - Date.now() : 0;
      if (left <= 0) ask(); else later(left);
    }

    // `box`: its children are the rows of `list` (utils.js renderAnsiToLineList), each a line of HTML.
    let columns = 0, wideAt = 0;
    function view(box, list) {
      if (known.tables.length && box.clientWidth !== wideAt) {
        const probe = box.appendChild(document.createElement('div'));
        probe.style.cssText = 'position:absolute;visibility:hidden;width:100ch';
        columns = Math.floor((box.clientWidth - 8) * 100 / (probe.getBoundingClientRect().width || 1e9));
        probe.remove();
        wideAt = box.clientWidth;
        if (!root.DOMPurify) utils().ensureMarked().then(news, () => {});
      }
      const rows = list.map(l => l.text || ''), out = plan(rows, known, root.DOMPurify && columns), nodes = box.children;
      for (let i = 0; i < list.length; i++) {
        const n = nodes[i], x = out.get(i), want = x ? same(x) + GAP + list[i].inner : '';
        if (!n || (n._rich || '') === want) continue;
        n.innerHTML = list[i].inner;
        n.className = list[i].cls + (!want ? '' : x.off ? ' t-off' : x.block ? ' t-block' : ' t-rich');
        n._rich = want;
        if (x && x.cuts) dress(n, rows[i], x.cuts);
        else if (x && x.block) { const m = block(n, x); if (x.block.math) fit(m, Infinity, box.clientWidth - 24, 0.7); }
      }
      check(rows, out);
    }

    // xterm.js draws on a canvas: a changed row lies over it.
    let layer = null, before = '', shown = new Map();
    function pty(term, host) {
      const area = host.querySelector('.xterm-screen'), b = term.buffer.active;
      if (!area || gone) return;
      const h = area.clientHeight / term.rows, w = area.clientWidth / term.cols, rows = [];
      for (let y = 0; y < term.rows; y++) { const l = b.getLine(b.viewportY + y); rows.push(l ? l.translateToString(true) : ''); }
      const key = [version, h, w, rows.join('\n')].join('|');
      if (key === before) return;
      before = key;
      const out = plan(rows, known), next = new Map();
      if (out.size && !layer) {
        layer = area.appendChild(document.createElement('div'));
        layer.className = 'term-rich';
        term.onSelectionChange(() => layer.classList.toggle('t-off', term.hasSelection()));     // what is copied is the source
      }
      const blank = (y) => y >= 0 && y < rows.length && !rows[y].trim();
      out.forEach((x, y) => {
        if (x.off) return;                               // the block lies over it
        const id = [y, h, w, rows[y], same(x)].join('|');
        let n = shown.get(id);
        if (!n) {
          n = document.createElement('div');
          n.className = 'tline' + (x.block ? ' t-block' : bars(rows[y]).length ? ' t-rich t-cells' : ' t-rich');
          n.style.cssText = 'top:' + y * h + 'px;height:' + (x.n || 1) * h + 'px;line-height:' + h + 'px;font-size:' + term.options.fontSize +
            'px;letter-spacing:' + (w - term.options.fontSize * 0.6).toFixed(3) + 'px;--cell:' + w + 'px';
          layer.appendChild(n);
          if (x.cuts) {
            n.innerHTML = rowHtml(term, b.getLine(b.viewportY + y), b);
            dress(n, rows[y], x.cuts).forEach(([p, c]) => { if (c.p.math) fit(p, h * 1.3, area.clientWidth); });
          } else if (x.block) fit(block(n, x), (x.n + (blank(y - 1) && blank(y + x.n) ? 2 : 0)) * h, area.clientWidth - x.a * w);
        }
        next.set(id, n);
      });
      shown.forEach((n, id) => { if (!next.has(id)) n.remove(); });
      shown = next;
      check(rows, out);
    }

    return {
      view, pty,
      stop() { gone = true; clearTimeout(timer); told.delete(news); shown.forEach(n => n.remove()); shown.clear(); },
    };
  }

  function fit(node, h, w, least) {
    fitNow(node, h, w, least);
    fontsCame(() => { if (node.isConnected) { node.style.fontSize = ''; fitNow(node, h, w, least); } });
  }
  function fitNow(node, h, w, least) {
    const k = node.querySelector('.katex-display > .katex, .katex') || node, r = k.getBoundingClientRect();
    const by = Math.min(1, h / (r.height || 1), w / (r.width || 1));
    if (by < 1) node.style.fontSize = Math.max(least || 0.5, by).toFixed(3) + 'em';
  }

  // A row of xterm's buffer as HTML, with its colours.
  function rowHtml(term, line, buffer) {
    const U = utils(), cell = buffer.getNullCell(), segs = [];
    const colour = (def, rgb, n) => (def ? null : rgb ? '#' + n.toString(16).padStart(6, '0') : U.color256(n));
    let was = '';
    for (let x = 0; x < line.length; x++) {
      line.getCell(x, cell);
      if (!cell.getWidth()) continue;                    // the second half of a wide character
      let fg = colour(cell.isFgDefault(), cell.isFgRGB(), cell.getFgColor()), bg = colour(cell.isBgDefault(), cell.isBgRGB(), cell.getBgColor());
      if (cell.isInverse()) [fg, bg] = [bg || 'var(--ansi-background)', fg || 'var(--ansi-foreground)'];
      const s = { fg, bg, bold: !!cell.isBold(), dim: !!cell.isDim(), italic: !!cell.isItalic(), underline: !!cell.isUnderline() }, id = JSON.stringify(s);
      if (id !== was) { segs.push(Object.assign(s, { text: '' })); was = id; }
      segs[segs.length - 1].text += cell.getChars() || ' ';
    }
    return U.segmentsToHTML(segs);
  }

  // A copy of a formula is its source, not the signs of its drawing.
  function copied(e) {
    const s = root.getSelection && root.getSelection();
    if (!s || s.isCollapsed || !s.rangeCount || e.defaultPrevented) return;
    const part = s.getRangeAt(0).cloneContents(), found = part.querySelectorAll('.r-math');
    if (!found.length) return;
    found.forEach(n => {
      const d = n.classList.contains('disp') ? '$$' : '$';
      n.replaceWith(document.createTextNode(d + n.getAttribute('aria-label') + d));
    });
    const box = document.body.appendChild(document.createElement('div'));
    box.style.cssText = 'position:fixed;left:-9999px;white-space:pre-wrap';
    box.appendChild(part);
    e.clipboardData.setData('text/plain', box.innerText);
    box.remove();
    e.preventDefault();
  }
  if (typeof document !== 'undefined' && document.addEventListener) document.addEventListener('copy', copied);

  const api = { split, render, hasMath, ensureMath, onLate: (fn) => told.add(fn), screen, pieces, plan, dress, norm };
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (root) root.ClankerRich = api;
})(typeof self !== 'undefined' ? self : (typeof globalThis !== 'undefined' ? globalThis : null));
