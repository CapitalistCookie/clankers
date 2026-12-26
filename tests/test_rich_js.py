"""lib/web/rich.js: which text is a formula, and which characters of a terminal's screen are one.
The screens in fixtures/rich are how Claude Code 2.1.354 draws sample.md at 110 and at 48 columns."""
import json
import os
import re
import shutil
import subprocess

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
LIB = os.path.join(HERE, "..", "lib")
FIX = os.path.join(HERE, "fixtures", "rich")
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

START = """
const fs = require('fs'), lib = %s, fix = %s;
globalThis.ClankerUtils = require(lib + '/web/utils.js');
globalThis.katex = require(lib + '/vendor/katex.min.js');
globalThis.document = { createElement: () => ({ set innerHTML(h) { this.textContent = h.replace(/<[^>]*>/g, '').replace(/&[a-z#0-9]+;/g, ''); } }) };
const R = require(lib + '/web/rich.js');
const read = (f) => fs.readFileSync(fix + '/' + f, 'utf8');
const screen = (f) => read(f).replace(/\\x1b\\[[0-9;:]*m/g, '').replace(/\\x1b\\][^\\x07\\x1b]*(?:\\x07|\\x1b\\\\)/g, '').split('\\n');
const found = (rows, texts, width) => [...R.plan(rows, R.pieces(texts), width)].sort((a, b) => a[0] - b[0]).map(([r, x]) =>
  x.off ? 'off' : x.block ? 'block ' + x.n + ' ' + (x.block.math ? x.block.math.tex : 'table') : x.cuts.map(c => rows[r].slice(c.a, c.b)));
const out = {};
""" % (json.dumps(os.path.abspath(LIB)), json.dumps(FIX))


def run(body):
    r = subprocess.run(["node", "-e", START + body + "\nconsole.log(JSON.stringify(out));"], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.splitlines()[-1])


def test_a_formula_is_found_and_a_dollar_is_not():
    out = run(r"""
const math = (t) => R.split(t).math.map(m => (m.display ? 'D ' : 'i ') + m.tex);
out.yes = ['a $x_1$ b', '$$\nE = mc^2\n$$', 'so $$a+b$$ here', '\\(a+b\\)', '\\[ a \\]', '$n$', 'the $\\alpha$-level', '```math\nx^2\n```',
  '\\begin{align}a&=b\\end{align}', '| $\\gamma_v$ | b |', '($\\tau$)', '$\\{1, 2\\}$', '- $$x$$'].map(math);
out.no = ['it is $5 and $6', 'costs $5', '`$x$`', '```\n$x_1$\n```', '~~~sh\necho $a_b $c\n~~~', 'set $PATH and $HOME', '$HOME/$USER', 'US$ 5 or A$ 6',
  '\\$x\\$', 'for c in "$a\\" in {$b}) ;; i=$', 'a $ b $ c', '$x', '$$', '$a\n\nb$', '\\[not closed', 'echo "$(ls)" $x', '``a $x$ b``'].map(math);
const s = R.split('Take `$a$` and $a*b*c$ and [x](http://e/$b$).');
out.text = [s.text, s.math.length, s.math[0].raw];
""")
    assert out["yes"] == [["i x_1"], ["D E = mc^2"], ["i a+b"], ["i a+b"], ["D a"], ["i n"], ["i \\alpha"], ["D x^2"], ["D \\begin{align}a&=b\\end{align}"],
                          ["i \\gamma_v"], ["i \\tau"], ["i \\{1, 2\\}"], ["D x"]]
    assert out["no"] == [[]] * 17
    assert out["text"][0].startswith("Take `$a$` and \ue0000\ue001 and") and out["text"][2] == "$a*b*c$"


def test_every_formula_of_the_sample_is_one_that_katex_can_draw():
    out = run(r"""
const { math } = R.split(read('sample.md'));
out.n = math.length;
out.bad = math.filter(m => { try { return !katex.renderToString(m.tex, { displayMode: m.display, throwOnError: true, strict: false }); } catch (e) { return true; } });
""")
    assert out == {"n": 9, "bad": []}


@pytest.mark.parametrize("name", ["cc-110.ansi", "cc-48.ansi"])
def test_raw_source_is_found_on_the_screen_of_claude_code(name):
    """In a line, over two rows, in a table, alone on its rows; the code `$x$` and the two prices stay."""
    out = run("const rows = screen(%s); out.got = found(rows, [read('sample.md')]); out.rows = rows;" % json.dumps(name))
    flat = [t for x in out["got"] if isinstance(x, list) for t in x]
    blocks = [x for x in out["got"] if isinstance(x, str) and x != "off"]
    assert [b.split(" ", 2)[2][:6] for b in blocks] == ["U(a) =", "\\int_0"]
    assert out["got"].count("off") == sum(int(b.split()[1]) - 1 for b in blocks)
    joined = re.sub(r"\s", "", "".join(flat))
    for part in (r"$\sigma_{\text{BV}}(t_0)\to\hat{P}_{T_k}$", r"$$P(T_k\midx)\propto\hat{P}(T_k)\times\mathcal{L}(x\midT_k)$$", "(a_1+b_1)", r"$\gamma_v$", r"$\frac{a}{b}$",
                 "<sub>2</sub>", "<b>bold</b>", "<br>", "<summary>", "</details>", "[]", "[x]", "~~old~~", "[!NOTE]", "---"):
        assert part in joined, part
    assert not [t for t in flat if t.strip() in ("$x$", "$5", "$6.")]


def test_a_screen_without_its_transcript_does_not_change():
    out = run("""
const rows = ['  export PATH=$HOME/bin:$PATH  # $x$ <b>b</b> ~~no~~', '- [ ] a task of another text', '---'];
out.none = found(rows, []);
out.other = found(rows, ['A message with $y_1$ and <b>c</b>.']);
out.code = found(rows, ['It says `$x$`, `<b>b</b>` and `~~no~~`.']);
""")
    assert out == {"none": [], "other": [], "code": []}


def test_the_rows_of_agy_become_their_formula():
    out = run(r"""
const text = 'Take:\n\n$$U(a) = \\sum_{k=1}^{8} \\hat{P}(T_k \\mid x_{t_0}) \\cdot R(a, T_k)$$\n\nThe exit curve $a^*$ that wins, and the bipower $\\sigma_{\\text{BV}}(t_0)$ of the bar.';
const rows = ['  Take:', '', '            8', '    U(a) =  ∑  P\u0302⎛Tₖ | x  ⎞ · R(a, Tₖ)', '           k=1  ⎝      t₀⎠', '',
  '  The exit curve a^* that wins, and the bipower σ_BV(t₀) of the bar.', '  U and a and other words of a text k T'];
out.got = found(rows, [text]);
""")
    assert out["got"][0].startswith("block 3 U(a)") and out["got"][1:3] == ["off", "off"]
    assert out["got"][3] == ["σ_BV(t₀)", "a^*"] or out["got"][3] == ["a^*", "σ_BV(t₀)"]
    assert len(out["got"]) == 4


def test_a_table_wider_than_the_page_is_one_piece():
    out = run(r"""
const text = '| Layer | Verdict |\n|---|---|\n| Ticks | attention over the final seconds |\n| Fusion | masked |\n';
const rows = ['before', '┌────────┬──────────────────────┐', '│ Layer  │ Verdict              │', '├────────┼──────────────────────┤',
  '│ Ticks  │ attention over the   │', '│        │ final seconds        │', '├────────┼──────────────────────┤', '│ Fusion │ masked               │', '└────────┴──────────────────────┘', 'after'];
const open = ['  Layer  │ Verdict', ' ────────┼─────────────────────────────────', '  Ticks  │ attention over the final seconds', '  Fusion │ masked', '', 'after'];
out.phone = found(rows, [text], 24); out.desktop = found(rows, [text], 120); out.open = found(open, [text], 24); out.other = found(rows, ['| a | b |\n|---|---|\n| c | d |'], 24);
""")
    assert out["phone"] == ["block 8 table"] + ["off"] * 7
    assert out["open"] == ["block 4 table"] + ["off"] * 3
    assert out["desktop"] == out["other"] == []


def test_the_visible_rows_of_a_long_table():
    out = run(r"""
const line = (i) => '| Layer ' + i + ' ' + 'abcdefghij'[i].repeat(5) + ' | the verdict of number ' + i + ' says ' + 'klmnopqrst'[i].repeat(9) + ' |';
const text = 'Look:\n\n| Name | What |\n|---|---|\n' + [...Array(10).keys()].map(line).join('\n') + '\n\nEnd.';
const rule = '├───────────────┼──────────────────────────────────────┤';
const rows = ['│ of the first  │ that is cut                          │'];
[6, 7, 8].forEach(i => rows.push(rule, '│ Layer ' + i + '       │ the verdict of number ' + i + '              │', '│ ' + 'abcdefghij'[i].repeat(5) + '         │ says ' + 'klmnopqrst'[i].repeat(9) + '                       │'));
rows.push(rule.replace(/[├┼┤]/g, c => ({ '├': '└', '┼': '┴', '┤': '┘' })[c]), 'End.');
const p = R.plan(rows, R.pieces([text]), 30);
out.n = p.get(0).n; out.table = p.get(0).block.table;
""")
    assert out["n"] == 11
    names = re.findall(r"Layer \d", out["table"])
    assert out["table"].startswith("| Name | What |\n|---|---|\n") and names == ["Layer 6", "Layer 7", "Layer 8"]


def test_a_terminal_asks_only_when_a_row_looks_raw():
    out = run(r"""
const raw = (t) => ClankerUtils.RAW.test(t);
out.yes = ['so $\\alpha$', 'a $x$ b', '$$', 'H<sub>2</sub>O', '~~old~~', '- [ ] task', '⎛Tₖ⎞', '\\frac{a}{b}'].map(raw);
out.no = ['it costs $5 and $6', 'plain words', 'Opus 5.6 | ctx:41% | 5h:12%', '────────', 'C:\\new', 'a < b > c', 'list[0] [y/n]'].map(raw);
""")
    assert all(out["yes"]) and not any(out["no"])


def test_the_files_of_katex_and_the_fonts_are_there():
    css = open(os.path.join(LIB, "vendor", "katex.min.css")).read() + open(os.path.join(LIB, "vendor", "fonts.css")).read()
    names = set(re.findall(r"fonts/([\w-]+\.woff2)", css))
    assert len([n for n in names if n.startswith("KaTeX_")]) == 20 and {"julia-mono-symbols.woff2", "julia-mono-math.woff2", "julia-mono-more.woff2"} <= names
    assert names <= set(os.listdir(os.path.join(LIB, "vendor", "fonts")))
    assert not re.search(r"url\((?!/vendor/fonts/|fonts/)", css)
