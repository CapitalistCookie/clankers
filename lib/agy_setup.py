"""`clanker sync --host <name> [--apply]`: what clanker puts on an agy host, for the host's ssh user, its one agy login
(docs/ANTIGRAVITY.md):

- the status line: ~/.gemini/antigravity-cli/clanker-statusline.py (= scripts/agy-statusline.py: the line itself, plus the
  state file that clanker reads), and the key "statusLine" in agy's settings.json;
- the hooks: ~/.gemini/config/clanker/, with hooks/agy-hook.py and the hook scripts of Claude Code that it runs, and the key
  "clanker" in ~/.gemini/config/hooks.json (agy's global hooks, for every project). Two files there are made, not copied:
  registry.yaml (name and archetype of the projects that the host has) and harness.env (GPU_HOST and GPU_USER of this box's
  ~/.claude/harness.env). The GPU gate and harness.env go only to a host that has the program gpu-train: the gate logs in to
  the GPU host for each python command that names it. A hook of an earlier time that the new one contains (RETIRED) is
  switched off with "enabled": false, not removed;
- the sessions: a systemd user unit that brings the mapped sessions back at boot as plain shells, and its script, which `new`,
  `open`, rename and `close` keep as they keep ~/.tmux-startup.sh here (lib/agy.py). It is enabled, not started: it runs at the
  next boot. A host without systemd does not get it.

--check (the default) reports drift and changes nothing; exit 1 on drift or an unreachable host. --apply writes only what
differs. Other keys of a config file stay, and the old file stays next to it as <file>.bak-clanker-<UTC>. No session data
and no credential goes to the host.
"""
import hashlib
import json
import os
import re
import sys
import time

import agy
import remote

REMOTE_DIR = "~/.gemini/antigravity-cli"
REMOTE_SCRIPT = REMOTE_DIR + "/clanker-statusline.py"
STATUSLINE = {"type": "command", "command": REMOTE_SCRIPT}
HOOK_DIR = "~/.gemini/config/clanker"
HOOKS_JSON = "~/.gemini/config/hooks.json"
RETIRED = ("pareto-gate", "clanker-brief-gate")
UNIT = "clanker-agy-sessions.service"
UNIT_FILE = "~/.config/systemd/user/" + UNIT
# KillMode: the tmux server that the script starts belongs to the unit, and must outlive a stop of it
UNIT_TEXT = """# made by clanker sync --host: do not edit
[Unit]
Description=clanker: the mapped agy sessions, as plain shells

[Service]
Type=oneshot
RemainAfterExit=yes
KillMode=process
OOMPolicy=continue
ExecStart=/bin/bash %h/{}

[Install]
WantedBy=default.target
""".format(agy.BOOT_SCRIPT[2:])
GPU_GATE = "gpu-vm-guard.py"
# What hooks/agy-hook.py runs. check-compute.sh, the dispatcher's gate 1, is about the operator's own box: it is not sent.
HOOK_FILES = ["hooks/agy-hook.py", "hooks/session-start.sh", "hooks/session-temp.py", "hooks/context-gauge.py",
              "hooks/subagent-tier-gate.py"] + ["hooks/harness/" + n for n in (
    "pretooluse-bash-dispatch.sh", "gpu-vm-guard.py", "pre-commit-verification.sh", "ssh-tunnel-port-guard.py",
    "tmux-server-guard.py", "daemon-shell-guard.py", "watch-gate.py", "subagent-delivery-gate.py", "pareto-gate.py",
    "turn-structure-gate.py", "iron-law-check.sh", "last-assistant-msg.py",
    "closure-claim-verifier.sh", "post-build-review-reminder.sh", "governance-gates-autorun.sh", "session-notice.py")]


def hooks_value(directory=HOOK_DIR):
    """The entry of hooks.json. The time limits are above the scripts' own."""
    hook = f"python3 -I -S {directory}/agy-hook.py"

    def run(timeout, command=hook):
        return [{"type": "command", "command": command, "timeout": timeout}]

    # after a command only a commit or a push matters: the shell looks for the word, and python starts for it only
    after = f'p=$(cat); case "$p" in *git*commit*|*git*push*) printf %s "$p" | {hook};; esac'
    return {"SessionStart": run(20), "PreInvocation": run(30), "Stop": run(40),
            "PreToolUse": [{"matcher": "run_command|invoke_subagent|schedule", "hooks": run(60)}],
            "PostToolUse": [{"matcher": "run_command", "hooks": run(30, after)},
                            {"matcher": "edit_file|write_file", "hooks": run(160)}]}


def _repo_file(rel):
    with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), rel), "rb") as f:
        return f.read()


def registry_text(h, on_host):
    """The registry for the host's hooks: block style, which they read without PyYAML."""
    from registry import Registry
    known, out = Registry().projects, "# made by clanker sync --host: do not edit\nprojects:\n"
    for name in sorted(set(on_host) | set(h["projects"])):
        if name in known and re.fullmatch(r"[\w.-]+", name):
            out += f"  {name}:\n    archetype: {known[name].get('archetype') or 'unknown'}\n"
            if h["projects"].get(name):
                out += f"    path: {h['projects'][name]}\n"
    return out


def harness_env():
    """The lines of this box's harness.env that a gate on the host needs; "" when it has none."""
    try:
        with open(os.path.join(os.environ.get("CLANKER_CLAUDE_DIR") or os.path.expanduser("~/.claude"), "harness.env")) as f:
            return "".join(line for line in f if re.match(r"\s*(export\s+)?GPU_(HOST|USER)=", line))
    except OSError:
        return ""


def parts(h, got):
    """[(name, {path on the host: content}, config file, key, its value, retired keys)] for a host with the probe `got`.
    No config file: the key is a systemd user unit to enable."""
    files = {f"{HOOK_DIR}/{os.path.basename(rel)}": _repo_file(rel) for rel in HOOK_FILES
             if got["gpu"] or os.path.basename(rel) != GPU_GATE}
    files[HOOK_DIR + "/registry.yaml"] = registry_text(h, got["projects"]).encode()
    if got["gpu"] and harness_env():
        files[HOOK_DIR + "/harness.env"] = harness_env().encode()
    return [("statusline", {REMOTE_SCRIPT: _repo_file("scripts/agy-statusline.py")}, REMOTE_DIR + "/settings.json",
             "statusLine", STATUSLINE, ()),
            ("hooks", files, HOOKS_JSON, "clanker", hooks_value(), RETIRED)] + ([
                ("sessions", {agy.BOOT_SCRIPT: agy.boot_script(h).encode(), UNIT_FILE: UNIT_TEXT.encode()}, None, UNIT, None, ())]
                if got["unit"] else [])


# Runs on the host. stdin: {"files": [...], "configs": [...], "root": projects root, "agy": path, "data": hook data dir, "unit": name}.
_PROBE = r'''
import hashlib, json, os, shutil, subprocess, sys, time
q, x = json.load(sys.stdin), os.path.expanduser
out = {"python": sys.version.split()[0], "files": {}, "configs": {}, "projects": [], "errors": [],
       "tools": [t for t in ("jq", "git", "ss", "timeout") if not shutil.which(t)], "gpu": bool(shutil.which("gpu-train"))}
def say(*a):
    try:
        return subprocess.run(a, capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""
# "": no systemd of the user; else what `is-enabled` says ("not-found" from systemd 254, nothing before it)
up = say("systemctl", "--user", "is-system-running") in ("running", "degraded", "starting", "initializing")
out["unit"] = up and (say("systemctl", "--user", "is-enabled", q["unit"]) or "not-found") or ""
out["linger"] = say("loginctl", "show-user", str(os.getuid()), "-p", "Linger", "--value")
for p in q["files"]:
    try:
        with open(x(p), "rb") as f:
            out["files"][p] = [hashlib.sha256(f.read()).hexdigest(), os.access(x(p), os.X_OK)]
    except OSError:
        out["files"][p] = [None, False]
for p in q["configs"]:
    try:
        with open(x(p)) as f:
            out["configs"][p] = json.load(f)
    except FileNotFoundError:
        out["configs"][p] = {}
    except ValueError as e:
        out["configs"][p] = f"unreadable: {e}"
if q["root"] and os.path.isdir(x(q["root"])):
    out["projects"] = sorted(d for d in os.listdir(x(q["root"])) if os.path.isdir(os.path.join(x(q["root"]), d)))
for day in (0, 86400):
    p = x(q["data"]) + "/raw/health/hook-errors-" + time.strftime("%Y-%m-%d", time.gmtime(time.time() - day)) + ".jsonl"
    try:
        with open(p) as f:
            out["errors"] += [json.loads(line) for line in f][-20:]
    except (OSError, ValueError):
        pass
try:
    out["agy"] = subprocess.run([x(q["agy"]), "--version"], capture_output=True, text=True, timeout=10,
                                stdin=subprocess.DEVNULL).stdout.strip()[:80] or "?"
except (OSError, subprocess.TimeoutExpired) as e:
    out["agy"], out["agy_error"] = None, type(e).__name__
print(json.dumps(out))
'''

# Runs on the host. stdin: {"files": {path: text}, "conf", "key", "value", "retired", "stamp"}: the files, then the key.
_INSTALL = r'''
import json, os, shutil, subprocess, sys
q, x = json.load(sys.stdin), os.path.expanduser
def put(p, text, mode):
    fd = os.open(p + ".clanker-tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(p + ".clanker-tmp", mode)
    os.replace(p + ".clanker-tmp", p)
def files():
    for p, text in q["files"].items():
        os.makedirs(os.path.dirname(x(p)), exist_ok=True)
        put(x(p), text, 0o644 if p.endswith(".service") else 0o755)
if not q["conf"]:
    files()
    for a in (["daemon-reload"], ["enable", q["key"]]):
        r = subprocess.run(["systemctl", "--user"] + a, capture_output=True, text=True, timeout=20)
        if r.returncode:
            sys.exit("systemctl --user %s: %s" % (" ".join(a), r.stderr.strip()))
    print(json.dumps({"was": None}))
    sys.exit()
s, st, old = x(q["conf"]), {}, None
if os.path.exists(s):
    try:
        with open(s) as f:
            st = json.load(f)
    except ValueError as e:
        sys.exit(f"it is no JSON, and is left as it is: {e}")
    if not isinstance(st, dict):
        sys.exit("it is no JSON object, and is left as it is")
files()
old, new = st.get(q["key"]), dict(st, **{q["key"]: q["value"]})
new.update({k: dict(st[k], enabled=False) for k in q["retired"] if isinstance(st.get(k), dict)})
if new != st:
    if os.path.exists(s):
        shutil.copy2(s, s + ".bak-clanker-" + q["stamp"])
    os.makedirs(os.path.dirname(s), exist_ok=True)
    put(s, json.dumps(new, indent=2) + "\n", 0o600)
print(json.dumps({"was": old}))
'''


def _on_host(h, user, code, data, timeout=30):
    p = remote.run(h, f"python3 -c {remote.q(code)}", user=user, input=json.dumps(data), retry_down=True, timeout=timeout)
    if p.returncode != 0:
        raise remote.RemoteError((p.stderr or p.stdout).strip()[-300:] or f"exit {p.returncode}")
    return json.loads(p.stdout.strip().splitlines()[-1])


def probe(h, user):
    """(what the host has, the parts it must have)."""
    want = parts(h, {"projects": (), "gpu": True, "unit": "?"})
    got = _on_host(h, user, _PROBE, {
        "files": sorted({f for p in want for f in p[1]} | {HOOK_DIR + "/harness.env"}), "configs": sorted({p[2] for p in want if p[2]}),
        "root": h.get("projects_root"), "agy": agy.agy_path(h).replace("$HOME", "~"), "data": "~/.cache/clanker-agy/data",
        "unit": UNIT})
    return got, parts(h, got)


def drift(part, got):
    """What differs on the host for one part, in words ([]: nothing)."""
    name, files, conf, key, value, retired = part
    missing = [os.path.basename(p) for p in files if not got["files"][p][0]]
    differ = [os.path.basename(p) for p, b in files.items()
              if got["files"][p][0] and (got["files"][p][0] != hashlib.sha256(b).hexdigest()
                                         or got["files"][p][1] == p.endswith(".service"))]
    out = []
    if missing:
        out.append(f"{name}: missing {', '.join(missing) if len(missing) < 4 else str(len(missing)) + ' files'}")
    if differ:
        out.append(f"{name}: {', '.join(differ)} differ{'s' if len(differ) == 1 else ''} from the repo")
    if not conf:
        if got["unit"] != "enabled":
            out.append(f"{key} is {got['unit']}")
        if got["linger"] == "no":
            out.append("systemd of this user does not run at boot: run `sudo loginctl enable-linger <user>` there")
        return out
    st = got["configs"][conf]
    v = st.get(key) if isinstance(st, dict) else st
    if not (isinstance(v, dict) and v.get("enabled", True) and all(v.get(k) == x for k, x in value.items())):
        out.append(f"{os.path.basename(conf)} {key} is " + ("missing" if v is None else "different" if isinstance(v, dict) else str(v)[:120]))
    on = [k for k in retired if isinstance(st, dict) and isinstance(st.get(k), dict) and st[k].get("enabled", True)]
    if on:
        out.append(f"{os.path.basename(conf)} still runs {', '.join(on)}, which '{key}' contains")
    return out


def _install(h, user, part, stamp):
    """Copy the files, then set the key. Returns the key's old value."""
    _name, files, conf, key, value, retired = part
    try:
        return _on_host(h, user, _INSTALL, {"files": {p: b.decode() for p, b in files.items()}, "conf": conf, "key": key,
                                            "value": value, "retired": retired, "stamp": stamp}).get("was")
    except remote.RemoteError as e:
        raise remote.RemoteError(f"{conf or key} not {'written' if conf else 'installed'}: {e}")


def sync_host(name, apply=False, say=None, err=None):
    say = say or (lambda t: print(t))
    err = err or (lambda t: print(t, file=sys.stderr))
    hs = agy.hosts()
    if name not in hs:
        err(f"no agy host '{name}' in the registry (hosts: {', '.join(sorted(hs)) or 'none'})")
        return 2
    h = hs[name]
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    bad = 0
    for user in agy.host_users(h):
        who = f"{user}@{name}"
        try:
            got, want = probe(h, user)
            todo = [(p, d) for p in want if (d := drift(p, got))]
            agy_v = (got.get("agy") or f"not found ({got.get('agy_error', '?')})") + (
                "" if got["unit"] else ", no systemd: after a reboot run clanker resurrect")
            if not todo:
                say(f"✓ {who}: {' and '.join(p[0] for p in want)} in sync (agy {agy_v}, python {got.get('python')})")
                continue
            if not apply:
                err(f"✗ {who}: " + "; ".join(x for _p, d in todo for x in d) + f" — run: clanker sync --host {name} --apply")
                bad += 1
                continue
            was = [_install(h, user, p, stamp) for p, _d in todo]
            got, want = probe(h, user)
            left = {p[0]: drift(p, got) for p in want}
        except (remote.RemoteError, ValueError, IndexError, KeyError) as e:
            err(f"✗ {who}: {e}")
            bad += 1
            continue
        for (p, d), old in zip(todo, was):
            ok = not left[p[0]]
            (say if ok else err)(f"{'✓' if ok else '✗'} {who}: installed the {p[0]} ({'; '.join(d)}); "
                                 + (f"{p[3]} was {json.dumps(old)}" if p[2] else f"{UNIT} runs at the next boot") + f"; agy {agy_v}"
                                 + ("" if ok else " — still: " + "; ".join(left[p[0]])))
            bad += 0 if ok else 1
    return 1 if bad else 0
