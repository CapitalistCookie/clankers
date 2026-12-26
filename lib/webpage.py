"""The dashboard page and its files, as they go over the line.

The HTML has all that the session list needs: its style (first.css), its markup (list.html), its code
(list.js) and the cards as data. After that come one style file and one script, named by the build id, so
the browser keeps them until a file changes. The analytics come last: their data and app.js are two
scripts that live.js asks for.

  page(...)           the HTML for one build in two parts; the first list goes between them
  asset(root, name)   the bytes of /app/<name> or /vendor/<name>
  packed(...)         the same bytes in the encoding that the browser takes

There is no build step: the files are read when a page is asked for and again when one of them changes.
"""
import functools
import hashlib
import importlib.util
import json
import os
import pickle
import re
import subprocess
import sys
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
WEB, VENDOR = os.path.join(HERE, "web"), os.path.join(HERE, "vendor")
SCRIPTS = ("utils", "livewatch", "highlight", "reader", "sysmon", "tiled", "orch", "live", "keys", "onetab")    # the order counts
TYPES = {".js": "text/javascript", ".css": "text/css", ".html": "text/html", ".woff2": "font/woff2", ".md": "text/plain"}


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def read_web(name):
    return _read(os.path.join(WEB, name))


def state():
    """What changes when a file of the page changes."""
    return tuple((e.name, e.stat().st_mtime_ns, e.stat().st_size) for d in (WEB, VENDOR)
                 for e in sorted(os.scandir(d), key=lambda e: e.name) if e.is_file())


@functools.lru_cache(maxsize=2)
def _build(_files):
    script = "\n;".join(read_web(f"{n}.js") for n in SCRIPTS)
    style = _read(os.path.join(VENDOR, "fonts.css")) + read_web("app.css")
    digest = hashlib.sha256()
    page_only = [read_web(n) for n in ("first.css", "list.html", "list.js", "live.html", "foreign.js", "sw.js")] + [_read(os.path.join(HERE, "dashboard.py"))]
    for text in (script, style, read_web("app.js"), read_web("highlight-worker.js"), read_web("rich.js"), *page_only):
        digest.update(text.encode())
    return digest.hexdigest()[:12], {"page.js": script.encode(), "page.css": style.encode()}


def build_id():
    """The version of the page. An open page compares it with its own (live.js, heardBuild)."""
    return _build(state())[0]


def _small(css):
    return re.sub(r"\s*\n\s*", "\n", re.sub(r"/\*.*?\*/", "", css, flags=re.S)).strip()


def _small_js(js):
    """Without the lines that are only a comment (test_webpage.py: no text in list.js has such a line)."""
    return "\n".join(x for x in js.split("\n") if x.strip() and not x.lstrip().startswith("//"))


def script_data(value):
    """JSON that can stand in a <script> of a page."""
    return json.dumps(value, separators=(",", ":")).replace("<", "\\u003c")


def page(base, rest, analytics, about):
    """(before the first list, after it). `base`: the HTML of dashboard.py; `rest`: live.html and what goes
    with it; `analytics`: the URL of their data; `about`: the line in the header."""
    build = build_id()

    def put(old, new):
        nonlocal base
        if base.count(old) != 1:
            raise ValueError(f"the page has {base.count(old)} times {old!r}")
        base = base.replace(old, new)
    put('<link rel="stylesheet" href="/vendor/fonts.css">\n<link rel="stylesheet" href="/app/first.css">\n<link rel="stylesheet" href="/app/app.css">',
        f'<style>{_small(read_web("first.css"))}</style>')          # no preload: it would share the line with the list
    put('<div id="header-notif-slot" class="header-notif-slot"></div>',
        '<div id="header-notif-slot" class="header-notif-slot"><div class="notif-badge" id="notif-badge" onclick="openWaitingSession()" role="button" tabindex="0"></div></div>')
    put('<div class="header-meta" id="meta"></div>', f'<div class="header-meta" id="meta">{about}</div>')
    put('<div id="live-nav-slot" class="live-nav-slot"></div>\n<div id="live-slot" class="live-slot"></div>',
        f'{read_web("list.html")}<script>\nconst BUILD = "{build}";\n{_small_js(read_web("list.js"))}\nfirstList(@@list@@);\n</script>\n'
        f'<link rel="stylesheet" href="/app/page.css?v={build}">')
    put('<section id="analytics-section"', f'<section id="analytics-section" data-src="{analytics} /app/app.js?v={build}"')
    start, end = base.index("<script>\nconst D = "), base.index("</body>")
    base = f'{base[:start]}{rest}\n<script defer src="/app/page.js?v={build}"></script>\n{base[end:]}'
    return tuple(base.split("@@list@@"))


TITLE = "<title>CLANKER — Harness Dashboard</title>"


def foreign(before, left, idle):
    """The first part of the page for a device that is not the user's: web/foreign.js comes before each other script."""
    if before.count(TITLE) != 1:
        raise ValueError("the page has no title to replace")
    return before.replace(TITLE, f"<title>Dashboard</title>\n<script>\nconst FOREIGN = {script_data({'left': round(left), 'idle': idle})};\n"
                                 f"{_small_js(read_web('foreign.js'))}\n</script>")


def asset(root, name):
    """(bytes, type, key) of a file of the page, or None. The key changes when the bytes do."""
    if root == WEB and name in ("page.js", "page.css"):
        build, files = _build(state())
        return files[name], TYPES[os.path.splitext(name)[1]], build
    path = os.path.realpath(os.path.join(root, name))
    if not path.startswith(os.path.realpath(root) + os.sep) or not os.path.isfile(path):
        return None
    st = os.stat(path)
    with open(path, "rb") as f:
        return f.read(), TYPES.get(os.path.splitext(path)[1], "application/octet-stream"), f"{st.st_mtime_ns:x}-{st.st_size:x}"


_brotli = {}            # (folder, name, key) -> bytes


def pack_files():
    """Pack the files with brotli: a sixth smaller than gzip. A process of its own does it, because brotli
    leaves 6 MB in the process that it runs in. Until it is ready, and without brotli, a file goes out as gzip."""
    if importlib.util.find_spec("brotli"):
        r = subprocess.run([sys.executable, os.path.abspath(__file__)], capture_output=True, timeout=120, check=True)
        _brotli.clear()
        _brotli.update(pickle.loads(r.stdout))


@functools.lru_cache(maxsize=32)
def _gzip(root, name, key):
    return gzip(asset(root, name)[0])


def gzip(data):
    c = zlib.compressobj(6, zlib.DEFLATED, 31)
    return c.compress(data) + c.flush()


def packed(root, name, accept):
    """(bytes, type, key, encoding) of a file for a browser that takes the encodings `accept`, or None."""
    got = asset(root, name)
    if got is None:
        return None
    data, ctype, key = got
    if ctype.startswith("text/"):
        if "br" in accept and (root, name, key) in _brotli:
            return _brotli[root, name, key], ctype, key, "br"
        if "gzip" in accept:
            return _gzip(root, name, key), ctype, key, "gzip"
    return data, ctype, key, ""


class Stream:
    """One text in parts, as gzip or plain: the browser can read each part when it comes."""

    def __init__(self, accept):
        self.gz = zlib.compressobj(6, zlib.DEFLATED, 31) if "gzip" in accept else None

    def part(self, text, last=False):
        data = text.encode()
        return self.gz.compress(data) + self.gz.flush(zlib.Z_FINISH if last else zlib.Z_SYNC_FLUSH) if self.gz else data


if __name__ == "__main__":                          # pack_files
    import brotli
    os.nice(10)
    files = [(WEB, n) for n in ("page.js", "page.css", "app.js", "highlight-worker.js", "rich.js")] + [
        (VENDOR, n) for n in sorted(os.listdir(VENDOR)) if n.endswith((".js", ".css"))]
    sys.stdout.buffer.write(pickle.dumps({(root, n, key): brotli.compress(data) for root, n in files for data, _type, key in [asset(root, n)]}))
