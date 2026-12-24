"""The dashboard server without a browser: rest, start, memory, pings.

    python3 scripts/perf/server.py [rest] [start] [ping] [list] [--tree DIR]

rest   nobody is connected, 24 sessions, 4 of them work (a tool call every 2 s each, as on the
       real box), one agy host, the spectator mounted: CPU, processes, memory over 60 s
start  from exec to a 200 of /healthz, and the CPU for it
list   one page watches the session list (a socket; for a checkout without it, the page's poll every 5 s): from a
       changed registry record to the page's bytes, and CPU, processes and bytes while nothing changes / 4 work
ping   from the end of a turn in the transcript to the POST that reaches the ntfy server
"""
import argparse, http.server
from box import *


def row(name, value, unit="", note=""):
    print(f"{name:58} {value:>9} {unit:6} {note}", flush=True)


def rest(tree):
    with Box(tree, agy=True, wyc=True) as b:
        time.sleep(12)
        stop = threading.Event()

        def work():
            i = 0
            while not stop.wait(0.5):
                i += 1
                b.say(b.names[4 + i % 4], op="tool", text=f"make part {i}")
        for n in b.names[4:8]:
            b.say(n, op="status", v="busy")
        threading.Thread(target=work, daemon=True).start()
        time.sleep(4)
        c = b.cpu(60)
        stop.set()
        row("rest: server CPU", c["self"], "%core", f"load {os.getloadavg()[0]:.0f}")
        row("rest: CPU of the processes it starts", c["kids"], "%core")
        row("rest: processes started", c["forks_min"], "/min")
        row("rest: memory", c["rss"], "MB")


def start(tree):
    with Box(tree, sessions=6, wyc=True) as b:
        ms, cpu = [], []
        for _ in range(11):
            b.stop_server()
            b.serve()
            ms.append(b.healthy_ms)
            cpu.append(_stat_ms(b.pid))
        row("start: exec to healthy", med(ms), "ms")
        row("start: CPU until healthy", med(cpu), "ms")


def _stat_ms(pid):
    return sum(int(x) for x in open(f"/proc/{pid}/schedstat").read().split()[:1]) / 1e6


def ping(tree, runs=15):
    got = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            t = time.time()
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
            got.append((t, body))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    with Box(tree, sessions=8, ntfy=srv.server_port) as b:
        time.sleep(6)
        lat, dia, mute = [], [], []
        for i in range(runs):
            n = b.names[1 + i % 6]
            b.say(n, op="user", text=f"do {i}")
            b.say(n, op="status", v="busy")
            time.sleep(3.2 + (i * 0.73) % 3)
            t0 = time.time()
            b.say(n, op="turn", text=f"Finished piece {i}.")
            b.say(n, op="status", v="idle")
            while time.time() - t0 < 30 and not any(f"piece {i}." in x[1] for x in got):
                time.sleep(0.01)
            hit = [x[0] for x in got if f"piece {i}." in x[1]]
            lat.append(((hit or [t0 + 99])[0] - t0) * 1000)
        for i in range(runs):                    # a permission dialog; every third says nothing in the transcript
            n, k, quiet = b.names[7], len(got), i % 3 == 2
            time.sleep(3.2 + (i * 0.73) % 3)
            t0 = time.time()
            if not quiet:
                b.say(n, op="tool", text=f"deploy {i}")
            b.say(n, op="status", v="waiting")
            while time.time() - t0 < 30 and len(got) == k:
                time.sleep(0.01)
            (mute if quiet else dia).append((time.time() - t0) * 1000)
            b.say(n, op="result")
            b.say(n, op="status", v="busy")
        row("ping: end of a turn to the ntfy server", med(lat), "ms", f"worst {max(lat):.0f}, {sum(x > 90000 for x in lat)} lost")
        row("ping: a dialog opens to the ntfy server", med(dia), "ms", f"worst {max(dia):.0f}")
        row("ping: the same, and the transcript never says what it asks", med(mute), "ms", f"worst {max(mute):.0f}")
        print("  each dialog:", *(round(x) for x in dia))
        row("ping: twice for one turn or dialog", len(got) - len(lat) - len(dia) - len(mute))


def list_(tree):
    import aiohttp
    with Box(tree) as b:
        got, bytes_, stop = {}, [0], threading.Event()

        async def page():
            async with aiohttp.ClientSession(cookies={"clanker_session": b.cookie}, cookie_jar=aiohttp.CookieJar(unsafe=True)) as s:
                try:
                    async with s.ws_connect(b.url + "/ws/sessions", origin=b.url) as ws:
                        while not stop.is_set():
                            try:
                                m = await ws.receive(0.5)
                            except asyncio.TimeoutError:
                                continue
                            bytes_[0] += len(m.data)
                            f = json.loads(m.data)
                            for k, c in {**f.get("all", {}), **f.get("set", {})}.items():
                                if "state" in c:
                                    got[k] = (time.time(), c["state"])
                        return
                except aiohttp.WSServerHandshakeError:
                    pass
                while not stop.is_set():
                    async with s.get(b.url + "/api/status") as r:
                        raw = await r.read()
                    bytes_[0] += int(r.headers.get("Content-Length") or len(raw))
                    for c in json.loads(raw)["sessions"]:
                        if got.get(c["session"], (0, None))[1] != c["state"]:
                            got[c["session"]] = (time.time(), c["state"])
                    for _ in range(50):
                        await asyncio.sleep(0.1 if not stop.is_set() else 0)
        th = threading.Thread(target=lambda: asyncio.run(page()), daemon=True)
        th.start()
        time.sleep(6)
        lat, state = [], "busy"
        for i in range(13):
            t0 = time.time()
            if state == "idle":
                b.say("s05", op="turn", text=f"Done with {i}.")
            b.say("s05", op="status", v=state)
            while time.time() - t0 < 20 and not (got["s05"][0] > t0 and (got["s05"][1] == "working") == (state == "busy")):
                time.sleep(0.001)
            lat.append((got["s05"][0] - t0) * 1000)
            state = "idle" if state == "busy" else "busy"
            time.sleep(0.4 + 0.37 * (i % 7))
        row("list: a changed state to the page's bytes", med(lat), "ms", f"worst {max(lat):.0f}")
        time.sleep(3)
        for what in ("nothing changes", "4 sessions work"):
            if what != "nothing changes":
                for n in b.names[4:8]:
                    b.say(n, op="status", v="busy")
                    b.say(n, op="flood", hz=2)
            n0 = bytes_[0]
            c = b.cpu(20)
            row(f"list, {what}: server CPU", round(c["self"] + c["kids"], 2), "%core", f"self {c['self']}, tmux {c['tmux']}, processes a minute {c['forks_min']}, {(bytes_[0] - n0) * 3 / 1024:.1f} KB/min")
        stop.set()
        th.join(3)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("what", nargs="*")
    ap.add_argument("--tree", default=TREE)
    a = ap.parse_args()
    print(f"# {os.path.basename(os.path.abspath(a.tree))}, load {os.getloadavg()[0]:.0f}")
    for w in a.what or ["start", "ping", "rest"]:
        {"rest": rest, "start": start, "ping": ping, "list": list_}[w](a.tree)
