// keys.js: what a person can do with an agent's prompt from the page (docs/WEB-INPUT.md).
// - the panel over the message box: slash commands, keys, earlier messages
// - taking a message back out of the terminal, and earlier messages, with the up arrow
// - every key and chord of the agent, also from a real keyboard
// - typing straight into the terminal on a touch screen
// Classic script, loaded after live.js; it shares its top level names. Text goes in as text nodes.
(function () {
  const $ = (id) => document.getElementById(id);
  const el = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  };
  const read = (k, none) => { try { return JSON.parse(localStorage.getItem(k)) || none; } catch (e) { return none; } };
  const write = (k, v) => { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) {} };
  const card = () => (liveName && _sessionByKey(liveName)) || {};
  const kindOf = () => (card().agent === 'shell' ? 'shell' : card().agent === 'agy' ? 'agy' : 'cc');
  const working = () => card().state === 'working';
  const asking = () => agyAsks(liveName) || (liveMode === 'reader' && !!window.readerAsks && window.readerAsks())
    || (card().state === 'waiting' && card().substate === 'decision');
  const SEND_NOW = { cc: ['C-x', 'C-s'], agy: ['M-m'] };

  // ── A short word under the message box: what a key did, where a text came from ──
  let infoTimer = null;
  function info(text, ms) {
    const name = liveName;
    if (!name) return;
    const show = (t) => {
      if (liveMode === 'pty') { setTermState(t); return; }        // the terminal must not change its size
      _box(name).info = t;
      if (liveName === name) showVerdict();
    };
    show(text || '');
    clearTimeout(infoTimer);
    if (text) infoTimer = setTimeout(() => show(''), ms || 4000);
  }
  window.composeInfo = info;

  // ── Keys. A list is a chord: it goes out in one piece ──
  function press(keys, what) {
    const ok = _wsSendTracked({ type: 'key', data: keys }, { kind: 'key', key: [].concat(keys).join(' ') });
    if (ok && what) info(what);
    if (!ok) info('Not sent: no connection.');
    if (liveMode === 'view') _viewSnapLive();
    return ok;
  }
  window.pressKeys = press;
  window.sendNow = function () {             // what waits in the agent's queue
    const k = SEND_NOW[kindOf()];
    if (k) press(k, 'The agent takes your waiting messages now.');
  };

  const NAMED = { ArrowUp: 'Up', ArrowDown: 'Down', ArrowLeft: 'Left', ArrowRight: 'Right', Enter: 'Enter', Escape: 'Escape',
    Backspace: 'BSpace', Delete: 'DC', Insert: 'IC', Home: 'Home', End: 'End', PageUp: 'PPage', PageDown: 'NPage', ' ': 'Space' };
  // The tmux name of a pressed key, or '' (a modifier alone, a key that a terminal does not have).
  function keyName(e) {
    if (e.key === 'Tab') return e.shiftKey ? 'BTab' : 'Tab';
    let k = NAMED[e.key] || (/^F([1-9]|1[0-2])$/.test(e.key) ? e.key : '');
    const named = !!k;
    if (!k) {
      k = e.key || '';
      if (e.altKey && /^(Key[A-Z]|Digit\d)$/.test(e.code || '')) k = e.code.slice(-1).toLowerCase();   // a Mac's Alt+P is "π"
      if (k.length !== 1 || k < ' ' || k > '~') return '';
      if (e.ctrlKey) k = k.toLowerCase();
    }
    return (e.ctrlKey ? 'C-' : '') + (e.altKey ? 'M-' : '') + (e.shiftKey && named ? 'S-' : '') + k;
  }
  window.keyName = keyName;

  // ── What this session can run and press: asked once for a session, then again after ten minutes ──
  const actions = {};                        // name -> {at, data, wait}
  function loadActions(name) {
    const was = actions[name];
    if (was && (was.wait || Date.now() - was.at < 600000)) return;
    const now = actions[name] = { at: Date.now(), data: was && was.data, wait: true };
    fetch('/api/actions/' + encodeURIComponent(name)).then(r => (r.ok ? r.json() : Promise.reject(new Error(r.status)))).then((d) => {
      now.data = d; now.wait = false;
      if (d.error) now.at = 0;
      const early = sheet.early;                // sent before the list was there
      sheet.early = null;
      if (early && early.name === name && Date.now() - early.at < 8000 && liveName === name) window.commandSent(early.text);
    }).catch(() => { now.wait = false; now.at = 0; }).then(() => { if (sheet.open && liveName === name) draw(); quickKeys(); });
  }
  const has = () => (actions[liveName] || {}).data || null;

  // ── The panel ──
  const sheet = { open: false, tab: 'commands', at: 0, rows: [], byHand: false, aside: null, find: '' };
  const recentKey = () => 'clanker_slash_' + kindOf();

  function openSheet(tab) {
    if (!liveName || liveReadOnly) return;
    loadActions(liveName);
    if (tab === 'commands' && kindOf() === 'shell') tab = 'keys';
    if (tab === 'messages') loadSaid(liveName, true);
    const space = $('terminal-body').clientHeight - 8;          // never over the session's own header
    document.querySelector('#palette .palette-box').style.maxHeight = Math.max(180, Math.min(460, space)) + 'px';
    sheet.open = true; sheet.tab = tab; sheet.at = 0; sheet.find = '';
    $('palette').classList.add('open');
    $('palette-find').value = '';
    draw();
  }
  function closeSheet(keepText) {
    if (!sheet.open) return;
    sheet.open = false; sheet.byHand = false;
    $('palette').classList.remove('open');
    const inp = composeInput();
    if (sheet.aside != null) {               // a half-written message made room for the command
      if (!keepText && liveName === sheet.asideOf) { _setDraft(liveName, sheet.aside); }
      sheet.aside = null;
    } else if (!keepText && inp && inp.value === '/') _setDraft(liveName, '');
  }
  window.closePalette = () => { const was = sheet.open; closeSheet(); return was; };
  window.togglePalette = function (tab) {
    if (sheet.open && sheet.tab === tab) { closeSheet(); return; }
    if (tab === 'commands' && liveMode !== 'pty') {
      const inp = composeInput(), text = inp.value;
      if (!isCommand(text)) {
        if (text && sheet.aside == null) { sheet.aside = text; sheet.asideOf = liveName; }
        _setDraft(liveName, '/');
      }
      inp.focus({ preventScroll: true });
      inp.setSelectionRange(inp.value.length, inp.value.length);
    }
    openSheet(tab);
    sheet.byHand = true;
    if (tab !== 'commands' || liveMode === 'pty') { const f = $('palette-find'); if (!isTouch()) f.focus({ preventScroll: true }); }
  };

  const isCommand = (t) => /^\/[\w:.-]*( [^\n]*)?$/.test(t);

  // 0: no match. The start of the name counts most, then the start of a word in it, then any place, then the description.
  function score(c, q) {
    if (!q) return 1;
    const names = [c.name].concat(c.aliases || []);
    let best = 0;
    names.forEach((n, i) => {
      const at = n.toLowerCase().indexOf(q), less = i ? 5 : 0;
      if (n.toLowerCase() === q) best = Math.max(best, 100 - less);
      else if (at === 0) best = Math.max(best, 80 - less);
      else if (at > 0) best = Math.max(best, (/[-:_]/.test(n[at - 1]) ? 60 : 40) - less);
      else {
        let i2 = 0;
        for (const ch of n.toLowerCase()) if (ch === q[i2]) i2++;
        if (i2 === q.length && q.length > 1) best = Math.max(best, 20 - less);
      }
    });
    if (!best && q.length > 2 && c.what.toLowerCase().includes(q)) best = 10;
    return best;
  }

  function commandRows() {
    const data = has(), text = liveMode === 'pty' ? '/' + sheet.find.replace(/^\//, '') : composeInput().value;
    if (!data) return [{ head: (actions[liveName] || {}).wait ? 'Asking the agent for its commands…' : 'The command list did not arrive. A command that you type still works.' }];
    const m = /^\/(\S*)( ?)(.*)$/.exec(text) || [null, '', '', ''];
    const exact = data.commands.find(c => c.name === m[1] || (c.aliases || []).includes(m[1]));
    if (exact && m[2]) {                                         // its argument
      const q = m[3].trim().toLowerCase();
      const rows = (exact.choices || []).filter(c => (c.value + ' ' + (c.what || '')).toLowerCase().includes(q))
        .map(c => ({ line: '/' + exact.name + ' ' + c.value, name: c.value, what: c.what || '', cmd: exact }));
      // First, so that Enter twice does what it does in the terminal, and sets nothing.
      if (!q && rows.length && exact.screen) rows.unshift({ line: '/' + exact.name, name: 'Open its menu', what: 'on the screen of the session', cmd: exact, whole: true });
      return [{ head: '/' + exact.name + (exact.hint ? ' ' + exact.hint : '') + ' : ' + exact.what }].concat(rows);
    }
    const q = m[1].toLowerCase(), out = [];
    const row = (c) => ({ line: '/' + c.name, name: '/' + c.name, hint: c.choices ? '›' : c.hint, what: c.what, cmd: c, mine: c.source });
    if (!q) {
      const recent = read(recentKey(), []).map(line => ({ line, c: data.commands.find(c => '/' + c.name === line.split(' ')[0]) })).filter(x => x.c).slice(0, 6);
      if (recent.length) out.push({ head: 'Used lately' }, ...recent.map(x => ({ line: x.line, name: x.line, what: x.c.what, cmd: x.c, whole: true })));
      const mine = data.commands.filter(c => c.source), rest = data.commands.filter(c => !c.source);
      if (mine.length) out.push({ head: 'Yours and this project’s' }, ...mine.map(row));
      out.push({ head: data.agent === 'agy' ? 'Antigravity' : 'Claude Code' }, ...rest.sort((a, b) => (a.name < b.name ? -1 : 1)).map(row));
      return out;
    }
    const hits = data.commands.map(c => [score(c, q), c]).filter(x => x[0]).sort((a, b) => b[0] - a[0] || a[1].name.length - b[1].name.length);
    return hits.length ? hits.map(x => row(x[1])) : [{ head: 'No command has this name. Send it anyway if you know it.' }];
  }

  function keyRows() {
    const data = has(), q = sheet.find.toLowerCase(), out = [];
    if (!data) return [{ head: 'Loading…' }];
    let group = '';
    data.keys.filter(k => !q || (k.label + ' ' + k.does + ' ' + k.group).toLowerCase().includes(q)).forEach((k) => {
      if (k.group !== group) out.push({ head: group = k.group });
      out.push({ name: k.label, what: k.does, keys: k.keys });
    });
    return out.length ? out : [{ head: 'No key does this. Use “any key” above.' }];
  }

  function messageRows() {
    const s = said[liveName], q = sheet.find.toLowerCase();
    if (!s || (s.wait && !s.list.length)) return [{ head: 'Loading…' }];
    const rows = history(liveName).filter(t => !q || t.toLowerCase().includes(q)).map(t => ({ text: t, what: t }));
    if (!s.atStart) rows.push({ name: s.wait ? 'Loading…' : 'Older messages', older: true });
    return rows.length ? rows : [{ head: q ? 'Nothing found.' : 'You have not written anything in this session yet.' }];
  }

  function draw() {
    if (!sheet.open) return;
    const list = $('palette-list'), top = list.scrollTop, same = sheet.drawn === sheet.tab;
    document.querySelectorAll('#palette [data-tab]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.tab === sheet.tab)));
    $('palette').classList.toggle('no-find', sheet.tab === 'commands' && liveMode !== 'pty');
    $('palette').classList.toggle('no-any', sheet.tab !== 'keys');
    $('palette-find').placeholder = sheet.tab === 'keys' ? 'Find a key' : sheet.tab === 'messages' ? 'Find in your messages' : 'Find a command';
    sheet.rows = sheet.tab === 'keys' ? keyRows() : sheet.tab === 'messages' ? messageRows() : commandRows();
    const live = sheet.rows.filter(r => !r.head);
    sheet.at = Math.max(0, Math.min(sheet.at, live.length - 1));
    list.textContent = '';
    let i = 0;
    sheet.rows.forEach((r) => {
      if (r.head) { list.appendChild(el('div', 'pal-head', r.head)); return; }
      const n = el('button', 'pal-row' + (i === sheet.at && !isTouch() ? ' on' : ''));
      n.type = 'button';
      if (r.name) n.appendChild(el('span', 'pal-name', r.name));
      if (r.hint) n.appendChild(el('span', 'pal-hint', r.hint));
      if (r.mine) n.appendChild(el('span', 'pal-mine', r.mine === 'user' ? 'yours' : r.mine));
      if (r.what) n.appendChild(el('span', r.text ? 'pal-text' : 'pal-what', r.what));
      n.addEventListener('click', () => pick(r));
      r.node = n;
      list.appendChild(n);
      i++;
    });
    list.scrollTop = same ? top : 0;
    sheet.drawn = sheet.tab;
  }

  function move(by) {
    const live = sheet.rows.filter(r => !r.head);
    if (!live.length) return;
    if (live[sheet.at]) live[sheet.at].node.classList.remove('on');
    sheet.at = (sheet.at + by + live.length) % live.length;
    live[sheet.at].node.classList.add('on');
    live[sheet.at].node.scrollIntoView({ block: 'nearest' });
  }

  // A row was taken. `fill`: only put it into the box (Tab).
  function pick(r, fill) {
    if (r.older) { loadSaid(liveName, false); draw(); return; }
    if (r.keys) {
      const screen = /menu|rewind|transcript|model|task|earlier|artifact/i.test(r.what);
      press(r.keys, r.name + ' sent: ' + r.what.toLowerCase() + '.');
      if (screen) { closeSheet(); showScreen(); }
      return;
    }
    if (r.text != null) { closeSheet(true); toBox(r.text, 'An earlier message. Change it and send it.'); return; }
    const c = r.cmd, arg = r.whole || r.line.includes(' ');
    if (!arg && c.choices) { fillBox(r.line + ' '); return; }
    if (fill || (!arg && c.hint)) { fillBox(r.line + (arg ? '' : ' ')); return; }
    if (c.ask && !arg) { fillBox(r.line); info('Send runs ' + r.line + '.', 8000); return; }
    run(r.line);
  }
  function fillBox(text) {
    if (liveMode === 'pty') { sheet.find = text; $('palette-find').value = text; draw(); return; }
    _setDraft(liveName, text);
    const inp = composeInput();
    inp.focus({ preventScroll: true });
    inp.setSelectionRange(text.length, text.length);
    typed();
  }
  function run(line) {
    if (liveMode === 'pty') { _wsSendTracked({ type: 'input', data: line + '\r' }, { kind: 'key', key: line }); closeSheet(); remember(line); if (liveTerm) liveTerm.focus(); return; }
    const aside = sheet.aside;
    _setDraft(liveName, line);
    composeSend();                                              // then commandSent; held back, it stays in the box
    sheet.aside = null;
    if (aside != null && !composeInput().value) _setDraft(liveName, aside);
  }
  function remember(line) { write(recentKey(), [line].concat(read(recentKey(), []).filter(x => x !== line)).slice(0, 12)); }
  function ran(line, c) {
    remember(line);
    closeSheet(true);
    if (c && c.screen && !line.includes(' ')) showScreen();
  }
  // Called by composeSend: a command that was typed to its end is remembered and shows its menu too.
  window.commandSent = function (text) {
    if (!isCommand(text)) { closeSheet(true); return; }
    const data = has(), name = text.slice(1).split(' ')[0];
    const c = data && data.commands.find(x => x.name === name || (x.aliases || []).includes(name));
    if (c) ran(text.trim(), c);
    else { closeSheet(true); if (!data) { sheet.early = { name: liveName, text, at: Date.now() }; loadActions(liveName); } }
  };
  function showScreen() { if (liveMode === 'reader' && window.readerShowScreen) window.readerShowScreen(); }

  // The box changed: a slash at its start opens the list, anything else closes it.
  function typed() {
    const text = composeInput().value;
    hist = null;
    if (isCommand(text) && kindOf() !== 'shell') {
      const space = text.indexOf(' ');
      const data = has(), c = space > 0 && data && data.commands.find(x => '/' + x.name === text.slice(0, space));
      if (space > 0 && !(c && (c.choices || c.hint))) { if (sheet.open && sheet.tab === 'commands') closeSheet(true); return; }
      if (!sheet.open || sheet.tab !== 'commands') openSheet('commands'); else { sheet.at = 0; draw(); }
    } else if (sheet.open && sheet.tab === 'commands') { sheet.aside = null; closeSheet(true); }
  }

  // ── Earlier messages: the conversation's own, then what this browser sent before a /clear ──
  const said = {};                           // name -> {list, start, atStart, at, wait}
  function loadSaid(name, fresh) {
    const s = said[name] || (said[name] = { list: [], start: null, atStart: false, at: 0, wait: null });
    if (s.wait || (fresh && Date.now() - s.at < 5000) || (!fresh && s.atStart)) return s.wait || Promise.resolve();
    s.wait = fetch('/api/reader/' + encodeURIComponent(name) + '?said=1' + (fresh ? '' : '&before=' + s.start))
      .then(r => (r.ok ? r.json() : Promise.reject(new Error(r.status)))).then((d) => {
        const list = d.said || [];
        if (fresh && s.src === d.src && s.list.length > list.length) {        // older pages stay
          const seen = new Set(list.map(u => u.at));
          s.list = list.concat(s.list.filter(u => !seen.has(u.at)));
        } else {
          s.list = fresh ? list : s.list.concat(list);
          s.start = d.start; s.atStart = !!d.at_start;
        }
        s.src = d.src; s.at = Date.now();
      }).catch(() => {}).then(() => { s.wait = null; if (sheet.open && sheet.tab === 'messages' && liveName === name) draw(); });
    return s.wait;
  }
  function history(name) {
    const out = [], seen = new Set();
    const add = (t) => { const k = t.trim(); if (k && !seen.has(k)) { seen.add(k); out.push(t); } };
    const mine = composeHist[name] || [];
    const list = ((said[name] || {}).list || []).map(u => u.text);
    if (mine.length && !list.includes(mine[mine.length - 1])) add(mine[mine.length - 1]);      // sent a moment ago
    list.forEach(add);
    mine.slice().reverse().forEach(add);
    return out;
  }

  // ── The up arrow: first what stands in the terminal or waits in the queue, then earlier messages ──
  // Esc interrupts. An agent that has not begun its answer puts the message back into its own prompt:
  // it belongs into this box.
  window.pressEscape = function () {
    const name = liveName, was = working() || (window.readerBusy && window.readerBusy());
    if (direct.on || kindOf() === 'shell' || asking() || !was) { sendNamed('Escape'); return; }
    press('Escape', 'Esc sent: interrupts the agent.');
    setTimeout(() => {
      if (liveName !== name || composeInput().value) return;
      take(true, (took) => {
        if (took.from !== 'draft') return;
        if (liveName !== name || composeInput().value) { _setDraft(name, took.text + (_box(name).draft ? '\n' + _box(name).draft : '')); return; }
        if (window.readerTookBack) window.readerTookBack(took.text);
        toBox(took.text, 'Interrupted before it was answered: here it is again.');
      });
    }, 500);
  };
  function take(draft, done) {
    const name = liveName;
    return _wsSendTracked({ type: 'take', who: me, have: have[name] || 0, draft }, { kind: 'take', done: (took) => {
      if (took && took.n) have[name] = took.n;
      done(took || {});
    } });
  }
  let hist = null;                           // {i, list, draft}: which earlier message the box shows
  let taking = 0;
  const me = Math.random().toString(36).slice(2), have = {};    // this page, and the last text it took per session
  function toBox(text, why) {
    _setDraft(liveName, text);
    const inp = composeInput();
    if (!isTouch()) inp.focus({ preventScroll: true });
    try { inp.setSelectionRange(text.length, text.length); } catch (e) {}
    inp.scrollTop = inp.scrollHeight;
    if (why) info(why, 6000);
  }
  function showHist() {
    const n = hist.list.length;
    toBox(hist.i < 0 ? hist.draft : hist.list[hist.i]);
    info(hist.i < 0 ? '' : 'Message ' + (n - hist.i) + ' of ' + n + (hist.more ? '+' : '') + '. Down: newer', 6000);
  }
  function older() {
    const name = liveName;
    if (!hist) {
      const list = history(name), draft = composeInput().value;
      if (!list.length) { info('No earlier message in this session.'); return; }
      hist = { i: -1, list, draft };
    }
    hist.more = !(said[name] || {}).atStart;
    if (hist.i < hist.list.length - 1) { hist.i++; showHist(); }
    if (hist.i >= hist.list.length - 3 && hist.more) {
      loadSaid(name, false).then(() => { if (hist && liveName === name) hist.list = hist.list.concat(history(name).filter(t => !hist.list.includes(t))); });
    }
  }
  window.boxUp = function (edit) {           // `edit`: the button on a waiting message
    if (!liveName || Date.now() - taking < 5000) return;
    if (edit === true) hist = null;
    if (kindOf() === 'shell' || asking()) { sendNamed('Up'); return; }
    if (hist) { older(); return; }
    const name = liveName, first = loadSaid(name, true);
    taking = Date.now();
    const slow = setTimeout(() => info('Looking in the terminal…'), 350);
    const done = (took) => {
      clearTimeout(slow);
      taking = 0;
      if (liveName !== name) {
        if (took && took.text) _setDraft(name, took.text + (_box(name).draft ? '\n' + _box(name).draft : ''));
        return;
      }
      const from = took && took.from;
      if (from === 'error') { info((took.why || 'The terminal did not answer') + '.', 8000); return; }
      if (from === 'menu') { info(''); sendNamed('Up'); return; }
      if (from === 'kept') { info(took.why + '.', 8000); return; }
      if (from === 'queue' || from === 'draft') {
        const own = composeInput().value;
        const text = from === 'queue' && window.readerTookBack ? window.readerTookBack(took.text) : took.text;
        toBox(text + (own ? '\n' + own : ''), from === 'queue' ? 'Taken back: the agent has not read it. Change it and send it.' : 'Taken out of the terminal. Change it and send it.');
        return;
      }
      first.then(() => { if (liveName === name) { info(''); older(); } });
    };
    if (!take(false, done)) done({ from: 'error', why: 'No connection' });
  };
  window.boxDown = function () {
    if (hist) {
      if (hist.i >= 0) hist.i--;
      showHist();
      if (hist.i < 0) hist = null;
      return;
    }
    if (kindOf() === 'shell' || asking() || !composeInput().value) sendNamed('Down');
  };
  window.boxReset = () => { hist = null; taking = 0; closeSheet(true); };

  // ── A real keyboard in the message box. True: it was handled here ──
  // Browser keys stay the browser's where the box needs them: copy, cut, select all, undo.
  let chordAt = 0;
  const DIRECT = { 'C-b': 'moves the running command to the background', 'M-p': 'model', 'M-t': 'thinking on or off', 'M-o': 'fast mode on or off',
    'BTab': 'next permission mode', 'C-]': 'opens the artifact', 'C-o': 'full transcript', 'C-k': 'approves the subagent', 'M-m': 'sends the waiting messages now', 'M-j': 'subagents' };
  window.boxKey = function (e) {
    const inp = composeInput(), name = keyName(e), kind = kindOf();
    if (!name || e.isComposing || e.keyCode === 229) return false;
    const none = inp.selectionStart === inp.selectionEnd;
    if (Date.now() - chordAt < 3000 && !/^(Shift|Control|Alt|Meta)$/.test(e.key)) {
      chordAt = 0;
      if (name === 'Escape') { info(''); return true; }
      if (name === 'C-s') { if (inp.value.trim()) composeSend(false, true); else window.sendNow(); return true; }
      if (name === 'Enter') { composeSend(); return true; }
      press(['C-x', name], 'Ctrl+X ' + name.replace('C-', 'Ctrl+') + ' sent.');
      return true;
    }
    if (sheet.open && sheet.tab === 'commands') {
      if (name === 'Up' || name === 'Down') { move(name === 'Up' ? -1 : 1); return true; }
      const live = sheet.rows.filter(r => !r.head);
      if ((name === 'Tab' || (name === 'Enter' && !isTouch())) && live[sheet.at]) {
        const whole = inp.value.trim(), r = live[sheet.at];
        // Typed to its end, and nothing is missing: Enter sends what stands there.
        const c = r.cmd;
        if (name === 'Enter' && !(c.choices || []).length && (/^\/\S+ \S/.test(whole) || (r.line === whole && !/^</.test(c.hint)))) return false;
        pick(r, name === 'Tab');
        return true;
      }
    }
    if (name === 'Escape') {
      if (sheet.open) { closeSheet(); return true; }
      if (window.isReaderSearchOpen && window.isReaderSearchOpen()) return false;
      if (working() || asking() || (window.readerBusy && window.readerBusy())) { window.pressEscape(); return true; }
      return false;
    }
    if (kind === 'shell') return false;
    if (name === 'C-Enter' && !isTouch()) { composeSend(false, true); return true; }
    if (name === 'C-j') { inp.setRangeText('\n', inp.selectionStart, inp.selectionEnd, 'end'); inp.dispatchEvent(new Event('input')); return true; }
    if (name === 'C-x' && none && kind === 'cc') { chordAt = Date.now(); info('Ctrl+X …', 3000); return true; }
    if (name === 'C-c' && none && !String(window.getSelection ? window.getSelection() : '')) {
      if (inp.value) { _setDraft(liveName, ''); typed(); } else press('C-c', 'Ctrl+C sent.');
      return true;
    }
    if (name === 'C-r') { openSheet('messages'); $('palette-find').focus({ preventScroll: true }); return true; }
    if (name === 'C-s') {                                       // as Claude's stash: put it aside, and back
      const b = _box(liveName);
      if (inp.value) { b.stash = inp.value; _setDraft(liveName, ''); info('Put aside. Ctrl+S brings it back.'); }
      else if (b.stash) { toBox(b.stash); b.stash = ''; }
      return true;
    }
    if (DIRECT[name] && name !== (kind === 'agy' ? 'C-b' : 'C-k')) {
      press(name, e.key.length === 1 || name === 'BTab' ? label(name) + ' sent: ' + DIRECT[name] + '.' : '');
      if (name === 'M-p' || name === 'M-j' || name === 'C-o') showScreen();
      return true;
    }
    if (name === 'Up' || name === 'Down') {
      // Inside a text the arrows move the caret; where they can go no further, they go through the messages.
      const at = inp.selectionStart, up = name === 'Up', go = up ? window.boxUp : window.boxDown;
      if (!none) return false;
      if (up ? at === 0 || (hist && inp.value === hist.list[hist.i]) : hist && at === inp.value.length) { go(); return true; }
      if (up || hist) setTimeout(() => { if (inp.selectionStart === at && document.activeElement === inp) go(); }, 0);
      return false;
    }
    return false;
  };
  const label = (n) => n.replace('BTab', 'Shift+Tab').replace('C-', 'Ctrl+').replace('M-', 'Alt+').replace(/\+([a-z])$/, (_m, c) => '+' + c.toUpperCase());

  // In the desktop's Terminal the keyboard goes to the program by itself, but these do not get there:
  // tmux takes Ctrl+B, and a terminal cannot say Shift+Enter or Ctrl+Enter.
  window.ptyKey = function (e) {
    if (kindOf() === 'shell' || e.metaKey) return false;
    const name = keyName(e);
    const keys = name === 'C-b' ? 'C-b' : name === 'S-Enter' ? 'C-j' : name === 'C-Enter' ? SEND_NOW[kindOf()] : null;
    if (!keys) return false;
    _wsSendTracked({ type: 'key', data: keys }, { kind: 'key', key: name });
    return true;
  };

  // ── Typing straight into the terminal (touch) ──
  // The keyboard writes into a field nobody sees. Each change of it goes out as what a terminal
  // would get: Backspace for what went, then the new text. So autocorrect, swipe and a composed
  // letter (Korean) work. The field always holds a few blanks: a Backspace needs something to delete.
  const BLANK = '\u200b'.repeat(12);
  const direct = { on: false, was: BLANK };
  window.directOn = () => direct.on;
  const seg = typeof Intl !== 'undefined' && Intl.Segmenter ? new Intl.Segmenter() : null;
  const signs = (t) => (seg ? Array.from(seg.segment(t)) : Array.from(t)).length;      // what one Backspace deletes
  function directSent(now) {
    const was = direct.was;
    let i = 0;
    while (i < was.length && i < now.length && was[i] === now[i]) i++;
    if (i && /[\ud800-\udbff]/.test(was[i - 1])) i--;            // half a character
    const gone = signs(was.slice(i)), more = now.slice(i).replace(/\u200b/g, '');
    direct.was = now;
    for (let n = gone; n > 0; n -= 4) _wsSendTracked({ type: 'key', data: Array(Math.min(4, n)).fill('BSpace') }, { kind: 'key', key: 'BSpace' });
    more.split('\n').forEach((part, k) => {
      if (k) _wsSendTracked({ type: 'key', data: kindOf() === 'shell' ? 'Enter' : 'C-j' }, { kind: 'key', key: 'new line' });
      if (part) _wsSendTracked({ type: 'keys', data: part }, { kind: 'key', key: 'text' });
    });
  }
  window.setDirect = function (on) {
    on = !!on && liveMode === 'view' && !liveReadOnly;
    const f = $('direct-input'), was = direct.on;
    direct.on = on;
    $('terminal-overlay').classList.toggle('direct', on);
    if (on || was) _wsWrite({ type: 'cursor', on });
    if (on) { closeSheet(true); f.value = direct.was = BLANK; f.focus({ preventScroll: true }); f.setSelectionRange(BLANK.length, BLANK.length); }
    else { f.blur(); placeCursor(null); }
    if (viewLastFrame != null && livePre) { viewLineCache = []; viewPending = viewLastFrame; _viewSchedule(); }
  };
  // The cursor of the terminal, on the text of the page: the row is a line of the page, and it can be wrapped.
  function placeCursor(at) {
    let c = $('term-cursor');
    const row = at && direct.on && livePre && livePre.children[viewRows.indexOf(at[1])];
    if (!row) { if (c) c.remove(); return; }
    if (!c) { c = el('div', 'term-cursor'); c.id = 'term-cursor'; }
    if (c.parentNode !== livePre.parentNode) livePre.parentNode.appendChild(c);
    let cols = at[0], node, box = null;
    const wide = (ch) => (/[\u1100-\u115f\u2e80-\ua4cf\uac00-\ud7a3\uf900-\ufaff\ufe30-\ufe6f\uff00-\uff60\uffe0-\uffe6]/.test(ch) ? 2 : 1);
    const walk = document.createTreeWalker(row, NodeFilter.SHOW_TEXT);
    const range = document.createRange();
    outer: while ((node = walk.nextNode())) {
      for (let i = 0; i < node.data.length; i++) {
        if (cols <= 0) { range.setStart(node, i); range.setEnd(node, i + 1); box = range.getClientRects()[0]; break outer; }
        cols -= wide(node.data[i]);
        range.setStart(node, i); range.setEnd(node, i + 1);
        box = range.getClientRects()[0] || box;
      }
    }
    const host = livePre.parentNode.getBoundingClientRect(), r = row.getBoundingClientRect();
    const w = 8.4, past = Math.max(0, cols);                    // behind the last character: blanks are not in the frame
    const x = box ? (cols > 0 || !node ? box.right + past * w : box.left) : r.left + past * w;
    const y = box ? box.top : r.top;
    c.style.transform = 'translate(' + Math.round(x - host.left) + 'px,' + Math.round(y - host.top) + 'px)';
    c.style.height = Math.round(box ? box.height : r.height) + 'px';
    if (y > host.bottom - 20 || y < host.top) row.scrollIntoView({ block: 'nearest' });
  }
  window.termCursor = placeCursor;

  // ── The key row of a touch screen: the keys that this agent needs most ──
  const ROW = {
    cc: [['^C', 'C-c', 'Ctrl+C'], ['^B', ['C-x', 'C-b'], 'Ctrl+B: the running command goes to the background'], ['mode', 'BTab', 'Shift+Tab: next permission mode']],
    agy: [['^C', 'C-c', 'Ctrl+C'], ['now', ['M-m'], 'Alt+M: send the waiting messages now'], ['mode', 'BTab', 'Shift+Tab: next mode']],
    shell: [['^C', 'C-c', 'Ctrl+C'], ['^D', 'C-d', 'Ctrl+D'], ['tab', 'Tab', 'Tab']],
  };
  function quickKeys() {
    const host = $('quick-keys'), kind = liveName ? kindOf() : '';
    if (!host || !kind || host.dataset.kind === kind) return;
    host.dataset.kind = kind;
    host.textContent = '';
    ROW[kind].forEach(([text, keys, title]) => {
      const b = el('button', '', text);
      b.type = 'button'; b.title = title; b.setAttribute('aria-label', title);
      b.addEventListener('click', () => press(keys, title.includes(':') ? title + '.' : title + ' sent.'));
      host.appendChild(b);
    });
    $('key-slash').style.display = kind === 'shell' ? 'none' : '';
  }
  // live.js: a session opened, or its mode changed.
  window.boxShown = function () {
    quickKeys();
    if (direct.on && liveMode !== 'view') window.setDirect(false);
    $('hdr-keys').style.display = liveMode === 'pty' ? '' : 'none';
    closeSheet(true);
  };

  (function wire() {
    const on = (id, ev, fn, opt) => { const n = $(id); if (n) n.addEventListener(ev, fn, opt); };
    on('compose-input', 'input', typed);
    on('compose-slash', 'click', () => window.togglePalette('commands'));
    on('compose-keys', 'click', () => window.togglePalette('keys'));
    on('hdr-keys', 'click', () => window.togglePalette('keys'));
    on('key-slash', 'click', () => window.togglePalette('commands'));
    on('key-keys', 'click', () => window.togglePalette('keys'));
    on('palette-close', 'click', () => closeSheet());
    // A touch on a button must not take the focus: the phone's keyboard would go.
    on('palette', 'mousedown', (e) => { if (e.target.closest && e.target.closest('button')) e.preventDefault(); });
    document.querySelectorAll('#palette [data-tab]').forEach(b => b.addEventListener('click', () => { if (sheet.tab !== b.dataset.tab) window.togglePalette(b.dataset.tab); }));
    on('palette-find', 'input', () => { sheet.find = $('palette-find').value; sheet.at = 0; draw(); });
    on('palette-find', 'keydown', (e) => {
      const live = sheet.rows.filter(r => !r.head);
      if (e.key === 'ArrowUp' || e.key === 'ArrowDown') { e.preventDefault(); move(e.key === 'ArrowUp' ? -1 : 1); }
      else if (e.key === 'Enter' && !e.isComposing && live[sheet.at]) { e.preventDefault(); pick(live[sheet.at]); }
      else if (e.key === 'Escape') {
        e.preventDefault(); e.stopPropagation(); closeSheet();
        if (liveMode === 'pty') { if (liveTerm) liveTerm.focus(); } else composeInput().focus({ preventScroll: true });
      }
    });
    // Any key: the modifiers stay on until a key goes out.
    const mods = { C: false, M: false, S: false };
    document.querySelectorAll('#palette-any [data-mod]').forEach(b => b.addEventListener('click', () => {
      mods[b.dataset.mod] = !mods[b.dataset.mod];
      b.setAttribute('aria-pressed', String(mods[b.dataset.mod]));
    }));
    const any = (key) => {
      if (!key) return;
      const one = key.length === 1, k = (mods.C ? 'C-' : '') + (mods.M ? 'M-' : '') + (mods.S && !one ? 'S-' : '') + (one && mods.S ? key.toUpperCase() : one && mods.C ? key.toLowerCase() : key);
      press(k === 'S-Tab' ? 'BTab' : k, label(k) + ' sent.');
      ['C', 'M', 'S'].forEach(m => { mods[m] = false; });
      document.querySelectorAll('#palette-any [data-mod]').forEach(b => b.setAttribute('aria-pressed', 'false'));
    };
    on('palette-char', 'input', () => { const f = $('palette-char'), v = f.value.slice(-1); f.value = ''; if (v > ' ' && v <= '~') any(v); });
    on('palette-named', 'change', () => { const f = $('palette-named'), v = f.value; f.value = ''; any(v); });

    on('direct-done', 'click', () => window.setDirect(false));
    on('direct-send', 'click', () => { press('Enter'); $('direct-input').value = direct.was = BLANK; $('direct-input').focus({ preventScroll: true }); });
    on('direct-bar', 'mousedown', (e) => e.preventDefault());
    let composing = false;
    const f = $('direct-input');
    if (!f) return;
    on('direct-input', 'compositionstart', () => { composing = true; });
    on('direct-input', 'compositionend', () => { composing = false; });
    on('direct-input', 'input', (e) => {
      directSent(f.value);
      // Not while a letter is being composed: that would end it.
      if (!composing && !(e && e.isComposing) && (f.value.length > 400 || f.value.length < 4 || f.value.includes('\n'))) {
        f.value = direct.was = BLANK;
        f.setSelectionRange(BLANK.length, BLANK.length);
      }
    });
    on('direct-input', 'keydown', (e) => {                       // a real keyboard at a tablet, and the keys that change no text
      if (e.isComposing || e.keyCode === 229) return;
      const name = keyName(e);
      if (!name || name === 'BSpace' || name === 'Enter' || (name.length === 1) || name === 'Space' || e.metaKey) return;
      if (name === 'C-v') return;                                // the browser pastes: it comes as input
      e.preventDefault(); e.stopPropagation();
      press(name);
    });
  })();
})();
