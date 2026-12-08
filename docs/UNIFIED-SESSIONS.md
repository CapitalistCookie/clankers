# One syntax to create and open sessions, cc and agy — handoff brief (2026-12-08)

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

## A way to start

1. Show the operator a one-page grammar: a table of intent → command, e.g. one shape
   `clanker <verb> [agent] <target> [slot] [name]` against agent-first `clanker <agent> [verb] …`, with how every
   current form maps to it.
2. Settle with the operator: what `open` does when nothing runs there; whether a slot on `open` may move a running
   Claude; how names work across agents (a suffix, an agent prefix, one name space or two); whether `cc` and `agy`
   stay verbs.
3. Then build, test, walk it live (CT 132 for agy), and ship as 9446c41 was: origin and forge, then
   `clanker publish --push`, then restart the dashboard and check healthz.
