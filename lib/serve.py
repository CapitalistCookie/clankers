"""Live dashboard server with tmux terminal bridge, Google SSO, and push notifications."""

import asyncio
import base64
import contextlib
import errno
import hashlib
import hmac
import html as _html
import inspect
import itertools
import json
import logging
import os
import pty
import fcntl
import functools
import re
import secrets
import shlex
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
import uuid
import weakref
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode, quote, urlsplit

sys.path.insert(0, os.path.dirname(__file__))

from aiohttp import web, ClientSession

log = logging.getLogger("clanker.serve")


def _data_dir():
    """Resolve CLANKER_DATA at call time (Law 9)."""
    return os.environ.get("CLANKER_DATA", "/data/clanker")

# ─── Configuration ───
PORT = int(os.environ.get("CLANKER_SERVE_PORT", "8899"))
BASE_URL = os.environ.get("CLANKER_BASE_URL", "")  # e.g. https://dashboard.eigenstate.app
NTFY_TOPIC = os.environ.get("CLANKER_NTFY_TOPIC", "")
NTFY_SERVER = os.environ.get("CLANKER_NTFY_SERVER", "https://ntfy.sh")
_INIT_BASE_URL = BASE_URL
_INIT_NTFY_TOPIC = NTFY_TOPIC
_INIT_NTFY_SERVER = NTFY_SERVER
# Access token for a self-hosted/authenticated ntfy server (Bearer). Empty = none.


def _effective_base_url(request=None):
    """Resolve CLANKER_BASE_URL dynamically at call time (Law 9), honoring monkeypatched BASE_URL."""
    base = BASE_URL if BASE_URL != _INIT_BASE_URL else (os.environ.get("CLANKER_BASE_URL") or BASE_URL)
    base = (base or "").strip().rstrip("/")
    if base:
        return base
    if request is not None and getattr(request, "host", None):
        scheme = "https" if _is_https(request) else getattr(request, "scheme", "http")
        return f"{scheme}://{request.host}"
    return ""


def _effective_ntfy_server():
    """Resolve ntfy server URL dynamically at call time (Law 9), honoring monkeypatched NTFY_SERVER."""
    srv = NTFY_SERVER if NTFY_SERVER != _INIT_NTFY_SERVER else (os.environ.get("CLANKER_NTFY_SERVER") or NTFY_SERVER)
    return (srv or "https://ntfy.sh").rstrip("/")


def _effective_ntfy_topic(topic_kind="sessions"):
    """Resolve ntfy topic dynamically at call time (Law 9), supporting 'sessions' and 'ops' topics."""
    if topic_kind == "ops":
        ops = (os.environ.get("CLANKER_NTFY_OPS_TOPIC") or "").strip()
        if ops:
            return ops
        return _effective_ntfy_topic("sessions")
    if NTFY_TOPIC != _INIT_NTFY_TOPIC:
        return NTFY_TOPIC
    return os.environ.get("CLANKER_NTFY_TOPIC") or NTFY_TOPIC

# Auto-detect best bind address
def _detect_bind_address():
    """Find the best address to bind to: Tailscale > LAN > localhost."""
    import socket
    # Try Tailscale IP if it's a real local interface
    try:
        ts_ip = subprocess.check_output(
            ["tailscale", "ip", "-4"], stderr=subprocess.DEVNULL, text=True, timeout=3
        ).strip()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((ts_ip, 0))
            sock.close()
            return ts_ip, "tailscale"
        except OSError:
            sock.close()
    except Exception:
        pass
    # Fall back to LAN IP (reachable from phone/laptop)
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        lan_ip = sock.getsockname()[0]
        sock.close()
        return lan_ip, "lan"
    except Exception:
        pass
    return "127.0.0.1", "localhost"

def _compute_build_id():
    """Short git SHA of the running code, computed ONCE at import (no per-request
    subprocess). Surfaced as the X-Clanker-Build header so a deploy is verifiable."""
    try:
        sha = subprocess.check_output(
            ["git", "-C", os.path.dirname(os.path.abspath(__file__)), "rev-parse", "--short", "HEAD"],
            text=True, stderr=subprocess.DEVNULL, timeout=3,
        ).strip()
        return sha or "unknown"
    except Exception:
        return "unknown"


BUILD_ID = _compute_build_id()

_AUTO_HOST, _NET_TYPE = _detect_bind_address()
# Default to loopback. The cloudflared tunnel connects to the origin over
# localhost, so binding 127.0.0.1 keeps the public dashboard working while making
# the origin UNREACHABLE directly (no LAN/internet bypass of Cloudflare Access).
# Override with CLANKER_SERVE_HOST=0.0.0.0 only if you know what you're doing.
HOST = os.environ.get("CLANKER_SERVE_HOST", "127.0.0.1")

# Auth: username + password + TOTP (RFC 6238). Users enrolled via
# `clanker serve-user add <name>`. See lib/webauth.py. There is no token bypass,
# no OAuth, and no header trust — a valid signed session cookie (issued only after
# a successful 3-factor login) is the sole way past auth_middleware.
import webauth
import accounts
import agypings
import ccpings
import claude_registry
import fswatch
import livelist
import webpage
import webpush
import pingledger
import promptbox
import signin
import tmuxctl
import usage_figures
import vhost_proxy
import webkeys

# Cookie secret — resolved lazily at call time from CLANKER_COOKIE_SECRET or
# $CLANKER_DATA/.cookie_secret (Law 9: never freeze CLANKER_DATA at import).
_cookie_secret_cache = {}


def _cookie_secret():
    """Return the HMAC cookie secret, resolving CLANKER_DATA dynamically."""
    if "COOKIE_SECRET" in globals() and globals()["COOKIE_SECRET"]:
        return globals()["COOKIE_SECRET"]
    env_sec = os.environ.get("CLANKER_COOKIE_SECRET", "")
    if env_sec:
        return env_sec
    ddir = _data_dir()
    if ddir in _cookie_secret_cache:
        return _cookie_secret_cache[ddir]
    secret_path = os.path.join(ddir, ".cookie_secret")
    if os.path.exists(secret_path):
        with open(secret_path) as f:
            if os.fstat(f.fileno()).st_mode & 0o077:    # who reads it can sign in as anybody
                os.fchmod(f.fileno(), 0o600)
            sec = f.read().strip()
    else:
        sec = secrets.token_hex(32)
        os.makedirs(os.path.dirname(secret_path), exist_ok=True)
        with os.fdopen(os.open(secret_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600), "w") as f:
            f.write(sec)
    _cookie_secret_cache[ddir] = sec
    return sec


def __getattr__(name):
    if name == "DATA_DIR":
        return _data_dir()
    if name == "COOKIE_SECRET":
        return _cookie_secret()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# Claude Code progress indicators (in capture-pane content)
PROGRESS_WORDS = [
    "Thinking", "Cooking", "Envisioning", "Planning", "Generating",
    "Reading", "Editing", "Writing", "Searching", "Running", "Analyzing",
    "Investigating", "Exploring", "Reasoning", "Reflecting", "Reviewing",
    "tokens)", "context)", "Cooked for",
]
# Spinner characters Claude Code uses in terminal titles and content

# SGR escape sequences — stripped before parsing the statusline off a pane tail
# (capture-pane -p is already plain, but keep this defensive for -e captures).
_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")


# ══════════════════════════════════════════════════════════════════════════════
# Auth: HMAC-signed cookies (session + short-lived TOTP-setup token)
# ══════════════════════════════════════════════════════════════════════════════

def _sign_cookie(subject, **more):
    """Create an HMAC-signed session cookie for an authenticated user (lib/signin.py)."""
    return signin.make(_cookie_secret(), subject, **more)


def _put_cookie(request, resp, user, foreign=False, until=None):
    resp.set_cookie(
        "clanker_session", _sign_cookie(user, foreign=foreign, until=until),
        max_age=None if foreign else int(until - time.time()) if until else signin.OWN,     # none: gone with the browser window
        httponly=True, samesite="Lax", secure=_is_https(request))


def _sign_setup(username, ttl=600):
    """Short-lived (10 min) token authorising the TOTP-enrollment page. Issued
    only after a correct password on a not-yet-activated account."""
    expires = int(time.time()) + ttl
    payload = f"setup:{username}:{expires}"
    sig = hmac.new(_cookie_secret().encode(), payload.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{payload}:{sig}".encode()).decode()


def _verify_setup(cookie):
    """Return the username from a valid, unexpired setup token, else None."""
    try:
        decoded = base64.urlsafe_b64decode(cookie).decode()
        payload, sig = decoded.rsplit(":", 1)
        expected = hmac.new(_cookie_secret().encode(), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        rest, expires_str = payload.rsplit(":", 1)
        if not rest.startswith("setup:") or int(expires_str) < time.time():
            return None
        return rest[len("setup:"):]
    except Exception:
        return None


def _verify_cookie(cookie):
    """Verify and decode a signed session cookie. Returns username or None."""
    s = signin.read(_cookie_secret(), cookie)
    return s.user if s else None


def _is_https(request):
    """Best-effort: are we behind https? (CF/tunnel sets X-Forwarded-Proto)."""
    if request.headers.get("X-Forwarded-Proto", "").lower() == "https":
        return True
    return bool(BASE_URL) and BASE_URL.startswith("https")


def _signed_out_file():
    return os.path.join(_data_dir(), ".signed-out.json")


async def handle_logout(request):
    """POST /auth/logout, how=out|erase|others: the three buttons of the page. A GET is how=out (the proxy's helper)."""
    s = signin.read(_cookie_secret(), request.cookies.get("clanker_session", ""))
    how = "out"
    if request.method == "POST":
        if urlsplit(request.headers.get("Origin", "")).netloc.lower() != request.host.lower():
            raise web.HTTPForbidden(text="This request came from another site.")
        how = (await request.post()).get("how", "out")
    if how == "others":
        if not s:
            raise web.HTTPUnauthorized(text="Not authenticated")
        signin.end_others(s, _signed_out_file())
        log.info("Sign-out of all other devices: %s", s.user)
        resp = web.json_response({"ok": True})
        _put_cookie(request, resp, s.user, s.foreign, s.until)
        return resp
    if s:
        signin.end(s, _signed_out_file())
        log.info("Sign-out: %s", s.user)
    to = "/auth/login"
    if how == "erase" or (s and s.foreign):
        sites = vhost_proxy.sites_of(request)
        to = vhost_proxy.erase_next(vhost_proxy.erase_token(_cookie_secret(), sites), sites, is_https=_is_https(request))
    resp = web.HTTPFound(to)
    resp.del_cookie("clanker_session")
    raise resp


async def handle_erased(request):
    """GET /auth/erased: the last step of "Sign out and erase", and what the page cannot do."""
    if vhost_proxy.read_erase_token(_cookie_secret(), request.query.get("t", "")) is None:
        raise web.HTTPFound("/auth/login")
    resp = web.Response(text=_erased_html(), content_type="text/html", headers={"Clear-Site-Data": vhost_proxy.ERASE})
    resp.del_cookie(vhost_proxy.SITES_COOKIE)
    return resp


async def handle_go(request):
    """GET /go/{slug} — mint single-use SSO ticket and redirect to proxied vhost."""
    return await vhost_proxy.handle_go(request, _cookie_secret(), _is_https)


# ══════════════════════════════════════════════════════════════════════════════
# Middleware
# ══════════════════════════════════════════════════════════════════════════════

@web.middleware
async def auth_middleware(request, handler):
    """Only a valid signed session cookie grants access. The cookie is issued
    solely by handle_login_submit after a successful username + password + TOTP
    login. No token bypass, no OAuth, no trusted header."""
    if (request.path in ("/healthz", "/favicon.ico", "/manifest.webmanifest", "/sw.js")
            or request.path.startswith("/auth/")
            or request.path.startswith("/vendor/")):
        return await handler(request)

    cookie = request.cookies.get("clanker_session")
    if cookie:
        s = signin.read(_cookie_secret(), cookie)
        if s:
            if request.method in ("POST", "PUT", "DELETE", "PATCH") and not request.path.startswith("/auth/"):
                origin = (request.headers.get("Origin") or "").strip()
                sfs = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
                if (origin and urlsplit(origin).netloc.lower() != request.host.lower()) or sfs == "cross-site":
                    raise web.HTTPForbidden(text="Cross-origin state-changing request denied")
            request["user"], request["signin"] = s.user, s
            if request.headers.get("Upgrade", "").lower() == "websocket":
                with signin.socket(s):
                    return await handler(request)
            return await handler(request)

    if request.path.startswith("/ws/") or request.path.startswith("/api/"):
        raise web.HTTPUnauthorized(text="Not authenticated")
    if request.path.startswith("/go/"):
        raw = getattr(request, "raw_path", request.path)
        nxt = vhost_proxy.safe_clanker_next(raw)
        if nxt != "/":
            raise web.HTTPFound(f"/auth/login?next={quote(nxt, safe='')}")
    raise web.HTTPFound("/auth/login")


async def handle_healthz(request):
    """GET /healthz — unauthenticated liveness probe. Before this the only
    unauthenticated response was the login redirect (302), which proves the
    process accepts sockets but nothing else — the iron-law deploy check
    (service active + healthz 200 + build advanced) had no real target.
    Returns the running BUILD_ID so a restart-after-deploy is provable."""
    return web.json_response({"ok": True, "build": BUILD_ID})


_FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    '<rect width="32" height="32" rx="6" fill="#0C0A09"/>'
    '<rect x="2" y="2" width="28" height="28" rx="5" fill="none" stroke="#C2410C" stroke-width="2"/>'
    '<text x="16" y="22.5" text-anchor="middle" font-family="serif" font-size="20" fill="#FEF3C7">C</text>'
    '</svg>'
)


async def handle_favicon(request):
    """GET /favicon.ico — crisp inline SVG icon (unauthenticated, zero 404 console noise)."""
    return web.Response(
        text=_FAVICON_SVG,
        content_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


async def handle_manifest(request):
    """GET /manifest.webmanifest — the dashboard as an installed app (unauthenticated)."""
    import webapp
    return web.json_response(webapp.manifest(), content_type="application/manifest+json")


async def handle_app_icon(request):
    """GET /vendor/<icon>.png — under /vendor/, so without a login and cached for days."""
    import webapp
    png = await asyncio.to_thread(webapp.icon, request.path.rsplit("/", 1)[1])
    return web.Response(body=png, content_type="image/png")


async def handle_sw(request):
    """GET /sw.js — root-scoped PWA Service Worker for 1-tap Web Push."""
    return await webpush.handle_sw(request)


async def handle_webpush_config(request):
    """GET /api/webpush/config — VAPID public key + configured ntfy topics."""
    return await webpush.handle_config(
        request,
        server=_effective_ntfy_server(),
        get_topic=_effective_ntfy_topic,
        get_token=_get_ntfy_token,
    )


async def handle_webpush_subscribe(request):
    """POST /api/webpush/subscribe — register browser PushSubscription with ntfy."""
    return await webpush.handle_subscribe(
        request,
        server=_effective_ntfy_server(),
        get_topic=_effective_ntfy_topic,
        get_token=_get_ntfy_token,
    )


async def handle_webpush_unsubscribe(request):
    """POST /api/webpush/unsubscribe — remove browser PushSubscription from ntfy."""
    return await webpush.handle_unsubscribe(
        request,
        server=_effective_ntfy_server(),
        get_token=_get_ntfy_token,
    )


async def handle_ntfy_setup(request):
    """GET /api/ntfy/setup — live non-secret ntfy setup & diagnostics."""
    return await webpush.handle_ntfy_setup(
        request,
        server=_effective_ntfy_server(),
        get_topic=_effective_ntfy_topic,
        get_token=_get_ntfy_token,
        base_url=_effective_base_url(request),
    )


async def handle_ntfy_test(request):
    """POST /api/ntfy/test — immediate end-to-end test ping on sessions or ops topic."""
    return await webpush.handle_ntfy_test(
        request,
        get_topic=_effective_ntfy_topic,
        post_ntfy=_post_ntfy,
        click_url=_session_link(None),
        is_muted=_ntfy_muted,
    )


# ── Login: username + password + TOTP (RFC 6238) ──
_login_fails = {}            # username -> [fail_count, locked_until_ts]
_LOCK_THRESHOLD = 5
_LOCK_SECONDS = 60


def _lock_remaining(username):
    rec = _login_fails.get(username)
    if rec and rec[1] > time.time():
        return int(rec[1] - time.time())
    return 0


def _record_fail(username):
    rec = _login_fails.get(username, [0, 0])
    rec[0] += 1
    if rec[0] >= _LOCK_THRESHOLD:
        rec[1] = time.time() + _LOCK_SECONDS
        rec[0] = 0
    _login_fails[username] = rec


def _erased_html():
    return '''<!DOCTYPE html>
<html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Signed out</title>
<style>
body { background: #0C0A09; color: #FAFAF9; font: 15px/1.6 ui-monospace, monospace; display: flex; justify-content: center; align-items: center; min-height: 100vh; margin: 0; }
div { background: #1C1917; padding: 32px; max-width: 460px; border-top: 3px solid #C2410C; }
h1 { font-size: 20px; color: #FEF3C7; margin: 0 0 12px; }
a { color: #FB923C; }
</style></head><body><div>
<h1>Signed out and erased</h1>
<p>The sign-in is dead on the server too. This browser has no cookies, saved texts or files of this site any more.</p>
<p>A web page cannot erase the browser&#39;s history. <b>Close this window now.</b> If it was not a private window, first delete the history of the last hour (Ctrl+Shift+Delete).</p>
<p><a href="/auth/login">Sign in again</a></p>
</div>
<script>try { localStorage.clear(); sessionStorage.clear(); } catch (e) {} history.replaceState(null, '', '/auth/login');</script>
</body></html>'''


def _login_html(error="", info="", next_path="", info_html="", foreign=False):
    err = f'<div class="msg err">{_html.escape(error, quote=True)}</div>' if error else ""
    if info_html:
        nfo = f'<div class="msg info">{info_html}</div>'
    elif info:
        nfo = f'<div class="msg info">{_html.escape(info, quote=True)}</div>'
    else:
        nfo = ""
    nxt_input = (
        f'<input type="hidden" name="next" value="{_html.escape(next_path, quote=True)}">'
        if next_path and next_path != "/" else ""
    )
    return f'''<!DOCTYPE html>
<html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Clanker — Login</title>
<link rel="stylesheet" href="/vendor/fonts.css">
<style>
body {{ background: #0C0A09; color: #FAFAF9; font-family: 'JetBrains Mono', monospace; display: flex; justify-content: center; align-items: center; min-height: 100vh; margin: 0; }}
.login {{ background: #1C1917; padding: 40px; max-width: 380px; width: 90%; border-top: 3px solid #C2410C; }}
h1 {{ font-family: 'Instrument Serif', Georgia, serif; color: #FEF3C7; margin: 0 0 24px; font-weight: 400; letter-spacing: 0.05em; }}
label {{ display: block; font-size: 10px; text-transform: uppercase; letter-spacing: 0.1em; color: #A39D94; margin-bottom: 6px; }}
input {{ width: 100%; padding: 12px; background: #292524; border: 1px solid #57534E; color: #FAFAF9; font-family: inherit; font-size: 16px; margin-bottom: 16px; box-sizing: border-box; }}
input:focus {{ border-color: #C2410C; outline: none; }}
input#code {{ letter-spacing: 0.4em; text-align: center; }}
button {{ width: 100%; padding: 12px; background: #C2410C; color: #FEF3C7; border: none; font-family: inherit; font-size: 13px; cursor: pointer; text-transform: uppercase; letter-spacing: 0.1em; }}
button:hover {{ background: #a33a0a; }}
.msg {{ font-size: 12px; padding: 8px 10px; margin-bottom: 16px; }}
.err {{ color: #FCA5A5; border-left: 2px solid #DC2626; background: rgba(220,38,38,0.08); }}
.info {{ color: #FCD34D; border-left: 2px solid #C2410C; background: rgba(194,65,12,0.08); }}
.hint {{ color: #A39D94; font-size: 10px; margin-top: 14px; line-height: 1.5; }}
label.foreign {{ display: flex; gap: 10px; align-items: flex-start; text-transform: none; letter-spacing: 0; font-size: 12px; line-height: 1.5; margin-bottom: 16px; cursor: pointer; }}
label.foreign b {{ color: #FAFAF9; font-weight: 500; display: block; }}
label.foreign input {{ width: 18px; height: 18px; margin: 0; flex: none; accent-color: #C2410C; }}
.masked {{ -webkit-text-security: disc; }}
</style></head><body>
<div class="login">
  <h1>CL<span style="color:#C2410C">A</span>NKER</h1>
  {err}{nfo}
  <form method="POST" action="/auth/login" autocomplete="on">
    {nxt_input}
    <label>Username</label>
    <input type="text" name="username" autocomplete="username" autofocus required>
    <label>Password</label>
    <input type="password" name="password" autocomplete="current-password" required>
    <label>Authenticator code <span style="text-transform:none;letter-spacing:0">or backup code</span></label>
    <input id="code" type="text" name="code" autocomplete="one-time-code"
           maxlength="12" placeholder="000000">
    <label class="foreign"><input type="checkbox" name="foreign" value="1"{" checked" if foreign else ""}>
      <span><b>This is not my device</b>Keeps nothing in this browser, and signs out after 10 minutes without use and after 1 hour at most.</span></label>
    <button type="submit">Sign in</button>
  </form>
  <div class="hint">Username + password + 6-digit code from Google Authenticator (or a one-time backup code).<br>
  First time? Enter username + password and leave the code blank — we'll set up your authenticator.</div>
</div>
<script>
// a ping's link names a session after the #: the browser carries it through the redirects, not through a form
document.querySelector('form').action += location.hash;
// not my device: the browser does not offer to keep the name and the password, and sends them to no spelling service
const foreign = document.querySelector('[name=foreign]'), pass = document.querySelector('[name=password]');
const plain = () => {{
  const on = foreign.checked, name = document.querySelector('[name=username]');
  if (CSS.supports('-webkit-text-security', 'disc')) {{ pass.type = on ? 'text' : 'password'; pass.classList.toggle('masked', on); }}
  pass.autocomplete = on ? 'off' : 'current-password';
  name.autocomplete = foreign.form.autocomplete = on ? 'off' : 'on';
  for (const box of [pass, name]) {{ box.spellcheck = !on; box.autocapitalize = 'off'; }}
}};
foreign.addEventListener('change', plain);
plain();
// one login page, however many pings are tapped (app: web/onetab.js)
const tabs = new BroadcastChannel('clanker-tabs');
tabs.onmessage = (e) => {{ if (e.data.is === 'new' && document.hidden) window.close(); }};
if (location.hash) tabs.postMessage({{ is: 'new', from: 'login' }});
</script>
</body></html>'''


async def handle_login(request):
    """GET /auth/login — show the login form."""
    if webauth.user_count() == 0:
        return web.Response(
            text=_login_html(
                info_html="No account yet. Open the one-time setup link printed when the "
                          "server started (it contains a token), or run "
                          "<code>clanker serve-user add &lt;name&gt;</code> on the host."),
            content_type="text/html")
    err = "Invalid username, password, or code." if request.query.get("error") else ""
    next_path = vhost_proxy.safe_clanker_next(request.query.get("next", ""))
    return web.Response(text=_login_html(error=err, next_path=next_path, foreign="foreign" in request.query), content_type="text/html")


def _authenticate_login(username, password, code):
    """Verify login off-loop with at most ONE PBKDF2 computation."""
    if hasattr(webauth, "authenticate"):
        return webauth.authenticate(username, password, code) or "fail"
    if webauth.needs_totp_setup(username):
        return "setup" if webauth.check_password(username, password) else "fail"
    if webauth.verify_login(username, password, code):
        return "ok"
    return "fail"


async def _tell_sign_in(request, user, foreign=False):
    """A ping for each new sign-in. It goes through the ledger of the pings: tried until the server took it, also after a restart."""
    who = signin.device(request.headers)
    log.info("Login OK: %s%s: %s", user, " (not their device)" if foreign else "", who)
    title, now = "clanker: new sign-in", time.time()
    key = f"signin:{user}:{now:.3f}"
    row = {"key": key, "sid": key, "name": "sign-in", "t_end": now, "by": "sign-in", "reason": "each new sign-in is a ping",
           "status": "dropped" if not _effective_ntfy_topic("ops") or _ntfy_muted(title) else "due",
           "title": title, "prio": "high", "tags": "key", "decided_at": now, "topic_kind": "ops",
           "body": f"{user}: {who}{' (not my device: 1 hour at most)' if foreign else ''}\n"
                   f"Not you? Tap here and select \"Sign out all other devices\". Then: clanker serve-user passwd {user}"}

    def put():
        with contextlib.closing(pingledger.Ledger()) as ledger:
            ledger.commit(None, None, None, [row], now)
    try:
        await asyncio.to_thread(put)
        _notify_wake()
    except Exception as e:                       # the sign-in goes on
        log.error("no ping for the sign-in: %s: %s", type(e).__name__, e)


async def handle_login_submit(request):
    """POST /auth/login — verify all three factors, issue session cookie."""
    data = await request.post()
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    code = (data.get("code") or "").strip().replace(" ", "")
    next_path = vhost_proxy.safe_clanker_next(data.get("next", ""))
    foreign = bool(data.get("foreign"))

    wait = _lock_remaining(username)
    if wait:
        return web.Response(
            text=_login_html(error=f"Too many attempts — wait {wait}s and retry.", next_path=next_path, foreign=foreign),
            content_type="text/html", status=429)

    outcome = await asyncio.to_thread(_authenticate_login, username, password, code)

    # Activated user: full three-factor login.
    if outcome == "ok":
        _login_fails.pop(username, None)
        await _tell_sign_in(request, username, foreign)
        resp = web.HTTPFound(next_path)
        _put_cookie(request, resp, username, foreign)
        raise resp

    # Password correct but authenticator not yet set up → first-time enrollment.
    if outcome == "setup":
        _login_fails.pop(username, None)
        log.info("TOTP setup started: %s", username)
        resp = web.HTTPFound("/auth/setup")
        resp.set_cookie(
            "clanker_setup", _sign_setup(username),
            max_age=600, httponly=True, samesite="Lax", secure=_is_https(request))
        raise resp

    _record_fail(username)
    log.warning("Login FAIL: user=%r", username or "(blank)")
    fail_url = (f"/auth/login?error=1&next={quote(next_path, safe='')}"
                if next_path != "/" else "/auth/login?error=1") + ("&foreign=1" if foreign else "")
    raise web.HTTPFound(fail_url)


# ── First-time TOTP enrollment (scan QR in the browser, confirm a code) ──
def _setup_html(username, secret, uri, error=""):
    import json as _json
    err = f'<div class="msg err">{_html.escape(error, quote=True)}</div>' if error else ""
    safe_user = _html.escape(str(username), quote=True)
    grouped = _html.escape(
        " ".join(secret[i:i + 4] for i in range(0, len(secret), 4)), quote=True
    )
    safe_uri_js = _json.dumps(uri).replace("</", "<\\/")
    return f'''<!DOCTYPE html>
<html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Clanker — Set up 2FA</title>
<link rel="stylesheet" href="/vendor/fonts.css">
<script src="/vendor/qrcode.js"></script>
<style>
body {{ background: #0C0A09; color: #FAFAF9; font-family: 'JetBrains Mono', monospace; display: flex; justify-content: center; align-items: center; min-height: 100vh; margin: 0; }}
.box {{ background: #1C1917; padding: 36px; max-width: 420px; width: 92%; border-top: 3px solid #C2410C; }}
h1 {{ font-family: 'Instrument Serif', Georgia, serif; color: #FEF3C7; margin: 0 0 8px; font-weight: 400; }}
p {{ color: #A8A29E; font-size: 12px; line-height: 1.6; margin: 0 0 18px; }}
.qr {{ background: #FAFAF9; padding: 12px; width: fit-content; margin: 0 auto 16px; }}
.qr img {{ display: block; image-rendering: pixelated; }}
.key {{ font-size: 12px; color: #FCD34D; text-align: center; letter-spacing: 0.15em; word-break: break-all; background: #292524; padding: 8px; margin-bottom: 18px; }}
label {{ display: block; font-size: 10px; text-transform: uppercase; letter-spacing: 0.1em; color: #A39D94; margin-bottom: 6px; }}
input {{ width: 100%; padding: 12px; background: #292524; border: 1px solid #57534E; color: #FAFAF9; font: inherit; font-size: 16px; letter-spacing: 0.4em; text-align: center; margin-bottom: 16px; box-sizing: border-box; }}
input:focus {{ border-color: #C2410C; outline: none; }}
button {{ width: 100%; padding: 12px; background: #C2410C; color: #FEF3C7; border: none; font: inherit; font-size: 13px; cursor: pointer; text-transform: uppercase; letter-spacing: 0.1em; }}
button:hover {{ background: #a33a0a; }}
.msg {{ font-size: 12px; padding: 8px 10px; margin-bottom: 16px; }}
.err {{ color: #FCA5A5; border-left: 2px solid #DC2626; background: rgba(220,38,38,0.08); }}
.step {{ color: #A39D94; font-size: 11px; }}
</style></head><body>
<div class="box">
  <h1>Set up 2FA</h1>
  <p class="step">Signed in as <b style="color:#FEF3C7">{safe_user}</b>. One-time setup for your account.</p>
  {err}
  <p>1. Open <b>Google Authenticator</b> → add account → scan this QR (or enter the key below).</p>
  <div class="qr" id="qr"></div>
  <div class="key">{grouped}</div>
  <p>2. Enter the 6-digit code it now shows to confirm:</p>
  <form method="POST" action="/auth/setup">
    <label>Authenticator code</label>
    <input type="text" name="code" inputmode="numeric" pattern="[0-9 ]*" autocomplete="one-time-code" maxlength="7" placeholder="000000" autofocus required>
    <button type="submit">Confirm &amp; finish</button>
  </form>
</div>
<script>
  var qr = qrcode(0, 'M');
  qr.addData({safe_uri_js});
  qr.make();
  document.getElementById('qr').innerHTML = qr.createImgTag(5, 0);
</script>
</body></html>'''


async def handle_setup(request):
    """GET /auth/setup — show the enrollment QR (gated by the setup token)."""
    username = _verify_setup(request.cookies.get("clanker_setup", ""))
    if not username or not webauth.needs_totp_setup(username):
        raise web.HTTPFound("/auth/login")
    secret, uri = webauth.setup_info(username)
    return web.Response(text=_setup_html(username, secret, uri), content_type="text/html")


def _recovery_codes_html(codes, username=""):
    items = "".join(f"<code>{_html.escape(str(c), quote=True)}</code>" for c in codes)
    user_arg = _html.escape(str(username), quote=True) if username else "&lt;username&gt;"
    return f'''<!DOCTYPE html>
<html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Clanker — Backup codes</title>
<link rel="stylesheet" href="/vendor/fonts.css">
<style>
body {{ background: #0C0A09; color: #FAFAF9; font-family: 'JetBrains Mono', monospace; display: flex; justify-content: center; align-items: center; min-height: 100vh; margin: 0; }}
.box {{ background: #1C1917; padding: 36px; max-width: 420px; width: 92%; border-top: 3px solid #65A30D; }}
h1 {{ font-family: 'Instrument Serif', Georgia, serif; color: #FEF3C7; margin: 0 0 8px; font-weight: 400; }}
p {{ color: #A8A29E; font-size: 12px; line-height: 1.6; margin: 0 0 16px; }}
.codes {{ display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-bottom: 18px; }}
.codes code {{ background: #292524; color: #FCD34D; padding: 8px; text-align: center; font-size: 14px; letter-spacing: 0.08em; }}
.warn {{ color: #FCA5A5; font-size: 11px; margin-bottom: 16px; }}
a.btn {{ display: block; text-align: center; padding: 12px; background: #C2410C; color: #FEF3C7; text-decoration: none; font-size: 13px; text-transform: uppercase; letter-spacing: 0.1em; }}
a.btn:hover {{ background: #a33a0a; }}
</style></head><body>
<div class="box">
  <h1>✓ 2FA enabled</h1>
  <p>Save these <b>backup codes</b> somewhere safe. Each works <b>once</b> in place of your authenticator code if you ever lose your phone.</p>
  <div class="codes">{items}</div>
  <p class="warn">⚠ This is the only time they're shown. Regenerate anytime with <code>clanker serve-user recovery {user_arg}</code>.</p>
  <a class="btn" href="/">I've saved them — continue →</a>
</div></body></html>'''


async def handle_setup_submit(request):
    """POST /auth/setup — confirm the first code, activate, show backup codes, sign in."""
    username = _verify_setup(request.cookies.get("clanker_setup", ""))
    if not username or not webauth.needs_totp_setup(username):
        raise web.HTTPFound("/auth/login")
    data = await request.post()
    code = (data.get("code") or "").strip().replace(" ", "")
    recovery_codes = await asyncio.to_thread(webauth.activate_totp, username, code)
    if recovery_codes:
        log.info("TOTP activated: %s", username)
        await _tell_sign_in(request, username)
        # Log them in now, but show the one-time backup codes before the dashboard.
        resp = web.Response(
            text=_recovery_codes_html(recovery_codes, username=username),
            content_type="text/html")
        _put_cookie(request, resp, username)
        resp.del_cookie("clanker_setup")
        return resp
    secret, uri = webauth.setup_info(username)
    return web.Response(
        text=_setup_html(username, secret, uri,
                         error="That code didn't match. Make sure you scanned the QR, then enter the current 6-digit code."),
        content_type="text/html", status=400)


# ── First-run account creation (web UI bootstrap) ──
# When NO users exist, the server prints a one-time setup link containing this
# token. /auth/register accepts it to create the first account entirely in the
# browser, then hands off to the TOTP setup flow. Once any user exists, this
# closes automatically — so it can never be used to self-register on a running
# instance, even one exposed to the internet.
_bootstrap_token = None


def _bootstrap_open():
    return _bootstrap_token is not None and webauth.user_count() == 0


def _register_html(token, error=""):
    err = f'<div class="msg err">{_html.escape(error, quote=True)}</div>' if error else ""
    safe_token = _html.escape(str(token), quote=True)
    return f'''<!DOCTYPE html>
<html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Clanker — Create account</title>
<link rel="stylesheet" href="/vendor/fonts.css">
<style>
body {{ background: #0C0A09; color: #FAFAF9; font-family: 'JetBrains Mono', monospace; display: flex; justify-content: center; align-items: center; min-height: 100vh; margin: 0; }}
.box {{ background: #1C1917; padding: 36px; max-width: 380px; width: 92%; border-top: 3px solid #C2410C; }}
h1 {{ font-family: 'Instrument Serif', Georgia, serif; color: #FEF3C7; margin: 0 0 6px; font-weight: 400; }}
.step {{ color: #C2410C; font-size: 10px; text-transform: uppercase; letter-spacing: 0.15em; margin-bottom: 20px; }}
label {{ display: block; font-size: 10px; text-transform: uppercase; letter-spacing: 0.1em; color: #A39D94; margin-bottom: 6px; }}
input {{ width: 100%; padding: 12px; background: #292524; border: 1px solid #57534E; color: #FAFAF9; font: inherit; font-size: 16px; margin-bottom: 16px; box-sizing: border-box; }}
input:focus {{ border-color: #C2410C; outline: none; }}
button {{ width: 100%; padding: 12px; background: #C2410C; color: #FEF3C7; border: none; font: inherit; font-size: 13px; cursor: pointer; text-transform: uppercase; letter-spacing: 0.1em; }}
button:hover {{ background: #a33a0a; }}
.msg {{ font-size: 12px; padding: 8px 10px; margin-bottom: 16px; }}
.err {{ color: #FCA5A5; border-left: 2px solid #DC2626; background: rgba(220,38,38,0.08); }}
.hint {{ color: #A39D94; font-size: 11px; margin-top: 14px; line-height: 1.5; }}
</style></head><body>
<div class="box">
  <h1>Create your account</h1>
  <div class="step">Step 1 of 2 — account &nbsp;›&nbsp; <span style="color:#A39D94">Step 2 — 2FA</span></div>
  {err}
  <form method="POST" action="/auth/register" autocomplete="on">
    <input type="hidden" name="token" value="{safe_token}">
    <label>Username</label>
    <input type="text" name="username" autocomplete="username" autofocus required>
    <label>Password (min 8 chars)</label>
    <input type="password" name="password" autocomplete="new-password" required>
    <label>Confirm password</label>
    <input type="password" name="confirm" autocomplete="new-password" required>
    <button type="submit">Create account →</button>
  </form>
  <div class="hint">Next you'll scan a QR into Google Authenticator to enable 2FA.</div>
</div></body></html>'''


def _bootstrap_closed_page():
    return ('<!DOCTYPE html><html><head><meta charset="UTF-8"><title>Clanker</title>'
            '<link rel="stylesheet" href="/vendor/fonts.css">'
            '<style>body{background:#0C0A09;color:#A8A29E;font-family:\'JetBrains Mono\',monospace;'
            'display:flex;justify-content:center;align-items:center;min-height:100vh;text-align:center;padding:20px}'
            'a{color:#C2410C}</style></head><body><div>'
            'Account setup is closed (a user already exists, or no valid setup token).<br><br>'
            'To create the first account, open the setup link printed when the server started,<br>'
            'or run <code style="color:#FCD34D">clanker serve-user add &lt;name&gt;</code> on the host.<br><br>'
            '<a href="/auth/login">Go to login →</a></div></body></html>')


async def handle_register(request):
    """GET /auth/register?token=… — first-account creation form (0 users only)."""
    if webauth.user_count() > 0:
        raise web.HTTPFound("/auth/login")
    token = request.query.get("token", "")
    if not _bootstrap_open() or not hmac.compare_digest(token, _bootstrap_token or ""):
        return web.Response(text=_bootstrap_closed_page(), content_type="text/html", status=403)
    return web.Response(text=_register_html(token), content_type="text/html")


async def handle_register_submit(request):
    """POST /auth/register — create the first user, then go to TOTP setup."""
    if webauth.user_count() > 0:
        raise web.HTTPFound("/auth/login")
    data = await request.post()
    token = data.get("token", "")
    if not _bootstrap_open() or not hmac.compare_digest(token, _bootstrap_token or ""):
        return web.Response(text=_bootstrap_closed_page(), content_type="text/html", status=403)
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    confirm = data.get("confirm") or ""
    if password != confirm:
        return web.Response(text=_register_html(token, "Passwords do not match."),
                            content_type="text/html", status=400)
    try:
        await asyncio.to_thread(webauth.add_user, username, password)
    except ValueError as e:
        return web.Response(text=_register_html(token, str(e)),
                            content_type="text/html", status=400)
    log.info("First account created via web bootstrap: %s", username)
    resp = web.HTTPFound("/auth/setup")
    resp.set_cookie("clanker_setup", _sign_setup(username),
                    max_age=600, httponly=True, samesite="Lax", secure=_is_https(request))
    raise resp


def _security_headers(request, resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    s = request.get("signin")
    if s and s.foreign:
        resp.headers["Cache-Control"] = "no-store"
    elif request.get("keeps"):                    # its name changes when its bytes do; private: it needs the login
        resp.headers["Cache-Control"] = "private, max-age=31536000, immutable"
    elif request.path.startswith("/vendor/"):
        resp.headers["Cache-Control"] = "public, max-age=604800"
    elif request.path.startswith("/app/") or request.path == "/sw.js":
        resp.headers["Cache-Control"] = "no-cache"
    else:
        resp.headers["Cache-Control"] = "no-store, must-revalidate"
    resp.headers["X-Clanker-Build"] = BUILD_ID
    if _is_https(request):
        resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"


@web.middleware
async def security_middleware(request, handler):
    """Add security headers to all responses (including raised HTTP redirects)."""
    def _apply_headers(resp):
        # Already sent: a WebSocket, or the page, which handle_index sends in two parts.
        if not resp.prepared:
            _security_headers(request, resp)

    try:
        response = await handler(request)
    except web.HTTPException as exc:
        _apply_headers(exc)
        raise
    _apply_headers(response)
    return response


# ══════════════════════════════════════════════════════════════════════════════
# Caching
# ══════════════════════════════════════════════════════════════════════════════

class Cache:
    """One value with a time to live."""
    def __init__(self, ttl):
        self.ttl = ttl
        self._data = None
        self._time = 0

    def get(self):
        return self._data if time.time() - self._time < self.ttl else None

    def set(self, data):
        self._data = data
        self._time = time.time()


# TTL 300 > the refresher's 120s period: '/' serves warm cache always; the TTL
# only matters as a staleness ceiling if the refresher task dies.
_status_cache = Cache(ttl=2)
_status_locks = {}
_agy_locks = {}


def _loop_lock(store):
    """Per-event-loop asyncio.Lock for single-flight async caching (safe across
    multiple asyncio.run() invocations in tests)."""
    lid = id(asyncio.get_running_loop())
    lock = store.get(lid)
    if lock is None:
        if len(store) > 8:
            store.clear()
        lock = asyncio.Lock()
        store[lid] = lock
    return lock


# ══════════════════════════════════════════════════════════════════════════════
# Tmux helpers
# ══════════════════════════════════════════════════════════════════════════════

# Claude Code's executable is `claude.exe` (the npm package ships bin/claude.exe
# and links bin/claude -> it), so a pane whose REPL was exec'd through the
# resolved path reports `claude.exe` as pane_current_command while one started
# through the link reports `claude`. Every "is this a Claude pane" test — here,
# in the notifier, and in lib/web/live.js — compares against "claude", so the
# .exe form was silently invisible (the BLQC pane went missing for days,
# 2026-09-22) and a launcher change would take the WHOLE fleet with it.
# Normalize once, at the only place panes are read.
CLAUDE_PANE_COMMANDS = frozenset({"claude", "claude.exe"})


def _renamed_to(name, live=None):
    """The session's current name when `name` was renamed in place
    (session_flow.rename_local / agy.rename); else `name`. With `live`: only a new
    name that is in it."""
    try:
        import session_flow
        new = session_flow.renames().get(name)
    except Exception:
        new = None
    if not new or (live is not None and new not in live):
        return name
    return new


def _rekey(old, new, *stores):
    """Move `old`'s entries to `new` in dicts and sets (the monitor's bookkeeping)."""
    for st in stores:
        if isinstance(st, dict) and old in st:
            st[new] = st.pop(old)
        elif isinstance(st, set) and old in st:
            st.discard(old)
            st.add(new)


_tmux_ctl = None         # tmuxctl.Control of the running server; None in the CLI and in tests


def _tmux_out(*args, timeout=3):
    """The output of `tmux args`: over the server's lasting tmux client, else (none, or it does
    not answer) from a process. Raises as subprocess.check_output does."""
    if _tmux_ctl is not None:
        try:
            return _tmux_ctl.run(*args, timeout=timeout)
        except OSError:
            pass
    return subprocess.check_output(["tmux", *args], stderr=subprocess.PIPE, text=True, timeout=timeout)


_files = None            # fswatch.Watch of the running server; None in the CLI and in tests


@contextlib.contextmanager
def _changes(*what, then=None):
    """An asyncio.Event that is set (or a call of `then`) when one of `what` changes: (file, None), or
    (folder, the name of a file in it, None for any). A hint only: who waits for it also looks by itself
    from time to time."""
    news, on, files = asyncio.Event(), [], _files
    for path, only in what if files is not None else ():
        cb = lambda name, only=only: (then or news.set)() if only in (None, name) or not name else None
        if path and files.add(path, cb):
            on.append((path, cb))
    try:
        yield news
    finally:
        for path, cb in on:
            files.remove(path, cb)


def _read_panes():
    """All tmux panes with metadata. Raises when tmux cannot be read (an error, or its
    5 s timeout on a loaded box): a caller that must tell a failed read from "no panes"
    (the notifier, _monitor_local_snapshot) calls this, every other one list_panes()."""
    fmt = "\t".join([
        "#{session_name}", "#{window_index}", "#{pane_index}",
        "#{pane_title}", "#{pane_current_command}",
        "#{pane_width}", "#{pane_height}", "#{session_attached}",
        "#{pane_id}", "#{pane_pid}", "#{window_activity}",
    ])
    out = _tmux_out("list-panes", "-a", "-F", fmt, timeout=5)
    panes = []
    for line in out.strip().split("\n"):
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) < 10:
            continue
        session, win, pane, title, cmd, w, h, attached, pane_id, pane_pid = parts[:10]
        if session.startswith("web-"):
            continue
        if cmd in CLAUDE_PANE_COMMANDS:
            cmd = "claude"
        panes.append({
            "session": session,
            "window": int(win),
            "pane": int(pane),
            "target": f"{session}:{win}.{pane}",
            "title": title,
            "command": cmd,
            "width": int(w),
            "height": int(h),
            "attached": int(attached) > 0,
            "pane_id": pane_id,                     # "%58" — the registry's key
            "pane_pid": int(pane_pid) if pane_pid.isdigit() else None,
            "wrote": int(parts[10]) if len(parts) > 10 and parts[10].isdigit() else None,   # s: its last output
        })
    return panes


def list_panes():
    """List all tmux panes with metadata ([] when tmux cannot be read)."""
    try:
        return _read_panes()
    except Exception as e:
        log.warning("Failed to list tmux panes: %s", e)
        return []


def capture_pane_tail(target, lines=5):
    """Capture last N lines of a tmux pane as plain text."""
    try:
        return _tmux_out("capture-pane", "-p", "-t", target, "-S", f"-{lines}").rstrip()
    except Exception:
        return ""


TAIL_LINES = 12         # enough to see a dialog, a banner or an agent tree, not just the 3-line preview
_tails = {}             # pane id -> (captured at, its place and size, its tail)


def _pane_tails(panes):
    """{pane id: its tail}. A pane that has written nothing since it was last captured is not asked
    again (tmux tells the second of a window's last output), and the others are one question."""
    out, ask = {}, []
    for p in panes:
        at, was, tail = _tails.get(p["pane_id"], (0, None, ""))
        if p.get("wrote") and p["wrote"] < int(at) and was == (p["target"], p["width"], p["height"]):
            out[p["pane_id"]] = tail
        else:
            ask.append(p)
    now, got = time.time(), None
    if _tmux_ctl is not None and ask:
        try:
            got = _tmux_ctl.run_each(*(("capture-pane", "-p", "-t", p["target"], "-S", f"-{TAIL_LINES}") for p in ask))
        except OSError:
            pass
    for i, p in enumerate(ask):
        tail = out[p["pane_id"]] = (got[i] or "").rstrip() if got else capture_pane_tail(p["target"], lines=TAIL_LINES)
        if tail:
            _tails[p["pane_id"]] = (now, (p["target"], p["width"], p["height"]), tail)
    for gone in set(_tails) - {p["pane_id"] for p in panes}:
        _tails.pop(gone, None)
    return out


# ─── Claude Code session registry: the session-state source ───
# Claude Code (≥2.1.139, the store behind `claude agents` / ListAgents) keeps one
# JSON record per live REPL process in ~/.claude/sessions/<pid>.json:
#   {"pid", "procStart", "sessionId", "cwd", "tmux": "<session>:@<win>.%<pane>",
#    "status": "busy"|"shell"|"idle"|"waiting", "waitingFor": "<reason>", ...}
# The REPL rewrites it on every status change (atomic, ~40ms after the event).
# Claude writes it itself: no hook, no tokens, no dependence on how the TUI
# paints. It replaced the pane-title spinner heuristic, which Claude Code 2.1.236
# made static under tmux ("tengu_static_title_under_mux") — every session then
# read as at-rest forever and the notifier was silent for a week (2026-09-07).
REGISTRY_STATUS_TO_STATE = {
    "busy": "working",      # generating / running tools / delegated to agents
    "shell": "working",     # idle prompt but a background `!` shell still runs
    "idle": "waiting",      # at rest, ready for you
    "waiting": "waiting",   # a dialog holds it (permission / question / elicitation)
}
# A status value outside this map (a Claude Code vocabulary change) is treated
# as WORKING, never as at-rest: at-rest would swallow the working->waiting edge
# and silence the notifier again; working still pings when the session settles.
# `_vocab_watch` raises an alert naming the unknown value(s).
UNKNOWN_STATUS_STATE = "working"
TRUST_DIALOG_RX = re.compile(r"trust this folder|quick safety check|trust the files", re.I)
PARKED_AGGREGATE_SECS = 45           # collect a boot wave of parked panes into one ping
_TMUX_REF_RX = re.compile(r"^(.+):@(\d+)\.%(\d+)$")
REGISTRY_LOSS_GRACE_SECS = 120        # fleet-wide absence must persist this long
REGISTRY_LOSS_REALERT_SECS = 6 * 3600


def _sessions_dir():
    """The HOME slot's registry directory, resolved at call time (Law 9). The
    fleet spans every account slot: read_session_registry reads them all."""
    override = os.environ.get("CLANKER_CLAUDE_SESSIONS_DIR")
    if override:
        return override
    cfg = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    return os.path.join(cfg, "sessions")


def _sessions_dirs_label():
    """Every registry dir this dashboard reads, for alert text."""
    import accounts
    sl, _err = accounts.slots_or_home()
    return ", ".join(d for _sid, d in accounts.sessions_dirs(sl))


_proc_start = claude_registry.proc_start
_proc_children = claude_registry.proc_children


def read_session_registry(sessions_dir=None):
    """The LIVE registry records (dead or reused pids dropped) of EVERY account
    slot (lib/claude_registry.py), each annotated with `pane_id`, `tmux_session`
    and `slot`. With `sessions_dir`, that one dir only. Never raises."""
    if sessions_dir:
        return claude_registry.read_dir(sessions_dir)
    return claude_registry.read_all()


def registry_record(pane, registry):
    """The registry record for a tmux pane: by pane id first, then by process
    tree (the pane's shell or its direct child is the REPL) for a record whose
    tmux ref is missing. None when the pane has no live record."""
    return claude_registry.record_for_pane(pane, registry)


_LABEL_RX = re.compile(r"[^\w .:@/#+-]+")


def _safe_label(text, limit=60):
    """A registry name, safe to use as a dashboard label. A tmux session name
    comes from a tight charset, but a background job's name is free text (Claude
    Code writes it, or the operator does) and the SPA interpolates a session
    name into HTML and into an inline onclick — so quotes, angle brackets and
    backslashes are stripped HERE, at the source, not trusted at each call."""
    return _LABEL_RX.sub(" ", text or "").strip()[:limit]


def paneless_sessions(registry, matched_pids, annotate=None):
    """The live sessions that own no tmux pane, shaped as /api/status entries.

    A `claude` background job (registry `kind: "bg"`) carries no tmux ref at
    all: it is a real session — named, with a cwd and a status, reached with
    `claude attach <jobId>` — that a listing built from tmux panes cannot see.
    The BLQC governance session ran for days invisible to this dashboard for
    exactly that reason (2026-09-22). `target` is None: there is no pane.

    `open_id` is the name the page opens it by (the session's own name is free
    text), `open` how: "attach" (a background job: `claude attach` in a hidden
    tmux session, _bg_home) or "read" (a Claude started in a terminal outside
    tmux: nothing can type into it from here, its transcript can be read).

    `matched_pids` are the record pids a listed pane already accounts for.
    """
    out = []
    for rec in registry:
        # A record with a tmux ref belongs to a pane — its own, or one this
        # dashboard deliberately hides (the `web-` bridge sessions).
        if rec.get("pane_id") or rec.get("pid") in matched_pids:
            continue
        name = _safe_label(rec.get("name")) or f"bg-{rec.get('pid')}"
        job = _safe_label(rec.get("jobId"), limit=32)
        where = _safe_label(rec.get("cwd"), limit=80)
        reach = (f"claude attach {job}" if job else "background session" if rec.get("kind") == "bg"
                 else "runs in a terminal outside tmux")
        open_id = _open_id(rec)
        out.append({
            "session": name,
            "target": None,              # no pane: nothing to capture or attach
            "title": name,
            "command": "claude",
            "state": REGISTRY_STATUS_TO_STATE.get(rec.get("status"),
                                                  UNKNOWN_STATUS_STATE),
            "substate": "",
            "registered": True,          # the record IS the session
            "agents": 0,
            "preview": f"{reach} · {where}" if where else reach,
            "model": None,
            "ctx": None,
            "b5h": None,
            "b7d": None,
            "size": "",
            "bg": True,
            **({"open_id": open_id, "open": "attach" if job else "read"} if open_id else {}),
            **(annotate(rec) if annotate else {}),
        })
    return out


_OPEN_ID_RE = re.compile(r"^bg-[0-9a-f]{8}$")
_SESSION_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f-]{27}$")
_JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def _open_id(rec):
    sid = str(rec.get("sessionId") or "")
    return f"bg-{sid[:8]}" if _SESSION_ID_RE.match(sid) else None


def paneless_record(open_id):
    """The live registry record that paneless_sessions() lists as `open_id`, or None."""
    if not _OPEN_ID_RE.match(open_id or ""):
        return None
    return next((r for r in read_session_registry()
                 if not r.get("pane_id") and _open_id(r) == open_id), None)


def _bg_pane_session(open_id, panes):
    """Resolve a bg-<uuid8> notification link to its tmux session when the session has a pane."""
    if not _OPEN_ID_RE.match(open_id or ""):
        return None
    rec = next((r for r in read_session_registry()
                if (r.get("pane_id") or r.get("tmux_session")) and _open_id(r) == open_id), None)
    if not rec:
        return None
    pid = rec.get("pane_id")
    if pid:
        found = next((p["session"] for p in panes if p.get("pane_id") == pid and not p["session"].startswith("web-")), None)
        if found:
            return found
    ts = rec.get("tmux_session")
    return ts if ts and any(p["session"] == ts for p in panes) else None


BG_ATTACH_WAIT = 8.0      # s: `claude attach` draws its screen within this, or it failed
_bg_viewers = {}          # hidden tmux session -> open sockets
_bg_lock = threading.Lock()


def _bg_home_open(rec):
    """The hidden tmux session that runs `claude attach` for background job `rec`,
    started when it is not there. Then a terminal, a view and the reader's input work
    on it as on any pane. Raises RuntimeError. The name starts with `web-`: no listing
    shows it, and cleanup_web_sessions removes it once the last socket is gone (the
    background session itself runs on; only its viewer ends)."""
    job = str(rec.get("jobId") or "")
    if not _JOB_ID_RE.match(job):
        raise RuntimeError("this session runs in a terminal outside tmux: it can be read here, not typed into")
    home = f"web-{_open_id(rec)}"
    with _bg_lock:
        _bg_viewers[home] = _bg_viewers.get(home, 0) + 1
        _active_bridges.add(home)
        try:
            if subprocess.run(["tmux", "has-session", "-t", f"={home}"], capture_output=True, timeout=3).returncode != 0:
                import newsession
                import wrap
                claude = wrap.find_claude(os.environ)
                if not claude:
                    raise RuntimeError("no `claude` found on this machine")
                sl, _err = accounts.slots_or_home()
                slot = next((s for s in sl if s["id"] == rec.get("slot")), None)
                pin = accounts.launch_env(slot) if slot else "env -u CLAUDE_CONFIG_DIR"
                # by its full path: only an INTERACTIVE shell may have it on PATH (~/.bashrc)
                line = f"exec {pin} env -u TMUX -u TMUX_PANE -u CLAUDECODE {shlex.quote(claude)} attach {job}"
                r = subprocess.run(
                    ["tmux", "new-session", "-d", "-s", home, "-x", "120", "-y", "40",
                     f"exec {shlex.quote(newsession.login_shell())} -lc {shlex.quote(line)}"],
                    capture_output=True, text=True, timeout=5)
                if r.returncode != 0:
                    raise RuntimeError(f"tmux new-session failed: {r.stderr.strip()[:200]}")
            end = time.time() + BG_ATTACH_WAIT
            while not _pane_is_alternate(f"={home}:"):
                if time.time() > end or subprocess.run(
                        ["tmux", "has-session", "-t", f"={home}"], capture_output=True, timeout=3).returncode != 0:
                    raise RuntimeError(f"`claude attach {job}` did not open the session")
                time.sleep(0.1)
            return home
        except BaseException:
            _bg_home_close(home, locked=True)
            raise


def _bg_home_close(home, locked=False):
    """One socket less on `home`; without any, the next cleanup removes it. Not at once:
    a switch of mode closes one socket and opens the next."""
    if not locked:
        with _bg_lock:
            return _bg_home_close(home, locked=True)
    left = _bg_viewers.get(home, 0) - 1
    if left > 0:
        _bg_viewers[home] = left
    else:
        _bg_viewers.pop(home, None)
        _active_bridges.discard(home)


def record_state(rec):
    """'working' | 'waiting' (at rest) of a Claude pane, from Claude Code's own registry
    record. Without a record it is at rest, so it never makes a working->waiting edge;
    `_registry_watch` alerts when the WHOLE fleet lacks records (one such pane is
    normal, e.g. `claude agents` or a -p run). Why it is at rest: rest_state()."""
    if rec is None:
        return "waiting"
    return REGISTRY_STATUS_TO_STATE.get(rec.get("status"), UNKNOWN_STATUS_STATE)


def is_trust_dialog(tail):
    """True when a pane shows Claude's workspace-trust dialog: no REPL is running
    behind it, and nothing will until a human (or `clanker tmux accept-trust`)
    answers it. 2026-09-06: 37 of 63 fleet panes sat there for a day, unseen."""
    return bool(TRUST_DIALOG_RX.search(tail or ""))


def _vocab_watch(registry, now, watch, alert=None):
    """Unknown registry status values (a Claude Code vocabulary change) are mapped
    to UNKNOWN_STATUS_STATE by record_state; this makes the drift LOUD:
    one clanker alert per REGISTRY_LOSS_REALERT_SECS naming the values. Returns
    the sorted unknown values (empty when the vocabulary is fully known)."""
    unknown = sorted({str(r.get("status")) for r in registry
                      if r.get("status") not in (None, "")
                      and r.get("status") not in REGISTRY_STATUS_TO_STATE})
    if not unknown:
        return unknown
    if (watch.get("alerted_at") is not None
            and now - watch["alerted_at"] < REGISTRY_LOSS_REALERT_SECS):
        return unknown
    watch["alerted_at"] = now
    msg = (f"Claude Code session registry uses status value(s) this dashboard does "
           f"not know: {', '.join(unknown)} — treated as WORKING; extend "
           f"REGISTRY_STATUS_TO_STATE in lib/serve.py")
    log.warning(msg)
    (alert or _raise_alert)(
        alert_id="session-state-vocabulary-drift", severity="warning",
        source="dashboard", message=msg, details={"unknown": unknown})
    return unknown


def registry_coverage(panes, registry):
    """(covered, total): claude panes that have a live registry record."""
    claude = [p for p in panes if p.get("command") == "claude"]
    covered = sum(1 for p in claude if registry_record(p, registry) is not None)
    return covered, len(claude)


def _raise_alert(**kw):
    try:
        import alerts
        alerts._create_alert(kw["alert_id"], kw["severity"], kw["source"],
                             kw["message"], details=kw.get("details"))
    except Exception as e:
        log.warning("could not raise clanker alert %s: %s", kw.get("alert_id"), e)


def _registry_watch(panes, registry, now, watch, alert=None):
    """Fail LOUD when the state source disappears. If >=3 claude panes exist and
    NONE has a live record for REGISTRY_LOSS_GRACE_SECS, raise one clanker alert
    (re-raised every REGISTRY_LOSS_REALERT_SECS while it persists). `watch` is
    the caller's mutable {"lost_since": None, "alerted_at": None}. Returns
    (covered, total).
    Total absence means Claude Code moved or renamed the registry — the class of
    change that blinded the notifier silently in 2026-09."""
    covered, total = registry_coverage(panes, registry)
    if total < 3 or covered > 0:
        watch["lost_since"] = None
        return covered, total
    if watch["lost_since"] is None:
        watch["lost_since"] = now
        return covered, total
    if now - watch["lost_since"] < REGISTRY_LOSS_GRACE_SECS:
        return covered, total
    if (watch["alerted_at"] is not None
            and now - watch["alerted_at"] < REGISTRY_LOSS_REALERT_SECS):
        return covered, total
    watch["alerted_at"] = now
    msg = (f"Claude Code session registry has no live record for any of the {total} "
           f"claude panes ({_sessions_dirs_label()}) — ntfy session pings are BLIND. "
           f"Did a Claude Code update move or rename the registry?")
    log.warning(msg)
    (alert or _raise_alert)(
        alert_id="session-state-source-lost", severity="critical",
        source="dashboard", message=msg,
        details={"sessions_dir": _sessions_dirs_label(), "claude_panes": total,
                 "lost_since": watch["lost_since"]})
    return covered, total


@functools.lru_cache(256)
def classify_rest_state(tail):
    """Classify WHY an at-rest Claude pane is at rest, from its captured tail.

    Returns (substate, detail): substate in {'decision','limit','error','waiting'};
    detail is the most relevant matched line (box-drawing stripped), '' if none.
    The notifier previously treated every non-spinner pane as one generic
    'needs input' — a permission dialog, a usage-limit banner, an API-error
    banner and a plain finished prompt all pinged identically (operator:
    'quite naive', 2026-07-19). Pure function so the patterns are testable.
    """
    lines = [l.strip(" │╭╮╰╯─┃┏┓┗┛┌┐└┘\t") for l in (tail or "").split("\n")]
    text = "\n".join(lines)
    low = text.lower()

    def _detail(rx):
        for l in reversed(lines):
            if l and re.search(rx, l, re.I):
                return l[:140]
        return ""

    if TRUST_DIALOG_RX.search(text):
        return "decision", ("parked at Claude's workspace-trust dialog — no session "
                            "running; answer Yes in the pane or run: "
                            "clanker tmux accept-trust")

    dec_rx = r"do you want|always allow|allow once|don'?t ask again"
    has_options = (re.search(r"(?m)^\s*❯?\s*1\.\s", text)
                   and re.search(r"(?m)^\s*2\.\s", text))
    if re.search(dec_rx, low) or has_options:
        q = _detail(r"do you want") or _detail(r"\?\s*$") or _detail(r"^\s*❯?\s*1\.\s")
        return "decision", q

    lim_rx = r"usage limit|rate limit|limit reached|weekly limit|5-hour limit|resets? (at|in)\b"
    if re.search(lim_rx, low):
        return "limit", _detail(lim_rx)

    err_rx = (r"api error|overloaded|connection (error|refused|failed)"
              r"|request timed out|failed to connect|offline")
    if re.search(err_rx, low):
        return "error", _detail(err_rx)

    return "waiting", ""


@functools.lru_cache(256)
def classify_working_state(tail):
    """Classify WHAT a working (spinner) pane is doing, from its captured tail.

    Returns (wsub, agents, detail): wsub in {'subagents','compacting','working'};
    agents = best-effort count of live subagents (0 when none detected); detail
    = the most informative activity line. Exhaustive-states request, 2026-07-19:
    'working' alone hid fan-outs and compaction stalls from the fleet view."""
    lines = [l.rstrip() for l in (tail or "").split("\n")]
    text = "\n".join(lines)
    low = text.lower()

    if re.search(r"compacting (the )?conversation|context left until auto-compact: 0", low):
        return "compacting", 0, _last_activity_line(tail)

    agents = 0
    m = re.search(r"(\d+)\s+agents?\s+(running|working)", low)
    if m:
        agents = int(m.group(1))
    task_lines = [l.strip() for l in lines if re.search(r"⏺?\s*Task\(", l)]
    if not agents and task_lines:
        agents = len(task_lines)
    if re.search(r"\bsubagents?\b", low) and not agents:
        agents = 1
    if agents:
        detail = task_lines[-1][:140] if task_lines else _last_activity_line(tail)
        return "subagents", agents, detail

    return "working", 0, _last_activity_line(tail)


_ACTION_MARKERS = ("⏺", "●")     # ⏺ (older builds) / ● (2.1.2xx) lead every action/summary line
_CHROME_RX = re.compile(
    r"^[⏵⏸]"                      # permission-mode line: "⏵⏵ bypass permissions on …"
    r"|\bctx:\d+%"                # the statusline chips: "Fable 5.1 | ctx:90%/1M | …"
    r"|^\S+@\S+:[~/]"             # "user@host:~/path" prompt echo under the input box
    r"|shift\+tab|for agents|esc to interrupt"
    r"|^[●⏺◯]\s+main\s*$|^↓ \d+ more"     # the agent panel: the main thread's row, "↓ 4 more"
    r"|^\[(▣|⧗|▦|IN |OUT |CACHE )|^▤ |^\S+@\S+·\S+ · "   # clanker's statusline rows
    r"|^[─│╭╰╮╯═\s]+$")


def _is_chrome(s):
    """Lines that are UI furniture, never content: box drawing, the input box,
    the statusline and mode hints (the 2026-09-07 ping body was
    '⏵⏵ bypass permissions on …' because these were treated as content)."""
    return (not s) or "─" in s or "❯" in s or "│" in s or bool(_CHROME_RX.search(s))


def _last_activity_line(tail):
    """The most recent line that says WHAT is happening: prefer Claude's ⏺/●
    action/summary lines, fall back to the last non-chrome content line."""
    lines = (tail or "").split("\n")
    for line in reversed(lines):
        s = line.strip()
        if s.startswith(_ACTION_MARKERS) and not _is_chrome(s):
            return s[:140]
    for line in reversed(lines):
        s = line.strip()
        if not _is_chrome(s):
            return s[:140]
    return ""


def rest_state(tail, rec):
    """(state, substate, detail) of a Claude pane at rest, for the dashboard card.

    Claude's registry record is authoritative about dialogs: status "waiting" means one
    holds the session (decision); status "idle" means none does, so a "decision" read
    from the pane tail is a numbered list in its last message, not a menu (the
    2026-11-30 walk: a finished session showed "⚠ decision"). Without a record (the
    startup trust prompt) the tail decides. Otherwise the last turn decides
    (lib/turns.py; owner 2026-11-30): done, or waiting with what it asks (substate
    question), or limit/error — those from the transcript, the screen's banner only
    when the transcript cannot be read."""
    sub, _ = classify_rest_state(tail)
    status = (rec or {}).get("status")
    if status == "waiting":
        return "waiting", "decision", (rec.get("waitingFor") or "")
    if rec is None or status != "idle":
        return "waiting", sub, ""
    import turns
    why, detail = turns.claude_rest(rec)
    # Limits and API errors come from the transcript (an isApiErrorMessage entry, e.g. error "rate_limit"). The pane's
    # limit/error regex also matches prose: on 2026-11-30 four finished sessions whose last message said "weekly
    # limits" or "resets at" pinged "usage limit hit". The tail decides only when the transcript cannot be read.
    if why in ("limit", "error"):
        return "waiting", why, detail
    if (why, detail) == ("waiting", "") and sub in ("limit", "error"):   # claude_rest's "transcript unreadable"
        return "waiting", sub, ""
    if why == "done":
        return "done", "", detail
    return "waiting", "question" if detail.endswith("?") else "waiting", detail


# The open PTY bridges ("<host>/<session>#<id>") and the hidden homes of background
# sessions ("web-bg-..."), which the reaper below must not kill
_active_bridges = set()


def cleanup_web_sessions():
    """Kill orphaned web-* tmux sessions (not ones with active bridges)."""
    try:
        out = subprocess.check_output(
            ["tmux", "list-sessions", "-F", "#{session_name}"],
            stderr=subprocess.DEVNULL, text=True, timeout=5,
        )
        killed = 0
        for name in out.strip().split("\n"):
            if name.startswith("web-") and name not in _active_bridges and not (_tmux_ctl and name == _tmux_ctl.session):
                subprocess.run(
                    ["tmux", "kill-session", "-t", name],
                    capture_output=True, timeout=5,
                )
                killed += 1
        if killed:
            log.info("Cleaned up %d orphaned web sessions (skipped %d active)",
                     killed, len(_active_bridges))
    except Exception as e:
        log.debug("Cleanup error: %s", e)


# ══════════════════════════════════════════════════════════════════════════════
# PTY Bridge
# ══════════════════════════════════════════════════════════════════════════════

def _pty_preexec(slave_fd):
    """Create a new session and acquire `slave_fd` as the child's controlling
    terminal (TIOCSCTTY) so Linux delivers SIGWINCH on TIOCSWINSZ."""
    def _preexec():
        os.setsid()
        try:
            fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)
        except OSError:
            try:
                fcntl.ioctl(0, termios.TIOCSCTTY, 0)
            except OSError:
                pass
    return _preexec


# A web client must not fight the desktop over the window size: `largest` while one is
# attached. The size from before is kept on the window itself (so it outlives a restart of
# this server), and the last web client to close puts both back.
def _web_size_take(session):
    w = shlex.quote(f"={session}:")
    return (f"tmux set-option -wqoF -t {w} @clanker_web_size '#{{window_width}} #{{window_height}}'; "
            f"tmux set-option -wq -t {w} window-size largest")


def _web_size_back(session):
    w = shlex.quote(f"={session}:")
    drop = f"tmux set-option -wqu -t {w} window-size"
    return (f"set -- $(tmux show-options -wqv -t {w} @clanker_web_size); [ -n \"$2\" ] || exit 0; {drop}; "
            # a client without a terminal is the feed of a pane that somebody watches (lib/tmuxctl.py): it has no size
            f"[ -n \"$(tmux list-clients -F '#{{client_tty}}' -t {shlex.quote('=' + session)})\" ] || "
            f"{{ tmux resize-window -t {w} -x \"$1\" -y \"$2\"; {drop}; }}; "
            f"tmux set-option -wqu -t {w} @clanker_web_size")


class PtyBridge:
    """Bridge between a WebSocket and a tmux session: one more client of that session, in a
    PTY. When the session is killed the client ends, so the page hears it."""

    place = ""                                    # the host, for a remote session

    def __init__(self, target_session, cols=120, rows=40):
        self.target = target_session
        self.cols = cols
        self.rows = rows
        self.master_fd = None
        self.proc = None
        self.key = f"{self.place}/{target_session}#{uuid.uuid4().hex[:8]}"

    def _argv(self):
        r = subprocess.run(["sh", "-c", f"tmux has-session -t {shlex.quote('=' + self.target)} && "
                            f"{{ {_web_size_take(self.target)}; }}"], capture_output=True, text=True, timeout=5)
        if r.returncode != 0:
            raise RuntimeError(f"tmux: {(r.stderr or r.stdout).strip()[:100]}")
        return ["tmux", "attach-session", "-t", f"={self.target}"]

    def _size_back(self):
        subprocess.run(["sh", "-c", _web_size_back(self.target)], capture_output=True, timeout=5)

    def start(self):
        """Attach to the session in a PTY."""
        _active_bridges.add(self.key)
        argv = self._argv()
        master_fd, slave_fd = pty.openpty()
        fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", self.rows, self.cols, 0, 0))
        env = os.environ.copy()
        env["TERM"] = "xterm-256color"
        try:
            self.proc = subprocess.Popen(argv, stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
                                         preexec_fn=_pty_preexec(slave_fd), env=env)
        finally:
            os.close(slave_fd)
            self.master_fd = master_fd
        fcntl.fcntl(master_fd, fcntl.F_SETFL, fcntl.fcntl(master_fd, fcntl.F_GETFL) | os.O_NONBLOCK)

    def read(self):
        try:
            return os.read(self.master_fd, 65536)
        except (OSError, BlockingIOError):
            return b""

    def write(self, data):
        if self.master_fd is not None:
            os.write(self.master_fd, data)

    def resize(self, cols, rows):
        self.cols = cols
        self.rows = rows
        if self.master_fd is not None:
            winsize = struct.pack("HHHH", rows, cols, 0, 0)
            fcntl.ioctl(self.master_fd, termios.TIOCSWINSZ, winsize)
            # With TIOCSCTTY set, the kernel delivers SIGWINCH automatically to
            # the foreground pgrp on TIOCSWINSZ. Fall back to killpg only if no
            # foreground pgrp is attached.
            if self.proc and self.proc.poll() is None:
                try:
                    pgrp = os.tcgetpgrp(self.master_fd)
                except OSError:
                    pgrp = 0
                if pgrp <= 0:
                    try:
                        os.killpg(self.proc.pid, signal.SIGWINCH)
                    except OSError:
                        pass

    def close(self):
        _active_bridges.discard(self.key)
        if self.master_fd is not None:
            try:
                os.close(self.master_fd)
            except OSError:
                pass
            self.master_fd = None
        if self.proc:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=2)
            except Exception:
                pass
            self.proc = None
        here = self.key.rpartition("#")[0]
        if not any(b.rpartition("#")[0] == here for b in _active_bridges):
            try:
                self._size_back()
            except Exception as e:                # the next web client to close tries again
                log.warning("Window size of %s not restored: %s", self.target, e)


class RemotePtyBridge(PtyBridge):
    """An Antigravity session on a remote host (lib/agy.py): the same over `ssh -t`, so a
    resize reaches the remote tmux through the ssh window change."""

    def __init__(self, target_session, host, user, cols=120, rows=40):
        self.place = host
        super().__init__(target_session, cols, rows)
        self.host, self.user = host, user

    def _argv(self):
        import remote
        s = shlex.quote("=" + self.target)
        return remote.ssh_argv(remote.hosts()[self.host], self.user, tty=True) + [
            f"tmux has-session -t {s} || exit 1; {_web_size_take(self.target)}; tmux -u attach-session -t {s}"]

    def _size_back(self):
        import remote
        remote.run(remote.hosts()[self.host], _web_size_back(self.target), user=self.user, timeout=8)

    def read(self):
        data = super().read()
        if not data and self.proc and self.proc.poll() is not None:
            raise OSError(f"ssh ended (rc {self.proc.returncode})")
        return data


# ─── Antigravity (agy) sessions on remote hosts (lib/agy.py) ───
# Shared 4s single-flight cache across handle_status, handle_panes,
# handle_reader, handle_view, handle_terminal, and monitor_sessions. Zero SSH
# when no agy hosts are configured.
AGY_WEB_STATE = {
    "decision": ("waiting", "decision"),
    "error": ("waiting", "error"),
    "limit": ("waiting", "limit"),
    "waiting": ("waiting", ""),
    "done": ("done", ""),
    "working": ("working", ""),
    "starting": ("working", ""),
    "unknown": ("working", ""),
}

_agy_cache = {"rows": [], "usage": [], "down": [], "at": 0.0}


def _invalidate_agy_cache():
    _agy_cache["at"] = 0.0


def _fetch_agy_raw():
    """Sync fetch of all remote agy hosts -> (rows, usage, down). Zero SSH if none."""
    import agy
    try:
        if not agy.hosts():
            return [], [], []
        reads = agy.read_all()
        rows, down = agy.rows(reads=reads, outside=True)
        agy.keep_rows(rows)
        usage = agy.usage(reads, rows)
        return rows, usage, down
    except Exception as e:                       # a malformed hosts: entry, a parse fault
        log.warning("agy status failed: %s", e)
        return [], [], [{"host": "?", "error": f"{type(e).__name__}: {e}"}]


async def _agy_snapshot(max_age=4.0):
    """Single-flight async snapshot of (rows, usage, down) cached for `max_age`s."""
    now = time.monotonic()
    if max_age > 0 and _agy_cache["at"] > 0 and (now - _agy_cache["at"]) < max_age:
        return _agy_cache["rows"], _agy_cache["usage"], _agy_cache["down"]
    lock = _loop_lock(_agy_locks)
    async with lock:
        now = time.monotonic()
        if max_age > 0 and _agy_cache["at"] > 0 and (now - _agy_cache["at"]) < max_age:
            return _agy_cache["rows"], _agy_cache["usage"], _agy_cache["down"]
        rows, usage, down = await asyncio.to_thread(_fetch_agy_raw)
        _agy_cache["rows"] = rows
        _agy_cache["usage"] = usage
        _agy_cache["down"] = down
        _agy_cache["at"] = time.monotonic()
        _list_touch()
        return rows, usage, down


async def _find_agy_row(name, allow_refresh=True):
    """Find a remote agy row by session name (following renames) via shared cache."""
    import agy
    rows, _usage, _down = await _agy_snapshot()
    names = {r["name"]: r for r in rows if r.get("name")}
    target = name if name in names else _renamed_to(name, names)
    if target in names:
        return names[target]
    if allow_refresh and _agy_cache["at"] > 0:
        try:
            has_hosts = bool(agy.hosts())
        except Exception:
            has_hosts = False
        if has_hosts:
            rows, _usage, _down = await _agy_snapshot(max_age=0)
            names = {r["name"]: r for r in rows if r.get("name")}
            target = name if name in names else _renamed_to(name, names)
            if target in names:
                return names[target]
    return None


def _format_agy_status(rows, usage, down):
    """Format raw (rows, usage, down) into /api/status (sessions, account_usage, down)."""
    by_host = {u["host"]: u for u in usage}     # agy has no accounts: one login per host
    keep = ("id", "status", "plan", "usable", "why", "warnings", "five_hour", "seven_day", "resets_at",
            "figure_at", "figure_source", "stale", "windows", "home", "sessions", "agent", "host", "email", "quota")
    from newsession import SHELLS
    out = []
    asked = _open_questions()
    for r in rows:
        if not r.get("agy"):
            # agy exited: its shell is left. The card has an End button, as a bare shell's
            runs = [c for c in r.get("commands") or [] if c not in SHELLS]
            out.append({
                "session": r["name"], "target": r["name"], "title": "", "command": "shell", "agent": "agy",
                "kept": True, "host": r["host"], "state": "working" if runs else "idle", "substate": "",
                "detail": "", "since_s": None, "registered": True, "agents": 0,
                "preview": (f"runs {runs[0]}: " if runs else "") + (r.get("screen") or ""),
                "model": None, "ctx": None, "b5h": None, "b7d": None, "size": "", "project": r.get("project"),
                "account": None, "lease": None, "managed": False})
            continue
        state, sub = AGY_WEB_STATE.get(r["state"], ("working", ""))
        row_sub = r.get("substate") or ""
        if row_sub and not sub:
            sub = row_sub
        agents = int(r.get("agents") or 0)
        tasks = int(r.get("tasks") or 0)
        if state == "working" and agents > 0 and not sub:
            sub = "subagents"
        elif state == "working" and tasks > 0 and not sub:
            sub = "tasks"
        if r["state"] == "waiting" and not sub and (r.get("detail") or "").endswith("?"):
            sub = "question"
        u = by_host.get(r["host"]) or {}
        pct = lambda v: round(v * 100) if isinstance(v, (int, float)) else None
        cid = r.get("conversation_id") or ((r.get("session_ids") or [None])[0])
        out.append({
            "session": r["name"], "target": None if r.get("outside") else r["name"], "title": "", "command": "agy",
            **({"open_id": r["name"], "open": "read"} if r.get("outside") else {}),
            "agent": "agy", "host": r["host"], "state": state, "substate": sub, "registered": True,
            "agents": agents, "tasks": tasks, "detail": r.get("detail") or "",
            "conversation_id": cid,
            "preview": r.get("detail") or r.get("screen") or " · ".join(x for x in (r.get("model"), r.get("dir")) if x),
            "model": r.get("model"),
            "ctx": round(r["ctx"]) if isinstance(r.get("ctx"), (int, float)) else None,
            "b5h": pct(u.get("five_hour")), "b7d": pct(u.get("seven_day")), "size": "",
            # single: no account chip, no move between accounts (the card's agy chip says it)
            "account": {"slot": "agy", "plan": u.get("plan"), "five_hour": u.get("five_hour"),
                        "seven_day": u.get("seven_day"), "single": True, "agent": "agy"},
            "lease": None, "managed": False, "project": r.get("project"),
            "since_s": r.get("since_s"), "stuck": r.get("stuck"),
            **_asks_meanwhile({"sessionId": f"agy:{cid}"}, state, asked)})
    return out, [{k: u.get(k) for k in keep} for u in usage], down


def agy_status():
    """(sessions, account_usage entries, unreachable) for /api/status."""
    rows, usage, down = _fetch_agy_raw()
    return _format_agy_status(rows, usage, down)


_DEFAULT_AGY_STATUS = agy_status


def agy_session_target(name):
    """(host, user) of the agy session `name`, or None."""
    import agy
    try:
        return agy.session_names().get(name) if agy.hosts() else None
    except Exception as e:
        log.warning("agy lookup failed: %s", e)
        return None


_DEFAULT_AGY_SESSION_TARGET = agy_session_target
_OUTSIDE = "it runs in a terminal outside tmux: it can be read here, not typed into"


# ══════════════════════════════════════════════════════════════════════════════
# Routes
# ══════════════════════════════════════════════════════════════════════════════

_analytics = {"version": "", "body": b"", "gzip": b"", "about": ""}      # what dashboard_refresher made last
_analytics_locks = {}
_shell = {"key": None, "parts": None}


async def _make_analytics():
    """The data of the analytics (about 0.9 s: git processes for the registry, scans of the session store)."""
    from dashboard_data import generate_dashboard_data
    data = await asyncio.to_thread(generate_dashboard_data)
    body = f"const D = {json.dumps(data)};".encode()
    s = data.get("summary") or {}
    _analytics.update(body=body, gzip=webpage.gzip(body), version=hashlib.sha256(body).hexdigest()[:12], about=(
        f"Generated {str(data.get('generated_at') or '')[:16].replace('T', ' ')} UTC<br>"
        f"{int(s.get('total_sessions') or 0):,} sessions / {int(s.get('projects') or 0):,} projects (90d)"))


def _page_shell():
    """(before the first list, after it): made again when a file of the page, the data or the palette changes."""
    import palette
    from dashboard import _build_html
    colours = palette.css()
    key = (webpage.state(), _analytics["version"], colours)
    if _shell["key"] != key:
        rest = f"<style>{colours}</style>\n" + webpage.read_web("live.html")
        _shell.update(key=key, parts=webpage.page(
            _build_html("null"), rest, f"/analytics.js?v={_analytics['version']}", _analytics["about"]))
    return _shell["parts"]


async def _first_list():
    """The session list as the first frame of /ws/sessions has it."""
    feed = _list_feeds.get(asyncio.get_running_loop())
    if feed and feed.state:
        return feed.whole()
    now = time.time()
    cards, top = livelist.shape(await _status(max_age=1e9), now)
    return {"now": round(now), "all": cards, "top": top}


FIRST_LIST_SECS = 1.0       # a page without its list asks for it itself


async def handle_index(request):
    """The page, with the session list in it (lib/webpage.py). What is before the list goes out at once."""
    look = asyncio.ensure_future(_first_list())
    before, after = _page_shell()
    s = request.get("signin")
    if s and s.foreign:
        before = webpage.foreign(before, s.until - time.time(), signin.FOREIGN_IDLE)
    stream = webpage.Stream(request.headers.get("Accept-Encoding", ""))
    resp = web.StreamResponse(headers={"Content-Type": "text/html; charset=utf-8", "Vary": "Accept-Encoding"})
    if stream.gz:
        resp.headers["Content-Encoding"] = "gzip"
    _security_headers(request, resp)
    await resp.prepare(request)
    await resp.write(stream.part(before))
    done, _ = await asyncio.wait({look}, timeout=FIRST_LIST_SECS)
    first = None
    if done:
        try:
            first = look.result()
        except Exception as e:
            log.warning("the first list: %s: %s", type(e).__name__, e)
    await resp.write(stream.part(webpage.script_data(first) + after, last=True))
    return resp


async def handle_analytics(request):
    """The data of the analytics as a script. The page names it by its version."""
    async with _loop_lock(_analytics_locks):
        if not _analytics["body"]:                   # the refresher has not made it yet
            await _make_analytics()
    if request.query.get("v") == _analytics["version"]:
        request["keeps"] = True
    resp = web.Response(body=_analytics["body"], content_type="text/javascript", charset="utf-8", headers={"Vary": "Accept-Encoding"})
    if "gzip" in request.headers.get("Accept-Encoding", ""):
        resp.body = _analytics["gzip"]
        resp.headers["Content-Encoding"] = "gzip"
    return resp


async def handle_asset(request):
    """A file of /app/ or /vendor/, packed. A request that names the present build may keep it."""
    root = webpage.WEB if request.path.startswith("/app/") else webpage.VENDOR
    got = await asyncio.to_thread(webpage.packed, root, request.match_info["name"], request.headers.get("Accept-Encoding", ""))
    if got is None:
        raise web.HTTPNotFound()
    body, ctype, key, how = got
    if request.query.get("v") == webpage.build_id():
        request["keeps"] = True
    headers = {"ETag": f'"{key}{how}"', "Vary": "Accept-Encoding"}
    if request.headers.get("If-None-Match") == headers["ETag"]:
        return web.Response(status=304, headers=headers)
    if how:
        headers["Content-Encoding"] = how
    return web.Response(body=body, content_type=ctype, charset="utf-8" if ctype.startswith("text/") else None, headers=headers)


def _read_proc_env(pid, env_cache=None):
    """Read /proc/<pid>/environ at most once per PID per sweep. Returns (ok, env_dict)."""
    if env_cache is not None and pid in env_cache:
        return env_cache[pid]
    try:
        with open(f"/proc/{int(pid)}/environ", "rb") as f:
            raw = f.read().split(b"\0")
        parsed = {}
        for item in raw:
            if b"=" in item:
                k, v = item.split(b"=", 1)
                parsed[k.decode(errors="replace")] = v.decode(errors="replace")
        res = (True, parsed)
    except (OSError, ValueError, TypeError):
        res = (False, {})
    if env_cache is not None:
        env_cache[pid] = res
    return res


def account_fields(rec, sl, ls, env_cache=None):
    """The account slot, lease and clanker marker of one session, read from its
    process (CLAUDE_CONFIG_DIR, CLANKER_SESSION) and the registry dir that holds
    its record — never from a state file (docs/SESSION-ACCOUNTS.md 5.4)."""
    if not rec:
        return {"account": None, "lease": None, "managed": False}
    pid = rec["pid"]
    if env_cache is not None:
        ok, env = _read_proc_env(pid, env_cache)
        if ok:
            cfg = env.get("CLAUDE_CONFIG_DIR") or None
            s = accounts.slot_of_dir(cfg, sl)
            if s is None:
                s = {"id": "?", "real": accounts._real(cfg), "plan": None, "home": False,
                     "usable": False, "why": f"config dir {cfg} is not a known slot", "warnings": []}
            managed = "CLANKER_SESSION" in env
        else:
            s = None
            managed = False
    else:
        s = accounts.slot_of_pid(pid, sl)
        managed = accounts.proc_env_value(pid, "CLANKER_SESSION") is not None
    if s is None and rec.get("slot"):
        s = accounts.get(rec["slot"], sl)
    acct = None if s is None else {
        "slot": s["id"], "plan": s.get("plan"), "five_hour": s.get("five_hour"),
        "seven_day": s.get("seven_day"), "single": bool(s.get("single"))}
    l = accounts.lease_of_pid(pid, ls)
    lease = None if not l else {"id": l.get("id"), "kind": l.get("kind") or "job",
                                "holder": l.get("holder"), "warnings": len(l.get("warnings") or [])}
    return {"account": acct, "lease": lease, "managed": managed}


def account_usage(sl, sessions):
    """Every account worth showing on the dashboard (not empty): 5h/7d figures,
    resets, freshness and how many tmux sessions run Claude on it."""
    names = {}
    for s in sessions:
        a = s.get("account") or {}
        if a.get("slot"):
            names.setdefault(a["slot"], set()).add(s.get("session"))
    keep = ("id", "status", "plan", "usable", "why", "warnings", "five_hour", "seven_day", "resets_at",
            "figure_at", "figure_source", "stale", "windows", "home")
    return [usage_figures.with_sessions({k: s.get(k) for k in keep}, len(names.get(s["id"], ())))
            for s in sl if s["status"] not in ("empty", "?") and not s.get("single")]


def _slots_and_leases():
    sl, _err = accounts.slots_display()
    try:
        ls = accounts.leases()
    except accounts.AccountsError:
        ls = []
    return sl, ls


PROJECT_NAME_TTL = 600
_project_names = {}       # cwd -> (project or None, read at)


def _project_name(cwd):
    """The registered project that holds `cwd`, or None. Finding it runs git, so the
    answer is kept for PROJECT_NAME_TTL."""
    if not cwd:
        return None
    now = time.time()
    hit = _project_names.get(cwd)
    if hit is None or now - hit[1] > PROJECT_NAME_TTL:
        import session_flow
        try:
            name = session_flow.project_of(cwd)[0]
        except Exception as e:                     # an unreadable registry: the card has no project
            log.warning("project of %s: %s", cwd, e)
            name = None
        if len(_project_names) > 500:
            _project_names.clear()
        hit = _project_names[cwd] = (name, now)
    return hit[0]


def _bare_shells():
    """The names of the bare shells that clanker started and keeps: the boot map's
    entries outside every project (a Claude session always runs in one,
    lib/session_flow.py). Every other tmux session without an agent stays unlisted."""
    from tmux_manager import startup_entries
    return {n for n, path in startup_entries().items() if _project_name(os.path.expanduser(path)) is None}


def _shell_card(p):
    """A bare shell, shaped as a /api/status entry: idle at its prompt, working while a
    program runs in it."""
    from newsession import SHELLS
    last = next((ln.strip() for ln in reversed(capture_pane_tail(p["target"], lines=12).split("\n")) if ln.strip()), "")
    busy = p["command"] not in SHELLS
    return {"session": p["session"], "target": p["target"], "title": p["title"], "command": "shell",
            "agent": "shell", "state": "working" if busy else "idle", "substate": "", "detail": "",
            "since_s": None, "registered": True, "agents": 0,
            "preview": _SGR_RE.sub("", f"runs {p['command']}: {last}" if busy else last)[:120],
            "model": None, "ctx": None, "b5h": None, "b7d": None, "size": f"{p['width']}x{p['height']}",
            "project": None, "account": None, "lease": None, "managed": False}


def _open_questions():
    try:
        return pingledger.open_questions()
    except Exception as e:
        log.warning("open questions: %s", e)
        return {}


def _asks_meanwhile(rec, state, asked):
    """A working session that has put a question to the operator (its agents or background
    commands go on) is one that waits for them: the same as its ping says."""
    q = asked.get(str((rec or {}).get("sessionId"))) if state == "working" else None
    return {"state": "waiting", "substate": "question", "detail": q, "preview": q} if q else {}


def _shell_rest_override(rec, now, preview=""):
    """When `rec.get('status') == 'shell'` comes from a standing background shell (e.g. a dev
    server) while the session's transcript has actually settled at rest for >=12s, surface its
    true rest state ('done' | 'waiting') with substate='shells' instead of staying 'working'."""
    if not rec or rec.get("status") != "shell":
        return None
    if preview:
        wsub, _agents, _ = classify_working_state(preview)
        if wsub in ("subagents", "compacting"):
            return None
    status_ms = rec.get("statusUpdatedAt") or 0
    if (now - status_ms / 1000.0) < 12:
        return None
    import turns
    tp = turns.transcript_path(rec)
    tp_exists = bool(tp and os.path.isfile(tp))
    try:
        mtime_ms = int(os.path.getmtime(tp) * 1000) if tp_exists else 0
    except OSError:
        mtime_ms = 0
        tp_exists = False
    if status_ms > max(rec.get("promptedAt") or 0, mtime_ms) + 5000:
        return None
    why, detail = turns.claude_rest(rec)
    if why not in ("done", "waiting", "limit", "error"):
        return None
    if not tp_exists and (why, detail) == ("waiting", ""):
        return None
    return ("done" if why == "done" else "waiting"), "shells", detail


def _paneless_rest(rec, now=None):
    """Why a session without a pane is at rest, as rest_state tells it for one in a pane."""
    st = record_state(rec)
    if st == "working":
        shell_rest = _shell_rest_override(rec, time.time() if now is None else now)
        if shell_rest is None:
            return {}
        state, substate, detail = shell_rest
        return {"state": state, "substate": substate, "detail": detail, **({"preview": detail} if detail else {})}
    if st != "waiting":
        return {}
    state, substate, detail = rest_state("", rec)
    return {"state": state, "substate": substate, "detail": detail, **({"preview": detail} if detail else {})}


_ENV_KEYS = ("CLAUDE_CONFIG_DIR", "CLANKER_SESSION")     # what account_fields() reads of it
_proc_envs = {}            # (pid, start time) -> what _read_proc_env() said of a live Claude


@functools.lru_cache(256)
def _tail_facts(tail):
    """(last activity, model, context %, 5 h %, 7 d %) that a pane's tail shows."""
    plain = _SGR_RE.sub("", tail)
    model = ctx = b5h = b7d = None
    for line in reversed(plain.split("\n")):
        if "ctx:" not in line:
            continue
        m = re.search(r"ctx:(\d+)%", line)
        if not m:
            continue
        ctx = int(m.group(1))
        model = line.split(" | ", 1)[0].strip() or None
        m = re.search(r"5h:(\d+)%", line)
        if m:
            b5h = int(m.group(1))
        m = re.search(r"7d:(\d+)%", line)
        if m:
            b7d = int(m.group(1))
        break
    return _last_activity_line(plain)[:120], model, ctx, b5h, b7d


def _collect_local_status():
    """Synchronous sweep of local tmux panes, registry, and accounts (runs off-loop)."""
    panes = list_panes()
    sl, ls = _slots_and_leases()
    registry = claude_registry.read_all(sl)
    # the environment of a process does not change: one that is known is not read again
    env_cache = {r["pid"]: _proc_envs[k] for r in registry if (k := (r["pid"], r.get("procStart"))) in _proc_envs}
    sessions = []
    matched_pids = set()
    now_ts = time.time()
    asked = _open_questions()
    agents_in = {p["session"] for p in panes if p["command"] == "claude"}
    shells = _bare_shells() - agents_in
    tails = _pane_tails([p for p in panes if p["command"] == "claude"])
    for p in panes:
        if p["command"] != "claude":
            if p["session"] in shells:
                shells.discard(p["session"])               # one card for a shell with several panes
                sessions.append(_shell_card(p))
            continue
        rec = registry_record(p, registry)
        if rec is not None:
            matched_pids.add(rec.get("pid"))
        state = record_state(rec)
        preview = tails[p["pane_id"]]
        substate = ""
        agents = 0
        detail = ""
        if state == "waiting":
            state, substate, detail = rest_state(preview, rec)
        elif state == "working":
            shell_rest = _shell_rest_override(rec, now_ts, preview)
            if shell_rest is not None:
                state, substate, detail = shell_rest
            else:
                wsub, agents, _ = classify_working_state(preview)
                substate = "" if wsub == "working" else wsub
        preview_line, model, ctx, b5h, b7d = _tail_facts(preview)
        changed = ((rec or {}).get("statusUpdatedAt") or 0) / 1000
        sessions.append({
            "session": p["session"],
            "target": p["target"],
            "title": p["title"],
            "command": p["command"],
            "state": state,
            "substate": substate,
            "detail": detail,
            "since_s": round(max(0, now_ts - changed)) if changed else None,
            "since": int(changed) or None,
            "registered": rec is not None,
            "agents": agents,
            "preview": detail or preview_line,
            "model": model,
            "ctx": ctx,
            "b5h": b5h,
            "b7d": b7d,
            "size": f"{p['width']}x{p['height']}",
            "project": _project_name((rec or {}).get("cwd")),
            **account_fields(rec, sl, ls, env_cache=env_cache),
            **_asks_meanwhile(rec, state, asked),
        })

    sessions.extend(paneless_sessions(registry, matched_pids,
                                      annotate=lambda r: (lambda pr=_paneless_rest(r, now_ts): {
                                          "project": _project_name(r.get("cwd")),
                                          **account_fields(r, sl, ls, env_cache=env_cache),
                                          **pr,
                                          **_asks_meanwhile(r, pr.get("state") or record_state(r), asked),
                                      })()))
    _proc_envs.clear()
    _proc_envs.update({(r["pid"], r.get("procStart")): (True, {k: v for k, v in env_cache[r["pid"]][1].items() if k in _ENV_KEYS})
                       for r in registry if env_cache.get(r["pid"], (False,))[0]})
    return sessions, sl, accounts.enabled()


async def _status(max_age=4.0):
    """The local and the remote agy sessions, the accounts and what was not reached (single-flight,
    kept for 2 s). The agy part is `max_age` s old at most."""
    async with _loop_lock(_status_locks):
        cached = _status_cache.get()
        if cached:
            return cached

        async def _get_agy():
            if agy_status is not _DEFAULT_AGY_STATUS:
                return await asyncio.to_thread(agy_status)
            rows, usage, down = await _agy_snapshot(max_age)
            return _format_agy_status(rows, usage, down)

        (sessions, sl, acct_enabled), agy_res = await asyncio.gather(
            asyncio.to_thread(_collect_local_status), asyncio.wait_for(_get_agy(), timeout=20),
            return_exceptions=True
        )
        if isinstance(sessions, BaseException):
            raise sessions
        if isinstance(agy_res, BaseException):
            log.warning("agy status: %s", agy_res)
            agy_sessions, agy_usage, agy_down = (
                [], [], [{"host": "?", "error": str(agy_res) or type(agy_res).__name__}]
            )
        else:
            agy_sessions, agy_usage, agy_down = agy_res

        usage_rows = account_usage(sl, sessions) + agy_usage
        sessions.extend(agy_sessions)
        result = {"sessions": sessions, "ntfy_configured": bool(_effective_ntfy_topic()),
                  "accounts": acct_enabled, "account_usage": usage_rows,
                  "unreachable": agy_down}
        _status_cache.set(result)
        return result


async def handle_status(request):
    """Return current tmux + remote agy session status (single-flight, cached 2s)."""
    resp = web.json_response(await _status())
    resp.enable_compression()
    return resp


# ── The list as changes, for a page that watches it (lib/livelist.py) ──

LIST_AGY_SECS = 5           # how often an agy host is asked while somebody watches the list
_list_feeds = {}            # event loop -> its livelist.Feed


async def _list_look():
    """/api/status as it is now. An agy host is not waited for: _list_events asks it, and its answer is news."""
    _status_cache.set(None)
    return await _status(max_age=1e9)


def _list_touch(*_):
    """Something of the list has changed: whoever watches it hears it now."""
    for feed in _list_feeds.values():
        feed.touch()


async def _list_events():
    """While somebody watches: the files that tell of a changed session, and the agy hosts."""
    folders = [(d, None) for _slot, d in accounts.sessions_dirs((await asyncio.to_thread(accounts.slots_or_home))[0])]
    with _changes(*folders, then=_list_touch):
        while True:
            try:
                await _agy_snapshot(LIST_AGY_SECS - 0.5)
            except Exception as e:
                log.warning("agy for the list: %s", e)
            await asyncio.sleep(LIST_AGY_SECS)


async def handle_list(request):
    """WebSocket: the session list, then what changes in it. The page may send {"type": "ping"}, or
    {"type": "look"} after it did something that changes the list."""
    if not _ws_origin_ok(request):
        return web.Response(status=403, text="Origin not allowed")
    ws = PageSocket(heartbeat=30, compress=True)
    await ws.prepare(request)
    await ws.send_str(json.dumps({"build": webpage.build_id()}))      # an older page loads itself again
    loop = asyncio.get_running_loop()
    feed = _list_feeds.setdefault(loop, livelist.Feed(_list_look))
    if not feed.watchers:
        feed.events = asyncio.create_task(_list_events())
    q = await feed.watch()

    async def send():
        while True:
            try:
                frame = await asyncio.wait_for(q.get(), VIEW_HEARTBEAT_SECS)
            except asyncio.TimeoutError:
                frame = {"type": "hb"}
            if q.qsize() > 20:                       # a slow line: the list as it is, not each step to it
                while not q.empty():
                    q.get_nowait()
                frame = feed.whole()
            await ws.send_str(json.dumps(frame, separators=(",", ":")))
    out = asyncio.create_task(send())
    try:
        async for msg in ws:
            if msg.type == web.WSMsgType.TEXT and '"ping"' in msg.data:
                await ws.send_str('{"type":"pong"}')
            elif msg.type == web.WSMsgType.TEXT and '"look"' in msg.data:
                feed.touch()
    finally:
        out.cancel()
        feed.leave(q)
        if not feed.watchers:
            feed.events.cancel()
            _list_feeds.pop(loop, None)
    return ws


READER_WAIT_MAX = 25.0      # s: the longest one request of Chat waits for news
READER_STEP = 0.5           # s: between two looks at the transcript's size without a file event
_SRC_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


READER_KNOWN_SECS = 5       # Chat asks again and again: whose session a name is, is looked up so often
_reader_known = {}          # session name -> (looked up at, its record)


def _reader_session(name, again=False):
    """(found, record) of a local session: its Claude's registry record, or None (a shell,
    or a Claude that has not written one). Never a guess from the folder: with two sessions
    in one project that showed the other one's conversation. `again`: a page that follows the
    session asks, and gets the record that it had, as it is on disk now."""
    at, rec = _reader_known.get(name, (0.0, None)) if again else (0.0, None)
    rec = _reader_record_now(rec) if rec and time.monotonic() - at < READER_KNOWN_SECS else None
    if rec:
        return True, rec
    found, rec = _reader_lookup(name)
    if rec:
        if len(_reader_known) > 100:
            _reader_known.clear()
        _reader_known[name] = (time.monotonic(), rec)
    return found, rec


def _reader_lookup(name):
    rec = paneless_record(name)
    if rec:
        return True, rec
    panes = list_panes()
    names = {p["session"] for p in panes}
    if name not in names:
        name = _bg_pane_session(name, panes) or _renamed_to(name, names)
    mine = [p for p in panes if p["session"] == name]
    registry = read_session_registry() if mine else []
    recs = [r for r in (registry_record(p, registry) for p in mine) if r]
    return bool(mine), (recs[0] if recs else None)


def _reader_record_now(rec):
    """`rec` as Claude has it on disk now; None when it is gone, or its process is (a killed
    Claude leaves its record behind)."""
    try:
        if not claude_registry.alive(rec):
            return None
        with open(os.path.join(rec["sessions_dir"], f"{rec['pid']}.json")) as f:
            return dict(rec, **json.load(f))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _gone(request):
    """The page left, or the server stops: nobody waits for this answer."""
    return _reader_stop[0] or request.transport is None or request.transport.is_closing()


_reader_stop = [False]


async def _reader_shutdown(app):
    _reader_stop[0] = True      # a waiting request must not hold up a restart


class PageSocket(web.WebSocketResponse):
    """A WebSocket of an open page. Known, because aiohttp waits for each one at its own end:
    a restart with one open page took 42 to 91 s (2026-12-24)."""
    open = weakref.WeakSet()

    async def prepare(self, request):
        w = await super().prepare(request)
        self.open.add(self)
        return w


STOP_SECS = 5               # for what still runs at a stop; then it is cancelled


_socket_tasks = weakref.WeakSet()      # the requests that a WebSocket serves, of the spectator and the proxy too


@web.middleware
async def socket_middleware(request, handler):
    if request.headers.get("Upgrade", "").lower() == "websocket":
        _socket_tasks.add(asyncio.current_task())
    return await handler(request)


async def _sockets_shutdown(app):
    """The pages hear that the server goes, and connect again by themselves."""
    ends = [asyncio.create_task(w.close(code=1012, message=b"The dashboard restarts")) for w in list(PageSocket.open)]
    if ends:
        await asyncio.wait(ends, timeout=2)
    for t in list(_socket_tasks):
        t.cancel()


async def _reader_local(request, _reader, rec, q):
    """Chat's answer for a local Claude session; with q["wait"], when there is news."""
    import turns
    end = time.monotonic() + q["wait"]
    offset = q["offset"]
    while True:
        path = await asyncio.to_thread(turns.transcript_path, rec)
        # watched from before the read on: nothing is written between the two unseen
        with _changes(*[(path, None), (rec.get("sessions_dir"), f"{rec.get('pid')}.json")] if path and q["wait"] else []) as news:
            status = rec.get("status")
            src = str(rec.get("sessionId") or "")
            if not path:
                out = {"units": [], "error": "no-transcript"}
            elif q["find"]:
                out = await asyncio.to_thread(_reader.find, path, q["find"])
            elif q["said"]:
                return {**await asyncio.to_thread(_reader.said, path, q["before"]), "agent": "cc", "src": src}
            elif q["before"] is not None:
                out = await asyncio.to_thread(_reader.parse_window, path, q["before"], q["until"])
            else:
                same = not q["src"] or q["src"] == src        # /clear starts another transcript
                out = await asyncio.to_thread(_reader.parse_tail, path, offset if same else None)
            out.update(agent="cc", src=src, status=status, waiting_for=rec.get("waitingFor") or "")
            if (out.get("units") or out.get("reset") or out.get("error") or q["find"] or q["before"] is not None
                    or status != q["status"]):
                return out
            offset = out["offset"]
            while True:                                       # nothing new: look at the file's size only
                if time.monotonic() >= end or _gone(request):
                    return out
                try:
                    await asyncio.wait_for(news.wait(), READER_STEP)
                    news.clear()
                except asyncio.TimeoutError:
                    pass
                now = _reader_record_now(rec)
                if now is None:
                    return dict(out, more=True)               # it ended: ask again at once, and hear it
                if (now.get("status"), now.get("sessionId")) != (status, rec.get("sessionId")):
                    rec = now
                    break
                try:
                    if os.path.getsize(path) != out["size"]:
                        break
                except OSError:
                    return out


async def _reader_remote(request, _reader, row, q):
    """The same for an agy session: one ssh call waits on its host for the file to grow."""
    host_name, user = row.get("host"), row.get("user")
    cid = row.get("conversation_id") or ((row.get("session_ids") or [None])[0])
    base = {"agent": "agy", "src": str(cid or "")}
    path = row.get("transcript_path") or ""
    if not path and cid:
        path = await asyncio.to_thread(_reader.resolve_remote_agy_transcript, host_name, user, cid=cid)
    if not path:
        return {"units": [], "error": "no-transcript", **base}
    if q["find"]:
        return {**await asyncio.to_thread(_reader.find_remote, host_name, user, path, q["find"]), **base}
    if q["said"]:
        return {**await asyncio.to_thread(_reader.said_remote, host_name, user, path, q["before"]), **base}
    if q["before"] is not None:
        return {**await asyncio.to_thread(
            _reader.parse_remote_window, host_name, user, path, q["before"], q["until"]), **base}
    offset = q["offset"] if not q["src"] or q["src"] == base["src"] else None
    if q["wait"] and offset is not None:
        was = {"waiting": True, "quiet": False}.get(q["status"])
        got = await _reader_remote_wait(request, host_name, user, q["wait"], _reader.remote_wait_cmd(
            path, offset, row.get("pane_id"), was, q["wait"]))
        if got is not None:
            status = {True: "waiting", False: "quiet"}.get(got.get("asks"), "")
            return {**await asyncio.to_thread(_reader.news, got), **base, "status": status}
    out = await asyncio.to_thread(_reader.parse_remote_tail, host_name, user, path, offset)
    if not out["size"]:                                   # not reached, or no file yet: no reset
        out = {"units": [], "error": "no-transcript"}
    return {**out, **base}


async def _reader_remote_wait(request, host_name, user, wait, cmd):
    """What `cmd` (_reader.remote_wait_cmd) says on the host, or None: ask in the plain way."""
    import remote
    host = remote.hosts().get(host_name)
    if not host or remote.down_since(host, user):
        return None
    proc = await asyncio.create_subprocess_exec(
        *remote.ssh_argv(host, user), cmd,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    talk = asyncio.ensure_future(proc.communicate())
    try:
        end = time.monotonic() + wait + 10
        while not talk.done() and time.monotonic() < end and not _gone(request):
            await asyncio.wait([talk], timeout=1)
        if not talk.done():
            return None
        r = json.loads(talk.result()[0])
        return None if r.get("reset") or r.get("missing") else r
    except ValueError:
        return None
    finally:
        if proc.returncode is None:
            proc.kill()
        if not talk.done():
            talk.cancel()


async def handle_reader(request):
    """Chat: a session's conversation as message units (lib/reader.py, docs/MOBILE-READER.md),
    for local Claude Code and remote Antigravity (`agy`) sessions.

      ?offset=N&src=S  what came after byte N of transcript S; `reset` when S is no longer it
      &wait=T&st=X     answer when there is news (or Claude's status is not X), at most T s
      ?before=N        the page of older units that ends at N (&until=M: all back to M)
      ?find=words      where the whole conversation says it
      ?said=1          what the person wrote, the newest 40 (&before=N: older ones)

    `error`: "no-transcript" (the session is there, a conversation is not), "ended" (no such
    session) or "unreachable" (an agy host did not answer). The page keeps what it shows."""
    name = request.match_info["session"]
    if name.startswith("web-") or not _SESSION_NAME_RE.match(name):
        return web.json_response({"error": "invalid session name"}, status=400)
    arg = request.query.get
    num = lambda k: int(arg(k)) if (arg(k) or "").isdigit() else None
    q = {"offset": num("offset"), "before": num("before"), "until": num("until") or 0,
         "wait": min(num("wait") or 0, READER_WAIT_MAX), "status": arg("st") or None,
         "find": (arg("find") or "")[:200], "said": arg("said") == "1", "src": arg("src") if _SRC_RE.match(arg("src") or "") else None}
    import reader as _reader
    found, rec = await asyncio.to_thread(_reader_session, name, bool(q["wait"]))
    if rec:
        out = await _reader_local(request, _reader, rec, q)
    elif found:
        out = {"units": [], "error": "no-transcript", "agent": "cc"}
    else:
        row = await _find_agy_row(name)
        if row is not None:
            name = row.get("name") or name
            out = await _reader_remote(request, _reader, row, q)
        else:
            down = (await _agy_snapshot())[2]
            out = {"units": [], "error": "unreachable" if down else "ended", "agent": "cc"}
    out["session"] = name
    resp = web.json_response(out)
    resp.enable_compression()
    return resp


_ACTIONS_TTL = 600.0              # s: a skill that is new in the project shows after this
_actions_cache = {}               # (agent, folder, account or host) -> (read at, answer)


async def handle_actions(request):
    """What a person can run and press in this session: {agent, commands, keys} (lib/webkeys.py)."""
    name = request.match_info["session"]
    if name.startswith("web-") or not _SESSION_NAME_RE.match(name):
        return web.json_response({"error": "invalid session name"}, status=400)
    found, rec = await asyncio.to_thread(_reader_session, name)
    row = None if found else await _find_agy_row(name)
    if not found and row is None:
        return web.json_response({"error": "no such session"}, status=404)
    if row is not None:
        key, ask = ("agy", row.get("dir") or "", row["host"]), lambda: webkeys.agy_actions(row["host"], row.get("user"), row.get("dir"))
    elif rec:
        key, ask = ("cc", rec.get("cwd") or "", rec.get("slot")), lambda: _cc_actions(rec)
    else:                                                  # a bare shell
        return web.json_response({"agent": "shell", "commands": [], "keys": webkeys.shell_keys()})
    was = _actions_cache.get(key)
    if not was or time.monotonic() - was[0] > (_ACTIONS_TTL if not was[1].get("error") else 20):
        was = _actions_cache[key] = (time.monotonic(), await asyncio.to_thread(ask))
    resp = web.json_response(was[1])
    resp.enable_compression()
    return resp


def _cc_actions(rec):
    import wrap
    try:
        claude, cwd = wrap.find_claude(os.environ), rec.get("cwd") or ""
        if not claude or not os.path.isdir(cwd):
            raise RuntimeError("no `claude` found on this machine" if not claude else f"no folder {cwd}")
        sl, _err = accounts.slots_or_home()
        slot = next((s for s in sl if s["id"] == rec.get("slot")), None)
        return webkeys.cc_actions(webkeys.ask_claude(claude, cwd, slot["config_dir"] if slot and not slot["home"] else None))
    except RuntimeError as e:
        log.warning("Command list of Claude: %s", e)
        return {**webkeys.cc_actions({}), "error": str(e)}


def capture_pane_ansi(target, scrollback=False, scrollback_lines=400):
    """Capture pane content with ANSI escape codes.

    If scrollback=True, captures the last `scrollback_lines` of history (not the
    whole buffer) so opening a long-lived session paints fast and the first
    WebSocket frame stays small on mobile. Otherwise captures only the visible screen.
    """
    try:
        more = ["-S", f"-{int(scrollback_lines)}"] if scrollback else []
        return _tmux_out("capture-pane", "-e", "-p", "-t", target, *more)
    except Exception:
        return ""


_CURSOR_MARK = "@@clanker-cursor "   # between a screen and the cursor's place on it (tmux prints no control character)
_CURSOR = "#{cursor_x},#{cursor_y},#{cursor_flag}"


def _capture_with_cursor(target, _scrollback=False):
    """The visible screen and the cursor's place, both of one moment."""
    try:
        return subprocess.check_output(
            ["tmux", "capture-pane", "-e", "-p", "-t", target, ";",
             "display-message", "-p", "-t", target, _CURSOR_MARK + _CURSOR],
            stderr=subprocess.DEVNULL, text=True, timeout=3)
    except Exception:
        return ""


# Both WS endpoints reach a `claude --dangerously-skip-permissions` shell, so guard
# hard. These limits + allowlist + Origin check are the terminal-bridge hardening.
MAX_BRIDGES = 16         # concurrent PTY bridges (each = tmux session + PTY + child); enough for a tiled grid
MAX_VIEWS = 48           # concurrent capture-pane viewers: a wall of tiles takes up to 9 of them
_view_count = 0

# Application-level heartbeat for BOTH live sockets (2026-08-15). The capture
# stream only emits a frame when the pane CHANGES and the PTY stream only when
# the shell writes, so an idle session and a dead socket were indistinguishable
# to the browser — which is why a half-open socket could sit "connected" forever
# with a frozen pane. A periodic control frame makes silence mean exactly one
# thing, which is what the client's stall watchdog keys on
# (lib/web/live.js STALL_MS, which must stay > 2x this).
VIEW_HEARTBEAT_SECS = 10
# capture_pane_ansi swallows its own errors and returns "", so a pane that moved
# or was renamed would stream blank forever against the target we resolved once
# at connect. After this many consecutive empty captures, re-resolve it (and end
# the stream honestly if the session is gone).
VIEW_EMPTY_RECHECK = 5
VIEW_FRAME_SECS = 1 / 30       # a pane that writes without a pause is looked at so often
VIEW_SETTLE_SECS = 0.003       # from the first byte of a drawing to the look
VIEW_LOOK_SECS = 2             # a look without a reason (a cleared history, a lost event)
# One send-keys burst may block this long before we call it lost. Deliberately
# short: the client is waiting on an ack, and a slow answer is worse than an
# honest failure it can retry.
VIEW_INPUT_TIMEOUT = 4      # 2 s was too short on a busy box (load 110): the text had arrived, the answer had not
# Largest literal burst accepted on the "keys" path. A compose-bar message is
# bytes; anything past this is a malformed/hostile client, not a keystroke.
VIEW_MAX_KEYS = 64 * 1024
MESSAGE_ENTER_GAP = 0.1  # s between the text of a message and its Enter
# Claude marks what it reads in one piece of about 800 characters, or as a paste, as "pasted": text
# that the person perhaps did not write. A message is typed in pieces of this size instead.
TYPED_PIECE, TYPED_GAP, TYPED_MAX = 300, 0.02, 12000
_NOT_TYPED = re.compile(r"[\x00-\x09\x0b-\x1f\x7f]")      # a tab completes, an escape interrupts
# Every input of an agy session is one ssh call of about a second: keys that follow each
# other within this time share a call.
VIEW_JOIN_SECS = 0.08

# Why a socket closes, for the page. Any other close: it connects again.
WS_GONE = 4404           # the session has ended: the page says so and stops
WS_REFUSED = 4409        # it cannot be opened now; the message says why


async def _ws_refuse(ws, why):
    await ws.close(code=WS_REFUSED, message=str(why).encode()[:120].decode("utf-8", "ignore").encode())
    return ws


async def _ws_end(ws, name):
    """Close a stream that cannot go on, with WS_GONE only when the session surely is no more:
    not when tmux gave no answer, its host is unreachable, or it goes on under a new name."""
    gone = False
    try:
        try:
            live = {p["session"] for p in await asyncio.to_thread(_read_panes)}
        except subprocess.CalledProcessError as e:
            if not re.search("no server running|error connecting", str(e.stderr)):
                raise
            live = set()
        if name not in live and _renamed_to(name, live) == name \
                and not await asyncio.to_thread(paneless_record, name):
            row = await _find_agy_row(name, allow_refresh=False) if _SESSION_NAME_RE.match(name) else None
            gone = row is None and not (await _agy_snapshot())[2]
    except Exception as e:
        log.info("Is %s gone? %s", name, e)
    log.info("Stream of %s ended (%s)", name, "session gone" if gone else "it can be opened again")
    if not ws.closed:
        await ws.close(**({"code": WS_GONE, "message": b"This session has ended"} if gone else {}))
    return ws


async def loop_run(fn, *args):
    """Run one blocking call off the event loop.

    The capture path always did this; the INPUT path called subprocess.run
    inline, so every keystroke froze the whole server for the duration of a
    tmux round trip (~5ms measured) and a 2s timeout froze it for two seconds.
    """
    return await asyncio.get_event_loop().run_in_executor(None, fn, *args)


def _pane_in_mode(target):
    """True when the pane sits in a tmux mode (copy-mode et al). Unknown -> False."""
    try:
        r = subprocess.run(["tmux", "display", "-p", "-t", target, "#{pane_in_mode}"],
                           capture_output=True, text=True, timeout=VIEW_INPUT_TIMEOUT)
        return r.returncode == 0 and r.stdout.strip() == "1"
    except (OSError, subprocess.SubprocessError):
        return False


def _runs_claude(target):
    """True when Claude is the program in the pane."""
    try:
        r = subprocess.run(["tmux", "display", "-p", "-t", target, "#{pane_current_command}"],
                           capture_output=True, text=True, timeout=VIEW_INPUT_TIMEOUT)
        return r.returncode == 0 and r.stdout.strip() == "claude"
    except (OSError, subprocess.SubprocessError):
        return False


def _tmux_arg(text):
    """tmux takes a `;` at the end of an argument for the end of the command: escape it, or
    "x = 1;" arrives without it."""
    return text[:-1] + "\\;" if text.endswith(";") else text


def _tmux_input(target, argv, heal_mode=True, paste=None):
    """Deliver ONE input burst to a pane: the argv of a send-keys, or the text `paste`. Returns (ok, err) — never raises.

    Blocking on purpose; every caller runs it off the event loop. It exists
    because the old inline `subprocess.run(..., capture_output=True)` made a
    LOST keystroke indistinguishable from a delivered one, in three ways:

      1. the exit status was discarded, so a failing send-keys looked identical
         to a working one;
      2. a pane sitting in tmux COPY-MODE routes send-keys into the copy-mode
         key table — the application never sees the keys, while capture-pane
         keeps returning content. That is exactly the "updates keep streaming
         but nothing I type arrives" shape (2026-09-10, hyperliquid pane).
         Cancel the mode first, and say so in the log;
      3. subprocess.TimeoutExpired escaped the per-frame handler and killed the
         whole socket's input loop.
    """
    healed = False
    try:
        if heal_mode and _pane_in_mode(target):
            # -X cancel is the documented way out of any pane mode. Its own
            # failure is not fatal: the send below is still worth attempting.
            subprocess.run(["tmux", "send-keys", "-X", "-t", target, "cancel"],
                           capture_output=True, timeout=VIEW_INPUT_TIMEOUT)
            healed = True
            log.info("View input: pane %s was in copy-mode — cancelled before send", target)
        cmd = (["tmux", "send-keys", "-t", target, *map(_tmux_arg, argv)] if paste is None else
               ["tmux", "load-buffer", "-b", "clanker-web", "-", ";",
                "paste-buffer", "-p", "-d", "-b", "clanker-web", "-t", target])
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=VIEW_INPUT_TIMEOUT,
                           **({} if paste is None else {"input": paste}))
        if r.returncode != 0:
            return False, (r.stderr or "").strip()[:200] or f"rc={r.returncode}"
        return True, "healed copy-mode" if healed else ""
    except subprocess.TimeoutExpired:
        return False, f"tmux send-keys timed out after {VIEW_INPUT_TIMEOUT}s"
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"{type(e).__name__}: {e}"[:200]


def _ws_origin_ok(request):
    """Fail-closed CSWSH guard for WebSocket upgrades: the Origin host must match our
    own host (or the configured BASE_URL). A missing Origin is REJECTED — every
    browser sends Origin on a WS handshake, so absence means a non-browser/forged
    client. Without this, a logged-in operator visiting a malicious page could have
    it open a socket and drive the shell (cookie rides the cross-site handshake)."""
    from urllib.parse import urlparse
    origin = request.headers.get("Origin", "")
    if not origin:
        return False
    host = urlparse(origin).hostname
    allowed = {request.host.split(":")[0]}
    if BASE_URL:
        allowed.add(urlparse(BASE_URL).hostname)
    return host in allowed


# New-session names: a leading alnum then alnum/_/- , <=64 chars. Rejects anything
# that could flag-inject into `tmux new-session` (no leading '-', no spaces/specials).
_SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def _new_project_name(data):
    """The project name of a request with `new_project: true`, slugged as the CLI slugs
    one ("My idea" -> "My-idea"), or None when nothing usable was typed."""
    from newsession import _slug
    raw = str(data.get("project") or "")
    slug = _slug(raw)
    return slug if re.search(r"[A-Za-z0-9]", raw) and _SESSION_NAME_RE.match(slug) else None


def _project_made(result, project):
    """`result` of a session that did not start in a project this request had just
    created: the project stays, so say so (the form then selects it for a retry)."""
    if result.get("error"):
        result.update(project_created=project, error=f"project '{project}' was created, but its session "
                                                     f"did not start: {result['error']}")
    return result


async def handle_session_new(request):
    """Create a fresh detached tmux session from the WebUI (claude or bare shell).

    Claude sessions launch through newsession.spawn — the one launch path: the
    `account` the user picked (required whenever account slots exist; the dialog
    never preselects one), a user lease, and a launch verified against Claude's
    own registry. A Claude session runs in the `project` the user picked (every
    Claude session belongs to a project, lib/session_flow.py); its name defaults
    to the project's. `{"new_project": true}` creates `project` first, as `clanker
    project create` does. `{"shell": true}` makes it a bare login shell at $HOME
    instead. Kept across reboots until `clanker close`. Behind the same 3-factor auth as the terminal
    bridge (this is no more privileged than the existing terminal access, which
    already reaches a skip-permissions claude)."""
    try:
        data = await request.json()
    except Exception:
        data = {}
    agent = (data.get("agent") or "cc").strip().lower()
    if agent == "agy":
        return await _session_new_agy(request, data)
    if agent != "cc":
        return web.json_response({"error": "agent is cc or agy"}, status=400)
    name = (data.get("name") or "").strip()
    bare_shell = bool(data.get("shell"))
    account = (data.get("account") or "").strip() or None
    project = (data.get("project") or "").strip() or None
    new_project = data.get("new_project") is True and not bare_shell
    if new_project:
        project = _new_project_name(data)
        if not project:
            return web.json_response({"error": "name the new project (letters, digits, - and _)"}, status=400)
    if bare_shell and not name:
        name = "sh-" + uuid.uuid4().hex[:6]
    if name and (name.startswith("web-") or not _SESSION_NAME_RE.match(name)):
        return web.json_response({"error": "invalid session name"}, status=400)
    if account is not None and not _ACCOUNT_RE.match(account):
        return web.json_response({"error": "invalid account"}, status=400)
    if not bare_shell and not project:
        return web.json_response({"error": "choose a project"}, status=400)
    if not bare_shell and not account and accounts.enabled():
        return web.json_response({"error": "choose an account"}, status=400)

    def _create():
        import session_flow
        cwd = os.path.expanduser("~")
        sname = name
        if not bare_shell:
            projs = session_flow.projects()
            if not new_project:
                if project not in projs:
                    return {"error": f"unknown project '{project}'"}
                cwd = projs[project]
            try:                    # the name ends in its agent: review → review-cc (2026-12-08)
                sname = session_flow.session_name(project, [name] if name else [])
            except (ValueError, TimeoutError) as e:
                return {"error": str(e)}
        chk = subprocess.run(["tmux", "has-session", "-t", f"={sname}"],
                             capture_output=True, timeout=5)
        if chk.returncode == 0:
            return {"error": f"session '{sname}' already exists"}
        if new_project:                      # last, after every check that can refuse the session
            try:
                cwd, err = session_flow.create_project(project)
            except Exception as e:
                log.exception("new project %s raised", project)
                err = f"project '{project}' was not created: {type(e).__name__}: {e}"
            if err:
                return {"error": err}
            log.info("New project %s (%s) created by %s", project, cwd, request.get("user", "?"))
        from newsession import spawn
        done = (lambda r: _project_made(r, project)) if new_project else (lambda r: r)
        try:
            sess, msg = spawn(name=sname, cwd=cwd, shell=bare_shell, account=account)
        except Exception as e:
            log.exception("new session %s raised", sname)
            return done({"error": f"internal error: {type(e).__name__}: {e}"})
        if not sess:
            return done({"error": msg})
        session_flow.keep(sess, cwd)
        return {"ok": True, "session": sess, "shell": bare_shell, "project": project, "message": msg}

    result = await asyncio.to_thread(_create)
    _status_cache.set(None)
    _list_touch()
    if result.get("error"):
        status = 409 if "exists" in result["error"] else 400
        return web.json_response(result, status=status)
    log.info("New %s session %s (project %s, account %s) created by %s",
             "shell" if bare_shell else "claude", result.get("session"), project or "-", account or "-",
             request.get("user", "?"))
    return web.json_response(result)


async def handle_session_close(request):
    """POST /api/session/close {session, force?} — end a bare shell that has a card, as
    `clanker close` does (it leaves the boot map too), or the shell that an agy session left
    on its host. Refused while a program runs in it, unless `force`. An agent's session is
    not closed from here."""
    try:
        data = await request.json()
    except Exception:
        data = {}
    name = str(data.get("session") or "")

    def _close():
        if name not in _bare_shells() or any(p["session"] == name and p["command"] == "claude" for p in list_panes()):
            return 1, "only a bare shell that clanker started can be ended here"
        import session_flow
        return session_flow.close(name, yes=True, force=data.get("force") is True)

    def _close_agy():
        import agy
        now = agy.inspect(name)               # agy may have started again since the page read it
        if not now or now["agy"]:
            return 1, "only a session whose agy has exited can be ended here"
        return agy.close(name, yes=True, force=data.get("force") is True)

    row = await _find_agy_row(name, allow_refresh=False) if name else None
    rc, msg = await asyncio.to_thread(_close_agy if row else _close)
    _invalidate_agy_cache()
    _status_cache.set(None)
    _list_touch()
    log.info("Close of shell %s by %s: %s", name, request.get("user", "?"), msg.splitlines()[0] if msg else rc)
    return web.json_response({"ok": rc == 0, "message": msg}, status=200 if rc == 0 else 409)


_AGY_WORD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


async def _session_new_agy(request, data):
    """POST /api/session/new {agent: "agy", project, name?, host?, new_project?} — agy in a
    new tmux session on the Antigravity host that has the project (lib/agy.py start, as
    `clanker new agy <project> [name]`); `new_project` creates it on that host first. agy has no accounts (owner 2026-11-29) and a
    plain shell on a remote host is not a session, so both are refused. The terminal
    then attaches over ssh (RemotePtyBridge)."""
    name = (data.get("name") or "").strip()
    project = (data.get("project") or "").strip()
    host = (data.get("host") or "").strip()
    if data.get("shell"):
        return web.json_response({"error": "a bare shell runs on this box: choose cc for it"}, status=400)
    if (data.get("account") or "").strip():
        return web.json_response({"error": "agy has no accounts (it runs on its host's own login)"}, status=400)
    new_project = data.get("new_project") is True
    if new_project:
        project = _new_project_name(data)
        if not project:
            return web.json_response({"error": "name the new project (letters, digits, - and _)"}, status=400)
    if not project:
        return web.json_response({"error": "choose a project"}, status=400)
    # a sanity check only: the project must also be one the host has (below)
    if not _AGY_WORD_RE.match(project) or (host and not _AGY_WORD_RE.match(host)):
        return web.json_response({"error": "invalid project or host"}, status=400)
    if name and (name.startswith("web-") or not _SESSION_NAME_RE.match(name)):
        return web.json_response({"error": "invalid session name"}, status=400)

    def _create():
        import agy
        reads = agy.read_all()
        down = [f"{r['host']['name']} unreachable: {r['error']}" for r in reads if r["error"]]
        cands = [r for r in reads if not r["error"] and (new_project or project in agy.projects(r["host"], r))
                 and (not host or r["host"]["name"] == host)]
        if not cands and new_project:
            return {"error": "no Antigravity host to create it on" + (f" ({'; '.join(down)})" if down else "")}
        if not cands:
            return {"error": f"project '{project}' is on no Antigravity host" + (f" ({'; '.join(down)})" if down else "")}
        if len(cands) > 1:
            return {"error": ("several Antigravity hosts" if new_project else f"'{project}' is on several hosts")
                    + f" ({', '.join(r['host']['name'] for r in cands)}): choose one"}
        if name:
            import session_flow             # the name ends in its agent: review → review-agy (2026-12-08)
            full, err = session_flow.with_agent(name, "agy")
            if err:
                return {"error": err}
            if full in set(agy.session_names(reads)) | agy.local_names():
                return {"error": f"session '{full}' already exists"}
        h = cands[0]["host"]
        if new_project:
            if project in agy.projects(h, cands[0]):
                return {"error": f"project '{project}' already exists on {h['name']}: choose it in the list"}
            where, err = agy.create_project(h, project)
            if err:
                return {"error": err}
            log.info("New project %s on %s (%s) created by %s", project, h["name"], where, request.get("user", "?"))
        done = (lambda r: _project_made(r, project)) if new_project else (lambda r: r)
        try:
            sess, msg = agy.start(h["name"], project, [name] if name else [])
        except Exception as e:
            log.exception("new agy session %s raised", name or project)
            return done({"error": f"internal error: {type(e).__name__}: {e}"})
        if not sess:
            return done({"error": msg})
        return {"ok": True, "session": sess, "agent": "agy", "host": h["name"], "project": project, "message": msg}

    result = await asyncio.to_thread(_create)
    _status_cache.set(None)
    _list_touch()
    _invalidate_agy_cache()
    if result.get("error"):
        return web.json_response(result, status=409 if "exists" in result["error"] else 400)
    log.info("New agy session %s (project %s, host %s) created by %s", result["session"], project,
             result["host"], request.get("user", "?"))
    return web.json_response(result)


_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_SWITCH_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


async def handle_accounts(request):
    """GET /api/accounts — the slots for the pickers, with live login state."""
    def _get():
        try:
            sl = accounts.slots(online=True)
        except accounts.AccountsError as e:
            return {"enabled": accounts.enabled(), "error": str(e), "slots": []}
        keep = ("id", "status", "plan", "usable", "why", "warnings", "five_hour",
                "seven_day", "windows", "figure_at", "stale", "home", "single")
        return {"enabled": accounts.enabled(),
                "slots": [{k: s.get(k) for k in keep} for s in sl if s["status"] != "empty"]}
    return web.json_response(await asyncio.to_thread(_get))


async def handle_projects(request):
    """GET /api/projects — the registered projects for the new-session picker, and
    `agy_hosts` (the Antigravity hosts in the registry: the picker offers agy only
    when there is one). `?agent=agy`: the projects on those hosts instead (one ssh
    read each, lib/agy.py), each with its host."""
    agy_only = request.query.get("agent") == "agy"

    def _get():
        import agy
        import session_flow
        try:
            hosts = sorted(agy.hosts())
            if agy_only:
                reads = agy.read_all()
                ps = [{"name": n, "path": p, "host": r["host"]["name"]} for r in reads if not r["error"]
                      for n, p in agy.projects(r["host"], r).items()]
                errs = [f"{r['host']['name']} unreachable: {r['error']}" for r in reads if r["error"]]
                out = {"projects": sorted(ps, key=lambda x: (x["name"].lower(), x["host"])), "agy_hosts": hosts}
                if errs or not hosts:
                    out["error"] = "; ".join(errs) or "no Antigravity host configured"
                return out
            return {"projects": [{"name": n, "path": p} for n, p in sorted(session_flow.projects().items(),
                                                                           key=lambda x: x[0].lower())],
                    "agy_hosts": hosts}
        except Exception as e:
            return {"projects": [], "agy_hosts": [], "error": f"{type(e).__name__}: {e}"}
    return web.json_response(await asyncio.to_thread(_get))


async def handle_session_switch(request):
    """POST /api/session/switch {session, account} — move a running, idle Claude
    session to another account slot (lib/session_switch.py)."""
    try:
        data = await request.json()
    except Exception:
        data = {}
    name = (data.get("session") or "").strip()
    account = (data.get("account") or "").strip()
    if not _SWITCH_SESSION_RE.match(name) or name.startswith("web-"):
        return web.json_response({"ok": False, "error": "invalid session name"}, status=400)
    if not _ACCOUNT_RE.match(account):
        return web.json_response({"ok": False, "error": "invalid account"}, status=400)
    try:
        from session_switch import switch
        ok, msg = await asyncio.to_thread(switch, name, account, force=bool(data.get("force")))
    except Exception as e:                       # never a bare 500: the session may be mid-switch
        log.exception("account switch of %s to %s raised", name, account)
        ok, msg = False, (f"internal error during the switch ({type(e).__name__}: {e}) — "
                          f"look at the session before retrying: clanker open {name}")
    _status_cache.set(None)
    _list_touch()
    log.info("account switch of %s to %s by %s: %s", name, account,
             request.get("user", "?"), "ok" if ok else "failed")
    return web.json_response({"ok": ok, "message": msg}, status=200 if ok else 409)


# ── user-lease reconciler (docs/SESSION-ACCOUNTS.md 5.3) ──
LEASE_RECONCILE_SECS = 3600


def reconcile_leases():
    """Every live Claude process that clanker started (CLANKER_SESSION in its
    environment) holds a user lease bound to its pid: renew the ones that hold
    one, lease the ones that lost theirs (e.g. this service was down past the
    ttl). Sessions other launchers started are theirs to lease. Returns
    (renewed, leased, failed)."""
    if not accounts.enabled():
        return 0, 0, 0
    sl = accounts.slots()
    ls = accounts.leases(max_age=0)
    renewed = leased = failed = 0
    for rec in claude_registry.read_all(sl):
        name = accounts.proc_env_value(rec["pid"], "CLANKER_SESSION")
        if not name:
            continue
        name = _renamed_to(name)          # its env keeps the name it started under
        l = accounts.lease_of_pid(rec["pid"], ls)
        if l:
            if accounts.renew(l.get("id")):
                renewed += 1
            else:
                failed += 1
            continue
        s = accounts.slot_of_pid(rec["pid"], sl)
        if not s or s["id"] == "?" or s.get("single"):
            failed += 1
            continue
        try:
            r = accounts.lease_user(s, name, rec["pid"])
        except accounts.AccountsError as e:
            log.warning("lease reconciler: %s on %s: %s", name, s["id"], e)
            failed += 1
            continue
        if r.get("lease"):
            leased += 1
        else:
            failed += 1
            log.warning("lease reconciler: %s on %s refused: %s", name, s["id"], r.get("refused"))
    return renewed, leased, failed


async def lease_reconciler(app):
    await asyncio.sleep(60)
    while True:
        try:
            r = await asyncio.to_thread(reconcile_leases)
            if any(r):
                log.info("lease reconciler: renewed %d, leased %d, failed %d", *r)
        except Exception as e:
            log.warning("lease reconciler failed: %s", e)
        await asyncio.sleep(LEASE_RECONCILE_SECS)


# Native system monitor — the dashboard's floating compute-load view watches the
# SSH target named by CLANKER_SYSMON_SSH (set in the systemd unit; typically the
# hypervisor this VM runs on). This is strictly READ-ONLY: the
# sampler (lib/sysmon_sampler.py) reads /proc + /sys + `df` over SSH, sleeps 1s for
# rate deltas, prints JSON, and exits. It sends NO signals, writes NO files, and
# kills NO processes. The SSH target, key, and script are fixed constants — no web
# input ever reaches the host (no injection surface).
SYSMON_SSH_HOST = os.environ.get("CLANKER_SYSMON_SSH", "")  # e.g. root@<hypervisor>; sysmon disabled when unset
SYSMON_SSH_KEY = os.path.expanduser("~/.ssh/id_ed25519")
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "sysmon_sampler.py")) as _f:
    SYSMON_SCRIPT = _f.read()
# Sample takes ~1.3s (1s delta + SSH); cache so rapid client polls don't stack
# multiple SSH samples on the host.
# Warm caches: a background warmer samples every ~20s so opening the monitor
# paints INSTANTLY from cache instead of paying SSH handshake + the sampler's
# 1s rate-delta sleep on-request (~2-3s of 'sluggish', operator 2026-07-19).
# ControlMaster reuses one SSH connection across all samples.
_sysmon_cache = Cache(ttl=300)   # S7: lazy-warm — the warmer keeps this fresh; a
_gpu_cache = Cache(ttl=45)       # cold open is served from here (no on-request SSH).
_sysmon_last_touch = 0.0         # time.time() of the last monitor open (handle_sysmon / ws accept)
SYSMON_GPU_SSH = os.environ.get("CLANKER_SYSMON_GPU_SSH", "")  # e.g. root@<gpu-ct>

_SSH_MUX = ["-o", "ControlMaster=auto", "-o", "ControlPath=/tmp/clanker-ssh-%r@%h",
            "-o", "ControlPersist=120"]


def _sysmon_sample_host():
    try:
        p = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
             "-o", "ConnectTimeout=8", *_SSH_MUX,
             "-i", SYSMON_SSH_KEY, SYSMON_SSH_HOST, "python3", "-"],
            input=SYSMON_SCRIPT, capture_output=True, text=True, timeout=12,
        )
    except subprocess.SubprocessError as e:
        return {"error": f"sample failed: {type(e).__name__}"}
    if p.returncode != 0:
        return {"error": (p.stderr or "ssh sample failed").strip()[:200]}
    try:
        return json.loads(p.stdout)
    except json.JSONDecodeError:
        return {"error": "sampler returned non-JSON"}


def _sysmon_sample_gpus():
    """nvidia-smi on the GPU host (CT with the passed-through card). Read-only."""
    if not SYSMON_GPU_SSH:
        return []
    try:
        p = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
             "-o", "ConnectTimeout=6", *_SSH_MUX,
             "-i", SYSMON_SSH_KEY, SYSMON_GPU_SSH,
             "nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,"
             "memory.total,temperature.gpu,power.draw,power.limit",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10,
        )
        if p.returncode != 0:
            last = [ln for ln in (p.stderr or "").strip().splitlines() if ln.strip()][-1:]
            _gpu_fail(last[0] if last else f"nvidia-smi exited {p.returncode}")
            return []
        gpus = []
        for row in p.stdout.strip().splitlines():
            parts = [c.strip() for c in row.split(",")]
            if len(parts) < 7:
                continue
            def _num(v):
                try:
                    return float(v)
                except ValueError:
                    return None
            gpus.append({"name": parts[0], "util": _num(parts[1]) or 0,
                         "mem_used": _num(parts[2]) or 0, "mem_total": _num(parts[3]) or 0,
                         "temp": _num(parts[4]), "power": _num(parts[5]),
                         "plimit": _num(parts[6])})
        if not gpus:
            _gpu_fail("nvidia-smi listed no GPU")
        else:
            _gpu_state["error"] = None
        return gpus
    except subprocess.SubprocessError as e:
        _gpu_fail(f"no answer ({type(e).__name__})")
        return []


# The GPU card (2026-12-01, owner: "why isn't gpu usage showing on the clanker webui?"):
# with nobody watching, the warmer samples every 120 s but a sample lives 45 s, so a
# monitor opened in the other ~75 s had no GPU card until the warmer next woke (walk:
# 52 s). An open monitor now refreshes the GPU itself (at once, then every
# GPU_LIVE_EVERY s), and a failure reaches the page as gpu_error instead of nothing.
GPU_LIVE_EVERY = 3.0
_gpu_state = {"at": 0.0, "error": None, "busy": False, "logged": 0.0}
_bg_tasks = set()


def _gpu_fail(why):
    host = SYSMON_GPU_SSH.split("@")[-1] or "?"
    _gpu_state["error"] = f"GPU host {host}: {why}"[:200]
    if time.time() - _gpu_state["logged"] >= 600:            # at most one line per 10 min
        _gpu_state["logged"] = time.time()
        log.warning("sysmon: %s", _gpu_state["error"])


async def _gpu_refresh(max_age):
    """Sample the GPU host when the last sample is older than max_age seconds; one
    sample at a time across every monitor and the warmer."""
    if not SYSMON_GPU_SSH or _gpu_state["busy"] or time.time() - _gpu_state["at"] < max_age:
        return
    _gpu_state["busy"] = True
    try:
        gpus = await asyncio.to_thread(_sysmon_sample_gpus)
        _gpu_state["at"] = time.time()
        if gpus:
            _gpu_cache.set(gpus)
    finally:
        _gpu_state["busy"] = False


def _gpu_refresh_soon(max_age):
    """_gpu_refresh in the background (a frame never waits for ssh)."""
    t = asyncio.ensure_future(_gpu_refresh(max_age))
    _bg_tasks.add(t)
    t.add_done_callback(_bg_tasks.discard)


def _gpu_fields():
    """The GPU part of a monitor frame: gpus, else gpu_error, else nothing yet."""
    out = {"gpu_configured": bool(SYSMON_GPU_SSH)}
    gpus = _gpu_cache.get()
    if gpus:
        out["gpus"] = gpus
    elif _gpu_state["error"]:
        out["gpus"], out["gpu_error"] = [], _gpu_state["error"]
    return out


async def sysmon_warmer(app):
    """Keep host+GPU snapshots warm off-request. Lazy cadence (S7): 20s while the
    monitor was opened in the last 10min, 120s when nobody's looking — the 300s
    cache TTL still covers the slow cadence so a cold open is never stale."""
    if not SYSMON_SSH_HOST:
        return
    while True:
        try:
            data = await asyncio.to_thread(_sysmon_sample_host)
            await _gpu_refresh(0)
            if isinstance(data, dict) and not data.get("error"):
                _sysmon_cache.set(data)
        except Exception as e:
            log.debug("sysmon warmer error: %s", e)
        await asyncio.sleep(20 if time.time() - _sysmon_last_touch < 600 else 120)


async def handle_sysmon(request):
    """One-shot system snapshot (host + gpus) as JSON — served from the warm
    cache; a cold miss (just after boot) samples inline."""
    global _sysmon_last_touch
    _sysmon_last_touch = time.time()   # S7: a look re-arms the fast warm cadence
    if _gpu_cache.get() is None:
        await _gpu_refresh(GPU_LIVE_EVERY)              # cold: sample now, not at the warmer's next wake
    cached = _sysmon_cache.get()
    if cached is not None:
        return web.json_response(dict(cached, **_gpu_fields()))
    data = await asyncio.to_thread(_sysmon_sample_host)
    if not isinstance(data, dict) or data.get("error"):
        return web.json_response(
            data if isinstance(data, dict) else {"error": "no data"}, status=502)
    _sysmon_cache.set(data)
    return web.json_response(dict(data, **_gpu_fields()))


MAX_SYSMON_STREAMS = 4   # concurrent real-time monitor streams (each = one SSH loop)
_sysmon_streams = 0


async def handle_ws_sysmon(request):
    """Stream real-time system snapshots over a WebSocket. Opens ONE persistent
    `ssh … python3 - loop` running the sampler in a loop on the host and forwards
    each JSON line. Still strictly read-only. The remote sampler self-exits the
    moment this socket closes (its next stdout write breaks) — verified no orphan."""
    global _sysmon_streams, _sysmon_last_touch
    if not _ws_origin_ok(request):
        return web.Response(status=403, text="Origin not allowed")
    ws = PageSocket(heartbeat=30)
    await ws.prepare(request)
    _sysmon_last_touch = time.time()   # S7: an open stream re-arms the fast warm cadence
    if _sysmon_streams >= MAX_SYSMON_STREAMS:
        await ws.send_str(json.dumps({"error": "too many monitor streams"}))
        await ws.close()
        return ws
    _sysmon_streams += 1

    proc = None
    sent = 0
    try:
        proc = await asyncio.create_subprocess_exec(
            "ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3",
            "-i", SYSMON_SSH_KEY, SYSMON_SSH_HOST, "python3", "-", "loop", "1.0",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        proc.stdin.write(SYSMON_SCRIPT.encode())
        await proc.stdin.drain()
        proc.stdin.close()
        _gpu_refresh_soon(0)                            # the GPU card from the first frames on
        while not ws.closed:
            line = await proc.stdout.readline()
            if not line:
                break  # ssh/sampler exited (host unreachable, etc.)
            line = line.strip()
            if line:
                # attach the latest GPU snapshot (or why there is none) to each frame,
                # and keep it fresh while someone watches
                _gpu_refresh_soon(GPU_LIVE_EVERY)
                out = line.decode("utf-8", "replace")
                try:
                    frame = json.loads(out)
                    if isinstance(frame, dict) and not frame.get("error"):
                        frame.update(_gpu_fields())
                        out = json.dumps(frame)
                except (json.JSONDecodeError, TypeError):
                    pass
                await ws.send_str(out)
                sent += 1
        if sent == 0 and not ws.closed:
            await ws.send_str(json.dumps({"error": "sampler unreachable"}))
    except Exception as e:
        log.debug("ws_sysmon error: %s", e)
    finally:
        _sysmon_streams -= 1
        if proc and proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=3)
            except (asyncio.TimeoutError, ProcessLookupError, Exception):
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
    return ws


_STREAM_ENDED = object()
_pane_watchers = {}  # (loop_id, kind, key) -> _PaneWatcher


def _pane_is_alternate(target):
    """True when the local tmux pane sits on the alternate screen (TUI)."""
    try:
        return _tmux_out("display", "-p", "-t", target, "#{alternate_on}").strip() == "1"
    except (OSError, subprocess.SubprocessError):
        return False


def _remote_capture_pane(host_name, user, session_name):
    """One remote tmux capture-pane check over SSH. Returns (alive, content_or_None)."""
    import remote
    h = remote.hosts().get(host_name)
    if not h:
        return False, ""
    t_sess = remote.q("=" + session_name)
    t_pane = remote.q("=" + session_name + ":")
    script = (
        f"tmux has-session -t {t_sess} 2>/dev/null || exit 3; "
        f"tmux capture-pane -p -e -t {t_pane} 2>/dev/null"
    )
    try:
        p = remote.run(h, script, user=user, timeout=8)
    except remote.RemoteError:
        return True, None
    except Exception:
        return True, None
    if p.returncode == 3:
        return False, ""
    return True, p.stdout


_DEFAULT_REMOTE_CAPTURE_PANE = _remote_capture_pane


WHEEL_MAX_LINES = 40     # one burst; more than a screen at once is no scrolling


def _wheel_cmd(target, lines):
    """tmux argv: scroll the application in pane `target` by `lines` (+ is down), one
    wheel event per line, and only when it asks for mouse events at that moment. A shell
    would show them as text, so the check and the send are one tmux command."""
    n = min(abs(lines), WHEEL_MAX_LINES)
    seq = f"\x1b[<{65 if lines > 0 else 64};10;10M" * n
    return ["if-shell", "-F", "-t", target, "#{&&:#{mouse_any_flag},#{mouse_sgr_flag}}",
            f"send-keys -t '{target}' -l '{seq}'"]


def _tmux_wheel(target, lines):
    try:
        r = subprocess.run(["tmux", *_wheel_cmd(target, lines)], capture_output=True, text=True,
                           timeout=VIEW_INPUT_TIMEOUT)
        return r.returncode == 0, (r.stderr or "").strip()[:200]
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"{type(e).__name__}: {e}"[:200]


def _remote_tmux_wheel(host_name, user, session_name, lines):
    import remote
    h = remote.hosts().get(host_name)
    if not h:
        return False, f"unknown remote host '{host_name}'"
    cmd = "tmux " + " ".join(remote.q(a) for a in _wheel_cmd(f"={session_name}:", lines))
    try:
        p = remote.run(h, cmd, user=user, timeout=5, retry_down=True)
    except remote.RemoteError as e:
        return False, str(e)[:200]
    return p.returncode == 0, (p.stderr or "").strip()[:200]


def _tmux_message(target, text, send=("Enter",)):
    """One message: type `text`, then press Enter (or the keys `send`). Returns (ok, err, maybe):
    `maybe` = it can have arrived although it failed. Claude gets it as typed text, line ends
    too. For any other program several lines go in as a paste, or it would take the first line
    end for Enter. The pause keeps Enter out of what it reads as the text."""
    claude = _runs_claude(target)
    if claude:                     # a draft in its prompt would become the start of this message
        for wait in (0.08, 0):     # twice: the first look can still show the message before this one
            if not promptbox.has_text(capture_pane_ansi(target, False)):
                break
            time.sleep(wait)
        else:                      # Claude's own stash: it puts the draft back after the message
            _tmux_input(target, ["--", "C-s"])
    if "\n" not in text and len(text) <= TYPED_PIECE:
        pieces = [text]
    elif len(text) <= TYPED_MAX and not _NOT_TYPED.search(text) and claude:
        pieces = [text[i:i + TYPED_PIECE] for i in range(0, len(text), TYPED_PIECE)]
    else:
        pieces = [text] if "\n" not in text else None
    if pieces is None:
        ok, err = _tmux_input(target, None, paste=text)
        if not ok:
            return False, err, "timed out" in err
    for i, piece in enumerate(pieces or []):
        if i:
            time.sleep(TYPED_GAP)
        ok, err = _tmux_input(target, ["-l", "--", piece], heal_mode=not i)
        if not ok:
            return False, err, bool(i) or "timed out" in err
    time.sleep(MESSAGE_ENTER_GAP)
    ok, err = _tmux_input(target, ["--", *send], heal_mode=False)
    return ok, err, not ok


def _remote_tmux_input(host_name, user, session_name, bursts):
    """Deliver input to a remote agy tmux pane in ONE ssh call. `bursts` in order: a list is
    the argv of one send-keys, a str is a message (typed, then Enter), ("now", str) one that
    does not wait in agy's queue, ("put", str) text that stays in the prompt. Returns (ok, err)."""
    import remote
    h = remote.hosts().get(host_name)
    if not h:
        return False, f"unknown remote host '{host_name}'"
    t = remote.q("=" + session_name + ":")
    cmds = []
    for b in bursts:
        send = "Enter"
        if isinstance(b, tuple):
            how, b = b
            send = " ".join(webkeys.SEND_NOW["agy"]) if how == "now" else None
        if isinstance(b, str):
            cmds += [f"tmux set-buffer -b clanker-web -- {remote.q(_tmux_arg(b))} \\; "
                     f"paste-buffer -p -d -b clanker-web -t {t}" if "\n" in b else
                     f"tmux send-keys -t {t} -l -- {remote.q(_tmux_arg(b))}",
                     *([f"sleep {MESSAGE_ENTER_GAP}", f"tmux send-keys -t {t} -- {send}"] if send else [])]
        else:
            cmds.append(f"tmux send-keys -t {t} " + " ".join(remote.q(_tmux_arg(a)) for a in b))
    script = (f'if [ "$(tmux display -p -t {t} \'#{{pane_in_mode}}\' 2>/dev/null)" = "1" ]; then '
              f"tmux send-keys -X -t {t} cancel 2>/dev/null; fi; " + " && ".join(cmds))
    try:
        p = remote.run(h, script, user=user, timeout=max(VIEW_INPUT_TIMEOUT + 3, 5), retry_down=True)
    except remote.RemoteError as e:
        return False, str(e)[:200]
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"[:200]
    if p.returncode != 0:
        return False, (p.stderr or p.stdout or "").strip()[:200] or f"rc={p.returncode}"
    return True, ""


_taken = {}                       # (session, page) -> the last text that page took, with its number


def _remote_message(host_name, user, session_name, bursts):
    """Messages for an agy session that has a draft in its prompt: the draft would become the start
    of the first one. It is taken out and put back after them. Returns (ok, err)."""
    got = _remote_take_back(host_name, user, session_name, queue=False)
    if got.get("error") or got.get("from") == "kept":
        return False, got.get("error") or got["why"]
    ok, err = _remote_tmux_input(host_name, user, session_name, bursts)
    if got.get("text"):
        back, why = _remote_tmux_input(host_name, user, session_name, [("put", got["text"])])
        if not back:
            log.warning("The draft of %s could not be put back: %s", session_name, why)
    return ok, err


def _take_back(target, transcript, queue=True):
    """A message out of the prompt or the queue of the Claude in pane `target` (lib/promptbox.py)."""
    try:
        if _pane_in_mode(target):
            _tmux_input(target, ["-X", "cancel"], heal_mode=False)
        return promptbox.take_back(promptbox.Pane(target), "cc", transcript, queue)
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as e:
        return {"error": f"{type(e).__name__}: {e}"[:200]}


def _remote_take_back(host_name, user, session_name, queue=True):
    """The same for an agy session: the module runs on its host, so it is one ssh call."""
    import remote
    h = remote.hosts().get(host_name)
    if not h:
        return {"error": f"unknown remote host '{host_name}'"}
    with open(promptbox.__file__) as f:
        code = f.read()
    try:
        p = remote.run(h, f"python3 - {remote.q('=' + session_name + ':')} agy{'' if queue else ' draft'}", user=user, input=code,
                       timeout=20, retry_down=True)
        return json.loads(p.stdout)
    except remote.RemoteError as e:
        return {"error": str(e)[:200]}
    except ValueError:
        return {"error": (p.stderr or "no answer").strip()[-200:]}


def screen_delta(old, new):
    """The screen `new` for a page that has `old`: [[first, n], "text", ...]. [first, n]: n lines of the old
    one from there; a text: a new line."""
    was, at, out = old.split("\n"), {}, []
    for i, line in enumerate(was):
        at.setdefault(line, i)
    for line in new.split("\n"):
        run = out[-1] if out and isinstance(out[-1], list) else None
        if run and sum(run) < len(was) and was[sum(run)] == line:
            run[1] += 1
        elif line in at:
            out.append([at[line], 1])
        else:
            out.append(line)
    return out


class _PaneWatcher:
    """Shared per-pane capture loop fanned out to all concurrent /ws/view viewers."""

    def __init__(self, key, session_name, target=None, host=None, user=None):
        self.key = key
        self.session_name = session_name
        self.target = target
        self.host = host
        self.user = user
        self.is_remote = host is not None
        self.subscribers = set()
        self.last_content = ""
        self.typed = asyncio.Event()          # a key was delivered: look now, and closely for a while
        self.wrote = asyncio.Event()          # the pane has written something (its feed says so)
        self.feed, self.feed_after = None, 0.0
        self.cursors = set()                  # the viewers that type straight into the terminal
        self.task = None

    def subscribe(self):
        q = asyncio.Queue(maxsize=4)
        self.subscribers.add(q)
        if self.last_content:
            q.put_nowait(self.last_content)
        if self.task is None or self.task.done():
            coro = self._run_remote() if self.is_remote else self._run_local()
            self.task = asyncio.create_task(coro)
        return q

    def unsubscribe(self, q):
        self.subscribers.discard(q)
        if not self.subscribers:
            _pane_watchers.pop(self.key, None)
            if self.task and not self.task.done():
                self.task.cancel()

    def show_cursor(self, viewer, on):
        (self.cursors.add if on else self.cursors.discard)(viewer)
        self.typed.set()
        self.wrote.set()

    def _publish(self, item):
        for q in list(self.subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(item)
            except asyncio.QueueFull:
                pass

    async def _pause(self, secs):
        """Wait `secs`, or until a key was delivered (True)."""
        try:
            await asyncio.wait_for(self.typed.wait(), secs)
        except asyncio.TimeoutError:
            return False
        self.typed.clear()
        return True

    def _listen(self):
        """True while the pane's feed (tmuxctl.Feed) says when it writes."""
        if self.feed is not None and self.feed.alive and self.feed.session == self.session_name:
            return True
        self._deaf()
        now = time.monotonic()
        if _tmux_ctl is None or now < self.feed_after:
            return False
        self.feed_after = now + tmuxctl.RETRY_SECS
        try:
            self.feed = tmuxctl.Feed(asyncio.get_running_loop(), self.session_name, self.wrote.set, self.wrote.set)
        except OSError as e:
            log.info("No feed of %s: %s", self.session_name, e)
            return False
        return True

    def _deaf(self):
        if self.feed is not None:
            self.feed.end()
            self.feed = None

    async def _look(self):
        if _tmux_ctl is not None:
            asks = [("capture-pane", "-e", "-p", "-t", self.target)]
            if self.cursors:
                asks.append(("display-message", "-p", "-t", self.target, _CURSOR_MARK + _CURSOR))
            try:
                return "".join(await _tmux_ctl.arun_all(*asks))
            except (OSError, subprocess.CalledProcessError):
                pass
        return await asyncio.to_thread(_capture_with_cursor if self.cursors else capture_pane_ansi, self.target, False)

    async def _until_news(self, idle):
        """Wait for a reason to look again. With a feed: the pane wrote (a moment later, so that
        one drawing of the program is one picture), at most one look a frame. Without: after
        50 to 200 ms, or a key."""
        if not self._listen():
            return await self._pause(0.05 if idle < 10 else 0.2)
        if idle == 0:
            await asyncio.sleep(VIEW_FRAME_SECS)
        try:
            await asyncio.wait_for(self.wrote.wait(), VIEW_LOOK_SECS)
            await asyncio.sleep(VIEW_SETTLE_SECS)
        except asyncio.TimeoutError:
            pass
        self.wrote.clear()
        return False

    async def _run_local(self):
        idle = 0
        empties = 0
        gone_rounds = 0
        blank = False             # nothing captured, yet the pane is there: it shows nothing
        try:
            self._listen()        # before the first look: nothing written after it is missed
            while self.subscribers:
                try:
                    content = await self._look()
                except Exception as e:
                    log.warning("View capture failed for %s: %s", self.session_name, e)
                    content = ""
                if content:
                    empties = 0
                    gone_rounds = 0
                    blank = False
                else:
                    empties += 1
                    if empties >= VIEW_EMPTY_RECHECK or gone_rounds:
                        empties = 0
                        try:
                            panes = {p["session"]: p["target"]
                                     for p in await asyncio.to_thread(list_panes)}
                        except Exception:
                            panes = {}
                        if (self.session_name not in panes
                                and _renamed_to(self.session_name, panes) in panes):
                            new_name = _renamed_to(self.session_name, panes)
                            log.info("View session renamed: %s -> %s", self.session_name, new_name)
                            self.session_name = new_name
                        if self.session_name in panes:
                            gone_rounds = 0
                            blank = True
                            if panes[self.session_name] != self.target:
                                log.info("View target moved for %s: %s -> %s",
                                         self.session_name, self.target, panes[self.session_name])
                                self.target = panes[self.session_name]
                        else:
                            gone_rounds += 1
                            if gone_rounds >= 2:
                                log.info("View stream ended for %s (session gone)", self.session_name)
                                break
                if content != self.last_content and (content or blank):   # the last screen of a session that ended stays
                    self.last_content = content
                    self._publish(content)
                    idle = 0
                else:
                    idle += 1
                if await self._until_news(idle):
                    idle = 0
        except asyncio.CancelledError:
            raise
        finally:
            self._deaf()
            _pane_watchers.pop(self.key, None)
            self._publish(_STREAM_ENDED)

    async def _run_remote(self):
        import remote
        try:
            # Prefer a single persistent SSH capture loop over per-tick SSH spawns.
            if _remote_capture_pane is _DEFAULT_REMOTE_CAPTURE_PANE:
                h = remote.hosts().get(self.host)
                if h is not None:
                    t_sess = remote.q("=" + self.session_name)
                    t_pane = remote.q("=" + self.session_name + ":")
                    script = (
                        f"while tmux has-session -t {t_sess} 2>/dev/null; do "
                        f"tmux capture-pane -p -e -t {t_pane} \\; display-message -p -t {t_pane} "
                        f"'{_CURSOR_MARK}{_CURSOR}' 2>/dev/null; "
                        f"printf '\\036'; sleep 0.35; done"
                    )
                    proc = None
                    try:
                        argv = remote.ssh_argv(h, self.user) + [script]
                        proc = await asyncio.create_subprocess_exec(
                            *argv,
                            stdin=asyncio.subprocess.DEVNULL,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.DEVNULL,
                        )
                        buf = b""
                        got_frame = False
                        while self.subscribers:
                            chunk = await proc.stdout.read(65536)
                            if not chunk:
                                break
                            buf += chunk
                            while b"\x1e" in buf:
                                raw, buf = buf.split(b"\x1e", 1)
                                got_frame = True
                                content = raw.decode("utf-8", "replace")
                                if content != self.last_content:
                                    self.last_content = content
                                    self._publish(content)
                            if len(buf) > 1024 * 1024:
                                buf = buf[-262144:]
                        rc = await proc.wait()
                        if got_frame and rc == 0:
                            log.info("Remote view stream ended for %s (session gone)", self.session_name)
                            return
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        log.debug("Remote persistent view for %s fell back to polling: %s",
                                  self.session_name, e)
                    finally:
                        if proc and proc.returncode is None:
                            try:
                                proc.terminate()
                                await asyncio.wait_for(proc.wait(), timeout=2)
                            except Exception:
                                try:
                                    proc.kill()
                                except ProcessLookupError:
                                    pass

            # Throttled remote.run fallback (also used when _remote_capture_pane is stubbed)
            idle = 0
            gone_rounds = 0
            while self.subscribers:
                alive, content = await asyncio.to_thread(
                    _remote_capture_pane, self.host, self.user, self.session_name
                )
                if not alive:
                    gone_rounds += 1
                    if gone_rounds >= 2:
                        log.info("Remote view stream ended for %s (session gone)", self.session_name)
                        break
                else:
                    gone_rounds = 0
                    if content is not None and content != self.last_content:
                        self.last_content = content
                        self._publish(content)
                        idle = 0
                    else:
                        idle += 1
                if await self._pause(0.35 if idle < 10 else 0.6):
                    idle = 0
        except asyncio.CancelledError:
            raise
        finally:
            _pane_watchers.pop(self.key, None)
            self._publish(_STREAM_ENDED)


def _get_pane_watcher(session_name, target=None, host=None, user=None):
    lid = id(asyncio.get_running_loop())
    key = (lid, "remote", host, session_name) if host else (lid, "local", session_name)
    watcher = _pane_watchers.get(key)
    if watcher is None:
        watcher = _PaneWatcher(key, session_name, target=target, host=host, user=user)
        _pane_watchers[key] = watcher
    return watcher


def _parse_dim(raw, default, lo, hi):
    try:
        return max(lo, min(hi, int(raw)))
    except (TypeError, ValueError):
        return default


async def handle_view(request):
    """WebSocket handler for non-invasive terminal viewing via capture-pane + send-keys.

    Supports both local Claude Code panes and remote Antigravity (`agy`) sessions,
    sharing one capture poller per pane across concurrent viewers.
    """
    global _view_count
    if not _ws_origin_ok(request):
        return web.Response(status=403, text="Origin not allowed")

    ws = PageSocket(heartbeat=30)
    await ws.prepare(request)

    session_name = request.match_info["session"]

    panes = await asyncio.to_thread(list_panes)
    valid_sessions = {p["session"]: p["target"] for p in panes if not p["session"].startswith("web-")}
    if session_name not in valid_sessions:
        bg_sess = await asyncio.to_thread(_bg_pane_session, session_name, panes)
        session_name = bg_sess or _renamed_to(session_name, valid_sessions)

    remote_row = bg_home = None
    if session_name not in valid_sessions:
        rec = await asyncio.to_thread(paneless_record, session_name)
        if rec:
            try:
                bg_home = await asyncio.to_thread(_bg_home_open, rec)
            except (RuntimeError, OSError, subprocess.SubprocessError) as e:
                log.warning("Background session %s not opened: %s", session_name, e)
                return await _ws_refuse(ws, e)
            valid_sessions[session_name] = f"={bg_home}:"
    if session_name not in valid_sessions and not session_name.startswith("web-") \
            and _SESSION_NAME_RE.match(session_name):
        remote_row = await _find_agy_row(session_name)
        if remote_row is not None and remote_row.get("outside"):
            return await _ws_refuse(ws, _OUTSIDE)

    if session_name not in valid_sessions and remote_row is None:
        return await _ws_end(ws, session_name)
    if _view_count >= MAX_VIEWS:
        if bg_home:
            _bg_home_close(bg_home)
        return await _ws_refuse(ws, f"{MAX_VIEWS} sessions are open already. Close one and try again.")

    is_remote = remote_row is not None
    if is_remote:
        session_name = remote_row.get("name") or session_name
        remote_host = remote_row["host"]
        remote_user = remote_row.get("user")
        target = session_name
        is_tui = True
        log.info("View opened: %s (remote agy on %s)", session_name, remote_host)
    else:
        remote_host = None
        remote_user = None
        target = valid_sessions[session_name]
        is_tui = await asyncio.to_thread(_pane_is_alternate, target)
        log.info("View opened: %s (capture-pane mode)", session_name)

    # `ack: True` advertises the verified-input protocol so a client can tell a
    # server that confirms delivery from one that cannot.
    try:
        await ws.send_str(json.dumps({
            "type": "meta",
            "tui": is_tui,
            "wheel": True,
            "ack": True,
            "agent": "agy" if is_remote else "cc",
        }))
    except Exception:
        pass

    # Counted only once the socket is genuinely in service, and released in finally.
    _view_count += 1
    watcher = _get_pane_watcher(
        session_name,
        target=None if is_remote else target,
        host=remote_host,
        user=remote_user,
    )
    sub_q = watcher.subscribe()

    # Chat's closed live panel shows only the status rows: {"type": "rows", "n": 3}; 0 = the whole screen.
    rows = {"n": 0, "sent": None}
    by_line = request.query.get("lines") == "1"          # a page that is older than this server takes whole screens

    async def capture_reader():
        import reader as _reader
        ended = None
        try:
            while not ws.closed:
                try:
                    item = await asyncio.wait_for(sub_q.get(), timeout=VIEW_HEARTBEAT_SECS)
                except asyncio.TimeoutError:
                    await ws.send_str(json.dumps({"type": "hb"}))
                    continue
                if item is _STREAM_ENDED:
                    ended = "session gone"
                    break
                item, _sep, cursor = item.partition(_CURSOR_MARK)
                if rows["n"]:
                    item = _reader.status_rows(item, rows["n"])
                if ws not in watcher.cursors:
                    cursor = ""
                if (item, cursor) != rows["sent"]:
                    screen = {"data": item}
                    if by_line and rows["sent"]:
                        d = screen_delta(rows["sent"][0], item)
                        if sum(len(x) if isinstance(x, str) else 8 for x in d) < len(item):
                            screen = {"d": d}
                    rows["sent"] = (item, cursor)
                    x, y, on = (cursor.strip().split(",") + ["", "", ""])[:3]
                    await ws.send_str(json.dumps({"type": "content", **screen,
                                                  **({"cursor": [int(x), int(y)]} if on == "1" else {})}, separators=(",", ":")))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            ended = f"send failed: {e}"
        if ended and not ws.closed:
            try:
                await _ws_end(ws, session_name if bg_home else watcher.session_name)
            except Exception:
                pass

    read_task = asyncio.create_task(capture_reader())

    async def reply(frame):
        """Best-effort control frame back to the client."""
        try:
            await ws.send_str(json.dumps(frame))
            return True
        except Exception:
            return False

    def _seq_of(data):
        seq = data.get("seq")
        return seq if isinstance(seq, int) else None

    # Wheel lines that arrive while a send runs (an ssh round trip for agy) go out as
    # one sum: scrolling stops when the finger does, it never plays a backlog.
    wheel = {"lines": 0, "task": None}

    async def wheel_pump():
        while wheel["lines"]:
            n, wheel["lines"] = wheel["lines"], 0
            if is_remote:
                ok, err = await asyncio.to_thread(
                    _remote_tmux_wheel, remote_host, remote_user, watcher.session_name, n)
            else:
                ok, err = await loop_run(_tmux_wheel, watcher.target, n)
            if not ok:
                log.warning("View wheel FAILED for %s: %s", watcher.session_name, err)

    # Input goes out in the order it came. Text typed while a call runs shares the next call; for
    # agy everything does, and what arrives within VIEW_JOIN_SECS.
    # (burst, seq): the argv of a send-keys, the text of a message, ("now", the text of a message
    # that does not wait in the queue), or ("take",): give back what stands in the prompt.
    inbox = []
    pump = {"task": None}

    async def transcript_now():
        import turns
        _found, rec = await asyncio.to_thread(_reader_session, session_name if bg_home else watcher.session_name)
        return await asyncio.to_thread(turns.transcript_path, rec) if rec else None

    async def input_pump():
        while inbox:
            if inbox[0][0][0] == "take":
                (burst, seq), got = inbox.pop(0), {}
                _take, who, have, queue = burst
                last = _taken.get((watcher.session_name, who))
                try:
                    # What it did not get last time stands nowhere else any more.
                    got = last if last and last["n"] != have and time.monotonic() - last["at"] < 600 else await (asyncio.to_thread(_remote_take_back, remote_host, remote_user, watcher.session_name, queue)
                                 if is_remote else loop_run(_take_back, watcher.target, await transcript_now(), queue))
                except Exception as e:
                    got = {"error": f"{type(e).__name__}: {e}"[:200]}
                if got.get("error"):
                    log.warning("Take back FAILED for %s: %s", watcher.session_name, got["error"])
                if got.get("text") and got is not last:
                    got = _taken[(watcher.session_name, who)] = {**got, "n": (last or {}).get("n", 0) + 1, "at": time.monotonic()}
                    while len(_taken) > 50:
                        _taken.pop(next(iter(_taken)))
                watcher.typed.set()
                await reply({"type": "ack", "seq": seq, "ok": "error" not in got, "err": got.get("error", ""),
                             "took": {k: v for k, v in got.items() if k != "at"}})
                continue
            if is_remote:
                if not isinstance(inbox[-1][0], str):
                    await asyncio.sleep(VIEW_JOIN_SECS)
                items = list(itertools.takewhile(lambda i: i[0][0] != "take", inbox))
            else:
                items = list(itertools.takewhile(lambda i: i[0][0] == "-l", inbox)) or inbox[:1]
            del inbox[:len(items)]
            maybe = is_remote         # a failed ssh call may have done its work before it failed
            try:
                if is_remote:
                    message = isinstance(items[0][0], str) or items[0][0][0] == "now"
                    send = _remote_message if message and promptbox.has_text(watcher.last_content) else _remote_tmux_input
                    ok, err = await asyncio.to_thread(send, remote_host, remote_user,
                                                      watcher.session_name, [b for b, _s in items])
                elif isinstance(items[0][0], str):
                    ok, err, maybe = await loop_run(_tmux_message, watcher.target, items[0][0])
                elif items[0][0][0] == "now":
                    ok, err, maybe = await loop_run(_tmux_message, watcher.target, items[0][0][1], webkeys.SEND_NOW["cc"])
                else:
                    argv = ["-l", "--", "".join(b[2] for b, _s in items)] if items[0][0][0] == "-l" else items[0][0]
                    ok, err = await loop_run(_tmux_input, watcher.target, argv)
            except Exception as e:
                ok, err = False, f"{type(e).__name__}: {e}"[:200]
            if ok:
                watcher.typed.set()
            else:
                log.warning("View input FAILED for %s: %s", watcher.session_name, err)
            for _burst, seq in items:
                if seq is not None:
                    await reply({"type": "ack", "seq": seq, "ok": True} if ok else
                                {"type": "ack", "seq": seq, "ok": False, "maybe": maybe,
                                 "err": err or "send-keys failed"})

    def deliver(burst, seq):
        inbox.append((burst, seq))
        if pump["task"] is None or pump["task"].done():
            pump["task"] = asyncio.create_task(input_pump())

    try:
        async for msg in ws:
            if msg.type != web.WSMsgType.TEXT:
                continue
            seq = None
            try:
                data = json.loads(msg.data)
                if not isinstance(data, dict):
                    continue
                kind = data.get("type")
                seq = _seq_of(data)
                if kind in ("keys", "message"):        # as typed / typed, then Enter
                    keys = data.get("data", "")
                    why = ("empty or non-string keys" if not isinstance(keys, str) or not keys
                           else "message too long" if len(keys) > VIEW_MAX_KEYS else "")
                    if not why:
                        deliver(["-l", "--", keys] if kind == "keys" else ("now", keys) if data.get("now") else keys, seq)
                    else:
                        log.warning("View input rejected for %s: %s", watcher.session_name, why)
                        if seq is not None:
                            await reply({"type": "ack", "seq": seq, "ok": False, "err": why})
                elif kind == "rows":
                    n = data.get("n")
                    if type(n) is int and 0 <= n <= 20:
                        rows.update(n=n, sent=None)            # asked for: it gets a frame in any case
                        if watcher.last_content and not sub_q.full():
                            sub_q.put_nowait(watcher.last_content)
                elif kind == "key":
                    key = data.get("data", "")
                    names = webkeys.key_args(key)
                    if names:
                        deliver(["--", *names], seq)
                    else:
                        log.warning("View input rejected for %s: key %r not allowed",
                                    watcher.session_name, key)
                        if seq is not None:
                            await reply({"type": "ack", "seq": seq, "ok": False,
                                         "err": "key not allowed"})
                elif kind == "take" and seq is not None:
                    deliver(("take", str(data.get("who") or "")[:40], data.get("have"), not data.get("draft")), seq)
                elif kind == "cursor":                             # typing straight into the terminal
                    watcher.show_cursor(ws, bool(data.get("on")))
                    rows["sent"] = None
                elif kind == "wheel":
                    lines = data.get("lines")
                    if type(lines) is int and lines:
                        wheel["lines"] += lines
                        if wheel["task"] is None or wheel["task"].done():
                            wheel["task"] = asyncio.create_task(wheel_pump())
                elif kind == "ping":
                    pong = {"type": "pong"}
                    if seq is not None:
                        pong["seq"] = seq
                    await reply(pong)
            except Exception as e:
                log.warning("View input frame dropped for %s: %s: %s",
                            watcher.session_name, type(e).__name__, e)
                if seq is not None:
                    await reply({"type": "ack", "seq": seq, "ok": False,
                                 "err": f"{type(e).__name__}: {e}"[:200]})
    except Exception as e:
        log.warning("View WebSocket error for %s: %s", watcher.session_name, e)
    finally:
        _view_count -= 1
        if pump["task"]:                 # what was typed just before the page closed
            await asyncio.wait({pump["task"]}, timeout=10)
        read_task.cancel()
        try:
            await read_task
        except (asyncio.CancelledError, Exception):
            pass
        watcher.show_cursor(ws, False)
        watcher.unsubscribe(sub_q)
        if bg_home:
            _bg_home_close(bg_home)
        log.info("View closed: %s", watcher.session_name)

    return ws


_PTY_EOF = object()


async def handle_terminal(request):
    """WebSocket handler for terminal interaction via PTY bridge."""
    if not _ws_origin_ok(request):       # fail-closed CSWSH guard (see _ws_origin_ok)
        return web.Response(status=403, text="Origin not allowed")

    ws = PageSocket(heartbeat=30)
    await ws.prepare(request)

    session_name = request.match_info["session"]
    cols = _parse_dim(request.query.get("cols"), 120, 20, 500)
    rows = _parse_dim(request.query.get("rows"), 40, 5, 200)

    # Validate session exists and isn't a web-* session; an Antigravity session on a
    # remote host (lib/agy.py) is attached over ssh instead
    panes = await asyncio.to_thread(list_panes)
    valid_sessions = {p["session"] for p in panes}
    remote_target = None
    if session_name not in valid_sessions and not session_name.startswith("web-"):
        bg_sess = await asyncio.to_thread(_bg_pane_session, session_name, panes)
        session_name = bg_sess or _renamed_to(session_name)      # renamed in place: the new name
    if session_name not in valid_sessions and _SESSION_NAME_RE.match(session_name) \
            and not session_name.startswith("web-"):
        if agy_session_target is not _DEFAULT_AGY_SESSION_TARGET:
            remote_target = await asyncio.to_thread(agy_session_target, session_name)
        else:
            row = await _find_agy_row(session_name)
            if row is not None:
                if row.get("outside"):
                    return await _ws_refuse(ws, _OUTSIDE)
                session_name = row.get("name") or session_name
                remote_target = (row["host"], row.get("user"))
    if session_name.startswith("web-"):
        return await _ws_refuse(ws, "not a session name")

    if len(_active_bridges) >= MAX_BRIDGES:
        log.warning("Bridge cap reached (%d) — refusing %s", MAX_BRIDGES, session_name)
        return await _ws_refuse(ws, f"{MAX_BRIDGES} terminals are open already. Close one and try again.")

    bg_home = None
    if session_name not in valid_sessions and not remote_target:
        rec = await asyncio.to_thread(paneless_record, session_name)
        try:
            bg_home = await asyncio.to_thread(_bg_home_open, rec) if rec else None
        except (RuntimeError, OSError, subprocess.SubprocessError) as e:
            log.warning("Background session %s not opened: %s", session_name, e)
            return await _ws_refuse(ws, e)
        if not bg_home:
            return await _ws_end(ws, session_name)

    log.info("Terminal opened: %s%s (%dx%d)",
             session_name, f" (on {remote_target[0]})" if remote_target else "", cols, rows)
    bridge = (RemotePtyBridge(session_name, remote_target[0], remote_target[1], cols=cols, rows=rows)
              if remote_target else PtyBridge(bg_home or session_name, cols=cols, rows=rows))
    try:
        await asyncio.to_thread(bridge.start)
    except Exception as e:
        log.error("PTY bridge failed: %s", e)
        await asyncio.to_thread(bridge.close)    # reap any partially-created tmux session / PTY
        if bg_home:
            _bg_home_close(bg_home)
        return await _ws_end(ws, session_name)

    try:
        await ws.send_str(json.dumps({
            "type": "meta",
            "ack": True,
            "agent": "agy" if remote_target else "cc",
        }))
    except Exception:
        pass

    async def pty_reader():
        # Event-driven PTY reader using loop.add_reader(master_fd, ...) +
        # bounded asyncio.Queue (replaces 50 Hz busy-polling). Falls back to
        # executor polling if a test/mock bridge has no selectable int master_fd.
        loop = asyncio.get_running_loop()
        fd = getattr(bridge, "master_fd", None)
        ended = None

        if isinstance(fd, int) and fd >= 0:
            q = asyncio.Queue(maxsize=64)
            reader_active = [False]
            closed_flag = [False]

            def _arm():
                if not closed_flag[0] and not reader_active[0]:
                    loop.add_reader(fd, _on_readable)
                    reader_active[0] = True

            def _disarm():
                if reader_active[0]:
                    try:
                        loop.remove_reader(fd)
                    except Exception:
                        pass
                    reader_active[0] = False

            def _enqueue_end(sentinel):
                _disarm()
                closed_flag[0] = True
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    q.put_nowait(sentinel)
                except asyncio.QueueFull:
                    pass

            def _on_readable():
                if closed_flag[0]:
                    _disarm()
                    return
                try:
                    chunk = os.read(fd, 65536)
                except BlockingIOError:
                    return
                except OSError as e:
                    if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                        return
                    _enqueue_end(e)
                    return
                if not chunk:
                    _enqueue_end(_PTY_EOF)
                    return
                try:
                    q.put_nowait(chunk)
                except asyncio.QueueFull:
                    _disarm()
                    return
                if q.full():
                    _disarm()

            use_event_reader = True
            try:
                _arm()
            except (OSError, NotImplementedError, ValueError):
                use_event_reader = False

            if use_event_reader:
                try:
                    while not ws.closed:
                        try:
                            item = await asyncio.wait_for(q.get(), timeout=VIEW_HEARTBEAT_SECS)
                        except asyncio.TimeoutError:
                            await ws.send_str(json.dumps({"type": "hb"}))
                            continue
                        if item is _PTY_EOF:
                            ended = "pty eof"
                            break
                        if isinstance(item, BaseException):
                            ended = f"pty read failed: {item}"
                            break
                        chunks = [item]
                        total = len(item)
                        end_item = None
                        while total < 131072 and not q.empty():
                            nxt = q.get_nowait()
                            if nxt is _PTY_EOF or isinstance(nxt, BaseException):
                                end_item = nxt
                                break
                            chunks.append(nxt)
                            total += len(nxt)
                        if not closed_flag[0] and not reader_active[0] and not q.full():
                            _arm()
                        await ws.send_bytes(b"".join(chunks))
                        if end_item is not None:
                            ended = ("pty eof" if end_item is _PTY_EOF
                                     else f"pty read failed: {end_item}")
                            break
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    ended = f"send failed: {e}"
                finally:
                    closed_flag[0] = True
                    _disarm()

                if ended and not ws.closed:
                    log.info("Terminal stream ended for %s (%s)", session_name, ended)
                    try:
                        await _ws_end(ws, session_name)
                    except Exception:
                        pass
                return

        # Fallback for mock/non-selectable bridges
        last_hb = time.monotonic()
        while not ws.closed:
            try:
                data = await loop.run_in_executor(None, bridge.read)
            except Exception as e:
                ended = f"pty read failed: {e}"
                break
            try:
                now = time.monotonic()
                if data:
                    await ws.send_bytes(data)
                    last_hb = now
                else:
                    if now - last_hb >= VIEW_HEARTBEAT_SECS:
                        await ws.send_str(json.dumps({"type": "hb"}))
                        last_hb = now
                    await asyncio.sleep(0.02)
            except Exception as e:
                ended = f"send failed: {e}"
                break
        if ended and not ws.closed:
            log.info("Terminal stream ended for %s (%s)", session_name, ended)
            try:
                await _ws_end(ws, session_name)
            except Exception:
                pass

    read_task = asyncio.create_task(pty_reader())

    try:
        async for msg in ws:
            if msg.type == web.WSMsgType.BINARY:
                try:
                    bridge.write(msg.data)
                except OSError as e:
                    log.debug("PTY binary write failed for %s: %s", session_name, e)
            elif msg.type == web.WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                    if not isinstance(data, dict):
                        bridge.write(msg.data.encode("utf-8"))
                        continue
                    kind = data.get("type")
                    if kind == "resize":
                        rcols = max(1, min(1000, int(data["cols"])))
                        rrows = max(1, min(1000, int(data["rows"])))
                        bridge.resize(rcols, rrows)
                    elif kind == "input":
                        seq = data.get("seq") if isinstance(data.get("seq"), int) else None
                        text = data.get("data", "")
                        if not isinstance(text, str):
                            if seq is not None:
                                await ws.send_str(json.dumps({
                                    "type": "ack", "seq": seq, "ok": False, "err": "non-string input",
                                }))
                            continue
                        try:
                            bridge.write(text.encode("utf-8"))
                            if seq is not None:
                                await ws.send_str(json.dumps({"type": "ack", "seq": seq, "ok": True}))
                        except OSError as e:
                            if seq is not None:
                                await ws.send_str(json.dumps({
                                    "type": "ack", "seq": seq, "ok": False, "err": str(e)[:200],
                                }))
                    elif kind == "key":            # past tmux: its prefix (Ctrl+B) is a key of Claude
                        seq, names = data.get("seq"), webkeys.key_args(data.get("data"))
                        ok, err = False, "key not allowed"
                        if names and remote_target:
                            ok, err = await asyncio.to_thread(_remote_tmux_input, *remote_target, session_name, [["--", *names]])
                        elif names:
                            ok, err = await loop_run(_tmux_input, f"={bg_home or session_name}:", ["--", *names])
                        if isinstance(seq, int):
                            await ws.send_str(json.dumps({"type": "ack", "seq": seq, "ok": ok, **({} if ok else {"err": err})}))
                    elif kind == "ping":
                        pong = {"type": "pong"}
                        if isinstance(data.get("seq"), int):
                            pong["seq"] = data["seq"]
                        await ws.send_str(json.dumps(pong))
                except (json.JSONDecodeError, KeyError, ValueError, struct.error, OSError):
                    try:
                        bridge.write(msg.data.encode("utf-8"))
                    except OSError:
                        pass
    except Exception as e:
        log.warning("WebSocket error for %s: %s", session_name, e)
    finally:
        read_task.cancel()
        try:
            await read_task
        except (asyncio.CancelledError, Exception):
            pass
        try:
            await asyncio.shield(asyncio.to_thread(bridge.close))
        except asyncio.CancelledError:
            try:
                bridge.close()
            except Exception:
                pass
            raise
        finally:
            if bg_home:
                _bg_home_close(bg_home)
        log.info("Terminal closed: %s", session_name)

    return ws


# ══════════════════════════════════════════════════════════════════════════════
# Background tasks
# ══════════════════════════════════════════════════════════════════════════════

NOTIFY_TICK_SECS = 3                 # how often the cc notifier looks for finished turns
BURST_GAP_SECS = 0.5                 # pings that follow each other closer than this are one burst
FLEET_WATCH_SECS = 6                 # how often it asks tmux (that costs more than all the rest)

_NTFY_TOKEN_TTL_OK = 300.0
_NTFY_TOKEN_TTL_ERR = 30.0
_ntfy_token_cache = {}  # cmd -> (token, fetched_at, ok)


def _ntfy_muted(title, agent="cc"):
    """True when the mute regex matches `title` (read at call time, Law 9).
    For agent='agy', honors CLANKER_AGY_NTFY_MUTE when present in env (even
    empty string = explicitly unmuted), falling back to CLANKER_NTFY_MUTE."""
    if agent == "agy" and "CLANKER_AGY_NTFY_MUTE" in os.environ:
        rx = os.environ.get("CLANKER_AGY_NTFY_MUTE", "")
    else:
        rx = os.environ.get("CLANKER_NTFY_MUTE", "")
    if not rx:
        return False
    try:
        return re.search(rx, title) is not None
    except re.error:
        return False


async def _get_ntfy_token():
    """Return the ntfy Bearer token off-loop with TTL caching (Law 9)."""
    direct = os.environ.get("CLANKER_NTFY_TOKEN", "")
    if direct:
        return direct
    cmd = (os.environ.get("CLANKER_NTFY_TOKEN_CMD") or "").strip()
    if not cmd:
        return ""
    now = time.monotonic()
    hit = _ntfy_token_cache.get(cmd)
    if hit is not None:
        tok, fetched_at, ok = hit
        ttl = _NTFY_TOKEN_TTL_OK if ok else _NTFY_TOKEN_TTL_ERR
        if now - fetched_at < ttl:
            return tok
    from alerts import ntfy_token
    tok = await asyncio.to_thread(ntfy_token)
    _ntfy_token_cache[cmd] = (tok, time.monotonic(), bool(tok))
    return tok


def _session_link(name=None):
    """What a tap on a ping opens: the session on the dashboard (the page reads #s=), or
    the dashboard. None without a configured address."""
    base = _effective_base_url()
    if not base:
        return None
    return base + (f"/#s={quote(name, safe='')}" if name else "/")


async def _post_ntfy(
    http, title, priority, tags, body, now, muted_until,
    *, agent="cc", click=None, wake=True, seq_id=None, topic_kind="sessions",
):
    """POST one ntfy message. Returns (delivered, muted_until) — 'delivered'
    only on a 200 (evidence, never assumption); a 429 arms the 30-min mute. Without a topic nothing
    leaves: the default server is the public one."""
    topic = _effective_ntfy_topic(topic_kind)
    if not topic:
        return False, muted_until
    if _ntfy_muted(title, agent=agent):
        log.info("Muted (%s): %s", agent, title)
        return False, muted_until
    headers = {"Title": title, "Priority": priority, "Tags": tags}
    if click:
        headers["Click"] = click
    if seq_id:
        headers["X-Sequence-ID"] = str(seq_id)
    if not wake:
        headers["Firebase"] = "no"       # 0 iOS APNs quota burn; Web Push and Android streams still get it (never UnifiedPush!)
    token = await _get_ntfy_token()      # env, or cached off-loop CLANKER_NTFY_TOKEN_CMD
    if token:
        headers["Authorization"] = f"Bearer {token}"
    server = _effective_ntfy_server()
    try:
        async with http.post(
            f"{server}/{topic}", data=body, headers=headers, timeout=10,
        ) as resp:
            if resp.status == 200:
                log.info("Notified: %s", title)
                return True, muted_until
            if resp.status == 429:
                log.warning("ntfy daily quota hit (429) — muting publishes 30 min")
                return False, now + 1800
            log.warning("ntfy rejected (%s): %s", resp.status,
                        (await resp.text())[:200])
    except Exception as e:
        log.warning("ntfy failed: %s", e)
    return False, muted_until


async def _clear_ntfy_seq(http, seq_id, topic_kind="sessions", action="clear"):
    """Clear or delete an active ntfy sequence notification (PUT .../{seq_id}/clear or DELETE .../{seq_id}).
    Treats HTTP 200 and 404 (already gone) as success (True)."""
    if not seq_id:
        return True
    topic = _effective_ntfy_topic(topic_kind)
    if not topic:
        return False
    server = _effective_ntfy_server()
    safe_seq = quote(str(seq_id), safe="")
    if action == "delete":
        method, url = "DELETE", f"{server}/{topic}/{safe_seq}"
    else:
        method, url = "PUT", f"{server}/{topic}/{safe_seq}/clear"
    headers = {}
    token = await _get_ntfy_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        async with http.request(method, url, headers=headers, timeout=10) as resp:
            if resp.status in (200, 204, 404):
                return True
            log.warning("ntfy %s rejected (%s) for %s: %s",
                        action, resp.status, seq_id, (await resp.text())[:200])
    except Exception as e:
        log.warning("ntfy %s failed for %s: %s", action, seq_id, e)
    return False


_REAL_POST_NTFY = _post_ntfy
_DEFAULT_POST_NTFY = _post_ntfy
UPDATE_WAKES = 150             # legacy constant retained for backwards compatibility
WAKE_DAILY_CAP = 240           # emergency APNs daily guard for non-update pings


async def _send_ntfy(
    http, title, priority, tags, body, now, muted_until,
    agent="cc", click=None, wake=True, seq_id=None, topic_kind="sessions",
):
    """Check agent-aware mute and dispatch to _post_ntfy (7-arg & 10-arg mock safe)."""
    if _ntfy_muted(title, agent=agent):
        log.info("Muted (%s): %s", agent, title)
        return False, muted_until
    if _post_ntfy is _REAL_POST_NTFY:
        return await _post_ntfy(
            http, title, priority, tags, body, now, muted_until,
            agent=agent, click=click, wake=wake, seq_id=seq_id, topic_kind=topic_kind,
        )
    if _post_ntfy is _DEFAULT_POST_NTFY:
        params = inspect.signature(_post_ntfy).parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kw = {}
        for k, v in (("agent", agent), ("click", click), ("wake", wake),
                     ("seq_id", seq_id), ("topic_kind", topic_kind)):
            if has_varkw or k in params:
                kw[k] = v
        return await _post_ntfy(http, title, priority, tags, body, now, muted_until, **kw)
    return await _post_ntfy(http, title, priority, tags, body, now, muted_until)


_DEFAULT_SEND_NTFY = _send_ntfy
_NOTIFY_WAKE = asyncio.Event()


def _current_notify_wake():
    """Return _NOTIFY_WAKE bound-safe for the active event loop across multiple asyncio.run() test runs."""
    global _NOTIFY_WAKE
    loop = asyncio.get_running_loop()
    ev_loop = getattr(_NOTIFY_WAKE, "_loop", None)
    if ev_loop is not None and ev_loop is not loop:
        _NOTIFY_WAKE = asyncio.Event()
    return _NOTIFY_WAKE


def _notify_wake():
    """Pulse _NOTIFY_WAKE so CcNews.wait / _monitor_cc dispatches new ledger rows in <5 ms."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None:
        _current_notify_wake().set()
        return
    ev_loop = getattr(_NOTIFY_WAKE, "_loop", None)
    if ev_loop is not None and not ev_loop.is_closed():
        ev_loop.call_soon_threadsafe(_NOTIFY_WAKE.set)
    else:
        _NOTIFY_WAKE.set()


# tmux's own words for "no server": then there are no panes, and that is known. Any other
# failure of the read (an error, the 5 s timeout) says nothing about the panes.
_NO_TMUX_SERVER_RX = re.compile(r"no server running|error connecting to .*No such file or directory")


def _monitor_local_snapshot():
    """Sync read of local claude panes + registry (offloaded to a thread). The panes are
    None when tmux could not be read: list_panes() answers [] then, which the notifier
    took for "every session is gone" (a false "vanished mid-work", every session
    re-seeded as already pinged). agy has the same rule for a host that does not answer."""
    try:
        panes = [p for p in _read_panes() if p["command"] == "claude"]
    except Exception as e:
        if (isinstance(e, subprocess.CalledProcessError)
                and _NO_TMUX_SERVER_RX.search(str(e.stderr or ""))):
            panes = []
        else:
            log.warning("Failed to list tmux panes: %s — the cc notifier keeps its state", e)
            panes = None
    registry = read_session_registry()
    return panes, registry


def _new_cc_monitor_state():
    """What the fleet watch remembers of the local Claude Code (`cc`) sessions. Their
    turns are not here: lib/ccpings.py reads those from the transcripts."""
    return {
        "prev_state": {},      # session -> last observed state
        "agents_pinged": set(),  # sessions already pinged for their current fan-out
        "fanout_check": {},    # session -> ts of last fan-out capture_pane_tail (1/30 s)
        "parked": set(),       # claude panes showing the workspace-trust dialog (no REPL)
        "parked_check": {},    # session -> ts of last parked check (1/30 s per pane)
        "parked_pending": {},  # session -> ts first seen parked, awaiting the aggregate ping
        "reg_watch": {"lost_since": None, "alerted_at": None},  # state-source loss watchdog
        "vocab_watch": {"alerted_at": None},                    # unknown status values
        "announced": False,    # the one-time "session-state source" log line
        "fault_at": {},        # what failed -> ts of its last logged traceback (_monitor_fault)
    }


def _monitor_fault(fault_at, key, what, exc, now):
    """A fault in one part of the notifier: never silent, never a flood — one full
    traceback a minute for each `key`. The part runs again on the next tick."""
    if now - fault_at.get(key, 0.0) >= 60:
        fault_at[key] = now
        log.warning("notifier: %s failed (it runs again in 5 s): %s", what, exc, exc_info=exc)


def _cc_rows(panes, registry):
    """One row per tmux session that runs Claude: {name, state, pane, rec}. Of several
    claude panes the most urgent one speaks, as in agy.rows and fleet.rows: a dialog, then
    a working pane, then one at rest (whose status changed last), then one without a
    record. A status that is not a known string is working (the map's rule)."""
    best = {}
    for p in panes:
        rec = registry_record(p, registry)
        status = rec.get("status") if rec is not None else None
        if rec is None:
            state, rank = "waiting", 3
        else:
            state = (REGISTRY_STATUS_TO_STATE.get(status, UNKNOWN_STATUS_STATE)
                     if isinstance(status, str) else UNKNOWN_STATUS_STATE)
            rank = 0 if status == "waiting" else 1 if state == "working" else 2
        at = rec.get("statusUpdatedAt") if rec is not None else None
        order = (rank, -at if isinstance(at, (int, float)) else 0)
        if p["session"] not in best or order < best[p["session"]][0]:
            best[p["session"]] = (order, {"name": p["session"], "state": state, "pane": p, "rec": rec})
    return [row for _order, row in best.values()]


def _cc_session_notes(row, now, state):
    """One session's part of _cc_fleet_notes: the fan-out note, and the trust dialog."""
    sid, target, st = row["name"], row["pane"]["target"], row["state"]
    parked, agents_pinged = state["parked"], state["agents_pinged"]
    was = state["prev_state"].get(sid)
    state["prev_state"][sid] = st
    if row["rec"] is None:
        if now - state["parked_check"].get(sid, 0.0) >= 30:
            state["parked_check"][sid] = now
            if is_trust_dialog(capture_pane_tail(target, 20)):
                if sid not in parked and was is not None:
                    state["parked_pending"][sid] = now
                parked.add(sid)
            else:
                parked.discard(sid)
    elif sid in parked:
        parked.discard(sid)
        state["parked_pending"].pop(sid, None)
    if st != "working":
        agents_pinged.discard(sid)
        return []
    if was is None:
        agents_pinged.add(sid)               # it worked before the notifier started
    if (sid in agents_pinged or now - state["fanout_check"].get(sid, 0.0) < 30
            or CcNotifier._muted(f"{sid}: 1 agent(s) fanned out")):      # no screen read for a ping nobody gets
        return []
    state["fanout_check"][sid] = now
    wsub, agents, detail = classify_working_state(capture_pane_tail(target, 12))
    if wsub != "subagents":
        return []
    agents_pinged.add(sid)
    return [ccpings.note_row(f"fanout:{sid}:{int(now)}", sid, f"{sid}: {agents} agent(s) fanned out",
                             "low", "gear", detail or "subagents working", now)]


def _cc_fleet_notes(panes, registry, now, state):
    """What no transcript tells about the local cc fleet, as ledger rows: a session that
    vanished mid-work, a fan-out, panes parked at Claude's trust dialog. Also runs the
    registry and vocabulary watches. `panes` None: tmux could not be read, so nothing is
    known this tick and every session keeps its bookkeeping (agy's rule for a host that
    does not answer)."""
    if panes is None:
        return []
    prev, fault_at, notes = state["prev_state"], state["fault_at"], []
    try:
        covered, total = _registry_watch(panes, registry, now, state["reg_watch"])
        _vocab_watch(registry, now, state["vocab_watch"])
        if not state["announced"]:
            state["announced"] = True
            log.info("session-state source: %d/%d claude panes have a live Claude Code registry record (%s)",
                     covered, total, _sessions_dirs_label())
    except Exception as e:
        _monitor_fault(fault_at, "cc-watch", "the registry watch", e, now)

    rows = _cc_rows(panes, registry)
    live = {r["name"] for r in rows}
    kept = (prev, state["fanout_check"], state["parked"], state["parked_check"], state["parked_pending"],
            state["agents_pinged"])
    for old in [s for s in prev if s not in live]:
        new = _renamed_to(old, live)
        if new in live:
            _rekey(old, new, *kept)
    gone = [s for s in prev if s not in live]
    crashed = sorted(s for s in gone if prev[s] == "working")
    for sid in gone:
        for box in kept:
            box.discard(sid) if isinstance(box, set) else box.pop(sid, None)
    if crashed:
        title = (f"{crashed[0]} vanished mid-work" if len(crashed) == 1
                 else f"{len(crashed)} sessions vanished mid-work")
        notes.append(ccpings.note_row(f"vanished:{crashed[0]}:{int(now)}", crashed[0], title, "high", "skull",
                                      f"tmux pane(s) disappeared while working: {', '.join(crashed[:6])}", now))
    for row in rows:
        try:
            notes += _cc_session_notes(row, now, state)
        except Exception as e:
            _monitor_fault(fault_at, f"cc:{row['name']}", f"cc session {row['name']}", e, now)

    pending = state["parked_pending"]        # a boot wave of parked panes is one ping
    if pending and now - min(pending.values()) >= PARKED_AGGREGATE_SECS:
        names = sorted(pending)
        pending.clear()
        title = (f"{names[0]} parked at Claude's trust dialog" if len(names) == 1
                 else f"{len(names)} sessions parked at Claude's trust dialog")
        notes.append(ccpings.note_row(
            f"parked:{names[0]}:{int(now)}", names[0], title, "high", "lock",
            "no Claude running there — answer Yes in the pane, or run: clanker tmux accept-trust  "
            f"({', '.join(names[:8])}{', …' if len(names) > 8 else ''})", now))
    return notes


class CcNotifier:
    """The cc half of the notifier. `look` (blocking, in its own thread, so that neither a
    slow agy host nor a full thread pool holds it up) turns what is new into ledger rows;
    `tick` then sends what is due. The two are apart on purpose: a ping that is decided is
    on disk before the first try to send it."""

    def __init__(self, ledger=None):
        self.thread = ThreadPoolExecutor(1, thread_name_prefix="cc-pings")
        self.ledger, self.watcher = ledger, None
        self.state = _new_cc_monitor_state()
        self.muted_until, self.pruned_at = 0.0, 0.0      # ntfy's quota; the ledger's last prune
        self.fleet_at, self.names = 0.0, {}              # the last tmux read: pane id -> session name
        self.sent_at, self.folders = 0.0, []             # the last ping; the registry folders
        self.rows = 0                                    # how many turns the last look decided
        self.held = None                                 # when the newest of the pings that wait for a burst's end came

    def look(self, clock=time.time, touched=None):
        """`touched`: {(registry folder, record file)} of the sessions with news; None: look at all."""
        if self.watcher is None:
            self.ledger = self.ledger or pingledger.Ledger()
            self.watcher = ccpings.Watcher(
                self.ledger, muted=self._muted,
                on_fault=lambda name, e: _monitor_fault(self.state["fault_at"], f"turns:{name}",
                                                        f"reading the turns of {name}", e, time.time()))
        if touched:
            some = [claude_registry.read_record(*t) for t in touched]
            if all(some):                                    # one that is gone: look at all
                now = clock()
                self.rows = self.watcher.step(some, now, self.names, part=True)
                if self.rows:
                    self.held = now
                # A burst (a usage limit for all) stays one ping: soon after a ping, the next ones wait until no
                # more come, or for the next full look.
                burst = now - self.sent_at < NOTIFY_TICK_SECS and self.held and now - self.held < BURST_GAP_SECS
                return [] if burst else self._due(now)
        self.folders = [d for _slot, d in accounts.sessions_dirs(accounts.slots_or_home()[0])]
        fleet = clock() - self.fleet_at >= FLEET_WATCH_SECS
        panes, registry = _monitor_local_snapshot() if fleet else (None, read_session_registry())
        now = clock()
        if fleet:
            self.fleet_at = now
            if panes is not None:
                self.names = {p["pane_id"]: p["session"] for p in panes if p.get("pane_id")}
        try:
            notes = _cc_fleet_notes(panes, registry, now, self.state)
            for n in notes:
                if self._muted(n["title"]):
                    n.update(status="dropped", reason="muted")
            if notes:
                self.ledger.commit(None, None, None, notes, now)
        except Exception as e:
            _monitor_fault(self.state["fault_at"], "cc-fleet", "the cc fleet watch", e, now)
        self.rows = self.watcher.step(registry, now, self.names)
        if now - self.pruned_at > 3600:
            self.pruned_at = now
            self.ledger.prune(now)
        return self._due(now)

    def _due(self, now):
        self.held = None
        if now < self.muted_until:
            return []
        if hasattr(self.ledger, "due_v2"):
            pings = self.ledger.due_v2(now)
        else:
            pings = [(*p, None, "sessions") for p in self.ledger.due(now)]
        out = []
        for title, prio, tags, body, keys, seq_id, topic_kind in pings:
            agent, link = self._link(keys)
            out.append((title, prio, tags, body, keys, agent, link, seq_id, topic_kind))
        return out

    def _link(self, keys):
        """(agent, what a tap opens). A session in tmux opens by its name, another by its open_id
        (paneless_sessions)."""
        import session_flow
        base = _effective_base_url()
        whose = self.ledger.whose(keys)
        if whose is None:
            return "cc", _session_link(None)
        sid, name = whose
        s_sid = str(sid or "")
        if s_sid.startswith("signin:"):
            return "cc", f"{base}/#signout" if base else None
        if s_sid.startswith("agy:") or session_flow.agent_of(name) == "agy":
            return "agy", _session_link(name)
        if s_sid.startswith(("parked:", "vanished:", "fanout:")):
            return "cc", _session_link(name)
        if name not in self.names.values():
            recs = getattr(self.watcher, "recs", None)
            rec = recs.get(s_sid) if isinstance(recs, dict) else None
            if rec and (rec.get("pane_id") or rec.get("tmux_session")):
                pane_name = self.names.get(rec.get("pane_id")) or rec.get("tmux_session")
                if pane_name:
                    return "cc", _session_link(pane_name)
            name = _open_id({"sessionId": sid})
        return "cc", _session_link(name)

    @staticmethod
    def _muted(title):
        return not (_effective_ntfy_topic("sessions") or _effective_ntfy_topic("ops")) or _ntfy_muted(title)

    async def tick(self, http, clock=time.time, touched=None):
        """One look and what it found to send (plus pending sequence auto-clears). True when a ping went out."""
        run, sent = asyncio.get_running_loop().run_in_executor, False
        for item in await run(self.thread, self.look, clock, touched):
            if len(item) == 9:
                title, prio, tags, body, keys, agent, link, seq_id, topic_kind = item
            else:
                title, prio, tags, body, keys, agent, link = item
                seq_id, topic_kind = None, "sessions"
            if title.endswith(": update"):
                wake = False
            elif hasattr(self.ledger, "sent_today"):
                wake = await run(self.thread, self.ledger.sent_today, clock()) < WAKE_DAILY_CAP
            else:
                wake = True
            if _send_ntfy is _DEFAULT_SEND_NTFY:
                ok, self.muted_until = await _send_ntfy(
                    http, title, prio, tags, body, clock(), self.muted_until,
                    agent=agent, click=link, wake=wake, seq_id=seq_id, topic_kind=topic_kind,
                )
            else:
                extra = {} if wake else {"wake": False}
                if seq_id is not None:
                    extra["seq_id"] = seq_id
                if topic_kind and topic_kind != "sessions":
                    extra["topic_kind"] = topic_kind
                try:
                    ok, self.muted_until = await _send_ntfy(
                        http, title, prio, tags, body, clock(), self.muted_until,
                        agent=agent, click=link, **extra,
                    )
                except TypeError:
                    ok, self.muted_until = await _send_ntfy(
                        http, title, prio, tags, body, clock(), self.muted_until,
                        agent=agent, click=link, **({} if wake else {"wake": False}),
                    )
            now = clock()
            if ok:
                self.sent_at, sent = now, True
                await run(self.thread, self.ledger.sent, keys, now)
            else:
                await run(self.thread, self.ledger.failed, keys, now, self.muted_until)
        if (self.ledger is not None and hasattr(self.ledger, "clears_due")
                and clock() >= self.muted_until):
            for seq_id, c_topic_kind, action in await run(self.thread, self.ledger.clears_due, clock()):
                ok = await _clear_ntfy_seq(http, seq_id, topic_kind=c_topic_kind or "sessions", action=action or "clear")
                now = clock()
                if ok:
                    await run(self.thread, self.ledger.clear_done, seq_id)
                else:
                    await run(self.thread, self.ledger.clear_failed, seq_id, now, self.muted_until)
        return sent


class CcNews:
    """Which cc sessions have news on disk (lib/fswatch.py), so that the notifier looks at those at
    once. A record of the registry that changes is news. A transcript changes with every tool call:
    the lines that are new count when a turn ends in them, or when a decision of the session waits."""

    def __init__(self):
        self.event, self.touched, self.on, self.watcher = asyncio.Event(), set(), {}, None

    def follow(self, folders, watcher):
        """Watch these registry folders, and the transcripts that `watcher` (lib/ccpings.py) reads."""
        self.watcher, files = watcher, _files
        if files is None:                        # no server runs, or it stops
            return
        want = {d: None for d in folders}
        want.update({watcher.paths[sid]: sid for sid in watcher.recs if sid in watcher.paths})
        for p in [p for p in self.on if p not in want or not files.watching(p)]:
            files.remove(p, self.on.pop(p)[0])
        for p, sid in want.items():
            if p not in self.on:
                cb = functools.partial(self._transcript, p, sid) if sid else functools.partial(self._record, p)
                if files.add(p, cb):
                    self.on[p] = (cb, watcher.readers[p][2]["pos"] if p in watcher.readers else 0)

    def _record(self, d, name):
        if name.endswith(".json"):
            self._look((d, name))

    def _transcript(self, path, sid, _name):
        cb, at = self.on.get(path, (None, 0))
        rec = self.watcher.recs.get(sid)
        if cb is None or rec is None:
            return
        try:
            with open(path, "rb") as f:
                f.seek(at)
                raw = f.read(1 << 20)
        except OSError:
            return
        self.on[path] = (cb, at + raw.rfind(b"\n") + 1)
        if (b'"turn_duration"' in raw or b'"stop_hook_summary"' in raw
                or b'"isApiErrorMessage"' in raw or sid in self.watcher.again
                or len(raw) == 1 << 20):
            self._look((rec["sessions_dir"], f"{rec['pid']}.json"))

    def _look(self, record):
        self.touched.add(record)
        self.event.set()

    async def wait(self, secs):
        """The records with news as soon as there are some (or set() on _notify_wake), None after `secs` without."""
        wake = _current_notify_wake()
        if not (self.event.is_set() or wake.is_set()):
            t1 = asyncio.create_task(self.event.wait())
            t2 = asyncio.create_task(wake.wait())
            try:
                done, _ = await asyncio.wait(
                    {t1, t2}, timeout=max(0.0, secs), return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                for t in (t1, t2):
                    if not t.done():
                        t.cancel()
                await asyncio.gather(t1, t2, return_exceptions=True)
            if not done:
                return None
        if wake.is_set():
            wake.clear()
        if self.event.is_set():
            self.event.clear()
        touched, self.touched = self.touched, set()
        return touched


class AgyNotifier:
    """The agy half: finished turns and dialogs of the sessions on the agy hosts become rows of the
    same ledger (lib/agypings.py), and CcNotifier.tick sends them with the rest. Its reads wait on
    the hosts, so it has its own loop, thread and database connection: no host holds up the cc pings."""

    def __init__(self, ledger=None):
        self.thread = ThreadPoolExecutor(1, thread_name_prefix="agy-pings")
        self.ledger, self.watcher, self.fault_at = ledger, None, {}

    @staticmethod
    def _muted(title):
        return not _effective_ntfy_topic("sessions") or _ntfy_muted(title, agent="agy")

    def _start(self):
        if self.watcher is None:
            self.ledger = self.ledger or pingledger.Ledger()
            self.watcher = agypings.Watcher(
                self.ledger, muted=self._muted,
                on_fault=lambda name, e: _monitor_fault(self.fault_at, f"agy:{name}", f"reading the turns of {name}",
                                                        e, time.time()))
        return self.watcher

    async def tick(self, clock=time.time):
        """One pass; returns False when there is no agy host."""
        import agy
        if not agy.hosts():
            return False
        run = asyncio.get_running_loop().run_in_executor
        watcher = await run(self.thread, self._start)
        rows, _usage, _down = await _agy_snapshot()
        news = await run(self.thread, watcher.read, rows, clock())
        rows, _usage, down = await _agy_snapshot(max_age=0 if news else 4.0)     # the state after the news
        judged = await run(self.thread, watcher.judge, rows, down, clock())
        if judged and (not isinstance(judged, (int, float)) or judged > 0):
            _notify_wake()
        if news:
            _list_touch()                                        # a card may show a question now
        return True


async def _monitor_cc(http):
    """Every session every NOTIFY_TICK_SECS, whatever the file events say; one with news at once,
    and one whose decision waits for a time at that time."""
    notifier, news, fault_at, touched, full_at = CcNotifier(), CcNews(), {}, None, 0.0
    while True:
        try:
            sent = await notifier.tick(http, touched=touched)
            if notifier.rows:
                _list_touch()                                    # a card may show a question now
            if touched is None or sent:
                full_at = time.monotonic() + NOTIFY_TICK_SECS
            if touched is None:
                news.follow(notifier.folders, notifier.watcher)
        except Exception as e:
            full_at = time.monotonic() + NOTIFY_TICK_SECS
            _monitor_fault(fault_at, "cc", "the cc tick", e, time.time())
        left, touched = full_at - time.monotonic(), None
        again = notifier.watcher.again if notifier.watcher else {}
        if left > 0:
            soon = min([*again.values(), (notifier.held or 1e18) + BURST_GAP_SECS]) - time.time()
            touched = await news.wait(min(left, max(0.05, soon)))
        if touched is None and time.monotonic() < full_at:       # the time of a decision that waited
            recs = [notifier.watcher.recs[sid] for sid, t in again.items() if t <= time.time() and sid in notifier.watcher.recs]
            touched = {(r["sessions_dir"], f"{r['pid']}.json") for r in recs}


async def _monitor_agy():
    notifier, fault_at = AgyNotifier(), {}
    while True:
        rest = 1
        try:
            rest = 1 if await notifier.tick() else 60
        except Exception as e:
            _monitor_fault(fault_at, "agy", "the agy tick", e, time.time())
            rest = 5
        await asyncio.sleep(rest)


async def _ping_watchdog():
    """Compare finished turns with the ledger once a minute (pingledger.watch): what the
    notifier missed is one clanker alert and one ping. `clanker alert check` (cron) runs
    the same check from outside, for the case that this process is dead."""
    fault_at = {}
    while True:
        await asyncio.sleep(60)
        try:
            import alerts
            rows, _usage, _down = await _agy_snapshot()
            missed = await asyncio.to_thread(alerts.check_pings, None, rows)
            for _key, name, what in missed or []:
                log.warning("ping watchdog: %s: %s", name, what)
        except Exception as e:
            _monitor_fault(fault_at, "watchdog", "the ping watchdog", e, time.time())


async def _usage_watchdog():
    """Keep the usage figures of every account fresh and say which link broke (lib/usage_watch.py),
    once a minute. `clanker alert check` (cron) runs the same check from outside."""
    fault_at, said = {}, set()
    while True:
        await asyncio.sleep(60)
        try:
            import alerts
            standing = await asyncio.to_thread(alerts.check_usage)
            for key, msg in standing:
                if key not in said:
                    log.warning("usage watchdog: %s", msg)
            said = {key for key, _msg in standing}
        except Exception as e:
            _monitor_fault(fault_at, "usage", "the usage watchdog", e, time.time())


async def monitor_sessions(app):
    """The notifier: the cc loop, the agy loop and the watchdog, side by side. None waits
    for another (an agy host that does not answer took the cc pings along)."""
    async with ClientSession() as http:
        await asyncio.gather(_monitor_cc(http), _monitor_agy(), _ping_watchdog(), _usage_watchdog())


async def session_reaper(app):
    """Periodically clean up orphaned web-* tmux sessions."""
    while True:
        await asyncio.sleep(120)
        try:
            await asyncio.to_thread(cleanup_web_sessions)
        except Exception:
            pass


# ══════════════════════════════════════════════════════════════════════════════
# Orchestration web controls (optional subsystem — lib/orch; OFF by default)
# ══════════════════════════════════════════════════════════════════════════════

def _orch():
    """Lazy import of the orchestration package; None if unavailable."""
    try:
        import orch
        return orch
    except Exception:
        return None


async def handle_orch_state(request):
    o = _orch()
    if not o:
        return web.json_response({"available": False})
    from orch import store, control
    return web.json_response({
        "available": True,
        "config": control.get_config(),
        "sessions": store.list_sessions(),
        "backlog": store.list_backlog(),
        "events": store.recent_events(20),
    })


async def handle_orch_config(request):
    if not _orch():
        return web.json_response({"error": "unavailable"}, status=400)
    from orch import control
    data = await request.json()
    updates = {k: v for k, v in (data or {}).items() if k in control.DEFAULTS}
    cfg = control.set_config(**updates)
    log.info("orch config set by %s: %s", request.get("user", "?"), updates)
    return web.json_response({"config": cfg})


async def handle_orch_spawn(request):
    if not _orch():
        return web.json_response({"error": "unavailable"}, status=400)
    from orch import control, spawn as orch_spawn
    if not control.enabled():
        return web.json_response({"error": "orchestration is off"}, status=400)
    data = await request.json()
    task = (data.get("task") or "").strip()
    if not task:
        return web.json_response({"error": "task required"}, status=400)
    loop = asyncio.get_event_loop()
    rec = await loop.run_in_executor(
        None, lambda: orch_spawn.spawn(task, project=data.get("project") or None,
                                       headless=bool(data.get("headless")),
                                       account=(data.get("account") or None)))
    log.info("orch spawn by %s: %s", request.get("user", "?"), task[:80])
    return web.json_response(rec)


async def handle_orch_session_action(request):
    if not _orch():
        return web.json_response({"error": "unavailable"}, status=400)
    from orch import spawn as orch_spawn, store
    sid, action = request.match_info["id"], request.match_info["action"]
    if not store.get_session(sid):
        return web.json_response({"error": "no such session"}, status=404)
    if action == "stop":
        loop = asyncio.get_event_loop()
        ok = await loop.run_in_executor(None, lambda: orch_spawn.stop(sid))
        log.info("orch stop %s by %s", sid[:10], request.get("user", "?"))
        return web.json_response({"ok": ok})
    return web.json_response({"error": f"unknown action {action}"}, status=400)


async def orch_supervise(app):
    """Background supervise loop — a no-op every tick unless orchestration is enabled.
    Toggling it on from the WebUI starts real passes within ~8s; off stops them."""
    while True:
        await asyncio.sleep(8)
        try:
            if not _orch():
                continue
            from orch import control, daemon as orch_daemon
            if not control.enabled():
                continue
            loop = asyncio.get_event_loop()
            await loop.run_in_executor(None, orch_daemon.supervise_once)
        except Exception as e:
            log.debug("orch supervise error: %s", e)


async def dashboard_refresher(app):
    """Keep the data of the analytics and the packed files of the page ready, so that no request waits for them."""
    packed = None
    while True:
        try:
            t0, state = time.time(), webpage.state()
            async with _loop_lock(_analytics_locks):
                await _make_analytics()
            if state != packed:
                await asyncio.to_thread(webpage.pack_files)
                packed = state
            log.debug("the page's data made in %.2fs", time.time() - t0)
        except Exception as e:
            log.warning("dashboard refresh failed: %s", e)
        await asyncio.sleep(120)


_BG_TASK_KEYS = {
    name: web.AppKey(name, asyncio.Task)
    for name in ("monitor_task", "reaper_task", "orch_task", "dashboard_task",
                 "sysmon_task", "lease_task")
}


async def start_background(app):
    global _tmux_ctl, _files
    await asyncio.to_thread(cleanup_web_sessions)
    _tmux_ctl = tmuxctl.Control(asyncio.get_running_loop(), _list_touch)
    _files = fswatch.Watch(asyncio.get_running_loop())
    import agy
    agy.keep_readers(True)
    app[_BG_TASK_KEYS["monitor_task"]] = asyncio.create_task(monitor_sessions(app))
    app[_BG_TASK_KEYS["reaper_task"]] = asyncio.create_task(session_reaper(app))
    app[_BG_TASK_KEYS["orch_task"]] = asyncio.create_task(orch_supervise(app))
    app[_BG_TASK_KEYS["dashboard_task"]] = asyncio.create_task(dashboard_refresher(app))
    app[_BG_TASK_KEYS["sysmon_task"]] = asyncio.create_task(sysmon_warmer(app))
    app[_BG_TASK_KEYS["lease_task"]] = asyncio.create_task(lease_reconciler(app))


async def stop_background(app):
    global _tmux_ctl, _files
    ctl, _tmux_ctl, files, _files = _tmux_ctl, None, _files, None
    if ctl is not None:
        ctl.close()
    if files is not None:
        files.close()
        import agy
        await asyncio.to_thread(agy.keep_readers, False)
    for key in _BG_TASK_KEYS.values():
        task = app.get(key)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
    await asyncio.to_thread(cleanup_web_sessions)


# ══════════════════════════════════════════════════════════════════════════════
# App setup
# ══════════════════════════════════════════════════════════════════════════════

def create_app():
    vhost_mw = vhost_proxy.make_vhost_middleware(_cookie_secret, _is_https, BUILD_ID)
    middlewares = [socket_middleware, vhost_mw, security_middleware, auth_middleware]

    app = web.Application(middlewares=middlewares)
    signin.load(_signed_out_file())
    app.router.add_get("/", handle_index)
    app.router.add_get("/go/{slug}", handle_go)
    app.router.add_get("/healthz", handle_healthz)   # unauthenticated (see auth_middleware)
    app.router.add_get("/favicon.ico", handle_favicon)  # unauthenticated SVG icon
    app.router.add_get("/manifest.webmanifest", handle_manifest)
    app.router.add_get("/sw.js", handle_sw)
    app.router.add_get("/api/webpush/config", handle_webpush_config)
    app.router.add_post("/api/webpush/subscribe", handle_webpush_subscribe)
    app.router.add_post("/api/webpush/unsubscribe", handle_webpush_unsubscribe)
    app.router.add_get("/api/ntfy/setup", handle_ntfy_setup)
    app.router.add_post("/api/ntfy/test", handle_ntfy_test)
    import webapp
    for icon in webapp.ICONS:                        # before the static /vendor/ below
        app.router.add_get("/vendor/" + icon, handle_app_icon)
    app.router.add_get("/api/status", handle_status)
    app.router.add_get("/ws/sessions", handle_list)
    app.router.add_get("/api/reader/{session}", handle_reader)
    app.router.add_get("/api/actions/{session}", handle_actions)
    app.router.add_get("/api/orch", handle_orch_state)
    app.router.add_post("/api/orch/config", handle_orch_config)
    app.router.add_post("/api/orch/spawn", handle_orch_spawn)
    app.router.add_post("/api/orch/session/{id}/{action}", handle_orch_session_action)
    app.router.add_post("/api/session/new", handle_session_new)
    app.router.add_post("/api/session/close", handle_session_close)
    app.router.add_post("/api/session/switch", handle_session_switch)
    app.router.add_get("/api/accounts", handle_accounts)
    app.router.add_get("/api/projects", handle_projects)
    app.router.add_get("/api/sysmon", handle_sysmon)
    app.router.add_get("/ws/sysmon", handle_ws_sysmon)
    app.router.add_get("/ws/view/{session}", handle_view)
    app.router.add_get("/ws/terminal/{session}", handle_terminal)

    # Vendored JS/CSS (xterm, qrcode) served locally — no external CDN dependency,
    # so the page never blocks on a slow/unreachable jsdelivr. Public (auth-exempt).
    app.router.add_get("/vendor/{name:.+}", handle_asset)
    # The dashboard's own CSS/JS, behind auth like the page itself (not exempted below).
    app.router.add_get("/app/{name:.+}", handle_asset)
    app.router.add_get("/analytics.js", handle_analytics)

    app.router.add_get("/auth/login", handle_login)
    app.router.add_post("/auth/login", handle_login_submit)
    app.router.add_get("/auth/register", handle_register)
    app.router.add_post("/auth/register", handle_register_submit)
    app.router.add_get("/auth/setup", handle_setup)
    app.router.add_post("/auth/setup", handle_setup_submit)
    app.router.add_get("/auth/logout", handle_logout)
    app.router.add_post("/auth/logout", handle_logout)
    app.router.add_get("/auth/erased", handle_erased)

    # M2 (watchyourclankers merge): mount the read-only IDE-spectator at /wyc/.
    # Graceful no-op if wyc isn't installed (see lib/wyc_mount.py); clanker's
    # auth_middleware covers the sub-app, so /wyc/* needs the same login.
    from wyc_mount import mount_wyc
    mount_wyc(app, tmux_out=_tmux_out)

    app.on_startup.append(start_background)
    _reader_stop[0] = False
    app.on_shutdown.append(_reader_shutdown)
    app.on_shutdown.append(_sockets_shutdown)
    app.on_cleanup.append(stop_background)
    vhost_proxy.init_app(app)
    return app


def run_server(host=None, port=None, ntfy_topic=None):
    global HOST, PORT, NTFY_TOPIC, _bootstrap_token
    if host:
        HOST = host
    if port:
        PORT = port
    if ntfy_topic:
        NTFY_TOPIC = ntfy_topic

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )

    app = create_app()
    url = BASE_URL.rstrip("/") if BASE_URL else f"http://{HOST}:{PORT}"
    n_users = webauth.user_count()
    print(f"\n  CLANKER DASHBOARD")
    print(f"  {'─' * 50}")
    print(f"  URL:   {url}")
    print(f"  Users: {n_users} enrolled")
    if n_users == 0:
        # First run: open a one-time, token-gated web setup link. Closes the
        # moment the first account is created.
        _bootstrap_token = secrets.token_urlsafe(24)
        print(f"  ┌─ FIRST-RUN SETUP ─────────────────────────────")
        print(f"  │ No account yet. Create one in your browser:")
        print(f"  │   {url}/auth/register?token={_bootstrap_token}")
        print(f"  │ (one-time link; or run: clanker serve-user add <name>)")
        print(f"  └────────────────────────────────────────────────")
    else:
        print(f"  Login: {url}/auth/login   (username + password + TOTP)")
    print(f"  Net:   {_NET_TYPE} ({HOST})")
    if HOST not in ("127.0.0.1", "::1", "localhost"):
        print(f"         WARNING — bound to {HOST}, reachable beyond loopback. Prefer 127.0.0.1.")
    if _effective_ntfy_topic():
        print(f"  Ntfy:  {_effective_ntfy_server()}/{_effective_ntfy_topic()}")
    print(f"  {'─' * 50}\n")
    web.run_app(app, host=HOST, port=PORT, print=None, shutdown_timeout=STOP_SECS)


if __name__ == "__main__":
    run_server()
