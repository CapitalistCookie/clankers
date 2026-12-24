"""Live-socket integration tests: a REAL WebSocket client against the REAL
/ws/view handler (aiohttp test server, tmux stubbed out).

Regression cover for the 2026-08-15 "terminal stops updating" bug, server half:
  - an IDLE pane must still emit frames (heartbeat), else the browser cannot
    distinguish a quiet session from a dead socket — which is what let a
    half-open connection sit "connected" forever showing a frozen pane;
  - the client keepalive must be answered (pong), so liveness is provable
    round-trip;
  - a pane whose target moved must be re-resolved instead of streaming blank
    against the target captured once at connect;
  - a stream that ends must CLOSE the socket, never just stop sending.

tmux is never invoked: list_panes/capture_pane_ansi are monkeypatched. The
handler is mounted on a bare app (auth_middleware is covered in
test_serve_state.py; here we exercise the socket protocol itself).
"""
import asyncio
import json
import os
import sys
import tempfile
import time

import pytest
from aiohttp import ClientSession, web, WSMsgType
from aiohttp.test_utils import TestClient, TestServer

# Import-time isolation dance (see test_serve_state.py): importing serve pulls
# in webauth, which freezes CLANKER_DATA into module constants at import.
_OLD_DATA = os.environ.get("CLANKER_DATA")
os.environ["CLANKER_DATA"] = tempfile.mkdtemp(prefix="clk-servews-test-")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import serve  # noqa: E402
if _OLD_DATA is None:
    os.environ.pop("CLANKER_DATA", None)
else:
    os.environ["CLANKER_DATA"] = _OLD_DATA

SESSION = "wstest"
TARGET = "wstest:0.0"


def _panes(target=TARGET, present=True):
    return [{"session": SESSION, "target": target}] if present else []


async def _collect(ws, want, timeout=6.0, limit=200):
    """Read frames until `want(frame)` is true. Returns (matched, all_frames).
    A closed socket ends the read — the caller asserts on that explicitly."""
    frames = []
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline and len(frames) < limit:
        try:
            msg = await ws.receive(timeout=max(0.05, deadline - loop.time()))
        except asyncio.TimeoutError:
            break
        if msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.CLOSING):
            closed = {"type": "__closed__"}
            frames.append(closed)
            # a close IS an outcome a test may be waiting for — judge it, then stop
            return (closed if want(closed) else None), frames
        if msg.type is not WSMsgType.TEXT:
            continue
        try:
            frame = json.loads(msg.data)
        except ValueError:
            continue
        frames.append(frame)
        if want(frame):
            return frame, frames
    return None, frames


def _run(coro_factory, monkeypatch, hb=0.2, recheck=2, query=""):
    """Boot the handler on a test server and run one client coroutine."""
    monkeypatch.setattr(serve, "VIEW_HEARTBEAT_SECS", hb)
    monkeypatch.setattr(serve, "VIEW_EMPTY_RECHECK", recheck)
    monkeypatch.setattr(serve, "_read_panes", lambda: serve.list_panes())    # never the live tmux
    # An unreachable agy host in the answer of a test before this one makes "is it gone?" unsure for 4 s.
    serve._agy_cache.update(rows=[], usage=[], down=[], at=0.0)

    async def main():
        app = web.Application()
        app.router.add_get("/ws/view/{session}", serve.handle_view)
        server = TestServer(app)
        client = TestClient(server)
        await client.start_server()
        try:
            origin = f"http://{server.host}:{server.port}"
            ws = await client.ws_connect(f"/ws/view/{SESSION}{query}",
                                         headers={"Origin": origin})
            try:
                return await coro_factory(ws)
            finally:
                await ws.close()
        finally:
            await client.close()

    return asyncio.run(main())


def test_idle_pane_still_heartbeats(monkeypatch):
    """The whole point: an unchanging pane must keep proving it is alive."""
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    monkeypatch.setattr(serve, "capture_pane_ansi",
                        lambda target, scrollback=False, **kw: "static pane\n")

    async def scenario(ws):
        first, _ = await _collect(ws, lambda f: f.get("type") == "content")
        assert first and first["data"] == "static pane\n"
        # ...and now nothing ever changes. Two heartbeats prove it is periodic,
        # not a one-off.
        hb1, _ = await _collect(ws, lambda f: f.get("type") == "hb")
        hb2, frames = await _collect(ws, lambda f: f.get("type") == "hb")
        assert hb1 and hb2, f"no periodic heartbeat on an idle pane: {frames}"
        assert all(f.get("type") != "__closed__" for f in frames)
        return True

    assert _run(scenario, monkeypatch) is True


def test_client_ping_is_answered(monkeypatch):
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    monkeypatch.setattr(serve, "capture_pane_ansi",
                        lambda target, scrollback=False, **kw: "x\n")

    async def scenario(ws):
        await ws.send_str(json.dumps({"type": "ping"}))
        pong, frames = await _collect(ws, lambda f: f.get("type") == "pong")
        assert pong, f"keepalive ping went unanswered: {frames}"
        return True

    # heartbeat pushed out of the way so the pong is not merely a stray hb
    assert _run(scenario, monkeypatch, hb=30) is True


def test_content_frames_follow_pane_changes(monkeypatch):
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    state = {"n": 0}

    def capture(target, scrollback=False, **kw):
        state["n"] += 1
        return f"frame {state['n'] // 3}\n"     # changes every few polls

    monkeypatch.setattr(serve, "capture_pane_ansi", capture)

    async def scenario(ws):
        f1, _ = await _collect(ws, lambda f: f.get("type") == "content")
        f2, frames = await _collect(
            ws, lambda f: f.get("type") == "content" and f["data"] != f1["data"])
        assert f1 and f2 and f1["data"] != f2["data"], frames
        return True

    assert _run(scenario, monkeypatch, hb=30) is True


def test_a_page_that_asks_for_lines_gets_only_what_changed(monkeypatch):
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    screen = {"text": "\n".join(f"a long line of the program, number {i}" for i in range(30))}
    monkeypatch.setattr(serve, "capture_pane_ansi", lambda target, scrollback=False, **kw: screen["text"])

    async def scenario(ws):
        full, _ = await _collect(ws, lambda f: f.get("type") == "content")
        assert full["data"] == screen["text"] and "d" not in full
        screen["text"] = screen["text"].split("\n", 1)[1] + "\nnew"
        one, _ = await _collect(ws, lambda f: f.get("type") == "content")
        assert one["d"] == [[1, 29], "new"] and "data" not in one
        await ws.send_str(json.dumps({"type": "rows", "n": 3}))          # another part of the screen: from what this page has
        some, _ = await _collect(ws, lambda f: f.get("type") == "content")
        assert "new" in json.dumps(some)
        screen["text"] = "all\nother"
        other, _ = await _collect(ws, lambda f: f.get("type") == "content" and "other" in json.dumps(f))
        assert other
        return True

    assert _run(scenario, monkeypatch, hb=30, query="?lines=1") is True


def test_moved_target_is_reresolved(monkeypatch):
    """Pane moved (new window/pane index): capture_pane_ansi swallows the error
    and returns "", so without re-resolution the viewer streams blank forever."""
    moved = "wstest:9.9"
    calls = {"n": 0}

    def list_panes():
        # First call is the handler's connect-time resolution -> it captures the
        # STALE target. The pane moves immediately after, so every later lookup
        # reports the new one. Without re-resolution the viewer is stuck on the
        # stale target for the life of the socket.
        calls["n"] += 1
        return _panes(target=TARGET if calls["n"] == 1 else moved)

    monkeypatch.setattr(serve, "list_panes", list_panes)
    monkeypatch.setattr(
        serve, "capture_pane_ansi",
        lambda target, scrollback=False, **kw: (
            "alive on the new target\n" if target == moved else ""))

    async def scenario(ws):
        got, frames = await _collect(
            ws, lambda f: f.get("type") == "content" and "new target" in f.get("data", ""))
        assert got, f"stream never recovered onto the moved pane: {frames}"
        assert calls["n"] > 1, "target was never re-resolved"
        return True

    assert _run(scenario, monkeypatch, hb=30) is True


def test_vanished_session_closes_the_socket(monkeypatch):
    """A stream that cannot continue must CLOSE — the client's only other
    signal is silence, which is exactly the frozen-terminal failure."""
    alive = {"v": True}
    monkeypatch.setattr(serve, "list_panes", lambda: _panes(present=alive["v"]))

    def capture(target, scrollback=False, **kw):
        if alive["v"]:
            return "still here\n"
        return ""                      # pane gone: capture yields nothing

    monkeypatch.setattr(serve, "capture_pane_ansi", capture)

    async def scenario(ws):
        first, _ = await _collect(ws, lambda f: f.get("type") == "content")
        assert first
        alive["v"] = False             # session ends under the viewer
        closed, frames = await _collect(ws, lambda f: f.get("type") == "__closed__")
        assert closed, f"socket stayed open after the session vanished: {frames}"
        assert ws.close_code == serve.WS_GONE == 4404
        assert not [f for f in frames if f.get("type") == "content" and not f["data"]], "its last screen stays"
        return True

    assert _run(scenario, monkeypatch, hb=30) is True


def test_heartbeat_threshold_is_under_the_client_stall_window():
    """Contract between serve.py and lib/web/live.js: the client declares a
    stall after STALL_MS of silence, so the server must heartbeat at least
    twice inside that window or a healthy idle session gets reconnect-looped."""
    web_dir = os.path.join(os.path.dirname(__file__), "..", "lib", "web")
    with open(os.path.join(web_dir, "live.js")) as f:
        js = f.read()
    import re
    m = re.search(r"const STALL_MS = (\d+)", js)
    assert m, "STALL_MS not found in live.js"
    stall_ms = int(m.group(1))
    assert serve.VIEW_HEARTBEAT_SECS * 1000 * 2 < stall_ms, (
        f"heartbeat {serve.VIEW_HEARTBEAT_SECS}s too slow for STALL_MS={stall_ms}")
    # The session list has a second way, /api/status: it takes that one after one missed heartbeat.
    assert serve.VIEW_HEARTBEAT_SECS * 1000 * 1.5 < int(re.search(r"const LIST_STALL_MS = (\d+)", js).group(1))


# ══════════════════════════════════════════════════════════════════════════════
# Verified input (2026-09-10) — the CLIENT -> SERVER direction.
#
# Regression cover for "the terminal streams updates but nothing I type
# arrives": on 2026-09-10 three consecutive healthy sockets on the hyperliquid
# pane carried 148 seconds of the operator's typing into a void, and the box
# logged NOTHING about it — send-keys ran with capture_output=True and its exit
# status thrown away, so a lost keystroke and a delivered one were the same
# event. These tests pin the four properties that make that undiagnosable
# failure impossible: the outcome is checked, reported, survivable, and the one
# tmux state that silently eats input is healed.
# ══════════════════════════════════════════════════════════════════════════════

class _FakeProc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


def _stub_tmux(monkeypatch, in_mode="0", send_rc=0, send_stderr="", raises=None):
    """Replace subprocess.run under serve with a recorder. capture_pane_ansi
    uses check_output, so the content stream is unaffected."""
    calls = []

    def fake_run(argv, **kw):
        calls.append(list(argv))
        if "display" in argv:
            return _FakeProc(0, in_mode, "")
        if "-X" in argv:                      # copy-mode cancel
            return _FakeProc(0, "", "")
        if raises is not None:
            raise raises
        return _FakeProc(send_rc, "", send_stderr)

    monkeypatch.setattr(serve.subprocess, "run", fake_run)
    return calls


def _sends(calls):
    return [c for c in calls if "send-keys" in c and "-X" not in c]


def test_meta_advertises_the_ack_protocol(monkeypatch):
    """A client must be able to TELL whether this server confirms delivery —
    assuming receipts against an older server would fail every send on timeout."""
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    monkeypatch.setattr(serve, "capture_pane_ansi",
                        lambda target, scrollback=False, **kw: "x\n")

    async def scenario(ws):
        meta, frames = await _collect(ws, lambda f: f.get("type") == "meta")
        assert meta, frames
        assert meta.get("ack") is True, f"ack support not advertised: {meta}"
        return True

    assert _run(scenario, monkeypatch, hb=30) is True


def test_input_is_delivered_and_acked(monkeypatch):
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    monkeypatch.setattr(serve, "capture_pane_ansi",
                        lambda target, scrollback=False, **kw: "x\n")
    calls = _stub_tmux(monkeypatch)

    async def scenario(ws):
        await ws.send_str(json.dumps({"type": "keys", "data": "hello", "seq": 7}))
        ack, frames = await _collect(ws, lambda f: f.get("type") == "ack")
        assert ack, f"input was never acknowledged: {frames}"
        assert ack["seq"] == 7 and ack["ok"] is True, ack
        sends = _sends(calls)
        assert sends and sends[-1] == ["tmux", "send-keys", "-t", TARGET, "-l", "--", "hello"], sends
        return True

    assert _run(scenario, monkeypatch, hb=30) is True


def test_failed_send_is_nacked_never_swallowed(monkeypatch):
    """THE core regression: send-keys' exit status used to be discarded, so a
    failure looked exactly like a success and the operator saw nothing."""
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    monkeypatch.setattr(serve, "capture_pane_ansi",
                        lambda target, scrollback=False, **kw: "x\n")
    _stub_tmux(monkeypatch, send_rc=1, send_stderr="can't find pane")

    async def scenario(ws):
        await ws.send_str(json.dumps({"type": "keys", "data": "hello", "seq": 1}))
        ack, frames = await _collect(ws, lambda f: f.get("type") == "ack")
        assert ack, f"a FAILED send went unreported: {frames}"
        assert ack["ok"] is False, ack
        assert "can't find pane" in ack.get("err", ""), ack
        return True

    assert _run(scenario, monkeypatch, hb=30) is True


def test_copy_mode_is_cancelled_before_input(monkeypatch):
    """A pane in tmux copy-mode routes send-keys into the copy-mode key table:
    the application never sees the keys, while capture-pane keeps returning
    content. That is precisely the "updates stream, input vanishes" shape, and
    it is invisible from the exit status (send-keys succeeds). Heal it first."""
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    monkeypatch.setattr(serve, "capture_pane_ansi",
                        lambda target, scrollback=False, **kw: "x\n")
    calls = _stub_tmux(monkeypatch, in_mode="1")

    async def scenario(ws):
        await ws.send_str(json.dumps({"type": "keys", "data": "hi", "seq": 3}))
        ack, frames = await _collect(ws, lambda f: f.get("type") == "ack")
        assert ack and ack["ok"] is True, f"{ack} {frames}"
        cancels = [c for c in calls if "-X" in c]
        assert cancels, f"pane was in copy-mode and was NOT cancelled: {calls}"
        assert cancels[0] == ["tmux", "send-keys", "-X", "-t", TARGET, "cancel"], cancels
        # order matters: cancel must precede the payload, or it lands in the mode
        assert calls.index(cancels[0]) < calls.index(_sends(calls)[-1])
        return True

    assert _run(scenario, monkeypatch, hb=30) is True


def test_healthy_pane_is_not_cancelled(monkeypatch):
    """Healing must be surgical: a pane that is NOT in a mode must never be sent
    an -X cancel (it would interrupt whatever the app is doing)."""
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    monkeypatch.setattr(serve, "capture_pane_ansi",
                        lambda target, scrollback=False, **kw: "x\n")
    calls = _stub_tmux(monkeypatch, in_mode="0")

    async def scenario(ws):
        await ws.send_str(json.dumps({"type": "keys", "data": "hi", "seq": 4}))
        ack, _ = await _collect(ws, lambda f: f.get("type") == "ack")
        assert ack and ack["ok"] is True
        assert not [c for c in calls if "-X" in c], f"spurious cancel: {calls}"
        return True

    assert _run(scenario, monkeypatch, hb=30) is True


def test_send_timeout_is_nacked_and_the_socket_keeps_working(monkeypatch):
    """A subprocess.TimeoutExpired out of send-keys used to escape the per-frame
    handler and end the whole input loop — every LATER keystroke on that socket
    was then dropped, with the content stream still running. One bad frame must
    cost one frame."""
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    monkeypatch.setattr(serve, "capture_pane_ansi",
                        lambda target, scrollback=False, **kw: "x\n")
    state = {"boom": True}
    real = serve._tmux_input

    def flaky(target, argv, heal_mode=True):
        if state["boom"]:
            state["boom"] = False
            raise subprocess_TimeoutExpired
        return real(target, argv, heal_mode=heal_mode)

    subprocess_TimeoutExpired = __import__("subprocess").TimeoutExpired("tmux", 2)
    monkeypatch.setattr(serve, "_tmux_input", flaky)
    _stub_tmux(monkeypatch)

    async def scenario(ws):
        await ws.send_str(json.dumps({"type": "keys", "data": "first", "seq": 1}))
        a1, frames = await _collect(ws, lambda f: f.get("type") == "ack" and f.get("seq") == 1)
        assert a1 and a1["ok"] is False, f"timeout not reported: {a1} {frames}"
        # ...and the socket is still in service for the NEXT keystroke
        await ws.send_str(json.dumps({"type": "keys", "data": "second", "seq": 2}))
        a2, frames = await _collect(ws, lambda f: f.get("type") == "ack" and f.get("seq") == 2)
        assert a2 and a2["ok"] is True, f"input loop died on one bad frame: {a2} {frames}"
        return True

    assert _run(scenario, monkeypatch, hb=30) is True


def test_disallowed_key_is_nacked_and_never_executed(monkeypatch):
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    monkeypatch.setattr(serve, "capture_pane_ansi",
                        lambda target, scrollback=False, **kw: "x\n")
    calls = _stub_tmux(monkeypatch)

    async def scenario(ws):
        await ws.send_str(json.dumps({"type": "key", "data": "-X", "seq": 5}))
        ack, frames = await _collect(ws, lambda f: f.get("type") == "ack")
        assert ack and ack["ok"] is False, f"{ack} {frames}"
        assert "not allowed" in ack.get("err", ""), ack
        assert not _sends(calls), f"rejected key still reached tmux: {calls}"
        return True

    assert _run(scenario, monkeypatch, hb=30) is True


def test_oversized_burst_is_rejected(monkeypatch):
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    monkeypatch.setattr(serve, "capture_pane_ansi",
                        lambda target, scrollback=False, **kw: "x\n")
    calls = _stub_tmux(monkeypatch)

    async def scenario(ws):
        await ws.send_str(json.dumps({"type": "keys",
                                      "data": "z" * (serve.VIEW_MAX_KEYS + 1), "seq": 6}))
        ack, _ = await _collect(ws, lambda f: f.get("type") == "ack")
        assert ack and ack["ok"] is False and "too long" in ack.get("err", ""), ack
        assert not _sends(calls), calls
        return True

    assert _run(scenario, monkeypatch, hb=30) is True


def test_keepalive_echoes_the_seq(monkeypatch):
    """An idle pane emits content nobody sent, so only the pong's seq can prove
    that OUR frames are still reaching the server."""
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    monkeypatch.setattr(serve, "capture_pane_ansi",
                        lambda target, scrollback=False, **kw: "x\n")

    async def scenario(ws):
        await ws.send_str(json.dumps({"type": "ping", "seq": 42}))
        pong, frames = await _collect(ws, lambda f: f.get("type") == "pong")
        assert pong and pong.get("seq") == 42, f"{pong} {frames}"
        return True

    assert _run(scenario, monkeypatch, hb=30) is True


def test_untracked_input_still_delivered_without_an_ack(monkeypatch):
    """Back-compat both ways: an older client sends no seq, and the high-rate
    wheel path deliberately does not either. Those must still be delivered —
    and must NOT produce ack frames an old client would not understand."""
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    monkeypatch.setattr(serve, "capture_pane_ansi",
                        lambda target, scrollback=False, **kw: "x\n")
    calls = _stub_tmux(monkeypatch)

    async def scenario(ws):
        await ws.send_str(json.dumps({"type": "keys", "data": "legacy"}))
        await ws.send_str(json.dumps({"type": "ping"}))
        pong, frames = await _collect(ws, lambda f: f.get("type") == "pong")
        assert pong and "seq" not in pong, pong
        assert not [f for f in frames if f.get("type") == "ack"], frames
        for _ in range(100):                       # the pong does not wait for the delivery
            if _sends(calls):
                break
            await asyncio.sleep(0.05)
        assert _sends(calls)[-1][-1] == "legacy", calls
        return True

    assert _run(scenario, monkeypatch, hb=30) is True


def test_input_does_not_block_the_content_stream(monkeypatch):
    """send-keys used to run inline on the event loop, so every keystroke froze
    the whole server for a tmux round trip and a hung one froze it for seconds.
    A slow send must not stop the frames."""
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    counter = {"n": 0}

    def capture(target, scrollback=False, **kw):
        counter["n"] += 1
        return f"frame {counter['n']}\n"        # changes every poll

    monkeypatch.setattr(serve, "capture_pane_ansi", capture)

    def slow(target, argv, heal_mode=True):
        time.sleep(1.0)                          # blocking, like the real tmux call
        return True, ""

    monkeypatch.setattr(serve, "_tmux_input", slow)

    async def scenario(ws):
        await _collect(ws, lambda f: f.get("type") == "content")
        await ws.send_str(json.dumps({"type": "keys", "data": "slow", "seq": 1}))
        seen = 0
        loop = asyncio.get_event_loop()
        deadline = loop.time() + 6
        while loop.time() < deadline:
            msg = await ws.receive(timeout=max(0.05, deadline - loop.time()))
            if msg.type is not WSMsgType.TEXT:
                break
            f = json.loads(msg.data)
            if f.get("type") == "content":
                seen += 1
            if f.get("type") == "ack":
                break
        assert seen >= 3, (
            f"only {seen} content frames arrived during a 1s send — "
            "the input path is blocking the event loop again")
        return True

    assert _run(scenario, monkeypatch, hb=30) is True


def test_the_screen_is_read_at_once_after_a_key(monkeypatch):
    """A quiet pane is read every 0.2 s; what a key changed must not wait for that."""
    screen, reads = {"v": "a"}, []
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    monkeypatch.setattr(serve, "capture_pane_ansi",
                        lambda target, scrollback=False, **kw: (reads.append(1), screen["v"])[1])
    monkeypatch.setattr(serve, "_tmux_input",
                        lambda target, argv, **kw: (screen.update(v=argv[-1]), (True, ""))[1])
    pauses = []
    real = serve._PaneWatcher._pause

    async def pause(self, secs):
        pauses.append(secs)
        return await real(self, 60 if len(pauses) > 12 and secs == 0.2 else 0)     # quiet: a pause without end
    monkeypatch.setattr(serve._PaneWatcher, "_pause", pause)

    async def scenario(ws):
        assert (await _collect(ws, lambda f: f.get("type") == "content" and f["data"] == "a"))[0]
        while pauses[-1:] != [0.2] or len(pauses) <= 12:
            await asyncio.sleep(0.01)
        await ws.send_str(json.dumps({"type": "keys", "data": "b", "seq": 1}))
        assert (await _collect(ws, lambda f: f.get("type") == "content" and f["data"] == "b"))[0]
        return True

    assert _run(scenario, monkeypatch, hb=30) is True


def test_text_typed_while_a_call_runs_shares_the_next_one(monkeypatch):
    """In order, one verdict each; a named key and a message stay calls of their own."""
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    monkeypatch.setattr(serve, "capture_pane_ansi", lambda target, scrollback=False, **kw: "x\n")
    calls = []

    def slow(target, argv, heal_mode=True, paste=None):
        calls.append(argv)
        time.sleep(0.5)
        return True, ""
    monkeypatch.setattr(serve, "_tmux_input", slow)

    async def scenario(ws):
        frames = [("keys", c) for c in "a-l;"] + [("key", "Up"), ("keys", "z"), ("message", "-l")]
        for i, (kind, data) in enumerate(frames):
            await ws.send_str(json.dumps({"type": kind, "data": data, "seq": i}))
        got = (await _collect(ws, lambda f: f.get("seq") == 6, timeout=15))[1]
        assert [(f["seq"], f["ok"]) for f in got if f.get("type") == "ack"] == [(i, True) for i in range(7)]
        return True

    assert _run(scenario, monkeypatch, hb=30) is True
    typed = calls[:-4]
    assert "".join(a[2] for a in typed) == "a-l;" and len(typed) <= 2, calls
    assert calls[-4:] == [["--", "Up"], ["-l", "--", "z"], ["-l", "--", "-l"], ["--", "Enter"]]


def test_ack_timeout_contract_between_client_and_server():
    """Contract: the client gives up on a round trip after ACK_TIMEOUT_MS. That
    must comfortably exceed the server's own send-keys timeout, or a send that
    the server is still honestly working on gets reported as lost."""
    web_dir = os.path.join(os.path.dirname(__file__), "..", "lib", "web")
    with open(os.path.join(web_dir, "live.js")) as f:
        js = f.read()
    import re
    m = re.search(r"const ACK_TIMEOUT_MS = (\d+)", js)
    assert m, "ACK_TIMEOUT_MS not found in live.js"
    ack_ms = int(m.group(1))
    assert ack_ms > serve.VIEW_INPUT_TIMEOUT * 1000 * 2, (
        f"ACK_TIMEOUT_MS={ack_ms} too tight for VIEW_INPUT_TIMEOUT="
        f"{serve.VIEW_INPUT_TIMEOUT}s")
    for name, code in (("WS_GONE", serve.WS_GONE), ("WS_REFUSED", serve.WS_REFUSED)):
        assert re.search(rf"\b{name} = {code}\b", js), f"{name} differs between serve.py and live.js"


def test_view_slot_is_released_on_every_exit(monkeypatch):
    """MAX_VIEWS leaked slots lock every viewer out until a restart, so the
    counter must balance across normal closes AND early rejections."""
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    monkeypatch.setattr(serve, "capture_pane_ansi",
                        lambda target, scrollback=False, **kw: "x\n")
    before = serve._view_count

    async def scenario(ws):
        await _collect(ws, lambda f: f.get("type") == "content")
        assert serve._view_count == before + 1, "viewer was never counted"
        return True

    assert _run(scenario, monkeypatch, hb=30) is True
    assert serve._view_count == before, (
        f"view slot leaked: {serve._view_count} != {before}")


# ══════════════════════════════════════════════════════════════════════════════
# Track 2B regressions: TIOCSCTTY + SIGWINCH, frame-1 ?cols=&rows=, PTY seq
# ack + event-driven loop.add_reader, grouped remote PTY, 64-char session
# names, per-pane fan-out sharing, and first-class remote agy Reader/View/Panes
# ══════════════════════════════════════════════════════════════════════════════

def test_pty_preexec_sets_tiocsctty_and_delivers_sigwinch():
    """Prove empirically that _pty_preexec acquires the PTY slave as the child's
    controlling terminal (TIOCSCTTY) so PtyBridge.resize() causes the Linux
    kernel to deliver SIGWINCH with the updated TIOCGWINSZ dimensions."""
    import fcntl
    import pty
    import struct
    import subprocess
    import termios

    master_fd, slave_fd = pty.openpty()
    fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
    child_code = (
        "import fcntl, os, signal, struct, termios, time\n"
        "got = []\n"
        "def on_winch(signum, frame):\n"
        "    rows, cols, _, _ = struct.unpack('HHHH', fcntl.ioctl(0, termios.TIOCGWINSZ, b'\\0'*8))\n"
        "    got.append((cols, rows))\n"
        "    os.write(1, f'WINCH:{cols}x{rows}\\n'.encode())\n"
        "signal.signal(signal.SIGWINCH, on_winch)\n"
        "os.write(1, b'READY\\n')\n"
        "t0 = time.time()\n"
        "while not got and time.time() - t0 < 4.0:\n"
        "    time.sleep(0.02)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", child_code],
        stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
        preexec_fn=serve._pty_preexec(slave_fd),
    )
    os.close(slave_fd)
    bridge = serve.PtyBridge("sigwinch-test", cols=120, rows=40)
    bridge.master_fd = master_fd
    bridge.proc = proc
    try:
        buf = b""
        deadline = time.time() + 4.0
        while b"READY" not in buf and time.time() < deadline:
            buf += os.read(master_fd, 4096)
        assert b"READY" in buf
        # Controlling TTY proof: foreground pgrp on the PTY master is the child!
        assert os.tcgetpgrp(master_fd) == proc.pid
        # Resize must deliver kernel SIGWINCH with new geometry
        bridge.resize(137, 49)
        while b"WINCH:137x49" not in buf and time.time() < deadline:
            try:
                chunk = os.read(master_fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
        assert b"WINCH:137x49" in buf, f"SIGWINCH not delivered: {buf!r}"
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            proc.kill()
        try:
            os.close(master_fd)
        except OSError:
            pass


def test_terminal_query_dims_meta_seq_ack_and_event_reader(monkeypatch):
    """Verify /ws/terminal/{session}?cols=&rows= passes clamped frame-1 sizing,
    sends initial meta frame, streams binary PTY bytes via loop.add_reader,
    acks input frames with seq (and nacks OSError), echoes ping seq, and closes
    on PTY EOF."""
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    monkeypatch.setattr(serve, "VIEW_HEARTBEAT_SECS", 30)

    created = []

    class _PipeBridge:
        def __init__(self, target, cols=120, rows=40):
            self.target = target
            self.cols = cols
            self.rows = rows
            self.web_session = f"web-fake-{len(created)}"
            self.r_fd, self.w_fd = os.pipe()
            self.master_fd = None
            self.written = []
            self.resized = []
            self.fail_write = False
            self.closed = False
            created.append(self)

        def start(self):
            import fcntl
            flags = fcntl.fcntl(self.r_fd, fcntl.F_GETFL)
            fcntl.fcntl(self.r_fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
            self.master_fd = self.r_fd
            serve._active_bridges.add(self.web_session)

        def write(self, data):
            if self.fail_write:
                raise OSError("broken pipe")
            self.written.append(data)

        def resize(self, cols, rows):
            self.cols, self.rows = cols, rows
            self.resized.append((cols, rows))

        def close_writer(self):
            if self.w_fd is not None:
                fd, self.w_fd = self.w_fd, None
                try:
                    os.close(fd)
                except OSError:
                    pass

        def close(self):
            serve._active_bridges.discard(self.web_session)
            self.closed = True
            self.close_writer()
            if self.r_fd is not None:
                fd, self.r_fd = self.r_fd, None
                try:
                    os.close(fd)
                except OSError:
                    pass
            self.master_fd = None

    monkeypatch.setattr(serve, "PtyBridge", _PipeBridge)

    async def main():
        app = web.Application()
        app.router.add_get("/ws/terminal/{session}", serve.handle_terminal)
        server = TestServer(app)
        client = TestClient(server)
        await client.start_server()
        try:
            origin = f"http://{server.host}:{server.port}"
            ws = await client.ws_connect(
                f"/ws/terminal/{SESSION}?cols=160&rows=48",
                headers={"Origin": origin},
            )
            # 1. Initial meta text frame
            meta, _ = await _collect(ws, lambda f: f.get("type") == "meta")
            assert meta == {"type": "meta", "ack": True, "agent": "cc"}
            b = created[-1]
            assert (b.cols, b.rows) == (160, 48)

            # 2. Event-driven binary output from pipe fd
            os.write(b.w_fd, b"hello-pty\r\n")
            msg = await ws.receive(timeout=3.0)
            assert msg.type == WSMsgType.BINARY and msg.data == b"hello-pty\r\n"

            # 3. Compose input with seq -> ack ok=True
            await ws.send_str(json.dumps({"type": "input", "data": "echo hi\r", "seq": 11}))
            ack1, _ = await _collect(ws, lambda f: f.get("type") == "ack" and f.get("seq") == 11)
            assert ack1 == {"type": "ack", "seq": 11, "ok": True}
            assert b.written == [b"echo hi\r"]

            # 4. Write failure with seq -> ack ok=False with err
            b.fail_write = True
            await ws.send_str(json.dumps({"type": "input", "data": "fail", "seq": 12}))
            ack2, _ = await _collect(ws, lambda f: f.get("type") == "ack" and f.get("seq") == 12)
            assert ack2 and ack2["ok"] is False and "broken pipe" in ack2["err"]

            # 5. Resize & ping seq echo
            await ws.send_str(json.dumps({"type": "resize", "cols": 90, "rows": 30}))
            await ws.send_str(json.dumps({"type": "ping", "seq": 99}))
            pong, _ = await _collect(ws, lambda f: f.get("type") == "pong")
            assert pong == {"type": "pong", "seq": 99}
            assert b.resized == [(90, 30)]

            # 6. EOF on PTY fd cleanly closes the socket
            b.close_writer()
            closed, _ = await _collect(ws, lambda f: f.get("type") == "__closed__")
            assert closed is not None
            await ws.close()

            # 7. Clamping of out-of-range ?cols=&rows= query params
            ws2 = await client.ws_connect(
                f"/ws/terminal/{SESSION}?cols=9999&rows=1",
                headers={"Origin": origin},
            )
            await _collect(ws2, lambda f: f.get("type") == "meta")
            assert (created[-1].cols, created[-1].rows) == (500, 5)
            await ws2.close()
            for _ in range(100):
                if all(b.closed for b in created):
                    break
                await asyncio.sleep(0.02)
        finally:
            await client.close()

    asyncio.run(main())
    assert all(b.closed for b in created)


@pytest.fixture()
def tmux(tmp_path, monkeypatch):
    """A private tmux server that serve.py reaches as `tmux`. Returns a function that runs it."""
    import shutil
    import subprocess
    real = shutil.which("tmux")
    if not real:
        pytest.skip("tmux not installed")
    sock = tempfile.mkdtemp(prefix="clk-") + "/s"          # short: a socket path has 108 bytes at most
    (tmp_path / "bin").mkdir()
    wrap = tmp_path / "bin" / "tmux"
    wrap.write_text(f'#!/bin/sh\nunset TMUX\nexec {real} -S {sock} -f /dev/null "$@"\n')
    wrap.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")

    def run(*argv):
        return subprocess.run([str(wrap), *argv], capture_output=True, text=True, timeout=40).stdout.strip()
    yield run
    run("kill-server")


def _until(fn, secs=20):
    end = time.time() + secs
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.05)
    return False


def _bridge(kind, name, monkeypatch, **kw):
    if kind == "local":
        return serve.PtyBridge(name, **kw)
    import remote
    import subprocess
    monkeypatch.setattr(remote, "hosts", lambda: {"box": {"name": "box"}})
    monkeypatch.setattr(remote, "ssh_argv", lambda h, u, tty=False: ["sh", "-c"])
    monkeypatch.setattr(remote, "run", lambda h, script, **k: subprocess.run(
        ["sh", "-c", script], capture_output=True, text=True, timeout=40))
    return serve.RemotePtyBridge(name, "box", "dev", **kw)


@pytest.mark.parametrize("kind", ["local", "remote"])
def test_a_session_gets_its_size_back_when_the_last_web_client_closes(kind, tmux, monkeypatch):
    """F06: a phone left the window of a session 53 columns wide for everybody."""
    tmux("new-session", "-d", "-s", "s", "-x", "120", "-y", "40", "sleep 600")
    size = lambda: tmux("display", "-p", "-t", "=s:", "#{window_width}x#{window_height}")
    assert size() == "120x40"
    a, b = (_bridge(kind, "s", monkeypatch, cols=c, rows=30) for c in (60, 90))
    try:
        a.start()
        assert _until(lambda: size().startswith("60x")), size()
        b.start()
        assert _until(lambda: size().startswith("90x")), size()        # the largest client counts
        b.close()
        assert _until(lambda: size().startswith("60x")), size()        # one is still there
    finally:
        a.close()
        b.close()
    assert _until(lambda: size() == "120x40"), size()
    assert tmux("show-options", "-w", "-t", "=s:") == "", "no option may stay behind"
    assert tmux("list-sessions", "-F", "#{session_name}") == "s", "no second session, ever"


def test_the_bridge_ends_with_its_session(tmux, monkeypatch):
    """F13: the old bridge had a session of its own in the group, which outlived a kill."""
    tmux("new-session", "-d", "-s", "s", "sleep 600")
    tmux("new-session", "-d", "-s", "other", "sleep 600")
    b = serve.PtyBridge("s")
    try:
        b.start()
        assert _until(lambda: tmux("list-clients", "-t", "=s"))
        tmux("kill-session", "-t", "=s")
        assert _until(lambda: b.proc.poll() is not None), "the client lives on"
    finally:
        b.close()
    assert tmux("list-sessions", "-F", "#{session_name}") == "other"
    with pytest.raises(RuntimeError):
        serve.PtyBridge("never-was").start()


@pytest.mark.parametrize("kind", ["local", "remote"])
def test_a_message_arrives_as_it_was_typed_and_as_one(kind, tmux, monkeypatch, tmp_path):
    """The reader below has bracketed paste on, as Claude and agy do, and writes down what it
    gets: several lines are one paste and then one Enter; a `;` at the end stays."""
    prog = tmp_path / "prog.py"
    prog.write_text("import os, sys, tty\ntty.setraw(0)\nos.write(1, b'\\x1b[?2004hREADY')\n"
                    "f = open(sys.argv[1], 'ab', 0)\nwhile True: f.write(os.read(0, 65536))\n")
    got = tmp_path / "got"
    tmux("new-session", "-d", "-s", "s", f"{sys.executable} {prog} {got}")
    assert _until(lambda: "READY" in tmux("capture-pane", "-p", "-t", "=s:"))
    _bridge(kind, "s", monkeypatch)                                    # only for its fake ssh
    want = b""
    for text in ("hello", "x = 1;", ";", "back\\;", "one\ntwo\n  three;", "-X $HOME `id` #{pane_id} 'q'"):
        if kind == "local":
            assert serve._tmux_message("=s:", text) == (True, "", False)
        else:
            assert serve._remote_tmux_input("box", "dev", "s", [text]) == (True, "")
        body = text.encode().replace(b"\n", b"\r")
        want += (b"\x1b[200~" + body + b"\x1b[201~" if b"\r" in body else body) + b"\r"
        assert _until(lambda: got.exists() and len(got.read_bytes()) >= len(want)), got.read_bytes()
        assert got.read_bytes() == want


def test_a_message_has_one_verdict(monkeypatch):
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    monkeypatch.setattr(serve, "capture_pane_ansi", lambda target, scrollback=False, **kw: "x\n")
    calls = _stub_tmux(monkeypatch)
    fail = {"enter": False}
    real = serve._tmux_input

    def tmux_input(target, argv, heal_mode=True, paste=None):
        if fail["enter"] and argv == ["--", "Enter"]:
            return False, "timed out"
        return real(target, argv, heal_mode=heal_mode, paste=paste)
    monkeypatch.setattr(serve, "_tmux_input", tmux_input)

    async def scenario(ws):
        ack = lambda n: _collect(ws, lambda f: f.get("type") == "ack" and f["seq"] == n)
        await ws.send_str(json.dumps({"type": "message", "data": "hi", "seq": 1}))
        assert (await ack(1))[0] == {"type": "ack", "seq": 1, "ok": True}
        assert [c[4:] for c in _sends(calls)] == [["-l", "--", "hi"], ["--", "Enter"]]
        fail["enter"] = True                       # typed, but was it sent?
        await ws.send_str(json.dumps({"type": "message", "data": "hi", "seq": 2}))
        a = (await ack(2))[0]
        assert a["ok"] is False and a["maybe"] is True
        return True

    assert _run(scenario, monkeypatch, hb=30) is True


def test_the_page_can_ask_for_the_status_rows_only(monkeypatch):
    """Chat's closed live panel (reader.js) shows three rows: the others need not travel."""
    screen = "one\ntwo\n" + "\u2500" * 12 + "\n> \n" + "\u2500" * 12 + "\n  a\n  b\n  c\n  d\n\n"
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    monkeypatch.setattr(serve, "capture_pane_ansi", lambda target, scrollback=False, **kw: screen)

    async def scenario(ws):
        content = lambda want: _collect(ws, lambda f: f.get("type") == "content" and f["data"] == want)
        ask = lambda n: ws.send_str(json.dumps({"type": "rows", "n": n}))
        assert (await content(screen))[0]
        await ask(3)
        assert (await content("  a\n  b\n  c"))[0]
        await ask(500)                                          # not a number of rows: ignored
        await ask(0)
        assert (await content(screen))[0]
        await ask(0)
        assert (await content(screen))[0], "who asks gets a frame, also when nothing changed"
        return True

    assert _run(scenario, monkeypatch, hb=30) is True


def test_why_a_socket_closes(monkeypatch):
    """Gone: the page stops. Refused: it says why. No answer from tmux: it connects again."""
    monkeypatch.setattr(serve, "list_panes", lambda: [])
    end = lambda ws: _collect(ws, lambda f: f.get("type") == "__closed__")

    async def gone(ws):
        await end(ws)
        return ws.close_code

    assert _run(gone, monkeypatch) == serve.WS_GONE
    real_run = serve._ws_end

    async def no_answer(ws, name):
        def hung():
            raise serve.subprocess.TimeoutExpired("tmux", 5)
        monkeypatch.setattr(serve, "_read_panes", hung)
        return await real_run(ws, name)
    monkeypatch.setattr(serve, "_ws_end", no_answer)
    assert _run(gone, monkeypatch) == 1000

    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    monkeypatch.setattr(serve, "MAX_VIEWS", 0)
    assert _run(gone, monkeypatch) == serve.WS_REFUSED == 4409


def test_session_name_re_allows_64_chars_and_rejects_injection():
    assert serve._SESSION_NAME_RE.match("a" * 48)
    assert serve._SESSION_NAME_RE.match("a" * 64)
    assert serve._SESSION_NAME_RE.match("proj_long-session-name-2026-12-18-feature-branch-agy")
    assert serve._SESSION_NAME_RE.match("a" * 65) is None
    for bad in ("", "-flag", "has space", "a;rm", "$(id)", "../etc", "a/b", "a.b"):
        assert serve._SESSION_NAME_RE.match(bad) is None, f"should reject {bad!r}"


class _ReaderBox:
    """One tmux pane per session, a registry dir and transcripts, as Claude Code writes them."""

    def __init__(self, tmp_path, monkeypatch):
        self.sessions = tmp_path / ".claude" / "sessions"
        self.projects = tmp_path / ".claude" / "projects" / "-srv-demo"
        self.sessions.mkdir(parents=True)
        self.projects.mkdir(parents=True)
        self.panes, self.recs, self.live = [], {}, set()
        monkeypatch.setattr(serve.claude_registry, "alive", lambda rec: rec["pid"] in self.live)
        monkeypatch.setattr(serve, "list_panes", lambda: list(self.panes))
        monkeypatch.setattr(serve, "read_session_registry", lambda d=None: [
            dict(json.loads(self.file(p).read_text()), pane_id=f"%{p}", sessions_dir=str(self.sessions))
            for p in self.recs if p in self.live])
        monkeypatch.setattr(serve, "_fetch_agy_raw", lambda: ([], [], []))
        serve._invalidate_agy_cache()

    def file(self, pid):
        return self.sessions / f"{pid}.json"

    def session(self, name, pid, sid, status="idle"):
        if all(p["session"] != name for p in self.panes):
            self.panes.append({"session": name, "target": f"{name}:1.1", "command": "claude",
                               "pane_id": f"%{pid}", "pane_pid": pid})
        self.recs[pid] = sid
        self.file(pid).write_text(json.dumps({"pid": pid, "sessionId": sid, "cwd": "/srv/demo", "status": status}))
        self.live.add(pid)
        return self.projects / f"{sid}.jsonl"

    def run(self, body):
        async def main():
            app = web.Application()
            app.router.add_get("/api/reader/{session}", serve.handle_reader)
            app.on_shutdown.append(serve._reader_shutdown)
            serve._reader_stop[0] = False
            async with TestClient(TestServer(app)) as client:
                async def get(path):
                    r = await client.get("/api/reader/" + path)
                    assert r.status == 200
                    return await r.json()
                await body(get)
            serve._reader_stop[0] = False
        asyncio.run(main())


def _said(role, text):
    return json.dumps({"type": role, "message": {"content": [{"type": "text", "text": text}]}}) + "\n"


def test_chat_shows_the_sessions_own_transcript_and_never_a_neighbours(tmp_path, monkeypatch):
    box = _ReaderBox(tmp_path, monkeypatch)
    box.session("alpha", 11, "sid-a").write_text(_said("assistant", "I am alpha"))
    box.session("alpha-2", 12, "sid-b").write_text(_said("assistant", "I am alpha-2"))
    box.session("fresh", 13, "sid-c")                    # no transcript yet
    box.panes.append({"session": "shell", "target": "shell:1.1", "command": "bash", "pane_id": "%14", "pane_pid": 14})

    async def body(get):
        a, b = await get("alpha"), await get("alpha-2")
        assert [u["text"] for u in a["units"]] == ["I am alpha"] and a["src"] == "sid-a" and a["agent"] == "cc"
        assert [u["text"] for u in b["units"]] == ["I am alpha-2"]
        for name, why in (("fresh", "no-transcript"), ("shell", "no-transcript"), ("nobody", "ended")):
            out = await get(name)
            assert out["error"] == why and not out["units"] and not out.get("reset"), name
        assert [h["at"] for h in (await get("alpha?find=ALPHA"))["hits"]] == [0]
        # /clear: Claude writes another transcript, and the page is told to start again
        box.session("alpha", 11, "sid-d").write_text(_said("assistant", "a new conversation, longer than the old one"))
        out = await get(f"alpha?offset={a['offset']}&src=sid-a")
        assert out["reset"] and out["src"] == "sid-d" and out["units"][0]["text"].startswith("a new")

    box.run(body)


def test_chat_waits_for_news_and_answers_when_there_is_some(tmp_path, monkeypatch):
    monkeypatch.setattr(serve, "READER_STEP", 0.02)
    box = _ReaderBox(tmp_path, monkeypatch)
    f = box.session("alpha", 11, "sid-a")
    f.write_text(_said("assistant", "one"))

    async def body(get):
        first = await get("alpha")
        url = f"alpha?src=sid-a&st=idle&wait=20&offset={first['offset']}"

        async def after(change):
            t = asyncio.ensure_future(get(url))
            await asyncio.sleep(0.2)
            assert not t.done(), "it must hold the answer until there is news"
            change()
            return await asyncio.wait_for(t, 10)

        def write():
            with open(f, "a") as h:
                h.write(json.dumps({"type": "mode"}) + "\n" + _said("assistant", "two"))
        out = await after(write)
        assert [u["text"] for u in out["units"]] == ["two"] and not out["reset"]
        url = url.replace(f"offset={first['offset']}", f"offset={out['offset']}")
        # its own record says that a dialog holds it: told at once, with no new message
        out = await after(lambda: box.session("alpha", 11, "sid-a", status="waiting"))
        assert out["status"] == "waiting" and not out["units"]
        url = url.replace("st=idle", "st=waiting")
        # killed: its record stays on disk, and still the page is told
        def kill():
            box.live.clear()
            box.panes.clear()
        await after(kill)
        assert (await get(url))["error"] == "ended"
        box.session("alpha", 11, "sid-a", status="waiting")
        # a restart of the server does not wait for the page
        await after(lambda: serve._reader_stop.__setitem__(0, True))

    box.run(body)


def test_handle_reader_remote_agy(monkeypatch, tmp_path):
    import reader as _reader
    row = {"name": "remote-agy", "host": "agybox", "user": "dev", "agy": 1, "state": "done", "conversation_id": "cid-42",
           "transcript_path": "~/.gemini/antigravity-cli/brain/cid-42/.system_generated/logs/transcript.jsonl"}
    box = _ReaderBox(tmp_path, monkeypatch)
    monkeypatch.setattr(serve, "_fetch_agy_raw", lambda: ([row], [], []))
    calls = []

    def tail(host, user, path, offset=None):
        calls.append(("tail", host, user, path, offset))
        return {"units": [{"role": "assistant", "text": "agy reply"}], "offset": 128, "start": 0, "size": 128, "reset": True}

    def window(host, user, path, before, until=0):
        calls.append(("window", host, user, path, before))
        return {"units": [{"role": "user", "text": "older prompt"}], "start": 0, "at_start": True}

    monkeypatch.setattr(_reader, "parse_remote_tail", tail)
    monkeypatch.setattr(_reader, "parse_remote_window", window)

    async def body(get):
        out = await get("remote-agy?offset=64&src=cid-42")
        assert out["agent"] == "agy" and out["src"] == "cid-42" and out["units"][0]["text"] == "agy reply"
        out = await get("remote-agy?before=500")
        assert out["at_start"] is True and out["units"][0]["text"] == "older prompt"
        await get("remote-agy?offset=64&src=another")
        # the host does not answer: that is not the end of the session
        monkeypatch.setattr(serve, "_fetch_agy_raw", lambda: ([], [], [{"host": "agybox", "error": "down"}]))
        serve._invalidate_agy_cache()
        assert (await get("remote-agy"))["error"] == "unreachable"

    box.run(body)
    assert [(c[0], c[4]) for c in calls] == [("tail", 64), ("window", 500), ("tail", None)]
    assert calls[0][1:3] == ("agybox", "dev")


def test_handle_view_remote_agy_streams_and_acks_input(monkeypatch):
    import remote

    monkeypatch.setattr(serve, "list_panes", lambda: [])
    monkeypatch.setattr(serve, "VIEW_HEARTBEAT_SECS", 30)
    agy_row = {"name": "proj-agy", "host": "agybox", "user": "dev", "agy": 1, "state": "working"}
    monkeypatch.setattr(serve, "_fetch_agy_raw", lambda: ([agy_row], [], []))
    serve._invalidate_agy_cache()

    monkeypatch.setattr(serve, "_remote_capture_pane",
                        lambda host, user, name: (True, f"remote capture for {name} on {host}\n"))
    monkeypatch.setattr(remote, "hosts",
                        lambda: {"agybox": {"name": "agybox", "address": "127.0.0.1", "user": "dev"}})
    ssh_cmds = []

    def fake_remote_run(host, script, user=None, **kw):
        ssh_cmds.append((host["name"], user, script))
        return _FakeProc(0, "", "")

    monkeypatch.setattr(remote, "run", fake_remote_run)

    async def main():
        app = web.Application()
        app.router.add_get("/ws/view/{session}", serve.handle_view)
        server = TestServer(app)
        client = TestClient(server)
        await client.start_server()
        try:
            origin = f"http://{server.host}:{server.port}"
            ws = await client.ws_connect("/ws/view/proj-agy", headers={"Origin": origin})
            meta, _ = await _collect(ws, lambda f: f.get("type") == "meta")
            assert meta == {"type": "meta", "tui": True, "wheel": True, "ack": True, "agent": "agy"}

            frame, _ = await _collect(ws, lambda f: f.get("type") == "content")
            assert frame and "remote capture for proj-agy on agybox" in frame["data"]

            await ws.send_str(json.dumps({"type": "keys", "data": "hello agy", "seq": 5}))
            ack5, _ = await _collect(ws, lambda f: f.get("type") == "ack" and f.get("seq") == 5)
            assert ack5 == {"type": "ack", "seq": 5, "ok": True}

            await ws.send_str(json.dumps({"type": "key", "data": "Enter", "seq": 6}))
            ack6, _ = await _collect(ws, lambda f: f.get("type") == "ack" and f.get("seq") == 6)
            assert ack6 == {"type": "ack", "seq": 6, "ok": True}

            # Disallowed key must still be rejected before SSH
            await ws.send_str(json.dumps({"type": "key", "data": "-X", "seq": 7}))
            ack7, _ = await _collect(ws, lambda f: f.get("type") == "ack" and f.get("seq") == 7)
            assert ack7 and ack7["ok"] is False and "not allowed" in ack7["err"]

            await ws.close()
        finally:
            await client.close()

    asyncio.run(main())
    assert len(ssh_cmds) == 2
    assert "send-keys" in ssh_cmds[0][2] and "hello agy" in ssh_cmds[0][2]
    assert "Enter" in ssh_cmds[1][2]


def test_agy_keys_typed_in_a_row_share_one_ssh_call(monkeypatch):
    """F29: each key was one ssh call of about a second."""
    monkeypatch.setattr(serve, "list_panes", lambda: [])
    row = {"name": SESSION, "host": "agybox", "user": "dev", "agy": 1, "state": "working"}
    monkeypatch.setattr(serve, "_fetch_agy_raw", lambda: ([row], [], []))
    serve._invalidate_agy_cache()
    monkeypatch.setattr(serve, "_remote_capture_pane", lambda host, user, name: (True, "x\n"))
    calls = []
    monkeypatch.setattr(serve, "_remote_tmux_input",
                        lambda host, user, name, bursts: (calls.append(list(bursts)), (True, ""))[1])

    async def scenario(ws):
        await _collect(ws, lambda f: f.get("type") == "content")
        for i, c in enumerate("abc"):
            await ws.send_str(json.dumps({"type": "keys", "data": c, "seq": i}))
        await ws.send_str(json.dumps({"type": "message", "data": "one\ntwo", "seq": 3}))
        seqs = [f["seq"] for f in (await _collect(ws, lambda f: f.get("seq") == 3))[1] if f.get("type") == "ack"]
        assert seqs == [0, 1, 2, 3]
        return True

    try:
        assert _run(scenario, monkeypatch, hb=30) is True
    finally:
        serve._invalidate_agy_cache()
    assert [b for c in calls for b in c] == [["-l", "--", c] for c in "abc"] + ["one\ntwo"]
    assert len(calls) <= 2, calls


def test_view_fanout_shares_single_capture_poller(monkeypatch):
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    monkeypatch.setattr(serve, "VIEW_HEARTBEAT_SECS", 30)
    monkeypatch.setattr(serve, "capture_pane_ansi", lambda target, scrollback=False, **kw: "shared frame\n")

    async def main():
        app = web.Application()
        app.router.add_get("/ws/view/{session}", serve.handle_view)
        server = TestServer(app)
        client = TestClient(server)
        await client.start_server()
        try:
            origin = f"http://{server.host}:{server.port}"
            ws1 = await client.ws_connect(f"/ws/view/{SESSION}", headers={"Origin": origin})
            ws2 = await client.ws_connect(f"/ws/view/{SESSION}", headers={"Origin": origin})
            f1, _ = await _collect(ws1, lambda f: f.get("type") == "content")
            f2, _ = await _collect(ws2, lambda f: f.get("type") == "content")
            assert f1["data"] == "shared frame\n" and f2["data"] == "shared frame\n"
            # Both clients share ONE watcher entry in _pane_watchers
            local_watchers = [w for w in serve._pane_watchers.values() if w.session_name == SESSION]
            assert len(local_watchers) == 1 and len(local_watchers[0].subscribers) == 2
            await ws1.close()
            await ws2.close()
            # Give server-side finally blocks a tick to unsubscribe
            await asyncio.sleep(0.05)
            assert not [w for w in serve._pane_watchers.values() if w.session_name == SESSION]
        finally:
            await client.close()

    asyncio.run(main())


# ── What a person can do with the prompt from the page (docs/WEB-INPUT.md) ──

_BOX = "answer\n" + "\u2500" * 40 + "\n\u276f\u00a0%s\n" + "\u2500" * 40 + "\n  status\n"


def test_keys_chords_and_send_now(monkeypatch):
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    monkeypatch.setattr(serve, "capture_pane_ansi", lambda target, scrollback=False, **kw: "x\n")
    calls = _stub_tmux(monkeypatch)

    async def scenario(ws):
        ack = lambda n: _collect(ws, lambda f: f.get("type") == "ack" and f["seq"] == n)
        for n, (frame, sends) in enumerate([
                ({"type": "key", "data": ["C-x", "C-b"]}, [["--", "C-x", "C-b"]]),
                ({"type": "key", "data": "M-p"}, [["--", "M-p"]]),
                ({"type": "message", "data": "hi", "now": True}, [["-l", "--", "hi"], ["--", "C-x", "C-s"]])]):
            calls.clear()
            await ws.send_str(json.dumps({**frame, "seq": n}))
            assert (await ack(n))[0]["ok"] is True
            assert [c[4:] for c in _sends(calls)] == sends
        calls.clear()
        for n, bad in enumerate([["C-x", "-X"], "kill-server", [], ["a"] * 5, "C-x C-b", 7], 10):
            await ws.send_str(json.dumps({"type": "key", "data": bad, "seq": n}))
            assert (await ack(n))[0]["ok"] is False
        assert not _sends(calls)
        return True

    assert _run(scenario, monkeypatch, hb=30) is True


def test_a_draft_in_the_terminal_is_no_part_of_a_message(monkeypatch):
    """2026-12-24, real Claude: Esc put the message back into its prompt, and "/status" from the
    page arrived as "Count from 1 to 400 ...\u00a0/status"."""
    screen = {"text": "a draft of the PC"}
    monkeypatch.setattr(serve, "capture_pane_ansi", lambda target, scrollback=False, **kw: _BOX % screen["text"])
    monkeypatch.setattr(serve, "_runs_claude", lambda target: True)
    calls = _stub_tmux(monkeypatch)
    assert serve._tmux_message("=s:", "hi") == (True, "", False)
    assert [c[4:] for c in _sends(calls)] == [["--", "C-s"], ["-l", "--", "hi"], ["--", "Enter"]]
    calls.clear()
    screen["text"] = "\x1b[2mTry \"fix lint errors\"\x1b[0m"                 # a suggestion is no draft
    serve._tmux_message("=s:", "hi")
    assert [c[4:] for c in _sends(calls)] == [["-l", "--", "hi"], ["--", "Enter"]]
    calls.clear()
    monkeypatch.setattr(serve, "_runs_claude", lambda target: False)          # Ctrl+S would stop a shell's output
    screen["text"] = "x"
    serve._tmux_message("=s:", "hi")
    assert [c[4:] for c in _sends(calls)] == [["-l", "--", "hi"], ["--", "Enter"]]


def test_a_draft_on_an_agy_host_is_put_back_after_the_message(monkeypatch):
    sent = []
    monkeypatch.setattr(serve, "_remote_tmux_input", lambda h, u, s, bursts: (sent.append(bursts), (True, ""))[1])
    got = {"from": "draft", "text": "mine\nand more"}
    monkeypatch.setattr(serve, "_remote_take_back", lambda h, u, s, queue=True: got if not queue else 1 / 0)
    assert serve._remote_message("box", "dev", "s", ["hi"]) == (True, "")
    assert sent == [["hi"], [("put", "mine\nand more")]]
    sent.clear()
    got = {"from": "kept", "why": "The terminal's prompt holds a long text: edit it in Terminal"}
    ok, err = serve._remote_message("box", "dev", "s", ["hi"])
    assert not ok and "long text" in err and not sent                         # nothing is glued to it


def test_take_gives_the_text_once_more_when_the_page_did_not_get_it(monkeypatch):
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())
    monkeypatch.setattr(serve, "capture_pane_ansi", lambda target, scrollback=False, **kw: "x\n")
    monkeypatch.setattr(serve, "_reader_session", lambda name: (True, None))
    serve._taken.clear()
    answers = [{"from": "queue", "text": "one\ntwo"}, {"from": "none"}, {"error": "tmux failed"}]
    asked = []
    monkeypatch.setattr(serve, "_take_back", lambda target, path, queue=True: (asked.append(queue), answers.pop(0))[1])

    async def scenario(ws):
        async def take(seq, **more):
            await ws.send_str(json.dumps({"type": "take", "seq": seq, **more}))
            return (await _collect(ws, lambda f: f.get("type") == "ack" and f["seq"] == seq))[0]
        a = await take(1, who="page", have=0)
        assert a["ok"] and a["took"] == {"from": "queue", "text": "one\ntwo", "n": 1}
        assert (await take(2, who="page", have=0))["took"] == a["took"]        # its answer was lost
        assert len(answers) == 2                                              # nothing new was taken
        assert (await take(3, who="page", have=1, draft=True))["took"] == {"from": "none"}
        a = await take(4, who="other", have=0)                                 # not the text of another page
        assert not a["ok"] and a["err"] == "tmux failed"
        assert asked == [True, False, True]
        return True

    assert _run(scenario, monkeypatch, hb=30) is True


def test_the_cursor_comes_with_the_screen_when_somebody_types_into_it(tmux, monkeypatch):
    tmux("new-session", "-d", "-s", SESSION, "-x", "60", "-y", "10", "cat")
    target = f"={SESSION}:"
    tmux("send-keys", "-t", target, "-l", "--", "abc")
    assert _until(lambda: "abc" in tmux("capture-pane", "-p", "-t", target))
    monkeypatch.setattr(serve, "list_panes", lambda: _panes())

    async def scenario(ws):
        plain, _ = await _collect(ws, lambda f: f.get("type") == "content")
        assert "cursor" not in plain
        await ws.send_str(json.dumps({"type": "cursor", "on": True}))
        shown, _ = await _collect(ws, lambda f: f.get("type") == "content" and "cursor" in f)
        assert shown and shown["cursor"] == [3, 0] and "clanker-cursor" not in shown["data"]
        return True

    assert _run(scenario, monkeypatch, hb=0.2) is True


def test_a_restart_does_not_wait_for_an_open_page(monkeypatch):
    """aiohttp waits 60 s for each open WebSocket when it stops: a restart with one open page took
    42 to 91 s (2026-12-24). The page hears that the server goes (1012), and the stop is short."""
    async def go():
        async def sockets(request):
            ws = serve.PageSocket()
            await ws.prepare(request)
            async for _ in ws:
                pass
            return ws

        async def foreign(request):          # the spectator's: a class that the dashboard does not know
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for _ in ws:
                pass
            return ws
        app = web.Application(middlewares=[serve.socket_middleware])
        app.router.add_get("/ws", sockets)
        app.router.add_get("/foreign", foreign)
        app.on_shutdown.append(serve._sockets_shutdown)
        runner = web.AppRunner(app, shutdown_timeout=60)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        async with ClientSession() as s:
            pages = [await s.ws_connect(f"http://127.0.0.1:{runner.addresses[0][1]}/{p}")
                     for p in ("ws", "ws", "foreign")]
            heard = [asyncio.create_task(p.receive()) for p in pages]
            t = time.monotonic()
            await runner.cleanup()
            took = time.monotonic() - t
            return took, [(await h).data for h in heard]
    took, codes = asyncio.run(go())
    assert codes[:2] == [1012] * 2
    assert took < 10


def test_every_socket_of_the_server_is_known_at_the_stop():
    with open(serve.__file__, encoding="utf-8") as f:
        src = f.read()
    assert "= web.WebSocketResponse(" not in src
    assert "middlewares = [socket_middleware, " in src
    assert "app.on_shutdown.append(_sockets_shutdown)" in src and "shutdown_timeout=STOP_SECS" in src
