"""A tap on a ping leaves one clanker tab (lib/web/onetab.js), and the dashboard can be installed
as an app (lib/webapp.py). What Chrome does with it on Android: docs/NOTIFY.md."""
import asyncio
import json
import os
import shutil
import struct
import subprocess
import sys

import pytest

_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(_ROOT, "lib"))
import serve  # noqa: E402
import webapp  # noqa: E402
import webpage  # noqa: E402

# Tabs of one browser: each has its own globals, all share the channel. The names that live.js
# gives to onetab.js are stand-ins here; test_live_js.py has the real ones.
_TABS = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[2], 'utf8'), channel = [];
function tab({ hash = '', entries = 1, state = null, app = false, touch = true, closeWatcher = true, drafts = {} } = {}) {
  const t = { closed: false, opened: [], watchers: [] };
  const w = {
    console, Math, Date, JSON, Object, String, RegExp, decodeURIComponent,
    location: { hash }, navigator: {}, document: { hidden: false }, history: { length: entries, state },
    matchMedia: (q) => ({ matches: app && q.includes('standalone') }),
    BroadcastChannel: class {
      constructor() { channel.push(this); }
      postMessage(m) { channel.forEach(c => { if (c !== this && !c.tab.closed && c.onmessage) c.onmessage({ data: JSON.parse(JSON.stringify(m)) }); }); }
    },
    launchQueue: { setConsumer(fn) { t.launch = (url) => fn({ targetURL: url }); } },
    isTouch: () => touch, uplink: null, liveName: null, boxes: {},
    openTerminal(n) { t.opened.push(n); w.liveName = n; w.oneTab.sessionOpens(); },
    closeTerminal() { w.liveName = null; w.oneTab.sessionCloses(); },
    _urlSession: () => decodeURIComponent((/^#s=(.+)$/.exec(w.location.hash) || ['', ''])[1]),
    close() { t.closed = true; },
  };
  if (closeWatcher) w.CloseWatcher = class { constructor() { t.watchers.push(this); } destroy() { this.gone = true; } };
  w._box = (n) => w.boxes[n] || (w.boxes[n] = { draft: '' });
  w._setDraft = (n, text) => { w._box(n).draft = text; };
  Object.entries(drafts).forEach(([n, d]) => w._setDraft(n, d));
  w.window = w;
  // The channel object has to know its tab before the script sends its first message.
  const Real = w.BroadcastChannel;
  w.BroadcastChannel = class extends Real { constructor() { super(); this.tab = t; } };
  vm.createContext(w); vm.runInContext(src, w);
  return Object.assign(t, { w, drafts: () => Object.fromEntries(Object.entries(w.boxes).map(([n, b]) => [n, b.draft])) });
}
const out = {};
"""


def _tabs(body):
    if shutil.which("node") is None:
        pytest.skip("node not installed")
    r = subprocess.run(["node", "-", os.path.join(_ROOT, "lib", "web", "onetab.js")], capture_output=True, text=True, timeout=30,
                       input=_TABS + body + "\nconsole.log(JSON.stringify(out));")
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_the_tab_of_a_ping_takes_the_drafts_and_the_older_tab_closes():
    o = _tabs("""
      const old = tab({ drafts: { a: 'half a message', b: 'same' } });
      old.w.document.hidden = true;
      const ping = tab({ hash: '#s=a', drafts: { b: 'same' } });
      out.first = [old.closed, ping.closed, ping.drafts()];
      ping.w.document.hidden = true;
      const next = tab({ hash: '#s=c', drafts: { a: 'newer' } });
      out.second = [ping.closed, next.closed, next.drafts()];""")
    assert o["first"] == [True, False, {"a": "half a message", "b": "same"}]
    assert o["second"] == [True, False, {"a": "half a message\nnewer", "b": "same"}]


def test_a_tab_that_you_see_or_that_has_unfinished_work_or_cannot_close_stays():
    o = _tabs("""
      const hidden = (t, how) => { t.w.document.hidden = true; if (how) how(t.w); return t; };
      const all = {
        seen: tab(),
        entries: hidden(tab({ entries: 2 })),
        app: hidden(tab({ app: true })),
        failed: hidden(tab(), w => { w._box('a').failed = {}; }),
        stash: hidden(tab(), w => { w._box('a').stash = 'x'; }),
        sending: hidden(tab(), w => { w.uplink = { pending: () => 1 }; }),
      };
      const byHand = tab(), reload = tab({ hash: '#s=a', state: { s: 'a' } });
      tab({ hash: '#s=b' });
      Object.entries(all).forEach(([k, t]) => { out[k] = t.closed; });
      out.byHand = byHand.closed; out.reload = reload.closed;""")
    assert not any(o.values()), o


def test_only_a_ping_closes_other_tabs():
    o = _tabs("""
      const old = tab(); old.w.document.hidden = true;
      tab(); tab({ hash: '#s=a', state: { s: 'a' } }); tab({ hash: '#s=a', app: true });
      out.closed = old.closed;""")
    assert o == {"closed": False}


def test_back_closes_the_session_without_an_entry_in_the_history():
    o = _tabs("""
      const phone = tab();
      out.keep = phone.w.oneTab.keepEntry();
      phone.w.openTerminal('a'); phone.w.openTerminal('b');       // from one session to the next
      out.one = phone.watchers.length;
      phone.watchers[0].onclose();
      out.back = phone.w.liveName;
      phone.w.openTerminal('c'); phone.w.closeTerminal();         // the X
      out.gone = phone.watchers[1].gone;
      const desk = tab({ touch: false });
      desk.w.openTerminal('a');
      out.desk = [desk.w.oneTab.keepEntry(), desk.watchers.length];
      out.deskPing = tab({ touch: false, hash: '#s=a' }).w.oneTab.keepEntry();
      out.longer = tab({ entries: 3 }).w.oneTab.keepEntry();
      out.app = tab({ app: true, hash: '#s=a' }).w.oneTab.keepEntry();
      out.wall = tab({ hash: '#wall' }).w.oneTab.keepEntry();""")
    assert o == {"keep": True, "one": 1, "back": None, "gone": True, "desk": [False, 0], "deskPing": True,
                 "longer": False, "app": True, "wall": False}


def test_the_ping_of_a_sign_in_opens_the_sign_out_and_leaves_one_tab():
    o = _tabs("""
      const old = tab(); old.w.document.hidden = true;
      const ping = tab({ hash: '#signout' });
      const app = tab({ app: true }); let n = 0; app.w.openSignOut = () => { n++; };
      app.launch('https://c/#signout'); app.launch('https://c/#s=a');
      out.r = [old.closed, ping.closed, n, app.opened];""")
    assert o == {"r": [True, False, 1, ["a"]]}


def test_the_installed_app_shows_the_session_of_the_link_without_a_reload():
    o = _tabs("""
      const app = tab({ hash: '#s=a', app: true });
      app.launch('https://example.invalid/#s=a');                 // the first launch: live.js opens it
      app.launch('https://example.invalid/#s=my%20one');
      app.w.closeTerminal();                                      // closed while hash may remain
      app.launch('https://example.invalid/#s=my%20one');          // subsequent launch checks liveName, not _urlSession
      app.launch('https://example.invalid/?s=from-query');
      app.launch('https://example.invalid/');
      out.opened = app.opened;""")
    assert o == {"opened": ["my one", "my one", "from-query"]}


def _get(*paths):
    from aiohttp.test_utils import TestClient, TestServer

    async def main():
        app = serve.web.Application(middlewares=[serve.security_middleware, serve.auth_middleware])
        real = serve.create_app()
        for r in real.router.routes():
            if r.method == "GET" and r.resource and r.resource.canonical in (*paths, "/app"):
                app.router.add_get(r.resource.canonical, r.handler)
        out = []
        async with TestClient(TestServer(app)) as c:
            for p in paths:
                r = await c.get(p, allow_redirects=False)
                out.append((r.status, r.headers, await r.read()))
        return out
    return asyncio.run(main())


def test_manifest_and_icons_need_no_login_and_the_rest_still_does():
    icons = ["/vendor/" + n for n in webapp.ICONS]
    manifest, *pngs, page, status = _get("/manifest.webmanifest", *icons, "/", "/api/status")
    assert manifest[0] == 200 and manifest[1]["Content-Type"].startswith("application/manifest+json")
    m = json.loads(manifest[2])
    assert m["scope"] == m["id"] == m["start_url"] == "/" and m["display"] == "standalone"
    assert m["launch_handler"]["client_mode"][0] == "focus-existing"
    assert {i["src"] for i in m["icons"]} <= set(icons)
    for (code, headers, png), size in zip(pngs, webapp.ICONS.values()):
        assert code == 200 and headers["Content-Type"] == "image/png" and "max-age" in headers["Cache-Control"]
        assert png[:8] == b"\x89PNG\r\n\x1a\n" and struct.unpack(">II", png[16:24]) == (size, size)
    assert page[0] == 302 and page[1]["Location"] == "/auth/login"
    assert status[0] == 401


def test_the_page_names_the_manifest_and_the_script():
    import dashboard
    html = dashboard._build_html("{}")
    assert 'rel="manifest" href="/manifest.webmanifest"' in html and "/vendor/apple-touch-icon.png" in html
    assert webpage.SCRIPTS[-1] == "onetab"                     # after live.js and keys.js, whose names it uses


def test_login_pages_do_not_pile_up_and_leave_a_tab_with_drafts_alone():
    page = serve._login_html()
    script = page[page.rindex("<script>") + 8:page.rindex("</script>")]
    o = _tabs("""
      const old = tab({ drafts: { a: 'half' } }); old.w.document.hidden = true;
      const login = (hash) => {
        const el = { action: '', checked: false, addEventListener() {}, classList: { toggle() {} } }; el.form = el;
        const t = { closed: false }, w = { location: { hash }, CSS: { supports: () => true }, document: { hidden: false, querySelector: () => el }, close() { t.closed = true; } };
        w.window = w;
        w.BroadcastChannel = class { constructor() { this.tab = t; channel.push(this); } postMessage(m) { channel.forEach(c => { if (c !== this && !c.tab.closed) c.onmessage({ data: m }); }); } };
        vm.runInNewContext(SCRIPT, w); return Object.assign(t, { w });
      };
      const one = login('#s=a'); one.w.document.hidden = true;
      const two = login('#s=b');
      out.closed = [old.closed, one.closed, two.closed];""".replace("SCRIPT", json.dumps(script)))
    assert o == {"closed": [False, True, False]}
