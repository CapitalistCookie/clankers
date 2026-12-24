"""pareto-gate.py (global rule 35): speed, quality and space are judged together.

A final answer that claims a gain, and a brief that orders tuning, name all three axes.
Hermetic: each hook runs as a subprocess with a fake payload; CLANKER_DATA is in tmp_path."""
import json
import os
import subprocess
import sys

import pytest

HOOKS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hooks", "harness")
FULL = '\nDeliver your final report via SendMessage with to: "main", AND make that report your final message.'
GAINS = {
    "The parser is now 3x faster.": ["quality", "space"],
    "The new index is 2,000 times faster than before.": ["quality", "space"],
    "Startup went well: 35% smaller, and it loads in 2 s.": ["quality"],
    "I cut memory by 40%.": ["speed", "quality"],
    "This reduced latency from 90 ms to 40 ms with the same output.": ["space"],
    "The model makes 10% fewer errors.": ["speed", "space"],
}
FINE = [
    "It is 3x faster, the output is identical, and memory did not change.",
    "It is 3x faster. Quality and memory: not measured.",
    "I fixed the login. The page has 3 times as many rows now.",
    'The advert says "3x faster", and I removed it.',
    "I raised the container memory limit from 512 MB to 1 GB.",
    "The job costs 5% more.",
]
TUNING = [
    "Reduce the latency of the search.",
    "Quantize the model to INT4 and report the accuracy.",
    "Make the build faster.",
    "Compress the textures of the scene.",
]
WORK = [
    "Fix the login page.",
    "Prune your own build output at the end.",
    "STATUS.md is at 150 lines now, so compress where you add.",
    "Do not optimize anything; only measure.",
    "Reduce the latency; quality and memory must not get worse.",
    "Reduce the latency.\nPARETO: report all three.",
]


def _run(tmp_path, args, text):
    env = dict(os.environ, CLANKER_DATA=str(tmp_path / "data"), CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS="1")
    return subprocess.run(args, input=text, capture_output=True, text=True, env=env, timeout=120)


def _gate(tmp_path, text, *args):
    return _run(tmp_path, [sys.executable, os.path.join(HOOKS, "pareto-gate.py"), *args], text)


def _brief(tmp_path, prompt):
    payload = {"session_id": "s1", "cwd": str(tmp_path), "tool_name": "Agent", "tool_input": {"prompt": prompt + FULL}}
    return _run(tmp_path, [sys.executable, os.path.join(HOOKS, "subagent-delivery-gate.py")], json.dumps(payload))


@pytest.mark.parametrize("text", GAINS)
def test_a_gain_names_the_axes_that_the_answer_left_out(tmp_path, text):
    r = _gate(tmp_path, text, "--claim")
    assert r.returncode == 0 and f"what happened to {' and '.join(GAINS[text])}." in r.stdout


@pytest.mark.parametrize("text", FINE)
def test_other_answers_pass(tmp_path, text):
    r = _gate(tmp_path, text, "--claim")
    assert (r.returncode, r.stdout, r.stderr) == (0, "", "")


def test_the_stop_hook_names_one_claim_one_time_and_three_claims_at_most(tmp_path):
    hook = ["bash", os.path.join(HOOKS, "iron-law-check.sh")]
    session = f"pareto-test-{os.getpid()}"

    def stop(text):
        r = _run(tmp_path, hook, json.dumps({"session_id": session, "last_assistant_message": text}))
        return r.returncode, "rule 35" in r.stderr
    home = os.environ.get("HOME")
    os.environ["HOME"] = str(tmp_path)      # the telemetry line of the hook stays out of the live log
    try:
        assert stop("It is 2x faster.") == (2, True)
        assert stop("It is 2x faster.") == (0, False)
        assert [stop(f"It is {n}x faster.") for n in (3, 4, 5)] == [(2, True), (2, True), (0, False)]
    finally:
        os.environ["HOME"] = home or ""
        for name in os.listdir("/tmp"):
            if name.startswith(f".ironlaw-{session}-"):
                os.unlink(os.path.join("/tmp", name))


@pytest.mark.parametrize("text", TUNING)
def test_a_brief_that_orders_tuning_names_all_axes(tmp_path, text):
    r = _brief(tmp_path, text)
    assert r.returncode == 2 and "rule 35" in r.stderr and "PARETO: measure" in r.stderr
    line = r.stderr[r.stderr.index("PARETO: measure"):].strip()
    assert _brief(tmp_path, text + "\n" + line).returncode == 0


@pytest.mark.parametrize("text", WORK)
def test_other_briefs_pass(tmp_path, text):
    r = _brief(tmp_path, text)
    assert (r.returncode, r.stderr) == (0, "")


def _agy(tmp_path, answer=None, **payload):
    if answer is not None:
        path = tmp_path / "transcript.jsonl"
        steps = [{"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "It is 9x faster."},
                 {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": answer},
                 {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": None}, {"source": "SYSTEM", "type": "GENERIC"}]
        path.write_text("".join(json.dumps(s) + "\n" for s in steps) + "{cut line")
        payload = {"hookEventName": "Stop", "transcriptPath": str(path), "terminationReason": "NO_TOOL_CALL", **payload}
    r = _gate(tmp_path, json.dumps(payload))
    assert r.returncode == 0 and r.stderr == ""
    return json.loads(r.stdout) if r.stdout else None


def test_agy_is_asked_to_continue_one_time(tmp_path):
    answer = _agy(tmp_path, "The parser is now 3x faster.")
    assert set(answer) == {"decision", "reason"} and answer["decision"] == "continue" and "3x faster" in answer["reason"]
    assert _agy(tmp_path, "The parser is now 3x faster.", continuationActive=True) is None
    assert _agy(tmp_path, "The parser is now 3x faster.", terminationReason="USER_CANCELED") is None
    assert _agy(tmp_path, "I fixed the parser.") is None


@pytest.mark.parametrize("wrap", [lambda p: {"Prompt": p}, lambda p: {"Subagents": [{"Prompt": "Fix it."}, {"Prompt": p}]}])
def test_agy_brief(tmp_path, wrap):
    def call(name, prompt):
        return _agy(tmp_path, hookEventName="PreToolUse", toolCall={"name": name, "args": wrap(prompt)})
    assert call("invoke_subagent", "Reduce the latency of the search.")["decision"] == "deny"
    assert call("invoke_subagent", "Fix the login page.") is None
    assert call("run_command", "Reduce the latency of the search.") is None


def test_a_fault_passes_and_is_logged(tmp_path):
    r = _gate(tmp_path, "{not json")
    assert (r.returncode, r.stdout, r.stderr) == (0, "", "")
    rows = [json.loads(l) for f in (tmp_path / "data" / "raw" / "health").iterdir() for l in f.read_text().splitlines()]
    assert rows[-1]["hook"] == "pareto-gate.py" and rows[-1]["stderr_tail"].startswith("check: ")
