"""What a person waits for in the web UI, in Chromium against a box of its own (box.py).

    python3 scripts/perf/web.py WHAT [--tree DIR] [--size phone|desktop] [--slow] [--runs 15]
    WHAT: page list chat stream key frames tiles (several may be named; default: all)

--slow puts a line of 100 ms round trip and 1.5 Mbit/s before the server. Every row is a
median; times are ms on this machine's clock (server, stand-ins and browser share it).
"""
import argparse, random, sys
from box import *

SIZES = {"phone": dict(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True, device_scale_factor=2),
         "desktop": dict(viewport={"width": 1440, "height": 900})}
# When something first shows: looked at in each frame, reported with the time that frame was drawn.
SEEN = """(test) => new Promise((ok, no) => { const f = new Function('return (' + test + ')'); const t0 = Date.now();
  const look = () => { let r = null; try { r = f(); } catch (e) {} if (r) requestAnimationFrame(() => ok([Date.now(), r]));
    else if (Date.now() - t0 > 20000) no(new Error('never: ' + test)); else requestAnimationFrame(look); }; look(); })"""
CARDS = "document.querySelectorAll('#live-sessions .session-card').length"


def row(name, value, unit="ms", note=""):
    print(f"{name:58} {value if value is not None else '-':>9} {unit:6} {note}", flush=True)


class Page:
    def __init__(self, pw, box, wire, size):
        self.box, self.wire = box, wire
        self.br = pw.chromium.launch(executable_path="/usr/bin/chromium", args=["--no-sandbox", "--disable-gpu"])
        self.ctx = self.br.new_context(**SIZES[size])
        self.url = f"http://127.0.0.1:{wire.port}/"
        self.ctx.add_cookies([{"name": "clanker_session", "value": box.cookie, "url": self.url}])
        self.ctx.add_init_script("""(() => { window.__lt = []; try { new PerformanceObserver(l => l.getEntries().forEach(e => __lt.push(e.duration))).observe({type: 'longtask', buffered: true}); } catch (e) {}
          const look = () => { if (window.__card) return; if (document.querySelector('#live-sessions .session-card')) requestAnimationFrame(() => { window.__card = performance.now(); }); else requestAnimationFrame(look); }; requestAnimationFrame(look); })()""")
        self.p = self.ctx.new_page()
        self.errors = []
        self.p.on("pageerror", lambda e: self.errors.append(str(e)))
        self.cdp = self.ctx.new_cdp_session(self.p)
        self.cdp.send("Performance.enable")

    def close(self):
        if self.errors:
            print("PAGE ERRORS", self.errors[:3])
        self.br.close()

    def metrics(self):
        return {m["name"]: m["value"] for m in self.cdp.send("Performance.getMetrics")["metrics"]}

    def seen(self, test):
        return self.p.evaluate(SEEN, test)

    def open(self, hash=""):
        self.p.goto(self.url + hash)
        self.seen(CARDS)

    def tap(self, name):
        """Open a session as a person does; the time of the tap."""
        return self.p.evaluate("(n) => { const c = [...document.querySelectorAll('.session-card')].find(c => c.dataset.session === n); const t = Date.now(); c.click(); return t; }", name)


def page(pw, box, wire, size, runs):
    for kind in ("cold", "warm"):
        got = []
        for _ in range(max(5, runs // 2)):
            pg = Page(pw, box, wire, size)
            if kind == "warm":
                pg.open()
                pg.p.wait_for_timeout(500)
                pg.p.goto("about:blank")
            d0, c0, m0 = wire.down, wire.conns, pg.metrics()
            pg.open()
            first = wire.down - d0
            pg.p.wait_for_function("() => typeof D !== 'undefined'", timeout=20000)      # the analytics too
            pg.p.wait_for_timeout(700)
            m = pg.metrics()
            t = pg.p.evaluate("""() => { const n = performance.getEntriesByType('navigation')[0], f = performance.getEntriesByName('first-contentful-paint')[0];
              return {card: window.__card, fcp: f && f.startTime, reqs: performance.getEntriesByType('resource').length + 1, long: __lt.reduce((a, b) => a + b, 0)}; }""")
            t.update(first=first / 1024, kb=(wire.down - d0) / 1024, conns=wire.conns - c0, main=(m["TaskDuration"] - m0["TaskDuration"]) * 1000 if kind == "warm" else m["TaskDuration"] * 1000)
            got.append(t)
            pg.close()
        for k, unit in (("card", "ms"), ("fcp", "ms"), ("first", "KB"), ("kb", "KB"), ("reqs", ""), ("conns", ""), ("main", "ms"), ("long", "ms")):
            name = {"card": "first session card on the screen", "fcp": "first paint", "first": "bytes until the first card", "kb": "bytes in all", "reqs": "requests", "conns": "connections",
                    "main": "main thread busy", "long": "long tasks, sum"}[k]
            row(f"page {kind}: {name}", med([g[k] or 0 for g in got]), unit)


def list_(pw, box, wire, size, runs):
    pg = Page(pw, box, wire, size)
    pg.open()
    pg.p.wait_for_timeout(3000)
    lat, state, name = [], "busy", "s05"
    for i in range(min(runs, 12)):
        want = "working" if state == "busy" else "done"
        t0 = time.time() * 1000
        if state == "idle":
            box.say(name, op="turn", text=f"All is done, number {i}.")
        box.say(name, op="status", v=state)
        t, _ = pg.seen(f"[...document.querySelectorAll('.session-card')].some(c => c.dataset.session === '{name}' && c.querySelector('.session-badge').classList.contains('{want}'))")
        lat.append(t - t0)
        state = "idle" if state == "busy" else "busy"
        pg.p.wait_for_timeout(137 * (i % 7))
    row("list: a session's new state to its card", med(lat), "ms", f"worst {max(lat):.0f}")
    pg.p.wait_for_timeout(1500)
    d0, u0, m0 = wire.down, wire.up, pg.metrics()
    c = box.cpu(20)
    m = pg.metrics()
    row("list open, nothing changes: bytes", round((wire.down - d0 + wire.up - u0) / 20 * 60 / 1024, 1), "KB/min")
    row("list open, nothing changes: server CPU", c["self"] + c["kids"], "%core", f"tmux {c['tmux']}, processes a minute {c['forks_min']}")
    row("list open, nothing changes: page CPU", round((m["TaskDuration"] - m0["TaskDuration"]) / 20 * 100, 2), "%core")
    pg.close()


def chat(pw, box, wire, size, runs):
    pg = Page(pw, box, wire, size)
    pg.open()
    pg.p.wait_for_timeout(2500)
    first, again = [], []
    for i in range(min(runs, 8)):
        d0 = wire.down
        t0 = pg.tap("s01")
        t, _ = pg.seen("document.querySelectorAll('#reader-feed > *').length > 5 && document.querySelector('#terminal-overlay.open')")
        (again if i else first).append(t - t0)
        kb = (wire.down - d0) / 1024
        pg.p.wait_for_timeout(400)
        if i < min(runs, 8) - 1:
            pg.p.evaluate("closeTerminal()")
            pg.p.wait_for_timeout(300)
    row("chat: tap on a card to the conversation, first time", med(first))
    row("chat: tap on a card to the conversation, later", med(again), "ms", f"{kb:.1f} KB")
    # scroll back three pages
    back = []
    for _ in range(4):
        n = pg.p.evaluate("document.querySelector('#reader-feed').children.length")
        t0 = pg.p.evaluate("() => { document.querySelector('#reader-feed').scrollTop = 0; return Date.now(); }")
        try:
            t, _ = pg.seen(f"document.querySelector('#reader-feed').children.length > {n}")
            back.append(t - t0)
        except Exception:
            break
        pg.p.wait_for_timeout(300)
    row("chat: scroll to the top to the older page drawn", med(back))
    pg.close()


def stream(pw, box, wire, size, runs):
    """New output to the screen in Terminal, and a finished message to the screen in Chat."""
    pg = Page(pw, box, wire, size)
    pg.open()
    pg.p.wait_for_timeout(1500)
    pg.tap("s03")
    pg.p.wait_for_timeout(1500)
    lat, phase = [], random.Random(4)
    for i in range(runs):
        t0 = time.time() * 1000
        box.say("s03", op="turn", text=f"The answer number {i} is TURN{i}END.")
        t, _ = pg.seen(f"(document.querySelector('#reader-feed') || document.body).textContent.includes('TURN{i}END')")
        lat.append(t - t0)
        pg.p.wait_for_timeout(phase.uniform(150, 1150))      # any place in a poll's step, not always the same one
    row("chat: a finished message to the screen", med(lat), "ms", f"worst {max(lat):.0f}")
    pg.p.evaluate("setTerminalMode('terminal')")
    pg.p.wait_for_timeout(2500)
    look = ("(liveTerm ? (() => { const b = liveTerm.buffer.active; let s = ''; for (let i = 0; i < liveTerm.rows; i++) { const l = b.getLine(b.viewportY + i); s += l ? l.translateToString(true) + '|' : ''; } return s; })() : "
            "document.querySelector('#terminal-body').textContent)")
    lat = []
    for i in range(runs):
        t0 = time.time() * 1000
        box.say("s03", op="line", text=f"\x1b[32m⏺\x1b[39m new output OUT{i}END")
        t, _ = pg.seen(f"{look}.includes('OUT{i}END')")
        lat.append(t - t0)
        pg.p.wait_for_timeout(300 + 97 * (i % 6))
    row("terminal: a new line to the screen, after a pause", med(lat), "ms", f"worst {max(lat):.0f}")
    d0, m0 = wire.down, pg.metrics()
    box.say("s03", op="flood", hz=10)
    c = box.cpu(10)
    d1, m = wire.down, pg.metrics()
    lag = pg.p.evaluate("""async (look) => { const f = new Function('return ' + look), out = []; for (let i = 0; i < 60; i++) { await new Promise(r => requestAnimationFrame(r)); const m = [...f().matchAll(/MARK(\\d+)@(\\d+)/g)].pop(); if (m) out.push(Date.now() - m[2]); } return out; }""", look)
    box.say("s03", op="flood", hz=0)
    row("terminal: 10 lines a second: bytes a line", round((d1 - d0) / 100), "B")
    row("terminal: 10 lines a second: server CPU", c["self"] + c["kids"], "%core", f"tmux {c['tmux']}, processes a minute {c['forks_min']}")
    row("terminal: 10 lines a second: page CPU", round((m["TaskDuration"] - m0["TaskDuration"]) * 10, 1), "%core")
    row("terminal: 10 lines a second: age of the newest line", med(lag))
    pg.p.wait_for_timeout(1500)
    d0 = wire.down + wire.up
    c = box.cpu(15)
    row("terminal open, nothing changes: server CPU", c["self"] + c["kids"], "%core", f"tmux {c['tmux']}, processes a minute {c['forks_min']}")
    row("terminal open, nothing changes: bytes", round((wire.down + wire.up - d0) * 4 / 1024, 1), "KB/min")
    pg.close()


def key(pw, box, wire, size, runs):
    pg = Page(pw, box, wire, size)
    pg.open()
    pg.p.wait_for_timeout(1500)
    pg.tap("s04")
    pg.p.wait_for_timeout(1200)
    lat = []
    for i in range(min(runs, 10)):
        t0 = pg.p.evaluate(f"() => {{ const t = Date.now(); sendMessage('message SENT{i}END'); return t; }}")
        t, _ = pg.seen("document.querySelector('#reader-feed').textContent.includes('SENT%dEND')" % i)
        ack, _ = pg.seen("!uplink || !uplink.pending()")
        lat.append((t - t0, ack - t0))
        pg.p.wait_for_timeout(600)
    row("message: sent to shown in Chat", med([x[0] for x in lat]))
    row("message: sent to confirmed by the server", med([x[1] for x in lat]))
    pg.p.evaluate("setTerminalMode('terminal')")
    pg.p.wait_for_timeout(2500)
    look = ("(liveTerm ? (() => { const b = liveTerm.buffer.active; let s = ''; for (let i = 0; i < liveTerm.rows; i++) { const l = b.getLine(b.viewportY + i); s += l ? l.translateToString(true) + '|' : ''; } return s; })() : "
            "document.querySelector('#terminal-body').textContent)")
    lat, typed = [], ""
    for i in range(runs):
        ch = "abcdefghijklmnopqrstuvwxyz"[i % 26]
        typed += ch
        t0 = pg.p.evaluate("""(ch) => { const t = Date.now(); if (liveTerm) liveTerm.input ? liveTerm.input(ch) : 0; else sendText(ch); return t; }""", ch)
        t, _ = pg.seen(f"{look}.includes('❯ {typed}')")
        lat.append(t - t0)
        pg.p.wait_for_timeout(250 + 61 * (i % 5))
    row("terminal: a key to its letter on the screen", med(lat), "ms", f"worst {max(lat):.0f}")
    pg.close()


def frames(pw, box, wire, size, runs):
    pg = Page(pw, box, wire, size)
    pg.open()
    pg.p.wait_for_timeout(1500)
    run = """async (sel) => { const l = document.querySelector(sel); const d = []; let last = performance.now(), dir = -1;
      __lt.length = 0; for (let i = 0; i < 180; i++) { l.scrollTop += dir * 60; if (l.scrollTop <= 1500) dir = 1; if (i % 90 === 89) dir = -dir; await new Promise(r => requestAnimationFrame(r)); const n = performance.now(); d.push(n - last); last = n; }
      d.sort((a, b) => a - b); return {p50: d[90], p95: d[171], max: d[179], long: __lt.length}; }"""
    pg.tap("s01")
    pg.p.wait_for_timeout(1500)
    r = pg.p.evaluate(run, "#reader-feed")
    row("scrolling Chat: frame time, median", round(r["p50"], 1), "ms", f"95 %: {r['p95']:.1f}, worst {r['max']:.1f}, long tasks {r['long']}")
    # an hour of work in Chat, compressed: 600 messages and 600 tool calls
    pg.cdp.send("HeapProfiler.collectGarbage")
    h0, n0 = pg.metrics()["JSHeapUsedSize"], pg.metrics()["Nodes"]
    pg.p.evaluate("__lt.length = 0")
    for i in range(600):
        box.say("s01", op="tool", text=f"ls {i}")
        box.say("s01", op="turn", text=f"Message {i} of the hour. {prose(i, 30)}")
        if i % 20 == 19:
            pg.p.wait_for_timeout(120)
    pg.seen("document.querySelector('#reader-feed').textContent.includes('Message 599 of the hour')")
    pg.cdp.send("HeapProfiler.collectGarbage")
    m = pg.metrics()
    row("an hour in Chat: heap", round(m["JSHeapUsedSize"] / 1e6, 1), "MB", f"before {h0 / 1e6:.1f}; nodes {n0:.0f} -> {m['Nodes']:.0f}; long tasks {pg.p.evaluate('__lt.length')}")
    pg.close()


def tiles(pw, box, wire, size, runs):
    pg = Page(pw, box, wire, size)
    pg.open()
    pg.p.wait_for_timeout(1500)
    for i in range(1, 25):
        box.say(f"s{i:02d}", op="status", v="busy")
    pg.p.wait_for_timeout(6000)
    pg.p.evaluate("openTiledView()")
    pg.p.wait_for_timeout(4000)
    n = pg.p.evaluate("document.querySelectorAll('.tile').length")
    c0, d0 = box.cpu(10), wire.down
    for i in range(1, 25):
        box.say(f"s{i:02d}", op="flood", hz=5)
    pg.p.wait_for_timeout(1000)
    d0, m0 = wire.down, pg.metrics()
    c = box.cpu(15)
    m, d1 = pg.metrics(), wire.down
    lag = pg.p.evaluate("""async () => { const out = []; for (let i = 0; i < 90; i++) { await new Promise(r => requestAnimationFrame(r)); document.querySelectorAll('.tile').forEach(t => { const m = [...t.textContent.matchAll(/MARK(\\d+)@(\\d+)/g)].pop(); if (m) out.push(Date.now() - m[2]); }); } return out; }""")
    for i in range(1, 25):
        box.say(f"s{i:02d}", op="flood", hz=0)
    row(f"tiles ({n}): nothing changes: server CPU", round(c0["self"] + c0["kids"], 2), "%core", f"tmux {c0['tmux']}, processes a minute {c0['forks_min']}")
    row(f"tiles ({n}): 5 lines a second each: server CPU", round(c["self"] + c["kids"], 2), "%core", f"self {c['self']}, tmux {c['tmux']}, processes a minute {c['forks_min']}")
    row(f"tiles ({n}): bytes for a line", round((d1 - d0) / (15 * 5 * max(n, 1))), "B")
    row(f"tiles ({n}): page CPU", round((m["TaskDuration"] - m0["TaskDuration"]) / 15 * 100, 1), "%core")
    row(f"tiles ({n}): age of the newest line", med(lag))
    pg.close()


ALL = {"page": page, "list": list_, "chat": chat, "stream": stream, "key": key, "frames": frames, "tiles": tiles}
if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("what", nargs="*")
    ap.add_argument("--tree", default=TREE)
    ap.add_argument("--size", default="phone", choices=SIZES)
    ap.add_argument("--slow", action="store_true")
    ap.add_argument("--runs", type=int, default=15)
    a = ap.parse_args()
    from playwright.sync_api import sync_playwright
    with Box(a.tree) as b, Wire(b.port, 0.1 if a.slow else 0, 1.5e6 if a.slow else 0) as w, sync_playwright() as pw:
        print(f"# {os.path.basename(b.tree)} {a.size}{' slow line' if a.slow else ''}, load {os.getloadavg()[0]:.0f}")
        for what in a.what or ALL:
            try:
                ALL[what](pw, b, w, a.size, a.runs)
            except Exception as e:
                print(f"{what}: FAILED {type(e).__name__}: {str(e)[:300]}")
