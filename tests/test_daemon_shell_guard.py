"""Tests for hooks/harness/daemon-shell-guard.py and pretooluse-bash-dispatch.sh wiring."""

import importlib.util
import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GUARD = os.path.join(ROOT, "hooks", "harness", "daemon-shell-guard.py")
DISPATCH = os.path.join(ROOT, "hooks", "harness", "pretooluse-bash-dispatch.sh")


def _load_guard():
    spec = importlib.util.spec_from_file_location("daemon_shell_guard", GUARD)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_selftest_passes():
    r = subprocess.run([sys.executable, GUARD, "--selftest"], capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, r.stderr
    assert "daemon-shell-guard selftest: PASS" in r.stdout


@pytest.mark.parametrize("cmd,bg", [
    ("npx vite --port 5173", True),
    ("vite --host 0.0.0.0 &", False),
    ("pnpm next dev -p 3000 &", False),
    ("uvicorn app:app --reload", True),
    ("nohup python3 -m uvicorn main:app >/tmp/u.log 2>&1 &", False),
    ("gunicorn wsgi:app -b 127.0.0.1:8000 &", False),
    ("python3 -m http.server 8080 &", False),
    ("socat TCP-LISTEN:9000,fork TCP:127.0.0.1:9001 &", False),
    ("tailscale serve --bg 8080", True),
    ("tailscale funnel 443 &", False),
    ("ssh -N -L 18080:127.0.0.1:8080 example-host &", False),
    ("ssh -R 19000:127.0.0.1:3000 example-host", True),
    ("kill 9999 || true; uvicorn app:app &", False),
])
def test_standing_background_servers_are_denied(cmd, bg, tmp_path):
    payload = json.dumps({
        "session_id": "dsg-1",
        "tool_name": "Bash",
        "tool_input": {"command": cmd, **({"run_in_background": True} if bg else {})},
    })
    env = dict(os.environ, CLANKER_DATA=str(tmp_path / "data"), CLANKER_HARNESS_ENV="/dev/null",
               CLANKER_HOOKS_DIR=os.path.join(ROOT, "hooks", "harness"))
    r = subprocess.run(["bash", DISPATCH], input=payload, capture_output=True, text=True, env=env, timeout=15)
    assert r.returncode == 0
    out = json.loads(r.stdout)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "systemd-run --user" in out["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize("cmd,bg", [
    ("ls -la", False),
    ("cd web && npx vite build", False),
    ("npx next build && npx next lint", False),
    ("uvicorn app:app --version 2>&1", False),
    ("systemd-run --user --unit=myproj-dev npx vite --port 5173", False),
    ("systemd-run --user --unit=myproj-dev uvicorn app:app", True),
    ("python3 -m http.server 18921 & p=$!; sleep 0.1; curl -sf http://127.0.0.1:18921/; kill $p", False),
    ("trap 'kill $p 2>/dev/null' EXIT; python3 -m http.server 18921 & p=$!; curl -sf http://127.0.0.1:18921/", False),
    ("tailscale serve status", False),
    ("tailscale funnel reset", False),
    ("ssh -N -L 58123:127.0.0.1:8080 example-host", False),
    ("systemd-run --user --unit=myproj-tunnel ssh -N -L 58123:127.0.0.1:8080 example-host", False),
    ("ssh -N -L 58123:127.0.0.1:8080 example-host & p=$!; sleep 0.1; kill $p", False),
    ("ssh example-host 'echo a && echo b'", False),
    ("echo 'http://127.0.0.1:8000/?a=1&b=2' && echo vite", False),
])
def test_systemd_ephemeral_and_foreground_commands_pass(cmd, bg, tmp_path):
    payload = json.dumps({
        "session_id": "dsg-ok",
        "tool_name": "Bash",
        "tool_input": {"command": cmd, **({"run_in_background": True} if bg else {})},
    })
    env = dict(os.environ, CLANKER_DATA=str(tmp_path / "data"), CLANKER_HARNESS_ENV="/dev/null",
               CLANKER_HOOKS_DIR=os.path.join(ROOT, "hooks", "harness"))
    r = subprocess.run(["bash", DISPATCH], input=payload, capture_output=True, text=True, env=env, timeout=15)
    assert r.returncode == 0
    assert r.stdout.strip() == ""


def test_agy_native_payload_format(tmp_path):
    env = dict(os.environ, CLANKER_DATA=str(tmp_path / "data"))
    deny_payload = json.dumps({
        "conversationId": "c1",
        "cwd": "/tmp",
        "toolCall": {"name": "run_command", "args": {"CommandLine": "uvicorn app:app", "IsDaemon": True}},
    })
    r = subprocess.run([sys.executable, GUARD], input=deny_payload, capture_output=True, text=True, env=env, timeout=15)
    assert r.returncode == 0
    doc = json.loads(r.stdout)
    assert doc["decision"] == "deny" and "systemd-run" in doc["reason"]

    ok_payload = json.dumps({
        "conversationId": "c1",
        "cwd": "/tmp",
        "toolCall": {"name": "run_command", "args": {"CommandLine": "npx vite build", "IsDaemon": False}},
    })
    r_ok = subprocess.run([sys.executable, GUARD], input=ok_payload, capture_output=True, text=True, env=env, timeout=15)
    assert r_ok.returncode == 0 and r_ok.stdout.strip() == ""
