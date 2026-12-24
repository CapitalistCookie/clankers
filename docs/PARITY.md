# Parity: what a cc session can do, and what an agy session can do

Audit of 2026-12-24 with agy 1.6.4. The source is the code, not the documents.

State: `same` = agy has it. `closed` = the gap was there and is closed. `install` = closed, and it works on a host after
`clanker sync --host <name> --apply`. `limit` = agy has no way to do it.
No row is open.
Proof: a test, `live` (seen on the real host), or `code` (read in the code only, not walked).

## Notifications

| Feature | cc | agy | State | Proof, or the way to close it |
|---|---|---|---|---|
| A ping for each finished turn, from the transcript | `lib/turnwatch.py` | `lib/agypings.py` | closed | `tests/test_agy_ntfy.py`; reader run live, no ping sent |
| "answered, work goes on"; silence when it goes on by itself | yes | yes | closed | `tests/test_agy_ntfy.py` |
| One ping for each question | yes | yes | closed | `tests/test_agy_ntfy.py` |
| Dialog, limit and error pings | yes | yes | closed | `tests/test_agy_ntfy.py` |
| Catch-up after a restart; retry until it is accepted | ledger | same ledger | closed | `tests/test_agy_ntfy.py` |
| Watchdog and alert `pings-missed` | yes | yes | closed | `tests/test_agy_ntfy.py` |
| Same title, priority and tag | `ccpings.TITLES` | same table | closed | code |
| A tap opens the session | yes | yes | closed | `tests/test_agy_ntfy.py` (link only) |
| Mute | `CLANKER_NTFY_MUTE` | `CLANKER_AGY_NTFY_MUTE` | same | `tests/test_agy_ntfy.py` |
| Vanished mid-work; agents fanned out | yes | yes | same | `tests/test_agy_ntfy.py`; fan-out: from the payload that agy documents (`running`, `completed`) to the ping |

## Web

| Feature | cc | agy | State | Proof, or the way to close it |
|---|---|---|---|---|
| Long answers are whole in Chat | yes | yes (was cut at 4 KB) | closed | `tests/test_reader.py`; live 4112 -> 20246 characters |
| Notes: background tasks, other agents, compaction | yes | yes | closed | `tests/test_reader.py`; live, reader only |
| Interrupt marks; `[image]` mark | yes | yes | closed | `tests/test_reader.py`; image: a line of a real agy 1.6.4 turn that read a PNG |
| Open question on the card while work goes on | yes | yes | closed | live 390x844 and 1440x900: question on the card, form and plan in Chat |
| Colours in Chat; changed lines in red and green | yes | yes | closed | live 390x844: an edit, a new file and a read file of a real agy 1.6.4; `tests/test_reader.py`, `tests/test_reader_js.py`. agy names the line only for a single edit |
| Chat pages, search, live updates | yes | yes | same | `tests/test_reader.py` |
| A typed answer clears its waiting bubble | yes | yes | closed | live: write-in answer typed in Chat, bubble gone; `tests/test_reader_js.py` |
| Mark for a queued message, with Send now and Edit | yes | yes | closed | `docs/WEB-INPUT.md`; `tests/test_reader_js.py`, `tests/test_promptbox.py`. agy writes no queue: a message that is not in the transcript while agy works, waits |
| Text of the plan steps in Chat | yes | yes | closed | live, both sizes; `tests/test_agy_parity.py` |
| Preview on the card | last screen line | last screen line | closed | live: "Running command... 7s"; `agy.screen_line` |
| "Compacting" on the card | yes | yes | closed | live with `/compact`; read from the screen, agy's payload only says `working` |
| A card and End when the agent exited, shell kept | bare shells | yes | closed | live, both sizes: card, open, End |
| Context, 5h, 7d and model chips; filters, favourites, order | yes | yes | same | code |
| New Session form, rename, close | yes | yes | same | code |
| Terminal, wheel scroll, tiles, live panel | yes | yes | same | `live.js`, `tiled.js` read in full: one code for both agents |
| Phone Terminal hides the todo list (hold Esc shows it) | todos | plan steps | closed | was cc only; `tests/test_reader_js.py` |
| Account chip; move a session to another account | yes | no | limit | operator decision: agy has no accounts (`lib/session_switch.py` read in full). For hosts with `account` words: `docs/AGY-ACCOUNTS.md` |
| Read-only sessions (in a terminal outside tmux) | yes | yes | install | live with the new status line, both sizes |
| Background sessions | `claude --bg` | no | limit | `agy --help` 1.6.4 has no background flag; `-p` prints and ends |
| A session that tmux-resurrect restored is still listed | by the boot map | yes | closed | was hidden: tmux-resurrect drops `@clanker_slot`. Now the name's end `-agy` counts; live |

## CLI

| Feature | cc | agy | State | Proof, or the way to close it |
|---|---|---|---|---|
| `open`, `new`, `ls`, `close`, rename, same words | yes | yes | same | code |
| Resume | yes | `--conversation`, `--continue` | same | code |
| `open -` (last session) | yes | yes | closed | live on a terminal |
| `close --idle` | yes | yes | closed | live with `-n` and `-y` (a shell closed, one that runs a program kept); an agy at rest closed, one that works kept: `tests/test_agy_parity.py` |
| `close` refuses when the box has unsent text; session lock | yes | yes | closed | live; `lib/promptbox.py`, the lock of `agy_accounts.switch` |
| Ctrl-C does not stop a `close` half-way | yes | yes | closed | was cc only; `tests/test_agy_parity.py` |
| `close --force` drops a draft | yes | yes | closed | was a fault: agy 1.6.4 keeps the draft on Ctrl-C, so draft and `/exit` went to the model; the exit step walked live |
| `project ls` counts sessions | yes | yes | closed | live |
| Boot map and `clanker resurrect` | plain shells | plain shells | closed | live. The map is on this box (`agy-boot.json`) |
| Sessions come back by themselves at boot | systemd unit | systemd user unit | install | plain shells, agy on demand. `tests/test_agy.py`; live: the command of the unit in a unit of its own, with a private tmux server, and next to a copy of the tmux-continuum of the host (`docs/ANTIGRAVITY.md`, "Sync"). Not walked: a reboot |

## Analysis, doctor, sync

agy has no SessionEnd event. `clanker alert check` (cron) reads the transcripts and writes the session rows that the hook
of Claude Code writes, when a conversation is quiet for 10 minutes, or one hour after its last row.

| Feature | cc | agy | State | Proof, or the reason |
|---|---|---|---|---|
| `sessions`, `analyze`, tokens and cost, `context` | hook rows | rows from the transcripts | closed | live: 116 rows in 4.7 s. Output tokens equal to agy's own count in 6 of 9 conversations, within 0.4 % in 2, 12.5 % low in 1 (its transcript has no start); `tests/test_agy_host.py` |
| Session-end path: row, outcome, last line, subagents | `session-end.sh` | the same row | closed | `tests/test_agy_host.py`. `end_reason` is empty: no event names it |
| Handoff file (`lib/handoff.py`) | no caller | no caller | same | no hook and no command of either agent writes it since 2026-09-24 (header of `hooks/session-end.sh`) |
| `analyze --rewrites` | yes | no | limit | agy reports no cache writes |
| `doctor` | yes | yes | closed | live: state source, drift, tools, hook errors |
| `alert check` | yes | yes | closed | disk, unpushed commits, tmux, host down; live with a fake `create`. Tunnel units and `scheduled_tasks.lock` are things of this box and of Claude Code |
| `sync --host` | all hooks | status line, hooks, sessions | closed | `tests/test_agy.py`; the check is live, the install is not done |

## Hooks and governance

agy has the events SessionStart, PreToolUse, PostToolUse, PreInvocation, PostInvocation and Stop. `hooks/agy-hook.py` gives
their payload to the same scripts that Claude Code runs. "Real turn" is a turn of agy 1.6.4 with these files in a test project.

| Feature | cc | agy | State | Proof, or the reason |
|---|---|---|---|---|
| Pareto gate (Stop, briefs) | yes | yes | same | live: in `hooks.json` of the host |
| Brief gate, rule 34 | yes | yes | install | `tests/test_agy_hook.py`; replay of 238 real briefs |
| Command gates: tmux, tunnel, pre-commit | PreToolUse | PreToolUse | install | real turn: `tmux kill-server` denied. Replay of 16392 real commands: 0 blocked |
| GPU gate | yes | where `gpu-train` is | install | The gate logs in to the GPU host. `sync --host` sends it only to a host that has the program `gpu-train`. Real turn on a host without it: the command ran, no gate, no login; `tests/test_agy.py` |
| Evidence check at the end of a turn | Stop | Stop | install | real turn: a false claim was held, and the model took it back |
| Session briefing: start, resume, compaction | yes | yes | install | real turns |
| Context gauge | yes | yes | install | real turns: "window 840k" for Claude, "window 512k" for Gemini |
| Notices for running sessions | yes | yes | install | real turn; the dashboard copies them to the host |
| Reminders after a commit | PostToolUse | PostToolUse, shown at the next model call | install | real turn: both reminders |
| Governance gates after a file write | PostToolUse | PostToolUse, shown at the next model call | install | real turn: "GOVERNANCE GATES FAILED (exit 1)" |
| `check-compute.sh` | yes | no | limit | its text is about one box; sync does not send it to any host |
| SessionEnd | yes | no such event | limit | agy's `hooks.md`, "Supported Event Types". The session rows replace it |
| PermissionRequest (`rm-prompt-gate.py`) | yes | no such event | limit | same section. clanker starts agy with `--dangerously-skip-permissions`, thus agy asks nothing |
| TeammateIdle, `idle-agent-gate.py`, `agent-message-gate.py` | yes | no such event | limit | same section. agy has no teammates of this kind |
| Polling timers, rule 25 (`watch-gate.py`) | CronCreate | `schedule` with a `CronExpression` | install | real turn: a timer each 5 minutes was refused, with the text of Claude Code and agy's names (`schedule`, `DurationSeconds`). 2 of 144 real `schedule` calls were such timers. agy's built-in skill `swarm_monitor` asks for one each 3 minutes: it is refused too |
| A named model in each brief (`subagent-tier-gate.py`) | the call is refused | the call runs, the agent gets a note | install | real turn: the subagent ran, and the note came with the result of the call. Not a refusal, on purpose: 138 of 244 real briefs named no `Model`. A refusal is the decision of the operator |
| `clanker skills`: which skills are used (`skill-tracker.sh`) | the Skill tool | reads of a `SKILL.md` | closed | agy has no skill tool. `agyhost.collect()` writes a row for each new read that worked; live, into a scratch store: 57 rows, and 0 more at the second run; `tests/test_agy_host.py` |
| `task-payload-gate.py` | TaskCreate, TaskUpdate | no such tool | limit | agy has no task registry. Its `update_steps` is like TodoWrite, and the gate is not wired to that for Claude Code |

`hooks.md` is on each agy host: `~/.gemini/antigravity-cli/builtin/skills/agy-customizations/docs/hooks.md`.

## Other owners

| Feature | Owner |
|---|---|
| Message box, arrows, taking messages back, slash commands, key list, direct typing, "send now" | done for both agents: `docs/WEB-INPUT.md` |
| Speed: server reads, polling, frames | perf-floor |
