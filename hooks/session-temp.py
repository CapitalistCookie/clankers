#!/usr/bin/env python3
"""The temp folder of a session, /tmp/ses-XXXXXXXX, and its clean-up (global rule 37: clean up after yourself).

session-start.sh (Claude Code) and the launch line of clanker (agy) set TMPDIR to this folder. Thus each file that a
command makes with mktemp, tempfile, os.tmpdir() or a test framework is in the folder of the session that made it.
session-start.sh starts this file in the background, on this box and on an agy host:

    session-temp.py sweep          remove what nobody needs; at most one time in an hour
    session-temp.py sweep --dry    only say what a sweep would remove

A sweep removes from these folders each entry that no process uses and that nobody read or changed for 24 h. While a job
of that session runs for more than 24 h the limit is 240 h. An empty folder goes after 240 h (the session makes it again).
The marker files of clanker's own hooks in /tmp go after 72 h. It touches nothing else in /tmp.
iron-law-check.sh tells a session when its commands leave too much there.

Environment: CLANKER_TMP_ROOT (default /tmp), CLANKER_DATA (one line for each sweep that removed something goes to
raw/health/session-temp.log)."""
import os
import re
import shutil
import stat
import sys
import time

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

HOUR = 3600
KEEP, KEEP_LONG, KEEP_MARKER, EVERY = 24 * HOUR, 240 * HOUR, 72 * HOUR, HOUR
FOLDER = re.compile(r"ses-[A-Za-z0-9]{8}")
MARKER = re.compile(r"cc-ctxgauge-.+|\.ironlaw-.+")


def live(root):
    """(the paths below root that a process uses, {session folder: the start of its oldest job})."""
    used, jobs, pre = set(), {}, root + "/"
    # not /proc/uptime: in a container that is the uptime of the container, and /proc/PID/stat counts from the start of the host
    hz, boot = os.sysconf("SC_CLK_TCK"), time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)
    for pid in filter(str.isdigit, os.listdir("/proc")):
        p = "/proc/" + pid
        try:
            links = [p + "/cwd", p + "/exe"] + [p + "/fd/" + f for f in os.listdir(p + "/fd")]
        except OSError:
            continue                                     # it ended, or it is not ours
        for link in links:
            try:
                to = os.readlink(link)
            except OSError:
                continue
            if to.startswith(pre):
                used.add(to)
        try:
            with open(p + "/environ", "rb") as f:
                tmp = re.search(rb"(?:^|\0)TMPDIR=([^\0]*)", f.read())
            with open(p + "/stat") as f:
                born = boot + int(f.read().rsplit(")", 1)[1].split()[19]) / hz
        except (OSError, ValueError, IndexError):
            continue
        if tmp:
            d = os.fsdecode(tmp.group(1)).rstrip("/")
            jobs[d] = min(born, jobs.get(d, born))
    with open("/proc/net/unix") as f:
        used.update(x[7] for x in map(str.split, f) if len(x) > 7 and x[7].startswith(pre))
    return used, jobs


def quiet_since(path, limit):
    """True when nothing in this file or folder was made or changed after `limit`, and no file was read after it."""
    s = os.lstat(path)
    if max(s.st_mtime, s.st_ctime, 0 if stat.S_ISDIR(s.st_mode) else s.st_atime) > limit:
        return False
    return not stat.S_ISDIR(s.st_mode) or all(quiet_since(e.path, limit) for e in os.scandir(path))


def remove(path):
    def again(call, p, _err):                            # a folder without the right to write, as Go makes them
        try:
            os.chmod(os.path.dirname(p), 0o700)
            os.chmod(p, 0o700)
            call(p)
        except OSError:
            pass
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path, onerror=again)
    else:
        os.remove(path)
    return not os.path.lexists(path)


def sweep(root, dry=False):
    """Removes, and returns the paths that went (dry: that would go)."""
    now, uid, old, went = time.time(), os.getuid(), [], []
    folders = []
    for e in os.scandir(root):
        s = e.stat(follow_symlinks=False)
        if s.st_uid != uid:
            continue
        if MARKER.fullmatch(e.name) and stat.S_ISREG(s.st_mode) and s.st_mtime < now - KEEP_MARKER:
            old.append((e.path, KEEP_MARKER))
        elif FOLDER.fullmatch(e.name) and stat.S_ISDIR(s.st_mode):
            folders.append((e.path, s.st_mtime))
    for d, changed in folders:
        inside = [e.path for e in os.scandir(d)]
        if not inside and changed < now - KEEP_LONG:
            old.append((d, KEEP_LONG))
        for p in inside:
            try:
                if quiet_since(p, now - KEEP):
                    old.append((p, KEEP))
            except OSError as e:
                hook_err(1, "look at " + p, e)
    if not old:
        return went
    used, jobs = live(root)                              # the slow part: only when there is something to remove
    for p, keep in old:
        if any(u == p or u.startswith(p + "/") for u in used):
            continue
        if keep == KEEP and jobs.get(os.path.dirname(p), now) < now - KEEP and not quiet_since(p, now - KEEP_LONG):
            continue
        try:
            if dry or remove(p):
                went.append(p)
        except OSError as e:
            hook_err(1, "remove " + p, e)
    return went


def main(argv):
    if argv not in (["sweep"], ["sweep", "--dry"]):
        print("usage: session-temp.py sweep [--dry]", file=sys.stderr)
        return 2
    root = os.path.realpath(os.environ.get("CLANKER_TMP_ROOT") or "/tmp")
    if argv[1:]:
        print("\n".join(sweep(root, dry=True)))
        return 0
    stamp = os.path.join(root, f".ses-sweep-{os.getuid()}")
    try:
        if time.time() - os.stat(stamp).st_mtime < EVERY:
            return 0
    except OSError:
        pass
    with open(stamp, "w"):
        pass
    t = time.time()
    went = sweep(root)
    if went:
        d = os.path.join(os.environ.get("CLANKER_DATA") or "/data/clanker", "raw", "health")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "session-temp.log"), "a") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} removed {len(went)} in {time.time() - t:.1f} s, "
                    f"first {went[0]}\n")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception as e:
        hook_err(1, "sweep", e)
        sys.exit(1)
