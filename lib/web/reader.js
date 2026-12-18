// reader.js — Reader mode: reflowed markdown transcript + pinned ANSI live status.
// Works for BOTH Claude Code (`cc`) and Antigravity (`agy`) sessions on mobile AND desktop.
// Data: GET /api/reader/<session>?offset=N -> {units, offset, start, reset}
//       GET /api/reader/<session>?before=N -> {units, start, at_start}
// Styles live in lib/web/app.css (zero runtime <style> injection).
// marked.min.js + purify.min.js are lazy-loaded on first Reader open.

(function () {
  'use strict';

  let feedEl = null, statusEl = null, pollTimer = null, offset = null;
  let stickBottom = true, emptyPolls = 0, lastStatus = '';
  let earliest = null, atStart = false, loadingOlder = false, readerName = null;
  let searchBar = null, searchInput = null, searchCount = null;
  let searchHits = [], searchIdx = -1, searchOpen = false;
  // Monotonic generation token: guards every async fetch and timer callback
  // against mutating or rescheduling after teardownReader() or session switch.
  let readerGen = 0;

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
    if (window.marked && window.DOMPurify) return Promise.resolve();
    if (typeof ClankerUtils !== 'undefined' && ClankerUtils.ensureMarked) {
      return ClankerUtils.ensureMarked().catch(() => {});
    }
    return Promise.resolve();
  }

  function renderMd(text) {
    try {
      if (window.marked && window.DOMPurify) {
        return DOMPurify.sanitize(marked.parse(text, { breaks: false }));
      }
    } catch (e) { /* fall through to escaped plaintext */ }
    return '<p>' + esc(text) + '</p>';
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

  function unitNode(u) {
    const wrap = document.createElement('div');
    if (u.role === 'user') {
      wrap.className = 'r-user';
      wrap.textContent = u.text || '';
    } else if (u.role === 'error' || (u.role === 'system' && u.error)) {
      wrap.className = 'r-asst r-unit-err';
      const head = document.createElement('div');
      head.className = 'r-err-badge';
      head.textContent = u.title || 'Error';
      wrap.appendChild(head);
      const body = document.createElement('div');
      body.className = 'r-err-body';
      body.textContent = u.text || '';
      wrap.appendChild(body);
    } else if (u.role === 'result') {
      wrap.className = 'r-result';
      const bodies = (u.bodies && u.bodies.length) ? u.bodies
        : [{ ok: !u.errors, text: (u.errors || 1) + ' tool error(s)' }];
      bodies.forEach(b => {
        const row = document.createElement('div');
        row.className = 'r-res' + (b.ok ? '' : ' err');
        const full = b.text == null ? '' : String(b.text);
        const head = document.createElement('div');
        head.className = 'r-res-head';
        head.textContent = full.split('\n')[0] || (b.ok ? '(no output)' : 'error');
        row.appendChild(head);
        let built = false;
        row.addEventListener('click', () => {
          if (!built) {
            const pre = document.createElement('pre');
            pre.className = 'r-res-full';
            pre.textContent = full;
            row.appendChild(pre);
            built = true;
          }
          row.classList.toggle('open');
        });
        wrap.appendChild(row);
      });
    } else {
      wrap.className = 'r-asst' + (u.error ? ' r-unit-err' : '');
      if (u.error) {
        const head = document.createElement('div');
        head.className = 'r-err-badge';
        head.textContent = 'Error';
        wrap.appendChild(head);
      }
      if (u.text) {
        const mdWrap = document.createElement('div');
        mdWrap.className = 'r-md';
        mdWrap.innerHTML = renderMd(u.text);
        decorateCodeBlocks(mdWrap);
        wrap.appendChild(mdWrap);
      }
      if (u.tools && u.tools.length) {
        const block = document.createElement('div');
        block.className = 'r-tools';
        u.tools.forEach(t => {
          const line = document.createElement('div');
          line.className = 'r-tool' + (t.error ? ' err' : '');
          const name = document.createElement('span');
          name.className = 'tn';
          name.textContent = t.name;
          line.appendChild(name);
          line.appendChild(document.createTextNode(
            t.detail ? '(' + t.detail + ')' : ''));
          line.title = t.detail || t.name;
          block.appendChild(line);
        });
        wrap.appendChild(block);
      }
    }
    return wrap;
  }

  function append(units) {
    if (!feedEl || !units.length) return;
    // Remove initial empty-state note if real units arrive
    if (feedEl.children.length === 1 && feedEl.firstElementChild &&
        feedEl.firstElementChild.classList.contains('r-empty-note')) {
      feedEl.firstElementChild.remove();
    }
    const nearBottom = feedEl.scrollHeight - feedEl.scrollTop - feedEl.clientHeight < 40;
    units.forEach(u => feedEl.appendChild(unitNode(u)));
    if (nearBottom || stickBottom) {
      while (feedEl.childNodes.length > 3000) feedEl.removeChild(feedEl.firstChild);
      feedEl.scrollTop = feedEl.scrollHeight;
    }
    stickBottom = false;
    if (searchOpen && searchInput && searchInput.value.trim()) applySearch(false);
  }

  async function loadOlder(gen) {
    const activeGen = gen == null ? readerGen : gen;
    if (loadingOlder || atStart || earliest == null || earliest <= 0 || !feedEl) return false;
    if (activeGen !== readerGen) return false;
    loadingOlder = true;
    // Remove any prior retry marker
    const oldRetry = feedEl.querySelector('.r-retry');
    if (oldRetry) oldRetry.remove();

    const marker = document.createElement('div');
    marker.className = 'r-note';
    marker.textContent = 'loading earlier…';
    feedEl.insertBefore(marker, feedEl.firstChild);
    let ok = false;
    try {
      const r = await fetch('/api/reader/' + encodeURIComponent(readerName) + '?before=' + earliest);
      if (activeGen !== readerGen || !feedEl) return false;
      if (!r.ok) throw new Error('HTTP ' + r.status);
      const data = await r.json();
      if (activeGen !== readerGen || !feedEl) return false;
      marker.remove();
      const prevH = feedEl.scrollHeight;
      const frag = document.createDocumentFragment();
      (data.units || []).forEach(u => frag.appendChild(unitNode(u)));
      if (data.at_start) {
        const top = document.createElement('div');
        top.className = 'r-note';
        top.textContent = '· session start ·';
        frag.insertBefore(top, frag.firstChild);
      }
      feedEl.insertBefore(frag, feedEl.firstChild);
      feedEl.scrollTop += feedEl.scrollHeight - prevH;
      earliest = data.start;
      atStart = !!data.at_start;
      ok = true;
    } catch (e) {
      if (marker.parentNode) marker.remove();
      if (activeGen === readerGen && feedEl) {
        const retry = document.createElement('button');
        retry.type = 'button';
        retry.className = 'r-note r-retry';
        retry.textContent = 'Could not load earlier — tap to retry';
        retry.addEventListener('click', () => { retry.remove(); loadOlder(activeGen); });
        feedEl.insertBefore(retry, feedEl.firstChild);
      }
    } finally {
      if (marker.parentNode) marker.remove();
      if (activeGen === readerGen) loadingOlder = false;
    }
    return ok;
  }

  // ── In-session search with inline <mark class="rs-hit"> highlights ──
  function clearMarks() {
    if (!feedEl || !feedEl.querySelectorAll) { searchHits = []; return; }
    const marks = feedEl.querySelectorAll('mark.rs-hit');
    marks.forEach(m => {
      const parent = m.parentNode;
      if (!parent) return;
      parent.replaceChild(document.createTextNode(m.textContent || ''), m);
      if (parent.normalize) parent.normalize();
    });
    searchHits = [];
  }

  function highlightInNode(root, qLower, qLen) {
    if (!root || typeof document.createTreeWalker !== 'function') return;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode(node) {
        if (!node.nodeValue || !node.nodeValue.trim()) return NodeFilter.FILTER_REJECT;
        const p = node.parentNode;
        if (!p) return NodeFilter.FILTER_REJECT;
        if (p.classList && (p.classList.contains('r-copy-btn') || p.classList.contains('r-note'))) {
          return NodeFilter.FILTER_REJECT;
        }
        return NodeFilter.FILTER_ACCEPT;
      },
    });
    const textNodes = [];
    let cur;
    while ((cur = walker.nextNode())) textNodes.push(cur);

    for (const tn of textNodes) {
      const text = tn.nodeValue;
      const lower = text.toLowerCase();
      let pos = lower.indexOf(qLower);
      if (pos === -1) continue;
      const frag = document.createDocumentFragment();
      let last = 0;
      while (pos !== -1) {
        if (pos > last) frag.appendChild(document.createTextNode(text.slice(last, pos)));
        const mark = document.createElement('mark');
        mark.className = 'rs-hit';
        mark.textContent = text.slice(pos, pos + qLen);
        frag.appendChild(mark);
        searchHits.push(mark);
        last = pos + qLen;
        pos = lower.indexOf(qLower, last);
      }
      if (last < text.length) frag.appendChild(document.createTextNode(text.slice(last)));
      if (tn.parentNode) tn.parentNode.replaceChild(frag, tn);
    }
  }

  function scrollToHit() {
    searchHits.forEach((n, i) => n.classList.toggle('rs-hit-cur', i === searchIdx));
    const n = searchHits[searchIdx];
    if (n && n.scrollIntoView) n.scrollIntoView({ block: 'center' });
  }

  function updateSearchCount() {
    if (!searchCount) return;
    const n = searchHits.length;
    const q = searchInput && searchInput.value.trim();
    searchCount.textContent = n ? ((searchIdx + 1) + '/' + n) : (q ? '0 matches' : '');
  }

  function applySearch(scroll) {
    if (!feedEl || !searchInput) return;
    clearMarks();
    const q = searchInput.value.trim().toLowerCase();
    if (q) {
      for (const n of feedEl.children) {
        if (n.classList && n.classList.contains('r-note')) continue;
        highlightInNode(n, q, q.length);
      }
    }
    if (searchIdx >= searchHits.length) searchIdx = searchHits.length - 1;
    if (searchIdx < 0 && searchHits.length) searchIdx = 0;
    if (scroll && searchIdx >= 0) scrollToHit();
    else searchHits.forEach((n, i) => n.classList.toggle('rs-hit-cur', i === searchIdx));
    updateSearchCount();
  }

  function searchStep(dir) {
    if (!searchHits.length) return;
    searchIdx = (searchIdx + dir + searchHits.length) % searchHits.length;
    scrollToHit();
    updateSearchCount();
  }

  async function searchEarlier() {
    if (!searchInput || !searchInput.value.trim()) return;
    const gen = readerGen;
    const before = searchHits.length;
    for (let i = 0; i < 15; i++) {
      if (gen !== readerGen || atStart || earliest == null || earliest <= 0) break;
      const loaded = await loadOlder(gen);
      if (!loaded || gen !== readerGen) break;
      applySearch(false);
      if (searchHits.length > before) break;
    }
    if (gen !== readerGen) return;
    if (searchHits.length) { searchIdx = 0; scrollToHit(); }
    updateSearchCount();
  }

  function toggleSearch(force) {
    searchOpen = force == null ? !searchOpen : !!force;
    if (searchBar) searchBar.classList.toggle('open', searchOpen);
    if (searchOpen) {
      if (searchInput) searchInput.focus();
    } else if (searchInput) {
      searchInput.value = '';
      searchIdx = -1;
      clearMarks();
      updateSearchCount();
    }
  }

  function buildSearchBar() {
    const bar = document.createElement('div');
    bar.className = 'reader-search';
    const toggle = document.createElement('button');
    toggle.className = 'rs-toggle';
    toggle.type = 'button';
    toggle.title = 'Search transcript (Ctrl+F)';
    toggle.setAttribute('aria-label', 'Search transcript');
    toggle.innerHTML = (typeof ClankerUtils !== 'undefined' && ClankerUtils.ICONS && ClankerUtils.ICONS.search)
      ? ClankerUtils.ICONS.search + '<span>Search</span>'
      : 'Search';
    toggle.addEventListener('click', () => toggleSearch());

    const panel = document.createElement('div');
    panel.className = 'rs-panel';
    const input = document.createElement('input');
    input.className = 'rs-input';
    input.type = 'search';
    input.placeholder = 'search loaded transcript…';
    input.setAttribute('autocomplete', 'off');
    input.setAttribute('autocapitalize', 'off');
    input.setAttribute('autocorrect', 'off');
    input.setAttribute('spellcheck', 'false');
    input.addEventListener('input', () => { searchIdx = 0; applySearch(true); });
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        searchStep(e.shiftKey ? -1 : 1);
      } else if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        toggleSearch(false);
      }
    });

    const count = document.createElement('span');
    count.className = 'rs-count';
    const mk = (cls, label, title, fn) => {
      const b = document.createElement('button');
      b.className = cls; b.type = 'button'; b.textContent = label; b.title = title;
      b.addEventListener('click', fn);
      return b;
    };
    panel.appendChild(input);
    panel.appendChild(count);
    panel.appendChild(mk('rs-prev', '‹', 'Previous match', () => searchStep(-1)));
    panel.appendChild(mk('rs-next', '›', 'Next match', () => searchStep(1)));
    panel.appendChild(mk('rs-earlier', 'earlier', 'Search earlier history', searchEarlier));
    panel.appendChild(mk('rs-close', '×', 'Close search', () => toggleSearch(false)));
    bar.appendChild(toggle);
    bar.appendChild(panel);
    searchBar = bar; searchInput = input; searchCount = count;
    return bar;
  }

  async function poll(name, gen) {
    if (gen !== readerGen || !feedEl) return;
    try {
      await ensureMarkedLoaded();
      if (gen !== readerGen || !feedEl) return;
      const q = offset == null ? '' : ('?offset=' + offset);
      const r = await fetch('/api/reader/' + encodeURIComponent(name) + q);
      if (gen !== readerGen || !feedEl || !r.ok) return;
      const data = await r.json();
      if (gen !== readerGen || !feedEl) return;
      if (data.reset && offset != null) {
        feedEl.innerHTML = '';
        earliest = null; atStart = false;
      }
      offset = data.offset;
      if (earliest == null && typeof data.start === 'number') {
        earliest = data.start;
        atStart = data.start === 0;
      }
      if (data.units && data.units.length) {
        emptyPolls = 0;
        append(data.units);
      } else if (++emptyPolls === 1 && !feedEl.childNodes.length) {
        const n = document.createElement('div');
        n.className = 'r-note r-empty-note';
        n.textContent = data.error === 'no-transcript'
          ? 'No transcript found for this session yet.'
          : 'Waiting for activity…';
        feedEl.appendChild(n);
      }
    } catch (e) { /* offline poll — reconnect logic lives on the input WS */ }
  }

  // Self-rescheduling poll guarded by generation token (fixes post-teardown timer leak).
  function schedulePoll(name, gen) {
    if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
    if (gen !== readerGen || !feedEl) return;
    const delay = emptyPolls >= 5 ? 5000 : 3000;
    pollTimer = setTimeout(async () => {
      pollTimer = null;
      if (gen !== readerGen || !feedEl) return;
      if (!document.hidden) await poll(name, gen);
      if (gen !== readerGen || !feedEl) return;
      schedulePoll(name, gen);
    }, delay);
  }

  // Extract the pane's live status block below the prompt line.
  // Matches BOTH Claude Code's `❯` AND Antigravity `agy`'s `>` / `›` prompt line.
  const ANSI_RE = /\x1b\[[0-9;]*m/g;
  const plain = (l) => l.replace(ANSI_RE, '');

  window.readerFrame = function (frame) {
    if (!statusEl || !frame) return;
    const NL = String.fromCharCode(10);
    const lines = frame.split(NL);
    while (lines.length && !plain(lines[lines.length - 1]).trim()) lines.pop();
    let start = -1;
    // 1. Claude Code prompt anchor (`❯`)
    for (let i = lines.length - 1; i >= 0; i--) {
      if (plain(lines[i]).trimStart().startsWith('❯')) { start = i + 1; break; }
    }
    // 2. Antigravity (`agy`) prompt anchor (`>` or `›` within bottom 14 lines so
    //    markdown blockquotes higher in output don't hijack the status strip)
    if (start === -1) {
      const floor = Math.max(0, lines.length - 14);
      for (let i = lines.length - 1; i >= floor; i--) {
        const p = plain(lines[i]).trimStart();
        if (/^(?:>|›)(?:\s|$)/.test(p)) { start = i + 1; break; }
      }
    }
    // 3. Box-corner fallback
    if (start === -1) {
      for (let i = lines.length - 1; i >= 0; i--) {
        if (plain(lines[i]).indexOf('╰') !== -1) { start = i + 1; break; }
      }
    }
    let status;
    if (start > 0 && start < lines.length) {
      const rest = lines.slice(start);
      while (rest.length && /^[─━═\s]*$/.test(plain(rest[0]))) rest.shift();
      status = rest.filter(l => plain(l).trim()).join(NL);
    } else {
      status = lines.filter(l => plain(l).trim()).slice(-3).join(NL);
    }
    if (status === lastStatus) return;
    lastStatus = status;
    try {
      statusEl.innerHTML = (typeof renderAnsiToLines === 'function')
        ? renderAnsiToLines(status) : esc(status);
    } catch (e) { statusEl.textContent = status; }
  };

  window.isReaderSearchOpen = function () { return !!searchOpen; };
  window.closeReaderSearch = function () { if (searchOpen) toggleSearch(false); };
  window.toggleReaderSearch = function (force) { if (feedEl) toggleSearch(force); };

  window.buildReaderTerminal = function (name, connectInput) {
    const gen = ++readerGen;
    if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
    const container = document.getElementById('terminal-body');
    const wrap = document.createElement('div');
    wrap.className = 'reader-wrap';
    feedEl = document.createElement('div');
    feedEl.className = 'reader-feed';
    feedEl.id = 'reader-feed';
    statusEl = document.createElement('div');
    statusEl.className = 'reader-status';
    statusEl.id = 'reader-status';
    wrap.appendChild(buildSearchBar());
    wrap.appendChild(feedEl);
    wrap.appendChild(statusEl);
    container.appendChild(wrap);
    offset = null; stickBottom = true; emptyPolls = 0; lastStatus = '';
    earliest = null; atStart = false; loadingOlder = false; readerName = name;
    searchHits = []; searchIdx = -1; searchOpen = false;
    feedEl.addEventListener('scroll', () => {
      if (feedEl && feedEl.scrollTop < 200) loadOlder(gen);
    }, { passive: true });
    poll(name, gen).then(() => schedulePoll(name, gen));
    if (typeof connectInput === 'function') connectInput(name);
  };

  window.teardownReader = function () {
    readerGen++;
    if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
    feedEl = null; statusEl = null; offset = null; lastStatus = '';
    earliest = null; atStart = false; loadingOlder = false; readerName = null;
    searchBar = null; searchInput = null; searchCount = null;
    searchHits = []; searchIdx = -1; searchOpen = false;
  };
})();
