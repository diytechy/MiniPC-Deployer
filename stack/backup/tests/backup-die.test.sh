#!/usr/bin/env bash
# Exercise die through the real backup entry point and its shared helper.
# Implements: TC-2304
set -euo pipefail

BACKUP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/bin" "$TMP/source"
printf 'fixture\n' >"$TMP/source/file.txt"

# Record every transport invocation so any attempted feed request fails the test.
cat >"$TMP/bin/curl" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "${0##*/}" "$@" >>"$TRANSPORT_CALLS"
[ "${0##*/}" != curl ] || printf '200'
STUB
cp "$TMP/bin/curl" "$TMP/bin/docker"
chmod +x "$TMP/bin/curl" "$TMP/bin/docker"

PASS=0; FAIL=0
check() {
    local description="$1"; shift
    if "$@"; then
        PASS=$((PASS + 1)); printf 'PASS  TC-2304 %s\n' "$description"
    else
        FAIL=$((FAIL + 1)); printf 'FAIL  TC-2304 %s\n' "$description"
    fi
}

# Use a dated run to avoid the shared /run lock. The offsite refusal occurs
# after the run directory and reporter exist, and before any backup work.
cat >"$TMP/backup.env" <<EOF
BACKUP_TARGET="$TMP/target"
BACKUP_STAGING="$TMP/staging"
BACKUP_LAYOUT=dated
BACKUP_TARGET_REQUIRE_MOUNT=false
BACKUP_SOURCES="example=path:$TMP/source"
OFFSITE_ENABLED=true
FILE_SHARE_BACKUP_STATE_URL=http://mock.invalid/api/backup-state
NAGLIGHT_TOKEN=tok-test
EOF

# A fresh environment keeps host settings for mounts, wake and feeds out.
TEST_ENV=(env -i "PATH=$TMP/bin:$PATH" "TRANSPORT_CALLS=$TMP/transport.calls")
rc=0
"${TEST_ENV[@]}" bash "$BACKUP_DIR/backup.sh" --config "$TMP/backup.env" >"$TMP/backup.out" 2>&1 || rc=$?
check 'the offsite config refusal exits 1' test "$rc" -eq 1

note="$(sed -n 's/^[^ ]* ERROR: \(config: OFFSITE_ENABLED=true,.*\)$/\1/p' "$TMP/backup.out")"
check 'die logs the offsite config error' test -n "$note"
shopt -s nullglob
runs=("$TMP/target"/run_*)
check 'one dated run directory was created' test "${#runs[@]}" -eq 1
run_dir="${runs[0]:-$TMP/missing-run}"
check 'RUN.json records failed and preserves the complete die message' \
    python3 -c '
import json
import sys

with open(sys.argv[1], encoding="utf-8") as stream:
    run = json.load(stream)
expected = ("failed", sys.argv[2])
actual = (run.get("status"), run.get("note"))
if actual != expected:
    sys.exit(f"Expected {expected!r}, got {actual!r}")
' "$run_dir/RUN.json" "$note"
check 'the run log contains BACKUP FAILED with the die message' \
    grep -Fq " BACKUP FAILED: $note" "$run_dir/backup.log"
check 'the failure leaves nightlySuccess unposted' \
    grep -Fq 'nightlySuccess NOT posted' "$run_dir/backup.log"
check 'neither curl nor docker was called' test ! -e "$TMP/transport.calls"

# Run each helper case in a fresh shell. The second leaves the default empty
# reporter from common.sh in place, as restore.sh does.
for mode in failing unregistered; do
    rc=0
    "${TEST_ENV[@]}" bash -c '
        . "$1"
        fail_report() { printf "REPORTER: %s\n" "$*"; return 47; }
        if [ "$2" = failing ]; then DIE_REPORTER=fail_report; fi
        die "original fixture error"
    ' _ "$BACKUP_DIR/common.sh" "$mode" >"$TMP/$mode.out" 2>&1 || rc=$?
    check "die exits 1 when the reporter is $mode" test "$rc" -eq 1
done

check 'the failing reporter receives the original error exactly once' \
    test "$(sed -n '/^REPORTER:/p' "$TMP/failing.out")" = 'REPORTER: original fixture error'
check 'die logs the original error when the reporter fails' \
    grep -q ' ERROR: original fixture error$' "$TMP/failing.out"
check 'die warns when the reporter fails' \
    grep -Fq 'WARN: die: the failure report itself failed' "$TMP/failing.out"
check 'die with no reporter logs only the original error' \
    test "$(sed 's/^[^ ]* //' "$TMP/unregistered.out")" = 'ERROR: original fixture error'
check 'the helper cases make no transport calls' test ! -e "$TMP/transport.calls"

if [ "$FAIL" -ne 0 ]; then
    cat "$TMP/backup.out" "$TMP/failing.out" "$TMP/unregistered.out"
    if [ -f "$TMP/transport.calls" ]; then cat "$TMP/transport.calls"; fi
fi
printf '%d PASS  %d FAIL\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
