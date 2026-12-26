"""Alert system — health checks and alert management."""

import json
import os
import subprocess
from datetime import datetime, timezone

_DEFAULT_DATA_DIR = os.environ.get("CLANKER_DATA", "/data/clanker")
DATA_DIR = _DEFAULT_DATA_DIR
_DEFAULT_ALERTS_DIR = os.path.join(_DEFAULT_DATA_DIR, "alerts")
ALERTS_DIR = _DEFAULT_ALERTS_DIR
_DEFAULT_REGISTRY_PATH = os.environ.get("CLANKER_REGISTRY", os.path.expanduser("~/projects/.clanker.yaml"))
REGISTRY_PATH = _DEFAULT_REGISTRY_PATH

_NTFY_PRIORITIES = {
    "min": 1,
    "low": 2,
    "default": 3,
    "high": 4,
    "urgent": 5,
    "max": 5,
}


def _data_dir():
    if DATA_DIR != _DEFAULT_DATA_DIR:
        return DATA_DIR
    return os.environ.get("CLANKER_DATA") or "/data/clanker"


def _alerts_dir():
    if ALERTS_DIR != _DEFAULT_ALERTS_DIR:
        return ALERTS_DIR
    return os.path.join(_data_dir(), "alerts")


def count_alerts():
    """Count active alerts."""
    adir = _alerts_dir()
    if not os.path.isdir(adir):
        return 0
    return len([f for f in os.listdir(adir) if f.endswith(".json")])


# An alert's age comes from its OWN fields, in this order; the file mtime is
# the last resort because every rewrite moves it (see _escalate_ignored).
BIRTH_FIELDS = ("first_seen", "created", "ts")


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _parse_when(v):
    """An alert time field (ISO-8601 with Z or an offset, or epoch seconds/ms)
    as a naive-UTC datetime; None when absent or unparseable."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        try:
            secs = float(v) / (1000.0 if v > 1e11 else 1.0)   # epoch ms vs s
            return datetime.fromtimestamp(secs, tz=timezone.utc).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(v, str) and v.strip():
        try:
            d = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if d.tzinfo is not None:
            d = d.astimezone(timezone.utc).replace(tzinfo=None)
        return d
    return None


# When an alert was last RAISED, for gc's expiry (2026-09-24): _create_alert
# stamps `timestamp` on every raise and keeps first_seen, so a standing alert
# that its producer re-raises every 15 minutes stays fresh here while
# first_seen keeps counting ignored days. `created` is a birth time, not a raise.
RAISE_FIELDS = ("timestamp", "ts", "first_seen")


def _time_from(alert, fields, path=None):
    """The first of `fields` that parses (one that does not parse counts as
    absent); the file's mtime only when none does. None when nothing does."""
    if isinstance(alert, dict):
        for key in fields:
            when = _parse_when(alert.get(key))
            if when is not None:
                return when
    if path:
        try:
            return datetime.fromtimestamp(os.path.getmtime(path),
                                          tz=timezone.utc).replace(tzinfo=None)
        except OSError:
            return None
    return None


def alert_birth(alert, path=None):
    """When an alert was born: its first_seen, else created, else ts (a field
    that does not parse counts as absent); the file's mtime only when none of
    them gives a time. None when nothing does. _escalate_ignored's clock."""
    return _time_from(alert, BIRTH_FIELDS, path)


def alert_last_raised(alert, path=None):
    """When an alert was last raised: its timestamp, else ts, else first_seen;
    the file's mtime only when none of them gives a time. gc's expiry clock."""
    return _time_from(alert, RAISE_FIELDS, path)


def _write_alert(path, alert):
    """Replace an alert file atomically (a reader never sees half a file);
    the temp name does not end in .json, so listings skip it."""
    import shutil
    tmp = f"{path}.tmp-{os.getpid()}"
    try:
        with open(tmp, "w") as f:
            json.dump(alert, f, indent=2)
        try:
            shutil.copymode(path, tmp)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _create_alert(alert_id, severity, source, message, details=None, project=None):
    """Create an alert file.

    Re-raised alerts keep their original first_seen: the 15-min cron rewrites
    the file on every pass, so without this a chronically-ignored alert is
    indistinguishable from a fresh one (mtime and timestamp always look new).
    Escalation state (P12) survives the rewrite the same way, else the
    ignored-N-days ntfy would re-fire every 15 minutes.

    project (P12): the project this alert belongs to, or None for a global/
    system alert. Briefings scope on it — a project-tagged alert appears only
    in that project's briefing."""
    adir = _alerts_dir()
    os.makedirs(adir, exist_ok=True)
    now = _utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    path = os.path.join(adir, f"{alert_id}.json")
    first_seen, carried = now, {}
    try:
        with open(path) as f:
            old = json.load(f)
        first_seen = old.get("first_seen", first_seen)
        carried = {k: old[k] for k in
                   ("escalated_at", "escalation_delivered", "ignored_days")
                   if k in old}
    except (OSError, json.JSONDecodeError):
        pass
    alert = {
        "id": alert_id,
        "timestamp": now,
        "first_seen": first_seen,
        "type": "health-check",
        "severity": severity,
        "source": source,
        "message": message,
        "details": details or {},
        "status": "active",
        **({"project": project} if project else {}),
        **carried,
    }
    with open(path, "w") as f:
        json.dump(alert, f, indent=2)
    return alert


_token = {}


def ntfy_token():
    """The ntfy access token: CLANKER_NTFY_TOKEN; else the output of
    CLANKER_NTFY_TOKEN_CMD (a secret store's `get`, run once per process), so the
    token lives in no unit file and no `systemctl show`; else ''. Never raises."""
    v = os.environ.get("CLANKER_NTFY_TOKEN")
    if v:
        return v
    cmd = (os.environ.get("CLANKER_NTFY_TOKEN_CMD") or "").strip()
    if not cmd:
        return ""
    if cmd in _token:
        return _token[cmd]
    import shlex
    import subprocess
    try:
        p = subprocess.run(shlex.split(cmd), capture_output=True, text=True, timeout=15)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return ""
    tok = p.stdout.strip() if p.returncode == 0 else ""
    if tok:
        _token[cmd] = tok              # a failure is retried on the next notification
    return tok


def _ntfy(title, message, priority="high", tags="warning", topic_kind="ops", click=None, seq_id=None):
    """Best-effort UTF-8 JSON ntfy publish (routes `ops` to CLANKER_NTFY_OPS_TOPIC
    with fallback to CLANKER_NTFY_TOPIC; `sessions` to CLANKER_NTFY_TOPIC).
    JSON body avoids http.client latin-1 header UnicodeEncodeError on em-dash/emoji titles."""
    if topic_kind == "ops":
        topic = (os.environ.get("CLANKER_NTFY_OPS_TOPIC") or os.environ.get("CLANKER_NTFY_TOPIC") or "").strip()
    else:
        topic = (os.environ.get("CLANKER_NTFY_TOPIC") or "").strip()
    if not topic:
        return False
    server = (os.environ.get("CLANKER_NTFY_SERVER") or "https://ntfy.sh").rstrip("/")
    token = ntfy_token()
    if isinstance(priority, int):
        prio_num = max(1, min(5, priority))
    else:
        prio_num = _NTFY_PRIORITIES.get(str(priority or "default").strip().lower(), 3)
    if isinstance(tags, str):
        tag_list = [t.strip() for t in tags.split(",") if t.strip()]
    else:
        tag_list = [str(t).strip() for t in (tags or ()) if str(t).strip()]
    payload = {
        "topic": topic,
        "title": str(title or ""),
        "message": str(message or ""),
        "priority": prio_num,
    }
    if tag_list:
        payload["tags"] = tag_list
    if not click:
        base_url = (os.environ.get("CLANKER_BASE_URL") or "").strip().rstrip("/")
        if base_url:
            click = f"{base_url}/"
    if click:
        payload["click"] = str(click)
    if seq_id:
        payload["sequence_id"] = str(seq_id)
    try:
        import urllib.request
        req = urllib.request.Request(
            server,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        urllib.request.urlopen(req, timeout=10)
        return True
    except Exception:
        return False


def check_pings(now=None, agy_rows=None):
    """The ping watchdog (lib/pingledger.py): every finished turn of a Claude session has
    a row, every due ping is delivered, the notifier runs. What is missing is one alert
    and one ping. The dashboard runs it once a minute, `alert check` (cron) from outside,
    so a dead dashboard is noticed too. `agy_rows`: the agy sessions (lib/agy.py rows), read
    here when they are not given. Returns what is newly missed; [] when no notifier ever ran here."""
    import time
    import claude_registry
    import pingledger
    import turns
    if not os.path.exists(pingledger.path()):
        return []
    import agy
    if not agy.hosts():
        agy_rows = None                      # no agy host, thus no agy reader to watch
    elif agy_rows is None:
        agy_rows = agy.rows()[0]
    ledger = pingledger.Ledger()
    adir = _alerts_dir()
    try:
        return pingledger.watch(ledger, claude_registry.read_all(), now or time.time(), turns.transcript_path,
                                _ntfy, _create_alert,
                                lambda i: os.path.exists(os.path.join(adir, f"{i}.json")) and _dismiss_alert(i),
                                agy_rows=agy_rows)
    finally:
        ledger.close()


def check_usage(now=None):
    """The watchdog of the usage figures (lib/usage_watch.py): refreshes a figure that grows old and
    raises one alert for an account whose chain has a broken link. Run like check_pings. Returns the
    alerts that stand."""
    import time
    import usage_watch
    adir = _alerts_dir()
    return usage_watch.check(now or time.time(), _create_alert,
                             lambda i: os.path.exists(os.path.join(adir, f"{i}.json")) and _dismiss_alert(i))


def check_compat(now=None, active=False):
    """Passive 5-surface CLI & notification contract validator (lib/compat_watch.py)."""
    import time
    import compat_watch
    adir = _alerts_dir()
    return compat_watch.check(
        now=now or time.time(),
        active=active,
        create_alert=_create_alert,
        dismiss_alert=lambda i: os.path.exists(os.path.join(adir, f"{i}.json")) and _dismiss_alert(i),
        notify=_ntfy,
    )


def _escalate_ignored(days=3):
    """P12 (audit §7): a warning ignored N days must get LOUDER, not quieter —
    the unpushed-commits warning sat active 3 days, visible only inside the
    alert file. Every cron pass stamps ignored_days on active alerts; when a
    warning/critical crosses the threshold it earns ONE high-priority ntfy
    (escalated_at marks it fired; escalation_delivered records whether ntfy
    was configured/reachable). Returns the ids escalated this pass.

    A file is rewritten ONLY when its content changes (2026-09-24). Rewriting
    every alert on every 15-minute pass kept every mtime fresh, and gc expired
    on mtime, so nothing ever aged out: 1,154 files, all stamped in the same
    second. Now a file changes at most once a day (ignored_days) plus once on
    escalation. An alert with no first_seen gets one on that first write, from
    its own created/ts, else the file's mtime; an unparseable first_seen is
    left exactly as it is."""
    escalated = []
    adir = _alerts_dir()
    if not os.path.isdir(adir):
        return escalated
    now = _utcnow()
    for fn in sorted(os.listdir(adir)):
        if not fn.endswith(".json"):
            continue
        path = os.path.join(adir, fn)
        try:
            with open(path) as f:
                a = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(a, dict):
            continue
        before = dict(a)
        if a.get("first_seen") in (None, ""):
            born = alert_birth(a, path)
            if born is None:
                continue
            a["first_seen"] = born.strftime("%Y-%m-%dT%H:%M:%SZ")
        first = _parse_when(a.get("first_seen"))
        if first is None:
            continue
        a["ignored_days"] = max(0, (now - first).days)
        if (a.get("severity") in ("warning", "critical")
                and a["ignored_days"] >= days and not a.get("escalated_at")):
            a["escalation_delivered"] = _ntfy(
                f"ignored {a['ignored_days']}d: {a.get('id', fn)}",
                a.get("message", ""), priority="high", tags="warning")
            a["escalated_at"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            escalated.append(a.get("id", fn))
        if a != before:
            try:
                _write_alert(path, a)
            except OSError:
                continue
    return escalated


def _dismiss_alert(alert_id):
    """Dismiss an alert by deleting its file."""
    adir = _alerts_dir()
    path = os.path.join(adir, f"{alert_id}.json")
    if os.path.exists(path):
        os.remove(path)
        return True
    if not os.path.isdir(adir):
        return False
    # Try partial match
    for f in os.listdir(adir):
        if f.startswith(alert_id) and f.endswith(".json"):
            os.remove(os.path.join(adir, f))
            return True
    return False


def _check_tunnel_units(results, units=("clanker-tunnel", "cloudflared")):
    # Only an ENABLED unit that is not active is an outage (2026-11-30): `is-active` says "inactive" for a unit
    # that does not exist too, so a disabled 'cloudflared' (replaced by 'clanker-tunnel') raised a critical
    # 'cloudflared-down' every 15 minutes for 20 days while the tunnel was up.
    for unit in units:
        try:
            # key=value lines: systemctl prints the properties in its own order, not the order asked
            props = dict(l.split("=", 1) for l in subprocess.run(
                ["systemctl", "show", unit, "-p", "LoadState", "-p", "UnitFileState",
                 "-p", "ActiveState"],
                capture_output=True, text=True
            ).stdout.splitlines() if "=" in l)
            load, filestate, out = (props.get("LoadState", ""), props.get("UnitFileState", ""),
                                    props.get("ActiveState", ""))
            if out == "active":
                _dismiss_alert(f"{unit}-down")
                results[unit] = {"status": "ok"}
            elif load != "loaded" or filestate not in ("enabled", "enabled-runtime", "static"):
                # not installed, or switched off on purpose: absence is not an outage
                _dismiss_alert(f"{unit}-down")
                results[unit] = {"status": "absent"}
            else:
                _create_alert(f"{unit}-down", "critical", "tunnel-check",
                              f"{unit} tunnel is not running (systemctl: {out})")
                results[unit] = {"status": "critical"}
        except Exception:
            results[unit] = {"status": "unknown"}


def _run_health_checks():
    """Run all health checks and create/dismiss alerts as needed."""
    results = {}

    # 1. Disk usage
    try:
        out = subprocess.check_output(["df", "/", "--output=pcent"], text=True)
        pct = int(out.strip().split("\n")[-1].replace("%", ""))
        results["disk"] = {"status": "warning" if pct > 80 else "ok", "value": pct}
        if pct > 80:
            _create_alert("disk-usage", "warning", "disk-check",
                         f"Disk usage at {pct}%", {"usage_pct": pct})
        else:
            _dismiss_alert("disk-usage")
    except:
        results["disk"] = {"status": "error", "value": None}

    # 2. Unpushed commits
    projects_dir = os.path.expanduser("~/projects")
    unpushed = {}
    if os.path.isdir(projects_dir):
        for d in os.listdir(projects_dir):
            path = os.path.join(projects_dir, d)
            if os.path.isdir(os.path.join(path, ".git")):
                try:
                    count = int(subprocess.check_output(
                        ["git", "-C", path, "rev-list", "--count", "@{upstream}..HEAD"],
                        stderr=subprocess.DEVNULL, text=True
                    ).strip())
                    if count > 20:
                        unpushed[d] = count
                except:
                    pass
    if unpushed:
        msg = ", ".join(f"{k}: {v}" for k, v in unpushed.items())
        _create_alert("unpushed-commits", "warning", "git-check",
                     f"Unpushed commits: {msg}", unpushed)
    else:
        _dismiss_alert("unpushed-commits")
    results["unpushed"] = {"status": "warning" if unpushed else "ok", "details": unpushed}

    # 3. Stale tmux sessions (Claude running but no output for 6h)
    # Lightweight check — just verify tmux is up
    try:
        subprocess.check_output(["tmux", "ls"], stderr=subprocess.DEVNULL, text=True)
        results["tmux"] = {"status": "ok"}
    except:
        _create_alert("tmux-down", "critical", "tmux-check", "tmux server is not running")
        results["tmux"] = {"status": "critical"}

    # 4. Tunnels — check each unit that exists on this host, by name. The old
    # check watched only 'cloudflared' while the dashboard rides
    # 'clanker-tunnel'; both being up let it pass for the wrong reason.
    _check_tunnel_units(results)

    # 5. Stale lock files
    lock_file = os.path.expanduser("~/.claude/scheduled_tasks.lock")
    if os.path.exists(lock_file):
        try:
            with open(lock_file) as f:
                lock = json.load(f)
            pid = lock.get("pid", 0)
            try:
                os.kill(pid, 0)
                results["locks"] = {"status": "ok"}
            except ProcessLookupError:
                _create_alert("stale-lock", "info", "lock-check",
                             f"Stale lock: scheduled_tasks.lock (PID {pid} dead)")
                results["locks"] = {"status": "info"}
        except:
            results["locks"] = {"status": "ok"}
    else:
        results["locks"] = {"status": "ok"}
        _dismiss_alert("stale-lock")

    # 6. Optional ECC-derived alerts — ONLY when the operator opted in (env/registry).
    #    When disabled this block is a no-op, so default behaviour is unchanged.
    try:
        from ecc import enabled as _ecc_enabled
        if _ecc_enabled():
            from ecc import parked as _ecc_parked, overlap as _ecc_overlap
            att = [r for r in _ecc_parked.scan_dir() if r.get("state") == "attention"]
            import agy
            att += [{"session": r["name"]} for r in (agy.rows()[0] if agy.hosts() else ()) if r["state"] == "decision"]
            if att:
                _create_alert("ecc-parked", "warning", "ecc-parked",
                              f"{len(att)} session(s) parked/waiting for input",
                              {"sessions": [r["session"] for r in att[:10]]})
            else:
                _dismiss_alert("ecc-parked")
            results["ecc_parked"] = {"status": "warning" if att else "ok", "value": len(att)}
            try:
                from analyze import load_sessions
                ov = _ecc_overlap.file_overlaps(load_sessions(last_days=7))
                if ov:
                    _create_alert("ecc-overlap", "info", "ecc-overlap",
                                  f"{len(ov)} file(s) edited by >1 active session",
                                  {"files": [o["file"] for o in ov[:10]]})
                else:
                    _dismiss_alert("ecc-overlap")
                results["ecc_overlap"] = {"status": "info" if ov else "ok", "value": len(ov)}
            except Exception:
                pass
    except Exception:
        pass

    return results


def _check_agy(results):
    """The agy hosts: their session rows (agy has no SessionEnd hook that would write them) and their health."""
    import agy
    if not agy.hosts():
        return
    import agyhost
    try:
        results.update({f"agy {n}": r for n, r in agyhost.health(_create_alert, _dismiss_alert).items()})
    except Exception as e:
        results["agy hosts"] = {"status": "error", "details": f"the check failed: {e}"}
    try:
        results["agy_sessions"] = {"status": "ok", "value": f"{agyhost.collect()} rows written"}
    except Exception as e:
        results["agy_sessions"] = {"status": "error", "details": f"no session rows: {e}"}


def handle_alert(action, alert_id=None, message=None, cron=False, json_output=False):
    """Handle alert subcommands."""
    if action == "check":
        results = _run_health_checks()
        try:
            missed = check_pings()
            results["pings"] = ({"status": "critical", "details": [f"{n}: {w}" for _k, n, w in missed]} if missed
                                else {"status": "ok"})
        except Exception as e:
            results["pings"] = {"status": "error", "details": f"the ping watchdog failed: {e}"}
        _check_agy(results)
        try:
            standing = check_usage()
            results["usage"] = ({"status": "warning", "details": [m for _k, m in standing]} if standing
                                else {"status": "ok"})
        except Exception as e:
            results["usage"] = {"status": "error", "details": f"the usage watchdog failed: {e}"}
        try:
            compat = check_compat()
            results["compat"] = (
                {"status": "ok"} if compat.get("ok")
                else {"status": "critical", "details": [f["reason"] for f in compat.get("failures", ())]}
            )
        except Exception as e:
            results["compat"] = {"status": "error", "details": f"the compat watchdog failed: {e}"}
        esc = _escalate_ignored()
        if esc:
            results["escalations"] = {"status": "warning", "details": esc}
        if cron:
            # Output as JSONL for cron logging
            record = {
                "timestamp": _utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
                "checks": results,
            }
            print(json.dumps(record))
        else:
            print("=== Health Check Results ===")
            for check, result in results.items():
                status = result.get("status", "?")
                icon = "✓" if status == "ok" else "✗" if status in ("critical", "error") else "⚠"
                print(f"  {icon} {check}: {status}")
                if result.get("details"):
                    print(f"    {result['details']}")
                if result.get("value") is not None:
                    print(f"    value: {result['value']}")

    elif action == "list":
        adir = _alerts_dir()
        if not os.path.isdir(adir):
            print("No alerts.")
            return
        files = sorted(f for f in os.listdir(adir) if f.endswith(".json"))
        if not files:
            print("No active alerts.")
            return
        for f in files:
            with open(os.path.join(adir, f)) as fh:
                alert = json.load(fh)
            if json_output:
                print(json.dumps(alert))
            else:
                tag = ""
                if alert.get("project"):
                    tag += f" ({alert['project']})"
                if alert.get("ignored_days"):
                    tag += f" [ignored {alert['ignored_days']}d]"
                print(f"  [{alert.get('severity', '?')}]{tag} {alert.get('message', '?')}")
                print(f"    ID: {alert.get('id')}  Source: {alert.get('source')}  Time: {alert.get('timestamp')}")

    elif action == "dismiss":
        if not alert_id:
            print("Usage: clanker alert dismiss --id <alert-id>")
            return
        if _dismiss_alert(alert_id):
            print(f"Dismissed: {alert_id}")
        else:
            print(f"Alert not found: {alert_id}")

    elif action == "create":
        if not message:
            print("Usage: clanker alert create --message 'description'")
            return
        alert_id = f"manual-{_utcnow().strftime('%Y%m%d-%H%M%S')}"
        _create_alert(alert_id, "info", "manual", message)
        print(f"Created: {alert_id}")
