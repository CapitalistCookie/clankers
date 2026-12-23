#!/usr/bin/env python3
"""The agy account walk (docs/AGY-ACCOUNTS.md) on two throwaway containers: one is the
work machine, one the device. Real ssh, tmux, sshfs and bubblewrap; a fake agy, no
account, no network beyond this box. Needs docker. Not part of ci/fast.sh.

    python3 -u tests/standin/walk.py [--keep]

Creates and removes only its own containers, network and temp directory.
"""
import http.server
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
TAG = f"agywalk{os.getpid()}"
HOME = "/home/" + "user"         # the containers' user (Dockerfile); in two parts for ci/publint.sh
NET, WORK, DEV, IMG = TAG, TAG + "-work", TAG + "-dev", "clanker-agy-standin"
fails = []


def sh(*a, check=True, **kw):
    p = subprocess.run(a, capture_output=True, text=True, **kw)
    if check and p.returncode:
        sys.exit(f"{' '.join(a)[:200]}: rc {p.returncode}\n{p.stderr[-1500:]}")
    return p.stdout.strip()


def on(c, cmd):
    return sh("docker", "exec", c, "su", "-", "user", "-c", cmd, check=False)


def typed(c, name, text, wait=1.5):
    on(c, f"tmux send-keys -t ={name}: -l '{text}'; tmux send-keys -t ={name}: Enter")
    time.sleep(wait)


def pane(c, name):
    return on(c, f"tmux capture-pane -p -t ={name}: | grep .")


def ck(*words, rc=0, has="", what=""):
    p = subprocess.run([sys.executable, REPO + "/bin/clanker", *words], capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, timeout=120)
    out = p.stdout + p.stderr
    ok(p.returncode == rc and re.search(has, out), what or "clanker " + " ".join(words), f"rc {p.returncode}: {out[-400:]}")
    return out


def ok(cond, what, why=""):
    print(("ok    " if cond else "FAIL  ") + what + ("" if cond else f"\n      {why}"), flush=True)
    if not cond:
        fails.append(what)


def until(cond, what, sec=60):
    end = time.time() + sec
    while time.time() < end:
        if cond():
            return ok(True, what)
        time.sleep(1)
    ok(False, what, f"not within {sec} s")


class Echo(http.server.BaseHTTPRequestHandler):
    same = False

    def do_GET(self):
        b = (b"203.0.113.9" if Echo.same else self.client_address[0].encode())
        self.send_response(200)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def log_message(self, *a):
        pass


def main():
    t0, T = time.time(), tempfile.mkdtemp(prefix="agywalk-")
    sup = log = None
    try:
        sh("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", T + "/key")
        shutil.copy(HERE + "/Dockerfile", T)
        sh("docker", "build", "-q", "-t", IMG, T)
        sh("docker", "network", "create", NET)
        gw = sh("docker", "network", "inspect", "-f", "{{(index .IPAM.Config 0).Gateway}}", NET)
        sh("docker", "run", "-d", "--name", WORK, "--hostname", "workbox", "--network", NET, IMG)
        sh("docker", "run", "-d", "--name", DEV, "--hostname", "macvm", "--network", NET, "--privileged",
           "--device", "/dev/fuse", IMG)
        ip = {c: sh("docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", c) for c in (WORK, DEV)}
        srv = http.server.ThreadingHTTPServer((gw, 0), Echo)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        with open(T + "/registry.yaml", "w") as f:
            f.write("projects: {}\nhosts:\n"
                    f"  work: {{address: {ip[WORK]}, user: user, agent: agy, account: g1}}\n"
                    f"  mac: {{address: {ip[DEV]}, user: user, agent: agy, account: g2, works_on: work}}\n")
        for d in ("data", "run"):
            os.makedirs(f"{T}/{d}", mode=0o700)
        os.environ.update(CLANKER_EGRESS_EVERY="10", CLANKER_REGISTRY=T + "/registry.yaml", CLANKER_DATA=T + "/data", XDG_RUNTIME_DIR=T + "/run",
                          CLANKER_IP_ECHO=f"http://{gw}:{srv.server_port}/",
                          CLANKER_SSH_OPTS=f"-i {T}/key -o IdentitiesOnly=yes -o UserKnownHostsFile={T}/known "
                                           "-o StrictHostKeyChecking=accept-new")
        for c, who in ((WORK, "g1"), (DEV, "g2")):
            on(c, "mkdir -p ~/.local/bin ~/.gemini/antigravity-cli/brain")
            sh("docker", "cp", "-q", HERE + "/fake_agy.py", f"{c}:{HOME}/.local/bin/agy")
            sh("docker", "exec", c, "chown", "user:user", HOME + "/.local/bin/agy")
            on(c, f"echo {who}@example.com > ~/.gemini/antigravity-cli/antigravity-oauth-token; "
                  f"echo id-{who} > ~/.gemini/antigravity-cli/installation_id")
        on(WORK, "mkdir -p ~/projects/demo && cd ~/projects/demo && git init -q . && echo hello > README.md; echo x > /ssd/f")
        sys.path.insert(0, REPO + "/lib")
        import agy_setup
        for h in ("work", "mac"):
            ok(agy_setup.sync_host(h, apply=True, say=lambda t: None) == 0, f"status line installed on {h}")
        log = open(T + "/tunnel.log", "w")
        sup = subprocess.Popen([sys.executable, "-u", REPO + "/bin/clanker", "agy-tunnel", "mac"], stdout=log, stderr=log)
        tlog = lambda: open(T + "/tunnel.log").read()
        until(lambda: "up: mac works on workbox" in tlog(), "the tunnel comes up", 30)

        ck("new", "agy", "demo", rc=2, has="choose an account", what="a new session asks for the account")
        ck("new", "agy", "demo", "g1", "-d", has="agy runs in")
        typed(WORK, "demo-agy", "remember 41")
        ck("open", "demo-agy", "g2", rc=2, has="needs -y", what="a script needs -y to move a session")
        Echo.same = True
        ck("open", "demo-agy", "g2", "-y", "-d", rc=1, has="same public IPv4", what="one public address for both: refused")
        Echo.same = False
        typed(WORK, "demo-agy", "!sleep 4", 1)
        ck("open", "demo-agy", "g2", "-y", "-d", rc=1, has="is working", what="a working session does not move")
        time.sleep(5)
        ck("open", "demo-agy", "g2", "-y", "-d", has="now runs on g2")
        ok(f"g2@example.com · workbox · {HOME}/projects/demo" in pane(DEV, "demo-agy"), "agy on the device sees the work machine",
           pane(DEV, "demo-agy"))
        until(lambda: "2 requests: remember 41 | !sleep 4" in pane(DEV, "demo-agy"), "it starts by reading the work so far", 15)
        id1 = re.search(r"conversation (\S+)", pane(WORK, "demo-agy") or pane(DEV, "demo-agy")).group(1)
        dbs = {c: [x for x in on(c, "ls ~/.gemini/antigravity-cli/conversations").split() if x.endswith(".db")] for c in (WORK, DEV)}
        ok(dbs[DEV] == [id1 + ".db"] and len(dbs[WORK]) == 1 and dbs[WORK] != dbs[DEV], "in a conversation of its own", str(dbs))
        ok("handoff" not in on(DEV, "ls ~/.cache"), "the handoff is on the work machine only")
        typed(DEV, "demo-agy", "!hostname > who.txt; pwd >> who.txt; cat ~/.gemini/antigravity-cli/installation_id >> who.txt")
        ok(on(WORK, "cat ~/projects/demo/who.txt").split() == ["workbox", HOME + "/projects/demo", "id-g1"],
           "its commands run on the work machine", on(WORK, "cat ~/projects/demo/who.txt"))
        typed(DEV, "demo-agy", f"read {HOME}/.gemini/antigravity-cli/installation_id")
        ok("id-g2" in pane(DEV, "demo-agy"), "its own login and installation id stay its own")
        typed(DEV, "demo-agy", "!agy -p hi")
        ok("does not start from a command" in pane(DEV, "demo-agy"), "a command cannot start the work machine's agy")
        ck("new", "agy", "demo", "second", "g2", "-d", has="agy runs in")
        ck("open", "demo-agy", "g1", "-y", "-d", has="now runs on g1")
        until(lambda: "resumed: 2 earlier turns" in pane(WORK, "demo-agy") and "3 requests: !hostname" in pane(WORK, "demo-agy"),
              "back in its own conversation, reading only what is new", 15)
        ck("open", "demo-agy", "g1", "-d", has="runs on g1|demo-agy", what="opening it where it runs changes nothing")
        on(DEV, "mv ~/.clanker-agy/bin/agy ~/agy.x; printf '#!/bin/sh\\n[ \"$1\" = --version ] && echo 9 && exit\\nexit 1\\n' "
                "> ~/.clanker-agy/bin/agy; chmod 755 ~/.clanker-agy/bin/agy")
        ck("open", "demo-agy", "g2", "-y", "-d", rc=1, has="runs again on g1", what="agy fails on the target: back where it was")
        on(DEV, "mv ~/agy.x ~/.clanker-agy/bin/agy")
        ck("open", "demo-agy", "g2", "-y", "-d", has="its own conversation, nothing new to read", what="to g2 with nothing new: no reading")
        ok(on(DEV, "ls ~/.gemini/antigravity-cli/conversations").split().count(id1 + ".db") == 1, "g2 reopened its own conversation")
        typed(DEV, "demo-agy", "the last turn")
        time.sleep(8)
        sh("docker", "pause", DEV)
        ck("ls", "agy", has=r"demo-agy +agy +g2 +away", what="a device that is down: its sessions show as away")
        ck("open", "demo-agy", "g1", "-y", "-d", has="does not answer")
        until(lambda: "1 requests: the last turn" in pane(WORK, "demo-agy"), "continued from the transcript, the last turn too", 15)
        typed(WORK, "demo-agy", "carried on")
        sh("docker", "unpause", DEV)
        until(lambda: "'demo-g2-agy'" in tlog(), "the device is back: its old copy steps aside", 150)
        ck("open", "demo-agy", "g2", "-y", "-d", rc=1, has="open in 'demo-g2-agy'", what="one conversation is never open twice")
        ck("ls", "agy", has=r"demo-agy +agy +g1")
        ck("close", "demo-g2-agy", "-y", has="closed")
        ck("open", "demo-agy", "g2", "-y", "-d", has="now runs on g2")
        until(lambda: "requests: carried on" in pane(DEV, "demo-agy"), "and moves on from there", 15)
        ck("close", "demo-agy", "-y", has="closed")
        on(WORK, "cp ~/.gemini/antigravity-cli/installation_id /tmp/id")
        sh("docker", "exec", DEV, "su", "-", "user", "-c", "cp ~/.gemini/antigravity-cli/installation_id ~/id; "
           "cp ~/.clanker-agy/ct/tmp/id ~/.gemini/antigravity-cli/installation_id")
        ck("new", "agy", "demo", "third", "g2", "-d", rc=1, has="installation id", what="agy state copied from g1: refused")
        on(DEV, "cp ~/id ~/.gemini/antigravity-cli/installation_id")
        Echo.same = True
        until(lambda: "WARNING: mac and work have the same public IPv4" in tlog(), "a public address that changes later raises a warning", 30)
        Echo.same = False
        sup.terminate()
        sup.wait(20)
        sup = None
        p = subprocess.run(["docker", "exec", DEV, "su", "-", "user", "-c",
                            "CLANKER_TUNNEL_WAIT=2 CLANKER_TUNNEL_SOCK=~/.clanker-agy/run/runner.sock ~/.clanker-agy/shim/bash -c 'echo RAN'"],
                           capture_output=True, text=True)
        ok(p.returncode == 255 and "RAN" not in p.stdout, "no tunnel: a command fails, it never runs on the device", p.stdout + p.stderr)
    finally:
        if sup:
            sup.terminate()
        if "--keep" in sys.argv:
            print(f"kept: {WORK} {DEV} {T}")
        else:
            for c in (WORK, DEV):
                sh("docker", "rm", "-f", c, check=False)      # this run's own containers
            sh("docker", "network", "rm", NET, check=False)
            shutil.rmtree(T, ignore_errors=True)              # this run's own temp directory
    print(f"{'FAILED: ' + str(len(fails)) if fails else 'WALK OK'} ({time.time() - t0:.0f} s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
