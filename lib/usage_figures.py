"""Usage limits of every account: which figure is the newest, and is it still true.

Sources of a Claude account (docs/SESSION-ACCOUNTS.md 4b), best first:
  live      a running session's own `rate_limits`, given to its statusline after each answer
            (scripts/statusline.py -> <limits dir>/<slot>.json). Seconds old, costs nothing.
  endpoint  the plan-usage endpoint, at most one GET in 300 s for each account
            (scripts/statusline-usage-refresh.py -> <usage dir>/usage.json). Every window, also
            the per-model ones.
  claude    what Claude Code keeps of the same answer in its own state file.
  the rest  what the accounts command knows (a probe, another project's mirror).
and of an agy login: `live` (the statusline payload of its sessions) and `agy usage`.

Rules:
- `windows_in` is the ONE place that knows the field names of Claude Code and agy.
- A window takes the newest reading of its own; a source that does not name it erases nothing.
- A reading belongs to the login that made it, never to the slot: another account uuid in the
  same slot drops it, and two slots with one login (the same uuid) share their readings.
- A window whose reset time has passed is 0 % and its next reset is not known.
- A reading older than OLD_S is no figure: `used` is None, `last` says what it was.
- A reading from the future (a wrong clock) and a half-written file count as absent.
"""
import json
import math
import os
import re
import time
from datetime import datetime, timezone

OLD_S = 45 * 60              # s: an older figure is "not known since" (claude-acct's stale_minutes)
SKEW_S = 120                 # s: a reading this far in the future comes from a wrong clock
GONE_S = 7 * 86400           # s after its reset, a window that no source names any more is dropped
HORIZON_S = 40 * 86400       # s: a reset further away than this is not believed

_KNOWN = {"session": "five_hour", "five_hour": "five_hour", "weekly_all": "seven_day", "seven_day": "seven_day"}
_USED = (("used_percentage", 100), ("percent_precise", 100), ("utilization_precise", 100),
         ("percent", 100), ("utilization", 100))


# ─── what Claude Code and agy send ─────────────────────────────────────────

def number(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def epoch(v):
    """Epoch seconds of a number (s or ms) or an ISO time, else None."""
    n = number(v)
    if n is not None:
        return n / 1000 if n > 1e11 else n
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    except ValueError:
        return None


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if t is not None else None


def _kind(text):
    t = str(text or "").lower()
    if "week" in t or "7d" in t or "seven" in t:
        return "seven_day"
    if "5h" in t or "five" in t or "session" in t:
        return "five_hour"
    return None


def _label(wid):
    s = re.sub(r"five[_-]hour", "5h", re.sub(r"seven[_-]day|weekly", "7d", wid))
    return re.sub(r"[_\s-]+", " ", s).strip()


def windows_in(raw):
    """Every limit window in a payload: Claude's `rate_limits`, the usage endpoint's answer
    (`limits` list, else one object for each window), agy's `quota`, `agy usage --json`.
    {id: {id, label, kind, used (0..1, None = does not apply now), resets_at (epoch)}}.
    An unknown window is kept under its own name. {} when nothing here can be read."""
    if not isinstance(raw, dict):
        return {}
    data = (raw.get("command") or {}).get("data") if isinstance(raw.get("command"), dict) else None
    items = []
    if isinstance(data, dict) and isinstance(data.get("groups"), list):
        for g in data["groups"]:
            for b in (g.get("buckets") if isinstance(g, dict) else None) or []:
                if isinstance(b, dict) and b.get("id"):
                    items.append((str(b["id"]), None, b))
    elif isinstance(raw.get("limits"), list):
        for it in raw["limits"]:
            if isinstance(it, dict) and it.get("kind"):
                scope = it.get("scope") if isinstance(it.get("scope"), dict) else {}
                model = scope.get("model") if isinstance(scope.get("model"), dict) else {}
                name = model.get("display_name") or model.get("id") or it.get("scope_key")
                items.append((str(it["kind"]), str(name) if name else None, it))
    else:
        items = [(str(k), None, v) for k, v in raw.items() if isinstance(v, dict)
                 and ("resets_at" in v or "reset_time" in v or "remaining_fraction" in v)]
    out = {}
    for key, name, it in items:
        used = next((number(it[f]) / d for f, d in _USED if number(it.get(f)) is not None), None)
        if used is None and number(it.get("remaining_fraction")) is not None:
            used = 1 - number(it["remaining_fraction"])
        if used is None:
            continue
        kind = _KNOWN.get(key) or _kind(it.get("window")) or _kind(key)
        wid, label = _KNOWN.get(key, key), None
        if name:
            slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
            wid, label = f"{kind or key}_{slug}", f"{name} {_label(kind or key)}"
        out[wid] = {"id": wid, "label": label or _label(wid), "kind": kind,
                    "used": None if it.get("disabled") else round(max(0.0, used), 4),
                    "resets_at": epoch(it.get("resets_at") if "resets_at" in it else it.get("reset_time"))}
    return out


def report(source, at, windows, covers=()):
    """One reading of one source. `covers`: the windows whose absence means something
    ("all", or a set of ids)."""
    return {"source": source, "at": at, "windows": windows, "covers": covers}


# ─── the newest reading of every window ────────────────────────────────────

def merge(reports, now=None):
    """The windows of one login, newest reading each, as the pages show them:
    [{id, label, kind, used, last, resets_at, at, age_s, source, state}] with state
      ok       the figure is current (age_s says how old)
      rolled   the window's reset time has passed since the reading: 0 %
      old      the reading is older than OLD_S: used None, `last` = what it was
      none     the account has no such window now (or it does not apply)."""
    now = now or time.time()
    good = [dict(r, at=min(r["at"], now)) for r in reports
            if r and r["windows"] and number(r["at"]) and 0 < r["at"] <= now + SKEW_S]
    out = []
    for wid in {w for r in good for w in r["windows"]}:
        r = max((r for r in good if wid in r["windows"]), key=lambda r: r["at"])
        w = r["windows"][wid]
        reset = w["resets_at"] if w["resets_at"] and w["resets_at"] < now + HORIZON_S else None
        without = any(o["at"] > r["at"] and (o["covers"] == "all" or wid in o["covers"])
                      and wid not in o["windows"] for o in good)
        passed = reset is not None and reset <= now
        if passed and now - reset > GONE_S and (without or wid not in ("five_hour", "seven_day")):
            continue
        used = w["used"]
        if used is None or (without and not passed):
            state, used, reset = "none", None, None
        elif passed:
            state, used, reset = "rolled", 0.0, None
        elif now - r["at"] > OLD_S:
            state, used = "old", None
        else:
            state = "ok"
        out.append({"id": wid, "label": w["label"], "kind": w["kind"], "used": used, "last": w["used"],
                    "resets_at": iso(reset), "rolled_at": iso(w["resets_at"]) if state == "rolled" else None,
                    "at": iso(r["at"]), "age_s": int(now - r["at"]), "source": r["source"], "state": state})
    order = {"five_hour": 0, "seven_day": 1}
    return sorted(out, key=lambda w: (w["id"] not in order, order.get(w["kind"], 2), w["id"]))


def tightest(windows, kind):
    """The window of a kind with the most used (agy has one for each model group)."""
    ws = [w for w in windows if w["kind"] == kind and w["used"] is not None]
    return max(ws, key=lambda w: w["used"]) if ws else None


def fields(windows, main=lambda ws, k: next((w for w in ws if w["id"] == k), None)):
    """The slot fields that every view reads, from merged windows."""
    five, seven = main(windows, "five_hour"), main(windows, "seven_day")
    seen = [w for w in windows if w["state"] != "none"]
    lead = min((w for w in (five, seven) if w and w in seen), key=lambda w: w["age_s"], default=None) \
        or min(seen, key=lambda w: w["age_s"], default=None)
    return {"windows": windows,
            "five_hour": five and five["used"], "seven_day": seven and seven["used"],
            "resets_at": {"five_hour": five and five["resets_at"], "seven_day": seven and seven["resets_at"]},
            "figure_at": lead and lead["at"], "figure_source": lead and lead["source"],
            "stale": bool(seen) and all(w["state"] == "old" for w in seen)}


def with_sessions(row, sessions, main=None, now=None):
    """A row for a view that knows how many sessions run on the account. "Reset, so 0 %" holds
    for an account that nobody uses; with sessions on it and no reading since the reset it is a guess."""
    now = now or time.time()
    ws = row.get("windows")
    guess = [w for w in ws or () if w["state"] == "rolled" and sessions
             and now - epoch(w["rolled_at"]) > OLD_S]
    if guess:
        ws = [dict(w, state="old", used=None) if w in guess else w for w in ws]
        row = dict(row, **(fields(ws, main) if main else fields(ws)))
    return dict(row, sessions=sessions)


# ─── the files of a Claude account ─────────────────────────────────────────

def usage_dir():
    return os.environ.get("CLANKER_USAGE_DIR") or os.path.expanduser("~/.cache/clanker")


def limits_path(slot_id):
    return os.path.join(os.environ.get("CLANKER_LIMITS_DIR") or os.path.join(usage_dir(), "limits"), f"{slot_id}.json")


def cache_dir(slot):
    """Where the refresher keeps this account's answer (the same rule as its cache_dir())."""
    if slot.get("home"):
        return usage_dir()
    try:
        from _sha2 import sha256         # hashlib loads all of OpenSSL (3 ms) for the same digest
    except ImportError:
        from hashlib import sha256
    return os.path.join(usage_dir(), "cfg-" + sha256(str(slot.get("real")).encode()).hexdigest()[:10])


def read_json(path):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _top_keys(path, keys):
    """Those keys of Claude Code's state file: 400 KB of JSON, indented by two. There a line
    that starts with two spaces and a quote is a key of the top level (a string holds no line
    break), so only the wanted values are parsed. A file in another form is read whole.
    {} when it cannot be read or is half-written."""
    try:
        with open(path) as f:
            text = f.read()
        if not (text.startswith('{\n  "') and text.rstrip().endswith("\n}")):
            raise ValueError
        out = dict.fromkeys(keys)
        for k in keys:
            line = f'\n  "{k}": '
            at = text.rfind(line)
            if at >= 0:
                out[k] = json.JSONDecoder().raw_decode(text, at + len(line))[0]
        return out
    except (OSError, ValueError):
        return read_json(path)


_state_files = {}       # path -> (mtime_ns, uuid, cached answer): 400 KB, rewritten often, two fields needed
STATE_FRESH_NS = 10**9  # a file written so shortly before a read can change again with the same time (its clock has steps of ms)


def _claude_state(slot):
    """(account uuid, {at, windows}) from Claude Code's own state file of this slot."""
    p = slot["real"] + ".json" if slot.get("home") else os.path.join(str(slot.get("real")), ".claude.json")
    try:
        m = os.stat(p).st_mtime_ns
    except OSError:
        return None, None
    hit = _state_files.get(p)
    if not hit or hit[0] != m:
        d = _top_keys(p, ("oauthAccount", "cachedUsageUtilization"))
        if not d and hit:
            return hit[1], hit[2]            # caught half-written: the last good read stands
        uuid = (d.get("oauthAccount") or {}).get("accountUuid")
        c = d.get("cachedUsageUtilization") or {}
        got = None
        if c and (not uuid or c.get("accountUuid") == uuid):
            got = {"at": epoch(c.get("fetchedAtMs")), "windows": windows_in(c.get("utilization"))}
        hit = _state_files[p] = (m if time.time_ns() - m > STATE_FRESH_NS else None, uuid, got)
    return hit[1], hit[2]


def slot_reports(slot, login=None):
    """Every reading of one Claude account that this box holds, of its present login only.
    `login` (an account uuid): only the readings that name this login, for a second slot on it."""
    uuid, own = _claude_state(slot)
    if login and uuid != login:
        return []
    mine = lambda d: d.get("account") == login if login else not uuid or d.get("account") in (None, uuid)
    out = []
    push = read_json(limits_path(slot["id"])).get("report")
    if isinstance(push, dict) and mine(push):
        out.append(report("live", epoch(push.get("at")), windows_in(push.get("rate_limits")),
                          {"five_hour", "seven_day"}))
    ans = read_json(os.path.join(cache_dir(slot), "usage.json"))
    if ans.get("limits_at") and mine(ans):
        out.append(report("endpoint", epoch(ans["limits_at"]),
                          windows_in(ans if ans.get("limits") else ans.get("rate_limits")), "all"))
    if own:
        out.append(report("claude", own["at"], own["windows"], "all"))
    return out


def for_slot(slot, others=(), now=None):
    """The figure fields of an accounts slot: this box's own readings, those of `others` on the
    same login, and the one that the accounts command gave (its row is already in `slot`)."""
    reports, uuid = slot_reports(slot), _claude_state(slot)[0]
    for o in others if uuid else ():
        if o["id"] != slot["id"]:
            reports += slot_reports(o, login=uuid)
    src = slot.get("figure_source") or "accounts"
    if src == "mirror:clanker-statusline":           # the file that slot_reports reads itself
        src = "live"
    if slot.get("figure_at") and not (src == "live" and any(r["source"] == "live" for r in reports)):
        ws = {k: {"id": k, "label": _label(k), "kind": k, "used": number(slot.get(k)),
                  "resets_at": epoch((slot.get("resets_at") or {}).get(k))}
              for k in ("five_hour", "seven_day") if number(slot.get(k)) is not None}
        reports.append(report(src, epoch(slot["figure_at"]), ws))
    return fields(merge(reports, now))
