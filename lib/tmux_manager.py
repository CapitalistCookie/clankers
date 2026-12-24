"""Tmux fleet registry — safe add/remove/list + the boot-startup script as the
single source of truth for session→path mapping.

Rewritten 2026-07-05 (fleet-regression postmortem):
  - CLAUDE launch goes through newsession.launch_cmd() → explicit `cd <path> &&`
    prefix (a pane re-homed by restores/keepalives still lands Claude in-repo)
    and NO bare `--resume` picker (the legacy CMD opened a picker that was empty
    in fresh namespaces and wrong everywhere else).
  - add_session UPSERTS the startup entry (the old version skipped existing
    names, so stale legacy paths survived every rebuild — root cause #1 of the
    2026-07-05 regression).
  - startup_entries()/write_startup() expose the mapping for fleet tooling.
  - 2026-09-03: session creation goes through newsession.tmux_new_session(),
    which guarantees the LOGIN shell (a cron-born server handed out dash).
  - 2026-09-24: boot is claude-free (operator rule). The generated script only
    recreates a missing mapped session as a PLAIN SHELL at its mapped dir: it
    never types a claude launch line and runs no trust acceptor. Claude starts
    on demand only: `clanker work <project>` (which also starts claude in a
    mapped session that boot left as a plain shell) or `clanker tmux add`.
    The has-session guard uses the exact `=name` target: a bare name
    prefix-matches, so a missing `web` counted as present while `web-2` ran.
"""

import contextlib
import os
import re
import subprocess
import sys

STARTUP_SCRIPT = None    # None: ~/.tmux-startup.sh of $HOME at CALL time (law 9); tests set a path


def startup_script():
    """The boot map: an in-process caller under a test HOME never reaches the real one."""
    return STARTUP_SCRIPT or os.path.expanduser("~/.tmux-startup.sh")

_HEADER = """#!/bin/bash
# Tmux session startup — runs on boot via systemd; also the canonical
# session→path map (managed by clanker lib/tmux_manager.py — `clanker open`,
# `new` and `close` keep it; not by hand).
# Resurrect+continuum restore saved state first; this ensures every mapped
# session exists as a fallback, as a PLAIN SHELL at its mapped dir. It never
# launches Claude (operator rule, 2026-09-24): Claude starts only on demand,
# via `clanker open <project|session>`; `clanker close` ends one.

sleep 2

sessions=(
"""

_FOOTER = """)

for entry in "${sessions[@]}"; do
    name="${entry%%:*}"
    dir="${entry#*:}"
    [ -d "$dir" ] || dir="$HOME"
    # "=$name" is an exact match; a bare name would prefix-match another session.
    if ! tmux has-session -t "=$name" 2>/dev/null; then
        tmux new-session -d -s "$name" -c "$dir" -x 220 -y 50
    fi
done
"""


def list_sessions():
    """List all tmux sessions."""
    try:
        out = subprocess.check_output(["tmux", "ls"], stderr=subprocess.DEVNULL, text=True)
        return out.strip()
    except Exception:
        return ""


def startup_entries():
    """Parse the startup script's sessions array → {name: path}."""
    entries = {}
    try:
        with open(startup_script()) as f:
            for line in f:
                m = re.match(r'\s*"([^":]+):([^"]+)"', line)
                if m:
                    entries[m.group(1)] = m.group(2)
    except OSError:
        pass
    return entries


@contextlib.contextmanager
def boot_map_lock():
    """Hold the boot map for one read-modify-write (rename, keep, forget): two
    clanker commands at once must not drop each other's entry."""
    import fcntl
    d = os.path.join(os.environ.get("CLANKER_DATA", "/data/clanker"), "locks")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "boot-map.lock"), "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def write_startup(entries):
    """Regenerate the whole startup script from {name: path} (sorted)."""
    body = "".join(f'    "{n}:{p}"\n' for n, p in sorted(entries.items()))
    tmp = startup_script() + ".tmp"
    with open(tmp, "w") as f:
        f.write(_HEADER + body + _FOOTER)
    os.chmod(tmp, 0o755)
    os.replace(tmp, startup_script())


def ensure_boot_entry(name, project_path):
    """UPSERT name→path in the boot map WITHOUT touching tmux (the session
    already exists — e.g. `clanker work` just spawned it). Crash-resilience
    law (2026-07-22 OOM postmortem, audit M1): a session missing from the
    boot map silently dies with the box, so every registered-project work
    session registers here, not only those born via `init`/`tmux add`.
    Returns True when the map was (re)written, False when already current."""
    project_path = os.path.abspath(os.path.expanduser(project_path))
    with boot_map_lock():
        entries = startup_entries()
        old = entries.get(name)
        if old == project_path:
            return False
        entries[name] = project_path
        write_startup(entries)
    print(f"Boot entry: {name} → {project_path}" + (f" (was {old})" if old else ""))
    return True


def add_session(name, project_path=None, account=None):
    """Ensure a tmux session exists for a project and UPSERT its boot entry.
    Without `account` the session is a plain shell (Claude starts on demand,
    on the slot the user selects: `clanker open <name> <slot>`).
    With `account`, Claude starts on that slot through newsession (lease,
    launch, verify). Returns False when that start failed."""
    if not project_path:
        project_path = os.path.expanduser(f"~/projects/{name}")
    project_path = os.path.abspath(os.path.expanduser(project_path))
    if account:
        # Claude runs only in a registered project (lib/session_flow.py)
        import session_flow
        if not session_flow.project_of(project_path)[0]:
            print(f"'{project_path}' is outside every project: Claude starts only in a project "
                  "(clanker open <project> <slot>)", file=sys.stderr)
            return False

    # Exact targets (2026-09-24): "=name" never prefix-matches, so a missing
    # `clanker` is not taken for a running `clanker-41`; "=name:" sends the
    # keys to that session's current window only.
    exists = subprocess.run(["tmux", "has-session", "-t", f"={name}"],
                            capture_output=True).returncode == 0
    ok = True
    if exists:
        print(f"Tmux session '{name}' already exists — leaving as-is, registering for boot")
    else:
        from newsession import tmux_new_session
        r, healed = tmux_new_session(name, project_path)    # login shell guaranteed
        if r.returncode != 0:
            print(f"tmux session '{name}' not created: {(r.stderr or '').strip()[:200]}", file=sys.stderr)
            return False
        print(f"Created tmux session: {name} → {project_path} (plain shell)"
              + (f" (healed tmux default-shell: was {healed})" if healed else ""))
        if account:
            from newsession import spawn
            sess, msg = spawn(name=name, cwd=project_path, account=account,
                              start_claude_in_shell=True)
            print(msg, file=sys.stdout if sess else sys.stderr)
            ok = bool(sess)
        else:
            print(f"start Claude in it with: clanker open {name} <slot>")

    ensure_boot_entry(name, project_path)
    return ok


def _alive_sessions():
    """Names of currently-running tmux sessions (empty set when the server is
    down — which is exactly the resurrect case)."""
    try:
        out = subprocess.check_output(["tmux", "list-sessions", "-F", "#{session_name}"],
                                      stderr=subprocess.DEVNULL, text=True)
        return set(out.split())
    except Exception:
        return set()


def resurrect(dry_run=False, sync_registry=False):
    """One-command fleet recovery (audit P10, born of the 07-22 host-OOM):
    refresh the boot map, then execute the map script itself, whose per-entry
    has-session guard recreates ONLY the missing sessions, as plain shells
    (claude starts on demand via `clanker work`, 2026-09-24). That is the exact
    code path systemd runs at boot, so resurrect can never drift from proven
    boot behavior. By DEFAULT recovery is map-scoped — the registry only
    refreshes the paths of names already mapped, it never grows the fleet
    (the live registry↔fleet naming diverges enough that a blind union would
    have spawned ~34 unrequested sessions, per the 07-22 dry-run receipt);
    --sync-registry opts into adding registered projects missing from the
    map. Watchdog-friendly: exits 0 iff every mapped session is alive after."""
    from registry import Registry
    reg = Registry()
    entries = startup_entries()
    merged = dict(entries)
    unmapped = []
    for name in sorted(reg.projects):
        if name not in merged and not sync_registry:
            unmapped.append(name)
            continue
        path = os.path.abspath(os.path.expanduser(reg.get_path(name)))
        if not os.path.isdir(path):
            print(f"  skip {name}: registry path missing ({path})")
            continue
        merged[name] = path
    changed = sorted(n for n in merged if entries.get(n) != merged[n])
    kept = sorted(set(entries) - set(reg.projects))
    alive = _alive_sessions()
    missing = sorted(n for n in merged if n not in alive)
    print(f"[resurrect] boot map: {len(merged)} entries — {len(changed)} added/updated "
          f"from registry ({', '.join(changed) if changed else 'none'}), "
          f"{len(kept)} non-registry kept")
    if unmapped:
        print(f"[resurrect] {len(unmapped)} registered project(s) have no boot entry — "
              f"left alone (map them with --sync-registry): {', '.join(unmapped)}")
    print(f"[resurrect] tmux now: {len(merged) - len(missing)} of {len(merged)} mapped "
          f"sessions alive" + (f"; missing: {', '.join(missing)}" if missing else ""))
    if dry_run:
        print("[resurrect] dry-run: nothing written, nothing launched")
        return 0
    write_startup(merged)
    if missing:
        print(f"[resurrect] recreating {len(missing)} session(s) as plain shells via "
              f"{startup_script()} … (claude on demand: clanker open <project|session>)")
        r = subprocess.run(["bash", startup_script()], capture_output=True, text=True)
        if r.returncode != 0:
            print(f"[resurrect] startup script exited {r.returncode}: "
                  f"{(r.stderr or '').strip()[:300]}", file=sys.stderr)
    after = _alive_sessions()
    still = sorted(n for n in merged if n not in after)
    if still:
        print(f"[resurrect] FAILED to revive {len(still)}/{len(merged)}: "
              f"{', '.join(still)}", file=sys.stderr)
        return 1
    print(f"[resurrect] all {len(merged)} mapped sessions alive")
    return 0


def remove_session(name):
    """Remove a tmux session and its startup entry."""
    # "=name" is exact (2026-09-24): a bare target prefix-matches, so removing
    # a `clanker` that was not running killed a running `clanker-41`.
    subprocess.run(["tmux", "kill-session", "-t", f"={name}"], capture_output=True)
    print(f"Killed tmux session (if it existed): {name}")
    entries = startup_entries()
    if name in entries:
        del entries[name]
        write_startup(entries)
        print(f"Removed from startup script: {name}")
    else:
        print(f"Not found in startup script: {name}")
    return True
