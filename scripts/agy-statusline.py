#!/usr/bin/env python3
"""Antigravity CLI (agy) status line, mirroring clanker's Claude Code status line (scripts/statusline.py).

Installed on a remote agy host as agy's own statusLine command (`clanker sync --host <name> --apply`):
  ~/.gemini/antigravity-cli/settings.json  →  "statusLine": {"type": "command", "command": "~/.gemini/antigravity-cli/clanker-statusline.py"}
Self-contained (standard library only, no clanker code on the host). agy runs it with `sh -c` on every agent-state
change, at most every 300 ms, and stops a run after 5 s; its stdout is the status line
(antigravity.google/docs/cli/statusline).

Rows, same order and colours as Claude's: LIMITS [CTX] [5H] [7D] + 5-hour sparkline · TOKENS [IN] [OUT] [CACHE] ·
CONFIG model · effort · cost · agent state · WHERE user@host·slot · cwd · branch · plan · email.
5H / 7D are the tightest of agy's quota buckets of that kind, as percent USED (1 - remaining_fraction), so the
meters read like Claude's. Colours are the terminal's ANSI 16 (gruvbox-material through the terminal, rule 21).

Side effect, for clanker on the controlling box: the payload is written, with the tmux pane it ran in, to
~/.cache/agy-state/<pane>.json (one JSON line, atomic). `clanker ls` and the dashboard read those files over ssh.
"""
import json
import os
import re
import socket
import sys
import time
import unicodedata
from datetime import datetime

RESET, BOLD, DIM = "\033[0m", "\033[1m", "\033[2m"
GREEN, YELLOW, RED, BLUE, CYAN = "\033[32m", "\033[33m", "\033[91m", "\033[94m", "\033[36m"
PINK, MAGENTA, ORANGE = "\033[95m", "\033[35m", "\033[38;5;208m"
LABEL = DELTA = "\033[38;5;244m"

STATE_DIR = os.path.expanduser("~/.cache/agy-state")
HIST = os.path.expanduser("~/.cache/agy-statusline-hist.json")
ERR_LOG = os.path.expanduser("~/.cache/agy-statusline.err")
KEEP_S = 7 * 86400          # payload files of panes gone this long are removed
RESERVE = 2                 # cells kept free at the right edge (agy's box padding is not documented)
SEP_CELLS = 3
BLOCKS = "▁▂▃▄▅▆▇█"
ICON = {"CTX": "▣", "5H": "⧗", "7D": "▦", "branch": "⎇", "cost": "$"}
AGENT = {"idle": (DIM, "idle"), "working": (GREEN, "working"), "tool_use": (GREEN, "tool"),
         "reviewing": (CYAN, "reviewing"), "initializing": (BLUE, "starting"),
         "authenticating": (RED, "sign in"), "error": (RED, "error")}


# ── state file: what clanker reads ─────────────────────────────────────────────
_WAITING_SUB = ("waiting", "waiting_for_approval", "needs_approval", "blocked")
_RUNNING_SUB = ("running", "working", "in_progress")
_SUBAGENT_CAP = 50
_SUBAGENT_ROLE_MAX = 120


def _compact_subagents(subs, role_max=_SUBAGENT_ROLE_MAX, cap=_SUBAGENT_CAP):
    """Trim subagents so huge role prompts never bloat ~/.cache/agy-state/*.json.
    Prioritizes active (waiting/running) entries when capping."""
    items = [x for x in subs if isinstance(x, dict)]
    running = sum(1 for x in items if x.get("status") in _RUNNING_SUB)
    waiting = sum(1 for x in items if x.get("status") in _WAITING_SUB)
    if len(items) > cap:
        active = [x for x in items if x.get("status") in _WAITING_SUB or x.get("status") in _RUNNING_SUB]
        rest = [x for x in items if x.get("status") not in _WAITING_SUB and x.get("status") not in _RUNNING_SUB]
        tail_n = max(0, cap - len(active))
        items = active[:cap] + (rest[-tail_n:] if tail_n else [])
    out = []
    for x in items:
        c = {}
        for k in ("status", "type", "name", "conversation_id"):
            if x.get(k) is not None:
                c[k] = x[k]
        if x.get("role") is not None:
            c["role"] = str(x["role"])[:role_max]
        out.append(c)
    return out, running, waiting


def write_state(data, now):
    pane = os.environ.get("TMUX_PANE") or ""
    key = pane.lstrip("%") if pane.startswith("%") and pane[1:].isdigit() else f"pid-{os.getppid()}"
    os.makedirs(STATE_DIR, exist_ok=True)
    path = os.path.join(STATE_DIR, key + ".json")
    state_data = data
    if isinstance(data, dict) and isinstance(data.get("subagents"), list):
        state_data = dict(data)
        comp, rc, wc = _compact_subagents(data["subagents"])
        state_data["subagents"] = comp
        state_data["running_count"] = rc
        state_data["waiting_count"] = wc
    rec = {"at": now, "pane": pane or None, "slot": os.environ.get("CLANKER_SLOT") or None,
           "user": os.environ.get("USER") or os.environ.get("LOGNAME"), "state": state_data}
    tmp = f"{path}.{os.getpid()}"
    with open(tmp, "w") as f:
        f.write(json.dumps(rec, separators=(",", ":")) + "\n")
    os.replace(tmp, path)
    if int(now) % 97 == 0:          # now and then: drop the files of long-gone panes
        for n in os.listdir(STATE_DIR):
            p = os.path.join(STATE_DIR, n)
            try:
                if n.endswith(".json") and now - os.path.getmtime(p) > KEEP_S:
                    os.unlink(p)
            except OSError:
                pass


# ── formatting (as scripts/statusline.py) ──────────────────────────────────────
def fmt_k(n):
    try:
        n = int(n)
    except Exception:
        return str(n)
    if n >= 1_000_000:
        return f"{n/1_000_000:.1f}m"
    if n >= 10_000:
        return f"{n/1_000:.1f}k"
    return f"{n:,}"


def pct_color(pct, yellow_at=50, red_at=80):
    if pct is None:
        return LABEL
    try:
        p = float(pct)
    except Exception:
        return LABEL
    return GREEN if p < yellow_at else YELLOW if p < red_at else RED


def to_epoch(v):
    if v in (None, ""):
        return None
    try:
        return int(float(v))
    except Exception:
        pass
    try:
        return int(datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp())
    except Exception:
        return None


def fmt_reset(epoch):
    epoch = to_epoch(epoch)
    if not epoch:
        return ""
    dt = datetime.fromtimestamp(epoch)
    d = epoch - int(time.time())
    hm = dt.strftime("%H:%M")
    if 0 <= d < 12 * 3600:
        return hm
    if d >= 7 * 86400:
        return f"{d // 86400}d"
    return f"{dt.strftime('%a')} {hm}"


def countdown(epoch):
    d = (to_epoch(epoch) or 0) - int(time.time())
    if d <= 0:
        return ""
    h, m = divmod(d // 60, 60)
    return "↻%dh%02dm" % (h, m) if h else "↻%dm" % m


def effort_color(level):
    return {"LOW": BLUE, "MEDIUM": YELLOW, "HIGH": ORANGE, "XHIGH": RED, "MAX": RED}.get((level or "").upper(), LABEL)


def shorten_home(path):
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path == home or path.startswith(home + "/") else path


def git_branch(cwd):
    d = os.path.abspath(cwd or ".")
    while True:
        g = os.path.join(d, ".git")
        try:
            if os.path.isfile(os.path.join(g, "HEAD")):
                line = open(os.path.join(g, "HEAD")).read().strip()
            elif os.path.isfile(g):
                gitdir = open(g).read().strip().split("gitdir: ", 1)[-1]
                line = open(os.path.join(gitdir, "HEAD")).read().strip()
            else:
                line = None
        except Exception:
            return None
        if line is not None:
            return line[len("ref: refs/heads/"):] if line.startswith("ref: refs/heads/") else line[:7]
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


ANSI_RE = re.compile(r"\x1b\[[0-9;:?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
WIDE_U16 = ((0x2630, 0x2637), (0x268A, 0x268F), (0x4DC0, 0x4DFF))


def cells(text):
    n = 0
    for ch in ANSI_RE.sub("", text):
        o = ord(ch)
        if o < 0x20 or 0x7F <= o < 0xA0 or unicodedata.category(ch) in ("Mn", "Me", "Cf"):
            continue
        n += 2 if unicodedata.east_asian_width(ch) in ("W", "F") or any(a <= o <= b for a, b in WIDE_U16) else 1
    return n


def bar(pct, col, n=5):
    try:
        k = max(0, min(n, int(round(float(pct) / 100.0 * n))))
    except Exception:
        return DIM + "□" * n + RESET
    return col + "■" * k + DIM + "□" * (n - k) + RESET


def history(key, pct):
    try:
        hist = json.load(open(HIST))
    except Exception:
        hist = {}
    pts = [x for x in hist.get(key, []) if isinstance(x, list) and len(x) == 2][-8:]
    now = int(time.time())
    if pct is not None and (not pts or now - int(pts[-1][0]) >= 300):
        try:
            pts = (pts + [[now, float(pct)]])[-8:]
            hist[key] = pts
            tmp = HIST + ".%d" % os.getpid()
            with open(tmp, "w") as f:
                json.dump(hist, f)
            os.replace(tmp, HIST)
        except Exception:
            pass
    if len(pts) < 2:
        return ""
    return "".join(BLOCKS[max(0, min(7, int(float(v) / 100.0 * 7.999)))] for _, v in pts)


def row_cells(row):
    return sum(cells(s) for s in row) + SEP_CELLS * max(0, len(row) - 1)


def layout(groups, budget, max_rows=3):
    groups = [[s for s in g if s] for g in groups]
    if len(groups) <= max_rows and all(row_cells(g) <= budget for g in groups):
        return [g for g in groups if g]
    rows, cur, cur_w = [], [], 0
    for seg in (s for g in groups for s in g):
        w = cells(seg)
        if w > budget:
            continue
        if cur and cur_w + SEP_CELLS + w > budget:
            rows.append(cur)
            cur, cur_w = [], 0
            if len(rows) == max_rows:
                return rows
        cur.append(seg)
        cur_w += (SEP_CELLS if len(cur) > 1 else 0) + w
    if cur:
        rows.append(cur)
    return rows[:max_rows]


# ── quota: agy's buckets → the 5H / 7D meters ──────────────────────────────────
def bucket_kind(bid):
    b = str(bid).lower()
    if "week" in b or "7d" in b or "seven" in b:
        return "7D"
    if "5h" in b or "five" in b or "hour" in b:
        return "5H"
    return None


def meters_from_quota(quota):
    """{'5H': (used %, reset), '7D': (…)} from the tightest bucket of each kind, plus [(id, used %, reset)] for
    buckets whose kind the id does not say."""
    best, other = {}, []
    for bid, b in (quota or {}).items() if isinstance(quota, dict) else []:
        if not isinstance(b, dict) or b.get("disabled"):
            continue
        rf = b.get("remaining_fraction")
        used = round((1 - float(rf)) * 100, 1) if isinstance(rf, (int, float)) else None
        reset = b.get("reset_time") or (int(time.time()) + int(b["reset_in_seconds"])
                                         if isinstance(b.get("reset_in_seconds"), (int, float)) else None)
        k = bucket_kind(bid)
        if k is None:
            other.append((str(bid), used, reset))
        elif used is not None and (k not in best or used > best[k][0]):
            best[k] = (used, reset)
    return best, other


def main():
    try:
        data = json.load(sys.stdin)
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    now = time.time()
    try:
        write_state(data, now)
    except Exception:
        _log_error()
    SEP = DIM + " · " + RESET

    ctx = data.get("context_window") or {}
    used_pct = ctx.get("used_percentage")
    total_in, total_out = ctx.get("total_input_tokens") or 0, ctx.get("total_output_tokens") or 0
    cu = ctx.get("current_usage") or {}
    cu_in, cu_out = cu.get("input_tokens") or 0, cu.get("output_tokens") or 0
    cu_cc, cu_cr = cu.get("cache_creation_input_tokens") or 0, cu.get("cache_read_input_tokens") or 0
    best, other = meters_from_quota(data.get("quota"))
    five, seven = best.get("5H", (None, None)), best.get("7D", (None, None))
    model = data.get("model") if isinstance(data.get("model"), dict) else {}
    model_name = model.get("display_name") or model.get("id") or "?"
    effort = str(model.get("effort") or "").upper()
    cost = (data.get("cost") or {}).get("total_usd")
    cwd_raw = (data.get("workspace") or {}).get("current_dir") or data.get("cwd") or os.getcwd()
    try:
        cols = int(data.get("terminal_width") or os.environ.get("COLUMNS") or 80)
    except (TypeError, ValueError):
        cols = 80
    budget = max(20, cols - RESERVE)
    wide = cols >= 120

    meters = [("CTX", used_pct, None, 60, 70), ("5H", five[0], five[1], 50, 80), ("7D", seven[0], seven[1], 50, 80)]

    def heat(m):
        try:
            return float(m[1]) - m[4]
        except Exception:
            return -999
    hot = max(meters, key=heat)[0]

    def gauge(label, pct, reset, yellow_at, red_at, icon=None):
        col = pct_color(pct, yellow_at, red_at)
        txt = "?" if pct is None else f"{int(round(float(pct)))}%"
        body = (icon or ICON.get(label, "")) + " " + label + " " + bar(pct, col) + " " + BOLD + txt + RESET
        when = countdown(reset) if (label == hot and reset) else (fmt_reset(reset) if wide else "")
        if when:
            body += " " + when
        if col == GREEN:
            return DIM + "[" + body.replace(BOLD, "").replace(RESET, RESET + DIM) + "]" + RESET
        return DIM + "[" + RESET + col + body.replace(RESET, RESET + col) + RESET + DIM + "]" + RESET

    def bracket(inner):
        return DIM + "[" + RESET + inner + DIM + "]" + RESET

    def delta(n):
        return "" if not n else " " + DELTA + f"+{fmt_k(n)}" + RESET

    limits = [gauge(*m) for m in meters] + [gauge(bid, used, reset, 50, 80, "◇") for bid, used, reset in other[:2]]
    spark = history("five_hour", five[0])
    if spark:
        limits.append(DIM + spark + RESET)
    tokens = [bracket(LABEL + "IN " + RESET + fmt_k(total_in) + delta(cu_in)),
              bracket(LABEL + "OUT " + RESET + RED + fmt_k(total_out) + RESET + delta(cu_out)),
              bracket(LABEL + "CACHE " + RESET + ((YELLOW + "+" + fmt_k(cu_cc) + RESET + DIM + " / " + RESET) if cu_cc else "")
                      + GREEN + fmt_k(cu_cr) + RESET)]
    config = [CYAN + model_name + RESET]
    if effort:
        config.append(BOLD + effort_color(effort) + effort + RESET)
    if cost:
        try:
            config.append(LABEL + ICON["cost"] + "%.2f" % float(cost) + RESET)
        except Exception:
            pass
    col, word = AGENT.get(data.get("agent_state"), (MAGENTA, str(data.get("agent_state") or "?")))
    state = col + word + RESET
    if data.get("tool_confirmation_pending"):
        state += " " + RED + BOLD + "⚠ confirm" + RESET
    if data.get("pending_input_count"):
        state += " " + YELLOW + "%d queued" % int(data["pending_input_count"]) + RESET
    if data.get("cycle_mode"):
        state += " " + LABEL + str(data["cycle_mode"]) + RESET
    config.append(state)
    ident = "%s@%s" % (os.environ.get("USER") or os.environ.get("LOGNAME") or "?", socket.gethostname().split(".")[0])
    slot = os.environ.get("CLANKER_SLOT")
    if slot:
        ident += DIM + "·" + RESET + GREEN + slot
    branch = git_branch(cwd_raw)
    where = [GREEN + ident + RESET, PINK + shorten_home(cwd_raw) + RESET]
    if branch:
        where.append(YELLOW + ICON["branch"] + " " + branch + RESET)
    acct = " ".join(x for x in (data.get("plan_tier"), data.get("email")) if x)
    if acct:
        where.append(LABEL + acct + RESET)

    for r in layout([limits, tokens + config, where], budget):
        print(SEP.join(r))


def _log_error():
    try:
        import traceback
        os.makedirs(STATE_DIR, exist_ok=True)
        if os.path.exists(ERR_LOG) and os.path.getsize(ERR_LOG) > 256 * 1024:
            os.replace(ERR_LOG, ERR_LOG + ".1")
        with open(ERR_LOG, "a") as f:
            f.write(time.strftime("%Y-%m-%dT%H:%M:%SZ ", time.gmtime()) + traceback.format_exc() + "\n")
    except Exception:
        pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        _log_error()
        print("agy statusline error (see ~/.cache/agy-statusline.err)")
