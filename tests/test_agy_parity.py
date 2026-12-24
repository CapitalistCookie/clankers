"""What a cc session does and an agy session must do too: the card's preview, "compacting", the
shell that agy leaves, the boot map, the draft check of close, sessions outside tmux, plan steps
(docs/PARITY.md). The screens are from the real agy 1.6.4 (2026-12-24)."""
import fcntl
import json
import os
import signal
import subprocess
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agy  # noqa: E402
import reader  # noqa: E402
import remote  # noqa: E402
from test_agy import CLANKER, Host  # noqa: E402

RULE = "\u2500" * 60
FRAME = f"{RULE}\n>\n{RULE}\n[CTX 4%] \u00b7 [5H 0%]\n[IN 19.0k] \u00b7 working\nuser@host \u00b7 /p"
BOX = "\x1b[90m" + RULE + "\x1b[39m\n\x1b[94m>\x1b[39m %s\n\x1b[90m" + RULE + "\x1b[39m\n[CTX 4%%]"


@pytest.fixture
def host(tmp_path):
    h = Host(tmp_path)
    yield h
    h.stop()


@pytest.mark.parametrize("above, want", [
    ("> /compact\n\u28fb Compacting conversation\u2026 (3s \u00b7 esc to cancel)", ["Compacting conversation\u2026", True]),
    ("\u25cb Running (sleep 6)\n\u28fb 1/3 steps \u00b7 Running command... 1s\n  \u23bf  \u2713 Read\n     \u25cb Check",
     ["1/3 steps \u00b7 Running command... 1s", False]),
    ("> hi\n\u25b8 Thought for 4s, 214 tokens\n  A tide is a wave.\n\u2514 Tip: press shift+tab", ["A tide is a wave.", False]),
])
def test_the_preview_is_what_the_screen_says(above, want):
    assert agy.screen_line(above + "\n" + FRAME) == want


def test_the_preview_of_a_shell_is_its_last_line():
    assert agy.screen_line("$ ls\nfile\nuser@host:~$ \n\n") == ["user@host:~$", False]
    assert agy.screen_line("\n") == ["", False]


def _row(**kw):
    return dict({"name": "x-agy", "host": "h", "user": None, "pane_id": "%1", "agy": 1, "state": "done", "since_s": 1,
                 "dir": "/p", "project": "p", "commands": ["agy"], "attached": False, "session_ids": []}, **kw)


@pytest.mark.parametrize("typed, want", [
    ("", ""), ("buy milk", "buy milk"),
    ("\x1b[90mAuto mode: edits & safe commands auto-approved (shift+tab to cycle)\x1b[39m", "")])
def test_a_draft_is_what_a_person_typed_not_agys_hint(monkeypatch, typed, want):
    class P:
        stdout = "100\n" + BOX % typed
    monkeypatch.setattr(remote, "run", lambda *a, **k: P)
    assert agy.draft({}, _row()) == want


def test_close_refuses_a_draft_and_a_running_close(monkeypatch, tmp_path):
    monkeypatch.setenv("CLANKER_DATA", str(tmp_path))
    monkeypatch.setattr(agy, "inspect", lambda *a, **k: _row())
    monkeypatch.setattr(remote, "hosts", lambda: {"h": {"name": "h"}})
    monkeypatch.setattr(agy, "draft", lambda h, r: "buy milk")
    rc, msg = agy.close("x-agy", yes=True)
    assert rc == 1 and "unsent text in its prompt box: buy milk" in msg and "--force" in msg
    with open(tmp_path / "locks" / "switch-x-agy.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        rc, msg = agy.close("x-agy", yes=True, force=True)
    assert rc == 1 and "is running" in msg


def test_a_lost_session_comes_back_as_a_shell_and_close_forgets_it(host):
    assert host.clanker("new", "agy", "model4301", "-d").returncode == 0
    m = json.load(open(os.path.join(host.data, "agy-boot.json")))
    assert m == {"model4301-agy": {"host": "gemini", "dir": host.proj, "project": "model4301"}}
    host.remote_tmux("new-session", "-d", "-s", "other")          # the server stays
    host.remote_tmux("kill-session", "-t", "=model4301-agy")
    p = host.clanker("resurrect")
    assert p.returncode == 0 and "brought back 1 as shells" in p.stdout, p.stdout + p.stderr
    got = host.remote_tmux("list-panes", "-t", "=model4301-agy:", "-F", "#{pane_current_command} #{pane_current_path}").stdout
    assert got.split() == ["bash", host.proj]
    assert "started agy in 'model4301-agy'" in host.clanker("open", "model4301-agy", "-d").stderr
    assert host.clanker("close", "model4301-agy", "-y", "--force").returncode == 0
    assert json.load(open(os.path.join(host.data, "agy-boot.json"))) == {}


def test_a_restored_session_without_the_option_is_still_clankers(host):
    """tmux-resurrect restores a session without its options: its name says what it is."""
    os.makedirs(os.path.dirname(host.remote_sock()), mode=0o700)
    host.remote_tmux("new-session", "-d", "-s", "model4301-agy", "-c", host.proj)
    host.remote_tmux("new-session", "-d", "-s", "editor", "-c", host.proj)
    out = host.clanker("ls", "agy", "-a").stdout
    assert "model4301-agy" in out and "editor" not in out
    p = host.clanker("close", "--idle", "0.001s", "--shells", "-y")
    assert "closed 1 session(s)" in p.stdout + p.stderr, p.stdout + p.stderr


def test_close_idle_ends_the_agy_that_rests_and_not_the_one_that_works(host):
    assert host.clanker("sync", "--host", "gemini", "--apply").returncode == 0          # the state comes from its status line
    assert host.clanker("new", "agy", "model4301", "-d").returncode == 0
    assert host.clanker("new", "agy", "model4301", "busy", "-d").returncode == 0
    states = lambda: {x["name"]: x["state"] for x in json.loads(host.clanker("ls", "--json").stdout)["sessions"] if x["name"].endswith("-agy")}
    end = time.time() + 20
    while time.time() < end and {"starting", "unknown"} & set(states().values()):
        time.sleep(0.5)
    pane = host.remote_tmux("display-message", "-p", "-t", "=busy-agy:", "#{pane_id}").stdout.strip().lstrip("%")
    path = os.path.join(host.home, ".cache", "agy-state", pane + ".json")
    st = json.load(open(path))
    st["state"]["agent_state"] = "working"
    with open(path, "w") as f:
        json.dump(dict(st, at=time.time()), f)
    assert states()["busy-agy"] == "working"
    p = host.clanker("close", "--idle", "0.001s", "-y")
    assert "closed 1 session(s)" in p.stdout + p.stderr, (states(), p.stdout + p.stderr)
    assert states() == {"busy-agy": "working"}


def test_ctrl_c_does_not_stop_a_close_half_way(host):
    assert host.clanker("new", "agy", "model4301", "-d").returncode == 0
    n = len(host.calls())
    p = subprocess.Popen([sys.executable, CLANKER, "close", "model4301-agy", "-y", "--force"], env=host.env, start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    end = time.time() + 30
    while time.time() < end and not any("case" in c and "display-message" in c for c in host.calls()[n:]):
        time.sleep(0.05)
    os.killpg(p.pid, signal.SIGINT)              # what the terminal does: every process of the group gets it
    out, err = p.communicate(timeout=60)
    assert p.returncode == 0 and "closed 'model4301-agy'" in out + err, out + err
    assert host.remote_tmux("has-session", "-t", "=model4301-agy").returncode != 0
    assert json.load(open(os.path.join(host.data, "agy-boot.json"))) == {}


def test_open_dash_and_project_ls_know_agy(host):
    assert host.clanker("new", "agy", "model4301", "-d").returncode == 0
    with open(os.path.join(host.data, ".open_history.json"), "w") as f:
        json.dump({"prev": "model4301-agy", "cur": "x"}, f)
    p = host.clanker("open", "-", "-d")
    assert p.returncode == 0 and "model4301-agy" in p.stdout, p.stderr
    got = {x["name"]: x for x in json.loads(host.clanker("project", "ls", "--json").stdout)}
    assert got["model4301"]["agy_sessions"] == 1 and got["localproj"]["agy_sessions"] == 0


def test_an_agy_outside_tmux_can_be_read_only():
    import serve
    st = {"pane": "pid-77", "at": 1000, "state": {"agent_state": "idle", "cwd": "/h/p/sub", "conversation_id": "c1"}}
    rd = {"host": {"name": "h", "projects": {"p": "/h/p"}}, "user": None, "error": None, "panes": [], "states": [st],
          "turns": {}, "screens": {}, "projects": {}}
    assert agy.rows(now=1001, reads=[rd])[0] == []
    rs, down = agy.rows(now=1001, reads=[rd], outside=True)
    card = serve._format_agy_status(rs, [], down)[0][0]
    assert card["session"] == card["open_id"] == "p-pid-77-agy" and card["open"] == "read" and card["target"] is None
    assert "agy-state/pid-77.json" in reader.remote_wait_cmd("/t.jsonl", 0, "pid-77", None, 1)
    assert "agy-state/7.json" in reader.remote_wait_cmd("/t.jsonl", 0, "%7", None, 1)


def test_the_card_of_a_shell_that_agy_left():
    import serve
    card = serve._format_agy_status([{"name": "p-agy", "agy": 0, "host": "h", "state": "shell", "commands": ["bash"],
                                      "screen": "user@host:~$", "project": "p"}], [], [])[0][0]
    assert (card["kept"], card["state"], card["preview"], card["target"]) == (True, "idle", "user@host:~$", "p-agy")


@pytest.mark.parametrize("as_text", [False, True])
def test_plan_steps_are_in_chat(as_text):
    steps = [{"title": "Read", "status": "done"}, {"title": "Write", "status": "in_progress"}]
    u = reader.parse_agy_line({"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [
        {"name": "update_steps", "args": {"steps": json.dumps(steps) if as_text else steps}}]})
    assert u["tools"][0]["steps"] == [{"text": "Read", "status": "done"}, {"text": "Write", "status": "in_progress"}]
    assert "Write" in reader._shown_text(u)
