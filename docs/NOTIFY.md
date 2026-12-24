# Phone pings of cc and agy sessions

The dashboard sends one ping when it is your turn in a session. This file tells you how it works
and what to do when a ping is missing.

## How it works

1. Claude Code writes each finished turn to the transcript of the session, on disk.
   The kernel tells the dashboard when a transcript or a session record changes (`lib/fswatch.py`), and
   `lib/turnwatch.py` reads the new lines at once. It also reads all sessions every 3 seconds. Thus a
   lost event makes a ping 3 seconds late, but the ping is not lost.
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
| A dialog holds the session | Ping immediately, or after 4 seconds if the transcript does not say what the dialog asks |
| A usage limit or an API error | Ping |
| The session continued by itself, and its message asks you for something | Ping, one time for each question. An open question comes again after 30 minutes if a later message repeats it |
| The session continued by itself, and no work remains | Ping after 12 seconds of rest |
| The session continued by itself, and work remains | Silence, until the session is quiet for 3 minutes. Then a ping "still working", 30 minutes or more after the last ping of that session |
| You wrote to the session after the turn, or you interrupted it | Silence |
| Claude took your next message from its queue before the turn ended | Silence. The session waits for that turn 3 seconds maximum |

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

Five or more sessions that are due at the same time become one ping. For this, a ping that is due less than
3 seconds after another ping waits until no more come for 0.5 seconds (3 seconds maximum).

Tap a ping to open its session on the dashboard. The session card also shows a question that has no answer yet.

## Devices

| Device | How | Limit |
|---|---|---|
| Android | ntfy app, with "Instant delivery" on for the topic | None |
| iPhone, iPad (iOS 16.4 or later) | The web page of the ntfy server on the home screen (web push) | None |
| Windows, macOS, Linux | The web page of the ntfy server in Chrome, Edge, Firefox or Safari (web push) | The browser must run |
| iPhone, iPad | ntfy app | ntfy.sh wakes the app approximately 250 times a day |

Web push needs a server of your own with `web-push-public-key`, `web-push-private-key`, `web-push-file` and
`web-push-email-address` (`ntfy webpush keys` makes the keys). To set up a device for web push:

1. Open the web page of the server. On an iPhone or iPad, open it in Safari, select **Share**, then
   **Add to Home Screen**. Close Safari and open the new icon.
2. Select **Subscribe to topic**. Enter the topic, then the user name and the password.
   Do not open the link of the topic: that page stays empty, because it does not ask for the password.
3. Select **Settings**. Set **Background notifications** to **Enabled**, and permit notifications.
4. Open the page again at least one time in 55 days. The server removes a device that did not open it for 60 days.

For the ntfy app on an iPhone, the wakes are kept for questions and answers: after 150 pings in a day (UTC), the
"still working" pings do not wake that app (`UPDATE_WAKES` in `lib/serve.py`). They are in its list, and all other
devices get them immediately.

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
