"""Unit and lifecycle tests for remote Antigravity (`agy`) ntfy notifications.

Covers:
  - `_craft_agy_notification(row)` across every `agy` state/substate
  - `_ntfy_muted(title, agent=...)` with `CLANKER_AGY_NTFY_MUTE` fallback/override
  - `_monitor_agy_step(...)` deterministic state-machine transitions:
      * restart seeding (no stale spam on dashboard restart)
      * working -> done 12s debounce + once-per-episode + re-arm
      * working -> decision / error / limit immediate urgent alerts
      * mid-idle escalation (`done` -> `decision` / `error` / `limit`)
      * `turn_unwritten` flush hold up to `NOTIFY_FLUSH_SECS` (45s)
      * unreachable-host freeze (NO false `vanished mid-work` on SSH blip)
      * reachable mid-work vanish alert (single and aggregated)
      * in-place rename rekeying (preserves episode, no false vanish)
      * subagent working holds off done + fan-out notification
      * `CLANKER_AGY_NTFY_MUTE` independent override vs `CLANKER_NTFY_MUTE` fallback
"""

import asyncio
import os
import sys
import tempfile

import pytest

_OLD_DATA = os.environ.get("CLANKER_DATA")
os.environ["CLANKER_DATA"] = tempfile.mkdtemp(prefix="clk-agyntfy-test-")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import serve  # noqa: E402
from pings import PingGate  # noqa: E402

if _OLD_DATA is None:
    os.environ.pop("CLANKER_DATA", None)
else:
    os.environ["CLANKER_DATA"] = _OLD_DATA


def _row(name="proj-agy", state="working", *, host="agyhost", substate="", detail="",
         agents=0, agy=1, turn_unwritten=False, user="dev"):
    return {
        "name": name,
        "state": state,
        "substate": substate,
        "detail": detail,
        "agents": agents,
        "agy": agy,
        "host": host,
        "user": user,
        "turn_unwritten": turn_unwritten,
    }


def _setup_ntfy(monkeypatch):
    posted = []

    async def fake_post(http, title, priority, tags, body, now, muted_until):
        posted.append((title, priority, tags, body))
        return True, muted_until

    monkeypatch.setattr(serve, "NTFY_TOPIC", "test-topic")
    monkeypatch.setattr(serve, "NOTIFY_COOLDOWN_SECS", 0)
    monkeypatch.setattr(serve, "_post_ntfy", fake_post)
    monkeypatch.delenv("CLANKER_NTFY_MUTE", raising=False)
    monkeypatch.delenv("CLANKER_AGY_NTFY_MUTE", raising=False)
    return posted


# ── Pure notification crafting ──────────────────────────────────────────────

def test_craft_agy_notification_every_state():
    # decision with tool detail
    t, p, tag, b = serve._craft_agy_notification(
        _row("e3n-agy", "decision", detail="run_command: rm -rf build/")
    )
    assert (t, p, tag, b) == ("e3n-agy: decision needed", "high", "warning", "run_command: rm -rf build/")

    # decision with empty detail -> default body
    t, p, tag, b = serve._craft_agy_notification(_row("e3n-agy", "decision"))
    assert (t, p, tag, b) == ("e3n-agy: decision needed", "high", "warning", "tool confirmation pending")

    # decision authenticating -> sign in required
    t, p, tag, b = serve._craft_agy_notification(
        _row("e3n-agy", "decision", substate="authenticating")
    )
    assert (t, p, tag, b) == ("e3n-agy: decision needed", "high", "warning", "sign in required")

    # limit
    t, p, tag, b = serve._craft_agy_notification(_row("e3n-agy", "limit", detail="resets in 2h"))
    assert (t, p, tag, b) == ("e3n-agy: usage limit hit", "high", "hourglass", "resets in 2h")
    assert serve._craft_agy_notification(_row("e3n-agy", "limit"))[3] == "quota/rate limit reached"

    # error
    t, p, tag, b = serve._craft_agy_notification(_row("e3n-agy", "error", detail="503 overloaded"))
    assert (t, p, tag, b) == ("e3n-agy: erroring", "high", "rotating_light", "503 overloaded")
    assert serve._craft_agy_notification(_row("e3n-agy", "error"))[3] == "agent error"

    # waiting + question substate
    t, p, tag, b = serve._craft_agy_notification(
        _row("e3n-agy", "waiting", substate="question", detail="Ship this PR?")
    )
    assert (t, p, tag, b) == ("e3n-agy: asks you", "high", "question", "Ship this PR?")

    # waiting + detail ending with '?'
    t, p, tag, b = serve._craft_agy_notification(
        _row("e3n-agy", "waiting", detail="Which branch should I push?")
    )
    assert (t, p, tag, b) == ("e3n-agy: asks you", "high", "question", "Which branch should I push?")

    # waiting + canceled
    t, p, tag, b = serve._craft_agy_notification(
        _row("e3n-agy", "waiting", substate="canceled", detail="Canceled by operator")
    )
    assert (t, p, tag, b) == ("e3n-agy: interrupted", "default", "stop_sign", "Canceled by operator")

    # done
    t, p, tag, b = serve._craft_agy_notification(
        _row("e3n-agy", "done", detail="All 42 tests passed.")
    )
    assert (t, p, tag, b) == ("e3n-agy: finished — your turn", "default", "white_check_mark", "All 42 tests passed.")

    # plain waiting without detail
    t, p, tag, b = serve._craft_agy_notification(_row("e3n-agy", "waiting"))
    assert (t, p, tag, b) == ("e3n-agy: finished — your turn", "default", "white_check_mark", "ready for next prompt")


# ── Lifecycle tests via _monitor_agy_step ───────────────────────────────────

def test_restart_seeding_never_spams_stale_rest_states(monkeypatch):
    posted = _setup_ntfy(monkeypatch)
    st = serve._new_agy_monitor_state()
    gate = PingGate()
    rows = [
        _row("s-done", "done", detail="old work"),
        _row("s-wait", "waiting", substate="question", detail="old q?"),
        _row("s-dec", "decision", detail="old perm"),
        _row("s-err", "error", detail="old err"),
        _row("s-lim", "limit", detail="old lim"),
    ]
    asyncio.run(serve._monitor_agy_step(rows, [], 100.0, st, gate, None, 0.0))
    asyncio.run(serve._monitor_agy_step(rows, [], 200.0, st, gate, None, 0.0))
    assert posted == []


def test_working_to_done_debounces_12s_and_rearms(monkeypatch):
    posted = _setup_ntfy(monkeypatch)
    st = serve._new_agy_monitor_state()
    gate = PingGate()

    # Witnessed working first
    asyncio.run(serve._monitor_agy_step([_row("a1", "working")], [], 100.0, st, gate, None, 0.0))
    # Enters done at t=105
    asyncio.run(serve._monitor_agy_step([_row("a1", "done", detail="build ok")], [], 105.0, st, gate, None, 0.0))
    # Still under 12s at t=116
    asyncio.run(serve._monitor_agy_step([_row("a1", "done", detail="build ok")], [], 116.0, st, gate, None, 0.0))
    assert posted == []
    # Crosses 12s at t=117 -> fires once
    asyncio.run(serve._monitor_agy_step([_row("a1", "done", detail="build ok")], [], 117.0, st, gate, None, 0.0))
    assert len(posted) == 1
    assert posted[0][0] == "a1: finished — your turn"
    assert posted[0][3] == "build ok"
    # Stays silent while still done
    asyncio.run(serve._monitor_agy_step([_row("a1", "done", detail="build ok")], [], 140.0, st, gate, None, 0.0))
    assert len(posted) == 1
    # Works again, then finishes a second task with new detail -> re-armed!
    asyncio.run(serve._monitor_agy_step([_row("a1", "working")], [], 150.0, st, gate, None, 0.0))
    asyncio.run(serve._monitor_agy_step([_row("a1", "done", detail="deploy ok")], [], 155.0, st, gate, None, 0.0))
    asyncio.run(serve._monitor_agy_step([_row("a1", "done", detail="deploy ok")], [], 168.0, st, gate, None, 0.0))
    assert len(posted) == 2
    assert posted[1][3] == "deploy ok"


def test_working_to_urgent_decision_error_limit_fires_immediately(monkeypatch):
    posted = _setup_ntfy(monkeypatch)
    st = serve._new_agy_monitor_state()
    gate = PingGate()

    asyncio.run(serve._monitor_agy_step(
        [_row("d1", "working"), _row("e1", "working"), _row("l1", "working")],
        [], 100.0, st, gate, None, 0.0,
    ))
    asyncio.run(serve._monitor_agy_step(
        [
            _row("d1", "decision", detail="run_command: git push"),
            _row("e1", "error", detail="500 internal error"),
            _row("l1", "limit", detail="daily cap"),
        ],
        [], 101.0, st, gate, None, 0.0,
    ))
    titles = [p[0] for p in posted]
    assert titles == [
        "d1: decision needed",
        "e1: erroring",
        "l1: usage limit hit",
    ]


def test_mid_idle_escalation_from_done_to_decision_and_error(monkeypatch):
    posted = _setup_ntfy(monkeypatch)
    st = serve._new_agy_monitor_state()
    gate = PingGate()

    # Seeded at rest (done) on restart — no initial spam
    asyncio.run(serve._monitor_agy_step([_row("s1", "done", detail="ready")], [], 100.0, st, gate, None, 0.0))
    assert posted == []

    # Later a background subagent requests confirmation while parent was already idle
    asyncio.run(serve._monitor_agy_step(
        [_row("s1", "decision", detail="subagent waiting: approve tool")],
        [], 110.0, st, gate, None, 0.0,
    ))
    assert len(posted) == 1
    assert posted[0][0] == "s1: decision needed"
    assert "subagent waiting" in posted[0][3]

    # Same decision state does not re-fire
    asyncio.run(serve._monitor_agy_step(
        [_row("s1", "decision", detail="subagent waiting: approve tool")],
        [], 115.0, st, gate, None, 0.0,
    ))
    assert len(posted) == 1

    # Escalating from decision to error fires immediately
    asyncio.run(serve._monitor_agy_step(
        [_row("s1", "error", detail="auth token expired")],
        [], 120.0, st, gate, None, 0.0,
    ))
    assert len(posted) == 2
    assert posted[1][0] == "s1: erroring"


def test_turn_unwritten_holds_notification_until_flushed_or_timeout(monkeypatch):
    posted = _setup_ntfy(monkeypatch)
    st = serve._new_agy_monitor_state()
    gate = PingGate()

    asyncio.run(serve._monitor_agy_step(
        [_row("f1", "working"), _row("f2", "working")], [], 100.0, st, gate, None, 0.0
    ))
    # Both settle at t=110 with unwritten transcripts
    asyncio.run(serve._monitor_agy_step(
        [_row("f1", "done", turn_unwritten=True), _row("f2", "done", turn_unwritten=True)],
        [], 110.0, st, gate, None, 0.0,
    ))
    # Past 12s debounce (t=130), still held because turn_unwritten=True
    asyncio.run(serve._monitor_agy_step(
        [_row("f1", "done", turn_unwritten=True), _row("f2", "done", turn_unwritten=True)],
        [], 130.0, st, gate, None, 0.0,
    ))
    assert posted == []

    # f1 flushes its transcript at t=135 -> fires with real question
    asyncio.run(serve._monitor_agy_step(
        [
            _row("f1", "waiting", substate="question", detail="Approve deploy?", turn_unwritten=False),
            _row("f2", "done", turn_unwritten=True),
        ],
        [], 135.0, st, gate, None, 0.0,
    ))
    assert len(posted) == 1
    assert posted[0][0] == "f1: asks you" and posted[0][3] == "Approve deploy?"

    # f2 hits NOTIFY_FLUSH_SECS (45s) at t=155 -> releases hold so ping is never lost
    asyncio.run(serve._monitor_agy_step(
        [
            _row("f1", "waiting", substate="question", detail="Approve deploy?", turn_unwritten=False),
            _row("f2", "done", turn_unwritten=True),
        ],
        [], 110.0 + serve.NOTIFY_FLUSH_SECS, st, gate, None, 0.0,
    ))
    assert len(posted) == 2
    assert posted[1][0] == "f2: finished — your turn"


def test_unreachable_host_freezes_bookkeeping_no_false_vanish(monkeypatch):
    posted = _setup_ntfy(monkeypatch)
    st = serve._new_agy_monitor_state()
    gate = PingGate()

    # Working on agybox
    asyncio.run(serve._monitor_agy_step(
        [_row("job-agy", "working", host="agybox")], [], 100.0, st, gate, None, 0.0
    ))
    # SSH blip: agybox is in down list, rows list is empty!
    asyncio.run(serve._monitor_agy_step(
        [], [{"host": "agybox", "error": "Connection timed out"}], 105.0, st, gate, None, 0.0
    ))
    assert posted == []
    assert st["prev_state"].get("job-agy") == "working"  # frozen, not popped!

    # Host recovers and session is now done -> normal debounce fires!
    asyncio.run(serve._monitor_agy_step(
        [_row("job-agy", "done", host="agybox", detail="finished cleanly")], [], 110.0, st, gate, None, 0.0
    ))
    asyncio.run(serve._monitor_agy_step(
        [_row("job-agy", "done", host="agybox", detail="finished cleanly")], [], 125.0, st, gate, None, 0.0
    ))
    assert len(posted) == 1
    assert posted[0][0] == "job-agy: finished — your turn"


def test_reachable_mid_work_vanish_alerts_single_and_aggregate(monkeypatch):
    posted = _setup_ntfy(monkeypatch)
    st = serve._new_agy_monitor_state()
    gate = PingGate()

    # Single vanish on reachable host
    asyncio.run(serve._monitor_agy_step(
        [_row("crash-agy", "working", host="agybox"), _row("idle-agy", "done", host="agybox")],
        [], 100.0, st, gate, None, 0.0,
    ))
    asyncio.run(serve._monitor_agy_step([], [], 105.0, st, gate, None, 0.0))
    assert len(posted) == 1
    assert posted[0][0] == "crash-agy vanished mid-work"
    assert posted[0][1] == "high" and posted[0][2] == "skull"

    # Multiple working sessions vanish together -> one aggregated alert
    asyncio.run(serve._monitor_agy_step(
        [_row("w1-agy", "working", host="agybox"), _row("w2-agy", "working", host="agybox")],
        [], 200.0, st, gate, None, 0.0,
    ))
    asyncio.run(serve._monitor_agy_step([], [], 205.0, st, gate, None, 0.0))
    assert len(posted) == 2
    assert posted[1][0] == "2 agy sessions vanished mid-work"
    assert "w1-agy" in posted[1][3] and "w2-agy" in posted[1][3]


def test_in_place_rename_rekeys_without_false_vanish(monkeypatch):
    posted = _setup_ntfy(monkeypatch)
    st = serve._new_agy_monitor_state()
    gate = PingGate()

    asyncio.run(serve._monitor_agy_step(
        [_row("old-agy", "working", host="agybox")], [], 100.0, st, gate, None, 0.0
    ))
    # Simulate in-place rename old-agy -> new-agy
    monkeypatch.setattr(serve, "_renamed_to", lambda name, live=None: "new-agy" if name == "old-agy" else name)
    asyncio.run(serve._monitor_agy_step(
        [_row("new-agy", "done", host="agybox", detail="renamed done")], [], 105.0, st, gate, None, 0.0
    ))
    # No vanished-mid-work alert!
    assert posted == []
    # Debounce completes under the new name
    asyncio.run(serve._monitor_agy_step(
        [_row("new-agy", "done", host="agybox", detail="renamed done")], [], 120.0, st, gate, None, 0.0
    ))
    assert len(posted) == 1
    assert posted[0][0] == "new-agy: finished — your turn"


def test_subagent_working_holds_off_done_and_emits_fanout(monkeypatch):
    posted = _setup_ntfy(monkeypatch)
    st = serve._new_agy_monitor_state()
    gate = PingGate()

    # Transition from idle to working with subagents
    asyncio.run(serve._monitor_agy_step(
        [_row("sub-agy", "done")], [], 100.0, st, gate, None, 0.0
    ))
    asyncio.run(serve._monitor_agy_step(
        [_row("sub-agy", "working", substate="subagents", agents=2, detail="2 subagents running: audit")],
        [], 110.0, st, gate, None, 0.0,
    ))
    assert len(posted) == 1
    assert posted[0][0] == "sub-agy: 2 agent(s) fanned out"
    assert posted[0][1] == "low"

    # Continues working with subagents -> no duplicate fan-out, no premature done
    asyncio.run(serve._monitor_agy_step(
        [_row("sub-agy", "working", substate="subagents", agents=2, detail="2 subagents running: audit")],
        [], 140.0, st, gate, None, 0.0,
    ))
    assert len(posted) == 1

    # Subagents complete -> done -> notifies after debounce
    asyncio.run(serve._monitor_agy_step(
        [_row("sub-agy", "done", detail="all subagents merged")], [], 150.0, st, gate, None, 0.0
    ))
    asyncio.run(serve._monitor_agy_step(
        [_row("sub-agy", "done", detail="all subagents merged")], [], 165.0, st, gate, None, 0.0
    ))
    assert len(posted) == 2
    assert posted[1][0] == "sub-agy: finished — your turn"


def test_clanker_agy_ntfy_mute_fallback_and_override(monkeypatch):
    posted = _setup_ntfy(monkeypatch)
    gate = PingGate()

    # 1. CLANKER_AGY_NTFY_MUTE unset -> inherits CLANKER_NTFY_MUTE
    monkeypatch.setenv("CLANKER_NTFY_MUTE", "your turn|fanned out")
    assert serve._ntfy_muted("p-agy: finished — your turn", agent="agy") is True
    assert serve._ntfy_muted("p-agy: decision needed", agent="agy") is False

    st = serve._new_agy_monitor_state()
    asyncio.run(serve._monitor_agy_step([_row("m1", "working")], [], 100.0, st, gate, None, 0.0))
    asyncio.run(serve._monitor_agy_step([_row("m1", "done", detail="ok")], [], 105.0, st, gate, None, 0.0))
    asyncio.run(serve._monitor_agy_step([_row("m1", "done", detail="ok")], [], 120.0, st, gate, None, 0.0))
    assert posted == []  # muted via fallback CLANKER_NTFY_MUTE

    # 2. CLANKER_AGY_NTFY_MUTE="" explicitly unmutes agy even while cc stays muted
    monkeypatch.setenv("CLANKER_AGY_NTFY_MUTE", "")
    assert serve._ntfy_muted("p-cc finished — your turn", agent="cc") is True
    assert serve._ntfy_muted("p-agy: finished — your turn", agent="agy") is False

    st2 = serve._new_agy_monitor_state()
    asyncio.run(serve._monitor_agy_step([_row("m2", "working")], [], 200.0, st2, gate, None, 0.0))
    asyncio.run(serve._monitor_agy_step([_row("m2", "done", detail="ok2")], [], 205.0, st2, gate, None, 0.0))
    asyncio.run(serve._monitor_agy_step([_row("m2", "done", detail="ok2")], [], 220.0, st2, gate, None, 0.0))
    assert len(posted) == 1
    assert posted[0][0] == "m2: finished — your turn"

    # 3. CLANKER_AGY_NTFY_MUTE custom regex overrides CLANKER_NTFY_MUTE
    monkeypatch.setenv("CLANKER_NTFY_MUTE", "")
    monkeypatch.setenv("CLANKER_AGY_NTFY_MUTE", "interrupted")
    assert serve._ntfy_muted("p-agy: interrupted", agent="agy") is True
    assert serve._ntfy_muted("p-agy: finished — your turn", agent="agy") is False
