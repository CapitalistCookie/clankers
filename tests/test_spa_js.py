"""Syntax gate for the dashboard SPA's JavaScript.

The SPA's JS used to be inline JS assembled inside Python strings — a class of
bug (Python consuming a backslash and splitting a JS regex literal) shipped
invisibly unless the REAL rendered page was checked. The JS now lives in real
files under lib/web/ (served at /app/), so we node --check those directly. We
also re-check whatever inline <script> blocks survive in the rendered page —
which, post-extraction, must be ONLY the dynamic data bootstrap. Caught a live
bug on 2026-07-19.
"""

import glob
import os
import re
import shutil
import subprocess
import sys
import tempfile

import pytest

# Import-time isolation dance (see test_webauth.py / test_serve_state.py):
# serve pulls in webauth, which captures CLANKER_DATA at import.
_OLD_DATA = os.environ.get("CLANKER_DATA")
os.environ["CLANKER_DATA"] = tempfile.mkdtemp(prefix="clk-spajs-test-")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
from dashboard import _build_html  # noqa: E402
import serve  # noqa: E402

if _OLD_DATA is None:
    os.environ.pop("CLANKER_DATA", None)
else:
    os.environ["CLANKER_DATA"] = _OLD_DATA

_WEB = os.path.join(os.path.dirname(__file__), "..", "lib", "web")


def _node_check(source, label):
    with tempfile.NamedTemporaryFile(
            "w", suffix=f"-{label}.js", delete=False) as f:
        f.write(source)
        path = f.name
    try:
        r = subprocess.run(["node", "--check", path],
                           capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, f"{label} fails node --check:\n{r.stderr[:800]}"
    finally:
        os.unlink(path)


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_all_inline_scripts_parse():
    # 1) The extracted SPA files (lib/web/*.js), syntax-checked directly.
    web_js = sorted(glob.glob(os.path.join(_WEB, "*.js")))
    assert web_js, "no lib/web/*.js files found — extraction missing?"
    for path in web_js:
        with open(path) as f:
            _node_check(f.read(), os.path.basename(path))

    # 2) Whatever inline <script> blocks survive in the rendered page. After the
    #    extraction that must be ONLY the data bootstrap (const D = {...}); the
    #    rest is now loaded via <script defer src="/app/..."> (which carry a src=
    #    attribute and so don't match the bare-<script> regex below).
    html = _build_html("{}").replace(
        "</body>", serve._live_features_html() + "\n</body>")
    blocks = re.findall(r"<script>(.*?)</script>", html, re.S)
    assert len(blocks) == 1, (
        f"expected exactly one inline <script> (the data bootstrap), got "
        f"{len(blocks)} — did inline JS creep back in?")
    assert blocks[0].strip().startswith("const D ="), (
        f"the lone inline script should be the data bootstrap, got: "
        f"{blocks[0].strip()[:80]!r}")
    _node_check(blocks[0], "inline-bootstrap")


def test_self_hosted_fonts_and_lazy_vendor_assets():
    base = _build_html("{}")
    assert "/vendor/fonts.css" in base
    assert "fonts.googleapis.com" not in base
    assert 'id="live-slot"' in base

    live_html_path = os.path.join(_WEB, "live.html")
    assert os.path.isfile(live_html_path), "lib/web/live.html missing"
    with open(live_html_path, encoding="utf-8") as f:
        live_html = f.read()

    # Zero inline <script> tags in live.html (every <script> must carry src= and empty body)
    assert not re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", live_html)
    bodies = re.findall(r"<script[^>]*>(.*?)</script>", live_html, re.S)
    assert all(not b.strip() for b in bodies)

    # Lazy-loaded vendor assets must NOT be eagerly referenced
    assert "/vendor/xterm.min.css" not in live_html
    assert "/vendor/marked.min.js" not in live_html
    assert "/vendor/purify.min.js" not in live_html

    # Exact modular load order
    expected = [
        "/app/utils.js",
        "/app/livewatch.js",
        "/app/reader.js",
        "/app/sysmon.js",
        "/app/tiled.js",
        "/app/orch.js",
        "/app/live.js",
    ]
    positions = [live_html.index(src) for src in expected]
    assert positions == sorted(positions), f"wrong script order in live.html: {expected}"

    # No tofu emojis in live.html
    for emoji in ("\U0001f4d6", "\U0001f5a5", "\U0001f50d", "\u25a4"):
        assert emoji not in live_html, f"tofu emoji {emoji!r} found in live.html"


def test_css_regressions():
    with open(os.path.join(_WEB, "app.css"), encoding="utf-8") as f:
        css = f.read()

    # Only ONE .terminal-input-capture rule (no duplicate left: -9999px override)
    assert len(re.findall(r"\.terminal-input-capture\s*\{", css)) == 1
    assert "left: -9999px" not in css

    # No global table min-width blowout — scoped to .table-wrap table
    assert not re.search(r"(?<!\.table-wrap )\btable\s*\{[^}]*min-width\s*:\s*460px", css)
    assert re.search(r"\.table-wrap\s+table\s*\{[^}]*min-width\s*:\s*460px", css)

    # Noise overlay never sits above modals/WebGL terminals at z-index: 9999
    assert "z-index: 9999" not in css
    assert "body.overlay-open::before" in css

    # Mobile iOS anti-zoom 16px rule covers all text/select inputs
    for sel in (".compose-bar textarea", ".reader-search .rs-input", "#sm-filter",
                ".newsess-box select", ".orch-form input[type=text]", ".live-search"):
        assert sel in css, f"missing iOS anti-zoom selector {sel}"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_app_js_honest_range_filtering_and_delta_polarity():
    """Verify app.js aggregates D.daily_rollups honestly across 7d/30d, applies
    correct KPI delta polarity, shows initial sort arrow, and escapes HTML."""
    import json

    app_js = os.path.abspath(os.path.join(_WEB, "app.js"))
    script = r"""
const fs = require('fs');
const vm = require('vm');

function makeEl(id) {
  return {
    id: id || '', innerHTML: '', textContent: '', style: {}, dataset: {},
    attrs: {},
    classList: {
      _s: new Set(),
      add(c) { this._s.add(c); },
      remove(c) { this._s.delete(c); },
      toggle(c, on) { on ? this._s.add(c) : this._s.delete(c); },
      contains(c) { return this._s.has(c); },
    },
    setAttribute(k, v) { this.attrs[k] = v; },
    getAttribute(k) { return this.attrs[k]; },
  };
}

const els = {};
const headerThs = ['name', 'archetype', 'sessions', 'error_rate', 'hours', 'cost'].map(col => {
  const th = makeEl('th-' + col);
  th.dataset = { col, label: col.toUpperCase() };
  return th;
});
const filterBtns = [7, 14, 30, 90].map(d => {
  const b = makeEl('fb-' + d);
  b.textContent = d + 'd';
  return b;
});

const D = {
  generated_at: '2026-12-18T12:00:00Z',
  summary: { total_sessions: 30, total_hours: 30, total_errors: 15, total_cost: 300, total_tokens_m: 60, projects: 2, deltas: {} },
  projects: [
    { name: 'alpha', archetype: 'python', sessions: 20, errors: 10, error_rate: 0.5, hours: 20, cost: 200, tokens_m: 40 },
    { name: 'beta<img src=x>', archetype: 'web', sessions: 10, errors: 5, error_rate: 0.5, hours: 10, cost: 100, tokens_m: 20 },
  ],
  proposals: [{ id: '1', project: 'alpha', type: 'hook', description: '<script>xss</script>', status: 'pending', timestamp: '2026-12-18' }],
  recent_sessions: [
    { date: '2026-12-18T10:00', project: 'alpha', duration_m: 30, errors: 1, outcome: 'ok' },
    { date: '2026-11-25T10:00', project: 'alpha', duration_m: 30, errors: 1, outcome: 'ok' },
  ],
  wiki: { total_articles: 2, total_words: 500, sections: {} },
  daily_rollups: [
    // Prior 7d window (2026-12-05 .. 2026-12-11)
    {
      date: '2026-12-08', sessions: 2, hours: 2.0, errors: 10, cost: 20.0, tokens_m: 4.0,
      tools: { Bash: 10 }, by_hour: { '9': 2 }, token_types: { input: 4000000 }, versions: { 'v1': 2 },
      projects: {
        alpha: { sessions: 2, hours: 2.0, errors: 10, cost: 20.0, tokens_m: 4.0, tools: { Bash: 10 }, by_hour: { '9': 2 }, token_types: { input: 4000000 } },
      },
    },
    // Current 7d window (2026-12-12 .. 2026-12-18): sessions UP (+100%), errors DOWN (-50%)
    {
      date: '2026-12-16', sessions: 4, hours: 4.0, errors: 5, cost: 50.0, tokens_m: 12.0,
      tools: { Read: 40 }, by_hour: { '14': 4 }, token_types: { input: 12000000 }, versions: { 'v2': 4 },
      projects: {
        alpha: { sessions: 3, hours: 3.0, errors: 3, cost: 35.0, tokens_m: 9.0, tools: { Read: 30 }, by_hour: { '14': 3 }, token_types: { input: 9000000 } },
        'beta<img src=x>': { sessions: 1, hours: 1.0, errors: 2, cost: 15.0, tokens_m: 3.0, tools: { Read: 10 }, by_hour: { '14': 1 }, token_types: { input: 3000000 } },
      },
    },
  ],
};

const sandbox = {
  D, console, Math, Date, Object, Array, String, Number, Set, parseInt, isNaN,
  setTimeout: () => 0, requestAnimationFrame: () => 0,
  document: {
    getElementById: (id) => (els[id] = els[id] || makeEl(id)),
    querySelectorAll: (sel) => {
      if (sel === '#project-header th') return headerThs;
      if (sel === '.filter-btn') return filterBtns;
      return [];
    },
  },
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(APP_JS, 'utf8'), sandbox, { filename: 'app.js' });

const checks = [];
const ok = (name, cond) => checks.push({ name, ok: !!cond });

// Initial load (30d): includes both 2026-12-08 and 2026-12-16 -> 6 sessions, $70 cost
ok('30d stats sum both days', els.stats.innerHTML.includes('$70') && els.stats.innerHTML.includes('>6<'));
ok('initial sort arrow on cost column', headerThs.find(t => t.dataset.col === 'cost').textContent.includes('\u25BE'));
ok('XSS escaped in proposals', !els.proposals.innerHTML.includes('<script>xss') && els.proposals.innerHTML.includes('&lt;script&gt;xss'));
ok('XSS escaped in projects', !els.projects.innerHTML.includes('<img src=x>') && els.projects.innerHTML.includes('&lt;img src=x&gt;'));

// Switch to 7d: only 2026-12-16 -> 4 sessions, $50 cost, 12M tokens, prior 7d = 2 sessions / 10 errors
sandbox.setDateRange(7);
ok('7d stats reflect only 7d window', els.stats.innerHTML.includes('$50') && els.stats.innerHTML.includes('12M'));
ok('7d tools exclude older Bash-only day', els.tools.innerHTML.includes('Read') && !els.tools.innerHTML.includes('Bash'));
ok('7d recent excludes Nov session', els.recent.innerHTML.includes('12-18') && !els.recent.innerHTML.includes('11-25'));
// Rising sessions (+100%) must be neutral delta-info (NOT delta-bad red), falling errors (-50%) must be delta-good
ok('rising sessions uses neutral delta-info', els.stats.innerHTML.includes('delta-info">+100% vs prior 7d'));
ok('falling errors uses positive delta-good', els.stats.innerHTML.includes('delta-good">-50% vs prior 7d'));

// Filter by project 'alpha' inside 7d -> 3 sessions, $35 cost, 9M tokens (NOT 0M!)
sandbox.setProject('alpha');
ok('filtered project keeps real tokens_m (9M) and cost ($35)', els.stats.innerHTML.includes('$35') && els.stats.innerHTML.includes('9M'));

const failed = checks.filter(c => !c.ok);
console.log(JSON.stringify({ total: checks.length, failed: failed.map(f => f.name) }));
process.exit(failed.length ? 1 : 0);
""".replace("APP_JS", json.dumps(app_js))

    with tempfile.NamedTemporaryFile("w", suffix="-appjs-test.js", delete=False) as f:
        f.write(script)
        path = f.name
    try:
        r = subprocess.run(["node", path], capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, f"app.js assertions failed: {r.stdout}\n{r.stderr[:1200]}"
        out = json.loads(r.stdout.strip().splitlines()[-1])
        assert out["total"] == 10 and not out["failed"]
    finally:
        os.unlink(path)

