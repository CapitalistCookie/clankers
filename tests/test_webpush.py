"""Tests for Notify v2 Server Transport, Dynamic Law-9 Ntfy Config, Sequence Auto-Clear,
Fast Wakeups, Standing Shell UI Truthfulness, and 1-Tap PWA Web Push (Track B)."""

import asyncio
import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer

# Law 1 & Law 9 import-time isolation dance, with automatic exit cleanup (Rule 15).
_OLD_DATA = os.environ.get("CLANKER_DATA")
_IMPORT_TMP = tempfile.mkdtemp(prefix="clk-webpush-test-")
atexit.register(shutil.rmtree, _IMPORT_TMP, ignore_errors=True)
os.environ["CLANKER_DATA"] = _IMPORT_TMP
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import serve  # noqa: E402
import webpush  # noqa: E402

if _OLD_DATA is None:
    os.environ.pop("CLANKER_DATA", None)
else:
    os.environ["CLANKER_DATA"] = _OLD_DATA


import base64

VAPID_PUB = base64.urlsafe_b64encode(b"\x04" + bytes(range(64))).decode().rstrip("=")


def _auth_cookies(tmp_path, monkeypatch, user="operator"):
    monkeypatch.setenv("CLANKER_DATA", str(tmp_path))
    return {"clanker_session": serve._sign_cookie(user)}


def _make_mock_ntfy():
    """Spin up an in-process mock ntfy HTTP server recording every request."""
    state = {
        "requests": [],
        "healthy": True,
        "health_status": 200,
        "enable_web_push": True,
        "public_key": VAPID_PUB,
        "webpush_status": 200,
        "publish_status": 200,
        "clear_status": 200,
        "subscribers_metric": None,
    }

    async def handle_health(request):
        state["requests"].append({
            "method": request.method,
            "path": request.path,
            "headers": dict(request.headers),
            "body": None,
        })
        return web.json_response({"healthy": state["healthy"]}, status=state["health_status"])

    async def handle_config(request):
        state["requests"].append({
            "method": request.method,
            "path": request.path,
            "headers": dict(request.headers),
            "body": None,
        })
        return web.json_response({
            "enable_web_push": state["enable_web_push"],
            "web_push_public_key": state["public_key"],
        })

    async def handle_webpush(request):
        raw = await request.json()
        state["requests"].append({
            "method": request.method,
            "path": request.path,
            "headers": dict(request.headers),
            "body": raw,
        })
        return web.json_response({"success": state["webpush_status"] == 200}, status=state["webpush_status"])

    async def handle_topic_ClearOrDelete(request):
        body = await request.text()
        state["requests"].append({
            "method": request.method,
            "path": request.path,
            "headers": dict(request.headers),
            "body": body,
        })
        return web.json_response({"ok": True}, status=state["clear_status"])

    async def handle_publish(request):
        body = await request.text()
        state["requests"].append({
            "method": request.method,
            "path": request.path,
            "headers": dict(request.headers),
            "body": body,
        })
        return web.json_response({"id": "msg-1"}, status=state["publish_status"])

    async def handle_metrics(request):
        state["requests"].append({
            "method": request.method,
            "path": request.path,
            "headers": dict(request.headers),
            "body": None,
        })
        if state["subscribers_metric"] is None:
            return web.Response(text="not found", status=404)
        body = (
            "# HELP ntfy_subscribers_total Number of connected subscribers\n"
            "# TYPE ntfy_subscribers_total gauge\n"
            f"ntfy_subscribers_total {state['subscribers_metric']}\n"
        )
        return web.Response(text=body, content_type="text/plain")

    app = web.Application()
    app.router.add_get("/v1/health", handle_health)
    app.router.add_get("/v1/config", handle_config)
    app.router.add_get("/metrics", handle_metrics)
    app.router.add_post("/v1/webpush", handle_webpush)
    app.router.add_delete("/v1/webpush", handle_webpush)
    app.router.add_put("/{topic}/{seq_id}/clear", handle_topic_ClearOrDelete)
    app.router.add_delete("/{topic}/{seq_id}", handle_topic_ClearOrDelete)
    app.router.add_post("/{topic}", handle_publish)
    return app, state


def test_sw_js_served_with_pwa_headers_and_unauthenticated_update_access(tmp_path, monkeypatch):
    monkeypatch.setenv("CLANKER_DATA", str(tmp_path))

    async def run():
        app = serve.create_app()
        # Avoid starting background tmux/ssh tasks in route unit test
        app.on_startup.clear()
        app.on_cleanup.clear()
        async with TestClient(TestServer(app)) as client:
            # Browsers check /sw.js updates in background without session cookies
            r = await client.get("/sw.js")
            assert r.status == 200
            assert "application/javascript" in r.headers.get("Content-Type", "")
            assert r.headers.get("Service-Worker-Allowed") == "/"
            assert r.headers.get("Cache-Control") == "no-cache"
            text = await r.text()
            assert "addEventListener('push'" in text
            assert "addEventListener('notificationclick'" in text
            assert "clanker-open-session" in text

            # API routes remain strictly behind auth_middleware
            r_cfg = await client.get("/api/webpush/config")
            assert r_cfg.status == 401
            r_sub = await client.post("/api/webpush/subscribe", json={})
            assert r_sub.status == 401

    asyncio.run(run())


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_sw_js_push_clear_delete_and_notificationclick_semantics():
    """Drive lib/web/sw.js inside Node VM to verify push display, silent/renotify priority
    mapping, sequence_id clear/delete closing, and in-place window client focusing."""
    sw_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "lib", "web", "sw.js"))
    script = r"""
const fs = require('fs');
const vm = require('vm');

const listeners = {};
const shown = [];
const openNotifs = [];
const openedWindows = [];
let windowClients = [];
let skipped = false, claimed = false;

const sandbox = {
  URL, Promise, Number, String, Object, Array, console,
  location: { origin: 'https://dash.example.test' },
  skipWaiting: () => { skipped = true; },
  clients: {
    claim: () => { claimed = true; return Promise.resolve(); },
    matchAll: () => Promise.resolve(windowClients),
    openWindow: (u) => { openedWindows.push(u); return Promise.resolve({ url: u }); },
  },
  registration: {
    showNotification: (title, opts) => {
      const n = { title, opts, tag: opts.tag, closed: false, close() { this.closed = true; } };
      shown.push(n);
      openNotifs.push(n);
      return Promise.resolve();
    },
    getNotifications: ({ tag }) => Promise.resolve(openNotifs.filter(n => !n.closed && n.tag === tag)),
  },
  addEventListener: (ev, fn) => { listeners[ev] = fn; },
};
sandbox.self = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(%s, 'utf8'), sandbox, { filename: 'sw.js' });

(async () => {
  const fire = async (name, ev) => {
    const waits = [];
    ev.waitUntil = (p) => waits.push(Promise.resolve(p));
    listeners[name](ev);
    await Promise.all(waits);
  };

  await fire('install', {});
  await fire('activate', {});

  // 1. Low-priority T4 update (priority 2) -> silent: true, renotify: false, tag: upd-slug
  await fire('push', {
    data: { json: () => ({
      event: 'message', sequence_id: 'upd-1234', message_id: 'm1',
      title: 'e3n-agy: update', message: 'Step 1 done', priority: 2,
      click: 'https://dash.example.test/#s=e3n-agy',
    }) },
  });

  // 2. Nested ntfy v2.11 webpush payload with high priority (4) -> silent: false, renotify: true
  await fire('push', {
    data: { json: () => ({
      subscription_id: 'sub-1',
      message: {
        id: 'm2', sequence_id: 'ask-1234', event: 'message',
        title: 'e3n-agy: asks you', message: 'Deploy now?', priority: 4,
        click: 'https://dash.example.test/#s=e3n-agy',
      },
    }) },
  });

  // 3. message_delete closes upd-1234 but leaves ask-1234 open
  await fire('push', {
    data: { json: () => ({ event: 'message_delete', sequence_id: 'upd-1234' }) },
  });

  // 4. message_clear closes ask-1234
  await fire('push', {
    data: { json: () => ({ event: 'message_clear', sequence_id: 'ask-1234' }) },
  });

  // 5. notificationclick focuses existing dashboard client and postMessages clanker-open-session
  const posted = [];
  let focused = 0;
  windowClients = [{
    url: 'https://dash.example.test/',
    postMessage: (msg) => posted.push(msg),
    focus: () => { focused++; return Promise.resolve(); },
  }];
  let notifClosed = false;
  await fire('notificationclick', {
    notification: {
      data: { url: 'https://dash.example.test/#s=clanker-cc' },
      close: () => { notifClosed = true; },
    },
  });

  // 6. notificationclick with no non-login client calls clients.openWindow
  windowClients = [{ url: 'https://dash.example.test/auth/login' }];
  await fire('notificationclick', {
    notification: {
      data: { url: 'https://dash.example.test/#s=ops-cc' },
      close: () => {},
    },
  });

  const out = {
    skipped, claimed,
    count: shown.length,
    upd: { tag: shown[0].tag, silent: shown[0].opts.silent, renotify: shown[0].opts.renotify, closed: shown[0].closed },
    ask: { tag: shown[1].tag, body: shown[1].opts.body, silent: shown[1].opts.silent, renotify: shown[1].opts.renotify, closed: shown[1].closed },
    notifClosed, focused, posted, openedWindows,
  };
  console.log(JSON.stringify(out));
})().catch(e => { console.error(e); process.exit(1); });
""" % json.dumps(sw_path)

    r = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout.strip())
    assert out["skipped"] is True and out["claimed"] is True
    assert out["count"] == 2
    assert out["upd"] == {"tag": "upd-1234", "silent": True, "renotify": False, "closed": True}
    assert out["ask"] == {"tag": "ask-1234", "body": "Deploy now?", "silent": False, "renotify": True, "closed": True}
    assert out["notifClosed"] is True and out["focused"] == 1
    assert out["posted"] == [{"type": "clanker-open-session", "url": "/#s=clanker-cc"}]
    assert out["openedWindows"] == ["/#s=ops-cc"]


def test_webpush_config_and_subscribe_against_mock_ntfy(tmp_path, monkeypatch):
    cookies = _auth_cookies(tmp_path, monkeypatch)
    monkeypatch.setenv("CLANKER_NTFY_TOKEN", "tk_secret_test_token")
    monkeypatch.setenv("CLANKER_NTFY_TOPIC", "fleet-sessions")
    monkeypatch.setenv("CLANKER_NTFY_OPS_TOPIC", "fleet-ops")

    async def run():
        ntfy_app, ntfy_state = _make_mock_ntfy()
        async with TestServer(ntfy_app) as ntfy_srv:
            ntfy_url = f"http://{ntfy_srv.host}:{ntfy_srv.port}"
            # Verify Law-9 dynamic env resolution (no monkeypatch on serve.NTFY_SERVER needed!)
            monkeypatch.setenv("CLANKER_NTFY_SERVER", ntfy_url)

            app = serve.create_app()
            app.on_startup.clear()
            app.on_cleanup.clear()
            async with TestClient(TestServer(app), cookies=cookies) as client:
                # 1. GET /api/webpush/config returns VAPID key + both deduped topics
                r = await client.get("/api/webpush/config")
                assert r.status == 200
                cfg = await r.json()
                assert cfg == {
                    "enabled": True,
                    "public_key": VAPID_PUB,
                    "topics": ["fleet-sessions", "fleet-ops"],
                }
                assert ntfy_state["requests"][-1]["path"] == "/v1/config"
                assert ntfy_state["requests"][-1]["headers"].get("Authorization") == "Bearer tk_secret_test_token"

                # Dedupes when ops topic falls back to sessions topic
                monkeypatch.delenv("CLANKER_NTFY_OPS_TOPIC", raising=False)
                r_dedup = await client.get("/api/webpush/config")
                assert (await r_dedup.json())["topics"] == ["fleet-sessions"]
                monkeypatch.setenv("CLANKER_NTFY_OPS_TOPIC", "fleet-ops")

                # 2. POST /api/webpush/subscribe rejects malformed input with 400
                bad = await client.post("/api/webpush/subscribe", json={"endpoint": "not-a-url", "keys": {}})
                assert bad.status == 400
                assert (await bad.json())["ok"] is False

                # 3. POST /api/webpush/subscribe forwards Bearer token + keys + both topics to /v1/webpush
                sub_payload = {
                    "endpoint": "https://fcm.googleapis.com/fcm/send/fake-endpoint-123",
                    "keys": {"auth": "auth_b64_key", "p256dh": "p256dh_b64_key"},
                }
                ok_resp = await client.post("/api/webpush/subscribe", json=sub_payload)
                assert ok_resp.status == 200
                assert await ok_resp.json() == {
                    "ok": True,
                    "topics": ["fleet-sessions", "fleet-ops"],
                }
                last = ntfy_state["requests"][-1]
                assert (last["method"], last["path"]) == ("POST", "/v1/webpush")
                assert last["headers"].get("Authorization") == "Bearer tk_secret_test_token"
                assert last["body"] == {
                    "endpoint": "https://fcm.googleapis.com/fcm/send/fake-endpoint-123",
                    "auth": "auth_b64_key",
                    "p256dh": "p256dh_b64_key",
                    "topics": ["fleet-sessions", "fleet-ops"],
                }

                # 4. Upstream ntfy failure surfaces clean HTTP 502 JSON
                ntfy_state["webpush_status"] = 500
                err_resp = await client.post("/api/webpush/subscribe", json=sub_payload)
                assert err_resp.status == 502
                assert (await err_resp.json())["ok"] is False

    asyncio.run(run())


def test_post_ntfy_firebase_no_sequence_id_two_topics_and_clear_seq(monkeypatch):
    monkeypatch.setenv("CLANKER_NTFY_TOKEN", "tk_transport")
    monkeypatch.setenv("CLANKER_NTFY_TOPIC", "sess-t")
    monkeypatch.setenv("CLANKER_NTFY_OPS_TOPIC", "ops-t")
    monkeypatch.delenv("CLANKER_NTFY_MUTE", raising=False)

    async def run():
        ntfy_app, ntfy_state = _make_mock_ntfy()
        async with TestServer(ntfy_app) as ntfy_srv:
            ntfy_url = f"http://{ntfy_srv.host}:{ntfy_srv.port}"
            monkeypatch.setenv("CLANKER_NTFY_SERVER", ntfy_url)
            async with ClientSession() as http:
                # 1. wake=False sends Firebase: no (NEVER UnifiedPush!) + X-Sequence-ID to sessions topic
                ok, muted = await serve._post_ntfy(
                    http, "proj-cc: update", "low", "speech_balloon", "step completed",
                    1000.0, 0.0, wake=False, seq_id="upd-0123456789abcdef", topic_kind="sessions",
                )
                assert ok is True and muted == 0.0
                req1 = ntfy_state["requests"][-1]
                assert req1["path"] == "/sess-t"
                assert req1["headers"].get("Firebase") == "no"
                assert "UnifiedPush" not in req1["headers"]
                assert req1["headers"].get("X-Sequence-ID") == "upd-0123456789abcdef"
                assert req1["headers"].get("Authorization") == "Bearer tk_transport"

                # 2. wake=True + topic_kind='ops' routes to ops topic without Firebase: no
                ok2, _ = await serve._post_ntfy(
                    http, "compat-break", "max", "rotating_light", "schema drift",
                    1001.0, 0.0, wake=True, seq_id="err-ops123", topic_kind="ops",
                )
                assert ok2 is True
                req2 = ntfy_state["requests"][-1]
                assert req2["path"] == "/ops-t"
                assert "Firebase" not in req2["headers"]
                assert "UnifiedPush" not in req2["headers"]
                assert req2["headers"].get("X-Sequence-ID") == "err-ops123"

                # 3. _clear_ntfy_seq: PUT .../clear and DELETE ..., treating 200 and 404 as True
                assert await serve._clear_ntfy_seq(http, "ask-0123456789abcdef", "sessions", "clear") is True
                req_clr = ntfy_state["requests"][-1]
                assert (req_clr["method"], req_clr["path"]) == ("PUT", "/sess-t/ask-0123456789abcdef/clear")
                assert req_clr["headers"].get("Authorization") == "Bearer tk_transport"

                ntfy_state["clear_status"] = 404  # already gone -> still True
                assert await serve._clear_ntfy_seq(http, "upd-0123456789abcdef", "ops", "delete") is True
                req_del = ntfy_state["requests"][-1]
                assert (req_del["method"], req_del["path"]) == ("DELETE", "/ops-t/upd-0123456789abcdef")

                ntfy_state["clear_status"] = 500  # server error -> False so ledger retries
                assert await serve._clear_ntfy_seq(http, "gate-0123456789abcdef", "sessions", "clear") is False

                # 4. 7-arg mock safety on _send_ntfy when a test monkeypatches serve._post_ntfy
                seven_arg_calls = []

                async def legacy_mock(h, title, prio, tags, body, now, muted_until):
                    seven_arg_calls.append((title, prio))
                    return True, muted_until

                monkeypatch.setattr(serve, "_post_ntfy", legacy_mock)
                ok3, _ = await serve._send_ntfy(
                    http, "legacy: asks you", "high", "question", "body", 1002.0, 0.0,
                    agent="cc", click="https://example/#s=legacy", wake=False,
                    seq_id="ask-legacy", topic_kind="ops",
                )
                assert ok3 is True and seven_arg_calls == [("legacy: asks you", "high")]

    asyncio.run(run())


def test_cc_notifier_due_v2_always_no_wake_on_updates_and_processes_clears(monkeypatch):
    monkeypatch.setenv("CLANKER_NTFY_TOPIC", "sess-t")
    monkeypatch.setenv("CLANKER_NTFY_OPS_TOPIC", "ops-t")
    monkeypatch.setenv("CLANKER_NTFY_TOKEN", "tk_notifier")
    monkeypatch.delenv("CLANKER_NTFY_MUTE", raising=False)

    class FakeWatcher:
        def step(self, recs, now, names, part=False):
            return 0

    class FakeLedgerV2:
        def __init__(self):
            self.sent_keys = []
            self.cleared = []
            self.failed_clears = []
            self.today_count = 0
            self.items = [
                ("alpha-cc: update", "low", "speech_balloon", "progress", ["k1"], "upd-alpha", "sessions"),
                ("alpha-cc: asks you", "high", "question", "Ship it?", ["k2"], "ask-alpha", "sessions"),
                ("clanker: new sign-in", "high", "key", "operator", ["k3"], None, "ops"),
            ]
            self.pending_clears = [
                ("upd-alpha", "sessions", "delete"),
                ("gate-alpha", "sessions", "clear"),
            ]

        def due_v2(self, now):
            out, self.items = self.items, []
            return out

        def whose(self, keys):
            if keys == ["k3"]:
                return "signin:operator:1", "sign-in"
            return "11111111-1111-1111-1111-111111111111", "alpha-cc"

        def sent_today(self, now):
            return self.today_count

        def sent(self, keys, now):
            self.sent_keys.append(keys)

        def failed(self, keys, now, until):
            pass

        def prune(self, now):
            pass

        def clears_due(self, now):
            out, self.pending_clears = self.pending_clears, []
            return out

        def clear_done(self, seq_id):
            self.cleared.append(seq_id)

        def clear_failed(self, seq_id, now, until):
            self.failed_clears.append(seq_id)

    monkeypatch.setattr(serve, "_monitor_local_snapshot", lambda: ([], []))
    monkeypatch.setattr(serve, "read_session_registry", lambda: [])

    async def run():
        ntfy_app, ntfy_state = _make_mock_ntfy()
        async with TestServer(ntfy_app) as ntfy_srv:
            ntfy_url = f"http://{ntfy_srv.host}:{ntfy_srv.port}"
            monkeypatch.setenv("CLANKER_NTFY_SERVER", ntfy_url)
            ledger = FakeLedgerV2()
            notifier = serve.CcNotifier(ledger=ledger)
            notifier.watcher = FakeWatcher()
            notifier.names = {"%1": "alpha-cc"}
            try:
                async with ClientSession() as http:
                    sent = await notifier.tick(http, clock=lambda: 2000.0)
                    assert sent is True
                    assert ledger.sent_keys == [["k1"], ["k2"], ["k3"]]
                    assert ledger.cleared == ["upd-alpha", "gate-alpha"]

                    reqs = ntfy_state["requests"]
                    assert len(reqs) == 5
                    # 1st POST: `: update` ALWAYS has Firebase: no even when sent_today == 0
                    assert reqs[0]["path"] == "/sess-t"
                    assert reqs[0]["headers"].get("Firebase") == "no"
                    assert reqs[0]["headers"].get("X-Sequence-ID") == "upd-alpha"
                    # 2nd POST: `: asks you` wakes normally (no Firebase: no)
                    assert reqs[1]["path"] == "/sess-t"
                    assert "Firebase" not in reqs[1]["headers"]
                    assert reqs[1]["headers"].get("X-Sequence-ID") == "ask-alpha"
                    # 3rd POST: sign-in routes to ops topic
                    assert reqs[2]["path"] == "/ops-t"
                    assert "Firebase" not in reqs[2]["headers"]
                    # 4th & 5th: auto-clears executed in the very same tick
                    assert (reqs[3]["method"], reqs[3]["path"]) == ("DELETE", "/sess-t/upd-alpha")
                    assert (reqs[4]["method"], reqs[4]["path"]) == ("PUT", "/sess-t/gate-alpha/clear")

                    # Emergency 240/day guard switches non-update pings to Firebase: no
                    ledger.today_count = 240
                    ledger.items = [("alpha-cc finished — your turn", "default", "check", "done", ["k4"], "done-alpha", "sessions")]
                    await notifier.tick(http, clock=lambda: 2010.0)
                    assert ntfy_state["requests"][-1]["headers"].get("Firebase") == "no"
            finally:
                notifier.thread.shutdown(wait=True)

    asyncio.run(run())


def test_ccnews_transcript_stop_hook_summary_and_fast_cross_notifier_wake(tmp_path):
    tr = tmp_path / "sess.jsonl"
    tr.write_bytes(b'{"type":"assistant","message":{"content":[{"type":"tool_use"}]}}\n')

    class DummyWatcher:
        def __init__(self):
            self.recs = {"sid-1": {"sessions_dir": "/tmp/s", "pid": 777}}
            self.again = {}

    news = serve.CcNews()
    news.watcher = DummyWatcher()
    cb = lambda *a: None  # noqa: E731
    news.on[str(tr)] = (cb, 0)

    # Ordinary tool_use line does NOT trigger a premature registry look
    news._transcript(str(tr), "sid-1", "sess.jsonl")
    assert news.touched == set() and not news.event.is_set()

    # stop_hook_summary DOES trigger immediate wakeup
    with open(tr, "ab") as f:
        f.write(b'{"type":"system","subtype":"stop_hook_summary","hookCount":1}\n')
    news._transcript(str(tr), "sid-1", "sess.jsonl")
    assert news.touched == {("/tmp/s", "777.json")} and news.event.is_set()

    news.touched.clear()
    news.event.clear()

    # isApiErrorMessage ALSO triggers immediate wakeup
    with open(tr, "ab") as f:
        f.write(b'{"type":"assistant","isApiErrorMessage":true,"error":"rate_limit"}\n')
    news._transcript(str(tr), "sid-1", "sess.jsonl")
    assert news.touched == {("/tmp/s", "777.json")} and news.event.is_set()

    news.touched.clear()
    news.event.clear()

    # _notify_wake() wakes CcNews.wait(3.0) in <50ms (<5ms typical) instead of sleeping 3s
    async def check_fast_wake():
        serve._current_notify_wake().clear()
        t0 = time.monotonic()
        asyncio.get_running_loop().call_later(0.002, serve._notify_wake)
        got = await news.wait(3.0)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert got == set()
        assert elapsed_ms < 100.0

    asyncio.run(check_fast_wake())


def test_standing_background_shell_surfaces_true_rest_state_with_shells_substate(tmp_path, monkeypatch):
    sdir = tmp_path / "cfg" / "sessions"
    sdir.mkdir(parents=True)
    tr = tmp_path / "cfg" / "projects" / "-p-app" / "11111111-1111-1111-1111-111111111111.jsonl"
    tr.parent.mkdir(parents=True)
    tr.write_text(json.dumps({
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": "Dev server listening on :8000."}]},
    }) + "\n")

    now = time.time()
    mtime_ms = int((now - 3600) * 1000)
    os.utime(tr, (mtime_ms / 1000.0, mtime_ms / 1000.0))

    rec = {
        "pid": 4242,
        "procStart": "111",
        "sessionId": "11111111-1111-1111-1111-111111111111",
        "cwd": "/p/app",
        "sessions_dir": str(sdir),
        "pane_id": "%42",
        "status": "shell",
        "promptedAt": mtime_ms - 5000,
        "statusUpdatedAt": mtime_ms + 1200,  # within +5000ms of turn finish, 1h ago (>= 12s)
    }
    pane = {
        "session": "gpu-control-cc", "window": 0, "pane": 0, "target": "gpu-control-cc:0.0",
        "title": "Claude", "command": "claude", "width": 120, "height": 40,
        "attached": False, "pane_id": "%42", "pane_pid": 4242, "wrote": int(now - 3600),
    }

    monkeypatch.setattr(serve, "list_panes", lambda: [pane])
    monkeypatch.setattr(serve, "_slots_and_leases", lambda: ([], []))
    monkeypatch.setattr(serve.claude_registry, "read_all", lambda sl=None: [rec])
    monkeypatch.setattr(serve, "_bare_shells", lambda: set())
    monkeypatch.setattr(serve, "_pane_tails", lambda panes: {"%42": "● Dev server listening on :8000.\n❯ "})
    monkeypatch.setattr(serve, "_open_questions", lambda: {})
    monkeypatch.setattr(serve, "_project_name", lambda cwd: "app")
    monkeypatch.setattr(serve, "account_fields", lambda *a, **k: {"account": None, "lease": None, "managed": True})

    sessions, _, _ = serve._collect_local_status()
    assert len(sessions) == 1
    assert sessions[0]["state"] == "done"
    assert sessions[0]["substate"] == "shells"
    assert "Dev server listening" in sessions[0]["detail"]

    # If the turn ended with a question while standing shell runs -> waiting + substate='shells'
    tr.write_text(json.dumps({
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": "Keep the dev server on port 8000?"}]},
    }) + "\n")
    os.utime(tr, (mtime_ms / 1000.0, mtime_ms / 1000.0))
    sessions_q, _, _ = serve._collect_local_status()
    assert sessions_q[0]["state"] == "waiting"
    assert sessions_q[0]["substate"] == "shells"

    # Fresh statusUpdatedAt (< 12s ago) stays 'working'
    rec["statusUpdatedAt"] = int((time.time() - 3) * 1000)
    rec["promptedAt"] = rec["statusUpdatedAt"]
    sessions_fresh, _, _ = serve._collect_local_status()
    assert sessions_fresh[0]["state"] == "working"


def test_ntfy_setup_endpoint_diagnostics_law9_and_zero_token_leakage(tmp_path, monkeypatch):
    import pingledger

    cookies = _auth_cookies(tmp_path, monkeypatch)
    for var in (
        "CLANKER_NTFY_SERVER",
        "CLANKER_NTFY_PUBLIC_URL",
        "CLANKER_NTFY_METRICS_URL",
        "CLANKER_BASE_URL",
        "CLANKER_NTFY_TOPIC",
        "CLANKER_NTFY_OPS_TOPIC",
        "CLANKER_NTFY_TOKEN",
        "CLANKER_NTFY_TOKEN_CMD",
        "CLANKER_NTFY_MUTE",
        "CLANKER_AGY_NTFY_MUTE",
    ):
        monkeypatch.delenv(var, raising=False)

    async def run():
        app = serve.create_app()
        app.on_startup.clear()
        app.on_cleanup.clear()

        # 1. Unauthenticated requests to /api/ntfy/setup and /api/ntfy/test are rejected with 401
        async with TestClient(TestServer(app)) as anon:
            assert (await anon.get("/api/ntfy/setup")).status == 401
            assert (await anon.post("/api/ntfy/test", json={})).status == 401

        # 2. Unconfigured install: returns clean empty state and does NOT create pings.db
        async with TestClient(TestServer(app), cookies=cookies) as client:
            r0 = await client.get("/api/ntfy/setup")
            assert r0.status == 200
            d0 = await r0.json()
            assert d0["configured"] is False
            assert d0["sessions_topic"] == ""
            assert d0["ops_topic"] == ""
            assert d0["ops_split"] is False
            assert d0["token_configured"] is False
            assert d0["ntfy_healthy"] is False
            assert d0["webpush_enabled"] is False
            assert d0["webpush_topics"] == []
            assert d0["ledger"] == {"due_count": 0, "last_sent_at": None}
            assert d0["base_url"].startswith("http://")
            assert not os.path.exists(pingledger.path())

            # 3. Configured 2-topic split + ledger rows + secret token (MUST NEVER LEAK!)
            ntfy_app, ntfy_state = _make_mock_ntfy()
            async with TestServer(ntfy_app) as ntfy_srv:
                ntfy_url = f"http://{ntfy_srv.host}:{ntfy_srv.port}"
                secret_tok = "ntfy_ultra_secret_bearer_value_do_not_leak"
                monkeypatch.setenv("CLANKER_NTFY_SERVER", ntfy_url)
                monkeypatch.setenv("CLANKER_NTFY_PUBLIC_URL", "https://ntfy.example.test")
                monkeypatch.setenv("CLANKER_BASE_URL", "https://dash.example.test")
                monkeypatch.setenv("CLANKER_NTFY_TOPIC", "fleet-sessions")
                monkeypatch.setenv("CLANKER_NTFY_OPS_TOPIC", "fleet-ops")
                monkeypatch.setenv("CLANKER_NTFY_TOKEN", secret_tok)
                monkeypatch.setenv("CLANKER_NTFY_MUTE", "fanned out")
                monkeypatch.setenv("CLANKER_AGY_NTFY_MUTE", "fanned out|: update")

                ledger = pingledger.Ledger(now=1700000000.0)
                try:
                    ledger.commit("sid-a", "alpha-cc", None, [
                        {
                            "key": "k-sent", "sid": "sid-a", "name": "alpha-cc", "t_end": 1700000100.0,
                            "by": "turn", "status": "due", "reason": "done", "title": "alpha-cc finished",
                            "prio": "default", "tags": "check", "body": "ok", "decided_at": 1700000100.0,
                        },
                        {
                            "key": "k-due", "sid": "sid-b", "name": "beta-cc", "t_end": 1700000200.0,
                            "by": "turn", "status": "due", "reason": "ask", "title": "beta-cc: asks you",
                            "prio": "high", "tags": "question", "body": "Ship?", "decided_at": 1700000200.0,
                        },
                    ], 1700000200.0)
                    ledger.sent(["k-sent"], 1700000500.5)
                finally:
                    ledger.close()

                r1 = await client.get("/api/ntfy/setup")
                assert r1.status == 200
                raw_text = await r1.text()
                assert secret_tok not in raw_text
                d1 = json.loads(raw_text)
                assert d1 == {
                    "configured": True,
                    "server_internal": ntfy_url,
                    "server_public": "https://ntfy.example.test",
                    "base_url": "https://dash.example.test",
                    "sessions_topic": "fleet-sessions",
                    "ops_topic": "fleet-ops",
                    "ops_split": True,
                    "token_configured": True,
                    "mute_cc": "fanned out",
                    "mute_agy": "fanned out|: update",
                    "ntfy_healthy": True,
                    "webpush_enabled": True,
                    "webpush_topics": ["fleet-sessions", "fleet-ops"],
                    "stream_subscribers": None,
                    "webpush_subscribers": 0,
                    "subscriber_warning": None,
                    "ledger": {"due_count": 1, "last_sent_at": 1700000500.5},
                }

                # 3b. Live subscriber diagnosis: 1 stream across 2 split topics warns about fleet-ops!
                monkeypatch.setenv("CLANKER_NTFY_METRICS_URL", f"{ntfy_url}/metrics")
                ntfy_state["subscribers_metric"] = 1
                r_sub1 = await client.get("/api/ntfy/setup")
                d_sub1 = await r_sub1.json()
                assert d_sub1["stream_subscribers"] == 1
                assert d_sub1["subscriber_warning"] and "fleet-ops" in d_sub1["subscriber_warning"]

                # Once 2nd stream connects (or Web Push device enrolls for fleet-ops), warning clears!
                ntfy_state["subscribers_metric"] = 2
                r_sub2 = await client.get("/api/ntfy/setup")
                d_sub2 = await r_sub2.json()
                assert d_sub2["stream_subscribers"] == 2
                assert d_sub2["subscriber_warning"] is None
                monkeypatch.delenv("CLANKER_NTFY_METRICS_URL", raising=False)

                # Single-topic fallback + unhealthy upstream + TOKEN_CMD check
                ntfy_state["healthy"] = False
                monkeypatch.delenv("CLANKER_NTFY_OPS_TOPIC", raising=False)
                monkeypatch.delenv("CLANKER_NTFY_TOKEN", raising=False)
                tok_script = tmp_path / "tok.sh"
                cmd_secret = "cmd_secret_token_value_never_exposed"
                tok_script.write_text(f"#!/bin/sh\nprintf '%s' '{cmd_secret}'\n")
                tok_script.chmod(0o700)
                monkeypatch.setenv("CLANKER_NTFY_TOKEN_CMD", str(tok_script))
                serve._ntfy_token_cache.clear()

                r2 = await client.get("/api/ntfy/setup")
                raw2 = await r2.text()
                assert cmd_secret not in raw2
                assert str(tok_script) not in raw2
                d2 = json.loads(raw2)
                assert d2["ops_topic"] == "fleet-sessions"
                assert d2["ops_split"] is False
                assert d2["token_configured"] is True
                assert d2["ntfy_healthy"] is False

    asyncio.run(run())


def test_ntfy_test_endpoint_sessions_ops_and_error_codes(tmp_path, monkeypatch):
    cookies = _auth_cookies(tmp_path, monkeypatch)
    monkeypatch.setenv("CLANKER_NTFY_TOKEN", "tk_test_endpoint")
    monkeypatch.setenv("CLANKER_BASE_URL", "https://dash.example.test")
    monkeypatch.delenv("CLANKER_NTFY_MUTE", raising=False)
    monkeypatch.delenv("CLANKER_NTFY_TOPIC", raising=False)
    monkeypatch.delenv("CLANKER_NTFY_OPS_TOPIC", raising=False)

    async def run():
        ntfy_app, ntfy_state = _make_mock_ntfy()
        async with TestServer(ntfy_app) as ntfy_srv:
            ntfy_url = f"http://{ntfy_srv.host}:{ntfy_srv.port}"
            monkeypatch.setenv("CLANKER_NTFY_SERVER", ntfy_url)
            app = serve.create_app()
            app.on_startup.clear()
            app.on_cleanup.clear()
            async with TestClient(TestServer(app), cookies=cookies) as client:
                # 1. Unconfigured topic -> 400
                r_unconf = await client.post("/api/ntfy/test", json={"kind": "sessions"})
                assert r_unconf.status == 400
                assert (await r_unconf.json())["ok"] is False

                # 2. Invalid kind & invalid JSON -> 400
                r_bad_kind = await client.post("/api/ntfy/test", json={"kind": "unknown"})
                assert r_bad_kind.status == 400
                r_bad_json = await client.post(
                    "/api/ntfy/test", data="{not-json", headers={"Content-Type": "application/json"}
                )
                assert r_bad_json.status == 400

                # 3. Valid sessions test ping (default kind when omitted)
                monkeypatch.setenv("CLANKER_NTFY_TOPIC", "fleet-sessions")
                monkeypatch.setenv("CLANKER_NTFY_OPS_TOPIC", "fleet-ops")
                r_sess = await client.post("/api/ntfy/test", json={})
                assert r_sess.status == 200
                assert await r_sess.json() == {
                    "ok": True,
                    "topic": "fleet-sessions",
                    "kind": "sessions",
                    "error": None,
                    "warning": None,
                    "stream_subscribers": None,
                }
                req_s = ntfy_state["requests"][-1]
                assert (req_s["method"], req_s["path"]) == ("POST", "/fleet-sessions")
                assert req_s["headers"].get("Title") == "Clanker: test ping (sessions)"
                assert req_s["headers"].get("Priority") == "default"
                assert req_s["headers"].get("Tags") == "white_check_mark"
                assert req_s["headers"].get("Click") == "https://dash.example.test/"
                assert "Firebase" not in req_s["headers"]
                assert req_s["body"] == "End-to-end ntfy test from Clanker Setup tab."

                # 4. Valid ops test ping with 1/2 live streams surfaces honest missing-subscriber warning
                monkeypatch.setenv("CLANKER_NTFY_METRICS_URL", f"{ntfy_url}/metrics")
                ntfy_state["subscribers_metric"] = 1
                r_ops_warn = await client.post("/api/ntfy/test", json={"kind": "ops"})
                assert r_ops_warn.status == 200
                d_ops_warn = await r_ops_warn.json()
                assert d_ops_warn["ok"] is True
                assert d_ops_warn["topic"] == "fleet-ops"
                assert d_ops_warn["stream_subscribers"] == 1
                assert d_ops_warn["warning"] and "fleet-ops" in d_ops_warn["warning"]

                # Sessions ping with 1/2 streams has no warning; ops ping with 2/2 streams clears warning
                r_sess_ok = await client.post("/api/ntfy/test", json={"kind": "sessions"})
                assert (await r_sess_ok.json())["warning"] is None
                ntfy_state["subscribers_metric"] = 2
                r_ops = await client.post("/api/ntfy/test", json={"kind": "ops"})
                assert r_ops.status == 200
                assert await r_ops.json() == {
                    "ok": True,
                    "topic": "fleet-ops",
                    "kind": "ops",
                    "error": None,
                    "warning": None,
                    "stream_subscribers": 2,
                }
                req_o = [r for r in ntfy_state["requests"] if r["method"] == "POST"][-1]
                assert (req_o["method"], req_o["path"]) == ("POST", "/fleet-ops")
                assert req_o["headers"].get("Title") == "Clanker: test ping (ops)"
                assert req_o["headers"].get("Priority") == "high"
                assert req_o["headers"].get("Tags") == "white_check_mark"

                # Web Push enrollment for fleet-ops also satisfies subscriber coverage even when streams == 0
                ntfy_state["subscribers_metric"] = 0
                r_zero = await client.post("/api/ntfy/test", json={"kind": "ops"})
                assert (await r_zero.json())["warning"] is not None
                sub_ok = await client.post("/api/webpush/subscribe", json={
                    "endpoint": "https://fcm.googleapis.com/fcm/send/sub-ops-cover",
                    "keys": {"auth": "a1", "p256dh": "p1"},
                })
                assert sub_ok.status == 200
                r_covered = await client.post("/api/ntfy/test", json={"kind": "ops"})
                assert (await r_covered.json())["warning"] is None

                # 5. Upstream rejection -> 502
                ntfy_state["publish_status"] = 500
                r_fail = await client.post("/api/ntfy/test", json={"kind": "ops"})
                assert r_fail.status == 502
                d_fail = await r_fail.json()
                assert d_fail["ok"] is False and d_fail["topic"] == "fleet-ops"

                # 6. Security hardening: anti-SSRF endpoint validation, foreign session 403, CSRF 403, & unsubscribe
                for bad_ep in (
                    "http://fcm.googleapis.com/fcm/send/no-https",
                    "https://127.0.0.1:2586/loopback",
                    "https://10.0.0.1/lan",
                    "https://169.254.169.254/latest/meta-data",
                    "https://localhost/push",
                    "https://box.example.ts.net/push",
                ):
                    r_ssrf = await client.post("/api/webpush/subscribe", json={
                        "endpoint": bad_ep, "keys": {"auth": "a1", "p256dh": "p1"},
                    })
                    assert r_ssrf.status == 400, bad_ep

                # Cross-origin POST blocked with 403
                r_csrf = await client.post(
                    "/api/ntfy/test",
                    json={"kind": "ops"},
                    headers={"Origin": "https://evil.example.org"},
                )
                assert r_csrf.status == 403

                # Unsubscribe removes endpoint from webpush-devices.json & forwards DELETE /v1/webpush
                r_unsub = await client.post("/api/webpush/unsubscribe", json={
                    "endpoint": "https://fcm.googleapis.com/fcm/send/sub-ops-cover",
                })
                assert r_unsub.status == 200 and (await r_unsub.json())["ok"] is True
                assert ntfy_state["requests"][-1]["method"] == "DELETE"
                assert ntfy_state["requests"][-1]["path"] == "/v1/webpush"

            # Foreign / untrusted-device session cannot enroll persistent Web Push (403)
            foreign_cookies = {"clanker_session": serve._sign_cookie("operator", foreign=True)}
            async with TestClient(TestServer(app), cookies=foreign_cookies) as fclient:
                r_for = await fclient.post("/api/webpush/subscribe", json={
                    "endpoint": "https://fcm.googleapis.com/fcm/send/foreign-attempt",
                    "keys": {"auth": "a1", "p256dh": "p1"},
                })
                assert r_for.status == 403

    asyncio.run(run())
