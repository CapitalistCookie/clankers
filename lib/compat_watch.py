"""5-surface passive CLI & notification compatibility validator + version canary.

Zero LLM tokens. Checks live runtime contracts across Claude Code (`cc`),
Antigravity CLI (`agy`), JSONL transcripts, `ntfy` transport, and `clanker sync`,
plus binary version/flag drift on upgrades (`docs/NOTIFY-V2-SPEC.md` §6).
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
from datetime import datetime, timezone

CC_STATUSES = ("idle", "busy", "shell", "waiting")
CC_REQUIRED_KEYS = ("sessionId", "cwd")

AGY_STATES = (
    "idle", "working", "tool_use", "reviewing",
    "initializing", "authenticating", "error", None, "",
)

CC_TRANSCRIPT_TYPES = frozenset({
    "user", "assistant", "system", "summary", "progress",
    "file-history-snapshot", "file-history-delta", "queue-operation", "attachment",
    "custom-title", "ai-title", "pr-link", "last-prompt", "agent-name", "agent-setting", "tag",
    "permission-mode", "mode", "result", "error", "hook", "hook_progress",
    "turn_duration", "stop_hook_summary", "context", "thinking",
    "tool_use", "tool_result",
    "api-request", "api-request-blob", "api-request-route", "api-request-shape",
    "atis-latch", "bridge-session", "call-started", "cost-state",
    "data-flow-incomplete", "data-flow-records", "derived-from",
    "history-suppression", "session-owner", "tools-used",
})

AGY_TRANSCRIPT_TYPES = frozenset({
    "USER_INPUT", "PLANNER_RESPONSE", "GENERIC", "CHECKPOINT",
    "TOOL_CALL", "TOOL_RESPONSE", "SYSTEM_MESSAGE", "EPHEMERAL_MESSAGE",
    "ERROR", "ERROR_MESSAGE", "MEMORY", "THOUGHT", "BROWSER_ACTION", "CODE_ACTION",
    "COMMAND_STATUS", "RUN_COMMAND", "READ_FILE", "WRITE_FILE",
    "EDIT_FILE", "SEARCH", "SUBAGENT", "TASK_BOUNDARY", "NOTIFY_USER",
})

VERSION_CHECK_INTERVAL_S = 1800  # 30 minutes
TRANSCRIPT_ACTIVE_WINDOW_S = 600  # 10 minutes
STATE_STALE_THRESHOLD_S = 1800  # 30 minutes
TAIL_BYTES = 65536


def _data_dir():
    return os.environ.get("CLANKER_DATA") or "/data/clanker"


def state_path():
    return os.path.join(_data_dir(), "compat_state.json")


def report_path():
    return os.path.join(_data_dir(), "compat", "latest-break.md")


def _iso_utc(ts=None):
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_ts(val):
    """Parse epoch seconds/ms or ISO-8601 timestamp into epoch seconds, or None."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        v = float(val)
        return v / 1000.0 if v > 1e11 else v
    if isinstance(val, str) and val.strip():
        s = val.strip()
        try:
            v = float(s)
            return v / 1000.0 if v > 1e11 else v
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _snippet(obj, limit=480):
    try:
        raw = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, sort_keys=True)
    except Exception:
        raw = repr(obj)
    raw = re.sub(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1<redacted>", raw)
    return raw if len(raw) <= limit else raw[:limit - 3] + "..."


def _atomic_write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _load_state():
    try:
        with open(state_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(st):
    _atomic_write(state_path(), json.dumps(st, indent=2, sort_keys=True) + "\n")


# ─── Surface 1: cc-registry ──────────────────────────────────────────────────

def check_cc_registry(records=None):
    """Surface 1: validate live Claude Code session registry records."""
    if records is None:
        try:
            import claude_registry
            records = claude_registry.read_all()
        except Exception as e:
            return {
                "surface": "cc-registry", "ok": False, "checked": 0,
                "failures": [{
                    "key": "read-error",
                    "reason": f"claude_registry.read_all() raised {type(e).__name__}: {e}",
                    "module": "lib/claude_registry.py",
                    "snippet": str(e)[:300],
                }],
            }
    records = list(records or [])
    failures = []
    for rec in records:
        if not isinstance(rec, dict):
            failures.append({
                "key": "non-dict-record",
                "reason": f"registry record is {type(rec).__name__}, expected dict",
                "module": "lib/claude_registry.py",
                "snippet": _snippet(rec),
            })
            continue
        missing = [k for k in CC_REQUIRED_KEYS if not rec.get(k)]
        if missing:
            failures.append({
                "key": f"missing-keys:{','.join(missing)}",
                "reason": f"registry record missing required key(s): {', '.join(missing)}",
                "module": "lib/claude_registry.py, lib/ccpings.py",
                "snippet": _snippet(rec),
            })
        st = rec.get("status")
        if st not in CC_STATUSES:
            failures.append({
                "key": f"unknown-status:{st!r}",
                "reason": f"unknown cc registry status {st!r} (expected one of {CC_STATUSES})",
                "module": "lib/claude_registry.py, lib/turnwatch.py",
                "snippet": _snippet(rec),
            })
    return {
        "surface": "cc-registry",
        "ok": not failures,
        "checked": len(records),
        "failures": failures,
    }


# ─── Surface 2: agy-state ────────────────────────────────────────────────────

def _unwrap_agy_entry(entry):
    """Unwrap agy-statusline / agy.read_all() wrapper `{pane, at, _mtime, state: {...}}`."""
    if not isinstance(entry, dict):
        return entry
    inner = entry.get("state")
    if isinstance(inner, dict) and not any(k in entry for k in ("agent_state", "conversation_id", "context_window")):
        unwrapped = dict(inner)
        if "_mtime" not in unwrapped:
            ts = entry.get("at") if entry.get("at") is not None else entry.get("_mtime")
            if ts is not None:
                unwrapped["_mtime"] = ts
        return unwrapped
    return entry


def _extract_agy_payloads(agy_reads):
    """Yield (source_label, payload_dict, payload_mtime_or_None) from agy reads."""
    for item in (agy_reads or ()):
        if not isinstance(item, dict):
            yield ("agy", item, None)
            continue
        if item.get("error") and "host" in item:
            continue
        host_name = (item.get("host") or {}).get("name") if isinstance(item.get("host"), dict) else None
        found_container = False
        for key in ("states", "agy_state", "payloads"):
            if key not in item:
                continue
            found_container = True
            container = item[key]
            if isinstance(container, dict):
                for subk, p in container.items():
                    yield (f"{host_name or 'agy'}:{subk}", _unwrap_agy_entry(p), None)
            elif isinstance(container, (list, tuple)):
                for p in container:
                    lbl = f"{host_name or 'agy'}:{p.get('pane')}" if isinstance(p, dict) and p.get("pane") else (host_name or "agy")
                    yield (lbl, _unwrap_agy_entry(p), None)
        if not found_container:
            unwrapped = _unwrap_agy_entry(item)
            if "host" in item and not any(k in unwrapped for k in ("agent_state", "conversation_id", "context_window")) if isinstance(unwrapped, dict) else False:
                continue
            yield (host_name or "agy", unwrapped, None)


def _read_local_agy_state_dir(d):
    out = []
    if not d or not os.path.isdir(d):
        return out
    for fn in sorted(os.listdir(d)):
        if not fn.endswith(".json"):
            continue
        p = os.path.join(d, fn)
        try:
            mtime = os.path.getmtime(p)
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and "_mtime" not in data:
                data = dict(data, _mtime=mtime)
            out.append(data)
        except (OSError, ValueError) as e:
            out.append({"_corrupt_file": fn, "_error": str(e)})
    return out


def check_agy_state(agy_reads=None):
    """Surface 2: validate Antigravity statusline state payloads."""
    if agy_reads is None:
        local_dir = os.environ.get("CLANKER_AGY_STATE_DIR", "").strip()
        if local_dir:
            agy_reads = _read_local_agy_state_dir(local_dir)
        else:
            try:
                import agy
                agy_reads = agy.read_all() if agy.hosts() else []
            except Exception as e:
                return {
                    "surface": "agy-state", "ok": False, "checked": 0,
                    "failures": [{
                        "key": "read-error",
                        "reason": f"agy.read_all() raised {type(e).__name__}: {e}",
                        "module": "lib/agy.py",
                        "snippet": str(e)[:300],
                    }],
                }

    failures = []
    checked = 0
    for label, p, _mt in _extract_agy_payloads(agy_reads):
        checked += 1
        if not isinstance(p, dict):
            failures.append({
                "key": "non-dict-payload",
                "reason": f"agy state payload ({label}) is {type(p).__name__}, expected dict",
                "module": "lib/agy.py, scripts/agy-statusline.py",
                "snippet": _snippet(p),
            })
            continue
        if p.get("_corrupt_file"):
            failures.append({
                "key": "corrupt-json",
                "reason": f"corrupt agy state JSON in {p['_corrupt_file']}: {p.get('_error')}",
                "module": "scripts/agy-statusline.py",
                "snippet": _snippet(p),
            })
            continue
        astate = p.get("agent_state")
        if astate not in AGY_STATES:
            failures.append({
                "key": f"unknown-agent_state:{astate!r}",
                "reason": f"unknown agy agent_state {astate!r} on {label}",
                "module": "lib/agy.py (STATE), lib/agypings.py",
                "snippet": _snippet(p),
            })
        cid = p.get("conversation_id")
        if astate in ("working", "tool_use", "reviewing") and not cid:
            failures.append({
                "key": "missing-conversation_id",
                "reason": f"active agy state {astate!r} on {label} missing conversation_id",
                "module": "scripts/agy-statusline.py, lib/agy.py",
                "snippet": _snippet(p),
            })
        if cid and astate not in ("initializing", "authenticating"):
            if "context_window" not in p or p.get("context_window") is None:
                failures.append({
                    "key": "missing-context_window",
                    "reason": f"active agy conversation {cid} on {label} missing context_window",
                    "module": "scripts/agy-statusline.py, lib/agy.py",
                    "snippet": _snippet(p),
                })
    return {
        "surface": "agy-state",
        "ok": not failures,
        "checked": checked,
        "failures": failures,
    }


# ─── Surface 3: transcript-schema ────────────────────────────────────────────

def _read_jsonl_tail(path, max_bytes=TAIL_BYTES, max_lines=50):
    """Return (lines_list, file_mtime) from a bounded tail read of `path`."""
    st = os.stat(path)
    size = st.st_size
    if size == 0:
        return [], st.st_mtime
    with open(path, "rb") as f:
        offset = max(0, size - max_bytes)
        f.seek(offset)
        raw = f.read()
    has_trailing_nl = raw.endswith(b"\n")
    text = raw.decode("utf-8", "replace")
    lines = text.splitlines()
    if offset > 0 and lines:
        lines = lines[1:]  # drop partial first line after mid-file seek
    if not has_trailing_nl and lines and (time.time() - st.st_mtime) < 2.0:
        lines = lines[:-1]  # writer actively flushing final line
    lines = [ln for ln in lines if ln.strip()]
    return lines[-max_lines:], st.st_mtime


def _cc_transcript_for_record(rec, claude_dir):
    tp = rec.get("transcript_path")
    if tp and os.path.isfile(tp):
        return tp
    sid = rec.get("sessionId")
    cwd = rec.get("cwd") or ""
    if not sid:
        return None
    projects_root = os.path.join(claude_dir, "projects")
    if cwd:
        slug = re.sub(r"[^A-Za-z0-9]", "-", cwd)
        cand = os.path.join(projects_root, slug, f"{sid}.jsonl")
        if os.path.isfile(cand):
            return cand
    if os.path.isdir(projects_root):
        try:
            for d in os.listdir(projects_root):
                cand = os.path.join(projects_root, d, f"{sid}.jsonl")
                if os.path.isfile(cand):
                    return cand
        except OSError:
            pass
    return None


def _state_timestamp(payload):
    if not isinstance(payload, dict):
        return None
    for k in ("updated_at", "updatedAt", "ts", "timestamp", "mtime", "_mtime"):
        t = _parse_ts(payload.get(k))
        if t is not None:
            return t
    sp = payload.get("_state_path") or payload.get("state_path")
    if sp and os.path.isfile(sp):
        try:
            return os.path.getmtime(sp)
        except OSError:
            return None
    return None


def check_transcript_schema(now=None, transcripts=None, cc_records=None, agy_reads=None, claude_dir=None):
    """Surface 3: bounded JSONL schema + type vocabulary + statusline liveness."""
    now = time.time() if now is None else float(now)
    claude_dir = claude_dir or os.environ.get("CLANKER_CLAUDE_DIR") or os.path.expanduser("~/.claude")

    samples = []  # [(kind, path, state_ts_or_None, label)]
    if transcripts is not None:
        for t in transcripts:
            if isinstance(t, dict):
                samples.append((
                    t.get("kind") or "cc",
                    t.get("path"),
                    _parse_ts(t.get("state_ts")) if "state_ts" in t else _state_timestamp(t),
                    t.get("label") or os.path.basename(str(t.get("path") or "?")),
                ))
            elif isinstance(t, (list, tuple)) and len(t) >= 2:
                st_ts = _parse_ts(t[2]) if len(t) >= 3 else None
                samples.append((t[0], t[1], st_ts, os.path.basename(str(t[1]))))
    else:
        cc_cands = []
        for rec in (cc_records or ()):
            if not isinstance(rec, dict):
                continue
            tp = _cc_transcript_for_record(rec, claude_dir)
            if tp and os.path.isfile(tp):
                try:
                    # Claude Code rewrites <pid>.json only on status transitions, so a continuously
                    # busy/shell session keeps its turn-start mtime while the transcript advances.
                    st_ts = None if rec.get("status") in ("busy", "shell") else _state_timestamp(rec)
                    cc_cands.append((os.path.getmtime(tp), tp, st_ts, rec.get("sessionId") or tp))
                except OSError:
                    pass
        for _mt, tp, st_ts, lbl in sorted(cc_cands, reverse=True)[:3]:
            samples.append(("cc", tp, st_ts, f"cc:{lbl}"))

        agy_cands = []
        for lbl, p, _mt in _extract_agy_payloads(agy_reads or ()):
            if not isinstance(p, dict):
                continue
            tp = p.get("transcript_path") or p.get("transcriptPath")
            if tp and os.path.isfile(tp):
                try:
                    agy_cands.append((os.path.getmtime(tp), tp, _state_timestamp(p), f"agy:{p.get('conversation_id') or lbl}"))
                except OSError:
                    pass
        for _mt, tp, st_ts, lbl in sorted(agy_cands, reverse=True)[:3]:
            samples.append(("agy", tp, st_ts, lbl))

    failures = []
    checked = 0
    for kind, path, state_ts, label in samples:
        if not path or not os.path.isfile(path):
            continue
        checked += 1
        try:
            lines, t_mtime = _read_jsonl_tail(path)
        except OSError as e:
            failures.append({
                "key": f"read-error:{kind}",
                "reason": f"cannot read {kind} transcript {label}: {e}",
                "module": "lib/turns.py, lib/agypings.py",
                "snippet": str(e)[:300],
            })
            continue

        allowed = AGY_TRANSCRIPT_TYPES if kind == "agy" else CC_TRANSCRIPT_TYPES
        turn_types = (
            frozenset({"USER_INPUT", "PLANNER_RESPONSE", "TOOL_CALL", "TOOL_RESPONSE", "ERROR_MESSAGE", "ERROR"})
            if kind == "agy"
            else frozenset({"user", "assistant", "system"})
        )
        mod = "lib/agy.py, lib/agypings.py" if kind == "agy" else "lib/turns.py, lib/ccpings.py"
        newest_turn_ts = None
        saw_turn_record = False
        for ln in lines:
            try:
                rec = json.loads(ln)
            except ValueError as e:
                failures.append({
                    "key": f"invalid-jsonl:{kind}",
                    "reason": f"unparseable JSONL line in {kind} transcript ({label}): {e}",
                    "module": mod,
                    "snippet": _snippet(ln),
                })
                break
            if not isinstance(rec, dict):
                failures.append({
                    "key": f"non-object-jsonl:{kind}",
                    "reason": f"{kind} transcript line ({label}) is {type(rec).__name__}, expected JSON object",
                    "module": mod,
                    "snippet": _snippet(ln),
                })
                break
            rtype = rec.get("type")
            if not rtype or (rtype not in allowed and not (kind == "agy" and str(rtype).startswith("CORTEX_STEP_TYPE_"))):
                failures.append({
                    "key": f"unknown-record-type:{kind}:{rtype!r}",
                    "reason": f"unrecognized {kind} transcript record type {rtype!r} in {label}",
                    "module": mod,
                    "snippet": _snippet(rec),
                })
                break
            if rtype in turn_types:
                saw_turn_record = True
                rts = _parse_ts(rec.get("timestamp") or rec.get("created_at") or rec.get("ts"))
                if rts is not None and (newest_turn_ts is None or rts > newest_turn_ts):
                    newest_turn_ts = rts

        if state_ts is not None and (newest_turn_ts is not None or saw_turn_record):
            eff_turn_ts = newest_turn_ts if newest_turn_ts is not None else t_mtime
            t_age = now - eff_turn_ts
            s_age = now - state_ts
            if 0 <= t_age <= TRANSCRIPT_ACTIVE_WINDOW_S and s_age > STATE_STALE_THRESHOLD_S:
                failures.append({
                    "key": f"stale-statusline:{kind}:{label}",
                    "reason": (
                        f"{kind} transcript ({label}) active ({int(t_age)}s ago <= 600s) "
                        f"while state payload is stale ({int(s_age)}s old > 1800s)"
                    ),
                    "module": "scripts/agy-statusline.py, lib/agypings.py" if kind == "agy" else "lib/claude_registry.py, lib/ccpings.py",
                    "snippet": f"turn_ts={_iso_utc(eff_turn_ts)}, transcript_mtime={_iso_utc(t_mtime)}, state_ts={_iso_utc(state_ts)}",
                })

    return {
        "surface": "transcript-schema",
        "ok": not failures,
        "checked": checked,
        "failures": failures,
    }


# ─── Surface 4: ntfy-transport ───────────────────────────────────────────────

def _default_http_get(url, headers, timeout=5):
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8", "replace")


def check_ntfy_transport(http_get=None):
    """Surface 4: verify ntfy /v1/health and /v1/config when topic is configured."""
    topic = (os.environ.get("CLANKER_NTFY_TOPIC") or os.environ.get("CLANKER_NTFY_OPS_TOPIC") or "").strip()
    if not topic:
        return {"surface": "ntfy-transport", "ok": True, "skipped": True, "failures": []}

    server = (os.environ.get("CLANKER_NTFY_SERVER") or "https://ntfy.sh").rstrip("/")
    import alerts
    token = alerts.ntfy_token()
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    getter = http_get or _default_http_get
    failures = []
    details = {}

    try:
        status, body = getter(f"{server}/v1/health", dict(headers), 5)
        data = json.loads(body) if body else {}
        if status != 200 or not isinstance(data, dict) or data.get("healthy") is not True:
            failures.append({
                "key": "ntfy-unhealthy",
                "reason": f"ntfy {server}/v1/health returned status={status}, healthy={data.get('healthy') if isinstance(data, dict) else '?'}",
                "module": "lib/alerts.py, lib/serve.py",
                "snippet": _snippet(body),
            })
    except Exception as e:
        failures.append({
            "key": "ntfy-health-unreachable",
            "reason": f"ntfy {server}/v1/health check failed: {type(e).__name__}: {e}",
            "module": "lib/alerts.py, lib/serve.py",
            "snippet": str(e)[:300],
        })

    try:
        status, body = getter(f"{server}/v1/config", dict(headers), 5)
        cfg = json.loads(body) if body else None
        if status != 200 or not isinstance(cfg, dict):
            failures.append({
                "key": "ntfy-config-invalid",
                "reason": f"ntfy {server}/v1/config returned status={status} or non-object JSON",
                "module": "lib/webpush.py, lib/serve.py",
                "snippet": _snippet(body),
            })
        else:
            details["web_push_enabled"] = bool(cfg.get("web_push_public_key"))
    except Exception as e:
        failures.append({
            "key": "ntfy-config-unreachable",
            "reason": f"ntfy {server}/v1/config check failed: {type(e).__name__}: {e}",
            "module": "lib/webpush.py, lib/serve.py",
            "snippet": str(e)[:300],
        })

    return {
        "surface": "ntfy-transport",
        "ok": not failures,
        "skipped": False,
        "details": details,
        "failures": failures,
    }


# ─── Surface 5: hook-sync ────────────────────────────────────────────────────

def check_hook_sync(claude_dir=None, repo_root=None):
    """Surface 5: verify local clanker sync parity when ~/.claude/hooks is managed."""
    import synccmd
    claude_dir = claude_dir or os.environ.get("CLANKER_CLAUDE_DIR") or os.path.expanduser("~/.claude")
    if not synccmd.is_managed(claude_dir):
        return {"surface": "hook-sync", "ok": True, "skipped": True, "failures": []}
    drifted, missing, total = synccmd.check(repo_root=repo_root, claude=claude_dir, quiet=True)
    failures = []
    if drifted or missing:
        drift_names = [name for _lbl, name in drifted]
        miss_names = [os.path.basename(p) for _lbl, p, _why in missing]
        failures.append({
            "key": f"hook-drift:{','.join(sorted(drift_names + miss_names))}",
            "reason": (
                f"hook sync drift ({len(drifted)} drifted, {len(missing)} missing of {total}) "
                f"— run `clanker sync --check` / `clanker sync --apply`"
            ),
            "module": "lib/synccmd.py, hooks/harness/MANIFEST.md",
            "snippet": _snippet({"drifted": drift_names, "missing": miss_names}),
        })
    return {
        "surface": "hook-sync",
        "ok": not failures,
        "skipped": False,
        "total": total,
        "failures": failures,
    }


# ─── Version-Bump Tracker & CLI Flag Canary ──────────────────────────────────

def _probe_local_cli(bin_path, prev, now, active, required_flags, label, module_hint):
    """Inspect (version, path, mtime) and --help flags when active or changed."""
    failures = []
    version_change = None
    real = os.path.realpath(bin_path)
    try:
        mtime = round(os.path.getmtime(real), 3)
    except OSError as e:
        return None, None, [{
            "key": f"{label}:stat-failed",
            "reason": f"{label} binary {bin_path} stat failed: {e}",
            "module": module_hint,
            "snippet": str(e),
        }]

    prev_failures = list(prev.get("failures") or ()) if isinstance(prev, dict) else []
    need_probe = (
        active
        or not isinstance(prev, dict)
        or bool(prev_failures)
        or prev.get("path") != real
        or prev.get("mtime") != mtime
        or (now - float(prev.get("checked_at") or 0)) >= VERSION_CHECK_INTERVAL_S
    )
    if not need_probe:
        return dict(prev), None, prev_failures

    try:
        vp = subprocess.run(
            [bin_path, "--version"],
            capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL,
        )
        ver = (vp.stdout or vp.stderr or "").strip().splitlines()[0][:120] if (vp.stdout or vp.stderr) else ""
        if vp.returncode != 0 or not ver:
            failures.append({
                "key": f"{label}:version-failed",
                "reason": f"`{label} --version` exited {vp.returncode}",
                "module": module_hint,
                "snippet": _snippet((vp.stderr or vp.stdout or "").strip()),
            })
            ver = prev.get("version", "?") if isinstance(prev, dict) else "?"
    except (OSError, subprocess.TimeoutExpired) as e:
        failures.append({
            "key": f"{label}:version-error",
            "reason": f"`{label} --version` failed: {e}",
            "module": module_hint,
            "snippet": str(e),
        })
        ver = prev.get("version", "?") if isinstance(prev, dict) else "?"

    changed = (
        not isinstance(prev, dict)
        or prev.get("version") != ver
        or prev.get("mtime") != mtime
        or prev.get("path") != real
    )
    if isinstance(prev, dict) and prev.get("version") and prev.get("version") != ver:
        version_change = f"{label}: {prev['version']} -> {ver}"

    if active or changed or prev_failures:
        try:
            hp = subprocess.run(
                [bin_path, "--help"],
                capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL,
            )
            help_text = (hp.stdout or "") + "\n" + (hp.stderr or "")
            missing_flags = [fl for fl in required_flags if fl not in help_text]
            if hp.returncode != 0 or missing_flags:
                failures.append({
                    "key": f"{label}:missing-flags:{','.join(missing_flags) or hp.returncode}",
                    "reason": (
                        f"`{label} --help` missing required flag(s): {', '.join(missing_flags)}"
                        if missing_flags else f"`{label} --help` exited {hp.returncode}"
                    ),
                    "module": module_hint,
                    "snippet": _snippet(help_text[:400]),
                })
        except (OSError, subprocess.TimeoutExpired) as e:
            failures.append({
                "key": f"{label}:help-error",
                "reason": f"`{label} --help` failed: {e}",
                "module": module_hint,
                "snippet": str(e),
            })

    rec = {"version": ver, "path": real, "mtime": mtime, "checked_at": now, "failures": failures}
    return rec, version_change, failures


_REMOTE_AGY_PROBE = r"""
import json, os, subprocess, sys
p = os.path.expanduser(sys.argv[1])
need_help = sys.argv[2] == "1"
if not os.path.exists(p):
    print(json.dumps({"missing": True, "path": p}))
    sys.exit(0)
real = os.path.realpath(p)
mtime = round(os.path.getmtime(real), 3)
vp = subprocess.run([p, "--version"], capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL)
ver = ((vp.stdout or vp.stderr or "").strip().splitlines() or [""])[0][:120]
out = {"path": real, "mtime": mtime, "version": ver, "v_rc": vp.returncode}
if need_help:
    hp = subprocess.run([p, "--help"], capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL)
    ht = (hp.stdout or "") + "\n" + (hp.stderr or "")
    out["h_rc"] = hp.returncode
    out["flags"] = {fl: (fl in ht) for fl in ("--dangerously-skip-permissions", "--settings")}
    out["help_head"] = ht[:400]
print(json.dumps(out))
"""


def check_cli_versions(state, now=None, active=False, claude_bin=None, agy_bin=None, agy_hosts=None):
    """Track binary (version, path, mtime) and verify required CLI flags on bump or active run."""
    now = time.time() if now is None else float(now)
    binaries = dict(state.get("binaries") or {})
    version_changes = []
    failures = []
    version_bumped = False

    if claude_bin is not None:
        cbin = claude_bin
    else:
        cbin = os.environ.get("CLANKER_CLAUDE_BIN") or shutil.which("claude")
        if not cbin:
            try:
                import wrap
                cbin = wrap.find_claude(os.environ)
            except Exception:
                cbin = None
    if cbin:
        rec, diff, fls = _probe_local_cli(
            cbin, binaries.get("claude"), now, active,
            ("--dangerously-skip-permissions",), "claude", "lib/newsession.py, lib/clanker_cli.py",
        )
        if rec:
            if isinstance(binaries.get("claude"), dict) and binaries["claude"].get("version") != rec["version"]:
                version_bumped = True
            binaries["claude"] = rec
        if diff:
            version_changes.append(diff)
        failures.extend(fls)

    abin = agy_bin if agy_bin is not None else os.environ.get("CLANKER_AGY_BIN")
    if abin:
        rec, diff, fls = _probe_local_cli(
            abin, binaries.get("agy:local"), now, active,
            ("--dangerously-skip-permissions", "--settings"), "agy", "lib/agy.py, lib/agy_setup.py",
        )
        if rec:
            if isinstance(binaries.get("agy:local"), dict) and binaries["agy:local"].get("version") != rec["version"]:
                version_bumped = True
            binaries["agy:local"] = rec
        if diff:
            version_changes.append(diff)
        failures.extend(fls)

    if agy_hosts is None:
        try:
            import agy
            agy_hosts = agy.hosts()
        except Exception:
            agy_hosts = {}

    if agy_hosts:
        import agy
        import remote
        for hname, h in sorted(agy_hosts.items()):
            bkey = f"agy:{hname}"
            prev = binaries.get(bkey)
            prev_fls = list(prev.get("failures") or ()) if isinstance(prev, dict) else []
            due = (
                active
                or not isinstance(prev, dict)
                or bool(prev_fls)
                or (now - float(prev.get("checked_at") or 0)) >= VERSION_CHECK_INTERVAL_S
            )
            if not due:
                failures.extend(prev_fls)
                continue
            apath = agy.agy_path(h).replace("$HOME", "~")
            try:
                cmd = f"python3 -c {remote.q(_REMOTE_AGY_PROBE)} {remote.q(apath)} 1"
                rp = remote.run(h, cmd, timeout=20)
                if rp.returncode != 0:
                    failures.extend(prev_fls)
                    continue  # transient SSH reachability is tracked by agyhost.health
                got = json.loads(rp.stdout.strip().splitlines()[-1])
            except Exception:
                failures.extend(prev_fls)
                continue
            host_fls = []
            if got.get("missing"):
                host_fls.append({
                    "key": f"{bkey}:missing-binary",
                    "reason": f"agy binary missing on {hname} at {got.get('path')}",
                    "module": "lib/agy.py",
                    "snippet": _snippet(got),
                })
                failures.extend(host_fls)
                binaries[bkey] = {"version": "?", "path": got.get("path"), "mtime": None, "checked_at": now, "failures": host_fls}
                continue
            ver = got.get("version") or "?"
            if isinstance(prev, dict) and prev.get("version") and prev["version"] != ver:
                version_bumped = True
                version_changes.append(f"{bkey}: {prev['version']} -> {ver}")
            if got.get("v_rc", 0) != 0:
                host_fls.append({
                    "key": f"{bkey}:version-failed",
                    "reason": f"`agy --version` on {hname} exited {got.get('v_rc')}",
                    "module": "lib/agy.py",
                    "snippet": _snippet(got),
                })
            flags = got.get("flags") or {}
            missing_fl = [fl for fl in ("--dangerously-skip-permissions", "--settings") if not flags.get(fl)]
            if missing_fl and (active or prev_fls or not isinstance(prev, dict) or prev.get("version") != ver or prev.get("mtime") != got.get("mtime")):
                host_fls.append({
                    "key": f"{bkey}:missing-flags:{','.join(missing_fl)}",
                    "reason": f"`agy --help` on {hname} missing required flag(s): {', '.join(missing_fl)}",
                    "module": "lib/agy.py, lib/agy_setup.py",
                    "snippet": _snippet(got.get("help_head") or ""),
                })
            failures.extend(host_fls)
            binaries[bkey] = {
                "version": ver,
                "path": got.get("path"),
                "mtime": got.get("mtime"),
                "checked_at": now,
                "failures": host_fls,
            }

    return {
        "surface": "cli-versions",
        "ok": not failures,
        "binaries": binaries,
        "version_bumped": version_bumped,
        "version_changes": version_changes,
        "failures": failures,
    }


# ─── Markdown Report & Orchestrator ──────────────────────────────────────────

def _render_break_report(ts_iso, sig, binaries, version_changes, surface_results):
    lines = [
        "# CLI & Notification Compatibility Break Report",
        "",
        f"- **Timestamp (UTC):** `{ts_iso}`",
        f"- **Signature:** `{sig}`",
    ]
    if version_changes:
        lines.append(f"- **CLI Version Diff:** `{'; '.join(version_changes)}`")
    if binaries:
        vers = ", ".join(f"{k}={v.get('version', '?')}" for k, v in sorted(binaries.items()) if isinstance(v, dict))
        if vers:
            lines.append(f"- **Recorded Binaries:** `{vers}`")
    lines.append("")

    for sr in surface_results:
        if sr.get("ok"):
            continue
        lines.append(f"## Failing Surface: `{sr['surface']}`")
        lines.append("")
        for fl in sr.get("failures", ()):
            lines.append(f"- **Issue:** {fl['reason']}")
            lines.append(f"- **Module(s) to update:** `{fl['module']}`")
            if fl.get("snippet"):
                lines.append("- **Observed payload snippet:**")
                lines.append("  ```")
                for sl in str(fl["snippet"]).splitlines()[:12]:
                    lines.append("  " + sl)
                lines.append("  ```")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _deliver_ops_ping(notify, title, message, click):
    try:
        return bool(notify(
            title, message,
            priority="max", tags="rotating_light,warning",
            topic_kind="ops", click=click,
        ))
    except TypeError:
        return bool(notify(title, message, priority="max", tags="rotating_light,warning"))


def check(
    now=None,
    active=False,
    cc_records=None,
    agy_reads=None,
    transcripts=None,
    http_get=None,
    claude_dir=None,
    repo_root=None,
    claude_bin=None,
    agy_bin=None,
    agy_hosts=None,
    create_alert=None,
    dismiss_alert=None,
    notify=None,
):
    """Run all 5 compatibility surfaces + version-fingerprint canary.

    Returns a dict summary `{ok, timestamp, signature, surfaces, version_changes,
    binaries, failures, report_path, notified}`.
    """
    now = time.time() if now is None else float(now)
    ts_iso = _iso_utc(now)

    if create_alert is None or dismiss_alert is None or notify is None:
        import alerts as _alerts
        create_alert = create_alert or _alerts._create_alert
        dismiss_alert = dismiss_alert or _alerts._dismiss_alert
        notify = notify or _alerts._ntfy

    st = _load_state()
    ver_res = check_cli_versions(
        st, now=now, active=active,
        claude_bin=claude_bin, agy_bin=agy_bin, agy_hosts=agy_hosts,
    )

    if cc_records is None:
        try:
            import claude_registry
            cc_records = claude_registry.read_all()
        except Exception as e:
            cc_records = None
            s1 = {
                "surface": "cc-registry", "ok": False, "checked": 0,
                "failures": [{
                    "key": "read-error",
                    "reason": f"claude_registry.read_all() raised {type(e).__name__}: {e}",
                    "module": "lib/claude_registry.py",
                    "snippet": str(e)[:300],
                }],
            }
        else:
            s1 = check_cc_registry(cc_records)
    else:
        s1 = check_cc_registry(cc_records)

    if agy_reads is None:
        local_dir = os.environ.get("CLANKER_AGY_STATE_DIR", "").strip()
        if local_dir:
            agy_reads = _read_local_agy_state_dir(local_dir)
            s2 = check_agy_state(agy_reads)
        else:
            try:
                import agy
                agy_reads = agy.read_all() if agy.hosts() else []
            except Exception as e:
                agy_reads = []
                s2 = {
                    "surface": "agy-state", "ok": False, "checked": 0,
                    "failures": [{
                        "key": "read-error",
                        "reason": f"agy.read_all() raised {type(e).__name__}: {e}",
                        "module": "lib/agy.py",
                        "snippet": str(e)[:300],
                    }],
                }
            else:
                s2 = check_agy_state(agy_reads)
    else:
        s2 = check_agy_state(agy_reads)

    s3 = check_transcript_schema(
        now=now, transcripts=transcripts,
        cc_records=cc_records, agy_reads=agy_reads, claude_dir=claude_dir,
    )
    s4 = check_ntfy_transport(http_get=http_get)
    s5 = check_hook_sync(claude_dir=claude_dir, repo_root=repo_root)

    all_surfaces = [s1, s2, s3, s4, s5, ver_res]
    all_failures = [
        {"surface": sr["surface"], **fl}
        for sr in all_surfaces
        for fl in sr.get("failures", ())
    ]
    ok = not all_failures

    st["updated_at"] = now
    st["binaries"] = ver_res["binaries"]
    notified = False
    rpath = None
    sig = None

    if ok:
        dismiss_alert("compat-break")
        st["last_notified_sig"] = None
        _save_state(st)
    else:
        sig_keys = sorted({(f["surface"], f["key"]) for f in all_failures})
        sig = hashlib.sha1(json.dumps(sig_keys).encode("utf-8")).hexdigest()[:16]
        rpath = report_path()
        md = _render_break_report(
            ts_iso, sig, ver_res["binaries"], ver_res["version_changes"], all_surfaces,
        )
        _atomic_write(rpath, md)

        failing_names = sorted({f["surface"] for f in all_failures})
        first_reason = all_failures[0]["reason"]
        vnote = f" [{'; '.join(ver_res['version_changes'])}]" if ver_res["version_changes"] else ""
        summary = f"CLI/notify compat break on {', '.join(failing_names)}{vnote}: {first_reason}"
        details = {
            "signature": sig,
            "surfaces": failing_names,
            "version_changes": ver_res["version_changes"],
            "report_path": rpath,
            "failures": all_failures,
        }
        create_alert("compat-break", "critical", "compat-watch", summary, details)

        if st.get("last_notified_sig") != sig:
            base_url = (os.environ.get("CLANKER_BASE_URL") or "").strip().rstrip("/")
            click = f"{base_url}/#s=clanker-cc" if base_url else None
            title = f"clanker compat break: {', '.join(failing_names)}"
            msg = f"{summary}\nReport: {rpath}"
            delivered = _deliver_ops_ping(notify, title, msg, click)
            topic_configured = bool(
                (os.environ.get("CLANKER_NTFY_OPS_TOPIC") or os.environ.get("CLANKER_NTFY_TOPIC") or "").strip()
            )
            if delivered or not topic_configured:
                st["last_notified_sig"] = sig
            notified = delivered
        _save_state(st)

    return {
        "ok": ok,
        "timestamp": ts_iso,
        "signature": sig,
        "surfaces": {sr["surface"]: sr for sr in all_surfaces},
        "version_changes": ver_res["version_changes"],
        "binaries": ver_res["binaries"],
        "failures": all_failures,
        "report_path": rpath,
        "notified": notified,
    }


def main(json_out=False):
    """CLI entrypoint for `clanker doctor --compat [--json]`."""
    res = check(active=True)
    if json_out:
        print(json.dumps(res, indent=2, sort_keys=True))
    else:
        for name in ("cc-registry", "agy-state", "transcript-schema", "ntfy-transport", "hook-sync", "cli-versions"):
            sr = res["surfaces"][name]
            icon = "✓" if sr["ok"] else "✗"
            note = " (skipped)" if sr.get("skipped") else (f" ({sr['checked']} checked)" if "checked" in sr else "")
            print(f"{icon} {name}{note}")
            for fl in sr.get("failures", ()):
                print(f"    {fl['reason']}  [{fl['module']}]")
        if res["binaries"]:
            vers = ", ".join(f"{k}={v.get('version', '?')}" for k, v in sorted(res["binaries"].items()) if isinstance(v, dict))
            if vers:
                print(f"  binaries: {vers}")
        if not res["ok"] and res.get("report_path"):
            print(f"\nReport written to: {res['report_path']}")
    return 0 if res["ok"] else 1
