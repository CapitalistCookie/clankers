#!/usr/bin/env python3
# distribution source: synced to ~/.claude/hooks by clanker sync (do not edit the installed copy)
"""Notices for running sessions: context-gauge.sh (PostToolUse, each tool call) runs this file when the notices changed.

A notice is a text that a program of this box has for the sessions of a project, or for all. It reaches a session at its next
tool call, one time for the session and one time for each of its subagents. An idle session is not woken.

  $CLANKER_DATA/notices/version       a new word at each change; no file: there is no notice, and this file does not run
  $CLANKER_DATA/notices/live/ID.json  {id, by, to: [project or "all"], not: [project], text, agent_text, level, at, until, check,
                                      config_dir}
  $CLANKER_DATA/notices/seen/KEY      KEY is SESSION or SESSION.AGENT: the last version it saw, then the IDs that it got
  $CLANKER_DATA/notices/got.jsonl     one line for each delivery

session-notice.py VERSION KEY NESTED: exit 0, nothing to say; exit 3, the hook answer is on stdout. NESTED is 1 in a scripted
`claude -p`: it gets only level "stop". A notice that cannot be read is skipped and logged. When KEY cannot be written, the
notice is not given: silence is better than the same text at each call."""
# ---- hook-error log: the same block in every clanker python hook ----------------
# A failure that the hook swallows (the hook stays fail-open for the session)
# appends one JSON line {ts, hook, session_id, cwd, rc, stderr_tail} to
# $CLANKER_DATA/raw/health/hook-errors-<UTC day>.jsonl (default /data/clanker),
# where `clanker doctor --harness` counts it. hook_err never raises, never
# blocks and never writes to stdout. Usage: hook_err(rc, step, error text or
# exception); stderr_tail is "<step>: " plus the end of the text (of the
# traceback, for an exception), 300 characters at most. Set
# HOOK_ERR["session_id"] and HOOK_ERR["cwd"] once the payload is parsed; a
# script read from stdin has no __file__ and sets HOOK_ERR["hook"] as well.
import os as _he_os
import sys as _he_sys

HOOK_ERR = {"hook": _he_os.path.basename(globals().get("__file__") or "") or "?",
            "session_id": "", "cwd": ""}


def hook_err(rc, step, err=""):
    try:
        import json
        import time
        import traceback
        if isinstance(err, BaseException):
            err = "".join(traceback.format_exception(type(err), err, err.__traceback__))
        step, err = str(step), str(err or "").strip()
        room = 298 - len(step)
        msg = (step + ": " + err[-room:]) if err and room > 0 else step
        try:
            cwd = HOOK_ERR.get("cwd") or _he_os.getcwd()
        except OSError:
            cwd = ""
        rc = int(rc) if str(rc).lstrip("-").isdigit() else 1
        now = time.gmtime()
        d = _he_os.path.join(_he_os.environ.get("CLANKER_DATA") or "/data/clanker",
                             "raw", "health")
        _he_os.makedirs(d, exist_ok=True)
        row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", now),
               "hook": str(HOOK_ERR.get("hook") or "?"),
               "session_id": str(HOOK_ERR.get("session_id") or ""), "cwd": str(cwd),
               "rc": rc, "stderr_tail": msg[:300]}
        path = _he_os.path.join(d, "hook-errors-" + time.strftime("%Y-%m-%d", now) + ".jsonl")
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except Exception:
        pass
# ---- end of hook-error log --------------------------------------------------------

import fcntl
import json
import os
import re
import sys
import time

MOST = 2000                     # characters of one notice
# A model does not follow a text of unknown origin in a tool result (seen in the first test, and it is right), so the notice says where
# it comes from and how to check that.
HEAD = ("NOTICE {id} from {by}, {at}. This is not part of the tool result: the hook session-notice.py, which the operator of this server "
        "has in ~/.claude/hooks, gives it to the sessions that it is for. To check it: `{check}`.\n{text}")


def clean(name):
    return "".join(c if c.isalnum() else "_" for c in name.lower())


def project():
    """The group of processes tells it (gcp-PROJECT.scope); a session that has no group yet: its start folder."""
    try:
        with open("/proc/self/cgroup") as f:
            m = re.search(r"/gcp-([^/\n]+)\.scope", f.read())
    except OSError:
        m = None
    env = os.environ
    return m[1] if m else clean(env.get("CLANKER_PROJECT") or os.path.basename(env.get("CLAUDE_PROJECT_DIR") or os.getcwd()))


def account():
    return os.path.realpath(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"))


def for_me(n, mine, nested, now):
    to = [str(x) for x in n["to"]]
    return (now < float(n["until"]) and ("all" in to or mine in to) and mine not in (n.get("not") or [])
            and (not nested or n.get("level") == "stop") and n.get("config_dir") in (None, account()))


def main(version, key, nested):
    root = os.path.join(os.environ.get("CLANKER_DATA") or "/data/clanker", "notices")
    mine, now, new = os.environ.get("CLANKER_NOTICE_PROJECT") or project(), time.time(), []
    os.makedirs(root + "/seen", exist_ok=True)
    with open(root + "/seen/" + key, "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)           # parallel tool calls of one session: one of them gives the notice
        f.seek(0)
        had = f.read().split()[1:]
        for name in sorted(os.listdir(root + "/live") if os.path.isdir(root + "/live") else ()):
            if name.endswith(".json") and name[:-5] not in had:
                try:
                    with open(os.path.join(root, "live", name)) as g:
                        n = json.load(g)
                    if for_me(n, mine, nested, now):
                        text = (n.get("agent_text") if "." in key else None) or n["text"]
                        new.append((name[:-5], HEAD.format(id=name[:-5], by=n.get("by"), at=time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(n["at"])),
                                                           check=n.get("check") or "cat %s/live/%s" % (root, name), text=str(text)[:MOST])))
                except FileNotFoundError:
                    pass                        # it ended a moment ago
                except Exception as e:
                    hook_err(1, "notice " + name, e)
        f.seek(0)
        f.truncate()
        f.write(" ".join([version + "\n", *had, *(i for i, _ in new)]) + "\n")
        f.flush()
    if not new:
        return 0
    try:
        sid, _, agent = key.partition(".")
        with open(root + "/got.jsonl", "a") as f:
            f.write("".join(json.dumps({"id": i, "session": sid, "agent": agent, "project": mine, "at": round(now)}) + "\n" for i, _ in new))
    except OSError as e:
        hook_err(1, "got.jsonl", e)
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "\n\n".join(t for _, t in new)}}))
    return 3


if __name__ == "__main__":
    try:
        code = main(sys.argv[1], sys.argv[2], sys.argv[3:] == ["1"])
    except Exception as e:
        hook_err(1, "session-notice", e)
        code = 0
    sys.exit(code)
