"""Authenticated virtual-host reverse proxy and header shortcuts for Clanker.

Operator-specific hostnames and upstreams NEVER live in this module (repo law 5).
Configure via environment variables (typically a systemd drop-in under
/etc/systemd/system/clanker-dashboard.service.d/), read at call time (repo law 9):

  CLANKER_VHOST_PROXIES — JSON array of vhost proxy definitions:
    [
      {
        "slug": "app",
        "label": "My App",
        "icon": "◈",
        "title": "My App — description",
        "host": "app.example.test",
        "upstream": "https://upstream.internal",
        "resolve_ip": "127.0.0.1",          # optional static DNS override (preserves TLS SNI)
        "preserve_host": false,              # optional: forward public Host/Origin instead of upstream
        "extra_upstream_origins": [],        # optional additional upstream origins to rewrite in Location
        "extra_upstream_headers": {          # optional headers injected upstream (values may use "file:/path")
          "X-Proxy-Secret": "file:/run/secrets/upstream_secret"
        },
        "allowed_users": ["admin"],          # optional: only these Clanker users; absent = each user, [] = nobody
        "extra_upstream_headers_file": "",   # optional JSON file of {header: value_or_file_ref} read at call time
        "show_in_nav": true                  # optional (default true): render /go/<slug> in header
      }
    ]

  CLANKER_NAV_LINKS — optional JSON array of plain header links:
    [{"label": "Docs", "href": "https://docs.example.test/", "title": "...", "icon": "↗", "new_tab": true}]
    ("new_tab" is optional: defaults to true for http(s):// and /go/... links, false for other relative paths)

  CLANKER_VHOST_COOKIE_TTL — proxy cookie lifetime in seconds (default 86400 = 24h, range 60..604800).

Security model:
  - Fail-closed: unauthenticated requests to a configured vhost NEVER reach upstream.
  - Strict cookie isolation: primary `clanker_session` stays host-only on the Clanker host.
    Clicking `/go/<slug>` on Clanker mints a 30s single-use CSPRNG+HMAC ticket bound to
    `(slug, host, user)`, consumed atomically at `https://<vhost>/_clanker_sso?ticket=...`
    to issue a host-only, vhost-scoped `clanker_proxy_session` cookie signed with a
    domain-separated subkey. A proxy cookie from vhost A cannot auth to vhost B or Clanker.
  - `allowed_users` limits a vhost to named users: `/go/<slug>` mints no ticket for a different
    user, and each proxied request checks the list again (a change of the list applies at once).
  - A proxy cookie names the Clanker sign-in that it came from and ends with it (lib/signin.py).
    `revoke_user(user)` immediately invalidates all
    previously issued `clanker_proxy_session` cookies for that user.
"""

import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import socket
import time
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import aiohttp
from aiohttp import web

import signin

log = logging.getLogger("clanker.vhost")

ENV_KEY = "CLANKER_VHOST_PROXIES"
PROXY_COOKIE_NAME = "clanker_proxy_session"
SSO_TICKET_TTL = 30
_MAX_TICKETS = 256
_SECRET_FILE_CACHE_MAX = 128
_SUBKEY_CACHE_MAX = 256
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,127}$")
_STREAM_CHUNK_BYTES = 262144  # 256 KiB high-throughput streaming chunks

_CLANKER_COOKIES = frozenset({
    "clanker_session",
    "clanker_proxy_session",
    "clanker_setup",
})

_HOP_BY_HOP = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
})

# Strip any client-sent identity headers before forwarding upstream so a caller
# can never spoof identity headers on an upstream that trusts reverse-proxy auth.
_STRIP_IDENTITY_HEADERS = frozenset({
    "x-forwarded-email",
    "x-forwarded-user",
    "x-forwarded-name",
    "x-forwarded-role",
    "x-forwarded-groups",
    "x-admin-actor",
    "tailscale-user-login",
    "tailscale-user-name",
    "tailscale-user-profile-pic",
    "remote-user",
    "x-auth-user",
    "forwarded",
})

_NON_HTML_PREFIXES = (
    "/api/",
    "/gpu-control/api/",
    "/ws/",
    "/socket.io/",
)

# Server-side single-use SSO tickets (tid -> entry) and per-user revocation watermarks (us).
_SSO_TICKETS = {}
_USER_REVOKED_US = signin.before          # "sign out all other devices" ends these cookies too

# Hot-path caches (100% Law 9 live-reload safe):
# - VHost config cache keyed on (raw CLANKER_VHOST_PROXIES, CLANKER_BASE_URL)
# - File secret / headers JSON caches keyed per path on (mtime_ns, size, ino)
# - Bounded HMAC subkey cache keyed on (cookie_secret, label)
_VHOST_CACHE_KEY = None
_VHOST_CACHE_LIST = []
_VHOST_CACHE_BY_HOST = {}
_VHOST_CACHE_BY_SLUG = {}
_SECRET_FILE_CACHE = {}
_HEADERS_JSON_CACHE = {}
_SUBKEY_CACHE = {}


# ══════════════════════════════════════════════════════════════════════════════
# Config loading (always read at call time — repo law 9)
# ══════════════════════════════════════════════════════════════════════════════

def clanker_base_url():
    """Return configured CLANKER_BASE_URL (without trailing slash) or empty string."""
    return (os.environ.get("CLANKER_BASE_URL") or "").strip().rstrip("/")


def _primary_host():
    base = clanker_base_url()
    if not base:
        return ""
    return (urlsplit(base).hostname or "").strip().lower()


def _cookie_ttl():
    raw = (os.environ.get("CLANKER_VHOST_COOKIE_TTL") or "").strip()
    try:
        val = int(raw) if raw else 86400
    except ValueError:
        val = 86400
    return max(60, min(val, 604800))


def _normalize_origin(url):
    p = urlsplit((url or "").strip())
    if p.scheme not in ("http", "https") or not p.netloc:
        return ""
    return f"{p.scheme}://{p.netloc}"


def _has_ctrl_chars(val):
    return any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in val)


def _parse_extra_headers_map(raw_map, slug):
    """Validate an extra_upstream_headers dict ({name: literal_or_file_spec})."""
    if not isinstance(raw_map, dict):
        return {}
    parsed = {}
    for k, v in raw_map.items():
        name = str(k or "").strip()
        val = str(v or "").strip()
        if not name or not val:
            continue
        if not _HEADER_NAME_RE.match(name):
            log.warning("Ignoring vhost %r extra header with invalid name %r", slug, name)
            continue
        nl = name.lower()
        if nl in _HOP_BY_HOP or nl == "cookie":
            log.warning("Ignoring vhost %r disallowed extra header %r", slug, name)
            continue
        if _has_ctrl_chars(val):
            log.warning("Ignoring vhost %r extra header %r containing control chars", slug, name)
            continue
        parsed[name] = val
    return parsed


def _parse_allowed_users(item, slug):
    """None = each Clanker user. A list that is not correct allows nobody (fail-closed)."""
    if "allowed_users" not in item:
        return None
    raw = item["allowed_users"]
    if not isinstance(raw, list) or not all(isinstance(u, str) for u in raw):
        log.warning("vhost %r: allowed_users must be a list of names; nobody has access", slug)
        return frozenset()
    return frozenset(raw)


def user_allowed(cfg, user):
    allowed = cfg.get("allowed_users")
    return allowed is None or user in allowed


def _read_headers_json_file(headers_file, slug):
    """Read and cache extra_upstream_headers_file JSON keyed on (mtime_ns, size, ino)."""
    ck = (headers_file, slug)
    try:
        st = os.stat(headers_file)
    except OSError:
        _HEADERS_JSON_CACHE.pop(ck, None)
        raise
    sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    cached = _HEADERS_JSON_CACHE.get(ck)
    if cached is not None and cached[0] == sig:
        return cached[1]
    with open(headers_file, "r", encoding="utf-8") as fh:
        loaded = json.load(fh)
    parsed = _parse_extra_headers_map(loaded, slug)
    _HEADERS_JSON_CACHE.pop(ck, None)
    _HEADERS_JSON_CACHE[ck] = (sig, parsed)
    if len(_HEADERS_JSON_CACHE) > _SECRET_FILE_CACHE_MAX:
        _HEADERS_JSON_CACHE.pop(next(iter(_HEADERS_JSON_CACHE)), None)
    return parsed


def _read_secret_file(fpath):
    """Read and cache a file: secret keyed on (mtime_ns, size, ino).

    Invalid or empty values are NOT cached so subsequent rotations or repairs
    take effect immediately without waiting for coarse mtime ticks."""
    try:
        st = os.stat(fpath)
    except OSError:
        _SECRET_FILE_CACHE.pop(fpath, None)
        raise
    sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    cached = _SECRET_FILE_CACHE.get(fpath)
    if cached is not None and cached[0] == sig:
        return cached[1]
    with open(fpath, "r", encoding="utf-8") as fh:
        val = fh.read().strip()
    if not val or _has_ctrl_chars(val):
        _SECRET_FILE_CACHE.pop(fpath, None)
        return ""
    _SECRET_FILE_CACHE.pop(fpath, None)
    _SECRET_FILE_CACHE[fpath] = (sig, val)
    if len(_SECRET_FILE_CACHE) > _SECRET_FILE_CACHE_MAX:
        _SECRET_FILE_CACHE.pop(next(iter(_SECRET_FILE_CACHE)), None)
    return val


def _resolve_extra_upstream_headers(cfg):
    """Resolve configured extra upstream headers at call time (repo law 9).

    Returns (strip_lower_names, resolved_headers). Any configured header name is
    always included in strip_lower_names so client-spoofed copies are dropped
    even if a file: secret cannot be read (fail-closed).
    """
    specs = {}
    slug = cfg.get("slug", "")
    headers_file = (cfg.get("extra_upstream_headers_file") or "").strip()
    if headers_file:
        try:
            specs.update(_read_headers_json_file(headers_file, slug))
        except Exception as e:
            log.warning(
                "Failed to load extra_upstream_headers_file for vhost %r: %s",
                slug,
                type(e).__name__,
            )
    specs.update(cfg.get("extra_upstream_headers") or {})

    strip_lower = {name.lower() for name in specs}
    resolved = {}
    for name, spec in specs.items():
        if spec.startswith("file:"):
            fpath = spec[len("file:"):].strip()
            if not fpath:
                log.warning("Empty file: path for vhost %r header %r", slug, name)
                continue
            try:
                val = _read_secret_file(fpath)
            except Exception as e:
                log.warning(
                    "Failed to read file: secret for vhost %r header %r: %s",
                    slug,
                    name,
                    type(e).__name__,
                )
                continue
            if not val:
                log.warning(
                    "Invalid/empty file: secret for vhost %r header %r",
                    slug,
                    name,
                )
                continue
            resolved[name] = val
        else:
            resolved[name] = spec
    return strip_lower, resolved


def _parse_vhost_proxies(raw):
    """Parse raw CLANKER_VHOST_PROXIES JSON into normalized vhost config dicts."""
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except Exception as e:
        log.warning("Invalid CLANKER_VHOST_PROXIES JSON: %s", e)
        return []
    if not isinstance(items, list):
        log.warning("CLANKER_VHOST_PROXIES must be a JSON array")
        return []

    primary = _primary_host()
    seen_slugs = set()
    seen_hosts = set()
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        slug = str(item.get("slug") or "").strip().lower()
        host_raw = str(item.get("host") or "").strip().lower()
        host = host_raw.split(":", 1)[0]
        upstream_raw = str(item.get("upstream") or "").strip().rstrip("/")
        up = urlsplit(upstream_raw)

        if not _SLUG_RE.match(slug):
            log.warning("Ignoring vhost proxy with invalid slug %r", slug)
            continue
        if not host or "/" in host or " " in host:
            log.warning("Ignoring vhost proxy %r with invalid host %r", slug, host_raw)
            continue
        if primary and host == primary:
            log.warning("Ignoring vhost proxy %r: host %r collides with CLANKER_BASE_URL", slug, host)
            continue
        if up.scheme not in ("http", "https") or not up.netloc:
            log.warning("Ignoring vhost proxy %r with invalid upstream %r", slug, upstream_raw)
            continue
        if slug in seen_slugs or host in seen_hosts:
            log.warning("Ignoring duplicate vhost proxy slug=%r host=%r", slug, host)
            continue

        resolve_ip = str(item.get("resolve_ip") or "").strip()
        extra_origins = []
        for eo in (item.get("extra_upstream_origins") or []):
            norm = _normalize_origin(str(eo))
            if norm:
                extra_origins.append(norm)

        seen_slugs.add(slug)
        seen_hosts.add(host)
        out.append({
            "slug": slug,
            "label": str(item.get("label") or slug).strip(),
            "icon": str(item.get("icon") or "").strip(),
            "title": str(item.get("title") or item.get("label") or slug).strip(),
            "host": host,
            "upstream": f"{up.scheme}://{up.netloc}",
            "upstream_scheme": up.scheme,
            "upstream_netloc": up.netloc,
            "upstream_host": (up.hostname or "").lower(),
            "resolve_ip": resolve_ip,
            "preserve_host": bool(item.get("preserve_host", False)),
            "extra_upstream_origins": extra_origins,
            "extra_upstream_headers": _parse_extra_headers_map(item.get("extra_upstream_headers"), slug),
            "extra_upstream_headers_file": str(item.get("extra_upstream_headers_file") or "").strip(),
            "allowed_users": _parse_allowed_users(item, slug),
            "show_in_nav": bool(item.get("show_in_nav", True)),
        })
    return out


def _get_vhost_cache():
    """Return cached (list, by_host_dict, by_slug_dict) keyed on live env values."""
    global _VHOST_CACHE_KEY, _VHOST_CACHE_LIST, _VHOST_CACHE_BY_HOST, _VHOST_CACHE_BY_SLUG
    raw_env = os.environ.get(ENV_KEY, "")
    base_env = os.environ.get("CLANKER_BASE_URL", "")
    key = (raw_env, base_env)
    if key == _VHOST_CACHE_KEY:
        return _VHOST_CACHE_LIST, _VHOST_CACHE_BY_HOST, _VHOST_CACHE_BY_SLUG
    cfgs = _parse_vhost_proxies((raw_env or "").strip())
    by_host = {c["host"]: c for c in cfgs}
    by_slug = {c["slug"]: c for c in cfgs}
    _VHOST_CACHE_KEY = key
    _VHOST_CACHE_LIST = cfgs
    _VHOST_CACHE_BY_HOST = by_host
    _VHOST_CACHE_BY_SLUG = by_slug
    return cfgs, by_host, by_slug


def load_vhost_proxies():
    """Parse CLANKER_VHOST_PROXIES from env at call time (cached on live env key).
    Returns list of normalized dicts."""
    return list(_get_vhost_cache()[0])


def load_nav_links():
    """Parse optional CLANKER_NAV_LINKS plain shortcut entries at call time."""
    raw = (os.environ.get("CLANKER_NAV_LINKS") or "").strip()
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except Exception as e:
        log.warning("Invalid CLANKER_NAV_LINKS JSON: %s", e)
        return []
    if not isinstance(items, list):
        return []
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "").strip()
        href = str(item.get("href") or "").strip()
        if not label or not href:
            continue
        if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in href):
            log.warning("Ignoring unsafe nav link href %r", href)
            continue
        is_external = href.startswith("https://") or href.startswith("http://")
        is_rel = href.startswith("/") and not href.startswith("//") and "\\" not in href
        # Only allow safe http(s) URLs or single-leading-slash relative paths.
        if not (is_external or is_rel):
            log.warning("Ignoring unsafe nav link href %r", href)
            continue
        raw_new_tab = item.get("new_tab")
        if raw_new_tab is None:
            new_tab = is_external or href.startswith("/go/")
        else:
            new_tab = bool(raw_new_tab)
        out.append({
            "label": label,
            "href": href,
            "icon": str(item.get("icon") or "").strip(),
            "title": str(item.get("title") or label).strip(),
            "external": is_external,
            "new_tab": new_tab,
        })
    return out


def match_vhost(request_host):
    """Return the matching vhost config dict for request_host in O(1), or None."""
    host = (request_host or "").split(":", 1)[0].strip().lower()
    if not host:
        return None
    _, by_host, _ = _get_vhost_cache()
    return by_host.get(host)


def find_by_slug(slug):
    s = (slug or "").strip().lower()
    if not s:
        return None
    _, _, by_slug = _get_vhost_cache()
    return by_slug.get(s)


def nav_shortcuts_html():
    """Render HTML <a> elements for configured header shortcuts (HTML-escaped)."""
    parts = []
    for cfg in load_vhost_proxies():
        if not cfg.get("show_in_nav", True):
            continue
        text = f"{cfg['icon']} {cfg['label']}".strip() if cfg["icon"] else cfg["label"]
        parts.append(
            f'<a class="header-link" href="/go/{html.escape(cfg["slug"], quote=True)}" '
            f'target="_blank" rel="noopener noreferrer" '
            f'title="{html.escape(cfg["title"], quote=True)}">'
            f'{html.escape(text)}</a>'
        )
    for link in load_nav_links():
        text = f"{link['icon']} {link['label']}".strip() if link["icon"] else link["label"]
        attrs = ' target="_blank" rel="noopener noreferrer"' if link["new_tab"] else ""
        parts.append(
            f'<a class="header-link" href="{html.escape(link["href"], quote=True)}"{attrs} '
            f'title="{html.escape(link["title"], quote=True)}">'
            f'{html.escape(text)}</a>'
        )
    return "\n    ".join(parts)


# ══════════════════════════════════════════════════════════════════════════════
# Path validation (open-redirect defense)
# ══════════════════════════════════════════════════════════════════════════════

def safe_next_path(raw):
    """Validate a same-origin relative path (no scheme, no //, no CR/LF/backslash)."""
    if not isinstance(raw, str):
        return "/"
    s = raw.strip()
    if not s or len(s) > 2048:
        return "/"
    if not s.startswith("/") or s.startswith("//"):
        return "/"
    if "\\" in s or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in s):
        return "/"
    p = urlsplit(s)
    if p.scheme or p.netloc or p.path.startswith("//"):
        return "/"
    return s


def safe_clanker_next(raw):
    """Validate `next` on Clanker's /auth/login: only `/` or `/go/<valid_slug>[?next=...]`."""
    s = safe_next_path(raw)
    if s == "/":
        return "/"
    p = urlsplit(s)
    if not p.path.startswith("/go/"):
        return "/"
    slug = p.path[len("/go/"):]
    if not slug or "/" in slug or find_by_slug(slug) is None:
        return "/"
    if p.query:
        qs = parse_qs(p.query, keep_blank_values=False)
        nxt = safe_next_path((qs.get("next") or ["/"])[0])
        if nxt != "/":
            return f"/go/{slug}?{urlencode({'next': nxt})}"
    return f"/go/{slug}"


# ══════════════════════════════════════════════════════════════════════════════
# Crypto: domain-separated proxy cookie & single-use SSO tickets
# ══════════════════════════════════════════════════════════════════════════════

def _subkey(cookie_secret, label):
    key = (cookie_secret or "", label)
    cached = _SUBKEY_CACHE.get(key)
    if cached is not None:
        return cached
    val = hmac.new(
        key[0].encode("utf-8"),
        label.encode("ascii"),
        hashlib.sha256,
    ).digest()
    if len(_SUBKEY_CACHE) >= _SUBKEY_CACHE_MAX:
        _SUBKEY_CACHE.pop(next(iter(_SUBKEY_CACHE)), None)
    _SUBKEY_CACHE[key] = val
    return val


def _now_us():
    return int(time.time() * 1_000_000)


def revoke_user(user):
    """Immediately invalidate all proxy cookies & tickets issued so far for `user`."""
    if user:
        now = _now_us()
        prev = _USER_REVOKED_US.get(user, 0)
        _USER_REVOKED_US[user] = max(now, prev + 1)


def sign_proxy_cookie(cookie_secret, slug, host, user, ttl=None, by=None):
    """Issue an HMAC-signed, host+slug-bound proxy session cookie value. `by`: the signin.SignIn that it comes from."""
    ttl_s = _cookie_ttl() if ttl is None else int(ttl)
    now_us = _now_us()
    revoked = _USER_REVOKED_US.get(user, 0)
    iat_us = max(now_us, revoked + 1)
    exp = int(time.time()) + ttl_s
    payload = f"vhost:{slug}:{host.lower()}:{user}:{iat_us}:{exp}"
    if by:
        payload = f"vhost:{slug}:{host.lower()}:{user}:{iat_us}:{min(exp, int(by.until))}:{by.id}:{'f' if by.foreign else 'o'}"
    sig = hmac.new(_subkey(cookie_secret, "clanker-vhost-cookie-v1"),
                   payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{payload}:{sig}".encode("utf-8")).decode("ascii")


def verify_proxy_cookie(cookie_secret, cookie, slug, host):
    """The user of a vhost proxy cookie that is good for exactly this (slug, host) now, or None."""
    s = read_proxy_cookie(cookie_secret, cookie, slug, host)
    return s.user if s else None


def read_proxy_cookie(cookie_secret, cookie, slug, host):
    """The same as a signin.SignIn, with the id of the Clanker sign-in that it came from."""
    if not cookie or not cookie_secret:
        return None
    try:
        decoded = base64.urlsafe_b64decode(cookie.encode("ascii")).decode("utf-8")
        payload, sig = decoded.rsplit(":", 1)
        expected = hmac.new(_subkey(cookie_secret, "clanker-vhost-cookie-v1"),
                            payload.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        parts = payload.split(":")
        if len(parts) not in (6, 8) or parts[0] != "vhost":
            return None
        _, c_slug, c_host, user, iat_str, exp_str = parts[:6]
        by, kind = parts[6:] or ("", "o")
        if c_slug != slug or c_host != host.lower() or not user:
            return None
        s = signin.SignIn(user, by, int(iat_str), int(exp_str), kind == "f")
        return s if signin.alive(s) else None
    except Exception:
        return None


def _prune_tickets(now=None):
    t = time.time() if now is None else now
    expired = [k for k, v in _SSO_TICKETS.items() if v["exp"] < t]
    for k in expired:
        _SSO_TICKETS.pop(k, None)
    while len(_SSO_TICKETS) >= _MAX_TICKETS:
        oldest = next(iter(_SSO_TICKETS))
        _SSO_TICKETS.pop(oldest, None)


def mint_sso_ticket(cookie_secret, slug, host, user, next_path="/", ttl=SSO_TICKET_TTL, by=None):
    """Mint a short-lived single-use CSPRNG+HMAC ticket bound to (slug, host, user)."""
    _prune_tickets()
    tid = secrets.token_urlsafe(32)
    now_us = _now_us()
    revoked = _USER_REVOKED_US.get(user, 0)
    iat_us = max(now_us, revoked + 1)
    exp = int(time.time()) + int(ttl)
    body = f"sso:{tid}:{slug}:{host.lower()}:{user}:{iat_us}:{exp}"
    sig = hmac.new(_subkey(cookie_secret, "clanker-vhost-ticket-v1"),
                   body.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    _SSO_TICKETS[tid] = {
        "slug": slug,
        "host": host.lower(),
        "user": user,
        "next": safe_next_path(next_path),
        "iat_us": iat_us,
        "exp": exp,
        "sig": sig,
        "by": by,
    }
    return f"{tid}.{sig}"


def consume_sso_ticket(cookie_secret, raw_ticket, slug, host):
    """Atomically consume a single-use SSO ticket. Replay always fails."""
    if not raw_ticket or "." not in raw_ticket or not cookie_secret:
        return None
    tid, supplied_sig = raw_ticket.split(".", 1)
    # Atomic pop BEFORE validation: even a wrong-host or malformed attempt burns it.
    entry = _SSO_TICKETS.pop(tid, None)
    _prune_tickets()
    if entry is None:
        return None
    if entry["exp"] < time.time():
        return None
    if entry["slug"] != slug or entry["host"] != host.lower():
        return None
    if entry["iat_us"] <= _USER_REVOKED_US.get(entry["user"], 0) or (entry["by"] and not signin.alive(entry["by"])):
        return None
    body = (f"sso:{tid}:{entry['slug']}:{entry['host']}:"
            f"{entry['user']}:{entry['iat_us']}:{entry['exp']}")
    expected_sig = hmac.new(_subkey(cookie_secret, "clanker-vhost-ticket-v1"),
                            body.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(supplied_sig, expected_sig):
        return None
    if not hmac.compare_digest(supplied_sig, entry["sig"]):
        return None
    return entry


# ══════════════════════════════════════════════════════════════════════════════
# Static DNS resolver (preserves HTTPS TLS SNI + cert verification on private IPs)
# ══════════════════════════════════════════════════════════════════════════════

class _StaticHostResolver(aiohttp.abc.AbstractResolver):
    def __init__(self, overrides):
        self._overrides = {k.lower(): v for k, v in overrides.items() if k and v}
        self._default = aiohttp.DefaultResolver()

    async def resolve(self, host, port=0, family=socket.AF_INET):
        ip = self._overrides.get((host or "").lower())
        if ip:
            return [{
                "hostname": host,
                "host": ip,
                "port": port,
                "family": socket.AF_INET6 if ":" in ip else socket.AF_INET,
                "proto": 0,
                "flags": socket.AI_NUMERICHOST,
            }]
        return await self._default.resolve(host, port, family)

    async def close(self):
        await self._default.close()


_CLIENTS_KEY = web.AppKey("vhost_proxy_clients", dict)


def init_app(app):
    """Initialize proxy client storage before app startup and register cleanup."""
    app[_CLIENTS_KEY] = {}
    app.on_cleanup.append(close_clients)


def _tcp_nodelay_socket_factory(addr_info):
    """Create TCP sockets with TCP_NODELAY enabled to eliminate Nagle stalls."""
    family, sock_type, proto, _, _ = addr_info
    sock = socket.socket(family=family, type=sock_type, proto=proto)
    if sock_type == socket.SOCK_STREAM and family in (socket.AF_INET, socket.AF_INET6):
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
    return sock


def _get_client(app, cfg):
    """Return a shared per-app aiohttp.ClientSession (DummyCookieJar!) for `cfg`."""
    clients = app[_CLIENTS_KEY]
    key = (cfg["upstream_host"], cfg["resolve_ip"])
    sess = clients.get(key)
    if sess is not None and not sess.closed:
        return sess
    resolver = _StaticHostResolver({cfg["upstream_host"]: cfg["resolve_ip"]}) if cfg["resolve_ip"] else None
    connector = aiohttp.TCPConnector(
        resolver=resolver,
        limit=128,
        limit_per_host=64,
        keepalive_timeout=60,
        socket_factory=_tcp_nodelay_socket_factory,
    )
    sess = aiohttp.ClientSession(
        connector=connector,
        cookie_jar=aiohttp.DummyCookieJar(),
        auto_decompress=False,
        read_bufsize=_STREAM_CHUNK_BYTES,
    )
    clients[key] = sess
    return sess


async def close_clients(app):
    """Cleanup hook registered via init_app."""
    clients = app.get(_CLIENTS_KEY) or {}
    for sess in list(clients.values()):
        if not sess.closed:
            try:
                await sess.close()
            except Exception:
                pass
    clients.clear()


# ══════════════════════════════════════════════════════════════════════════════
# Header & cookie hygiene
# ══════════════════════════════════════════════════════════════════════════════

def _filter_request_cookies(cookie_hdr):
    """Strip Clanker's own auth cookies while preserving all upstream cookies verbatim."""
    if not cookie_hdr:
        return ""
    kept = []
    for part in cookie_hdr.split(";"):
        p = part.strip()
        if not p:
            continue
        name = p.split("=", 1)[0].strip().lower()
        if name in _CLANKER_COOKIES:
            continue
        kept.append(p)
    return "; ".join(kept)


def _rewrite_set_cookie(val, upstream_host):
    """Drop Domain=<upstream_host> from Set-Cookie so upstream cookies stay host-only on vhost."""
    if not val or not upstream_host:
        return val
    uh = upstream_host.lower().lstrip(".")
    parts = val.split(";")
    if len(parts) <= 1:
        return val
    kept = [parts[0]]
    for attr in parts[1:]:
        a = attr.strip()
        if a.lower().startswith("domain="):
            dom = a.split("=", 1)[1].strip().lower().lstrip(".")
            if dom == uh or (dom and uh.endswith("." + dom)):
                continue
        kept.append(attr)
    return ";".join(kept)


def _rewrite_location(loc, public_scheme, all_cfgs):
    """Rewrite upstream Location redirects onto the corresponding public WAN vhost origin."""
    if not loc:
        return loc
    p = urlsplit(loc)
    if p.scheme not in ("http", "https") or not p.netloc:
        return loc
    loc_origin = f"{p.scheme}://{p.netloc}".lower()
    for c in all_cfgs:
        origins = [c["upstream"].lower()] + [o.lower() for o in c.get("extra_upstream_origins", ())]
        if loc_origin in origins:
            return urlunsplit((public_scheme, c["host"], p.path, p.query, p.fragment))
    return loc


def _build_upstream_headers(request, cfg, public_scheme, strip_ws=False):
    public_host = request.host
    public_origin_https = f"https://{public_host}"
    public_origin_http = f"http://{public_host}"
    upstream_origin = cfg["upstream"]

    extra_strip_lower, extra_resolved = _resolve_extra_upstream_headers(cfg)

    out = {}
    for k, v in request.headers.items():
        kl = k.lower()
        if kl in _HOP_BY_HOP or kl in _STRIP_IDENTITY_HEADERS or kl in extra_strip_lower:
            continue
        if kl.startswith("x-forwarded-") and kl != "x-forwarded-for":
            continue                # set below; the address list is kept, for the logs of the upstream
        if strip_ws and kl.startswith("sec-websocket-"):
            continue
        if kl == "cookie":
            filtered = _filter_request_cookies(v)
            if filtered:
                out["Cookie"] = filtered
            continue
        if not cfg["preserve_host"] and kl in ("origin", "referer"):
            v_low = v.lower()
            if v_low == public_origin_https.lower() or v_low.startswith(public_origin_https.lower() + "/"):
                v = upstream_origin + v[len(public_origin_https):]
            elif v_low == public_origin_http.lower() or v_low.startswith(public_origin_http.lower() + "/"):
                v = upstream_origin + v[len(public_origin_http):]
        out[k] = v

    if cfg["preserve_host"]:
        out["Host"] = public_host
    else:
        out["Host"] = cfg["upstream_netloc"]

    out["X-Forwarded-Host"] = public_host
    out["X-Forwarded-Proto"] = public_scheme
    remote = request.remote or "127.0.0.1"
    prev_xff = out.get("X-Forwarded-For", "").strip()
    out["X-Forwarded-For"] = f"{prev_xff}, {remote}" if prev_xff else remote
    for hk, hv in extra_resolved.items():
        out[hk] = hv
    return out


def _apply_vhost_security_headers(resp, build_id, is_https, preserve_frame=False):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    if not preserve_frame:
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    if build_id:
        resp.headers["X-Clanker-Build"] = build_id
    if is_https:
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")


# ══════════════════════════════════════════════════════════════════════════════
# Reverse proxy (WebSocket + streaming HTTP/SSE)
# ══════════════════════════════════════════════════════════════════════════════

def _is_ws_request(request):
    return request.headers.get("Upgrade", "").lower() == "websocket"


async def _proxy_websocket(request, cfg, public_scheme, build_id):
    client = _get_client(request.app, cfg)
    protocols = [
        p.strip() for p in request.headers.get("Sec-WebSocket-Protocol", "").split(",")
        if p.strip()
    ]
    ws_base = (cfg["upstream"]
               .replace("http://", "ws://", 1)
               .replace("https://", "wss://", 1))
    ws_url = f"{ws_base}{request.raw_path}"
    fwd_h = _build_upstream_headers(request, cfg, public_scheme, strip_ws=True)

    ws_server = None
    try:
        async with client.ws_connect(
            ws_url,
            headers=fwd_h,
            protocols=protocols or (),
            heartbeat=25,
            autoping=True,
            max_msg_size=64 * 1024 * 1024,
            timeout=aiohttp.ClientWSTimeout(ws_close=10.0),
        ) as ws_up:
            sel_proto = [ws_up.protocol] if ws_up.protocol else (protocols or ())
            ws_server = web.WebSocketResponse(
                protocols=sel_proto,
                heartbeat=25,
                autoping=True,
                max_msg_size=64 * 1024 * 1024,
            )
            await ws_server.prepare(request)

            async def _c2u():
                async for msg in ws_server:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        await ws_up.send_str(msg.data)
                    elif msg.type == aiohttp.WSMsgType.BINARY:
                        await ws_up.send_bytes(msg.data)
                    elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                        await ws_up.close(code=ws_server.close_code or 1000)
                        break

            async def _u2c():
                async for msg in ws_up:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        await ws_server.send_str(msg.data)
                    elif msg.type == aiohttp.WSMsgType.BINARY:
                        await ws_server.send_bytes(msg.data)
                    elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                        await ws_server.close(code=ws_up.close_code or 1000)
                        break

            t1 = asyncio.create_task(_c2u())
            t2 = asyncio.create_task(_u2c())
            done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
            for p in pending:
                p.cancel()
            await asyncio.gather(*pending, *done, return_exceptions=True)
    except aiohttp.WSServerHandshakeError as e:
        log.warning("VHost WS handshake rejected (%s -> %s): %s", cfg["slug"], e.status, e.message)
        status = e.status if 400 <= (e.status or 0) < 600 else 502
        resp = web.json_response({"error": "Upstream WebSocket rejected", "status": status}, status=status)
        _apply_vhost_security_headers(resp, build_id, public_scheme == "https")
        return resp
    except (ConnectionResetError, BrokenPipeError, aiohttp.ClientConnectionResetError, asyncio.CancelledError):
        pass
    except Exception as e:
        log.warning("VHost WS error (%s): %s: %s", cfg["slug"], type(e).__name__, e)
        if ws_server is None:
            resp = web.json_response({"error": "Upstream WebSocket unavailable"}, status=502)
            _apply_vhost_security_headers(resp, build_id, public_scheme == "https")
            return resp
    finally:
        if ws_server is not None and not ws_server.closed:
            try:
                await ws_server.close()
            except Exception:
                pass

    if ws_server is None:
        return web.Response(status=502, text="Bad Gateway")
    return ws_server


async def _stream_request_body(request):
    async for chunk in request.content.iter_chunked(_STREAM_CHUNK_BYTES):
        if chunk:
            yield chunk


async def _proxy_http(request, cfg, public_scheme, build_id):
    client = _get_client(request.app, cfg)
    all_cfgs = None
    fwd_h = _build_upstream_headers(request, cfg, public_scheme, strip_ws=False)
    target_url = f"{cfg['upstream']}{request.raw_path}"

    body = None
    if request.can_read_body:
        clen = request.content_length
        if clen is not None and 0 < clen <= 1_048_576:
            body = await request.read()
            fwd_h["Content-Length"] = str(len(body))
        elif clen == 0:
            body = None
        else:
            # Stream large uploads (>1 MiB) or chunked bodies directly without hitting client_max_size.
            if clen is not None and clen > 0:
                fwd_h["Content-Length"] = str(clen)
            body = _stream_request_body(request)

    timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=3600)
    public_origin = f"{public_scheme}://{request.host}"
    upstream_origin = cfg["upstream"]

    resp = None
    try:
        async with client.request(
            request.method,
            target_url,
            headers=fwd_h,
            data=body,
            allow_redirects=False,
            auto_decompress=False,
            timeout=timeout,
        ) as up:
            ctype = up.headers.get("Content-Type", "")
            is_sse = "text/event-stream" in ctype.lower()

            resp = web.StreamResponse(status=up.status, reason=up.reason)
            up_content_length = None
            has_xfo = False

            for k_b, v_b in up.raw_headers:
                k = k_b.decode("latin1")
                v = v_b.decode("latin1")
                kl = k.lower()
                if kl == "content-length":
                    up_content_length = v
                    continue
                if kl in _HOP_BY_HOP:
                    continue
                if kl == "location":
                    if all_cfgs is None:
                        all_cfgs = load_vhost_proxies()
                    v = _rewrite_location(v, public_scheme, all_cfgs)
                elif kl == "access-control-allow-origin":
                    if v.strip().lower() == upstream_origin.lower():
                        v = public_origin
                elif kl == "set-cookie":
                    v = _rewrite_set_cookie(v, cfg["upstream_host"])
                elif kl == "x-frame-options":
                    has_xfo = True

                if kl == "content-type":
                    resp.headers[k] = v
                else:
                    resp.headers.add(k, v)

            if is_sse:
                resp.headers["X-Accel-Buffering"] = "no"
                resp.headers.setdefault("Cache-Control", "no-cache")
            elif up_content_length is not None and up.status not in (204, 304):
                try:
                    resp.content_length = int(up_content_length)
                except ValueError:
                    pass

            _apply_vhost_security_headers(
                resp, build_id, public_scheme == "https", preserve_frame=has_xfo
            )

            await resp.prepare(request)
            if request.method != "HEAD" and up.status not in (204, 304):
                stream_it = (
                    up.content.iter_any()
                    if is_sse
                    else up.content.iter_chunked(_STREAM_CHUNK_BYTES)
                )
                async for chunk in stream_it:
                    if chunk:
                        await resp.write(chunk)
            await resp.write_eof()
            return resp
    except (ConnectionResetError, BrokenPipeError, aiohttp.ClientConnectionResetError, asyncio.CancelledError):
        if resp is not None and resp.prepared:
            return resp
        return web.Response(status=499, text="Client closed request")
    except Exception as e:
        log.warning("VHost HTTP error (%s %s): %s: %s", cfg["slug"], request.path, type(e).__name__, e)
        if resp is not None and resp.prepared:
            return resp
        err = web.json_response({"error": "Upstream unavailable"}, status=502)
        _apply_vhost_security_headers(err, build_id, public_scheme == "https")
        return err


# ══════════════════════════════════════════════════════════════════════════════
# Clanker primary-host /go/{slug} handler & vhost middleware
# ══════════════════════════════════════════════════════════════════════════════

async def handle_go(request, cookie_secret, is_https_fn):
    """GET /go/{slug} on primary Clanker host (behind auth_middleware).
    Mints a 30s single-use ticket and redirects to the target vhost's /_clanker_sso."""
    user = request.get("user")
    if not user:
        raise web.HTTPUnauthorized(text="Not authenticated")
    slug = request.match_info.get("slug", "")
    cfg = find_by_slug(slug)
    if cfg is None:
        raise web.HTTPNotFound(text="Unknown shortcut")
    if not user_allowed(cfg, user):
        raise web.HTTPForbidden(text="Your Clanker account has no access to this page.")

    next_path = safe_next_path(request.query.get("next", "/"))
    by = request.get("signin")
    ticket = mint_sso_ticket(cookie_secret, cfg["slug"], cfg["host"], user, next_path=next_path, by=by)

    base = clanker_base_url()
    if is_https_fn(request) or base.startswith("https://"):
        scheme = "https"
    else:
        scheme = request.scheme or "http"
    target = f"{scheme}://{cfg['host']}/_clanker_sso?{urlencode({'ticket': ticket})}"
    resp = web.Response(status=302, headers={"Location": target})
    resp.headers["Cache-Control"] = "no-store, must-revalidate"
    resp.headers["Referrer-Policy"] = "no-referrer"
    opened = sites_of(request)
    if slug not in opened:
        resp.set_cookie(SITES_COOKIE, ".".join([*opened, slug]), httponly=True, samesite="Lax", secure=scheme == "https",
                        max_age=None if by and by.foreign else 90 * 86400)
    return resp


# ── "Sign out and erase": a site can only erase its own data, so the browser goes through each site that it opened ──
SITES_COOKIE = "clanker_sites"               # the slugs that this browser opened through /go/
ERASE = '"cache", "cookies", "storage"'      # Clear-Site-Data


def sites_of(request):
    return [s for s in request.cookies.get(SITES_COOKIE, "").split(".") if find_by_slug(s)]


def erase_token(cookie_secret, slugs):
    """Good for 2 minutes. Without it another page could erase what a visitor has."""
    body = f"{int(time.time()) + 120}.{'.'.join(slugs)}"
    return f"{body}.{_erase_sig(cookie_secret, body)}"


def _erase_sig(cookie_secret, body):
    return hmac.new(_subkey(cookie_secret, "clanker-erase-v1"), body.encode("utf-8"), hashlib.sha256).hexdigest()


def read_erase_token(cookie_secret, token):
    """The slugs of a good token, or None."""
    body, _, sig = (token or "").rpartition(".")
    if not hmac.compare_digest(sig.encode("utf-8"), _erase_sig(cookie_secret, body).encode("utf-8")):
        return None
    until, *slugs = body.split(".")
    return [s for s in slugs if s] if int(until) >= time.time() else None


def erase_next(token, slugs, after=None, is_https=True):
    """The URL that erases after the site `after`: the next site, or the last page on Clanker."""
    base = clanker_base_url()
    if after:
        slugs = slugs[slugs.index(after) + 1:] if after in slugs else []
    for slug in slugs:
        cfg = find_by_slug(slug)
        if cfg and base:
            return f"{'https' if is_https else 'http'}://{cfg['host']}/_clanker_erase?t={token}"
    return f"{base}/auth/erased?t={token}"


def _should_redirect_to_login(request):
    if _is_ws_request(request):
        return False
    if request.method not in ("GET", "HEAD"):
        return False
    path = request.path or "/"
    if any(path.startswith(p) for p in _NON_HTML_PREFIXES):
        return False
    accept = (request.headers.get("Accept") or "").lower()
    return path == "/" or "text/html" in accept


def make_vhost_middleware(get_cookie_secret, is_https_fn, build_id):
    """Outer middleware that isolates and authenticates configured reverse-proxy vhosts.

    Non-vhost requests pass straight through untouched to Clanker's normal middleware stack.
    """
    @web.middleware
    async def vhost_middleware(request, handler):
        cfg = match_vhost(request.host)
        if cfg is None:
            return await handler(request)

        secret = get_cookie_secret()
        base = clanker_base_url()
        is_https = bool(is_https_fn(request)) or base.startswith("https://")
        public_scheme = "https" if is_https else (request.scheme or "http")

        # 1. Single-use SSO ticket redemption on the vhost.
        if request.path == "/_clanker_sso":
            if request.method != "GET":
                resp = web.Response(status=405, text="Method Not Allowed")
                resp.headers["Cache-Control"] = "no-store"
                _apply_vhost_security_headers(resp, build_id, is_https)
                return resp
            ticket = (request.query.get("ticket") or "").strip()
            entry = consume_sso_ticket(secret, ticket, cfg["slug"], cfg["host"])
            if entry is None:
                resp = web.Response(
                    status=403,
                    text="Invalid, expired, or already-used SSO ticket.",
                    content_type="text/plain",
                )
                resp.headers["Cache-Control"] = "no-store, must-revalidate"
                _apply_vhost_security_headers(resp, build_id, is_https)
                return resp
            by = entry["by"]
            cookie_val = sign_proxy_cookie(secret, cfg["slug"], cfg["host"], entry["user"], by=by)
            resp = web.Response(status=302, headers={"Location": entry["next"]})
            # Strictly host-only cookie (NO Domain= attribute) scoped to this vhost.
            resp.set_cookie(
                PROXY_COOKIE_NAME,
                cookie_val,
                max_age=None if by and by.foreign else _cookie_ttl(),
                path="/",
                httponly=True,
                secure=is_https,
                samesite="Lax",
            )
            resp.headers["Cache-Control"] = "no-store, must-revalidate"
            _apply_vhost_security_headers(resp, build_id, is_https)
            return resp

        # 2. Local vhost logout helper.
        if request.path == "/_clanker_logout":
            dest = f"{base}/auth/logout" if base else "/"
            resp = web.Response(status=302, headers={"Location": dest})
            resp.del_cookie(PROXY_COOKIE_NAME, path="/")
            resp.headers["Cache-Control"] = "no-store, must-revalidate"
            _apply_vhost_security_headers(resp, build_id, is_https)
            return resp

        if request.path == "/_clanker_erase":
            token = request.query.get("t", "")
            slugs = read_erase_token(secret, token)
            resp = web.Response(status=302, headers={"Location": f"{base}/auth/login" if slugs is None else erase_next(token, slugs, cfg["slug"], is_https)})
            if slugs is not None:
                resp.headers["Clear-Site-Data"] = ERASE
                resp.del_cookie(PROXY_COOKIE_NAME, path="/")
            resp.headers["Cache-Control"] = "no-store, must-revalidate"
            _apply_vhost_security_headers(resp, build_id, is_https)
            return resp

        # 3. Fail-closed verification of host+slug-scoped proxy cookie.
        cookie = request.cookies.get(PROXY_COOKIE_NAME, "")
        who = read_proxy_cookie(secret, cookie, cfg["slug"], cfg["host"])
        user = who.user if who else None
        if not user:
            if _should_redirect_to_login(request) and base:
                nxt = safe_next_path(request.raw_path)
                go_url = f"{base}/go/{cfg['slug']}?{urlencode({'next': nxt})}"
                resp = web.Response(status=302, headers={"Location": go_url})
                resp.headers["Cache-Control"] = "no-store, must-revalidate"
                _apply_vhost_security_headers(resp, build_id, is_https)
                return resp
            resp = web.json_response({"error": "Authentication required"}, status=401)
            resp.headers["Cache-Control"] = "no-store, must-revalidate"
            _apply_vhost_security_headers(resp, build_id, is_https)
            return resp

        if not user_allowed(cfg, user):
            resp = web.json_response({"error": "This account has no access"}, status=403)
            resp.headers["Cache-Control"] = "no-store, must-revalidate"
            _apply_vhost_security_headers(resp, build_id, is_https)
            return resp

        # 4. Authenticated — proxy WS or streaming HTTP/SSE to upstream.
        if _is_ws_request(request):
            with signin.socket(who):
                return await _proxy_websocket(request, cfg, public_scheme, build_id)
        return await _proxy_http(request, cfg, public_scheme, build_id)

    return vhost_middleware
