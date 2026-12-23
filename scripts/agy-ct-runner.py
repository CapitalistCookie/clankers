#!/usr/bin/env python3
"""The far end of an agy device tunnel: runs commands and serves files on the machine
whose work the device's agy does (docs/AGY-ACCOUNTS.md).

agy for another account runs on a device (a Linux VM on a Mac, any Linux box). Its
shell there is scripts/agy-device-shim.py, which sends every command here through a
forwarded unix socket; sshfs on the device gets its sftp stream from here too.
Standard library only; holds no credential and no clanker state.

    agy-ct-runner.py serve DIR     listen on DIR/runner.sock (one runner per DIR)
    agy-ct-runner.py ping DIR      exit 0 and print the version when one answers

A command outlives its connection: its output is spooled in DIR/jobs/<id>.out, so a
client that lost the network attaches again and continues at the byte it had. A
client that is killed (agy cancels a task) sends a signal through its watchdog, so
a cancelled command does not run on.

Wire format, both ways: 1 byte kind, 4 bytes length (big endian), payload.
  client → runner   H hello (JSON, first)   I stdin: 8 bytes offset + data   E stdin ends
                    S signal (JSON {sig})   W window size (JSON {rows, cols})   D done: spool may go
  runner → client   A accepted (JSON {in_off})   F refused (JSON {error})
                    O stdout   R stderr   X exit (JSON {code} or {signal})
"""
import fcntl
import json
import os
import pty
import signal
import socket
import struct
import subprocess
import sys
import termios
import threading
import time

VERSION = "1"
HEAD = struct.Struct(">cI")
MAX_FRAME = 16 * 1024 * 1024
KEEP_S = 24 * 3600       # s: the output of an ended command whose client never came back for it
DRAIN_S = 0.3            # s: output still in the pipe after the command's own process exits
SFTP_SERVERS = ("/usr/lib/openssh/sftp-server", "/usr/libexec/openssh/sftp-server", "/usr/lib/ssh/sftp-server")


def recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        b = sock.recv(n - len(buf))
        if not b:
            raise ConnectionError("closed")
        buf += b
    return bytes(buf)


def recv_frame(sock):
    kind, n = HEAD.unpack(recv_exact(sock, HEAD.size))
    if n > MAX_FRAME:
        raise ConnectionError("frame too large")
    return kind, recv_exact(sock, n) if n else b""


def frame(kind, data=b""):
    if isinstance(data, dict):
        data = json.dumps(data).encode()
    return HEAD.pack(kind, len(data)) + data


class Job:
    """One command: its process, its spooled output frames, its stdin offset."""

    def __init__(self, jid, hello, root):
        self.id = jid
        self.spool = os.path.join(root, "jobs", jid + ".out")
        self.cond = threading.Condition()
        self.size = 0
        self.done = False
        self.done_at = None
        self.in_off = 0
        self.in_buf = bytearray()
        self.in_eof = False
        self.tty = bool(hello.get("tty"))
        # 0600 (a command may print a secret), without a umask its children would inherit
        self.out = open(os.open(self.spool, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb", buffering=0)
        env = job_env(hello.get("env") or {}, root)
        cwd = hello.get("cwd") or os.path.expanduser("~")
        argv = [str(a) for a in hello["argv"]]
        self.master = None
        try:
            if self.tty:
                self.master, slave = pty.openpty()
                self.winsize(hello.get("rows") or 24, hello.get("cols") or 80)
                set_termios(slave, hello.get("termios"))
                # setsid --ctty: its own session with the pty as controlling terminal, as
                # agy gives its commands, without running Python between fork and exec
                self.proc = subprocess.Popen(["setsid", "--ctty"] + argv, stdin=slave, stdout=slave,
                                             stderr=slave, cwd=cwd, env=env)
                os.close(slave)
                self.in_fd = self.master
                outs = [(self.master, b"O")]
            else:
                self.proc = subprocess.Popen(["setsid"] + argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                             stderr=subprocess.PIPE, cwd=cwd, env=env)
                self.in_fd = self.proc.stdin.fileno()
                outs = [(self.proc.stdout.fileno(), b"O"), (self.proc.stderr.fileno(), b"R")]
        except BaseException:
            self.out.close()
            os.unlink(self.spool)             # this job's own empty spool: nothing ran
            if self.master is not None:
                os.close(self.master)
            raise
        self.pumps = [threading.Thread(target=self._pump, args=o, daemon=True) for o in outs]
        for t in self.pumps:
            t.start()
        threading.Thread(target=self._stdin, daemon=True).start()
        threading.Thread(target=self._wait, daemon=True).start()

    def _emit(self, kind, data):
        with self.cond:
            if self.done:
                return                        # a background child that kept the pipe: drained, not kept
            b = frame(kind, data)
            self.out.write(b)
            self.size += len(b)
            if kind == b"X":
                self.done = True
                self.done_at = time.time()
                self.out.close()
            self.cond.notify_all()

    def _pump(self, fd, kind):
        while True:
            try:
                b = os.read(fd, 65536)
            except OSError:                   # a pty whose last holder is gone reads EIO
                return
            if not b:
                return
            self._emit(kind, b)

    def _wait(self):
        rc = self.proc.wait()
        end = time.monotonic() + DRAIN_S
        for t in self.pumps:
            t.join(max(0, end - time.monotonic()))
        self._emit(b"X", {"signal": -rc} if rc < 0 else {"code": rc})
        with self.cond:
            self.cond.notify_all()

    def _stdin(self):
        while True:
            with self.cond:
                while not self.in_buf and not self.in_eof and not self.done:
                    self.cond.wait()
                if self.done:
                    return
                chunk, self.in_buf = bytes(self.in_buf), bytearray()
                eof = self.in_eof and not chunk
            try:
                while chunk:
                    chunk = chunk[os.write(self.in_fd, chunk):]
                if eof:
                    if self.tty:
                        os.write(self.in_fd, b"\x04")
                    else:
                        self.proc.stdin.close()
                    return
            except (OSError, ValueError):     # the command closed its stdin
                return

    def feed(self, off, data):
        """stdin bytes at offset `off`; what was already received is skipped."""
        with self.cond:
            data = data[max(0, self.in_off - off):]
            self.in_buf += data
            self.in_off += len(data)
            self.cond.notify_all()

    def end_stdin(self):
        with self.cond:
            self.in_eof = True
            self.cond.notify_all()

    def winsize(self, rows, cols):
        if self.master is not None:
            fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", int(rows), int(cols), 0, 0))

    def signal(self, sig):
        if not self.done:
            try:
                os.killpg(self.proc.pid, int(sig))   # setsid: the command's group is its own pid
            except (ProcessLookupError, PermissionError):
                pass

    def stream(self, sock, off):
        """Send the spool from byte `off`, following it until the exit frame is sent."""
        with open(self.spool, "rb") as f:
            f.seek(off)
            while True:
                b = f.read(262144)
                if b:
                    sock.sendall(b)
                    off += len(b)
                    continue
                with self.cond:
                    if self.size > off:
                        continue
                    if self.done:
                        return
                    self.cond.wait()


def set_termios(fd, t):
    """The device pty's settings on this pty, so echo and line editing match."""
    if not t:
        return
    try:
        cc = [bytes([c]) if i not in (termios.VMIN, termios.VTIME) else c for i, c in enumerate(t[6])]
        termios.tcsetattr(fd, termios.TCSANOW, t[:6] + [cc])
    except (termios.error, TypeError, ValueError, IndexError):
        pass


def job_env(sent, root):
    """This machine's own environment plus the few variables the device may set."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SSH_", "TMUX"))}
    env.update({str(k): str(v) for k, v in sent.items()})
    # `agy` started by a command would run on this machine's own login and address
    env["PATH"] = os.path.join(root, "bin") + ":" + env.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    return env


class Runner:
    def __init__(self, root):
        self.root = root
        self.jobs = {}
        self.lock = threading.Lock()

    def handle(self, sock):
        try:
            kind, body = recv_frame(sock)
            hello = json.loads(body) if kind == b"H" else {}
            op = hello.get("op")
            if op == "ping":
                live = sum(1 for j in self.jobs.values() if not j.done)
                sock.sendall(frame(b"A", {"version": VERSION, "running": live, "pid": os.getpid()}))
            elif op == "sftp":
                self.sftp(sock)
            elif op == "run":
                self.run(sock, hello)
            elif op == "signal":
                j = self.jobs.get(str(hello.get("id")))
                if j:
                    j.signal(hello.get("sig") or signal.SIGTERM)
                sock.sendall(frame(b"A", {"found": bool(j)}))
                if j and hello.get("forget"):  # its client is gone: nobody will read the rest
                    with j.cond:
                        j.cond.wait_for(lambda: j.done, timeout=10)
                    if j.done:
                        self.drop(j)
            else:
                sock.sendall(frame(b"F", {"error": f"unknown request {op!r}"}))
        except (ConnectionError, OSError, ValueError, KeyError):
            pass
        finally:
            sock.close()

    def sftp(self, sock):
        srv = next((p for p in SFTP_SERVERS if os.path.exists(p)), None)
        if not srv:
            sock.sendall(frame(b"F", {"error": "no sftp-server on this machine"}))
            return
        sock.sendall(frame(b"A", {}))
        subprocess.Popen([srv], stdin=sock.fileno(), stdout=sock.fileno(), stderr=subprocess.DEVNULL).wait()

    def run(self, sock, hello):
        jid = str(hello["id"])
        if not jid.replace("-", "").isalnum():
            raise ValueError("bad id")
        with self.lock:
            job = self.jobs.get(jid)          # known: the client attaches again
            if job is None:
                if hello.get("attach"):
                    sock.sendall(frame(b"F", {"error": "the runner restarted: this command's result is lost"}))
                    return
                try:
                    job = self.jobs[jid] = Job(jid, hello, self.root)
                except (OSError, ValueError) as e:
                    sock.sendall(frame(b"F", {"error": f"{type(e).__name__}: {e}"}))
                    return
        sock.sendall(frame(b"A", {"in_off": job.in_off}))
        threading.Thread(target=self.stream, args=(job, sock, int(hello.get("offset") or 0)), daemon=True).start()
        while True:
            kind, body = recv_frame(sock)     # a lost connection ends this thread, not the command
            if kind == b"I":
                job.feed(struct.unpack(">Q", body[:8])[0], body[8:])
            elif kind == b"E":
                job.end_stdin()
            elif kind == b"S":
                job.signal(json.loads(body)["sig"])
            elif kind == b"W":
                w = json.loads(body)
                job.winsize(w["rows"], w["cols"])
            elif kind == b"D" and job.done:
                self.drop(job)                # the client has every byte of it
                return

    def sweep(self):
        while True:
            time.sleep(600)
            for j in list(self.jobs.values()):
                if j.done and time.time() - j.done_at > KEEP_S:
                    self.drop(j)

    def drop(self, job):
        with self.lock:
            if self.jobs.pop(job.id, None):
                os.unlink(job.spool)

    @staticmethod
    def stream(job, sock, off):
        try:
            job.stream(sock, off)
        except (OSError, ValueError):
            pass


STUB = """#!/bin/sh
echo "agy does not start from a command in this session: it would use this machine's own login." >&2
exit 1
"""


def serve(root):
    os.makedirs(os.path.join(root, "jobs"), mode=0o700, exist_ok=True)
    os.makedirs(os.path.join(root, "bin"), mode=0o700, exist_ok=True)
    os.chmod(root, 0o700)
    lk = open(os.path.join(root, "lock"), "w")
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("a runner already serves this directory", file=sys.stderr)
        return 3
    stub = os.path.join(root, "bin", "agy")
    with open(stub, "w") as f:
        f.write(STUB)
    os.chmod(stub, 0o755)
    path = os.path.join(root, "runner.sock")
    if os.path.exists(path):
        os.unlink(path)                       # ours: the lock says no runner holds it
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(path)
    os.chmod(path, 0o600)
    srv.listen(128)
    r = Runner(root)
    threading.Thread(target=r.sweep, daemon=True).start()
    print("ready", flush=True)
    while True:
        c, _ = srv.accept()
        threading.Thread(target=r.handle, args=(c,), daemon=True).start()


def ping(root):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(5)
    try:
        s.connect(os.path.join(root, "runner.sock"))
        s.sendall(frame(b"H", {"op": "ping"}))
        _k, body = recv_frame(s)
    except (OSError, ConnectionError) as e:
        print(f"no runner: {e}", file=sys.stderr)
        return 1
    print(body.decode())
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("serve", "ping"):
        sys.exit(__doc__)
    sys.exit((serve if sys.argv[1] == "serve" else ping)(os.path.expanduser(sys.argv[2])))
