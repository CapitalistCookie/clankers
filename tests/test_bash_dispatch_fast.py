"""The fast path of the Bash dispatcher (hooks/harness/pretooluse-bash-dispatch.sh): a payload that concerns no gate ends
without jq, and one that jq refuses still gets its exit 2 (2026-12-24: a stray \\n between two fields once passed)."""
import json
import os
import resource
import subprocess

import pytest

HOOK = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hooks", "harness", "pretooluse-bash-dispatch.sh")
OK = json.dumps({"session_id": "s", "tool_name": "Bash", "tool_input": {"command": 'ls "a b" \\ \n é', "timeout": 5}, "x": {"y": None}},
                ensure_ascii=False, separators=(",", ":"))


def run(payload, tmp_path):
    """(exit code, was jq started): a jq in front of the real one leaves a mark."""
    fake = tmp_path / "bin"
    fake.mkdir(exist_ok=True)
    (fake / "jq").write_text(f'#!/bin/bash\n: > "{tmp_path}/jq-ran"\nPATH="${{PATH#*:}}" exec jq "$@"\n')
    (fake / "jq").chmod(0o755)
    env = dict(os.environ, PATH=f"{fake}:{os.environ['PATH']}", CLANKER_HARNESS_ENV="/dev/null", CLANKER_HOOKS_DIR=str(tmp_path))
    r = subprocess.run(["bash", HOOK], input=payload.encode(), capture_output=True, env=env, timeout=30)
    return r.returncode, (tmp_path / "jq-ran").exists()


def test_a_plain_command_ends_without_jq(tmp_path):
    assert run(OK, tmp_path) == (0, False)


@pytest.mark.parametrize("payload", [
    OK[:-1], OK + "x", OK.replace("ls ", "ls \\q"), OK.replace('"x":', '\\n"x":'), OK.replace('"x":', 'S"x":'), OK.replace("null", "nul"),
    OK.replace('{"command"', '["command"'), '{"tool_input":"ls"}', '{"tool_input":{"command":"ls"},"tool_input":"x"}', "{", "[]"])
def test_a_payload_that_jq_refuses_is_blocked(payload, tmp_path):
    assert run(payload, tmp_path) == (2, True)


@pytest.mark.parametrize("command", ["tmux ls", "ssh host", "python3 x.py", "git commit", "gpu-train x", "\x01"])
def test_a_word_of_a_gate_takes_the_full_path(command, tmp_path):
    assert run(json.dumps({"tool_input": {"command": command}}, separators=(",", ":")), tmp_path) == (0, True)


def test_a_long_command_with_an_accent_in_it_costs_no_more(tmp_path):
    # 2026-12-24: in a UTF-8 locale the proof read the rest of the payload again at each escape: 277 ms for 14 KB
    long = json.dumps({"tool_input": {"command": 'echo "é"\n' * 2500}}, ensure_ascii=False, separators=(",", ":"))
    a = resource.getrusage(resource.RUSAGE_CHILDREN)
    assert run(long, tmp_path) == (0, False)
    b = resource.getrusage(resource.RUSAGE_CHILDREN)
    assert b.ru_utime - a.ru_utime < 0.5
