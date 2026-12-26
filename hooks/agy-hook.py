#!/usr/bin/env python3
"""agy-hook: the hooks of Claude Code for the Antigravity CLI (agy), on an agy host.

`clanker sync --host <name> --apply` puts this file, and the hook scripts that it runs, in one directory of the host and
names it in agy's hooks.json (lib/agy_setup.py). There is no second copy of a rule here: this file gives agy's payload
(camelCase) to the same scripts that Claude Code runs, in the form that they know, and turns their answer into agy's.

  agy event                       scripts                                          answer
  PreToolUse run_command          pretooluse-bash-dispatch.sh and its gates        deny + reason
  PreToolUse invoke_subagent      subagent-delivery-gate.py, pareto-gate.py        deny + reason (they know agy's payload)
                                  subagent-tier-gate.py: no Model                  a note, the call runs (Claude Code: deny)
  PreToolUse schedule             watch-gate.py, for a CronExpression              deny + reason
  PostToolUse run_command         closure-claim-verifier.sh, post-build-review-…   a note
  PostToolUse edit_file, write_…  governance-gates-autorun.sh                      a note
  Stop (not of a subagent)        iron-law-check.sh                                continue + reason
  SessionStart (not a subagent)   session-start.sh: the brief                      text for the model
  PreInvocation                   the notes, the brief again after a resume or a   text for the model
                                  compaction, session-notice.py, context-gauge.py

agy shows a tool hook's advice to no model, thus a note waits in a file for the next PreInvocation, which comes before the
model reads the result of the tool. A script that is not installed is skipped. An error of this file, or of a script, stops
nothing: agy goes on, and the error is a row of the hook-error log. Standard library only."""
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
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("CLANKER_AGY_DATA") or os.path.expanduser("~/.cache/clanker-agy/data")
WINDOWS = (("claude", 840_000), ("", 512_000))      # tokens that agy 1.6.4 counts its percentage on, by the model's name
TAIL = 262_144                  # bytes of a transcript that are read for the last token count
STOP_TAIL = 4_194_304           # … and for the evidence of a claim
TOOLS = {"run_command": "Bash", "edit_file": "Edit", "write_file": "Write"}
# subagent-tier-gate.py denies in Claude Code. Here it is a note: 138 of 244 real briefs of agy named no Model
NO_MODEL = ("subagent-tier-gate: an `invoke_subagent` call had no `Model`. It was not stopped. Operator ruling: "
            "every subagent dispatch carries an explicit model. Set `Model` in the next call (`inherit`, or the name of a model).")
COMMIT = re.compile(r"\bgit\b[^\n]*\b(?:commit|push)\b")


def script(name):
    p = os.path.join(HERE, name)
    return p if os.path.isfile(p) else None


def run(name, payload, cwd, timeout, *args):
    """(exit code, stdout, stderr) of one hook script; (0, "", "") when it is not installed or fails to run."""
    path = script(name)
    if not path:
        return 0, "", ""
    import subprocess
    try:
        p = subprocess.run(["bash" if name.endswith(".sh") else "python3", path, *args], input=json.dumps(payload),
                           capture_output=True, text=True, timeout=timeout, cwd=cwd if os.path.isdir(cwd) else None)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.SubprocessError) as e:
        hook_err(1, name, e)
        return 0, "", ""


def cc(d):
    """The payload in the form of Claude Code."""
    call = d.get("toolCall") or {}
    args = call.get("args") if isinstance(call.get("args"), dict) else {}
    out = {"session_id": str(d.get("conversationId") or ""), "transcript_path": str(d.get("transcriptPath") or ""),
           "cwd": str(d.get("cwd") or ""), "hook_event_name": d.get("hookEventName")}
    if call:
        out["tool_name"] = TOOLS.get(call.get("name"), call.get("name"))
        out["tool_input"] = {"command": str(args.get("CommandLine") or "")} if call.get("name") == "run_command" \
            else {"file_path": str(args.get("Path") or "")}
    return out


def said(out, name):
    """(the reason of a denial or "", the advice or "") in the stdout of a script."""
    if not out.strip():
        return "", ""
    try:
        a = json.loads(out)
        h = a.get("hookSpecificOutput") or {}
        note = str(h.get("additionalContext") or a.get("systemMessage") or "")
        if h.get("permissionDecision") in ("deny", "ask"):
            return str(h.get("permissionDecisionReason") or "blocked"), note
        return (str(a.get("reason") or "blocked") if a.get("decision") in ("block", "deny") else ""), note
    except (ValueError, AttributeError) as e:
        hook_err(1, name + ": answer", e)
        return "", ""


# ---- what waits for the next PreInvocation -----------------------------------------
def state_path(cid, kind):
    return os.path.join(DATA, "agy-hook", re.sub(r"[^A-Za-z0-9-]", "_", cid) + kind)


def note(cid, text):
    if text:
        os.makedirs(os.path.join(DATA, "agy-hook"), exist_ok=True)
        with open(state_path(cid, ".notes"), "a") as f:
            f.write(json.dumps(text) + "\n")


def notes(cid):
    p = state_path(cid, ".notes")
    try:
        os.rename(p, p + ".x")
    except OSError:
        return []
    with open(p + ".x") as f:
        got = [json.loads(line) for line in f if line.strip()]
    os.unlink(p + ".x")
    return got


# ---- the transcript ---------------------------------------------------------------------
def records(path, size):
    """The records in the last `size` bytes of a transcript, the newest first."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - size))
            lines = f.read().splitlines()
    except OSError:
        return
    for line in reversed(lines):
        try:
            r = json.loads(line)
        except ValueError:
            continue                    # the first line of the piece
        if isinstance(r, dict):
            yield r


def cc_transcript(path, lines):
    with open(path, "w") as f:
        f.writelines(json.dumps(x) + "\n" for x in lines)
    return path


def window(d, cid):
    """The tokens that agy compacts at: from the percentage that agy itself shows (the state file of clanker's status line)
    for this conversation, else what was measured for the family of its model."""
    try:
        with open(os.path.expanduser("~/.cache/agy-state/%s.json" % os.environ["TMUX_PANE"].lstrip("%"))) as f:
            s = json.load(f)["state"]
        c = s["context_window"]
        if s["conversation_id"] == cid and c["used_percentage"] >= 1:
            return round(c["total_input_tokens"] / c["used_percentage"] * 100)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return next(n for name, n in WINDOWS if name in str(d.get("modelName") or "").lower())


def gauge(d, cid):
    """What context-gauge.py says about the last token count (in this process: no second interpreter)."""
    path, line = script("context-gauge.py"), None
    for r in records(str(d.get("transcriptPath") or ""), TAIL) if path else ():
        if r.get("type") == "CHECKPOINT":
            line = {"isCompactSummary": True}
        elif r.get("type") == "PLANNER_RESPONSE" and r.get("input_tokens") is not None:
            line = {"type": "assistant", "message": {"model": r.get("model"), "usage": {
                "input_tokens": r["input_tokens"], "cache_read_input_tokens": r.get("cache_read_tokens"),
                "output_tokens": r.get("output_tokens")}}}
        if line:
            break
    if not line:
        return ""
    import io
    # the compact separators are what context-gauge.py looks for
    with open(state_path(cid, ".jsonl"), "w") as f:
        f.write(json.dumps(line, separators=(",", ":")) + "\n")
    os.environ["CCG_WINDOW"] = str(window(d, cid))
    old = sys.stdin, sys.stdout
    sys.stdin, sys.stdout = io.StringIO(json.dumps(dict(cc(d), transcript_path=state_path(cid, ".jsonl")))), io.StringIO()
    try:
        with open(path) as f:
            exec(compile(f.read(), path, "exec"), {"__name__": "__main__", "__file__": path})
        out = sys.stdout.getvalue()
    finally:
        sys.stdin, sys.stdout = old
    return said(out, "context-gauge.py")[1]


def notice(d, cid):
    """A notice for running sessions (session-notice.py) that this conversation has not had."""
    root = os.path.join(DATA, "notices")
    try:
        with open(os.path.join(root, "version")) as f:
            version = f.read().strip()
    except OSError:
        return ""
    main = str(d.get("rootConversationId") or cid)
    key = main if main == cid else main + "." + cid
    try:
        with open(os.path.join(root, "seen", key)) as f:
            if f.readline().strip() == version:
                return ""
    except OSError:
        pass
    os.environ["CLANKER_NOTICE_PROJECT"] = "".join(c if c.isalnum() else "_" for c in project(str(d.get("cwd") or "")).lower())
    got = said(run("session-notice.py", {}, HERE, 8, version, key, "")[1], "session-notice.py")[1]
    return got.replace("~/.claude/hooks", HERE)      # a session that checks where the notice comes from finds the file


def project(cwd):
    root = os.path.expanduser("~/projects") + os.sep
    return cwd[len(root):].split(os.sep)[0] if cwd.startswith(root) else os.path.basename(cwd)


def brief(d, source):
    """The start brief. No session id: session-start.sh then writes no session row, clanker reads agy's transcripts."""
    return said(run("session-start.sh", dict(cc(d), session_id="", source=source), str(d.get("cwd") or ""), 9)[1],
                "session-start.sh")[1]


def agy_pid():
    """The process id of agy: the parent, or the parent of the shell that agy starts for a hook."""
    pid = os.getppid()
    try:
        with open(f"/proc/{pid}/stat") as f:
            name, _, rest = f.read().partition("(")[2].rpartition(")")
        return int(rest.split()[1]) if name in ("sh", "dash", "bash") else pid
    except (OSError, ValueError, IndexError):
        return pid


# ---- the events ---------------------------------------------------------------------------
def pre_tool(d, cid):
    tool, reasons = d["toolCall"].get("name"), []
    args = d["toolCall"].get("args") if isinstance(d["toolCall"].get("args"), dict) else {}
    if tool == "run_command":
        p = cc(d)
        rc, out, err = run("pretooluse-bash-dispatch.sh", p, p["cwd"], 50)
        if rc == 2 and "malformed hook stdin" in err:
            hook_err(rc, "dispatcher", err)          # no jq on the host: an error of the installation, not of the command
            return None
        reason, advice = said(out, "dispatcher") if rc == 0 else ("", "")
        note(cid, advice)
        reasons.append(err.strip() or "blocked" if rc == 2 else reason)
    elif tool == "invoke_subagent":
        for gate in ("subagent-delivery-gate.py", "pareto-gate.py"):
            reasons.append(said(run(gate, d, HERE, 10)[1], gate)[0])
        if not any(reasons) and run("subagent-tier-gate.py", dict(cc(d), tool_name="Agent", tool_input={
                "model": str(args.get("Model") or "")}), HERE, 10)[0] == 2:
            note(cid, NO_MODEL)
    elif tool == "schedule" and args.get("CronExpression"):
        rc, _out, err = run("watch-gate.py", dict(cc(d), tool_name="CronCreate", tool_input={
            "cron": str(args["CronExpression"]), "recurring": str(args.get("MaxIterations")) != "1"}), HERE, 10)
        if rc == 2:                                  # the rule and its text are those of Claude Code, the names are agy's
            reasons.append(err.strip().replace("CronCreate", "`schedule`").replace("recurring: false", "`DurationSeconds`"))
    reason = next((r for r in reasons if r), None)
    return {"decision": "deny", "reason": reason} if reason else None


def post_tool(d, cid):
    p = cc(d)
    if d.get("error"):
        return
    if p.get("tool_name") == "Bash":
        if COMMIT.search(p["tool_input"]["command"]):
            for name in ("post-build-review-reminder.sh", "closure-claim-verifier.sh"):
                note(cid, said(run(name, p, p["cwd"], 10)[1], name)[1])
    elif p.get("tool_name") in ("Edit", "Write"):
        note(cid, said(run("governance-gates-autorun.sh", p, p["cwd"], 150)[1], "governance-gates-autorun.sh")[1])


def stop(d, cid):
    if d.get("terminationReason") not in (None, "NO_TOOL_CALL") or d.get("rootConversationId") not in (None, cid):
        return None
    answer, lines = "", []
    for r in records(str(d.get("transcriptPath") or ""), STOP_TAIL):
        kind, text = r.get("type"), str(r.get("content") or "")
        if kind == "PLANNER_RESPONSE":
            answer = answer or text
            blks = [{"type": "text", "text": text}] if text else []
            for tc in (r.get("tool_calls") or []):
                if isinstance(tc, dict) and tc.get("name"):
                    blks.append({"type": "tool_use", "name": tc["name"],
                                 "input": tc.get("args") if isinstance(tc.get("args"), dict) else {}})
            if blks:
                lines.append({"type": "assistant", "message": {"role": "assistant", "content": blks}})
        elif kind == "GENERIC":
            lines.append({"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "content": text}]}})
        elif kind == "USER_INPUT":
            lines.append({"type": "user", "message": {"role": "user", "content": text}})
        if len(lines) == 400:
            break
    if not answer:
        return None
    os.makedirs(os.path.join(DATA, "agy-hook"), exist_ok=True)
    path = cc_transcript(state_path(cid, ".stop.jsonl"), reversed(lines))
    try:
        rc, _out, err = run("iron-law-check.sh", dict(cc(d), transcript_path=path, last_assistant_message=answer),
                            str(d.get("cwd") or ""), 25)
    finally:
        os.unlink(path)
    return {"decision": "continue", "reason": err.strip()} if rc == 2 and err.strip() else None


def before_model(d, cid):
    """The texts for the model before one call of it."""
    os.makedirs(os.path.join(DATA, "agy-hook"), exist_ok=True)
    out = list(dict.fromkeys(notes(cid)))            # parallel calls can leave the same note
    if d.get("rootConversationId") in (None, cid):
        # agy has no SessionStart for a resume or a compaction, Claude Code has: an other process, or a new CHECKPOINT
        p, pid = state_path(cid, ".json"), agy_pid()
        try:
            with open(p) as f:
                was = json.load(f)
        except (OSError, ValueError):
            was = {}
        last = next((r for r in records(str(d.get("transcriptPath") or ""), TAIL)
                     if r.get("type") in ("CHECKPOINT", "PLANNER_RESPONSE")), {})
        now = {"pid": pid, "checkpoint": last.get("step_index") if last.get("type") == "CHECKPOINT" else was.get("checkpoint")}
        if now != was:
            source = "compact" if now["checkpoint"] != was.get("checkpoint") else "resume"
            with open(p, "w") as f:
                json.dump(now, f)
            out.append(brief(d, source))
    out += [notice(d, cid), gauge(d, cid)]
    return inject(out)


def inject(texts):
    texts = [t for t in texts if t]
    return {"injectSteps": [{"systemMessage": {"systemMessage": "\n\n".join(texts)}}]} if texts else None


def start(d, cid):
    if d.get("rootConversationId") not in (None, cid):
        return None                                  # a subagent: its task is in its prompt, as in Claude Code
    os.makedirs(os.path.join(DATA, "agy-hook"), exist_ok=True)
    with open(state_path(cid, ".json"), "w") as f:
        json.dump({"pid": agy_pid(), "checkpoint": None}, f)
    return inject([brief(d, "startup")])


def answer(d):
    event, cid = d.get("hookEventName"), str(d.get("conversationId") or "")
    if not cid:
        return None
    if event == "PreToolUse" and isinstance(d.get("toolCall"), dict):
        return pre_tool(d, cid)
    if event == "PostToolUse" and isinstance(d.get("toolCall"), dict):
        return post_tool(d, cid)
    return {"SessionStart": start, "PreInvocation": before_model, "Stop": stop}.get(event, lambda _d, _c: None)(d, cid)


def main():
    env = {"CLANKER_DATA": DATA, "CLANKER_HOOKS_DIR": HERE, "CLANKER_HARNESS_ENV": os.path.join(HERE, "harness.env"),
           "CLANKER_REGISTRY": os.path.join(HERE, "registry.yaml"), "CLANKER_HOOK_LOG": os.path.join(DATA, "iron-law.jsonl")}
    os.environ.update(env)
    if re.fullmatch(r"/tmp/ses-\w{8}", os.environ.get("TMPDIR", "")):
        os.makedirs(os.environ["TMPDIR"], 0o700, exist_ok=True)      # the sweep removes an empty one after 10 days
    try:
        d = json.load(sys.stdin)
        HOOK_ERR.update(session_id=str(d.get("conversationId") or ""), cwd=str(d.get("cwd") or ""))
        got = answer(d)
        if got:
            print(json.dumps(got))
    except Exception as e:
        hook_err(1, "agy-hook", e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
