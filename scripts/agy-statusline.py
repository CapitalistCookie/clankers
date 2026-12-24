#!/usr/bin/env python3
"""Antigravity CLI (agy) status line, mirroring clanker's Claude Code status line (scripts/statusline.py).

Installed on a remote agy host as agy's own statusLine command (`clanker sync --host <name> --apply`):
  ~/.gemini/antigravity-cli/settings.json  →  "statusLine": {"type": "command", "command": "~/.gemini/antigravity-cli/clanker-statusline.py"}
Self-contained (standard library only, no clanker code on the host). agy runs it with `sh -c` on every agent-state
change, at most every 300 ms, and stops a run after 5 s; its stdout is the status line
(antigravity.google/docs/cli/statusline).

Rows, same order and colours as Claude's: LIMITS [CTX] [5H] [7D] + 5-hour sparkline · TOKENS [IN] [OUT] [CACHE] ·
CONFIG model · effort · cost · cycle_mode · agent state · WHERE user@host·slot · cwd · branch · plan · email.
Each row degrades strictly within itself so segments never jump across rows on state changes.
5H / 7D are the tightest of agy's quota buckets of that kind, as percent USED (1 - remaining_fraction), so the
meters read like Claude's. Colours use the terminal's ANSI 16 (gruvbox-material through the terminal, rule 21) plus
perceptual xterm-256 index 173 for orange (#e78a4e from palette.json).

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
PINK, MAGENTA, ORANGE = "\033[95m", "\033[35m", "\033[38;5;173m"
LABEL = DELTA = "\033[90m"
EFFORT_SUFFIX_RE = re.compile(r"\s*\((low|medium|high|xhigh|max)\)\s*$", re.I)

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


def _agy_pid():
    """The agy that runs this script: its shell between them is another one each time."""
    pid = os.getppid()
    try:
        while pid > 1:
            with open(f"/proc/{pid}/stat") as f:
                head, _, rest = f.read().rpartition(")")
            if head.partition("(")[2] == "agy":
                return pid
            pid = int(rest.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return os.getppid()


def quota_time(path, data, now):
    """{quota_at, quota_sig[, last_quota]}: when this session's quota was news. agy runs the statusline
    for a resize as well, with the quota it heard long ago. News is another quota, or more output
    tokens (an answer). The first run of a session cannot tell: no quota_at. A payload without quota
    keeps the last one."""
    try:
        with open(path) as f:
            old = json.load(f)
    except (OSError, ValueError):
        old = {}
    was = old.get("state") if isinstance(old, dict) and isinstance(old.get("state"), dict) else {}
    if not was or (data.get("email") and was.get("email") and data["email"] != was["email"]):
        old = {}
    quota = data.get("quota")
    if not isinstance(quota, dict):
        last = was.get("quota") if old and isinstance(was.get("quota"), dict) else old.get("last_quota")
        return {k: v for k, v in (("quota_at", old.get("quota_at")), ("quota_sig", old.get("quota_sig")),
                                  ("last_quota", last)) if v}
    out = (data.get("context_window") or {}).get("total_output_tokens") or 0
    sig = [data.get("conversation_id"), out, sorted(
        [str(k), b.get("remaining_fraction"), b.get("remaining_amount"), b.get("reset_time")]
        for k, b in quota.items() if isinstance(b, dict))]
    before = old.get("quota_sig")
    if before == sig:
        at = old.get("quota_at")
    elif not before:
        at = None
    else:                                 # a new conversation in the same pane shows the quota it had
        at = now if sig[2] != before[2] or (sig[0] == before[0] and out > before[1]) else old.get("quota_at")
    return {"quota_sig": sig, **({"quota_at": at} if at else {})}


def write_state(data, now):
    pane = os.environ.get("TMUX_PANE") or ""
    key = pane.lstrip("%") if pane.startswith("%") and pane[1:].isdigit() else f"pid-{_agy_pid()}"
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
    rec.update(quota_time(path, data, now))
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
                if not os.path.isabs(gitdir):
                    gitdir = os.path.join(d, gitdir)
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


def first_fit(candidates, budget):
    """Pick the first candidate segment list for a single row that fits budget.
    Never flattens across rows so semantic rows stay visually static."""
    chosen = []
    for row in candidates:
        row = [s for s in row if s]
        chosen = row
        if row_cells(row) <= budget:
            return row
    out, w = [], 0
    for seg in chosen:
        sw = cells(seg)
        need = sw + (SEP_CELLS if out else 0)
        if out and w + need > budget:
            break
        out.append(seg)
        w += need
    return out


def truncate_cwd(path, max_cells):
    if cells(path) <= max_cells:
        return path
    if max_cells <= 2:
        return "…"
    parts = [p for p in path.split("/") if p]
    if not parts:
        return path[:max_cells - 1] + "…"
    kept = [parts[-1]]
    for part in reversed(parts[:-1]):
        cand = "…/" + "/".join([part] + kept)
        if cells(cand) <= max_cells:
            kept.insert(0, part)
        else:
            break
    out = "…/" + "/".join(kept)
    if cells(out) > max_cells:
        out = "…" + parts[-1][-(max_cells - 1):]
    return out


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
    m_eff = EFFORT_SUFFIX_RE.search(model_name)
    if m_eff and (not effort or m_eff.group(1).upper() == effort):
        effort = effort or m_eff.group(1).upper()
        model_name = model_name[:m_eff.start()].rstrip()
    cost = (data.get("cost") or {}).get("total_usd")
    cwd_raw = (data.get("workspace") or {}).get("current_dir") or data.get("cwd") or os.getcwd()
    try:
        cols = int(data.get("terminal_width") or os.environ.get("COLUMNS") or 80)
    except (TypeError, ValueError):
        cols = 80
    budget = max(20, cols - RESERVE)

    meters = [("CTX", used_pct, None, 60, 70), ("5H", five[0], five[1], 50, 80), ("7D", seven[0], seven[1], 50, 80)]

    def heat(m):
        try:
            return float(m[1]) - m[4]
        except Exception:
            return -999
    resettable = [m for m in meters if m[2]]
    hot = max(resettable, key=heat)[0] if resettable else None

    def gauge(label, pct, reset, yellow_at, red_at, icon=None, bar_n=5, show_when="none"):
        col = pct_color(pct, yellow_at, red_at)
        p_val = None
        if pct is not None:
            try:
                p_val = float(pct)
            except Exception:
                p_val = None
        txt = " ?" if p_val is None else f"{int(round(p_val)):2d}%"
        glyph = (icon or ICON.get(label, "")) + " " + label + " "
        when = ""
        if reset:
            if show_when == "countdown":
                when = countdown(reset)
            elif show_when == "reset":
                when = fmt_reset(reset)
        tail = (" " + when) if when else ""
        if p_val is None:
            return DIM + "[" + LABEL + glyph + "□" * bar_n + " " + txt + tail + RESET + DIM + "]" + RESET
        k = max(0, min(bar_n, int(round(p_val / 100.0 * bar_n))))
        if col == GREEN:
            return (DIM + "[" + glyph + GREEN + "■" * k + RESET + DIM + "□" * (bar_n - k)
                    + " " + txt + tail + "]" + RESET)
        return (DIM + "[" + RESET + col + glyph + "■" * k + DIM + "□" * (bar_n - k)
                + RESET + col + " " + BOLD + txt + RESET + col + tail + RESET + DIM + "]" + RESET)

    def bracket(inner):
        return DIM + "[" + RESET + inner + DIM + "]" + RESET

    def delta(n):
        return "" if not n else " " + DELTA + f"+{fmt_k(n)}" + RESET

    spark = history("five_hour", five[0])

    def build_limits(bar_n=5, show_non_hot=True, show_other=True, show_spark=True, show_hot=True):
        segs = []
        for label, pct, reset, y_at, r_at in meters:
            if label == hot and reset and show_hot:
                sw = "countdown"
            elif reset and show_non_hot:
                sw = "reset"
            else:
                sw = "none"
            segs.append(gauge(label, pct, reset, y_at, r_at, bar_n=bar_n, show_when=sw))
        if show_other:
            for bid, used, reset in other[:2]:
                segs.append(gauge(bid, used, reset, 50, 80, icon="◇", bar_n=bar_n,
                                  show_when="reset" if show_non_hot else "none"))
        if show_spark and spark:
            segs.append(DIM + spark + RESET)
        return segs

    row1 = first_fit([
        build_limits(5, True, True, True, True),
        build_limits(5, False, True, True, True),
        build_limits(5, False, False, True, True),
        build_limits(5, False, False, False, True),
        build_limits(3, False, False, False, True),
        build_limits(3, False, False, False, False),
    ], budget)

    def build_tokens(with_delta=True, with_cc=True, with_cache=True):
        d_in = delta(cu_in) if with_delta else ""
        d_out = delta(cu_out) if with_delta else ""
        segs = [
            bracket(LABEL + "IN " + RESET + fmt_k(total_in) + d_in),
            bracket(LABEL + "OUT " + RESET + RED + fmt_k(total_out) + RESET + d_out),
        ]
        if with_cache:
            cc = (YELLOW + "+" + fmt_k(cu_cc) + RESET + DIM + " / " + RESET) if (with_cc and cu_cc) else ""
            segs.append(bracket(LABEL + "CACHE " + RESET + cc + GREEN + fmt_k(cu_cr) + RESET))
        return segs

    def build_config(with_mode=True, with_cost=True):
        segs = [CYAN + model_name + RESET]
        if effort:
            segs.append(BOLD + effort_color(effort) + effort + RESET)
        if with_cost and cost:
            try:
                segs.append(LABEL + ICON["cost"] + "%.2f" % float(cost) + RESET)
            except Exception:
                pass
        if with_mode and data.get("cycle_mode"):
            segs.append(LABEL + str(data["cycle_mode"]) + RESET)
        col, word = AGENT.get(data.get("agent_state"), (MAGENTA, str(data.get("agent_state") or "?")))
        state = col + word + RESET
        if data.get("tool_confirmation_pending"):
            state += " " + RED + BOLD + "⚠ confirm" + RESET
        if data.get("pending_input_count"):
            state += " " + YELLOW + "%d queued" % int(data["pending_input_count"]) + RESET
        subs = data.get("subagents")
        if isinstance(subs, list) and subs:
            state += " " + BLUE + "%d sub" % len(subs) + RESET
        segs.append(state)
        return segs

    row2 = first_fit([
        build_tokens(True, True, True) + build_config(True, True),
        build_tokens(False, True, True) + build_config(True, True),
        build_tokens(False, False, True) + build_config(True, True),
        build_tokens(False, False, True) + build_config(False, True),
        build_tokens(False, False, False) + build_config(False, True),
        build_config(False, False),
    ], budget)

    ident = "%s@%s" % (os.environ.get("USER") or os.environ.get("LOGNAME") or "?", socket.gethostname().split(".")[0])
    slot = os.environ.get("CLANKER_SLOT")
    if slot:
        ident += DIM + "·" + RESET + GREEN + slot
    branch = git_branch(cwd_raw)
    cwd_short = shorten_home(cwd_raw)
    plan = data.get("plan_tier") or ""
    email = data.get("email") or ""
    acct_full = " ".join(x for x in (plan, email) if x)

    def build_where(cwd_text, acct_text):
        segs = [GREEN + ident + RESET, PINK + cwd_text + RESET]
        if branch:
            segs.append(YELLOW + ICON["branch"] + " " + branch + RESET)
        if acct_text:
            segs.append(LABEL + acct_text + RESET)
        return segs

    where_cands = []
    if cols >= 140 and acct_full:
        where_cands.append(build_where(cwd_short, acct_full))
    if plan:
        where_cands.append(build_where(cwd_short, plan))
    where_cands.append(build_where(cwd_short, ""))
    base_segs = [GREEN + ident + RESET] + ([YELLOW + ICON["branch"] + " " + branch + RESET] if branch else [])
    cwd_budget = max(8, budget - row_cells(base_segs) - SEP_CELLS)
    where_cands.append(build_where(truncate_cwd(cwd_short, cwd_budget), ""))
    row3 = first_fit(where_cands, budget)

    for r in (row1, row2, row3):
        if r:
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
