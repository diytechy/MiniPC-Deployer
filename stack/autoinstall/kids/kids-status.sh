#!/bin/bash
# kids-status.sh — what an operator checks before the kids kiosk is handed to a
# child (WI-221 M2). Implements: SR-138, LLR-1857.
#
# Installed as /usr/local/sbin/kids-status; run by kidsops through sudo (it
# reads the kiosk account's files, which are 0600).
#
# Contract:
#   Inputs:  (none)   the full report
#            --pin    the parent PIN only, as the exit code
#   Outputs: one line per check: parent PIN, OtterTube's contained player and
#            touch controls, External sites (a parent's choice, reported only)
#   Exit:    0 a parent PIN is set; 1 none is set (or its file is unreadable);
#            2 usage
#
# The PIN record is OtterTube's own (desktop/src/main/parent-auth.ts):
# ~/.config/ottertube/parent-auth.json, validated against sanitizeAuthRecord's
# exact schema and KDF bounds (version 1, finite failures/lockedUntil, scrypt
# with power-of-two N in 2^10..2^20, r in 1..16, p in 1..4, 16-byte base64 salt,
# 32-byte base64 hash). Only the verdict is reported; the record is never
# printed.
set -u

ROOT=${KIDS_ROOT:-}
KIOSK_USER=${KIDS_KIOSK_USER:-kiosk}

home=$(getent passwd "$KIOSK_USER" | cut -d: -f6)
dir="$ROOT$home/.config/ottertube"

pin_set() {
    local auth="$dir/parent-auth.json"
    [ -n "$home" ] && [ -r "$auth" ] || return 1
    case "$auth" in /*) ;; *) auth="$PWD/$auth" ;; esac
    (cd / && python3 -I - "$auth" <<'PY' >/dev/null 2>&1
import json, math, re, sys

B64_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
VALID_N = {1 << k for k in range(10, 21)}

def is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)

def is_int(v):
    return is_num(v) and v == int(v)

def is_b64_bytes(s, nbytes):
    return isinstance(s, str) and bool(B64_RE.fullmatch(s)) and ((len(s.rstrip("=")) * 3) // 4) == nbytes

try:
    with open(sys.argv[1], "r", encoding="utf-8") as fh:
        o = json.load(fh)
except Exception:
    sys.exit(1)

if not isinstance(o, dict):
    sys.exit(1)
if not is_num(o.get("version")) or o["version"] != 1:
    sys.exit(1)
f = o.get("failures")
if not is_int(f) or f < 0 or f > 1_000_000:
    sys.exit(1)
lu = o.get("lockedUntil")
if not is_num(lu) or lu < 0:
    sys.exit(1)
p = o.get("pin")
if not isinstance(p, dict) or p.get("algo") != "scrypt":
    sys.exit(1)
N, r, par = p.get("N"), p.get("r"), p.get("p")
if not (is_int(N) and int(N) in VALID_N):
    sys.exit(1)
if not (is_int(r) and 1 <= r <= 16 and is_int(par) and 1 <= par <= 4):
    sys.exit(1)
if not (is_b64_bytes(p.get("salt"), 16) and is_b64_bytes(p.get("hash"), 32)):
    sys.exit(1)
sys.exit(0)
PY
    )
}

case "${1:-}" in
    --pin) pin_set; exit $? ;;
    "") ;;
    *) echo "usage: kids-status [--pin]" >&2; exit 2 ;;
esac

if pin_set; then echo "parent PIN:       set"; rc=0
else echo "parent PIN:       NOT SET - the parent area is open; set one in OtterTube before a child uses the kiosk"; rc=1; fi
cfg=$dir/config.json
if [ -r "$cfg" ]; then
    echo "YouTube player:   $(jq -r '.youtubePlayer // "standard (not set)"' "$cfg" 2>/dev/null || echo unreadable)"
    echo "controls profile: $(jq -r '.settings.controlsProfile // "auto (not set)"' "$cfg" 2>/dev/null || echo unreadable)"
    echo "external sites:   $(jq -r 'if .settings.externalSites == true then "on" else "off" end' "$cfg" 2>/dev/null || echo unreadable) (a parent's choice)"
else
    echo "OtterTube config: none yet ($cfg)"
fi
exit "$rc"
