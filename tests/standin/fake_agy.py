#!/usr/bin/python3
"""A fake agy for the device stand-in (docs/AGY-ACCOUNTS.md): no network, no account.

It keeps what matters to clanker the way agy 1.6.1 does: one SQLite file per
conversation (WAL, a `steps` table), the transcript under brain/, the statusLine
command run with `sh -c` on every state change, commands run as `bash -c` on their own
pty. Typed lines: `!cmd` runs a command, `read P`, `write P TEXT`, `who`, `/exit`;
anything else is a turn that is remembered and answered. `-i TEXT` is the first one; a
file it names under handoff/ is read, and the answer says what it holds.
"""
import json
import os
import pty
import re
import socket
import sqlite3
import subprocess
import sys
import time
import uuid

S = os.path.expanduser("~/.gemini/antigravity-cli")
if "--version" in sys.argv:
    print("0.0.0-fake")
    sys.exit(0)
if not os.environ.get("FAKE_AGY_INNER"):      # tmux names a pane by its program's argv[0]
    # PYTHONHOME: with argv[0] "agy", python would look for its library beside ~/.local/bin/agy
    os.environ.update(FAKE_AGY_INNER="1", PYTHONHOME="/usr")
    os.execv("/usr/bin/python3", ["agy", os.path.abspath(__file__)] + sys.argv[1:])
os.environ.pop("PYTHONHOME", None)
os.environ.pop("FAKE_AGY_INNER", None)
try:
    who = open(S + "/antigravity-oauth-token").read().strip()
except OSError:
    who = None
cid = first = None
for i, a in enumerate(sys.argv):
    if a == "-i":
        first = sys.argv[i + 1]
    if a in ("--conversation", "--resume", "-r"):
        cid = sys.argv[i + 1]
fresh = cid is None
cid = cid or str(uuid.uuid4())
os.makedirs(S + "/conversations", exist_ok=True)
path = f"{S}/conversations/{cid}.db"
if not fresh and not os.path.exists(path):
    sys.exit(f"Error: conversation {cid} not found")
db = sqlite3.connect(path)
db.execute("pragma journal_mode=wal")
db.execute("create table if not exists steps (idx integer primary key, step_type integer not null default 0, "
           "status integer not null default 0, step_payload blob)")
logs = f"{S}/brain/{cid}/.system_generated/logs"
os.makedirs(logs, exist_ok=True)


def status(state):
    try:
        cmd = json.load(open(S + "/settings.json"))["statusLine"]["command"]
    except (OSError, ValueError, KeyError):
        return
    d = {"agent_state": state, "conversation_id": cid, "cwd": os.getcwd(), "email": who, "plan_tier": "Ultra",
         "model": {"id": "fake", "display_name": "Fake"}, "context_window": {"used_percentage": 3},
         "quota": {"gemini-weekly": {"remaining_fraction": 0.9}}, "terminal_width": 120}
    subprocess.run(["sh", "-c", cmd], input=json.dumps(d).encode(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def step(kind, text):
    n = db.execute("select coalesce(max(idx),-1)+1 from steps").fetchone()[0]
    db.execute("insert into steps values (?,?,3,?)", (n, 1 if kind == "USER_INPUT" else 2, text.encode()))
    db.commit()
    for name in ("transcript.jsonl", "transcript_full.jsonl"):
        with open(f"{logs}/{name}", "a") as f:
            f.write(json.dumps({"step_index": n, "source": "USER_EXPLICIT" if kind == "USER_INPUT" else "MODEL",
                                "type": kind, "status": "DONE", "content": text,
                                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}) + "\n")


def command(c):
    m, s = pty.openpty()
    p = subprocess.Popen(["bash", "-c", c], stdin=s, stdout=s, stderr=s, start_new_session=True)
    os.close(s)
    out = b""
    while True:
        try:
            b = os.read(m, 65536)
        except OSError:
            break
        if not b:
            break
        out += b
    return out.decode(errors="replace").replace("\r\n", "\n").strip() + f" [rc {p.wait()}]"


print(f"fake agy · {who or 'NOT SIGNED IN'} · {socket.gethostname()} · {os.getcwd()} · conversation {cid}", flush=True)
past = [x[0].decode() for x in db.execute("select step_payload from steps where step_type=1 order by idx")]
if past:
    print(f"resumed: {len(past)} earlier turns, the last: {past[-1]}", flush=True)
status("idle" if who else "authenticating")
while True:
    try:
        ln, first = (first or input()).strip(), None
    except (EOFError, KeyboardInterrupt):
        if sys.stdin.isatty():
            continue
        break
    if ln == "/exit":
        break
    if not ln:
        continue
    status("working")
    step("USER_INPUT", ln)
    w = ln.split(" ", 2)
    try:
        hand = re.search(r"/\S+/handoff/\S+\.md", ln)
        if hand:
            doc = open(hand.group()).read()
            asks = re.findall(r"### I asked\n(.*)", doc)
            ans = f"read the handoff: {len(asks)} requests: {' | '.join(asks)}" + (" CARRY ON" if "carry on" in ln else "")
        elif ln[0] == "!":
            ans = command(ln[1:])
        elif w[0] == "read":
            ans = open(w[1]).read().strip()
        elif w[0] == "write":
            open(w[1], "w").write(w[2] + "\n")
            ans = "written"
        else:
            ans = f"turn {db.execute('select count(*) from steps where step_type=1').fetchone()[0]} heard: {ln}"
    except OSError as e:
        ans = f"{type(e).__name__}: {e}"
    step("PLANNER_RESPONSE", ans)
    print(ans, flush=True)
    status("idle")
db.close()
