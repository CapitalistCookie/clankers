"""Reader-mode transcript parsing — hermetic (synthetic transcript files)."""

import json
import os
import subprocess
import sys
import tempfile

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
        assert roles == ["user", "assistant", "result", "assistant", "user"]
        a = out["units"][1]
        assert "auth module" in a["text"] and "| a | b |" in a["text"]
        assert a["tools"] == [{"name": "Bash", "detail": "pytest tests/ -q"}]
        assert out["units"][2]["errors"] == 1
        # every tool_result now carries an expandable body (ok flag + text)
        assert out["units"][2]["bodies"] == [{"ok": False, "text": "boom"}]
        assert out["units"][-1]["text"] == "/goal"   # command wrapper unwrapped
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
        # (3) long output truncated to 1500 chars
        assert len(out["units"][2]["bodies"][0]["text"]) == 1500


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

    # Empty PLANNER_RESPONSE (DONE or CANCELED) is skipped
    assert reader.parse_agy_line({
        "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "CANCELED"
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
    assert reader.parse_agy_line({"source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": "sys"}) is None
    assert reader.parse_agy_line({"source": "SYSTEM", "type": "CHECKPOINT", "content": "ckpt"}) is None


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
    assert [u["role"] for u in out["units"]] == ["user", "assistant", "result", "result"]
    assert out["units"][0]["text"] == "hello agy"
    assert out["units"][1]["tools"] == [{"name": "run_command", "detail": "uname -a"}]
    assert out["units"][2]["bodies"] == [{"ok": True, "text": "Linux host"}]
    assert out["units"][3]["bodies"] == [{"ok": False, "text": "transient err"}]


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
