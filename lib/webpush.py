"""1-Tap PWA Web Push bridge to self-hosted / loopback ntfy (/v1/config & /v1/webpush).

Follows Law 5 (no hardcoded operator paths/hosts) and Law 9 (all server/topic/token values
are passed dynamically at request time, never captured at import time).
"""

import logging
from aiohttp import ClientSession, ClientTimeout, web

import webpage

log = logging.getLogger("clanker.webpush")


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


def validate_subscription(data):
    """Validate browser PushSubscription JSON {endpoint, keys: {auth, p256dh}}.
    Returns (endpoint, auth, p256dh, error_message)."""
    if not isinstance(data, dict):
        return None, None, None, "subscription payload must be a JSON object"
    endpoint = data.get("endpoint")
    endpoint = endpoint.strip() if isinstance(endpoint, str) else ""
    if not endpoint or not (endpoint.startswith("https://") or endpoint.startswith("http://")):
        return None, None, None, "valid push endpoint URL required"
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
