# hooks/harness: the distributed global hooks (MANIFEST)

This directory is the distribution source for the generic global hooks of Claude Code.
`clanker sync --apply` copies each top-level file in this directory to `~/.claude/hooks/<name>`.
It does not copy this manifest or the `tests/` directory.
Edit the files here. Do not edit the installed copies.

On 2026-09-24, the operator rewired the installed hooks. After that rewire, each file in this
directory became byte-identical to its installed copy. `clanker sync --check` compares the two
copies by SHA-256. `clanker sync --apply` does not overwrite an installed copy that someone edited
by hand. It stops and tells you to use `--force`.

> The literals in this manifest are masked (`/home/<user>`, `192.168.x.x`), so that this file
> stays clean under the publint grep.

## Rules for code in this directory

- A code file must not contain an operator home path, a namespace slug, a LAN address, or an
  operator ID. `ci/publint.sh` enforces this rule.
- A gate reads operator values from the environment. The Bash dispatcher sources
  `~/.claude/harness.env` and exports the values to its gates.
- A global hook must not read `~/.claude/research.env`. That file also holds API keys for
  third-party services.
- Each hook has the hook-error block (see "Hook errors" in `README.md`). A swallowed failure
  adds a line to the hook-error log. `tests/test_hook_errors.py` fails when a block differs from
  the other blocks, or when a hook has no block.

## Distributed files

| File | Installed wiring | Purpose |
|---|---|---|
| `README.md` | none (document) | The layout of the global hooks and the hook contract. |
| `pretooluse-bash-dispatch.sh` | PreToolUse `Bash`, timeout 60 s | Runs the generic Bash gates. See the gate table. |
| `gpu-vm-guard.py` | dispatcher gate 2 | Deny or advice for commands to the GPU host. Inert when `GPU_HOST` is empty, except for `gpu-train`. |
| `pre-commit-verification.sh` | dispatcher gate 3 | Advice before a commit, only in a repo that the clanker registry lists with the archetype `research`. |
| `ssh-tunnel-port-guard.py` | dispatcher gate 4 | Deny for a local forward to a port that is in use. |
| `tmux-server-guard.py` | dispatcher gate 5 | Deny for a command that would kill the box's tmux server or all its sessions: `tmux kill-server` / `kill-session -a` without a private `-S`/`-L` socket (TMUX_TMPDIR does not count: $TMUX wins), `pkill`/`killall`/`kill $(pgrep …)` of tmux, `systemctl stop` of a tmux unit. Incident 2026-11-20. `--check '<command>'` prints the verdict. Tests: `tests/test_tmux_server_guard.py` in the repo root. |
| `daemon-shell-guard.py` | dispatcher gate 7 | Deny for launching a standing dev server or port forwarder (`vite`, `next dev`, `uvicorn`, `gunicorn`, `python3 -m http.server`, `socat`, `tailscale serve/funnel`, `ssh -N/-L/-R`) as a raw background shell instead of `systemd-run --user`. Ephemeral test commands with `trap ... EXIT` or `kill` pass. `--selftest` runs built-in checks. Tests: `tests/test_daemon_shell_guard.py`. |
| `context-gauge.sh` | PostToolUse `*`, timeout 10 s | The fast wrapper of the context gauge. It needs `context-gauge.py` in the same directory. It also gives a session its notices: see `session-notice.py`. |
| `session-notice.py` | none (dependency) | `context-gauge.sh` runs it when the notices in `$CLANKER_DATA/notices` changed. It gives each session, and each of its subagents, the text of a notice one time. Tests: `tests/test_session_notice.py` in the repo root. |
| `iron-law-check.sh` | Stop, `asyncRewake`, timeout 30 s | Blocks a success claim that has no evidence token, a single-axis Pareto claim, or a buried operator question / ghost wait. It has a `--selftest`. |
| `pareto-gate.py` | none (dependency) | Global rule 35. `iron-law-check.sh` runs it on the final answer, and `subagent-delivery-gate.py` loads it for briefs: a gain or an order to tune must name speed, quality and space. The Antigravity CLI runs the same file, see "Antigravity hosts". Tests: `tests/test_pareto_gate.py`. |
| `turn-structure-gate.py` | none (dependency) | `iron-law-check.sh` runs it on Stop (both Claude Code and Antigravity): nudges once per turn when an earlier direct operator question is buried outside the closing 4 lines without `NEEDS-YOU:`, or when closing lines promise an autonomous callback/`NEXT:` with 0 background launches. `--selftest` runs built-in checks. Tests: `tests/test_turn_structure_gate.py`. |
| `last-assistant-msg.py` | none (dependency) | `iron-law-check.sh` uses it to read the last assistant message. |
| `closure-claim-verifier.sh` | PostToolUse `Bash`, `if: Bash(git commit *)` | Warns when a commit claims a closure but shows no integration-test evidence. |
| `post-build-review-reminder.sh` | PostToolUse `Bash`, `if: Bash(git *)` | Asks for comments and concerns after `git commit` or `git push`. |
| `governance-gates-autorun.sh` | PostToolUse `Edit\|Write`, timeout 150 s | Runs the gates of a research spec directory after an edit to one of its registry files. |
| `task-payload-gate.py` | PreToolUse `TaskCreate\|TaskUpdate`, timeout 30 s | Limits the size of the task registry. |
| `watch-gate.py` | PreToolUse `Monitor\|CronCreate`, timeout 10 s | Global rule 25, the orchestrator wake economy. It has a `--selftest` (runs `tests/test_watch_gate.py`). |
| `rm-prompt-gate.py` | PermissionRequest `Bash`, timeout 10 s | Answers "deny" when Claude Code is about to ask about an `rm` or `rmdir`, and tells the agent to move the files to trash with literal paths. A background subagent otherwise waits on that dialog with no time limit. It never answers "allow". Tests: `tests/test_rm_prompt_gate.py` in the repo root. |
| `teammate-idle-record.py` | TeammateIdle, timeout 10 s | Global rule 30. Records each idle teammate (done when its final line starts with `AGENT-DONE` or `AGENT-HANDED-OFF`) in `$CLANKER_DATA/raw/idle-gate/<team>/<name>.json`. Always exits 0. Tests: `tests/test_idle_gate.py` in the repo root. |
| `idle-agent-gate.py` | Stop, timeout 5 s (not async) | Global rule 30. Blocks the lead's stop once per idle period while a listed teammate is done or idle over `IDLE_GATE_MINUTES` (30), and names it for TaskStop. `IDLE_GATE_OFF=1` turns it off. |
| `subagent-delivery-gate.py` | PreToolUse `Agent`, timeout 10 s | Global rule 30. Blocks a dispatch without a report contract: with agent teams on (`CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS` truthy), SendMessage to `main` and the final message; with teams off, a "final message" line. `NO-REPORT-NEEDED` opts out. Vendored 2026-11-18. Tests: `tests/test_delivery_gate.py` in the repo root. Also global rule 34: blocks a brief that orders licence or legal research, unless it has `OPERATOR-ASKED: "<their words>"`. agy runs the same file before `invoke_subagent`, for rule 34 only (`clanker sync --host <name>`, `lib/agy_setup.py`). |
| `agent-message-gate.py` | PreToolUse `SendMessage`, timeout 10 s | Global rule 30. Subagents and teammates only (payload `agent_id`): blocks a send to a teammate that is no longer a team member (a message revives its whole context); `CLANKER_AGENT_MESSAGES=lead-only` blocks every send but to main/team-lead/the lead. Fails open. Tests: `tests/test_agent_message_gate.py` in the repo root. |

## Other files that sync manages

| Source in this repo | Installed as | Label in `sync --check` |
|---|---|---|
| `hooks/context-gauge.py` | `~/.claude/hooks/context-gauge.py` | `gauge` |
| `hooks/session-start.sh`, `hooks/session-end.sh`, `hooks/session-temp.py`, `hooks/skill-tracker.sh`, `hooks/subagent-tier-gate.py` | `~/.claude/hooks/clanker-dist/<name>` | `repo-run` |

`lib/synccmd.py` holds the lists that sync uses. Sync does not copy `lib/`, so a hook
must not import the repo's `lib` modules. A test in `tests/test_synccmd.py` enforces this rule.

## Bash dispatcher gates

| Order | Gate | Budget (s) | In this directory |
|---|---|---|---|
| 1 | `check-compute.sh` | 5 | No. It holds operator-specific content. |
| 2 | `gpu-vm-guard.py` | 15 | Yes |
| 3 | `pre-commit-verification.sh` | 5 | Yes |
| 4 | `ssh-tunnel-port-guard.py` | 10 | Yes |
| 5 | `tmux-server-guard.py` | 10 | Yes |
| 6 | the script that `COPY_GUARD` in `harness.env` names | 5 | No. It is a script of the operator. |
| 7 | `daemon-shell-guard.py` | 5 | Yes |

CAUTION: Install the dispatcher together with its four Python gates. The dispatcher starts a
Python gate with `python3 <path>`. If the file is missing, `python3` exits with code 2, and the
dispatcher blocks the command. If a Bash gate is missing, `bash` exits with code 127, and the
dispatcher skips that gate. If the file of gate 6 is missing, the dispatcher skips gate 6.

## Antigravity hosts

`clanker sync --host <name>` copies hooks to the host of an Antigravity CLI (agy), in `~/.gemini/config/clanker/`. The list is
`HOOK_FILES` in `lib/agy_setup.py`. `hooks/agy-hook.py` is the adapter: it gives agy's payload to these files and changes
their answer into agy's. There is no second copy of a rule. `docs/ANTIGRAVITY.md` ("Sync") describes the install.

- The adapter sets `CLANKER_HOOKS_DIR`, `CLANKER_DATA`, `CLANKER_HARNESS_ENV`, `CLANKER_REGISTRY` and `CLANKER_HOOK_LOG`. A hook that
  reads one of these places must use the variable.
- With `CLANKER_HOOKS_DIR` set, the dispatcher skips a gate that is not installed. The caution above does not apply there.
- `watch-gate.py` gets agy's `schedule` as `CronCreate`. The adapter puts `schedule` and `DurationSeconds` in its text: when you
  change the words `CronCreate` or `recurring: false` there, change the adapter too.
- `subagent-tier-gate.py` gets agy's `invoke_subagent`. When it refuses, the adapter lets the call run and gives the agent a note.
- `gpu-vm-guard.py` goes only to a host that has the program `gpu-train`. `check-compute.sh` goes to no host.
- After a change of one of these files, run `tests/test_agy_hook.py`, and tell the operator to run `clanker sync --host <name>`.

## Tests

`tests/test_context_gauge.sh` is the selftest of the context gauge. Sync does not copy it. The
installed copy is `~/.claude/hooks/tests/test_context_gauge.sh`. The two copies differ in one line
only: this copy finds the hooks directory from its own path.

To test the repo copies of the gauge:

1. Copy `context-gauge.sh`, `../context-gauge.py`, and `tests/test_context_gauge.sh` into one
   scratch directory. Keep `tests/` as a subdirectory.
2. Run `bash <scratch>/context-gauge.sh --selftest`.
3. Make sure that the output is `context-gauge selftest: 16/16 PASS`.

## Installed hooks that clanker does not manage

These files are in `~/.claude/hooks/`, but not in this directory.

| File | Wired in `~/.claude/settings.json` | Reason |
|---|---|---|
| `check-compute.sh` | Yes, as dispatcher gate 1 | It names an operator path and private hosts. A generic copy needs a new design. |
| `tests/test_pretooluse_dispatch.sh` | not a hook | The parity test of the dispatcher. It contains operator paths and addresses. |
| `tests/test_context_gauge.sh` | not a hook | The installed copy of `tests/test_context_gauge.sh` in this directory. See "Tests". |
| `tests/test_watch_gate.py` | not a hook | The selftest of `watch-gate.py`. The source is `tests/test_watch_gate.py` in this directory. Sync does not copy it, so copy it by hand after a change (`cp -p`). `watch-gate.py --selftest` runs it. |
| `tests/test_task_payload_gate.py`, `tests/pytest.ini`, `tests/conftest.py` | not a hook | The pytest suite of `task-payload-gate.py` (`~/.claude` dc36824). `conftest.py` points `CLANKER_DATA` at a temporary directory, so that the suite writes no row to the live hook-error log (`~/.claude` 454b12f). |

The nine project hooks below left `~/.claude/hooks/` on 2026-09-24. Their repos keep them now.

| Files | Now in | Commit |
|---|---|---|
| `branded-pdf-guard.sh`, `data-flow-map-check.sh`, `post-deploy-screenshot.sh`, `reducer-design-check.sh` | `.claude/hooks/` of the eigenstate repo | c0d5c23 |
| `research-optimization-check.sh`, `research-rule-guards.sh`, `research-rule9-ast.py` | `.claude/hooks/` of the eigenstateresearch repo | 4387924 |
| `pwb-post-resolution-real-sim.sh`, `pwb-sessionend-compile.sh` | `clanker_hooks/` of the polymarket repo. Its SessionEnd runs them from there, so the two symlinks are gone. | 8d34bf4 |

## Files removed on 2026-09-24

The rewire of 2026-09-24 moved or retired these files. `git rm` removed them from this directory,
so git history keeps each file. To read a removed file:

1. Find the commit: `git log --diff-filter=D --oneline -- hooks/harness/<name>`.
2. Show the file: `git show <commit>^:hooks/harness/<name>`.

| File | Result of the rewire |
|---|---|
| `check-git-target.sh`, `deploy-gate.sh`, `backfill-safety.sh` | Moved to the project hooks of the eigenstate repo. |
| `memory-lint.sh` | Retired. Auto-memory is off since 2026-08-08. |
| `pattern-promoter-daily.sh` | Retired. No model read its output. |
| `retro-prompt.sh`, `scope-calibration.sh` | Retired. The Stop entry uses `asyncRewake`, so the model never saw their exit-0 advice. |
| `stop-dispatch.sh`, `STOP-DISPATCH-WIRING.json` | Retired. The Stop entry runs `iron-law-check.sh` directly. |

The same change removed four repo-run hooks from `hooks/`. The rewire had already removed their
wiring. The operator's archive keeps the installed copies.

| File | Reason |
|---|---|
| `agent-resume-surface.sh` | Its queue file is empty since 2026-07-22. |
| `subagent-resume-detect.py` | It read `transcript_path`, which is the transcript of the parent session. Thus it exited on each event and did nothing. |
| `prompt-check.sh` | It read `.user_prompt`, but the field in the payload is `prompt`. |
| `status-stale-nudge.sh` | Its `systemMessage` never gets to the model. |
