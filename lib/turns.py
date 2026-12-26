"""Why a session at rest is at rest: done, waiting (it asks you), limit or error.

Owner 2026-11-30: "add 'done' state … it only says … waiting which is inaccurate".
A session at its prompt was always "waiting", whether it had finished its work or
had asked a question. The answer is in its last turn, which the agent's own
transcript holds:

  done     the turn ended and its last message asks nothing
  waiting  the last message asks you something (a question), the turn was
           interrupted, or no turn has run yet (a new session at its prompt)
  limit    the turn ended on a usage/rate-limit error
  error    the turn ended on another API error (overloaded, auth, account …)

Claude Code: <config dir>/projects/<cwd, non-alphanumerics as "-">/<sessionId>.jsonl
(the registry record names the config dir, cwd and sessionId). An API error is an
assistant entry with isApiErrorMessage and an `error` code. agy: the text of its
last PLANNER_RESPONSE (lib/agy.py reads it on the host). A dialog that holds the
session (permission, question form) is not decided here: the registry says it
("decision"). Reads are bounded (the file's last TAIL_BYTES) and cached by the
file's size and mtime, so a refresh every 2 s re-reads nothing unchanged.
"""
import json
import os
import re

TAIL_BYTES = 256 * 1024
_CACHE = {}                      # path -> ((size, mtime), result)
_CACHE_MAX = 512

LIMIT_RX = re.compile(
    r"rate.?limit|usage limit|limit reached|5-hour limit|weekly limit|quota|resource.?exhausted|too many requests|\b429\b",
    re.I,
)
_CODE_FENCE = re.compile(r"```.*?(```|\Z)", re.S)
_INLINE_CODE = re.compile(r"`[^`\n]*`")
_URL = re.compile(r"https?://\S+")
_MD_LINK = re.compile(r"\[([^\]\n]+)\]\([^)\s]*\)")
_TRAIL = re.compile(r"[\s*_~)\]\"'”’»]+$")
QUESTION_LINES = 4               # a question to the person sits in the closing lines
_STRUCTURED_TAG = re.compile(
    r"^\s*(?:[-*>]\s+)?(?:\*\*|__)?(NEEDS-YOU|MILESTONE|DONE|NEXT)(?:\*\*|__)?:\s*(?:\*\*|__)?\s*(.+?)\s*$"
)
_TAG_KIND = {"NEEDS-YOU": "question", "MILESTONE": "milestone", "DONE": "done", "NEXT": "next"}
_TAG_RANK = {"question": 4, "milestone": 3, "done": 2, "next": 1}
_HANDOFF = (
    r"\blet me know (?:which|what|if|whether|how|when|where)\b"
    r"|\btell me (?:which|what|if|whether|how)\b"
    r"|\breply with (?:your\b|which\b|what\b|the\b|\d|a\b|option)"
)


def structured_tag(text):
    """Explicit `(kind, summary)` line marker in `text` outside code fences, or None.
    Recognizes `NEEDS-YOU:`, `MILESTONE:`, `DONE:`, `NEXT:`."""
    if not text:
        return None
    t = _CODE_FENCE.sub("\n", text)
    best = None
    for ln in t.splitlines():
        m = _STRUCTURED_TAG.match(ln)
        if not m:
            continue
        raw_tag, val = m.group(1), m.group(2).strip()
        if re.match(r"^\s*(?:[-*>]\s+)?(?:\*\*|__)" + raw_tag + r":", ln):
            val = re.sub(r"\s*(?:\*\*|__)$", "", val).strip()
        if not val:
            continue
        kind = _TAG_KIND[raw_tag]
        if best is None or _TAG_RANK[kind] >= _TAG_RANK[best[0]]:
            best = (kind, val[:200])
    return best


def _prose(text):
    """`text` without code blocks and URLs; inline code keeps its words (they name what a
    question is about) but not the marks that would end a sentence."""
    t = _CODE_FENCE.sub(" ", text or "")
    t = _INLINE_CODE.sub(lambda m: re.sub(r"[?!:]|\.(?!\w)", "", m.group(0)[1:-1]), t)
    return _URL.sub(" ", _MD_LINK.sub(r"\1", t))


def asks(text):
    """The question the closing lines of `text` put to the person, or None. Code
    (fenced or inline) and URLs never count; only the last QUESTION_LINES lines do
    (a report may quote a question higher up)."""
    if not text:
        return None
    t = _prose(text)
    lines = [ln.strip() for ln in t.splitlines() if ln.strip()]
    for ln in reversed(lines[-QUESTION_LINES:]):
        if "?" not in ln:
            continue                     # no question here (the pattern below tries every start of a long line)
        s = _TRAIL.sub("", ln)
        # a dot inside a word ("CLAUDE.md", "v0.7.0") does not end the sentence
        m = re.search(r"((?:[^.!?:\n]|\.(?=\w))*\?)(?=\s|$)", s)
        if m and len(m.group(1).strip()) > 3:
            q = m.group(1).strip(" -*>#")
            return q[:200]
    return None


# What a message says when it needs the person but does not end on a question. Read from
# 1,788 real wake messages of 2026-12-21..23 (docs/NOTIFY.md). Text: re compiles each at its
# first use, and only the pings use them (3 ms of every `clanker ls`).
_SENTENCE = (r"[^.!?\n]+(?:\.(?=\w)[^.!?\n]*)*(?:[.!?]+|\n|\Z)")
_TO_YOU = (
    r"\b(may|can|shall|should|could) (i|we)\b|\b(do|did|would|will|could|can|are|have) you\b|\b(yes or no)\b"
    r"|\b(want|like) me to\b|\b(may|can|should|shall|could) (it|they|the|this|that|these|someone|our|its|two|gpu)\b.*\?"
    r"|\b(which|what|when|where|how|who)\b.*\b(you|your|i|we)\b.*\?"
    r"|\byour?\b.*\?|\bshould\b.*\?|\b(is|are) (it|that|this|these|those)\b.*\b(ok|okay|fine|all right)\b.*\?")
_NEEDS = (
    r"\b(wait(s|ing)?|blocked|hangs?|depends?) (for|on) (you\b|your (answer|approval|decision|go|ok|reply|yes|call|input|choice|word|sign))"
    r"|\bneed(s|ed)? (you to|from you|you for|your (answers?|approval|decisions?|ok|yes|word|go|two|usage|call|input|choice))\b|\b(need|needs|needed) from you\b|\bstill needs? you\b"
    r"|\byour (approval|answer|decision|ok|go-ahead|permission|sign-?in)\b[^.\n]*\b(is|are) (still )?(open|missing|needed|pending|required)\b"
    r"|\byour (call|decision):|\b(decision|question)s? for you\b|\byour call\b|\bonly you can\b|\b(two|three|one|some|a few|\d+) (quick )?(things?|decisions?|questions?) (from|for) you\b"
    r"|\b(one|two|three|\d+) decisions? (is|are)? ?(waiting|open|needed)\b"
    r"|(?:^|[:,;] |\b(?:or|just|please|and) )(reply|answer|say|type) (with )?[\"\u201c']|\byou(?:'ll| will)? (need|have) to\b|\bplease (approve|answer|decide|confirm|choose|pick|sign|log|reply|tell)\b"
    r"|\b(then )?tell me (it's done|when (you|it)|which one)")
_NOT_NEEDED = (r"^no\b|\b(nothing|no one|nobody|no longer|not|never|none|without|don't|doesn't|didn't|isn't|aren't|won't|no need)\b")


_QUOTED_ASK = r"[\"\u201c][^\"\u201d\n]*\?[\"\u201d]"      # a report that quotes a question asks nothing


def needs_you(text):
    """The sentence of `text` that asks the person for something, anywhere in it, or
    None: a question put to them ("Shall I move it?" in the middle of a report), or a
    statement that the work waits for them ("Waiting on you: approve GC-003"), or a
    closing-paragraph imperative handoff ("Let me know which option you prefer.").
    "Nothing is waiting on you" is none, and so is a heading that asks itself ("Was it us?")."""
    if not text:
        return None
    t = _prose(text)
    t = re.sub(_QUOTED_ASK, " ", re.sub(r"\*\*|__", "", t))
    ts = t.rstrip()
    paras = list(re.finditer(r"\n[ \t]*\n+", ts))
    last_para = paras[-1].end() if paras else 0
    ne_lines = [m.start() for m in re.finditer(r"(?m)^[ \t]*\S.*$", ts)]
    last_lines = ne_lines[-QUESTION_LINES] if len(ne_lines) >= QUESTION_LINES else 0
    closing_at = min(last_para, last_lines)
    found = None
    for m in re.finditer(_SENTENCE, t):
        s = m.group(0).strip(" \t\n-*>#|")
        if not s:
            continue
        in_closing = m.start() >= closing_at
        if s.endswith("?"):
            if (re.search(_TO_YOU, s, re.I) or re.search(_NEEDS, s, re.I)
                    or (in_closing and re.search(_HANDOFF, s, re.I) and not re.search(_NOT_NEEDED, s, re.I))):
                found = s
        elif (re.search(_NEEDS, s, re.I) or (in_closing and re.search(_HANDOFF, s, re.I))) and not re.search(_NOT_NEEDED, s, re.I):
            found = s
    return found[-200:] if found else None


def first_line(text):
    """The first line of prose in `text`: what a report says before its details."""
    return last_line("\n".join(reversed(_CODE_FENCE.sub(" ", text or "").splitlines())))


def last_line(text):
    """The last line of prose in `text` (code fences dropped), for a summary."""
    t = _CODE_FENCE.sub(" ", text or "")
    for ln in reversed(t.splitlines()):
        s = re.sub(r"\*\*|__|`", "", ln).strip(" -*>#|")
        if s and not set(s) <= set("-=_|:` "):
            return s[:200]
    return ""


def classify_text(text, interrupted=False):
    """(state, detail) of a turn that ended with `text` (the agent's last message)."""
    if interrupted:
        return "waiting", "interrupted: the turn was stopped before it finished"
    if text is None:
        return "waiting", "no turn yet"
    tag = structured_tag(text)
    if tag and tag[0] == "question":
        return "waiting", tag[1]
    q = asks(text)
    if q:
        return "waiting", q
    return "done", last_line(text)


# ─── Claude Code transcripts ───────────────────────────────────────────────

def _enc(path):
    return re.sub(r"[^A-Za-z0-9]", "-", path or "")


def transcript_path(rec):
    """The transcript of a Claude registry record, or None."""
    sid, sdir = rec.get("sessionId"), rec.get("sessions_dir")
    if not sid or not sdir or not re.fullmatch(r"[A-Za-z0-9-]+", str(sid)):
        return None
    projects = os.path.join(os.path.dirname(sdir.rstrip("/")), "projects")
    p = os.path.join(projects, _enc(rec.get("cwd")), f"{sid}.jsonl")
    if os.path.isfile(p):
        return p
    import glob
    hits = glob.glob(os.path.join(projects, "*", f"{sid}.jsonl"))   # the cwd moved since the start
    return max(hits, key=os.path.getmtime) if hits else None


class _tail_entries:
    """The entries at the end of a transcript, newest first (for `reversed`): the reader
    stops at the last turn, so the 256 KB before it are not parsed."""
    def __init__(self, path):
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - TAIL_BYTES))
            raw = f.read()
        self.lines = raw.splitlines()
        if size > TAIL_BYTES:
            self.lines = self.lines[1:]          # the first line is cut

    def __reversed__(self):
        for ln in reversed(self.lines):
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            if isinstance(e, dict):
                yield e


def _text_of(entry):
    c = (entry.get("message") or {}).get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        parts = [b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text"]
        return "\n".join(p for p in parts if p) or None
    return None


def claude_turn(entries):
    """(state, detail) of a Claude transcript's last turn (entries in file order). A command
    that Claude Code itself ran (/model, /effort: <local-command-stdout> follows it) is no
    message to Claude: what was said before it counts."""
    local = False
    for e in reversed(entries):
        t = e.get("type")
        if t == "user" and not e.get("isMeta") and not e.get("isCompactSummary"):
            c = (e.get("message") or {}).get("content")
            txt = c if isinstance(c, str) else " ".join(
                b.get("text", "") for b in (c or []) if isinstance(b, dict) and b.get("type") == "text")
            if "[Request interrupted by user" in (txt or ""):
                return classify_text(None, interrupted=True)
            if isinstance(c, list) and c and all(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
                continue                 # a tool's result: the turn went on after it
            head = (txt or "").lstrip()
            if head.startswith("<local-command-stdout"):
                local = True
                continue
            if local and head.startswith("<command-name>"):
                local = False
                continue
            if head:
                return "waiting", "your message has no reply yet"
            continue
        if t != "assistant":
            continue
        if e.get("isApiErrorMessage") or e.get("error"):
            msg = _text_of(e) or str(e.get("error") or "API error")
            kind = "limit" if LIMIT_RX.search(msg) or LIMIT_RX.search(str(e.get("error") or "")) else "error"
            return kind, last_line(msg)
        text = _text_of(e)
        if text is None:
            continue                     # thinking or a tool call only: look further back
        return classify_text(text)
    return classify_text(None)


def claude_rest(rec):
    """(state, detail) of an at-rest Claude session from its registry record; when
    its transcript cannot be read: ("waiting", "") — at rest, reason unknown."""
    try:
        p = transcript_path(rec)
        if not p:
            return "waiting", ""
        st = os.stat(p)
        key = (st.st_size, st.st_mtime_ns)
        hit = _CACHE.get(p)
        if hit and hit[0] == key:
            return hit[1]
        res = claude_turn(_tail_entries(p))
        if len(_CACHE) >= _CACHE_MAX:
            _CACHE.clear()
        _CACHE[p] = (key, res)
        return res
    except (OSError, ValueError):
        return "waiting", ""


def pending_dialog(rec):
    """What the dialog holding a Claude session asks, from the transcript's last tool call (2026-11-30: the ping
    body was one wrapped screen line, e.g. "it again as part of this deploy?"). AskUserQuestion: its question(s).
    Another tool (a permission prompt): "<tool>: <description, command or path>". None when unreadable."""
    try:
        p = transcript_path(rec)
        if not p:
            return None
        entries = _tail_entries(p)
    except (OSError, ValueError):
        return None
    done = set()                         # tool calls that have a result: their dialog is over
    for e in reversed(entries):
        c = (e.get("message") or {}).get("content")
        blocks = [b for b in (c if isinstance(c, list) else []) if isinstance(b, dict)]
        done.update(b.get("tool_use_id") for b in blocks if b.get("type") == "tool_result")
        if e.get("type") != "assistant" or e.get("isSidechain"):
            continue
        uses = [b for b in blocks if b.get("type") == "tool_use"]
        if not uses:
            continue
        uses = [b for b in uses if not b.get("id") or b["id"] not in done]
        if not uses:
            return None                  # not written yet, or a subagent asks
        b = uses[-1]
        name, inp = b.get("name") or "tool", b.get("input") or {}
        if name == "AskUserQuestion":
            qs = [q.get("question", "").strip() for q in inp.get("questions") or [] if isinstance(q, dict)]
            qs = [q for q in qs if q]
            if qs:
                more = f" (+{len(qs) - 1} more)" if len(qs) > 1 else ""
                return (qs[0] + more)[:300]
        if name == "ExitPlanMode":
            return "a plan is ready for your approval"
        what = next((str(inp[k]) for k in ("description", "command", "file_path", "url", "pattern") if inp.get(k)), "")
        return f"{name}: {' '.join(what.split())}"[:200].rstrip(": ")
    return None


# ─── agy transcripts (lines read on the host by lib/agy.py) ────────────────

def agy_turn(turn_info):
    """(state, detail) of an agy session at rest from its turn info: either a
    legacy last-PLANNER_RESPONSE text (str or None) or a rich transcript dict
    from lib/agy.py."""
    if isinstance(turn_info, dict):
        ask_q = turn_info.get("ask_question")
        if ask_q:
            return "waiting", str(ask_q)[:300]
        err = turn_info.get("error_msg")
        status = str(turn_info.get("status") or "").upper()
        if err or status == "ERROR":
            msg = str(err or turn_info.get("text") or "")
            if LIMIT_RX.search(msg):
                return "limit", last_line(msg) or "usage limit reached"
            return "error", last_line(msg) or "agent error"
        if status in ("CANCELED", "CANCELLED"):
            return "waiting", "interrupted: turn canceled"
        if turn_info.get("pending_user"):
            return "waiting", "your message has no reply yet"
        return classify_text(turn_info.get("text"))
    return classify_text(turn_info)
