"""Tests for hooks/harness/turn-structure-gate.py and iron-law-check.sh Stop wiring."""

import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GATE = os.path.join(ROOT, "hooks", "harness", "turn-structure-gate.py")
IRON = os.path.join(ROOT, "hooks", "harness", "iron-law-check.sh")


def _env(tmp_path, **extra):
    env = {k: v for k, v in os.environ.items() if k != "CLANKER_ACTIVE_JOBS"}
    env.update(
        CLANKER_DATA=str(tmp_path / "data"),
        CLANKER_HOOK_LOG=str(tmp_path / "hook.jsonl"),
        CLANKER_TMP_ROOT=str(tmp_path / "tmproot"),
        TMPDIR=str(tmp_path / "ses"),
    )
    (tmp_path / "ses").mkdir(exist_ok=True)
    env.update(extra)
    return env


def test_selftest_passes():
    r = subprocess.run([sys.executable, GATE, "--selftest"], capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, r.stderr
    assert "turn-structure-gate selftest: PASS" in r.stdout


@pytest.mark.parametrize("question", [
    "Should I deploy this build to production?",
    "May we delete the old archive directory?",
    "Do you want me to restart the worker service?",
    "Which option do you prefer for the schema migration?",
])
def test_buried_direct_question_blocks_once_then_dedups(question, tmp_path):
    msg = (
        f"{question}\n\n"
        "Notes on the diff:\n"
        "- Updated config loader\n"
        "- Checked local fixtures\n"
        "- Ready when confirmed\n"
        "- Standing by."
    )
    payload = json.dumps({"session_id": "tsg-b1", "last_assistant_message": msg})
    env = _env(tmp_path)

    r1 = subprocess.run(["bash", IRON], input=payload, capture_output=True, text=True, env=env, timeout=20)
    assert r1.returncode == 2
    assert "buried operator question" in r1.stderr

    # Exact same (session_id, msg[:200]) never loops on 2nd Stop
    r2 = subprocess.run(["bash", IRON], input=payload, capture_output=True, text=True, env=env, timeout=20)
    assert r2.returncode == 0 and r2.stderr == ""


def test_question_at_end_or_needs_you_or_quoted_passes(tmp_path):
    env = _env(tmp_path)
    cases = [
        # Question in closing 4 non-empty lines
        "Summary:\n- A\n- B\n- C\nShould I deploy this build now?",
        # Earlier question + NEEDS-YOU in closing lines
        "Should I deploy this build now?\n- A\n- B\n- C\n- D\nNEEDS-YOU: confirm production deploy",
        # Quoted in inline backticks, quotes, blockquote, or fenced code block
        'Updated regex for `Should I deploy this?` and "Do you want me to proceed?".\n'
        "> Which option do you prefer?\n"
        "```\nShould I delete old logs?\n```\n"
        "- Line 1\n- Line 2\n- Line 3\n- Line 4.",
    ]
    for idx, msg in enumerate(cases):
        p = json.dumps({"session_id": f"tsg-ok-{idx}", "last_assistant_message": msg})
        r = subprocess.run(["bash", IRON], input=p, capture_output=True, text=True, env=env, timeout=20)
        assert r.returncode == 0, (idx, r.stderr)


@pytest.mark.parametrize("closing", [
    "Started the sweep.\nI'll report back once the job completes.",
    "Kicked off validation.\nI will report back when it finishes.",
    "Queued the build.\nNEXT: collect benchmark output when done",
])
def test_ghost_wait_without_bg_launch_blocks_once(closing, tmp_path):
    tp = tmp_path / "turn.jsonl"
    # Even if an earlier turn (before the latest human prompt!) launched an Agent,
    # the CURRENT turn has 0 background launches -> must block!
    tp.write_text(
        json.dumps({"type": "user", "message": {"role": "user", "content": "earlier task"}}) + "\n"
        + json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "name": "Agent", "input": {"prompt": "old agent"}},
        ]}}) + "\n"
        + json.dumps({"type": "user", "message": {"role": "user", "content": "new task now"}}) + "\n"
        + json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "echo hi"}},
        ]}}) + "\n"
        + json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": closing},
        ]}}) + "\n"
    )
    env = _env(tmp_path)
    payload = json.dumps({"session_id": "tsg-gw", "transcript_path": str(tp), "last_assistant_message": closing})
    r1 = subprocess.run(["bash", IRON], input=payload, capture_output=True, text=True, env=env, timeout=20)
    assert r1.returncode == 2
    assert "ghost wait" in r1.stderr

    # Dedup on 2nd pass
    r2 = subprocess.run(["bash", IRON], input=payload, capture_output=True, text=True, env=env, timeout=20)
    assert r2.returncode == 0


@pytest.mark.parametrize("tool_block", [
    {"type": "tool_use", "name": "Bash", "input": {"command": "pytest", "run_in_background": True}},
    {"type": "tool_use", "name": "Agent", "input": {"prompt": "audit module"}},
    {"type": "tool_use", "name": "Monitor", "input": {"command": "wait"}},
    {"type": "tool_use", "name": "schedule", "input": {"DurationSeconds": 60}},
    {"type": "tool_use", "name": "invoke_subagent", "input": {"Prompt": "builder"}},
])
def test_real_background_launch_allows_callback_promise(tool_block, tmp_path):
    tp = tmp_path / "real_bg.jsonl"
    msg = "Launched background worker.\nI'll report back once it completes.\nNEXT: aggregate worker results"
    tp.write_text(
        json.dumps({"type": "user", "message": {"role": "user", "content": "run worker"}}) + "\n"
        + json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [tool_block]}}) + "\n"
        + json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": msg}]}}) + "\n"
    )
    env = _env(tmp_path)
    payload = json.dumps({"session_id": f"tsg-bg-{tool_block['name']}", "transcript_path": str(tp), "last_assistant_message": msg})
    r = subprocess.run(["bash", IRON], input=payload, capture_output=True, text=True, env=env, timeout=20)
    assert r.returncode == 0, r.stderr


def test_agy_direct_stop_contract(tmp_path):
    tp = tmp_path / "agy_transcript.jsonl"
    tp.write_text(
        json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "go"}) + "\n"
        + json.dumps({
            "step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE",
            "content": "Should I push the release tag?\n- a\n- b\n- c\n- d.",
        }) + "\n"
    )
    env = _env(tmp_path)
    payload = json.dumps({
        "hookEventName": "Stop",
        "conversationId": "agy-c1",
        "rootConversationId": "agy-c1",
        "transcriptPath": str(tp),
        "terminationReason": "NO_TOOL_CALL",
    })
    r = subprocess.run([sys.executable, GATE], input=payload, capture_output=True, text=True, env=env, timeout=15)
    assert r.returncode == 0
    doc = json.loads(r.stdout)
    assert doc["decision"] == "continue" and "buried operator question" in doc["reason"]
