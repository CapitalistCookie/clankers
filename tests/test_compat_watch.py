"""Tests for lib/compat_watch.py (5-surface passive contract validator + CLI canary)
and `clanker doctor --compat [--json]`."""

import json
import os
import stat
import subprocess
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))

import alerts        # noqa: E402
import compat_watch  # noqa: E402
import synccmd       # noqa: E402


def _make_cli_shim(path, version_out, help_out, v_rc=0, h_rc=0):
    path.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "${1:-}" = "--version" ]; then\n'
        f"  printf '%s\\n' {version_out!r}\n"
        f"  exit {v_rc}\n"
        "fi\n"
        'if [ "${1:-}" = "--help" ]; then\n'
        f"  printf '%s\\n' {help_out!r}\n"
        f"  exit {h_rc}\n"
        "fi\n"
        "exit 0\n"
    )
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


@pytest.fixture
def cenv(tmp_path, monkeypatch):
    data = tmp_path / "data"
    claude_dir = tmp_path / "claude"
    (claude_dir / "hooks").mkdir(parents=True)
    monkeypatch.setenv("CLANKER_DATA", str(data))
    monkeypatch.setenv("CLANKER_CLAUDE_DIR", str(claude_dir))
    monkeypatch.delenv("CLANKER_NTFY_TOPIC", raising=False)
    monkeypatch.delenv("CLANKER_NTFY_OPS_TOPIC", raising=False)
    monkeypatch.delenv("CLANKER_AGY_STATE_DIR", raising=False)
    monkeypatch.delenv("CLANKER_CLAUDE_BIN", raising=False)
    monkeypatch.delenv("CLANKER_AGY_BIN", raising=False)
    return tmp_path


def test_surface1_cc_registry_contract(cenv):
    ok_res = compat_watch.check_cc_registry([
        {"sessionId": "s1", "cwd": "/tmp/a", "status": "idle"},
        {"sessionId": "s2", "cwd": "/tmp/b", "status": "busy"},
        {"sessionId": "s3", "cwd": "/tmp/c", "status": "shell"},
        {"sessionId": "s4", "cwd": "/tmp/d", "status": "waiting"},
    ])
    assert ok_res["ok"] is True and ok_res["checked"] == 4

    bad_status = compat_watch.check_cc_registry([
        {"sessionId": "s1", "cwd": "/tmp/a", "status": "delegating_v9"},
    ])
    assert bad_status["ok"] is False
    assert "delegating_v9" in bad_status["failures"][0]["reason"]
    assert "lib/claude_registry.py" in bad_status["failures"][0]["module"]

    missing_keys = compat_watch.check_cc_registry([
        {"status": "idle"},
    ])
    assert missing_keys["ok"] is False
    assert "sessionId, cwd" in missing_keys["failures"][0]["reason"]


def test_surface2_agy_state_contract(cenv):
    ok_reads = [
        {
            "host": {"name": "box1"},
            "error": None,
            "states": {
                "c1": {"conversation_id": "c1", "agent_state": "reviewing", "context_window": {"used": 100}},
                "c2": {"conversation_id": "c2", "agent_state": "tool_use", "context_window": {"used": 200}},
                "boot": {"agent_state": "initializing"},
            },
        }
    ]
    res = compat_watch.check_agy_state(ok_reads)
    assert res["ok"] is True and res["checked"] == 3

    bad_state = compat_watch.check_agy_state([
        {"conversation_id": "c1", "agent_state": "quantum_pause", "context_window": {}},
    ])
    assert bad_state["ok"] is False
    assert "quantum_pause" in bad_state["failures"][0]["reason"]

    no_ctx = compat_watch.check_agy_state([
        {"conversation_id": "c1", "agent_state": "working"},
    ])
    assert no_ctx["ok"] is False
    assert "context_window" in no_ctx["failures"][0]["reason"]

    # Wrapped agy.read_all() / ~/.cache/agy-state/*.json envelopes unwrap `state`
    wrapped_ok = compat_watch.check_agy_state([
        {
            "host": {"name": "box1"},
            "error": None,
            "states": [
                {"pane": "%10", "at": 1700000000, "state": {"conversation_id": "c3", "agent_state": "idle", "context_window": {"used": 50}}},
            ],
        }
    ])
    assert wrapped_ok["ok"] is True and wrapped_ok["checked"] == 1

    wrapped_bad = compat_watch.check_agy_state([
        {"pane": "%11", "at": 1700000000, "state": {"conversation_id": "c4", "agent_state": "working"}},
    ])
    assert wrapped_bad["ok"] is False
    assert "context_window" in wrapped_bad["failures"][0]["reason"]


def test_surface3_transcript_schema_and_liveness(cenv):
    now = 1_800_000_000.0
    cc_tp = cenv / "cc.jsonl"
    # Exceed 64 KB so bounded tail seek mid-line is exercised too
    filler = json.dumps({"type": "progress", "pad": "x" * 400}) + "\n"
    cc_tp.write_text(
        filler * 200
        + json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n"
        + json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}}) + "\n"
    )
    os.utime(cc_tp, (now - 120, now - 120))  # modified 2m ago (active <= 10m)

    agy_tp = cenv / "agy.jsonl"
    agy_tp.write_text(
        json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "hi"}) + "\n"
        + json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "source": "MODEL", "content": "done"}) + "\n"
    )
    os.utime(agy_tp, (now - 60, now - 60))

    # Fresh state timestamps -> pass
    ok = compat_watch.check_transcript_schema(
        now=now,
        transcripts=[
            {"kind": "cc", "path": str(cc_tp), "state_ts": now - 90, "label": "demo-cc"},
            {"kind": "agy", "path": str(agy_tp), "state_ts": now - 90, "label": "demo-agy"},
        ],
    )
    assert ok["ok"] is True and ok["checked"] == 2

    # Active transcript (2m old) + stale state (> 30m old = 2400s) -> fail liveness
    stale = compat_watch.check_transcript_schema(
        now=now,
        transcripts=[{"kind": "agy", "path": str(agy_tp), "state_ts": now - 2400, "label": "demo-agy"}],
    )
    assert stale["ok"] is False
    assert "stale" in stale["failures"][0]["reason"]

    # Continuously busy/shell cc session does not rewrite <pid>.json mid-turn -> allowed
    busy_ok = compat_watch.check_transcript_schema(
        now=now,
        cc_records=[{"sessionId": "s-busy", "status": "busy", "transcript_path": str(cc_tp), "updated_at": now - 7200}],
    )
    assert busy_ok["ok"] is True and busy_ok["checked"] == 1

    idle_stale = compat_watch.check_transcript_schema(
        now=now,
        cc_records=[{"sessionId": "s-idle", "status": "idle", "transcript_path": str(cc_tp), "updated_at": now - 7200}],
    )
    assert idle_stale["ok"] is False and "stale" in idle_stale["failures"][0]["reason"]

    # Idle session whose file mtime bumped from timeless metadata (ai-title/atis-latch) while last turn is old -> pass
    meta_tp = cenv / "cc_meta.jsonl"
    meta_tp.write_text(
        json.dumps({"type": "assistant", "timestamp": compat_watch._iso_utc(now - 86400), "message": {"role": "assistant", "content": "done"}}) + "\n"
        + json.dumps({"type": "ai-title", "aiTitle": "Old session"}) + "\n"
        + json.dumps({"type": "atis-latch", "atis": ""}) + "\n"
    )
    os.utime(meta_tp, (now - 30, now - 30))
    meta_ok = compat_watch.check_transcript_schema(
        now=now,
        cc_records=[{"sessionId": "s-meta", "status": "idle", "transcript_path": str(meta_tp), "updated_at": now - 86400}],
    )
    assert meta_ok["ok"] is True and meta_ok["checked"] == 1

    # Unknown record type -> fail
    bad_type = cenv / "bad_type.jsonl"
    bad_type.write_text(json.dumps({"type": "mystery_turn_v5"}) + "\n")
    res_type = compat_watch.check_transcript_schema(
        now=now, transcripts=[{"kind": "cc", "path": str(bad_type)}],
    )
    assert res_type["ok"] is False
    assert "mystery_turn_v5" in res_type["failures"][0]["reason"]

    # Corrupt JSONL -> fail
    corrupt = cenv / "corrupt.jsonl"
    corrupt.write_text("{not valid json\n")
    os.utime(corrupt, (now - 30, now - 30))
    res_corrupt = compat_watch.check_transcript_schema(
        now=now, transcripts=[{"kind": "cc", "path": str(corrupt)}],
    )
    assert res_corrupt["ok"] is False
    assert "unparseable JSONL" in res_corrupt["failures"][0]["reason"]


def test_surface4_ntfy_transport(cenv, monkeypatch):
    # Unconfigured -> skipped
    r0 = compat_watch.check_ntfy_transport()
    assert r0["ok"] is True and r0["skipped"] is True

    monkeypatch.setenv("CLANKER_NTFY_TOPIC", "fleet-sess")
    monkeypatch.setenv("CLANKER_NTFY_SERVER", "http://127.0.0.1:2586")
    monkeypatch.setenv("CLANKER_NTFY_TOKEN", "tok-123")
    seen_headers = []

    def ok_get(url, headers, timeout):
        seen_headers.append((url, headers))
        if url.endswith("/v1/health"):
            return 200, '{"healthy": true}'
        if url.endswith("/v1/config"):
            return 200, '{"web_push_public_key": "BEl62i..."}'
        raise AssertionError(url)

    r1 = compat_watch.check_ntfy_transport(http_get=ok_get)
    assert r1["ok"] is True and r1["details"]["web_push_enabled"] is True
    assert all(h.get("Authorization") == "Bearer tok-123" for _u, h in seen_headers)

    def bad_get(url, headers, timeout):
        if url.endswith("/v1/health"):
            return 200, '{"healthy": false}'
        return 500, "err"

    r2 = compat_watch.check_ntfy_transport(http_get=bad_get)
    assert r2["ok"] is False and len(r2["failures"]) == 2


def test_surface5_hook_sync(cenv):
    claude_dir = str(cenv / "claude")
    # Unmanaged -> skipped
    r0 = compat_watch.check_hook_sync(claude_dir=claude_dir)
    assert r0["ok"] is True and r0["skipped"] is True

    # Build minimal fake repo and sync --apply -> parity
    fake_repo = cenv / "repo"
    (fake_repo / "hooks" / "harness").mkdir(parents=True)
    for n in synccmd.REPO_RUN:
        (fake_repo / "hooks" / n).write_text("#!/bin/bash\nexit 0\n")
    (fake_repo / "hooks" / "context-gauge.py").write_text("pass\n")
    (fake_repo / "hooks" / "harness" / "g.sh").write_text("#!/bin/bash\nexit 0\n")
    assert synccmd.apply(str(fake_repo), claude_dir) == 0

    r1 = compat_watch.check_hook_sync(claude_dir=claude_dir, repo_root=str(fake_repo))
    assert r1["ok"] is True and r1["skipped"] is False

    # Drift an installed file -> fails
    (cenv / "claude" / "hooks" / "g.sh").write_text("#!/bin/bash\necho drifted\n")
    r2 = compat_watch.check_hook_sync(claude_dir=claude_dir, repo_root=str(fake_repo))
    assert r2["ok"] is False
    assert "hook sync drift" in r2["failures"][0]["reason"]


def test_version_bump_report_alert_dedup_and_autodismiss(cenv, monkeypatch):
    monkeypatch.setenv("CLANKER_BASE_URL", "https://clanker.example.test")
    monkeypatch.setenv("CLANKER_NTFY_OPS_TOPIC", "ops-alerts")

    bindir = cenv / "bin"
    bindir.mkdir(exist_ok=True)
    cbin = bindir / "claude"
    abin = bindir / "agy"
    _make_cli_shim(cbin, "2.1.322 (Claude Code)", "Usage: claude --dangerously-skip-permissions")
    _make_cli_shim(abin, "agy 1.6.3", "Usage: agy --dangerously-skip-permissions --settings FILE")

    pings = []
    rec_notify = lambda *a, **kw: (pings.append((a, kw)) or True)

    # 1. Clean baseline run records versions
    t0 = 1_800_000_000.0
    res1 = compat_watch.check(
        now=t0, active=True,
        cc_records=[{"sessionId": "s1", "cwd": "/tmp", "status": "idle"}],
        agy_reads=[{"conversation_id": "c1", "agent_state": "idle", "context_window": {"used": 10}}],
        http_get=lambda u, h, t: (200, '{"healthy": true}' if "health" in u else '{"web_push_public_key": "k"}'),
        claude_bin=str(cbin), agy_bin=str(abin), agy_hosts={},
        notify=rec_notify,
    )
    assert res1["ok"] is True and pings == []
    st = json.loads(open(compat_watch.state_path()).read())
    assert st["binaries"]["claude"]["version"] == "2.1.322 (Claude Code)"
    assert st["binaries"]["agy:local"]["version"] == "agy 1.6.3"

    # 2. Upgrade agy to 2.0.0 dropping `--settings` AND introduce new cc status
    _make_cli_shim(abin, "agy 2.0.0", "Usage: agy --dangerously-skip-permissions")
    os.utime(abin, (t0 + 60, t0 + 60))

    res2 = compat_watch.check(
        now=t0 + 60, active=False,
        cc_records=[{"sessionId": "s1", "cwd": "/tmp", "status": "brand_new_state"}],
        agy_reads=[],
        http_get=lambda u, h, t: (200, '{"healthy": true}' if "health" in u else "{}"),
        claude_bin=str(cbin), agy_bin=str(abin), agy_hosts={},
        notify=rec_notify,
    )
    assert res2["ok"] is False
    assert "agy: agy 1.6.3 -> agy 2.0.0" in res2["version_changes"]
    assert res2["report_path"] == compat_watch.report_path()
    report_md = open(res2["report_path"]).read()
    assert "agy: agy 1.6.3 -> agy 2.0.0" in report_md
    assert "--settings" in report_md
    assert "brand_new_state" in report_md
    assert "lib/claude_registry.py" in report_md

    # Critical alert created & ops ping sent ONCE with click link to #s=clanker-cc
    alert_file = cenv / "data" / "alerts" / "compat-break.json"
    assert alert_file.is_file()
    alert_doc = json.loads(alert_file.read_text())
    assert alert_doc["severity"] == "critical"
    assert len(pings) == 1
    assert pings[0][1]["topic_kind"] == "ops"
    assert pings[0][1]["priority"] == "max"
    assert pings[0][1]["click"] == "https://clanker.example.test/#s=clanker-cc"

    # 3. Repeated check with identical break signature -> NO duplicate ping
    res3 = compat_watch.check(
        now=t0 + 120, active=False,
        cc_records=[{"sessionId": "s1", "cwd": "/tmp", "status": "brand_new_state"}],
        agy_reads=[],
        http_get=lambda u, h, t: (200, '{"healthy": true}' if "health" in u else "{}"),
        claude_bin=str(cbin), agy_bin=str(abin), agy_hosts={},
        notify=rec_notify,
    )
    assert res3["ok"] is False and len(pings) == 1

    # 4. Fix both breaks -> auto-dismisses compat-break alert and resets sig
    _make_cli_shim(abin, "agy 2.0.1", "Usage: agy --dangerously-skip-permissions --settings FILE")
    os.utime(abin, (t0 + 180, t0 + 180))
    res4 = compat_watch.check(
        now=t0 + 180, active=False,
        cc_records=[{"sessionId": "s1", "cwd": "/tmp", "status": "idle"}],
        agy_reads=[],
        http_get=lambda u, h, t: (200, '{"healthy": true}' if "health" in u else "{}"),
        claude_bin=str(cbin), agy_bin=str(abin), agy_hosts={},
        notify=rec_notify,
    )
    assert res4["ok"] is True
    assert not alert_file.exists()


def test_clanker_doctor_compat_cli(cenv):
    bindir = cenv / "bin"
    bindir.mkdir(exist_ok=True)
    cbin = bindir / "claude"
    _make_cli_shim(cbin, "2.1.322", "Usage: claude --dangerously-skip-permissions")
    env = dict(
        os.environ,
        CLANKER_DATA=str(cenv / "data"),
        CLANKER_CLAUDE_DIR=str(cenv / "claude"),
        CLANKER_CLAUDE_BIN=str(cbin),
        CLANKER_REGISTRY=os.path.join(ROOT, "tests", "fixtures", "registry.yaml"),
    )
    env.pop("CLANKER_NTFY_TOPIC", None)
    env.pop("CLANKER_NTFY_OPS_TOPIC", None)

    p_ok = subprocess.run(
        [sys.executable, os.path.join(ROOT, "bin", "clanker"), "doctor", "--compat", "--json"],
        capture_output=True, text=True, env=env, timeout=30,
    )
    assert p_ok.returncode == 0, p_ok.stderr
    doc = json.loads(p_ok.stdout)
    assert doc["ok"] is True

    # Break claude --help flag -> doctor --compat exits 1 (Law 2)
    _make_cli_shim(cbin, "3.0.0", "Usage: claude (flag removed)")
    os.utime(cbin, (time.time() + 5, time.time() + 5))
    p_bad = subprocess.run(
        [sys.executable, os.path.join(ROOT, "bin", "clanker"), "doctor", "--compat"],
        capture_output=True, text=True, env=env, timeout=30,
    )
    assert p_bad.returncode == 1
    assert "--dangerously-skip-permissions" in p_bad.stdout
