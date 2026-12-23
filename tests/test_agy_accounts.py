"""agy accounts (docs/AGY-ACCOUNTS.md): the words, the handoff file, the records. The
move itself, the tunnel and the namespace: tests/standin/walk.py (docker)."""
import json
import os
import subprocess
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "lib"))
import agy_accounts as A  # noqa: E402

CID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def reg(tmp_path, monkeypatch):
    def write(text):
        p = tmp_path / "registry.yaml"
        p.write_text("projects: {}\n" + text)
        monkeypatch.setenv("CLANKER_REGISTRY", str(p))
        monkeypatch.setenv("CLANKER_DATA", str(tmp_path / "data"))
    return write


TWO = ("hosts:\n  work: {address: w, user: u, agent: agy, account: g1}\n"
       "  mac: {address: m, user: u, agent: agy, account: g2, works_on: work}\n")


def test_accounts_come_from_the_registry(reg):
    reg(TWO)
    assert {a: h["name"] for a, h in A.by_word().items()} == {"g1": "work", "g2": "mac"}
    assert A.work_name(A.by_word()["g2"]) == "work"
    reg(TWO.replace("g2", "g1"))
    with pytest.raises(A.SwitchError, match="two hosts"):
        A.by_word()
    reg(TWO.replace("g2", "a2"))
    with pytest.raises(A.SwitchError, match="must be g1"):
        A.by_word()


def line(kind, text="", **kw):
    return json.dumps({"type": kind, "content": text, "status": "DONE", "created_at": "2026-01-01T00:00:00Z", **kw})


def make(home, cid, lines, full=True):
    d = home / ".gemini/antigravity-cli/brain" / cid / ".system_generated/logs"
    d.mkdir(parents=True, exist_ok=True)
    (d / ("transcript_full.jsonl" if full else "transcript.jsonl")).write_text("\n".join(lines) + "\n")
    return d.parent.parent


def run(home, *args, cap=60000):
    p = subprocess.run([sys.executable, "-c", A._HANDOFF_PY, "s", str(cap), *args], capture_output=True, text=True,
                       env={**os.environ, "HOME": str(home)})
    assert p.returncode == 0, p.stderr
    r = json.loads(p.stdout)
    return r, (open(r["path"]).read() if r["path"] else "")


def test_handoff_has_requests_answers_and_commands(tmp_path):
    brain = make(tmp_path, CID, [
        line("USER_INPUT", "<USER_REQUEST>\nfix the bug\n</USER_REQUEST>\n<ADDITIONAL_METADATA>local time</ADDITIONAL_METADATA>"),
        line("PLANNER_RESPONSE", "", tool_calls=[{"name": "run_command", "args": {"CommandLine": "make test"}}]),
        line("GENERIC", "a long tool result"), "not json",
        line("PLANNER_RESPONSE", "Fixed: it was the cache.")])
    (brain / "plan.md").write_text("x")
    r, doc = run(tmp_path, f"{CID}=0")
    assert r["entries"] == 3 and r["unfinished"] is False and r["lines"] == {CID: 5}
    assert "### I asked\nfix the bug" in doc and "local time" not in doc and "a long tool result" not in doc
    assert "- run_command: make test" in doc and "Fixed: it was the cache." in doc and "plan.md" in doc
    assert os.stat(r["path"]).st_mode & 0o777 == 0o600


@pytest.mark.parametrize("last", [
    line("USER_INPUT", "and now this"),
    line("PLANNER_RESPONSE", "", tool_calls=[{"name": "run_command", "args": {"CommandLine": "x"}}]),
    line("PLANNER_RESPONSE", "half", status="CANCELED"),
    line("ERROR_MESSAGE", "", error="quota reached")])
def test_an_unfinished_request_is_carried_on(tmp_path, last):
    make(tmp_path, CID, [line("USER_INPUT", "go"), last])
    r, _doc = run(tmp_path, f"{CID}=0")
    assert r["unfinished"] is True
    assert "carry on with it" in A.opening(r, "g1", False)


def test_only_what_is_new_and_not_its_own_words(tmp_path):
    wait = A.opening({"path": "/home/u/.cache/clanker-agy/handoff/s.md", "unfinished": False}, "g1", True)
    work = A.opening({"path": "/home/u/.cache/clanker-agy/handoff/s.md", "unfinished": True}, "g1", True)
    old = [line("USER_INPUT", "old"), line("PLANNER_RESPONSE", "old answer")]
    make(tmp_path, CID, old + [line("USER_INPUT", wait), line("PLANNER_RESPONSE", "it stands so")])
    r, doc = run(tmp_path, f"{CID}=2")
    assert r["path"] is None and r["entries"] == 0 and r["lines"] == {CID: 4}
    make(tmp_path, CID, old + [line("USER_INPUT", work), line("PLANNER_RESPONSE", "did the rest")])
    r, doc = run(tmp_path, f"{CID}=2")
    assert "did the rest" in doc and "old" not in doc and "Read /home" not in doc


def test_a_long_history_keeps_the_newest_and_the_summary(tmp_path):
    many = [line("USER_INPUT", f"request {i} " + "x" * 200) for i in range(100)]
    make(tmp_path, CID, many[:50] + [line("CHECKPOINT", "SUMMARY OF IT ALL")] + many[50:], full=False)
    r, doc = run(tmp_path, f"{CID}=0", cap=5000)
    assert r["left_out"] > 70 and "SUMMARY OF IT ALL" in doc and "request 99 " in doc and "request 3 " not in doc


def test_a_bad_id_is_refused(tmp_path):
    p = subprocess.run([sys.executable, "-c", A._HANDOFF_PY, "s", "100", "../../etc=0"], capture_output=True, text=True,
                       env={**os.environ, "HOME": str(tmp_path)})
    assert p.returncode != 0 and "bad conversation id" in p.stderr


def test_records_follow_the_conversation_not_the_name(reg):
    reg(TWO)
    assert A._threads("g1", "c1") == {"g1": {"conversation": "c1", "read": {}}}
    A._save_threads({"g1": {"conversation": "c1", "read": {}}, "g2": {"conversation": "c2", "read": {"c1": 9}}})
    assert A._threads("g2", "c2")["g1"]["conversation"] == "c1"
    A._save_threads({"g1": {"conversation": "c1", "read": {"c2": 4}}, "g2": {"conversation": "c2", "read": {"c1": 9}}})
    assert len(A._load("threads", [])) == 1 and A._threads("g1", "c1")["g1"]["read"] == {"c2": 4}
    assert set(A._threads("g1", "another")) == {"g1"}


def test_shim_fails_without_a_tunnel(tmp_path):
    """No tunnel: the command does not run, here or anywhere."""
    sh = tmp_path / "bash"
    sh.write_text(open(os.path.join(REPO, "scripts", "agy-device-shim.py")).read())
    mark = tmp_path / "ran"
    p = subprocess.run([sys.executable, str(sh), "-c", f"touch {mark}"], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                       env={**os.environ, "CLANKER_TUNNEL_SOCK": str(tmp_path / "none.sock"), "CLANKER_TUNNEL_WAIT": "0.2"})
    assert p.returncode == 255 and "did not run" in p.stderr and not mark.exists()


def test_shim_and_runner_carry_a_command(tmp_path):
    sh, d = tmp_path / "bash", tmp_path / "r"
    sh.write_text(open(os.path.join(REPO, "scripts", "agy-device-shim.py")).read())
    srv = subprocess.Popen([sys.executable, "-u", os.path.join(REPO, "scripts", "agy-ct-runner.py"), "serve", str(d)],
                           stdout=subprocess.PIPE, text=True)
    try:
        assert srv.stdout.readline().strip() == "ready"
        env = {**os.environ, "CLANKER_TUNNEL_SOCK": str(d / "runner.sock"), "ANTIGRAVITY_CSRF_TOKEN": "secret"}
        p = subprocess.run([sys.executable, str(sh), "-c", "cat; echo err >&2; env | grep -c ^ANTIGRAVITY; exit 7"],
                           input="in", capture_output=True, text=True, env=env, cwd=tmp_path, timeout=30)
        assert (p.returncode, p.stdout, p.stderr) == (7, "in0\n", "err\n")
        assert "does not start from a command" in subprocess.run([sys.executable, str(sh), "-c", "agy -p hi"], text=True, env=env,
                                                                 capture_output=True, stdin=subprocess.DEVNULL, timeout=30).stderr
    finally:
        srv.terminate()
        srv.wait(10)


def test_start_session_returns_the_row_that_showed_the_conversation(monkeypatch):
    """One dropped ssh read after agy is up must not fail a switch (walk 2026-12-22: "agy on
    g2 reported no conversation"): the row that proved the start is the one the caller gets."""
    import agy
    up = {"name": "demo-agy", "agy": 1, "session_ids": [CID], "conversation_id": CID, "state": "waiting"}
    reads = [None, up, None]                          # not there yet, up, then a read that fails

    class Out:
        returncode, stdout, stderr = 0, "cmd=agy", ""
    monkeypatch.setattr(agy.remote, "run", lambda *a, **k: Out())
    monkeypatch.setattr(agy, "inspect", lambda name, reads_=None, host=None: reads.pop(0))
    monkeypatch.setattr(agy.time, "sleep", lambda s: None)
    h = {"name": "mac", "works_on": "work", "account": "g2"}
    assert agy.start_session(h, "demo-agy", "/p", wait_conversation=True)["conversation_id"] == CID
    assert reads == [None]                            # it was not read again
