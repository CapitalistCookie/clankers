"""The short cuts of the command line give what the long way gives (docs/PERFORMANCE.md).

Each short cut is held against the thing it replaces: argparse, git, YAML, inspect, all of
json. The last test keeps the slow modules out of the calls that people and scripts repeat."""
import importlib.machinery
import importlib.util
import inspect
import json
import os
import subprocess
import sys
import time

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLANKER = os.path.join(REPO, "bin", "clanker")
sys.path.insert(0, os.path.join(REPO, "lib"))
import accounts  # noqa: E402
import agy  # noqa: E402
import clanker_cli as cli  # noqa: E402
import projects  # noqa: E402
import registry  # noqa: E402
import usage_figures  # noqa: E402
from test_session_accounts import Box  # noqa: E402


# ─── the parser ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("argv", [
    ["ls"], ["list"], ["ls", "a3"], ["ls", "need", "agy"], ["ls", "-a"], ["ls", "--json"], ["ls", "a1", "--all", "--json"],
    ["alert", "list"], ["alert", "check", "--cron"], ["alert", "list", "--json"], ["_complete"], ["_complete", "open", "x y"]])
def test_a_plain_call_has_argparses_own_answer(argv):
    assert vars(cli._plain_args(argv)) == vars(cli.build_parser()[0].parse_args(argv))


@pytest.mark.parametrize("argv", [
    ["ls", "-w"], ["ls", "-h"], ["ls", "--", "a1"], ["ls", "-aa"], ["ls", "-"], ["alert"], ["alert", "nope"], ["alert", "create"],
    ["alert", "list", "x"], ["alert", "list", "--id", "3"], ["_complete", "--", "open"], ["_complete", "-h"], ["open", "x"]])
def test_argparse_decides_the_rest(argv):
    assert cli._plain_args(argv) is None


def test_the_parser_of_one_verb_is_the_same_as_among_all():
    whole = cli.build_parser()[1].choices
    assert len(whole) > 60
    for verb in whole:
        one, sub = cli.build_parser(verb)
        assert verb in sub.choices and set(sub.choices) <= {v for v in whole if whole[v].prog == whole[verb].prog}, verb
        assert sub.choices[verb].format_help() == whole[verb].format_help()
        assert sub.choices[verb]._defaults == whole[verb]._defaults
        assert one.format_usage() == cli.build_parser()[0].format_usage() if verb == "ls" else True


# ─── the start ─────────────────────────────────────────────────────────────

def _launcher():
    loader = importlib.machinery.SourceFileLoader("clanker_launcher", CLANKER)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("clanker_launcher", loader))
    loader.exec_module(mod)
    return mod


def test_the_version_without_json_is_the_one_with_json(monkeypatch):
    monkeypatch.setattr(sys, "path", [os.path.join(REPO, "bin"), *sys.path])
    assert _launcher()._version() == cli._version() is not None
    monkeypatch.setattr(sys, "path", ["/nowhere", *sys.path])
    assert _launcher()._version() is None                      # then clanker_cli is asked
    for start in ([CLANKER], [sys.executable, CLANKER], [sys.executable, "-I", CLANKER]):
        for flags in (["-V"], ["-q", "--version"]):
            r = subprocess.run(start + flags, capture_output=True, text=True)
            assert (r.returncode, r.stdout, r.stderr) == (0, f"clanker {cli._version()}\n", ""), start


def test_a_start_without_site_packages_loads_them_when_a_module_needs_them():
    code = ("import sys, importlib.machinery as m, importlib.util as u\n"
            f"l = m.SourceFileLoader('l', {CLANKER!r}); c = u.module_from_spec(u.spec_from_loader('l', l)); l.exec_module(c)\n"
            "sys.meta_path.append(c._SitePackages); before = list(sys.path)\n"
            "import subprocess\n"                              # looks for msvcrt, a module of another system
            "assert 'site' not in sys.modules and sys.path == before\n"
            "import yaml; print('site' in sys.modules, yaml.safe_load('a: 1'))\n"
            "try: import no_such_module_anywhere\n"
            "except ModuleNotFoundError as e: print(e)\n")
    r = subprocess.run([sys.executable, "-S", "-c", code], capture_output=True, text=True)
    assert r.stdout == "True {'a': 1}\nNo module named 'no_such_module_anywhere'\n", r.stderr


# ─── the registry ──────────────────────────────────────────────────────────

@pytest.fixture
def reg(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    monkeypatch.setenv("CLANKER_DATA", str(tmp_path / "data"))
    p = tmp_path / "registry.yaml"
    monkeypatch.setenv("CLANKER_REGISTRY", str(p))
    monkeypatch.setattr(registry, "_memo", {})
    reads = []
    real = registry._load_raw
    monkeypatch.setattr(registry, "_load_raw", lambda path: reads.append(1) or real(path))

    def write(text, age=60):
        p.write_text(text)
        os.utime(p, ns=(p.stat().st_mtime_ns - age * 10**9,) * 2)
    monkeypatch.setattr(registry, "SETTLED_S", -60.0)          # a change time cannot be set back in a test
    return p, write, reads


def test_the_registry_is_parsed_once_until_it_changes(reg, monkeypatch):
    p, write, reads = reg
    write("projects: {a: {path: /x}}\n")
    first = registry.load()
    first["projects"]["a"]["path"] = "changed by the caller"
    assert registry.load() == {"projects": {"a": {"path": "/x"}}} and len(reads) == 1
    registry._memo.clear()                                     # another process
    assert registry.load() == {"projects": {"a": {"path": "/x"}}} and len(reads) == 1
    assert os.stat(tmp := os.path.join(os.environ["CLANKER_DATA"], "cache", "registry.json")).st_mode & 0o077 == 0, tmp
    write("projects: {a: {path: /y}}\n")                       # the same size, the same mtime
    os.utime(p, ns=(0, 0))
    assert registry.load() == {"projects": {"a": {"path": "/y"}}} and len(reads) == 2
    p.unlink()
    assert registry.load() == {}


def test_a_registry_that_just_changed_or_that_json_cannot_hold_is_read_each_time(reg, monkeypatch):
    p, write, reads = reg
    write("projects: {a: {since: 2026-01-02, 7: x}}\n")
    assert registry.load() == registry.load() == registry._load_raw(str(p)) and len(reads) == 3
    monkeypatch.setattr(registry, "SETTLED_S", 2.0)
    write("projects: {}\n")
    assert registry.load() == registry.load() == {"projects": {}} and len(reads) == 5
    assert not os.path.exists(os.path.join(os.environ["CLANKER_DATA"], "cache", "registry.json"))


# ─── repositories, the host script, the state files ────────────────────────

def test_the_repository_of_a_directory_is_the_one_git_names(tmp_path, monkeypatch):
    git = lambda cwd, *a: subprocess.run(["git", "-C", str(cwd), "-c", "user.email=t@t", "-c", "user.name=t",
                                          "-c", "protocol.file.allow=always", *a], check=True, capture_output=True)
    main = tmp_path / "main"
    (main / "deep" / "er").mkdir(parents=True)
    git(main, "init", "-q")
    git(main, "commit", "-q", "--allow-empty", "-m", "x")
    git(main, "worktree", "add", "-q", str(tmp_path / "tree"))
    git(main, "submodule", "add", "-q", str(main), "sub")
    git(tmp_path, "init", "-q", "--bare", "bare.git")
    git(tmp_path, "init", "-q", "--object-format=sha256", "sha256")
    (tmp_path / "link").symlink_to(main / "deep")
    (tmp_path / "plain").mkdir()
    for name, text in (("badfile", "gitdir: /nowhere\n"), ("nofile", "hello")):
        (tmp_path / name).mkdir()
        (tmp_path / name / ".git").write_text(text)
    (main / "empty" / ".git").mkdir(parents=True)              # git looks further up from there
    (tmp_path / "gone").symlink_to(tmp_path / "nowhere")

    def by_git(d):
        with monkeypatch.context() as m:
            m.setattr(projects, "_find_common_dir", lambda _d: (_ for _ in ()).throw(projects._AskGit()))
            return projects._main_repo_path(str(d))
    want = {"main": main, "main/deep/er": main, "main/.git": main, "main/.git/objects": main, "tree": main, "link": main,
            "main/empty": main, "sha256": tmp_path / "sha256"}
    for d in ("main", "main/deep/er", "main/.git", "main/.git/objects", "main/sub", "main/empty", "tree", "bare.git", "bare.git/refs",
              "sha256", "link", "plain", "badfile", "nofile", "gone", "missing", "."):
        got = projects._main_repo_path(str(tmp_path / d))
        assert got == by_git(tmp_path / d) == (str(want[d]) if d in want else None), d
    monkeypatch.setattr(projects.subprocess, "run", None)      # and the usual shapes start no process
    assert projects._main_repo_path(str(tmp_path / "tree")) == projects._main_repo_path(str(main / "deep")) == str(main)
    assert projects._main_repo_path(str(tmp_path / "plain")) is None


def test_the_host_script_holds_the_function_as_inspect_reads_it():
    for fn in (agy.screen_line, agy._parse, agy.hosts):
        assert agy._source_of(fn) == inspect.getsource(fn)


@pytest.mark.parametrize("text", [
    json.dumps({"oauthAccount": {"accountUuid": "u"}, "x": {"cachedUsageUtilization": 5}, "s": "\n  \"oauthAccount\": 7"}, indent=2),
    json.dumps({"cachedUsageUtilization": {"a": [1, {"oauthAccount": 1}]}, "oauthAccount": {"accountUuid": "ü"}}),
    json.dumps({"other": 1}, indent=2), json.dumps({"oauthAccount": 1}, indent=2)[:-3], "{}", ""])
def test_two_keys_of_a_state_file_are_what_all_of_json_says(tmp_path, text):
    p = tmp_path / "s.json"
    p.write_text(text)
    keys, whole = ("oauthAccount", "cachedUsageUtilization"), usage_figures.read_json(str(p))
    got = usage_figures._top_keys(str(p), keys)
    assert bool(got) == bool(whole) and [got.get(k) for k in keys] == [whole.get(k) for k in keys]


# ─── the whole ─────────────────────────────────────────────────────────────

@pytest.fixture
def box(tmp_path):
    b = Box(tmp_path)
    yield b
    b.kill_all()


def test_a_view_takes_the_account_list_of_another_process_and_an_action_asks(box):
    assert "stand-down 1%" not in box.run("ls", "--json").stdout
    box.rows[0]["caps"] = {"five_hour_stand_down": 0.01, "seven_day_stand_down": 0.98}
    box.save_rows()
    assert "stand-down 1%" not in box.run("ls", "--json").stdout
    p = os.path.join(box.tmp, "data", "cache", "accounts-list.json")
    d = json.load(open(p))
    json.dump(dict(d, at=d["at"] - accounts.LIST_TTL), open(p, "w"))
    assert "stand-down 1%" in box.run("ls", "--json").stdout
    json.dump(d, open(p, "w"))                                 # an old answer again: `new` does not read it
    code = f"import sys; sys.path.insert(0, {os.path.join(REPO, 'lib')!r}); import accounts; print(accounts.slots()[0]['warnings'])"
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=box.env)
    assert "stand-down 1%" in r.stdout, r.stderr


SLOW = {"yaml", "argparse", "site", "inspect", "logging", "concurrent.futures", "hashlib", "shutil", "difflib", "glob", "asyncio"}


def test_the_daily_calls_load_no_slow_module_and_start_no_git(box):
    git = os.path.join(box.tmp, "bin", "git")
    os.makedirs(os.path.dirname(git))
    with open(git, "w") as f:
        f.write(f"#!/bin/sh\necho \"$@\" >> {box.tmp}/git.log\nexit 128\n")
    os.chmod(git, 0o755)
    env = dict(box.env, PATH=os.path.dirname(git) + os.pathsep + box.env["PATH"], PYTHONPROFILEIMPORTTIME="1")
    run = lambda words, e: subprocess.run([CLANKER, *words], capture_output=True, text=True, env=e, cwd=box.proj,
                                          stdin=subprocess.DEVNULL)
    time.sleep(registry.SETTLED_S)                             # a registry this new is not kept
    run(["ls"], box.env)
    for words, allowed in ((["ls"], set()), (["ls", "--json"], set()), (["alert", "list"], set()), (["_complete", "open"], set()),
                           (["project", "path", "bootproj"], {"argparse", "shutil"})):
        r = run(words, env)
        assert r.returncode == 0, r.stderr
        loaded = {ln.split("|")[-1].strip() for ln in r.stderr.splitlines() if ln.startswith("import time:")}
        assert "clanker_cli" in loaded and not (SLOW - allowed) & loaded, words
    assert not os.path.exists(f"{box.tmp}/git.log")


def test_registry_list_asks_git_once_for_a_project_and_says_the_same(tmp_path, capsys, monkeypatch):
    git = lambda d, *a: subprocess.run(["git", "-C", str(d), "-c", "user.name=x", "-c", "user.email=x@x", *a], capture_output=True, text=True)
    rows = {}
    for name in ("unborn", "normal", "detached", "slash", "refused"):
        d = tmp_path / name
        d.mkdir()
        git(d, "init", "-q", "-b", "main")
        if name != "unborn":
            git(d, "commit", "-q", "--allow-empty", "-m", "a subject that is longer than the fifty letters shown")
        if name == "detached":
            git(d, "checkout", "-q", "--detach")
        if name == "slash":
            git(d, "checkout", "-q", "-b", "a/b")
        if name == "refused":
            os.rename(d / ".git" / "objects", d / "gone")
        rows[name] = git(d, "branch", "--show-current").stdout.strip(), git(d, "log", "--oneline", "-1").stdout.strip()[:50]
    (tmp_path / "plain").mkdir()
    rows.update(plain=("", "(no git)"), gone=("", "(not found)"))
    assert rows["normal"][0] == "main" and rows["detached"][0] == "" and rows["slash"][0] == "a/b" and rows["refused"] == ("", "")
    reg = tmp_path / "reg.yaml"
    reg.write_text("projects:\n" + "".join(f"  {n}: {{archetype: tool, path: {tmp_path / n}}}\n" for n in rows))
    monkeypatch.setenv("CLANKER_PROJECT_ROOTS", str(tmp_path / "roots"))
    real, asked = subprocess.check_output, []
    monkeypatch.setattr(subprocess, "check_output", lambda a, **k: asked.append(a) or real(a, **k))
    registry.Registry(str(reg)).list_projects()
    lines = capsys.readouterr().out.splitlines()[2:]
    assert lines == [f"{n:<20} {'tool':<12} {b:<10} {c}" for n, (b, c) in sorted(rows.items())]
    assert sum("normal" in a[2] for a in asked) == 1


def test_the_commit_gate_takes_the_registry_that_the_cli_keeps_parsed(tmp_path, monkeypatch):
    """hooks/harness/pre-commit-verification.sh reads registry.load's file: the form and the key must stay the same."""
    repo, data = tmp_path / "repo", tmp_path / "data"
    repo.mkdir()
    (data / "cache").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    reg = tmp_path / "reg.yaml"
    reg.write_text(f"projects:\n  r:\n    archetype: tool\n    path: {repo}\n")
    os.utime(reg, (time.time() - 60,) * 2)
    time.sleep(registry.SETTLED_S)
    monkeypatch.setenv("CLANKER_DATA", str(data))
    registry.load(str(reg))
    cache = data / "cache" / "registry.json"
    kept = json.loads(cache.read_text())
    env = dict(os.environ, CLANKER_REGISTRY=str(reg))
    call = json.dumps({"tool_input": {"command": 'git commit -m "backtest of the experiment"'}, "cwd": str(repo)})
    gate = lambda: subprocess.run(["bash", os.path.join(REPO, "hooks", "harness", "pre-commit-verification.sh")], input=call, text=True,
                                  capture_output=True, env=env, cwd=repo).stdout
    assert gate() == ""                                        # a tool repository
    kept["data"]["projects"]["r"]["archetype"] = "research"      # a mark that only the cache has
    cache.write_text(json.dumps(kept))
    assert "RESEARCH COMMIT" in gate()
    kept["key"][3] += 1                                        # of another file: the YAML counts
    cache.write_text(json.dumps(kept))
    assert gate() == ""
