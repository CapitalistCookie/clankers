"""Usage limits (lib/usage_figures.py, lib/usage_watch.py, the two statusline scripts): the page
shows the newest true figure of every account or says that it is not known, and a broken link of
the chain is an alert. The payloads in fixtures/usage are recorded from real sessions."""
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import time

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "lib"))
import accounts  # noqa: E402
import agy  # noqa: E402
import alerts  # noqa: E402
import fleet  # noqa: E402
import usage_figures as uf  # noqa: E402
import usage_watch  # noqa: E402

FIX = os.path.join(REPO, "tests", "fixtures", "usage")
NOW = 1798200000                  # 2026-12-25; the recorded weekly window resets 1798502400
WEEK = 1798502400


def fixture(name):
    with open(os.path.join(FIX, name + ".json")) as f:
        return json.load(f)


def script(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_") + "_uf", os.path.join(REPO, "scripts", name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def box(tmp_path, monkeypatch):
    """Two accounts: a1 the home login, a3 another config dir; nothing live."""
    home, a3 = tmp_path / "home" / ".claude", tmp_path / "a3"
    for d in (home, a3):
        d.mkdir(parents=True)
    acct = tmp_path / "acct"
    acct.mkdir()
    rows = [{"slot": s, "status": "live", "plan": "max", "config_dir": str(d), "resolves_to": str(d), "caps": {}}
            for s, d in (("a1", home), ("a3", a3))]
    (acct / "slots.json").write_text(json.dumps(rows))
    env = {"HOME": tmp_path / "home", "FAKE_ACCT_DIR": acct, "CLANKER_DATA": tmp_path / "data",
           "CLANKER_USAGE_DIR": tmp_path / "usage", "CLANKER_LIMITS_DIR": tmp_path / "usage" / "limits",
           "CLANKER_ACCOUNTS_CMD": os.path.join(REPO, "tests", "fakes", "claude-acct")}
    for k, v in env.items():
        monkeypatch.setenv(k, str(v))
    for k in ("CLAUDE_CONFIG_DIR", "CLANKER_CLAUDE_DIR"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(alerts, "ALERTS_DIR", str(tmp_path / "data" / "alerts"))
    monkeypatch.setattr(agy, "hosts", lambda: {})
    accounts.forget_cache()
    uf._state_files.clear()

    class B:
        tmp, home_dir, a3_dir = tmp_path, home, a3
        sl = script("statusline")

        def login(self, uuid, d=None, **more):
            p = (d / ".claude.json") if d else tmp_path / "home" / ".claude.json"
            p.write_text(json.dumps({"oauthAccount": {"accountUuid": uuid}, **more}))

        def push(self, slot="a1", sid="s1", cost=1.0, week=44, now=NOW, answered=None, **rate):
            d = fixture("claude-statusline")["after_answer"]
            d.update(session_id=sid, cost={"total_cost_usd": cost},
                     rate_limits=rate.get("rate", {"seven_day": {"used_percentage": week, "resets_at": WEEK}}))
            d["prompt_cache"] = {"ttl": "1h", "expires_at": answered + 3600} if answered else None
            if d["rate_limits"] is None:
                del d["rate_limits"]
            return self.sl.harvest_limits(slot, d, now=now)

        def endpoint(self, at, answer=None, d=None, **more):
            r = script("statusline-usage-refresh")
            p = tmp_path / "usage" / ("cfg-" + hashlib.sha256(str(d).encode()).hexdigest()[:10] if d else "")
            p.mkdir(parents=True, exist_ok=True)
            got = r.all_limits(answer or fixture("claude-endpoint")["answer"])
            (p / "usage.json").write_text(json.dumps({"v": 1, "fetched_at": at, "limits_at": at, **got, **more}))

        def slot(self, sid="a1", now=NOW):
            accounts.forget_cache()
            sl = [{"id": "a1", "real": str(home), "home": True}, {"id": "a3", "real": str(a3), "home": False}]
            return uf.for_slot(next(s for s in sl if s["id"] == sid), sl, now=now)

        def windows(self, sid="a1", now=NOW):
            return {w["id"]: w for w in self.slot(sid, now)["windows"]}
    monkeypatch.setattr(B.sl, "USAGE_DIR", str(tmp_path / "usage"))
    return B()


# ─── the contract with Claude Code and agy (recorded payloads) ─────────────

def test_contract_every_recorded_payload_is_read():
    p = fixture("claude-statusline")
    assert "rate_limits" not in p["before_first_answer"]
    w = uf.windows_in(p["after_answer"]["rate_limits"])
    assert w == {"seven_day": {"id": "seven_day", "label": "7d", "kind": "seven_day", "used": 0.44, "resets_at": WEEK}}
    w = uf.windows_in(fixture("claude-endpoint")["answer"])
    assert set(w) == {"seven_day", "seven_day_fable"} and w["seven_day_fable"]["label"] == "Fable 7d"
    assert w["seven_day"]["resets_at"] == WEEK and 0.44 <= w["seven_day"]["used"] < 0.45      # the precise figure
    for raw in (fixture("agy")["statusline"]["quota"], fixture("agy")["usage"]):
        w = uf.windows_in(raw)
        assert set(w) == {"gemini-5h", "gemini-weekly", "3p-5h", "3p-weekly"}
        assert w["gemini-weekly"]["used"] == 1 and w["gemini-weekly"]["label"] == "gemini 7d"
        assert w["gemini-5h"]["used"] is None and w["3p-5h"]["used"] == 0           # disabled: does not apply


def test_a_window_nobody_knows_yet_shows_by_itself():
    w = uf.windows_in({"seven_day": {"used_percentage": 1, "resets_at": WEEK},
                       "thirty_day_opus": {"used_percentage": 12.5, "resets_at": WEEK}})
    assert w["thirty_day_opus"]["used"] == 0.125 and w["thirty_day_opus"]["label"] == "thirty day opus"
    w = uf.windows_in({"limits": [{"kind": "monthly_all", "percent": 7, "resets_at": "2026-12-29T00:00:00Z"}]})
    assert w["monthly_all"]["used"] == 0.07


@pytest.mark.parametrize("junk", [None, [], "x", 3, {}, {"five_hour": None}, {"limits": [None, {"kind": "session"}]},
                                  {"seven_day": {"used_percentage": "44", "resets_at": 1}},
                                  {"seven_day": {"used_percentage": float("nan"), "resets_at": 1}},
                                  {"command": {"data": {"groups": [None, {"buckets": None}]}}}])
def test_junk_is_no_window(junk):
    assert uf.windows_in(junk) == {}


# ─── the live link: statusline → limits/<slot>.json ────────────────────────

def test_the_weekly_figure_arrives_without_a_five_hour_window(box):
    """The fault of 2026-12-24: Claude names a window only while it runs, and the harvester
    dropped the whole answer when `five_hour` was missing."""
    box.push(cost=0, rate=None, now=NOW - 20)
    assert box.push(cost=0.5, now=NOW - 10) is True
    f = box.slot()
    assert (f["seven_day"], f["five_hour"], f["figure_source"], f["stale"]) == (0.44, None, "live", False)
    d = json.loads((box.tmp / "usage/limits/a1.json").read_text())        # claude-acct's mirror format
    assert (d["five_hour"], d["seven_day"], d["windows_at"]) == (0, 0.44, uf.iso(NOW - 10))


def test_an_idle_session_stamps_nothing_and_an_old_one_never_wins(box):
    box.push(sid="busy", cost=1, now=NOW - 60)
    assert box.push(sid="busy", cost=2, week=50, now=NOW - 50) is True
    # an idle session, first seen now, with an answer of 5 hours ago
    assert box.push(sid="idle", cost=9, week=12, answered=NOW - 18000, now=NOW - 40) is False
    before = os.stat(box.tmp / "usage/limits/a1.json").st_mtime_ns
    assert box.push(sid="idle", cost=9, week=12, answered=NOW - 18000, now=NOW - 30) is False
    assert os.stat(box.tmp / "usage/limits/a1.json").st_mtime_ns == before              # not even a write
    assert box.windows()["seven_day"]["used"] == 0.5
    # Anthropic can reset a window early: the newer, lower figure counts
    assert box.push(sid="busy", cost=3, week=2, now=NOW - 20) is True
    assert box.windows()["seven_day"]["used"] == 0.02


def test_a_running_session_is_read_at_first_sight_with_its_answers_time(box):
    assert box.push(sid="x", answered=NOW - 200) is True
    assert box.windows()["seven_day"]["age_s"] == 200


def test_an_answer_without_limits_erases_nothing(box):
    box.push(cost=1, now=NOW - 60), box.push(cost=2, now=NOW - 50)
    assert box.push(cost=3, rate=None, now=NOW - 40) is False
    assert box.push(cost=4, rate={"seven_day": {}}, now=NOW - 30) is False
    assert box.windows()["seven_day"]["used"] == 0.44


def test_a_moved_session_writes_to_its_new_account_only(box, monkeypatch):
    slots = [{"slot": "a1", "resolves_to": str(box.home_dir)}, {"slot": "a3", "resolves_to": str(box.a3_dir)}]
    (box.tmp / "usage").mkdir(exist_ok=True)
    (box.tmp / "usage/accounts.json").write_text(json.dumps(slots))
    monkeypatch.setattr(box.sl, "ACCOUNTS_CACHE", str(box.tmp / "usage/accounts.json"))
    box.push(box.sl.account_slot(), cost=1, now=NOW - 60), box.push(box.sl.account_slot(), cost=2, now=NOW - 50)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(box.a3_dir))
    assert box.sl.account_slot() == "a3"
    box.push(box.sl.account_slot(), cost=2, week=70, now=NOW - 40), box.push(box.sl.account_slot(), cost=3, week=71, now=NOW - 30)
    assert box.windows("a1")["seven_day"]["used"] == 0.44 and box.windows("a3")["seven_day"]["used"] == 0.71


# ─── the newest reading, per login and per window ──────────────────────────

def test_each_window_takes_its_own_newest_source(box):
    box.endpoint(NOW - 280)
    box.push(answered=NOW - 5, week=47)
    w = box.windows()
    assert (w["seven_day"]["source"], w["seven_day"]["used"]) == ("live", 0.47)
    assert (w["seven_day_fable"]["source"], w["seven_day_fable"]["age_s"]) == ("endpoint", 280)
    # the per-model limit ends: the endpoint names every window, so its silence counts
    box.endpoint(NOW - 1, {"limits": [{"kind": "weekly_all", "percent": 48, "resets_at": "2026-12-29T00:00:00Z"}]})
    w = box.windows()
    assert "seven_day_fable" not in w and w["seven_day"]["used"] == 0.48


def test_another_login_in_the_same_slot_and_one_login_in_two(box):
    box.login("U1")
    box.push(answered=NOW - 50), box.endpoint(NOW - 40, account="U1")
    assert box.windows()["seven_day"]["source"] == "endpoint"
    box.login("U2", box.a3_dir)
    assert box.windows("a3") == {}                       # another login: nothing of a1 shows there
    box.login("U1", box.a3_dir)
    assert box.windows("a3")["seven_day"]["used"] == pytest.approx(0.441)         # the same login: the same limits
    box.login("U9")                                      # the owner logs a1 in to another account
    assert box.windows("a1") == {}


def test_a_login_that_changes_twice_in_one_step_of_the_file_clock_is_seen(box):
    """2026-12-24, on a fast machine: the second write had the time of the first, and the old login stayed."""
    box.login("U1")
    box.push(answered=NOW - 50), box.endpoint(NOW - 40, account="U1")
    p, t = box.tmp / "home" / ".claude.json", time.time_ns() + 60 * 10**9
    for uuid, seen in (("U1", True), ("U2", False), ("U1", True)):
        box.login(uuid)
        os.utime(p, ns=(t, t))
        assert ("seven_day" in box.windows()) is seen


def test_claudes_own_state_file_fills_in_and_a_half_written_one_does_no_harm(box):
    cached = {"fetchedAtMs": (NOW - 100) * 1000, "accountUuid": "U1", "utilization": fixture("claude-endpoint")["answer"]}
    box.login("U1", cachedUsageUtilization=cached)
    assert box.windows()["seven_day"]["source"] == "claude"
    p = box.tmp / "home" / ".claude.json"
    p.write_text(p.read_text()[:200])
    os.utime(p, ns=(1, 1))
    assert box.windows()["seven_day"]["source"] == "claude"
    box.login("U1", cachedUsageUtilization=dict(cached, accountUuid="U2"))
    assert box.windows() == {}
    for f in (box.tmp / "usage" / "usage.json", box.tmp / "usage" / "limits" / "a1.json"):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text('{"report": {"at": 17')
    assert box.windows() == {} and box.push(answered=NOW - 5) is True and box.windows()["seven_day"]["used"] == 0.44


def test_reset_old_and_future_readings():
    def one(at, reset, now=NOW, used=0.8):
        ws = uf.merge([uf.report("live", at, {"seven_day": {"id": "seven_day", "label": "7d", "kind": "seven_day",
                                                          "used": used, "resets_at": reset}})], now)
        return ws[0] if ws else None
    w = one(NOW - 4000, NOW - 10)
    assert (w["state"], w["used"], w["resets_at"]) == ("rolled", 0.0, None)          # passed: 0 %, next unknown
    w = one(NOW - uf.OLD_S - 1, NOW + 9999)
    assert (w["state"], w["used"], w["last"]) == ("old", None, 0.8)                  # never an old number as a current one
    assert one(NOW + 60, NOW + 9999)["age_s"] == 0                                   # a little skew is no fault
    assert one(NOW + 3600, NOW + 9999) is None                                       # a wrong clock does not win for an hour
    assert one(NOW, NOW + 90 * 86400)["resets_at"] is None


def test_reset_is_a_guess_while_sessions_run(box):
    ws = uf.merge([uf.report("probe", NOW - 9000, {"seven_day": {"id": "seven_day", "label": "7d", "kind": "seven_day",
                                                              "used": 0.8, "resets_at": NOW - 8000}})], NOW)
    row = uf.fields(ws)
    assert uf.with_sessions(row, 0, now=NOW)["seven_day"] == 0.0
    busy = uf.with_sessions(row, 2, now=NOW)
    assert busy["seven_day"] is None and busy["stale"] is True


# ─── what the views get ────────────────────────────────────────────────────

def test_every_view_has_the_fresh_figure_and_no_cached_warning(box, monkeypatch):
    from test_session_accounts import _import_serve
    serve = _import_serve()
    now = NOW
    monkeypatch.setattr(time, "time", lambda: float(NOW))      # the views read the clock; the recorded week ends on 2026-12-29
    box.push(answered=now - 20)
    box.endpoint(now - 100)
    sl, err = accounts.slots_display()
    assert err is None
    a1 = accounts.get("a1", sl)
    assert (a1["seven_day"], a1["figure_source"], a1["warnings"]) == (0.44, "live", [])
    row = next(u for u in serve.account_usage(sl, [{"session": "x", "account": {"slot": "a1"}}]) if u["id"] == "a1")
    assert [w["label"] for w in row["windows"]] == ["7d", "Fable 7d"] and row["sessions"] == 1
    text = fleet.render_usage(fleet.usage(sl), now)
    line = next(ln for ln in text.split("\n") if ln.startswith("a1"))
    assert "44%" in line and "live just now" in line and "Fable 7d 33%" in line and " - " in line and "?" not in line
    # hours later nobody has refreshed it: the login check's 5-minute cache must not hide that
    old = json.loads((box.tmp / "usage/limits/a1.json").read_text())
    old["report"]["at"] -= 7200
    (box.tmp / "usage/limits/a1.json").write_text(json.dumps(old))
    (box.tmp / "usage/usage.json").unlink()
    accounts.forget_cache()
    a1 = accounts.get("a1", accounts.slots_display()[0])
    assert a1["stale"] and a1["seven_day"] is None and any("not known since" in w for w in a1["warnings"])
    assert "not known for 2h" in fleet.render_usage(fleet.usage([a1]), now)


def test_the_page_says_the_age_or_that_it_is_not_known(tmp_path):
    js = open(os.path.join(REPO, "lib", "web", "list.js")).read()
    part = js[js.index("// ─── Account Usage Strip ───"):js.index("let accountRows = [];")]
    fn = "function pctTxt(v) { return (typeof v === 'number') ? Math.round(v * 100) + '%' : '?'; }\n" \
         "const _escapeHtml = s => String(s);\nconst clockSkew = 100;\n"
    base = {"label": "7d", "used": 0.44, "last": 0.44, "resets_at": None, "at": "2026-12-24T12:00:00Z"}
    ws = [dict(base, state="ok", age_s=30), dict(base, state="ok", age_s=960), dict(base, state="old", used=None, age_s=9999),
          dict(base, state="none", used=None), dict(base, label="Fable 7d", state="ok", age_s=10),
          # by the socket: the moment without an age, and this clock is 100 s ahead of the server's
          dict(base, state="ok", at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 100 - 960)))]
    p = tmp_path / "t.js"
    p.write_text(fn + part + f"\nconst ws = {json.dumps(ws)};\nconsole.log(JSON.stringify([ws.map(windowNote), "
                 "shownWindows({windows: ws}).length, shownWindows({}).map(w => w.label), usageMeter(ws[2]), usageMeter(ws[4])]));")
    r = subprocess.run(["node", str(p)], capture_output=True, text=True, env=dict(os.environ, TZ="UTC"))
    assert r.returncode == 0, r.stderr
    notes, shown, none, old, fable = json.loads(r.stdout)
    assert notes[0] == "" and notes[1] == "16 min ago"
    assert notes[2].startswith("not known since ") and notes[2].endswith("12:00 (was 44%)")
    assert notes[5] == "16 min ago"
    assert shown == 5 and none == ["5h", "7d"]
    assert '<span class="acct-pct">?</span>' in old and "Fable 7d" in fable


def test_refresher_keeps_every_window_and_a_changed_fable_entry_does_not_stop_them(box, monkeypatch):
    r = script("statusline-usage-refresh")
    ans = fixture("claude-endpoint")["answer"]
    calls = []
    monkeypatch.setattr(r, "read_token", lambda: ("t", None))
    monkeypatch.setattr(r, "fetch", lambda tok, url: calls.append(url) or (200, None, json.dumps(ans).encode()))
    monkeypatch.setenv("CLANKER_USAGE_DIR", str(box.tmp / "usage"))
    box.login("U1")
    assert r.main(["x"]) == 0
    d = json.loads((box.tmp / "usage/usage.json").read_text())
    assert d["fable"]["percent"] == 34 and d["account"] == "U1"                       # F5 of the status line, as before
    assert d["rate_limits"]["seven_day"] == {"used_percentage": 44.1, "resets_at": WEEK}
    assert r.main(["x"]) == 0 and len(calls) == 1                                     # still one request in 300 s
    del next(i for i in ans["limits"] if i["kind"] == "weekly_scoped")["resets_at"]
    ans["limits"][0]["percent_precise"] = 50.0
    d["fetched_at"] = d["limits_at"] = 1000
    (box.tmp / "usage/usage.json").write_text(json.dumps(d))
    assert r.main(["x"]) == 1
    d = json.loads((box.tmp / "usage/usage.json").read_text())
    assert d["fetched_at"] == 1000 and d["fable"]["percent"] == 34 and d["limits_at"] > 1000
    assert d["rate_limits"]["seven_day"]["used_percentage"] == 50.0


def test_claude_accts_mirror_takes_the_endpoints_answer_when_no_session_talks(box):
    box.push(answered=NOW - 4000)
    box.endpoint(NOW - 30)
    box.push(answered=NOW - 4000, now=NOW)
    d = json.loads((box.tmp / "usage/limits/a1.json").read_text())
    assert (d["windows_at"], d["source"], d["seven_day"]) == (uf.iso(NOW - 30), "usage-endpoint", 0.441)
    assert d["report"]["at"] == NOW - 4000                                            # the live reading keeps its own time


# ─── agy: the same rules ───────────────────────────────────────────────────

def agy_read(states, panes=None, error=None, **host):
    h = {"name": "gem", "user": "u", "projects": {}, **host}
    return {"host": h, "user": "u", "error": error, "states": states, "projects": {}, "turns": {},
            "panes": panes or []}


def agy_state(at, week=0.2, pane="%1", **more):
    s = dict(fixture("agy")["statusline"])
    s["quota"] = {"gemini-weekly": {"remaining_fraction": round(1 - week, 4), "reset_time": uf.iso(NOW + 86400)},
                  "gemini-5h": {"remaining_fraction": 0.9, "reset_time": uf.iso(NOW + 3600)}}
    s.update(more.pop("state", {}))
    return {"at": at, "pane": pane, "state": s, "said_at": at, **more}


@pytest.fixture
def agy_box(box, monkeypatch):
    monkeypatch.setattr(agy, "hosts", lambda: {"gem": {"name": "gem", "user": "u", "projects": {}}})
    monkeypatch.setattr(uf.time, "time", lambda: NOW)
    return box


def test_agy_an_idle_session_redrawn_now_does_not_win(agy_box):
    """The host on 2026-12-24: a session redrawn 3 h ago showed 7 % used, with a 5-hour reset 4 days back."""
    redrawn = agy_state(NOW - 10, week=0.07)
    redrawn["state"]["quota"]["gemini-5h"]["reset_time"] = uf.iso(NOW - 4 * 86400)
    told = agy_state(NOW - 600, week=1.0, pane="%2")
    u = agy.usage([agy_read([told, redrawn])])[0]
    assert (u["seven_day"], u["figure_at"]) == (1.0, uf.iso(NOW - 600))
    # the script on the host says it outright
    u = agy.usage([agy_read([told, dict(agy_state(NOW - 10, week=0.07), quota_at=NOW - 5000)])])[0]
    assert u["seven_day"] == 1.0


def test_agy_the_host_script_keeps_the_time_of_the_quota(tmp_path):
    s = script("agy-statusline")
    p = tmp_path / "1.json"
    pay = agy_state(0)["state"]

    def run(now, d):
        rec = {"at": now, "state": d, **s.quota_time(str(p), d, now)}
        p.write_text(json.dumps(rec))
        return rec
    more = dict(pay, context_window={"total_output_tokens": pay["context_window"]["total_output_tokens"] + 5})
    assert "quota_at" not in run(100, pay)                       # first sight: its age is not known
    assert run(200, more)["quota_at"] == 200                     # an answer
    assert run(300, more)["quota_at"] == 200                     # a resize
    r = run(400, dict(more, quota=None))
    assert r["quota_at"] == 200 and r["last_quota"] == pay["quota"]
    assert run(500, dict(more, quota=None))["last_quota"] == pay["quota"]
    assert "last_quota" not in run(600, dict(more, quota=None, email="other@example.com"))


def test_agy_no_quota_erases_nothing_and_logins_do_not_mix(agy_box):
    fresh = agy_state(NOW - 5, state={"quota": None}, last_quota=agy_state(0, week=0.4)["state"]["quota"], quota_at=NOW - 60)
    other = agy_state(NOW - 30, week=0.9, pane="%2", state={"email": "other@example.com"})
    u = agy.usage([agy_read([other, fresh])])[0]
    assert u["seven_day"] == 0.4 and u["figure_at"] == uf.iso(NOW - 60)


def test_agy_usage_command_fills_in_and_an_old_agy_is_not_run(agy_box, monkeypatch):
    class P:
        returncode, stderr, stdout = 0, "", json.dumps(fixture("agy")["usage"])
    seen = []
    monkeypatch.setattr(agy.remote, "run", lambda h, s, **k: seen.append(s) or P)
    monkeypatch.setattr(agy.time, "time", lambda: NOW - 5)
    assert agy.fetch_usage(agy.hosts()["gem"]) is None
    monkeypatch.setattr(agy.time, "time", lambda: NOW)
    u = agy.usage([agy_read([agy_state(NOW - 4000)])])[0]
    assert (u["seven_day"], u["figure_source"], u["stale"]) == (1.0, "agy usage", False)
    assert [w["label"] for w in u["windows"] if w["state"] != "none"] == ["3p 5h", "3p 7d", "gemini 7d"]
    assert seen[0].index("grep") < seen[0].index("usage --json")            # no `usage` command: it would be a prompt
    P.stdout = "this agy has no usage command\n"
    assert "no usage command" in agy.fetch_usage(agy.hosts()["gem"])
    assert agy.usage([agy_read([])])[0]["seven_day"] == 1.0                 # a failure keeps the last answer


# ─── the watchdog: every link, broken ──────────────────────────────────────

class Watch:
    """Runs the check once a minute with faked time, sessions and sources."""

    def __init__(self, box, monkeypatch):
        self.box, self.mp, self.asks = box, monkeypatch, 0
        self.now = float(NOW)
        self.recs = [{"slot": "a1", "kind": "interactive", "entrypoint": "cli", "sessionId": "s1", "sessions_dir": "x"}]
        self.said, self.cost, self.live, self.answers = 0.0, 0.0, True, "ok"
        self.rate, self.reads = {"seven_day": {"used_percentage": 44, "resets_at": WEEK}}, []
        monkeypatch.setattr(uf.time, "time", lambda: self.now)
        monkeypatch.setattr(usage_watch, "_last_answer", lambda recs, after: self.said if self.said > after else None)
        monkeypatch.setattr(usage_watch, "refresh_claude", self.refresh)
        monkeypatch.setattr(agy, "read_all", lambda: self.reads)
        rows = json.loads((box.tmp / "acct" / "slots.json").read_text())      # no process for each minute
        home = str(box.home_dir)
        places = [accounts._place(r, home) for r in rows]
        monkeypatch.setattr(accounts, "slots", lambda online=False: [accounts._shape(r, home, places) for r in rows])

    def refresh(self, _slot=None):
        self.asks += 1
        if self.answers == "ok":
            self.box.endpoint(int(self.now))
        else:
            (self.box.tmp / "usage").mkdir(exist_ok=True)
            with open(self.box.tmp / "usage/usage.err", "a") as f:
                f.write(f"{uf.iso(self.now)} {self.answers}; cache kept (age 1 s); next try x\n")

    def run(self, minutes, working=True):
        fired = []
        for m in range(minutes):
            self.now += 60
            if working:
                self.said, self.cost = self.now - 5, self.cost + 1
            if self.live and self.recs:
                self.box.push(cost=self.cost, now=int(self.now), rate=self.rate)
            if self.recs and self.live and m % 5 == 0:
                self.refresh()                       # what a session's statusline starts
            alerts.check_usage(self.now) and fired.append(m + 1)
        return fired

    def alert(self, key="usage-a1"):
        p = self.box.tmp / "data" / "alerts" / f"{key}.json"
        return json.loads(p.read_text()) if p.exists() else None


@pytest.fixture
def watch(box, monkeypatch):
    import claude_registry
    w = Watch(box, monkeypatch)
    monkeypatch.setattr(claude_registry, "read_all", lambda sl=None: w.recs)
    return w


def test_watchdog_is_quiet_in_normal_work_and_when_nobody_works(watch):
    assert watch.run(60) == []
    watch.answers = "access token expired at 2026-12-25T00:00:00Z; Claude Code renews it"
    assert watch.run(120, working=False) == []                  # a night: sessions idle, the login ran out
    watch.recs = []
    assert watch.run(120, working=False) == [] and watch.alert() is None
    watch.recs, watch.answers = [{"slot": "a1"}], "ok"
    assert watch.run(30) == []                                  # the first answer after hours is no fault


@pytest.mark.parametrize("fault,words", [
    ("statusline", "no session's status line has reported since"),
    ("payload", "Claude Code 2.1.354 sends no limits that clanker can read (rate_limits: absent)"),
    ("renamed", "sends no limits that clanker can read (rate_limits: week)"),
    ("endpoint", "the usage endpoint has not answered since")])
def test_watchdog_names_the_broken_link_of_claude_and_clears_itself(watch, fault, words):
    assert watch.run(20) == []
    if fault == "statusline":
        watch.live = False
    elif fault == "endpoint":
        watch.answers = "HTTP 429; retry-after 0 s"
    else:
        watch.rate = None if fault == "payload" else {"week": {"pct": 44}}
    fired = watch.run(35)
    assert fired and 10 <= fired[0] <= 20, fired
    a = watch.alert()
    assert words in a["message"] and a["severity"] == "info" and "still comes from" in a["message"]
    assert len(os.listdir(watch.box.tmp / "data" / "alerts")) == 1
    if fault == "endpoint":
        assert "HTTP 429" in a["message"]
    else:                                                       # the other source holds the figure meanwhile
        assert watch.box.slot(now=watch.now)["figure_source"] == "endpoint"
    watch.live, watch.answers, watch.rate = True, "ok", {"seven_day": {"used_percentage": 45, "resets_at": WEEK}}
    watch.run(6)
    assert watch.alert() is None


def test_watchdog_both_links_broken_is_one_warning_and_no_number(watch):
    watch.run(20)
    watch.live, watch.answers = False, "network: timed out"
    watch.run(60)
    a = watch.alert()
    assert a["severity"] == "warning" and "status line" in a["message"] and "timed out" in a["message"]
    f = watch.box.slot(now=watch.now)
    assert f["seven_day"] is None and f["stale"]


def test_watchdog_fills_in_for_an_account_without_sessions_and_asks_seldom(watch):
    watch.recs = []
    watch.run(120, working=False)
    assert watch.box.slot(now=watch.now)["stale"] is False
    assert watch.asks <= 10                                     # two accounts, one request in 30 min each


def test_watchdog_agy_links(watch, monkeypatch):
    host = {"name": "gem", "user": "u", "projects": {}}
    monkeypatch.setattr(agy, "hosts", lambda: {"gem": host})
    monkeypatch.setattr(agy, "classify", lambda p, st: ("waiting", True))
    monkeypatch.setattr(agy, "pane_state", lambda p, sts: next((s for s in sts if s["pane"] == p["pane"]), None))
    err = [None]

    def fetch(h):
        c = {"gem": {"at": watch.now, "answer": fixture("agy")["usage"], "error": err[0]}}
        os.makedirs(os.path.dirname(agy._usage_cache_path()), exist_ok=True)
        json.dump(c, open(agy._usage_cache_path(), "w"))
        return err[0]
    monkeypatch.setattr(agy, "fetch_usage", fetch)

    def play(minutes, make):
        first = None
        for m in range(minutes):
            watch.now += 60
            watch.reads = [make(watch.now)]
            alerts.check_usage(watch.now)
            first = first or (watch.alert("usage-agy-gem") and m + 1)
        return first
    pane = [{"pane": "%1", "session": "demo-agy"}]
    ok = lambda now: agy_read([agy_state(now - 5)], pane)
    watch.recs = []
    assert play(40, ok) is None
    assert play(60, lambda now, t=watch.now: agy_read([agy_state(t)], pane)) is None               # nobody works
    broken = {
        "does not report from demo-agy": lambda now, t=watch.now: agy_read([agy_state(t, said_at=now - 5)], pane),
        "agy 9.9.9 sends no quota": lambda now: agy_read([agy_state(now - 5, state={"quota": None, "version": "9.9.9"})], pane),
        "gem cannot be read: no answer": lambda now: agy_read([], pane, error="no answer")}
    for words, make in broken.items():
        first = play(30, make)
        assert first and 10 <= first <= 20, (words, first)
        assert words in watch.alert("usage-agy-gem")["message"]
        assert play(8, ok) is None or watch.alert("usage-agy-gem") is None
    err[0] = "this agy has no usage command"
    fetch(host)
    assert play(30, ok) and "no usage command" in watch.alert("usage-agy-gem")["message"]
    err[0] = None
    play(15, ok)
    assert watch.alert("usage-agy-gem") is None


def test_the_last_answer_is_read_from_the_transcript(tmp_path, monkeypatch):
    import turns
    p = tmp_path / "t.jsonl"
    rows = [{"type": "assistant", "timestamp": "2026-12-24T10:00:00Z"},
            {"type": "assistant", "timestamp": "2026-12-24T11:00:00Z", "isApiErrorMessage": True}, {"type": "user"}]
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    monkeypatch.setattr(turns, "transcript_path", lambda r: str(p))
    want = uf.epoch("2026-12-24T10:00:00Z")
    assert usage_watch._last_answer([{}], 0) == want and usage_watch._last_answer([{}], want) is None
