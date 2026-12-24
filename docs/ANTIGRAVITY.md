# Antigravity CLI (`agy`) sessions on CT 132 — facts, rulings, as built

Status 2026-12-08: one grammar for both agents (`clanker open|new [cc|agy] …`; `clanker agy …` is its shorthand)
and every agy session's name ends in `-agy` (`model4301-agy`, `pentest-agy`) — `docs/UNIFIED-SESSIONS.md`. The
names in §3–4 below are the names before that day.

Status 2026-11-29: agy has no accounts (one login per host); `clanker cc <project> a3` / `clanker agy <project>`;
project discovery on the host (sections 2 and 3). Section 4 is the walk of 2026-11-20, as it was then.
Status 2026-11-20: built, tested and walked against CT 132 (`gemini`, 192.168.1.132, agy 1.5.13). Request from the
operator, relayed by the model4301 lead (model4301-c8). This replaces the research draft of the first session
(gemini-ui, closed): its claims were checked against Google's docs (below; two were wrong or open). Its timestamps
were not reliable either: it placed CT checks at "08:0x UTC" in a file written at 07:35 UTC.

## 1. Facts, checked against antigravity.google/docs (read 2026-11-20) and the live CT

| Topic | Fact | Source |
|-------|------|--------|
| Install | `curl -fsSL https://antigravity.google/cli/install.sh \| bash` → `~/.local/bin/agy`; flags `--skip-aliases --skip-path`; background self-updater, `AGY_CLI_DISABLE_AUTO_UPDATE=true` turns it off | getting-started, install, cli/troubleshooting |
| Auth | OS keyring (Linux Secret Service/dbus). Over SSH the CLI prints an authorization URL; the person signs in and pastes the code back. Locked keyring: `failed to retrieve token: secret keyring is locked` (fix: a D-Bus session and an unlocked keyring daemon) | install, cli/troubleshooting |
| Other auth | `"modelProvider": "gemini"` in settings.json + `GEMINI_API_KEY`; or ADC with `AGY_ADC_AUTH=true`. No plan quota | install |
| Several accounts on one box | **Not documented**: no config-dir, HOME or profile option; "Signing in on one local surface shares your credentials across your local environment" | install |
| Settings | `~/.gemini/antigravity-cli/settings.json`; agy rewrites it at startup (0600, default-valued keys dropped, unknown keys kept) | cli/using, settings |
| Transcripts | Docs disagree (prose: `~/.gemini/antigravity-cli/brain/…`; examples: `~/.gemini/antigravity/brain/…`). **Live payload on agy 1.5.13: `transcript_path` = `~/.gemini/antigravity/brain/<conversation>/.system_generated/logs/transcript.jsonl`.** **agy 1.5.20 (2026-11-30) writes `~/.gemini/antigravity-cli/brain/<conversation>/…/transcript.jsonl` while the payload still names `antigravity/brain`.** One JSON object per step: `source` (MODEL, SYSTEM …), `type` (PLANNER_RESPONSE, CHECKPOINT, GENERIC …), `content`, `status`; the last answer is the newest MODEL PLANNER_RESPONSE with content — clanker reads it for done/waiting (lib/turns.py) | hooks, cli/statusline, CT 132 |
| Resume | `agy -c` (`--continue`), `agy --conversation <id>`; TUI `/resume`, `/fork`, `/rewind`; history scoped to the cwd | cli/commands/resume, cli/conversations |
| Quota | `/usage` (`/quota`) is an interactive panel. The only machine-readable quota is the `statusLine`/`title` stdin JSON: `quota` = bucket id → `remaining_fraction` (or `remaining_amount`), `reset_time`, `reset_in_seconds`, `disabled`. A model group has a weekly and a five-hour limit. **agy 1.6.4 also has `agy usage --json`** (no model call, ~2 s; clanker asks it when no session gives a fresh quota, docs/SESSION-ACCOUNTS.md 4b). agy runs the statusLine again for a resize with an old quota, so the script keeps `quota_at`. **Before sign-in the payload has no `quota`, `email`, `plan_tier` or `model`** (CT 132) | cli/commands/usage, cli/statusline |
| statusLine | `{"statusLine": {"type": "command", "command": …}}`; run with `sh -c` on every agent-state change, at most every 300 ms, stopped after 5 s, disabled after 30 failures in a row; stdout is the line. Payload: `agent_state` ∈ idle · working · tool_use · reviewing · authenticating · initializing · error; `tool_confirmation_pending`, `pending_input_count` (queued inputs, not "needs you"), `conversation_id`, `cwd`, `model{id,display_name,effort}`, `context_window{…}`, `terminal_width`, `cost`, `email`, `plan_tier` | cli/statusline |
| Hooks | SessionStart, PreToolUse, PostToolUse, PreInvocation, PostInvocation, Stop; no session-end, permission-request or idle event | hooks; on the host: `~/.gemini/antigravity-cli/builtin/skills/agy-customizations/docs/hooks.md` |
| Prompt box (1.6.4, 2026-12-24) | Ctrl-C does not clear a draft. Ctrl-U does, line by line. `/exit` typed behind a draft goes to the model with it. An empty box can show a grey hint ("Auto mode: …"): that is no draft | live, private session |
| Compaction (1.6.4) | The payload says `working`; only the screen says "Compacting conversation…". The transcript gets a CHECKPOINT when it has ended | live, private session |
| Exit | `/exit` (`/quit`); Ctrl-D on an empty prompt; Ctrl-C twice when nothing runs. **On the sign-in menu `/exit`+Enter picks a menu item; Ctrl-C twice exits** (walk) | cli/reference, CT 132 |
| Policy | FAQ: wrapping `agy` in third-party apps "or automating account rotation" "is not supported under consumer plans"; third-party access "can result in suspension or termination of your account" | faq |

## 2. Operator rulings (relayed by model4301-c8)

- 07:40Z: Antigravity CLI only in CT 132; new account slots for the operator's Google logins (like a1–a4); the MAIN
  clanker on CT 112 drives the CT over ssh and tmux, with no clanker state, code or credentials inside it.
- 07:58Z ("Yes"): slots are **user-picked**, quota shown beside each, **no automatic rotation**; **one Linux user and
  one agy login** on the CT first (one user per slot later, not before the operator says so). agy's status line on the
  CT mirrors Claude's. `clanker open <agy session>` lands inside its tmux on the CT, from the CLI and the web UI.
- 2026-11-29 (owner, direct): "agy doesn't have any accounts, it's already implied make everything unified" —
  replaces the slot rulings above: no g1 … words, no account column or chip for agy; a host has one agy login, its
  ssh user's. One form for both agents: `clanker cc <project> [a1|a2|a3]`, `clanker agy <project>`.

What clanker puts on the CT, since 2026-12-24 (`clanker sync --host`, section "Sync" below): the status line, the hooks and
the boot unit with its list of sessions. Before, it was the status line only. No session data and no credential of clanker
is on the CT.

## 3. As built

**Host entry** (`~/projects/.clanker.yaml`, read at call time; `lib/remote.py`):

```yaml
hosts:
  gemini:
    address: 192.168.1.132
    user: user                     # the host's one agy login (agy has no accounts to pick)
    agent: agy
    projects: {model4301: /home/user/projects/model4301}   # optional; wins over a found directory
    # projects_root: ~/projects    # the default: every directory in it is a project on the host
```

**ssh** (`lib/remote.py`): BatchMode, ConnectTimeout 4 s, a 10 s cap per call, ControlMaster (sockets in
`$XDG_RUNTIME_DIR/clanker-ssh`, else `$CLANKER_DATA/ssh`, else `/tmp/clanker-ssh-<uid>`, only a path under 100
bytes; none → no multiplexing). A host that fails is remembered down for 30 s, so `ls` never waits on it twice.

**Projects on the host** (2026-11-29): every directory in the host's `projects_root` (default `~/projects`;
`null` turns it off) is a project there, listed in the same ssh call that reads the panes; the `projects:` map
adds or overrides names. Before, only the map counted, so only model4301 could start agy and the other projects
ran agy by hand in a window of `model4301-2`. A session's project is its tmux `session_path` (where clanker
started it), not a pane's current directory. A project that exists only on this box is refused with the
`ssh … 'git clone <origin> ~/projects/<name>'` line that puts it there.

**One form for both agents** (owner, 2026-11-29: "clanker cc/agy project a1/a2/a3", then "agy doesn't have any
accounts"): `clanker cc <project> [a1|a3…] [name]` is `open` (with a name: `new`) for Claude Code on this box;
`clanker agy <project> [name]` goes to the project's agy session on its host (the one a person was in last when
there are several; a picker on a terminal), else starts one. A session's own name opens it. A Claude account word
with agy is refused, naming both forms; the old g1 … words are refused everywhere (never taken for a name); `cc`
never opens an agy session. `open`, `new` and `close` stay as they were. With several agy hosts, the host is the
one that has the project (a picker on a terminal when more than one does).

**Sessions** (`lib/agy.py`). Convention (owner, 2026-11-20): `clanker new agy [project] [name]` — the agent word,
no prefix in the name; the AGENT column (`cc` / `agy`) and a chip on each dashboard card say which. Names are the
project's or the words given, unique across this box and the hosts: a local session or project name gets -2, -3 …
(so the first agy session of model4301 is `model4301-2` while the local Claude session `model4301` runs). clanker
knows its sessions on the CT by the tmux session option `@clanker_slot` it sets at start; the CT's other tmux
sessions are not listed.

| Command | What it does |
|---------|--------------|
| `clanker agy [project\|session] [name] [-d] [--resume [id]]` | the project's agy session on its host: attach (agy starts again in a kept shell); none → `new agy`; with a name: that session (or name-2 …), started if missing; several → the one last used (a picker on a terminal); no word → the project you are in, when the host has it |
| `clanker new agy [project] [name] [-d] [--resume <conversation>]` | `tmux -u new-session -d -s model4301-2 -c <dir> -e LANG=C.UTF-8 'set -m; agy; exec $SHELL -l'` + `set-option @clanker_slot agy` (the marker clanker knows its sessions by; sessions started before 2026-11-29 hold `g1`), as the host's user; waits ≤ 10 s to see agy running; then attaches (unless `-d`). `new agy a3` is refused |
| `clanker open model4301-2 [--resume [id]]` | `ssh -t user@192.168.1.132 'tmux -u attach-session -t =model4301-2'` replaces the process (from inside tmux: nested, detach with prefix twice + d). When agy has exited and the session is its kept shell, agy starts again in it first (the line is typed into the shell only), as `open` starts Claude in a kept shell; `--resume` while agy runs is refused |
| `clanker close model4301-2 [-y] [--force]` | same rules as a Claude session (working → refused without --force; -y without a terminal); at rest: C-c, `/exit`, Enter; signing in / anything else: Ctrl-C twice; fallback Ctrl-C twice; then kill-session; names the conversation to resume |
| `clanker ls [agy\|cc] [--json]` | AGENT column (`cc` / `agy`; the host after the project: `model4301  (on gemini)`); ACCT `-` for agy; `ls agy` / `ls cc` filter by agent; one `agy` row per host in the account table with 5H/7D used (1 − remaining, tightest bucket of each kind), resets, email, "not signed in"; an unreachable host is a line, not a hang |
| `clanker resurrect` | also for the agy hosts: each session of the boot map (`$CLANKER_DATA/agy-boot.json`, on this box; `new`, `open`, rename and the dashboard write it, `close` removes) that its host has lost comes back as a shell in its directory. `clanker open <name>` starts agy in it. At a boot of the host, the unit of `sync --host` does the same |
| `clanker sync --host gemini [--apply]` | checks (exit 1 on drift) or installs the three parts of the section "Sync". `--apply` writes only what differs |

**Launch** (owner, 2026-11-20: "cc conventions such as --resume … launch with --dangerously-skip-permissions and
always proceed"): every session runs `agy --dangerously-skip-permissions --settings
'{"toolPermission":"always-proceed","artifactReviewPolicy":"always-proceed"}'` — the settings for that session only,
never saved. agy validates both (toolPermission ∈ always-proceed · request-review · strict · proceed-in-sandbox;
artifactReviewPolicy ∈ always-proceed · agent-decides); its /settings panel then shows "Tool Permission
always-proceed (overridden by dangerously-skip-permissions)" and "Artifact Review always proceeds". A host entry's
`launch: {args: […], settings: {…}}` replaces the defaults. `--resume <id>` → `agy --conversation <id>`; bare
`--resume` → `agy --continue` (the newest conversation in that directory): agy 1.5.13 has no picker flag, its picker
is `/resume` inside agy, and `agy -i /resume` is NOT a picker — agy takes it as a task (probe 2026-11-20, stopped).

**State**: the statusline writes its stdin payload with `$TMUX_PANE`, `CLANKER_SLOT` and the time to
`~/.cache/agy-state/<pane>.json`; one ssh call per host user lists the panes (`tmux list-panes -a`) and those files.
A payload older than its pane's session is ignored (pane ids are reused). Mapping: idle → waiting; working, tool_use,
reviewing → working; initializing → starting; authenticating, error, or `tool_confirmation_pending` → decision; an
unknown word → working (never at rest); agy running without a payload → unknown.

**Status line on the CT** (`scripts/agy-statusline.py`): Claude's rows, order and ANSI colours —
`[CTX] [5H] [7D]` + sparkline · `[IN] [OUT] [CACHE]` · model · effort · cost · agent state (⚠ confirm, queued) ·
`user@gemini` · cwd · branch · plan · email (a `·slot` only for sessions started before 2026-11-29, which hold `CLANKER_SLOT=g1`). Width from the payload's `terminal_width`.

**Web UI** (`lib/serve.py`, `lib/web/live.js`): `/api/status` reads the hosts in an executor thread while it reads the
local panes; every card carries an agent chip (`cc`, or `agy` with the host in its tooltip); agy cards (decision/ctx/5h/7d chips; no account chip: `account.single`); the account strip shows `agy@gemini`.
**New Session** (2026-11-29, owner: "make it so new session can start agy and cc"): an Agent picker (cc | agy,
agy offered when the registry has a host). agy: the projects come from `GET /api/projects?agent=agy` (the hosts'
projects, one ssh read each); no account row, no bare shell; `POST /api/session/new {agent: "agy", project,
name?, host?}` runs `agy.start` on the host that has the project (an account, a shell, a taken name or a project
on no host is refused); the page opens it over ssh at once (PTY on a phone too: the page marks the sessions it
started, before the status list has them)
with its meters, "not signed in" and the email. Opening a card attaches over ssh (`RemotePtyBridge`: `ssh -t … tmux
-u attach` in a PTY, nothing created on either tmux); on a phone too (the reader and capture view read this box's tmux
and Claude transcripts, so agy has the PTY only); no account-switch button on agy cards.

**Pareto gate** (2026-12-23, global rule 35; the operator: "a standing rule for all cc and agy session ... make sure
it's enforced"): `~/.gemini/GEMINI.md` holds the rule, and agy reads it again before each turn, so running sessions
get it. `~/.gemini/config/hooks.json` runs `hooks/harness/pareto-gate.py` for `Stop` and for `PreToolUse` of `invoke_subagent`: first
from a copy made by hand (`~/.gemini/config/hooks/pareto-gate.py`), and from the hooks of "Sync" after their install.

**Sync** (2026-12-24, `lib/agy_setup.py`). The old version of a config file stays as `<file>.bak-clanker-<UTC>`; other keys stay.

| Part | Files on the host | Switch |
|---|---|---|
| status line | `~/.gemini/antigravity-cli/clanker-statusline.py` (= `scripts/agy-statusline.py`) | key `statusLine` in `~/.gemini/antigravity-cli/settings.json` |
| hooks | `~/.gemini/config/clanker/`: `agy-hook.py`, the hook scripts of Claude Code, `registry.yaml` (names and archetypes) | key `clanker` in `~/.gemini/config/hooks.json`, agy's global hooks. The entries `pareto-gate` and `clanker-brief-gate` get `"enabled": false` |
| sessions | `~/.config/clanker/agy-sessions.sh`, `~/.config/systemd/user/clanker-agy-sessions.service` | `systemctl --user enable`, not start: it runs at the next boot |

- Hooks: `hooks/agy-hook.py` changes agy's payload to that of Claude Code, runs the same scripts and changes the answer back. Its data
  is in `~/.cache/clanker-agy/data`, its errors in `raw/health/` there; `clanker doctor` shows them. An error stops nothing.
- Two gates answer in agy's words. `watch-gate.py` refuses a `schedule` whose `CronExpression` fires more often than each 30 minutes
  (`MaxIterations` 1 is a one-shot, and is allowed). `subagent-tier-gate.py` refuses a brief without a model in Claude Code; in agy the
  brief runs, and the agent gets a note before its next model call.
- Skills: agy has no skill tool. `clanker alert check` counts each read of a `SKILL.md` in the transcripts, for `clanker skills`.
- GPU gate: `gpu-vm-guard.py` and `harness.env` go only to a host that has the program `gpu-train`. The gate logs in to the
  GPU host for each python command that names it, and a host without `gpu-train` has no access.
- Sessions: `new`, `open`, rename and `close` write the script again (as `~/.tmux-startup.sh` on this box). The script makes a
  plain shell for each mapped session that is not there. It never starts agy (operator rule of 2026-09-24 for Claude).
  tmux-continuum restores its saved sessions when the server starts, but only when it counts at most one process, besides the
  server, whose command begins with `tmux`. Thus the script waits until no plugin runs, brings back one session (this can start
  the server, with the full path of tmux, which is not counted), waits again, and then brings back what is still missing.
  Result with copies of the host's files (2026-12-24): when the script starts the server, the restore ran 10 times of 10. When
  something else starts the server, continuum can count its own `tmux set-option` and restore nothing, also without this script
  (11 of 17 starts). Then the mapped sessions come back as shells, and a session that is not in the map does not.
  `KillMode=process` keeps the tmux server when the unit stops. The user must have linger (`loginctl enable-linger`): the
  check says so when it is off. A host without systemd does not get this part: run `clanker resurrect` there after a reboot.

## 4. Walk (2026-11-20, CT 132, agy 1.5.13, not signed in)

| Step | Result |
|------|--------|
| `sync --host gemini` / `--apply` / again | drift (placeholder `statusline.sh`, enabled false) → installed (sha cb434c09…) → "in sync (agy 1.5.13, python 3.13.5)" |
| `new g1 model4301 -d` | session on the CT; agy's sign-in menu; status line `… · sign in` / `user@gemini·g1 · ~/projects/model4301 · ⎇ main` |
| `ls` | `agy-model4301  agy@gemini  g1  decision  model4301`; `g1 … not signed in`; 0.40–0.55 s (local fleet alone 0.35 s) |
| `open agy-model4301` in a real terminal | attached to the CT's tmux (`tmux list-clients`: `attached,focused,UTF-8`), agy's screen |
| `close` on the sign-in screen | first version: `/exit`+Enter chose "Google OAuth", refused after 20 s → fixed; now ~1 s |
| dev dashboard (loopback, private tmux), Chromium desktop and 390 px phone | card `agy-model4301 · agy@gemini · g1 · ⚠ decision · ctx 0%`; strip `g1@gemini 5h ? 7d ? 1 session not signed in`; tap → agy's sign-in screen over ssh in xterm; no page errors |

Convention walk (08:3xZ): the session was renamed `agy-model4301` → `model4301-2` (tag set); `clanker new agy model4301
-d` → `model4301-3` on the CT; `clanker open model4301-3` in a real terminal → CT client `attached,focused,UTF-8`;
`clanker close model4301-3 -y` → closed; `clanker ls agy` → `model4301-2  agy  g1  decision  model4301  (on gemini)`.

Faults the walk found and fixed: the pane read as `bash` (the `sh -c` wrapper led the process group → `set -m`); in
CT 132's `LANG=C` ssh sessions tmux prints tabs in `-F` output as `_` (→ separator `|:|`, `tmux -u`); a long
`CLANKER_DATA` made ssh refuse the ControlPath (→ short socket dir).

**Incident during the walk** (08:04:36Z): stopping the walk's private tmux with `TMUX_TMPDIR=… tmux kill-server` from
inside the live tmux killed the box's server ($TMUX wins). Sessions restored; `hooks/harness/tmux-server-guard.py`
(dispatcher gate 5, commit 2bafa28) now denies it; global rule 5 and LESSONS.md carry the rule.

## 5. Open

- Signed in (08:3xZ, the operator): plan_tier "Google AI Pro"; quota buckets seen: `gemini-5h`, `gemini-weekly`,
  `gemini-argon-wtu-weekly`, `3p-5h`, `3p-weekly` (all classified by "5h"/"weekly"; 5H/7D show the tightest of each
  kind; `clanker ls --json` lists every bucket). First figures: 5H 60 %, 7D 17 %.
- (Closed 2026-11-29: agy has no accounts.) Was: one Linux user per slot; each user then needs its own
  keyring/D-Bus session on the CT (gemct) and `clanker sync --host gemini --apply` installs the status line for it.
- Transcripts (`~/.gemini/antigravity/brain/…/transcript.jsonl`): read once a conversation exists and its line shape
  is seen.
- (Closed.) Pings: `docs/NOTIFY.md`. Chat: `docs/MOBILE-READER.md`. All features, cc against agy: `docs/PARITY.md`.
- Tailnet (rule 28): CT 132 is its own tailnet node `gemini` with its dev serve on `https://gemini.tail596b0c.ts.net/`
  (in-CT `tailscale serve`); jmjboxindex already lists it (discovery, card `gemini-web`, kind device). tsname is not
  needed for a remote CT; card text/owner can be set in infra `tools/jmjboxindex/extra.json` `overrides`. agy
  sessions have no web UI of their own: they show in the clanker dashboard.
