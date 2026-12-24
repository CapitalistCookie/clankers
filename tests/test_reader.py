"""Reader-mode transcript parsing — hermetic (synthetic transcript files)."""

import json
import os
import subprocess
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))

import reader  # noqa: E402
import remote  # noqa: E402


def _w(f, obj):
    f.write(json.dumps(obj) + "\n")


def _mk_transcript(path):
    with open(path, "w") as f:
        _w(f, {"type": "user", "timestamp": "T1",
               "message": {"content": "fix the login bug"}})
        _w(f, {"type": "assistant", "timestamp": "T2", "message": {"content": [
            {"type": "text", "text": "Looking at the auth module.\n\n| a | b |\n|---|---|\n| 1 | 2 |"},
            {"type": "tool_use", "name": "Bash",
             "input": {"command": "pytest tests/ -q\n# second line ignored"}},
        ]}})
        _w(f, {"type": "user", "timestamp": "T3", "message": {"content": [
            {"type": "tool_result", "is_error": True, "content": "boom"}]}})
        _w(f, {"type": "user", "timestamp": "T4",
               "message": {"content": "<system-reminder>noise</system-reminder>"}})
        _w(f, {"type": "assistant", "timestamp": "T5", "message": {"content": [
            {"type": "text", "text": "Fixed — tests green."}]}})
        f.write("{not json\n")
        _w(f, {"type": "user", "timestamp": "T6",
               "message": {"content": "<command-name>/goal</command-name><command-args>x</command-args>"}})


def test_parse_units_roles_tools_and_noise_filtering():
    with tempfile.TemporaryDirectory() as tmp:
        p = os.path.join(tmp, "t.jsonl")
        _mk_transcript(p)
        out = reader.parse_tail(p)
        roles = [u["role"] for u in out["units"]]
        assert roles == ["user", "assistant", "result", "note", "assistant", "user"]
        a = out["units"][1]
        assert "auth module" in a["text"] and "| a | b |" in a["text"]
        assert a["tools"] == [{"name": "Bash", "detail": "pytest tests/ -q"}]
        assert out["units"][2]["errors"] == 1
        # every tool_result now carries an expandable body (ok flag + text)
        assert out["units"][2]["bodies"] == [{"ok": False, "text": "boom"}]
        assert out["units"][-1]["text"] == "/goal x"   # command wrapper unwrapped
        assert out["reset"] is True and out["offset"] == out["size"]


def test_tool_result_bodies_expandable():
    """Every tool_result becomes an expandable body ({ok, text}), not just error
    carriers: string content is kept verbatim, list content extracts text pieces
    (non-text blocks -> placeholder), and long output truncates to 1500 chars."""
    with tempfile.TemporaryDirectory() as tmp:
        p = os.path.join(tmp, "t.jsonl")
        with open(p, "w") as f:
            _w(f, {"type": "user", "message": {"content": [
                {"type": "tool_result", "content": "ok output here"}]}})
            _w(f, {"type": "user", "message": {"content": [
                {"type": "tool_result", "is_error": True, "content": [
                    {"type": "text", "text": "line one"},
                    {"type": "image", "source": {}}]}]}})
            _w(f, {"type": "user", "message": {"content": [
                {"type": "tool_result", "content": "x" * 4000}]}})
        out = reader.parse_tail(p)
        assert [u["role"] for u in out["units"]] == ["result", "result", "result"]
        # (1) non-error string result: ok True, full text, errors 0
        assert out["units"][0]["errors"] == 0
        assert out["units"][0]["bodies"] == [{"ok": True, "text": "ok output here"}]
        # (2) error result, list content: text kept, non-text -> placeholder
        assert out["units"][1]["errors"] == 1
        assert out["units"][1]["bodies"] == [
            {"ok": False, "text": "line one\n[non-text result]"}]
        # (3) long output is cut, and says how long it was
        assert out["units"][2]["bodies"] == [{"ok": True, "text": "x" * 1500, "cut": 4000}]


def test_incremental_offset_and_partial_last_line():
    with tempfile.TemporaryDirectory() as tmp:
        p = os.path.join(tmp, "t.jsonl")
        _mk_transcript(p)
        first = reader.parse_tail(p)
        # append one complete + one PARTIAL record
        with open(p, "a") as f:
            _w(f, {"type": "user", "timestamp": "T7",
                   "message": {"content": "next step please"}})
            f.write('{"type":"assistant","message":{"content":[{"type":"te')
        out = reader.parse_tail(p, offset=first["offset"])
        assert [u["text"] for u in out["units"]] == ["next step please"]
        assert out["reset"] is False
        # the partial record was NOT consumed; completing it yields it next call
        with open(p, "a") as f:
            f.write('xt","text":"done"}]}}\n')
        out2 = reader.parse_tail(p, offset=out["offset"])
        assert [u["role"] for u in out2["units"]] == ["assistant"]
        assert out2["units"][0]["text"] == "done"


def test_backward_pagination_reaches_session_start(monkeypatch):
    # Small window so a 30-record transcript spans several pages.
    monkeypatch.setattr(reader, "TAIL_BYTES", 600)
    monkeypatch.setattr(reader, "READ_BUDGET", 600)
    monkeypatch.setattr(reader, "MAX_UNITS", 1000)
    with tempfile.TemporaryDirectory() as tmp:
        p = os.path.join(tmp, "t.jsonl")
        with open(p, "w") as f:
            for i in range(30):
                _w(f, {"type": "user", "timestamp": f"T{i}",
                       "message": {"content": f"message number {i:03d}"}})
        tail = reader.parse_tail(p)
        assert tail["start"] > 0          # window did not cover the whole file
        texts = [u["text"] for u in tail["units"]]
        cursor, pages = tail["start"], 0
        while True:
            win = reader.parse_window(p, cursor)
            texts = [u["text"] for u in win["units"]] + texts
            pages += 1
            assert pages < 50, "pagination did not terminate"
            if win["at_start"]:
                break
            cursor = win["start"]
        # walked back to the very first record, no gaps, no duplicates
        assert texts == [f"message number {i:03d}" for i in range(30)]
        assert pages >= 2


def test_rotation_resets():
    with tempfile.TemporaryDirectory() as tmp:
        p = os.path.join(tmp, "t.jsonl")
        _mk_transcript(p)
        big = reader.parse_tail(p)["offset"]
        with open(p, "w") as f:   # rewritten shorter (rotation)
            _w(f, {"type": "user", "message": {"content": "fresh"}})
        out = reader.parse_tail(p, offset=big)
        assert out["reset"] is True
        assert [u["text"] for u in out["units"]] == ["fresh"]


# ── Antigravity CLI (agy) JSONL parsing & remote bounded reader tests ────────

def test_what_an_agy_tool_did_to_a_file_is_in_its_call(tmp_path):
    """Recorded from agy 1.6.4 (2026-12-24): the calls of step 3 have their results in steps 4 and 5."""
    def call(*tools):
        return reader.parse_agy_line({"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "step_index": 3,
                                      "tool_calls": [{"name": n, "args": a} for n, a in tools]})["tools"]
    edit, new, read, run = call(
        ("edit_file", {"Path": "/p/demo.py", "Edits": [{"Target": "def load(path)", "Replacement": "def load_text(path)"},
                                                       {"Target": "limit = 1000", "Replacement": "limit = 2000"}]}),
        ("write_file", {"Path": "/p/conf.yaml", "Content": "name: demo\nlimit: 2000\n", "Overwrite": True}),
        ("read_file", {"Path": "/p/demo.py"}), ("run_command", {"CommandLine": "ls"}))
    assert [t.get("step") for t in (edit, new, read, run)] == [4, 5, 6, None] and read["path"] == "/p/demo.py"
    d = edit["diffs"][0]
    assert (d["path"], d["add"], d["del"], d["free"]) == ("/p/demo.py", 2, 2, True)
    assert [h["lines"] for h in d["hunks"]] == [["-def load(path)", "+def load_text(path)"], ["-limit = 1000", "+limit = 2000"]]
    assert new["diffs"] == [{"path": "/p/conf.yaml", "add": 2, "del": 0, "hunks": [{"old": 1, "at": 1, "lines": ["+name: demo", "+limit: 2000"]}]}]
    # one long text for another: only what changed, with three lines around it
    old = [f"line {i}" for i in range(20)]
    d = call(("edit_file", {"Path": "/p/a", "Target": "\n".join(old), "Replacement": "\n".join(old[:10] + ["new"] + old[11:])}))[0]["diffs"][0]
    assert d["hunks"] == [{"old": 8, "at": 8, "lines": [" line 7", " line 8", " line 9", "-line 10", "+new", " line 11", " line 12", " line 13"]}]
    big = call(("edit_file", {"Path": "/p/a", "Target": "a\n" * 5000, "Replacement": "b\n" * 5000}))[0]["diffs"][0]
    assert big["rows"] == 10000 and len(big["hunks"][0]["lines"]) == reader.DIFF_ROWS
    for a in ({}, {"Path": 5, "Target": "a", "Replacement": "b"}, {"Path": "/p", "Edits": "x"}, {"Path": "/p", "Edits": [None]},
              {"Path": "/p", "Target": "same", "Replacement": "same"}):
        assert "diffs" not in call(("edit_file", a))[0]
    done = reader.parse_agy_line({"source": "MODEL", "type": "GENERIC", "status": "DONE", "step_index": 4, "content": "Applied 2 edits"})
    assert done["step"] == 4
    assert "load_text" in reader._shown_text({"tools": [edit]})            # the search finds it


def test_an_image_that_agy_read_is_a_mark():
    """A line of agy 1.6.4, recorded on 2026-12-24 (its paths shortened)."""
    got = reader.parse_agy_line(json.loads(
        '{"step_index":4,"source":"MODEL","type":"GENERIC","status":"DONE","created_at":"2026-12-24T16:13:15Z","content":'
        '"Created At: 2026-12-24T16:13:15Z\\nCompleted At: 2026-12-24T16:13:16Z\\nShowing binary file of type image/png '
        '(MediaResolution=high)","media":[{"mime_type":"image/png","uri":"/h/.tempmediaStorage/media_be.png"}]}'))
    assert json.dumps(got).count("[image]") == 1 and "image/png (MediaResolution=high)\\n[image]" in json.dumps(got)


def test_parse_agy_all_line_types_and_stringified_args():
    # 1. USER_EXPLICIT / USER_INPUT
    u = reader.parse_agy_line({
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "created_at": "2026-12-18T10:00:00Z",
        "content": "  investigate latency spike  ",
    })
    assert u == {
        "role": "user",
        "ts": "2026-12-18T10:00:00Z",
        "text": "investigate latency spike",
        "tools": [],
    }
    assert reader.parse_agy_line({
        "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "   "
    }) is None

    # 2. MODEL / PLANNER_RESPONSE with text + JSON-stringified tool_calls args
    a = reader.parse_agy_line({
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": "2026-12-18T10:00:05Z",
        "content": "Checking files and running tests.",
        "tool_calls": [
            {"name": "read_file", "args": {"Path": '"/work/app.py"', "StartLine": "1"}},
            {"name": "run_command", "args": {"CommandLine": '"pytest -q\\n# second line"'}},
            {"name": "edit_file", "args": '{"TargetFile": "/work/lib.py"}'},
            {"name": "search_web", "args": {"query": '"asyncio to_thread"'}},
            {"name": "manage_task", "args": {"Action": '"list"'}},
        ],
    })
    assert a["role"] == "assistant"
    assert a["ts"] == "2026-12-18T10:00:05Z"
    assert a["text"] == "Checking files and running tests."
    assert "error" not in a
    assert a["tools"] == [
        {"name": "read_file", "detail": "/work/app.py"},
        {"name": "run_command", "detail": "pytest -q"},
        {"name": "edit_file", "detail": "/work/lib.py"},
        {"name": "search_web", "detail": "asyncio to_thread"},
        {"name": "manage_task", "detail": "list"},
    ]

    # Empty PLANNER_RESPONSE is skipped
    assert reader.parse_agy_line({
        "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE"
    }) is None

    # PLANNER_RESPONSE status=ERROR with no content produces an error note + error=True
    err_p = reader.parse_agy_line({
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "ERROR",
        "error": "rate limit exceeded",
        "created_at": "2026-12-18T10:01:00Z",
    })
    assert err_p["role"] == "assistant"
    assert err_p["error"] is True
    assert "Planner error" in err_p["text"] and "rate limit exceeded" in err_p["text"]

    # 3. MODEL / GENERIC — strips leading Created At / Completed At headers, preserves body
    res_ok = reader.parse_agy_line({
        "source": "MODEL",
        "type": "GENERIC",
        "status": "DONE",
        "exit_code": 0,
        "created_at": "2026-12-18T10:00:06Z",
        "content": (
            "Created At: 2026-12-18T10:00:06Z\n"
            "Completed At: 2026-12-18T10:00:07Z\n"
            "32 passed in 1.1s\nCreated At: kept inside body"
        ),
    })
    assert res_ok == {
        "role": "result",
        "ts": "2026-12-18T10:00:06Z",
        "text": "",
        "errors": 0,
        "bodies": [{"ok": True, "text": "32 passed in 1.1s\nCreated At: kept inside body"}],
        "tools": [],
    }

    # Non-zero exit_code marks result as error even when status is DONE
    res_exit = reader.parse_agy_line({
        "source": "MODEL",
        "type": "GENERIC",
        "status": "DONE",
        "exit_code": 2,
        "content": "Created At: 2026-12-18T10:00:08Z\nAssertionError: boom",
    })
    assert res_exit["errors"] == 1
    assert res_exit["bodies"] == [{"ok": False, "text": "AssertionError: boom"}]

    # status=ERROR or INVALID marks result as error + truncates at RESULT_TRUNC
    res_err = reader.parse_agy_line({
        "source": "MODEL",
        "type": "GENERIC",
        "status": "ERROR",
        "content": "Created At: T\n" + ("E" * 3000),
    })
    assert res_err["errors"] == 1
    assert res_err["bodies"][0]["ok"] is False
    assert len(res_err["bodies"][0]["text"]) == reader.RESULT_TRUNC

    # 4. SYSTEM / ERROR_MESSAGE
    sys_err = reader.parse_agy_line({
        "source": "SYSTEM",
        "type": "ERROR_MESSAGE",
        "created_at": "2026-12-18T10:02:00Z",
        "content": "Context window overflow",
    })
    assert sys_err == {
        "role": "result",
        "ts": "2026-12-18T10:02:00Z",
        "text": "",
        "errors": 1,
        "bodies": [{"ok": False, "text": "Context window overflow"}],
        "tools": [],
    }

    # 5. Ignored system lines


@pytest.mark.parametrize("rec,label,text", [
    # the shapes of agy 1.6.4 (host transcripts of 2026-12-18)
    ({"source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": "<SYSTEM_MESSAGE>\n[Message] timestamp=T sender=c1/task-100 "
      "priority=MESSAGE_PRIORITY_HIGH content=Task id \"c1/task-100\" finished with result:\nCommand exited with code 0.\n\n"
      "Command output:\n12 passed\n</SYSTEM_MESSAGE>"}, "Background task: command exited with code 0", "12 passed"),
    ({"source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": "<SYSTEM_MESSAGE>\n[Message] timestamp=T sender=c1/task-9 "
      "priority=MESSAGE_PRIORITY_LOW content=Task id \"c1/task-9\" was canceled with result:\nTool execution was canceled\n"
      "</SYSTEM_MESSAGE>"}, "Background task: canceled", "Tool execution"),
    ({"source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": "<SYSTEM_MESSAGE>\n[Message] timestamp=T sender=c2 "
      "priority=MESSAGE_PRIORITY_HIGH content=The audit is through.\nTwo faults.\n</SYSTEM_MESSAGE>"},
     "Message from another agent: The audit is through.", "Two faults."),
    ({"source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": "<SYSTEM_MESSAGE>\n[Message] timestamp=T sender=system "
      "priority=MESSAGE_PRIORITY_LOW content=[Notice] All your subagents have been stopped\n</SYSTEM_MESSAGE>"},
     "System reminder", "[Notice]"),
    ({"source": "SYSTEM", "type": "CHECKPOINT", "content": "# Resuming from a compaction"},
     "Summary of the earlier conversation", "# Resuming"),
    ({"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "CANCELED", "content": "Half of it"},
     "You interrupted the agent", "Half of it"),
    ({"source": "MODEL", "type": "GENERIC", "status": "CANCELED", "content": "Step was canceled"},
     "You interrupted the agent", ""),
])
def test_what_agy_puts_in_itself_is_a_note_as_for_claude(rec, label, text):
    u = reader.parse_agy_line(rec)
    assert (u["role"], u["label"]) == ("note", label) and text in u["text"]


def test_an_agy_answer_comes_whole(tmp_path, monkeypatch):
    # agy cuts each long text in transcript.jsonl to about 4 KB; transcript_full.jsonl beside it has all of it
    import subprocess
    import remote
    d = tmp_path / ".gemini"
    d.mkdir()
    rec = {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "x" * 9000}
    (d / "transcript_full.jsonl").write_text(json.dumps(rec) + "\n")
    (d / "transcript.jsonl").write_text(json.dumps(dict(rec, content="x" * 4000, truncated_fields=["content"])) + "\n")
    monkeypatch.setattr(remote, "run", lambda h, c, **k: subprocess.run(["sh", "-c", c], capture_output=True, text=True))
    out = reader.parse_remote_tail({"name": "box"}, "u", str(d / "transcript.jsonl"))
    assert len(out["units"][0]["text"]) == 9000


def test_parse_tail_reads_agy_jsonl_seamlessly(tmp_path):
    p = tmp_path / "transcript.jsonl"
    with open(p, "w", encoding="utf-8") as f:
        _w(f, {"source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": "boot"})
        _w(f, {"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "T1", "content": "hello agy"})
        _w(f, {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "T2",
               "content": "Running check.", "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"uname -a"'}}]})
        _w(f, {"source": "MODEL", "type": "GENERIC", "status": "DONE", "exit_code": 0, "created_at": "T3",
               "content": "Created At: T3\nCompleted At: T3\nLinux host"})
        _w(f, {"source": "SYSTEM", "type": "ERROR_MESSAGE", "created_at": "T4", "content": "transient err"})

    out = reader.parse_tail(str(p))
    assert [u["role"] for u in out["units"]] == ["note", "user", "assistant", "result", "result"]
    assert out["units"][1]["text"] == "hello agy"
    assert out["units"][2]["tools"] == [{"name": "run_command", "detail": "uname -a"}]
    assert out["units"][3]["bodies"] == [{"ok": True, "text": "Linux host"}]
    assert out["units"][4]["bodies"] == [{"ok": False, "text": "transient err"}]


def _local_remote_run_factory(fake_home, calls_log):
    """Return a fake remote.run that executes the SSH Python snippet locally with HOME=fake_home."""
    def _fake_run(host, script, user=None, timeout=10, input=None, retry_down=False):
        calls_log.append((host, user, timeout, script))
        env = dict(os.environ)
        env["HOME"] = str(fake_home)
        return subprocess.run(
            script, shell=True, capture_output=True, text=True, timeout=timeout, env=env
        )
    return _fake_run


def test_resolve_remote_agy_transcript_and_traversal_defense(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(remote, "run", _local_remote_run_factory(tmp_path, calls))
    host = {"name": "box1", "address": "127.0.0.1", "user": "dev"}

    cid = "conv-1234-abcd"
    primary = tmp_path / ".gemini" / "antigravity-cli" / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    primary.parent.mkdir(parents=True)
    primary.write_text('{"source":"USER_EXPLICIT","type":"USER_INPUT","content":"hi"}\n')

    fb = tmp_path / ".gemini" / "antigravity" / "brain" / cid / "transcript.jsonl"
    fb.parent.mkdir(parents=True)
    fb.write_text('{"source":"USER_EXPLICIT","type":"USER_INPUT","content":"fb"}\n')

    # Prefers antigravity-cli path when cid exists
    got = reader.resolve_remote_agy_transcript(host, "dev", cid=cid, fallback_path=str(fb))
    assert got == str(primary.resolve())

    # Falls back to fallback_path when primary cid path is absent
    got_fb = reader.resolve_remote_agy_transcript(host, "dev", cid="missing-cid", fallback_path=str(fb))
    assert got_fb == str(fb.resolve())

    # Path traversal and non-jsonl targets are rejected BEFORE spawning SSH
    before_calls = len(calls)
    assert reader.resolve_remote_agy_transcript(host, "dev", cid="../etc/passwd") is None
    assert reader.resolve_remote_agy_transcript(host, "dev", cid="a/b") is None
    assert reader.resolve_remote_agy_transcript(host, "dev", fallback_path="/tmp/../../etc/passwd.jsonl") is None
    assert reader.resolve_remote_agy_transcript(host, "dev", fallback_path="/etc/passwd") is None
    assert reader.resolve_remote_agy_transcript(host, "dev", fallback_path="/tmp/bad\nline.jsonl") is None
    assert len(calls) == before_calls


def test_parse_remote_tail_incremental_and_window_pagination(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(remote, "run", _local_remote_run_factory(tmp_path, calls))
    monkeypatch.setattr(reader, "TAIL_BYTES", 600)
    monkeypatch.setattr(reader, "READ_BUDGET", 600)
    monkeypatch.setattr(reader, "MAX_UNITS", 1000)
    host = {"name": "box1", "address": "127.0.0.1", "user": "dev"}

    p = tmp_path / "agy_transcript.jsonl"
    with open(p, "w", encoding="utf-8") as f:
        for i in range(25):
            _w(f, {
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": f"T{i:02d}",
                "content": f"agy turn — number {i:03d}",
            })

    # 1. Initial bounded tail read
    tail = reader.parse_remote_tail(host, "dev", str(p))
    assert tail["reset"] is True
    assert tail["start"] > 0
    assert tail["offset"] == tail["size"]

    # 2. Backward pagination via parse_remote_window reaches session start cleanly
    texts = [u["text"] for u in tail["units"]]
    cursor, pages = tail["start"], 0
    while True:
        win = reader.parse_remote_window(host, "dev", str(p), cursor)
        texts = [u["text"] for u in win["units"]] + texts
        pages += 1
        assert pages < 50
        if win["at_start"]:
            break
        cursor = win["start"]
    assert texts == [f"agy turn — number {i:03d}" for i in range(25)]
    assert pages >= 2

    # 3. Incremental append + partial line preservation
    with open(p, "a", encoding="utf-8") as f:
        _w(f, {
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "T25",
            "content": "step 25 done",
        })
        f.write('{"source":"USER_EXPLICIT","type":"USER_INPUT","content":"part')
    inc = reader.parse_remote_tail(host, "dev", str(p), offset=tail["offset"])
    assert inc["reset"] is False
    assert [u["text"] for u in inc["units"]] == ["step 25 done"]

    # Complete the partial line and read again
    with open(p, "a", encoding="utf-8") as f:
        f.write('ial finished"}\n')
    inc2 = reader.parse_remote_tail(host, "dev", str(p), offset=inc["offset"])
    assert inc2["reset"] is False
    assert [u["text"] for u in inc2["units"]] == ["partial finished"]

    # 4. Unsafe path / RemoteError fail safely with empty schema
    assert reader.parse_remote_tail(host, "dev", "/tmp/../etc/passwd.jsonl")["units"] == []
    assert reader.parse_remote_window(host, "dev", "/tmp/../etc/passwd.jsonl", 100)["at_start"] is True

    def _boom(*args, **kwargs):
        raise remote.RemoteError("ssh down")
    monkeypatch.setattr(remote, "run", _boom)
    err_tail = reader.parse_remote_tail(host, "dev", str(p))
    assert err_tail == {"units": [], "offset": 0, "start": 0, "size": 0, "reset": True}
    err_win = reader.parse_remote_window(host, "dev", str(p), 100)
    assert err_win == {"units": [], "start": 0, "at_start": True}


# ─── Chat tells the truth (audit 2026-12-23: F01, F03, F08, F21, F22) ───

def _read_all(p):
    """Every unit, as an open Chat gets them (from byte 0 on) and as scrolling back gives them."""
    on, off = [], 0
    while off < os.path.getsize(p):
        out = reader.parse_tail(p, off)
        assert out["offset"] > off, "it stopped"
        on, off = on + out["units"], out["offset"]
    page = reader.parse_tail(p)
    back, cur = page["units"], page["start"]
    while cur > 0:
        w = reader.parse_window(p, cur)
        assert w["start"] < cur, "it stopped"
        back, cur = w["units"] + back, w["start"]
    return on, back


def test_a_huge_record_stops_nothing_and_no_page_has_a_hole(tmp_path, monkeypatch):
    p = str(tmp_path / "t.jsonl")
    shot = {"type": "user", "message": {"content": [{"type": "tool_result", "content": [
        {"type": "image", "source": {"data": "A" * 700_000}}]}]}}
    with open(p, "w") as f:
        for i in range(150):                                 # more than one page
            _w(f, {"type": "user", "message": {"content": f"before {i}"}})
        _w(f, shot)
        _w(f, {"type": "user", "message": {"content": "after"}})
    assert len(reader.parse_tail(p)["units"]) == reader.MAX_UNITS
    on, back = _read_all(p)
    want = [f"before {i}" for i in range(150)] + ["", "after"]
    assert [u["text"] for u in on] == [u["text"] for u in back] == want
    assert [u["at"] for u in on] == [u["at"] for u in back]
    assert on[-2]["bodies"] == [{"ok": True, "text": "[non-text result]"}]
    # one that is too large even for that: skipped, and said so
    monkeypatch.setattr(reader, "LINE_MAX", 600_000)
    on, back = _read_all(p)
    assert [u["role"] for u in on[-3:]] == ["user", "note", "user"] and "not shown" in on[-2]["label"]
    assert [u["at"] for u in on] == [u["at"] for u in back]
    # and the same one while it is still being written: wait for its end
    with open(p, "a") as f:
        f.write(json.dumps(shot))
    end = on[-1]["at"] + len(json.dumps({"type": "user", "message": {"content": "after"}})) + 1
    assert reader.parse_tail(p, end)["offset"] == end and reader.parse_tail(p)["units"][-1]["text"] == "after"


def test_a_page_goes_back_over_records_that_show_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(reader, "TAIL_BYTES", 4096)
    monkeypatch.setattr(reader, "READ_BUDGET", 4096)
    p = str(tmp_path / "t.jsonl")
    with open(p, "w") as f:
        _w(f, {"type": "user", "message": {"content": "the only message"}})
        for _ in range(300):
            _w(f, {"type": "api-request", "pad": "x" * 200})
            _w(f, {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "hm"}]}})
    assert [u["text"] for u in reader.parse_tail(p)["units"]] == ["the only message"]


def test_a_rewritten_file_starts_again_even_when_it_is_longer(tmp_path):
    p = str(tmp_path / "t.jsonl")
    with open(p, "w") as f:
        _w(f, {"type": "user", "message": {"content": "old"}})
    off = reader.parse_tail(p)["offset"]
    with open(p, "w") as f:
        _w(f, {"type": "user", "message": {"content": "new, and longer than the old one was"}})
    assert reader.parse_tail(p, off)["reset"] is True


def _unit(d):
    return reader._parse_line(json.dumps(d))


def _user(text, **k):
    return _unit({"type": "user", "message": {"content": text}, **k})


def test_text_that_a_program_wrote_is_a_note_and_yours_is_yours():
    for text, extra, label in (
            ("<task-notification>\n<status>completed</status>\n<summary>Build done</summary>\n</task-notification>", {}, "Background task: Build done"),
            ("This session is being continued", {"isCompactSummary": True}, "Summary of the earlier conversation"),
            ("<local-command-stdout>Set model to X</local-command-stdout>", {}, "Command output: Set model to X"),
            ("Stop hook feedback:\nidle", {"isMeta": True}, "Added by the program: Stop hook feedback:"),
            ('Another Claude session sent a message:\n<agent-message from="scout">\nhi\n</agent-message>',
             {"isMeta": True, "origin": {"kind": "peer"}}, "Message from scout"),
            ("[Request interrupted by user]", {}, "You interrupted the agent")):
        u = _user(text, **extra)
        assert u["role"] == "note" and u["label"] == label, u
    assert _user("<local-command-stdout></local-command-stdout>") is None
    for text, extra, shown in (
            ("fix <b>this</b>", {"origin": {"kind": "human"}}, "fix <b>this</b>"),
            ("<bash-input>ls</bash-input>", {}, "!ls"),
            ([{"type": "text", "text": "look"}, {"type": "image", "source": {}}], {}, "look\n[image]")):
        u = _user(text, **extra)
        assert (u["role"], u["text"]) == ("user", shown)
    u = _user("x" * (reader.TEXT_MAX + 5))
    assert u["cut"] == reader.TEXT_MAX + 5 and len(u["text"]) == reader.TEXT_MAX


def test_a_message_sent_while_the_agent_works_is_shown():
    """Claude writes no `user` record for it: a queue operation, then an attachment."""
    q = _unit({"type": "queue-operation", "operation": "enqueue", "content": "and the docs too"})
    assert (q["role"], q["text"]) == ("queued", "and the docs too")
    assert _unit({"type": "queue-operation", "operation": "enqueue", "content": "<task-notification>x</task-notification>"}) is None
    a = {"type": "queued_command", "prompt": "and the docs too", "commandMode": "prompt", "origin": {"kind": "human"}}
    u = _unit({"type": "attachment", "attachment": a})
    assert (u["role"], u["text"]) == ("user", "and the docs too")
    assert _unit({"type": "attachment", "attachment": {"type": "date"}}) is None


def test_questions_and_plans_come_whole():
    def tool(name, inp):
        return _unit({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": name, "input": inp}]}})["tools"][0]
    t = tool("AskUserQuestion", {"questions": [{"question": "Which database?", "multiSelect": True, "options": [
        {"label": "Postgres", "description": "a server"}, {"label": "SQLite"}]}]})
    assert t["ask"] == [{"q": "Which database?", "multi": True, "options": [
        {"label": "Postgres", "desc": "a server"}, {"label": "SQLite", "desc": ""}]}]
    assert tool("ExitPlanMode", {"plan": "# Plan\n1. do it"})["plan"] == "# Plan\n1. do it"
    # agy 1.6.3, as it wrote it on 2026-12-23
    u = _unit({"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "ask_question", "args": {
        "questions": '[{"is_multi_select":false,"options":["red","blue"],"question":"Red or blue?"}]'}}]})
    assert u["tools"][0]["ask"] == [{"q": "Red or blue?", "multi": False, "options": [
        {"label": "red", "desc": ""}, {"label": "blue", "desc": ""}]}]
    u = _unit({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content":
               "<USER_REQUEST>\ndo it\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nThe current local time is: now.\n</ADDITIONAL_METADATA>"})
    assert u["text"] == "do it"


def test_find_looks_in_the_whole_conversation(tmp_path):
    p = str(tmp_path / "t.jsonl")
    with open(p, "w") as f:
        _w(f, {"type": "user", "message": {"content": 'say "Héllo" to them'}})
        for i in range(300):
            _w(f, {"type": "user", "message": {"content": f"other {i}"}})
        _w(f, {"type": "mode", "mode": "héllo"})
    out = reader.find(p, '"HÉLLO"')
    assert [(h["at"], h["role"]) for h in out["hits"]] == [(0, "user")] and not out["more"]
    assert reader.find(p, "nothing like it")["hits"] == [] and reader.find(p, " ")["hits"] == []
    assert reader.find(p, "other")["more"] is True


def test_status_rows():
    rule = "─" * 40
    claude = f"text\n{rule}\n❯ typing\n{rule}\n  ctx 11%\n  in 5\n  opus\n  bypass\n\n"
    assert reader.status_rows(claude) == "  ctx 11%\n  in 5\n  opus"
    assert reader.status_rows("a\n\nb\nc\nd\n") == "b\nc\nd"
    assert reader.status_rows("see \x1b]8;id=1;https://x.test/\x1b\\the docs\x1b]8;;\x1b\\ now") == "see the docs now"
    assert reader.status_rows(reader.status_rows(claude)) == reader.status_rows(claude)


def test_the_wait_on_an_agy_host_ends_with_news_or_a_question(tmp_path):
    p, state = tmp_path / "t.jsonl", tmp_path / ".cache" / "agy-state" / "7.json"
    p.write_text('{"source":"USER_EXPLICIT","type":"USER_INPUT","content":"hi"}\n')
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"state": {"agent_state": "tool_use"}}))

    def ask(offset, was, wait, pane="%7"):
        out = subprocess.run(reader.remote_wait_cmd(str(p), offset, pane, was, wait), shell=True, text=True,
                             capture_output=True, timeout=30, env=dict(os.environ, HOME=str(tmp_path)))
        return json.loads(out.stdout)
    r = ask(0, False, 20)
    assert [u["text"] for u in reader.news(r)["units"]] == ["hi"] and r["asks"] is False
    end = r["offset"]
    assert ask(end, False, 1)["rows"] == []                  # nothing happened: the time is over
    state.write_text(json.dumps({"state": {"agent_state": "tool_use", "tool_confirmation_pending": True}}))
    r = ask(end, False, 20)
    assert r["asks"] is True and r["rows"] == [] and r["offset"] == end
    assert ask(end, None, 1, pane=None)["asks"] is None      # its state is not known: only the file counts
    assert ask(end + 1, None, 20)["reset"] is True


def test_what_the_person_wrote_page_by_page(tmp_path):
    """The up arrow of the message box: the newest first, each page ends where the next begins."""
    p = tmp_path / "t.jsonl"
    rows = []
    for i in range(100):
        rows.append({"type": "user", "timestamp": f"t{i}", "message": {"role": "user", "content": f"message {i}"}})
        rows.append({"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "content": f"result {i}"}]}})
        rows.append({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": f"answer {i}"}]}})
    rows.append({"type": "user", "message": {"role": "user", "content": "<pasted_content id=\"a1\">\npasted by me\n</pasted_content id=\"a1\">"}})
    rows.append({"type": "attachment", "attachment": {"type": "queued_command", "prompt": "while it worked", "commandMode": "prompt", "origin": {"kind": "human"}}})
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    got, before, pages = [], None, 0
    while True:
        d = reader.said(str(p), before)
        got += [u["text"] for u in d["said"]]
        before, pages = d["start"], pages + 1
        if d["at_start"] or pages > 20:
            break
    assert got == ["while it worked", "pasted by me"] + [f"message {i}" for i in range(99, -1, -1)] and pages > 1


def test_a_queue_that_was_taken_back_says_so():
    u = _unit({"type": "queue-operation", "operation": "popAll", "content": "and the docs too"})
    assert (u["role"], u["text"]) == ("unqueued", "and the docs too")


# ─── What a tool did to a file (the page colours it) ───

def _result(tur, text="done"):
    return reader._parse_line(json.dumps({"type": "user", "toolUseResult": tur, "message": {"content": [
        {"type": "tool_result", "content": text}]}}))


def test_a_result_names_its_file_and_has_the_change():
    assert _result({"type": "text", "file": {"filePath": "/a/b.py", "content": "x"}})["bodies"][0]["path"] == "/a/b.py"
    patch = [{"oldStart": 3, "oldLines": 2, "newStart": 4, "newLines": 2, "lines": [" same", "-old", "+new", "\\ No newline at end of file"]}]
    b = _result({"filePath": "/a/b.py", "structuredPatch": patch})["bodies"][0]
    assert b == {"ok": True, "text": "done", "edit": True, "diffs": [
        {"path": "/a/b.py", "add": 1, "del": 1, "hunks": [{"old": 3, "at": 4, "lines": [" same", "-old", "+new"]}]}]}
    new = _result({"type": "create", "filePath": "/a/n.md", "content": "one\ntwo\n", "structuredPatch": []})["bodies"][0]
    assert new["edit"] and new["diffs"][0]["hunks"] == [{"old": 1, "at": 1, "lines": ["+one", "+two"]}]
    # a Bash command that changed two files: more rows than the page gets are counted
    hunk = lambda n: [{"oldStart": 1, "newStart": 1, "lines": ["+" + "x" * 900] * n}]
    b = _result({"stdout": "", "bashEditDiff": {"files": [{"filePath": "/a", "hunks": hunk(150)}, {"filePath": "/b", "hunks": hunk(90)}]}})["bodies"][0]
    assert "edit" not in b and [(d["path"], d.get("rows"), len(d["hunks"][0]["lines"])) for d in b["diffs"]] == [("/a", None, 150), ("/b", 90, 50)]
    assert max(len(x) for d in b["diffs"] for h in d["hunks"] for x in h["lines"]) == reader.DIFF_LINE
    # nothing of that kind, or not in the shape we know: the text alone
    for tur in (None, "Error: no", [], {"stdout": "x"}, {"filePath": "/a", "structuredPatch": []}, {"bashEditDiff": {"files": [None], "unavailable": True}},
                {"filePath": 5, "structuredPatch": [{"lines": ["+a"]}]}, {"filePath": "/a", "structuredPatch": "x"}):
        assert _result(tur)["bodies"] == [{"ok": True, "text": "done"}], tur


def test_find_looks_in_the_change(tmp_path):
    p = str(tmp_path / "t.jsonl")
    with open(p, "w") as f:
        _w(f, {"type": "user", "toolUseResult": {"filePath": "/a", "structuredPatch": [{"lines": ["+the needle"]}]},
               "message": {"content": [{"type": "tool_result", "content": "done"}]}})
    assert len(reader.find(p, "the needle")["hits"]) == 1
