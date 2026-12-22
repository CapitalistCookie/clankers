"""classify_rest_state / _craft_notification — the ntfy accuracy layer.

Pure-function tests: pane-tail fixtures modeled on real Claude Code rest
states (permission dialog, AskUserQuestion options, usage-limit banner,
API-error banner, plain finished prompt)."""

import asyncio
import json
import os
import sys
import tempfile

import pytest
from aiohttp import web

# Same import-time isolation dance as test_webauth.py, for the same reason:
# importing serve pulls in webauth, which captures CLANKER_DATA into module
# constants AT IMPORT (collection) time — before any fixture runs. Without
# this, whichever test module imports the serve/webauth chain first freezes
# it onto PRODUCTION /data/clanker for the whole session (bit us 2026-07-19:
# webauth tests started colliding against the live user store).
_OLD_DATA = os.environ.get("CLANKER_DATA")
os.environ["CLANKER_DATA"] = tempfile.mkdtemp(prefix="clk-servestate-test-")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
from serve import (  # noqa: E402
    BUILD_ID,
    auth_middleware,
    classify_rest_state,
    classify_working_state,
    handle_healthz,
    _craft_notification,
    _last_activity_line,
    rest_state,
)
if _OLD_DATA is None:
    os.environ.pop("CLANKER_DATA", None)
else:
    os.environ["CLANKER_DATA"] = _OLD_DATA


PERMISSION_DIALOG = """\
╭──────────────────────────────────────────────╮
│ Bash command                                 │
│   rm -rf build/                              │
│ Do you want to proceed?                      │
│ ❯ 1. Yes                                     │
│   2. Yes, and don't ask again this session   │
│   3. No, and tell Claude what to do          │
╰──────────────────────────────────────────────╯"""

QUESTION_DIALOG = """\
│ Which library should we use?                 │
│ ❯ 1. requests                                │
│   2. httpx                                   │
│   3. Other                                   │"""

LIMIT_BANNER = """\
  You've reached your usage limit.
  Your limit resets at 3am (Asia/Seoul).
❯ """

ERROR_BANNER = """\
  API Error: 529 overloaded_error
  Request timed out after 3 retries
❯ """

PLAIN_PROMPT = """\
⏺ Done — the tests pass and the fix is committed.
╭──────────────────────────────────────────────╮
│ ❯                                            │
╰──────────────────────────────────────────────╯"""


def test_permission_dialog_is_decision():
    sub, detail = classify_rest_state(PERMISSION_DIALOG)
    assert sub == "decision"
    assert "do you want" in detail.lower()


def test_question_options_are_decision():
    sub, _ = classify_rest_state(QUESTION_DIALOG)
    assert sub == "decision"


def test_limit_banner():
    sub, detail = classify_rest_state(LIMIT_BANNER)
    assert sub == "limit"
    assert "resets" in detail.lower()


def test_error_banner():
    sub, _ = classify_rest_state(ERROR_BANNER)
    assert sub == "error"


def test_plain_prompt_is_waiting():
    sub, detail = classify_rest_state(PLAIN_PROMPT)
    assert sub == "waiting"
    assert detail == ""


def test_empty_tail_is_waiting():
    assert classify_rest_state("")[0] == "waiting"
    assert classify_rest_state(None)[0] == "waiting"


AGENTS_PANE = """\
⏺ Task(Audit the hook layer)
  ⎿  Running…
⏺ Task(Audit the memory subsystem)
  ⎿  Running…
· 3 agents running
✻ Orchestrating… (esc to interrupt)"""

COMPACTING_PANE = """\
✻ Compacting conversation… (esc to interrupt)"""

PLAIN_WORKING = """\
⏺ Running the fast suite before committing.
✻ Cogitating… (2m 14s · esc to interrupt)"""


def test_agents_pane_counts_and_details():
    wsub, agents, detail = classify_working_state(AGENTS_PANE)
    assert wsub == "subagents"
    assert agents == 3  # trusts the explicit "3 agents running" over line count
    assert "Task(" in detail


def test_task_lines_counted_without_explicit_total():
    tail = "⏺ Task(one)\n⏺ Task(two)\n✻ Working…"
    wsub, agents, _ = classify_working_state(tail)
    assert wsub == "subagents" and agents == 2


def test_compacting_detected():
    assert classify_working_state(COMPACTING_PANE)[0] == "compacting"


def test_plain_working():
    wsub, agents, detail = classify_working_state(PLAIN_WORKING)
    assert wsub == "working" and agents == 0
    assert detail.startswith("⏺")  # activity line preferred


def test_last_activity_prefers_action_lines():
    assert _last_activity_line(PLAIN_WORKING).startswith("⏺ Running the fast suite")
    assert _last_activity_line("") == ""


def test_craft_priorities_and_titles():
    t, p, _, _ = _craft_notification("eigenstate", PERMISSION_DIALOG)
    assert p == "max" and "decision" in t
    t, p, _, body = _craft_notification("eigenstate", LIMIT_BANNER)
    assert p == "default" and "limit" in t and "resets" in body.lower()
    t, p, _, _ = _craft_notification("eigenstate", ERROR_BANNER)
    assert p == "high" and "erroring" in t
    t, p, _, body = _craft_notification("eigenstate", PLAIN_PROMPT)
    assert p == "default" and "your turn" in t
    assert "Done" in body  # the content line, not a box-drawing row


# ── /healthz: the unauthenticated liveness probe ──

def test_healthz_returns_200_with_build_id():
    resp = asyncio.run(handle_healthz(None))
    assert resp.status == 200
    assert json.loads(resp.body.decode()) == {"ok": True, "build": BUILD_ID}


def test_healthz_bypasses_auth_but_nothing_else_does():
    """auth_middleware must let /healthz through cookie-less, while /api/*
    still 401s and page paths still redirect — the exemption is exact-match,
    not a prefix that could widen."""
    class _Req:
        def __init__(self, path):
            self.path = path
            self.cookies = {}

    async def handler(request):
        return "reached"

    assert asyncio.run(auth_middleware(_Req("/healthz"), handler)) == "reached"
    with pytest.raises(web.HTTPUnauthorized):
        asyncio.run(auth_middleware(_Req("/api/status"), handler))
    with pytest.raises(web.HTTPFound):
        asyncio.run(auth_middleware(_Req("/"), handler))
    with pytest.raises(web.HTTPFound):
        asyncio.run(auth_middleware(_Req("/healthz2"), handler))


# ── 2026-09-07: parked panes + ping bodies ──
TRUST_DIALOG = """\
 Accessing workspace:
 /home/dev/projects/x
 Quick safety check: Is this a project you created or one you trust? (Like your own code)
 Claude Code'll be able to read, edit, and execute files here.
 ❯ No, exit
   Yes, I trust this folder
 Enter to confirm · Esc to cancel"""

STATUSLINE_TAIL = """\
● done
╭──────────────────────────────────────────────╮
│ ❯                                            │
╰──────────────────────────────────────────────╯
     dev@box:~/projects/x
     Fable 5.1 | ctx:12%/1M | main | 5h:3% ↻2h
  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents"""


def test_trust_dialog_is_a_decision_that_names_the_fix():
    sub, detail = classify_rest_state(TRUST_DIALOG)
    assert sub == "decision" and "trust" in detail and "accept-trust" in detail


def test_last_activity_uses_the_2_1_marker_and_skips_statusline_chrome():
    assert _last_activity_line(STATUSLINE_TAIL) == "● done"
    # no marker at all: the last CONTENT line wins, never the chrome (the
    # 2026-09-07 ping body was the "⏵⏵ bypass permissions on …" hint)
    tail = STATUSLINE_TAIL.replace("● done", "the fix is committed")
    assert _last_activity_line(tail) == "the fix is committed"
    assert _craft_notification("s", tail)[3] == "the fix is committed"


def test_last_activity_skips_the_agent_panel_and_clankers_statusline():
    # the 2026-11-30 walk: working cards read "● main" (the agent panel's main-thread
    # row), "↓ 4 more", or clanker's own statusline rows instead of what Claude does
    tail = "\n".join([
        "● Bash(make test)",
        "  ⎿  12 passed",
        "● main",
        "  ◯ opus-high   Waiting on golden renders        6h 16m · ↓ 242.2k tokens",
        "  ↓ 4 more",
        "[▣ CTX ■□□□□ 12%] · [⧗ 5H ■■□□□ 40%] · [▦ 7D ■□□□□ 20%]",
        "[IN 3] · [OUT 9] · [CACHE 0] · Opus 5.5 · HIGH",
        "▤ GPU busy 0.2GiB · user@box·a1 · ~/projects/x · ⎇ main",
        "user@box·a1 · ~/projects/x · ⎇ main · Max",
    ])
    assert _last_activity_line(tail) == "● Bash(make test)"



def test_rest_state_trusts_the_registry_about_dialogs_and_reads_the_last_turn(tmp_path):
    # owner 2026-11-30: "add 'done' state"; the walk then showed a finished session as
    # "⚠ decision" because its last message held a numbered list
    import json
    numbered = "Two ways:\n 1. patch it\n 2. rewrite it\nI did the patch; all tests pass."
    sdir = tmp_path / "cfg" / "sessions"
    sdir.mkdir(parents=True)
    rec = {"status": "idle", "sessionId": "abc-1", "cwd": "/p/x", "sessions_dir": str(sdir)}
    tr = tmp_path / "cfg" / "projects" / "-p-x" / "abc-1.jsonl"
    tr.parent.mkdir(parents=True)

    def last(text):
        tr.write_text(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}) + "\n")
        os.utime(tr, ns=(len(text), len(text)))

    last(numbered)
    assert classify_rest_state(numbered)[0] == "decision"              # the pane alone would say so
    assert rest_state(numbered, rec) == ("done", "", "I did the patch; all tests pass.")
    last("Which one do you want?")
    assert rest_state("", rec) == ("waiting", "question", "Which one do you want?")
    assert rest_state(PERMISSION_DIALOG, dict(rec, status="waiting", waitingFor="permission: Bash")) == \
        ("waiting", "decision", "permission: Bash")                    # Claude says a dialog holds it
    assert rest_state(PERMISSION_DIALOG, None)[:2] == ("waiting", "decision")   # no record: the tail decides
    # 2026-11-30: the transcript decides limits; limit words in the closing prose are not a limit
    last("Shared limits: lessons now draw on a1's 5-hour and weekly limits, which resets at 00:00Z.")
    assert classify_rest_state("● Shared limits: lessons use a1's weekly limits; resets at 00:00Z")[0] == "limit"
    assert rest_state("● Shared limits: lessons use a1's weekly limits; resets at 00:00Z", rec)[0] == "done"
    tr.write_text(json.dumps({"type": "assistant", "isApiErrorMessage": True, "error": "rate_limit", "message": {
        "content": [{"type": "text", "text": "You've hit your weekly limit · resets 12am (UTC)"}]}}) + "\n")
    os.utime(tr, ns=(1, 1))
    assert rest_state("", rec) == ("waiting", "limit", "You've hit your weekly limit · resets 12am (UTC)")
    gone = dict(rec, sessionId="no-such-transcript")                    # unreadable: the banner on screen decides
    assert rest_state("Usage limit reached · resets 3pm", gone)[:2] == ("waiting", "limit")


def test_ping_uses_the_record_and_transcript(tmp_path):
    # 2026-11-30 pings: "learnharness: usage limit hit" for a finished report that mentioned limits, and
    # "decision needed" bodies that were one wrapped screen line ("it again as part of this deploy?")
    import json
    sdir = tmp_path / "cfg" / "sessions"
    sdir.mkdir(parents=True)
    rec = {"status": "idle", "sessionId": "abc-2", "cwd": "/p/y", "sessions_dir": str(sdir)}
    tr = tmp_path / "cfg" / "projects" / "-p-y" / "abc-2.jsonl"
    tr.parent.mkdir(parents=True)
    n = [0]

    def entry(content, **kw):
        n[0] += 1
        tr.write_text(json.dumps({"type": "assistant", "message": {"content": content}, **kw}) + "\n")
        os.utime(tr, ns=(n[0], n[0]))

    report = "Done.\n- Shared limits: lessons now draw on a1's 5-hour and weekly limits."
    entry([{"type": "text", "text": report}])
    t, p, _, body = _craft_notification("learnharness", "● " + report, rec=rec)
    assert t == "learnharness finished — your turn" and "Shared limits" in body
    entry([{"type": "text", "text": "Both commits are local.\nShould I pass the items to their sessions?"}])
    t, p, _, body = _craft_notification("learnharness", "", rec=rec)
    assert (t, p, body) == ("learnharness: asks you", "high", "Should I pass the items to their sessions?")
    q = "CT 129 (voice) has been stopped since Nov 17. Should I restart it again as part of this deploy?"
    entry([{"type": "tool_use", "name": "AskUserQuestion", "input": {"questions": [{"question": q}, {"question": "x?"}]}}])
    t, p, _, body = _craft_notification("learnharness", "it again as part of this deploy?\n 1. Yes\n 2. No",
                                        rec=dict(rec, status="waiting", waitingFor="question"))
    assert (t, p, body) == ("learnharness: decision needed", "max", q + " (+1 more)")
    entry([{"type": "tool_use", "name": "Bash", "input": {"command": "sudo systemctl restart ntfy",
                                                          "description": "Restart ntfy"}}])
    t, _, _, body = _craft_notification("x", PERMISSION_DIALOG, rec=dict(rec, status="waiting", waitingFor="permission"))
    assert body == "Bash: Restart ntfy"
    entry([{"type": "text", "text": "You've hit your weekly limit · resets 12am (UTC)"}],
          isApiErrorMessage=True, error="rate_limit")
    t, _, _, body = _craft_notification("x", "", rec=rec)
    assert t == "x: usage limit hit" and "resets 12am" in body


def test_gate_send_delivers_retries_and_never_sends_a_muted_ping(monkeypatch):
    # owner 2026-11-30: "do the pings but make them bullet proof"
    import asyncio
    import serve
    from pings import PingGate
    monkeypatch.setenv("CLANKER_NTFY_MUTE", "your turn|fanned out")
    posted, answer = [], {"ok": False}

    async def fake_post(http, title, priority, tags, body, now, muted_until):
        posted.append(title)
        return answer["ok"], muted_until

    monkeypatch.setattr(serve, "_post_ntfy", fake_post)
    gate, last = PingGate(retry_after_s=30), {}
    ask = ("comms: asks you", "default", "question", "Want me to update that line?")
    run = lambda members, now, ping=None: asyncio.run(serve._gate_send(gate, None, members, now, 0.0, last, ping))
    run({"comms": ("comms finished — your turn", "high", "robot", "x")}, 0)
    assert posted == []                                          # muted: never sent, never retried
    run({"comms": ask}, 0)                                       # the network fails …
    assert posted == ["comms: asks you"] and last == {}
    answer["ok"] = True
    for ping, members in gate.due(30):                           # … and the retry delivers it
        run(members, 30, ping)
    assert posted == ["comms: asks you"] * 2 and last == {"comms": 30}
    run({"comms": ask}, 40)
    assert len(posted) == 2                                      # the same question: once


def test_a_finished_cc_turn_is_delivered_when_only_fan_outs_are_muted(monkeypatch):
    # 2026-12-22: the mute "your turn|fanned out" dropped every finished cc turn, while agy's own mute let them through
    import asyncio
    import serve
    from pings import PingGate
    monkeypatch.setenv("CLANKER_NTFY_MUTE", "fanned out")
    monkeypatch.delenv("CLANKER_AGY_NTFY_MUTE", raising=False)
    posted = []

    async def fake_post(http, title, priority, tags, body, now, muted_until):
        posted.append((title, priority))
        return True, muted_until

    monkeypatch.setattr(serve, "_post_ntfy", fake_post)
    ping = _craft_notification("comms", PLAIN_PROMPT)
    asyncio.run(serve._gate_send(PingGate(), None, {"comms": ping}, 0, 0.0, {}))
    assert posted == [("comms finished — your turn", "default")]
    assert serve._ntfy_muted("comms: 2 agent(s) fanned out") is True


def test_cc_and_agy_pings_have_the_same_priority(monkeypatch):
    import serve
    import turns
    for state, detail, text in (("done", "", "All green."), ("waiting", "question", "Ship it?")):
        monkeypatch.setattr(turns, "claude_rest", lambda rec, s=state, t=text: (s, t))
        cc = _craft_notification("p", "", rec={"status": "idle"})
        agy = serve._craft_agy_notification({"name": "p", "state": state, "substate": detail, "detail": text})
        assert (cc[1], cc[3]) == (agy[1], agy[3])


def test_session_ping_falls_back_to_the_screen_when_the_record_breaks(monkeypatch):
    import serve
    monkeypatch.setattr(serve, "rest_state", lambda tail, rec: 1 / 0)
    t, _p, _tags, _body = serve._session_ping("s", PERMISSION_DIALOG, {"status": "idle"})
    assert t == "s: decision needed"


def test_the_gpu_card_has_figures_or_says_why(monkeypatch):
    # 2026-12-01, owner: "why isn't gpu usage showing on the clanker webui?" — a monitor
    # opened while the warmer slept (120 s) had no GPU card for up to two minutes, and a
    # GPU host that did not answer showed nothing at all
    import asyncio
    import serve
    gpu = [{"name": "RTX", "util": 50.0, "mem_used": 1024.0, "mem_total": 8192.0,
            "temp": 70.0, "power": 100.0, "plimit": 215.0}]
    calls = []

    def sample(ok):
        def f():
            calls.append(ok)
            if ok:
                serve._gpu_state["error"] = None
                return gpu
            serve._gpu_fail("ssh: connect to host gpu port 22: Connection timed out")
            return []
        return f

    monkeypatch.setattr(serve, "SYSMON_GPU_SSH", "root@gpu")
    monkeypatch.setattr(serve, "_gpu_state", {"at": 0.0, "error": None, "busy": False, "logged": 0.0})
    monkeypatch.setattr(serve, "_gpu_cache", serve.Cache(ttl=45))
    assert serve._gpu_fields() == {"gpu_configured": True}                 # nothing yet: "reading…"
    monkeypatch.setattr(serve, "_sysmon_sample_gpus", sample(False))
    asyncio.run(serve._gpu_refresh(0))
    f = serve._gpu_fields()
    assert f["gpus"] == [] and f["gpu_error"] == "GPU host gpu: ssh: connect to host gpu port 22: Connection timed out"
    monkeypatch.setattr(serve, "_sysmon_sample_gpus", sample(True))
    asyncio.run(serve._gpu_refresh(serve.GPU_LIVE_EVERY))                # a failed try counts: not again so soon
    assert calls == [False]
    serve._gpu_state["at"] = 0.0
    asyncio.run(serve._gpu_refresh(serve.GPU_LIVE_EVERY))
    assert serve._gpu_fields() == {"gpu_configured": True, "gpus": gpu}  # recovered: figures, no error
    assert calls == [False, True]
    monkeypatch.setattr(serve, "SYSMON_GPU_SSH", "")
    assert serve._gpu_fields()["gpu_configured"] is False


# ── Track 2B regressions: _vocab_watch None, auth templates, agy_status, Law 9 ──

def test_vocab_watch_ignores_none_and_empty_status():
    import serve

    sent = []
    watch = {"alerted_at": None}
    registry = [
        {"pid": 1},
        {"pid": 2, "status": None},
        {"pid": 3, "status": ""},
        {"pid": 4, "status": "idle"},
    ]
    assert serve._vocab_watch(registry, 1000.0, watch, alert=lambda **kw: sent.append(kw)) == []
    assert sent == []
    # Genuine unknown status still alerts
    assert serve._vocab_watch(
        [{"pid": 5, "status": "compacting"}], 1000.0, watch, alert=lambda **kw: sent.append(kw)
    ) == ["compacting"]
    assert len(sent) == 1


def test_recovery_codes_html_and_auth_pages_escape_and_load_fonts():
    import serve

    rec_html = serve._recovery_codes_html(["abcde-12345", "<b>x</b>"], username='alice<script>"')
    assert '/vendor/fonts.css' in rec_html
    assert 'clanker serve-user recovery alice&lt;script&gt;&quot;' in rec_html
    assert '<script>' not in rec_html
    assert '&lt;b&gt;x&lt;/b&gt;' in rec_html

    # Default (no username) renders escaped placeholder instead of empty quotes
    rec_anon = serve._recovery_codes_html(["abcde-12345"])
    assert 'clanker serve-user recovery &lt;username&gt;' in rec_anon

    login_html = serve._login_html(error='<img src=x onerror=alert(1)>', info='<b>hi</b>', next_path='/"')
    assert '/vendor/fonts.css' in login_html
    assert '<img src=x' not in login_html
    assert '&lt;img src=x onerror=alert(1)&gt;' in login_html
    assert '&lt;b&gt;hi&lt;/b&gt;' in login_html

    setup_html = serve._setup_html('bob<x>', 'ABCD1234', 'otpauth://totp/test</script>', error='<i>err</i>')
    assert '/vendor/fonts.css' in setup_html
    assert 'bob&lt;x&gt;' in setup_html
    assert '&lt;i&gt;err&lt;/i&gt;' in setup_html
    assert '</script>' not in setup_html.split('<script>')[1].split('</script>')[0]

    reg_html = serve._register_html('tok"onload="x', error='<svg/onload=1>')
    assert '/vendor/fonts.css' in reg_html
    assert 'tok&quot;onload=&quot;x' in reg_html
    assert '&lt;svg/onload=1&gt;' in reg_html


def test_agy_status_exposes_error_limit_subagents_and_agents():
    import serve

    rows = [
        {"name": "e-agy", "host": "h1", "agy": 1, "state": "error", "substate": "error",
         "detail": "503 overloaded", "dir": "/p/e", "conversation_id": "cid-e"},
        {"name": "l-agy", "host": "h1", "agy": 1, "state": "limit", "substate": "limit",
         "detail": "quota reached", "dir": "/p/l", "conversation_id": "cid-l"},
        {"name": "d-agy", "host": "h1", "agy": 1, "state": "decision", "substate": "decision",
         "detail": "run_command: ls", "dir": "/p/d"},
        {"name": "s-agy", "host": "h1", "agy": 1, "state": "working", "substate": "subagents",
         "agents": 3, "detail": "3 subagents running", "dir": "/p/s"},
        {"name": "q-agy", "host": "h1", "agy": 1, "state": "waiting",
         "detail": "Deploy now?", "dir": "/p/q"},
        {"name": "ok-agy", "host": "h1", "agy": 1, "state": "done",
         "detail": "All green.", "dir": "/p/ok"},
    ]
    sessions, _usage, down = serve._format_agy_status(rows, [], [])
    assert down == []
    by = {s["session"]: s for s in sessions}
    assert (by["e-agy"]["state"], by["e-agy"]["substate"], by["e-agy"]["conversation_id"]) == ("waiting", "error", "cid-e")
    assert (by["l-agy"]["state"], by["l-agy"]["substate"]) == ("waiting", "limit")
    assert (by["d-agy"]["state"], by["d-agy"]["substate"]) == ("waiting", "decision")
    assert (by["s-agy"]["state"], by["s-agy"]["substate"], by["s-agy"]["agents"]) == ("working", "subagents", 3)
    assert (by["q-agy"]["state"], by["q-agy"]["substate"]) == ("waiting", "question")
    assert (by["ok-agy"]["state"], by["ok-agy"]["substate"]) == ("done", "")


def test_law9_dynamic_clanker_data_and_stamp_assets(monkeypatch, tmp_path):
    import serve

    d1 = str(tmp_path / "d1")
    d2 = str(tmp_path / "d2")
    monkeypatch.setenv("CLANKER_DATA", d1)
    assert serve._data_dir() == d1 and serve.DATA_DIR == d1
    monkeypatch.setenv("CLANKER_DATA", d2)
    assert serve._data_dir() == d2 and serve.DATA_DIR == d2

    sample = '<link href="/app/app.css"><script src="/app/utils.js"></script><script src="/app/live.js"></script>'
    stamped = serve._stamp_assets(sample)
    assert f'/app/app.css?v={serve.BUILD_ID}' in stamped
    assert f'/app/utils.js?v={serve.BUILD_ID}' in stamped
    assert f'/app/live.js?v={serve.BUILD_ID}' in stamped
    # Idempotent: does not double-stamp
    assert serve._stamp_assets(stamped) == stamped
