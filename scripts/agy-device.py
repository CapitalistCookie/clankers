#!/usr/bin/python3
"""Runs agy on a device as if it were on its work machine (docs/AGY-ACCOUNTS.md).

Installed by clanker in ~/.clanker-agy on the device (a Linux machine whose user has
the same name, uid and home directory as on the work machine). Standard library only.

    agy-device.py check              what this device has and lacks, as JSON
    agy-device.py mount              the work machine's files at ~/.clanker-agy/ct (sshfs)
    agy-device.py unmount
    agy-device.py run [agy args…]    agy in the current work directory ($CLANKER_AGY_CWD)
    agy-device.py idle               what a session's pane shows after agy has exited

agy runs unmodified, in a bubblewrap namespace:
- the work machine's directories (/home, /tmp, /ssd, /data, …) at their own paths;
- its host name; its shell, git, rg and gh are forwarders (agy-device-shim.py), so a
  command runs over there and never here;
- this device's own network, and its own agy: login, installation id, settings,
  conversations and cache are local (~/.gemini/antigravity-cli) and stay on this device.
  Only `brain` (notes, plans and transcripts, which commands read too) is the work
  machine's.
"""
import hashlib
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import time

HOME = os.path.expanduser("~")
BASE = os.path.join(HOME, ".clanker-agy")
CT = os.path.join(BASE, "ct")                  # the work machine's / (sshfs)
RUN = os.path.join(BASE, "run")                # runner.sock, forwarded by the tunnel
SHIMS = os.path.join(BASE, "shim")             # bash, git, rg, gh → agy-device-shim.py
TMP = os.path.join(BASE, "tmp")                # agy's own temp files and sockets
STATE = os.path.join(HOME, ".gemini", "antigravity-cli")
PANES = os.path.join(HOME, ".cache", "agy-state")
AGY = os.path.join(BASE, "bin", "agy")
IN_SOCK = "/run/clanker-agy"
# the device's own system: what agy and python need to run. Everything else at the top
# level of the work machine is shown as it is there.
OWN = ("usr", "bin", "sbin", "lib", "lib32", "lib64", "libx32", "etc", "proc", "sys", "dev", "run", "boot", "root",
       "lost+found")
SHARED_STATE = ("brain", "media_cas", "worktrees")
ETC_FROM_CT = ("hostname", "passwd", "group", "timezone", "os-release", "debian_version", "gitconfig")


def mounted(timeout=8):
    """(ok, why): the mount answers. A dead sshfs blocks, so it is asked from a child."""
    if not os.path.ismount(CT):
        return False, "not mounted"
    try:
        p = subprocess.run(["stat", "-c", "%u", CT + HOME], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"mounted, but no answer in {timeout} s (is the tunnel up?)"
    if p.returncode:
        return False, (p.stderr.strip() or "unreadable")[:200]
    if p.stdout.strip() != str(os.getuid()):
        return False, f"{HOME} over there belongs to uid {p.stdout.strip()}, here it is {os.getuid()}"
    return True, ""


def mount():
    ok, why = mounted()
    if ok:
        return True, "mounted"
    if why != "not mounted":
        unmount()
    for d in (CT, TMP, PANES, STATE):
        os.makedirs(d, mode=0o700, exist_ok=True)
    shim = os.path.join(SHIMS, "bash")
    opts = ["reconnect", "dir_cache=no", "attr_timeout=1", "entry_timeout=1", "negative_timeout=0",
            "idmap=none", f"ssh_command=/usr/bin/python3 {shim} --sftp"]
    env = dict(os.environ, CLANKER_TUNNEL_SOCK=os.path.join(RUN, "runner.sock"))
    p = subprocess.run(["sshfs", "work:/", CT, "-o", ",".join(opts)], capture_output=True, text=True,
                       env=env, timeout=60)
    if p.returncode:
        return False, "sshfs: " + (p.stderr.strip() or f"exit {p.returncode}")[:300]
    ok, why = mounted()
    return ok, why or "mounted"


def unmount():
    p = subprocess.run(["fusermount3", "-u", "-z", CT], capture_output=True, text=True)
    return p.returncode == 0, p.stderr.strip()


def ct_hostname():
    with open(CT + "/etc/hostname") as f:
        return f.read().strip()


def namespace(cwd):
    """The bwrap arguments (before the program)."""
    a = ["--tmpfs", "/", "--ro-bind", "/usr", "/usr", "--ro-bind", "/etc", "/etc"]
    for n in ("bin", "sbin", "lib", "lib32", "lib64"):
        if os.path.islink("/" + n):
            a += ["--symlink", os.readlink("/" + n), "/" + n]
        elif os.path.isdir("/" + n):
            a += ["--ro-bind", "/" + n, "/" + n]
    a += ["--unshare-pid", "--proc", "/proc", "--dev-bind", "/dev", "/dev", "--ro-bind", "/sys", "/sys", "--dir", "/run"]
    resolv = os.path.realpath("/etc/resolv.conf")
    if resolv.startswith("/run/"):
        a += ["--ro-bind-try", os.path.dirname(resolv), os.path.dirname(resolv)]
    for n in sorted(os.listdir(CT)):
        if n in OWN:
            continue
        p = os.path.join(CT, n)
        if os.path.islink(p):
            a += ["--symlink", os.readlink(p), "/" + n]
        elif os.path.isdir(p):
            a += ["--bind", p, "/" + n]
    for n in ETC_FROM_CT:
        src, dst = os.path.join(CT, "etc", n), os.path.join("/etc", n)
        if os.path.isfile(src) and not os.path.islink(src) and os.path.isfile(dst) and not os.path.islink(dst):
            a += ["--ro-bind", src, dst]
    # agy's own state on this device, over the work machine's; then what both share
    a += ["--bind", STATE, STATE, "--bind", PANES, PANES]
    for n in SHARED_STATE:
        if os.path.isdir(CT + os.path.join(STATE, n)):
            os.makedirs(os.path.join(STATE, n), exist_ok=True)
            a += ["--bind", CT + os.path.join(STATE, n), os.path.join(STATE, n)]
    for n in (".config/antigravity", ".cache/antigravity"):     # other places agy may keep its own state
        if os.path.isdir(os.path.join(CT + HOME, n)):
            own = os.path.join(BASE, "own", n)
            os.makedirs(own, mode=0o700, exist_ok=True)
            a += ["--bind", own, os.path.join(HOME, n)]
    a += ["--ro-bind", AGY, os.path.join(HOME, ".local", "bin", "agy")]
    a += ["--ro-bind", os.path.join(SHIMS, "bash"), "/usr/bin/bash", "--ro-bind", SHIMS, "/usr/local/bin"]
    a += ["--bind", RUN, IN_SOCK, "--bind", TMP, "/run/agy-tmp"]
    a += ["--unshare-uts", "--hostname", ct_hostname(), "--die-with-parent", "--chdir", cwd]
    return a


def environment():
    keep = ("TERM", "COLORTERM", "LANG", "TMUX_PANE", "CLANKER_SLOT", "COLUMNS", "LINES")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.update(HOME=HOME, USER=os.path.basename(HOME), LOGNAME=os.path.basename(HOME), SHELL="/bin/bash",
               PATH=f"{HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin", TMPDIR="/run/agy-tmp",
               CLANKER_TUNNEL_SOCK=IN_SOCK + "/runner.sock",
               AGY_CLI_DISABLE_AUTO_UPDATE="true")       # its binary is read-only in there
    return env


def run(args):
    cwd = os.environ.get("CLANKER_AGY_CWD") or HOME
    ok, why = mount()
    if not ok:
        sys.exit(f"agy not started: the work machine's files are not here: {why}")
    if not os.path.isdir(CT + cwd):
        sys.exit(f"agy not started: no directory {cwd} on the work machine")
    argv = ["agy"] + namespace(cwd) + ["--", os.path.join(HOME, ".local", "bin", "agy")] + args
    # argv[0] = agy: tmux names the pane by it, and clanker knows a running agy by that name
    os.execve(shutil.which("bwrap"), argv, environment())


def install_mark():
    """A hash of this device's own installation id: clanker compares it with the work machine's."""
    try:
        with open(os.path.join(STATE, "installation_id"), "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def check():
    out = {"uid": os.getuid(), "user": os.path.basename(HOME), "home": HOME, "python": sys.version.split()[0],
           "hostname": socket.gethostname(), "machine": os.uname().machine,
           "missing": [c for c in ("bwrap", "sshfs", "fusermount3", "tmux", "curl", "git") if not shutil.which(c)],
           "install": install_mark(), "agy": None, "signed_in": os.path.exists(os.path.join(STATE, "antigravity-oauth-token"))}
    if not os.path.exists("/dev/fuse"):
        out["missing"].append("/dev/fuse")
    if os.path.exists(AGY):
        try:
            out["agy"] = subprocess.run([AGY, "--version"], capture_output=True, text=True, timeout=20,
                                        stdin=subprocess.DEVNULL).stdout.strip()[:80]
        except (OSError, subprocess.TimeoutExpired) as e:
            out["agy_error"] = type(e).__name__
    t = time.monotonic()
    out["mount"], out["mount_why"] = mounted()
    out["mount_ms"] = round(1000 * (time.monotonic() - t))
    print(json.dumps(out))


def idle():
    """The pane stays after agy exits. Enter opens a shell on the work machine."""
    env = dict(os.environ, CLANKER_TUNNEL_SOCK=os.path.join(RUN, "runner.sock"))
    cwd = os.environ.get("CLANKER_AGY_CWD") or HOME
    while True:
        try:
            input(f"\nagy has exited. Enter: a shell in {cwd} on the work machine. ")
        except (EOFError, KeyboardInterrupt):
            time.sleep(0.5)
            continue
        subprocess.run([sys.executable, os.path.join(SHIMS, "bash"), "-c", f"cd {shlex.quote(cwd)}; exec bash -l"],
                       cwd="/", env=env)


def main(argv):
    if argv[:1] == ["run"]:
        run(argv[1:])
    elif argv == ["idle"]:
        idle()
    elif argv == ["check"]:
        check()
    elif argv in (["mount"], ["unmount"]):
        ok, why = (mount if argv == ["mount"] else unmount)()
        print(why or ("ok" if ok else "failed"))
        return 0 if ok else 1
    else:
        sys.exit(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
