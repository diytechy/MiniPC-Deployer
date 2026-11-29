#!/usr/bin/env bash
# occupancy-power.test.sh — SN-015/SR-020 asserted on the ARTIFACTS.
#
# WHY THIS SUITE EXISTS, and it is the whole reason it is shaped this way.
# This block is made of timers, and this codebase has repeatedly learned that
# **a green timer says nothing about the thing it schedules**. `systemctl
# is-enabled wall-occupancy.timer` returning `enabled` proves that a unit file
# parses. It does not prove that any backlight went dark, that any RTC alarm was
# armed, or that a suspend would ever fire — and every one of those is a
# requirement here.
#
# So nothing below asserts an exit code as evidence of behaviour. Each check
# runs the REAL `wall-sleep.sh` against:
#   * a fake sysfs backlight tree — asserted by READING BACK the integer that
#     ended up in `brightness`;
#   * a fake `rtcwake` on PATH that RECORDS its argv — asserted by taking the
#     `-t <epoch>` it was actually given and converting it back to a wall-clock
#     time, which must be 06:45;
#   * a fake `systemctl` that RECORDS `suspend` — so "would the machine actually
#     have suspended" is a file that exists or does not.
#
# HERMETIC: a temp directory, three shims on PATH, and a python3 shim pointing at
# whatever python this box has. No unit is installed, no daemon started, no real
# backlight, RTC or suspend is touched — `systemctl` is never the real one.
#
# WHAT IT LOCKS
#   A1  detection OFF: an occupancy tick writes NOTHING (no dim, no suspend),
#       however long the absence — the SLEEP_START schedule stands unchanged
#   A2  detection OFF: the 22:00 `start` still arms the RTC and suspends, and
#       the alarm it arms is 06:45 — the SINGLE SLEEP_END default that both
#       power paths now share (Owner ruling 2026-09-09)
#   A3  detection ON, present, inside the on-period: the backlight is ON and NO
#       suspend was ever recorded — the walk-in needs no resume because nothing
#       ever suspended
#   A4  detection ON, absent 10 h INSIDE the on-period: brightness 0 and still
#       no suspend — the on-period is a hard gate, not a longer timer
#   A5  detection ON, absent 61 min OUTSIDE it: brightness 0, suspend recorded,
#       and the armed alarm resolves to 06:45
#   A6  detection ON, absent 30 min OUTSIDE it: brightness 0, no suspend
#   A7  SN-013 S3 edge: rtcwake CANNOT arm -> NO suspend recorded and the
#       backlight is 0 (the L1 degrade), on the occupancy path too
#   A8  SN-013 mains blip: tmpfs lost the absence clock -> no suspend, and the
#       clock restarts from now
#   A9  no presence writer at all -> reads as PRESENT: lit, awake, no suspend,
#       at 03:00, with an ancient absence clock sitting right there
#   A10 detection ON: the 22:00 boundary hands over instead of suspending a
#       panel somebody is standing at
#   A11 Only wall-sleep.sh owns display policy and requests suspend. The
#       system-sleep hook can park and roll back the floor (LLR-1780).
#       The audit rejects other writers and counts one decider call per tick.
#   A12 ONE KNOB, asserted BEHAVIOURALLY: a single SLEEP_END line in wall.env is
#       the value the decider gates the on-period on AND the value the alarm is
#       armed for, in the same run; no other variable anywhere in the wall
#       tree carries a wall-clock time; and ONE knob means ONE default —
#       each script declares exactly one, and both declare the same one
#   A13 an absence that BEGAN inside the on-period does not suspend the moment
#       the boundary passes — the hour must be an hour spent OUTSIDE it
#   A14 a truncated absence clock ("1") is not five decades of absence
#   A15 a presence file whose observedAt is NaN is malformed, not fresh
#   A16 an rtcwake that exits 0 having programmed NOTHING is not an armed alarm
#   A17 the RTC frame is established, not asserted: -u for a UTC RTC, -l for a
#       LOCAL one, and the alarm verifies in both
#   A18 the alarm is the NEXT LOCAL OCCURRENCE of the wake time, so it is still
#       06:45 across a DST boundary and not 05:45
#   A19 a backlight that cannot be turned off blocks the suspend
#   A20 Door stop failure blocks backlight-off and suspend before either side
#       effect, and a hung stop is cut off by the shipped teardown ceiling
#   A21 amplifier OFF failure blocks suspend; successful suspend restarts its
#       detector after resume (the LCUS-2 relay itself latches across port close)
#
# Usage: bash occupancy-power.test.sh
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DIR="$(cd "$HERE/.." && pwd)"
SLEEP_SH="$DIR/wall-sleep.sh"
DECIDER="$DIR/wall-occupancy.py"
SENSOR_POLICY="$DIR/wall-sensor-power-policy.py"
ENV_EXAMPLE="$DIR/wall.env.example"
for f in "$SLEEP_SH" "$DECIDER" "$SENSOR_POLICY" "$ENV_EXAMPLE"; do
    [ -f "$f" ] || { echo "FATAL: $f not found"; exit 2; }
done
PY="$(command -v python3 || command -v python)"
[ -n "$PY" ] || { echo "FATAL: no python3"; exit 2; }
# Captured BEFORE $BIN goes on PATH, so the date shim below can delegate to the
# real one without recursing into itself.
REAL_DATE="$(command -v date)"
[ -n "$REAL_DATE" ] || { echo "FATAL: no date"; exit 2; }

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
PASS=0; FAIL=0
pass() { PASS=$((PASS + 1)); printf '  PASS  %s\n' "$*"; }
fail() { FAIL=$((FAIL + 1)); printf '  FAIL  %s\n' "$*"; }
eq() {  # eq EXPECTED ACTUAL LABEL
    if [ "$1" = "$2" ]; then pass "$3"; else fail "$3 (expected '$1', got '$2')"; fi
}

# ── the fakes ────────────────────────────────────────────────────────────────
# Each one RECORDS what it was asked to do into a file. That recording is the
# evidence; the scripts' exit codes are not.
BIN="$TMP/bin"
mkdir -p "$BIN"

cat > "$BIN/systemctl" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "\$SYSTEMCTL_LOG"
case "\$*" in
    "stop wall-door-stream.service")
        [ -n "\${SYSTEMCTL_STOP_SLEEP:-}" ] && sleep "\$SYSTEMCTL_STOP_SLEEP"
        [ -n "\${SYSTEMCTL_STOP_FAIL:-}" ] && exit 1
        ;;
    "stop wall-amp-trigger.service")
        [ -n "\${SYSTEMCTL_AMP_STOP_FAIL:-}" ] && exit 1
        mkdir -p "\$(dirname "\$AMP_SAFE_STATE")"
        printf 'OFF\n' > "\$AMP_SAFE_STATE"
        ;;
esac
exit 0
EOF

# rtcwake records its argv AND — this is the part that matters after the review
# — PROGRAMS THE FAKE RTC, exactly as the kernel would: the wakealarm node holds
# seconds-since-epoch computed as if the RTC were UTC, so a `-l` arming lands
# shifted by the local UTC offset. Without this the fake was indistinguishable
# from a firmware that returns 0 and programs nothing, which is precisely the
# failure A16 now reproduces via RTCWAKE_SILENT_NOOP.
#   RTCWAKE_FAIL         — a non-zero exit (SN-013's "cannot even be ARMED", A7)
#   RTCWAKE_SILENT_NOOP  — exit 0, no alarm programmed (A16)
cat > "$BIN/rtcwake" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "\$RTCWAKE_LOG"
# RTCWAKE_HOOK — a script run from INSIDE suspend_now, after the decision was
# taken and before the last look. It is how A24 puts a real touch wake into the
# decide-and-act window at a deterministic instant instead of racing a sleep.
[ -n "\${RTCWAKE_HOOK:-}" ] && "\$RTCWAKE_HOOK"
[ -n "\${RTCWAKE_FAIL:-}" ] && exit 1
if [ -z "\${RTCWAKE_SILENT_NOOP:-}" ] && [ -n "\${FAKE_RTC_DIR:-}" ]; then
    epoch=""; frame="-u"
    while [ \$# -gt 0 ]; do
        case "\$1" in
            -t) epoch="\$2"; shift ;;
            -l) frame="-l" ;;
            -u) frame="-u" ;;
        esac
        shift
    done
    if [ -n "\$epoch" ]; then
        if [ "\$frame" = "-l" ]; then
            z="\$("$REAL_DATE" -d "@\$epoch" +%z)"
            epoch=\$(( epoch + \${z:0:1}1 * (10#\${z:1:2} * 3600 + 10#\${z:3:2} * 60) ))
        fi
        mkdir -p "\$FAKE_RTC_DIR/rtc0"
        printf '%s\n' "\$epoch" > "\$FAKE_RTC_DIR/rtc0/wakealarm"
    fi
fi
exit 0
EOF

# timedatectl — systemd's answer to "is the RTC in local time", which is the
# FIRST thing wall-sleep.sh asks. FAKE_LOCAL_RTC drives it (default: no, the
# stock Ubuntu configuration this image actually ships).
cat > "$BIN/timedatectl" <<EOF
#!/usr/bin/env bash
# FAKE_NO_TIMEDATECTL makes it answer nothing, which is how the /etc/adjtime
# fallback gets exercised on a box where timedatectl is nonetheless present.
if [ -z "\${FAKE_NO_TIMEDATECTL:-}" ]; then
    case "\$*" in
        *LocalRTC*) printf '%s\n' "\${FAKE_LOCAL_RTC:-no}"; exit 0 ;;
    esac
fi
exit 1
EOF

# date — a passthrough EXCEPT when FAKE_NOW is set, when the three "what time is
# it" forms answer from that fixed epoch instead. Every conversion form is
# delegated untouched, so the arithmetic under test is the real date(1)'s. This
# is what makes the DST case (A18) a deterministic assertion rather than a note
# to re-run the suite in November.
cat > "$BIN/date" <<EOF
#!/usr/bin/env bash
if [ -n "\${FAKE_NOW:-}" ] && [ \$# -eq 1 ]; then
    case "\$1" in
        +%s) printf '%s\n' "\$FAKE_NOW"; exit 0 ;;
        +%F|+%H|+%M|+%H:%M) exec "$REAL_DATE" -d "@\$FAKE_NOW" "\$1" ;;
    esac
fi
exec "$REAL_DATE" "\$@"
EOF

# python3 records the argv it was handed as well, so "the decider was called
# once, with THESE knobs" is a counted fact rather than a grep of the source.
cat > "$BIN/python3" <<EOF
#!/usr/bin/env bash
[ -n "\${PY3_LOG:-}" ] && printf '%s\n' "\$*" >> "\$PY3_LOG"
exec "$PY" "\$@"
EOF
chmod +x "$BIN/systemctl" "$BIN/rtcwake" "$BIN/python3" "$BIN/timedatectl" "$BIN/date"
export PATH="$BIN:$PATH"

# ── the sandbox one scenario runs in ─────────────────────────────────────────
# scenario NAME — build a fresh fake root and return its path in $ROOT.
# The backlight starts LIT at 100 so "off" is a change we can see, not a value
# that was already there. That distinction matters: a check that only asserts
# `brightness == 0` against a tree initialised to 0 asserts nothing.
scenario() {
    ROOT="$TMP/$1"
    rm -rf "$ROOT"
    mkdir -p "$ROOT/sys/class/backlight/intel_backlight" "$ROOT/run" "$ROOT/etc" "$ROOT/var/lib/wall-sensors"
    printf '100' > "$ROOT/sys/class/backlight/intel_backlight/brightness"
    printf '100' > "$ROOT/sys/class/backlight/intel_backlight/max_brightness"
    SYSTEMCTL_LOG="$ROOT/systemctl.log"; : > "$SYSTEMCTL_LOG"
    RTCWAKE_LOG="$ROOT/rtcwake.log";     : > "$RTCWAKE_LOG"
    PY3_LOG="$ROOT/python3.log";         : > "$PY3_LOG"
    # Where the fake rtcwake programs its alarm — the same tree wall-sleep.sh
    # reads it back from, so "armed" is one artifact written by one actor and
    # read by another, not a shared variable.
    FAKE_RTC_DIR="$ROOT/sys/class/rtc"
    AMP_SAFE_STATE="$ROOT/run/wall-amp-trigger/off-verified"
    export SYSTEMCTL_LOG RTCWAKE_LOG PY3_LOG FAKE_RTC_DIR AMP_SAFE_STATE
    unset RTCWAKE_FAIL RTCWAKE_SILENT_NOOP FAKE_LOCAL_RTC FAKE_NOW FAKE_NO_TIMEDATECTL RTCWAKE_HOOK
    unset SYSTEMCTL_STOP_FAIL SYSTEMCTL_STOP_SLEEP SYSTEMCTL_AMP_STOP_FAIL
    ENV_FILE="$ROOT/etc/wall.env"
    PRESENCE_FILE="$ROOT/run/presence.json"
    printf '%s\n' '{"schemaVersion":2,"cameraConsentVersion":1,"cameraEnabled":false,"presenceFace":false,"presenceMotion":false,"faceLoginEnabled":false,"bluetoothEnabled":false}' \
        > "$ROOT/var/lib/wall-sensors/config.json"
}

# write_env KEY=VALUE... — the panel's wall.env for this scenario.
#
# EVERY SCENARIO IN THIS SUITE IS THE LEGACY POWER PATH, so each wall.env gets
# NIGHT_SLEEP=off unless the scenario names a mode itself. Since Sleep B an
# absent NIGHT_SLEEP means `observe` (no 22:00 suspend, the occupancy path
# forced off); `off` is "today's sleep schedule", and this whole suite passing
# under it is the design's "NIGHT_SLEEP=off reproduces today's start/end
# commands" test (TC-1904). Night sleep itself is night-sleep.test.sh.
write_env() {
    : > "$ENV_FILE"
    printf '%s\n' "$@" >> "$ENV_FILE"
    case " $* " in *" NIGHT_SLEEP="*) ;; *) printf 'NIGHT_SLEEP=off\n' >> "$ENV_FILE" ;; esac
    printf 'WALL_PRESENCE_FILE=%s\n' "$PRESENCE_FILE" >> "$ENV_FILE"
}

# presence absent|present [AGE_MS] — write the IF-012 signal file.
presence() {
    local age="${2:-0}"
    "$PY" - "$PRESENCE_FILE" "$1" "$age" <<'PYEOF'
import json, sys, time
path, state, age_ms = sys.argv[1], sys.argv[2], int(sys.argv[3])
with open(path, "w", encoding="utf-8") as fh:
    json.dump({"schemaVersion": 1, "presence": state,
               "observedAt": int(time.time() * 1000) - age_ms,
               "ttlMs": 30000, "source": "occupancy-power.test.sh"}, fh)
PYEOF
}

# absent_for MINUTES — pre-seed the absence clock as if absence began then.
absent_for() {
    mkdir -p "$ROOT/run/wall-occupancy"
    printf '%s' "$(( $(date +%s) - $1 * 60 ))" > "$ROOT/run/wall-occupancy/absent-since"
}

# run VERB — the REAL script, in this sandbox.
#
# THE ONE THING THE SANDBOX CHANGES, and why it is safe: wall-sleep.sh reads its
# config from the hard-coded /etc/wall-panel/wall.env, which no test may create
# or touch. So the suite rewrites exactly that ONE assignment line to point at a
# temp wall.env, and A0 below asserts that the rewrite is a one-line diff — the
# decision, the backlight write, arm_rtc and the suspend are the shipped bytes.
# It is re-derived from the tracked file on every call, so it can never be a
# stale copy of a script that has since changed.
SCRIPT_UNDER_TEST="$TMP/wall-sleep.under-test.sh"
prepare_script() {
    # ONE substitution, on the single ENV_FILE assignment line, so the sandbox
    # can point the real logic at a temp wall.env. Everything else — the
    # decision, the backlight write, arm_rtc, the suspend — is the shipped code
    # byte for byte. Asserted below (A0) so this cannot quietly become a rewrite.
    sed 's|^ENV_FILE="/etc/wall-panel/wall.env"$|ENV_FILE="'"$ENV_FILE"'"|' \
        "$SLEEP_SH" > "$SCRIPT_UNDER_TEST"
    # The decider goes NEXT TO the script, which is the fallback location
    # wall-sleep.sh already looks in when /usr/local/sbin has no copy. Nothing
    # is patched to find it — and leaving it out is not a subtle failure either:
    # the script says so in three lines and does nothing, which is how this very
    # omission surfaced while writing this suite.
    cp "$DECIDER" "$(dirname "$SCRIPT_UNDER_TEST")/wall-occupancy.py"
    cp "$SENSOR_POLICY" "$(dirname "$SCRIPT_UNDER_TEST")/wall-sensor-power-policy.py"
    grep -q "^ENV_FILE=\"$ENV_FILE\"$" "$SCRIPT_UNDER_TEST"
}
run() {
    prepare_script || { fail "could not point the script at the sandbox wall.env"; return 1; }
    PANEL_POWER_TEST_ROOT="$ROOT" bash "$SCRIPT_UNDER_TEST" "$1" >"$ROOT/out.log" 2>&1
}

brightness() { cat "$ROOT/sys/class/backlight/intel_backlight/brightness"; }
suspended()  { grep -qx 'suspend' "$SYSTEMCTL_LOG" && echo yes || echo no; }
# The armed alarm, converted BACK to a wall-clock time. This is the artifact
# assertion the trap in §8 is about: not "rtcwake was called", but "the epoch it
# was handed is 06:45".
armed_hhmm() {
    local epoch
    epoch="$(grep -o -- '-t [0-9]\+' "$RTCWAKE_LOG" | tail -1 | awk '{print $2}')"
    [ -n "$epoch" ] || { echo "NONE"; return; }
    date -d "@$epoch" +%H:%M
}
# The flag rtcwake was actually given for the RTC's frame — the finding that
# started this round was that it was always `-l`.
armed_frame() {
    grep -o -- '-[lu] ' "$RTCWAKE_LOG" | tail -1 | tr -d ' \n'
}
decider_calls() {
    # `grep -c` PRINTS 0 and EXITS 1 on no match, so a bare `|| echo 0` emits
    # two lines and every zero-count assertion compares against "0\n0". Only a
    # case that expects zero can see it — A23 is the first one.
    local count
    count="$(grep -c 'wall-occupancy.py' "$PY3_LOG" 2>/dev/null)" || count=""
    printf '%s\n' "${count:-0}"
}
decider_on_start() {
    grep -o -- '--on-start [0-9:]*' "$PY3_LOG" | tail -1 | awk '{print $2}'
}
armed_is_future() {
    local epoch
    epoch="$(grep -o -- '-t [0-9]\+' "$RTCWAKE_LOG" | tail -1 | awk '{print $2}')"
    [ -n "$epoch" ] && [ "$epoch" -gt "$(date +%s)" ] && echo yes || echo no
}

echo "── occupancy power: the artifacts, not the timers ──"

# ── A0: the sandbox runs the SHIPPED logic ───────────────────────────────────
scenario a0
write_env "SLEEP_MODE=suspend"
prepare_script
DIFF_LINES="$(diff "$SLEEP_SH" "$SCRIPT_UNDER_TEST" | grep -c '^[<>]' || true)"
eq "2" "$DIFF_LINES" "A0 the script under test differs from the shipped one by exactly the ENV_FILE line"

# ── A1: detection OFF — the tick writes NOTHING ──────────────────────────────
scenario a1
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=false"
presence absent
absent_for 600
run occupancy
eq "100" "$(brightness)" "A1 detection off: the backlight is untouched by an occupancy tick"
eq "no" "$(suspended)" "A1 detection off: no suspend, after 10 h of absence"
eq "NONE" "$(armed_hhmm)" "A1 detection off: no RTC alarm was armed"

# ── A2: detection OFF — the schedule still suspends, and wakes at 06:55 ─────
# (06:45 until the Owner's amendment of 2026-11-11; the history below is 06:45's.)
# The SHAPE of the disabled path is unchanged: SLEEP_START suspends on the
# clock, with no presence consulted (A1). The morning wake is 06:45 on this path
# too, by Owner ruling 2026-09-09 — one SLEEP_END default, not two. That ruling
# knowingly relaxes SN-015's "the disabled path is completely unchanged" line on
# this one value; the wake moved 06:30 -> 06:45 here. It is recorded in
# docs/status.md, and A12 is what keeps it ONE knob rather than two.
scenario a2
write_env "SLEEP_MODE=suspend"
run start
eq "yes" "$(suspended)" "A2 detection off: SLEEP_START still suspends (schedule unchanged)"
eq "06:55" "$(armed_hhmm)" "A2 detection off: the morning is 06:55 — the single SLEEP_END default"
eq "yes" "$(armed_is_future)" "A2 the armed alarm is in the FUTURE, not this morning"

# ── A3: ON, present, inside the on-period — the walk-in ──────────────────────
# Nothing suspended, so lighting the screen is a backlight write. That IS the
# "without a resume" criterion: there is no resume to perform.
scenario a3
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" "SLEEP_END=00:01" "SLEEP_START=23:59"
presence absent
run occupancy
eq "0" "$(brightness)" "A3 nobody present: the backlight really is off (brightness 0)"
presence present
run occupancy
BL="$(brightness)"
[ "$BL" != "0" ] && pass "A3 the walk-in lights the screen (brightness $BL)" \
                 || fail "A3 the walk-in left the backlight at 0"
eq "no" "$(suspended)" "A3 the walk-in needed NO resume — nothing ever suspended"
eq "NONE" "$(armed_hhmm)" "A3 no RTC alarm was armed inside the on-period"

# ── A4: ON, absent 10 h INSIDE the on-period — dim, never asleep ─────────────
scenario a4
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" "SLEEP_END=00:01" "SLEEP_START=23:59" \
          "WALL_ABSENCE_TIMEOUT_MIN=60"
presence absent
absent_for 600
run occupancy
eq "0" "$(brightness)" "A4 absent inside the on-period: brightness 0"
eq "no" "$(suspended)" "A4 absent TEN HOURS inside the on-period: still no suspend"

# ── A5: ON, absent 61 min OUTSIDE it — the one case that sleeps ──────────────
# The on-period is squeezed to the single minute 06:45 so "now" is outside it
# whatever time this suite runs at - except, once a day, at 06:45 itself, which
# is guarded here rather than left as a once-per-1440-runs flake.
ONP_START=06:45; ONP_END=06:46
if [ "$(date +%H:%M)" = "06:45" ]; then
    ONP_START=06:47; ONP_END=06:48
    echo "  NOTE: local time is 06:45, so the on-period slot is shifted to $ONP_START"
fi
scenario a5
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" \
          "SLEEP_END=$ONP_START" "SLEEP_START=$ONP_END" "WALL_ABSENCE_TIMEOUT_MIN=60"
presence absent
absent_for 61
run occupancy
eq "0" "$(brightness)" "A5 absent outside the on-period: brightness 0"
eq "yes" "$(suspended)" "A5 the suspend REALLY fired (systemctl suspend recorded)"
eq "$ONP_START" "$(armed_hhmm)" "A5 the RTC alarm was armed for $ONP_START — the on-period start"
eq "yes" "$(armed_is_future)" "A5 the alarm epoch is in the future"

# ── A6: ON, absent 30 min OUTSIDE it — the hour is a real hour ───────────────
scenario a6
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" \
          "SLEEP_END=$ONP_START" "SLEEP_START=$ONP_END" "WALL_ABSENCE_TIMEOUT_MIN=60"
presence absent
absent_for 30
run occupancy
eq "0" "$(brightness)" "A6 half an hour of absence: dark"
eq "no" "$(suspended)" "A6 half an hour of absence: awake"

# ── A7: SN-013 — the alarm cannot be ARMED, so nothing suspends ─────────────
scenario a7
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" \
          "SLEEP_END=$ONP_START" "SLEEP_START=$ONP_END" "WALL_ABSENCE_TIMEOUT_MIN=60"
presence absent
absent_for 61
RTCWAKE_FAIL=1 run occupancy
eq "no" "$(suspended)" "A7 SN-013: rtcwake cannot arm -> the panel REFUSES to suspend"
eq "0" "$(brightness)" "A7 SN-013: it degrades to backlight-off, reachable over the LAN"
# And the same guard on the scheduled path, so the two cannot diverge.
scenario a7b
write_env "SLEEP_MODE=suspend"
RTCWAKE_FAIL=1 run start
eq "no" "$(suspended)" "A7 SN-013: the SCHEDULED path refuses too (one guard, both paths)"
eq "0" "$(brightness)" "A7 SN-013: scheduled path degrades to backlight-off"

# ── A8: SN-013 mains blip — tmpfs lost the absence clock ────────────────────
# quirk 4b: no battery, no UPS. After a blip /run is empty, so the panel comes
# back lit and awake and must serve a FULL timeout before it may suspend again.
# It must never resume a pre-blip countdown and put itself out of reach.
scenario a8
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" \
          "SLEEP_END=$ONP_START" "SLEEP_START=$ONP_END" "WALL_ABSENCE_TIMEOUT_MIN=60"
presence absent
rm -rf "$ROOT/run/wall-occupancy"    # what a reboot leaves behind on tmpfs
run occupancy
eq "no" "$(suspended)" "A8 SN-013 mains blip: no absence clock -> no suspend"
eq "NONE" "$(armed_hhmm)" "A8 SN-013 mains blip: no RTC alarm armed either"
[ -f "$ROOT/run/wall-occupancy/absent-since" ] \
    && pass "A8 the absence clock restarts from now" \
    || fail "A8 the absence clock was not restarted"
SINCE="$(cat "$ROOT/run/wall-occupancy/absent-since")"
[ "$(( $(date +%s) - SINCE ))" -lt 120 ] \
    && pass "A8 the restarted clock is NOW, not a pre-blip timestamp" \
    || fail "A8 the restarted clock is stale ($SINCE)"

# ── A9: no presence writer at all — fail safe, in the safe direction ────────
scenario a9
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" \
          "SLEEP_END=$ONP_START" "SLEEP_START=$ONP_END" "WALL_ABSENCE_TIMEOUT_MIN=60"
absent_for 600                 # an ancient absence clock sitting right there
rm -f "$PRESENCE_FILE"         # ...and nothing asserting absence
run occupancy
eq "no" "$(suspended)" "A9 no presence file: absence is never ASSERTED, so nothing suspends"
eq "100" "$(brightness)" "A9 no presence file: the screen stays lit"
[ -f "$ROOT/run/wall-occupancy/absent-since" ] \
    && fail "A9 the stale absence clock survived a PRESENT reading" \
    || pass "A9 the stale absence clock was cleared by the PRESENT reading"
# Same again for a file that exists but is garbage.
scenario a9b
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" \
          "SLEEP_END=$ONP_START" "SLEEP_START=$ONP_END" "WALL_ABSENCE_TIMEOUT_MIN=60"
absent_for 600
printf 'not json' > "$PRESENCE_FILE"
run occupancy
eq "no" "$(suspended)" "A9 malformed presence file: still no suspend"
eq "100" "$(brightness)" "A9 malformed presence file: still lit"
# And for a stale one — a writer that died mid-window.
scenario a9c
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" \
          "SLEEP_END=$ONP_START" "SLEEP_START=$ONP_END" "WALL_ABSENCE_TIMEOUT_MIN=60"
absent_for 600
presence absent 3600000        # an hour old, ttl 30 s
run occupancy
eq "no" "$(suspended)" "A9 stale presence reading: the dead writer wakes the screen"
eq "100" "$(brightness)" "A9 stale presence reading: lit"

# ── A10: ON — 22:00 hands over rather than sleeping on somebody ─────────────
scenario a10
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" \
          "SLEEP_END=06:45" "SLEEP_START=22:00" "WALL_ABSENCE_TIMEOUT_MIN=60"
presence present
run start
eq "no" "$(suspended)" "A10 SLEEP_START with somebody present: handover, NOT a suspend"
eq "NONE" "$(armed_hhmm)" "A10 SLEEP_START with somebody present: no alarm armed"

# ── A11: authorized power writers — the PROPERTY, not the two spellings it used to have ───
# The defect this block exists to prevent is two parallel sets of logic, and the
# only way to catch the second one is to catch it being ADDED. The previous
# version of this check grepped the literal strings `class/backlight` and
# `systemctl suspend`, so a second writer spelled `brightnessctl`, `loginctl
# suspend` or `echo mem > /sys/power/state` walked straight past it. So the
# check now names the MECHANISMS — every way this image could plausibly dim a
# screen or sleep a machine — and scans every file in the wall tree, units
# included, not just *.sh and *.py.
#
# Comment lines are stripped first, because these units DISCUSS suspending at
# length (wall-sync-suspend.service exists to explain a suspend that failed for
# 40 s) and prose about a mechanism is not a use of it.
BACKLIGHT_MECHANISMS='class/backlight|brightnessctl|xbacklight|ddcutil|wlr-randr|dpms|light[[:space:]]+-S|backlight_set'
SUSPEND_MECHANISMS='systemctl[[:space:]]+(--[a-z=-]+[[:space:]]+)*suspend|loginctl[[:space:]]+(suspend|hibernate)|systemd-run[^|]*suspend|pm-suspend|/sys/power/state|rtcwake[^|]*-m[[:space:]]*(mem|disk|standby|off|freeze)|dbus-send[^|]*Suspend|busctl[^|]*Suspend|(^|[^[:alnum:]_.-])zzz([^[:alnum:]_.-]|$)'
# `zzz` (the BSD/Void suspend command) is matched as a WORD. Unanchored it
# matched the ProjectM preset lists, whose 9,800 upstream file names include
# "Surface Turbulence IIzzzzz hakanh mash-up", and booked presets.lock and
# presets.select as a second sleep writer (2026-10-22 baseline).
# power_writers REGEX — the basenames of the wall-tree files whose EXECUTABLE
# lines match, one per line, deduplicated.
power_writers() {
    local re="$1" f names=""
    while IFS= read -r f; do
        # Do not use grep -q under pipefail here: on a large matching file grep
        # exits before sed drains, sed receives SIGPIPE, and the true match is
        # misreported as a failed pipeline (wall-sleep.sh crossed that size
        # threshold when the amplifier lifecycle was added).
        if sed -e 's/^[[:space:]]*#.*$//' "$f" 2>/dev/null | grep -E "$re" >/dev/null; then
            names="$names$(basename "$f")\n"
        fi
    done <<< "$(find "$DIR" -type f ! -path '*/tests/*' ! -path '*__pycache__*' ! -name '*.md')"
    printf '%b' "$names" | grep -v '^$' | sort -u | tr '\n' ' '
}
# Three files NAME a power mechanism without being a second writer of it:
#   panel-amp-trigger.py READS /sys/class/backlight (screen_lit, SR-140) to
#     fade the speakers and open the amplifier relay when the screen is dark;
#     it follows the backlight and never drives it, and
#   wall-local-setup.py READS /sys/class/backlight so its root-owned touch
#     witness can require brightness zero before it asks wall-sleep.sh to light
#     the panel (LLR-911), and
#   wall-touch-wakeup-report.sh READS /sys/power/state and mem_sleep for the
#     one-off hardware-wake measurement (LLR-914).
# (wall-devpc-link.py was a fourth until the office PC link v2 of 2026-11-21
# retired its backlight poll, LLR-1688: it reads no display device now, so it
# is no longer admitted, and a backlight reference in it fails the line below.)
# These readers are admitted by name and checked for writes. The backlight
# list also admits wall-sleep-entered, the hook with the narrow level-1
# exception tested by TC-2290 and TC-2291. Only wall-sleep.sh requests suspend.
#
# The admission is STRUCTURAL, not a line regex. A regex over source lines is
# bypassed by any spelling it did not anticipate — `(base / "brightness")
# .write_text("0")` walks past a pattern that expected a redirect or a literal
# /sys path — so the Python file is parsed and its syntax tree is walked: every
# call that can WRITE (write_text/write_bytes/write/writelines/truncate/
# unlink/mkdir/touch/rename/replace/chmod, and open()/Path.open() in a writing
# mode) is rejected if its own source mentions a power node OR mentions a name
# that was assigned from one. The shell file is checked by its redirections:
# every write target must be /dev/null.
readonly_power_reader() {  # FILE... — prints one line per violation; silence passes
    "$PY" - "$@" <<'PYEOF'
import ast, re, sys

KEYWORDS = ("backlight", "brightness", "/sys/power")
WRITE_ATTRS = {"write_text", "write_bytes", "write", "writelines", "truncate",
               "unlink", "mkdir", "touch", "rename", "replace", "chmod", "symlink_to"}
WRITE_MODES = set("wax+")


def mentions_power_node(text):
    return any(word in text.lower() for word in KEYWORDS)


def writing_mode(call):
    """The mode string of an open()/Path.open() call, or None if it is a read."""
    mode = ""
    if call.args and len(call.args) > 1 and isinstance(call.args[1], ast.Constant):
        mode = str(call.args[1].value)
    for keyword in call.keywords:
        if keyword.arg == "mode" and isinstance(keyword.value, ast.Constant):
            mode = str(keyword.value.value)
    return mode if set(mode) & WRITE_MODES else None


def target_names(target):
    """The names a single assignment target BINDS.

    Deliberately NOT ast.walk: walking `self.backlight_root` also yields the
    Name `self`, and tainting `self` makes every attribute of every object in
    the file tainted on the next pass. The first draft of this audit did
    exactly that and reported os.replace(temporary, path) as a backlight write.
    """
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Attribute):
        return [target.attr]
    if isinstance(target, (ast.Tuple, ast.List)):
        return [name for element in target.elts for name in target_names(element)]
    return []


def audit_python(path, source):
    tree = ast.parse(source)
    # Pass 1 — every name that was ASSIGNED from something naming a power node.
    # This is what stops a write from hiding behind a local alias.
    tainted = set()
    for _ in range(3):  # a small fixed point: aliases of aliases
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                continue
            value = ast.get_source_segment(source, node.value) or ""
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if not (mentions_power_node(value)
                    or any(re.search(r"\b%s\b" % re.escape(name), value) for name in tainted)):
                continue
            for target in targets:
                tainted.update(name for name in target_names(target) if len(name) > 1)
    # Parameters that DEFAULT to a power-node name carry the taint into the body.
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        positional = node.args.args[len(node.args.args) - len(node.args.defaults):]
        pairs = list(zip(positional, node.args.defaults))
        pairs += [(arg, default) for arg, default in zip(node.args.kwonlyargs, node.args.kw_defaults)
                  if default is not None]
        for arg, default in pairs:
            segment = ast.get_source_segment(source, default) or ""
            if mentions_power_node(segment) or segment.strip() in tainted:
                tainted.add(arg.arg)
    # Pass 2 — the writes themselves.
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        segment = ast.get_source_segment(source, node) or ""
        function = node.func
        if isinstance(function, ast.Attribute) and function.attr == "open":
            writes = writing_mode(node) is not None
        elif isinstance(function, ast.Name) and function.id == "open":
            writes = writing_mode(node) is not None
        elif isinstance(function, ast.Attribute):
            writes = function.attr in WRITE_ATTRS
        else:
            writes = False
        if not writes:
            continue
        if (mentions_power_node(segment)
                or any(re.search(r"\b%s\b" % re.escape(name), segment) for name in tainted)):
            print("%s:%d writes a power node: %s"
                  % (path, node.lineno, " ".join(segment.split())[:90]))


def audit_shell(path, source):
    stripped = re.sub(r"(?m)^\s*#.*$", "", source)
    for match in re.finditer(r"(?:>>?|\btee\b|\bdd\b[^\n]*?\bof=)\s*(\"?[^\s\"|;&)]*)", stripped):
        target = match.group(1).strip('"')
        if target in ("/dev/null", "&1", "&2", "&-", ""):
            continue
        line = stripped[:match.start()].count("\n") + 1
        print("%s:%d writes to %s; this file must only READ" % (path, line, target))


for path in sys.argv[1:]:
    with open(path, encoding="utf-8") as handle:
        source = handle.read()
    if path.endswith(".py"):
        audit_python(path, source)
    else:
        audit_shell(path, source)
PYEOF
}
eq "panel-amp-trigger.py wall-local-setup.py wall-sleep-entered wall-sleep.sh " "$(power_writers "$BACKLIGHT_MECHANISMS")" \
    "A11 only wall-sleep.sh and the sleep hook can write the backlight"
eq "wall-sleep.sh wall-touch-wakeup-report.sh " "$(power_writers "$SUSPEND_MECHANISMS")" \
    "A11 only wall-sleep.sh suspends; the wakeup report only READS the sleep nodes"
eq "" "$(readonly_power_reader "$DIR/panel-amp-trigger.py" "$DIR/wall-local-setup.py" "$DIR/wall-touch-wakeup-report.sh")" \
    "A11 no admitted reader writes a backlight or sleep node (AST + redirection audit)"
# The audit is proven to BITE, not merely to pass: a planted write in each
# spelling the old regex missed must be caught. A guard nobody has seen fail is
# not a guard.
PLANT="$TMP/plant"
mkdir -p "$PLANT"
cp "$DIR/wall-local-setup.py" "$PLANT/clean.py"
{ cat "$DIR/wall-local-setup.py"; printf '\n\ndef _planted(base):\n    (base / "brightness").write_text("0")\n'; } > "$PLANT/aliased.py"
{ cat "$DIR/wall-local-setup.py"; printf '\n\ndef _planted():\n    node = BACKLIGHT_ROOT / "x"\n    handle = node / "y"\n    handle.write_text("0")\n'; } > "$PLANT/indirect.py"
{ cat "$DIR/wall-touch-wakeup-report.sh"; printf '\nprintf 0 > /sys/class/backlight/intel_backlight/brightness\n'; } > "$PLANT/writer.sh"
eq "" "$(readonly_power_reader "$PLANT/clean.py")" "A11 the audit passes the real file unmodified"
[ -n "$(readonly_power_reader "$PLANT/aliased.py")" ] \
    && pass "A11 the audit catches a write spelled as (base / 'brightness').write_text" \
    || fail "A11 the audit MISSED a (base / 'brightness').write_text — it is bypassable"
[ -n "$(readonly_power_reader "$PLANT/indirect.py")" ] \
    && pass "A11 the audit catches a write through a local alias of the backlight root" \
    || fail "A11 the audit MISSED a write through an alias — it is bypassable"
[ -n "$(readonly_power_reader "$PLANT/writer.sh")" ] \
    && pass "A11 the audit catches a shell redirect into the backlight node" \
    || fail "A11 the audit MISSED a shell redirect into the backlight node"
# The word match still bites on the command, and not on a name containing it.
for cmd in 'zzz' 'sudo zzz -z' 'x && zzz'; do
    printf '%s\n' "$cmd" | grep -Eq "$SUSPEND_MECHANISMS" \
        && pass "A11 the suspend audit catches the command: $cmd" \
        || fail "A11 the suspend audit MISSED the command: $cmd"
done
printf '%s\n' 'b0  Hypnotic/Polar Static/Martin - QBikal - Surface Turbulence IIzzzzz hakanh mash-up k FLEXI.milk' \
    | grep -Eq "$SUSPEND_MECHANISMS" \
    && fail "A11 a preset NAME containing zzz was booked as a suspend" \
    || pass "A11 a preset name containing zzz is not a suspend"
# And at RUNTIME, not in the source: one tick, one decision. A second call would
# be a second decision, which is the drift this block is built to prevent.
scenario a11
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" \
          "SLEEP_END=$ONP_START" "SLEEP_START=$ONP_END" "WALL_ABSENCE_TIMEOUT_MIN=60"
presence absent
absent_for 61
run occupancy
eq "1" "$(decider_calls)" "A11 one occupancy tick invokes the decider EXACTLY once (counted at runtime)"
eq "yes" "$(suspended)" "A11 ...and that single decision is the one that suspended"

# ── A12: ONE KNOB — asserted by MOVING it, not by reading the example file ──
# The previous version grepped wall.env.example for a list of alternative knob
# names and checked one source line of the decider. Neither would have noticed a
# `WALL_ON_START` added inside wall-sleep.sh and defaulted from SLEEP_END: the
# example file would not mention it, the decider would still echo its argument,
# and the two paths would drift with a green suite. So: set ONE SLEEP_END line
# to an unusual value and require the SAME value to appear in BOTH jobs, in the
# same run — the on-period the decider gated on, and the epoch the alarm was
# armed for.
KNOB=04:07
scenario a12
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" \
          "SLEEP_END=$KNOB" "SLEEP_START=04:08" "WALL_ABSENCE_TIMEOUT_MIN=60"
presence absent
absent_for 61
run occupancy
eq "$KNOB" "$(decider_on_start)" "A12 the ONE SLEEP_END line is what gated the on-period"
eq "$KNOB" "$(armed_hhmm)" "A12 ...and the SAME value is what the RTC alarm was armed for"
eq "$(decider_on_start)" "$(armed_hhmm)" "A12 both jobs came from one value, in one run"
# And no OTHER variable anywhere in the wall tree carries a wall-clock time.
# This is what a second knob would look like on the day it is introduced,
# whatever it is called and wherever its default comes from.
TIME_KNOBS="$(grep -hoE '^[[:space:]]*:[[:space:]]*"\$\{[A-Z_]+:=(([0-2]?[0-9]:[0-9]{2})|\$\{?SLEEP_(END|START)\}?)"?\}"?' \
    "$SLEEP_SH" "$DIR/wall-firstboot.sh" \
    | grep -oE '\{[A-Z_]+:=' | tr -d '{:=' | sort -u | tr '\n' ' ')"
eq "SLEEP_END SLEEP_START " "$TIME_KNOBS" \
    "A12 exactly two variables in the wall scripts hold a wall-clock time"
# ...and ONE knob means ONE default. The Owner collapsed SLEEP_END's briefly
# path-dependent default on 2026-09-09, so this asserts BOTH halves of that:
# each script declares exactly one SLEEP_END default (a reintroduced if/else
# would list two values here), and the two scripts declare the SAME one.
# wall-firstboot.sh renders the .timer files while wall-sleep.sh arms the RTC
# alarm, so a disagreement is a timer firing at a different minute from the
# alarm - and nothing else in this suite runs wall-firstboot.sh at all, so
# without this line its default is asserted by nothing.
sleep_end_defaults() {
    grep -oE 'SLEEP_END:=[0-9]{2}:[0-9]{2}' "$1" \
        | grep -oE '[0-9]{2}:[0-9]{2}' | sort -u | tr '\n' ' '
}
eq "06:55 " "$(sleep_end_defaults "$SLEEP_SH")" \
    "A12 wall-sleep.sh declares exactly ONE SLEEP_END default, 06:55"
eq "$(sleep_end_defaults "$SLEEP_SH")" "$(sleep_end_defaults "$DIR/wall-firstboot.sh")" \
    "A12 wall-firstboot.sh declares the SAME single SLEEP_END default"
# The decider's RTC wake IS its on-period start — asserted by running it, not by
# grepping the line that implements it.
RTC_ECHO="$("$PY" "$DECIDER" --now-epoch 1757000000 --minute-of-day 0 \
    --presence-file "$TMP/nonexistent.json" --on-start 03:21 --on-end 22:00 \
    | grep '^RTC_WAKE=' | cut -d= -f2)"
eq "03:21" "$RTC_ECHO" "A12 the decider reports the RTC wake AS the on-period start it was given"

# ── A13: the hour must be an hour spent OUTSIDE the on-period ───────────────
# THE CENTRAL RULE, and it was broken. Somebody leaves at 12:00 and is still
# away at 22:00. The absence clock was started inside the on-period and carried
# straight across the boundary, so the first tick outside saw 600 minutes and
# suspended AT ONCE — the required hour outside never observed. Tick 1 below is
# inside the on-period with an ancient clock already sitting there; tick 2 is
# outside it, one minute later.
scenario a13
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" \
          "SLEEP_END=00:01" "SLEEP_START=23:59" "WALL_ABSENCE_TIMEOUT_MIN=60"
presence absent
absent_for 600                      # absent since midday, inside the on-period
run occupancy
eq "no" "$(suspended)" "A13 absent 10 h INSIDE the on-period: no suspend (as A4)"
[ -f "$ROOT/run/wall-occupancy/absent-since" ] \
    && fail "A13 the absence clock ran INSIDE the on-period, so it can carry across" \
    || pass "A13 the absence clock does not run inside the on-period"
# Now the boundary passes: same absence, same panel, now outside.
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" \
          "SLEEP_END=$ONP_START" "SLEEP_START=$ONP_END" "WALL_ABSENCE_TIMEOUT_MIN=60"
presence absent
run occupancy
eq "no" "$(suspended)" "A13 the boundary passes on a 10 h absence: it does NOT suspend at once"
eq "0" "$(brightness)" "A13 ...it goes dark and stays reachable"
SINCE="$(cat "$ROOT/run/wall-occupancy/absent-since" 2>/dev/null || echo 0)"
[ "$(( $(date +%s) - SINCE ))" -lt 120 ] \
    && pass "A13 the hour starts AT the boundary, not at midday" \
    || fail "A13 the absence clock carried across the boundary ($SINCE)"

# ── A14: a truncated absence clock is not five decades of absence ───────────
# A non-atomic or interrupted write leaves a prefix. "1" reads as 1970, i.e.
# ~2.9 million minutes of absence, and the panel suspends on the next tick.
scenario a14
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" \
          "SLEEP_END=$ONP_START" "SLEEP_START=$ONP_END" "WALL_ABSENCE_TIMEOUT_MIN=60"
presence absent
mkdir -p "$ROOT/run/wall-occupancy"
printf '1' > "$ROOT/run/wall-occupancy/absent-since"
run occupancy
eq "no" "$(suspended)" "A14 a truncated absence clock ('1') does NOT suspend the panel"
eq "0" "$(brightness)" "A14 ...it goes dark, and the timer restarts"
SINCE="$(cat "$ROOT/run/wall-occupancy/absent-since" 2>/dev/null || echo 0)"
[ "$(( $(date +%s) - SINCE ))" -lt 120 ] \
    && pass "A14 the nonsense clock was replaced with a real one" \
    || fail "A14 the nonsense clock survived ($SINCE)"

# ── A15: NaN is malformed, not fresh ───────────────────────────────────────
# json.loads accepts NaN, and every comparison against NaN is false — so a
# presence file with "observedAt": NaN passes the stale check, passes the skew
# check, and is believed when it says "absent". That inverts the fail-safe.
scenario a15
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" \
          "SLEEP_END=$ONP_START" "SLEEP_START=$ONP_END" "WALL_ABSENCE_TIMEOUT_MIN=60"
absent_for 61
printf '%s' '{"schemaVersion":1,"presence":"absent","observedAt":NaN,"ttlMs":30000,"source":"t"}' \
    > "$PRESENCE_FILE"
run occupancy
eq "no" "$(suspended)" "A15 a NaN observedAt is malformed: no suspend"
eq "100" "$(brightness)" "A15 a NaN observedAt reads as PRESENT: the screen stays lit"
scenario a15b
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" \
          "SLEEP_END=$ONP_START" "SLEEP_START=$ONP_END" "WALL_ABSENCE_TIMEOUT_MIN=60"
absent_for 61
printf '%s' '{"schemaVersion":1,"presence":"absent","observedAt":1,"ttlMs":1e999,"source":"t"}' \
    > "$PRESENCE_FILE"
run occupancy
eq "no" "$(suspended)" "A15 an infinite ttlMs (1e999) is malformed too: no suspend"

# ── A16: a zero exit is not an armed alarm ─────────────────────────────────
# Firmware, a wrapper or a driver that ignores the ioctl can all return success
# having programmed nothing. The old fake could not express that — it only
# recorded arguments — so the suite's "armed" assertion passed in exactly this
# failure mode. Now the alarm is READ BACK, and the fake can lie.
scenario a16
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" \
          "SLEEP_END=$ONP_START" "SLEEP_START=$ONP_END" "WALL_ABSENCE_TIMEOUT_MIN=60"
presence absent
absent_for 61
RTCWAKE_SILENT_NOOP=1 run occupancy
eq "no" "$(suspended)" "A16 rtcwake exits 0 but programs NOTHING -> the panel refuses to suspend"
eq "0" "$(brightness)" "A16 ...and degrades to backlight-off, reachable over the LAN"
[ -f "$ROOT/sys/class/rtc/rtc0/wakealarm" ] \
    && fail "A16 the scenario did not actually reproduce an unprogrammed alarm" \
    || pass "A16 the scenario really did leave the RTC unprogrammed"
scenario a16b
write_env "SLEEP_MODE=suspend"
RTCWAKE_SILENT_NOOP=1 run start
eq "no" "$(suspended)" "A16 the SCHEDULED path refuses an unverifiable alarm too"

# ── A17: the RTC's frame is ESTABLISHED, not asserted ──────────────────────
# THE WORST FINDING OF THE ROUND. `-l` says "this RTC keeps LOCAL time". A stock
# Linux box keeps it in UTC, so `-l` programmed the alarm a whole UTC offset
# away: a 06:45 alarm becomes 00:45 or 12:45 in Chicago and the panel suspends
# and never wakes. The flag must follow what the box actually says.
scenario a17
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" \
          "SLEEP_END=$ONP_START" "SLEEP_START=$ONP_END" "WALL_ABSENCE_TIMEOUT_MIN=60"
presence absent
absent_for 61
FAKE_LOCAL_RTC=no run occupancy
eq "-u" "$(armed_frame)" "A17 LocalRTC=no (this image's actual configuration) arms with -u"
eq "yes" "$(suspended)" "A17 ...and the alarm verifies, so the suspend proceeds"
eq "$ONP_START" "$(armed_hhmm)" "A17 ...at the local wall-clock time asked for"
scenario a17b
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" \
          "SLEEP_END=$ONP_START" "SLEEP_START=$ONP_END" "WALL_ABSENCE_TIMEOUT_MIN=60"
presence absent
absent_for 61
# A box whose RTC really is in local time, with a REAL offset (git-bash has no
# tzdata, so the zone is spelled as a POSIX rule string, which glibc/msys can
# resolve without one).
export TZ='CST6CDT,M3.2.0/2,M11.1.0/2'
FAKE_LOCAL_RTC=yes run occupancy
eq "-l" "$(armed_frame)" "A17 LocalRTC=yes arms with -l"
eq "yes" "$(suspended)" "A17 ...and the readback accounts for the offset, so it verifies"
eq "$ONP_START" "$(armed_hhmm)" "A17 ...still at the local wall-clock time asked for"
unset TZ
# With no timedatectl at all, /etc/adjtime is the authority — hwclock's own
# record, and what util-linux itself reads.
scenario a17c
write_env "SLEEP_MODE=suspend"
printf '0.0 0 0.0\n0\nLOCAL\n' > "$ROOT/etc/adjtime"
FAKE_NO_TIMEDATECTL=1 run start
eq "-l" "$(armed_frame)" "A17 /etc/adjtime saying LOCAL is honoured (timedatectl is only asked first)"
scenario a17d
write_env "SLEEP_MODE=suspend"
printf '0.0 0 0.0\n0\nUTC\n' > "$ROOT/etc/adjtime"
FAKE_NO_TIMEDATECTL=1 run start
eq "-u" "$(armed_frame)" "A17 /etc/adjtime saying UTC is honoured"

# ── A18: the alarm is a WALL-CLOCK promise, across a DST boundary ──────────
# `target + 86400` is only a day when the offset does not move. On the night the
# clocks go back it lands at 05:45 instead of 06:45 — an hour early every autumn
# and an hour late every spring, on the one wake the panel cannot miss.
scenario a18
write_env "SLEEP_MODE=suspend" "SLEEP_END=06:45"
export TZ='CST6CDT,M3.2.0/2,M11.1.0/2'
FAKE_NOW="$("$REAL_DATE" -d '2026-10-31 23:00' +%s)"
export FAKE_NOW
run start
eq "06:45" "$(armed_hhmm)" "A18 the alarm across the autumn DST boundary is still 06:45 local"
eq "2026-11-01" "$("$REAL_DATE" -d "@$(grep -o -- '-t [0-9]\+' "$RTCWAKE_LOG" | tail -1 | awk '{print $2}')" +%F)" \
    "A18 ...on the NEXT CALENDAR DAY, not 86400 seconds later"
unset FAKE_NOW
unset TZ

# ── A19: a backlight that cannot go off blocks the suspend ─────────────────
# The decision being applied is "nobody is here: go dark, THEN sleep". If the
# dark half cannot happen, suspending anyway takes the panel off the LAN having
# satisfied neither half — lit AND unreachable. Staying awake is the direction
# somebody can SSH into and fix.
scenario a19
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" \
          "SLEEP_END=$ONP_START" "SLEEP_START=$ONP_END" "WALL_ABSENCE_TIMEOUT_MIN=60"
presence absent
absent_for 61
rm -rf "$ROOT/sys/class/backlight"      # the interface renamed, or gone
run occupancy
eq "no" "$(suspended)" "A19 no backlight node: the panel does NOT suspend having stayed lit"
scenario a19b
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" \
          "SLEEP_END=$ONP_START" "SLEEP_START=$ONP_END" "WALL_ABSENCE_TIMEOUT_MIN=60"
presence absent
absent_for 61
# A brightness node that cannot be written at all — the read-only-sysfs case.
BL_DIR="$ROOT/sys/class/backlight/intel_backlight"
chmod a-w "$BL_DIR/brightness" 2>/dev/null || true
if [ -w "$BL_DIR/brightness" ]; then
    echo "  NOTE: this filesystem ignores chmod a-w, so the read-only-node case is not run here"
else
    run occupancy
    eq "no" "$(suspended)" "A19 a read-only brightness node blocks the suspend too"
    chmod u+w "$BL_DIR/brightness" 2>/dev/null || true
fi

# ── A20d: Door teardown completes before backlight-off or suspend ──────────
scenario a20d-fail
write_env "SLEEP_MODE=backlight"
SYSTEMCTL_STOP_FAIL=1 run start
eq "100" "$(brightness)" "A20d failed Door stop leaves the backlight lit"
grep -qx 'stop wall-door-stream.service' "$SYSTEMCTL_LOG" \
    && pass "A20d backlight-off actually attempted the Door stop" \
    || fail "A20d backlight-off never attempted the Door stop"

scenario a20d-suspend
write_env "SLEEP_MODE=suspend"
SYSTEMCTL_STOP_FAIL=1 run start
eq "no" "$(suspended)" "A20d failed Door stop blocks suspend"

scenario a20d-timeout
write_env "SLEEP_MODE=backlight"
started="$(date +%s)"
SYSTEMCTL_STOP_SLEEP=30 run start
elapsed=$(( $(date +%s) - started ))
eq "100" "$(brightness)" "A20d timed-out Door stop leaves the backlight lit"
[ "$elapsed" -le 10 ] \
    && pass "A20d hung Door teardown is bounded (${elapsed}s)" \
    || fail "A20d hung Door teardown exceeded its ceiling (${elapsed}s)"

# ── A20: the ratified 06:55 IS the occupancy wake ──────────────────────────
# The other half of V3: 06:55 (the Owner, 2026-11-11; 06:45 before) must still
# be what an occupancy panel wakes to, with no SLEEP_END line in wall.env at all.
scenario a20
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" "SLEEP_START=22:00" \
          "WALL_ABSENCE_TIMEOUT_MIN=60"
presence absent
absent_for 61
if [ "$(date +%H%M)" -ge 655 ] && [ "$(date +%H%M)" -lt 2200 ]; then
    echo "  NOTE: local time is inside the 06:55-22:00 on-period, so A20 asserts the decider's knob only"
    run occupancy
    eq "06:55" "$(decider_on_start)" "A20 with no SLEEP_END set, occupancy uses the ratified 06:55"
else
    run occupancy
    eq "06:55" "$(decider_on_start)" "A20 with no SLEEP_END set, occupancy uses the ratified 06:55"
    eq "06:55" "$(armed_hhmm)" "A20 ...and arms the RTC for it"
fi

# ── A21: a latching amplifier relay is OFF before S3 and reconciled after ──
scenario a21-fail
write_env "SLEEP_MODE=suspend"
SYSTEMCTL_AMP_STOP_FAIL=1 run start
eq "no" "$(suspended)" "A21 unverified amplifier OFF blocks suspend"
grep -qx 'stop wall-amp-trigger.service' "$SYSTEMCTL_LOG" \
    && pass "A21 suspend attempted the amplifier's verified teardown" \
    || fail "A21 suspend skipped amplifier teardown"

scenario a21-resume
write_env "SLEEP_MODE=suspend"
run start
eq "yes" "$(suspended)" "A21 verified amplifier OFF permits suspend"
grep -qx 'start wall-amp-trigger.service' "$SYSTEMCTL_LOG" \
    && pass "A21 amplifier detector is reconciled after resume" \
    || fail "A21 amplifier detector was not restarted after resume"

# ── A22: software camera/Bluetooth wake requires display-off, never S3 ──────
scenario a22-camera
write_env "SLEEP_MODE=suspend"
printf '%s\n' '{"schemaVersion":2,"cameraConsentVersion":1,"cameraEnabled":true,"presenceFace":false,"presenceMotion":true,"faceLoginEnabled":false,"bluetoothEnabled":false}' \
    > "$ROOT/var/lib/wall-sensors/config.json"
run start
eq "no" "$(suspended)" "A22 configured camera wake keeps the CPU awake"
eq "0" "$(brightness)" "A22 configured camera wake uses display-off"

scenario a22-bluetooth
write_env "SLEEP_MODE=suspend"
printf '%s\n' '{"schemaVersion":2,"cameraConsentVersion":1,"cameraEnabled":false,"presenceFace":false,"presenceMotion":false,"faceLoginEnabled":false,"bluetoothEnabled":true}' \
    > "$ROOT/var/lib/wall-sensors/config.json"
run start
eq "no" "$(suspended)" "A22 configured Bluetooth wake keeps the CPU awake"

scenario a22-unknown
write_env "SLEEP_MODE=suspend"
rm -f "$ROOT/var/lib/wall-sensors/config.json"
run start
eq "no" "$(suspended)" "A22 missing sensor config conservatively refuses S3"
eq "0" "$(brightness)" "A22 missing sensor config conservatively uses display-off"

scenario a22-wake
write_env "SLEEP_MODE=backlight"
printf '0' > "$ROOT/sys/class/backlight/intel_backlight/brightness"
mkdir -p "$ROOT/run/wall-occupancy"
printf '%s' "$(date +%s)" > "$ROOT/run/wall-occupancy/absent-since"
run sensor-wake
eq "100" "$(brightness)" "A22 validated sensor wake restores the backlight"
[ ! -e "$ROOT/run/wall-occupancy/absent-since" ] \
    && pass "A22 sensor wake clears the prior absence clock" \
    || fail "A22 sensor wake left the prior absence clock"

# ── A23 (TC-913/LLR-913): the touch-wake arm ────────────────────────────────
# The root-owned evdev witness observed one physical contact on dark glass. The
# arm must do precisely what sensor-wake does — clear the absence stamp so the
# next occupancy tick cannot immediately re-dark the panel, and put the
# backlight on — and it must add NO timer of its own: a touch wake schedules no
# re-sleep, the next boundary or the decider owns that.
scenario a23-touch-wake
write_env "SLEEP_MODE=backlight"
printf '0' > "$ROOT/sys/class/backlight/intel_backlight/brightness"
mkdir -p "$ROOT/run/wall-occupancy"
printf '%s' "$(date +%s)" > "$ROOT/run/wall-occupancy/absent-since"
run touch-wake
eq "100" "$(brightness)" "A23 touch-wake restores the backlight"
[ ! -e "$ROOT/run/wall-occupancy/absent-since" ] \
    && pass "A23 touch-wake clears the absence clock, so the next tick cannot re-dark it" \
    || fail "A23 touch-wake left the prior absence clock"
eq "no" "$(suspended)" "A23 touch-wake never suspends or re-sleeps"
grep -q 'touch witness observed a contact' "$ROOT/out.log" \
    && pass "A23 touch-wake journals the tap, so witness/request/restore correlate" \
    || fail "A23 touch-wake journaled nothing attributable to the tap"
eq "0" "$(decider_calls)" "A23 touch-wake is display state only — it does not run the decider"

# A23b: touch-wake is a declared verb, not an undocumented one.
scenario a23-usage
write_env "SLEEP_MODE=backlight"
run nonsense
grep -q 'usage: .*sensor-wake|touch-wake' "$ROOT/out.log" \
    && pass "A23 the usage arm lists touch-wake beside sensor-wake" \
    || fail "A23 the usage arm does not list touch-wake"

# A23c: the witness the arm exists for asks for THIS verb, by this name.
grep -q 'TOUCH_POWER_COMMAND = ("/usr/local/sbin/wall-sleep.sh", "touch-wake")' \
    "$DIR/wall-local-setup.py" \
    && pass "A23 the root helper's witness invokes the touch-wake arm by name" \
    || fail "A23 the root helper does not invoke touch-wake"

# ── A24 (TC-913/LLR-913): a tap cannot land inside the decide-and-act window ──
# THE DEFECT, found in review 2026-09-15. run_occupancy decides "go dark, then
# sleep", writes brightness 0, and only THEN calls suspend_now. A tap arriving
# in that window ran touch-wake from a different process, clearing the absence
# clock and lighting the screen — and the occupancy process, still holding a
# decision taken before the tap existed, suspended a LIT panel and took it off
# the LAN in front of the person who had just touched it.
#
# The hook runs from inside suspend_now, so the interleaving is placed at an
# exact instant rather than raced against a sleep.
absence_scenario() {   # absence_scenario NAME — absent, outside the on-period, suspend due
    scenario "$1"
    write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" \
              "SLEEP_END=$ONP_START" "SLEEP_START=$ONP_END" "WALL_ABSENCE_TIMEOUT_MIN=60"
    presence absent
    absent_for 61
}

# A24a: THE LOCK. The hook runs the REAL touch-wake arm as a second process
# while the occupancy decision holds the lock. It must not get in.
absence_scenario a24-lock
cat > "$ROOT/tap.sh" <<EOF
#!/usr/bin/env bash
POWER_LOCK_WAIT=1 PANEL_POWER_TEST_ROOT="$ROOT" bash "$SCRIPT_UNDER_TEST" touch-wake \
    > "$ROOT/tap.log" 2>&1
printf '%s\n' "\$?" > "$ROOT/tap.status"
EOF
chmod +x "$ROOT/tap.sh"
RTCWAKE_HOOK="$ROOT/tap.sh" run occupancy
eq "75" "$(cat "$ROOT/tap.status" 2>/dev/null)" \
    "A24 a tap inside the decide-and-act window is DECLINED, not silently served"
grep -q 'touch wake DECLINED' "$ROOT/tap.log" \
    && pass "A24 the declined tap says why, so the journal explains the dark second" \
    || fail "A24 the declined tap journaled no reason"
eq "0" "$(brightness)" "A24 the declined tap did NOT light a panel that was mid-suspend"
eq "yes" "$(suspended)" "A24 the serialized decision still completed its suspend"
[ -e "$ROOT/run/wall-occupancy/absent-since" ] \
    && pass "A24 the declined tap did not clear the absence clock under the decider" \
    || fail "A24 the declined tap cleared the absence clock anyway"

# A24b: THE RE-CHECK, the guard that survives a box with no flock. The hook
# lights the panel directly, exactly as a tap that got past the lock would.
absence_scenario a24-recheck-lit
cat > "$ROOT/tap.sh" <<EOF
#!/usr/bin/env bash
rm -f "$ROOT/run/wall-occupancy/absent-since"
printf '100' > "$ROOT/sys/class/backlight/intel_backlight/brightness"
EOF
chmod +x "$ROOT/tap.sh"
RTCWAKE_HOOK="$ROOT/tap.sh" run occupancy
eq "no" "$(suspended)" "A24 a panel lit since the decision is NOT suspended"
eq "100" "$(brightness)" "A24 ...and it is left lit and reachable, not re-darkened"
grep -q 'NOT suspending: the backlight is lit again' "$ROOT/out.log" \
    && pass "A24 the abort says the backlight came back, in the journal" \
    || fail "A24 the abort was silent about the backlight"

# A24c: the same guard on the absence clock alone — the wake landed and cleared
# the clock even though the screen has not been re-read as lit yet.
absence_scenario a24-recheck-clock
cat > "$ROOT/tap.sh" <<EOF
#!/usr/bin/env bash
rm -f "$ROOT/run/wall-occupancy/absent-since"
EOF
chmod +x "$ROOT/tap.sh"
RTCWAKE_HOOK="$ROOT/tap.sh" run occupancy
eq "no" "$(suspended)" "A24 a cleared absence clock aborts the suspend it was the basis for"
grep -q 'NOT suspending: the absence clock changed' "$ROOT/out.log" \
    && pass "A24 the abort names the cleared clock" \
    || fail "A24 the abort was silent about the clock"

# A24e (TC-913/LLR-913): a touch wake that did NOT light the panel must SAY so.
# This script runs `set -u` and not `set -e`, so a discarded status is a silent
# lie: the arm would exit 0 on a backlight that never came on, the witness would
# read that as a completed wake and arm its 2 s rate limit against a panel that
# is still dark, and the journal would report a successful touch wake. The three
# statements — the exit code, the journal line and the released lock — are
# asserted together, because a fix that only got one of them right is the same
# defect with better manners.
scenario a24-touch-wake-fails
write_env "SLEEP_MODE=backlight"
mkdir -p "$ROOT/run/wall-occupancy"
printf '%s' "$(date +%s)" > "$ROOT/run/wall-occupancy/absent-since"
rm -rf "$ROOT/sys/class/backlight"      # the interface renamed, or gone
run touch-wake
touch_status=$?
[ "$touch_status" -ne 0 ] \
    && pass "A24 a touch wake whose backlight write failed exits non-zero ($touch_status)" \
    || fail "A24 a failed backlight write still exited 0 — the witness would call it a wake"
[ "$touch_status" -ne 75 ] \
    && pass "A24 ...and it is distinguishable from the 75 the lock decline uses" \
    || fail "A24 a failed write is reported as a lock decline"
grep -q 'touch wake FAILED' "$ROOT/out.log" \
    && pass "A24 the failed touch wake names the failure in the journal" \
    || fail "A24 the failed touch wake was silent about it"
grep -q 'NOT recorded as a wake' "$ROOT/out.log" \
    && pass "A24 ...and says the tap was not recorded, so the next contact retries" \
    || fail "A24 the journal does not say the tap was not recorded"
# The lock is RELEASED on the failing path: the next tick must not queue behind
# a tap that achieved nothing. Proven by taking the lock afterwards with no wait.
if command -v flock >/dev/null 2>&1; then
    flock -n "$ROOT/run/wall-occupancy/power.lock" true \
        && pass "A24 the failed touch wake released the power lock" \
        || fail "A24 the failed touch wake left the power lock held"
fi

# A24f: and the SUCCESSFUL arm still exits 0, so the witness may arm its clock.
scenario a24-touch-wake-succeeds
write_env "SLEEP_MODE=backlight"
printf '0' > "$ROOT/sys/class/backlight/intel_backlight/brightness"
run touch-wake
eq "0" "$?" "A24 a touch wake that really lit the panel exits 0"
eq "100" "$(brightness)" "A24 ...and the panel is lit"

# A24d: the SCHEDULED path is untouched by all of this. It never claimed to dim
# anything, so it has nothing to re-check and must still suspend a lit panel.
scenario a24-scheduled
write_env "SLEEP_MODE=suspend"
run start
eq "yes" "$(suspended)" "A24 the scheduled 22:00 suspend is unchanged by the wake guard"

# A25 (TC-917): panel-owned display-off is a third, serialized arm. It does
# not invoke the dormant occupancy decider, does not create an absence clock or
# suspend, and an already-dark panel remains a successful idempotent request.
scenario a25-panel-display-off
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=false"
run panel-display-off
eq "0" "$?" "A25 panel display-off exits 0 after a verified dark write"
eq "0" "$(brightness)" "A25 panel display-off writes brightness 0"
eq "0" "$(decider_calls)" "A25 panel display-off does not consult occupancy"
eq "no" "$(suspended)" "A25 panel display-off does not suspend"
grep -q 'panel concluded FULLSCREEN absence' "$ROOT/out.log" \
    && pass "A25 journal attributes darkness to the panel conclusion" \
    || fail "A25 panel display-off lacked an attributable journal line"
run panel-display-off
eq "0" "$?" "A25 an already-dark panel display-off remains success"

# A26: a repeated "off" must not overwrite the remembered level with the 0 the
# first "off" wrote. On 2026-10-14 the panel's absence display-off ran twice on
# a dark screen, the second run saved 0, and every wake after it — the 06:45
# schedule, the presence wake and nine taps — "restored" 0, read 0 back, matched
# the 0 it asked for and reported success to a dark panel all night. The start
# level is 60, not max (100), so a restore of the remembered level and the
# fall-back-to-max below are told apart.
scenario a26-repeat-off-keeps-level
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=false"
printf '60' > "$ROOT/sys/class/backlight/intel_backlight/brightness"
run panel-display-off
run panel-display-off
run start
eq "0" "$(brightness)" "A26 off, off and the scheduled start leave the panel dark"
run touch-wake
eq "0" "$?" "A26 the wake after a repeated off exits 0"
eq "60" "$(brightness)" "A26 ...and restores the level the user had, not the 0 a second off saw"

# A26b: a remembered 0 already on disk (written by an earlier script) must never
# be "restored" — 0 is off, and an "on" that writes it lights nothing.
scenario a26-remembered-zero
write_env "SLEEP_MODE=backlight"
printf '0' > "$ROOT/sys/class/backlight/intel_backlight/brightness"
mkdir -p "$ROOT/run/wall-occupancy"
printf '0' > "$ROOT/run/wall-occupancy/backlight.prev"
run touch-wake
eq "0" "$?" "A26 a wake over a remembered 0 exits 0"
eq "100" "$(brightness)" "A26 ...and lights the panel at max instead of restoring 0"

# TC-2293: a display-off racing resume can see the temporary level 1.
scenario a26-resume-floor
write_env "SLEEP_MODE=backlight"
mkdir -p "$ROOT/run/wall-occupancy"
printf '1' > "$ROOT/sys/class/backlight/intel_backlight/brightness"
printf '60' > "$ROOT/run/wall-occupancy/backlight.prev"
run panel-display-off
eq "60" "$(cat "$ROOT/run/wall-occupancy/backlight.prev")" "TC-2293 off at 1 preserves the remembered level"
run touch-wake
eq "60" "$(brightness)" "TC-2293 the next wake restores the real remembered level"

scenario a26-remembered-floor
write_env "SLEEP_MODE=backlight"
mkdir -p "$ROOT/run/wall-occupancy"
printf '0' > "$ROOT/sys/class/backlight/intel_backlight/brightness"
printf '1' > "$ROOT/run/wall-occupancy/backlight.prev"
run touch-wake
eq "100" "$(brightness)" "TC-2293 a wake over a remembered 1 restores max"

# ── A27 (TC-1328/LLR-1185): the power-button-wake arm (WSN-098) ─────────────
# wall-power-button.service counted a first press and is showing the "press
# again within 5 s" warning, which must be readable on a dark panel. On a dark
# panel the arm lights it exactly as touch-wake does; on a LIT panel it must
# leave the level alone (the daemon calls it on every first press), and in both
# cases it stamps the wake so a display-off queued behind the lock declines.
scenario a27-dark
write_env "SLEEP_MODE=backlight"
printf '0' > "$ROOT/sys/class/backlight/intel_backlight/brightness"
mkdir -p "$ROOT/run/wall-occupancy"
printf '70' > "$ROOT/run/wall-occupancy/backlight.prev"
mkdir -p "$ROOT/run/wall-occupancy"
printf '%s' "$(date +%s)" > "$ROOT/run/wall-occupancy/absent-since"
run power-button-wake
eq "0" "$?" "A27 power-button-wake on a dark panel exits 0"
eq "70" "$(brightness)" "A27 ...and restores the remembered level, so the warning is readable"
[ ! -e "$ROOT/run/wall-occupancy/absent-since" ] \
    && pass "A27 a dark-panel press clears the absence clock like the other wake arms" \
    || fail "A27 a dark-panel press left the absence clock"
[ -s "$ROOT/run/wall-occupancy/last-wake" ] \
    && pass "A27 the press stamps the wake, so a queued display-off declines" \
    || fail "A27 the press wrote no wake stamp"
grep -q 'power button pressed on the dark panel' "$ROOT/out.log" \
    && pass "A27 the restore is journaled as the power button's" \
    || fail "A27 the restore is not attributable to the power button"
eq "no" "$(suspended)" "A27 the arm never suspends"
eq "0" "$(decider_calls)" "A27 the arm is display state only — it does not run the decider"

scenario a27-lit
write_env "SLEEP_MODE=backlight"
printf '40' > "$ROOT/sys/class/backlight/intel_backlight/brightness"
mkdir -p "$ROOT/run/wall-occupancy"
printf '90' > "$ROOT/run/wall-occupancy/backlight.prev"
mkdir -p "$ROOT/run/wall-occupancy"
printf '%s' "$(date +%s)" > "$ROOT/run/wall-occupancy/absent-since"
run power-button-wake
eq "0" "$?" "A27 power-button-wake on a lit panel exits 0"
eq "40" "$(brightness)" "A27 ...and leaves the level the panel is showing (not the remembered 90)"
[ -e "$ROOT/run/wall-occupancy/absent-since" ] \
    && pass "A27 a lit-panel press leaves the absence clock to the decider" \
    || fail "A27 a lit-panel press cleared the absence clock"
[ -s "$ROOT/run/wall-occupancy/last-wake" ] \
    && pass "A27 a lit-panel press still stamps the wake" \
    || fail "A27 a lit-panel press wrote no wake stamp"
# THE STAMP DOES ITS JOB: a display-off that arrives right after the press is
# overtaken by it and declines, leaving the warning on screen.
run panel-display-off
eq "75" "$?" "A27 a display-off just after the press declines (exit 75)"
eq "40" "$(brightness)" "A27 ...and the warning's screen stays lit"

# A27e: THE HOLD (Sol review 1). The occupancy decider is a second backlight
# writer when WALL_ABSENCE_ENABLED=true; the wake stamp does not stop it, so the
# arm's hold must: an absent-room tick right after the press leaves the warning
# lit and does not suspend, and once the hold has expired the same tick darkens.
scenario a27-hold
write_env "SLEEP_MODE=suspend" "WALL_ABSENCE_ENABLED=true" "SLEEP_END=00:01" "SLEEP_START=23:59" \
          "WALL_ABSENCE_TIMEOUT_MIN=60"
presence absent
absent_for 600
run power-button-wake
eq "100" "$(brightness)" "A27 the press leaves the lit warning lit"
run occupancy
eq "100" "$(brightness)" "A27 an absent-room occupancy tick inside the hold cannot blank the warning"
eq "no" "$(suspended)" "A27 ...and nothing suspends under the warning"
grep -q 'backlight off DECLINED: the power-button warning is on screen' "$ROOT/out.log" \
    && pass "A27 the declined off says why" \
    || fail "A27 the declined off is not attributed to the warning"
printf '%s' "$(( $(awk '{print int($1)}' /proc/uptime) - 1 ))" > "$ROOT/run/wall-occupancy/power-button-hold"
run occupancy
eq "0" "$(brightness)" "A27 once the hold has expired the same tick darkens the panel"
printf '%s' "999999999" > "$ROOT/run/wall-occupancy/power-button-hold"
printf '100' > "$ROOT/sys/class/backlight/intel_backlight/brightness"
run occupancy
eq "0" "$(brightness)" "A27 a hold stamp from before a reboot (far future) is no hold"

# A27c: the lock. A power decision in flight makes the arm decline (75) rather
# than queue; the daemon journals that and the second press still counts.
if command -v flock >/dev/null 2>&1; then
    scenario a27-locked
    write_env "SLEEP_MODE=backlight"
    printf '0' > "$ROOT/sys/class/backlight/intel_backlight/brightness"
    prepare_script
    mkdir -p "$ROOT/run/wall-occupancy"
    ( flock 9; sleep 4 ) 9>>"$ROOT/run/wall-occupancy/power.lock" &
    holder=$!
    sleep 0.5
    POWER_LOCK_WAIT=1 PANEL_POWER_TEST_ROOT="$ROOT" bash "$SCRIPT_UNDER_TEST" power-button-wake \
        > "$ROOT/out.log" 2>&1
    eq "75" "$?" "A27 a held power lock makes power-button-wake decline with 75"
    eq "0" "$(brightness)" "A27 ...and it wrote nothing while declining"
    kill "$holder" 2>/dev/null; wait "$holder" 2>/dev/null
else
    fail "A27 flock is unavailable; the lock case was not exercised"
fi

# A27d: a declared verb, and the one the daemon asks for by name.
scenario a27-usage
write_env "SLEEP_MODE=backlight"
run nonsense
grep -q 'usage: .*|power-button-wake' "$ROOT/out.log" \
    && pass "A27 the usage arm lists power-button-wake" \
    || fail "A27 the usage arm does not list power-button-wake"
grep -q 'WAKE_COMMAND = ("/usr/local/sbin/wall-sleep.sh", "power-button-wake")' \
    "$DIR/wall-power-button.py" \
    && pass "A27 wall-power-button.py invokes the power-button-wake arm by name" \
    || fail "A27 wall-power-button.py does not invoke power-button-wake"

printf '\n%s PASS  %s FAIL\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ] || exit 1
exit 0
