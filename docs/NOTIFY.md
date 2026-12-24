# Phone pings of cc and agy sessions

The dashboard sends one ping when it is your turn in a session. This file tells you how it works
and what to do when a ping is missing.

## How it works

1. Claude Code writes each finished turn to the transcript of the session, on disk.
   `lib/turnwatch.py` reads the new lines every 3 seconds and finds the finished turns.
2. `lib/turnwatch.py` (`decide`) selects ping or silence for each turn. See the table.
3. `lib/ccpings.py` writes the decision to `$CLANKER_DATA/pings.db` (`lib/pingledger.py`). The key is
   the message ID of the turn. Thus each turn gets one decision, and a restart continues at the same line.
4. `CcNotifier` in `lib/serve.py` sends each ping that is due. If the send fails, it tries again every
   15 to 30 seconds until the server accepts the ping.
5. The watchdog compares the finished turns with the database once each minute.
   `clanker alert check` (cron, every 15 minutes) does the same check from outside the dashboard.

The registry status is not the source. It stays `shell` while a background command runs, and
`busy` while an agent runs.

| Event | Result |
|---|---|
| The session answered your message | Ping, also when work continues |
| A dialog holds the session | Ping immediately |
| A usage limit or an API error | Ping |
| The session continued by itself, and its message asks you for something | Ping, one time for each question. An open question comes again after 30 minutes if a later message repeats it |
| The session continued by itself, and no work remains | Ping after 12 seconds of rest |
| The session continued by itself, and work remains | Silence, until the session is quiet for 3 minutes. Then a ping "still working", 30 minutes or more after the last ping of that session |
| You wrote to the session after the turn, or you interrupted it | Silence |

A question is a repeat when it has the same words as an earlier question (`_asked_before` in `lib/turnwatch.py`).
When there is doubt, it is a new question. To stop the "still working" pings, add `still working` to `CLANKER_NTFY_MUTE`.

## agy sessions

agy sessions use the same rule, database, sender and watchdog. Only the reader is different: `lib/agypings.py`.

- The source is the transcript of the conversation on the agy host. One ssh call for each host waits there for new
  lines, 8 seconds maximum (2 seconds while a turn has no decision). Nothing is installed for this on the host.
- agy writes no line that confirms the end of a turn. The state that agy gives to its status line confirms it.
- The database keeps the place read for each conversation (`agy://<host>/<conversation>`). A turn that ends while the
  dashboard is off, or while the host does not answer, gets its ping later.
- `CLANKER_AGY_NTFY_MUTE` mutes agy pings. If it is not set, `CLANKER_NTFY_MUTE` applies to them too.

## More than one ping at a time

Five or more sessions that are due at the same time become one ping.

Tap a ping to open its session on the dashboard. The session card also shows a question that has no answer yet.

## A ping is missing

1. Read the decisions. Each turn has a row with its reason. The argument is a part of the session name,
   and you can omit it:

   ```bash
   python3 lib/pingledger.py clanker-cc
   ```

2. If the status is `skip`, the rule selected silence. Change `needs_you` or `asks` in `lib/turns.py`,
   and add the message to `tests/test_turns.py`.
3. If the status is `due`, the ntfy server did not accept the ping. Read the dashboard log.
4. If there is no row, the watchdog raises the alert `pings-missed` and sends a ping.

`CLANKER_NTFY_MUTE` is a regular expression. A ping with a title that matches is not sent, and its
row has the status `dropped`. The database keeps rows for 14 days.

## Why there is no hook

A `Stop` hook gives the same event no earlier than the transcript does (measured on 2026-12-23 with
Claude Code 2.1.354). It does not run after an API error. A session that did not load the hook is
silent, and a hook event is lost when the receiver does not run.
