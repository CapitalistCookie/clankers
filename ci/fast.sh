#!/usr/bin/env bash
# FAST gate — runs on pre-push (must stay green + under ~60s). The hermetic test
# suites cover the subsystems with no external dependencies.
set -euo pipefail
# Some tests shell out to git (the orch worktree suite runs `git worktree add`
# in its own temp repos). When CI runs from a git hook, git has exported
# GIT_DIR / GIT_INDEX_FILE / … into the environment — a relative GIT_DIR then
# resolves to THIS repo's .git and hijacks those child git calls. Scrub them so
# every test starts in a clean git environment.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_PREFIX GIT_OBJECT_DIRECTORY GIT_COMMON_DIR GIT_NAMESPACE
cd "$(git rev-parse --show-toplevel)"
echo "[ci/fast] hermetic test suites…"
# 8 workers (pytest-xdist); the last tests are shared out again (worksteal), so that no worker
# is left alone with the long ones. Every test isolates its own tmp data, so the result does not
# depend on the order.
# Only the plugins that the suite uses: pytest loads every plugin that is installed on the
# machine, in each worker (here dash with all of IPython, hydra, hypothesis: 2.5 s of CPU each).
# pytest-randomly shuffles the tests where it is installed, as before.
export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
PLUGINS=(-p xdist)
python3 -c 'import importlib.util as u, sys; sys.exit(u.find_spec("pytest_randomly") is None)' && PLUGINS+=(-p randomly)
python3 -m pytest tests/ -q -n 8 --dist=worksteal "${PLUGINS[@]}"
echo "[ci/fast] all green"
