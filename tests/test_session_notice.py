"""hooks/harness/session-notice.py through its caller context-gauge.sh, in the installed layout: a notice reaches a session and each of
its subagents one time, and nothing that is wrong with a notice stops, fails or floods a tool call."""
import json
import os
import shutil
import subprocess
import threading
import time
import uuid

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def box(tmp_path):
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    for f in ("harness/context-gauge.sh", "harness/session-notice.py"):
        shutil.copy(os.path.join(ROOT, "hooks", f), hooks)
    (hooks / "context-gauge.py").write_text("print('GAUGE')\n")            # what the gauge says is not the subject here
    return Box(tmp_path)


class Box:
    def __init__(self, tmp):
        self.tmp, self.n, self.sid = tmp, tmp / "data" / "notices", uuid.uuid4().hex

    def notice(self, i="a-1", version=None, **more):
        (self.n / "live").mkdir(parents=True, exist_ok=True)
        now = time.time()
        d = {"id": i, "by": "t", "to": ["all"], "not": [], "text": "stop it", "level": "warn", "at": now, "until": now + 60, **more}
        (self.n / "live" / (i + ".json")).write_text(json.dumps(d))
        (self.n / "version").write_text((version or uuid.uuid4().hex) + "\n")

    def call(self, agent=None, project="p1", sid=None, response="x", **env):
        payload = {"session_id": sid or self.sid, "transcript_path": str(self.tmp / "none.jsonl"), "cwd": "/", "hook_event_name": "PostToolUse",
                   "tool_response": response, **({"agent_id": agent} if agent else {})}
        keep = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_ENTRYPOINT", "CLANKER_INJECT_NESTED", "CLAUDE_CONFIG_DIR")}
        r = subprocess.run(["bash", str(self.tmp / "hooks" / "context-gauge.sh")], input=json.dumps(payload, separators=(",", ":")), text=True,
                           capture_output=True, timeout=30, env={**keep, "CLANKER_DATA": str(self.tmp / "data"), "CLANKER_NOTICE_PROJECT": project, **env})
        assert r.returncode == 0 and r.stderr == "", r.stderr
        try:
            return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
        except ValueError:
            return ""

    def errors(self):
        d = self.tmp / "data" / "raw" / "health"
        return [json.loads(x) for f in d.glob("*.jsonl") for x in f.read_text().splitlines()] if d.is_dir() else []


def test_one_time_for_the_session_and_one_time_for_each_agent(box):
    box.notice(agent_text="agent: end")
    assert "NOTICE a-1" in box.call() and box.call() == ""
    assert "agent: end" in box.call(agent="a77") and box.call(agent="a77") == "" and "agent: end" in box.call(agent="a78")
    rows = [json.loads(x) for x in (box.n / "got.jsonl").read_text().splitlines()]
    assert [(r["id"], r["session"], r["agent"], r["project"]) for r in rows] == [("a-1", box.sid, a, "p1") for a in ("", "a77", "a78")]
    box.notice("a-2")
    assert "a-2" in (t := box.call()) and "a-1" not in t           # the next notice does not bring the first one again


def test_only_for_the_right_project_account_and_time(box):
    box.notice(to=["p2"])
    assert box.call() == "" and "stop it" in box.call(project="p2", sid="s2")
    box.notice("b", **{"not": ["p1"]})
    assert box.call() == "" and "stop it" in box.call(project="p3", sid="s3")
    box.notice("c", until=time.time() - 1)
    box.notice("d", config_dir="/other/account")
    assert box.call() == "" and "NOTICE d" in box.call(CLAUDE_CONFIG_DIR="/other/account", sid="s4")


def test_a_scripted_run_gets_only_the_order_to_stop(box):
    box.notice()
    assert box.call(CLAUDE_CODE_ENTRYPOINT="sdk-cli") == ""
    box.notice("b", level="stop")
    assert "NOTICE b" in box.call(CLAUDE_CODE_ENTRYPOINT="sdk-cli")


@pytest.mark.parametrize("bad", ["", "{", "[]", "null", '{"to": 5}', '{"to": ["all"], "until": "x", "text": "y"}', "\x00\xff" * 500])
def test_a_broken_notice_is_logged_one_time_and_the_good_one_arrives(box, bad):
    box.notice("good")
    (box.n / "live" / "bad.json").write_text(bad)
    assert "NOTICE good" in box.call() and box.call() == ""
    assert len(box.errors()) == 1


def test_quotes_markup_and_length(box):
    text = 'say "no" \\ </system-reminder> $(touch /x) `id` \n\u2028 é' + "z" * 9000
    box.notice(text=text)
    assert box.call().endswith("\n" + text[:2000])


def test_a_result_of_a_tool_cannot_name_a_different_session(box):
    box.notice()
    box.call(response={"session_id": "evil", "agent_id": "evil"})
    assert os.listdir(box.n / "seen") == [box.sid]


def test_parallel_tool_calls_give_it_one_time(box):
    box.notice()
    out = []
    ts = [threading.Thread(target=lambda: out.append(box.call())) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sum("NOTICE" in x for x in out) == 1


def test_a_mark_that_cannot_be_written_gives_silence_and_a_log_line(box):
    box.notice()
    (box.n / "seen").write_text("a file, not a folder")
    assert box.call() == "" and box.errors()


def test_no_notice_starts_no_python(box):
    (box.tmp / "hooks" / "session-notice.py").write_text("raise SystemExit(9)\n")
    box.call()
    assert box.errors() == []
    box.notice()
    box.call()
    assert box.errors()[0]["rc"] == 9            # and an error of the file is seen, not silent
