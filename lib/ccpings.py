"""The pings of Claude Code sessions: from finished turns to rows of the ledger.

  Watcher.step(registry, now, names)   read what is new, decide, commit (blocking: run
                                       it in a thread); with part=True of some sessions only
  Watcher.again                        when only time can change a decision that waits
  lib/turnwatch.py  what a finished turn is, and whether it is the operator's turn
  lib/pingledger.py the rows, the delivery state, the watchdog

Every session with a live registry record counts: in a tmux pane, a `claude --bg` job, a
terminal outside tmux. One session that raises is reported and skipped; its place in the
transcript is not moved, so the next step reads the same entries again.
"""
import copy
import os
import re

from pingledger import seq_id_for, seq_slug
import turns
import turnwatch

GONE_SECS = 600            # an ended session's transcript is read for so long after its record went
SAVE_SECS = 60             # the place read is stored so often when no turn ended
TICK_SAVE_SECS = 30        # the heartbeat (pingledger.TICK_STALE_SECS is 6 times that)
DIALOG_TEXT_SECS = 4       # the dialog's tool call reaches the transcript a moment after the status
TITLES = {                 # what -> (title, priority, tags), for cc and agy
    "finished": ("{} finished — your turn", "default", "robot"),
    "answered": ("{} answered — work goes on", "default", "speech_balloon"),
    "milestone": ("{}: milestone", "default", "rocket"),
    "update": ("{}: update", "low", "hammer_and_wrench"),
    "question": ("{}: asks you", "high", "question"),
    "decision": ("{}: decision needed", "max", "warning"),
    "limit": ("{}: usage limit hit", "high", "hourglass_flowing_sand"),
    "error": ("{}: erroring", "high", "rotating_light"),
}
_LABEL_RX = re.compile(r"[^\w .:@/#+-]+")
_AUTO_SEQ = object()


def label(rec, names=None):
    """What the operator calls the session: its tmux session, else its own name."""
    name = (names or {}).get(rec.get("pane_id")) or rec.get("tmux_session")
    return name or " ".join(_LABEL_RX.sub(" ", str(rec.get("name") or "")).split())[:60] or f"bg-{rec.get('pid')}"


def ping_row(key, sid, name, t_end, by, what, body, reason, now, seq_id=_AUTO_SEQ, topic_kind="sessions"):
    title, prio, tags = TITLES[what]
    return {"key": key, "sid": sid, "name": name, "t_end": t_end, "by": by, "status": "due", "reason": reason,
            "title": title.format(name), "prio": prio, "tags": tags, "body": (body or "")[:400], "decided_at": now,
            "seq_id": seq_id_for(what, sid) if seq_id is _AUTO_SEQ else seq_id,
            "topic_kind": topic_kind or "sessions"}


def note_row(key, name, title, prio, tags, body, now, seq_id=None, topic_kind="sessions"):
    """A ping that no turn stands for (a session vanished, panes parked at a dialog, ops alert)."""
    return {"key": key, "sid": key, "name": name, "t_end": now, "by": "notifier", "status": "due", "reason": "event",
            "title": title, "prio": prio, "tags": tags, "body": body, "decided_at": now,
            "seq_id": seq_id, "topic_kind": topic_kind or "sessions"}


def decide_all(st, found, status, now, sid, name, muted, nothing_said, status_at=None):
    """Judge the finished turns `found` and those that waited: (ledger rows, turns that wait on)."""
    rows, waiting, ends = [], [], st.pop("wait", []) + found
    for turn, later in zip(ends, ends[1:]):
        turn["next"] = turn["next"] or later["by"]       # a whole turn passed since
    for turn in ends:
        verdict, reason, what, ask = turnwatch.decide(turn, st, status, now, status_at=status_at)
        if verdict == "wait":
            waiting.append(turn)
        elif verdict == "ping":
            body = ask or turns.last_line(turn["text"]) or nothing_said
            if what == "update":                             # what it reports, and what comes next
                body = "\n".join(dict.fromkeys((turns.first_line(turn["text"]), body)))
            rows.append(ping_row(turn["key"], sid, name, turn["t"], turn["by"], what, body, reason, now))
        else:
            rows.append({"key": turn["key"], "sid": sid, "name": name, "t_end": turn["t"], "by": turn["by"],
                         "status": "skip", "reason": reason, "body": turns.last_line(turn["text"])[:120],
                         "decided_at": now})
    if waiting:
        st["wait"] = waiting
    for row in rows:
        if row["status"] == "due" and muted(row["title"]):
            row.update(status="dropped", reason="muted")
    return rows, waiting


class Watcher:
    def __init__(self, ledger, on_fault=None, muted=None):
        self.ledger = ledger
        self.on_fault = on_fault or (lambda name, exc: None)
        self.muted = muted or (lambda title: False)
        self.readers = {p: r for p, r in ledger.readers().items() if "://" not in p}    # agy's: lib/agypings.py
        self.saved = {}                  # path -> when its state was last stored
        self.paths = {}                  # sessionId -> transcript path
        self.recs = {}                   # sessionId -> its record, as last seen
        self.again = {}                  # sessionId -> when to look at it again: only time changes the answer
        self.pending = True              # some ping is due and not delivered
        self.ticked = 0.0
        last = ledger.meta("tick_at")
        self.installed = ledger.meta("installed_at")
        # an unknown transcript: only what ended since the notifier last ran is news (a
        # resumed session's file starts with its old turns)
        self.since = max(self.installed, (last or 0) - 60)

    def step(self, registry, now, names=None, part=False):
        """One pass over all sessions; `part`: `registry` has only those with news. Returns the
        number of rows committed."""
        n, live, self.pending = 0, set(), self.ledger.pending()
        sids = set()
        for rec in registry:
            sid = str(rec.get("sessionId") or "")
            if not sid or str(rec.get("entrypoint") or "").startswith("sdk"):
                continue                 # a `claude -p` run has no operator who waits
            sids.add(sid)
            self.recs[sid] = rec
            self.again.pop(sid, None)
            try:
                p = self._path(rec, sid)
                if p:
                    live.add(p)
                    status_at = ((rec.get("statusUpdatedAt") or 0) / 1000) or None
                    n += self._session(p, sid, label(rec, names), rec.get("status"), now, status_at=status_at)
                n += self._dialog(rec, sid, label(rec, names), now)
            except Exception as e:
                self.on_fault(label(rec, names), e)
        for sid in set(self.recs) - sids if not part else ():
            self.recs.pop(sid, None)
            self.again.pop(sid, None)
        for p, (sid, name, _st, seen) in list(self.readers.items()) if not part else ():
            if p not in live and now - seen < GONE_SECS:
                try:
                    n += self._session(p, sid, name, None, now, seen=seen)
                except Exception as e:
                    self.on_fault(name, e)
        if now - self.ticked >= TICK_SAVE_SECS:
            self.ticked = now
            self.ledger.tick(now)
        return n

    def _path(self, rec, sid):
        p = self.paths.get(sid)
        if not p or not os.path.isfile(p):
            p = turns.transcript_path(rec)
            if p:
                self.paths[sid] = p = os.path.realpath(p)
        return p

    def _session(self, p, sid, name, status, now, seen=None, status_at=None):
        known = self.readers.get(p)
        st = copy.deepcopy(known[2]) if known else turnwatch.first_read(p)   # kept only when committed
        pos, human_t = st["pos"], st["human_t"]
        found = turnwatch.read(st, now, at_rest=status != "busy",
                               on_fault=lambda e: self.on_fault(name, e))
        end = st.get("end")
        if end:
            due_times = [end["t"] + (turnwatch.UNCONFIRMED_SECS if status != "busy" else turnwatch.UNCONFIRMED_BUSY_SECS)]
            if "stopped" in end and end["stopped"]:
                due_times.append(end["stopped"] + turnwatch.STOPPED_SECS)
            self._later(sid, now, *due_times)
        if not known:
            found = [t for t in found if t["t"] >= self.since]
        rows, waiting = decide_all(st, found, status, now, sid, name, self.muted,
                                   "Claude Code is waiting for input", status_at=status_at)
        for turn in waiting:
            self._later(sid, now, *(turn.get("done", turn["t"]) + s for s in (turnwatch.TAKEN_SECS, turnwatch.STATUS_LAG_SECS, turnwatch.SETTLE_SECS)))
        moved = st["pos"] != pos or bool(found)
        if rows or waiting or st["human_t"] > human_t or (moved and now - self.saved.get(p, 0) >= SAVE_SECS) or not known:
            self.ledger.commit(sid, name, st, rows, now if seen is None else seen)
            self.saved[p] = now
        self.readers[p] = (sid, name, st, now if seen is None else seen)
        if st["human_t"] > human_t:
            self.ledger.answered(sid, st["human_t"])
        return len(rows)

    def _later(self, sid, now, *times):
        self.again[sid] = min([t for t in (*times, self.again.get(sid)) if t and t > now], default=now + 1)

    def _dialog(self, rec, sid, name, now):
        """A dialog holds the session (a permission, a question form, a plan): one ping per
        dialog, which statusUpdatedAt tells from the next. A dialog that is gone takes its
        undelivered ping along."""
        at = (rec.get("statusUpdatedAt") or 0) / 1000
        if rec.get("status") != "waiting":
            self.ledger.dialog_over(sid)
            return 0
        key = f"dialog:{sid}:{rec.get('statusUpdatedAt')}"
        if at < self.installed or self.ledger.known(key):
            return 0
        ask = turns.pending_dialog(rec)
        if not ask and now - at < DIALOG_TEXT_SECS:
            self._later(sid, now, at + DIALOG_TEXT_SECS)
            return 0
        why = rec.get("waitingFor")
        body = ask or (f"waiting for: {why}" if why else "Claude is waiting on an approval/choice dialog")
        self.ledger.commit(sid, name, None, [ping_row(key, sid, name, at or now, "dialog", "decision", body,
                                                      "a dialog holds it", now)], now)
        return 1
