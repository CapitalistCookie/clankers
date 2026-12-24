#!/usr/bin/env bash
# distribution source: synced to ~/.claude/hooks by clanker sync (do not edit the installed copy)
# PreToolUse hook: for RESEARCH commits, remind Claude to invoke
# superpowers:verification-before-completion + disclose deviations.
#
# Scope (v3, 2026-09-24 hooks rewire): the clanker registry decides. Repos
# registered archetype=research get the prompt; registered non-research repos
# AND unregistered dirs exit early. The per-repo carve-outs of v2 (the
# cottondashboard / hftbacktester path checks and the polymarket bot/ops
# staged-file filter) were deleted: the first two repos are unregistered, so
# the early exit covers them, and polymarket had no commits in 60 days.
#
# cd-prefix target parsing (same approach as v2.2+ of
# pwb-risk-surface-review-required.sh): `cd /repo && git commit` is
# evaluated against /repo rather than the session CWD.
#
# Fail-visible (2026-09-24): a failed parse or registry lookup (a missing yaml
# module, an unreadable registry) lands in the hook-error log (block below)
# instead of silently turning the research prompt off. Bash is required: the
# dispatcher runs this file with bash.

# ---- hook-error log: the same block in every clanker bash hook ------------------
# A failure that the hook swallows (the hook stays fail-open for the session)
# appends one JSON line {ts, hook, session_id, cwd, rc, stderr_tail} to
# ${CLANKER_DATA:-/data/clanker}/raw/health/hook-errors-<UTC day>.jsonl, where
# `clanker doctor --harness` counts it. hook_err never blocks, never writes to
# stdout and never changes the hook's exit code, under set -e and set -u too.
# Usage: hook_err <rc> <step> [<error text>]. stderr_tail is "<step>: " plus the
# end of the text, 300 characters at most. Put the raw hook payload in
# HOOK_ERR_IN so that the row names the session and its cwd.
HOOK_ERR_IN=""
hook_err_str() {
    local s="$1"
    s="${s//\\/\\\\}"; s="${s//\"/\\\"}"
    s="${s//$'\t'/\\t}"; s="${s//$'\r'/\\r}"; s="${s//$'\n'/\\n}"
    printf '"%s"' "$(printf '%s' "$s" | LC_ALL=C tr -d '\000-\010\013\014\016-\037\177')"
}
hook_err() {
    (
        set +eu
        rc="$1" step="${2:-?}" text="$3" sid="" re=""
        [[ $rc =~ ^-?[0-9]+$ ]] || rc=1
        room=$(( 298 - ${#step} ))
        if (( room <= 0 )); then text=""
        elif (( ${#text} > room )); then text="${text:${#text}-room}"; fi
        msg="$step${text:+: $text}"
        re='"session_id"[[:space:]]*:[[:space:]]*"([^"\\]*)"'
        [[ $HOOK_ERR_IN =~ $re ]] && sid="${BASH_REMATCH[1]}"
        re='"cwd"[[:space:]]*:[[:space:]]*"(([^"\\]|\\.)*)"'
        if [[ $HOOK_ERR_IN =~ $re ]]; then cwd="\"${BASH_REMATCH[1]}\""
        else cwd=$(hook_err_str "$PWD"); fi
        ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)
        d="${CLANKER_DATA:-/data/clanker}/raw/health"
        mkdir -p "$d" && printf '{"ts":"%s","hook":%s,"session_id":"%s","cwd":%s,"rc":%s,"stderr_tail":%s}\n' \
            "$ts" "$(hook_err_str "${0##*/}")" "$sid" "$cwd" "$rc" "$(hook_err_str "${msg:0:300}")" \
            >> "$d/hook-errors-${ts%%T*}.jsonl"
        exit 0
    ) </dev/null >/dev/null 2>&1
    return 0
}
# ---- end of hook-error log --------------------------------------------------------

INPUT=$(cat)
HOOK_ERR_IN="$INPUT"
cmd=$(printf '%s' "$INPUT" | jq -r '.tool_input.command // empty' 2>/dev/null) \
    || { hook_err $? "jq: parse the hook input"; exit 0; }
[ -z "$cmd" ] && exit 0

first_line=$(echo "$cmd" | head -1)
# Detect git-commit invocation (broad pattern accepting absolute paths,
# -c/-C flags, env prefix; same shape as pwb-risk-surface-review v2.3).
echo "$cmd" | grep -qE '(^|[^a-zA-Z0-9])(git-commit|git[[:space:]]+(-[^[:space:]]+([[:space:]]+[^-[:space:]][^[:space:]]*)?[[:space:]]+)*commit)([[:space:]]|$|;|&|\||\))' || exit 0

# Allow amend commits (user explicitly chose this)
echo "$cmd" | grep -qE '\-\-amend' && exit 0

# cd-prefix target: if cmd starts with `cd <path> &&`, switch to that repo
# before checking staged files. Unquoted path only (shared limitation
# with the other hooks).
cd_target=$(echo "$first_line" | sed -nE "s/^[[:space:]]*cd[[:space:]]+([^[:space:]&;|\"']+)[[:space:]]*(&&|;|\\|\\|).*/\\1/p" | head -1)
if [ -n "$cd_target" ] && [ -d "$cd_target" ]; then
    cd "$cd_target" 2>/dev/null || exit 0  # fail-open; this is advisory
fi

# Registry-archetype scope (2026-07-05, tightened 2026-09-24): research
# discipline applies ONLY to repos registered archetype=research in
# ~/projects/.clanker.yaml. Registered non-research repos AND unregistered dirs
# (the lookup prints nothing) exit 0 here. Unregistered dirs used to fall
# through to per-repo legacy heuristics.
# (-S and the shorter path: `python3 -` looks for each import in the current folder first, and
# listing /tmp with its 73,000 entries took most of the time. Site packages are for PyYAML only.)
arch=$(python3 -S - "$(pwd)" <<'PY' 2>&1
import sys
sys.path[:] = [p for p in sys.path if p]
import json, os, re, subprocess
def cached(path):
    """The registry as the clanker CLI keeps it parsed (lib/registry.py load: the same file, unchanged), or None."""
    try:
        st = os.stat(path)
        with open(os.path.join(os.environ.get("CLANKER_DATA", "/data/clanker"), "cache", "registry.json")) as f:
            d = json.load(f)
        if d["key"] == [1, os.path.abspath(path), st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns] and isinstance(d["data"], dict):
            return d["data"]
    except (OSError, ValueError, KeyError, TypeError):
        pass


def read(text):
    """The registry; without PyYAML (an agy host) the block style that clanker writes there."""
    try:
        import site
        site.main()
        import yaml
        return yaml.safe_load(text) or {}
    except ImportError:
        blocks = re.findall(r"^  ([^\s:]+):\n((?:    .*\n?)*)", text.partition("projects:\n")[2], re.M)
        return {"projects": {n: dict(re.findall(r"^    (archetype|path): (.+)$", b, re.M)) for n, b in blocks}}


try:
    d = sys.argv[1]
    r = subprocess.run(["git", "-C", d, "rev-parse", "--show-toplevel"],
                       capture_output=True, text=True, timeout=3)
    in_repo = r.returncode == 0 and r.stdout.strip()
    root = os.path.realpath(r.stdout.strip()) if in_repo else os.path.realpath(d)
    reg_path = os.environ.get("CLANKER_REGISTRY") or os.path.expanduser("~/projects/.clanker.yaml")
    if not os.path.exists(reg_path):
        sys.exit(0)                     # no registry: no research repos, not an error
    reg = cached(reg_path) or read(open(reg_path).read())
    for name, v in (reg.get("projects") or {}).items():
        if not isinstance(v, dict):
            continue
        p = v.get("path") or os.path.expanduser(f"~/projects/{name}")
        rp = os.path.realpath(p)
        # exact / cwd-inside-project always count; project-inside-root only when
        # root is a REAL git toplevel (yon-style subprojects) — a non-repo cwd
        # like ~ would otherwise swallow every registered project as first-match.
        if root == rp or root.startswith(rp + os.sep) or (in_repo and rp.startswith(root + os.sep)):
            print(v.get("archetype", "unknown")); break
except Exception as e:
    print(f"{type(e).__name__}: {e}", file=sys.stderr)
    sys.exit(3)
PY
)
arch_rc=$?
if [ "$arch_rc" -ne 0 ]; then
    hook_err "$arch_rc" "registry lookup (python)" "$arch"
    exit 0
fi
arch=${arch##*$'\n'}                   # the last line: a warning may precede it
[ "$arch" = "research" ] || exit 0

# Extract the actual -m message so the prefix/keyword filters below see the
# MESSAGE, not "git commit -q -m ..." (the extraction bug behind false-fire #4).
m_arg=$(printf '%s' "$cmd" | sed -nE 's/.*-m[[:space:]]+"([^"]+)".*/\1/p' | head -1)
[ -z "$m_arg" ] && m_arg=$(printf '%s' "$cmd" | sed -nE "s/.*-m[[:space:]]+'([^']+)'.*/\1/p" | head -1)

# Extract the commit-message portion only. Prefer the parsed -m argument;
# fall back to stripping the cd/path prefix so "/polymarket_research" paths
# don't false-match on the "research" keyword below.
if [ -n "$m_arg" ]; then
    msg="$m_arg"
else
    msg=$(echo "$cmd" | sed 's/^.*git commit/git commit/')
fi

# Keyword check on the commit MESSAGE (not the full command).
# Research-trigger check — avoid false positives on infrastructure
# commits that happen to contain "research" in the repo name or
# file paths. Require the commit MESSAGE (not just presence) to
# carry a research-specific signal.
#
# Negative filters: if the message starts with an ops/infra prefix
# (like `ops:`, `writer:`, `merge:`, `r2:`, `daemon:`, `tools:`,
# `systemd:`, `plan:`, `docs:`), skip the research gate — those are
# infrastructure, not research.
first_line=$(echo "$msg" | head -1)
if echo "$first_line" | grep -qE '^(ops|writer|merger?|r2|daemon|tools|systemd|schema|config|monitor|converter|requirements|ws_manager|readiness|plan|docs?|writer\+daemon|daemon\+agent|agent):'; then
    exit 0
fi

# Keyword list (tightened 2026-04-28 OI-31 fix): dropped bare `validation` and
# `gated` (false-positive on "constructor validation", "auth-gated"). Added
# word-boundaries to `research|experiment|decay|OOS|AUC|Sharpe|CAGR`. Added
# `walk-forward leakage|frozen-memory|train-set|out-of-sample` for stricter
# research signals.
echo "$msg" | grep -qiE 'ML-[0-9]|backtest|\bresearch\b|\bexperiment\b|phenomenon|\bdecay\b|permutation|SA-[0-9]|Hopfield|hopfield|walk-forward|\bOOS\b|\bAUC\b|\bSharpe\b|\bCAGR\b|out-of-sample|frozen[- ]memory|train[- ]set|test[- ]set|cross-validation|leakage check|p-value|t-stat' || exit 0

# If we're here, it's a research commit.
cat <<'EOF'
{"hookSpecificOutput":{"hookEventName":"PreToolUse","additionalContext":"RESEARCH COMMIT DETECTED. Before committing:\n1. Have you run a verification pass (iron-law: success-token evidence in the SAME message; the verify skill for runtime changes)?\n2. List ALL deviations/shortcuts from the session plan\n3. For each deviation: was it flagged to the user BEFORE committing?\n4. Are there skipped tests, small sample sizes, or design flaws that should be disclosed?\n5. WALK-FORWARD LEAKAGE CHECK: Does ANY model accumulate test-period outcomes (labels, P&L) into its memory or training during the test period? If YES, the PRIMARY result MUST use FROZEN train-only memory. Walk-forward is SECONDARY only. Report BOTH.\n6. Is the frozen-memory calibration monotonic? If flat, the gate adds no value.\n\nIf you haven't done this yet, STOP and run verification first. Do NOT rationalize skipping this."}}
EOF
