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
import hashlib
import json
import os
import sqlite3
import time

KEEP_SECS = 14 * 86400
BACKOFF = (15, 30)                   # s after a failed send; the last one repeats
CLEAR_MAX_TRIES = 5                  # dead sequence clears drop after 5 tries so they never wedge
AGGREGATE_FROM = 5                   # so many due at once (an outage, a limit for all) are one ping
UNDELIVERED_SECS = 180
TICK_STALE_SECS = 180
MISSED_SECS = 120
PRIORITY = ["min", "low", "default", "high", "urgent", "max"]
SEQ_PREFIX = {
    "decision": "gate",
    "error": "err",
    "question": "ask",
    "limit": "lim",
    "finished": "done",
    "answered": None,
    "milestone": "mile",
    "update": "upd",
}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS turns (
  key TEXT PRIMARY KEY, sid TEXT, name TEXT, t_end REAL, by TEXT, status TEXT, reason TEXT,
  title TEXT, prio TEXT, tags TEXT, body TEXT, decided_at REAL, due_at REAL,
  tries INTEGER DEFAULT 0, sent_at REAL, seq_id TEXT, topic_kind TEXT DEFAULT 'sessions');
CREATE INDEX IF NOT EXISTS turns_sid ON turns (sid, t_end);
CREATE INDEX IF NOT EXISTS turns_due ON turns (status) WHERE status = 'due';
CREATE TABLE IF NOT EXISTS readers (path TEXT PRIMARY KEY, sid TEXT, name TEXT, state TEXT, seen REAL);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v REAL);
CREATE TABLE IF NOT EXISTS active_seqs (
  seq_id TEXT PRIMARY KEY, sid TEXT, topic_kind TEXT, kind TEXT, updated_at REAL);
CREATE INDEX IF NOT EXISTS active_seqs_sid ON active_seqs (sid);
CREATE TABLE IF NOT EXISTS clears (
  seq_id TEXT PRIMARY KEY, topic_kind TEXT DEFAULT 'sessions', action TEXT DEFAULT 'clear',
  due_at REAL, tries INTEGER DEFAULT 0);
"""


def seq_slug(sid):
    """Deterministic 16-char URL-safe [a-z0-9] digest for X-Sequence-ID paths."""
    return hashlib.sha1(str(sid).encode()).hexdigest()[:16]


def seq_id_for(what, sid):
    pref = SEQ_PREFIX.get(what)
    return f"{pref}-{seq_slug(sid)}" if pref and sid else None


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
        for sfx in ("", "-wal", "-shm"):
            p = self.file + sfx
            if os.path.exists(p):
                try:
                    os.chmod(p, 0o600)
                except OSError:
                    pass
        self.db.executescript(_SCHEMA)
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(turns)")}
        if "seq_id" not in cols:
            self.db.execute("ALTER TABLE turns ADD COLUMN seq_id TEXT")
        if "topic_kind" not in cols:
            self.db.execute("ALTER TABLE turns ADD COLUMN topic_kind TEXT DEFAULT 'sessions'")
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
            row = {"title": None, "prio": None, "tags": None, "body": None,
                   "seq_id": None, "topic_kind": "sessions", **r}
            if not row.get("topic_kind"):
                row["topic_kind"] = "sessions"
            self.db.execute(
                "INSERT OR IGNORE INTO turns (key, sid, name, t_end, by, status, reason, title, prio, tags, body,"
                " decided_at, due_at, seq_id, topic_kind) VALUES (:key,:sid,:name,:t_end,:by,:status,:reason,"
                ":title,:prio,:tags,:body,:decided_at,:decided_at,:seq_id,:topic_kind)",
                row)

    def known(self, key):
        return self.db.execute("SELECT 1 FROM turns WHERE key = ?", (key,)).fetchone() is not None

    # ── delivery ──
    def due_v2(self, now):
        """The pings to send now, as [(title, prio, tags, body, [keys], seq_id, topic_kind)].
        Several of one session are one ping (the most urgent title, each body); AGGREGATE_FROM
        sessions or more are one ping for all (with seq_id=None)."""
        rows = self.db.execute("SELECT * FROM turns WHERE status = 'due' AND due_at <= ? ORDER BY t_end", (now,)).fetchall()
        per = {}
        for r in rows:
            per.setdefault(r["sid"], []).append(r)
        rank = lambda p: PRIORITY.index(p) if p in PRIORITY else 2
        out = []
        for rs in per.values():
            top = max(rs, key=lambda r: (rank(r["prio"]), r["t_end"]))
            bodies = list(dict.fromkeys(r["body"] or "" for r in rs))
            out.append((top["title"], top["prio"], top["tags"], "\n".join(bodies[-4:]),
                        [r["key"] for r in rs], top["seq_id"], top["topic_kind"] or "sessions"))
        if len(out) < AGGREGATE_FROM:
            return out
        body = "\n".join(f"{t}: {b}".replace("\n", " ")[:160] for t, _p, _g, b, _k, _sq, _tk in out[:12])
        more = f"\n(+{len(out) - 12} more)" if len(out) > 12 else ""
        news = all(o[0].endswith(": update") for o in out)
        agg_topic = "ops" if all(o[6] == "ops" for o in out) else "sessions"
        return [(f"{len(out)} sessions {'have news' if news else 'need you'}",
                 max((o[1] for o in out), key=rank), "bell", body + more,
                 [k for o in out for k in o[4]], None, agg_topic)]

    def due(self, now):
        """The pings to send now, as [(title, prio, tags, body, [keys])]."""
        return [o[:5] for o in self.due_v2(now)]

    def whose(self, keys):
        """(sid, name) of the one session these pings are about, or None for several."""
        got = self.db.execute(f"SELECT DISTINCT sid, name FROM turns WHERE key IN ({','.join('?' * len(keys))})", keys).fetchall()
        return tuple(got[-1]) if len({r["sid"] for r in got}) == 1 else None

    def _set(self, keys, sql, *args):
        self.db.execute(f"UPDATE turns SET {sql} WHERE status = 'due' AND key IN ({','.join('?' * len(keys))})",
                        (*args, *keys))

    def _enqueue_clear(self, seq_id, topic_kind, action, due_at=0.0):
        if not seq_id:
            return
        self.db.execute(
            "INSERT INTO clears (seq_id, topic_kind, action, due_at, tries) VALUES (?, ?, ?, ?, 0)"
            " ON CONFLICT(seq_id) DO UPDATE SET action = CASE WHEN excluded.action = 'delete' THEN 'delete' ELSE clears.action END",
            (seq_id, topic_kind or "sessions", action, due_at),
        )

    def sent(self, keys, now):
        if not keys:
            return
        rows = self.db.execute(
            f"SELECT sid, prio, t_end, seq_id, topic_kind FROM turns WHERE status = 'due' AND key IN ({','.join('?' * len(keys))})",
            keys,
        ).fetchall()
        self._set(keys, "status = 'sent', sent_at = ?, tries = tries + 1", now)
        per = {}
        for r in rows:
            per.setdefault(r["sid"], []).append(r)
        rank = lambda p: PRIORITY.index(p) if p in PRIORITY else 2
        aggregated = len(per) >= AGGREGATE_FROM
        for sid, rs in per.items():
            top = max(rs, key=lambda r: (rank(r["prio"]), r["t_end"]))
            kinds_in_rs = {r["seq_id"].split("-", 1)[0] for r in rs if r["seq_id"] and "-" in r["seq_id"]}
            if sid and kinds_in_rs & {"ask", "done", "mile"}:
                for u in self.db.execute(
                    "SELECT seq_id, topic_kind FROM active_seqs WHERE sid = ? AND kind = 'upd'", (sid,)
                ).fetchall():
                    self._enqueue_clear(u["seq_id"], u["topic_kind"], "delete", now)
            if not aggregated and top["seq_id"]:
                sq = top["seq_id"]
                kind = sq.split("-", 1)[0] if "-" in sq else sq
                self.db.execute("DELETE FROM clears WHERE seq_id = ?", (sq,))
                self.db.execute(
                    "INSERT OR REPLACE INTO active_seqs (seq_id, sid, topic_kind, kind, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (sq, sid, top["topic_kind"] or "sessions", kind, now),
                )

    def sent_today(self, now):
        """How many pings went out since midnight UTC, when ntfy.sh counts anew."""
        return self.db.execute("SELECT count(DISTINCT sent_at) FROM turns WHERE sent_at >= ?", (now - now % 86400,)).fetchone()[0]

    def failed(self, keys, now, not_before=0.0):
        n = self.db.execute(f"SELECT max(tries) n FROM turns WHERE key IN ({','.join('?' * len(keys))})", keys).fetchone()["n"] or 0
        self._set(keys, "tries = tries + 1, due_at = ?", max(now + BACKOFF[min(n, len(BACKOFF) - 1)], not_before))

    def answered(self, sid, since):
        """The operator wrote to the session at `since`: a ping for an earlier turn that is
        still on its way is over, and active ask/err/lim/upd sequences auto-clear."""
        self.db.execute("UPDATE turns SET status = 'dropped', reason = 'the operator has written since'"
                        " WHERE sid = ? AND status = 'due' AND t_end < ?", (sid, since))
        for r in self.db.execute(
            "SELECT seq_id, topic_kind, kind FROM active_seqs WHERE sid = ? AND kind IN ('ask', 'err', 'lim', 'upd')",
            (sid,),
        ).fetchall():
            self._enqueue_clear(r["seq_id"], r["topic_kind"], "delete" if r["kind"] == "upd" else "clear", 0.0)

    def pending(self):
        return self.db.execute("SELECT 1 FROM turns WHERE status = 'due' LIMIT 1").fetchone() is not None

    def dialog_over(self, sid):
        has_due = self.db.execute(
            "SELECT 1 FROM turns WHERE status = 'due' AND by = 'dialog' AND sid = ? LIMIT 1", (sid,)
        ).fetchone()
        gates = self.db.execute(
            "SELECT seq_id, topic_kind FROM active_seqs WHERE sid = ? AND kind = 'gate'", (sid,)
        ).fetchall()
        if not has_due and not gates:
            return
        if has_due:
            self.db.execute("UPDATE turns SET status = 'dropped', reason = 'the dialog was answered'"
                            " WHERE status = 'due' AND by = 'dialog' AND sid = ?", (sid,))
        for r in gates:
            self._enqueue_clear(r["seq_id"], r["topic_kind"], "clear", 0.0)

    def clears_due(self, now):
        return [(r["seq_id"], r["topic_kind"] or "sessions", r["action"] or "clear")
                for r in self.db.execute("SELECT seq_id, topic_kind, action FROM clears WHERE due_at <= ? ORDER BY due_at", (now,))]

    def clear_done(self, seq_id):
        self.db.execute("DELETE FROM clears WHERE seq_id = ?", (seq_id,))
        self.db.execute("DELETE FROM active_seqs WHERE seq_id = ?", (seq_id,))

    def clear_failed(self, seq_id, now, not_before=0.0):
        r = self.db.execute("SELECT tries FROM clears WHERE seq_id = ?", (seq_id,)).fetchone()
        if not r:
            return
        n = (r["tries"] or 0)
        if n + 1 >= CLEAR_MAX_TRIES:
            self.clear_done(seq_id)
            return
        due = max(now + BACKOFF[min(n, len(BACKOFF) - 1)], not_before)
        self.db.execute("UPDATE clears SET tries = ?, due_at = ? WHERE seq_id = ?", (n + 1, due, seq_id))

    def prune(self, now):
        self.db.execute("DELETE FROM turns WHERE t_end < ? AND status != 'due'", (now - KEEP_SECS,))
        self.db.execute("DELETE FROM readers WHERE seen < ?", (now - KEEP_SECS,))
        self.db.execute("DELETE FROM active_seqs WHERE updated_at < ?", (now - KEEP_SECS,))
        self.db.execute("DELETE FROM clears WHERE due_at > 0 AND due_at < ?", (now - KEEP_SECS,))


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
