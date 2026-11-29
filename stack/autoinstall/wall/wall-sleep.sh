#!/usr/bin/env bash
# The wall panel's sleep window (D-W4). ONE script, two verbs, so that switching
# SLEEP_MODE is a one-line config change rather than a rewrite:
#
#   wall-sleep.sh start   — enter the window (at SLEEP_START, via wall-sleep.timer)
#   wall-sleep.sh end     — leave  the window (at SLEEP_END,   via wall-wake.timer)
#   wall-sleep.sh occupancy — evaluate presence NOW (every minute, via
#                           wall-occupancy.timer). A no-op unless
#                           WALL_ABSENCE_ENABLED=true.
#   wall-sleep.sh night-sleep — Sleep B's executor (wall-night-sleep.service,
#                           started by the root helper's `sleep` verb).
#   wall-sleep.sh resumed — after ANY resume (wall-resume.service).
#
# NIGHT SLEEP (Sleep B; SR-181..SR-185; HomeHub
# docs/SLEEP_B_DESIGN_v5_2026-11-11.md), and the one thing to know first: with
# NIGHT_SLEEP=observe (the default when absent) or suspend, NOTHING happens at
# SLEEP_START by itself any more. The panel shell decides "dark, nobody for an
# hour, inside the window", root's helper re-checks it, and `night-sleep` here
# executes: in `observe` it only journals "WOULD suspend"; in `suspend` it
# prepares, takes a final look and suspends with the RTC armed for SLEEP_END.
# `end` lights the screen only when presence detection is not configured, and
# `resumed` puts the screen in the right state after every resume. Only
# NIGHT_SLEEP=off brings back the schedule described below (and with it the
# occupancy path, which is otherwise forced off).
#
# OCCUPANCY (SN-015/SR-020), and the one thing to understand before editing:
# when WALL_ABSENCE_ENABLED=true the SUSPEND TRIGGER MOVES from the clock to the
# absence timer, and BOTH the backlight and the suspend/RTC action come from a
# SINGLE call to wall-occupancy.py `decide`. There is no second presence test
# anywhere in this file. That is the acceptance criterion, not a style choice:
# two conditions that agree today drift tomorrow, and the failure is either a
# dark screen on an awake machine or a machine that sleeps with somebody in
# front of it. `start` therefore HANDS OVER to the occupancy evaluation instead
# of suspending on the hour, and `SLEEP_END` is one value doing three jobs —
# the RTC alarm, the wake timer, and the start of the on-period.
#
# With WALL_ABSENCE_ENABLED=false (the default) NONE of that runs and the
# behaviour below is exactly what it was: the 22:00 schedule, unchanged.
#
# SLEEP_MODE=suspend (default, "L2"):
#   start -> arm the RTC alarm for SLEEP_END, THEN suspend. Arming FIRST is the
#            whole design: the morning wake must not depend on anyone pressing
#            the power button, the only other wake (USB wake is off, 2026-11-28).
#            Cost: no LAN presence at all while asleep — no SSH, no remote fix,
#            for the whole window. The RTC alarm is what bounds that worst case.
#   end   -> the machine is already awake (the RTC did it, or the power button did it
#            earlier); just restore the backlight in case an earlier `start` in
#            backlight mode left it off, and log.
#
# SLEEP_MODE=backlight ("L1", the graceful degradation if S3 resume misbehaves on
# this 2016 firmware — the classic failure mode):
#   start -> backlight off. The machine stays fully up, LAN-present and SSH-able,
#            and (unlike L2) can still play music through the window.
#   end   -> backlight on.
#
# Never fatal by design: a panel that cannot suspend must stay usable, so every
# failure is a loud journal line and exit 0. `journalctl -u wall-sleep` /
# `-u wall-wake` is the record.
set -u

ENV_FILE="/etc/wall-panel/wall.env"
log() { echo "[wall-sleep] $*"; }

# shellcheck disable=SC1090
# load_env_file FILE — export every KEY=VALUE in FILE **literally**.
#
# NEVER `source` a compose .env. Its values are literal text, and every
# basic_auth hash in this project is bcrypt — `$2a$14$…`. Sourcing makes bash
# expand them: under `set -u` it aborts on the unbound `$2` (which is exactly
# how first boot died), and WITHOUT `set -u` it is worse — `$2`/`$1` expand to
# nothing, the hash is silently corrupted, and auth then fails with nothing
# anywhere explaining why.
load_env_file() {
    local __f="$1" __line __k __v
    [ -f "$__f" ] || return 0
    while IFS= read -r __line || [ -n "$__line" ]; do
        case "$__line" in ''|'#'*) continue ;; esac
        case "$__line" in *=*) ;; *) continue ;; esac
        __k=${__line%%=*}
        __v=${__line#*=}
        __k=${__k#"${__k%%[![:space:]]*}"}
        __k=${__k%"${__k##*[![:space:]]}"}
        case "$__k" in ''|*[!A-Za-z0-9_]*) continue ;; esac
        # THE TEST SEAMS NEVER COME FROM wall.env (Sol, fix round 2). They
        # re-root every path this script writes and shift its clock; a stray
        # PANEL_POWER_TEST_ROOT or PANEL_POWER_TEST_UPTIME_SHIFT line in the
        # panel's config would otherwise reach them, and the helper and the
        # sleep hook, which never read wall.env, would disagree with it.
        case "$__k" in PANEL_POWER_TEST_*) continue ;; esac
        case "$__v" in
            \"*\") __v=${__v#\"}; __v=${__v%\"} ;;
            \'*\') __v=${__v#\'}; __v=${__v%\'} ;;
            # UNQUOTED: strip a trailing ` # comment`, exactly as shell
            # sourcing and docker compose's own .env parser both do. Without
            # this, LAN_IP=0.0.0.0 followed by an explanatory comment reached
            # Technitium's API as part of the address and curl rejected the
            # URL. A `#` with no space before it is kept — it may be part of a
            # password.
            *) __v=${__v%%[[:space:]]#*}
               __v=${__v%"${__v##*[![:space:]]}"} ;;
        esac
        # Compose stores a literal '$' as '$$' (see compose_escape) because it
        # interpolates .env values. Collapse it back, so a script reading this
        # file sees exactly what the containers receive.
        __v=${__v//\$\$/\$}
        printf -v "$__k" '%s' "$__v" 2>/dev/null && export "$__k"
    done < "$__f"
}
load_env_file "$ENV_FILE"
: "${SLEEP_MODE:=suspend}"
: "${SLEEP_START:=22:00}"
: "${SLEEP_RTC_WAKE:=true}"
# ── occupancy knobs (SN-015/SR-020) ──────────────────────────────────────────
# Default false: an image with no presence writer must behave exactly as it did
# before this feature existed.
: "${WALL_ABSENCE_ENABLED:=false}"
# SLEEP_END — ONE knob doing all three jobs (the RTC alarm target, the morning
# wake timer, and the start of the on-period), with ONE default, 06:55, on both
# power paths. The Owner moved the morning wake 06:45 -> 06:55 on 2026-11-11
# (HomeHub DECISIONS_RATIFIED, the power ruling as amended); the live panel's
# wall.env carries 06:55 since 2026-11-19 (Sleep B v5 step R0).
#
# History, so nobody re-derives a rule that no longer exists: this briefly
# defaulted to 06:45 with absence detection on and 06:30 with it off, so that
# SN-015's "the disabled path is completely unchanged" line could hold to the
# minute. The Owner ruled on 2026-09-09 that two shipped defaults for one knob
# is a thing nobody will remember in a year, and knowingly relaxed that
# acceptance line on this one value: the schedule-only morning wake moves
# 06:30 -> 06:45 too. See docs/status.md.
#
# Keep this line identical to wall-firstboot.sh's — a panel whose wall.env
# predates the knob must get the same answer from both scripts, and A12 asserts
# that the two agree.
: "${SLEEP_END:=06:55}"
: "${WALL_ABSENCE_TIMEOUT_MIN:=60}"
: "${WALL_PRESENCE_FILE:=/run/wall-presence/state.json}"

# ── night sleep knobs (Sleep B; SR-182, LLR-1620) ───────────────────────────
# NIGHT_SLEEP: suspend | observe | off. ABSENT (or empty) IS `observe`, so the
# live wall.env, which predates the knob, gets note-only nights and never a
# suspend. An unrecognised value is `off` (today's schedule), which is also how
# the panel shell and wall_night_admission.py read it - three readers, one rule.
: "${NIGHT_SLEEP:=observe}"
case "$NIGHT_SLEEP" in
    suspend|observe|off) ;;
    *)  log "WARNING: NIGHT_SLEEP='$NIGHT_SLEEP' is not suspend, observe or off; night sleep is OFF (the legacy schedule runs)."
        NIGHT_SLEEP=off ;;
esac
# The hour of absence the shell waits for, and the age below which a resume, a
# wake or a control input refuses the next sleep. 5..600; anything else is the
# default, never the floor - a typo must not shorten the hour.
: "${WALL_NIGHT_ABSENCE_MIN:=60}"
case "$WALL_NIGHT_ABSENCE_MIN" in
    ''|*[!0-9]*) _night_min_ok= ;;
    *) _night_min_ok=1
       { [ "${#WALL_NIGHT_ABSENCE_MIN}" -le 3 ] && [ "$WALL_NIGHT_ABSENCE_MIN" -ge 5 ] \
           && [ "$WALL_NIGHT_ABSENCE_MIN" -le 600 ]; } || _night_min_ok= ;;
esac
if [ -z "$_night_min_ok" ]; then
    log "WARNING: WALL_NIGHT_ABSENCE_MIN='$WALL_NIGHT_ABSENCE_MIN' is not 5..600 minutes; using 60."
    WALL_NIGHT_ABSENCE_MIN=60
fi
# DECIMAL FROM HERE ON. `[ -ge ]` above reads "090" as ninety, as firstboot and
# the Python module do, but Bash ARITHMETIC reads a leading zero as octal: "060"
# would be 48 and "090" or "08" an expansion error that unwinds night-sleep
# mid-preparation without its abort (Sol, fix round 1). Normalised once, here,
# before any $(( )) can see it.
WALL_NIGHT_ABSENCE_MIN=$((10#$WALL_NIGHT_ABSENCE_MIN))
unset _night_min_ok
# THE OCCUPANCY PATH IS RETIRED WHILE NIGHT SLEEP RUNS (design section 2). Its
# presence file was never written and its decider is a second power writer; with
# NIGHT_SLEEP observe or suspend it is forced off here as well as in firstboot,
# so a stale WALL_ABSENCE_ENABLED=true cannot bring it back.
if [ "$NIGHT_SLEEP" != off ] && [ "$WALL_ABSENCE_ENABLED" = "true" ]; then
    log "WARNING: WALL_ABSENCE_ENABLED=true is ignored while NIGHT_SLEEP=$NIGHT_SLEEP (the occupancy path is retired)."
    WALL_ABSENCE_ENABLED=false
fi

# Where the current absence started (epoch seconds). Deliberately on /run — a
# tmpfs — so a reboot forgets it. A mains blip during the window (SN-013,
# quirk 4b: no battery, no UPS) therefore lands on a panel that must observe a
# FULL absence timeout again before it may suspend, instead of resuming a
# pre-blip countdown and suspending itself out of reach seconds after boot.
# ── the one test seam in this file, and what it is NOT ───────────────────────
# PANEL_POWER_TEST_ROOT re-roots the two directories this script WRITES to (the
# sysfs backlight tree and the absence clock) so the hermetic suite can assert
# the real ARTIFACTS — a brightness file that actually contains 0, an absence
# clock that actually persists — instead of an exit code. It is EMPTY in
# production and systemd passes no environment, so the units cannot set it.
#
# Deliberately narrow, unlike the MEDIA_*_SOURCE_OVERRIDE hooks this repo
# retired: it re-points where a brightness INTEGER is written and where a
# timestamp is kept. It reads nothing, copies nothing, and cannot re-point a
# mount, a credential or a suspend. backlight_dir() additionally requires the
# directory to look like a real backlight (a writable `brightness` NEXT TO a
# `max_brightness`), so a wrong value finds nothing and warns rather than
# scribbling a 0 into an unrelated file.
POWER_TEST_ROOT="${PANEL_POWER_TEST_ROOT:-}"
# A test root that resolves to `/` is not a sandbox: every path would address
# the real host while the clock seam shifted this script's stamps alone. Refused
# outright, before anything is read or written (Sol, fix round 2).
#
# Compared by DEVICE AND INODE (`-ef`), not by spelling (Sol, fix round 3): `pwd
# -P` prints `//` for `//`, and `/proc/self/root/..` resolves to a /proc path,
# so a string comparison let both through. A root that cannot be resolved at all
# is refused too: a sandbox that does not exist is not one.
if [ -n "$POWER_TEST_ROOT" ]; then
    _test_root_resolved="$(cd "$POWER_TEST_ROOT" 2>/dev/null && pwd -P)" || _test_root_resolved=
    if [ -z "$_test_root_resolved" ]; then
        echo "[wall-sleep] ERROR: PANEL_POWER_TEST_ROOT='$POWER_TEST_ROOT' cannot be resolved; refusing to run with the test seams." >&2
        exit 2
    fi
    if [ "$POWER_TEST_ROOT" -ef / ] || [ "$_test_root_resolved" -ef / ]; then
        echo "[wall-sleep] ERROR: PANEL_POWER_TEST_ROOT='$POWER_TEST_ROOT' resolves to /; refusing to run with the test seams on the real host." >&2
        exit 2
    fi
    unset _test_root_resolved
fi
BACKLIGHT_ROOT="${POWER_TEST_ROOT}/sys/class/backlight"
# Read-only, and both are how the alarm is ESTABLISHED rather than assumed: the
# RTC's own wakealarm node (so an armed alarm is read back rather than inferred
# from an exit code) and hwclock's record of which frame that RTC keeps.
RTC_ROOT="${POWER_TEST_ROOT}/sys/class/rtc"
ADJTIME_FILE="${POWER_TEST_ROOT}/etc/adjtime"
ABSENCE_STATE_DIR="${POWER_TEST_ROOT}/run/wall-occupancy"
# The saved brightness lives in the run directory (SR-185, LLR-1641): the root
# helper's sandbox can write /run/wall-occupancy and nothing else under /run, so
# a helper-run display-off used to lose the level it meant to restore and every
# later wake lit the panel at the maximum. /run is a tmpfs and the release
# reboots, so the old /run/wall-backlight.prev needs no migration.
BACKLIGHT_PREV="$ABSENCE_STATE_DIR/backlight.prev"
# Keep in sync with RESUME_FLOOR in the wall-sleep-entered system-sleep hook.
RESUME_FLOOR=1
ABSENT_SINCE_FILE="$ABSENCE_STATE_DIR/absent-since"
# ── the night sleep stamps (Sleep B; SR-181, LLR-1622) ───────────────────────
# ONE CLOCK: every one of these holds boot-relative whole seconds from
# /proc/uptime as its CONTENTS, written atomically (write_stamp), and is
# compared by contents only - never by mtime, never against the wall clock. A
# stamp larger than the current uptime predates a reboot and reads as absent;
# equal seconds count as "at or after".
REQUESTED_SLEEP_FILE="$ABSENCE_STATE_DIR/sleep-requested"     # the helper, on acceptance
WAKE_REQUESTED_FILE="$ABSENCE_STATE_DIR/wake-requested"       # every wake arm, BEFORE the lock
SUSPEND_REQUESTED_FILE="$ABSENCE_STATE_DIR/suspend-requested" # night-sleep, at the final look
LAST_RESUME_FILE="$ABSENCE_STATE_DIR/last-resume"             # resumed, after every resume
ENTERED_SLEEP_FILE="$ABSENCE_STATE_DIR/sleep-entered"         # the wall-sleep-entered hook, at `pre`
AMP_STATE_FILE="$ABSENCE_STATE_DIR/amp-state"                 # the detector's state before S3
# The panel shell's control stamp: written by the kiosk (uptime seconds as its
# contents, at most once a second) on every qualifying input; read here only.
CONTROL_ACTIVITY_FILE="${POWER_TEST_ROOT}/run/wall-panel-renderer/control-activity"
# A wake whose request lands within this many seconds AFTER suspend-requested
# is journalled (it may have lost the race to the freeze). Beyond it the two
# stamps belong to different events.
LATE_WAKE_WINDOW_S=60
# WHEN THE SCREEN WAS LAST LIT BY EVIDENCE, and the window in which a
# display-off conclusion reached before that is treated as overtaken.
#
# THE RACE THIS CLOSES, found in review 2026-09-16. The panel concludes "nobody
# for 30 s" and sends display-off. The request blocks on the power lock while a
# `touch-wake` from a real finger runs, lights the screen and releases. The
# queued display-off then takes the lock and blanks the panel the person is
# standing at. SERIALIZING THE TWO IS NOT ENOUGH: the lock orders the writes but
# does nothing about the display-off's conclusion having been overtaken by
# evidence, and the panel's own next poll cancels only FUTURE requests, never
# the one already in flight.
#
# So a wake stamps the moment, and display-off declines if that stamp is newer
# than the window. 3 s comfortably covers a request's flight time (the socket
# call is bounded at 5 s but the contended case is the lock, which is held for
# one backlight write) without leaving the panel unable to blank after a wake.
WAKE_STAMP_FILE="$ABSENCE_STATE_DIR/last-wake"
DISPLAY_OFF_WAKE_GUARD_S=3
# THE POWER-BUTTON WARNING HOLD (WSN-098, LLR-1185). A first press of the power
# button puts a full-screen "press again within 5 s" warning up, and NOTHING may
# turn the backlight off under it: not the panel's display-off conclusion, not
# the occupancy decider (WALL_ABSENCE_ENABLED=true), not a backlight-mode sleep.
# The wake stamp above covers only a display-off already queued; this covers the
# whole window. power-button-wake writes "hold until" (uptime seconds, window
# plus one) and backlight_set off refuses while it holds -- refusing, not
# deferring, because every caller already treats a failed off as "stay lit" and
# the occupancy path then also declines to suspend (A19). Found by review
# (Sol, 2026-10-22).
POWER_BUTTON_HOLD_FILE="$ABSENCE_STATE_DIR/power-button-hold"
POWER_BUTTON_HOLD_S=6
AMP_SAFE_STATE="${POWER_TEST_ROOT}/run/wall-amp-trigger/off-verified"
# A bare carriage return, built rather than escaped so it survives every editor
# and every quoting layer between here and the panel.
CR="$(printf '\r')"
DECIDER="/usr/local/sbin/wall-occupancy.py"
[ -x "$DECIDER" ] || [ -f "$DECIDER" ] || DECIDER="$(dirname "$0")/wall-occupancy.py"
SENSOR_POWER_POLICY="/usr/local/sbin/wall-sensor-power-policy.py"
[ -x "$SENSOR_POWER_POLICY" ] || [ -f "$SENSOR_POWER_POLICY" ] || SENSOR_POWER_POLICY="$(dirname "$0")/wall-sensor-power-policy.py"
SENSOR_CONFIG="${POWER_TEST_ROOT}/var/lib/wall-sensors/config.json"
# The night sleep rules (window, margin, stamps, holds, the sensor read). ONE
# copy, shared with the root helper's `sleep` verb, which imports it.
ADMISSION="/usr/local/lib/wall-panel/wall_night_admission.py"
[ -f "$ADMISSION" ] || ADMISSION="$(dirname "$0")/wall_night_admission.py"

# The display lifecycle is also the Door source lifecycle (WSN-019). Stopping
# the broker destroys its active client and the FFmpeg child before the panel
# goes dark or suspends. Starting the broker only recreates the idle Unix socket;
# it never opens RTSP — the application must separately declare present/lit
# sampler eligibility or request public visible Door frames.
stop_door_stream() {
    systemctl cat wall-door-stream.service >/dev/null 2>&1 || return 0
    # The unit owns a five-second child teardown; this outer ceiling also covers
    # a wedged systemd transaction. Failure keeps the lit/reachable state.
    if ! timeout 7 systemctl stop wall-door-stream.service >/dev/null 2>&1; then
        log "WARNING door broker: stop did not complete within 7s"
        return 1
    fi
    log "door broker: stopped"
}
start_door_broker() {
    if ! systemctl cat wall-door-stream.service >/dev/null 2>&1; then
        log "door broker: unit is not installed; display-on starts nothing"
        return 0
    fi
    # Firstboot owns the volatile Door-only credential set. If current config
    # was removed or rejected, display-on must not resurrect an older source.
    #
    # D5, 2026-09-15. The refusal itself is unchanged and correct; what changed
    # is that it used to be SILENT. A credential purge followed by a wake left
    # the broker permanently down with nothing in the journal saying why, and
    # the panel's Door tab could then only report an absent listener without
    # ever being able to explain it. The file names are logged; their CONTENTS
    # are the camera credential and are never read here.
    if [ ! -r /run/wall-door-credentials/host ] || [ ! -r /run/wall-door-credentials/password ]; then
        log "WARNING door broker: /run/wall-door-credentials/{host,password} unreadable; not started (re-run firstboot credential provisioning)"
        return 0
    fi
    # A FAILED START IS A FAILURE. The two guards above return 0 because they are
    # policy — there is deliberately nothing to start — but `systemctl start`
    # exiting non-zero means the unit was asked to run and did not, and
    # backlight_set's caller has a warning for exactly that case. Swallowing it
    # here would have hidden the condition twice over.
    if ! systemctl start wall-door-stream.service >/dev/null 2>&1; then
        log "WARNING door broker: systemctl start wall-door-stream.service failed"
        return 1
    fi
    log "door broker: started"
}

# The LCUS-2 retains an energized relay after its serial port closes. The
# amplifier daemon therefore exits non-zero unless shutdown positively commands
# and reads back OFF. Never enter S3 if that verified teardown fails.
stop_amp_trigger() {
    systemctl cat wall-amp-trigger.service >/dev/null 2>&1 || return 0
    rm -f "$AMP_SAFE_STATE"
    timeout 5 systemctl stop wall-amp-trigger.service >/dev/null 2>&1 || return 1
    [ "$(cat "$AMP_SAFE_STATE" 2>/dev/null)" = "OFF" ]
}
start_amp_trigger() {
    systemctl cat wall-amp-trigger.service >/dev/null 2>&1 || return 0
    systemctl start wall-amp-trigger.service >/dev/null 2>&1
}

# ── the power lock: one decision at a time (LLR-913) ─────────────────────────
# THE RACE THIS EXISTS TO CLOSE, found in review 2026-09-15. run_occupancy is a
# decide-THEN-act sequence: the decider says BACKLIGHT=off POWER=suspend, the
# backlight write lands, and only then does suspend_now run. A tap arriving in
# that window runs `touch-wake` from a DIFFERENT process, which clears the
# absence clock and lights the screen — and the occupancy process, holding a
# decision taken before the tap existed, then suspends a lit panel on a
# now-stale absence clock. The person watching sees the screen come on and the
# machine drop off the LAN.
#
# So the decide-and-act window and the whole touch-wake arm are serialized on
# one lock file, and suspend_now re-checks the world under that lock right
# before it suspends. The lock makes the interleaving impossible; the re-check
# is defence in depth and is also the only guard left on a box with no flock.
# In the run directory since Sleep B (SR-185, LLR-1641). At /run/wall-power.lock
# it was read-only inside the root helper's sandbox, so every helper-run arm
# (touch-wake, sensor-wake, display-off) ran UNSERIALISED with the warning sent
# to /dev/null - confirmed on the panel 2026-11-12.
POWER_LOCK="$ABSENCE_STATE_DIR/power.lock"
# Nested acquisition is a no-op, not a deadlock: run_occupancy takes the lock
# and then calls suspend_now, which must not queue behind itself.
POWER_LOCK_HELD=
# Seconds to wait for the lock before declining. Generous against a decider
# that is mid-decision (it acts in milliseconds), short enough that a wedged
# holder does not stall a tap for ever. A knob only so the hermetic suite can
# exercise the decline path without an eleven-second test.
POWER_LOCK_WAIT="${POWER_LOCK_WAIT:-10}"
power_lock_acquire() {   # power_lock_acquire LABEL — non-zero means DO NOT ACT
    [ -n "$POWER_LOCK_HELD" ] && return 0
    if ! command -v flock >/dev/null 2>&1; then
        log "WARNING: flock is unavailable — $1 is running UNSERIALIZED against"
        log "WARNING: the occupancy decider. suspend_now's re-check is the only guard."
        return 0
    fi
    mkdir -p "$(dirname "$POWER_LOCK")" 2>/dev/null || true
    # Prove the file is creatable BEFORE `exec` touches it: a failed redirection
    # on `exec` terminates a non-interactive bash outright, which would turn an
    # unwritable /run into a power script that silently does nothing at 22:00.
    if ! : > "$POWER_LOCK" 2>/dev/null && [ ! -w "$POWER_LOCK" ]; then
        log "WARNING: cannot open $POWER_LOCK — $1 is running unserialized."
        return 0
    fi
    exec 9>>"$POWER_LOCK"
    if ! flock -w "$POWER_LOCK_WAIT" 9; then
        log "WARNING: $1 waited ${POWER_LOCK_WAIT}s for the power lock and gave up. Another power"
        log "WARNING: decision is in flight; declining rather than acting on a stale view."
        exec 9>&- 2>/dev/null || true
        return 1
    fi
    POWER_LOCK_HELD=1
    return 0
}
power_lock_release() {
    [ -n "$POWER_LOCK_HELD" ] || return 0
    POWER_LOCK_HELD=
    exec 9>&- 2>/dev/null || true
    return 0
}

# ── backlight helpers ────────────────────────────────────────────────────────
# The interface name is hardware-specific (intel_backlight / acpi_video0 / …), so
# it is DISCOVERED rather than assumed — the hardware baseline records which one
# this panel has, but a firmware update can change it and a hard-coded path would
# fail silently at 22:00.
backlight_dir() {
    local d
    for d in "$BACKLIGHT_ROOT"/*; do
        # BOTH files, not just a writable brightness: that pairing is what makes
        # "this is a backlight" a check rather than an assumption (see the test
        # seam note above).
        [ -w "$d/brightness" ] && [ -f "$d/max_brightness" ] && { printf '%s' "$d"; return 0; }
    done
    return 1
}
# backlight_set off|on — write the level and READ IT BACK.
#
# The readback is the point. A missing interface, a read-only sysfs node, a
# firmware that accepts the write and ignores it: every one of those leaves the
# screen lit while the exit code says otherwise, and the caller that matters
# (run_occupancy, about to suspend) would then have suspended a panel that never
# satisfied "backlight off when nobody is present". So this returns non-zero
# unless `brightness` actually holds the value we asked for.
# backlight_lit — zero exit iff a backlight node exists and reads non-zero.
# "No node" is NOT lit: A19 already refuses to suspend without a usable node,
# and that guard stays where it is rather than being duplicated here.
backlight_lit() {
    local d cur
    d="$(backlight_dir)" || return 1
    cur="$(cat "$d/brightness" 2>/dev/null | tr -d '[:space:]')"
    [ -n "$cur" ] && [ "$cur" != "0" ]
}

# A MONOTONIC "now", in whole seconds. /proc/uptime and not `date +%s`, on the
# same reasoning as the panel's other duration code: a wall clock is not a
# duration, and an NTP correction while a wake is in flight would either disarm
# the guard below or arm it for hours. Falls back to the wall clock only where
# /proc does not exist, which is the dev box running the hermetic suite and
# never the panel.
#
# PANEL_POWER_TEST_UPTIME_SHIFT is the hermetic suite's SECOND seam, and as
# narrow as the first: a constant number of seconds added to the clock reading,
# honoured ONLY together with PANEL_POWER_TEST_ROOT (empty in production; systemd
# passes no environment). It lets a suite running on a box booted a minute ago
# write an hour-old stamp. It re-points nothing and cannot change any rule;
# wall_night_admission.read_uptime applies the identical shift.
power_now_s() {
    local now
    if [ -r /proc/uptime ]; then
        now="$(awk '{print int($1)}' /proc/uptime)"
    else
        now="$(date +%s)"
    fi
    case "${PANEL_POWER_TEST_UPTIME_SHIFT:-}" in
        ''|*[!0-9]*) ;;
        *) [ -n "$POWER_TEST_ROOT" ] && now=$(( now + 10#$PANEL_POWER_TEST_UPTIME_SHIFT )) ;;
    esac
    printf '%s\n' "$now"
}

# write_stamp FILE — the current uptime second into FILE, ATOMICALLY (a temp
# file in the same directory, then rename), so a reader never sees a prefix of a
# stamp. Non-zero (and a warning) when the directory refuses the write: in the
# root helper's sandbox before Sleep B that was every stamp, silently.
# Implements: LLR-1622
write_stamp() {
    local file="$1" tmp
    mkdir -p "$(dirname "$file")" 2>/dev/null || true
    tmp="$file.tmp.$$"
    if power_now_s > "$tmp" 2>/dev/null && mv -f "$tmp" "$file" 2>/dev/null; then
        return 0
    fi
    rm -f "$tmp" 2>/dev/null || true
    log "WARNING: could not write $file"
    return 1
}

# read_stamp FILE — print the stamp's uptime second; non-zero when the file is
# absent, malformed, or from before a reboot (larger than the current uptime).
# A fractional part is floored, exactly as wall_night_admission.parse_stamp does.
# The value is printed in DECIMAL (10#): a writer that zero-pads would otherwise
# hand Bash arithmetic an octal number, or an invalid one.
read_stamp() {
    local value now
    value="$(cat "$1" 2>/dev/null | tr -d '[:space:]')"
    value="${value%%.*}"
    case "$value" in ''|*[!0-9]*) return 1 ;; esac
    [ "${#value}" -le 12 ] || return 1
    value=$((10#$value))
    now="$(power_now_s)"
    [ "$value" -le "$now" ] || return 1
    printf '%s' "$value"
}

# Record that the screen was lit by evidence. Called by every wake arm, because
# a display-off overtaken by a sensor wake is the same defect as one overtaken
# by a touch; only the evidence differs.
mark_wake() {
    write_stamp "$WAKE_STAMP_FILE" || true
}

# Stamp a wake BEFORE it waits for the power lock (Sleep B v5 section 6.1). A
# person arriving while night-sleep prepares then aborts it at the next wake
# check, even though their own wake is still queued behind the lock; the shell
# keeps retrying the wake and the screen lights once the lock is released.
# Implements: LLR-1637
stamp_wake_request() {
    write_stamp "$WAKE_REQUESTED_FILE" || true
    late_wake_diagnostic
}

# A wake that reached root only after night-sleep's final look may have lost the
# race to the freeze. Said out loud, so the night report can find it.
late_wake_diagnostic() {
    local wake suspend resume gap
    wake="$(read_stamp "$WAKE_REQUESTED_FILE")" || return 0
    suspend="$(read_stamp "$SUSPEND_REQUESTED_FILE")" || return 0
    # A suspend already resumed from is history, not a race.
    if resume="$(read_stamp "$LAST_RESUME_FILE")" && [ "$resume" -ge "$suspend" ]; then
        return 0
    fi
    gap=$((wake - suspend))
    [ "$gap" -ge 0 ] && [ "$gap" -le "$LATE_WAKE_WINDOW_S" ] || return 0
    if [ "$gap" -eq 0 ]; then
        log "wake landed in the second suspend was requested"
    else
        log "wake landed ${gap} s after suspend was requested; the panel may sleep lit"
    fi
}

# True when a wake landed inside the guard window, i.e. this display-off request
# was decided before evidence that contradicts it.
wake_is_recent() {
    local stamp now
    # The shared reader: decimal, and a stamp from the FUTURE means the box
    # rebooted since it was written (uptime restarted), so it cannot describe a
    # wake that is still relevant.
    stamp="$(read_stamp "$WAKE_STAMP_FILE")" || return 1
    now="$(power_now_s)"
    [ $((now - stamp)) -lt "$DISPLAY_OFF_WAKE_GUARD_S" ]
}

# True while a power-button warning is on screen. The stamp is bounded on both
# sides: a stamp from before a reboot (uptime restarted, so it reads far in the
# future) and an expired one both mean no hold.
power_button_hold_active() {
    local until now
    until="$(cat "$POWER_BUTTON_HOLD_FILE" 2>/dev/null | tr -d '[:space:]')"
    case "$until" in ''|*[!0-9]*) return 1 ;; esac
    [ "${#until}" -le 12 ] || return 1
    until=$((10#$until))   # decimal, never octal (see read_stamp)
    now="$(power_now_s)"
    [ "$now" -le "$until" ] && [ $((until - now)) -le "$POWER_BUTTON_HOLD_S" ]
}

# Implements: SR-184, LLR-1782
backlight_set() {   # backlight_set off|on [keep]
    # `off keep` leaves the remembered level alone: after a resume the firmware
    # may have restored ANY level, and remembering that would replace the
    # level the person actually had before the night (Sleep B, `resumed`).
    local d cur max want got keep="${2:-}"
    if ! d="$(backlight_dir)"; then
        log "WARNING: no writable $BACKLIGHT_ROOT/* — cannot change the backlight."
        log "WARNING: with SLEEP_MODE=backlight the panel will stay lit all night."
        return 1
    fi
    max="$(cat "$d/max_brightness" 2>/dev/null || echo 100)"
    if [ "$1" = "off" ] && power_button_hold_active; then
        log "backlight off DECLINED: the power-button warning is on screen (WSN-098); it clears within ${POWER_BUTTON_HOLD_S}s."
        return 1
    fi
    if [ "$1" = "off" ]; then
        if ! stop_door_stream; then
            log "WARNING: Door stream broker could not be stopped — refusing to turn the display off."
            return 1
        fi
        # An off request can see 0 after another off, or the temporary floor
        # before resume applies policy. Saving either would make later wakes
        # write a level too dark for the user, even with successful readback.
        cur="$(cat "$d/brightness" 2>/dev/null | tr -d '[:space:]')"
        [ -n "$cur" ] || cur="$max"
        if [ "$cur" -gt "$RESUME_FLOOR" ] 2>/dev/null && [ "$keep" != keep ]; then
            mkdir -p "$(dirname "$BACKLIGHT_PREV")" 2>/dev/null || true
            printf '%s' "$cur" > "$BACKLIGHT_PREV" 2>/dev/null || true
        fi
        want=0
    else
        cur="$(cat "$BACKLIGHT_PREV" 2>/dev/null | tr -d '[:space:]')"
        # Old saved levels at or below the floor fall back to max, like an
        # absent saved level. Only levels above the floor are wake targets.
        [ "$cur" -gt "$RESUME_FLOOR" ] 2>/dev/null || cur="$max"
        want="$cur"
    fi
    if ! echo "$want" > "$d/brightness" 2>/dev/null; then
        log "WARNING: could not write $d/brightness (read-only? gone?) — the backlight is UNCHANGED."
        return 1
    fi
    got="$(cat "$d/brightness" 2>/dev/null | tr -d '[:space:]')"
    if [ "$got" != "$want" ]; then
        log "WARNING: $d/brightness reads '$got' after asking for '$want' — the backlight did NOT change."
        return 1
    fi
    log "backlight $1 ($d, level $want)"
    if [ "$1" = "on" ] && ! start_door_broker; then
        log "WARNING: the display is on but the idle Door broker could not be readied."
    fi
    return 0
}

# ── which frame does THIS box's RTC keep time in? ────────────────────────────
# rtcwake converts the absolute epoch it is handed into the RTC's own
# broken-down fields, so it must be told whether that hardware clock reads UTC
# or local wall-clock time. Get it wrong and the alarm is programmed a whole UTC
# offset away: in America/Chicago a 06:45 alarm becomes 00:45 or 12:45, and the
# panel suspends and does NOT wake when it should — the worst outcome this
# script has, because there is no battery, no UPS and no LAN presence while
# asleep. So it is ESTABLISHED, in the order of authority, never asserted:
#
#   1. `timedatectl show -p LocalRTC` — systemd's own answer on a systemd box,
#      and exactly what `timedatectl set-local-rtc` would have changed;
#   2. /etc/adjtime's third line (LOCAL|UTC) — hwclock's record, which is what
#      systemd derives that answer from and what util-linux itself consults;
#   3. UTC. This image never runs `timedatectl set-local-rtc 1` and ships no
#      /etc/adjtime, so a stock Ubuntu autoinstall leaves the RTC in UTC — the
#      standard Linux configuration, and the one this panel is actually in.
#
# Returns 0 for LOCAL, 1 for UTC.
rtc_is_local() {
    local value
    if command -v timedatectl >/dev/null 2>&1; then
        value="$(timedatectl show -p LocalRTC --value 2>/dev/null || true)"
        case "$value" in
            yes|true|1) return 0 ;;
            no|false|0) return 1 ;;
        esac
    fi
    if [ -f "$ADJTIME_FILE" ]; then
        value="$(sed -n '3p' "$ADJTIME_FILE" 2>/dev/null | tr -d '[:space:]')"
        [ "$value" = "LOCAL" ] && return 0
        [ "$value" = "UTC" ] && return 1
    fi
    return 1
}

# utc_offset_at EPOCH — the local UTC offset, in seconds, AT that instant.
# "At that instant" matters: the offset on the far side of a DST boundary is not
# the offset now.
utc_offset_at() {
    local z sign hh mm
    z="$(date -d "@$1" +%z 2>/dev/null || echo "")"
    case "$z" in [+-][0-9][0-9][0-9][0-9]) ;; *) return 1 ;; esac
    sign="${z:0:1}"; hh="${z:1:2}"; mm="${z:3:2}"
    printf '%s' "$(( ${sign}1 * (10#$hh * 3600 + 10#$mm * 60) ))"
}

# next_wake_epoch HH:MM — the epoch of the NEXT LOCAL OCCURRENCE of that
# wall-clock time.
#
# Not "now + 86400". A fixed day of seconds is only a day when the offset does
# not move: on the night the clocks change it lands an hour early or an hour
# late (05:45 or 07:45 for a 06:45 wake), which for a panel that must be awake
# before the office is is a real miss. Stepping the CALENDAR DAY and re-reading
# the wall-clock time is what makes the alarm a wall-clock promise instead of a
# duration.
next_wake_epoch() {
    local wake="$1" today target now
    now="$(date +%s)"
    today="$(date +%F)"
    target="$(date -d "$today $wake" +%s 2>/dev/null || echo "")"
    [ -n "$target" ] || return 1
    case "$target" in ''|*[!0-9]*) return 1 ;; esac
    if [ "$target" -le "$now" ]; then
        target="$(date -d "$today $wake tomorrow" +%s 2>/dev/null || echo "")"
        [ -n "$target" ] || return 1
        case "$target" in ''|*[!0-9]*) return 1 ;; esac
    fi
    printf '%s' "$target"
}

# rtc_alarm_ok TARGET — READ THE ALARM BACK, because a zero exit is not evidence.
#
# rtcwake returning 0 says a call succeeded, not that an alarm exists: firmware,
# a wrapper, a container shim or a driver that quietly ignores the ioctl can all
# report success and program nothing at all. The panel would then suspend with
# no way back, which is the single failure this whole script is arranged to make
# impossible. So the alarm is verified against the kernel's own view of it.
#
# The kernel exposes wakealarm as seconds-since-epoch computed AS IF the RTC
# were UTC. When the RTC is in LOCAL time the readback is therefore shifted by
# exactly the local UTC offset — the same shift rtcwake applied when writing it
# — so the EXPECTATION is shifted with it rather than the check being loosened.
rtc_alarm_ok() {
    local target="$1" node="" candidate raw expected off drift
    for candidate in "$RTC_ROOT/rtc0/wakealarm" "$RTC_ROOT"/rtc*/wakealarm; do
        [ -r "$candidate" ] && { node="$candidate"; break; }
    done
    if [ -z "$node" ]; then
        log "WARNING: no readable wakealarm under $RTC_ROOT — the armed alarm cannot be VERIFIED."
        return 1
    fi
    raw="$(cat "$node" 2>/dev/null | tr -d '[:space:]')"
    if [ -z "$raw" ] || [ "$raw" = "0" ]; then
        log "WARNING: rtcwake reported success but $node is empty — NO alarm is programmed."
        return 1
    fi
    case "$raw" in *[!0-9]*) log "WARNING: $node reads '$raw', which is not an epoch"; return 1 ;; esac
    [ "${#raw}" -le 12 ] || { log "WARNING: $node reads '$raw', which is not an epoch"; return 1; }
    raw=$((10#$raw))   # decimal, never octal
    expected="$target"
    if rtc_is_local; then
        off="$(utc_offset_at "$target")" || off=0
        expected=$((target + off))
    fi
    drift=$((raw - expected)); [ "$drift" -lt 0 ] && drift=$(( - drift ))
    if [ "$drift" -gt 90 ]; then
        log "WARNING: the RTC alarm reads back as $raw, ${drift}s away from the $expected asked for."
        return 1
    fi
    return 0
}

# ── arm the RTC alarm for the next occurrence of SLEEP_END ───────────────────
# `rtcwake -m no` sets the alarm WITHOUT suspending, which is what lets us arm
# first and suspend as a separate, VERIFIED step.
# arm_rtc [HH:MM] — arm for the given wall-clock time, defaulting to SLEEP_END.
# The occupancy path passes the RTC_WAKE the decision reported, so the alarm is
# armed from the SAME value that defined the on-period rather than from a second
# read of the knob.
#
# Returns 0 only when an alarm has been armed AND read back. Every other outcome
# is a 1, and the caller's answer to a 1 is to stay awake.
arm_rtc() {
    local wake="${1:-$SLEEP_END}" target
    if ! target="$(next_wake_epoch "$wake")"; then
        log "WARNING: wake time '$wake' is not a time date(1) understands — NOT arming the RTC"
        return 1
    fi
    arm_rtc_at "$target" "$wake"
}

# arm_rtc_at EPOCH [HH:MM] — arm the alarm for an EPOCH computed by the caller
# and read it back. Night sleep (Sleep B) passes the end of the current window
# exactly as its pre-check measured the ten-minute margin against it, so the
# armed alarm IS that number and never a second computation of it; arm_rtc
# (the legacy path, NIGHT_SLEEP=off) still takes a time of day and resolves it
# here through next_wake_epoch. HH:MM is only what the journal compares the
# armed time against; it defaults to the epoch's own local time.
# Implements: LLR-1632
arm_rtc_at() {
    local target="$1" wake="${2:-}" frame flag
    case "$target" in ''|*[!0-9]*)
        log "WARNING: RTC target '$target' is not an epoch — NOT arming the RTC"
        return 1 ;;
    esac
    [ -n "$wake" ] || wake="$(date -d "@$target" +%H:%M)"
    if ! command -v rtcwake >/dev/null 2>&1; then
        log "WARNING: rtcwake not installed (util-linux) — cannot arm the primary wake"
        return 1
    fi
    if rtc_is_local; then frame="LOCAL"; flag="-l"; else frame="UTC"; flag="-u"; fi
    if ! rtcwake -m no "$flag" -t "$target" >/dev/null 2>&1; then
        log "WARNING: rtcwake failed to arm the alarm"
        return 1
    fi
    if ! rtc_alarm_ok "$target"; then
        log "WARNING: rtcwake exited 0 but no alarm could be verified — treating the"
        log "WARNING: morning wake as UNAVAILABLE rather than assuming it exists."
        return 1
    fi
    # ASSERTED in local terms, because local wall-clock is what the requirement
    # is written in and what the Owner reads off the journal. The one case where
    # these can honestly differ is a wake time inside the hour a spring-forward
    # skips, which has no local instant at all — so it is said out loud rather
    # than refused, once a year, with the alarm at the nearest real instant.
    if [ "$(date -d "@$target" +%H:%M)" != "$wake" ]; then
        log "WARNING: the armed alarm reads back as $(date -d "@$target" +%H:%M) local, not the"
        log "WARNING: $wake requested — a DST-skipped hour, or a wake time date(1) read loosely."
    fi
    # Stated in LOCAL terms, because local wall-clock is what the requirement is
    # written in and what the Owner reads off the journal.
    log "RTC alarm armed for $(date -d "@$target" '+%F %H:%M %Z') — local wall-clock $(date -d "@$target" +%H:%M), requested $wake, RTC frame $frame (primary wake)"
    return 0
}

# ── suspend, with SN-013's fail-safe in ONE place ────────────────────────────
# suspend_now [HH:MM] — arm the RTC for the given wake time, THEN suspend.
#
# Both the scheduled path (`start`) and the occupancy path call this, so the
# SN-013 edge case — "if the RTC alarm cannot even be ARMED, the panel refuses
# to suspend at all and falls back to backlight-off for that window" — is
# implemented once and cannot be true of one path and false of the other. A
# reachable panel beats a dark one, and an UNREACHABLE dark one is the outcome
# this guard exists to make impossible.
suspend_now() {
    # $2, the WAKE GUARD, is what tells the two callers apart:
    #   empty      — the SCHEDULED path. It never claimed to dim anything, so it
    #                has nothing to re-check and its behaviour is unchanged.
    #   "dark-only"— the occupancy path with no absence stamp to compare.
    #   <stamp>    — the occupancy path: the absence clock as it read AFTER the
    #                decision was applied. A touch wake deletes that file, so a
    #                stamp that no longer matches IS the tap, observed.
    local wake="${1:-$SLEEP_END}" guard="${2:-}" policy stamp
    policy="$(python3 "$SENSOR_POWER_POLICY" "$SENSOR_CONFIG" 2>/dev/null || echo 'KEEP_AWAKE=unknown')"
    if [ "$policy" != "KEEP_AWAKE=false" ]; then
        backlight_set off || true
        log "software sensor wake policy is ${policy#KEEP_AWAKE=} — display off, CPU remains awake"
        return 0
    fi
    if [ "$SLEEP_RTC_WAKE" = "true" ]; then
        if ! arm_rtc "$wake"; then
            # No guaranteed way back. Suspending anyway would risk a panel
            # that is dark until someone walks over and nudges a mouse —
            # so degrade to the L1 behaviour instead and say why.
            log "WARNING: RTC alarm unavailable — NOT suspending. Falling back to"
            log "WARNING: backlight-off for this window so the panel stays reachable."
            backlight_set off
            return 0
        fi
    else
        log "SLEEP_RTC_WAKE=false — suspending with the power button as the ONLY wake."
        log "USB wake is off (wall-wakeprep). This is a test mode."
    fi
    # THE LAST LOOK BEFORE S3, under the power lock. Everything above — the
    # policy read, arm_rtc — takes time, and the decision that got us here was
    # taken before any of it. If a tap landed in the meantime the panel is lit
    # and the absence clock has been cleared, and suspending now would take a
    # panel somebody is standing at off the LAN.
    if [ -n "$guard" ]; then
        if backlight_lit; then
            log "NOT suspending: the backlight is lit again since the decision was taken."
            log "A touch wake landed inside the decide-and-act window; the decider owns"
            log "the next tick and will re-decide from the current state."
            return 0
        fi
        if [ "$guard" != "dark-only" ]; then
            stamp="$(cat "$ABSENT_SINCE_FILE" 2>/dev/null || echo "")"
            if [ "$stamp" != "$guard" ]; then
                log "NOT suspending: the absence clock changed since the decision was taken"
                log "(a touch or sensor wake cleared it). Re-deciding on the next tick."
                return 0
            fi
        fi
    fi
    if ! stop_door_stream; then
        log "WARNING: Door stream broker could not be stopped — NOT suspending while a camera source may still be active."
        return 0
    fi
    if ! stop_amp_trigger; then
        log "WARNING: amplifier trigger OFF could not be verified — NOT suspending with a latching relay potentially energized."
        start_door_broker || true
        return 0
    fi
    log "suspending now"
    systemctl suspend || log "WARNING: systemctl suspend failed — the panel stays awake"
    # systemctl suspend returns only after resume (or immediately on failure).
    # Reconcile the configured service in either case; it establishes verified
    # OFF before monitoring audio again.
    if ! start_amp_trigger; then
        log "WARNING: amplifier trigger service did not restart after resume."
    fi
}

# write_absent_since EPOCH — record the absence start ATOMICALLY.
#
# A half-written clock is not a harmless glitch: a `1` left behind by a write
# interrupted at the wrong instant reads as 1970, i.e. five decades of absence,
# and the very next tick outside the on-period suspends the panel. So the value
# lands in a temp file in the same directory and is renamed over the target,
# which is atomic on the same filesystem — a reader sees either the old clock or
# the new one, never a prefix of one. (The decider range-checks it as well; this
# is the write half of the same guard.)
write_absent_since() {
    local tmp="$ABSENT_SINCE_FILE.$$"
    if ! printf '%s\n' "$1" > "$tmp" 2>/dev/null; then
        rm -f "$tmp" 2>/dev/null || true
        log "WARNING: cannot write the absence clock — the absence timer will keep restarting."
        return 1
    fi
    if ! mv -f "$tmp" "$ABSENT_SINCE_FILE" 2>/dev/null; then
        rm -f "$tmp" 2>/dev/null || true
        log "WARNING: cannot replace the absence clock — the absence timer will keep restarting."
        return 1
    fi
    return 0
}

# ── the occupancy evaluation (SN-015/SR-020) ─────────────────────────────────
# ONE call to the decider, ONE record applied. Read this and note what is NOT
# here: there is no `if present` around the backlight write and no second
# `if absent` around the suspend. Both come out of $BACKLIGHT and $POWER, which
# came out of the same invocation, so they cannot disagree.
# run_occupancy — the decide-and-act window, held under the power lock so no
# touch wake can land between the decision and the suspend it implies.
run_occupancy() {
    local status
    power_lock_acquire "the occupancy decision" || return 0
    run_occupancy_locked
    status=$?
    power_lock_release
    return $status
}

run_occupancy_locked() {
    local now minute out line k v backlight_failed= absent_stamp=
    local PRESENCE= BACKLIGHT= POWER= ON_PERIOD= RTC_WAKE= REASON= PRESENCE_REASON=
    local ABSENCE_CLOCK= CLOCK_REASON=

    if [ ! -f "$DECIDER" ]; then
        log "WARNING: $DECIDER is missing — occupancy cannot decide anything."
        log "WARNING: doing NOTHING (the panel stays awake and lit). This is the"
        log "WARNING: fail-safe direction: never suspend on a broken install."
        return 0
    fi

    now="$(date +%s)"
    minute="$(( 10#$(date +%H) * 60 + 10#$(date +%M) ))"
    mkdir -p "$ABSENCE_STATE_DIR" 2>/dev/null || true

    if ! out="$(python3 "$DECIDER"             --now-epoch "$now" --minute-of-day "$minute"             --presence-file "$WALL_PRESENCE_FILE"             --absent-since "$(cat "$ABSENT_SINCE_FILE" 2>/dev/null || echo "")"             --absence-enabled "$WALL_ABSENCE_ENABLED"             --absence-timeout-min "$WALL_ABSENCE_TIMEOUT_MIN"             --on-start "$SLEEP_END" --on-end "$SLEEP_START" 2>&1)"; then
        log "WARNING: the occupancy decider refused: $out"
        log "WARNING: doing NOTHING. A panel is never suspended on an undecided state."
        return 0
    fi
    while IFS= read -r line; do
        # Strip a trailing CR. python3 on a host whose stdout is CRLF-translated
        # (the dev box the hermetic suite runs on) would otherwise deliver
        # BACKLIGHT=$'off\r', which matches no case arm and silently does
        # NOTHING — a panel that decided to dim and then didn't, with a perfectly
        # green journal line saying "backlight=off". Cheap, and it removes a
        # whole class of invisible no-op.
        line=${line%$CR}
        k=${line%%=*}; v=${line#*=}
        case "$k" in
            PRESENCE|BACKLIGHT|POWER|ON_PERIOD|RTC_WAKE|REASON|PRESENCE_REASON|ABSENCE_CLOCK|CLOCK_REASON)
                printf -v "$k" '%s' "$v" ;;
        esac
    done <<EOF
$out
EOF

    # The absence clock is bookkeeping, and — like the backlight and the power
    # action — it is bookkeeping the DECIDER dictates. What the shell must not do
    # is run the clock on its own rule: "absent, so start counting" would keep
    # counting straight through the on-period, and an absence that began at
    # midday would then arrive at 22:00 already carrying ten hours and suspend on
    # the first tick outside — the hour OUTSIDE the on-period, which is the whole
    # rule, never observed. ABSENCE_CLOCK says start, clear, or leave it alone.
    #
    # An unrecognised or empty value (an older decider) is deliberately the
    # do-nothing arm: a clock that never starts is a panel that never suspends.
    case "$ABSENCE_CLOCK" in
        start)   [ -f "$ABSENT_SINCE_FILE" ] || write_absent_since "$now" ;;
        # "restart" and not "start": the file may EXIST and still be unusable —
        # a truncated "1", a stamp from the future — and leaving it in place
        # would mean the decider rejects it again on every tick while the panel
        # never accumulates any absence at all. It is replaced with now.
        restart) write_absent_since "$now" ;;
        clear)   rm -f "$ABSENT_SINCE_FILE" 2>/dev/null || true ;;
        *)       : ;;
    esac

    log "occupancy: presence=$PRESENCE on_period=$ON_PERIOD backlight=$BACKLIGHT power=$POWER clock=$ABSENCE_CLOCK"
    [ -n "$CLOCK_REASON" ] && log "occupancy: $CLOCK_REASON"
    log "occupancy: $PRESENCE_REASON"
    log "occupancy: $REASON"

    case "$BACKLIGHT" in
        on)  backlight_set on || log "WARNING: the screen could not be lit — see above." ;;
        off) backlight_set off || backlight_failed=1 ;;
        *)   : ;;   # "unchanged" — absence detection is off; touch nothing.
    esac
    if [ "$POWER" = "suspend" ]; then
        # THE BACKLIGHT IS A PRECONDITION OF THIS SUSPEND, not a cosmetic step
        # beside it. The decision being applied is "nobody is here: go dark, then
        # sleep", and SR-020 states the dark half as a requirement. If the node is
        # missing or read-only the dark half did not happen, and suspending anyway
        # would take the panel off the LAN having satisfied neither half — the one
        # combination that is both wrong and unreachable. Staying awake with a lit
        # screen is a visible nuisance somebody can SSH into and fix, so that is
        # the direction this fails in.
        #
        # Note the asymmetry, and it is deliberate: the SCHEDULED path below is
        # untouched by this: it never claimed to dim anything, and its behaviour
        # with absence detection off must stay exactly what it was.
        if [ -n "$backlight_failed" ]; then
            log "WARNING: the decision was backlight-off THEN suspend, but the backlight"
            log "WARNING: could not be turned off. NOT suspending: a panel that sleeps"
            log "WARNING: without having gone dark is unreachable AND still lit."
            return 0
        fi
        if [ "$SLEEP_MODE" = "suspend" ]; then
            # The absence clock AS IT READS NOW, after this decision's own
            # bookkeeping. suspend_now compares it again at the last moment, so
            # a wake that clears the file aborts the suspend rather than racing it.
            absent_stamp="$(cat "$ABSENT_SINCE_FILE" 2>/dev/null || echo "")"
            [ -n "$absent_stamp" ] || absent_stamp="dark-only"
            suspend_now "$RTC_WAKE" "$absent_stamp"
        else
            # SLEEP_MODE=backlight is SN-013's graceful degradation for a
            # firmware whose S3 resume misbehaves. The occupancy decision is the
            # same; only the mechanism it is allowed to use is narrower, and the
            # backlight is already off from the write above.
            log "SLEEP_MODE=backlight — the absence timeout expired, staying awake with the"
            log "screen dark rather than suspending."
        fi
    fi
}

# ══ Sleep B: night sleep, the morning edge, and every resume ═════════════════
# HomeHub docs/SLEEP_B_DESIGN_v5_2026-11-11.md sections 6 and 7. The panel
# shell decides; the root helper admits (wall-local-setup.py `sleep`); this file
# executes. Every rule that the helper also applies (the window, the margin, the
# stamp ages, the holds, the sensor read) is wall_night_admission.py's, run as a
# command, so the two cannot disagree.

# Seconds. The first four are knobs ONLY so the hermetic suite can exercise the
# deadline and the restore wait without real minutes, as POWER_LOCK_WAIT is;
# systemd passes no environment, so production always runs the defaults.
SYNC_TEARDOWN_DEADLINE_S="${SYNC_TEARDOWN_DEADLINE_S:-70}"        # two 30 s unmounts plus slack
SYNC_RESTORE_WAIT_S="${SYNC_RESTORE_WAIT_S:-300}"
RESUME_AMP_CHECK_S="${RESUME_AMP_CHECK_S:-10}"
RESUME_CAMERA_WAIT_S="${RESUME_CAMERA_WAIT_S:-60}"
POWER_POLL_S="${POWER_POLL_S:-1}"
COMMIT_MARGIN_S=300                                    # 5 min on the ARMED alarm
SYNC_UNITS="wall-sync-frame.timer wall-sync-frame.service wall-sync.service"

# night_admission ARGS... — the shared rules, with this run's wall.env and clock.
# stdout is the answer; its warnings go to stderr, i.e. this unit's journal.
night_admission() {
    local out status
    out="$(python3 "$ADMISSION" "$@" --env-file "$ENV_FILE" --now-epoch "$(date +%s)")"
    status=$?
    printf '%s\n' "${out//$CR/}"
    return "$status"
}

# answer_field KEY TEXT — the value of KEY=... in a night_admission answer.
answer_field() {
    printf '%s\n' "$2" | sed -n "s/^$1=//p" | head -1
}

# The saved sensor settings' answer to "does presence detection keep the CPU
# awake": KEEP_AWAKE=true|false|unknown (wall-sensor-power-policy.py). True is
# the design's "presence detection is configured".
sensor_power_policy() {
    local policy
    policy="$(python3 "$SENSOR_POWER_POLICY" "$SENSOR_CONFIG" 2>/dev/null || echo 'KEEP_AWAKE=unknown')"
    printf '%s' "${policy%$CR}"
}

# night_wake_check — 0 when nothing has overtaken the sleep request: no wake
# requested and no control input at or after it, and no screen woken within
# the absence minutes. Sets night_wake_reason when it fails.
# Implements: LLR-1633, LLR-1635
night_wake_check() {
    local requested stamp
    night_wake_reason=
    if ! requested="$(read_stamp "$REQUESTED_SLEEP_FILE")"; then
        night_wake_reason="the sleep request stamp is gone"
        return 1
    fi
    if stamp="$(read_stamp "$WAKE_REQUESTED_FILE")" && [ "$stamp" -ge "$requested" ]; then
        night_wake_reason="a wake was requested at or after the sleep request"
        return 1
    fi
    if stamp="$(read_stamp "$CONTROL_ACTIVITY_FILE")" && [ "$stamp" -ge "$requested" ]; then
        night_wake_reason="the panel was used at or after the sleep request"
        return 1
    fi
    if stamp="$(read_stamp "$WAKE_STAMP_FILE")" \
            && [ $(( $(power_now_s) - stamp )) -lt $(( WALL_NIGHT_ABSENCE_MIN * 60 )) ]; then
        night_wake_reason="the screen was woken less than ${WALL_NIGHT_ABSENCE_MIN} min ago"
        return 1
    fi
    return 0
}

# unit_prop UNIT PROPERTY — one systemd property's value (empty when unset).
unit_prop() {
    systemctl show -p "$2" --value "$1" 2>/dev/null | tr -d '\r' | head -1
}

# 0 when UNIT is inactive (or failed) with no job: nothing is still stopping.
sync_unit_settled() {
    local job
    job="$(unit_prop "$1" Job)"
    case "$job" in ''|0) ;; *) return 1 ;; esac
    case "$(unit_prop "$1" ActiveState)" in inactive|failed|'') return 0 ;; esac
    return 1
}
sync_all_settled() {
    local unit
    for unit in $SYNC_UNITS; do
        sync_unit_settled "$unit" || return 1
    done
    return 0
}

# Step 6: record which sync units were running, stop all three without
# blocking, and poll once a second until they are inactive with no job, checking
# for a wake on every poll. A wake aborts at once; the 70 s deadline aborts too.
# Either way the stop jobs may still be running, which the restore respects.
# Implements: LLR-1633
night_sync_teardown() {
    local unit started
    night_sync_was_running=
    for unit in $SYNC_UNITS; do
        case "$(unit_prop "$unit" ActiveState)" in
            active|activating|reloading) night_sync_was_running="$night_sync_was_running $unit" ;;
        esac
    done
    night_sync_stopped=1
    log "media sync: stopping (running before:${night_sync_was_running:- none})"
    # shellcheck disable=SC2086 # the unit list is a fixed word list
    systemctl stop --no-block $SYNC_UNITS >/dev/null 2>&1 ||
        log "WARNING: systemctl stop --no-block of the media sync units failed"
    started="$(power_now_s)"
    while :; do
        if ! night_wake_check; then
            night_abort_reason="$night_wake_reason (during the media sync teardown)"
            return 1
        fi
        sync_all_settled && return 0
        if [ $(( $(power_now_s) - started )) -ge "$SYNC_TEARDOWN_DEADLINE_S" ]; then
            log "media sync teardown did not finish within ${SYNC_TEARDOWN_DEADLINE_S} s; NOT suspending"
            night_abort_reason="the media sync teardown missed its ${SYNC_TEARDOWN_DEADLINE_S} s deadline"
            return 1
        fi
        sleep "$POWER_POLL_S"
    done
}

# The abort's sync restore, run AFTER the power lock is released. It never
# starts a unit while any of the three still has a job or is deactivating (a
# client that gave up is not proof the stop finished), and it restores exactly
# the states recorded in step 6: the timer if it was active, a sync service only
# if that service was running. A sync that was not running is not started.
# Implements: LLR-1636
night_sync_restore() {
    local started unit
    [ -n "${night_sync_stopped:-}" ] || return 0
    started="$(power_now_s)"
    until sync_all_settled; do
        if [ $(( $(power_now_s) - started )) -ge "$SYNC_RESTORE_WAIT_S" ]; then
            log "media sync still stopping; its timer stays off until the next resume or boot"
            return 0
        fi
        sleep "$POWER_POLL_S"
    done
    case " $night_sync_was_running " in *" wall-sync-frame.timer "*)
        systemctl start wall-sync-frame.timer >/dev/null 2>&1 ||
            log "WARNING: wall-sync-frame.timer did not restart" ;;
    esac
    for unit in wall-sync.service wall-sync-frame.service; do
        case " $night_sync_was_running " in *" $unit "*)
            systemctl start --no-block "$unit" >/dev/null 2>&1 ||
                log "WARNING: $unit did not restart" ;;
        esac
    done
    log "media sync restored (was running:${night_sync_was_running:- none})"
}

# The amplifier detector's state, as night-sleep records it in amp-state:
# active, inactive (enabled but not running) or disabled (not enabled - the
# `panel` audio mode - or not installed).
amp_detector_state() {
    if ! systemctl cat wall-amp-trigger.service >/dev/null 2>&1; then
        echo disabled
    elif systemctl is-active --quiet wall-amp-trigger.service; then
        echo active
    elif systemctl is-enabled --quiet wall-amp-trigger.service; then
        echo inactive
    else
        echo disabled
    fi
}

# Step 7: record the detector's state and stop it with the relay OFF verified.
# Implements: LLR-1634
night_amp_stop() {
    night_amp_state="$(amp_detector_state)"
    printf '%s\n' "$night_amp_state" > "$AMP_STATE_FILE" 2>/dev/null ||
        log "WARNING: could not record $AMP_STATE_FILE; the resume will start the detector if it is enabled"
    case "$night_amp_state" in
        active)
            stop_amp_trigger || { night_abort_reason="the amplifier relay OFF could not be verified"; return 1; } ;;
        inactive)
            [ "$(tr -d '[:space:]' < "$AMP_SAFE_STATE" 2>/dev/null)" = "OFF" ] ||
                { night_abort_reason="amplifier relay state unverified"; return 1; } ;;
    esac
    return 0
}

# Step 9: restore what this run stopped, journal, release, then the sync.
# Implements: LLR-1636
night_abort() {
    # The screen first: if THIS attempt turned it off (the no-camera case), it
    # goes back on at the level it had, which also readies the Door broker. An
    # aborted sleep must leave the panel as it found it, and a lit panel left
    # dark and awake is neither state the specification allows (Sol, fix round 1).
    if [ -n "${night_darkened:-}" ]; then
        backlight_set on || log "WARNING: the screen this attempt turned off could not be lit again — see above."
    elif backlight_lit; then
        start_door_broker || log "WARNING: the Door broker did not restart after the abort"
    fi
    if [ "${night_amp_state:-}" = active ]; then
        start_amp_trigger || log "WARNING: the amplifier detector did not restart after the abort"
    fi
    [ -z "${night_amp_state:-}" ] || rm -f "$AMP_STATE_FILE" 2>/dev/null || true
    log "NOT suspending: $1"
    power_lock_release
    night_sync_restore
}

# Step 8: the commit checks, all short, immediately before the suspend call.
# The window; the alarm armed in step 4 still reads back AND is at least five
# minutes away (both in epoch seconds, the RTC's frame applied by
# rtc_alarm_ok); the wake check; the release and SSH holds; and LAST, a fresh
# sensor read showing no fresh presence. Sets night_observable.
# Implements: LLR-1635
night_commit_checks() {
    local left out status
    if ! night_admission --window >/dev/null; then
        night_abort_reason="the night window closed during the preparation"; return 1
    fi
    if ! rtc_alarm_ok "$night_target"; then
        night_abort_reason="the armed RTC alarm no longer reads back"; return 1
    fi
    left=$(( night_target - $(date +%s) ))
    if [ "$left" -lt "$COMMIT_MARGIN_S" ]; then
        night_abort_reason="only ${left} s are left before the RTC wake (at least ${COMMIT_MARGIN_S} needed)"; return 1
    fi
    if ! night_wake_check; then
        night_abort_reason="$night_wake_reason"; return 1
    fi
    out="$(night_admission --holds --no-music)"; status=$?
    case "$status" in
        0) ;;
        1) night_abort_reason="held:$(answer_field HELD "$out")"; return 1 ;;
        *) night_abort_reason="the hold probes could not run (exit $status)"; return 1 ;;
    esac
    out="$(night_admission --presence)" ||
        { night_abort_reason="the final sensor read could not run"; return 1; }
    if [ "$(answer_field PRESENT "$out")" = yes ]; then
        night_abort_reason="someone was seen at the final look"; return 1
    fi
    night_observable="$(answer_field OBSERVABLE "$out")"
    return 0
}

# `night-sleep`: section 6.1, steps 1 to 9. Never fatal: every failure is a
# journal line and exit 0, and every abort restores what it stopped.
# Implements: SR-181, LLR-1631, LLR-1632, LLR-1633, LLR-1634, LLR-1635, LLR-1636
run_night_sleep() {
    local out status mode target
    night_abort_reason= night_sync_stopped= night_sync_was_running= night_amp_state=
    night_target= night_observable= night_darkened=
    # 1. The lock; this unit may wait the full POWER_LOCK_WAIT.
    if ! power_lock_acquire "night sleep"; then
        log "NOT suspending: another power decision holds the lock"
        return 0
    fi
    # 2. The pre-check. Nothing has been touched yet.
    if ! read_stamp "$REQUESTED_SLEEP_FILE" >/dev/null; then
        log "NOT suspending: no current sleep request is recorded in $REQUESTED_SLEEP_FILE"
        power_lock_release; return 0
    fi
    out="$(night_admission --precheck)"; status=$?
    if [ "$status" -ne 0 ]; then
        log "NOT suspending: $(answer_field REFUSED "$out" | grep . || echo "the admission check could not run (exit $status)")"
        power_lock_release; return 0
    fi
    mode="$(answer_field MODE "$out")"; target="$(answer_field TARGET "$out")"
    # 3. Observe stops here: the target computed, never written.
    if [ "$mode" != suspend ]; then
        log "night sleep: WOULD suspend now; RTC target $(date -d "@$target" '+%F %H:%M %Z') ($target)"
        power_lock_release; return 0
    fi
    night_target="$target"
    # 4. Arm the RTC for the end of the current window, as the pre-check measured it.
    if ! arm_rtc_at "$target" "$SLEEP_END"; then
        log "NOT suspending: RTC alarm unavailable"
        power_lock_release; return 0
    fi
    # 5. The Door broker (it follows the display, so it is usually stopped already).
    if ! stop_door_stream; then night_abort "the Door broker could not be stopped"; return 0; fi
    if ! night_wake_check; then night_abort "$night_wake_reason"; return 0; fi
    # 6. The media sync, polled to completion under the 70 s deadline.
    if ! night_sync_teardown; then night_abort "$night_abort_reason"; return 0; fi
    # 7. Music while the detector still publishes, then the amplifier.
    out="$(night_admission --music)"; status=$?
    case "$status" in
        0) ;;
        1) night_abort "held:music (music is playing to the speakers)"; return 0 ;;
        *) night_abort "the music probe could not run (exit $status)"; return 0 ;;
    esac
    if ! night_amp_stop; then night_abort "$night_abort_reason"; return 0; fi
    # 8. The final look.
    if ! night_commit_checks; then night_abort "$night_abort_reason"; return 0; fi
    if [ "$night_observable" != yes ]; then
        # No working camera: the screen goes off as the panel sleeps. A refusal
        # (the power-button warning hold) is an abort.
        local was_lit=
        backlight_lit && was_lit=1
        if ! backlight_set off; then
            night_abort "the screen could not be turned off for a sleep without a working camera"; return 0
        fi
        # Recorded only when THIS attempt darkened a lit screen, so an abort from
        # here on lights it again (night_abort) and never lights one that was dark.
        [ -n "$was_lit" ] && night_darkened=1
    fi
    if ! write_stamp "$SUSPEND_REQUESTED_FILE"; then
        night_abort "the suspend-requested stamp could not be written"; return 0
    fi
    log "final look passed; suspending now"
    if ! systemctl suspend --no-block; then
        night_abort "systemctl suspend failed"; return 0
    fi
    power_lock_release
    return 0
}

# Whether this resume was the morning alarm: the alarm has been consumed (the
# wakealarm node reads empty) and the time is within a minute of SLEEP_END.
resume_kind() {
    local node raw now_min end_min diff
    for node in "$RTC_ROOT/rtc0/wakealarm" "$RTC_ROOT"/rtc*/wakealarm; do
        [ -r "$node" ] && break
        node=
    done
    [ -n "$node" ] || { echo other; return; }
    raw="$(tr -d '[:space:]' < "$node" 2>/dev/null)"
    case "$raw" in ''|0) ;; *) echo other; return ;; esac
    now_min=$(( 10#$(date +%H) * 60 + 10#$(date +%M) ))
    end_min=$(( 10#${SLEEP_END%%:*} * 60 + 10#${SLEEP_END##*:} ))
    diff=$(( now_min - end_min )); [ "$diff" -lt 0 ] && diff=$(( - diff ))
    [ "$diff" -gt 720 ] && diff=$(( 1440 - diff ))
    if [ "$diff" -le 1 ]; then echo rtc; else echo other; fi
}

# Step 4 of `resumed`: with presence detection configured, the camera must be
# capturing within 60 s; if not, ONE wall-sensors restart (a shell that missed
# the resume never sent the sensor service its own `resume` call). Sets
# resume_camera for the summary line.
# Implements: LLR-1639
resume_camera_check() {
    local started out
    started="$(power_now_s)"
    while :; do
        if out="$(night_admission --camera 2>/dev/null)"; then
            resume_camera="capturing"; return 0
        fi
        [ $(( $(power_now_s) - started )) -ge "$RESUME_CAMERA_WAIT_S" ] && break
        sleep "$POWER_POLL_S"
    done
    out="$(answer_field CAMERA "$out")"
    log "camera not capturing ${RESUME_CAMERA_WAIT_S} s after the resume (${out:-unknown}); restarting wall-sensors once"
    if systemctl restart wall-sensors.service >/dev/null 2>&1; then
        resume_camera="restarted (was ${out:-unknown})"
    else
        resume_camera="NOT capturing; the wall-sensors restart failed"
        log "WARNING: systemctl restart wall-sensors.service failed"
    fi
}

# resume_boundary PREVIOUS_RESUME RESUME — the uptime second this cycle's sleep
# began, printed. A wake stamped at or after it lit the screen for someone after
# the machine stopped, so `resumed` must leave that screen alone.
#
# THE RACE THIS CLOSES (Sol, fix round 1): after a mouse or power-button resume
# the root helper can light the screen BEFORE systemd starts wall-resume.service,
# and nothing orders the two. Comparing wakes with this handler's own start
# discarded a wake that landed in an earlier whole second, and blanked an
# occupied panel. So the boundary is the moment the machine went to sleep:
#   1. sleep-entered, stamped by the wall-sleep-entered system-sleep hook at
#      `pre`, for every suspend whoever started it;
#   2. else suspend-requested, night-sleep's own stamp at its final look;
#   3. else RESUME itself (an image without the hook, a suspend nobody stamped),
#      which is the old behaviour and says so.
# Each candidate counts only when it is newer than the PREVIOUS cycle's resume,
# so a stamp left over from an earlier night is never this night's boundary.
# Implements: SR-184, LLR-1639
resume_boundary() {
    local previous="$1" resume="$2" name stamp
    for name in "$ENTERED_SLEEP_FILE" "$SUSPEND_REQUESTED_FILE"; do
        if stamp="$(read_stamp "$name")" && [ "$stamp" -gt "$previous" ] && [ "$stamp" -le "$resume" ]; then
            printf '%s' "$stamp"
            return 0
        fi
    done
    log "resume: no record of when this sleep began; wakes count from the resume handler's own start" >&2
    printf '%s' "$resume"
}

# Read a sysfs field as unsigned decimal. An absent, unreadable or malformed
# value returns the printable sentinel unknown.
# Implements: SR-184, LLR-1781, LLR-1782
resume_backlight_value() {
    local value
    if [[ -f "$1" ]] && value="$(cat "$1" 2>/dev/null)" && [[ "$value" =~ ^[0-9]+$ ]]; then
        printf '%s' "$value"
    else
        printf 'unknown'
    fi
}

# `resumed`: section 6.2. After EVERY resume, whoever suspended.
# Implements: SR-184, LLR-1639, LLR-1781, LLR-1782
run_resumed() {
    local previous resume boundary stamp policy backlight amp_record amp level device found maximum
    previous="$(read_stamp "$LAST_RESUME_FILE" || echo 0)"
    write_stamp "$LAST_RESUME_FILE" || true
    resume="$(read_stamp "$LAST_RESUME_FILE" || power_now_s)"
    boundary="$(resume_boundary "$previous" "$resume")"
    policy="$(sensor_power_policy)"
    found=unknown
    maximum=unknown
    if device="$(backlight_dir)"; then
        found="$(resume_backlight_value "$device/brightness")"
        maximum="$(resume_backlight_value "$device/max_brightness")"
    fi
    log "resume found the backlight at $found of $maximum"
    # 2. The backlight, under the power lock. A wake that already lit the
    # screen for someone - stamped at or after the moment the machine went to
    # sleep, NOT merely after this handler started - is left alone.
    if power_lock_acquire "the resume"; then
        if { stamp="$(read_stamp "$WAKE_REQUESTED_FILE")" && [ "$stamp" -ge "$boundary" ]; } \
                || { stamp="$(read_stamp "$WAKE_STAMP_FILE")" && [ "$stamp" -ge "$boundary" ]; }; then
            backlight="left lit (a wake landed after the machine went to sleep)"
            # A stamped request can reach the lock before its wake writer.
            # Re-read under the lock and lift a lingering floor for that wake.
            if device="$(backlight_dir)" &&
                    level="$(resume_backlight_value "$device/brightness")" &&
                    [ "$level" -ge 1 ] 2>/dev/null && [ "$level" -le "$RESUME_FLOOR" ]; then
                if backlight_set on; then
                    backlight="left lit (restored from resume floor for a wake after sleep began)"
                else
                    backlight="NOT lit (could not restore from resume floor for a wake after sleep began)"
                fi
            fi
        elif [ "$policy" = "KEEP_AWAKE=true" ]; then
            # DISPLAY_OFF. Written whatever the screen shows: the firmware or
            # the driver may restore a level on resume. `keep` leaves the level
            # remembered before the night alone.
            if backlight_set off keep; then backlight="0"; else backlight="NOT dark (see above)"; fi
        else
            if backlight_set on; then
                level="$(cat "$(backlight_dir)/brightness" 2>/dev/null | tr -d '[:space:]')"
                backlight="${level:-on}"
            else
                backlight="NOT lit (see above)"
            fi
        fi
        power_lock_release
    else
        backlight="untouched (the power lock is held)"
    fi
    # 3. The amplifier detector, from the state night-sleep recorded.
    amp_record="$(tr -d '[:space:]' < "$AMP_STATE_FILE" 2>/dev/null)"
    case "$amp_record" in
        active|'')
            if systemctl cat wall-amp-trigger.service >/dev/null 2>&1 \
                    && systemctl is-enabled --quiet wall-amp-trigger.service; then
                start_amp_trigger || true
                sleep "$RESUME_AMP_CHECK_S"
                if systemctl is-active --quiet wall-amp-trigger.service; then
                    amp="active"
                else
                    amp="NOT active ${RESUME_AMP_CHECK_S} s after its start"
                    log "WARNING: the amplifier detector is not active after the resume; its restart policy owns it now"
                fi
            else
                amp="not enabled"
            fi ;;
        *) amp="left $amp_record" ;;
    esac
    rm -f "$AMP_STATE_FILE" 2>/dev/null || true
    # 4. The camera, when presence detection is configured.
    resume_camera="not configured"
    [ "$policy" = "KEEP_AWAKE=true" ] && resume_camera_check
    # 5. One line for the night report.
    log "resumed ($(resume_kind)) at $(date '+%F %H:%M:%S'); backlight $backlight; amplifier $amp; camera $resume_camera"
}

# `end` with night sleep on: section 6.2 step 2's policy only. Lights the screen
# when presence detection is NOT configured (LOCKED); with it configured the
# screen stays as it is until someone is seen (DISPLAY_OFF). Nothing else.
# Implements: LLR-1638
run_window_end() {
    local policy
    policy="$(sensor_power_policy)"
    log "sleep window closed at $SLEEP_END (NIGHT_SLEEP=$NIGHT_SLEEP); sensor wake policy ${policy#KEEP_AWAKE=}"
    if [ "$policy" = "KEEP_AWAKE=true" ]; then
        log "presence detection is configured: the screen stays as it is until someone is seen"
        return 0
    fi
    if ! power_lock_acquire "the morning edge"; then
        log "WARNING: the morning edge could not take the power lock; the screen is left as it is"
        return 0
    fi
    backlight_set on || log "WARNING: the screen could not be lit at the end of the window — see above."
    power_lock_release
}

case "${1:-}" in
    start)
        # NIGHT SLEEP (Sleep B, SR-182): with NIGHT_SLEEP observe or suspend,
        # SLEEP_START only opens the window. No backlight write, no suspend, no
        # Door stop: nothing happens at 22:00 by itself, so working late at the
        # panel is undisturbed. The legacy schedule below runs only with
        # NIGHT_SLEEP=off. Implements: LLR-1638
        if [ "$NIGHT_SLEEP" != off ]; then
            log "sleep window open until $SLEEP_END (NIGHT_SLEEP=$NIGHT_SLEEP)"
            exit 0
        fi
        # HANDOVER. With absence detection on, 22:00 is no longer a suspend: the
        # absence timer owns the suspend and this boundary is just another
        # occupancy evaluation, so nobody standing at the panel at 22:00 gets
        # slept on. With it off, everything below is byte-for-byte the old path.
        if [ "$WALL_ABSENCE_ENABLED" = "true" ]; then
            log "SLEEP_START reached with absence detection ENABLED — the absence timer"
            log "owns the suspend from here (WALL_ABSENCE_TIMEOUT_MIN=$WALL_ABSENCE_TIMEOUT_MIN)."
            run_occupancy
            exit 0
        fi
        log "entering the sleep window (SLEEP_MODE=$SLEEP_MODE, until $SLEEP_END)"
        if [ "$SLEEP_MODE" = "suspend" ]; then
            suspend_now "$SLEEP_END"
        else
            backlight_set off
        fi
        ;;
    occupancy)
        run_occupancy
        ;;
    night-sleep)
        # wall-night-sleep.service, started by the root helper's `sleep` verb.
        run_night_sleep
        ;;
    resumed)
        # wall-resume.service, after every resume.
        run_resumed
        ;;
    end)
        if [ "$NIGHT_SLEEP" != off ]; then
            run_window_end
            exit 0
        fi
        log "leaving the sleep window (SLEEP_MODE=$SLEEP_MODE)"
        # With absence detection on, 06:45 opens the ON-PERIOD rather than
        # commanding a lit screen: whether the backlight comes on is the
        # occupancy decision's to make, exactly as it is at every other minute.
        # Deferring here is what stops this boundary from being a SECOND writer
        # of the backlight that disagrees with the decider a minute later.
        if [ "$WALL_ABSENCE_ENABLED" = "true" ]; then
            run_occupancy
            exit 0
        fi
        # Restoring the backlight is safe and idempotent in BOTH modes: in suspend
        # mode it is a no-op unless a failed arm_rtc degraded us to L1 above.
        backlight_set on
        ;;
    sensor-wake)
        # The root helper independently validated a fresh positive observation.
        # This changes display state only; it never changes lock authority.
        #
        # STAMPED BEFORE THE LOCK, then SERIALISED (Sleep B v5 sections 4.1 and
        # 6.1). The stamp lets a night-sleep preparation abort at its next wake
        # check even while this wake waits; the lock (3 s from the helper)
        # orders this write against display-off, touch-wake and the suspend.
        # A decline is 75, like touch-wake's, and the shell retries the same
        # observation a second later. Implements: LLR-1637
        stamp_wake_request
        if ! power_lock_acquire "the sensor wake"; then
            log "sensor wake DECLINED: a power decision is in flight; the shell retries."
            exit 75
        fi
        rm -f "$ABSENT_SINCE_FILE" 2>/dev/null || true
        mark_wake
        backlight_set on
        sensor_wake_status=$?
        power_lock_release
        if [ "$sensor_wake_status" -ne 0 ]; then
            log "sensor wake FAILED: the backlight did not come on (backlight_set exited $sensor_wake_status)."
            exit "$sensor_wake_status"
        fi
        ;;
    touch-wake)
        # The root-owned evdev witness in wall-local-setup.py observed one
        # physical contact while every backlight read zero. Behaviourally this
        # is `sensor-wake`; the separate arm exists so the journal attributes
        # the restore to the tap rather than to an anonymous sensor claim.
        #
        # Clearing the absence stamp restarts the absence clock from the
        # contact, so an absence-enabled panel cannot re-dark on the very next
        # occupancy tick. The witness asserts no presence and writes no
        # presence file; the decider keeps deciding. No re-sleep timer is
        # added here or anywhere (LLR-913).
        # Serialized against the occupancy decide-and-act window: a tap must
        # never light a panel whose suspend is already in flight. Declining is
        # the honest outcome — the witness journals the failure, does NOT arm
        # its rate limit, and the next tap tries again a moment later.
        # The request is stamped BEFORE the wait (Sleep B, LLR-1637), so a
        # night-sleep preparation holding the lock aborts at its next check.
        stamp_wake_request
        if ! power_lock_acquire "the touch wake"; then
            log "touch wake DECLINED: a power decision is in flight. Not lighting a"
            log "panel that may be mid-suspend; tap again."
            exit 75
        fi
        log "touch witness observed a contact on the dark panel — restoring the backlight"
        rm -f "$ABSENT_SINCE_FILE" 2>/dev/null || true
        # Stamped BEFORE the write, so a display-off already waiting on this lock
        # sees the wake even if the backlight write itself is slow.
        mark_wake
        # CAPTURE the write's status. This script runs `set -u`, NOT `set -e`,
        # so a discarded status here is a silent lie the whole way up: the arm
        # would exit 0 on a backlight that never came on, the witness would
        # take that as a completed wake and arm its 2 s rate limit against a
        # panel that is still dark, and the journal would report a successful
        # touch wake. backlight_set already READS THE LEVEL BACK, so its
        # non-zero is the strongest evidence in this script that nothing
        # happened — it must not be the one status that gets thrown away.
        backlight_set on
        touch_wake_status=$?
        # Release first, always: the next tap and the next occupancy tick both
        # need the lock whether or not this write landed.
        power_lock_release
        if [ "$touch_wake_status" -ne 0 ]; then
            log "touch wake FAILED: the backlight did not come on (backlight_set exited"
            log "$touch_wake_status; the WARNING above says which check refused)."
            log "The tap is NOT recorded as a wake, so the witness will try again on the next contact."
            exit "$touch_wake_status"
        fi
        ;;
    panel-display-off)
        # WSN-057 has one display-off writer: the panel knows both FULLSCREEN
        # and its derived 30 s absence. WALL_ABSENCE_ENABLED stays false, so
        # run_occupancy remains available but cannot contest this write. The
        # schedule/one-hour suspend authority deliberately remains here in the
        # image; it is a different decision with RTC and reachability duties.
        #
        # Take the same lock as touch-wake. A dark request and a concurrent tap
        # must serialize rather than interleave two read-back-backed writes.
        if ! power_lock_acquire "the panel display-off request"; then
            log "panel display-off DECLINED: a power decision is in flight."
            exit 75
        fi
        # THE CONCLUSION IS RE-CHECKED AFTER THE LOCK, NOT ONLY BEFORE IT. The
        # panel decided "nobody for 30 s" before this process ever started; if a
        # wake landed while this request was queued behind the lock, that
        # conclusion has been overtaken by evidence and must not be acted on.
        # Declining is honest and cheap: the panel is still watching, and if the
        # room really is empty its next poll concludes so again.
        if wake_is_recent; then
            log "panel display-off DECLINED: the screen was woken while this request waited."
            power_lock_release
            exit 75
        fi
        log "panel concluded FULLSCREEN absence — turning the display off"
        # backlight_set is idempotent and verifies the level it asked for; an
        # already-dark display is therefore success, not a failed conclusion.
        backlight_set off
        panel_display_off_status=$?
        power_lock_release
        if [ "$panel_display_off_status" -ne 0 ]; then
            log "panel display-off FAILED: the backlight did not turn off (backlight_set exited $panel_display_off_status)."
            exit "$panel_display_off_status"
        fi
        ;;
    power-button-wake)
        # WSN-098 (SR-094, LLR-1185). wall-power-button.service counted a first
        # press of the power button and is about to show the full-screen "press
        # again within 5 s" warning, which must be readable on a dark panel.
        # Root counted the press from a kernel input node, so like touch-wake
        # this is witnessed evidence, not a peer's claim, and it is the same
        # serialized restore: same lock, same stamp, same read-back.
        #
        # It also writes the warning HOLD (POWER_BUTTON_HOLD_FILE above), so no
        # backlight-off can land while the warning is up.
        #
        # TWO DIFFERENCES FROM touch-wake, both deliberate:
        #  * A LIT PANEL IS LEFT EXACTLY AS IT IS. The daemon calls this on
        #    every first press, lit or dark, and `backlight_set on` on a lit
        #    panel would write the remembered level over whatever the panel is
        #    showing now. The stamp is still written, so a display-off that
        #    was already queued behind the lock declines rather than blanking
        #    the warning (wake_is_recent).
        #  * The absence clock is cleared only when the screen was dark, like
        #    the other wake arms; pressing a button is not a presence claim
        #    beyond that.
        # Stamped before the wait, like the other wake arms (Sleep B, LLR-1637).
        stamp_wake_request
        if ! power_lock_acquire "the power-button wake"; then
            log "power-button wake DECLINED: a power decision is in flight; the warning"
            log "is shown on whatever the display is doing, and a second press still counts."
            exit 75
        fi
        mark_wake
        mkdir -p "$ABSENCE_STATE_DIR" 2>/dev/null || true
        printf '%s' "$(( $(power_now_s) + POWER_BUTTON_HOLD_S ))" > "$POWER_BUTTON_HOLD_FILE" 2>/dev/null ||
            log "WARNING: could not write $POWER_BUTTON_HOLD_FILE; the warning is not protected from a display-off"
        if backlight_lit; then
            log "power button pressed on a lit panel — display left as it is"
            power_lock_release
            exit 0
        fi
        log "power button pressed on the dark panel — restoring the backlight for the shutdown warning"
        rm -f "$ABSENT_SINCE_FILE" 2>/dev/null || true
        backlight_set on
        power_button_wake_status=$?
        power_lock_release
        if [ "$power_button_wake_status" -ne 0 ]; then
            log "power-button wake FAILED: the backlight did not come on (backlight_set exited"
            log "$power_button_wake_status). The warning is not readable; a second press still shuts down."
            exit "$power_button_wake_status"
        fi
        ;;
    *)
        echo "usage: $0 start|end|occupancy|sensor-wake|touch-wake|panel-display-off|power-button-wake|night-sleep|resumed" >&2
        exit 2
        ;;
esac
exit 0
