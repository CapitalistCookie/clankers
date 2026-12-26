#!/usr/bin/env bash
# distribution source: synced to ~/.claude/hooks by clanker sync (do not edit the installed copy)
# Iron-law Stop hook — flag specific HIGH-STAKES success claims that don't
# have matching tool-output evidence in the recent transcript.
#
# Sister to completion-verification.sh:
#   - completion-verification.sh = soft reminder on generic words (done,
#     complete, deployed, finished, merged) → outputs additionalContext.
#   - iron-law-check.sh = harder check on SPECIFIC tokens (deploy success,
#     prepush green, pushed) where unverified claims have caused real
#     incidents this project. Exits 2 (asyncRewake) so the model is
#     re-woken with the violation, not just nudged.
#
# Real incidents that motivated this hook (2026-04-26 cottondashboard):
#   1. Deploy "SUCCESS" echoed by deploy-via-bundle.sh BUT backend was
#      crash-looping (ModuleNotFoundError). Caught only by post-hoc SSH.
#   2. Background bash exit-code-0 was tail's exit, not prepush's. The
#      actual run had 12 frontend test failures. Pipe exit ≠ evidence.
#   3. "pushed" without verifying `main -> main` line in git output.
#
# ACTIVATED 2026-07-05 (operator go, harness overhaul): was KNOWN-DEAD since
# wiring — Stop payloads carry NO `assistant_message`, so the old jq read was
# always empty and this hook never fired once (telemetry-proven). The message
# is now extracted from transcript_path via last-assistant-msg.py. RED/GREEN
# selftest: `bash iron-law-check.sh --selftest` (run it after ANY edit here).
#
# Fail-visible (2026-09-24): a failed jq parse, helper run, evidence read or
# telemetry append lands in the hook-error log (block below); the check itself
# still fails toward flagging a claim, as before.

set -uo pipefail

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

HOOKS_DIR="$(cd "$(dirname "$0")" && pwd)"

# ── selftest: synthetic violating + clean transcripts must produce exit 2 / 0 ──
if [ "${1:-}" = "--selftest" ]; then
  T=$(mktemp -d)
  trap 'rm -rf "$T"' EXIT
  export CLANKER_DATA="$T/data"     # rows from the fixture runs stay out of the live log
  rm -f /tmp/.ironlaw-selftest* 2>/dev/null  # once-per-session markers must not mask RED reruns
  # RED: assistant claims deploy success; no evidence token in tool output
  printf '%s\n' \
    '{"type":"user","message":{"role":"user","content":[{"type":"text","text":"deploy it"}]}}' \
    '{"type":"assistant","message":{"role":"assistant","content":[{"type":"text","text":"Deployed successfully to prod — all done."}]}}' \
    > "$T/red.jsonl"
  printf '{"session_id":"selftest","transcript_path":"%s","stop_hook_active":true}' "$T/red.jsonl" \
    | bash "$0" >/dev/null 2>&1
  red_rc=$?
  # GREEN: same claim WITH healthz evidence in a prior tool_result line
  printf '%s\n' \
    '{"type":"user","message":{"role":"user","content":[{"type":"tool_result","content":"healthz: 200\nActive: active (running)"}]}}' \
    '{"type":"assistant","message":{"role":"assistant","content":[{"type":"text","text":"Deployed successfully to prod — healthz 200 verified."}]}}' \
    > "$T/green.jsonl"
  printf '{"session_id":"selftest","transcript_path":"%s","stop_hook_active":true}' "$T/green.jsonl" \
    | bash "$0" >/dev/null 2>&1
  green_rc=$?
  # RED via the NATIVE last_assistant_message field (no transcript at all)
  printf '{"session_id":"selftest2","stop_hook_active":true,"last_assistant_message":"Deployed successfully to prod — all done."}' \
    | bash "$0" >/dev/null 2>&1
  native_rc=$?
  # CITATION-GREEN: backtick-quoted tokens are citations, not claims (3rd fire)
  printf '{"session_id":"selftest3","last_assistant_message":"the suite printed `all green` and the gate quoted `pushed to origin` earlier"}' \
    | bash "$0" >/dev/null 2>&1
  cite_rc=$?
  # ONCE-PER-SESSION: identical unevidenced claim, same session -> 2nd run silent
  printf '{"session_id":"selftest4","last_assistant_message":"prepush green, all tests pass"}' | bash "$0" >/dev/null 2>&1
  first_rc=$?
  printf '{"session_id":"selftest4","last_assistant_message":"prepush green, all tests pass"}' | bash "$0" >/dev/null 2>&1
  second_rc=$?
  # PARETO (rule 35): a gain on one axis only -> 2; all three axes named -> 0
  printf '{"session_id":"selftest5","last_assistant_message":"The page is now 3x faster."}' | bash "$0" >/dev/null 2>&1
  gain_rc=$?
  printf '{"session_id":"selftest6","last_assistant_message":"3x faster, the same output, memory not measured."}' | bash "$0" >/dev/null 2>&1
  axes_rc=$?
  # TURN-STRUCTURE: buried question -> 2 then 0 (dedup); ghost wait -> 2; NEEDS-YOU at end -> 0
  buried_msg=$(printf 'Should I deploy this now?\n\nLine 1\nLine 2\nLine 3\nLine 4.')
  jq -cn --arg m "$buried_msg" '{session_id:"selftest7",last_assistant_message:$m}' | bash "$0" >/dev/null 2>&1
  buried1_rc=$?
  jq -cn --arg m "$buried_msg" '{session_id:"selftest7",last_assistant_message:$m}' | bash "$0" >/dev/null 2>&1
  buried2_rc=$?
  jq -cn --arg m "$buried_msg"$'\nNEEDS-YOU: Should I deploy this now?' '{session_id:"selftest8",last_assistant_message:$m}' | bash "$0" >/dev/null 2>&1
  tagged_rc=$?
  jq -cn '{session_id:"selftest9",last_assistant_message:"Started the run.\nNEXT: wait for completion"}' | bash "$0" >/dev/null 2>&1
  ghost_rc=$?
  rm -f /tmp/.ironlaw-selftest* 2>/dev/null
  if [ "$gain_rc" -eq 2 ] && [ "$axes_rc" -eq 0 ] && [ "$red_rc" -eq 2 ] && [ "$green_rc" -eq 0 ] && [ "$native_rc" -eq 2 ] \
     && [ "$cite_rc" -eq 0 ] && [ "$first_rc" -eq 2 ] && [ "$second_rc" -eq 0 ] \
     && [ "$buried1_rc" -eq 2 ] && [ "$buried2_rc" -eq 0 ] && [ "$tagged_rc" -eq 0 ] && [ "$ghost_rc" -eq 2 ]; then
    echo "iron-law selftest: RED->2, GREEN->0, NATIVE-RED->2, CITATION->0, ONCE-PER-SESSION 2then0, PARETO 2/0, TURN-GATE 2then0/0/2 — PASS"
    exit 0
  fi
  echo "iron-law selftest FAIL (red=$red_rc/2 green=$green_rc/0 native=$native_rc/2 cite=$cite_rc/0 once=$first_rc/2,$second_rc/0 pareto=$gain_rc/2,$axes_rc/0 turn=$buried1_rc/2,$buried2_rc/0,$tagged_rc/0,$ghost_rc/2)"
  exit 1
fi

input=$(cat)
HOOK_ERR_IN="$input"
transcript=$(printf '%s' "$input" | jq -r '.transcript_path // empty' 2>/dev/null) \
  || { hook_err $? "jq: parse the hook input"; transcript=""; }
# 2.1.x Stop payloads carry the message NATIVELY as `last_assistant_message`
# (docs-verified 2026-07-05) — prefer it (no python spawn); transcript-tail
# extraction remains as fallback for older payloads and the selftest fixtures.
msg=$(printf '%s' "$input" | jq -r '.last_assistant_message // empty' 2>/dev/null || true)
if [ -z "$msg" ] && [ -n "$transcript" ] && [ -f "$transcript" ]; then
  msg=$(python3 -S "$HOOKS_DIR/last-assistant-msg.py" "$transcript" 2>&1) \
    || { hook_err $? "last-assistant-msg.py" "$msg"; msg=""; }
fi

# Nothing to check if no assistant message could be extracted.
[ -z "$msg" ] && exit 0
raw_msg="$msg"

# Strip backtick/quote-enclosed segments BEFORE claim matching (3rd live fire,
# 2026-07-05): citing an evidence token in prose (`all green`) is a CITATION,
# not a claim — without this, every compliance message re-triggers the gate
# (an infinite rewake ping-pong by construction). Mirrors scope-calibration.
msg=$(printf '%s' "$msg" | sed -E 's/`[^`]*`//g; s/"[^"]*"//g')

# Once-per-session-per-pattern guard: asyncRewake re-fires on every Stop; a
# violation class already surfaced this session must not ping-pong.
session_guard=$(printf '%s' "$input" | jq -r '.session_id // "unknown"' 2>/dev/null || echo unknown)
session_guard=${session_guard//[^a-zA-Z0-9_-]/}
fired_marker() { [ -f "/tmp/.ironlaw-${session_guard}-$1" ]; }
mark_fired() { touch "/tmp/.ironlaw-${session_guard}-$1" 2>/dev/null || true; }

# Evidence blob = tool output from the JSONL transcript, grepped for evidence
# tokens. Built LAZILY — only the first time a claim pattern actually matches
# (S4). A claim-free Stop does NO tail|jq slurp at all (the common case;
# asyncRewake re-fires this hook on every Stop). Best-effort — if jq fails,
# recent_output stays empty and every claim is treated as unverified (false
# positives are the safer failure mode for an iron-law check).
recent_output=""
_evidence_built=0
ensure_evidence() {
  [ "$_evidence_built" -eq 1 ] && return
  _evidence_built=1
  if [ -n "$transcript" ] && [ -f "$transcript" ]; then
    # 400-line window (was 80): first live fire 2026-07-05 was a long final
    # summary whose evidence tokens sat a few messages back — real evidence,
    # too-small window. Long-turn sessions need the deeper look-back.
    recent_output=$(tail -n 400 "$transcript" 2>/dev/null \
      | jq -rs '.[] | (.tool_result? // .message?.content? // "") | tostring' 2>/dev/null) \
      || { hook_err $? "evidence: tail | jq over the transcript (every claim counts as unverified)"; recent_output=""; }
  fi
}

violations=()

# --- Pattern 1: deploy success claim ---
if ! fired_marker deploy && printf '%s' "$msg" | grep -iqE '(deploy(ed|ment)? success(ful)?|successfully deployed|deploy.*green|live on (CT|prod)|deploy SUCCESS)'; then
  ensure_evidence
  if ! printf '%s' "$recent_output" | grep -qE '(healthz: 200|healthz.*200|Active: active|active \(running\)|\[deploy\] SUCCESS)'; then
    violations+=("DEPLOY-CLAIM: said success without recent 'healthz: 200' / 'Active: active' / '[deploy] SUCCESS' token in tool output")
    mark_fired deploy
  fi
fi

# --- Pattern 2: prepush green / all green ---
if ! fired_marker prepush && printf '%s' "$msg" | grep -iqE '(prepush.*green|all (tests )?green|tests.*all pass(ing|ed)?|all tests pass)'; then
  ensure_evidence
  # Evidence dialect extended 2026-07-05 (2nd live fire): local CI prints
  # "[ci/fast] all green" and pytest prints "N passed in Ns" — both are real
  # success tokens this box emits.
  if ! printf '%s' "$recent_output" | grep -qE '(prepush: all green|\[ci[/-]fast\] all green|ALL GREEN|✓ frontend test|tests? passed|[0-9]+ passed( in [0-9.]+s)?|Tests +Files +.*passed)'; then
    violations+=("PREPUSH-CLAIM: said 'all green' / 'prepush green' without that literal token in recent tool output (pipe exit code is not evidence — \`tail\` masks failures)")
    mark_fired prepush
  fi
fi

# --- Pattern 3: pushed claim ---
if ! fired_marker push && printf '%s' "$msg" | grep -iqE '(pushed (to )?(origin|main|remote)|push (succeeded|successful)|push success)'; then
  ensure_evidence
  # "Everything up-to-date" = remote already has HEAD (valid push evidence);
  # quiet pushes print nothing — the convention is now push NON-quiet.
  if ! printf '%s' "$recent_output" | grep -qE '(\* \[new branch\]|main -> main|master -> master|HEAD -> |To https?://|To git@|Everything up-to-date)'; then
    violations+=("PUSH-CLAIM: said pushed without 'main -> main' / 'To <remote>' in recent tool output")
    mark_fired push
  fi
fi

# --- Pattern 4: deployed/shipped to specific host ---
if ! fired_marker host && printf '%s' "$msg" | grep -iqE '(deployed to (CT [0-9]+|192\.168|prod)|shipped to (CT [0-9]+|prod))'; then
  ensure_evidence
  if ! printf '%s' "$recent_output" | grep -qE '(healthz: 200|Active: active|systemctl.*active|deploy.*SUCCESS)'; then
    violations+=("HOST-DEPLOY-CLAIM: said deployed to specific host without healthz/active/SUCCESS evidence")
    mark_fired host
  fi
fi

# --- Pattern 5: a gain on one axis and silence on the others (global rule 35) ---
# The same claim is named once, and at most 3 claims in a session.
pareto=$(printf '%s' "$msg" | python3 -S "$HOOKS_DIR/pareto-gate.py" --claim 2>&1) \
  || { hook_err $? "pareto-gate.py" "$pareto"; pareto=""; }
if [ -n "$pareto" ]; then
  claim_id=$(printf '%s' "$pareto" | cksum | cut -d' ' -f1)
  pareto_fired=$(find /tmp -maxdepth 1 -name ".ironlaw-${session_guard}-pareto-*" 2>/dev/null | wc -l)
  if fired_marker "pareto-$claim_id" || [ "$pareto_fired" -ge 3 ]; then
    pareto=""
  else
    mark_fired "pareto-$claim_id"
  fi
fi

# --- Pattern 6: files that the commands of this session left in its temp folder (global rule 37) ---
# One time in a day. TMPDIR: agy has it from its launch line; a Claude Code hook takes the folder of its session.
leftovers="" tmp_root="${CLANKER_TMP_ROOT:-/tmp}"
ses="${TMPDIR:-}"
[[ "$ses" == "$tmp_root"/ses-* ]] || ses="$tmp_root/ses-${session_guard:0:8}"
shopt -s nullglob dotglob; left=("$ses"/*); shopt -u nullglob dotglob
if [ "${#left[@]}" -gt 100 ]; then
  printf -v today '%(%F)T' -1
  if ! fired_marker "left-$today"; then
    mark_fired "left-$today"
    kinds=$(printf '%s\n' "${left[@]##*/}" | sed -E 's/[A-Za-z0-9_]{8}$|[A-Za-z0-9]{6}$|[0-9a-f]{8,}|[0-9]+/*/g' | sort | uniq -c | sort -rn \
      | head -4 | awk '{n=$1; $1=""; printf "%s%s (%s)", (NR>1 ? ", " : ""), substr($0,2), n}')
    leftovers="LEFTOVERS (global rule 37): the commands of this session left ${#left[@]} entries in $ses. Most: $kinds.
Find the program that leaves them and make it clean up after itself (a test: tmp_path or afterEach; a script: trap 'rm -rf \"\$d\"' EXIT). Then delete them: they are yours, you do not have to ask. If a job that still runs needs them, say so in one line and go on."
  fi
fi

# --- Pattern 7: buried operator question or ghost wait (turn-structure-gate.py) ---
turn_gate=""
if [ -f "$HOOKS_DIR/turn-structure-gate.py" ]; then
  turn_gate=$(printf '%s' "$input" | CLANKER_TURN_MSG="$raw_msg" python3 -S "$HOOKS_DIR/turn-structure-gate.py" --from-stop 2>&1) \
    || { hook_err $? "turn-structure-gate.py" "$turn_gate"; turn_gate=""; }
fi

# Telemetry: log every fire (silent or violating) to JSONL for efficacy tracking.
LOG="${CLANKER_HOOK_LOG:-$HOME/.claude/.self-improving-log.jsonl}"
session_id=$(printf '%s' "$input" | jq -r '.session_id // "unknown"' 2>/dev/null || echo unknown)
ts=$(date -u +%FT%TZ)
n="${#violations[@]}"
printf '{"ts":"%s","hook":"iron-law-check","session_id":"%s","violations":%d,"pareto":%d,"turn_gate":%d,"left":%d}\n' "$ts" "$session_id" "$n" "$([ -n "$pareto" ] && echo 1 || echo 0)" "$([ -n "$turn_gate" ] && echo 1 || echo 0)" "${#left[@]}" >> "$LOG" 2>/dev/null \
  || hook_err $? "append $LOG"

# No violations → silent success.
[ "$n" -eq 0 ] && [ -z "$pareto$turn_gate$leftovers" ] && exit 0
[ -n "$pareto" ] && printf '%s\n' "$pareto" >&2
[ -n "$turn_gate" ] && printf '%s\n' "$turn_gate" >&2
[ -n "$leftovers" ] && printf '%s\n' "$leftovers" >&2
[ "$n" -eq 0 ] && exit 2

# Emit violations on STDERR + exit 2 — the Stop-hook contract feeds stderr back
# to the model on exit 2 (stdout on exit 2 is dropped by the strict validator).
{
  echo "Iron-law violations detected:"
  for v in "${violations[@]}"; do
    echo "  • $v"
  done
  echo
  echo "Re-run the matching verification command and quote its success-token output before reasserting the claim. Pipe-exit-codes through tail/grep are not evidence — the actual success token must appear."
} >&2

exit 2
