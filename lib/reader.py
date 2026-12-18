"""Reader mode data source — parse a session transcript's tail into message units.

The mobile flagship (2026-07-19): reading a Claude session on a phone via
terminal frames is physics-limited (an app lays out its own UI at the width it
was told; a 107-col table cannot reflow to 45 cols). The transcript JSONL is
the ground truth, so the reader renders THAT as real HTML. This module is the
server side: tmux session -> transcript path -> incremental tail parse.

Design constraints (bulletproof/future-proof):
- No wyc dependency: resolution walks tmux pane cwd -> Claude Code's namespace
  slug dir -> newest *.jsonl. watchyourclankers enriches, never gates.
- Incremental: callers pass (path, offset); we read only appended bytes.
  Rotation/rewrite safety: if the file shrank or changed identity, restart
  from the tail window.
- Fail-open parsing: unknown/malformed lines are skipped, never fatal.
- Bounded: at most TAIL_BYTES are ever read in one call.
"""

import base64
import json
import os
import re
import shutil
import subprocess

TAIL_BYTES = 512 * 1024
MAX_UNITS = 60

# Resolve git once at import so each subprocess call skips a PATH lookup (S8).
GIT = shutil.which("git") or "/usr/bin/git"


def _slug(path):
    return re.sub(r"[/.]", "-", path)


def pane_cwd(tmux_session):
    try:
        out = subprocess.check_output(
            ["tmux", "display-message", "-p", "-t", tmux_session,
             "#{pane_current_path}"],
            stderr=subprocess.DEVNULL, text=True, timeout=3).strip()
        return out or None
    except Exception:
        return None


WYC_SNAPSHOT = "/data/clanker/watchyourclankers/last_snapshot.json"


def _wyc_transcript(tmux_session):
    """Exact mapping via the wyc watcher snapshot (tmux_session -> session id).

    Multiple sessions can share one repo namespace, so newest-mtime alone can
    pick a SIBLING session's transcript — wyc knows precisely which session
    lives in which tmux session. Enrichment only: any failure returns None."""
    try:
        with open(WYC_SNAPSHOT) as f:
            snap = json.load(f)
        best = None
        for s in snap.get("sessions", []):
            if s.get("tmux_session") != tmux_session:
                continue
            if best is None or (s.get("updated_at") or 0) > (best.get("updated_at") or 0):
                best = s
        if not best:
            return None
        sid, cwd = best.get("id"), best.get("cwd")
        if not sid or not cwd:
            return None
        for pdir in _projects_dirs():
            p = os.path.join(pdir, _slug(cwd), f"{sid}.jsonl")
            if os.path.exists(p):
                return p
    except Exception:
        pass
    return None


def _projects_dirs():
    """Every account slot's transcript dir (lib/accounts.py): a session on a
    slot other than ~/.claude writes its transcript under that slot."""
    try:
        import accounts
        sl, _err = accounts.slots_or_home()
        return [d for _slot, d in accounts.projects_dirs(sl)]
    except Exception:
        return [os.path.expanduser("~/.claude/projects")]


def resolve_transcript(tmux_session):
    """tmux session -> transcript jsonl. wyc-exact first, mtime-heuristic fallback."""
    p = _wyc_transcript(tmux_session)
    if p:
        return p
    cwd = pane_cwd(tmux_session)
    if not cwd:
        return None
    # Sessions launch at the git root (cd-prefix law) but a cd during work
    # moves pane_current_path — prefer the git root's namespace when inside a repo.
    try:
        root = subprocess.check_output(
            [GIT, "-C", cwd, "rev-parse", "--show-toplevel"],
            stderr=subprocess.DEVNULL, text=True, timeout=3).strip() or cwd
    except Exception:
        root = cwd
    for base in (root, cwd):
        best, best_m = None, 0
        for ns in (os.path.join(pdir, _slug(base)) for pdir in _projects_dirs()):
            if not os.path.isdir(ns):
                continue
            try:
                for fn in os.listdir(ns):
                    # agent-*.jsonl are SUBAGENT transcripts — never the session's own
                    if not fn.endswith(".jsonl") or fn.startswith("agent-"):
                        continue
                    p = os.path.join(ns, fn)
                    m = os.path.getmtime(p)
                    if m > best_m:
                        best, best_m = p, m
            except OSError:
                continue
        if best:
            return best
    return None


def _tool_detail(block):
    inp = block.get("input") or {}
    for key in ("command", "file_path", "description", "prompt", "pattern",
                "query", "url", "skill"):
        v = inp.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip().splitlines()[0][:100]
    return ""


RESULT_TRUNC = 1500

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


def parse_agy_line(d):
    """Parse one decoded Antigravity CLI (agy) transcript JSON object into a reader unit dict, or None."""
    if not isinstance(d, dict):
        return None
    src = d.get("source")
    typ = d.get("type")
    ts = d.get("created_at") or ""

    if src == "USER_EXPLICIT" and typ == "USER_INPUT":
        text = (d.get("content") or "").strip()
        if not text:
            return None
        return {"role": "user", "ts": ts, "text": text[:4000], "tools": []}

    if src == "MODEL" and typ == "PLANNER_RESPONSE":
        text = (d.get("content") or "").strip()
        tools = []
        raw_tcs = d.get("tool_calls")
        if isinstance(raw_tcs, list):
            for tc in raw_tcs:
                if not isinstance(tc, dict):
                    continue
                tools.append({
                    "name": tc.get("name") or "?",
                    "detail": _agy_tool_detail(tc),
                })
        status = d.get("status")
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
        exit_code = d.get("exit_code")
        is_err = (status in ("ERROR", "INVALID")) or (exit_code not in (None, 0))
        return {
            "role": "result",
            "ts": ts,
            "text": "",
            "errors": 1 if is_err else 0,
            "bodies": [{"ok": not is_err, "text": body[:RESULT_TRUNC]}],
            "tools": [],
        }

    if src == "SYSTEM" and typ == "ERROR_MESSAGE":
        body = (d.get("content") or d.get("error") or "System error").strip()
        return {
            "role": "result",
            "ts": ts,
            "text": "",
            "errors": 1,
            "bodies": [{"ok": False, "text": body[:RESULT_TRUNC]}],
            "tools": [],
        }

    return None


def _result_body_text(content):
    """Stringify one tool_result's content, bounded to RESULT_TRUNC chars.

    content is a plain string or a list of blocks; text blocks contribute their
    text, anything else (images, etc.) renders as a '[non-text result]' marker so
    the reader still shows one line per result."""
    if isinstance(content, str):
        s = content
    elif isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text":
                parts.append(b.get("text") or "")
            else:
                parts.append("[non-text result]")
        s = "\n".join(parts)
    elif content is None:
        s = ""
    else:
        s = str(content)
    return s[:RESULT_TRUNC]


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
    msg = d.get("message") or {}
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
                    tools.append({"name": b.get("name", "?"),
                                  "detail": _tool_detail(b)})
        if not texts and not tools:
            return None
        return {"role": "assistant", "ts": ts,
                "text": "\n\n".join(texts), "tools": tools}
    if t == "user":
        content = msg.get("content")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            # tool_result carriers are not operator prompts. Surface EVERY result
            # (not just errors) as an expandable body: {ok, text}. The reader
            # collapses each to one ⎿ line and expands the full text on tap.
            results = [b for b in content if isinstance(b, dict)
                       and b.get("type") == "tool_result"]
            if results:
                bodies = [{"ok": not b.get("is_error"),
                           "text": _result_body_text(b.get("content"))}
                          for b in results]
                errors = sum(1 for b in results if b.get("is_error"))
                return {"role": "result", "ts": ts, "text": "",
                        "errors": errors, "bodies": bodies, "tools": []}
            texts = [b.get("text", "") for b in content
                     if isinstance(b, dict) and b.get("type") == "text"]
            text = "\n".join(x for x in texts if x)
        else:
            text = ""
        text = (text or "").strip()
        if not text or text.startswith("<") and "system-reminder" in text[:60]:
            return None
        # command invocations render as XML-ish wrappers — show the command line
        m = re.search(r"<command-name>([^<]+)</command-name>", text)
        if m:
            text = m.group(1)
        return {"role": "user", "ts": ts, "text": text[:4000], "tools": []}
    return None


def _parse_blob_tail(blob, size, offset, reset):
    """Parse a raw byte chunk starting at `offset` of a `size`-byte transcript.

    Shared by local `parse_tail` and remote `parse_remote_tail` so byte-offset
    alignment, partial-line preservation, and MAX_UNITS capping are identical."""
    if not blob:
        return {"units": [], "offset": offset, "start": offset,
                "size": size, "reset": reset}
    new_offset = offset + len(blob)
    raw_lines = blob.split(b"\n")
    start = offset
    if reset and offset > 0 and raw_lines:
        # first line is a partial record; the real window starts after it
        start = offset + len(raw_lines[0]) + 1
        raw_lines = raw_lines[1:]
    if raw_lines and not blob.endswith(b"\n"):
        # last record still being written — don't consume it
        new_offset -= len(raw_lines[-1])
        raw_lines = raw_lines[:-1]
    units = []
    for raw_line in raw_lines:
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        u = _parse_line(line)
        if u:
            units.append(u)
    if len(units) > MAX_UNITS:
        units = units[-MAX_UNITS:]
    return {"units": units, "offset": new_offset, "start": start,
            "size": size, "reset": reset}


def _parse_blob_window(blob, chunk_start):
    """Parse a raw byte chunk ending at `before` starting at `chunk_start`.

    Shared by local `parse_window` and remote `parse_remote_window`."""
    if not blob:
        return {"units": [], "start": chunk_start, "at_start": chunk_start == 0}
    raw_lines = blob.split(b"\n")
    start = chunk_start
    if chunk_start > 0 and raw_lines:
        start = chunk_start + len(raw_lines[0]) + 1
        raw_lines = raw_lines[1:]
    units = []
    for raw_line in raw_lines:
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        u = _parse_line(line)
        if u:
            units.append(u)
    return {"units": units, "start": start, "at_start": chunk_start == 0}


def parse_tail(path, offset=None):
    """Read appended content from `path` starting at byte `offset`.

    Returns {units, offset, start, size, reset} — reset=True when the caller's
    offset was unusable (rotation/rewrite/first call) and the tail window was
    used. `start` = byte offset of the first COMPLETE line in the window (the
    cursor for backward pagination via parse_window)."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return {"units": [], "offset": 0, "start": 0, "size": 0, "reset": True}
    reset = False
    if offset is None or offset < 0 or offset > size:
        reset = True
        offset = max(0, size - TAIL_BYTES)
    with open(path, "rb") as f:
        f.seek(offset)
        blob = f.read(TAIL_BYTES if reset else min(size - offset, TAIL_BYTES))
    return _parse_blob_tail(blob, size, offset, reset)


def parse_window(path, before):
    """Backward pagination: parse the window of complete records ENDING at
    byte `before` (which must be a line start — the `start` of a previously
    returned window). Returns {units, start, at_start} where `start` is this
    window's first-complete-line offset and at_start=True at byte 0.

    Full-session scrollback (operator, 2026-07-19): the tail window shows the
    recent conversation; scrolling to the top pages back window by window to
    the session's very first message."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return {"units": [], "start": 0, "at_start": True}
    before = max(0, min(before, size))
    if before == 0:
        return {"units": [], "start": 0, "at_start": True}
    chunk_start = max(0, before - TAIL_BYTES)
    with open(path, "rb") as f:
        f.seek(chunk_start)
        blob = f.read(before - chunk_start)
    return _parse_blob_window(blob, chunk_start)


# ─── Remote bounded agy transcript reader (over remote.run ControlMaster) ───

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

_REMOTE_READ_PY = """
import base64, json, os, sys
req = json.loads(sys.argv[1])
path = os.path.realpath(os.path.expanduser(req["path"]))
if not path.endswith(".jsonl") or not os.path.isfile(path):
    print(json.dumps({"missing": True}))
    sys.exit(0)
size = os.path.getsize(path)
tail_bytes = int(req["tail_bytes"])
mode = req["mode"]
if mode == "tail":
    off = req.get("offset")
    reset = off is None or off < 0 or off > size
    if reset:
        off = max(0, size - tail_bytes)
    n = tail_bytes if reset else min(size - off, tail_bytes)
    with open(path, "rb") as fh:
        fh.seek(off)
        blob = fh.read(n)
    print(json.dumps({
        "size": size,
        "offset": off,
        "start": off,
        "reset": reset,
        "blob_b64": base64.b64encode(blob).decode("ascii"),
    }))
else:
    before = max(0, min(int(req["before"]), size))
    if before == 0:
        print(json.dumps({"size": size, "start": 0, "at_start": True, "blob_b64": ""}))
        sys.exit(0)
    chunk_start = max(0, before - tail_bytes)
    with open(path, "rb") as fh:
        fh.seek(chunk_start)
        blob = fh.read(before - chunk_start)
    print(json.dumps({
        "size": size,
        "start": chunk_start,
        "at_start": chunk_start == 0,
        "blob_b64": base64.b64encode(blob).decode("ascii"),
    }))
""".strip()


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


def parse_remote_tail(host, user, remote_path, offset=None):
    """Bounded incremental tail read of a remote transcript via SSH ControlMaster.

    Returns the exact same dict shape as `parse_tail`: {units, offset, start, size, reset}."""
    empty = {"units": [], "offset": 0, "start": 0, "size": 0, "reset": True}
    if not _is_safe_remote_path(remote_path):
        return empty
    host_obj = _resolve_host(host)
    if not host_obj:
        return empty
    import remote
    payload = json.dumps({
        "mode": "tail",
        "path": remote_path,
        "offset": offset,
        "tail_bytes": TAIL_BYTES,
    })
    cmd = f"python3 -c {remote.q(_REMOTE_READ_PY)} {remote.q(payload)}"
    try:
        p = remote.run(host_obj, cmd, user=user, timeout=8)
    except Exception:
        return empty
    if p.returncode != 0:
        return empty
    try:
        resp = json.loads((p.stdout or "").strip())
    except (json.JSONDecodeError, ValueError):
        return empty
    if not isinstance(resp, dict) or resp.get("missing"):
        return empty
    try:
        blob = base64.b64decode(resp.get("blob_b64") or "")
        size = int(resp.get("size") or 0)
        off = int(resp.get("offset") or 0)
        reset = bool(resp.get("reset", True))
    except (ValueError, TypeError):
        return empty
    return _parse_blob_tail(blob, size, off, reset)


def parse_remote_window(host, user, remote_path, before):
    """Bounded backward pagination of a remote transcript via SSH ControlMaster.

    Returns the exact same dict shape as `parse_window`: {units, start, at_start}."""
    empty = {"units": [], "start": 0, "at_start": True}
    if before is None or before <= 0 or not _is_safe_remote_path(remote_path):
        return empty
    host_obj = _resolve_host(host)
    if not host_obj:
        return empty
    import remote
    payload = json.dumps({
        "mode": "window",
        "path": remote_path,
        "before": int(before),
        "tail_bytes": TAIL_BYTES,
    })
    cmd = f"python3 -c {remote.q(_REMOTE_READ_PY)} {remote.q(payload)}"
    try:
        p = remote.run(host_obj, cmd, user=user, timeout=8)
    except Exception:
        return empty
    if p.returncode != 0:
        return empty
    try:
        resp = json.loads((p.stdout or "").strip())
    except (json.JSONDecodeError, ValueError):
        return empty
    if not isinstance(resp, dict) or resp.get("missing"):
        return empty
    try:
        blob = base64.b64decode(resp.get("blob_b64") or "")
        chunk_start = int(resp.get("start", resp.get("chunk_start", 0)) or 0)
    except (ValueError, TypeError):
        return empty
    return _parse_blob_window(blob, chunk_start)
