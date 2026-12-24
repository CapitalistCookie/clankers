"""The watchdog of the usage figures (lib/usage_figures.py), once a minute from the dashboard and
every 15 min from `clanker alert check`.

1. It fills in. An account whose figure grows old gets one run of the refresher (Claude: its own rule
   of one request in 300 s for each account holds) or of `agy usage` (agy). Nobody needs to run a probe.
2. It tests every link of the chain on its own, also while another source still keeps the figure fresh
   (2026-12-24: the live link was dead for 8 weeks, a hidden fallback stood in, and nobody knew).
   A link that stays broken for ~15 min is one alert for its account (`usage-<account>`), which names
   the link. It goes away by itself. An account that nobody uses is never a fault.
"""
import json
import os
import subprocess
import sys
import time

import accounts
import usage_figures as uf

WATCH_S = 900                # s: a link may be silent for this long
RUNNING_S, IDLE_S = 600, 1800     # s: a Claude figure this old is refreshed (sessions run / none does)
AGY_EVERY_S = 300            # s: how often the agy hosts are looked at
AGY_ACTIVE_S, AGY_IDLE_S = 300, 1800
REFRESHER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts",
                         "statusline-usage-refresh.py")


def _state_path():
    return os.path.join(os.environ.get("CLANKER_DATA", "/data/clanker"), "cache", "usage-watch.json")


def _save(path, d):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(d, f)
    os.replace(tmp, path)


def _since(t):
    return f"since {uf.iso(t)}" if t else "yet"


def refresh_claude(slot):
    """One run of the refresher for this account's config dir. It asks at most once in 300 s, reads the
    login that is there and renews none."""
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CONFIG_DIR"}
    if not slot["home"]:
        env["CLAUDE_CONFIG_DIR"] = slot["real"]
    try:
        subprocess.run([sys.executable, "-u", REFRESHER], env=env, stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=40)
    except (OSError, subprocess.TimeoutExpired):
        pass                 # what went wrong is in usage.err, or limits_at stays old: both are looked at


def _last_answer(recs, after):
    """When a running session of these last got an answer, if that was later than `after`."""
    import turns
    best = None
    for r in recs:
        p = turns.transcript_path(r)
        try:
            if not p or os.path.getmtime(p) <= after:
                continue
            for e in reversed(turns._tail_entries(p)):
                if e.get("type") == "assistant" and not e.get("isApiErrorMessage"):
                    best = max(best or 0, uf.epoch(e.get("timestamp")) or 0)
                    break
        except OSError:
            continue
    return best if best and best > after else None


def _refresher_error(d, since):
    """Why the newest run of the refresher failed, if it was after `since`."""
    try:
        with open(os.path.join(d, "usage.err"), "rb") as f:
            f.seek(max(0, os.path.getsize(f.name) - 2000))
            line = f.read().decode(errors="replace").strip().split("\n")[-1]
    except OSError:
        return None
    when, _, text = line.partition(" ")
    return text.split("; cache kept")[0] if (uf.epoch(when) or 0) > since else None


def claude_faults(slot, recs, now):
    """[(link, seconds it may last, what is wrong)] of one account with running sessions."""
    out = []
    d = uf.read_json(uf.limits_path(slot["id"]))
    rep, last = d.get("report") or {}, d.get("last") or {}
    told = uf.number(rep.get("at")) or 0
    said = _last_answer(recs, told + 60)
    if said:
        if d.get("sessions") and not rep and not last:
            what = "the installed ~/.claude/statusline.py is an old version (install scripts/statusline.py)"
        elif (uf.number(last.get("at")) or 0) >= said - 120 and not last.get("read"):
            what = (f"Claude Code {last.get('version')} sends no limits that clanker can read "
                    f"(rate_limits: {', '.join(last.get('fields') or []) or 'absent'})")
        else:
            what = (f"no session's status line has reported {_since(told)}, the last answer was at {uf.iso(said)} "
                    "(statusLine in settings.json, ~/.cache/clanker/statusline.err)")
        out.append(("live", WATCH_S - 60, what))
    cache = uf.cache_dir(slot)
    ans = uf.read_json(os.path.join(cache, "usage.json"))
    got = uf.number(ans.get("limits_at")) or 0
    if now - got > RUNNING_S:
        err = _refresher_error(cache, got)
        if err is None and not got and ans.get("fetched_at"):
            err = "the installed statusline-usage-refresh.py is an old version (install scripts/statusline-usage-refresh.py)"
        # an expired login with nobody at work is normal: Claude renews it with its next answer
        if not (err or "").startswith("access token expired"):
            out.append(("endpoint", WATCH_S - RUNNING_S, f"the usage endpoint has not answered {_since(got)}"
                        + (f": {err}" if err else "")))
    return out


def agy_faults(h, rd, cache):
    """The same for one agy host with running sessions; [] when no agy runs there."""
    import agy
    if rd["error"]:
        return [] if h.get("works_on") else [("host", WATCH_S - AGY_EVERY_S, f"{h['name']} cannot be read: {rd['error']}")]
    out, live = [], []
    for p in rd["panes"]:
        st = agy.pane_state(p, rd["states"])
        if agy.classify(p, st)[1]:
            live.append((p, st))
    silent = [p["session"] for p, st in live
              if not st or (uf.number(st.get("said_at")) or 0) > (uf.number(st.get("at")) or 0) + 300]
    if silent:
        out.append(("live", WATCH_S - AGY_EVERY_S, f"agy's status line does not report from {', '.join(sorted(set(silent)))} "
                    f"(clanker sync --host {h['name']})"))
    spoke = [st for _p, st in live if st and isinstance(st.get("state"), dict)
             and ((st["state"].get("context_window") or {}).get("total_output_tokens") or 0) > 0]
    newest = max(spoke, key=lambda st: st.get("at") or 0, default=None)
    if newest and not uf.windows_in(newest["state"].get("quota")):
        q = newest["state"].get("quota")
        out.append(("live", WATCH_S - AGY_EVERY_S, f"agy {newest['state'].get('version')} sends no quota that clanker can read "
                    f"(quota: {', '.join(q) if isinstance(q, dict) and q else 'absent'})"))
    if live and cache.get("error"):
        out.append(("agy usage", WATCH_S - AGY_EVERY_S, f"`agy usage` on {h['name']}: {cache['error']}"))
    return out


def _age(row, now):
    at = uf.epoch(row.get("figure_at")) if row.get("figure_at") else None
    return now - at if at else float("inf")


def check(now, raise_alert, clear_alert, registry=None):
    """One pass. Returns the alerts that stand: [(alert id, message)]."""
    path = _state_path()
    st = uf.read_json(path)
    since, tried = dict(st.get("since") or {}), dict(st.get("tried") or {})
    found, rows, looked = {}, {}, set()

    def due(key, every):
        if now - (uf.number(tried.get(key)) or 0) < every:
            return False
        tried[key] = now
        return True

    sl = [s for s in accounts.slots() if not s.get("single") and s["real"] and s["usable"]] if accounts.enabled() else []
    if sl and registry is None:
        import claude_registry
        registry = claude_registry.read_all(sl)
    for s in sl:
        recs = [r for r in registry if r.get("slot") == s["id"] and r.get("kind") in (None, "interactive")
                and not str(r.get("entrypoint") or "").startswith("sdk")]        # only these have a status line
        key, old = "usage-" + s["id"], RUNNING_S if recs else IDLE_S
        if _age(s, now) > old and due(key, old):
            refresh_claude(s)
            s = dict(s, **uf.for_slot(s, sl))
        rows[key] = s
        looked.add(key)
        found[key] = claude_faults(s, recs, now) if recs else []

    import agy
    if agy.hosts() and due("agy", AGY_EVERY_S - 30):
        reads = agy.read_all()
        for rd in reads:
            h = rd["host"]
            if h["name"] not in agy.hosts():
                continue
            key = "usage-agy-" + h["name"]
            looked.add(key)
            seen = [max(uf.number(x.get("at")) or 0, uf.number(x.get("said_at")) or 0) for x in rd["states"]]
            old = AGY_ACTIVE_S if seen and now - max(seen) < WATCH_S else AGY_IDLE_S
            asked = uf.read_json(agy._usage_cache_path()).get(h["name"]) or {}
            faults = agy_faults(h, rd, asked)
            row = next(u for u in agy.usage(reads) if u["host"] == h["name"])
            # a source that failed is asked again, so its fault ends by itself
            if not rd["error"] and (_age(row, now) > old - 30 or asked.get("error")) and due(key, old - 30):
                agy.fetch_usage(h)
                row = next(u for u in agy.usage(reads) if u["host"] == h["name"])
            rows[key], found[key] = row, faults

    standing = []
    for key in looked:
        faults = found.get(key) or []
        links = {f"{key}/{link}" for link, _hold, _what in faults}
        for k in [k for k in since if k.startswith(key + "/") and k not in links]:
            del since[k]
        bad = [what for link, hold, what in faults if now - since.setdefault(f"{key}/{link}", now) >= hold]
        if not bad:
            clear_alert(key)
            continue
        row = rows[key]
        fresh = _age(row, now) <= WATCH_S
        tail = (f"The figure still comes from: {row['figure_source']}." if fresh else
                f"No other source is fresh: the figure is of {row['figure_at'] or 'never'}.")
        msg = f"usage of {row['id']}{' on ' + row['host'] if row.get('host') else ''}: {'; '.join(bad)}. {tail}"
        raise_alert(key, "info" if fresh else "warning", "usage-watch", msg,
                    {"links": sorted(links), "figure_at": row["figure_at"]})
        standing.append((key, msg))
    _save(path, {"since": since, "tried": tried})
    return standing
