"""The delivery record of the pings, cc and agy: one row per finished turn or dialog, on disk.

$CLANKER_DATA/pings.db (SQLite). A turn is decided once: its row is written in one
transaction with the place in the transcript that was read, so a dashboard that stops
anywhere goes on at the same place. A ping that is due stays due until the server took
it: no number of tries ends it, and a restart does not forget it. Only a crash between
the server's 200 and the next statement can send one twice.

  turns     key (message id of the turn, or the dialog), what it was, the verdict and
            its reason, when it ended, when it was sent
  readers   per transcript: the state of lib/turnwatch.py
  meta      installed_at, tick_at and agy_tick_at (the heartbeats of the two readers)

status of a turn: due -> sent | dropped (the operator wrote first, or the mute matches);
skip = decided silent. `missed` rows are the watchdog's own.
"""
import json
import os
import sqlite3
import time

KEEP_SECS = 14 * 86400
BACKOFF = (15, 30)                   # s after a failed send; the last one repeats
AGGREGATE_FROM = 5                   # so many due at once (an outage, a limit for all) are one ping
UNDELIVERED_SECS = 180
TICK_STALE_SECS = 180
MISSED_SECS = 120
PRIORITY = ["min", "low", "default", "high", "urgent", "max"]
_SCHEMA = """
CREATE TABLE IF NOT EXISTS turns (
  key TEXT PRIMARY KEY, sid TEXT, name TEXT, t_end REAL, by TEXT, status TEXT, reason TEXT,
  title TEXT, prio TEXT, tags TEXT, body TEXT, decided_at REAL, due_at REAL,
  tries INTEGER DEFAULT 0, sent_at REAL);
CREATE INDEX IF NOT EXISTS turns_sid ON turns (sid, t_end);
CREATE INDEX IF NOT EXISTS turns_due ON turns (status) WHERE status = 'due';
CREATE TABLE IF NOT EXISTS readers (path TEXT PRIMARY KEY, sid TEXT, name TEXT, state TEXT, seen REAL);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v REAL);
"""


def path():
    return os.path.join(os.environ.get("CLANKER_DATA", "/data/clanker"), "pings.db")


class Ledger:
    def __init__(self, file=None, now=None):
        self.file = file or path()
        os.makedirs(os.path.dirname(self.file), exist_ok=True)
        self.db = sqlite3.connect(self.file, timeout=10, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(_SCHEMA)
        self.db.execute("INSERT OR IGNORE INTO meta VALUES ('installed_at', ?)", (now or time.time(),))

    def close(self):
        self.db.close()

    def meta(self, k):
        r = self.db.execute("SELECT v FROM meta WHERE k = ?", (k,)).fetchone()
        return r["v"] if r else None

    def tick(self, now, k="tick_at"):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (k, now))

    # ── decisions ──
    def readers(self):
        """{transcript path: (sid, name, state, seen)} as last committed."""
        return {r["path"]: (r["sid"], r["name"], json.loads(r["state"]), r["seen"])
                for r in self.db.execute("SELECT * FROM readers")}

    def commit(self, sid, name, state, rows, now):
        """The turns decided from one transcript, and the place read, all or nothing.
        A key that is known stays as it is: a turn is decided once."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self._insert(rows)
            if state is not None:
                self.db.execute("INSERT OR REPLACE INTO readers VALUES (?,?,?,?,?)",
                                (state["path"], sid, name, json.dumps(state), now))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def _insert(self, rows):
        for r in rows:
            self.db.execute(
                "INSERT OR IGNORE INTO turns (key, sid, name, t_end, by, status, reason, title, prio, tags, body,"
                " decided_at, due_at) VALUES (:key,:sid,:name,:t_end,:by,:status,:reason,:title,:prio,:tags,:body,"
                ":decided_at,:decided_at)",
                {"title": None, "prio": None, "tags": None, "body": None, **r})

    def known(self, key):
        return self.db.execute("SELECT 1 FROM turns WHERE key = ?", (key,)).fetchone() is not None

    # ── delivery ──
    def due(self, now):
        """The pings to send now, as [(title, prio, tags, body, [keys])]. Several of one
        session are one ping (the most urgent title, each body); AGGREGATE_FROM sessions
        or more are one ping for all."""
        rows = self.db.execute("SELECT * FROM turns WHERE status = 'due' AND due_at <= ? ORDER BY t_end", (now,)).fetchall()
        per = {}
        for r in rows:
            per.setdefault(r["sid"], []).append(r)
        rank = lambda p: PRIORITY.index(p) if p in PRIORITY else 2
        out = []
        for rs in per.values():
            top = max(rs, key=lambda r: (rank(r["prio"]), r["t_end"]))
            bodies = list(dict.fromkeys(r["body"] or "" for r in rs))
            out.append((top["title"], top["prio"], top["tags"], "\n".join(bodies[-4:]), [r["key"] for r in rs]))
        if len(out) < AGGREGATE_FROM:
            return out
        body = "\n".join(f"{t}: {b}".replace("\n", " ")[:160] for t, _p, _g, b, _k in out[:12])
        more = f"\n(+{len(out) - 12} more)" if len(out) > 12 else ""
        news = all(o[0].endswith(": update") for o in out)
        return [(f"{len(out)} sessions {'have news' if news else 'need you'}", max((o[1] for o in out), key=rank), "bell", body + more,
                 [k for o in out for k in o[4]])]

    def whose(self, keys):
        """(sid, name) of the one session these pings are about, or None for several."""
        got = self.db.execute(f"SELECT DISTINCT sid, name FROM turns WHERE key IN ({','.join('?' * len(keys))})", keys).fetchall()
        return tuple(got[-1]) if len({r["sid"] for r in got}) == 1 else None

    def _set(self, keys, sql, *args):
        self.db.execute(f"UPDATE turns SET {sql} WHERE status = 'due' AND key IN ({','.join('?' * len(keys))})",
                        (*args, *keys))

    def sent(self, keys, now):
        self._set(keys, "status = 'sent', sent_at = ?, tries = tries + 1", now)

    def sent_today(self, now):
        """How many pings went out since midnight UTC, when ntfy.sh counts anew."""
        return self.db.execute("SELECT count(DISTINCT sent_at) FROM turns WHERE sent_at >= ?", (now - now % 86400,)).fetchone()[0]

    def failed(self, keys, now, not_before=0.0):
        n = self.db.execute(f"SELECT max(tries) n FROM turns WHERE key IN ({','.join('?' * len(keys))})", keys).fetchone()["n"] or 0
        self._set(keys, "tries = tries + 1, due_at = ?", max(now + BACKOFF[min(n, len(BACKOFF) - 1)], not_before))

    def answered(self, sid, since):
        """The operator wrote to the session at `since`: a ping for an earlier turn that is
        still on its way is over."""
        self.db.execute("UPDATE turns SET status = 'dropped', reason = 'the operator has written since'"
                        " WHERE sid = ? AND status = 'due' AND t_end < ?", (sid, since))

    def pending(self):
        return self.db.execute("SELECT 1 FROM turns WHERE status = 'due' LIMIT 1").fetchone() is not None

    def dialog_over(self, sid):
        self.db.execute("UPDATE turns SET status = 'dropped', reason = 'the dialog was answered'"
                        " WHERE status = 'due' AND by = 'dialog' AND sid = ?", (sid,))

    def prune(self, now):
        self.db.execute("DELETE FROM turns WHERE t_end < ? AND status != 'due'", (now - KEEP_SECS,))
        self.db.execute("DELETE FROM readers WHERE seen < ?", (now - KEEP_SECS,))


def open_questions():
    """{sessionId: question} of the sessions that asked the operator something and have no
    answer since. The registry says `busy` or `shell` for one whose other work goes on, so
    the session cards ask here. {} when no notifier ever ran."""
    if not os.path.exists(path()):
        return {}
    db = sqlite3.connect(f"file:{path()}?mode=ro", uri=True, timeout=2)
    try:
        return {sid: body for sid, body, _t in db.execute(
            "SELECT t.sid, t.body, max(t.t_end) FROM turns t JOIN readers r ON r.sid = t.sid"
            " WHERE t.title LIKE '%: asks you' AND t.t_end > coalesce(json_extract(r.state, '$.human_t'), 0)"
            " GROUP BY t.sid")}
    finally:
        db.close()


# ─── the watchdog ─────────────────────────────────────────────────────────────

def last_turn_end(transcript, tail=512 * 1024):
    """(t, message id) of the last turn end in a transcript, found without the parser of
    lib/turnwatch.py: the last line that has "turn_duration", and the last main-thread
    assistant line before it. None when the tail has none."""
    import turnwatch
    with open(transcript, "rb") as f:
        f.seek(max(0, os.path.getsize(transcript) - tail))
        lines = f.read().split(b"\n")
    end = None
    for ln in reversed(lines):
        want = b'"assistant"' if end else b'"turn_duration"'
        if want not in ln:
            continue
        try:
            e = json.loads(ln)
        except ValueError:
            continue
        if e.get("isSidechain"):
            continue
        if end is None and e.get("subtype") == "turn_duration":
            end = turnwatch.when(e)
        elif end and e.get("type") == "assistant":
            return end, (e.get("message") or {}).get("id")
    return None


def check(ledger, registry, now, transcript_path, agy_rows=None):
    """What the notifier failed to do, as [(key, session, text)]; each is told once.

    Two witnesses that share nothing with the notifier's own reading:
      - `promptedAt` in Claude Code's registry: when the operator last wrote. A session
        that came to rest after it and has no row since then lost an answer (also when
        the transcript format changed and the reader sees nothing).
      - the last "turn_duration" line of the transcript: a turn end without a row.
    And the notifier's own record: a due ping that is not delivered, a heartbeat that stopped."""
    out, installed = [], ledger.meta("installed_at") or 0
    tick = ledger.meta("tick_at")
    if now - max(tick or 0, installed) > TICK_STALE_SECS:
        out.append((f"missed:tick:{int(tick or installed)}", "notifier",
                    f"the notifier has not run for {int((now - (tick or installed)) / 60)} min"))
    for rec in registry:
        sid, name = str(rec.get("sessionId") or ""), rec.get("tmux_session") or rec.get("name") or "?"
        if not sid or str(rec.get("entrypoint") or "").startswith("sdk"):
            continue
        prompted, rest = (rec.get("promptedAt") or 0) / 1000, (rec.get("statusUpdatedAt") or 0) / 1000
        if (rec.get("status") in ("idle", "shell") and prompted > installed and rest > prompted
                and now - rest > MISSED_SECS and not ledger.db.execute(
                    "SELECT 1 FROM turns WHERE sid = ? AND t_end >= ? AND status != 'missed'", (sid, prompted - 2)).fetchone()):
            out.append((f"missed:{sid}:{int(prompted)}", name, "answered you, and no ping was decided"))
            continue
        try:
            p = transcript_path(rec)
            end = last_turn_end(p) if p and now - os.path.getmtime(p) < 3600 else None
        except (OSError, ValueError):
            end = None
        if (end and end[0] > installed and now - end[0] > MISSED_SECS and not ledger.db.execute(
                "SELECT 1 FROM turns WHERE key = ? OR (sid = ? AND t_end BETWEEN ? AND ?)",
                (end[1], sid, end[0] - 45, end[0] + 5)).fetchone()):
            out.append((f"missed:{sid}:{end[1]}", name, "finished a turn that the notifier did not see"))
    if agy_rows is not None:
        import agypings
        out += agypings.check(ledger, agy_rows, now)
    for r in ledger.db.execute("SELECT key, name, title, t_end, tries FROM turns WHERE status = 'due' AND decided_at < ?",
                               (now - UNDELIVERED_SECS,)):
        out.append((f"missed:due:{r['key']}", r["name"], f"\"{r['title']}\" is not delivered after {r['tries']} tries"))
    return out


def watch(ledger, registry, now, transcript_path, notify, alert, dismiss, agy_rows=None):
    """Run check(); for what is new raise one clanker alert and send one ping. The missed
    items are recorded, so each is told once. When all is well again, the alert goes."""
    found = check(ledger, registry, now, transcript_path, agy_rows)
    if not found:
        dismiss("pings-missed")
        return []
    new = [f for f in found if not ledger.known(f[0])]
    text = "; ".join(f"{name}: {what}" for _k, name, what in found[:8])
    alert("pings-missed", "critical", "ping-watchdog", f"{len(found)} ping(s) missed: {text}",
          details={"keys": [k for k, _n, _w in found[:20]]})
    if new and notify("clanker: a ping was missed", "\n".join(f"{n}: {w}" for _k, n, w in new[:8])):
        ledger.commit(None, None, None, [
            {"key": k, "sid": None, "name": n, "t_end": now, "by": "watchdog", "status": "missed", "reason": w,
             "decided_at": now} for k, n, w in new], now)
    return new


def main(argv):
    """python3 lib/pingledger.py [part of a session name] — the last 30 decisions, newest last."""
    if not os.path.exists(path()):
        raise SystemExit(f"no ledger at {path()}: the notifier has not run here")
    db = sqlite3.connect(f"file:{path()}?mode=ro", uri=True)
    rows = db.execute("SELECT t_end, sent_at, name, by, status, reason, title, body FROM turns WHERE name LIKE ?"
                      " ORDER BY t_end DESC LIMIT 30", (f"%{argv[0] if argv else ''}%",)).fetchall()
    for t, sent, name, by, status, reason, title, body in reversed(rows):
        late = f" after {sent - t:.0f} s" if sent else ""
        print(f"{time.strftime('%m-%d %H:%M:%SZ', time.gmtime(t))}  {status}{late}  {title or name}  "
              f"[{by}: {reason}]  {(body or '')[:80]!r}")


if __name__ == "__main__":
    import sys
    main(sys.argv[1:])
