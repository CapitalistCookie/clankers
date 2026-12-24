"""The colours of Chat: lib/web/highlight.js with the vendored highlighter, lib/palette.py and app.css.
What needs a layout (no jump, near the screen, the marks of the search) is walked in a real browser."""
import json
import os
import re
import shutil
import subprocess
import sys

import pytest

_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(_ROOT, "lib"))

import palette  # noqa: E402

node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def _js(body):
    src = r"""
const fs = require('fs'), vm = require('vm'), root = %s + '/lib/';
const passed = [];
const sandbox = { console, DOMPurify: { sanitize: (h) => { passed.push(h); return h; } } };
sandbox.window = sandbox; vm.createContext(sandbox);
const load = (f) => vm.runInContext(fs.readFileSync(root + f, 'utf8'), sandbox);
load('web/highlight.js');
const C = sandbox.ChatColours;
const check = (name, ok) => { if (!ok) { console.error('FAIL ' + name); process.exitCode = 1; } };
const plain = (h) => h.replace(/<[^>]*>/g, '').replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"').replace(/&#x27;/g, "'").replace(/&amp;/g, '&');
""" % json.dumps(os.path.abspath(_ROOT)) + body
    r = subprocess.run(["node", "-e", src], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr


@node
def test_every_language_and_no_text_is_lost_or_becomes_markup():
    _js(r"""
    check('no highlighter: plain', C.html('x = 1', 'python') === '');
    load('vendor/highlight.min.js'); vm.runInContext('window.hljs = hljs', sandbox);
    const NAMES = 'python py js ts tsx json jsonl yaml yml toml bash sh shell diff patch html css sql rust rs go c cpp h markdown md dockerfile ini conf'.split(' ');
    const HOSTILE = '<img src=x onerror="a()"><script>b()</script>\n</code></pre><svg onload=c()>\n+"\'&lt;b&gt; /* </span> */ # </span>\n-`${x}` ```\n';
    for (const n of NAMES) {
      const lang = C.known(n);
      check(n + ' is known', lang);
      for (const h of [C.html(HOSTILE, lang), C.diffRows(HOSTILE), C.numbered('1\t' + HOSTILE.replace(/\n/g, '\n2\t'), lang), C.lines(C.html(HOSTILE, lang)).join('\n')]) {
        check(n + ' only spans', h.replace(/<span class="[\w -]*">|<\/span>/g, '').indexOf('<') < 0);
        check(n + ' spans are closed', h.split('<span').length === h.split('</span>').length);
      }
      check(n + ' same text', plain(C.html(HOSTILE, lang)) === HOSTILE && plain(C.lines(C.html(HOSTILE, lang)).join('\n')) === HOSTILE);
      check(n + ' each line closes its spans', C.lines(C.html(HOSTILE, lang)).every(l => l.split('<span').length === l.split('</span>').length));
    }
    check('all of it went through DOMPurify', passed.length >= NAMES.length * 5);
    check('an unknown or hostile language is none', ['nosuchlang', '', 'js"onx="', '__proto__', 'constructor'].every(n => !C.known(n)));
    check('a long block stays plain', C.html('x'.repeat(C.SIZE_MAX + 1), 'python') === '');
    sandbox.DOMPurify = null;
    check('no DOMPurify: plain', C.html('x = 1', 'python') === '');
    """)


@node
def test_a_file_by_its_name_and_text_without_a_language_only_when_it_is_certain():
    _js(r"""
    load('vendor/highlight.min.js'); vm.runInContext('window.hljs = hljs', sandbox);
    const of = { '/a/b.py': 'py', 'x/Dockerfile': 'dockerfile', 'a.service': 'ini', '.bashrc': 'bash', 'a.jsonl': 'json', 'LICENSE': '', 'a.xyz': '' };
    for (const [p, l] of Object.entries(of)) check(p, C.ofPath(p) === l);
    const guess = [['{"a": [1]}', 'json'], ['diff --git a/x b/x\n', 'diff'], ['commit 1\n\n@@ -1,2 +1,3 @@ f\n a', 'diff'], ['#!/bin/sh\nls', 'bash'],
      ['$ ls -la', 'shell'], ['import os\ndef f(a):\n    return a', 'python'],
      ['[INFO] started', ''], ['- a list\n- of things', ''], ['a --> b\nclass of today', ''], ['--- a line ---', ''], ['12 passed in 3 s', '']];
    for (const [t, l] of guess) check('guess ' + JSON.stringify(t) + ' gave ' + C.guess(t), C.guess(t) === l);
    """)


@node
def test_a_diff_and_a_numbered_file_keep_their_text():
    _js(r"""
    load('vendor/highlight.min.js'); vm.runInContext('window.hljs = hljs', sandbox);
    const d = '--- a/x\n+++ b/x\n@@ -1,2 +1,2 @@\n same\n-old\n+new <b>\n\n';
    const h = C.diffRows(d);
    check('same text', plain(h) === d);
    check('one green row, one red row', h.split('d-add').length === 2 && h.split('d-del').length === 2);
    const f = '9\tdef f():\n10\t    `two\n11\tlines`\n\n<system-reminder>x'.replace(/`/g, '"'.repeat(3));
    const n = C.numbered(f, 'python');
    check('numbers are apart from the code', plain(n) === f && n.includes('<span class="d-no">10\t</span>') && n.includes('hljs-keyword'));
    """)


@node
def test_paths_in_text():
    _js(r"""
    const of = (t) => C.pathsIn(t).map(([a, b]) => t.slice(a, b));
    const same = (t, ...want) => check(t + ' gave ' + of(t), JSON.stringify(of(t)) === JSON.stringify(want));
    same('see lib/web/app.css:12, and (~/x/y.md).', 'lib/web/app.css:12', '~/x/y.md');
    same('/ssd/a/b/ and ./run and STATUS.md.', '/ssd/a/b/', './run', 'STATUS.md');
    same('and/or, 24/7, 1/2.5, Node.js, e.g. this, v1.2.3, /ship it, a file.python');
    const t0 = Date.now();
    of('a'.repeat(20000) + ' ' + 'a/'.repeat(10000) + ' ' + 'a.'.repeat(10000));
    check('no slow pattern', Date.now() - t0 < 1000);
    """)


def _lum(h):
    c = [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    c = [v / 12.92 if v <= .03928 else ((v + .055) / 1.055) ** 2.4 for v in c]
    return .2126 * c[0] + .7152 * c[1] + .0722 * c[2]


def _contrast(a, b):
    a, b = sorted((_lum(a), _lum(b)))
    return (b + .05) / (a + .05)


def test_the_palette_is_the_only_place_with_a_colour():
    with open(os.path.join(_ROOT, "lib", "web", "app.css"), encoding="utf-8") as f:
        css = f.read().split("─── web-highlight")[1]
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b(?![^{]*\{)|rgba?\(", css)
    used = {n.replace("-", "_") for n in re.findall(r"var\(--pal-([a-z0-9-]+)\)", css)}
    assert used and used <= set(palette._NEED), "read() must ask for every colour that the page uses"
    for name in ("highlight.js", "reader.js"):
        with open(os.path.join(_ROOT, "lib", "web", name), encoding="utf-8") as f:
            assert not re.search(r"['\"]#[0-9a-fA-F]{6}", f.read()), name


def test_text_is_easy_to_read():
    p = palette.read(palette.HERE)
    c = {**p["accents"], **p["greys"], **p["backgrounds"]}
    assert _contrast(c["text"], c["bg0"]) > 12
    for ground in ("bg0", "bg_dim"):
        for name in ("text", "text_bright", "fg0", "grey2", *p["accents"]):
            assert _contrast(c[name], c[ground]) >= 4.5, (name, ground)
    assert _contrast(c["grey1"], c["bg_dim"]) >= 4.5            # comments
    for ground in ("bg_diff_green", "bg_diff_red"):
        assert _contrast(c["text"], c[ground]) >= 7


def test_another_palette_and_a_bad_one(tmp_path, monkeypatch, caplog):
    import serve
    here = palette.css()
    assert here.startswith(":root{--pal-") and "--ansi-15:#" in here and "--ansi-background:#" in here
    assert here in serve._live_features_html()
    p = palette.read(palette.HERE)
    long = {g: {k: {"hex": v, "what": "a note"} for k, v in p[g].items()} for g in ("accents", "greys", "backgrounds")}
    long["accents"]["red"]["hex"] = "#FF0000"
    long["ansi16"] = dict(p["ansi16"], colors=[{"index": i, "hex": v} for i, v in enumerate(p["ansi16"]["colors"])])
    own = tmp_path / "p.json"
    own.write_text(json.dumps(long))
    monkeypatch.setenv("CLANKER_PALETTE", str(own))
    assert "--pal-red:#FF0000;" in palette.css()
    for bad in ('red;}</style><script>', None):
        long["accents"]["red"]["hex"] = bad
        own.write_text(json.dumps(long))
        assert palette.css() == here and "is not used" in caplog.text
    r = subprocess.run([sys.executable, os.path.join(_ROOT, "lib", "palette.py"), str(own)], capture_output=True, text=True)
    assert r.returncode == 1 and "pal-red" in r.stderr
