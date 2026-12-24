"""Remote hosts: machines clanker drives over ssh and tmux, holding no clanker state.

A host is an entry under `hosts:` in the registry (~/projects/.clanker.yaml):

    hosts:
      agyhost:
        address: 192.0.2.10        # what ssh connects to (a name or an address)
        user: dev                  # the ssh user: the host's one agy login
        agent: agy                 # what its sessions run (lib/agy.py)
        command: ~/.local/bin/agy  # optional: the agent's binary on the host
        launch:                    # optional: the agent's launch flags (default: lib/agy.py)
          args: [--dangerously-skip-permissions]
          settings: {toolPermission: always-proceed}
        projects_root: ~/projects  # optional (this is the default): each directory in it
                                   # is a project there, found over ssh; null: none
        account: g1                # optional: the word that picks this host's login (g1, g2, …)
        works_on: otherhost        # optional: a device: agy and its login are here, the files
                                   # and commands are otherhost's (docs/AGY-ACCOUNTS.md)
        projects:                  # optional: project name → its directory ON THE HOST
          myproject: /srv/projects/myproject   # (outside the root, or another name)

Everything clanker knows about a host is in that entry and in what ssh returns
right now: no state file, code or credential of clanker is kept on the host.

Every call is bounded: ssh's ConnectTimeout plus a process timeout, so a host that
is down costs at most a few seconds and is then remembered as down for DOWN_TTL
(one `ls` does not wait on it twice). One ssh connection per user@host is kept
open for CONTROL_PERSIST seconds (ControlMaster), so repeated calls cost ~20 ms.
Environment is read at call time (repo law 9): CLANKER_SSH (the ssh binary, a fake
in tests), CLANKER_SSH_OPTS (extra options), XDG_RUNTIME_DIR / CLANKER_DATA (where
the control sockets go, see control_dir).
"""
import json
import os
import shlex
import subprocess
import time

CONNECT_TIMEOUT = 4      # s: ssh ConnectTimeout
RUN_TIMEOUT = 10         # s: a whole remote command, connection included
CONTROL_PERSIST = 120    # s: an idle master connection stays this long
DOWN_TTL = 30            # s: a host that failed is not tried again for this long


class RemoteError(Exception):
    """The host could not be reached, or the remote command did not finish."""


def _data_dir():
    return os.environ.get("CLANKER_DATA", "/data/clanker")


def hosts():
    """{name: host dict} of every host in the registry, normalised:
    {name, address, user, agent, command, launch, projects_root, projects{}, account,
    works_on}; `command`
    is the agent's binary on the host when it is not the default. Read on every call."""
    from registry import load
    raw = load().get("hosts") or {}
    out = {}
    if not isinstance(raw, dict):
        return out
    for name, h in raw.items():
        if not isinstance(h, dict) or not h.get("address"):
            continue
        user = str(h.get("user") or "") or None     # its one login: agy has no accounts to pick
        # projects_root: every directory in it is a project on the host (found over ssh
        # by lib/agy.py); absent → ~/projects; null or "" → only the `projects:` map
        root = h.get("projects_root", "~/projects")
        out[str(name)] = {"name": str(name), "address": str(h["address"]), "user": user,
                          "agent": str(h.get("agent") or ""), "command": h.get("command") or None,
                          "launch": h.get("launch") if isinstance(h.get("launch"), dict) else {},
                          "projects_root": str(root).rstrip("/") if root else "",
                          "account": str(h["account"]).lower() if h.get("account") else None,
                          "works_on": str(h["works_on"]) if h.get("works_on") else None,
                          "projects": {str(k): str(v) for k, v in (h.get("projects") or {}).items()}}
    return out


def ssh_bin():
    return shlex.split(os.environ.get("CLANKER_SSH") or "ssh")


def target(host, user=None):
    user = user or host.get("user")
    return f"{user}@{host['address']}" if user else host["address"]


SOCK_MAX = 100           # bytes: a unix socket path must stay under 108 (sun_path)


def control_dir():
    """A short private dir for the ControlMaster sockets: $XDG_RUNTIME_DIR/clanker-ssh,
    else $CLANKER_DATA/ssh, else /tmp/clanker-ssh-<uid>; None when none is short
    enough for a socket path (then ssh runs without multiplexing, slower but working:
    walk 2026-11-20, a long CLANKER_DATA made ssh refuse with "ControlPath too long")."""
    cands = []
    if os.environ.get("XDG_RUNTIME_DIR"):
        cands.append(os.path.join(os.environ["XDG_RUNTIME_DIR"], "clanker-ssh"))
    cands += [os.path.join(_data_dir(), "ssh"), f"/tmp/clanker-ssh-{os.getuid()}"]
    for d in cands:
        if len(d.encode()) + 41 + 1 > SOCK_MAX:      # "/" + %C (40 hex) + the ssh temp suffix margin
            continue
        try:
            os.makedirs(d, mode=0o700, exist_ok=True)
            st = os.stat(d)
            if st.st_uid != os.getuid() or st.st_mode & 0o077:
                continue                              # never a socket dir another user can enter
            return d
        except OSError:
            continue
    return None


def ssh_argv(host, user=None, tty=False):
    """The ssh command line for user@host (no remote command yet)."""
    sock = control_dir()
    opts = ["-o", "BatchMode=yes", "-o", f"ConnectTimeout={CONNECT_TIMEOUT}",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3"]
    if sock:
        opts += ["-o", "ControlMaster=auto", "-o", f"ControlPath={sock}/%C",
                 "-o", f"ControlPersist={CONTROL_PERSIST}"]
    opts += shlex.split(os.environ.get("CLANKER_SSH_OPTS") or "")
    return ssh_bin() + opts + (["-t"] if tty else ["-T"]) + [target(host, user)]


def _down_path(host, user):
    return os.path.join(_data_dir(), "cache", f"host-down-{host['name']}-{user or ''}.json")


def down_since(host, user=None):
    """(epoch, why) when the host failed less than DOWN_TTL ago, else None."""
    try:
        with open(_down_path(host, user or host.get("user"))) as f:
            d = json.load(f)
        if 0 <= time.time() - d["at"] < DOWN_TTL:
            return d["at"], d.get("why") or "unreachable"
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _mark(host, user, why):
    p = _down_path(host, user or host.get("user"))
    try:
        if why is None:
            if os.path.exists(p):
                os.unlink(p)
            return
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p + f".{os.getpid()}", "w") as f:
            json.dump({"at": time.time(), "why": why}, f)
        os.replace(p + f".{os.getpid()}", p)
    except OSError:
        pass


def run(host, script, user=None, timeout=RUN_TIMEOUT, input=None, retry_down=False):
    """Run `script` (one sh command line) on the host as `user`. Returns the
    CompletedProcess of the remote command. Raises RemoteError when ssh cannot
    connect (exit 255), the call times out, or the host failed in the last DOWN_TTL
    seconds (retry_down=True tries anyway: a person's own command)."""
    user = user or host.get("user")
    if not retry_down:
        d = down_since(host, user)
        if d:
            raise RemoteError(f"{host['name']} unreachable ({d[1]}; {int(time.time() - d[0])} s ago)")
    argv = ssh_argv(host, user) + [script]
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                           input=input, stdin=None if input is not None else subprocess.DEVNULL,
                           start_new_session=True)       # a Ctrl-C reaches clanker, which decides, not ssh
    except subprocess.TimeoutExpired:
        _mark(host, user, f"no answer in {timeout} s")
        raise RemoteError(f"{host['name']}: no answer in {timeout} s")
    except OSError as e:
        raise RemoteError(f"{host['name']}: ssh failed to start: {e}")
    said = p.stderr.strip().splitlines()
    if p.returncode < 0 or p.returncode == 255 and not said:
        # Somebody ended this ssh: a stop of the dashboard ends every process of the service. That
        # says nothing about the host. (ssh always gives the reason when it cannot connect.)
        raise RemoteError(f"{host['name']}: ssh was stopped before the answer")
    if p.returncode == 255:
        why = said[-1][:200]
        _mark(host, user, why)
        raise RemoteError(f"{host['name']}: {why}")
    _mark(host, user, None)
    return p


def in_parallel(fn, items):
    """[fn(x) for x in items], each call in its own thread, all of them ended; then the first
    exception, if one was raised. (concurrent.futures: 8 ms to import, with logging.)"""
    import threading
    items, got = list(items), {}

    def one(i):
        try:
            got[i] = fn(items[i]), None
        except BaseException as e:
            got[i] = None, e
    ts = [threading.Thread(target=one, args=(i,)) for i in range(1, len(items))]
    for t in ts:
        t.start()
    if items:
        one(0)
    for t in ts:
        t.join()
    for i in range(len(items)):
        if got[i][1] is not None:
            raise got[i][1]
    return [got[i][0] for i in range(len(items))]


def q(s):
    """Quote one word for the remote sh."""
    return shlex.quote(str(s))
