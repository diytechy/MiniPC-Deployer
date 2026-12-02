#!/usr/bin/env bash
# night-sleep.test.sh — Sleep B's root half asserted on the ARTIFACTS.
#
# HomeHub docs/SLEEP_B_DESIGN_v5_2026-11-11.md sections 6, 7 and 12 (the image
# tests). Like occupancy-power.test.sh, every check runs the REAL wall-sleep.sh
# (and, through it, the real wall_night_admission.py) against fakes that RECORD
# what they were asked to do: a sysfs backlight tree read back as an integer, an
# `rtcwake` that programs a fake RTC the script then reads back, and a
# `systemctl` that keeps unit states, models a slow stop job, and logs every
# argv. Nothing asserts an exit code as evidence of behaviour.
#
# HERMETIC: a temp directory, shims on PATH, and a tiny AF_UNIX server standing
# in for the sensor service where a scenario needs one. No unit, no daemon, no
# real backlight, RTC or suspend. PANEL_POWER_TEST_ROOT re-roots every path the
# two programs read or write except /proc/uptime, which stays the one real
# clock: every stamp in this suite is written in real uptime seconds.
#
# Scaled waits: the 70 s sync deadline, the 5 min restore wait, the 10 s
# amplifier check and the 60 s camera wait are knobs in wall-sleep.sh for
# exactly this suite (as POWER_LOCK_WAIT is); N0 asserts their shipped values.
#
# WHAT IT LOCKS (TC ids in docs/test/test-cases.csv)
#   N0  shipped constants: 70 s, 300 s, 10 s, 60 s, the 300 s commit margin,
#       and the usage line (TC-1906)
#   N1  observe: no stop, start, restart, rtcwake or suspend; wakealarm
#       unchanged; one "WOULD suspend" line with the target (TC-1907)
#   N2  a request at 23:00 arms tomorrow's 06:55, at 01:00 today's, and the
#       suspend is submitted with --no-block after "final look passed"
#       (TC-1908)
#   N3  06:46 is refused before anything is touched; 4 min left at the commit
#       is refused; the alarm read-back passes in the LOCAL and UTC frames
#       and fails when the alarm was cleared (TC-1909)
#   N4  a wake stamped during the sync poll aborts within seconds; a teardown
#       past the deadline aborts, and nothing is started while the stop job is
#       outstanding; the restore follows the recorded states (TC-1910)
#   N5  music during the teardown is caught at step 7; music after it is not
#       (the stated interval) (TC-1911)
#   N6  the commit: fresh presence, a control stamp at or after the request,
#       an inactive-but-enabled detector with and without OFF verified, a
#       disabled detector, a failing suspend, and the no-camera backlight-off
#       refused by the power-button hold (TC-1912)
#   N7  wake arms stamp before the lock; the late-wake diagnostic in all three
#       orderings (TC-1913)
#   N8  resume: written back to 0 and read back, lit without detection, a
#       wake since the machine slept left alone (even one before the handler
#       started), the sleep-entered hook, the resume stamp, the amplifier from
#       amp-state, one wall-sensors restart, rtc versus other (TC-1914)
#   N9  clock edges in observe/suspend: start writes nothing; end lights only
#       without presence detection (TC-1915)
#   N10 knobs: today's live sleep keys resolve to observe and 60; a malformed
#       NIGHT_SLEEP is off; WALL_ABSENCE_ENABLED is forced off (TC-1916)
#   N11 one clock: old activity does not abort, the same second does, a
#       wall-clock step between activity and request changes nothing, a
#       future stamp is absent (TC-1917)
#
# Usage: bash night-sleep.test.sh
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DIR="$(cd "$HERE/.." && pwd)"
SLEEP_SH="$DIR/wall-sleep.sh"
ADMISSION="$DIR/wall_night_admission.py"
SENSOR_POLICY="$DIR/wall-sensor-power-policy.py"
DECIDER="$DIR/wall-occupancy.py"
for f in "$SLEEP_SH" "$ADMISSION" "$SENSOR_POLICY" "$DECIDER"; do
    [ -f "$f" ] || { echo "FATAL: $f not found"; exit 2; }
done
PY="$(command -v python3 || command -v python)"
[ -n "$PY" ] || { echo "FATAL: no python3"; exit 2; }
REAL_DATE="$(command -v date)"
command -v flock >/dev/null 2>&1 || { echo "FATAL: flock is required (util-linux)"; exit 2; }
[ -r /proc/uptime ] || { echo "FATAL: /proc/uptime is required (the one clock)"; exit 2; }

TMP="$(mktemp -d)"
SERVER_PID=
cleanup() {
    [ -n "$SERVER_PID" ] && kill "$SERVER_PID" 2>/dev/null
    rm -rf "$TMP"
}
trap cleanup EXIT
PASS=0; FAIL=0
pass() { PASS=$((PASS + 1)); printf '  PASS  %s\n' "$*"; }
fail() { FAIL=$((FAIL + 1)); printf '  FAIL  %s\n' "$*"; }
eq() { if [ "$1" = "$2" ]; then pass "$3"; else fail "$3 (expected '$1', got '$2')"; fi; }
has() { if grep -q -- "$1" "$2" 2>/dev/null; then pass "$3"; else fail "$3 (no '$1' in $(basename "$2"))"; fi; }
hasnt() { if grep -q -- "$1" "$2" 2>/dev/null; then fail "$3 (found '$1')"; else pass "$3"; fi; }
# THE CLOCK, SHIFTED. Every stamp here is "N seconds ago" in uptime seconds, and
# a box booted a minute ago (WSL starts fresh) cannot express an hour-old stamp:
# it goes negative, reads as absent, and the case passes vacuously - which is how
# this suite's 400-second cases went unnoticed until fix round 1. So wall-sleep.sh
# and wall_night_admission.py are run with PANEL_POWER_TEST_UPTIME_SHIFT (honoured
# only beside PANEL_POWER_TEST_ROOT), and every stamp this suite writes uses the
# same shift. The hook test (N8) reads the REAL clock, as the hook does.
SHIFT=100000
export PANEL_POWER_TEST_UPTIME_SHIFT="$SHIFT"
uptime_s() { awk -v s="$SHIFT" '{print int($1) + s}' /proc/uptime; }

# ── the fakes ────────────────────────────────────────────────────────────────
BIN="$TMP/bin"
mkdir -p "$BIN"

# systemctl: unit states live in $UNITS/<unit> (active|inactive|failed), an
# enabled unit has $UNITS/<unit>.enabled, a unit that is NOT installed has
# $UNITS/<unit>.absent. `stop --no-block` of a sync unit with
# SYNC_STOP_DELAY_S set leaves a stop JOB outstanding until that many seconds
# of real uptime have passed: `show` reports `deactivating` and a job id until
# then. Starting a sync unit while any sync stop job is outstanding writes
# VIOLATION to the log - the one thing the restore must never do.
cat > "$BIN/systemctl" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$SYSTEMCTL_LOG"
now() { awk '{print int($1)}' /proc/uptime; }
settle() {   # complete any stop job whose time has come
    local f unit
    for f in "$UNITS"/*.stopping; do
        [ -e "$f" ] || continue
        unit="$(basename "$f" .stopping)"
        if [ "$(now)" -ge "$(cat "$f")" ]; then
            printf 'inactive' > "$UNITS/$unit"; rm -f "$f"
        fi
    done
}
settle
quiet=
args=()
for a in "$@"; do case "$a" in --quiet) quiet=1 ;; *) args+=("$a") ;; esac; done
set -- "${args[@]}"
verb="$1"; shift
case "$verb" in
    cat) [ -e "$UNITS/$1.absent" ] && exit 1; exit 0 ;;
    is-active) [ "$(cat "$UNITS/$1" 2>/dev/null)" = active ]; exit $? ;;
    is-enabled) [ -e "$UNITS/$1.enabled" ]; exit $? ;;
    show)
        prop=""; unit=""
        while [ $# -gt 0 ]; do
            case "$1" in -p) prop="$2"; shift ;; --value) ;; *) unit="$1" ;; esac
            shift
        done
        case "$prop" in
            ActiveState) if [ -e "$UNITS/$unit.stopping" ]; then echo deactivating
                         else cat "$UNITS/$unit" 2>/dev/null || echo inactive; fi ;;
            Job) if [ -e "$UNITS/$unit.stopping" ]; then echo 42; else echo; fi ;;
        esac ;;
    stop)
        [ "${1:-}" = --no-block ] && shift
        for unit in "$@"; do
            case "$unit" in
                wall-door-stream.service)
                    [ -n "${SYSTEMCTL_STOP_FAIL:-}" ] && exit 1 ;;
                wall-amp-trigger.service)
                    [ -n "${SYSTEMCTL_AMP_STOP_FAIL:-}" ] && exit 1
                    mkdir -p "$(dirname "$AMP_SAFE_STATE")"; printf 'OFF\n' > "$AMP_SAFE_STATE"
                    [ -n "${AMP_STOP_HOOK:-}" ] && "$AMP_STOP_HOOK" ;;
                wall-sync*)
                    if [ -n "${SYNC_STOP_DELAY_S:-}" ] && [ "$(cat "$UNITS/$unit" 2>/dev/null)" = active ]; then
                        echo $(( $(now) + SYNC_STOP_DELAY_S )) > "$UNITS/$unit.stopping"
                        continue
                    fi ;;
            esac
            printf 'inactive' > "$UNITS/$unit"
        done
        case "$*" in *wall-sync*) [ -n "${SYNC_STOP_HOOK:-}" ] && "$SYNC_STOP_HOOK" ;; esac
        exit 0 ;;
    start)
        [ "${1:-}" = --no-block ] && shift
        case "$1" in wall-sync*)
            ls "$UNITS"/*.stopping >/dev/null 2>&1 && echo "VIOLATION start $1 while a stop job is outstanding" >> "$SYSTEMCTL_LOG" ;;
        esac
        printf 'active' > "$UNITS/$1"; exit 0 ;;
    restart) printf 'active' > "$UNITS/$1"; exit 0 ;;
    suspend) [ -n "${SUSPEND_FAIL:-}" ] && exit 1; exit 0 ;;
esac
exit 0
EOF

# rtcwake: records its argv and programs the fake RTC exactly as the kernel
# would (a -l arming lands shifted by the local UTC offset); RTCWAKE_HOOK runs
# after the alarm is written.
cat > "$BIN/rtcwake" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "\$RTCWAKE_LOG"
epoch=""; frame="-u"
while [ \$# -gt 0 ]; do
    case "\$1" in -t) epoch="\$2"; shift ;; -l) frame="-l" ;; -u) frame="-u" ;; esac
    shift
done
if [ "\$frame" = "-l" ]; then
    z="\$("$REAL_DATE" -d "@\$epoch" +%z)"
    epoch=\$(( epoch + \${z:0:1}1 * (10#\${z:1:2} * 3600 + 10#\${z:3:2} * 60) ))
fi
mkdir -p "\$FAKE_RTC_DIR/rtc0"
printf '%s\n' "\$epoch" > "\$FAKE_RTC_DIR/rtc0/wakealarm"
[ -n "\${RTCWAKE_HOOK:-}" ] && "\$RTCWAKE_HOOK"
exit 0
EOF

cat > "$BIN/timedatectl" <<'EOF'
#!/usr/bin/env bash
case "$*" in *LocalRTC*) printf '%s\n' "${FAKE_LOCAL_RTC:-no}"; exit 0 ;; esac
exit 1
EOF

# date: the "what time is it" forms answer from $FAKE_NOW_FILE when set (a FILE,
# so a hook can move the clock in the middle of a run); everything else is the
# real date(1).
cat > "$BIN/date" <<EOF
#!/usr/bin/env bash
if [ -n "\${FAKE_NOW_FILE:-}" ] && [ -s "\$FAKE_NOW_FILE" ] && [ \$# -eq 1 ]; then
    now="\$(cat "\$FAKE_NOW_FILE")"
    case "\$1" in
        +%s) printf '%s\n' "\$now"; exit 0 ;;
        +%F|+%H|+%M|+%H:%M) exec "$REAL_DATE" -d "@\$now" "\$1" ;;
    esac
fi
exec "$REAL_DATE" "\$@"
EOF

cat > "$BIN/python3" <<EOF
#!/usr/bin/env bash
exec "$PY" "\$@"
EOF
# The shifted clock, for the hook scripts below (they cannot see uptime_s).
cat > "$BIN/shifted-uptime" <<EOF
#!/usr/bin/env bash
awk -v s="$SHIFT" '{print int(\$1) + s}' /proc/uptime
EOF
chmod +x "$BIN"/*
export PATH="$BIN:$PATH"

# A stand-in sensor service: answers `status` from $ROOT/sensor-mode, re-read on
# every request (present | absent | blind). `blind` is a reachable service whose
# camera has failed: not observable.
SENSOR_SERVER="$TMP/sensor_server.py"
cat > "$SENSOR_SERVER" <<'EOF'
import json, os, socket, sys, time
sock_path, mode_path = sys.argv[1], sys.argv[2]
os.makedirs(os.path.dirname(sock_path), exist_ok=True)
server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind(sock_path)
server.listen(4)
while True:
    connection, _ = server.accept()
    with connection:
        connection.recv(4096)
        mode = open(mode_path).read().strip()
        now = int(time.time() * 1000)
        status = {"protocolVersion": 4,
                  "effectiveConfig": {"cameraEnabled": True, "presenceFace": False, "presenceMotion": True},
                  "models": {"ready": True},
                  "camera": {"available": True, "configured": True,
                             "health": "failed" if mode == "blind" else "capturing"},
                  "presence": {"source": "presence", "state": "positive" if mode == "present" else "negative",
                               "observedAt": now - 100, "ttlMs": 30000}}
        connection.sendall((json.dumps({"ok": True, "result": status}) + "\n").encode())
EOF
start_sensor() {   # start_sensor MODE — a reachable sensor service in this scenario
    printf '%s\n' "$1" > "$ROOT/sensor-mode"
    "$PY" "$SENSOR_SERVER" "$ROOT/run/wall-sensors/service.sock" "$ROOT/sensor-mode" &
    SERVER_PID=$!
    local i
    for i in $(seq 50); do [ -S "$ROOT/run/wall-sensors/service.sock" ] && return 0; sleep 0.1; done
    fail "the stand-in sensor service did not start"
}
stop_sensor() {
    [ -n "$SERVER_PID" ] && { kill "$SERVER_PID" 2>/dev/null; wait "$SERVER_PID" 2>/dev/null; }
    SERVER_PID=
}

# ── the sandbox ──────────────────────────────────────────────────────────────
export TZ='CST6CDT,M3.2.0/2,M11.1.0/2'   # a real offset, no tzdata needed
at() { "$REAL_DATE" -d "$1" +%s; }       # at 'YYYY-MM-DD HH:MM' — local epoch
SCRIPT_UNDER_TEST="$TMP/wall-sleep.under-test.sh"

# scenario NAME — a fresh fake root: the screen DARK (night sleep's normal
# case), the amplifier detector active and enabled, the frame timer active, the
# sync services idle, the camera configured (KEEP_AWAKE=true), no sensor
# service, the clock at 23:00 on 2026-11-20, NIGHT_SLEEP=suspend.
scenario() {
    stop_sensor
    ROOT="$TMP/$1"
    rm -rf "$ROOT"
    mkdir -p "$ROOT/sys/class/backlight/intel_backlight" "$ROOT/run/wall-occupancy" "$ROOT/etc" \
             "$ROOT/var/lib/wall-sensors" "$ROOT/units" "$ROOT/run/wall-panel-renderer"
    printf '0' > "$ROOT/sys/class/backlight/intel_backlight/brightness"
    printf '100' > "$ROOT/sys/class/backlight/intel_backlight/max_brightness"
    printf '60' > "$ROOT/run/wall-occupancy/backlight.prev"
    UNITS="$ROOT/units"
    for u in wall-amp-trigger.service wall-sync-frame.timer; do
        printf 'active' > "$UNITS/$u"; : > "$UNITS/$u.enabled"
    done
    printf 'inactive' > "$UNITS/wall-sync.service"
    printf 'inactive' > "$UNITS/wall-sync-frame.service"
    printf 'active' > "$UNITS/wall-door-stream.service"
    SYSTEMCTL_LOG="$ROOT/systemctl.log"; : > "$SYSTEMCTL_LOG"
    RTCWAKE_LOG="$ROOT/rtcwake.log"; : > "$RTCWAKE_LOG"
    FAKE_RTC_DIR="$ROOT/sys/class/rtc"
    AMP_SAFE_STATE="$ROOT/run/wall-amp-trigger/off-verified"
    FAKE_NOW_FILE="$ROOT/now"
    at '2026-11-20 23:00' > "$FAKE_NOW_FILE"
    export UNITS SYSTEMCTL_LOG RTCWAKE_LOG FAKE_RTC_DIR AMP_SAFE_STATE FAKE_NOW_FILE
    unset FAKE_LOCAL_RTC RTCWAKE_HOOK SYNC_STOP_HOOK AMP_STOP_HOOK SYNC_STOP_DELAY_S SUSPEND_FAIL \
          SYSTEMCTL_STOP_FAIL SYSTEMCTL_AMP_STOP_FAIL
    ENV_FILE="$ROOT/etc/wall.env"
    write_env NIGHT_SLEEP=suspend
    camera_config true
}
write_env() {   # write_env KEY=VALUE... — exactly these lines
    : > "$ENV_FILE"
    [ $# -gt 0 ] && printf '%s\n' "$@" >> "$ENV_FILE"
    return 0
}
camera_config() {   # camera_config true|false — the saved sensor settings
    printf '{"schemaVersion":2,"cameraConsentVersion":1,"cameraEnabled":%s,"presenceFace":false,"presenceMotion":%s,"faceLoginEnabled":false,"bluetoothEnabled":false}\n' \
        "$1" "$1" > "$ROOT/var/lib/wall-sensors/config.json"
}
request_sleep() {   # what the helper writes on acceptance, in uptime seconds
    uptime_s > "$ROOT/run/wall-occupancy/sleep-requested"
}
prepare_script() {
    sed 's|^ENV_FILE="/etc/wall-panel/wall.env"$|ENV_FILE="'"$ENV_FILE"'"|' "$SLEEP_SH" > "$SCRIPT_UNDER_TEST"
    cp "$ADMISSION" "$SENSOR_POLICY" "$DECIDER" "$TMP/"
    grep -q "^ENV_FILE=\"$ENV_FILE\"$" "$SCRIPT_UNDER_TEST"
}
run() {   # run VERB [ENV=VALUE...] — the real script in this sandbox
    local verb="$1"; shift
    prepare_script || { fail "could not point the script at the sandbox wall.env"; return 1; }
    # Scaled defaults first, so a scenario's own VAR=VALUE arguments win.
    env SYNC_RESTORE_WAIT_S=20 RESUME_AMP_CHECK_S=0 RESUME_CAMERA_WAIT_S=0 "$@" \
        PANEL_POWER_TEST_ROOT="$ROOT" bash "$SCRIPT_UNDER_TEST" "$verb" > "$ROOT/out.log" 2>&1
}
brightness() { cat "$ROOT/sys/class/backlight/intel_backlight/brightness"; }
suspended() { grep -qx 'suspend --no-block' "$SYSTEMCTL_LOG" && echo yes || echo no; }
armed_at() {   # the armed epoch, as local YYYY-MM-DD HH:MM
    local epoch
    epoch="$(grep -o -- '-t [0-9]\+' "$RTCWAKE_LOG" | tail -1 | awk '{print $2}')"
    [ -n "$epoch" ] && "$REAL_DATE" -d "@$epoch" '+%F %H:%M' || echo NONE
}
unit_state() { cat "$UNITS/$1" 2>/dev/null; }
music_on() {   # every piece of the music hold's evidence, fresh at the fake now
    mkdir -p "$ROOT/etc/wall-panel" "$ROOT/run/wall-amp-trigger"
    printf '{"output":"speaker","speaker_sleeps_with_screen":false}\n' > "$ROOT/etc/wall-panel/audio-state.json"
    printf 'bus\n' > "$ROOT/etc/wall-panel/audio-mode"
    printf '{"schema":1,"valid":true,"active":true}\n' > "$ROOT/run/wall-amp-trigger/bus-telemetry.json"
    touch -d "@$(cat "$FAKE_NOW_FILE")" "$ROOT/run/wall-amp-trigger/bus-telemetry.json"
}
hook() {   # hook NAME BODY — an executable hook script in this scenario
    printf '#!/usr/bin/env bash\n%s\n' "$2" > "$ROOT/$1.sh"
    chmod +x "$ROOT/$1.sh"
    printf '%s' "$ROOT/$1.sh"
}

echo "── night sleep: the artifacts, not the timers ──"

# ── N0 (TC-1906): the shipped constants this suite scales ──────────────────
for pair in 'SYNC_TEARDOWN_DEADLINE_S:-70' 'SYNC_RESTORE_WAIT_S:-300' 'RESUME_AMP_CHECK_S:-10' \
            'RESUME_CAMERA_WAIT_S:-60'; do
    grep -q "\${$pair}" "$SLEEP_SH" && pass "N0 wall-sleep.sh ships \${$pair}" \
        || fail "N0 wall-sleep.sh does not ship \${$pair}"
done
grep -q '^COMMIT_MARGIN_S=300' "$SLEEP_SH" && pass "N0 the commit needs 300 s on the armed alarm" \
    || fail "N0 the commit margin is not 300 s"
grep -q '^ADMISSION_MARGIN_S = 600$' "$ADMISSION" && pass "N0 admission needs 600 s before the window's end" \
    || fail "N0 the admission margin is not 600 s"
scenario n0-usage
run nonsense
has 'usage: .*|night-sleep|resumed' "$ROOT/out.log" "N0 the usage line lists night-sleep and resumed"

# ── N1 (TC-1907): observe touches nothing ───────────────────────────────────
scenario n1-observe
write_env NIGHT_SLEEP=observe
mkdir -p "$FAKE_RTC_DIR/rtc0"; printf '12345\n' > "$FAKE_RTC_DIR/rtc0/wakealarm"
request_sleep
run night-sleep
has 'night sleep: WOULD suspend now; RTC target 2026-11-21 06:55' "$ROOT/out.log" \
    "N1 observe journals WOULD suspend with tomorrow's 06:55 as the target"
eq "" "$(grep -E '^(stop|start|restart|suspend)' "$SYSTEMCTL_LOG")" \
    "N1 observe records no systemctl stop, start, restart or suspend"
eq "0" "$(wc -l < "$RTCWAKE_LOG" | tr -d ' ')" "N1 observe never runs rtcwake"
eq "12345" "$(tr -d '[:space:]' < "$FAKE_RTC_DIR/rtc0/wakealarm")" "N1 observe leaves wakealarm unchanged"
eq "0" "$(brightness)" "N1 observe writes no backlight"
flock -n "$ROOT/run/wall-occupancy/power.lock" true && pass "N1 observe released the power lock" \
    || fail "N1 observe left the power lock held"
# ...and an ABSENT NIGHT_SLEEP is observe: the live wall.env before R0.
scenario n1-absent
write_env SLEEP_MODE=suspend SLEEP_END=06:55
request_sleep
run night-sleep
has 'WOULD suspend now' "$ROOT/out.log" "N1 an absent NIGHT_SLEEP is observe"
eq "no" "$(suspended)" "N1 ...and nothing suspends"

# ── N2 (TC-1908): the target is the end of the CURRENT window ──────────────
scenario n2-2300
request_sleep
run night-sleep
eq "2026-11-21 06:55" "$(armed_at)" "N2 a request at 23:00 arms TOMORROW's 06:55"
eq "yes" "$(suspended)" "N2 ...and the suspend is submitted with --no-block"
has 'final look passed; suspending now' "$ROOT/out.log" "N2 the final look is journalled"
eq "inactive" "$(unit_state wall-amp-trigger.service)" "N2 the amplifier detector was stopped before the suspend"
eq "OFF" "$(tr -d '[:space:]' < "$AMP_SAFE_STATE")" "N2 ...with the relay OFF verified"
eq "active" "$(tr -d '[:space:]' < "$ROOT/run/wall-occupancy/amp-state")" "N2 amp-state records the detector was active"
[ -s "$ROOT/run/wall-occupancy/suspend-requested" ] && pass "N2 suspend-requested is stamped" \
    || fail "N2 no suspend-requested stamp"
grep -q 'stop --no-block wall-sync-frame.timer wall-sync-frame.service wall-sync.service' "$SYSTEMCTL_LOG" \
    && pass "N2 the three sync units are stopped without blocking" || fail "N2 the sync units were not stopped"
scenario n2-0100
at '2026-11-21 01:00' > "$FAKE_NOW_FILE"
request_sleep
run night-sleep
eq "2026-11-21 06:55" "$(armed_at)" "N2 a request at 01:00 arms TODAY's 06:55"
eq "yes" "$(suspended)" "N2 ...and suspends"

# ── N3 (TC-1909): the two margins and the alarm read-back ─────────────────
scenario n3-0646
at '2026-11-21 06:46' > "$FAKE_NOW_FILE"
request_sleep
run night-sleep
has 'NOT suspending: too-close-to-wake' "$ROOT/out.log" "N3 at 06:46 the pre-check refuses too-close-to-wake"
eq "NONE" "$(armed_at)" "N3 ...before the RTC is touched"
eq "" "$(grep -E '^(stop|start)' "$SYSTEMCTL_LOG")" "N3 ...and before anything is stopped"
# 06:45:00 is admitted (10 min left); the preparation then "takes" six minutes.
scenario n3-commit
at '2026-11-21 06:45' > "$FAKE_NOW_FILE"
RTCWAKE_HOOK="$(hook advance "echo \$(( \$(cat '$FAKE_NOW_FILE') + 360 )) > '$FAKE_NOW_FILE'")"
export RTCWAKE_HOOK
request_sleep
run night-sleep
eq "2026-11-21 06:55" "$(armed_at)" "N3 06:45:00 is admitted and arms 06:55"
has 'NOT suspending: only 240 s are left before the RTC wake' "$ROOT/out.log" \
    "N3 with 4 min left at the commit the suspend is refused"
eq "no" "$(suspended)" "N3 ...and nothing suspends"
eq "active" "$(unit_state wall-amp-trigger.service)" "N3 ...and the amplifier detector is restarted"
[ -e "$ROOT/run/wall-occupancy/amp-state" ] && fail "N3 the abort left amp-state behind" \
    || pass "N3 the abort consumed amp-state"
scenario n3-local
FAKE_LOCAL_RTC=yes; export FAKE_LOCAL_RTC
request_sleep
run night-sleep
grep -q -- ' -l -t ' "$RTCWAKE_LOG" && pass "N3 a LOCAL-time RTC is armed with -l" || fail "N3 not armed with -l"
eq "yes" "$(suspended)" "N3 ...and its offset read-back passes at the commit"
scenario n3-utc
request_sleep
run night-sleep
grep -q -- ' -u -t ' "$RTCWAKE_LOG" && pass "N3 a UTC RTC is armed with -u" || fail "N3 not armed with -u"
eq "yes" "$(suspended)" "N3 ...and its read-back passes at the commit"
scenario n3-cleared
SYNC_STOP_HOOK="$(hook clear ": > '$FAKE_RTC_DIR/rtc0/wakealarm'")"; export SYNC_STOP_HOOK
request_sleep
run night-sleep
has 'NOT suspending: the armed RTC alarm no longer reads back' "$ROOT/out.log" \
    "N3 an alarm cleared after arming fails the commit read-back"
eq "no" "$(suspended)" "N3 ...and nothing suspends"

# ── N4 (TC-1910): the media sync teardown ────────────────────────────────────
scenario n4-wake
printf 'active' > "$UNITS/wall-sync.service"
SYNC_STOP_DELAY_S=30
SYNC_STOP_HOOK="$(hook wake "( sleep 1; shifted-uptime > '$ROOT/run/wall-occupancy/wake-requested' ) &")"
export SYNC_STOP_DELAY_S SYNC_STOP_HOOK
request_sleep
started="$(uptime_s)"
run night-sleep SYNC_RESTORE_WAIT_S=0
elapsed=$(( $(uptime_s) - started ))
has 'NOT suspending: a wake was requested at or after the sleep request (during the media sync teardown)' \
    "$ROOT/out.log" "N4 a wake stamped during the sync poll aborts the sleep"
[ "$elapsed" -le 5 ] && pass "N4 ...within seconds (${elapsed}s), not after the 30 s teardown" \
    || fail "N4 the wake waited for the teardown (${elapsed}s)"
eq "no" "$(suspended)" "N4 ...and nothing suspends"
# Past the deadline, with the stop job still running afterwards.
scenario n4-deadline
printf 'active' > "$UNITS/wall-sync.service"
SYNC_STOP_DELAY_S=4; export SYNC_STOP_DELAY_S
request_sleep
run night-sleep SYNC_TEARDOWN_DEADLINE_S=2
has 'media sync teardown did not finish within 2 s; NOT suspending' "$ROOT/out.log" \
    "N4 a teardown past its deadline aborts, saying so"
eq "no" "$(suspended)" "N4 ...and nothing suspends"
hasnt 'VIOLATION' "$SYSTEMCTL_LOG" "N4 no sync unit is started while its stop job is outstanding"
grep -qx 'start --no-block wall-sync.service' "$SYSTEMCTL_LOG" \
    && pass "N4 once the job finished, wall-sync.service (running before) is restarted" \
    || fail "N4 wall-sync.service, running before the stop, was not restarted"
grep -qx 'start wall-sync-frame.timer' "$SYSTEMCTL_LOG" \
    && pass "N4 ...and the frame timer (active before) is restarted" || fail "N4 the frame timer was not restarted"
hasnt 'start --no-block wall-sync-frame.service' "$SYSTEMCTL_LOG" \
    "N4 ...and wall-sync-frame.service, idle before, is NOT started"
# An abort with every sync unit idle starts no sync at all.
scenario n4-idle
printf 'inactive' > "$UNITS/wall-sync-frame.timer"
SYNC_STOP_HOOK="$(hook wake2 "shifted-uptime > '$ROOT/run/wall-occupancy/wake-requested'")"
export SYNC_STOP_HOOK
request_sleep
run night-sleep
has 'NOT suspending' "$ROOT/out.log" "N4 (control) the idle-sync scenario aborts"
eq "" "$(grep -E '^start .*wall-sync' "$SYSTEMCTL_LOG")" "N4 an abort with sync idle starts no sync unit"

# ── N5 (TC-1911): music, caught at step 7 and not after it ─────────────────
scenario n5-during
SYNC_STOP_HOOK="$(hook music "$(declare -f music_on); ROOT='$ROOT' FAKE_NOW_FILE='$FAKE_NOW_FILE' music_on")"
export SYNC_STOP_HOOK
request_sleep
run night-sleep
has 'NOT suspending: held:music' "$ROOT/out.log" "N5 music started during the sync teardown aborts at step 7"
eq "no" "$(suspended)" "N5 ...and nothing suspends"
eq "active" "$(unit_state wall-amp-trigger.service)" "N5 ...and the detector was never stopped"
scenario n5-after
AMP_STOP_HOOK="$(hook music2 "$(declare -f music_on); ROOT='$ROOT' FAKE_NOW_FILE='$FAKE_NOW_FILE' music_on")"
export AMP_STOP_HOOK
request_sleep
run night-sleep
eq "yes" "$(suspended)" "N5 music started after the step 7 check does not hold this sleep (the stated interval)"

# ── N6 (TC-1912): the commit, the amplifier variants, and the aborts ────────
scenario n6-presence
start_sensor present
request_sleep
run night-sleep
has 'NOT suspending: someone was seen at the final look' "$ROOT/out.log" "N6 a fresh presence at the commit aborts"
eq "no" "$(suspended)" "N6 ...and nothing suspends"
stop_sensor
scenario n6-control
AMP_STOP_HOOK="$(hook control "shifted-uptime > '$ROOT/run/wall-panel-renderer/control-activity'")"
export AMP_STOP_HOOK
request_sleep
run night-sleep
has 'NOT suspending: the panel was used at or after the sleep request' "$ROOT/out.log" \
    "N6 a control stamp at or after the request aborts"
scenario n6-inactive-verified
printf 'inactive' > "$UNITS/wall-amp-trigger.service"
mkdir -p "$ROOT/run/wall-amp-trigger"; printf 'OFF\n' > "$AMP_SAFE_STATE"
request_sleep
run night-sleep
eq "yes" "$(suspended)" "N6 an inactive but enabled detector with off-verified OFF does not block"
scenario n6-inactive-unverified
printf 'inactive' > "$UNITS/wall-amp-trigger.service"
request_sleep
run night-sleep
has 'NOT suspending: amplifier relay state unverified' "$ROOT/out.log" \
    "N6 an inactive detector WITHOUT off-verified blocks"
eq "no" "$(suspended)" "N6 ...and nothing suspends"
scenario n6-disabled
printf 'inactive' > "$UNITS/wall-amp-trigger.service"; rm -f "$UNITS/wall-amp-trigger.service.enabled"
request_sleep
run night-sleep
eq "yes" "$(suspended)" "N6 a disabled detector does not block"
eq "disabled" "$(tr -d '[:space:]' < "$ROOT/run/wall-occupancy/amp-state")" "N6 ...and amp-state says disabled"
scenario n6-suspend-fails
printf 'active' > "$UNITS/wall-sync.service"
printf '40' > "$ROOT/sys/class/backlight/intel_backlight/brightness"   # lit: no camera case
SUSPEND_FAIL=1; export SUSPEND_FAIL
request_sleep
run night-sleep
has 'NOT suspending: systemctl suspend failed' "$ROOT/out.log" "N6 a failing systemctl suspend aborts"
eq "active" "$(unit_state wall-amp-trigger.service)" "N6 ...and restores the amplifier detector"
grep -qx 'start --no-block wall-sync.service' "$SYSTEMCTL_LOG" && pass "N6 ...and the sync that was running" \
    || fail "N6 the running sync was not restored"
grep -qx 'start wall-sync-frame.timer' "$SYSTEMCTL_LOG" && pass "N6 ...and the frame timer" \
    || fail "N6 the frame timer was not restored"
# No camera, lit screen (Sol, fix round 1): the attempt turned the screen off
# before the suspend call, and the abort must light it again at its level.
off_line="$(grep -n 'backlight off (' "$ROOT/out.log" | head -1 | cut -d: -f1)"
abort_line="$(grep -n 'NOT suspending: systemctl suspend failed' "$ROOT/out.log" | head -1 | cut -d: -f1)"
[ -n "$off_line" ] && [ -n "$abort_line" ] && [ "$off_line" -lt "$abort_line" ] \
    && pass "N6 (no camera) the screen was turned off before the suspend call" \
    || fail "N6 (no camera) the screen was not turned off before the suspend call"
eq "40" "$(brightness)" "N6 (no camera) ...and the abort lit it again at the level it had"
scenario n6-dark-nocam
SUSPEND_FAIL=1; export SUSPEND_FAIL
request_sleep
run night-sleep
has 'NOT suspending: systemctl suspend failed' "$ROOT/out.log" "N6 (no camera, already dark) the failing suspend aborts"
eq "0" "$(brightness)" "N6 (no camera, already dark) ...and the abort lights nothing it did not darken"
scenario n6-hold
printf '40' > "$ROOT/sys/class/backlight/intel_backlight/brightness"
printf '%s' "$(( $(uptime_s) + 5 ))" > "$ROOT/run/wall-occupancy/power-button-hold"
request_sleep
run night-sleep
has 'NOT suspending: the screen could not be turned off for a sleep without a working camera' "$ROOT/out.log" \
    "N6 the no-camera backlight-off refused by the power-button hold aborts"
eq "40" "$(brightness)" "N6 ...the warning stays lit"
eq "active" "$(unit_state wall-amp-trigger.service)" "N6 ...and the amplifier detector is restored"
eq "no" "$(suspended)" "N6 ...and nothing suspends"
scenario n6-door
SYSTEMCTL_STOP_FAIL=1; export SYSTEMCTL_STOP_FAIL
request_sleep
run night-sleep
has 'NOT suspending: the Door broker could not be stopped' "$ROOT/out.log" "N6 a failed Door stop aborts"
scenario n6-norequest
run night-sleep
has 'NOT suspending: no current sleep request' "$ROOT/out.log" "N6 night-sleep without a request does nothing"
eq "NONE" "$(armed_at)" "N6 ...and arms nothing"

# ── N7 (TC-1913): wake arms stamp first; the late-wake diagnostic ──────────
scenario n7-stamp-first
( flock 9; sleep 6 ) 9>>"$ROOT/run/wall-occupancy/power.lock" &
holder=$!
sleep 0.5
run touch-wake POWER_LOCK_WAIT=1
eq "75" "$?" "N7 touch-wake under a held lock declines with 75"
[ -s "$ROOT/run/wall-occupancy/wake-requested" ] && pass "N7 ...having written wake-requested BEFORE waiting" \
    || fail "N7 wake-requested was not written before the lock wait"
eq "0" "$(brightness)" "N7 ...and wrote no backlight"
run sensor-wake POWER_LOCK_WAIT=1
eq "75" "$?" "N7 sensor-wake now takes the power lock and declines with 75 too"
kill "$holder" 2>/dev/null; wait "$holder" 2>/dev/null
run sensor-wake
eq "0" "$?" "N7 sensor-wake with the lock free exits 0"
eq "60" "$(brightness)" "N7 ...and restores the remembered level"
# fresh_second — wait for the start of an uptime second, so a short run stays
# inside it and "the same second" is a fact rather than a race.
fresh_second() {
    local i
    for i in $(seq 40); do
        awk '{split($1, t, "."); exit (t[2] + 0 < 25 ? 0 : 1)}' /proc/uptime && return 0
        sleep 0.03
    done
}
late() {   # late SUSPEND_OFFSET [RESUME_OFFSET] — offsets from now, in seconds
    local attempt t0
    for attempt in 1 2 3; do
        scenario "n7-late-$1"
        fresh_second
        t0="$(uptime_s)"
        printf '%s' "$(( t0 - $1 ))" > "$ROOT/run/wall-occupancy/suspend-requested"
        [ -n "${2:-}" ] && printf '%s' "$(( t0 - $2 ))" > "$ROOT/run/wall-occupancy/last-resume"
        run power-button-wake
        [ "$(uptime_s)" = "$t0" ] && return 0
    done
    echo "  NOTE: the second rolled over in all three attempts; the assertion below may name the next second"
}
late 2
has 'wake landed 2 s after suspend was requested; the panel may sleep lit' "$ROOT/out.log" \
    "N7 a wake two seconds after suspend-requested journals 'after'"
late 0
has 'wake landed in the second suspend was requested' "$ROOT/out.log" \
    "N7 a wake in the same second journals 'in the second'"
late 30 20
hasnt 'wake landed' "$ROOT/out.log" "N7 a wake before suspend was requested (since resumed from) journals nothing"
scenario n7-none
run touch-wake
hasnt 'wake landed' "$ROOT/out.log" "N7 a wake with no suspend requested at all journals nothing"

# ── N8 (TC-1914): every resume ───────────────────────────────────────────────
scenario n8-dark
printf '100' > "$ROOT/sys/class/backlight/intel_backlight/brightness"   # firmware restored max
printf 'active\n' > "$ROOT/run/wall-occupancy/amp-state"
printf 'inactive' > "$UNITS/wall-amp-trigger.service"
start_sensor absent
run resumed
eq "0" "$(brightness)" "N8 KEEP_AWAKE=true: a restored maximum is written back to 0"
has 'backlight 0' "$ROOT/out.log" "N8 ...and read back (the summary says 0)"
eq "60" "$(cat "$ROOT/run/wall-occupancy/backlight.prev")" "N8 ...keeping the level remembered before the night"
[ -s "$ROOT/run/wall-occupancy/last-resume" ] && pass "N8 the resume stamp is written" || fail "N8 no last-resume"
eq "active" "$(unit_state wall-amp-trigger.service)" "N8 amp-state active: the detector is started"
[ -e "$ROOT/run/wall-occupancy/amp-state" ] && fail "N8 amp-state was not consumed" \
    || pass "N8 amp-state is deleted afterwards"
has 'camera capturing' "$ROOT/out.log" "N8 a capturing camera is reported and not restarted"
hasnt '^restart wall-sensors' "$SYSTEMCTL_LOG" "N8 ...no wall-sensors restart"
has 'resumed (other)' "$ROOT/out.log" "N8 a resume at 23:00 with no consumed alarm is 'other'"
stop_sensor
scenario n8-lit
camera_config false
run resumed
eq "60" "$(brightness)" "N8 KEEP_AWAKE=false: the screen is lit (LOCKED) at the remembered level"
scenario n8-inactive
printf 'inactive\n' > "$ROOT/run/wall-occupancy/amp-state"
printf 'inactive' > "$UNITS/wall-amp-trigger.service"
camera_config false
run resumed
eq "inactive" "$(unit_state wall-amp-trigger.service)" "N8 amp-state inactive: the detector is left alone"
[ -e "$ROOT/run/wall-occupancy/amp-state" ] && fail "N8 amp-state (inactive) was not consumed" \
    || pass "N8 ...and amp-state is still consumed"
scenario n8-absent
printf 'inactive' > "$UNITS/wall-amp-trigger.service"
camera_config false
run resumed
eq "active" "$(unit_state wall-amp-trigger.service)" \
    "N8 no amp-state (a suspend night-sleep did not start): an enabled detector is started"
grep -qx 'start wall-amp-trigger.service' "$SYSTEMCTL_LOG" && pass "N8 ...by the resume" \
    || fail "N8 the resume did not start the detector"
scenario n8-wake-after
( flock 9; sleep 1.5; uptime_s > "$ROOT/run/wall-occupancy/wake-requested"; \
  printf '45' > "$ROOT/sys/class/backlight/intel_backlight/brightness" ) 9>>"$ROOT/run/wall-occupancy/power.lock" &
holder=$!
sleep 0.3
run resumed
wait "$holder" 2>/dev/null
eq "45" "$(brightness)" "N8 a wake stamped after last-resume: the backlight is left as it is"
has 'backlight left lit' "$ROOT/out.log" "N8 ...and the summary says so"
# THE RESUME BOUNDARY (Sol, fix round 1). The helper can light the screen after
# the resume but BEFORE wall-resume.service starts; that wake is stamped before
# the handler's own stamp and must still count. The boundary is when the
# machine went to sleep (the wall-sleep-entered hook), not the handler's start.
resume_case() {   # resume_case NAME ENTERED_AGO WAKE_AGO [PREVIOUS_RESUME_AGO] [LEVEL]
    scenario "n8-boundary-$1"
    local now
    now="$(uptime_s)"
    [ "$2" != - ] && printf '%s\n' "$(( now - $2 ))" > "$ROOT/run/wall-occupancy/sleep-entered"
    printf '%s\n' "$(( now - $3 ))" > "$ROOT/run/wall-occupancy/wake-requested"
    printf '%s\n' "$(( now - $3 ))" > "$ROOT/run/wall-occupancy/last-wake"
    [ -n "${4:-}" ] && printf '%s\n' "$(( now - $4 ))" > "$ROOT/run/wall-occupancy/last-resume"
    printf '%s' "${5:-45}" > "$ROOT/sys/class/backlight/intel_backlight/brightness"
    run resumed
}
resume_case early 10 2
eq "45" "$(brightness)" "N8 a wake BEFORE the handler's stamp but after the machine slept leaves the screen lit"
has 'backlight left lit' "$ROOT/out.log" "N8 ...and the summary says so"
# TC-2293: the request may be stamped before its writer has lit the screen.
resume_case floor 10 2 "" 1
eq "60" "$(brightness)" "TC-2293 a pending wake lifts the floor to the remembered level"
has 'backlight left lit (restored from resume floor for a wake after sleep began); amplifier ' "$ROOT/out.log" \
    "TC-2293 the resume summary names the floor recovery and keeps the left lit prefix"
resume_case zero 10 2 "" 0
eq "0" "$(brightness)" "TC-2293 a pending wake at zero leaves brightness alone"
resume_case before 10 20
eq "0" "$(brightness)" "N8 a wake from before the machine slept does not: DISPLAY_OFF"
resume_case stale 50 20 30
eq "0" "$(brightness)" "N8 a sleep-entered stamp older than the previous resume is not this night's boundary"
has 'no record of when this sleep began' "$ROOT/out.log" "N8 ...and the fallback says so"
scenario n8-boundary-suspend-requested
printf '%s\n' "$(( $(uptime_s) - 10 ))" > "$ROOT/run/wall-occupancy/suspend-requested"
printf '%s\n' "$(( $(uptime_s) - 2 ))" > "$ROOT/run/wall-occupancy/wake-requested"
printf '45' > "$ROOT/sys/class/backlight/intel_backlight/brightness"
run resumed
eq "45" "$(brightness)" "N8 without the hook's stamp, night-sleep's suspend-requested is the boundary"
# The hook still stamps uptime seconds atomically at pre only.
scenario n8-hook
PANEL_POWER_TEST_ROOT="$ROOT" sh "$DIR/wall-sleep-entered" post
[ -e "$ROOT/run/wall-occupancy/sleep-entered" ] && fail "N8 the hook wrote a stamp at post" \
    || pass "N8 the hook writes nothing at post"
before="$(awk '{print int($1)}' /proc/uptime)"   # the REAL clock, as the hook reads it
PANEL_POWER_TEST_ROOT="$ROOT" sh "$DIR/wall-sleep-entered" pre
stamp="$(cat "$ROOT/run/wall-occupancy/sleep-entered" 2>/dev/null)"
[ -n "$stamp" ] && [ "$stamp" -ge "$before" ] && [ "$stamp" -le "$(awk '{print int($1)}' /proc/uptime)" ] \
    && pass "N8 the hook stamps the uptime second at pre ($stamp)" || fail "N8 the hook's pre stamp is '$stamp'"
eq "" "$(ls -A "$ROOT/run/wall-occupancy" | grep -v '^sleep-entered$\|^backlight.prev$')" "N8 ...and leaves no temp file"
rm -rf "$ROOT/run/wall-occupancy"
PANEL_POWER_TEST_ROOT="$ROOT" sh "$DIR/wall-sleep-entered" pre
eq "0" "$?" "N8 with no run directory the hook exits 0 and never blocks a suspend"
scenario n8-camera
start_sensor blind
run resumed RESUME_CAMERA_WAIT_S=1
eq "1" "$(grep -c '^restart wall-sensors.service' "$SYSTEMCTL_LOG")" \
    "N8 a camera not capturing after the wait gets EXACTLY one wall-sensors restart"
has 'camera restarted (was failed)' "$ROOT/out.log" "N8 ...and the summary names what it saw"
stop_sensor
scenario n8-rtc
at '2026-11-21 06:55' > "$FAKE_NOW_FILE"
mkdir -p "$FAKE_RTC_DIR/rtc0"; : > "$FAKE_RTC_DIR/rtc0/wakealarm"   # consumed by the wake
camera_config false
run resumed
has 'resumed (rtc)' "$ROOT/out.log" "N8 an empty wakealarm at 06:55 is the RTC wake"

# Resume floor (TC-2290 through TC-2292).
floor_scenario() {
    scenario "$1"
    COUNT="$ROOT/sys/power/suspend_stats/success"
    MARKER="$ROOT/run/wall-occupancy/resume-floor"
    DEVICE="$ROOT/sys/class/backlight/intel_backlight"
    mkdir -p "$(dirname "$COUNT")"
    printf '7\n' > "$COUNT"
}
run_floor_hook() {
    PANEL_POWER_TEST_ROOT="$ROOT" sh "$DIR/wall-sleep-entered" "$1" > "$ROOT/hook.log" 2>&1
}
no_floor_marker() {
    eq "" "$(find "$ROOT/run" -name '*resume-floor*')" "$1"
}
# Seed post independently of pre so each post assertion tests only its own path.
pending_floor() {
    floor_scenario "$1"
    printf '1\n' > "$DEVICE/brightness"
    printf '7\n%s\n' "$DEVICE" > "$MARKER"
}

floor_scenario floor-pre
second="$ROOT/sys/class/backlight/second"
mkdir "$second"
printf '0\n' > "$second/brightness"
printf '100\n' > "$second/max_brightness"
printf '0\n' > "$DEVICE/actual_brightness"
printf '1\n' > "$second/actual_brightness"
chmod a-r "$second/actual_brightness"
run_floor_hook pre
eq "1" "$(brightness)" "TC-2290 pre floors a dark backlight"
eq "1" "$(cat "$second/brightness")" "TC-2290 pre floors every dark backlight"
eq "$(printf '7\n%s\n%s' "$DEVICE" "$second")" "$(cat "$MARKER" 2>/dev/null)" "TC-2290 marker records the count and every floored directory"
has '^\[wall-sleep\] resume floor: .*intel_backlight 0 -> 1 before suspend (actual 0)$' "$ROOT/hook.log" "TC-2290 pre journals the floor and actual hardware readback"
has '^\[wall-sleep\] resume floor: .*second 0 -> 1 before suspend (actual unknown)$' "$ROOT/hook.log" "TC-2290 pre journals unknown for unreadable actual brightness"
eq "1" "$(find "$ROOT/run" -name '*resume-floor*' | wc -l)" "TC-2290 pre leaves only the committed marker"

floor_scenario floor-lit
printf '60\n' > "$DEVICE/brightness"
run_floor_hook pre
eq "60" "$(brightness)" "TC-2290 pre leaves a lit backlight alone"
no_floor_marker "TC-2290 pre writes no marker for a lit display"

for invalid in missing '7 extra'; do
    floor_scenario floor-bad-count
    if [ "$invalid" = missing ]; then rm "$COUNT"; else printf '%s\n' "$invalid" > "$COUNT"; fi
    run_floor_hook pre
    eq "0" "$(brightness)" "TC-2290 pre skips with $invalid suspend count"
    no_floor_marker "TC-2290 no marker with $invalid suspend count"
    has '^\[wall-sleep\] resume floor: skipped.*suspend_stats/success' "$ROOT/hook.log" "TC-2290 pre explains the $invalid count"
done

floor_scenario floor-bad-readback
# Simulate the sysfs readback returning a different level after the write.
cat > "$BIN/cat" <<'EOF'
#!/bin/sh
value=$(/bin/cat "$@") || exit $?
case "$1:$value" in */brightness:1) value=2 ;; esac
printf '%s\n' "$value"
EOF
chmod +x "$BIN/cat"
run_floor_hook pre
rm "$BIN/cat"
eq "0" "$(brightness)" "TC-2290 pre rolls back a rejected floor"
no_floor_marker "TC-2290 pre records no device with a rejected floor"
has 'back to 0 (level 1 readback failed)' "$ROOT/hook.log" "TC-2290 pre journals the rejected readback"

floor_scenario floor-publish-failure
# The stamp rename still succeeds. Imitate a failed rename of only the marker.
cat > "$BIN/mv" <<'EOF'
#!/bin/sh
case "$3" in */resume-floor) exit 1 ;; esac
exec /bin/mv "$@"
EOF
chmod +x "$BIN/mv"
run_floor_hook pre
rm "$BIN/mv"
eq "0" "$(brightness)" "TC-2290 pre rolls back when the marker cannot be published"
no_floor_marker "TC-2290 pre cleans up after the marker publish failure"

floor_scenario floor-no-run
rm -r "$ROOT/run/wall-occupancy"
run_floor_hook pre
eq "0" "$?" "TC-2290 pre exits 0 with the run directory missing"
eq "0" "$(brightness)" "TC-2290 pre leaves brightness alone without a rollback directory"
run_floor_hook post
eq "0" "$?" "TC-2291 post exits 0 with the run directory missing"

floor_scenario floor-no-backlight
rm -r "$ROOT/sys/class/backlight"
run_floor_hook pre
eq "0" "$?" "TC-2290 pre exits 0 with the backlight tree missing"
no_floor_marker "TC-2290 pre leaves no marker without a backlight tree"

pending_floor floor-unchanged
run_floor_hook post
eq "0" "$(brightness)" "TC-2291 post rolls back on an unchanged count"
has '^\[wall-sleep\] resume floor: .*back to 0.*unchanged' "$ROOT/hook.log" "TC-2291 rollback explains the unchanged count"
no_floor_marker "TC-2291 post removes the failed-suspend marker"

pending_floor floor-unreadable
rm "$COUNT"
run_floor_hook post
eq "0" "$(brightness)" "TC-2291 post rolls back on an unreadable count"
has '^\[wall-sleep\] resume floor: .*back to 0.*unreadable' "$ROOT/hook.log" "TC-2291 rollback explains the unreadable count"
no_floor_marker "TC-2291 post removes the unreadable-count marker"

pending_floor floor-increased
printf '8\n' > "$COUNT"
run_floor_hook post
eq "1" "$(brightness)" "TC-2291 post leaves the floor on a real resume"
no_floor_marker "TC-2291 post removes the real-resume marker"

pending_floor floor-relit
printf '60\n' > "$DEVICE/brightness"
run_floor_hook post
eq "60" "$(brightness)" "TC-2291 post leaves a device that has been lit alone"
no_floor_marker "TC-2291 post removes the marker even when another writer lit the display"

pending_floor floor-post-no-backlight
rm -r "$ROOT/sys/class/backlight"
run_floor_hook post
eq "0" "$?" "TC-2291 post exits 0 with the backlight tree missing"
no_floor_marker "TC-2291 post removes the marker even with the backlight tree missing"

scenario floor-resume-found
printf '1\n' > "$ROOT/sys/class/backlight/intel_backlight/brightness"
run resumed
eq "[wall-sleep] resume found the backlight at 1 of 100" "$(grep 'resume found the backlight' "$ROOT/out.log")" "TC-2292 resume logs the level exactly once before darkening"

scenario floor-resume-unreadable
chmod a-r "$ROOT/sys/class/backlight/intel_backlight/brightness"
camera_config false
run resumed
eq "0" "$?" "TC-2292 resume continues with an unreadable level"
eq "[wall-sleep] resume found the backlight at unknown of 100" "$(grep 'resume found the backlight' "$ROOT/out.log")" "TC-2292 an unreadable level is logged as unknown"

scenario floor-resume-missing
rm -r "$ROOT/sys/class/backlight"
camera_config false
run resumed
eq "[wall-sleep] resume found the backlight at unknown of unknown" "$(grep 'resume found the backlight' "$ROOT/out.log")" "TC-2292 a missing backlight logs two unknowns"
has 'resumed (other)' "$ROOT/out.log" "TC-2292 a missing backlight still reaches the resume summary"

# ── N9 (TC-1915): the clock edges with night sleep on ──────────────────────
for mode in observe suspend; do
    scenario "n9-start-$mode"
    write_env "NIGHT_SLEEP=$mode" SLEEP_MODE=suspend
    printf '80' > "$ROOT/sys/class/backlight/intel_backlight/brightness"
    run start
    eq "80" "$(brightness)" "N9 $mode: SLEEP_START writes no backlight"
    eq "" "$(cat "$SYSTEMCTL_LOG")" "N9 $mode: ...no Door stop, no suspend, no unit touched"
    eq "0" "$(wc -l < "$RTCWAKE_LOG" | tr -d ' ')" "N9 $mode: ...and no RTC alarm"
    has "sleep window open until 06:55 (NIGHT_SLEEP=$mode)" "$ROOT/out.log" "N9 $mode: ...one journal line"
done
scenario n9-end-detect
write_env NIGHT_SLEEP=observe
run end
eq "0" "$(brightness)" "N9 end with presence detection configured writes nothing (DISPLAY_OFF)"
scenario n9-end-nodetect
write_env NIGHT_SLEEP=observe
camera_config false
run end
eq "60" "$(brightness)" "N9 end without presence detection lights the screen (LOCKED)"

# ── N10 (TC-1916): the knobs, as every reader applies them ─────────────────
# Today's live sleep keys (before R0) and the R0 file: observe and 60.
for env_set in 'SLEEP_MODE=suspend SLEEP_END=06:45' \
               'SLEEP_MODE=suspend SLEEP_END=06:55 NIGHT_SLEEP=observe WALL_NIGHT_ABSENCE_MIN=60'; do
    scenario n10-live
    # shellcheck disable=SC2086
    write_env $env_set
    printf '80' > "$ROOT/sys/class/backlight/intel_backlight/brightness"
    run start
    eq "80" "$(brightness)" "N10 [$env_set] start writes no backlight"
    eq "no" "$(grep -q suspend "$SYSTEMCTL_LOG" && echo yes || echo no)" "N10 [$env_set] nothing calls suspend"
    has 'NIGHT_SLEEP=observe' "$ROOT/out.log" "N10 [$env_set] wall-sleep.sh reads NIGHT_SLEEP=observe"
    out="$(PANEL_POWER_TEST_ROOT="$ROOT" "$PY" -c "
import sys; sys.path.insert(0, '$DIR')
import wall_night_admission as a
s = a.load_settings(a.Path('$ENV_FILE'))
print(s.mode, s.absence_min)")"
    eq "observe 60" "$out" "N10 [$env_set] wall_night_admission reads observe and 60"
done
scenario n10-junk
write_env NIGHT_SLEEP=sometimes SLEEP_MODE=backlight
printf '80' > "$ROOT/sys/class/backlight/intel_backlight/brightness"
run start
has "NIGHT_SLEEP='sometimes' is not suspend, observe or off" "$ROOT/out.log" "N10 a malformed NIGHT_SLEEP is named"
eq "0" "$(brightness)" "N10 ...and read as off: the legacy schedule runs (SLEEP_MODE=backlight darkens)"
scenario n10-minutes
write_env NIGHT_SLEEP=observe WALL_NIGHT_ABSENCE_MIN=2
run start
has "WALL_NIGHT_ABSENCE_MIN='2' is not 5..600 minutes; using 60" "$ROOT/out.log" \
    "N10 an absence below 5 minutes falls back to 60, never to the floor"
# LEADING ZEROS (Sol, fix round 1). firstboot and the Python module read "090"
# as ninety; Bash arithmetic read it as octal - an expansion error that unwound
# night-sleep after the RTC was armed and Door stopped, with no abort - and "060"
# as 48. A wake stamped during the sync teardown makes the Bash wake check do
# the arithmetic AFTER the Python pre-check has passed.
leading_zero() {   # leading_zero MINUTES WOKEN_AGO_S
    scenario "n10-zero-$1-$2"
    write_env NIGHT_SLEEP=suspend "WALL_NIGHT_ABSENCE_MIN=$1"
    SYNC_STOP_HOOK="$(hook lastwake "printf '%s\n' \$(( \$(shifted-uptime) - $2 )) > '$ROOT/run/wall-occupancy/last-wake'")"
    export SYNC_STOP_HOOK
    request_sleep
    run night-sleep
}
for minutes in 090:90 08:8 060:60; do
    leading_zero "${minutes%%:*}" 60
    has "NOT suspending: the screen was woken less than ${minutes##*:} min ago" "$ROOT/out.log" \
        "N10 WALL_NIGHT_ABSENCE_MIN=${minutes%%:*} is ${minutes##*:} minutes in Bash too: the wake check aborts"
    eq "no" "$(suspended)" "N10 WALL_NIGHT_ABSENCE_MIN=${minutes%%:*}: ...and nothing suspends"
    hasnt 'value too great\|syntax error\|invalid number' "$ROOT/out.log" \
        "N10 WALL_NIGHT_ABSENCE_MIN=${minutes%%:*}: ...with no arithmetic error"
    eq "active" "$(unit_state wall-amp-trigger.service)" "N10 WALL_NIGHT_ABSENCE_MIN=${minutes%%:*}: ...and the abort restored what it stopped"
done
# 060 as octal is 48: a wake 50 minutes ago would then NOT abort.
leading_zero 060 3000
has 'NOT suspending: the screen was woken less than 60 min ago' "$ROOT/out.log" \
    "N10 WALL_NIGHT_ABSENCE_MIN=060 with a wake 50 min ago aborts (octal would read 48 and sleep)"
eq "no" "$(suspended)" "N10 WALL_NIGHT_ABSENCE_MIN=060 with a wake 50 min ago: ...and nothing suspends"
scenario n10-zero-stamp
# last-wake is the stamp Bash does ARITHMETIC on (night_wake_check), so it is the
# one zero-padded here, and it carries an 8 or a 9 so an octal reading is an
# error rather than a quietly different number. Old (over 300 s), so it holds
# nothing: read in decimal the sleep proceeds.
zero_stamp=$(( $(uptime_s) - 400 ))
while case "$zero_stamp" in *[89]*) false ;; *) true ;; esac; do zero_stamp=$(( zero_stamp - 1 )); done
printf '0%s\n' "$zero_stamp" > "$ROOT/run/wall-occupancy/last-wake"
printf '0%s\n' "$zero_stamp" > "$ROOT/run/wall-panel-renderer/control-activity"
write_env NIGHT_SLEEP=suspend WALL_NIGHT_ABSENCE_MIN=5
request_sleep
run night-sleep
has 'final look passed' "$ROOT/out.log" "N10 a zero-padded stamp is read in decimal (old activity, no error, sleeps)"
hasnt 'value too great\|syntax error\|invalid number' "$ROOT/out.log" "N10 ...with no arithmetic error"
scenario n10-occupancy
write_env WALL_ABSENCE_ENABLED=true SLEEP_MODE=suspend
printf '80' > "$ROOT/sys/class/backlight/intel_backlight/brightness"
run occupancy
has 'WALL_ABSENCE_ENABLED=true is ignored while NIGHT_SLEEP=observe' "$ROOT/out.log" \
    "N10 the occupancy path is forced off under night sleep, with one warning"
eq "80" "$(brightness)" "N10 ...and an occupancy tick writes nothing"

# ── N11 (TC-1917): one clock ─────────────────────────────────────────────────
# The control stamp's writer here is a stand-in that follows the shell's
# contract (contents = uptime seconds); the shell's own writer is
# OfficeWallNaglight's and is not in this repository.
one_clock() {   # one_clock NAME CONTROL_OFFSET [WALL_STEP_S]
    scenario "n11-$1"
    # Five absence minutes (300 s), so control activity 400 s old is OLD.
    write_env NIGHT_SLEEP=suspend WALL_NIGHT_ABSENCE_MIN=5
    printf '%s\n' "$(( $(uptime_s) - $2 ))" > "$ROOT/run/wall-panel-renderer/control-activity"
    [ -n "${3:-}" ] && echo $(( $(cat "$FAKE_NOW_FILE") + $3 )) > "$FAKE_NOW_FILE"
    PANEL_POWER_TEST_ROOT="$ROOT" "$PY" -c "
import sys; sys.path.insert(0, '$DIR')
import wall_night_admission as a
p = a.Paths('$ROOT')
a.write_stamp(p.stamp('sleep-requested'), a.read_uptime())"
    run night-sleep
}
one_clock old 400
has 'final look passed' "$ROOT/out.log" "N11 control activity older than the request does not abort"
one_clock same 0
has 'NOT suspending: control-recent' "$ROOT/out.log" \
    "N11 control activity in the same second as the request aborts"
one_clock stepped 400 3600
has 'final look passed' "$ROOT/out.log" "N11 a one-hour wall-clock step between activity and request changes nothing"
scenario n11-future
printf '%s\n' "$(( $(uptime_s) + 100000 ))" > "$ROOT/run/wall-panel-renderer/control-activity"
request_sleep
run night-sleep
has 'final look passed' "$ROOT/out.log" "N11 a stamp larger than the uptime (before a reboot) reads as absent"

# ── N12 (TC-1918): the test seams never come from wall.env; a root of / is refused
# (Sol, fix round 2). A decoy tree named by wall.env must stay untouched while
# the real sandbox is darkened, and a shift in wall.env must not move the clock.
scenario n12-envfile
mkdir -p "$ROOT/decoy/sys/class/backlight/intel_backlight"
printf '100' > "$ROOT/decoy/sys/class/backlight/intel_backlight/brightness"
printf '100' > "$ROOT/decoy/sys/class/backlight/intel_backlight/max_brightness"
printf '80' > "$ROOT/sys/class/backlight/intel_backlight/brightness"
write_env NIGHT_SLEEP=off SLEEP_MODE=backlight "PANEL_POWER_TEST_ROOT=$ROOT/decoy" \
          "PANEL_POWER_TEST_UPTIME_SHIFT=500000"
run start
eq "0" "$(brightness)" "N12 a PANEL_POWER_TEST_ROOT line in wall.env is ignored: the real root is darkened"
eq "100" "$(cat "$ROOT/decoy/sys/class/backlight/intel_backlight/brightness")" "N12 ...and the decoy it named is untouched"
printf '0' > "$ROOT/sys/class/backlight/intel_backlight/brightness"
run touch-wake
stamp="$(cat "$ROOT/run/wall-occupancy/last-wake" 2>/dev/null | tr -d '[:space:]')"
[ -n "$stamp" ] && [ "$stamp" -le "$(( $(uptime_s) + 60 ))" ] \
    && pass "N12 a PANEL_POWER_TEST_UPTIME_SHIFT line in wall.env does not move the clock ($stamp)" \
    || fail "N12 the wall.env shift moved the clock: last-wake '$stamp', expected about $(uptime_s)"
# Aliases of / too (Sol, fix round 3): `pwd -P` prints `//` for `//`, and
# /proc/self/root/.. resolves through /proc; the guard compares device and inode.
for root in / /. /tmp/.. // /// /proc/self/root/..; do
    scenario n12-root
    prepare_script
    PANEL_POWER_TEST_ROOT="$root" bash "$SCRIPT_UNDER_TEST" nonsense > "$ROOT/out.log" 2>&1
    eq "2" "$?" "N12 PANEL_POWER_TEST_ROOT=$root resolves to / and is refused (exit 2)"
    has 'resolves to /; refusing' "$ROOT/out.log" "N12 PANEL_POWER_TEST_ROOT=$root: ...saying so"
    hasnt 'usage:' "$ROOT/out.log" "N12 PANEL_POWER_TEST_ROOT=$root: ...before any verb runs"
done
scenario n12-unresolvable
prepare_script
PANEL_POWER_TEST_ROOT="$ROOT/does-not-exist" bash "$SCRIPT_UNDER_TEST" nonsense > "$ROOT/out.log" 2>&1
eq "2" "$?" "N12 a test root that cannot be resolved is refused (exit 2), failing closed"
has 'cannot be resolved; refusing' "$ROOT/out.log" "N12 ...saying so"
hasnt 'usage:' "$ROOT/out.log" "N12 ...before any verb runs"

printf '\n%s PASS  %s FAIL\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ] || exit 1
exit 0
