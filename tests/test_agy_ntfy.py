"""The pings of agy sessions: the real reader (its script runs in a python of its own, on files
of a fake home), the real rule, ledger and sender. Only ssh, the fleet read and the phone are fakes."""
import asyncio
import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
_OLD_DATA = os.environ.get("CLANKER_DATA")
_IMPORT_TMP = tempfile.mkdtemp(prefix="clk-agyntfy-test-")
atexit.register(shutil.rmtree, _IMPORT_TMP, True)
os.environ.setdefault("CLANKER_DATA", _IMPORT_TMP)
import agypings  # noqa: E402
import pingledger  # noqa: E402
import remote  # noqa: E402
import serve  # noqa: E402
if _OLD_DATA is None:
    os.environ.pop("CLANKER_DATA", None)

T0 = 1_798_000_000.0
WAKE = ("The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n<SYSTEM_MESSAGE>\n[Message] "
        "timestamp=x sender={} priority=MESSAGE_PRIORITY_{} content={}\n</SYSTEM_MESSAGE>")


class Session:
    def __init__(self, ns, name, cid):
        self.ns, self.cid, self.step = ns, cid, 0
        d = ns.home / ".gemini/antigravity-cli/brain" / cid / ".system_generated/logs"
        d.mkdir(parents=True)
        self.path = d / "transcript_full.jsonl"
        self.path.touch()
        self.row = {"name": name, "agy": 1, "host": "box", "conversation_id": cid, "state": "working", "substate": "",
                    "detail": "", "agents": 0, "tasks": 0, "since_s": 0, "turn_end": None}
        ns.rows.append(self.row)

    def line(self, at, source, typ, status="DONE", **e):
        self.step += 1
        stamp = datetime.fromtimestamp(T0 + at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(self.path, "a") as f:
            f.write(json.dumps({"step_index": self.step, "source": source, "type": typ, "status": status,
                                "created_at": stamp, **e}) + "\n")
        return self

    def human(self, at, text="do it"):
        self.row.update(state="working", substate="")
        return self.line(at, "USER_EXPLICIT", "USER_INPUT", content=f"<USER_REQUEST>\n{text}\n</USER_REQUEST>")

    def tool(self, at, name="run_command", result="DONE"):
        self.line(at, "MODEL", "PLANNER_RESPONSE", tool_calls=[{"name": name, "args": {}}])
        return self.line(at, "MODEL", "GENERIC", result, content="Created At: x\nout")

    def say(self, at, text, state="done", **row):
        self.row.update(state=state, **row)
        return self.line(at, "MODEL", "PLANNER_RESPONSE", content=text)

    def wake(self, at, sender=None, prio="HIGH"):
        return self.line(at, "SYSTEM", "SYSTEM_MESSAGE", content=WAKE.format(sender or f"{self.cid}/task-7", prio, "Task ended"))


@pytest.fixture
def box(monkeypatch, tmp_path):
    monkeypatch.setenv("CLANKER_DATA", str(tmp_path / "data"))
    monkeypatch.delenv("CLANKER_NTFY_MUTE", raising=False)
    monkeypatch.delenv("CLANKER_AGY_NTFY_MUTE", raising=False)
    ns = types.SimpleNamespace(home=tmp_path / "home", rows=[], down=[], posted=[], links=[], deliver=True, asked=0)

    def run(host, script, timeout=10, **kw):
        ns.asked += 1
        if ns.down:
            raise remote.RemoteError("no answer")
        return subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=30,
                              env=dict(os.environ, HOME=str(ns.home)))

    async def snapshot(max_age=4.0):
        return ([] if ns.down else json.loads(json.dumps(ns.rows))), [], ns.down

    async def post(http, title, prio, tags, body, now, muted_until, agent="cc", click=None, **kw):
        ns.posted.append((title, body))
        ns.links.append(click)
        return ns.deliver, muted_until

    monkeypatch.setattr(remote, "run", run)
    monkeypatch.setattr(remote, "hosts", lambda: {"box": {"name": "box", "agent": "agy", "user": "u"}})
    monkeypatch.setattr(agypings, "WAIT_SECS", 0)
    monkeypatch.setattr(agypings, "SETTLE_WAIT_SECS", 0)
    monkeypatch.setattr(serve, "NTFY_TOPIC", "t")
    monkeypatch.setattr(serve, "BASE_URL", "https://dash.example")
    monkeypatch.setattr(serve, "_agy_snapshot", snapshot)
    monkeypatch.setattr(serve, "_send_ntfy", post)
    monkeypatch.setattr(serve, "_monitor_local_snapshot", lambda: ([], []))
    monkeypatch.setattr(serve, "read_session_registry", lambda *a: [])
    pingledger.Ledger(now=T0).close()

    def start():
        ns.agy, ns.cc = serve.AgyNotifier(), serve.CcNotifier()

    def tick(at):
        async def both():
            await ns.agy.tick(clock=lambda: T0 + at)
            await ns.cc.tick(None, clock=lambda: T0 + at)
        asyncio.run(both())

    ns.start, ns.tick = start, tick
    ns.titles = lambda: [t for t, _b in ns.posted]
    start()
    return ns


def test_your_message_is_answered_at_once_and_the_ping_opens_the_session(box):
    s = Session(box, "p-agy", "c1").human(1).tool(2)
    box.tick(3)
    assert box.posted == []
    s.say(5, "All **done**.")
    box.tick(6)
    box.tick(30)
    assert box.posted == [("p-agy finished — your turn", "All done.")]
    assert box.links == ["https://dash.example/#s=p-agy"]


def test_an_answer_while_work_goes_on_and_the_end_of_all_work(box):
    s = Session(box, "p-agy", "c1").human(1).tool(2, result="RUNNING")
    s.say(4, "Started the tests.", state="working", substate="tasks", tasks=1)
    box.tick(5)
    assert box.titles() == ["p-agy answered — work goes on"]
    s.wake(60).say(62, "One of two is through.", state="working", substate="tasks", tasks=1)
    box.tick(63)
    box.tick(80)
    assert box.posted[1:] == [("p-agy: update", "One of two is through.")]                # once
    s.wake(100).say(102, "All green.", state="done", substate="", tasks=0)
    box.tick(103)
    assert len(box.posted) == 2                             # settling
    box.tick(116)
    assert box.titles()[2:] == ["p-agy finished — your turn"]


def test_a_question_that_a_wake_repeats_asks_again_when_the_session_waits(box):
    s = Session(box, "p-agy", "c1").human(1).say(2, "I start.")
    box.tick(3)
    for at in (50, 100):
        s.wake(at, sender="other-conversation").say(at + 2, "Shall I deploy the build to the box?", state="waiting")
        box.tick(at + 3)
        box.tick(at + 20)
    assert box.titles() == ["p-agy finished — your turn", "p-agy: asks you", "p-agy: asks you"]


def test_a_dialog_pings_once_also_after_a_restart(box):
    s = Session(box, "p-agy", "c1").human(1)
    s.line(2, "MODEL", "PLANNER_RESPONSE", tool_calls=[{"name": "ask_question", "args": {}}])
    s.row.update(state="decision", detail="Which one?")
    box.tick(3)
    box.start()
    box.tick(60)
    assert box.posted == [("p-agy: decision needed", "Which one?")]


def test_limit_error_and_your_own_stop(box):
    a, b, c = (Session(box, f"{n}-agy", f"c{n}").human(1) for n in "abc")
    a.line(2, "SYSTEM", "ERROR_MESSAGE", error="API error (attempt 1): You have exhausted your capacity. Your quota resets")
    a.row["state"] = "limit"
    b.line(2, "MODEL", "PLANNER_RESPONSE", "ERROR", error="stream reading error")
    b.row["state"] = "error"
    c.line(2, "MODEL", "PLANNER_RESPONSE", "CANCELED")
    c.row["state"] = "waiting"
    box.tick(3)
    assert sorted(box.titles()) == ["a-agy: usage limit hit", "b-agy: erroring"]


def test_an_error_that_agy_tries_again_is_silent(box):
    s = Session(box, "p-agy", "c1").human(1).line(2, "SYSTEM", "ERROR_MESSAGE", error="API error (attempt 1): reset by peer")
    box.tick(3)
    box.tick(60)                                            # still "working" (< 90s): it tries again
    assert box.posted == []
    s.say(70, "Done.")
    box.tick(71)
    assert box.titles() == ["p-agy finished — your turn"]


def test_unconfirmed_error_and_limit_flush_even_when_not_settled(box):
    # If agy hits a fatal error or quota limit and never writes an idle/error state file,
    # st["end"] must STILL flush after UNCONFIRMED_BUSY_SECS (90s) instead of being lost!
    e = Session(box, "err-agy", "ce").human(1)
    e.line(2, "MODEL", "PLANNER_RESPONSE", "ERROR", error="fatal stream failure")
    e.row["state"] = "working"                              # settled(row) is False!
    lim = Session(box, "lim-agy", "cl").human(1)
    lim.line(2, "SYSTEM", "ERROR_MESSAGE", error="429 resource_exhausted: quota reached")
    lim.row["state"] = "working"                            # settled(row) is False!
    box.tick(30)
    assert box.posted == []
    box.tick(95)                                            # >= 90s UNCONFIRMED_BUSY_SECS -> flushes!
    assert sorted(box.titles()) == ["err-agy: erroring", "lim-agy: usage limit hit"]


def test_wake_turn_does_not_double_wait_settle_secs_when_state_lags(box):
    # PLANNER_RESPONSE finished at t=10, while statusline only updated to "done" at t=23 (13s later).
    # Because done = st["end"]["t"] (10), age at t=23 is 13s >= SETTLE_SECS (12s) -> chimes immediately!
    s = Session(box, "p-agy", "c1").wake(8)
    s.say(10, "Background work complete.", state="working")  # state has not caught up yet at t=11
    box.tick(11)
    assert box.posted == []
    s.row["state"] = "done"                                  # catches up at t=23
    box.tick(23)
    assert box.posted == [("p-agy finished — your turn", "Background work complete.")]


def test_follow_py_prefers_compact_transcript_and_inotify_wakes_fast(tmp_path):
    import threading
    import time

    home = tmp_path / "home"
    logs = home / ".gemini/antigravity-cli/brain/c-fast/.system_generated/logs"
    st_dir = home / ".cache/agy-state"
    logs.mkdir(parents=True)
    st_dir.mkdir(parents=True)

    # Write DIFFERENT content to transcript.jsonl vs transcript_full.jsonl to prove compact preference
    (logs / "transcript.jsonl").write_text(
        json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                    "status": "DONE", "created_at": "2026-12-26T00:00:01Z", "content": "from-compact"}) + "\n"
    )
    (logs / "transcript_full.jsonl").write_text(
        json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                    "status": "DONE", "created_at": "2026-12-26T00:00:01Z", "content": "from-full"}) + "\n"
    )

    def run_follow(req_dict):
        p = subprocess.run(
            [sys.executable, "-c", agypings._FOLLOW_PY, json.dumps(req_dict)],
            capture_output=True, text=True, timeout=10,
            env=dict(os.environ, HOME=str(home)),
        )
        assert p.returncode == 0, p.stderr
        return json.loads(p.stdout)

    got = run_follow({"items": {"c-fast": None}, "wait": 0, "first": 4096})
    assert got["c-fast"]["kind"] == "compact"
    assert got["c-fast"]["rows"][0]["c"] == "from-compact"
    pos = got["c-fast"]["pos"]

    # Switching from legacy "full" offset to "compact" re-anchors cleanly instead of mis-seeking
    got_switch = run_follow({"items": {"c-fast": [999999, "full"]}, "wait": 0, "first": 4096})
    assert got_switch["c-fast"]["kind"] == "compact"
    assert got_switch["c-fast"]["rows"][0]["c"] == "from-compact"

    # inotify wake test 1: transcript write wakes a 3.0s wait in < 0.6s
    def append_later():
        time.sleep(0.08)
        with open(logs / "transcript.jsonl", "a") as f:
            f.write(json.dumps({"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE",
                                "status": "DONE", "created_at": "2026-12-26T00:00:02Z", "content": "fast-wake"}) + "\n")

    t = threading.Thread(target=append_later)
    t0 = time.monotonic()
    t.start()
    got2 = run_follow({"items": {"c-fast": [pos, "compact"]}, "wait": 3.0, "first": 4096})
    elapsed = time.monotonic() - t0
    t.join()
    assert got2["c-fast"]["rows"][0]["c"] == "fast-wake"
    assert elapsed < 0.8, f"expected fast inotify wake, took {elapsed:.3f}s"
    pos2 = got2["c-fast"]["pos"]

    # inotify wake test 2: ~/.cache/agy-state update while open_turn=True wakes a 3.0s wait immediately
    (st_dir / "7.json").write_text(json.dumps({"pane": "%7", "state": {"agent_state": "working"}}))
    init_meta = run_follow({"items": {"c-fast": [pos2, "compact"]}, "wait": 0, "first": 4096, "open_turn": True})
    prev_states = init_meta["_states"]

    def touch_state_later():
        time.sleep(0.08)
        tmp = st_dir / ".7.json.tmp"
        tmp.write_text(json.dumps({"pane": "%7", "state": {"agent_state": "reviewing"}}))
        os.replace(tmp, st_dir / "7.json")

    t2 = threading.Thread(target=touch_state_later)
    t0 = time.monotonic()
    t2.start()
    got3 = run_follow({"items": {"c-fast": [pos2, "compact"]}, "wait": 3.0, "first": 4096,
                       "open_turn": True, "states": prev_states})
    elapsed2 = time.monotonic() - t0
    t2.join()
    assert got3.get("_state_changed") is True
    assert elapsed2 < 0.8, f"expected fast agy-state inotify wake, took {elapsed2:.3f}s"


def test_a_turn_that_ended_while_the_dashboard_was_off_and_a_failed_send(box):
    s = Session(box, "p-agy", "c1").human(1)
    box.tick(2)
    s.say(40, "Finished meanwhile.")
    box.deliver = False
    box.start()
    box.tick(50)
    box.deliver = True
    box.start()                                             # a due ping is on disk
    box.tick(80)
    assert box.titles() == ["p-agy finished — your turn"] * 2
    box.tick(200)
    assert len(box.posted) == 2


def test_old_turns_of_a_conversation_that_is_new_here_are_no_news(box):
    Session(box, "p-agy", "c1").human(-500).say(-400, "Old.")
    box.tick(1)
    assert box.posted == []


def test_a_host_that_does_not_answer_says_nothing_and_loses_nothing(box):
    s = Session(box, "p-agy", "c1").human(1)
    box.tick(2)
    box.down = [{"host": "box", "error": "no answer"}]
    s.say(10, "Done.")
    box.tick(11)
    assert box.posted == []
    box.down = []
    box.tick(60)
    assert box.titles() == ["p-agy finished — your turn"]
    s.human(70)
    box.tick(71)
    box.rows.clear()
    box.tick(80)
    assert box.titles()[1:] == ["p-agy vanished mid-work"]


def test_a_fan_out_is_told_once(box):
    """From agy's status line payload (its document: a subagent's status is running or completed) to the phone."""
    import agy
    s = Session(box, "p-agy", "c1").human(1)

    def payload(*status):
        pane = {"session": "p-agy", "pane_id": "%1", "pane_pid": 10, "command": "agy", "attached": False, "path": "/p",
                "created": 1, "tag": "agy", "start": "/p", "project": ""}
        st = {"at": 200, "pane": "%1", "state": {"agent_state": "idle", "conversation_id": "c1", "subagents": [
            {"status": x, "name": "self", "role": "Track %d" % i} for i, x in enumerate(status)]}}
        s.row.update(agy.rows(now=210, reads=[{"host": {"name": "box", "user": "u", "projects": {"p": "/p"}}, "user": "u", "error": None,
                                               "projects": {}, "panes": [pane], "states": [st], "turns": {}}])[0][0], state="working")

    box.tick(2)
    payload("running", "running", "completed")
    box.tick(3)
    payload("running", "completed", "completed")
    box.tick(4)
    (title, body), = box.posted
    assert title == "p-agy: 2 agent(s) fanned out" and "Track 0" in body


def test_agy_has_its_own_mute(box, monkeypatch):
    monkeypatch.setenv("CLANKER_NTFY_MUTE", "your turn")
    s = Session(box, "p-agy", "c1").human(1).say(2, "Done.")
    box.tick(3)
    assert box.posted == []
    monkeypatch.setenv("CLANKER_AGY_NTFY_MUTE", "")
    s.human(10).say(11, "Done again.")
    box.tick(12)
    assert box.titles() == ["p-agy finished — your turn"]


def test_the_watchdog_finds_a_turn_that_the_reader_did_not_see(box, monkeypatch):
    s = Session(box, "p-agy", "c1").human(1)
    box.tick(2)
    monkeypatch.setattr(agypings, "feed", lambda st, r, cid: [])       # blind: the format changed
    s.say(10, "Done.")
    stamp = datetime.fromtimestamp(T0 + 10, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    s.row["turn_end"] = [stamp, 3]
    for at in (11, 200):
        box.tick(at)
    led = pingledger.Ledger()
    assert [m[1:] for m in agypings.check(led, box.rows, T0 + 200)] == [
        ("p-agy", "finished a turn that the notifier did not see")]
    assert agypings.check(led, box.rows, T0 + 500)[-1][1] == "agy notifier"      # its heartbeat stopped
    led.close()
