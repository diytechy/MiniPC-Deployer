#!/bin/bash
# Wake-source enablement for the wall panel — runs ONCE PER BOOT via
# wall-wakeprep.service, because none of this persists across a reboot.
#
# D-W4's two wake sources, in priority order:
#   1. THE RTC ALARM IS PRIMARY. It is armed by wall-sleep.sh at suspend time and
#      needs nothing enabled here — it is the reason a failed USB wake cannot
#      leave the panel dark all day. This script only VERIFIES the interface
#      exists, loudly, because if it does not then SLEEP_MODE=suspend has no
#      guaranteed way back and SLEEP_MODE=backlight is the honest choice.
#   2. The USB mouse is the manual/early wake. The ELAN USB touchscreen can
#      wake the panel from S3, so leave its wakeup disabled to prevent phantom
#      touches from resuming the panel. The mouse needs two things enabled:
#        a) the USB controller as an ACPI wake source (/proc/acpi/wakeup, XHC),
#        b) the device itself (/sys/bus/usb/devices/*/power/wakeup).
#
# Idempotent, never fatal: a panel that cannot arm a wake source must still come
# up and show the wall. Every failure is a loud journal line, not an exit code —
# `journalctl -u wall-wakeprep` is the place to look.
# Implements: SR-017
set -u
log() { echo "[wall-wakeprep] $*"; }

# Process-only path overrides let tests run without touching the host's kernel.
usb_dir=${WALL_WAKEPREP_USB_DIR:-/sys/bus/usb/devices}
rtc_wakealarm=${WALL_WAKEPREP_RTC_WAKEALARM:-/sys/class/rtc/rtc0/wakealarm}
acpi_wakeup=${WALL_WAKEPREP_ACPI_WAKEUP:-/proc/acpi/wakeup}
env_file=${WALL_ENV_FILE:-/etc/wall-panel/wall.env}

# ── 1. the RTC alarm interface (primary wake) ────────────────────────────────
if [ -w "$rtc_wakealarm" ]; then
    log "RTC wakealarm present ($rtc_wakealarm) — primary wake available"
else
    log "WARNING: no writable $rtc_wakealarm. SLEEP_MODE=suspend would"
    log "WARNING: have NO guaranteed wake — only the USB mouse. Consider"
    log "WARNING: SLEEP_MODE=backlight in /etc/wall-panel/wall.env."
fi

# ── 2a. the USB controller as an ACPI wake source ────────────────────────────
# The device name is XHC on this hardware generation (XHCI); older/other firmware
# uses EHC1/EHC2/XHC1. Enable every USB-ish one that is currently disabled — the
# file is a TOGGLE, so writing the name flips it and we must check first.
if [ -w "$acpi_wakeup" ]; then
    enabled_any=0
    while read -r dev _ status _; do
        case "$dev" in
            XHC|XHC1|EHC1|EHC2|EHCI|XHCI)
                case "$status" in
                    *disabled*)
                        if echo "$dev" 2>/dev/null > "$acpi_wakeup"; then
                            log "ACPI wake source enabled: $dev"
                            enabled_any=1
                        else
                            log "WARNING: could not enable ACPI wake source $dev"
                        fi
                        ;;
                    *) log "ACPI wake source already enabled: $dev"; enabled_any=1 ;;
                esac
                ;;
        esac
    done < "$acpi_wakeup"
    [ "$enabled_any" = "1" ] || log "WARNING: no USB ACPI wake source (XHC/EHC*) found — the mouse cannot wake it"
else
    log "WARNING: $acpi_wakeup not writable — cannot enable USB as a wake source"
fi

# ── 2b. the USB devices themselves ───────────────────────────────────────────
# Read only literal hex IDs, the same identity used by the touch filter. Allow
# quoted values and trailing comments without evaluating any shell in wall.env.
touch_vendor=04f3
touch_product=222a
hex_id='[0-9a-fA-F]{4}'
touch_assignment="^[[:blank:]]*(TOUCH_FILTER_VENDOR|TOUCH_FILTER_PRODUCT)=($hex_id|\"$hex_id\"|'$hex_id')([[:blank:]]+#.*|[[:space:]]*)$"
if [ -f "$env_file" ] && [ -r "$env_file" ]; then
    while IFS= read -r line || [ -n "$line" ]; do
        [[ $line =~ $touch_assignment ]] || continue
        id=${BASH_REMATCH[2]//[\"\']/}
        case ${BASH_REMATCH[1]} in
            TOUCH_FILTER_VENDOR) touch_vendor=${id,,} ;;
            TOUCH_FILTER_PRODUCT) touch_product=${id,,} ;;
        esac
    done 2>/dev/null < "$env_file"
fi

# Match the touchscreen by USB identity so the mouse can wake from any port.
shopt -s nullglob
count=0
for w in "$usb_dir"/*/power/wakeup; do
    [ -w "$w" ] || continue
    device=${w%/power/wakeup}
    if { vendor=$(< "$device/idVendor") && product=$(< "$device/idProduct"); } 2>/dev/null &&
        [[ ${vendor,,} == "$touch_vendor" && ${product,,} == "$touch_product" ]]; then
        if echo disabled 2>/dev/null > "$w"; then
            log "USB wakeup disabled on touchscreen ${device##*/} ($touch_vendor:$touch_product)"
        else
            log "WARNING: could not disable USB wakeup on touchscreen ${device##*/} ($touch_vendor:$touch_product)"
        fi
    elif echo enabled 2>/dev/null > "$w"; then
        count=$((count + 1))
    fi
done
log "USB device wakeup enabled on $count device(s)"

# NOTE (quirk 6, thermals): sustained video decode in a sealed wall mount is the
# load case that cooks this machine. Confirming VA-API is actually ENGAGED rather
# than assumed is a burn-in check (`vainfo`, then watch the thermal zones under
# playback) — see WALL-BURN-IN.md §6. Nothing to enable here.
exit 0
