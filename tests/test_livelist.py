"""lib/livelist.py: a page that applies the frames has the list of /api/status, at every step."""
import asyncio
import copy
import json
import os
import random
import sys
import types

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import livelist
import serve


def applied(have, frame):
    """What a page does with a frame (lib/web/live.js does the same)."""
    if "all" in frame:
        return copy.deepcopy((frame["all"], frame["top"]))
    cards, top = copy.deepcopy(have)
    for k in frame.get("gone", ()):
        del cards[k]
    for k, fields in frame.get("un", {}).items():
        for f in fields:
            del cards[k][f]
    for k, fields in frame.get("set", {}).items():
        cards.setdefault(k, {}).update(fields)
    top.update(frame.get("top", {}))
    for i, row in frame.get("use", {}).items():
        top["account_usage"][int(i)] = row
    return cards, top


def test_the_differences_give_the_same_list():
    rnd = random.Random(3)

    def status():
        names = rnd.sample("abcdefgh", rnd.randint(0, 8))
        slots = [{"id": s, "used": rnd.randint(0, 2)} for s in ("a1", "a2", "a3")[rnd.random() < .1:]]
        return {"accounts": rnd.random() < .5, "account_usage": slots, "sessions": [
            {"session": n, "state": rnd.choice(("idle", "working")), "since_s": rnd.randint(0, 9),
             **({"host": "far"} if n < "c" else {}), **({"open_id": "bg-1"} if n == "h" else {}),
             **({"tasks": None} if rnd.random() < .5 else {})} for n in names]}
    a = livelist.shape(status(), 1000)
    have = json.loads(json.dumps(a))
    for i in range(300):
        b = livelist.shape(status(), 1000 + i, a[0])
        d = livelist.difference(a, b)
        if d:
            have = applied(have, json.loads(json.dumps(d)))
        assert [have[0], have[1]] == [b[0], b[1]] and "since_s" not in json.dumps(have)
        a = b
    assert livelist.difference(a, copy.deepcopy(a)) is None


def test_an_age_that_goes_on_is_no_change():
    card = lambda age, state="idle": {"sessions": [{"session": "x", "host": "far", "state": state, "since_s": age}]}
    a = livelist.shape(card(10), 1000)
    b = livelist.shape(card(14), 1005, a[0])
    assert livelist.difference(a, b) is None and a[0]["far/x"]["since"] == 990
    c = livelist.shape(card(1, "working"), 1006, b[0])
    assert livelist.difference(b, c) == {"set": {"far/x": {"state": "working", "since": 1005}}}


def test_the_age_of_a_usage_figure_is_no_change():
    row = lambda age: {"id": "a1", "windows": [{"id": "five_hour", "used": 0.4, "at": "2026-12-24T10:00:00Z", "age_s": age}]}
    st = lambda age: {"sessions": [], "account_usage": [row(age), {"id": "a2", "windows": None}]}
    a, b = livelist.shape(st(10), 1000), livelist.shape(st(15), 1005)
    assert livelist.difference(a, b) is None and a[1]["account_usage"][0]["windows"][0]["at"]
    assert st(10)["account_usage"][0]["windows"][0]["age_s"] == 10


def test_one_new_usage_figure_sends_its_row_and_not_the_table():
    st = lambda used, *ids: ({}, {"accounts": True, "account_usage": [{"id": i, "used": used if i == "a2" else 1} for i in ids]})
    a = st(5, "a1", "a2", "a3")
    assert livelist.difference(a, st(6, "a1", "a2", "a3")) == {"use": {"1": {"id": "a2", "used": 6}}}
    assert set(livelist.difference(a, st(6, "a2", "a3"))) == {"top"} == set(livelist.difference(a, st(6)))       # other accounts


def test_a_page_hears_a_change_at_once_and_nothing_while_nothing_changes(monkeypatch):
    cards = [{"session": "a", "state": "idle"}, {"session": "b", "state": "idle"}]
    looks = []

    async def status(max_age=4.0):
        looks.append(max_age)
        return {"sessions": copy.deepcopy(cards), "accounts": False}

    async def no_agy(max_age=4.0):
        return [], [], []
    monkeypatch.setattr(serve, "_status", status)
    monkeypatch.setattr(serve, "_agy_snapshot", no_agy)
    monkeypatch.setattr(serve, "_ws_origin_ok", lambda r: True)
    monkeypatch.setattr(serve.accounts, "slots_or_home", lambda: ([], None))

    async def go():
        app = web.Application()
        app.router.add_get("/ws/sessions", serve.handle_list)
        async with TestClient(TestServer(app)) as c:
            one = await c.ws_connect("/ws/sessions")
            assert await one.receive_json(timeout=5) == {"build": serve.webpage.build_id()}
            first = await one.receive_json(timeout=5)
            assert first["all"].keys() == {"a", "b"} and first["top"] == {"accounts": False}
            two = await c.ws_connect("/ws/sessions")
            assert "build" in await two.receive_json(timeout=5)
            assert (await two.receive_json(timeout=5))["all"] == first["all"]
            cards[1]["state"] = "working"
            serve._list_touch()
            for ws in (one, two):
                got = await ws.receive_json(timeout=1)               # LOOK_SECS is 5: this is the event
                assert got["set"] == {"b": {"state": "working"}} and not {"all", "gone", "un", "top"} & got.keys()
            for _ in range(5):
                serve._list_touch()
                await asyncio.sleep(0.08)
            await one.send_str('{"type":"ping"}')
            assert (await one.receive_json(timeout=1)) == {"type": "pong"}      # and no frame before it
            cards[0]["state"] = "working"
            await one.send_str('{"type":"look"}')                               # the page did something
            assert (await one.receive_json(timeout=1))["set"] == {"a": {"state": "working"}}
            assert set(looks) == {1e9}                                          # an agy host is not waited for
            await one.close()
            await two.close()
            for _ in range(100):
                if not serve._list_feeds:
                    break
                await asyncio.sleep(0.02)
            n = len(looks)
            serve._list_touch()
            await asyncio.sleep(0.2)
            assert not serve._list_feeds and len(looks) == n                    # nobody watches: no look
    asyncio.run(go())


def test_a_pane_that_wrote_nothing_is_not_captured_again(monkeypatch):
    asked = []
    monkeypatch.setattr(serve, "_tails", {})
    monkeypatch.setattr(serve, "capture_pane_tail", lambda t, lines=5: asked.append(t) or f"screen {len(asked)}")
    now = types.SimpleNamespace(t=1000.5)
    monkeypatch.setattr(serve.time, "time", lambda: now.t)
    pane = {"pane_id": "%1", "target": "a:0.0", "width": 80, "height": 24, "wrote": 990}
    look = lambda **k: serve._pane_tails([{**pane, **k}])["%1"]
    assert look() == look() == "screen 1"
    assert look(wrote=1000) == "screen 2"                 # in the same second as the look: before or after it?
    now.t = 1002.0
    assert look(wrote=1000) == "screen 3" and look(wrote=1000) == "screen 3"
    assert look(wrote=1000, width=100) == "screen 4"
    assert look(wrote=None) == "screen 5"                 # tmux does not tell: ask
    serve._pane_tails([])
    assert not serve._tails
