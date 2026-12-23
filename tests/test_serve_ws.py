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
from aiohttp import web, WSMsgType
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


def _run(coro_factory, monkeypatch, hb=0.2, recheck=2):
    """Boot the handler on a test server and run one client coroutine."""
    monkeypatch.setattr(serve, "VIEW_HEARTBEAT_SECS", hb)
    monkeypatch.setattr(serve, "VIEW_EMPTY_RECHECK", recheck)

    async def main():
        app = web.Application()
        app.router.add_get("/ws/view/{session}", serve.handle_view)
        server = TestServer(app)
        client = TestClient(server)
        await client.start_server()
        try:
            origin = f"http://{server.host}:{server.port}"
            ws = await client.ws_connect(f"/ws/view/{SESSION}",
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
        assert ack and ack["ok"] is False and "too large" in ack.get("err", ""), ack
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
        sends = _sends(calls)
        assert sends and sends[-1][-1] == "legacy", sends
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
    # ...and the client must actually read the capability the server advertises.
    assert "msg.ack" in js, "live.js does not read the server's ack capability"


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


def test_remote_pty_bridge_uses_attach_grouped_argv(monkeypatch):
    import agy

    called = {}

    def fake_grouped(host, name, user=None, group_session=None):
        called.update(host=host, name=name, user=user, group_session=group_session)
        return [sys.executable, "-c", "import time; time.sleep(0.5)"]

    monkeypatch.setattr(agy, "attach_grouped_argv", fake_grouped)
    bridge = serve.RemotePtyBridge("proj-agy", "agybox", "dev", cols=110, rows=35)
    assert bridge.web_session.startswith("clanker-web-")
    try:
        bridge.start()
        assert called == {
            "host": "agybox",
            "name": "proj-agy",
            "user": "dev",
            "group_session": bridge.web_session,
        }
        assert bridge.master_fd is not None
    finally:
        bridge.close()


def test_session_name_re_allows_64_chars_and_rejects_injection():
    assert serve._SESSION_NAME_RE.match("a" * 48)
    assert serve._SESSION_NAME_RE.match("a" * 64)
    assert serve._SESSION_NAME_RE.match("proj_long-session-name-2026-12-18-feature-branch-agy")
    assert serve._SESSION_NAME_RE.match("a" * 65) is None
    for bad in ("", "-flag", "has space", "a;rm", "$(id)", "../etc", "a/b", "a.b"):
        assert serve._SESSION_NAME_RE.match(bad) is None, f"should reject {bad!r}"


def test_handle_reader_routes_remote_agy_and_local_cc(monkeypatch, tmp_path):
    import reader as _reader

    # Local cc transcript
    tr = tmp_path / "local.jsonl"
    tr.write_text(json.dumps({
        "type": "assistant",
        "timestamp": "2026-12-18T00:00:00Z",
        "message": {"content": [{"type": "text", "text": "local reply"}]},
    }) + "\n")

    monkeypatch.setattr(_reader, "resolve_transcript",
                        lambda name: str(tr) if name == "local-cc" else None)

    agy_row = {
        "name": "remote-agy", "host": "agybox", "user": "dev", "agy": 1,
        "state": "done", "conversation_id": "cid-42",
        "transcript_path": "~/.gemini/antigravity-cli/brain/cid-42/.system_generated/logs/transcript.jsonl",
    }
    monkeypatch.setattr(serve, "_fetch_agy_raw", lambda: ([agy_row], [], []))
    serve._invalidate_agy_cache()

    remote_calls = []

    def fake_tail(host, user, remote_path, offset=None):
        remote_calls.append(("tail", host, user, remote_path, offset))
        return {"units": [{"role": "assistant", "text": "agy reply", "tools": [], "ts": ""}],
                "offset": 128, "start": 0, "size": 128, "reset": True}

    def fake_window(host, user, remote_path, before):
        remote_calls.append(("window", host, user, remote_path, before))
        return {"units": [{"role": "user", "text": "older prompt", "tools": [], "ts": ""}],
                "start": 0, "at_start": True}

    monkeypatch.setattr(_reader, "parse_remote_tail", fake_tail)
    monkeypatch.setattr(_reader, "parse_remote_window", fake_window)

    async def main():
        app = web.Application()
        app.router.add_get("/api/reader/{session}", serve.handle_reader)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            r_cc = await client.get("/api/reader/local-cc")
            assert r_cc.status == 200
            d_cc = await r_cc.json()
            assert d_cc["agent"] == "cc" and d_cc["session"] == "local-cc"
            assert d_cc["units"][0]["text"] == "local reply"

            r_tail = await client.get("/api/reader/remote-agy?offset=64")
            assert r_tail.status == 200
            d_tail = await r_tail.json()
            assert d_tail["agent"] == "agy" and d_tail["session"] == "remote-agy"
            assert d_tail["units"][0]["text"] == "agy reply"

            r_win = await client.get("/api/reader/remote-agy?before=500")
            assert r_win.status == 200
            d_win = await r_win.json()
            assert d_win["agent"] == "agy" and d_win["at_start"] is True
            assert d_win["units"][0]["text"] == "older prompt"
        finally:
            await client.close()

    asyncio.run(main())
    assert remote_calls[0][:3] == ("tail", "agybox", "dev") and remote_calls[0][4] == 64
    assert remote_calls[1][:3] == ("window", "agybox", "dev") and remote_calls[1][4] == 500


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


def test_handle_panes_includes_remote_agy_sessions(monkeypatch):
    monkeypatch.setattr(serve, "list_panes", lambda: [{
        "session": "local-cc", "target": "local-cc:0.0", "command": "claude",
        "width": 120, "height": 40, "pane_id": "%1", "pane_pid": 123,
    }])
    monkeypatch.setattr(serve, "read_session_registry", lambda: [])
    monkeypatch.setattr(serve, "capture_pane_tail", lambda target, lines=40: "local tail")
    agy_row = {
        "name": "e3n-agy", "host": "agybox", "user": "dev", "agy": 1,
        "state": "decision", "substate": "decision", "project": "e3n",
    }
    monkeypatch.setattr(serve, "_fetch_agy_raw", lambda: ([agy_row], [], []))
    serve._invalidate_agy_cache()
    serve._panes_cache._keyed.clear()

    async def main():
        app = web.Application()
        app.router.add_get("/api/panes", serve.handle_panes)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            r = await client.get("/api/panes")
            assert r.status == 200
            rows = await r.json()
            by = {x["session"]: x for x in rows}
            assert "local-cc" in by and by["local-cc"]["agent"] == "cc"
            assert "e3n-agy" in by
            ag = by["e3n-agy"]
            assert ag["agent"] == "agy" and ag["command"] == "agy"
            assert ag["host"] == "agybox" and ag["remote"] is True
            assert ag["project"] == "e3n" and ag["state"] == "waiting"
            assert ag["substate"] == "decision"
        finally:
            await client.close()

    asyncio.run(main())
