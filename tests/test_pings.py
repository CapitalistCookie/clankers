"""The ping gate (lib/pings.py): owner 2026-11-30 "do the pings but make them bullet
proof" — never lost (retry), never noise (mute, duplicate, burst → one aggregate)."""
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "lib"))
import pings  # noqa: E402

ASK = ("comms: asks you", "default", "question", "Want me to update that line?")
DONE = ("comms finished — your turn", "high", "robot", "All tests pass.")
DEC = ("x: decision needed", "max", "warning", "Bash: restart ntfy")


def test_the_operators_mute_holds_and_a_broken_regex_mutes_nothing(monkeypatch):
    monkeypatch.setenv("CLANKER_NTFY_MUTE", "your turn|fanned out")
    g = pings.PingGate()
    assert g.offer("comms", DONE, 0) == "muted"
    assert g.offer("comms", ASK, 0) == "send"                    # questions get through the mute
    monkeypatch.setenv("CLANKER_NTFY_MUTE", "([")
    assert g.offer("comms", DONE, 0) == "send"


def test_the_same_question_pings_once(monkeypatch):
    monkeypatch.delenv("CLANKER_NTFY_MUTE", raising=False)
    g = pings.PingGate(dedupe_s=3600)
    assert g.offer("comms", ASK, 0) == "send"
    g.delivered({"comms": ASK}, 0)
    g.settle("comms")                                            # it worked a moment, settled again
    assert g.offer("comms", ASK, 60) == "duplicate"
    assert g.offer("other", ASK, 60) == "send"                   # per session
    assert g.offer("comms", ASK[:3] + ("A new question?",), 60) == "send"
    assert g.offer("comms", ASK, 3700) == "send"                 # after the window


def test_a_burst_is_held_and_goes_out_as_one_ping_with_the_highest_priority(monkeypatch):
    monkeypatch.delenv("CLANKER_NTFY_MUTE", raising=False)
    g = pings.PingGate(burst=2, window_s=120)
    for i, sid in enumerate(("a", "b")):
        assert g.offer(sid, ASK, i) == "send"
        g.delivered({sid: ASK}, i)
    assert g.offer("c", ASK, 5) == "held"
    assert g.offer("d", DEC, 6) == "held"
    assert g.due(100) == []                                      # the window has not passed
    [(ping, members)] = g.due(130)
    assert ping[0] == "2 sessions need you" and ping[1] == "max"
    assert set(members) == {"c", "d"} and "c: Want me to update that line?" in ping[3]
    g.delivered(members, 130)
    assert g.offer("d", DEC, 140) == "duplicate"                 # each member counts as pinged
    assert g.due(400) == []


def test_a_held_ping_of_a_session_that_works_again_is_dropped(monkeypatch):
    monkeypatch.delenv("CLANKER_NTFY_MUTE", raising=False)
    g = pings.PingGate(burst=1, window_s=60)
    g.delivered({"a": ASK}, 0)
    assert g.offer("b", ASK, 1) == "held"
    g.settle("b")
    assert g.due(100) == []


def test_a_failed_delivery_is_retried_then_given_up():
    g = pings.PingGate(retries=2, retry_after_s=30)
    assert g.undelivered({"x": DEC}, 0) is True
    assert g.due(10) == []
    assert g.due(30) == [(DEC, {"x": DEC})]
    assert g.undelivered({"x": DEC}, 30) is True
    assert g.undelivered({"x": DEC}, 60) is False                # third failure: given up
    assert g.due(1000) == []


def test_a_quota_mute_delays_the_retry_until_it_lifts():
    g = pings.PingGate(retry_after_s=30)
    g.undelivered({"x": DEC}, 0, not_before=1800)
    assert g.due(1799) == [] and g.due(1800) == [(DEC, {"x": DEC})]


def test_a_failed_aggregate_is_held_again_and_a_delivery_clears_retries():
    g = pings.PingGate(burst=1, window_s=60)
    g.undelivered({"a": ASK, "b": DEC}, 100)
    [(ping, members)] = g.due(160)
    assert ping[0] == "2 sessions need you" and set(members) == {"a", "b"}
    g.undelivered({"x": DEC}, 0)
    g.delivered({"x": DEC}, 5)
    assert g.due(1000) == []
