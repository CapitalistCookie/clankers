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
import sys
import time

import remote

STATE_DIR = "$HOME/.cache/agy-state"     # on the host, written by agy-statusline.py
DEFAULT_AGY = "$HOME/.local/bin/agy"     # the installer's default (antigravity.google/docs/getting-started)
# clanker knows its sessions on a host by this tmux session option (any value; sessions
# started before 2026-11-29 hold the old slot word "g1"). The name stays for them.
TAG_OPTION, TAG = "@clanker_slot", "agy"
# The project a session works for, when that is not the directory it started in (an
# in-place rename re-homes a session: model4301-2, whose agy runs in music-bot,
# became music-bot-agy on 2026-12-08). Without it: the session's start directory.
PROJECT_OPTION = "@clanker_project"
EXIT_WAIT = 20.0                         # s: how long close waits for agy to exit
START_WAIT = 10.0                        # s: how long start waits to see agy running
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
STATE = {"idle": "waiting", "working": "working", "tool_use": "working", "reviewing": "working",
         "initializing": "starting", "authenticating": "decision", "error": "decision"}

# A printable separator: in a non-UTF-8 locale (CT 132's ssh sessions run with LANG=C)
# tmux 3.5a prints a tab in -F output as "_" (walk 2026-11-20). tmux forbids ":" in
# session names; "|:|" in a path or command name is not expected.
SEP = "|:|"
_FMT = SEP.join(["#{session_name}", "#{pane_id}", "#{pane_pid}", "#{pane_current_command}",
                  "#{session_attached}", "#{pane_current_path}", "#{session_created}",
                  "#{@clanker_slot}", "#{session_path}", "#{@clanker_project}"])
_MARK = "@@clanker-agy-state@@"
_PMARK = "@@clanker-agy-projects@@"
_TMARK = "@@clanker-agy-turns@@"
# For each pane whose agy is idle: the text of its last answer (the newest
# PLANNER_RESPONSE with content in the conversation's transcript), so `ls` and the
# dashboard can tell done from asks-you (lib/turns.py). Run on the host with its
# python3 (agy's statusline needs it already); nothing is installed. agy 1.5.20 names
# ~/.gemini/antigravity/brain/... in the payload but writes ~/.gemini/antigravity-cli/
# brain/<conversation>/...: both are tried. One JSON line per pane: {pane, text}.
_TURN_PY = r"""
import glob, json, os
H = os.path.expanduser("~")
for f in glob.glob(H + "/.cache/agy-state/*.json"):
    try:
        d = json.load(open(f))
        s = d.get("state") or {}
        if s.get("agent_state") != "idle":
            continue
        cid = str(s.get("conversation_id") or "")
        c = [H + "/.gemini/antigravity-cli/brain/" + cid + "/.system_generated/logs/transcript.jsonl",
             str(s.get("transcript_path") or "")] if cid and "/" not in cid else []
        p = next((x for x in c if x and os.path.isfile(x)), None)
        text = None
        if p:
            with open(p, "rb") as fh:
                fh.seek(max(0, os.path.getsize(p) - 262144))
                lines = fh.read().splitlines()
            for ln in reversed(lines):
                try:
                    e = json.loads(ln)
                except ValueError:
                    continue
                if e.get("source") == "MODEL" and e.get("type") == "PLANNER_RESPONSE" and e.get("content"):
                    text = str(e["content"])[-4000:]
                    break
        # no conversation yet (a fresh agy at its prompt): found, no text = "no turn yet"
        print(json.dumps({"pane": d.get("pane"), "text": text, "found": bool(p) or not cid}))
    except Exception:
        pass
"""


def _root_word(root):
    """The host's projects root as one sh word; a leading ~ expands on the host."""
    if root == "~":
        return '"$HOME"'
    if root.startswith("~/"):
        return '"$HOME"/' + remote.q(root[2:])
    return remote.q(root)


def _list_script(h=None):
    """The one remote command that reads a host user: tmux panes, agy's state files
    and (when the host has a projects_root) the project directories."""
    s = (f"tmux list-panes -a -F {remote.q(_FMT)} 2>/dev/null; echo {_MARK}; "
         f"for f in {STATE_DIR}/*.json; do [ -f \"$f\" ] || continue; "
         "printf '%s\\t' \"$(stat -c %Y \"$f\")\"; head -c 262144 \"$f\" | tr -d '\\n'; echo; done")
    root = (h or {}).get("projects_root")
    if root:
        s += (f"; echo {_PMARK}; for d in {_root_word(root)}/*/; do "
              "[ -d \"$d\" ] && printf '%s\\n' \"${d%/}\"; done")
    s += f"; echo {_TMARK}; python3 -c {remote.q(_TURN_PY)} 2>/dev/null"
    return s


def hosts():
    return {n: h for n, h in remote.hosts().items() if h["agent"] == "agy"}


def host_users(h):
    """The ssh user whose tmux sessions are the host's agy fleet (its one login)."""
    return [h.get("user")]


# ─── reading a host ────────────────────────────────────────────────────────

def _parse(out):
    panes, states = [], []
    head, _, tail = out.partition(_MARK)
    tail = tail.partition(_PMARK)[0].partition(_TMARK)[0]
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
                      "project": p[9] if len(p) > 9 else ""})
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
    for ln in out.partition(_PMARK)[2].partition(_TMARK)[0].splitlines():
        ln = ln.strip()
        if ln.startswith("/") and SEP not in ln:
            found[os.path.basename(ln)] = ln
    return found


def _parse_turns(out):
    """{pane: last answer text or None} of the idle panes the turns section printed."""
    got = {}
    for ln in out.partition(_TMARK)[2].splitlines():
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("pane"):
            got[d["pane"]] = d.get("text") if d.get("found") else False
    return got


def read_host(h, user=None):
    """{panes, states, projects, user, error}: one ssh call. error is set (and the
    rest is empty) when the host cannot be reached."""
    user = user or h.get("user")
    try:
        p = remote.run(h, _list_script(h), user=user)
    except remote.RemoteError as e:
        return {"panes": [], "states": [], "projects": {}, "turns": {}, "user": user, "error": str(e)}
    panes, states = _parse(p.stdout)
    return {"panes": panes, "states": states, "projects": _parse_projects(p.stdout),
            "turns": _parse_turns(p.stdout), "user": user, "error": None}


def projects(h, rd=None):
    """{name: directory on the host}: the directories found in its projects_root (one
    read of the host, `rd`), then the registry's `projects:` map, which wins."""
    return {**((rd or {}).get("projects") or {}), **h["projects"]}


def read_all(only=None):
    """[{host, user, panes, states, projects, error}] for every agy host, read in
    parallel (a slow host does not hold up the others)."""
    from concurrent.futures import ThreadPoolExecutor
    jobs = [h for n, h in hosts().items() if not only or n == only]
    if not jobs:
        return []
    with ThreadPoolExecutor(max_workers=min(8, len(jobs))) as ex:
        res = list(ex.map(lambda h: dict(read_host(h), host=h), jobs))
    return res


def _project(projs, path):
    """The project of `path`: the deepest project directory that holds it."""
    best = (None, "")
    for n, root in projs.items():
        root = root.rstrip("/")
        if (path == root or path.startswith(root + "/")) and len(root) > len(best[1]):
            best = (n, root)
    return best[0]


def pane_state(p, states):
    """The newest payload written from pane `p` since its session started, or None."""
    best = None
    for s in states:
        if s.get("pane") != p["pane_id"]:
            continue
        at = s.get("at") or s.get("_mtime") or 0
        if p["created"] and at + 1 < p["created"]:
            continue                       # from an earlier pane with the same id
        if best is None or at > (best.get("at") or 0):
            best = s
    return best


def classify(p, st):
    """(clanker state, is agy): what pane `p` runs, from its command and payload."""
    if p["command"] in AGY_COMMANDS:
        if not st:
            return "unknown", True
        payload = st.get("state") or {}
        if payload.get("tool_confirmation_pending"):
            return "decision", True
        return STATE.get(payload.get("agent_state"), "working"), True
    if p["command"] in SHELLS:
        return "shell", False
    return "other", False


def rows(now=None, reads=None):
    """One row per remote tmux session, shaped like lib/fleet.py rows plus agent,
    host, user, model, ctx and the payload's fields; and [{host, error}] for hosts
    that did not answer."""
    now = now or time.time()
    reads = read_all() if reads is None else reads
    out, down = [], []
    for r in reads:
        h = r["host"]
        if r["error"]:
            down.append({"host": h["name"], "user": r["user"], "error": r["error"]})
            continue
        by = {}
        projs = projects(h, r)
        for p in r["panes"]:
            st = pane_state(p, r["states"])
            state, is_agy = classify(p, st)
            row = by.setdefault(p["session"], {
                "name": p["session"], "panes": 0, "claude": 0, "agy": 0, "slots": [], "states": [],
                "since_s": None, "attached": False, "dir": p["path"], "session_ids": [],
                "agent": "agy", "host": h["name"], "user": r["user"], "remote": True,
                "project": None, "model": None, "ctx": None, "email": None, "commands": [], "details": {}})
            row["panes"] += 1
            row["attached"] = row["attached"] or p["attached"]
            row["commands"].append(p["command"])
            # the project is where clanker started the session (its session_path), not
            # where a pane went later (a person may cd to another project in a window)
            row["project"] = row["project"] or p.get("project") or _project(projs, p.get("start") or p["path"])
            row["tag"] = row.get("tag") or p.get("tag")
            if not is_agy:
                continue
            row["agy"] += 1
            if state == "waiting":
                # at rest: done, or what it asks (its last answer; lib/turns.py). No
                # transcript found → waiting, the reason unknown
                text = (r.get("turns") or {}).get(p["pane_id"], False)
                if text is not False:
                    import turns
                    state, detail = turns.agy_turn(text)
                    if detail:
                        row["details"].setdefault(state, detail)
            row["states"].append(state)
            payload = (st or {}).get("state") or {}
            at = (st or {}).get("at")
            if at:
                age = max(0, now - at)
                row["since_s"] = age if row["since_s"] is None else min(row["since_s"], age)
            cid = payload.get("conversation_id")
            if cid and cid not in row["session_ids"]:
                row["session_ids"].append(cid)
            m = payload.get("model") or {}
            row["model"] = row["model"] or (m.get("display_name") or m.get("id") if isinstance(m, dict) else None)
            cw = payload.get("context_window") or {}
            if isinstance(cw.get("used_percentage"), (int, float)):
                row["ctx"] = cw["used_percentage"]
            row["email"] = row["email"] or payload.get("email")
            row["dir"] = payload.get("cwd") or p["path"]
        for row in by.values():
            if not row["agy"] and not row["tag"]:
                continue                    # the host's other tmux sessions are not clanker's
            from fleet import RANK          # "slots" stays [] for agy: it has no accounts
            row["state"] = min(row["states"], key=lambda x: RANK.get(x, 9)) if row["states"] else "shell"
            row["detail"] = row.pop("details").get(row["state"], "")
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


def usage(reads=None, sess_rows=()):
    """One dict per agy host (its one login), shaped like accounts slots for
    lib/fleet.py, with id "agy": {id, agent, host, user, email, plan, usable, why,
    warnings, five_hour, seven_day, resets_at, quota, figure_at, figure_source,
    sessions, home}."""
    reads = read_all() if reads is None else reads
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
        with_q = [st for st in mine if st["state"].get("quota") is not None]
        newest = with_q[-1] if with_q else None
        payload = (newest or {}).get("state") or {}
        who = next((st["state"] for st in reversed(mine) if st["state"].get("email")), {})
        buckets = quota_of(payload)
        fig = {"five_hour": None, "seven_day": None}
        resets = {"five_hour": None, "seven_day": None}
        for b in buckets:
            k = b["kind"]
            if k and b["used"] is not None and (fig[k] is None or b["used"] > fig[k]):
                fig[k], resets[k] = b["used"], b["reset_time"]
        why = ""
        if rd is None:
            why = "not read"
        elif rd["error"]:
            why = f"host unreachable: {rd['error']}"
        warn = []
        if latest.get("agent_state") == "authenticating":
            warn.append("not signed in: agy asks for a Google sign-in (the owner signs in: clanker open <session>)")
        elif newest is None and not why:
            warn.append("no quota figure yet" + ("" if mine else " (no session has run the statusline)"))
        at = newest.get("at") if newest else None
        out.append({"id": "agy", "agent": "agy", "host": name, "user": h.get("user"),
                    "email": who.get("email"), "plan": who.get("plan_tier"),
                    "status": "live" if not why else "unreachable", "usable": not why, "why": why,
                    "warnings": warn, "five_hour": fig["five_hour"], "seven_day": fig["seven_day"],
                    "resets_at": resets, "quota": buckets, "home": False,
                    "figure_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at)) if at else None,
                    "figure_source": "agy-statusline" if at else None, "stale": False,
                    "sessions": count.get(name, 0)})
    return out


# ─── names ─────────────────────────────────────────────────────────────────

def _slug(s):
    return re.sub(r"[^A-Za-z0-9_-]+", "-", s).strip("-") or "session"


def session_names(reads=None):
    """{name: (host, user)} of every agy session clanker can see."""
    rs, _down = rows(reads=reads)
    return {r["name"]: (r["host"], r["user"]) for r in rs}


def project_sessions(rs, host_name, project):
    """The agy sessions (rows) of `project` on host `host_name`, the one a person was
    in last first."""
    mine = [r for r in rs if r["host"] == host_name and r.get("project") == project]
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
    words = [agy_path(h)] + [remote.q(a) for a in args]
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


def start(host_name, project, label=(), prompt=None, resume=None):
    """Start agy in a new tmux session on host `host_name`, in the project's
    directory there. Returns (name or None, message)."""
    h = hosts().get(host_name)
    if not h:
        return None, f"no Antigravity host '{host_name}'"
    rd = read_host(h)
    if rd["error"]:
        return None, f"{h['name']} cannot be reached: {rd['error']}"
    projs = projects(h, rd)
    cwd = projs.get(project)
    if not cwd:
        have = ", ".join(sorted(projs)) or "none"
        return None, f"project '{project}' has no directory on {h['name']} (projects there: {have})"
    taken = {p["session"] for p in rd["panes"]} | local_names()
    for other in read_all():                       # every agy host and user: one namespace
        taken |= {p["session"] for p in other["panes"]}
    try:
        name = new_name(project, list(label), taken)
    except ValueError as e:
        return None, str(e)
    # agy first, then the user's login shell: when agy exits the session stays, as a
    # Claude session's shell does (close ends it). `set -m`: agy gets its own process
    # group, the terminal's foreground one, so tmux names the pane `agy` (without it
    # the `sh -c` wrapper leads the group and the pane reads as bash; walk 2026-11-20)
    inner = "set -m; " + launch_line(h, resume, prompt) + '; exec "${SHELL:-/bin/bash}" -l'
    # -u and a UTF-8 locale: the ssh session's LANG may be C (CT 132), and agy draws
    # box glyphs; C.UTF-8 is built into every glibc since 2.35
    script = (f"tmux -u new-session -d -s {remote.q(name)} -c {remote.q(cwd)} -x 200 -y 50 "
              f"-e LANG=C.UTF-8 {remote.q(inner)} && "
              f"tmux set-option -t {remote.q('=' + name + ':')} {TAG_OPTION} {TAG} && "
              f"i=0; while [ $i -lt {int(START_WAIT * 2)} ]; do "
              f"c=$(tmux display-message -p -t {remote.q('=' + name + ':')} '#{{pane_current_command}}' 2>/dev/null); "
              f"case \"$c\" in {'|'.join(AGY_COMMANDS)}) break;; esac; sleep 0.5; i=$((i+1)); done; echo \"cmd=$c\"")
    try:
        p = remote.run(h, script, timeout=START_WAIT + 10, retry_down=True)
    except remote.RemoteError as e:
        return None, str(e)
    if p.returncode != 0 and "cmd=" not in p.stdout:
        return None, f"tmux on {h['name']} refused: {(p.stderr or p.stdout).strip()[:300]}"
    cmd = p.stdout.rsplit("cmd=", 1)[-1].strip()
    _audit("session-started", name, {"agent": "agy", "host": h["name"],
                                      "project": project, "cwd": cwd, "resume": resume})
    if cmd in AGY_COMMANDS:
        return name, f"started '{name}' on {h['name']}: agy runs in {cwd}{resume_note(resume)}"
    return name, (f"started '{name}' on {h['name']} in {cwd}, but agy is not running yet "
                  f"(the pane runs {cmd or 'nothing'}) — look: clanker open {name}")


def rename(name, new, project=None):
    """Rename remote session `name` to `new` IN PLACE (operator 2026-12-08: agy and
    every pane keep running; an attached terminal follows). Tags it as clanker's
    agy session and, with `project`, records the project it works for. old → new is
    recorded (session_flow.record_rename), so the old name still resolves. Returns
    (ok, message)."""
    import session_flow
    row = inspect(name)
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
    session_flow.record_rename(name, new, host=h["name"])
    _audit("session-renamed", new, {"agent": "agy", "host": h["name"], "was": name, "project": project})
    return True, f"renamed '{name}' → '{new}' on {h['name']} (agy keeps running)"


def relaunch(name, resume=None):
    """Start agy again in session `name`, whose agy has exited (its pane is the kept
    shell), as `clanker open` starts Claude in a kept shell. The line is typed into
    the shell only (never into a running program, repo law 11). Returns (ok, message)."""
    row = inspect(name)
    if row is None:
        return False, f"no Antigravity session named '{name}'"
    if row["agy"]:
        return False, (f"agy already runs in '{name}'" + ("; to resume another conversation, close it first: "
                                                          f"clanker close {name}" if resume else ""))
    h = remote.hosts()[row["host"]]
    t = remote.q("=" + name + ":")
    line = launch_line(h, resume)
    script = (f"c=$(tmux display-message -p -t {t} '#{{pane_current_command}}'); "
              f"case \"$c\" in {'|'.join(SHELLS)}) ;; *) echo \"cmd=$c\"; exit 3;; esac; "
              f"tmux send-keys -t {t} -l {remote.q(line)} && tmux send-keys -t {t} Enter && "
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


def inspect(name, reads=None):
    rs, down = rows(reads=reads)
    for r in rs:
        if r["name"] == name:
            return r
    return None


def describe(row):
    what = {"working": "WORKING", "decision": "needs your decision", "waiting": "waiting for you",
            "done": "done (its turn finished)",
            "starting": "starting", "unknown": "state unknown (no statusline payload)"}
    lines = [f"close '{row['name']}' on {row['host']}:"]
    if row["agy"]:
        lines.append(f"  agy, {what.get(row['state'], row['state'])} "
                     f"({_ago(row['since_s'])}), {row['dir']}")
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


def close(name, *, yes=False, force=False, confirm=None, exit_wait=EXIT_WAIT, progress=None):
    """End remote session `name`: agy exits (/exit), the tmux session is killed.
    Returns (rc, message): 0 closed, 1 refused or failed, 2 needs -y. Same rules as
    lib/session_flow.close: a working agy or other programs refuse without --force."""
    say = progress or (lambda _t: None)
    row = inspect(name)
    if row is None:
        return 1, f"no Antigravity session named '{name}'"
    h = remote.hosts()[row["host"]]
    summary = describe(row)
    why = []
    if row["state"] == "working":
        why.append(f"agy is working (no state change for {_ago(row['since_s'])})")
    if any(c not in SHELLS and c not in AGY_COMMANDS for c in row["commands"]):
        why.append("other programs run in it")
    if why and not force:
        return 1, summary + "\nnot closed: " + "; ".join(why) + f"\n(close it anyway: clanker close {name} --force)"
    if not yes:
        if confirm is None:
            return 2, summary + f"\nnot a terminal: confirm with  clanker close {name} -y"
        if not confirm(summary):
            return 1, f"kept '{name}'"
    t = remote.q("=" + name + ":")
    half = max(1, int(exit_wait))          # 0.5 s polls: half the wait for each way out
    cmds = "|".join(AGY_COMMANDS)
    wait = (f"i=0; while [ $i -lt {half} ]; do sleep 0.5; "
            f"c=$(tmux display-message -p -t {t} '#{{pane_current_command}}' 2>/dev/null); "
            f"case \"$c\" in {cmds}) ;; *) break;; esac; i=$((i+1)); done; ")
    # agy at rest: C-c clears the prompt box, /exit ends it (docs: /exit, alias /quit).
    # Signing in (a menu, a code prompt) or still running: /exit + Enter would pick a
    # menu item (walk 2026-11-20: it chose "Google OAuth"), so only Ctrl-C twice, which
    # exits when nothing runs (docs). The second way is also the fallback of the first.
    twice = f"tmux send-keys -t {t} C-c; sleep 0.3; tmux send-keys -t {t} C-c; "
    first = (f"tmux send-keys -t {t} C-c; sleep 0.5; tmux send-keys -t {t} -l /exit; tmux send-keys -t {t} Enter; "
             if row["state"] in ("waiting", "done") else twice)
    exit_script = (
        f"c=$(tmux display-message -p -t {t} '#{{pane_current_command}}' 2>/dev/null); "
        f"case \"$c\" in {cmds}) {first}{wait}"
        f"case \"$c\" in {cmds}) {twice}{wait};; esac;; esac; "
        "echo \"cmd=$c\"")
    if row["agy"]:
        say(f"agy in '{name}' exits…")
    try:
        p = remote.run(h, exit_script, user=row["user"], timeout=exit_wait + 10, retry_down=True)
    except remote.RemoteError as e:
        return 1, f"'{name}' not closed: {e}"
    left = p.stdout.rsplit("cmd=", 1)[-1].strip() in AGY_COMMANDS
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
    _audit("session-closed", name, {"agent": "agy", "host": row["host"],
                                     "conversations": row["session_ids"], "cwd": row["dir"],
                                     "forced": bool(force and why)})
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
