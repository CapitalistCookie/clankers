"""What a person can press and run in an agent from the web page: every key and chord, and its
slash commands (docs/WEB-INPUT.md). Taking a message back out of the prompt: lib/promptbox.py.

Read from the real programs on 2026-12-24 (Claude Code 2.1.354, agy 1.6.4). Claude names its own
commands: `claude -p` answers `initialize` with those of a folder in 0.3 s, without a model call.
Ctrl+X Ctrl+B is Ctrl+B without tmux's prefix. "Send now" is Ctrl+X Ctrl+S for Claude and Alt+M
for agy; both also send at rest, and send what waits in the queue when the box is empty.
"""
import json
import os
import re
import subprocess

# ─── keys ──────────────────────────────────────────────────────────────────

_NAMED = ("Enter|BSpace|Tab|BTab|Escape|Space|Up|Down|Left|Right|Home|End|PPage|NPage|IC|DC|"
          "F1[0-2]|F[1-9]")
_KEY_RE = re.compile(rf"(?:[CMS]-){{0,3}}(?:{_NAMED}|[!-~])")
CHORD_MAX = 4
SEND_NOW = {"cc": ["C-x", "C-s"], "agy": ["M-m"]}


def key_args(data):
    """The tmux key names of a "key" frame (one name, or the list of a chord), or None when
    one of them is not a key. They go behind `--`, so none can be taken for an option."""
    keys = [data] if isinstance(data, str) else data
    if not isinstance(keys, list) or not 0 < len(keys) <= CHORD_MAX:
        return None
    return keys if all(isinstance(k, str) and _KEY_RE.fullmatch(k) for k in keys) else None


# ─── slash commands and keys ───────────────────────────────────────────────

# Commands of the terminal program that `initialize` does not list. `screen`: it opens a menu
# or a page in the terminal, so the web page shows the screen.
CC_MORE = {
    "resume": "Resume a previous session", "rewind": "Restore earlier code, conversation, or both",
    "permissions": "Manage allow and deny tool permission rules", "memory": "Edit CLAUDE.md files and memory settings",
    "status": "Show version, account, model, MCP servers, and setup warnings",
    "tasks": "View and manage this session's background work", "diff": "Toggle the diff panel showing uncommitted changes",
    "btw": "Ask a side question without interrupting Claude", "plan": "Turn on plan mode or view the plan",
    "branch": "Create a branch of the current conversation at this point",
    "fork": "Copy this conversation into a new background session and keep working here",
    "background": "Send this session to the background and free the terminal",
    "subtask": "Send a subagent off with your full context; its result comes back here",
    "add-dir": "Add a working directory", "cd": "Move this session to a new working directory",
    "copy": "Copy the last response to clipboard", "export": "Export this session to a file or clipboard",
    "help": "Show help and available commands", "hooks": "View hook configurations for tool events",
    "ide": "Manage IDE integrations and show status", "skills": "List available skills",
    "workflows": "Browse running and completed workflows", "artifacts": "Browse your published and shared artifacts",
    "plugin": "Manage Claude Code plugins", "keybindings": "Open your keyboard shortcuts file",
    "statusline": "Set up the status line", "theme": "Change the theme",
    "tui": "Set the terminal UI renderer (classic | fullscreen)", "sandbox": "Configure the sandbox",
    "remote-control": "Control this session from your phone or claude.ai/code", "voice": "Toggle voice mode",
    "privacy-settings": "View and update your privacy settings", "changelog": "View release notes",
    "feedback": "Send feedback to Anthropic or report a bug", "ship": "Open a pull request, review your change, then watch it",
    "steward": "Watch your open pull request in this session and fix what comes up",
    "login": "Sign in with your Anthropic account", "logout": "Sign out from your Anthropic account",
    "exit": "Exit the CLI",
}
# What `initialize` names in every folder: the list when Claude did not answer.
CC_BASIC = {
    "model": "Set the AI model for Claude Code", "effort": "Set effort level for model usage", "clear": "Start a new session with empty context",
    "compact": "Free up context by summarizing the conversation so far", "context": "Show current context usage",
    "usage": "Show session cost, plan usage, and activity stats", "mcp": "Manage MCP servers", "rename": "Rename the current conversation",
    "agents": "Manage agent configurations", "init": "Initialize a new CLAUDE.md file", "goal": "Set a goal", "fast": "Toggle fast mode",
}
CC_ARGS = {"btw": "<question>", "subtask": "<task>", "add-dir": "<path>", "cd": "<path>", "branch": "[name]",
           "tui": "<classic|fullscreen>", "copy": "[n]"}
CC_SCREEN = frozenset("""resume rewind permissions memory status tasks diff btw help hooks ide skills workflows artifacts
    plugin statusline theme sandbox remote-control privacy-settings changelog feedback login export config model effort
    usage context mcp agents passes voice""".split())
# These end or change something that a wrong tap must not: the page puts them into the box, Send runs them.
ASK_FIRST = frozenset("clear exit quit logout login compact background upgrade rewind fork branch init".split())
_HIDDEN = re.compile(r"^__|^workflow-launch|^extra-usage$|^heapdump$")

AGY = {
    "add-dir": ("Add a directory to the workspace", "<path>"), "agents": ("Inspect subagents and list custom agents", ""),
    "artifact": ("View and review artifacts", ""), "boost": ("Invoke the Boost multi-agent orchestrator for complex tasks", "<task>"),
    "browser": ("Invoke a browser agent for web tasks", "<task>"),
    "btw": ("Ask a side question without interrupting the current task", "<question>"),
    "changelog": ("Show release notes and changes", ""), "clear": ("Start a new conversation", ""),
    "compact": ("Compact the conversation now", ""),
    "context": ("Visualize current context usage", ""), "copy": ("Copy the last response to the clipboard", "[n]"),
    "credits": ("Show remaining credits", ""), "diff": ("View uncommitted changes and per-turn diffs", ""),
    "effort": ("Set the reasoning effort", ""), "feedback": ("Submit feedback", ""),
    "goal": ("Run until the specified goal is completely finished", "<goal>"),
    "help": ("Show available commands and keybindings", ""), "hooks": ("Manage hook configurations", ""),
    "keybindings": ("Set custom keybindings", ""), "learn": ("Turn recent corrections into skills or rules", ""),
    "logout": ("Log out", ""), "mcp": ("Manage MCP servers", ""),
    "model": ("Set a model, or run a single prompt on another model", ""), "open": ("Open a file", "<path>"),
    "permissions": ("Manage tool permissions", ""), "plan": ("Plan carefully before executing a task", "<task>"),
    "plugin": ("Manage plugins", ""), "projects": ("Create and edit projects", ""),
    "remote-control": ("Turn on remote control for this session", ""), "rename": ("Rename the current conversation", "[name]"),
    "resume": ("Resume a previous conversation", ""),
    "schedule": ("Run an instruction on a schedule or as a one-time timer", "<when and what>"),
    "skills": ("List available skills", ""), "statusline": ("Toggle the statusline", ""),
    "teamwork": ("Invoke a team of agents for a large project", "<task>"), "theme": ("Customize the colours", ""),
    "thinking": ("Toggle streaming the model's full thinking", ""),
}
AGY_SCREEN = frozenset("""agents artifact changelog context credits diff effort feedback help hooks keybindings mcp model
    permissions plugin projects resume skills theme btw""".split())

# (group, keys for tmux, how a person writes it, what it does)
CC_KEYS = [
    ("While it works", ["C-x", "C-b"], "Ctrl+B", "Move the running command to the background"),
    ("While it works", ["C-x", "C-s"], "Ctrl+X Ctrl+S", "Send now what waits in the queue"),
    ("While it works", ["Escape"], "Esc", "Interrupt"),
    ("While it works", ["C-x", "C-k"], "Ctrl+X Ctrl+K", "Stop all background agents"),
    ("Mode and model", ["BTab"], "Shift+Tab", "Next permission mode"),
    ("Mode and model", ["M-p"], "Alt+P", "Choose the model"),
    ("Mode and model", ["C-x", "="], "Ctrl+X =", "More effort"),
    ("Mode and model", ["C-x", "-"], "Ctrl+X -", "Less effort"),
    ("Mode and model", ["M-t"], "Alt+T", "Thinking on or off"),
    ("Mode and model", ["M-o"], "Alt+O", "Fast mode on or off"),
    ("Look", ["C-o"], "Ctrl+O", "Full transcript"),
    ("Look", ["C-t"], "Ctrl+T", "Task list"),
    ("Look", ["Down"], "\u2193", "Go to the running tasks"),
    ("Look", ["C-]"], "Ctrl+]", "Open the artifact"),
    ("Look", ["Escape", "Escape"], "Esc Esc", "Go back to an earlier message (rewind)"),
    ("Look", ["C-r"], "Ctrl+R", "Search earlier prompts"),
    ("In menus", ["Enter"], "Enter", "Choose"),
    ("In menus", ["Space"], "Space", "Mark or unmark"),
    ("In menus", ["Tab"], "Tab", "Next field, or complete"),
    ("In menus", ["Left"], "\u2190", "Left"),
    ("In menus", ["Right"], "\u2192", "Right"),
    ("In menus", ["PPage"], "Page Up", "Page up"),
    ("In menus", ["NPage"], "Page Down", "Page down"),
    ("The terminal's own prompt", ["C-j"], "Ctrl+J", "New line"),
    ("The terminal's own prompt", ["C-s"], "Ctrl+S", "Put the text aside, and back"),
    ("The terminal's own prompt", ["C-_"], "Ctrl+_", "Undo"),
    ("The terminal's own prompt", ["C-y"], "Ctrl+Y", "Paste what was deleted"),
    ("The terminal's own prompt", ["C-u"], "Ctrl+U", "Delete to the start of the line"),
    ("The terminal's own prompt", ["C-g"], "Ctrl+G", "Edit in the external editor"),
    ("End", ["C-c"], "Ctrl+C", "Interrupt; twice at rest: exit"),
    ("End", ["C-d"], "Ctrl+D", "Exit (twice)"),
]
AGY_KEYS = [
    ("While it works", ["Escape"], "Esc", "Interrupt, go back"),
    ("While it works", ["M-m"], "Alt+M", "Send now what waits in the queue"),
    ("While it works", ["M-j"], "Alt+J", "Manage subagents"),
    ("While it works", ["C-k"], "Ctrl+K", "Approve the subagent"),
    ("Mode and look", ["BTab"], "Shift+Tab", "Next mode"),
    ("Mode and look", ["C-o"], "Ctrl+O", "Full trajectory"),
    ("Mode and look", ["C-r"], "Ctrl+R", "Review the artifact"),
    ("Mode and look", ["S-Up"], "Shift+\u2191", "Half a page up"),
    ("Mode and look", ["S-Down"], "Shift+\u2193", "Half a page down"),
    ("Mode and look", ["C-End"], "Ctrl+End", "To the bottom"),
    ("In menus", ["Enter"], "Enter", "Choose"),
    ("In menus", ["Tab"], "Tab", "Next, or complete"),
    ("In menus", ["Left"], "\u2190", "Left"),
    ("In menus", ["Right"], "\u2192", "Right"),
    ("The terminal's own prompt", ["C-j"], "Ctrl+J", "New line"),
    ("The terminal's own prompt", ["C-_"], "Ctrl+_", "Undo"),
    ("The terminal's own prompt", ["C-y"], "Ctrl+Y", "Paste what was deleted"),
    ("The terminal's own prompt", ["C-g"], "Ctrl+G", "Edit in the external editor"),
    ("End", ["C-c"], "Ctrl+C", "Go back; at rest: clear, then exit"),
    ("End", ["C-d"], "Ctrl+D", "Exit"),
]


def _keys(table):
    return [{"group": g, "keys": k, "label": lab, "does": does} for g, k, lab, does in table]


def _choices(hint):
    """The fixed words of an argument hint: "<low|high|auto>" and "[on|off]"; else []."""
    m = re.fullmatch(r"\s*[<\[]([\w.-]+(?:\|[\w.-]+)+)[>\]]\s*", hint or "")
    return m.group(1).split("|") if m else []


def _row(name, what, hint="", source="", aliases=(), screen=False, choices=None):
    hint = hint or ""
    what = re.sub(r" \((?:user|project|dynamic workflow)\)$", "", " ".join(what.split()))
    row = {"name": name, "what": what if len(what) <= 160 else what[:159].rstrip() + "…", "hint": hint}
    if source:
        row["source"] = source
    if aliases:
        row["aliases"] = list(aliases)
    if screen:
        row["screen"] = True
    if name in ASK_FIRST:
        row["ask"] = True
    ch = _choices(hint) if choices is None else choices
    if ch:
        row["choices"] = [c if isinstance(c, dict) else {"value": c} for c in ch]
    return row


def cc_actions(init):
    """The page's list from Claude's answer to `initialize` ({}: only what is always there)."""
    rows, have = [], set()
    for c in init.get("commands") or []:
        name = str(c.get("name") or "")
        what = str(c.get("menuDescription") or c.get("description") or "")
        if not name or _HIDDEN.search(name) or what.startswith("(removed)"):
            continue
        hint, choices = c.get("argumentHint") or "", None
        if name == "model":
            choices = [{"value": m["value"], "what": " · ".join(x for x in (m.get("displayName"), m.get("description")) if x)}
                       for m in init.get("models") or [] if m.get("value")]
        elif name == "effort":
            hint, choices = "", re.findall(r"[a-z]+", hint.split("[")[0])
        have.add(name)
        rows.append(_row(name, what, hint, "" if c.get("builtin") else str(c.get("source") or "project"),
                         c.get("aliases") or (), name in CC_SCREEN, choices))
    more = CC_MORE if rows else {**CC_BASIC, **CC_MORE}
    rows += [_row(n, what, CC_ARGS.get(n, ""), screen=n in CC_SCREEN) for n, what in more.items() if n not in have]
    return {"agent": "cc", "commands": rows, "keys": _keys(CC_KEYS)}


def shell_keys():
    return _keys([("The shell", [k], lab, does) for k, lab, does in (
        ("C-c", "Ctrl+C", "Stop the program"), ("C-d", "Ctrl+D", "End of input"), ("C-z", "Ctrl+Z", "Pause the program"),
        ("C-l", "Ctrl+L", "Clear the screen"), ("C-r", "Ctrl+R", "Search earlier commands"), ("Tab", "Tab", "Complete"),
        ("C-u", "Ctrl+U", "Delete to the start of the line"), ("C-w", "Ctrl+W", "Delete the word"),
        ("PPage", "Page Up", "Page up"), ("NPage", "Page Down", "Page down"))])


# On the host of the session: agy's models, and the skills and workflows of the folder and the user.
_AGY_ASK = r"""
import glob, json, os, re, subprocess, sys
cwd, agy = sys.argv[1], os.path.expanduser(sys.argv[2])
out = {"models": [], "skills": []}
try:
    p = subprocess.run([agy, "models"], capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL)
    out["models"] = [ln.split("\t")[:2] for ln in p.stdout.splitlines() if "\t" in ln]
except (OSError, subprocess.SubprocessError):
    pass
home = os.path.expanduser("~")
for base, whose in ((cwd, "project"), (home, "user")):
    for path in sorted(glob.glob(os.path.join(glob.escape(base), ".agents/skills/*/SKILL.md"))
                       + glob.glob(os.path.join(glob.escape(base), ".agents/workflows/*.md"))):
        try:
            head = open(path, errors="replace").read(4000)
        except OSError:
            continue
        name = os.path.basename(os.path.dirname(path)) if path.endswith("SKILL.md") else os.path.basename(path)[:-3]
        m = re.search(r"^description:\s*[>|]?-?\s*(.+?)(?=\n\S|\Z)", head, re.M | re.S)
        out["skills"].append([name, " ".join((m.group(1) if m else "").split()).strip("\"'")[:200], whose])
print(json.dumps(out))
"""
AGY_EFFORT = ["none", "low", "medium", "high", "xhigh", "max"]      # agy --help, 1.6.4


def agy_actions(host=None, user=None, cwd=None):
    """The page's list for an agy session. `host` (a name): ask it for its models and skills."""
    got, error = {}, None
    if host:
        import agy
        import remote
        h = remote.hosts().get(host)
        try:
            p = remote.run(h, f"python3 - {remote.q(cwd or '')} {remote.q(agy.agy_path(h).replace('$HOME', '~'))}",
                           user=user, input=_AGY_ASK, timeout=25)
            got = json.loads(p.stdout)
        except (remote.RemoteError, ValueError, TypeError) as e:
            error = f"{host} gave no models and skills: {type(e).__name__}"
    more = {"model": [{"value": i, "what": n} for i, n in got.get("models") or []],
            "effort": [{"value": e} for e in AGY_EFFORT]}
    rows = [_row(n, what, source=whose) for n, what, whose in got.get("skills") or [] if n not in AGY]
    rows += [_row(n, w, h, screen=n in AGY_SCREEN, choices=more.get(n)) for n, (w, h) in AGY.items()]
    return {"agent": "agy", "commands": rows, "keys": _keys(AGY_KEYS), **({"error": error} if error else {})}


def ask_claude(claude, cwd, config_dir=None, timeout=15):
    """Claude's answer to `initialize` in folder `cwd`: its commands and models. No model call.
    Raises RuntimeError with the reason."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "TMUX", "ANTHROPIC"))}
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = config_dir
    ask = json.dumps({"type": "control_request", "request_id": "1", "request": {"subtype": "initialize"}}) + "\n"
    try:
        p = subprocess.run([claude, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"],
                           input=ask, capture_output=True, text=True, cwd=cwd, env=env, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError(f"claude did not answer: {type(e).__name__}") from e
    for line in p.stdout.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        r = (d.get("response") or {}) if d.get("type") == "control_response" else {}
        if r.get("subtype") == "success" and isinstance(r.get("response"), dict):
            return r["response"]
    raise RuntimeError(f"claude gave no command list (rc {p.returncode}): {(p.stderr or p.stdout).strip()[:160]}")
