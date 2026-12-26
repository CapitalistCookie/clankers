"""Who is signed in to the dashboard: the cookie, and what ends it before its time.

The cookie is signed, so the server keeps no list of the sign-ins. It keeps only those that ended early, in
$CLANKER_DATA/.signed-out.json: after a sign-out a copy of the cookie is dead too, also after a restart.

  own device   the cookie is good for 7 days
  foreign      "this is not my device": 1 hour at most, and it ends after 10 minutes without a request or an open socket

A site of the proxy (vhost_proxy.py) has a cookie of its own, which names the sign-in that it came from: it ends with it.
"""
import asyncio
import base64
import contextlib
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import time
import typing
import weakref

log = logging.getLogger("clanker.signin")
OWN, FOREIGN, FOREIGN_IDLE = 7 * 86400, 3600, 600      # seconds

ended = {}                                  # id of a sign-in -> when its cookie would have ended
before = {}                                 # user -> µs: what is not newer than this is dead
_seen = {}                                  # id of a foreign sign-in -> its last request
_sockets = weakref.WeakKeyDictionary()      # task of an open WebSocket -> SignIn
_started = time.time()


class SignIn(typing.NamedTuple):
    user: str
    id: str
    since: int          # µs
    until: float        # s
    foreign: bool


def now_us():
    return int(time.time() * 1_000_000)


def fresh_us(user):
    """The time of a new sign-in: newer than the last "sign out all"."""
    return max(now_us(), before.get(user, 0) + 1)


def _sig(secret, payload):
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def make(secret, user, foreign=False, until=None):
    """The value of a cookie."""
    until = int(until or time.time() + (FOREIGN if foreign else OWN))
    payload = f"clk2:{'f' if foreign else 'o'}:{fresh_us(user)}:{until}:{secrets.token_hex(8)}:{user}"
    return base64.urlsafe_b64encode(f"{payload}:{_sig(secret, payload)}".encode()).decode()


def read(secret, cookie):
    """The SignIn of a cookie that is good now, or None."""
    try:
        payload, sig = base64.urlsafe_b64decode(cookie).decode().rsplit(":", 1)
        if not hmac.compare_digest(sig, _sig(secret, payload)):
            return None
        if payload.startswith("clk2:"):
            _, kind, since, until, _nonce, user = payload.split(":", 5)
            s = SignIn(user, sig[:32], int(since), int(until), kind == "f")
        else:                               # from before 2026-12-26: user:until
            user, until = payload.rsplit(":", 1)
            if user.startswith("setup:"):   # the same key signs the token of the authenticator setup
                return None
            s = SignIn(user, sig[:32], (int(until) - OWN) * 1_000_000, int(until), False)
    except Exception:
        return None
    return s if alive(s) else None


def alive(s):
    """False after its time, after a sign-out, and for a foreign device that was away too long."""
    now = time.time()
    if s.until < now or s.id in ended or s.since <= before.get(s.user, 0):
        return False
    if s.foreign:
        if now - _seen.get(s.id, max(s.since / 1e6, _started)) > FOREIGN_IDLE and not any(x.id == s.id for x in _sockets.values()):
            return False
        if s.id not in _seen:
            for i in [i for i, t in _seen.items() if t < now - FOREIGN]:
                del _seen[i]
        _seen[s.id] = now
    return True


@contextlib.contextmanager
def socket(s):
    """Around the handler of a WebSocket: the socket ends with its sign-in."""
    task = asyncio.current_task()
    _sockets[task] = s
    timer = asyncio.get_running_loop().call_later(max(0, s.until - time.time()), task.cancel)
    try:
        yield
    finally:
        timer.cancel()
        _sockets.pop(task, None)
        if s.foreign:
            _seen[s.id] = time.time()


def _close(which):
    for task, s in list(_sockets.items()):
        if which(s):
            task.cancel()


def end(s, path):
    """Sign out: this cookie, the cookies of the sites that came from it, and its open sockets."""
    ended[s.id] = s.until
    _save(path)
    _close(lambda x: x.id == s.id)


def end_others(s, path):
    """Sign out each sign-in of the user. The caller gives `s` a new cookie; its own sockets stay."""
    before[s.user] = max(now_us(), before.get(s.user, 0) + 1)
    _save(path)
    _close(lambda x: x.user == s.user and x.id != s.id)


def device(headers):
    """"Chrome on Android, CA 203.0.113.7": who signs in, from what the browser and Cloudflare say. Only known words of
    the browser's own text go through."""
    ua = headers.get("User-Agent", "")
    browser = next((name for mark, name in (("Edg", "Edge"), ("OPR/", "Opera"), ("SamsungBrowser", "Samsung Internet"), ("Firefox/", "Firefox"),
                                            ("FxiOS", "Firefox"), ("CriOS", "Chrome"), ("Chrome/", "Chrome"), ("Safari/", "Safari")) if mark in ua), "A program")
    system = next((name for mark, name in (("Android", "Android"), ("iPhone", "iPhone"), ("iPad", "iPad"), ("Windows", "Windows"), ("CrOS", "ChromeOS"),
                                           ("Macintosh", "Mac"), ("Linux", "Linux")) if mark in ua), "an unknown system")
    place = []
    if re.fullmatch(r"[A-Z0-9]{2}", headers.get("CF-IPCountry", "")):
        place.append(headers["CF-IPCountry"])
    try:
        place.append(str(ipaddress.ip_address(headers.get("CF-Connecting-IP", ""))))
    except ValueError:
        pass
    return f"{browser} on {system}" + (", " + " ".join(place) if place else "")


def _save(path):
    now = time.time()
    for i in [i for i, until in ended.items() if until < now]:
        del ended[i]
    for u in [u for u, t in before.items() if t / 1e6 < now - OWN]:
        del before[u]
    tmp = f"{path}.{os.getpid()}"
    with os.fdopen(os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600), "w") as f:
        json.dump({"ended": ended, "before": before}, f)
    os.replace(tmp, path)


def load(path):
    """At the start of the server."""
    ended.clear()
    before.clear()
    try:
        with open(path) as f:
            d = json.load(f)
        ended.update(d["ended"])
        before.update(d["before"])
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError) as e:
        log.error("%s: %s: %s: the sign-outs from before this start are not known", path, type(e).__name__, e)
