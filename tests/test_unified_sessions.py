"""One grammar for cc and agy sessions (operator 2026-12-08, docs/UNIFIED-SESSIONS.md):
names that end in their agent, renames in place that touch nothing that runs, old
names that still resolve, and work moved between the agents. Nothing live is touched:
the fake tmux of test_session_accounts (Box) and the private tmux servers of test_agy
(Host)."""
import json
import os
import subprocess
import sys
import time

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "lib"))
sys.path.insert(0, os.path.join(REPO, "tests"))
import session_flow as sf  # noqa: E402
from test_agy import Host, _ls  # noqa: E402
from test_session_accounts import Box  # noqa: E402


@pytest.fixture
def box(tmp_path):
    b = Box(tmp_path)
    yield b
    b.kill_all()


@pytest.fixture
def host(tmp_path):
    h = Host(tmp_path)
    yield h
    h.stop()


def _use(env, monkeypatch, keys):
    for k in [k for k in os.environ if k.startswith(("TMUX", "CLANKER_SESSION"))]:
        monkeypatch.delenv(k)                            # never the live tmux (repo law 1)
    for k in keys:
        monkeypatch.setenv(k, env[k])


def _boot_file(home):
    return os.path.join(home, ".tmux-startup.sh")


def _write_boot(home, entries):
    import tmux_manager
    old = tmux_manager.STARTUP_SCRIPT
    tmux_manager.STARTUP_SCRIPT = _boot_file(home)
    try:
        tmux_manager.write_startup(entries)
    finally:
        tmux_manager.STARTUP_SCRIPT = old


def _fake_state(box):
    return json.load(open(os.path.join(box.tmp, "tmux", "state.json")))


# ─── names ─────────────────────────────────────────────────────────────────

def test_a_name_ends_in_its_agent(monkeypatch, tmp_path):
    assert (sf.agent_of("model4301-cc"), sf.agent_of("pentest-agy"), sf.agent_of("clanker-41")) == ("cc", "agy", None)
    assert sf.agent_of("-cc") is None and sf.strip_agent("review-2-cc") == "review-2"
    assert sf.with_agent("deep dive", "cc") == ("deep-dive-cc", None)
    assert sf.with_agent("pentest-agy", "agy") == ("pentest-agy", None)
    name, err = sf.with_agent("pentest-cc", "agy")
    assert name is None and "pentest-agy" in err
    assert sf.unique_name("model4301", "cc", {"model4301", "model4301-agy"}) == "model4301-cc"
    assert sf.unique_name("model4301", "cc", {"model4301-cc"}) == "model4301-2-cc"
    assert sf.unique_name("model4301-cc", "cc", {"model4301-cc", "model4301-2-cc"}) == "model4301-3-cc"
    # renames: a chain follows to the newest name; names_of lists every old name (lease holders)
    monkeypatch.setenv("CLANKER_DATA", str(tmp_path))
    sf.record_rename("a", "a-cc")
    sf.record_rename("a-cc", "b-cc")
    assert sf.renames() == {"a": "b-cc", "a-cc": "b-cc"}
    assert sf.names_of("b-cc") == ["b-cc", "a", "a-cc"]


# ─── a rename in place ─────────────────────────────────────────────────────

def test_rename_in_place_moves_every_store_and_touches_nothing_that_runs(box, monkeypatch):
    assert box.run("new", "a3", "bootproj", "x", "-d").returncode == 0
    subprocess.run(["tmux", "rename-session", "-t", "=x-cc", "legacy"], env=box.env, check=True)
    _write_boot(box.home, {"legacy": box.proj})
    data = box.env["CLANKER_DATA"]
    json.dump({"prev": "legacy", "cur": "other"}, open(os.path.join(data, ".open_history.json"), "w"))
    open(os.path.join(data, ".last_new_session"), "w").write("legacy")
    before = _fake_state(box)["sessions"]["legacy"]
    rec = box.records(box.a3_real)[0]
    _use(box.env, monkeypatch, ("HOME", "PATH", "FAKE_TMUX_DIR", "CLANKER_DATA", "CLANKER_REGISTRY"))
    ok, msg = sf.rename_local("legacy", "legacy-cc")
    assert ok and "nothing in it restarted" in msg, msg
    after = _fake_state(box)["sessions"]
    assert "legacy" not in after and after["legacy-cc"]["pane"] == before["pane"]          # the same pane
    assert after["legacy-cc"]["bash_pid"] == before["bash_pid"]                            # the same processes
    assert box.records(box.a3_real) == [rec]                                              # Claude never stopped
    boot = open(_boot_file(box.home)).read()
    assert f'"legacy-cc:{box.proj}"' in boot and '"legacy:' not in boot
    assert json.load(open(os.path.join(data, ".open_history.json"))) == {"prev": "legacy-cc", "cur": "other"}
    assert open(os.path.join(data, ".last_new_session")).read() == "legacy-cc"
    assert sf.renames() == {"legacy": "legacy-cc"}
    ok, msg = sf.rename_local("legacy", "y-cc")                                            # gone now
    assert not ok and "no session named 'legacy'" in msg
    assert box.run("new", "a3", "bootproj", "z", "-d").returncode == 0
    ok, msg = sf.rename_local("z-cc", "legacy-cc")                                         # never over another
    assert not ok and "exists" in msg
    # the old name still resolves for a person and a script
    r = box.run("open", "legacy", "-d")
    assert r.returncode == 0 and "'legacy' is now 'legacy-cc'" in r.stderr, r.stderr
    r = box.run("close", "legacy", "-n")
    assert r.returncode == 0 and "close 'legacy-cc'" in r.stdout, r.stdout + r.stderr


def test_lease_of_a_renamed_session_is_released_by_its_new_name(box, monkeypatch):
    assert box.run("new", "a3", "bootproj", "old", "-d").returncode == 0
    subprocess.run(["tmux", "rename-session", "-t", "=old-cc", "old"], env=box.env, check=True)
    _use(box.env, monkeypatch, ("HOME", "PATH", "FAKE_TMUX_DIR", "CLANKER_DATA", "CLANKER_REGISTRY"))
    assert sf.rename_local("old", "old-cc")[0]
    held = [l for l in box.leases() if not l.get("released")]
    assert [l["holder"] for l in held] == ["clanker:old-cc"]       # Claude's env still says its first name…
    # …so the lease the CLI took under the first name is found under the new one
    for l in held:
        l["holder"] = "clanker:old"
    json.dump(held, open(os.path.join(box.tmp, "acct", "leases.json"), "w"))
    r = box.run("close", "old-cc", "-y")
    assert r.returncode == 0, r.stderr
    assert not [l for l in box.leases() if not l.get("released")]


def test_open_gives_a_kept_shell_its_agent_name_when_claude_starts(box):
    """After a reboot a kept session is a plain shell; its name from before 2026-12-08
    becomes <name>-cc the moment Claude Code starts in it (in place)."""
    subprocess.run(["tmux", "new-session", "-d", "-s", "bootproj", "-c", box.proj], env=box.env, check=True)
    _write_boot(box.home, {"bootproj": box.proj})
    pane = _fake_state(box)["sessions"]["bootproj"]["pane"]
    r = box.run("open", "bootproj", "a3", "-d")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "renamed 'bootproj' → 'bootproj-cc'" in r.stderr
    assert box.records(box.a3_real)[0]["tmux"].startswith("bootproj-cc:")
    assert _fake_state(box)["sessions"]["bootproj-cc"]["pane"] == pane
    boot = open(_boot_file(box.home)).read()
    assert '"bootproj-cc:' in boot and '"bootproj:' not in boot
    # a shell outside the boot map (another tool's session) is never renamed
    subprocess.run(["tmux", "new-session", "-d", "-s", "theirs", "-c", box.proj], env=box.env, check=True)
    r = box.run("open", "theirs", "a3", "-d")
    assert r.returncode == 0 and "renamed" not in r.stderr, r.stderr
    assert "theirs" in _fake_state(box)["sessions"]


def test_a_script_must_say_yes_to_move_claude(box):
    assert box.run("new", "a1", "bootproj", "mv", "-d").returncode == 0
    pid = box.records(box.a1)[0]["pid"]
    r = box.run("open", "mv", "a3", "-d")
    assert r.returncode == 2 and "needs -y in a script" in r.stderr
    assert box.records(box.a1)[0]["pid"] == pid and box.records(box.a3_real) == []


# ─── agy: a rename on the host ─────────────────────────────────────────────

def test_agy_rename_in_place_with_its_project(host, monkeypatch):
    os.makedirs(os.path.join(host.home, "projects", "music-bot"))
    assert host.clanker("sync", "--host", "gemini", "--apply").returncode == 0
    p = host.clanker("new", "agy", "model4301", "-d")
    assert p.returncode == 0 and p.stdout.strip() == "model4301-agy", p.stderr
    pane = host.remote_tmux("display-message", "-p", "-t", "=model4301-agy:", "#{pane_id} #{pane_pid}").stdout
    _use(host.env, monkeypatch, ("CLANKER_REGISTRY", "CLANKER_DATA", "CLANKER_SSH", "FAKE_SSH_HOME",
                                 "FAKE_SSH_TMUX", "FAKE_AGY_STATE", "CLANKER_PROJECT_ROOTS", "TMUX_TMPDIR"))
    import agy
    ok, msg = agy.rename("model4301-agy", "music-bot-agy", project="music-bot")
    assert ok and "agy keeps running" in msg, msg
    assert host.remote_tmux("display-message", "-p", "-t", "=music-bot-agy:", "#{pane_id} #{pane_pid}").stdout == pane
    row = next(s for s in _ls(host)["sessions"] if s["name"] == "music-bot-agy")
    assert row["project"] == "music-bot"                                    # re-homed by its tag
    p = host.clanker("open", "model4301-agy", "-d", "--json")              # the old name still opens it
    assert p.returncode == 0 and json.loads(p.stdout)["session"] == "music-bot-agy", p.stderr
    p = host.clanker("open", "music-bot", "-d", "--json")                  # and its project finds it
    assert json.loads(p.stdout)["session"] == "music-bot-agy", p.stderr
    assert host.clanker("close", "music-bot", "-y").returncode == 0


# ─── crosswork: work moved between the agents ──────────────────────────────

def _git(path, *a):
    return subprocess.run(["git", "-C", path, *a], capture_output=True, text=True, check=True,
                          env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t"))


def test_move_work_from_agy_to_cc(host):
    """`clanker open cc <agy session>`: pushed work only; the agy session closes, the
    checkout here pulls, the project's cc session opens."""
    origin = os.path.join(host.tmp, "origin.git")
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", origin], check=True)
    _git(host.proj, "init", "-q", "-b", "main")
    _git(host.proj, "remote", "add", "origin", origin)
    _git(host.proj, "commit", "-q", "--allow-empty", "-m", "start")
    _git(host.proj, "push", "-q", "-u", "origin", "main")
    here = os.path.join(host.tmp, "here-model4301")
    _git(host.tmp, "clone", "-q", origin, here)
    with open(host.reg) as f:
        reg = f.read()
    with open(host.reg, "w") as f:
        f.write(reg.replace("projects:\n  localproj:", f"projects:\n  model4301:\n    archetype: tool\n    path: {here}\n"
                                                    "  localproj:", 1))
    assert host.clanker("sync", "--host", "gemini", "--apply").returncode == 0
    assert host.clanker("new", "agy", "model4301", "-d").returncode == 0
    # a script: asked for -y; unpushed work: refused, nothing closed
    p = host.clanker("open", "cc", "model4301-agy", "--shell", "-d")
    assert p.returncode == 2 and "needs a terminal or -y" in p.stderr, p.stderr
    open(os.path.join(host.proj, "work.txt"), "w").write("agy did this\n")
    p = host.clanker("open", "cc", "model4301-agy", "--shell", "-d", "-y")
    assert p.returncode == 1 and "uncommitted change" in p.stderr and "only pushed work can move" in p.stderr
    _git(host.proj, "add", "work.txt")
    _git(host.proj, "commit", "-q", "-m", "agy work")
    p = host.clanker("open", "cc", "model4301-agy", "--shell", "-d", "-y")
    assert p.returncode == 1 and "not pushed" in p.stderr, p.stderr
    assert host.remote_tmux("has-session", "-t", "=model4301-agy").returncode == 0
    _git(host.proj, "push", "-q")
    p = host.clanker("open", "cc", "model4301-agy", "--shell", "-d", "-y", "--force")
    assert p.returncode == 0, p.stdout + p.stderr
    assert "closed 'model4301-agy'" in p.stderr and "moved: model4301 is now worked on with Claude Code" in p.stderr
    assert host.remote_tmux("has-session", "-t", "=model4301-agy").returncode != 0      # the source closed
    assert open(os.path.join(here, "work.txt")).read() == "agy did this\n"              # the files came over
    assert p.stdout.strip() == "model4301-cc"                                            # its cc session


# ─── the one-time migration (scripts/migrate_session_names.py) ─────────────

def test_migration_renames_only_sessions_where_an_agent_runs(box):
    script = os.path.join(REPO, "scripts", "migrate_session_names.py")
    run = lambda *a: subprocess.run([sys.executable, script, *a], capture_output=True, text=True,
                                    env=box.env, timeout=120, cwd=box.proj)
    assert box.run("new", "a3", "bootproj", "w", "-d").returncode == 0
    subprocess.run(["tmux", "rename-session", "-t", "=w-cc", "bootproj"], env=box.env, check=True)
    assert box.run("new", "a1", "bootproj", "done", "-d").returncode == 0            # already named: kept
    subprocess.run(["tmux", "new-session", "-d", "-s", "colonizers-run", "-c", box.proj], env=box.env, check=True)
    _write_boot(box.home, {"bootproj": box.proj, "colonizers-run": box.proj})
    state = lambda: sorted(_fake_state(box)["sessions"])
    before = state()
    r = run()                                                       # a dry run changes nothing
    assert r.returncode == 0 and "bootproj-cc" in r.stdout and "dry run: nothing changed" in r.stdout, r.stderr
    assert "colonizers-run" not in r.stdout.split("not renamed")[0] and state() == before
    r = run("--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "OK    renamed 'bootproj' → 'bootproj-cc'" in r.stdout and "verified: the same 1 pane(s)" in r.stdout
    assert state() == sorted(["bootproj-cc", "colonizers-run", "done-cc"])       # a plain shell keeps its name
    assert len(box.records(box.a3_real)) == 1                       # Claude never stopped
    rows = {x["name"]: x for x in json.loads(box.run("ls", "--json").stdout)["sessions"]}
    assert rows["bootproj-cc"]["agent"] == "cc" and rows["bootproj-cc"]["slots"] == ["a3"]   # found by its pane
    r = run("--apply")                                              # again: nothing left to do
    assert r.returncode == 0 and "(nothing to rename)" in r.stdout


# ─── on a terminal (a pty): the questions ──────────────────────────────────

def _on_a_terminal(argv, env, answers, timeout=60, cwd=None):
    """Run `clanker <argv>` with a pty as stdin and stdout; type each answer when the
    output so far holds its prompt. Returns (rc, everything printed)."""
    import pty
    import select
    pid, fd = pty.fork()
    if pid == 0:
        if cwd:
            os.chdir(cwd)
        os.execve(sys.executable, [sys.executable, os.path.join(REPO, "bin", "clanker"), *argv], env)
    out, todo, deadline = b"", list(answers), time.time() + timeout
    while time.time() < deadline:
        r, _w, _x = select.select([fd], [], [], 0.2)
        if r:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
        if todo and todo[0][0].encode() in out:
            os.write(fd, (todo.pop(0)[1] + "\n").encode())
    _p, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status), out.decode(errors="replace")


def test_new_with_a_word_that_names_no_project_asks_and_creates_it_on_the_host(host):
    """D4 (operator 2026-12-08): `clanker new agy pentest` — the case that put the
    operator's pentest work into model4301. On a terminal: a new project on the host."""
    assert host.clanker("sync", "--host", "gemini", "--apply").returncode == 0
    env = dict(host.env, TERM="dumb")
    rc, out = _on_a_terminal(["new", "agy", "pentest", "-d"], env, [("[y/N]", "y")])
    assert rc == 0, out
    assert "create a new project 'pentest' on gemini, with a session 'pentest-agy'?" in out
    assert "created project 'pentest' on gemini" in out
    assert os.path.isdir(os.path.join(host.home, "projects", "pentest", ".git"))
    row = next(s for s in _ls(host)["sessions"] if s["name"] == "pentest-agy")
    assert row["project"] == "pentest"                         # its own project, not model4301
    assert host.clanker("close", "pentest", "-y").returncode == 0
    # inside a project here, the same word also offers a session in it: the choice is the person's
    os.makedirs(os.path.join(host.home, "projects", "localproj"))      # localproj on the host too
    rc, out = _on_a_terminal(["new", "agy", "review", "-d"], env, [("start what?", "1")],
                             cwd=os.path.join(host.tmp, "local"))
    assert rc == 0 and "a session 'review-agy' in localproj (the project you are in)" in out, out
    row = next(s for s in _ls(host)["sessions"] if s["name"] == "review-agy")
    assert row["project"] == "localproj"
    assert host.clanker("close", "review-agy", "-y").returncode == 0


def test_a_move_of_claude_is_asked_on_a_terminal(box):
    assert box.run("new", "a1", "bootproj", "ask", "-d").returncode == 0
    pid = box.records(box.a1)[0]["pid"]
    rc, out = _on_a_terminal(["open", "ask", "a3", "-d"], dict(box.env, TERM="dumb"), [("move it to a3?", "n")])
    assert rc == 0 and "not moved: 'ask-cc' stays on a1" in out, out
    assert box.records(box.a1)[0]["pid"] == pid and box.records(box.a3_real) == []
