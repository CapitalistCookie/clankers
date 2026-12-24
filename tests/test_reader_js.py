"""Chat (lib/web/reader.js) on the fake page of test_live_js.py: what it does with the server's answers.
What needs a real layout (following, the keyboard, the visible rows) is walked in a real browser."""
import shutil

import pytest

from test_live_js import _run_full_js

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

_CHAT = r"""
    const asked = [];                       // each request, with the function that answers it
    sandbox.marked = { parse: (t) => t }; sandbox.DOMPurify = { sanitize: (t) => t };
    sandbox.fetch = (url) => new Promise(done => url.includes('/api/reader/') && asked.push({ url, answer: (d) => done({ ok: true, status: 200, json: async () => d }) }));
    const settle = async () => { for (let i = 0; i < 20; i++) await new Promise(d => setTimeout(d, 1)); };
    const news = async () => {              // the next request of the open chat
      const t0 = Date.now();
      while (!asked.length && Date.now() - t0 < 6000) await new Promise(d => setTimeout(d, 5));
      return asked.shift();
    };
    const page = async (d) => { const q = await news(); q.answer(Object.assign({ units: [], agent: 'cc', src: 's1', start: 1, offset: 100, status: 'idle' }, d)); await settle(); return q.url; };
    const feed = () => el('reader-feed');
    const live = () => el('reader-live');
    const text = (n) => [n.textContent, ...n.children.map(text)].filter(Boolean).join(' ');
    const say = (t, at) => ({ role: 'user', text: t, tools: [], at });
"""


def test_the_panel_opens_on_the_sessions_own_state_and_sends_keys():
    _run_full_js(_CHAT + r"""
    S.setLastSessions([{ session: 'a', state: 'working', substate: '' }]);
    S.openTerminal('a');
    await page({ reset: true, units: [say('hi', 0)] });
    check('closed at rest', !live().classList.contains('open') && !sandbox.readerAsks());
    const url = await page({ status: 'waiting' });
    check('it asks for news of this transcript', url.includes('offset=100') && url.includes('src=s1') && url.includes('wait='));
    check('open when the session asks', live().classList.contains('open') && sandbox.readerAsks());
    check('it asks for the whole screen', sent.some(m => m.type === 'rows' && m.n === 0));
    const rule = '─'.repeat(30);
    sandbox.readerFrame(['old', rule, 'Question', rule, '? Red ' + String.fromCharCode(27) + ']8;;https://x.test/' + String.fromCharCode(27, 92) + 'docs' + String.fromCharCode(27) + ']8;;' + String.fromCharCode(27, 92), '> 1. red', '  2. blue', '  3. Write-in', ' enter Select', ''].join(String.fromCharCode(10)));
    await settle();
    const rows = el('reader-status').children.map(n => n.innerHTML);
    check('every row of the question is there', rows.length === 9 && ['1. red', '2. blue', '3. Write-in'].every(t => rows.some(r => r.includes(t))));
    check('a terminal link is its text', rows[4].includes('docs') && !rows[4].includes('x.test'));
    sent.length = 0;
    const keys = live().children[2].children;
    keys[1].click(); keys[4].click(); keys[6].click();
    check('answer keys', JSON.stringify(sent.map(m => [m.type, m.data])) === '[["keys","2"],["key","Down"],["key","Escape"]]');
    await page({ status: 'busy' });
    check('closed when it is answered', !live().classList.contains('open'));
    check('then only the status rows', sent.some(m => m.type === 'rows' && m.n === 3));
    live().children[0].click();
    check('a tap opens it at any time', live().classList.contains('open'));
    await page({ status: 'waiting' }); await page({ status: 'busy' });
    check('what you opened stays open', live().classList.contains('open'));
    S.closeTerminal();
    """)


def test_agys_own_question_opens_the_panel_although_its_status_says_working():
    _run_full_js(_CHAT + r"""
    S.setLastSessions([{ session: 'g', agent: 'agy', state: 'working', substate: '' }]);
    S.openTerminal('g');
    const ask = { role: 'assistant', text: '', at: 10, tools: [{ name: 'ask_question', detail: '', ask: [{ q: 'Red or blue?', options: [{ label: 'red' }, { label: 'blue' }] }] }] };
    await page({ agent: 'agy', status: 'quiet', reset: true, units: [say('ask me', 0), ask] });
    check('it asks', sandbox.readerAsks() && live().classList.contains('open'));
    check('the question and its options are in the conversation', ['Red or blue?', 'red', 'blue'].every(t => text(feed()).includes(t)));
    await page({ agent: 'agy', status: 'quiet', units: [{ role: 'result', bodies: [{ ok: true, text: 'A1: red' }], tools: [], at: 20 }] });
    check('answered', !sandbox.readerAsks() && !live().classList.contains('open'));
    S.closeTerminal();
    """)


def test_your_message_is_there_at_once_and_only_once():
    _run_full_js(_CHAT + r"""
    S.openTerminal('a');
    await page({ reset: true, units: [say('hi', 0)] });
    sandbox.readerSent('do  it');
    check('at once', text(feed()).includes('do  it sending'));
    await page({ units: [{ role: 'queued', text: 'do it', tools: [], at: 5 }] });
    check('the agent is busy: it waits', text(feed()).includes('waits until the agent reads it') && feed().children.length === 2);
    await page({ units: [{ role: 'assistant', text: 'working', tools: [], at: 6 }] });
    check('it stays below newer text', text(feed().children[2]).includes('do  it'));
    await page({ units: [say('do it', 7)] });
    check('then the real one, once', feed().children.length === 3 && feed().children.every(n => !n.classList.contains('r-pending')));
    sandbox.readerSent('green');
    await page({ units: [{ role: 'result', tools: [], at: 8, bodies: [{ ok: true, text: 'Your questions have been answered: "Red or blue?"="green".' }] }] });
    check('an answer typed into a question is not left waiting', feed().children.every(n => !n.classList.contains('r-pending')));
    sandbox.readerSent('Green,  please'); sandbox.readerSent('Blue');
    await page({ units: [{ role: 'result', tools: [], at: 9, bodies: [{ ok: true, text: 'Duration: 8m6s' + String.fromCharCode(10) + 'A1: Green, please' }] }] });
    check('agy: the answer goes, another message stays', feed().children.filter(n => n.classList.contains('r-pending')).length === 1);
    await page({ units: [say('Blue', 10)] });
    sandbox.readerSent('lost'); sandbox.readerSendFailed('lost');
    check('not delivered: it is gone', !text(feed()).includes('lost'));
    S.closeTerminal();
    """)


def test_the_page_is_never_wiped_by_an_error_and_starts_again_for_a_new_conversation():
    _run_full_js(_CHAT + r"""
    S.openTerminal('a');
    await page({ reset: true, units: [say('hi', 0)] });
    await page({ units: [], error: 'ended', offset: undefined, src: undefined, status: undefined });
    check('ended: said, and the text stays', text(feed()).includes('hi') && text(el('terminal-body')).includes('This session has ended.'));
    const url = await page({ reset: true, src: 's2', units: [say('new talk', 0)] });
    check('it asked from the place where it was', url.includes('offset=100') && url.includes('src=s1'));
    check('another transcript replaces it', text(feed()).includes('new talk') && !text(feed()).includes('hi ') && !text(el('terminal-body')).includes('has ended'));
    S.closeTerminal();
    """)


def test_without_a_conversation_the_screen_fills_the_chat_and_notes_are_folded():
    _run_full_js(_CHAT + r"""
    S.openTerminal('shell');
    await page({ error: 'no-transcript', offset: undefined, src: undefined, status: undefined });
    check('the screen, open', live().classList.contains('open') && el('terminal-body').children[0].classList.contains('no-talk'));
    await page({ reset: true, units: [
      { role: 'note', label: 'Background task: done', text: 'the long text', tools: [], at: 0 },
      { role: 'result', tools: [], at: 5, bodies: [{ ok: true, text: 'first line', cut: 9000 }] },
      { role: 'assistant', text: '', at: 9, tools: [{ name: 'ExitPlanMode', detail: '', plan: 'do this first' }] }] });
    check('a conversation came', !el('terminal-body').children[0].classList.contains('no-talk'));
    const [note, res, plan] = feed().children;
    check('a note is one line until a tap', text(note) === 'Background task: done');
    note.click();
    check('then the whole', note.classList.contains('open') && text(note).includes('the long text'));
    check('cut output says so', text(res).includes('cut'));
    check('the plan is shown', text(plan).includes('Plan') && plan.children[0].children.some(n => n.innerHTML === 'do this first'));
    S.closeTerminal();
    """)


def test_chat_stays_in_memory_while_the_terminal_is_open():
    _run_full_js(_CHAT + r"""
    S.openTerminal('a');
    await page({ reset: true, units: [say('hi', 0)] });
    const kept = feed(), wrap = el('terminal-body').children[0];
    sandbox.readerSuspend();
    check('it left the page', el('terminal-body').children.length === 0);
    asked.length = 0; await new Promise(d => setTimeout(d, 150));
    check('and asks nothing', asked.length === 0);
    check('not for another session', sandbox.readerResume('b', null) === false);
    let connected = null;
    check('back', sandbox.readerResume('a', (n) => { connected = n; }) === true && connected === 'a');
    check('the same page', el('terminal-body').children[0] === wrap && feed() === kept && text(kept).includes('hi'));
    const q = await news();
    check('it goes on where it was', !!q && q.url.includes('offset=100'));
    sandbox.teardownReader();
    check('closed for good', sandbox.readerResume('a', null) === false);
    """)


def test_the_phone_screen_keeps_every_option_of_a_question_form():
    """agy draws its form below the last rule, where Claude has its status bar (cut after three rows)."""
    _run_full_js(r"""
    const rule = '─'.repeat(30), nl = String.fromCharCode(10);
    const rows = (foot) => sandbox.renderAnsiToLineList(['old', rule, 'box', rule, ...foot].join(nl), false).map(r => r.inner);
    const form = rows(['? Red or blue?', '> 1. red', '  2. blue', '  3. Write-in', ' enter Select']);
    check('all options', ['1. red', '2. blue', '3. Write-in', 'enter Select'].every(t => form.some(r => r.includes(t))));
    const bar = rows(['model', 'mode', 'hints', 'four', 'five']);
    check('a status bar still ends after three rows', bar.some(r => r.includes('hints')) && !bar.some(r => r.includes('four')));
    """)


def test_a_terminal_link_is_its_text_in_the_terminal_and_the_tiles():
    _run_full_js(r"""
    const E = String.fromCharCode(27), end = E + String.fromCharCode(92);
    const link = (close) => 'see ' + E + ']8;id=6m;https://x.test/a' + close + 'the docs' + E + ']8;;' + close + ' now';
    for (const close of [end, String.fromCharCode(7)])
      check('only its text', sandbox.renderAnsiToLineList(link(close), false).map(r => r.inner).join('') === 'see the docs now');
    """)
