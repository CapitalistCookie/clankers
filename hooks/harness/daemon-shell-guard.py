#!/usr/bin/env python3
# distribution source: synced to ~/.claude/hooks by clanker sync (do not edit the installed copy)
"""daemon-shell-guard: deny raw background dev servers / port forwarders in Bash.

Standing background shells (`vite`, `next dev`, `uvicorn`, `gunicorn`,
`python3 -m http.server`, `socat`, `tailscale serve/funnel`, `ssh -N/-L/-R`) keep a
session in `status == "shell"` and get torn down with the shell. Launch standing
services with `systemd-run --user --unit=<project>-dev ...`. Ephemeral one-liner
test commands that clean up in the same command (`trap ... EXIT` or `kill $pid`) pass.

Supports both Claude Code (`tool_input.{command,run_in_background}`) and
Antigravity CLI (`toolCall.args.{CommandLine,IsDaemon}`) payloads, plus
`--selftest`. Standard library only; fails open on unexpected errors.
"""
# ---- hook-error log: the same block in every clanker python hook ----------------
# A failure that the hook swallows (the hook stays fail-open for the session)
# appends one JSON line {ts, hook, session_id, cwd, rc, stderr_tail} to
# $CLANKER_DATA/raw/health/hook-errors-<UTC day>.jsonl (default /data/clanker),
# where `clanker doctor --harness` counts it. hook_err never raises, never
# blocks and never writes to stdout. Usage: hook_err(rc, step, error text or
# exception); stderr_tail is "<step>: " plus the end of the text (of the
# traceback, for an exception), 300 characters at most. Set
# HOOK_ERR["session_id"] and HOOK_ERR["cwd"] once the payload is parsed; a
# script read from stdin has no __file__ and sets HOOK_ERR["hook"] as well.
import os as _he_os
import sys as _he_sys

HOOK_ERR = {"hook": _he_os.path.basename(globals().get("__file__") or "") or "?",
            "session_id": "", "cwd": ""}


def hook_err(rc, step, err=""):
    try:
        import json
        import time
        import traceback
        if isinstance(err, BaseException):
            err = "".join(traceback.format_exception(type(err), err, err.__traceback__))
        step, err = str(step), str(err or "").strip()
        room = 298 - len(step)
        msg = (step + ": " + err[-room:]) if err and room > 0 else step
        try:
            cwd = HOOK_ERR.get("cwd") or _he_os.getcwd()
        except OSError:
            cwd = ""
        rc = int(rc) if str(rc).lstrip("-").isdigit() else 1
        now = time.gmtime()
        d = _he_os.path.join(_he_os.environ.get("CLANKER_DATA") or "/data/clanker",
                             "raw", "health")
        _he_os.makedirs(d, exist_ok=True)
        row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", now),
               "hook": str(HOOK_ERR.get("hook") or "?"),
               "session_id": str(HOOK_ERR.get("session_id") or ""), "cwd": str(cwd),
               "rc": rc, "stderr_tail": msg[:300]}
        path = _he_os.path.join(d, "hook-errors-" + time.strftime("%Y-%m-%d", now) + ".jsonl")
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except Exception:
        pass
# ---- end of hook-error log --------------------------------------------------------

import json
import re
import sys

SERVER_PATTERNS = (
    ("vite", re.compile(r"(?:^|[;&|()\s])(?:npx\s+|pnpm\s+|yarn\s+|bunx?\s+)?vite(?:\s|$)(?!\s*(?:build|optimize|--version|-v|--help|-h)\b)")),
    ("next dev", re.compile(r"(?:^|[;&|()\s])(?:npx\s+|pnpm\s+|yarn\s+|bunx?\s+)?next\s+dev(?:\s|$|;|&)")),
    ("uvicorn", re.compile(r"(?:^|[;&|()\s]|-m\s+)uvicorn(?:\s|$)(?!\s*(?:--version|--help|-h)\b)")),
    ("gunicorn", re.compile(r"(?:^|[;&|()\s]|-m\s+)gunicorn(?:\s|$)(?!\s*(?:--version|--help|-h)\b)")),
    ("http.server", re.compile(r"\bpython[23]?(?:\.\d+)?\b[^;\n|&]*\s-m\s+http\.server\b")),
    ("socat", re.compile(r"(?:^|[;&|()\s])socat(?:\s|$)(?!\s*(?:-V|-h|--help)\b)")),
    ("tailscale serve/funnel", re.compile(r"(?:^|[;&|()\s])(?:sudo\s+)?tailscale\s+(?:serve|funnel)(?:\s|$)(?!\s*(?:status|reset|off|--help|-h)\b)")),
    ("ssh tunnel", re.compile(r"(?:^|[;&|()\s])ssh\b[^;\n|&]*\s-[fnTtvq46AaCgKkMsVXxYy]*[NLR](?:\s|[0-9:]|$)")),
)

SYSTEMD_RUN_RE = re.compile(r"\bsystemd-run\b")
TRAP_EXIT_RE = re.compile(r"\btrap\b[^\n]*\b(?:EXIT|INT|TERM|0)\b")
KILL_RE = re.compile(r"(?:^|[;&|\s])kill(?:\s|$)")
QUOTED_RE = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")
COMMENT_RE = re.compile(r"(?m)(?:^|(?<=\s))#.*$")


def _strip_quotes_and_comments(cmd):
    s = QUOTED_RE.sub(" '' ", cmd)
    return COMMENT_RE.sub("", s)


def _background_amp_positions(unquoted):
    """Positions of real shell background `&` operators (excluding &&, 2>&1, &>, |&)."""
    masked = re.sub(r"[0-9]*>&[0-9-]*|&>>?|\|&|&&", lambda m: " " * len(m.group(0)), unquoted)
    return [m.start() for m in re.finditer(r"&", masked)]


def check_command(cmd, run_in_background=False):
    """Return a deny reason string if `cmd` launches an unguarded background server, else None."""
    if not cmd or not cmd.strip():
        return None
    if SYSTEMD_RUN_RE.search(cmd):
        return None

    unquoted = _strip_quotes_and_comments(cmd)
    matched_name = None
    matched_pos = None
    for name, rx in SERVER_PATTERNS:
        m = rx.search(unquoted)
        if m:
            matched_name = name
            matched_pos = m.start()
            break
    if not matched_name:
        return None

    amp_positions = _background_amp_positions(unquoted)
    amps_after_server = [pos for pos in amp_positions if pos >= matched_pos]
    is_bg = bool(run_in_background) or bool(amps_after_server)
    if not is_bg:
        return None

    if TRAP_EXIT_RE.search(unquoted):
        return None
    if not run_in_background and amps_after_server:
        first_bg_amp = amps_after_server[0]
        if KILL_RE.search(unquoted[first_bg_amp + 1:]):
            return None

    return (
        f"daemon-shell-guard: refused raw background launch of `{matched_name}`. "
        "Standing background dev servers and port forwarders hold session status=\"shell\" "
        "and die with the shell. Launch standing services via systemd-run instead:\n"
        "  systemd-run --user --unit=<project>-dev --working-directory=\"$PWD\" <command>\n"
        "(For ephemeral one-liner tests, clean up in the same command with "
        "`trap 'kill $p' EXIT` or `kill $p` after the test.)"
    )


def evaluate_payload(data):
    """Return (is_agy, deny_reason_or_None) for a parsed hook payload dict."""
    if not isinstance(data, dict):
        return False, None
    call = data.get("toolCall")
    if isinstance(call, dict):
        if call.get("name") not in ("run_command", "Bash", None):
            return True, None
        args = call.get("args") if isinstance(call.get("args"), dict) else {}
        cmd = str(args.get("CommandLine") or args.get("command") or "")
        bg = bool(args.get("IsDaemon") is True or args.get("run_in_background") is True)
        return True, check_command(cmd, run_in_background=bg)

    ti = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    cmd = str(ti.get("command") or "")
    bg = bool(ti.get("run_in_background") is True or ti.get("IsDaemon") is True)
    return False, check_command(cmd, run_in_background=bg)


def _selftest():
    must_deny = [
        ({"tool_input": {"command": "uvicorn app:app --port 8000", "run_in_background": True}}, "uvicorn"),
        ({"tool_input": {"command": "nohup npx vite --port 5173 >/tmp/v.log 2>&1 &"}}, "vite"),
        ({"tool_input": {"command": "pnpm next dev -p 3000 &"}}, "next dev"),
        ({"tool_input": {"command": "gunicorn wsgi:app -b 127.0.0.1:8000 &"}}, "gunicorn"),
        ({"tool_input": {"command": "python3 -m http.server 8080 &"}}, "http.server"),
        ({"tool_input": {"command": "socat TCP-LISTEN:9000,fork TCP:127.0.0.1:9001 &"}}, "socat"),
        ({"tool_input": {"command": "tailscale serve --bg 8080", "run_in_background": True}}, "tailscale"),
        ({"tool_input": {"command": "ssh -N -L 8080:127.0.0.1:8080 devhost &"}}, "ssh tunnel"),
        ({"tool_input": {"command": "ssh -R 9000:127.0.0.1:3000 devhost", "run_in_background": True}}, "ssh tunnel"),
        ({"toolCall": {"name": "run_command", "args": {"CommandLine": "uvicorn main:app", "IsDaemon": True}}}, "uvicorn"),
        ({"tool_input": {"command": "kill 1234 || true; uvicorn app:app --port 8000 &"}}, "uvicorn"),
    ]
    must_allow = [
        {"tool_input": {"command": "ls -la"}},
        {"tool_input": {"command": "cd web && npx vite build"}},
        {"tool_input": {"command": "npx next build && npx next lint"}},
        {"tool_input": {"command": "uvicorn app:app --version 2>&1"}},
        {"tool_input": {"command": "systemd-run --user --unit=demo-dev uvicorn app:app --port 8000"}},
        {"tool_input": {"command": "systemd-run --user --unit=demo-dev npx vite", "run_in_background": True}},
        {"tool_input": {"command": "python3 -m http.server 18123 & p=$!; sleep 0.1; curl -sf http://127.0.0.1:18123/; kill $p"}},
        {"tool_input": {"command": "trap 'kill $p 2>/dev/null' EXIT; python3 -m http.server 18123 & p=$!; curl -sf http://127.0.0.1:18123/"}},
        {"tool_input": {"command": "tailscale serve status"}},
        {"tool_input": {"command": "ssh -N -L 8080:127.0.0.1:8080 devhost"}},
        {"tool_input": {"command": "systemd-run --user --unit=tunnel-dev ssh -N -L 8080:127.0.0.1:8080 devhost"}},
        {"tool_input": {"command": "ssh devhost 'echo a && echo b'"}},
        {"toolCall": {"name": "run_command", "args": {"CommandLine": "npx vite build", "IsDaemon": False}}},
    ]
    for payload, expected in must_deny:
        _agy, reason = evaluate_payload(payload)
        if not reason or expected not in reason:
            sys.stderr.write(f"daemon-shell-guard selftest FAIL (expected deny {expected}): {payload} -> {reason}\n")
            return 1
    for payload in must_allow:
        _agy, reason = evaluate_payload(payload)
        if reason is not None:
            sys.stderr.write(f"daemon-shell-guard selftest FAIL (expected allow): {payload} -> {reason}\n")
            return 1
    print("daemon-shell-guard selftest: PASS")
    return 0


def main():
    if sys.argv[1:] == ["--selftest"]:
        return _selftest()
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            return 0
        data = json.loads(raw)
        if isinstance(data, dict):
            HOOK_ERR["session_id"] = str(data.get("session_id") or data.get("conversationId") or "")
            HOOK_ERR["cwd"] = str(data.get("cwd") or "")
        is_agy, reason = evaluate_payload(data)
        if reason:
            if is_agy:
                print(json.dumps({"decision": "deny", "reason": reason}))
            else:
                print(json.dumps({
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": reason,
                    }
                }))
    except Exception as e:
        hook_err(1, "parse hook input", e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
