"""The pings of agy sessions: the same ledger and the same rule as Claude Code's.

  feed(st, rec)     one record of an agy transcript -> the turns it shows as finished
                    (lib/turnwatch.py feed; the same turn, so its decide() judges both)
  Watcher.read()    what is new in the transcripts, over one ssh call for each host, which
                    waits on the host until there is something (blocking: run it in a thread)
  Watcher.judge()   decide and commit

agy writes each turn to its transcript, as Claude Code does: a PLANNER_RESPONSE without a
tool call ends a turn, a USER_INPUT is the operator, a SYSTEM_MESSAGE is a wake: a background
task ended (sender <conversation>/task-N) or a subagent reports (sender <conversation>). It
has no line that confirms the end: agy's own state (idle) does.
"""
import json
import re
import zlib

import agyhost
import ccpings
import remote
import turns
import turnwatch

PREFIX = "agy://"                  # of a reader's path in the ledger: agy://<host>/<conversation>
WAIT_SECS = 8                      # one call waits this long for news: a new session is seen within it
SETTLE_WAIT_SECS = 2               # the same while a turn waits for its verdict
AT_REST = ("done", "waiting", "limit", "error")

# Runs on the host. argv: {"items": {conversation: byte offset | [offset, kind] | null}, "wait": s, "first": bytes,
# optional "open_turn": bool, optional "states": {pane_or_cid: mtime_ns}}.
_FOLLOW_PY = r"""
import json, os, select, sys, time
H = os.path.expanduser("~")
req = json.loads(sys.argv[1])
CUT = {"USER_INPUT": 400, "GENERIC": 200, "SYSTEM_MESSAGE": 900, "ERROR_MESSAGE": 600}
IN_MASK = 0xFCB


def find(cid):
    rel = H + "/.gemini/antigravity-cli/brain/" + cid + "/.system_generated/logs/transcript"
    for base in (rel, H + "/.clanker-agy/ct" + rel):
        for suffix, kind in ((".jsonl", "compact"), ("_full.jsonl", "full")):
            p = base + suffix
            if os.path.isfile(p):
                return p, kind
    return None, None


def watch_dirs(cids):
    dirs = []
    for sd in (H + "/.cache/agy-state", H + "/.clanker-agy/ct" + H + "/.cache/agy-state", H + "/.cache"):
        if os.path.isdir(sd):
            dirs.append(sd)
    for cid in cids:
        rel = H + "/.gemini/antigravity-cli/brain/" + cid + "/.system_generated/logs"
        for d in (rel, H + "/.clanker-agy/ct" + rel):
            cur = d
            while cur and cur != "/" and not os.path.isdir(cur):
                cur = os.path.dirname(cur)
            if cur and os.path.isdir(cur):
                dirs.append(cur)
    return dirs


def state_sigs():
    sigs = {}
    for sd in (H + "/.cache/agy-state", H + "/.clanker-agy/ct" + H + "/.cache/agy-state"):
        try:
            names = os.listdir(sd)
        except OSError:
            continue
        for n in names:
            if n.endswith(".json") and not n.startswith("."):
                try:
                    sigs[n[:-5]] = os.stat(sd + "/" + n).st_mtime_ns
                except OSError:
                    pass
    return sigs


def init_inotify():
    try:
        import ctypes
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        init1 = libc.inotify_init1
        init1.argtypes, init1.restype = [ctypes.c_int], ctypes.c_int
        add_w = libc.inotify_add_watch
        add_w.argtypes, add_w.restype = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32], ctypes.c_int
        fd = init1(os.O_NONBLOCK | os.O_CLOEXEC)
        return (fd, add_w) if fd >= 0 else (None, None)
    except Exception:
        return None, None


def short(d):
    typ = d.get("type")
    if typ not in CUT and typ != "PLANNER_RESPONSE":
        return None
    c = str(d.get("content") or "")
    r = {"i": d.get("step_index"), "y": typ, "x": d.get("status"), "t": d.get("created_at"),
         "c": c[:CUT[typ]] if typ in CUT else c[-20000:]}
    if d.get("error"):
        r["e"] = str(d["error"])[:600]
    if d.get("tool_calls"):
        r["n"] = [str(t.get("name")) for t in d["tool_calls"] if isinstance(t, dict)]
    return r


def news(p, pkind, val):
    pos, kind = (val[0], val[1] if len(val) > 1 else None) if isinstance(val, list) else (val, None)
    if kind is not None and kind != pkind:
        pos = None
    size = os.path.getsize(p)
    if pos is None or pos > size:
        pos = max(0, size - req["first"])
        cut = pos > 0
    else:
        cut = False
    if pos == size:
        return None
    with open(p, "rb") as f:
        f.seek(pos)
        if cut:
            f.readline()
            pos = f.tell()
        raw = f.read(32 * 1024 * 1024)
    n = raw.rfind(b"\n") + 1
    rows = []
    for ln in raw[:n].split(b"\n"):
        try:
            r = short(json.loads(ln)) if ln else None
        except (ValueError, AttributeError):
            r = None
        if r:
            rows.append(r)
    return {"pos": pos + n, "kind": pkind, "rows": rows} if n else None


want_meta = "open_turn" in req or "states" in req
wake_state = bool(req.get("open_turn") or ("states" in req and req["states"] is not None))
base_states = req["states"] if isinstance(req.get("states"), dict) else state_sigs()
cur_states, state_changed = base_states, False
ifd, add_w = init_inotify() if req.get("wait", 0) > 0 else (None, None)
watched = set()
end, out = time.time() + req["wait"], {}
try:
    while True:
        for cid, val in req["items"].items():
            try:
                p, pkind = find(cid)
                got = news(p, pkind, val) if p else None
            except OSError:
                got = None
            if got:
                out[cid] = got
        if want_meta:
            cur_states = state_sigs()
            state_changed = wake_state and (cur_states != base_states)
        if out or state_changed or time.time() >= end:
            break
        if ifd is not None:
            for d in watch_dirs(req["items"]):
                if d not in watched:
                    if add_w(ifd, d.encode("utf-8", "surrogateescape"), IN_MASK) >= 0:
                        watched.add(d)
            rem = max(0.0, end - time.time())
            if rem <= 0:
                break
            if select.select([ifd], [], [], min(rem, 1.0))[0]:
                while True:
                    try:
                        if not os.read(ifd, 65536):
                            break
                    except OSError:
                        break
        else:
            time.sleep(min(0.25, max(0.0, end - time.time())))
finally:
    if ifd is not None:
        try:
            os.close(ifd)
        except OSError:
            pass
if want_meta:
    out["_states"] = cur_states
    if state_changed:
        out["_state_changed"] = True
print(json.dumps(out))
"""
_SENDER = re.compile(r"sender=(\S+) priority=MESSAGE_PRIORITY_(\w+)")


def new_state(path):
    return dict(turnwatch.new_state(path, None), step=0, ends=[], kind=None)


def feed(st, r, cid):
    """Take one record (short() above); return the turns it shows as finished (0 or 1)."""
    typ, status, text = r.get("y"), r.get("x"), r.get("c") or ""
    t, out = turnwatch.when({"timestamp": r.get("t")}) or 0.0, []
    st["step"] = r.get("i") or st["step"]
    key = f"{cid}:{r.get('i')}:{r.get('t')}"
    if typ == "USER_INPUT":
        said = text.replace("<USER_REQUEST>", "").strip()
        if said.split()[:1] == ["/compact"]:
            return out                           # agy's own command: no turn comes of it
        if st["end"]:
            out.append(turnwatch._finish(st, "human"))
        st["by"] = "human"
        st["human"], st["human_t"], st["asked"] = True, t or st["human_t"], []
    elif typ == "SYSTEM_MESSAGE":
        m = _SENDER.search(text)
        if not m or m.group(1) == "system" or m.group(2) != "HIGH":
            return out                           # a notice: it starts nothing
        why = "task" if "/task-" in m.group(1) else "peer"
        if st["end"]:
            out.append(turnwatch._finish(st, why))
        st["by"] = st["by"] or why
    elif status == "CANCELED":
        # the operator stopped it with their own hand: nothing to tell them
        out.append({"key": key, "t": t, "text": "", "err": None, "agents": 0, "by": "interrupt", "human": False,
                    "next": None})
        st.update(end=None, by=None, human=False, said="", last_id=None)
    elif typ == "ERROR_MESSAGE" or status == "ERROR" and typ == "PLANNER_RESPONSE":
        msg = r.get("e") or text or "agent error"
        st["end"] = {"key": key, "t": t, "text": msg, "agents": 0,
                     "err": "limit" if turns.LIMIT_RX.search(msg) else "error"}
    elif typ == "PLANNER_RESPONSE":
        if text.strip():
            st["said"] = text
        st["last_id"] = key
        st["end"] = None if r.get("n") else {"key": key, "t": t, "text": st["said"], "err": None, "agents": 0}
    elif typ == "GENERIC":
        st["end"] = None
    return out


def status_of(row):
    """The registry's word (lib/turnwatch.py decide) for an agy row: None when it has ended."""
    if row is None:
        return None
    if row.get("state") in AT_REST:
        return "idle"
    if row.get("state") == "decision":
        return "waiting"
    return "shell" if row.get("substate") == "tasks" else "busy"


def settled(row):
    """agy's own word that no turn runs (its subagents and background tasks may)."""
    return row is None or row.get("state") in AT_REST or row.get("substate") in ("subagents", "tasks")


class Watcher:
    def __init__(self, ledger, on_fault=None, muted=None):
        self.ledger = ledger
        self.on_fault = on_fault or (lambda name, exc: None)
        self.muted = muted or (lambda title: False)
        self.readers = {p: r for p, r in ledger.readers().items() if p.startswith(PREFIX)}
        self.saved, self.fresh, self.ticked = {}, set(), 0.0
        self.since = max(ledger.meta("installed_at"), (ledger.meta("agy_tick_at") or ledger.meta("tick_at") or 0) - 60)
        self.notices = {}                        # host -> the version of the notices that it has
        self.host_states = {}                    # host -> last seen ~/.cache/agy-state mtime map
        self.prev, self.fanned = {}, set()       # name -> the last state seen; names told of a fan-out

    def _mine(self, rows, now):
        """{reader path: (host, conversation, name, row or None)}: every live session, and one that
        ended a moment ago (its last turn is still news)."""
        out = {}
        for r in rows:
            cid = r.get("conversation_id")
            if r.get("agy") and cid and re.fullmatch(r"[A-Za-z0-9-]+", str(cid)):
                out[f"{PREFIX}{r['host']}/{cid}"] = (r["host"], cid, r["name"], r)
        for p, (_sid, name, _st, seen) in self.readers.items():
            if p not in out and now - seen < ccpings.GONE_SECS:
                host, cid = p[len(PREFIX):].rsplit("/", 1)
                out[p] = (host, cid, name, None)
        return out

    def read(self, rows, now, wait=None):
        """Take what the transcripts got since the last call, or wait for it. True: there was news."""
        mine, by_host, open_by_host = self._mine(rows, now), {}, {}
        open_turn = False
        for p, (host, cid, name, _row) in mine.items():
            known = self.readers.get(p)
            if not known:
                known = self.readers[p] = (f"agy:{cid}", name, new_state(p), now)
                self.fresh.add(p)
            st = known[2]
            is_open = bool(st["end"] or st["ends"])
            open_turn = open_turn or is_open
            open_by_host[host] = open_by_host.get(host, False) or is_open
            kind = st.get("kind") or ("full" if st["pos"] is not None and "kind" not in st else None)
            by_host.setdefault(host, {})[cid] = [st["pos"], kind]
        for host in by_host:
            try:
                self.notices[host] = agyhost.push_notices(remote.hosts()[host], self.notices.get(host))
            except (remote.RemoteError, OSError, KeyError) as e:
                self.on_fault(host, e)
        if wait is None:
            wait = SETTLE_WAIT_SECS if open_turn else WAIT_SECS
        if len(by_host) > 1:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(len(by_host)) as ex:
                got = list(ex.map(lambda h: (h, self._ask(
                    h, by_host[h], wait, open_turn=open_by_host.get(h, False),
                    states=self.host_states.get(h) if open_by_host.get(h, False) else None,
                )), by_host))
        else:
            got = [(h, self._ask(
                h, items, wait, open_turn=open_by_host.get(h, False),
                states=self.host_states.get(h) if open_by_host.get(h, False) else None,
            )) for h, items in by_host.items()]
        news = False
        for host, answer in got:
            if not isinstance(answer, dict):
                continue
            ans = dict(answer)
            st_map = ans.pop("_states", None)
            if isinstance(st_map, dict):
                self.host_states[host] = st_map
            if ans.pop("_state_changed", False) and open_by_host.get(host, False):
                news = True
            for cid, a in ans.items():
                if not isinstance(a, dict) or "rows" not in a:
                    continue
                st = self.readers[f"{PREFIX}{host}/{cid}"][2]
                for r in a["rows"]:
                    try:
                        st["ends"] += feed(st, r, cid)
                    except Exception as e:       # one odd record never holds up the rest
                        self.on_fault(cid, e)
                st["pos"] = a["pos"]
                if "kind" in a:
                    st["kind"] = a["kind"]
                news = True
        return news

    @staticmethod
    def _ask(host_name, items, wait, open_turn=False, states=None):
        h = remote.hosts().get(host_name)
        if not h:
            return {}
        payload = {"items": items, "wait": wait, "first": turnwatch.FIRST_READ_BYTES, "open_turn": bool(open_turn)}
        if states is not None:
            payload["states"] = states
        req = json.dumps(payload)
        try:
            p = remote.run(h, f"python3 -c {remote.q(_FOLLOW_PY)} {remote.q(req)}", timeout=wait + 12)
            return json.loads(p.stdout) if p.returncode == 0 else {}
        except (remote.RemoteError, ValueError):
            return {}                            # the places read stay: nothing is lost

    def judge(self, rows, down, now):
        """Decide on what read() found, with the rows as they are now. Returns the rows committed."""
        away = {d.get("host") for d in down}
        n, self.pending = 0, self.ledger.pending()
        for p, (host, cid, name, row) in self._mine(rows, now).items():
            if p not in self.readers or row is None and host in away:
                continue                         # a host that does not answer says nothing
            try:
                n += self._session(p, name, row, now)
            except Exception as e:
                self.on_fault(name, e)
        notes = self._fleet(rows, away, now)
        for x in notes:
            if self.muted(x["title"]):
                x.update(status="dropped", reason="muted")
        if notes:
            self.ledger.commit(None, None, None, notes, now)
        if now - self.ticked >= ccpings.TICK_SAVE_SECS:
            self.ticked = now
            self.ledger.tick(now, "agy_tick_at")
        return n + len(notes)

    def _session(self, p, name, row, now):
        sid, _old, st, seen = self.readers[p]
        status, found, st["ends"] = status_of(row), st["ends"], []
        if st["end"] and (settled(row) or now - st["end"]["t"] >= turnwatch.UNCONFIRMED_BUSY_SECS):
            done = min(now, st["end"]["t"]) if st["end"].get("t") else now
            st["end"].update(done=done, agents=int((row or {}).get("agents") or 0) + int((row or {}).get("tasks") or 0))
            found.append(turnwatch._finish(st, None))
        first = p in self.fresh
        if first:
            found = [t for t in found if t["t"] >= self.since]
        rows, waiting = ccpings.decide_all(st, found, status, now, sid, name, self.muted, "agy is waiting for input")
        rows += self._dialog(st, sid, name, row, now)
        if rows or waiting or first or now - self.saved.get(p, 0) >= ccpings.SAVE_SECS and st["pos"] != self.saved.get((p, "pos")):
            self.ledger.commit(sid, name, st, rows, now if row else seen)
            self.saved[p], self.saved[(p, "pos")] = now, st["pos"]
            self.fresh.discard(p)
        self.readers[p] = (sid, name, st, now if row else seen)
        if st["human_t"] > st.get("told", 0):
            st["told"] = st["human_t"]
            self.ledger.answered(sid, st["human_t"])
        if row and row.get("state") != "decision":
            self.ledger.dialog_over(sid)
        return len(rows)

    def _dialog(self, st, sid, name, row, now):
        """A dialog holds the session: one ping for each. The step at which the transcript stands
        tells one from the next, so a restart does not ask again."""
        if not row or row.get("state") != "decision":
            return []
        body = row.get("detail") or "agy is waiting on an approval or a choice"
        key = f"dialog:{sid}:{st['step']}" + (f":{zlib.crc32(body.encode())}" if body.startswith("subagent") else "")
        since = now - (row.get("since_s") or 0)
        if since < self.ledger.meta("installed_at") or self.ledger.known(key):
            return []
        if body == "tool confirmation pending" and now - since < ccpings.DIALOG_TEXT_SECS:
            return []                            # its words reach the transcript a moment later
        got = ccpings.ping_row(key, sid, name, since, "dialog", "decision", body, "a dialog holds it", now)
        if self.muted(got["title"]):
            got.update(status="dropped", reason="muted")
        return [got]

    def _fleet(self, rows, away, now):
        """What no transcript tells: a session that vanished mid-work, a fan-out, a session that
        waits for its sign-in (it has no conversation yet)."""
        import session_flow
        live, notes = {r["name"]: r for r in rows if r.get("agy")}, []
        renames = session_flow.renames() if any(n not in live for n in self.prev) else {}
        gone = {n: s for n, s in self.prev.items() if n not in live and s[1] not in away}
        crashed = sorted(n for n, s in gone.items() if s[0] == "working" and renames.get(n) not in live)
        for n in gone:
            del self.prev[n]
            self.fanned.discard(n)
        if crashed:
            title = (f"{crashed[0]} vanished mid-work" if len(crashed) == 1
                     else f"{len(crashed)} sessions vanished mid-work")
            notes.append(ccpings.note_row(f"vanished:{crashed[0]}:{int(now)}", crashed[0], title, "high", "skull",
                                          f"agy session(s) disappeared while working: {', '.join(crashed[:6])}", now))
        for n, r in live.items():
            was, self.prev[n] = self.prev.get(n), (r["state"], r["host"])
            if r["state"] == "working" and r.get("agents"):
                if was and n not in self.fanned:
                    notes.append(ccpings.note_row(f"fanout:{n}:{int(now)}", n, f"{n}: {r['agents']} agent(s) fanned out",
                                                  "low", "gear", r.get("detail") or "subagents working", now))
                self.fanned.add(n)
            elif r["state"] != "working":
                self.fanned.discard(n)
            day = int(now // 86400)
            if r["state"] == "decision" and not r.get("conversation_id") and not self.ledger.known(f"dialog:{n}:{day}"):
                notes.append(ccpings.ping_row(f"dialog:{n}:{day}", n, n, now, "dialog", "decision",
                                              r.get("detail"), "a dialog holds it", now))
        return notes


def check(ledger, rows, now):
    """The watchdog's part (lib/pingledger.py check): a turn end that agy's transcript has (read by
    lib/agy.py, not by this reader) and the ledger does not. [(key, session, text)]."""
    out, installed = [], ledger.meta("installed_at") or 0
    for r in rows:
        end, cid = r.get("turn_end"), r.get("conversation_id")
        t = turnwatch.when({"timestamp": (end or [None])[0]})
        if not (t and cid and t > installed and 120 < now - t < 3600 and r.get("state") in AT_REST):
            continue
        if not ledger.db.execute("SELECT 1 FROM turns WHERE sid = ? AND t_end BETWEEN ? AND ? AND status != 'missed'",
                                 (f"agy:{cid}", t - 2, t + 5)).fetchone():
            out.append((f"missed:agy:{cid}:{end[1]}", r["name"], "finished a turn that the notifier did not see"))
    tick = ledger.meta("agy_tick_at")
    if tick and now - tick > 180:
        out.append((f"missed:agytick:{int(tick)}", "agy notifier", f"it has not run for {int((now - tick) / 60)} min"))
    return out
