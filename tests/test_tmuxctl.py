"""lib/tmuxctl.py against a real tmux server of its own (tmux -S, never the live one), and
lib/fswatch.py on real files."""
import asyncio
import os
import shutil
import subprocess
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import fswatch
import tmuxctl

needs_tmux = pytest.mark.skipif(not shutil.which("tmux"), reason="no tmux")


@pytest.fixture
def server(tmp_path_factory, monkeypatch):
    """A tmux server at $TMUX_TMPDIR/tmux-<uid>/default with the session `one`."""
    d = tmp_path_factory.mktemp("t")
    sock = d / f"tmux-{os.getuid()}" / "default"
    sock.parent.mkdir(mode=0o700)
    monkeypatch.setenv("TMUX_TMPDIR", str(d))
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    t = lambda *a: subprocess.run(["tmux", "-S", str(sock), *a], capture_output=True, text=True)
    t("new-session", "-d", "-s", "one", "-x", "80", "-y", "10",
      "sh -c 'echo \"it'\"'\"'s 100% {ready}; done\"; while read -r x; do echo got $x; done'")
    yield t
    t("kill-server")


async def _soon(test, secs=10):
    end = time.monotonic() + secs
    while not test():
        assert time.monotonic() < end, "it did not come"
        await asyncio.sleep(0.01)


@needs_tmux
def test_the_answers_are_those_of_the_tmux_command(server):
    async def main():
        ctl = tmuxctl.Control(asyncio.get_running_loop())
        try:
            fmt = "#{session_name}\t#{pane_id}\t#{pane_width}"
            assert await ctl.arun("list-panes", "-t", "=one:", "-F", fmt) == "one\t%0\t80\n"
            await _soon(lambda: "ready" in server("capture-pane", "-p", "-t", "one").stdout)
            plain = server("capture-pane", "-e", "-p", "-t", "=one:").stdout
            assert "it's 100% {ready}; done" in plain
            assert await ctl.arun("capture-pane", "-e", "-p", "-t", "=one:") == plain
            assert await asyncio.to_thread(ctl.run, "display", "-p", "a 'b' \"c\"; #{pane_id} $HOME ~") == "a 'b' \"c\"; %1 $HOME ~\n"
            with pytest.raises(subprocess.CalledProcessError) as e:
                await asyncio.to_thread(ctl.run, "capture-pane", "-p", "-t", "=nobody:")
            assert "can't find" in e.value.stderr
            many = await asyncio.gather(*(asyncio.to_thread(ctl.run, "display", "-p", f"n{i}") for i in range(40)))
            assert many == [f"n{i}\n" for i in range(40)]          # each question gets its own answer
            assert await ctl.arun_all(("capture-pane", "-e", "-p", "-t", "=one:"), ("display", "-p", "#{cursor_x}")) == [plain, "0\n"]
            with pytest.raises(subprocess.CalledProcessError):
                await ctl.arun_all(("capture-pane", "-p", "-t", "=nobody:"), ("display", "-p", "x"))
            assert await ctl.arun("display", "-p", "in step") == "in step\n"       # an error shifts no answer
            with pytest.raises(OSError):
                ctl.run("display", "-p", "x")                      # on the loop it would wait for itself
        finally:
            ctl.close()
        await _soon(lambda: "web-ctl" not in server("list-sessions").stdout)
    asyncio.run(main())


@needs_tmux
def test_a_client_that_ended_is_an_error_at_once_and_comes_back(server, monkeypatch):
    monkeypatch.setattr(tmuxctl, "RETRY_SECS", 0.05)

    async def main():
        ctl = tmuxctl.Control(asyncio.get_running_loop())
        assert await ctl.arun("display", "-p", "x") == "x\n"
        server("kill-session", "-t", ctl.session)
        await _soon(lambda: not ctl.client.alive)
        await asyncio.sleep(0.06)
        assert await ctl.arun("display", "-p", "y") == "y\n"
        ctl.close()
    asyncio.run(main())


@needs_tmux
def test_without_a_server_nothing_is_started(tmp_path, monkeypatch):
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    monkeypatch.delenv("TMUX", raising=False)

    async def main():
        ctl = tmuxctl.Control(asyncio.get_running_loop())
        with pytest.raises(OSError):
            await ctl.arun("list-sessions")
        ctl.close()
    asyncio.run(main())
    assert not os.path.exists(tmp_path / f"tmux-{os.getuid()}" / "default")


@needs_tmux
def test_a_feed_tells_of_output_changes_no_size_and_ends_with_the_session(server):
    async def main():
        news, over = [], []
        feed = tmuxctl.Feed(asyncio.get_running_loop(), "one", lambda: news.append(1), lambda: over.append(1))
        await _soon(lambda: "client-" in server("list-clients").stdout)
        await asyncio.sleep(0.2)
        news.clear()
        await asyncio.sleep(0.3)
        assert not news                                            # a quiet pane says nothing
        server("send-keys", "-t", "one", "hello", "Enter")
        await _soon(lambda: news)
        assert server("display", "-p", "-t", "one", "#{window_width}x#{window_height}").stdout == "80x10\n"
        server("kill-session", "-t", "one")
        await _soon(lambda: over)
        assert not feed.alive
    asyncio.run(main())


@needs_tmux
def test_a_watched_session_is_not_an_attached_one(server):
    """`clanker close` tells of an attached terminal, and --idle leaves such a session alone:
    a viewer on the dashboard is none."""
    import fleet

    async def main():
        feed = tmuxctl.Feed(asyncio.get_running_loop(), "one", lambda: None, lambda: None)
        await _soon(lambda: server("display", "-p", "-t", "one", "#{session_attached}").stdout == "1\n")
        assert [p["attached"] for p in await asyncio.to_thread(fleet.panes)] == [False]
        feed.end()
    asyncio.run(main())


@needs_tmux
def test_a_watched_window_gets_its_size_back_from_a_web_terminal(server):
    """The last web terminal that closes puts the size back. A feed is no terminal that would hold it."""
    import serve
    sh = lambda script: subprocess.run(["sh", "-c", script], check=True)
    size = lambda: server("display", "-p", "-t", "one", "#{window_width}x#{window_height}").stdout.strip()

    async def main():
        feed = tmuxctl.Feed(asyncio.get_running_loop(), "one", lambda: None, lambda: None)
        await _soon(lambda: "client-" in server("list-clients").stdout)
        await asyncio.to_thread(sh, serve._web_size_take("one"))
        server("resize-window", "-t", "one", "-x", "120", "-y", "30")
        assert size() == "120x30"
        await asyncio.to_thread(sh, serve._web_size_back("one"))
        assert size() == "80x10"
        feed.end()
    asyncio.run(main())


# ─── file events ─────────────────────────────────────────────────────────────

def test_a_file_and_a_directory_tell_of_their_changes(tmp_path):
    async def main():
        w = fswatch.Watch(asyncio.get_running_loop())
        seen, f = [], tmp_path / "log"
        f.write_text("a\n")
        on_file, on_dir = (lambda n: seen.append(("file", n))), (lambda n: seen.append(("dir", n)))
        assert w.add(str(f), on_file) and w.add(str(tmp_path), on_dir)
        with open(f, "a") as x:
            for _ in range(50):
                x.write("b\n")
                x.flush()
        await _soon(lambda: ("file", "") in seen and ("dir", "log") in seen)
        seen.clear()
        (tmp_path / "new.tmp").write_text("1")
        os.replace(tmp_path / "new.tmp", tmp_path / "rec.json")    # how Claude Code writes a record
        await _soon(lambda: ("dir", "rec.json") in seen)
        w.remove(str(f), on_file)
        seen.clear()
        f.write_text("c\n")
        await _soon(lambda: ("dir", "log") in seen)
        assert ("file", "") not in seen
        assert not w.add(str(tmp_path / "nothing"), on_file)       # not there: the caller looks by itself
        w.close()
        assert not w.add(str(f), on_file)
    asyncio.run(main())


def test_a_file_that_went_can_be_watched_again(tmp_path):
    async def main():
        w, seen, f = fswatch.Watch(asyncio.get_running_loop()), [], tmp_path / "log"
        cb = lambda n: seen.append(n)
        f.write_text("a")
        assert w.add(str(f), cb)
        f.unlink()
        await _soon(lambda: seen and not w.watching(str(f)))
        f.write_text("b")
        seen.clear()
        assert w.add(str(f), cb)
        f.write_text("c")
        await _soon(lambda: seen)
        w.close()
    asyncio.run(main())
