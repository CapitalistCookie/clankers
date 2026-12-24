# Parity: what a cc session can do, and what an agy session can do

Audit of 2026-12-24 with agy 1.6.4. The source is the code, not the documents.

State: `same` = agy has it. `closed` = this branch closed the gap. `OPEN` = the gap is there now. `limit` = agy has no way
to do it. `other` = another owner works on it. `unread` = this audit did not read that code yet.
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
| Vanished mid-work; agents fanned out | yes | yes | same | vanished: test; fan-out: code |

## Web

| Feature | cc | agy | State | Proof, or the way to close it |
|---|---|---|---|---|
| Long answers are whole in Chat | yes | yes (was cut at 4 KB) | closed | `tests/test_reader.py`; live 4112 -> 20246 characters |
| Notes: background tasks, other agents, compaction | yes | yes | closed | `tests/test_reader.py`; live, reader only |
| Interrupt marks; `[image]` mark | yes | yes | closed | interrupt: `tests/test_reader.py`; image: code |
| Open question on the card while work goes on | yes | yes | closed | live 390x844 and 1440x900: question on the card, form and plan in Chat |
| Chat pages, search, live updates | yes | yes | same | `tests/test_reader.py` |
| A typed answer clears its waiting bubble | yes | yes | closed | live: write-in answer typed in Chat, bubble gone; `tests/test_reader_js.py` |
| Mark for a queued message | yes | no | OPEN | the payload has `pending_input_count` |
| Text of the plan steps in Chat | yes | yes | closed | live, both sizes; `tests/test_agy_parity.py` |
| Preview on the card | last screen line | last screen line | closed | live: "Running command... 7s"; `agy.screen_line` |
| "Compacting" on the card | yes | yes | closed | live with `/compact`; read from the screen, agy's payload only says `working` |
| A card and End when the agent exited, shell kept | bare shells | yes | closed | live, both sizes: card, open, End |
| Context, 5h, 7d and model chips; filters, favourites, order | yes | yes | same | code |
| New Session form, rename, close | yes | yes | same | code |
| Terminal, wheel scroll, tiles, live panel | yes | yes | same | code |
| Account chip | yes | no | limit | operator decision: agy has no accounts |
| Read-only sessions (in a terminal outside tmux) | yes | yes | closed | live with the new status line, both sizes; needs `clanker sync --host <name> --apply` |
| Background sessions | `claude --bg` | no | limit | `agy --help` 1.6.4 has no background flag; `-p` prints and ends |
| A session that tmux-resurrect restored is still listed | by the boot map | yes | closed | was hidden: tmux-resurrect drops `@clanker_slot`. Now the name's end `-agy` counts; live |

## CLI

| Feature | cc | agy | State | Proof, or the way to close it |
|---|---|---|---|---|
| `open`, `new`, `ls`, `close`, rename, same words | yes | yes | same | code |
| Resume | yes | `--conversation`, `--continue` | same | code |
| `open -` (last session) | yes | yes | closed | live on a terminal |
| `close --idle` | yes | yes | closed | live with `-n`; the close itself: `tests/test_agy_parity.py` |
| `close` refuses when the box has unsent text; session lock | yes | yes | closed | live; `lib/promptbox.py`, the lock of `agy_accounts.switch` |
| `close --force` drops a draft | yes | yes | closed | was a fault: agy 1.6.4 keeps the draft on Ctrl-C, so draft and `/exit` went to the model; the exit step walked live |
| `project ls` counts sessions | yes | yes | closed | live |
| Boot map and `clanker resurrect` | plain shells | plain shells | closed | live. The map is on this box (`agy-boot.json`) |
| Sessions come back by themselves at boot | systemd unit | no | OPEN | the host has no unit; run `clanker resurrect` after its reboot |

## Analysis, doctor, sync

| Feature | cc | agy | State | Proof, or the way to close it |
|---|---|---|---|---|
| `sessions`, `analyze`, tokens and cost, `context` | hook rows | no | OPEN | agy transcripts have model, tokens, tools and times |
| `doctor` | yes | no agy check | OPEN | state source and host sync |
| `alert check` | yes | pings only | OPEN | the other alerts are unread |
| `sync --host` | all hooks | status line, brief gate | OPEN | `agy_setup.PARTS` |
| Handoff and session-end paths | yes | not checked | unread | |

## Hooks and governance

agy has the events SessionStart, PreToolUse, PostToolUse, PreInvocation, PostInvocation and Stop.

| Feature | cc | agy | State | Proof, or the way to close it |
|---|---|---|---|---|
| Pareto gate (Stop, briefs) | yes | yes | same | live: in `hooks.json` of the host |
| Brief gate, rule 34 | yes | in the repo, not installed | OPEN | needs `clanker sync --host <name> --apply` |
| Command gates (tmux, GPU, tunnel, pre-commit) | PreToolUse | no | OPEN | PreToolUse `run_command` can deny |
| Evidence check at the end of a turn | Stop | no | OPEN | Stop can answer `continue` |
| Session briefing, context gauge | yes | no | OPEN | SessionStart and PreInvocation can add text |
| SessionEnd, PermissionRequest, TeammateIdle | yes | no such event | limit | agy's own `hooks.md`; nearest thing not built |

## Other owners

| Feature | Owner |
|---|---|
| Message box, arrows, taking messages back, slash commands, key list, direct typing, "send now" | main |
| Colours in Chat | web-highlight |
| Speed: server reads, polling, frames | perf-floor |
