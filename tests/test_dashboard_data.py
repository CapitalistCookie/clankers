"""Hermetic unit & regression tests for lib/dashboard_data.py and lib/analyze.py caching/Law 9."""

import json
import os
import sys
import warnings
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))

import alerts  # noqa: E402
import analyze  # noqa: E402
import dashboard_data  # noqa: E402
import pricing  # noqa: E402
import propose  # noqa: E402
import wiki  # noqa: E402


def _setup_isolated_env(tmp_path, monkeypatch, reg_yaml=None):
    sessions = tmp_path / "raw" / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CLANKER_DATA", str(tmp_path))
    monkeypatch.setattr(alerts, "ALERTS_DIR", str(tmp_path / "alerts"))
    monkeypatch.setattr(propose, "LEDGER_PATH", str(tmp_path / "ledger.jsonl"))
    monkeypatch.setattr(wiki, "DATA_DIR", str(tmp_path))
    reg = tmp_path / "registry.yaml"
    reg.write_text(
        reg_yaml or "projects:\n  alpha:\n    archetype: service\n  beta:\n    archetype: tool\n"
    )
    monkeypatch.setenv("CLANKER_REGISTRY", str(reg))
    monkeypatch.setenv("CLANKER_PROJECT_ROOTS", str(tmp_path / "no-roots"))
    analyze._sessions_memo.clear()
    analyze._file_cache.clear()
    return sessions


def _write_day(sessions_dir, dt, rows):
    path = sessions_dir / (dt.strftime("%Y-%m-%d") + ".jsonl")
    with open(path, "a", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
    return path


def test_per_project_real_usd_cost_and_tokens_m(tmp_path, monkeypatch):
    """Per-project cost must accumulate real USD via _session_cost (not errors * avg_h)
    and include real tokens_m."""
    sessions = _setup_isolated_env(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc).replace(hour=14, minute=0, second=0, microsecond=0)
    ts = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    _write_day(sessions, now, [
        # alpha: 50 errors, 2 hours, tiny cost ($0.45) — old formula gave 50 * 2.0 = $100!
        {
            "timestamp": ts,
            "session_id": "s-alpha-1",
            "project": "alpha",
            "duration_s": 7200,
            "errors": 50,
            "api_calls": 3,
            "estimated_cost_usd": 0.45,
            "model": "claude-haiku-4-5",
            "tokens": {"input": 100_000, "output": 50_000, "cache_read": 250_000, "cache_create": 0},
            "tool_uses": {"Bash": 5, "Read": 3},
            "claude_version": "2.1.300",
            "outcome": "completed",
        },
        # beta: 0 errors, big real USD ($12.50 + $3.75 subagent = $16.25) — old formula gave $0!
        {
            "timestamp": ts,
            "session_id": "s-beta-1",
            "project": "beta",
            "duration_s": 3600,
            "errors": 0,
            "api_calls": 10,
            "estimated_cost_usd": 12.50,
            "subagent_cost_usd": 3.75,
            "model": "claude-opus-5-5",
            "tokens": {"input": 500_000, "output": 200_000, "cache_read": 2_000_000, "cache_create": 300_000},
            "subagent_tokens": {"input": 100_000, "output": 100_000, "cache_read": 800_000, "cache_create": 0},
            "tool_uses": {"Edit": 12, "Read": 8},
            "claude_version": "2.1.300",
            "outcome": "completed",
        },
    ])

    data = dashboard_data.generate_dashboard_data()
    by_name = {p["name"]: p for p in data["projects"]}

    assert by_name["alpha"]["cost"] == pytest.approx(0.45)
    assert by_name["alpha"]["tokens_m"] == pytest.approx(0.4)
    assert by_name["beta"]["cost"] == pytest.approx(16.25)
    assert by_name["beta"]["tokens_m"] == pytest.approx(4.0)

    assert data["summary"]["total_cost"] == pytest.approx(16.70)
    assert data["summary"]["total_tokens_m"] == pytest.approx(4.4)
    assert sum(p["cost"] for p in data["projects"]) == pytest.approx(data["summary"]["total_cost"])


def test_daily_rollups_match_global_and_per_project_totals(tmp_path, monkeypatch):
    """daily_rollups totals must sum cleanly to global and per-project totals,
    preserving all existing top-level keys and capping per-day tool maps."""
    sessions = _setup_isolated_env(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc).replace(hour=10, minute=30, second=0, microsecond=0)
    d0 = now
    d_cur = now - timedelta(days=2)
    d_prev = now - timedelta(days=10)
    d_old = now - timedelta(days=40)

    # 25 distinct tools on d0 to verify top-20 day cap and top-12 project cap
    many_tools = {f"Tool{i:02d}": 30 - i for i in range(25)}

    _write_day(sessions, d0, [
        {
            "timestamp": d0.replace(hour=9).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "session_id": "s1",
            "project": "alpha",
            "duration_s": 3600,
            "errors": 2,
            "api_calls": 4,
            "estimated_cost_usd": 4.25,
            "tokens": {"input": 100_000, "output": 50_000, "cache_read": 500_000, "cache_create": 50_000},
            "tool_uses": many_tools,
            "claude_version": "v1",
            "outcome": "completed",
        },
        {
            "timestamp": d0.replace(hour=15).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "session_id": "s2",
            "project": "beta",
            "duration_s": 1800,
            "errors": 1,
            "api_calls": 2,
            "estimated_cost_usd": 2.75,
            "tokens": {"input": 200_000, "output": 100_000, "cache_read": 0, "cache_create": 100_000},
            "tool_uses": {"Bash": 7, "Read": 4},
            "claude_version": "v2",
            "outcome": "completed",
        },
    ])
    _write_day(sessions, d_cur, [
        {
            "timestamp": d_cur.replace(hour=9).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "session_id": "s3",
            "project": "alpha",
            "duration_s": 1800,
            "errors": 3,
            "api_calls": 3,
            "estimated_cost_usd": 3.00,
            "tokens": {"input": 50_000, "output": 50_000, "cache_read": 400_000, "cache_create": 0},
            "tool_uses": {"Bash": 5},
            "claude_version": "v1",
        },
    ])
    _write_day(sessions, d_prev, [
        {
            "timestamp": d_prev.replace(hour=11).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "session_id": "s4",
            "project": "alpha",
            "duration_s": 3600,
            "errors": 1,
            "api_calls": 2,
            "estimated_cost_usd": 5.00,
            "tokens": {"input": 300_000, "output": 100_000, "cache_read": 600_000, "cache_create": 0},
            "tool_uses": {"Grep": 6},
            "claude_version": "v1",
        },
    ])
    _write_day(sessions, d_old, [
        {
            "timestamp": d_old.replace(hour=22).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "session_id": "s5",
            "project": "beta",
            "duration_s": 7200,
            "errors": 4,
            "api_calls": 5,
            "estimated_cost_usd": 8.00,
            "tokens": {"input": 400_000, "output": 200_000, "cache_read": 1_000_000, "cache_create": 400_000},
            "tool_uses": {"Edit": 9},
            "claude_version": "v0",
        },
    ])

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)
        data = dashboard_data.generate_dashboard_data()

    utcnow_warns = [w for w in caught if "utcnow" in str(w.message)]
    assert utcnow_warns == []

    # Preserve all existing top-level keys + new daily_rollups
    expected_keys = {
        "generated_at", "summary", "projects", "sessions_timeline",
        "tool_breakdown", "error_trends", "proposals", "alerts", "wiki",
        "temporal", "model_versions", "recent_sessions", "token_types",
        "per_project_timeline", "per_project_tools", "per_project_temporal",
        "daily_rollups",
    }
    assert expected_keys.issubset(set(data.keys()))

    rollups = data["daily_rollups"]
    dates = [r["date"] for r in rollups]
    assert dates == sorted(dates)
    assert len(rollups) == 4

    # Global parity: sum across daily_rollups == summary / global maps
    assert sum(r["sessions"] for r in rollups) == data["summary"]["total_sessions"] == 5
    assert sum(r["errors"] for r in rollups) == data["summary"]["total_errors"] == 11
    assert sum(r["cost"] for r in rollups) == pytest.approx(data["summary"]["total_cost"])
    assert sum(r["hours"] for r in rollups) == pytest.approx(data["summary"]["total_hours"])
    assert round(sum(r["tokens_m"] for r in rollups), 1) == pytest.approx(data["summary"]["total_tokens_m"])

    for tk in pricing.TOKEN_KEYS:
        assert sum(r["token_types"].get(tk, 0) for r in rollups) == data["token_types"][tk]

    # Global hourly parity
    hour_sums = {}
    for r in rollups:
        for h, c in r["by_hour"].items():
            hour_sums[h] = hour_sums.get(h, 0) + c
    assert hour_sums == data["temporal"]["by_hour"]

    # Per-day project sum parity + tool caps
    for r in rollups:
        assert len(r["tools"]) <= 20
        assert sum(p["sessions"] for p in r["projects"].values()) == r["sessions"]
        assert sum(p["errors"] for p in r["projects"].values()) == r["errors"]
        assert sum(p["cost"] for p in r["projects"].values()) == pytest.approx(r["cost"])
        for tk in pricing.TOKEN_KEYS:
            assert sum(p["token_types"].get(tk, 0) for p in r["projects"].values()) == r["token_types"].get(tk, 0)
        for p in r["projects"].values():
            assert len(p["tools"]) <= 12

    # Per-project rollup sum == projects[] entry
    by_name = {p["name"]: p for p in data["projects"]}
    for pname, pentry in by_name.items():
        p_rollups = [r["projects"][pname] for r in rollups if pname in r["projects"]]
        assert sum(x["sessions"] for x in p_rollups) == pentry["sessions"]
        assert sum(x["errors"] for x in p_rollups) == pentry["errors"]
        assert sum(x["cost"] for x in p_rollups) == pytest.approx(pentry["cost"])
        assert round(sum(x["tokens_m"] for x in p_rollups), 1) == pytest.approx(pentry["tokens_m"])

    # 7d deltas: cur (d0 + d_cur) = 3 sessions, $10.00 vs prev (d_prev) = 1 session, $5.00
    assert data["summary"]["deltas"]["sessions"] == 200.0
    assert data["summary"]["deltas"]["cost"] == 100.0

    # d0 tool cap verified explicitly
    d0_rollup = rollups[-1]
    assert len(d0_rollup["tools"]) == 20
    assert len(d0_rollup["projects"]["alpha"]["tools"]) == 12
    assert d0_rollup["versions"] == {"v1": 1, "v2": 1}


def test_recent_sessions_keeps_30_and_rollups_cap_at_90(tmp_path, monkeypatch):
    sessions = _setup_isolated_env(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)

    # 40 sessions on today -> recent_sessions returns newest 30
    rows = []
    for i in range(40):
        t = now - timedelta(minutes=i)
        rows.append({
            "timestamp": t.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "session_id": f"rec-{i:02d}",
            "project": "alpha",
            "duration_s": 60 * (i + 1),
            "errors": 0,
            "api_calls": 1,
            "estimated_cost_usd": 0.1,
        })
    _write_day(sessions, now, rows)

    # Also write 91 distinct days within cutoff edge to verify 90-entry cap on daily_rollups
    for d in range(1, 91):
        day_dt = now - timedelta(days=d)
        _write_day(sessions, day_dt, [{
            "timestamp": day_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "session_id": f"hist-{d}",
            "project": "beta",
            "duration_s": 600,
            "errors": 0,
            "api_calls": 1,
            "estimated_cost_usd": 0.2,
        }])

    data = dashboard_data.generate_dashboard_data()
    assert len(data["recent_sessions"]) == 30
    assert data["recent_sessions"][0]["date"] >= data["recent_sessions"][-1]["date"]
    assert len(data["daily_rollups"]) <= 90
    assert data["daily_rollups"][-1]["date"] == now.strftime("%Y-%m-%d")


def test_analyze_per_file_cache_incremental_invalidation_and_mutation_safety(tmp_path, monkeypatch):
    """Appending to today's JSONL file must re-parse ONLY that 1 file while older
    files stay served from analyze._file_cache; mutating returned dicts must not
    corrupt cached entries."""
    sessions = tmp_path / "raw" / "sessions"
    sessions.mkdir(parents=True)
    monkeypatch.setenv("CLANKER_DATA", str(tmp_path))
    analyze._sessions_memo.clear()
    analyze._file_cache.clear()

    now = datetime.now(timezone.utc)
    day1 = now - timedelta(days=1)
    f1 = _write_day(sessions, day1, [
        {"session_id": "old-1", "project": "alpha", "timestamp": day1.strftime("%Y-%m-%dT10:00:00Z")},
        {"session_id": "old-2", "project": "alpha", "timestamp": day1.strftime("%Y-%m-%dT11:00:00Z")},
    ])
    f2 = _write_day(sessions, now, [
        {"session_id": "new-1", "project": "beta", "timestamp": now.strftime("%Y-%m-%dT10:00:00Z")},
    ])

    parsed_files = []
    real_open = open

    def counting_open(path, *args, **kwargs):
        if str(path).endswith(".jsonl"):
            parsed_files.append(str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", counting_open)

    # First load: parses both f1 and f2
    rows1 = analyze.load_sessions(last_days=7)
    assert {r["session_id"] for r in rows1} == {"old-1", "old-2", "new-1"}
    assert sorted(parsed_files) == sorted([str(f1), str(f2)])

    # Mutate returned dicts — must NOT poison _file_cache or _sessions_memo
    for r in rows1:
        r["project"] = "CORRUPTED"

    # Second load unchanged: hits _sessions_memo (0 file opens) and returns clean projects
    parsed_files.clear()
    rows2 = analyze.load_sessions(last_days=7)
    assert parsed_files == []
    assert {r["session_id"]: r["project"] for r in rows2} == {
        "old-1": "alpha", "old-2": "alpha", "new-1": "beta"
    }

    # Append 1 session to today's file f2: ONLY f2 is re-parsed; f1 stays cached!
    with real_open(f2, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "session_id": "new-2", "project": "beta", "timestamp": now.strftime("%Y-%m-%dT12:00:00Z")
        }) + "\n")

    parsed_files.clear()
    rows3 = analyze.load_sessions(last_days=7)
    assert parsed_files == [str(f2)]
    assert {r["session_id"] for r in rows3} == {"old-1", "old-2", "new-1", "new-2"}
    assert {r["session_id"]: r["project"] for r in rows3}["old-1"] == "alpha"


def test_analyze_and_dashboard_data_law9_dynamic_clanker_data(tmp_path, monkeypatch):
    """Changing CLANKER_DATA at runtime immediately switches stores without re-import."""
    dir_a = tmp_path / "store_a"
    dir_b = tmp_path / "store_b"
    sa = dir_a / "raw" / "sessions"
    sb = dir_b / "raw" / "sessions"
    sa.mkdir(parents=True)
    sb.mkdir(parents=True)
    now = datetime.now(timezone.utc)
    _write_day(sa, now, [{"session_id": "only-a", "project": "proj-a", "timestamp": now.strftime("%Y-%m-%dT01:00:00Z")}])
    _write_day(sb, now, [{"session_id": "only-b", "project": "proj-b", "timestamp": now.strftime("%Y-%m-%dT02:00:00Z")}])

    monkeypatch.setenv("CLANKER_DATA", str(dir_a))
    assert analyze._data_dir() == str(dir_a)
    assert dashboard_data._data_dir() == str(dir_a)
    assert [r["session_id"] for r in analyze.load_sessions(last_days=7)] == ["only-a"]

    monkeypatch.setenv("CLANKER_DATA", str(dir_b))
    assert analyze._data_dir() == str(dir_b)
    assert dashboard_data._data_dir() == str(dir_b)
    assert [r["session_id"] for r in analyze.load_sessions(last_days=7)] == ["only-b"]
