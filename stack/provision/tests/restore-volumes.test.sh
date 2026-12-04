#!/usr/bin/env bash
# restore-volumes.test.sh — the reimage restore path, executed rather than reviewed.
#
# THE REASON THIS FILE EXISTS is C22. The caddy_data restore was written months
# before it ever ran, looked correct to every reader, and could not fire on the
# install it was written for. It cost five re-issued certificates, 122
# rate-limit refusals, and an apex certificate that landed 2h40m after boot.
# Generalising that step to four volumes without making it executable in a test
# would be repeating the mistake at four times the scale.
#
# HERMETIC. A mock `docker` on PATH (the technique run-drivepower-sim.sh uses for
# hdparm) answers `compose create` and `volume inspect`; the "volumes" are temp
# directories. Needs bash, tar, zstd, sha256sum, rsync — no docker, no daemon.
#
# WHAT IT LOCKS
#   R1  a real archive run restores into an EMPTY volume, byte-verified
#   R2  four sets restore independently in one pass
#   R3  a set with no archive on the drive is skipped, and says so
#   R4  a NON-EMPTY volume is left alone — this is not a fresh install
#   R5  one set failing does not stop the others (the single-set shape's `exit 0`
#       on every miss would have let a missing tracker cost caddy its certs)
#   R6  a set whose compose service cannot be created is skipped, not fatal
#   R7  a CORRUPTED archive fails the restore AND empties the volume again —
#       a half-filled volume would make every later boot decline as "not empty"
#   R8  a malformed table row is reported, never silently ignored
#   R9  a plan_<ts> directory is never chosen as a restore source
#   R10 the script always exits 0; the log is the verdict
#   R11 IMAGE SEED DATA in a volume this step just created is cleared, not
#       obeyed - docker seeds a new named volume from the image, so testing
#       emptiness AFTER compose create would decline on every fresh install
#   R12 a volume that ALREADY existed and is non-empty is left alone
#   R13 a cleanup that failed once leaves a durable note, so the next boot
#       reports a PARTIAL volume instead of "not empty, not a fresh install"
#   R14 technitium restores its ZONES and loses its auth.config - the archived
#       admin password must never win over the one in .env (D4, 2026-08-29)
#   R15 the SHIPPED DEFAULT_TABLE carries the eight non-Actual sets when
#       FINANCE_SERVICE is unset (legacy default), and adds actual (nine sets)
#       when FINANCE_SERVICE=actual, creating or reusing the external volume
#       under the existing Compose project name
#   R16 Finance-Auditor's snapshot uses its explicit profile for `create`, and
#       never needs to start the profile-gated service to be restored
#   R17 RustDesk's private and public key pair comes back via its profile
#   R18 both MediaArr config volumes come back via the media-arr profile
#   R19 detached MediaArr restores both configs into labeled volumes only
#   R20 a volume that already exists never reaches `compose create`, which
#       would recreate a live container whose config changed and leave the
#       replacement stopped (this step runs on every firstboot re-run)
#
# Usage: bash restore-volumes.test.sh [--keep-tmp]
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROV="$(cd "$HERE/.." && pwd)"
STACK="$(cd "$PROV/.." && pwd)"
SUT="$PROV/restore-volumes.sh"
BACKUP_SH="$STACK/backup/backup.sh"
[ -f "$SUT" ] || { echo "FATAL: $SUT not found"; exit 2; }
[ -f "$BACKUP_SH" ] || { echo "FATAL: $BACKUP_SH not found"; exit 2; }
for t in rsync tar zstd sha256sum; do
    command -v "$t" >/dev/null 2>&1 || { echo "FATAL: '$t' is required and not on PATH"; exit 2; }
done
KEEP_TMP=0
[ "${1:-}" = "--keep-tmp" ] && KEEP_TMP=1

PASS=0; FAIL=0
pass() { PASS=$((PASS+1)); printf 'PASS  %s\n' "$*"; }
fail() { FAIL=$((FAIL+1)); printf 'FAIL  %s\n' "$*"; }

TMP="$(mktemp -d)"
cleanup() { if [ "$KEEP_TMP" = 1 ]; then echo "tmp kept: $TMP"; return 0; fi; rm -rf "$TMP"; }
trap cleanup EXIT

VOLROOT="$TMP/volumes"; DRIVE="$TMP/drive"; MOCKBIN="$TMP/mockbin"; FAILDIR="$TMP/faildir"
mkdir -p "$VOLROOT" "$DRIVE" "$MOCKBIN" "$FAILDIR"

# ── the mock docker ──────────────────────────────────────────────────────────
# It has to answer THREE things, because common.sh's volume_mountpoint asks
# three (and the three are the reason it exists):
#   compose [--profile P] create SVC      -> make the volume directory
#   volume inspect -f {{.Mountpoint}} N   -> the path, or fail if there is none
#   volume ls -q --filter label=com.docker.compose.volume=N
#                                         -> the PREFIXED real name
# The third is the interesting one: `volumes: caddy_data:` in the compose file
# is really `stack_caddy_data` on disk, and volume_mountpoint resolves that
# through the compose LABEL rather than by guessing the prefix. A mock that only
# answered the literal inspect would make this test pass against a resolver that
# had lost the label lookup entirely.
# MOCK_COMPOSE_FAIL names a service whose create must fail, so R6 exercises that
# branch rather than asserting it exists. Profile-gated services are refused
# unless their profile is named, so the default-table check proves safe creation.
cat >"$MOCKBIN/docker" <<'MOCK'
#!/usr/bin/env bash
VOLROOT="${MOCK_VOLROOT:?}"
case "$1" in
  compose)
    shift
    profile=""
    if [ "${1:-}" = "--profile" ]; then profile="${2:-}"; shift 2; fi
    [ "${1:-}" = create ] || exit 1
    svc="${2:-}"
    printf '%s\n' "$svc" >>"$VOLROOT/.compose-log"   # R20: every create, profiled or not
    [ "$svc" = finance-auditor ] && [ "$profile" != finance-auditor ] && exit 1
    # hbbs is profile-gated too, and `rustdesk` must never be in
    # COMPOSE_PROFILES, so the caller has to name the profile explicitly or
    # compose cannot see the service at all.
    [ "$svc" = hbbs ] && [ "$profile" != rustdesk ] && exit 1
    case "$svc" in
      holyarrs|sabnzbd) [ "$profile" = media-arr ] || exit 1 ;;
    esac
    [ "$svc" = "${MOCK_COMPOSE_FAIL:-}" ] && exit 1
    vol="$(grep -E "^$svc=" "$VOLROOT/.svcmap" 2>/dev/null | cut -d= -f2)"
    if [ -n "$vol" ] && [ ! -d "$VOLROOT/stack_$vol" ]; then
      mkdir -p "$VOLROOT/stack_$vol"
      # Docker seeds a NEWLY created named volume from whatever the image holds
      # at the mount path. The flag file makes the mock do the same, so R11 can
      # exercise the branch that clears it.
      [ -e "$VOLROOT/.seed-on-create" ] && printf 'from the image\n' >"$VOLROOT/stack_$vol/IMAGE-SEED"
    fi
    case "$svc" in
      finance-auditor|hbbs|holyarrs|sabnzbd) printf '%s:%s\n' "$svc" "$profile" >>"$VOLROOT/.profile-log" ;;
    esac
    exit 0 ;;
  volume)
    shift
    if [ "${1:-}" = create ]; then
      project="${3#com.docker.compose.project=}"
      vol="${5#com.docker.compose.volume=}"
      [ "$#" -eq 6 ] && [ "$2" = --label ] && [ "$4" = --label ] && \
        [ "$3" = "com.docker.compose.project=$project" ] && [ "$5" = "com.docker.compose.volume=$vol" ] && \
        [ "$6" = "${project}_${vol}" ] || exit 1
      printf '%s:%s\n' "$vol" "$project" >>"$VOLROOT/.direct-log"
      mkdir -p "$VOLROOT/$6"
      exit $?
    fi
    [ "${1:-}" = inspect ] || [ "${1:-}" = ls ] || exit 1
    if [ "$1" = inspect ]; then
    name="${!#}"
    if [ -d "$VOLROOT/$name" ]; then echo "$VOLROOT/$name"; exit 0; fi
    echo ""; exit 1
    fi
    want=""
    for a in "$@"; do
      case "$a" in label=com.docker.compose.volume=*) want="${a#label=com.docker.compose.volume=}" ;; esac
    done
    [ -n "$want" ] || exit 0
    project="stack"
    if [ -f "$VOLROOT/.direct-log" ]; then
      project="$(awk -F: -v vol="$want" '$1 == vol { project=$2 } END { print project }' "$VOLROOT/.direct-log")"
    fi
    name="${project:-stack}_$want"
    [ -d "$VOLROOT/$name" ] && echo "$name"
    exit 0 ;;
esac
exit 0
MOCK
chmod +x "$MOCKBIN/docker"
cat >"$VOLROOT/.svcmap" <<'MAP'
caddy=caddy_data
tracker=tracker_data
actual=actual_data
uptime-kuma=uptimekuma_data
technitium=technitium_config
hbbs=rustdesk_data
finance-auditor=finance_snapshots
holyarrs=holyarrs_config
sabnzbd=sabnzbd_config
MAP

TABLE='caddy:caddy_data:caddy tracker:tracker_data:tracker actual:actual_data:actual uptimekuma:uptimekuma_data:uptime-kuma'

# ── a REAL archive run, made by the real backup.sh ───────────────────────────
# NOT a hand-built fixture. The thing under test reads a MANIFEST, an archive and
# a per-file hash table that restore.sh verifies byte-for-byte; a fixture that
# only looked like one would prove nothing about the pair actually agreeing.
SRC="$TMP/sources"
mkdir -p "$SRC/caddy" "$SRC/tracker" "$SRC/actual" "$SRC/uptimekuma" "$SRC/rustdesk"
# rustdesk: the ed25519 pair hbbs mints on first start. Every client that has
# ever been told this server's identity holds the public half, so a server that
# comes back with a NEW pair is rejected by all of them - which is why this set
# is restored rather than regenerated. R17 asserts both halves come back.
printf 'PRIVATE-KEY-MATERIAL\n' >"$SRC/rustdesk/id_ed25519"
printf 'PUBLIC-KEY-MATERIAL\n' >"$SRC/rustdesk/id_ed25519.pub"
printf 'acme-account-key\n' >"$SRC/caddy/acme.key"
mkdir -p "$SRC/caddy/certificates"; printf 'cert-material\n' >"$SRC/caddy/certificates/apex.crt"
printf -- '---\ncategory: X\nitems:\n  - id: a\n---\n' >"$SRC/tracker/defs.md"
printf 'budget-db\n' >"$SRC/actual/budget.sqlite"
printf 'kuma-db\n' >"$SRC/uptimekuma/kuma.db"
mkdir -p "$SRC/finance"; printf 'local-audit-snapshot\n' >"$SRC/finance/audit.json"
for s_ in holyarrs sabnzbd; do
    mkdir -p "$SRC/$s_"
    printf '%s config fixture\n' "$s_" >"$SRC/$s_/config"
done
# technitium: a HAND-MADE zone (the thing worth restoring) beside auth.config
# (the thing that must not come back). R14 is the pair of those two facts.
mkdir -p "$SRC/technitium/zones"
printf 'hand-made.example A 10.1.2.3\n' >"$SRC/technitium/zones/diyt.win.zone"
printf 'ARCHIVED-ADMIN-PASSWORD-HASH\n' >"$SRC/technitium/auth.config"
cat >"$TMP/backup.env" <<ENVF
BACKUP_TARGET=$DRIVE
BACKUP_STAGING=$TMP/staging
BACKUP_KEEP=7
BACKUP_TARGET_REQUIRE_MOUNT=false
BACKUP_DRIVE_DEVICES=""
NAGLIGHT_FEED_URL=""
BACKUP_WAKE_MAC=""
INGEST_SOURCES=""
BACKUP_SOURCES="caddy=path:$SRC/caddy
tracker=path:$SRC/tracker
actual=path:$SRC/actual
uptimekuma=path:$SRC/uptimekuma
technitium=path:$SRC/technitium
rustdesk=path:$SRC/rustdesk
finance=path:$SRC/finance
holyarrs=path:$SRC/holyarrs
sabnzbd=path:$SRC/sabnzbd"
ENVF
bash "$BACKUP_SH" --config "$TMP/backup.env" >"$TMP/backup.out" 2>&1
rc=$?
if [ "$rc" = 0 ]; then pass "setup: a real backup run produced the archive under test"; else fail "setup: backup run exit=$rc"; tail -20 "$TMP/backup.out"; exit 1; fi
# and a plan run, so R9 has something to be tempted by
bash "$BACKUP_SH" --config "$TMP/backup.env" --plan >/dev/null 2>&1

run_sut() { # run_sut [TABLE] -> log in $TMP/result.log
    : >"$TMP/result.log"
    MOCK_VOLROOT="$VOLROOT" PATH="$MOCKBIN:$PATH" STACK_DIR="$STACK" HOMEHUB_RESTORE_FAILDIR="$FAILDIR" \
        bash "$SUT" "$DRIVE" "$TMP/result.log" "${1:-$TABLE}" >"$TMP/sut.out" 2>&1
    echo $?
}
logline() { grep -E "^(ok|skip|FAIL) $1( |$)" "$TMP/result.log" | head -1; }

echo "== R1/R2/R10: four sets restore in one pass, into empty volumes =="
rc="$(run_sut)"
if [ "$rc" = 0 ]; then pass "R10 the script exits 0 (the log is the verdict)"; else fail "R10 exit=$rc"; cat "$TMP/sut.out"; fi
for s in caddy tracker actual uptimekuma; do
    l="$(logline "$s")"
    case "$l" in ok\ *) pass "R2 $s restored ($l)" ;; *) fail "R2 $s: ${l:-no log line}" ;; esac
done
if [ -f "$VOLROOT/stack_caddy_data/acme.key" ] && [ -f "$VOLROOT/stack_caddy_data/certificates/apex.crt" ]; then
    pass "R1 caddy_data holds the ACME key and the certificate, nested path intact"
else
    fail "R1 caddy_data contents: $(find "$VOLROOT/stack_caddy_data" -type f 2>/dev/null | tr '\n' ' ')"
fi
if [ "$(cat "$VOLROOT/stack_actual_data/budget.sqlite" 2>/dev/null)" = budget-db ]; then
    pass "R1 actual_data restored byte-for-byte"
else
    fail "R1 actual_data content wrong"
fi

echo
echo "== R4: a second pass changes nothing — this is not a fresh install =="
rc="$(run_sut)"
n_ok="$(grep -c '^ok ' "$TMP/result.log" || true)"
n_skip="$(grep -c 'is not empty' "$TMP/result.log" || true)"
if [ "$n_ok" = 0 ] && [ "$n_skip" = 4 ]; then pass "R4 all four declined as non-empty, none restored again"; else fail "R4 ok=$n_ok non-empty-skips=$n_skip"; cat "$TMP/result.log"; fi

echo
echo "== R3/R5: a missing archive skips ITS set and nothing else =="
rm -rf "$VOLROOT"/stack_*
rc="$(run_sut 'caddy:caddy_data:caddy nosuchset:nosuch_data:tracker actual:actual_data:actual')"
case "$(logline caddy)"     in ok\ *)   pass "R5 caddy still restored beside a missing set" ;; *) fail "R5 caddy: $(logline caddy)" ;; esac
case "$(logline nosuchset)" in skip\ *) pass "R3 the missing set was skipped and named" ;; *) fail "R3 nosuchset: $(logline nosuchset)" ;; esac
case "$(logline actual)"    in ok\ *)   pass "R5 actual restored AFTER the skipped set — the loop did not exit" ;; *) fail "R5 actual: $(logline actual)" ;; esac

echo
echo "== R6: a compose service that cannot be created is skipped, not fatal =="
rm -rf "$VOLROOT"/stack_*
: >"$TMP/result.log"
rc="$(MOCK_VOLROOT="$VOLROOT" MOCK_COMPOSE_FAIL=tracker PATH="$MOCKBIN:$PATH" STACK_DIR="$STACK" HOMEHUB_RESTORE_FAILDIR="$FAILDIR" \
      bash "$SUT" "$DRIVE" "$TMP/result.log" "$TABLE" >"$TMP/sut.out" 2>&1; echo $?)"
if [ "$rc" = 0 ]; then pass "R6 exit still 0 with a service that cannot be created"; else fail "R6 exit=$rc"; fi
case "$(logline tracker)" in skip\ *compose*) pass "R6 the tracker set was skipped, naming compose" ;; *) fail "R6 tracker: $(logline tracker)" ;; esac
case "$(logline caddy)"   in ok\ *)           pass "R6 caddy restored regardless" ;; *) fail "R6 caddy: $(logline caddy)" ;; esac

echo
echo "== R7: a corrupted archive must not leave a half-filled volume =="
rm -rf "$VOLROOT"/stack_*
RUNDIR="$(find "$DRIVE" -maxdepth 1 -type d -name 'run_*' | sort | tail -1)"
ARCH="$(find "$RUNDIR" -maxdepth 1 -name 'caddy.tar*' | head -1)"
cp "$ARCH" "$TMP/caddy.archive.bak"
printf 'corrupted\n' >"$ARCH"
rc="$(run_sut)"
case "$(logline caddy)" in FAIL\ *) pass "R7 the corrupted set is reported FAIL, not ok" ;; *) fail "R7 caddy: $(logline caddy)" ;; esac
LEFT="$(find "$VOLROOT/stack_caddy_data" -mindepth 1 2>/dev/null | wc -l | tr -d ' ')"
if [ "$LEFT" = 0 ]; then pass "R7 and the volume was emptied again, so the next boot retries instead of declining"; else fail "R7 $LEFT path(s) left in the volume — every later boot would skip it as 'not empty'"; fi
case "$(logline tracker)" in ok\ *) pass "R7 the other sets restored anyway" ;; *) fail "R7 tracker: $(logline tracker)" ;; esac
cp "$TMP/caddy.archive.bak" "$ARCH"

echo
echo "== R8: a malformed table row is reported, never silently ignored =="
rm -rf "$VOLROOT"/stack_*
rc="$(run_sut 'caddy caddy:caddy_data:caddy a:b:c:d :x:y')"
if [ "$(grep -c '^FAIL - ' "$TMP/result.log")" -ge 2 ]; then pass "R8 malformed rows were reported (>=2 FAIL lines)"; else fail "R8 malformed rows: $(cat "$TMP/result.log")"; fi
case "$(logline caddy)" in ok\ *) pass "R8 the valid row in the same table still ran" ;; *) fail "R8 caddy: $(logline caddy)" ;; esac

echo
echo "== R9: a plan_<ts> directory is never chosen as a restore source =="
NPLAN="$(find "$DRIVE" -maxdepth 1 -type d -name 'plan_*' | wc -l | tr -d ' ')"
if [ "$NPLAN" -ge 1 ]; then pass "R9 setup: the drive really does carry $NPLAN plan director(ies) to be tempted by"; else fail "R9 setup: no plan directory on the drive"; fi
rm -rf "$VOLROOT"/stack_*
rc="$(run_sut)"
BAD=0
while IFS= read -r l; do
    case "$l" in *' from plan_'*) BAD=1 ;; esac
done <"$TMP/result.log"
if [ "$BAD" = 0 ]; then pass "R9 every restore named a run_ directory, never a plan_ one"; else fail "R9 a restore was sourced from a plan directory"; cat "$TMP/result.log"; fi


echo
echo "== R11: image seed data in a volume this step just created is cleared, not obeyed =="
# THE C22 SHAPE, FOUND BY REVIEW BEFORE IT COULD BITE. Docker seeds a NEWLY
# created named volume from whatever the image has at the mount path. The first
# cut tested "is the volume empty" AFTER `compose create`, so any image shipping
# content there would make the restore decline on every fresh install — silently,
# forever, exactly like the caddy restore that could never fire.
rm -rf "$VOLROOT"/stack_*
: >"$VOLROOT/.seed-on-create"          # tells the mock to drop a seed file
rc="$(run_sut)"
rm -f "$VOLROOT/.seed-on-create"
case "$(logline caddy)" in
    ok\ *) pass "R11 a fresh volume holding image seed data still restored" ;;
    *)     fail "R11 caddy: $(logline caddy)"; cat "$TMP/result.log" ;;
esac
if grep -q '^note caddy .*image seed data' "$TMP/result.log"; then
    pass "R11 and it said out loud that it cleared the seed"
else
    fail "R11 the seed was cleared silently"
fi
if [ -f "$VOLROOT/stack_caddy_data/acme.key" ] && [ ! -f "$VOLROOT/stack_caddy_data/IMAGE-SEED" ]; then
    pass "R11 the archive's content is there and the seed is gone"
else
    fail "R11 volume contents: $(ls -A "$VOLROOT/stack_caddy_data" | tr '\n' ' ')"
fi

echo
echo "== R12: a volume that ALREADY existed and is not empty is left alone =="
# Same observable outcome as R11's opposite: the distinction is whether the
# volume existed BEFORE this step created it, not whether it is empty now.
rc="$(run_sut)"
n_skip="$(grep -c 'already existed and is not empty' "$TMP/result.log" || true)"
if [ "$n_skip" -ge 1 ] && [ "$(grep -c '^ok ' "$TMP/result.log")" = 0 ]; then
    pass "R12 a pre-existing non-empty volume is skipped, and nothing was restored over it"
else
    fail "R12 skips=$n_skip oks=$(grep -c '^ok ' "$TMP/result.log")"; cat "$TMP/result.log"
fi

echo
echo "== R13: a cleanup that failed once does not become permanent silence =="
# The state this is about: restore.sh failed, the volume could not be emptied, so
# it holds a PARTIAL copy. Without a durable note, every later boot reports
# "not empty, so this is not a fresh install" — a true sentence about a broken
# volume, and the service starts against it forever.
rm -rf "$VOLROOT"/stack_*
mkdir -p "$FAILDIR"; : >"$FAILDIR/caddy_data"
rc="$(run_sut)"
case "$(logline caddy)" in
    FAIL\ *PARTIAL*) pass "R13 the note turns the next pass into a FAIL naming the partial volume" ;;
    *)               fail "R13 caddy: $(logline caddy)" ;;
esac
if grep -q "$FAILDIR/caddy_data" "$TMP/result.log"; then
    pass "R13 and it names the file to delete once the volume is cleaned by hand"
else
    fail "R13 the FAIL line does not say how to clear it"
fi
rm -f "$FAILDIR/caddy_data"
case "$(logline tracker)" in
    ok\ *) pass "R13 and the other sets were unaffected" ;;
    *)     fail "R13 tracker: $(logline tracker)" ;;
esac
echo
echo "== R14: technitium restores its zones and LOSES auth.config =="
# The set was deliberately absent until 2026-08-29 because a restored
# auth.config resurrects the archived admin password and .env's is ignored -
# measured on the box, see post_restore() in the SUT. The restore is only safe
# because that one file is dropped, so both halves are asserted: the zone comes
# back, and the credential does not.
rm -rf "$VOLROOT"/stack_*
rc="$(run_sut 'technitium:technitium_config:technitium')"
case "$(logline technitium)" in
    ok\ *) pass "R14 the technitium set restored" ;;
    *)     fail "R14 technitium: $(logline technitium)"; cat "$TMP/result.log" ;;
esac
if [ "$(cat "$VOLROOT/stack_technitium_config/zones/diyt.win.zone" 2>/dev/null)" = 'hand-made.example A 10.1.2.3' ]; then
    pass "R14 the hand-made zone came back byte-for-byte"
else
    fail "R14 zone contents: $(cat "$VOLROOT/stack_technitium_config/zones/diyt.win.zone" 2>/dev/null)"
fi
if [ -e "$VOLROOT/stack_technitium_config/auth.config" ]; then
    fail "R14 auth.config SURVIVED the restore - the archived admin password would win over .env"
else
    pass "R14 auth.config was dropped, so Technitium re-seeds the admin from .env"
fi
if grep -q '^note technitium .*auth.config' "$TMP/result.log"; then
    pass "R14 and the log says the file was dropped rather than implying a whole restore"
else
    fail "R14 auth.config was dropped SILENTLY"
fi

echo
echo "== R15–R18: the BUILT-IN table restores all sets, including profile-gated services =="
# Every other case passes an explicit table, so the shipped DEFAULT_TABLE is the
# one thing they cannot prove. This runs the SUT with no table argument at all.
# First: the legacy default (no FINANCE_SERVICE line) — eight sets, no Actual.
rm -rf "$VOLROOT"/stack_* "$VOLROOT"/customproj_* "$VOLROOT/.direct-log" "$VOLROOT/.compose-log" "$VOLROOT/.profile-log"
: >"$TMP/result.log"
media_dir="$TMP/media/MediaArr"
mkdir -p "$media_dir"
rc="$(MOCK_VOLROOT="$VOLROOT" PATH="$MOCKBIN:$PATH" STACK_DIR="$STACK" HOMEHUB_RESTORE_FAILDIR="$FAILDIR" \
      MOUNTPOINT_CMD=true MEDIA_ARR_DIR="$media_dir" \
      bash "$SUT" "$DRIVE" "$TMP/result.log" >"$TMP/sut.out" 2>&1; echo $?)"
case "$(logline technitium)" in
    ok\ *) pass "R15 the legacy default table restored technitium with no table argument" ;;
    *)     fail "R15 technitium: $(logline technitium)"; cat "$TMP/result.log" ;;
esac
for s_ in caddy tracker uptimekuma rustdesk; do
    case "$(logline "$s_")" in
        ok\ *) : ;;
        *)     fail "R15 the legacy default table lost $s_: $(logline "$s_")" ;;
    esac
done
if [ -z "$(logline actual)" ] && [ ! -e "$VOLROOT/stack_actual_data" ]; then
    pass "R15 the legacy default table omits actual when FINANCE_SERVICE is unset"
else
    fail "R15 legacy default unexpectedly touched actual: $(logline actual)"
fi
# The count is deliberately EXACT: the whole point of R15 is that the SHIPPED table
# is what ran, so a set quietly dropped from it has to fail here rather than be
# absorbed by a >= comparison.
[ "$(grep -c '^ok ' "$TMP/result.log")" = 8 ] \
    && pass "R15 all eight sets in the legacy default table restored" \
    || fail "R15 legacy default table restored $(grep -c '^ok ' "$TMP/result.log") of 8"

# Second: explicit FINANCE_SERVICE=actual with a custom Compose project name —
# all nine sets restore, and Actual creates (and later reuses) the external
# volume <project>_actual_data directly with Compose labels (never compose create).
stack_actual="$TMP/stack-actual"
mkdir -p "$stack_actual"
printf 'FINANCE_SERVICE=actual\nSURE_ENABLED=false\nCOMPOSE_PROJECT_NAME=customproj\n' >"$stack_actual/.env"
rm -rf "$VOLROOT"/stack_* "$VOLROOT"/customproj_* "$VOLROOT/.direct-log" "$VOLROOT/.compose-log" "$VOLROOT/.profile-log"
: >"$TMP/result.log"
rc="$(MOCK_VOLROOT="$VOLROOT" PATH="$MOCKBIN:$PATH" STACK_DIR="$stack_actual" \
      RESTORE_SH="$STACK/backup/restore.sh" COMMON_SH="$STACK/backup/common.sh" \
      HOMEHUB_RESTORE_FAILDIR="$FAILDIR" MOUNTPOINT_CMD=true MEDIA_ARR_DIR="$media_dir" \
      bash "$SUT" "$DRIVE" "$TMP/result.log" >"$TMP/sut.out" 2>&1; echo $?)"
[ "$(grep -c '^ok ' "$TMP/result.log")" = 9 ] \
    && pass "R15b explicit FINANCE_SERVICE=actual restored all nine sets" \
    || fail "R15b explicit actual restored $(grep -c '^ok ' "$TMP/result.log") of 9 ($(logline actual))"
if [ "$(cat "$VOLROOT/customproj_actual_data/budget.sqlite" 2>/dev/null)" = "budget-db" ] \
   && grep -qx 'actual_data:customproj' "$VOLROOT/.direct-log" 2>/dev/null \
   && ! grep -qx 'actual' "$VOLROOT/.compose-log" 2>/dev/null; then
    pass "R15b explicit actual created labeled external volume under COMPOSE_PROJECT_NAME without compose create"
else
    fail "R15b external actual volume creation wrong: log=$(logline actual) direct=$(cat "$VOLROOT/.direct-log" 2>/dev/null)"
fi
# Reuse an already-existing EMPTY external volume (even without Compose labels).
rm -rf "$VOLROOT/customproj_actual_data" "$VOLROOT/.direct-log" "$VOLROOT/.compose-log"
mkdir -p "$VOLROOT/customproj_actual_data"
: >"$TMP/result.log"
MOCK_VOLROOT="$VOLROOT" PATH="$MOCKBIN:$PATH" STACK_DIR="$stack_actual" \
    RESTORE_SH="$STACK/backup/restore.sh" COMMON_SH="$STACK/backup/common.sh" \
    HOMEHUB_RESTORE_FAILDIR="$FAILDIR" MOUNTPOINT_CMD=true MEDIA_ARR_DIR="$media_dir" \
    bash "$SUT" "$DRIVE" "$TMP/result.log" 'actual:actual_data:actual' >"$TMP/sut.out" 2>&1
if [ "$(cat "$VOLROOT/customproj_actual_data/budget.sqlite" 2>/dev/null)" = "budget-db" ] \
   && [ ! -s "$VOLROOT/.direct-log" ] && [ ! -s "$VOLROOT/.compose-log" ]; then
    pass "R15b restore reuses an existing empty external volume under COMPOSE_PROJECT_NAME"
else
    fail "R15b reuse of empty external volume failed: $(logline actual)"
fi
# Reuse/skip an already-existing NON-EMPTY external volume without overwriting.
printf 'live-budget-do-not-overwrite' >"$VOLROOT/customproj_actual_data/budget.sqlite"
: >"$TMP/result.log"
MOCK_VOLROOT="$VOLROOT" PATH="$MOCKBIN:$PATH" STACK_DIR="$stack_actual" \
    RESTORE_SH="$STACK/backup/restore.sh" COMMON_SH="$STACK/backup/common.sh" \
    HOMEHUB_RESTORE_FAILDIR="$FAILDIR" MOUNTPOINT_CMD=true MEDIA_ARR_DIR="$media_dir" \
    bash "$SUT" "$DRIVE" "$TMP/result.log" 'actual:actual_data:actual' >"$TMP/sut.out" 2>&1
if [ "$(cat "$VOLROOT/customproj_actual_data/budget.sqlite" 2>/dev/null)" = "live-budget-do-not-overwrite" ] \
   && grep -q '^skip actual .*already existed and is not empty' "$TMP/result.log" \
   && [ ! -s "$VOLROOT/.direct-log" ]; then
    pass "R15b restore leaves an existing non-empty external volume untouched"
else
    fail "R15b existing non-empty external volume was not protected: $(logline actual)"
fi
# C5: competing bare or differently-labelled project volumes must NEVER hijack
# the built-in Actual row when customproj_actual_data is absent.
rm -rf "$VOLROOT/customproj_actual_data" "$VOLROOT/stack_actual_data" "$VOLROOT/otherproj_actual_data" "$VOLROOT/actual_data" \
       "$VOLROOT/.direct-log" "$VOLROOT/.compose-log"
mkdir -p "$VOLROOT/stack_actual_data" "$VOLROOT/otherproj_actual_data" "$VOLROOT/actual_data"
printf 'actual_data:otherproj\n' >"$VOLROOT/.direct-log"
: >"$TMP/result.log"
MOCK_VOLROOT="$VOLROOT" PATH="$MOCKBIN:$PATH" STACK_DIR="$stack_actual" \
    RESTORE_SH="$STACK/backup/restore.sh" COMMON_SH="$STACK/backup/common.sh" \
    HOMEHUB_RESTORE_FAILDIR="$FAILDIR" MOUNTPOINT_CMD=true MEDIA_ARR_DIR="$media_dir" \
    bash "$SUT" "$DRIVE" "$TMP/result.log" 'actual:actual_data:actual' >"$TMP/sut.out" 2>&1
if [ "$(cat "$VOLROOT/customproj_actual_data/budget.sqlite" 2>/dev/null)" = "budget-db" ] \
   && grep -qx 'actual_data:customproj' "$VOLROOT/.direct-log" 2>/dev/null \
   && [ ! -e "$VOLROOT/stack_actual_data/budget.sqlite" ] \
   && [ ! -e "$VOLROOT/otherproj_actual_data/budget.sqlite" ] \
   && [ ! -e "$VOLROOT/actual_data/budget.sqlite" ]; then
    pass "R15b C5 competing volumes do not hijack restore; customproj_actual_data is created and restored"
else
    fail "R15b C5 competing volume hijacked Actual restore: log=$(logline actual) custom=$(cat "$VOLROOT/customproj_actual_data/budget.sqlite" 2>/dev/null) other=$(cat "$VOLROOT/otherproj_actual_data/budget.sqlite" 2>/dev/null) bare=$(cat "$VOLROOT/actual_data/budget.sqlite" 2>/dev/null)"
fi
rm -rf "$VOLROOT/otherproj_actual_data" "$VOLROOT/actual_data"

# Re-run legacy default so R16–R18 check the log from the full default pass cleanly.
rm -rf "$VOLROOT"/stack_* "$VOLROOT"/customproj_* "$VOLROOT/.direct-log" "$VOLROOT/.compose-log" "$VOLROOT/.profile-log"
: >"$TMP/result.log"
MOCK_VOLROOT="$VOLROOT" PATH="$MOCKBIN:$PATH" STACK_DIR="$STACK" HOMEHUB_RESTORE_FAILDIR="$FAILDIR" \
    MOUNTPOINT_CMD=true MEDIA_ARR_DIR="$media_dir" \
    bash "$SUT" "$DRIVE" "$TMP/result.log" >"$TMP/sut.out" 2>&1
case "$(logline finance)" in
    ok\ *) pass "R16 the default table restored finance_snapshots" ;;
    *)     fail "R16 finance: $(logline finance)"; cat "$TMP/result.log" ;;
esac
if [ "$(cat "$VOLROOT/stack_finance_snapshots/audit.json" 2>/dev/null)" = local-audit-snapshot ]; then
    pass "R16 the finance snapshot came back byte-for-byte"
else
    fail "R16 finance snapshot content wrong"
fi
if grep -qx 'finance-auditor:finance-auditor' "$VOLROOT/.profile-log" 2>/dev/null; then
    pass "R16 finance used its explicit Compose profile for create"
else
    fail "R16 finance profile invocation missing or wrong: $(cat "$VOLROOT/.profile-log" 2>/dev/null)"
fi

# ── R17: the RustDesk key pair, added 2026-09-19 ─────────────────────────────
# The only set here whose loss cannot be undone by redoing work in a browser: a
# regenerated hbbs key pair is rejected by every client already pointed at this
# server. Assert the CONTENT came back, not merely that a line said ok - the
# failure this guards against is an empty volume created and reported green.
case "$(logline rustdesk)" in
    ok\ *) pass "R17 the default table restored rustdesk_data" ;;
    *)     fail "R17 rustdesk: $(logline rustdesk)"; cat "$TMP/result.log" ;;
esac
if [ "$(cat "$VOLROOT/stack_rustdesk_data/id_ed25519" 2>/dev/null)" = PRIVATE-KEY-MATERIAL ] \
   && [ "$(cat "$VOLROOT/stack_rustdesk_data/id_ed25519.pub" 2>/dev/null)" = PUBLIC-KEY-MATERIAL ]; then
    pass "R17 BOTH halves of the key pair came back byte-for-byte"
else
    fail "R17 rustdesk key material wrong or missing"
fi
# The profile is the part that silently breaks: `rustdesk` must never be in
# COMPOSE_PROFILES, so if this call stops naming it, compose answers "no such
# service", the volume is never created, and the set skips - which is a NORMAL
# outcome here and would therefore go unnoticed.
if grep -qx 'hbbs:rustdesk' "$VOLROOT/.profile-log" 2>/dev/null; then
    pass "R17 rustdesk used its explicit Compose profile for create"
else
    fail "R17 rustdesk profile invocation missing or wrong: $(cat "$VOLROOT/.profile-log" 2>/dev/null)"
fi

for s_ in holyarrs sabnzbd; do
    if [ "$(cat "$VOLROOT/stack_${s_}_config/config" 2>/dev/null)" = "$s_ config fixture" ] \
       && grep -qx "$s_:media-arr" "$VOLROOT/.profile-log"; then
        pass "R18 $s_ configuration restored byte-for-byte via the media-arr profile"
    else
        fail "R18 $s_ configuration or profile invocation missing or wrong: $(logline "$s_")"
    fi
done

echo
echo "== R19: restore MediaArr configs with the data drive detached =="
rm -rf "$VOLROOT/stack_holyarrs_config" "$VOLROOT/stack_sabnzbd_config"
: >"$VOLROOT/.profile-log"
media_dir="$TMP/detached/MediaArr"
MOUNTPOINT_CMD=false MEDIA_ARR_DIR="$media_dir" COMPOSE_PROJECT_NAME=restore-test \
    run_sut 'holyarrs:holyarrs_config:holyarrs sabnzbd:sabnzbd_config:sabnzbd' >/dev/null
for s_ in holyarrs sabnzbd; do
    if [ "$(cat "$VOLROOT/restore-test_${s_}_config/config" 2>/dev/null)" = "$s_ config fixture" ] \
       && grep -qx "${s_}_config:restore-test" "$VOLROOT/.direct-log"; then
        pass "R19 $s_ configuration restored into its labeled volume without the media drive"
    else
        fail "R19 $s_ configuration or direct volume labels missing or wrong: $(logline "$s_")"
    fi
done
if [ ! -s "$VOLROOT/.profile-log" ] && [ ! -e "$TMP/detached" ]; then
    pass "R19 no MediaArr containers or data directory were created"
else
    fail "R19 Compose create was called or the missing media path was created"
fi

echo
echo "== R20: a volume that already exists never reaches compose create =="
# The live-hub case. Once the drive holds an archive this step runs on every
# firstboot, and `compose create` recreates a running container whose config
# changed, leaving the replacement stopped. homehub-media-arr starts HolyArrs and
# SABnzbd once, so they would stay down under a unit that still reads active.
rm -rf "$VOLROOT"/stack_* "$VOLROOT"/restore-test_* "$VOLROOT/.direct-log"
media_dir="$TMP/media/MediaArr"
mkdir -p "$media_dir"
r20_table='caddy:caddy_data:caddy holyarrs:holyarrs_config:holyarrs'
r20_run() {
    : >"$TMP/result.log"
    MOCK_VOLROOT="$VOLROOT" PATH="$MOCKBIN:$PATH" STACK_DIR="$STACK" HOMEHUB_RESTORE_FAILDIR="$FAILDIR" \
        MOUNTPOINT_CMD=true MEDIA_ARR_DIR="$media_dir" \
        bash "$SUT" "$DRIVE" "$TMP/result.log" "$r20_table" >"$TMP/sut.out" 2>&1
}
: >"$VOLROOT/.compose-log"
r20_run   # a fresh install: both volumes are missing, so compose creates them
if grep -qx caddy "$VOLROOT/.compose-log" && grep -qx holyarrs "$VOLROOT/.compose-log" \
   && [ "$(grep -c '^ok ' "$TMP/result.log")" = 2 ]; then
    pass "R20 a missing volume still goes through compose create and is restored"
else
    fail "R20 fresh pass: creates=$(tr '\n' ' ' <"$VOLROOT/.compose-log") log=$(tr '\n' ' ' <"$TMP/result.log")"
fi
: >"$VOLROOT/.compose-log"
r20_run   # a firstboot re-run on the live hub: both volumes already exist
if [ ! -s "$VOLROOT/.compose-log" ] \
   && [ "$(grep -c 'already existed and is not empty' "$TMP/result.log")" = 2 ]; then
    pass "R20 a re-run declined both existing volumes without calling compose create"
else
    fail "R20 re-run: creates=$(tr '\n' ' ' <"$VOLROOT/.compose-log") log=$(tr '\n' ' ' <"$TMP/result.log")"
fi

echo
echo "──────────────────────────────────────────────────────────────"
printf '%s PASS  %s FAIL\n' "$PASS" "$FAIL"
if [ "$FAIL" -eq 0 ]; then exit 0; fi
exit 1
