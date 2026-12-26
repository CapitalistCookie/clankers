# Notification & CLI Compatibility Architecture v2 (Frozen Spec)

Frozen: 2026-12-26 UTC. Applies to all `cc` (Claude Code) and `agy` (Antigravity CLI) sessions,
projects, hosts, and watchdogs. Keep this file and all code free of operator-specific paths,
LAN addresses, or hostnames (`ci/publint.sh` law 5).

## 1. Channel Topology (2-Topic Split + Loopback Publish)

- `CLANKER_NTFY_SERVER`: base URL of the `ntfy` server (loopback `http://127.0.0.1:2586` when
  co-hosted with the dashboard; read dynamically at call time per Law 9, honoring `serve.NTFY_SERVER`
  if tests monkeypatch the module attribute).
- `CLANKER_NTFY_TOPIC`: active agent-session fleet topic (`topic_kind = "sessions"`).
- `CLANKER_NTFY_OPS_TOPIC`: production infrastructure, health alerts, sign-in alerts, and
  compatibility-breakage topic (`topic_kind = "ops"`). Falls back to `CLANKER_NTFY_TOPIC` when unset.
- `CLANKER_NTFY_PUBLIC_URL`: optional public HTTPS origin of `ntfy` (if different from
  `CLANKER_NTFY_SERVER`) for client-facing instructions.

## 2. Four-Tier Signal Protocol & `X-Sequence-ID` Lifecycle

Slug helper `seq_slug(sid)`: deterministic 16-char URL-safe `[a-z0-9]` digest (`hashlib.sha1(str(sid).encode()).hexdigest()[:16]`)
so sequence IDs never contain `:` or `/` and work cleanly in `PUT /<topic>/<seq_id>/clear` and `DELETE /<topic>/<seq_id>`.

| Tier | `what` | Title | Priority | Wake / Headers | `seq_id` | Auto-Clear / Supersede |
|---|---|---|---|---|---|---|
| T1 | `decision` | `<name>: decision needed` | `max` | Full wake | `gate-<slug>` | `PUT /<topic>/gate-<slug>/clear` on `dialog_over(sid)` |
| T1 | `error` | `<name>: erroring` | `high` | Full wake | `err-<slug>` | Replaced by next error; cleared on `answered(sid)` |
| T2 | `question` | `<name>: asks you` | `high` | Full wake | `ask-<slug>` | `PUT /<topic>/ask-<slug>/clear` on `answered(sid)`; deletes `upd-<slug>` |
| T2 | `limit` | `<name>: usage limit hit` | `high` | Full wake | `lim-<slug>` | Cleared on `answered(sid)` |
| T3 | `finished` | `<name> finished — your turn` | `default` | Normal wake | `done-<slug>` | Deletes `upd-<slug>` when sent |
| T3 | `answered` | `<name> answered — work goes on` | `default` | Normal wake | `None` | Clears `ask-<slug>` |
| T3 | `milestone` | `<name>: milestone` | `default` | Normal wake (`tags="rocket"`) | `mile-<slug>` | Deletes `upd-<slug>` |
| T4 | `update` | `<name>: update` | `low` | **`Firebase: no`** (always; `0` iOS APNs quota burn) | `upd-<slug>` | In-place replaces prior `upd-<slug>`; `DELETE /<topic>/upd-<slug>` on T2/T3 |

- Never send `UnifiedPush: 1` (which activates binary UnifiedPush distributor mode and fails when
  `subscribers == 0`). Always use `Firebase: no` when `wake=False` (including all `what == "update"`
  messages and any overflow above `UPDATE_WAKES`).

## 3. Ledger Interface Contract (`lib/pingledger.py` ↔ `lib/serve.py`)

- `turns` table schema migration on open (`PRAGMA table_info(turns)`): add `seq_id TEXT` and
  `topic_kind TEXT DEFAULT 'sessions'` via `ALTER TABLE` if absent.
- New tables:
  - `active_seqs (seq_id TEXT PRIMARY KEY, sid TEXT, topic_kind TEXT, kind TEXT, updated_at REAL)`
  - `clears (seq_id TEXT PRIMARY KEY, topic_kind TEXT DEFAULT 'sessions', action TEXT DEFAULT 'clear', due_at REAL, tries INTEGER DEFAULT 0)`
- `Ledger.due(now)` MUST keep its exact 5-tuple return `[(title, prio, tags, body, keys)]` for full
  backwards compatibility with existing callers/tests.
- `Ledger.due_v2(now)` returns `[(title, prio, tags, body, keys, seq_id, topic_kind)]`. When `>= AGGREGATE_FROM`
  sessions aggregate into one ping, `seq_id` is `None` and `topic_kind` is `"sessions"` (unless all rows are `"ops"`).
- `Ledger.sent(keys, now)` marks `turns` sent AND records each row's `seq_id` in `active_seqs` (and
  enqueues `DELETE` in `clears` for `upd-<slug>` whenever `sid` sends `question`, `finished`, or `milestone`).
- `Ledger.answered(sid, since)` drops due turns AND enqueues `clear` for active `ask-<slug>`/`err-<slug>`/`lim-<slug>`
  and `delete` for active `upd-<slug>`.
- `Ledger.dialog_over(sid)` drops due dialog turns AND enqueues `clear` for active `gate-<slug>`.
- `Ledger.clears_due(now)` returns `[(seq_id, topic_kind, action)]` where `due_at <= now`.
- `Ledger.clear_done(seq_id)` removes from `clears` and `active_seqs`.
- `Ledger.clear_failed(seq_id, now, not_before=0.0)` increments `tries` with `BACKOFF` (drops after 5 tries so dead seqs never wedge).

## 4. Exact Turn & State Fixes (`cc` & `agy`)

1. **`agy` `agent_state == "reviewing"` (`lib/agy.py`, `lib/agypings.py`):**
   - `STATE["reviewing"] = "waiting"`.
   - Include `"reviewing"` in `_TURN_PY` `turns_todo` (`("idle", "error", "tool_use", "reviewing")`).
   - In `agy.rows()`, if `payload.get("agent_state") == "reviewing"` and `state in ("done", "waiting")`
     and not `substate`: set `substate = "review"`.
   - In `agypings.Watcher._session()`: remove `not st["end"]["err"]` from the `UNCONFIRMED_BUSY_SECS`
     fallback so error/limit turns always flush; set `done = st["end"]["t"]` (or `max(st["end"]["t"], row_at)`
     bounded to `<= now`, NOT `done = now` unconditionally when `st["end"]["t"]` is valid) so `SETTLE_SECS`
     measures true elapsed rest since the turn finished instead of double-waiting another 12s.
   - In `agypings._FOLLOW_PY`: read `transcript.jsonl` first (falling back to `transcript_full.jsonl`
     only if `transcript.jsonl` does not exist) and track `(file_kind, pos)` or avoid switching mid-stream;
     replace the `time.sleep(0.5)` polling loop on Linux with `ctypes` `inotify` watching `~/.cache/agy-state`
     and the active transcript directory (with 0.5s fallback only if `inotify` is unavailable), waking
     immediately on either transcript write OR `agy-state` transition!
2. **Standing Background Shells (`cc` `status == "shell"`, `agy` `task_count > 0`):**
   - In `lib/turnwatch.py` `decide(turn, st, status, now, status_at=None)`:
     A `status == "shell"` represents a background shell (often a standing dev server per Rule 22).
     When `status == "shell"` and `not went_on` and `not turn["agents"]`:
     - If `turn["human"]` and (`status_at` is None or `status_at <= turn.get("done", turn["t"]) + 2`):
       if `age >= SETTLE_SECS` (or if `status_at` predates the turn start, meaning the shell was already
       standing before this turn!), `running` is `False` (`"finished"`, NOT `"answered — work goes on"`).
     - For wake turns (`not turn["human"]`): once `age >= SETTLE_SECS` with `not went_on` and
       `not turn["agents"]`, `status == "shell"` settles to `running = False` (`"finished"`), rather
       than staying `"update"` forever.
3. **Structured Turn Markers (`lib/turns.py`, `lib/turnwatch.py`):**
   - Explicit line prefixes in assistant text (outside code fences):
     - `NEEDS-YOU: <question>` → `turns.structured_tag(text)` returns `("question", <question>)`
     - `MILESTONE: <summary>` → returns `("milestone", <summary>)`
     - `DONE: <summary>` → returns `("done", <summary>)`
     - `NEXT: <summary>` → returns `("next", <summary>)`
   - Expand `turns.needs_you(text)` to catch imperative operator handoffs in the closing lines:
     `let me know (which|what|if|whether|how|when|where)`, `tell me (which|what|if|whether|how)`,
     `reply with (your|which|what|the|\d|a\b|option)`.
4. **Fast Wakeups (`lib/serve.py`, `lib/ccpings.py`):**
   - `CcNews._transcript` triggers on `b'"turn_duration"'`, `b'"stop_hook_summary"'`, or `b'"isApiErrorMessage"'`.
   - `ccpings.Watcher._session()` schedules `self._later(sid, now, ...)` when `st.get("end")` is
     pending (`end["stopped"] + STOPPED_SECS` and `end["t"] + UNCONFIRMED_SECS`).
   - `serve.py` provides `_notify_wake()` (`asyncio.Event`) pulsed by `AgyNotifier.tick()` and
     `signin` so `_monitor_cc` dispatches new ledger rows immediately (`< 5 ms`).

## 5. All-Platform 1-Tap PWA Web Push (`lib/webpush.py`, `lib/web/sw.js`, `lib/serve.py`, `lib/web/live.js`)

- `GET /sw.js`: serves Service Worker (`Service-Worker-Allowed: /`, `Cache-Control: no-cache`) that:
  - Listens for `push` events (`ntfy` Web Push JSON payload `{event, topic, message_id, sequence_id, title, message, priority, tags, click}`):
    - On `event === "message_delete"` or `event === "message_clear"`: closes matching notifications by `tag: sequence_id || message_id`.
    - On `event === "message"`: calls `registration.showNotification(title, {body: message, tag: sequence_id || message_id, silent: priority <= 2, renotify: priority >= 3, data: {url: click || "/"}})`.
  - Listens for `notificationclick`: closes notification, finds any open Clanker window client, navigates/posts `{type: "clanker-open-session", url}` and focuses it, or `clients.openWindow(url)`.
- `GET /api/webpush/config` (authenticated): queries `ntfy` `/v1/config` and returns
  `{"enabled": bool, "public_key": str, "topics": [sessions_topic, ops_topic]}`.
- `POST /api/webpush/subscribe` (authenticated): accepts browser `PushSubscription` JSON
  `{endpoint, keys: {auth, p256dh}}`, forwards to `ntfy` `POST /v1/webpush` with
  `{endpoint, auth, p256dh, topics: [sessions_topic, ops_topic]}` + `Authorization: Bearer <token>`,
  giving 1-tap encrypted OS Web Push on Android, iOS 16.4+ Home Screen PWA, macOS, Windows, and Linux
  with zero `ntfy` password prompt and zero `250/day` limit.
- `lib/web/live.js`: `toggleBrowserNotifications()` automatically registers `/sw.js` + `pushManager.subscribe`
  when Web Push is enabled on the server, falling back gracefully to tab `Notification` when unavailable.

## 6. Fleet-Wide Structural Hooks & CLI Upgrade Breakage Canary

- **`hooks/harness/daemon-shell-guard.py`** (wired into `pretooluse-bash-dispatch.sh` + `synccmd.py` + `agy_setup.py`):
  - Denies Bash commands that launch known standing dev servers/tunnels (`vite`, `next dev`, `uvicorn`,
    `gunicorn`, `http.server`, `socat`, `tailscale serve/funnel`, `ssh -N/-L/-R`) as raw background
    subshells (`run_in_background: true` in `tool_input` or trailing unguarded `&` outside `systemd-run` / subshell test cleanup),
    instructing `systemd-run --user --unit=<project>-dev ...`. Includes `--selftest` and standard `hook_err` header.
- **`hooks/harness/turn-structure-gate.py`** (called by `hooks/harness/iron-law-check.sh` on `Stop` for both `cc` and `agy`):
  - Blocks **at most once per transcript size/step** (state marker in `$TMPDIR` / `$CLANKER_DATA/raw/turn-gate-seen`) on:
    1. **Ghost wait:** message ends promising `"I'll report back when..."` / `"waiting for the background job..."` / `NEXT:`
       when `CLANKER_ACTIVE_JOBS` / subagent state shows no background job or subagent was started in the turn tail.
    2. **Buried direct operator question:** earlier paragraph contains a direct operator permission/choice question
       (`"Should I deploy..."`, `"May I delete..."`, `"Which option do you prefer..."`) while the last 4 lines contain
       no `?`, no `NEEDS-YOU:`, and no `AskUserQuestion`/`ask_question` call.
  - Includes `--selftest` and standard `hook_err` header.
- **`lib/compat_watch.py` (`clanker doctor --compat` + `alerts.py` check):**
  - Passive 5-surface live contract checks (`0` LLM tokens):
    1. `cc` registry `status` vocabulary + required keys (`sessionId`, `status`, `cwd`).
    2. `agy` `agent_state` vocabulary (`STATE` keys) + statusline required keys (`conversation_id`, `context_window`) on non-empty sessions.
    3. Transcript schema & hook/statusline liveness (transcript advancing while statusline/readers stall).
    4. `ntfy` transport health (`/v1/health`, `/v1/config` webpush check, active delivery failures).
    5. Hook sync parity (`synccmd` local drift check).
  - Version-fingerprint tracking (`$CLANKER_DATA/compat_state.json`) for `claude --version` and remote `agy --version`:
    when a binary version changes (or on `clanker doctor --compat`), verifies CLI flags (`--help`) and schema compatibility;
    on any failure writes `$CLANKER_DATA/compat/latest-break.md`, raises critical alert `compat-break`, and sends a
    `max`-priority `ops` ping linking straight to `#s=clanker-cc`.
