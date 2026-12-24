"""subagent-delivery-gate.py (PreToolUse Agent|Task): the report contract a
dispatch prompt must carry depends on whether agent teams are on.

Teams on: SendMessage to "main" AND final message (unchanged since 2026-08-01).
Teams off (operator 2026-11-18): a "final message" line is enough.

Hermetic: CLANKER_DATA points into tmp_path; the hook runs as a subprocess with
fake payloads, as Claude Code runs it."""
import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GATE = os.path.join(ROOT, "hooks", "harness", "subagent-delivery-gate.py")
TEAMS = "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS"
FULL = 'Do X. Deliver your final report via SendMessage with to: "main", AND make that report your final message.'
SOLO = "Do X. Make your final report your final message."
NONE = "Do X and tell me how it went."


def _run(tmp_path, prompt, teams, tool="Agent", raw=None):
    env = {k: v for k, v in os.environ.items() if k != TEAMS}
    env["CLANKER_DATA"] = str(tmp_path / "data")
    if teams is not None:
        env[TEAMS] = teams
    data = raw if raw is not None else json.dumps(
        {"session_id": "s1", "cwd": str(tmp_path), "tool_name": tool,
         "tool_input": {"description": "d", "prompt": prompt}})
    return subprocess.run([sys.executable, GATE], input=data, capture_output=True, text=True,
                          env=env, timeout=30)


def _rows(tmp_path):
    d = tmp_path / "data" / "raw" / "health"
    if not d.exists():
        return []
    return [json.loads(l) for f in sorted(d.iterdir()) for l in f.read_text().splitlines()]


@pytest.mark.parametrize("teams", ["1", "true", "TRUE", " yes ", "on"])
def test_teams_on_needs_the_sendmessage_contract(tmp_path, teams):
    r = _run(tmp_path, SOLO, teams)
    assert r.returncode == 2 and 'SendMessage with to: "main"' in r.stderr
    assert _run(tmp_path, FULL, teams).returncode == 0
    assert _run(tmp_path, NONE, teams).returncode == 2


@pytest.mark.parametrize("teams", [None, "", "0", "false", "off", "no", "2"])
def test_teams_off_needs_only_a_final_message_line(tmp_path, teams):
    assert _run(tmp_path, SOLO, teams).returncode == 0
    assert _run(tmp_path, FULL, teams).returncode == 0      # the old contract still passes
    r = _run(tmp_path, NONE, teams)
    assert r.returncode == 2 and "final message" in r.stderr and "teams are off" in r.stderr


@pytest.mark.parametrize("teams", ["1", "0"])
def test_no_report_needed_opts_out(tmp_path, teams):
    assert _run(tmp_path, "fire and forget NO-REPORT-NEEDED", teams).returncode == 0


def test_other_tools_and_missing_prompt_pass(tmp_path):
    assert _run(tmp_path, NONE, "1", tool="Bash").returncode == 0
    r = _run(tmp_path, None, "1", raw=json.dumps({"tool_name": "Agent", "tool_input": {}}))
    assert r.returncode == 0 and _rows(tmp_path) == []


def test_malformed_payload_fails_open_and_is_logged(tmp_path):
    r = _run(tmp_path, None, "1", raw="{not json")
    assert r.returncode == 0 and r.stdout == ""
    row = _rows(tmp_path)[-1]
    assert row["hook"] == "subagent-delivery-gate.py" and row["stderr_tail"].startswith("parse hook input: ")


def test_a_passing_dispatch_logs_nothing(tmp_path):
    assert _run(tmp_path, FULL, "1").returncode == 0
    assert _run(tmp_path, SOLO, "0").returncode == 0
    assert _rows(tmp_path) == []


# ---- global rule 34: tokens go to engineering and feasibility --------------------
SIDE = [
    "Read the current public terms of each source that we use. For each one: may a second person see it?",
    "Find and read the terms of use of the site.",
    "Check whether the licensing of the data allows a second user.",
    "GOAL: codebase and license governance. Write the report.",
    "Write a legal review of the plan.",
    "One vendor connection per user (licensing and entitlement: cite the vendor's public terms and conditions).",
]
WORK = [
    "A refused licence is an error: the feed must report OK only after a real record arrived.",
    "No live licence of the exchange, so use the stored days.",
    "Do not read the terms of use of any data source; focus on the engineering.",
    "Drop all licence work. Check the message format and the queues.",
    "Use the published package, pin the version, note its hash and license.",
    "Run the harness governance compliance audit.",
    "The box is a legal machine; review the queue rule.",
    "Read the code of the login. Terms: a session is one browser.",
    # agy briefs the first version blocked (replay of 235, 2026-12-23)
    "If the account is new, open https://colab.research.google.com/ once to accept the Colab Terms of Service.",
    "Write a test that the prompt has `0` D6 leaks, `0` reference copyright 4-grams (`304,909`) and `0` S1 4-grams.",
    "Write a 100% copyright-free stats summary. Write tests for D6/`frozen_25`/reference-copyright leaks.",
]


@pytest.mark.parametrize("text", SIDE)
def test_a_brief_for_legal_research_is_blocked(tmp_path, text):
    r = _run(tmp_path, text + "\n" + FULL, "1")
    assert r.returncode == 2 and "rule 34" in r.stderr and "OPERATOR-ASKED" in r.stderr


@pytest.mark.parametrize("text", SIDE)
def test_the_words_of_the_operator_open_it(tmp_path, text):
    r = _run(tmp_path, text + '\nOPERATOR-ASKED: "read their terms for me"\n' + FULL, "1")
    assert (r.returncode, r.stderr) == (0, "")
    assert _run(tmp_path, text + "\nOPERATOR-ASKED:\n" + FULL, "1").returncode == 2      # without words it opens nothing


@pytest.mark.parametrize("text", WORK)
def test_engineering_that_only_names_a_licence_passes(tmp_path, text):
    r = _run(tmp_path, text + "\n" + FULL, "1")
    assert (r.returncode, r.stderr) == (0, "")


# ─── agy: the same file, before its invoke_subagent tool ───────────────────

def _agy(tmp_path, args):
    r = _run(tmp_path, None, "1", raw=json.dumps({"hookEventName": "PreToolUse", "stepIdx": 3, "conversationId": "c",
                                                  "toolCall": {"id": "1", "name": "invoke_subagent", "args": args}}))
    assert (r.returncode, r.stderr) == (0, "")      # agy reads the answer only at exit 0
    return json.loads(r.stdout)


def test_agy_gets_a_deny_with_the_reason(tmp_path):
    ok, no = {"Prompt": WORK[0], "Role": "a"}, {"Prompt": SIDE[0], "Role": "b"}
    assert _agy(tmp_path, {"Subagents": [ok]}) == {} == _agy(tmp_path, ok)      # no report contract is asked of agy
    for args in ({"Subagents": [ok, no]}, no):
        d = _agy(tmp_path, args)
        assert d["decision"] == "deny" and "rule 12" in d["reason"] and "OPERATOR-ASKED" in d["reason"]
    assert _agy(tmp_path, {"Subagents": [{"Prompt": SIDE[0] + '\nOPERATOR-ASKED: "read them"'}]}) == {}


def test_agy_payload_it_cannot_read_lets_the_call_through(tmp_path):
    r = _run(tmp_path, None, "1", raw=json.dumps({"toolCall": {"name": "invoke_subagent", "args": {"Subagents": "x"}}}))
    assert r.returncode == 1 and r.stdout == "" and _rows(tmp_path) == []       # not exit 0: agy logs it and goes on
