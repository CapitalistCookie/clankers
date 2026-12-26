"""1-Tap PWA Web Push & ntfy Setup/Diagnostics bridge to self-hosted / loopback ntfy.

Follows Law 5 (no hardcoded operator paths/hosts) and Law 9 (all server/topic/token values
are passed dynamically at request time, never captured at import time).
"""

import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import re
import sqlite3
import time
from urllib.parse import urlsplit
from aiohttp import ClientSession, ClientTimeout, web

import pingledger
import webpage

log = logging.getLogger("clanker.webpush")

_SUBSCRIBERS_METRIC_RX = re.compile(r"^ntfy_subscribers_total\s+([0-9]+(?:\.[0-9]+)?)\s*$", re.MULTILINE)
_WEBPUSH_EXPIRY_SECS = 60 * 86400


def _webpush_devices_path(data_dir=None):
    base = data_dir or os.environ.get("CLANKER_DATA") or "/data/clanker"
    return os.path.join(base, "webpush-devices.json")


def record_webpush_enrollment(endpoint, topics, data_dir=None, now=None):
    """Persist non-secret hashed browser Web Push topic coverage under $CLANKER_DATA."""
    ep = (endpoint or "").strip()
    if not ep:
        return
    ts = float(time.time() if now is None else now)
    digest = hashlib.sha256(ep.encode("utf-8")).hexdigest()[:16]
    path = _webpush_devices_path(data_dir)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        existing = {}
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    existing = raw
            except (OSError, ValueError):
                existing = {}
        cutoff = ts - _WEBPUSH_EXPIRY_SECS
        cleaned = {
            k: v for k, v in existing.items()
            if isinstance(v, dict) and float(v.get("at") or 0) >= cutoff
        }
        cleaned[digest] = {"topics": list(topics or []), "at": ts}
        tmp = f"{path}.tmp-{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cleaned, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        pass


def remove_webpush_enrollment(endpoint, data_dir=None):
    """Remove a hashed browser Web Push endpoint from $CLANKER_DATA/webpush-devices.json."""
    ep = (endpoint or "").strip()
    if not ep:
        return
    path = _webpush_devices_path(data_dir)
    if not path or not os.path.exists(path):
        return
    digest = hashlib.sha256(ep.encode("utf-8")).hexdigest()[:16]
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict) or digest not in raw:
            return
        raw.pop(digest, None)
        tmp = f"{path}.tmp-{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(raw, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except (OSError, ValueError):
        pass


def read_webpush_enrollment(topics, data_dir=None, now=None):
    """Read-only summary (total_devices, {topic: count}) without creating files."""
    topic_list = [t for t in (topics or []) if t]
    counts = {t: 0 for t in topic_list}
    path = _webpush_devices_path(data_dir)
    if not path or not os.path.exists(path):
        return 0, counts
    ts = float(time.time() if now is None else now)
    cutoff = ts - _WEBPUSH_EXPIRY_SECS
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return 0, counts
    if not isinstance(raw, dict):
        return 0, counts
    total = 0
    for rec in raw.values():
        if not isinstance(rec, dict) or float(rec.get("at") or 0) < cutoff:
            continue
        rec_topics = rec.get("topics")
        if not isinstance(rec_topics, list):
            continue
        total += 1
        for t in topic_list:
            if t in rec_topics:
                counts[t] += 1
    return total, counts


async def fetch_ntfy_subscribers(metrics_url=None, http=None, timeout=1.5):
    """Read live ntfy_subscribers_total from loopback Prometheus /metrics (None when unconfigured)."""
    url = (
        metrics_url
        if metrics_url is not None
        else os.environ.get("CLANKER_NTFY_METRICS_URL", "")
    ).strip()
    if not url:
        return None
    owns_http = http is None
    session = ClientSession() if owns_http else http
    try:
        async with session.get(url, timeout=ClientTimeout(total=timeout)) as resp:
            if resp.status != 200:
                return None
            text = await resp.text()
    except Exception:
        return None
    finally:
        if owns_http:
            await session.close()
    m = _SUBSCRIBERS_METRIC_RX.search(text)
    if not m:
        return None
    try:
        return int(float(m.group(1)))
    except ValueError:
        return None


def diagnose_subscribers(
    *,
    sessions_topic,
    ops_topic,
    ops_split,
    stream_subscribers,
    webpush_by_topic=None,
    kind=None,
):
    """Return an actionable warning string when live metrics show missing subscriber coverage."""
    if not sessions_topic or stream_subscribers is None:
        return None
    by_topic = webpush_by_topic or {}
    wp_sess = int(by_topic.get(sessions_topic, 0) or 0)
    wp_ops = int(by_topic.get(ops_topic, 0) or 0) if ops_topic else 0

    if stream_subscribers <= 0:
        if kind == "sessions" and wp_sess > 0:
            return None
        if kind == "ops" and wp_ops > 0:
            return None
        if kind is None and wp_sess > 0 and (not ops_split or wp_ops > 0):
            return None
        target = (
            ops_topic if kind == "ops"
            else sessions_topic if kind == "sessions"
            else (f"{sessions_topic} & {ops_topic}" if ops_split else sessions_topic)
        )
        return (
            f"0 live ntfy subscribers connected for {target} — tap 'Open App' to subscribe on this "
            "server (check 'Use another server', not ntfy.sh) or enable Browser / PWA Push."
        )

    if ops_split and stream_subscribers < 2 and wp_ops == 0:
        if kind == "sessions":
            return None
        return (
            f"Only {stream_subscribers} of 2 topic streams connected — '{ops_topic}' has no active "
            "subscriber yet. Tap 'Open App' on Ops Topic (or check 'Use another server' in ntfy, "
            "not public ntfy.sh)."
        )
    return None


def configured_topics(get_topic):
    """Deduplicated list of active ntfy topics ([sessions_topic, ops_topic])."""
    out = []
    for kind in ("sessions", "ops"):
        t = (get_topic(kind) or "").strip()
        if t and t not in out:
            out.append(t)
    return out


async def handle_sw(request):
    """GET /sw.js — root-scoped Service Worker script."""
    return web.Response(
        text=webpage.read_web("sw.js"),
        content_type="application/javascript",
        charset="utf-8",
        headers={
            "Service-Worker-Allowed": "/",
            "Cache-Control": "no-cache",
        },
    )


async def fetch_ntfy_webpush_config(server, topics, token="", http=None, timeout=4.0):
    """Query {server}/v1/config and return {enabled, public_key, topics}."""
    topic_list = list(topics or [])
    if not server or not topic_list:
        return {"enabled": False, "public_key": "", "topics": topic_list}
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = f"{server.rstrip('/')}/v1/config"
    owns_http = http is None
    session = ClientSession() if owns_http else http
    try:
        async with session.get(url, headers=headers, timeout=ClientTimeout(total=timeout)) as resp:
            if resp.status != 200:
                log.warning("ntfy /v1/config returned HTTP %s", resp.status)
                return {"enabled": False, "public_key": "", "topics": topic_list}
            cfg = await resp.json(content_type=None)
    except Exception as e:
        log.warning("ntfy /v1/config query failed: %s", e)
        return {"enabled": False, "public_key": "", "topics": topic_list}
    finally:
        if owns_http:
            await session.close()

    if not isinstance(cfg, dict):
        return {"enabled": False, "public_key": "", "topics": topic_list}
    public_key = str(cfg.get("web_push_public_key") or cfg.get("public_key") or "").strip()
    enable_web_push = bool(cfg.get("enable_web_push")) if "enable_web_push" in cfg else bool(public_key)
    enabled = bool(enable_web_push and public_key and topic_list)
    return {
        "enabled": enabled,
        "public_key": public_key,
        "topics": topic_list,
    }


async def handle_config(request, *, server, get_topic, get_token, http=None):
    """GET /api/webpush/config — authenticated VAPID config endpoint."""
    topics = configured_topics(get_topic)
    if not topics:
        return web.json_response({"enabled": False, "public_key": "", "topics": []})
    token = await get_token() if get_token else ""
    payload = await fetch_ntfy_webpush_config(server, topics, token=token, http=http)
    return web.json_response(payload)


_FORBIDDEN_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".ts.net", ".lan", ".home.arpa")


def _is_public_https_endpoint(endpoint):
    """Validate that a Web Push endpoint uses https:// and targets a global public host (anti-SSRF)."""
    if not endpoint or not endpoint.startswith("https://"):
        return False
    try:
        parts = urlsplit(endpoint)
        host = (parts.hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return False
    if not host or host == "localhost" or host.endswith(_FORBIDDEN_HOST_SUFFIXES):
        return False
    try:
        ip = ipaddress.ip_address(host)
        return bool(ip.is_global)
    except ValueError:
        return "." in host


def validate_subscription(data):
    """Validate browser PushSubscription JSON {endpoint, keys: {auth, p256dh}}.
    Returns (endpoint, auth, p256dh, error_message)."""
    if not isinstance(data, dict):
        return None, None, None, "subscription payload must be a JSON object"
    endpoint = data.get("endpoint")
    endpoint = endpoint.strip() if isinstance(endpoint, str) else ""
    if not _is_public_https_endpoint(endpoint):
        return None, None, None, "valid public https:// push endpoint URL required"
    keys = data.get("keys") if isinstance(data.get("keys"), dict) else {}
    auth = keys.get("auth")
    p256dh = keys.get("p256dh")
    auth = auth.strip() if isinstance(auth, str) else ""
    p256dh = p256dh.strip() if isinstance(p256dh, str) else ""
    if not auth or not p256dh:
        return None, None, None, "keys.auth and keys.p256dh required"
    return endpoint, auth, p256dh, None


async def handle_subscribe(request, *, server, get_topic, get_token, http=None, timeout=8.0):
    """POST /api/webpush/subscribe — validate subscription and forward to ntfy /v1/webpush."""
    signin_obj = request.get("signin") if hasattr(request, "get") else None
    if getattr(signin_obj, "foreign", False):
        return web.json_response(
            {"ok": False, "error": "Web Push cannot be enabled on an untrusted device"},
            status=403,
        )
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid JSON body"}, status=400)

    endpoint, auth, p256dh, err = validate_subscription(data)
    if err:
        return web.json_response({"ok": False, "error": err}, status=400)

    topics = configured_topics(get_topic)
    if not topics or not server:
        return web.json_response({"ok": False, "error": "ntfy topic not configured"}, status=400)

    token = await get_token() if get_token else ""
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    upstream_body = {
        "endpoint": endpoint,
        "auth": auth,
        "p256dh": p256dh,
        "topics": topics,
    }
    url = f"{server.rstrip('/')}/v1/webpush"
    owns_http = http is None
    session = ClientSession() if owns_http else http
    try:
        async with session.post(
            url, json=upstream_body, headers=headers, timeout=ClientTimeout(total=timeout)
        ) as resp:
            if resp.status == 200:
                await asyncio.to_thread(record_webpush_enrollment, endpoint, topics)
                return web.json_response({"ok": True, "topics": topics})
            snippet = (await resp.text())[:200]
            log.warning("ntfy /v1/webpush rejected (%s): %s", resp.status, snippet)
            return web.json_response(
                {"ok": False, "error": f"ntfy /v1/webpush returned HTTP {resp.status}"},
                status=502,
            )
    except Exception as e:
        log.warning("ntfy /v1/webpush failed: %s", e)
        return web.json_response(
            {"ok": False, "error": f"ntfy unreachable: {type(e).__name__}"},
            status=502,
        )
    finally:
        if owns_http:
            await session.close()


async def handle_unsubscribe(request, *, server, get_token, http=None, timeout=6.0):
    """POST /api/webpush/unsubscribe — drop browser PushSubscription on sign-out / mute."""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid JSON body"}, status=400)
    endpoint = data.get("endpoint") if isinstance(data, dict) else ""
    endpoint = endpoint.strip() if isinstance(endpoint, str) else ""
    if not _is_public_https_endpoint(endpoint):
        return web.json_response({"ok": False, "error": "valid public https:// push endpoint URL required"}, status=400)
    await asyncio.to_thread(remove_webpush_enrollment, endpoint)
    if not server:
        return web.json_response({"ok": True})
    token = await get_token() if get_token else ""
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = f"{server.rstrip('/')}/v1/webpush"
    owns_http = http is None
    session = ClientSession() if owns_http else http
    try:
        async with session.delete(
            url, json={"endpoint": endpoint}, headers=headers, timeout=ClientTimeout(total=timeout)
        ) as resp:
            if resp.status in (200, 204, 404):
                return web.json_response({"ok": True})
            return web.json_response({"ok": False, "error": f"ntfy returned HTTP {resp.status}"}, status=502)
    except Exception:
        return web.json_response({"ok": True})
    finally:
        if owns_http:
            await session.close()


async def fetch_ntfy_health(server, token="", http=None, timeout=2.0):
    """Query {server}/v1/health with a short timeout and return bool."""
    if not server:
        return False
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = f"{server.rstrip('/')}/v1/health"
    owns_http = http is None
    session = ClientSession() if owns_http else http
    try:
        async with session.get(url, headers=headers, timeout=ClientTimeout(total=timeout)) as resp:
            if resp.status != 200:
                return False
            try:
                data = await resp.json(content_type=None)
            except Exception:
                return True
            if isinstance(data, dict) and "healthy" in data:
                return data.get("healthy") is True
            return True
    except Exception:
        return False
    finally:
        if owns_http:
            await session.close()


def read_ledger_summary(db_path=None):
    """Read-only pingledger summary {due_count, last_sent_at} without creating or mutating DB."""
    p = db_path or pingledger.path()
    if not p or not os.path.exists(p):
        return {"due_count": 0, "last_sent_at": None}
    try:
        db = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=2)
        try:
            due = db.execute("SELECT count(*) FROM turns WHERE status = 'due'").fetchone()[0]
            last = db.execute("SELECT max(sent_at) FROM turns WHERE sent_at IS NOT NULL").fetchone()[0]
            return {
                "due_count": int(due or 0),
                "last_sent_at": float(last) if last is not None else None,
            }
        finally:
            db.close()
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return {"due_count": 0, "last_sent_at": None}


async def handle_ntfy_setup(
    request, *, server, get_topic, get_token, base_url="", http=None, health_timeout=2.0
):
    """GET /api/ntfy/setup — authenticated live non-secret setup & diagnostic JSON."""
    server_internal = (server or "https://ntfy.sh").strip().rstrip("/")
    pub_env = (os.environ.get("CLANKER_NTFY_PUBLIC_URL") or "").strip().rstrip("/")
    server_public = pub_env or server_internal

    eff_base = (base_url or "").strip().rstrip("/")
    if not eff_base and getattr(request, "host", None):
        xfp = request.headers.get("X-Forwarded-Proto", "").lower()
        scheme = "https" if xfp == "https" else getattr(request, "scheme", "http")
        eff_base = f"{scheme}://{request.host}"

    sessions_topic = (get_topic("sessions") or "").strip()
    ops_topic = (get_topic("ops") or "").strip()
    configured = bool(sessions_topic)
    ops_split = bool(ops_topic and ops_topic != sessions_topic)

    token = (await get_token() if get_token else "") or ""
    token_configured = bool(token.strip())

    mute_cc = os.environ.get("CLANKER_NTFY_MUTE", "")
    mute_agy = os.environ.get("CLANKER_AGY_NTFY_MUTE", mute_cc)

    topics = configured_topics(get_topic)
    should_probe = bool(
        topics
        or (os.environ.get("CLANKER_NTFY_SERVER") or "").strip()
        or server_internal != "https://ntfy.sh"
    )

    if should_probe:
        owns_http = http is None
        session = ClientSession() if owns_http else http
        try:
            ntfy_healthy, wp_cfg, ledger_info, stream_subs, wp_enrolled = await asyncio.gather(
                fetch_ntfy_health(server_internal, token=token, http=session, timeout=health_timeout),
                fetch_ntfy_webpush_config(
                    server_internal, topics, token=token, http=session, timeout=health_timeout
                ),
                asyncio.to_thread(read_ledger_summary),
                fetch_ntfy_subscribers(http=session, timeout=min(health_timeout, 1.5)),
                asyncio.to_thread(read_webpush_enrollment, topics),
            )
        finally:
            if owns_http:
                await session.close()
    else:
        ntfy_healthy = False
        wp_cfg = {"enabled": False, "topics": []}
        ledger_info, wp_enrolled = await asyncio.gather(
            asyncio.to_thread(read_ledger_summary),
            asyncio.to_thread(read_webpush_enrollment, topics),
        )
        stream_subs = None

    wp_total, wp_by_topic = wp_enrolled
    sub_warning = diagnose_subscribers(
        sessions_topic=sessions_topic,
        ops_topic=ops_topic,
        ops_split=ops_split,
        stream_subscribers=stream_subs,
        webpush_by_topic=wp_by_topic,
        kind=None,
    )

    return web.json_response({
        "configured": configured,
        "server_internal": server_internal,
        "server_public": server_public,
        "base_url": eff_base,
        "sessions_topic": sessions_topic,
        "ops_topic": ops_topic,
        "ops_split": ops_split,
        "token_configured": token_configured,
        "mute_cc": mute_cc,
        "mute_agy": mute_agy,
        "ntfy_healthy": bool(ntfy_healthy),
        "webpush_enabled": bool(wp_cfg.get("enabled")),
        "webpush_topics": list(wp_cfg.get("topics") or []),
        "stream_subscribers": stream_subs,
        "webpush_subscribers": wp_total,
        "subscriber_warning": sub_warning,
        "ledger": ledger_info,
    })


async def handle_ntfy_test(
    request, *, get_topic, post_ntfy, click_url=None, is_muted=None, http=None
):
    """POST /api/ntfy/test — publish an immediate test ping to sessions or ops topic."""
    raw = (await request.text()).strip()
    if not raw:
        data = {}
    else:
        try:
            data = await request.json()
        except Exception:
            return web.json_response(
                {"ok": False, "topic": "", "kind": "sessions", "error": "invalid JSON body"},
                status=400,
            )
    if not isinstance(data, dict):
        return web.json_response(
            {"ok": False, "topic": "", "kind": "sessions", "error": "JSON object required"},
            status=400,
        )

    kind = data.get("kind")
    if kind is None or kind == "":
        kind = "sessions"
    if kind not in ("sessions", "ops"):
        return web.json_response(
            {
                "ok": False,
                "topic": "",
                "kind": str(kind),
                "error": "kind must be 'sessions' or 'ops'",
            },
            status=400,
        )

    topic = (get_topic(kind) or "").strip()
    if not topic:
        return web.json_response(
            {
                "ok": False,
                "topic": "",
                "kind": kind,
                "error": f"ntfy {kind} topic not configured",
            },
            status=400,
        )

    sessions_topic = (get_topic("sessions") or "").strip()
    ops_topic = (get_topic("ops") or "").strip()
    ops_split = bool(ops_topic and sessions_topic and ops_topic != sessions_topic)
    topics = configured_topics(get_topic)

    title = f"Clanker: test ping ({kind})"
    priority = "high" if kind == "ops" else "default"
    tags = "white_check_mark"
    body = "End-to-end ntfy test from Clanker Setup tab."

    owns_http = http is None
    session = ClientSession() if owns_http else http
    try:
        (delivered, _), stream_subs, wp_enrolled = await asyncio.gather(
            post_ntfy(
                session,
                title,
                priority,
                tags,
                body,
                time.time(),
                0.0,
                click=click_url,
                topic_kind=kind,
                wake=True,
            ),
            fetch_ntfy_subscribers(http=session, timeout=1.5),
            asyncio.to_thread(read_webpush_enrollment, topics),
        )
    finally:
        if owns_http:
            await session.close()

    if delivered:
        _, wp_by_topic = wp_enrolled
        warning = diagnose_subscribers(
            sessions_topic=sessions_topic,
            ops_topic=ops_topic,
            ops_split=ops_split,
            stream_subscribers=stream_subs,
            webpush_by_topic=wp_by_topic,
            kind=kind,
        )
        return web.json_response({
            "ok": True,
            "topic": topic,
            "kind": kind,
            "error": None,
            "warning": warning,
            "stream_subscribers": stream_subs,
        })

    err_msg = (
        "test ping muted by CLANKER_NTFY_MUTE"
        if (is_muted and is_muted(title))
        else "ntfy server rejected publish or is unreachable"
    )
    return web.json_response(
        {"ok": False, "topic": topic, "kind": kind, "error": err_msg},
        status=502,
    )
