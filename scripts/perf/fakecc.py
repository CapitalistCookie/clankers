"""A stand-in for Claude Code in a pane of the measuring box (box.py): it draws a screen with a
message box, echoes keys, keeps its registry record and its transcript, and takes orders on a
datagram socket: {"op": "line"|"status"|"turn"|"flood"|"quit", ...}. Usage: fakecc.py NAME SID"""
import json, os, select, socket, subprocess, sys, termios, time, tty

name, sid = sys.argv[1:3]
box = os.environ["PERF_BOX"]
cfg = os.path.join(os.environ["HOME"], ".claude")
cwd = os.getcwd()
rec_path = f"{cfg}/sessions/{os.getpid()}.json"
transcript = f"{cfg}/projects/{''.join(c if c.isalnum() else '-' for c in cwd)}/{sid}.jsonl"
ref = subprocess.run(["tmux", "display", "-p", "-t", os.environ["TMUX_PANE"], "#{session_name}:#{window_id}.#{pane_id}"],
                     capture_output=True, text=True).stdout.strip()
start = open(f"/proc/{os.getpid()}/stat").read().rsplit(")", 1)[1].split()[19]
rec = {"pid": os.getpid(), "procStart": start, "sessionId": sid, "cwd": cwd, "tmux": ref, "name": name, "kind": "interactive",
       "entrypoint": "cli", "status": "idle", "statusUpdatedAt": int(time.time() * 1000), "version": "2.1.322"}


def save():
    with open(rec_path + ".tmp", "w") as f:
        json.dump(rec, f)
    os.replace(rec_path + ".tmp", rec_path)


def entry(kind, **k):
    with open(transcript, "a") as f:
        f.write(json.dumps({"type": kind, "uuid": os.urandom(8).hex(), "sessionId": sid, "cwd": cwd,
                            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + ".%03dZ" % (time.time() % 1 * 1000), **k}) + "\n")


save()
body, typed, n, spin = [f"\x1b[38;5;{100 + i}m⏺\x1b[39m Step {i}: read \x1b[1mlib/part_{i}.py\x1b[22m and changed {i * 3} lines of it" for i in range(30)], "", 0, 0
old = termios.tcgetattr(0)
tty.setraw(0)
out = sys.stdout


def draw(first=False):
    rows = os.get_terminal_size()
    w, h = rows.columns, rows.lines
    lines = body[-(h - 5):]
    s = ["\x1b[?2026h"] + (["\x1b[?1049h\x1b[2J"] if first else [])
    s += [f"\x1b[{i + 1};1H{ln}\x1b[K" for i, ln in enumerate(lines)]
    s += [f"\x1b[{h - 3};1H\x1b[2m{'─' * w}\x1b[22m", f"\x1b[{h - 2};1H❯ {typed}\x1b[K", f"\x1b[{h - 1};1H\x1b[2m{'─' * w}\x1b[22m",
          f"\x1b[{h};1HOpus 5.6 | {name} | ctx:41% | 5h:12% | 7d:30%\x1b[K", f"\x1b[{h - 2};{3 + len(typed)}H", "\x1b[?2026l"]
    out.write("".join(s))
    out.flush()


draw(True)
sk = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
sk.bind(f"{box}/ctl/{name}")
flood = 0.0
while True:
    r, _, _ = select.select([0, sk], [], [], (1 / flood) if flood else None)
    if not r:
        n += 1
        body.append(f"\x1b[38;5;{n % 200 + 20}m⏺\x1b[39m Line {n} of the stream MARK{n}@{time.time() * 1000:.0f} \x1b[2mand what it says\x1b[22m")
        draw()
    if 0 in r:
        b = os.read(0, 65536).decode("utf-8", "replace").replace("\x1b[200~", "").replace("\x1b[201~", "")
        for ch in b:
            if ch == "\r":
                if typed:
                    entry("user", message={"role": "user", "content": typed}, origin={"kind": "human"})
                    body.append("❯ " + typed)
                typed = ""
            elif ch in "\x7f\b":
                typed = typed[:-1]
            elif ch >= " ":
                typed += ch
        draw()
    if sk in r:
        o = json.loads(sk.recv(65536))
        if o["op"] == "line":
            body.append(o["text"])
            draw()
        elif o["op"] == "status":
            rec.update(status=o["v"], statusUpdatedAt=int(time.time() * 1000))
            save()
        elif o["op"] == "user":
            entry("user", message={"role": "user", "content": o["text"]}, origin={"kind": "human"})
        elif o["op"] == "turn":
            mid = "msg_" + os.urandom(8).hex()
            entry("assistant", message={"id": mid, "role": "assistant", "model": "claude-opus-5-6", "stop_reason": "end_turn",
                                        "content": [{"type": "text", "text": o["text"]}], "usage": {"input_tokens": 1, "output_tokens": 9}})
            entry("system", subtype="turn_duration", durationMs=5)
        elif o["op"] == "tool":
            entry("assistant", message={"id": "msg_" + os.urandom(8).hex(), "role": "assistant", "stop_reason": "tool_use",
                                        "content": [{"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": o["text"]}}]})
        elif o["op"] == "result":
            entry("user", message={"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}]})
        elif o["op"] == "flood":
            flood = o["hz"]
        elif o["op"] == "quit":
            break
termios.tcsetattr(0, termios.TCSANOW, old)
