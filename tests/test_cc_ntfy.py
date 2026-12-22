"""Lifecycle tests for local Claude Code (`cc`) ntfy notifications, in the pattern of
tests/test_agy_ntfy.py (operator, 2026-12-22: "make it bullet proof and make it
perfect like agy").

Covers `_monitor_cc_step(...)`, the deterministic state machine of one tick over the
local fleet, `_cc_rows(...)`, `_monitor_local_snapshot()` and `_monitor_tick(...)`:
  - behaviour moved out of `monitor_sessions` unchanged:
      * restart seeding (no stale spam on dashboard restart)
      * working -> idle 12s debounce + once-per-episode + re-arm
      * unwritten-turn flush hold up to `NOTIFY_FLUSH_SECS` (45s)
      * in-place rename rekeying (keeps the episode, no false vanish)
      * mid-work vanish alert (single and aggregated)
      * fan-out ping (once per working episode, screen read at most every 30s)
      * parked trust-dialog aggregate
      * registry-loss and vocabulary watches
      * mute, missing topic, cooldown, burst aggregate and retry through the gate
  - the differences from agy closed on 2026-12-22:
      1. a failed tmux read freezes the state (it is not an empty fleet)
      2. two claude panes in one tmux session reduce to the most urgent one
      3. mid-idle escalation: a dialog that opens with no working tick in between
      4. urgency: decision / error / limit ping at once, no 12s debounce
      5. a fault in one session, or in one half (cc / agy), leaves the rest running

No tmux, no live registry, no network: screens, transcripts and the phone are fakes.
"""

import asyncio
import json
import logging
import os
import subprocess
import sys
import tempfile
import types

import pytest

_OLD_DATA = os.environ.get("CLANKER_DATA")
os.environ["CLANKER_DATA"] = tempfile.mkdtemp(prefix="clk-ccntfy-test-")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import serve  # noqa: E402
import turns  # noqa: E402
from pings import PingGate  # noqa: E402

if _OLD_DATA is None:
    os.environ.pop("CLANKER_DATA", None)
else:
    os.environ["CLANKER_DATA"] = _OLD_DATA

_REAL_CLAUDE_REST = turns.claude_rest
_REAL_PENDING_DIALOG = turns.pending_dialog

FINISHED = "{} finished — your turn"
AGENTS_SCREEN = "⏺ Task(Audit the hooks)\n⏺ Task(Audit the tests)\n· 3 agents running"
TRUST_SCREEN = "Quick safety check: Is this a project you created or one you trust?\n❯ 1. Yes, I trust this folder"


def _unit(sid, status="busy", pane_id="%1", at=1000, window=0, pane=0, **rec_fields):
    """(pane, record) of one claude pane; status None = a claude pane with no registry record."""
    p = {"session": sid, "window": window, "pane": pane, "target": f"{sid}:{window}.{pane}",
         "title": "", "command": "claude", "width": 120, "height": 40, "attached": False,
         "pane_id": pane_id, "pane_pid": None}
    if status is None:
        return p, None
    rec = {"pid": 5000 + int(pane_id[1:]), "pane_id": pane_id, "tmux_session": sid,
           "status": status, "statusUpdatedAt": at, "updatedAt": at}
    rec.update(rec_fields)
    return p, rec


def _tmux_line(sid, pane_id="%1", cmd="claude", window=0, pane=0):
    return "\t".join([sid, str(window), str(pane), "title", cmd, "120", "40", "0", pane_id, "0"])


@pytest.fixture
def cc(monkeypatch):
    """A cc notifier with a fake phone (.posted), screens, transcripts and alerts."""
    ns = types.SimpleNamespace(
        posted=[], deliver=True, screens={}, captures=[], rest={}, dialogs={}, alerts=[],
        tmux=[], registry=[], agy=([], [], []), faults={},
    )

    async def fake_post(http, title, priority, tags, body, now, muted_until):
        ns.posted.append((title, priority, tags, body))
        return ns.deliver, muted_until

    def fake_capture(target, lines=5):
        ns.captures.append(target)
        return ns.screens.get(target, "")

    def fake_check_output(cmd, **kw):
        if isinstance(ns.tmux, Exception):
            raise ns.tmux
        return "\n".join(ns.tmux)

    async def fake_agy_snapshot(max_age=4.0):
        if isinstance(ns.agy, Exception):
            raise ns.agy
        return ns.agy

    monkeypatch.setattr(serve, "NTFY_TOPIC", "test-topic")
    monkeypatch.setattr(serve, "NOTIFY_COOLDOWN_SECS", 0)
    monkeypatch.setattr(serve, "_post_ntfy", fake_post)
    monkeypatch.delenv("CLANKER_NTFY_MUTE", raising=False)
    monkeypatch.delenv("CLANKER_AGY_NTFY_MUTE", raising=False)
    monkeypatch.setattr(serve, "capture_pane_tail", fake_capture)
    monkeypatch.setattr(turns, "claude_rest", lambda rec: ns.rest.get(rec.get("pane_id"), ("done", "All green.")))
    monkeypatch.setattr(turns, "pending_dialog", lambda rec: ns.dialogs.get(rec.get("pane_id")))
    monkeypatch.setattr(serve, "_sessions_dirs_label", lambda: "test-sessions")
    monkeypatch.setattr(serve, "_raise_alert", lambda **kw: ns.alerts.append(kw))
    monkeypatch.setattr(serve, "_renamed_to", lambda name, live=None: name)
    monkeypatch.setattr(serve.subprocess, "check_output", fake_check_output)
    monkeypatch.setattr(serve, "read_session_registry", lambda sessions_dir=None: list(ns.registry))
    monkeypatch.setattr(serve, "_agy_snapshot", fake_agy_snapshot)
    ns.state = serve._new_cc_monitor_state()
    ns.agy_state = serve._new_agy_monitor_state()
    ns.gate = PingGate()

    def step(now, *units):
        """One cc tick over the given (pane, record) units."""
        panes = [u[0] for u in units]
        registry = [u[1] for u in units if u[1] is not None]
        return asyncio.run(serve._monitor_cc_step(panes, registry, now, ns.state, ns.gate, None, 0.0))

    def tick(now):
        """One whole notifier tick (snapshot, cc, agy, the gate's due pings) at clock `now`."""
        return asyncio.run(serve._monitor_tick(
            ns.state, ns.agy_state, ns.gate, None, 0.0, ns.faults, clock=lambda: now))

    ns.step, ns.tick = step, tick
    ns.titles = lambda: [p[0] for p in ns.posted]
    return ns


# ── Behaviour moved out of monitor_sessions, unchanged ──────────────────────

def test_restart_seeding_never_spams_sessions_already_at_rest(cc):
    fleet = [
        _unit("s-idle", "idle", "%1"),
        _unit("s-dialog", "waiting", "%2", waitingFor="question"),
        _unit("s-norecord", None, "%3"),
    ]
    cc.step(100.0, *fleet)
    cc.step(200.0, *fleet)
    assert cc.posted == []


def test_working_to_idle_debounces_12s_and_rearms(cc):
    cc.step(100.0, _unit("a1", "busy"))
    cc.rest["%1"] = ("done", "build ok")
    cc.step(105.0, _unit("a1", "idle", at=2000))
    cc.step(116.0, _unit("a1", "idle", at=2000))            # still under 12s
    assert cc.posted == []
    cc.step(117.0, _unit("a1", "idle", at=2000))            # crosses 12s: fires once
    assert cc.posted == [(FINISHED.format("a1"), "default", "robot", "build ok")]
    cc.step(140.0, _unit("a1", "idle", at=2000))
    assert len(cc.posted) == 1
    # works again (a background shell counts as working), finishes a second turn: re-armed
    cc.step(150.0, _unit("a1", "shell", at=3000))
    cc.rest["%1"] = ("done", "deploy ok")
    cc.step(155.0, _unit("a1", "idle", at=4000))
    cc.step(168.0, _unit("a1", "idle", at=4000))
    assert len(cc.posted) == 2 and cc.posted[1][3] == "deploy ok"


def test_a_brief_pause_between_tool_calls_never_pings(cc):
    cc.step(100.0, _unit("a1", "busy"))
    cc.step(105.0, _unit("a1", "idle", at=2000))
    cc.step(110.0, _unit("a1", "busy", at=3000))            # back to work inside the debounce
    cc.step(120.0, _unit("a1", "busy", at=3000))
    cc.step(140.0, _unit("a1", "busy", at=3000))
    assert cc.posted == []


def test_a_question_in_the_last_message_is_asks_you(cc):
    cc.step(100.0, _unit("q1", "busy"))
    cc.rest["%1"] = ("waiting", "Should I push the branch?")
    cc.step(105.0, _unit("q1", "idle", at=2000))
    cc.step(118.0, _unit("q1", "idle", at=2000))
    assert cc.posted == [("q1: asks you", "high", "question", "Should I push the branch?")]


def test_an_unwritten_turn_holds_the_ping_until_it_is_written_or_45s(cc):
    cc.step(100.0, _unit("f1", "busy", "%1"), _unit("f2", "busy", "%2"))
    cc.rest["%1"] = cc.rest["%2"] = ("waiting", "your message has no reply yet")
    idle = [_unit("f1", "idle", "%1", at=2000), _unit("f2", "idle", "%2", at=2000)]
    cc.step(110.0, *idle)
    cc.step(130.0, *idle)                                   # past 12s, still held
    assert cc.posted == []
    cc.rest["%1"] = ("waiting", "Approve deploy?")          # f1's transcript is flushed
    cc.step(135.0, *idle)
    assert cc.posted == [("f1: asks you", "high", "question", "Approve deploy?")]
    cc.step(110.0 + serve.NOTIFY_FLUSH_SECS, *idle)         # f2: the hold ends, the ping is never lost
    assert len(cc.posted) == 2 and cc.posted[1][0] == FINISHED.format("f2")


def test_the_hold_reads_the_real_transcript(cc, monkeypatch, tmp_path):
    # no fake classifier: the registry record points at a transcript on disk
    monkeypatch.setattr(turns, "claude_rest", _REAL_CLAUDE_REST)
    sdir, proj = tmp_path / "sessions", tmp_path / "projects" / "-srv-app"
    sdir.mkdir()
    proj.mkdir(parents=True)
    log_path = proj / "sid-1.jsonl"

    def entry(kind, content):
        with open(log_path, "a") as f:
            f.write(json.dumps({"type": kind, "message": {"content": content}}) + "\n")

    entry("user", "run the deploy checks")
    fields = {"sessionId": "sid-1", "sessions_dir": str(sdir), "cwd": "/srv/app"}
    cc.step(100.0, _unit("t1", "busy", **fields))
    cc.step(105.0, _unit("t1", "idle", at=2000, **fields))
    cc.step(120.0, _unit("t1", "idle", at=2000, **fields))  # past 12s: the reply is not written yet
    assert cc.posted == []
    entry("assistant", [{"type": "text", "text": "Checks pass.\nShall I deploy to production?"}])
    cc.step(125.0, _unit("t1", "idle", at=2000, **fields))
    assert cc.posted == [("t1: asks you", "high", "question", "Shall I deploy to production?")]


def test_a_rename_in_place_rekeys_without_a_false_vanish(cc, monkeypatch):
    cc.step(100.0, _unit("old-cc", "busy"))
    monkeypatch.setattr(serve, "_renamed_to",
                        lambda name, live=None: "new-cc" if name == "old-cc" else name)
    cc.rest["%1"] = ("done", "renamed done")
    cc.step(105.0, _unit("new-cc", "idle", at=2000))
    assert cc.posted == []                                  # no "vanished mid-work"
    cc.step(120.0, _unit("new-cc", "idle", at=2000))        # the episode went on under the new name
    assert cc.posted == [(FINISHED.format("new-cc"), "default", "robot", "renamed done")]
    assert "old-cc" not in cc.state["prev_state"]


def test_a_session_that_vanishes_mid_work_alerts_single_and_aggregate(cc):
    cc.step(100.0, _unit("crash", "busy", "%1"), _unit("resting", "idle", "%2"))
    cc.step(105.0)
    assert cc.posted == [("crash vanished mid-work", "high", "skull",
                          "tmux pane(s) disappeared while working: crash")]
    cc.step(200.0, _unit("w1", "busy", "%1"), _unit("w2", "shell", "%2"))
    cc.step(205.0)
    assert cc.posted[1][0] == "2 sessions vanished mid-work"
    assert "w1" in cc.posted[1][3] and "w2" in cc.posted[1][3]
    assert cc.state["prev_state"] == {} and cc.state["waiting_since"] == {}


def test_fan_out_pings_once_per_working_episode(cc):
    cc.step(100.0, _unit("fan", "idle"))                    # seeded at rest
    cc.screens["fan:0.0"] = AGENTS_SCREEN
    cc.step(110.0, _unit("fan", "busy", at=2000))
    assert cc.posted == [("fan: 3 agent(s) fanned out", "low", "gear", "⏺ Task(Audit the tests)")]
    cc.step(115.0, _unit("fan", "busy", at=2000))
    cc.step(145.0, _unit("fan", "busy", at=2000))
    assert len(cc.posted) == 1                              # once per episode
    cc.step(150.0, _unit("fan", "idle", at=3000))
    cc.step(165.0, _unit("fan", "idle", at=3000))
    assert cc.titles()[1] == FINISHED.format("fan")
    cc.step(170.0, _unit("fan", "busy", at=4000))           # a new working episode fans out again
    assert cc.titles()[2] == "fan: 3 agent(s) fanned out"


def test_fan_out_reads_the_screen_at_most_every_30s_and_not_after_a_restart(cc):
    cc.screens["boot:0.0"] = AGENTS_SCREEN
    cc.step(100.0, _unit("boot", "busy"))                   # first seen working: its fan-out is old news
    cc.step(140.0, _unit("boot", "busy"))
    assert cc.posted == [] and cc.captures == []
    cc.step(200.0, _unit("slow", "idle", "%2"))
    cc.captures.clear()
    for now in (210.0, 215.0, 220.0, 235.0):                # working, no agents on screen
        cc.step(now, _unit("slow", "busy", "%2", at=2000))
    assert cc.captures == ["slow:0.0"]                      # one read in 30s
    cc.step(241.0, _unit("slow", "busy", "%2", at=2000))
    assert cc.captures == ["slow:0.0"] * 2


def test_parked_trust_dialog_panes_aggregate_into_one_ping(cc):
    fleet = [_unit("p1", None, "%1"), _unit("p2", None, "%2")]
    cc.step(100.0, *fleet)                                  # claude panes without a record, not parked
    cc.screens["p1:0.0"] = cc.screens["p2:0.0"] = TRUST_SCREEN
    cc.step(131.0, *fleet)                                  # the next screen check (30s) sees the dialog
    cc.step(170.0, *fleet)
    assert cc.posted == []                                  # collecting the wave
    cc.step(131.0 + serve.PARKED_AGGREGATE_SECS, *fleet)
    assert len(cc.posted) == 1
    title, prio, tags, body = cc.posted[0]
    assert (title, prio, tags) == ("2 sessions parked at Claude's trust dialog", "high", "lock")
    assert "clanker tmux accept-trust" in body and "p1, p2" in body
    cc.step(300.0, *fleet)
    assert len(cc.posted) == 1                              # once
    # a record appears (trust accepted): no longer parked
    cc.step(305.0, _unit("p1", "busy", "%1"), _unit("p2", None, "%2"))
    assert cc.state["parked"] == {"p2"}


def test_a_pane_already_parked_at_a_restart_is_not_pinged(cc):
    cc.screens["p1:0.0"] = TRUST_SCREEN
    cc.step(100.0, _unit("p1", None))
    cc.step(100.0 + serve.PARKED_AGGREGATE_SECS + 60, _unit("p1", None))
    assert cc.posted == [] and cc.state["parked"] == {"p1"}


def test_the_registry_and_vocabulary_watches_run_in_the_step(cc):
    fleet = [_unit("n1", None, "%1"), _unit("n2", None, "%2"), _unit("n3", None, "%3")]
    cc.step(100.0, *fleet)
    cc.step(100.0 + serve.REGISTRY_LOSS_GRACE_SECS + 1, *fleet)
    assert [a["alert_id"] for a in cc.alerts] == ["session-state-source-lost"]
    # an unknown status value: alerted, and treated as working, never as at rest
    cc.step(300.0, _unit("v1", "compacting", "%4"))
    assert cc.alerts[-1]["alert_id"] == "session-state-vocabulary-drift"
    assert cc.state["prev_state"]["v1"] == "working"
    cc.step(305.0, _unit("v1", "idle", "%4", at=2000))
    cc.step(320.0, _unit("v1", "idle", "%4", at=2000))
    assert cc.titles() == [FINISHED.format("v1")]           # it still pings when it settles


def test_the_operators_mute_is_honoured_by_title(cc, monkeypatch):
    # the planned setting: only fan-outs are muted, a finished turn is delivered
    monkeypatch.setenv("CLANKER_NTFY_MUTE", "fanned out")
    cc.step(100.0, _unit("m1", "idle"))
    cc.screens["m1:0.0"] = AGENTS_SCREEN
    cc.step(110.0, _unit("m1", "busy", at=2000))
    cc.step(150.0, _unit("m1", "idle", at=3000))
    cc.step(165.0, _unit("m1", "idle", at=3000))
    assert cc.titles() == [FINISHED.format("m1")]
    # the setting of 2026-11-18: finished turns are muted too, a dialog still gets through
    monkeypatch.setenv("CLANKER_NTFY_MUTE", "your turn|fanned out")
    cc.step(170.0, _unit("m1", "busy", at=4000))
    cc.rest["%1"] = ("done", "another turn")
    cc.step(175.0, _unit("m1", "idle", at=5000))
    cc.step(190.0, _unit("m1", "idle", at=5000))
    assert len(cc.posted) == 1
    cc.step(195.0, _unit("m1", "busy", at=6000))
    cc.dialogs["%1"] = "Ship it?"
    cc.step(200.0, _unit("m1", "waiting", at=7000, waitingFor="question"))
    cc.step(215.0, _unit("m1", "waiting", at=7000, waitingFor="question"))
    assert cc.titles()[1:] == ["m1: decision needed"]


def test_without_a_topic_nothing_is_sent_and_the_episode_still_closes(cc, monkeypatch):
    monkeypatch.setattr(serve, "NTFY_TOPIC", "")
    cc.step(100.0, _unit("n1", "busy"))
    cc.step(105.0, _unit("n1", "idle", at=2000))
    cc.step(120.0, _unit("n1", "idle", at=2000))
    cc.step(125.0)
    assert cc.posted == [] and cc.captures == []


def test_the_cooldown_holds_a_second_finished_ping_but_not_a_dialog(cc, monkeypatch):
    monkeypatch.setattr(serve, "NOTIFY_COOLDOWN_SECS", 600)
    cc.step(1000.0, _unit("c1", "busy"))
    cc.step(1005.0, _unit("c1", "idle", at=2000))
    cc.step(1020.0, _unit("c1", "idle", at=2000))
    assert len(cc.posted) == 1
    cc.step(1030.0, _unit("c1", "busy", at=3000))
    cc.rest["%1"] = ("done", "second turn")
    cc.step(1035.0, _unit("c1", "idle", at=4000))
    cc.step(1050.0, _unit("c1", "idle", at=4000))
    assert len(cc.posted) == 1                              # inside the cooldown
    cc.step(1055.0, _unit("c1", "busy", at=5000))
    cc.dialogs["%1"] = "Delete the branch?"
    cc.step(1060.0, _unit("c1", "waiting", at=6000, waitingFor="question"))
    cc.step(1075.0, _unit("c1", "waiting", at=6000, waitingFor="question"))
    assert cc.titles()[1:] == ["c1: decision needed"]       # as agy: urgency is not throttled


def test_a_burst_goes_out_as_one_aggregate_and_a_failed_ping_is_retried(cc):
    names = [f"b{i}" for i in range(6)]
    cc.tmux = [_tmux_line(n, f"%{i + 1}") for i, n in enumerate(names)]
    cc.registry = [_unit(n, "busy", f"%{i + 1}")[1] for i, n in enumerate(names)]
    cc.tick(100.0)
    for i, n in enumerate(names):
        cc.rest[f"%{i + 1}"] = ("done", f"{n} done")
    cc.registry = [_unit(n, "idle", f"%{i + 1}", at=2000)[1] for i, n in enumerate(names)]
    cc.tick(105.0)
    cc.tick(118.0)
    assert cc.titles() == [FINISHED.format(n) for n in names[:4]]      # the burst cap
    cc.tick(118.0 + cc.gate.window_s)
    assert cc.posted[4][0] == "2 sessions need you" and "b4: b4 done" in cc.posted[4][3]
    assert set(cc.state["last_ping"]) == set(names)
    # a delivery that fails is tried again by the tick's due pass
    cc.tmux, cc.posted[:] = [_tmux_line("r1", "%9")], []
    cc.registry = [_unit("r1", "busy", "%9")[1]]
    cc.tick(1000.0)
    cc.registry = [_unit("r1", "idle", "%9", at=3000)[1]]
    cc.tick(1005.0)
    cc.deliver = False
    cc.tick(1018.0)
    assert cc.titles() == [FINISHED.format("r1")] and "r1" not in cc.state["last_ping"]
    cc.deliver = True
    cc.tick(1018.0 + cc.gate.retry_after_s)
    assert cc.titles() == [FINISHED.format("r1")] * 2 and cc.state["last_ping"]["r1"] == 1048.0


# ── 1. A failed tmux read is not an empty fleet ─────────────────────────────

TMUX_CMD = ["tmux", "list-panes", "-a"]


def test_a_failed_tmux_read_is_told_from_no_panes(cc):
    cc.tmux = [_tmux_line("a", "%1"), _tmux_line("sh", "%2", cmd="bash")]
    panes, _reg = serve._monitor_local_snapshot()
    assert [p["session"] for p in panes] == ["a"]
    cc.tmux = subprocess.TimeoutExpired(TMUX_CMD, 5)        # this box at load 60-80
    assert serve._monitor_local_snapshot()[0] is None
    cc.tmux = subprocess.CalledProcessError(1, TMUX_CMD, stderr="lost server\n")
    assert serve._monitor_local_snapshot()[0] is None
    # tmux is not running: that is a true "no panes", not a failed read
    cc.tmux = subprocess.CalledProcessError(1, TMUX_CMD, stderr="no server running on /tmp/tmux-1000/default\n")
    assert serve._monitor_local_snapshot()[0] == []
    cc.tmux = subprocess.CalledProcessError(
        1, TMUX_CMD, stderr="error connecting to /tmp/tmux-1000/default (No such file or directory)\n")
    assert serve._monitor_local_snapshot()[0] == []


def test_list_panes_other_callers_still_get_a_list(cc):
    cc.tmux = [_tmux_line("a", "%1"), _tmux_line("web-1b7c0749", "%1"), _tmux_line("exe", "%2", cmd="claude.exe")]
    assert [(p["session"], p["command"]) for p in serve.list_panes()] == [("a", "claude"), ("exe", "claude")]
    for failure in (subprocess.TimeoutExpired(TMUX_CMD, 5),
                    subprocess.CalledProcessError(1, TMUX_CMD, stderr="no server running on /x\n"),
                    OSError("tmux: not found")):
        cc.tmux = failure
        assert serve.list_panes() == []


def test_a_failed_tmux_read_freezes_the_state_and_loses_no_ping(cc):
    cc.tmux = [_tmux_line("work", "%1"), _tmux_line("rest", "%2")]
    cc.registry = [_unit("work", "busy", "%1")[1], _unit("rest", "idle", "%2")[1]]
    cc.tick(100.0)
    cc.tmux = subprocess.TimeoutExpired(TMUX_CMD, 5)
    cc.tick(105.0)
    cc.tick(110.0)
    assert cc.posted == []                                  # no false "vanished mid-work"
    assert cc.state["prev_state"] == {"work": "working", "rest": "waiting"}
    # tmux answers again; the session that was working has finished meanwhile
    cc.tmux = [_tmux_line("work", "%1"), _tmux_line("rest", "%2")]
    cc.rest["%1"] = ("done", "finished during the outage")
    cc.registry = [_unit("work", "idle", "%1", at=2000)[1], _unit("rest", "idle", "%2")[1]]
    cc.tick(115.0)
    cc.tick(128.0)
    assert cc.posted == [(FINISHED.format("work"), "default", "robot", "finished during the outage")]


def test_a_frozen_step_keeps_a_running_debounce(cc):
    cc.step(100.0, _unit("d1", "busy"))
    cc.step(105.0, _unit("d1", "idle", at=2000))
    asyncio.run(serve._monitor_cc_step(None, [], 110.0, cc.state, cc.gate, None, 0.0))
    assert cc.state["waiting_since"] == {"d1": 105.0} and cc.posted == []
    cc.step(117.0, _unit("d1", "idle", at=2000))
    assert cc.titles() == [FINISHED.format("d1")]


def test_no_tmux_server_is_a_true_empty_fleet(cc):
    cc.tmux = [_tmux_line("w1", "%1"), _tmux_line("w2", "%2")]
    cc.registry = [_unit("w1", "busy", "%1")[1], _unit("w2", "busy", "%2")[1]]
    cc.tick(100.0)
    cc.tmux = subprocess.CalledProcessError(1, TMUX_CMD, stderr="no server running on /tmp/tmux-1000/default\n")
    cc.registry = []
    cc.tick(105.0)
    assert cc.titles() == ["2 sessions vanished mid-work"]  # the freeze never hides a dead tmux


# ── 2. Two claude panes in one tmux session ─────────────────────────────────

def test_cc_rows_reduce_a_session_to_its_most_urgent_pane():
    def rows(*units):
        return serve._cc_rows([u[0] for u in units], [u[1] for u in units if u[1] is not None])

    one = rows(_unit("solo", "idle", "%1"))
    assert [(r["name"], r["state"], r["pane"]["pane_id"]) for r in one] == [("solo", "waiting", "%1")]
    # a dialog outranks a working pane, which outranks a pane at rest, which outranks no record
    r = rows(_unit("duo", "busy", "%1"), _unit("duo", "waiting", "%2", pane=1), _unit("duo", "idle", "%3", pane=2))
    assert len(r) == 1 and (r[0]["state"], r[0]["pane"]["pane_id"], r[0]["dialog"]) == ("waiting", "%2", True)
    r = rows(_unit("duo", "idle", "%1"), _unit("duo", "shell", "%2", pane=1), _unit("duo", None, "%3", pane=2))
    assert (r[0]["state"], r[0]["pane"]["pane_id"], r[0]["dialog"]) == ("working", "%2", False)
    r = rows(_unit("duo", None, "%1"), _unit("duo", "idle", "%2", pane=1))
    assert (r[0]["state"], r[0]["pane"]["pane_id"]) == ("waiting", "%2")
    # all at rest: the pane whose status changed last speaks for the session
    r = rows(_unit("duo", "idle", "%1", at=5000), _unit("duo", "idle", "%2", at=9000, pane=1))
    assert r[0]["pane"]["pane_id"] == "%2" and r[0]["rec"]["statusUpdatedAt"] == 9000
    # a status that is not a known string is working, never at rest, and never raises
    r = rows(_unit("odd", ["busy"], "%1"), _unit("new", "compacting", "%2"), _unit("none", "", "%3"))
    assert [x["state"] for x in r] == ["working"] * 3


@pytest.mark.parametrize("order", ["working-first", "dialog-first"])
def test_a_dialog_in_one_pane_is_not_hidden_by_a_working_sibling(cc, order):
    def fleet(second):
        units = [_unit("duo", "busy", "%1"), second]
        return units if order == "working-first" else units[::-1]

    cc.step(100.0, *fleet(_unit("duo", "busy", "%2", pane=1)))
    cc.dialogs["%2"] = "Overwrite the config?"
    dialog = _unit("duo", "waiting", "%2", at=2000, pane=1, waitingFor="question")
    for now in (105.0, 110.0, 115.0, 120.0, 125.0):
        cc.step(now, *fleet(dialog))
    assert cc.posted == [("duo: decision needed", "max", "warning", "Overwrite the config?")]


def test_a_session_works_while_any_pane_works_and_vanishes_mid_work(cc):
    fleet = [_unit("duo", "busy", "%1"), _unit("duo", "idle", "%2", pane=1)]
    cc.step(100.0, *fleet)
    cc.step(105.0, *fleet)
    assert cc.state["prev_state"] == {"duo": "working"}
    cc.step(110.0)
    assert cc.titles() == ["duo vanished mid-work"]


def test_two_panes_ping_once_for_the_pane_that_settled_last(cc):
    cc.rest["%1"], cc.rest["%2"] = ("done", "old news from pane one"), ("done", "pane two just finished")
    resting = _unit("duo", "idle", "%1", at=1000)
    cc.step(100.0, resting, _unit("duo", "busy", "%2", pane=1))
    for now in (105.0, 110.0, 115.0, 120.0):                # one pane works on: the session works
        cc.step(now, resting, _unit("duo", "busy", "%2", pane=1))
    assert cc.posted == []
    done = _unit("duo", "idle", "%2", at=9000, pane=1)
    cc.step(200.0, resting, done)
    cc.step(205.0, resting, done)
    assert cc.posted == []                                  # the debounce starts when the last pane rests
    cc.step(212.0, resting, done)
    cc.step(230.0, resting, done)
    assert cc.posted == [(FINISHED.format("duo"), "default", "robot", "pane two just finished")]


# ── 3. Mid-idle escalation ──────────────────────────────────────────────────

def test_a_dialog_that_opens_at_rest_pings_with_no_working_tick_between(cc):
    cc.step(100.0, _unit("s1", "idle", at=1000))            # seeded at rest on restart
    assert cc.posted == []
    cc.dialogs["%1"] = "Apply the migration?"
    cc.step(105.0, _unit("s1", "waiting", at=2000, waitingFor="question"))
    assert cc.posted == [("s1: decision needed", "max", "warning", "Apply the migration?")]
    cc.step(110.0, _unit("s1", "waiting", at=2000, waitingFor="question"))
    cc.step(140.0, _unit("s1", "waiting", at=2000, waitingFor="question"))
    assert len(cc.posted) == 1                              # the same dialog pings once


def test_a_second_dialog_between_two_polls_pings_again(cc):
    cc.step(100.0, _unit("s1", "busy"))
    cc.dialogs["%1"] = "Deploy to production?"
    cc.step(105.0, _unit("s1", "waiting", at=2000, waitingFor="question"))
    assert cc.titles() == ["s1: decision needed"]
    # dialog A answered and dialog B opened inside one 5s poll: the status reads
    # "waiting" on both ticks, the registry's statusUpdatedAt tells them apart
    cc.dialogs["%1"] = "Restart the service too?"
    cc.step(110.0, _unit("s1", "waiting", at=3000, waitingFor="question"))
    assert [p[3] for p in cc.posted] == ["Deploy to production?", "Restart the service too?"]
    cc.step(115.0, _unit("s1", "waiting", at=3000, waitingFor="question"))
    assert len(cc.posted) == 2


def test_a_dialog_already_open_at_a_restart_is_seeded_then_a_new_one_pings(cc):
    cc.dialogs["%1"] = "Old question?"
    cc.step(100.0, _unit("s1", "waiting", at=1000, waitingFor="question"))
    cc.step(130.0, _unit("s1", "waiting", at=1000, waitingFor="question"))
    assert cc.posted == []
    cc.dialogs["%1"] = "New question?"
    cc.step(135.0, _unit("s1", "waiting", at=2000, waitingFor="question"))
    assert [p[3] for p in cc.posted] == ["New question?"]


def test_a_reopened_dialog_with_the_same_text_is_a_duplicate(cc):
    cc.step(100.0, _unit("s1", "busy"))
    cc.dialogs["%1"] = "Bash: Restart ntfy"
    cc.step(105.0, _unit("s1", "waiting", at=2000, waitingFor="permission"))
    cc.step(110.0, _unit("s1", "waiting", at=3000, waitingFor="permission"))   # a new episode, the same words
    assert len(cc.posted) == 1                              # the gate's 4h dedupe (lib/pings.py)


def test_a_turn_too_short_to_see_does_not_ping_finished(cc):
    # idle -> busy -> idle inside one poll: statusUpdatedAt changes, no working tick is
    # seen. Not pinged today and not pinged now (pinging it is a proposal, not built).
    cc.step(100.0, _unit("s1", "idle", at=1000))
    cc.step(105.0, _unit("s1", "idle", at=2000))
    cc.step(130.0, _unit("s1", "idle", at=2000))
    assert cc.posted == []


# ── 4. Urgency: decision / error / limit ping at once ───────────────────────

def test_working_to_a_dialog_pings_on_the_same_tick(cc):
    cc.step(100.0, _unit("d1", "busy"))
    cc.dialogs["%1"] = "Bash: git push --force"
    cc.step(101.0, _unit("d1", "waiting", at=2000, waitingFor="permission"))
    assert cc.posted == [("d1: decision needed", "max", "warning", "Bash: git push --force")]


def test_an_api_error_and_a_usage_limit_ping_at_once(cc):
    cc.step(100.0, _unit("e1", "busy", "%1"), _unit("l1", "busy", "%2"), _unit("ok", "busy", "%3"))
    cc.rest["%1"] = ("error", "API Error: 529 overloaded")
    cc.rest["%2"] = ("limit", "You've hit your weekly limit · resets 12am (UTC)")
    cc.step(101.0, _unit("e1", "idle", "%1", at=2000), _unit("l1", "idle", "%2", at=2000),
            _unit("ok", "idle", "%3", at=2000))
    assert cc.posted == [
        ("e1: erroring", "high", "rotating_light", "API Error: 529 overloaded"),
        ("l1: usage limit hit", "default", "hourglass_flowing_sand",
         "You've hit your weekly limit · resets 12am (UTC)"),
    ]                                                       # the plain finish still waits its 12s
    cc.step(113.0, _unit("e1", "idle", "%1", at=2000), _unit("l1", "idle", "%2", at=2000),
            _unit("ok", "idle", "%3", at=2000))
    assert cc.titles()[2:] == [FINISHED.format("ok")]


def test_an_error_written_late_pings_as_soon_as_the_transcript_has_it(cc):
    cc.step(100.0, _unit("e1", "busy"))
    cc.rest["%1"] = ("waiting", "your message has no reply yet")     # idle, the error entry not flushed
    cc.step(101.0, _unit("e1", "idle", at=2000))
    assert cc.posted == []
    cc.rest["%1"] = ("error", "API Error: 500")
    cc.step(106.0, _unit("e1", "idle", at=2000))
    assert cc.titles() == ["e1: erroring"]


def test_a_screen_that_only_mentions_a_limit_is_not_urgent(cc):
    # 2026-11-30: the pane's wording also matches prose; only the transcript makes it urgent
    cc.screens["p1:0.0"] = "The weekly limit resets at 3am, so the batch waits."
    cc.step(100.0, _unit("p1", "busy"))
    cc.step(101.0, _unit("p1", "idle", at=2000))
    assert cc.posted == []
    cc.step(114.0, _unit("p1", "idle", at=2000))
    assert cc.titles() == [FINISHED.format("p1")]


# ── 5. One fault never takes the others down ────────────────────────────────

def test_a_session_that_raises_does_not_stop_the_others(cc, monkeypatch, caplog):
    real_ping = serve._session_ping

    def flaky_ping(sid, tail, rec):
        if sid == "bad" and cc.rest.get("boom"):
            raise RuntimeError("classifier exploded")
        return real_ping(sid, tail, rec)

    monkeypatch.setattr(serve, "_session_ping", flaky_ping)
    cc.rest["boom"] = True
    cc.step(100.0, _unit("bad", "busy", "%1"), _unit("good", "busy", "%2"))
    idle = [_unit("bad", "idle", "%1", at=2000), _unit("good", "idle", "%2", at=2000)]
    cc.step(105.0, *idle)
    with caplog.at_level(logging.WARNING, logger="clanker.serve"):
        cc.step(118.0, *idle)
        assert cc.titles() == [FINISHED.format("good")]     # the later session still pings
        for now in (123.0, 128.0, 133.0):
            cc.step(now, *idle)
        faults = [r for r in caplog.records if "bad" in r.getMessage() and r.exc_info]
        assert len(faults) == 1                             # never silent, one traceback a minute
        cc.step(118.0 + 61, *idle)
        assert len([r for r in caplog.records if "bad" in r.getMessage() and r.exc_info]) == 2
    cc.rest["boom"] = False                                 # the fault clears: its ping was not lost
    cc.step(190.0, *idle)
    assert cc.titles() == [FINISHED.format("good"), FINISHED.format("bad")]


def test_a_broken_watch_does_not_stop_the_sessions(cc, monkeypatch, caplog):
    monkeypatch.setattr(serve, "_registry_watch", lambda *a, **k: 1 / 0)
    monkeypatch.setattr(serve, "_vocab_watch", lambda *a, **k: 1 / 0)
    with caplog.at_level(logging.WARNING, logger="clanker.serve"):
        cc.step(100.0, _unit("s1", "busy"))
        cc.step(105.0, _unit("s1", "idle", at=2000))
        cc.step(118.0, _unit("s1", "idle", at=2000))
    assert cc.titles() == [FINISHED.format("s1")]
    assert any(r.exc_info for r in caplog.records)


def test_a_cc_fault_does_not_stop_agy_and_an_agy_fault_does_not_stop_cc(cc, monkeypatch, caplog):
    agy_row = {"name": "p-agy", "state": "working", "substate": "", "detail": "", "agents": 0,
               "agy": 1, "host": "agyhost", "turn_unwritten": False}
    cc.agy = ([agy_row], [], [])
    cc.tmux = [_tmux_line("s1", "%1")]
    cc.registry = [_unit("s1", "busy", "%1")[1]]
    cc.tick(100.0)
    # the cc half raises on every tick: agy's decision still reaches the phone
    real_cc_step = serve._monitor_cc_step

    async def broken_cc_step(*a, **k):
        raise RuntimeError("cc half is broken")

    monkeypatch.setattr(serve, "_monitor_cc_step", broken_cc_step)
    cc.agy = ([dict(agy_row, state="decision", detail="run_command: make deploy")], [], [])
    with caplog.at_level(logging.WARNING, logger="clanker.serve"):
        cc.tick(105.0)
        cc.tick(110.0)
    assert cc.titles() == ["p-agy: decision needed"]
    assert len([r for r in caplog.records if r.exc_info]) == 1          # logged, at a limited rate
    # the agy half raises: the cc session's dialog still reaches the phone
    monkeypatch.setattr(serve, "_monitor_cc_step", real_cc_step)
    cc.agy = RuntimeError("agy snapshot is broken")
    cc.dialogs["%1"] = "Merge to main?"
    cc.registry = [_unit("s1", "waiting", "%1", at=2000, waitingFor="question")[1]]
    cc.tick(200.0)
    assert cc.titles() == ["p-agy: decision needed", "s1: decision needed"]
