#!/bin/bash
# wall-audio-readers-resume.sh — restart the audio readers after a resume.
#
# WHY. On 2026-11-25 three of the panel's audio readers hung around one
# suspend and resume. The S/PDIF forwarder's alsaloop was relaunched about one
# second after the resume, while the USB adapter may still have been settling,
# and then spun for hours; two arecord readers sat on a capture that delivered
# nothing. Each of those now has its own guard (SR-082's spin detector,
# wall_capture.py's stall watchdog, the canceller's microphone watchdog), but a
# guard notices a bad stream only after it has gone bad. This removes the
# common cause instead: once the adapters have had time to come back, every
# reader that holds a capture or loopback open is restarted onto them.
#
# WHAT IS RESTARTED, AND WHAT IS NOT. Only units that are RUNNING are touched
# (`systemctl try-restart`), so a leg the switch stopped, a muted microphone or
# a mode that does not use a unit stays exactly as it was: this re-opens
# devices, it never decides which legs run. That stays with wall-audio-output,
# whose wall-audio-resume.service this runs after.
#   * the alsaloop forwarders, all under wall-alsaloop-guard.py and all
#     Restart=always, so a restart is what their own crash path already does;
#   * the merged-bus visualizer, which only reads;
#   * the echo canceller, whose restart is already handled: its PartOf mic legs
#     follow it and wall-audio-aec-restore.service re-applies the stored plan.
# Left out on purpose:
#   * wall-amp-trigger: wall-sleep.sh stops it before suspend with a verified
#     relay OFF and starts it on resume; a second start here would race that;
#   * wall-bt-call: a phone call's legs (PartOf the canceller, so they follow
#     it if it is running);
#   * wall-meeting-recorder: its readers exist only while recording, and a
#     restart would drop its state machine mid-meeting.
#
# Contract:
#   Inputs:  WALL_AUDIO_RESUME_SETTLE_SECONDS  wait after udev settles, 0..30
#            (default 3); anything else is the default, journalled
#   Outputs: one journal line naming what was restarted, or that nothing was
#            running
#   Exit:    0 on success or nothing to do; 1 when the restart failed
#   Test seam: SYSTEMCTL, UDEVADM and SLEEP name the commands (tests only).
#
# Implements: SR-082, LLR-1860
set -u

SYSTEMCTL=${SYSTEMCTL:-/usr/bin/systemctl}
UDEVADM=${UDEVADM:-/usr/bin/udevadm}
SLEEP=${SLEEP:-sleep}

READERS="wall-bus-speaker.service wall-speaker-out.service wall-bus-headset.service
wall-bus-bt-headset.service wall-bus-builtin.service wall-bus-bluetooth.service
wall-line-in.service wall-spdif-in.service wall-kiosk-loop.service
wall-mic-rear.service wall-bus-visualizer.service wall-audio-aec.service"

log() { echo "wall-audio-readers-resume: $*"; }

settle=${WALL_AUDIO_RESUME_SETTLE_SECONDS:-3}
case "$settle" in
    ''|*[!0-9]*) log "WALL_AUDIO_RESUME_SETTLE_SECONDS='$settle' is not 0..30; using 3"; settle=3 ;;
esac
if [ "$settle" -gt 30 ]; then
    log "WALL_AUDIO_RESUME_SETTLE_SECONDS=$settle is not 0..30; using 3"; settle=3
fi

# The adapters re-enumerate across S3; let udev finish with them first, then
# give the devices a moment more. Neither wait can hold the unit for long.
"$UDEVADM" settle --timeout=10 >/dev/null 2>&1 || true
[ "$settle" -gt 0 ] && "$SLEEP" "$settle"

running=()
for unit in $READERS; do
    "$SYSTEMCTL" is-active --quiet "$unit" && running+=("$unit")
done
if [ "${#running[@]}" -eq 0 ]; then
    log "after resume: no audio reader was running; nothing restarted"
    exit 0
fi
if "$SYSTEMCTL" try-restart "${running[@]}"; then
    log "after resume: restarted ${running[*]}"
    exit 0
fi
log "WARNING after resume: try-restart failed for ${running[*]}; check systemctl status"
exit 1
