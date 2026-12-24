"""Mount watchyourclankers (the read-only IDE-spectator) under /wyc/ — M2 of the
wyc→clanker merge (watchyourclankers docs/MASTER_PLAN.md "Merge-into-clanker seam").

GRACEFUL BY DESIGN: if the `watchyourclankers` package isn't importable this is a
no-op and clanker runs exactly as before — so create_app() can call it
unconditionally and a clanker without wyc installed is unaffected.

Auth: clanker's auth_middleware (on the PARENT app) also runs for sub-app requests,
so /wyc/* is gated by the same signed clanker_session cookie. wyc adds NO auth of
its own (build_app auth=None) — the host owns auth. The wyc frontend derives its
own BASE from import.meta.url, so it serves correctly under the /wyc/ prefix with
no server-side URL rewriting.

Lifecycle: build_app() only WIRES the app; wyc's own serve() additionally runs the
watcher poll/tail/stitch loop + a snapshot publisher. We start those on the
sub-app's on_startup (and cancel on cleanup) or the spectator shows no live data.

Production install:
    pip install 'git+https://github.com/CapitalistCookie/watchyourclankers'
"""
import asyncio
import logging
import os
import sys
import time

log = logging.getLogger("clanker.wyc")

# Dev fallback: the source checkout, used only if the package isn't pip-installed.
_WYC_DEV_PATH = os.path.expanduser("~/projects/watchyourclankers")


QUIET_LOOK_SECS = 10     # nobody watches and nothing moved: wyc still looks so often
PANES_TRUST_SECS = 30    # the same tmux listing: the process tree is read again only so often


def _moved(watcher):
    """What a look of the watcher would find changed, for the price of some stat calls: the
    registry directory (a record is replaced, so its mtime moves), each transcript that it
    follows, the folder of each session's subagents, and the processes that run."""
    def look(path, of):
        try:
            return of(os.stat(path))
        except OSError:
            return None
    out = [look(watcher._poller.sessions_dir, lambda st: st.st_mtime_ns)]
    for p in list(watcher._cursors):
        out.append(look(p, lambda st: st.st_size))
        if "/subagents/" not in p:
            out.append(look(os.path.join(p.removesuffix(".jsonl"), "subagents"), lambda st: st.st_mtime_ns))
    for s in list(watcher._sessions.values()):
        out.append(s.status != "ended" and s.pid and os.path.exists(f"/proc/{s.pid}"))
    return out


def _time_changes(watcher, now):
    """The next moment when time alone changes a state (busy to idle, idle to ended): one of wyc's
    limits after a session's last sign of life. `now` if this wyc does not name them: look each time."""
    try:
        from wyc.sessions import ENDED_GRACE_SECS, FRESH_SECS, STALE_BUSY_SECS
    except ImportError:
        return now
    signs = [getattr(s, "updated_at", None) for s in list(watcher._sessions.values()) if s.status != "ended"]
    for p in list(watcher._cursors):
        if "/subagents/" not in p:
            try:
                signs.append(os.stat(p).st_mtime)
            except OSError:
                pass
    return min((t + limit for t in signs if t for limit in (FRESH_SECS, ENDED_GRACE_SECS, STALE_BUSY_SECS)
                if t + limit > now), default=float("inf"))


async def _watch(watcher):
    """The watcher's poll loop (wyc.watcher.Watcher.run), but a look is skipped while nobody
    watches, nothing has moved and no state changes with time. News is as fresh as before, for a
    viewer and for the snapshot file of the wyc command line."""
    loop = watcher._loop = asyncio.get_running_loop()
    seen, at, due = None, 0.0, 0.0
    while True:
        now, t = await loop.run_in_executor(None, _moved, watcher), time.time()
        if watcher._subscribers or now != seen or t > due or time.monotonic() - at >= QUIET_LOOK_SECS:
            await loop.run_in_executor(None, watcher._poll_once)
            # what was there before the look: news that came during it is looked at in the next step
            seen, at = now, time.monotonic()
            due = _time_changes(watcher, t)
        await asyncio.sleep(watcher._poll_interval)


def _tmux_source(tmux_out):
    """wyc's TmuxSource that asks through `tmux_out` (the dashboard's lasting client) and reads
    all of /proc only for a new listing or a process that it does not know yet."""
    from wyc import tmux as wt

    class Source(wt.TmuxSource):
        _raw, _read_at, _known = None, 0.0, {}

        def panes(self):
            now = time.monotonic()
            if self._cache is not None and now - self._cache_at < self._cache_ttl:
                return self._cache
            try:
                raw = tmux_out("list-panes", "-a", "-F", wt._PANE_FMT)
            except Exception:
                raw = ""
            if raw != self._raw or now - self._read_at > PANES_TRUST_SECS or self._cache is None:
                pred = self._claude_pid_predicate() if self._deep_scan else None
                self._cache = wt._parse_panes(raw, claude_only=True, is_claude_pid=pred)
                self._raw, self._read_at, self._known = raw, now, {}
                self._pane_pids = {p["pid"]: p for p in self._cache}
            self._cache_at = time.monotonic()
            return self._cache

        def identity_for(self, pid):
            self.panes()
            if pid not in self._known:
                got = super().identity_for(pid)
                if got is None and time.monotonic() - self._read_at > self._cache_ttl:
                    self._raw = self._cache = None         # a process newer than the listing
                    got = super().identity_for(pid)
                self._known[pid] = got
            return self._known[pid]

    return Source()


def _import_wyc():
    """Return (build_app, snapshot_publisher, Watcher) or (None, None, None)."""
    try:
        from wyc.server import build_app, _snapshot_publisher
        from wyc.watcher import Watcher
        return build_app, _snapshot_publisher, Watcher
    except Exception:
        if os.path.isdir(_WYC_DEV_PATH) and _WYC_DEV_PATH not in sys.path:
            sys.path.append(_WYC_DEV_PATH)
            try:
                from wyc.server import build_app, _snapshot_publisher
                from wyc.watcher import Watcher
                return build_app, _snapshot_publisher, Watcher
            except Exception as e:
                log.info("watchyourclankers at %s not importable: %s", _WYC_DEV_PATH, e)
        return None, None, None


def mount_wyc(app, tmux_out=None):
    """add_subapp('/wyc/', wyc) if watchyourclankers is available; else no-op.

    Returns True iff mounted. Never raises — a failure here must not stop clanker
    from serving the dashboard."""
    build_app, snapshot_publisher, Watcher = _import_wyc()
    if build_app is None:
        log.info("watchyourclankers not installed — /wyc/ spectator NOT mounted "
                 "(pip install 'git+https://github.com/CapitalistCookie/watchyourclankers')")
        return False
    try:
        watcher = Watcher(tmux=_tmux_source(tmux_out) if tmux_out else None)
        wyc_app = build_app(watcher, auth=None, url_prefix="/wyc")
    except Exception as e:
        log.warning("watchyourclankers build_app failed; /wyc/ not mounted: %s", e)
        return False

    tasks = []

    async def _on_start(_a):
        # start the watcher's poll/tail/stitch loop + the snapshot publisher on
        # clanker's event loop (mirrors wyc.server.serve()).
        tasks.append(asyncio.create_task(_watch(watcher)))
        tasks.append(asyncio.create_task(snapshot_publisher(watcher)))

    async def _on_clean(_a):
        for t in tasks:
            t.cancel()

    wyc_app.on_startup.append(_on_start)
    wyc_app.on_cleanup.append(_on_clean)
    try:
        app.add_subapp("/wyc/", wyc_app)
    except Exception as e:
        log.warning("watchyourclankers add_subapp('/wyc/') failed: %s", e)
        return False
    log.info("watchyourclankers mounted at /wyc/ (Spectate) — clanker auth covers it")
    return True
