#!/bin/bash
# distribution source: synced to ~/.claude/hooks by clanker sync (do not edit the installed copy)
# pretooluse-bash-dispatch.sh — ONE PreToolUse(Bash) hook (originally replacing the 11 separate
# hook commands previously wired in ~/.claude/settings.json; round-2 harness
# hardening, 2026-07-05; queued in clanker STATUS.md NEXT).
#
# WHY: 11 hook commands on matcher Bash meant 11 process spawns per Bash tool call
# (3× python3 at ~25ms each): measured ~160ms CPU / ~40ms wall — paid even for `ls`.
# This dispatcher reads the payload ONCE, applies each gate's trigger as a pure-bash
# prefilter (zero extra spawns on the no-match hot path), and spawns only gates whose
# prefilter matches. Every prefilter is a strict SUPERSET of the gate's own internal
# trigger, and a spawned gate re-applies its precise logic on the same stdin — so
# gate decisions are unchanged, just cheaper.
#
# Parity proof: ~/.claude/hooks/tests/test_pretooluse_dispatch.sh (RED/GREEN per gate,
# dispatcher vs standalone).
#
# 2026-09-24 rewire: the dispatcher now carries only the 4 GENERIC gates —
# check-compute, gpu-vm-guard, pre-commit-verification, ssh-tunnel-port-guard
# (budgets 5+15+5+10 = 35 s; settings timeout 60 s). 2026-11-20: gate 5,
# tmux-server-guard (budget 10 s; 45 s in all). 2026-12-25: gate 6, the copy guard
# that harness.env names (budget 5 s; 50 s in all). Project-specific gates moved
# to their repos' .claude/settings.json: check-git-target / deploy-gate /
# backfill-safety -> eigenstate; the pwb commit + suite-green gates -> polymarket.
# Retired: databento-native-completeness-guard (0 fires in 60 days) and the
# memory-lint bash guard (auto-memory is off since 2026-08-08).
#
# CONTRACT (Claude Code 2.1.x):
#   exit 0 + JSON stdout → advisory additionalContext, or permissionDecision deny
#   exit 2 + stderr      → blocking error; stderr is fed to Claude
#   gate exit 124/137    → the gate hit its per-gate timeout budget (same budget it
#                          had as a standalone settings entry): fail-OPEN, skip it
#   malformed stdin      → fail-CLOSED exit 2 (kept from the pwb gates' H-3
#                          convention; those gates now fail closed on their own
#                          in the polymarket repo)
#
# Documented deltas vs the old 11-parallel-hooks wiring:
#   * First blocking gate wins; later gates don't run (old: all ran in parallel and
#     every tripped blocker reported; the call was denied either way).
#   * Legacy top-level {"decision":"block"} is translated to
#     hookSpecificOutput.permissionDecision="deny" — the legacy form is no longer in
#     the documented PreToolUse contract. (The wrapped gates were also updated to
#     emit the modern form directly; translation remains as a safety net.)
#   * Multiple advisory outputs merge into ONE additionalContext JSON (docs:
#     "Claude receives all of the values" — preserved, just in one envelope).
#   * Advisory stderr from an exit-0 gate passes through to dispatcher stderr
#     (transcript-visible), as before.
#   * Fail-visible (2026-09-24): a gate that errors (rc not 0/2), hits its
#     budget or prints unparseable stdout, and a failed harness.env source or
#     jq emit, append a row to the hook-error log (block below). Gate
#     decisions are unchanged.
set -uo pipefail

# CLANKER_HOOKS_DIR: the gates of an other agent's host (hooks/agy-hook.py). A gate that is not installed there is skipped.
H="${CLANKER_HOOKS_DIR:-$HOME/.claude/hooks}"

# Operator/machine config layer (publint law: no operator literals in hook
# bodies). Gates run as children of this dispatcher and inherit the exports —
# GPU_HOST / GPU_USER for gates 1 and 2. Generic installs without this file
# simply run with the gates inert-by-default.
# CLANKER_HARNESS_ENV overrides the file path — the parity harness points it at
# /dev/null so operator values can't clobber fixture env (2026-07-22: sourcing
# unconditionally broke the git-target parity case ever since harness.env
# introduced an operator CHECK_GIT_TARGET_REPOS — latent since 07-17).
HF_RC=0
HF="${CLANKER_HARNESS_ENV:-$HOME/.claude/harness.env}"
if [ -f "$HF" ]; then
    . "$HF" 2>/dev/null || HF_RC=$?
fi
# Gate 6 is on only when its file is there: python3 answers 2 for a missing script, and 2 blocks the command.
[[ -f "${COPY_GUARD:-}" ]] || COPY_GUARD=""

# ── stdin, and the fast path (2026-12-24) ──────────────────────────────────────
# Most commands concern no gate. For them this file ends here, without a fork:
#   1. no_gate: nothing in the payload can be what a gate's condition (below) needs in the command.
#      It looks at the raw JSON, so it may only err towards "a gate may need this".
#   2. proved: the payload is JSON that jq accepts, so that a malformed one still gets its exit 2.
#      Proved for the form that Claude Code sends: one line, objects two deep, no \u escape.
# For a command that a gate may need, `proved` also gives CMD, as jq does. A payload without the
# proof, valid or not, goes to jq, as before.
# LC_ALL=C: bytes, not characters (in UTF-8, 14 KB with accents took 277 ms). The time of `proved`
# grows faster than the size: above 32 KB jq is the shorter way.
no_gate() {
    local LC_ALL=C re
    if [[ -n "${GPU_HOST:-}" ]]; then                                                     # gate 2
        [[ $GPU_HOST != *[!A-Za-z0-9._:@-]* && $INPUT != *"$GPU_HOST"* ]] || return 1
    fi
    case "$INPUT" in
        *'\u'*|*gpu-train*) return 1 ;;                # \u: a letter of a word may hide in it
        *scp*|*sftp*|*rsync*) [[ -z $COPY_GUARD ]] || return 1 ;;&                         # gate 6
        *vite*|*next*|*uvicorn*|*gunicorn*|*http.server*|*socat*|*tailscale*)
            [[ $INPUT != *'&'* && $INPUT != *'"run_in_background":'*'true'* && $INPUT != *'"IsDaemon":'*'true'* ]] || return 1 ;;& # gate 7
        *python*|*commit*|*ssh*|*tmux*) ;;
        *) return 0 ;;
    esac
    if [[ $INPUT == *python* && $INPUT == *.py* ]]; then                                  # gate 1
        re='([^A-Za-z0-9_./=-]|\\[bfnrt])python3?[^A-Za-z0-9_./=-]'
        [[ ! $INPUT =~ $re ]] || return 1
    fi
    [[ $INPUT != *git*commit* ]] || return 1                                              # gate 3
    [[ $INPUT != *ssh* || ( $INPUT != *-[LDNR]* && $INPUT != *-f*[NLR]* && $INPUT != *-v*[NLR]* && $INPUT != *-[46]*[NLR]* ) ]] || return 1 # gates 4 & 7
    [[ $INPUT != *tmux* ]] || return 1                                                    # gate 5
}
proved() {
    local LC_ALL=C r t s n v o
    [[ ${#INPUT} -lt 32768 && $INPUT == '{'*'"tool_input":{'* && $INPUT != *[$'\001'-$'\037']* ]] || return 1
    [[ ${INPUT#*'"tool_input"'} != *'"tool_input"'* ]] || return 1      # jq takes the last of two equal keys
    t=${INPUT//'\\'/$'\001'}
    if [[ ${1:-} == cmd ]]; then t=${t//'\"'/$'\002'}; r=$t; fi
    t=${t//\\[\"\/bfnrt]/$'\001'}                      # an escape outside a string does not vanish
    s='"[^"\\]*"' n='-?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?|true|false|null'
    v="($s|$n)" o="\\{($s:($s|$n)(,$s:($s|$n))*)?\\}"
    [[ $t =~ ^\{$s:($v|$o)(,$s:($v|$o))*\}$ ]] || return 1
    [[ ${1:-} == cmd ]] || return 0
    r=${r#*'"tool_input":{"command":"'}
    [[ ${#r} -lt ${#INPUT} && $r != *'"command":'* && $r != *'\/'* ]] || return 1
    printf -v r %b "${r%%\"*}"
    r=${r//$'\002'/\"}; CMD=${r//$'\001'/\\}
    while [[ $CMD == *$'\n' ]]; do CMD=${CMD%$'\n'}; done
}
read_input() {
    local LC_ALL=C
    IFS= read -r -N 1000000000 INPUT 2>/dev/null       # stdin is a socket under Claude Code: </dev/stdin cannot open it
    while [[ $INPUT == *$'\n' ]]; do INPUT=${INPUT%$'\n'}; done      # as $(cat) does
}
CMD="" PROVED=""
if (( BASH_VERSINFO[0] >= 5 )); then
    read_input
    if no_gate; then
        (( HF_RC == 0 )) && proved && exit 0
    else
        proved cmd && PROVED=1
    fi
else
    INPUT=$(cat 2>/dev/null || true)
fi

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

(( HF_RC == 0 )) || hook_err "$HF_RC" "source $HF"
HOOK_ERR_IN="$INPUT"

# ── stdin parse (fail-closed on malformed payload) ─────────────────────────────
if [[ -z "$PROVED" ]] && ! CMD=$(printf '%s' "$INPUT" | jq -r '.tool_input.command // empty' 2>/dev/null); then
    echo "pretooluse-bash-dispatch: malformed hook stdin, failing closed (pwb H-3 convention)" >&2
    exit 2
fi
[[ -z "$CMD" ]] && exit 0

declare -a CTX=()
declare -a SYS=()

# ── route a gate's exit-0 stdout ────────────────────────────────────────────────
classify_and_route() {
    local label="$1" out="$2" kind jrc=0
    kind=$(printf '%s' "$out" | jq -r '
        if ((.hookSpecificOutput.permissionDecision // "") == "deny")
           or ((.hookSpecificOutput.permissionDecision // "") == "ask") then "deny"
        elif ((.decision // "") == "block") then "legacyblock"
        else "soft" end' 2>/dev/null) || { jrc=$?; kind="invalid"; }
    case "$kind" in
        deny)
            # Forward verbatim; if earlier advisories accumulated, carry them along.
            if (( ${#CTX[@]} > 0 )); then
                local merged=""
                printf -v merged '%s\n\n' "${CTX[@]}"
                printf '%s' "$out" | jq -c --arg extra "${merged%$'\n\n'}" \
                    '.hookSpecificOutput.additionalContext =
                       ([$extra, (.hookSpecificOutput.additionalContext // "")]
                        | map(select(. != "")) | join("\n\n"))' \
                    || hook_err $? "gate $label: merge the deny with earlier advice (jq)"
            else
                printf '%s\n' "$out"
            fi
            exit 0
            ;;
        legacyblock)
            local reason
            reason=$(printf '%s' "$out" | jq -r '.reason // "blocked"' 2>/dev/null) || reason="blocked"
            jq -cn --arg r "$reason" \
                '{hookSpecificOutput:{hookEventName:"PreToolUse",permissionDecision:"deny",permissionDecisionReason:$r}}' \
                || hook_err $? "gate $label: translate a legacy block (jq)"
            exit 0
            ;;
        soft)
            local ctx sys
            ctx=$(printf '%s' "$out" | jq -r '.hookSpecificOutput.additionalContext // empty' 2>/dev/null) || ctx=""
            [[ -n "$ctx" ]] && CTX+=("$ctx")
            sys=$(printf '%s' "$out" | jq -r '.systemMessage // empty' 2>/dev/null) || sys=""
            [[ -n "$sys" ]] && SYS+=("$sys")
            ;;
        *)
            printf 'pretooluse-bash-dispatch: %s emitted unparseable stdout (ignored): %.200s\n' "$label" "$out" >&2
            hook_err "$jrc" "gate $label: unparseable stdout ignored" "${out:0:200}"
            ;;
    esac
}

# ── run one gate with its old per-hook timeout budget ───────────────────────────
split_answer() {      # sets rc, out and err of run_gate from its `all`
    local LC_ALL=C n
    n=${all##*$'\n'}; rc=${n% *} n=${n#* }
    [[ $rc =~ ^[0-9]+$ && $n =~ ^[0-9]+$ && $all == *$'\n'* ]] || return 1
    all=${all%$'\n'*}
    (( n <= ${#all} )) || return 1
    err=${all:0:${#all}-n} out=${all:${#all}-n}
    while [[ $err == *$'\n' ]]; do err=${err%$'\n'}; done
}
run_gate() {
    local label="$1" budget="$2"; shift 2
    local out rc err="" all
    [ -n "${CLANKER_HOOKS_DIR:-}" ] && [ ! -f "${!#}" ] && return 0
    # One answer without a temporary file: the gate's stderr, its stdout, then "<rc> <bytes of stdout>".
    all=$({ out=$(printf '%s' "$INPUT" | timeout "$budget" "$@"); rc=$?; LC_ALL=C; printf '%s\n%s %s' "$out" "$rc" "${#out}"; } 2>&1)
    split_answer || { hook_err 1 "gate $label: no answer (it could not start)" "$all"; return 0; }
    if (( rc == 2 )); then
        # Blocking gate: its stderr verbatim on our stderr; first blocker wins.
        if [[ -n "$err" ]]; then printf '%s\n' "$err" >&2
        else printf '%s: blocked (exit 2, no message)\n' "$label" >&2; fi
        exit 2
    fi
    if (( rc == 124 || rc == 137 )); then
        printf 'pretooluse-bash-dispatch: %s exceeded its %ss budget — skipped (fail-open)\n' "$label" "$budget" >&2
        hook_err "$rc" "gate $label: exceeded its ${budget}s budget, skipped (fail-open)" "$err"
        return 0
    fi
    # Non-blocking error (rc not 0/2): fail-open, surface stderr like the old
    # per-hook transcript notice, and log it.
    if (( rc != 0 )); then
        [[ -n "$err" ]] && printf '%s\n' "$err" >&2
        hook_err "$rc" "gate $label: error, skipped (fail-open)" "$err"
        return 0
    fi
    # rc==0: advisory stderr passes through; stdout (if any) gets routed.
    [[ -n "$err" ]] && printf '%s\n' "$err" >&2
    [[ -z "${out//[$' \t\r\n']/}" ]] && return 0
    classify_and_route "$label" "$out"
}

# GPU_HOST for gate 2's prefilter comes from harness.env (sourced above), the same
# export the gate itself reads. research.env is NOT read (2026-09-24): it also
# carries third-party API keys. Empty default → the host-match prefilter is inert
# until an operator sets GPU_HOST; gpu-train still triggers the gate.
GPU_HOST="${GPU_HOST:-}"

# ── gates, in their original relative order ─────────────────────────────────────
# Prefilter comments state the gate's own internal trigger the prefilter supersets.

# (no_gate above knows these conditions too: change them in both places.)

# 1. check-compute (advisory) — gate needs `(^|\s)python3?\s` and a script, `\S+\.py`.
re_python='(^|[[:space:]])python3?[[:space:]]'
if [[ "$CMD" == *.py* && "$CMD" =~ $re_python ]]; then
    run_gate check-compute 5 bash "$H/check-compute.sh"
fi

# (python3 -S: the gates import standard modules only; the site packages cost 18 ms a start.)
# 2. gpu-vm-guard (deny / advisory) — gate needs GPU_HOST or gpu-train in cmd.
if [[ "$CMD" == *gpu-train* || ( -n "$GPU_HOST" && "$CMD" == *"$GPU_HOST"* ) ]]; then
    run_gate gpu-vm-guard 15 python3 -S "$H/gpu-vm-guard.py"
fi

# 3. pre-commit-verification (advisory) — the gate's own pattern, which it uses line by line.
re_commit='(^|[^a-zA-Z0-9])(git-commit|git[[:space:]]+(-[^[:space:]]+([[:space:]]+[^-[:space:]][^[:space:]]*)?[[:space:]]+)*commit)([[:space:]]|$|;|&|\||\))'
commits() { [[ "$CMD" =~ $re_commit ]] && return; local LC_ALL=C; [[ "$CMD" =~ $re_commit ]]; }
if [[ "$CMD" == *git*commit* ]] && commits; then
    run_gate pre-commit-verification 5 bash "$H/pre-commit-verification.sh"
fi

# 4. ssh-tunnel-port-guard (deny) — gate needs ssh + `-L/-D <arg>`.
re_ld='-[LD][[:space:]]*[^[:space:]]'
if [[ "$CMD" == *ssh* && "$CMD" =~ $re_ld ]]; then
    run_gate ssh-tunnel-port-guard 10 python3 -S "$H/ssh-tunnel-port-guard.py"
fi

# 5. tmux-server-guard (deny) — gate needs "tmux" in cmd (tmux kill-server, kill-session -a,
#    pkill/killall/kill of tmux, systemctl of a tmux unit). Incident 2026-11-20: a
#    `TMUX_TMPDIR=… tmux kill-server` inside the live tmux killed every session on the box.
if [[ "$CMD" == *tmux* ]]; then
    run_gate tmux-server-guard 10 python3 -S "$H/tmux-server-guard.py"
fi

# 6. the copy guard (deny) — COPY_GUARD in harness.env names a script of the operator that reads the payload and
#    exits 2 for a copy that must take another way (here: one-stream copies to machines that have a faster tool).
if [[ -n "$COPY_GUARD" && ( "$CMD" == *scp* || "$CMD" == *sftp* || "$CMD" == *rsync* ) ]]; then
    run_gate copy-guard 5 python3 -S "$COPY_GUARD"
fi

# 7. daemon-shell-guard (deny) — standing dev server / port forwarder launched as a raw background subshell
#    instead of systemd-run --user (global rule 22).
re_ssh_bg='(^|[[:space:];&|()])ssh[[:space:]][^;&|]*-[fnTtvq46AaCgKkMsVXxYy]*[NLR]([[:space:]0-9:]|$)'
case "$CMD" in
    *vite*|*next*|*uvicorn*|*gunicorn*|*http.server*|*socat*|*tailscale*)
        if [[ "$CMD" == *'&'* || "$INPUT" == *'"run_in_background":'*'true'* || "$INPUT" == *'"IsDaemon":'*'true'* ]]; then
            run_gate daemon-shell-guard 5 python3 -S "$H/daemon-shell-guard.py"
        fi ;;
    *ssh*)
        if [[ ( "$CMD" == *'&'* || "$INPUT" == *'"run_in_background":'*'true'* || "$INPUT" == *'"IsDaemon":'*'true'* ) && "$CMD" =~ $re_ssh_bg ]]; then
            run_gate daemon-shell-guard 5 python3 -S "$H/daemon-shell-guard.py"
        fi ;;
esac

# ── merged advisory emit ────────────────────────────────────────────────────────
if (( ${#CTX[@]} > 0 || ${#SYS[@]} > 0 )); then
    ctx_merged=""; sys_merged=""
    (( ${#CTX[@]} > 0 )) && printf -v ctx_merged '%s\n\n' "${CTX[@]}"
    (( ${#SYS[@]} > 0 )) && printf -v sys_merged '%s\n' "${SYS[@]}"
    jq -cn --arg ctx "${ctx_merged%$'\n\n'}" --arg sys "${sys_merged%$'\n'}" '
        {}
        | (if $sys != "" then .systemMessage = $sys else . end)
        | (if $ctx != "" then .hookSpecificOutput = {hookEventName:"PreToolUse", additionalContext:$ctx} else . end)' \
        || hook_err $? "emit the merged advice (jq)"
fi
exit 0
