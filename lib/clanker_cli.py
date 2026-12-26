"""Clanker — Self-improving development harness CLI (bin/clanker starts it).

All phases: registry, sessions, analysis, proposals, alerts, knowledge base,
onboarding, audit, GC, resource monitoring, temporal analysis, export/import.

Speed (docs/PERFORMANCE.md): a command pays for what it uses. A module is imported in
the function that needs it, and main() builds the parser of the verb it was given only.
"""

import os
import sys

# ─── Tier 1 Commands ─────────────────────────────────────────────────────────

def cmd_registry(args):
    from registry import Registry
    reg = Registry()
    if args.action == 'list':
        reg.list_projects()
    elif args.action == 'archetype':
        print(reg.get_archetype(args.name))
    elif args.action == 'hooks':
        for h in reg.get_hooks(args.name):
            print(h)
    elif args.action == 'path':
        print(reg.get_path(args.name))

def cmd_sessions(args):
    from analyze import load_sessions
    import json as _json
    sessions = load_sessions(last_days=args.last)
    if args.project:
        sessions = [s for s in sessions if s.get('project') == args.project]
    if not sys.stdin.isatty():
        # Reading from pipe — pass through
        for line in sys.stdin:
            sessions.append(_json.loads(line.strip()))
    if args.json:
        for s in sessions:
            print(_json.dumps(s))
    else:
        print(f"{'Date':<12} {'Project':<18} {'Duration':>8} {'Errors':>6} {'Tools':>6} Agent")
        print('-' * 62)
        for s in sessions:
            dur = ("live" if s.get('outcome') == "open"
                   else f"{min(s.get('duration_s', 0), 28800) // 60}m")
            errs = s.get('errors', 0)
            tools = sum(s.get('tool_uses', {}).values())
            ts = s.get('timestamp', '')[:10]
            proj = s.get('project', '?')
            print(f"{ts:<12} {proj:<18} {dur:>8} {errs:>6} {tools:>6} {s.get('agent') or 'cc'}")

def cmd_analyze(args):
    from analyze import run_analysis
    return run_analysis(args.mode, by=args.by, last_days=args.last, json_output=args.json, rewrites=args.rewrites)

def cmd_autonomy(args):
    from autonomy import report
    report(last_days=args.last, json_output=args.json)

def cmd_ecc(args):
    from ecc import cli as ecc_cli
    sys.exit(ecc_cli.run(args))

def cmd_orch(args):
    from orch import cli as orch_cli
    sys.exit(orch_cli.run(args))

def cmd_propose(args):
    from propose import generate_proposals, expire_stale, add_proposal, resolve_proposal
    if args.add:
        if not (args.project and args.desc and args.impact):
            print("propose --add requires --project, --desc and --impact", file=sys.stderr)
            return 1
        return 0 if add_proposal(args.project, args.desc, args.impact,
                                 ptype=args.type) else 1
    if args.resolve:
        return resolve_proposal(args.resolve, status=args.status, note=args.note)
    if getattr(args, 'expire_before', None):
        expire_stale(before=args.expire_before, reason=args.reason)
        return
    generate_proposals(from_retro=args.from_retro)

def cmd_review(args):
    from propose import review_proposals
    review_proposals()

def cmd_alert(args):
    from alerts import handle_alert
    handle_alert(args.action, alert_id=args.id, message=args.message, cron=args.cron, json_output=args.json)

def _version():
    """plugin.json is the single version source; None for a detached install."""
    import json
    plugin_json = os.path.join(os.path.dirname(os.path.realpath(__file__)), '..', '.claude-plugin', 'plugin.json')
    try:
        with open(plugin_json) as f:
            return json.load(f)['version']
    except (OSError, ValueError, KeyError):
        return None


def cmd_version(args):
    v = _version()
    print(f"clanker v{v}" if v else "clanker (version unknown — plugin.json missing)")

    from analyze import load_sessions
    from alerts import count_alerts
    from propose import count_pending
    from wiki import get_wiki_stats

    sessions = load_sessions(last_days=7)
    alert_count = count_alerts()
    pending = count_pending()
    wiki_stats = get_wiki_stats()

    print(f"Sessions (7d): {len(sessions)}")
    print(f"Active alerts: {alert_count}")
    print(f"Pending proposals: {pending}")
    print(f"Wiki: {wiki_stats['total_articles']} articles, {wiki_stats['total_words']} words")

def cmd_adopt(args):
    from adopt import adopt
    sys.exit(adopt(args.target, archetype=args.archetype, new=getattr(args, 'new', False)))

def cmd_create(args):
    from adopt import adopt
    sys.exit(adopt(args.name, archetype=args.archetype, new=True))

def cmd_memory_new(args):
    from memorycmd import new
    return new(args.slug, args.type, args.desc, project=args.project, body=args.body or "")

def cmd_sync(args):
    from synccmd import run as sync_run
    if args.host:
        if args.pin or args.force:
            print("sync --host: only --check or --apply", file=sys.stderr)
            sys.exit(2)
        from agy_setup import sync_host
        sys.exit(sync_host(args.host, apply=args.apply))
    mode = "apply" if args.apply else ("pin" if args.pin else "check")
    if args.force and mode == "check":
        print("sync: --force needs --apply or --pin", file=sys.stderr)
        sys.exit(2)
    sys.exit(sync_run(mode, force=args.force))

def cmd_agy_tunnel(args):
    """The tunnel of one agy device, kept up until it is stopped: what its systemd user
    unit runs (docs/AGY-ACCOUNTS.md)."""
    import agy_accounts
    import agy_tunnel
    say = lambda t: print(t, flush=True)
    sys.exit(agy_tunnel.supervise(args.device, say=say, tick=lambda h: agy_accounts.watch(h, say)))


def cmd_publish(args):
    from publishcmd import publish
    sys.exit(publish(check_only=args.check, push=args.push))

def cmd_memory_router_gen(args):
    from memorycmd import router_gen
    sys.exit(router_gen())

def cmd_memory_doctor(args):
    from memorycmd import doctor
    return doctor(project=args.project)

def cmd_doctor(args):
    if getattr(args, 'compat', False):
        from compat_watch import main as compat_main
        sys.exit(compat_main(json_out=getattr(args, 'json', False)))
    if getattr(args, 'json', False) and not getattr(args, 'harness', False):
        print("doctor: --json applies to --harness or --compat only", file=sys.stderr)
        sys.exit(2)
    if getattr(args, 'harness', False):
        from harness_lint import main as harness_main
        sys.exit(harness_main(json_out=getattr(args, 'json', False)))
    if getattr(args, 'fleet', False):
        from adopt import doctor_fleet
        sys.exit(doctor_fleet(include_secrets=getattr(args, 'secrets', False)))
    if getattr(args, 'project', None):
        from adopt import doctor_project
        sys.exit(doctor_project(args.project))
    issues = []
    reg_path = os.environ.get('CLANKER_REGISTRY', os.path.expanduser('~/projects/.clanker.yaml'))
    if os.path.exists(reg_path):
        try:
            import yaml
            with open(reg_path) as f:
                yaml.safe_load(f)
            print("✓ Registry valid")
        except Exception as e:
            print(f"✗ Registry invalid: {e}")
            issues.append("registry")
    else:
        print(f"✗ Registry missing: {reg_path}")
        issues.append("registry")

    data_dir = os.environ.get('CLANKER_DATA', '/data/clanker')
    for subdir in ['raw/sessions', 'raw/health', 'proposals', 'alerts', 'reports', 'audit', 'wiki']:
        path = os.path.join(data_dir, subdir)
        if os.path.isdir(path):
            print(f"✓ {subdir}/ exists")
        else:
            print(f"✗ {subdir}/ missing")
            issues.append(subdir)

    plugin_root = os.path.join(os.path.dirname(os.path.realpath(__file__)), '..')
    hooks_json = os.path.join(plugin_root, 'hooks', 'hooks.json')
    if os.path.exists(hooks_json):
        print("✓ Plugin hooks.json exists")
    else:
        print("✗ Plugin hooks.json missing")
        issues.append("hooks")

    if os.path.exists(os.path.expanduser('~/bin/clanker')):
        print("✓ clanker in PATH")
    else:
        print("✗ clanker not in PATH")
        issues.append("path")

    # Check hooks in settings.json
    import json as _json
    try:
        with open(os.path.expanduser('~/.claude/settings.json')) as f:
            settings = _json.load(f)
        hook_events = settings.get('hooks', {})
        has_start = any('clanker' in h.get('command', '') for m in hook_events.get('SessionStart', []) for h in m.get('hooks', []))
        has_end = any('clanker' in h.get('command', '') for m in hook_events.get('SessionEnd', []) for h in m.get('hooks', []))
        print(f"{'✓' if has_start else '✗'} SessionStart hook registered")
        print(f"{'✓' if has_end else '✗'} SessionEnd hook registered")
        if not has_start: issues.append("session-start-hook")
        if not has_end: issues.append("session-end-hook")
    except:
        print("✗ Cannot read settings.json")
        issues.append("settings")

    # Repo ↔ installed hook parity (clanker sync --check, quiet)
    try:
        from synccmd import check as _sync_check
        drifted, missing, total = _sync_check(quiet=True)
        bad = len(drifted) + len(missing)
        print(f"{'✓' if bad == 0 else '✗'} Hook sync parity ({total - bad}/{total})"
              + ("" if bad == 0 else " — run: clanker sync"))
        if bad:
            issues.append("hook-sync")
    except Exception:
        print("✗ Hook sync check errored")

    # Harness lint: one row here; `clanker doctor --harness` prints the table.
    try:
        from harness_lint import run as _lint_run, summary_line as _lint_summary
        ok, line = _lint_summary(_lint_run())
        print(f"{'✓' if ok else '✗'} {line}")
        if not ok:
            issues.append("harness-lint")
    except Exception as e:
        print(f"✗ Harness lint errored: {e}")
        issues.append("harness-lint")

    # Session-state source (2026-09-07): the dashboard's ntfy pings read Claude
    # Code's own session registry (~/.claude/sessions/<pid>.json). Every claude
    # pane lacking a live record = the notifier is blind — say so here.
    try:
        from serve import list_panes as _panes, read_session_registry as _reg, registry_coverage as _cov
        covered, total = _cov(_panes(), _reg())
        ok = total == 0 or covered > 0
        print(f"{'✓' if ok else '✗'} Session-state source: {covered}/{total} claude panes have a live Claude Code registry record")
        if not ok:
            issues.append("session-state-source")
    except Exception as e:
        print(f"✗ Session-state source check errored: {e}")
        issues.append("session-state-source")

    # The agy hosts: their state files, what `sync --host` put there, and the errors of the hooks
    try:
        from agyhost import doctor as _agy_doctor
        for ok, line in _agy_doctor():
            print(f"{'✓' if ok else '✗'} {line}")
            if not ok:
                issues.append("agy-host")
    except Exception as e:
        print(f"✗ agy host check errored: {e}")
        issues.append("agy-host")

    # Check cron jobs
    import subprocess
    try:
        crons = subprocess.check_output(["crontab", "-l"], stderr=subprocess.DEVNULL, text=True)
        has_health = "clanker alert check" in crons
        has_weekly = "clanker analyze weekly" in crons
        print(f"{'✓' if has_health else '✗'} Health check cron installed")
        print(f"{'✓' if has_weekly else '✗'} Weekly analysis cron installed")
        if not has_health: issues.append("health-cron")
        if not has_weekly: issues.append("weekly-cron")
    except:
        print("✗ Cannot read crontab")

    if issues:
        print(f"\n{len(issues)} issue(s) found")
        sys.exit(1)
    else:
        print("\nAll checks passed")

# ─── Tier 2 Commands ─────────────────────────────────────────────────────────

def cmd_compile(args):
    from wiki import compile_wiki
    articles = compile_wiki(dry_run=args.dry_run)
    if args.dry_run:
        print(f"Would write {articles} project articles (dry run)")
    else:
        print(f"Compiled {articles} project articles")
        from audit import log_change
        log_change("wiki-compiled", f"{articles} articles", {"dry_run": False})

def cmd_lint_wiki(args):
    from wiki import lint_wiki
    issues = lint_wiki()
    if issues:
        for i in issues:
            print(f"  ⚠ {i}")
        print(f"\n{len(issues)} issue(s) found")
    else:
        print("Wiki is clean — no issues found")

def cmd_init(args):
    from onboard import init_project, detect_archetype
    path = os.path.expanduser(f"~/projects/{args.name}")
    if args.detect:
        archetype, scores = detect_archetype(path)
        print(f"Detected: {archetype}")
        print(f"Scores: {scores}")
    else:
        init_project(args.name, archetype=args.archetype)
        from audit import log_change
        log_change("project-init", args.name, {"archetype": args.archetype})
        # Set up tmux session
        if not args.no_tmux:
            from tmux_manager import add_session
            add_session(args.name, path)

def cmd_remove(args):
    """`clanker remove <project> [-y] [--force]` (also `project remove`): take a
    project out of clanker; the repo stays. Asks first (a script needs -y); its
    session ends through `close`, which refuses while Claude is working."""
    from onboard import remove_project
    from audit import log_change
    from registry import Registry
    from newsession import _session_exists
    import session_flow as sf
    name = args.name
    reg = Registry()
    if name not in reg.projects:
        _err(f"no project '{name}' (clanker project ls lists them)")
        return 1
    sess = next((n for n in (f"{name}-cc", name) if _session_exists(n)), None)   # its session (name before 12-08)
    live = bool(sess)
    summary = (f"remove the project '{name}' from clanker — the repo {reg.get_path(name)} stays:\n"
               "  deleted: its registry entry, its per-project settings.json, .claude/clanker.local.md, "
               "its wiki article"
               + (f"\n  its session '{sess}' closes: Claude exits cleanly" if live else ""))
    if not getattr(args, "yes", False):
        if not _interactive():
            _err(summary + f"\nnot a terminal: confirm with  clanker remove {name} -y")
            return 2
        print(summary, file=sys.stderr)
        if not _yes(f"remove '{name}'?", False):
            _say(f"kept '{name}'")
            return 1

    def end_session():
        if not sess or not _session_exists(sess):
            return True
        rc, msg = sf.close(sess, yes=True, force=getattr(args, "force", False), progress=_progress)
        (_say if rc == 0 else _err)(msg)
        return rc == 0

    ok = remove_project(name, force_schedules=getattr(args, 'force_schedules', False),
                        end_session=end_session)
    if not ok:
        return 1          # gate refused (exit-code honesty, repo law 2)
    log_change("project-removed", name)
    return 0


def cmd_schedules(args):
    """Inventory scheduled work on this machine and plan its decommission."""
    import schedules
    from registry import Registry
    items = schedules.scan()
    active = [i for i in items if i["active"]]

    if args.action == 'scan':
        if args.project:
            reg = Registry()
            path = reg.get_path(args.project) or os.path.expanduser(f"~/projects/{args.project}")
            items = schedules.for_project(items, path)
            active = [i for i in items if i["active"]]
            print(f"scheduled work referencing {path}: {len(active)} active "
                  f"({len(items) - len(active)} already disabled)")
        else:
            print(f"scheduled items: {len(active)} active "
                  f"({len(items) - len(active)} already disabled)")
        for i in items:
            flag = ' ' if i["active"] else '~'
            where = i["path"] or i["unit"]
            print(f" {flag}[{i['source']:8s}] {where}:{i['line_no']}  {i['line'][:88]}")
        return 0

    if args.action == 'audit':
        try:
            reg = Registry()
            known = [reg.get_path(n) for n in reg.projects]
        except Exception:
            known = []
        known = [k for k in known if k]
        rogue = schedules.unowned(active, known_paths=known)
        print(f"ORPHANED scheduled work — active, under a home root, owned by NO "
              f"registered project: {len(rogue)}")
        for i in rogue:
            where = i["path"] or i["unit"]
            print(f"  [{i['source']:8s}] {where}:{i['line_no']}")
            print(f"      paths: {', '.join(i['paths'])}")
            print(f"      {i['line'][:100]}")
        if rogue:
            print("\nThese are the yon class: the project is gone, the machine "
                  "kept its work. Disposition each one (some may still feed live "
                  "research even though the repo is dead).")
        return 0

    if args.action == 'plan-disable':
        # --path is required for ORPHANS: a retired repo is no longer in the
        # registry, so name lookup cannot reach it — and orphans are the whole
        # point of this verb (yon was unregistered while its cron still ran).
        if args.path:
            path = os.path.abspath(os.path.expanduser(args.path))
        elif args.project:
            reg = Registry()
            path = reg.get_path(args.project) or os.path.expanduser(f"~/projects/{args.project}")
        else:
            print("plan-disable requires --project or --path", file=sys.stderr)
            return 1
        mine = [i for i in schedules.for_project(items, path) if i["active"]]
        if not mine:
            print(f"no active scheduled work references {path}")
            return 0
        cmds, needs_sudo = schedules.plan(mine, reason=args.reason)
        print(f"# {len(mine)} active item(s) reference {path}")
        print("# nothing is deleted: cron.d files are renamed, crontab lines commented")
        for c in cmds:
            print(c)
        if needs_sudo:
            print("# (root-owned; run these yourself — clanker never sudoes)")
        return 0
    return 1

def cmd_tmux(args):
    from tmux_manager import list_sessions, add_session, remove_session
    if args.action == 'list':
        print(_with_accounts(list_sessions()))
    elif args.action == 'add':
        import accounts
        slot, _rest, err = accounts.take_slot(list(args.extra or []))
        if err:
            print(err, file=sys.stderr)
            return 2
        if not add_session(args.name, args.path, account=slot):
            return 1
    elif args.action == 'remove':
        remove_session(args.name)
    elif args.action == 'accept-trust':
        # Answer Claude's workspace-trust dialog (YES) in the named pane, or in
        # every boot-mapped pane — the boot script calls this after launching.
        from newsession import accept_trust_prompts
        from tmux_manager import startup_entries
        names = [args.name] if args.name else sorted(startup_entries())
        done = accept_trust_prompts(names, timeout=args.timeout)
        print(f"accept-trust: answered {len(done)} of {len(names)} pane(s)"
              + (f": {', '.join(done)}" if done else ""))

def _with_accounts(listing):
    """`tmux ls` lines, each Claude session tagged with the account slot its
    process runs on (read from the process, every slot's registry)."""
    try:
        import accounts
        import claude_registry
        import subprocess
        sl, _err = accounts.slots_or_home()
        # pane id -> session: a record names the session its client came through
        # (the dashboard's web-* bridge while a web terminal is open), the pane is exact
        p = subprocess.run(["tmux", "list-panes", "-a", "-F", "#{pane_id} #{session_name}"],
                           capture_output=True, text=True)
        session_of = dict(ln.split(" ", 1) for ln in p.stdout.splitlines() if " " in ln)
        slot_of = {}
        for rec in claude_registry.read_all(sl):
            sess = session_of.get(rec.get("pane_id")) or rec.get("tmux_session")
            if sess and not sess.startswith("web-"):
                s = accounts.slot_of_pid(rec["pid"], sl)
                slot_of[sess] = s["id"] if s else "?"
    except Exception:
        return listing
    out = []
    for line in (listing or "").splitlines():
        name = line.split(":", 1)[0]
        out.append(line + (f"  [account {slot_of[name]}]" if name in slot_of else ""))
    return "\n".join(out)


def _interactive():
    return sys.stdin.isatty() and sys.stdout.isatty()


def _ask_account(what):
    """On a terminal, the user picks the slot from the usable ones; otherwise None
    (the caller fails, exit 2). The user always selects: no default."""
    import accounts
    try:
        sl = accounts.slots(online=True)
    except accounts.AccountsError as e:
        print(f"account slots unavailable: {e}", file=sys.stderr)
        return None
    if len(sl) == 1 and sl[0].get("single"):
        return sl[0]["id"]
    if not _interactive():
        return None
    good = [s for s in sl if s["usable"]]
    if not good:
        print("no usable account slot\n" + accounts.usable_summary(sl), file=sys.stderr)
        return None
    print(f"Account for {what}:")
    for s in good:
        warn = ("  ! " + "; ".join(s["warnings"])) if s["warnings"] else ""
        print(f"  {accounts.label(s)}{'  (home login)' if s['home'] else ''}{warn}")
    for s in sl:
        if not s["usable"] and s["status"] != "empty":
            print(f"  {s['id']}: not usable — {s['why']}")
    ids = [s["id"] for s in good]
    while True:
        try:
            got = input(f"account [{'/'.join(ids)}]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return None
        if got in ids:
            return got
        if not got:
            return None
        print(f"  '{got}' is not one of {', '.join(ids)}")


def _need_account(slot, what, usage):
    """(account, rc): the slot word given, or the one picked on a terminal; else
    rc 2 after saying how to name one."""
    acct = slot or _ask_account(what)
    if acct:
        return acct, 0
    import accounts
    try:
        summary = accounts.usable_summary(accounts.slots(online=True))
    except accounts.AccountsError as e:
        summary = f"account slots unavailable: {e}"
    print(f"choose an account for {what}: {usage}\n{summary}", file=sys.stderr)
    return None, 2


def _words(args):
    """(slot word, other words) of a session command, or exit 2 on two slots. A slot
    is a Claude Code account (a1, a3, …) or an agy account (g1, g2, …: the registry's
    hosts name them, docs/AGY-ACCOUNTS.md). With no agy account named there, g words
    are refused, never taken for a name."""
    import accounts
    words = list(getattr(args, 'words', None) or [])
    old = [w for w in words if _old_agy_slot(w)]
    if old and _agy_accounts():
        known = _agy_accounts()
        both = old + [w for w in words if accounts.SLOT_RX.match(w)]
        if len(both) > 1:
            _err(f"two accounts named: {' and '.join(both)} — name one")
            sys.exit(2)
        if old[0] not in known:
            _err(f"no agy account '{old[0]}' (accounts: {', '.join(sorted(known))})")
            sys.exit(2)
        return old[0], [w for w in words if w != old[0]]
    if old:
        rest = " ".join(w for w in words if w not in old and w.lower() not in ("agy", "cc"))
        hint = "clanker ls agy" if getattr(args, "command", "") in ("ls", "list") else f"clanker agy {rest}".rstrip()
        _err(f"{old[0]}: agy has no accounts (it runs on its host's own login) — {hint}")
        sys.exit(2)
    slot, rest, err = accounts.take_slot(words)
    if err:
        _err(err)
        sys.exit(2)
    return slot, rest




def _old_agy_slot(word):
    """Is it an agy account word: g1 … g99."""
    return len(word) in (2, 3) and word[0] == "g" and word[1] in "123456789" and word[2:] in ("", *"0123456789")


def _agy_accounts():
    """{g1: host, …} of the agy accounts the registry names ({}: one login, no words)."""
    import agy_accounts
    try:
        return agy_accounts.by_word()
    except agy_accounts.SwitchError as e:
        _err(str(e))
        sys.exit(1)


def _slot_agent(agent, slot):
    """The agent an account word implies: g2 is agy's. Exit 2 on `cc g2`."""
    if slot and _old_agy_slot(slot):
        if agent == "cc":
            _err(f"{slot} is an agy account; Claude Code's are a1, a2, …")
            sys.exit(2)
        return "agy"
    return agent


def _cc_slot(slot):
    return bool(slot) and not _old_agy_slot(slot)


def _remote_names(words, local):
    """{name: (host, user)} of the Antigravity sessions, read over ssh only when the
    words do not already name a local session or project exactly (a local `open`
    never waits on a remote host)."""
    import agy
    import fleet
    name, how, _s = fleet.resolve(words, local) if words else (None, "", [])
    if name and how in ("exact", "case"):
        return {}                         # names are unique across the box and the hosts
    if not agy.hosts():
        return {}
    return agy.session_names()


AGENT_WORDS = ("agy", "cc")


def _take_agent(words):
    """(agent word or None, other words): `agy` (Antigravity on a remote host) or `cc`
    (Claude Code here), wherever it stands — `clanker new agy model4301`. Exit 2 on two."""
    found = [w for w in words if w.lower() in AGENT_WORDS]
    if len(found) > 1:
        _err(f"two agents named: {' and '.join(found)} — name one (agy or cc)")
        sys.exit(2)
    return (found[0].lower() if found else None), [w for w in words if w.lower() not in AGENT_WORDS]


def _no_agy_account(slot, rest):
    """A Claude account word with agy is refused (exit 2)."""
    if not slot:
        return 0
    if _agy_accounts():
        _err(f"{slot} is a Claude Code account; agy's are {', '.join(sorted(_agy_accounts()))}")
        return 2
    _err(f"{slot} is a Claude Code account; agy has none (it runs on its host's own login) — "
         f"agy: clanker agy {' '.join(rest)}".rstrip() + f" · Claude Code: clanker cc {' '.join(rest + [slot])}")
    return 2


# ─── one grammar for both agents (operator 2026-12-08, docs/UNIFIED-SESSIONS.md) ──
#   clanker open [cc|agy] [<project|session>|-] [<name>] [slot]   go there; start what is missing
#   clanker new  [cc|agy] [<project>] [<name>] [slot]             another session
#   clanker cc|agy [open|new] …   is rewritten to that form in main() (_agent_first)

_READS = None


def _agent_first(argv):
    """`clanker cc|agy [open|new] …` → `clanker open|new cc|agy …`: the agent-first
    spelling is a rewrite, not a second grammar (D1). `clanker agy -h` stays its help."""
    if not argv or argv[0].lower() not in AGENT_WORDS or argv[1:2] in (["-h"], ["--help"]):
        return argv
    rest, verb = argv[1:], "open"
    if rest and rest[0].lower() in ("open", "new"):
        verb, rest = rest[0].lower(), rest[1:]
    return [verb, argv[0].lower()] + rest


def _reads():
    """Every agy host, read once per command (one ssh call each, in parallel)."""
    global _READS
    import agy
    if _READS is None:
        _READS = agy.read_all() if agy.hosts() else []
    return _READS


def _agy_rows():
    import agy
    return agy.rows(reads=_reads())[0] if _reads() else []


def _host_projects():
    """{project: host read} of the projects on the reachable agy hosts."""
    import agy
    out = {}
    for r in _reads():
        if not r["error"]:
            for n in agy.projects(r["host"], r):
                out.setdefault(n, r)
    return out


def _case(word, names):
    """`word` as one of `names`: exact, else case aside; None when neither."""
    if not word:
        return None
    if word in names:
        return word
    return {n.lower(): n for n in names}.get(word.lower())


def _say_down():
    for r in _reads():
        if r["error"]:
            _err(f"{r['host']['name']} cannot be reached: {r['error']}")


def cmd_open(args):
    """`clanker open [cc|agy] [<project|session>|-] [<name>] [<slot>]` — go there
    (`work` and `clanker cc|agy …` are the same command). A session: attach; a kept
    shell gets its agent started (Claude on the account named or picked); a slot
    moves a running Claude, after a question (-y in a script). A project: the
    agent's session of it, started when none runs. A project and a name: that
    session, started when missing. A session of the other agent than the one named:
    move the work (docs/UNIFIED-SESSIONS.md). `-`: the session you came from. No
    name: a picker on a terminal."""
    import session_flow as sf
    from newsession import _session_exists
    slot, rest = _words(args)
    agent, rest = _take_agent(rest)
    agent = _slot_agent(agent, slot)
    if agent == "agy" and _cc_slot(slot):
        return _no_agy_account(slot, rest)
    projs = sf.projects()
    if rest == ["-"]:
        name = _history().get("prev")
        if name and not _session_exists(name):
            name = sf.renames().get(name, name)
        if name and not _session_exists(name) and sf.agent_of(name) != "cc":
            row = next((r for r in _agy_rows() if r["name"] == name), None)
            if row:
                return _open_agy(args, name, slot, row=row)
            _say_down()
        if not name or not _session_exists(name):
            _err("no previous session to go back to" + (f" ('{name}' is gone)" if name else ""))
            return 1
        return _open_local(args, name, slot, projs)
    if not rest:
        return _open_unnamed(args, agent, slot, projs)
    if len(rest) >= 2:
        # a project, then a name: that session of the project
        p = _case(rest[0], projs)
        if not p and agent != "cc" and _reads():
            p = _case(rest[0], _host_projects())
        if p:
            return _open_named(args, p, rest[1:], agent, slot, projs)
    return _open_target(args, rest, agent, slot, projs)


def _open_target(args, rest, agent, slot, projs):
    """`open [agent] <word…>`: a session (either agent; its base name too:
    pentest → pentest-agy; an old name after a rename), or a project."""
    import fleet
    import session_flow as sf
    q = " ".join(rest)
    ren = sf.renames()
    local = set(fleet.session_names())
    if q in ren and q not in local and q not in projs:
        _say(f"'{q}' is now '{ren[q]}'")
        rest = [ren[q]]
    hit, how, _s = fleet.resolve(rest, sorted(local | set(projs)))
    exact = hit if how in ("exact", "case") else None
    remote = bool(_reads()) if (agent == "agy" or not exact) else False
    rrows = {r["name"]: r for r in _agy_rows()} if remote else {}
    hprojs = _host_projects() if remote else {}
    sessions = local | set(rrows)
    bases = {}
    for n in sessions:
        b = sf.strip_agent(n)
        if b != n and b not in sessions:
            bases.setdefault(b, []).append(n)
    if exact and not remote:
        name = exact
    elif _case(sf.strip_agent(q), bases) and not _case(q, sessions | set(projs) | set(hprojs)):
        name = _case(sf.strip_agent(q), bases)          # the name without its agent suffix
        if name != sf.strip_agent(q) and len(bases[name]) == 1:
            _say(f"→ {bases[name][0]}")
    else:
        if remote and not rrows and not hprojs:
            _say_down()
        hint = ("clanker ls lists sessions, clanker project ls projects; clanker new <project> starts one"
                if agent != "agy" else "projects on the agy host: " + (", ".join(sorted(hprojs)) or "none"))
        name = _resolve_name(rest, sorted(sessions | set(projs) | set(hprojs)),
                             what="session or project", hint=hint)
        if not name:
            return 1
    if name in projs or name in hprojs:
        return _open_project(args, name, agent or ("cc" if name in projs else "agy"), slot, projs)
    if name in bases:
        hits = sorted(bases[name])
        if agent and any(sf.agent_of(h) == agent for h in hits):
            hits = [h for h in hits if sf.agent_of(h) == agent]
        if len(hits) > 1:
            if not _interactive():
                _err(f"'{name}' is {' and '.join(hits)} — name one (or the agent: clanker open cc|agy {name})")
                return 2
            name = _pick(hits, f"'{name}' is more than one session — which?")
            if not name:
                return 1
        else:
            name = hits[0]
    if name in rrows and name not in local:
        if agent == "cc":
            return _move_work(args, name, "agy", "cc", slot, rrows[name])
        return _open_agy(args, name, slot, row=rrows[name])
    if agent == "agy":
        if sf.agent_of(name) == "cc" or _is_claude(name):
            return _move_work(args, name, "cc", "agy", slot, None)
        _err(f"'{name}' is a shell here, not an agy session (clanker ls agy lists them)")
        return 1
    return _open_local(args, name, slot, projs)


def _is_claude(name):
    from newsession import _pane_command
    return _pane_command(name) == "claude"


def _open_unnamed(args, agent, slot, projs):
    """`open [agent]` with no name: the agent's session of the project you are in;
    else a picker (terminal) or the last session."""
    import fleet
    import session_flow as sf
    from newsession import read_last
    here = sf.project_of(os.getcwd(), projs)[0]
    if agent == "cc" and here:
        return _open_project(args, here, "cc", slot, projs)
    if agent == "agy":
        hp = _host_projects()
        if here and _case(here, hp):
            return _open_project(args, _case(here, hp), "agy", slot, projs)
        if not _reads():
            _err("no Antigravity host configured (registry: hosts: <name>: agent: agy)")
            return 2
        if _interactive() and hp:
            got = _pick(sorted(hp), "which project on the agy host?",
                        [f"{n:30} {hp[n]['host']['name']}" for n in sorted(hp)])
            return _open_project(args, got, "agy", slot, projs) if got else 1
        _say_down()
        _err("name the project: clanker open agy <project> — projects there: " + (", ".join(sorted(hp)) or "none"))
        return 2
    if _interactive():
        rs = [r for r in fleet.collect()[0] if (r["claude"] or r.get("agy")) and (not agent or r.get("agent") == agent)]
        if not rs:
            _err("no agent sessions — start one: clanker open <project> [slot]")
            return 1
        labels = [f"{r['name'][:30]:30} {(r.get('agent') or '')[:6]:6} {','.join(r['slots']):5} {r['state']:9} "
                  f"{fleet.ago(r['since_s'])}" for r in rs]
        name = _pick([r["name"] for r in rs], "open which?", labels)
        if not name:
            return 1
        row = next(r for r in rs if r["name"] == name)
        if row.get("host"):
            return _open_agy(args, name, slot, row=row)
        return _open_local(args, name, slot, projs)
    name = read_last()
    if name and name not in fleet.session_names():
        name = sf.renames().get(name, name)
    if not name or name not in fleet.session_names():
        _err("no session to open — name one: clanker open <project|session> [slot]")
        return 1
    return _open_local(args, name, slot, projs)


def _open_project(args, p, agent, slot, projs):
    """The agent's session of project `p`: <p>-<agent>, else the project's only
    session of that agent, else a choice (terminal; a script: the one used last);
    none runs: it starts (D2). A project only on the other machine: clone offered."""
    import session_flow as sf
    if getattr(args, "print_path", False):
        if p in projs:
            print(projs[p])
            return 0
        _err(f"'{p}' is not a project here")
        return 1
    if agent == "cc":
        if p not in projs:
            if not _clone_here(p):
                return 1
            projs = sf.projects()
        got = _cc_session_of(p)
        if got is False:
            return 1
        if got:
            return _open_local(args, got, slot, projs)
        return _start_cc(args, p, projs[p], [], slot)
    return _open_agy_project(args, p, projs, slot)


def _cc_session_of(p):
    """Project p's Claude Code session here: p-cc, else the session named p (its name
    before 2026-12-08), else its only Claude session; several: a choice. None: none
    (start one); False: cancelled."""
    import fleet
    import session_flow as sf
    from newsession import _session_exists
    for n in (f"{p}-cc", p):
        if _session_exists(n):
            return n
    rs = [r for r in fleet.rows() if r["project"] == p and (r["claude"] or sf.agent_of(r["name"]) == "cc")]
    if not rs:
        return None
    rs.sort(key=lambda r: (not r["attached"], r["since_s"] if r["since_s"] is not None else 1e12))
    if len(rs) > 1 and _interactive():
        labels = [f"{r['name'][:30]:30} {','.join(r['slots']):5} {r['state']:9} {fleet.ago(r['since_s'])}" for r in rs]
        got = _pick([r["name"] for r in rs] + ["(a new session)"],
                    f"{p} has {len(rs)} Claude Code sessions — which?", labels + ["a new session"])
        if not got:
            return False
        return None if got == "(a new session)" else got
    if len(rs) > 1:
        _say(f"{p} has {len(rs)} Claude Code sessions ({', '.join(r['name'] for r in rs)}): opening {rs[0]['name']}")
    return rs[0]["name"]


def _open_named(args, p, label, agent, slot, projs):
    """`open [agent] <project> <name>`: that session (<name>-<agent>, or its name
    before 2026-12-08), else started in the project."""
    import fleet
    import session_flow as sf
    from newsession import _slug
    want = _slug(" ".join(label))
    if sf.agent_of(want):
        if agent and agent != sf.agent_of(want):
            _err(f"'{want}' is a {sf.agent_of(want)} session's name; a {agent} session is named "
                 f"{sf.strip_agent(want)}-{agent}")
            return 2
        agent = sf.agent_of(want)
    base = sf.strip_agent(want)
    if agent in (None, "cc"):
        local = set(fleet.session_names())
        for n in (f"{base}-cc", want):
            if n in local and (n != want or sf.agent_of(n) == "cc" or _is_claude(n)):
                return _open_local(args, n, slot, projs)
    if agent in (None, "agy") and _reads():
        rrows = {r["name"]: r for r in _agy_rows()}
        for n in (f"{base}-agy", want):
            if n in rrows:
                return _open_agy(args, n, slot, row=rrows[n])
    agent = agent or ("cc" if p in projs else "agy")
    if agent == "cc":
        if p not in projs:
            if not _clone_here(p):
                return 1
            projs = sf.projects()
        return _start_cc(args, p, projs[p], [base], slot)
    if _cc_slot(slot):
        return _no_agy_account(slot, [p, base])
    rd = _agy_host_of(p, projs)
    if not rd:
        return 1
    return _start_agy(args, rd["host"], p, [base], slot)


def _start_cc(args, p, place, label, slot, usage=None):
    """A new Claude Code session of project p at `place`, named from `label` or the
    project (…-cc), on the account named or picked; kept across reboots."""
    import session_flow as sf
    from newsession import spawn
    try:
        name = sf.session_name(p, label, "cc")
    except ValueError as e:
        _err(str(e))
        return 2
    shell = bool(getattr(args, "shell", False))
    acct = None
    if not shell:
        acct, rc = _need_account(slot, f"session '{name}' in {p}", usage or f"clanker open {p} <slot>")
        if rc:
            return rc
    sess, msg = spawn(name=name, cwd=place, shell=shell, account=acct, resume=args.resume)
    (_say if sess else _err)(msg)
    if not sess:
        return 1
    if not getattr(args, "no_boot", False):
        sf.keep(sess, place, say=_say)
    return _finish(args, {"session": sess, "action": "started", "project": p, "path": place,
                          "account": acct, "agent": "cc"})


def _open_local(args, name, slot, projs):
    """A session here: attach; Claude starts in a kept shell (which gets its -cc
    name first, when it is a boot-map session); a slot moves a running Claude after
    a question."""
    import fleet
    import session_flow as sf
    from newsession import pane_info, spawn, SHELLS, _pane_command
    from tmux_manager import startup_entries
    path = projs.get(name)
    if getattr(args, "print_path", False):
        if not path:
            _err(f"'{name}' is not a project")
            return 1
        print(path)
        return 0
    data = {"session": name, "project": None, "action": "attached", "agent": "cc"}
    cmd = _pane_command(name)
    if cmd == "claude":
        if slot:
            rc = _move_account(args, name, slot)
            if rc is None:
                pass                                      # not moved: attach
            elif rc:
                return rc
            else:
                data.update(action="switched", account=slot)
    elif cmd in SHELLS and not args.shell:
        pane = pane_info(name) or {}
        boot = startup_entries()
        place = path or boot.get(name) or projs.get(sf.strip_agent(name)) or pane.get("path") or ""
        proj, _root = sf.project_of(place, projs)
        if not proj:
            note = (f"'{name}' is a shell in {place or '?'}, outside every project: Claude starts only "
                    "in a project (clanker open <project>)")
            if slot:
                _err(note)
                return 1
            _say(note)
        else:
            acct, rc = _need_account(slot, f"session '{name}'", f"clanker open {name} <slot>")
            if rc:
                return rc
            if not sf.agent_of(name) and name in boot:
                # a kept session named before 2026-12-08: Claude Code starts in it, so it
                # gets its agent's name first (in place: nothing in it is touched)
                new = sf.unique_name(name, "cc", set(fleet.session_names()))
                ok, msg = sf.rename_local(name, new)
                (_say if ok else _err)(msg)
                if ok:
                    name = data["session"] = new
            sess, msg = spawn(name=name, cwd=place, account=acct, resume=args.resume,
                              start_claude_in_shell=True)
            (_say if sess else _err)(msg)
            if not sess:
                return 1
            if not getattr(args, "no_boot", False):
                sf.keep(name, place, say=_say)
            data.update(action="started", project=proj, path=place, account=acct)
    elif slot and not args.shell:
        _err(f"'{name}' runs {cmd or 'nothing'}, not Claude — nothing to move")
        return 1
    if args.detach and cmd == "claude" and not slot:
        _say(f"session '{name}' already exists — attach with: clanker open {name}")
    return _finish(args, data)


def _move_account(args, name, slot):
    """D3: a slot on a running Claude moves it there, after a y/n on a terminal (a
    script: -y). Returns 0 moved, None not moved (attach anyway), else the exit code."""
    import fleet
    row = next((r for r in fleet.rows() if r["name"] == name), None)
    cur = [s for s in (row["slots"] if row else []) if s]
    if cur == [slot]:
        _say(f"'{name}' runs on {slot} already")
        return None
    now = ",".join(cur) or "another account"
    if not getattr(args, "yes", False):
        if not _interactive():
            _err(f"'{name}' runs on {now}: moving it to {slot} needs -y in a script "
                 f"(clanker open {name} {slot} -y)")
            return 2
        if not _yes(f"'{name}' runs on {now} — move it to {slot}? (Claude restarts there with this "
                    "conversation)", False):
            _say(f"not moved: '{name}' stays on {now}")
            return None
    from session_switch import switch
    ok, msg = switch(name, slot, progress=_progress, force=args.force)
    (_say if ok else _err)(msg)
    return 0 if ok else 1


def _open_agy_project(args, p, projs, slot=None):
    """Project p's agy session on its host: p-agy, else its only one, else a choice
    (terminal; a script: the one used last); none: a new one."""
    import agy
    import agy_accounts
    if _cc_slot(slot):
        return _no_agy_account(slot, [p])
    rd = _agy_host_of(p, projs)
    if not rd:
        return 1
    h = rd["host"]
    same = {x["name"] for x in agy.hosts().values() if agy_accounts.work_name(x) == h["name"]}
    mine = agy.project_sessions(_agy_rows(), same, p)
    pick = next((r for r in mine if r["name"] == f"{p}-agy"), None)
    if not pick and mine:
        if len(mine) > 1 and _interactive():
            from fleet import ago
            labels = [f"{r['name'][:30]:30} {r['state']:9} {ago(r['since_s'])}" for r in mine]
            got = _pick([r["name"] for r in mine] + ["(a new session)"],
                        f"{p} has {len(mine)} agy sessions on {h['name']} — which?", labels + ["a new session"])
            if not got:
                return 1
            if got == "(a new session)":
                return _start_agy(args, h, p, [], slot)
            pick = next(r for r in mine if r["name"] == got)
        else:
            pick = mine[0]                    # the one a person was in last
            if len(mine) > 1:
                _say(f"{p} has {len(mine)} agy sessions on {h['name']} "
                     f"({', '.join(r['name'] for r in mine)}): opening {pick['name']}")
    if pick:
        return _open_agy(args, pick["name"], slot, row=pick)
    return _start_agy(args, h, p, [], slot)


def _agy_host_of(p, projs):
    """The read of the agy host that has project p; a project only here: a clone
    there is offered (D6b). None after saying why."""
    if not _reads():
        _err("no Antigravity host configured (registry: hosts: <name>: agent: agy)")
        return None
    rd = _host_projects().get(p)
    if rd:
        return rd
    if p in projs:
        return _clone_there(p, projs[p])
    _say_down()
    _err(f"no project '{p}' on the agy host — projects there: " + (", ".join(sorted(_host_projects())) or "none"))
    return None


def _agy_account_host(h, slot, what, usage):
    """The host to start agy on for work on h: the account named, else the only one,
    else the one picked on a terminal. None after saying why (the second value: the
    exit code)."""
    import agy_accounts
    mine = {a: x for a, x in _agy_accounts().items() if agy_accounts.work_name(x) == h["name"]}
    if slot and slot not in mine:
        _err(f"account {slot} works on {agy_accounts.work_name(_agy_accounts()[slot])}, not on {h['name']}")
        return None, 2
    if not slot and len(mine) > 1:
        import agy
        from fleet import pct
        us = {u["id"]: u for u in agy.usage(_reads(), _agy_rows())}
        names = sorted(mine)
        labels = [f"{a:4} {mine[a]['name']:12} 5H {pct(us[a]['five_hour'])}  7D {pct(us[a]['seven_day'])}"
                  + (f"  ! {us[a]['why'][:60]}" if us[a]["why"] else "") for a in names]
        slot = _pick(names, f"account for {what}", labels) if _interactive() else None
        if not slot:
            if not _interactive():
                _err(f"choose an account for {what}: {usage} ({', '.join(names)})")
            return None, 2
    dst = mine[slot] if slot else h
    ok, why = agy_accounts.ready(dst)
    if not ok:
        _err(why)
        return None, 1
    return dst, 0


def _start_agy(args, h, project, label, slot=None):
    """Start agy in a new session for work on host h (on the account `slot`, or the one
    picked), then attach unless -d."""
    import agy
    if getattr(args, "shell", False):
        _err("--shell: plain shells on a remote host are not clanker sessions")
        return 2
    # --resume <id> → agy --conversation <id>; bare --resume → agy --continue (its newest
    # conversation there: agy has no picker flag, the picker is /resume inside agy)
    h, rc = _agy_account_host(h, slot, f"a new agy session of {project}", f"clanker new agy {project} <account>")
    if not h:
        return rc
    name, msg = agy.start(h["name"], project, label, resume=args.resume)
    (_say if name else _err)(msg)
    if not name:
        return 1
    _result(args, {"session": name, "action": "started", "project": project, "host": h["name"], "agent": "agy"})
    if args.detach or getattr(args, "json", False):
        return 0
    ok, msg = agy.attach(name)
    (_say if ok else _err)(msg)
    return 0 if ok else 1


# ─── crosswork: a project on both machines, work moved between agents (D6) ──

def _origin(h, path):
    """The `origin` URL of the checkout at `path` — here (h None) or on host h."""
    import subprocess
    import remote
    try:
        if h is None:
            p = subprocess.run(["git", "-C", path, "remote", "get-url", "origin"], capture_output=True, text=True)
        else:
            p = remote.run(h, f"git -C {remote.q(path)} remote get-url origin", retry_down=True)
    except remote.RemoteError as e:
        _err(str(e))
        return ""
    return p.stdout.strip() if p.returncode == 0 else ""


def _clone_here(p):
    """Project p is only on an agy host: offer (terminal) to clone it here through its
    origin and register it (clanker adopt). True when it is a project here now."""
    import agy
    import session_flow as sf
    rd = _host_projects().get(p)
    if not rd:
        _err(f"no project '{p}' here or on the agy host")
        return False
    h = rd["host"]
    url = _origin(h, agy.projects(h, rd)[p])
    if not url:
        _err(f"'{p}' is only on {h['name']} and has no git remote (origin) to clone it from: "
             f"add one there and push, then: clanker adopt <url>")
        return False
    if not _interactive():
        _err(f"'{p}' is only on {h['name']}: to work on it here, clone it: clanker adopt {url}")
        return False
    if not _yes(f"'{p}' is only on {h['name']} — clone it here from {url} and register it?", True):
        return False
    from adopt import adopt
    adopt(url)
    if p in sf.projects():
        return True
    _err(f"'{p}' is not a project here after the clone (see above)")
    return False


def _clone_there(p, path):
    """Project p is only here: offer (terminal) to clone it on the agy host through
    its origin. The host's read when it is there now, else None."""
    global _READS
    import remote
    ok = [r for r in _reads() if not r["error"]]
    if not ok:
        _say_down()
        return None
    if len(ok) > 1 and _interactive():
        got = _pick([r["host"]["name"] for r in ok], f"clone '{p}' on which agy host?")
        ok = [r for r in ok if r["host"]["name"] == got] if got else []
        if not ok:
            return None
    h = ok[0]["host"]
    url = _origin(None, path)
    root = h.get("projects_root") or "~/projects"
    if not url:
        _err(f"'{p}' has no directory on {h['name']} and no git remote (origin) to clone it from: "
             f"add one and push, then run this again")
        return None
    import agy
    cmd = f"git clone {remote.q(url)} {agy._root_word(root)}/{remote.q(p)}"
    if not _interactive():
        _err(f"'{p}' has no directory on {h['name']}; to work on it with agy, clone it there:\n"
             f"  ssh {remote.target(h)} 'git clone {url} {root}/{p}'")
        return None
    if not _yes(f"'{p}' is not on {h['name']} — clone it there from {url}?", True):
        return None
    _progress(f"cloning {p} on {h['name']}…")
    try:
        r = remote.run(h, cmd, timeout=600, retry_down=True)
    except remote.RemoteError as e:
        _err(str(e))
        return None
    if r.returncode != 0:
        _err(f"git clone on {h['name']} failed: {(r.stderr or r.stdout).strip()[-400:]}")
        return None
    _READS = None                                  # read the host again: the project is there now
    rd = _host_projects().get(p)
    if not rd:
        _err(f"cloned, but '{p}' is not among {h['name']}'s projects (its projects_root: {root})")
    return rd


def _create_there(h, word):
    """D4: a new project on agy host h: <projects_root>/<word>, git init. True if made."""
    global _READS
    import agy
    where, err = agy.create_project(h, word)
    if err:
        _err(err)
        return False
    _say(f"created project '{word}' on {h['name']} ({where}, git)")
    _READS = None
    return True


_GIT_STATE = ('cd {path} || exit 9; b=$(git symbolic-ref --short -q HEAD); d=$(git status --porcelain | wc -l); '
              'u=$(git rev-parse --abbrev-ref --symbolic-full-name @{{u}} 2>/dev/null); '
              'a=-; [ -n "$u" ] && a=$(git rev-list --count @{{u}}..HEAD); '
              'echo "branch=$b dirty=$d upstream=$u ahead=$a"')


def _git_state(h, path):
    """{branch, dirty, upstream, ahead} of the checkout at `path` (here, or on host h),
    or {error}."""
    import subprocess
    import remote
    script = _GIT_STATE.format(path=remote.q(path))
    try:
        p = (subprocess.run(["bash", "-c", script], capture_output=True, text=True) if h is None
             else remote.run(h, script, retry_down=True))
    except remote.RemoteError as e:
        return {"error": str(e)}
    if p.returncode != 0 or "branch=" not in p.stdout:
        return {"error": (p.stderr or p.stdout).strip()[-300:] or f"no checkout at {path}"}
    kv = dict(w.split("=", 1) for w in p.stdout.split() if "=" in w)
    return {"branch": kv.get("branch", ""), "dirty": int(kv.get("dirty", "0") or 0),
            "upstream": kv.get("upstream", ""), "ahead": kv.get("ahead", "-")}


def _git_pull(h, path):
    import subprocess
    import remote
    script = f"git -C {remote.q(path)} pull --ff-only -q"
    try:
        p = (subprocess.run(["bash", "-c", script], capture_output=True, text=True) if h is None
             else remote.run(h, script, timeout=300, retry_down=True))
    except remote.RemoteError as e:
        return str(e)
    return None if p.returncode == 0 else (p.stderr or p.stdout).strip()[-300:]


def _move_work(args, src, src_agent, dst_agent, slot, row):
    """D6c: `open <agent> <a session of the other agent>` — move the work. The source
    checkout must be clean and pushed (clanker never commits for you); the
    destination has the project (clone offered) and a clean checkout; after a y/n
    the source closes (its conversation stays on disk), the destination pulls
    (--ff-only), and the destination agent's session of the project opens. Only
    files move: two agents cannot share a conversation."""
    import subprocess
    import agy
    import fleet
    import remote
    import session_flow as sf
    from newsession import pane_info
    if src_agent == "agy":
        p, sh = row.get("project"), remote.hosts()[row["host"]]
        rd = next((r for r in _reads() if r["host"]["name"] == row["host"]), None)
        spath = agy.projects(sh, rd).get(p) if p else None
        where = f"agy on {sh['name']}"
    else:
        frow = next((r for r in fleet.rows() if r["name"] == src), {})
        p, sh = frow.get("project"), None
        pp = (pane_info(src) or {}).get("path") or ""
        top = subprocess.run(["git", "-C", pp or ".", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
        spath = top.stdout.strip() if top.returncode == 0 else None
        where = "Claude Code here"
    if not p or not spath:
        _err(f"'{src}' runs in no project checkout: nothing to move")
        return 1
    st = _git_state(sh, spath)
    fix = f"(in {spath}{' on ' + sh['name'] if sh else ''}: git add, commit, push)"
    if st.get("error"):
        _err(f"cannot read {p}'s checkout of '{src}': {st['error']}")
        return 1
    if st["dirty"] or not st["upstream"] or st["ahead"] not in ("0",):
        why = (f"{st['dirty']} uncommitted change(s)" if st["dirty"] else
               "its branch has no upstream" if not st["upstream"] else f"{st['ahead']} commit(s) not pushed")
        _err(f"'{src}' ({where}): {why} — only pushed work can move {fix}")
        return 1
    projs = sf.projects()
    if dst_agent == "cc":
        if p not in projs:
            if not _clone_here(p):
                return 1
            projs = sf.projects()
        dh, dpath, to = None, projs[p], "Claude Code here"
    else:
        rd = _agy_host_of(p, projs)
        if not rd:
            return 1
        dh, dpath, to = rd["host"], agy.projects(rd["host"], rd)[p], f"agy on {rd['host']['name']}"
    dst = _git_state(dh, dpath)
    if dst.get("error"):
        _err(f"cannot read {p}'s checkout for {to}: {dst['error']}")
        return 1
    if dst["dirty"]:
        _err(f"{p}'s checkout for {to} has {dst['dirty']} uncommitted change(s) ({dpath}): commit or stash them first")
        return 1
    if dst["branch"] != st["branch"]:
        _err(f"the work is on branch '{st['branch']}', {p} for {to} is on '{dst['branch']}': "
             f"git -C {dpath} switch {st['branch']}, then run this again")
        return 1
    if dst_agent == "cc" and not slot and not args.shell and not any(_is_claude(n) for n in (f"{p}-cc", p)):
        # Claude Code will start: its account is settled BEFORE the source closes
        slot, rc = _need_account(None, f"{p} with Claude Code", f"clanker open cc {src} <slot>")
        if rc:
            return rc
    if not getattr(args, "yes", False):
        if not _interactive():
            _err(f"'{src}' is a {src_agent} session: moving its work to {to} needs a terminal or -y "
                 f"(clanker open {dst_agent} {src} -y)")
            return 2
        if not _yes(f"move the work of '{src}' ({where}, {p}) to {to}? '{src}' closes (its conversation "
                    f"stays on disk), {p} is pulled there (git pull --ff-only), then {p}'s {dst_agent} "
                    "session opens", False):
            return 1
    close = agy.close if src_agent == "agy" else sf.close
    rc, msg = close(src, yes=True, force=getattr(args, "force", False), progress=_progress)
    (_say if rc == 0 else _err)(msg)
    if rc:
        return rc
    err = _git_pull(dh, dpath)
    if err:
        _err(f"git pull --ff-only in {dpath} failed: {err}")
        return 1
    _say(f"moved: {p} is now worked on with {to}")
    return _open_project(args, p, dst_agent, slot, sf.projects())


def cmd_new(args):
    """`clanker new [cc|agy] [<slot>] [project] [name...]` — another session in a
    project: the one named, else the project of the current directory (a git
    worktree of it stays a worktree). A word that names no project: on a terminal,
    one question — a session with that name in this project, or a new project (D4);
    a script never creates one. Opened right away; kept until `clanker close`."""
    import session_flow as sf
    from newsession import spawn, _session_exists, _slug
    slot, rest = _words(args)
    agent, rest = _take_agent(rest)
    agent = _slot_agent(agent, slot)
    if agent == "agy" and _cc_slot(slot):
        return _no_agy_account(slot, rest)
    if args.shell:
        if agent == "agy":
            _err("--shell: plain shells on a remote host are not clanker sessions")
            return 2
        # a plain shell needs no project and no account (and is no agent session: no suffix)
        name = " ".join(rest) if rest else None
        if name and _session_exists(_slug(name)):
            _say(f"session '{_slug(name)}' exists — opening it")
            return _finish(args, {"session": _slug(name), "action": "exists", "shell": True})
        sess, msg = spawn(name=name, shell=True)
        (_say if sess else _err)(msg)
        if not sess:
            return 1
        sf.keep(sess, os.getcwd(), say=_say)
        return _finish(args, {"session": sess, "action": "started", "shell": True, "path": os.getcwd()})
    projs = sf.projects()
    first = rest[0] if rest else None
    p = _case(first, projs)
    if p and agent != "agy":
        here, root = sf.project_of(os.getcwd(), projs)     # named from inside it: a worktree stays one
        place = sf.place_here(os.getcwd(), root, projs) if here == p else projs[p]
        return _new_in(args, "cc", p, place, rest[1:], slot)
    hp = _host_projects() if first and (agent == "agy" or (agent is None and not p)) and _reads() else {}
    ph = _case(first, hp)
    if ph and agent != "cc":
        return _new_in(args, "agy", ph, None, rest[1:], slot)
    if ph:                                   # cc, a project only on the agy host
        if not _clone_here(ph):
            return 1
        projs = sf.projects()
        return _new_in(args, "cc", ph, projs[ph], rest[1:], slot)
    if p:                                    # agy, a project only here
        return _new_in(args, "agy", p, None, rest[1:], slot) if _agy_host_of(p, projs) else 1
    agent = agent or "cc"
    if agent == "agy" and not _reads():
        _err("no Antigravity host configured (registry: hosts: <name>: agent: agy)")
        return 2
    if agent == "agy" and not [r for r in _reads() if not r["error"]]:
        _say_down()                          # no host answered: nothing to name or create
        return 1
    here, root = sf.project_of(os.getcwd(), projs)
    if agent == "agy":
        hp = hp or _host_projects()
        here = _case(here, hp) if here else None
    place = sf.place_here(os.getcwd(), root, projs) if (here and agent == "cc") else None
    if not rest:
        if here:
            return _new_in(args, agent, here, place, [], slot)
        return _new_no_project(args, agent, slot, projs, hp)
    return _new_unknown_word(args, agent, rest, here, place, slot, projs, hp)


def _new_no_project(args, agent, slot, projs, hp):
    """`new [agent]` outside every project: a picker on a terminal, else exit 2."""
    names = sorted(projs if agent == "cc" else hp)
    if _interactive() and names:
        _say("here is not inside a project" + ("" if agent == "cc" else " on the agy host") + ".")
        got = _pick(names, "start the session in which project?")
        if not got:
            return 1
        return _new_in(args, agent, got, projs.get(got) if agent == "cc" else None, [], slot)
    _err(f"here is not inside a project — name one: clanker new {agent} <project> [name]"
         + (" <slot>" if agent == "cc" else "")
         + "\n(clanker project ls lists them; clanker new on a terminal offers to create one)")
    return 2


def _new_unknown_word(args, agent, rest, here, place, slot, projs, hp):
    """D4: `new [agent] <word> …` where the word names no project. On a terminal: a
    close match first, then one question — a session with that name in the project
    you are in, or a new project on the agent's machine. A script: exit 2."""
    import fleet
    import session_flow as sf
    from newsession import _slug
    word = rest[0]
    side = projs if agent == "cc" else hp
    machine = "here" if agent == "cc" else (next(iter(hp.values()))["host"]["name"] if hp else "the agy host")
    nm, _how, sugg = fleet.resolve([word], sorted(side))
    sugg = [nm] if nm else sugg
    label = " ".join(rest)
    try:
        sess_here = sf.session_name(here or "x", rest, agent)
        sess_new = sf.session_name(word, [], agent, taken=set())
    except ValueError as e:
        _err(str(e))
        return 2
    if not _interactive():
        lines = [f"no project '{word}'" + (f" — did you mean: {', '.join(sugg)}?" if sugg else "")]
        if here:
            lines.append(f"  a session '{sess_here}' in {here}:  clanker new {agent} {here} {label}")
        lines.append(f"  a new project '{word}' ({machine}): run clanker new {agent} {word} on a terminal"
                     + (f", or clanker project create {word}" if agent == "cc" else ""))
        if agent == "agy":
            lines.append(f"  projects on {machine}: " + (", ".join(sorted(hp)) or "none"))
        _err("\n".join(lines) + "\n(a script never creates a project)")
        return 2
    if sugg:
        got = (sugg[0] if _yes(f"no project '{word}' — did you mean {sugg[0]}?", True) else None) \
            if len(sugg) == 1 else _pick(sugg, f"no project '{word}' — which one? (Enter: none of these)")
        if got:
            return _new_in(args, agent, got, projs.get(got) if agent == "cc" else None, rest[1:], slot)
    create = (f"a new project '{_slug(word)}' {'here' if agent == 'cc' else 'on ' + machine}, "
              f"with a session '{sess_new}'")
    if here:
        got = _pick(["here", "create"], f"no project '{word}' — start what?",
                    [f"a session '{sess_here}' in {here} (the project you are in)", create])
    else:
        got = "create" if _yes(f"no project '{word}' — create {create}?", False) else None
    if got == "here":
        return _new_in(args, agent, here, place, rest, slot)
    if got != "create":
        return 1
    word = _slug(word)
    if agent == "cc":
        from adopt import adopt
        adopt(word, new=True)          # its doctor fails until the repo has a remote: fine here
        projs = sf.projects()
        if word not in projs:
            _err(f"the project '{word}' was not created (see above)")
            return 1
        return _new_in(args, "cc", word, projs[word], rest[1:], slot)
    h = next(iter(hp.values()))["host"] if hp else None
    if not h:
        _say_down()
        return 1
    if not _create_there(h, word):
        return 1
    return _start_agy(args, h, word, rest[1:], slot)


def _new_in(args, agent, p, place, label, slot):
    """Another session of project p for `agent` (cc at `place`); a name that exists
    is opened (also its name before 2026-12-08)."""
    import session_flow as sf
    from newsession import _session_exists, _pane_command, _slug
    if agent == "agy":
        if _cc_slot(slot):
            return _no_agy_account(slot, [p] + list(label))
        projs = sf.projects()
        rd = _agy_host_of(p, projs)
        if not rd:
            return 1
        if label:
            want = _slug(" ".join(label))
            rrows = {r["name"]: r for r in _agy_rows()}
            for n in (sf.with_agent(want, "agy")[0], want):
                if n and n in rrows:
                    _say(f"session '{n}' exists — opening it")
                    return _open_agy(args, n, None, row=rrows[n])
        return _start_agy(args, rd["host"], p, label, slot)
    try:
        name = sf.session_name(p, label, "cc")
    except ValueError as e:
        _err(str(e))
        return 2
    legacy = _slug(" ".join(label)) if label else None
    for n in (name, legacy):
        if n and _session_exists(n) and (n == name or _pane_command(n) == "claude"):
            _say(f"session '{n}' exists — opening it"
                 + (f" (to move it to {slot}: clanker open {n} {slot})" if slot and _pane_command(n) == "claude" else ""))
            return _finish(args, {"session": n, "action": "exists", "project": p, "agent": "cc"})
    return _start_cc(args, p, place, label, slot, usage="clanker new <slot> [project] [name]")


# Output (clig.dev): results — a session name, JSON, a table — go to stdout; messages
# for the person go to stderr, and -q silences them. Errors always reach stderr.
QUIET = False


def _say(msg):
    if msg and not QUIET:
        print(msg, file=sys.stderr)


def _err(msg):
    if msg:
        print(msg, file=sys.stderr)


def _progress(text):
    """A step of a slow action (switch, close), on a terminal only."""
    if _interactive() and not QUIET:
        print(f"  {text}", file=sys.stderr, flush=True)


def _result(args, data):
    """The command's result on stdout: JSON with --json; else the session's name when
    no terminal reads it (a script: `s=$(clanker new a3 -d)`, as `docker run -d`
    prints the container id); nothing for a person at a terminal."""
    import json
    if getattr(args, "json", False):
        print(json.dumps(data))
    elif not _interactive() and data.get("session"):
        print(data["session"])


def _resolve_name(words, names, what="session", hint=""):
    """The one name `words` means. On a terminal: forgiving case, spacing, prefixes
    and typos, and a question when only a close match exists. In a script: exact
    names only (case aside) — a prefix unique today fits two names tomorrow.
    None (message printed) if nothing fits."""
    import fleet
    name, how, sugg = fleet.resolve(words, names)
    scripted = False
    if name:
        if how in ("exact", "case") or _interactive():
            if how != "exact":
                _say(f"→ {name}")
            return name
        sugg, scripted = [name], True
    q = " ".join(words)
    if sugg and _interactive():
        if len(sugg) == 1:
            return sugg[0] if _yes(f"no {what} '{q}' — did you mean {sugg[0]}?", True) else None
        return _pick(sugg, f"no {what} '{q}' — which one?")
    _err(f"no {what} '{q}'" + (" (a script names it exactly)" if scripted else "")
         + (f" — did you mean: {', '.join(sugg)}" if sugg else "") + (f"\n{hint}" if hint else ""))
    return None


def _pick(names, prompt, labels=None):
    """A numbered choice on a terminal: number or name; Enter cancels."""
    for i, n in enumerate(names, 1):
        print(f"  {i:>2}  {labels[i - 1] if labels else n}", file=sys.stderr)
    try:
        got = input(f"{prompt} [1-{len(names)}, Enter = cancel]: ").strip()
    except (EOFError, KeyboardInterrupt):
        print(file=sys.stderr)
        return None
    if got.isdigit() and 1 <= int(got) <= len(names):
        return names[int(got) - 1]
    if not got:
        return None
    return _resolve_name(got.split(), names)


def _yes(question, default):
    """A y/n answer on a terminal; Enter takes the default."""
    try:
        ans = input(f"{question} [{'Y/n' if default else 'y/N'}] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print(file=sys.stderr)
        return False
    return default if not ans else ans in ("y", "yes")


def _history_path():
    from session_switch import data_dir
    return os.path.join(data_dir(), ".open_history.json")


def _history():
    import json
    try:
        with open(_history_path()) as f:
            h = json.load(f)
        return h if isinstance(h, dict) else {}
    except (OSError, ValueError):
        return {}


def _remember_open(name):
    """For `clanker open -` (as `cd -`): the session a person comes from — the tmux
    client's current one, else the one opened before — and the one they go to."""
    import json
    import subprocess
    cur = None
    if os.environ.get("TMUX"):
        p = subprocess.run(["tmux", "display-message", "-p", "#S"], capture_output=True, text=True)
        cur = p.stdout.strip() if p.returncode == 0 and not p.stdout.startswith("web-") else None
    h = _history()
    prev = cur if cur and cur != name else (h.get("cur") if h.get("cur") != name else h.get("prev"))
    try:
        from session_switch import data_dir
        os.makedirs(data_dir(), exist_ok=True)
        tmp = _history_path() + f".{os.getpid()}"
        with open(tmp, "w") as f:
            json.dump({"prev": prev, "cur": name}, f)
        os.replace(tmp, _history_path())
    except OSError:
        pass


def _attach(name):
    """Attach a person at a terminal (recorded for `open -`); a script is told the
    command to run."""
    from newsession import attach
    if _interactive():
        _remember_open(name)
    ok, msg = attach(name)
    (_say if ok else _err)(msg)
    return 0 if ok else 1


def _attach_agy(name):
    """_attach for a session on an agy host."""
    import agy
    if _interactive():
        _remember_open(name)
    ok, msg = agy.attach(name)
    (_say if ok else _err)(msg)
    return 0 if ok else 1


def _finish(args, data):
    """The end of new/open: the result, then attach unless -d or no terminal."""
    _result(args, data)
    return 0 if args.detach or getattr(args, "json", False) else _attach(data["session"])


def _open_agy(args, name, slot, row=None):
    """`clanker open <agy session>` / `clanker agy …`: straight into its tmux on the
    remote host. An agy account word moves it there first, after a y/n (a script: -y)."""
    import agy
    if _cc_slot(slot):
        if _agy_accounts():
            return _no_agy_account(slot, [name])
        _err(f"'{name}' is an Antigravity session: agy has no accounts (it runs on its host's own login) "
             f"— clanker open {name}")
        return 2
    row = row or agy.inspect(name)
    if row and row["state"] == "away" and (not slot or row["slots"] == [slot]):
        _err(f"{row['detail']}. '{name}' can continue from its transcript on another account: "
             f"clanker open {name} <account>")
        return 1
    if slot and row and row["slots"] != [slot]:
        rc = _move_agy(args, name, slot, row)
        if rc:
            return rc
        if rc == 0:
            _result(args, {"session": name, "action": "switched", "agent": "agy", "account": slot})
            if args.detach or getattr(args, "json", False):
                return 0
            return _attach_agy(name)
    if getattr(args, "print_path", False):
        _err(f"'{name}' is a session on a remote host, not a project")
        return 1
    action = "attached"
    if row and not row["agy"] and not args.shell:
        # agy has exited and the session is its kept shell: start agy again in it, as open
        # starts Claude in a kept shell (--resume <id> / bare --resume as for new)
        ok, msg = agy.relaunch(name, resume=args.resume)
        (_say if ok else _err)(msg)
        if not ok:
            return 1
        action = "started"
    elif row and row["agy"] and args.resume:
        _err(f"agy already runs in '{name}': to resume another conversation, close it first "
             f"(clanker close {name}), then clanker new agy <project> --resume <id>")
        return 1
    if row:
        agy.keep_rows([row])
    _result(args, {"session": name, "action": action, "agent": "agy"})
    if args.detach or getattr(args, "json", False):
        return 0
    return _attach_agy(name)


def _move_agy(args, name, slot, row):
    """A slot on an agy session moves it to that account, after a y/n. As _move_account:
    0 moved, None not moved (attach anyway), else the exit code."""
    import agy_accounts
    now = ",".join(row["slots"]) or "another account"
    if not getattr(args, "yes", False):
        if not _interactive():
            _err(f"'{name}' runs on {now}: moving it to {slot} needs -y in a script (clanker open {name} {slot} -y)")
            return 2
        if not _yes(f"'{name}' runs on {now} — move it to {slot}? (agy starts there and reads the work so far)", False):
            _say(f"not moved: '{name}' stays on {now}")
            return None
    ok, msg = agy_accounts.switch(name, slot, progress=_progress)
    (_say if ok else _err)(msg)
    return 0 if ok else 1


def _duration(text):
    """Seconds of '30d', '12h', '90m', '45s' (a bare number is days); None if unreadable."""
    import re
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([dhms]?)\s*", text or "")
    if not m:
        return None
    return float(m.group(1)) * {"d": 86400, "h": 3600, "m": 60, "s": 1, "": 86400}[m.group(2)]


def cmd_close(args):
    """`clanker close <session> [-y] [--force]` — end a session: Claude exits
    cleanly (the conversation stays on disk), the session and its boot entry go.
    `close --idle 30d [--shells] [-n]`: every session idle that long, asked once."""
    import fleet
    import session_flow as sf
    words = list(args.words or [])
    if args.idle:
        if words:
            _err("close --idle takes no session name")
            return 2
        return _close_idle(args)
    if not words:
        _err("usage: clanker close <session> [-y] [--force]   or   clanker close --idle 30d")
        return 2
    local = fleet.session_names()
    q = " ".join(words)
    if q not in local and q in sf.renames():
        _say(f"'{q}' is now '{sf.renames()[q]}'")
        words = [sf.renames()[q]]
    remote = _remote_names(words, local)
    names = set(local) | set(remote)
    base = [n for n in names if sf.agent_of(n) and sf.strip_agent(n).lower() == q.lower()]
    if q not in names and len(base) == 1:
        name = base[0]                                    # the name without its agent suffix
    else:
        name = _resolve_name(words, sorted(names), hint="clanker ls -a lists every session")
    if not name:
        return 1

    def ask(summary):
        print(summary, file=sys.stderr)
        return _yes(f"close '{name}'?", False)

    if name in remote and name not in local:
        import agy
        if args.dry_run:
            row = agy.inspect(name)
            print(agy.describe(row) if row else f"no session named '{name}'")
            return 0 if row else 1
        rc, msg = agy.close(name, yes=args.yes, force=args.force, confirm=ask if _interactive() else None,
                            progress=_progress)
        (_say if rc == 0 else _err)(msg)
        if rc == 0:
            _result(args, {"session": name, "action": "closed", "agent": "agy"})
        return rc
    if args.dry_run:
        info = sf.inspect(name)
        print(sf.describe(name, info) if info else f"no session named '{name}'")
        return 0 if info else 1
    rc, msg = sf.close(name, yes=args.yes, force=args.force, confirm=ask if _interactive() else None,
                       progress=_progress)
    (_say if rc == 0 else _err)(msg)
    if rc == 0:
        _result(args, {"session": name, "action": "closed"})
    return rc


def _close_idle(args):
    """Every session idle at least --idle (an agent: no status change; shell: no
    output), not attached, not working, running nothing else; one question. The agy
    sessions on their hosts are in it like those here."""
    import json
    import subprocess
    import agy
    import time as _time
    import fleet
    import session_flow as sf
    from newsession import SHELLS
    secs = _duration(args.idle)
    if not secs:
        _err(f"--idle: '{args.idle}' is not a duration (30d, 12h, 90m)")
        return 2
    now = _time.time()
    act = {}
    out = subprocess.run(["tmux", "list-sessions", "-F", "#{session_name}\t#{session_activity}"],
                         capture_output=True, text=True).stdout
    for ln in out.splitlines():
        n, _, a = ln.partition("\t")
        act[n] = float(a) if a.strip().isdigit() else now
    others = {}
    for p in fleet.panes():
        if p["command"] not in SHELLS and p["command"] != "claude":
            others.setdefault(p["session"], p["command"])
    take, skip = [], []
    for r in _agy_rows():
        act[r["name"]] = r.get("activity") or now
        for c in r["commands"]:
            if c not in SHELLS and c not in agy.AGY_COMMANDS:
                others.setdefault(r["name"], c)
    _say_down()
    for r in fleet.rows() + [r for r in _agy_rows() if r["state"] != "away"]:
        agent = r["claude"] or r.get("agy")
        idle = r["since_s"] if agent and r["since_s"] is not None else now - act.get(r["name"], now)
        if idle < secs or (args.shells and agent):
            continue
        why = ("a terminal is attached" if r["attached"] else
               f"{'agy' if r.get('agy') else 'Claude'} is {r['state']}" if r["state"] in ("working", "starting", "unknown") else
               f"runs {others[r['name']]}" if r["name"] in others else None)
        (skip if why else take).append((r, idle, why))
    if not take:
        _say(f"no session idle for {args.idle}" + (f" ({len(skip)} skipped)" if skip else ""))
        return 0
    lines = [f"{'SESSION':32} {'IDLE':>5}  {'WHAT':20} PROJECT"]
    for r, idle, _w in take:
        what = (f"Claude {','.join(r['slots'])} {r['state']}" if r["claude"] else
                f"agy {r['state']}" if r.get("agy") else f"shell on {r['host']}" if r.get("host") else "shell")
        lines.append(f"{r['name'][:32]:32} {fleet.ago(idle):>5}  {what[:20]:20} {r.get('project') or '— ' + r['dir']}")
    for r, _idle, why in skip:
        lines.append(f"  skipped {r['name']}: {why}")
    print("\n".join(lines))
    if args.dry_run:
        return 0
    if not args.yes:
        if not _interactive():
            _err(f"not a terminal: confirm with  clanker close --idle {args.idle} -y")
            return 2
        if not _yes(f"close these {len(take)} session(s)? The agent exits cleanly in each", False):
            return 1
    closed, refused = [], []
    for r, _idle, _w in take:
        rc, msg = (agy if r.get("host") else sf).close(r["name"], yes=True, progress=_progress)
        (closed if rc == 0 else refused).append((r["name"], msg.splitlines()[-1]))
    _say(f"closed {len(closed)} session(s)" + (f"; kept {len(refused)}:" if refused else ""))
    for n, why in refused:
        _err(f"  {n}: {why}")
    if getattr(args, "json", False):
        print(json.dumps({"closed": [n for n, _ in closed], "kept": [n for n, _ in refused]}))
    return 0 if not refused else 1


def cmd_ls(args):
    """`clanker ls [<slot>] [-a] [--json] [-w]` — every account's 5h/7d usage, then
    the Claude sessions, most urgent first. Login state comes from a check cached 5
    minutes (accounts.slots_display), so `ls` answers in a fraction of a second."""
    import time as _time
    import accounts
    import fleet
    slot, rest = _words(args)
    agent, rest = _take_agent(rest)
    # a state word filters the sessions: done, waiting, working, decision …, or
    # "need" for every one that needs you (decision, waiting, error, limit)
    states = {w.lower() for w in rest if w.lower() in fleet.RANK or w.lower() == "need"}
    other = [w for w in rest if w.lower() not in fleet.RANK and w.lower() != "need"]
    if other:
        _err(f"clanker ls: '{other[0]}' is not a slot (a3), an agent (cc, agy) or a state "
             f"({', '.join(sorted(fleet.RANK))}, need)")
        return 2
    if "need" in states:
        states |= set(fleet.NEEDS_YOU)
    paint = fleet.painter(sys.stdout) if not args.json else None

    def once():
        errs = []

        def slots():
            sl, err = accounts.slots_display()
            errs.append(err)
            return sl
        now = _time.time()
        rs, us, down = fleet.collect(slots, now)
        err = errs[0]
        if slot:
            rs = [r for r in rs if slot in r["slots"]]
            us = [u for u in us if u["id"] == slot]
        if agent:
            rs = [r for r in rs if r.get("agent") == agent]
            us = [u for u in us if (u.get("agent") or "cc") == agent]
        if states:
            rs = [r for r in rs if r["state"] in states]
        if args.json:
            return fleet.as_json(rs, us, down)
        parts = [p for p in (fleet.render_usage(us, now, paint), fleet.render_rows(rs, now, args.all, paint),
                             fleet.render_down(down, paint)) if p]
        if err:
            parts.insert(0, f"(accounts unavailable: {err})")
        return "\n\n".join(parts)

    if not args.watch:
        print(once())
        return 0
    try:
        while True:
            try:
                out = once()
            except TimeoutError as e:
                out = str(e)
            sys.stdout.write("\033[H\033[2J" + _time.strftime("%H:%M:%S") + "  clanker ls (Ctrl-C to stop)\n\n"
                             + out + "\n")
            sys.stdout.flush()
            _time.sleep(args.watch)
    except KeyboardInterrupt:
        print()
        return 0


def cmd_project(args):
    """`clanker project [ls|create|adopt|remove|path] [name]` — the projects; the
    top-level create/adopt/remove/registry still work (hidden)."""
    import argparse as _ap
    act = {"list": "ls"}.get(args.action, args.action)
    if act == "ls":
        return _project_ls(args)
    if not args.target:
        _err(f"usage: clanker project {act} <{'path|url' if act == 'adopt' else 'name'}>")
        return 2
    if act == "create":
        return cmd_create(_ap.Namespace(name=args.target, archetype=args.archetype))
    if act == "adopt":
        return cmd_adopt(_ap.Namespace(target=args.target, archetype=args.archetype, new=False))
    if act == "remove":
        return cmd_remove(_ap.Namespace(name=args.target, yes=args.yes, force=args.force,
                                        force_schedules=args.force_schedules))
    import session_flow as sf
    path = sf.projects().get(args.target)
    if not path:
        _err(f"no project '{args.target}'")
        return 1
    print(path)
    return 0


def _project_ls(args):
    import json
    import fleet
    import session_flow as sf
    projs = sf.projects()
    count = {}
    for r in fleet.rows():
        if r["claude"] and r.get("project"):
            count[r["project"]] = count.get(r["project"], 0) + r["claude"]
    on_agy, where = {}, _host_projects()
    for r in _agy_rows():
        if r.get("agy") and r.get("project"):
            on_agy[r["project"]] = on_agy.get(r["project"], 0) + r["agy"]
    _say_down()
    # a project that is only on the agy host is listed while agy works in it
    projs = {**{n: f"on {where[n]['host']['name']}" for n in on_agy if n in where}, **projs}
    if getattr(args, "json", False):
        print(json.dumps([{"name": n, "path": p, "claude_sessions": count.get(n, 0), "agy_sessions": on_agy.get(n, 0)}
                          for n, p in sorted(projs.items(), key=lambda x: x[0].lower())], indent=1))
        return 0
    home = os.path.expanduser("~")
    lines = [f"{'PROJECT':32} {'CLAUDE':>6} {'AGY':>4}  PATH"]
    for n, p in sorted(projs.items(), key=lambda x: (-count.get(x[0], 0) - on_agy.get(x[0], 0), x[0].lower())):
        short = "~" + p[len(home):] if p.startswith(home + "/") else p
        lines.append(f"{n[:32]:32} {count.get(n, 0) or '':>6} {on_agy.get(n, 0) or '':>4}  {short}")
    print("\n".join(lines))
    return 0


def cmd_resurrect(args):
    """`clanker resurrect` — post-OOM/reboot fleet recovery: merge the registry
    into the boot map, then recreate every mapped session that isn't running,
    as a plain shell (via the boot script itself, so behavior can't drift from
    systemd's path). Claude starts on demand: `clanker open <project|session>`.
    Then the same for the agy sessions on their hosts (lib/agy.py boot_map)."""
    import agy
    from tmux_manager import resurrect
    rc = resurrect(dry_run=args.dry_run, sync_registry=args.sync_registry)
    return (agy.resurrect(dry_run=args.dry_run, reads=_reads()) if _reads() else 0) or rc


def cmd_briefing(args):
    from briefing import generate_briefing
    from registry import Registry
    reg = Registry()
    if args.project not in reg.projects:
        # Global alerts used to make ANY name produce a truthy "briefing";
        # an unknown project is an error, not a briefing with no git section.
        print(f"No briefing data for {args.project} (not in registry)", file=sys.stderr)
        return 1
    briefing = generate_briefing(args.project, reg.get_path(args.project))
    if briefing:
        print(briefing)
    else:
        print(f"No briefing data for {args.project}", file=sys.stderr)
        return 1

# ─── Tier 3 Commands ─────────────────────────────────────────────────────────

def cmd_audit_configs(args):
    """Scan a project for external-fact configs + verify watchdog coverage.

    See lib/audit_configs.py for the heuristic and rationale.
    """
    from audit_configs import audit_configs as _audit
    sys.exit(_audit(args.path))

def cmd_audit(args):
    from audit import print_audit
    print_audit(last_n=args.last)

def cmd_gc(args):
    from cleanup import run_gc
    results = run_gc(dry_run=args.dry_run)
    for key, val in results.items():
        print(f"  {key}: {val}")
    if args.dry_run:
        print("(dry run — no changes made)")
    else:
        from audit import log_change
        log_change("gc-run", "garbage-collection", results)

def cmd_resources(args):
    from advanced import resource_monitor
    results = resource_monitor()
    print("=== VM Resources ===")
    print(f"  Load: {results.get('load_1m', '?')} / {results.get('load_5m', '?')} / {results.get('load_15m', '?')}")
    print(f"  RAM: {results.get('ram_available_gb', '?')}GB free / {results.get('ram_total_gb', '?')}GB ({results.get('ram_used_pct', '?')}% used)")
    print(f"  Swap: {results.get('swap_used_gb', '?')}GB / {results.get('swap_total_gb', '?')}GB")
    print(f"  Disk: {results.get('disk_avail_gb', '?')}GB free ({results.get('disk_used_pct', '?')}% used)")

def cmd_temporal(args):
    from advanced import temporal_analysis
    temporal_analysis(last_days=args.last)

def cmd_model_versions(args):
    from advanced import model_version_analysis
    model_version_analysis(last_days=args.last)

def cmd_harness_snapshot(args):
    from advanced import harness_version_snapshot
    import json as _json
    snapshot = harness_version_snapshot()
    print("=== Harness Snapshot ===")
    for k, v in snapshot.items():
        print(f"  {k}: {v}")

def cmd_skills(args):
    from advanced import skill_effectiveness
    skill_effectiveness(last_days=args.last)

def cmd_skills_audit(args):
    """Skill listing cost (description bytes) against use, per repo; verdict never/stale/active."""
    import json as _json
    import harness_lint
    from skills_audit import audit, render, default_claude_json
    projects = harness_lint.load_projects(harness_lint.default_registry_path())
    if args.repos:
        unknown = [r for r in args.repos if r not in projects and r != 'user']
        if unknown:
            print(f"skills audit: unknown repo(s): {', '.join(unknown)} (clanker registry list)", file=sys.stderr)
            return 1
        projects = {n: p for n, p in projects.items() if n in args.repos}
    rows = audit(harness_lint.default_claude_dir(), projects, harness_lint.default_data_dir(),
                 default_claude_json(), stale_days=args.stale_days)
    if args.repos and 'user' not in args.repos:
        rows = [r for r in rows if r['repo'] != '(user)']
    if args.verdict:
        rows = [r for r in rows if r['verdict'] == args.verdict]
    print(_json.dumps(rows, indent=1) if args.json else render(rows, args.stale_days))
    return 0

def cmd_skills_hide(args):
    """Write skillOverrides into <repo>/.claude/settings.local.json."""
    import harness_lint
    from skills_audit import hide
    projects = harness_lint.load_projects(harness_lint.default_registry_path())
    path = projects.get(args.repo) or (os.path.abspath(os.path.expanduser(args.repo))
                                       if os.path.isdir(os.path.expanduser(args.repo)) else None)
    if not path:
        print(f"skills hide: unknown repo {args.repo!r} (a registry name or a directory)", file=sys.stderr)
        return 1
    return hide(path, args.skills, mode=args.mode, dry_run=args.dry_run)

def cmd_settings_check(args):
    """Per-repo drift from the archetype settings template; exit 1 on drift."""
    import json as _json
    from settings_templates import check, render
    if not args.repos and not args.all:
        print("settings check: name repo(s) or pass --all", file=sys.stderr)
        return 2
    rows = check(None if args.all else args.repos)
    print(_json.dumps(rows, indent=1) if args.json else render(rows))
    return 1 if any(r['status'] != 'ok' for r in rows) else 0

def cmd_settings_apply(args):
    """Write one template key into the named repos' .claude/settings.json."""
    import harness_lint
    from registry import Registry
    from settings_templates import apply_key, load_config
    reg_path = harness_lint.default_registry_path()
    projects = harness_lint.load_projects(reg_path)
    reg, cfg = Registry(reg_path), load_config(reg_path)
    rc = 0
    for name in args.repos:
        if name not in projects:
            print(f"{name}: not a registered repo on disk", file=sys.stderr)
            rc = 1
            continue
        rc |= apply_key(name, projects[name], reg.get_archetype(name), args.key, cfg,
                        commit=args.commit, dry_run=args.dry_run, create=args.create)
    return rc

def cmd_export(args):
    from advanced import export_harness
    export_harness(args.output)

def cmd_import(args):
    from advanced import import_harness
    import_harness(args.archive)

def cmd_cross_project(args):
    from crossproject import analyze_cross_project, suggest_transfers
    if args.suggest:
        suggest_transfers(last_days=args.last)
    else:
        analyze_cross_project(last_days=args.last)

def cmd_contracts(args):
    from contracts import scan_contracts, check_contract_changes
    from registry import Registry
    reg = Registry()
    path = reg.get_path(args.project)
    if not path or not os.path.isdir(path):
        print(f"contracts: unknown project or missing path: {args.project}", file=sys.stderr)
        return 1
    if args.check:
        check_contract_changes(args.project, base_ref=args.base)
    else:
        contracts = scan_contracts(path)
        total = sum(len(v) for v in contracts.values())
        print(f"=== Contracts in {args.project} ===\n")
        for ctype, items in contracts.items():
            if items:
                print(f"{ctype}: {len(items)}")
                for item in items[:10]:
                    if ctype == "http":
                        print(f"  {item['method']} {item['path']} ({item['file']})")
                    elif ctype == "websocket":
                        print(f"  event '{item['event']}' ({item['file']})")
                    elif ctype == "pubsub":
                        print(f"  channel '{item['channel']}' ({item['file']})")
                if len(items) > 10:
                    print(f"  ...and {len(items) - 10} more")
        print(f"\nTotal: {total} contracts")

def cmd_context(args):
    from context import analyze_file_frequency, analyze_session_patterns
    analyze_file_frequency(project=args.project, last_days=args.last)
    analyze_session_patterns(project=args.project, last_days=args.last)

def cmd_plugins(args):
    from plugins import list_plugins, run_all_analyzers, run_all_health_checks
    if args.action == 'list':
        list_plugins()
    elif args.action == 'run-analyzers':
        run_all_analyzers()
    elif args.action == 'run-health':
        results = run_all_health_checks()
        for r in results:
            status = "OK" if r["exit_code"] == 0 else "FAIL"
            print(f"  [{status}] {r['name']}")

def cmd_suggest_skills(args):
    from ecosystem import suggest_skills
    suggest_skills(project=args.project, archetype=args.archetype)

def cmd_new_watchdog(args):
    """Scaffold a new drift-watchdog plugin from the standard template.

    Class-of-bug pattern from eigenstateresearch Session 7: every config
    encoding an external fact needs a paired watchdog. This generator
    eliminates the 200-line boilerplate.
    """
    from plugins import scaffold_watchdog
    try:
        path = scaffold_watchdog(
            name=args.name, kind=args.kind, out_dir=args.dir,
        )
    except (ValueError, FileExistsError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
    print(f"Created watchdog scaffold at: {path}")
    print()
    print("Next steps:")
    print("  1. Edit load_local()  — point at your local config/map")
    print("  2. Edit fetch_remote() — wire up the external API call")
    print("  3. Edit compare()     — equality logic that returns drift list")
    print("  4. Symlink into /data/clanker/plugins/health-checks/ if needed")
    print(f"  5. Smoke test: {path}")

def cmd_dashboard(args):
    from dashboard import generate_dashboard
    generate_dashboard(output_path=args.output, watch=args.watch)

def cmd_serve(args):
    from serve import run_server
    run_server(host=args.host, port=args.port, ntfy_topic=args.ntfy_topic)

def cmd_serve_user(args):
    import serve_user
    if args.action == 'add':
        serve_user.add(args.username, force=args.force)
    elif args.action == 'passwd':
        serve_user.passwd(args.username)
    elif args.action == 'remove':
        serve_user.remove(args.username)
    elif args.action == 'recovery':
        serve_user.recovery(args.username)
    elif args.action == 'list':
        serve_user.list_all()

def cmd_decompose(args):
    from decompose import check_prompt
    prompt = args.prompt or " ".join(args.text) if args.text else None
    if not prompt:
        import sys
        if not sys.stdin.isatty():
            prompt = sys.stdin.read().strip()
    if not prompt:
        print("Usage: clanker decompose 'your task description'")
        print("   or: echo 'task' | clanker decompose")
        return
    check_prompt(prompt, project=args.project)

def cmd_regression(args):
    from regression import check_regressions, detect_anomalies
    if args.action == 'check':
        check_regressions(days_after=args.days)
    elif args.action == 'anomalies':
        detect_anomalies(lookback_days=args.lookback, compare_days=args.compare)

def cmd_ingest(args):
    from ingest import ingest_from_args, ingest_from_stdin, ingest_batch
    import sys

    if args.batch:
        data = sys.stdin.read()
        success, errors = ingest_batch(data)
        print(f"Ingested: {success} events, {errors} errors")
        return

    if not args.event:
        # Read from stdin (piped JSON)
        ok, sid, errs = ingest_from_stdin()
        if ok:
            print(sid)
        else:
            for e in errs:
                print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        return

    ok, sid, errs = ingest_from_args(
        event=args.event,
        agent=args.agent or "unknown",
        project=args.project or os.path.basename(os.getcwd()),
        cwd=args.cwd or os.getcwd(),
        session_id=args.session_id,
        duration=args.duration,
        outcome=args.outcome,
        summary=args.summary,
        files_changed=args.files_changed,
        exit_code=args.exit_code,
        git_diff_stats=args.git_diff_stats,
        agent_version=args.agent_version,
    )
    if ok:
        print(sid)
    else:
        for e in errs:
            print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

def cmd_wrap(args):
    """Scripted `claude -p` pinned + isolated, or any command with session tracking."""
    from wrap import main_from_args
    return main_from_args(args)

# ─── Main ────────────────────────────────────────────────────────────────────

# The help page: what people run, grouped. Every verb is in one group or in
# HIDDEN (still callable; `clanker help all`) — tests/test_cli_ux.py checks it.
HELP_GROUPS = [
    ("Sessions  (cc = Claude Code here, on an account a1, a3 …; agy = Antigravity on its host, no account)", [
        ("open [cc|agy] <project|session> [name] [a3]", "go there: its session, started if none runs; a slot moves Claude (asked)"),
        ("new [cc|agy] [project] [name] [a3]", "another session in a project (default: the one you are in; cc)"),
        ("close <session>", "end it: the agent exits cleanly, the session and its boot entry go"),
        ("ls [cc|agy] [a3]", "every account's 5h/7d usage and every session (also: bare `clanker`)"),
        ("cc|agy [open|new] …", "the same, agent first: clanker agy music-bot = clanker open agy music-bot"),
    ]),
    ("Projects", [("project [ls|create|adopt|remove|path]", "the projects and their Claude sessions; start, take in, drop"),
                  ("briefing <project>", "a project's briefing")]),
    ("Fleet health", [("doctor · alert · sync · gc · resources · schedules · audit · version · resurrect", "")]),
    ("Dashboard", [("serve · serve-user", "the web dashboard and its logins")]),
    ("Analysis", [("sessions · analyze · autonomy · skills · context · propose · review", "")]),
    ("Automation", [("orch · wrap · ingest · memory · publish · settings · plugins", "")]),
]
HIDDEN = {"init", "dashboard", "compile", "lint-wiki", "temporal", "model-versions", "decompose",
          "regression", "suggest-skills", "cross-project", "contracts", "export", "import", "snapshot",
          "new-watchdog", "audit-configs", "ecc", "completion", "_complete",
          "scratch", "attach", "list", "work", "tmux", "projects", "create", "adopt", "remove", "registry",
          "agy-tunnel"}


def help_verbs():
    """The verbs the help page lists, in order."""
    out = []
    for _g, items in HELP_GROUPS:
        for cmd, _d in items:
            out += [x.strip().split()[0] for x in cmd.split("·")] if "·" in cmd else cmd.split()[0].split("|")
    return out


def grouped_help():
    lines = ["clanker — Claude Code sessions on your accounts, projects, fleet health, dashboard", ""]
    for g, items in HELP_GROUPS:
        lines.append(g)
        for cmd, desc in items:
            lines.append(f"  {cmd:30} {desc}".rstrip() if len(cmd) <= 30 else f"  {cmd}" + (f"\n  {'':30} {desc}" if desc else ""))
        lines.append("")
    lines += ["Examples",
              "  clanker open clanker a3        clanker's Claude Code session (clanker-cc); Claude starts on a3 if none runs",
              "  clanker open agy music-bot     music-bot's agy session on its host (music-bot-agy)",
              "  clanker open pentest           a session by its name (pentest-agy); the suffix may be left out",
              "  clanker new a3                 another session in the project you are in",
              "  clanker open cc pentest-agy    move pentest's work from agy to Claude Code (asked first)",
              "  clanker open -                 back to the session you came from",
              "  clanker close --idle 30d -n    the sessions idle 30 days (nothing changes)",
              "",
              "clanker help <command>   one command in detail      clanker help all   every command",
              "Flags: -q quiet · --json results · -y no questions · -n dry run · -V version",
              'Tab completion: add  eval "$(clanker completion)"  to ~/.bashrc (zsh: completion zsh; fish: completion fish)']
    return "\n".join(lines)


_BASH_COMPLETION = '''_clanker_complete() {
  local cur="${COMP_WORDS[COMP_CWORD]}" IFS=$'\\n'
  COMPREPLY=($(compgen -W "$(clanker _complete "${COMP_WORDS[@]:1:$((COMP_CWORD-1))}" 2>/dev/null)" -- "$cur"))
}
complete -o default -F _clanker_complete clanker'''


def cmd_completion(args):
    """bash and zsh (through bashcompinit) share one function; fish asks the same
    `clanker _complete` for the words after the command."""
    if args.shell == "fish":
        print("# clanker tab completion (fish): clanker completion fish | source\n"
              "complete -c clanker -f -a '(clanker _complete (commandline -opc)[2..-1] 2>/dev/null)'")
    elif args.shell == "zsh":
        print('# clanker tab completion (zsh): eval "$(clanker completion zsh)"\n'
              "autoload -U +X bashcompinit && bashcompinit\n" + _BASH_COMPLETION)
    else:
        print('# clanker tab completion (bash): eval "$(clanker completion)"\n' + _BASH_COMPLETION)
    return 0


def _slot_ids():
    """Usable slot IDs, fast: the statusline's cached slot map, else claude-acct."""
    import json
    try:
        with open(os.path.expanduser("~/.cache/clanker/accounts.json")) as f:
            rows = json.load(f)
        return [r["slot"] for r in rows if r.get("status") == "live"]
    except Exception:
        pass
    try:
        import accounts
        return [s["id"] for s in accounts.slots() if s["usable"] and not s.get("single")]
    except Exception:
        return []


def cmd_complete(args):
    """Candidates for the word after `clanker <words...>` (one per line)."""
    import accounts
    w = [x for x in (args.words or []) if x != "--"]
    if not w:
        print("\n".join(sorted(set(help_verbs()) | {"help"})))
        return 0
    verb, rest = w[0], w[1:]
    has_slot = any(accounts.SLOT_RX.match(x) for x in rest)
    slots = [] if has_slot else _slot_ids()
    out = []
    if verb in ("open", "attach", "work", "cc"):
        import fleet
        out = sorted(set(fleet.session_names()) | set(_project_names())) + slots
    elif verb == "agy":
        # the host's projects and agy sessions: one bounded ssh read (a down host is
        # remembered for 30 s, so tab never waits on it twice)
        import agy
        try:
            reads = agy.read_all() if not rest else []
            out = sorted({n for r in reads if not r["error"] for n in agy.projects(r["host"], r)}
                         | set(agy.session_names(reads))) if not rest else []
        except Exception:
            out = []
    elif verb in ("new", "scratch"):
        out = slots + ([] if [x for x in rest if not accounts.SLOT_RX.match(x)] else _project_names())
    elif verb == "close":
        import fleet
        out = fleet.session_names() if not rest else []
    elif verb in ("project", "projects"):
        out = ["ls", "create", "adopt", "remove", "path"] if not rest else \
            (_project_names() if rest[0] in ("remove", "path") and len(rest) == 1 else [])
    elif verb in ("ls", "list"):
        out = slots + ["agy", "cc", "need", "done", "waiting", "working", "decision", "-a", "--json", "-w"]
    elif verb == "tmux":
        out = ["list", "add", "remove", "accept-trust"] if not rest else (slots if rest[0] == "add" and len(rest) >= 2 else [])
    elif verb == "help":
        out = sorted(set(help_verbs())) + ["all"]
    print("\n".join(out))
    return 0


def _project_names():
    try:
        from registry import Registry
        return sorted(Registry().projects.keys())
    except Exception:
        return []


def _unknown_verb(word, verbs):
    """A friendly answer to `clanker <typo>`: `openclanker` → `clanker open clanker`."""
    import difflib
    tips = []
    for v in ("open", "new", "close", "ls", "agy", "cc"):
        if word.startswith(v) and len(word) > len(v):
            tips.append(f"clanker {v} {word[len(v):]}")
    tips += [f"clanker {m}" for m in difflib.get_close_matches(word, sorted(verbs), n=3, cutoff=0.6)]
    msg = f"clanker: unknown command '{word}'"
    if tips:
        msg += " — did you mean: " + ", ".join(dict.fromkeys(tips))
    print(msg + "\n(clanker help lists the commands)", file=sys.stderr)
    return 2


class _NoParser:
    """Stands for the parser of a verb that this run does not need: takes every call."""
    def __getattr__(self, _name):
        return lambda *a, **k: self


class _OneVerb:
    """The subparsers of build_parser(verb): only that verb's parser is really made."""
    def __init__(self, sub, verb):
        self.sub, self.verb, self.choices = sub, verb, sub.choices

    def add_parser(self, name, **kw):
        return self.sub.add_parser(name, **kw) if self.verb in (name, *kw.get("aliases", ())) else _NoParser()


def build_parser(verb=None):
    """(parser, subparsers) of every verb; with `verb`, of that one alone (the others
    cost more than the whole rest of a short command)."""
    import argparse
    parser = argparse.ArgumentParser(prog='clanker', description='Claude Code fleet: sessions on accounts, projects, health, dashboard')
    sub = parser.add_subparsers(dest='command', metavar='<command>', prog='clanker')
    if verb:
        sub = _OneVerb(sub, verb)

    # === Tier 1 ===
    p = sub.add_parser('registry', help='Project registry')
    p.add_argument('action', choices=['list', 'archetype', 'hooks', 'path'])
    p.add_argument('name', nargs='?', default='')
    p.set_defaults(func=cmd_registry)

    p = sub.add_parser('sessions', help='Query session data')
    p.add_argument('--last', type=int, default=7, help='Days to look back')
    p.add_argument('--project', help='Filter by project')
    p.add_argument('--json', action='store_true')
    p.set_defaults(func=cmd_sessions)

    p = sub.add_parser('analyze', help='Run analysis')
    p.add_argument('mode', choices=['daily', 'weekly', 'errors', 'slow'], default='daily', nargs='?')
    p.add_argument('--by', choices=['project', 'tool', 'archetype'], default='project')
    p.add_argument('--last', type=int, default=7)
    p.add_argument('--json', action='store_true')
    p.add_argument('--rewrites', action='store_true', help='Top sessions by cache-rewrite tokens over --last days (default 7)')
    p.set_defaults(func=cmd_analyze)

    p = sub.add_parser('propose', help='Generate proposals (auto-expires pending >30d first); --add files one by hand; --resolve closes one')
    p.add_argument('--from-retro', action='store_true')
    p.add_argument('--expire-before', default=None, metavar='YYYY-MM-DD',
                   help='ONLY expire pending proposals older than this date (no generation)')
    p.add_argument('--reason', default=None, help='reason recorded on expired proposals')
    p.add_argument('--add', action='store_true',
                   help='file a manual proposal (requires --project, --desc, --impact)')
    p.add_argument('--project', default=None, help='project the proposal belongs to')
    p.add_argument('--desc', default=None, help='what should change and why')
    p.add_argument('--impact', default=None, help='expected impact when implemented')
    p.add_argument('--type', default='manual', help='proposal type slug (default: manual)')
    p.add_argument('--resolve', default=None, metavar='ID_OR_SUBSTR',
                   help='mark a proposal implemented/rejected (exact id, or substring matching one open proposal)')
    p.add_argument('--status', default='implemented',
                   choices=['implemented', 'accepted', 'rejected'],
                   help='status --resolve records (default: implemented)')
    p.add_argument('--note', default='', help='note appended on --resolve')
    p.set_defaults(func=cmd_propose)

    p = sub.add_parser('autonomy', help='Autonomy scoreboard — hands-off %% of sessions, intervention rate, where Claude needs you')
    p.add_argument('--last', type=int, default=30)
    p.add_argument('--json', action='store_true')
    p.set_defaults(func=cmd_autonomy)

    p = sub.add_parser('ecc', help='Optional ECC-derived analyses (off by default; running one opts in)')
    p.add_argument('action', choices=['scan', 'parked', 'overlap', 'trend', 'risk', 'budget', 'guard'])
    p.add_argument('cmdline', nargs='*', help="Command to classify (guard); quote it, e.g. ecc guard 'git push --force'")
    p.add_argument('--last', type=int, default=30, help='Days of sessions to consider')
    p.add_argument('--pending', type=int, default=1800, help='Parked threshold (seconds with no tool result)')
    p.add_argument('--scan', dest='scan', type=int, default=20, help='Recent transcripts to risk-scan')
    p.add_argument('--limit', type=float, help='Budget limit in USD (for the budget action)')
    p.set_defaults(func=cmd_ecc)

    p = sub.add_parser('orch', help='Orchestration — spawn & steer agent sessions (OFF by default; WebUI-controllable)')
    p.add_argument('action', nargs='?', default='status',
                   choices=['status', 'on', 'off', 'set', 'spawn', 'list', 'stop', 'supervise', 'enqueue', 'dispatch'])
    p.add_argument('cmdline', nargs='*', help='action args: task / "key value" / session id')
    p.add_argument('--project', help='Project for spawn/enqueue')
    p.add_argument('--headless', action='store_true', help='Spawn a headless (claude --print) session')
    p.add_argument('--json', action='store_true')
    p.set_defaults(func=cmd_orch)

    p = sub.add_parser('review', help='Review pending proposals')
    p.set_defaults(func=cmd_review)

    p = sub.add_parser('alert', help='Alert management')
    p.add_argument('action', choices=['list', 'check', 'dismiss', 'create'])
    p.add_argument('--id', help='Alert ID')
    p.add_argument('--message', help='Alert message')
    p.add_argument('--cron', action='store_true')
    p.add_argument('--json', action='store_true')
    p.set_defaults(func=cmd_alert)

    p = sub.add_parser('version', help='Version and status')
    p.set_defaults(func=cmd_version)

    p = sub.add_parser('doctor', help='Self-diagnostics; with a project name, run the project CONTRACT check; --fleet = every registered project, one row each; --harness = harness lint table')
    p.add_argument('project', nargs='?', default=None,
                   help='project name: check registered/CLAUDE.md/state-file/ci/remote/no-plaintext-secrets')
    p.add_argument('--fleet', action='store_true',
                   help='contract check across the WHOLE registry (secret grep off; add --secrets)')
    p.add_argument('--secrets', action='store_true',
                   help='with --fleet: include the per-repo secret grep (slow on big repos)')
    p.add_argument('--harness', action='store_true',
                   help='harness lint: project refs in global files, skill descriptions > 300 chars, CLAUDE.md > 6 KB, '
                        'STATUS.md NOW, hook timeouts > 60 s, missing hook scripts, rules scope, alerts dir, '
                        'global env keys, hook errors (24 h); exit 1 on any finding')
    p.add_argument('--compat', action='store_true',
                   help='5-surface live CLI & notification contract check (cc registry, agy state, transcripts, '
                        'ntfy transport, hook sync, binary version/flag canary); exit 1 on any break')
    p.add_argument('--json', action='store_true', help='with --harness or --compat: JSON instead of the table')
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser('agy-tunnel')             # no help: a unit runs it, not a person
    p.add_argument('device')
    p.set_defaults(func=cmd_agy_tunnel)

    p = sub.add_parser('sync', help='Repo ↔ installed-hook parity: --check (default) / --apply (install) / --pin (wire settings.json to dist copies)')
    p.add_argument('--check', action='store_true', help='parity table (default)')
    p.add_argument('--apply', action='store_true', help='install repo hooks into ~/.claude (git-snapshotted, selftested)')
    p.add_argument('--pin', action='store_true', help='rewrite settings.json repo paths -> clanker-dist (implies --apply)')
    p.add_argument('--force', action='store_true',
                   help='with --apply/--pin: overwrite installed files that were edited or removed outside clanker sync')
    p.add_argument('--host', metavar='NAME',
                   help='a remote agy host (registry hosts:): its statusline script and statusLine setting; '
                        '--apply installs them over ssh')
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser('publish', help='Sanitized sync to the public sister repo (strip + publint/gitleaks gates + commit)')
    p.add_argument('--check', action='store_true', help='dry-run: what would copy/delete')
    p.add_argument('--push', action='store_true', help='push the public repo after committing')
    p.set_defaults(func=cmd_publish)

    p = sub.add_parser('memory', help='Memory-file ops (lint-clean by construction): new / doctor')
    msub = p.add_subparsers(dest='memaction', required=True)
    mp = msub.add_parser('new', help='Scaffold a memory file + index pointer (frontmatter law enforced)')
    mp.add_argument('slug', help='kebab-case filename (no .md)')
    mp.add_argument('--type', required=True, choices=['user', 'feedback', 'project', 'reference'])
    mp.add_argument('--desc', required=True, help='one-line description (recall routes on this)')
    mp.add_argument('--project', default=None, help='target a project namespace instead of the global router')
    mp.add_argument('--body', default='', help='memory body text')
    mp.set_defaults(func=cmd_memory_new)
    mp = msub.add_parser('router-gen', help='Regenerate ROUTER-AUTO.md (registry snapshot) in the global memory dir')
    mp.set_defaults(func=cmd_memory_router_gen)
    mp = msub.add_parser('doctor', help='Lint-sweep a memory dir + regen INDEX_ALL.md')
    mp.add_argument('--project', default=None)
    mp.set_defaults(func=cmd_memory_doctor)

    p = sub.add_parser('create', help='Start a project from NOTHING: mkdir ~/projects/<name> + git init + scaffold contract + register + doctor. Then: clanker open <name> <slot>')
    p.add_argument('name', help='project name (becomes ~/projects/<name>) or explicit path')
    p.add_argument('--archetype', default=None, help='research | production | frontend | infra | tool (default: auto-detect)')
    p.set_defaults(func=cmd_create)

    p = sub.add_parser('adopt', help='Ingest an EXISTING repo: clone (URL) or use in place, register, scaffold missing contract pieces (CLAUDE.md/STATUS.md/ci), then doctor')
    p.add_argument('target', help='git URL, local path, or bare name (= ~/projects/<name>)')
    p.add_argument('--archetype', default=None, help='override archetype detection')
    p.add_argument('--new', action='store_true', help='(= clanker create) create the directory + git init before scaffolding')
    p.set_defaults(func=cmd_adopt)

    # === Tier 2 ===
    p = sub.add_parser('compile', help='Compile knowledge base from session data')
    p.add_argument('--dry-run', action='store_true')
    p.set_defaults(func=cmd_compile)

    p = sub.add_parser('lint-wiki', help='Check knowledge base consistency')
    p.set_defaults(func=cmd_lint_wiki)

    p = sub.add_parser('init', help='Onboard a new project')
    p.add_argument('name', help='Project name')
    p.add_argument('--archetype', help='Override archetype')
    p.add_argument('--detect', action='store_true', help='Only detect archetype, don\'t scaffold')
    p.add_argument('--no-tmux', action='store_true', help='Skip tmux session creation')
    p.set_defaults(func=cmd_init)

    p = sub.add_parser('remove', help='Remove project from clanker (keeps repo; asks first; its session closes)')
    p.add_argument('name', help='Project name')
    p.add_argument('-y', '--yes', action='store_true', help='do not ask (needed without a terminal)')
    p.add_argument('-f', '--force', action='store_true', help='close its session even when Claude is working')
    p.add_argument('--force-schedules', action='store_true',
                   help='Proceed even though the project still owns active cron/timers '
                        '(only after dispositioning each one)')
    p.set_defaults(func=cmd_remove)

    p = sub.add_parser('schedules',
                       help='Inventory/plan decommission of cron + systemd work')
    p.add_argument('action', choices=['scan', 'audit', 'plan-disable'],
                   help="scan: list items; audit: find orphaned work whose project "
                        "is gone; plan-disable: emit disable commands for a project")
    p.add_argument('--project', help='Limit to one registered project')
    p.add_argument('--path', help='Limit to a repo PATH (use for orphans — a '
                                  'retired repo is no longer in the registry)')
    p.add_argument('--reason', default='dead-project',
                   help='Suffix reason used in .disabled-<reason>-<date>')
    p.set_defaults(func=cmd_schedules)

    p = sub.add_parser('tmux', help='Tmux session management')
    p.add_argument('action', choices=['list', 'add', 'remove', 'accept-trust'])
    p.add_argument('name', nargs='?', help='Session/project name')
    p.add_argument('--path', help='Project path (for add)')
    p.add_argument('extra', nargs='*', help='add: an account slot (a3) to start Claude on; without one the session is a plain shell')
    p.add_argument('--timeout', type=float, default=120.0,
                   help='accept-trust: seconds to keep watching the pane(s) (default 120)')
    p.set_defaults(func=cmd_tmux)

    raw = argparse.RawDescriptionHelpFormatter
    out_flags = lambda q: (q.add_argument('-q', '--quiet', action='store_true', help='no messages, only errors and the result'),
                           q.add_argument('--json', action='store_true', help='the result as JSON on stdout'))

    p = sub.add_parser('new', aliases=['scratch'], formatter_class=raw,
                       help='Another session in a project: clanker new [cc|agy] [project] [name] [a3]; opens it',
                       epilog='''examples:
  clanker new a3                     another Claude Code session in the project you are in (clanker-2-cc)
  clanker new a3 clanker review      a session "review-cc" in the clanker project
  clanker new agy model4301 review   Antigravity on its host, a session "review-agy" in model4301 there
  clanker new agy pentest            no project "pentest": on a terminal, one question — a new project
                                     pentest on the agy host, or a session pentest-agy where you are
  s=$(clanker new a3 clanker -d)     in a script: start it, get its name
  clanker new --shell                a plain shell here (no project, no account, no agent suffix)

Every session's name ends in its agent (-cc, -agy). Every agent session runs in a
project; a script never creates a project (exit 2 and the commands to run).''')
    p.add_argument('words', nargs='*', metavar='[cc|agy] [project] [name] [slot]',
                   help='the agent (cc = Claude Code here, the default; agy = Antigravity on its host), a project '
                        '(default: the one you are in), a session name (default: the project\'s) and the account '
                        '(cc: a1, a3, …, asked for on a terminal; agy has none)')
    p.add_argument('--shell', action='store_true', help='a plain shell here instead of Claude (no project, no account)')
    p.add_argument('-d', '--detach', action='store_true', help='start it, do not open it')
    p.add_argument('--resume', nargs='?', const=True, default=None, metavar='SESSION_ID',
                   help='continue a past conversation: bare --resume opens the picker, an id resumes it '
                        '(agy: an id is its --conversation; bare is agy --continue, its newest one there)')
    out_flags(p)
    p.set_defaults(func=cmd_new)

    p = sub.add_parser('open', aliases=['attach', 'work'], formatter_class=raw,
                       help='Go to a session or project, cc or agy: attach, or start its agent; a slot moves Claude (asked)',
                       epilog='''examples:
  clanker open clanker               clanker's Claude Code session (clanker-cc), started if none runs
  clanker open clanker a3            the same, on account a3; a running Claude moves to a3 after a question
  clanker open agy model4301         model4301's agy session on its host (model4301-agy), started if none
  clanker open model4301 review      the session review-cc of model4301, started if missing
  clanker open pentest               a session by its name; the agent suffix may be left out
  clanker open cc pentest-agy        move the work from agy to Claude Code: pushed work only, asked first
  clanker open -                     back to the session you came from
  clanker open                       pick from a list (on a terminal)

No agent word: a session's own agent; a project here is cc, a project only on the
agy host is agy (a project only on one machine: a clone through its git remote is
offered). On a terminal, names are forgiven (case, spaces, prefixes, typos). A
script names the session or project exactly (case aside).''')
    p.add_argument('words', nargs='*', metavar='[cc|agy] [project|session|-] [name] [slot]',
                   help='the agent, a session or project (- = the previous session), a session name, an account')
    p.add_argument('--shell', action='store_true', help='only the shell: do not start Claude')
    p.add_argument('-f', '--force', action='store_true',
                   help='with a slot: switch even when the prompt box holds unsent text (it is cleared)')
    p.add_argument('-d', '--detach', '--no-attach', dest='detach', action='store_true',
                   help='start it, do not open it')
    p.add_argument('--resume', nargs='?', const=True, default=None, metavar='SESSION_ID',
                   help='when Claude starts: bare --resume opens the picker (this project\'s conversations), an id resumes it')
    p.add_argument('--no-boot', action='store_true', help=argparse.SUPPRESS)
    p.add_argument('--print-path', action='store_true', help='print the project\'s repo path and exit')
    p.add_argument('-y', '--yes', action='store_true',
                   help='no questions: move Claude to the slot named, move work between agents')
    out_flags(p)
    p.set_defaults(func=cmd_open)

    for ag, who in (("cc", "Claude Code here"), ("agy", "Antigravity on its host")):
        p = sub.add_parser(ag, formatter_class=raw,
                           help=f'The agent first: clanker {ag} [open|new] … = clanker open|new {ag} … ({who})',
                           epilog=f'''clanker {ag} …          = clanker open {ag} …
clanker {ag} open …     = clanker open {ag} …
clanker {ag} new …      = clanker new {ag} …

See clanker help open and clanker help new.''')
        p.add_argument('words', nargs='*', metavar='[open|new] …')
        p.set_defaults(func=cmd_open, print_path=False)

    p = sub.add_parser('close', formatter_class=raw,
                       help='End a session: Claude exits cleanly, the session and its boot entry go',
                       epilog='''examples:
  clanker close clanker-2            asks first; the conversation stays on disk
  clanker close clanker-2 -y         no question (a script needs -y)
  clanker close --idle 30d -n        list every session idle 30 days; change nothing
  clanker close --idle 30d --shells  close the plain shells idle 30 days (asked once)

Refused unless --force: a Claude that is working, unsent text in its prompt box,
other programs in the session.''')
    p.add_argument('words', nargs='*', metavar='session', help='the session (names forgiven on a terminal)')
    p.add_argument('-y', '--yes', action='store_true', help='do not ask (needed without a terminal)')
    p.add_argument('-f', '--force', action='store_true',
                   help='close even when Claude is working, text is unsent or other programs run')
    p.add_argument('--idle', metavar='DURATION', help='every session idle this long (30d, 12h, 90m), asked once')
    p.add_argument('--shells', action='store_true', help='with --idle: plain shells only')
    p.add_argument('-n', '--dry-run', action='store_true', help='show what would close; change nothing')
    out_flags(p)
    p.set_defaults(func=cmd_close)

    p = sub.add_parser('ls', aliases=['list'], formatter_class=raw,
                       help='Every account\'s 5h/7d usage and every Claude session, most urgent first',
                       epilog='''examples:
  clanker                            the same as clanker ls
  clanker ls a3                      one account and its sessions
  clanker ls agy                     only the agy sessions and agy's quota (cc: only Claude Code)
  clanker ls need                    only the sessions that need you (decision, waiting, error, limit)
  clanker ls done                    only the ones that finished their turn (also: waiting, working …)
  clanker ls -a                      also the plain shells
  clanker ls -w                      redraw every 2 s until Ctrl-C
  clanker ls --json | jq '.sessions[] | select(.state == "decision") | .name'

Colour on a terminal only; NO_COLOR=1 turns it off.''')
    p.add_argument('words', nargs='*', metavar='[slot|agy|cc|state]',
                   help='only this account (a3), one agent (agy, cc), or a state (done, waiting, working, decision, '
                        'error, limit; need = every one that needs you)')
    p.add_argument('-a', '--all', action='store_true', help='also list plain shell sessions')
    p.add_argument('--json', action='store_true', help='machine-readable')
    p.add_argument('-w', '--watch', nargs='?', type=float, const=2.0, default=None, metavar='SECONDS',
                   help='redraw every SECONDS (default 2) until Ctrl-C')
    p.set_defaults(func=cmd_ls)

    p = sub.add_parser('project', aliases=['projects'], formatter_class=raw,
                       help='Projects: ls (with their Claude sessions) · create · adopt · remove · path',
                       epilog='''examples:
  clanker project                    every project and how many Claude sessions run in it
  clanker project create notes       ~/projects/notes: git, CLAUDE.md, registry
  clanker project adopt ~/code/x     an existing repo becomes a project
  clanker project remove notes       asks first; the repo stays''')
    p.add_argument('action', nargs='?', default='ls', choices=['ls', 'list', 'create', 'adopt', 'remove', 'path'])
    p.add_argument('target', nargs='?', metavar='name|path|url')
    p.add_argument('--archetype', default=None, help='create/adopt: research | production | frontend | infra | tool')
    p.add_argument('-y', '--yes', action='store_true', help='remove: do not ask (needed without a terminal)')
    p.add_argument('-f', '--force', action='store_true', help='remove: close its session even when Claude is working')
    p.add_argument('--force-schedules', action='store_true', help='remove: past the scheduled-work gate (see clanker remove -h)')
    p.add_argument('--json', action='store_true', help='ls: machine-readable')
    p.set_defaults(func=cmd_project)

    p = sub.add_parser('completion', help='Print shell tab-completion: eval "$(clanker completion)" in ~/.bashrc (zsh: eval; fish: | source)')
    p.add_argument('shell', nargs='?', default='bash', choices=['bash', 'zsh', 'fish'])
    p.set_defaults(func=cmd_completion)

    p = sub.add_parser('_complete')
    p.add_argument('words', nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_complete)

    p = sub.add_parser('resurrect', help='Fleet recovery: recreate missing boot-mapped tmux sessions as plain shells (post-OOM/reboot; watchdog-callable; claude starts on demand via work)')
    p.add_argument('--dry-run', action='store_true', help='report what would change/create; write and create nothing')
    p.add_argument('--sync-registry', action='store_true',
                   help='also add registered projects missing from the boot map (default: recovery never grows the fleet)')
    p.set_defaults(func=cmd_resurrect)

    p = sub.add_parser('briefing', help='Generate project briefing')
    p.add_argument('project', help='Project name')
    p.set_defaults(func=cmd_briefing)

    # === Tier 3 ===
    p = sub.add_parser('audit', help='View audit trail')
    p.add_argument('--last', type=int, default=20)
    p.set_defaults(func=cmd_audit)

    # Scan a project for external-fact configs + verify drift-watchdog
    # coverage. Class-of-bug preventer from eigenstateresearch Session 7.
    p = sub.add_parser('audit-configs', help='Scan project for unchecked external-fact configs')
    p.add_argument('path', help='Project root path')
    p.set_defaults(func=cmd_audit_configs)

    p = sub.add_parser('gc', help='Garbage collection')
    p.add_argument('--dry-run', action='store_true')
    p.set_defaults(func=cmd_gc)

    p = sub.add_parser('resources', help='VM resource monitor')
    p.set_defaults(func=cmd_resources)

    p = sub.add_parser('temporal', help='Temporal analysis (time-of-day, day-of-week)')
    p.add_argument('--last', type=int, default=30)
    p.set_defaults(func=cmd_temporal)

    p = sub.add_parser('model-versions', help='Analyze by Claude Code version')
    p.add_argument('--last', type=int, default=30)
    p.set_defaults(func=cmd_model_versions)

    p = sub.add_parser('snapshot', help='Harness version snapshot')
    p.set_defaults(func=cmd_harness_snapshot)

    p = sub.add_parser('skills', help='Skill usage (default); `skills audit`: listing cost vs use per repo; `skills hide`: skillOverrides in a repo')
    p.add_argument('--last', type=int, default=30, help='usage report: days to look back')
    p.set_defaults(func=cmd_skills)
    ssub = p.add_subparsers(dest='skills_action')
    sp = ssub.add_parser('audit', help='per repo: skill, description bytes, uses (tracker + Claude Code), last use, verdict never/stale/active',
                         description='Join the skill inventory (~/.claude/skills and every repo .claude/skills) to '
                                     '$CLANKER_DATA/raw/skills and ~/.claude.json skillUsage. Verdict: never (no use), '
                                     'stale (last use > --stale-days), active.')
    sp.add_argument('repos', nargs='*', help='limit to these registry projects (and `user` for ~/.claude/skills)')
    sp.add_argument('--stale-days', type=int, default=90, help='days without use before a skill is stale (default 90)')
    sp.add_argument('--verdict', choices=['never', 'stale', 'active'], help='show only this verdict')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(func=cmd_skills_audit)
    sp = ssub.add_parser('hide', help='write skillOverrides {"<skill>": "off"} into <repo>/.claude/settings.local.json (merge; create)',
                         description='Hide skills from the listing in one repo. Modes (Claude Code 2.1.280): off = hidden from '
                                     'model and /name; user-invocable-only = hidden from the model, /name works; name-only = '
                                     'listed without description; on = default. Warns when settings.local.json is not gitignored.')
    sp.add_argument('repo', help='registry project name or repo directory')
    sp.add_argument('skills', nargs='+', help='skill name(s)')
    sp.add_argument('--mode', choices=['off', 'user-invocable-only', 'name-only', 'on'], default='off')
    sp.add_argument('--dry-run', action='store_true', help='print the merged file; write nothing')
    sp.set_defaults(func=cmd_skills_hide)

    p = sub.add_parser('settings', help='Archetype settings templates: `settings check <repo...>|--all` (drift), `settings apply <repo...> --key K` (write one key)')
    ssub = p.add_subparsers(dest='settings_action', required=True)
    sp = ssub.add_parser('check', help='per repo: template keys missing or different, extra keys, hook timeouts > 60 s; exit 1 on drift',
                         description='Compare each repo\'s tracked .claude/settings.json with templates/settings/<archetype>.json '
                                     '(registry `settings_templates: {overrides: {repo: template}}` picks another template).')
    sp.add_argument('repos', nargs='*', help='registry project names')
    sp.add_argument('--all', action='store_true', help='every registered repo')
    sp.add_argument('--json', action='store_true')
    sp.set_defaults(func=cmd_settings_check)
    sp = ssub.add_parser('apply', help='write the template value of one key into the named repos (minimal diff; --commit = one plain commit per repo)',
                         description='Never all repos at once: name them. A repo whose template lacks the key is refused. '
                                     '--commit refuses a dirty settings file and restores the file when the commit fails.')
    sp.add_argument('repos', nargs='+', help='registry project names')
    sp.add_argument('--key', required=True, help='template key, e.g. disableClaudeAiConnectors')
    sp.add_argument('--commit', action='store_true', help='commit .claude/settings.json alone, one commit per repo')
    sp.add_argument('--dry-run', action='store_true')
    sp.add_argument('--create', action='store_true', help='create .claude/settings.json when it is absent')
    sp.set_defaults(func=cmd_settings_apply)

    p = sub.add_parser('export', help='Export harness state')
    p.add_argument('--output', help='Output tarball path')
    p.set_defaults(func=cmd_export)

    p = sub.add_parser('import', help='Import harness state')
    p.add_argument('archive', help='Archive path')
    p.set_defaults(func=cmd_import)

    # === New Tier 3 ===
    p = sub.add_parser('cross-project', help='Cross-project pattern analysis')
    p.add_argument('--last', type=int, default=30)
    p.add_argument('--suggest', action='store_true', help='Suggest transfers')
    p.set_defaults(func=cmd_cross_project)

    p = sub.add_parser('contracts', help='Scan/check API contracts')
    p.add_argument('project', help='Project name')
    p.add_argument('--check', action='store_true', help='Check recent changes for contract violations')
    p.add_argument('--base', default='HEAD~1', help='Base ref for checking changes')
    p.set_defaults(func=cmd_contracts)

    p = sub.add_parser('context', help='Context window intelligence')
    p.add_argument('--project', help='Filter by project')
    p.add_argument('--last', type=int, default=30)
    p.set_defaults(func=cmd_context)

    p = sub.add_parser('plugins', help='List/run plugins')
    p.add_argument('action', choices=['list', 'run-analyzers', 'run-health'], nargs='?', default='list')
    p.set_defaults(func=cmd_plugins)

    p = sub.add_parser('dashboard', help='Generate HTML dashboard')
    p.add_argument('--output', help='Output file path')
    p.add_argument('--watch', action='store_true', help='Watch for data changes and auto-regenerate')
    p.set_defaults(func=cmd_dashboard)

    p = sub.add_parser('serve', help='Live dashboard server with terminal bridge')
    p.add_argument('--host', default='127.0.0.1', help='Bind address (default: 127.0.0.1 — loopback; the tunnel reaches it locally)')
    p.add_argument('--port', type=int, default=8899, help='Port (default: 8899)')
    p.add_argument('--ntfy-topic', help='ntfy.sh topic for input-needed notifications')
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser('serve-user', help='Manage dashboard logins (username + password + TOTP)')
    p.add_argument('action', choices=['add', 'list', 'remove', 'passwd', 'recovery'])
    p.add_argument('username', nargs='?', default='', help='Username (for add/remove/passwd/recovery)')
    p.add_argument('--force', action='store_true', help='Reset an existing user (add)')
    p.set_defaults(func=cmd_serve_user)

    p = sub.add_parser('suggest-skills', help='Search skills.sh for relevant skills')
    p.add_argument('--project', help='Project name')
    p.add_argument('--archetype', help='Override archetype')
    p.set_defaults(func=cmd_suggest_skills)

    # Drift watchdog scaffolder — addresses the eigenstateresearch
    # Session 7 class-of-bug where data-config silently drifted from
    # external truth without any plugin watching for it.
    p = sub.add_parser('new-watchdog', help='Scaffold a new drift-watchdog plugin')
    p.add_argument('name', help='Plugin slug, e.g. "station-drift"')
    p.add_argument('--kind', default='config-drift',
                   choices=['config-drift', 'api-contract', 'param-bounds'],
                   help='Watchdog flavor (default config-drift)')
    p.add_argument('--dir', default=None,
                   help='Output directory (defaults to plugin install dir)')
    p.set_defaults(func=cmd_new_watchdog)

    p = sub.add_parser('decompose', help='Analyze prompt complexity')
    p.add_argument('text', nargs='*', help='Task description')
    p.add_argument('--prompt', help='Task description (alternative)')
    p.add_argument('--project', help='Project context')
    p.set_defaults(func=cmd_decompose)

    p = sub.add_parser('regression', help='Regression detection')
    p.add_argument('action', choices=['check', 'anomalies'], default='check', nargs='?')
    p.add_argument('--days', type=int, default=14, help='Days after implementation to check')
    p.add_argument('--lookback', type=int, default=7, help='Recent window for anomaly detection')
    p.add_argument('--compare', type=int, default=30, help='Historical window for comparison')
    p.set_defaults(func=cmd_regression)

    # === Universal ===
    p = sub.add_parser('ingest', help='Ingest events from any source')
    p.add_argument('--event', choices=['session_start', 'session_end', 'heartbeat'])
    p.add_argument('--agent', help='Agent name (claude-code, cursor, generic, ci)')
    p.add_argument('--project', help='Project name')
    p.add_argument('--cwd', help='Working directory')
    p.add_argument('--session-id', help='Session ID (auto-generated if omitted)')
    p.add_argument('--duration', type=int, help='Duration in seconds')
    p.add_argument('--outcome', choices=['commit', 'push', 'deploy', 'abandoned', 'unknown'])
    p.add_argument('--summary', help='Session summary')
    p.add_argument('--files-changed', help='Comma-separated file list')
    p.add_argument('--exit-code', type=int, help='Exit code')
    p.add_argument('--git-diff-stats', help='JSON: {"insertions":N,"deletions":N,"files":N}')
    p.add_argument('--agent-version', help='Agent version string')
    p.add_argument('--batch', action='store_true', help='Read JSONL from stdin')
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser(
        'wrap',
        help='Run a scripted `claude -p` pinned and isolated (no user layer, MCP, skills or transcript; '
             'pinned model/effort, cost cap, timeout, one telemetry row); any other command runs with session tracking',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            'Run one scripted claude call the way a cron job or batch backend should:\n'
            '  claude -p --setting-sources project,local --strict-mcp-config --disable-slash-commands\n'
            '         --no-session-persistence --model M --effort E --max-budget-usd USD ...\n'
            'in $CLANKER_DATA/run/<caller>, with the parent session\'s CLAUDE_CODE_* env removed,\n'
            'CLANKER_WRAP=1 and CLANKER_WRAP_CALLER set, and one kind:nested row (Claude Code\'s own\n'
            'total_cost_usd) appended to raw/sessions. Stdout follows --output-format (text prints\n'
            '.result). Exit: claude\'s code; 124 timeout; 2 usage error; 127 claude missing.\n'
            'A command that is not claude runs under session tracking and returns its own exit code.'),
        epilog=(
            'examples:\n'
            '  clanker wrap --caller nightly --model claude-haiku-4-5-20251001 --effort low -- -p "Reply with exactly: OK"\n'
            '  clanker wrap --caller batch --model claude-sonnet-5 --effort medium --timeout 900 \\\n'
            '      -- claude -p --output-format json --tools "" < prompt.txt\n'
            '  clanker wrap make test          # generic: session tracking only\n'
            'note: put the prompt right after -p, or on stdin. claude list options (--allowedTools,\n'
            '--tools, --add-dir) take every word after them, a prompt included.'))
    p.add_argument('--caller', help='caller name: telemetry tag, CLANKER_WRAP_CALLER, and the run dir $CLANKER_DATA/run/<caller> (default: current dir name)')
    p.add_argument('--model', help='model to pin (required for claude, here or as claude --model)')
    p.add_argument('--effort', choices=['low', 'medium', 'high', 'xhigh', 'max'],
                   help='effort to pin (required for claude, here or as claude --effort)')
    p.add_argument('--max-cost', type=float, metavar='USD',
                   help='claude --max-budget-usd (default 5, or CLANKER_WRAP_MAX_COST; 0 = no cap); a run over it also warns')
    p.add_argument('--max-turns', type=int, metavar='N', help='claude --max-turns (agentic turn cap)')
    p.add_argument('--cwd', metavar='DIR', help='directory claude runs in (default: $CLANKER_DATA/run/<caller>)')
    p.add_argument('--timeout', type=float, metavar='S', help='kill claude\'s process group after S seconds; exit 124')
    p.add_argument('--allow-user-layer', action='store_true',
                   help='keep the user layer (global CLAUDE.md, user skills and hooks): omit --setting-sources')
    p.add_argument('--dry-run', action='store_true', help='print the resolved argv, cwd and env changes; run nothing')
    p.add_argument('--quiet', action='store_true', help='no summary line on stderr')
    p.add_argument('--project', help='project for the telemetry row (default: the project that owns the current dir)')
    p.add_argument('command', nargs=argparse.REMAINDER,
                   help='after --: `claude [args]`, bare claude args (-p ...), or any other command')
    p.set_defaults(func=cmd_wrap)

    return parser, sub


# The calls that people and scripts make all day, as argparse would answer them, without its
# import (10 ms). Verb: (defaults, flags without a value, the most words; None: any number).
# tests/test_cli_speed.py holds each line to build_parser()'s own answer.
_LS = ({"words": [], "all": False, "json": False, "watch": None},
       {"-a": "all", "--all": "all", "--json": "json"}, None)
_PLAIN = {
    "ls": _LS, "list": _LS,
    "_complete": ({"words": []}, {}, None),
    "alert": ({"action": None, "id": None, "message": None, "cron": False, "json": False},
              {"--cron": "cron", "--json": "json"}, ("list", "check")),
}


def _plain_args(argv):
    """The Namespace of a call in _PLAIN's form, else None (argparse decides)."""
    from types import SimpleNamespace
    if argv[0] not in _PLAIN:
        return None
    defaults, flags, only = _PLAIN[argv[0]]
    words = [w for w in argv[1:] if w not in flags]
    if any(w.startswith("-") for w in words) or (only and (len(words) != 1 or words[0] not in only)):
        return None
    got = dict(defaults, **{flags[w]: True for w in argv[1:] if w in flags})
    got.update({"action": words[0]} if only else {"words": words})
    return SimpleNamespace(command=argv[0], func={"ls": cmd_ls, "list": cmd_ls, "alert": cmd_alert,
                                                  "_complete": cmd_complete}[argv[0]], **got)


def main():
    global QUIET
    argv = sys.argv[1:]
    while argv and argv[0] in ('-q', '--quiet'):
        QUIET, argv = True, argv[1:]
    if argv and argv[0] in ('-V', '--version'):
        v = _version()
        print(f"clanker {v}" if v else "clanker (version unknown)")
        sys.exit(0)
    if not argv:
        argv = ['ls']                     # bare `clanker`: the fleet at a glance
    elif argv[0] in ('-h', '--help', 'help'):
        if len(argv) > 1 and argv[1] == 'all':
            build_parser()[0].print_help()
            sys.exit(0)
        if len(argv) > 1:
            argv = [argv[1], '-h']
        else:
            print(grouped_help())
            sys.exit(0)
    else:
        argv = _agent_first(argv)        # clanker cc|agy [open|new] … = clanker open|new cc|agy …
    args = _plain_args(argv)
    if not args:
        parser, sub = build_parser(None if argv[0].startswith('-') else argv[0])
        if not argv[0].startswith('-') and argv[0] not in sub.choices:
            sys.exit(_unknown_verb(argv[0], [v for v in build_parser()[1].choices if v not in HIDDEN]))
        args = parser.parse_args(argv)
    QUIET = QUIET or bool(getattr(args, 'quiet', False))
    if not args.command:
        print(grouped_help())
        sys.exit(1)

    try:
        sys.exit(args.func(args) or 0)
    except TimeoutError as e:            # fleet.panes: tmux is silent
        _err(f"clanker: {e}")
        sys.exit(1)
