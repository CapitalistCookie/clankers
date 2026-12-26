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


# At import, before the test modules: some libraries read a path when they are imported, and
# pytest imports all test modules before the first fixture runs (2026-12-24: every run wrote
# the live /data/clanker/.last_new_session, lib/newsession.py).

# One temp folder for the whole run, removed at its end. Tests that call mkdtemp left more than
# ten thousand folders in /tmp (2026-12-24), and a hook that lists /tmp pays for each of them.
# The workers of pytest-xdist inherit it; pytest's own tmp_path folders stay where they were.
if "PYTEST_XDIST_WORKER" not in os.environ:
    os.environ.setdefault("PYTEST_DEBUG_TEMPROOT", tempfile.gettempdir())
    _TMP = tempfile.TemporaryDirectory(prefix="clk-", ignore_cleanup_errors=True)
    os.environ["TMPDIR"] = tempfile.tempdir = _TMP.name
_DATA = tempfile.TemporaryDirectory(prefix="clanker-test-data-")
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
    # 2026-09-07: the dashboard reads Claude Code's session registry (~/.claude/sessions)
    # for session state — an empty dir, so no test ever reads the live fleet's records.
    "claude-sessions",
    "git-template/hooks",
    "tmp-root",
):
    os.makedirs(os.path.join(_DATA.name, sub))
os.environ.update(
    CLANKER_DATA=_DATA.name,
    # 2026-12-25: session-start.sh starts the sweep of the sessions' temp folders: not in the real /tmp.
    CLANKER_TMP_ROOT=os.path.join(_DATA.name, "tmp-root"),
    CLANKER_CLAUDE_SESSIONS_DIR=os.path.join(_DATA.name, "claude-sessions"),
    # 2026-10-29: the registry spans every account slot, and the slots come
    # from the box accounts command (claude-acct). Single-slot mode here, so
    # no test reads a live slot; tests that need slots set a fake command.
    CLANKER_ACCOUNTS_CMD="none",
    # 2026-12-24: the usage figures of running sessions live in ~/.cache/clanker.
    CLANKER_USAGE_DIR=os.path.join(_DATA.name, "usage"),
    CLANKER_LIMITS_DIR=os.path.join(_DATA.name, "usage", "limits"),
    # 2026-12-24: a commit in a test's repository ran the user's own git hooks
    # (init.templateDir). With localci that is a whole detached ci/full.sh, which still wrote
    # to the directory when the test removed it ("Directory not empty").
    GIT_TEMPLATE_DIR=os.path.join(_DATA.name, "git-template"),
)
os.environ.pop("CLANKER_NTFY_METRICS_URL", None)


@pytest.fixture(scope="session", autouse=True)
def _isolated_clanker_data():
    yield _DATA.name
    _DATA.cleanup()
