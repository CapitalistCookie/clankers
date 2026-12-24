"""The measuring box: a dashboard of its own (any checkout) with its own home, data, tmux server and
a fleet of stand-ins for Claude Code. Nothing of it touches the live dashboard, sessions or data.

    with Box(tree, sessions=24) as b: b.url, b.cookie, b.pid, b.say("s01", op="line", text="x"), b.cpu(10)

Wire: `Wire` is a TCP proxy before the server that adds a round-trip time and a line speed and counts the bytes.
"""
import asyncio, json, os, shutil, socket, statistics, subprocess, sys, tempfile, threading, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
TREE = os.path.dirname(os.path.dirname(HERE))
HZ = os.sysconf("SC_CLK_TCK")
ROOT = os.environ.get("PERF_TMP") or tempfile.gettempdir()
WORDS = "the of and session file change test build server page read write value of a list when state frame text a line it is not".split()


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def prose(i, n):
    return " ".join(WORDS[(i * 7 + k * k) % len(WORDS)] for k in range(n))


def write_transcript(path, turns, pad=600):
    """A conversation like a real one: prose with markdown, tool calls with their output, code."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    t0 = time.time() - turns * 60 - 3600
    with open(path, "w") as f:
        def put(i, kind, **k):
            f.write(json.dumps({"type": kind, "uuid": f"{i}-{kind}", "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t0 + i * 60)), **k}) + "\n")
        for i in range(turns):
            put(i, "user", message={"role": "user", "content": f"Question {i}: {prose(i, 14)}?"}, origin={"kind": "human"})
            for j in range(3):
                put(i, "assistant", message={"id": f"m{i}-{j}", "role": "assistant", "stop_reason": "tool_use", "content": [
                    {"type": "tool_use", "id": f"t{i}-{j}", "name": "Bash", "input": {"command": f"grep -n '{prose(i + j, 2)}' lib/*.py | head", "description": prose(j, 6)}}]})
                put(i, "user", message={"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}-{j}", "content": (prose(i * j, 12) + "\n") * 8}]}, toolUseResult={"stdout": "x" * pad})
            put(i, "assistant", message={"id": f"m{i}", "role": "assistant", "stop_reason": "end_turn", "content": [{"type": "text", "text":
                f"**Answer {i}.** {prose(i, 40)}\n\n- `{prose(i, 2)}` {prose(i + 1, 9)}\n- {prose(i + 2, 12)}\n\n" + (f"```python\ndef f{i}(x):\n    return x + {i}\n```\n" if i % 3 == 0 else "") + ("| a | b |\n|---|---|\n| 1 | 2 |\n" if i % 5 == 0 else "")}]})
            put(i, "system", subtype="turn_duration", durationMs=1000)


class Box:
    def __init__(self, tree=TREE, sessions=24, long_turns=2500, env=None, ntfy=0, agy=False, wyc=False):
        self.tree, self.n, self.long_turns, self.extra, self.ntfy = os.path.abspath(tree), sessions, long_turns, env or {}, ntfy
        self.agy, self.wyc = agy, wyc       # an agy host behind a stand-in for ssh; the spectator at /wyc/
        self.names = [f"s{i:02d}" for i in range(1, sessions + 1)]

    def __enter__(self):
        self.dir = d = tempfile.mkdtemp(prefix="pb-", dir=ROOT)
        self.home, self.data = f"{d}/home", f"{d}/data"
        for p in (f"{self.home}/.claude/sessions", f"{self.home}/projects", f"{self.data}/raw", f"{d}/ctl", f"{d}/bin", f"{d}/tmux-{os.getuid()}"):
            os.makedirs(p, mode=0o700)
        self.sock = f"{d}/tmux-{os.getuid()}/default"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLANKER", "CLAUDE", "TMUX", "FAKE_"))}
        self.port = free_port()
        env.update(HOME=self.home, CLANKER_DATA=self.data, CLANKER_REGISTRY=f"{d}/registry.yaml", CLANKER_PROJECT_ROOTS=f"{self.home}/projects",
                   CLANKER_ACCOUNTS_CMD="none", CLANKER_SERVE_PORT=str(self.port), CLANKER_SERVE_HOST="127.0.0.1", TMUX_TMPDIR=d,
                   PERF_BOX=d, TERM="xterm-256color", LANG="C.UTF-8", PYTHONUSERBASE=os.path.expanduser("~/.local"), **self.extra)
        self.env = env
        reg = ["projects:"]
        for n in self.names:
            os.makedirs(f"{self.home}/projects/p-{n}")
            reg += [f"  p-{n}:", "    archetype: tool", f"    path: {self.home}/projects/p-{n}"]
        if self.agy:
            reg += ["hosts:", "  far:", "    address: far.example", "    user: u", "    agent: agy"]
            os.makedirs(f"{d}/far")
            with open(f"{d}/bin/ssh", "w") as f:
                f.write('#!/bin/sh\nwhile :; do case "$1" in -o|-i|-p) shift 2;; -*) shift;; *) break;; esac; done; shift\n'
                        f'export HOME={d}/far TMUX_TMPDIR={d}/far; cd "$HOME"; exec sh -c "$*"\n')
            os.chmod(f"{d}/bin/ssh", 0o755)
            env["CLANKER_SSH"] = f"{d}/bin/ssh"
        if self.wyc and os.path.isdir(os.path.expanduser("~/projects/watchyourclankers")):
            os.symlink(os.path.expanduser("~/projects/watchyourclankers"), f"{self.home}/projects/watchyourclankers")
        open(f"{d}/registry.yaml", "w").write("\n".join(reg) + "\n")
        self.sid = {n: f"{i:08x}-0000-4000-8000-000000000000" for i, n in enumerate(self.names)}
        for i, n in enumerate(self.names):
            write_transcript(self.transcript(n), self.long_turns if i == 0 else 40)
        for i, n in enumerate(self.names):
            self.tmux("new-session", "-d", "-s", n, "-x", "120", "-y", "40", "-c", f"{self.home}/projects/p-{n}",
                      f"exec bash -c 'exec -a claude {sys.executable} -S {HERE}/fakecc.py {n} {self.sid[n]}'")
            if i == 0:
                self.tmux("set-option", "-g", "window-size", "latest")
        end = time.time() + 60
        while len(os.listdir(f"{d}/ctl")) < self.n and time.time() < end:
            time.sleep(0.05)
        if self.ntfy:
            env.update(CLANKER_NTFY_SERVER=f"http://127.0.0.1:{self.ntfy}", CLANKER_NTFY_TOPIC="t")
        self.serve()
        sys.path.insert(0, f"{self.tree}/lib")
        ck = subprocess.run([sys.executable, "-c", "import sys;sys.path.insert(0,'lib');import serve;print(serve._sign_cookie('walker'))"],
                            env=env, capture_output=True, text=True, cwd=self.tree).stdout.strip().splitlines()
        self.cookie = ck[-1]
        return self

    def serve(self):
        t = time.perf_counter()
        self.log = open(f"{self.dir}/serve.log", "a")
        self.srv = subprocess.Popen([sys.executable, "-u", f"{self.tree}/lib/serve.py"], env=self.env, stdout=self.log, stderr=self.log, cwd=self.tree)
        self.pid, self.url = self.srv.pid, f"http://127.0.0.1:{self.port}"
        while True:
            try:
                socket.create_connection(("127.0.0.1", self.port), 0.2).close()
                urllib.request.urlopen(self.url + "/healthz", timeout=2).read()
                break
            except OSError:
                if self.srv.poll() is not None or time.perf_counter() - t > 60:
                    raise SystemExit(open(f"{self.dir}/serve.log").read()[-2000:])
                time.sleep(0.003)
        self.healthy_ms = (time.perf_counter() - t) * 1000

    def stop_server(self):
        self.srv.terminate()
        self.srv.wait(15)

    def __exit__(self, *a):
        self.stop_server()
        subprocess.run(["tmux", "-S", self.sock, "kill-server"], capture_output=True)
        shutil.rmtree(self.dir, ignore_errors=True)

    def transcript(self, n):
        cwd = f"{self.home}/projects/p-{n}"
        return f"{self.home}/.claude/projects/{''.join(c if c.isalnum() else '-' for c in cwd)}/{self.sid[n]}.jsonl"

    def tmux(self, *a):
        return subprocess.run(["tmux", "-S", self.sock, *a], env=self.env, capture_output=True, text=True)

    def say(self, n, **o):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        s.sendto(json.dumps(o).encode(), f"{self.dir}/ctl/{n}")
        s.close()

    def get(self, path, enc="gzip"):
        r = urllib.request.Request(self.url + path, headers={"Cookie": f"clanker_session={self.cookie}", "Accept-Encoding": enc})
        with urllib.request.urlopen(r, timeout=60) as x:
            return x.read(), x.headers

    def cpu(self, secs, during=None):
        """{self, kids, tmux: % of a core; forks: children a minute; rss: MB} of the server over `secs`."""
        tm = int(self.tmux("display", "-p", "#{pid}").stdout)
        a, x, t = _stat(self.pid), _stat(tm), time.time()
        seen = set()
        while time.time() - t < secs:
            for tid in os.listdir(f"/proc/{self.pid}/task"):
                try:
                    seen.update(open(f"/proc/{self.pid}/task/{tid}/children").read().split())
                except OSError:
                    pass
            time.sleep(0.004)
        b, y, dt = _stat(self.pid), _stat(tm), time.time() - t
        rss = next(int(l.split()[1]) for l in open(f"/proc/{self.pid}/status") if l.startswith("VmRSS")) / 1024
        return {"self": round(100 * (b[0] - a[0]) / dt, 2), "kids": round(100 * (b[1] - a[1]) / dt, 2), "tmux": round(100 * (y[0] - x[0]) / dt, 2),
                "forks_min": round(60 * len(seen) / dt), "rss": round(rss)}


def _stat(pid):
    f = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()
    return (int(f[11]) + int(f[12])) / HZ, (int(f[13]) + int(f[14])) / HZ


class Wire:
    """A line with a round-trip time (s) and a speed (bit/s; 0 = no limit), in its own thread."""

    def __init__(self, port, rtt=0.0, bps=0):
        self.to, self.rtt, self.bps, self.down, self.up, self.conns = port, rtt, bps, 0, 0, 0
        self.port = free_port()

    def __enter__(self):
        self.loop = asyncio.new_event_loop()
        ready = threading.Event()

        async def main():
            self.srv = await asyncio.start_server(self._conn, "127.0.0.1", self.port)
            ready.set()
        def run():
            asyncio.set_event_loop(self.loop)
            self.loop.create_task(main())
            self.loop.run_forever()
        self.th = threading.Thread(target=run, daemon=True)
        self.th.start()
        ready.wait(5)
        self.busy = {"down": 0.0, "up": 0.0}
        return self

    def __exit__(self, *a):
        self.loop.call_soon_threadsafe(self.loop.stop)

    async def _conn(self, r, w):
        self.conns += 1
        await asyncio.sleep(self.rtt)                       # the TCP handshake
        try:
            r2, w2 = await asyncio.open_connection("127.0.0.1", self.to)
        except OSError:
            w.close()
            return
        await asyncio.gather(self._pump(r, w2, "up"), self._pump(r2, w, "down"), return_exceptions=True)
        for x in (w, w2):
            x.close()

    async def _pump(self, r, w, way):
        q = asyncio.Queue()

        async def out():
            while True:
                at, data = await q.get()
                d = at - time.monotonic()
                if d > 0:
                    await asyncio.sleep(d)
                if not data:
                    if w.can_write_eof():
                        w.write_eof()
                    return
                w.write(data)
                await w.drain()
        t = asyncio.ensure_future(out())
        while True:
            data = await r.read(1460 if self.bps else 65536)
            setattr(self, way, getattr(self, way) + len(data))
            now = time.monotonic()
            if self.bps:                                    # all connections share the line
                self.busy[way] = max(now, self.busy[way]) + len(data) * 8 / self.bps
                now = self.busy[way]
            q.put_nowait((now + self.rtt / 2, data))
            if not data:
                break
        await t


def med(xs):
    return round(statistics.median(xs), 1) if xs else None
