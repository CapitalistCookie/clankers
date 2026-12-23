"""Hermetic tests for Clanker's authenticated virtual-host reverse proxy and header shortcuts.

Covers:
  - Header shortcut HTML rendering (escaped, target=_blank rel=noopener noreferrer, unsafe hrefs rejected)
  - Fail-closed unauthenticated access on vhosts (HTTP redirect, API 401, WS 401; upstream never hit)
  - VHost isolation (Clanker's own routes /api/*, /healthz, /auth/* unreachable via a vhost)
  - Open-redirect protection on /go/<slug> and /auth/login?next=...
  - Single-use SSO ticket lifecycle (mint -> redeem -> host-only cookie; replay -> 403; wrong-host -> 403)
  - Strict cookie isolation (vhost A cookie rejected on vhost B and on primary Clanker host)
  - Logout revocation (GET /auth/logout invalidates previously issued proxy cookies)
  - Full HTTP, large streaming body (>1 MiB), SSE streaming, header hygiene (anti-spoof + cookie
    filtering + Location/ACAO/Set-Cookie rewriting), and bidirectional WebSocket proxying with
    Sec-WebSocket-Protocol preservation.
"""

import asyncio
import json
import os
import sys
import tempfile
from urllib.parse import parse_qs, urlsplit

import aiohttp
import pytest
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer

# Import-time isolation dance (see test_webauth.py / test_serve_state.py).
_OLD_DATA = os.environ.get("CLANKER_DATA")
os.environ["CLANKER_DATA"] = tempfile.mkdtemp(prefix="clk-vhost-test-")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import dashboard  # noqa: E402
import serve  # noqa: E402
import vhost_proxy  # noqa: E402
import webauth  # noqa: E402

if _OLD_DATA is None:
    os.environ.pop("CLANKER_DATA", None)
else:
    os.environ["CLANKER_DATA"] = _OLD_DATA


def _reset_vhost_state():
    vhost_proxy._SSO_TICKETS.clear()
    vhost_proxy._USER_REVOKED_US.clear()


def _make_clanker_app():
    app = serve.create_app()
    # Don't spin up background fleet monitors/refreshers in unit tests.
    app.on_startup.clear()
    app.on_cleanup.clear()
    vhost_proxy.init_app(app)
    return app


def _make_mock_upstream(name, hits_counter):
    """Real local aiohttp server exercising HTTP, large POST, SSE, redirects, cookies, and WS."""
    app = web.Application(client_max_size=10 * 1024 * 1024)

    async def h_echo(req):
        hits_counter["count"] += 1
        body = await req.read()
        data = {
            "upstream": name,
            "method": req.method,
            "path": req.raw_path,
            "host": req.headers.get("Host", ""),
            "origin": req.headers.get("Origin", ""),
            "referer": req.headers.get("Referer", ""),
            "cookie": req.headers.get("Cookie", ""),
            "xff_email": req.headers.get("X-Forwarded-Email", ""),
            "xff_role": req.headers.get("X-Forwarded-Role", ""),
            "ts_login": req.headers.get("Tailscale-User-Login", ""),
            "xff_proto": req.headers.get("X-Forwarded-Proto", ""),
            "content_length": req.headers.get("Content-Length", ""),
            "transfer_encoding": req.headers.get("Transfer-Encoding", ""),
            "body_len": len(body),
        }
        resp = web.json_response(data)
        if req.headers.get("Origin"):
            resp.headers["Access-Control-Allow-Origin"] = req.headers["Origin"]
        resp.headers.add(
            "Set-Cookie",
            f"up_tok={name}-secret; Path=/api/v1; HttpOnly; SameSite=Lax; Domain={req.host.split(':')[0]}",
        )
        return resp

    async def h_redir(req):
        hits_counter["count"] += 1
        target = req.query.get("to") or f"http://{req.host}/after-redir?ok=1"
        raise web.HTTPFound(target)

    async def h_sse(req):
        hits_counter["count"] += 1
        resp = web.StreamResponse(
            status=200,
            headers={"Content-Type": "text/event-stream; charset=utf-8"},
        )
        await resp.prepare(req)
        for i in range(3):
            await resp.write(f"data: chunk-{i}\n\n".encode())
            await asyncio.sleep(0.01)
        await resp.write_eof()
        return resp

    async def h_ws(req):
        hits_counter["count"] += 1
        protos = [p.strip() for p in req.headers.get("Sec-WebSocket-Protocol", "").split(",") if p.strip()]
        ws = web.WebSocketResponse(protocols=protos or ())
        await ws.prepare(req)
        await ws.send_json({
            "connected": name,
            "protocol": ws.ws_protocol,
            "cookie": req.headers.get("Cookie", ""),
            "origin": req.headers.get("Origin", ""),
            "xff_email": req.headers.get("X-Forwarded-Email", ""),
        })
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                await ws.send_str(f"echo:{msg.data}")
            elif msg.type == WSMsgType.BINARY:
                await ws.send_bytes(b"bin:" + msg.data)
            elif msg.type == WSMsgType.CLOSE:
                await ws.close()
                break
        return ws

    app.router.add_get("/ws", h_ws)
    app.router.add_get("/sse", h_sse)
    app.router.add_get("/redir", h_redir)
    app.router.add_route("*", "/{tail:.*}", h_echo)
    return app


def test_nav_shortcuts_rendering_and_sanitization(monkeypatch):
    monkeypatch.delenv("CLANKER_VHOST_PROXIES", raising=False)
    monkeypatch.delenv("CLANKER_NAV_LINKS", raising=False)
    html_empty = dashboard._build_html("{}")
    assert 'href="/wyc/"' in html_empty
    assert 'href="/go/' not in html_empty

    monkeypatch.setenv("CLANKER_BASE_URL", "https://clanker.example.test")
    monkeypatch.setenv("CLANKER_VHOST_PROXIES", json.dumps([
        {
            "slug": "openwebui",
            "label": "Open WebUI",
            "icon": "◈",
            "title": "Admin <Chat>",
            "host": "openwebui.example.test",
            "upstream": "http://127.0.0.1:9001",
        },
        {
            "slug": "pentagi",
            "label": "PentAGI",
            "icon": "⛨",
            "title": "PentAGI UI",
            "host": "pentagi.example.test",
            "upstream": "http://127.0.0.1:9002",
        },
        {
            # Colliding with CLANKER_BASE_URL host must be rejected.
            "slug": "hijack",
            "label": "Hijack",
            "host": "clanker.example.test",
            "upstream": "http://127.0.0.1:9999",
        },
        {
            "slug": "hidden",
            "label": "Hidden",
            "host": "hidden.example.test",
            "upstream": "http://127.0.0.1:9003",
            "show_in_nav": False,
        },
    ]))
    monkeypatch.setenv("CLANKER_NAV_LINKS", json.dumps([
        {"label": "BadJS", "href": "javascript:alert(1)"},
        {"label": "BadProtoRel", "href": "//evil.example.test/x"},
        {"label": "BadBackslash", "href": "/\\evil.example.test/x"},
        {"label": "BadCtrl", "href": "/go/openwebui\r\nX-Inject: 1"},
        {"label": "Docs", "href": "https://docs.example.test/", "icon": "↗"},
        {"label": "GPU Control", "href": "/go/openwebui?next=/gpu-control", "icon": "⚡", "title": "Ops console"},
        {"label": "SameTabGo", "href": "/go/pentagi?next=/flows", "new_tab": False},
        {"label": "LocalSameTab", "href": "/local/view"},
        {"label": "LocalNewTab", "href": "/local/ops", "new_tab": True},
    ]))

    rendered = dashboard._build_html("{}")
    assert 'href="/go/openwebui" target="_blank" rel="noopener noreferrer"' in rendered
    assert 'title="Admin &lt;Chat&gt;"' in rendered
    assert 'href="/go/pentagi" target="_blank" rel="noopener noreferrer"' in rendered
    assert "hijack" not in rendered
    assert 'href="/go/hidden"' not in rendered
    assert "javascript:" not in rendered
    assert "BadProtoRel" not in rendered
    assert "BadBackslash" not in rendered
    assert "BadCtrl" not in rendered
    assert 'href="https://docs.example.test/" target="_blank" rel="noopener noreferrer"' in rendered
    assert 'href="/go/openwebui?next=/gpu-control" target="_blank" rel="noopener noreferrer" title="Ops console">⚡ GPU Control</a>' in rendered
    assert 'href="/go/pentagi?next=/flows" title="SameTabGo">SameTabGo</a>' in rendered
    assert 'href="/local/view" title="LocalSameTab">LocalSameTab</a>' in rendered
    assert 'href="/local/ops" target="_blank" rel="noopener noreferrer" title="LocalNewTab">LocalNewTab</a>' in rendered


def test_open_redirect_defense(monkeypatch):
    monkeypatch.setenv("CLANKER_BASE_URL", "https://clanker.example.test")
    monkeypatch.setenv("CLANKER_VHOST_PROXIES", json.dumps([
        {"slug": "openwebui", "host": "openwebui.example.test", "upstream": "http://127.0.0.1:9001"},
    ]))
    assert vhost_proxy.safe_next_path("https://evil.example/") == "/"
    assert vhost_proxy.safe_next_path("//evil.example/foo") == "/"
    assert vhost_proxy.safe_next_path("/\\evil.example") == "/"
    assert vhost_proxy.safe_next_path("/ok\r\nX-Inject: 1") == "/"
    assert vhost_proxy.safe_next_path("/\t/evil.example") == "/"
    assert vhost_proxy.safe_next_path("/c/abc?tab=1") == "/c/abc?tab=1"
    assert vhost_proxy.safe_next_path("/gpu-control") == "/gpu-control"
    assert vhost_proxy.safe_next_path("/gpu-control?fast=1") == "/gpu-control?fast=1"

    assert vhost_proxy.safe_clanker_next("https://evil.example/") == "/"
    assert vhost_proxy.safe_clanker_next("//evil.example/") == "/"
    assert vhost_proxy.safe_clanker_next("/api/status") == "/"
    assert vhost_proxy.safe_clanker_next("/go/nonexistent") == "/"
    assert vhost_proxy.safe_clanker_next("/go/nonexistent?next=/gpu-control") == "/"
    assert vhost_proxy.safe_clanker_next("/go/openwebui?next=https://evil.example") == "/go/openwebui"
    assert vhost_proxy.safe_clanker_next("/go/openwebui?next=//evil.example/gpu-control") == "/go/openwebui"
    assert vhost_proxy.safe_clanker_next("/go/openwebui?next=/\\evil.example") == "/"
    assert vhost_proxy.safe_clanker_next("/go/openwebui?next=/\t/evil.example") == "/"
    assert vhost_proxy.safe_clanker_next("/go/openwebui?next=%2F%5Cevil.example") == "/go/openwebui"
    assert vhost_proxy.safe_clanker_next("/go/openwebui?next=%2F%09%2Fevil.example") == "/go/openwebui"
    assert vhost_proxy.safe_clanker_next("/go/openwebui?next=%2Fc%2F42") == "/go/openwebui?next=%2Fc%2F42"
    assert vhost_proxy.safe_clanker_next("/go/openwebui?next=/gpu-control") == "/go/openwebui?next=%2Fgpu-control"
    assert vhost_proxy.safe_clanker_next("/go/openwebui?next=%2Fgpu-control") == "/go/openwebui?next=%2Fgpu-control"


def test_vhost_security_and_end_to_end_proxy(monkeypatch):
    _reset_vhost_state()

    async def _run():
        hits_a = {"count": 0}
        hits_b = {"count": 0}
        up_a = TestServer(_make_mock_upstream("app-a", hits_a))
        up_b = TestServer(_make_mock_upstream("app-b", hits_b))
        await up_a.start_server()
        await up_b.start_server()

        try:
            url_a = f"http://127.0.0.1:{up_a.port}"
            url_b = f"http://127.0.0.1:{up_b.port}"
            monkeypatch.setenv("CLANKER_BASE_URL", "https://clanker.example.test")
            monkeypatch.setenv("CLANKER_VHOST_PROXIES", json.dumps([
                {
                    "slug": "app-a",
                    "label": "App A",
                    "host": "appa.example.test",
                    "upstream": url_a,
                    "preserve_host": False,
                    "extra_upstream_origins": ["https://appa-internal.example.test"],
                },
                {
                    "slug": "app-b",
                    "label": "App B",
                    "host": "appb.example.test",
                    "upstream": url_b,
                    "preserve_host": True,
                    "extra_upstream_origins": ["https://appb-internal.example.test"],
                },
            ]))

            clanker_server = TestServer(_make_clanker_app())
            async with TestClient(clanker_server) as client:
                # ── 1. Fail-closed unauthenticated checks on vhosts ──
                r = await client.get(
                    "/",
                    headers={"Host": "appa.example.test", "Accept": "text/html", "X-Forwarded-Proto": "https"},
                    allow_redirects=False,
                )
                assert r.status == 302
                loc0 = urlsplit(r.headers["Location"])
                assert (loc0.scheme, loc0.netloc, loc0.path) == ("https", "clanker.example.test", "/go/app-a")
                assert parse_qs(loc0.query)["next"] == ["/"]
                assert hits_a["count"] == 0

                for api_path in ("/api/v1/info", "/gpu-control/api/status", "/healthz", "/api/status"):
                    r_api = await client.get(
                        api_path,
                        headers={"Host": "appa.example.test", "Accept": "application/json"},
                        allow_redirects=False,
                    )
                    assert r_api.status == 401, f"expected 401 on vhost {api_path}, got {r_api.status}"
                r_post = await client.post("/", headers={"Host": "appa.example.test"}, data=b"x")
                assert r_post.status == 401
                # Unauthenticated WebSocket upgrade must fail closed with 401.
                with pytest.raises(aiohttp.WSServerHandshakeError) as ws_exc:
                    await client.ws_connect("/ws", headers={"Host": "appa.example.test"})
                assert ws_exc.value.status == 401
                assert hits_a["count"] == 0

                # Unauthenticated /go/app-a on primary host redirects to /auth/login?next=...
                r_go_unauth = await client.get(
                    "/go/app-a?next=%2Fchat%2F1",
                    headers={"Host": "clanker.example.test"},
                    allow_redirects=False,
                )
                assert r_go_unauth.status == 302
                loc_un = urlsplit(r_go_unauth.headers["Location"])
                assert loc_un.path == "/auth/login"
                assert parse_qs(loc_un.query)["next"][0].startswith("/go/app-a")

                # ── 2. Authenticated 1-click SSO ticket mint & single-use consumption ──
                clanker_cookie = serve._sign_cookie("alice")
                r_go = await client.get(
                    "/go/app-a?next=%2Fchat%2F99",
                    headers={
                        "Host": "clanker.example.test",
                        "Cookie": f"clanker_session={clanker_cookie}",
                        "X-Forwarded-Proto": "https",
                    },
                    allow_redirects=False,
                )
                assert r_go.status == 302
                assert "no-store" in r_go.headers.get("Cache-Control", "")
                assert r_go.headers.get("Referrer-Policy") == "no-referrer"
                loc = urlsplit(r_go.headers["Location"])
                assert loc.scheme == "https" and loc.netloc == "appa.example.test" and loc.path == "/_clanker_sso"
                ticket_a = parse_qs(loc.query)["ticket"][0]

                # Wrong-host attempt burns the ticket and fails with 403!
                r_wrong_host = await client.get(
                    f"/_clanker_sso?ticket={ticket_a}",
                    headers={"Host": "appb.example.test", "X-Forwarded-Proto": "https"},
                    allow_redirects=False,
                )
                assert r_wrong_host.status == 403
                # Even presenting the burned ticket on the right host now fails!
                r_burned = await client.get(
                    f"/_clanker_sso?ticket={ticket_a}",
                    headers={"Host": "appa.example.test", "X-Forwarded-Proto": "https"},
                    allow_redirects=False,
                )
                assert r_burned.status == 403

                # Mint a fresh ticket for app-a and redeem cleanly.
                r_go2 = await client.get(
                    "/go/app-a?next=%2Fchat%2F99",
                    headers={
                        "Host": "clanker.example.test",
                        "Cookie": f"clanker_session={clanker_cookie}",
                        "X-Forwarded-Proto": "https",
                    },
                    allow_redirects=False,
                )
                ticket_a2 = parse_qs(urlsplit(r_go2.headers["Location"]).query)["ticket"][0]
                r_redeem = await client.get(
                    f"/_clanker_sso?ticket={ticket_a2}",
                    headers={"Host": "appa.example.test", "X-Forwarded-Proto": "https"},
                    allow_redirects=False,
                )
                assert r_redeem.status == 302
                assert r_redeem.headers["Location"] == "/chat/99"
                set_cookie_hdr = r_redeem.headers.get("Set-Cookie", "")
                assert "clanker_proxy_session=" in set_cookie_hdr
                assert "HttpOnly" in set_cookie_hdr
                assert "Secure" in set_cookie_hdr
                assert "SameSite=Lax" in set_cookie_hdr
                assert "Domain=" not in set_cookie_hdr  # strictly host-only!
                proxy_cookie_a = set_cookie_hdr.split("clanker_proxy_session=", 1)[1].split(";", 1)[0]

                # Replay of consumed ticket MUST fail with 403!
                r_replay = await client.get(
                    f"/_clanker_sso?ticket={ticket_a2}",
                    headers={"Host": "appa.example.test", "X-Forwarded-Proto": "https"},
                    allow_redirects=False,
                )
                assert r_replay.status == 403

                # ── 3. Cross-vhost & privilege-separation isolation ──
                # App-A proxy cookie MUST NOT work on App-B!
                r_cross = await client.get(
                    "/api/v1/info",
                    headers={
                        "Host": "appb.example.test",
                        "Cookie": f"clanker_proxy_session={proxy_cookie_a}",
                    },
                )
                assert r_cross.status == 401
                assert hits_b["count"] == 0

                # App-A proxy cookie MUST NOT authenticate to Clanker primary dashboard/API!
                r_priv = await client.get(
                    "/api/status",
                    headers={
                        "Host": "clanker.example.test",
                        "Cookie": f"clanker_proxy_session={proxy_cookie_a}",
                    },
                )
                assert r_priv.status == 401
                r_priv_as_sess = await client.get(
                    "/api/status",
                    headers={
                        "Host": "clanker.example.test",
                        "Cookie": f"clanker_session={proxy_cookie_a}",
                    },
                )
                assert r_priv_as_sess.status == 401

                # ── 4. Authenticated HTTP proxy + anti-spoof + header/cookie/Location rewrite ──
                r_ok = await client.get(
                    "/api/test?x=1",
                    headers={
                        "Host": "appa.example.test",
                        "Origin": "https://appa.example.test",
                        "Referer": "https://appa.example.test/page",
                        "X-Forwarded-Proto": "https",
                        "X-Forwarded-Email": "attacker@evil.test",
                        "X-Forwarded-Role": "admin",
                        "Tailscale-User-Login": "spoofed@evil.test",
                        "Cookie": (
                            f"clanker_proxy_session={proxy_cookie_a}; "
                            f"clanker_session={clanker_cookie}; "
                            'owui_sso="quoted==val"; auth=pentagi-jwt'
                        ),
                    },
                )
                assert r_ok.status == 200
                payload = await r_ok.json()
                assert payload["upstream"] == "app-a"
                assert payload["path"] == "/api/test?x=1"
                assert payload["host"] == f"127.0.0.1:{up_a.port}"
                assert payload["origin"] == url_a
                assert payload["referer"] == f"{url_a}/page"
                assert payload["xff_email"] == ""
                assert payload["xff_role"] == ""
                assert payload["ts_login"] == ""
                assert "clanker_proxy_session" not in payload["cookie"]
                assert "clanker_session" not in payload["cookie"]
                assert 'owui_sso="quoted==val"' in payload["cookie"]
                assert "auth=pentagi-jwt" in payload["cookie"]
                # Response ACAO rewritten back to public origin & Set-Cookie Domain stripped:
                assert r_ok.headers.get("Access-Control-Allow-Origin") == "https://appa.example.test"
                up_sc = r_ok.headers.get("Set-Cookie", "")
                assert "up_tok=app-a-secret" in up_sc
                assert "Path=/api/v1" in up_sc
                assert "Domain=" not in up_sc

                # Upstream Location redirects (both upstream origin and extra_upstream_origins) rewrite to WAN vhost!
                r_loc1 = await client.get(
                    "/redir",
                    headers={
                        "Host": "appa.example.test",
                        "X-Forwarded-Proto": "https",
                        "Cookie": f"clanker_proxy_session={proxy_cookie_a}",
                    },
                    allow_redirects=False,
                )
                assert r_loc1.status == 302
                assert r_loc1.headers["Location"] == "https://appa.example.test/after-redir?ok=1"

                r_loc2 = await client.get(
                    "/redir?to=https%3A%2F%2Fappb-internal.example.test%2Fflows%2F7",
                    headers={
                        "Host": "appa.example.test",
                        "X-Forwarded-Proto": "https",
                        "Cookie": f"clanker_proxy_session={proxy_cookie_a}",
                    },
                    allow_redirects=False,
                )
                assert r_loc2.status == 302
                assert r_loc2.headers["Location"] == "https://appb.example.test/flows/7"

                # ── 5. Large streaming upload (>1 MiB, bypasses client_max_size) ──
                big_blob = b"A" * (1_500_000)
                r_big = await client.post(
                    "/upload",
                    headers={
                        "Host": "appa.example.test",
                        "X-Forwarded-Proto": "https",
                        "Cookie": f"clanker_proxy_session={proxy_cookie_a}",
                    },
                    data=big_blob,
                )
                assert r_big.status == 200
                big_json = await r_big.json()
                assert big_json["body_len"] == 1_500_000
                assert big_json["content_length"] == "1500000"
                assert big_json["transfer_encoding"] == ""

                # ── 6. SSE streaming (text/event-stream) ──
                r_sse = await client.get(
                    "/sse",
                    headers={
                        "Host": "appa.example.test",
                        "X-Forwarded-Proto": "https",
                        "Cookie": f"clanker_proxy_session={proxy_cookie_a}",
                    },
                )
                assert r_sse.status == 200
                assert r_sse.headers.get("X-Accel-Buffering") == "no"
                sse_text = await r_sse.text()
                assert "data: chunk-0" in sse_text and "data: chunk-2" in sse_text

                # ── 7. Bidirectional WebSocket proxying + Sec-WebSocket-Protocol preservation ──
                # Also verify preserve_host=True on app-b.
                r_go_b = await client.get(
                    "/go/app-b",
                    headers={
                        "Host": "clanker.example.test",
                        "Cookie": f"clanker_session={clanker_cookie}",
                        "X-Forwarded-Proto": "https",
                    },
                    allow_redirects=False,
                )
                ticket_b = parse_qs(urlsplit(r_go_b.headers["Location"]).query)["ticket"][0]
                r_red_b = await client.get(
                    f"/_clanker_sso?ticket={ticket_b}",
                    headers={"Host": "appb.example.test", "X-Forwarded-Proto": "https"},
                    allow_redirects=False,
                )
                proxy_cookie_b = r_red_b.headers["Set-Cookie"].split("clanker_proxy_session=", 1)[1].split(";", 1)[0]

                async with client.ws_connect(
                    "/ws",
                    headers={
                        "Host": "appb.example.test",
                        "Origin": "https://appb.example.test",
                        "X-Forwarded-Proto": "https",
                        "X-Forwarded-Email": "spoof@evil.test",
                        "Cookie": f"clanker_proxy_session={proxy_cookie_b}; auth=pentagi-ws-cookie",
                    },
                    protocols=("graphql-transport-ws",),
                ) as ws:
                    assert ws.protocol == "graphql-transport-ws"
                    hello = await ws.receive_json()
                    assert hello["connected"] == "app-b"
                    assert hello["protocol"] == "graphql-transport-ws"
                    assert hello["origin"] == "https://appb.example.test"
                    assert hello["xff_email"] == ""
                    assert "clanker_proxy_session" not in hello["cookie"]
                    assert "auth=pentagi-ws-cookie" in hello["cookie"]

                    await ws.send_str("ping-text")
                    assert await ws.receive_str() == "echo:ping-text"
                    await ws.send_bytes(b"\x01\x02\x03")
                    assert await ws.receive_bytes() == b"bin:\x01\x02\x03"

                # ── 8. Clanker /auth/logout immediately revokes proxy cookies ──
                r_out = await client.get(
                    "/auth/logout",
                    headers={
                        "Host": "clanker.example.test",
                        "Cookie": f"clanker_session={clanker_cookie}",
                    },
                    allow_redirects=False,
                )
                assert r_out.status == 302
                r_after_logout = await client.get(
                    "/api/test",
                    headers={
                        "Host": "appa.example.test",
                        "Cookie": f"clanker_proxy_session={proxy_cookie_a}",
                    },
                )
                assert r_after_logout.status == 401
        finally:
            await up_a.close()
            await up_b.close()

    asyncio.run(_run())


def test_login_preserves_safe_go_next_and_blocks_external_next(monkeypatch):
    _reset_vhost_state()
    if "vuser" not in webauth.list_users():
        webauth.add_user("vuser", "longpassword123")
        sec = webauth._load()["vuser"]["totp_secret"]
        webauth.activate_totp("vuser", webauth.totp(sec))
    else:
        sec = webauth._load()["vuser"]["totp_secret"]

    async def _run():
        monkeypatch.setenv("CLANKER_BASE_URL", "https://clanker.example.test")
        monkeypatch.setenv("CLANKER_VHOST_PROXIES", json.dumps([
            {"slug": "openwebui", "host": "openwebui.example.test", "upstream": "http://127.0.0.1:9001"},
        ]))
        clanker_server = TestServer(_make_clanker_app())
        async with TestClient(clanker_server) as client:
            # GET /auth/login embeds safe /go/<slug> next, drops external URLs.
            r1 = await client.get("/auth/login?next=%2Fgo%2Fopenwebui%3Fnext%3D%252Fc%252F1")
            t1 = await r1.text()
            assert 'name="next" value="/go/openwebui?next=%2Fc%2F1"' in t1

            r_evil = await client.get("/auth/login?next=https%3A%2F%2Fevil.example")
            t_evil = await r_evil.text()
            assert 'name="next"' not in t_evil

            # POST /auth/login with valid 3-factor auth redirects to safe /go/openwebui.
            r_ok = await client.post(
                "/auth/login",
                data={
                    "username": "vuser",
                    "password": "longpassword123",
                    "code": webauth.totp(sec),
                    "next": "/go/openwebui?next=%2Fc%2F1",
                },
                allow_redirects=False,
            )
            assert r_ok.status == 302
            loc_ok = urlsplit(r_ok.headers["Location"])
            assert loc_ok.path == "/go/openwebui"
            assert parse_qs(loc_ok.query)["next"] == ["/c/1"]

            # POST /auth/login with evil next redirects safely to "/".
            r_safe = await client.post(
                "/auth/login",
                data={
                    "username": "vuser",
                    "password": "longpassword123",
                    "code": webauth.totp(sec),
                    "next": "https://evil.example/phish",
                },
                allow_redirects=False,
            )
            assert r_safe.status == 302
            assert r_safe.headers["Location"] == "/"

    asyncio.run(_run())


def test_go_subpath_gpu_control_login_sso_and_open_redirect_e2e(monkeypatch):
    """End-to-end test: bookmarked /go/openwebui?next=/gpu-control through 3FA login,
    single-use SSO ticket redemption, vhost cookie issuance, and proxied /gpu-control HTML/API;
    plus unauthenticated redirect vs fail-closed 401 and open-redirect rejection."""
    _reset_vhost_state()
    if "vuser" not in webauth.list_users():
        webauth.add_user("vuser", "longpassword123")
        sec = webauth._load()["vuser"]["totp_secret"]
        webauth.activate_totp("vuser", webauth.totp(sec))
    else:
        sec = webauth._load()["vuser"]["totp_secret"]

    async def _run():
        hits = {"count": 0}
        up_app = web.Application()

        async def h_gpu_html(req):
            hits["count"] += 1
            return web.Response(
                text="<!doctype html><title>GPU Console</title>",
                content_type="text/html",
            )

        async def h_gpu_status(req):
            hits["count"] += 1
            return web.json_response({"ok": True, "path": req.raw_path})

        up_app.router.add_get("/gpu-control", h_gpu_html)
        up_app.router.add_get("/gpu-control/", h_gpu_html)
        up_app.router.add_get("/gpu-control/api/status", h_gpu_status)
        up_server = TestServer(up_app)
        await up_server.start_server()

        try:
            monkeypatch.setenv("CLANKER_BASE_URL", "https://clanker.example.test")
            monkeypatch.setenv("CLANKER_VHOST_PROXIES", json.dumps([
                {
                    "slug": "openwebui",
                    "label": "Open WebUI",
                    "host": "openwebui.example.test",
                    "upstream": f"http://127.0.0.1:{up_server.port}",
                },
            ]))
            monkeypatch.setenv("CLANKER_NAV_LINKS", json.dumps([
                {
                    "label": "GPU Control",
                    "icon": "⚡",
                    "href": "/go/openwebui?next=/gpu-control",
                    "new_tab": True,
                },
            ]))

            clanker_server = TestServer(_make_clanker_app())
            async with TestClient(clanker_server) as client:
                # 1. Unauthenticated browser on vhost /gpu-control and /gpu-control/ redirects to Clanker /go/openwebui?next=...
                for sub in ("/gpu-control", "/gpu-control/"):
                    r_br = await client.get(
                        sub,
                        headers={
                            "Host": "openwebui.example.test",
                            "Accept": "text/html,application/xhtml+xml",
                            "X-Forwarded-Proto": "https",
                        },
                        allow_redirects=False,
                    )
                    assert r_br.status == 302
                    loc_br = urlsplit(r_br.headers["Location"])
                    assert (loc_br.scheme, loc_br.netloc, loc_br.path) == (
                        "https", "clanker.example.test", "/go/openwebui"
                    )
                    assert parse_qs(loc_br.query)["next"] == [sub]

                # 2. Unauthenticated API (/gpu-control/api/status even with Accept: text/html) and non-HTML /gpu-control stay 401!
                r_api_html = await client.get(
                    "/gpu-control/api/status",
                    headers={"Host": "openwebui.example.test", "Accept": "text/html"},
                    allow_redirects=False,
                )
                assert r_api_html.status == 401
                r_page_json = await client.get(
                    "/gpu-control",
                    headers={"Host": "openwebui.example.test", "Accept": "application/json"},
                    allow_redirects=False,
                )
                assert r_page_json.status == 401
                assert hits["count"] == 0

                # 3. Unauthenticated bookmarked /go/openwebui?next=/gpu-control redirects to /auth/login preserving next.
                r_un = await client.get(
                    "/go/openwebui?next=/gpu-control",
                    headers={"Host": "clanker.example.test", "X-Forwarded-Proto": "https"},
                    allow_redirects=False,
                )
                assert r_un.status == 302
                loc_un = urlsplit(r_un.headers["Location"])
                assert loc_un.path == "/auth/login"
                assert parse_qs(loc_un.query)["next"] == ["/go/openwebui?next=%2Fgpu-control"]

                # 4. GET /auth/login renders hidden next input; POST /auth/login with 3FA redirects back to /go/openwebui?next=%2Fgpu-control.
                r_form = await client.get(r_un.headers["Location"], headers={"Host": "clanker.example.test"})
                assert r_form.status == 200
                assert 'name="next" value="/go/openwebui?next=%2Fgpu-control"' in await r_form.text()

                r_post = await client.post(
                    "/auth/login",
                    headers={"Host": "clanker.example.test", "X-Forwarded-Proto": "https"},
                    data={
                        "username": "vuser",
                        "password": "longpassword123",
                        "code": webauth.totp(sec),
                        "next": "/go/openwebui?next=%2Fgpu-control",
                    },
                    allow_redirects=False,
                )
                assert r_post.status == 302
                loc_post = urlsplit(r_post.headers["Location"])
                assert loc_post.path == "/go/openwebui"
                assert parse_qs(loc_post.query)["next"] == ["/gpu-control"]
                clanker_cookie = r_post.headers["Set-Cookie"].split("clanker_session=", 1)[1].split(";", 1)[0]

                # 5. Authenticated /go/openwebui?next=%2Fgpu-control mints SSO ticket -> /_clanker_sso sets cookie & redirects to /gpu-control!
                r_go = await client.get(
                    r_post.headers["Location"],
                    headers={
                        "Host": "clanker.example.test",
                        "Cookie": f"clanker_session={clanker_cookie}",
                        "X-Forwarded-Proto": "https",
                    },
                    allow_redirects=False,
                )
                assert r_go.status == 302
                loc_sso = urlsplit(r_go.headers["Location"])
                assert (loc_sso.scheme, loc_sso.netloc, loc_sso.path) == (
                    "https", "openwebui.example.test", "/_clanker_sso"
                )
                ticket = parse_qs(loc_sso.query)["ticket"][0]

                r_redeem = await client.get(
                    f"/_clanker_sso?ticket={ticket}",
                    headers={"Host": "openwebui.example.test", "X-Forwarded-Proto": "https"},
                    allow_redirects=False,
                )
                assert r_redeem.status == 302
                assert r_redeem.headers["Location"] == "/gpu-control"
                sc = r_redeem.headers["Set-Cookie"]
                assert "clanker_proxy_session=" in sc and "Domain=" not in sc
                proxy_cookie = sc.split("clanker_proxy_session=", 1)[1].split(";", 1)[0]

                # 6. Hitting /gpu-control and /gpu-control/api/status with ONLY clanker_proxy_session returns 200!
                r_page = await client.get(
                    "/gpu-control",
                    headers={
                        "Host": "openwebui.example.test",
                        "Cookie": f"clanker_proxy_session={proxy_cookie}",
                        "X-Forwarded-Proto": "https",
                    },
                )
                assert r_page.status == 200
                assert "text/html" in r_page.headers.get("Content-Type", "")
                assert "GPU Console" in await r_page.text()

                r_stat = await client.get(
                    "/gpu-control/api/status?fast=1",
                    headers={
                        "Host": "openwebui.example.test",
                        "Cookie": f"clanker_proxy_session={proxy_cookie}",
                        "X-Forwarded-Proto": "https",
                    },
                )
                assert r_stat.status == 200
                assert (await r_stat.json())["ok"] is True

                # 7. Open-redirect payloads on /go/openwebui?next=... collapse safely to "/".
                for evil_next in (
                    "https://evil.example/gpu-control",
                    "//evil.example/gpu-control",
                    "/\\evil.example/gpu-control",
                    "/\t/evil.example",
                ):
                    r_eg = await client.get(
                        "/go/openwebui",
                        params={"next": evil_next},
                        headers={
                            "Host": "clanker.example.test",
                            "Cookie": f"clanker_session={clanker_cookie}",
                            "X-Forwarded-Proto": "https",
                        },
                        allow_redirects=False,
                    )
                    assert r_eg.status == 302
                    et = parse_qs(urlsplit(r_eg.headers["Location"]).query)["ticket"][0]
                    r_er = await client.get(
                        f"/_clanker_sso?ticket={et}",
                        headers={"Host": "openwebui.example.test", "X-Forwarded-Proto": "https"},
                        allow_redirects=False,
                    )
                    assert r_er.status == 302
                    assert r_er.headers["Location"] == "/"
        finally:
            await up_server.close()

    asyncio.run(_run())


def test_extra_upstream_headers_file_expansion_antispoof_and_streaming(monkeypatch, tmp_path):
    """Verify extra_upstream_headers (literal + file: expansion + rotation),
    extra_upstream_headers_file JSON loading, anti-spoofing on HTTP & WS (even
    fail-closed when a secret file is missing), and 256 KiB streaming uploads/downloads."""
    _reset_vhost_state()

    secret_file = tmp_path / "lan_proxy_secret"
    secret_file.write_text("s3cr3t-token-v1\n", encoding="utf-8")
    os.chmod(secret_file, 0o600)

    missing_file = tmp_path / "does_not_exist"

    headers_json = tmp_path / "extra_headers.json"
    headers_json.write_text(
        json.dumps({
            "X-From-Json": "json-literal-val",
            "Host": "disallowed.example.test",
            "Cookie": "disallowed=1",
            "Bad Header": "nope",
        }),
        encoding="utf-8",
    )
    os.chmod(headers_json, 0o600)

    async def _run():
        up_app = web.Application(client_max_size=10 * 1024 * 1024)

        async def h_inspect(req):
            body = await req.read()
            return web.json_response({
                "lan_proxy": req.headers.getall("X-Clanker-Lan-Proxy", []),
                "missing_hdr": req.headers.getall("X-Missing-Secret", []),
                "from_json": req.headers.getall("X-From-Json", []),
                "literal_hdr": req.headers.getall("X-Proxy-Mode", []),
                "content_length": req.headers.get("Content-Length", ""),
                "transfer_encoding": req.headers.get("Transfer-Encoding", ""),
                "body_len": len(body),
            })

        async def h_download(req):
            payload = b"B" * (1_300_000)
            resp = web.StreamResponse(
                status=200,
                headers={"Content-Length": str(len(payload)), "Content-Type": "application/octet-stream"},
            )
            await resp.prepare(req)
            await resp.write(payload)
            await resp.write_eof()
            return resp

        async def h_ws(req):
            ws = web.WebSocketResponse()
            await ws.prepare(req)
            await ws.send_json({
                "lan_proxy": req.headers.getall("X-Clanker-Lan-Proxy", []),
                "missing_hdr": req.headers.getall("X-Missing-Secret", []),
                "from_json": req.headers.getall("X-From-Json", []),
            })
            await ws.close()
            return ws

        up_app.router.add_get("/ws", h_ws)
        up_app.router.add_get("/download", h_download)
        up_app.router.add_route("*", "/{tail:.*}", h_inspect)
        up_server = TestServer(up_app)
        await up_server.start_server()

        try:
            monkeypatch.setenv("CLANKER_BASE_URL", "https://clanker.example.test")
            monkeypatch.setenv("CLANKER_VHOST_PROXIES", json.dumps([
                {
                    "slug": "lanapp",
                    "label": "LAN App",
                    "host": "lanapp.example.test",
                    "upstream": f"http://127.0.0.1:{up_server.port}",
                    "extra_upstream_headers": {
                        "X-Clanker-Lan-Proxy": f"file:{secret_file}",
                        "X-Missing-Secret": f"file:{missing_file}",
                        "X-Proxy-Mode": "direct-bridge",
                        "Transfer-Encoding": "chunked",
                    },
                    "extra_upstream_headers_file": str(headers_json),
                },
            ]))

            clanker_server = TestServer(_make_clanker_app())
            async with TestClient(clanker_server) as client:
                proxy_cookie = vhost_proxy.sign_proxy_cookie(
                    serve.COOKIE_SECRET, "lanapp", "lanapp.example.test", "alice"
                )

                # 1. Spoofed headers (mixed-case) are stripped and replaced by file: secret;
                #    missing file: secret fails closed (spoof stripped, nothing sent).
                r1 = await client.get(
                    "/health",
                    headers={
                        "Host": "lanapp.example.test",
                        "X-Forwarded-Proto": "https",
                        "Cookie": f"clanker_proxy_session={proxy_cookie}",
                        "x-clanker-lan-proxy": "attacker-spoof",
                        "X-Missing-Secret": "attacker-bypass",
                        "x-from-json": "attacker-json-spoof",
                    },
                )
                assert r1.status == 200
                j1 = await r1.json()
                assert j1["lan_proxy"] == ["s3cr3t-token-v1"]
                assert j1["missing_hdr"] == []
                assert j1["from_json"] == ["json-literal-val"]
                assert j1["literal_hdr"] == ["direct-bridge"]

                # 2. Secret rotation on disk takes effect immediately at call time (repo law 9).
                secret_file.write_text("s3cr3t-token-v2\r\n", encoding="utf-8")
                r2 = await client.get(
                    "/health",
                    headers={
                        "Host": "lanapp.example.test",
                        "X-Forwarded-Proto": "https",
                        "Cookie": f"clanker_proxy_session={proxy_cookie}",
                    },
                )
                assert r2.status == 200
                assert (await r2.json())["lan_proxy"] == ["s3cr3t-token-v2"]

                # 3. Control chars inside secret file fail closed and still strip client spoof.
                secret_file.write_text("bad\r\nInjected: 1", encoding="utf-8")
                r_bad = await client.get(
                    "/health",
                    headers={
                        "Host": "lanapp.example.test",
                        "X-Forwarded-Proto": "https",
                        "Cookie": f"clanker_proxy_session={proxy_cookie}",
                        "X-Clanker-Lan-Proxy": "attacker-fallback",
                    },
                )
                assert r_bad.status == 200
                assert (await r_bad.json())["lan_proxy"] == []

                # Restore valid secret for WS + large streaming tests.
                secret_file.write_text("s3cr3t-token-v3\n", encoding="utf-8")

                # 4. WebSocket upgrade also strips spoofed copies and injects file: secret.
                async with client.ws_connect(
                    "/ws",
                    headers={
                        "Host": "lanapp.example.test",
                        "X-Forwarded-Proto": "https",
                        "Cookie": f"clanker_proxy_session={proxy_cookie}",
                        "X-Clanker-Lan-Proxy": "ws-attacker-spoof",
                        "X-Missing-Secret": "ws-attacker-bypass",
                    },
                ) as ws:
                    ws_hello = await ws.receive_json()
                    assert ws_hello["lan_proxy"] == ["s3cr3t-token-v3"]
                    assert ws_hello["missing_hdr"] == []
                    assert ws_hello["from_json"] == ["json-literal-val"]

                # 5. Large upload (>1 MiB) streams with exact Content-Length (no chunking)
                #    and large response (>1 MiB) streams intact at 256 KiB chunks.
                up_blob = b"Z" * 1_600_000
                r_up = await client.post(
                    "/upload",
                    headers={
                        "Host": "lanapp.example.test",
                        "X-Forwarded-Proto": "https",
                        "Cookie": f"clanker_proxy_session={proxy_cookie}",
                    },
                    data=up_blob,
                )
                assert r_up.status == 200
                j_up = await r_up.json()
                assert j_up["body_len"] == 1_600_000
                assert j_up["content_length"] == "1600000"
                assert j_up["transfer_encoding"] == ""
                assert j_up["lan_proxy"] == ["s3cr3t-token-v3"]

                r_dl = await client.get(
                    "/download",
                    headers={
                        "Host": "lanapp.example.test",
                        "X-Forwarded-Proto": "https",
                        "Cookie": f"clanker_proxy_session={proxy_cookie}",
                    },
                )
                assert r_dl.status == 200
                dl_bytes = await r_dl.read()
                assert len(dl_bytes) == 1_300_000
                assert dl_bytes == b"B" * 1_300_000
        finally:
            await up_server.close()

    asyncio.run(_run())


def test_vhost_config_cache_hits_and_live_reloads(monkeypatch):
    """load_vhost_proxies / match_vhost / find_by_slug cache parsed env config and
    invalidate immediately when CLANKER_VHOST_PROXIES or CLANKER_BASE_URL changes."""
    vhost_proxy._VHOST_CACHE_KEY = None
    parse_calls = {"n": 0}
    orig_parse = vhost_proxy._parse_vhost_proxies

    def _counting_parse(raw):
        parse_calls["n"] += 1
        return orig_parse(raw)

    monkeypatch.setattr(vhost_proxy, "_parse_vhost_proxies", _counting_parse)
    monkeypatch.setenv("CLANKER_BASE_URL", "https://clanker.example.test")
    monkeypatch.setenv("CLANKER_VHOST_PROXIES", json.dumps([
        {"slug": "app1", "host": "app1.example.test", "upstream": "http://127.0.0.1:9101"},
        {"slug": "app2", "host": "app2.example.test", "upstream": "http://127.0.0.1:9102"},
    ]))

    assert len(vhost_proxy.load_vhost_proxies()) == 2
    assert vhost_proxy.match_vhost("app1.example.test:443")["slug"] == "app1"
    assert vhost_proxy.find_by_slug("app2")["host"] == "app2.example.test"
    assert vhost_proxy.match_vhost("unknown.example.test") is None
    assert parse_calls["n"] == 1  # single parse served all 4 lookups

    # Mutating returned list does not corrupt cache
    lst = vhost_proxy.load_vhost_proxies()
    lst.clear()
    assert len(vhost_proxy.load_vhost_proxies()) == 2
    assert parse_calls["n"] == 1

    # Changing CLANKER_VHOST_PROXIES live-reloads immediately
    monkeypatch.setenv("CLANKER_VHOST_PROXIES", json.dumps([
        {"slug": "app3", "host": "app3.example.test", "upstream": "http://127.0.0.1:9103"},
    ]))
    assert vhost_proxy.match_vhost("app3.example.test")["slug"] == "app3"
    assert vhost_proxy.match_vhost("app1.example.test") is None
    assert parse_calls["n"] == 2

    # Changing CLANKER_BASE_URL to collide with app3 invalidates & rejects it
    monkeypatch.setenv("CLANKER_BASE_URL", "https://app3.example.test")
    assert vhost_proxy.match_vhost("app3.example.test") is None
    assert parse_calls["n"] == 3


def test_secret_file_headers_cache_invalidation_and_subkey_cache(tmp_path, monkeypatch):
    """file: secret reads & extra_upstream_headers_file JSON cache by (mtime_ns, size, ino)
    and immediately reflect rotations/deletions; _subkey caches up to _SUBKEY_CACHE_MAX."""
    vhost_proxy._SECRET_FILE_CACHE.clear()
    vhost_proxy._HEADERS_JSON_CACHE.clear()
    vhost_proxy._SUBKEY_CACHE.clear()

    secret_file = tmp_path / "tok"
    secret_file.write_text("alpha-1\n", encoding="utf-8")
    headers_file = tmp_path / "hdrs.json"
    headers_file.write_text(json.dumps({"X-Extra": "v1"}), encoding="utf-8")

    cfg = {
        "slug": "cached-app",
        "extra_upstream_headers": {"X-Tok": f"file:{secret_file}"},
        "extra_upstream_headers_file": str(headers_file),
    }

    opened = []
    real_open = open

    def _counting_open(path, *args, **kwargs):
        if str(path) in (str(secret_file), str(headers_file)):
            opened.append(str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", _counting_open)

    # First call reads both files
    strip1, res1 = vhost_proxy._resolve_extra_upstream_headers(cfg)
    assert strip1 == {"x-tok", "x-extra"}
    assert res1 == {"X-Tok": "alpha-1", "X-Extra": "v1"}
    assert sorted(opened) == sorted([str(secret_file), str(headers_file)])

    # Second call hits cache: ZERO file opens!
    opened.clear()
    strip2, res2 = vhost_proxy._resolve_extra_upstream_headers(cfg)
    assert res2 == {"X-Tok": "alpha-1", "X-Extra": "v1"}
    assert opened == []

    # Rotate secret file with updated mtime -> ONLY secret_file re-opened
    with real_open(secret_file, "w", encoding="utf-8") as fh:
        fh.write("alpha-2\n")
    st = os.stat(secret_file)
    os.utime(secret_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    strip3, res3 = vhost_proxy._resolve_extra_upstream_headers(cfg)
    assert res3 == {"X-Tok": "alpha-2", "X-Extra": "v1"}
    assert opened == [str(secret_file)]

    # Rotate headers JSON file -> ONLY headers_file re-opened
    opened.clear()
    with real_open(headers_file, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"X-Extra": "v2"}))
    st2 = os.stat(headers_file)
    os.utime(headers_file, ns=(st2.st_atime_ns, st2.st_mtime_ns + 1_000_000_000))
    strip4, res4 = vhost_proxy._resolve_extra_upstream_headers(cfg)
    assert res4 == {"X-Tok": "alpha-2", "X-Extra": "v2"}
    assert opened == [str(headers_file)]

    # Removing secret file evicts cache and fails closed while keeping strip_lower
    secret_file.unlink()
    strip5, res5 = vhost_proxy._resolve_extra_upstream_headers(cfg)
    assert "x-tok" in strip5
    assert "X-Tok" not in res5
    assert str(secret_file) not in vhost_proxy._SECRET_FILE_CACHE

    # _subkey caches digest and stays bounded to _SUBKEY_CACHE_MAX
    d1 = vhost_proxy._subkey("sec-a", "clanker-vhost-cookie-v1")
    d2 = vhost_proxy._subkey("sec-a", "clanker-vhost-cookie-v1")
    assert d1 == d2 and len(d1) == 32
    assert ("sec-a", "clanker-vhost-cookie-v1") in vhost_proxy._SUBKEY_CACHE
    for i in range(vhost_proxy._SUBKEY_CACHE_MAX + 20):
        vhost_proxy._subkey(f"sec-{i}", "clanker-vhost-cookie-v1")
    assert len(vhost_proxy._SUBKEY_CACHE) <= vhost_proxy._SUBKEY_CACHE_MAX


def test_proxy_http_skips_load_vhost_proxies_without_location(monkeypatch):
    """_proxy_http avoids calling load_vhost_proxies unless upstream sends a Location header."""
    _reset_vhost_state()

    async def _run():
        up_app = web.Application()

        async def h_ok(req):
            return web.json_response({"ok": True})

        async def h_redir(req):
            raise web.HTTPFound(f"http://{req.host}/dest")

        up_app.router.add_get("/ok", h_ok)
        up_app.router.add_get("/redir", h_redir)
        up_server = TestServer(up_app)
        await up_server.start_server()

        try:
            monkeypatch.setenv("CLANKER_BASE_URL", "https://clanker.example.test")
            monkeypatch.setenv("CLANKER_VHOST_PROXIES", json.dumps([
                {"slug": "fast", "host": "fast.example.test", "upstream": f"http://127.0.0.1:{up_server.port}"},
            ]))

            load_calls = {"n": 0}
            orig_load = vhost_proxy.load_vhost_proxies

            def _counting_load():
                load_calls["n"] += 1
                return orig_load()

            monkeypatch.setattr(vhost_proxy, "load_vhost_proxies", _counting_load)

            clanker_server = TestServer(_make_clanker_app())
            async with TestClient(clanker_server) as client:
                cookie = vhost_proxy.sign_proxy_cookie(
                    serve.COOKIE_SECRET, "fast", "fast.example.test", "alice"
                )
                r1 = await client.get(
                    "/ok",
                    headers={
                        "Host": "fast.example.test",
                        "X-Forwarded-Proto": "https",
                        "Cookie": f"clanker_proxy_session={cookie}",
                    },
                )
                assert r1.status == 200
                assert load_calls["n"] == 0

                r2 = await client.get(
                    "/redir",
                    headers={
                        "Host": "fast.example.test",
                        "X-Forwarded-Proto": "https",
                        "Cookie": f"clanker_proxy_session={cookie}",
                    },
                    allow_redirects=False,
                )
                assert r2.status == 302
                assert r2.headers["Location"] == "https://fast.example.test/dest"
                assert load_calls["n"] == 1
        finally:
            await up_server.close()

    asyncio.run(_run())


def test_allowed_users_limit_a_vhost_and_forwarded_headers_are_removed(monkeypatch):
    """`allowed_users`: a second Clanker user with a real 3FA login gets no ticket for the limited vhost, and neither
    its cookie of a different vhost nor a valid cookie of the limited one opens it. The upstream sees no request."""
    _reset_vhost_state()
    for name in ("owner", "guest"):
        webauth.add_user(name, "longpassword123", force=True)
        webauth.activate_totp(name, webauth.totp(webauth._load()[name]["totp_secret"]))
    limited, clanker = "limited.example.test", "clanker.example.test"

    def config(**more):
        monkeypatch.setenv("CLANKER_VHOST_PROXIES", json.dumps([
            {"slug": "limited", "host": limited, "upstream": upstream, **more},
            {"slug": "shared", "host": "shared.example.test", "upstream": upstream},
        ]))

    async def _run():
        nonlocal upstream
        seen = []

        async def h_any(req):
            seen.append(req.headers.copy())
            return web.json_response({"ok": True})

        up_app = web.Application()
        up_app.router.add_route("*", "/{path:.*}", h_any)
        up_server = TestServer(up_app)
        await up_server.start_server()
        upstream = f"http://127.0.0.1:{up_server.port}"
        monkeypatch.setenv("CLANKER_BASE_URL", f"https://{clanker}")
        config(allowed_users=["owner"])
        try:
            async with TestClient(TestServer(_make_clanker_app()), cookie_jar=aiohttp.DummyCookieJar()) as client:
                async def get(host, path, cookie="", **headers):
                    return await client.get(path, headers={"Host": host, "Cookie": cookie, **headers}, allow_redirects=False)

                async def login(name):
                    r = await client.post("/auth/login", headers={"Host": clanker}, allow_redirects=False, data={
                        "username": name, "password": "longpassword123",
                        "code": webauth.totp(webauth._load()[name]["totp_secret"])})
                    return "clanker_session=" + r.cookies["clanker_session"].value

                async def open_vhost(session, slug, host):
                    to = urlsplit((await get(clanker, f"/go/{slug}", session)).headers["Location"])
                    r = await get(host, f"{to.path}?{to.query}")
                    return "clanker_proxy_session=" + r.cookies["clanker_proxy_session"].value

                owner, guest = await login("owner"), await login("guest")

                # The guest has a valid login and may open the other vhost, but gets no ticket for the limited one.
                r = await get(clanker, "/go/limited", guest)
                assert r.status == 403 and "Location" not in r.headers and not vhost_proxy._SSO_TICKETS
                shared = await open_vhost(guest, "shared", "shared.example.test")
                assert (await get("shared.example.test", "/api/x", shared)).status == 200
                seen.clear()
                assert (await get(limited, "/api/x", shared)).status == 401
                forged = "clanker_proxy_session=" + vhost_proxy.sign_proxy_cookie(
                    serve._cookie_secret(), "limited", limited, "guest")
                assert (await get(limited, "/api/x", forged)).status == 403
                assert (await get(limited, "/", forged, Accept="text/html")).status == 403
                assert (await get(limited, "/ws", forged, Upgrade="websocket", Connection="Upgrade")).status == 403
                assert not seen

                # The owner gets in. The upstream sees no identity or forwarded header of the client.
                mine = await open_vhost(owner, "limited", limited)
                r = await get(limited, "/api/x", mine, **{
                    "Forwarded": "for=evil", "X-Forwarded-Host": "evil.test", "X-Forwarded-Proto": "evil",
                    "X-Forwarded-Port": "evil", "X-Forwarded-Prefix": "evil", "Tailscale-User-Login": "evil@evil.test"})
                assert r.status == 200 and len(seen) == 1
                assert "evil" not in str(seen[0])
                assert seen[0]["X-Forwarded-Host"] == limited

                # The list is read for each request, and a list that is not correct allows nobody.
                for wrong in ([], "owner", None, [1]):
                    config(allowed_users=wrong)
                    assert (await get(limited, "/api/x", mine)).status == 403, wrong
                    assert (await get(clanker, "/go/limited", owner)).status == 403, wrong
                assert len(seen) == 1
        finally:
            await up_server.close()

    upstream = ""
    asyncio.run(_run())
