"""Wall and CPU time of the short programs: the hooks and the CLI, against a floor.

    python3 scripts/perf/cmds.py hooks [TREE ...]     each hook that a session runs, per call
    python3 scripts/perf/cmds.py cli [TREE ...]       clanker --version, ls, ...

The trees (default: this checkout) run in turn, round by round, so the load of the box is
the same for all of them. Printed: the median of RUNS (15) runs in ms, CPU (user + system
of the program and all it starts) and wall. The floors are programs that do nothing.
"""
import json
import os
import resource
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
RUNS = int(os.environ.get("RUNS", "15"))


def once(argv, stdin, env, cwd):
    a = resource.getrusage(resource.RUSAGE_CHILDREN)
    t = time.perf_counter()
    p = subprocess.run(argv, input=stdin, env=env, cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    wall = time.perf_counter() - t
    b = resource.getrusage(resource.RUSAGE_CHILDREN)
    return (b.ru_utime + b.ru_stime - a.ru_utime - a.ru_stime) * 1000, wall * 1000, p.returncode


def table(cases, env, cwd):
    """cases: {row: {column: (argv, stdin)}}; runs them in turn and prints the medians."""
    got = {}
    for _ in range(RUNS):
        for row, cols in cases.items():
            for col, (argv, stdin) in cols.items():
                got.setdefault((row, col), []).append(once(argv, stdin, env, cwd))
    print(f"median of {RUNS}, ms: CPU / wall (exit code); load {os.getloadavg()[0]:.0f}")
    for row, cols in cases.items():
        cells = []
        for col in cols:
            r = got[row, col]
            cells.append(f"{col}: {statistics.median(x[0] for x in r):6.1f} /{statistics.median(x[1] for x in r):6.1f} ({r[-1][2]})")
        print(f"{row:34}  " + "   ".join(cells))


FLOORS = {
    "floor: sh -c :": ["sh", "-c", ":"],
    "floor: bash that reads stdin": ["bash", "-c", "IFS= read -r -d '' x; :"],
    "floor: python3 -I -S that does nothing": ["python3", "-I", "-S", "-c", "pass"],
    "floor: python3 -I -S, json from stdin": ["python3", "-I", "-S", "-c", "import json,sys;json.load(sys.stdin)"],
}


def hooks(trees):
    tmp = tempfile.mkdtemp(prefix="perf-hooks-")
    tr = os.path.join(tmp, "t.jsonl")
    with open(tr, "w") as f:
        for i in range(400):
            f.write(json.dumps({"type": "assistant", "uuid": str(i), "message": {
                "id": f"m{i}", "role": "assistant", "model": "claude-x", "content": [{"type": "text", "text": "x" * 400}],
                "usage": {"input_tokens": 5, "cache_read_input_tokens": 20000, "cache_creation_input_tokens": 100,
                          "output_tokens": 50}}}) + "\n")
    base = {"session_id": "0a1b2c3d-0000-4000-8000-000000000000", "transcript_path": tr, "cwd": tmp}
    # the form that Claude Code sends (recorded 2026-12-24): one line, no space after , and :
    pay = lambda **k: json.dumps({**base, **k}, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    side = os.path.join(tmp, "t", "subagents")               # a subagent has its own transcript there
    os.makedirs(side)
    agent = "perf" + os.path.basename(tmp)[-8:]
    shutil.copy(tr, os.path.join(side, f"agent-{agent}.jsonl"))
    bash = lambda c, **k: pay(tool_name="Bash", tool_input={"command": c, "description": "x"}, **k)
    say = "git status --short && ls -la lib | head -20"
    out = {"tool_response": {"stdout": "line of output\n" * 200, "stderr": "", "interrupted": False}}
    H = "hooks/harness/"
    rows = {
        "Pre  Bash: plain command": (["bash", H + "pretooluse-bash-dispatch.sh"], bash(say, hook_event_name="PreToolUse")),
        "Pre  Bash: runs python3": (["bash", H + "pretooluse-bash-dispatch.sh"], bash("python3 -u x.py > log 2>&1", hook_event_name="PreToolUse")),
        "Pre  Bash: names tmux": (["bash", H + "pretooluse-bash-dispatch.sh"], bash("tmux list-panes -a", hook_event_name="PreToolUse")),
        "Pre  Bash: git commit": (["bash", H + "pretooluse-bash-dispatch.sh"], bash("git commit -m 'x y'", hook_event_name="PreToolUse")),
        "Post any: context gauge": (["bash", H + "context-gauge.sh"], bash(say, hook_event_name="PostToolUse", **out)),
        "Post any: gauge, in a subagent": (["bash", H + "context-gauge.sh"], bash(say, hook_event_name="PostToolUse", agent_id=agent, **out)),
        "Post git: review reminder": (["bash", H + "post-build-review-reminder.sh"], bash(say, hook_event_name="PostToolUse", **out)),
        "Post Edit: governance gates": (["bash", H + "governance-gates-autorun.sh"], pay(tool_name="Edit", hook_event_name="PostToolUse", tool_input={"file_path": tmp + "/a.py"}, tool_response={"filePath": tmp + "/a.py"})),
        "Pre  Agent: tier gate": (["python3", "hooks/subagent-tier-gate.py"], pay(tool_name="Agent", hook_event_name="PreToolUse", tool_input={"model": "opus", "prompt": "x"})),
        "Pre  Agent: delivery gate": (["python3", H + "subagent-delivery-gate.py"], pay(tool_name="Agent", hook_event_name="PreToolUse", tool_input={"model": "opus", "prompt": "find x. SendMessage to main and the final message AGENT-DONE"})),
        "Pre  SendMessage: message gate": (["python3", H + "agent-message-gate.py"], pay(tool_name="SendMessage", hook_event_name="PreToolUse", tool_input={"to": "main", "message": "x"})),
        "Pre  Task*: payload gate": (["python3", H + "task-payload-gate.py"], pay(tool_name="TaskUpdate", hook_event_name="PreToolUse", tool_input={"taskId": "1", "status": "completed"})),
        "Pre  Monitor: watch gate": (["python3", H + "watch-gate.py"], pay(tool_name="Monitor", hook_event_name="PreToolUse", tool_input={"command": "x", "description": "y"})),
        "Stop: iron law": (["bash", H + "iron-law-check.sh"], pay(hook_event_name="Stop", stop_hook_active=False, last_assistant_message="Here is the list you asked for.")),
        "Stop: idle agents": (["python3", H + "idle-agent-gate.py"], pay(hook_event_name="Stop", stop_hook_active=False)),
        "TeammateIdle: record": (["python3", H + "teammate-idle-record.py"], pay(hook_event_name="TeammateIdle", teammate_name="x", team_name="t")),
        "SessionStart": (["bash", "hooks/session-start.sh"], pay(hook_event_name="SessionStart", source="startup")),
    }
    env = dict(os.environ, CLANKER_DATA=os.path.join(tmp, "data"), CLANKER_HARNESS_ENV="/dev/null")
    for k in ("CLAUDE_CODE_ENTRYPOINT", "CLAUDECODE"):
        env.pop(k, None)
    os.makedirs(env["CLANKER_DATA"])
    if len(sys.argv) > 2 and sys.argv[2].startswith("only="):
        rows = {k: v for k, v in rows.items() if sys.argv[2][5:].lower() in k.lower()}
    cases = {k: {"-": (v, b"{}")} for k, v in FLOORS.items()}
    for name, (argv, stdin) in rows.items():
        cases[name] = {os.path.basename(t): ([argv[0], os.path.join(t, argv[1])], stdin) for t in trees}
    table(cases, env, tmp)


def cli(trees):
    # its own data: `clanker ls` refreshes caches there, and a measurement writes to no live store
    env = dict(os.environ, CLANKER_DATA=tempfile.mkdtemp(prefix="pb-", dir=os.environ.get("PERF_TMP")))
    rows = {"clanker --version": ["--version"], "clanker ls": ["ls"], "clanker --help": ["--help"],
            "clanker project ls": ["project", "ls"], "clanker status": ["status"], "clanker accounts": ["accounts"]}
    cases = {k: {"-": (v, b"{}")} for k, v in list(FLOORS.items())[2:3]}
    cases["floor: python3 (site) nothing"] = {"-": (["python3", "-c", "pass"], b"")}
    cases["floor: python3 -I + argparse + json"] = {"-": (["python3", "-I", "-c", "import argparse,json"], b"")}
    cases["floor: tmux list-panes -a"] = {"-": (["tmux", "list-panes", "-a"], b"")}
    for name, args in rows.items():
        cases[name] = {os.path.basename(t): ([os.path.join(t, "bin", "clanker"), *args], b"") for t in trees}
    table(cases, env, os.path.expanduser("~"))


if __name__ == "__main__":
    what = sys.argv[1] if len(sys.argv) > 1 else "hooks"
    trees = [os.path.abspath(t) for t in sys.argv[2:] if not t.startswith("only=")] or [HERE]
    {"hooks": hooks, "cli": cli}[what](trees)
