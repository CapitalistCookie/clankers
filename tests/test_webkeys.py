"""lib/webkeys.py: which keys and commands the web page offers, and what may reach `tmux send-keys`."""
import json
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import webkeys  # noqa: E402


@pytest.mark.parametrize("data,ok", [
    ("Enter", 1), ("C-b", 1), ("M-S-Up", 1), ("BTab", 1), ("F12", 1), ("-", 1), (";", 1), (["C-x", "C-s"], 1), (["BSpace"] * 4, 1),
    ("-X", 0), ("kill-server", 0), ("C-", 0), ("", 0), ("ab", 0), ("C-x C-s", 0), ("한", 0), (["a"] * 5, 0), ([], 0), ([["a"]], 0), (None, 0), ("a\n", 0)])
def test_only_keys_pass(data, ok):
    got = webkeys.key_args(data)
    assert got == ((data if isinstance(data, list) else [data]) if ok else None)


def test_every_key_of_the_lists_is_one_that_passes():
    for keys in (webkeys.cc_actions({})["keys"], webkeys.agy_actions()["keys"], webkeys.shell_keys()):
        assert keys and all(webkeys.key_args(k["keys"]) and k["label"] and k["does"] for k in keys)
    assert all(webkeys.key_args(k) for k in webkeys.SEND_NOW.values())


def test_claude_names_its_commands_and_the_page_knows_the_rest():
    got = webkeys.cc_actions({"commands": [{"name": "deploy", "description": "Ship it (project)", "argumentHint": "<env>"},
                                           {"name": "__internal"}, {"name": "clear", "description": "New", "argumentHint": "", "builtin": True},
                                           {"name": "model", "description": "Set the model", "builtin": True},
                                           {"name": "effort", "description": "Effort", "argumentHint": "low|high [x]", "builtin": True}],
                              "models": [{"value": "opus", "displayName": "Opus", "description": "big"}]})
    rows = {c["name"]: c for c in got["commands"]}
    assert rows["deploy"]["hint"] == "<env>" and "__internal" not in rows
    assert rows["clear"]["ask"] and rows["status"]["screen"]
    assert rows["model"]["choices"][0]["value"] == "opus" and [c["value"] for c in rows["effort"]["choices"]] == ["low", "high"]
    assert {c["name"] for c in webkeys.cc_actions({})["commands"]} >= {"model", "resume", "btw"}        # Claude gave no answer


def test_agy_gives_its_models_and_the_skills_of_the_project(tmp_path, monkeypatch):
    import remote
    home, proj = tmp_path / "home", tmp_path / "it's a project"
    for base, name in ((proj, "ship-it"), (home, "mine")):
        d = base / ".agents" / "skills" / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: >\n  Does {name}\n  well.\nother: x\n---\n")
    agy = tmp_path / "agy"
    agy.write_text("#!/bin/sh\nprintf 'g-high\\tGemini (High)\\ng-low\\tGemini (Low)\\nnoise\\n'\n")
    agy.chmod(0o755)
    monkeypatch.setattr(remote, "hosts", lambda: {"box": {"name": "box", "command": str(agy)}})
    monkeypatch.setattr(remote, "run", lambda h, script, input=None, **kw: subprocess.run(
        ["sh", "-c", script], input=input, capture_output=True, text=True, timeout=30, env={**os.environ, "HOME": str(home)}))
    got = webkeys.agy_actions("box", "dev", str(proj))
    rows = {c["name"]: c for c in got["commands"]}
    assert "error" not in got and (rows["ship-it"]["source"], rows["mine"]["source"]) == ("project", "user")
    assert rows["ship-it"]["what"] == "Does ship-it well."
    assert [c["value"] for c in rows["model"]["choices"]] == ["g-high", "g-low"]

    def down(*a, **kw):
        raise remote.RemoteError("box: no answer")
    monkeypatch.setattr(remote, "run", down)
    got = webkeys.agy_actions("box", "dev", str(proj))
    assert "RemoteError" in got["error"] and "model" in {c["name"] for c in got["commands"]}
    assert json.dumps(got)
