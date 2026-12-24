"""The floors of docs/PERFORMANCE.md that a stand-in can show: python3 scripts/perf/floor.py

page    the first screen of the session list as one finished HTML document (the elements that
        the real page has drawn, and only the CSS rules they use), from a bare aiohttp handler
frame   the least bytes for one new line on a screen: zstd -19 with the last screen as dictionary
status  the same for one changed session card (its new state and preview line)
server  a bare aiohttp server: start, memory, a request's time
"""
import brotli, zlib, zstandard
from web import *

BARE = """
import sys, time
from aiohttp import web
body = open(sys.argv[2], 'rb').read()
async def h(r): return web.Response(body=body, headers={'Content-Type': 'text/html; charset=utf-8', **({'Content-Encoding': 'br'} if sys.argv[3] == 'br' else {})})
app = web.Application(); app.router.add_get('/', h); app.router.add_get('/healthz', h)
web.run_app(app, host='127.0.0.1', port=int(sys.argv[1]), print=None)
"""


class Bare:
    def __init__(self, body, br=True):
        self.port = free_port()
        self.f = tempfile.NamedTemporaryFile(delete=False)
        self.f.write(brotli.compress(body) if br else body)
        self.f.close()
        t = time.perf_counter()
        self.p = subprocess.Popen([sys.executable, "-c", BARE, str(self.port), self.f.name, "br" if br else "-"])
        while True:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{self.port}/healthz", timeout=1).read()
                break
            except OSError:
                time.sleep(0.003)
        self.ms = (time.perf_counter() - t) * 1000

    def close(self):
        self.p.kill()
        self.p.wait()
        os.unlink(self.f.name)


FIRST_SCREEN = """() => { const h = innerHeight; const used = new Set(), out = [];
  const keep = (n) => { const r = n.getBoundingClientRect(); return r.top < h && r.height > 0; };
  const root = document.querySelector('.dashboard').cloneNode(false);
  const walk = (src, dst) => { for (const c of src.childNodes) { if (c.nodeType === 3) { dst.appendChild(c.cloneNode()); continue; } if (c.nodeType !== 1 || c.tagName === 'SCRIPT' || !keep(c)) continue; const d = c.cloneNode(false); dst.appendChild(d); walk(c, d); } };
  walk(document.querySelector('.dashboard'), root);
  const probe = document.createElement('div'); probe.appendChild(root); const css = [];
  const take = (rules) => { let s = ''; for (const r of rules) { if (r.selectorText) { let hit = false; try { hit = !!document.querySelector(r.selectorText.replace(/::?[a-z-]+(\\([^)]*\\))?/g, '') || '*') && (probe.querySelector(r.selectorText.replace(/::?[a-z-]+(\\([^)]*\\))?/g, '') || '*') || /^(:root|html|body|\\*)/.test(r.selectorText)); } catch (e) {} if (hit) s += r.cssText; } else if (r.media) { if (matchMedia(r.media.mediaText).matches) s += take(r.cssRules); } } return s; };
  for (const sh of document.styleSheets) { if (!sh.href || sh.href.includes('page.css')) css.push(take(sh.cssRules)); }
  return '<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>CLANKER</title><style>' + css.join('') + '</style></head><body>' + root.outerHTML + '</body></html>'; }"""


def main():
    from playwright.sync_api import sync_playwright
    with Box(TREE) as b, Wire(b.port) as w, sync_playwright() as pw:
        for size in SIZES:
            pg = Page(pw, b, w, size)
            pg.open()
            pg.p.wait_for_timeout(1500)
            html = pg.p.evaluate(FIRST_SCREEN).encode()
            pg.close()
            bare = Bare(html)
            for slow in (False, True):
                with Wire(bare.port, 0.1 if slow else 0, 1.5e6 if slow else 0) as w2:
                    got = []
                    for _ in range(9):
                        pg = Page(pw, b, w2, size)
                        d0 = w2.down
                        pg.open()
                        pg.p.wait_for_timeout(300)
                        t = pg.p.evaluate("() => ({card: window.__card, fcp: performance.getEntriesByName('first-contentful-paint')[0].startTime})")
                        got.append((t["card"], t["fcp"], pg.metrics()["TaskDuration"] * 1000, (w2.down - d0) / 1024))
                        pg.close()
                    f = [med([g[i] for g in got]) for i in range(4)]
                    row(f"floor page {size}{' slow line' if slow else ''}: first card", f[0], "ms", f"first paint {f[1]}, main thread {f[2]} ms, {f[3]} KB")
            bare.close()
        # one line of a stream
        b.say("s03", op="flood", hz=20)
        time.sleep(1)
        caps = []
        while len(caps) < 40:
            c = b.tmux("capture-pane", "-e", "-p", "-t", "s03").stdout.encode()
            if not caps or c != caps[-1]:
                caps.append(c)
        b.say("s03", op="flood", hz=0)
        z = [len(zstandard.ZstdCompressor(19, dict_data=zstandard.ZstdCompressionDict(a, dict_type=zstandard.DICT_TYPE_RAWCONTENT)).compress(c)) for a, c in zip(caps, caps[1:])]
        row("floor frame: one new line, the screen scrolls", med(z), "B", f"the whole screen {len(caps[-1])} B, zstd {len(zstandard.ZstdCompressor(19).compress(caps[-1]))} B")
        a, _ = b.get("/api/status", "identity")
        d = json.loads(a)
        d["sessions"][4].update(state="working", preview="⏺ Read lib/x.py and changed 3 lines of it")
        c = json.dumps(d).encode()
        n = len(zstandard.ZstdCompressor(19, dict_data=zstandard.ZstdCompressionDict(a, dict_type=zstandard.DICT_TYPE_RAWCONTENT)).compress(c))
        row("floor status: one changed card", n, "B", f"the whole list {len(a)} B, gzip {len(zlib.compress(a))} B")
    bare = Bare(b"ok", False)
    lat = []
    for _ in range(300):
        t = time.perf_counter()
        urllib.request.urlopen(f"http://127.0.0.1:{bare.port}/", timeout=1).read()
        lat.append((time.perf_counter() - t) * 1000)
    ms, rss = [bare.ms], next(int(l.split()[1]) for l in open(f"/proc/{bare.p.pid}/status") if l.startswith("VmRSS")) / 1024
    bare.close()
    for _ in range(10):
        x = Bare(b"ok", False)
        ms.append(x.ms)
        x.close()
    row("floor server: bare aiohttp, exec to healthy", med(ms), "ms", f"memory {rss:.0f} MB, a request {med(lat)} ms with a new connection")


if __name__ == "__main__":
    main()
