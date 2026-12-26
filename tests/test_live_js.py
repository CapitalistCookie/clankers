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
import random
import shutil
import subprocess
import sys
import tempfile

import pytest

_WEB = os.path.join(os.path.dirname(__file__), "..", "lib", "web")
_LIST = os.path.abspath(os.path.join(_WEB, "list.js"))
_LIVE = os.path.abspath(os.path.join(_WEB, "live.js"))
_UTILS = os.path.abspath(os.path.join(_WEB, "utils.js"))
_WATCH = os.path.abspath(os.path.join(_WEB, "livewatch.js"))
_KEYS = os.path.abspath(os.path.join(_WEB, "keys.js"))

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
const store = {}, session = {};
let touch = true;            // what (pointer: coarse) answers
const winHandlers = {};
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
  drop(code, reason) { this.readyState = 3; if (this.onclose) this.onclose({ code, reason: reason || '' }); }
  addEventListener() {}
  deliver(obj) { if (this.onmessage) this.onmessage({ data: JSON.stringify(obj) }); }
}
FakeSocket.CONNECTING = 0; FakeSocket.OPEN = 1;
FakeSocket.CLOSING = 2;    FakeSocket.CLOSED = 3;

const sandbox = {
  console, setTimeout, clearTimeout, setInterval, clearInterval,
  JSON, Math, Date, Set, Map, Promise, Object, Array, String, Number,
  RegExp, Error, parseInt, parseFloat, isNaN, encodeURIComponent,
  decodeURIComponent, TextDecoder, WebSocket: FakeSocket,
  requestAnimationFrame: (fn) => { setTimeout(fn, 0); return 1; },
  cancelAnimationFrame: () => {},
  ResizeObserver: class { observe() {} unobserve() {} disconnect() {} },
  fetch: () => new Promise(() => {}),          // never resolves: no status polling
  localStorage: {
    getItem: (k) => (k in store ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: (k) => { delete store[k]; },
  },
  sessionStorage: {
    getItem: (k) => (k in session ? session[k] : null),
    setItem: (k, v) => { session[k] = String(v); },
  },
  history: {
    state: null, length: 1,
    pushState(st, t, url) { this.length++; this.replaceState(st, t, url); },
    replaceState(st, t, url) { this.state = st; sandbox.location.hash = url.includes('#') ? url.slice(url.indexOf('#')) : ''; },
  },
  navigator: { vibrate: () => {}, userAgent: 'node', maxTouchPoints: 0 },
  location: { protocol: 'https:', host: 'example.invalid', href: 'https://example.invalid/',
              hash: '', pathname: '/', search: '' },
  matchMedia: (q) => ({ matches: q.includes('coarse') ? touch : q.includes('fine') ? !touch : !q.includes('display-mode'), addEventListener() {}, addListener() {} }),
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
  addEventListener: (ev, fn) => { (winHandlers[ev] = winHandlers[ev] || []).push(fn); },
  removeEventListener: () => {},
  scrollTo: () => {}, getComputedStyle: () => ({}),
  innerWidth: 400, innerHeight: 800, devicePixelRatio: 2,
};
sandbox.window = sandbox;
sandbox.self = sandbox;
sandbox.globalThis = sandbox;

vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(%(list)s, 'utf8'), sandbox, { filename: 'list.js' });
vm.runInContext(fs.readFileSync(%(utils)s, 'utf8'), sandbox, { filename: 'utils.js' });
vm.runInContext(fs.readFileSync(%(watch)s, 'utf8'), sandbox, { filename: 'livewatch.js' });
vm.runInContext(fs.readFileSync(%(live)s, 'utf8'), sandbox, { filename: 'live.js' });
vm.runInContext(fs.readFileSync(%(keys)s, 'utf8'), sandbox, { filename: 'keys.js' });

// Reach live.js's top-level `let` bindings, which a vm script keeps lexically
// scoped. Written here (not in live.js) so production ships no test hooks.
vm.runInContext(`
  globalThis.__t = {
    composeSend, sendText, wsKey, connectView, closeTerminal, _ackSweep,
    composeRetry, setTerminalMode, openFromUrl, status: (s) => { _lastStatusSessions = s; updateTermState(); },
    open: (n, m) => { liveMode = m || 'view'; liveName = n; _loadBox(); connectView(n); },
    leave: _teardownActiveSession,
    name: () => liveName, ended: () => liveEnded, repeat: () => reconnectTimer,
    uplinkPending: () => (uplink ? uplink.pending() : -1),
    ACK_TIMEOUT_MS,
  };
`, sandbox);

const T = sandbox.__t;
const el = (id) => sandbox.document.getElementById(id);
const results = [];
function check(name, cond) { results.push({ name, ok: !!cond }); }
function reset() { sent.length = 0; }
function connect(name) {
  T.open(name || 'sess');
  const ws = FakeSocket.last;
  ws.onopen(); ws.deliver({ type: 'meta', tui: true, ack: true });
  reset();
  return ws;
}
const box = () => el('compose-input');
const type = (v) => { box().value = v; box().dispatch('input'); };
const note = () => (el('compose-note').classList.contains('show') ? el('compose-note-text').textContent : '');
const enter = (more) => { let stopped = false; box().dispatch('keydown', Object.assign({ key: 'Enter', preventDefault() { stopped = true; }, stopPropagation() {} }, more)); return stopped; };
const later = (ms, fn) => { const now = Date.now; Date.now = () => now() + ms; try { fn(); } finally { Date.now = now; } };
"""

_REPORT = """
const failed = results.filter(r => !r.ok);
console.log(JSON.stringify({ total: results.length, failed: failed.map(f => f.name) }));
process.exit(failed.length ? 1 : 0);
"""


def _run_js(body, report=_REPORT):
    src = (_HARNESS % {"list": json.dumps(_LIST), "utils": json.dumps(_UTILS), "watch": json.dumps(_WATCH), "live": json.dumps(_LIVE), "keys": json.dumps(_KEYS)})
    src += body + report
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
    check('Retry and the end button too', el('compose-retry')._handlers.click.length === 1 && el('terminal-end-btn')._handlers.click.length === 1);
    """)
    assert out["total"] == 4


def test_enter_on_a_touch_keyboard_is_a_new_line_and_only_the_button_sends():
    """The operator, 2026-12-23. A phone reports Enter as 'Enter', as 'Unidentified' (229), or
    only as an input event: whatever it is, the browser puts the new line in and nothing goes out."""
    _run_js("""
    connect();
    type('one');
    for (const e of [{}, { key: 'Unidentified', keyCode: 229 }, { isComposing: true }, { shiftKey: true }, { ctrlKey: true }])
      check('left to the browser ' + JSON.stringify(e), enter(e) === false);
    check('nothing sent', sent.length === 0);
    type('one\\ntwo\\n');
    el('compose-send').click();
    check('the button sends one message', sent.length === 1 && sent[0].type === 'message' && sent[0].data === 'one\\ntwo');

    touch = false; reset();
    type('desk');
    check('desktop, Shift+Enter: a new line', enter({ shiftKey: true }) === false && sent.length === 0);
    check('desktop, Enter that ends a composition', enter({ isComposing: true }) === false && enter({ keyCode: 229 }) === false && sent.length === 0);
    check('desktop, Enter sends', enter() === true && sent.length === 1 && sent[0].data === 'desk');
    """)


def test_a_message_is_one_frame_with_one_verdict():
    _run_js("""
    const ws = connect();
    type('hello world');
    check('sent', T.composeSend() === true);
    check('one frame with a receipt', sent.length === 1 && sent[0].type === 'message' && sent[0].data === 'hello world' && typeof sent[0].seq === 'number');
    check('box cleared once it left the browser', box().value === '');
    check('one round trip outstanding', T.uplinkPending() === 1);
    ws.deliver({ type: 'ack', seq: sent[0].seq, ok: true });
    check('the ack settles it', T.uplinkPending() === 0 && note() === '');
    reset(); T.composeSend();
    check('the button on an empty box is the Enter key', sent.length === 1 && sent[0].type === 'key' && sent[0].data === 'Enter');
    """)


def test_a_message_that_cannot_leave_stays_in_the_box():
    """THE regression of 2026-09-10: it cleared the box and sent nothing. readyState and
    bufferedAmount are the two signals: closed, still connecting, or queued and not draining."""
    _run_js("""
    for (const [what, spoil] of [['closed', ws => { ws.readyState = 3; }], ['connecting', ws => { ws.readyState = 0; }],
                                 ['stalled', ws => { ws.bufferedAmount = 4 * 1024 * 1024; }]]) {
      const ws = connect(what);
      spoil(ws); type('do not lose me');
      check(what + ': reported', T.composeSend() === false);
      check(what + ': nothing sent', sent.length === 0);
      check(what + ': the text is still there', box().value === 'do not lose me');
      check(what + ': and why', note() === 'Not sent: no connection.');
    }
    const ws = connect('closed');
    check('the verdict is still there in its session', note() !== '');
    T.composeRetry();
    check('Retry sends it', sent.length === 1 && sent[0].data === 'do not lose me' && box().value === '' && note() === '');
    """)


def test_a_refused_message_comes_back_with_the_reason():
    _run_js("""
    const ws = connect();
    type('rejected'); T.composeSend(); type('the next one');
    ws.deliver({ type: 'ack', seq: sent[0].seq, ok: false, err: "can't find pane" });
    check('the reason', note() === "Not sent: can't find pane.");
    check('what was typed since is not overwritten', box().value === 'the next one');
    reset(); T.composeRetry();
    check('Retry sends the message, not the draft', sent[0].data === 'rejected' && box().value === 'the next one');
    ws.deliver({ type: 'ack', seq: sent[0].seq, ok: false, maybe: true, err: 'timed out' });
    check('perhaps it arrived: no false claim', /^Not confirmed/.test(note()));
    """)


def test_silence_is_judged_once_and_a_late_answer_takes_it_back():
    """No ack: a half-open uplink, where readyState stays OPEN and the frames keep coming."""
    _run_js("""
    const ws = connect();
    type('swallowed'); T.composeSend(); const seq = sent[0].seq;
    T._ackSweep();
    check('not judged while in flight', box().value === '' && note() === '');
    later(T.ACK_TIMEOUT_MS + 1000, () => T._ackSweep());
    check('the message comes back', box().value === 'swallowed' && /^Not confirmed/.test(note()));
    check('over a new socket', FakeSocket.last !== ws);
    ws.deliver({ type: 'ack', seq, ok: true });
    check('it had arrived after all', box().value === '' && note() === '');
    ws.deliver({ type: 'ack', seq, ok: true });
    check('once', box().value === '' && note() === '');
    """)


def test_send_and_close_at_once_is_no_failure():
    _run_js("""
    const ws = connect('a');
    type('bye'); T.composeSend(); const seq = sent[0].seq;
    T.leave();
    check('the socket stays for the answer', ws.readyState === 1);
    ws.deliver({ type: 'ack', seq, ok: true });
    check('then it closes', ws.readyState === 3);
    connect('a');
    check('no false alarm', box().value === '' && note() === '');

    const w2 = connect('b');
    type('lost'); T.composeSend(); T.leave(); w2.drop(1006);
    connect('c');
    check('another session shows nothing of it', box().value === '' && note() === '');
    connect('b');
    check('its own does', box().value === 'lost' && /^Not confirmed/.test(note()));
    """)


def test_every_session_has_its_own_draft():
    _run_js("""
    connect('a'); type('for a');
    connect('b');
    check('b is empty', box().value === '');
    type('for b'); T.leave(); connect('a');
    check('a kept its own', box().value === 'for a');
    check('kept over a reload, and on a phone for the page of the next ping', JSON.stringify(JSON.parse(store.clanker_drafts)) === '{"a":"for a","b":"for b"}');
    T.composeSend();
    check('a sent draft is gone', JSON.stringify(JSON.parse(store.clanker_drafts)) === '{"b":"for b"}');
    """)


def test_why_the_socket_closed_decides_what_the_page_does():
    _run_js("""
    const shown = () => el('terminal-end').classList.contains('show') && el('terminal-end-text').textContent;
    let ws = connect('a');
    ws.drop(1006);
    check('a broken link: connect again', T.repeat() !== null && !T.ended() && !shown());

    T.leave(); ws = connect('b'); let n = FakeSocket.last;
    ws.drop(4404, 'This session has ended');
    check('gone: it says so and stops', shown() === 'This session has ended.' && T.repeat() === null);
    check('nothing to type into', el('terminal-overlay').classList.contains('no-input'));
    check('no new socket', FakeSocket.last === n);

    T.leave(); check('the next session starts clean', !shown());
    ws = connect('c'); ws.drop(4409, 'too many');
    check('refused: the reason', shown() === 'Not opened: too many');
    el('terminal-end-btn').click();
    check('Try again connects', !shown() && FakeSocket.last !== ws);
    T.leave();
    """)


def test_the_arrows_repeat_while_held_and_never_run_ahead():
    """While the session asks something, the arrows are its own keys."""
    _run_js("""
    T.status(%s);
    const ws = connect('q');
    const timers = []; const realSet = sandbox.setTimeout, realClear = sandbox.clearTimeout;
    sandbox.setTimeout = (fn, ms) => { timers.push({ fn, ms }); return timers.length; };
    sandbox.clearTimeout = (id) => { if (id) timers[id - 1].fn = null; };
    const tick = () => { const t = timers[timers.length - 1]; if (t && t.fn) { const f = t.fn; t.fn = null; f(); return true; } return false; };
    const answer = () => sent.forEach(f => ws.deliver({ type: 'ack', seq: f.seq, ok: true }));
    const up = el('key-up');
    up.dispatch('pointerdown', {});
    check('one at once', sent.length === 1 && sent[0].type === 'key' && sent[0].data === 'Up');
    for (let i = 0; i < 10; i++) tick();
    check('no answer: at most 3 on the way', sent.length === 3);
    answer(); tick();
    check('answered: it goes on', sent.length === 4);
    up.dispatch('pointerup', {});
    check('and stops with the finger', tick() === false && sent.length === 4);
    el('key-down').dispatch('pointerdown', { button: 2 });
    check('not with the right button', sent.length === 4);
    sandbox.setTimeout = realSet; sandbox.clearTimeout = realClear;
    """ % _ASKS)


_ASKS = "[{ session: 'q', agent: 'agy', command: 'agy', state: 'waiting', substate: 'decision', target: 'q' }]"


def test_a_message_never_answers_a_question_of_agy_by_accident():
    """Real agy 1.6.3, 2026-12-23: text + Enter while it asked "Allow creation of this file?"
    allowed it. Claude queues such a message, so it is not held back."""
    _run_js("""
    const asks = %s, idle = asks.map(s => Object.assign({}, s, { state: 'done', substate: '' }));
    const button = () => el('compose-retry').textContent;
    connect('q'); T.status(asks); type('no, wait');
    el('compose-send').click();
    check('held back, and the text stays', sent.length === 0 && box().value === 'no, wait' && /^agy asks something/.test(note()));
    touch = false; enter(); touch = true;
    check('Enter on a desktop too', sent.length === 0);
    check('the arrows answer', T.wsKey('Down') && sent.length === 1); reset();
    type('no, really');
    check('the way out', button() === 'Type anyway');
    el('compose-retry').click();
    check('sends what is in the box now', sent.length === 1 && sent[0].type === 'message' && sent[0].data === 'no, really' && note() === '');
    FakeSocket.last.deliver({ type: 'ack', seq: sent[0].seq, ok: false, err: 'x' }); reset();
    check('it failed: Retry', button() === 'Retry');
    el('compose-retry').click();
    check('Retry is held back as well', sent.length === 0 && button() === 'Type anyway');
    T.status(idle);
    check('answered: the verdict from before is back', button() === 'Retry' && note() === 'Not sent: x.');
    el('compose-retry').click();
    check('and goes', sent.length === 1 && sent[0].data === 'no, really'); reset();

    T.status(asks); type(''); el('compose-send').click();
    check('the empty box is the Enter key: it picks what the arrows chose', sent.length === 1 && sent[0].data === 'Enter'); reset();
    T.status([Object.assign({}, asks[0], { agent: 'cc' })]); type('for Claude'); el('compose-send').click();
    check('Claude is not held back', sent.length === 1 && sent[0].data === 'for Claude'); reset();

    T.leave(); T.status(idle); T.open('q', 'reader'); FakeSocket.last.onopen(); reset();
    sandbox.readerAsks = () => true; type('hm'); el('compose-send').click();
    check('Chat knows of a question that the status does not show', sent.length === 0 && button() === 'Type anyway');
    """ % _ASKS)


_KEYS_HELP = """
    const ses = (more) => [Object.assign({ session: 's', command: 'claude', state: 'done', substate: '', target: 's' }, more)];
    const caret = (at) => { box().selectionStart = box().selectionEnd = at === undefined ? box().value.length : at; };
    box().setSelectionRange = (a, b) => { box().selectionStart = a; box().selectionEnd = b; };
    const put = (v) => { box().value = v; caret(); box().dispatch('input'); };
    const key = (k, more) => { let stopped = false;
      box().dispatch('keydown', Object.assign({ key: k, preventDefault() { stopped = true; }, stopPropagation() {} }, more)); return stopped; };
    const tick = () => new Promise(r => setTimeout(r, 0));
    const answer = (more) => { const f = sent[sent.length - 1]; FakeSocket.last.deliver(Object.assign({ type: 'ack', seq: f.seq, ok: true }, more)); };
    const answers = {};
    sandbox.fetch = (url) => { const u = Object.keys(answers).find(k => url.includes(k));
      return u ? Promise.resolve({ ok: true, json: () => Promise.resolve(answers[u]) }) : new Promise(() => {}); };
    const main = (fn) => fn().then(report, (e) => { console.error(e); process.exit(2); });
    const report = () => { const bad = results.filter(r => !r.ok);
      console.log(JSON.stringify({ total: results.length, failed: bad.map(f => f.name) })); process.exit(bad.length ? 1 : 0); };
"""


def _run_keys(body):
    """For keys.js: the body may wait for answers of the server."""
    return _run_js(_KEYS_HELP + "main(async () => {" + body + "}); process.exitCode = 3;", report="")


def test_up_takes_the_message_back_and_then_walks_through_the_earlier_ones():
    _run_keys("""
    answers['said=1'] = { src: 'x', start: 5, at_start: true, said: [{ at: 9, text: 'newest' }, { at: 7, text: 'older' }] };
    touch = false; T.status(ses()); connect('s'); put('');
    el('key-up').dispatch('click', { detail: 0 });
    check('it asks the terminal first', sent.length === 1 && sent[0].type === 'take' && sent[0].have === 0 && !!sent[0].who);
    el('key-up').dispatch('click', { detail: 0 });
    check('once', sent.length === 1);
    answer({ took: { from: 'queue', text: 'one\\ntwo', n: 1 } }); await tick();
    check('the waiting messages are in the box', box().value === 'one\\ntwo' && /^Taken back/.test(note()));
    T.leave(); connect('s'); put('mine'); caret(0); key('ArrowUp');
    check('it says what it has', sent[0].type === 'take' && sent[0].have === 1);
    answer({ took: { from: 'none' } }); await tick(); await tick();
    check('nothing there: the newest message', box().value === 'newest' && /^Message 2 of 2/.test(note()));
    key('ArrowUp'); check('older', box().value === 'older');
    key('ArrowUp'); check('and there it ends', box().value === 'older');
    key('ArrowDown'); key('ArrowDown'); check('Down leads back to the draft', box().value === 'mine');
    check('no key went to the terminal', sent.length === 1);
    put('a line\\nand one'); caret(9); check('inside a text the arrow moves the caret', key('ArrowUp') === false && sent.length === 1);
    """)


def test_a_text_that_was_taken_is_never_lost():
    _run_keys("""
    T.status(ses()); connect('s'); put('');
    sandbox.boxUp();
    later(T.ACK_TIMEOUT_MS + 100, T._ackSweep);
    check('no answer: it says so', /^No answer from the terminal/.test(note()) && box().value === '');
    answer({ took: { from: 'draft', text: 'late', n: 1 } }); await tick();
    check('a late answer still counts', box().value === 'late');
    put(''); reset(); later(6000, () => sandbox.boxUp());
    check('the next one knows of it', sent[0].have === 1);
    answer({ took: { from: 'kept', why: 'Too long: edit it in Terminal' } });
    check('kept: why', /^Too long/.test(note()) && box().value === '');
    later(12000, () => sandbox.boxUp()); reset();
    T.status(ses({ agent: 'shell', command: 'shell' })); later(18000, () => sandbox.boxUp());
    check('a shell has its own history', sent.length === 1 && sent[0].data === 'Up');
    """)


_ACTIONS = """
    const cmd = (name, more) => Object.assign({ name, what: name + ' it', hint: '', source: '', aliases: [], screen: false, ask: false, choices: null }, more);
    answers['/api/actions/'] = { agent: 'cc', keys: [], commands: [cmd('compact', { ask: true }), cmd('context', { screen: true }), cmd('btw', { hint: '<question>' }),
      cmd('model', { screen: true, choices: [{ value: 'opus', what: 'Big' }, { value: 'haiku', what: 'Fast' }] }), cmd('ship-it', { source: 'project' }), cmd('clear', { ask: true, aliases: ['reset'] })] };
    const rows = () => el('palette-list').children.slice(el('palette-list').children.length - 0);
    const shown = () => el('palette').classList.contains('open');
    const names = () => { const l = drawn(); return l.map(n => (n.children[0] || {}).textContent); };
    Object.defineProperty(el('palette-list'), 'textContent', { set() { el('palette-list').children = []; }, get() { return ''; } });
    const drawn = () => el('palette-list').children.filter(n => n.className && n.className.startsWith('pal-row'));
"""


def test_a_slash_opens_the_commands_and_enter_runs_what_is_safe():
    _run_keys(_ACTIONS + """
    let screens = 0; sandbox.readerShowScreen = () => { screens++; };
    touch = false; T.status(ses()); T.open('s', 'reader'); FakeSocket.last.onopen(); reset();
    put('/'); await tick(); await tick();
    check('open, with all of them', shown() && drawn().length === 6);
    put('/co'); check('the start of the name first', names().slice(0, 2).sort().join() === '/compact,/context');
    put('/it'); check('the start of a word in it', names()[0] === '/ship-it');
    put('/res'); check('another name of it', names()[0] === '/clear');
    put('/conte'); key('Enter');
    check('Enter runs it', sent.length === 1 && sent[0].type === 'message' && sent[0].data === '/context' && box().value === '' && !shown());
    check('its page is on the screen of the session', screens === 1);
    reset(); put('/btw what'); key('Enter'); reset();
    put('/compa'); key('Enter');
    check('a command that cannot be undone waits for Send', sent.length === 0 && box().value === '/compact');
    key('Enter'); check('and then runs', sent.length === 1 && sent[0].data === '/compact');
    reset(); put('/mod'); key('Enter'); check('Enter on a choice list: the choices', box().value === '/model ' && !sent.length); key('Enter');
    check('and once more: its menu, nothing is set', sent.length === 1 && sent[0].data === '/model' && screens === 2); reset();
    put('/mod'); key('Tab'); check('Tab completes', box().value === '/model ' && names().join() === 'Open its menu,opus,haiku', names());
    put('/model ha'); check('its choices are filtered', names().join() === 'haiku'); key('Enter');
    check('and run', sent.length === 1 && sent[0].data === '/model haiku');
    reset(); put('/btw'); key('Enter'); check('it needs a text', sent.length === 0 && box().value === '/btw ');
    put('/btw why'); key('Enter'); check('with the text it goes', sent.length === 1 && sent[0].data === '/btw why');
    put('/'); check('used lately stands first', names().slice(0, 2).join() === '/btw why,/model haiku');
    put('/srv/data/x is a path'); check('a path is no command', !shown());
    put('/nosuch'); reset(); key('Enter'); check('a command that nobody knows still goes', sent.length === 1 && sent[0].data === '/nosuch');
    put('half a message'); sandbox.togglePalette('commands');
    check('the button makes room', box().value === '/' && shown()); sandbox.closePalette();
    check('and gives the message back', box().value === 'half a message' && !shown());
    T.leave(); T.status([Object.assign({}, ses()[0], { session: 'n' })]); T.open('n', 'reader'); FakeSocket.last.onopen(); screens = 0; reset();
    put('/context'); key('Enter'); check('sent before the list came', sent.length === 1 && screens === 0);
    await tick(); await tick(); check('its page opens when the list says so', screens === 1 && sent.length === 1);
    T.leave(); T.open('s', 'reader'); FakeSocket.last.onopen();
    T.status(ses({ agent: 'agy', state: 'waiting', substate: 'decision' })); reset(); put('/context'); key('Enter');
    check('held back while agy asks, and it stays', sent.length === 0 && box().value === '/context');
    """)


def test_the_keys_of_the_agent_work_in_the_message_box():
    _run_keys("""
    touch = false; T.status(ses({ state: 'working' })); T.open('s', 'reader'); FakeSocket.last.onopen(); reset();
    const got = () => { const f = sent.map(x => (x.type === 'key' ? [].concat(x.data).join(' ') : x.type + (x.now ? ' now' : ''))).join(); reset(); return f; };
    const ctrl = (k, more) => key(k, Object.assign({ ctrlKey: true }, more));
    put('text'); check('Ctrl+B', ctrl('b') && got() === 'C-b');
    check('Shift+Tab', key('Tab', { shiftKey: true }) && got() === 'BTab');
    check("a Mac's Alt+P", key('π', { altKey: true, code: 'KeyP' }) && got() === 'M-p');
    check('Ctrl+X waits', ctrl('x') && got() === ''); check('Ctrl+X Ctrl+S sends now', ctrl('s') && got() === 'message now' && box().value === '');
    ctrl('x'); ctrl('s'); check('with an empty box: the queue', got() === 'C-x C-s');
    ctrl('x'); ctrl('k'); check('any other chord goes in one piece', got() === 'C-x C-k');
    put('now'); ctrl('Enter'); check('Ctrl+Enter', got() === 'message now');
    put('aside'); ctrl('s'); check('Ctrl+S puts it aside', box().value === '' && got() === ''); ctrl('s'); check('and back', box().value === 'aside');
    box().selectionStart = 0; check('the browser cuts a selection', ctrl('x') === false && ctrl('c') === false && got() === '');
    caret(); ctrl('c'); check('Ctrl+C empties the box', box().value === '' && got() === ''); ctrl('c'); check('then it goes to the agent', got() === 'C-c');
    check('the browser keeps the others', ctrl('v') === false && ctrl('a') === false && ctrl('z') === false && key('a') === false);
    check('a letter of an IME is not looked at', key('Escape', { isComposing: true }) === false && got() === '');
    check('Esc interrupts', key('Escape') && got() === 'Escape');
    await new Promise(r => setTimeout(r, 560));
    check('and looks for the message', sent.length === 1 && sent[0].type === 'take' && sent[0].draft === true);
    answer({ took: { from: 'draft', text: 'not yet answered', n: 1 } }); check('it is back', box().value === 'not yet answered'); reset();
    T.status(ses({ agent: 'agy', state: 'working' })); put('');
    ctrl('x'); check('agy: Ctrl+X is no chord', got() === ''); ctrl('b'); check('agy has no Ctrl+B', got() === '');
    key('m', { altKey: true }); check('Alt+M', got() === 'M-m'); ctrl('k'); check('Ctrl+K approves', got() === 'C-k');
    T.status(ses({ agent: 'shell', command: 'shell' })); check('a shell: the box is only a box', ctrl('b') === false && got() === '');
    T.status(ses());
    check('Terminal of the desktop: past the prefix of tmux', sandbox.ptyKey({ key: 'b', ctrlKey: true }) && got() === 'C-b');
    check('Shift+Enter is a new line', sandbox.ptyKey({ key: 'Enter', shiftKey: true }) && got() === 'C-j');
    check('the rest is for xterm', !sandbox.ptyKey({ key: 'c', ctrlKey: true }) && !sandbox.ptyKey({ key: 'a' }) && got() === '');
    """)


def test_typing_straight_into_the_terminal():
    _run_keys("""
    T.status(ses()); connect('s');
    const f = el('direct-input');
    sandbox.setDirect(true);
    check('it asks for the cursor', sent.length === 1 && sent[0].type === 'cursor' && sent[0].on === true); reset();
    const now = (v, composing) => { f.value = v; f.dispatch('input', { isComposing: !!composing });
      const s = sent.map(x => (x.type === 'keys' ? "'" + x.data + "'" : [].concat(x.data).join(' '))).join(); reset(); return s; };
    const b = f.value;
    check('a letter', now(b + 'h') === "'h'"); check('a swiped word', now(b + 'hello wrld') === "'ello wrld'");
    check('autocorrect', now(b + 'hello world') === "BSpace BSpace BSpace,'orld'");
    f.dispatch('compositionstart');
    check('a Korean letter that grows', now(b + 'hello worldㅎ', 1) + now(b + 'hello world하', 1) + now(b + 'hello world한', 1) === "'ㅎ'BSpace,'하'BSpace,'한'");
    f.dispatch('compositionend');
    check('an emoji is one', now(b + 'hello world👍🏽') === "BSpace,'👍🏽'" && now(b + 'hello world') === 'BSpace');
    check('Enter is a new line', now(b + 'hello world\\n') === 'C-j'); check('and the field starts again', f.value === b);
    check('Backspace in an empty field', now(b.slice(1)) === 'BSpace');
    f.dispatch('keydown', { key: 'ArrowLeft', preventDefault() {}, stopPropagation() {} }); check('arrows', sent[0].data === 'Left'); reset();
    el('direct-send').click(); check('the button is Enter', sent[0].data === 'Enter'); reset();
    T.status(ses({ agent: 'shell', command: 'shell' })); check('a shell: Enter runs it', now(f.value + '\\n') === 'Enter');
    sandbox.setDirect(false); check('off', sent[0].type === 'cursor' && sent[0].on === false && !sandbox.directOn());
    """)


def test_teardown_leaves_nothing_outstanding():
    _run_js("""
    connect();
    T.wsKey('Enter');
    check('a key is tracked', T.uplinkPending() === 1);
    T.closeTerminal();
    check('teardown leaves nothing outstanding', T.uplinkPending() === -1);
    """)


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
        for name in ("list.js", "utils.js", "livewatch.js", "highlight.js", "reader.js", "sysmon.js", "tiled.js", "orch.js", "live.js")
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
      else { this.children.push(c); this.childNodes.push(c); }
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
    get nextElementSibling() { const c = this.parentNode ? this.parentNode.children : []; return c[c.indexOf(this) + 1] || null; },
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
  el.contains = (n) => { for (let x = n; x; x = x.parentNode) if (x === el) return true; return false; };
  return el;
}

const els = {};
const store = {}, session = {};
let touch = true;            // what (pointer: coarse) answers
const winHandlers = {};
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
  drop(code, reason) { this.readyState = 3; if (this.onclose) this.onclose({ code, reason: reason || '' }); }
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
  decodeURIComponent, TextDecoder, WebSocket: FakeSocket, Notification: FakeNotification,
  requestAnimationFrame: (fn) => { setTimeout(fn, 0); return 1; },
  cancelAnimationFrame: () => {},
  ResizeObserver: class { observe() {} unobserve() {} disconnect() {} },
  fetch: () => new Promise(() => {}),
  localStorage: {
    getItem: (k) => (k in store ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: (k) => { delete store[k]; },
  },
  sessionStorage: {
    getItem: (k) => (k in session ? session[k] : null),
    setItem: (k, v) => { session[k] = String(v); },
  },
  history: {
    state: null, length: 1,
    pushState(st, t, url) { this.length++; this.replaceState(st, t, url); },
    replaceState(st, t, url) { this.state = st; sandbox.location.hash = url.includes('#') ? url.slice(url.indexOf('#')) : ''; },
  },
  navigator: { vibrate: () => {}, userAgent: 'node', maxTouchPoints: 0 },
  location: { protocol: 'https:', host: 'example.invalid', href: 'https://example.invalid/',
              hash: '', pathname: '/', search: '' },
  matchMedia: (q) => ({ matches: q.includes('coarse') ? touch : q.includes('fine') ? !touch : q.includes('max-width'), addEventListener() {}, addListener() {} }),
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
  addEventListener: (ev, fn) => { (winHandlers[ev] = winHandlers[ev] || []).push(fn); },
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
    setTerminalMode, setLiveFilter, setLiveSearch, setLiveGroup,
    renderLiveSessions, toggleBrowserNotifications,
    setLastSessions: (s) => { _lastStatusSessions = s; },
    box: () => updateBox(),
  };
`, sandbox);
const S = sandbox.__s;
const listSocket = FakeSocket.all.shift();       // the session list has the first; the rest are the sessions'
const el = (id) => sandbox.document.getElementById(id);
const dispatchKey = (key) => (docHandlers.keydown || []).forEach(fn => fn({ key, target: sandbox.document.activeElement || sandbox.document.body, preventDefault() {}, stopPropagation() {} }));
const popstate = (st, hash) => { sandbox.history.state = st; sandbox.location.hash = hash; winHandlers.popstate.forEach(f => f({ state: st })); };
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
    """agy sessions show host/model/ctx/subagents chips and open in Chat."""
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

    S.openTerminal('e3n-agy');
    check('agy opens in Chat', S.getLiveMode() === 'reader');
    check('over /ws/view', FakeSocket.last.url.includes('/ws/view/e3n-agy'));
    S.closeTerminal();
    """)
    assert out["total"] == 8


def test_the_list_comes_by_its_socket_and_the_page_counts_the_ages():
    """/ws/sessions (lib/livelist.py): the page has the list of the server after each frame, on the
    server's clock, asks /api/status only while the socket does not bring it, and is quiet when hidden."""
    out = _run_full_js("""
    const list = () => Object.fromEntries(vm.runInContext('_lastStatusSessions', sandbox).map(s => [s.session, s]));
    const badge = () => (el('live-sessions').innerHTML.match(/>(?:done|working|waiting)[^<]*</g) || []).join('');
    const asked = [], real = Date.now;
    sandbox.fetch = (u) => { asked.push(u); return new Promise(() => {}); };
    check('its own socket', listSocket.url === 'wss://example.invalid/ws/sessions');
    const T = 5000000;                                 // the server's clock is far from this one
    const card = (n, o) => Object.assign({ session: n, target: n, command: 'claude', state: 'done', since: T - 7300, preview: 'p' }, o);
    listSocket.deliver({ now: T, all: { a: card('a'), b: card('b', { state: 'working', since: T - 30, agents: 2 }) }, top: { accounts: true, account_usage: [] } });
    check('the whole list, with its ages', Object.keys(list()).join() === 'a,b' && badge() === '>working 30s<>done 2h<');
    const before = list().b;
    listSocket.deliver({ now: T, set: { b: { state: 'waiting', since: T }, c: card('c') }, un: { b: ['agents'] }, gone: ['a'] });
    const now = list();
    check('only what changed', Object.keys(now).join() === 'b,c' && now.b.state === 'waiting' && now.b.preview === 'p' && !('agents' in now.b));
    check('a changed card is a new object', now.b !== before && before.state === 'working');
    Date.now = () => real() + 65000;
    check('an age is counted here', sandbox.stateWithAge(now.b) === 'waiting 1m');
    Date.now = real;
    sent.length = 0; asked.length = 0;
    sandbox.fetchStatus();
    check('after an action: the server looks, nobody polls', sent.length === 1 && sent[0].type === 'look' && !asked.length);
    listSocket.drop(1006);
    sandbox.fetchStatus();
    check('without the socket: /api/status', asked.join() === '/api/status' && Object.keys(list()).length === 2);
    await new Promise(r => setTimeout(r, 700));
    const again = FakeSocket.last;
    check('it connects again', again !== listSocket && again.url === listSocket.url);
    again.deliver({ now: T, set: { z: card('z') } });
    check('no change without the whole list', !list().z);
    again.deliver({ now: T, all: { z: card('z') }, top: {} });
    check('and has the list as it is now', Object.keys(list()).join() === 'z');
    const off = (id, why) => ({ id, usable: false, why });
    again.deliver({ now: T, top: { account_usage: [off('a1', 'x'), off('a2', 'y')] } });
    again.deliver({ now: T, use: { 1: off('a2', 'logged out') } });
    check('one new row of the usage', /a1.*x.*a2.*logged out/.test(el('account-usage').innerHTML) && !/y</.test(el('account-usage').innerHTML));
    sandbox.document.hidden = true; docHandlers.visibilitychange.forEach(f => f());
    check('hidden: no socket', again.readyState === 3);
    sandbox.document.hidden = false; docHandlers.visibilitychange.forEach(f => f());
    check('seen again: at once', FakeSocket.last !== again && FakeSocket.last.url === again.url);
    """)
    assert out["total"] == 13


def test_a_new_version_is_loaded_when_nothing_of_yours_is_in_the_page():
    """The first frame of the list socket names the version of the page (live.js, heardBuild)."""
    out = _run_full_js("""
    let loads = 0, nav = 'navigate', active = false, open = null, field = null;
    const button = () => el('new-version').classList.contains('show');
    const run = (code) => vm.runInContext(code, sandbox);
    sandbox.BUILD = 'one';
    sandbox.location.reload = () => { loads++; };
    sandbox.performance = { getEntriesByType: () => [{ type: nav }] };
    sandbox.navigator.userActivation = { get isActive() { return active; } };
    sandbox.document.querySelector = (s) => s === 'dialog[open]' ? open : null;
    sandbox.document.querySelectorAll = (s) => s === 'input, textarea' && field ? [field] : [];
    const hear = (b) => { loads = 0; listSocket.deliver({ build: b }); return [loads, button()].join(); };
    check('the same version: nothing', hear('one') === '0,false');
    check('a new one: it is loaded', hear('two') === '1,false');
    active = true;
    check('not while you touch the page', hear('two') === '0,true');
    active = false; open = {};
    check('not with a dialog', hear('two') === '0,true');
    open = null; field = { value: 'x', defaultValue: '', offsetParent: {} };
    check('not with text in a field', hear('two') === '0,true');
    field.offsetParent = null;
    check('a field that nobody sees does not count', hear('two') === '1,false');
    field = null;
    run("_setDraft('b', 'half a thought')");
    check('not with a draft', hear('two') === '0,true');
    run("_setDraft('b', ''); _box('b').stash = 'aside'");
    check('not with a text put aside', hear('two') === '0,true');
    sandbox.loadNewPage();
    check('the button loads it, the text becomes the draft', loads === 1 && run("_box('b').draft") === 'aside');
    run("_setDraft('b', ''); _box('b').stash = ''; leaving.add(1)");
    check('not while a message is on its way', hear('two') === '0,true');
    sandbox.loadNewPage();
    check('and the button waits for it too', loads === 0);
    run('leaving.clear()');
    await new Promise(r => setTimeout(r, 150));
    check('then it goes on', loads === 1);
    loads = 0; active = true;
    run("liveName = 'b'");
    check('not with an open session', hear('two') === '0,true');
    sandbox.closeTerminal();
    check('at once when you close it', loads === 1);
    check('the server went back: the button goes', hear('one') === '0,false');
    active = false; nav = 'reload'; run('heardBefore = false');
    check('a reload that did not help is not done again', hear('two') === '0,true' && hear('two') === '0,true');
    sandbox.FOREIGN = {};
    check('no button on a device that is not yours', hear('two') === '0,false');
    """)
    assert out["total"] == 17


def test_a_card_that_does_not_change_stays_in_the_page():
    """_place (live.js) gives the list its new cards: the same order as a new drawing, and each card
    whose HTML is the same is the node that it was (the focus, a tap that is under way)."""
    out = _run_full_js(r"""
    class Node {
      constructor(html) { this.html = html; this.up = null; }
      get nextElementSibling() { const c = this.up.children; return c[c.indexOf(this) + 1] || null; }
      remove() { this.up.children.splice(this.up.children.indexOf(this), 1); this.up = null; }
    }
    const nodes = (h) => (h.match(/<[^>]*>/g) || []).map(x => new Node(x));
    let made = 0;
    const box = {
      children: [],
      set innerHTML(h) { this.children = nodes(h); this.children.forEach(n => { n.up = this; }); },
      get lastElementChild() { return this.children[this.children.length - 1] || null; },
      insertBefore(n, ref) { if (n.up) n.remove(); this.children.splice(ref ? this.children.indexOf(ref) : this.children.length, 0, n); n.up = this; },
      appendChild(n) { this.insertBefore(n, null); },
    };
    const create = sandbox.document.createElement;
    sandbox.document.createElement = (t) => t !== 'template' ? create(t)
      : { content: {}, set innerHTML(h) { made++; this.content.firstElementChild = nodes(h)[0]; } };
    let seed = 7;
    const rnd = (n) => (seed = (seed * 48271) % 2147483647) % n;
    let right = true, kept = true, least = true;
    for (let i = 0; i < 400; i++) {
      const want = Array.from({ length: rnd(9) + 1 }, () => ' <' + rnd(12) + '> ');
      const had = new Map(box.children.map(n => [n.html, n])), were = box.children.map(n => n.html);
      made = 0;
      sandbox._place(box, want);
      const have = box.children.map(n => n.html);
      right = right && have.join() === want.map(h => h.trim()).join();
      kept = kept && [...had].every(([h, n]) => !have.includes(h) || box.children.includes(n) || were.filter(x => x === h).length > 1);
      const spare = were.slice(), news = have.filter(h => { const k = spare.indexOf(h); if (k >= 0) spare.splice(k, 1); return k < 0; });
      least = least && (i === 0 || made === news.length);
    }
    check('the cards in their order', right);
    check('what stays is the same node', kept);
    check('only what is new is made', least);
    """)
    assert out["total"] == 3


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

    dispatchKey('Escape');
    check('Escape never closes a session', el('terminal-overlay').classList.contains('open'));

    // In Terminal it belongs to the program; xterm sends its own, so there it is not sent twice.
    S.setTerminalMode('terminal'); FakeSocket.last.onopen(); sent.length = 0;
    dispatchKey('Escape');
    check('Terminal: to the program', sent.length === 1 && sent[0].data === 'Escape' && el('terminal-overlay').classList.contains('open'));
    const xtermInput = sandbox.document.createElement('textarea');
    xtermInput.classList.add('xterm-helper-textarea'); xtermInput._inXterm = true;
    sandbox.document.activeElement = xtermInput;
    dispatchKey('Escape');
    check('not twice from xterm', sent.length === 1);
    S.closeTerminal();
    check('overlay-open cleared after all closed', !sandbox.document.body.classList.contains('overlay-open'));
    """)
    assert out["total"] == 9


def test_hover_motion_is_throttled():
    """?1003h hover spam (button 35) is thinned; clicks and the wheel pass."""
    out = _run_full_js("""
    const st = { lastHoverAt: 0 };
    const f = (d) => sandbox.ClankerUtils.filterPtyHover(d, st, 100);
    check('burst hover motion throttled', f('\\x1b[<35;10;20M') === '\\x1b[<35;10;20M' && f('\\x1b[<35;11;20M') === '');
    check('clicks and wheel pass', f('\\x1b[<0;10;20M') === '\\x1b[<0;10;20M' && f('\\x1b[<64;10;20M') === '\\x1b[<64;10;20M');
    """)
    assert out["total"] == 2


def test_the_columns_of_the_wall_fit_the_screen():
    out = _run_full_js("""
    const c = sandbox.ClankerTiles.columnsFor;
    check('6 on a laptop: 3 x 2', c(6, 1428, 840) === 3);
    check('4 on a laptop: 2 x 2', c(4, 1428, 840) === 2);
    check('2 side by side', c(2, 1428, 840) === 2);
    check('3 on a tall screen: one above the other', c(3, 800, 1200) === 1);
    """)
    assert out["total"] == 4


def test_reader_agy_prompt_and_pty_geometry_and_no_onload_notif_prompt():
    """Reader matches both ❯ and agy's > prompt; connectPty sends ?cols=&rows= and handles
    JSON ack/meta frames without writing them into xterm; scroll buttons don't focus xterm;
    page load never calls Notification.requestPermission()."""
    out = _run_full_js("""
    check('no Notification.requestPermission() on page load', notifPermCalls === 0);
    S.toggleBrowserNotifications();
    check('explicit user toggle requests permission', notifPermCalls === 1);

    // Chat's closed panel shows the agent's status rows, for Claude and for agy
    S.openTerminal('agy-test');
    const rowsOf = () => el('reader-status').children.map(n => n.innerHTML).join('|');
    const paint = () => new Promise(done => setTimeout(done, 5));
    sandbox.readerFrame('older line\\n> type a message\\n──────────\\nmodel: gemini · ctx 42%\\n'); await paint();
    check('the status rows of agy', rowsOf().includes('ctx 42%') && !rowsOf().includes('older line'));
    sandbox.readerFrame('old claude line\\n❯ hello\\n──────────\\nopus | ctx:55%\\n'); await paint();
    check('the status rows of claude', rowsOf().includes('ctx:55%') && !rowsOf().includes('old claude line'));
    S.closeTerminal();

    // connectPty passes ?cols=&rows=, drops JSON frames from xterm, and wsScrollKey never calls focus()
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
    check('JSON control frames never written to xterm', written.length === 0);

    const focusBefore = focused;
    S.wsScrollKey('PPage');
    S.viewScroll('up');
    check('scroll keys never call liveTerm.focus()', focused === focusBefore);
    """)
    assert out["total"] == 7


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
    """Pressing outside any floating window (New Session, Switch Account,
    Orchestration) dismisses it; clicking inside or dragging out from inside does NOT."""
    out = _run_full_js("""
    const innerChild = makeEl('inner-child');
    const cases = [
      ['newsess-overlay', () => el('newsess-overlay').classList.add('open')],
      ['acct-overlay', () => el('acct-overlay').classList.add('open')],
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
    assert out["total"] == 9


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
    check('Chat', S.getLiveMode() === 'reader');
    check('nothing to type into', el('terminal-overlay').classList.contains('no-input'));
    check('no socket', FakeSocket.last === null);
    check('the page says why', el('terminal-body').children.some(c => (c.textContent || '').includes('outside tmux')));
    S.setTerminalMode('terminal');
    check('Terminal is refused', S.getLiveMode() === 'reader' && FakeSocket.last === null);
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



def test_two_modes_and_every_session_opens_in_chat():
    """M3: Chat and Terminal. The Terminal of a touch device is the screen as text, whatever
    its width: a phone on its side is wide. Terminal holds for a session until it is closed."""
    _run_full_js("""
    const n = () => FakeSocket.all.length;
    
    sandbox.innerWidth = 844;
    S.setTerminalMode('terminal');
    check('no session: nothing', S.getLiveMode() === null);
    S.openTerminal('a');
    check('Chat', S.getLiveMode() === 'reader' && el('compose-bar').classList.contains('show'));
    check('the box names the Enter key', /Enter: new line/.test(el('compose-input').placeholder) && el('compose-input').enterKeyHint === 'enter');
    check('the keys are for touch', el('terminal-overlay').classList.contains('touch'));
    let k = n();
    const chat = el('terminal-body').children[0];
    S.setTerminalMode('terminal');
    check('Terminal on touch: text, by the same socket', S.getLiveMode() === 'view' && n() === k);
    check('the whole screen, not the few rows of Chat', sent[sent.length - 1].type === 'rows' && sent[sent.length - 1].n === 0);
    check('Chat is behind it', el('terminal-body').classList.contains('chat-behind'));
    check('with the box', el('compose-bar').classList.contains('show'));
    S.setTerminalMode('reader');
    check('and back', S.getLiveMode() === 'reader' && n() === k && el('terminal-body').children[0] === chat && !el('terminal-body').classList.contains('chat-behind'));
    S.setTerminalMode('terminal');
    S.openTerminal('b');
    check('the next card opens in Chat', S.getLiveMode() === 'reader');
    S.openTerminal('a');
    check('a is still in Terminal', S.getLiveMode() === 'view');
    S.closeTerminal(); S.openTerminal('a');
    check('until it is closed', S.getLiveMode() === 'reader');
    S.closeTerminal();

    touch = false; S.openTerminal('a');
    check('desktop: Enter sends', /Enter sends/.test(el('compose-input').placeholder) && !el('terminal-overlay').classList.contains('touch'));
    S.setTerminalMode('terminal');
    check('desktop: xterm, and no box', S.getLiveMode() === 'pty' && !el('compose-bar').classList.contains('show'));
    S.closeTerminal();
    check('no mode is stored', !Object.keys(store).some(x => /mode|compose$/.test(x)));
    """)


def test_the_address_names_the_session_and_back_closes_it():
    """F19: Back left the dashboard, a reload lost the session, and nothing could link to one."""
    _run_full_js("""
    const h = sandbox.history, loc = sandbox.location, len = h.length;
    S.openTerminal('a b');
    check('in the address', loc.hash === '#s=a%20b' && h.length === len + 1);
    popstate(null, '');
    check('Back closes it', S.getLiveName() === null && !el('terminal-overlay').classList.contains('open'));
    popstate({ s: 'a b' }, '#s=a%20b');
    check('Forward opens it', S.getLiveName() === 'a b');
    S.openTerminal('c');
    check('another card replaces it', loc.hash === '#s=c' && h.length === len + 1);
    S.closeTerminal();
    check('the X clears the address', loc.hash === '');
    S.openTerminal('d');
    check('and entries do not pile up', loc.hash === '#s=d' && h.length === len + 1);
    popstate(null, '');
    check('Back from there: the list', S.getLiveName() === null);
    """)


def test_chat_goes_to_sleep_behind_the_terminal_and_wakes_up():
    """The seam with reader.js: a Chat that can sleep is told when, and gets its name and a way
    to connect back. When it no longer has the session, it is built anew: never an empty page."""
    _run_full_js("""
    const calls = [], log = (n, r) => (...a) => { calls.push([n, ...a.map(x => typeof x === 'function' ? 'fn' : x)].join(' ')); const f = a.find(x => typeof x === 'function'); if (f) f(); return r; };
    let has = true;
    sandbox.buildReaderTerminal = log('build'); sandbox.readerSuspend = log('suspend'); sandbox.teardownReader = log('teardown');
    sandbox.readerResume = (...a) => log('resume', has)(...(has ? a : a.slice(0, 1)));
    const did = () => calls.splice(0).join(' | ');
    const n = () => FakeSocket.all.length;
    S.openTerminal('a');
    check('built, and it connects', did() === 'build a fn' && n() === 1);
    S.setTerminalMode('terminal'); S.setTerminalMode('reader');
    check('touch: asleep, awake, the same socket', did() === 'suspend | resume a fn' && n() === 1);
    S.closeTerminal(); did();

    touch = false; S.openTerminal('a'); did(); let k = n();
    S.setTerminalMode('terminal'); S.setTerminalMode('reader');
    check('desktop: awake over a new socket', did() === 'suspend | resume a fn' && n() === k + 1 && FakeSocket.last.url.includes('/ws/view/a'));
    has = false; S.setTerminalMode('terminal'); S.setTerminalMode('reader');
    check('forgotten: built anew', did() === 'suspend | resume a | build a fn' && n() === k + 2);

    const said = []; sandbox.readerSent = (...a) => said.push('sent ' + a.join()); sandbox.readerSendFailed = (...a) => said.push('failed ' + a.join());
    const ws = FakeSocket.last; el('compose-input').value = 'hi'; S.composeSend();
    ws.deliver({ type: 'ack', seq: sent[sent.length - 1].seq, ok: false, err: 'no' });
    check('Chat hears of a message and of its failure', said.join(' | ') === 'sent hi | failed hi');
    S.closeTerminal(); did();

    S.setLastSessions([{ session: 'old', command: 'claude', state: 'waiting', target: null, open_id: 'bg-1', open: 'read' }]);
    k = n(); S.openTerminal('bg-1');
    check('read only: no way to connect', did() === 'build bg-1 ' && n() === k);
    S.closeTerminal();
    """)

# ── A terminal's screen, line by line ──

def _screens():
    """Screens as a program writes them: it scrolls, a line changes, the prompt stays at the bottom, colours go on over lines."""
    rnd, out = random.Random(5), []
    foot = ["\x1b[38;5;246m" + "─" * 40, "❯ ", "─" * 40 + "\x1b[39m", "  \x1b[2mfor shortcuts\x1b[0m"]
    body = [f"\x1b[3{i % 7}mline {i}" for i in range(20)]
    for i in range(120):
        what = rnd.random()
        if what < .6:
            body = body[rnd.randint(1, 3):] + [rnd.choice(["", "  }", f"\x1b[1mnew {i}\x1b[22m <b>&", f"\x1b]8;;http://x/{i}\x1b\\link\x1b]8;;\x1b\\ \x1b[4mu"])]
        elif what < .8 and body:
            body[rnd.randrange(len(body))] = f"✻ {i}s"
        elif what < .9:
            body = body[:rnd.randint(0, 9)] + [f"old {i}"] + body
        else:
            body = [rnd.choice(["a", "", f"all {i}"]) for _ in range(rnd.randint(0, 25))]
        out.append("\n".join(body + (foot if i % 11 else [])))
    return out


def test_the_page_makes_each_screen_from_the_one_before_it():
    sys.path.insert(0, os.path.join(_WEB, ".."))
    import serve
    screens = _screens()
    frames = [{"data": screens[0]}] + [{"d": serve.screen_delta(a, b)} for a, b in zip(screens, screens[1:])]
    scroll = "\n".join(f"line {i}" for i in range(40))
    assert serve.screen_delta(scroll, scroll.split("\n", 1)[1] + "\nnew") == [[1, 39], "new"]
    out = _run_full_js("const screens = " + json.dumps(screens) + ", frames = " + json.dumps(frames) + """;
    const U = sandbox.ClankerUtils, box = sandbox.document.createElement('pre'), memo = {};
    let text, was = [], made = 0;
    const create = sandbox.document.createElement;
    sandbox.document.createElement = (t) => { made++; return create(t); };
    let same = 0, drawn = 0, lines = 0;
    screens.forEach((want, i) => {
      text = U.screenOf(text, frames[i]);
      if (text === want) same++;
      was = U.patchLines(box, was, U.renderAnsiToLineList(text, true, false, memo));
      const fresh = U.renderAnsiToLineList(want, true);
      lines += fresh.length;
      if (JSON.stringify(box.children.map(c => [c.className, c.innerHTML])) === JSON.stringify(fresh.map(l => [l.cls, l.inner]))) drawn++;
    });
    check('each text is the whole screen', same === screens.length);
    check('each picture is what a fresh page draws', drawn === screens.length);
    check('most lines keep their node: ' + made + ' of ' + lines, made < lines / 2);
    const list = (a) => a.map(t => ({ cls: 'tline', inner: t }));
    was = U.patchLines(box, was, list(['a', 'b', 'c', 'foot']));
    const [, b, c, foot] = box.children;
    was = U.patchLines(box, was, list(['b', 'c', 'd', 'foot']));
    check('one line up: three nodes stay', box.children[0] === b && box.children[1] === c && box.children[3] === foot && box.children.length === 4);
    was = U.patchLines(box, [], list(['b', 'c']));
    check('no keys: all is drawn again', box.children.length === 2 && box.children[0] !== b);
    """)
    assert out["total"] == 5


# ── The wall of tiles (tiled.js) ──

_WALL = r"""
// Tiles are built from innerHTML, which this fake DOM does not parse: a part exists when
// the code asks for it, and is the same one every time.
const lazy = (e) => {
  const parts = {};
  e.querySelector = (s) => parts[s] || (parts[s] = lazy(makeEl()));
  e.replaceWith = (n) => { const p = e.parentNode; p.insertBefore(n, e); p.removeChild(e); };
  e.contains = () => false;
  return e;
};
sandbox.document.createElement = (t) => lazy(makeEl('', t));
sandbox.matchMedia = () => ({ matches: false, addEventListener() {}, addListener() {} });   // a desktop
sandbox.location.hash = '#tiles';
sandbox.history = { state: null, pushState() {}, replaceState() {}, back() {} };
const row = (session, state, more) => Object.assign({ session, state, target: session + ':0.0', substate: '', command: 'claude' }, more);
const wall = () => el('tiled-grid').children.map(t => t.dataset.session).join(' ');
"""


def test_the_wall_shows_who_needs_you_and_never_moves_what_you_use():
    """1200 x 400 has room for two tiles."""
    out = _run_full_js("""
    const T = sandbox.tiledStatus;
    store.clanker_tiles_pinned = '[]';
    sandbox.openTiledView();
    T([row('idle1', 'done'), row('busy', 'working'), row('ask', 'waiting', { substate: 'decision' })]);
    check('needs you first, then working', wall() === 'ask busy');
    T([row('idle1', 'waiting'), row('busy', 'working'), row('ask', 'waiting')]);
    check('one that starts to need you takes the least important place', wall() === 'ask idle1');
    sandbox.ClankerUtils.draft('idle1', 'half a sentence');
    T([row('idle1', 'done'), row('busy', 'waiting'), row('ask', 'waiting')]);
    check('a tile with your text in it stays', wall() === 'ask idle1');
    check('it is said who has a tile', sandbox.ClankerTiles.has('ask') && !sandbox.ClankerTiles.has('busy'));
    sandbox.ClankerUtils.draft('idle1', '');
    T([row('idle1', 'done'), row('busy', 'waiting'), row('ask', 'waiting')]);
    check('and goes when the text is gone', wall() === 'ask busy');
    sandbox.closeTiledView();
    check('no connection is left', FakeSocket.all.length > 2 && FakeSocket.all.every(s => s.readyState === 3));
    """, _WALL)
    assert out["total"] == 6


def test_pinned_sessions_have_their_tiles_when_the_wall_opens():
    out = _run_full_js("""
    sandbox.openTiledView();
    sandbox.tiledStatus([row('a', 'waiting'), row('b', 'waiting'), row('mine', 'done')]);
    check('the pinned one is there', wall() === 'a mine');
    sandbox.closeTiledView();
    """, _WALL + "store.clanker_tiles_pinned = '[\"mine\"]';")
    assert out["total"] == 1


def test_a_message_from_a_tile_is_one_frame_with_one_verdict():
    out = _run_full_js("""
    const until = async (f) => { for (let i = 0; i < 2000 && !f(); i++) await new Promise(r => setTimeout(r, 5)); };
    sandbox.openTiledView();
    sandbox.tiledStatus([row('one', 'done'), row('two', 'done')]);
    const tile = el('tiled-grid').children[0], ws = FakeSocket.all.find(s => s.url.includes('/view/one?'));
    const box = () => tile.children[tile.children.length - 1];
    const press = (key, more) => box().querySelector('textarea').dispatch('keydown', Object.assign({ key, preventDefault() {}, stopPropagation() {} }, more));
    tile.dispatch('click', { target: { closest: () => null } });
    const ta = box().querySelector('textarea');
    check('the box says to whom', box().querySelector('.tile-to').innerHTML.includes('To <b>'));
    ta.value = 'hello';
    ta.dispatch('input');
    press('Enter', { shiftKey: true });
    check('Shift+Enter sends nothing', sent.length === 0);
    press('Enter');
    await until(() => sent.length);
    check('one frame', sent.length === 1 && sent[0].type === 'message' && sent[0].data === 'hello' && ta.value === 'hello');
    ws.deliver({ type: 'ack', seq: sent[0].seq, ok: true });
    await until(() => ta.value === '' && !ta.readOnly);
    check('then the box is empty', ta.value === '' && sandbox.ClankerUtils.draft('one') === '');
    ta.value = 'lost'; ta.dispatch('input'); press('Enter'); await until(() => sent.length > 1);
    ws.deliver({ type: 'ack', seq: sent[1].seq, ok: false, err: 'no such pane' });
    await until(() => !ta.readOnly);
    check('refused: the text stays', sent.length === 2 && ta.value === 'lost' && sandbox.ClankerUtils.draft('one') === 'lost');
    sandbox.closeTiledView();
    """, _WALL)
    assert out["total"] == 5


def test_a_tile_holds_a_message_back_while_agy_asks():
    _run_full_js("""
    const until = async (f) => { for (let i = 0; i < 2000 && !f(); i++) await new Promise(r => setTimeout(r, 5)); };
    const q = (state, substate) => { const l = [row('one', state, { substate, agent: 'agy', command: 'agy' })]; S.setLastSessions(l); sandbox.tiledStatus(l); };
    sandbox.openTiledView(); q('waiting', 'decision');
    const tile = el('tiled-grid').children[0];
    tile.dispatch('click', { target: { closest: () => null } });
    const box = tile.children[tile.children.length - 1], ta = box.querySelector('textarea'), note = tile.querySelector('.tile-note');
    const send = () => box.querySelector('.tile-send').dispatch('click');
    ta.value = 'no, wait'; ta.dispatch('input'); send();
    check('held back, said, and the text stays', sent.length === 0 && ta.value === 'no, wait' && note.textContent.startsWith('one asks something'));
    const b = note.children[note.children.length - 1];
    check('the way out', b.textContent === 'Type anyway');
    b.dispatch('click'); await until(() => sent.length);
    check('one message', sent.length === 1 && sent[0].type === 'message' && sent[0].data === 'no, wait');
    FakeSocket.last.deliver({ type: 'ack', seq: sent[0].seq, ok: true }); await until(() => !ta.readOnly);
    ta.value = 'next'; ta.dispatch('input'); send();
    check('held back again', sent.length === 1 && note.classList.contains('show'));
    q('done', '');
    check('answered: the line goes', !note.classList.contains('show'));
    send(); await until(() => sent.length > 1);
    check('and it is sent', sent[1].data === 'next');
    sandbox.closeTiledView();
    """, _WALL)


def test_one_notification_for_each_time_a_session_starts_to_need_you():
    out = _run_full_js("""
    const N = sandbox.updateNotifications, ask = (n, why) => row(n, 'waiting', { substate: why || '' });
    N([ask('a')]); N([ask('a')]);
    check('once', notes.length === 1 && notes[0] === 'a');
    N([ask('a'), ask('b')]);
    check('the second session alone', notes.length === 2 && notes[1] === 'b');
    N([ask('a', 'decision'), ask('b')]);
    check('a new reason is new', notes.length === 3 && notes[2] === 'a');
    N([row('a', 'working'), ask('b')]); N([ask('a', 'decision'), ask('b')]);
    check('and so is the next question', notes.length === 4);
    check('kept over a reload', JSON.parse(store.clanker_notified).b === 'waiting');
    let focused = 0;
    sandbox.focus = () => { focused++; };
    lastNotif.onclick();
    check('clicking fallback tab notification focuses and opens waiting session', focused === 1 && S.getLiveName() === 'a');
    S.closeTerminal();
    """, _WALL + """
    const notes = [];
    let lastNotif = null;
    sandbox.Notification = function (t, o) { notes.push(o.body); lastNotif = this; };
    sandbox.Notification.permission = 'granted';
    store.clanker_browser_notifs = '1';
    """)
    assert out["total"] == 6


def test_webpush_subscription_deduplicates_tab_notifs_and_opens_session_from_sw():
    out = _run_full_js("""
    const N = sandbox.updateNotifications, ask = (n, why) => row(n, 'waiting', { substate: why || '' });
    S.toggleBrowserNotifications();
    await new Promise(r => setTimeout(r, 20));
    check('registered /sw.js', swRegistered === '/sw.js');
    check('subscribed with decoded 65-byte VAPID key',
          subOpts && subOpts.userVisibleOnly === true && subOpts.applicationServerKey.length === 65 && subOpts.applicationServerKey[0] === 4);
    check('posted subscription to /api/webpush/subscribe',
          postedSub && postedSub.endpoint === 'https://push.example.invalid/sub/1' && postedSub.keys.auth === 'auth123' && postedSub.keys.p256dh === 'p256dh456');

    // When Web Push is active, in-tab new Notification() is suppressed to prevent desktop double-pings
    N([ask('e3n-agy', 'question')]);
    check('no duplicate in-tab notification while Web Push active', notes.length === 0);

    // Service Worker postMessage opens the tapped session in-place with zero reload
    swHandlers.message.forEach(fn => fn({ data: { type: 'clanker-open-session', url: '/#s=e3n-agy' } }));
    check('SW clanker-open-session opens session in-place', S.getLiveName() === 'e3n-agy');
    S.closeTerminal();
    """, _WALL + """
    const notes = [], swHandlers = {};
    let swRegistered = null, subOpts = null, postedSub = null;
    sandbox.Notification = function (t, o) { notes.push(o.body); };
    sandbox.Notification.permission = 'default';
    sandbox.Notification.requestPermission = () => {
      sandbox.Notification.permission = 'granted';
      return Promise.resolve('granted');
    };
    sandbox.PushManager = function () {};
    const fakeReg = {
      pushManager: {
        getSubscription: () => Promise.resolve(null),
        subscribe: (opts) => {
          subOpts = opts;
          return Promise.resolve({
            toJSON: () => ({
              endpoint: 'https://push.example.invalid/sub/1',
              keys: { auth: 'auth123', p256dh: 'p256dh456' },
            }),
          });
        },
      },
    };
    sandbox.navigator.serviceWorker = {
      register: (url) => { swRegistered = url; return Promise.resolve(fakeReg); },
      getRegistration: () => Promise.resolve(fakeReg),
      ready: Promise.resolve(fakeReg),
      addEventListener: (ev, fn) => { (swHandlers[ev] = swHandlers[ev] || []).push(fn); },
    };
    sandbox.fetch = (url, opts) => {
      if (url === '/api/webpush/config') {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({
            enabled: true,
            public_key: Buffer.concat([Buffer.from([4]), Buffer.alloc(64, 7)]).toString('base64url'),
            topics: ['sess-t', 'ops-t'],
          }),
        });
      }
      if (url === '/api/webpush/subscribe') {
        postedSub = JSON.parse(opts.body);
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ ok: true, topics: ['sess-t', 'ops-t'] }),
        });
      }
      return new Promise(() => {});
    };
    """)
    assert out["total"] == 5


def test_a_card_opens_from_the_keyboard_and_a_shell_can_be_ended_on_it():
    out = _run_full_js("""
    S.renderLiveSessions([row('sess', 'done'), row('sh', 'idle', { command: 'shell', agent: 'shell' })]);
    const html = el('live-sessions').innerHTML;
    check('the name is a button', (html.match(/<button type="button" class="session-open">/g) || []).length === 2);
    check('only the shell has End', (html.match(/class="session-end"/g) || []).length === 1 && html.includes("endShell('sh'"));
    check('a shell is no Claude session', el('live-sessions').innerHTML.includes('>shell</span>'));
    """, _WALL)
    assert out["total"] == 3


# ── What you wrote is bold blue ──

def test_what_you_wrote_in_claude_code_is_blue_and_nothing_else_is():
    with open(os.path.join(os.path.dirname(__file__), "fixtures", "rich", "cc-110.ansi"), encoding="utf-8") as f:
        screen = f.read()
    text = screen + "\n".join([
        "", "\x1b[38;5;248m\x1b[48;5;236m❯\x1b[39m \x1b[38;5;231mone é ❯ line\x1b[39m", "  \x1b[38;5;231mand the next\x1b[39m",
        "\x1b[38;5;231m\x1b[49m● \x1b[39man answer \x1b[1;2;38;5;231mbold \x1b[48;5;236mmine\x1b[49m and dim\x1b[22m plain\x1b[0m",
        "  \x1b[38;5;114m\x1b[48;5;22m 6 +\x1b[38;5;231madded\x1b[39m\x1b[49m \x1b[48;2;1;2;3mx\x1b[m \x1b[1m\x1b[34m> agy\x1b[0m"])
    _run_full_js("const text = " + json.dumps(text) + r""";
    const U = sandbox.ClankerUtils, blue = (s) => s.fg === 'var(--ansi-4)' && s.bold;
    const mine = (t) => U.parseAnsiToSegments(t).filter(blue).map(s => s.text);
    check('only your messages: ' + mine(text), JSON.stringify(mine(text)) === JSON.stringify(['show the sample', 'one é ❯ line', 'and the next', 'mine', '> agy']));
    const cells = (t) => JSON.stringify(U.parseAnsiToSegments(t).flatMap(s => [...s.text].map(c => [c, s.fg, s.bg, s.bold, s.dim, s.italic, s.underline])));
    const want = cells(text), all = Buffer.from(text);
    let same = 0;
    for (let i = 0; i <= all.length; i++) {                      // the stream can be cut at each byte
      const to = U.mineInBlue();
      if (cells(to(all.subarray(0, i)) + to(all.subarray(i))) === want) same++;
    }
    check('xterm gets the same colours, wherever a frame ends: ' + same + ' of ' + (all.length + 1), same === all.length + 1);
    const to = U.mineInBlue(), other = '\x1b[?25l\x1b[>4;1m\x1b[31mred\x1b[m \x1b]8;;u\x07l\x1b]8;;\x07 é\x1b[3;1H';
    check('a stream without your messages stays as it is', to(Buffer.from(other)) === other);
    """)


def test_ntfy_setup_tab_deep_linking_platform_pills_copy_and_test_pings():
    out = _run_full_js("""
    // Switch to ntfy Setup tab: updates hash, hides live/analytics, fetches /api/ntfy/setup
    sandbox.setViewTab('ntfy');
    await new Promise(r => setTimeout(r, 20));
    check('hash updated to #ntfy', sandbox.location.hash === '#ntfy');
    check('live-slot and analytics hidden in ntfy view',
          el('live-slot').style.display === 'none' && el('analytics-section').style.display === 'none' && el('ntfy-section').style.display === '');
    check('fetched /api/ntfy/setup once', setupCalls === 1);

    const html = el('ntfy-section').innerHTML;
    check('all 3 setup sections rendered',
          html.includes('id="ntfy-sec-status"') && html.includes('id="ntfy-sec-devices"') && html.includes('id="ntfy-sec-runbook"'));
    check('status chips reflect live payload',
          html.includes('>Healthy<') && html.includes('>Configured<') && html.includes('>Active<') && html.includes('>Ready<') && html.includes('>2 due<'));
    check('interpolated server and topics in onboarding & runbook',
          html.includes('https://ntfy.example.test') && html.includes('fleet-sessions') && html.includes('fleet-ops') && html.includes('clanker doctor --compat'));
    check('1-tap ntfy:// deep links & missing ops subscriber warning banner rendered',
          html.includes('href="ntfy://ntfy.example.test/fleet-sessions"')
          && html.includes('href="ntfy://ntfy.example.test/fleet-ops"')
          && html.includes('id="ntfy-sub-warn"')
          && html.includes('Use another server'));

    // Switching to All shows live + analytics + ntfy together and clears #ntfy hash
    sandbox.setViewTab('all');
    check('All view shows live, analytics, and ntfy sections together',
          el('live-slot').style.display === '' && el('analytics-section').style.display === '' && el('ntfy-section').style.display === '' && sandbox.location.hash === '');

    // Deep-link hashchange #ntfy switches back to ntfy view
    sandbox.location.hash = '#ntfy';
    (winHandlers.hashchange || []).forEach(fn => fn());
    check('#ntfy hashchange activates ntfy tab', el('live-slot').style.display === 'none' && el('ntfy-section').style.display === '');

    // Interactive platform pills (Android / iOS / Desktop)
    const platBtns = ['android', 'ios', 'desktop'].map(id => {
      const b = makeEl('pb-' + id); b.dataset = { ntfyPlat: id }; return b;
    });
    const platPanels = ['android', 'ios', 'desktop'].map(id => {
      const p = makeEl('pp-' + id); p.dataset = { ntfyPlatPanel: id }; return p;
    });
    const origQsa = sandbox.document.querySelectorAll;
    sandbox.document.querySelectorAll = (sel) => {
      if (sel === '.ntfy-plat-btn[data-ntfy-plat]') return platBtns;
      if (sel === '.ntfy-plat-panel[data-ntfy-plat-panel]') return platPanels;
      return origQsa(sel);
    };
    sandbox.setNtfyPlatform('ios');
    check('iOS platform pill & panel active', platBtns[1].classList.contains('active') && platPanels[1].classList.contains('active') && !platPanels[0].classList.contains('active'));
    sandbox.setNtfyPlatform('desktop');
    check('Desktop platform pill & panel active', platBtns[2].classList.contains('active') && platPanels[2].classList.contains('active') && !platPanels[1].classList.contains('active'));

    // 1-click Copy button writes exact topic & shows Copied feedback
    const copyBtn = makeEl('copy-sess');
    await sandbox.copyNtfyText('sessions_topic', copyBtn);
    check('copied sessions_topic to clipboard with Copied feedback',
          copiedText === 'fleet-sessions' && copyBtn.textContent.includes('Copied') && copyBtn.classList.contains('copied'));

    // Test Sessions Ping (green) vs Test Ops Ping (amber warning when unsubscribed!)
    await sandbox.sendNtfyTest('sessions');
    check('Test Sessions Ping POSTs kind=sessions and shows green toast',
          testPosts.length === 1 && testPosts[0].kind === 'sessions'
          && el('ntfy-toast').classList.contains('show')
          && el('ntfy-toast').classList.contains('good')
          && el('ntfy-toast').textContent.includes('fleet-sessions'));
    await sandbox.sendNtfyTest('ops');
    check('Test Ops Ping surfaces warn toast when ops has 0 subscribers',
          testPosts.length === 2 && testPosts[1].kind === 'ops'
          && el('ntfy-toast').classList.contains('warn')
          && el('ntfy-toast').textContent.includes('fleet-ops')
          && el('ntfy-toast').textContent.includes('Only 1 of 2'));
    """, """
    let setupCalls = 0, copiedText = '';
    const testPosts = [];
    sandbox.navigator.clipboard = {
      writeText: (txt) => { copiedText = txt; return Promise.resolve(); },
    };
    sandbox.fetch = (url, opts) => {
      if (url === '/api/ntfy/setup') {
        setupCalls++;
        return Promise.resolve({
          ok: true, status: 200,
          json: () => Promise.resolve({
            configured: true,
            server_internal: 'http://127.0.0.1:2586',
            server_public: 'https://ntfy.example.test',
            base_url: 'https://dash.example.test',
            sessions_topic: 'fleet-sessions',
            ops_topic: 'fleet-ops',
            ops_split: true,
            token_configured: true,
            mute_cc: 'fanned out',
            mute_agy: 'fanned out',
            ntfy_healthy: true,
            webpush_enabled: true,
            webpush_topics: ['fleet-sessions', 'fleet-ops'],
            stream_subscribers: 1,
            webpush_subscribers: 0,
            subscriber_warning: "Only 1 of 2 topic streams connected — 'fleet-ops' has no active subscriber yet.",
            ledger: { due_count: 2, last_sent_at: Math.floor(Date.now() / 1000) - 30 },
          }),
        });
      }
      if (url === '/api/ntfy/test') {
        const body = JSON.parse((opts && opts.body) || '{}');
        testPosts.push(body);
        const topic = body.kind === 'ops' ? 'fleet-ops' : 'fleet-sessions';
        const warning = body.kind === 'ops' ? "Only 1 of 2 topic streams connected — 'fleet-ops' has no active subscriber yet." : null;
        return Promise.resolve({
          ok: true, status: 200,
          json: () => Promise.resolve({ ok: true, topic, kind: body.kind, error: null, warning, stream_subscribers: 1 }),
        });
      }
      return new Promise(() => {});
    };
    """)
    assert out["total"] == 14
