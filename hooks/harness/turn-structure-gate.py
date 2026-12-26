#!/usr/bin/env python3
# distribution source: synced to ~/.claude/hooks by clanker sync (do not edit the installed copy)
"""turn-structure-gate: Stop-hook check for buried operator questions & ghost waits.

Catches two high-friction turn-ending defects across Claude Code and Antigravity:
1. Buried direct operator question: an earlier paragraph asks a direct operator
   decision/permission question while the closing 4 non-empty lines have neither
   `?` nor a `NEEDS-YOU:` line (so the notification classifier routes it as an
   ordinary finish instead of an urgent question).
2. Ghost wait: the closing 3 non-empty lines promise an autonomous callback
   ("I'll report back once/when/as soon as ..." or `^NEXT: ...`) while 0
   background jobs/subagents/timers were started in the turn tail.

Deduplicates by `(session_id, sha1(message[:200]))` so a turn is nudged at most
once (zero rewake-loop risk). Standard library only; fails open on errors.
"""
# ---- hook-error log: the same block in every clanker python hook ----------------
# A failure that the hook swallows (the hook stays fail-open for the session)
# appends one JSON line {ts, hook, session_id, cwd, rc, stderr_tail} to
# $CLANKER_DATA/raw/health/hook-errors-<UTC day>.jsonl (default /data/clanker),
# where `clanker doctor --harness` counts it. hook_err never raises, never
# blocks and never writes to stdout. Usage: hook_err(rc, step, error text or
# exception); stderr_tail is "<step>: " plus the end of the text (of the
# traceback, for an exception), 300 characters at most. Set
# HOOK_ERR["session_id"] and HOOK_ERR["cwd"] once the payload is parsed; a
# script read from stdin has no __file__ and sets HOOK_ERR["hook"] as well.
import os as _he_os
import sys as _he_sys

HOOK_ERR = {"hook": _he_os.path.basename(globals().get("__file__") or "") or "?",
            "session_id": "", "cwd": ""}


def hook_err(rc, step, err=""):
    try:
        import json
        import time
        import traceback
        if isinstance(err, BaseException):
            err = "".join(traceback.format_exception(type(err), err, err.__traceback__))
        step, err = str(step), str(err or "").strip()
        room = 298 - len(step)
        msg = (step + ": " + err[-room:]) if err and room > 0 else step
        try:
            cwd = HOOK_ERR.get("cwd") or _he_os.getcwd()
        except OSError:
            cwd = ""
        rc = int(rc) if str(rc).lstrip("-").isdigit() else 1
        now = time.gmtime()
        d = _he_os.path.join(_he_os.environ.get("CLANKER_DATA") or "/data/clanker",
                             "raw", "health")
        _he_os.makedirs(d, exist_ok=True)
        row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", now),
               "hook": str(HOOK_ERR.get("hook") or "?"),
               "session_id": str(HOOK_ERR.get("session_id") or ""), "cwd": str(cwd),
               "rc": rc, "stderr_tail": msg[:300]}
        path = _he_os.path.join(d, "hook-errors-" + time.strftime("%Y-%m-%d", now) + ".jsonl")
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except Exception:
        pass
# ---- end of hook-error log --------------------------------------------------------

import hashlib
import json
import os
import re
import sys

BURIED_Q_RE = re.compile(
    r"\b(?:should|shall|may|can)\s+(?:i|we)\s+"
    r"(?:deploy|delete|remove|push|merge|drop|archive|proceed|apply|restart)\b[^?\n]*\?"
    r"|\bdo\s+you\s+want\s+me\s+to\b[^?\n]*\?"
    r"|\bwhich\s+(?:option|approach|tier|design)\s+do\s+you\s+(?:want|prefer)\b[^?\n]*\?",
    re.I,
)

GHOST_CALLBACK_RE = re.compile(
    r"\bi(?:'ll| will)\s+report\s+back\s+(?:once|when|as\s+soon\s+as)\b",
    re.I,
)
GHOST_NEXT_RE = re.compile(r"^\s*NEXT:\s+\S")
NEEDS_YOU_RE = re.compile(r"^\s*(?:[-*]\s*)?NEEDS-YOU:\s*\S")
INLINE_QUOTED_RE = re.compile(r"`[^`\n]*`|\"[^\"\n]*\"|“[^”\n]*”")

BG_TOOL_NAMES = frozenset({
    "invoke_subagent", "Agent", "Task", "schedule", "Monitor", "run_workflow", "swarm",
})
ASK_TOOL_NAMES = frozenset({"AskUserQuestion", "ask_question"})


def _annotate_lines(text):
    """Return [(raw_line, in_fence, is_blockquote)] for all non-empty lines."""
    out = []
    in_fence = False
    for raw in (text or "").splitlines():
        s = raw.strip()
        if s.startswith("```") or s.startswith("~~~"):
            in_fence = not in_fence
            if s:
                out.append((raw, True, False))
            continue
        if not s:
            continue
        is_quote = s.startswith(">")
        out.append((raw, in_fence, is_quote))
    return out


def _clean_prose_line(line):
    return INLINE_QUOTED_RE.sub(" ", line)


def check_buried_question(text, asked_tool=False):
    """Return violation message if an earlier direct operator question is buried, else None."""
    if asked_tool or not text:
        return None
    lines = _annotate_lines(text)
    if len(lines) <= 4:
        return None
    earlier, tail = lines[:-4], lines[-4:]

    for raw, in_fence, _is_quote in tail:
        if in_fence:
            continue
        if "?" in raw or NEEDS_YOU_RE.search(raw):
            return None

    for raw, in_fence, is_quote in earlier:
        if in_fence or is_quote:
            continue
        cleaned = _clean_prose_line(raw)
        m = BURIED_Q_RE.search(cleaned)
        if m:
            q = " ".join(m.group(0).split())[:140]
            return (
                f"TURN-STRUCTURE (buried operator question): you asked `{q}` earlier in the "
                "reply, but the closing 4 lines contain neither `?` nor `NEEDS-YOU:`. "
                "Move the question to the final lines or add `NEEDS-YOU: <question>` at the "
                "end so the operator receives an urgent question alert."
            )
    return None


def _is_human_turn_record(rec):
    rtype = rec.get("type")
    if rtype == "USER_INPUT":
        return True
    if rtype != "user":
        return False
    msg = rec.get("message")
    if not isinstance(msg, dict):
        return False
    content = msg.get("content")
    if isinstance(content, str):
        s = content.lstrip()
        return bool(s) and not s.startswith("<task-notification>")
    if isinstance(content, list):
        has_text = False
        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "tool_result":
                return False
            if item.get("type") == "text" and str(item.get("text") or "").strip():
                if not str(item.get("text")).lstrip().startswith("<task-notification>"):
                    has_text = True
        return has_text
    return False


def _record_has_bg_or_ask(rec):
    """Return (has_bg_launch, has_ask_tool) for one parsed transcript JSONL record."""
    has_bg = False
    has_ask = False
    rtype = rec.get("type")

    # Antigravity transcript records
    if rtype in ("TOOL_CALL", "SUBAGENT", "RUN_COMMAND", "COMMAND_STATUS", "TOOL_RESPONSE", "GENERIC"):
        tname = str(rec.get("tool_name") or rec.get("name") or "")
        if tname in BG_TOOL_NAMES or rtype == "SUBAGENT":
            has_bg = True
        if tname in ASK_TOOL_NAMES:
            has_ask = True
        call = rec.get("tool_call") or rec.get("toolCall")
        if isinstance(call, dict):
            cname = str(call.get("name") or "")
            if cname in BG_TOOL_NAMES:
                has_bg = True
            if cname in ASK_TOOL_NAMES:
                has_ask = True
            cargs = call.get("args") if isinstance(call.get("args"), dict) else {}
            if cargs.get("IsDaemon") is True or cargs.get("run_in_background") is True:
                has_bg = True
        args = rec.get("args") if isinstance(rec.get("args"), dict) else {}
        if args.get("IsDaemon") is True or args.get("run_in_background") is True:
            has_bg = True
        out = str(rec.get("output") or rec.get("content") or "")
        if "Tool is running as a background task" in out:
            has_bg = True

    # Claude Code assistant tool_use blocks
    msg = rec.get("message")
    if isinstance(msg, dict):
        content = msg.get("content")
        if isinstance(content, list):
            for blk in content:
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if btype == "tool_use":
                    bname = str(blk.get("name") or "")
                    if bname in BG_TOOL_NAMES:
                        has_bg = True
                    if bname in ASK_TOOL_NAMES:
                        has_ask = True
                    inp = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                    if inp.get("run_in_background") is True or inp.get("IsDaemon") is True:
                        has_bg = True
                elif btype == "tool_result":
                    rc = str(blk.get("content") or "")
                    if (
                        "Command running in background" in rc
                        or "Tool is running as a background task" in rc
                        or "async_launched" in rc
                        or "backgroundTaskId" in rc
                    ):
                        has_bg = True

    t_res = rec.get("toolUseResult") or rec.get("tool_result")
    if isinstance(t_res, dict):
        if t_res.get("backgroundTaskId") or t_res.get("isAsync") is True or t_res.get("status") == "async_launched":
            has_bg = True
    elif isinstance(t_res, str):
        if "Command running in background" in t_res or "Tool is running as a background task" in t_res:
            has_bg = True

    return has_bg, has_ask


def inspect_turn_tail(transcript_path):
    """Return (has_bg_launch, has_ask_tool) in the current turn tail of `transcript_path`."""
    if not transcript_path or not os.path.isfile(transcript_path):
        return False, False
    try:
        with open(transcript_path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            offset = max(0, size - 262144)
            f.seek(offset)
            raw = f.read().decode("utf-8", "replace")
    except OSError:
        return False, False

    lines = raw.splitlines()
    if offset > 0 and lines:
        lines = lines[1:]

    records = []
    for ln in lines:
        if not ln.strip():
            continue
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        if isinstance(rec, dict):
            records.append(rec)

    last_human_idx = -1
    for idx, rec in enumerate(records):
        if _is_human_turn_record(rec):
            last_human_idx = idx
    turn_records = records[last_human_idx + 1:] if last_human_idx >= 0 else records

    has_bg = False
    has_ask = False
    for rec in turn_records:
        bg, ask = _record_has_bg_or_ask(rec)
        has_bg = has_bg or bg
        has_ask = has_ask or ask
    return has_bg, has_ask


def check_ghost_wait(text, has_bg_launch=False):
    """Return violation message if closing 3 lines promise a callback with 0 bg launches."""
    if has_bg_launch or not text:
        return None
    lines = _annotate_lines(text)
    if not lines:
        return None
    closing = lines[-3:]
    for raw, in_fence, is_quote in closing:
        if in_fence or is_quote:
            continue
        cleaned = _clean_prose_line(raw)
        m = GHOST_CALLBACK_RE.search(cleaned) or GHOST_NEXT_RE.search(cleaned)
        if m:
            hit = " ".join(raw.strip().split())[:140]
            return (
                f"TURN-STRUCTURE (ghost wait): closing lines promise autonomous follow-up "
                f"(`{hit}`), but 0 background jobs, subagents, or timers were started in "
                "this turn. Either launch the background task/subagent before stopping, "
                "finish the work synchronously now, or remove the callback/`NEXT:` promise."
            )
    return None


def _seen_file():
    explicit = os.environ.get("CLANKER_TURN_GATE_SEEN")
    if explicit:
        return explicit
    data = os.environ.get("CLANKER_DATA") or "/data/clanker"
    health_dir = os.path.join(data, "raw", "health")
    try:
        os.makedirs(health_dir, exist_ok=True)
        probe = os.path.join(health_dir, ".turn-gate-seen")
        with open(probe, "a", encoding="utf-8"):
            pass
        return probe
    except OSError:
        tmp = os.environ.get("TMPDIR") or "/tmp"
        return os.path.join(tmp, f"clanker-turn-gate-{os.getuid()}")


def _already_seen_or_record(session_id, msg):
    digest = hashlib.sha1((msg or "")[:200].encode("utf-8", "replace")).hexdigest()[:16]
    key = f"{session_id or 'unknown'}:{digest}"
    path = _seen_file()
    try:
        existing = []
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                existing = [ln.strip() for ln in f if ln.strip()]
        if key in existing:
            return True
        kept = existing[-499:] + [key]
        tmp = f"{path}.tmp-{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(kept) + "\n")
        os.replace(tmp, path)
    except OSError:
        return False
    return False


def _extract_last_msg_from_transcript(path):
    if not path or not os.path.isfile(path):
        return ""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            offset = max(0, f.tell() - 400_000)
            f.seek(offset)
            lines = f.read().decode("utf-8", "replace").splitlines()
        if offset > 0 and lines:
            lines = lines[1:]
    except OSError:
        return ""
    for ln in reversed(lines):
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        if rec.get("source") == "MODEL" and rec.get("type") == "PLANNER_RESPONSE" and rec.get("content"):
            return str(rec["content"])
        if rec.get("type") == "assistant" and isinstance(rec.get("message"), dict):
            parts = [
                str(b.get("text") or "")
                for b in (rec["message"].get("content") or ())
                if isinstance(b, dict) and b.get("type") == "text" and b.get("text")
            ]
            if parts:
                return "\n".join(parts)
    return ""


def evaluate_stop(data, override_msg=None):
    """Evaluate a Stop payload dict. Returns violation string or None."""
    if not isinstance(data, dict):
        return None
    is_agy = data.get("hookEventName") == "Stop" or "conversationId" in data
    if is_agy:
        if data.get("continuationActive"):
            return None
        if data.get("terminationReason") not in (None, "NO_TOOL_CALL"):
            return None
        root_cid = data.get("rootConversationId")
        cid = data.get("conversationId")
        if root_cid and cid and root_cid != cid:
            return None

    sid = str(data.get("session_id") or data.get("conversationId") or "unknown")
    tpath = str(data.get("transcript_path") or data.get("transcriptPath") or "")
    msg = override_msg if override_msg is not None else str(data.get("last_assistant_message") or "")
    if not msg and tpath:
        msg = _extract_last_msg_from_transcript(tpath)
    if not msg or not msg.strip():
        return None

    env_jobs = (os.environ.get("CLANKER_ACTIVE_JOBS") or "").strip()
    active_env = bool(env_jobs and env_jobs != "0")
    active_payload = bool(
        data.get("active_jobs")
        or data.get("background_jobs")
        or (isinstance(data.get("task_count"), int) and data.get("task_count", 0) > 0)
    )
    tail_bg, tail_ask = inspect_turn_tail(tpath)
    has_bg = active_env or active_payload or tail_bg

    violation = check_buried_question(msg, asked_tool=tail_ask) or check_ghost_wait(msg, has_bg_launch=has_bg)
    if not violation:
        return None
    if _already_seen_or_record(sid, msg):
        return None
    return violation


def _selftest():
    import shutil
    import tempfile
    d = tempfile.mkdtemp(prefix="tsg-selftest-")
    old_data = os.environ.get("CLANKER_DATA")
    old_jobs = os.environ.pop("CLANKER_ACTIVE_JOBS", None)
    try:
        os.environ["CLANKER_DATA"] = os.path.join(d, "data")
        # 1. Buried direct operator question -> RED, then dedup -> GREEN
        buried = (
            "Should I deploy this migration to prod right now?\n\n"
            "Summary of changes:\n"
            "- Added index on sessions\n"
            "- Updated schema version\n"
            "- Verified local tests\n"
            "- Ready for rollout."
        )
        v1 = evaluate_stop({"session_id": "st-1", "last_assistant_message": buried})
        if not v1 or "buried operator question" not in v1:
            sys.stderr.write(f"selftest FAIL: buried question missed: {v1}\n")
            return 1
        if evaluate_stop({"session_id": "st-1", "last_assistant_message": buried}) is not None:
            sys.stderr.write("selftest FAIL: dedup did not silence 2nd check\n")
            return 1

        # 2. Same question with NEEDS-YOU: at end -> GREEN
        with_tag = buried + "\nNEEDS-YOU: Should I deploy this migration to prod right now?"
        if evaluate_stop({"session_id": "st-2", "last_assistant_message": with_tag}) is not None:
            sys.stderr.write("selftest FAIL: NEEDS-YOU at end should pass\n")
            return 1

        # 3. Quoted question in code/backticks -> GREEN
        quoted = (
            "Fixed the regex matching `Should I deploy this?` in the parser.\n"
            "- Line 1\n- Line 2\n- Line 3\n- Line 4."
        )
        if evaluate_stop({"session_id": "st-3", "last_assistant_message": quoted}) is not None:
            sys.stderr.write("selftest FAIL: backtick-quoted question should pass\n")
            return 1

        # 4. Ghost wait with 0 background launches -> RED
        tp_empty = os.path.join(d, "empty.jsonl")
        with open(tp_empty, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "user", "message": {"role": "user", "content": "run it"}}) + "\n")
            f.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Kicked off the job.\nI'll report back once the benchmark finishes."}]}}) + "\n")
        v_ghost = evaluate_stop({"session_id": "st-4", "transcript_path": tp_empty})
        if not v_ghost or "ghost wait" not in v_ghost:
            sys.stderr.write(f"selftest FAIL: ghost wait missed: {v_ghost}\n")
            return 1

        # 5. Legitimate wait with background launch in transcript -> GREEN
        tp_bg = os.path.join(d, "bg.jsonl")
        with open(tp_bg, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "user", "message": {"role": "user", "content": "run it"}}) + "\n")
            f.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Bash", "input": {"command": "pytest", "run_in_background": True}}]}}) + "\n")
            f.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Started pytest in background.\nNEXT: wait for pytest result"}]}}) + "\n")
        if evaluate_stop({"session_id": "st-5", "transcript_path": tp_bg}) is not None:
            sys.stderr.write("selftest FAIL: real background launch should pass\n")
            return 1
    finally:
        if old_data is None:
            os.environ.pop("CLANKER_DATA", None)
        else:
            os.environ["CLANKER_DATA"] = old_data
        if old_jobs is not None:
            os.environ["CLANKER_ACTIVE_JOBS"] = old_jobs
        shutil.rmtree(d, ignore_errors=True)

    print("turn-structure-gate selftest: PASS")
    return 0


def main():
    if sys.argv[1:] == ["--selftest"]:
        return _selftest()
    from_stop = sys.argv[1:] == ["--from-stop"]
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            return 0
        data = json.loads(raw)
        if isinstance(data, dict):
            HOOK_ERR["session_id"] = str(data.get("session_id") or data.get("conversationId") or "")
            HOOK_ERR["cwd"] = str(data.get("cwd") or "")
        override = os.environ.get("CLANKER_TURN_MSG") if from_stop and "CLANKER_TURN_MSG" in os.environ else None
        violation = evaluate_stop(data, override_msg=override)
        if not violation:
            return 0
        if from_stop:
            print(violation)
            return 0
        if isinstance(data, dict) and (data.get("hookEventName") == "Stop" or "conversationId" in data):
            print(json.dumps({"decision": "continue", "reason": violation}))
            return 0
        sys.stderr.write(violation + "\n")
        return 2
    except Exception as e:
        hook_err(1, "parse hook input", e)
        return 0


if __name__ == "__main__":
    sys.exit(main())
