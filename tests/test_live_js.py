"""Behavioral tests for the compose bar's DELIVERY CONTRACT in lib/web/live.js.

The 2026-09-10 bug lived in the wiring, not in a primitive: composeSend cleared
the textarea and pushed the message into history the instant the button was
pressed, and sendText returned silently whenever the socket was not OPEN. A
message that never left the browser was therefore pixel-identical to one that
was delivered — the operator's only signal was that nothing happened, and their
text was gone. Three healthy sockets ate 148 seconds of typing that way.

test_livewatch_js.py covers the pure tracker; test_spa_js.py covers syntax.
Neither could have caught this, because the defect was in how live.js USES
them. So this file loads the REAL live.js into a node vm on a deliberately
permissive fake DOM and drives the real functions.

The DOM stub answers ANY id with a generic element and swallows unknown calls —
that is on purpose. It keeps the harness from rotting every time an unrelated
part of the SPA touches a new global, while still failing loudly on the thing
under test.
"""
import json
import os
import shutil
import subprocess
import tempfile

import pytest

_WEB = os.path.join(os.path.dirname(__file__), "..", "lib", "web")
_LIVE = os.path.abspath(os.path.join(_WEB, "live.js"))
_WATCH = os.path.abspath(os.path.join(_WEB, "livewatch.js"))

pytestmark = pytest.mark.skipif(shutil.which("node") is None,
                                reason="node not installed")

_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');

// ── permissive fake DOM ────────────────────────────────────────────────────
// Unknown property -> no-op function. Unknown id -> a fresh element. The SPA
// may grow; this harness must not need edits every time it does.
function makeEl(id) {
  const el = {
    id: id || '', value: '', textContent: '', innerHTML: '', tagName: 'DIV',
    scrollTop: 0, scrollHeight: 0, clientHeight: 0, offsetTop: 0,
    hidden: false, disabled: false, checked: false,
    style: {}, dataset: {}, children: [], _handlers: {},
    classList: {
      _s: new Set(),
      add(...c) { c.forEach(x => this._s.add(x)); },
      remove(...c) { c.forEach(x => this._s.delete(x)); },
      toggle(c, on) { if (on === undefined) on = !this._s.has(c);
                      on ? this._s.add(c) : this._s.delete(c); return on; },
      contains(c) { return this._s.has(c); },
    },
    addEventListener(ev, fn) { (this._handlers[ev] = this._handlers[ev] || []).push(fn); },
    removeEventListener() {},
    dispatch(ev, arg) { (this._handlers[ev] || []).forEach(f => f(arg || {})); },
    appendChild(c) { this.children.push(c); return c; },
    removeChild() {}, remove() {}, insertBefore(c) { return c; },
    focus() {}, blur() {}, click() { this.dispatch('click', { preventDefault() {} }); },
    setAttribute() {}, getAttribute() { return null; },
    querySelector() { return makeEl(); }, querySelectorAll() { return []; },
    getBoundingClientRect() { return { top: 0, left: 0, width: 100, height: 100 }; },
    scrollIntoView() {}, closest() { return null; },
  };
  return new Proxy(el, {
    get(t, k) {
      if (k in t) return t[k];
      if (typeof k === 'symbol') return undefined;
      return () => {};      // unknown DOM method: harmless no-op
    },
    set(t, k, v) { t[k] = v; return true; },
  });
}

const els = {};
const store = {};
const sent = [];           // every frame the code handed to the socket

class FakeSocket {
  constructor(url) {
    this.url = url;
    this.readyState = 1;   // OPEN — tests flip it deliberately
    this.bufferedAmount = 0;
    this.onopen = this.onmessage = this.onclose = this.onerror = null;
    FakeSocket.last = this;
  }
  send(s) {
    if (this.readyState !== 1) throw new Error('InvalidStateError');
    sent.push(JSON.parse(s));
  }
  close() { this.readyState = 3; }
  addEventListener() {}
  deliver(obj) { if (this.onmessage) this.onmessage({ data: JSON.stringify(obj) }); }
}
FakeSocket.CONNECTING = 0; FakeSocket.OPEN = 1;
FakeSocket.CLOSING = 2;    FakeSocket.CLOSED = 3;

const sandbox = {
  console, setTimeout, clearTimeout, setInterval, clearInterval,
  JSON, Math, Date, Set, Map, Promise, Object, Array, String, Number,
  RegExp, Error, parseInt, parseFloat, isNaN, encodeURIComponent,
  decodeURIComponent, WebSocket: FakeSocket,
  requestAnimationFrame: (fn) => { setTimeout(fn, 0); return 1; },
  cancelAnimationFrame: () => {},
  ResizeObserver: class { observe() {} unobserve() {} disconnect() {} },
  fetch: () => new Promise(() => {}),          // never resolves: no status polling
  localStorage: {
    getItem: (k) => (k in store ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: (k) => { delete store[k]; },
  },
  navigator: { vibrate: () => {}, userAgent: 'node', maxTouchPoints: 0 },
  location: { protocol: 'https:', host: 'example.invalid', href: 'https://example.invalid/' },
  matchMedia: () => ({ matches: true, addEventListener() {}, addListener() {} }),
  document: {
    hidden: false,
    body: makeEl('body'),
    documentElement: makeEl('html'),
    getElementById: (id) => (els[id] = els[id] || makeEl(id)),
    createElement: (t) => makeEl(t),
    querySelector: () => makeEl(),
    querySelectorAll: () => [],
    addEventListener: () => {},
    removeEventListener: () => {},
  },
  visualViewport: { offsetTop: 0, offsetLeft: 0, width: 400, height: 800,
                    addEventListener() {} },
  addEventListener: () => {},           // window.*: pageshow, resize, keydown…
  removeEventListener: () => {},
  scrollTo: () => {}, getComputedStyle: () => ({}),
  innerWidth: 400, innerHeight: 800, devicePixelRatio: 2,
};
sandbox.window = sandbox;
sandbox.self = sandbox;
sandbox.globalThis = sandbox;

vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(%(watch)s, 'utf8'), sandbox, { filename: 'livewatch.js' });
vm.runInContext(fs.readFileSync(%(live)s, 'utf8'), sandbox, { filename: 'live.js' });

// Reach live.js's top-level `let` bindings, which a vm script keeps lexically
// scoped. Written here (not in live.js) so production ships no test hooks.
vm.runInContext(`
  globalThis.__t = {
    composeSend, sendText, wsKey, connectView, closeTerminal, _ackSweep,
    setMode: (m) => { liveMode = m; liveName = 'sess'; },
    ackSupported: () => viewAckSupported,
    uplinkPending: () => (uplink ? uplink.pending() : -1),
    ACK_TIMEOUT_MS,
  };
`, sandbox);

const T = sandbox.__t;
const el = (id) => sandbox.document.getElementById(id);
const results = [];
function check(name, cond) { results.push({ name, ok: !!cond }); }
function reset() { sent.length = 0; }
// Bring a session up exactly as openTerminal would, then hand it the server's
// meta frame so ack support is negotiated rather than assumed.
function connect(ackSupported) {
  T.setMode('view');
  T.connectView('sess');
  const ws = FakeSocket.last;
  ws.deliver(ackSupported === false ? { type: 'meta', tui: true }
                                    : { type: 'meta', tui: true, ack: true });
  reset();
  return ws;
}
"""

_REPORT = """
const failed = results.filter(r => !r.ok);
console.log(JSON.stringify({ total: results.length, failed: failed.map(f => f.name) }));
process.exit(failed.length ? 1 : 0);
"""


def _run_js(body):
    src = (_HARNESS % {"watch": json.dumps(_WATCH), "live": json.dumps(_LIVE)})
    src += body + _REPORT
    with tempfile.NamedTemporaryFile("w", suffix="-livejs-test.js",
                                     delete=False) as f:
        f.write(src)
        path = f.name
    try:
        r = subprocess.run(["node", path], capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, (
            f"node assertions failed: {r.stdout.strip()}\n{r.stderr[:1500]}")
        out = json.loads(r.stdout.strip().splitlines()[-1])
        assert out["total"] > 0 and not out["failed"]
        return out
    finally:
        os.unlink(path)


def test_live_js_loads_and_wires_the_compose_bar():
    """Load-time sanity: the whole SPA evaluates, and the send button really is
    bound. An IIFE that binds listeners at load is exactly the kind of thing
    that silently does nothing if the element is not there yet."""
    out = _run_js("""
    check('live.js evaluated', typeof T.composeSend === 'function');
    const btn = el('compose-send');
    check('send button has a click handler', (btn._handlers.click || []).length === 1);
    const inp = el('compose-input');
    check('input has a keydown handler', (inp._handlers.keydown || []).length === 1);
    """)
    assert out["total"] == 3


def test_message_is_sent_as_text_then_enter_with_receipts():
    out = _run_js("""
    const ws = connect(true);
    el('compose-input').value = 'hello world';
    check('send reports success', T.composeSend() === true);
    check('two frames on the wire', sent.length === 2);
    check('literal text first', sent[0].type === 'keys' && sent[0].data === 'hello world');
    check('then the submit', sent[1].type === 'key' && sent[1].data === 'Enter');
    check('both carry receipts', typeof sent[0].seq === 'number' && typeof sent[1].seq === 'number');
    check('receipts are distinct', sent[0].seq !== sent[1].seq);
    check('box cleared once it left the browser', el('compose-input').value === '');
    check('both round trips outstanding', T.uplinkPending() === 2);
    ws.deliver({ type: 'ack', seq: sent[0].seq, ok: true });
    ws.deliver({ type: 'ack', seq: sent[1].seq, ok: true });
    check('acks settle them', T.uplinkPending() === 0);
    check('no failure shown', el('compose-note').classList.contains('show') === false);
    """)
    assert out["total"] == 10


def test_closed_socket_keeps_the_message_instead_of_eating_it():
    """THE regression test. Before the fix this path cleared the box, pushed the
    text into history and sent nothing — the exact reported symptom."""
    out = _run_js("""
    const ws = connect(true);
    ws.readyState = 3;                       // CLOSED under the operator
    el('compose-input').value = 'do not lose me';
    check('send reports failure', T.composeSend() === false);
    check('nothing was written to a dead socket', sent.length === 0);
    check('the message is still in the box', el('compose-input').value === 'do not lose me');
    check('and the failure is visible', el('compose-note').classList.contains('show') === true);
    check('with a reason', /not sent/.test(el('compose-note').textContent));
    """)
    assert out["total"] == 5


def test_connecting_socket_is_not_mistaken_for_a_live_one():
    """A socket mid-handshake reports CONNECTING, not OPEN. Sends must fail
    loudly rather than vanish into a socket that cannot carry them yet."""
    out = _run_js("""
    const ws = connect(true);
    ws.readyState = 0;                       // CONNECTING
    el('compose-input').value = 'early';
    check('send fails', T.composeSend() === false);
    check('nothing sent', sent.length === 0);
    check('text preserved', el('compose-input').value === 'early');
    """)
    assert out["total"] == 3


def test_server_nack_puts_the_message_back():
    """The server ran send-keys and it FAILED. The operator must get their text
    back, not a silent success."""
    out = _run_js("""
    const ws = connect(true);
    el('compose-input').value = 'rejected message';
    T.composeSend();
    check('box cleared optimistically', el('compose-input').value === '');
    ws.deliver({ type: 'ack', seq: sent[0].seq, ok: false, err: "can't find pane" });
    check('text restored on nack', el('compose-input').value === 'rejected message');
    check('failure surfaced', el('compose-note').classList.contains('show') === true);
    check("reason carried through", /not sent/.test(el('compose-note').textContent));
    """)
    assert out["total"] == 4


def test_silence_restores_the_message_and_rebuilds_the_socket():
    """No ack at all — the shape of a half-open uplink, where readyState stays
    OPEN forever and the downstream keeps streaming. Nothing else in the client
    can see this."""
    out = _run_js("""
    const ws = connect(true);
    el('compose-input').value = 'swallowed by the tunnel';
    T.composeSend();
    check('two round trips in flight', T.uplinkPending() === 2);
    T._ackSweep();
    check('not judged while plausibly in flight', el('compose-input').value === '');
    // Let both round trips age past ACK_TIMEOUT_MS without an answer.
    const realNow = Date.now;
    Date.now = () => realNow() + T.ACK_TIMEOUT_MS + 1000;
    T._ackSweep();
    Date.now = realNow;
    check('the message comes back', el('compose-input').value === 'swallowed by the tunnel');
    check('and the operator is told', el('compose-note').classList.contains('show') === true);
    check('a dead uplink rebuilds the socket', FakeSocket.last !== ws);
    """)
    assert out["total"] == 5


def test_stalled_send_buffer_fails_loudly():
    """bufferedAmount is the one signal a half-open socket cannot fake: bytes
    queued in the browser that the socket never drains. readyState says OPEN
    the whole time."""
    out = _run_js("""
    const ws = connect(true);
    ws.bufferedAmount = 4 * 1024 * 1024;     // queued and not draining
    el('compose-input').value = 'backed up';
    check('send fails', T.composeSend() === false);
    check('nothing queued on top', sent.length === 0);
    check('text preserved', el('compose-input').value === 'backed up');
    """)
    assert out["total"] == 3


def test_old_server_without_receipts_still_works():
    """Forward/backward skew: a server that does not advertise ack support must
    not have every send reported as lost. Fire-and-forget, exactly as before."""
    out = _run_js("""
    const ws = connect(false);
    check('capability not assumed', T.ackSupported() === false);
    el('compose-input').value = 'legacy path';
    check('send succeeds', T.composeSend() === true);
    check('two frames sent', sent.length === 2);
    check('no receipts attached', sent[0].seq === undefined && sent[1].seq === undefined);
    check('nothing is tracked', T.uplinkPending() === 0);
    const realNow = Date.now;
    Date.now = () => realNow() + 600000;
    T._ackSweep();
    Date.now = realNow;
    check('and nothing is ever falsely reported lost',
          el('compose-note').classList.contains('show') === false);
    check('box stays cleared', el('compose-input').value === '');
    """)
    assert out["total"] == 7


def test_scroll_paging_is_not_tracked():
    """closeTerminal fires 16 page-downs and then closes the socket. Tracking
    those would report 16 losses on every single close."""
    out = _run_js("""
    connect(true);
    T.wsKey('Enter');                        // a real key IS tracked
    check('user keys are tracked', T.uplinkPending() === 1);
    const before = T.uplinkPending();
    T.closeTerminal();
    check('teardown leaves nothing outstanding', T.uplinkPending() === -1);
    """)
    assert out["total"] == 2


def test_a_pane_less_session_is_listed_and_opens_by_its_id():
    """A `claude` background job is a real session with no tmux pane, so
    /api/status sends it with target: null. It must reach the fleet list (it was
    invisible until 2026-09-22). It opens by the id the server gives (`open_id`,
    2026-12-23), never by its name, which is free text; without an id there is no click."""
    out = _run_js("""
    sandbox.renderLiveSessions([
      { session: 'orch-MS-9', command: 'claude', state: 'waiting', preview: 'a',
        target: 'blqc-build:1.1' },
      { session: 'Program T-000 day-0 verifications', command: 'claude',
        state: 'working', preview: 'claude attach 4f2ab19c', target: null, bg: true },
      { session: 'Job two', command: 'claude', state: 'working', preview: 'b', target: null,
        open_id: 'bg-4f2ab19c', open: 'attach' },
      { session: 'Old game', command: 'claude', state: 'waiting', preview: 'c', target: null,
        open_id: 'bg-5f2ab19c', open: 'read' },
    ]);
    const html = el('live-sessions').innerHTML;
    check('the pane session is listed', html.includes('orch-MS-9'));
    check('the bg session is listed too', html.includes('Program T-000'));
    check('the pane session opens its terminal',
          html.includes("openTerminal('orch-MS-9')"));
    check('no click by name', !html.includes("openTerminal('Program") && !html.includes("openTerminal('Job"));
    check('a click by id', html.includes("openTerminal('bg-4f2ab19c')") && html.includes("openTerminal('bg-5f2ab19c')"));
    check('the kind is on the card', html.includes('>background<') && html.includes('>read only<'));

    // The waiting badge's shortcut is a pane-only path: it must skip a waiting
    // bg job and reach the next session that does have a terminal.
    let opened = null;
    const realOpen = sandbox.openTerminal;
    sandbox.openTerminal = (n) => { opened = n; };
    sandbox.updateNotifications([
      { session: 'bgonly', command: 'claude', state: 'waiting', target: null },
    ]);
    sandbox.openWaitingSession();
    check('a waiting bg job is never opened as a terminal', opened === null);
    sandbox.updateNotifications([
      { session: 'bgonly', command: 'claude', state: 'waiting', target: null },
      { session: 'realpane', command: 'claude', state: 'waiting', target: 'realpane:1.1' },
    ]);
    sandbox.openWaitingSession();
    sandbox.openTerminal = realOpen;
    check('the pane session behind it still opens', opened === 'realpane');
    """)
    assert out["total"] == 8


def test_done_and_asks_you_on_the_cards_and_the_badge():
    """Owner 2026-11-30: "add 'done' state". A finished turn is `done` (sorted last, a
    calm badge with its age); a question is `waiting` + substate question (sorted first,
    an "asks you" chip, the question as the preview). The top badge counts only the
    sessions that need you, never the done ones."""
    out = _run_js("""
    sandbox.renderLiveSessions([
      { session: 'fin', command: 'claude', state: 'done', substate: '', since_s: 7300,
        preview: 'All 12 tests pass.', target: 'fin:1.1' },
      { session: 'busy', command: 'claude', state: 'working', substate: '', since_s: 30,
        preview: 'Bash(make)', target: 'busy:1.1' },
      { session: 'ask', command: 'claude', state: 'waiting', substate: 'question', since_s: 90,
        preview: 'Want the short one?', target: 'ask:1.1' },
    ]);
    const html = el('live-sessions').innerHTML;
    const at = (n) => html.indexOf("openTerminal('" + n + "')");
    check('needs-you first, done last', at('ask') < at('busy') && at('busy') < at('fin'));
    check('the done badge with its age', html.includes('session-badge done') && html.includes('>done 2h<'));
    check('the question chip', html.includes('asks you'));
    sandbox.updateNotifications([
      { session: 'fin', command: 'claude', state: 'done', target: 'fin:1.1' },
      { session: 'ask', command: 'claude', state: 'waiting', target: 'ask:1.1' },
    ]);
    check('the badge counts what needs you', el('notif-badge').textContent === '1 needs you');
    """)
    assert out["total"] == 4      # (the preview text goes through escapeHtml, which this fake DOM blanks)


# ─── Full-suite harness loading utils + livewatch + reader + sysmon + tiled + orch + live ───
def _run_full_js(body, extra_sandbox=""):
    files = [
        os.path.abspath(os.path.join(_WEB, name))
        for name in ("utils.js", "livewatch.js", "reader.js", "sysmon.js", "tiled.js", "orch.js", "live.js")
    ]
    src = r"""
const fs = require('fs');
const vm = require('vm');

function makeEl(id, tag) {
  let _id = id || '';
  const el = {
    get id() { return _id; },
    set id(v) { _id = v || ''; if (_id) els[_id] = el; },
    value: '', textContent: '', innerHTML: '', tagName: (tag || 'DIV').toUpperCase(),
    scrollTop: 0, scrollHeight: 0, clientHeight: 400, clientWidth: 1200, offsetTop: 0,
    hidden: false, disabled: false, checked: false,
    style: { cssText: '' }, dataset: {}, children: [], childNodes: [], parentNode: null,
    _handlers: {},
    classList: {
      _s: new Set(),
      add(...c) { c.forEach(x => this._s.add(x)); },
      remove(...c) { c.forEach(x => this._s.delete(x)); },
      toggle(c, on) { if (on === undefined) on = !this._s.has(c);
                      on ? this._s.add(c) : this._s.delete(c); return on; },
      contains(c) { return this._s.has(c); },
    },
    addEventListener(ev, fn) { (this._handlers[ev] = this._handlers[ev] || []).push(fn); },
    removeEventListener() {},
    dispatch(ev, arg) { (this._handlers[ev] || []).forEach(f => f(arg || {})); },
    appendChild(c) {
      if (c.parentNode && c.parentNode.children) {
        c.parentNode.children = c.parentNode.children.filter(x => x !== c);
      }
      c.parentNode = this;
      this.children.push(c);
      this.childNodes.push(c);
      return c;
    },
    insertBefore(c, ref) {
      c.parentNode = this;
      const idx = ref ? this.children.indexOf(ref) : -1;
      if (idx >= 0) { this.children.splice(idx, 0, c); this.childNodes.splice(idx, 0, c); }
      else { this.children.unshift(c); this.childNodes.unshift(c); }
      return c;
    },
    removeChild(c) {
      this.children = this.children.filter(x => x !== c);
      this.childNodes = this.childNodes.filter(x => x !== c);
      c.parentNode = null;
    },
    remove() { if (this.parentNode) this.parentNode.removeChild(this); },
    get firstChild() { return this.children[0] || null; },
    get firstElementChild() { return this.children[0] || null; },
    get lastElementChild() { return this.children[this.children.length - 1] || null; },
    get className() { return [...this.classList._s].join(' '); },
    set className(v) { this.classList._s = new Set(String(v || '').split(/\s+/).filter(Boolean)); },
    focus() {}, blur() {}, click() { this.dispatch('click', { preventDefault() {} }); },
    setAttribute(k, v) { this['_' + k] = v; }, getAttribute(k) { return this['_' + k] || null; },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const out = [];
      const match = (n) => {
        if (sel.startsWith('.')) return n.classList && n.classList.contains(sel.slice(1));
        return false;
      };
      const walk = (n) => {
        for (const ch of (n.children || [])) {
          if (match(ch)) out.push(ch);
          walk(ch);
        }
      };
      walk(this);
      return out;
    },
    getBoundingClientRect() { return { top: 0, left: 0, width: 100, height: 100 }; },
    scrollIntoView() {}, closest(sel) { return sel === '.xterm' && this._inXterm ? this : null; },
  };
  return el;
}

const els = {};
const store = {};
const sent = [];
const docHandlers = {};
let notifPermCalls = 0;

class FakeSocket {
  constructor(url) {
    this.url = url;
    this.readyState = 1;
    this.bufferedAmount = 0;
    this.onopen = this.onmessage = this.onclose = this.onerror = null;
    FakeSocket.last = this;
    FakeSocket.all.push(this);
  }
  send(s) {
    if (this.readyState !== 1) throw new Error('InvalidStateError');
    sent.push(JSON.parse(s));
  }
  close() { this.readyState = 3; }
  addEventListener() {}
  deliver(obj) { if (this.onmessage) this.onmessage({ data: typeof obj === 'string' ? obj : JSON.stringify(obj) }); }
}
FakeSocket.all = [];
FakeSocket.CONNECTING = 0; FakeSocket.OPEN = 1;
FakeSocket.CLOSING = 2; FakeSocket.CLOSED = 3;

function FakeNotification() {}
FakeNotification.permission = 'default';
FakeNotification.requestPermission = () => { notifPermCalls++; return Promise.resolve('granted'); };

const sandbox = {
  console, setTimeout, clearTimeout, setInterval, clearInterval,
  JSON, Math, Date, Set, Map, Promise, Object, Array, String, Number,
  RegExp, Error, parseInt, parseFloat, isNaN, encodeURIComponent,
  decodeURIComponent, WebSocket: FakeSocket, Notification: FakeNotification,
  requestAnimationFrame: (fn) => { setTimeout(fn, 0); return 1; },
  cancelAnimationFrame: () => {},
  ResizeObserver: class { observe() {} unobserve() {} disconnect() {} },
  fetch: () => new Promise(() => {}),
  localStorage: {
    getItem: (k) => (k in store ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: (k) => { delete store[k]; },
  },
  navigator: { vibrate: () => {}, userAgent: 'node', maxTouchPoints: 0 },
  location: { protocol: 'https:', host: 'example.invalid', href: 'https://example.invalid/' },
  matchMedia: (q) => ({ matches: q.includes('max-width'), addEventListener() {}, addListener() {} }),
  document: {
    hidden: false,
    activeElement: null,
    body: makeEl('body', 'BODY'),
    head: makeEl('head', 'HEAD'),
    documentElement: makeEl('html', 'HTML'),
    getElementById: (id) => (els[id] = els[id] || makeEl(id)),
    createElement: (t) => makeEl('', t),
    createTextNode: (t) => ({ nodeType: 3, nodeValue: String(t) }),
    createDocumentFragment: () => makeEl('', 'FRAG'),
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener: (ev, fn) => { (docHandlers[ev] = docHandlers[ev] || []).push(fn); },
    removeEventListener: () => {},
  },
  visualViewport: { offsetTop: 0, offsetLeft: 0, width: 390, height: 844, addEventListener() {} },
  addEventListener: () => {},
  removeEventListener: () => {},
  scrollTo: () => {}, getComputedStyle: () => ({}),
  innerWidth: 390, innerHeight: 844, devicePixelRatio: 2,
};
sandbox.window = sandbox;
sandbox.self = sandbox;
sandbox.globalThis = sandbox;
""" + extra_sandbox + "\n" + """
vm.createContext(sandbox);
const files = """ + json.dumps(files) + r""";
for (const fp of files) {
  vm.runInContext(fs.readFileSync(fp, 'utf8'), sandbox, { filename: fp });
}
vm.runInContext(`
  globalThis.__s = {
    getLiveMode: () => liveMode,
    getLiveName: () => liveName,
    setLiveMode: (m, n) => { liveMode = m; liveName = n || 'sess'; },
    setLiveTerm: (t) => { liveTerm = t; },
    connectPty, connectView, openTerminal, closeTerminal, composeSend, wsScrollKey, viewScroll,
    createLineScroller,
    setTerminalMode, toggleMobileMode, setLiveFilter, setLiveSearch, setLiveGroup,
    renderLiveSessions, toggleBrowserNotifications,
    setLastSessions: (s) => { _lastStatusSessions = s; },
    ackSupported: () => viewAckSupported,
  };
`, sandbox);
const S = sandbox.__s;
const el = (id) => sandbox.document.getElementById(id);
const dispatchKey = (key) => (docHandlers.keydown || []).forEach(fn => fn({ key, preventDefault() {}, stopPropagation() {} }));
const results = [];
function check(name, cond) { results.push({ name, ok: !!cond }); }
(async () => {
""" + body + _REPORT + "\n})().catch(e => { console.error(e); process.exit(1); });\n"

    with tempfile.NamedTemporaryFile("w", suffix="-fulljs-test.js", delete=False) as f:
        f.write(src)
        path = f.name
    try:
        r = subprocess.run(["node", path], capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, f"node assertions failed: {r.stdout.strip()}\n{r.stderr[:1500]}"
        out = json.loads(r.stdout.strip().splitlines()[-1])
        assert out["total"] > 0 and not out["failed"]
        return out
    finally:
        os.unlink(path)


def test_agy_cards_and_mobile_reader_parity():
    """agy sessions show host/model/ctx/subagents chips and open in Reader mode on mobile (not forced to PTY!)."""
    out = _run_full_js("""
    const sessions = [
      {
        session: 'e3n-agy', command: 'agy', agent: 'agy', host: 'ct132', project: 'e3n',
        model: 'gemini-2.5-pro', ctx: 78, agents: 2, state: 'waiting', substate: 'decision',
        since_s: 45, preview: 'run_command: pytest', target: 'e3n-agy',
      },
      {
        session: 'clanker-cc', command: 'claude', agent: 'cc', project: 'clanker',
        state: 'working', substate: '', since_s: 12, preview: 'Editing live.js', target: 'clanker-cc:1.1',
      },
    ];
    S.setLastSessions(sessions);
    S.renderLiveSessions(sessions);
    const html = el('live-sessions').innerHTML;
    check('agy chip rendered', html.includes('agent-agy'));
    check('host chip rendered', html.includes('@ct132'));
    check('model chip rendered', html.includes('gemini-2.5-pro'));
    check('context meter chip rendered', html.includes('ctx 78%') && html.includes('ctx-mini'));
    check('subagent count badge rendered', html.includes('2 subagents'));
    check('decision chip rendered', html.includes('decision'));

    // Mobile default is Reader — agy MUST open in Reader mode (NOT forced to PTY!)
    S.openTerminal('e3n-agy');
    check('agy opens in Reader mode on mobile', S.getLiveMode() === 'reader');
    check('reader connected /ws/view for agy', FakeSocket.last.url.includes('/ws/view/e3n-agy'));
    S.closeTerminal();
    """)
    assert out["total"] == 8


def test_live_sessions_filter_pills_search_and_grouping():
    """Live Sessions filter pills (Needs You, agy, cc, Done), search, and Project/Host grouping work accurately."""
    out = _run_full_js("""
    const sessions = [
      { session: 'alpha-agy', command: 'agy', agent: 'agy', host: 'ct132', project: 'e3n', state: 'waiting', substate: 'question', preview: 'Ready?', target: 'alpha-agy' },
      { session: 'beta-cc', command: 'claude', agent: 'cc', project: 'clanker', state: 'working', substate: '', preview: 'Running tests', target: 'beta-cc:1.1' },
      { session: 'gamma-cc', command: 'claude', agent: 'cc', project: 'clanker', state: 'done', substate: '', preview: 'Finished', target: 'gamma-cc:1.1' },
    ];
    S.setLastSessions(sessions);

    S.setLiveFilter('waiting');
    let html = el('live-sessions').innerHTML;
    check('Needs You pill shows only waiting', html.includes('alpha-agy') && !html.includes('beta-cc') && !html.includes('gamma-cc'));

    S.setLiveFilter('agy');
    html = el('live-sessions').innerHTML;
    check('agy pill shows only agy', html.includes('alpha-agy') && !html.includes('beta-cc'));

    S.setLiveFilter('cc');
    html = el('live-sessions').innerHTML;
    check('cc pill shows only cc', !html.includes('alpha-agy') && html.includes('beta-cc') && html.includes('gamma-cc'));

    S.setLiveFilter('all');
    S.setLiveSearch('ct132');
    html = el('live-sessions').innerHTML;
    check('search filters by host/metadata', html.includes('alpha-agy') && !html.includes('beta-cc'));

    S.setLiveSearch('');
    S.setLiveGroup('host');
    html = el('live-sessions').innerHTML;
    check('host grouping renders host headers', html.includes('@ct132') && html.includes('local') && html.includes('live-group-head'));
    check('waiting host group sorts before local', html.indexOf('@ct132') < html.indexOf('>local<'));
    """)
    assert out["total"] == 6


def test_escape_modal_stack_and_reader_search_and_xterm_guard():
    """Escape closes overlays in strict priority order, closes Reader search without closing terminal,
    and never closes terminal when xterm holds focus."""
    out = _run_full_js("""
    // Open terminal in reader mode + open Reader search + open multiple modals
    S.openTerminal('sess-a');
    sandbox.toggleReaderSearch(true);
    el('sysmon-overlay').classList.add('open');
    el('newsess-overlay').classList.add('open');
    el('acct-overlay').classList.add('open');
    sandbox.ClankerUtils.updateFab();
    check('overlay-open set on body', sandbox.document.body.classList.contains('overlay-open'));

    dispatchKey('Escape');
    check('1st Escape closes acct-overlay', !el('acct-overlay').classList.contains('open') && el('newsess-overlay').classList.contains('open'));

    dispatchKey('Escape');
    check('2nd Escape closes newsess-overlay', !el('newsess-overlay').classList.contains('open') && el('sysmon-overlay').classList.contains('open'));

    dispatchKey('Escape');
    check('3rd Escape closes sysmon-overlay', !el('sysmon-overlay').classList.contains('open') && el('terminal-overlay').classList.contains('open'));

    dispatchKey('Escape');
    check('4th Escape closes Reader search WITHOUT closing terminal',
          !sandbox.isReaderSearchOpen() && el('terminal-overlay').classList.contains('open'));

    // Focus inside xterm -> Escape must NOT close terminal!
    const xtermInput = sandbox.document.createElement('textarea');
    xtermInput.classList.add('xterm-helper-textarea');
    sandbox.document.activeElement = xtermInput;
    dispatchKey('Escape');
    check('Escape while xterm focused keeps terminal open', el('terminal-overlay').classList.contains('open'));

    // Blur xterm -> Escape now closes terminal and clears overlay-open
    sandbox.document.activeElement = null;
    dispatchKey('Escape');
    check('Escape after blur closes terminal', !el('terminal-overlay').classList.contains('open'));
    check('overlay-open cleared after all closed', !sandbox.document.body.classList.contains('overlay-open'));
    """)
    assert out["total"] == 8


def test_tiled_grid_2x2_focus_strip_no_leak_and_hover_filter():
    """Grid layout chooses 2x2 for 4 panes, Focus layout never leaks .focus-strip,
    dead tiles are pruned, and ?1003h hover spam is filtered."""
    out = _run_full_js("""
    const d4 = sandbox.computeGridDims(4);
    check('4 panes choose 2x2 grid (not 3x2)', d4.cols === 2 && d4.rows === 2);
    const d6 = sandbox.computeGridDims(6);
    check('6 panes choose 3x2 grid', d6.cols === 3 && d6.rows === 2);

    // Populate tiled-grid with 4 tiles and run applyLayout('focus') 5 times
    const grid = el('tiled-grid');
    for (let i = 0; i < 4; i++) {
      const t = sandbox.document.createElement('div');
      t.classList.add('tile');
      t.id = 'tile-s' + i;
      t.dataset.session = 's' + i;
      grid.appendChild(t);
    }
    for (let k = 0; k < 5; k++) sandbox.applyLayout('focus');
    const strips = grid.querySelectorAll('.focus-strip');
    check('repeated focus layout has exactly 1 .focus-strip (no leak)', strips.length === 1);
    check('all 4 tiles preserved across focus layouts', grid.querySelectorAll('.tile').length === 4);

    // Switch back to grid -> 0 focus strips and 4 tiles
    sandbox.applyLayout('grid');
    check('switching back to grid cleans up .focus-strip', grid.querySelectorAll('.focus-strip').length === 0);
    check('gridTemplateColumns is 2 cols for 4 tiles', grid.style.gridTemplateColumns === 'repeat(2, 1fr)');

    // Hover motion throttle (?1003h button 35)
    const st = { lastHoverAt: 0 };
    const first = sandbox.ClankerUtils.filterPtyHover('\\x1b[<35;10;20M', st, 100);
    const second = sandbox.ClankerUtils.filterPtyHover('\\x1b[<35;11;20M', st, 100);
    const click = sandbox.ClankerUtils.filterPtyHover('\\x1b[<0;10;20M', st, 100);
    const wheel = sandbox.ClankerUtils.filterPtyHover('\\x1b[<64;10;20M', st, 100);
    check('burst hover motion throttled', first === '\\x1b[<35;10;20M' && second === '');
    check('mouse clicks and wheel pass through untouched', click === '\\x1b[<0;10;20M' && wheel === '\\x1b[<64;10;20M');
    """)
    assert out["total"] == 8


def test_reader_agy_prompt_and_pty_geometry_and_no_onload_notif_prompt():
    """Reader matches both ❯ and agy's > prompt; connectPty sends ?cols=&rows= and handles
    JSON ack/meta frames without writing them into xterm; scroll buttons don't focus xterm;
    page load never calls Notification.requestPermission()."""
    out = _run_full_js("""
    check('no Notification.requestPermission() on page load', notifPermCalls === 0);
    S.toggleBrowserNotifications();
    check('explicit user toggle requests permission', notifPermCalls === 1);

    // Reader status strip matches BOTH Claude Code `❯` and agy `>` prompt
    S.openTerminal('agy-test');
    sandbox.readerFrame('older line\\n> type a message\\n──────────\\nmodel: gemini · ctx 42%\\n');
    check('readerFrame extracts status below agy > prompt',
          el('reader-status').innerHTML.includes('ctx 42%') && !el('reader-status').innerHTML.includes('older line'));
    sandbox.readerFrame('old claude line\\n❯ hello\\n──────────\\nopus | ctx:55%\\n');
    check('readerFrame extracts status below claude ❯ prompt',
          el('reader-status').innerHTML.includes('ctx:55%') && !el('reader-status').innerHTML.includes('old claude line'));
    S.closeTerminal();

    // connectPty passes ?cols=&rows=, reads meta.ack, drops JSON frames from xterm,
    // wraps compose in bracketed paste, and wsScrollKey never calls focus()
    let written = [];
    let focused = 0;
    const fakeTerm = {
      cols: 112, rows: 34,
      modes: { mouseTrackingMode: 'none' },
      buffer: { active: { type: 'normal' } },
      write: (d) => written.push(d),
      focus: () => { focused++; },
      dispose: () => {},
    };
    S.setLiveMode('pty', 'e3n-agy');
    S.setLiveTerm(fakeTerm);
    S.connectPty('e3n-agy');
    const ws = FakeSocket.last;
    check('connectPty passes cols & rows in WS query', ws.url.includes('cols=112') && ws.url.includes('rows=34'));
    ws.deliver({ type: 'meta', ack: true, agent: 'agy' });
    ws.deliver({ type: 'hb' });
    check('PTY negotiated ack support from meta frame', S.ackSupported() === true);
    check('JSON control frames never written to xterm', written.length === 0);

    sent.length = 0;
    el('compose-input').value = 'line1\\nline2';
    S.composeSend();
    check('PTY compose wraps text in bracketed paste',
          sent.length >= 1 && sent[0].type === 'input' && sent[0].data === '\\x1b[200~line1\\nline2\\x1b[201~');

    const focusBefore = focused;
    S.wsScrollKey('PPage');
    S.viewScroll('up');
    check('scroll keys never call liveTerm.focus()', focused === focusBefore);
    """)
    assert out["total"] == 9


def test_sysmon_in_place_patching_and_balanced_grid():
    """Sysmon builds skeleton once and patches DOM in-place (preserving #sm-filter element
    identity & value across ticks) and balances 5-card GPU grid by spanning Disk wide."""
    out = _run_full_js("""
    const snapNoGpu = {
      host: 'box', model: 'xeon', ncpu: 4, cpu: 25, temp: 50, freq: 3200,
      load: [0.5, 0.4, 0.3], tasks: '120', uptime: 7200, cores: [10, 20, 30, 40],
      mem: { total: 1000, used: 400, avail: 600, cached: 100, buffers: 50 },
      swap: { total: 0, used: 0 },
      net: [{ iface: 'eth0', rx: 1024, tx: 2048 }],
      disk_io: [],
      fs: [{ mount: '/', used: 50, total: 100, pct: 50 }],
      top: [{ pid: 101, user: 'root', cpu: 12.3, mem: 4.5, rss: 2048, cmd: 'python3' }],
    };
    // Wire skeleton nodes properly in fake DOM by pre-populating children on renderSysmon
    sandbox.renderSysmon(snapNoGpu);
    const body1 = el('sysmon-body').innerHTML;
    check('skeleton built with sm-filter and sm-filter-clear',
          body1.includes('id="sm-filter"') && body1.includes('id="sm-filter-clear"'));
    // Second tick updates values in-place (does NOT overwrite #sysmon-body.innerHTML)
    const marker = '/*keep*/';
    el('sysmon-body').innerHTML += marker;
    const snapWithGpu = Object.assign({}, snapNoGpu, {
      cpu: 72,
      gpus: [{ name: 'RTX 2070 SUPER', util: 45, mem_used: 2048, mem_total: 8192, temp: 62, power: 90, plimit: 215 }],
    });
    sandbox.renderSysmon(snapWithGpu);
    check('2nd tick patches in-place without wiping sysmon-body innerHTML',
          el('sysmon-body').innerHTML.includes(marker));
    check('CPU bar width patched to 72.0%', el('sm-cpu-bar-fill').style.width === '72.0%');
    check('5-card GPU host sets Disk card wide to eliminate grid hole',
          el('sm-card-disk').classList.contains('wide') === true);
    """)
    assert out["total"] == 4


def test_backdrop_click_dismisses_floating_windows_without_drag_false_close():
    """Pressing outside any floating window (New Session, Switch Account, Tiled Picker,
    Orchestration) dismisses it; clicking inside or dragging out from inside does NOT."""
    out = _run_full_js("""
    const innerChild = makeEl('inner-child');
    const cases = [
      ['newsess-overlay', () => el('newsess-overlay').classList.add('open')],
      ['acct-overlay', () => el('acct-overlay').classList.add('open')],
      ['tile-picker', () => el('tile-picker').classList.add('open')],
      ['orch-overlay', () => el('orch-overlay').classList.add('open')],
    ];
    for (const [id, openIt] of cases) {
      const ov = el(id);
      openIt();
      // 1. Click inside dialog child -> stays open
      ov.dispatch('pointerdown', { target: innerChild });
      ov.dispatch('click', { target: innerChild });
      check(id + ' stays open on inner click', ov.classList.contains('open') === true);
      // 2. Drag selection starting inside dialog and releasing on backdrop -> stays open
      ov.dispatch('pointerdown', { target: innerChild });
      ov.dispatch('click', { target: ov });
      check(id + ' stays open when drag started inside', ov.classList.contains('open') === true);
      // 3. Real press on backdrop outside dialog -> closes
      ov.dispatch('pointerdown', { target: ov });
      ov.dispatch('click', { target: ov });
      check(id + ' closes on outside backdrop click', ov.classList.contains('open') === false);
    }
    """)
    assert out["total"] == 12


def test_new_session_form_offers_a_new_project():
    """Owner 2026-12-22: "there is no way to create a new project when creating a session"."""
    out = _run_full_js("""
    const calls = [];
    const alerts = [];
    let answer = { ok: true, session: 'my-idea-cc', project: 'my-idea' };
    let list = { projects: [{ name: 'alpha' }], agy_hosts: ['h1', 'h2'] };
    sandbox.alert = (m) => alerts.push(m);
    sandbox.fetch = async (url, o) => {
      calls.push([url, o && o.body ? JSON.parse(o.body) : null]);
      const body = url.startsWith('/api/projects') ? list
        : url.startsWith('/api/session/new') ? answer : { enabled: false, slots: [] };
      return { ok: !body.error, status: body.error ? 400 : 200, json: async () => body };
    };
    const tick = () => new Promise(r => setTimeout(r, 5));
    const posted = () => calls.filter(c => c[0] === '/api/session/new').map(c => c[1]);
    const sel = el('newsess-project');
    Object.defineProperty(sel, 'options', { get() { return sel.children; } });
    Object.defineProperty(sel, 'innerHTML', { set() { sel.children = [sandbox.document.createElement('option')]; }, get() { return ''; } });
    Object.defineProperty(sel, 'selectedOptions', { get() { return sel.children.filter(o => o.value === sel.value); } });
    const row = () => el('newsess-newproj-row').style.display;
    el('newsess-agent').value = 'cc';

    sandbox.openNewSession(); await tick();
    check('offered first', sel.children[1].value === '+new' && sel.children[1].textContent === '+ New project…');
    check('listed projects follow', sel.children[2].value === 'alpha');
    check('hidden until chosen', row() === 'none');

    sel.value = '+new'; sandbox.syncNewProject(true);
    check('name field shown', row() === '');
    await sandbox.createNewSession();
    check('a name is required', alerts.length === 1 && alerts[0].includes('Name the new project') && posted().length === 0);

    el('newsess-newproj').value = ' my idea! '; sandbox.syncNewProject();
    check('says what it creates', el('newsess-newproj-note').textContent.includes('~/projects/my-idea '));
    el('newsess-shell').checked = true; sandbox.syncNewSessionShell();
    check('a bare shell has no project', row() === 'none');
    el('newsess-shell').checked = false; sandbox.syncNewSessionShell();

    answer = { error: 'no slot', project_created: 'my-idea' };
    list = { projects: [{ name: 'alpha' }, { name: 'my-idea' }], agy_hosts: ['h1', 'h2'] };
    await sandbox.createNewSession(); await tick();
    const p = posted()[0];
    check('posted', p.new_project === true && p.project === 'my-idea' && !('host' in p));
    check('a retry picks the project that was made', sel.value === 'my-idea' && row() === 'none');

    el('newsess-agent').value = 'agy';
    sandbox.syncNewSessionAgent(); await tick();
    const news = sel.children.filter(o => o.value === '+new');
    check('one per agy host', news.length === 2 && news[1].textContent === '+ New project on h2…' && news[1].dataset.host === 'h2');
    """)
    assert out["total"] == 10


def test_a_read_only_session_opens_its_transcript_and_nothing_else():
    """A Claude outside tmux: Reader only, no socket, no typing, no reconnect loop."""
    _run_full_js("""
    const sessions = [{ session: 'Old game', command: 'claude', state: 'waiting', preview: 'c', target: null,
                        open_id: 'bg-5f2ab19c', open: 'read' }];
    S.setLastSessions(sessions);
    FakeSocket.last = null;
    S.openTerminal('bg-5f2ab19c');
    check('its name is the title', el('terminal-title').textContent === 'Old game');
    check('Reader', S.getLiveMode() === 'reader');
    check('no socket', FakeSocket.last === null);
    check('the page says why', el('terminal-body').children.some(c => (c.textContent || '').includes('outside tmux')));
    S.setTerminalMode('pty');
    check('Term is refused', S.getLiveMode() === 'reader' && FakeSocket.last === null);
    S.closeTerminal();
    S.openTerminal('other-cc');
    check('the next session is not read only', FakeSocket.last && FakeSocket.last.url.includes('/ws/'));
    S.closeTerminal();
    """)


def test_scrolling_moves_as_far_as_the_wheel_or_the_finger():
    """2026-12-23, "scrolling feels off and not controllable": each wheel event sent 3 lines
    or more, so 100 px of trackpad (25 events of 4 px) moved 75 lines. 17 px are one line."""
    _run_full_js("""
    let q = [], now = 1000;
    sandbox.requestAnimationFrame = (fn) => { q.push(fn); return q.length; };
    sandbox.cancelAnimationFrame = () => { q = []; };
    const realNow = sandbox.Date.now;
    sandbox.Date.now = () => now;
    const frame = () => { const f = q; q = []; f.forEach(x => x()); };
    let sent = [];
    const sum = () => sent.reduce((a, b) => a + b, 0);
    const make = () => { sent = []; return S.createLineScroller(() => 17, n => sent.push(n)); };

    let s = make();
    for (let i = 0; i < 25; i++) { s.wheel({ deltaY: 4, deltaMode: 0 }); frame(); }
    check('25 trackpad events of 4 px: 5 lines, not 75', sum() === 5);
    s = make(); s.wheel({ deltaY: 100, deltaMode: 0 }); frame();
    check('a mouse notch of 100 px: 5 lines', sum() === 5);
    s = make(); s.wheel({ deltaY: -3, deltaMode: 1 }); frame();
    check('3 lines (deltaMode 1) up: 3 lines', sum() === -3);
    s = make(); s.wheel({ deltaY: 16, deltaMode: 0 }); frame(); s.wheel({ deltaY: -17, deltaMode: 0 }); frame();
    check('a turn answers at once', sum() === -1);

    s = make(); s.touchStart(500, now); now += 200; s.touchMove(449, now); frame(); now += 200; s.touchEnd(now); frame();
    check('a slow drag of 51 px: 3 lines and no glide', sum() === 3 && q.length === 0);
    s = make(); s.touchStart(500, now);
    for (let y = 480; y >= 400; y -= 20) { now += 16; s.touchMove(y, now); frame(); }
    const dragged = sum(); s.touchEnd(now);
    let n = 0; while (q.length && n < 500) { now += 16; frame(); n++; }
    check('a flick glides on and stops by itself', sum() > dragged + 5 && n > 5 && n < 200);
    s = make(); s.touchStart(500, now);
    for (let y = 480; y >= 400; y -= 20) { now += 16; s.touchMove(y, now); frame(); }
    s.touchEnd(now); now += 16; frame(); s.touchStart(300, now);
    const held = sum(); for (let i = 0; i < 20; i++) { now += 16; frame(); }
    check('a finger on the glass stops it', sum() === held);

    sent = []; let at = 30;                       // View: a frame with 30 px left above it
    const absorb = (px) => { const to = Math.min(30, Math.max(0, at + px)); const left = px - (to - at); at = to; return left; };
    s = S.createLineScroller(() => 17, k => sent.push(k), absorb);
    s.wheel({ deltaY: -81, deltaMode: 0 }); frame();
    check('the frame first, the rest to the program', at === 0 && sum() === -3);
    s.wheel({ deltaY: 47, deltaMode: 0 }); frame();
    check('and the same on the way down', at === 30 && sum() === -2);
    sandbox.Date.now = realNow;
    """)
