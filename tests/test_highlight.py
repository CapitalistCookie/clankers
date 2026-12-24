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
const context = () => { const s = { console }; s.window = s.self = s; return vm.createContext(s); };
const sandbox = context();
const load = (f, s) => vm.runInContext(fs.readFileSync(root + f, 'utf8'), s || sandbox);
load('web/highlight.js'); load('web/highlight-worker.js');
const C = { ...sandbox.ChatColours, ...sandbox.ColourWorker };
const check = (name, ok) => { if (!ok) { console.error('FAIL ' + name); process.exitCode = 1; } };
// [[text, colour], ...] of runs [from, to, colour, ...]
const words = (t, r) => Array.from({ length: r.length / 3 }, (_, i) => [t.slice(r[3 * i], r[3 * i + 1]), C.COLOURS[C.shade(r[3 * i + 2], '')]]);
const has = (t, r, word, colour) => words(t, r).some(([w, c]) => w === word && c === colour);
""" % json.dumps(os.path.abspath(_ROOT)) + body
    r = subprocess.run(["node", "-e", src], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr


@node
def test_every_language_has_the_colours_of_its_parts():
    """The runs are those of the HTML that highlight.js itself makes: the innermost part with a colour."""
    _js(r"""
    check('no highlighter: plain', C.runs('x = 1', 'python') === null);
    load('vendor/highlight.min.js'); vm.runInContext('window.hljs = hljs', sandbox);
    const other = context();
    load('vendor/highlight.min.js', other); const plain = vm.runInContext('hljs', other);
    const COLOUR = {};
    Object.entries({ red: 'keyword doctag selector-tag template-tag deletion', orange: 'operator tag name section selector-pseudo property attribute',
      yellow: 'type class attr built_in selector-class selector-id', green: 'title addition', aqua: 'string regexp code link',
      blue: 'variable template-variable bullet', purple: 'number literal symbol meta char', grey1: 'comment quote' })
      .forEach(([c, names]) => names.split(' ').forEach(n => { COLOUR[n] = c; }));
    const un = (h) => h.replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"').replace(/&#x27;/g, "'").replace(/&amp;/g, '&');
    function ofHtml(html) {                         // the colour of each character
      const open = [['', '']], out = [];
      html.split(/(<span class="[^"]*">|<\/span>)/).forEach(p => {
        const m = /^<span class="(?:hljs-)?([\w-]*)/.exec(p), up = open[open.length - 1];
        if (m) open.push([m[1], m[1] === 'keyword' && open.some(o => o[0] === 'meta') ? 'purple' : COLOUR[m[1]] || up[1]]);
        else if (p === '</span>') open.pop();
        else for (const c of un(p)) out.push(up[1]);
      });
      return out;
    }
    const NAMES = 'python py js ts tsx json jsonl yaml yml toml bash sh shell diff patch html css sql rust rs go c cpp h markdown md dockerfile ini conf'.split(' ');
    const TEXTS = ['<img src=x onerror="a()"><script>b(1)</script>\n</code></pre><svg onload=c()>\n+"\'&lt;b&gt; /* </span> */ # </span>\n-`${x}` ```\n',
      '#!/bin/sh\n#include <a.h>\n@cache\ndef f(a: int = 3) -> str:  # TODO: x\n  return f"{a!r} b" + r\'\\d\'\n<style>.a > b { color: #fff }</style>\n',
      '# T\n\n```js\nconst a = `x ${b + 1}`; // no\n```\n- [x](http://a.b) **b**\nkey: "v" # c\nFROM a AS b\nRUN set -e && echo $A\n', ''];
    let coloured = 0;
    for (const n of NAMES) for (const t of TEXTS) {
      const lang = C.known(n), r = C.runs(t, lang), have = Array.from([...t], () => '');
      check(n + ' is known', lang);
      let end = 0;
      for (let i = 0; i < r.length; i += 3) {
        check(n + ' in order and in the text', r[i] >= end && r[i + 1] > r[i] && r[i + 1] <= t.length);
        end = r[i + 1];
        for (let k = r[i]; k < end; k++) { have[k] = C.COLOURS[C.shade(r[i + 2], '')]; coloured++; }
      }
      check(n + ' same colours', have.join() === ofHtml(plain.highlight(t, { language: lang, ignoreIllegals: true }).value).join());
    }
    check('there are some', coloured > 3000);
    check('an unknown or hostile language is none', ['nosuchlang', '', 'js"onx="', '__proto__', 'constructor'].every(n => !C.known(n)));
    check('a long block stays plain', C.runs('x'.repeat(C.SIZE_MAX + 1), 'python') === null);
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
    const d = '--- a/x\n+++ b/x\n@@ -1,2 +1,2 @@\n same\n-old\n+new <b>\n\n', r = C.diffRuns(d);
    check('a red row, a green row, a grey head', has(d, r, '-old', 'red') && has(d, r, '+new <b>', 'green') && has(d, r, '--- a/x', 'grey1'));
    const f = '9\tdef f():\n10\t    `two\n11\tlines`\n\n<system-reminder>x'.replace(/`/g, '"'.repeat(3));
    const n = C.numbered(f, 'python');
    check('numbers are apart from the code', has(f, n, '10\t', 'grey1') && has(f, n, '11\t', 'grey1') && has(f, n, 'def', 'red'));
    check('a text of two lines is one', has(f, n, '`two'.replace('`', '"'.repeat(3)), 'aqua') && has(f, n, 'lines' + '"'.repeat(3), 'aqua'));
    const at = C.byLine([1, 9, 5, 10, 11, 6], ['abc', '', 'defgh', 'i']);
    check('by line', JSON.stringify(at) === '[[1,3,5],[],[0,4,5],[]]' || console.error(JSON.stringify(at)));
    check('red on green is orange, a comment in a row is brighter', C.COLOURS[C.shade(C.runs('if', 'python')[2], 'd-add')] === 'orange'
      && C.COLOURS[C.shade(8, 'd-del')] === 'grey2' && C.COLOURS[C.shade(8, '')] === 'grey1');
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
    assert here in serve._page_shell()[1]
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
