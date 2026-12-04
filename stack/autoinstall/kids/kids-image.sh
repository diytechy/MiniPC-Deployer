#!/bin/bash
# kids-image.sh — the KIDS KIOSK's install-image partition and the GRUB entry
# that reinstalls from it (HomeHub open-items A80, 2026-12-03). Implements:
# SR-209, LLR-1853, LLR-1854.
#
# Installed as /usr/local/sbin/kids-image; run as root (kidsops through sudo,
# from kids-push.sh on the hub, or by kids-firstboot.sh for `grub`).
#
# Contract:
#   Inputs:  install <iso> <sha256>  copy a kiosk autoinstall ISO onto the image
#                                    partition, verified, then render the entry
#            grub                    render the GRUB entry for the ISO already
#                                    there (none there: remove any entry)
#            status                  what the partition holds, and the entry
#            reflash --yes           boot the entry ONCE on the next start and
#                                    reboot now: the kiosk is reinstalled
#   Config:  the partition is mounted at /var/lib/kids-image (user-data, label
#            kids-image); it survives the reinstall (the reinstall seed
#            preserves it, vmtest/lib/kids_reinstall_seed.py)
#   Exit:    0 done; 2 refused (nothing changed); 1 an unexpected failure
#
# WHY GRUB AND NOT AN UPDATER: the A80 ruling. One machine, one image; RAUC,
# SWUpdate and Mender are A/B systems sized for fleets. Casper boots an ISO
# found on any partition with iso-scan/filename=, and the ISO's own
# /nocloud-reinstall/ seed makes that boot an unattended reinstall that keeps
# this partition.
#
# THE ENTRY IS NEVER THE DEFAULT. It is listed in the menu and chosen for one
# boot only by `reflash --yes` (grub-reboot), so a power cut can never land a
# kiosk in a reinstall nobody asked for. GRUB_DEFAULT=saved is what lets
# grub-reboot work; with nothing saved, saved means the first entry, as before.
set -u

ROOT=${KIDS_ROOT:-}
IMAGE_DIR=${KIDS_IMAGE_DIR:-$ROOT/var/lib/kids-image}
ISO_NAME=kids-kiosk.iso
GRUB_SCRIPT=${KIDS_GRUB_SCRIPT:-$ROOT/etc/grub.d/42_kids_reinstall}
GRUB_DEFAULTS=${KIDS_GRUB_DEFAULTS:-$ROOT/etc/default/grub.d/42-kids-image.cfg}
VERIFIER=${KIDS_IMAGE_VERIFIER:-$ROOT/usr/local/sbin/kids-image-verify}
if [ -n "$ROOT" ] && [ -z "${KIDS_IMAGE_VERIFIER:-}" ] && [ ! -e "$VERIFIER" ]; then
    VERIFIER="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/kids-image-verify.py"
fi
ENTRY_ID=kids-reinstall
LOCK_FILE=${KIDS_IMAGE_LOCK:-$ROOT/run/kids-image.lock}
LOCK_HELD=0
STAGE_ISO=""
MIN_FREE_MARGIN=$(( 64 * 1024 * 1024 ))

cleanup_stage_iso() { [ -n "$STAGE_ISO" ] && rm -f -- "$STAGE_ISO"; }
trap cleanup_stage_iso EXIT

log()    { echo "kids-image: $*"; logger -t kids-image -- "$*" 2>/dev/null || true; }
refuse() { log "REFUSED: $*"; exit 2; }

# acquire_lock: serialize install, grub and reflash against concurrent runs so
# two installs cannot race staging or swap kids-kiosk.iso under reflash.
acquire_lock() {
    [ "$LOCK_HELD" = 1 ] && return 0
    command -v flock >/dev/null 2>&1 || { log "FAILED: flock is unavailable"; exit 1; }
    install -d -m 0755 "$(dirname "$LOCK_FILE")" || { log "FAILED: cannot create lock directory"; exit 1; }
    exec 9>"$LOCK_FILE" || { log "FAILED: cannot open lock file $LOCK_FILE"; exit 1; }
    flock -x 9 || { log "FAILED: could not lock $LOCK_FILE"; exit 1; }
    LOCK_HELD=1
}

# reflash_armed: returns 0 when GRUB already has next_entry=kids-reinstall armed
# for the next boot (refused by install so the armed ISO cannot be swapped).
reflash_armed() {
    if [ -n "$ROOT" ]; then
        local envf=${KIDS_TEST_GRUBENV:-$ROOT/boot/grub/grubenv}
        [ -r "$envf" ] && grep -qx "next_entry=$ENTRY_ID" "$envf"
        return $?
    fi
    command -v grub-editenv >/dev/null 2>&1 || return 1
    grub-editenv list 2>/dev/null | grep -qx "next_entry=$ENTRY_ID"
}

valid_sha256() { [[ "$1" =~ ^[0-9a-f]{64}$ ]]; }
valid_uuid()   { [[ "$1" =~ ^[0-9A-Fa-f-]{8,36}$ ]]; }
valid_host()   { [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ ]]; }
valid_partn()  { [[ "$1" =~ ^[1-9][0-9]*$ ]]; }

# expected_hostname: read the installed kiosk's trusted hostname from
# /etc/hostname (e.g. kids-kiosk on production or kids-kiosk-vmtest in SIM).
expected_hostname() {
    local h=""
    if [ -r "$ROOT/etc/hostname" ]; then
        h=$(tr -d '[:space:]' < "$ROOT/etc/hostname" 2>/dev/null || true)
    elif [ -z "$ROOT" ]; then
        h=$(hostname 2>/dev/null | tr -d '[:space:]' || true)
    fi
    printf '%s' "$h"
}

# image_part_number: the partition number (e.g. 3) holding IMAGE_DIR on the
# live kiosk. In a scratch test tree, KIDS_TEST_IMAGE_PARTN stands in (honoured
# only when KIDS_ROOT is set).
image_part_number() {
    if [ -n "$ROOT" ] && [ -n "${KIDS_TEST_IMAGE_PARTN:-}" ]; then
        printf '%s' "$KIDS_TEST_IMAGE_PARTN"
        return 0
    fi
    local src
    src=$(findmnt -n -o SOURCE --mountpoint "$IMAGE_DIR" 2>/dev/null || true)
    [ -n "$src" ] || return 1
    lsblk -dn -o PARTN "$src" 2>/dev/null | tr -d '[:space:]'
}

# verify_reinstall_iso <iso>: fail closed unless xorriso, python3 and the
# shipped verifier confirm boot files, NoCloud metadata and the full preserving
# storage graph against this kiosk's installed hostname and image partition.
verify_reinstall_iso() {
    local target=$1 verifier_abs=$VERIFIER err want_host want_partn
    [ -n "$VERIFIER" ] && [ -r "$VERIFIER" ] \
        || refuse "ISO verifier ($VERIFIER) is unavailable - refusing without checking the reinstall seed"
    command -v python3 >/dev/null 2>&1 \
        || refuse "python3 is unavailable - refusing without checking the reinstall seed"
    command -v xorriso >/dev/null 2>&1 \
        || refuse "xorriso is unavailable - refusing without checking the reinstall seed"
    want_host=$(expected_hostname)
    valid_host "$want_host" \
        || refuse "cannot read a valid kiosk hostname from $ROOT/etc/hostname"
    want_partn=$(image_part_number)
    valid_partn "$want_partn" \
        || refuse "cannot determine the partition number holding $IMAGE_DIR"
    case "$target" in /*) ;; *) target="$PWD/$target" ;; esac
    case "$verifier_abs" in /*) ;; *) verifier_abs="$PWD/$verifier_abs" ;; esac
    err=$(cd / && python3 -I "$verifier_abs" "$target" \
        --expected-hostname "$want_host" \
        --expected-part-number "$want_partn" 9>&- 2>&1) \
        || refuse "ISO reinstall-seed check failed: ${err:-invalid reinstall seed}"
}

# image_uuid: the filesystem UUID of the partition holding IMAGE_DIR. A test
# against a scratch tree has no such partition; KIDS_TEST_IMAGE_UUID stands in,
# honoured only with KIDS_ROOT set.
image_uuid() {
    if [ -n "$ROOT" ] && [ -n "${KIDS_TEST_IMAGE_UUID:-}" ]; then echo "$KIDS_TEST_IMAGE_UUID"; return 0; fi
    findmnt -n -o UUID --mountpoint "$IMAGE_DIR" 2>/dev/null
}

is_mounted() {
    if [ -n "$ROOT" ] && [ -n "${KIDS_TEST_IMAGE_UUID:-}" ]; then return 0; fi
    findmnt -n --mountpoint "$IMAGE_DIR" >/dev/null 2>&1
}

# render_entry <uuid>: the /etc/grub.d script, on stdout. The menuentry is
# emitted by the script's own cat so update-grub copies it verbatim.
render_entry() {
    cat <<EOF
#!/bin/sh
# Written by kids-image (SR-209). Do not edit: 'kids-image grub' rewrites it.
# Reinstalls the kids kiosk from the ISO on its image partition.
exec tail -n +5 "\$0"
menuentry 'Reinstall the kids kiosk from its image partition (ERASES the kiosk)' --id $ENTRY_ID {
    insmod part_gpt
    insmod ext2
    insmod loopback
    insmod iso9660
    search --no-floppy --fs-uuid --set=root $1
    loopback loop /$ISO_NAME
    linux (loop)/casper/vmlinuz iso-scan/filename=/$ISO_NAME autoinstall "ds=nocloud;s=/cdrom/nocloud-reinstall/" ---
    initrd (loop)/casper/initrd
}
EOF
}

update_grub() {
    if [ -n "$ROOT" ]; then log "(test tree: update-grub not run)"; return 0; fi
    update-grub >/dev/null 2>&1 || { log "FAILED: update-grub"; return 1; }
}

do_grub() {
    local uuid
    acquire_lock
    if [ ! -f "$IMAGE_DIR/$ISO_NAME" ]; then
        if [ -e "$GRUB_SCRIPT" ]; then rm -f "$GRUB_SCRIPT"; update_grub || exit 1; log "no image on the partition; the reinstall entry is removed"
        else log "no image on the partition; no reinstall entry"; fi
        return 0
    fi
    uuid=$(image_uuid)
    valid_uuid "$uuid" || refuse "cannot read the image partition's filesystem UUID (is $IMAGE_DIR mounted?)"
    install -d -m 0755 "$(dirname "$GRUB_SCRIPT")" "$(dirname "$GRUB_DEFAULTS")"
    render_entry "$uuid" > "$GRUB_SCRIPT.tmp" && chmod 0755 "$GRUB_SCRIPT.tmp" && mv "$GRUB_SCRIPT.tmp" "$GRUB_SCRIPT" \
        || { log "FAILED: could not write $GRUB_SCRIPT"; exit 1; }
    printf '%s\n' '# Written by kids-image (SR-209): lets grub-reboot choose the reinstall entry for one boot.' \
        'GRUB_DEFAULT=saved' > "$GRUB_DEFAULTS"
    update_grub || exit 1
    log "reinstall entry ready (partition $uuid)"
}

do_install() {
    local iso=${1:-} want=${2:-} size free got tmp
    acquire_lock
    reflash_armed && refuse "a one-shot reinstall ($ENTRY_ID) is already armed in GRUB; reboot or clear next_entry before installing a new ISO"
    [ -n "$iso" ] && [ ! -L "$iso" ] && [ -f "$iso" ] || refuse "no such ISO: '${iso}'"
    valid_sha256 "$want" || refuse "the second argument must be the ISO's SHA-256 (64 hex)"
    is_mounted || refuse "$IMAGE_DIR is not a mounted partition - this kiosk predates the image partition; reinstall it from the USB stick once"
    got=$(sha256sum "$iso" | cut -d' ' -f1)
    [ "$got" = "$want" ] || refuse "the ISO's SHA-256 is $got, not $want"
    size=$(stat -c %s "$iso")
    free=$(( $(df --output=avail -B1 "$IMAGE_DIR" | tail -n 1) + $( [ -f "$IMAGE_DIR/$ISO_NAME" ] && stat -c %s "$IMAGE_DIR/$ISO_NAME" || echo 0) ))
    [ "$free" -gt $(( size + MIN_FREE_MARGIN )) ] || refuse "the image partition has room for $free bytes; the ISO is $size"
    # Atomic: copy to a unique temp file beside the target, check SHA-256 AND
    # the preserving reinstall seed on the root-owned staged copy, then rename
    # over. The old image stays bootable until the rename, and the reinstall
    # entry names the file.
    tmp=$(mktemp "$IMAGE_DIR/$ISO_NAME.new.XXXXXX") || { log "FAILED: could not create staging file in $IMAGE_DIR"; exit 1; }
    STAGE_ISO=$tmp
    cp "$iso" "$tmp" || { log "FAILED: could not copy the image onto the partition"; exit 1; }
    # Root-only: a production ISO carries the filled installer configuration,
    # Wi-Fi credentials included. GRUB reads it at boot, so no user ever needs to.
    chmod 0600 "$tmp" || { log "FAILED: could not set mode on staged image"; exit 1; }
    sync "$tmp" 2>/dev/null || true
    [ "$(sha256sum "$tmp" 2>/dev/null | cut -d' ' -f1)" = "$want" ] || { log "FAILED: the copy on the partition does not match"; exit 1; }
    if ! ( verify_reinstall_iso "$tmp" ); then
        exit 2
    fi
    mv "$tmp" "$IMAGE_DIR/$ISO_NAME" || { log "FAILED: could not move the image into place"; exit 1; }
    STAGE_ISO=""
    printf '%s  %s\n' "$want" "$ISO_NAME" > "$IMAGE_DIR/$ISO_NAME.sha256"
    log "image installed ($size bytes, sha256 $want)"
    do_grub
}

do_status() {
    local f=$IMAGE_DIR/$ISO_NAME
    if is_mounted; then echo "partition: mounted at $IMAGE_DIR ($(image_uuid))"; else echo "partition: NOT mounted at $IMAGE_DIR"; fi
    if [ -f "$f" ]; then echo "image:     $(stat -c %s "$f") bytes, recorded sha256 $(cut -d' ' -f1 "$f.sha256" 2>/dev/null || echo unknown)"
    else echo "image:     none"; fi
    if [ -f "$GRUB_SCRIPT" ]; then echo "entry:     $ENTRY_ID ($GRUB_SCRIPT)"; else echo "entry:     none"; fi
}

do_reflash() {
    acquire_lock
    [ "${1:-}" = "--yes" ] || refuse "reflash ERASES the kiosk (everything but the image partition); say 'reflash --yes'"
    [ -f "$IMAGE_DIR/$ISO_NAME" ] || refuse "there is no image on the partition to reinstall from"
    [ -f "$GRUB_SCRIPT" ] || refuse "there is no reinstall entry; run 'kids-image grub' first"
    verify_reinstall_iso "$IMAGE_DIR/$ISO_NAME"
    if [ -n "$ROOT" ]; then log "(test tree: would grub-reboot $ENTRY_ID and reboot)"; return 0; fi
    grub-reboot "$ENTRY_ID" || { log "FAILED: grub-reboot"; exit 1; }
    log "GRUB armed for one-shot reinstall ($ENTRY_ID)"
    systemctl reboot || { log "FAILED: systemctl reboot (GRUB remains armed for $ENTRY_ID on next boot)"; exit 1; }
}

[ "${1:-}" = "--lib" ] && return 0 2>/dev/null
case "${1:-}" in
    install) shift; do_install "$@" ;;
    grub)    do_grub ;;
    status)  do_status ;;
    reflash) shift; do_reflash "$@" ;;
    *) echo "usage: kids-image install <iso> <sha256> | grub | status | reflash --yes" >&2; exit 2 ;;
esac
