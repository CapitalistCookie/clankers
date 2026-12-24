"""tmux without a process for each question (control mode, `tmux -C`).

  Control   one client for the whole dashboard. run() asks it anything a `tmux` command line
            can ask; the answer comes over a pipe in 0.3 ms, where fork + exec + connect
            takes 5 ms of CPU. Its own hidden session `web-ctl-<pid>` goes when it ends.
  Feed      a client on one session that says when a pane there has written something, so a
            viewer looks when there is something to see and not 5 to 20 times a second.
            It reads only, sets no size and takes no environment along (-E).

Neither starts a tmux server (-N): one started from here would live in the dashboard's
service and die with it. Both end when tmux ends, and are started again at the next use.
Whoever uses them keeps the plain way (a `tmux` process, a slow look) for the time without.
"""
import asyncio
import logging
import os
import subprocess
import threading
import time
from concurrent.futures import CancelledError as FutureCancelled, Future, TimeoutError as FutureTimeout

log = logging.getLogger("clanker.tmuxctl")

RETRY_SECS = 5           # a client that ended is not started again sooner
CLIENT_PREFIX = "client-"        # tmux's name for a client without a terminal: ours


def quote(arg):
    """One word of a tmux command line. Inside single quotes tmux takes everything as it is."""
    return "'" + str(arg).replace("'", "'\"'\"'") + "'"


class _Client:
    """A `tmux -C` process whose output is read on the event loop, line by line."""

    def __init__(self, loop, argv):
        self.loop, self.buf = loop, b""
        self.proc = subprocess.Popen(["tmux", "-N", "-u", "-C", *argv], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, bufsize=0)
        self.out = self.proc.stdout.fileno()
        os.set_blocking(self.out, False)
        self.alive = True
        loop.call_soon_threadsafe(self._listen)

    def _listen(self):
        if self.alive:
            self.loop.add_reader(self.out, self._readable)

    def _readable(self):
        try:
            data = os.read(self.out, 1 << 18)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            self.end()
            return
        self.buf += data
        cut = self.buf.rfind(b"\n") + 1
        if cut:
            lines, self.buf = self.buf[:cut - 1].split(b"\n"), self.buf[cut:]
            self.lines(lines)

    def lines(self, lines):
        raise NotImplementedError

    def ended(self):
        pass

    def end(self):
        """On the loop: stop reading, let the process go (its stdin closes: it detaches)."""
        if not self.alive:
            return
        self.alive = False
        self.loop.remove_reader(self.out)
        for f in (self.proc.stdin, self.proc.stdout):
            try:
                f.close()
            except OSError:
                pass
        self.loop.run_in_executor(None, self._reap)
        self.ended()

    def _reap(self):
        try:
            self.proc.wait(2)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


class _Commands(_Client):
    def __init__(self, loop, session, on_change):
        self.waiting, self.block, self.lock = [], None, threading.Lock()
        self.on_change = on_change
        super().__init__(loop, ["new-session", "-s", session, "-f", "no-output,ignore-size", "exec cat", ";",
                                "set-option", "destroy-unattached", "on"])

    def lines(self, lines):
        for ln in lines:
            if self.block is not None:
                head, body = self.block
                if ln.startswith((b"%end ", b"%error ")) and ln.split(b" ", 1)[1] == head:
                    self.block = None
                    if head.endswith(b" 1") and self.waiting:        # 1: a command of this client
                        with self.lock:
                            done = self.waiting.pop(0)
                        if not done.cancelled():
                            done.set_result((ln.startswith(b"%end"), b"\n".join(body).decode("utf-8", "replace")))
                else:
                    body.append(ln)
            elif ln.startswith(b"%begin "):
                self.block = (ln.split(b" ", 1)[1], [])
            elif ln.startswith((b"%sessions-changed", b"%session-renamed", b"%unlinked-window", b"%session-window-changed")):
                self.on_change()

    def ended(self):
        with self.lock:
            left, self.waiting = self.waiting, []
        for f in left:
            f.cancel()

    def ask(self, lines):
        """A future for the answer to each line. Lines of one call are read by tmux at one moment."""
        fs = [Future() for _ in lines]
        with self.lock:                          # the order of the answers is the order of the lines
            self.waiting += fs
            try:
                self.proc.stdin.write(b"".join(lines))
            except (OSError, ValueError):
                del self.waiting[-len(fs):]
                raise OSError("the tmux client has ended") from None
        return fs


class Control:
    """run(*args) as `tmux args` does, from any thread but the loop's; arun() on the loop."""

    def __init__(self, loop, on_change=lambda: None):
        self.loop, self.on_change, self.client, self.tried, self.lock = loop, on_change, None, 0.0, threading.Lock()
        self.session = f"web-ctl-{os.getpid()}"
        self.thread = None                       # the loop's: run() there would wait for itself
        loop.call_soon_threadsafe(lambda: setattr(self, "thread", threading.get_ident()))

    def _ready(self):
        c = self.client
        if c and c.alive:
            return c
        with self.lock:
            if self.client and self.client.alive:
                return self.client
            if time.monotonic() - self.tried < RETRY_SECS and self.tried:
                return None
            self.tried = time.monotonic()
            try:
                self.client = _Commands(self.loop, self.session, self.on_change)
            except OSError as e:
                log.info("no tmux client: %s", e)
                self.client = None
            return self.client

    def _ask(self, *cmds):
        if any("\n" in str(a) for args in cmds for a in args):
            raise OSError("a line end cannot be sent")
        c = self._ready()
        if c is None:
            raise OSError("no tmux client")
        return c.ask([(" ".join(quote(a) for a in args) + "\n").encode() for args in cmds])

    def run(self, *args, timeout=3):
        """The output of the command. Raises OSError without a client or an answer in time
        (ask in the plain way), CalledProcessError when tmux refuses the command."""
        if threading.get_ident() == self.thread:
            raise OSError("run() on the event loop: use arun()")
        try:
            ok, text = self._ask(args)[0].result(timeout)
        except (FutureTimeout, FutureCancelled) as e:
            raise OSError(f"no answer from tmux: {type(e).__name__}") from None
        return self._text(args, ok, text)

    def run_each(self, *cmds, timeout=3):
        """The output of each command, None for one that tmux refuses. One write, one wait."""
        if threading.get_ident() == self.thread:
            raise OSError("run_each() on the event loop")
        end = time.monotonic() + timeout
        try:
            got = [f.result(max(0.01, end - time.monotonic())) for f in self._ask(*cmds)]
        except (FutureTimeout, FutureCancelled) as e:
            raise OSError(f"no answer from tmux: {type(e).__name__}") from None
        return [self._text(args, ok, text) if ok else None for args, (ok, text) in zip(cmds, got)]

    @staticmethod
    def _text(args, ok, text):
        if not ok:
            raise subprocess.CalledProcessError(1, ["tmux", *map(str, args)], text, text)
        return text + "\n" if text else ""

    async def arun(self, *args, timeout=3):
        return (await self.arun_all(args, timeout=timeout))[0]

    async def arun_all(self, *cmds, timeout=3):
        """The output of each command, all of one moment."""
        fs = [asyncio.wrap_future(f) for f in self._ask(*cmds)]
        try:
            got = await asyncio.wait_for(asyncio.gather(*fs), timeout)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            raise OSError("the tmux client has ended") from None
        except asyncio.TimeoutError:
            raise OSError("no answer from tmux") from None
        return [self._text(args, *g) for args, g in zip(cmds, got)]

    def close(self):
        if self.client:
            self.client.end()


class Feed(_Client):
    """`news()` on the loop at every output of a pane in `session` (its exact name) and every
    change of its size; `over()` when the session or tmux has gone."""

    def __init__(self, loop, session, news, over):
        self.session, self.news, self.over = session, news, over
        super().__init__(loop, ["attach-session", "-E", "-t", f"={session}", "-f", "read-only,ignore-size"])

    def lines(self, lines):
        self.news()

    def ended(self):
        self.over()
