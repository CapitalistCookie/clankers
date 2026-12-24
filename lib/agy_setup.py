"""`clanker sync --host <name> [--apply]`: the two pieces of agy configuration clanker
puts on a remote host — agy's statusLine command and the subagent brief gate
(docs/ANTIGRAVITY.md).

For the host's ssh user (its one agy login):
- ~/.gemini/antigravity-cli/clanker-statusline.py = this repo's scripts/agy-statusline.py
  (self-contained: the status line itself, plus the state file clanker reads);
- ~/.gemini/antigravity-cli/settings.json has
  "statusLine": {"type": "command", "command": "~/.gemini/antigravity-cli/clanker-statusline.py"}
  (other keys kept; the file stays 0600, as agy writes it; a copy of the old file is
  kept next to it as settings.json.bak-clanker-<UTC>);
- ~/.gemini/config/clanker-brief-gate.py = hooks/harness/subagent-delivery-gate.py, and
  ~/.gemini/config/hooks.json (agy's global hooks, for every project) has the key
  "clanker-brief-gate": it runs before invoke_subagent (global rule 34). Same care.
--apply writes only what differs.
--check (the default) reports drift and changes nothing; exit 1 on drift or an
unreachable host. Nothing else of clanker goes to the host: no state, no credential.
"""
import hashlib
import json
import os
import sys
import time

import agy
import remote

REMOTE_DIR = "~/.gemini/antigravity-cli"
REMOTE_SCRIPT = REMOTE_DIR + "/clanker-statusline.py"
STATUSLINE = {"type": "command", "command": REMOTE_SCRIPT}
GATE_SCRIPT = "~/.gemini/config/clanker-brief-gate.py"
GATE = {"PreToolUse": [{"matcher": "invoke_subagent", "hooks": [
    {"type": "command", "command": "python3 " + GATE_SCRIPT, "timeout": 10}]}]}
# name, file in this repo, its place on the host, the config file there, the key, its value
PARTS = (("statusline", "scripts/agy-statusline.py", REMOTE_SCRIPT, REMOTE_DIR + "/settings.json", "statusLine", STATUSLINE),
         ("brief gate", "hooks/harness/subagent-delivery-gate.py", GATE_SCRIPT, "~/.gemini/config/hooks.json",
          "clanker-brief-gate", GATE))


def _repo_file(rel):
    with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), rel), "rb") as f:
        return f.read()


def _home(p):
    return "$HOME" + p[1:] if p.startswith("~") else p


# Runs on the host (python3 -; argv: [[script, config file, key], …] as JSON, agy's path): prints one JSON line.
_PROBE = r'''
import hashlib, json, os, subprocess, sys
out = {"python": sys.version.split()[0], "parts": []}
for script, conf, key in json.loads(sys.argv[1]):
    sc, s, r = os.path.expanduser(script), os.path.expanduser(conf), {"sha": None, "exec": False, "value": None}
    out["parts"].append(r)
    try:
        r["sha"] = hashlib.sha256(open(sc, "rb").read()).hexdigest()
        r["exec"] = os.access(sc, os.X_OK)
    except OSError:
        pass
    try:
        st = json.load(open(s))
        r["value"] = st.get(key) if isinstance(st, dict) else "not an object"
    except FileNotFoundError:
        r["config"] = "missing"
    except ValueError as e:
        r["config"] = f"unreadable: {e}"
agy = os.path.expanduser(sys.argv[2])
try:
    out["agy"] = subprocess.run([agy, "--version"], capture_output=True, text=True, timeout=10,
                                stdin=subprocess.DEVNULL).stdout.strip()[:80] or "?"
except (OSError, subprocess.TimeoutExpired) as e:
    out["agy"] = None; out["agy_error"] = type(e).__name__
print(json.dumps(out))
'''

# Runs on the host: writes one key of a JSON config file (argv: file, key, json value, utc stamp).
_SET = r'''
import json, os, shutil, sys
s, key, val = os.path.expanduser(sys.argv[1]), sys.argv[2], json.loads(sys.argv[3])
os.makedirs(os.path.dirname(s), exist_ok=True)
st, old = {}, None
if os.path.exists(s):
    st = json.load(open(s))
    if not isinstance(st, dict):
        sys.exit(f"{s} is not a JSON object: left as it is")
    shutil.copy2(s, s + ".bak-clanker-" + sys.argv[4])
    old = st.get(key)
st[key] = val
tmp = s + ".clanker-tmp"
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump(st, f, indent=2); f.write("\n")
os.replace(tmp, s)
print(json.dumps({"was": old}))
'''


def _probe(h, user):
    cmd = agy.agy_path(h).replace("$HOME", "~")
    p = remote.run(h, f"python3 - {remote.q(json.dumps([[c, d, e] for _a, _b, c, d, e, _f in PARTS]))} {remote.q(cmd)}",
                   user=user, input=_PROBE, retry_down=True, timeout=25)
    if p.returncode != 0:
        raise remote.RemoteError(f"probe failed (rc {p.returncode}): {(p.stderr or p.stdout).strip()[:300]}")
    return json.loads(p.stdout.strip().splitlines()[-1])


def _drift(part, got):
    """What differs on the host for one part, in words ([]: nothing)."""
    name, src, _script, conf, key, value = part
    out = []
    if got["sha"] != hashlib.sha256(_repo_file(src)).hexdigest():
        out.append(f"{name} script " + ("missing" if not got["sha"] else "differs from the repo"))
    elif not got["exec"]:
        out.append(f"{name} script not executable")
    v = got["value"]
    if not (isinstance(v, dict) and v.get("enabled", True) and all(v.get(k) == x for k, x in value.items())):
        out.append(f"{os.path.basename(conf)} {key} is {json.dumps(v)}" + (f" ({got['config']})" if got.get("config") else ""))
    return out


def _install(h, user, part, stamp):
    """Copy the script, then set the key. Returns the key's old value."""
    _name, src, script, conf, key, value = part
    body, dst = _repo_file(src), _home(script)
    p = remote.run(h, f"mkdir -p {os.path.dirname(dst)} && cat > {dst}.clanker-tmp && chmod 755 {dst}.clanker-tmp "
                      f"&& mv {dst}.clanker-tmp {dst} && sha256sum {dst}",
                   user=user, input=body.decode(), retry_down=True)
    if p.returncode != 0 or hashlib.sha256(body).hexdigest() not in p.stdout:
        raise remote.RemoteError(f"script copy failed: {(p.stderr or p.stdout).strip()[:300]}")
    p = remote.run(h, f"python3 - {remote.q(conf)} {remote.q(key)} {remote.q(json.dumps(value))} {stamp}",
                   user=user, input=_SET, retry_down=True)
    if p.returncode != 0:
        raise remote.RemoteError(f"{conf} not written: {(p.stderr or p.stdout).strip()[-300:]}")
    return json.loads(p.stdout.strip().splitlines()[-1]).get("was")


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
            got = _probe(h, user)
            todo = [(p, d) for p, g in zip(PARTS, got["parts"]) if (d := _drift(p, g))]
            agy_v = got.get("agy") or f"not found ({got.get('agy_error', '?')})"
            if not todo:
                say(f"✓ {who}: {' and '.join(p[0] for p in PARTS)} in sync (agy {agy_v}, python {got.get('python')})")
                continue
            if not apply:
                err(f"✗ {who}: " + "; ".join(x for _p, d in todo for x in d) + f" — run: clanker sync --host {name} --apply")
                bad += 1
                continue
            was = [_install(h, user, p, stamp) for p, _d in todo]
            left = {p[0]: _drift(p, g) for p, g in zip(PARTS, _probe(h, user)["parts"])}
        except (remote.RemoteError, ValueError, IndexError, KeyError) as e:
            err(f"✗ {who}: {e}")
            bad += 1
            continue
        for (p, _d), old in zip(todo, was):
            ok = not left[p[0]]
            (say if ok else err)(f"{'✓' if ok else '✗'} {who}: installed the {p[0]}; {p[4]} was {json.dumps(old)}; agy {agy_v}"
                                 + ("" if ok else " — still: " + "; ".join(left[p[0]])))
            bad += 0 if ok else 1
    return 1 if bad else 0
