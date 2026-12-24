"""Shared test environment: isolate the WHOLE suite from the live /data/clanker store.

2026-07-19: the suite inherited the default CLANKER_DATA, so every pytest run
(pre-push AND post-commit via localci) appended fixture sessions to the
production store — 165 of 338 sessions in one 30-day window were test rows, and
a hardcoded-timestamp fixture grew raw/sessions/2026-04-07.jsonl on every run.
This mirrors the CLANKER_REGISTRY fixture-pinning (2026-07-05) for the data dir.

autouse + os.environ (not monkeypatch): most tests shell out to bin/clanker
with {**os.environ, ...}, and two ingest tests spawn subprocess.run directly —
the env var must be inherited by every child process, not just this one.
"""

import os
import tempfile

import pytest


@pytest.fixture(scope="session", autouse=True)
def _isolated_clanker_data():
    with tempfile.TemporaryDirectory(prefix="clanker-test-data-") as d:
        for sub in (
            "raw/sessions",
            "raw/health",
            "proposals",
            "alerts",
            "reports",
            "audit",
            "wiki",
            "plugins/analyzers",
            "plugins/health-checks",
        ):
            os.makedirs(os.path.join(d, sub), exist_ok=True)
        os.environ["CLANKER_DATA"] = d
        # 2026-09-07: the dashboard reads Claude Code's session registry
        # (~/.claude/sessions) for session state — pin it to an empty dir so no
        # test ever reads the live fleet's records.
        os.makedirs(os.path.join(d, "claude-sessions"), exist_ok=True)
        os.environ["CLANKER_CLAUDE_SESSIONS_DIR"] = os.path.join(d, "claude-sessions")
        # 2026-10-29: the registry spans every account slot, and the slots come
        # from the box accounts command (claude-acct). Single-slot mode here, so
        # no test reads a live slot; tests that need slots set a fake command.
        os.environ["CLANKER_ACCOUNTS_CMD"] = "none"
        # 2026-12-24: the usage figures of running sessions live in ~/.cache/clanker.
        os.environ["CLANKER_USAGE_DIR"] = os.path.join(d, "usage")
        os.environ["CLANKER_LIMITS_DIR"] = os.path.join(d, "usage", "limits")
        yield d
