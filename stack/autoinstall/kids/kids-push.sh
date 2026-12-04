#!/bin/bash
# kids-push.sh — the HUB side of the kids kiosk's two update paths (HomeHub
# open-items A80, 2026-12-03). Implements: SR-208, SR-209, LLR-1855.
#
# Runs where the operator's SSH key for the kiosk's `kidsops` account lives
# (the hub, or the operator's PC), and is NOT installed on the kiosk. It copies
# files over SSH and runs the kiosk's own root halves through sudo:
#
#   kids-push.sh app     --host <kiosk> --dir <dir>   # update-linux-x64.json, .sig, tarball
#   kids-push.sh image   --host <kiosk> --iso <kids-kiosk ISO>
#   kids-push.sh reflash --host <kiosk> --yes         # ERASES the kiosk, reinstalls from its image
#   kids-push.sh status  --host <kiosk>
#
# Options: --user (default kidsops), --identity <ssh key>. The kiosk does every
# check that matters (signature, hash, setuid sandbox); this side checks only
# that it sends what it means to, and that the build reported running is the
# commit it pushed. Exit: 0 done and confirmed; 2 refused here or on the kiosk;
# 3 the kiosk installed it but did not see it running; 1 anything else.
set -u

SSH=${KIDS_PUSH_SSH:-ssh}       # tests substitute stubs for these two
SCP=${KIDS_PUSH_SCP:-scp}
die()  { echo "kids-push: $*" >&2; exit "${2:-1}"; }
log()  { echo "kids-push: $*"; }

verb=${1:-}; shift || true
HOST="" USER_NAME=kidsops IDENTITY="" DIR="" ISO="" YES=""
while [ $# -gt 0 ]; do
    case "$1" in
        --host)     HOST=${2:-}; shift 2 ;;
        --user)     USER_NAME=${2:-}; shift 2 ;;
        --identity) IDENTITY=${2:-}; shift 2 ;;
        --dir)      DIR=${2:-}; shift 2 ;;
        --iso)      ISO=${2:-}; shift 2 ;;
        --yes)      YES=1; shift ;;
        *) die "unknown argument: $1" 2 ;;
    esac
done
# A host or user that starts with '-' would be read by ssh as an option.
[[ "$HOST" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ ]] || die "--host must be a host name or address (got '$HOST')" 2
[[ "$USER_NAME" =~ ^[a-z_][a-z0-9_-]*$ ]] || die "--user is not a user name" 2

ssh_opts=(-o BatchMode=yes -o ConnectTimeout=15)
[ -n "$IDENTITY" ] && ssh_opts+=(-i "$IDENTITY" -o IdentitiesOnly=yes)
target="$USER_NAME@$HOST"
remote() { "$SSH" "${ssh_opts[@]}" "$target" "$@"; }

# with_remote_dir <files...>: copy into a fresh remote folder, echo its path.
REMOTE_DIR=""
cleanup() { [ -n "$REMOTE_DIR" ] && remote rm -rf -- "$REMOTE_DIR" >/dev/null 2>&1; }
trap cleanup EXIT
send() {
    REMOTE_DIR=$(remote mktemp -d /tmp/kids-push.XXXXXX) || die "cannot reach $target over SSH"
    [[ "$REMOTE_DIR" =~ ^/tmp/kids-push\.[A-Za-z0-9]+$ ]] || die "the kiosk answered an unexpected temp path: '$REMOTE_DIR'"
    "$SCP" "${ssh_opts[@]}" -q -- "$@" "$target:$REMOTE_DIR/" || die "copying to $target failed"
}

case "$verb" in
    app)
        [ -d "$DIR" ] || die "--dir: no such folder: '$DIR'" 2
        m=$DIR/update-linux-x64.json
        [ -f "$m" ] && [ -f "$m.sig" ] || die "$DIR must hold update-linux-x64.json and its .sig (vmtest/make-kids-update.sh)" 2
        file=$(jq -r '.file // empty' "$m") || die "the manifest is not JSON" 2
        commit=$(jq -r '.commit // empty' "$m"); version=$(jq -r '.version // empty' "$m")
        [[ "$file" =~ ^ottertube-[0-9a-f]{7}-linux-x64\.tar\.gz$ ]] && [ -f "$DIR/$file" ] \
            || die "the manifest names '$file', which is not a tarball in $DIR" 2
        send "$m" "$m.sig" "$DIR/$file"
        out=$(remote sudo -n /usr/local/sbin/kids-app-update install "$REMOTE_DIR" 2>&1); rc=$?
        printf '%s\n' "$out"
        [ "$rc" -eq 0 ] || exit "$rc"
        grep -qxE "kids-app-update: running $version ${commit:0:7} \(pid [0-9]+\)" <<< "$out" \
            || die "the kiosk did not report $version ${commit:0:7} running"
        log "the kiosk runs OtterTube $version ${commit:0:7}"
        ;;
    image)
        [ -f "$ISO" ] || die "--iso: no such file: '$ISO'" 2
        sha=$(sha256sum "$ISO" | cut -d' ' -f1)
        send "$ISO"
        remote sudo -n /usr/local/sbin/kids-image install "$REMOTE_DIR/$(basename "$ISO")" "$sha" || exit $?
        log "the kiosk's image partition holds $(basename "$ISO") ($sha)"
        ;;
    reflash)
        [ -n "$YES" ] || die "reflash ERASES the kiosk; pass --yes" 2
        remote true || die "cannot reach $target over SSH"
        # The kiosk reboots under this very connection, so ssh's 255 is expected
        # ONLY AFTER kids-image confirms that grub-reboot armed the reinstall.
        out=$(remote sudo -n /usr/local/sbin/kids-image reflash --yes 2>&1); rc=$?
        [ -n "$out" ] && printf '%s\n' "$out"
        armed=0
        grep -qxF "kids-image: GRUB armed for one-shot reinstall (kids-reinstall)" <<< "$out" && armed=1
        if [ "$rc" -eq 0 ] && [ "$armed" -eq 1 ]; then
            log "the kiosk is armed and rebooting into its reinstall"
        elif [ "$rc" -eq 255 ] && [ "$armed" -eq 1 ]; then
            log "GRUB armed, reboot unconfirmed (SSH disconnected with exit 255; verify the kiosk rebooted)"
        elif [ "$rc" -eq 255 ]; then
            die "SSH disconnected before the kiosk confirmed GRUB was armed (kiosk may be unchanged)"
        elif [ "$rc" -eq 0 ]; then
            die "the kiosk did not confirm that GRUB was armed"
        elif [ "$armed" -eq 1 ]; then
            die "GRUB was armed for reinstall, but reboot failed (exit $rc) - check the kiosk" "$rc"
        else
            exit "$rc"
        fi
        ;;
    status)
        remote sudo -n /usr/local/sbin/kids-app-update status && remote sudo -n /usr/local/sbin/kids-image status
        ;;
    *) die "usage: kids-push.sh app|image|reflash|status --host <kiosk> [...]" 2 ;;
esac
