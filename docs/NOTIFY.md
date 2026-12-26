# Phone and browser pings of cc and agy sessions

The dashboard sends one ping when it is your turn in a session, collapses progress updates in place,
and clears stale prompts automatically when you answer. This file tells you how the v2 notification
and compatibility pipeline works and what to do when a ping is missing.

## Channel topology (2-topic split and loopback publish)

The notifier splits traffic across two `ntfy` topics and publishes directly to a co-hosted loopback
server (`CLANKER_NTFY_SERVER`, for example `http://127.0.0.1:2586`), avoiding public proxy hops and
rate limits on outbound publishes:

- `CLANKER_NTFY_TOPIC` (`topic_kind = "sessions"`): active `cc` and `agy` session turns, questions,
  milestones, permission dialogs, usage limits, and progress updates.
- `CLANKER_NTFY_OPS_TOPIC` (`topic_kind = "ops"`, falling back to `CLANKER_NTFY_TOPIC` if unset):
  infrastructure health alerts, new dashboard sign-ins, and CLI compatibility-break alerts (`compat-break`).
- `CLANKER_NTFY_PUBLIC_URL`: optional public HTTPS address of the `ntfy` server when client setup
  instructions differ from the loopback `CLANKER_NTFY_SERVER`.

All environment variables are read at call time (repo Law 9).

## How it works

1. Claude Code writes each finished turn to the transcript of the session on disk.
   The kernel tells the dashboard when a transcript or a session record changes (`lib/fswatch.py`,
   triggering on `turn_duration`, `stop_hook_summary`, or `isApiErrorMessage`), and `lib/turnwatch.py`
   reads the new lines at once. Pending `stop_hook_summary` / unconfirmed ends schedule exact timer
   callbacks, and a periodic sweep also checks all sessions every 3 seconds.
2. `lib/turnwatch.py` (`decide`) selects the tier, title, or silence for each turn, including
   standing background-shell (`status == "shell"`) settling and explicit structural turn markers.
3. `lib/ccpings.py` and `lib/agypings.py` commit the decision, deterministic `X-Sequence-ID`, and
   `topic_kind` to `$CLANKER_DATA/pings.db` (`lib/pingledger.py`) in one SQLite transaction with the
   transcript byte offset. `AgyNotifier.tick()` and `signin` pulse `_notify_wake()` (`asyncio.Event`)
   so new ledger rows dispatch in `< 5 ms`.
4. `CcNotifier` in `lib/serve.py` drains `Ledger.due_v2()` and `Ledger.clears_due()`, publishing
   with `X-Sequence-ID` and retrying failed sends every 15 to 30 seconds until accepted.
5. The in-process watchdog and `clanker alert check` (cron, every 15 minutes) audit finished turns
   against `$CLANKER_DATA/pings.db` and run the 5-surface CLI compatibility canary (`lib/compat_watch.py`).

## Four-tier signal protocol and `X-Sequence-ID` lifecycle

Every session `sid` maps to a URL-safe 16-character SHA-1 slug (`seq_slug(sid)` in `lib/pingledger.py`)
so sequence IDs work cleanly in `X-Sequence-ID`, `PUT /<topic>/<seq_id>/clear`, and `DELETE /<topic>/<seq_id>`.

| Tier | `what` | Title | Priority | Wake / Headers | `seq_id` | Auto-clear / supersede |
|---|---|---|---|---|---|---|
| T1 | `decision` | `<name>: decision needed` | `max` | Full wake | `gate-<slug>` | `PUT /<topic>/gate-<slug>/clear` when dialog closes (`dialog_over`) |
| T1 | `error` | `<name>: erroring` | `high` | Full wake | `err-<slug>` | Replaced by next error; cleared on `answered(sid)` |
| T2 | `question` | `<name>: asks you` | `high` | Full wake | `ask-<slug>` | `PUT /<topic>/ask-<slug>/clear` on `answered(sid)`; deletes `upd-<slug>` |
| T2 | `limit` | `<name>: usage limit hit` | `high` | Full wake | `lim-<slug>` | Cleared on `answered(sid)` |
| T3 | `finished` | `<name> finished — your turn` | `default` | Normal wake | `done-<slug>` | Deletes `upd-<slug>` when sent |
| T3 | `answered` | `<name> answered — work goes on` | `default` | Normal wake | `None` | Clears `ask-<slug>` |
| T3 | `milestone` | `<name>: milestone` | `default` | Normal wake (`rocket`) | `mile-<slug>` | Deletes `upd-<slug>` |
| T4 | `update` | `<name>: update` | `low` | `Firebase: no` (always) | `upd-<slug>` | Collapses prior `upd-<slug>` in place; deleted on T2/T3 or `answered` |

- `Firebase: no` is sent whenever `wake=False` (all `update` pings and any overflow past `UPDATE_WAKES`),
  preventing iOS APNs quota burn without triggering binary UnifiedPush distributor errors (`UnifiedPush: 1`
  is never sent).
- Sequence clear/delete retries back off and drop after 5 attempts (`CLEAR_MAX_TRIES = 5`) so dead
  sequence IDs never wedge the queue.
- Five or more sessions due together aggregate into one summary ping (`seq_id = None`, routed to `ops`
  only if all aggregated rows are `ops`, otherwise `sessions`).

These events remain silent:

- You wrote to the session after the turn, or you interrupted it.
- The same error or usage limit repeats while the session continues on its own.
- The session continued by itself, wrote no text message, and work remains.
- Intermediate assistant text before a `tool_use` within a still-running turn (the ping fires when the turn ends).

A question is a repeat when it shares the same words as an earlier unanswered question (`_asked_before`
in `lib/turnwatch.py`); an open question re-notifies as `asks you` after 30 minutes if repeated.
To mute progress updates globally, add `: update` to `CLANKER_NTFY_MUTE` (or `my-app-cc: update` for one session).

## Structured turn tags, standing shells, and turn hooks

Assistant replies (outside fenced code blocks) can declare explicit closing tags recognized by
`turns.structured_tag()` and `turnwatch.decide()`:

- `NEEDS-YOU: <question>` — forces T2 `question` (`<name>: asks you`) with `<question>` as body.
- `MILESTONE: <summary>` — emits T3 `milestone` (`<name>: milestone`, tag `rocket`) while work continues.
- `DONE: <summary>` — attaches `<summary>` to the T3 `finished` ping when the turn settles at rest.
- `NEXT: <running job>` — documents the active background job on intermediate `update` turns.

`turns.needs_you()` also detects closing imperative handoffs (`let me know which/what/if/whether/...`,
`tell me which/what/if/whether/how...`, `reply with your/which/what/the/...`).

Standing background shells and turn discipline are enforced across both `cc` and `agy`:

- **Standing shell settling (`lib/turnwatch.py`):** when `status == "shell"` comes from an already-standing
  background process (`status_at` predates the turn) or a wake turn settles for `SETTLE_SECS` (12 s) with no
  next turn or pending background agents, `decide()` settles to `finished` rather than staying `update` forever.
- **`hooks/harness/daemon-shell-guard.py` (PreToolUse Bash gate 7):** denies launching standing dev servers
  or tunnels (`vite`, `next dev`, `uvicorn`, `gunicorn`, `python3 -m http.server`, `socat`,
  `tailscale serve/funnel`, `ssh -N/-L/-R`) as raw background subshells instead of
  `systemd-run --user --unit=<project>-dev ...`. Ephemeral one-liner tests with `trap ... EXIT` or `kill` pass.
- **`hooks/harness/turn-structure-gate.py` (Stop hook via `iron-law-check.sh`):** nudges at most once per turn
  when an earlier direct operator question is buried outside the closing 4 lines without `?`, `NEEDS-YOU:`,
  or `AskUserQuestion`/`ask_question`, or when closing lines promise `"I'll report back when..."` / `NEXT:`
  with zero background jobs launched in the turn tail (ghost wait).

## New sign-ins and ops alerts

Each new dashboard sign-in records a high-priority ping on `topic_kind = "ops"` (`clanker: new sign-in`)
naming the account, browser, OS, and (behind Cloudflare) country and address. Tapping it opens the
sign-out controls. Failed sign-ins send nothing. Add `new sign-in` to `CLANKER_NTFY_MUTE` to mute it.

## agy sessions

`agy` sessions share the same ledger, 4-tier protocol, Web Push pipeline, and watchdog via `lib/agypings.py`:

- `STATE["reviewing"]` maps to `"waiting"` (`substate = "review"` in `agy.rows()` and included in `_TURN_PY`
  `turns_todo`), so sessions awaiting artifact/plan review show at rest instead of stuck `working`.
- One persistent SSH follower per `agy` host (`_FOLLOW_PY` in `lib/agypings.py`) reads compact
  `transcript.jsonl` first (falling back to `transcript_full.jsonl` only when compact is absent, tracking
  `(pos, kind)` so stream positions never cross files) and uses Linux `ctypes` `inotify` over
  `~/.cache/agy-state` and active transcript log directories for immediate wakeup on either transcript
  writes or `agy-state` transitions.
- Unconfirmed error/limit turns flush reliably after `UNCONFIRMED_BUSY_SECS`, and `done` anchors to the
  turn timestamp (`st["end"]["t"]`) rather than `now` so `SETTLE_SECS` never double-waits.
- `CLANKER_AGY_NTFY_MUTE` mutes `agy` pings independently (falling back to `CLANKER_NTFY_MUTE` when unset).

## All-platform 1-tap PWA Web Push (`🔔` bell)

The dashboard bridges browser Web Push directly to the co-hosted `ntfy` server (`lib/webpush.py`,
`lib/web/sw.js`, `lib/web/live.js`) so every platform gets encrypted OS notifications in one tap with
zero separate `ntfy` password prompt and zero 250/day cap:

- `GET /sw.js` serves the root-scoped Service Worker (`Service-Worker-Allowed: /`, `Cache-Control: no-cache`).
  On `push` events (`message`), it displays OS notifications tagged by `sequence_id || message_id`
  (`silent` for `priority <= 2`, `renotify` for `priority >= 3`); on `message_clear` or `message_delete`,
  it closes matching notifications automatically; on `notificationclick`, it focuses an existing dashboard
  window (`clanker-open-session`) or opens the target `#s=<session>` URL.
- `GET /api/webpush/config` (authenticated) queries loopback `ntfy` `/v1/config` and returns
  `{"enabled": bool, "public_key": str, "topics": [sessions_topic, ops_topic]}`.
- `POST /api/webpush/subscribe` (authenticated, same-origin, rejected with `403` on untrusted `foreign`
  sessions) validates public `https://` `{endpoint, keys: {auth, p256dh}}` (rejecting `http://`, loopback,
  and private/RFC1918 addresses) and registers both `[sessions_topic, ops_topic]` at `ntfy` `POST /v1/webpush`
  using server-side bearer auth; `POST /api/webpush/unsubscribe` removes the endpoint from `ntfy` and
  `$CLANKER_DATA/webpush-devices.json` (`0600`) on mute or **Sign out and erase**.

| Device | Recommended setup | Limit |
|---|---|---|
| Android (Chrome / installed PWA) | Tap the dashboard `🔔` bell (or use the `ntfy` app with Instant delivery) | None |
| iPhone, iPad (iOS 16.4+) | Open dashboard in Safari → **Share** → **Add to Home Screen** → open icon → tap `🔔` | None |
| Windows, macOS, Linux | Open dashboard (or installed PWA) in Chrome, Edge, Firefox, or Safari → tap `🔔` | Browser running |
| iPhone, iPad (`ntfy` native app) | Subscribe to topics in `ntfy` app (`Firebase: no` protects wake quota on `update`) | ~250 APNs wakes/day via `ntfy.sh` |

When Web Push is unavailable on the server, the `🔔` bell falls back gracefully to in-tab Web `Notification`.

## Interactive `ntfy Setup` tab (`/#ntfy`)

Open **`ntfy Setup`** in the dashboard's top tab bar (or deep-link directly to `/#ntfy`) to inspect
live delivery health, enroll a device, send end-to-end test pings, or copy self-hosted deployment
snippets:

- `GET /api/ntfy/setup` (authenticated) returns live non-secret diagnostics (`configured`,
  `server_internal`, `server_public`, `base_url`, `sessions_topic`, `ops_topic`, `ops_split`,
  `token_configured`, `mute_cc`, `mute_agy`, `ntfy_healthy`, `webpush_enabled`, `webpush_topics`,
  `stream_subscribers` from loopback `CLANKER_NTFY_METRICS_URL`, `webpush_subscribers`,
  `subscriber_warning` when a split topic lacks an attached stream or Web Push device, and
  read-only `ledger` `{due_count, last_sent_at}`). Secret tokens are never exposed.
- `POST /api/ntfy/test` (authenticated, `{"kind": "sessions" | "ops"}`) dispatches an immediate
  end-to-end test notification to the configured `sessions` or `ops` topic and checks live
  subscriber coverage (`warning` + `stream_subscribers`) so unsubscribed `ops` topics surface
  an actionable warning instead of a false-positive green delivery toast.
- 1-tap `Open App` (`ntfy://<host>/<topic>`) deep-link buttons on both topic cards open the
  native Android/iOS `ntfy` app with the self-hosted server and topic pre-selected (preventing
  accidental subscriptions to public `ntfy.sh`), alongside interactive `Android` / `iOS / iPad` /
  `Desktop` pills and a 3-step self-hosted `ntfy` + systemd runbook.

## What a tap opens

`lib/web/onetab.js` keeps a single dashboard tab when you tap a notification: the newly opened view
preserves any unsent draft text while closing older background dashboard tabs that have single-step
history and no unsent draft.

**Back** closes an open session panel and returns to the fleet list (`CloseWatcher` on mobile).

To install the PWA on Android (one time):

1. Open the dashboard in Chrome and sign in.
2. Open the browser menu (three dots) → **Add to Home screen** → **Install**.
3. Tap the `🔔` bell in the dashboard header and allow notifications.

## 5-surface CLI compatibility and upgrade canary (`clanker doctor --compat`)

`lib/compat_watch.py` validates five live runtime contracts with zero LLM tokens (on `clanker doctor --compat`
and during `clanker alert check`):

1. **`cc-registry`:** Claude Code session registry required keys (`sessionId`, `cwd`) and `status` vocabulary.
2. **`agy-state`:** Antigravity `agent_state` vocabulary (`STATE` keys) and statusline keys (`conversation_id`, `context_window`).
3. **`transcript-liveness`:** `cc` and `agy` JSONL record types and reader/statusline advancement when transcripts grow.
4. **`ntfy-transport`:** loopback `ntfy` `/v1/health`, `/v1/config` Web Push readiness, and stale undelivered ledger rows.
5. **`hook-sync`:** `clanker sync` parity between repo hooks and installed hooks.

It also tracks `claude --version` and remote `agy --version` in `$CLANKER_DATA/compat_state.json`. When a CLI
upgrade changes version or breaks any surface/flag contract, it writes `$CLANKER_DATA/compat/latest-break.md`,
raises critical alert `compat-break`, and dispatches a `max`-priority `ops` ping linking straight to `#s=clanker-cc`.

## A ping is missing

1. Inspect recent ledger decisions (pass part of a session name, or omit for all):

   ```bash
   python3 lib/pingledger.py clanker-cc
   ```

2. Check compatibility and transport health:

   ```bash
   clanker doctor --compat
   ```

3. If a turn row is `skip`, read its reason column; if a question was classified as `update`, extend
   `needs_you` or `asks` in `lib/turns.py` and add a case to `tests/test_turns.py`.
4. If a row stays `due`, inspect `journalctl -u clanker-dashboard.service` and `ntfy` health.
5. If a finished turn has no row after 2 minutes, the watchdog raises `pings-missed` on the `ops` topic.

`CLANKER_NTFY_MUTE` is a regular expression; matching titles mark rows `dropped`. Ledger history is kept for 14 days.

## Why delivery reads transcripts instead of a Stop hook

A `Stop` hook fires no earlier than the transcript write (measured with Claude Code 2.1.354), does not run
on API errors, misses sessions started without the hook, and drops events if the receiver is restarting.
Stop hooks are used for turn-quality coaching (`iron-law-check.sh`, `pareto-gate.py`, `turn-structure-gate.py`),
while `$CLANKER_DATA/pings.db` + transcript readers guarantee at-least-once notification delivery.
