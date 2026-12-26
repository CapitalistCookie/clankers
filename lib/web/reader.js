// reader.js — Chat: a session's conversation as reflowed HTML, with a live panel below it.
// For Claude Code (`cc`) and Antigravity (`agy`) sessions, on phone and desktop.
// Data: GET /api/reader/<session> (serve.handle_reader): ?offset=&src=&wait= (news, held by the
//       server until there is some), ?before= (older units), ?find= (search in all of it).
// The live panel shows the session's real screen rows. They come from the socket of live.js
// through readerFrame(); keys go out through its sendNamed() and sendText().
// The colours of code, diffs and paths come from highlight.js, when a unit is near the screen.
// Styles live in lib/web/app.css. docs/MOBILE-READER.md describes the whole.

(function () {
  'use strict';

  const WAIT_S = 25;            // one request waits this long for news
  const NEAR = 40;              // px from the end that still count as "at the end"
  const DOM_MAX = 1500, DOM_KEEP = 1000;
  const CLOSED_ROWS = 3;        // screen rows shown while the panel is closed
  const UNSEEN_MS = 15000;      // a sent message that has not come back by now is not "sending"
  const DIFF_ROWS = 10;         // rows of a diff before a tap, as in the terminal
  const NL = String.fromCharCode(10);

  let R = null;                 // the open chat; every async step checks that it is still this one

  function esc(t) {
    if (typeof ClankerUtils !== 'undefined' && ClankerUtils.escapeHtml) {
      return ClankerUtils.escapeHtml(t);
    }
    if (t == null) return '';
    return String(t)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function ensureMarkedLoaded() {
    return Promise.all([ClankerUtils.ensureMarked(), ClankerUtils.ensureRich()]).then(() => {
      ClankerRich.onLate(formulasCame);
    }).catch(() => {});
  }
  const formulasCame = () => { if (R) layoutMoved(R); };

  // KaTeX first, when these messages have formulas: then they do not change their size on the page.
  function formulas(units) {
    if (!window.ClankerRich || !units.some(u => u.role === 'assistant' && ClankerRich.hasMath(u.text))) return null;
    return Promise.race([ClankerRich.ensureMath().catch(() => {}), new Promise(done => setTimeout(done, 1500))]);
  }

  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text).catch(() => fallbackCopy(text));
    }
    return fallbackCopy(text);
  }

  function fallbackCopy(text) {
    try {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      ta.remove();
    } catch (e) {}
    return Promise.resolve();
  }

  function decorateCodeBlocks(rootEl) {
    if (!rootEl || !rootEl.querySelectorAll) return;
    rootEl.querySelectorAll('pre').forEach(pre => {
      if (pre.querySelector('.r-copy-btn')) return;
      const code = pre.querySelector('code');
      const targetText = () => (code ? code.textContent : pre.textContent) || '';
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'r-copy-btn';
      btn.textContent = 'Copy';
      btn.title = 'Copy code block';
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        copyText(targetText()).then(() => {
          btn.textContent = 'Copied';
          btn.classList.add('copied');
          setTimeout(() => {
            btn.textContent = 'Copy';
            btn.classList.remove('copied');
          }, 1600);
        });
      });
      pre.classList.add('r-code-pre');
      pre.appendChild(btn);
    });
  }

  const el = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  };
  // Each write costs a layout, also of a text that is the same.
  const write = (n, text) => { if (n.textContent !== text) n.textContent = text; };
  const button = (cls, label, title, fn) => {
    const b = el('button', cls, label);
    b.type = 'button';
    b.title = title;
    b.setAttribute('aria-label', title);
    b.addEventListener('click', fn);
    return b;
  };

  // ── One unit of the conversation ──
  function markdown(text) {
    const md = el('div', 'r-md');
    try {
      ClankerRich.render(md, text);
    } catch (e) {                                       // a file did not come: the text as it is
      md.innerHTML = '<p>' + esc(text) + '</p>';
    }
    decorateCodeBlocks(md);
    return md;
  }

  function cutNote(shown, cut) {
    return el('div', 'r-cut', 'cut here: ' + shown.length.toLocaleString() + ' of ' + cut.toLocaleString() + ' characters shown');
  }

  // A line that opens on a tap; what is inside is built at the first tap.
  function foldable(row, build) {
    let built = false;
    row.addEventListener('click', (e) => {
      if (e.target && e.target.closest && e.target.closest('.r-res-full')) return;   // selecting text in it
      if (!built) { build(); built = true; }
      row.classList.toggle('open');
      if (R) userMoved(R);
    });
  }

  function resultRow(b) {
    const row = el('div', 'r-res' + (b.ok ? '' : ' err'));
    const full = b.text == null ? '' : String(b.text);
    const head = row.appendChild(el('div', 'r-res-head', b.head || full.split(NL)[0] || (b.ok ? '(no output)' : 'error')));
    if (b.edit) head.textContent = changed(b.diffs[0]);
    if (b.cut) row.appendChild(el('span', 'r-cut-mark', 'cut'));
    foldable(row, () => {
      const out = el('pre', 'r-res-full' + (b.ok ? ' r-out' : ''), full);
      if (b.path) out.dataset.path = b.path;
      row.appendChild(out);
      if (b.cut) row.appendChild(cutNote(full, b.cut));
      colour(row);
    });
    return row;
  }

  const count = (n) => n + (n === 1 ? ' line' : ' lines');
  const changed = (d) => [d.add && 'Added ' + count(d.add), d.del && (d.add ? 'removed ' : 'Removed ') + count(d.del)].filter(Boolean).join(', ');

  // The first rows of a changed file. A Bash command can change more than one: each has its path.
  function diffBox(d, named) {
    const box = el('div', 'r-diff');
    if (named) {
      const head = box.appendChild(el('div', 'r-diff-head'));
      head.appendChild(el('span', 'r-path', d.path));
      head.appendChild(document.createTextNode(' · ' + changed(d)));
    }
    const rows = d.hunks.reduce((n, h) => n + h.lines.length, 0), all = d.rows || rows;
    box.appendChild(ChatColours.diff(d, 0, DIFF_ROWS));
    if (all <= DIFF_ROWS) return box;
    const more = box.appendChild(button('r-diff-more', '… ' + (all - DIFF_ROWS) + ' more rows', 'Show the whole change', () => {
      more.remove();
      const rest = el('div');
      rest.appendChild(ChatColours.diff(d, DIFF_ROWS, rows));
      if (all > rows) rest.appendChild(el('div', 'r-cut', 'cut here: ' + rows + ' of ' + all + ' rows shown'));
      box.appendChild(rest);
      colour(rest);
      if (R) userMoved(R);
    }));
    return box;
  }

  const colour = (node) => { if (R && R.colours) R.colours.add(node); };

  function askBox(asks) {
    const box = el('div', 'r-ask');
    asks.forEach(a => {
      box.appendChild(el('div', 'r-ask-q', a.q));
      const ol = el('ol', 'r-ask-opts');
      (a.options || []).forEach(o => {
        const li = el('li', '', o.label);
        if (o.desc) li.appendChild(el('div', 'r-ask-desc', o.desc));
        ol.appendChild(li);
      });
      box.appendChild(ol);
      if (a.multi) box.appendChild(el('div', 'r-ask-desc', 'more than one answer is possible'));
    });
    return box;
  }

  // agy: what a tool did to a file is in its call, and the result has only a sentence. Both have
  // the number of the step. After this the result has what a result of Claude has.
  function joined(r, u) {
    (u.tools || []).forEach(t => { if (t.step != null) r.calls[t.step] = t; });
    const t = u.step != null && r.calls[u.step], b = t && (u.bodies || [])[0];
    if (!b) return u;
    delete r.calls[u.step];
    const text = b.text || '', end = text.indexOf(NL);
    if (t.path) {
      b.path = t.path;
      if (end > 0 && /^(?:Showing lines|Partial read) /.test(text)) { b.head = text.slice(0, end); b.text = text.slice(end + 1); }
    }
    if (t.diffs && b.ok) {
      const at = / starting at line ([0-9]+)/.exec(text);
      if (at) t.diffs.filter(d => d.free).forEach(d => {
        d.free = false;
        d.hunks.forEach(h => { h.old += at[1] - 1; h.at += at[1] - 1; });
      });
      b.diffs = t.diffs;
      b.edit = true;
    }
    return u;
  }

  function unitNode(u) {
    let wrap;
    if (u.role === 'user') {
      wrap = el('div', 'r-user', u.text || '');
      if (u.cut) wrap.appendChild(cutNote(u.text, u.cut));
    } else if (u.role === 'note') {
      wrap = el('div', 'r-fold');
      wrap.appendChild(el('div', 'r-fold-head', u.label));
      if (u.text) {
        wrap.classList.add('has-body');
        foldable(wrap, () => {
          wrap.appendChild(el('pre', 'r-res-full', u.text));
          if (u.cut) wrap.appendChild(cutNote(u.text, u.cut));
        });
      }
    } else if (u.role === 'result') {
      wrap = el('div', 'r-result');
      (u.bodies || []).forEach(b => {
        wrap.appendChild(resultRow(b));
        (b.diffs || []).forEach(d => wrap.appendChild(diffBox(d, !b.edit)));
      });
    } else {
      wrap = el('div', 'r-asst' + (u.error ? ' r-unit-err' : ''));
      if (u.error) wrap.appendChild(el('div', 'r-err-badge', 'Error'));
      if (u.text) wrap.appendChild(markdown(u.text));
      if (u.tools && u.tools.length) {
        const block = el('div', 'r-tools');
        u.tools.forEach(t => {
          const line = el('div', 'r-tool');
          line.appendChild(el('span', 'tn', t.ask ? 'Question' : t.plan ? 'Plan' : t.name));
          if (!t.ask && !t.plan && t.detail) {
            const kind = t.name === 'Bash' || t.name === 'run_command' ? 'r-cmd' : /^(?:~|\.{0,2}\/)\S*$/.test(t.detail) ? 'r-path' : '';
            line.appendChild(document.createTextNode('('));
            line.appendChild(el('span', kind, t.detail));
            line.appendChild(document.createTextNode(')'));
          }
          line.title = t.detail || t.name;
          block.appendChild(line);
          if (t.ask) block.appendChild(askBox(t.ask));
          (t.steps || []).forEach(s => block.appendChild(el('div', 'r-step ' + (s.status === 'in_progress' ? 'now' : ''),
            (s.status === 'done' || s.status === 'completed' ? '✓ ' : s.status === 'in_progress' ? '● ' : '○ ') + s.text)));
          if (t.plan) { const p = markdown(t.plan); p.classList.add('r-ask'); block.appendChild(p); }
        });
        wrap.appendChild(block);
      }
    }
    wrap._at = u.at;
    if (u.role === 'assistant' || u.role === 'result') colour(wrap);
    return wrap;
  }

  // ── Following the newest message ──
  // `following` changes only when the PERSON scrolls. When the list itself changes size (the
  // keyboard opens, the panel grows, text arrives) a following chat goes to the end again.
  const gap = (r) => r.feed.scrollHeight - r.feed.scrollTop - r.feed.clientHeight;
  function sized(r) { r.h = r.feed.clientHeight; r.sh = r.feed.scrollHeight; }
  function pin(r) { r.feed.scrollTop = r.feed.scrollHeight; sized(r); }
  function layoutMoved(r) { if (r.following) pin(r); else sized(r); }
  function userMoved(r) {
    sized(r);
    r.following = gap(r) < NEAR;
    if (r.following) r.fresh = 0;
    paintNewest(r);
  }
  function toNewest(r) { r.following = true; r.fresh = 0; pin(r); paintNewest(r); }
  function paintNewest(r) {
    r.newest.classList.toggle('show', !r.following);
    const label = '↓ newest' + (r.fresh ? ' (' + r.fresh + ')' : '');
    write(r.newest, label);
  }
  function onScroll(r) {
    if (R !== r) return;
    const byLayout = r.feed.clientHeight !== r.h || r.feed.scrollHeight !== r.sh;
    if (byLayout && Date.now() - r.handAt > 1500) { layoutMoved(r); return; }
    userMoved(r);
    if (r.feed.scrollTop < 200) loadOlder(r);
  }

  const oneLine = (t) => String(t || '').replace(/\s+/g, ' ').trim();

  // The queue went back into a prompt: these are not on their way any more. Returns the
  // text as it was sent: a screen (agy) gives it back with line ends of its own.
  function tookBack(r, text) {
    const bare = (t) => String(t || '').replace(/\s+/g, ''), all = bare(text);
    const mine = r.pending.filter(p => bare(p.text) && all.includes(bare(p.text)));
    mine.forEach(p => { r.pending.splice(r.pending.indexOf(p), 1); p.node.remove(); });
    const sent = mine.map(p => p.text).join(NL);
    return bare(sent) === all ? sent : text;
  }
  window.readerTookBack = (text) => (R ? tookBack(R, text) : text);

  function append(r, units) {
    let news = 0;
    units.forEach(u => {
      if (u.role === 'queued' || u.role === 'user') {
        const i = r.pending.findIndex(p => oneLine(p.text) === oneLine(u.text));
        if (i >= 0 && u.role === 'queued') r.pending[i].waits();
        if (i >= 0 && u.role === 'user') r.pending.splice(i, 1)[0].node.remove();
      }
      if (u.role === 'result' && r.pending.length) {
        // typed while a question was open: it is the answer, and stands in the question's result
        const said = oneLine((u.bodies || []).map(b => b.text).join(' '));
        const agy = said.split(/(?:^| )A[0-9]+: /).slice(1);          // agy writes "A1: the answer"
        const a = r.pending.findIndex(p => said.includes('"' + oneLine(p.text) + '"') || agy.includes(oneLine(p.text)));
        if (a >= 0) r.pending.splice(a, 1)[0].node.remove();
      }
      if (u.role === 'unqueued') { tookBack(r, u.text); return; }
      if (u.role === 'queued') return;
      if (r.pending.length) r.feed.insertBefore(unitNode(joined(r, u)), r.pending[0].node);
      else r.feed.appendChild(unitNode(joined(r, u)));
      if (u.role !== 'note') { r.last = u; news++; }
    });
    if (r.following) {
      if (r.feed.children.length > DOM_MAX) {
        while (r.feed.children.length > DOM_KEEP) r.feed.firstElementChild.remove();
        r.earliest = r.feed.firstElementChild._at;     // scrolling up loads them again
        r.atStart = false;
      }
      pin(r);
    } else {
      r.fresh += news;
      sized(r);
      paintNewest(r);
    }
    if (r.searchOpen && r.searchInput.value.trim()) applySearch(r, false);
  }

  // ── News: one request that the server holds until there is some ──
  const STEP_MS = 140, AHEAD = 4;
  const sleep = (r, ms) => new Promise(done => { r.wake = done; r.timer = setTimeout(done, ms); });

  async function follow(r) {
    const my = ++r.loop;
    const mine = () => R === r && r.loop === my && !r.paused;
    const ready = ensureMarkedLoaded();
    while (mine()) {
      let rest = 3000;
      if (!document.hidden) {
        try { rest = await askNews(r, mine, ready); } catch (e) { rest = 3000; }
      }
      if (mine() && rest) await sleep(r, rest);
    }
  }

  async function askNews(r, mine, ready) {
    const first = r.offset == null, t0 = Date.now();
    const q = first ? '' : '?offset=' + r.offset + '&src=' + encodeURIComponent(r.src || '') +
      '&st=' + encodeURIComponent(r.status || '') + '&wait=' + WAIT_S;
    r.abort = typeof AbortController === 'function' ? new AbortController() : null;
    const resp = await fetch('/api/reader/' + encodeURIComponent(r.name) + q, r.abort ? { signal: r.abort.signal } : {});
    if (!mine() || !resp.ok) return 3000;
    const data = await resp.json();
    await ready;
    if (!mine()) return 0;
    const moved = (data.status || '') !== r.status;
    r.status = data.status || '';
    r.answered = true;
    if (data.error) {                                   // whatever is on the page stays
      say(r, data.error === 'ended' ? 'This session has ended.'
        : data.error === 'unreachable' ? 'The host of this session does not answer.'
          : r.units ? '' : 'No conversation yet.');
      r.wrap.classList.toggle('no-talk', !r.units && !!r.live);
      paintLive(r);
      return 3000;
    }
    say(r, '');
    await formulas(data.units);
    if (!mine()) return 0;
    if (data.reset) {                                   // the first page, or another conversation (/clear)
      while (r.feed.firstChild) r.feed.firstChild.remove();
      r.pending.forEach(p => r.feed.appendChild(p.node));
      r.earliest = data.start;
      r.atStart = data.start <= 0;
      if (r.atStart && data.units.length) r.feed.appendChild(el('div', 'r-note', '· session start ·'));
      r.units = 0;
      r.last = null;
    }
    r.src = data.src;
    r.agent = data.agent;
    r.offset = data.offset;
    r.units += data.units.length;
    if (!r.units) say(r, 'No conversation yet.');
    r.wrap.classList.toggle('no-talk', !r.units && !!r.live);
    append(r, data.units);
    paintLive(r);
    // Again at once: the server waits for news. One that does not wait is asked slowly.
    if (data.more) return 0;
    return data.units.length || moved || Date.now() - t0 > 1000 ? pace(r) : 3000;
  }

  // ms until the next request. A flood of records (tool calls) is read in steps: after AHEAD quick
  // answers there is one for each STEP_MS, or each record costs a request, a layout and a paint.
  function pace(r) {
    const now = Date.now();
    r.due = Math.max(r.due || 0, now - AHEAD * STEP_MS) + STEP_MS;
    return Math.max(0, r.due - now);
  }

  function say(r, text) {
    write(r.note, text);
    r.note.classList.toggle('show', !!text);
  }

  // ── Older units ──
  async function loadOlder(r, until) {
    if (r.loadingOlder || r.atStart || !(r.earliest > 0) || R !== r) return false;
    r.loadingOlder = true;
    r.feed.querySelectorAll('.r-note').forEach(n => n.remove());
    const marker = el('div', 'r-note', 'loading earlier…');
    r.feed.insertBefore(marker, r.feed.firstChild);
    let ok = false;
    try {
      const src = r.src;
      const resp = await fetch('/api/reader/' + encodeURIComponent(r.name) + '?before=' + r.earliest + (until ? '&until=' + until : ''));
      if (!resp.ok) throw new Error('HTTP ' + resp.status);
      const data = await resp.json();
      if (R !== r || r.src !== src) return false;
      if (data.error) throw new Error(data.error);
      marker.remove();
      const before = r.feed.scrollHeight, at = r.feed.scrollTop;
      const first = r.feed.firstChild;
      if (data.at_start) r.feed.insertBefore(el('div', 'r-note', '· session start ·'), first);
      data.units.forEach(u => r.feed.insertBefore(unitNode(joined(r, u)), first));
      r.feed.scrollTop = at + r.feed.scrollHeight - before;
      sized(r);
      r.earliest = data.start;
      r.atStart = !!data.at_start;
      ok = true;
    } catch (e) {
      if (R === r) {
        r.feed.insertBefore(button('r-note r-retry', 'Could not load earlier. Tap to retry', 'Load earlier messages',
          () => loadOlder(r, until)), r.feed.firstChild);
      }
    } finally {
      marker.remove();
      r.loadingOlder = false;
    }
    return ok;
  }

  // ── Search: marks in what is loaded, and the places in the rest from the server ──
  function clearMarks(root) {
    root.querySelectorAll('mark.rs-hit').forEach(m => {
      const parent = m.parentNode;
      if (!parent) return;
      parent.replaceChild(document.createTextNode(m.textContent || ''), m);
      if (parent.normalize) parent.normalize();
    });
  }

  // The text of one paragraph, cell or code block is searched as one: a match can go over the
  // edge of a coloured or a bold word. One hit is a list of marks, one for each piece.
  const INLINE = /^(?:A|B|CODE|DEL|EM|I|SPAN|STRONG)$/;
  function highlightInNode(root, qLower, qLen, hits) {
    if (!root || typeof document.createTreeWalker !== 'function') return;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    const texts = [];                                    // [{block, text, nodes: [[start, node]]}]
    for (let n; (n = walker.nextNode());) {
      let p = n.parentNode;
      if (p.classList.contains('r-copy-btn') || p.classList.contains('r-pending-state')) continue;
      while (p !== root && INLINE.test(p.tagName) && !p.classList.contains('d-row')) p = p.parentNode;
      let t = texts[texts.length - 1];
      if (!t || t.block !== p) texts.push(t = { block: p, text: '', nodes: [] });
      t.nodes.push([t.text.length, n]);
      t.text += n.nodeValue;
    }
    for (const t of texts) {
      const lower = t.text.toLowerCase(), found = [];
      for (let at = lower.indexOf(qLower); at !== -1; at = lower.indexOf(qLower, at + qLen)) found.push([at, []]);
      if (!found.length) continue;
      hits.push(...found.map(f => f[1]));
      t.nodes.forEach(([start, node]) => {               // the last piece first: splitText keeps the front
        const end = start + node.nodeValue.length;
        for (let i = found.length - 1; i >= 0; i--) {
          const from = Math.max(found[i][0], start), to = Math.min(found[i][0] + qLen, end);
          if (from >= to) continue;
          node.splitText(to - start);
          const word = node.splitText(from - start), mark = el('mark', 'rs-hit');
          word.replaceWith(mark);
          mark.appendChild(word);
          found[i][1].push(mark);
        }
      });
    }
  }

  const paintHit = (r) => r.hits.forEach((marks, i) => marks.forEach(m => m.classList.toggle('rs-hit-cur', i === r.hit)));

  function openHit(r) {
    paintHit(r);
    const marks = r.hits[r.hit];
    if (!marks || !marks[0].scrollIntoView) return;
    marks[0].scrollIntoView({ block: 'center' });
    userMoved(r);
  }

  function markAll(r) {
    clearMarks(r.feed);
    r.hits = [];
    const q = r.searchInput.value.trim().toLowerCase();
    if (q) for (const n of r.feed.children) if (!n.classList.contains('r-note')) highlightInNode(n, q, q.length, r.hits);
    r.colours.marked();
  }

  const earlierHits = (r) => r.found.filter(h => r.earliest > 0 && h.at < r.earliest);

  function paintCount(r) {
    const n = r.hits.length, more = earlierHits(r).length;
    const q = r.searchInput.value.trim();
    r.searchCount.textContent = !q ? '' : (n ? (r.hit + 1) + '/' + n : more ? '' : '0 matches') +
      (more ? (n ? ' · ' : '') + more + (r.foundMore ? '+' : '') + ' earlier' : '');
    r.searchEarlier.disabled = !more;
  }

  // Marks every hit in the loaded units. `keep`: the mark at this place stays the current one.
  function applySearch(r, scroll) {
    const cur = r.hits[r.hit], unit = cur && cur[0].closest ? cur[0].closest('.reader-feed > *') : null;
    markAll(r);
    if (r.hit >= r.hits.length) r.hit = r.hits.length - 1;
    if (r.hit < 0 && r.hits.length) r.hit = 0;
    if (!scroll && unit) {
      const i = r.hits.findIndex(m => unit.contains && unit.contains(m[0]));
      if (i >= 0) r.hit = i;
    }
    if (scroll) openHit(r);
    else paintHit(r);
    paintCount(r);
  }

  function searchTyped(r) {
    r.hit = r.hits.length ? 0 : -1;
    r.found = [];
    applySearch(r, false);
    r.hit = r.hits.length - 1;                           // the newest match first
    openHit(r);
    paintCount(r);
    clearTimeout(r.findTimer);
    const q = r.searchInput.value.trim();
    if (q.length < 2) return;
    r.findTimer = setTimeout(async () => {
      try {
        const resp = await fetch('/api/reader/' + encodeURIComponent(r.name) + '?find=' + encodeURIComponent(q));
        const data = resp.ok ? await resp.json() : {};
        if (R !== r || r.searchInput.value.trim() !== q) return;
        r.found = data.hits || [];
        r.foundMore = !!data.more;
        paintCount(r);
      } catch (e) { /* what is loaded is still searched */ }
    }, 250);
  }

  async function searchEarlier(r) {
    const next = earlierHits(r).pop();
    if (!next) return;
    r.searchCount.textContent = 'loading…';
    while (R === r && r.earliest > next.at) if (!await loadOlder(r, next.at)) break;
    if (R !== r) return;
    applySearch(r, false);
    const node = [...r.feed.children].find(n => n._at === next.at);
    if (node) {
      let i = -1;
      r.hits.forEach((m, k) => { if (node.contains(m[0])) i = k; });
      if (i < 0 && node.scrollIntoView) { node.scrollIntoView({ block: 'center' }); userMoved(r); }  // it is inside a folded text
      else { r.hit = i; openHit(r); }
    }
    paintCount(r);
  }

  function searchStep(r, dir) {
    if (dir < 0 && r.hit <= 0 && earlierHits(r).length) { searchEarlier(r); return; }
    if (!r.hits.length) return;
    r.hit = (r.hit + dir + r.hits.length) % r.hits.length;
    openHit(r);
    paintCount(r);
  }

  function toggleSearch(r, force) {
    r.searchOpen = force == null ? !r.searchOpen : !!force;
    r.searchBar.classList.toggle('open', r.searchOpen);
    if (r.searchOpen) { r.searchInput.focus(); return; }
    r.searchInput.value = '';
    r.hit = -1;
    r.found = [];
    clearMarks(r.feed);
    r.hits = [];
    r.colours.marked();
    paintCount(r);
  }

  function buildSearchBar(r) {
    const bar = el('div', 'reader-search');
    const toggle = button('rs-toggle', 'Search', 'Search the conversation (Ctrl+F)', () => toggleSearch(r));
    if (typeof ClankerUtils !== 'undefined' && ClankerUtils.ICONS && ClankerUtils.ICONS.search) {
      toggle.innerHTML = ClankerUtils.ICONS.search + '<span>Search</span>';
    }
    const input = r.searchInput = el('input', 'rs-input');
    input.type = 'search';
    input.placeholder = 'search the whole conversation…';
    ['autocomplete', 'autocapitalize', 'autocorrect'].forEach(a => input.setAttribute(a, 'off'));
    input.setAttribute('spellcheck', 'false');
    input.addEventListener('input', () => searchTyped(r));
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); searchStep(r, e.shiftKey ? 1 : -1); }
      else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); toggleSearch(r, false); }
    });
    r.searchCount = el('span', 'rs-count');
    r.searchEarlier = button('rs-earlier', 'earlier', 'Go to the next match in earlier messages', () => searchEarlier(r));
    r.searchEarlier.disabled = true;
    const panel = el('div', 'rs-panel');
    [input, r.searchCount,
      button('rs-prev', '‹', 'Older match', () => searchStep(r, -1)),
      button('rs-next', '›', 'Newer match', () => searchStep(r, 1)),
      r.searchEarlier,
      button('rs-close', '×', 'Close search', () => toggleSearch(r, false))].forEach(n => panel.appendChild(n));
    bar.appendChild(toggle);
    bar.appendChild(panel);
    return r.searchBar = bar;
  }

  // ── The live panel ──
  // It opens by itself when the session's OWN state says that it asks something (Claude's
  // registry record, agy's status, or a question in the transcript that has no answer), never
  // by reading the screen. The rows are the screen as it is.
  const card = (r) => (typeof _sessionByKey === 'function' ? _sessionByKey(r.name) : null) || {};
  const unanswered = (r) => !!(r.last && (r.last.tools || []).some(t => t.ask || t.plan));
  function asks(r) {
    if (r.status === 'waiting') return true;
    if (r.agent === 'agy' && unanswered(r)) return true;       // agy's own question form: its status does not say it
    if (r.status) return false;
    const c = card(r);
    return c.state === 'waiting' && c.substate === 'decision';
  }

  const WORDS = { working: 'Working', done: 'Done', idle: 'Idle', question: 'Asks you a question',
    limit: 'Usage limit reached', error: 'Stopped on an error', waiting: 'Ready for you' };
  function stateWord(r) {
    if (asks(r)) return ['ask', 'Asks you something'];
    if (r.status === 'busy' || r.status === 'shell') return ['working', WORDS.working];
    const c = card(r);
    // the card can be older than this answer: at rest here and "working" there is the old state
    const key = r.status && c.state === 'working' ? 'waiting' : WORDS[c.substate] ? c.substate : c.state;
    return [key || '', WORDS[key] || 'Screen'];
  }

  function paintLive(r) {
    if (!r.live) return;
    const now = asks(r);
    if (now !== r.asked) {                    // a new question opens it; an answer closes what was not opened by hand
      if (r.open === false) r.open = null;
      r.asked = now;
    }
    const alone = r.answered && !r.units;     // no conversation: the screen is all there is
    const open = alone || (r.open == null ? now : r.open);
    const [key, word] = stateWord(r);
    r.live.dataset.state = key;
    write(r.word, word);
    write(r.hint, alone ? '' : open ? 'hide screen' : 'show screen');
    if (open !== r.isOpen) {
      r.isOpen = open;
      r.live.classList.toggle('open', open);
      r.bar.setAttribute('aria-expanded', String(open));
      askRows(r);
      paintRows(r, true);
    }
    const gone = [];
    r.pending.forEach(p => {
      if (p.queued) return;
      const age = Date.now() - p.at, works = r.status ? r.status === 'busy' || r.status === 'shell' : card(r).state === 'working';
      // agy writes nothing about its queue: what is not there while it works, waits.
      if (r.agent === 'agy' && works && age > (p.command ? 7000 : 2500)) p.waits();
      else if (p.command && !works && age > 4000) gone.push(p);        // it opened a menu or changed a setting: no message
      else if (age > UNSEEN_MS) p.state('not in the conversation yet');
    });
    gone.forEach(p => { r.pending.splice(r.pending.indexOf(p), 1); p.node.remove(); });
  }

  // While the panel is closed the server sends only the rows that are shown.
  function askRows(r) {
    if (typeof _wsWrite !== 'function') return;
    r.rowsAt = Date.now();
    _wsWrite({ type: 'rows', n: r.isOpen ? 0 : CLOSED_ROWS });
  }

  const SGR = /\x1b\[[0-9;:]*m/g;
  const LINK = /\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/g;        // a terminal link: its text stays
  const plain = (l) => l.replace(SGR, '');
  const RULE = /^\s*[─━═]{10}/;

  // The same choice as status_rows() in lib/reader.py: under the last ruled line, or the last rows.
  function statusRows(rows) {
    rows = rows.filter(l => plain(l).trim());
    for (let i = rows.length - 1; i >= 0; i--) {
      if (!RULE.test(plain(rows[i]))) continue;
      if (i + 1 < rows.length) return rows.slice(i + 1, i + 1 + CLOSED_ROWS);
      break;
    }
    return rows.slice(-CLOSED_ROWS);
  }

  // A colour that a row does not end goes on in the next one.
  function carry(rows) {
    let on = '';
    return rows.map(l => {
      const row = on + l;
      (l.match(SGR) || []).forEach(c => { on = /\[0?m$/.test(c) ? '' : on + c; });
      return row;
    });
  }

  function paintRows(r, all) {
    if (r.frame == null || !r.live) return;
    let rows = carry(r.frame.replace(LINK, '').split(NL));
    if (r.isOpen) while (rows.length && !plain(rows[rows.length - 1]).trim()) rows.pop();
    else rows = statusRows(rows);
    if (!r.rich) r.rich = { list: [] };
    const box = r.rows, old = all ? [] : r.drawn, list = r.rich.list;
    if (all) r.rowsFollow = true;
    rows.forEach((l, i) => {
      if (old[i] === l) return;
      const n = box.children[i] || box.appendChild(el('div'));
      n.className = RULE.test(plain(l)) ? 'rl-row rl-rule' : 'rl-row';
      n.innerHTML = (typeof renderAnsiToHTML === 'function' ? renderAnsiToHTML(l) : esc(plain(l))) || '&nbsp;';
      n._rich = '';
      list[i] = { text: plain(l), inner: n.innerHTML, cls: n.className };
    });
    while (box.children.length > rows.length) box.lastElementChild.remove();
    r.drawn = rows;
    list.length = rows.length;
    if (r.isOpen) ClankerUtils.richScreen(r.rich, r.name, list.map(l => l.text), (rich) => {
      if (r.isOpen && box.children.length === list.length) { rich.view(box, list); rowsToEnd(r); }
    });
    rowsToEnd(r);
  }

  // The question stands at the end of the screen. As in the feed, only the person's hand leaves it.
  function rowsToEnd(r) {
    if (r.live && r.rowsFollow) r.rows.scrollTop = r.rows.scrollHeight;
  }

  const KEYS = [['1', '1'], ['2', '2'], ['3', '3'], ['↑', 'Up'], ['↓', 'Down'], ['⏎', 'Enter'], ['esc', 'Escape']];

  function buildLive(r) {
    r.live = el('div', 'reader-live');
    r.live.id = 'reader-live';
    r.bar = button('rl-bar', '', 'Show or hide the screen of the session', () => { r.open = !r.isOpen; paintLive(r); });
    r.word = el('span', 'rl-word');
    r.hint = el('span', 'rl-hint');
    [el('span', 'rl-dot'), r.word, r.hint].forEach(n => r.bar.appendChild(n));
    r.rows = el('div', 'rl-rows');
    r.rows.id = 'reader-status';
    let hand = 0;
    ['wheel', 'touchmove', 'pointerdown', 'keydown'].forEach(ev => r.rows.addEventListener(ev, () => { hand = Date.now(); }, { passive: true }));
    r.rows.addEventListener('scroll', () => {
      if (Date.now() - hand < 1500) r.rowsFollow = r.rows.scrollHeight - r.rows.scrollTop - r.rows.clientHeight < NEAR;
    }, { passive: true });
    const keys = el('div', 'rl-keys');
    KEYS.forEach(([label, key]) => {
      const b = button('rl-key', label, 'Send ' + key + ' to the session', () => {
        if (key.length === 1) sendText(key); else sendNamed(key);
      });
      b.addEventListener('pointerdown', (e) => { if (e.preventDefault) e.preventDefault(); });   // the phone keyboard stays as it is
      keys.appendChild(b);
    });
    [r.bar, r.rows, keys].forEach(n => r.live.appendChild(n));
    return r.live;
  }

  window.readerFrame = function (frame) {
    const r = R;
    if (!r || !r.live || r.paused || !frame) return;
    r.frame = frame;
    // Whole frames while closed: a new socket, or the first one. Ask again, not for each frame.
    if (!r.isOpen && frame.split(NL).length > CLOSED_ROWS + 1 && Date.now() - r.rowsAt > 2000) askRows(r);
    if (r.painting) return;
    r.painting = true;
    requestAnimationFrame(() => { r.painting = false; if (R === r) paintRows(r); });
  };

  // ── What live.js calls ──
  window.isReaderSearchOpen = () => !!(R && R.searchOpen);
  window.closeReaderSearch = () => { if (R && R.searchOpen) toggleSearch(R, false); };
  window.toggleReaderSearch = (force) => { if (R) toggleSearch(R, force); };
  window.readerAsks = () => !!R && asks(R);
  window.readerBusy = () => !!R && (R.status === 'busy' || R.status === 'shell');
  window.readerShowScreen = () => { if (R && R.live) { R.open = true; paintLive(R); } };      // a menu of the agent opens there

  // Your message, at once. It goes away when the transcript has it.
  window.readerSent = function (text) {
    const r = R;
    if (!r || !oneLine(text)) return;
    const node = el('div', 'r-user r-pending', text);
    const line = node.appendChild(el('div', 'r-pending-state', 'sending…'));
    const p = { text, node, at: Date.now(), command: /^\/[\w:.-]+( |$)/.test(text), queued: false, state: (t) => { line.textContent = t; } };
    p.waits = () => {
      if (p.queued) return;
      p.queued = true;
      p.state('waits until the agent reads it');
      const acts = node.appendChild(el('div', 'r-pending-acts'));
      acts.appendChild(button('r-act', 'Send now', 'The agent reads it now and not after its work', () => window.sendNow()));
      acts.appendChild(button('r-act', 'Edit', 'Take it back into the message box', () => window.boxUp(true)));
      if (r.following) toNewest(r);
    };
    r.pending.push(p);
    r.feed.appendChild(node);
    r.wrap.classList.remove('no-talk');
    toNewest(r);
  };
  window.readerSendFailed = function (text) {
    if (!R) return;
    const i = R.pending.findIndex(p => p.text === text);
    if (i >= 0) R.pending.splice(i, 1)[0].node.remove();
  };

  function start(r, connectInput) {
    document.getElementById('terminal-body').appendChild(r.wrap);
    r.paused = false;
    r.rowsAt = 0;
    r.tick = setInterval(() => { if (!document.hidden) paintLive(r); }, 1000);
    r.watch = new ResizeObserver(() => { layoutMoved(r); rowsToEnd(r); });
    r.watch.observe(r.feed);
    if (r.live) r.watch.observe(r.rows);
    if (r.following) pin(r); else { r.feed.scrollTop = r.top; sized(r); }
    follow(r);
    if (typeof connectInput === 'function') connectInput(r.name);
  }

  function halt(r) {
    r.paused = true;
    r.loop++;
    clearInterval(r.tick);
    clearTimeout(r.timer);
    clearTimeout(r.findTimer);
    if (r.wake) r.wake();
    if (r.watch) r.watch.disconnect();
    if (r.abort) r.abort.abort();
  }

  window.buildReaderTerminal = function (name, connectInput) {
    window.teardownReader();
    const r = R = {
      name, loop: 0, offset: null, src: null, status: '', agent: '', answered: false, units: 0, last: null,
      earliest: null, atStart: false, loadingOlder: false,
      following: true, fresh: 0, handAt: 0, h: 0, sh: 0, top: 0, pending: [], calls: {},
      searchOpen: false, hits: [], hit: -1, found: [], foundMore: false,
      live: null, open: null, isOpen: null, asked: false, frame: null, drawn: [], rowsFollow: true, rowsAt: 0, painting: false,
    };
    r.wrap = el('div', 'reader-wrap');
    r.feed = el('div', 'reader-feed');
    r.feed.id = 'reader-feed';
    r.note = el('div', 'reader-note');
    r.newest = button('reader-newest', '↓ newest', 'Go to the newest message', () => toNewest(r));
    const mid = el('div', 'reader-mid');
    [r.feed, r.newest].forEach(n => mid.appendChild(n));
    [buildSearchBar(r), mid, r.note].forEach(n => r.wrap.appendChild(n));
    // A session that nothing can type into has no socket, so no screen either.
    if (typeof connectInput === 'function') r.wrap.appendChild(buildLive(r));
    const hand = () => { r.handAt = Date.now(); };
    ['wheel', 'touchmove', 'pointerdown', 'keydown'].forEach(ev => r.feed.addEventListener(ev, hand, { passive: true }));
    r.feed.addEventListener('scroll', () => onScroll(r), { passive: true });
    r.colours = ChatColours.start(r.feed, { off: clearMarks, on: () => { markAll(r); paintHit(r); } });
    start(r, connectInput);
  };

  // Chat stays in memory while Terminal is open. readerResume says whether it had this session.
  window.readerSuspend = function () {
    if (!R || R.paused) return;
    R.top = R.feed.scrollTop;
    halt(R);
    R.wrap.remove();
  };
  window.readerResume = function (name, connectInput) {
    if (!R || !R.paused || R.name !== name) return false;
    start(R, connectInput);
    paintLive(R);
    return true;
  };

  window.teardownReader = function () {
    if (!R) return;
    halt(R);
    ClankerUtils.richStop(R.rich);
    R.colours.stop();
    R = null;
  };

  // A page in the background asks nothing; back in front it asks at once.
  document.addEventListener('visibilitychange', () => {
    if (!R || R.paused) return;
    if (document.hidden) { if (R.abort) R.abort.abort(); }
    else if (R.wake) { clearTimeout(R.timer); R.wake(); }
  });
})();
