"""The page as it goes over the line (lib/webpage.py): the session list is in the HTML and needs no other
file; the other files are packed, and kept by the browser until one of them changes."""
import asyncio
import gzip
import json
import os
import re
import shutil
import subprocess
import sys

import pytest

_ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(_ROOT, "lib"))
import serve  # noqa: E402
import webpage  # noqa: E402

CARD = {"session": "a</script><b>", "target": "a:1.1", "command": "claude", "state": "waiting", "substate": "question",
        "detail": "", "since_s": 70, "agents": 0, "preview": "Which one?", "project": "p", "account": None}


@pytest.fixture
def served(monkeypatch, tmp_path):
    """get(path, **headers) -> (status, headers, body) of the real app, with one waiting session."""
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setenv("CLANKER_DATA", str(tmp_path))
    look = {"wait": 0}

    async def status(max_age=4.0):
        await asyncio.sleep(look["wait"])
        return {"sessions": [dict(CARD)], "accounts": False, "account_usage": [], "unreachable": []}
    monkeypatch.setattr(serve, "_status", status)
    monkeypatch.setattr(serve, "_analytics", {"version": "v1", "body": b"const D = {};", "gzip": b"", "about": "made now"})

    def get(*asked):
        async def main():
            app = serve.web.Application(middlewares=[serve.security_middleware])
            app.router.add_get("/", serve.handle_index)
            app.router.add_get("/analytics.js", serve.handle_analytics)
            app.router.add_get("/app/{name:.+}", serve.handle_asset)
            app.router.add_get("/vendor/{name:.+}", serve.handle_asset)
            out = []
            async with TestClient(TestServer(app), auto_decompress=False) as c:
                for path, headers in asked:
                    r = await c.get(path, headers={"Accept-Encoding": "identity", **headers})
                    out.append((r.status, r.headers, await r.read()))
            return out
        got = asyncio.run(main())
        return got[0] if len(got) == 1 else got
    get.look = look
    return get


def test_the_page_has_the_list_and_every_id_once(served):
    status, headers, body = served(("/", {}))
    html = body.decode()
    assert status == 200 and headers["X-Frame-Options"] == "DENY" and "no-store" in headers["Cache-Control"]
    first = html[:html.index('<link rel="stylesheet"')]
    call = re.search(r"\nfirstList\((\{.*\})\);\n</script>", first).group(1)
    assert "<" not in call and json.loads(call)["all"][CARD["session"]]["preview"] == "Which one?"
    assert "made now" in first and "const D" not in html
    ids = re.findall(r'\bid="([^"]+)"', re.sub(r"<script>.*?</script>", "", html, flags=re.S))
    assert len(ids) == len(set(ids)) and {"live-sessions", "analytics-section", "terminal-overlay"} <= set(ids)
    packed = served(("/", {"Accept-Encoding": "gzip"}))
    assert packed[1]["Content-Encoding"] == "gzip" and "firstList({" in gzip.decompress(packed[2]).decode()


def test_a_page_does_not_wait_long_for_its_list(served, monkeypatch):
    monkeypatch.setattr(serve, "FIRST_LIST_SECS", 0.05)
    served.look["wait"] = 5
    assert "\nfirstList(null);\n" in served(("/", {}))[2].decode()


def test_a_file_is_kept_until_one_changes(served, monkeypatch, tmp_path):
    web = tmp_path / "web"
    shutil.copytree(webpage.WEB, web)
    monkeypatch.setattr(webpage, "WEB", str(web))
    build = webpage.build_id()
    page = served(("/", {}))[2].decode()
    assert f'src="/app/page.js?v={build}"' in page and f'href="/app/page.css?v={build}"' in page and f"/app/app.js?v={build}" in page
    named, plain, other = served((f"/app/page.js?v={build}", {}), ("/app/live.js", {}), ("/app/page.js?v=old", {}))
    assert "immutable" in named[1]["Cache-Control"] and "private" in named[1]["Cache-Control"]
    assert plain[1]["Cache-Control"] == other[1]["Cache-Control"] == "no-cache"
    assert served(("/app/live.js", {"If-None-Match": plain[1]["ETag"]}))[0] == 304
    with open(web / "tiled.js", "a") as f:
        f.write("\n// one more line\n")
    assert webpage.build_id() != build and webpage.build_id() in served(("/", {}))[2].decode()
    for name in sorted(os.listdir(web)):             # an open page hears of each change (live.js, heardBuild)
        build = webpage.build_id()
        with open(web / name, "a") as f:
            f.write("\n")
        assert webpage.build_id() != build, name
    assert served(("/app/page.js", {}))[2].endswith(b"") and b"// one more line" in served(("/app/page.js", {}))[2]
    data = served(("/analytics.js?v=v1", {}), ("/analytics.js?v=v0", {}))
    assert "immutable" in data[0][1]["Cache-Control"] and "no-store" in data[1][1]["Cache-Control"]


def test_every_encoding_gives_the_same_file(served, monkeypatch):
    monkeypatch.setattr(webpage, "_brotli", {})
    plain = served(("/vendor/marked.min.js", {}))[2]
    packed = served(("/vendor/marked.min.js", {"Accept-Encoding": "gzip"}))
    assert gzip.decompress(packed[2]) == plain and packed[1]["Vary"] == "Accept-Encoding"
    font = served(("/vendor/fonts/outfit-normal-latin.woff2", {"Accept-Encoding": "gzip, br"}))
    assert font[1]["Content-Type"] == "font/woff2" and "Content-Encoding" not in font[1]
    both = ("/vendor/marked.min.js", {"Accept-Encoding": "gzip, br"})
    assert served(both)[1]["Content-Encoding"] == "gzip"                      # brotli is not ready yet
    brotli = pytest.importorskip("brotli")
    webpage.pack_files()
    small = served(both)
    assert small[1]["Content-Encoding"] == "br" and brotli.decompress(small[2]) == plain and len(small[2]) < len(packed[2])


def test_nothing_outside_the_two_folders(served):
    for path in ("/app/%2e%2e/serve.py", "/app/..%2fserve.py", "/vendor/%2e%2e%2f%2e%2e/CLAUDE.md", "/app/none.js", "/app/", "/vendor/fonts"):
        assert served((path, {}))[0] == 404, path


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_first_view_needs_no_other_file(served):
    """The inline script alone draws the cards and keeps a tap for the code that comes later."""
    js = re.search(r"<script>(.*?)</script>", served(("/", {}))[2].decode(), re.S).group(1)
    source = webpage.read_web("list.js")
    assert not [t for t in re.findall(r"`[^`]*`", source) if re.search(r"^\s*//", t, re.M)]     # _small_js drops such lines
    run = """
const nodes = {}, taps = [];
const el = () => ({ children: [], dataset: {}, style: {}, textContent: '', classList: { toggle(c, on) { this[c] = on; } },
  addEventListener() {}, querySelectorAll: () => [], set innerHTML(h) { this.html = h; }, get innerHTML() { return this.html || ''; } });
const store = {};
globalThis.window = globalThis;
globalThis.localStorage = { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = v; } };
globalThis.document = { hidden: false, activeElement: null, getElementById: (i) => (nodes[i] = nodes[i] || el()), querySelectorAll: () => [],
  createElement: el, addEventListener: (ev, fn) => { if (ev === 'click') taps.push(fn); } };
""" + js + """
const html = nodes['live-sessions'].innerHTML;
const card = { getAttribute: () => "openTerminal('a')" }, star = { getAttribute: () => "toggleFav('a', event)" };
let stopped = 0;
const tap = (at) => taps[0]({ target: { closest: () => at }, preventDefault() { stopped++; }, stopPropagation() {} });
tap(star); const after = stopped; tap(card);
console.log(JSON.stringify({ html, badge: nodes['notif-badge'].textContent, count: nodes['live-count'].textContent, after, stopped, kept: earlyTap === card }));
process.exit(0);
"""
    r = subprocess.run(["node", "-e", run], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-1500:]
    out = json.loads(r.stdout)
    assert "Which one?" in out["html"] and "waiting 1m" in out["html"] and "<b>" not in out["html"]
    assert out["badge"] == "1 needs you" and out["count"] == "(1)"
    assert (out["after"], out["stopped"], out["kept"]) == (0, 1, True)
