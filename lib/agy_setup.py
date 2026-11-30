"""`clanker sync --host <name> [--apply]`: the one piece of agy configuration clanker
needs on a remote host — agy's statusLine command (docs/ANTIGRAVITY.md).

For the host's ssh user (its one agy login):
- ~/.gemini/antigravity-cli/clanker-statusline.py = this repo's scripts/agy-statusline.py
  (self-contained: the status line itself, plus the state file clanker reads);
- ~/.gemini/antigravity-cli/settings.json has
  "statusLine": {"type": "command", "command": "~/.gemini/antigravity-cli/clanker-statusline.py"}
  (other keys kept; the file stays 0600, as agy writes it; a copy of the old file is
  kept next to it as settings.json.bak-clanker-<UTC>).
--check (the default) reports drift and changes nothing; exit 1 on drift or an
unreachable host. Nothing else of clanker goes to the host: no state, no credential.
"""
import hashlib
import json
import os
import sys

import agy
import remote

REMOTE_DIR = "~/.gemini/antigravity-cli"
REMOTE_SCRIPT = REMOTE_DIR + "/clanker-statusline.py"
STATUSLINE = {"type": "command", "command": REMOTE_SCRIPT}


def script_path():
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "agy-statusline.py")


def _home(p):
    return "$HOME" + p[1:] if p.startswith("~") else p


# Runs on the host (python3 -, the settings path as argv[1]): prints one JSON line.
_PROBE = r'''
import hashlib, json, os, shutil, subprocess, sys
d = os.path.expanduser(sys.argv[1]); s = os.path.join(d, "settings.json"); sc = os.path.join(d, "clanker-statusline.py")
out = {"python": sys.version.split()[0]}
try:
    out["script_sha"] = hashlib.sha256(open(sc, "rb").read()).hexdigest()
    out["script_exec"] = os.access(sc, os.X_OK)
except OSError:
    out["script_sha"] = None
try:
    st = json.load(open(s))
    out["statusLine"] = st.get("statusLine") if isinstance(st, dict) else "not an object"
except FileNotFoundError:
    out["statusLine"] = None; out["settings"] = "missing"
except ValueError as e:
    out["statusLine"] = None; out["settings"] = f"unreadable: {e}"
agy = os.path.expanduser(sys.argv[2])
try:
    out["agy"] = subprocess.run([agy, "--version"], capture_output=True, text=True, timeout=10,
                                stdin=subprocess.DEVNULL).stdout.strip()[:80] or "?"
except (OSError, subprocess.TimeoutExpired) as e:
    out["agy"] = None; out["agy_error"] = type(e).__name__
print(json.dumps(out))
'''

# Runs on the host: writes the statusLine key (argv: dir, json value, utc stamp).
_SET = r'''
import json, os, shutil, sys
d = os.path.expanduser(sys.argv[1]); s = os.path.join(d, "settings.json"); val = json.loads(sys.argv[2])
os.makedirs(d, exist_ok=True)
st, old = {}, None
if os.path.exists(s):
    shutil.copy2(s, s + ".bak-clanker-" + sys.argv[3])
    st = json.load(open(s))
    if not isinstance(st, dict):
        sys.exit("settings.json is not a JSON object: left as it is")
    old = st.get("statusLine")
st["statusLine"] = val
tmp = s + ".clanker-tmp"
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump(st, f, indent=2); f.write("\n")
os.replace(tmp, s)
print(json.dumps({"was": old}))
'''


def _probe(h, user):
    cmd = agy.agy_path(h).replace("$HOME", "~")
    p = remote.run(h, f"python3 - {remote.q(REMOTE_DIR)} {remote.q(cmd)}", user=user, input=_PROBE,
                   retry_down=True, timeout=25)
    if p.returncode != 0:
        raise remote.RemoteError(f"probe failed (rc {p.returncode}): {(p.stderr or p.stdout).strip()[:300]}")
    return json.loads(p.stdout.strip().splitlines()[-1])


def sync_host(name, apply=False, say=None, err=None):
    say = say or (lambda t: print(t))
    err = err or (lambda t: print(t, file=sys.stderr))
    hs = agy.hosts()
    if name not in hs:
        err(f"no agy host '{name}' in the registry (hosts: {', '.join(sorted(hs)) or 'none'})")
        return 2
    h = hs[name]
    want = open(script_path(), "rb").read()
    want_sha = hashlib.sha256(want).hexdigest()
    bad = 0
    for user in agy.host_users(h):
        who = f"{user}@{name}"
        try:
            got = _probe(h, user)
        except (remote.RemoteError, ValueError, IndexError) as e:
            err(f"✗ {who}: {e}")
            bad += 1
            continue
        drift = []
        if got.get("script_sha") != want_sha:
            drift.append("statusline script " + ("missing" if not got.get("script_sha") else "differs from the repo"))
        elif not got.get("script_exec"):
            drift.append("statusline script not executable")
        sl = got.get("statusLine")
        if not (isinstance(sl, dict) and sl.get("command") == STATUSLINE["command"] and sl.get("enabled", True)):
            drift.append(f"settings.json statusLine is {json.dumps(sl)}" + (f" ({got['settings']})" if got.get("settings") else ""))
        agy_v = got.get("agy") or f"not found ({got.get('agy_error', '?')})"
        if not drift:
            say(f"✓ {who}: statusline in sync (agy {agy_v}, python {got.get('python')})")
            continue
        if not apply:
            err(f"✗ {who}: " + "; ".join(drift) + f" — run: clanker sync --host {name} --apply")
            bad += 1
            continue
        import time
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        dst = _home(REMOTE_SCRIPT)
        try:
            p = remote.run(h, f"mkdir -p {_home(REMOTE_DIR)} && cat > {dst}.clanker-tmp && chmod 755 {dst}.clanker-tmp "
                              f"&& mv {dst}.clanker-tmp {dst} && sha256sum {dst}",
                           user=user, input=want.decode(), retry_down=True)
            if p.returncode != 0 or want_sha not in p.stdout:
                raise remote.RemoteError(f"script copy failed: {(p.stderr or p.stdout).strip()[:300]}")
            p = remote.run(h, f"python3 - {remote.q(REMOTE_DIR)} {remote.q(json.dumps(STATUSLINE))} {stamp}",
                           user=user, input=_SET, retry_down=True)
            if p.returncode != 0:
                raise remote.RemoteError(f"settings.json not written: {(p.stderr or p.stdout).strip()[:300]}")
            was = json.loads(p.stdout.strip().splitlines()[-1]).get("was")
            again = _probe(h, user)
        except (remote.RemoteError, ValueError, IndexError) as e:
            err(f"✗ {who}: {e}")
            bad += 1
            continue
        ok = again.get("script_sha") == want_sha and (again.get("statusLine") or {}).get("command") == STATUSLINE["command"]
        (say if ok else err)(f"{'✓' if ok else '✗'} {who}: installed the statusline (sha {want_sha[:12]}); "
                             f"statusLine was {json.dumps(was)}; agy {agy_v}")
        bad += 0 if ok else 1
    return 1 if bad else 0
