"""When a due ping goes out (owner 2026-11-30: "do the pings but make them bullet proof").

For the remote `agy` sessions. The pings of Claude Code sessions do not pass here since
2026-12-23: their ledger is on disk (lib/pingledger.py, docs/NOTIFY.md).

The notifier (lib/serve.py _monitor_agy_step) decides WHEN a session's wait earns a
ping: an observed working→waiting edge, a 12 s debounce (none for a dialog, an error
or a usage limit), once per episode. This
decides what happens to a ping that is due, so that none is lost and none is noise:

- muted      a title matching CLANKER_NTFY_MUTE (the operator's "your turn|fanned
             out") is never sent and never retried
- duplicate  the same (title, body) for the same session within DEDUPE_S is dropped:
             a status flap, or a session that wakes and settles on the same question,
             pings once
- burst      at most BURST pings per BURST_WINDOW_S across the fleet; the rest are
             held and go out as ONE ping when the window ends ("3 more need you: …")
- retry      a delivery that failed (network, 5xx) is tried again RETRY_AFTER_S later,
             RETRIES times at most, while the session still waits; a held or retried
             ping of a session that works again is dropped (its wait is over)

Pure and clock-driven (every method takes `now`), so the policy is tested without a
server, a tmux or a phone. State lives in memory: a dashboard restart seeds every
waiting session as already pinged (_monitor_agy_step), so nothing bursts after one.
"""
import os
import re

DEDUPE_S = 4 * 3600
BURST = 4
BURST_WINDOW_S = 120
RETRIES = 4
RETRY_AFTER_S = 30
PRIORITY = ["min", "low", "default", "high", "urgent", "max"]      # ntfy's, lowest first


def muted(title):
    """True when CLANKER_NTFY_MUTE (a regex, read at call time) matches the title."""
    rx = os.environ.get("CLANKER_NTFY_MUTE", "")
    if not rx:
        return False
    try:
        return re.search(rx, title) is not None
    except re.error:
        return False                      # a broken regex never silences the fleet


class PingGate:
    def __init__(self, dedupe_s=DEDUPE_S, burst=BURST, window_s=BURST_WINDOW_S,
                 retries=RETRIES, retry_after_s=RETRY_AFTER_S):
        self.dedupe_s, self.burst, self.window_s = dedupe_s, burst, window_s
        self.retries, self.retry_after_s = retries, retry_after_s
        self.last = {}                    # sid -> {(title, body): ts delivered}
        self.recent = []                  # ts of delivered pings (the burst window)
        self.held = {}                    # sid -> ping held by the burst cap
        self.retry = {}                   # sid -> (ping, attempts, next ts)
        self.held_since = None

    # ── a ping that is due ──────────────────────────────────────────────────
    def offer(self, sid, ping, now):
        """'send' | 'muted' | 'duplicate' | 'held' for ping = (title, priority, tags, body)."""
        title, _prio, _tags, body = ping
        if muted(title):
            return "muted"
        seen = self.last.get(sid, {}).get((title, body))
        if seen is not None and now - seen < self.dedupe_s:
            return "duplicate"
        self.recent = [t for t in self.recent if now - t < self.window_s]
        if len(self.recent) >= self.burst:
            self.held[sid] = ping
            self.held_since = self.held_since or now
            return "held"
        return "send"

    def sent(self, sid, ping, now, count=True):
        """A ping was delivered (count=False: a member of an aggregate already counted)."""
        title, _p, _t, body = ping
        self.last.setdefault(sid, {})[(title, body)] = now
        if count:
            self.recent.append(now)
        self.retry.pop(sid, None)
        for k in [k for k, t in self.last[sid].items() if now - t >= self.dedupe_s]:
            del self.last[sid][k]

    def delivered(self, members, now):
        """Every member {sid: ping} of a delivered ping (single or aggregate) is recorded."""
        for i, (sid, ping) in enumerate(members.items()):
            self.sent(sid, ping, now, count=i == 0)

    def undelivered(self, members, now, not_before=0.0):
        """A ping failed: a single one is retried; an aggregate's members are held again
        for the next window (a member that works again meanwhile drops out)."""
        if len(members) == 1:
            sid, ping = next(iter(members.items()))
            return self.failed(sid, ping, now, not_before)
        self.held.update(members)
        self.held_since = max(now, not_before - self.window_s)
        return True

    def failed(self, sid, ping, now, not_before=0.0):
        """A delivery failed: try again later (not before a quota mute lifts)."""
        _p, n, _t = self.retry.get(sid, (ping, 0, 0))
        if n + 1 > self.retries:
            self.retry.pop(sid, None)
            return False                  # given up: the monitor logs it
        self.retry[sid] = (ping, n + 1, max(now + self.retry_after_s, not_before))
        return True

    # ── every loop ──────────────────────────────────────────────────────────
    def settle(self, sid):
        """The session works again (or is gone): its held or retried ping is over."""
        self.held.pop(sid, None)
        self.retry.pop(sid, None)
        if not self.held:
            self.held_since = None

    def forget(self, sid):
        self.settle(sid)
        self.last.pop(sid, None)

    def due(self, now):
        """[(ping, members)] to send now — members {sid: its own ping}: retries whose
        time came, and the held pings as ONE aggregate once the burst window passed."""
        out = [(ping, {sid: ping}) for sid, (ping, _n, at) in list(self.retry.items()) if at <= now]
        if self.held and self.held_since is not None and now - self.held_since >= self.window_s:
            members = dict(sorted(self.held.items()))
            self.held.clear()
            self.held_since = None
            if len(members) == 1:
                out.append((next(iter(members.values())), members))
            else:
                prio = max((m[1] for m in members.values()),
                           key=lambda x: PRIORITY.index(x) if x in PRIORITY else 2)
                body = "\n".join(f"{n}: {m[3]}"[:160] for n, m in list(members.items())[:8])
                more = f"\n(+{len(members) - 8} more)" if len(members) > 8 else ""
                out.append(((f"{len(members)} sessions need you", prio, "bell", body + more), members))
        return out
