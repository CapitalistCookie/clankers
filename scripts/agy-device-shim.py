#!/usr/bin/python3
"""The shell of an agy that runs on a device: every command goes to the machine whose
work it does (docs/AGY-ACCOUNTS.md; the far end is scripts/agy-ct-runner.py).

It stands in for `bash` (and git, rg, gh) inside agy's namespace on the device, so a
command never runs on the device itself: with no tunnel it FAILS, it does not fall
back. Same arguments, directory, terminal, exit code and signals as the real program.
Standard library only.

    agy-device-shim.py --sftp [ssh arguments, ignored]   sshfs's ssh_command

CLANKER_TUNNEL_SOCK: the forwarded socket (default /run/clanker-agy/runner.sock).
CLANKER_TUNNEL_WAIT: s to wait for the tunnel before a NEW command fails (default 60).
A command that already runs waits for the tunnel as long as it takes: it goes on over
there, and its output is complete when the connection is back.
"""
import json
import os
import select
import signal
import socket
import struct
import sys
import termios
import time
import tty
import uuid

HEAD = struct.Struct(">cI")
DOWN = 255                # ssh's own exit code for "no connection"
# What agy sets for its commands and they need. Its ANTIGRAVITY_* variables are not sent:
# the address and token of its own local server, and ids that mean something to it only.
ENV_KEEP = ("GIT_EDITOR", "GIT_PAGER", "PAGER", "TERM", "COLORTERM",
            "COLUMNS", "LINES", "LANG", "CLANKER_SLOT")


def sock_path():
    return os.environ.get("CLANKER_TUNNEL_SOCK") or "/run/clanker-agy/runner.sock"


def here():
    """The working directory; its old path when it was removed (the runner refuses it)."""
    try:
        return os.getcwd()
    except FileNotFoundError:
        return os.environ.get("PWD") or "/"


def frame(kind, data=b""):
    if isinstance(data, dict):
        data = json.dumps(data).encode()
    return HEAD.pack(kind, len(data)) + data


def recv_exact(s, n):
    buf = bytearray()
    while len(buf) < n:
        b = s.recv(n - len(buf))
        if not b:
            raise ConnectionError("closed")
        buf += b
    return bytes(buf)


def recv_frame(s):
    kind, n = HEAD.unpack(recv_exact(s, HEAD.size))
    return kind, recv_exact(s, n) if n else b""


def connect(hello):
    """A connection that has answered `hello`, and its answer. ssh accepts on the
    forwarded socket even when the far end is gone, so only an answer counts."""
    s = socket.socket(socket.AF_UNIX)
    try:
        s.settimeout(20)
        s.connect(sock_path())
        s.sendall(frame(b"H", hello))
        kind, body = recv_frame(s)
        s.settimeout(None)
        return s, kind, json.loads(body or b"{}")
    except BaseException:
        s.close()
        raise


def write_all(fd, data):
    while data:
        data = data[os.write(fd, data):]


def watchdog(jid):
    """A process in its own session that outlives a SIGKILL of this one (agy cancels a
    task by killing its group) and then stops the command over there. Returns the pipe
    end to write to on a normal end."""
    r, w = os.pipe()
    if os.fork():
        os.close(r)
        return w
    os.setsid()
    os.close(w)
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(null, fd)                     # agy waits for EOF on these: never hold them
    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, signal.SIG_IGN)
    if os.read(r, 1):
        os._exit(0)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for _ in range(300):                  # 10 minutes of a tunnel that is down
            try:
                s, _k, _b = connect({"op": "signal", "id": jid, "sig": int(sig),
                                      "forget": sig == signal.SIGKILL})
                s.close()
                break
            except (OSError, ValueError):
                time.sleep(2)
        time.sleep(3)
    os._exit(0)


class Client:
    def __init__(self, argv):
        self.id = uuid.uuid4().hex
        self.tty = os.isatty(0) and os.isatty(1)
        self.hello = {"op": "run", "id": self.id, "argv": argv, "cwd": here(), "tty": self.tty,
                      "env": {k: os.environ[k] for k in ENV_KEEP if k in os.environ}}
        self.saved = None
        if self.tty:
            self.saved = termios.tcgetattr(0)
            t = [list(x) if isinstance(x, list) else x for x in self.saved]
            t[6] = [c[0] if isinstance(c, bytes) else c for c in t[6]]
            self.hello.update(self.size(), termios=t)
        self.got = 0              # bytes of the runner's frames fully handled
        self.sent = bytearray()   # stdin read here that the runner has not confirmed
        self.base = 0             # offset of self.sent[0]
        self.eof = False
        self.pending = []         # signals and window sizes to pass on
        self.sock = None

    @staticmethod
    def size():
        try:
            c, r = os.get_terminal_size(0)
            return {"rows": r, "cols": c}
        except OSError:
            return {"rows": 24, "cols": 80}

    def attach(self, first):
        wait = float(os.environ.get("CLANKER_TUNNEL_WAIT") or 60)
        end, pause = time.monotonic() + wait, 0.1
        while True:
            try:
                s, kind, body = connect(dict(self.hello, offset=self.got, attach=not first))
                break
            except (OSError, ValueError) as e:
                if first and time.monotonic() > end:
                    self.fail(f"the tunnel to the work machine is down ({e}); the command did not run")
                time.sleep(pause)
                pause = min(2, pause * 1.6)
        if kind != b"A":
            self.fail(body.get("error", "refused"))
        off = body.get("in_off", 0)
        self.sent, self.base = self.sent[off - self.base:], off
        self.sock = s
        if self.sent:
            s.sendall(frame(b"I", struct.pack(">Q", off) + bytes(self.sent)))
        if self.eof:
            s.sendall(frame(b"E"))

    def fail(self, why):
        self.restore()
        os.write(2, f"clanker: {why}\n".encode())
        self.leave(DOWN)

    def restore(self):
        if self.saved:
            try:
                termios.tcsetattr(0, termios.TCSADRAIN, self.saved)
            except termios.error:
                pass

    def leave(self, code):
        try:
            os.write(self.dog, b"x")
        except (OSError, AttributeError):
            pass
        os._exit(code)

    def run(self):
        self.dog = watchdog(self.id)
        rs, ws = os.pipe()
        os.set_blocking(ws, False)
        signal.set_wakeup_fd(ws, warn_on_full_buffer=False)
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT, signal.SIGWINCH,
                    signal.SIGUSR1, signal.SIGUSR2):
            signal.signal(sig, lambda *_: None)
        self.attach(first=True)
        if self.tty:
            tty.setraw(0, termios.TCSANOW)
        while True:
            try:
                self.loop(rs)
            except (ConnectionError, OSError):
                self.sock.close()
                self.attach(first=False)

    def loop(self, rs):
        buf = bytearray()
        while True:
            fds = [self.sock, rs] + ([] if self.eof else [0])
            ready = select.select(fds, [], [])[0]
            if rs in ready:
                for n in os.read(rs, 64):
                    if n == signal.SIGWINCH:
                        if self.tty:
                            self.sock.sendall(frame(b"W", self.size()))
                    else:
                        self.sock.sendall(frame(b"S", {"sig": n}))
            if 0 in ready:
                try:
                    b = os.read(0, 65536)
                except OSError:
                    b = b""
                if b:
                    off = self.base + len(self.sent)
                    self.sent += b
                    self.sock.sendall(frame(b"I", struct.pack(">Q", off) + b))
                else:
                    self.eof = True
                    self.sock.sendall(frame(b"E"))
            if self.sock in ready:
                b = self.sock.recv(262144)
                if not b:
                    raise ConnectionError("closed")
                buf += b
                while len(buf) >= HEAD.size:
                    kind, n = HEAD.unpack_from(buf)
                    if len(buf) < HEAD.size + n:
                        break
                    body = bytes(buf[HEAD.size:HEAD.size + n])
                    del buf[:HEAD.size + n]
                    self.got += HEAD.size + n
                    self.handle(kind, body)

    def handle(self, kind, body):
        try:
            if kind == b"O":
                write_all(1, body)
            elif kind == b"R":
                write_all(2, body)
        except OSError:
            # nobody reads our output any more: as for a local command, SIGPIPE
            self.sock.sendall(frame(b"S", {"sig": int(signal.SIGPIPE)}))
        if kind == b"X":
            r = json.loads(body)
            try:
                self.sock.sendall(frame(b"D"))
            except OSError:
                pass
            self.restore()
            if "signal" in r:
                self.end_by(r["signal"])
            self.leave(r.get("code", 1))

    def end_by(self, sig):
        """End as the command did: by the same signal, so agy reads the same status."""
        try:
            os.write(self.dog, b"x")
            signal.signal(sig, signal.SIG_DFL)
        except OSError:
            pass
        os.kill(os.getpid(), sig)
        time.sleep(0.2)
        os._exit(128 + sig)


def sftp():
    """stdin/stdout ⇄ an sftp-server over there, for sshfs."""
    s, kind, body = connect({"op": "sftp"})
    if kind != b"A":
        sys.exit("clanker: " + body.get("error", "refused"))
    while True:
        ready = select.select([0, s], [], [])[0]
        if 0 in ready:
            b = os.read(0, 262144)
            if not b:
                return
            s.sendall(b)
        if s in ready:
            b = s.recv(262144)
            if not b:
                return
            write_all(1, b)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--sftp"]:
        sftp()
    else:
        Client([os.path.basename(sys.argv[0])] + sys.argv[1:]).run()
