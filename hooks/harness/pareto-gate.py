#!/usr/bin/env python3
# distribution source: synced to ~/.claude/hooks by clanker sync (do not edit the installed copy)
"""pareto-gate: global rule 35 (operator, 2026-12-23), "always raise the pareto
frontier". Speed, quality and space (memory, disk, power, cost) are judged together.

Two checks, by regex only:
- claim_gap(text): a final answer that claims a measured gain on one axis ("2x
  faster", "cut memory by 40%") and never names an other axis. "Not measured" names
  it, and is a good answer.
- brief_gap(prompt): a brief for a subagent that orders tuning ("reduce the latency",
  "quantize the model") and does not name all three axes.

Three callers:
- Claude Code, Stop: iron-law-check.sh runs `pareto-gate.py --claim` (text on stdin,
  the message on stdout; nothing when the text passes).
- Claude Code, Agent: subagent-delivery-gate.py loads brief_gap from this file.
- Antigravity CLI: ~/.gemini/config/hooks.json runs it with the payload on stdin, for
  Stop and for PreToolUse of invoke_subagent (docs/ANTIGRAVITY.md).
Fails open on every error (hook-error log). Standard library only: one file is
enough on an other host."""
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
import re
import sys

AXES = {
    "speed": r"speed|fast|quick|slow|latenc|delay|throughput|real[- ]?time|run ?time|wall[- ](?:time|clock)|duration|"
             r"\btimes?\b(?! (?:more|fewer|less|as)\b)|\bfps\b|tok/s|\d ?m?s\b|\bseconds?\b|\bminutes?\b",
    "quality": r"qualit|accura|errors?\b|\bwer\b|precision|recall|fidelity|\bloss|\bscore|correct|identical|parity|"
               r"byte[- ]for[- ]byte|\bsame (?:text|output|result|answer|number)|regress|tests? pass|passed\b|sharpe|\bpnl\b",
    "space": r"memory|\bv?ram\b|\brss\b|\bdisk|\bsizes?\b|\b[kmgt]i?b\b|storage|power|watt|battery|\bcpu\b|\bgpu\b|"
             r"\bcores?\b|tokens?\b|\bcosts?\b|smaller|\bspace\b",
}
AXES = {name: re.compile(words, re.I) for name, words in AXES.items()}
NUMBER = r"\d[\d.,]*\s?(?:x|×|times|%|percent)"
GAIN = re.compile(
    NUMBER + r"\s+(?:faster|quicker|smaller|lighter|cheaper|more accurate|"
    r"(?:less|fewer|lower)\s+(?:peak |disk |gpu |cpu |word )?(?:memory|v?ram|disk|latency|delay|errors?|tokens?|power|cost|time)|"
    r"(?:higher|better|more)\s+(?:throughput|accuracy|quality))\b|"
    r"\b(?:cut|reduced?|lowered|shrank|shrunk|improved|raised|sped up|dropped|fell)\b[^.\n|]{0,60}?"
    r"\b(?:latency|delay|run ?time|memory|v?ram|size|throughput|accuracy|error rate|wer|cost|power)\b(?! limit)[^.\n|]{0,40}?"
    r"\b(?:from\s+\S*\d|by\s+\S*\d)", re.I)
TUNE = re.compile(
    r"\b(?:optimi[sz]e|speed up|accelerate|quanti[sz]e|distil+|"
    r"(?:compress|prune|shrink)\b[^.\n]{0,30}\b(?:model|weights?|network|layers?|images?|textures?|audio|payload|bundle)|"
    r"make\b[^.\n]{0,40}\b(?:faster|smaller|lighter|cheaper))\b|"
    r"\b(?:reduce|cut|lower|improve|increase|raise|maximi[sz]e|minimi[sz]e|tune)\b[^.\n]{0,50}"
    r"\b(?:latency|delay|run ?time|memory|v?ram|throughput|accuracy|error rate|wer|fps|power|(?:model|binary|bundle|file) size)\b",
    re.I)
NOT = re.compile(r"\b(?:no|not|never|don't|without|instead of|rather than)\b", re.I)
QUOTED = re.compile(r"```.*?```|`[^`\n]*`|\"[^\"\n]*\"|“[^”\n]*”", re.S)
LINE = "PARETO: measure speed, quality and space before and after; improve at least one, make none worse; report a trade with its numbers."


def missing(text):
    return [name for name, words in AXES.items() if not words.search(text)]


def claim_gap(text):
    """(the claim, the axes that the text never names), or None. Quoted text is no claim."""
    plain = QUOTED.sub(" ", text)
    gain = GAIN.search(plain)
    gap = missing(plain) if gain else []
    return (" ".join(gain.group(0).split())[:120], gap) if gap else None


def claim_message(gap):
    return (f"PARETO (global rule 35): the answer claims a gain (\"{gap[0]}\") and does not say what happened to "
            f"{' and '.join(gap[1])}. Say it in one line, with the numbers before and after, or say \"not measured\". "
            "If one axis got worse, it is a trade: name it, and let the operator choose.")


def brief_gap(prompt):
    """The sentence that orders tuning in a brief that does not name all three axes, or None."""
    if "PARETO" in prompt or not missing(prompt):
        return None
    for part in re.split(r"(?<=[.!?;])\s+|\n", QUOTED.sub(" ", prompt)):
        order = TUNE.search(part)
        if order and not NOT.search(part[:order.start()]):
            return " ".join(part.split())[:160]
    return None


def brief_message(sentence):
    return ("pareto-gate: global rule 35 (operator, 2026-12-23): always raise the Pareto frontier. This brief orders "
            f"tuning and does not name speed, quality and space:\n\n  {sentence}\n\nAdd this line to the brief:\n\n  {LINE}\n")


def last_answer(path):
    """The newest answer of the model in a transcript of the Antigravity CLI."""
    with open(path, "rb") as f:
        f.seek(0, 2)
        f.seek(max(0, f.tell() - 400_000))
        lines = f.read().decode("utf-8", "replace").splitlines()
    for line in reversed(lines):
        try:
            step = json.loads(line)
        except ValueError:
            continue
        if step.get("source") == "MODEL" and step.get("type") == "PLANNER_RESPONSE" and step.get("content"):
            return str(step["content"])
    return ""


def agy(data):
    """The answer to a hook payload of the Antigravity CLI, or None."""
    call = data.get("toolCall")
    if isinstance(call, dict):
        if call.get("name") != "invoke_subagent":
            return None
        args = call.get("args") if isinstance(call.get("args"), dict) else {}
        # agy 1.6.3 sends one flat Prompt; its documents show a list, Subagents.
        for spec in [args, *(args.get("Subagents") or [])]:
            sentence = brief_gap(str(spec.get("Prompt") or "")) if isinstance(spec, dict) else None
            if sentence:
                return {"decision": "deny", "reason": brief_message(sentence)}
        return None
    if data.get("hookEventName") != "Stop" or data.get("continuationActive") or not data.get("transcriptPath") \
            or data.get("terminationReason") not in (None, "NO_TOOL_CALL"):
        return None
    gap = claim_gap(last_answer(data["transcriptPath"]))
    return {"decision": "continue", "reason": claim_message(gap)} if gap else None


def main():
    try:
        text = sys.stdin.read()
        if sys.argv[1:] == ["--claim"]:
            gap = claim_gap(text)
            if gap:
                print(claim_message(gap))
            return 0
        data = json.loads(text)
        HOOK_ERR["session_id"] = str(data.get("conversationId") or "")
        HOOK_ERR["cwd"] = str(data.get("cwd") or "")
        answer = agy(data)
        if answer:
            print(json.dumps(answer))
    except Exception as e:
        hook_err(1, "check", e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
