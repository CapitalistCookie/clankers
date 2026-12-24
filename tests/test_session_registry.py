"""Claude Code session registry -> session state (the ntfy state source).

2026-09-07: Claude Code 2.1.236 stopped animating the pane-title spinner under
tmux, so the title heuristic classified every session as at-rest forever and
the notifier went silent for a week. State now comes from Claude's own
per-process record (~/.claude/sessions/<pid>.json: status busy/shell/idle/
waiting + the tmux pane ref). Hermetic: a temp registry dir, a fake /proc,
no tmux, no live store, no network."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

import pytest

# Same import-time isolation dance as test_serve_state.py (serve pulls in
# webauth, which captures CLANKER_DATA at import time).
_OLD_DATA = os.environ.get("CLANKER_DATA")
os.environ["CLANKER_DATA"] = tempfile.mkdtemp(prefix="clk-registry-test-")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import serve  # noqa: E402
if _OLD_DATA is None:
    os.environ.pop("CLANKER_DATA", None)
else:
    os.environ["CLANKER_DATA"] = _OLD_DATA

LIVE = {4242: "111", 4343: "222", 9999: "333"}   # pid -> /proc start ticks


@pytest.fixture
def registry_dir(tmp_path, monkeypatch):
    d = tmp_path / "sessions"
    d.mkdir()
    monkeypatch.setenv("CLANKER_CLAUDE_SESSIONS_DIR", str(d))
    monkeypatch.setattr(serve, "_proc_start", lambda pid: LIVE.get(pid))
    monkeypatch.setattr(serve, "_proc_children", lambda pid: [])
    # the reading itself lives in lib/claude_registry.py (every account slot)
    monkeypatch.setattr(serve.claude_registry, "proc_start", lambda pid: LIVE.get(pid))
    monkeypatch.setattr(serve.claude_registry, "proc_children", lambda pid: [])
    return d


def _write(d, pid, **fields):
    rec = {"pid": pid, "procStart": LIVE.get(pid, "0"), "sessionId": f"s-{pid}",
           "cwd": "/x", "status": "idle", "tmux": f"sess{pid}:@1.%{pid}"}
    rec.update(fields)
    (d / f"{pid}.json").write_text(json.dumps(rec))
    return rec


def _pane(pid, command="claude", title="✳ Claude Code"):
    return {"session": f"sess{pid}", "command": command, "pane_id": f"%{pid}",
            "pane_pid": pid + 1, "title": title, "target": f"sess{pid}:0.0"}


def _state(pane, registry):
    return serve.record_state(serve.registry_record(pane, registry))


@pytest.mark.parametrize("status,state", [
    ("busy", "working"), ("shell", "working"), ("idle", "waiting"), ("waiting", "waiting"),
])
def test_every_registry_status_maps_to_a_state(registry_dir, status, state):
    _write(registry_dir, 4242, status=status)
    reg = serve.read_session_registry()
    assert [r["pane_id"] for r in reg] == ["%4242"]
    assert _state(_pane(4242), reg) == state


def test_title_is_no_longer_consulted(registry_dir):
    """Regression safety for the 2026-09 blindness: a braille-spinner title with
    an idle record is at rest; a static-star title with a busy record works."""
    _write(registry_dir, 4242, status="idle")
    _write(registry_dir, 4343, status="busy")
    reg = serve.read_session_registry()
    assert _state(_pane(4242, title="⠐ spinning"), reg) == "waiting"
    assert _state(_pane(4343, title="✳ static"), reg) == "working"


def test_dead_and_reused_pids_are_dropped(registry_dir):
    _write(registry_dir, 4242, status="busy", procStart="not-the-live-ticks")  # pid reused
    _write(registry_dir, 5555, status="busy")                                   # not running
    assert serve.read_session_registry() == []
    assert _state(_pane(4242), []) == "waiting"


def test_unrecorded_claude_pane_is_at_rest(registry_dir):
    reg = serve.read_session_registry()
    assert _state(_pane(1), reg) == "waiting"


def test_malformed_records_and_missing_dir_never_raise(registry_dir, monkeypatch):
    (registry_dir / "1.json").write_text("{not json")
    (registry_dir / "2.json").write_text(json.dumps(["not", "a", "dict"]))
    (registry_dir / "3.json").write_text(json.dumps({"pid": "4242"}))   # pid not int
    (registry_dir / "notes.txt").write_text("ignored")
    _write(registry_dir, 4242, status="busy", tmux="garbage-ref")
    reg = serve.read_session_registry()
    assert len(reg) == 1 and reg[0]["pane_id"] is None
    monkeypatch.setenv("CLANKER_CLAUDE_SESSIONS_DIR", str(registry_dir / "nope"))
    assert serve.read_session_registry() == []
    assert _state(_pane(4242), serve.read_session_registry()) == "waiting"   # registry=None path


def test_pid_fallback_when_record_has_no_tmux_ref(registry_dir, monkeypatch):
    _write(registry_dir, 4242, status="busy", tmux=None)
    monkeypatch.setattr(serve.claude_registry, "proc_children", lambda pid: [4242] if pid == 100 else [])
    pane = {"session": "s", "command": "claude", "pane_id": "%77", "pane_pid": 100}
    assert _state(pane, serve.read_session_registry()) == "working"
    # the REPL exec'd in place: the pane pid IS the REPL pid
    pane = {"session": "s", "command": "claude", "pane_id": "%77", "pane_pid": 4242}
    assert _state(pane, serve.read_session_registry()) == "working"


def test_sessions_dir_is_resolved_at_call_time(monkeypatch, tmp_path):
    monkeypatch.delenv("CLANKER_CLAUDE_SESSIONS_DIR", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    assert serve._sessions_dir() == str(tmp_path / "sessions")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert serve._sessions_dir() == os.path.expanduser("~/.claude/sessions")


def test_registry_loss_alerts_once_after_grace_and_recovers(registry_dir):
    panes = [_pane(1), _pane(2), _pane(3)]
    watch = {"lost_since": None, "alerted_at": None}
    sent = []
    alert = lambda **kw: sent.append(kw)  # noqa: E731
    t0 = 1000.0
    assert serve._registry_watch(panes, [], t0, watch, alert=alert) == (0, 3)
    assert watch["lost_since"] == t0 and sent == []                       # grace period
    serve._registry_watch(panes, [], t0 + serve.REGISTRY_LOSS_GRACE_SECS - 1, watch, alert=alert)
    assert sent == []
    serve._registry_watch(panes, [], t0 + serve.REGISTRY_LOSS_GRACE_SECS + 1, watch, alert=alert)
    assert len(sent) == 1 and sent[0]["alert_id"] == "session-state-source-lost"
    assert sent[0]["severity"] == "critical" and "BLIND" in sent[0]["message"]
    serve._registry_watch(panes, [], t0 + serve.REGISTRY_LOSS_GRACE_SECS + 30, watch, alert=alert)
    assert len(sent) == 1                                                 # throttled
    serve._registry_watch(panes, [], t0 + serve.REGISTRY_LOSS_REALERT_SECS + 200, watch, alert=alert)
    assert len(sent) == 2                                                 # re-raised later
    # one live record anywhere in the fleet = coverage back, watchdog resets
    _write(registry_dir, 4242, status="idle")
    reg = serve.read_session_registry()
    assert serve._registry_watch([_pane(4242), _pane(2), _pane(3)], reg, t0 + 99999, watch,
                                 alert=alert) == (1, 3)
    assert watch["lost_since"] is None


def test_registry_loss_needs_a_real_fleet(registry_dir):
    """Two record-less panes (e.g. `claude agents` + a -p run) are not a loss."""
    watch = {"lost_since": None, "alerted_at": None}
    sent = []
    now = 1000.0
    for _ in range(3):
        serve._registry_watch([_pane(1), _pane(2)], [], now, watch, alert=lambda **kw: sent.append(kw))
        now += serve.REGISTRY_LOSS_GRACE_SECS
    assert sent == [] and watch["lost_since"] is None


def test_unknown_status_is_working_never_waiting(registry_dir):
    """A Claude Code vocabulary change must not silence the notifier again."""
    _write(registry_dir, 4242, status="streaming")
    assert _state(_pane(4242), serve.read_session_registry()) == "working"


def test_vocabulary_drift_alerts_once_per_window(registry_dir):
    _write(registry_dir, 4242, status="streaming")
    _write(registry_dir, 4343, status="busy")
    reg = serve.read_session_registry()
    sent = []
    alert = lambda **kw: sent.append(kw)  # noqa: E731
    watch = {"alerted_at": None}
    assert serve._vocab_watch(reg, 1000.0, watch, alert=alert) == ["streaming"]
    assert len(sent) == 1 and sent[0]["alert_id"] == "session-state-vocabulary-drift"
    assert "streaming" in sent[0]["message"]
    serve._vocab_watch(reg, 1060.0, watch, alert=alert)
    assert len(sent) == 1                                          # throttled
    serve._vocab_watch(reg, 1000.0 + serve.REGISTRY_LOSS_REALERT_SECS + 1, watch, alert=alert)
    assert len(sent) == 2                                          # re-raised later
    assert serve._vocab_watch([{"status": "idle"}], 9000.0, watch, alert=alert) == []


def test_is_trust_dialog():
    assert serve.is_trust_dialog("❯ No, exit\n  Yes, I trust this folder")
    assert serve.is_trust_dialog("Quick safety check: Is this a project you created")
    assert not serve.is_trust_dialog("⏺ Done.\n❯ ")
    assert not serve.is_trust_dialog("")


# ─── Sessions the pane listing cannot see (2026-09-22) ───
# Two of them, found together: the BLQC governance session was absent from the
# dashboard for days. It is a `claude` BACKGROUND JOB — no tmux pane at all —
# and the one pane an operator had attached from reported `claude.exe`, which
# every "is this a claude pane" comparison in serve.py and live.js rejected.

def _tmux_line(session, cmd, win=1, pane=1, pane_id="%70", pid=4242):
    return "\t".join([session, str(win), str(pane), "✳ title", cmd,
                      "80", "24", "1", pane_id, str(pid)])


def test_claude_exe_is_a_claude_pane(monkeypatch):
    """npm ships bin/claude.exe and links bin/claude -> it, so a REPL exec'd
    through the resolved path reports `claude.exe`. It is the same program."""
    monkeypatch.setattr(serve.subprocess, "check_output", lambda *a, **k: "\n".join([
        _tmux_line("viaLink", "claude", pane_id="%1", pid=1),
        _tmux_line("viaPath", "claude.exe", pane_id="%2", pid=2),
        _tmux_line("aShell", "bash", pane_id="%3", pid=3),
    ]))
    panes = serve.list_panes()
    assert [p["command"] for p in panes] == ["claude", "claude", "bash"]
    # …and so it reaches every downstream claude-pane test, not just the listing
    assert serve.registry_coverage(panes, []) == (0, 2)
    assert _state(panes[1], []) == "waiting"


def test_background_jobs_are_listed_although_they_own_no_pane(registry_dir):
    _write(registry_dir, 4242, status="busy", tmux=None, kind="bg",
           jobId="4f2ab19c", cwd="/srv/project",
           name="Program T-000 day-0 verifications")
    _write(registry_dir, 4343, status="idle")            # an ordinary pane session
    reg = serve.read_session_registry()

    bg = serve.paneless_sessions(reg, matched_pids={4343})
    assert len(bg) == 1
    s = bg[0]
    assert s["session"] == "Program T-000 day-0 verifications"
    assert s["state"] == "working" and s["registered"] is True
    assert s["command"] == "claude"        # the client lists claude sessions only
    assert s["target"] is None             # no pane: the card opens no terminal
    assert s["bg"] is True
    assert "claude attach 4f2ab19c" in s["preview"]
    assert "/srv/project" in s["preview"]
    # a pane already accounts for it -> not listed twice
    assert serve.paneless_sessions(reg, matched_pids={4242, 4343}) == []


def test_a_nameless_background_job_still_gets_a_label(registry_dir):
    _write(registry_dir, 4242, status="idle", tmux=None, kind="bg", cwd="")
    bg = serve.paneless_sessions(serve.read_session_registry(), set())
    assert bg[0]["session"] == "bg-4242" and bg[0]["preview"] == "background session"
    assert bg[0]["state"] == "waiting"


def test_a_session_without_a_pane_says_how_it_opens(registry_dir):
    """2026-12-23: these cards had no click at all. A background job opens (claude
    attach); a Claude in a terminal outside tmux can only be read."""
    a, b = "aaaaaaaa-1111-2222-3333-444444444444", "bbbbbbbb-1111-2222-3333-444444444444"
    _write(registry_dir, 4242, status="busy", tmux=None, kind="bg", jobId="aaaaaaaa", sessionId=a, name="it's <b>")
    _write(registry_dir, 9999, status="idle", tmux=None, kind="interactive", sessionId=b, name="Old game")
    _write(registry_dir, 4343, status="idle", sessionId="cccccccc-1111-2222-3333-444444444444")   # has a pane
    got = {s["open_id"]: s for s in serve.paneless_sessions(serve.read_session_registry(), {4343})}
    assert {k: s["open"] for k, s in got.items()} == {"bg-aaaaaaaa": "attach", "bg-bbbbbbbb": "read"}
    assert "outside tmux" in got["bg-bbbbbbbb"]["preview"]
    assert serve.paneless_record("bg-aaaaaaaa")["pid"] == 4242
    for bad in ("bg-cccccccc", "bg-dddddddd", "bg-AAAAAAAA", "aaaaaaaa", "", None, "bg-aaaaaaaa;ls"):
        assert serve.paneless_record(bad) is None, bad
    with pytest.raises(RuntimeError, match="outside tmux"):
        serve._bg_home_open(serve.paneless_record("bg-bbbbbbbb"))


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_a_background_session_gets_a_hidden_tmux_home(tmp_path, monkeypatch):
    """Real tmux on a private socket, a fake `claude attach`: one home for all viewers, not
    listed, kept while a socket is open, removed by the cleanup after the last one."""
    bind, sock = tmp_path / "bin", tmp_path / "s"
    bind.mkdir()
    for name, text in (
            ("tmux", f'#!/bin/sh\nexec {shutil.which("tmux")} -S {sock} -f /dev/null "$@"\n'),
            ("claude", '#!/bin/sh\n[ "$1" = attach ] && [ "$2" = aaaaaaaa ] || exit 1\n'
                       'printf "\\033[?1049hattached cfg=${CLAUDE_CONFIG_DIR:-home} tmux=${TMUX:-none}"; exec sleep 60\n'),
            # as on a real box: `claude` is not on a non-interactive login shell's PATH
            ("sh-l", '#!/bin/sh\nshift\nPATH=/usr/bin:/bin\nexec /bin/sh -c "$1"\n')):
        (bind / name).write_text(text)
        (bind / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bind}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/nowhere")
    import newsession
    monkeypatch.setattr(newsession, "login_shell", lambda: str(bind / "sh-l"))
    monkeypatch.setattr(serve.accounts, "slots_or_home", lambda *a, **k: ([], None))
    monkeypatch.setattr(serve, "_active_bridges", set())
    monkeypatch.setattr(serve, "_bg_viewers", {})
    run = lambda *a: subprocess.run(["tmux", *a], capture_output=True, text=True)
    rec = {"sessionId": "aaaaaaaa-1111-2222-3333-444444444444", "jobId": "aaaaaaaa"}
    try:
        run("new-session", "-d", "-s", "keep", "sleep 60")
        home = serve._bg_home_open(rec)
        assert home == "web-bg-aaaaaaaa" == serve._bg_home_open(rec)
        assert run("list-sessions", "-F", "#{session_name}").stdout.split() == ["keep", home]
        assert "attached cfg=home tmux=none" in run("capture-pane", "-p", "-t", f"={home}:").stdout
        assert [p["session"] for p in serve.list_panes()] == ["keep"]
        serve._bg_home_close(home)
        serve.cleanup_web_sessions()
        assert run("has-session", "-t", f"={home}").returncode == 0      # one viewer is left
        serve._bg_home_close(home)
        serve.cleanup_web_sessions()
        assert run("list-sessions", "-F", "#{session_name}").stdout.split() == ["keep"]
        monkeypatch.setattr(serve, "BG_ATTACH_WAIT", 1.0)
        with pytest.raises(RuntimeError, match="did not open"):
            serve._bg_home_open({**rec, "jobId": "gone"})
        assert not serve._active_bridges and not serve._bg_viewers
    finally:
        run("kill-server")


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_the_wheel_reaches_a_mouse_program_and_never_a_shell(tmp_path, monkeypatch):
    """View mode's scrolling: one wheel event per line, and nothing at all to a program
    that does not ask for the mouse (it would show up as typed text)."""
    monkeypatch.delenv("TMUX", raising=False)
    tm = [shutil.which("tmux"), "-S", str(tmp_path / "s"), "-f", "/dev/null"]
    run = lambda *a: subprocess.run([*tm, *a], capture_output=True, text=True)
    screen = lambda s: run("capture-pane", "-p", "-t", f"={s}:").stdout
    try:
        run("new-session", "-d", "-s", "mouse", "printf '\\033[?1000h\\033[?1006hready '; stty -echo; exec cat -v")
        run("new-session", "-d", "-s", "plain", "printf 'ready '; stty -echo; exec cat -v")
        end = time.time() + 10
        while time.time() < end and not ("ready" in screen("mouse") and "ready" in screen("plain")):
            time.sleep(0.05)
        time.sleep(0.3)                                  # stty runs after the word
        for s in ("mouse", "plain"):
            for n in (-3, 2):
                assert run(*serve._wheel_cmd(f"={s}:", n)).returncode == 0
            run("send-keys", "-t", f"={s}:", "fin", "Enter")
        while time.time() < end and not ("fin" in screen("mouse") and "fin" in screen("plain")):
            time.sleep(0.05)
        got = screen("mouse")
        assert got.count("^[[<64;10;10M") == 3 and got.count("^[[<65;10;10M") == 2
        assert screen("plain").split() == ["ready", "fin"]
        assert serve._wheel_cmd("x", 9999)[-1].count("<65;") == serve.WHEEL_MAX_LINES
    finally:
        run("kill-server")


def test_a_job_name_cannot_carry_markup_into_the_card():
    """Session names used to come from tmux; a bg job's name is free text, and
    the SPA interpolates it into HTML and into an inline onclick."""
    assert serve._safe_label("<img src=x onerror=alert(1)>") == "img src x onerror alert 1"
    assert "'" not in serve._safe_label("it's \"quoted\" \\ and <b>bold</b>")
    assert serve._safe_label("x" * 200) == "x" * 60
    assert serve._safe_label(None) == ""


# ── Bare shells that clanker started have a card (F31, 2026-12-23) ──

def _shell_fleet(monkeypatch, tmp_path):
    """tmux: a kept bare shell, one that runs a program, a mapped project session at its
    shell, a session clanker never started, and a kept shell in which Claude now runs."""
    import tmux_manager
    proj = tmp_path / "proj"
    proj.mkdir()
    def p(name, cmd, n):
        return {"session": name, "window": 0, "pane": 0, "target": f"{name}:0.0", "title": "", "command": cmd,
                "width": 80, "height": 24, "attached": False, "pane_id": f"%{n}", "pane_pid": n}
    monkeypatch.setattr(serve, "list_panes", lambda: [
        p("sh-1", "bash", 1), p("sh-1", "bash", 2), p("builds", "make", 3), p("proj-cc", "bash", 4),
        p("mine", "bash", 5), p("sh-claude", "claude", 6)])
    monkeypatch.setattr(tmux_manager, "startup_entries", lambda: {
        "sh-1": str(tmp_path), "builds": str(tmp_path), "proj-cc": str(proj), "sh-claude": str(tmp_path)})
    monkeypatch.setattr(serve, "_project_name", lambda cwd: "proj" if cwd == str(proj) else None)
    monkeypatch.setattr(serve, "capture_pane_tail", lambda t, lines=5: "one\n\x1b[1mlast\x1b[0m line\n\n")


def test_only_the_shells_that_clanker_started_have_a_card(registry_dir, monkeypatch, tmp_path):
    _shell_fleet(monkeypatch, tmp_path)
    cards = {}
    for s in serve._collect_local_status()[0]:
        assert s["session"] not in cards
        cards[s["session"]] = s
    assert sorted(cards) == ["builds", "sh-1", "sh-claude"]
    assert (cards["sh-1"]["agent"], cards["sh-1"]["state"], cards["sh-1"]["preview"]) == ("shell", "idle", "last line")
    assert (cards["builds"]["state"], cards["builds"]["preview"]) == ("working", "runs make: last line")
    assert cards["sh-claude"]["command"] == "claude"


def test_only_a_bare_shell_can_be_ended_from_the_page(registry_dir, monkeypatch, tmp_path):
    import asyncio
    import session_flow
    _shell_fleet(monkeypatch, tmp_path)
    closed = []
    monkeypatch.setattr(session_flow, "close", lambda n, **k: (closed.append((n, k["force"])), (0, "closed"))[1])

    class Req(dict):
        def __init__(self, **body):
            self.body = body

        async def json(self):
            return self.body
    async def ask(**body):
        return (await serve.handle_session_close(Req(**body))).status
    async def main():
        return [await ask(session=n) for n in ("sh-1", "proj-cc", "mine", "sh-claude", "")] + [await ask(session="builds", force=True)]
    assert asyncio.run(main()) == [200, 409, 409, 409, 409, 200]
    assert closed == [("sh-1", False), ("builds", True)]
