"""The notifier of local Claude Code (`cc`) sessions, end to end: real transcript lines and
registry records on disk -> lib/turnwatch.py -> the ledger -> a fake phone.

Operator, 2026-12-23: "find the bullet proof implementation". 41 pings had gone out for
about 1118 finished turns in 48 h, because a turn end was inferred from the registry's
status, which stays `shell` while a background command runs and `busy` while an agent
does. The record shapes below are copied from Claude Code 2.1.354.

`CcNotifier.tick` runs whole, with its thread and a fake clock. No tmux, no network.
"""
import asyncio
import atexit
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
from datetime import datetime, timezone

import pytest

_OLD_DATA = os.environ.get("CLANKER_DATA")
_IMPORT_TMP = tempfile.mkdtemp(prefix="clk-ccntfy-test-")
atexit.register(shutil.rmtree, _IMPORT_TMP, True)
os.environ["CLANKER_DATA"] = _IMPORT_TMP
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import pingledger  # noqa: E402
import serve  # noqa: E402

if _OLD_DATA is None:
    os.environ.pop("CLANKER_DATA", None)
else:
    os.environ["CLANKER_DATA"] = _OLD_DATA

AGENTS_SCREEN = "⏺ Task(Audit the hooks)\n⏺ Task(Audit the tests)\n· 3 agents running"
TRUST_SCREEN = "Quick safety check: Is this a project you created or one you trust?\n❯ 1. Yes, I trust this folder"
T0 = 1_798_000_000.0                      # the ledger is made at T0; a test's times are offsets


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


class Session:
    """One Claude session: its registry record, and its transcript written line by line."""
    n = 0

    def __init__(self, ns, name, pane=True, **fields):
        Session.n += 1
        self.ns, self.name, self.k = ns, name, 0
        self.sid = f"{Session.n:08x}-0000-4000-8000-000000000000"
        self.pane_id = f"%{Session.n}" if pane else None
        self.rec = {"pid": 7000 + Session.n, "sessionId": self.sid, "cwd": "/srv/app", "name": name,
                    "kind": "interactive" if pane else "bg", "entrypoint": "cli", "status": "idle",
                    "statusUpdatedAt": T0 * 1000, "sessions_dir": str(ns.cfg / "sessions"),
                    "pane_id": self.pane_id, "tmux_session": name if pane else None, **fields}
        self.path = ns.cfg / "projects" / "-srv-app" / f"{self.sid}.jsonl"
        self.path.touch()
        ns.sessions.append(self)

    def status(self, status, at, **kw):
        self.rec.update(status=status, statusUpdatedAt=(T0 + at) * 1000, **kw)
        return self

    def line(self, at, **e):
        self.k += 1
        stamp = datetime.fromtimestamp(T0 + at, timezone.utc).isoformat().replace("+00:00", "Z")
        with open(self.path, "a") as f:
            f.write(json.dumps({"isSidechain": False, "uuid": f"{self.sid}:{self.k}", "timestamp": stamp,
                                "sessionId": self.sid, **e}, separators=(",", ":")) + "\n")
        return self

    # what starts or feeds a turn
    def human(self, at, text="do it"):
        self.rec["promptedAt"] = (T0 + at) * 1000
        return self.line(at, type="user", promptSource="typed", origin={"kind": "human"},
                         message={"role": "user", "content": text})

    def human_mid_turn(self, at, text="and also this"):
        self.rec["promptedAt"] = (T0 + at) * 1000
        return self.line(at, type="attachment", attachment={
            "type": "queued_command", "prompt": text, "commandMode": "prompt", "humanTurn": True,
            "origin": {"kind": "human"}})

    def task(self, at, task="b1", status="completed"):
        return self.line(at, type="user", promptSource="system", origin={"kind": "task-notification"}, message={
            "role": "user", "content": f"<task-notification>\n<task-id>{task}</task-id>\n<status>{status}</status>"
                                       "\n</task-notification>"})

    def peer(self, at):
        return self.line(at, type="user", isMeta=True, promptSource="system", origin={"kind": "peer"}, message={
            "role": "user", "content": "Another Claude session sent a message:\n<agent-message from=\"x\">hi"})

    # what the session does
    def background(self, at, task="b1"):
        self.tool(at, "Bash", {"command": "sleep 90", "run_in_background": True})
        return self.line(at + 0.1, type="user", toolUseResult={"backgroundTaskId": task}, message={
            "role": "user", "content": [{"type": "tool_result", "tool_use_id": f"tu{self.k}",
                                         "content": f"Command running in background with ID: {task}"}]})

    def tool(self, at, name, inp):
        return self.line(at, type="assistant", message={"id": f"msg_{self.sid[:8]}_{self.k}", "stop_reason": "tool_use",
                         "content": [{"type": "tool_use", "id": f"tu{self.k + 1}", "name": name, "input": inp}]})

    def say(self, at, text, end=True, agents=None, **kw):
        """The last message of a turn: thinking and text are two lines with one id."""
        mid = f"msg_{self.sid[:8]}_{self.k}"
        self.line(at, type="assistant", message={"id": mid, "stop_reason": "end_turn",
                                                 "content": [{"type": "thinking", "thinking": ""}]})
        self.line(at, type="assistant", message={"id": mid, "stop_reason": "end_turn",
                                                 "content": [{"type": "text", "text": text}]}, **kw)
        return self.over(at + 0.4, agents) if end else self

    def over(self, at, agents=None):
        self.line(at, type="system", subtype="stop_hook_summary", hookCount=2)
        return self.line(at, type="system", subtype="turn_duration", durationMs=1000,
                         **({"pendingBackgroundAgentCount": agents} if agents else {}))

    def api_error(self, at, text, code):
        return self.line(at, type="assistant", isApiErrorMessage=True, error=code, message={
            "id": f"syn{self.k}", "model": "<synthetic>", "stop_reason": "stop_sequence",
            "content": [{"type": "text", "text": text}]})


@pytest.fixture
def cc(monkeypatch, tmp_path):
    """A notifier with a fake phone (.posted), screens, tmux and registry."""
    ns = types.SimpleNamespace(posted=[], deliver=True, screens={}, captures=[], alerts=[], sessions=[],
                               units=[], tmux=None, agy=([], [], []), cfg=tmp_path / "cfg")
    (ns.cfg / "sessions").mkdir(parents=True)
    (ns.cfg / "projects" / "-srv-app").mkdir(parents=True)

    async def fake_post(http, title, priority, tags, body, now, muted_until):
        ns.posted.append((title, priority, tags, body))
        return ns.deliver, muted_until

    def fake_capture(target, lines=5):
        ns.captures.append(target)
        return ns.screens.get(target, "")

    def fake_check_output(cmd, **kw):
        if isinstance(ns.tmux, Exception):
            raise ns.tmux
        lines = ns.tmux if ns.tmux is not None else [
            _tmux_line(p["session"], p["pane_id"], window=p["window"], pane=p["pane"]) for p, _r in ns.units
        ] + [_tmux_line(s.name, s.pane_id) for s in ns.sessions if s.pane_id]
        return "\n".join(lines)

    async def fake_agy_snapshot(max_age=4.0):
        if isinstance(ns.agy, Exception):
            raise ns.agy
        return ns.agy

    def registry(sessions_dir=None):
        return [json.loads(json.dumps(s.rec)) for s in ns.sessions] + [r for _p, r in ns.units if r]

    monkeypatch.setattr(serve, "NTFY_TOPIC", "test-topic")
    monkeypatch.setattr(serve, "FLEET_WATCH_SECS", 0)       # tmux at every tick
    monkeypatch.setattr(serve, "_post_ntfy", fake_post)
    monkeypatch.delenv("CLANKER_NTFY_MUTE", raising=False)
    monkeypatch.delenv("CLANKER_AGY_NTFY_MUTE", raising=False)
    monkeypatch.setattr(serve, "capture_pane_tail", fake_capture)
    monkeypatch.setattr(serve, "_sessions_dirs_label", lambda: "test-sessions")
    monkeypatch.setattr(serve, "_raise_alert", lambda **kw: ns.alerts.append(kw))
    monkeypatch.setattr(serve, "_renamed_to", lambda name, live=None: name)
    monkeypatch.setattr(serve.subprocess, "check_output", fake_check_output)
    monkeypatch.setattr(serve, "read_session_registry", registry)
    monkeypatch.setattr(serve, "_agy_snapshot", fake_agy_snapshot)
    ns.registry = registry
    ns.session = lambda name, **kw: Session(ns, name, **kw)
    ns.titles = lambda: [p[0] for p in ns.posted]
    ns.db = str(tmp_path / "pings.db")

    def start(at=0.0):
        ns.notifier = serve.CcNotifier(pingledger.Ledger(ns.db, now=T0 + at))

    def tick(at):
        asyncio.run(ns.notifier.tick(None, clock=lambda: T0 + at))

    def until(a, b, step=3.0):
        while a <= b:
            tick(a)
            a += step

    def step(at, *units):
        ns.units = list(units)
        tick(at)

    def row(key_like="%"):
        return [dict(r) for r in ns.notifier.ledger.db.execute(
            "SELECT * FROM turns WHERE key LIKE ? ORDER BY t_end", (key_like,))]

    ns.start, ns.tick, ns.until, ns.step, ns.rows = start, tick, until, step, row
    start()
    return ns


# ── The operator's message is answered: always one ping ─────────────────────

def test_a_turn_that_ends_with_a_background_command_running_pings(cc):
    # the cause of 2026-12-23: status `shell` counted as working
    s = cc.session("a1").status("busy", 1).human(1).background(3)
    cc.tick(4)
    assert cc.posted == []
    s.say(5, "Started it.").status("shell", 5)
    cc.tick(6)
    assert cc.posted == [("a1 answered — work goes on", "default", "speech_balloon", "Started it.")]
    cc.until(9, 90)
    assert len(cc.posted) == 1                              # once, however long the command runs
    s.status("busy", 95).task(95).say(97, "It is over.").status("idle", 97)
    cc.until(98, 120)
    assert cc.posted[1:] == [("a1 finished — your turn", "default", "robot", "It is over.")]


def test_a_turn_that_ends_with_an_agent_running_pings(cc):
    # the other half of it: with an agent, the status never leaves `busy`
    s = cc.session("a1").status("busy", 1).human(1)
    s.say(5, "Agent started.", agents=1)
    cc.tick(6)
    assert cc.titles() == ["a1 answered — work goes on"]


def test_a_plain_finish_pings_on_the_next_tick(cc):
    cc.session("a1").human(1).say(5, "All green.").status("idle", 5)
    cc.tick(6)
    assert cc.posted == [("a1 finished — your turn", "default", "robot", "All green.")]


def test_a_question_carries_its_text_and_high_priority(cc):
    cc.session("q1").human(1).say(5, "Checks pass.\n**Shall I deploy `v0.7`?** It takes a minute.")
    cc.tick(6)
    assert cc.posted == [("q1: asks you", "high", "question", "Shall I deploy v0.7?")]


def test_the_card_asks_too_while_other_work_goes_on(cc, monkeypatch):
    monkeypatch.setenv("CLANKER_DATA", os.path.dirname(cc.db))
    cards = lambda: {c["session"]: (c["state"], c["substate"], c["detail"])
                     for c in serve._collect_local_status()[0] if c["session"] in ("q1", "q2", "w1", "w2")}
    monkeypatch.setattr(serve.claude_registry, "read_all", lambda *a: cc.registry())
    monkeypatch.setattr(serve, "account_fields", lambda *a, **k: {})
    q = cc.session("q1").status("busy", 1).human(1).background(3).say(5, "Built. Shall I deploy it?").status("shell", 5)
    cc.session("q2", pane=False).status("busy", 1).human(1).say(5, "Which one do you want?", agents=1)
    cc.session("w1").status("busy", 1).human(1).background(3).say(5, "Started it.").status("shell", 5)
    cc.session("w2").status("busy", 1).human(1).say(5, "Agents running.", agents=1).status("busy", 5)
    cc.tick(6)
    monkeypatch.setattr(serve, "paneless_sessions", lambda reg, matched, annotate: [
        {"session": r["name"], "state": serve.record_state(r), "substate": "", "detail": "", **annotate(r)}
        for r in reg if not r.get("pane_id")])
    assert cards() == {
        "q1": ("waiting", "shells", "Shall I deploy it?"),
        "q2": ("waiting", "question", "Which one do you want?"),
        "w1": ("done", "shells", "Started it."),
        "w2": ("working", "", ""),
    }
    q.human(20, "yes").status("busy", 20)                   # answered: it works again, on the next tick
    cc.tick(21)
    assert cards()["q1"] == ("working", "", "")


def test_a_session_without_a_pane_tells_why_it_rests(cc):
    done = cc.session("bg", pane=False).human(1).say(5, "All green.").status("idle", 5)
    asks = cc.session("bg2", pane=False).human(1).say(5, "Shall I deploy it?").status("idle", 5)
    busy = cc.session("bg3", pane=False).status("busy", 1)
    assert serve._paneless_rest(done.rec) == {"state": "done", "substate": "", "detail": "All green.", "preview": "All green."}
    assert (serve._paneless_rest(asks.rec)["state"], serve._paneless_rest(asks.rec)["substate"]) == ("waiting", "question")
    assert serve._paneless_rest(busy.rec) == {}


def test_a_tap_on_a_ping_opens_its_session(cc, monkeypatch):
    links = []

    async def send(http, title, prio, tags, body, now, muted_until, agent="cc", click=None, **kw):
        links.append((title, click))
        return True, muted_until

    monkeypatch.setattr(serve, "_send_ntfy", send)
    monkeypatch.setattr(serve, "BASE_URL", "https://dash.example/")
    cc.session("a 1").human(1).say(5, "Done.").status("idle", 5)
    b = cc.session("in the background", pane=False).human(1).say(5, "Done too.").status("idle", 5)
    cc.tick(6)
    assert sorted(c for _t, c in links) == ["https://dash.example/#s=a%201", f"https://dash.example/#s=bg-{b.sid[:8]}"]
    links.clear()
    for i in range(5):
        cc.session(f"m{i}").human(11).say(15, "Done.").status("idle", 15)
    cc.tick(16)
    assert links == [("5 sessions need you", "https://dash.example/")]


def test_the_link_goes_out_as_ntfys_click_header(monkeypatch):
    seen = []

    class Http:
        def post(self, url, data=None, headers=None, timeout=None):
            seen.append(headers)
            return self
        async def __aenter__(self):
            return types.SimpleNamespace(status=200)
        async def __aexit__(self, *a):
            return False

    async def token():
        return ""

    monkeypatch.setattr(serve, "_get_ntfy_token", token)
    monkeypatch.delenv("CLANKER_NTFY_MUTE", raising=False)
    monkeypatch.setattr(serve, "NTFY_TOPIC", "test-topic")
    for click in ("https://dash.example/#s=a", None):
        assert asyncio.run(serve._send_ntfy(Http(), "t", "high", "x", "b", 0, 0, click=click))[0]
    assert seen[0]["Click"] == "https://dash.example/#s=a" and "Click" not in seen[1]
    assert asyncio.run(serve._send_ntfy(Http(), "t", "high", "x", "b", 0, 0, wake=False))[0]
    assert seen[2]["Firebase"] == "no" and "Firebase" not in seen[0] and "UnifiedPush" not in seen[2]


def test_updates_leave_the_wakes_of_an_iphone_to_the_questions(cc, monkeypatch):
    # ntfy.sh wakes the iPhone app 250 times a day at most
    wakes = []

    async def send(http, title, prio, tags, body, now, muted, agent="cc", click=None, wake=True, **kw):
        wakes.append((title, wake))
        return True, muted

    monkeypatch.setattr(serve, "_send_ntfy", send)
    monkeypatch.setattr(serve, "UPDATE_WAKES", 1)
    a = cc.session("a").status("busy", 1).task(1).say(3, "One.", agents=1)
    cc.tick(4)
    cc.session("b").status("busy", 201).task(201).say(203, "Two.", agents=1)
    cc.tick(204)
    a.task(430).say(432, "May I delete volume B?", agents=1)
    cc.tick(434)
    assert wakes == [("a: update", False), ("b: update", False), ("a: asks you", True)]


def test_the_same_answer_twice_is_two_pings(cc):
    # the old gate dropped the second one for 4 h as a duplicate
    s = cc.session("a1").human(1).say(5, "Done.")
    cc.tick(6)
    s.human(10).say(12, "Done.")
    cc.tick(13)
    assert cc.titles() == ["a1 finished — your turn"] * 2


def test_a_claude_bg_session_and_one_outside_tmux_ping(cc):
    cc.session("night build <x>", pane=False).human(1).say(5, "Built.")
    cc.tick(6)
    assert cc.titles() == ["night build x finished — your turn"]


def test_a_message_given_to_a_running_turn_makes_it_the_operators(cc):
    cc.session("a1").status("shell", 1).task(1).human_mid_turn(3).say(5, "Added that too.").status("shell", 5)
    cc.tick(6)
    assert cc.titles() == ["a1 answered — work goes on"]


def test_no_ping_when_the_operator_has_written_again(cc):
    s = cc.session("a1").human(1).say(5, "First.", end=False)
    s.human(6, "wait, also this")                           # queued: the next turn starts at once
    cc.tick(7)
    assert cc.posted == [] and [r["status"] for r in cc.rows()] == ["skip"]
    s.say(9, "Both done.")
    cc.tick(10)
    assert [p[3] for p in cc.posted] == ["Both done."]


def test_an_interrupted_turn_is_silent(cc):
    s = cc.session("a1").human(1).tool(2, "Bash", {"command": "x"})
    s.line(4, type="user", message={"role": "user", "content": [{"type": "text", "text": "[Request interrupted by user]"}]})
    s.status("idle", 4)
    cc.until(5, 60)
    assert cc.posted == []


def test_a_local_command_is_no_turn_of_the_operator(cc):
    s = cc.session("a1").status("busy", 1)
    s.line(1, type="user", message={"role": "user", "content": "<command-name>/model</command-name>"})
    s.line(1, type="user", message={"role": "user", "content": "<local-command-stdout>Set model</local-command-stdout>"})
    s.task(5).say(6, "Still running.", agents=1).status("busy", 6)
    cc.until(7, 40)
    assert cc.titles() == ["a1: update"]                    # not "answered"


# ── Dialogs, errors, limits ─────────────────────────────────────────────────

def test_a_dialog_pings_at_once_with_its_question(cc):
    s = cc.session("d1").human(1).tool(3, "AskUserQuestion", {"questions": [{"question": "Red or blue?"}]})
    s.status("waiting", 3, waitingFor="input needed")
    cc.tick(4)
    assert cc.posted == [("d1: decision needed", "max", "warning", "Red or blue?")]
    cc.until(7, 60)
    assert len(cc.posted) == 1
    s.status("waiting", 61)                                 # answered, and the next one opened between two ticks
    cc.tick(62)
    assert len(cc.posted) == 2


def test_a_dialog_whose_text_is_not_written_yet_waits_4_seconds_at_most(cc):
    s = cc.session("d1").human(1).status("waiting", 3, waitingFor="permission prompt")
    cc.tick(4)
    assert cc.posted == []
    cc.tick(8)
    assert cc.posted == [("d1: decision needed", "max", "warning", "waiting for: permission prompt")]


def test_an_api_error_and_a_usage_limit_ping(cc):
    cc.session("e1").human(1).api_error(3, "API Error: 529 overloaded", "server_error").over(3)
    cc.session("l1").status("idle", 3).task(1).api_error(3, "You've hit your weekly limit · resets 12am (UTC)", "rate_limit").over(3)
    cc.tick(4)
    assert sorted(cc.posted) == [
        ("e1: erroring", "high", "rotating_light", "API Error: 529 overloaded"),
        ("l1: usage limit hit", "high", "hourglass_flowing_sand", "You've hit your weekly limit · resets 12am (UTC)")]


def test_the_same_limit_at_every_wake_pings_once(cc):
    s = cc.session("l1").status("shell", 1)
    for at in (1, 20, 40):
        s.task(at).api_error(at + 1, "You've hit your weekly limit · resets 12am (UTC)", "rate_limit").over(at + 1)
        cc.tick(at + 2)
    assert len(cc.posted) == 1


# ── Wakes: every message is a ping ─────────────────────────────────────────

def test_every_message_of_a_session_that_works_by_itself_pings_at_once(cc):
    # 2026-12-25: "it messaged me in the chat and nothing came". 810 messages of that day were silent.
    said = ["**The clear railing glass is live since 02:30 UTC.**\n\nAll files match.\n\n- Next: the headset pictures, at 07:00.",
            "The packer found the cause.\n\nThe fix is in testing.", "Go-live is planned for 03:05."]
    s = cc.session("w1").status("busy", 1)
    for i, text in enumerate(said):
        at = 10 + 60 * i
        s.status("busy", at).task(at).say(at + 2, text, agents=1)
        cc.tick(at + 3)
        assert len(cc.posted) == i + 1                      # on the next look, not minutes later
        cc.until(at + 6, at + 50)
    assert cc.posted == [("w1: update", "low", "hammer_and_wrench", b) for b in (
        "The clear railing glass is live since 02:30 UTC.\nNext: the headset pictures, at 07:00.",
        "The packer found the cause.\nThe fix is in testing.", "Go-live is planned for 03:05.")]
    cc.until(200, 5000, 100)
    assert len(cc.posted) == 3                              # and once


def test_messages_that_follow_each_other_at_once_all_arrive(cc):
    s = cc.session("w1").status("busy", 1)
    for at in (1, 3, 5):
        s.task(at).say(at + 1, f"Part {at} is in.", agents=1)
    cc.tick(7)
    assert cc.posted == [("w1: update", "low", "hammer_and_wrench", "Part 1 is in.\nPart 3 is in.\nPart 5 is in.")]


def test_a_wake_that_needs_the_operator_pings_once_per_question(cc):
    s = cc.session("w1").status("busy", 1)
    said = ["The tests run.\n\n**Waiting on you:** \"approve GC-005\".", "One more part is done. GC-005 still needs your approval.",
            "May I move the 62 GB disk to the SSD?\n\nThe rest goes on."]
    for i, text in enumerate(said):
        s.peer(10 * i + 1).say(10 * i + 3, text, agents=2)
        cc.tick(10 * i + 4)
    assert [(p[0], p[3]) for p in cc.posted] == [
        ("w1: asks you", 'Waiting on you: "approve GC-005".'),
        ("w1: update", "One more part is done. GC-005 still needs your approval."),       # asked before
        ("w1: asks you", "May I move the 62 GB disk to the SSD?")]
    s.human(50, "no").say(52, "Fine.", agents=2)
    s.peer(60).say(62, "GC-005 still needs your approval.", agents=2)     # they wrote since: ask again
    cc.until(53, 63, 10)
    assert cc.titles()[-1] == "w1: asks you"


def test_a_message_that_came_while_the_dashboard_was_down_pings_and_updates_can_be_muted(cc, monkeypatch):
    s = cc.session("w1").status("busy", 1)
    cc.tick(2)
    s.task(10).say(12, "One.", agents=1)                    # nobody looks
    cc.start(100)
    cc.tick(101)
    assert cc.posted == [("w1: update", "low", "hammer_and_wrench", "One.")]
    monkeypatch.setenv("CLANKER_NTFY_MUTE", ": update")
    s.task(200).say(202, "Two.", agents=1)
    s.task(210).say(212, "May I delete volume B?", agents=1)
    cc.tick(213)
    assert cc.titles()[1:] == ["w1: asks you"] and [r["status"] for r in cc.rows()] == ["sent", "dropped", "sent"]


def test_a_wake_without_a_message_is_silent_while_work_goes_on(cc):
    s = cc.session("w1").status("shell", 1).task(1).tool(2, "Bash", {"command": "x"}).over(3)
    cc.until(4, 60)
    assert cc.posted == [] and [r["reason"] for r in cc.rows()] == ["it wrote no message, and its work goes on"]
    s.task(100).say(102, "Built.").status("idle", 102)
    cc.until(103, 130)
    assert cc.titles() == ["w1 finished — your turn"]


def test_another_question_with_the_same_words_is_news(cc):
    s = cc.session("w1").status("busy", 1)
    for at, text in ((1, "Once the gate is green, should I deploy this part right away, or wait and ship it with the highlighting?"),
                     (500, "Should I deploy `web-input` now? I recommend yes."),          # was taken for the first one
                     (516, "Still waiting for your yes: should I deploy web-input now?"),    # that is the same one
                     (600, "May I delete volume B?"), (640, "May I delete volume C?")):
        s.peer(at).say(at + 1, text, agents=1)
        cc.tick(at + 2)
    asked = lambda: [p[3] for p in cc.posted if p[0] == "w1: asks you"]
    assert len(asked()) == 4 and asked()[2] == "May I delete volume B?"
    s.peer(700).say(701, "May I delete volume C?", agents=1)
    cc.tick(702)
    assert len(asked()) == 4 and cc.titles()[-1] == "w1: update"
    s.peer(2600).say(2601, "May I delete volume C?", agents=1)                           # still open after half an hour
    cc.tick(2602)
    assert len(asked()) == 5


def test_the_end_of_all_work_waits_until_it_is_the_end(cc):
    s = cc.session("w1").status("busy", 1).task(1).say(3, "Part one is in.").status("idle", 3)
    cc.tick(5)
    s.status("busy", 8).task(8, "b2").say(10, "All parts are in.").status("idle", 10)
    cc.until(11, 40)
    assert [(p[0], p[3]) for p in cc.posted] == [("w1: update", "Part one is in."), ("w1 finished — your turn", "All parts are in.")]


def test_an_answer_to_a_peer_pings_too(cc):
    cc.session("p1").peer(1).say(3, "Told them.").status("idle", 3)
    cc.until(4, 40)
    assert cc.posted == [("p1 finished — your turn", "default", "robot", "Told them.")]


def test_a_stop_hook_that_sends_the_turn_back_is_not_an_end(cc):
    s = cc.session("h1").human(1).say(3, "Done, I think.", end=False)
    s.line(4, type="user", isMeta=True, message={"role": "user", "content": "Stop hook feedback:\nno evidence"})
    cc.tick(5)
    assert cc.posted == []
    s.say(9, "Done, 12 passed.")
    cc.tick(10)
    assert [p[3] for p in cc.posted] == ["Done, 12 passed."]


def test_a_turn_without_the_turn_duration_line_still_pings(cc):
    # Claude Code has a setting for that line, and its format is not ours
    cc.session("n1").human(1).say(3, "Done.", end=False).status("idle", 3)
    cc.until(4, 21)
    assert cc.posted == []
    cc.tick(24)
    assert cc.titles() == ["n1 finished — your turn"]


def test_a_turn_that_only_its_stop_hooks_confirm_pings_in_seconds(cc):
    # 2026-12-24: every fourth turn has no turn_duration line, and with an agent at work its ping came after 93 s
    s = cc.session("n1").status("busy", 1).task(1).say(3, "Is your phone an iPhone or Android?", end=False)
    s.line(3.1, type="system", subtype="stop_hook_summary", hookCount=2)
    cc.until(4, 7, 1)
    assert cc.posted == []
    cc.tick(8)
    assert cc.titles() == ["n1: asks you"]
    cc.until(10, 120, 10)
    s.over(121)                                             # the line comes after all: no second ping
    cc.tick(122)
    assert len(cc.posted) == 1


# ── Nothing is lost: restart, outage, odd data ──────────────────────────────

def test_a_restart_catches_up_and_repeats_nothing(cc):
    a, b = cc.session("a1").human(1).say(3, "Before."), cc.session("b1").human(1)
    cc.tick(4)
    assert cc.titles() == ["a1 finished — your turn"]
    b.say(20, "Finished while the dashboard was down.")     # nobody looks
    d = cc.session("d1").human(18).tool(22, "Bash", {"command": "rm x", "description": "Remove x"})
    d.status("waiting", 22, waitingFor="permission prompt")
    cc.start()
    cc.until(60, 80)
    assert sorted(p[3] for p in cc.posted) == ["Bash: Remove x", "Before.", "Finished while the dashboard was down."]


def test_the_wait_of_a_wake_survives_a_restart(cc):
    s = cc.session("a1").task(1).say(3, "All over.").status("idle", 3)
    cc.tick(5)                                              # settling
    cc.start()
    cc.until(30, 40)
    assert [p[3] for p in cc.posted] == ["All over."] and s


def test_a_session_that_ends_with_its_last_turn_still_pings(cc):
    s = cc.session("a1", pane=False).human(1)
    cc.tick(2)
    s.say(3, "Last words.")
    cc.sessions.clear()                                     # the process is gone before the next look
    cc.tick(5)
    assert [p[3] for p in cc.posted] == ["Last words."]


def test_old_turns_are_not_news(cc):
    s = cc.session("a1").human(-500).say(-400, "Yesterday.").status("idle", -400)
    cc.until(1, 40)
    assert cc.posted == [] and cc.rows() == []
    s.human(50).say(52, "Today.")
    cc.tick(53)
    assert [p[3] for p in cc.posted] == ["Today."]


def test_an_outage_delays_pings_and_loses_none(cc):
    cc.deliver = False
    s = cc.session("a1").human(1).say(3, "Done.")
    cc.until(4, 600, 10)
    assert len(cc.posted) > 10                              # no last try
    cc.posted.clear()
    cc.start()                                              # and a restart in the middle of it
    cc.deliver = True
    cc.until(640, 660, 10)
    assert cc.titles() == ["a1 finished — your turn"]
    assert cc.rows()[0]["status"] == "sent" and s


def test_an_undelivered_ping_is_dropped_once_the_operator_wrote(cc):
    cc.deliver = False
    s = cc.session("a1").human(1).say(3, "Done.")
    cc.tick(4)
    s.human(10, "next")
    cc.tick(11)
    cc.deliver, cc.posted[:] = True, []
    cc.tick(60)
    assert cc.posted == [] and cc.rows()[0]["status"] == "dropped"


def test_many_at_once_are_one_ping(cc):
    for i in range(6):
        cc.session(f"m{i}").human(1).say(3, f"done {i}")
    cc.tick(4)
    assert cc.titles() == ["6 sessions need you"] and "m5 finished — your turn: done 5" in cc.posted[0][3]
    assert [r["status"] for r in cc.rows()] == ["sent"] * 6
    for i in range(5):
        cc.session(f"n{i}").status("busy", 10).task(10).say(12, f"part {i}", agents=1)
    cc.tick(13)
    assert cc.titles()[1:] == ["5 sessions have news"]


def test_a_line_that_is_still_being_written_waits(cc):
    s = cc.session("a1").human(1)
    s.say(3, "Done.", end=False)
    whole = s.path.read_text()
    s.path.write_text(whole[:-20])
    cc.tick(4)
    s.path.write_text(whole)
    s.over(5)
    cc.tick(6)
    assert [p[3] for p in cc.posted] == ["Done."]


def test_odd_lines_and_a_broken_session_do_not_stop_the_rest(cc, monkeypatch, caplog):
    bad, good = cc.session("bad").human(1), cc.session("good").human(1)
    with open(good.path, "a") as f:
        f.write('{"type":"user"\n["type":"user"]\n"\"type\":\"user\""\n')
    good.line(2, type="assistant", message={"id": "x", "content": 5})
    real = serve.ccpings.Watcher._session
    monkeypatch.setattr(serve.ccpings.Watcher, "_session", lambda self, p, sid, name, *a, **k:
                        1 / 0 if name == "bad" and cc.broken else real(self, p, sid, name, *a, **k))
    cc.broken = True
    bad.say(3, "From bad.")
    good.say(3, "From good.")
    with caplog.at_level(logging.WARNING, logger="clanker.serve"):
        cc.until(4, 12)
    assert [p[3] for p in cc.posted] == ["From good."]
    assert len([r for r in caplog.records if "turns of bad" in r.getMessage() and r.exc_info]) == 1
    cc.broken = False                                       # the fault clears: nothing was lost
    cc.tick(20)
    assert [p[3] for p in cc.posted] == ["From good.", "From bad."]


def test_a_claude_p_run_does_not_ping(cc):
    cc.session("probe", pane=False, entrypoint="sdk-cli").human(1).say(3, "ok")
    cc.until(4, 40)
    assert cc.posted == []


def test_the_operators_mute_and_a_missing_topic(cc, monkeypatch):
    monkeypatch.setenv("CLANKER_NTFY_MUTE", "your turn|fanned out")
    s = cc.session("m1").human(1).say(3, "Done.")
    cc.tick(4)
    s.human(10).say(12, "Ship it?")
    cc.tick(13)
    assert cc.titles() == ["m1: asks you"]
    monkeypatch.setattr(serve, "NTFY_TOPIC", "")
    s.human(20).say(22, "Ship that?")
    cc.tick(23)
    assert len(cc.posted) == 1 and [r["status"] for r in cc.rows()] == ["dropped", "sent", "dropped"]


# ── The watchdog ────────────────────────────────────────────────────────────

def _watch(cc, at):
    told, alerts, gone = [], [], []
    import turns
    new = pingledger.watch(cc.notifier.ledger, cc.registry(), T0 + at, turns.transcript_path,
                           lambda t, b: told.append(b) or True, lambda *a, **k: alerts.append(a), gone.append)
    return new, told, alerts, gone


def test_the_watchdog_is_silent_while_all_is_well(cc):
    cc.session("a1").human(1).say(3, "Done.").status("idle", 3)
    cc.session("w1").human(1).task(5).say(7, "Goes on.").status("shell", 7)
    cc.until(4, 400, 20)
    assert _watch(cc, 401) == ([], [], [], ["pings-missed"])


def test_the_watchdog_finds_a_turn_that_the_notifier_did_not_see(cc, monkeypatch):
    monkeypatch.setattr(serve.ccpings.turnwatch, "feed", lambda st, e: [])         # blind: the format changed
    s = cc.session("a1").human(1).say(3, "Done.").status("idle", 3)
    w = cc.session("w1").status("busy", 1).task(1).say(3, "Shall I?", agents=1)     # its status tells nothing
    os.utime(s.path, (T0 + 3, T0 + 3))
    os.utime(w.path, (T0 + 3, T0 + 3))
    cc.until(4, 200, 20)
    new, told, alerts, _ = _watch(cc, 201)
    assert [n[1] for n in new] == ["a1", "w1"] and "a1: answered you" in told[0]
    assert alerts[0][:2] == ("pings-missed", "critical")
    new, told, alerts, _ = _watch(cc, 261)
    assert new == [] and told == [] and alerts              # told once; the alert stays


def test_the_watchdog_finds_a_dead_notifier_and_an_undelivered_ping(cc):
    cc.deliver = False
    cc.session("a1").human(1).say(3, "Done.").status("idle", 3)
    cc.tick(4)
    assert _watch(cc, 100)[0] == []
    new = _watch(cc, 400)[0]
    assert [(n[1], n[2].split(" for ")[0]) for n in new] == [
        ("notifier", "the notifier has not run"), ("a1", '"a1 finished — your turn" is not delivered after 1 tries')]


def test_alert_check_runs_the_watchdog_from_outside(monkeypatch, tmp_path):
    import alerts
    import claude_registry
    monkeypatch.setenv("CLANKER_DATA", str(tmp_path))
    monkeypatch.setattr(alerts, "ALERTS_DIR", str(tmp_path / "alerts"))
    monkeypatch.setattr(claude_registry, "read_all", lambda sl=None: [])
    sent = []
    monkeypatch.setattr(alerts, "_ntfy", lambda t, b, **k: sent.append(t) or True)
    assert alerts.check_pings() == [] and not os.path.exists(tmp_path / "pings.db")   # no notifier here
    pingledger.Ledger(now=T0).close()
    assert [m[1] for m in alerts.check_pings(now=T0 + 1000)] == ["notifier"]
    assert sent == ["clanker: a ping was missed"] and os.path.exists(tmp_path / "alerts" / "pings-missed.json")


# ── The fleet watch: what no transcript tells ───────────────────────────────

def test_a_rename_in_place_makes_no_false_vanish_and_pings_under_the_new_name(cc, monkeypatch):
    s = cc.session("old-cc").status("busy", 1).human(1)
    cc.tick(2)
    monkeypatch.setattr(serve, "_renamed_to", lambda name, live=None: "new-cc" if name == "old-cc" else name)
    s.name = "new-cc"                                       # tmux says so; the record keeps the old name
    s.say(5, "Renamed and done.").status("idle", 5)
    cc.tick(6)
    assert cc.titles() == ["new-cc finished — your turn"]


def test_tmux_is_asked_less_often_than_the_transcripts(cc, monkeypatch):
    monkeypatch.setattr(serve, "FLEET_WATCH_SECS", 6)
    reads, real = [], serve._monitor_local_snapshot
    monkeypatch.setattr(serve, "_monitor_local_snapshot", lambda: reads.append(1) or real())
    s = cc.session("a1").human(1)
    cc.tick(2)
    s.say(4, "Done.")
    cc.tick(5)
    assert cc.titles() == ["a1 finished — your turn"] and len(reads) == 1
    cc.tick(8)
    assert len(reads) == 2


def test_a_session_that_vanishes_mid_work_alerts_single_and_aggregate(cc):
    cc.step(100.0, _unit("crash", "busy", "%901"), _unit("resting", "idle", "%902"))
    cc.step(105.0)
    assert cc.posted == [("crash vanished mid-work", "high", "skull",
                          "tmux pane(s) disappeared while working: crash")]
    cc.step(200.0, _unit("w1", "busy", "%901"), _unit("w2", "shell", "%902"))
    cc.step(205.0)
    assert cc.posted[1][0] == "2 sessions vanished mid-work"
    assert "w1" in cc.posted[1][3] and "w2" in cc.posted[1][3]
    assert cc.notifier.state["prev_state"] == {}


def test_fan_out_pings_once_per_working_episode_and_not_after_a_restart(cc):
    cc.screens["fan:0.0"] = cc.screens["boot:0.0"] = AGENTS_SCREEN
    boot = _unit("boot", "busy", "%902")
    cc.step(100.0, _unit("fan", "idle", "%901"), boot)
    cc.step(110.0, _unit("fan", "busy", "%901"), boot)
    assert cc.posted == [("fan: 3 agent(s) fanned out", "low", "gear", "⏺ Task(Audit the tests)")]
    cc.step(145.0, _unit("fan", "busy", "%901"), boot)
    assert len(cc.posted) == 1 and cc.captures == ["fan:0.0"]
    cc.step(150.0, _unit("fan", "idle", "%901"), boot)
    cc.step(170.0, _unit("fan", "busy", "%901"), boot)
    assert cc.titles() == ["fan: 3 agent(s) fanned out"] * 2


def test_a_muted_fan_out_costs_no_screen_read(cc, monkeypatch):
    monkeypatch.setenv("CLANKER_NTFY_MUTE", "fanned out")
    cc.screens["fan:0.0"] = AGENTS_SCREEN
    cc.step(100.0, _unit("fan", "idle", "%901"))
    cc.step(110.0, _unit("fan", "busy", "%901"))
    assert cc.posted == [] and cc.captures == []


def test_parked_trust_dialog_panes_aggregate_into_one_ping(cc):
    fleet = [_unit("p1", None, "%901"), _unit("p2", None, "%902")]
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
    cc.step(305.0, _unit("p1", "busy", "%901"), _unit("p2", None, "%902"))
    assert cc.notifier.state["parked"] == {"p2"}            # a record appears: no longer parked


def test_the_registry_and_vocabulary_watches_run_in_the_tick(cc, monkeypatch, caplog):
    fleet = [_unit("n1", None, "%901"), _unit("n2", None, "%902"), _unit("n3", None, "%903")]
    cc.step(100.0, *fleet)
    cc.step(100.0 + serve.REGISTRY_LOSS_GRACE_SECS + 1, *fleet)
    assert [a["alert_id"] for a in cc.alerts] == ["session-state-source-lost"]
    cc.step(300.0, _unit("v1", "compacting", "%904"))
    assert cc.alerts[-1]["alert_id"] == "session-state-vocabulary-drift"
    # a watch that raises is logged, and the pings go on
    monkeypatch.setattr(serve, "_registry_watch", lambda *a, **k: 1 / 0)
    cc.session("s1").human(301).say(303, "Fine.")
    with caplog.at_level(logging.WARNING, logger="clanker.serve"):
        cc.step(304.0)
    assert "s1 finished — your turn" in cc.titles() and any(r.exc_info for r in caplog.records)


# ── A failed tmux read is not an empty fleet ────────────────────────────────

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


def test_a_failed_tmux_read_freezes_the_fleet_and_holds_up_no_ping(cc):
    s = cc.session("work").status("busy", 1).human(1)
    cc.tick(2)
    cc.tmux = subprocess.TimeoutExpired(TMUX_CMD, 5)
    s.say(5, "Finished during the outage.").status("idle", 5)
    cc.tick(6)
    assert cc.titles() == ["work finished — your turn"]     # no "vanished mid-work"; the turn needs no tmux
    assert cc.notifier.state["prev_state"] == {"work": "working"}
    cc.tmux = subprocess.CalledProcessError(1, TMUX_CMD, stderr="no server running on /tmp/tmux-1000/default\n")
    cc.tick(9)
    assert cc.titles()[1:] == ["work vanished mid-work"]    # the freeze never hides a dead tmux


def test_cc_rows_reduce_a_session_to_its_most_urgent_pane():
    def rows(*units):
        return serve._cc_rows([u[0] for u in units], [u[1] for u in units if u[1] is not None])

    one = rows(_unit("solo", "idle", "%1"))
    assert [(r["name"], r["state"], r["pane"]["pane_id"]) for r in one] == [("solo", "waiting", "%1")]
    # a dialog outranks a working pane, which outranks a pane at rest, which outranks no record
    r = rows(_unit("duo", "busy", "%1"), _unit("duo", "waiting", "%2", pane=1), _unit("duo", "idle", "%3", pane=2))
    assert len(r) == 1 and (r[0]["state"], r[0]["pane"]["pane_id"]) == ("waiting", "%2")
    r = rows(_unit("duo", "idle", "%1"), _unit("duo", "shell", "%2", pane=1), _unit("duo", None, "%3", pane=2))
    assert (r[0]["state"], r[0]["pane"]["pane_id"]) == ("working", "%2")
    r = rows(_unit("duo", None, "%1"), _unit("duo", "idle", "%2", pane=1))
    assert (r[0]["state"], r[0]["pane"]["pane_id"]) == ("waiting", "%2")
    # all at rest: the pane whose status changed last speaks for the session
    r = rows(_unit("duo", "idle", "%1", at=5000), _unit("duo", "idle", "%2", at=9000, pane=1))
    assert r[0]["pane"]["pane_id"] == "%2" and r[0]["rec"]["statusUpdatedAt"] == 9000
    # a status that is not a known string is working, never at rest, and never raises
    r = rows(_unit("odd", ["busy"], "%1"), _unit("new", "compacting", "%2"), _unit("none", "", "%3"))
    assert [x["state"] for x in r] == ["working"] * 3


# ── What the files tell at once (lib/fswatch.py), with the full look as the safety net ──

def test_a_message_that_was_taken_from_the_queue_is_no_rest(cc):
    """Claude takes the next message before it writes the end of the turn, and its turn begins up to 2 s later."""
    s = cc.session("a1").human(1)
    s.line(4, type="queue-operation", operation="enqueue", content="and then this")
    s.line(5, type="queue-operation", operation="dequeue")
    s.say(5, "All green.").status("idle", 5)
    cc.tick(5.5)
    assert cc.posted == []
    s.human(6.5, "and then this").status("busy", 6.5)
    cc.tick(6.6)
    assert cc.posted == [] and [r["reason"] for r in cc.rows()] == ["the operator has written since"]
    s.line(8, type="queue-operation", operation="dequeue")       # taken, and nothing came: late, never lost
    s.say(8, "That too.").status("idle", 8)
    cc.tick(9)
    assert cc.posted == []
    cc.tick(12)
    assert cc.titles() == ["a1 finished — your turn"]


@pytest.fixture
def disk(cc, monkeypatch):
    """The notifier's own loop, on real files: a full look only every `secs`, file events at any time."""
    folder = str(cc.cfg / "sessions")
    monkeypatch.setattr(serve, "read_session_registry", lambda d=None: serve.claude_registry.read_dir(folder))
    monkeypatch.setattr(serve.accounts, "sessions_dirs", lambda sl: [("home", folder)])
    monkeypatch.setattr(serve, "CcNotifier", lambda make=serve.CcNotifier: make(cc.notifier.ledger))
    monkeypatch.setattr(serve.claude_registry, "alive", lambda rec: True)

    def save(s, status=None):
        if status:
            s.rec.update(status=status, statusUpdatedAt=time.time() * 1000)
        with open(os.path.join(folder, f"{s.rec['pid']}.tmp"), "w") as f:
            json.dump(s.rec, f)
        os.replace(f.name, os.path.join(folder, f"{s.rec['pid']}.json"))

    def run(body, secs):
        monkeypatch.setattr(serve, "NOTIFY_TICK_SECS", secs)

        async def pings(n, within=5):
            end = time.monotonic() + within
            while len(cc.posted) < n and time.monotonic() < end:
                await asyncio.sleep(0.01)
            return len(cc.posted)

        async def go():
            monkeypatch.setattr(serve, "_files", serve.fswatch.Watch(asyncio.get_running_loop()))
            t = asyncio.create_task(serve._monitor_cc(None))
            await asyncio.sleep(0.5)                       # the first full look is over
            try:
                await body(pings)
            finally:
                t.cancel()
                serve._files.close()
        asyncio.run(go())
    now = lambda: time.time() - T0
    return types.SimpleNamespace(save=save, run=run, now=now)


def test_the_end_of_a_turn_on_disk_is_a_ping_at_once_and_only_one(cc, disk):
    s = cc.session("a1").human(disk.now())
    disk.save(s, "busy")

    async def body(pings):
        s.say(disk.now(), "All green.")
        assert await pings(1, 0.5) == 0                    # busy: do agents run?
        disk.save(s, "idle")
        assert await pings(1) == 1                         # the full look is 60 s away
        for _ in range(5):
            disk.save(s, "idle")
            s.line(disk.now(), type="mode")
            await asyncio.sleep(0.05)
        assert cc.posted == [("a1 finished — your turn", "default", "robot", "All green.")]
        new = cc.session("a2").human(disk.now()).say(disk.now(), "I am new.")
        disk.save(new, "idle")                             # a session that nobody watched yet
        cc.notifier.sent_at = 0
        assert await pings(2, 0.3) == 1                    # right after a ping, the next waits for the full look
    disk.run(body, 60)


def test_a_dialog_is_a_ping_when_its_text_is_there_or_after_4_seconds(cc, disk):
    a, b = cc.session("a1"), cc.session("a2")
    disk.save(a, "busy")
    disk.save(b, "busy")

    async def body(pings):
        disk.save(a, "waiting")
        assert await pings(1, 0.4) == 0                    # its tool call is not in the transcript yet
        a.tool(disk.now(), "Bash", {"command": "make deploy", "description": "Deploy it"})
        assert await pings(1, 2) == 1 and cc.posted[0][3] == "Bash: Deploy it"
        await asyncio.sleep(1.1)
        disk.save(b, "waiting")
        t0 = time.monotonic()
        assert await pings(2, 8) == 2 and 3.5 < time.monotonic() - t0 < 6      # no text: the time tells
    disk.run(body, 1)


def test_many_turns_that_end_together_are_few_pings(cc, disk):
    all_ = [cc.session(f"b{i}").human(disk.now()) for i in range(12)]
    for s in all_:
        disk.save(s, "busy")

    async def body(pings):
        for s in all_:
            s.say(disk.now(), "Done.")
            disk.save(s, "idle")
        await asyncio.sleep(3)
        assert len(cc.posted) < 8 and {r["status"] for r in cc.rows()} == {"sent"} and len(cc.rows()) == 12
    disk.run(body, 1)


# ── cc and agy side by side ─────────────────────────────────────────────────

def test_cc_agy_and_the_watchdog_run_side_by_side(cc, monkeypatch):
    """An agy host that does not answer, or a part that raises, holds up no cc ping."""
    async def hang(max_age=4.0):
        await asyncio.sleep(3600)

    class Once(serve.CcNotifier):
        def __init__(self):
            super().__init__(cc.notifier.ledger)

    monkeypatch.setattr(serve, "_agy_snapshot", hang)
    monkeypatch.setattr(serve, "CcNotifier", Once)
    monkeypatch.setattr(serve, "NOTIFY_TICK_SECS", 0.01)
    s = cc.session("s1")
    s.human(1).say(3, "Merged.")

    async def go():
        t = asyncio.create_task(serve.monitor_sessions(None))
        for _ in range(500):
            if cc.posted:
                break
            await asyncio.sleep(0.01)
        t.cancel()

    asyncio.run(go())
    assert cc.titles() == ["s1 finished — your turn"]


def test_without_a_topic_nothing_leaves_the_box(monkeypatch):
    """The default server is the public ntfy.sh: a title and a text of a session must not go there."""
    monkeypatch.setattr(serve, "NTFY_TOPIC", "")
    http = types.SimpleNamespace(post=lambda *a, **k: pytest.fail("a post without a topic"))
    assert asyncio.run(serve._post_ntfy(http, "t", "3", "x", "body", 100, 0, agent="agy")) == (False, 0)


# ── Notify v2: standing shell settling, structured markers, seq_id & auto-clear ──

def test_standing_shell_settles_to_finished_for_human_and_autonomous_wakes(cc):
    # 1. Human turn when shell was ALREADY standing (status_at < turn["t"] - 2) -> finished
    h = cc.session("stand").status("shell", 1)
    h.human(10, "fix typo").say(15, "Fixed the typo.")       # statusUpdatedAt stayed at t=1
    cc.tick(16)
    assert cc.posted == [("stand finished — your turn", "default", "robot", "Fixed the typo.")]

    # 2. Autonomous wake when status == "shell" and agents == 0:
    #    - If another wake arrives within SETTLE_SECS (12s), first wake emits "update"
    #    - Once no new turn starts for SETTLE_SECS (12s), final wake settles to "finished"!
    cc.posted.clear()
    w = cc.session("daemon").status("shell", 20)
    w.task(25, "b1").say(27, "First check done.").status("shell", 27)
    cc.tick(30)
    assert cc.posted == []                                   # settling (< 12s)
    w.task(33, "b2").say(35, "All checks complete.").status("shell", 35)
    cc.tick(36)
    assert cc.posted == [("daemon: update", "low", "hammer_and_wrench", "First check done.")]
    cc.tick(40)
    assert len(cc.posted) == 1                               # second wake still settling (< 12s)
    cc.tick(48)                                              # 48 - 35.4 >= 12s -> settles to finished!
    assert cc.posted[1:] == [("daemon finished — your turn", "default", "robot", "All checks complete.")]


def test_structured_markers_milestone_needs_you_and_done_in_notifiers(cc):
    # MILESTONE chimes at T3 default ("rocket") even when running == True on a wake turn!
    s = cc.session("m1").status("busy", 1)
    s.task(2).say(4, "Indexed shard 1.\nMILESTONE: Phase 1 indexing complete\nStarting Phase 2.", agents=2)
    cc.tick(5)
    assert cc.posted == [("m1: milestone", "default", "rocket", "Phase 1 indexing complete")]

    # NEEDS-YOU chimes at T2 high ("question") even without a trailing '?'
    cc.posted.clear()
    s.task(10).say(12, "Prepared rollout.\nNEEDS-YOU: Approve prod cutover on slot a1", agents=1)
    cc.tick(13)
    assert cc.posted == [("m1: asks you", "high", "question", "Approve prod cutover on slot a1")]

    # DONE uses the DONE summary when settled / not running
    cc.posted.clear()
    d = cc.session("d1").human(20).say(22, "Cleaned up temp dir.\nDONE: Notify v2 deployed\nExtra footer.").status("idle", 22)
    cc.tick(23)
    assert cc.posted == [("d1 finished — your turn", "default", "robot", "Notify v2 deployed")] and d


def test_unconfirmed_turn_schedules_watcher_again_timers(cc):
    s = cc.session("u1").status("idle", 1).human(1).say(3, "No turn_duration yet.", end=False)
    s.line(3.2, type="system", subtype="stop_hook_summary", hookCount=1)
    cc.tick(4)
    w = cc.notifier.watcher
    # Scheduled for end["stopped"] + STOPPED_SECS (3.2 + 4.0 = 7.2), well before UNCONFIRMED_SECS (23.0)
    assert pytest.approx(w.again[s.sid], abs=0.2) == T0 + 7.2


def test_pingledger_v2_migration_due_v2_and_auto_clear_lifecycle(tmp_path):
    import sqlite3
    import ccpings

    # 1. Legacy v1 database migration test (no seq_id/topic_kind columns, no active_seqs/clears)
    db_path = str(tmp_path / "legacy.db")
    raw = sqlite3.connect(db_path)
    raw.executescript("""
        CREATE TABLE turns (
          key TEXT PRIMARY KEY, sid TEXT, name TEXT, t_end REAL, by TEXT, status TEXT, reason TEXT,
          title TEXT, prio TEXT, tags TEXT, body TEXT, decided_at REAL, due_at REAL,
          tries INTEGER DEFAULT 0, sent_at REAL);
        CREATE TABLE readers (path TEXT PRIMARY KEY, sid TEXT, name TEXT, state TEXT, seen REAL);
        CREATE TABLE meta (k TEXT PRIMARY KEY, v REAL);
        INSERT INTO turns (key, sid, name, t_end, by, status, reason, title, prio, tags, body, decided_at, due_at)
        VALUES ('old-1', 's-old', 'old', 10.0, 'human', 'due', 'ok', 'old finished — your turn', 'default', 'robot', 'hi', 10.0, 10.0);
    """)
    raw.close()

    led = pingledger.Ledger(db_path, now=100.0)
    cols = {r["name"] for r in led.db.execute("PRAGMA table_info(turns)")}
    assert {"seq_id", "topic_kind"} <= cols
    assert led.due(100.0) == [("old finished — your turn", "default", "robot", "hi", ["old-1"])]
    assert led.due_v2(100.0) == [("old finished — your turn", "default", "robot", "hi", ["old-1"], None, "sessions")]
    led.sent(["old-1"], 100.0)

    # 2. URL-safe seq_slug (handles ':' and '/' in agy sids cleanly)
    sid = "agy:conv/123:abc"
    slug = ccpings.seq_slug(sid)
    assert len(slug) == 16 and slug.isalnum() and ":" not in slug and "/" not in slug

    # 3. update -> milestone / finished supersedes & deletes active upd-<slug>
    r_upd = ccpings.ping_row("k-upd", sid, "p-agy", 110.0, "task", "update", "Step 1", "wake", 110.0)
    assert r_upd["seq_id"] == f"upd-{slug}" and r_upd["prio"] == "low" and r_upd["topic_kind"] == "sessions"
    led.commit(sid, "p-agy", None, [r_upd], 110.0)
    assert led.due_v2(110.0) == [("p-agy: update", "low", "hammer_and_wrench", "Step 1", ["k-upd"], f"upd-{slug}", "sessions")]
    led.sent(["k-upd"], 110.0)
    assert led.clears_due(110.0) == []

    r_mile = ccpings.ping_row("k-mile", sid, "p-agy", 120.0, "task", "milestone", "Phase 1", "milestone", 120.0)
    assert r_mile["seq_id"] == f"mile-{slug}"
    led.commit(sid, "p-agy", None, [r_mile], 120.0)
    led.sent(["k-mile"], 120.0)
    assert led.clears_due(120.0) == [(f"upd-{slug}", "sessions", "delete")]
    led.clear_done(f"upd-{slug}")
    assert led.clears_due(120.0) == []

    # 4. question + limit + update cleared/deleted on answered(sid, since)
    for k, what in (("k-ask", "question"), ("k-lim", "limit"), ("k-upd2", "update")):
        row = ccpings.ping_row(k, sid, "p-agy", 130.0, "task", what, what, what, 130.0)
        led.commit(sid, "p-agy", None, [row], 130.0)
        led.sent([k], 130.0)
    led.answered(sid, 140.0)
    got_clears = sorted(led.clears_due(140.0))
    assert got_clears == [
        (f"ask-{slug}", "sessions", "clear"),
        (f"lim-{slug}", "sessions", "clear"),
        (f"upd-{slug}", "sessions", "delete"),
    ]
    for sq, _tk, _act in got_clears:
        led.clear_done(sq)
    assert led.clears_due(140.0) == []

    # 5. decision gate-<slug> cleared on dialog_over(sid), plus clear_failed 5-try drop backoff
    r_gate = ccpings.ping_row("k-gate", sid, "p-agy", 150.0, "dialog", "decision", "Allow?", "dialog", 150.0)
    assert r_gate["seq_id"] == f"gate-{slug}"
    led.commit(sid, "p-agy", None, [r_gate], 150.0)
    led.sent(["k-gate"], 150.0)
    led.dialog_over(sid)
    assert led.clears_due(150.0) == [(f"gate-{slug}", "sessions", "clear")]

    # Backoff on failures 1..4, dropped on 5th failure
    t = 150.0
    for attempt in range(1, 5):
        led.clear_failed(f"gate-{slug}", t)
        assert led.clears_due(t) == []                       # backed off
        t += 35.0
        assert led.clears_due(t) == [(f"gate-{slug}", "sessions", "clear")]
    led.clear_failed(f"gate-{slug}", t)                      # 5th try -> dropped!
    assert led.clears_due(t + 1000.0) == []
    led.dialog_over(sid)                                     # also removed from active_seqs so never re-queued
    assert led.clears_due(t + 1000.0) == []

    # 6. ops topic_kind on note_row & aggregation
    ops = [ccpings.note_row(f"ops-{i}", "ops", f"Alert {i}", "max", "warning", "break", 200.0, topic_kind="ops")
           for i in range(5)]
    led.commit(None, None, None, ops, 200.0)
    agg = led.due_v2(200.0)
    assert len(agg) == 1 and agg[0][5] is None and agg[0][6] == "ops"
    led.close()
