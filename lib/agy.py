"""Antigravity CLI (`agy`) sessions on remote hosts: start, attach, close, state, quota.

The sessions run in tmux ON THE HOST (lib/remote.py); clanker on this box drives
them over ssh and keeps nothing on the host. `clanker agy <project>` goes to the
project's agy session there, or starts one (owner 2026-11-29: one form for both agents,
`clanker cc <project> a3` / `clanker agy <project>`); `clanker new agy [project] [name]` starts another
(owner 2026-11-20: no agy prefix; the AGENT column of `ls` and a chip on the dashboard
say cc or agy). A host's projects are the directories in its projects_root (default
~/projects), read in the same ssh call as its panes, plus its `projects:` map. Names are plain —
the project's, or the words given — and unique across this box and the hosts (a local
session or project name gets -2, -3 …), so `open` and `close` never guess. clanker
knows its sessions on a host by the session option @clanker_slot it sets at start
(tmux keeps it; it dies with the session). Spec: docs/ANTIGRAVITY.md.

State comes from agy itself. agy runs its `statusLine` command on every agent-state
change with a JSON payload on stdin (antigravity.google/docs/cli/statusline); the
statusline clanker installs on the host (scripts/agy-statusline.py, agy's own config,
self-contained) prints the status line and also writes that payload, with the tmux
pane it ran in, to ~/.cache/agy-state/<pane>.json. One ssh call per host user lists
the tmux panes and those files together.

agy has no accounts to choose (owner 2026-11-29: "agy doesn't have any accounts, it's
already implied"): a host has one agy login, its ssh user's, and every session there
runs on it. Nothing rotates logins (Google's FAQ calls "automating account rotation"
unsupported under consumer plans). The quota beside the host is the newest payload's
`quota` from any of its sessions.
"""
import json
import os
import re
import select
import subprocess
import sys
import threading
import time

import remote
import usage_figures

STATE_DIR = "$HOME/.cache/agy-state"     # on the host, written by agy-statusline.py
DEFAULT_AGY = "$HOME/.local/bin/agy"     # the installer's default (antigravity.google/docs/getting-started)
# clanker knows its sessions on a host by their name's end, -agy, or by this tmux session
# option: tmux-resurrect brings a session back without its options (any value; sessions
# started before 2026-11-29 hold the old slot word "g1"). The name stays for them.
TAG_OPTION, TAG = "@clanker_slot", "agy"
# The project a session works for, when that is not the directory it started in (an
# in-place rename re-homes a session: model4301-2, whose agy runs in music-bot,
# became music-bot-agy on 2026-12-08). Without it: the session's start directory.
PROJECT_OPTION = "@clanker_project"
EXIT_WAIT = 20.0                         # s: how long close waits for agy to exit
START_WAIT = 10.0                        # s: how long start waits to see agy running
RESUME_WAIT = 60.0                       # s: … and to see it open a given conversation (a move between accounts)
# remote sh: wait until pane {t} runs agy, {n} half seconds at most, then print cmd=<what it runs>
_WAIT_AGY = ("i=0; while [ $i -lt {n} ]; do "
             "c=$(tmux display-message -p -t {t} '#{{pane_current_command}}' 2>/dev/null); "
             "case \"$c\" in {cmds}) break;; esac; sleep 0.5; i=$((i+1)); done; echo \"cmd=$c\"")
STUCK_S = 12 * 3600
SHELLS = ("bash", "zsh", "sh", "dash", "fish")
AGY_COMMANDS = ("agy",)
# Every agy session starts as clanker starts Claude (launch_cmd: --dangerously-skip-permissions),
# plus agy's two "always proceed" policies for this session only (`--settings` is never saved;
# agy validates each value; checked on agy 1.5.13, 2026-11-20, in its /settings panel):
#   toolPermission       always-proceed | request-review | strict | proceed-in-sandbox
#                        (the panel: "always-proceed (overridden by dangerously-skip-permissions)")
#   artifactReviewPolicy always-proceed | agent-decides (plans and walkthroughs: no review stop)
# A host entry's `launch: {args, settings}` replaces either.
DEFAULT_ARGS = ["--dangerously-skip-permissions"]
DEFAULT_SETTINGS = {"toolPermission": "always-proceed", "artifactReviewPolicy": "always-proceed"}

# agent_state (docs: idle · working · tool_use · reviewing · authenticating ·
# initializing · error) → clanker's state words (lib/fleet.py). A value outside the
# map reads as working, never at rest (the serve.py rule for an unknown status).
STATE = {"idle": "waiting", "working": "working", "tool_use": "working", "reviewing": "waiting",
         "initializing": "starting", "authenticating": "decision", "error": "error"}
WAITING_SUBAGENT_STATES = ("waiting", "waiting_for_approval", "needs_approval", "blocked")
RUNNING_SUBAGENT_STATES = ("running", "working", "in_progress")

# A printable separator: in a non-UTF-8 locale (CT 132's ssh sessions run with LANG=C)
# tmux 3.5a prints a tab in -F output as "_" (walk 2026-11-20). tmux forbids ":" in
# session names; "|:|" in a path or command name is not expected.
SEP = "|:|"
_FMT = SEP.join(["#{session_name}", "#{pane_id}", "#{pane_pid}", "#{pane_current_command}",
                  "#{session_attached}", "#{pane_current_path}", "#{session_created}",
                  "#{@clanker_slot}", "#{session_path}", "#{@clanker_project}", "#{session_activity}"])
_MARK = "@@clanker-agy-state@@"
_PMARK = "@@clanker-agy-projects@@"
_TMARK = "@@clanker-agy-turns@@"
_SMARK = "@@clanker-agy-screens@@"
_ALL_MARKS = (_MARK, _PMARK, _TMARK, _SMARK)
_RICH_TURN_KEYS = ("status", "error_msg", "pending_tool", "ask_question", "pending_user", "transcript_path")


def screen_line(text):
    """[what an agy screen says now, whether agy compacts]. The line above its prompt box: while
    it works that is the spinner's (a braille dot, then the words), else the last one that is
    not agy's own frame. Of a shell: its last line. (It also runs on the host: _TURN_PY.)"""
    rows = [r.strip() for r in text.split("\n") if r.strip()]
    rules = [i for i, r in enumerate(rows) if r.startswith("\u2500" * 10)]
    if len(rules) > 1 and rows[rules[-2] + 1].startswith((">", "!")):
        rows = rows[:rules[-2]]
    for r in reversed(rows[-14:]):
        if "\u2800" <= r[0] <= "\u28ff":
            line = r[1:].strip()
            return [line.split(" (", 1)[0] if line.startswith("Compacting") else line[:140],
                    line.startswith("Compacting conversation")]
    for r in reversed(rows):
        if not r.startswith(("\u2500", "\u2514 Tip:", "\u25b8 Thought", ">")):
            return [r[:140], False]
    return ["", False]


def _source_of(fn):
    """The text of a top-level function of this file: inspect.getsource without its 7 ms import."""
    with open(__file__, encoding="utf-8") as f:
        lines = f.read().split("\n")[fn.__code__.co_firstlineno - 1:]
    end = next(i for i, ln in enumerate(lines) if i and ln and not ln[0].isspace())
    while not lines[end - 1].strip():
        end -= 1
    return "\n".join(lines[:end]) + "\n"


# Single inline Python pass on the remote host:
# 1. Parses each ~/.cache/agy-state/*.json in full (up to 8 MiB — never chops JSON
#    mid-object like `head -c 262144` did when subagents[].role grew past 256 KiB),
#    compacts `subagents` to concise summaries (up to 50 entries, prioritizing active
#    waiting/running subagents, role[:80], plus running_count/waiting_count), and prints
#    `<mtime>\t<compact_json>` in the _MARK section.
# 2. Prints _TMARK, then for every pane where agent_state is idle/error/tool_use/reviewing OR
#    tool_confirmation_pending is true, reads the bounded 256 KiB tail of its
#    transcript.jsonl and emits one rich JSON line per pane (tool_use: only for an
#    open question form).
# 3. Prints _SMARK, then for each pane of an agy session {pane, screen: screen_line()}.
# An agy outside tmux has no pane: its state file is pid-<n>.json, and it is a session as long
# as that process is an agy.
_TURN_PY = _source_of(screen_line) + r"""
import json, os, sys, time

H = os.path.expanduser("~")
MAX_ST = 8 * 1024 * 1024
TAIL = 262144
W_SUB = ("waiting", "waiting_for_approval", "needs_approval", "blocked")
R_SUB = ("running", "working", "in_progress")
TOOL_KEYS = ("CommandLine", "command", "Path", "path", "Prompt", "Role", "description", "query", "url")


def unjson(v):
    if isinstance(v, str):
        s = v.strip()
        if len(s) >= 2 and (
            (s[0] == '"' and s[-1] == '"')
            or (s[0] == '{' and s[-1] == '}')
            or (s[0] == '[' and s[-1] == ']')
        ):
            try:
                return json.loads(s)
            except ValueError:
                pass
    return v


def fmt_tool(tc):
    if not isinstance(tc, dict):
        return None
    name = str(tc.get("name") or "tool")
    args = unjson(tc.get("args"))
    if not isinstance(args, dict):
        args = unjson(tc.get("input"))
    what = ""
    if isinstance(args, dict):
        for k in TOOL_KEYS:
            if k in args and args[k] is not None:
                uv = unjson(args[k])
                s = " ".join(str(uv).split()) if uv is not None else ""
                if s:
                    what = s
                    break
    return (name + ": " + what if what else name)[:200]


def fmt_ask(tcs):
    for tc in reversed(tcs):
        if not isinstance(tc, dict) or tc.get("name") != "ask_question":
            continue
        args = unjson(tc.get("args"))
        if not isinstance(args, dict):
            args = unjson(tc.get("input"))
        if not isinstance(args, dict):
            continue
        qraw = unjson(args.get("questions"))
        qs = []
        if isinstance(qraw, list):
            for q in qraw:
                q = unjson(q)
                if isinstance(q, dict):
                    qt = unjson(q.get("question"))
                    if qt is not None and str(qt).strip():
                        qs.append(" ".join(str(qt).split()))
                elif isinstance(q, str) and q.strip():
                    qs.append(" ".join(q.split()))
        elif args.get("question") is not None:
            qt = unjson(args.get("question"))
            if qt is not None and str(qt).strip():
                qs.append(" ".join(str(qt).split()))
        if qs:
            more = (" (+" + str(len(qs) - 1) + " more)") if len(qs) > 1 else ""
            return (qs[0] + more)[:300]
    return None


def compact_state(d):
    s = d.get("state")
    if isinstance(s, dict) and isinstance(s.get("subagents"), list):
        subs = [x for x in s["subagents"] if isinstance(x, dict)]
        rc = sum(1 for x in subs if x.get("status") in R_SUB)
        wc = sum(1 for x in subs if x.get("status") in W_SUB)
        if len(subs) > 50:
            act = [x for x in subs if x.get("status") in W_SUB or x.get("status") in R_SUB]
            rest = [x for x in subs if x.get("status") not in W_SUB and x.get("status") not in R_SUB]
            tn = max(0, 50 - len(act))
            keep = act[:50] + (rest[-tn:] if tn else [])
        else:
            keep = subs
        comp = []
        for x in keep:
            c = {}
            for k in ("status", "type", "name", "conversation_id"):
                if x.get(k) is not None:
                    c[k] = x[k]
            if x.get("role") is not None:
                c["role"] = str(x["role"])[:80]
            comp.append(c)
        s["subagents"] = comp
        s["running_count"] = rc
        s["waiting_count"] = wc
    return d


def read_turn(pane, s):
    cid = str(s.get("conversation_id") or "")
    tp = str(s.get("transcript_path") or "")
    if tp.startswith("~/"):
        tp = H + tp[1:]
    cands = []
    if cid and "/" not in cid and ".." not in cid:
        rel = H + "/.gemini/antigravity-cli/brain/" + cid + "/.system_generated/logs/transcript.jsonl"
        cands += [rel, H + "/.clanker-agy/ct" + rel]
    if tp:
        cands += [tp, H + "/.clanker-agy/ct" + tp]
    p = next((x for x in cands if x and os.path.isfile(x)), None)
    confirm = bool(s.get("tool_confirmation_pending"))
    said = kept("turn", p, signature(p) + (confirm,), lambda: last_turn(p, confirm)) if p else last_turn(None, confirm)
    return dict({"pane": pane, "found": bool(p) or not cid}, **said)


def last_turn(p, confirm):
    text = status = error_msg = pending_tool = ask_question = turn_end = None
    pending_user = False
    if p:
        sz = os.path.getsize(p)
        with open(p, "rb") as fh:
            fh.seek(max(0, sz - TAIL))
            raw = fh.read()
        lines = raw.splitlines()
        if sz > TAIL:
            lines = lines[1:]
        seen_planner = seen_error = seen_tool_result = False
        for ln in reversed(lines):
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            if not isinstance(e, dict):
                continue
            src = e.get("source")
            typ = e.get("type")
            if src == "SYSTEM" and typ != "ERROR_MESSAGE":
                continue
            if typ == "USER_INPUT" or src == "USER_EXPLICIT":
                if str(e.get("content") or "").replace("<USER_REQUEST>", "").split()[:1] == ["/compact"]:
                    continue                # agy's own command, no message to the model
                if not seen_planner and not seen_error and not seen_tool_result:
                    pending_user = True
                break
            if src == "SYSTEM" and typ == "ERROR_MESSAGE":
                if error_msg is None and (not seen_planner or status == "ERROR"):
                    em = str(e.get("content") or e.get("error") or "").strip()
                    if em:
                        error_msg = em[:600]
                seen_error = True
                continue
            if src == "MODEL" and typ == "GENERIC":
                if e.get("status") not in ("PENDING", "RUNNING"):
                    seen_tool_result = True
                continue
            if src == "MODEL" and typ == "PLANNER_RESPONSE":
                st = e.get("status")
                tcs = e.get("tool_calls") if isinstance(e.get("tool_calls"), list) else []
                if not seen_planner:
                    seen_planner = True
                    status = st
                    if not tcs and st == "DONE" and not seen_tool_result:
                        turn_end = [e.get("created_at"), e.get("step_index")]
                    if st == "ERROR" and error_msg is None:
                        em = str(e.get("error") or e.get("content") or "").strip()
                        if em:
                            error_msg = em[:600]
                    if tcs:
                        if not seen_tool_result:
                            ask_question = fmt_ask(tcs)
                        if confirm or not seen_tool_result:
                            pending_tool = fmt_tool(tcs[-1])
                elif confirm and pending_tool is None and tcs:
                    pending_tool = fmt_tool(tcs[-1])
                if text is None and st != "ERROR" and e.get("content"):
                    c = str(e["content"])
                    if c.strip():
                        text = c[-4000:]
    return {
        "transcript_path": p,
        "text": text,
        "status": status,
        "error_msg": error_msg,
        "pending_tool": pending_tool,
        "ask_question": ask_question,
        "pending_user": pending_user,
        "turn_end": turn_end,
    }


def run(*a):
    # the output of a tmux command, without `subprocess`: its import takes longer than the rest
    r, w = os.pipe()
    try:
        pid = os.posix_spawnp("tmux", ["tmux", *a], os.environ, file_actions=[
            (os.POSIX_SPAWN_OPEN, 0, "/dev/null", os.O_RDONLY, 0), (os.POSIX_SPAWN_DUP2, w, 1),
            (os.POSIX_SPAWN_OPEN, 2, "/dev/null", os.O_WRONLY, 0)])
    except OSError:
        os.close(r)
        return ""
    finally:
        os.close(w)
    with os.fdopen(r, "rb") as fh:
        raw = fh.read()
    os.waitpid(pid, 0)
    return raw.decode("utf-8", "replace")


KEPT = {}               # what a lasting reader knows: (what, path) -> (signature of the files, result)


def kept(what, path, sig, make):
    # make(), or its result of the last time while `sig` is the same. A file of the last 0.1 s may
    # change once more within one step of its clock: its result is not kept.
    hit = KEPT.get((what, path))
    if hit and hit[0] == sig:
        return hit[1]
    now = time.time()
    res = make()
    if all(now - t > 0.1 for t in sig if isinstance(t, float)):
        KEPT[(what, path)] = (sig, res)
    else:
        KEPT.pop((what, path), None)
    return res


def signature(path):
    st = os.stat(path)
    return st.st_ino, st.st_size, st.st_mtime


def state_of(f):
    with open(f, "r", encoding="utf-8", errors="replace") as fh:
        d = json.load(fh)
    return compact_state(d) if isinstance(d, dict) else None


def files(d, tail):
    # the paths that a shell's d/*tail names, sorted
    try:
        return [d + "/" + n for n in sorted(os.listdir(d)) if n.endswith(tail) and n[0] != "."]
    except OSError:
        return []


def once(ask):
    # all that a read of the host says, as text; ask(): its panes and projects
    out, turns_todo, live = [], [], set()
    for f in files(H + "/.cache/agy-state", ".json"):
        try:
            sig = signature(f)
            if sig[1] > MAX_ST:
                continue
            d = kept("state", f, sig, lambda: state_of(f))
            if d is None:
                continue
            live.add(f)
            d = dict(d)
            if not d.get("pane"):
                pid = os.path.basename(f)[4:-5]
                with open("/proc/" + pid + "/comm") as fh:
                    if fh.read().strip() != "agy":
                        continue
                d["pane"] = "pid-" + pid
            cid = str((d.get("state") or {}).get("conversation_id") or "")
            tr = H + "/.gemini/antigravity-cli/brain/" + cid + "/.system_generated/logs/transcript.jsonl"
            d["said_at"] = os.path.getmtime(tr) if cid and "/" not in cid and os.path.isfile(tr) else None
            out.append(str(int(sig[2])) + "\t" + kept("line", f, sig + (repr(d["said_at"]),), lambda: json.dumps(d, separators=(",", ":"))))
            s = d.get("state") or {}
            if isinstance(s, dict) and d.get("pane"):
                if s.get("agent_state") in ("idle", "error", "tool_use", "reviewing") or s.get("tool_confirmation_pending"):
                    turns_todo.append((d.get("pane"), s))
        except Exception:
            pass

    out.append("@@clanker-agy-turns@@")
    for pane, s in turns_todo:
        try:
            turn = read_turn(pane, s)
            # an open question form: tool_use without tool_confirmation_pending (agy 1.6.3);
            # any other running tool says nothing here
            if s.get("agent_state") == "tool_use" and not s.get("tool_confirmation_pending") and not turn["ask_question"]:
                continue
            live.add(turn["transcript_path"])
            out.append(json.dumps(turn, separators=(",", ":")))
        except Exception:
            pass

    out.append("@@clanker-agy-screens@@")
    head = ask()
    listing = head.partition("@@")[0]
    try:
        want, mark = [], "@@pane "
        for ln in listing.splitlines():
            p = ln.split("|:|")
            if len(p) > 3 and (p[3] == "agy" or (p[0] + (p[7] if len(p) > 7 else "")).endswith("agy")):
                want += ["display-message", "-p", mark + p[1][1:], ";", "capture-pane", "-p", "-t", p[1], ";"]
        for part in ("\n" + run("-u", *want[:-1])).split("\n" + mark)[1:] if want else []:
            n, _, text = part.partition("\n")
            out.append(json.dumps({"pane": "%" + n.strip(), "screen": screen_line(text)}))
    except Exception:
        pass
    for k in [k for k in KEPT if k[1] not in live]:
        del KEPT[k]
    return head + "\n".join(out)


FMT = "|:|".join(["#{session_name}", "#{pane_id}", "#{pane_pid}", "#{pane_current_command}", "", "", "", "#{@clanker_slot}"])
if sys.argv[1:2] == ["serve"]:                   # a lasting reader (Link): each line on stdin asks once
    root = os.path.expanduser(sys.argv[3]).rstrip("/")
    for ln in sys.stdin:
        dirs = [d for d in files(root, "") if os.path.isdir(d)] if root else []
        # the mark in two parts: a host without a projects_root has no such section
        sys.stdout.write(once(lambda: "\n".join([run("list-panes", "-a", "-F", sys.argv[2]) + "@@clanker-agy-" + "projects@@", *dirs, "@@clanker-agy-state@@\n"]))
                         + "\n@@clanker-agy-end@@\n")
        sys.stdout.flush()
elif sys.argv[1:2] == ["pipe"]:                  # one read: the shell lists the panes while this starts and reads the files
    print(once(sys.stdin.read))
else:
    listing = run("list-panes", "-a", "-F", FMT)
    print(once(lambda: listing)[len(listing):])
"""


def _root_word(root):
    """The host's projects root as one sh word; a leading ~ expands on the host."""
    if root == "~":
        return '"$HOME"'
    if root.startswith("~/"):
        return '"$HOME"/' + remote.q(root[2:])
    return remote.q(root)


def _list_script(h=None):
    """The one remote command that reads a host user: tmux panes, optional project
    directories, compacted agy state files, and transcript turn summaries."""
    s = f"{{ tmux list-panes -a -F {remote.q(_FMT)} 2>/dev/null"
    root = (h or {}).get("projects_root")
    if root:
        s += (f"; echo {_PMARK}; for d in {_root_word(root)}/*/; do "
              "[ -d \"$d\" ] && printf '%s\\n' \"${d%/}\"; done")
    s += f"; echo {_MARK}; }} | python3 -I -S -c {remote.q(_TURN_PY)} pipe 2>/dev/null"
    return s


def hosts():
    return {n: h for n, h in remote.hosts().items() if h["agent"] == "agy"}


def host_users(h):
    """The ssh user whose tmux sessions are the host's agy fleet (its one login)."""
    return [h.get("user")]


# ─── reading a host ────────────────────────────────────────────────────────

def _section(out, mark):
    """Text after `mark` up to whichever other section marker appears next."""
    _, sep, rest = out.partition(mark)
    if not sep:
        return ""
    for other in _ALL_MARKS:
        if other != mark:
            rest = rest.partition(other)[0]
    return rest


def _parse(out):
    panes, states = [], []
    head = out
    for mark in _ALL_MARKS:
        head = head.partition(mark)[0]
    tail = _section(out, _MARK)
    for ln in head.splitlines():
        p = ln.split(SEP)
        if len(p) < 7:
            continue
        try:
            created = int(p[6])
        except ValueError:
            created = 0
        panes.append({"session": p[0], "pane_id": p[1], "pane_pid": int(p[2]) if p[2].isdigit() else None,
                      "command": p[3], "attached": p[4] not in ("", "0"), "path": p[5], "created": created,
                      "tag": p[7] if len(p) > 7 else "", "start": p[8] if len(p) > 8 else "",
                      "project": p[9] if len(p) > 9 else "",
                      "activity": int(p[10]) if len(p) > 10 and p[10].isdigit() else 0})
    for ln in tail.splitlines():
        mt, _, body = ln.partition("\t")
        if not body.strip():
            continue
        try:
            d = json.loads(body)
        except ValueError:
            continue
        if isinstance(d, dict):
            d["_mtime"] = int(mt) if mt.isdigit() else 0
            states.append(d)
    return panes, states


def _parse_projects(out):
    """{name: path} of the project directories the list script printed."""
    found = {}
    for ln in _section(out, _PMARK).splitlines():
        ln = ln.strip()
        if ln.startswith("/") and SEP not in ln:
            found[os.path.basename(ln)] = ln
    return found


def _parse_turns(out):
    """{pane: rich turn dict, or legacy text/None/False} of the panes the turns
    section printed."""
    got = {}
    for ln in _section(out, _TMARK).splitlines():
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        if not (isinstance(d, dict) and d.get("pane")):
            continue
        if any(k in d for k in _RICH_TURN_KEYS):
            got[d["pane"]] = d if d.get("found") else False
        else:
            got[d["pane"]] = d.get("text") if d.get("found") else False
    return got


def _parse_screens(out):
    """{pane: [line, compacting]} of the panes the screens section printed."""
    got = {}
    for ln in _section(out, _SMARK).splitlines():
        try:
            d = json.loads(ln)
            got[d["pane"]] = [str(d["screen"][0]), bool(d["screen"][1])]
        except (ValueError, KeyError, TypeError, IndexError):
            continue
    return got


def read_host(h, user=None):
    """{panes, states, projects, user, error}: one ssh call. error is set (and the
    rest is empty) when the host cannot be reached."""
    user = user or h.get("user")
    try:
        out = _asked(h, user) or remote.run(h, _list_script(h), user=user).stdout
    except remote.RemoteError as e:
        return {"panes": [], "states": [], "projects": {}, "turns": {}, "screens": {}, "user": user, "error": str(e)}
    panes, states = _parse(out)
    return {"panes": panes, "states": states, "projects": _parse_projects(out),
            "turns": _parse_turns(out), "screens": _parse_screens(out), "user": user, "error": None}


# ─── the dashboard's lasting reader ────────────────────────────────────────
# One read is mostly the start of an ssh channel and of a Python. The dashboard asks every few
# seconds, so it keeps one of each per host (keep_readers); a command line reads in the plain way.
# Nothing is installed on the host: the reader ends with its ssh.

READER_RETRY_SECS = 30
READER_ANSWER_SECS = 5             # then the plain way, which says why the host does not answer
_readers = None                    # (host name, user) -> Reader; None: no lasting readers
_readers_lock = threading.Lock()


class Reader:
    END = b"@@clanker-agy-end@@\n"

    def __init__(self, h, user):
        self.sig, self.lock, self.tried = self.what(h), threading.Lock(), time.monotonic()
        cmd = " ".join(["exec python3 -I -S -c", *map(remote.q, (_TURN_PY, "serve", _FMT, h.get("projects_root") or ""))])
        self.proc = subprocess.Popen(remote.ssh_argv(h, user) + [cmd + " 2>/dev/null"], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)

    @staticmethod
    def what(h):
        return h.get("address"), h.get("projects_root")

    def ask(self, timeout):
        """One read as text, or None: this reader is no good any more."""
        with self.lock:
            if self.proc.returncode is not None:
                return None
            got, end, fd = bytearray(), time.monotonic() + timeout, self.proc.stdout.fileno()
            try:
                self.proc.stdin.write(b"\n")
                while not got.endswith(self.END):
                    if not select.select([fd], [], [], max(0.0, end - time.monotonic()))[0]:
                        raise OSError("no answer")
                    raw = os.read(fd, 1 << 18)
                    if not raw:
                        raise OSError("it has ended")
                    got += raw
            except OSError:
                self.stop()
                return None
        return got[:-len(self.END)].decode("utf-8", "replace")

    def stop(self):
        for f in (self.proc.stdin, self.proc.stdout):
            f.close()
        self.proc.kill()
        self.proc.wait()


def keep_readers(on):
    """The dashboard, at its start and its end."""
    global _readers
    old, _readers = _readers, {} if on else None
    for r in (old or {}).values():
        if r.proc.returncode is None:
            r.stop()


def _asked(h, user):
    """What the lasting reader of the host says, or None: read it in the plain way."""
    if _readers is None or remote.down_since(h, user):
        return None
    with _readers_lock:
        k, readers = (h["name"], user), _readers
        r = readers.get(k)
        if r is not None and r.sig != Reader.what(h):          # the registry names another place now
            r.stop()
            r = None
        if r is None or r.proc.returncode is not None:
            if r is not None and time.monotonic() - r.tried < READER_RETRY_SECS:
                return None
            try:
                r = readers[k] = Reader(h, user)
            except OSError:
                return None
    return r.ask(READER_ANSWER_SECS)


def projects(h, rd=None):
    """{name: directory on the host}: the directories found in its projects_root (one
    read of the host, `rd`), then the registry's `projects:` map, which wins."""
    return {**((rd or {}).get("projects") or {}), **h["projects"]}


def read_all(only=None):
    """[{host, user, panes, states, projects, error}] for every agy host, read in
    parallel (a slow host does not hold up the others)."""
    jobs = [h for n, h in hosts().items() if not only or n == only]
    if not jobs:
        return []
    need = {h["works_on"] for h in jobs if h.get("works_on")} - {h["name"] for h in jobs}
    extra = [h for n, h in hosts().items() if n in need]        # only for their project lists
    res = remote.in_parallel(lambda h: dict(read_host(h), host=h), jobs + extra)
    by = {r["host"]["name"]: r for r in res}
    for r in res:
        w = by.get(r["host"].get("works_on"))
        if w:
            r["projects"] = projects(w["host"], w)
    # devices last: a project resolves to the machine that holds it
    return sorted((r for r in res if r["host"]["name"] not in need), key=lambda r: bool(r["host"].get("works_on")))


def _project(projs, path):
    """The project of `path`: the deepest project directory that holds it."""
    best = (None, "")
    for n, root in projs.items():
        root = root.rstrip("/")
        if (path == root or path.startswith(root + "/")) and len(root) > len(best[1]):
            best = (n, root)
    return best[0]


def _subagent_summary(payload):
    """(running_count, running_roles, waiting_count, waiting_roles) from a state payload."""
    if not isinstance(payload, dict):
        return 0, [], 0, []
    subs = payload.get("subagents")
    running_roles, waiting_roles = [], []
    if isinstance(subs, list):
        for x in subs:
            if not isinstance(x, dict):
                continue
            st = x.get("status")
            label = " ".join(str(x.get("role") or x.get("name") or x.get("type") or "").split())[:80]
            if st in WAITING_SUBAGENT_STATES:
                waiting_roles.append(label)
            elif st in RUNNING_SUBAGENT_STATES:
                running_roles.append(label)
    rc = len(running_roles)
    wc = len(waiting_roles)
    try:
        rc = max(rc, int(payload.get("running_count") or 0))
    except (TypeError, ValueError):
        pass
    try:
        wc = max(wc, int(payload.get("waiting_count") or 0))
    except (TypeError, ValueError):
        pass
    return rc, running_roles, wc, waiting_roles


def _rank(state):
    """Urgency rank of a clanker state (lower = more urgent)."""
    from fleet import RANK
    return RANK.get(state, 9)


def pane_state(p, states):
    """The newest payload written from pane `p` since its session started, or None."""
    best = None
    for s in states:
        if s.get("pane") != p["pane_id"]:
            continue
        at = s.get("at") or s.get("_mtime") or 0
        if p["created"] and at + 1 < p["created"]:
            continue                       # from an earlier pane with the same id
        if best is None or at > (best.get("at") or best.get("_mtime") or 0):
            best = s
    return best


def _task_count(payload):
    """Number of running background tasks reported in an agy status payload."""
    if not isinstance(payload, dict):
        return 0
    try:
        return max(0, int(payload.get("task_count") or 0))
    except (TypeError, ValueError):
        return 0


def classify(p, st):
    """(clanker state, is agy): what pane `p` runs, from its command and payload."""
    if p["command"] in AGY_COMMANDS:
        if not st:
            return "unknown", True
        payload = st.get("state") or {}
        if payload.get("tool_confirmation_pending"):
            return "decision", True
        running_cnt, _, waiting_cnt, _ = _subagent_summary(payload)
        if waiting_cnt > 0:
            return "decision", True
        if payload.get("agent_state") == "idle" and (running_cnt > 0 or _task_count(payload) > 0):
            return "working", True
        return STATE.get(payload.get("agent_state"), "working"), True
    if p["command"] in SHELLS:
        return "shell", False
    return "other", False


def _default_transcript(cid):
    if cid and "/" not in str(cid) and ".." not in str(cid):
        return f"~/.gemini/antigravity-cli/brain/{cid}/.system_generated/logs/transcript.jsonl"
    return None


def kept_sessions(h):
    """{session: record} of the sessions last seen on device h (agy_accounts.watch)."""
    if not h.get("works_on"):
        return {}
    import agy_accounts
    return {n: k for n, k in agy_accounts._kept().items()
            if k.get("host") == h["name"] and not k.get("taken_over")}


def _away(h, r, now):
    """Rows for the sessions of a device that does not answer: `clanker open <session>
    <account>` continues one from its transcript, which is on the work machine."""
    return [{"name": n, "panes": 0, "claude": 0, "agy": 1, "slots": [h["account"]] if h.get("account") else [],
             "since_s": max(0, now - (k.get("at") or now)), "attached": False, "dir": k.get("dir") or "",
             "session_ids": [k["conversation"]], "agent": "agy", "host": h["name"], "user": r["user"], "remote": True,
             "project": k.get("project"), "model": None, "ctx": None, "email": None, "commands": [], "agents": 0,
             "tasks": 0, "waiting_subagents": [], "turn_unwritten": False, "pane_id": None,
             "conversation_id": k["conversation"], "transcript_path": None, "tag": TAG, "state": "away",
             "detail": f"{h['name']} does not answer", "substate": "", "stuck": False}
            for n, k in kept_sessions(h).items()]


def _outside(r, projs):
    """The agy processes of a host that run in a terminal outside tmux, as panes: they can be
    read (their transcript), not opened, like a Claude outside tmux (serve.paneless_sessions)."""
    out = []
    for st in r["states"]:
        pane = str(st.get("pane") or "")
        if pane.startswith("pid-"):
            cwd = str((st.get("state") or {}).get("cwd") or "")
            base = _project(projs, cwd) or os.path.basename(cwd) or "session"
            out.append({"session": f"{_slug(base)[:40]}-{pane}-agy", "pane_id": pane, "pane_pid": int(pane[4:]),
                        "command": "agy", "attached": False, "path": cwd, "created": 0, "tag": TAG, "start": cwd,
                        "project": "", "activity": 0})
    return out


def rows(now=None, reads=None, outside=False):
    """One row per remote tmux session, shaped like lib/fleet.py rows plus agent,
    host, user, model, ctx and the payload's fields; and [{host, error}] for hosts
    that did not answer. outside: also each agy that runs outside tmux (`outside` True)."""
    now = now or time.time()
    reads = read_all() if reads is None else reads
    out, down = [], []
    for r in reads:
        h = r["host"]
        if r["error"]:
            down.append({"host": h["name"], "user": r["user"], "error": r["error"]})
            out += _away(h, r, now)
            continue
        by = {}
        projs = projects(h, r)
        screens = r.get("screens") or {}
        for p in r["panes"] + (_outside(r, projs) if outside else []):
            if (p.get("session") or "").startswith("clanker-web-"):
                continue                    # grouped WebUI attach sessions share the target's panes
            st = pane_state(p, r["states"])
            state, is_agy = classify(p, st)
            row = by.setdefault(p["session"], {
                "name": p["session"], "panes": 0, "claude": 0, "agy": 0, "states": [],
                "slots": [h["account"]] if h.get("account") else [],
                "since_s": None, "attached": False, "dir": p["path"], "session_ids": [],
                "agent": "agy", "host": h["name"], "user": r["user"], "remote": True,
                "project": None, "model": None, "ctx": None, "email": None, "commands": [],
                "details": {}, "substates": {}, "agents": 0, "tasks": 0, "waiting_subagents": [],
                "turn_unwritten": False, "turn_end": None, "pane_id": None, "conversation_id": None,
                "transcript_path": None, "_panes_meta": [], "screen": "",
                "activity": None, "outside": p["pane_id"].startswith("pid-")})
            row["panes"] += 1
            row["attached"] = row["attached"] or p["attached"]
            row["commands"].append(p["command"])
            # the project is where clanker started the session (its session_path), not
            # where a pane went later (a person may cd to another project in a window)
            row["project"] = row["project"] or p.get("project") or _project(projs, p.get("start") or p["path"])
            row["tag"] = row.get("tag") or p.get("tag")
            row["activity"] = p.get("activity") or row["activity"]
            line, compacts = screens.get(p["pane_id"]) or ("", False)
            if line and (is_agy or not row["screen"]):
                row["screen"] = line
            if not is_agy:
                continue
            row["agy"] += 1
            payload = (st or {}).get("state") or {}
            running_cnt, running_roles, waiting_cnt, waiting_roles = _subagent_summary(payload)
            task_cnt = _task_count(payload)
            row["agents"] += running_cnt
            row["tasks"] += task_cnt
            for wr in waiting_roles:
                if wr and wr not in row["waiting_subagents"]:
                    row["waiting_subagents"].append(wr)
            turn = (r.get("turns") or {}).get(p["pane_id"], False)
            turn_dict = turn if isinstance(turn, dict) else None
            if (state == "working" and payload.get("agent_state") == "tool_use"
                    and turn_dict and turn_dict.get("ask_question")):
                state = "decision"          # its question form holds the session
            detail, substate = "", ""
            pane_unwritten = False
            if state == "waiting":
                # at rest: done, or what it asks / errored / canceled (lib/turns.py). No
                # transcript found → waiting, the reason unknown
                if turn is not False:
                    import turns
                    state, detail = turns.agy_turn(turn)
                    if state == "waiting":
                        if turn_dict and turn_dict.get("ask_question"):
                            substate = "question"
                        elif turn_dict and str(turn_dict.get("status") or "").upper() in ("CANCELED", "CANCELLED"):
                            substate = "canceled"
                        elif detail.endswith("?") or (
                            turns.structured_tag((turn_dict or {}).get("text") if turn_dict else (turn if isinstance(turn, str) else ""))
                            or (None,)
                        )[0] == "question":
                            substate = "question"
                    elif state in ("error", "limit"):
                        substate = state
                    if turn_dict and turn_dict.get("pending_user"):
                        pane_unwritten = True
                if payload.get("agent_state") == "reviewing" and state in ("done", "waiting") and not substate:
                    substate = "review"
            elif state == "decision":
                if (payload.get("agent_state") == "authenticating"
                        and not payload.get("tool_confirmation_pending") and waiting_cnt == 0):
                    substate = "authenticating"
                    detail = "sign in required"
                else:
                    substate = "decision"
                    pending_tool = (turn_dict.get("ask_question") or turn_dict.get("pending_tool")) if turn_dict else None
                    if pending_tool:
                        detail = str(pending_tool)
                    elif waiting_roles:
                        first_w = next((x for x in waiting_roles if x), "")
                        detail = f"subagent waiting: {first_w}" if first_w else "subagent waiting for approval"
                    elif waiting_cnt > 0:
                        detail = "subagent waiting for approval"
                    else:
                        detail = "tool confirmation pending"
            elif state == "error":
                substate = "error"
                if turn_dict:
                    if turn_dict.get("error_msg") or str(turn_dict.get("status") or "").upper() == "ERROR":
                        import turns
                        t_state, t_detail = turns.agy_turn(turn_dict)
                        if t_state in ("limit", "error"):
                            state, substate, detail = t_state, t_state, t_detail
                    elif turn_dict.get("text"):
                        import turns
                        detail = turns.last_line(turn_dict["text"])
            elif state == "working":
                if payload.get("agent_state") == "idle" and (running_cnt > 0 or task_cnt > 0):
                    if running_cnt > 0:
                        substate = "subagents"
                        first_r = next((x for x in running_roles if x), "")
                        noun = "subagent" if running_cnt == 1 else "subagents"
                        extra = f", {task_cnt} task{'s' if task_cnt != 1 else ''}" if task_cnt > 0 else ""
                        detail = f"{running_cnt} {noun}{extra} running" + (f": {first_r}" if first_r else "")
                    else:
                        substate = "tasks"
                        tnoun = "background task" if task_cnt == 1 else "background tasks"
                        detail = f"{task_cnt} {tnoun} running"
                elif compacts:
                    substate = "compacting"
            row["states"].append(state)
            row["turn_end"] = row["turn_end"] or (turn_dict or {}).get("turn_end")
            if detail:
                row["details"].setdefault(state, detail)
            if substate:
                row["substates"].setdefault(state, substate)
            at = (st or {}).get("at")
            if at:
                age = max(0, now - at)
                row["since_s"] = age if row["since_s"] is None else min(row["since_s"], age)
            cid = payload.get("conversation_id") or None
            if cid and cid not in row["session_ids"]:
                row["session_ids"].append(cid)
            tpath = (turn_dict.get("transcript_path") if turn_dict else None) or _default_transcript(cid)
            row["_panes_meta"].append((_rank(state), p["pane_id"], cid, tpath, pane_unwritten))
            m = payload.get("model") or {}
            row["model"] = row["model"] or (m.get("display_name") or m.get("id") if isinstance(m, dict) else None)
            cw = payload.get("context_window") or {}
            if isinstance(cw.get("used_percentage"), (int, float)):
                row["ctx"] = cw["used_percentage"]
            row["email"] = row["email"] or payload.get("email")
            row["dir"] = payload.get("cwd") or (projs.get(row["project"]) if h.get("works_on") else None) or p["path"]
        for row in by.values():
            if not row["agy"] and not row["tag"] and not row["name"].endswith("-agy"):
                continue                    # the host's other tmux sessions are not clanker's
            row["state"] = min(row["states"], key=_rank) if row["states"] else "shell"
            row["detail"] = row.pop("details").get(row["state"], "")
            row["substate"] = row.pop("substates").get(row["state"], "")
            meta = row.pop("_panes_meta")
            if meta:
                best = min(meta, key=lambda x: x[0])
                row["pane_id"] = best[1]
                row["conversation_id"] = best[2] or (row["session_ids"][0] if row["session_ids"] else None)
                row["transcript_path"] = best[3] or _default_transcript(row["conversation_id"])
                row["turn_unwritten"] = best[4]
            else:
                row["conversation_id"] = row["session_ids"][0] if row["session_ids"] else None
                row["transcript_path"] = _default_transcript(row["conversation_id"])
            row["stuck"] = row["state"] == "working" and (row["since_s"] or 0) > STUCK_S
            del row["states"]
            out.append(row)
    return out, down


# ─── quota ─────────────────────────────────────────────────────────────────

def _bucket_kind(bid):
    b = str(bid).lower()
    if "week" in b or "7d" in b or "seven" in b:
        return "seven_day"
    if "5h" in b or "five" in b or "hour" in b:
        return "five_hour"
    return None


def quota_of(payload):
    """The payload's quota as [{id, kind, used, remaining_amount, reset_time, disabled}]:
    used = 1 - remaining_fraction (None when the bucket gives an amount instead)."""
    out = []
    q = payload.get("quota") if isinstance(payload, dict) else None
    if not isinstance(q, dict):
        return out
    for bid, b in q.items():
        if not isinstance(b, dict):
            continue
        rf = b.get("remaining_fraction")
        used = round(1 - float(rf), 4) if isinstance(rf, (int, float)) else None
        out.append({"id": bid, "kind": _bucket_kind(bid), "used": used,
                    "remaining_amount": b.get("remaining_amount"), "reset_time": b.get("reset_time"),
                    "disabled": bool(b.get("disabled"))})
    return out


def quota_time(st):
    """When the quota in a session's state file was true. agy re-runs its statusline for a resize
    too, with the quota it last heard, so the file's own time is not it: the script on the host keeps
    `quota_at`. Without it (an older script): never later than a bucket's reset that has passed."""
    at = usage_figures.number(st.get("at"))
    if usage_figures.number(st.get("quota_at")):
        return st["quota_at"]
    resets = [w["resets_at"] for w in usage_figures.windows_in(st["state"].get("quota")).values()]
    return min([at] + [r for r in resets if r and r <= at]) if at else None


def _usage_cache_path():
    return os.path.join(os.environ.get("CLANKER_DATA", "/data/clanker"), "cache", "agy-usage.json")


def fetch_usage(h):
    """Ask the host's agy itself (`agy usage --json`, agy 1.6: no model call, ~2 s) and keep the
    answer for usage(). Returns an error text or None. An agy without the command is not run:
    it would take the word for a prompt."""
    a = agy_path(h)
    try:
        p = remote.run(h, f'"{a}" --help 2>&1 | grep -qE "^ +usage " || {{ echo "this agy has no usage command"; exit 3; }}; '
                          f'timeout 40 "{a}" usage --json </dev/null 2>&1', user=h.get("user"), timeout=60)
        ans, err = None, None
        try:
            ans = json.loads(p.stdout)
        except ValueError:
            err = (p.stdout or p.stderr or "").strip()[:160] or f"rc {p.returncode}, no answer"
        if ans is not None and not usage_figures.windows_in(ans):
            ans, err = None, "its answer has no quota bucket that clanker can read"
    except remote.RemoteError as e:
        ans, err = None, str(e)
    path, now = _usage_cache_path(), time.time()
    cache = usage_figures.read_json(path)
    cache[h["name"]] = dict(cache.get(h["name"]) or {}, tried_at=now, error=err,
                            **({"at": now, "answer": {"command": ans["command"]}} if ans else {}))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(cache, f)
    os.replace(tmp, path)
    return err


def usage(reads=None, sess_rows=()):
    """One dict per agy host (its one login), shaped like accounts slots for
    lib/fleet.py, with id "agy": {id, agent, host, user, email, plan, usable, why,
    warnings, quota, sessions, home} and the figure fields of lib/usage_figures.py:
    5h and 7d are the tightest bucket of that kind, `windows` has every bucket."""
    reads = read_all() if reads is None else reads
    asked = usage_figures.read_json(_usage_cache_path())
    count = {}
    for r in sess_rows:
        if r.get("agent") == "agy":
            count[r["host"]] = count.get(r["host"], 0) + 1
    out = []
    for name, h in hosts().items():
        rd = next((r for r in reads if r["host"]["name"] == name), None)
        mine = [st for st in (rd or {}).get("states", []) if isinstance(st.get("state"), dict)]
        mine.sort(key=lambda st: st.get("at") or 0)
        latest = mine[-1]["state"] if mine else {}
        who = next((st["state"] for st in reversed(mine) if st["state"].get("email")), {})
        # one login: a session that still shows another one's quota does not count
        same = [st for st in mine if st["state"].get("email") in (None, who.get("email"))]
        for st in same:                          # a payload without quota (before the first answer) erases nothing
            if st["state"].get("quota") is None and isinstance(st.get("last_quota"), dict):
                st["state"] = dict(st["state"], quota=st["last_quota"])
        with_q = sorted((st for st in same if st["state"].get("quota") is not None), key=lambda st: quota_time(st) or 0)
        buckets = quota_of(with_q[-1]["state"] if with_q else {})
        reports = [usage_figures.report("live", quota_time(st), usage_figures.windows_in(st["state"]["quota"]), "all")
                   for st in with_q]
        own = asked.get(name) or {}
        if own.get("at"):
            reports.append(usage_figures.report("agy usage", own["at"], usage_figures.windows_in(own.get("answer")), "all"))
        fig = usage_figures.fields(usage_figures.merge(reports), usage_figures.tightest)
        why = ""
        if rd is None:
            why = "not read"
        elif rd["error"]:
            why = f"host unreachable: {rd['error']}"
        warn = []
        if latest.get("agent_state") == "authenticating":
            warn.append("not signed in: agy asks for a Google sign-in (the owner signs in: clanker open <session>)")
        elif not fig["figure_at"] and not why:
            warn.append("no quota figure yet" + ("" if mine else " (no session has run the statusline)"))
        elif fig["stale"]:
            warn.append(f"usage not known since {fig['figure_at']}")
        out.append(usage_figures.with_sessions(
            {"id": h.get("account") or "agy", "agent": "agy", "host": name, "user": h.get("user"),
             "email": who.get("email"), "plan": who.get("plan_tier"),
             "status": "live" if not why else "unreachable", "usable": not why, "why": why,
             "warnings": warn, "quota": buckets, "home": False, **fig},
            count.get(name, 0), usage_figures.tightest))
    return out


# ─── names ─────────────────────────────────────────────────────────────────

def _slug(s):
    return re.sub(r"[^A-Za-z0-9_-]+", "-", s).strip("-") or "session"


def session_names(reads=None):
    """{name: (host, user)} of every agy session clanker can see."""
    rs, _down = rows(reads=reads)
    return {r["name"]: (r["host"], r["user"]) for r in rs}


def project_sessions(rs, host_name, project):
    """The agy sessions (rows) of `project` on host `host_name` (or a set of hosts: the
    accounts that work on one machine), the one a person was in last first."""
    on = {host_name} if isinstance(host_name, str) else host_name
    mine = [r for r in rs if r["host"] in on and r.get("project") == project]
    return sorted(mine, key=lambda r: (not r["attached"], r["since_s"] if r["since_s"] is not None else 1e12))


def new_name(project, label, taken):
    """The new session's name, which ends in -agy (operator 2026-12-08): the words
    given (pentest → pentest-agy), else the project's (music-bot-agy); -2-agy, -3-agy
    … while `taken` (every session here and on the hosts) has it. ValueError when the
    words end in -cc."""
    import session_flow as sf
    if label:
        _name, err = sf.with_agent(" ".join(label), "agy")
        if err:
            raise ValueError(err)
    return sf.unique_name(" ".join(label) if label else project, "agy", taken)


# ─── start, attach, close ──────────────────────────────────────────────────

DEVICE_PY = "$HOME/.clanker-agy/agy-device.py"     # lib/agy_tunnel.py installs it on a device


class StartError(Exception):
    """agy did not start, or not with the conversation it was given."""


def agy_path(h):
    p = h.get("command") or DEFAULT_AGY
    return "$HOME" + p[1:] if p.startswith("~") else p


def launch_line(h, resume=None, prompt=None):
    """The agy command line clanker runs on the host. resume: a conversation id
    (`--conversation <id>`), True (`--continue`: the newest conversation in that
    directory; agy has no picker flag — the picker is /resume inside agy), or None."""
    launch = h.get("launch") or {}
    args = launch.get("args") if isinstance(launch.get("args"), list) else DEFAULT_ARGS
    settings = launch.get("settings") if isinstance(launch.get("settings"), dict) else DEFAULT_SETTINGS
    # its own temp folder: hooks/session-temp.py empties it (a device has one already)
    words = ([f"python3 {DEVICE_PY} run"] if h.get("works_on") else
             ['TMPDIR="${TMPDIR:-$(mktemp -d /tmp/ses-XXXXXXXX)}"', agy_path(h)]) + [remote.q(a) for a in args]
    if settings:
        words += ["--settings", remote.q(json.dumps(settings, separators=(",", ":")))]
    if resume is True:
        words.append("--continue")
    elif resume:
        words += ["--conversation", remote.q(resume)]
    if prompt:
        words += ["-i", remote.q(prompt)]
    return " ".join(words)


def resume_note(resume):
    if resume is True:
        return " (agy --continue: its newest conversation here; /resume inside agy lists them all)"
    return f" (conversation {resume})" if resume else ""


def local_names():
    """Every name a local `clanker open` resolves: tmux sessions and projects here."""
    import fleet
    names = set(fleet.session_names())
    try:
        import session_flow
        names |= set(session_flow.projects())
    except Exception:
        pass
    return names


def _inner(h, cwd, resume=None, prompt=None):
    """What the session's pane runs: agy, then a shell, so that the session stays when
    agy exits (as a Claude session does; close ends it). `set -m`: agy gets its own
    process group, the terminal's foreground one, so tmux names the pane `agy` (without
    it the `sh -c` wrapper leads the group and the pane reads as bash; walk 2026-11-20)."""
    line = launch_line(h, resume, prompt)
    if not h.get("works_on"):
        return "set -m; " + line + '; exec "${SHELL:-/bin/bash}" -l'
    # a device: agy-device.py enters the work machine's directory; a shell of the device
    # itself is never what a person wants there, so a small prompt waits instead
    env = f"CLANKER_AGY_CWD={remote.q(cwd)} CLANKER_SLOT={remote.q(h.get('account') or 'agy')}"
    return f"set -m; export {env}; {line}; exec -a sh python3 {DEVICE_PY} idle"


def start_session(h, name, cwd, project=None, resume=None, prompt=None, wait_conversation=False):
    """Start agy in the new tmux session `name` on host h. Returns the command its pane
    runs after START_WAIT at most. wait_conversation: also wait until agy reports the
    conversation `resume` (any, without one) and return the session's row that shows it,
    else raise StartError (the session is left to look at)."""
    t = remote.q("=" + name + ":")
    # -u and a UTF-8 locale: the ssh session's LANG may be C (CT 132), and agy draws
    # box glyphs; C.UTF-8 is built into every glibc since 2.35
    script = (f"tmux -u new-session -d -s {remote.q(name)} -c {'\"$HOME\"' if h.get('works_on') else remote.q(cwd)} "
              f"-x 200 -y 50 -e LANG=C.UTF-8 {remote.q(_inner(h, cwd, resume, prompt))} && "
              f"tmux set-option -t {t} {TAG_OPTION} {TAG} && "
              + (f"tmux set-option -t {t} {PROJECT_OPTION} {remote.q(project)} && " if project and h.get("works_on") else "")
              + _WAIT_AGY.format(t=t, n=int(START_WAIT * 2), cmds="|".join(AGY_COMMANDS)))
    try:
        p = remote.run(h, script, timeout=START_WAIT + 10, retry_down=True)
    except remote.RemoteError as e:
        raise StartError(str(e))
    if p.returncode != 0 and "cmd=" not in p.stdout:
        raise StartError(f"tmux on {h['name']} refused: {(p.stderr or p.stdout).strip()[:300]}")
    cmd = p.stdout.rsplit("cmd=", 1)[-1].strip()
    if wait_conversation:
        end = time.time() + RESUME_WAIT
        while True:
            row = inspect(name, host=h["name"])
            if row and row["agy"] and (resume in row["session_ids"] if resume else row["session_ids"]) and row["state"] not in ("error", "decision", "starting"):
                return row            # the caller uses this row: a second read may fail (one ssh call)
            if time.time() > end or (row and not row["agy"]):
                raise StartError(f"agy did not open the conversation on {h['name']}: " + pane_tail(h, name))
            time.sleep(1)
    return cmd


def pane_tail(h, name):
    """The last line a session's pane shows, for an error message."""
    try:
        p = remote.run(h, f"tmux capture-pane -p -t {remote.q('=' + name + ':')}", retry_down=True)
    except remote.RemoteError as e:
        return str(e)
    ln = [x.strip() for x in p.stdout.splitlines() if x.strip() and not x.startswith("agy has exited.")]
    return (ln[-1] if ln else "its pane is empty")[:200]


def kill_session(h, name):
    """Remove tmux session `name` on host h (by exact name); True when it is gone."""
    t = remote.q("=" + name)
    try:
        p = remote.run(h, f"tmux kill-session -t {t} 2>/dev/null; tmux has-session -t {t} 2>/dev/null && echo still "
                          "|| echo gone", retry_down=True)
    except remote.RemoteError:
        return False
    return "gone" in p.stdout


def create_project(h, name):
    """(directory, error): a new project on host h: <projects_root>/<name>, git init. A
    directory that exists is refused."""
    root = h.get("projects_root") or "~/projects"
    d = f"{_root_word(root)}/{remote.q(name)}"
    try:
        r = remote.run(h, f"[ -e {d} ] && {{ echo exists; exit 3; }}; mkdir -p {d} && git -C {d} init -q && echo made",
                       retry_down=True)
    except remote.RemoteError as e:
        return None, str(e)
    if r.returncode != 0:
        return None, f"'{name}' was not created on {h['name']}: " + (
            "it already exists" if r.returncode == 3 else (r.stderr or r.stdout).strip()[-300:])
    return f"{root}/{name}", None


# ─── the boot map: the sessions that a reboot of their host must not lose ───

BOOT_SCRIPT = "~/.config/clanker/agy-sessions.sh"       # on the host


def _boot_path():
    return os.path.join(os.environ.get("CLANKER_DATA", "/data/clanker"), "agy-boot.json")


def boot_map():
    """{session: {host, project, dir}} of the agy sessions that `close` has not ended. It is
    kept on this box; a host with the boot unit of `clanker sync --host` has its part as BOOT_SCRIPT."""
    try:
        with open(_boot_path()) as f:
            d = json.load(f)
        return {n: e for n, e in d.items() if isinstance(e, dict) and e.get("host") and e.get("dir")}
    except (OSError, ValueError, AttributeError):
        return {}


def _shell_line(h, name, e):
    """The shell text that brings back one mapped session on host h as a plain shell, unless it is there."""
    t = remote.q("=" + name + ":")
    where = '"$HOME"' if h.get("works_on") else remote.q(e["dir"])
    pane = " " + remote.q(f"exec -a sh python3 {DEVICE_PY} idle") if h.get("works_on") else ""
    return (f"d={where}; [ -d \"$d\" ] || d=$HOME; tmux has-session -t {t} 2>/dev/null || {{ "
            f"\"$t\" -u new-session -d -s {remote.q(name)} -c \"$d\" -x 200 -y 50 -e LANG=C.UTF-8{pane} && "
            f"tmux set-option -t {t} {TAG_OPTION} {TAG}"
            + (f" && tmux set-option -t {t} {PROJECT_OPTION} {remote.q(e['project'])}" if e.get("project") else "") + "; }\n")


# tmux-continuum restores the saved sessions when a server starts, and gives up when it sees more than one process whose
# command begins with "tmux". So: wait for the plugins, bring back one session (it can start the server, and "$t", a full
# path, is not counted), wait again, then the rest.
# The brackets keep pgrep from finding the shell that has this text in its command line.
_WAIT = ("t=$(command -v tmux); w() { for i in $(seq 60); do sleep 1; pgrep -u \"$(id -u)\" -f 'tmux-[c]ontinuum/|tmux-[r]esurrect/|/[t]pm/' "
         ">/dev/null || return 0; done; }\n")


def _shell_lines(h, entries):
    """The shell text that brings back the sessions {name: entry} on host h, next to a restore by tmux-continuum."""
    first, *rest = [_shell_line(h, n, e) for n, e in sorted(entries.items())] or [""]
    return _WAIT + "w\n" + first + "w\n" + "".join(rest)


def boot_script(h):
    """What the boot unit of host h runs (lib/agy_setup.py): its part of the boot map, as ~/.tmux-startup.sh is on this box."""
    mine = {n: e for n, e in boot_map().items() if e["host"] == h["name"]}
    return ("#!/bin/bash\n# Made by clanker (lib/agy.py): do not edit. Runs at boot (clanker-agy-sessions.service): each mapped agy session\n"
            "# that tmux-resurrect did not bring back becomes a plain shell in its directory. It never starts agy.\n"
            + _shell_lines(h, mine) + "exit 0\n")


def _push_boot(names):
    """Give each named host its new boot script, when `clanker sync --host` put one there."""
    for h in (h for n, h in hosts().items() if n in names):
        try:
            p = remote.run(h, f"f={BOOT_SCRIPT}; [ ! -e $f ] || {{ cat > $f.tmp && chmod 755 $f.tmp && mv $f.tmp $f; }}",
                           input=boot_script(h), retry_down=True)
            why = p.stderr.strip()[-200:] if p.returncode else ""
        except remote.RemoteError as e:
            why = str(e)
        if why:
            print(f"warning: {h['name']} keeps an old list of the sessions for its next boot ({why}) — "
                  f"clanker sync --host {h['name']} --apply", file=sys.stderr)


def _boot_edit(change):
    """Apply change(map) to the boot map, under its lock."""
    import fcntl
    try:
        os.makedirs(os.path.dirname(_boot_path()), exist_ok=True)
        with open(_boot_path() + ".lock", "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            d = boot_map()
            was = json.loads(json.dumps(d))
            change(d)
            if d != was:
                tmp = f"{_boot_path()}.{os.getpid()}"
                with open(tmp, "w") as f:
                    json.dump(d, f, indent=1, sort_keys=True)
                os.replace(tmp, _boot_path())
                _push_boot({e["host"] for m in (was, d) for n, e in m.items() if was.get(n) != d.get(n)})
    except OSError as e:
        print(f"warning: the boot map of the agy sessions was not updated ({e})", file=sys.stderr)


def keep(name, host, directory, project=None):
    _boot_edit(lambda d: d.update({name: {"host": host, "dir": directory, "project": project}}))


def keep_rows(rs):
    """The sessions that run now and are not in the map (started by hand, or before it)."""
    new = [r for r in rs if r["state"] != "away" and not r["outside"] and r["dir"]]
    if {r["name"] for r in new} - set(boot_map()):
        _boot_edit(lambda d: [d.setdefault(r["name"], {"host": r["host"], "dir": r["dir"], "project": r["project"]})
                              for r in new])


def forget(name):
    if name in boot_map():
        _boot_edit(lambda d: d.pop(name, None))


def resurrect(dry_run=False, reads=None):
    """Bring back every mapped session that its host has lost (a reboot, a tmux that ended), as
    a plain shell in its directory: agy starts in it on demand (`clanker open <name>`), as
    Claude does in a session of this box. 0 when each one is there after, or none is mapped."""
    reads = read_all() if reads is None else reads
    if not dry_run:
        keep_rows(rows(reads=reads)[0])
    bad = 0
    for r in reads:
        h = r["host"]
        mine = {n: e for n, e in boot_map().items() if e["host"] == h["name"]}
        if r["error"]:
            if mine:
                print(f"[resurrect] {h['name']} cannot be reached: {r['error']}", file=sys.stderr)
                bad = 1
            continue
        there = {p["session"] for p in r["panes"]}
        lost = sorted(set(mine) - there)
        print(f"[resurrect] {h['name']}: {len(mine) - len(lost)} of {len(mine)} mapped agy sessions alive"
              + (f"; missing: {', '.join(lost)}" if lost else ""))
        if dry_run or not lost:
            continue
        script = _shell_lines(h, {n: mine[n] for n in lost})
        try:
            remote.run(h, script, timeout=150, retry_down=True)
            left = set(lost) - {p["session"] for p in read_host(h)["panes"]}
        except remote.RemoteError as e:
            print(f"[resurrect] {h['name']}: {e}", file=sys.stderr)
            left = set(lost)
        if left:
            print(f"[resurrect] FAILED on {h['name']}: {', '.join(sorted(left))}", file=sys.stderr)
            bad = 1
        else:
            print(f"[resurrect] {h['name']}: brought back {len(lost)} as shells (agy on demand: clanker open <session>)")
    return bad


def start(host_name, project, label=(), prompt=None, resume=None):
    """Start agy in a new tmux session on host `host_name`, in the project's
    directory there. Returns (name or None, message)."""
    h = hosts().get(host_name)
    if not h:
        return None, f"no Antigravity host '{host_name}'"
    reads = read_all()                             # every agy host and user: one namespace
    rd = next(r for r in reads if r["host"]["name"] == h["name"])
    if rd["error"]:
        return None, f"{h['name']} cannot be reached: {rd['error']}"
    projs = projects(h, rd)
    cwd = projs.get(project)
    if not cwd:
        have = ", ".join(sorted(projs)) or "none"
        return None, f"project '{project}' has no directory on {h['name']} (projects there: {have})"
    taken = {p["session"] for p in rd["panes"]} | local_names()
    for other in reads:
        taken |= {p["session"] for p in other["panes"]} | set(kept_sessions(other["host"]) if other["error"] else ())
    try:
        name = new_name(project, list(label), taken)
    except ValueError as e:
        return None, str(e)
    try:
        cmd = start_session(h, name, cwd, project=project, resume=resume, prompt=prompt)
    except StartError as e:
        return None, str(e)
    _audit("session-started", name, {"agent": "agy", "host": h["name"],
                                      "project": project, "cwd": cwd, "resume": resume})
    keep(name, h["name"], cwd, project)
    if cmd in AGY_COMMANDS:
        return name, f"started '{name}' on {h['name']}: agy runs in {cwd}{resume_note(resume)}"
    return name, (f"started '{name}' on {h['name']} in {cwd}, but agy is not running yet "
                  f"(the pane runs {cmd or 'nothing'}) — look: clanker open {name}")


def rename(name, new, project=None, host=None, record=True):
    """Rename remote session `name` to `new` IN PLACE (operator 2026-12-08: agy and
    every pane keep running; an attached terminal follows). Tags it as clanker's
    agy session and, with `project`, records the project it works for. old → new is
    recorded (session_flow.record_rename), so the old name still resolves. Returns
    (ok, message)."""
    import session_flow
    row = inspect(name, host=host)
    if row is None:
        return False, f"no Antigravity session named '{name}'"
    h = remote.hosts()[row["host"]]
    t = remote.q("=" + new + ":")
    script = (f"tmux has-session -t {remote.q('=' + new)} 2>/dev/null && {{ echo taken; exit 3; }}; "
              f"tmux rename-session -t {remote.q('=' + name)} {remote.q(new)} && "
              f"tmux set-option -t {t} {TAG_OPTION} {TAG}")
    if project:
        script += f" && tmux set-option -t {t} {PROJECT_OPTION} {remote.q(project)}"
    try:
        p = remote.run(h, script, user=row["user"], retry_down=True)
    except remote.RemoteError as e:
        return False, str(e)
    if p.returncode == 3:
        return False, f"cannot rename '{name}': '{new}' exists on {h['name']}"
    if p.returncode != 0:
        return False, f"tmux on {h['name']} refused to rename '{name}': {(p.stderr or p.stdout).strip()[:300]}"
    if record:                            # False: `name` goes on to mean another session
        session_flow.record_rename(name, new, host=h["name"])
    forget(name)
    keep(new, h["name"], row["dir"], project or row["project"])
    _audit("session-renamed", new, {"agent": "agy", "host": h["name"], "was": name, "project": project})
    return True, f"renamed '{name}' → '{new}' on {h['name']} (agy keeps running)"


def relaunch(name, resume=None, host=None):
    """Start agy again in session `name`, whose agy has exited (its pane is the kept
    shell), as `clanker open` starts Claude in a kept shell. The line is typed into
    the shell only (never into a running program, repo law 11). Returns (ok, message)."""
    row = inspect(name, host=host)
    if row is None:
        return False, f"no Antigravity session named '{name}'"
    if row["agy"]:
        return False, (f"agy already runs in '{name}'" + ("; to resume another conversation, close it first: "
                                                          f"clanker close {name}" if resume else ""))
    h = remote.hosts()[row["host"]]
    t = remote.q("=" + name + ":")
    line = launch_line(h, resume)
    # a device's pane holds agy-device.py's prompt, not a shell: agy replaces it
    go = (f"tmux respawn-pane -k -t {t} {remote.q(_inner(h, row['dir'], resume))}" if h.get("works_on") else
          f"tmux send-keys -t {t} -l {remote.q(line)} && tmux send-keys -t {t} Enter")
    script = (f"c=$(tmux display-message -p -t {t} '#{{pane_current_command}}'); "
              f"case \"$c\" in {'|'.join(SHELLS)}) ;; *) echo \"cmd=$c\"; exit 3;; esac; "
              f"{go} && "
              f"i=0; while [ $i -lt {int(START_WAIT * 2)} ]; do sleep 0.5; "
              f"c=$(tmux display-message -p -t {t} '#{{pane_current_command}}'); "
              f"case \"$c\" in {'|'.join(AGY_COMMANDS)}) break;; esac; i=$((i+1)); done; echo \"cmd=$c\"")
    try:
        p = remote.run(h, script, user=row["user"], timeout=START_WAIT + 10, retry_down=True)
    except remote.RemoteError as e:
        return False, str(e)
    cmd = p.stdout.rsplit("cmd=", 1)[-1].strip()
    if p.returncode == 3:
        return False, f"'{name}' runs {cmd or 'something'}, not a shell: nothing typed into it"
    _audit("session-started", name, {"agent": "agy", "host": row["host"], "resume": resume, "in": "kept shell"})
    if cmd in AGY_COMMANDS:
        return True, f"started agy in '{name}' (was its shell){resume_note(resume)}"
    return False, f"typed the agy line into '{name}', but the pane runs {cmd or 'nothing'} — look: clanker open {name}"


def attach_argv(host_name, name, user=None):
    h = remote.hosts()[host_name]
    # -u: UTF-8 even when the ssh session's locale says otherwise (agy draws box glyphs)
    return remote.ssh_argv(h, user, tty=True) + [f"tmux -u attach-session -t {remote.q('=' + name)}"]


def attach(name, reads=None):
    """Put a person at a terminal inside the remote session (ssh -t … tmux attach).
    Replaces this process. Returns (ok, message) when it does not."""
    names = session_names(reads)
    if name not in names:
        return False, f"no Antigravity session named '{name}'"
    host_name, user = names[name]
    argv = attach_argv(host_name, name, user)
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        import shlex
        return True, "run:  " + " ".join(shlex.quote(a) for a in argv)
    if os.environ.get("TMUX"):
        print(f"(tmux inside tmux: this terminal's tmux keeps its prefix; detach from {name} "
              "with the prefix pressed twice, then d)", file=sys.stderr)
    os.execvp(argv[0], argv)
    return True, ""


def inspect(name, reads=None, host=None):
    rs, down = rows(reads=reads)
    for r in rs:
        if r["name"] == name and host in (None, r["host"]):
            return r
    return None


def describe(row):
    what = {"working": "WORKING", "decision": "needs your decision", "waiting": "waiting for you",
            "done": "done (its turn finished)", "error": "erroring", "limit": "hit usage limit",
            "starting": "starting", "unknown": "state unknown (no statusline payload)"}
    lines = [f"close '{row['name']}' on {row['host']}:"]
    if row["agy"]:
        lines.append(f"  agy, {what.get(row['state'], row['state'])} "
                     f"({_ago(row['since_s'])}), {row['dir']}")
    if row.get("draft"):
        lines.append(f"  unsent text in its prompt box: {row['draft'][:120]}")
    others = [c for c in row["commands"] if c not in SHELLS and c not in AGY_COMMANDS]
    for o in others:
        lines.append(f"  also running: {o} — it is killed")
    if row["attached"]:
        lines.append("  a terminal is attached: it is detached")
    lines.append("  agy exits with /exit; the conversation stays with agy (agy -c in the same directory).")
    return "\n".join(lines)


def _ago(sec):
    from fleet import ago
    return ago(sec)


def draft(h, row):
    """The text that stands unsent in the prompt box of the session of `row` ("" when none)."""
    import promptbox
    t = remote.q(row["pane_id"])
    try:
        p = remote.run(h, f"tmux display-message -p -t {t} '#{{pane_width}}' && tmux -u capture-pane -e -p -t {t}",
                       user=row["user"], retry_down=True)
        width, _, screen = p.stdout.partition("\n")
        box = promptbox.find_box(screen)
        return promptbox.text_of(box, int(width), "agy") if box else ""
    except (remote.RemoteError, ValueError):
        return ""


def _empty_box(h, row):
    """Empty the prompt box of an agy at rest; True when it is empty. Ctrl-C leaves a draft where it
    is (agy 1.6.4), and /exit typed behind one goes to the model with it. Ctrl-U takes a line's text,
    then its line end (lib/promptbox.py)."""
    t = remote.q(row["pane_id"])
    for _try in range(6):
        text = draft(h, row)
        if not text:
            return True
        n = min(40, 2 * (text.count("\n") + len(text) // 40 + 2))
        remote.run(h, f"tmux send-keys -t {t} {'Down ' * n}C-e; sleep 0.1; tmux send-keys -t {t} {'C-u ' * n}; sleep 0.5",
                   user=row["user"], retry_down=True)
    return not draft(h, row)


def exit_agy(h, row, exit_wait=EXIT_WAIT):
    """agy in the session of `row` exits; the session and its shell stay. None, or what
    still runs. Raises RemoteError."""
    t = remote.q("=" + row["name"] + ":")
    half = max(1, int(exit_wait))          # 0.5 s polls: half the wait for each way out
    cmds = "|".join(AGY_COMMANDS)
    wait = (f"i=0; while [ $i -lt {half} ]; do sleep 0.5; "
            f"c=$(tmux display-message -p -t {t} '#{{pane_current_command}}' 2>/dev/null); "
            f"case \"$c\" in {cmds}) ;; *) break;; esac; i=$((i+1)); done; ")
    # agy at rest with an empty prompt box: /exit ends it (docs: /exit, alias /quit).
    # Signing in (a menu, a code prompt) or still running: /exit + Enter would pick a
    # menu item (walk 2026-11-20: it chose "Google OAuth"), so only Ctrl-C twice, which
    # exits when nothing runs (docs). The second way is also the fallback of the first.
    twice = f"tmux send-keys -t {t} C-c; sleep 0.3; tmux send-keys -t {t} C-c; "
    first = (f"tmux send-keys -t {t} C-c; sleep 0.5; tmux send-keys -t {t} -l /exit; tmux send-keys -t {t} Enter; "
             if row["state"] in ("waiting", "done") and _empty_box(h, row) else twice)
    exit_script = (
        f"c=$(tmux display-message -p -t {t} '#{{pane_current_command}}' 2>/dev/null); "
        f"case \"$c\" in {cmds}) {first}{wait}"
        f"case \"$c\" in {cmds}) {twice}{wait};; esac;; esac; "
        "echo \"cmd=$c\"")
    p = remote.run(h, exit_script, user=row["user"], timeout=exit_wait + 10, retry_down=True)
    cmd = p.stdout.rsplit("cmd=", 1)[-1].strip()
    return f"it still runs after {int(exit_wait)} s" if cmd in AGY_COMMANDS else None


def close(name, *, yes=False, force=False, confirm=None, exit_wait=EXIT_WAIT, progress=None):
    """End remote session `name`: agy exits (/exit), the tmux session is killed.
    Returns (rc, message): 0 closed, 1 refused or failed, 2 needs -y. Same rules as
    lib/session_flow.close: a working agy, unsent text in its prompt box or other programs
    refuse without --force, and so does another close or move of the session that runs."""
    import session_flow
    lk = session_flow._lock(name)
    if lk is None:
        return 1, f"a close or an account switch of '{name}' is running — try again when it ends"
    try:
        return _close_locked(name, yes, force, confirm, exit_wait, progress or (lambda _t: None))
    finally:
        lk.close()


def _close_locked(name, yes, force, confirm, exit_wait, say):
    row = inspect(name)
    if row is None:
        return 1, f"no Antigravity session named '{name}'"
    h = remote.hosts()[row["host"]]
    if row["agy"] and row["pane_id"]:
        row["draft"] = draft(h, row)
    summary = describe(row)
    why = []
    if row["state"] == "working":
        why.append(f"agy is working (no state change for {_ago(row['since_s'])})")
    if row.get("draft"):
        why.append("its prompt box holds unsent text")
    if any(c not in SHELLS and c not in AGY_COMMANDS for c in row["commands"]):
        why.append("other programs run in it")
    if why and not force:
        return 1, summary + "\nnot closed: " + "; ".join(why) + f"\n(close it anyway: clanker close {name} --force)"
    if not yes:
        if confirm is None:
            return 2, summary + f"\nnot a terminal: confirm with  clanker close {name} -y"
        if not confirm(summary):
            return 1, f"kept '{name}'"
    from session_switch import held_interrupts
    with held_interrupts(say):                  # a Ctrl-C must not leave agy ended and its session there
        return _end(h, row, name, force, bool(force and why), exit_wait, say)


def _end(h, row, name, force, forced, exit_wait, say):
    if row["agy"]:
        say(f"agy in '{name}' exits…")
    try:
        left = exit_agy(h, row, exit_wait) is not None
    except remote.RemoteError as e:
        return 1, f"'{name}' not closed: {e}"
    if left and not force:
        return 1, (f"agy in '{name}' did not exit within {int(exit_wait)} s — the session is left as it is; "
                   f"look at it: clanker open {name}")
    try:
        p = remote.run(h, f"tmux kill-session -t {remote.q('=' + name)}; tmux has-session -t {remote.q('=' + name)} "
                          "2>/dev/null && echo still || echo gone", user=row["user"], retry_down=True)
    except remote.RemoteError as e:
        return 1, f"'{name}' not killed: {e}"
    if "gone" not in p.stdout:
        return 1, f"tmux on {row['host']} did not kill '{name}' — it still runs"
    forget(name)
    _audit("session-closed", name, {"agent": "agy", "host": row["host"],
                                     "conversations": row["session_ids"], "cwd": row["dir"],
                                     "forced": forced})
    msg = [f"closed '{name}' on {row['host']}"]
    if left:
        msg.append("  agy did not exit: killed with the session")
    for cid in row["session_ids"]:
        proj = row.get("project")
        again = (f"clanker new agy {proj} --resume {cid}" if proj
                 else f"cd {row['dir']} && agy --conversation {cid}")
        msg.append(f"  conversation {cid} stays with agy — to continue it: {again}")
    return 0, "\n".join(msg)


def _audit(kind, name, data):
    try:
        from audit import log_change
        log_change(kind, name, data)
    except Exception:
        pass
