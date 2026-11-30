"""hooks/harness/tmux-server-guard.py — dispatcher gate 5 (incident 2026-11-20: a
`TMUX_TMPDIR=<dir> tmux kill-server` run inside the live tmux killed the box's server,
because tmux takes the socket from $TMUX before TMUX_TMPDIR).

Verdicts on commands, then the real dispatcher with the gate installed in a tmp HOME.
No test starts, stops or reaches any tmux server.
"""
import json
import os
import shutil
import subprocess
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, "hooks", "harness")
GUARD = os.path.join(HARNESS, "tmux-server-guard.py")

DENY = [
    "tmux kill-server",
    "TMUX_TMPDIR=/var/tmp/x tmux kill-server",                  # the incident
    "env -u TMUX TMUX_TMPDIR=/x tmux kill-server",
    "tmux -L default kill-server",
    "tmux -S /tmp/tmux-%d/default kill-server" % os.getuid(),
    "cd /x && tmux kill-ser 2>/dev/null; true",
    "tmux attach \\; kill-server",
    "tmux new -d -s a ';' kill-server",
    "tmux kill-session -a",
    "tmux kill-session -a -t keep",
    "sudo tmux kill-server",
    "timeout 5 tmux kill-server",
    "/usr/bin/tmux kill-server",
    "pkill -9 -f 'tmux.*devtmux'",
    "killall tmux",
    "kill $(pgrep tmux)",
    "kill -9 `pidof tmux`",
    "systemctl --user restart tmux-keep.service",
    "for s in a b; do tmux kill-server; done",
    "ls\ntmux kill-server",
    "bash <<'EOF'\ntmux kill-server\nEOF",                    # a shell reads the heredoc: it runs
    "ssh host <<EOF\ntmux kill-server\nEOF",
    'echo "$(tmux kill-server)"',                              # substitution inside double quotes runs
    'echo "`tmux kill-server`"',
    "x=`tmux kill-server`",
]
ALLOW = [
    "tmux -L walk kill-server",
    "tmux -S /var/tmp/private.sock kill-server",
    "tmux -S/var/tmp/private.sock kill-ser",
    "tmux kill-session -t =walk-agy-open",
    "tmux ls",
    "tmux list-panes -a -F '#{pane_id}'",
    'echo "tmux kill-server is bad"',
    'git commit -m "never run tmux kill-server"',
    "grep -n kill-server hooks/harness/tmux-server-guard.py",
    "pgrep -af tmux",
    "ls -la",
    # text that mentions the incident is not a command (the first version blocked the lesson)
    "python3 - <<'PYEOF'\nprint('ran `TMUX_TMPDIR=x tmux kill-server`')\nPYEOF",
    "cat > /tmp/notes.md <<'EOF'\nnever `tmux kill-server`; never pkill tmux\nEOF",
    "git commit -m 'gate: deny `tmux kill-server` without -S'",
    "git commit -F - <<'EOF'\nhooks: deny tmux kill-server\n\nkill $(pgrep tmux) too\nEOF",
]


def _check(cmd, env=None):
    p = subprocess.run([sys.executable, GUARD, "--check", cmd], capture_output=True, text=True,
                       env=env or os.environ, timeout=10)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


@pytest.mark.parametrize("cmd", DENY)
def test_denied(cmd):
    out = _check(cmd)
    assert out.startswith("BLOCKED"), (cmd, out)


@pytest.mark.parametrize("cmd", ALLOW)
def test_allowed(cmd):
    assert _check(cmd) == "allowed", cmd


def test_the_socket_of_TMUX_is_live_even_when_not_default(tmp_path):
    sock = str(tmp_path / "live.sock")
    env = dict(os.environ, TMUX=f"{sock},123,0")
    assert _check(f"tmux -S {sock} kill-server", env).startswith("BLOCKED")
    assert _check(f"tmux -S {tmp_path}/other.sock kill-server", env) == "allowed"


def test_hook_payload_gives_a_deny_decision():
    payload = {"tool_name": "Bash", "session_id": "s", "cwd": "/",
               "tool_input": {"command": "TMUX_TMPDIR=/x tmux kill-server"}}
    p = subprocess.run([sys.executable, GUARD], input=json.dumps(payload), capture_output=True,
                       text=True, timeout=10)
    assert p.returncode == 0
    d = json.loads(p.stdout)["hookSpecificOutput"]
    assert d["permissionDecision"] == "deny" and "-S" in d["permissionDecisionReason"]
    payload["tool_input"]["command"] = "tmux ls"
    p = subprocess.run([sys.executable, GUARD], input=json.dumps(payload), capture_output=True,
                       text=True, timeout=10)
    assert p.returncode == 0 and p.stdout.strip() == ""


def test_dispatcher_runs_the_gate(tmp_path):
    hooks = tmp_path / ".claude" / "hooks"
    hooks.mkdir(parents=True)
    for name in ("pretooluse-bash-dispatch.sh", "tmux-server-guard.py"):
        shutil.copy(os.path.join(HARNESS, name), hooks / name)
    env = dict(os.environ, HOME=str(tmp_path), CLANKER_HARNESS_ENV="/dev/null",
               CLANKER_DATA=str(tmp_path / "data"))

    def run(cmd):
        payload = {"tool_name": "Bash", "session_id": "s", "cwd": str(tmp_path), "tool_input": {"command": cmd}}
        return subprocess.run(["bash", str(hooks / "pretooluse-bash-dispatch.sh")], input=json.dumps(payload),
                              capture_output=True, text=True, env=env, timeout=30)

    p = run("TMUX_TMPDIR=/var/tmp/x tmux kill-server")
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    p = run("tmux -S /var/tmp/x/sock kill-server")
    assert p.returncode == 0 and p.stdout.strip() == ""
    p = run("ls")
    assert p.returncode == 0 and p.stdout.strip() == ""
