#!/usr/bin/env bash
# Control board for runtime flags (src/control/db.py RUNTIME_FLAG_DEFINITIONS)
# exposed via GET/PUT/DELETE /api/flags on the gateway control API.
#
# Runs as the calling agent when it has its own credential, else with the shared
# WORKER_TOKEN from the environment or .env. Never uses the owner's token. Requires `jq`.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GATEWAY_URL="${GATEWAY_URL:-http://127.0.0.1:9003}"
SELF="$(basename "${BASH_SOURCE[0]}")"

usage() {
    cat <<EOF
Control board for the gateway's runtime flag registry (GET/PUT/DELETE /api/flags).

Usage:
  $SELF list [-w|--writable]     show every flag as a table (value, source, scope, writable)
                                  -w/--writable: only registry_writable=true flags (the ones
                                  actually controllable via this script's on/off/unset)
  $SELF explain [FLAG...]        full description for every flag, or just the ones named
                                  (avoids the wall of text — e.g. 'explain FOO BAR')
  $SELF get   <FLAG_NAME>       show one flag's full detail
  $SELF on    <FLAG_NAME>       set flag to true
  $SELF off   <FLAG_NAME>       set flag to false
  $SELF set   <FLAG_NAME> <VALUE>
                                set a typed (non-bool) flag: VALUE must match the flag's
                                value_type (int/float/str; true/false for bool). 'null'
                                stores an explicit unset (nullable numeric flags only —
                                e.g. "no cap" for CLAUDE_SDK_MAX_TURNS, overriding env)
  $SELF unset <FLAG_NAME>       remove the registry override, revert to env/default
  $SELF migrate                 write every registry_writable flag's CURRENT effective
                                 value into the registry (source: env/default -> registry).
                                 No behavior change — same value, just an explicit row.
                                 Skips flags already on source=registry. Non-writable
                                 flags (bootstrap/worker-side) are reported, not touched.
  $SELF help                    show this message

Notes:
  - "startup"-scoped flags (e.g. QUOTA_COORDINATOR_ENABLED) need
    'pm2 restart ai-team-gateway' after on/off/unset to actually take effect.
  - "live"-scoped flags (e.g. CACHE_HEARTBEAT_ACTIVE) apply immediately.
  - Runs as the calling agent, else with WORKER_TOKEN from the repo's .env —
    nothing to configure.
  - SOURCE column meaning (fallback order, highest wins):
      registry -> explicit DB override, set via PUT (what 'on'/'off'/'migrate' write)
      env      -> read from .env / process environment, no DB row exists
      default  -> nobody set it anywhere; this is the value hardcoded in
                  RUNTIME_FLAG_DEFINITIONS (src/control/db.py) as the fallback

Examples:
  $SELF list
  $SELF list --writable
  $SELF explain
  $SELF explain CACHE_HEARTBEAT_ACTIVE QUOTA_COORDINATOR_ENABLED
  $SELF get CACHE_HEARTBEAT_ACTIVE
  $SELF on  CACHE_HEARTBEAT_ACTIVE
  $SELF off QUOTA_COORDINATOR_ENABLED && pm2 restart ai-team-gateway
  $SELF set CLAUDE_SDK_MAX_TURNS 40
  $SELF set CLAUDE_SDK_MAX_BUDGET_USD null
EOF
}

require_jq() {
    command -v jq >/dev/null || { echo "error: this script requires 'jq' (sudo apt install jq)" >&2; exit 1; }
}

own_authorization() {
    # This agent's own credential, if it has one.
    local own="${AI_TEAM_AGENT_CREDENTIAL_FILE:-}"
    [[ -z "$own" || ! -s "$own" ]] || echo "AITeamSender $(<"$own")"
}

shared_authorization() {
    local shared="${WORKER_TOKEN:-}" env_file="$REPO_ROOT/.env"
    if [[ -z "$shared" && -f "$env_file" ]]; then
        shared="$(grep -E '^WORKER_TOKEN=' "$env_file" | tail -1 | cut -d= -f2-)"
    fi
    [[ -z "$shared" ]] || echo "Bearer $shared"
}

cmd="${1:-}"
flag="${2:-}"

if [[ -z "$cmd" || "$cmd" == "help" || "$cmd" == "-h" || "$cmd" == "--help" ]]; then
    usage
    exit 0
fi

require_jq

TOKEN="$(own_authorization)"
SHARED="$(shared_authorization)"
if [[ -z "$TOKEN$SHARED" ]]; then
    echo "error: no agent credential and no WORKER_TOKEN (env var or $REPO_ROOT/.env)" >&2
    exit 1
fi

api() {
    # api METHOD PATH [JSON_BODY]
    # As this agent; with the shared token when it has no credential or the gateway answers 401.
    local method="$1" path="$2" body="${3:-}" authorization answer code=401
    local -a data=()
    [[ -z "$body" ]] || data=(-H "Content-Type: application/json" -d "$body")
    for authorization in "$TOKEN" "$SHARED"; do
        [[ -n "$authorization" && "$code" == 401 ]] || continue
        answer="$(curl -sS -X "$method" -H "Authorization: $authorization" "${data[@]}" \
            -w $'\n%{http_code}' "$GATEWAY_URL$path")" || return
        code="${answer##*$'\n'}"
    done
    printf '%s\n' "${answer%$'\n'*}"
}

print_table() {
    # $1: 1 to filter registry_writable==true only, 0 for all
    # reads {"ok":true,"flags":[{flag_name,value,source,effect_scope,registry_writable,...}, ...]}
    local writable_only="${1:-0}"
    {
        echo -e "FLAG\tVALUE\tSOURCE\tSCOPE\tWRITABLE"
        jq -r --argjson w "$writable_only" \
            '.flags[] | select($w == 0 or .registry_writable == true) | [.flag_name, .value, .source, .effect_scope, .registry_writable] | @tsv'
    } | column -t -s $'\t'
}

explain() {
    # $@: optional flag names to restrict to; empty = all
    # reads {"ok":true,"flags":[{flag_name,value,source,effect_scope,registry_writable,description,...}, ...]} from stdin
    local body
    body="$(cat)"
    if [[ $# -eq 0 ]]; then
        echo "$body" | jq -r '.flags[] | "\(.flag_name)  [\(.value)]  source=\(.source)  scope=\(.effect_scope)  writable=\(.registry_writable)\n  \(.description)\n"'
        return
    fi
    local names_json
    names_json="$(printf '%s\n' "$@" | jq -R . | jq -s .)"
    echo "$body" | jq -r --argjson names "$names_json" \
        '.flags[] | select(.flag_name as $f | $names | index($f)) | "\(.flag_name)  [\(.value)]  source=\(.source)  scope=\(.effect_scope)  writable=\(.registry_writable)\n  \(.description)\n"'
    local unknown
    unknown="$(echo "$body" | jq -r --argjson names "$names_json" '[.flags[].flag_name] as $all | $names[] | select(. as $n | $all | index($n) | not)')"
    if [[ -n "$unknown" ]]; then
        echo "unknown flag(s): $(echo "$unknown" | tr '\n' ' ')" >&2
    fi
}

case "$cmd" in
    list)
        w=0
        [[ "${2:-}" == "-w" || "${2:-}" == "--writable" ]] && w=1
        api GET /api/flags | print_table "$w"
        ;;
    explain)
        api GET /api/flags | explain "${@:2}"
        ;;
    get)
        [[ -n "$flag" ]] || { echo "usage: $SELF get <FLAG_NAME>" >&2; exit 1; }
        result="$(api GET /api/flags | jq --arg f "$flag" '.flags[] | select(.flag_name == $f)')"
        if [[ -z "$result" ]]; then
            echo "unknown flag: $flag" >&2
            exit 1
        fi
        echo "$result" | jq .
        ;;
    on|off)
        [[ -n "$flag" ]] || { echo "usage: $SELF $cmd <FLAG_NAME>" >&2; exit 1; }
        val=$([[ "$cmd" == "on" ]] && echo true || echo false)
        resp="$(api PUT "/api/flags/$flag" "{\"value\": $val, \"set_by\": \"$(whoami)@$SELF\"}")"
        if [[ "$(echo "$resp" | jq -r '.ok // .detail.ok // empty')" != "true" ]]; then
            msg="$(echo "$resp" | jq -r '.detail.message // .detail.reason // "unknown error"')"
            echo "error: $msg" >&2
            exit 1
        fi
        echo "$resp" | jq .
        ;;
    set)
        val="${3-}"
        [[ -n "$flag" && $# -ge 3 ]] || { echo "usage: $SELF set <FLAG_NAME> <VALUE>" >&2; exit 1; }
        vtype="$(api GET /api/flags | jq -r --arg f "$flag" '.flags[] | select(.flag_name == $f) | .value_type // "bool"')"
        [[ -n "$vtype" ]] || { echo "unknown flag: $flag" >&2; exit 1; }
        if [[ "$val" == "null" ]]; then
            json_val=null
        else
            case "$vtype" in
                int)   [[ "$val" =~ ^-?[0-9]+$ ]] || { echo "error: $flag expects an int value, got '$val'" >&2; exit 1; }
                       json_val="$val" ;;
                float) [[ "$val" =~ ^-?([0-9]+\.?[0-9]*|\.[0-9]+)([eE][-+]?[0-9]+)?$ ]] || { echo "error: $flag expects a float value, got '$val'" >&2; exit 1; }
                       json_val="$(jq -n --arg v "$val" '$v | tonumber')" ;;
                bool)  [[ "$val" == "true" || "$val" == "false" ]] || { echo "error: $flag expects true/false (or use on/off), got '$val'" >&2; exit 1; }
                       json_val="$val" ;;
                *)     json_val="$(jq -n --arg v "$val" '$v')" ;;
            esac
        fi
        body="$(jq -nc --argjson v "$json_val" --arg by "$(whoami)@$SELF" '{value: $v, set_by: $by}')"
        resp="$(api PUT "/api/flags/$flag" "$body")"
        if [[ "$(echo "$resp" | jq -r '.ok // .detail.ok // empty')" != "true" ]]; then
            msg="$(echo "$resp" | jq -r '.detail.message // .detail.reason // "unknown error"')"
            echo "error: $msg" >&2
            exit 1
        fi
        echo "$resp" | jq .
        ;;
    unset)
        [[ -n "$flag" ]] || { echo "usage: $SELF unset <FLAG_NAME>" >&2; exit 1; }
        api DELETE "/api/flags/$flag" | jq .
        ;;
    migrate)
        current="$(api GET /api/flags)"
        # Value carried as a JSON literal (true/false unchanged for bools) so numeric,
        # null and str values PUT back verbatim; tojson escapes tabs/newlines.
        # A null effective value (e.g. no governor cap: env unset) is NOT pinned: an
        # explicit null row would silently override a cap set in .env later.
        writable_pending="$(echo "$current" | jq -r '.flags[] | select(.registry_writable == true and .source != "registry" and .value != null) | "\(.flag_name)\t\(.value | tojson)"')"
        unset_left="$(echo "$current" | jq -r '.flags[] | select(.registry_writable == true and .source != "registry" and .value == null) | .flag_name')"
        skipped="$(echo "$current" | jq -r '.flags[] | select(.registry_writable == false) | .flag_name')"
        already="$(echo "$current" | jq -r '.flags[] | select(.registry_writable == true and .source == "registry") | .flag_name')"

        if [[ -n "$already" ]]; then
            echo "already in registry (skipping): $(echo "$already" | tr '\n' ' ')"
        fi
        if [[ -n "$unset_left" ]]; then
            echo "no effective value (null), left unpinned on env/default: $(echo "$unset_left" | tr '\n' ' ')"
        fi
        if [[ -n "$skipped" ]]; then
            echo "not registry-writable, cannot migrate (bootstrap/worker-side, left on env/default): $(echo "$skipped" | tr '\n' ' ')"
        fi
        if [[ -z "$writable_pending" ]]; then
            echo "nothing to migrate — all writable flags already in registry."
            exit 0
        fi

        echo "migrating (value unchanged, source -> registry):"
        fail=0
        while IFS=$'\t' read -r fname fval; do
            [[ -n "$fname" ]] || continue
            resp="$(api PUT "/api/flags/$fname" "{\"value\": $fval, \"set_by\": \"$(whoami)@$SELF:migrate\"}")"
            got_val="$(echo "$resp" | jq -c '.flag.value')"
            got_src="$(echo "$resp" | jq -r '.flag.source')"
            if [[ "$got_src" == "registry" && "$got_val" == "$fval" ]]; then
                echo "  OK    $fname -> $fval (registry)"
            elif [[ "$(echo "$resp" | jq -r '.detail.reason // empty')" == "invalid_flag_value" ]]; then
                # The env value is valid for env but not storable in the registry
                # (e.g. a governor cap of 0, env's "no cap" spelling): leave it on env.
                echo "  SKIP  $fname ($fval not storable: $(echo "$resp" | jq -r '.detail.message'); left on env)"
            else
                echo "  FAIL  $fname (expected $fval, got value=$got_val source=$got_src)" >&2
                fail=1
            fi
        done <<< "$writable_pending"

        if [[ "$fail" -ne 0 ]]; then
            echo "migration completed with errors — verify with '$SELF list'" >&2
            exit 1
        fi
        echo "migration complete. Verify with '$SELF list'."
        ;;
    *)
        echo "unknown command: $cmd" >&2
        usage
        exit 1
        ;;
esac
