"""Sign-in, sign-out, and "this is not my device" (lib/signin.py, the /auth/ pages of serve.py, the proxied sites, web/foreign.js)."""
import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import types
from urllib.parse import urlsplit

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

# Import-time isolation dance (see test_webauth.py / test_serve_state.py).
_OLD_DATA = os.environ.get("CLANKER_DATA")
os.environ["CLANKER_DATA"] = tempfile.mkdtemp(prefix="clk-signin-test-")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import pingledger  # noqa: E402
import serve  # noqa: E402
import signin  # noqa: E402
import vhost_proxy  # noqa: E402
import webauth  # noqa: E402
import webpage  # noqa: E402

if _OLD_DATA is None:
    os.environ.pop("CLANKER_DATA", None)
else:
    os.environ["CLANKER_DATA"] = _OLD_DATA
CLOCK = types.SimpleNamespace(ahead=0)
KEY = "k" * 64


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    CLOCK.ahead = 0
    monkeypatch.setattr(signin, "time", types.SimpleNamespace(time=lambda: time.time() + CLOCK.ahead))
    monkeypatch.setenv("CLANKER_DATA", str(tmp_path))
    monkeypatch.setenv("CLANKER_COOKIE_SECRET", KEY)
    for d in (signin.ended, signin.before, signin._seen, vhost_proxy._SSO_TICKETS):
        d.clear()
    yield tmp_path / ".signed-out.json"
    for d in (signin.ended, signin.before, signin._seen):
        d.clear()


def signed(payload):
    return base64.urlsafe_b64encode(f"{payload}:{hmac.new(KEY.encode(), payload.encode(), hashlib.sha256).hexdigest()}".encode()).decode()


def test_a_cookie_from_before_this_change_is_good_and_a_setup_token_never_is():
    soon = int(time.time()) + 3600
    assert signin.read(KEY, signed(f"alice:{soon}")).user == "alice"
    assert signin.read(KEY, signed(f"alice:{int(time.time()) - 1}")) is None
    assert signin.read(KEY, serve._sign_setup("alice")) is None          # it needs only the password
    assert signin.read(KEY, signin.make("other", "alice")) is None and signin.read(KEY, "") is None
    s = signin.read(KEY, signin.make(KEY, "a:b"))
    assert s.user == "a:b" and not s.foreign and 6.9 * 86400 < s.until - time.time() <= signin.OWN


def test_a_signed_out_cookie_stays_dead_after_a_restart(fresh):
    a, b, old = signin.make(KEY, "alice"), signin.make(KEY, "alice"), signed(f"alice:{int(time.time()) + 3600}")
    for cookie in (a, old):
        signin.end(signin.read(KEY, cookie), str(fresh))
    assert fresh.stat().st_mode & 0o777 == 0o600
    signin.ended.clear()
    signin.load(str(fresh))
    assert signin.read(KEY, a) is None and signin.read(KEY, old) is None and signin.read(KEY, b)
    # other characters for the same bytes are no way around the list
    assert signin.read(KEY, a[:8] + "\n" + a[8:]) is None
    bob = signin.make(KEY, "bob")
    signin.end_others(signin.read(KEY, b), str(fresh))
    signin.before.clear()
    signin.load(str(fresh))
    assert signin.read(KEY, b) is None and signin.read(KEY, bob) and signin.read(KEY, signin.make(KEY, "alice"))
    CLOCK.ahead = signin.OWN + 10
    signin._save(str(fresh))
    assert json.loads(fresh.read_text()) == {"ended": {}, "before": {}}


def test_a_foreign_sign_in_ends_without_use_and_after_an_hour():
    c = signin.make(KEY, "alice", foreign=True)
    for CLOCK.ahead in (500, 1000, 1500):
        assert signin.read(KEY, c)
    CLOCK.ahead = 1500 + signin.FOREIGN_IDLE + 5
    assert signin.read(KEY, c) is None and signin.read(KEY, c) is None
    c = signin.make(KEY, "alice", foreign=True)
    t = CLOCK.ahead
    for m in range(5, 60, 5):
        CLOCK.ahead = t + m * 60
        assert signin.read(KEY, c)
    CLOCK.ahead = t + 3601
    assert signin.read(KEY, c) is None


def test_a_socket_ends_with_its_sign_in(fresh):
    async def run():
        c = signin.make(KEY, "alice", foreign=True)
        s, other = signin.read(KEY, c), signin.read(KEY, signin.make(KEY, "alice"))

        async def handler(who):
            with signin.socket(who):
                await asyncio.sleep(60)
        mine, theirs = asyncio.create_task(handler(s)), asyncio.create_task(handler(other))
        await asyncio.sleep(0)
        CLOCK.ahead = 1200
        assert signin.read(KEY, c)                                       # an open socket is use
        signin.end(s, str(fresh))
        await asyncio.wait([mine], timeout=5)
        assert mine.cancelled() and not theirs.done()
        signin.end_others(signin.SignIn("alice", "me", signin.now_us(), time.time() + 9, False), str(fresh))
        await asyncio.wait([theirs], timeout=5)
        assert theirs.cancelled() and not signin._sockets
        late = asyncio.create_task(handler(s._replace(until=signin.time.time() + 0.05)))
        await asyncio.wait([late], timeout=5)
        assert late.cancelled()                                          # its time is over
    asyncio.run(run())


HOST = {"Host": "clanker.example.test", "X-Forwarded-Proto": "https"}


def browser(monkeypatch, test):
    async def upstream(request):
        return web.Response(text="the site")

    async def run():
        up = web.Application()
        up.router.add_route("*", "/{p:.*}", upstream)
        server = TestServer(up)
        await server.start_server()
        monkeypatch.setenv("CLANKER_BASE_URL", "https://clanker.example.test")
        monkeypatch.setenv("CLANKER_VHOST_PROXIES", json.dumps([
            {"slug": s, "label": s, "host": f"{s}.example.test", "upstream": f"http://127.0.0.1:{server.port}"} for s in ("one", "two", "three")]))
        app = serve.create_app()
        app.on_startup.clear()
        app.on_cleanup.clear()
        vhost_proxy.init_app(app)
        try:
            async with TestClient(TestServer(app)) as client:
                async def go(method, url, cookies=None, **kw):
                    u = urlsplit(url)
                    h = {**HOST, "Host": u.netloc or HOST["Host"], "Accept": "text/html", **kw.pop("headers", {})}
                    if cookies:
                        h["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
                    return await client.request(method, u.path + (f"?{u.query}" if u.query else ""), headers=h, allow_redirects=False, **kw)
                await test(go)
        finally:
            await server.close()
    asyncio.run(run())


def cookie(r, name):
    """The Set-Cookie line of one cookie."""
    got = [v for v in r.headers.getall("Set-Cookie", []) if v.startswith(name + "=")]
    return got[0] if got else ""


def value(line):
    return line.split("=", 1)[1].split(";", 1)[0].strip('"')


async def visit(go, me, slug):
    """Open a proxied site; returns (its cookie, the line of the list of sites)."""
    r = await go("GET", f"/go/{slug}", me)
    r2 = await go("GET", r.headers["Location"])
    return cookie(r2, "clanker_proxy_session"), cookie(r, "clanker_sites")


ORIGIN = {"Origin": "https://clanker.example.test"}


def test_sign_out_and_erase_goes_through_each_site_that_was_opened(monkeypatch, fresh):
    async def test(go):
        me, other = {"clanker_session": serve._sign_cookie("alice")}, {"clanker_session": serve._sign_cookie("alice")}
        one, sites = await visit(go, me, "one")
        me["clanker_sites"] = value(sites)
        two, sites = await visit(go, me, "two")
        me["clanker_sites"] = value(sites)
        theirs, _ = await visit(go, other, "one")
        assert me["clanker_sites"] == "one.two" and "HttpOnly" in sites and "Max-Age" in one
        assert (await go("GET", "https://one.example.test/", {"clanker_proxy_session": value(one)})).status == 200

        for h in ({}, {"Origin": "https://evil.example"}):
            assert (await go("POST", "/auth/logout", me, data={"how": "erase"}, headers=h)).status == 403
        r = await go("POST", "/auth/logout", me, data={"how": "erase"}, headers=ORIGIN)
        assert 'clanker_session=""' in cookie(r, "clanker_session")
        path = []
        for _ in range(3):
            to = r.headers["Location"]
            path.append(urlsplit(to).netloc + urlsplit(to).path)
            r = await go("GET", to)
            assert r.headers["Clear-Site-Data"] == '"cache", "cookies", "storage"'
        assert path == ["one.example.test/_clanker_erase", "two.example.test/_clanker_erase", "clanker.example.test/auth/erased"]
        assert r.status == 200 and "Signed out and erased" in await r.text() and "no-store" in r.headers["Cache-Control"]

        # a copy of each cookie is dead, and the other device goes on
        assert (await go("GET", "/api/status", me)).status == 401
        for site, c in (("one", one), ("two", two)):
            assert (await go("GET", f"https://{site}.example.test/api/x", {"clanker_proxy_session": value(c)})).status == 401
        assert (await go("GET", "https://one.example.test/", {"clanker_proxy_session": value(theirs)})).status == 200
        assert signin.read(KEY, other["clanker_session"])

        # nobody else can send a visitor there
        for url in ("https://one.example.test/_clanker_erase?t=9999999999.one.x", "/auth/erased", "/auth/erased?t=1.one.x"):
            r = await go("GET", url)
            assert r.status == 302 and "Clear-Site-Data" not in r.headers and r.headers["Location"].endswith("/auth/login")
    browser(monkeypatch, test)


def test_sign_out_all_other_devices(monkeypatch, fresh):
    async def test(go):
        me, other = {"clanker_session": serve._sign_cookie("alice")}, {"clanker_session": serve._sign_cookie("alice")}
        theirs, _ = await visit(go, other, "one")
        assert (await go("POST", "/auth/logout", data={"how": "others"}, headers=ORIGIN)).status == 401
        r = await go("POST", "/auth/logout", me, data={"how": "others"}, headers=ORIGIN)
        assert await r.json() == {"ok": True}
        new = value(cookie(r, "clanker_session"))
        assert signin.read(KEY, new) and not signin.read(KEY, other["clanker_session"]) and not signin.read(KEY, me["clanker_session"])
        assert (await go("GET", "https://one.example.test/api/x", {"clanker_proxy_session": value(theirs)})).status == 401
    browser(monkeypatch, test)


def test_a_device_that_is_not_mine_keeps_nothing(monkeypatch, fresh):
    webauth.add_user("guest", "longpassword123", force=True)
    secret = webauth._load()["guest"]["totp_secret"]
    codes = webauth.activate_totp("guest", webauth.totp(secret))

    async def test(go):
        async def sign_in(code, **more):
            return await go("POST", "/auth/login", data={"username": "guest", "password": "longpassword123", "code": code, **more})
        r = await sign_in("000000", foreign="1")
        assert r.headers["Location"] == "/auth/login?error=1&foreign=1"
        assert 'name="foreign" value="1" checked' in await (await go("GET", r.headers["Location"])).text()
        own, foreign = await sign_in(codes[0]), await sign_in(codes[1], foreign="1")
        assert "Max-Age=604800" in cookie(own, "clanker_session") and "Max-Age" not in cookie(foreign, "clanker_session")
        own, me = ({"clanker_session": value(cookie(r, "clanker_session"))} for r in (own, foreign))
        page = await (await go("GET", "/", me)).text()
        assert re.search(r'const FOREIGN = \{"left":3(600|59\d),"idle":600\}', page) and "<title>Dashboard</title>" in page
        assert page.index("const FOREIGN") < page.index("localStorage.getItem")
        assert "const FOREIGN" not in await (await go("GET", "/", own)).text()
        name = f"/app/page.js?v={webpage.build_id()}"
        assert (await go("GET", name, me)).headers["Cache-Control"] == "no-store" and "immutable" in (await go("GET", name, own)).headers["Cache-Control"]
        site, sites = await visit(go, me, "one")
        assert "Max-Age" not in site and "Max-Age" not in sites
        CLOCK.ahead = 3601                                               # the site ends with the sign-in that it came from
        assert (await go("GET", "https://one.example.test/api/x", {"clanker_proxy_session": value(site)})).status == 401
        CLOCK.ahead = 0
        r = await go("POST", "/auth/logout", me, data={"how": "out"}, headers=ORIGIN)
        assert "/auth/erased?t=" in r.headers["Location"]                # here each sign-out erases
        assert (await go("GET", "/auth/logout", own)).headers["Location"] == "/auth/login"
    browser(monkeypatch, test)


PHONE = "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/149.0.0.0 Mobile Safari/537.36"


def test_who_signs_in():
    d = lambda ua, **h: signin.device({"User-Agent": ua, **{k.replace("_", "-"): v for k, v in h.items()}})
    assert d(PHONE, CF_IPCountry="CA", CF_Connecting_IP="203.0.113.7") == "Chrome on Android, CA 203.0.113.7"
    assert d("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/149.0 Safari/537.36 Edg/149.0") == "Edge on Windows"
    assert d("Mozilla/5.0 (iPhone; CPU iPhone OS 19_0 like Mac OS X) AppleWebKit/605.1 Version/19.0 Mobile Safari/604.1") == "Safari on iPhone"
    assert d("evil\ntext", CF_IPCountry="<b>", CF_Connecting_IP="x y") == "A program on an unknown system"


def test_each_new_sign_in_is_a_ping_that_is_sent_until_it_arrives(monkeypatch, fresh):
    webauth.add_user("pinged", "longpassword123", force=True)
    codes = webauth.activate_totp("pinged", webauth.totp(webauth._load()["pinged"]["totp_secret"]))
    monkeypatch.setattr(serve, "NTFY_TOPIC", "t")
    monkeypatch.setattr(serve, "BASE_URL", "https://clanker.example.test")
    monkeypatch.delenv("CLANKER_NTFY_MUTE", raising=False)
    monkeypatch.setattr(serve, "_monitor_local_snapshot", lambda: ([], []))
    monkeypatch.setattr(serve, "read_session_registry", lambda: [])
    got, works = [], [False]

    async def server(http, title, priority, tags, body, now, muted_until, *, agent="cc", click=None, wake=True):
        got.append((title, priority, body, click))
        return works[0], muted_until
    monkeypatch.setattr(serve, "_post_ntfy", server)
    monkeypatch.setattr(serve, "_DEFAULT_POST_NTFY", server)

    async def test(go):
        async def sign_in(code, **more):
            return await go("POST", "/auth/login", data={"username": "pinged", "password": "longpassword123", "code": code, **more},
                            headers={"User-Agent": PHONE, "CF-Connecting-IP": "203.0.113.7", "CF-IPCountry": "CA"})
        assert "error=1" in (await sign_in("000000")).headers["Location"]
        assert (await sign_in(codes[0], foreign="1")).headers["Location"] == "/"
        for ahead in (0, 1, 40, 80):                 # a new notifier each time: a restart forgets nothing
            works[0] = ahead == 40
            await serve.CcNotifier(pingledger.Ledger()).tick(None, clock=lambda: time.time() + ahead)
        assert len(got) == 2 and got[0] == got[1]    # the first try failed, the next one came after a pause, then no more
        title, prio, body, click = got[0]
        assert (title, prio, click) == ("clanker: new sign-in", "high", "https://clanker.example.test/#signout")
        assert body.startswith("pinged: Chrome on Android, CA 203.0.113.7 (not my device: 1 hour at most)\nNot you?")
        monkeypatch.setattr(serve.pingledger, "Ledger", lambda: 1 / 0)
        assert (await sign_in(codes[1])).headers["Location"] == "/"      # no ledger: the sign-in goes on
    browser(monkeypatch, test)


def test_the_cookie_secret_is_for_its_owner_only(tmp_path, monkeypatch):
    monkeypatch.delenv("CLANKER_COOKIE_SECRET")
    made = serve._cookie_secret()
    f = tmp_path / ".cookie_secret"
    assert f.read_text() == made and f.stat().st_mode & 0o777 == 0o600
    f.chmod(0o664)
    serve._cookie_secret_cache.clear()
    assert serve._cookie_secret() == made and f.stat().st_mode & 0o777 == 0o600
    serve._cookie_secret_cache.clear()


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_the_page_on_a_foreign_device_writes_nothing_and_signs_out_by_itself(tmp_path):
    js = tmp_path / "t.js"
    js.write_text('''
let now = 1e12; Date.now = () => now;
const on = {}, sent = [], btn = {}; let tick;
globalThis.window = globalThis; globalThis.FOREIGN = { left: 3600, idle: 600 };
globalThis.localStorage = { setItem() { throw 'the real one'; } };
globalThis.addEventListener = (e, f) => { (on[e] = on[e] || []).push(f); };
globalThis.setInterval = (f) => { tick = f; };
globalThis.document = { addEventListener() {}, getElementById: () => btn, body: { append() {} }, createElement: () => ({ submit() { sent.push(this.action + ' ' + this.innerHTML); } }) };
''' + webpage.read_web("foreign.js") + '''
localStorage.setItem('a', 1);
const out = [localStorage.getItem('a'), localStorage.getItem('b')];
now += 599e3; tick(); out.push(btn.textContent, sent.length);
on.keydown[0](); now += 599e3; tick(); out.push(sent.length);
now += 2e3; tick(); tick(); out.push(sent.length, sent[0]);
console.log(JSON.stringify(out));
''')
    r = subprocess.run(["node", str(js)], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == ["1", None, "Sign out · 1 min", 0, 0, 1, '/auth/logout <input type="hidden" name="how" value="erase">']
