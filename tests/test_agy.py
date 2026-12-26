"""Antigravity (agy) sessions on a remote host (lib/agy.py, lib/remote.py, docs/ANTIGRAVITY.md).

End-to-end tests drive the REAL bin/clanker against a fake host: tests/fakes/ssh runs the
"remote" command here with bash, a tmp HOME, LANG=C (as CT 132's ssh sessions do) and a
PRIVATE tmux server (TMUX_TMPDIR in tmp, TMUX unset), so the live tmux is never touched
(repo law 1). tests/fakes/agy runs the statusLine command that `clanker sync --host`
installs, which is the real scripts/agy-statusline.py.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAKES = os.path.join(REPO, "tests", "fakes")
CLANKER = os.path.join(REPO, "bin", "clanker")
sys.path.insert(0, os.path.join(REPO, "lib"))
import agy  # noqa: E402
import fleet  # noqa: E402


class Host:
    """A fake agy host: its HOME, its private tmux server, a registry naming it."""

    def __init__(self, tmp, down=False, state="idle"):
        self.tmp = str(tmp)
        j = lambda *p: os.path.join(self.tmp, *p)
        # the private tmux servers live in a SHORT dir: a socket path must stay under 108
        # bytes, and pytest's tmp dir can be long (TMPDIR under /data/...)
        self.short = tempfile.mkdtemp(prefix="clk-agy-", dir="/tmp")
        self.local_tmux = os.path.join(self.short, "l")
        self.home, self.tmux, self.data = j("host", "home"), os.path.join(self.short, "r"), j("data")
        self.proj = j("host", "home", "projects", "model4301")
        for d in (self.home, self.tmux, self.data, self.proj, j("local")):
            os.makedirs(d, exist_ok=True)
        self.reg = j("registry.yaml")
        with open(self.reg, "w") as f:
            f.write("projects:\n  localproj:\n    archetype: tool\n    path: " + j("local") + "\n"
                    "hosts:\n  gemini:\n    address: 192.0.2.132\n    user: user\n    agent: agy\n"
                    f"    command: {os.path.join(FAKES, 'agy')}\n"
                    f"    projects:\n      model4301: {self.proj}\n")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("TMUX", "CLANKER_SESSION"))}
        os.makedirs(j("me"), exist_ok=True)            # HOME of this side: clanker keeps ~/.tmux-startup.sh
        self.env.update(HOME=j("me"), CLANKER_REGISTRY=self.reg, CLANKER_DATA=self.data, CLANKER_SSH=os.path.join(FAKES, "ssh"),
                        FAKE_SSH_HOME=self.home, FAKE_SSH_TMUX=self.tmux, FAKE_AGY_STATE=state,
                        CLANKER_PROJECT_ROOTS=j("local"), TMUX_TMPDIR=self.local_tmux)
        os.makedirs(self.local_tmux, exist_ok=True)
        if down:
            self.env["FAKE_SSH_DOWN"] = "1"

    def clanker(self, *args, timeout=60):
        return subprocess.run([sys.executable, "-S", CLANKER, *args], capture_output=True, text=True,
                              env=self.env, timeout=timeout, stdin=subprocess.DEVNULL)

    def remote_sock(self):
        return os.path.join(self.tmux, f"tmux-{os.getuid()}", "default")

    def remote_tmux(self, *args):
        # always the explicit socket: $TMUX would win over TMUX_TMPDIR (incident 2026-11-20)
        env = {k: v for k, v in self.env.items() if not k.startswith("TMUX")}
        return subprocess.run(["tmux", "-S", self.remote_sock(), *args], capture_output=True, text=True,
                              env=env, timeout=40)

    def boot(self, timeout):
        """Runs the boot script of the host. It waits while a tmux plugin of the user works; here only one of this
        host counts: the live tmux of the machine saves every minute, for 10 to 26 s on a loaded box (measured)."""
        d = os.path.join(self.tmp, "bootbin")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "pgrep"), "w") as f:
            f.write(f'#!/bin/bash\nfor p in $({shutil.which("pgrep")} "$@"); do\n'
                    f'  tr "\\0" "\\n" 2>/dev/null < /proc/$p/environ | grep -qxF "HOME={self.home}" && exit 0\ndone\nexit 1\n')
        os.chmod(os.path.join(d, "pgrep"), 0o755)
        env = {k: v for k, v in self.env.items() if not k.startswith("TMUX")}
        return subprocess.run(["/bin/bash", os.path.join(self.home, ".config", "clanker", "agy-sessions.sh")], capture_output=True, text=True,
                              timeout=timeout, env={**env, "HOME": self.home, "TMUX_TMPDIR": self.tmux, "PATH": d + os.pathsep + env["PATH"]})

    def calls(self):
        try:
            return open(os.path.join(self.tmp, "host", "ssh-calls.log")).read().splitlines()
        except OSError:
            return []

    def stop(self):
        # private servers only, each by its explicit socket path (never by environment)
        if os.path.exists(self.remote_sock()):
            self.remote_tmux("kill-server")
        local = os.path.join(self.local_tmux, f"tmux-{os.getuid()}", "default")
        if os.path.exists(local):
            env = {k: v for k, v in self.env.items() if not k.startswith("TMUX")}
            subprocess.run(["tmux", "-S", local, "kill-server"], capture_output=True, env=env, timeout=40)
        shutil.rmtree(self.short, ignore_errors=True)       # the test's own mkdtemp dir


@pytest.fixture
def host(tmp_path):
    h = Host(tmp_path)
    yield h
    h.stop()


def _ls(h):
    p = h.clanker("ls", "--json")
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


# ─── end to end ────────────────────────────────────────────────────────────

def test_sync_host_installs_the_statusline_and_keeps_other_settings(host):
    d = os.path.join(host.home, ".gemini", "antigravity-cli")
    os.makedirs(d)
    with open(os.path.join(d, "settings.json"), "w") as f:
        json.dump({"statusLine": {"type": "command", "command": "~/x.sh", "enabled": False}, "colorScheme": "dark"}, f)
    p = host.clanker("sync", "--host", "gemini")
    assert p.returncode == 1 and "statusline: missing clanker-statusline.py" in p.stderr
    p = host.clanker("sync", "--host", "gemini", "--apply")
    assert p.returncode == 0, p.stdout + p.stderr
    assert "installed the statusline" in p.stdout
    st = json.load(open(os.path.join(d, "settings.json")))
    assert st["statusLine"] == {"type": "command", "command": "~/.gemini/antigravity-cli/clanker-statusline.py"}
    assert st["colorScheme"] == "dark"
    assert oct(os.stat(os.path.join(d, "settings.json")).st_mode & 0o777) == "0o600"
    assert any(n.startswith("settings.json.bak-clanker-") for n in os.listdir(d))
    with open(os.path.join(REPO, "scripts", "agy-statusline.py"), "rb") as a, \
            open(os.path.join(d, "clanker-statusline.py"), "rb") as b:
        assert a.read() == b.read()
    p = host.clanker("sync", "--host", "gemini")
    assert p.returncode == 0 and "in sync" in p.stdout


def _agy_hook(host, event, **payload):
    """Run the installed hook as agy does: the command of hooks.json through sh, the payload on stdin."""
    entry = json.load(open(os.path.join(host.home, ".gemini", "config", "hooks.json")))["clanker"][event][0]
    cmd = (entry.get("hooks") or [entry])[0]["command"]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLANKER_", "CLAUDE_"))}
    r = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, env={**env, "HOME": host.home}, timeout=60,
                       input=json.dumps({"hookEventName": event, "conversationId": "c-1", "rootConversationId": "c-1",
                                         "cwd": host.home, **payload}))
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout) if r.stdout.strip() else {}


def test_sync_host_installs_the_hooks_and_keeps_other_hooks(host):
    d = os.path.join(host.home, ".gemini", "config")
    os.makedirs(d)
    mine = {"lint": {"PostToolUse": [{"matcher": "edit_file", "hooks": [{"command": "./lint.sh"}]}]},
            "pareto-gate": {"Stop": [{"command": "python3 old.py"}]}}
    with open(os.path.join(d, "hooks.json"), "w") as f:
        json.dump(mine, f)
    p = host.clanker("sync", "--host", "gemini", "--apply")
    assert p.returncode == 0 and "installed the hooks" in p.stdout, p.stdout + p.stderr
    hooks = json.load(open(os.path.join(d, "hooks.json")))
    assert hooks["lint"] == mine["lint"]
    assert hooks["pareto-gate"] == {**mine["pareto-gate"], "enabled": False}        # contained in the new one
    for prompt, want in (("Read the terms of use of the site.", "deny"), ("Fix the parser.", None)):
        assert _agy_hook(host, "PreToolUse", toolCall={"name": "invoke_subagent", "args": {"Prompt": prompt}}).get("decision") == want
    for cmd, want in (("tmux kill-server", "deny"), ("ls -la", None)):
        assert _agy_hook(host, "PreToolUse", toolCall={"name": "run_command", "args": {"CommandLine": cmd}}).get("decision") == want
    settings = os.path.join(host.home, ".gemini", "antigravity-cli", "settings.json")
    before = os.stat(settings).st_mtime_ns
    with open(os.path.join(d, "clanker", "tmux-server-guard.py"), "a") as f:
        f.write("# edited\n")
    p = host.clanker("sync", "--host", "gemini")
    assert p.returncode == 1 and "tmux-server-guard.py differs from the repo" in p.stderr
    assert host.clanker("sync", "--host", "gemini", "--apply").returncode == 0
    assert os.stat(settings).st_mtime_ns == before          # only what differs is written
    assert host.clanker("sync", "--host", "gemini").returncode == 0
    with open(os.path.join(d, "hooks.json"), "w") as f:
        f.write("{broken")
    p = host.clanker("sync", "--host", "gemini", "--apply")
    assert p.returncode == 1 and "hooks.json not written" in p.stderr
    assert open(os.path.join(d, "hooks.json")).read() == "{broken"          # a file it cannot read is left alone


def test_sync_host_replaces_the_gates_that_were_installed_before_and_none_runs_twice(host):
    """The state of a host that got the pareto gate and the brief gate one by one, before this install."""
    d = os.path.join(host.home, ".gemini", "config")
    os.makedirs(os.path.join(d, "hooks"))
    for src, to in (("pareto-gate.py", "hooks/pareto-gate.py"), ("subagent-delivery-gate.py", "clanker-brief-gate.py")):
        with open(os.path.join(REPO, "hooks", "harness", src)) as f, open(os.path.join(d, to), "w") as g:
            g.write(f.read())
    run = lambda path: [{"type": "command", "command": f"python3 ~/.gemini/config/{path}", "timeout": 10}]
    brief = lambda path: [{"matcher": "invoke_subagent", "hooks": run(path)}]
    was = {"pareto-gate": {"Stop": run("hooks/pareto-gate.py"), "PreToolUse": brief("hooks/pareto-gate.py")},
           "clanker-brief-gate": {"PreToolUse": brief("clanker-brief-gate.py")}, "lint": {"Stop": run("lint.py")}}
    conf = os.path.join(d, "hooks.json")
    with open(conf, "w") as f:
        json.dump(was, f)

    def denials(prompt):
        """The answers of every hook that agy runs for a brief: all entries that are not switched off."""
        out = []
        for entry in json.load(open(conf)).values():
            for m in entry.get("PreToolUse", []) if entry.get("enabled", True) else []:
                if "invoke_subagent" in m["matcher"].split("|"):
                    r = subprocess.run(["sh", "-c", m["hooks"][0]["command"]], capture_output=True, text=True, timeout=60,
                                       env={**{k: v for k, v in os.environ.items() if not k.startswith(("CLANKER_", "CLAUDE_"))},
                                            "HOME": host.home},
                                       input=json.dumps({"hookEventName": "PreToolUse", "conversationId": "c-2", "rootConversationId": "c-2",
                                                         "cwd": host.home, "toolCall": {"name": "invoke_subagent", "args": {"Prompt": prompt}}}))
                    assert r.returncode == 0, r.stderr
                    out.append(json.loads(r.stdout).get("decision") if r.stdout.strip() else None)
        return out

    legal, slow = "Read the terms of use of the site.", "Reduce the latency of the search."
    assert sorted(denials(legal), key=str) == sorted(denials(slow), key=str) == [None, "deny"]      # two hooks, one denies
    p = host.clanker("sync", "--host", "gemini")
    assert p.returncode == 1 and "still runs pareto-gate, clanker-brief-gate" in p.stderr
    assert json.load(open(conf)) == was                                                              # the check writes nothing
    assert host.clanker("sync", "--host", "gemini", "--apply").returncode == 0
    now = json.load(open(conf))
    assert denials(legal) == denials(slow) == ["deny"] and denials("Fix the parser.") == [None]      # one hook, with both gates
    assert {k: v for k, v in now.items() if k != "clanker"} == {
        **was, **{k: {**was[k], "enabled": False} for k in ("pareto-gate", "clanker-brief-gate")}}
    baks = [f for f in os.listdir(d) if f.startswith("hooks.json.bak-clanker-")]
    assert len(baks) == 1 and json.load(open(os.path.join(d, baks[0]))) == was
    assert os.path.exists(os.path.join(d, "clanker-brief-gate.py")) and host.clanker("sync", "--host", "gemini").returncode == 0


def test_sync_host_sends_the_gpu_gate_only_to_a_host_that_has_gpu_train(host):
    """The gate logs in to the GPU host for each python command that names it. A host without gpu-train has no access."""
    cc = os.path.join(host.tmp, "cc")
    os.makedirs(cc)
    with open(os.path.join(cc, "harness.env"), "w") as f:
        f.write("export GPU_HOST=192.0.2.200\n")
    host.env["CLANKER_CLAUDE_DIR"] = cc
    d = os.path.join(host.home, ".gemini", "config", "clanker")
    assert host.clanker("sync", "--host", "gemini", "--apply").returncode == 0
    assert "tmux-server-guard.py" in os.listdir(d) and not {"gpu-vm-guard.py", "harness.env"} & set(os.listdir(d))
    ran = os.path.join(host.home, "ssh-ran")
    os.makedirs(os.path.join(host.home, "bin"))
    for name, text in (("ssh", f"touch {ran}; exit 255"), ("gpu-train", "exit 0")):
        with open(os.path.join(host.home, "bin", name), "w") as f:
            f.write("#!/bin/sh\n" + text + "\n")
        os.chmod(f.name, 0o755)
    host.env["PATH"] = os.path.join(host.home, "bin") + ":" + host.env["PATH"]
    call = {"name": "run_command", "args": {"CommandLine": "python3 /data/x.py --host 192.0.2.200"}}
    os.environ["PATH"], path = host.env["PATH"], os.environ["PATH"]
    try:
        assert _agy_hook(host, "PreToolUse", toolCall=call) == {} and not os.path.exists(ran)
        p = host.clanker("sync", "--host", "gemini", "--apply")         # the program came: so does the gate
        assert p.returncode == 0 and {"gpu-vm-guard.py", "harness.env"} <= set(os.listdir(d)), p.stderr
        _agy_hook(host, "PreToolUse", toolCall=call)
        assert os.path.exists(ran)
    finally:
        os.environ["PATH"] = path


def test_the_boot_unit_brings_the_mapped_sessions_back_as_shells(host):
    assert host.clanker("new", "agy", "model4301", "-d").returncode == 0           # no unit on the host yet
    script = os.path.join(host.home, ".config", "clanker", "agy-sessions.sh")
    assert not os.path.exists(script)
    p = host.clanker("sync", "--host", "gemini")
    assert p.returncode == 1 and "sessions: missing agy-sessions.sh, clanker-agy-sessions.service" in p.stderr
    p = host.clanker("sync", "--host", "gemini", "--apply")
    assert p.returncode == 0 and "installed the sessions" in p.stdout, p.stdout + p.stderr
    assert host.clanker("sync", "--host", "gemini").returncode == 0
    unit = open(os.path.join(host.home, ".config/systemd/user/clanker-agy-sessions.service")).read()
    assert "ExecStart=/bin/bash %h/.config/clanker/agy-sessions.sh" in unit
    assert host.clanker("new", "agy", "model4301", "two", "-d").returncode == 0     # `new` keeps the host's list
    assert host.clanker("sync", "--host", "gemini").returncode == 0
    host.remote_tmux("kill-server")
    p = host.boot(40)
    assert p.returncode == 0, p.stderr
    panes = lambda: host.remote_tmux("list-panes", "-a", "-F", "#{session_name} #{pane_current_command} #{pane_current_path} #{pane_id}").stdout.splitlines()
    first = panes()
    assert [x.split()[:3] for x in first] == [["model4301-agy", "bash", host.proj], ["two-agy", "bash", host.proj]]
    assert host.boot(40).returncode == 0 and panes() == first          # what is there stays
    assert host.clanker("close", "two-agy", "-y", "--force").returncode == 0
    assert "two-agy" not in open(script).read() and "model4301-agy" in open(script).read()
    os.unlink(os.path.join(host.home, ".config/systemd/user/default.target.wants/clanker-agy-sessions.service"))
    p = host.clanker("sync", "--host", "gemini")
    assert p.returncode == 1 and "clanker-agy-sessions.service is disabled" in p.stderr


def test_the_boot_script_lets_tmux_continuum_restore_first(host):
    """continuum restores nothing when more is going on there than the start of the server: it counts the processes whose
    command begins with "tmux"."""
    d = os.path.join(host.home, ".tmux/plugins/tmux-continuum/scripts")
    os.makedirs(d)
    with open(os.path.join(d, "continuum_restore.sh"), "w") as f:
        f.write('ps -o args= -p "$(tmux display -p "#{pid}")" > ~/server\nsleep 1\n'
                '[ "$(tmux list-sessions | wc -l)" = 1 ] || exit\nsleep 2\n'
                'for s in two-agy by-hand; do tmux new-session -d -s "$s" -c /; done\n')
    for label in ((), ("two",), ("three",)):
        assert host.clanker("new", "agy", "model4301", *label, "-d").returncode == 0
    assert host.clanker("sync", "--host", "gemini", "--apply").returncode == 0
    host.remote_tmux("kill-server")
    # only now: on a busy box the plugin of the first server took the name "two-agy" before `new` did
    with open(os.path.join(host.home, ".tmux.conf"), "w") as f:
        f.write("run-shell -b 'bash ~/.tmux/plugins/tmux-continuum/scripts/continuum_restore.sh'\n")
    p = host.boot(150)
    assert p.returncode == 0, p.stderr
    got = host.remote_tmux("list-panes", "-a", "-F", "#{session_name} #{pane_current_path}").stdout.split("\n")
    assert sorted(x for x in got if x) == ["by-hand /", f"model4301-agy {host.proj}", f"three-agy {host.proj}", "two-agy /"]
    assert open(os.path.join(host.home, "server")).read().startswith("/")         # started by its full path: not counted


def test_sync_host_without_systemd_says_what_does_not_come_back(host):
    host.env["FAKE_SYSTEMD"] = "offline"
    p = host.clanker("sync", "--host", "gemini", "--apply")
    assert p.returncode == 0 and "no systemd: after a reboot run clanker resurrect" in p.stdout
    assert not os.path.exists(os.path.join(host.home, ".config/clanker/agy-sessions.sh"))


def test_new_ls_close_round_trip(host):
    assert host.clanker("sync", "--host", "gemini", "--apply").returncode == 0
    p = host.clanker("new", "agy", "model4301", "-d")       # the convention: the agent word, no slot
    assert p.returncode == 0, p.stderr
    assert p.stdout.strip() == "model4301-agy"              # its agent in its name (2026-12-08)
    assert "agy runs in" in p.stderr
    # the statusline wrote its state; ls shows the session with agy's state and the slot's quota
    deadline = time.time() + 10
    while time.time() < deadline:
        d = _ls(host)
        rows = [s for s in d["sessions"] if s["name"] == "model4301-agy"]
        if rows and rows[0]["state"] == "done":
            break
        time.sleep(0.3)
    r = rows[0]
    assert (r["agent"], r["host"], r["slots"], r["state"], r["project"]) == \
        ("agy", "gemini", [], "done", "model4301")                 # agy has no accounts; its turn finished
    assert r["detail"] == "The build is green."
    assert r["session_ids"] == ["conv-1"] and r["model"] == "Gemini Test" and r["ctx"] == 12
    q = next(a for a in d["accounts"] if a["agent"] == "agy")   # the host's one login: its quota
    assert (q["id"], q["host"], q["email"], q["plan"], q["five_hour"], q["seven_day"], q["sessions"]) == \
        ("agy", "gemini", "g1@example.com", "Pro", 0.6, 0.25, 1)
    # no slot reaches the host: the status line there names none
    st = [json.load(open(os.path.join(host.home, ".cache", "agy-state", f)))
          for f in os.listdir(os.path.join(host.home, ".cache", "agy-state"))]
    assert st and all(x["slot"] is None for x in st)
    # the text table: an AGENT column and the slot's quota
    p = host.clanker("ls")
    assert p.returncode == 0
    line = next(ln for ln in p.stdout.splitlines() if ln.startswith("model4301-agy "))
    assert line.split()[:3] == ["model4301-agy", "agy", "-"] and "(on gemini)" in line, line
    assert "60%" in p.stdout and "25%" in p.stdout and "AGENT" in p.stdout
    assert [r["name"] for r in _ls(host)["sessions"]] == ["model4301-agy"]
    p = host.clanker("ls", "cc", "--json")                   # the agent word filters
    assert json.loads(p.stdout)["sessions"] == []
    # a second session of the same project gets the next name
    p = host.clanker("new", "agy", "model4301", "-d")
    assert p.stdout.strip() == "model4301-2-agy", p.stderr
    p = host.clanker("new", "agy", "model4301", "localproj", "-d")   # the suffix keeps it from localproj here
    assert p.stdout.strip() == "localproj-agy", p.stderr
    assert host.clanker("close", "localproj-agy", "-y").returncode == 0
    # open without a terminal prints the ssh command that attaches
    p = host.clanker("open", "model4301")
    assert p.returncode == 0, p.stderr
    assert "tmux -u attach-session -t =model4301-agy" in p.stderr
    # close: agy exits (/exit), the remote tmux session goes, the conversation is named
    p = host.clanker("close", "model4301", "-y")                 # the name without -agy
    assert p.returncode == 0, p.stderr
    assert "closed 'model4301-agy' on gemini" in p.stderr and "conv-1" in p.stderr
    assert "clanker new agy model4301 --resume conv-1" in p.stderr
    assert "killed with the session" not in p.stderr
    assert host.remote_tmux("has-session", "-t", "=model4301-agy").returncode != 0
    assert host.remote_tmux("has-session", "-t", "=model4301-2-agy").returncode == 0
    assert host.clanker("close", "model4301-2-agy", "-y").returncode == 0


def _argv(host, n):
    """The arguments of the nth agy that was started, waited for: tmux returns before agy has run."""
    deadline = time.time() + 40
    while time.time() < deadline:
        try:
            got = open(os.path.join(host.home, "agy-argv.log")).read().splitlines(keepends=True)
        except OSError:
            got = []
        if len(got) >= n and got[n - 1].endswith("\n"):
            assert len(got) == n, got
            return got[n - 1].rstrip("\n")
        time.sleep(0.1)
    raise AssertionError(f"agy number {n} did not start: {got}")


def _wait_cmd(host, name, want, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        c = host.remote_tmux("display-message", "-p", "-t", f"={name}:", "#{pane_current_command}").stdout.strip()
        if c == want:
            return True
        time.sleep(0.2)
    return False


def _wait_project(host, name, want, timeout=10):
    deadline = time.time() + timeout
    row = None
    while time.time() < deadline:
        row = next((s for s in _ls(host)["sessions"] if s["name"] == name), None)
        if row and row["project"] == want:
            return row
        time.sleep(0.3)
    return row


def test_agy_goes_to_any_project_on_the_host(host):
    # owner 2026-11-29: `clanker cc|agy <project> <slot>`; a project is any directory in the
    # host's projects_root (default ~/projects), not only the registry's `projects:` map
    os.makedirs(os.path.join(host.home, "projects", "music-bot"))
    assert host.clanker("sync", "--host", "gemini", "--apply").returncode == 0
    p = host.clanker("agy", "music-bot", "-d", "--json")
    assert p.returncode == 0, p.stderr
    d = json.loads(p.stdout)
    assert (d["session"], d["action"], d["project"]) == ("music-bot-agy", "started", "music-bot")
    assert "account" not in d                                        # agy has no accounts
    assert _wait_project(host, "music-bot-agy", "music-bot")["project"] == "music-bot"
    # again: the session opens, no second one starts
    p = host.clanker("agy", "music-bot", "-d", "--json")
    assert p.returncode == 0, p.stderr
    assert (json.loads(p.stdout)["session"], json.loads(p.stdout)["action"]) == ("music-bot-agy", "attached")
    # the project is where the session started, not where a window went later
    host.remote_tmux("new-window", "-d", "-t", "=music-bot-agy:", "-c", host.proj)
    row = next(s for s in _ls(host)["sessions"] if s["name"] == "music-bot-agy")
    assert row["project"] == "music-bot"
    # a name after the project: that session, started once, then opened
    p = host.clanker("agy", "music-bot", "review", "-d", "--json")
    assert (json.loads(p.stdout)["session"], json.loads(p.stdout)["action"]) == ("review-agy", "started"), p.stderr
    p = host.clanker("agy", "music-bot", "review", "-d", "--json")
    assert (json.loads(p.stdout)["session"], json.loads(p.stdout)["action"]) == ("review-agy", "attached"), p.stderr
    assert host.clanker("close", "music-bot", "-y", "--force").returncode == 0
    # no session named like the project: the project's own session opens (found by its project)
    assert _wait_project(host, "review-agy", "music-bot")["project"] == "music-bot"
    p = host.clanker("agy", "Music-Bot", "-d", "--json")
    assert (json.loads(p.stdout)["session"], json.loads(p.stdout)["action"]) == ("review-agy", "attached"), p.stderr
    # two sessions and no terminal: the one last used, and the person is told
    assert host.clanker("agy", "music-bot", "other", "-d").returncode == 0
    assert _wait_project(host, "other-agy", "music-bot")["project"] == "music-bot"
    p = host.clanker("agy", "music-bot", "-d", "--json")
    assert p.returncode == 0 and "2 agy sessions" in p.stderr, p.stderr
    assert json.loads(p.stdout)["session"] in ("review-agy", "other-agy")
    # without a terminal, open prints the attach command (as new does)
    p = host.clanker("agy", "review")
    assert p.returncode == 0 and "tmux -u attach-session -t =review-agy" in p.stderr, p.stderr
    sessions = host.remote_tmux("list-sessions", "-F", "#{session_name}").stdout.split()
    assert sorted(sessions) == ["other-agy", "review-agy"]
    for n in ("other", "review-agy"):                      # with or without -agy
        assert host.clanker("close", n, "-y").returncode == 0


def test_agy_and_cc_refusals_and_a_project_only_here(host):
    # agy has no accounts (owner 2026-11-29): a Claude account word is refused with both forms,
    # and the old Antigravity slot words are refused, never taken for a session name
    p = host.clanker("agy", "model4301", "a3", "-d")
    assert p.returncode == 2 and "agy has none" in p.stderr and "clanker cc model4301 a3" in p.stderr
    assert "clanker agy model4301" in p.stderr
    for argv in (["agy", "model4301", "g1"], ["cc", "model4301", "g1"], ["new", "g1", "model4301"]):
        p = host.clanker(*argv, "-d")
        assert p.returncode == 2 and "g1: agy has no accounts" in p.stderr and "clanker agy model4301" in p.stderr, argv
    p = host.clanker("ls", "g1")
    assert p.returncode == 2 and "clanker ls agy" in p.stderr
    p = host.clanker("agy", "cc", "model4301", "-d")
    assert p.returncode == 2 and "two agents" in p.stderr
    # a project only on this box: refused, with the command that clones it there
    local = os.path.join(host.tmp, "local")
    for c in (["init", "-q"], ["remote", "add", "origin", "https://example.invalid/localproj.git"]):
        subprocess.run(["git", "-C", local, *c], check=True, capture_output=True)
    p = host.clanker("agy", "localproj", "-d")
    assert p.returncode == 1 and "'localproj' has no directory on gemini" in p.stderr, p.stderr
    assert "'git clone https://example.invalid/localproj.git ~/projects/localproj'" in p.stderr
    p = host.clanker("agy", "nosuch", "-d")
    assert p.returncode == 1 and "no session or project 'nosuch'" in p.stderr and "model4301" in p.stderr
    assert host.remote_tmux("list-sessions").returncode != 0          # nothing started on the host
    # cc never opens an agy session: it names the agy form
    assert host.clanker("sync", "--host", "gemini", "--apply").returncode == 0
    assert host.clanker("agy", "model4301", "-d").returncode == 0
    p = host.clanker("cc", "model4301", "-d")                    # a project only on the host: a clone, offered
    assert p.returncode == 1 and "'model4301' is only on gemini" in p.stderr, p.stderr
    p = host.clanker("open", "model4301", "-d")                        # no agent word: its agy session
    assert p.returncode == 0 and "model4301-agy" in p.stdout, p.stderr
    assert host.clanker("close", "model4301", "-y").returncode == 0


def test_launch_flags_and_resume_follow_the_cc_conventions(host):
    assert host.clanker("sync", "--host", "gemini", "--apply").returncode == 0
    assert host.clanker("new", "agy", "model4301", "-d").returncode == 0
    assert _argv(host, 1) == '--dangerously-skip-permissions --settings {"toolPermission":"always-proceed","artifactReviewPolicy":"always-proceed"}'
    p = host.clanker("new", "agy", "model4301", "--resume", "conv-9", "-d")
    assert p.returncode == 0 and "(conversation conv-9)" in p.stderr, p.stderr
    assert _argv(host, 2).endswith("--conversation conv-9")
    p = host.clanker("new", "agy", "model4301", "--resume", "-d")          # bare: agy --continue
    assert p.returncode == 0 and "agy --continue" in p.stderr, p.stderr
    assert _argv(host, 3).endswith("--continue")
    # agy running: open --resume refuses; agy exited (its shell kept): open starts it again
    p = host.clanker("open", "model4301", "--resume", "conv-1", "-d")
    assert p.returncode == 1 and "already runs" in p.stderr
    host.remote_tmux("send-keys", "-t", "=model4301-agy:", "-l", "/exit")
    host.remote_tmux("send-keys", "-t", "=model4301-agy:", "Enter")
    assert _wait_cmd(host, "model4301-agy", "bash")
    p = host.clanker("open", "model4301", "--resume", "conv-1", "-d")
    assert p.returncode == 0 and "started agy in 'model4301-agy' (was its shell)" in p.stderr, p.stderr
    assert _argv(host, 4) == ('--dangerously-skip-permissions --settings {"toolPermission":"always-proceed","artifactReviewPolicy":"always-proceed"} '
                               '--conversation conv-1')
    assert _wait_cmd(host, "model4301-agy", "agy")
    for n in ("model4301-agy", "model4301-2-agy", "model4301-3-agy"):
        assert host.clanker("close", n, "-y").returncode == 0


def test_launch_line_takes_the_hosts_launch_entry():
    h = {"command": "~/bin/agy", "launch": {"args": ["--sandbox"], "settings": {"toolPermission": "strict"}}}
    own = 'TMPDIR="${TMPDIR:-$(mktemp -d /tmp/ses-XXXXXXXX)}" '
    assert agy.launch_line(h) == own + "$HOME/bin/agy --sandbox --settings '{\"toolPermission\":\"strict\"}'"
    assert agy.launch_line({"launch": {"args": [], "settings": {}}}, "c1") == own + "$HOME/.local/bin/agy --conversation c1"


def test_close_refuses_a_working_agy_and_needs_y_without_a_terminal(tmp_path):
    h = Host(tmp_path, state="working")
    try:
        assert h.clanker("sync", "--host", "gemini", "--apply").returncode == 0
        assert h.clanker("new", "agy", "model4301", "-d").returncode == 0
        deadline = time.time() + 10
        while time.time() < deadline and not any(
                s["state"] == "working" for s in _ls(h)["sessions"] if s["name"] == "model4301-agy"):
            time.sleep(0.3)
        p = h.clanker("close", "model4301")
        assert p.returncode == 1 and "agy is working" in p.stderr
        p = h.clanker("close", "model4301", "--force")
        assert p.returncode == 2 and "-y" in p.stderr           # no terminal: only -y closes
        p = h.clanker("close", "model4301", "--force", "-y")
        assert p.returncode == 0, p.stderr
        assert h.remote_tmux("has-session", "-t", "=model4301-agy").returncode != 0
    finally:
        h.stop()


def test_an_unreachable_host_is_a_row_not_a_hang(tmp_path):
    h = Host(tmp_path, down=True)
    try:
        t = time.time()
        d = _ls(h)
        assert time.time() - t < 15
        assert d["unreachable"] and d["unreachable"][0]["host"] == "gemini"
        assert "No route to host" in d["unreachable"][0]["error"]
        q = next(a for a in d["accounts"] if a["agent"] == "agy")
        assert not q["usable"] and "unreachable" in q["why"]
        n = len(h.calls())
        _ls(h)                                   # remembered as down: no second ssh within DOWN_TTL
        assert len(h.calls()) == n
        p = h.clanker("ls")
        assert p.returncode == 0 and "gemini: unreachable" in p.stdout
        p = h.clanker("new", "agy", "model4301", "-d")
        assert p.returncode == 1 and "cannot be reached" in p.stderr
    finally:
        h.stop()


def test_slot_words(host):
    p = host.clanker("new", "g7", "model4301", "-d")
    assert p.returncode == 2 and "g7: agy has no accounts" in p.stderr
    p = host.clanker("new", "agy", "nosuchproject", "-d")
    assert p.returncode == 2 and "model4301" in p.stderr
    p = host.clanker("new", "agy", "a3", "model4301", "-d")
    assert p.returncode == 2 and "agy has none" in p.stderr
    p = host.clanker("new", "agy", "cc", "-d")
    assert p.returncode == 2 and "two agents" in p.stderr
    assert host.remote_tmux("list-sessions").returncode != 0          # nothing started on the host


def test_the_hosts_other_tmux_sessions_are_not_listed(host):
    # clanker's own sessions carry the session option @clanker_slot; anything else on
    # the host (a builder's tmux, a person's) stays out of ls and the dashboard
    assert host.remote_tmux("new-session", "-d", "-s", "someone-elses", "sleep 30").returncode == 0
    assert _ls(host)["sessions"] == []


def test_open_of_a_local_name_never_reads_the_host(host):
    # an exact local project name resolves without ssh (a down host must not slow it)
    p = host.clanker("open", "localproj", "--print-path")
    assert p.returncode == 0, p.stderr
    assert host.calls() == []


# ─── units ─────────────────────────────────────────────────────────────────

def test_parse_uses_a_printable_separator_and_reads_state_lines():
    line = agy.SEP.join(["x", "%3", "123", "agy", "1", "/p", "1000", "g1"])
    st = json.dumps({"at": 1005, "pane": "%3", "slot": "g1", "state": {"agent_state": "idle"}})
    panes, states = agy._parse(f"{line}\nnot a pane\n{agy._MARK}\n1005\t{st}\n1006\tnot json\n")
    assert panes == [{"session": "x", "pane_id": "%3", "pane_pid": 123, "command": "agy",
                      "attached": True, "path": "/p", "created": 1000, "tag": "g1", "start": "", "project": "", "activity": 0}]
    assert len(states) == 1 and states[0]["_mtime"] == 1005
    # the projects section: the directories of the host's projects_root
    out = f"{line}{agy.SEP}/h/projects/a\n{agy._MARK}\n1005\t{st}\n{agy._PMARK}\n/h/projects/a\n/h/projects/music-bot\n"
    panes, states = agy._parse(out)
    assert panes[0]["start"] == "/h/projects/a" and len(states) == 1
    assert agy._parse_projects(out) == {"a": "/h/projects/a", "music-bot": "/h/projects/music-bot"}


def test_projects_root_default_explicit_and_off(tmp_path, monkeypatch):
    import remote
    reg = tmp_path / "r.yaml"
    reg.write_text("hosts:\n  a: {address: x, agent: agy}\n  b: {address: y, agent: agy, projects_root: /srv/p/}\n"
                   "  c: {address: z, agent: agy, projects_root: null, projects: {m: /m}}\n")
    monkeypatch.setenv("CLANKER_REGISTRY", str(reg))
    hs = remote.hosts()
    assert [hs[n]["projects_root"] for n in "abc"] == ["~/projects", "/srv/p", ""]
    assert 'for d in "$HOME"/projects/*/' in agy._list_script(hs["a"])
    assert "for d in /srv/p/*/" in agy._list_script(hs["b"])
    assert agy._PMARK not in agy._list_script(hs["c"])
    # the registry's map wins over a directory of the same name
    assert agy.projects(hs["c"], {"projects": {"m": "/h/m", "n": "/h/n"}}) == {"m": "/m", "n": "/h/n"}


def test_a_sessions_project_is_where_it_started():
    h = {"name": "gemini", "user": "user", "projects": {}}
    pane = lambda pid, path: {"session": "s", "pane_id": pid, "pane_pid": 1, "command": "agy", "attached": False,
                              "path": path, "created": 0, "tag": "g1", "start": "/h/projects/model4301"}
    reads = [{"host": h, "user": "user", "error": None, "states": [],
              "projects": {"model4301": "/h/projects/model4301", "music-bot": "/h/projects/music-bot"},
              "panes": [pane("%1", "/h/projects/music-bot"), pane("%2", "/h/projects/model4301")]}]
    rs, _down = agy.rows(reads=reads)
    assert rs[0]["project"] == "model4301"
    assert rs[0]["slots"] == []                                  # agy has no accounts
    assert [r["name"] for r in agy.project_sessions(rs, "gemini", "model4301")] == ["s"]
    assert agy.project_sessions(rs, "gemini", "music-bot") == []


def test_pane_state_ignores_a_payload_from_an_older_pane_with_the_same_id():
    p = {"pane_id": "%3", "created": 2000, "command": "agy"}
    old = {"pane": "%3", "at": 1000, "state": {"agent_state": "working"}}
    assert agy.pane_state(p, [old]) is None
    assert agy.classify(p, None) == ("unknown", True)
    new = {"pane": "%3", "at": 2001, "state": {"agent_state": "idle"}}
    assert agy.pane_state(p, [old, new]) is new


@pytest.mark.parametrize("payload,want", [
    ({"agent_state": "idle"}, "waiting"),
    ({"agent_state": "working"}, "working"),
    ({"agent_state": "tool_use"}, "working"),
    ({"agent_state": "reviewing"}, "waiting"),
    ({"agent_state": "initializing"}, "starting"),
    ({"agent_state": "authenticating"}, "decision"),
    ({"agent_state": "error"}, "error"),
    ({"agent_state": "tool_use", "tool_confirmation_pending": True}, "decision"),
    ({"agent_state": "a-new-word"}, "working"),       # unknown: never at rest
])
def test_agent_state_maps_to_clanker_states(payload, want):
    p = {"pane_id": "%1", "created": 0, "command": "agy"}
    assert agy.STATE["error"] == "error"
    assert agy.classify(p, {"pane": "%1", "at": 1, "state": payload}) == (want, True)


def test_quota_used_is_one_minus_remaining_and_buckets_are_classified():
    q = agy.quota_of({"quota": {"gemini-weekly": {"remaining_fraction": 0.9378, "reset_time": "x"},
                                "gemini-5h": {"remaining_fraction": 0.5},
                                "credits": {"remaining_amount": 12}}})
    by = {b["id"]: b for b in q}
    assert by["gemini-weekly"]["kind"] == "seven_day" and by["gemini-weekly"]["used"] == 0.0622
    assert by["gemini-5h"]["kind"] == "five_hour" and by["gemini-5h"]["used"] == 0.5
    assert by["credits"]["kind"] is None and by["credits"]["used"] is None and by["credits"]["remaining_amount"] == 12


def test_new_name():
    # every agy session's name ends in -agy (operator 2026-12-08): no clash with model4301-cc
    assert agy.new_name("model4301", [], set()) == "model4301-agy"
    assert agy.new_name("model4301", [], {"model4301", "model4301-cc"}) == "model4301-agy"
    assert agy.new_name("model4301", [], {"model4301-agy"}) == "model4301-2-agy"
    assert agy.new_name("model4301", [], {"model4301-agy", "model4301-2-agy"}) == "model4301-3-agy"
    assert agy.new_name("model4301", ["deep", "dive"], set()) == "deep-dive-agy"
    assert agy.new_name("model4301", ["pentest-agy"], set()) == "pentest-agy"
    with pytest.raises(ValueError):
        agy.new_name("model4301", ["pentest-cc"], set())


def test_statusline_script_writes_state_and_prints_claude_shaped_rows(tmp_path):
    payload = {"agent_state": "tool_use", "tool_confirmation_pending": True, "terminal_width": 140,
               "quota": {"gemini-5h": {"remaining_fraction": 0.15, "reset_in_seconds": 600}},
               "model": {"display_name": "Gemini X", "effort": "high"}, "email": "a@b.c", "plan_tier": "Pro",
               "context_window": {"used_percentage": 12}}
    env = dict(os.environ, HOME=str(tmp_path), TMUX_PANE="%7", CLANKER_SLOT="g1")
    p = subprocess.run([sys.executable, os.path.join(REPO, "scripts", "agy-statusline.py")],
                       input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=10)
    assert p.returncode == 0
    plain = fleet.re.sub(r"\x1b\[[0-9;]*m", "", p.stdout)
    rows = plain.splitlines()
    assert len(rows) == 3
    assert "CTX" in rows[0] and "5H" in rows[0] and "85%" in rows[0] and "7D" in rows[0]
    assert "Gemini X" in rows[1] and "HIGH" in rows[1] and "⚠ confirm" in rows[1]
    assert "·g1" in rows[2] and "Pro a@b.c" in rows[2]
    st = json.load(open(tmp_path / ".cache" / "agy-state" / "7.json"))
    assert st["pane"] == "%7" and st["slot"] == "g1" and st["state"] == payload
    # garbage on stdin still prints a line and exits 0 (agy disables a statusline after 30 failures)
    p = subprocess.run([sys.executable, os.path.join(REPO, "scripts", "agy-statusline.py")],
                       input="not json", capture_output=True, text=True, env=env, timeout=10)
    assert p.returncode == 0 and p.stdout.strip()


def test_control_socket_path_stays_short(tmp_path, monkeypatch):
    import remote
    deep = tmp_path / ("x" * 120)
    monkeypatch.setenv("CLANKER_DATA", str(deep))
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    h = {"name": "gemini", "address": "192.0.2.1", "user": "user"}
    argv = remote.ssh_argv(h)
    cp = [a for a in argv if a.startswith("ControlPath=")]
    if cp:                                  # a short fallback dir was found
        assert len(cp[0].split("=", 1)[1].replace("%C", "c" * 40).encode()) < 108
    else:                                   # none: no multiplexing, but ssh still runs
        assert "ControlMaster=auto" not in argv
    assert argv[-1] == "user@192.0.2.1"


# ─── the dashboard's New Session form (lib/serve.py) ───────────────────────

def test_web_new_session_starts_agy_on_its_host(host, monkeypatch):
    # owner 2026-11-29: "make it so new session can start agy and cc"
    import asyncio
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    from test_session_accounts import _import_serve
    os.makedirs(os.path.join(host.home, "projects", "music-bot"))
    assert host.clanker("sync", "--host", "gemini", "--apply").returncode == 0
    serve = _import_serve()
    for k in [k for k in os.environ if k.startswith(("TMUX", "CLANKER_SESSION"))]:
        monkeypatch.delenv(k)                    # the live tmux is never reached (repo law 1)
    for k in ("CLANKER_REGISTRY", "CLANKER_DATA", "CLANKER_SSH", "FAKE_SSH_HOME", "FAKE_SSH_TMUX",
              "FAKE_AGY_STATE", "CLANKER_PROJECT_ROOTS", "TMUX_TMPDIR"):
        monkeypatch.setenv(k, host.env[k])

    async def main():
        app = web.Application()
        app.router.add_post("/api/session/new", serve.handle_session_new)
        app.router.add_get("/api/projects", serve.handle_projects)
        client = TestClient(TestServer(app))
        await client.start_server()
        post = lambda body: client.post("/api/session/new", json=body)
        try:
            d = await (await client.get("/api/projects")).json()
            assert d["agy_hosts"] == ["gemini"] and [p["name"] for p in d["projects"]] == ["localproj"]
            d = await (await client.get("/api/projects?agent=agy")).json()
            assert [(p["name"], p["host"]) for p in d["projects"]] == [("model4301", "gemini"), ("music-bot", "gemini")]
            assert "error" not in d
            for body, status, want in [
                ({"agent": "agy", "project": "music-bot", "account": "a3"}, 400, "agy has no accounts"),
                ({"agent": "agy", "project": "music-bot", "shell": True}, 400, "choose cc"),
                ({"agent": "agy"}, 400, "choose a project"),
                ({"agent": "agy", "project": "localproj"}, 400, "on no Antigravity host"),
                ({"agent": "agy", "project": "music-bot", "host": "elsewhere"}, 400, "on no Antigravity host"),
                ({"agent": "agy", "project": "music-bot", "name": "-x"}, 400, "invalid session name"),
                ({"agent": "gpt", "project": "music-bot"}, 400, "agent is cc or agy")]:
                r = await post(body)
                assert (r.status, want in (await r.json())["error"]) == (status, True), body
            r = await post({"agent": "agy", "project": "music-bot", "host": "gemini"})
            d = await r.json()
            assert r.status == 200 and (d["session"], d["agent"], d["host"]) == ("music-bot-agy", "agy", "gemini"), d
            assert "agy runs in" in d["message"]
            r = await post({"agent": "agy", "project": "music-bot", "name": "music-bot"})
            assert r.status == 409 and "already exists" in (await r.json())["error"]
            r = await post({"agent": "agy", "project": "music-bot", "name": "review"})
            assert r.status == 200 and (await r.json())["session"] == "review-agy"
            # owner 2026-12-22: a new project from the form, on the host
            r = await post({"agent": "agy", "project": "music-bot", "new_project": True})
            assert r.status == 409 and "already exists on gemini" in (await r.json())["error"]
            r = await post({"agent": "agy", "project": "new idea", "new_project": True, "host": "gemini"})
            d = await r.json()
            assert r.status == 200 and (d["project"], d["session"]) == ("new-idea", "new-idea-agy"), d
        finally:
            await client.close()

    asyncio.run(main())
    paths = host.remote_tmux("list-sessions", "-F", "#{session_name} #{session_path} #{@clanker_slot}").stdout.split("\n")
    want = os.path.join(host.home, "projects", "music-bot")
    new = os.path.join(host.home, "projects", "new-idea")
    assert sorted(p for p in paths if p) == [f"music-bot-agy {want} agy", f"new-idea-agy {new} agy", f"review-agy {want} agy"]
    assert os.path.isdir(os.path.join(new, ".git"))
    for n in ("music-bot-agy", "review-agy", "new-idea-agy"):
        assert host.clanker("close", n, "-y").returncode == 0


def test_agy_at_rest_is_done_or_waiting_by_its_last_answer(tmp_path):
    # owner 2026-11-30: "add done state": an idle agy whose last answer asks something is
    # waiting (the question under the row in ls), else done; `ls need` / `ls done` filter
    h = Host(tmp_path)
    try:
        assert h.clanker("sync", "--host", "gemini", "--apply").returncode == 0
        h.env["FAKE_AGY_REPLY"] = "I found two ways to fix it.\nShould I take the smaller one?\n- (A) patch\n- (B) rewrite"
        assert h.clanker("new", "agy", "model4301", "-d").returncode == 0
        deadline, row = time.time() + 10, None
        while time.time() < deadline:
            row = next((s for s in _ls(h)["sessions"] if s["name"] == "model4301-agy"), None)
            if row and row["state"] != "unknown":
                break
            time.sleep(0.3)
        assert (row["state"], row["detail"]) == ("waiting", "Should I take the smaller one?"), row
        p = h.clanker("ls")
        assert "    ↳ Should I take the smaller one?" in p.stdout and "1 need you (1 waiting)" in p.stdout, p.stdout
        assert [s["name"] for s in json.loads(h.clanker("ls", "need", "--json").stdout)["sessions"]] == ["model4301-agy"]
        assert json.loads(h.clanker("ls", "done", "--json").stdout)["sessions"] == []
        p = h.clanker("ls", "nonsense")
        assert p.returncode == 2 and "is not a slot" in p.stderr
        assert h.clanker("close", "model4301", "-y").returncode == 0      # at rest: /exit, as for done
    finally:
        h.stop()


def test_turns_read_on_the_host_parse():
    out = (f"{agy._MARK}\n{agy._TMARK}\n" + json.dumps({"pane": "%1", "text": "done.", "found": True}) + "\n"
           + json.dumps({"pane": "%2", "text": None, "found": True}) + "\n"
           + json.dumps({"pane": "%3", "text": None, "found": False}) + "\nnot json\n")
    assert agy._parse_turns(out) == {"%1": "done.", "%2": None, "%3": False}
    assert agy._parse(out) == ([], [])                    # the turns section is not state lines


def test_the_lasting_reader_says_what_a_plain_read_says(host, monkeypatch):
    """The dashboard keeps one reader per host: one ssh call for all its reads, each as fresh as a plain one."""
    import remote
    for k in [k for k in os.environ if k.startswith(("TMUX", "CLANKER_SESSION"))]:
        monkeypatch.delenv(k)
    for k in ("CLANKER_REGISTRY", "CLANKER_DATA", "CLANKER_SSH", "FAKE_SSH_HOME", "FAKE_SSH_TMUX", "TMUX_TMPDIR"):
        monkeypatch.setenv(k, host.env[k])
    os.makedirs(os.path.dirname(host.remote_sock()), mode=0o700, exist_ok=True)
    p = host.remote_tmux("new-session", "-d", "-s", "one-agy", "-x", "100", "-y", "10", "echo first answer; exec sleep 600")
    assert p.returncode == 0, p.stderr
    pane = host.remote_tmux("list-panes", "-a", "-F", "#{pane_id}").stdout.strip()
    logs = os.path.join(host.home, ".gemini/antigravity-cli/brain/c1/.system_generated/logs")
    os.makedirs(logs)
    os.makedirs(os.path.join(host.home, ".cache/agy-state"))

    def state(what):
        with open(os.path.join(host.home, ".cache/agy-state/1.json"), "w") as f:
            json.dump({"at": 2e9, "pane": pane, "state": {"agent_state": what, "conversation_id": "c1"}}, f)

    def says(text):
        with open(os.path.join(logs, "transcript.jsonl"), "a") as f:
            f.write(json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": text}) + "\n")
    h = agy.hosts()["gemini"]
    calls = lambda: sum(ln.startswith("user@") for ln in host.calls())        # a call is logged with its line ends

    def same(**want):
        agy._readers = None                                      # the plain way
        plain = agy.read_host(h)
        agy._readers = readers
        n = calls()
        got = agy.read_host(h)
        assert got == plain and calls() == n and got["error"] is None
        assert got["turns"][pane]["text"] == want["text"] and got["states"][0]["state"]["agent_state"] == want["state"]
    state("idle")
    says("one")
    agy.keep_readers(True)
    readers = agy._readers
    n = calls()
    end = time.time() + 10
    while agy.read_host(h)["screens"][pane][0] != "first answer" and time.time() < end:
        time.sleep(0.05)
    assert calls() == n + 1
    same(text="one", state="idle")
    says("two")
    same(text="two", state="idle")                               # what is new is read, though the rest is kept
    state("error")
    time.sleep(0.15)
    same(text="two", state="error")
    same(text="two", state="error")
    os.makedirs(os.path.join(host.home, "projects", "newer"))
    assert "newer" in agy.read_host(h)["projects"]
    r = readers[("gemini", "user")]
    r.proc.kill()                                                # it ended: the plain way, and no second one at once
    r.proc.wait()
    n = calls()
    assert agy.read_host(h)["turns"][pane]["text"] == "two" and calls() == n + 1
    r.tried -= agy.READER_RETRY_SECS
    assert agy.read_host(h)["turns"][pane]["text"] == "two" and readers[("gemini", "user")] is not r
    monkeypatch.setenv("FAKE_SSH_DOWN", "1")
    agy.keep_readers(False)
    assert readers[("gemini", "user")].proc.returncode is not None
    agy.keep_readers(True)
    assert "No route to host" in agy.read_host(h)["error"] and remote.down_since(h)
    n = calls()
    assert "unreachable" in agy.read_host(h)["error"] and calls() == n         # as down as for everybody
    agy.keep_readers(False)


def test_an_ssh_that_was_stopped_is_no_news_of_the_host(host, monkeypatch):
    # 2026-12-24: a restart of the dashboard ended its ssh, the old process marked the host as
    # down, and the new one read that a second later. A client of a master that gets SIGTERM
    # exits 255 without a word (measured, OpenSSH 10); an ssh of its own dies of the signal.
    import remote
    for k in ("CLANKER_REGISTRY", "CLANKER_DATA", "CLANKER_SSH", "FAKE_SSH_HOME", "FAKE_SSH_TMUX"):
        monkeypatch.setenv(k, host.env[k])
    h = remote.hosts()["gemini"]
    for end in ("exit 255", "kill -TERM $$"):
        with pytest.raises(remote.RemoteError, match="stopped"):
            remote.run(h, end)
        assert remote.down_since(h) is None
    monkeypatch.setenv("FAKE_SSH_DOWN", "1")
    with pytest.raises(remote.RemoteError, match="No route to host"):
        remote.run(h, "true")
    assert "No route to host" in remote.down_since(h)[1]


def test_the_forms_the_operator_typed(host):
    # 2026-12-08, from the operator's shell history: `clanker open agy`, `clanker agy new
    # model4301 pentest`, `clanker new agy model pentest` failed; only
    # `clanker new agy model4301 pentest` worked
    assert host.clanker("sync", "--host", "gemini", "--apply").returncode == 0
    p = host.clanker("agy", "new", "model4301", "pentest", "-d", "--json")       # the agent, then the verb
    assert p.returncode == 0, p.stderr
    assert (json.loads(p.stdout)["session"], json.loads(p.stdout)["project"]) == ("pentest-agy", "model4301")
    p = host.clanker("open", "agy", "pentest", "-d", "--json")                   # open with the agent word
    assert p.returncode == 0 and json.loads(p.stdout)["session"] == "pentest-agy", p.stderr
    p = host.clanker("agy", "open", "pentest", "-d", "--json")
    assert p.returncode == 0 and json.loads(p.stdout)["action"] == "attached", p.stderr
    p = host.clanker("new", "agy", "model", "pentest", "-d")                     # a script: exact names,
    assert p.returncode == 2 and "did you mean: model4301?" in p.stderr, p.stderr  # but it is named
    sessions = host.remote_tmux("list-sessions", "-F", "#{session_name}").stdout.split()
    assert sessions == ["pentest-agy"]
    assert host.clanker("close", "pentest", "-y").returncode == 0


# ─── state compaction, rich agy classification & grouped remote attach ──────

def _run_poll_py(home):
    p = subprocess.run([sys.executable, "-c", agy._TURN_PY], capture_output=True, text=True,
                       env=dict(os.environ, HOME=str(home)), timeout=15)
    assert p.returncode == 0, p.stderr
    out = f"{agy._MARK}\n{p.stdout}"
    _panes, states = agy._parse(out)
    turns = agy._parse_turns(out)
    return states, turns, p.stdout


def test_500kib_state_file_compacts_without_truncation(tmp_path):
    st_dir = tmp_path / ".cache" / "agy-state"
    st_dir.mkdir(parents=True)
    # 60 subagents with 9 KiB role prompts each (~540 KiB total), including 2 running & 1 waiting at the end
    subs = [
        {"name": "worker", "type": "impl", "status": "completed", "conversation_id": f"c-{i}",
         "model": "Gemini Test", "role": f"Completed task {i}: " + ("x" * 9000)}
        for i in range(57)
    ] + [
        {"name": "worker", "type": "impl", "status": "running", "conversation_id": "c-r1",
         "role": "Active runner 1: " + ("y" * 9000)},
        {"name": "worker", "type": "impl", "status": "working", "conversation_id": "c-r2",
         "role": "Active runner 2: " + ("z" * 9000)},
        {"name": "worker", "type": "impl", "status": "waiting_for_approval", "conversation_id": "c-w1",
         "role": "Needs approval: " + ("w" * 9000)},
    ]
    raw_rec = {"at": 2000, "pane": "%15", "slot": None, "user": "u",
               "state": {"agent_state": "idle", "conversation_id": "conv-big", "subagents": subs}}
    st_file = st_dir / "15.json"
    st_file.write_text(json.dumps(raw_rec))
    assert st_file.stat().st_size > 500_000

    states, _turns, raw_out = _run_poll_py(tmp_path)
    assert len(states) == 1
    assert len(raw_out) < 12_000
    st = states[0]["state"]
    assert st["running_count"] == 2
    assert st["waiting_count"] == 1
    assert len(st["subagents"]) == 50
    assert all(len(x.get("role", "")) <= 80 for x in st["subagents"])
    # Active (running/waiting) subagents must never be evicted when capping at 50
    statuses = [x["status"] for x in st["subagents"]]
    assert "waiting_for_approval" in statuses and statuses.count("running") == 1 and statuses.count("working") == 1


def test_statusline_write_state_compacts_subagents_without_mutating_caller(tmp_path, monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "agy_statusline_mod", os.path.join(REPO, "scripts", "agy-statusline.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "STATE_DIR", str(tmp_path / "agy-state"))
    monkeypatch.setenv("TMUX_PANE", "%42")

    long_role = "R" * 5000
    subs = [
        {"status": "completed", "type": "research", "conversation_id": f"cid-{i}", "role": f"done-{i} " + long_role}
        for i in range(55)
    ] + [
        {"status": "running", "type": "impl", "conversation_id": "cid-live", "role": "live-task " + long_role},
        {"status": "waiting", "type": "impl", "conversation_id": "cid-wait", "role": "wait-task " + long_role},
    ]
    data = {"agent_state": "idle", "subagents": subs}
    mod.write_state(data, 1234.0)

    # Caller dict and nested list were not mutated
    assert len(data["subagents"]) == 57
    assert len(data["subagents"][0]["role"]) > 1000
    assert "running_count" not in data

    out_file = tmp_path / "agy-state" / "42.json"
    assert out_file.stat().st_size < 12_000
    saved = json.loads(out_file.read_text())
    st = saved["state"]
    assert st["running_count"] == 1 and st["waiting_count"] == 1
    assert len(st["subagents"]) == 50
    assert all(len(x.get("role", "")) <= 120 for x in st["subagents"])
    cids = {x.get("conversation_id") for x in st["subagents"]}
    assert {"cid-live", "cid-wait"} <= cids


def test_subagent_states_idle_running_and_waiting():
    h = {"name": "gemini", "user": "user", "projects": {"p": "/p"}}
    pane = {"session": "p-agy", "pane_id": "%1", "pane_pid": 10, "command": "agy",
            "attached": False, "path": "/p", "created": 100, "tag": "agy", "start": "/p", "project": ""}

    # Idle parent with 2 running subagents → working (substate="subagents", agents=2), NOT done
    st_running = {"at": 200, "pane": "%1", "state": {
        "agent_state": "idle", "conversation_id": "c-run",
        "subagents": [
            {"status": "running", "role": "Track 1 Builder"},
            {"status": "in_progress", "role": "Track 2 Builder"},
            {"status": "completed", "role": "Old Scout"},
        ]}}
    assert agy.classify(pane, st_running) == ("working", True)
    rs, _ = agy.rows(now=210, reads=[{"host": h, "user": "user", "error": None, "projects": {},
                                      "panes": [pane], "states": [st_running], "turns": {}}])
    r = rs[0]
    assert (r["state"], r["substate"], r["agents"]) == ("working", "subagents", 2)
    assert "2 subagents running" in r["detail"] and "Track 1 Builder" in r["detail"]
    assert r["pane_id"] == "%1" and r["conversation_id"] == "c-run"
    assert r["transcript_path"] == "~/.gemini/antigravity-cli/brain/c-run/.system_generated/logs/transcript.jsonl"

    # Idle parent with waiting subagent → decision, takes priority over running subagents
    for wst in ("waiting", "waiting_for_approval", "needs_approval", "blocked"):
        st_wait = {"at": 200, "pane": "%1", "state": {
            "agent_state": "idle", "conversation_id": "c-wait",
            "subagents": [
                {"status": "running", "role": "Runner"},
                {"status": wst, "role": "DB Migrator"},
            ]}}
        assert agy.classify(pane, st_wait) == ("decision", True)
        rs, _ = agy.rows(now=210, reads=[{"host": h, "user": "user", "error": None, "projects": {},
                                          "panes": [pane], "states": [st_wait], "turns": {}}])
        assert (rs[0]["state"], rs[0]["substate"], rs[0]["agents"]) == ("decision", "decision", 1)
        assert rs[0]["detail"] == "subagent waiting: DB Migrator"
        assert rs[0]["waiting_subagents"] == ["DB Migrator"]

    # Idle parent with active background task_count > 0 → working (substate="tasks"), NOT done
    st_task = {"at": 200, "pane": "%1", "state": {
        "agent_state": "idle", "conversation_id": "c-task", "task_count": 2}}
    assert agy.classify(pane, st_task) == ("working", True)
    rs, _ = agy.rows(now=210, reads=[{"host": h, "user": "user", "error": None, "projects": {},
                                      "panes": [pane], "states": [st_task], "turns": {}}])
    assert (rs[0]["state"], rs[0]["substate"], rs[0]["tasks"]) == ("working", "tasks", 2)
    assert rs[0]["detail"] == "2 background tasks running"

    # Once task_count clears to 0/None, idle parent resolves to done
    st_done = {"at": 205, "pane": "%1", "state": {"agent_state": "idle", "conversation_id": "c-task", "task_count": 0}}
    assert agy.classify(pane, st_done) == ("waiting", True)
    rs2, _ = agy.rows(now=210, reads=[{"host": h, "user": "user", "error": None, "projects": {},
                                       "panes": [pane], "states": [st_done], "turns": {"%1": "Audit finished."}}])
    assert (rs2[0]["state"], rs2[0]["tasks"]) == ("done", 0)


def _write_agy_transcript(home, cid, entries):
    tpath = home / ".gemini" / "antigravity-cli" / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    tpath.write_text("".join(json.dumps(e) + "\n" for e in entries))
    return tpath


def _write_agy_state(home, pane_num, state):
    st_dir = home / ".cache" / "agy-state"
    st_dir.mkdir(parents=True, exist_ok=True)
    (st_dir / f"{pane_num}.json").write_text(json.dumps({"at": 200, "pane": f"%{pane_num}", "state": state}))


def _row_from_poll(home, pane_num, session="p-agy"):
    states, turns, _ = _run_poll_py(home)
    h = {"name": "gemini", "user": "user", "projects": {"p": "/p"}}
    pane = {"session": session, "pane_id": f"%{pane_num}", "pane_pid": 10, "command": "agy",
            "attached": False, "path": "/p", "created": 100, "tag": "agy", "start": "/p", "project": ""}
    rs, _ = agy.rows(now=210, reads=[{"host": h, "user": "user", "error": None, "projects": {},
                                      "panes": [pane], "states": states, "turns": turns}])
    return rs[0]


def test_poll_py_tool_confirmation_pending_tool_detail(tmp_path):
    # Real agy encodes tool_calls[].args values as JSON strings (e.g. '"pytest -q"')
    tpath = _write_agy_transcript(tmp_path, "c-confirm", [
        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "run tests"},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [
            {"name": "run_command", "args": {"CommandLine": '"pytest tests/test_agy.py -q"'}},
        ]},
    ])
    _write_agy_state(tmp_path, 5, {
        "agent_state": "tool_use", "tool_confirmation_pending": True, "conversation_id": "c-confirm",
    })
    r = _row_from_poll(tmp_path, 5)
    assert (r["state"], r["substate"]) == ("decision", "decision")
    assert r["detail"] == "run_command: pytest tests/test_agy.py -q"
    assert r["transcript_path"] == str(tpath)

    # Also handles JSON-stringified args dict
    _write_agy_transcript(tmp_path, "c-confirm2", [
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [
            {"name": "edit_file", "args": json.dumps({"Path": "/srv/app/main.py"})},
        ]},
    ])
    _write_agy_state(tmp_path, 6, {
        "agent_state": "working", "tool_confirmation_pending": True, "conversation_id": "c-confirm2",
    })
    r2 = _row_from_poll(tmp_path, 6)
    assert r2["state"] == "decision" and r2["detail"] == "edit_file: /srv/app/main.py"


def test_poll_py_ask_question_tool_call(tmp_path):
    _write_agy_transcript(tmp_path, "c-ask", [
        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "help"},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [
            {"name": "ask_question", "args": {
                "questions": json.dumps([
                    {"question": "Which branch should I push to?"},
                    {"question": "Run migrations too?"},
                ]),
            }},
        ]},
    ])
    _write_agy_state(tmp_path, 7, {"agent_state": "idle", "conversation_id": "c-ask"})
    r = _row_from_poll(tmp_path, 7)
    assert (r["state"], r["substate"]) == ("waiting", "question")
    assert r["detail"] == "Which branch should I push to? (+1 more)"


def test_an_open_question_form_is_a_decision_and_a_running_tool_is_not(tmp_path):
    # agy 1.6.3 with its question form open: agent_state tool_use, no tool_confirmation_pending
    ask = {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [
        {"name": "ask_question", "args": {"questions": json.dumps([{"question": "Red or blue?"}])}}]}
    go = {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "go"}
    _write_agy_transcript(tmp_path, "c-form", [go, ask])
    _write_agy_state(tmp_path, 7, {"agent_state": "tool_use", "conversation_id": "c-form"})
    r = _row_from_poll(tmp_path, 7)
    assert (r["state"], r["substate"], r["detail"]) == ("decision", "decision", "Red or blue?")
    # answered: the tool has its result, the next one runs
    run = {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [
        {"name": "run_command", "args": {"CommandLine": '"pytest -q"'}}]}
    _write_agy_transcript(tmp_path, "c-form", [go, ask, {"source": "MODEL", "type": "GENERIC", "status": "DONE"}])
    assert _row_from_poll(tmp_path, 7)["state"] == "working"
    _write_agy_transcript(tmp_path, "c-form", [go, ask, {"source": "MODEL", "type": "GENERIC", "status": "DONE"}, run])
    r = _row_from_poll(tmp_path, 7)
    assert (r["state"], r["detail"]) == ("working", "")


def test_compact_is_no_message_without_a_reply(tmp_path):
    said = {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "All green."}
    _write_agy_transcript(tmp_path, "c-comp", [said, {
        "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>\n/compact\n</USER_REQUEST>\n<ADDITIONAL_METADATA>"},
        {"source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "# Resuming"}])
    _write_agy_state(tmp_path, 7, {"agent_state": "idle", "conversation_id": "c-comp"})
    r = _row_from_poll(tmp_path, 7)
    assert (r["state"], r["detail"]) == ("done", "All green.")


def test_poll_py_errors_rate_limit_vs_general_and_recovery(tmp_path):
    # Rate limit via SYSTEM ERROR_MESSAGE
    _write_agy_transcript(tmp_path, "c-lim", [
        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "go"},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "ERROR", "error": "429 quota exceeded"},
        {"source": "SYSTEM", "type": "ERROR_MESSAGE", "status": "DONE",
         "content": "API error: 429 rate limit reached"},
    ])
    _write_agy_state(tmp_path, 8, {"agent_state": "error", "conversation_id": "c-lim"})
    r_lim = _row_from_poll(tmp_path, 8)
    assert (r_lim["state"], r_lim["substate"]) == ("limit", "limit")
    assert "429 rate limit reached" in r_lim["detail"]

    # General error via PLANNER_RESPONSE status="ERROR" when agent_state returned to idle
    _write_agy_transcript(tmp_path, "c-err", [
        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "go"},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "ERROR",
         "error": "stream reading error: connection reset by peer"},
    ])
    _write_agy_state(tmp_path, 9, {"agent_state": "idle", "conversation_id": "c-err"})
    r_err = _row_from_poll(tmp_path, 9)
    assert (r_err["state"], r_err["substate"]) == ("error", "error")
    assert "connection reset by peer" in r_err["detail"]

    # Recovered turn: earlier ERROR followed by DONE → done, NOT error!
    _write_agy_transcript(tmp_path, "c-ok", [
        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "go"},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "ERROR", "error": "transient error"},
        {"source": "SYSTEM", "type": "ERROR_MESSAGE", "error": "API error (attempt 1)"},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "All green after retry."},
    ])
    _write_agy_state(tmp_path, 10, {"agent_state": "idle", "conversation_id": "c-ok"})
    r_ok = _row_from_poll(tmp_path, 10)
    assert (r_ok["state"], r_ok["substate"], r_ok["detail"]) == ("done", "", "All green after retry.")


def test_poll_py_canceled_and_trailing_user_input(tmp_path):
    # Canceled turn
    _write_agy_transcript(tmp_path, "c-can", [
        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "go"},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "CANCELED", "thinking": "halfway..."},
    ])
    _write_agy_state(tmp_path, 11, {"agent_state": "idle", "conversation_id": "c-can"})
    r_can = _row_from_poll(tmp_path, 11)
    assert (r_can["state"], r_can["substate"]) == ("waiting", "canceled")
    assert r_can["detail"] == "interrupted: turn canceled"
    assert r_can["turn_unwritten"] is False

    # Trailing USER_INPUT (with SYSTEM_MESSAGE metadata after it) → turn_unwritten=True
    _write_agy_transcript(tmp_path, "c-unw", [
        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "first"},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "First done."},
        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "second question"},
        {"source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": "meta notice"},
    ])
    _write_agy_state(tmp_path, 12, {"agent_state": "idle", "conversation_id": "c-unw"})
    r_unw = _row_from_poll(tmp_path, 12)
    assert r_unw["state"] == "waiting"
    assert r_unw["turn_unwritten"] is True
    assert r_unw["detail"] == "your message has no reply yet"


def test_clanker_web_grouped_sessions_are_filtered_out():
    h = {"name": "gemini", "user": "user", "projects": {"p": "/p"}}
    real_pane = {"session": "p-agy", "pane_id": "%1", "pane_pid": 10, "command": "agy",
                 "attached": False, "path": "/p", "created": 100, "tag": "agy", "start": "/p", "project": ""}
    # In tmux, a grouped session shares the exact same pane_id and command as its target!
    grp_pane = dict(real_pane, session="clanker-web-deadbeef", attached=True, tag="")
    st = {"at": 200, "pane": "%1", "state": {"agent_state": "working", "conversation_id": "c-1"}}
    rs, _ = agy.rows(now=210, reads=[{"host": h, "user": "user", "error": None, "projects": {},
                                      "panes": [real_pane, grp_pane], "states": [st], "turns": {}}])
    assert [r["name"] for r in rs] == ["p-agy"]


def test_attach_argv(tmp_path, monkeypatch):
    reg = tmp_path / "r.yaml"
    reg.write_text("hosts:\n  gemini:\n    address: 192.0.2.132\n    user: dev\n    agent: agy\n")
    monkeypatch.setenv("CLANKER_REGISTRY", str(reg))
    monkeypatch.setenv("CLANKER_DATA", str(tmp_path / "data"))
    plain = agy.attach_argv("gemini", "model4301-agy")
    assert "-t" in plain and plain[-1] == "tmux -u attach-session -t =model4301-agy"


def test_parse_turns_supports_legacy_and_rich_and_both_marker_orders():
    rich = {"pane": "%1", "found": True, "transcript_path": "/t.jsonl", "text": "ok.",
            "status": "DONE", "error_msg": None, "pending_tool": None,
            "ask_question": None, "pending_user": False}
    missing_rich = dict(rich, pane="%2", found=False)
    legacy = {"pane": "%3", "text": "legacy done.", "found": True}
    out = (f"s|:|%1|:|1|:|agy|:|0|:|/p|:|100|:|agy|:|/p|:|\n"
           f"{agy._PMARK}\n/h/projects/a\n"
           f"{agy._MARK}\n100\t" + json.dumps({"at": 100, "pane": "%1", "state": {"agent_state": "idle"}}) + "\n"
           f"{agy._TMARK}\n" + json.dumps(rich) + "\n" + json.dumps(missing_rich) + "\n" + json.dumps(legacy) + "\n")
    panes, states = agy._parse(out)
    assert len(panes) == 1 and len(states) == 1
    assert agy._parse_projects(out) == {"a": "/h/projects/a"}
    parsed_turns = agy._parse_turns(out)
    assert parsed_turns["%1"] == rich
    assert parsed_turns["%2"] is False
    assert parsed_turns["%3"] == "legacy done."


def test_authenticating_and_confirm_fallback_and_tail_boundary(tmp_path):
    h = {"name": "gemini", "user": "user", "projects": {"p": "/p"}}
    pane = {"session": "p-agy", "pane_id": "%1", "pane_pid": 10, "command": "agy",
            "attached": False, "path": "/p", "created": 100, "tag": "agy", "start": "/p", "project": ""}
    # authenticating → decision / authenticating / "sign in required"
    st_auth = {"at": 200, "pane": "%1", "state": {"agent_state": "authenticating"}}
    rs, _ = agy.rows(now=210, reads=[{"host": h, "user": "user", "error": None, "projects": {},
                                      "panes": [pane], "states": [st_auth], "turns": {}}])
    assert (rs[0]["state"], rs[0]["substate"], rs[0]["detail"]) == ("decision", "authenticating", "sign in required")

    # tool_confirmation_pending without transcript → fallback detail
    st_conf = {"at": 200, "pane": "%1", "state": {"agent_state": "working", "tool_confirmation_pending": True}}
    rs, _ = agy.rows(now=210, reads=[{"host": h, "user": "user", "error": None, "projects": {},
                                      "panes": [pane], "states": [st_conf], "turns": {}}])
    assert (rs[0]["state"], rs[0]["substate"], rs[0]["detail"]) == ("decision", "decision", "tool confirmation pending")

    # Transcript > 256 KiB: drops partial first line cleanly and reads newest entry
    big_filler = {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "X" * 50000}
    entries = [big_filler] * 7 + [
        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "wrap up"},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Tail entry parsed cleanly."},
    ]
    tpath = _write_agy_transcript(tmp_path, "c-big", entries)
    assert tpath.stat().st_size > 262144
    _write_agy_state(tmp_path, 20, {"agent_state": "idle", "conversation_id": "c-big"})
    r = _row_from_poll(tmp_path, 20)
    assert (r["state"], r["detail"]) == ("done", "Tail entry parsed cleanly.")


def test_reviewing_state_reads_turn_and_sets_review_substate(tmp_path):
    # 1. reviewing + finished plan -> state="done", substate="review"
    _write_agy_transcript(tmp_path, "c-rev-done", [
        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "draft plan"},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
         "content": "Implementation plan is ready for review."},
    ])
    _write_agy_state(tmp_path, 31, {"agent_state": "reviewing", "conversation_id": "c-rev-done"})
    r1 = _row_from_poll(tmp_path, 31)
    assert (r1["state"], r1["substate"], r1["detail"]) == (
        "done", "review", "Implementation plan is ready for review."
    )

    # 2. reviewing without transcript yet -> state="waiting", substate="review"
    _write_agy_state(tmp_path, 32, {"agent_state": "reviewing", "conversation_id": "c-rev-missing"})
    r2 = _row_from_poll(tmp_path, 32)
    assert (r2["state"], r2["substate"]) == ("waiting", "review")

    # 3. reviewing + explicit NEEDS-YOU or question -> state="waiting", substate="question"
    _write_agy_transcript(tmp_path, "c-rev-ask", [
        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "draft plan"},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
         "content": "NEEDS-YOU: Approve Option 1 or Option 2"},
    ])
    _write_agy_state(tmp_path, 33, {"agent_state": "reviewing", "conversation_id": "c-rev-ask"})
    r3 = _row_from_poll(tmp_path, 33)
    assert (r3["state"], r3["substate"], r3["detail"]) == (
        "waiting", "question", "Approve Option 1 or Option 2"
    )
