#!/usr/bin/env python3
"""Give every session where an agent runs NOW its agent's name, in place
(operator 2026-12-08: "retroactively fit all sessions to be an agy or cc session …
safely change everything in place without affecting current live sessions";
docs/UNIFIED-SESSIONS.md, Migration).

    python3 -u scripts/migrate_session_names.py            # dry run: the plan, nothing changes
    python3 -u scripts/migrate_session_names.py --apply    # rename, verify each one
    python3 -u scripts/migrate_session_names.py --apply --only model4301

What it renames, and only that:
- here: a tmux session where Claude Code runs now, whose name has no agent suffix
  → <name>-cc (clanker-cc, model4301-cc);
- on each agy host: a clanker agy session where agy runs now, without the suffix →
  <name>-agy; a default name (<project> or <project>-N) is named after the project
  agy works in now, and the session is tagged with that project when it is not the
  one it started in (model4301-2, whose agy runs in music-bot → music-bot-agy).

Plain shells, dashboard terminals (web-*) and every other session keep their names:
an outside supervisor may target them by name (the 2026-12-08 audit found four).
A kept shell gets its -cc name later, when `clanker open` starts Claude in it.

Each rename goes through session_flow.rename_local / agy.rename (the locks, the boot
map, `open -` history, the rename record), then is verified: the old name is gone and
the new one holds the SAME panes with the SAME process ids. Exit 1 when any rename
failed or did not verify."""
import argparse
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib"))
import agy  # noqa: E402
import fleet  # noqa: E402
import remote  # noqa: E402
import session_flow as sf  # noqa: E402

FMT = "#{pane_id} #{pane_pid}"


def panes_here(name):
    # `=name:` — a session, exactly: without the colon tmux took "=fableaudit" to be
    # fableaudit-cc after the rename (2026-12-08 migration)
    p = subprocess.run(["tmux", "list-panes", "-s", "-t", f"={name}:", "-F", FMT], capture_output=True, text=True)
    return sorted(ln for ln in p.stdout.splitlines() if ln) if p.returncode == 0 else None


def panes_there(h, user, name):
    try:
        p = remote.run(h, f"tmux list-panes -s -t {remote.q('=' + name + ':')} -F {remote.q(FMT)}", user=user,
                       retry_down=True)
    except remote.RemoteError:
        return None
    return sorted(ln for ln in p.stdout.splitlines() if ln) if p.returncode == 0 else None


def plan(skip):
    """[(where, old, new, project tag, note)], [skipped lines]."""
    todo, skipped = [], []
    rows = fleet.rows()
    local = {r["name"] for r in rows}
    taken = set(local)
    for r in sorted(rows, key=lambda r: r["name"]):
        n = r["name"]
        if not r["claude"] or n.startswith("web-"):
            continue
        if sf.agent_of(n):
            skipped.append(f"{n}: has its agent's name")
            continue
        if n in skip:
            skipped.append(f"{n}: --skip")
            continue
        new = sf.unique_name(n, "cc", taken)
        taken.add(new)
        todo.append(("here", n, new, None, f"cc {','.join(r['slots'])} {r['state']}"
                     + (" attached" if r["attached"] else "")))
    reads = agy.read_all() if agy.hosts() else []
    for rd in reads:
        if rd["error"]:
            skipped.append(f"{rd['host']['name']}: unreachable ({rd['error']}) — its sessions are not renamed")
    arows, _down = agy.rows(reads=reads)
    taken |= {r["name"] for r in arows}
    for r in sorted(arows, key=lambda r: r["name"]):
        n = r["name"]
        if not r["agy"]:
            skipped.append(f"{n} (on {r['host']}): agy does not run in it")
            continue
        if sf.agent_of(n):
            skipped.append(f"{n} (on {r['host']}): has its agent's name")
            continue
        if n in skip:
            skipped.append(f"{n} (on {r['host']}): --skip")
            continue
        h = remote.hosts()[r["host"]]
        rd = next(x for x in reads if x["host"]["name"] == r["host"])
        now = agy._project(agy.projects(h, rd), r.get("dir") or "") or r["project"]
        started = r["project"]
        default = bool(started) and re.fullmatch(re.escape(started) + r"(-[0-9]+)?", n)
        base = now if (default and now) else n
        new = sf.unique_name(base, "agy", taken)
        taken.add(new)
        tag = now if now and now != started else None
        todo.append((r["host"], n, new, tag, f"agy {r['state']}" + (" attached" if r["attached"] else "")
                     + (f"; started in {started}, agy works in {now}" if tag else "")))
    return todo, skipped


def apply_one(where, old, new, tag):
    """(ok, message): rename, then verify the panes and their processes."""
    if where == "here":
        before = panes_here(old)
        ok, msg = sf.rename_local(old, new)
        if not ok:
            return False, msg
        after = panes_here(new)
        gone = subprocess.run(["tmux", "has-session", "-t", f"={old}"], capture_output=True).returncode != 0
    else:
        row = agy.inspect(old)
        if not row:
            return False, f"no agy session '{old}' on {where} any more"
        h = remote.hosts()[row["host"]]
        before = panes_there(h, row["user"], old)
        ok, msg = agy.rename(old, new, project=tag)
        if not ok:
            return False, msg
        after = panes_there(h, row["user"], new)
        try:
            gone = remote.run(h, f"tmux has-session -t {remote.q('=' + old)}", user=row["user"],
                              retry_down=True).returncode != 0
        except remote.RemoteError:
            gone = False
    if not (gone and before and after == before):
        return False, f"{msg} — BUT the check failed: before {before}, after {after}, old gone: {gone}"
    return True, f"{msg} — verified: the same {len(after)} pane(s) and processes"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true", help="rename (default: show the plan only)")
    ap.add_argument("--only", action="append", default=[], metavar="NAME", help="only this session (repeatable)")
    ap.add_argument("--skip", action="append", default=[], metavar="NAME", help="never this session (repeatable)")
    a = ap.parse_args()
    t0 = time.time()
    todo, skipped = plan(set(a.skip))
    if a.only:
        todo = [t for t in todo if t[1] in a.only]
    print(f"{'WHERE':10} {'NOW':28} {'NEW':30} WHAT")
    for where, old, new, tag, note in todo:
        print(f"{where:10} {old:28} {new:30} {note}" + (f" (project tag: {tag})" if tag else ""))
    if not todo:
        print("(nothing to rename)")
    for s in skipped:
        print(f"  not renamed: {s}")
    if not a.apply:
        print(f"\ndry run: nothing changed ({time.time() - t0:.1f} s). Run with --apply to rename.")
        return 0
    bad = 0
    for where, old, new, tag, _note in todo:
        ok, msg = apply_one(where, old, new, tag)
        print(("OK    " if ok else "FAILED ") + msg, flush=True)
        bad += 0 if ok else 1
    print(f"\n{len(todo) - bad} renamed, {bad} failed ({time.time() - t0:.1f} s)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
