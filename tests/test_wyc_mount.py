"""lib/wyc_mount.py: the spectator's loop looks when something moved, when somebody watches,
and from time to time. The watcher is a stand-in with the parts that the loop uses."""
import asyncio
import os
import shutil
import subprocess
import sys
import time
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import pytest

import wyc_mount


@pytest.fixture(autouse=True)
def limits(monkeypatch):
    """wyc's limits, whether it is installed here or not."""
    mod = types.SimpleNamespace(FRESH_SECS=15.0, ENDED_GRACE_SECS=60.0, STALE_BUSY_SECS=1800.0)
    monkeypatch.setitem(sys.modules, "wyc.sessions", mod)
    return mod


class Watcher:
    def __init__(self, d):
        self._poller = types.SimpleNamespace(sessions_dir=str(d / "sessions"))
        self.main = str(d / "p" / "sid.jsonl")
        self._cursors, self._subscribers, self._loop, self._poll_interval, self.looks = {self.main: 1}, [], None, 0.01, 0
        self._sessions = {"sid": types.SimpleNamespace(status="busy", pid=os.getpid())}

    def _poll_once(self):
        self.looks += 1
        during, self.during = getattr(self, "during", None), None
        during and during()


def test_a_look_only_when_something_moved_or_somebody_watches(tmp_path):
    (tmp_path / "sessions").mkdir()
    (tmp_path / "p").mkdir()
    w = Watcher(tmp_path)
    open(w.main, "w").write("a\n")

    async def looks(secs=0.15):
        n = w.looks
        await asyncio.sleep(secs)
        return w.looks - n

    async def moved(change):
        n = w.looks
        change()
        for _ in range(500):
            if w.looks > n:
                return True
            await asyncio.sleep(0.01)
        return False

    async def main():
        t = asyncio.create_task(wyc_mount._watch(w))
        assert await moved(lambda: None)                                    # the first look
        await asyncio.sleep(0.1)
        assert await looks() == 0
        assert await moved(lambda: open(w.main, "a").write("b\n"))          # a transcript grew
        assert await moved(lambda: os.replace(w.main, w.main) or (tmp_path / "sessions" / "1.json").write_text("{}"))
        assert await moved(lambda: os.makedirs(tmp_path / "p" / "sid" / "subagents"))
        assert await moved(lambda: setattr(w._sessions["sid"], "pid", 2 ** 22 + 1))   # its process has gone
        await asyncio.sleep(0.1)
        assert await looks() == 0
        w.during = lambda: open(w.main, "a").write("c\n")                    # news during a look
        n = w.looks
        assert await moved(lambda: open(w.main, "a").write("b\n"))
        await asyncio.sleep(0.15)
        assert w.looks >= n + 2 and await looks() == 0
        w._subscribers.append(1)
        assert await looks(0.5) >= 2
        w._subscribers.clear()
        t.cancel()
    asyncio.run(main())


def test_a_state_that_only_time_changes_is_looked_at_when_it_can_change(tmp_path, limits):
    (tmp_path / "sessions").mkdir()
    (tmp_path / "p").mkdir()
    w = Watcher(tmp_path)
    open(w.main, "w").write("a\n")
    now = os.stat(w.main).st_mtime
    w._sessions["sid"].updated_at = now - 40
    assert wyc_mount._time_changes(w, now) == now + 15                 # its transcript is fresh no more
    assert wyc_mount._time_changes(w, now + 16) == now - 40 + 60       # its process is long gone
    assert wyc_mount._time_changes(w, now + 61) == now - 40 + 1800     # a busy one that says nothing
    assert wyc_mount._time_changes(w, now + 1801) == float("inf")
    limits.FRESH_SECS = 0.5
    at = []
    w._poll_once = lambda: at.append(time.time())

    async def main():
        t = asyncio.create_task(wyc_mount._watch(w))
        await asyncio.sleep(1.2)
        t.cancel()
    asyncio.run(main())
    late = [t for t in at if t > now + 0.5]
    assert len(late) == 1 and len(at) <= 3                              # within the 1.2 s; QUIET_LOOK_SECS is 10


def test_the_panes_over_the_lasting_client_are_those_of_wyc_itself(tmp_path_factory, monkeypatch):
    """_tmux_source() against wyc's own TmuxSource, on a tmux server of the test."""
    monkeypatch.delitem(sys.modules, "wyc.sessions")
    if not shutil.which("tmux") or not wyc_mount._import_wyc()[0]:
        pytest.skip("no tmux or no wyc here")
    from wyc import tmux as wt
    d = tmp_path_factory.mktemp("t")
    monkeypatch.setenv("TMUX_TMPDIR", str(d))
    monkeypatch.delenv("TMUX", raising=False)
    (d / f"tmux-{os.getuid()}").mkdir(mode=0o700)
    t = lambda *a: subprocess.run(["tmux", "-S", str(d / f"tmux-{os.getuid()}" / "default"), *a], capture_output=True, text=True)
    asked = []

    def out(*a):
        asked.append(a)
        return subprocess.check_output(["tmux", *a], text=True)
    os.symlink(shutil.which("sleep"), d / "claude")
    claude = f"{d}/claude 60"
    try:
        t("new-session", "-d", "-s", "one", f"exec {claude}")                      # Claude is the pane's process
        t("new-session", "-d", "-s", "two-3", f"bash -c '{claude} & wait'")      # a child of its shell
        t("new-session", "-d", "-s", "none", "sleep 60")
        mine, own = wyc_mount._tmux_source(out), wt.TmuxSource(cache_ttl=0)
        mine._cache_ttl = 0

        def same(n):
            end = time.time() + 10
            while len(own.panes()) != n and time.time() < end:
                time.sleep(0.05)
            mine._raw = None
            assert mine.panes() == own.panes() and len(own.panes()) == n
            for p in own.panes():
                assert mine.identity_for(p["pid"]) == own.identity_for(p["pid"]) != None
            assert mine.identity_for(os.getpid()) is None
        same(2)
        scans = []
        real = mine._claude_pid_predicate
        mine._claude_pid_predicate = lambda: scans.append(1) or real()
        assert mine.panes() == own.panes() and not scans                           # the same listing: /proc is not read again
        t("new-session", "-d", "-s", "four", f"exec {claude}")
        same(3)
        t("kill-session", "-t", "=one")
        same(2)
        assert {a[0] for a in asked} == {"list-panes"}
    finally:
        t("kill-server")


def test_a_quiet_fleet_is_still_looked_at_from_time_to_time(tmp_path, monkeypatch):
    monkeypatch.setattr(wyc_mount, "QUIET_LOOK_SECS", 0.05)
    (tmp_path / "sessions").mkdir()
    w = Watcher(tmp_path)

    async def main():
        t = asyncio.create_task(wyc_mount._watch(w))
        await asyncio.sleep(1)
        t.cancel()
    asyncio.run(main())
    assert w.looks >= 3
