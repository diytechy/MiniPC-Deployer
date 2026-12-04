#!/usr/bin/env bash
# finance-service.sh — which finance service this box runs (SR-099, LLR-1863).
#
# The Owner, 2026-12-03: "the configuration should typically be for a single
# finance service (None, Sure, or Actual Budget)". One knob says which:
#
#   FINANCE_SERVICE=none | sure | actual        (template default: sure)
#
# This script is the ONE reader of that knob, so firstboot, the health check,
# the DNS provisioner and the volume restore cannot disagree about it (the
# two-reader bug stack/provision/envfile.sh exists for). It only reads; the
# callers act.
#
#   choice [--env PATH]
#       Prints none, sure, actual or unset, and exits 0.
#       unset  = the .env has no FINANCE_SERVICE line, i.e. it predates the
#                knob: SURE_ENABLED decides Sure exactly as before (SR-100) and
#                Actual does not run. This is the live hub's case until its
#                config names the knob.
#       Exits 2 (nothing on stdout, the reason on stderr) when the value is not
#       one of the three — `sure,actual`, `both`, `Actual` — so asking for two
#       services is refused, not guessed at.
#       Exits 3 when the knob disagrees with SURE_ENABLED, which still switches
#       Sure through its own unit (SR-100): sure requires SURE_ENABLED=true,
#       and none/actual require SURE_ENABLED=false (missing or any other value
#       is refused so neither service is left inconsistent). A caller treats 2
#       and 3 alike: log the reason and change neither service.
#       Notes that change nothing (a FINANCE_DATA_SOURCE that does not match
#       the choice) go to stderr with exit 0.
#
#   profiles [--env PATH] PROFILES
#       Prints PROFILES (a COMPOSE_PROFILES value) adjusted for the choice:
#       `actual` is removed unless the choice is actual, and added when it is;
#       `sure` is ALWAYS removed (homehub-sure.service owns Sure via SR-100,
#       so bulk `docker compose up -d` must never start Sure);
#       `finance-auditor` is removed when the choice is none. On exit 2 or 3
#       from `choice`, `actual` and `sure` are removed and nothing else
#       changes. What was changed is said on stderr. The knob owns the actual
#       profile, so a hand edit of COMPOSE_PROFILES cannot start Actual or Sure
#       behind it.
#
#   volume-name [--env PATH] [--stack-dir DIR]
#       Prints the docker name of Actual's ledger volume:
#       <project>_actual_data, where <project> is COMPOSE_PROJECT_NAME from the
#       environment or the .env, else the stack directory's name (compose's own
#       default). It is declared `external` in docker-compose.yml, so no
#       compose command can delete it, and that also means compose never
#       creates it: firstboot and restore-volumes.sh create it, labelled as
#       compose would, when Actual is chosen.
#
# Implements: SR-099, LLR-1863
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=envfile.sh
. "$SCRIPT_DIR/envfile.sh"

usage() { echo "usage: finance-service.sh {choice|profiles PROFILES|volume-name} [--env PATH] [--stack-dir DIR]" >&2; exit 64; }

cmd="${1:-}"; [ -n "$cmd" ] || usage; shift
ENV_FILE="$SCRIPT_DIR/../.env"
STACK_DIR_ARG=""
PROFILES_ARG=""; have_profiles=0
while [ $# -gt 0 ]; do
    case "$1" in
        --env) [ $# -ge 2 ] || usage; ENV_FILE="$2"; shift 2 ;;
        --stack-dir) [ $# -ge 2 ] || usage; STACK_DIR_ARG="$2"; shift 2 ;;
        *) [ "$cmd" = profiles ] && [ "$have_profiles" = 0 ] || usage
           PROFILES_ARG="$1"; have_profiles=1; shift ;;
    esac
done

# key_present KEY: is there an assignment line for KEY at all? An EMPTY value
# (`FINANCE_SERVICE=`) is present and is refused as not one of the three; only
# a missing line is `unset`.
key_present() {
    [ -f "$ENV_FILE" ] && grep -qE "^[[:space:]]*$1[[:space:]]*=" "$ENV_FILE"
}

# resolve: sets CHOICE, or returns 2/3 with REASON set.
resolve() {
    local svc sure ds
    CHOICE=""; REASON=""
    if ! key_present FINANCE_SERVICE; then
        CHOICE=unset; return 0
    fi
    svc="$(env_file_value "$ENV_FILE" FINANCE_SERVICE | tr -d '[:space:]')"
    case "$svc" in
        none|sure|actual) ;;
        *) REASON="FINANCE_SERVICE='$svc' is not one of none, sure, actual (one finance service at a time)"
           return 2 ;;
    esac
    sure="$(env_file_value "$ENV_FILE" SURE_ENABLED | tr -d '[:space:]')"
    if [ "$svc" = sure ] && [ "$sure" != true ]; then
        REASON="FINANCE_SERVICE=sure requires SURE_ENABLED=true (it starts Sure's own unit; got '${sure:-unset}')"
        return 3
    fi
    if [ "$svc" != sure ] && [ "$sure" != false ]; then
        REASON="FINANCE_SERVICE=$svc requires SURE_ENABLED=false (got '${sure:-unset}'): set SURE_ENABLED=false or choose sure"
        return 3
    fi
    ds="$(env_file_value "$ENV_FILE" FINANCE_DATA_SOURCE | tr -d '[:space:]')"
    if [ "$svc" != none ] && [ -n "$ds" ] && [ "$ds" != "$svc" ]; then
        echo "note: FINANCE_DATA_SOURCE=$ds does not match FINANCE_SERVICE=$svc: Finance-Auditor would read a ledger that is not running; set FINANCE_DATA_SOURCE=$svc" >&2
    fi
    CHOICE="$svc"
    return 0
}

case "$cmd" in
    choice)
        resolve; rc=$?
        if [ "$rc" -ne 0 ]; then echo "refused: $REASON" >&2; exit "$rc"; fi
        printf '%s\n' "$CHOICE"
        ;;
    profiles)
        [ "$have_profiles" = 1 ] || PROFILES_ARG=""
        resolve; rc=$?
        [ "$rc" -eq 0 ] || echo "refused: $REASON (Actual is left out of this run)" >&2
        out=""
        IFS=, read -ra _ps <<< "$(printf '%s' "$PROFILES_ARG" | tr -d '[:space:]')"
        for p in "${_ps[@]}"; do
            case "$p" in
                '') continue ;;
                '*')
                    echo "note: removed '*' from COMPOSE_PROFILES: wildcard activates both ledgers (including Sure); list explicit profiles instead" >&2
                    continue ;;
                actual)
                    [ "$CHOICE" = actual ] || echo "note: removed 'actual' from COMPOSE_PROFILES: FINANCE_SERVICE decides whether Actual runs" >&2
                    continue ;;
                sure)
                    echo "note: removed 'sure' from COMPOSE_PROFILES: homehub-sure.service owns Sure (SR-100); bulk compose up never starts it" >&2
                    continue ;;
                finance-auditor)
                    if [ "$CHOICE" = none ]; then
                        echo "note: removed 'finance-auditor' from COMPOSE_PROFILES: FINANCE_SERVICE=none, so there is no ledger to audit" >&2
                        continue
                    fi ;;
            esac
            out="${out:+$out,}$p"
        done
        [ "$CHOICE" = actual ] && out="${out:+$out,}actual"
        printf '%s\n' "$out"
        ;;
    volume-name)
        project="${COMPOSE_PROJECT_NAME-$(env_file_value "$ENV_FILE" COMPOSE_PROJECT_NAME)}"
        if [ -z "$project" ]; then
            dir="${STACK_DIR_ARG:-$(cd "$(dirname "$ENV_FILE")" 2>/dev/null && pwd)}"
            project="$(basename "${dir:-stack}")"
        fi
        printf '%s_actual_data\n' "$project"
        ;;
    *) usage ;;
esac
