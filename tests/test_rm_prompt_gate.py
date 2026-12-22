"""rm-prompt-gate.py (PermissionRequest, Bash): a dialog for an rm is answered "deny" with what to do instead;
every other dialog and every unreadable payload is left alone. The hook never answers "allow"."""
import json
import os
import subprocess
import sys

import pytest

HOOK = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hooks", "harness", "rm-prompt-gate.py")


@pytest.fixture(autouse=True)
def scratch_data(tmp_path, monkeypatch):
    monkeypatch.setenv("CLANKER_DATA", str(tmp_path))   # the hook-error log must not land in the live one


def run(payload):
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return subprocess.run([sys.executable, HOOK], input=text, capture_output=True, text=True, timeout=20)


def bash(cmd):
    return {"hook_event_name": "PermissionRequest", "tool_name": "Bash", "tool_input": {"command": cmd}}


@pytest.mark.parametrize("cmd", [
    "rm -f $H/run-*.pid", "cd /x; rm -rf res/*", 'a && rm -rf "$T"/*', "for i in 1; do rm -rf $D/$i; done",
    "sudo rm -rf /x/*", "find . | xargs -I{} rm -f {}", 'bash -c "rm -rf $X/*"', "echo hi\nrm -rf $A/b", "rmdir $A/b",
    "/bin/rm -rf $A/*", "/usr/bin/rm -rf $A/*", "x=$(rm -rf $B/*)", "find . -exec rm -rf {} +", r"\rm -rf $A/*",
])
def test_delete_dialog_is_denied_with_instructions(cmd):
    r = run(bash(cmd))
    out = json.loads(r.stdout)["hookSpecificOutput"]
    assert r.returncode == 0 and out["hookEventName"] == "PermissionRequest"
    assert out["decision"]["behavior"] == "deny"
    assert "trash" in out["decision"]["message"] and "LITERAL ABSOLUTE" in out["decision"]["message"]


@pytest.mark.parametrize("cmd", [
    "git push origin main", "docker run --rm img", "git rm --cached x", "npm run confirm x", "ls /x/rm", "grep -n form x",
    "echo farm rmx", "cat rm.txt",
])
def test_other_dialogs_are_left_alone(cmd):
    r = run(bash(cmd))
    assert (r.returncode, r.stdout) == (0, "")


@pytest.mark.parametrize("payload", [
    "", "{bad", "[]", {"tool_name": "Write", "tool_input": {"file_path": "rm x"}}, {"tool_name": "Bash"},
    {"tool_name": "Bash", "tool_input": {"command": None}},
])
def test_unreadable_or_other_payload_is_left_alone(payload):
    r = run(payload)
    assert (r.returncode, r.stdout) == (0, "")
