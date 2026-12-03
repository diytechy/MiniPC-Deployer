#!/bin/bash
# kids-firstboot.sh — first-boot (and re-runnable) configuration of the KIDS
# KIOSK. Implements: SR-138, LLR-1415, LLR-1416.
#
# Reads /etc/kids-kiosk/kids.env (root, 0600) and renders what the unprivileged
# session needs, then hands tty1 to the kiosk user:
#
#   1. /etc/kids-kiosk/kiosk.env       0644, the session's half of kids.env
#   2. OtterTube's config.json         the keys the image owns merged in
#                                      (contained player, touch controls);
#                                      every other key, a parent's, kept
#   3. Wi-Fi power saving off          a udev rule; iwlwifi's default costs latency
#   4. journald capped                 a 128 GB disk with nothing precious on it
#   5. tty1 autologin + login shell    the session itself (kids-kiosk.sh), from
#                                      a shell that ignores Ctrl+C, Ctrl+\ and
#                                      Ctrl+Z, so no keyboard reaches a prompt
#   6. OtterTube's shared libraries    ldd, so a missing one is named in the journal
#   7. the reinstall entry             kids-image grub (SR-209)
#   8. the parent PIN                  a warning when none is set (kids-status)
#
# A step that fails is reported and the others still run; the marker
# /var/lib/kids-kiosk/firstboot.done is written only when every step passed.
# Idempotent: re-running it after editing kids.env is the supported way to
# change the kiosk's configuration.
set -u

ENV_FILE=${KIDS_ENV_FILE:-/etc/kids-kiosk/kids.env}
ETC=${KIDS_ETC:-/etc/kids-kiosk}
ROOT=${KIDS_ROOT:-}                 # tests point this at a scratch tree
KIOSK_USER=${KIDS_KIOSK_USER:-kiosk}
MARKER="$ROOT/var/lib/kids-kiosk/firstboot.done"
failed=0

log()  { echo "[kids-firstboot] $*"; }
fail() { log "FAILED: $*"; failed=1; }

# What the running session and journald read. This unit runs on EVERY boot, and
# restarting getty@tty1 kills a kiosk session that is already up (and, before
# the session learned to end with sway, left its children spinning: the
# independent review, 2026-11-01). So each is restarted only when its files
# actually changed.
KIOSK_SHELL=/usr/local/sbin/kids-kiosk-shell
SESSION_FILES="$ROOT$ETC/kiosk.env $ROOT/etc/systemd/system/getty@tty1.service.d/kids-autologin.conf $ROOT$KIOSK_SHELL"
JOURNAL_FILES="$ROOT/etc/systemd/journald.conf.d/90-kids-kiosk.conf"
# shellcheck disable=SC2086  # word-split on purpose: a list of paths without spaces
snapshot() { cat $1 2>/dev/null | sha256sum; }
session_before=$(snapshot "$SESSION_FILES")
journal_before=$(snapshot "$JOURNAL_FILES")

# ── 0. read kids.env (shell-sourced, like the panel's wall.env) ───────────────
KIDS_TOUCH_OUTPUT='' KIDS_APP_CMD=/opt/kids-kiosk/app/ottertube-desktop KIDS_OTTERTUBE_CATALOG=''
if [ -r "$ENV_FILE" ]; then
    # shellcheck source=/dev/null
    . "$ENV_FILE"
else
    fail "$ENV_FILE is missing or unreadable - using the defaults"
fi

# Each value is checked against what its consumer can take. An invalid one is
# refused and replaced by its default, so the kiosk still comes up.
valid_touch_output() { case "$1" in *[!A-Za-z0-9\ ._-]*) return 1 ;; esac; return 0; }
valid_app_cmd()      { case "$1" in /*) case "$1" in *[!A-Za-z0-9/._-]*) return 1 ;; esac; return 0 ;; esac; return 1; }
valid_catalog()      { [ -z "$1" ] && return 0; case "$1" in https://*) case "$1" in *[[:space:]\"\\]*) return 1 ;; esac; return 0 ;; esac; return 1; }

if ! valid_touch_output "$KIDS_TOUCH_OUTPUT"; then
    fail "KIDS_TOUCH_OUTPUT='$KIDS_TOUCH_OUTPUT' has characters a sway output name cannot - using the first output by name"
    KIDS_TOUCH_OUTPUT=''
fi
if ! valid_app_cmd "$KIDS_APP_CMD"; then
    fail "KIDS_APP_CMD='$KIDS_APP_CMD' is not an absolute path of plain characters - using the image's OtterTube"
    KIDS_APP_CMD=/opt/kids-kiosk/app/ottertube-desktop
fi
if ! valid_catalog "$KIDS_OTTERTUBE_CATALOG"; then
    fail "KIDS_OTTERTUBE_CATALOG='$KIDS_OTTERTUBE_CATALOG' is not an https URL (OtterTube refuses http) - leaving the catalogue unset"
    KIDS_OTTERTUBE_CATALOG=''
fi

# ── 1. kiosk.env: what the unprivileged session may read ─────────────────────
render_kiosk_env() {
    install -d -m 0755 "$ROOT$ETC" || return 1
    local tmp; tmp=$(mktemp) || return 1
    {
        echo "# Rendered by kids-firstboot.sh from $ENV_FILE. Edit that file, not this one."
        printf 'KIDS_TOUCH_OUTPUT=%q\n' "$KIDS_TOUCH_OUTPUT"
        printf 'KIDS_APP_CMD=%q\n' "$KIDS_APP_CMD"
    } > "$tmp" && install -m 0644 "$tmp" "$ROOT$ETC/kiosk.env"
    local rc=$?; rm -f "$tmp"; return $rc
}
render_kiosk_env && log "kiosk.env rendered (touch output: ${KIDS_TOUCH_OUTPUT:-first by name})" \
    || fail "could not write $ROOT$ETC/kiosk.env"

# ── 2. OtterTube's config.json: the keys the image owns ─────────────────────
# WI-221 M3 (the second review, 2026-11-28). The image owns two keys and sets
# them on every run: the contained YouTube player (top-level youtubePlayer,
# OtterTube desktop/src/main/config.ts) and the touch controls profile
# (settings.controlsProfile, validated by app/src/launcher/settings.ts). Every
# other key is kept as OtterTube or a parent wrote it. `settings` carries no
# revision of its own (OtterTube's `rev` is the user service's, not this
# file's), so a value written here is read like one a parent set. The
# catalogue is written only when the file has none: a parent's choice stands.
# Written beside the file and renamed over it, kiosk-owned 0600.
seed_ottertube_config() {
    local home dir cfg base tmp
    home=$(getent passwd "$KIOSK_USER" | cut -d: -f6)
    [ -n "$home" ] || { fail "no home directory for $KIOSK_USER"; return; }
    dir="$ROOT$home/.config/ottertube"; cfg="$dir/config.json"
    install -d -m 0700 -o "$KIOSK_USER" -g "$KIOSK_USER" "$ROOT$home/.config" "$dir" \
        || { fail "could not create $dir"; return; }
    if [ -e "$cfg" ]; then
        base=$(jq -c 'if type == "object" then . else error("not an object") end' "$cfg" 2>/dev/null) \
            || { fail "$cfg is not a JSON object - left as it is (OtterTube will use its defaults)"; return; }
    else
        base='{}'
    fi
    tmp=$(mktemp "$dir/.config.json.XXXXXX") || { fail "could not write in $dir"; return; }
    if jq --arg c "$KIDS_OTTERTUBE_CATALOG" '
            .youtubePlayer = "contained"
          | .settings = ((if (.settings | type) == "object" then .settings else {} end) + {controlsProfile: "touch"})
          | if $c != "" and ((.catalog // "") == "") then .catalog = $c else . end' <<< "$base" > "$tmp" \
        && chown "$KIOSK_USER:$KIOSK_USER" "$tmp" && chmod 0600 "$tmp" && mv -f "$tmp" "$cfg"; then
        log "OtterTube config.json: contained player and touch controls set (catalogue: $(jq -r '.catalog // "built-in only"' "$cfg"))"
    else
        rm -f "$tmp"; fail "could not write $cfg"
    fi
}
seed_ottertube_config

# ── 3. Wi-Fi power saving off ─────────────────────────────────────────────────
install -d -m 0755 "$ROOT/etc/udev/rules.d" && printf '%s\n' \
    '# Rendered by kids-firstboot.sh: iwlwifi power saving delays every packet.' \
    'ACTION=="add", SUBSYSTEM=="net", KERNEL=="wl*", RUN+="/usr/sbin/iw dev $name set power_save off"' \
    > "$ROOT/etc/udev/rules.d/81-kids-wifi-powersave.rules" \
    && log "Wi-Fi power saving: off from the next interface add (udev rule)" \
    || fail "could not write the Wi-Fi power-save rule"

# ── 4. journald capped ────────────────────────────────────────────────────────
install -d -m 0755 "$ROOT/etc/systemd/journald.conf.d" \
    && printf '%s\n' '[Journal]' 'SystemMaxUse=200M' > "$ROOT/etc/systemd/journald.conf.d/90-kids-kiosk.conf" \
    && log "journal capped at 200M" \
    || fail "could not cap the journal"

# ── 5. tty1 autologin and the kiosk's login shell ────────────────────────────
# WI-221 M1. The kiosk account's login shell is this wrapper, not bash, so
# there is no interactive shell to reach: it ignores SIGINT, SIGQUIT and
# SIGTSTP from its first line, takes the keys that send them off the terminal,
# runs the session only on tty1, and execs kids-kiosk.sh (which ignores them
# too). The old /etc/profile.d hook ran inside an interactive bash, so one
# Ctrl+C before it gave a prompt; it is removed. Tests set the tty and the
# session the wrapper names (KIDS_SESSION_TTY, KIDS_SESSION_CMD, with KIDS_ROOT
# only); the box always gets tty1 and /usr/local/bin/kids-kiosk.sh.
SESSION_TTY=/dev/tty1 SESSION_CMD=/usr/local/bin/kids-kiosk.sh
if [ -n "$ROOT" ]; then SESSION_TTY=${KIDS_SESSION_TTY:-$SESSION_TTY}; SESSION_CMD=${KIDS_SESSION_CMD:-$SESSION_CMD}; fi
render_kiosk_shell() {
    local tmp; tmp=$(mktemp) || return 1
    printf '%s\n' \
        '#!/bin/bash' \
        "trap '' INT QUIT TSTP" \
        'stty intr undef quit undef susp undef 2>/dev/null' \
        '# Rendered by kids-firstboot.sh (WI-221 M1): the kiosk account'"'"'s login shell.' \
        '# There is no prompt to reach: the keyboard'"'"'s signals are ignored above, and' \
        '# anywhere but the kiosk'"'"'s own terminal this exits.' \
        "if [ \"\$(tty 2>/dev/null)\" != $SESSION_TTY ]; then" \
        '    echo "This account only runs the kids kiosk, on tty1." >&2' \
        '    exit 1' \
        'fi' \
        "exec $SESSION_CMD" > "$tmp" \
        && install -D -m 0755 "$tmp" "$ROOT$KIOSK_SHELL"
    local rc=$?; rm -f "$tmp"; return $rc
}
install -d -m 0755 "$ROOT/etc/systemd/system/getty@tty1.service.d" \
    && printf '%s\n' \
        '# Rendered by kids-firstboot.sh: tty1 is the kids kiosk session.' \
        '[Service]' \
        'ExecStart=' \
        "ExecStart=-/sbin/agetty --autologin $KIOSK_USER --noclear %I \$TERM" \
        > "$ROOT/etc/systemd/system/getty@tty1.service.d/kids-autologin.conf" \
    && render_kiosk_shell \
    && rm -f "$ROOT/etc/profile.d/zz-kids-kiosk.sh" \
    && log "tty1 autologins $KIOSK_USER into the kiosk session (login shell $KIOSK_SHELL)" \
    || fail "could not write the autologin or the kiosk's login shell"
# The account itself: user-data creates it with this shell; an install made
# before WI-221 changes here. Not in a test tree (no such account to change).
if [ -z "$ROOT" ] && [ "$(getent passwd "$KIOSK_USER" | cut -d: -f7)" != "$KIOSK_SHELL" ]; then
    usermod -s "$KIOSK_SHELL" "$KIOSK_USER" && log "$KIOSK_USER's login shell set to $KIOSK_SHELL" \
        || fail "could not set $KIOSK_USER's login shell to $KIOSK_SHELL"
fi

# ── 6. OtterTube's shared libraries ──────────────────────────────────────────
if [ -x "$ROOT$KIDS_APP_CMD" ]; then
    missing=$(ldd "$ROOT$KIDS_APP_CMD" 2>&1 | grep 'not found' || true)
    if [ -n "$missing" ]; then
        fail "OtterTube cannot load, shared libraries missing:"; echo "$missing"
    else
        log "OtterTube's shared libraries all resolve"
    fi
else
    fail "$KIDS_APP_CMD is not executable - the session will show NOT INSTALLED"
fi

# ── 7. the reinstall entry, when the image partition holds an image ──────────
# SR-209. After a reinstall FROM the image partition, the ISO is still there
# (the reinstall seed preserves it) but the new /etc/grub.d has no entry; this
# puts it back. A USB install finds no ISO and writes no entry. Not a failure
# either way: the session does not depend on it.
if [ -z "$ROOT" ] && [ -x /usr/local/sbin/kids-image ]; then
    /usr/local/sbin/kids-image grub || log "WARNING: the reinstall entry was not written (kids-image grub, above)"
fi

# ── 8. the parent PIN ─────────────────────────────────────────────────────────
# WI-221 M2. With no PIN, OtterTube's parent area is open to whoever touches
# it. The image does not set one (a PIN is the parent's, chosen on the screen);
# it says, every boot, until one is set. Not a failure: the kiosk still works.
KIDS_STATUS=${KIDS_STATUS_CMD:-/usr/local/sbin/kids-status}
[ -n "$ROOT" ] && KIDS_STATUS=${KIDS_STATUS_CMD:-$(dirname "$0")/kids-status.sh}
if [ -x "$KIDS_STATUS" ] || [ -f "$KIDS_STATUS" ]; then
    if ! bash "$KIDS_STATUS" --pin >/dev/null 2>&1; then
        log "WARNING: NO PARENT PIN IS SET - OtterTube's parent area is open to anyone at the screen. Set one in OtterTube's parent area before a child uses the kiosk; check with: sudo kids-status"
    else
        log "parent PIN: set"
    fi
fi

# ── apply, unless this is a test against a scratch tree ──────────────────────
session_changed=no; [ "$(snapshot "$SESSION_FILES")" = "$session_before" ] || session_changed=yes
journal_changed=no; [ "$(snapshot "$JOURNAL_FILES")" = "$journal_before" ] || journal_changed=yes
log "session config changed: $session_changed; journald config changed: $journal_changed"
if [ -z "$ROOT" ]; then
    systemctl daemon-reload
    udevadm control --reload 2>/dev/null || true
    [ "$journal_changed" = yes ] && { systemctl restart systemd-journald 2>/dev/null || true; }
    # --no-block: firstboot is itself a unit, and getty@tty1 is ordered after
    # the boot transaction this oneshot is part of.
    [ "$session_changed" = yes ] && systemctl restart --no-block getty@tty1.service
fi

if [ "$failed" -eq 0 ]; then
    install -d -m 0755 "$(dirname "$MARKER")" && date -Is > "$MARKER"
    log "done; marker written"
else
    rm -f "$MARKER"
    log "finished WITH FAILURES (above); marker withheld"
    exit 1
fi
