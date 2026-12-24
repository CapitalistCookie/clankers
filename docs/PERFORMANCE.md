# Performance ledger

Each row compares the present build with its floor: the least that the work needs. A row is
finished when the gap is 1.5x or less, or when the path is under 16 ms and under 1 % of a core.
It is also finished when a measured reason stops it and two different designs were tried.

**State on 2026-12-24 (branch perf-page): the server's rows, the session list, Chat, first load, terminal lines and tiles are at or near their floor. Numbers of the page from 19:00 to 21:00 UTC have a box load of 76 to 181: compare them only with the number beside them, which was measured in turn.**

Commands: `W` = `python3 scripts/perf/web.py`, `S` = `python3 scripts/perf/server.py`,
`C` = `python3 scripts/perf/cmds.py`, `F` = `python3 scripts/perf/floor.py`. `--tree DIR`
measures a different checkout. Set `PERF_TMP` to a folder on a disk with space. Values are medians
at 390x844 unless the row says something else. "=" in the column "now" means that no change was made.
"n.m." means not measured.

| path | command | baseline | floor, and its source | now | gap | what closes the rest |
|---|---|---|---|---|---|---|
| page cold, slow line, to the first card | `W page --slow`; in turn with the floor: in the commit | 2938 ms; in turn at load 142: 3600, best 3438 | 310 to 314 ms (`F page`); in turn 1803, best 686: the finished first screen as one file, no script | in turn 2380, best 565; desktop at load 120: 4106 -> 842, floor 1059 | 1.0x to 1.3x | nothing: the list is in the HTML |
| page cold, bytes | `W page` | 414.2 KB, 16 requests; with the colours 480.9 KB, 18 requests | 3.9 KB (`F page`) for the first screen | 17.4 KB to the first card, 190 KB in all, 9 requests | 4.5x | the rest is code (75 KB), fonts (95 KB) and data. It comes after the list |
| page cold, main thread | `W page` | 328 ms | 72 to 103 ms (`F page`) | not comparable: load 123 to 164 | n.m. | repeat on a quiet box |
| page cold, direct line, to the first card | `W page`; in turn: in the commit | 341.5 ms; in turn 3169, best 917 | 272 to 348 ms (`F page`); in turn 794, best 253 | in turn 1479, best 698; desktop 1258 -> 900, floor 819 | 1.1x to 1.9x | repeat on a quiet box |
| page warm, to the first card | `W page`; in turn: in the commit | 324 ms; slow line 582 ms; in turn 668, slow line 1200; desktop 848, slow line 2817 | n.m. | in turn 514, slow line 535; desktop 238, slow line 1015. 18.1 KB, before 11.6: the list and its code come with each load | n.m. | nothing: the files stay in the browser until one changes |
| session state to its card, server | `S list` | 4021 ms, worst 5837 (the page asked every 5 s) | 16 ms (one frame) | 16 ms, worst 39 (`/ws/sessions`) | at the floor | nothing |
| session state to its card on the screen | `W list` | 4694 ms, worst 5023; desktop 4676, worst 5049 | 41 ms: 16 to the server's bytes, 25 of the instrument (it looks once in a frame and reports in the next) | 45, 51 ms, worst 101, 110; at load 65: 68, worst 404; desktop at load 45: 105, worst 557 | 1.1x to 1.2x | desktop: repeat on a quiet box |
| list open, nothing changes, page | `W list` | 20.0 KB/min; CPU (thread time) 0.73 %, desktop 0.52 % | 0 B | 0.1 KB/min; 0.38 % while an age is in seconds, then 0.02 %; desktop 0.02 % | under 1 % | nothing |
| one changed card in the page, CPU 4x slower | list of 24, one card changes | 77 ms; desktop 120 ms (all cards drawn again) | n.m. | 19 ms; desktop 13 ms (one card) | n.m. | nothing |
| list open, nothing changes, server | `S list` | 3.7 %, 279 processes/min, 8.5 KB/min | 0 B | 0.7 %, 3 processes/min, 0.1 KB/min | under 1 % | the same |
| Chat: tap to drawn | `W chat` | first 107 ms (1 run), later 69 ms | n.m. | = | n.m. | load the Chat scripts before the tap |
| Chat: a finished message to the screen | `W stream` | 339, 338 ms, slowest tenth 513, 495 | about 29 ms: 4 to the answer, 25 of the instrument | 37, 41 ms, worst 45, 63 | 1.3x to 1.4x | nothing: in the page the text is in the document 8 ms after the answer and painted 5 ms later |
| Chat: a finished message, to the server's answer | `W stream` | 304, 297 ms | n.m.; estimate: under 1 ms | 3.1, 3.5 ms, worst 18, 60 | under 16 ms | nothing |
| Chat: a message 60 ms after another, to the document | in the commit | 144, 165 ms, worst 232, 299 (the page rested 100 ms after each answer) | n.m. | 23, 27 ms, worst 143, 296 | n.m. | nothing |
| Chat: 20 tool records/s, age of the newest | in the commit | 90, 130 ms; in turn at load 144 to 179: 1064, 186 | n.m. | 19 ms without steps; with steps in turn 300, 266 | n.m. | nothing: a step of 140 ms is chosen for its cost |
| Chat: 20 tool records/s, cost | in the commit | 6.9 requests/s, server 3.1 %, 9 KB/s; in turn 1.6, 4.3 requests/s, server 1.9, 2.6 % | n.m. | 16.9 requests/s without steps; at most 7.1 with steps: in turn 4.6, 3.6 requests/s, server 2.6, 2.5 %, 6.0, 4.7 KB/s. One answer costs the page 24 ms of CPU, before 38 | n.m. | nothing |
| Chat with colours: memory | in the commit, 440 older units loaded | without colours 4.0 MB heap; with colours 6.5 | 4.0 MB: the same Chat without colours | 4.6 MB; the whole process 49 MB without, 59 before, 53 now (62 while the reader of colours lives: 20 s after the last block) | 1.15x | nothing |
| Chat with colours: CPU of a fast scroll, 4x slower | in the commit, thread time | script 259, layout 649, style 235 ms; with colours 1545, 901, 180 | the same without colours | 539, 33, 31 ms | below it in sum | nothing |
| Chat with colours: CPU to open, 4x slower | in the commit, thread time | script 57, layout 545 ms; with colours 188, 1086 | the same without colours | 188, 768 ms | 1.6x | nothing: the text is there first, the colours come in idle time |
| Chat with colours: bytes of the open page | in the commit | 480 KB; with colours 643 KB | n.m. | 225 KB | n.m. | nothing |
| Terminal: new line after a pause | `W stream` | 109, 91, 111 ms | about 43 ms: 0.93 measured to the capture, one 16.7 ms frame, 25 of the instrument | 57, 55, 49 ms (before the line deltas) | 1.1x to 1.3x | nothing |
| Terminal: 10 lines/s, server | `W stream` | 14.3, 13.9, 12.3 % | n.m. | 1.6, 1.7, 1.6 %; with line deltas in turn 1.2, 1.8 -> 1.5, 1.8 % | n.m. | nothing |
| Terminal: 10 lines/s, bytes a line | `W stream` | 165 to 189 B | 37 B (`F frame`) | 24, 28 B (only what changed; in turn before 121, 176) | below the floor's packing | nothing |
| Terminal: age of the newest line | `W stream` | 116, 99, 219 ms | about 68 ms: 18 as above and half of the 100 ms between two lines | 78, 86, 74 ms; in turn at load 122 to 180: 117, 133 -> 91, 111 | 1.1x to 1.3x | nothing |
| Terminal: 10 lines/s, page (script, style and layout for a line) | in the commit, thread time | 22.8, 33.9 ms | n.m. | 5.6, 10.3 ms: a line that only moves keeps its node | n.m. | nothing |
| Terminal: quiet, server | `W stream` | 5.3, 6.5, 6.7 % | n.m. | 0.7, 0.7, 0.8 % | n.m. | n.m. |
| 24 tiles, streaming, server | `W tiles` | 25.7 %, 1943 processes/min; page 37 % | n.m. | 1.9 %, 16 processes/min; page 14 %. With line deltas in turn: server 2.3 -> 2.1 %, bytes for a line 25 -> 4 | n.m. | nothing |
| 24 tiles, age of the newest line | `W tiles` | 350 ms | about 118 ms: 18 as above and half of the 200 ms between two lines | 255 ms; in turn at load 122 to 180: 320 -> 144, desktop 311 -> 179 | 1.2x to 1.5x | nothing |
| 6 tiles at 1440x900, streaming, page (script, style and layout for a line) | in the commit, thread time | 2.32, 2.28 ms; server 56.7 %, 5597 processes/min | n.m. | 1.38, 1.14 ms; server 3.0, 3.1 %, before 2.7, 2.8 | n.m. | nothing |
| key to its letter | `W key` | 73 ms; slow line 186 ms | n.m. | = | n.m. | input side: a different owner |
| server at rest | `S rest` | 6.4, 6.3 % and 1.9 % in children, 36 processes/min | n.m. | 2.6, 2.6 % and 0.0 % in children, 3 processes/min | n.m. | n.m. |
| server memory | `S rest`; the store of the live server | 67, 67 MB; with the live store 208 MB; live 280 MB | 39 MB (`F bare`) | 74, 68 MB; with the live store 93 MB. With the page of `lib/webpage.py` in turn: 69, 68, before 68, 68 | 1.8x; 2.4x | live: measure after a deploy. Then keep only the fields that the page shows |
| start to healthy | `S start` | 418 ms; 385 ms CPU, of which aiohttp.web is 309 | 225 ms (`F bare`) | 388 ms CPU | 1.7x | `python3 -m serve` in the unit saves about 50 ms (the measured compile time of serve.py): Python compiles the main script at each start. The unit is the operator's |
| end of a turn to its ping | `S ping` | 1612 ms, worst 2996, 0 lost, 0 twice | n.m.; estimate: under 1 ms | 4.8, 6.1 ms, worst 44, 0 lost, 0 twice | under 16 ms | nothing |
| dialog to its ping | `S ping` | 1837 ms, worst 2941 | n.m.; estimate: under 1 ms | 23, 17 ms, worst 187 | about one frame | nothing |
| dialog that the transcript never explains | `S ping` | 5213 ms | 4000 ms (the wait for its text) | 4015, 4017 ms | 1.0x | a shorter wait gives pings without the question: a decision |
| one read of the agy host, plain | in the commit | 86 to 101 ms, 57 KB | 25 ms (`ssh true`) | 62 ms, 57 KB | 2.5x | start of Python and tmux on the host |
| one read of the agy host, dashboard | in the commit | 86 to 101 ms | n.m.; estimate: 15 ms, two tmux calls | 18, 20 ms, 57 KB | about 1.3x | only what changed |
| hook: Bash dispatcher, plain command | `C hooks` | 16.7 ms CPU | 1.9 ms (bash that reads stdin) | 3.5 ms; 14 KB with accents 19.7 -> 7.6 | under 16 ms | nothing: 1.6 ms prove that the payload is valid |
| hook: Bash dispatcher, a word of a gate and no need for it | in the commit | 15.2 to 44.4 ms | 1.9 ms | 3.5 to 4.7 ms; a 16 KB text 14.7 | under 16 ms | nothing |
| hook: Bash dispatcher, its tmux guard runs | `C hooks` | 69.6 ms | about 28 ms (bash and `python3 -I -S` with json) | 42.4 ms | 1.5x | nothing |
| hook: Bash dispatcher, `git commit` | `C hooks` | 134.9 ms | n.m. | 126.1 ms; the gate alone 130 -> 90 with the CLI's cache | n.m. | about 15 small programs in pre-commit-verification.sh |
| hook: context gauge, silent (nearly every tool call) | in the commit | 12.2 ms; subagent 20.0; 500 KB 77.7 | 4.3 ms (bash and one `stat`) | 5.9 ms; subagent 6.7; 500 KB 46.5 | under 16 ms; 500 KB: n.m. | nothing |
| hook: context gauge, its Python runs | `C hooks` | 70.4 ms; first call of a subagent 191.9 | about 28 ms | 35.9 ms; 37.2 | 1.3x | nothing |
| hooks: Python gates | `C hooks` | 44.5 to 63 ms at load 55 | 26.1 ms (`python3 -I -S`, json) | =; with `-I -S` 28 to 49 ms at load 88 (45 to 65 without) | about 2x | `-I -S` in the operator's settings.json |
| hook: Stop, iron law | `C hooks` | 112.8 ms | n.m. | 97.2 ms | n.m. | n.m. |
| hook: session-end | in the commit | 679 ms | n.m. | 142 ms | n.m. | n.m. |
| CLI: `--version` | `C cli` | 115.1 ms CPU | 12.5 ms (`python3 -I -S`) | 16.0 ms | 1.3x | nothing |
| CLI: `ls` | `C cli` | 520.9 ms CPU | n.m. | 204.2 ms (about 100 with a filled cache) | n.m. | n.m. |
| CLI: `project ls` | `C cli` | 501.3 ms CPU | n.m. | 123.2 ms | n.m. | n.m. |
| CLI: `registry list` | in the commit | 965 ms CPU, 15.3 s at load 192 | 346 ms, 4.7 s (`git log` 82 times) | 431 ms, 3.7 s | 1.25x | nothing |
| suite, 8 workers | `ci/fast.sh` | 270 s CPU; 95 s at load 70 | n.m.; 25 s if 8 cores are free (200 s CPU by 8 workers) | about 200 s CPU; 65 s at load 50, 112 at load 58, 156 at load 77 | n.m. | the CPU is spread over 1,500 tests: the box decides. Not under 60 s in the last five runs |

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
- **Session list** (`lib/livelist.py`): one more field in a card (`since`), one socket for each page that is
  seen. A page that nobody sees has none. Without the socket the page asks `/api/status` as before.
- **Chat without a rest** (`lib/web/reader.js`): two messages close together come at once. A flood is read in
  steps of 140 ms after 4 quick answers, so it costs what it cost before (the row above).
- **First load** (`lib/webpage.py`): the server makes the page for each load, with the list in it. It keeps the
  packed files in memory (0.3 MB). A process of its own packs them with brotli at the start and after a change of a
  file (1.6 s of CPU), because brotli leaves 6 MB in the process that it runs in. Each load brings 6.5 KB more than
  before when the files are in the browser.
- **Colours in Chat** (`lib/web/highlight.js`): the reader of colours is a Worker that ends 20 s after the last
  block. While it lives the browser has the memory that it had before.
- **Terminal lines** (`screen_delta` in `lib/serve.py`): the server compares two screens for each viewer. A page that is
  older than the server gets whole screens.
- **Spectator** (`lib/wyc_mount.py`): with no viewer and no change, a look comes at the moment when a
  state can change with time, and every 10 s. No state is late because of this.
- **agy host** (`lib/agy.py`): one ssh and one Python stay on each host while the dashboard runs.
- **Session store** (`lib/analyze.py`): no cost found. The rows are the same.
