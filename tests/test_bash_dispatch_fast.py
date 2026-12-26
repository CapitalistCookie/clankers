"""The fast path of the Bash dispatcher (hooks/harness/pretooluse-bash-dispatch.sh): a payload that concerns no gate ends
without jq, and one that jq refuses still gets its exit 2 (2026-12-24: a stray \\n between two fields once passed)."""
import json
import os
import resource
import subprocess

import pytest

HOOK = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hooks", "harness", "pretooluse-bash-dispatch.sh")
OK = json.dumps({"session_id": "s", "tool_name": "Bash", "tool_input": {"command": 'ls "a b" \\ \n é', "timeout": 5}, "x": {"y": None}},
                ensure_ascii=False, separators=(",", ":"))


GATES = (
    "check-compute.sh", "gpu-vm-guard.py", "pre-commit-verification.sh",
    "ssh-tunnel-port-guard.py", "tmux-server-guard.py", "daemon-shell-guard.py",
)


def call(payload, tmp_path, answer="exit 0", **more):
    """The hook with stand-in gates; each writes its name and its stdin to a file, then does `answer` (sh)."""
    fake, hooks = tmp_path / "bin", tmp_path / "hooks"
    fake.mkdir(exist_ok=True)
    hooks.mkdir(exist_ok=True)
    (fake / "jq").write_text(f'#!/bin/bash\n: > "{tmp_path}/jq-ran"\nPATH="${{PATH#*:}}" exec jq "$@"\n')
    (fake / "jq").chmod(0o755)
    (hooks / "answer").write_text(answer)
    for g in GATES:
        sh = f'cat > "{tmp_path}/ran-{g}"; . "{hooks}/answer"'
        (hooks / g).write_text(sh if g.endswith(".sh") else f"import os\nos.execvp('bash', ['bash', '-c', {sh!r}])\n")
    env = dict(os.environ, PATH=f"{fake}:{os.environ['PATH']}", CLANKER_HARNESS_ENV="/dev/null", CLANKER_HOOKS_DIR=str(hooks),
               CLANKER_DATA=str(tmp_path / "data"), TMPDIR=str(tmp_path), **more)
    return subprocess.run(["bash", HOOK], input=payload.encode(), capture_output=True, env=env, timeout=60)


def run(payload, tmp_path):
    """(exit code, was jq started): a jq in front of the real one leaves a mark."""
    r = call(payload, tmp_path)
    return r.returncode, (tmp_path / "jq-ran").exists()


def bash(command):
    return json.dumps({"session_id": "s", "tool_name": "Bash", "tool_input": {"command": command}}, ensure_ascii=False, separators=(",", ":"))


def test_a_plain_command_ends_without_jq(tmp_path):
    assert run(OK, tmp_path) == (0, False)


@pytest.mark.parametrize("payload", [
    OK[:-1], OK + "x", OK.replace("ls ", "ls \\q"), OK.replace('"x":', '\\n"x":'), OK.replace('"x":', 'S"x":'), OK.replace("null", "nul"),
    OK.replace('{"command"', '["command"'), '{"tool_input":"ls"}', '{"tool_input":{"command":"ls"},"tool_input":"x"}', "{", "[]"])
def test_a_payload_that_jq_refuses_is_blocked(payload, tmp_path):
    assert run(payload, tmp_path) == (2, True)


@pytest.mark.parametrize("command, gates", [
    ("python3 x.py", "check"), ("a\npython\tx.py", "check"), ("cd /x && python3 -u 'y z.py'", "check"), ("python3 -c 'print(1)'", ""),
    ("ls /usr/lib/python3/x.py", ""), ("python3.13 x.py", ""), ("x=python3 x.py", ""),
    ("git commit -m x", "pre"), ("git -C /x -c a=b commit;", "pre"), ("a\ngit commit\nb", "pre"), ("(git-commit)", "pre"), ("git é commit", ""),
    ("git log -1 | grep commitment", ""), ("git push; echo commit", ""),
    ("ssh -N -L 1:a:2 h", "ssh"), ("ssh -D9 h", "ssh"), ("ssh h", ""), ("ssh h -L", ""), ("tmux ls", "tmux"), ('echo "tmux" \\ é', "tmux"),
    ("gpu-train python x.py; tmux ls", "check gpu tmux"),
    ("echo next step", ""), ("npx vite build", ""), ("uvicorn app:app &", "daemon")])
def test_the_gates_that_a_command_needs_run_with_its_payload(command, gates, tmp_path):
    p = bash(command)
    r = call(p, tmp_path)
    assert (r.returncode, r.stdout, r.stderr) == (0, b"", b"")
    ran = [g for g in GATES if (tmp_path / f"ran-{g}").exists()]
    assert [g.split("-")[0] for g in ran] == gates.split()
    assert all((tmp_path / f"ran-{g}").read_text() == p for g in ran)
    assert not (tmp_path / "jq-ran").exists()


@pytest.mark.parametrize("payload", [
    json.dumps({"tool_input": {"command": "tmux ls"}}), bash("tmux ls").replace("tmux", "tm\\u0075x"), bash("tmux ls").replace("{\"command", '{"command":"ls","command'),
    bash("tmux ls \x01")])
def test_a_payload_in_another_form_asks_jq_and_reaches_the_gate(payload, tmp_path):
    assert run(payload, tmp_path) == (0, True)
    assert (tmp_path / "ran-tmux-server-guard.py").exists()


@pytest.mark.parametrize("answer, code, out, err", [
    ("echo no >&2; echo x; exit 2", 2, "", "no\n"),
    ("exit 2", 2, "", "tmux-server-guard: blocked (exit 2, no message)\n"),
    ("printf 'a\\n2 0\\n\\n' >&2; printf '0 0'; exit 2", 2, "", "a\n2 0\n"),
    ("printf 'half \\303' >&2; printf '%s\\n\\n' '" + '{"hookSpecificOutput":{"permissionDecision":"deny","permissionDecisionReason":"é"}}' + "'", 0, '"deny"', "half "),
    ("echo broken >&2; exit 1", 0, "", "broken\n"), ("echo note >&2", 0, "", "note\n")])
def test_what_a_gate_answers_arrives(answer, code, out, err, tmp_path):
    r = call(bash("tmux ls"), tmp_path, answer)
    assert r.returncode == code
    assert out in r.stdout.decode() and bool(out) == bool(r.stdout)
    assert r.stderr.decode(errors="ignore").rstrip("\n") == err.rstrip("\n")
    assert ("rc\":1" in "".join(f.read_text() for f in tmp_path.glob("data/raw/health/*"))) == ("exit 1" in answer)
    assert not list(tmp_path.glob("ptbd*"))                    # no temporary file


def test_a_long_command_with_an_accent_in_it_costs_no_more(tmp_path):
    # 2026-12-24: in a UTF-8 locale the proof read the rest of the payload again at each escape: 277 ms for 14 KB
    long = json.dumps({"tool_input": {"command": 'echo "é"\n' * 2500}}, ensure_ascii=False, separators=(",", ":"))
    a = resource.getrusage(resource.RUSAGE_CHILDREN)
    assert run(long, tmp_path) == (0, False)
    b = resource.getrusage(resource.RUSAGE_CHILDREN)
    assert b.ru_utime - a.ru_utime < 0.5


@pytest.mark.parametrize("command, asked", [
    ("scp a h:/x", True), ("cd /x && rsync -a a h:/x", True), ("sftp h", True), ("rsync -a a b; python3 x.py", True), ("cp a b", False), ("ssh h", False)])
def test_the_copy_guard_of_the_operator_gets_each_copy_command(command, asked, tmp_path):
    guard = tmp_path / "my-guard.py"
    guard.write_text(f"import sys\nopen({str(tmp_path / 'got')!r}, 'w').write(sys.stdin.read())\nsys.stderr.write('use the other way\\n')\nsys.exit(2)\n")
    r = call(bash(command), tmp_path, COPY_GUARD=str(guard))
    assert (r.returncode, r.stderr.decode()) == ((2, "use the other way\n") if asked else (0, ""))
    assert (tmp_path / "got").exists() == asked and (not asked or (tmp_path / "got").read_text() == bash(command))


@pytest.mark.parametrize("guard", ["", "gone.py", "."])
def test_without_a_copy_guard_a_copy_command_passes(guard, tmp_path):
    r = call(bash("rsync -a a h:/x"), tmp_path, COPY_GUARD=guard and str(tmp_path / guard))
    assert (r.returncode, r.stdout, r.stderr) == (0, b"", b"") and not (tmp_path / "jq-ran").exists()
