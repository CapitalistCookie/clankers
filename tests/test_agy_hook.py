"""hooks/agy-hook.py: agy's payloads through the hook scripts of Claude Code. The files lie as `clanker sync --host` puts
them (lib/agy_setup.py), in a tmp HOME; each test uses its own conversation id, because two hooks keep markers in /tmp."""
import glob
import json
import os
import subprocess
import sys
import uuid

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "lib"))
import agy_setup  # noqa: E402


class Agy:
    def __init__(self, tmp):
        self.home, self.cid = tmp / "home", str(uuid.uuid4())
        self.hooks, self.data = self.home / "hooks", self.home / ".cache/clanker-agy/data"
        self.hooks.mkdir(parents=True)
        for rel in agy_setup.HOOK_FILES:
            (self.hooks / os.path.basename(rel)).write_bytes(open(os.path.join(REPO, rel), "rb").read())
        self.repo = self.home / "projects" / "demo"
        self.repo.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")
        (self.repo / "STATUS.md").write_text("# S\n\n## NOW\nThe marker is PELICAN.\n")
        self.git("add", ".")
        self.git("commit", "-qm", "start")
        (self.hooks / "registry.yaml").write_text("projects:\n  demo:\n    archetype: research\n")
        self.transcript, self.step = tmp / "transcript_full.jsonl", 0
        self.transcript.touch()

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=self.repo, check=True, capture_output=True)

    def record(self, typ, **e):
        self.step += 1
        with open(self.transcript, "a") as f:
            f.write(json.dumps({"step_index": self.step, "type": typ, "status": "DONE", **e}) + "\n")

    def __call__(self, event, tool=None, args=None, **more):
        d = {"hookEventName": event, "conversationId": self.cid, "rootConversationId": self.cid, "cwd": str(self.repo),
             "transcriptPath": str(self.transcript), "modelName": "gemini-4-carbon-high", **more}
        if tool:
            d["toolCall"] = {"id": "1", "name": tool, "args": args or {}}
        env = {k: v for k, v in os.environ.items() if k == "CLANKER_TMP_ROOT" or not k.startswith(("CLANKER_", "CLAUDE_", "TMUX", "GIT_"))}
        p = subprocess.run([sys.executable, "-I", "-S", str(self.hooks / "agy-hook.py")], input=json.dumps(d), text=True,
                           capture_output=True, env={**env, "HOME": str(self.home)}, timeout=60)
        assert p.returncode == 0, p.stderr
        return json.loads(p.stdout) if p.stdout.strip() else None

    def run(self, command):
        return self("PreToolUse", "run_command", {"CommandLine": command})

    def text(self, **more):
        """What the model gets before its next call."""
        got = self("PreInvocation", **more)
        return got["injectSteps"][0]["systemMessage"]["systemMessage"] if got else ""

    def errors(self):
        return [json.loads(x) for f in glob.glob(str(self.data / "raw/health/*.jsonl")) for x in open(f)]


@pytest.fixture
def agy(tmp_path):
    a = Agy(tmp_path)
    yield a
    for f in glob.glob(f"/tmp/.ironlaw-{a.cid}-*") + glob.glob(f"/tmp/cc-ctxgauge-*{a.cid}*"):
        os.unlink(f)


def test_a_command_goes_through_the_gates(agy):
    got = agy.run("tmux kill-server")
    assert got["decision"] == "deny" and "kill-server" in got["reason"]
    bg = agy.run("uvicorn app:app --port 8000 &")
    assert bg["decision"] == "deny" and "systemd-run --user" in bg["reason"]
    assert agy.run("systemd-run --user --unit=demo-dev uvicorn app:app") is None
    assert agy.run("python3 -m http.server 18123 & p=$!; kill $p") is None
    assert agy.run("ls -la") is None and agy.run("tmux -S /tmp/mine.sock kill-server") is None
    assert agy.run("python3 train.py") is None          # gate 1, check-compute.sh, is not installed: skipped, no error
    assert agy.errors() == []


def test_the_gpu_gate_runs_with_the_hosts_harness_env(agy):
    cmd = "ssh me@192.0.2.9 'nohup python3 train.py &'"
    assert agy.run(cmd) is None
    (agy.hooks / "harness.env").write_text("export GPU_HOST=192.0.2.9\nexport GPU_USER=me\n")
    assert agy.run(cmd)["decision"] == "deny"


def test_advice_waits_for_the_next_call_of_the_model(agy):
    agy("SessionStart")
    assert agy.run("git commit -m 'backtest: new Sharpe'") is None
    assert "RESEARCH COMMIT DETECTED" in agy.text()       # the registry was read without PyYAML or with it
    assert "RESEARCH COMMIT" not in agy.text()             # once
    agy.git("commit", "--allow-empty", "-qm", "all green")
    agy("PostToolUse", "run_command", {"CommandLine": "git commit -m 'all green'"}, error="")
    got = agy.text()
    assert "comments and concerns" in got and "closure-claim-verifier" in got
    assert agy.errors() == []


def test_a_brief_goes_through_both_gates(agy):
    for prompt, word in (("Read the terms of use of the site.", "legal"), ("Reduce the latency of the search.", "PARETO")):
        got = agy("PreToolUse", "invoke_subagent", {"Prompt": prompt})
        assert got["decision"] == "deny" and word in got["reason"]
    assert agy("PreToolUse", "invoke_subagent", {"Prompt": "Fix the parser."}) is None


def test_a_brief_without_a_model_runs_and_the_agent_gets_a_note(agy):
    def brief(**args):
        return agy("PreToolUse", "invoke_subagent", {"Prompt": "Fix the parser.", **args})

    agy("SessionStart")
    agy.text()
    assert brief(Model="inherit") is None and brief(Model="flash") is None and "subagent-tier-gate" not in agy.text()
    assert brief() is None and brief(Model="") is None              # two calls at once: one note
    assert agy.text().count("subagent-tier-gate") == 1 and "subagent-tier-gate" not in agy.text()
    assert agy("PreToolUse", "invoke_subagent", {"Prompt": "Read the terms of use of the site."})["decision"] == "deny"
    assert "subagent-tier-gate" not in agy.text()                   # a call that was stopped gets the reason only
    assert agy.errors() == []


def test_a_polling_timer_is_refused(agy):
    def timer(**args):
        return agy("PreToolUse", "schedule", {"Prompt": "look at the job", **args})

    got = timer(CronExpression="*/5 * * * *", MaxIterations="16")
    assert got["decision"] == "deny" and "refused a recurring `schedule` firing every 5 min (< 30)" in got["reason"]
    assert "(`DurationSeconds`)" in got["reason"] and "CronCreate" not in got["reason"]
    assert timer(CronExpression="*/29 * * * *")["decision"] == "deny"
    for ok in ({"CronExpression": "*/5 * * * *", "MaxIterations": "1"}, {"CronExpression": "0 * * * *"}, {"DurationSeconds": "60"}):
        assert timer(**ok) is None
    assert agy.errors() == []


def test_a_claim_needs_evidence_at_the_end_of_a_turn(agy):
    agy.record("PLANNER_RESPONSE", content="The change is pushed to origin.")
    end = {"terminationReason": "NO_TOOL_CALL"}
    assert agy("Stop", terminationReason="USER_CANCELED") is None
    assert agy("Stop", rootConversationId="other", **end) is None        # a subagent
    got = agy("Stop", **end)
    assert got["decision"] == "continue" and "PUSH-CLAIM" in got["reason"]
    assert agy("Stop", continuationActive=True, **end) is None           # it is said once
    assert not list((agy.data / "agy-hook").glob("*.stop.jsonl"))


def test_evidence_in_the_output_of_a_tool_is_enough(agy):
    agy.record("GENERIC", content="To github.com:x/y\n   1..2  main -> main\n")
    agy.record("PLANNER_RESPONSE", content="The change is pushed to origin.")
    assert agy("Stop", terminationReason="NO_TOOL_CALL") is None


def test_turn_structure_gate_catches_buried_question_on_agy(agy):
    agy.record(
        "PLANNER_RESPONSE",
        source="MODEL",
        content="Should I deploy this migration now?\n- step 1\n- step 2\n- step 3\n- step 4.",
    )
    got = agy("Stop", terminationReason="NO_TOOL_CALL")
    assert got["decision"] == "continue" and "buried operator question" in got["reason"]


def test_turn_structure_gate_allows_next_when_agy_background_task_started(agy):
    agy.record("USER_INPUT", content="Run the test suite")
    agy.record("PLANNER_RESPONSE", content="", tool_calls=[{"name": "run_command", "args": {"CommandLine": "pytest"}}])
    agy.record("GENERIC", content="Tool is running as a background task with task id: ses/task-1")
    agy.record("PLANNER_RESPONSE", content="Started the suite.\n\nNEXT: pytest task-1")
    assert agy("Stop", terminationReason="NO_TOOL_CALL") is None


def test_the_brief_at_a_start_a_resume_and_a_compaction(agy):
    got = agy("SessionStart")["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert got.startswith("clanker: demo · research · main@") and "PELICAN" in got
    assert "alerts" not in got                              # they are on the other machine
    assert agy("SessionStart", rootConversationId="other") is None
    assert "PELICAN" not in agy.text()
    state = agy.data / "agy-hook" / f"{agy.cid}.json"
    state.write_text(json.dumps({"pid": 1, "checkpoint": None}))
    assert "PELICAN" in agy.text()                          # an other agy process: a resume
    agy.record("CHECKPOINT", content="# Resuming", input_tokens=1, output_tokens=1)
    got = agy.text()
    assert "PELICAN" in got and "/compact just occurred" in got
    agy.record("PLANNER_RESPONSE", content="ok", input_tokens=9, output_tokens=1, cache_read_tokens=0)
    assert "PELICAN" not in agy.text()
    assert not (agy.data / "raw" / "sessions").exists()     # no session row: clanker reads the transcripts


def test_the_gauge_measures_on_agys_window(agy):
    agy("SessionStart")
    assert agy.text() == ""                                  # nothing measured yet
    agy.record("PLANNER_RESPONSE", input_tokens=2000, cache_read_tokens=100_000, output_tokens=400)
    assert "window 512k): ~80% free (102k used)" in agy.text()
    assert agy.text() == ""
    agy.record("PLANNER_RESPONSE", input_tokens=0, cache_read_tokens=400_000, output_tokens=0)
    assert "~22% of the context window REMAINING" in agy.text()
    assert "~52% of the context window REMAINING" in agy.text(modelName="claude-sonnet-5-5-low")


def test_a_notice_reaches_a_session_once(agy):
    agy("SessionStart")
    live = agy.data / "notices" / "live"
    live.mkdir(parents=True)
    (live / "n1.json").write_text(json.dumps({"to": ["demo"], "text": "The card is free.", "by": "x", "at": 1, "until": 9e12}))
    (live / "n2.json").write_text(json.dumps({"to": ["other"], "text": "Not here.", "by": "x", "at": 1, "until": 9e12}))
    (agy.data / "notices" / "version").write_text("v1\n")
    got = agy.text()
    assert "The card is free." in got and "Not here." not in got
    assert str(agy.hooks) in got and ".claude/hooks" not in got
    assert agy.text() == ""


def test_errors_stop_nothing_and_are_logged(agy):
    (agy.hooks / "tmux-server-guard.py").write_text("import sys; sys.exit(7)\n")
    assert agy.run("tmux kill-server") is None
    (agy.hooks / "context-gauge.py").write_text("raise RuntimeError('broken')\n")
    agy.record("PLANNER_RESPONSE", input_tokens=2000)
    assert agy("PreInvocation") is None
    assert {(e["hook"], e["rc"]) for e in agy.errors()} == {("pretooluse-bash-dispatch.sh", 7), ("agy-hook.py", 1)}
