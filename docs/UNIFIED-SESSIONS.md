# One syntax to create and open sessions, cc and agy (2026-12-08)

Status: decided with the operator and built on branch `unified-sessions` (see Decisions, Spec, As built).
The sections up to Constraints are the handoff brief as it was written.

Operator, 2026-12-08: "creating a unified cli syntax for creating new and opening session for both cc and agy using
clanker because the entire system is fragmented right now". Mode: **go back and forth** — propose a grammar, settle it
with the operator, then build. Do not build before the operator has picked.

## What exists (main @ 9446c41, deployed)

| Command | What it does now |
|---|---|
| `clanker open <project\|session> [a1…]` | cc: attach; or start Claude in a kept shell; or start the project's session; a slot MOVES a running Claude to that account. An agy session's name opens it too. `open agy [x]` = `agy [x]`; `open -` = the previous session; no word: a picker (terminal) or the last one |
| `clanker new [cc\|agy] [a1…] [project] [name]` | another session; cc is the default; agy runs on the host that has the project |
| `clanker cc [new\|open] <project\|session> [a1…] [name]` | = `open`; with a name, or `new`, = `new` |
| `clanker agy [new\|open] <project\|session> [name]` | the project's agy session on its host (the one used last), else a new one; `new` = always new |
| hidden | `work` (= open), `attach`, `scratch` (= new), `tmux add`, `init` (legacy) |
| web | New Session form: Agent cc \| agy, project, name, account (cc only) |

Code: `bin/clanker` — `cmd_open`, `cmd_new`, `cmd_cc`, `cmd_agy`, `_agy_place`, `_new_agy`, `_start_agy`, `_open_agy`,
`_words` (slot words; refuses the old g1…), `_take_agent`; `lib/session_flow.py` (resolve_new, session_name, keep,
close); `lib/newsession.py` (spawn, attach); `lib/agy.py` (start, relaunch, attach, rows, projects);
`lib/serve.py` (`handle_session_new`, `_session_new_agy`). Specs: `docs/SESSION-ACCOUNTS.md` §4c–4d (the CLI
conventions), `docs/ANTIGRAVITY.md` §2–3. Tests: `tests/test_cli_ux.py`, `tests/test_agy.py`,
`tests/test_session_accounts.py`.

## Where it is fragmented (evidence)

- The operator's shell history (12-06): `clanker open agy`, `clanker new agy pentest`, `clanker new agy model pentest`
  and `clanker agy new model4301 pentest` failed; only `clanker new agy model4301 pentest` worked. 9446c41 makes those
  forms work, but by adding aliases, not by one grammar.
- Several ways to say one thing: `open X a3` / `cc X a3` / `work X`; `new agy X` / `agy new X`. Word order is free
  (agent, slot and project anywhere) except where it is not: for `agy` the first other word is the project, for
  `new` it may be the session's name.
- `open` means "go there", and it may also START (a project with no session) or MOVE accounts (a slot on a running
  Claude): three effects in one verb.
- Two project lists: cc = clanker's registry on this box; agy = the folders under `~/projects` on CT 132 (music-bot
  and jang-mo-jib exist only there, clanker only here).
- Names are unique across this box and the hosts, so model4301's first agy session is `model4301-2`, and
  `open model4301` always lands in cc.
- Accounts: cc needs a slot (asked on a terminal, exit 2 in a script); agy has none (a1/g1 are refused).
- Differences behind the syntax (review of 12-08): opening agy from inside tmux nests tmux (cc switches the client);
  agy never pings (the notifier watches local Claude panes only); agy sessions are not in the boot map; agy's state
  can sit at "unknown"; a bare `--resume` is a picker for cc but `--continue` for agy; every agy command costs an ssh
  read of the host.

## Constraints

- Repo law 6: one verb per job; extend a verb rather than add one; the lifecycle verbs are create / adopt / open /
  new / close.
- Repo law 11: every Claude launch names the slot the user selected and goes through newsession; CLAUDE_CONFIG_DIR is
  set or unset on every launch.
- `docs/SESSION-ACCOUNTS.md` §4d (clig.dev): results on stdout, messages on stderr, `-q`, `--json`, exact names in
  scripts, forgiving names on a terminal; exit 2 for usage, 1 for a failure.
- Old forms keep working, or fail with a message that names the new form: scripts and other projects' CLAUDE.md use
  `clanker open <project> <slot>`.
- Global rule 31: build what is agreed, nothing beyond it.

## Decisions (operator, 2026-12-08)

| # | Question | Decision |
|---|---|---|
| D1 | Shape | Verb first. `clanker cc\|agy [open\|new] …` is a shorthand: it is rewritten to `clanker open\|new cc\|agy …` before anything runs (one code path). `cc` and `agy` stay in the help as the shorthand. |
| D2 | `open` when nothing runs | It starts the session (cc and agy). |
| D3 | A slot on `open` when Claude runs on another account | It moves Claude, after a y/n question on a terminal. A script needs `-y`. |
| D4 | A word that is no project (`new agy pentest`) | On a terminal, one question: create the project on that agent's machine and start the session there; inside a project here, the question also offers "a session with that name in this project". A script never creates a project: exit 2, both commands printed. Same for cc. |
| D5 | Names | Every session name ends in its agent: `-cc` or `-agy`. The sessions that run now are renamed in place, and nothing that runs in them may be affected ("non-negotiable"). |
| D6 | Crosswork | All three: (a) cc and agy sessions on one project at the same time; (b) a project on one machine can be opened by the other agent (clone through its git remote, offered); (c) move work from one agent to the other on the same project. |

## Spec

### Grammar

```
clanker open  [cc|agy] [<project|session>|-] [<name>] [a1…] [-y]
clanker new   [cc|agy] [<project>] [<name>] [a1…]
clanker close <session>
clanker ls    [cc|agy] [a1…]
clanker cc|agy [open|new] …      = clanker open|new cc|agy …   (default verb: open)
```

- `cc`, `agy` and a slot word can stand anywhere. The other words are, in order: the target, then the name.
- A slot is for cc only. A slot with agy: exit 2.

### Names (D5)

- A session name is `<base>-<agent>`; when taken, `<base>-2-<agent>`, `<base>-3-<agent>`. The base is the name
  given, else the project's name. A given name that already ends in its agent is kept; one that ends in the other
  agent is refused (exit 2).
- One name space across this box and the agy hosts (as before), so `close`, `ls` and the dashboard need no agent.
- A person may type the base: `open pentest` finds `pentest-agy`. When `review-cc` and `review-agy` both exist,
  a terminal asks; a script gets exit 2 ("name the agent").
- A shell session that is not an agent session (`new --shell`, a shell outside every project) has no suffix. When
  `open` starts cc in a kept shell whose name has no suffix, the session is renamed to `<name>-cc` first.
- An old name that was renamed still resolves (`open model4301-2` → `music-bot-agy`, a message says so).

### Which agent, which session

- No agent word: a session name → its own agent. A project here → cc. A project only on an agy host → agy.
- `open [agent] <project>`: the agent's session of the project: `<project>-<agent>`, else the project's only
  session of that agent, else a choice on a terminal (a script gets the one used last), else D2: it starts
  `<project>-<agent>`.
- `open [agent] <project> <name>`: that session (`<name>-<agent>`), started in the project when it does not exist.
- `new` always starts another session, except that a name that exists is opened (as before).

### Crosswork (D6)

- (a) Both agents on one project: the suffix keeps the names apart; `open cc|agy <project>` picks that agent's
  session; `ls` and the dashboard show both.
- (b) A project only on the other machine: on a terminal, clanker offers to clone it there through its `origin`
  remote, then registers it (here: `clanker adopt`) and starts the session. No remote, or a script: exit 1 with the
  commands to run.
- (c) Move work: `open <agent> <session of the other agent>`. On a terminal, after a y/n: the source checkout must
  be clean and pushed (else exit 1 with the git commands; clanker never commits for you); the source session is
  closed (`close`: the conversation stays on disk); the destination checkout pulls (`--ff-only`); the
  destination agent's session of the project opens. Only files move: the two agents cannot share a conversation.

## Migration (D5: the sessions that run now)

`scripts/migrate_session_names.py` (dry run by default; `--apply`; `--only NAME`; `--skip NAME`):

- It renames only a session where an agent runs NOW: here, a session where Claude Code runs → `<name>-cc`; on an agy
  host, a clanker session where agy runs → `<name>-agy` (a default name `<project>-N` is named after the project agy
  works in, and tagged `@clanker_project` when that is not where it started).
- It does not rename plain shells, dashboard terminals or any other session. The audit of 2026-12-08 found four
  sessions that outside supervisors target by name (two recreate theirs when it is missing). A kept shell gets its
  `-cc` name when `open` starts Claude in it, and only when it is in the boot map (clanker's own).
- Each rename is in place (`tmux rename-session`): no process restarts; attached terminals and dashboard terminals
  stay. `session_flow.rename_local` holds the switch/close locks of both names and the boot-map lock, moves the boot
  entry, `open -` history and the last-new-session file, and records old → new (`/data/clanker/session-renames.json`).
  The script then checks that the new name holds the same pane ids and pane pids, and that the old name is gone.
- An old name still works: `open`, `close`, the dashboard's view and terminal (also a reconnect), its monitor (no
  "vanished mid-work" ping) and the lease holders (`CLANKER_SESSION` of a running Claude keeps its first name).
- Order: land the code and restart the dashboard first (the running dashboard must know the rename record), then
  the dry run, then `--apply`.
- After the renames: take a new reboot baseline (infra `rebootctl`), whose last one holds the old names.

## As built (branch unified-sessions)

- `bin/clanker`: `_agent_first` (the rewrite in `main`), `cmd_open` → `_open_target` / `_open_named` /
  `_open_project` / `_open_local` / `_open_agy_project`, `_move_account` (D3), `cmd_new` → `_new_in` /
  `_new_unknown_word` (D4) / `_new_no_project`, crosswork `_clone_here`, `_clone_there`, `_create_there`,
  `_move_work` (D6); `close` and `remove` find the new names; the grouped help shows one Sessions block.
- `lib/session_flow.py`: `agent_of`, `strip_agent`, `with_agent`, `unique_name`, `session_name(project, label,
  agent)`, `rename_local`, `renames`, `record_rename`, `names_of`; the boot map's writes take `boot_map_lock`
  (`lib/tmux_manager.py`).
- `lib/agy.py`: `new_name` → `-agy`; `rename` (in place, tag, project); `@clanker_project` in the pane read.
- `lib/serve.py`: names from the New Session form end in their agent; the view, the terminal, the bridge's
  window-size restore, the monitor and the lease reconciler follow a rename (`_renamed_to`, `_rekey`).
- `lib/fleet.py`: a typo of a name without its suffix suggests the session (`swx` → `Sw-cc`).
- Tests: `tests/test_unified_sessions.py` (names, rename in place, a kept shell renamed when Claude starts, D3,
  agy rename with its project, work moved agy → cc, the migration); the session tests take the new names.

## A way to start

1. Show the operator a one-page grammar: a table of intent → command, e.g. one shape
   `clanker <verb> [agent] <target> [slot] [name]` against agent-first `clanker <agent> [verb] …`, with how every
   current form maps to it.
2. Settle with the operator: what `open` does when nothing runs there; whether a slot on `open` may move a running
   Claude; how names work across agents (a suffix, an agent prefix, one name space or two); whether `cc` and `agy`
   stay verbs.
3. Then build, test, walk it live (CT 132 for agy), and ship as 9446c41 was: origin and forge, then
   `clanker publish --push`, then restart the dashboard and check healthz.
