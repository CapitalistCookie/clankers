"""Hermetic publish-pipeline tests: temp public git repo, real main repo read-only.

The main repo is only READ (git ls-files / log / file contents); the public
side is a throwaway git repo in tmp, selected via CLANKER_PUBLIC_REPO.
"""

import json
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))

import publishcmd  # noqa: E402


def _mk_public(tmp):
    pub = os.path.join(tmp, "public")
    os.makedirs(pub)
    subprocess.run(["git", "init", "-q", "-b", "main", pub], check=True)
    subprocess.run(["git", "-C", pub, "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", pub, "config", "user.name", "t"], check=True)
    # public-only files that must survive
    with open(os.path.join(pub, "LICENSE"), "w") as f:
        f.write("MIT\n")
    with open(os.path.join(pub, "README.md"), "w") as f:
        f.write("public readme — never clobbered\n")
    # a stale main-origin file that must get swept (was tracked in main history)
    os.makedirs(os.path.join(pub, "adapters", "claude-code"), exist_ok=True)
    with open(os.path.join(pub, "adapters", "claude-code", "hooks.json"), "w") as f:
        f.write("{}\n")
    subprocess.run(["git", "-C", pub, "add", "-A"], check=True)
    subprocess.run(["git", "-C", pub, "commit", "-qm", "seed"], check=True)
    return pub


def test_check_mode_reports_without_touching(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        pub = _mk_public(tmp)
        monkeypatch.setenv("CLANKER_PUBLIC_REPO", pub)
        rc = publishcmd.publish(check_only=True)
        assert rc == 0
        # nothing changed in the public tree
        out = subprocess.run(["git", "-C", pub, "status", "--porcelain"],
                             capture_output=True, text=True).stdout
        assert out.strip() == ""


def test_publish_copies_excludes_and_sweeps_stale(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        pub = _mk_public(tmp)
        monkeypatch.setenv("CLANKER_PUBLIC_REPO", pub)
        rc = publishcmd.publish()
        assert rc == 0
        # managed content arrived (tracked files only — publish never ships
        # uncommitted work)
        assert os.path.exists(os.path.join(pub, "bin", "clanker"))
        assert os.path.exists(os.path.join(pub, "lib", "registry.py"))
        # excludes NOT copied; public-only preserved
        assert not os.path.exists(os.path.join(pub, "STATUS.md"))
        assert open(os.path.join(pub, "README.md")).read().startswith("public readme")
        assert os.path.exists(os.path.join(pub, "LICENSE"))
        # stale main-origin file swept
        assert not os.path.exists(
            os.path.join(pub, "adapters", "claude-code", "hooks.json"))
        # manifest written with source commit
        m = json.load(open(os.path.join(pub, publishcmd.MANIFEST)))
        assert "bin/clanker" in m["managed"] and m["source_commit"]
        # committed, tree clean
        out = subprocess.run(["git", "-C", pub, "status", "--porcelain"],
                             capture_output=True, text=True).stdout
        assert out.strip() == ""
        # second run: no-op
        rc2 = publishcmd.publish()
        assert rc2 == 0


def test_dirty_public_refuses(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        pub = _mk_public(tmp)
        with open(os.path.join(pub, "LICENSE"), "a") as f:
            f.write("dirty\n")
        monkeypatch.setenv("CLANKER_PUBLIC_REPO", pub)
        assert publishcmd.publish() == 1


def test_a_failed_push_is_told_and_the_next_publish_repeats_it(monkeypatch, tmp_path, capsys):
    pub, origin = _mk_public(str(tmp_path)), str(tmp_path / "origin.git")
    git = lambda *a, repo=pub: subprocess.run(["git", "-C", repo, *a], capture_output=True, text=True).stdout.strip()
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", origin], check=True)
    git("remote", "add", "origin", origin)
    git("push", "-q", "-u", "origin", "main")
    monkeypatch.setenv("CLANKER_PUBLIC_REPO", pub)
    (tmp_path / "bin").mkdir()                                  # the real gitleaks (5 s of CPU) runs in the test above
    (tmp_path / "bin" / "gitleaks").write_text("#!/bin/sh\nexit 0\n")
    (tmp_path / "bin" / "gitleaks").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    os.makedirs(os.path.join(str(tmp_path), "hooks"))
    hook = os.path.join(str(tmp_path), "hooks", "pre-push")
    with open(hook, "w") as f:
        f.write("#!/bin/sh\nexec sleep 30\n")
    os.chmod(hook, 0o755)
    said, post = tmp_path / "said", os.path.join(str(tmp_path), "hooks", "post-commit")
    with open(post, "w") as f:
        f.write(f"#!/bin/sh\necho \"SKIP_CI=$SKIP_CI\" >> {said}\n")
    os.chmod(post, 0o755)
    git("config", "core.hooksPath", os.path.dirname(hook))
    monkeypatch.setattr(publishcmd, "PUSH_TIMEOUT", 1)          # the mirror's gate takes too long
    assert publishcmd.publish(push=True) == 1
    assert "PUSH FAILED: no result in 1 s" in capsys.readouterr().err
    assert said.read_text() == "SKIP_CI=1\n"                    # the suite runs once: for the push
    assert git("rev-parse", "main", repo=origin) != git("rev-parse", "HEAD")
    monkeypatch.setattr(publishcmd, "PUSH_TIMEOUT", 60)
    with open(hook, "w") as f:                                  # the gate is red: the log names the test
        f.write("#!/bin/sh\necho 'FAILED tests/test_x.py::test_y - AssertionError'\nseq 400\necho blocked >&2\nexit 1\n")
    assert publishcmd.publish(push=True) == 1
    err = capsys.readouterr().err
    assert "blocked" in err and "FAILED tests/test_x.py::test_y" in err
    with open(hook, "w") as f:
        f.write("#!/bin/sh\nexit 0\n")
    assert publishcmd.publish(push=True) == 0                   # nothing new to copy, and still pushed
    assert git("rev-parse", "main", repo=origin) == git("rev-parse", "HEAD")
