"""Why a session at rest is at rest (lib/turns.py): done, waiting (it asks you), limit,
error — owner 2026-11-30: "add 'done' state … it only says … waiting which is inaccurate".
The shapes below are Claude Code transcript lines as they are on disk (2026-11-30)."""
import json
import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "lib"))
import turns  # noqa: E402


def say(text, **extra):
    return dict({"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn",
                                                   "content": [{"type": "text", "text": text}]}}, **extra)


def user(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


THINK = {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "…"}]}}
TOOL = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {}}]}}
RESULT = {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}}
SYS = [{"type": "system", "subtype": "stop_hook_summary"}, {"type": "system", "subtype": "turn_duration"}]


@pytest.mark.parametrize("text,want", [
    ("All green. Want me to restart and push?", "All green. Want me to restart and push?"[11:]),
    ("Done.\nWant me to update that line?\n- **Other projects:** none touched.", "Want me to update that line?"),
    ("Should I go ahead?**", "Should I go ahead?"),
    ("**Decision for you:** should I add one line to CLAUDE.md? It would say: wait.", "should I add one line to CLAUDE.md?"),
    ("Tagged. Deploy v0.7.0 now?", "Deploy v0.7.0 now?"),
    ("Pushed `569cea3`. Tests: 916 passed.", None),
    ("Ran `test -f x?` and it passed.", None),                         # inline code
    ("Report:\n```\nok?\n```\nAll good.", None),                       # fenced code
    ("See https://example.com/a?b=1 for it.", None),                   # a URL
    ("Q: why?\n1\n2\n3\n4\n5", None),                                  # far above the closing lines
    ("", None),
])
def test_asks_finds_the_question_in_the_closing_lines(text, want):
    assert turns.asks(text) == want


@pytest.mark.parametrize("entries,want", [
    ([user("go"), THINK, say("Built it. All 12 tests pass.")] + SYS, ("done", "Built it. All 12 tests pass.")),
    ([user("go"), say("Two options. Which one do you want?"), THINK] + SYS, ("waiting", "Which one do you want?")),
    ([user("go"), TOOL, RESULT, say("Finished: deployed and green.")], ("done", "Finished: deployed and green.")),
    ([user("go"), say("Started."), TOOL, RESULT], ("done", "Started.")),          # a result: the turn goes on
    ([user("go"), say("Usage limit reached ∙ resets 3pm", isApiErrorMessage=True, error="rate_limit")],
     ("limit", "Usage limit reached ∙ resets 3pm")),
    ([user("go"), say("API Error: 529 Overloaded", isApiErrorMessage=True, error="overloaded_error")],
     ("error", "API Error: 529 Overloaded")),
    ([user("go"), say("half"), user("[Request interrupted by user]")],
     ("waiting", "interrupted: the turn was stopped before it finished")),
    ([say("Done."), user("now do the other thing")], ("waiting", "your message has no reply yet")),
    ([{"type": "user", "pid": 1}], ("waiting", "no turn yet")),                   # a new session
    ([], ("waiting", "no turn yet")),
])
def test_claude_turn(entries, want):
    assert turns.claude_turn(entries) == want


def _rec(tmp_path, cwd="/home/u/projects/x", sid="0b6f-11aa"):
    sdir = tmp_path / "cfg" / "sessions"
    sdir.mkdir(parents=True)
    return {"sessionId": sid, "cwd": cwd, "sessions_dir": str(sdir)}


def _write(path, entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in entries))


def test_claude_rest_reads_the_records_transcript_and_caches_it(tmp_path):
    rec = _rec(tmp_path)
    assert turns.claude_rest(rec) == ("waiting", "")                  # no transcript: reason unknown
    p = tmp_path / "cfg" / "projects" / "-home-u-projects-x" / "0b6f-11aa.jsonl"
    _write(p, [user("go"), say("All done.")])
    assert turns.transcript_path(rec) == str(p)
    assert turns.claude_rest(rec) == ("done", "All done.")
    _write(p, [user("go"), say("All done. Shall I push?")])
    os.utime(p, ns=(1, 2))                                             # a new size/mtime: read again
    assert turns.claude_rest(rec) == ("waiting", "Shall I push?")


def test_transcript_found_when_the_cwd_moved(tmp_path):
    rec = _rec(tmp_path, cwd="/elsewhere/now")
    p = tmp_path / "cfg" / "projects" / "-home-u-projects-x" / "0b6f-11aa.jsonl"
    _write(p, [say("ok.")])
    assert turns.transcript_path(rec) == str(p)
    assert turns.transcript_path(dict(rec, sessionId="../../etc/passwd")) is None


def test_agy_turn():
    assert turns.agy_turn("Shipped it.\nAll checks pass.") == ("done", "All checks pass.")
    assert turns.agy_turn("Which port should it use?") == ("waiting", "Which port should it use?")
    assert turns.agy_turn(None) == ("waiting", "no turn yet")


@pytest.mark.parametrize("info,want", [
    ({"ask_question": "Deploy to prod? (+1 more)", "text": "Done."}, ("waiting", "Deploy to prod? (+1 more)")),
    ({"error_msg": "API error: 429 rate limit exceeded", "status": "ERROR"},
     ("limit", "API error: 429 rate limit exceeded")),
    ({"error_msg": "RESOURCE_EXHAUSTED: daily quota reached", "status": "ERROR"},
     ("limit", "RESOURCE_EXHAUSTED: daily quota reached")),
    ({"error_msg": "stream reading error: connection reset by peer", "status": "ERROR"},
     ("error", "stream reading error: connection reset by peer")),
    ({"error_msg": None, "status": "ERROR", "text": None}, ("error", "agent error")),
    ({"error_msg": "```\nrate limit\n```", "status": "ERROR"}, ("limit", "usage limit reached")),
    ({"status": "CANCELED", "text": "Earlier reply."}, ("waiting", "interrupted: turn canceled")),
    ({"status": "CANCELLED", "text": None}, ("waiting", "interrupted: turn canceled")),
    ({"pending_user": True, "text": None}, ("waiting", "your message has no reply yet")),
    ({"pending_user": True, "text": "Earlier done reply."}, ("waiting", "your message has no reply yet")),
    ({"status": "DONE", "text": "All checks green."}, ("done", "All checks green.")),
    ({"status": "DONE", "text": "Should I push this?"}, ("waiting", "Should I push this?")),
    ({"status": None, "text": None}, ("waiting", "no turn yet")),
])
def test_agy_turn_rich_dict(info, want):
    assert turns.agy_turn(info) == want


# Real wake messages of 2026-12-21..23 (names changed): what needs the person, and what only sounds so.
@pytest.mark.parametrize("text, want", [
    ("Done.\n\n**Waiting on you:** \"approve GC-005\".", 'Waiting on you: "approve GC-005".'),
    ("GC-002 and GC-003 are still waiting for your approval.", "GC-002 and GC-003 are still waiting for your approval."),
    ("**Shall I move `l4-b` to a CPU machine?** It would be the first real one.\n\nThe rest runs.",
     "Shall I move l4-b to a CPU machine?"),
    ("The link still needs [your approval](https://x.example/a?b=1).", "The link still needs your approval."),
    # the message of 2026-12-24 17:28: its ping showed the question that it quotes, not the one it asks
    ("14 questions were lost, including my own \"Should I deploy web-input now?\". Now it is right.\n\n"
     "**Is your phone an iPhone or Android?** iPhones only get 250 wake-ups a day.", "Is your phone an iPhone or Android?"),
    ("The page asks \u201cDo you want to go on?\u201d and then goes on.", None),
    ("**Was it us?** No, it was the host.\n\nPart two runs.", None),
    ("**Should renders go first while there's only one L4?** I would say yes, because they are short.",
     "Should renders go first while there's only one L4?"),
    ("**Your decision: should remote PCs also use the login?** The other session asks the same.",
     "Your decision: should remote PCs also use the login?"),
    ("I still need your usage cap for this week before I start.", "I still need your usage cap for this week before I start."),
    ("If you agree with all three, just say \"go\".\n\nBuilds run.", 'If you agree with all three, just say "go".'),
    ("The tests run. Nothing is waiting on you.", None),
    ("No prompts are waiting for you.", None),
    ("Nothing needs you right now. Next I'll check the results.", None),
    ("**Was it us?** We've been compiling on and off, so probably in part.", None),
    ("The page now says \"Market closed\" while it trades.", None),
    ("The bottom edge of most \"?\" buttons was covered.", None),
    ("The agent still runs its last test.", None),
    (None, None),
])
def test_needs_you_finds_the_sentence_that_asks(text, want):
    assert turns.needs_you(text) == want


def test_a_local_command_after_the_last_answer_is_no_message_without_a_reply():
    # /model and /effort in six live sessions of 2026-12-24: all of them said "needs you"
    def user(text, **kw):
        return {"type": "user", "message": {"role": "user", "content": text}, **kw}
    said = {"type": "assistant", "message": {"content": [{"type": "text", "text": "All green."}]}}
    model = [user("<local-command-caveat>x", isMeta=True), user("<command-name>/model</command-name>"),
             user("<local-command-stdout>Set model</local-command-stdout>")]
    assert turns.claude_turn([said, *model, *model]) == turns.claude_turn([said]) == ("done", "All green.")
    no_reply = ("waiting", "your message has no reply yet")
    assert turns.claude_turn([said, user("go on"), *model]) == no_reply
    assert turns.claude_turn([said, user("<command-name>/review</command-name>")]) == no_reply     # a prompt command


@pytest.mark.parametrize("text,want", [
    ("NEEDS-YOU: Should I deploy to production?", ("question", "Should I deploy to production?")),
    ("- **NEEDS-YOU:** Pick slot a1 or a2", ("question", "Pick slot a1 or a2")),
    ("**MILESTONE: Phase 1 indexing complete**", ("milestone", "Phase 1 indexing complete")),
    ("MILESTONE: 10k rows migrated\nStarting verification.", ("milestone", "10k rows migrated")),
    ("DONE: Shipped notify-v2 Track A.", ("done", "Shipped notify-v2 Track A.")),
    ("NEXT: Running full integration suite.", ("next", "Running full integration suite.")),
    # Priority ordering: NEEDS-YOU > MILESTONE > DONE > NEXT
    ("MILESTONE: Built binary\nNEEDS-YOU: Approve rollout", ("question", "Approve rollout")),
    ("NEXT: Step 2\nMILESTONE: Step 1 green", ("milestone", "Step 1 green")),
    ("NEXT: Step 2\nDONE: Step 1 green", ("done", "Step 1 green")),
    # Code fences and non-uppercase prose labels must NOT match
    ("```\nNEEDS-YOU: inside code fence\n```\nAll green.", None),
    ("`NEEDS-YOU: inline code`", None),
    ("- Next: the headset pictures, at 07:00.", None),
    ("Done: 3 files updated.", None),
    ("", None),
    (None, None),
])
def test_structured_tag_parses_non_fenced_explicit_markers(text, want):
    assert turns.structured_tag(text) == want


def test_classify_text_and_agy_turn_recognize_needs_you_marker():
    msg = "Built both configs.\nNEEDS-YOU: Choose config A or config B"
    assert turns.classify_text(msg) == ("waiting", "Choose config A or config B")
    assert turns.agy_turn(msg) == ("waiting", "Choose config A or config B")
    assert turns.agy_turn({"status": "DONE", "text": msg}) == ("waiting", "Choose config A or config B")
    assert turns.claude_turn([user("go"), say(msg)]) == ("waiting", "Choose config A or config B")


@pytest.mark.parametrize("text,want", [
    ("Prepared two plans.\n\nLet me know which option you prefer.", "Let me know which option you prefer."),
    ("Staging is ready. Let me know whether I should promote to prod.", "Let me know whether I should promote to prod."),
    ("Diff is clean.\nTell me if you want me to push this branch.", "Tell me if you want me to push this branch."),
    ("Three candidates:\n1. Fast\n2. Balanced\nReply with option 1 or 2.", "Reply with option 1 or 2."),
    ("Pick a slot:\nReply with 1 or 2.", "Reply with 1 or 2."),
    ("Ready to proceed. Reply with your choice.", "Reply with your choice."),
    # Negated or buried in an early paragraph (above closing paragraph and last 4 lines) -> None
    ("No need to let me know if it passes.", None),
    ("Don't tell me which one yet.", None),
    ("Earlier notes said let me know if latency spikes.\n\nResults:\n- p50: 1ms\n- p99: 3ms\n- errors: 0\n- status: green", None),
])
def test_needs_you_closing_imperative_handoffs(text, want):
    assert turns.needs_you(text) == want
