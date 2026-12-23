"""agy accounts: one login per agy host, named by the word in its registry entry
(`account: g1`), and moving a session between them (docs/AGY-ACCOUNTS.md).

A person picks the account, always: `clanker open <session> g2`, `clanker new agy
<project> g2`. Nothing picks or rotates one.

A conversation stays with the account that had it (operator 2026-12-20). Moving a
session (`switch`) ends agy on one account and starts it on the other, in a session of
the same name and directory, with a HANDOFF: a file made from the transcript of the
work so far, which agy is told to read first. Going back, the first account reopens its
own conversation and reads what was done since. The files are the same on both (a
device works on its work machine's, `works_on`), and so are the transcripts (brain/),
which is why a device that dies takes no work with it.

Every check that can refuse runs before agy is stopped; a failure after that starts
agy again where it was.
"""
import fcntl
import json
import os
import re
import time

import agy
import agy_tunnel
import remote

WORD = re.compile(r"^g[1-9][0-9]?$")
HANDOFF_MAX = 60000       # characters of one handoff (about 15k tokens); the newest are kept

# Runs on the work machine: python3 -c … <output name> <max> <conversation>=<lines already read>…
# Writes ~/.cache/clanker-agy/handoff/<name>.md from the transcripts and prints
# {path, entries, unfinished, lines: {conversation: lines}}.
_HANDOFF_PY = r'''
import json, os, re, sys
name, cap = sys.argv[1], int(sys.argv[2])
brain = os.path.expanduser("~/.gemini/antigravity-cli/brain")
ID = re.compile(r"^[0-9A-Za-z-]+$")
OWN = ".cache/clanker-agy/handoff/"             # a message clanker wrote: not the person's
KEYS = ("CommandLine", "Path", "query", "Prompt", "Action")
def one(v, n):
    v = " ".join(str(v).split())
    return v if len(v) <= n else v[:n] + " …"
def asked(t):
    m = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", t, re.S)
    return re.sub(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", "", m.group(1) if m else t, flags=re.S).strip()
items, lines, logs, notes, summary, last = [], {}, [], [], None, None
for a in sys.argv[3:]:
    cid, _, skip = a.partition("=")
    if not ID.match(cid): sys.exit("bad conversation id")
    d = brain + "/" + cid
    f = next((p for p in (d + "/.system_generated/logs/transcript_full.jsonl", d + "/.system_generated/logs/transcript.jsonl")
              if os.path.isfile(p)), None)
    if not f: continue
    raw = open(f, encoding="utf-8", errors="replace").read().splitlines()
    lines[cid], skip = len(raw), int(skip or 0)
    if skip > len(raw): skip = 0                # not the file that was read before
    logs.append(f)
    notes += sorted(d + "/" + x for x in os.listdir(d) if x.endswith(".md"))
    mute = False
    for ln in raw[skip:]:
        try: e = json.loads(ln)
        except ValueError: continue
        if not isinstance(e, dict): continue
        k, c, at = e.get("type"), e.get("content") or "", str(e.get("created_at") or "")
        c = c if isinstance(c, str) else json.dumps(c)
        out = None
        if mute and k != "USER_INPUT": continue
        if k == "USER_INPUT":
            # the answer to "tell me where things stand" repeats what was handed over; the
            # answer to "carry on with it" is work
            mute = OWN in c and "change nothing yet" in c
            if OWN in c: continue
            out, last = "### I asked\n" + asked(c), "asked"
        elif k == "PLANNER_RESPONSE":
            part = ["### The answer\n" + c.strip()] if c.strip() else []
            for t in e.get("tool_calls") or []:
                g = t.get("args") or {}
                g = g if isinstance(g, dict) else {}
                what = next((one(g[x], 300) for x in KEYS if g.get(x)), "")
                part.append("- " + str(t.get("name")) + (": " + what if what else ""))
            out = "\n".join(part)
            last = "working" if e.get("tool_calls") or str(e.get("status")).upper() in ("ERROR", "CANCELED", "RUNNING") else "answered"
        elif k == "ERROR_MESSAGE":
            out, last = "### It stopped with an error\n" + one(e.get("error") or c, 600), "error"
        elif k == "CHECKPOINT" and c.strip():
            summary = c.strip()
            continue
        if out: items.append((at, len(items), out))
items.sort()
keep, size = [], 0
for _at, _n, t in reversed(items):
    t = t if len(t) <= 8000 else t[:8000] + "\n… (cut here; the full text is in the transcript)"
    if size + len(t) > cap: break
    keep.append(t); size += len(t)
keep.reverse()
cut = len(items) - len(keep)
doc = ["# Work so far", ""]
if cut:
    doc += [f"The {cut} oldest entries are left out." + (" A summary of the earlier work:" if summary else ""), ""]
    if summary: doc += [summary[:12000], ""]
doc += ["## In order, the newest last", ""] + [t + "\n" for t in keep]
doc += ["## If you need more", "", "Full transcripts (JSON lines; large, search them rather than reading them whole):"]
doc += ["- " + f for f in logs] + (["", "Notes and plans written along the way:"] + ["- " + f for f in notes] if notes else [])
path = None
if items:
    d = os.path.expanduser("~/" + OWN.rstrip("/")); os.makedirs(d, mode=0o700, exist_ok=True)
    path = d + "/" + name + ".md"
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as o: o.write("\n".join(doc) + "\n")
print(json.dumps({"path": path, "entries": len(items), "left_out": cut, "unfinished": last in ("asked", "working", "error"), "lines": lines}))
'''


class SwitchError(Exception):
    pass


# ─── accounts ──────────────────────────────────────────────────────────────

def by_word():
    """{account word: host} of the agy hosts that name one. Two hosts with one word: a
    registry mistake, reported, never guessed."""
    out = {}
    for h in agy.hosts().values():
        a = h.get("account")
        if not a:
            continue
        if not WORD.match(a):
            raise SwitchError(f"registry: hosts.{h['name']}.account is {a!r}; it must be g1, g2, …")
        if a in out:
            raise SwitchError(f"registry: account {a} is on two hosts ({out[a]['name']} and {h['name']})")
        out[a] = h
    return out


def work_name(h):
    """The host whose files `h` works on: itself, unless it is a device."""
    return h.get("works_on") or h["name"]


def words_of(h):
    return h.get("account") or h["name"]


def ready(h, signed_in=False):
    """(ok, why): agy can start on this host now. For a device: the tunnel answers from
    the right machine, agy and its installation are the device's own, and so is its
    public address. signed_in: it must have a login already (a new session may start
    without one: agy asks for it)."""
    if not agy_tunnel.is_device(h):
        return True, ""
    try:
        w = agy_tunnel.work_host(h)
        agy_tunnel.probe(h)
        c = agy_tunnel.check(h)
        if c["missing"]:
            return False, f"{h['name']} lacks {', '.join(c['missing'])}"
        if not c["agy"]:
            return False, f"{h['name']}: no working agy there ({c.get('agy_error') or 'not installed'})"
        if signed_in and not c["signed_in"]:
            return False, f"nobody is signed in on {h['name']} yet: start a session there and sign in (clanker new agy <project> {words_of(h)})"
        if c["signed_in"] and c["install"] and c["install"] == agy_tunnel.install_mark(w):
            return False, f"{h['name']} has {w['name']}'s installation id: its agy state was copied, not made by its own sign-in"
        if c["home"] != agy_tunnel.home(w):
            return False, f"{h['name']}: its home is {c['home']}, not the one on {w['name']}"
        return agy_tunnel.egress(h)
    except agy_tunnel.TunnelError as e:
        return False, f"{h['name']}: {e}"


# ─── the threads of a session ──────────────────────────────────────────────
# One session that moved between accounts is one conversation per account. A record:
# {threads: {account: {conversation, read: {other conversation: transcript lines}}}}.
# It is found by the conversation that runs now, so renaming the session changes nothing.

def _data_dir():
    return os.environ.get("CLANKER_DATA", "/data/clanker")


def _store(name):
    return os.path.join(_data_dir(), "agy-switch", name + ".json")


def _load(name, empty):
    try:
        with open(_store(name)) as f:
            d = json.load(f)
        return d if isinstance(d, type(empty)) else empty
    except (OSError, ValueError):
        return empty


def _update(name, empty, change):
    """Read, change(data) and write one store file under its lock."""
    os.makedirs(os.path.dirname(_store(name)), exist_ok=True)
    with open(_store(name) + ".lock", "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        d = _load(name, empty)
        change(d)
        with open(_store(name) + ".tmp", "w") as f:
            json.dump(d, f, indent=1)
        os.replace(_store(name) + ".tmp", _store(name))


def _threads(account, cid):
    """{account: {conversation, read}} of the session whose `account` conversation is cid."""
    for r in _load("threads", []):
        if (r.get("threads") or {}).get(account, {}).get("conversation") == cid:
            return r["threads"]
    return {account: {"conversation": cid, "read": {}}}


def _save_threads(threads):
    mine = {(a, t["conversation"]) for a, t in threads.items()}

    def change(d):
        d[:] = [r for r in d if not mine & {(a, t.get("conversation")) for a, t in (r.get("threads") or {}).items()}]
        d.append({"threads": threads})
    _update("threads", [], change)


def handoff(w, name, threads, account):
    """Write what `account` has not read yet of the session's other conversations to a file
    on the work machine w. Returns the script's answer (path None: nothing new)."""
    read = threads.get(account, {}).get("read", {})
    others = [t["conversation"] for a, t in threads.items() if a != account]
    args = [f"{c}={read.get(c, 0)}" for c in others]
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    cmd = f"python3 -c {remote.q(_HANDOFF_PY)} {remote.q(agy._slug(name) + '-' + stamp)} {HANDOFF_MAX} "
    try:
        p = remote.run(w, cmd + " ".join(remote.q(a) for a in args), timeout=60, retry_down=True)
    except remote.RemoteError as e:
        raise SwitchError(str(e))
    if p.returncode:
        raise SwitchError(f"{w['name']}: the handoff could not be written: "
                          f"{(p.stderr.strip().splitlines() or ['failed'])[-1][:300]}")
    return json.loads(p.stdout)


def opening(h, src_word, back):
    """The message agy starts with."""
    s = (f"Since your last message here the work went on in another agy session (my account {src_word}). Read {h['path']} "
         "first: it is the record of what was done since." if back else
         f"This continues work from another agy session (my account {src_word}) in this same directory. Read {h['path']} "
         "first: it is the record of that work.")
    s += " The files are as it left them."
    return s + (" My last request there was not finished: carry on with it." if h["unfinished"] else
                " Then tell me in two lines where things stand and wait for my next message; change nothing yet.")


# ─── sessions on a device ──────────────────────────────────────────────────

def _kept():
    """{session: {host, conversation, project, dir, at}}: the sessions last seen on each
    device. Their transcripts are on the work machine, so one can continue without it."""
    return _load("kept", {})


def _keep(name, rec):
    """Record a session (rec None: forget it)."""
    def change(d):
        d.pop(name, None)
        if rec:
            d[name] = rec
    _update("kept", {}, change)


def watch(h, say=lambda _t: None):
    """Note the sessions on device h; the tunnel's unit calls this every few seconds. A
    session that another account took over while h was away steps aside."""
    rd = next((r for r in agy.read_all() if r["host"]["name"] == h["name"]), None)
    if not rd or rd["error"]:
        return
    kept, here = _kept(), agy.rows(reads=[rd])[0]
    for name, k in kept.items():
        if k.get("host") == h["name"] and name not in {r["name"] for r in here}:
            _keep(name, None)                         # closed there
    for r in here:
        name, cid, k = r["name"], r["conversation_id"], kept.get(r["name"]) or {}
        if not (r["agy"] and cid):
            continue
        if k.get("taken_over") == cid and k["host"] != h["name"]:
            old = f"{re.sub(r'-agy$', '', name)}-{words_of(h)}-agy"
            ok, msg = agy.rename(name, old, project=r.get("project"), host=h["name"], record=False)
            say(f"{name}: continued on {k['host']} while {h['name']} was away; the session here is now '{old}'"
                if ok else f"{name}: {msg}")
            continue
        new = {"host": h["name"], "conversation": cid, "project": r.get("project"), "dir": r["dir"]}
        if {x: k.get(x) for x in new} != new or time.time() - (k.get("at") or 0) > 60:
            _keep(name, dict(new, at=int(time.time())))


# ─── switch ────────────────────────────────────────────────────────────────

def _log(row):
    try:
        os.makedirs(_data_dir(), exist_ok=True)
        with open(os.path.join(_data_dir(), "account-switch.jsonl"), "a") as f:
            f.write(json.dumps(row) + "\n")
    except OSError:
        pass


def switch(name, account, progress=None):
    """Move agy session `name` to `account`. Returns (ok, message)."""
    say = progress or (lambda _t: None)
    d = os.path.join(_data_dir(), "locks")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f"switch-{agy._slug(name)}.lock"), "a") as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False, f"another account switch of '{name}' is running"
        try:
            return _switch(name, account, say)
        except SwitchError as e:
            return False, f"{e}: nothing changed"


def _switch(name, account, say):
    from session_switch import held_interrupts
    words = by_word()
    dst = words.get(account)
    if not dst:
        return False, f"no agy account '{account}' (accounts: {', '.join(sorted(words)) or 'none'})"
    reads = agy.read_all()
    rows = agy.rows(reads=reads)[0]
    row = next((r for r in rows if r["name"] == name), None)
    if row is None:
        return False, f"no Antigravity session named '{name}'"
    src = agy.hosts()[row["host"]]
    if src["name"] == dst["name"]:
        return True, f"'{name}' already runs on {account}"
    if work_name(src) != work_name(dst):
        return False, (f"{account} works on {work_name(dst)} and '{name}' on {work_name(src)}: "
                       "an account switch keeps the same files, so these two cannot swap sessions")
    away = row["state"] == "away"
    if not away:
        if row["agy"] and row["state"] not in ("waiting", "done", "error", "limit"):
            return False, f"'{name}' is {row['state']}: it can move once its turn ends"
        others = [c for c in row["commands"] if c not in agy.SHELLS and c not in agy.AGY_COMMANDS]
        if others:
            return False, f"'{name}' also runs {', '.join(others)}: end that first"
        if row["agy"] and len(row["session_ids"]) > 1:
            return False, f"'{name}' has {len(row['session_ids'])} conversations open: one can move at a time"
    cid = row["conversation_id"]
    if not cid:
        return False, f"'{name}': its conversation is not known (agy has exited there); open it first"
    threads = _threads(words_of(src), cid)
    own = threads.get(account, {}).get("conversation")       # what this account had of it before
    twin = next((r["name"] for r in rows if own and r["host"] == dst["name"] and own in r["session_ids"]), None)
    if twin:
        return False, f"{account} has its part of this open in '{twin}': close that first (clanker close {twin})"
    if any(r["name"] == name and r["host"] == dst["name"] for r in rows):
        return False, f"{account} already has a session named '{name}'"
    ok, why = ready(dst, signed_in=True)
    if not ok:
        return False, f"{account} cannot take it: {why}"
    w = agy.hosts()[work_name(dst)]
    if not away:
        handoff(w, name + "-check", threads, account)        # raises while nothing has changed yet

    at = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "agent": "agy", "session": name,
          "session_id": cid, "from": words_of(src), "to": account}
    with held_interrupts(say):
        if away:
            say(f"{src['name']} does not answer: continuing from its transcript…")
        else:
            say(f"stopping agy in '{name}' (on {words_of(src)})…")
            left = agy.exit_agy(src, row)
            if left:
                return False, f"agy in '{name}' did not exit, so it stays on {words_of(src)}: {left}"
        try:
            h = handoff(w, name, threads, account)
            say(f"starting agy on {account}…")
            got = agy.start_session(dst, name, row["dir"], project=row.get("project"), resume=own, wait_conversation=True,
                                    prompt=opening(h, words_of(src), bool(own)) if h["path"] else None)
        except (SwitchError, agy.StartError, remote.RemoteError) as e:
            _log(dict(at, result="failed", error=str(e)))
            agy.kill_session(dst, name)
            if away:
                return False, f"{e}: nothing changed"
            say(f"failed ({e}); starting agy again on {words_of(src)}…")
            ok, msg = agy.relaunch(name, resume=cid, host=src["name"])
            return False, (f"switch failed: {e}\n" + (f"'{name}' runs again on {words_of(src)}" if ok else
                           f"AND it did not start again on {words_of(src)}: {msg}\n"
                           f"its conversation is safe there: clanker open {name} --resume {cid}"))
        mine = threads.get(account, {})
        threads[account] = {"conversation": got["conversation_id"], "read": {**mine.get("read", {}), **h["lines"]}}
        _save_threads(threads)
        if away:
            _keep(name, {"host": dst["name"], "taken_over": cid, "conversation": cid, "at": int(time.time())})
        else:
            agy.kill_session(src, name)               # its shell only: agy has exited
            _keep(name, None)
    _log(dict(at, result="taken over" if away else "ok", entries=h["entries"], new_id=got["conversation_id"]))
    return True, (f"'{name}' now runs on {account} ({dst['name']}): "
                  + (f"its own conversation, told to read {h['entries']} new entries" if own and h["path"] else
                     "its own conversation, nothing new to read" if own else
                     f"a new conversation, told to read the work so far ({h['entries']} entries"
                     + (f", the oldest {h['left_out']} left out" if h["left_out"] else "") + ")" if h["path"] else
                     "a new conversation (there was no work to hand over)")
                  + (f"; {src['name']} does not answer" if away else ""))
