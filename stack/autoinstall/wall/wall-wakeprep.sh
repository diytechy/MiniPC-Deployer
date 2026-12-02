#!/bin/bash
# Wake-source policy for the wall panel - runs ONCE PER BOOT via
# wall-wakeprep.service, because USB wakeup flags do not persist across a reboot.
#
# The panel has exactly two ways out of S3 (the Owner, 2026-11-28: "Power button
# only is okay"):
#   1. THE RTC ALARM, armed by wall-sleep.sh before every suspend: the morning
#      wake. This script only VERIFIES the interface exists, loudly, because
#      without it a suspended panel has no timed way back.
#   2. THE POWER BUTTON: the only early wake. It is an ACPI fixed event that
#      wakes the machine from S3 by itself, so there is nothing to arm here.
#
# Every USB device's wakeup is therefore turned OFF, root hubs included.
# Measured on this panel 2026-11-24..28: while the USB2 root hub (usb1) was
# allowed to wake, every one of 13 night suspends ended 4-8 s after it began (the
# USB controller's PME GPE 0x6D fired once per suspend; a device dropping off a
# root port is the likely trigger, not proven). Turning off only the touchscreen
# (2026-11-27) did not help; with every USB wake off, and again with usb1 alone
# off, a test suspend held until its alarm. The cost, accepted by the Owner: a
# USB mouse no longer wakes the panel early.
#
# The ACPI USB controller row (/proc/acpi/wakeup, XHC) is left as the firmware
# set it: with no USB device allowed to wake, it has nothing to signal.
#
# Idempotent, never fatal: a panel that cannot change a flag must still come up
# and show the wall. Every failure is a loud journal line, not an exit code;
# `journalctl -u wall-wakeprep` is the place to look.
# Implements: SR-017
set -u
log() { echo "[wall-wakeprep] $*"; }

# Process-only path overrides let tests run without touching the host's kernel.
usb_dir=${WALL_WAKEPREP_USB_DIR:-/sys/bus/usb/devices}
rtc_wakealarm=${WALL_WAKEPREP_RTC_WAKEALARM:-/sys/class/rtc/rtc0/wakealarm}

# -- 1. the RTC alarm interface (the morning wake) ----------------------------
if [ -w "$rtc_wakealarm" ]; then
    log "RTC wakealarm present ($rtc_wakealarm) - the morning wake is available"
else
    log "WARNING: no writable $rtc_wakealarm. A suspended panel would have NO"
    log "WARNING: timed wake. Consider NIGHT_SLEEP=observe in /etc/wall-panel/wall.env."
fi

# -- 2. USB wakeup off on every device that can wake --------------------------
# A device that cannot wake reads an empty flag and refuses a write; skip it
# rather than warn about it.
shopt -s nullglob
turned_off=0
already_off=0
failed=0
for w in "$usb_dir"/*/power/wakeup; do
    device=${w%/power/wakeup}
    if ! state=$(tr -d '[:space:]' < "$w" 2>/dev/null); then
        log "WARNING: could not read the USB wakeup flag of ${device##*/}"
        failed=$((failed + 1))
        continue
    fi
    case "$state" in
        '') continue ;;
        disabled) already_off=$((already_off + 1)); continue ;;
    esac
    if [ -w "$w" ] && echo disabled 2>/dev/null > "$w"; then
        turned_off=$((turned_off + 1))
    else
        log "WARNING: could not turn off USB wakeup on ${device##*/} (it reads '$state')"
        failed=$((failed + 1))
    fi
done
log "USB wakeup off: turned off on $turned_off device(s), already off on $already_off"
# Claim the policy only when it holds: one armed USB device is enough to end a
# night suspend within seconds, and a tree with no flags at all checked nothing.
if [ $((turned_off + already_off + failed)) -eq 0 ]; then
    log "WARNING: no USB wakeup flag found under $usb_dir: the USB wake policy was not checked."
elif [ "$failed" -eq 0 ]; then
    log "early wake: the power button only"
else
    log "WARNING: $failed USB wakeup flag(s) could not be read or turned off. An armed"
    log "WARNING: USB device can end every night suspend within seconds (2026-11-24..28)."
fi
exit 0
