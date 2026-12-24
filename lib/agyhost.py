"""What clanker reads of an agy host beside its live sessions, one ssh call each (docs/PARITY.md):

  collect()       session rows from agy's transcripts, in the store that Claude Code's SessionEnd hook writes. agy has no such
                  event, so `clanker alert check` (cron) calls it, and every reader of session rows has agy's sessions too.
                  Also the rows of hooks/skill-tracker.sh: agy has no skill tool, a skill is used when its SKILL.md is read
  health()        the alerts of `alert check` for the host: disk, unpushed commits, tmux
  doctor()        the lines of `clanker doctor`: state source, what `sync --host` put there, hook errors
  push_notices()  the notices for running sessions, for the host's own copy of session-notice.py
"""
import collections
import fcntl
import json
import os
import time

import agy
import pricing
import remote

SETTLED_SECS = 600                 # a row is written when a conversation is quiet for this long
ROW_SECS = 3600                    # … or this long after its last row
CAP_SECS = 28800                   # of duration_s, as in hooks/session-end.sh
CALL = ("calls", "input", "output", "cache_read")

# Runs on the host. stdin: {"known": {conversation: size}, "since": epoch}: {conversation: summary of its transcript} for the
# transcripts that changed, with the folder and the parent that agy's own index names.
_READ_PY = r'''
import collections, glob, json, os, re, sqlite3, sys
q, root = json.load(sys.stdin), os.path.expanduser("~/.gemini/antigravity-cli")
NO = ("no ", "no,", "don't ", "stop ", "wrong", "not that", "undo ", "revert ")
index, out = {}, {}
try:
    db = sqlite3.connect("file:" + root + "/conversation_summaries.db?mode=ro", uri=True, timeout=5)
    for cid, uris, parent in db.execute("SELECT conversation_id, workspace_uris, parent_conversation_id FROM conversation_summaries"):
        index[cid] = ((json.loads(uris or "[]") or [""])[0].replace("file://", "", 1), parent or None)
except (sqlite3.Error, ValueError) as e:
    print("index: %s" % e, file=sys.stderr)


def read(p):
    c = collections.Counter
    s = {"calls": {}, "tools": c(), "error_tools": c(), "files": c(), "no": 0, "subs": 0, "acts": [], "skills": [], "ctx": [None, 0],
         "first": None, "last": None, "said": None, "fail": None}
    waits, acts = collections.deque(), set()
    with open(p, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            kind, text = e.get("type"), e.get("content") or ""
            s["first"], s["last"] = s["first"] or e.get("created_at"), e.get("created_at") or s["last"]
            if e.get("input_tokens") is not None:          # a compaction is a call of the model too
                k = s["model"] = e.get("model") or s.get("model") or "?"
                row = s["calls"].setdefault(k, [0, 0, 0, 0])
                n = [e.get(x) or 0 for x in ("input_tokens", "output_tokens", "cache_read_tokens")]
                s["calls"][k] = [row[0] + 1, row[1] + n[0], row[2] + n[1], row[3] + n[2]]
                if kind == "PLANNER_RESPONSE":
                    s["ctx"] = [s["ctx"][0] or n[0] + n[2], max(s["ctx"][1], n[0] + n[2])]
            if kind == "PLANNER_RESPONSE":
                s["fail"] = str(e.get("error"))[:200] if e.get("status") == "ERROR" else None
                s["said"] = " ".join(text.split())[:200] or s["said"]
                for t in e.get("tool_calls") or []:
                    name, a = str(t.get("name")), t.get("args") if isinstance(t.get("args"), dict) else {}
                    path = str(a.get("Path") or "") if name == "read_file" else ""
                    waits.append((name, os.path.basename(path[:-9]) if path.endswith("/SKILL.md") else None))
                    s["tools"][name] += 1
                    s["subs"] += name == "invoke_subagent"
                    if name in ("read_file", "edit_file", "write_file") and a.get("Path"):
                        s["files"][str(a["Path"])] += 1
                    cmd = str(a.get("CommandLine") or "") if name == "run_command" else ""
                    acts |= {w for w, rx in (("commit", "git commit"), ("push", "git push"),
                                             ("deploy", r"(?i)docker push|gcloud run deploy|npm run deploy|(\./|bash )deploy|systemctl restart"))
                             if re.search(rx, cmd)}
            elif kind == "GENERIC":
                name, skill = waits.popleft() if waits else ("unknown", None)
                if e.get("status") == "ERROR" or e.get("exit_code"):
                    s["error_tools"][name] += 1
                elif skill:
                    s["skills"].append([e.get("created_at"), skill])
            elif kind == "ERROR_MESSAGE":
                s["fail"] = str(e.get("error") or text)[:200]
            elif kind == "USER_INPUT":
                s["no"] += text.replace("<USER_REQUEST>", "").strip().lower().startswith(NO)
    s["files"], s["n_files"], s["acts"] = [f for f, _n in s["files"].most_common(50)], len(s["files"]), sorted(acts)
    return s


for d in glob.glob(root + "/brain/*/.system_generated/logs"):
    cid = d.split("/")[-3]
    p = next((x for x in (d + "/transcript_full.jsonl", d + "/transcript.jsonl") if os.path.isfile(x)), None)
    try:
        st = os.stat(p) if p else None
        if st and st.st_mtime >= q["since"] and st.st_size != q["known"].get(cid):
            cwd, parent = index.get(cid) or ("", None)
            out[cid] = dict(read(p), size=st.st_size, at=st.st_mtime, cwd=cwd, parent=parent)
    except OSError:
        pass
print(json.dumps(out))
'''

# Runs on the host (argv: its projects root).
_HEALTH = r'''
root=$1; case "$root" in "~"*) root="$HOME${root#\~}";; esac
echo "disk $(df -P / | awk 'NR == 2 { sub("%", "", $5); print $5 }')"
tmux list-sessions >/dev/null 2>&1 && echo "tmux up" || echo "tmux down"
for d in "$root"/*/; do
  [ -e "$d/.git" ] || continue
  n=$(git -C "$d" rev-list --count '@{upstream}..HEAD' 2>/dev/null) && echo "ahead $n $(basename "$d")"
done
exit 0
'''


def _data_dir():
    return os.environ.get("CLANKER_DATA", "/data/clanker")


def _cache():
    return os.path.join(_data_dir(), "cache", "agy-sessions.json")


def _load():
    try:
        with open(_cache()) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _add(items):
    """{model: [calls, input, output, cache read]} of several conversations."""
    out = {}
    for s in items:
        for m, v in s["calls"].items():
            out[m] = [a + b for a, b in zip(out.get(m, (0, 0, 0, 0)), v)]
    return out


def _usage(calls):
    """(the tokens of a session row, USD, API calls, calls on a model that has no known price)."""
    t = {k: sum(v[i] for v in calls.values()) for i, k in enumerate(CALL)}
    cost = {m: pricing.agy_cost(m, *v[1:]) for m, v in calls.items()}
    return ({"input": t["input"], "output": t["output"], "cache_read": t["cache_read"], "cache_create": 0},
            round(sum(c or 0 for c in cost.values()), 2), t["calls"], sum(v[0] for m, v in calls.items() if cost[m] is None))


def row(cid, s, subs, host, project):
    """The session row (the fields of hooks/session-end.sh) of a conversation and its subagents."""
    import turnwatch
    first, last = (turnwatch.when({"timestamp": s[k]}) or 0 for k in ("first", "last"))
    tools, errors = s["tools"], sum(s["error_tools"].values())
    outcome = next((a for a in ("deploy", "push", "commit") if a in s["acts"]), None) or (
        "empty" if not tools else "abandoned" if errors > sum(tools.values()) * 0.5 else "unknown")
    tokens, cost, calls, unpriced = _usage(s["calls"])
    sub_tokens, sub_cost, sub_calls, sub_unpriced = _usage(_add(subs))
    return {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(last or s["at"])), "session_id": cid, "agent": "agy",
            "host": host, "project": project, "cwd": s["cwd"], "duration_s": min(int(last - first), CAP_SECS),
            "wall_clock_s": int(last - first), "agent_version": "agy", "model": max(s["calls"], key=lambda m: s["calls"][m][0], default=None),
            "tool_uses": tools, "errors": errors, "error_tools": s["error_tools"], "files_touched": s["files"],
            "files_touched_count": s["n_files"], "user_corrections": s["no"], "subagent_count": s["subs"], "outcome": outcome,
            "end_reason": None, "failure_reason": s["fail"], "last_assistant_line": s["said"], "flags": [], "tokens": tokens,
            "estimated_cost_usd": cost, "api_calls": calls, "first_call_ctx": s["ctx"][0], "peak_ctx": s["ctx"][1] or None,
            "subagent_tokens": sub_tokens, "subagent_cost_usd": sub_cost, "subagent_api_calls": sub_calls,
            "unpriced_calls": unpriced + sub_unpriced, "nested": False}


def _write(rows, kind="sessions"):
    d = os.path.join(_data_dir(), "raw", kind)
    os.makedirs(d, exist_ok=True)
    by_day = collections.defaultdict(list)
    for r in rows:
        by_day[r["timestamp"][:10]].append(r)
    for day, some in by_day.items():
        path = os.path.join(d, day + ".jsonl")
        with open(path + ".lock", "a") as lk:          # the lock file of the session hooks
            fcntl.flock(lk, fcntl.LOCK_EX)
            with open(path, "a") as f:
                f.writelines(json.dumps(r) + "\n" for r in some)


def collect(now=None, days=90):
    """Write a row for each conversation that got new steps and is quiet now, or had no row for an hour. A subagent is a part
    of the row of its root, as in Claude Code. Returns the number of rows; raises RemoteError when a host does not answer."""
    now, cache, n, fault = now or time.time(), _load(), 0, None
    for name, h in agy.hosts().items():
        if h.get("works_on"):
            continue                                   # a device: its transcripts are on its work machine
        seen = cache.setdefault(name, {})
        ask = json.dumps({"known": {c: s["size"] for c, s in seen.items()}, "since": now - days * 86400})
        try:
            p = remote.run(h, f"python3 -c {remote.q(_READ_PY)}", input=ask, timeout=120)
            if p.returncode:
                raise remote.RemoteError(f"{name}: {(p.stderr.strip().splitlines() or ['failed'])[-1][:200]}")
            new = json.loads(p.stdout)
        except (remote.RemoteError, ValueError) as e:
            fault = e
            continue
        used = {cid: s["skills"][len(seen.get(cid, {}).get("skills", ())):] for cid, s in new.items()}
        for cid, s in new.items():
            seen[cid] = dict(s, row_at=seen.get(cid, {}).get("row_at", 0), rowed=seen.get(cid, {}).get("rowed"))
        trees = collections.defaultdict(list)
        for cid in seen:
            top, hops = cid, 0
            while seen[top].get("parent") in seen and hops < 20:
                top, hops = seen[top]["parent"], hops + 1
            trees[top].append(cid)
        projs, rows, skills = agy.projects(h), [], []
        base = os.path.basename((h.get("projects_root") or "").rstrip("/")) or "projects"
        for top, cids in trees.items():
            s, size, last = seen[top], sum(seen[c]["size"] for c in cids), max(seen[c]["at"] for c in cids)
            project = agy._project(projs, s["cwd"]) or s["cwd"].partition(f"/{base}/")[2].split("/")[0] or "global"
            skills += [{"timestamp": at, "project": project, "skill": k, "agent": "agy"} for c in cids for at, k in used.get(c, ()) if at]
            if not s["calls"] or s["rowed"] == size or now - last < SETTLED_SECS and now - s["row_at"] < ROW_SECS:
                continue
            rows.append(row(top, s, [seen[c] for c in cids if c != top], name, project))
            s.update(rowed=size, row_at=now)
        _write(rows)
        _write(skills, "skills")
        n += len(rows)
    if cache:
        os.makedirs(os.path.dirname(_cache()), exist_ok=True)
        with open(_cache() + ".tmp", "w") as f:
            json.dump(cache, f)
        os.replace(_cache() + ".tmp", _cache())
    if fault:
        raise remote.RemoteError(str(fault))
    return n


def health(create, dismiss):
    """The checks of `alert check` on each agy host. create, dismiss: lib/alerts.py. Returns {name: result}."""
    out = {}
    for name, h in agy.hosts().items():
        def tell(what, bad, severity, message, details=None):
            if bad:
                create(f"{what}-{name}", severity, "agy-host", f"{name}: {message}", details)
            else:
                dismiss(f"{what}-{name}")

        try:
            p = remote.run(h, f"bash -s -- {remote.q(h.get('projects_root') or '')}", input=_HEALTH, retry_down=True, timeout=30)
        except remote.RemoteError as e:
            tell("agy-host-down", True, "warning", f"the host does not answer ({e})")
            out[name] = {"status": "warning", "details": str(e)}
            continue
        tell("agy-host-down", False, "", "")
        words = [x.split(None, 2) for x in p.stdout.splitlines()]
        disk = next((int(w[1]) for w in words if w[0] == "disk" and w[1:] and w[1].isdigit()), None)
        ahead = {w[2]: int(w[1]) for w in words if w[0] == "ahead" and len(w) == 3 and int(w[1]) > 20}
        up = ["tmux", "up"] in words
        tell("disk-usage", (disk or 0) > 80, "warning", f"disk usage at {disk}%", {"usage_pct": disk})
        tell("unpushed-commits", ahead, "warning", "unpushed commits: " + ", ".join(f"{k}: {v}" for k, v in ahead.items()), ahead)
        tell("tmux-down", not up, "warning", "no tmux server runs, thus no agy session")
        bad = [w for w, b in ((f"disk {disk}%", (disk or 0) > 80), (f"unpushed {ahead}", ahead), ("tmux down", not up)) if b]
        out[name] = {"status": "warning", "details": "; ".join(bad)} if bad else {"status": "ok", "value": f"disk {disk}%"}
    return out


def doctor():
    """[(ok, line)] for `clanker doctor`."""
    import agy_setup
    out = []
    for rd in agy.read_all():
        h, name = rd["host"], rd["host"]["name"]
        if rd["error"]:
            out.append((False, f"agy host {name}: {rd['error']}"))
            continue
        panes = [p for p in rd["panes"] if p["command"] in agy.AGY_COMMANDS and not p["session"].startswith("clanker-web-")]
        live = sum(1 for p in panes if agy.pane_state(p, rd["states"]))
        out.append((not panes or live > 0, f"agy state source on {name}: {live}/{len(panes)} agy panes have a live state file"))
        try:
            got, want = agy_setup.probe(h, rd["user"])
        except (remote.RemoteError, ValueError, KeyError, IndexError) as e:
            out.append((False, f"agy host {name}: probe failed: {e}"))
            continue
        diff = [x for p in want for x in agy_setup.drift(p, got)]
        out.append((not diff, f"agy host sync parity on {name}" + (f": {'; '.join(diff)} — run: clanker sync --host {name}" if diff else "")))
        if got["tools"]:
            out.append((False, f"agy hooks on {name} need {', '.join(got['tools'])}"))
        n = collections.Counter(str(e.get("hook")) for e in got["errors"])
        out.append((not n, f"agy hook errors on {name}, today and yesterday: " + (", ".join(f"{k} {v}" for k, v in n.items()) or "0")))
    return out


_NOTICES_PY = r'''
import json, os, sys
q, d = json.load(sys.stdin), os.path.expanduser("~/.cache/clanker-agy/data/notices")
os.makedirs(d + "/live", exist_ok=True)
for n in set(os.listdir(d + "/live")) - set(q["live"]):
    os.unlink(d + "/live/" + n)
for n, text in [("live/" + k, v) for k, v in q["live"].items()] + [("version", q["version"])]:
    with open(d + "/" + n + ".tmp", "w") as f:
        f.write(text)
    os.replace(d + "/" + n + ".tmp", d + "/" + n)
'''


def push_notices(h, had):
    """Copy this box's notices (hooks/harness/session-notice.py) to host h when their version is not `had`. Returns the
    version that the host has now. A notice for one account of Claude Code stays here."""
    root = os.path.join(_data_dir(), "notices")
    try:
        with open(os.path.join(root, "version")) as f:
            version = f.read()
    except OSError:
        return had
    if version == had:
        return had
    live = {}
    for name in os.listdir(os.path.join(root, "live")) if os.path.isdir(os.path.join(root, "live")) else ():
        try:
            with open(os.path.join(root, "live", name)) as f:
                text = f.read()
            if name.endswith(".json") and not json.loads(text).get("config_dir"):
                live[name] = text
        except (OSError, ValueError, AttributeError):
            continue
    p = remote.run(h, f"python3 -c {remote.q(_NOTICES_PY)}", input=json.dumps({"version": version, "live": live}))
    return version if p.returncode == 0 else had
