#!/usr/bin/env python3
# distribution source: synced to ~/.claude/hooks by clanker sync (do not edit the installed copy)
"""rm-prompt-gate.py: PermissionRequest hook (matcher Bash). A delete never stops a session to ask the operator.

Claude Code asks before an rm or rmdir whose target it cannot resolve or that is a critical path (a variable
followed by a wildcard, a system folder, the working folder), in bypass mode too. In a background subagent that
dialog has no countdown: the agent waits until the operator answers. This hook runs only when a dialog is about
to open. If the command holds an rm, it answers "deny" and tells the agent what to do instead, so nothing waits
and nothing is deleted. It never answers "allow".

Left alone: an rm that raises no dialog (this hook never sees it), a dialog for a command with no rm in it, and a
payload that cannot be read (exit 0, no output, so the dialog opens as before; the error goes to the hook-error log).
"""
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

import json
import re
import sys

# The word rm or rmdir followed by a space; not --rm, "git rm", a file name or a path that ends in rm.
RM = re.compile(r"(?<![\w./-])(?<!git )(?:(?:/usr)?/bin/)?rm(?:dir)?(?=\s)")

MESSAGE = (
    "Not run, and the operator was not asked: their standing answer is never to stop them for a delete. "
    "Nothing in this command ran. Leave the delete out and run the rest again now. Then move the files to a trash "
    "folder on the same disk (the project's own one if it has one, else ~/.trash/<UTC stamp>/) with LITERAL ABSOLUTE "
    "paths, looked up first with ls: no variable in a path, because an empty variable makes a move as destructive as a "
    "delete. If that is not possible, leave the files where they are. Do not ask about it during the work: put every "
    "delete that still needs the operator in ONE list at the end of your final report, with the exact paths and why."
)


def main():
    try:
        d = json.load(sys.stdin)
        HOOK_ERR["session_id"], HOOK_ERR["cwd"] = d.get("session_id") or "", d.get("cwd") or ""
        if d.get("tool_name") != "Bash" or not RM.search(d["tool_input"]["command"]):
            return
    except Exception as e:
        hook_err(1, "payload", e)
        return
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PermissionRequest",
                                             "decision": {"behavior": "deny", "message": MESSAGE}}}))


if __name__ == "__main__":
    main()
