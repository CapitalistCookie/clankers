"""The temp folder of a session (hooks/session-temp.py), where the start hook and the launch line of agy set it, and what
iron-law-check.sh says when a session leaves too much there."""
import importlib.util
import json
import os
import subprocess
import sys
import time
import types
import uuid

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOKS = os.path.join(REPO, "hooks")
sys.path.insert(0, os.path.join(REPO, "lib"))
import agy  # noqa: E402

spec = importlib.util.spec_from_file_location("session_temp", os.path.join(HOOKS, "session-temp.py"))
st = importlib.util.module_from_spec(spec)
spec.loader.exec_module(st)
HOUR = 3600


CLOCK = types.SimpleNamespace(ahead=0)      # hours


@pytest.fixture
def root(tmp_path, monkeypatch):
    # a file's ctime cannot be set: the clock of the sweep goes ahead instead
    CLOCK.ahead = 0
    monkeypatch.setattr(st, "time", types.SimpleNamespace(time=lambda: time.time() + CLOCK.ahead * HOUR,
                                                          clock_gettime=time.clock_gettime, CLOCK_BOOTTIME=time.CLOCK_BOOTTIME))
    (tmp_path / "root").mkdir()
    return tmp_path / "root"


def make(root, *names):
    for n in names:
        p = root / n
        if n.endswith("/"):
            p.mkdir(parents=True, exist_ok=True)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x")


def names(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def test_a_sweep_takes_what_is_old_and_only_from_the_session_folders(root):
    make(root, "ses-0123abcd/tmpold/a/b", "ses-0123abcd/f", "notes.txt", "ses-short/f", "other/ses-0123abcd/f",
         "cc-ctxgauge-fast-x", ".ironlaw-s-push")
    CLOCK.ahead = 23
    assert st.sweep(str(root)) == []
    CLOCK.ahead = 25
    os.utime(root / "ses-0123abcd" / "f", (time.time() + 25 * HOUR, time.time()))          # somebody read it now
    assert st.sweep(str(root), dry=True) == [str(root / "ses-0123abcd" / "tmpold")] and (root / "ses-0123abcd" / "tmpold").exists()
    st.sweep(str(root))
    assert "ses-0123abcd/f" in names(root) and "ses-0123abcd/tmpold" not in names(root)
    CLOCK.ahead = 73
    st.sweep(str(root))
    assert names(root) == ["notes.txt", "other", "other/ses-0123abcd", "other/ses-0123abcd/f", "ses-0123abcd", "ses-short", "ses-short/f"]
    CLOCK.ahead = 241
    st.sweep(str(root))
    assert not (root / "ses-0123abcd").exists() and (root / "notes.txt").exists()


def test_a_folder_without_the_right_to_write_goes_too_and_a_link_is_not_followed(root):
    make(root, "ses-0123abcd/mod/pkg/f", "keep/f")
    os.symlink(root / "keep", root / "ses-0123abcd" / "link")
    os.chmod(root / "ses-0123abcd/mod/pkg", 0o500)
    CLOCK.ahead = 25
    assert len(st.sweep(str(root))) == 2
    assert names(root) == ["keep", "keep/f", "ses-0123abcd"]


def test_what_a_process_uses_stays_and_a_long_job_keeps_its_files(root, monkeypatch):
    make(root, "ses-0123abcd/work/", "ses-0123abcd/result", "ses-0123abcd/free")
    d = root / "ses-0123abcd"
    p = subprocess.Popen(["sleep", "60"], cwd=d / "work", env=dict(os.environ, TMPDIR=str(d)))
    try:
        used, jobs = st.live(str(root))
        assert str(d / "work") in used and abs(jobs[str(d)] - (time.time() + CLOCK.ahead * HOUR)) < 60
        CLOCK.ahead = 25
        monkeypatch.setattr(st, "live", lambda _r: (used, {str(d): time.time()}))              # it started 25 h ago
        assert st.sweep(str(root)) == []
        monkeypatch.setattr(st, "live", lambda _r: (used, {str(d): time.time() + 20 * HOUR}))  # 5 h ago: the files are older
        assert sorted(st.sweep(str(root))) == [str(d / "free"), str(d / "result")]
    finally:
        p.kill()
        p.wait()


def test_the_command_runs_one_time_in_an_hour_and_logs(tmp_path):
    make(tmp_path, "r/ses-0123abcd/")
    env = dict(os.environ, CLANKER_TMP_ROOT=str(tmp_path / "r"), CLANKER_DATA=str(tmp_path / "data"))
    run = lambda *a: subprocess.run([sys.executable, "-I", "-S", os.path.join(HOOKS, "session-temp.py"), *a], env=env, capture_output=True, text=True)
    assert run().returncode == 2 and run("sweep").returncode == 0
    old = time.time() - 11 * 24 * HOUR
    os.utime(tmp_path / "r/ses-0123abcd", (old, old))
    assert run("sweep").returncode == 0 and (tmp_path / "r/ses-0123abcd").exists()             # the hour is not over
    os.utime(next((tmp_path / "r").glob(".ses-sweep-*")), (old, old))
    assert run("sweep").returncode == 0 and not (tmp_path / "r/ses-0123abcd").exists()
    assert "removed 1 " in (tmp_path / "data/raw/health/session-temp.log").read_text()


def start(tmp_path, sid, **more):
    env = {k: v for k, v in os.environ.items() if k not in ("TMPDIR", "CLAUDE_PROJECT_DIR")}
    env.update(CLAUDE_ENV_FILE=str(tmp_path / "env"), CLANKER_TMP_ROOT=str(tmp_path), HOME=str(tmp_path), **more)
    r = subprocess.run(["bash", os.path.join(HOOKS, "session-start.sh")], input=json.dumps(
        {"session_id": sid, "cwd": str(tmp_path), "source": "startup"}), capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode == 0, r.stderr
    return (tmp_path / "env").read_text() if (tmp_path / "env").exists() else ""


def test_each_command_of_a_session_has_its_folder(tmp_path):
    sid = str(uuid.uuid4())
    text = start(tmp_path, sid)
    assert start(tmp_path, sid) == text                                                        # a resume adds nothing
    d = tmp_path / ("ses-" + sid[:8])
    go = lambda: subprocess.run(["bash", "-uc", text + "mktemp -d; stat -c %a $TMPDIR"], capture_output=True, text=True, env={"PATH": os.environ["PATH"]})
    for _ in range(2):
        r = go()
        assert r.stdout.startswith(str(d) + "/tmp.") and r.stdout.endswith("\n700\n") and not r.stderr
        subprocess.run(["rm", "-r", str(d)], check=True)                                       # gone: the next command makes it
    (tmp_path / "env").unlink()
    assert "TMPDIR" not in start(tmp_path, sid, TMPDIR="/somewhere")                           # a nested run has the folder of its parent


def test_agy_gets_a_folder_from_its_launch_line(tmp_path):
    line = agy.launch_line({"command": "~/a", "launch": {"args": [], "settings": {}}})
    assert line == 'TMPDIR="${TMPDIR:-$(mktemp -d /tmp/ses-XXXXXXXX)}" $HOME/a'
    (tmp_path / "a").write_text("#!/bin/sh\necho $TMPDIR\n")
    (tmp_path / "a").chmod(0o755)
    go = lambda **e: subprocess.run(["sh", "-c", line], env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), **e}, capture_output=True, text=True).stdout.strip()
    assert go(TMPDIR="/x") == "/x"
    d = go()
    assert st.FOLDER.fullmatch(os.path.basename(d)) and os.stat(d).st_mode & 0o777 == 0o700
    os.rmdir(d)
    assert "TMPDIR" not in agy.launch_line({"works_on": "h", "launch": {"args": []}})


def test_a_session_that_leaves_much_is_told_one_time_in_a_day(tmp_path):
    sid = str(uuid.uuid4())
    d = tmp_path / ("ses-" + sid[:8])
    make(d, *[f"tiles-quota-{uuid.uuid4().hex[:8]}/" for _ in range(80)], *[f"f{i}.log" for i in range(20)])

    def stop(**more):
        r = subprocess.run(["bash", os.path.join(HOOKS, "harness", "iron-law-check.sh")], text=True, capture_output=True, input=json.dumps(
            {"session_id": sid, "last_assistant_message": "Here is the list."}), env=dict(os.environ, CLANKER_TMP_ROOT=str(tmp_path),
                                                                                         CLANKER_HOOK_LOG=str(tmp_path / "log"), **more))
        return r.returncode, r.stderr
    try:
        assert stop() == (0, "")                         # 100: not yet
        make(d, "one-more")
        rc, text = stop()
        assert rc == 2 and f"left 101 entries in {d}. Most: tiles-quota-* (80), f*.log (20)" in text
        assert stop() == (0, "")
        assert stop(TMPDIR=str(tmp_path / "ses-other000")) == (0, "")
        assert [json.loads(x)["left"] for x in open(tmp_path / "log")] == [100, 101, 101, 0]
    finally:
        for f in os.listdir("/tmp"):
            if f.startswith(f".ironlaw-{sid}"):
                os.unlink("/tmp/" + f)


def test_the_brief_counts_the_worktrees_of_merged_branches(tmp_path):
    repo, old = tmp_path / "repo", "2026-01-01T00:00:00Z"
    env = dict(os.environ, GIT_AUTHOR_DATE=old, GIT_COMMITTER_DATE=old)
    git = lambda *a, **k: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=k.get("cwd", repo), env=env, check=True, capture_output=True)
    repo.mkdir()
    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "one")

    def brief():
        e = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_PROJECT_DIR", "CLAUDE_ENV_FILE", "CLAUDE_CODE_ENTRYPOINT")}
        r = subprocess.run(["bash", os.path.join(HOOKS, "session-start.sh")], capture_output=True, text=True, env=dict(e, HOME=str(tmp_path)), timeout=60,
                           input=json.dumps({"session_id": str(uuid.uuid4()), "cwd": str(repo), "source": "startup"}))
        return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
    for i in range(3):
        assert "merged branches" not in brief()
        git("worktree", "add", "-q", "-b", f"b{i}", str(tmp_path / f"w{i}"))
    assert " · 3 worktrees of merged branches: remove yours" in brief()
    git("commit", "-q", "--allow-empty", "-m", "not merged", cwd=tmp_path / "w0")
    assert "merged branches" not in brief()
