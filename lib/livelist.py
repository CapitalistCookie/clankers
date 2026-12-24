"""The session list for a page that watches it: the whole list once, then only what changes.

  Feed(look)         looks while somebody watches, and gives each watcher what is new
  Feed.touch()       there may be news: look now (a record of the registry, tmux, a ping)
  difference(a, b)   what a watcher that has `a` needs to have `b`; None: nothing

A look is an answer of /api/status. Frames (JSON):
  {"now": T, "all": {key: card}, "top": {...}}             the first one
  {"now": T, "set": {key: {field: value}}, "un": {key: [field]}, "gone": [key], "use": {n: row}, "top": {...}}
`set` has the changed fields of a card (all of them for a new card), `un` those it no longer
has, `top` the changed fields outside the cards. Absent = nothing. A card says `since` (epoch
seconds) in place of `since_s`: an age changes each second, the moment does not. So do the
windows of `account_usage`: they have `at` and no `age_s`. `use` has the rows of that table that
changed, by their place, while the accounts in it stay the same ones.
"""
import asyncio
import logging
import time

log = logging.getLogger("clanker.livelist")

LOOK_SECS = 5            # what no event tells (the last line of a working session, a context figure); 2 s: twice the bytes
GAP_SECS = 0.05          # between two looks, however many events come
SINCE_SLACK = 3          # the moment of an agy state is computed from an age that a host rounds


def key(card):
    host = card.get("host")
    return f"{host}/{card['session']}" if host else card.get("open_id") or card["session"]


def shape(status, now, was=None):
    """(cards by key, the rest) of an answer of /api/status."""
    cards = {}
    for c in status["sessions"]:
        k, c = key(c), dict(c)
        age = c.pop("since_s", None)
        if "since" not in c:
            c["since"] = round(now - age) if age is not None else None
            old = (was or {}).get(k) or {}
            if c["since"] and old.get("since") and old.get("state") == c.get("state") \
                    and abs(old["since"] - c["since"]) <= SINCE_SLACK:
                c["since"] = old["since"]
        cards[k] = c
    top = {k: v for k, v in status.items() if k != "sessions"}
    if top.get("account_usage"):
        top["account_usage"] = [
            {**row, "windows": [{f: v for f, v in w.items() if f != "age_s"} for w in row["windows"]]}
            if row.get("windows") else row for row in top["account_usage"]]
    return cards, top


def difference(a, b):
    (was, top_a), (now, top_b) = a, b
    out = {}
    put = {}
    for k, c in now.items():
        old = was.get(k)
        new = c if old is None else {f: v for f, v in c.items() if f not in old or old[f] != v}
        if new:
            put[k] = new
        lost = [f for f in old or () if f not in c]
        if lost:
            out.setdefault("un", {})[k] = lost
    if put:
        out["set"] = put
    gone = [k for k in was if k not in now]
    if gone:
        out["gone"] = gone
    top = {k: v for k, v in top_b.items() if k not in top_a or top_a[k] != v}
    if "account_usage" in top:
        old, new = ([(r.get("id"), r.get("host")) for r in t.get("account_usage") or ()] for t in (top_a, top_b))
        if new and old == new:                       # one figure changes at a time: not the whole table for it
            rows = zip(top_a["account_usage"], top.pop("account_usage"))
            out["use"] = {str(i): r for i, (o, r) in enumerate(rows) if o != r}
    if top:
        out["top"] = top
    return out or None


class Feed:
    def __init__(self, look, clock=time.time):
        self.look, self.clock = look, clock
        self.watchers, self.news, self.task, self.state = set(), None, None, None

    def touch(self, *_):
        if self.news is not None:
            self.news.set()

    async def watch(self):
        """A queue of frames, the whole list first."""
        q = asyncio.Queue()
        if self.task is None or self.task.done():
            self.news, self.state = asyncio.Event(), None
            self.watchers.add(q)
            self.task = asyncio.create_task(self._run())
        else:
            self.watchers.add(q)
            if self.state:
                q.put_nowait(self.whole())
        return q

    def leave(self, q):
        self.watchers.discard(q)
        if not self.watchers and self.task:
            self.task.cancel()
            self.task = self.news = None

    def whole(self):
        return {"now": round(self.clock()), "all": self.state[0], "top": self.state[1]}

    async def _run(self):
        while True:
            self.news.clear()
            try:
                status = await self.look()
            except Exception as e:                       # the list stays as it is
                log.warning("a look at the sessions: %s: %s", type(e).__name__, e)
                status = None
            if status is None:
                frame, state = None, self.state
            else:
                state = shape(status, self.clock(), self.state and self.state[0])
                frame = None if self.state is None else difference(self.state, state)
            first, self.state = self.state is None and state is not None, state
            if first or frame:
                frame = self.whole() if first else {"now": round(self.clock()), **frame}
                for q in self.watchers:
                    q.put_nowait(frame)
            await asyncio.sleep(GAP_SECS)
            try:
                await asyncio.wait_for(self.news.wait(), LOOK_SECS)
            except asyncio.TimeoutError:
                pass
