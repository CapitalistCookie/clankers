"""Every finished turn of a Claude Code session, read from the session's own transcript.

Why the transcript (2026-12-23): the notifier used to infer a finished turn from the
registry's status going working -> idle. That edge does not exist when a background
command runs (status `shell`), nor when a background agent runs (status stays `busy`),
nor for a turn that ends around a dashboard restart: 41 pings for about 1118 finished
turns in 48 h. The transcript is a log on disk: every turn end is a line in it, 0.2 to
2 s after the event, whatever still runs, and a reader that keeps its position catches
up after a restart. A hook would tell of the same event no sooner, in no session that
did not load it, and only while its command works.

  feed(st, entry)     one transcript entry -> the turns that it shows as finished
  read(st, now)       the new entries of a transcript -> finished turns
  decide(turn, ...)   ping or silence, with the reason

A turn: {key, t, done, by, human, text, err, agents, next}. `t` is the time of its last
message, `done` of the turn_duration line after it. `key` is the id of its last
assistant message: the ledger (lib/pingledger.py) pings each key once. `by` is what
started it: "human", or a wake ("task": a background job ended, "peer": another Claude
session, "cron", "hook"). `human` is true when the operator wrote anything in the turn.
`next` is what started the following turn, None while there is none.

The state `st` is a plain dict (JSON): it is stored with the ledger.
"""
import json
import os
import re
from datetime import datetime

import turns

FIRST_READ_BYTES = 4 * 1024 * 1024   # of a transcript that is new to the ledger
CHUNK_BYTES = 32 * 1024 * 1024       # at most this much of one transcript per call
STOPPED_SECS = 4                     # turn_duration follows the summary of the stop hooks after 0.05 s, 3.2 s at most
UNCONFIRMED_SECS = 20                # a final message without the turn_duration line, session at rest
UNCONFIRMED_BUSY_SECS = 90           # the same while the registry says busy (stop hooks may run)
STATUS_LAG_SECS = 4                  # the registry's status can lag the transcript by a second or two
SETTLE_SECS = 12                     # a wake that leaves nothing running: "finished" only when it stays at rest this long
TAKEN_SECS = 3                       # a message taken from the queue starts the next turn within 2 s
_WANTED = (b'"type":"user"', b'"type":"assistant"', b'"type":"system"', b'"type":"attachment"', b'"type":"queue-operation"')
_SPACED = tuple(w.replace(b":", b": ") for w in _WANTED)


def new_state(path, pos=0):
    return {"path": path, "pos": pos, "by": None, "human": False, "human_t": 0.0,
            "said": "", "last_id": None, "end": None, "asked": [], "cmd": None, "taken": False}


def when(entry):
    try:
        return datetime.fromisoformat(str(entry.get("timestamp")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _text(entry):
    c = (entry.get("message") or {}).get("content")
    if isinstance(c, str):
        return c
    return "\n".join(b.get("text") or "" for b in c or [] if isinstance(b, dict) and b.get("type") == "text")


def cause(entry, text):
    """What a user entry is: "human", a wake ("task", "peer", "cron", "hook", or the
    origin's own word), "interrupt", "local" (the output of a local command), or None:
    part of the turn that runs (a skill's text, a summary, an image note)."""
    origin = entry.get("origin")
    kind = origin.get("kind") if isinstance(origin, dict) else None
    if kind:
        return {"task-notification": "task"}.get(kind, kind)
    t = text.lstrip()
    if entry.get("isCompactSummary") or not t:
        return None
    if t.startswith("[Request interrupted by user"):
        return "interrupt"
    if t.startswith("<local-command-stdout"):
        return "local"
    if t.startswith("Stop hook feedback"):
        return "hook"
    if t.startswith("Another Claude session"):
        return "peer"
    if t.startswith("<task-notification"):
        return "task"
    if entry.get("promptSource") == "system":
        return "cron"
    if entry.get("isMeta"):
        return None
    return "human"


def _finish(st, following):
    """The pending end becomes a finished turn; the next one starts clean."""
    end, st["end"] = st["end"], None
    # a turn whose start was not read (a very long one, on the first read) counts as the operator's
    turn = {**end, "by": st["by"] or "human", "human": st["human"] or st["by"] is None, "next": following}
    st["by"], st["human"], st["said"], st["last_id"] = None, False, "", None
    return turn


def feed(st, entry):
    """Take one transcript entry; return the turns it shows as finished (0 or 1)."""
    if entry.get("isSidechain"):
        return []
    kind, out = entry.get("type"), []
    if kind == "assistant":
        msg = entry.get("message") or {}
        text = _text(entry)
        failed = bool(entry.get("isApiErrorMessage") or entry.get("error"))
        if text:
            st["said"] = text
        st["last_id"] = msg.get("id") or entry.get("uuid")
        uses = any(isinstance(b, dict) and b.get("type") == "tool_use" for b in msg.get("content") or [])
        if failed or (msg.get("stop_reason") not in (None, "tool_use", "pause_turn") and not uses):
            err = None
            if failed:
                code = str(entry.get("error") or "")
                err = "limit" if turns.LIMIT_RX.search(text or "") or turns.LIMIT_RX.search(code) else "error"
            # an API error has no message id of its own that is sure to be unique: its entry has
            key = entry.get("uuid") if failed else st["last_id"]
            st["end"] = {"key": key, "t": when(entry) or 0.0, "text": st["said"], "err": err, "agents": 0}
        else:
            st["end"] = None
    elif kind == "system":
        if entry.get("subtype") == "stop_hook_summary" and st["end"]:
            st["end"]["stopped"] = when(entry) or st["end"]["t"]
        if entry.get("subtype") == "turn_duration" and (st["end"] or st["last_id"]):
            # no final message: the turn ended on a silent tool call
            st["end"] = st["end"] or {"key": st["last_id"], "t": when(entry) or 0.0, "text": st["said"], "err": None}
            st["end"]["agents"] = (entry.get("pendingBackgroundAgentCount") or 0) + (entry.get("pendingWorkflowCount") or 0)
            st["end"]["done"] = when(entry) or st["end"]["t"]
            out.append(_finish(st, None))
    elif kind == "queue-operation":
        # The queue's next message is taken before the turn's end is written (8 days of transcripts: in 117
        # of 3798 ends, and its turn began within 2 s each time): the end is no rest.
        if entry.get("operation") == "dequeue":
            st["taken"] = True
    elif kind == "attachment":
        # a message that came while the turn ran and was given to it
        a = entry.get("attachment") or {}
        origin = a.get("origin")
        if a.get("type") == "queued_command" and isinstance(origin, dict) and origin.get("kind") == "human":
            _operator(st, entry)
    elif kind == "user":
        content = (entry.get("message") or {}).get("content")
        if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            st["end"] = None
            return out
        text = _text(entry)
        why = cause(entry, text)
        if why is None:
            return out
        if why == "local":
            if st["cmd"] is not None:            # /model, /clear: no turn came of it
                st["by"], st["human"] = st["cmd"]
                st["cmd"] = None
            return out
        if why == "interrupt":
            # the operator stopped it with their own hand: nothing to tell them
            out.append({"key": entry.get("uuid"), "t": when(entry) or 0.0, "text": "", "err": None, "agents": 0,
                        "by": "interrupt", "human": False, "next": None})
            st.update(end=None, by=None, human=False, said="", last_id=None)
            return out
        if why == "hook" and st["end"]:
            st["end"] = None                     # a stop hook sent the turn back to work
            return out
        st["taken"] = False
        if st["end"]:
            out.append(_finish(st, why))
        st["cmd"] = (st["by"], st["human"]) if text.lstrip().startswith("<command-name>") else None
        st["by"] = why
        if why == "human":
            _operator(st, entry)
    return out


def _operator(st, entry):
    st["human"], st["human_t"], st["asked"] = True, when(entry) or st["human_t"], []


def read(st, now, at_rest=True, on_fault=None):
    """The turns that the new entries of st["path"] show as finished. A final message
    whose turn_duration line does not come (an older or newer Claude Code) counts after
    UNCONFIRMED_SECS at rest, UNCONFIRMED_BUSY_SECS otherwise: late, never lost."""
    out, size = [], os.path.getsize(st["path"])
    if size < st["pos"]:                         # rewritten: its keys tell what is known
        st["pos"] = 0
    if size > st["pos"]:
        with open(st["path"], "rb") as f:
            f.seek(st["pos"])
            raw = f.read(CHUNK_BYTES)
        cut = raw.rfind(b"\n") + 1               # a line that is still being written waits
        if not cut and len(raw) == CHUNK_BYTES:
            cut = len(raw)                       # one line larger than a chunk: skip it
        for line in raw[:cut].split(b"\n"):
            if not (any(w in line for w in _WANTED) or any(w in line for w in _SPACED)):
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            try:
                out += feed(st, entry)
            except Exception as e:               # one odd entry never holds up the rest
                if on_fault:
                    on_fault(e)
        st["pos"] += cut
    end = st["end"]
    if end and st["pos"] >= size:
        # The stop hooks have run and none sent the turn back: it is over. In 677 of 2827 ends of 3 days
        # no turn_duration came, and a hook that sent the turn back said so before the summary (33 of 33).
        if end.get("stopped") and now - end["stopped"] >= STOPPED_SECS or \
                now - end["t"] >= (UNCONFIRMED_SECS if at_rest else UNCONFIRMED_BUSY_SECS):
            out.append(_finish(st, None))
    return out


def first_read(path):
    """The state for a transcript that is new to the ledger: from its start, or from the
    last FIRST_READ_BYTES of a long one (its keys and times tell what is news)."""
    size = os.path.getsize(path)
    st = new_state(path)
    if size > FIRST_READ_BYTES:
        with open(path, "rb") as f:
            f.seek(size - FIRST_READ_BYTES)
            f.readline()
            st["pos"] = f.tell()
    return st


# ─── ping or silence ──────────────────────────────────────────────────────────

REPEAT_SECS = 300          # the same thing asked in other words so soon after is no news
REMIND_SECS = 1800         # and the same question is told again after this
_WORD = re.compile(r"[a-z0-9][\w'-]{2,}")
_NAME = re.compile(r"\b(?:\d{1,2}|[B-HJ-Z])\b")       # "volume B", "step 4"
_COMMON = frozenset("the and for you your that this with may can should shall could would will are is was were "
                    "has have had not but from into then than them they its it's when what which who how one two "
                    "any all still now yet need needs needed want waiting answer tell say reply please decision "
                    "approval approve question".split())


def _words(text):
    return sorted((set(_WORD.findall(text.lower())) - _COMMON) | set(_NAME.findall(text)))


def _asked_before(st, text, now, remind=REMIND_SECS):
    """True when a wake repeats what was already told since the operator last wrote ("your
    approval is still open", every few minutes). When in doubt it is news: on 2026-12-24
    "Should I deploy web-input now?" was taken for "should I deploy this part, or wait?"."""
    new = set(_words(text))
    for old in st["asked"]:
        was, at = (set(old["w"]), old["t"]) if isinstance(old, dict) else (set(old), 0.0)
        both = len(new & was)
        if now - at < REPEAT_SECS and both >= 0.8 * min(len(new), len(was)):
            return True
        if now - at < remind and both >= 0.8 * len(new | was):
            return True
    return False


def decide(turn, st, status, now, status_at=None):
    """(verdict, reason, what, ask): verdict "ping", "skip" or "wait" (ask again next tick).

    Every message that ends a turn is a ping; the case only selects its title. Until
    2026-12-25 a wake after which work went on was silent: 810 messages in 24 hours, "it is
    live now" among them, and three times the operator asked where their pings were.

    Silent are: a turn that the operator interrupted or has answered since, the same error
    at the next wake, and a wake that wrote no message while work goes on.

    `status`: the registry's word for the session now ("busy" also means that agents run,
    "shell" that a background command does), None when it has ended.
    `status_at`: optional epoch seconds when `status` was last updated.
    `what`: "finished", "answered" (work goes on), "milestone", "update" (a wake, work goes on),
    "question", "limit", "error"."""
    if turn["by"] == "interrupt":
        return "skip", "the operator interrupted it", None, None
    if turn["next"] == "human" or st["human_t"] > turn["t"]:
        return "skip", "the operator has written since", None, None
    went_on = bool(turn["next"] or st["by"])         # the next turn has started
    age = now - turn.get("done", turn["t"])          # the stop hooks ran in between, for seconds on a busy box
    if st.get("taken") and not went_on and age < TAKEN_SECS:
        return "wait", "the next message is on its way", None, None
    if turn["err"]:
        if not turn["human"] and _asked_before(st, turn["text"], now, remind=float("inf")):
            return "skip", "the same error again", None, None
        _remember(st, turn["text"], now)
        return "ping", turn["err"], turn["err"], None
    tag = turns.structured_tag(turn["text"])
    ask = (tag[1] if tag and tag[0] == "question"
           else (turns.asks(turn["text"]) or turns.needs_you(turn["text"])))
    if tag and tag[0] == "milestone" and not ask:
        return "ping", "milestone", "milestone", tag[1]
    news = bool(ask) and (turn["human"] or not _asked_before(st, ask, now))
    if status == "busy" and not (news or went_on or turn["agents"]) and age < STATUS_LAG_SECS:
        return "wait", "is it at rest, or do agents run?", None, None
    if status == "shell" and not went_on and not turn["agents"]:
        if turn["human"]:
            shell_busy = not (status_at is not None and status_at < turn["t"] - 2)
        else:
            if not turn["text"].strip():
                return "skip", "it wrote no message, and its work goes on", None, None
            shell_busy = False
    else:
        shell_busy = status not in ("idle", "waiting", None)
    running = went_on or bool(turn["agents"]) or shell_busy
    done_note = tag[1] if (tag and tag[0] == "done" and not running and not ask) else ask
    if turn["human"]:
        if ask:
            _remember(st, ask, now)
        return ("ping", "the operator's message is answered",
                "question" if ask else "answered" if running else "finished", done_note)
    if news:
        _remember(st, ask, now)
        return "ping", "it needs the operator", "question", ask
    if running:
        if not turn["text"].strip():
            return "skip", "it wrote no message, and its work goes on", None, None
        return "ping", "a message, and its work goes on", "update", None
    if age < SETTLE_SECS:
        return "wait", "settling", None, None
    return "ping", "all work is over", "question" if ask else "finished", done_note


def _remember(st, text, now):
    st["asked"] = (st["asked"] + [{"w": _words(text), "t": now}])[-12:]
