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
# ~/.config/ottertube/parent-auth.json, whose `pin` is an object once a parent
# has enrolled and null before. Only the record's presence is read; the hash
# is never printed.
set -u

ROOT=${KIDS_ROOT:-}
KIOSK_USER=${KIDS_KIOSK_USER:-kiosk}

home=$(getent passwd "$KIOSK_USER" | cut -d: -f6)
dir="$ROOT$home/.config/ottertube"

pin_set() {
    [ -n "$home" ] && [ -r "$dir/parent-auth.json" ] \
        && jq -e '(.pin | type) == "object"' "$dir/parent-auth.json" >/dev/null 2>&1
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
