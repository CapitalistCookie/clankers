#!/usr/bin/env python3
# distribution source: synced to ~/.claude/hooks by clanker sync (do not edit the installed copy)
"""PreToolUse(Bash) guard — never kill the box's tmux server or all of its sessions.

Incident 2026-11-20 08:04:36Z: a session ran `TMUX_TMPDIR=<scratch> tmux kill-server` to stop
a private test server. Its shell was inside the live tmux, and tmux takes the socket from
$TMUX before TMUX_TMPDIR, so the LIVE server died: every session on the box, 13 Claude
sessions and the build monitors with it.

Denied (permissionDecision: deny), whatever environment the command sets:
- `tmux … kill-server` and `tmux … kill-session -a`, unless that tmux names a private
  server with `-S <socket>` or `-L <name>` that is not the default and not $TMUX's;
- `pkill` / `killall` / `kill $(pgrep|pidof …)` whose target mentions tmux;
- `systemctl stop|kill|restart` of a unit whose name mentions tmux.
`tmux kill-session -t <one session>` stays allowed (clanker close and people use it).

A private tmux server is addressed ONLY by `tmux -S <socket>` (or `-L <name>`):
TMUX_TMPDIR=… and `env -u TMUX` are not accepted as proof, the first is exactly what failed.
An internal failure fails open and lands in the hook-error log.
"""
# ---- hook-error log: the same block in every clanker python hook ----------------
# A failure that the hook swallows (the hook stays fail-open for the session)
# appends one JSON line {ts, hook, session_id, cwd, rc, stderr_tail} to
# $CLANKER_DATA/raw/health/hook-errors-<UTC day>.jsonl (default /data/clanker),
# where `clanker doctor --harness` counts it. hook_err never raises, never
# blocks and never writes to stdout. Usage: hook_err(rc, step, error text or
# exception); stderr_tail is "<step>: " plus the end of the text (of the
# traceback, for an exception), 300 characters at most. Set
# HOOK_ERR["session_id"] and HOOK_ERR["cwd"] once the payload is parsed; a
# script read from stdin has no __file__ and sets HOOK_ERR["hook"] as well.
import os as _he_os
import sys as _he_sys

HOOK_ERR = {"hook": _he_os.path.basename(globals().get("__file__") or "") or "?",
            "session_id": "", "cwd": ""}


def hook_err(rc, step, err=""):
    try:
        import json
        import time
        import traceback
        if isinstance(err, BaseException):
            err = "".join(traceback.format_exception(type(err), err, err.__traceback__))
        step, err = str(step), str(err or "").strip()
        room = 298 - len(step)
        msg = (step + ": " + err[-room:]) if err and room > 0 else step
        try:
            cwd = HOOK_ERR.get("cwd") or _he_os.getcwd()
        except OSError:
            cwd = ""
        rc = int(rc) if str(rc).lstrip("-").isdigit() else 1
        now = time.gmtime()
        d = _he_os.path.join(_he_os.environ.get("CLANKER_DATA") or "/data/clanker",
                             "raw", "health")
        _he_os.makedirs(d, exist_ok=True)
        row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", now),
               "hook": str(HOOK_ERR.get("hook") or "?"),
               "session_id": str(HOOK_ERR.get("session_id") or ""), "cwd": str(cwd),
               "rc": rc, "stderr_tail": msg[:300]}
        path = _he_os.path.join(d, "hook-errors-" + time.strftime("%Y-%m-%d", now) + ".jsonl")
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except Exception:
        pass
# ---- end of hook-error log --------------------------------------------------------

import json
import re
import shlex
import sys

INCIDENT = ("2026-11-20: `TMUX_TMPDIR=<dir> tmux kill-server` inside the live tmux killed the box's "
            "server ($TMUX wins over TMUX_TMPDIR) and every session with it")
HOWTO = ("A private test server: start AND stop it with an explicit socket, `tmux -S <dir>/sock …` "
         "(or `-L <name>`); one session: `tmux kill-session -t =<name>`.")
# shell words that can stand before a command in a segment (`for …; do tmux kill-server; done`)
KEYWORDS = {"do", "then", "else", "elif", "if", "while", "until", "!", "{", "(", "time"}
WRAPPERS = {"sudo", "env", "command", "exec", "nohup", "timeout", "nice", "ionice", "stdbuf", "setsid",
            "time", "builtin"}
# tmux options that take an argument (tmux 3.5a: tmux [-2CDlNuVv] [-c cmd] [-f file] [-L name]
# [-S socket-path] [-T features] [command …])
TMUX_ARG_OPTS = {"-c", "-f", "-L", "-S", "-T"}


def _words(segment):
    try:
        return shlex.split(segment, comments=True)
    except ValueError:
        return segment.split()


def _strip_prefix(words):
    """Drop env assignments and wrapper commands (sudo, env, timeout 5, …) before the command."""
    i = 0
    while i < len(words):
        w = words[i]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w) or w in KEYWORDS:
            i += 1
        elif os_base(w) in WRAPPERS:
            i += 1
            while i < len(words) and (words[i].startswith("-") or re.match(r"^[0-9.]+[smhd]?$", words[i])):
                i += 2 if words[i] in ("-u", "-g", "-k", "-s", "-n", "-c", "-C") else 1
        else:
            break
    return words[i:]


def os_base(w):
    return w.rsplit("/", 1)[-1]


def live_sockets():
    """The sockets that are the live server: $TMUX's, and the default path."""
    out = set()
    t = _he_os.environ.get("TMUX", "")
    if t:
        out.add(t.split(",", 1)[0])
    uid = _he_os.getuid()
    for base in {_he_os.environ.get("TMUX_TMPDIR") or "/tmp", "/tmp"}:
        out.add(_he_os.path.join(base, f"tmux-{uid}", "default"))
    return {_he_os.path.realpath(p) if _he_os.path.exists(p) else p for p in out}


def tmux_verdict(words):
    """None when allowed, else the reason. words start at the tmux command itself."""
    sock = name = None
    i = 1
    while i < len(words) and words[i].startswith("-") and words[i] != "--":
        w = words[i]
        if w in TMUX_ARG_OPTS and i + 1 < len(words):
            if w == "-S":
                sock = words[i + 1]
            elif w == "-L":
                name = words[i + 1]
            i += 2
            continue
        if w[:2] in ("-S", "-L") and len(w) > 2:
            sock, name = (w[2:], name) if w.startswith("-S") else (sock, w[2:])
        i += 1
    if i < len(words) and words[i] == "--":
        i += 1
    # every command of a tmux line (`tmux a \; kill-server`, `tmux a ';' kill-server`)
    cmds, cur = [], []
    for w in words[i:]:
        if w == "__TMUXSEP__":
            cmds.append(cur)
            cur = []
        else:
            cur.append(w)
    cmds.append(cur)
    bad = None
    for c in cmds:
        if not c:
            continue
        sub = c[0]
        if sub.startswith("kill-ser"):
            bad = "tmux kill-server"
        elif sub.startswith("kill-ses") and "-a" in c[1:]:
            bad = "tmux kill-session -a (every other session)"
    if not bad:
        return None
    private = False
    if sock:
        p = _he_os.path.realpath(_he_os.path.expanduser(sock))
        private = p not in live_sockets()
    elif name:
        private = name != "default"
    if private:
        return None
    return (f"BLOCKED: `{bad}` reaches the box's LIVE tmux server — every session on it dies "
            f"({INCIDENT}). This tmux names no private socket (-S <path> or -L <name>); "
            f"TMUX_TMPDIR does not count. {HOWTO}")


# A heredoc body is data unless a shell (or ssh, tmux, eval) reads it: `python3 - <<'EOF'`,
# `cat > f <<EOF` and a commit message that mention the incident are not commands (the first
# version of this gate blocked the lesson that records it, 2026-11-20).
HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
SHELL_READERS = {"bash", "sh", "zsh", "dash", "ksh", "ssh", "tmux", "eval", "source", ".", "xargs"}
PUNCT = ";&|()\n"
SUBST = re.compile(r"`([^`]*)`|\$\(([^()]*)\)")


def strip_heredocs(cmd):
    lines, out, i = cmd.split("\n"), [], 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        m = HEREDOC.search(line)
        if not m:
            i += 1
            continue
        owner = _strip_prefix(_words(re.split(r"\|\||&&|[;|]", line[:m.start()])[-1].strip()))
        reader = os_base(owner[0]) if owner else ""
        j, body = i + 1, []
        while j < len(lines) and lines[j].strip() != m.group(2):
            body.append(lines[j])
            j += 1
        if reader in SHELL_READERS:
            out.extend(body)              # a shell runs it: check it like the command line
        i = j + 1
    return "\n".join(out)


def segments(cmd):
    """The simple commands of a command line, as word lists: quotes kept whole (a quoted
    `tmux kill-server` is an argument, not a command), split at ; & | ( ) and newlines."""
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=PUNCT)
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    lex.commenters = "#"
    seg, out = [], []
    try:
        for tok in lex:
            if tok and set(tok) <= set(PUNCT):
                if seg:
                    out.append(seg)
                seg = []
            else:
                seg.append(tok)
    except ValueError:                    # unbalanced quotes: the plain split, stricter
        return [_words(x) for x in re.split(r"[;&|\n()`]", cmd)]
    if seg:
        out.append(seg)
    return out


def verdict(cmd, depth=0):
    if "tmux" not in cmd:
        return None
    cmd = strip_heredocs(cmd)
    if "tmux" not in cmd:
        return None
    # what a command substitution runs ("$(tmux kill-server)" inside double quotes runs too;
    # inside single quotes nothing runs, so single-quoted text is left out of this scan)
    scan = re.sub(r"'[^']*'", "''", cmd)
    if depth < 3:
        for m in SUBST.finditer(scan):
            r = verdict(m.group(1) or m.group(2) or "", depth + 1)
            if r:
                return r
    # tmux's own command separator (\; or a quoted ;) must not split the line like a shell ;
    cmd_t = re.sub(r"\\;|';'|\";\"", " __TMUXSEP__ ", cmd)
    for seg in segments(cmd_t):
        words = _strip_prefix([w.lstrip("`$") for w in seg if w.lstrip("`$")])
        if not words:
            continue
        head = os_base(words[0])
        if head == "tmux":
            r = tmux_verdict(words)
            if r:
                return r
        elif head in ("pkill", "killall") and any("tmux" in w for w in words[1:]):
            return (f"BLOCKED: `{head}` aimed at tmux can kill the box's tmux server and every session "
                    f"on it ({INCIDENT}). {HOWTO}")
        elif head == "systemctl" and any(w in ("stop", "kill", "restart") for w in words[1:]) \
                and any("tmux" in w for w in words[1:]):
            return f"BLOCKED: `systemctl` stop/kill/restart of a tmux unit ends every session in it. {HOWTO}"
    # kill $(pgrep tmux) / kill `pidof tmux`: the substitution is split off above, so look whole
    # (heredoc bodies that are data are already gone from cmd; single-quoted text runs nothing)
    if re.search(r"\bkill\b[^;&|\n]*(\$\(|`)\s*(pgrep|pidof)\b[^)`]*tmux", scan):
        return f"BLOCKED: `kill` of tmux pids found by pgrep/pidof can kill the box's tmux server ({INCIDENT}). {HOWTO}"
    return None


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception as e:
        hook_err(1, "parse hook input", e)
        return 0
    if not isinstance(payload, dict):
        hook_err(1, "parse hook input", "payload is not a JSON object")
        return 0
    HOOK_ERR.update(session_id=str(payload.get("session_id") or ""), cwd=str(payload.get("cwd") or ""))
    if (payload.get("tool_name") or "") not in ("Bash", ""):
        return 0
    cmd = (payload.get("tool_input") or {}).get("command") or ""
    why = verdict(cmd)
    if why:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                 "permissionDecision": "deny",
                                                 "permissionDecisionReason": why}}))
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--check":       # tmux-server-guard.py --check '<command>'
        print(verdict(" ".join(sys.argv[2:])) or "allowed")
        sys.exit(0)
    try:
        rc = main()
    except Exception as e:                  # our bug: fail open, visibly
        hook_err(1, "main", e)
        rc = 0
    sys.exit(rc)
