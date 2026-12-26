# Global Claude Code hooks

This directory holds the global hooks for Claude Code on this machine. Every session runs them. The file `~/.claude/settings.json` wires them.

The last rewire was on 2026-09-24. The record of the retired and moved hooks is in `/data/claude-archive/googleclidev/hooks-retired-20260924/MANIFEST.txt`.

## Layout

A global hook enforces a general rule for all projects. A rule for one project is a project hook, and it goes into that project.

| Scope | Scripts | Wiring |
|---|---|---|
| Global | `~/.claude/hooks/` | `~/.claude/settings.json` |
| Global, managed by clanker | `~/.claude/hooks/clanker-dist/` | `~/.claude/settings.json` |
| Project | `<repo>/.claude/hooks/` | `<repo>/.claude/settings.json` |

Claude Code loads the hooks of a project only for sessions that start in that project. In the command of a project hook, use the path `$CLAUDE_PROJECT_DIR/.claude/hooks/<name>`.

The unit of `timeout` is seconds. A value of 5000 gives the hook 83 minutes, not 5 seconds.

## Global hooks

| Event | Matcher | Filter (`if`) | Script | Timeout (s) | Purpose |
|---|---|---|---|---|---|
| SessionStart | `startup`, `resume`, `clear`, `compact` | none | `clanker-dist/session-start.sh` | 10 | Gives the cold-start brief for the project. Gives the session its temp folder, and starts the clean-up (see "Temp folders"). |
| PreToolUse | `Bash` | none | `pretooluse-bash-dispatch.sh` | 60 | Runs the four generic Bash gates (see the next table). |
| PreToolUse | `Agent` | none | `clanker-dist/subagent-tier-gate.py` | 5 | Blocks an Agent call that has no explicit `model`. |
| PreToolUse | `Agent` | none | `subagent-delivery-gate.py` | 10 | Blocks an Agent call whose prompt has no report contract. The contract depends on agent teams (see "Report contract"). Also blocks a brief that orders licence or legal research (rule 34), and a brief that orders tuning and does not name speed, quality and space (rule 35). |
| PreToolUse | `TaskCreate\|TaskUpdate` | none | `task-payload-gate.py` | 30 | Limits the size of the task registry, because each reminder sends the full registry again. |
| PreToolUse | `Monitor\|CronCreate` | none | `watch-gate.py` | 10 | Enforces global rule 25, the orchestrator wake economy (see the next section). |
| PreToolUse | `SendMessage` | none | `agent-message-gate.py` | 10 | Global rule 30: blocks a subagent's or teammate's send to a stopped teammate; `CLANKER_AGENT_MESSAGES=lead-only` blocks every send but to the lead (see "Agent messages"). |
| PermissionRequest | `Bash` | none | `rm-prompt-gate.py` | 10 | A delete never stops a session: when a dialog about an `rm` or `rmdir` is about to open, the hook denies the command and tells the agent to move the files to trash with literal paths, and to list what is left in its final report. An `rm` that raises no dialog is not affected. |
| PostToolUse | `Bash` | `Bash(git *)` | `post-build-review-reminder.sh` | 5 | After `git commit` or `git push`, asks for comments and concerns. |
| PostToolUse | `Bash` | `Bash(git commit *)` | `closure-claim-verifier.sh` | 10 | Warns when a commit claims a closure but shows no integration-test evidence. |
| PostToolUse | `Skill` | none | `clanker-dist/skill-tracker.sh` | 5 | Records which skills run (telemetry only). |
| PostToolUse | `Edit\|Write` | none | `governance-gates-autorun.sh` | 150 | Runs the gates of a research spec directory after an edit to one of its registry files. |
| PostToolUse | `*` | none | `context-gauge.sh` | 10 | Gives the measured percentage of free context. In a nested run (`CLAUDE_CODE_ENTRYPOINT=sdk-cli`), it stops at once, unless `CLANKER_INJECT_NESTED=1`. It also gives the notices (see "Notices"). |
| Stop | none | none | `iron-law-check.sh` (`asyncRewake`) | 30 | Blocks a success claim that has no evidence token in the recent tool output. Asks for the missing axes when an answer claims a gain (rule 35), and nudges once on buried operator questions or ghost waits (`turn-structure-gate.py`). |
| Stop | none | none | `idle-agent-gate.py` | 5 | Global rule 30: blocks the lead's stop once while a teammate is done or idle over 30 min (see the next section). |
| TeammateIdle | none | none | `teammate-idle-record.py` | 10 | Records each idle teammate for `idle-agent-gate.py`. Always exits 0. |
| SessionEnd | none | none | `clanker-dist/session-end.sh` | 20 | Records the session metrics for clanker. |


## Notices

A notice is a text that a program of this box has for running sessions, for example an order to stop, or a report of high CPU use.
A session gets it at its next tool call, and each of its subagents gets it too, one time for each. An idle session is not woken.

- A sender writes `$CLANKER_DATA/notices/live/ID.json`, and then a new word to `$CLANKER_DATA/notices/version`. The docstring of
  `session-notice.py` gives the fields.
- `context-gauge.sh` compares `version` with the mark of the session in `notices/seen/`. It starts `session-notice.py` only when they differ.
  With no notice, there is no `version` file, and the cost is one failed open.
- A broken notice is skipped, with one line in the hook-error log. A notice never blocks a tool call.
- A nested run (`claude -p`) gets only the level `stop`.
- To switch the notices off: remove `notices/version`.
- A notice that tells a model what to do without its origin is not followed, so the text starts with its origin and with a command that
  checks it.

## Orchestrator wake economy (rule 25)

Global rule 25, from 2026-09-26:

> Orchestrator wake economy — the orchestrator's context is the build's most expensive object; every wake (a watch event, a cron firing, a task notification) re-sends it. Arm ONE single-shot watch for all in-flight work, firing only on a terminal event (a job exited, a report file appeared, a hard threshold crossed) and re-armed only after the event is handled; never a watch that emits state (initial lines, 'running', bands, heartbeats); scheduled wakes are one-shots at the moment something can change (a reset, a deadline), never a polling cadence; batch every action into one turn; a routine event gets no reply beyond the re-arm; the lead's own turns count against the same usage window as the builders.

The incident: a lead session armed five Monitor watches for five jobs and one more watch for usage bands. Each watch sent its first state and each change of state. Each event woke the lead: about twelve wakes in 45 minutes. Each wake sent the full context of the lead again. See `~/.claude/LESSONS.md`, "Rule 25".

`watch-gate.py` enforces the rule:

| Case | Result |
|---|---|
| A Monitor command has an endless loop or follow (`while true`, `tail -f`, `inotifywait -m`, `journalctl -f`, `watch`) and has no `exit` or `break` | Deny |
| A Monitor while an other Monitor of the same session (and subagent) is live | Deny |
| A recurring CronCreate with a gap of less than 30 minutes between two firings | Deny |
| A Monitor command with a state line (`heartbeat`, `echo ... running`) or a `ws` Monitor | Warning (`additionalContext`) |
| A one-shot CronCreate (`recurring: false`) | Allow |

Each allowed Monitor writes a stamp file to `$CLAUDE_SCRATCHPAD_DIR/watch-gate/<key>/`, or to `/var/tmp/claude-<uid>/watch-gate/<key>/` when that variable is not set. The key is the session ID, with `-<agent_id>` for a subagent. A stamp expires after the `timeout_ms` of its Monitor (at most 1,800,000). The hook cannot see a Monitor that stops early. Then clear the stamp: `python3 ~/.claude/hooks/watch-gate.py --reset <key>`, or remove the stamp files, or start the session with `WATCH_GATE_RESET=1`. `WATCH_GATE_OFF=1` turns off the gate.

## Idle-agent gate (rule 30)

An idle teammate wakes on every message sent to it and sends its whole context again. On 2026-11-18 a lead had 26 finished teammates still alive. A hook cannot stop a teammate (`{"continue": false}` from TeammateIdle leaves it listed); only the lead's `TaskStop` can. So two hooks make the lead do it.

1. `teammate-idle-record.py` (TeammateIdle, fired in the lead's process) reads the teammate's last assistant text from `<lead transcript minus .jsonl>/subagents/agent-<agent_id>.jsonl` and writes `$CLANKER_DATA/raw/idle-gate/<team>/<name>.json` = `{idle_at, idle_ts, done, asked: false, ...}`. `done` is true when the final non-empty line starts with `AGENT-DONE` or `AGENT-HANDED-OFF`.
2. `idle-agent-gate.py` (Stop) finds the lead's team in `<CLAUDE_CONFIG_DIR or ~/.claude>/teams/*/config.json` (by `leadSessionId`, else by `teamName` in the lead's teammate sidecars, which covers a resumed lead). For each member still listed with a record not yet asked about, it flags done records at once and others idle over `IDLE_GATE_MINUTES` (30). It sets `asked`, and blocks once: "Stop each with TaskStop <name> now (global rule 30), or say in one line why it stays." A new idle record resets `asked`. It skips a teammate whose transcript changed after it went idle (it is working again), never blocks when `stop_hook_active` is set, and fails open. `IDLE_GATE_OFF=1` turns it off.

## Report contract (rule 30)

`subagent-delivery-gate.py` (PreToolUse `Agent`) reads `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS` from its env, which is the session's merged settings env. Truthy is what Claude Code accepts: `1`, `true`, `yes`, `on` (trimmed, any case).

- Teams on: the prompt must say to deliver the final report via SendMessage to `"main"` AND make it the final message (the 2026-07-28 and 2026-08-01 losses).
- Teams off (operator 2026-11-18): an ordinary background agent's task notification carries its final message, so a SendMessage copy only wakes the lead twice. A line with the words "final message" is enough; the SendMessage contract still passes.
- `NO-REPORT-NEEDED` opts out either way. A project turns teams off with `{"env": {"CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "0"}}` in its `.claude/settings.json`. Tests: `tests/test_delivery_gate.py` in the repo root.

## Agent messages (rule 30)

A message to a stopped or finished agent revives it and re-sends its whole context (2026-11-18 10:21Z: teammate look4 messaged perf, stopped 4 h earlier, and revived its 452k-token context). `agent-message-gate.py` (PreToolUse `SendMessage`) acts only when the payload has `agent_id` (a subagent or teammate); the lead is never gated. Sends to `main`, `team-lead` or the team's lead always pass.

- Always: it blocks a send whose `to` (a name, `name [ref]`, or an agent id such as `aperf-3e90...`) names a teammate of the caller's team that is no longer in the members of `<CLAUDE_CONFIG_DIR or ~/.claude>/teams/<team>/config.json`. A teammate is a name with a sidecar `<lead transcript minus .jsonl>/subagents/agent-a<name>-*.meta.json` (also under the team's first lead session) or an idle-gate record. Other names (another session, a typo) pass. Reason: "<name> is stopped; a message revives it with its whole context. Put the request in your status log or report; the lead routes it (global rule 30)."
- Per project: `{"env": {"CLANKER_AGENT_MESSAGES": "lead-only"}}` in `<repo>/.claude/settings.json` blocks every subagent send except to the lead.
- Payload (captured 2026-11-18, Claude Code 2.1.322): `session_id` and `transcript_path` are the lead's, `agent_id`/`agent_type` the caller's, `tool_input` = `{to, message, summary, type, recipient, recipient_kind: "name"|"main", content}`. The team: `teamName` in the caller's sidecar, else `leadSessionId`, else `session-<sid8>`. Fails open; ~40 ms. Tests: `tests/test_agent_message_gate.py` in the repo root.

## Pareto frontier (rule 35)

`pareto-gate.py` holds both checks. Two hooks that were already wired call it, so sessions that run get it without a restart.

| Case | Result |
|---|---|
| A final answer claims a gain with a number ("3x faster", "cut memory by 40%") and never names speed, quality or space | `iron-law-check.sh` wakes the session one time for each claim, at most 3 times in a session |
| A brief orders tuning ("reduce the latency", "quantize the model") and does not name all three axes | `subagent-delivery-gate.py` denies the dispatch and gives the line to add |
| The answer or the brief names the axis, also as "not measured", or the brief has a `PARETO` line | Pass |

Quoted text is not a claim. Measured on the sessions of three weeks: 8 of 4,250 final answers and 4 of 1,525 briefs.

The Antigravity CLI runs the same file from `~/.gemini/config/hooks.json` (`docs/ANTIGRAVITY.md`).

## Temp folders

Each session has a temp folder of its own: `/tmp/ses-XXXXXXXX`. `session-start.sh` sets `TMPDIR` to it for each command of a Claude Code session. The launch line of `clanker` does this for an `agy` session. Thus the files that a command makes with `mktemp`, `tempfile`, `os.tmpdir()` or a test framework have a known maker.

- `session-temp.py sweep` empties these folders. `session-start.sh` starts it in the background, at most one time in an hour. It removes an entry that no process uses and that nobody read or changed for 24 hours. The limit is 240 hours while a job of that session runs for more than 24 hours.
- The sweep also removes the marker files of these hooks after 72 hours. It does not touch other files in `/tmp`. It writes one line to `raw/health/session-temp.log` when it removed something.
- `iron-law-check.sh` tells a session, one time in a day, when its commands left more than 100 entries. The session must repair the program that leaves them.
- The start brief names the number of worktrees whose branch is merged, when there are 3 or more with a last commit older than 2 days.
- To see what a sweep would remove, use `python3 ~/.claude/hooks/clanker-dist/session-temp.py sweep --dry`.

## Bash dispatcher

The dispatcher reads the payload one time. It starts a gate only when the prefilter of that gate matches the command. Each prefilter is a superset of the trigger in its gate.

| Order | Gate | Budget (s) | Prefilter | Result |
|---|---|---|---|---|
| 1 | `check-compute.sh` | 5 | a `python` or `python3` word | Advice about GPU or local compute, and the RAM law. |
| 2 | `gpu-vm-guard.py` | 15 | `gpu-train`, or the `GPU_HOST` address | Deny for `nohup` on the GPU host, `scp` to `/data`, and `docker stop frigate`. Advice for other commands. |
| 3 | `pre-commit-verification.sh` | 5 | `git`, then `commit` | Advice before a research commit, only in repos that have the registry archetype `research`. |
| 4 | `ssh-tunnel-port-guard.py` | 10 | `ssh` with `-L` or `-D` | Deny for a local forward to a port that is in use. |
| 5 | `tmux-server-guard.py` | 10 | `tmux` | Deny for a command that stops the tmux server of the box or all its sessions. |
| 6 | the script that `COPY_GUARD` names | 5 | `scp`, `sftp` or `rsync` | The answer of that script. Without `COPY_GUARD`, or without its file, there is no gate 6. |
| 7 | `daemon-shell-guard.py` | 5 | `vite`, `next`, `uvicorn`, `gunicorn`, `http.server`, `socat`, `tailscale`, or `ssh -N/-L/-R` + `&` / background flag | Deny for launching a standing dev server or port forwarder as a raw background shell instead of `systemd-run --user`. |

The budgets add up to 55 seconds, and the timeout of the dispatcher is 60 seconds. A gate that exits with code 2 blocks the command. The dispatcher also blocks a payload that is not valid JSON.

The dispatcher reads `GPU_HOST`, `GPU_USER` and `COPY_GUARD` from `~/.claude/harness.env`. `COPY_GUARD` is the full path of a Python script that uses standard modules only. The script gets the hook payload on stdin, and exit code 2 refuses the command. Use it when copies to some machines must go through another tool. Do not read `~/.claude/research.env` in a global hook. That file also holds API keys for third-party services.

## Project hooks that came from this directory

These hooks moved out of this directory on 2026-09-24.

| Repo | Script | Event and filter | Timeout (s) | Purpose |
|---|---|---|---|---|
| eigenstate | `.claude/hooks/check-git-target.sh` | PreToolUse `Bash`, `if: Bash(*git*push*)` | 5 | Blocks a push when unpushed commits change `research/` or `docs/papers/`. |
| eigenstate | `.claude/hooks/deploy-gate.sh` | PreToolUse `Bash`, prefilter in the script | 60 | Blocks `--delete-data`. Runs the deploy pre-flight before `deploy-vm.sh` or `spacetime publish`. |
| eigenstate | `.claude/hooks/backfill-safety.sh` | PreToolUse `Bash`, prefilter in the script | 5 | Gives advice before a backfill script runs without `--limit`. |
| eigenstate | `.claude/hooks/branded-pdf-guard.sh` | PreToolUse `Bash`, prefilter in the script | 5 | Blocks `pandoc`, `weasyprint`, or `wkhtmltopdf` on research content. Use the branded PDF system. |
| eigenstate | `.claude/hooks/reducer-design-check.sh` | PreToolUse `Edit\|Write`, prefilter in the script | 5 | Gives advice when an edit to a reducer adds `.iter()`, more than 3 writes, or `JSON.parse`. |
| eigenstate | `.claude/hooks/data-flow-map-check.sh` | PreToolUse `Edit\|Write`, prefilter in the script | 5 | Gives advice to update `docs/DATA_FLOW_MAP.md` when an edit adds a table. |
| eigenstate | `.claude/hooks/post-deploy-screenshot.sh` | PostToolUse `Bash`, prefilter in the script | 60 | Takes a screenshot of production after `deploy-vm.sh` or `spacetime publish`. |
| eigenstateresearch | `.claude/hooks/research-rule-guards.sh` | PreToolUse `Bash`, prefilter in the script | 5 | Blocks a commit of research code that breaks Rule 8, 9, or 10. Runs `research-rule9-ast.py` from the same directory. |
| eigenstateresearch | `.claude/hooks/research-optimization-check.sh` | PreToolUse `Bash`, prefilter in the script | 5 | Gives advice before a research script with slow loops runs. Reads only `GPU_HOST` and `RESEARCH_ROOT` from `~/.claude/research.env`. |
| polymarket | `clanker_hooks/pwb-pre-commit-bot-change-needs-test.sh` | PreToolUse `Bash`, `if: Bash(*git*commit*)` | 10 | Blocks a commit that changes bot code without a test. |
| polymarket | `.claude/hooks/pwb-risk-surface-review-required.sh` | PreToolUse `Bash`, `if: Bash(*git*commit*)` | 10 | Blocks a commit to the risk surface that has no review marker. |
| polymarket | `clanker_hooks/pwb-pre-deploy-suite-green.sh` | PreToolUse `Bash`, `if: Bash(*polymarket_weather_bot*)` | 120 | Blocks a restart or a kill of the bot when the test suite fails. |
| polymarket | `clanker_hooks/pwb-post-resolution-real-sim.sh` | SessionEnd | 30 | Adds the gap between paper P&L and simulated live P&L to a log. |
| polymarket | `clanker_hooks/pwb-sessionend-compile.sh` | SessionEnd | 60 | Runs `clanker compile`. |
| yon | `.claude/hooks/toxicflow-compute-routing.sh` | PreToolUse `Bash`, `if: Bash(*python*)` | 5 | Advice to send heavy toxicflow compute to the 5070 laptop. |

The open-issue scan `post-commit-oi-scan.sh` is retired. It read only `### OI-N` headings. Constructionmanagement and gramdyne-infra keep their open issues as table rows, so the scan found nothing after 2026-07-05. The script is in `/data/claude-archive/googleclidev/hooks-retired-20260924/oi-scan/`.

## Clanker sync

`clanker sync` manages the files that `~/projects/clanker/hooks/harness/MANIFEST.md` lists. They include the hooks in `clanker-dist/`. The clanker repo got the 2026-09-24 rewire in commit 68428ac.

- To change a managed file, edit the copy in the clanker repo. Then run `clanker sync --apply`.
- `clanker sync --check` compares each installed file with the repo copy.
- The file `.clanker-sync-state.json` in this directory holds the hash of each managed file at the last apply.

CAUTION: `clanker sync --apply` does not overwrite an installed file that was changed outside sync. An installed file can match neither the repo copy nor its hash in `.clanker-sync-state.json`. Then the apply installs nothing and shows the three hashes. Copy the change into the repo, or use `--force` to overwrite the installed file. `clanker sync --pin` does an apply first, so the same rule applies.

## Hook contract (Claude Code 2.1.x)

| Mechanism | Does the model see it? | Notes |
|---|---|---|
| Exit code 2 and text on stderr | Yes, as a blocking error | Claude Code ignores stdout on exit code 2. |
| `hookSpecificOutput.additionalContext` | Yes | Only for PreToolUse, UserPromptSubmit, PostToolUse, PostToolBatch, Stop, SubagentStop, and SessionStart. Not for PreCompact. |
| `hookSpecificOutput.permissionDecision` (PreToolUse) | Yes | Use `deny`, `allow`, or `ask`. The old top-level `decision: block` does not work for PreToolUse. |
| `systemMessage` | No | Only the user sees it. |
| Plain stdout with exit code 0 | Only for UserPromptSubmit and SessionStart | For other events, the text is only in the transcript. |

The fields of a hook entry:

- `timeout`: the time limit in seconds.
- `statusMessage`: the text of the spinner.
- `async`: the hook runs in the background.
- `asyncRewake`: the hook runs in the background. It wakes the model only on exit code 2, so the model does not see the output of an exit-0 hook.
- `if`: a permission rule, for example `Bash(git *)`. Claude Code applies it only for tool events. On Stop, SessionStart, or PreCompact, a hook that has `if` never runs.
- Claude Code ignores `rewakeMessage` and `rewakeSummary`. Do not use them.

For a Bash command, the `if` rule matches each subcommand of a compound command. It removes a `VAR=value` prefix before it matches. A `*` can be at any position. A headless test on 2026-09-24 showed this behavior.

About the payload:

- A Stop payload contains `last_assistant_message`. It has no field for the active `/goal`.
- A subagent payload contains a top-level `agent_id`. Its `transcript_path` is the file of the parent session.
- Read the fields of the payload with `jq`. A text match on the raw payload can find the same key inside `tool_input` or `tool_response`. On 2026-09-24, this error caused the context gauge to repeat its first reading after each Agent call.
- Claude Code reloads the hook configuration when a settings file changes. The next tool call uses the new configuration. A headless test on 2026-09-24 showed this behavior.

## Hook errors

A hook must not stop the session when one of its steps fails. Thus the hook continues, but it also records the failure.

Each hook that clanker syncs has the same hook-error block, in Bash or in Python. When a step fails, the block adds one JSON line to `$CLANKER_DATA/raw/health/hook-errors-<UTC day>.jsonl`. The default value of `CLANKER_DATA` is `/data/clanker`.

| Field | Value |
|---|---|
| `ts` | The UTC time of the failure. |
| `hook` | The file name of the hook. |
| `session_id` | The session ID from the payload. It is empty when the hook has no payload. |
| `cwd` | The `cwd` from the payload, or else the working directory of the hook. |
| `rc` | The exit code of the step that failed. A Python exception gives 1. |
| `stderr_tail` | The name of the step, then the end of its error text. The maximum length is 300 characters. |

The block does not write to stdout. It does not change the exit code of the hook. `clanker doctor --harness` counts the lines.

A gate decision is not an error. For example, a deny or a governance FAIL is a result, and the block does not record it.

When you change a hook, keep its block the same as the block in the other hooks. The test `tests/test_hook_errors.py` in the clanker repo compares the blocks.

## Change a hook

1. If the rule applies to one project only, write a project hook.
2. If the rule applies to all projects, write a global hook in this directory.
3. For a new generic Bash gate, add the gate to the dispatcher. Give the gate a prefilter that is a superset of its trigger.
4. Add a RED fixture and a GREEN fixture for the gate to `tests/test_pretooluse_dispatch.sh`.
5. Write the new settings to a temporary file in the same directory.
6. Run `jq .` on the temporary file. Then move the temporary file into place.
7. Change the settings before you move or remove a script.
8. Make sure that no settings file refers to a script before you move that script.

## Tests

1. After a change to the dispatcher or to one of its gates, run `bash ~/.claude/hooks/tests/test_pretooluse_dispatch.sh`. Each row must show PASS.
2. After a change to the context gauge, run `bash ~/.claude/hooks/context-gauge.sh --selftest`.
3. After a change to the iron-law hook, run `bash ~/.claude/hooks/iron-law-check.sh --selftest`.
4. After a change to the watch gate, run `python3 -u ~/.claude/hooks/watch-gate.py --selftest`. It runs `tests/test_watch_gate.py` and must show `n/n PASS`.
5. After a change to a hook or to its hook-error block, run `python3 -m pytest tests/test_hook_errors.py` in the clanker repo.
6. Before you use a new `if` rule, test it in a headless session. Use `claude -p --setting-sources project` in a scratch project that has only that hook.

## Tool set policy

The user settings remove tools and skill-list text that sessions do not use (2026-09-24, measured on Claude Code 2.1.280 with Fable 5.1 and Opus 5.5):

- `permissions.deny` holds `"ReportFindings"`. A deny rule without content removes the tool from the request: 821 tokens per session. `/code-review` reports its findings with this tool. Remove `"ReportFindings"` from the deny list before you use `/code-review`.
- `"feedbackDrafts": "off"` removes the SendFeedback tool. No draft is queued.
- `skillOverrides` sets `"name-only"` for ten bundled skills that had no call in 60 days: update-config, keybindings-help, code-review, simplify, fewer-permission-prompts, loop, schedule, run, init, security-review. The skill list shows only their names (9,165 B to 5,846 B). You can still type `/<name>`.

Eleven repos also turn off Artifact in their project settings, and ten of them deny ScheduleWakeup. See `~/projects/clanker/templates/settings/README.md`. Never deny Skill or ToolSearch: without Skill, other tool descriptions grow by 11,331 tokens; without ToolSearch, all deferred tools load (26,176 tokens).
