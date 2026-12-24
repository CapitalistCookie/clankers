# Performance ledger

Each row compares the present build with its floor: the least that the work needs. A row is
finished when the gap is 1.5x or less, or when the path is under 16 ms and under 1 % of a core.
It is also finished when a measured reason stops it and two different designs were tried.

**State on 2026-12-24 (branch perf-floor): the server's rows are at or near their floor; the rows of the page are open.**

Commands: `W` = `python3 scripts/perf/web.py`, `S` = `python3 scripts/perf/server.py`,
`C` = `python3 scripts/perf/cmds.py`, `F` = `python3 scripts/perf/floor.py`. `--tree DIR`
measures a different checkout. Set `PERF_TMP` to a folder on a disk with space. Values are medians
at 390x844 unless the row says something else. "=" in the column "now" means that no change was made.
"n.m." means not measured.

| path | command | baseline | floor, and its source | now | gap | what closes the rest |
|---|---|---|---|---|---|---|
| page cold, slow line, to the first card | `W page --slow` | 2938 ms (4 to 5 runs) | 310 to 314 ms (`F page`) | = | 9.4x | list in the HTML, analytics after it, packed files |
| page cold, bytes | `W page` | 414.2 KB, 16 requests | 3.9 KB (`F page`) | = | 106x | the same |
| page cold, main thread | `W page` | 328 ms | 72 to 103 ms (`F page`) | = | 3.2x to 4.6x | the same |
| page cold, direct line, to the first card | `W page` | 341.5 ms | 272 to 348 ms (`F page`) | = | about 1x | repeat with 15 runs |
| page warm, to the first card | `W page` | 324 ms; slow line 582 ms | n.m. | = | n.m. | files cached by build id |
| session state to its card, server | `S list` | 4021 ms, worst 5837 (the page asks every 5 s) | 16 ms (one frame) | 16 ms, worst 39 (`/ws/sessions`) | at the floor | the page must use `/ws/sessions`: it still asks |
| list open, nothing changes, server | `S list` | 3.7 %, 279 processes/min, 8.5 KB/min | 0 B | 0.7 %, 3 processes/min, 0.1 KB/min | under 1 % | the same |
| Chat: tap to drawn | `W chat` | first 107 ms (1 run), later 69 ms | n.m. | = | n.m. | load the Chat scripts before the tap |
| Chat: a finished message to the screen | `W stream` | 339, 338 ms, slowest tenth 513, 495 | n.m.; estimate: 18 ms, one frame | 41, 68 ms, slowest tenth 63, 127 | about 2x to 4x | the page: 35 to 47 ms from the answer to the screen |
| Chat: a finished message, to the server's answer | `W stream` | 304, 297 ms | n.m.; estimate: under 1 ms | 3.1, 3.5 ms, worst 18, 60 | under 16 ms | the page rests 100 ms after each answer |
| Terminal: new line after a pause | `W stream` | 109, 91, 111 ms | about 18 ms (0.93 ms measured to the capture, one 16.7 ms frame) | 57, 55, 49 ms | about 3x | line deltas |
| Terminal: 10 lines/s, server | `W stream` | 14.3, 13.9, 12.3 % | n.m. | 1.6, 1.7, 1.6 % | n.m. | line deltas |
| Terminal: 10 lines/s, bytes a line | `W stream` | 165 to 189 B | 37 B (`F frame`) | 190 to 197 B | 5x | line deltas |
| Terminal: age of the newest line | `W stream` | 116, 99, 219 ms | about 68 ms: 18 as above and half of the 100 ms between two lines | 78, 86, 74 ms | 1.1x to 1.3x | nothing |
| Terminal: quiet, server | `W stream` | 5.3, 6.5, 6.7 % | n.m. | 0.7, 0.7, 0.8 % | n.m. | n.m. |
| 24 tiles, streaming, server | `W tiles` | 25.7 %, 1943 processes/min; page 37 % | n.m. | 1.9 %, 16 processes/min; page 14 % | n.m. | line deltas |
| 24 tiles, age of the newest line | `W tiles` | 350 ms | about 118 ms: 18 as above and half of the 200 ms between two lines | 255 ms | 2.2x | the page: the server looks at a pane 3 ms after it writes |
| 6 tiles at 1440x900, streaming, server | `W tiles --size desktop` | 56.7 %, 5597 processes/min | n.m. | not measured again | n.m. | n.m. |
| key to its letter | `W key` | 73 ms; slow line 186 ms | n.m. | = | n.m. | input side: a different owner |
| server at rest | `S rest` | 6.4, 6.3 % and 1.9 % in children, 36 processes/min | n.m. | 2.6, 2.6 % and 0.0 % in children, 3 processes/min | n.m. | n.m. |
| server memory | `S rest`; the store of the live server | 67, 67 MB; with the live store 208 MB; live 280 MB | 39 MB (`F bare`) | 74, 68 MB; with the live store 93 MB | 1.8x; 2.4x | live: measure after a deploy. Then keep only the fields that the page shows |
| start to healthy | `S start` | 418 ms; 385 ms CPU, of which aiohttp.web is 309 | 225 ms (`F bare`) | 388 ms CPU | 1.7x | `python3 -m serve` in the unit saves about 50 ms (the measured compile time of serve.py): Python compiles the main script at each start. The unit is the operator's |
| end of a turn to its ping | `S ping` | 1612 ms, worst 2996, 0 lost, 0 twice | n.m.; estimate: under 1 ms | 4.8, 6.1 ms, worst 44, 0 lost, 0 twice | under 16 ms | nothing |
| dialog to its ping | `S ping` | 1837 ms, worst 2941 | n.m.; estimate: under 1 ms | 23, 17 ms, worst 187 | about one frame | nothing |
| dialog that the transcript never explains | `S ping` | 5213 ms | 4000 ms (the wait for its text) | 4015, 4017 ms | 1.0x | a shorter wait gives pings without the question: a decision |
| one read of the agy host, plain | in the commit | 86 to 101 ms, 57 KB | 25 ms (`ssh true`) | 62 ms, 57 KB | 2.5x | start of Python and tmux on the host |
| one read of the agy host, dashboard | in the commit | 86 to 101 ms | n.m.; estimate: 15 ms, two tmux calls | 18, 20 ms, 57 KB | about 1.3x | only what changed |
| hook: Bash dispatcher, plain command | `C hooks` | 16.1 ms CPU | 1.5 ms (bash that reads stdin) | = | 11x | a filter in bash before jq |
| hooks: Python gates | `C hooks` | 29 to 38 ms CPU | 18 ms (`python3 -I -S` with json) | = | 1.6x to 2.1x | `-I -S` |
| CLI: `--version` | `C cli` | 88.8 ms CPU | 9 to 10 ms (`python3 -I -S`) | = | 9x | parser and imports on demand |
| CLI: `ls` | `C cli` | 378 ms CPU | n.m. | = | n.m. | no git process for each session, one registry read |
| suite, 8 workers | `pytest tests -n 8` | 95 s at load 70 | n.m. | 64 s at load 37 (not comparable) | n.m. | one test of 67 s |

Not measured yet: Chat search, a remote agy key and message, `clanker open` and `new`, timers and
cron jobs, sysmon, event loop stalls, one hour of page memory.

## What the two gains cost

- **Terminal and tiles** (`lib/tmuxctl.py`): three pairs of runs in turn, box load 37 to 84; the tile
  rows are from separate runs, not in turn. Space: one tmux client of 1.7 MB for each watched
  session and one for the server. Page CPU at 10 lines/s was 10.4, 7.9, 12.2 % before and 16.5, 11.4, 11.3 % after:
  these runs do not show if it changed.
- **File events for Chat and pings** (`lib/fswatch.py`): a finished Chat message was not slower on the
  branch. The measurement used fixed pauses of 97 ms, and these met the 0.5 s step of the server at
  the same places. With random pauses: 322 and 306 ms before, 315 and 308 ms after. The 0.5 s look of
  Chat and the 3 s look of the pings stay as the safety net. Space: one descriptor.
- **Session list** (`lib/livelist.py`): one more field in a card (`since`), one socket for each page.
- **Spectator** (`lib/wyc_mount.py`): with no viewer and no change, a look comes at the moment when a
  state can change with time, and every 10 s. No state is late because of this.
- **agy host** (`lib/agy.py`): one ssh and one Python stay on each host while the dashboard runs.
- **Session store** (`lib/analyze.py`): no cost found. The rows are the same.
