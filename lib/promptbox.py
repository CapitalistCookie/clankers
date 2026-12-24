"""An agent's prompt box on the screen, and taking a message back out of it (docs/WEB-INPUT.md).

Standard library only and one file, because it also runs on an agy host: `python3 - ARGS <this file`.

Read from the real programs on 2026-12-24 (Claude Code 2.1.354, agy 1.6.4), both alike:
- Up on an empty box takes back EVERY queued message at once.
- Ctrl+U, repeated, empties the box: a line's text, then its line end. Ctrl+L does not. More than
  about 100 keys in one burst are taken for a paste, and nothing happens.
- A line wraps at the pane's width minus 4 (Claude) or 3 (agy); a longer word is cut there.
Claude's transcript has a `queue-operation` record `popAll` with the exact text of each message
that Up took back. agy's has nothing, but its box counts the rows that it hides ("↑ 3 more lines"),
so the whole text can be read from the screen.
"""
import json
import os
import re
import subprocess
import sys
import time
import unicodedata

ROOM = {"cc": 4, "agy": 3}                 # columns that the box takes from the pane's width
BURST = 50                                 # keys in one send-keys
_AGY_MENU = re.compile(r"^\s*(?:Keyboard: |↑/↓ Navigate)", re.M)     # below the box, while a menu is open
AGY_QUEUE = "(alt+m to send immediately)"  # agy shows it behind the last queued message

_SGR_TOKEN = re.compile(r"\x1b\[([0-9;]*)m|\x1b\[[0-9;?]*[A-Za-z]|([^\x1b]+)")
_ESC = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_RULE = re.compile(r"\s*─{3,}(?:[^─]{1,60}─{2,})?\s*$")        # also "─── History 3/3 ───", "─── ctx 4% ──"
_MARK = re.compile(r"\s*([❯>!])(?:[\s\u00a0]|$)")
_MORE = re.compile(r"\s*([↑↓]) (\d+) more lines?\s*$")
# agy's hint in an empty box ("> Auto mode: … (shift+tab to cycle)") is grey, what is typed is not
_AGY_HINT = re.compile(r"(>\x1b\[39m )\x1b\[90m[^\[\x1b\u2500][^\x1b\u2500]*\x1b\[39m")
_PLACEHOLDER = re.compile(r"\[(?:Pasted text|Image|\.\.\.Truncated text) #\d+[^\]]*\]")


def undimmed(line):
    """The text of a captured line (`capture-pane -e`) without what is drawn dim
    (SGR 2). Claude draws its prompt-box suggestions dim (`❯ ^[[2mdelete the
    clones…^[[0m`, 2026-10-29); typed text is not dim."""
    out, dim = [], False
    for m in _SGR_TOKEN.finditer(line):
        if m.group(1) is not None:
            ps = [int(x) if x.isdigit() else 0 for x in (m.group(1).split(";") if m.group(1) else ["0"])]
            i = 0
            while i < len(ps):
                if ps[i] in (38, 48):            # extended colour: skip its arguments (5;n or 2;r;g;b)
                    i += 3 if i + 1 < len(ps) and ps[i + 1] == 5 else 5
                    continue
                if ps[i] == 2:
                    dim = True
                elif ps[i] in (0, 22):
                    dim = False
                i += 1
        elif m.group(2) and not dim:
            out.append(m.group(2))
    return "".join(out)


def _cols(text):
    return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def unwrap(rows, room):
    """The text that was wrapped into `rows` at `room` columns."""
    out = rows[:1]
    for was, row in zip(rows, rows[1:]):
        head = row.split(" ", 1)[0]
        if was and head and _cols(was) + 1 + _cols(head) > room:
            cut = _cols(was) >= room - 1 and _cols(was.rsplit(" ", 1)[-1]) + _cols(head) > room
            out[-1] += ("" if cut else " ") + row        # a word that was cut, or a row that was full
        else:
            out.append(row)
    return "\n".join(out)


def find_box(screen):
    """The prompt box on a captured screen (`capture-pane -e -p`), or None when there is none (a
    menu, a dialog, a shell): {rows, bash, top: the screen row of rows[0], above, below}. above and
    below: how many rows it hides; None when it hides some and does not say how many (Claude shows
    about 15). Text that is drawn dim is a suggestion, not input."""
    lines = _AGY_HINT.sub(lambda m: m.group(1) + "\n" * m.group(0).count("\n"), screen).split("\n")
    plain = [_ESC.sub("", ln) for ln in lines]
    rules = [i for i, ln in enumerate(plain) if _RULE.match(ln) and len(ln.strip()) > 10]
    for rule, end in reversed(list(zip(rules, rules[1:]))):
        top = rule + 1
        if end <= top:
            continue
        mark = _MARK.match(plain[top])
        if not mark and not (end - top > 9 and all(not ln[:2].strip() for ln in plain[top:end])):
            continue
        above, below = (0 if mark else None), 0
        rows = [undimmed(ln) for ln in lines[top:end]]
        if mark:
            rows[0] = _MARK.sub("", rows[0], count=1)
        rows = [r if mark and i == 0 else re.sub(r"^ {1,2}", "", r) for i, r in enumerate(rows)]
        rows = [r.replace("\u00a0", " ").rstrip() for r in rows]
        first, last = _MORE.match(rows[0]), _MORE.match(rows[-1])
        if last and last.group(1) == "↓" and len(rows) > 1:
            below = int(last.group(2))
            rows.pop()
        if first and first.group(1) == "↑":
            above = int(first.group(2))
            rows.pop(0)
            top += 1
        return {"rows": rows, "bash": bool(mark) and mark.group(1) == "!", "top": top, "above": above, "below": below}
    return None


def text_of(box, width, agent="cc"):
    return unwrap(box["rows"], width - ROOM[agent]).strip("\n")


# ─── Claude's queue, from its transcript ───────────────────────────────────

_QUEUE_TAIL = 2 * 1024 * 1024
_PASTED = re.compile(r"\s*<pasted_content\b[^>]*>\n?(.*?)\n?</pasted_content\b[^>]*>\s*", re.S)


def unpasted(text):
    """`text` without the tags that Claude puts around what was pasted."""
    return _PASTED.sub(lambda m: "\n" + m.group(1) + "\n", text).strip("\n") if "<pasted_content" in text else text


def _queue_ops(path, since=None):
    """[(operation, text)] of the transcript's queue records, from byte `since` or its last 2 MB."""
    out = []
    try:
        with open(path, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - _QUEUE_TAIL) if since is None else since)
            for raw in f.read().split(b"\n"):
                if b'"queue-operation"' not in raw:
                    continue
                try:
                    d = json.loads(raw)
                except ValueError:
                    continue
                if d.get("type") == "queue-operation":
                    c = d.get("content")
                    out.append((d.get("operation"), c if isinstance(c, str) else ""))
    except OSError:
        pass
    return out


def queued(path):
    """The messages that wait in Claude's queue now, oldest first."""
    q = []
    for op, text in _queue_ops(path):
        if op == "enqueue":
            q.append(text)
        elif op == "popAll":
            q = []
        elif q:                                  # dequeue / remove: names the text, or is the oldest
            q.remove(text) if text in q else q.pop(0)
    return q


# ─── taking a message back for editing ─────────────────────────────────────

class Pane:
    """One pane of the tmux server that this process reaches."""

    def __init__(self, target, tmux=("tmux",)):
        self.target, self.tmux = target, list(tmux)

    def _run(self, *args):
        r = subprocess.run([*self.tmux, *args], capture_output=True, text=True, timeout=4)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or "tmux failed").strip()[:200])
        return r.stdout

    def screen(self):
        return self._run("capture-pane", "-e", "-p", "-t", self.target)

    def facts(self):
        """(width, the cursor's row)"""
        w, y = self._run("display-message", "-p", "-t", self.target, "#{pane_width} #{cursor_y}").split()
        return int(w), int(y)

    def press(self, *keys):
        for i in range(0, len(keys), BURST):
            if i:
                time.sleep(0.03)                 # so that the program does not read them as one paste
            self._run("send-keys", "-t", self.target, "--", *keys[i:i + BURST])


def _until(look, secs, step=0.03):
    end = time.monotonic() + secs
    while True:
        got = look()
        if got or time.monotonic() > end:
            return got
        time.sleep(step)


def _full(pane):
    """The box when it has text, else None."""
    box = find_box(pane.screen())
    return box if box and any(box["rows"]) else None


def _read_all(pane, box):
    """Every row of a box that counts what it hides: go up through it. None when that fails."""
    rows = {}
    for _step in range(200):
        for i, r in enumerate(box["rows"]):
            rows[box["above"] + i] = r
        if not box["above"]:
            most = max(rows)
            return [rows[i] for i in range(most + 1)] if len(rows) == most + 1 else None
        at = box["above"] + pane.facts()[1] - box["top"]        # the cursor's row: Up beyond row 0 brings history
        was = box["above"]
        pane.press(*["Up"] * max(1, min(at, at - was + len(box["rows"]) - 1)))
        box = _until(lambda: next((b for b in [find_box(pane.screen())]
                                   if b and b["above"] is not None and b["above"] < was), None), 1.0)
        if not box:
            return None
    return None


def _empty(pane, agent, rows=0):
    """Empty the prompt box. True when the screen shows it empty."""
    end = time.monotonic() + 6
    while time.monotonic() < end:
        box = _full(pane)
        if not box:
            return True
        n = 2 * (max(rows, len(box["rows"]) + (box["above"] or 0) + box["below"])) + 2
        if agent == "agy":                       # Ctrl+K approves a subagent there: go to the end instead
            pane.press(*["Down"] * (n // 2), "C-e")
        else:
            pane.press(*["C-k"] * n)
        pane.press(*["C-u"] * n, *(["BSpace"] if box["bash"] else []))
        if _until(lambda: not _full(pane), 0.6):
            return True
    return False


def _kept(what):
    return {"from": "kept", "why": f"The terminal's prompt {what}: edit it in Terminal"}


def has_text(screen):
    """True when text stands in the prompt box on this captured screen."""
    box = find_box(screen)
    return bool(box and any(box["rows"]))


def take_back(pane, agent="cc", path=None, queue=True):
    """Take what stands in the prompt, or (`queue`) waits in the queue, out of the terminal. `path`:
    Claude's transcript. {from: queue|draft, text} · {from: none} · {from: menu}: there is no prompt box ·
    {from: kept, why}: text that cannot be read whole; it stays where it is."""
    screen = pane.screen()
    box = find_box(screen)
    if box is None or (agent == "agy" and _AGY_MENU.search(_ESC.sub("", screen))):
        return {"from": "menu"}
    width, _y = pane.facts()
    source = "draft"
    if not any(box["rows"]):
        if not queue:
            return {"from": "none"}
        if AGY_QUEUE not in screen if agent == "agy" else not (path and queued(path)):
            return {"from": "none"}
        source, since = "queue", os.path.getsize(path) if path else 0
        pane.press("Up")
        if agent != "agy":
            took = _until(lambda: [t for op, t in _queue_ops(path, since) if op == "popAll"], 1.5)
            if took:
                _until(lambda: _full(pane), 1.0)
            _empty(pane, agent)                  # also when Up came too late and brought an old message
            return {"from": "queue", "text": "\n".join(unpasted(t) for t in took)} if took else {"from": "none"}
        box = _until(lambda: _full(pane), 1.5)
        if not box:
            return {"from": "none"}
    if any(_PLACEHOLDER.search(r) for r in box["rows"]):
        return _kept("holds a paste or an image")
    if box["above"] or box["below"]:
        box = dict(box, rows=_read_all(pane, box))
    if box["above"] is None or box["rows"] is None:
        return _kept("holds a long text")
    text = ("!" if box["bash"] else "") + text_of(box, width, agent)
    if not _empty(pane, agent, len(box["rows"])):
        return _kept("did not let its text go")
    return {"from": source, "text": text}


def main(argv):
    """`python3 - TARGET AGENT [draft]`, on an agy host: one JSON line."""
    try:
        out = take_back(Pane(argv[0]), argv[1], queue="draft" not in argv[2:])
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as e:
        out = {"error": f"{type(e).__name__}: {e}"[:200]}
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
