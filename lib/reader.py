"""Chat's data source: a session's transcript file as message units.

The transcript is the ground truth of a conversation, so the web terminal's Chat draws
THAT as HTML (docs/MOBILE-READER.md). This module reads one file, on this machine or on an
agy host over ssh, and turns its lines into units. Which file belongs to a session is not
decided here: lib/serve.py asks Claude's own registry record (lib/turns.transcript_path)
or the agy host. There is no guess: a wrong conversation is worse than none.

- Every unit has `at`, the byte offset of its line. A page of units ends where the next
  one starts, so paging back leaves no hole.
- A line of any length is read to its end. One over LINE_MAX is skipped, with a unit that
  says so; it never stops the reading.
- An unknown or malformed line is skipped, never fatal.
- Text that a program put into the conversation (a task notification, a compaction summary,
  another agent's message) is a `note`, not something the person wrote.
"""

import inspect
import json
import os
import re

import promptbox

TAIL_BYTES = 512 * 1024          # one read
READ_BUDGET = 4 * 1024 * 1024    # one page reads at most this much, or on until it has a record
LINE_MAX = 8 * 1024 * 1024       # a longer line is skipped, and said so
MAX_UNITS = 100                  # records in one page
FIND_MAX = 200                   # records one search returns

# The lines that can become a unit. Most of a real transcript is other records, and some of
# those are large: they are dropped before the JSON parser sees them.
_SHOWN = r'"type":\s*"(?:user|assistant)"|"queued_command"|"source"\s*:'
_NEWS = _SHOWN + r'|"operation":\s*"(?:enqueue|popAll)"'


# ─── Reading lines (these also run on an agy host: see _remote_cmd) ───

def read_back(path, before, want, rx, chunk, budget, line_max, until=0):
    """The last `want` lines that match `rx` and end at byte `before` (a line start; None:
    the end of the last complete line). Reads back until it has them, or `budget` bytes, or
    byte `until`; at least one line when there is one. {size, end, start, rows: [[at, text]]},
    text None for a line over `line_max`. `start` is where the next older page ends."""
    import os, re
    rx = re.compile(rx.encode())
    with open(path, "rb") as f:
        size = f.seek(0, os.SEEK_END)
        end = size if before is None else max(0, min(before, size))
        while before is None and end > 0:          # leave out a line that is still being written
            lo = max(0, end - chunk)
            f.seek(lo)
            i = f.read(end - lo).rfind(b"\n")
            end = lo + i + 1
            if i >= 0:
                break
        rows, lo, start, buf, over = [], end, end, b"", False
        while lo > 0 and len(rows) < want and (start > until if until else (end - lo < budget or not rows)):
            n = min(chunk, lo)
            lo -= n
            f.seek(lo)
            buf = f.read(n) + buf
            if over:                                # inside a line that is too long: find its start
                i = buf.rfind(b"\n") + 1
                if not i and lo > 0:
                    buf = b""
                    continue
                rows.insert(0, [lo + i, None])
                start, buf, over = lo + i, buf[:i], False
            cut = buf.find(b"\n") + 1 if lo > 0 else 0
            if lo > 0 and cut in (0, len(buf)):     # no line starts in here yet
                if len(buf) > line_max:
                    over, buf = True, b""
                continue
            got, at = [], lo + cut
            for ln in buf[cut:].split(b"\n")[:-1]:
                if len(ln) > line_max:
                    got.append([at, None])
                elif rx.search(ln):
                    got.append([at, ln.decode("utf-8", "replace")])
                at += len(ln) + 1
            rows[:0] = got
            start, buf = lo + cut, buf[:cut]
        if len(rows) > want:
            rows = rows[-want:]
            start = rows[0][0]
    return {"size": size, "end": end, "start": start, "rows": rows}


def read_on(path, offset, rx, chunk, line_max):
    """The lines from byte `offset` (a line start) on that match `rx`, one chunk at most, or
    the whole of a longer line: {size, offset, more, rows}. {size, reset: True} when `offset`
    is not a line start of this file (it was rewritten)."""
    import os, re
    rx, size, rows, pos = re.compile(rx.encode()), os.path.getsize(path), [], offset
    if offset > size:
        return {"size": size, "reset": True}
    with open(path, "rb") as f:
        f.seek(max(0, offset - 1))
        if offset and f.read(1) != b"\n":
            return {"size": size, "reset": True}
        buf = f.read(chunk)
        cut = buf.rfind(b"\n") + 1
        while buf and not cut and len(buf) <= line_max:
            add = f.read(chunk)
            if not add:
                break
            buf += add
            cut = buf.rfind(b"\n") + 1
        if not cut and len(buf) > line_max:
            p, i = offset + len(buf), -1
            while i < 0:
                add = f.read(chunk)
                if not add:
                    break                           # it is still being written
                i = add.find(b"\n")
                p += len(add) if i < 0 else i + 1
            if i >= 0:
                rows, pos = [[offset, None]], p
        for ln in buf[:cut].split(b"\n")[:-1]:
            if len(ln) > line_max:
                rows.append([pos, None])
            elif rx.search(ln):
                rows.append([pos, ln.decode("utf-8", "replace")])
            pos += len(ln) + 1
    return {"size": size, "offset": pos, "more": offset < pos < size, "rows": rows}


def read_wait(path, offset, rx, chunk, line_max, state, was, wait):
    """read_on, but it answers when there is something, or after `wait` s. `state` is the
    file in which agy's status line keeps its own state (scripts/agy-statusline.py): `asks`
    says whether agy holds a question open, and a value other than `was` is news too."""
    import json, os, time
    end = time.time() + wait
    while True:
        try:
            with open(os.path.expanduser(state)) as f:
                s = json.load(f).get("state") or {}
            asks = bool(s.get("tool_confirmation_pending") or any(
                x.get("status") in ("waiting", "waiting_for_approval", "needs_approval", "blocked")
                for x in s.get("subagents") or [] if isinstance(x, dict)))
        except (OSError, ValueError, AttributeError):
            asks = None
        r = read_on(path, offset, rx, chunk, line_max)
        if r.get("reset") or r["rows"] or asks != was or time.time() >= end:
            return dict(r, asks=asks)
        offset = r["offset"]
        if not r["more"]:
            time.sleep(0.5)


def scan(path, needles, rx, most, line_max):
    """The newest `most` lines that match `rx` and contain one of `needles` (lower case)."""
    import collections, os, re
    rx, rows, at = re.compile(rx.encode()), collections.deque(maxlen=most), 0
    with open(path, "rb") as f:
        for ln in f:
            if len(ln) <= line_max and rx.search(ln):
                text = ln.decode("utf-8", "replace")
                low = text.lower()
                if any(n in low for n in needles):
                    rows.append([at, text])
            at += len(ln)
    return {"size": at, "rows": list(rows)}


# ─── Lines to units ───

RESULT_TRUNC = 1500
TEXT_MAX = 20000                 # a message of a person, or a note
DIFF_ROWS = 200                  # rows of the changes that one tool made; the page says when there are more
DIFF_LINE = 500                  # characters of one row

def _tool_detail(block):
    inp = block.get("input") or {}
    for key in ("command", "file_path", "description", "prompt", "pattern",
                "query", "url", "skill"):
        v = inp.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip().splitlines()[0][:100]
    return ""


_SAFE_CID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_AGY_DETAIL_KEYS = (
    "CommandLine", "command", "Path", "path", "TargetFile", "file_path",
    "DirectoryPath", "SearchPath", "Prompt", "prompt", "Role",
    "Description", "description", "toolSummary", "query", "Query",
    "url", "Url", "URL", "Action", "action", "Pattern", "pattern",
    "Message", "Recipient", "ImageName",
)


def _unquote_agy_arg(v):
    """Unwrap JSON-encoded string values seen in agy transcript tool_calls args."""
    if isinstance(v, str):
        s = v.strip()
        if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
            try:
                parsed = json.loads(s)
                if isinstance(parsed, str):
                    return parsed
            except (json.JSONDecodeError, ValueError):
                pass
        return v
    return "" if v is None else str(v)


def _agy_tool_detail(tc):
    """Extract a concise 1-line summary from an agy tool_call entry."""
    if not isinstance(tc, dict):
        return ""
    args = tc.get("args")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (json.JSONDecodeError, ValueError):
            s = args.strip()
            return s.splitlines()[0][:100] if s else ""
    if not isinstance(args, dict):
        return ""
    for key in _AGY_DETAIL_KEYS:
        if key in args:
            val = _unquote_agy_arg(args[key]).strip()
            if val:
                return val.splitlines()[0][:100]
    return ""


def _strip_agy_meta_headers(text):
    """Strip leading 'Created At: ...' / 'Completed At: ...' metadata lines from agy tool results."""
    lines = (text or "").splitlines()
    i = 0
    while i < len(lines) and (
        lines[i].startswith("Created At:") or lines[i].startswith("Completed At:")
    ):
        i += 1
    return "\n".join(lines[i:]).strip()


def _clip(text, most):
    """{text} or, when it is longer than `most`, {text, cut: its full length}."""
    return {"text": text} if len(text) <= most else {"text": text[:most], "cut": len(text)}


def _note(label, text="", ts=""):
    return {"role": "note", "ts": ts, "label": label[:160], "tools": [], **_clip(text.strip(), TEXT_MAX)}


def _tag(name, text):
    m = re.search(rf"<{name}(?:\s[^>]*)?>(.*?)</{name}>", text, re.S)
    return m.group(1).strip() if m else ""


_PEER = re.compile(r'<(?:agent-message|teammate-message|cross-session-message)\s([^>]*)>')
_AGY_WRAP = re.compile(r"\s*<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>", re.S)


def _said(text, ts, d):
    """A `user` record's text: what the person wrote (role user), or a note for text that a
    program put there. `d` is the record: Claude marks its own text with isMeta,
    isCompactSummary and origin.kind."""
    text = promptbox.unpasted((text or "").strip()).strip()
    if not text:
        return None
    kind = (d.get("origin") or {}).get("kind") if isinstance(d.get("origin"), dict) else None
    if d.get("isCompactSummary"):
        return _note("Summary of the earlier conversation", text, ts)
    if text.startswith("<system-reminder"):
        return _note("System reminder", _tag("system-reminder", text) or text, ts)
    if text.startswith("[Request interrupted by user"):
        return _note("You interrupted the agent", "", ts)
    if text.startswith("<task-notification") or kind == "task-notification":
        return _note("Background task: " + (_tag("summary", text) or _tag("status", text) or "news"), text, ts)
    peer = _PEER.search(text[:600])
    if peer or kind == "peer":
        who = re.search(r'(?:from-name|teammate_id|from)="([^"]*)"', peer.group(1)) if peer else None
        return _note("Message from " + (who.group(1) if who else "another agent"), text, ts)
    if "<command-name>" in text[:400]:
        args = _tag("command-args", text)
        return {"role": "user", "ts": ts, "tools": [],
                **_clip(_tag("command-name", text) + (" " + args if args else ""), TEXT_MAX)}
    if text.startswith("<bash-input>"):
        return {"role": "user", "ts": ts, "tools": [], **_clip("!" + _tag("bash-input", text), TEXT_MAX)}
    if text.startswith(("<local-command-stdout", "<local-command-stderr", "<bash-stdout", "<bash-stderr")):
        out = "\n".join(x for x in (_tag(t, text) for t in (
            "local-command-stdout", "local-command-stderr", "bash-stdout", "bash-stderr")) if x)
        return _note("Command output: " + out.splitlines()[0], out, ts) if out else None
    if d.get("isMeta") or text.startswith("<local-command-caveat") or kind not in (None, "human"):
        first = re.sub(r"<[^>]*>", "", text).strip().splitlines()
        return _note("Added by the program: " + (first[0] if first else ""), text, ts)
    return {"role": "user", "ts": ts, "tools": [], **_clip(text, TEXT_MAX)}


def _unjson(v):
    """agy writes a tool's arguments as JSON inside strings."""
    if isinstance(v, str) and v.strip()[:1] in ('"', "[", "{"):
        try:
            return json.loads(v)
        except ValueError:
            pass
    return v


def _asked(questions):
    """The questions of an AskUserQuestion / ask_question call: [{q, multi, options: [{label, desc}]}]."""
    out = []
    qs = _unjson(questions)
    for q in qs if isinstance(qs, list) else []:
        q = _unjson(q)
        if not isinstance(q, dict):
            q = {"question": q}
        opts = _unjson(q.get("options"))
        out.append({
            "q": str(_unjson(q.get("question")) or q.get("header") or ""),
            "multi": bool(q.get("multiSelect") or q.get("is_multi_select")),
            "options": [{"label": str(o.get("label") or ""), "desc": str(o.get("description") or "")}
                        if isinstance(o, dict) else {"label": str(o), "desc": ""}
                        for o in (opts if isinstance(opts, list) else [])]})
    return out


def _tool(name, detail, inp):
    """One tool line. A question and a plan are for the person, so they come whole."""
    t = {"name": name, "detail": detail}
    if isinstance(inp, dict):
        if name in ("AskUserQuestion", "ask_question"):
            t["ask"] = _asked(inp.get("questions") or ([inp] if inp.get("question") else []))
        elif name == "update_steps" and isinstance(_unjson(inp.get("steps")), list):
            t["steps"] = [{"text": str(s.get("title") or ""), "status": str(s.get("status") or "")}
                          for s in map(_unjson, _unjson(inp["steps"])) if isinstance(s, dict)]
        elif name == "ExitPlanMode" and isinstance(inp.get("plan"), str):
            t["plan"] = inp["plan"]
    return t


_AGY_MESSAGE = re.compile(r"\[Message\] timestamp=\S+ sender=(\S+) priority=\S+ content=(.*?)\s*(?:</SYSTEM_MESSAGE>\s*)?\Z", re.S)


def _agy_note(typ, text, ts):
    """What agy put into the conversation itself, in the words that a Claude session has for it."""
    if typ == "CHECKPOINT":
        return _note("Summary of the earlier conversation", text, ts)
    m = _AGY_MESSAGE.search(text)
    if not m:
        return _note("System reminder", _tag("SYSTEM_MESSAGE", text) or text, ts)
    sender, body = m.groups()
    first = (body.strip().splitlines() or [""])[0]
    if "/task-" in sender:
        code = re.search(r"exited with code (-?\d+)", body[:600])
        what = (f"command exited with code {code.group(1)}" if code else
                "canceled" if "was canceled" in first else "finished" if "finished with result" in first else first)
        return _note("Background task: " + what, body, ts)
    return _note("System reminder" if sender == "system" else "Message from another agent: " + first, body, ts)


def parse_agy_line(d):
    """Parse one decoded Antigravity CLI (agy) transcript JSON object into a reader unit dict, or None."""
    if not isinstance(d, dict):
        return None
    src = d.get("source")
    typ = d.get("type")
    ts = d.get("created_at") or ""

    if src == "USER_EXPLICIT" and typ == "USER_INPUT":
        text = (d.get("content") or "").strip()
        m = _AGY_WRAP.match(text)              # agy adds the time and its settings below the request
        return _said(m.group(1) if m else text, ts, {})

    if src == "MODEL" and typ == "PLANNER_RESPONSE":
        text = (d.get("content") or "").strip()
        tools = []
        raw_tcs = d.get("tool_calls")
        if isinstance(raw_tcs, list):
            for tc in raw_tcs:
                if not isinstance(tc, dict):
                    continue
                args, step = _unjson(tc.get("args")), d.get("step_index")
                tools.append(_tool(tc.get("name") or "?", _agy_tool_detail(tc), args))
                if isinstance(args, dict) and isinstance(step, int):
                    more = _agy_files(tc.get("name"), args)         # its result is the step with this number
                    tools[-1].update(dict(more, step=step + 1 + raw_tcs.index(tc)) if more else {})
        status = d.get("status")
        if status == "CANCELED":              # Esc: the operator stopped it
            return _note("You interrupted the agent", text, ts)
        if status == "ERROR" and not text:
            err_msg = (d.get("error") or "").strip()
            text = f"[Planner error: {err_msg}]" if err_msg else "[Planner error]"
        if not text and not tools:
            return None
        out = {"role": "assistant", "ts": ts, "text": text, "tools": tools}
        if status == "ERROR":
            out["error"] = True
        return out

    if src == "MODEL" and typ == "GENERIC":
        body = _strip_agy_meta_headers(d.get("content") or "")
        if not body and d.get("error"):
            body = str(d.get("error")).strip()
        status = d.get("status")
        if status == "CANCELED":
            return _note("You interrupted the agent", "", ts)
        if d.get("media"):
            body = (body + "\n[image]").strip()
        exit_code = d.get("exit_code")
        is_err = (status in ("ERROR", "INVALID")) or (exit_code not in (None, 0))
        return {
            "role": "result",
            "ts": ts,
            "text": "",
            "errors": 1 if is_err else 0,
            "bodies": [{"ok": not is_err, **_clip(body, RESULT_TRUNC)}],
            "tools": [],
            **({"step": d["step_index"]} if isinstance(d.get("step_index"), int) else {}),
        }

    if src == "SYSTEM" and typ in ("SYSTEM_MESSAGE", "CHECKPOINT"):
        return _agy_note(typ, d.get("content") or "", ts)

    if src == "SYSTEM" and typ == "ERROR_MESSAGE":
        body = (d.get("content") or d.get("error") or "System error").strip()
        return {
            "role": "result",
            "ts": ts,
            "text": "",
            "errors": 1,
            "bodies": [{"ok": False, **_clip(body, RESULT_TRUNC)}],
            "tools": [],
        }

    return None


def _result_body_text(content):
    """One tool result as text; a block that is not text (an image) is a placeholder."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join((b.get("text") or "") if isinstance(b, dict) and b.get("type") == "text"
                         else "[non-text result]" for b in content)
    return "" if content is None else str(content)


def _change(path, hunks, room):
    """One changed file: {path, add, del, hunks: [{old, at, lines}]}, with `rows` (their full
    number) when only the first `room` are here. `old` and `at` are the first line numbers."""
    out, add, gone, rows = [], 0, 0, 0
    for h in hunks:
        lines = [x for x in h.get("lines") or [] if isinstance(x, str) and x[:1] in ("+", "-", " ")]
        add += sum(x[0] == "+" for x in lines)
        gone += sum(x[0] == "-" for x in lines)
        shown = [x[:DIFF_LINE] for x in lines[:max(0, room - rows)]]
        rows += len(lines)
        if shown:
            out.append({"old": h.get("oldStart") or 1, "at": h.get("newStart") or 1, "lines": shown})
    d = {"path": path, "add": add, "del": gone, "hunks": out}
    return dict(d, rows=rows) if rows > room else d


def _agy_files(name, a):
    """The same as _files() from the call of an agy tool; agy's result has only a sentence. `free`:
    the line numbers count from the place of the edit, which the result may name."""
    path = a.get("Path")
    if not isinstance(path, str):
        return {}
    if name == "read_file":
        return {"path": path}
    if name == "write_file":
        pairs = [("", a.get("Content"))]
    elif name == "edit_file":
        edits = _unjson(a.get("Edits"))
        pairs = [(e.get("Target"), e.get("Replacement") or "") for e in (edits if isinstance(edits, list) else [a])
                 if isinstance(e, dict)]
    else:
        return {}
    hunks = [h for old, new in pairs if isinstance(old, str) and isinstance(new, str)
             for h in _hunks(old.splitlines(), new.splitlines())]
    if not hunks:
        return {}
    free = name == "edit_file" or bool(a.get("Append"))
    return {"diffs": [dict(_change(path, hunks, DIFF_ROWS), **({"free": True} if free else {}))]}


def _hunks(old, new):
    """The changed lines with 3 lines around them, in the form of Claude's structuredPatch."""
    if not old or len(old) + len(new) > 4 * DIFF_ROWS:           # a long comparison costs seconds
        return [{"lines": ["-" + x for x in old] + ["+" + x for x in new]}] if old or new else []
    import difflib
    out = []
    for ops in difflib.SequenceMatcher(None, old, new, autojunk=False).get_grouped_opcodes(3):
        lines = []
        for op, a, b, c, d in ops:
            lines += [" " + x for x in old[a:b]] if op == "equal" else ["-" + x for x in old[a:b]] + ["+" + x for x in new[c:d]]
        out.append({"oldStart": ops[0][1] + 1, "newStart": ops[0][3] + 1, "lines": lines})
    return out


def _files(r):
    """What Claude keeps beside a tool's text (`toolUseResult`): {path} of a file that was read,
    {diffs} of the files that a Bash command changed; with `edit` for the file of an Edit or Write."""
    if not isinstance(r, dict):
        return {}
    if isinstance(r.get("file"), dict) and isinstance(r["file"].get("filePath"), str):
        return {"path": r["file"]["filePath"]}
    bash = r.get("bashEditDiff")
    if isinstance(bash, dict):
        found = [(f.get("filePath"), f.get("hunks")) for f in bash.get("files") or [] if isinstance(f, dict)]
    elif r.get("type") == "create" and isinstance(r.get("content"), str):
        found = [(r.get("filePath"), [{"lines": ["+" + x for x in r["content"].splitlines()]}])]
    else:
        found = [(r.get("filePath"), r.get("structuredPatch"))]
    diffs, room = [], DIFF_ROWS
    for path, hunks in found:
        if isinstance(path, str) and isinstance(hunks, list) and hunks:
            diffs.append(_change(path, [h for h in hunks if isinstance(h, dict)], room))
            room = max(0, room - sum(len(h["lines"]) for h in diffs[-1]["hunks"]))
    return {"diffs": diffs, **({} if isinstance(bash, dict) else {"edit": True})} if diffs else {}


def _words(content):
    """The text of a message: a string, or its text blocks; an image is a marker."""
    if isinstance(content, str):
        return content
    parts = []
    for b in content if isinstance(content, list) else []:
        if isinstance(b, dict) and b.get("type") == "text":
            parts.append(b.get("text") or "")
        elif isinstance(b, dict) and b.get("type") == "image":
            parts.append("[image]")
    return "\n".join(x for x in parts if x)


def _parse_line(raw):
    """One transcript line (Claude Code OR Antigravity CLI) -> unit dict or None."""
    try:
        d = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(d, dict):
        return None
    if "source" in d:
        u = parse_agy_line(d)
        if u is not None:
            return u
    t = d.get("type")
    msg = d.get("message") if isinstance(d.get("message"), dict) else {}
    ts = d.get("timestamp") or ""
    if t == "assistant":
        content = msg.get("content") or []
        texts, tools = [], []
        if isinstance(content, list):
            for b in content:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text" and (b.get("text") or "").strip():
                    texts.append(b["text"])
                elif b.get("type") == "tool_use":
                    tools.append(_tool(b.get("name", "?"), _tool_detail(b), b.get("input")))
        if not texts and not tools:
            return None
        out = {"role": "assistant", "ts": ts, "text": "\n\n".join(texts), "tools": tools}
        if d.get("isApiErrorMessage"):
            out["error"] = True
        return out
    if t == "user":
        content = msg.get("content")
        # A tool result comes in a `user` record. Each one is an expandable body: {ok, text}.
        results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"] \
            if isinstance(content, list) else []
        if results:
            files = _files(d.get("toolUseResult")) if len(results) == 1 else {}
            return {"role": "result", "ts": ts, "text": "", "tools": [],
                    "errors": sum(1 for b in results if b.get("is_error")),
                    "bodies": [{"ok": not b.get("is_error"), **files,
                                **_clip(_result_body_text(b.get("content")), RESULT_TRUNC)} for b in results]}
        return _said(_words(content), ts, d)
    if t == "attachment":
        # What was sent while the agent worked: Claude takes it into the turn as an attachment
        # and writes no `user` record for it.
        a = d.get("attachment") if isinstance(d.get("attachment"), dict) else {}
        return _said(_words(a.get("prompt")), ts, a) if a.get("type") == "queued_command" else None
    if t == "queue-operation" and d.get("operation") in ("enqueue", "popAll"):       # popAll: taken back to be changed
        u = _said(_words(d.get("content")), ts, d)
        return dict(u, role="queued" if d["operation"] == "enqueue" else "unqueued") if u and u["role"] == "user" else None
    return None


def _units(rows):
    out = []
    for at, raw in rows:
        u = _note("A very large item, not shown") if raw is None else _parse_line(raw)
        if u:
            u["at"] = at
            out.append(u)
    return out


# ─── Pages: the same three on a local file (`read` = the functions above) and over ssh ───

def _local(path):
    fns = {"back": read_back, "on": read_on, "scan": scan}
    return lambda fn, *a: fns[fn](path, *a)


def _tail(read, offset):
    if isinstance(offset, int) and offset >= 0:
        r = read("on", offset, _NEWS, TAIL_BYTES, LINE_MAX)
        if not r.get("reset"):
            return news(r)
    w = _window(read, None)
    return {"units": w["units"], "offset": w["end"], "start": w["start"], "size": w["size"], "reset": True}


def news(r):
    """The answer to read_on's result."""
    return {"units": _units(r["rows"]), "offset": r["offset"], "start": r["offset"], "size": r["size"],
            "reset": False, "more": r["more"]}


def _window(read, before, until=0):
    end = None
    while True:
        r = read("back", before, 20 * MAX_UNITS if until else MAX_UNITS, _SHOWN, TAIL_BYTES,
                 READ_BUDGET, LINE_MAX, until)
        end = r["end"] if end is None else end
        units = _units(r["rows"])
        if units or r["start"] <= 0:
            return {"units": units, "start": r["start"], "at_start": r["start"] <= 0,
                    "end": end, "size": r["size"]}
        before = r["start"]                        # only thinking and the like: go on back


def _rows_of(x):
    return (ln[1:] for d in x.get("diffs") or [] for h in d["hunks"] for ln in h["lines"])


def _shown_text(u):
    parts = [u.get("label") or "", u.get("text") or ""]
    for t in u.get("tools") or []:
        parts += [t["name"], t["detail"], t.get("plan") or "", *(s["text"] for s in t.get("steps") or []), *_rows_of(t)]
        for a in t.get("ask") or []:
            parts += [a["q"], *(o["label"] + "\n" + o["desc"] for o in a["options"])]
    for b in u.get("bodies") or []:
        parts += [b["text"], *_rows_of(b)]
    return "\n".join(p for p in parts if p)


def _find(read, term):
    """Where the conversation says `term`: {hits: [{at, role, ts, text}], more}, oldest first."""
    term = (term or "").strip().lower()
    if not term:
        return {"hits": [], "more": False}
    needles = sorted({json.dumps(term, ensure_ascii=a)[1:-1] for a in (True, False)})
    r = read("scan", needles, _SHOWN, FIND_MAX, LINE_MAX)
    hits = []
    for u in _units(r["rows"]):
        text = _shown_text(u)
        i = text.lower().find(term)
        if i >= 0:
            hits.append({"at": u["at"], "role": u["role"], "ts": u["ts"],
                         "text": " ".join(text[max(0, i - 40):i + len(term) + 60].split())})
    return {"hits": hits, "more": len(r["rows"]) >= FIND_MAX}


SAID_MAX = 40                    # messages in one page of "what the person wrote"
SAID_BUDGET = 48 * 1024 * 1024   # one page reads at most this much of the file
_SAID = (r'"role":\s*"user",\s*"content":\s*(?:"|\[\{"type":\s*"(?:text|image)")|"queued_command"'
         r'|"source":\s*"USER_EXPLICIT"')


def _said_page(read, before):
    """What the person wrote, newest first: {said: [{at, ts, text}], start, at_start}."""
    out, start = [], before
    while len(out) < SAID_MAX:
        r = read("back", start, 3 * SAID_MAX, _SAID, TAIL_BYTES, SAID_BUDGET, LINE_MAX, 0)
        start = r["start"]
        for u in reversed(_units(r["rows"])):
            if u["role"] == "user" and not u.get("cut"):
                out.append({"at": u["at"], "ts": u["ts"], "text": u["text"]})
        if start <= 0:
            break
    if len(out) > SAID_MAX:
        out = out[:SAID_MAX]
        start = out[-1]["at"]
    return {"said": out, "start": start, "at_start": start <= 0}


_NO_SAID = {"said": [], "start": 0, "at_start": True}
_NO_TAIL = {"units": [], "offset": 0, "start": 0, "size": 0, "reset": True}
_NO_WINDOW = {"units": [], "start": 0, "at_start": True}


def parse_tail(path, offset=None):
    """What `path` got since byte `offset`: {units, offset, start, size, reset, more}. Without
    a usable offset (the first call, a rewritten file): the newest page, reset True, and
    `start`, the cursor for parse_window."""
    try:
        return _tail(_local(path), offset)
    except OSError:
        return dict(_NO_TAIL)


def parse_window(path, before, until=0):
    """The page of older units that ends at byte `before` (the `start` of the page after it):
    {units, start, at_start}. With `until`: all back to that byte, within 20 pages."""
    try:
        w = _window(_local(path), max(0, before), until)
        return {k: w[k] for k in ("units", "start", "at_start")}
    except OSError:
        return dict(_NO_WINDOW)


def find(path, term):
    try:
        return _find(_local(path), term)
    except OSError:
        return {"hits": [], "more": False}


def said(path, before=None):
    """The messages of the person in transcript `path`, newest first; `before`: older ones."""
    try:
        return _said_page(_local(path), before)
    except OSError:
        return dict(_NO_SAID)


def status_rows(frame, most=3):
    """The rows of a screen that Chat's closed live panel shows: the first ones under the
    last ruled line (the agent's own status lines), or else the last ones."""
    rows = [r for r in _LINK.sub("", frame).split("\n") if _SGR.sub("", r).strip()]
    for i in range(len(rows) - 1, -1, -1):
        if _RULE.match(_SGR.sub("", rows[i])):
            if i + 1 < len(rows):
                return "\n".join(rows[i + 1:i + 1 + most])
            break
    return "\n".join(rows[-most:])


_SGR = re.compile(r"\x1b\[[0-9;:]*m")
_LINK = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")     # a terminal link: its text stays
_RULE = re.compile(r"\s*[─━═]{10}")


# ─── The same on an agy host, over ssh (remote.run, one ControlMaster) ───

_REMOTE_RESOLVE_PY = """
import json, os, sys
args = json.loads(sys.argv[1])
home = os.path.expanduser("~")
cid = args.get("cid") or ""
fb = args.get("fb") or ""
if cid and "/" not in cid and ".." not in cid:
    root = os.path.realpath(os.path.join(home, ".gemini", "antigravity-cli", "brain"))
    p = os.path.realpath(os.path.join(root, cid, ".system_generated", "logs", "transcript.jsonl"))
    if p.startswith(root + os.sep) and os.path.isfile(p):
        print(p)
        sys.exit(0)
if fb:
    p = os.path.realpath(os.path.expanduser(fb))
    if p.endswith(".jsonl") and os.path.isfile(p):
        print(p)
""".strip()

_REMOTE_READ_PY = "\n\n".join(map(inspect.getsource, (read_back, read_on, read_wait, scan))) + """

import json, os, sys
req = json.loads(sys.argv[1])
path = os.path.realpath(os.path.expanduser(req["path"]))
full = path[:-len(".jsonl")] + "_full.jsonl"        # transcript.jsonl has its long texts cut
if path.endswith("/transcript.jsonl") and os.path.isfile(full):
    path = full
if path.endswith(".jsonl") and os.path.isfile(path):
    fn = {"back": read_back, "on": read_on, "wait": read_wait, "scan": scan}[req["fn"]]
    print(json.dumps(fn(path, *req["args"])))
else:
    print(json.dumps({"missing": True}))
"""


def _is_safe_cid(cid):
    return bool(
        isinstance(cid, str)
        and _SAFE_CID_RE.match(cid)
        and ".." not in cid
        and "/" not in cid
        and "\\" not in cid
    )


def _is_safe_remote_path(path):
    if not isinstance(path, str) or not path or len(path) > 1024:
        return False
    if "\\" in path or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in path):
        return False
    if not (path.startswith("/") or path.startswith("~/")):
        return False
    if ".." in path.split("/"):
        return False
    return path.endswith(".jsonl")


def _resolve_host(host):
    if isinstance(host, dict):
        return host
    if isinstance(host, str) and host:
        import remote
        return remote.hosts().get(host)
    return None


def resolve_remote_agy_transcript(host, user, cid=None, fallback_path=None):
    """Resolve and verify an agy transcript path on a remote host via SSH.

    Prefers $HOME/.gemini/antigravity-cli/brain/<cid>/.system_generated/logs/transcript.jsonl
    when `cid` is valid (no `/` or `..`), else `fallback_path`. Returns the
    verified remote path string, or None."""
    safe_cid = cid if _is_safe_cid(cid) else None
    safe_fb = fallback_path if _is_safe_remote_path(fallback_path) else None
    if not safe_cid and not safe_fb:
        return None
    host_obj = _resolve_host(host)
    if not host_obj:
        return None
    import remote
    payload = json.dumps({"cid": safe_cid or "", "fb": safe_fb or ""})
    cmd = f"python3 -c {remote.q(_REMOTE_RESOLVE_PY)} {remote.q(payload)}"
    try:
        p = remote.run(host_obj, cmd, user=user, timeout=8)
    except Exception:
        return None
    if p.returncode != 0:
        return None
    lines = [ln.strip() for ln in (p.stdout or "").splitlines() if ln.strip()]
    if not lines:
        return None
    resolved = lines[-1]
    return resolved if _is_safe_remote_path(resolved) else None


def _remote_cmd(path, fn, args):
    import remote
    req = json.dumps({"path": path, "fn": fn, "args": args})
    return f"python3 -c {remote.q(_REMOTE_READ_PY)} {remote.q(req)}"


def remote_wait_cmd(path, offset, pane, was, wait):
    """The command that answers when the file grows past `offset`, when the agy in tmux pane
    `pane` starts or stops asking (`was`: what it did before), or after `wait` s. `news(json
    of its output)` is the answer, unless that says `reset` or `missing`."""
    m = re.fullmatch(r"(?:%|(pid-))(\d+)", str(pane or ""))
    state = f"~/.cache/agy-state/{(m.group(1) or '') + m.group(2) if m else 'none'}.json"
    return _remote_cmd(path, "wait", [offset, _NEWS, TAIL_BYTES, LINE_MAX, state, was, wait])


def _over_ssh(host, user, path):
    import remote

    def read(fn, *args):
        p = remote.run(host, _remote_cmd(path, fn, args), user=user, timeout=15)
        r = json.loads(p.stdout) if p.returncode == 0 else None
        if not isinstance(r, dict) or r.get("missing"):
            raise OSError("no transcript")
        return r
    return read


def _remotely(host, user, path, fn, none):
    host = _resolve_host(host)
    if not host or not _is_safe_remote_path(path):
        return dict(none)
    try:
        return fn(_over_ssh(host, user, path))
    except Exception:                              # unreachable, gone, not JSON
        return dict(none)


def parse_remote_tail(host, user, remote_path, offset=None):
    """parse_tail for a transcript on `host`."""
    return _remotely(host, user, remote_path, lambda read: _tail(read, offset), _NO_TAIL)


def parse_remote_window(host, user, remote_path, before, until=0):
    """parse_window for a transcript on `host`."""
    if before is None or before <= 0:
        return dict(_NO_WINDOW)
    w = _remotely(host, user, remote_path, lambda read: _window(read, int(before), until), _NO_WINDOW)
    return {k: w[k] for k in ("units", "start", "at_start")}


def find_remote(host, user, remote_path, term):
    """find for a transcript on `host`."""
    return _remotely(host, user, remote_path, lambda read: _find(read, term), {"hits": [], "more": False})


def said_remote(host, user, remote_path, before=None):
    """said for a transcript on `host`."""
    return _remotely(host, user, remote_path, lambda read: _said_page(read, before), _NO_SAID)
