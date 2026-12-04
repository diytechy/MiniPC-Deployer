#!/usr/bin/env bash
# library-guard-red-run.test.sh — the guard's count of consecutive red checks
# across every external drive (FOLLOWUPS H4; the Owner's ruling of 2026-12-03:
# "failures should be count of any of the external drives"). Verifies: TC-2390.
#
# Drives the REAL --report with fixture mountinfo and sysfs, a stub smbclient
# and no feed URL, so nothing is mounted, read or posted. Cases: a run of reds
# on the library, the reset on a check where every drive is green, a red on a
# second drive that leaves shareHealth clear, a stale backup drive, a garbled
# count, a count that cannot be written, and no identity file.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
GUARD="$ROOT/stack/samba/library-guard.sh"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/bin"
printf '#!/usr/bin/env bash\nexit "${SMBCLIENT_EXIT:-0}"\n' >"$TMP/bin/smbclient"
chmod +x "$TMP/bin/smbclient"
printf 'FILE_SHARE_SAMBA_PROBE_SHARE=Shared\n' >"$TMP/env"
printf '/srv/library\tfixture-library-disk\tLibrary\n/mnt/backup-drive\tfixture-backup-disk\tBackup\n/srv/media\tfixture-media-disk\tMedia\n' >"$TMP/identity"

PASS=0; FAIL=0
ok()  { echo "PASS $1"; PASS=$((PASS + 1)); }
bad() { echo "FAIL $1"; FAIL=$((FAIL + 1)); }
check() { if [ "$2" = "$3" ]; then ok "$1"; else bad "$1: expected '$2', got '$3'"; fi; }

# drives LIBRARY BACKUP MEDIA: each up | absent | stale
drives() {
    : >"$TMP/mountinfo"; rm -rf "$TMP/sys"; mkdir -p "$TMP/sys"
    local i=0 mnt state
    for mnt in /srv/library /mnt/backup-drive /srv/media; do
        i=$((i + 1)); state="$1"; shift
        [ "$state" = absent ] && continue
        printf '%d 22 8:%d / %s rw,relatime - ext4 /dev/sdx%d rw\n' "$((30 + i))" "$i" "$mnt" "$i" >>"$TMP/mountinfo"
        [ "$state" = stale ] || mkdir -p "$TMP/sys/8:$i"
    done
}
report() { # -> guard output in $TMP/out, exit code in $RC
    PATH="$TMP/bin:$PATH" LIBRARY_ROOT=/srv/library MOUNTINFO_FILE="$TMP/mountinfo" \
        SYS_DEV_BLOCK_DIR="$TMP/sys" ENV_FILE="$TMP/env" SMBCLIENT_BIN="$TMP/bin/smbclient" \
        IDENTITY_FILE="${IDENTITY:-$TMP/identity}" GUARD_STATE_DIR="${STATE:-$TMP/state}" \
        GUARD_REATTACH=0 bash "$GUARD" --report >"$TMP/out" 2>&1
    RC=$?
}
count() { cat "${STATE:-$TMP/state}/consecutive-red" 2>/dev/null || echo none; }

drives up up up; report
check "all three drives green: the count is 0" 0 "$(count)"
check "and the report is green" 0 "$RC"

drives absent up up
report; report; report
check "three red checks on the library: the count is 3" 3 "$(count)"
check "a red library is still a red report" 1 "$RC"
grep -q 'consecutive red checks across the external drives: 3 (red now: /srv/library)' "$TMP/out" \
    && ok "the journal line names the run and the drive" || bad "journal: $(cat "$TMP/out")"

drives up up up; report
check "a check with every drive green resets the count" 0 "$(count)"
grep -q 'green again after 3 consecutive red check' "$TMP/out" && ok "and says how long the run was" \
    || bad "reset line: $(cat "$TMP/out")"

drives up up absent; report
check "the media drive absent: the count is 1" 1 "$(count)"
check "with the library healthy, shareHealth stays clear (exit 0)" 0 "$RC"
grep -q 'file share healthy' "$TMP/out" && grep -q 'red now: /srv/media)' "$TMP/out" \
    && ok "the share is healthy and the line names the media drive" || bad "media: $(cat "$TMP/out")"

drives up stale up; report
check "then a stale backup drive: the run continues to 2" 2 "$(count)"
grep -q 'red now: /mnt/backup-drive)' "$TMP/out" && ok "a stale mount counts as down" || bad "stale: $(cat "$TMP/out")"

drives absent up absent; report
check "two drives down in one check count once" 3 "$(count)"

printf 'garbage\n' >"$TMP/state/consecutive-red"
drives absent up up; report
check "a garbled count restarts from 0" 1 "$(count)"

: >"$TMP/blocker"
STATE="$TMP/blocker/state" report
check "a count that cannot be written does not change the report" 1 "$RC"
grep -q 'WARNING: could not keep the red count' "$TMP/out" && ok "and says so" || bad "unwritable: $(cat "$TMP/out")"

rm -rf "$TMP/state"
drives up up absent; IDENTITY="$TMP/no-identity" report
check "no identity file: only the library counts" 0 "$(count)"

echo "$PASS PASS  $FAIL FAIL"
echo "FAILURES=$FAIL"
[ "$FAIL" -eq 0 ]
