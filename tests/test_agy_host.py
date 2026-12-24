"""lib/agyhost.py: session rows, health, doctor and notices of an agy host, against the fake host of tests/test_agy.py."""
import json
import os
import sqlite3
import subprocess
import sys

import pytest
from test_agy import REPO, Host

A, B = "aaaaaaaa-0000-0000-0000-000000000001", "bbbbbbbb-0000-0000-0000-000000000002"


@pytest.fixture
def host(tmp_path):
    h = Host(tmp_path)
    yield h
    h.stop()


def _py(host, code):
    """Run code against the fake host, in a process with its environment; the last line of stdout is JSON."""
    p = subprocess.run([sys.executable, "-c", f"import sys, json; sys.path.insert(0, {os.path.join(REPO, 'lib')!r}); import agyhost\n" + code],
                       capture_output=True, text=True, env=host.env, timeout=60, stdin=subprocess.DEVNULL)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout.splitlines()[-1])


def _transcript(host, cid, records):
    d = os.path.join(host.home, ".gemini/antigravity-cli/brain", cid, ".system_generated/logs")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "transcript_full.jsonl"), "a") as f:
        for i, r in enumerate(records):
            f.write(json.dumps({"step_index": i, "status": "DONE", "created_at": f"2026-12-20T10:0{i}:00Z", **r}) + "\n")


def _fill(host):
    call = lambda n, a: {"name": n, "args": a}
    _transcript(host, A, [
        {"type": "USER_INPUT", "content": "<USER_REQUEST>\nno, do it so\n</USER_REQUEST>"},
        {"type": "PLANNER_RESPONSE", "model": "gemini-4-carbon-high", "input_tokens": 1_000_000, "cache_read_tokens": 0, "output_tokens": 100,
         "tool_calls": [call("run_command", {"CommandLine": "git commit -m x"}), call("read_file", {"Path": "/w/a.py"})]},
        {"type": "GENERIC", "exit_code": 1, "content": "no"}, {"type": "GENERIC", "content": "text"},
        {"type": "CHECKPOINT", "input_tokens": 0, "cache_read_tokens": 1_000_000, "output_tokens": 50, "content": "# Resuming"},
        {"type": "PLANNER_RESPONSE", "model": "claude-sonnet-5-5-low", "input_tokens": 5, "cache_read_tokens": 7, "output_tokens": 3, "content": "It is done."}])
    _transcript(host, B, [{"type": "PLANNER_RESPONSE", "model": "gemini-9-new", "input_tokens": 10, "cache_read_tokens": 0, "output_tokens": 1}])
    db = sqlite3.connect(os.path.join(host.home, ".gemini/antigravity-cli/conversation_summaries.db"))
    db.execute("CREATE TABLE conversation_summaries (conversation_id, workspace_uris, parent_conversation_id)")
    db.executemany("INSERT INTO conversation_summaries VALUES (?,?,?)",
                   [(A, json.dumps(["file://" + host.proj]), ""), (B, json.dumps(["file://" + host.proj]), A)])
    db.commit()


COLLECT = "import time; print(json.dumps(agyhost.collect(now=time.time() + {})))"


def test_a_quiet_conversation_becomes_one_session_row_with_its_subagents(host):
    _fill(host)
    assert _py(host, COLLECT.format(0)) == 1                    # no row yet: the first one is written at once
    row, = _py(host, "from analyze import load_sessions; print(json.dumps(load_sessions(9999)))")
    assert (row["session_id"], row["agent"], row["project"], row["outcome"]) == (A, "agy", "model4301", "commit")
    assert row["tokens"] == {"input": 1_000_005, "output": 153, "cache_read": 1_000_007, "cache_create": 0} and row["api_calls"] == 3
    assert row["estimated_cost_usd"] == 4.2                     # 1M in at $4, 1M cache read at $0.20
    assert row["subagent_tokens"]["input"] == 10 and row["unpriced_calls"] == 1
    assert (row["errors"], row["error_tools"], row["user_corrections"]) == (1, {"run_command": 1}, 1)
    assert row["files_touched"] == ["/w/a.py"] and row["duration_s"] == 300 and row["last_assistant_line"] == "It is done."
    assert row["first_call_ctx"] == 1_000_000 and row["kind"] == "interactive"
    assert _py(host, COLLECT.format(9999)) == 0                 # nothing new
    _transcript(host, B, [{"type": "PLANNER_RESPONSE", "model": "gemini-9-new", "input_tokens": 1, "output_tokens": 1}])
    assert _py(host, COLLECT.format(30)) == 0                   # work goes on, and the last row is fresh
    assert _py(host, COLLECT.format(700)) == 1
    assert len(_py(host, "from analyze import load_sessions; print(json.dumps(load_sessions(9999)))")) == 1
    p = host.clanker("sessions", "--last", "9999")
    assert p.returncode == 0 and "model4301" in p.stdout and p.stdout.rstrip().endswith("agy")


def test_a_skill_that_agy_read_is_counted_once(host):
    read = lambda p: {"type": "PLANNER_RESPONSE", "model": "gemini-4-carbon-high", "input_tokens": 1, "output_tokens": 1,
                      "tool_calls": [{"name": "read_file", "args": {"Path": p}}]}
    done, failed = {"type": "GENERIC", "content": "text"}, {"type": "GENERIC", "status": "ERROR", "content": "no such file"}
    _fill(host)
    _transcript(host, A, [read("/s/deploy/SKILL.md"), done, read("/s/gone/SKILL.md"), failed, read("/s/deploy/notes.md"), done])
    _transcript(host, B, [read("/s/review/SKILL.md"), done])
    rows = "import glob, os; print(json.dumps([json.loads(x) for f in glob.glob(os.environ['CLANKER_DATA'] + '/raw/skills/*') for x in open(f)]))"
    _py(host, COLLECT.format(0))
    want = [{"timestamp": "2026-12-20T10:01:00Z", "project": "model4301", "skill": s, "agent": "agy"} for s in ("deploy", "review")]
    assert sorted(_py(host, rows), key=lambda r: r["skill"]) == want
    _transcript(host, A, [read("/s/deploy/SKILL.md"), done])
    _py(host, COLLECT.format(30))
    _py(host, COLLECT.format(9999))
    assert [r["skill"] for r in _py(host, rows)].count("deploy") == 2 and len(_py(host, rows)) == 3      # only the new read
    p = host.clanker("skills", "--last", "9999")
    assert p.returncode == 0 and "deploy" in p.stdout and "review" in p.stdout and "model4301" in p.stdout


def test_collect_says_when_a_host_does_not_answer(host):
    host.env["FAKE_SSH_DOWN"] = "1"
    assert _py(host, "import remote\ntry:\n    agyhost.collect(); print(0)\nexcept remote.RemoteError:\n    print(1)") == 1


HEALTH = "got = []; r = agyhost.health(lambda *a: got.append(a[0]), lambda i: None); print(json.dumps([got, r]))"


def test_health_raises_the_alerts_of_the_host(host):
    ids, r = _py(host, HEALTH)
    assert "tmux-down-gemini" in ids and r["gemini"]["status"] == "warning"
    assert host.remote_tmux("new-session", "-d", "-s", "x").returncode == 0
    assert "tmux-down-gemini" not in _py(host, HEALTH)[0]
    git = lambda d, *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=d, check=True, capture_output=True)
    git(host.proj, "init", "-q", "-b", "main")
    git(host.proj, "commit", "--allow-empty", "-qm", "0")
    git(host.home, "clone", "-q", "--bare", host.proj, "up.git")
    git(host.proj, "remote", "add", "origin", os.path.join(host.home, "up.git"))
    git(host.proj, "fetch", "-q", "origin")
    git(host.proj, "branch", "-u", "origin/main")
    for i in range(21):
        git(host.proj, "commit", "--allow-empty", "-qm", str(i))
    ids, r = _py(host, HEALTH)
    assert "unpushed-commits-gemini" in ids and "{'model4301': 21}" in r["gemini"]["details"]
    host.env["FAKE_SSH_DOWN"] = "1"
    assert _py(host, HEALTH)[0] == ["agy-host-down-gemini"]


def test_doctor_names_drift_and_hook_errors(host):
    doctor = "print(json.dumps(agyhost.doctor()))"
    assert any(not ok and "sync parity" in line and "hooks: missing" in line for ok, line in _py(host, doctor))
    assert host.clanker("sync", "--host", "gemini", "--apply").returncode == 0
    assert all(ok for ok, _line in _py(host, doctor)), _py(host, doctor)
    log = "import time, os; d = os.path.expanduser('~/.cache/clanker-agy/data/raw/health'); os.makedirs(d); " \
          "open(d + time.strftime('/hook-errors-%Y-%m-%d.jsonl', time.gmtime()), 'w').write('{\"hook\": \"x.py\"}\\n')"
    subprocess.run([sys.executable, "-c", log], env={**host.env, "HOME": host.home}, check=True)
    assert [False, "agy hook errors on gemini, today and yesterday: x.py 1"] in _py(host, doctor)


def test_notices_go_to_the_host_when_their_version_changes(host):
    n = os.path.join(host.data, "notices", "live")
    os.makedirs(n)
    for name, extra in (("a", {}), ("b", {"config_dir": "/x"})):
        with open(os.path.join(n, name + ".json"), "w") as f:
            json.dump({"to": ["all"], "text": name, **extra}, f)
    with open(os.path.join(host.data, "notices", "version"), "w") as f:
        f.write("v1\n")
    push = "import agy; h = agy.hosts()['gemini']; print(json.dumps(agyhost.push_notices(h, {})))"
    assert _py(host, push.format("None")) == "v1\n"
    there = os.path.join(host.home, ".cache/clanker-agy/data/notices")
    assert os.listdir(there + "/live") == ["a.json"] and open(there + "/version").read() == "v1\n"
    calls = len(host.calls())
    assert _py(host, push.format("'v1\\n'")) == "v1\n" and len(host.calls()) == calls      # no news, no ssh call
