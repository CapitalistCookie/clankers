"""Generate dashboard data from clanker's data stores."""

import os
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from pricing import row_cost, row_tokens

_INIT_DATA_DIR = os.environ.get("CLANKER_DATA", "/data/clanker")
DATA_DIR = _INIT_DATA_DIR


def _data_dir():
    """Resolve CLANKER_DATA dynamically at call time (Law 9), honoring explicit
    monkeypatches to DATA_DIR."""
    if DATA_DIR != _INIT_DATA_DIR:
        return DATA_DIR
    return os.environ.get("CLANKER_DATA", "/data/clanker")


def _session_cost(s):
    """USD of one session row, main transcript plus subagents, from the single
    price table (lib/pricing.py, the table the session-end hook prices with).
    The table this replaced priced Opus at $15/$75 and ignored
    subagent_cost_usd."""
    return row_cost(s)


def _session_tokens(s):
    """Token counts of one session row, main transcript plus subagents."""
    return row_tokens(s)


def _new_rollup_proj():
    return {
        "sessions": 0,
        "time": 0,
        "errors": 0,
        "cost": 0.0,
        "tokens": 0,
        "tools": Counter(),
        "by_hour": defaultdict(int),
        "token_types": Counter(),
    }


def _new_rollup_day():
    return {
        "sessions": 0,
        "time": 0,
        "errors": 0,
        "cost": 0.0,
        "tokens": 0,
        "token_types": Counter(),
        "tools": Counter(),
        "by_hour": defaultdict(int),
        "versions": Counter(),
        "projects": defaultdict(_new_rollup_proj),
    }


def generate_dashboard_data():
    """Generate all data needed for the dashboard as a single JSON object."""
    from analyze import load_sessions, MAX_DURATION_S
    from registry import Registry
    from alerts import count_alerts
    from propose import _read_ledger
    from wiki import get_wiki_stats

    reg = Registry()
    sessions = load_sessions(last_days=90)

    # Re-attribute each session to its canonical project from the stored cwd, using
    # the same git-aware resolver the hook uses. This is what makes a session run
    # outside ~/projects (e.g. ~/yon) show as its own project instead of 'global',
    # and collapses worktree dirs into their parent repo — retroactively, from data
    # already on disk. resolve_project is memoized (~100 distinct cwds).
    try:
        from projects import resolve_project as _resolve_project
    except Exception:
        _resolve_project = None

    proposals = _read_ledger()
    now = datetime.now(timezone.utc)
    week_ago = (now - timedelta(days=7)).strftime("%Y-%m-%dT")
    two_weeks_ago = (now - timedelta(days=14)).strftime("%Y-%m-%dT")

    data = {
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "summary": {},
        "projects": [],
        "sessions_timeline": [],
        "tool_breakdown": {},
        "error_trends": [],
        "proposals": [],
        "alerts": count_alerts(),
        "wiki": get_wiki_stats(),
        "temporal": {"by_hour": {}, "by_dow": {}},
        "model_versions": {},
        "recent_sessions": [],
        "token_types": {},
        "per_project_timeline": {},
        "per_project_tools": {},
        "per_project_temporal": {},
        "daily_rollups": [],
    }

    # Single-pass aggregation across all sessions.
    total_duration = 0
    total_errors = 0
    total_tools = 0
    total_cost = 0.0
    total_tokens = 0

    cur = {"sessions": 0, "time": 0, "errors": 0, "cost": 0.0, "tokens": 0}
    prev = {"sessions": 0, "time": 0, "errors": 0, "cost": 0.0, "tokens": 0}

    by_project = defaultdict(lambda: {
        "sessions": 0, "errors": 0, "time": 0, "tools": 0, "cost": 0.0, "tokens": 0,
    })
    per_project_daily = defaultdict(lambda: defaultdict(lambda: {
        "sessions": 0, "errors": 0, "hours": 0.0,
    }))
    per_project_tools = defaultdict(Counter)
    per_project_temporal = defaultdict(lambda: defaultdict(int))

    daily = defaultdict(_new_rollup_day)
    tools_global = Counter()
    token_types_global = Counter()
    by_hour_global = {}
    by_dow_global = {}
    versions_global = Counter()
    recent_rows = []
    dow_names = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

    for s in sessions:
        p = s.get("project", "global")
        cwd = s.get("cwd")
        if cwd and _resolve_project is not None and s.get("agent") != "agy":     # agy: a folder of its host
            try:
                p = _resolve_project(cwd)
            except Exception:
                pass

        ts = s.get("timestamp") or ""
        date = ts[:10]
        dur = min(s.get("duration_s") or 0, MAX_DURATION_S)
        errs = s.get("errors") or 0
        tool_uses = s.get("tool_uses") or {}
        s_cost = _session_cost(s)
        s_toks = _session_tokens(s)

        # Sum tokens once per session and update global token_types.
        s_tok_total = 0
        for tok_type, count in s_toks.items():
            s_tok_total += count
            token_types_global[tok_type] += count

        # Sum tools once per session and update global + per-project Counters.
        tool_cnt = 0
        p_tools = per_project_tools[p]
        for tool, count in tool_uses.items():
            tool_cnt += count
            tools_global[tool] += count
            p_tools[tool] += count

        total_duration += dur
        total_errors += errs
        total_tools += tool_cnt
        total_cost += s_cost
        total_tokens += s_tok_total

        if ts >= week_ago:
            cur["sessions"] += 1
            cur["time"] += dur
            cur["errors"] += errs
            cur["cost"] += s_cost
            cur["tokens"] += s_tok_total
        elif ts >= two_weeks_ago:
            prev["sessions"] += 1
            prev["time"] += dur
            prev["errors"] += errs
            prev["cost"] += s_cost
            prev["tokens"] += s_tok_total

        bp = by_project[p]
        bp["sessions"] += 1
        bp["errors"] += errs
        bp["time"] += dur
        bp["tools"] += tool_cnt
        bp["cost"] += s_cost
        bp["tokens"] += s_tok_total

        ver = s.get("claude_version") or s.get("agent_version") or "unknown"
        versions_global[ver] += 1

        hour_str = None
        if len(ts) >= 13:
            try:
                dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                hour_str = str(dt.hour)
                dow = dow_names[dt.weekday()]
                by_hour_global[hour_str] = by_hour_global.get(hour_str, 0) + 1
                by_dow_global[dow] = by_dow_global.get(dow, 0) + 1
                per_project_temporal[p][hour_str] += 1
            except Exception:
                pass

        if date:
            dur_h = dur / 3600
            ppd = per_project_daily[p][date]
            ppd["sessions"] += 1
            ppd["errors"] += errs
            ppd["hours"] += dur_h

            dd = daily[date]
            dd["sessions"] += 1
            dd["time"] += dur
            dd["errors"] += errs
            dd["cost"] += s_cost
            dd["tokens"] += s_tok_total
            dd["versions"][ver] += 1

            dp = dd["projects"][p]
            dp["sessions"] += 1
            dp["time"] += dur
            dp["errors"] += errs
            dp["cost"] += s_cost
            dp["tokens"] += s_tok_total

            dd_toks = dd["token_types"]
            dp_toks = dp["token_types"]
            for tok_type, count in s_toks.items():
                dd_toks[tok_type] += count
                dp_toks[tok_type] += count

            dd_tools = dd["tools"]
            dp_tools = dp["tools"]
            for tool, count in tool_uses.items():
                dd_tools[tool] += count
                dp_tools[tool] += count

            if hour_str is not None:
                dd["by_hour"][hour_str] += 1
                dp["by_hour"][hour_str] += 1

        recent_rows.append((ts, p, dur, errs, tool_cnt, s.get("outcome", "unknown")))

    def _delta(cur_val, prev_val):
        if prev_val == 0:
            return None
        return round((cur_val - prev_val) / prev_val * 100, 1)

    cur_hours = round(cur["time"] / 3600, 1)
    prev_hours = round(prev["time"] / 3600, 1)
    cur_cost = round(cur["cost"], 2)
    prev_cost = round(prev["cost"], 2)

    data["summary"] = {
        "total_sessions": len(sessions),
        "total_hours": round(total_duration / 3600, 1),
        "total_errors": total_errors,
        "total_tools": total_tools,
        "total_cost": round(total_cost, 2),
        "total_tokens_m": round(total_tokens / 1e6, 1),
        "projects": len(reg.projects),
        "pending_proposals": sum(1 for pr in proposals.values() if pr.get("status") == "pending"),
        "deltas": {
            "sessions": _delta(cur["sessions"], prev["sessions"]),
            "hours": _delta(cur_hours, prev_hours),
            "errors": _delta(cur["errors"], prev["errors"]),
            "cost": _delta(cur_cost, prev_cost),
        },
    }

    for proj, d in sorted(by_project.items(), key=lambda x: -x[1]["errors"]):
        arch = reg.get_archetype(proj)
        err_rate = d["errors"] / d["sessions"] if d["sessions"] > 0 else 0
        avg_h = d["time"] / d["sessions"] / 3600 if d["sessions"] > 0 else 0
        data["projects"].append({
            "name": proj,
            "archetype": arch,
            "sessions": d["sessions"],
            "errors": d["errors"],
            "error_rate": round(err_rate, 1),
            "hours": round(d["time"] / 3600, 1),
            "avg_hours": round(avg_h, 1),
            "tools": d["tools"],
            "cost": round(d["cost"], 2),
            "tokens_m": round(d["tokens"] / 1e6, 1),
        })

    # Sessions timeline & honest daily rollups (sorted ascending, rollups capped at 90 days)
    sorted_dates = sorted(daily.keys())
    for date in sorted_dates:
        d = daily[date]
        data["sessions_timeline"].append({
            "date": date,
            "sessions": d["sessions"],
            "errors": d["errors"],
            "hours": round(d["time"] / 3600, 1),
        })

    for date in sorted_dates[-90:]:
        d = daily[date]
        proj_rollups = {}
        for proj, dp in d["projects"].items():
            proj_rollups[proj] = {
                "sessions": dp["sessions"],
                "hours": round(dp["time"] / 3600, 2),
                "errors": dp["errors"],
                "cost": round(dp["cost"], 2),
                "tokens_m": round(dp["tokens"] / 1e6, 2),
                "tools": dict(dp["tools"].most_common(12)),
                "by_hour": dict(dp["by_hour"]),
                "token_types": dict(dp["token_types"]),
            }
        data["daily_rollups"].append({
            "date": date,
            "sessions": d["sessions"],
            "hours": round(d["time"] / 3600, 2),
            "errors": d["errors"],
            "cost": round(d["cost"], 2),
            "tokens_m": round(d["tokens"] / 1e6, 2),
            "token_types": dict(d["token_types"]),
            "tools": dict(d["tools"].most_common(20)),
            "by_hour": dict(d["by_hour"]),
            "versions": dict(d["versions"]),
            "projects": proj_rollups,
        })

    # Per-project timeline
    for proj, dates in per_project_daily.items():
        data["per_project_timeline"][proj] = [
            {
                "date": date,
                "sessions": dates[date]["sessions"],
                "errors": dates[date]["errors"],
                "hours": round(dates[date]["hours"], 1),
            }
            for date in sorted(dates.keys())
        ]

    # Per-project tools
    for proj, tools in per_project_tools.items():
        data["per_project_tools"][proj] = dict(tools.most_common(15))

    # Per-project temporal
    for proj, hours in per_project_temporal.items():
        data["per_project_temporal"][proj] = dict(hours)

    # Global breakdowns
    data["tool_breakdown"] = dict(tools_global.most_common(15))
    data["token_types"] = dict(token_types_global)
    data["temporal"]["by_hour"] = by_hour_global
    data["temporal"]["by_dow"] = by_dow_global
    data["model_versions"] = dict(versions_global.most_common(5))

    # Proposals
    for pid, pr in sorted(proposals.items(), key=lambda x: x[1].get("timestamp", ""), reverse=True):
        data["proposals"].append({
            "id": pid,
            "project": pr.get("project"),
            "type": pr.get("type"),
            "description": pr.get("description", "")[:120],
            "status": pr.get("status"),
            "timestamp": pr.get("timestamp", "")[:10],
        })

    # Recent sessions (last 30 so frontend can filter by range/project and show top 10)
    recent_rows.sort(key=lambda r: r[0], reverse=True)
    for ts, proj, dur, errs, tool_cnt, outcome in recent_rows[:30]:
        data["recent_sessions"].append({
            "date": ts[:16],
            "project": proj,
            "duration_m": dur // 60,
            "errors": errs,
            "tools": tool_cnt,
            "outcome": outcome,
        })

    return data
