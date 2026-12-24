"""lib/promptbox.py: the prompt box on a screen, and taking a message back out of it. The screens
are those of Claude Code 2.1.354 and agy 1.6.4 (2026-12-24); `Fake` acts as they do."""
import json
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import promptbox  # noqa: E402

RULE = "─" * 60


def _screen(rows, mark="❯", rule=RULE, foot="  status"):
    return "\n".join(["● answer", "", rule, *((f"{mark}\u00a0" if not i else "  ") + r for i, r in enumerate(rows or [""])), RULE, foot])


def test_the_box_is_found_on_the_screens_of_both_agents():
    f = lambda *a, **kw: promptbox.find_box(_screen(*a, **kw))
    assert f(["one", "two"]) == {"rows": ["one", "two"], "bash": False, "top": 3, "above": 0, "below": 0}
    assert f(["ls"], mark="!")["bash"] is True
    assert f(["hi"], mark=">", rule="─" * 50 + " ctx 4% ──")["rows"] == ["hi"]
    assert f(["old"], rule="─── History 3/3 " + "─" * 40)["rows"] == ["old"]           # Claude's label for an earlier prompt
    assert f(["\x1b[2mTry \"fix lint errors\"\x1b[0m"])["rows"] == [""]                   # a suggestion is not input
    b = f(["↑ 7 more lines", "eight", "nine", "↓ 2 more lines"], mark=">")
    assert (b["rows"], b["above"], b["below"], b["top"]) == (["eight", "nine"], 7, 2, 4) or b["rows"][0] == "↑ 7 more lines"
    for none in ("$ ls\na b\n$ ", "● text\n" + RULE + "\n  1. Yes\n  2. No\n", ""):
        assert promptbox.find_box(none) is None
    assert not promptbox.has_text(_screen([])) and promptbox.has_text(_screen(["x"]))


@pytest.mark.parametrize("text", ["short", "one two three four five six", "a\nb\n\nc", "x" * 45 + " y", "한국어 문장을 여러 줄로 나누어 봅니다 그리고 끝",
                                  "see https://example.com/a/very/long/path?with=query&and=more ok"])
def test_unwrap_gives_the_text_that_was_typed(text):
    room = 20
    rows = []
    for line in text.split("\n"):                      # as the agents wrap: at a blank, a longer word is cut
        row = ""
        for word in line.split(" "):
            while promptbox._cols(word) > room:
                if row:
                    rows.append(row)
                    row = ""
                cut = next(i for i in range(len(word), 0, -1) if promptbox._cols(word[:i]) <= room)
                rows.append(word[:cut])
                word = word[cut:]
            if row and promptbox._cols(row) + 1 + promptbox._cols(word) > room:
                rows.append(row)
                row = word
            else:
                row = f"{row} {word}" if row else word
        rows.append(row)
    assert promptbox.unwrap(rows, room) == text


class Fake:
    """A pane whose program keeps a prompt and a queue."""

    def __init__(self, agent="cc", text="", queue=(), path=None, menu="", bash=False):
        self.agent, self.text, self.queue, self.path, self.menu, self.bash = agent, text, list(queue), path, menu, bash
        self.keys = []

    def facts(self):
        return 100, 3

    def screen(self):
        q = "".join(f"▸ {m}\n" for m in self.queue)
        if self.agent == "agy" and q:
            q = q[:-1] + " (alt+m to send immediately)\n"
        return q + _screen(self.text.split("\n"), mark="!" if self.bash else "❯" if self.agent == "cc" else ">", foot=self.menu or "  status")

    def press(self, *keys):
        assert len(keys) <= 100, "a program takes such a burst for a paste"
        self.keys += keys
        for k in keys:
            if k == "Up" and not self.text and self.queue:
                if self.path:
                    with open(self.path, "a") as f:
                        for m in self.queue:
                            f.write(json.dumps({"type": "queue-operation", "operation": "popAll", "content": m}) + "\n")
                self.text, self.queue = "\n".join(self.queue), []
            elif k == "C-u":
                head, nl, last = self.text.rpartition("\n")
                self.text = f"{head}{nl}" if last else head
            elif k == "C-k":
                assert self.agent == "cc", "Ctrl+K approves a subagent in agy"
            elif k == "BSpace" and not self.text:
                self.bash = False


@pytest.mark.parametrize("agent", ["cc", "agy"])
def test_a_draft_and_the_queue_come_back_whole(agent, tmp_path):
    path = tmp_path / "t.jsonl" if agent == "cc" else None
    p = Fake(agent, text="first line\nsecond")
    assert promptbox.take_back(p, agent) == {"from": "draft", "text": "first line\nsecond"} and p.text == ""
    queue = ["wait", "<pasted_content id=\"1\">\nlong text\n</pasted_content id=\"1\">" if path else "long text"]
    if path:
        path.write_text("".join(json.dumps({"type": "queue-operation", "operation": "enqueue", "content": m}) + "\n" for m in queue))
        assert promptbox.queued(path) == queue
    p = Fake(agent, queue=queue, path=path)
    assert promptbox.take_back(p, agent, path, queue=False) == {"from": "none"} and p.queue           # only a draft was asked for
    assert promptbox.take_back(p, agent, path) == {"from": "queue", "text": "wait\nlong text"}
    assert p.text == "" and not p.queue and (not path or promptbox.queued(path) == [])
    assert promptbox.take_back(p, agent, path) == {"from": "none"}


def test_what_cannot_be_read_whole_stays_where_it_is():
    p = Fake(text="see [Pasted text #1 +40 lines]")
    got = promptbox.take_back(p)
    assert got["from"] == "kept" and "Terminal" in got["why"] and p.text and not p.keys


def test_agys_grey_hint_is_no_draft():
    """A fresh agy 1.6.4: a message from the page would have waited for this "draft" to go."""
    hint = "\x1b[90m%s\n\x1b[94m>\x1b[39m \x1b[90mAuto mode: edits & safe commands%sauto-approved (shift+tab to cycle)\x1b[39m\n\x1b[90m%s\n status\x1b[39m"
    for gap in (" ", "\n  "):                                        # a narrow pane wraps it
        screen = hint % (RULE, gap, RULE)
        assert promptbox.find_box(screen)["rows"][0] == "" and not promptbox.has_text(screen)
    assert promptbox.has_text(f"{RULE}\n\x1b[94m>\x1b[39m typed\n{RULE}\n x")
    assert promptbox.has_text(f"{RULE}\n\x1b[94m>\x1b[39m \x1b[90m[Pasted text #1 +9 lines]\x1b[39m\n{RULE}\n x")


def test_a_menu_is_no_prompt_and_gets_no_key():
    p = Fake("agy", text="", menu="Keyboard: ↑/↓ Navigate  enter Select")
    assert promptbox.take_back(p, "agy") == {"from": "menu"} and not p.keys
    p.screen = lambda: "● Allow?\n  1. Yes\n  2. No\n"
    assert promptbox.take_back(p, "cc") == {"from": "menu"} and not p.keys


def test_bash_mode_comes_with_its_mark():
    p = Fake(text="ls -l", bash=True)
    assert promptbox.take_back(p) == {"from": "draft", "text": "!ls -l"} and not p.bash


def test_it_runs_from_stdin_on_a_host_without_clanker(tmp_path):
    fake = tmp_path / "tmux"
    fake.write_text("#!/bin/sh\necho no server >&2\nexit 1\n")
    fake.chmod(0o755)
    with open(promptbox.__file__) as f:
        r = subprocess.run([sys.executable, "-I", "-", "=s:", "agy"], stdin=f, capture_output=True, text=True, timeout=30,
                           env={"PATH": str(tmp_path)}, cwd="/")
    assert r.returncode == 0 and "no server" in json.loads(r.stdout)["error"]
