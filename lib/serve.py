"""Live dashboard server with tmux terminal bridge, Google SSO, and push notifications."""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import pty
import fcntl
import re
import secrets
import struct
import subprocess
import sys
import termios
import time
import uuid
from collections import defaultdict
from urllib.parse import urlencode, quote

sys.path.insert(0, os.path.dirname(__file__))

from aiohttp import web, ClientSession

log = logging.getLogger("clanker.serve")

DATA_DIR = os.environ.get("CLANKER_DATA", "/data/clanker")

# ─── Configuration ───
PORT = int(os.environ.get("CLANKER_SERVE_PORT", "8899"))
BASE_URL = os.environ.get("CLANKER_BASE_URL", "")  # e.g. https://dashboard.eigenstate.app
NTFY_TOPIC = os.environ.get("CLANKER_NTFY_TOPIC", "")
NTFY_SERVER = os.environ.get("CLANKER_NTFY_SERVER", "https://ntfy.sh")
# Access token for a self-hosted/authenticated ntfy server (Bearer). Empty = none.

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
import claude_registry

# Cookie secret — auto-generate and persist if not provided
COOKIE_SECRET = os.environ.get("CLANKER_COOKIE_SECRET", "")
if not COOKIE_SECRET:
    _secret_path = os.path.join(DATA_DIR, ".cookie_secret")
    if os.path.exists(_secret_path):
        with open(_secret_path) as f:
            COOKIE_SECRET = f.read().strip()
    else:
        COOKIE_SECRET = secrets.token_hex(32)
        os.makedirs(os.path.dirname(_secret_path), exist_ok=True)
        with open(_secret_path, "w") as f:
            f.write(COOKIE_SECRET)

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

def _sign_cookie(subject):
    """Create an HMAC-signed 7-day session cookie for an authenticated user."""
    expires = int(time.time()) + 86400 * 7  # 7 days
    payload = f"{subject}:{expires}"
    sig = hmac.new(COOKIE_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{payload}:{sig}".encode()).decode()


def _sign_setup(username, ttl=600):
    """Short-lived (10 min) token authorising the TOTP-enrollment page. Issued
    only after a correct password on a not-yet-activated account."""
    expires = int(time.time()) + ttl
    payload = f"setup:{username}:{expires}"
    sig = hmac.new(COOKIE_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{payload}:{sig}".encode()).decode()


def _verify_setup(cookie):
    """Return the username from a valid, unexpired setup token, else None."""
    try:
        decoded = base64.urlsafe_b64decode(cookie).decode()
        payload, sig = decoded.rsplit(":", 1)
        expected = hmac.new(COOKIE_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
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
    try:
        decoded = base64.urlsafe_b64decode(cookie).decode()
        payload, sig = decoded.rsplit(":", 1)
        expected = hmac.new(COOKIE_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        user, expires_str = payload.rsplit(":", 1)
        if int(expires_str) < time.time():
            return None
        return user
    except Exception:
        return None


def _is_https(request):
    """Best-effort: are we behind https? (CF/tunnel sets X-Forwarded-Proto)."""
    if request.headers.get("X-Forwarded-Proto", "").lower() == "https":
        return True
    return bool(BASE_URL) and BASE_URL.startswith("https")


async def handle_logout(request):
    response = web.HTTPFound("/auth/login")
    response.del_cookie("clanker_session")
    return response


# ══════════════════════════════════════════════════════════════════════════════
# Middleware
# ══════════════════════════════════════════════════════════════════════════════

@web.middleware
async def auth_middleware(request, handler):
    """Only a valid signed session cookie grants access. The cookie is issued
    solely by handle_login_submit after a successful username + password + TOTP
    login. No token bypass, no OAuth, no trusted header."""
    if (request.path == "/healthz" or request.path.startswith("/auth/")
            or request.path.startswith("/vendor/")):
        return await handler(request)

    cookie = request.cookies.get("clanker_session")
    if cookie:
        user = _verify_cookie(cookie)
        if user:
            request["user"] = user
            return await handler(request)

    if request.path.startswith("/ws/") or request.path.startswith("/api/"):
        raise web.HTTPUnauthorized(text="Not authenticated")
    raise web.HTTPFound("/auth/login")


async def handle_healthz(request):
    """GET /healthz — unauthenticated liveness probe. Before this the only
    unauthenticated response was the login redirect (302), which proves the
    process accepts sockets but nothing else — the iron-law deploy check
    (service active + healthz 200 + build advanced) had no real target.
    Returns the running BUILD_ID so a restart-after-deploy is provable."""
    return web.json_response({"ok": True, "build": BUILD_ID})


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


def _login_html(error="", info=""):
    err = f'<div class="msg err">{error}</div>' if error else ""
    nfo = f'<div class="msg info">{info}</div>' if info else ""
    return f'''<!DOCTYPE html>
<html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Clanker — Login</title>
<style>
body {{ background: #0C0A09; color: #FAFAF9; font-family: 'JetBrains Mono', monospace; display: flex; justify-content: center; align-items: center; min-height: 100vh; margin: 0; }}
.login {{ background: #1C1917; padding: 40px; max-width: 380px; width: 90%; border-top: 3px solid #C2410C; }}
h1 {{ font-family: 'Instrument Serif', Georgia, serif; color: #FEF3C7; margin: 0 0 24px; font-weight: 400; letter-spacing: 0.05em; }}
label {{ display: block; font-size: 10px; text-transform: uppercase; letter-spacing: 0.1em; color: #78716C; margin-bottom: 6px; }}
input {{ width: 100%; padding: 12px; background: #292524; border: 1px solid #57534E; color: #FAFAF9; font-family: inherit; font-size: 16px; margin-bottom: 16px; box-sizing: border-box; }}
input:focus {{ border-color: #C2410C; outline: none; }}
input#code {{ letter-spacing: 0.4em; text-align: center; }}
button {{ width: 100%; padding: 12px; background: #C2410C; color: #FEF3C7; border: none; font-family: inherit; font-size: 13px; cursor: pointer; text-transform: uppercase; letter-spacing: 0.1em; }}
button:hover {{ background: #a33a0a; }}
.msg {{ font-size: 12px; padding: 8px 10px; margin-bottom: 16px; }}
.err {{ color: #FCA5A5; border-left: 2px solid #DC2626; background: rgba(220,38,38,0.08); }}
.info {{ color: #FCD34D; border-left: 2px solid #C2410C; background: rgba(194,65,12,0.08); }}
.hint {{ color: #57534E; font-size: 10px; margin-top: 14px; line-height: 1.5; }}
</style></head><body>
<div class="login">
  <h1>CL<span style="color:#C2410C">A</span>NKER</h1>
  {err}{nfo}
  <form method="POST" action="/auth/login" autocomplete="on">
    <label>Username</label>
    <input type="text" name="username" autocomplete="username" autofocus required>
    <label>Password</label>
    <input type="password" name="password" autocomplete="current-password" required>
    <label>Authenticator code <span style="text-transform:none;letter-spacing:0">or backup code</span></label>
    <input id="code" type="text" name="code" autocomplete="one-time-code"
           maxlength="12" placeholder="000000">
    <button type="submit">Sign in</button>
  </form>
  <div class="hint">Username + password + 6-digit code from Google Authenticator (or a one-time backup code).<br>
  First time? Enter username + password and leave the code blank — we'll set up your authenticator.</div>
</div></body></html>'''


async def handle_login(request):
    """GET /auth/login — show the login form."""
    if webauth.user_count() == 0:
        return web.Response(
            text=_login_html(info="No account yet. Open the one-time setup link printed when the "
                                  "server started (it contains a token), or run "
                                  "<code>clanker serve-user add &lt;name&gt;</code> on the host."),
            content_type="text/html")
    err = "Invalid username, password, or code." if request.query.get("error") else ""
    return web.Response(text=_login_html(error=err), content_type="text/html")


async def handle_login_submit(request):
    """POST /auth/login — verify all three factors, issue session cookie."""
    data = await request.post()
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    code = (data.get("code") or "").strip().replace(" ", "")

    wait = _lock_remaining(username)
    if wait:
        return web.Response(
            text=_login_html(error=f"Too many attempts — wait {wait}s and retry."),
            content_type="text/html", status=429)

    # Activated user: full three-factor login.
    if webauth.verify_login(username, password, code):
        _login_fails.pop(username, None)
        log.info("Login OK: %s", username)
        resp = web.HTTPFound("/")
        resp.set_cookie(
            "clanker_session", _sign_cookie(username),
            max_age=86400 * 7, httponly=True, samesite="Lax",
            secure=_is_https(request))
        return resp

    # Password correct but authenticator not yet set up → first-time enrollment.
    if webauth.check_password(username, password) and webauth.needs_totp_setup(username):
        _login_fails.pop(username, None)
        log.info("TOTP setup started: %s", username)
        resp = web.HTTPFound("/auth/setup")
        resp.set_cookie(
            "clanker_setup", _sign_setup(username),
            max_age=600, httponly=True, samesite="Lax", secure=_is_https(request))
        return resp

    _record_fail(username)
    log.warning("Login FAIL: user=%r", username or "(blank)")
    raise web.HTTPFound("/auth/login?error=1")


# ── First-time TOTP enrollment (scan QR in the browser, confirm a code) ──
def _setup_html(username, secret, uri, error=""):
    import json as _json
    err = f'<div class="msg err">{error}</div>' if error else ""
    grouped = " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))
    return f'''<!DOCTYPE html>
<html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Clanker — Set up 2FA</title>
<script src="/vendor/qrcode.js"></script>
<style>
body {{ background: #0C0A09; color: #FAFAF9; font-family: 'JetBrains Mono', monospace; display: flex; justify-content: center; align-items: center; min-height: 100vh; margin: 0; }}
.box {{ background: #1C1917; padding: 36px; max-width: 420px; width: 92%; border-top: 3px solid #C2410C; }}
h1 {{ font-family: 'Instrument Serif', Georgia, serif; color: #FEF3C7; margin: 0 0 8px; font-weight: 400; }}
p {{ color: #A8A29E; font-size: 12px; line-height: 1.6; margin: 0 0 18px; }}
.qr {{ background: #FAFAF9; padding: 12px; width: fit-content; margin: 0 auto 16px; }}
.qr img {{ display: block; image-rendering: pixelated; }}
.key {{ font-size: 12px; color: #FCD34D; text-align: center; letter-spacing: 0.15em; word-break: break-all; background: #292524; padding: 8px; margin-bottom: 18px; }}
label {{ display: block; font-size: 10px; text-transform: uppercase; letter-spacing: 0.1em; color: #78716C; margin-bottom: 6px; }}
input {{ width: 100%; padding: 12px; background: #292524; border: 1px solid #57534E; color: #FAFAF9; font: inherit; font-size: 16px; letter-spacing: 0.4em; text-align: center; margin-bottom: 16px; box-sizing: border-box; }}
input:focus {{ border-color: #C2410C; outline: none; }}
button {{ width: 100%; padding: 12px; background: #C2410C; color: #FEF3C7; border: none; font: inherit; font-size: 13px; cursor: pointer; text-transform: uppercase; letter-spacing: 0.1em; }}
button:hover {{ background: #a33a0a; }}
.msg {{ font-size: 12px; padding: 8px 10px; margin-bottom: 16px; }}
.err {{ color: #FCA5A5; border-left: 2px solid #DC2626; background: rgba(220,38,38,0.08); }}
.step {{ color: #78716C; font-size: 11px; }}
</style></head><body>
<div class="box">
  <h1>Set up 2FA</h1>
  <p class="step">Signed in as <b style="color:#FEF3C7">{username}</b>. One-time setup for your account.</p>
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
  qr.addData({_json.dumps(uri)});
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


def _recovery_codes_html(codes):
    items = "".join(f"<code>{c}</code>" for c in codes)
    return f'''<!DOCTYPE html>
<html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Clanker — Backup codes</title>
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
  <p class="warn">⚠ This is the only time they're shown. Regenerate anytime with <code>clanker serve-user recovery {""}</code>.</p>
  <a class="btn" href="/">I've saved them — continue →</a>
</div></body></html>'''


async def handle_setup_submit(request):
    """POST /auth/setup — confirm the first code, activate, show backup codes, sign in."""
    username = _verify_setup(request.cookies.get("clanker_setup", ""))
    if not username or not webauth.needs_totp_setup(username):
        raise web.HTTPFound("/auth/login")
    data = await request.post()
    code = (data.get("code") or "").strip().replace(" ", "")
    recovery_codes = webauth.activate_totp(username, code)
    if recovery_codes:
        log.info("TOTP activated: %s", username)
        # Log them in now, but show the one-time backup codes before the dashboard.
        resp = web.Response(text=_recovery_codes_html(recovery_codes), content_type="text/html")
        resp.set_cookie(
            "clanker_session", _sign_cookie(username),
            max_age=86400 * 7, httponly=True, samesite="Lax", secure=_is_https(request))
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
    err = f'<div class="msg err">{error}</div>' if error else ""
    return f'''<!DOCTYPE html>
<html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Clanker — Create account</title>
<style>
body {{ background: #0C0A09; color: #FAFAF9; font-family: 'JetBrains Mono', monospace; display: flex; justify-content: center; align-items: center; min-height: 100vh; margin: 0; }}
.box {{ background: #1C1917; padding: 36px; max-width: 380px; width: 92%; border-top: 3px solid #C2410C; }}
h1 {{ font-family: 'Instrument Serif', Georgia, serif; color: #FEF3C7; margin: 0 0 6px; font-weight: 400; }}
.step {{ color: #C2410C; font-size: 10px; text-transform: uppercase; letter-spacing: 0.15em; margin-bottom: 20px; }}
label {{ display: block; font-size: 10px; text-transform: uppercase; letter-spacing: 0.1em; color: #78716C; margin-bottom: 6px; }}
input {{ width: 100%; padding: 12px; background: #292524; border: 1px solid #57534E; color: #FAFAF9; font: inherit; font-size: 16px; margin-bottom: 16px; box-sizing: border-box; }}
input:focus {{ border-color: #C2410C; outline: none; }}
button {{ width: 100%; padding: 12px; background: #C2410C; color: #FEF3C7; border: none; font: inherit; font-size: 13px; cursor: pointer; text-transform: uppercase; letter-spacing: 0.1em; }}
button:hover {{ background: #a33a0a; }}
.msg {{ font-size: 12px; padding: 8px 10px; margin-bottom: 16px; }}
.err {{ color: #FCA5A5; border-left: 2px solid #DC2626; background: rgba(220,38,38,0.08); }}
.hint {{ color: #57534E; font-size: 11px; margin-top: 14px; line-height: 1.5; }}
</style></head><body>
<div class="box">
  <h1>Create your account</h1>
  <div class="step">Step 1 of 2 — account &nbsp;›&nbsp; <span style="color:#57534E">Step 2 — 2FA</span></div>
  {err}
  <form method="POST" action="/auth/register" autocomplete="on">
    <input type="hidden" name="token" value="{token}">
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
            '<style>body{background:#0C0A09;color:#A8A29E;font-family:monospace;'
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
        webauth.add_user(username, password)
    except ValueError as e:
        return web.Response(text=_register_html(token, str(e)),
                            content_type="text/html", status=400)
    log.info("First account created via web bootstrap: %s", username)
    resp = web.HTTPFound("/auth/setup")
    resp.set_cookie("clanker_setup", _sign_setup(username),
                    max_age=600, httponly=True, samesite="Lax", secure=_is_https(request))
    return resp


@web.middleware
async def security_middleware(request, handler):
    """Add security headers to all responses."""
    response = await handler(request)
    # WebSocket responses are already prepared by the time the handler returns;
    # setting headers on them is a no-op at best, so skip.
    if isinstance(response, web.WebSocketResponse):
        return response
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    # The dashboard is a single live HTML doc with inline JS/CSS (no hashed asset
    # filenames), and the JSON APIs return fresh data every poll. Without this,
    # mobile browsers + the CDN cache the page heuristically and keep serving a
    # STALE build — which is why new terminal features didn't appear after deploy.
    # no-store forces a fresh fetch every load so a redeploy always takes effect.
    # EXCEPT /vendor/: those libs change only with a repo update, and no-store
    # made every phone page-load re-pull ~350KB of xterm.js through the tunnel
    # (the single biggest "dashboard takes forever" cost, 2026-07-19).
    if request.path.startswith("/vendor/"):
        response.headers["Cache-Control"] = "public, max-age=604800"
    elif request.path.startswith("/app/"):
        # SPA assets change with every deploy (stable filenames), so no week-long
        # /vendor/ cache — but no-store is wasteful too. no-cache lets the browser
        # keep a copy and revalidate; the static handler answers with a cheap 304
        # off Last-Modified/ETag when unchanged.
        response.headers["Cache-Control"] = "no-cache"
    else:
        response.headers["Cache-Control"] = "no-store, must-revalidate"
    # Build stamp so "did the deploy land?" is answerable with `curl -I`.
    response.headers["X-Clanker-Build"] = BUILD_ID
    if _is_https(request):
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


# ══════════════════════════════════════════════════════════════════════════════
# Caching
# ══════════════════════════════════════════════════════════════════════════════

class Cache:
    """Simple TTL cache. Unkeyed by default (one slot); pass a key to get()/set()
    for an endpoint whose payload varies by a request param (e.g. /api/panes?sessions=)
    — each key gets its own TTL slot so distinct selections never clobber each other."""
    def __init__(self, ttl):
        self.ttl = ttl
        self._data = None
        self._time = 0
        self._keyed = {}

    def get(self, key=None):
        now = time.time()
        if key is not None:
            hit = self._keyed.get(key)
            if hit is not None and now - hit[1] < self.ttl:
                return hit[0]
            return None
        if now - self._time < self.ttl:
            return self._data
        return None

    def set(self, data, key=None):
        now = time.time()
        if key is not None:
            self._keyed[key] = (data, now)
            # Bound the keyed map — selections churn as the operator changes tiles;
            # drop entries past their TTL so it can't grow without limit.
            if len(self._keyed) > 16:
                self._keyed = {k: v for k, v in self._keyed.items()
                               if now - v[1] < self.ttl}
            return
        self._data = data
        self._time = now


# TTL 300 > the refresher's 120s period: '/' serves warm cache always; the TTL
# only matters as a staleness ceiling if the refresher task dies.
_dashboard_cache = Cache(ttl=300)
_status_cache = Cache(ttl=4)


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


def list_panes():
    """List all tmux panes with metadata."""
    try:
        fmt = "\t".join([
            "#{session_name}", "#{window_index}", "#{pane_index}",
            "#{pane_title}", "#{pane_current_command}",
            "#{pane_width}", "#{pane_height}", "#{session_attached}",
            "#{pane_id}", "#{pane_pid}",
        ])
        out = subprocess.check_output(
            ["tmux", "list-panes", "-a", "-F", fmt],
            stderr=subprocess.DEVNULL, text=True, timeout=5,
        )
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
            })
        return panes
    except Exception as e:
        log.warning("Failed to list tmux panes: %s", e)
        return []


def capture_pane_tail(target, lines=5):
    """Capture last N lines of a tmux pane as plain text."""
    try:
        out = subprocess.check_output(
            ["tmux", "capture-pane", "-p", "-t", target, "-S", f"-{lines}"],
            stderr=subprocess.DEVNULL, text=True, timeout=3,
        )
        return out.rstrip()
    except Exception:
        return ""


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
    exactly that reason (2026-09-22). `target` is None, and that is the client's
    signal that the card has no terminal to open (lib/web/live.js).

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
        reach = f"claude attach {job}" if job else "background session"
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
            **(annotate(rec) if annotate else {}),
        })
    return out


def detect_session_state(pane, registry=None):
    """A session's state from Claude Code's own registry record.

    Returns 'working' | 'waiting' | 'idle':
      - non-claude pane (a bash shell, etc.)          -> idle
      - record status busy / shell                     -> working
      - record status idle / waiting (needs you)       -> waiting
      - claude pane with NO live record                -> waiting (at rest, so it
        never produces a working->waiting edge; `_registry_watch` alerts when
        the WHOLE fleet lacks records — one record-less pane is normal, e.g.
        `claude agents` or a -p run)
    """
    if pane.get("command") != "claude":
        return "idle"
    if registry is None:
        registry = read_session_registry()
    rec = registry_record(pane, registry)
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
    to UNKNOWN_STATUS_STATE by detect_session_state; this makes the drift LOUD:
    one clanker alert per REGISTRY_LOSS_REALERT_SECS naming the values. Returns
    the sorted unknown values (empty when the vocabulary is fully known)."""
    unknown = sorted({str(r.get("status")) for r in registry
                      if r.get("status") not in REGISTRY_STATUS_TO_STATE})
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


def _craft_notification(sid, tail, waiting_for=None, rec=None):
    """Build (title, priority, tags, body) for a stable at-rest session's ping,
    by rest-substate — a blocking dialog outranks a finished turn outranks a
    limit banner (nothing to do until reset). `waiting_for` is Claude's own
    reason when its registry record says status 'waiting' (a permission /
    question / elicitation dialog holds the session): authoritative, so it
    upgrades a plain-looking tail to a decision ping.

    With the session's registry record `rec` (2026-11-30, owner: "usage limits reached when they haven't"), the
    same rest_state as the dashboard decides from Claude's record and transcript, not from 15 screen lines:
    a dialog is "decision needed" with the dialog's own text (the AskUserQuestion question, or the tool waiting for
    permission); a last message that asks something is "asks you" with the whole question; a limit or API error
    only when the transcript records one; anything else is "finished — your turn" (muted by CLANKER_NTFY_MUTE)."""
    if rec is not None:
        state, rsub, rdetail = rest_state(tail, rec)
        if rsub == "decision":
            import turns
            ask = turns.pending_dialog(rec)
            return (f"{sid}: decision needed", "max", "warning",
                    ask or (f"waiting for: {rdetail}" if rdetail else "Claude is waiting on an approval/choice dialog"))
        if rsub == "question":
            return (f"{sid}: asks you", "default", "question", rdetail)
        if rsub == "limit":
            return (f"{sid}: usage limit hit", "default", "hourglass_flowing_sand",
                    rdetail or "Usage-limit banner showing")
        if rsub == "error":
            return (f"{sid}: erroring", "high", "rotating_light", rdetail or "Error banner showing")
        return (f"{sid} finished — your turn", "high", "robot",
                rdetail or _last_activity_line(tail) or "Claude Code is waiting for input")
    sub, detail = classify_rest_state(tail)
    if waiting_for and sub == "waiting":
        sub, detail = "decision", f"waiting for: {waiting_for}"
    if sub == "decision":
        return (f"{sid}: decision needed", "max", "warning",
                detail or "Claude is waiting on an approval/choice dialog")
    if sub == "limit":
        return (f"{sid}: usage limit hit", "default", "hourglass_flowing_sand",
                detail or "Usage-limit banner showing")
    if sub == "error":
        return (f"{sid}: erroring", "high", "rotating_light",
                detail or "Error banner showing")
    body = _last_activity_line(tail)
    return (f"{sid} finished — your turn", "high", "robot",
            body or "Claude Code is waiting for input")


# Track active PTY bridges so the reaper doesn't kill them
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
            if name.startswith("web-") and name not in _active_bridges:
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

class PtyBridge:
    """Bridge between a WebSocket and a tmux session via a grouped session + PTY."""

    def __init__(self, target_session, cols=120, rows=40):
        self.target = target_session
        self.web_session = f"web-{uuid.uuid4().hex[:8]}"
        self.cols = cols
        self.rows = rows
        self.master_fd = None
        self.proc = None

    def start(self):
        """Create a grouped tmux session and attach via PTY."""
        # Web client must not fight the desktop over window size. 'largest'
        # while the bridge lives, and the PREVIOUS value is restored on close —
        # the old code set it permanently, so one tiled-view visit left every
        # target session resized against its desktop clients (the operator's
        # 3-monitor mess, 2026-07-19).
        self._prev_window_size = None
        try:
            out = subprocess.run(
                ["tmux", "show-options", "-t", self.target, "window-size"],
                capture_output=True, text=True, timeout=3,
            ).stdout.strip()
            if out.startswith("window-size "):
                self._prev_window_size = out.split(None, 1)[1]
        except Exception:
            pass
        subprocess.run(
            ["tmux", "set-option", "-t", self.target, "window-size", "largest"],
            capture_output=True, timeout=3,
        )
        result = subprocess.run(
            ["tmux", "new-session", "-d", "-t", self.target,
             "-s", self.web_session, "-x", str(self.cols), "-y", str(self.rows)],
            capture_output=True, timeout=5,
        )
        if result.returncode != 0:
            raise RuntimeError(f"tmux new-session failed: {result.stderr.decode().strip()}")

        # Let tmux finish initializing the session
        time.sleep(0.15)

        # Verify session exists before attaching
        check = subprocess.run(
            ["tmux", "has-session", "-t", self.web_session],
            capture_output=True, timeout=3,
        )
        if check.returncode != 0:
            raise RuntimeError(f"Session {self.web_session} not found after creation")

        master_fd, slave_fd = pty.openpty()
        winsize = struct.pack("HHHH", self.rows, self.cols, 0, 0)
        fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, winsize)

        env = os.environ.copy()
        env["TERM"] = "xterm-256color"
        self.proc = subprocess.Popen(
            ["tmux", "attach-session", "-t", self.web_session],
            stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
            preexec_fn=os.setsid,
            env=env,
        )
        os.close(slave_fd)

        self.master_fd = master_fd
        flags = fcntl.fcntl(master_fd, fcntl.F_GETFL)
        fcntl.fcntl(master_fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        _active_bridges.add(self.web_session)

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

    def close(self):
        _active_bridges.discard(self.web_session)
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
        subprocess.run(
            ["tmux", "kill-session", "-t", self.web_session],
            capture_output=True, timeout=5,
        )
        # Restore the target's pre-bridge window-size (see start()). Restores
        # only when NO other bridge remains anywhere (conservative: a tiled
        # view holds many bridges; restoring under a live one would flip its
        # target mid-use — worst case here is a restore deferred to last-close).
        if getattr(self, "_prev_window_size", None) and not any(
            b for b in _active_bridges if b != self.web_session
        ):
            t = self.target
            if subprocess.run(["tmux", "has-session", "-t", f"={t}"], capture_output=True,
                              timeout=3).returncode != 0:
                t = _renamed_to(t)                   # renamed while the bridge lived
            subprocess.run(
                ["tmux", "set-option", "-t", f"={t}",
                 "window-size", self._prev_window_size],
                capture_output=True, timeout=3,
            )


class RemotePtyBridge(PtyBridge):
    """An Antigravity session on a remote host (lib/agy.py): `ssh -t … tmux -u
    attach-session -t =<name>` in a PTY. Nothing is created on this box's tmux and
    nothing is left on the host: the attach ends with the ssh process. A resize of
    the PTY reaches the remote tmux through ssh's window-change."""

    def __init__(self, target_session, host, user, cols=120, rows=40):
        super().__init__(target_session, cols, rows)
        self.host, self.user = host, user
        self.web_session = f"remote-{uuid.uuid4().hex[:8]}"   # never a local tmux session

    def start(self):
        import agy
        argv = agy.attach_argv(self.host, self.target, self.user)
        master_fd, slave_fd = pty.openpty()
        fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", self.rows, self.cols, 0, 0))
        env = os.environ.copy()
        env["TERM"] = "xterm-256color"
        self.proc = subprocess.Popen(argv, stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
                                     preexec_fn=os.setsid, env=env)
        os.close(slave_fd)
        self.master_fd = master_fd
        fcntl.fcntl(master_fd, fcntl.F_SETFL, fcntl.fcntl(master_fd, fcntl.F_GETFL) | os.O_NONBLOCK)
        _active_bridges.add(self.web_session)

    def read(self):
        data = super().read()
        if not data and self.proc and self.proc.poll() is not None:
            raise OSError(f"ssh ended (rc {self.proc.returncode})")
        return data

    def close(self):
        _active_bridges.discard(self.web_session)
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


# ─── Antigravity (agy) sessions on remote hosts (lib/agy.py) ───
# Read in an executor thread (ssh: ~20 ms on a kept connection, at most a few
# seconds for a host that is down, then remembered down for 30 s) while the local
# panes are read; a fault there never costs the local fleet its status.
AGY_WEB_STATE = {"decision": ("waiting", "decision"), "waiting": ("waiting", ""), "done": ("done", ""),
                 "working": ("working", ""), "starting": ("working", ""), "unknown": ("working", "")}


def agy_status():
    """(sessions, account_usage entries, unreachable) for /api/status."""
    import agy
    try:
        if not agy.hosts():
            return [], [], []
        reads = agy.read_all()
        rows, down = agy.rows(reads=reads)
        usage = agy.usage(reads, rows)
    except Exception as e:                       # a malformed hosts: entry, a parse fault
        log.warning("agy status failed: %s", e)
        return [], [], [{"host": "?", "error": f"{type(e).__name__}: {e}"}]
    by_host = {u["host"]: u for u in usage}     # agy has no accounts: one login per host
    keep = ("id", "status", "plan", "usable", "why", "warnings", "five_hour", "seven_day", "resets_at",
            "figure_at", "figure_source", "stale", "home", "sessions", "agent", "host", "email", "quota")
    out = []
    for r in rows:
        if not r.get("agy"):
            continue                             # agy exited: a shell on the host, not a session card
        state, sub = AGY_WEB_STATE.get(r["state"], ("working", ""))
        if r["state"] == "waiting" and (r.get("detail") or "").endswith("?"):
            sub = "question"
        u = by_host.get(r["host"]) or {}
        pct = lambda v: round(v * 100) if isinstance(v, (int, float)) else None
        out.append({
            "session": r["name"], "target": r["name"], "title": "", "command": "agy",
            "agent": "agy", "host": r["host"], "state": state, "substate": sub, "registered": True,
            "agents": 0, "detail": r.get("detail") or "",
            "preview": r.get("detail") or " · ".join(x for x in (r.get("model"), r["dir"]) if x),
            "model": r.get("model"),
            "ctx": round(r["ctx"]) if isinstance(r.get("ctx"), (int, float)) else None,
            "b5h": pct(u.get("five_hour")), "b7d": pct(u.get("seven_day")), "size": "",
            # single: no account chip, no move between accounts (the card's agy chip says it)
            "account": {"slot": "agy", "plan": u.get("plan"), "five_hour": u.get("five_hour"),
                        "seven_day": u.get("seven_day"), "single": True, "agent": "agy"},
            "lease": None, "managed": False, "project": r.get("project"),
            "since_s": r.get("since_s"), "stuck": r.get("stuck")})
    return out, [{k: u.get(k) for k in keep} for u in usage], down


def agy_session_target(name):
    """(host, user) of the agy session `name`, or None."""
    import agy
    try:
        return agy.session_names().get(name) if agy.hosts() else None
    except Exception as e:
        log.warning("agy lookup failed: %s", e)
        return None


# ══════════════════════════════════════════════════════════════════════════════
# Routes
# ══════════════════════════════════════════════════════════════════════════════

def _stamp_assets(html):
    """Version-stamp the /app/ asset URLs with the process BUILD_ID.

    The page itself is no-store, so every load carries current URLs; a build
    change forces every intermediary (browser heuristics, Cloudflare edge,
    bfcache-restored documents doing a late fetch) to refetch the assets.
    Without this, 'did the deploy land on the phone' was unanswerable
    (operator hit exactly that, 2026-07-19)."""
    for asset in ("app/app.css", "app/app.js", "app/livewatch.js",
                  "app/live.js", "app/reader.js"):
        html = html.replace(f"/{asset}", f"/{asset}?v={BUILD_ID}")
    return html


async def handle_index(request):
    """Serve the live dashboard from the warm cache (see dashboard_refresher).

    The build costs ~0.9s (registry git subprocesses + session-store scans);
    paying it inline on the first request after any idle >TTL stacked a full
    second on top of tunnel RTT — the refresher pays it off-request instead."""
    cached = _dashboard_cache.get()
    if cached:
        resp = web.Response(text=cached, content_type="text/html")
        resp.enable_compression()
        return resp

    # Cold start only (first request racing the refresher's first build).
    from dashboard import _build_html
    from dashboard_data import generate_dashboard_data
    data = await asyncio.to_thread(generate_dashboard_data)
    data_json = json.dumps(data, indent=None)
    base_html = _build_html(data_json)
    html = _stamp_assets(
        base_html.replace("</body>", _live_features_html() + "\n</body>"))
    _dashboard_cache.set(html)
    resp = web.Response(text=html, content_type="text/html")
    resp.enable_compression()
    return resp


def account_fields(rec, sl, ls):
    """The account slot, lease and clanker marker of one session, read from its
    process (CLAUDE_CONFIG_DIR, CLANKER_SESSION) and the registry dir that holds
    its record — never from a state file (docs/SESSION-ACCOUNTS.md 5.4)."""
    if not rec:
        return {"account": None, "lease": None, "managed": False}
    s = accounts.slot_of_pid(rec["pid"], sl)
    if s is None and rec.get("slot"):
        s = accounts.get(rec["slot"], sl)
    acct = None if s is None else {
        "slot": s["id"], "plan": s.get("plan"), "five_hour": s.get("five_hour"),
        "seven_day": s.get("seven_day"), "single": bool(s.get("single"))}
    l = accounts.lease_of_pid(rec["pid"], ls)
    lease = None if not l else {"id": l.get("id"), "kind": l.get("kind") or "job",
                                "holder": l.get("holder"), "warnings": len(l.get("warnings") or [])}
    managed = accounts.proc_env_value(rec["pid"], "CLANKER_SESSION") is not None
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
            "figure_at", "figure_source", "stale", "home")
    return [dict({k: s.get(k) for k in keep}, sessions=len(names.get(s["id"], ())))
            for s in sl if s["status"] not in ("empty", "?") and not s.get("single")]


def _slots_and_leases():
    sl, _err = accounts.slots_display()
    try:
        ls = accounts.leases()
    except accounts.AccountsError:
        ls = []
    return sl, ls


async def handle_status(request):
    """Return current tmux session status (cached 2s)."""
    cached = _status_cache.get()
    if cached:
        resp = web.json_response(cached)
        resp.enable_compression()
        return resp

    # the remote hosts are read in a thread while the local panes are read below
    agy_future = asyncio.get_running_loop().run_in_executor(None, agy_status)
    panes = list_panes()
    sl, ls = _slots_and_leases()
    registry = claude_registry.read_all(sl)
    sessions = []
    matched_pids = set()
    for p in panes:
        if p["command"] != "claude":
            continue
        rec = registry_record(p, registry)
        if rec is not None:
            matched_pids.add(rec.get("pid"))
        state = detect_session_state(p, registry)
        # 12 lines: enough to see a dialog/banner/agent-tree for substates,
        # not just the 3-line preview.
        preview = capture_pane_tail(p["target"], lines=12)
        substate = ""
        agents = 0
        detail = ""
        if state == "waiting":
            state, substate, detail = rest_state(preview, rec)
        elif state == "working":
            wsub, agents, _ = classify_working_state(preview)
            substate = "" if wsub == "working" else wsub
        # what it is doing: Claude's newest action line (● Bash(…), ● Update(…)), never the
        # chrome under the prompt box (the 2026-11-30 walk: every working card read
        # "⏵⏵ bypass permissions on (shift+tab to cycle)")
        preview_line = _last_activity_line(_SGR_RE.sub("", preview))[:120]
        # Statusline chips (items 2+4): the pane bottom carries Claude Code's
        # statusline — "<model> | ctx:NN%/1M | <branch> | … | 5h:NN% ↻ | 7d:NN% …".
        # Parse it off the preview we already captured (no extra capture-pane).
        model = ctx = b5h = b7d = None
        # bottom-up: the statusline is the pane's last line — prefer it over any
        # coincidental "ctx:" text higher up in the captured conversation.
        for line in reversed(_SGR_RE.sub("", preview).split("\n")):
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
        changed = ((rec or {}).get("statusUpdatedAt") or 0) / 1000
        sessions.append({
            "session": p["session"],
            "target": p["target"],
            "title": p["title"],
            "command": p["command"],
            "state": state,
            "substate": substate,
            "detail": detail,                     # the question, the summary line or the error
            "since_s": round(max(0, time.time() - changed)) if changed else None,
            # False = claude pane with no live registry record: no REPL is
            # running there (startup/trust dialog, `claude agents`, a -p run).
            "registered": rec is not None,
            "agents": agents,
            "preview": detail or preview_line,
            "model": model,
            "ctx": ctx,
            "b5h": b5h,
            "b7d": b7d,
            "size": f"{p['width']}x{p['height']}",
            **account_fields(rec, sl, ls),
        })

    # The sessions no pane owns — `claude` background jobs. Without this the
    # list is only as complete as tmux is, and a bg job is nowhere in tmux.
    sessions.extend(paneless_sessions(registry, matched_pids,
                                      annotate=lambda r: account_fields(r, sl, ls)))

    try:
        agy_sessions, agy_usage, agy_down = await asyncio.wait_for(agy_future, timeout=20)
    except Exception as e:
        log.warning("agy status: %s", e)
        agy_sessions, agy_usage, agy_down = [], [], [{"host": "?", "error": str(e) or type(e).__name__}]
    usage_rows = account_usage(sl, sessions) + agy_usage
    sessions.extend(agy_sessions)
    result = {"sessions": sessions, "ntfy_configured": bool(NTFY_TOPIC),
              "accounts": accounts.enabled(), "account_usage": usage_rows,
              "unreachable": agy_down}
    _status_cache.set(result)
    resp = web.json_response(result)
    resp.enable_compression()
    return resp


async def handle_reader(request):
    """Reader mode (mobile flagship, 2026-07-19): the session transcript's tail
    as message units — see lib/reader.py + docs/MOBILE-READER.md. Incremental
    via ?offset=<byte>; resolution + parsing run off-loop (subprocess + file IO)."""
    name = request.match_info["session"]
    if name.startswith("web-") or not _SESSION_NAME_RE.match(name):
        return web.json_response({"error": "invalid session name"}, status=400)
    off_raw = request.query.get("offset", "")
    offset = int(off_raw) if off_raw.isdigit() else None
    before_raw = request.query.get("before", "")
    before = int(before_raw) if before_raw.isdigit() else None
    import reader as _reader
    path = await asyncio.to_thread(_reader.resolve_transcript, name)
    if not path:
        return web.json_response(
            {"units": [], "offset": 0, "reset": True, "error": "no-transcript"})
    if before is not None:
        out = await asyncio.to_thread(_reader.parse_window, path, before)
    else:
        out = await asyncio.to_thread(_reader.parse_tail, path, offset)
    out["session"] = name
    resp = web.json_response(out)
    resp.enable_compression()
    return resp


_panes_cache = Cache(ttl=4)

async def handle_panes(request):
    """Return per-Claude-pane state + captured content for the tiled monitor view.

    ?sessions=a,b,c (the tiles the client is actually showing) restricts the
    EXPENSIVE capture_pane_tail(40 lines) to those sessions — every claude pane is
    still returned with its cheap state, so the tile switcher's session list stays
    complete, but off-screen panes carry empty content instead of a 40-line grab.
    The cache is keyed by the (normalized) selection so distinct views don't clobber."""
    sel_raw = request.query.get("sessions", "")
    sel = {s for s in sel_raw.split(",") if s} if sel_raw else None
    cache_key = ",".join(sorted(sel)) if sel else ""
    cached = _panes_cache.get(cache_key)
    if cached:
        resp = web.json_response(cached)
        resp.enable_compression()
        return resp

    panes = list_panes()
    registry = read_session_registry()
    result = []
    for p in panes:
        if p["session"].startswith("web-") or p["command"] != "claude":
            continue
        state = detect_session_state(p, registry)
        # Only pay the 40-line capture for panes the client is actually showing.
        content = (capture_pane_tail(p["target"], lines=40)
                   if sel is None or p["session"] in sel else "")
        result.append({
            "session": p["session"],
            "target": p["target"],
            "state": state,
            "content": content,
            "width": p["width"],
            "height": p["height"],
        })

    _panes_cache.set(result, cache_key)
    resp = web.json_response(result)
    resp.enable_compression()
    return resp


def capture_pane_ansi(target, scrollback=False, scrollback_lines=400):
    """Capture pane content with ANSI escape codes.

    If scrollback=True, captures the last `scrollback_lines` of history (not the
    whole buffer) so opening a long-lived session paints fast and the first
    WebSocket frame stays small on mobile. Otherwise captures only the visible screen.
    """
    try:
        cmd = ["tmux", "capture-pane", "-e", "-p", "-t", target]
        if scrollback:
            cmd.extend(["-S", f"-{int(scrollback_lines)}"])
        out = subprocess.check_output(
            cmd, stderr=subprocess.DEVNULL, text=True, timeout=3,
        )
        return out
    except Exception:
        return ""


# Both WS endpoints reach a `claude --dangerously-skip-permissions` shell, so guard
# hard. These limits + allowlist + Origin check are the terminal-bridge hardening.
MAX_BRIDGES = 16         # concurrent PTY bridges (each = tmux session + PTY + child); enough for a tiled grid
MAX_VIEWS = 16           # concurrent capture-pane viewers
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
VIEW_EMPTY_RECHECK = 25
# Only these exact tmux key tokens may be sent on the non-literal "key" path. Anything
# else (especially a value starting with "-", e.g. "-X") would be argument-injected
# into `tmux send-keys` as a flag.
_ALLOWED_KEYS = frozenset({
    "Enter", "BSpace", "Tab", "Escape", "Space", "Up", "Down", "Left", "Right",
    "Home", "End", "PPage", "NPage", "IC", "DC",
    "C-c", "C-d", "C-z", "C-l", "C-a", "C-e", "C-u", "C-k", "C-w", "C-r", "C-p", "C-n",
})
# One send-keys burst may block this long before we call it lost. Deliberately
# short: the client is waiting on an ack, and a slow answer is worse than an
# honest failure it can retry.
VIEW_INPUT_TIMEOUT = 2
# Largest literal burst accepted on the "keys" path. A compose-bar message is
# bytes; anything past this is a malformed/hostile client, not a keystroke.
VIEW_MAX_KEYS = 64 * 1024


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


def _tmux_input(target, argv, heal_mode=True):
    """Deliver ONE input burst to a pane. Returns (ok, err) — never raises.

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
        r = subprocess.run(["tmux", "send-keys", "-t", target, *argv],
                           capture_output=True, text=True, timeout=VIEW_INPUT_TIMEOUT)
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


# New-session names: a leading alnum then alnum/_/- , <=32 chars. Rejects anything
# that could flag-inject into `tmux new-session` (no leading '-', no spaces/specials).
_SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")


async def handle_session_new(request):
    """Create a fresh detached tmux session from the WebUI (claude or bare shell).

    Claude sessions launch through newsession.spawn — the one launch path: the
    `account` the user picked (required whenever account slots exist; the dialog
    never preselects one), a user lease, and a launch verified against Claude's
    own registry. A Claude session runs in the `project` the user picked (every
    Claude session belongs to a project, lib/session_flow.py); its name defaults
    to the project's. `{"shell": true}` makes it a bare login shell at $HOME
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
            if project not in projs:
                return {"error": f"unknown project '{project}'"}
            cwd = projs[project]
            try:                    # the name ends in its agent: review → review-cc (2026-12-08)
                sname = session_flow.session_name(project, [name] if name else [])
            except ValueError as e:
                return {"error": str(e)}
        chk = subprocess.run(["tmux", "has-session", "-t", f"={sname}"],
                             capture_output=True, timeout=5)
        if chk.returncode == 0:
            return {"error": f"session '{sname}' already exists"}
        from newsession import spawn
        try:
            sess, msg = spawn(name=sname, cwd=cwd, shell=bare_shell, account=account)
        except Exception as e:
            log.exception("new session %s raised", sname)
            return {"error": f"internal error: {type(e).__name__}: {e}"}
        if not sess:
            return {"error": msg}
        session_flow.keep(sess, cwd)
        return {"ok": True, "session": sess, "shell": bare_shell, "message": msg}

    result = await asyncio.to_thread(_create)
    _status_cache.set(None)
    if result.get("error"):
        status = 409 if "exists" in result["error"] else 400
        return web.json_response(result, status=status)
    log.info("New %s session %s (project %s, account %s) created by %s",
             "shell" if bare_shell else "claude", result.get("session"), project or "-", account or "-",
             request.get("user", "?"))
    return web.json_response(result)


_AGY_WORD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


async def _session_new_agy(request, data):
    """POST /api/session/new {agent: "agy", project, name?, host?} — agy in a new tmux
    session on the Antigravity host that has the project (lib/agy.py start, as
    `clanker new agy <project> [name]`). agy has no accounts (owner 2026-11-29) and a
    plain shell on a remote host is not a session, so both are refused. The terminal
    then attaches over ssh (RemotePtyBridge)."""
    name = (data.get("name") or "").strip()
    project = (data.get("project") or "").strip()
    host = (data.get("host") or "").strip()
    if data.get("shell"):
        return web.json_response({"error": "a bare shell runs on this box: choose cc for it"}, status=400)
    if (data.get("account") or "").strip():
        return web.json_response({"error": "agy has no accounts (it runs on its host's own login)"}, status=400)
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
        cands = [r for r in reads if not r["error"] and project in agy.projects(r["host"], r)
                 and (not host or r["host"]["name"] == host)]
        if not cands:
            return {"error": f"project '{project}' is on no Antigravity host" + (f" ({'; '.join(down)})" if down else "")}
        if len(cands) > 1:
            return {"error": f"'{project}' is on several hosts ({', '.join(r['host']['name'] for r in cands)}): choose one"}
        if name:
            import session_flow             # the name ends in its agent: review → review-agy (2026-12-08)
            full, err = session_flow.with_agent(name, "agy")
            if err:
                return {"error": err}
            if full in set(agy.session_names(reads)) | agy.local_names():
                return {"error": f"session '{full}' already exists"}
        h = cands[0]["host"]
        try:
            sess, msg = agy.start(h["name"], project, [name] if name else [])
        except Exception as e:
            log.exception("new agy session %s raised", name or project)
            return {"error": f"internal error: {type(e).__name__}: {e}"}
        if not sess:
            return {"error": msg}
        return {"ok": True, "session": sess, "agent": "agy", "host": h["name"], "message": msg}

    result = await asyncio.to_thread(_create)
    _status_cache.set(None)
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
                "seven_day", "home", "single")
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
    ws = web.WebSocketResponse(heartbeat=30)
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


async def handle_view(request):
    """WebSocket handler for non-invasive terminal viewing via capture-pane + send-keys.

    No grouped sessions. No PTY bridge. Zero impact on original terminal sizing.
    Streams ANSI content every 200ms, accepts input as send-keys.
    """
    global _view_count
    if not _ws_origin_ok(request):
        return web.Response(status=403, text="Origin not allowed")

    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)

    session_name = request.match_info["session"]

    valid_sessions = {p["session"]: p["target"] for p in list_panes() if not p["session"].startswith("web-")}
    if session_name not in valid_sessions:
        session_name = _renamed_to(session_name, valid_sessions)
    if session_name not in valid_sessions:
        await ws.close(message=b"Invalid session")
        return ws
    if _view_count >= MAX_VIEWS:
        await ws.close(message=b"Too many active viewers")
        return ws

    target = valid_sessions[session_name]
    log.info("View opened: %s (capture-pane mode)", session_name)

    # Tell the client whether this pane is a full-screen TUI (on the alternate
    # screen — Claude, vim, btop…). Only those handle mouse-wheel scrolling, so the
    # client uses wheel events (smooth, line-granular) for them and plain native
    # scroll for a shell — a shell never receives stray mouse bytes.
    try:
        _alt = subprocess.run(["tmux", "display", "-p", "-t", target, "#{alternate_on}"],
                              capture_output=True, text=True, timeout=3)
        is_tui = _alt.stdout.strip() == "1"
    except (OSError, subprocess.SubprocessError):
        is_tui = False
    # `ack: True` advertises the verified-input protocol (below) so a client can
    # tell a server that confirms delivery from one that cannot. Old clients
    # ignore the field; a new client against an old server sees it absent and
    # falls back to fire-and-forget instead of red-flagging every send.
    try:
        await ws.send_str(json.dumps({"type": "meta", "tui": is_tui, "ack": True}))
    except Exception:
        pass

    # Counted only once the socket is genuinely in service, and released in the
    # finally below. Incrementing before the frames above could leak a slot on a
    # send failure, and MAX_VIEWS leaked slots lock every viewer out until restart.
    _view_count += 1

    last_content = ""

    async def capture_reader():
        # Live stream is the VISIBLE screen only (small + frequent). Adaptive cadence:
        # ~20 fps while the pane is actively changing (scrolling / generating) so
        # motion is smooth, backing off to ~5 fps once it's been still — light on
        # CPU + battery when idle.
        #
        # Failure discipline (2026-08-15): a capture failure is TRANSIENT — log it
        # and keep streaming. Only a send failure is fatal, and it ends the stream
        # LOUDLY (log + close the socket) so the client gets an onclose to act on.
        # The previous `except Exception: break` killed output permanently on any
        # error while the input loop stayed alive and nothing was ever logged.
        nonlocal last_content, target, session_name
        loop = asyncio.get_event_loop()
        idle = 0
        empties = 0
        gone_rounds = 0
        last_hb = time.monotonic()
        ended = None
        while not ws.closed:
            try:
                content = await loop.run_in_executor(None, capture_pane_ansi, target, False)
            except Exception as e:
                log.warning("View capture failed for %s: %s", session_name, e)
                content = ""
            if content:
                empties = 0
                gone_rounds = 0
            else:
                empties += 1
                if empties >= VIEW_EMPTY_RECHECK:
                    empties = 0
                    try:
                        panes = {p["session"]: p["target"]
                                 for p in await loop.run_in_executor(None, list_panes)}
                    except Exception:
                        panes = {}
                    if session_name not in panes and _renamed_to(session_name, panes) in panes:
                        # renamed in place (session_flow.rename_local): follow it
                        log.info("View session renamed: %s -> %s", session_name, _renamed_to(session_name, panes))
                        session_name = _renamed_to(session_name, panes)
                    if session_name in panes:
                        gone_rounds = 0
                        if panes[session_name] != target:
                            log.info("View target moved for %s: %s -> %s",
                                     session_name, target, panes[session_name])
                            target = panes[session_name]
                    else:
                        # Absent can mean "session ended" OR "tmux momentarily
                        # unavailable" (list_panes returns [] for both). Require
                        # two consecutive rounds before ending the stream, so a
                        # hiccup costs a blank frame instead of the connection.
                        gone_rounds += 1
                        if gone_rounds >= 2:
                            ended = "session gone"
                            break
            try:
                now = time.monotonic()
                if content != last_content:
                    last_content = content
                    await ws.send_str(json.dumps({"type": "content", "data": content}))
                    last_hb = now
                    idle = 0
                else:
                    idle += 1
                    if now - last_hb >= VIEW_HEARTBEAT_SECS:
                        await ws.send_str(json.dumps({"type": "hb"}))
                        last_hb = now
            except Exception as e:
                ended = f"send failed: {e}"
                break
            await asyncio.sleep(0.05 if idle < 10 else 0.2)
        # Never die silently: without a close frame the browser keeps showing a
        # frozen pane on a socket it believes is healthy.
        if ended and not ws.closed:
            log.info("View stream ended for %s (%s) — closing", session_name, ended)
            try:
                await ws.close()
            except Exception:
                pass

    read_task = asyncio.create_task(capture_reader())

    async def reply(frame):
        """Best-effort control frame back to the client. A dead socket ends the
        stream on its own (capture_reader); never let it break the input loop."""
        try:
            await ws.send_str(json.dumps(frame))
            return True
        except Exception:
            return False

    def _seq_of(data):
        """The client's optional delivery receipt id. Absent -> fire-and-forget
        (wheel/scroll telemetry, and any older client)."""
        seq = data.get("seq")
        return seq if isinstance(seq, int) else None

    async def deliver(argv, seq, label):
        """Run one send-keys off the event loop, then tell the client the TRUTH
        about it. Verification lives INSIDE the action, not in a watcher of it."""
        ok, err = await loop_run(_tmux_input, target, argv)
        if not ok:
            log.warning("View input FAILED for %s (%s): %s", session_name, label, err)
        elif err:
            log.info("View input for %s (%s): %s", session_name, label, err)
        if seq is not None:
            frame = {"type": "ack", "seq": seq, "ok": ok}
            if not ok:
                frame["err"] = err or "send-keys failed"
            await reply(frame)
        return ok

    try:
        async for msg in ws:
            if msg.type != web.WSMsgType.TEXT:
                continue
            # One malformed or unlucky frame must never take the socket down
            # with it: before 2026-09-10 a TimeoutExpired out of send-keys
            # escaped this loop and silently ended every later keystroke.
            # `seq` is hoisted so that even an UNEXPECTED failure answers the
            # client — a tracked frame that is never answered is the exact
            # silence this whole protocol exists to abolish.
            seq = None
            try:
                data = json.loads(msg.data)
                if not isinstance(data, dict):
                    continue
                kind = data.get("type")
                seq = _seq_of(data)
                if kind == "keys":
                    # Literal text. -l makes it literal; -- ends option parsing so
                    # text starting with '-' can never be read as a flag.
                    keys = data.get("data", "")
                    if not isinstance(keys, str) or not keys:
                        if seq is not None:
                            await reply({"type": "ack", "seq": seq, "ok": False,
                                         "err": "empty or non-string keys"})
                    elif len(keys) > VIEW_MAX_KEYS:
                        log.warning("View input rejected for %s: %d bytes over cap",
                                    session_name, len(keys))
                        if seq is not None:
                            await reply({"type": "ack", "seq": seq, "ok": False,
                                         "err": "burst too large"})
                    else:
                        await deliver(["-l", "--", keys], seq, "keys")
                elif kind == "key":
                    # Named key — MUST be on the allowlist (else it's flag injection).
                    key = data.get("data", "")
                    if key in _ALLOWED_KEYS:
                        await deliver(["--", key], seq, f"key:{key}")
                    else:
                        log.warning("View input rejected for %s: key %r not allowed",
                                    session_name, key)
                        if seq is not None:
                            await reply({"type": "ack", "seq": seq, "ok": False,
                                         "err": "key not allowed"})
                elif kind == "ping":
                    # Client keepalive — answer it, so the browser can prove
                    # the round trip even while the pane is idle. Echoing seq
                    # turns the keepalive into an UPLINK proof: silence here
                    # means our frames are not arriving, which a downstream-only
                    # liveness check can never see.
                    pong = {"type": "pong"}
                    if seq is not None:
                        pong["seq"] = seq
                    await reply(pong)
            except Exception as e:
                log.warning("View input frame dropped for %s: %s: %s",
                            session_name, type(e).__name__, e)
                if seq is not None:
                    await reply({"type": "ack", "seq": seq, "ok": False,
                                 "err": f"{type(e).__name__}: {e}"[:200]})
    except Exception as e:
        log.warning("View WebSocket error for %s: %s", session_name, e)
    finally:
        _view_count -= 1
        read_task.cancel()
        log.info("View closed: %s", session_name)

    return ws


async def handle_terminal(request):
    """WebSocket handler for terminal interaction via PTY bridge."""
    if not _ws_origin_ok(request):       # fail-closed CSWSH guard (see _ws_origin_ok)
        return web.Response(status=403, text="Origin not allowed")

    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)

    session_name = request.match_info["session"]

    # Validate session exists and isn't a web-* session; an Antigravity session on a
    # remote host (lib/agy.py) is attached over ssh instead
    valid_sessions = {p["session"] for p in list_panes()}
    remote_target = None
    if session_name not in valid_sessions and not session_name.startswith("web-"):
        session_name = _renamed_to(session_name)      # renamed in place: the new name
    if session_name not in valid_sessions and _SESSION_NAME_RE.match(session_name) \
            and not session_name.startswith("web-"):
        remote_target = await asyncio.get_running_loop().run_in_executor(None, agy_session_target, session_name)
    if (session_name not in valid_sessions and not remote_target) or session_name.startswith("web-"):
        await ws.close(message=b"Invalid session")
        return ws

    if len(_active_bridges) >= MAX_BRIDGES:
        log.warning("Bridge cap reached (%d) — refusing %s", MAX_BRIDGES, session_name)
        await ws.close(message=b"Too many active terminals")
        return ws

    log.info("Terminal opened: %s%s", session_name, f" (on {remote_target[0]})" if remote_target else "")
    bridge = (RemotePtyBridge(session_name, remote_target[0], remote_target[1], cols=120, rows=40)
              if remote_target else PtyBridge(session_name, cols=120, rows=40))
    try:
        bridge.start()
    except Exception as e:
        log.error("PTY bridge failed: %s", e)
        bridge.close()                   # reap any partially-created tmux session / PTY
        await ws.close(message=str(e).encode())
        return ws

    async def pty_reader():
        # Same failure discipline as capture_reader (2026-08-15): end loudly with
        # a close frame instead of silently breaking, and heartbeat an idle shell
        # so the client can tell "quiet" from "dead".
        loop = asyncio.get_event_loop()
        last_hb = time.monotonic()
        ended = None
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
                        # TEXT frame = control. PTY payload is always BINARY, so
                        # the client can separate liveness from terminal bytes
                        # (lib/web/live.js connectPty drops text frames).
                        await ws.send_str(json.dumps({"type": "hb"}))
                        last_hb = now
                    await asyncio.sleep(0.02)
            except Exception as e:
                ended = f"send failed: {e}"
                break
        if ended and not ws.closed:
            log.info("Terminal stream ended for %s (%s) — closing", session_name, ended)
            try:
                await ws.close()
            except Exception:
                pass

    read_task = asyncio.create_task(pty_reader())

    try:
        async for msg in ws:
            if msg.type == web.WSMsgType.BINARY:
                bridge.write(msg.data)
            elif msg.type == web.WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                    if data.get("type") == "resize":
                        cols = max(1, min(1000, int(data["cols"])))
                        rows = max(1, min(1000, int(data["rows"])))
                        bridge.resize(cols, rows)
                    elif data.get("type") == "input":
                        bridge.write(data["data"].encode("utf-8"))
                    elif data.get("type") == "ping":
                        await ws.send_str(json.dumps({"type": "pong"}))
                except (json.JSONDecodeError, KeyError, ValueError, struct.error):
                    bridge.write(msg.data.encode("utf-8"))
    except Exception as e:
        log.warning("WebSocket error for %s: %s", session_name, e)
    finally:
        read_task.cancel()
        bridge.close()
        log.info("Terminal closed: %s", session_name)

    return ws


# ══════════════════════════════════════════════════════════════════════════════
# Background tasks
# ══════════════════════════════════════════════════════════════════════════════

# A session must sit continuously 'waiting' at least this long before it earns a
# notification. This debounces the brief non-spinner frames a working session shows
# between tool calls / thinking steps (the source of the false-firing) — a real
# "waiting for you" persists; a momentary pause clears well under this window.
NOTIFY_STABLE_SECS = 12

# Optional throttle: minimum seconds between pings for the SAME session. Default
# OFF (0) — `monitor_sessions` already fires at most once per working→waiting
# episode, so a session is never pinged twice for one wait. Set this >0 only if
# you publish to a QUOTA'D backend (e.g. ntfy.sh's free tier, ~250/day per source
# IP): it bounds a chatty session's daily volume by collapsing rapid re-waits.
# A self-hosted server (and Android instant delivery) has no such cap, so leaving
# it at 0 maximizes how promptly you hear about every genuine wait.
NOTIFY_COOLDOWN_SECS = int(os.environ.get("CLANKER_NTFY_COOLDOWN", "0"))


async def _post_ntfy(http, title, priority, tags, body, now, muted_until):
    """POST one ntfy message. Returns (delivered, muted_until) — 'delivered'
    only on a 200 (evidence, never assumption); a 429 arms the 30-min mute."""
    # Opt-in mute (2026-11-18, operator: "I still keep getting spammed"): titles matching the CLANKER_NTFY_MUTE regex are
    # logged, not published. Empty/unset = every ping goes out, as before.
    mute = os.environ.get("CLANKER_NTFY_MUTE", "")
    if mute:
        import re
        if re.search(mute, title):
            log.info("Muted (CLANKER_NTFY_MUTE): %s", title)
            return False, muted_until
    headers = {"Title": title, "Priority": priority, "Tags": tags}
    from alerts import ntfy_token
    token = ntfy_token()                 # env, or CLANKER_NTFY_TOKEN_CMD (a secret store)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        async with http.post(
            f"{NTFY_SERVER}/{NTFY_TOPIC}", data=body, headers=headers, timeout=10,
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


# A settled session's last message can reach its transcript a moment after Claude's
# registry says idle: until NOTIFY_FLUSH_SECS into the wait, a turn that reads as not
# written yet (no reply, no turn, unreadable) holds the ping a loop (2026-11-30).
NOTIFY_FLUSH_SECS = 45


def _turn_unwritten(rec):
    try:
        import turns
        why, detail = turns.claude_rest(rec)
    except Exception:
        return False
    return why == "waiting" and detail in ("", "no turn yet", "your message has no reply yet")


def _session_ping(sid, tail, rec):
    """(title, priority, tags, body) of a settled session. With a record the record and
    the transcript decide (rest_state, as on the dashboard); if that fails for any
    reason, the screen alone decides: a ping is never lost to a classifier fault."""
    try:
        return _craft_notification(
            sid, tail, waiting_for=((rec or {}).get("waitingFor")
                                    if (rec or {}).get("status") == "waiting" else None), rec=rec)
    except Exception as e:
        log.warning("ping for %s: classifying from its record failed (%s) — from the screen", sid, e)
        return _craft_notification(sid, tail)


async def _gate_send(gate, http, members, now, muted_until, last_ping, ping=None):
    """Offer a due ping to the gate (lib/pings.py) and deliver it: a muted or duplicate
    one is dropped, a burst is held for one aggregate, a failure or a quota mute is
    retried. members = {sid: its ping}; `ping` is the aggregate when there are several.
    Returns muted_until."""
    single = len(members) == 1
    sid0, own = next(iter(members.items()))
    ping = ping or own
    if single and ping is own:
        verdict = gate.offer(sid0, ping, now)
        if verdict != "send":
            log.info("ping %s: %s (%s)", verdict, ping[0], sid0)
            return muted_until
    if now < muted_until:
        gate.undelivered(members, now, not_before=muted_until)
        return muted_until
    delivered, muted_until = await _post_ntfy(http, ping[0], ping[1], ping[2], ping[3], now, muted_until)
    if delivered:
        gate.delivered(members, now)
        for sid in members:
            last_ping[sid] = now
    elif not gate.undelivered(members, now, not_before=muted_until):
        log.warning("ping given up after %d tries: %s", gate.retries, ping[0])
    return muted_until


async def monitor_sessions(app):
    """Poll Claude sessions and ntfy on every state worth the operator's attention.

    State source (2026-09-07): Claude Code's own session registry
    (`read_session_registry`), not the pane title — see REGISTRY_STATUS_TO_STATE.

    Signals (exhaustive-states pass, 2026-07-19):
      - working→waiting settle, classified: decision (max prio, the question) /
        limit (the reset line) / error / finished (last ⏺ activity line)
      - subagent fan-out: first sight of agent activity per working episode
        (low prio, informational, says what fanned out)
      - vanished-mid-work: pane gone while last seen working (crash/kill)
    (The subagent limit-kill ping read ~/.claude/agent_resume_queue.jsonl. Its
    producer, the SubagentStop resume hook, was retired on 2026-09-24 and the
    queue had been empty since 2026-07-22, so the read is gone.)

    Three gates kill the false-firing:
      1. TRANSITION — only an observed working→waiting edge arms a notification.
         Sessions already waiting when the monitor starts are seeded as handled, so
         a dashboard restart never bursts a ping for every idle session.
      2. DEBOUNCE — the session must stay waiting NOTIFY_STABLE_SECS before the ping,
         so a brief non-spinner frame between tool calls never fires.
      3. ONCE-PER-EPISODE — one ping per wait; it re-arms only after it works again."""
    prev_state = {}        # session -> last observed state
    waiting_since = {}     # session -> ts it entered the current waiting episode
    notified = set()       # sessions already pinged for their current episode
    last_ping = {}         # session -> ts of last DELIVERED ping (cooldown)
    muted_until = 0.0      # quota backoff: no publish attempts before this ts
    agents_pinged = set()  # sessions already pinged for their current fan-out
    fanout_check = {}      # sid -> ts of last fan-out capture_pane_tail (S2: throttle to 1/30s)
    reg_watch = {"lost_since": None, "alerted_at": None}  # state-source loss watchdog
    vocab_watch = {"alerted_at": None}                    # unknown status values
    parked = set()         # claude panes showing the workspace-trust dialog (no REPL)
    parked_check = {}      # sid -> ts of last parked check (throttle: 1/30s per pane)
    parked_pending = {}    # sid -> ts first seen parked, awaiting the aggregate ping
    announced = False
    from pings import PingGate
    gate = PingGate()      # mute / duplicate / burst / retry for the at-rest pings (lib/pings.py)
    monitor_err_at = [0.0]

    async with ClientSession() as http:
        while True:
            await asyncio.sleep(5)
            try:
                panes = [p for p in list_panes() if p["command"] == "claude"]
                live = {p["session"] for p in panes}
                now = time.time()
                registry = read_session_registry()
                covered, total = _registry_watch(panes, registry, now, reg_watch)
                _vocab_watch(registry, now, vocab_watch)
                if not announced:
                    announced = True
                    log.info("session-state source: %d/%d claude panes have a live "
                             "Claude Code registry record (%s)",
                             covered, total, _sessions_dirs_label())

                # Drop bookkeeping for sessions that disappeared. A session that
                # vanishes while last observed WORKING likely crashed / was
                # OOM-killed / hit a hard limit — that used to become silence
                # (state naivety fix, 2026-07-19). One aggregate ping when
                # several vanish together (tmux server restart) instead of a burst.
                gone = [s for s in prev_state if s not in live]
                if gone:
                    # renamed in place (session_flow.rename_local): move its bookkeeping
                    # to the new name; it did not vanish
                    for old_name in [s for s in gone if _renamed_to(s, live) in live]:
                        _rekey(old_name, _renamed_to(old_name, live),
                               prev_state, waiting_since, last_ping, notified, fanout_check,
                               parked, parked_check, parked_pending, agents_pinged)
                        gate.forget(old_name)
                    gone = [s for s in prev_state if s not in live]
                crashed = [s for s in gone if prev_state.get(s) == "working"]
                for sid in gone:
                    prev_state.pop(sid, None)
                    waiting_since.pop(sid, None)
                    last_ping.pop(sid, None)
                    notified.discard(sid)
                    fanout_check.pop(sid, None)
                    parked.discard(sid)
                    parked_check.pop(sid, None)
                    parked_pending.pop(sid, None)
                if crashed and NTFY_TOPIC and now >= muted_until:
                    names = ", ".join(sorted(crashed)[:6])
                    title = (f"{crashed[0]} vanished mid-work" if len(crashed) == 1
                             else f"{len(crashed)} sessions vanished mid-work")
                    _, muted_until = await _post_ntfy(
                        http, title, "high", "skull",
                        f"tmux pane(s) disappeared while working: {names}",
                        now, muted_until)
                for sid in gone:
                    agents_pinged.discard(sid)
                    gate.forget(sid)

                for p in panes:
                    sid = p["session"]
                    state = detect_session_state(p, registry)
                    was = prev_state.get(sid)
                    prev_state[sid] = state
                    if was is None and state == "working":
                        # Already working when this monitor first saw it (a dashboard
                        # restart): its fan-out was announced before. 2026-10-29: each
                        # restart re-sent "maintainence: 1 agent(s) fanned out".
                        agents_pinged.add(sid)

                    # A claude pane with NO registry record has no REPL behind
                    # it. If it shows the workspace-trust dialog it is parked —
                    # nothing will ever happen there (2026-09-06: 37 of 63 fleet
                    # panes, for a day, unseen). Checked at most every 30 s per
                    # pane; panes already parked when the monitor starts are
                    # seeded silently, ones that park later earn ONE aggregate
                    # ping per PARKED_AGGREGATE_SECS window.
                    if registry_record(p, registry) is None:
                        if now - parked_check.get(sid, 0.0) >= 30:
                            parked_check[sid] = now
                            if is_trust_dialog(capture_pane_tail(p["target"], lines=20)):
                                if sid not in parked:
                                    parked.add(sid)
                                    if was is not None:
                                        parked_pending[sid] = now
                            else:
                                parked.discard(sid)
                    elif sid in parked:
                        parked.discard(sid)
                        parked_pending.pop(sid, None)

                    if state != "waiting":
                        # working/idle ends the episode: reset so the NEXT genuine
                        # wait can notify again.
                        waiting_since.pop(sid, None)
                        notified.discard(sid)
                        gate.settle(sid)
                        # Fan-out visibility: first sight of subagent activity in
                        # this working episode -> one informational ping saying
                        # what fanned out (exhaustive-states request, 2026-07-19).
                        # Throttle the fan-out capture to at most once per 30s per
                        # session (S2): a pane with no subagents never sets
                        # agents_pinged, so without this the capture would run every
                        # 5s loop for the whole working episode.
                        if (state == "working" and sid not in agents_pinged
                                and NTFY_TOPIC and now >= muted_until
                                and now - fanout_check.get(sid, 0.0) >= 30):
                            fanout_check[sid] = now
                            wtail = capture_pane_tail(p["target"], lines=12)
                            wsub, agents, detail = classify_working_state(wtail)
                            if wsub == "subagents":
                                agents_pinged.add(sid)
                                _, muted_until = await _post_ntfy(
                                    http, f"{sid}: {agents} agent(s) fanned out",
                                    "low", "gear",
                                    detail or "subagents working", now, muted_until)
                        continue

                    if sid not in waiting_since:
                        waiting_since[sid] = now
                        # First time we ever see this session and it's ALREADY
                        # waiting (monitor just started / session just appeared):
                        # suppress — we never witnessed it working, so this isn't a
                        # fresh "done" event worth a ping.
                        if was is None:
                            notified.add(sid)

                    if sid in notified or now - waiting_since[sid] < NOTIFY_STABLE_SECS:
                        continue
                    rec = registry_record(p, registry)
                    if (rec is not None and rec.get("status") == "idle"
                            and now - waiting_since[sid] < NOTIFY_FLUSH_SECS and _turn_unwritten(rec)):
                        continue          # its last message may not be on disk yet: look again next loop
                    notified.add(sid)
                    # a stable wait closes the working episode: next fan-out pings again
                    agents_pinged.discard(sid)

                    if not NTFY_TOPIC:
                        continue
                    # One ping per session per cooldown window — ntfy.sh's daily
                    # per-IP quota can't absorb a ping for every work→wait cycle.
                    if now - last_ping.get(sid, 0.0) < NOTIFY_COOLDOWN_SECS:
                        continue
                    # 15 lines so a permission dialog / limit banner / error
                    # banner above the prompt is visible to the classifier —
                    # the ping now says WHAT the session is waiting on.
                    tail = capture_pane_tail(p["target"], lines=15)
                    ping = _session_ping(sid, tail, rec)
                    muted_until = await _gate_send(gate, http, {sid: ping}, now, muted_until, last_ping)

                if NTFY_TOPIC:
                    for ping, members in gate.due(now):
                        muted_until = await _gate_send(gate, http, members, now, muted_until, last_ping,
                                                       ping=ping)
                if (parked_pending and NTFY_TOPIC and now >= muted_until
                        and now - min(parked_pending.values()) >= PARKED_AGGREGATE_SECS):
                    names = sorted(parked_pending)
                    parked_pending.clear()
                    title = (f"{names[0]} parked at Claude's trust dialog" if len(names) == 1
                             else f"{len(names)} sessions parked at Claude's trust dialog")
                    _, muted_until = await _post_ntfy(
                        http, title, "high", "lock",
                        "no Claude running there — answer Yes in the pane, or run: "
                        f"clanker tmux accept-trust  ({', '.join(names[:8])}"
                        f"{', …' if len(names) > 8 else ''})", now, muted_until)
            except Exception as e:
                # never silent (2026-11-30): at most one full traceback a minute
                if time.time() - monitor_err_at[0] >= 60:
                    monitor_err_at[0] = time.time()
                    log.warning("notifier loop failed (it runs again in 5 s): %s", e, exc_info=True)


async def session_reaper(app):
    """Periodically clean up orphaned web-* tmux sessions."""
    while True:
        await asyncio.sleep(120)
        try:
            cleanup_web_sessions()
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
    """Keep the dashboard HTML cache warm OFF-request.

    generate_dashboard_data costs ~0.9s (registry git subprocesses + session
    store scans). Built inline, the first request after any idle > cache TTL
    stacked that on top of tunnel RTT — the recurring 'dashboard takes forever'
    (2026-07-19). Refresh every 120s < the 300s TTL, so '/' always serves warm."""
    from dashboard import _build_html
    from dashboard_data import generate_dashboard_data
    first = True
    while True:
        try:
            t0 = time.time()
            data = await asyncio.to_thread(generate_dashboard_data)
            html = _stamp_assets(
                _build_html(json.dumps(data, indent=None)).replace(
                    "</body>", _live_features_html() + "\n</body>"))
            _dashboard_cache.set(html)
            (log.info if first else log.debug)(
                "dashboard cache warmed in %.2fs", time.time() - t0)
            first = False
        except Exception as e:
            log.warning("dashboard refresh failed: %s", e)
        await asyncio.sleep(120)


async def start_background(app):
    cleanup_web_sessions()
    app["monitor_task"] = asyncio.create_task(monitor_sessions(app))
    app["reaper_task"] = asyncio.create_task(session_reaper(app))
    app["orch_task"] = asyncio.create_task(orch_supervise(app))
    app["dashboard_task"] = asyncio.create_task(dashboard_refresher(app))
    app["sysmon_task"] = asyncio.create_task(sysmon_warmer(app))
    app["lease_task"] = asyncio.create_task(lease_reconciler(app))


async def stop_background(app):
    for key in ("monitor_task", "reaper_task", "orch_task", "dashboard_task",
                "sysmon_task", "lease_task"):
        task = app.get(key)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
    cleanup_web_sessions()


# ══════════════════════════════════════════════════════════════════════════════
# Live features HTML injection
# ══════════════════════════════════════════════════════════════════════════════

def _live_features_html():
    """Markup appended before </body> for the live features (terminal, sysmon,
    tiled view, orchestration). The CSS/JS now live in lib/web/app.css +
    lib/web/live.js (served at /app/); this returns only the vendor <script>
    tags, the static overlay markup, and the deferred /app/live.js include —
    which runs after app.js (defer preserves document order)."""
    return '''
<!-- ─── Live Features: xterm.js + terminal + notifications ─── -->
<link rel="stylesheet" href="/vendor/xterm.min.css">
<!-- A8: xterm.min.js + addon-webgl/fit/web-links are loaded lazily by live.js's
     ensureXterm() on the first terminal open (desktop terminal / tiled connect);
     the mobile reader/view paths never pull them. -->
<script defer src="/vendor/marked.min.js"></script>
<script defer src="/vendor/purify.min.js"></script>
<!-- livewatch first: live.js's paint latch + stall watchdog come from it (defer
     preserves document order, so it is defined before live.js runs). -->
<script defer src="/app/livewatch.js"></script>
<script defer src="/app/reader.js"></script>
<!-- Pretext available at https://esm.sh/@chenglou/pretext@0.0.4 — will be used when we move to Canvas renderer -->

<div class="notif-badge" id="notif-badge" onclick="openWaitingSession()"></div>
<button class="fab-btop" id="fab-btop" onclick="openSysmon()" title="System monitor — hypervisor"><span class="ic">▤</span>sys</button>

<!-- Native System Monitor overlay -->
<div class="sysmon-overlay" id="sysmon-overlay">
  <div class="sysmon-header">
    <h3>System Monitor</h3>
    <span class="sm-host" id="sm-host">—</span>
    <span class="sm-age" id="sm-age"></span>
    <span class="sysmon-close" onclick="closeSysmon()">&times;</span>
  </div>
  <div class="sysmon-body" id="sysmon-body">
    <div class="sm-card wide"><div class="no-data">Loading…</div></div>
  </div>
</div>

<div class="terminal-overlay" id="terminal-overlay">
  <div class="terminal-header">
    <h3 id="terminal-title"></h3>
    <div class="hdr-actions">
      <span class="terminal-account" id="terminal-account" title="account slot of this session"></span>
      <button class="terminal-hdr-btn" id="terminal-acct-btn" onclick="openAccountSwitch()" title="Move this session to another account" style="display:none">⇄</button>
      <span class="session-state" id="terminal-state"></span>
      <button class="terminal-hdr-btn" id="terminal-mode-btn" onclick="toggleMobileMode()" title="Reader ⇄ Terminal (mobile)">📖</button>
      <button class="terminal-hdr-btn" onclick="toggleComposeMode()" title="Compose bar (native autocorrect/glide typing; Enter sends the whole line)">⌨</button>
      <button class="terminal-hdr-btn" onclick="openSysmon()" title="System monitor">▤</button>
      <span class="terminal-close" onclick="closeTerminal()">&times;</span>
    </div>
  </div>
  <div class="terminal-body" id="terminal-body"></div>
  <div class="compose-bar" id="compose-bar">
    <textarea id="compose-input" rows="1" placeholder="Message — Enter sends, Shift+Enter = newline" enterkeyhint="send" autocomplete="on" autocapitalize="sentences" spellcheck="true"></textarea>
    <button class="compose-send" id="compose-send" title="Send">➤</button>
  </div>
  <!-- Delivery verdict for the last composed message. A send that did not reach
       the pane says so here instead of looking exactly like one that did. -->
  <div class="compose-note" id="compose-note"></div>
  <div class="mobile-input">
    <button class="signal" id="key-esc" title="Escape · hold: hide/show todos">esc</button>
    <button class="signal" onclick="sendNamed('Tab')" title="Tab">tab</button>
    <button class="signal" onclick="viewScroll('up')" title="Scroll transcript up">⇞</button>
    <button class="signal" onclick="viewScroll('down')" title="Scroll transcript down">⇟</button>
    <button class="signal" onclick="sendNamed('Up')" title="Up">&uarr;</button>
    <button class="signal" onclick="sendNamed('Down')" title="Down">&darr;</button>
    <button class="signal" onclick="sendNamed('Left')" title="Left">&larr;</button>
    <button class="signal" onclick="sendNamed('Right')" title="Right">&rarr;</button>
    <button class="signal" onclick="sendNamed('Enter')" title="Enter">&crarr;</button>
    <button class="signal" onclick="sendNamed('C-c')" title="Ctrl+C">^C</button>
  </div>
</div>

<!-- New-session modal -->
<div class="newsess-overlay" id="newsess-overlay">
  <div class="newsess-box">
    <h3>New Session</h3>
    <div id="newsess-agent-row">
      <label class="row" for="newsess-agent">Agent</label>
      <select id="newsess-agent" onchange="syncNewSessionAgent()">
        <option value="cc">cc — Claude Code on this box</option>
        <option value="agy">agy — Antigravity CLI on its host</option>
      </select>
    </div>
    <div id="newsess-project-row">
      <label class="row" for="newsess-project">Project</label>
      <select id="newsess-project"><option value="">— choose a project —</option></select>
    </div>
    <label class="row" for="newsess-name">Name (optional)</label>
    <input type="text" id="newsess-name" placeholder="the project's name" autocomplete="off" autocapitalize="off" spellcheck="false">
    <label class="chk" id="newsess-shell-row"><input type="checkbox" id="newsess-shell" onchange="syncNewSessionShell()"> Bare shell (no Claude)</label>
    <div id="newsess-account-row">
      <label class="row" for="newsess-account">Account</label>
      <select id="newsess-account"><option value="">— choose an account —</option></select>
      <div class="hint" id="newsess-account-note"></div>
    </div>
    <div class="hint" id="newsess-hint-cc">Launches <code>claude --dangerously-skip-permissions</code> with <code>CLAUDE_CODE_DISABLE_SANDBOX=1</code> on the account you choose, in the project's directory. Kept across reboots until <code>clanker close</code>.</div>
    <div class="hint" id="newsess-hint-agy" style="display:none">Launches <code>agy --dangerously-skip-permissions</code> (tool permission and artifact review: always proceed) on the project's host, in its directory there. No account: agy runs on the host's own login. Ends with <code>clanker close</code>.</div>
    <div class="newsess-actions">
      <button class="cancel" onclick="closeNewSession()">Cancel</button>
      <button class="go" id="newsess-go" onclick="createNewSession()">Create &amp; Open</button>
    </div>
  </div>
</div>

<!-- Account switch modal (lib/session_switch.py via /api/session/switch) -->
<div class="newsess-overlay" id="acct-overlay">
  <div class="newsess-box">
    <h3>Switch account</h3>
    <div class="hint" id="acct-current"></div>
    <div class="acct-list" id="acct-list"></div>
    <div class="acct-result" id="acct-result"></div>
    <div class="newsess-actions">
      <button class="cancel" onclick="closeAccountSwitch()">Close</button>
    </div>
  </div>
</div>

<!-- Tiled View Overlay -->

<div class="tile-picker" id="tile-picker">
  <div class="picker-panel">
    <h3>Select Sessions</h3>
    <div id="picker-list"></div>
    <div class="picker-actions">
      <button class="btn-secondary" onclick="document.getElementById('tile-picker').classList.remove('open')">Cancel</button>
      <button class="btn-primary" onclick="launchTiledView()">Open</button>
    </div>
  </div>
</div>

<div class="tiled-overlay" id="tiled-overlay">
  <div class="tiled-bar">
    <h3>Tiled</h3>
    <div class="layout-group">
      <button class="layout-btn" data-layout="grid" onclick="setLayout('grid')">Grid</button>
      <button class="layout-btn" data-layout="master" onclick="setLayout('master')">Master</button>
      <button class="layout-btn" data-layout="columns" onclick="setLayout('columns')">Cols</button>
      <button class="layout-btn" data-layout="rows" onclick="setLayout('rows')">Rows</button>
      <button class="layout-btn" data-layout="focus" onclick="setLayout('focus')">Focus</button>
    </div>
    <div class="tiled-bar-actions">
      <button onclick="connectAllTiles()">Connect All</button>
      <button onclick="disconnectAllTiles()">Disconnect All</button>
      <span class="close-btn" onclick="closeTiledView()">&times;</span>
    </div>
  </div>
  <div class="tiled-grid" id="tiled-grid"></div>
</div>

<div class="orch-overlay" id="orch-overlay">
  <div class="orch-bar">
    <h3>Orchestration</h3>
    <span onclick="closeOrch()" style="cursor:pointer;font-size:26px;color:var(--text-muted)">&times;</span>
  </div>
  <div class="orch-body">
    <div class="orch-section">
      <h4>Controls — off by default</h4>
      <div class="orch-toggles" id="orch-toggles"></div>
      <div class="orch-hint" id="orch-hint"></div>
    </div>
    <div class="orch-section">
      <h4>Spawn a session</h4>
      <div class="orch-form">
        <input type="text" id="orch-task" placeholder="Task for the agent…" style="flex:1 1 280px">
        <input type="text" id="orch-project" placeholder="project" style="flex:0 0 130px">
        <label style="font-size:11px;color:var(--text-secondary)"><input type="checkbox" id="orch-headless"> headless</label>
        <button onclick="orchSpawn()">Spawn</button>
      </div>
    </div>
    <div class="orch-section"><h4>Fleet</h4><div id="orch-fleet"></div></div>
    <div class="orch-section"><h4>Backlog</h4><div id="orch-backlog"></div></div>
  </div>
</div>

<script defer src="/app/live.js"></script>
'''


# ══════════════════════════════════════════════════════════════════════════════
# App setup
# ══════════════════════════════════════════════════════════════════════════════

def create_app():
    middlewares = [security_middleware, auth_middleware]

    app = web.Application(middlewares=middlewares)
    app.router.add_get("/", handle_index)
    app.router.add_get("/healthz", handle_healthz)   # unauthenticated (see auth_middleware)
    app.router.add_get("/api/status", handle_status)
    app.router.add_get("/api/panes", handle_panes)
    app.router.add_get("/api/reader/{session}", handle_reader)
    app.router.add_get("/api/orch", handle_orch_state)
    app.router.add_post("/api/orch/config", handle_orch_config)
    app.router.add_post("/api/orch/spawn", handle_orch_spawn)
    app.router.add_post("/api/orch/session/{id}/{action}", handle_orch_session_action)
    app.router.add_post("/api/session/new", handle_session_new)
    app.router.add_post("/api/session/switch", handle_session_switch)
    app.router.add_get("/api/accounts", handle_accounts)
    app.router.add_get("/api/projects", handle_projects)
    app.router.add_get("/api/sysmon", handle_sysmon)
    app.router.add_get("/ws/sysmon", handle_ws_sysmon)
    app.router.add_get("/ws/view/{session}", handle_view)
    app.router.add_get("/ws/terminal/{session}", handle_terminal)

    # Vendored JS/CSS (xterm, qrcode) served locally — no external CDN dependency,
    # so the page never blocks on a slow/unreachable jsdelivr. Public (auth-exempt).
    app.router.add_static("/vendor/", os.path.join(os.path.dirname(__file__), "vendor"))
    # The dashboard SPA's own CSS/JS (extracted from the Python HTML strings).
    # Behind auth like the page itself (not exempted below); the static handler's
    # Last-Modified/ETag pairs with the /app/ no-cache header so reloads 304 cheaply.
    app.router.add_static("/app/", os.path.join(os.path.dirname(__file__), "web"))

    app.router.add_get("/auth/login", handle_login)
    app.router.add_post("/auth/login", handle_login_submit)
    app.router.add_get("/auth/register", handle_register)
    app.router.add_post("/auth/register", handle_register_submit)
    app.router.add_get("/auth/setup", handle_setup)
    app.router.add_post("/auth/setup", handle_setup_submit)
    app.router.add_get("/auth/logout", handle_logout)

    # M2 (watchyourclankers merge): mount the read-only IDE-spectator at /wyc/.
    # Graceful no-op if wyc isn't installed (see lib/wyc_mount.py); clanker's
    # auth_middleware covers the sub-app, so /wyc/* needs the same login.
    from wyc_mount import mount_wyc
    mount_wyc(app)

    app.on_startup.append(start_background)
    app.on_cleanup.append(stop_background)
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
    if NTFY_TOPIC:
        print(f"  Ntfy:  {NTFY_SERVER}/{NTFY_TOPIC}")
    print(f"  {'─' * 50}\n")
    web.run_app(app, host=HOST, port=PORT, print=None)


if __name__ == "__main__":
    run_server()
