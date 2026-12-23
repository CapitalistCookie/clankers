"""The tunnel between an agy device and the machine whose work it does
(docs/AGY-ACCOUNTS.md).

A host entry with `works_on: <other agy host>` is a device: agy and its login are
there, the files and commands are the other host's. This box dials BOTH (the device
needs no way in here, and neither machine holds a key to the other):

    device  run/runner.sock ──ssh -R── this box ──ssh -L── runner.sock  work machine

`up()` installs the scripts, starts the runner on the work machine and checks the
whole path; `supervise()` keeps the two ssh processes alive (a systemd user unit runs
it, one per device). Both ends are unix sockets only their user can open.
"""
import hashlib
import json
import os
import signal
import subprocess
import sys
import time

import remote

WORK_DIR = "$HOME/.cache/clanker-agy"         # on the work machine: the runner's directory
DEV_DIR = "$HOME/.clanker-agy"                # on the device
SHIM_NAMES = ("bash", "git", "rg", "gh")
IP_ECHO = "https://checkip.amazonaws.com"     # answers with the caller's address, nothing else
EGRESS_EVERY = 300                            # s between checks of the device's public address
RETRY_MAX = 30                                # s between attempts while an end is down


class TunnelError(Exception):
    pass


def _script(name):
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", name)


def is_device(h):
    return bool(h.get("works_on"))


def work_host(h):
    """The host whose files and commands device `h` uses."""
    w = remote.hosts().get(h.get("works_on") or "")
    if not w:
        raise TunnelError(f"{h['name']}: works_on names no host in the registry ({h.get('works_on')!r})")
    if is_device(w):
        raise TunnelError(f"{h['name']}: works_on names {w['name']}, which is a device itself")
    return w


def _run(h, script, **kw):
    kw.setdefault("timeout", 30)
    try:
        return remote.run(h, script, retry_down=True, **kw)
    except remote.RemoteError as e:
        raise TunnelError(str(e))


def _put(h, name, dest, mode="755"):
    """Install scripts/<name> at `dest` ($HOME/… on the host) unless it is there already."""
    with open(_script(name)) as f:
        body = f.read()
    sha = hashlib.sha256(body.encode()).hexdigest()
    p = _run(h, f'f="{dest}"; mkdir -p "$(dirname "$f")"; sha256sum "$f" 2>/dev/null | cut -c1-64')
    if p.stdout.strip() == sha:
        return False
    p = _run(h, f'f="{dest}"; cat > "$f.tmp" && chmod {mode} "$f.tmp" && mv "$f.tmp" "$f" && sha256sum "$f"', input=body)
    if sha not in p.stdout:
        raise TunnelError(f"{h['name']}: could not install {name}: {(p.stderr or p.stdout).strip()[:200]}")
    return True


def ensure_runner(w):
    """The runner answers on the work machine; start it when it does not. A running one
    is never restarted here: commands may run under it."""
    _put(w, "agy-ct-runner.py", WORK_DIR + "/agy-ct-runner.py")
    r = f'"{WORK_DIR}/agy-ct-runner.py"'
    p = _run(w, f'python3 {r} ping "{WORK_DIR}"')
    if p.returncode:
        # a login shell: the commands get this user's own PATH and settings
        _run(w, f'cd "$HOME" && setsid -f bash -lc \'exec python3 -u {r} serve "{WORK_DIR}"\' '
                f'</dev/null >>"{WORK_DIR}/runner.log" 2>&1')
        for _ in range(20):
            time.sleep(0.25)
            p = _run(w, f'python3 {r} ping "{WORK_DIR}"')
            if not p.returncode:
                break
    if p.returncode:
        raise TunnelError(f"{w['name']}: the runner does not start: {(p.stderr or p.stdout).strip()[:200]}")
    return json.loads(p.stdout)


def install_device(h):
    _put(h, "agy-device.py", DEV_DIR + "/agy-device.py")
    for n in SHIM_NAMES:
        _put(h, "agy-device-shim.py", f"{DEV_DIR}/shim/{n}")
    _run(h, f'umask 077; mkdir -p "{DEV_DIR}/run" "{DEV_DIR}/bin" "{DEV_DIR}/tmp" "{DEV_DIR}/ct"; '
            f'[ -e "{DEV_DIR}/bin/agy" ] || {{ [ -x "$HOME/.local/bin/agy" ] && '
            f'cp "$(readlink -f "$HOME/.local/bin/agy")" "{DEV_DIR}/bin/agy"; }}; true')


def home(h):
    p = _run(h, 'printf %s "$HOME"')
    if p.returncode or not p.stdout.startswith("/"):
        raise TunnelError(f"{h['name']}: no home directory")
    return p.stdout


def _local_sock(h):
    d = remote.control_dir()
    if not d:
        raise TunnelError("no short private directory for the tunnel's socket (XDG_RUNTIME_DIR)")
    return os.path.join(d, f"tun-{h['name']}.sock")


def _ssh(h, forward):
    """An ssh process that only forwards; its own connection, not the shared one."""
    argv = remote.ssh_argv(h)
    tgt = argv.pop()
    keep, i = [], 0
    while i < len(argv):                      # without the ControlMaster options
        if argv[i] == "-o" and argv[i + 1].startswith("Control"):
            i += 2
            continue
        keep.append(argv[i])
        i += 1
    return subprocess.Popen(keep + ["-N", "-o", "ControlPath=none", "-o", "ExitOnForwardFailure=yes",
                                    "-o", "StreamLocalBindUnlink=yes"] + forward + [tgt],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)


def open_tunnel(h):
    """The two ssh processes, started. The caller watches them."""
    w, sock = work_host(h), _local_sock(h)
    ws = home(w) + WORK_DIR[len("$HOME"):] + "/runner.sock"
    ds = home(h) + DEV_DIR[len("$HOME"):] + "/run/runner.sock"
    a = _ssh(w, ["-L", f"{sock}:{ws}"])
    # a socket left by a lost connection stops the new forward (sshd does not unlink it)
    _run(h, f"rm -f {remote.q(ds)}")
    b = _ssh(h, ["-R", f"{ds}:{sock}"])
    return a, b


def probe(h):
    """The whole path, asked from the device: a command that answers from the work
    machine. Returns its host name."""
    p = _run(h, f'cd / && CLANKER_TUNNEL_WAIT=8 CLANKER_TUNNEL_SOCK="{DEV_DIR}/run/runner.sock" '
                f'"{DEV_DIR}/shim/bash" -c "cat /etc/hostname" </dev/null')
    if p.returncode:
        raise TunnelError((p.stderr or p.stdout).strip()[:300] or f"exit {p.returncode}")
    return p.stdout.strip()


def public_ips(h):
    """{4: address or None, 6: …} of a host's own traffic, as the internet sees it."""
    url = remote.q(os.environ.get("CLANKER_IP_ECHO") or IP_ECHO)
    p = _run(h, f"for v in 4 6; do printf '%s ' $v; curl -$v -s -m 8 {url} | head -c 100 | tr -d '\\n'; echo; done")
    out = {4: None, 6: None}
    for ln in p.stdout.splitlines():
        v, _, ip = ln.partition(" ")
        if v in ("4", "6") and ip.strip():
            out[int(v)] = ip.strip()
    return out


def egress(h):
    """(ok, text): the device's public address is its own, not the work machine's. Not
    ok also when it cannot be told: agy does not start on a guess."""
    d, w = public_ips(h), public_ips(work_host(h))
    if not (d[4] or d[6]):
        return False, f"{h['name']}: its public address cannot be read"
    if not (w[4] or w[6]):
        return False, f"{h['works_on']}: its public address cannot be read, so the two cannot be compared"
    for v in (4, 6):
        if d[v] and d[v] == w[v]:
            return False, f"{h['name']} and {h['works_on']} have the same public IPv{v} address"
    return True, f"{h['name']} has its own public address"


def check(h):
    p = _run(h, f'python3 "{DEV_DIR}/agy-device.py" check')
    try:
        return json.loads(p.stdout)
    except ValueError:
        raise TunnelError(f"{h['name']}: {(p.stderr or p.stdout).strip()[:200] or 'no answer from agy-device.py'}")


def install_mark(h):
    """A hash of a host's agy installation id, to compare two hosts without showing either."""
    p = _run(h, 'f="$HOME/.gemini/antigravity-cli/installation_id"; [ -f "$f" ] && sha256sum < "$f" | cut -c1-64')
    return p.stdout.strip() or None


def _watch_egress(h, say, was):
    """Say and alert when the device's public address stops being its own. Returns ok."""
    ok, why = egress(h)
    if ok != was:
        say(("ok: " if ok else "WARNING: ") + why)
        if not ok:
            try:
                import alerts
                alerts._create_alert(f"agy-egress-{h['name']}", "warning", "agy_tunnel", why, details={"device": h["name"]})
            except Exception:
                pass
    return ok


def supervise(name, say=print, tick=None, every=5):
    """Keep device `name`'s tunnel up until SIGTERM or SIGINT. tick(host): called every
    `every` seconds while it is up (agy_accounts.watch)."""
    h = remote.hosts().get(name)
    if not h or not is_device(h):
        print(f"no agy device '{name}' in the registry (hosts: {name}: works_on: …)", file=sys.stderr)
        return 2
    stop, procs, pause = [], [], 1
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: stop.append(1))
    while not stop:
        try:
            ensure_runner(work_host(h))
            install_device(h)
            procs = list(open_tunnel(h))
            time.sleep(1)
            say(f"up: {name} works on {probe(h)}")
            pause = 1
            last, looked, own = 0, time.monotonic(), True
            while not stop and all(p.poll() is None for p in procs):
                time.sleep(1)
                if tick and time.monotonic() - last >= every:
                    try:
                        tick(h)
                    except Exception as e:             # it must never take the tunnel down
                        say(f"watch: {type(e).__name__}: {e}")
                    last = time.monotonic()
                if time.monotonic() - looked >= float(os.environ.get("CLANKER_EGRESS_EVERY") or EGRESS_EVERY):
                    own = _watch_egress(h, say, own)
                    looked = time.monotonic()
            if not stop:
                dead = next(p for p in procs if p.poll() is not None)
                say(f"down: ssh ended ({(dead.stderr.read() or '').strip()[-200:] or dead.returncode})")
        except TunnelError as e:
            say(f"down: {e}")
        for p in procs:
            if p.poll() is None:
                p.terminate()
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
        procs = []
        for _ in range(pause * 2):
            if stop:
                break
            time.sleep(0.5)
        pause = min(RETRY_MAX, pause * 2)
    return 0
