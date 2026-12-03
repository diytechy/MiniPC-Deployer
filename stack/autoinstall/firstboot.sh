#!/usr/bin/env bash
# First-boot bring-up for the AWOW always-on core. Invoked once by
# homehub-firstboot.service after docker + network are up. Idempotent and loud.
#
# Steps ("flash → boot → everything up, zero clicks"):
#   1. Sanity: stack dir + .env exist and .env has been filled (not placeholders).
#   2. Materialize the oauth2-proxy allow-list from OAUTH2_PROXY_ALLOWED_EMAILS.
#   3. Q10.9 B+ ALL-IMAGES: docker-load every stack image from the baked deploy
#      payload (deploy-payload/images/*.tar) THAT IS NOT ALREADY PRESENT, so the
#      box comes up "from infancy" with zero registry dependency, versions pinned
#      to the sim-validated set. `docker load` is NOT idempotent in the way this
#      line used to claim — it RE-POINTS an existing tag — so the step asks the
#      tar whether its repo:tag is already here. If no payload is present, fall
#      back LOUDLY to the old pull-at-compose-up behaviour.
#   4. `docker compose up -d` — starts all services (images already loaded in step
#      3; any not baked are pulled here) with restart:unless-stopped, then
#      (4b) assert caddy can actually READ the kiosk config it is about to serve.
#   5. Wait for Technitium to be healthy, then run provision-technitium.sh
#      (zero-touch DNS: zone, split-horizon records, forwarders, blocklists);
#      then, only when FINANCE_SERVICE=actual, provision-actual.sh (A9d: set
#      the minted Actual server password on the un-bootstrapped server —
#      idempotent no-op afterwards).
#   6. Point the HOST resolver at the local Technitium so the box itself uses it.
#   7. Stamp .provisioned.
#
# Re-running is safe: compose is declarative, provisioning is idempotent.
# AND IT DOES RE-RUN. `RemainAfterExit=yes` only stops a second start within ONE
# boot; the unit is WantedBy=multi-user.target, so it runs again after every
# reboot, and the runbook tells the operator to re-run it by hand. /opt/homehub/
# .provisioned is a STAMP, not a guard — nothing reads it. Any step that asks
# "was this already here?" must therefore ask it of an input, never of its own
# output, or the answer is yes from the second boot onward (step 3e, 2026-08-03).
set -euo pipefail

STACK_DIR="/opt/homehub/stack"
MARKER="/opt/homehub/.provisioned"
log() { echo "[firstboot] $*"; }

cd "$STACK_DIR" || { log "FATAL: $STACK_DIR missing"; exit 1; }

# ── 1. sanity ────────────────────────────────────────────────────────────────
if [ ! -f .env ]; then
    log "FATAL: $STACK_DIR/.env missing (autoinstall should have seeded it)"; exit 1
fi

# ── 1a. refresh the BOOT COPIES of this script and powertune.sh ──────────────
#
# WHY THIS IS HERE, AND WHY IT IS EARLY. The unit runs /usr/local/sbin/
# homehub-firstboot.sh, a copy that user-data made once at reimage time and
# nothing refreshed afterwards. So after a deploy the box converged once and the
# next boot ran old code (docs/design/firstboot-boot-copy-refresh-2026-10-09.md).
# --run-firstboot runs the /opt copy, which IS current, so the new code installs
# its own boot copy. Placed after the .env guard above (the only exits a normal
# run can take before this point, both guards against a missing tree) and before
# anything that can fail, so a run that later fails still refreshes the boot
# copies. `install` replaces the inode, so a bash already executing the old boot
# copy keeps reading its unlinked original and is not disturbed.
install -m 0755 "$STACK_DIR/autoinstall/firstboot.sh" /usr/local/sbin/homehub-firstboot.sh
install -m 0755 "$STACK_DIR/autoinstall/powertune.sh" /usr/local/sbin/powertune.sh

if grep -q "REPLACE_WITH" .env; then
    log "WARNING: .env still contains REPLACE_WITH placeholders."
    log "The stack will start but TLS/auth/DNS may be wrong until you edit .env"
    log "and re-run: sudo /usr/local/sbin/homehub-firstboot.sh"
fi

# ── 1b. give /var/lib/docker its own LV, out of the space the installer left ──
#
# WHY THIS EXISTS. Subiquity's guided LVM ("layout: name: lvm", no
# sizing-policy) gives the root LV about HALF the volume group and leaves the
# rest unallocated — 62 GB of a 125 GB disk on this box, measured 2026-08-09.
# Nothing had ever claimed it, so half the SSD sat idle while everything shared
# one filesystem.
#
# WHAT IT BUYS, and it is not the space. Docker is the one path here that grows
# without bound: images, layers, volumes, and the tier-2 profiles (immich,
# immich-ml, jellyfin) are exactly the things that grow. On one filesystem, a
# runaway pull fills ROOT — and a full root on the box that serves this LAN's
# DNS does not degrade, it fails: journald stops, sshd cannot write, and
# recovery needs the console. Measured on the panel the same day: its media sync
# took / to 100% and the box stayed up only because nothing else needed to write.
# On its own LV, docker fills ITS filesystem, compose reports a disk error, and
# the rest of the box keeps running.
#
# PROPORTIONAL, NEVER ABSOLUTE. `-l 60%FREE` is 60% of what is unallocated, so
# the same line is correct on the 128 GB production NVMe and on a small lab
# VHDX. A literal `-L 60G` would simply fail on the smaller disk, and would do
# it here, at firstboot, on a box with no console.
#
# THE REMAINING 40% IS LEFT UNALLOCATED ON PURPOSE. ext4 grows online in seconds
# (`lvextend -r`); it shrinks only unmounted, which for / means rescue media. So
# space committed to the wrong LV is expensive and space left in the VG is free
# to direct later. This split is a guess, and the reserve is what makes a wrong
# guess cheap.
#
# IDEMPOTENT, and the question it asks is "IS /var/lib/docker ALREADY ON ITS OWN
# LV" — the END STATE — not "does the LV exist".
#
# IT USED TO ASK THE SECOND, AND THAT WAS THE BUG (found 2026-08-09, run
# 20260809-145118). The LV is this step's OWN OUTPUT, and the unit header is
# explicit that a step must never ask "has this already happened?" of its own
# output. It cost exactly what that warning predicts: the run was SIGTERMed
# between `mkfs` and `mount` (see homehub-firstboot.service — a self-inflicted
# stop, now fixed), leaving a formatted LV that nothing mounted. On the next
# boot `lvs` found it, said "already exists — nothing to do", and returned. So
# the box could never finish the job, and "re-run the script" — the DOCUMENTED
# repair for every other step here — was the one thing that could not work.
#
# A half-done storage change that cannot self-repair is worse than one that
# never started, so the guard now checks the mount and resumes from wherever the
# previous attempt stopped.
setup_docker_lv() {
    command -v lvs >/dev/null 2>&1 || { log "1b: no LVM tooling — skipping the docker LV"; return 0; }

    # ASKED OF THE ROOT DEVICE, not of "the first VG on the box". A box with a
    # second volume group — a data disk, a leftover — must not have its docker
    # LV carved out of the wrong one. If / is not an LV at all, lvs fails, $vg is
    # empty, and this returns without touching anything.
    local rootdev vg
    rootdev="$(findmnt -no SOURCE / 2>/dev/null)"
    vg="$(lvs --noheadings -o vg_name "$rootdev" 2>/dev/null | awk '{$1=$1;print}')"
    [ -n "$vg" ] || { log "1b: / is not on LVM — skipping the docker LV (nothing to carve)"; return 0; }

    # THE END-STATE QUESTION. Already mounted from our LV = the work is done,
    # on this boot and every later one.
    if [ "$(findmnt -no SOURCE /var/lib/docker 2>/dev/null)" = "/dev/mapper/${vg//-/--}-docker--data" ]; then
        log "1b: /var/lib/docker is already on $vg/docker-data — nothing to do"
        return 0
    fi

    if lvs "$vg/docker-data" >/dev/null 2>&1; then
        # The LV is there but the mount is not, so a previous attempt died
        # part-way. Resume rather than return: skip the carve, keep every step
        # after it. mkfs is re-run only if the volume has no filesystem, which
        # is the one case where the previous attempt stopped even earlier.
        log "1b: $vg/docker-data exists but /var/lib/docker is not mounted from it — finishing the move"
        if ! blkid -s TYPE -o value "/dev/$vg/docker-data" >/dev/null 2>&1; then
            log "1b: the volume has no filesystem — making one"
            mkfs.ext4 -q -L docker-data "/dev/$vg/docker-data" || { log "1b: WARNING mkfs failed — leaving docker on root"; return 0; }
        fi
    else
        # Free extents, not free bytes: 0 means the installer already used the
        # whole VG (sizing-policy: all, or a hand-built layout). That is a
        # legitimate configuration and must not be an error.
        local freeext
        freeext="$(vgs --noheadings -o vg_free_count "$vg" 2>/dev/null | tr -d ' ')"
        if [ -z "$freeext" ] || [ "$freeext" -lt 256 ]; then
            log "1b: $vg has no meaningful free space (${freeext:-0} extents) — leaving /var/lib/docker on root"
            return 0
        fi

        log "1b: carving /var/lib/docker onto its own LV from $vg (${freeext} free extents)"
        lvcreate -y -l 60%FREE -n docker-data "$vg" || { log "1b: WARNING lvcreate failed — leaving docker on root"; return 0; }
        mkfs.ext4 -q -L docker-data "/dev/$vg/docker-data" || { log "1b: WARNING mkfs failed — leaving docker on root"; return 0; }
    fi

    # STOP DOCKER BEFORE MOVING ITS STATE. On a fresh install this directory is
    # nearly empty, but "nearly" is not "empty" — the daemon creates its storage
    # driver tree at first boot, and mounting over live state would hide it from
    # a running daemon rather than move it.
    #
    # THIS LINE IS ONLY SURVIVABLE BECAUSE homehub-firstboot.service SAYS
    # `Wants=docker.service`, NOT `Requires=`. Under Requires=, systemd
    # propagates the stop back to this very unit and SIGTERMs the script here,
    # mid-move — which is exactly what happened on 2026-08-09. If you ever
    # restore Requires=, this step will kill itself again; check_docker_lv_stop
    # in scripts/validate_config.py fails the build if you do.
    systemctl stop docker.socket docker 2>/dev/null || true

    local tmp; tmp="$(mktemp -d)"
    mount "/dev/$vg/docker-data" "$tmp"
    if [ -d /var/lib/docker ] && [ -n "$(ls -A /var/lib/docker 2>/dev/null)" ]; then
        cp -a /var/lib/docker/. "$tmp"/ || { log "1b: WARNING could not copy existing docker state — leaving it on root"; umount "$tmp"; rmdir "$tmp"; systemctl start docker 2>/dev/null || true; return 0; }
        rm -rf /var/lib/docker/* /var/lib/docker/.[!.]* 2>/dev/null || true
    fi
    umount "$tmp"; rmdir "$tmp"
    mkdir -p /var/lib/docker

    # BY UUID, not by /dev/<vg>/<lv>. A device-mapper path depends on the VG name
    # surviving; a UUID does not, and fstab is read before anything can fix it.
    #
    # nofail, because the failure modes are not symmetric. If this mount is ever
    # unsatisfiable, `nofail` means the box boots with docker back on root — the
    # behaviour it had before this step existed. Without it, systemd drops to
    # emergency.target on a headless machine, which is the 2026-08-06 signature
    # this project has already paid for once.
    local uuid; uuid="$(blkid -s UUID -o value "/dev/$vg/docker-data")"
    if ! grep -q "$uuid" /etc/fstab 2>/dev/null; then
        printf 'UUID=%s /var/lib/docker ext4 defaults,nofail 0 2\n' "$uuid" >> /etc/fstab
    fi
    mount /var/lib/docker
    systemctl start docker 2>/dev/null || true
    log "1b: /var/lib/docker is now $(findmnt -no SIZE /var/lib/docker 2>/dev/null), separate from root"
}
setup_docker_lv

# ── 1b-scratch. THE NVMe SCRATCH VOLUME (SN-050, SR-102; stack/scratch) ──────
#
# 22 GiB of the VG (grown online from 18 when HOMEHUB_SCRATCH_SIZE_MIB is raised;
# never shrunk) for recording and staging, OFF THE ROOT FILESYSTEM, with a
# hard project quota per writer (door/ meetings/ ottertube/). AFTER 1b ON
# PURPOSE: the docker LV takes its 60% of the free space first, exactly as it
# always has, and the scratch LV comes out of what is left.
#
# A REIMAGE RECREATES IT, DELIBERATELY (plan W4a.4). The tracked config
# describes a hub that has the volume, and its writers refuse to start without
# it, so a reflash that left it out would come up with the door recorder down
# and no one told. The DATA does not survive a reimage and is not meant to:
# scratch is not backed up (storage-map section 3c). The IDENTITY does: when
# HOMEHUB_SCRATCH_UUID is set, the filesystem is made with that UUID, so the
# writers' guard knob stays true across the reflash.
#
# NON-DESTRUCTIVE, END-STATE, NON-FATAL. homehub_scratch.py ensure asks each
# step's end state first and resumes a half-done run; it never touches an LV
# but its own, never formats a device with any signature on it, never edits an
# fstab line it did not write, and STOPS (changing nothing) when the VG would
# keep less than HOMEHUB_SCRATCH_VG_RESERVE_MIB free - the lab's small disks
# land there. Every outcome is a log line; none fails this unit.
__scratch_on="$(sed -n 's/^HOMEHUB_SCRATCH_ENABLED=//p' "$STACK_DIR/.env" 2>/dev/null | tail -n1 \
        | tr -d "\"'" | tr -d '[:space:]')"
if [ "$__scratch_on" = true ] && [ -f "$STACK_DIR/scratch/homehub_scratch.py" ]; then
    if python3 "$STACK_DIR/scratch/homehub_scratch.py" --env-file "$STACK_DIR/.env" ensure; then
        log "1b-scratch: the scratch volume is in place at /srv/scratch"
    else
        log "WARN: 1b-scratch: the scratch volume was NOT ensured (see the lines above); its writers stay down"
    fi
elif [ "$__scratch_on" = true ]; then
    log "WARN: 1b-scratch: HOMEHUB_SCRATCH_ENABLED=true but $STACK_DIR/scratch is missing from the payload"
else
    log "1b-scratch: HOMEHUB_SCRATCH_ENABLED is not true - no scratch volume"
fi

# ── 1c. THE BOX'S TIMEZONE, WHICH NOTHING USED TO SET ────────────────────────
#
# Found 2026-08-30 (open-items C39). The installer left the OS on UTC because
# nothing here ever set it, and `TIMEZONE` in .env was an untouched template
# default of `Etc/UTC`. That is not cosmetic: **systemd's OnCalendar is read in
# the BOX's local time**, so both backup timers were firing five hours off the
# clock times they were written to mean — the nightly's `03:30` landed at 22:30
# for a UTC-5 household, and nobody noticed for weeks because a log line in UTC
# looks correct to a reader who assumes UTC.
#
# ONE SOURCE, BOTH LAYERS. `TIMEZONE` already reaches eight containers as
# `TZ: ${TIMEZONE}` (finance-auditor reads RUN_AT as box-local off it). This
# step points the OS at the same value, so the timers and the containers cannot
# disagree, and a reimage cannot silently revert to UTC.
#
# FAIL-OPEN and idempotent, like every other optional step in this file: no
# .env, an unset value, or a name zoneinfo does not know leaves the box exactly
# as it was. An unknown name is worth a loud line rather than a silent UTC.
__tz="$(sed -n 's/^TIMEZONE=//p' "$STACK_DIR/.env" 2>/dev/null | tail -n1 \
        | tr -d "\"'" | tr -d '[:space:]')"
if [ -n "${__tz:-}" ]; then
    if [ "$(timedatectl show -p Timezone --value 2>/dev/null)" = "$__tz" ]; then
        log "1c: timezone already $__tz"
    elif [ -e "/usr/share/zoneinfo/$__tz" ]; then
        timedatectl set-timezone "$__tz" 2>/dev/null \
            && log "1c: timezone set to $__tz (was $(date -u +%Z); OnCalendar is read in THIS zone)" \
            || log "WARN: 1c: timedatectl refused '$__tz' — timers stay on $(timedatectl show -p Timezone --value 2>/dev/null)"
    else
        log "WARN: 1c: TIMEZONE='$__tz' is not a zoneinfo name — leaving the box on $(timedatectl show -p Timezone --value 2>/dev/null); backup timers will fire in THAT zone"
    fi
else
    log "1c: no TIMEZONE in .env — leaving the box on $(timedatectl show -p Timezone --value 2>/dev/null)"
fi

# ── 1d. WHEN UNATTENDED UPGRADES MAY RESTART THINGS (C59 / C61) ─────────────
# Ubuntu ships apt-daily-upgrade.timer as `*-*-* 6:00` with
# RandomizedDelaySec=60m. It runs unattended-upgrades, and `needrestart` then
# restarts every daemon linked against an upgraded library. That is NOT
# hypothetical here, twice over:
#
#   C59 (measured 2026-09-01): libbz2-1.0 was the ONLY package upgraded, xrdp
#   was never upgraded at all, and needrestart restarted it anyway because it
#   links against the library. That destroyed sesman's session table, orphaned
#   a live desktop, and every RDP login afterwards died in one second blaming
#   the window manager. Permanent until a human killed the orphan.
#
#   C61 (still open): dockerd is not on needrestart's exclusion list either. A
#   restart bounces every container AND kills any `docker compose run` in
#   flight - which is exactly how homehub-library-backup.service runs the
#   FileBackup container. A killed container leaves a stale Temp that then
#   refuses every LATER backup too. One unattended patch, two outages, the
#   second one silent for days.
#
# THE FIX IS SCHEDULING, NOT DISABLING. Patching is worth more than the
# restarts cost, so upgrades still happen - once a week, at a known time, in
# the quiet half hour before the 03:00 backup rather than at a random moment
# inside the working day. A restart that lands 30 minutes BEFORE the backup is
# harmless; the same restart at 06:54 is what cost 2026-09-01.
#
# RandomizedDelaySec MUST be zeroed. The shipped 60m would smear a nominal
# 02:30 across 02:30-03:30 - i.e. straight into the backup this window exists
# to precede. The empty OnCalendar= clears the shipped 6:00 first; without it
# BOTH schedules stay active and the daily one still fires.
#
# apt-daily.timer is deliberately untouched: it only refreshes package lists,
# installs nothing, and therefore restarts nothing.
#
# Persistent=true is kept on purpose: a run missed because the box was off
# happens at the next boot. Late patching beats skipped patching, and a
# boot-time restart is harmless because no session or backup exists yet.
#
# This does NOT close C61. It narrows the window; it does not stop a restart
# landing on a backup that is STILL RUNNING from a previous week, and it does
# not help if apt overruns 03:00. Excluding dockerd from needrestart is the
# belt to this braces, and is the Owner's call.
mkdir -p /etc/systemd/system/apt-daily-upgrade.timer.d
cat > /etc/systemd/system/apt-daily-upgrade.timer.d/override.conf <<'EOF'
# Installed by firstboot 1d. See HomeHub open-items.md C59 / C61.
# Weekly, exact, 30 minutes before the 03:00 backup - NOT daily at a random time.
[Timer]
OnCalendar=
OnCalendar=Sun *-*-* 02:30:00
RandomizedDelaySec=0
Persistent=true
EOF
# The timer is NOT restarted here: Persistent=true means a restart can fire a
# missed run at once, and that run must already find the guard below in place.

# THE WINDOW IS NOT ENOUGH ON ITS OWN (SR-137). On 2026-11-01 the Sunday 02:30
# run upgraded libbrotli1 and needrestart restarted the transient units of a
# GParted Resize/Move 24h54m into the operation; GParted was terminated
# mid-move. An operation that runs for days spans every window, so both callers
# now ask homehub-maintenance-hold first (its header has the rules):
#   - apt-daily-upgrade.service gets it as an ExecCondition: held = this week's
#     run is skipped, cleanly, reasons in the journal; a probe error = red unit.
#   - needrestart gets 80-homehub-maintenance-hold.conf: held = no service or
#     container restart, for manual apt too.
# ExecCondition is list-valued and the stock unit has none, so this drop-in ADDS
# one with no reset - which is the intent: it must never displace a condition a
# future apt package ships.
install -m 0755 "$STACK_DIR/autoinstall/homehub-maintenance-hold.sh" /usr/local/sbin/homehub-maintenance-hold
mkdir -p /etc/systemd/system/apt-daily-upgrade.service.d
cat > /etc/systemd/system/apt-daily-upgrade.service.d/homehub-maintenance-hold.conf <<'EOF'
# Installed by firstboot 1d (SR-137). Skip the unattended upgrade while a disk
# operation, backup or operator hold is in progress: `homehub-maintenance-hold check`.
[Service]
ExecCondition=/usr/local/sbin/homehub-maintenance-hold check
EOF
if [ -d /etc/needrestart ]; then
    install -d -m 0755 /etc/needrestart/conf.d
    install -m 0644 "$STACK_DIR/autoinstall/80-homehub-maintenance-hold.conf" /etc/needrestart/conf.d/80-homehub-maintenance-hold.conf
    # PROVE it parses: needrestart dies on a conf.d syntax error, and it runs
    # after every apt transaction, so a broken file would fail them all.
    if command -v perl >/dev/null 2>&1 \
        && ! perl -c /etc/needrestart/conf.d/80-homehub-maintenance-hold.conf >/dev/null 2>&1; then
        rm -f /etc/needrestart/conf.d/80-homehub-maintenance-hold.conf
        log "WARN: 1d: 80-homehub-maintenance-hold.conf failed perl -c - removed; needrestart will NOT honour the hold"
    fi
    # The camera units are never restarted by needrestart (SR-137, the
    # 2026-11-15 02:30 four-restart episode); same install, same perl -c proof.
    install -m 0644 "$STACK_DIR/autoinstall/81-homehub-camera-no-restart.conf" /etc/needrestart/conf.d/81-homehub-camera-no-restart.conf
    if command -v perl >/dev/null 2>&1         && ! perl -c /etc/needrestart/conf.d/81-homehub-camera-no-restart.conf >/dev/null 2>&1; then
        rm -f /etc/needrestart/conf.d/81-homehub-camera-no-restart.conf
        log "WARN: 1d: 81-homehub-camera-no-restart.conf failed perl -c - removed; needrestart may restart the camera units"
    fi
else
    log "WARN: 1d: needrestart is not installed - the hold covers the scheduled upgrade only"
fi
# ONE reload, then the timer, in this order on purpose: an overdue Persistent
# timer fires the moment it is (re)started, and on the first boot after a
# delivery that run must already see the ExecCondition and the needrestart
# snippet (Codex review 2026-11-01).
systemctl daemon-reload
log "1d: maintenance hold installed: $(/usr/local/sbin/homehub-maintenance-hold check 2>&1 | tail -n 1)"
systemctl restart apt-daily-upgrade.timer 2>/dev/null || true
log "1d: unattended upgrades -> Sun 02:30 exactly (was daily 06:00 +/-60m), and only when the maintenance hold is clear"

# ── 1e. WEEKLY TRIM, WITHOUT THE WEEKLY RED LINE ─────────────────────────────
# Stock fstrim.timer does real and useful work on the NVMe (33.6 GiB on `/` and
# again on /var/lib/docker, measured 2026-09-16) and then fails the unit,
# because it also asks the two USB SPINNING disks to trim and one enclosure
# answers EREMOTEIO rather than the EOPNOTSUPP that `--quiet-unsupported`
# suppresses. The reasoning and the device-advertises-discard rule that
# replaces it live in the header of homehub-fstrim.sh.
#
# THE EMPTY `ExecStart=` IS THE WHOLE TRICK. ExecStart is list-valued, and a
# drop-in ADDS to a list-valued directive rather than replacing it. Without the
# reset the unit would run BOTH the stock command and ours — the red would come
# straight back, with an override that reads as if it were correct.
install -m 0755 "$STACK_DIR/autoinstall/homehub-fstrim.sh" /usr/local/sbin/homehub-fstrim
mkdir -p /etc/systemd/system/fstrim.service.d
cat > /etc/systemd/system/fstrim.service.d/override.conf <<'EOF'
# Installed by firstboot 1e. See stack/autoinstall/homehub-fstrim.sh.
# The empty ExecStart= is load-bearing: without it systemd runs BOTH commands.
[Service]
ExecStart=
ExecStart=/usr/local/sbin/homehub-fstrim
EOF
systemctl daemon-reload
log "1e: fstrim -> homehub-fstrim (skips devices advertising no discard support; the SSD is still trimmed weekly)"

# ── 2. oauth2-proxy allow-list (Q10.5) ───────────────────────────────────────
# Materialize authenticated-emails.txt (one account per line) from the
# comma/space-separated OAUTH2_PROXY_ALLOWED_EMAILS in .env. Gitignored output.
# DO NOT `source` .env. This used to be `set -a; . ./.env; set +a` and it is
# how the first successful install died, one second into first boot:
#
#     ./.env: line 43: $2: unbound variable
#
# .env is a docker-compose env file, NOT a shell script — every value is
# literal text. Sourcing it makes bash expand that text, and EVERY basic_auth
# hash here is bcrypt, i.e. starts with `$2a$14$`. Under `set -u` (line 23)
# the unbound `$2` aborts the script outright.
#
# Turning off `set -u` would be the WRONG fix and strictly more dangerous:
# `$2` and `$1` would expand to nothing, the hash would be SILENTLY corrupted,
# Caddy would reject every login, and nothing anywhere would say why. The hard
# failure was the good outcome.
#
# Compose reads .env itself, without shell expansion, so nothing else in this
# script needs it — OAUTH2_PROXY_ALLOWED_EMAILS is the only value used here.
# Read that one literally. Bonus: no longer exports every secret in the file
# into this process's environment as a side effect.
env_value() {
    local __v
    __v=$(sed -n "s/^[[:space:]]*$1[[:space:]]*=//p" .env | tail -n1)
    case "$__v" in
        \"*\") __v=${__v#\"}; __v=${__v%\"} ;;
        \'*\') __v=${__v#\'}; __v=${__v%\'} ;;
        # UNQUOTED: strip a trailing ` # comment`, as shell sourcing and
        # compose's own .env parser both do. `.env` documents values inline
        # (LAN_IP=0.0.0.0   # VMTEST: …), and keeping the comment made the
        # value unusable. A `#` with no space before it stays — it may be
        # part of a password.
        *) __v=${__v%%[[:space:]]#*}
           __v=${__v%"${__v##*[![:space:]]}"} ;;
    esac
    # Compose stores a literal '$' as '$$' because it interpolates .env values.
    # Collapse it back so this script sees what the containers receive.
    __v=${__v//\$\$/\$}
    printf '%s' "$__v"
}

# Keep the bulk Compose calls from bypassing the mount-guarded media unit,
# including when an imported .env accidentally lists the profile.
_compose_profiles="${COMPOSE_PROFILES-$(env_value COMPOSE_PROFILES)}"
_compose_profiles="$(printf '%s' "$_compose_profiles" | tr -d '[:space:]')"
case ",$_compose_profiles," in
    *,media-arr,*|*,frigate,*|*,'*',*)
        log "WARN: remove media-arr, frigate, and wildcard profiles from COMPOSE_PROFILES; those units start through systemd"
        IFS=, read -ra _profiles <<< "$_compose_profiles"
        _safe_profiles=""
        for _profile in "${_profiles[@]}"; do
            case "$_profile" in
                media-arr|frigate|\*|'') ;;
                *) _safe_profiles="${_safe_profiles:+$_safe_profiles,}$_profile" ;;
            esac
        done
        export COMPOSE_PROFILES="$_safe_profiles"
        ;;
esac

ALLOWED_EMAILS="$(env_value OAUTH2_PROXY_ALLOWED_EMAILS)"
EMAILS_FILE="$STACK_DIR/oauth2-proxy/authenticated-emails.txt"
if [ -n "$ALLOWED_EMAILS" ]; then
    mkdir -p "$STACK_DIR/oauth2-proxy"
    printf '%s' "$ALLOWED_EMAILS" | tr ', ' '\n\n' | sed '/^$/d' > "$EMAILS_FILE"
    log "oauth2-proxy allow-list written ($(wc -l < "$EMAILS_FILE") account(s))"
elif [ ! -f "$EMAILS_FILE" ]; then
    log "WARNING: no OAUTH2_PROXY_ALLOWED_EMAILS set and no allow-list file — the"
    log "tracker will reject every sign-in until you populate it."
    : > "$EMAILS_FILE"   # empty file so the bind-mount is a file, not a dir
fi

# ── 2b. admin sign-in file (ADMIN_PORTAL_PLAN_2026-09-22 §3) ─────────────────
# admin-auth (a second oauth2-proxy) reads `user:bcrypt` from a single-file bind
# mount of $STACK_DIR/admin-auth/htpasswd. Materialised from ADMIN_AUTH_USER +
# ADMIN_AUTH_HASH exactly as the allow-list above is, with three differences:
#
#   * WRITTEN IN PLACE, AND ONLY WHEN IT CHANGED. `>` truncates the existing
#     inode, which a single-file bind mount keeps seeing; `install`/`mv` would
#     swap the inode and the running container would keep the old file for
#     ever. Unchanged content is not rewritten, so oauth2-proxy's file watcher
#     is not poked on every boot.
#   * 0640 root:65532, NOT the allow-list's 0644. This holds a password hash
#     (T3), and the image runs as uid 65532 whose primary group is 65532
#     (`nonroot` in the image's /etc/passwd; checked on the pinned v7.15.2).
#     Group-read is all it needs; no host account has that gid.
#   * NEVER LOGGED. Not the hash, not its length.
#
# THE HASH ARRIVES WITH EVERY `$` DOUBLED. Materialize-Deploy escapes `$` as
# `$$` in the compose .env (measured on the hub: `$$2b$$12$$…`), and compose
# un-doubles it for containers - but this file is not read by compose. Written
# raw, every sign-in would 401 exactly like a wrong password. env_value collapses
# `$$` to `$` and leaves a hand-written single-`$` hash as it is; the result
# must then look like bcrypt or nothing is written.
#
# firstboot runs on every boot (see the header), so this converges each time.
# A placeholder or empty hash leaves the file as it is (or creates it empty, so
# docker binds a file and not a directory) and warns. admin-auth REFUSES TO
# START on an empty file ("doesn't contain a single valid user entry", measured
# on v7.15.2), so the gated sites answer 502 - closed, and loudly, which is the
# safe way to be unconfigured.
ADMIN_AUTH_UID_GID=65532
HTPASSWD_FILE="$STACK_DIR/admin-auth/htpasswd"
mkdir -p "$STACK_DIR/admin-auth"
if [ -d "$HTPASSWD_FILE" ]; then
    # docker creates a missing bind source as a DIRECTORY. An empty one is that
    # artefact and is safe to replace; anything else is left for a human.
    rmdir "$HTPASSWD_FILE" 2>/dev/null \
        && log "2b: removed an empty directory docker had created at admin-auth/htpasswd" \
        || log "WARNING: 2b: admin-auth/htpasswd is a non-empty DIRECTORY - not touching it; admin sign-in will not work"
fi
if [ ! -d "$HTPASSWD_FILE" ]; then
    __admin_user="$(env_value ADMIN_AUTH_USER)"
    __admin_hash="$(env_value ADMIN_AUTH_HASH)"
    if [ -z "$__admin_hash" ] || [ "${__admin_hash#*REPLACE_WITH}" != "$__admin_hash" ]; then
        log "WARNING: 2b: ADMIN_AUTH_HASH is empty or a placeholder - admin sign-in file left unchanged; nobody can sign in to *.admin until it is set"
    elif ! [[ "$__admin_user" =~ ^[A-Za-z0-9._@-]{1,64}$ ]]; then
        log "WARNING: 2b: ADMIN_AUTH_USER is empty or has characters an htpasswd line cannot carry - admin sign-in file left unchanged"
    elif ! [[ "$__admin_hash" =~ ^\$2[aby]\$[0-9]{2}\$[./A-Za-z0-9]{53}$ ]]; then
        log "WARNING: 2b: ADMIN_AUTH_HASH is not a bcrypt hash (\$2a\$/\$2b\$/\$2y\$) - admin sign-in file left unchanged"
    elif [ "$(cat "$HTPASSWD_FILE" 2>/dev/null)" = "$__admin_user:$__admin_hash" ]; then
        log "2b: admin sign-in file unchanged (user '$__admin_user')"
    else
        printf '%s:%s\n' "$__admin_user" "$__admin_hash" > "$HTPASSWD_FILE" \
            && log "2b: admin sign-in file written in place (user '$__admin_user')" \
            || log "WARNING: 2b: could not write admin-auth/htpasswd"
    fi
    unset __admin_user __admin_hash
    [ -e "$HTPASSWD_FILE" ] || : > "$HTPASSWD_FILE"
    chown "root:$ADMIN_AUTH_UID_GID" "$HTPASSWD_FILE" 2>/dev/null || log "WARN: 2b: could not chgrp admin-auth/htpasswd to $ADMIN_AUTH_UID_GID"
    chmod 0640 "$HTPASSWD_FILE" 2>/dev/null || log "WARN: 2b: could not chmod admin-auth/htpasswd"
fi

# ── 3. load the baked image payload (Q10.9 B+ ALL-IMAGES) ─────────────────────
# A freshly-imaged AWOW carries every stack image as a docker-save tar in the
# deploy payload (built by vmtest/export-images.sh, versions pinned to the
# sim-validated set), so first boot needs ZERO registry/internet access for
# container images — including naglight:local, which has no registry home at all
# (Q10.2). The tars ride inside deploy-payload/, so they land wherever the payload
# lands; check every layout the light + repacked ISO paths can produce.
# GRACEFUL DEGRADE: if NO payload is present (e.g. a seed built without images),
# log loudly and fall through to the pre-Q10.9 pull-at-compose-up behaviour.
shopt -s nullglob
IMAGES_DIR=""
for cand in \
    /opt/homehub/images \
    "$STACK_DIR/images" \
    /cdrom/deploy-payload/images \
    /media/deploy-payload/images; do
    tars=("$cand"/*.tar "$cand"/*.tar.zst)
    if [ -d "$cand" ] && [ "${#tars[@]}" -gt 0 ]; then
        IMAGES_DIR="$cand"; break
    fi
done

# ── WHAT A TAR WOULD INSTALL, ASKED OF THE TAR ───────────────────────────────
# Prints the repo:tag(s) a `docker load` of this archive would (re)point, one per
# line, or nothing when they cannot be determined — and "nothing" must always
# mean LOAD IT, because refusing to load on a parse failure would silently strand
# a box with no images at all.
#
# Two sources, cheapest first. images.manifest.tsv is written beside the tars by
# vmtest/export-images.sh (ref / id / digest / file / bytes) and is exact, so a
# normal payload never has to open an archive. A tar with no row — a payload
# built before the manifest existed, or one staged by hand — is asked directly:
# `docker save` puts a manifest.json at the archive root whose RepoTags carry the
# same answer. No jq: it is not in packages.list and this must work on a box with
# nothing but the base system.
tar_repo_tags() {
    local tar="$1" base tags="" json=""
    base="$(basename "$tar")"
    if [ -f "$IMAGES_DIR/images.manifest.tsv" ]; then
        tags="$(awk -F'\t' -v f="$base" '$4 == f { print $1 }' "$IMAGES_DIR/images.manifest.tsv" 2>/dev/null || true)"
    fi
    if [ -z "$tags" ]; then
        case "$tar" in
            *.tar.zst)
                command -v zstd >/dev/null 2>&1 && \
                    json="$(zstd -dc "$tar" 2>/dev/null | tar -xO manifest.json 2>/dev/null || true)" ;;
            *)  json="$(tar -xOf "$tar" manifest.json 2>/dev/null || true)" ;;
        esac
        # One archive can carry several images, each with several tags, so pull
        # every "RepoTags":[…] block and then every string inside it. A null
        # RepoTags (an untagged save) matches nothing and correctly yields "".
        tags="$(printf '%s' "$json" \
                | grep -o '"RepoTags":\[[^]]*\]' 2>/dev/null \
                | sed 's/"RepoTags":\[//; s/\]//' | tr ',' '\n' | tr -d '"' || true)"
    fi
    printf '%s\n' "$tags" | sed '/^$/d'
}

# ── VERIFY WHAT WAS JUST LOADED IS THE IMAGE THE BAKE RECORDED ───────────────
# For the manifest rows whose tag PINS NO CONTENT (kind=local: naglight:local,
# sure-auroleap:local, ...) or whose pin was verified at bake time (kind=pinned:
# the digest-pinned postgres/redis), a wrong image under the right tag must not
# start silently.
#
# WHAT IS COMPARED. Not `.Id`: that is the config digest on Docker's classic
# image store but the manifest/index digest on the containerd store, so the dev PC
# that baked and the hub that loads can legitimately disagree, and an `.Id` check
# would false-fail every image. The manifest's rootfs_sha256 column is the sha256
# of the diff-id list (`{{json .RootFS.Layers}}`), which is the same on both.
# A row without that column (a payload baked before 2026-10-10) is not checked.
#
# WHAT HAPPENS ON A MISMATCH - and why it is not `exit 1`. This step runs before
# the mounts, compose, DNS and Samba, so aborting the unit here would take the
# whole box down for one bad image. And merely logging would be worse: the tag
# now points at the wrong image, the next boot's SKIP-if-present rule above would
# keep it, and it would start silently. So instead:
#   1. `docker rmi` the tag -> the next boot finds it absent and RETRIES the load
#      rather than skipping;
#   2. log loudly, and append a line to $IMAGE_LOAD_STATE (default
#      /var/lib/homehub/image-load.state, rewritten every boot), which
#      stack/provision/healthcheck.sh reports as a FAIL;
#   3. return 0 so the boot continues. Compose then cannot find the image
#      (the Sure services carry `pull_policy: never`, so it is not fetched from a
#      registry either) and that service fails to start. `docker compose up -d`
#      is all-or-nothing about its exit status, so it exits non-zero; step 4a
#      sees the FAILED lines in $IMAGE_LOAD_STATE, logs an ERROR naming the
#      image(s), DEFERS that exit code and carries on, so the mounts, DNS, Caddy,
#      Samba and the recovery supervisor still get installed. Step 7 then exits
#      with the deferred code and the unit ends red. A compose failure with NO
#      image-load failure is still an immediate FATAL, exactly as before.
# Only called after a real load - the SKIP path above deliberately keeps an
# operator's newer image, whose layers legitimately differ.
IMAGE_LOAD_STATE="${IMAGE_LOAD_STATE:-/var/lib/homehub/image-load.state}"
verify_loaded_image() {
    local name="$1" ref want_rootfs kind got
    [ -f "$IMAGES_DIR/images.manifest.tsv" ] || return 0
    while IFS=$'\t' read -r ref _ _ _ _ kind want_rootfs; do
        case "$kind" in local|pinned) ;; *) continue ;; esac
        if [ -z "$want_rootfs" ]; then
            log "  (no rootfs hash recorded for $ref - not verified)"
            continue
        fi
        got=""
        if docker image inspect "$ref" >/dev/null 2>&1; then
            got="$(docker image inspect "$ref" --format '{{json .RootFS.Layers}}' 2>/dev/null | sha256sum | cut -d' ' -f1)" || got=""
        fi
        if [ -n "$got" ] && [ "$got" = "$want_rootfs" ]; then
            log "  verified $ref (rootfs ${want_rootfs:0:12}, $kind)"
        else
            log "ERROR: loaded image $ref does NOT match the bake ($name): rootfs '${got:-<absent>}' != recorded '$want_rootfs'."
            log "  Removing the tag so the next boot retries the load instead of skipping it;"
            log "  the service using it will not start. Recorded in $IMAGE_LOAD_STATE."
            docker rmi "$ref" >/dev/null 2>&1 || docker rmi -f "$ref" >/dev/null 2>&1 || log "  WARN: could not remove $ref"
            mkdir -p "$(dirname "$IMAGE_LOAD_STATE")" 2>/dev/null || true
            printf 'FAILED ref=%s tar=%s want_rootfs=%s got_rootfs=%s\n' \
                "$ref" "$name" "$want_rootfs" "${got:-absent}" >> "$IMAGE_LOAD_STATE" 2>/dev/null \
                || log "  WARN: could not write $IMAGE_LOAD_STATE"
        fi
    done < <(awk -F'\t' -v f="$name" '$4 == f' "$IMAGES_DIR/images.manifest.tsv")
    return 0
}

if [ -n "$IMAGES_DIR" ]; then
    tars=("$IMAGES_DIR"/*.tar "$IMAGES_DIR"/*.tar.zst)
    log "loading ${#tars[@]} baked image tar(s) from $IMAGES_DIR (Q10.9 B+ — zero-registry first boot)"
    rm -f "$IMAGE_LOAD_STATE" 2>/dev/null || true   # a fresh verdict every boot
    loaded=0
    skipped=0
    for tar in "${tars[@]}"; do
        name="$(basename "$tar")"

        # ── SKIP A TAR WHOSE repo:tag IS ALREADY HERE (found 2026-08-24) ──────
        # `docker load` IS NOT A NO-OP FOR AN EXISTING TAG. It is a no-op for an
        # existing IMAGE — identical content re-loads to the same id and nothing
        # changes — and the two were conflated in this step's comment since it was
        # written. What load actually does is (re)bind the tag in the archive to
        # the archive's image, whatever the tag pointed at a moment earlier.
        #
        # MEASURED ON THE LAB HUB, drill 2026-08-24, filebackup:local:
        #     baked                    sha256:932791f9…
        #     after a remote update    sha256:d26a9df6…   (the operator's build)
        #     after `docker load` of the baked tar
        #                              sha256:932791f9…   ← silently back
        # and the operator's image was left dangling with no tag on it at all.
        #
        # WHY THAT IS A REAL BUG AND NOT A LAB CURIOSITY. This script re-runs on
        # EVERY boot (see the header: RemainAfterExit only stops a second start
        # within one boot). The documented way to ship a fix to a running hub is
        # build → scp → `docker load` → `compose up -d`, and for the four images
        # with no registry home — naglight, finance-auditor, filebackup,
        # caddy-cloudflare — that is the ONLY way. So every such update was living
        # on borrowed time: it worked, it was verified, and the next reboot threw
        # it away and put the ISO's vintage back, with nothing in any log saying a
        # rollback had happened. A hub reverting a security fix on a power cut is
        # the failure this closes.
        #
        # THE QUESTION IS ASKED OF THE INPUTS, per the header's rule. The tar says
        # which repo:tag it would bind; docker says what that tag holds now. It is
        # the step 1b shape ("is the END STATE already true?"), not the 3e shape
        # ("did I already run?") — nothing here consults a marker this step wrote.
        # A fresh reimage has an empty docker state, so nothing matches, and every
        # tar loads exactly as before: the zero-registry first boot is untouched.
        #
        # THE COST, stated because it is real: a payload whose TAR was replaced
        # in place under a tag the box already has will now be skipped. That is
        # the same lever inverted, and it stays available — a deliberate rollback
        # or re-flash of one image is `docker load -i <tar>` by hand, which still
        # re-points the tag exactly as it always did. Automatic and irreversible
        # was the wrong default; manual and explicit is the right one.
        _tags=()
        mapfile -t _tags < <(tar_repo_tags "$tar")
        if [ "${#_tags[@]}" -gt 0 ]; then
            _missing=""
            for _t in "${_tags[@]}"; do
                docker image inspect "$_t" >/dev/null 2>&1 || _missing="$_missing $_t"
            done
            if [ -z "$_missing" ]; then
                # One line per skipped tag, naming the id that is being KEPT, so
                # a rollback that does not happen is as visible in the journal as
                # one that does.
                for _t in "${_tags[@]}"; do
                    log "  SKIP $name: $_t is already present as $(docker image inspect "$_t" --format '{{.Id}}' 2>/dev/null || echo '?') — keeping it"
                done
                log "    (loading would re-point that tag at the baked image and discard any"
                log "     update made since the flash. Deliberate rollback: docker load -i $tar)"
                skipped=$((skipped + 1))
                continue
            fi
        fi

        case "$tar" in
            *.tar.zst)
                if command -v zstd >/dev/null 2>&1; then
                    if zstd -dc "$tar" | docker load 2>&1 | sed 's/^/[firstboot]   /'; then
                        loaded=$((loaded + 1))
                        verify_loaded_image "$name"
                    else
                        log "WARNING: docker load failed for $name — compose will try to PULL this image instead"
                    fi
                else
                    log "WARNING: $name is zstd-compressed but zstd is not installed — skipping; compose will PULL this image"
                fi
                ;;
            *)
                if docker load -i "$tar" 2>&1 | sed 's/^/[firstboot]   /'; then
                    loaded=$((loaded + 1))
                    verify_loaded_image "$name"
                else
                    log "WARNING: docker load failed for $name — compose will try to PULL this image instead"
                fi
                ;;
        esac
    done
    log "image payload: $loaded of ${#tars[@]} tar(s) loaded from $IMAGES_DIR ($skipped already present, left alone)"
else
    log "NOTICE: no baked image payload found (looked in /opt/homehub/images,"
    log "  $STACK_DIR/images, /cdrom/deploy-payload/images, /media/deploy-payload/images)."
    log "  Falling back to PULL-AT-COMPOSE-UP — 'docker compose up -d' fetches each image"
    log "  from its registry (needs internet). Pre-Q10.9-B+ behaviour; expected ONLY for a"
    log "  seed built WITHOUT vmtest/export-images.sh. naglight:local has no registry home,"
    log "  so the tracker will fail to start unless that image was staged some other way."
fi
shopt -u nullglob

# ── 3b. mount the storage-map data drives BEFORE anything bind-mounts into them ─
# ORDER IS LOAD-BEARING — this used to sit in step 5c, AFTER `docker compose
# up -d`, and that was a latent data-loss bug the moment any container bind-
# mounted a path under /srv/library:
#   docker CREATES a missing bind-mount source directory, on whatever filesystem
#   is there at container-start time. With the library unmounted that is the
#   SYSTEM disk; ntfs3 then mounts over /srv/library and SHADOWS it. The
#   container keeps writing to the now-invisible directory on the 119 GB system
#   disk, and every read through the share sees an empty library. Silent, and it
#   only surfaces when the system disk fills.
# It was harmless while MEDIA_ROOT defaulted to /srv/media and nothing mounted
# inside the library; enabling the media profiles (immich writes ${MEDIA_ROOT}/
# immich, jellyfin reads the video library) makes it live. Same reasoning the
# Samba block below already states for `root preexec` — it just has to happen
# before compose, not after.
#
# Not fatal when a drive is absent: `nofail` in the generated fstab options, and
# provision-mounts.sh exits 0 with a loud log on a sim/vmtest build that carries
# no fragment at all.
# ── 3a½. name the backup principal (Q-FB5, 2026-08-23) ───────────────────────
# The backup drive now mounts uid=65532 so the FileBackup container can write
# it without running as root. The fstab option is numeric, so the mount works
# either way — this only gives the uid a name (`filebackup`) for `ls -l` and
# the library-backup wrapper. FATAL inside the script (uid already taken =
# someone else owns the archives) is a real finding; it must not stop bring-up
# here, so it is a WARN at this boundary like the mounts below.
log "naming the backup principal (filebackup, uid 65532)…"
bash "$STACK_DIR/provision/provision-backup-principal.sh" || \
    log "WARN: backup principal provisioning reported a problem — see above"

log "mounting storage-map data drives (before compose — bind sources must be real)…"
bash "$STACK_DIR/provision/provision-mounts.sh" || \
    log "WARN: drive mounting reported a problem — see above"

# Prepare MediaArr first (so project 7107 reserves active Frigate 7108 space),
# then prepare Frigate (project 7108), before overrides and restore.
_media_arr_enabled="$(env_value MEDIA_ARR_ENABLED)"
_frigate_enabled="$(env_value FRIGATE_ENABLED)"
if [ "$_media_arr_enabled" = true ]; then
    if mountpoint -q /srv/media; then
        python3 "$STACK_DIR/media-arr/homehub_media_arr.py" ensure || \
            log "WARN: MediaArr storage preparation failed; the media unit will check again before starting"
    else
        log "WARN: /srv/media is not mounted; MediaArr will stay stopped"
    fi
fi
if [ "$_frigate_enabled" = true ]; then
    if mountpoint -q /srv/media; then
        python3 "$STACK_DIR/frigate/homehub_frigate.py" ensure || \
            log "WARN: Frigate storage preparation failed; the frigate unit will check again before starting"
    else
        log "WARN: /srv/media is not mounted; Frigate will stay stopped"
    fi
fi

# ── 3c. hardware-conditional compose overrides ───────────────────────────────
# Jellyfin's Quick Sync passthrough needs /dev/dri, and a `devices:` entry for a
# node that does not exist makes container CREATION fail outright — which would
# take the whole `docker compose up -d` down with it on any box without an iGPU.
# Generated here instead of being hardcoded in docker-compose.yml, so one stack
# file works on every box.
#   Note (measured 2026-08-01): a Hyper-V VM is NOT such a box — hyperv_drm
#   gives it /dev/dri with a card node but no renderD*, so the override is
#   written there too and simply has no VA-API to offer. Do not read "the gate
#   VM passed" as proof the no-device branch works; that has its own test.
MEDIA_ARR_ENABLED="${_media_arr_enabled}" MEDIA_ARR_DIR="${MEDIA_ARR_DIR-$(env_value MEDIA_ARR_DIR)}" \
    FRIGATE_ENABLED="${_frigate_enabled}" \
    bash "$STACK_DIR/provision/provision-compose-overrides.sh" || \
    log "WARN: could not regenerate Jellyfin and Frigate compose overrides"

# ── 3d. unpack the wall kiosk site's document root (IF-005 / PKG-1) ──────────
# `stack/wall-shell/` is empty in the repo by design — the "no product source"
# constraint — but caddy bind-mounts it read-only as /srv/wall-shell and serves
# it as the {$WALL_HOST}:{$WALL_PORT} site's document root (SR-016). The panel's
# renderer therefore has to ARRIVE, the way naglight:local does: as a built
# artifact in the payload.
#
# BEFORE compose up, deliberately. The mount is read-only from caddy's side, so
# unpacking afterwards would work — but a caddy that starts against an empty
# docroot serves 404 at / for however long that takes, and "the panel showed
# nothing" is a symptom with too many possible causes to want an extra one.
#
# Absent is FINE and expected on a public checkout (OfficeWallNaglight is
# private): the site then serves 404 at / while /api/* works, which is the
# documented half-built state. It is NOT fine for the A19 panel gate, so say so.
WALL_SITE_TARBALL=""
# Does the ARCHIVE carry a config.json of its own? Answered from the archive's
# LISTING, before anything is extracted — see step 3e, which is where the answer
# is used and where the reason it must be asked here is written out.
WALL_TARBALL_SHIPS_CONFIG=no
shopt -s nullglob
for cand in /opt/homehub/wall-site "$STACK_DIR/wall-site" /cdrom/deploy-payload/wall-site; do
    if [ -z "$WALL_SITE_TARBALL" ]; then
        for t in "$cand"/officewall-site-*.tar.gz; do WALL_SITE_TARBALL="$t"; break; done
    fi
done
shopt -u nullglob
if [ -n "$WALL_SITE_TARBALL" ]; then
    # NOT `tar -tzf … | grep -q`. This script runs under `set -o pipefail`
    # (line 23): `grep -q` exits at the FIRST match, `tar` then dies of SIGPIPE
    # (141), and the pipeline's status is that failure — so the pipeline reports
    # FAILURE exactly when the answer is YES, and `set -e` kills the script on
    # the good path. This repo has been bitten by that shape before. Write the
    # listing to a file, then grep the file: one command, no pipe, no ambiguity.
    # The member we care about is `<top>/config.json`, because the untar below
    # passes --strip-components=1 and only that depth lands on wall-shell/.
    _wall_listing="$(mktemp)"
    if tar -tzf "$WALL_SITE_TARBALL" > "$_wall_listing" 2>/dev/null; then
        if grep -Eq '^(\./)?[^/]+/config\.json$' "$_wall_listing"; then
            WALL_TARBALL_SHIPS_CONFIG=yes
        fi
    else
        log "WARN: could not list $WALL_SITE_TARBALL — cannot tell whether it ships a config.json of its own"
    fi
    rm -f "$_wall_listing"
    # --strip-components=1 drops the archive's leading site/ (packaging.md §4).
    log "unpacking the wall kiosk site: $(basename "$WALL_SITE_TARBALL") -> $STACK_DIR/wall-shell/"
    install -d -m 0755 "$STACK_DIR/wall-shell"
    if tar -xzf "$WALL_SITE_TARBALL" -C "$STACK_DIR/wall-shell" --strip-components=1; then
        [ -f "$STACK_DIR/wall-shell/index.html" ] || \
            log "WARN: the site payload unpacked but has no index.html — the kiosk site will 404 at /"
        if [ -f "$STACK_DIR/wall-shell/build-info.json" ]; then
            # The stamp both halves share: a hub and a panel whose revisions
            # differ are a mismatched deploy (packaging.md §2.1), and this is
            # the line that makes that visible instead of invisible.
            log "  wall site build: $(sed -n 's/.*"revision"[^"]*"\([0-9a-f]\{12\}\).*/\1/p' "$STACK_DIR/wall-shell/build-info.json" | head -n1)"
        fi
    else
        log "WARN: could not unpack $WALL_SITE_TARBALL — the kiosk site keeps serving 404 at /"
    fi
else
    log "NOTICE: no wall kiosk site payload found (looked in /opt/homehub/wall-site,"
    log "  $STACK_DIR/wall-site, /cdrom/deploy-payload/wall-site). The {\$WALL_HOST} site"
    log "  will serve 404 at / while its /api/* proxy works — the documented half-built"
    log "  state on a checkout without OfficeWallNaglight. A wall PANEL pointed at this"
    log "  hub would render nothing, so the A19 gate needs an image built WITH it."
fi

# Stage the coherent private gateway outside Caddy's public document root.
# Installing files does not enable PANEL_ACCESS_ENABLED or its compose overlay.
_gateway_candidates=()
shopt -s nullglob
for cand in /opt/homehub/wall-gateway "$STACK_DIR/wall-gateway" /cdrom/deploy-payload/wall-gateway; do
    for gateway in "$cand"/officewall-gateway-*.tar.gz; do
        _gateway_candidates+=("$gateway")
    done
done
shopt -u nullglob
if [ "${#_gateway_candidates[@]}" -eq 0 ]; then
    rm -rf "$STACK_DIR/panel-access/app"
    log "NOTICE: no private gateway payload found; any stale private gateway was removed"
elif ! bash "$STACK_DIR/panel-access/stage-gateway.sh" \
    "$(command -v python3)" "$STACK_DIR/panel-access/install-gateway.py" \
    "$STACK_DIR/wall-shell/build-info.json" "$STACK_DIR/panel-access/app" \
    "${_gateway_candidates[@]}"; then
    rm -rf "$STACK_DIR/panel-access/app"
    log "WARN: private gateway staging failed unexpectedly and was disabled; core startup continues"
fi

# ── 3e. the kiosk site's RUNTIME CONFIG (config.json) — AFTER the untar ───────
# The shell fetches `./config.json` RELATIVE TO ITS OWN ORIGIN (js/config.js
# loadConfig), and that origin is this hub: Caddy's {$WALL_HOST}:{$WALL_PORT}
# site serves `root * /srv/wall-shell`, bind-mounted from the directory step 3d
# just filled. The panel's Electron host intercepts /media/* and nothing else,
# so a copy on the panel's disk would never be read. It is a HUB artifact.
#
# AFTER step 3d, DELIBERATELY, and this is the whole reason it is not a
# late-command like the other seven site files. `tar -xzf … -C wall-shell/`
# above writes over that directory; today's site tarball ships no config.json,
# so the ordering is benign — but "benign today" is a promise about a private
# sibling repo's future releases, and one that starts shipping a
# config.example.json-shaped config.json would silently overwrite the real
# credentials with placeholders. Copying afterwards makes the ordering correct
# by construction rather than by agreement, and the collision (if it ever
# happens) is reported rather than assumed away.
#
# The Owner's 2026-09-10 ruling makes this a NONSECRET file. The real install
# path validates the exact bytes it atomically installs and refuses access,
# heartbeat or media credentials in either legacy or protected mode. Those
# values originate only in the panel's root-owned wall.env/private host JSON.
#
# THE COLLISION IS DETECTED FROM THE ARCHIVE, NOT FROM THE DESTINATION. This
# block used to ask `[ -f "$STACK_DIR/wall-shell/config.json" ]` AFTER the
# untar, which answers a different question than the one it claimed to: this
# service has no marker guard and no ConditionPath* (homehub-firstboot.service
# is a RemainAfterExit oneshot, which only stops it re-running within ONE boot —
# the unit is WantedBy=multi-user.target and starts again after every reboot,
# and the script is documented as safe to re-run by hand). On the second run the
# config.json sitting there is the one THIS STEP installed on the first run, so
# the test was true every time and the NOTE below cried "the tarball shipped its
# own config.json" on every reboot of every hub, forever, whether or not it ever
# had. A warning that is always on is a warning nobody reads — which is how the
# real collision, the one this exists to catch, would have gone past unnoticed.
# Step 3d now records the answer from `tar -tzf` before extracting.
WALL_SITE_CONFIG="/opt/homehub/site/config.json"
if [ -f "$WALL_SITE_CONFIG" ]; then
    if [ "$WALL_TARBALL_SHIPS_CONFIG" = yes ]; then
        log "NOTE: the site tarball shipped its own config.json — replacing it with the"
        log "  materialised one. If that was a real file rather than a placeholder, the"
        log "  two are now competing: check OfficeWallNaglight's release contents."
    fi
    python3 "$STACK_DIR/panel-access/install-renderer-config.py" \
        --env "$STACK_DIR/.env" --source "$WALL_SITE_CONFIG" \
        --destination "$STACK_DIR/wall-shell/config.json"
    log "kiosk site config installed: $STACK_DIR/wall-shell/config.json (0644, nonsecret; panel secrets stay panel-local)"
elif [ -n "$WALL_SITE_TARBALL" ]; then
    log "NOTICE: the kiosk site is installed but there is no site/config.json in the"
    log "  payload, so the site will 404 on it and the panel runs on js/config.js"
    log "  DEFAULTS for nonsecret presentation settings. Panel secrets load locally"
    log "  on the wall saying so. Expected on a SIM build. On a PRODUCTION hub it means"
    log "  Materialize-Deploy.ps1 -Image homehub has not been re-run since config.json"
    log "  was added, or Build-VentoyStick.ps1's site\\ list does not carry it yet."
fi

# ── 4. bring the stack up ────────────────────────────────────────────────────
# Images were loaded from the payload in step 3 (Q10.9 B+). compose finds each
# pinned tag locally and starts it without a pull; anything NOT baked (or a
# no-payload fallback) is pulled here — which for naglight:local (no registry,
# Q10.2) means it must have been built/staged first.
# ── 4a-pre. THE ONE .env VALUE THAT NOW STOPS CADDY FROM STARTING AT ALL ──────
# Since the switch to dns-01 (2026-08-08), the Caddyfile's global block carries
#     acme_dns cloudflare {$CLOUDFLARE_API_TOKEN}
# and Caddy REFUSES TO ADAPT ITS CONFIG when that value is empty:
#     Error: parsing caddyfile tokens for 'acme_dns': missing API token
# Measured, not guessed — run against the built image before this shipped.
#
# That is a worse failure than the one dns-01 fixes if it is allowed to surface
# as "caddy keeps restarting": no tracker, no Actual, no DNS console, no kiosk
# site, and a container log nobody reads on a headless box. The materialiser
# cannot produce this state (CLOUDFLARE_API_TOKEN is a T3 store key and a missing
# one is a hard build failure), so the only route here is a hand-edited .env —
# which is exactly the case that deserves a sentence rather than a crash loop.
#
# NOT FATAL. The rest of the stack is fine without Caddy and the box stays
# reachable; saying so precisely beats refusing to boot.
if ! grep -qE '^CLOUDFLARE_API_TOKEN=.+' "$STACK_DIR/.env" 2>/dev/null; then
    log "WARN: CLOUDFLARE_API_TOKEN is empty or absent in .env."
    log "  Caddy will FAIL TO START — the Caddyfile uses the dns-01 ACME challenge and"
    log "  the provider needs that token. Every HTTPS site goes with it: the tracker,"
    log "  Actual, the DNS console, the apex and the kiosk site the wall panel displays."
    log "  Fix: put the scoped Zone->DNS->Edit token in .env, then re-run this script."
fi

# ── 4a-pre-2. CREATE THE BIND-MOUNT SOURCES ON THE DATA DRIVES ───────────────
# FOUND 2026-08-08, and it took the whole stack down on a box that had installed
# perfectly:
#
#   Error response from daemon: error while creating mount source path
#   '/srv/library/NonDocs/Media/Movies': chown ...: operation not permitted
#
# Docker creates a missing bind-mount source directory and then CHOWNS it. The
# data drives were then exfat (A23 chose LABEL mounts so the first days of
# service could run on plain flash drives, and those are FAT-family filesystems
# with no ownership at all), so the chown returned EPERM and `docker compose up
# -d` ABORTED — leaving eight containers in `created`, Caddy among them, and
# firstboot dead before it provisioned DNS, Samba or anything else. Every
# downstream failure that run traced back to this one line.
#
# THE FIX IS ORDERING, NOT PERMISSIONS. Docker only chowns a path it had to
# create; a directory that already exists is left exactly alone. Proven on the
# live box: pre-create, re-run `up`, and all fifteen containers start.
#
# WHAT IT STILL BUYS (corrected 2026-12-03, HomeHub WI-072). The library
# volumes provision-mounts.sh mounts are ext4 now, with an owner, setgid group
# and default ACL on each volume root (drive-baseline.conf), so Docker's chown
# would succeed there. Pre-creating still matters: a directory made here
# inherits the root's setgid group and default ACL, where one Docker makes is
# chowned to root:root and loses the group; and a data mount on a filesystem
# without native ownership (fstab uid=/gid= options) still fails Docker's chown
# exactly as above. Not proven on a live ext4 hub: what Docker's chown leaves.
#
# IMMICH'S STORE IS CREATED HERE TOO, AND THAT IS SAFE. Immich (v3.4.1,
# StorageService.onBootstrap) writes its own `.immich` marker into an empty or
# absent folder while its database has no "checked" flag for it, and refuses a
# missing marker only once the flag is set. A reimage starts immich_db empty
# (a named volume on the system disk, which the installer rebuilds), so this
# empty directory is initialised, not refused. The 2026-08 restart loop needed
# a database that survived with an emptied store; refusing that is Immich's
# guard doing its job. Write no marker here: it would defeat that guard.
#
# SOURCED FROM COMPOSE ITSELF rather than a list retyped here. `docker compose
# config` resolves every variable and prints bind mounts in long form, so this
# cannot drift from the file it is protecting — the rule packages.list follows.
# Restricted to the data mounts on purpose: creating an arbitrary missing bind
# source would paper over a genuinely absent Caddyfile or allow-list.
log "ensuring bind-mount sources exist on the data drives (docker cannot chown them into being)…"
_created=0
while read -r _src; do
    case "$_src" in
        /srv/library/*|/mnt/backup-drive/*)
            if [ ! -d "$_src" ]; then
                mkdir -p "$_src" && _created=$((_created + 1))
                log "  created $_src"
            fi ;;
    esac
done <<EOF
$(docker compose config 2>/dev/null | awk '/^ *source: \//{print $2}' | sort -u)
EOF
log "  bind-mount sources checked; $_created created"

# ── 4a-pre-2b. AND THE BACKUP'S OWN PATH SOURCES, WHICH NO BIND MOUNT NAMES ──
# The step above is sourced from `docker compose config`, so it only ever creates
# directories some CONTAINER binds. That is the right rule for its own purpose
# and it leaves a hole: the library tree this box is responsible for is defined
# by BACKUP_SOURCES, not by the compose file, and the two do not agree.
#
# MEASURED 2026-08-09, and it is the whole reason this block exists. Eight of the
# nine path sources existed — Media/Movies (jellyfin binds it), Media/immich
# (immich does), every Private/* tree, Shared, Snapshots. `Media/Music` did NOT,
# because NOTHING CONTAINERISED SERVES MUSIC: the hub exposes it through the
# Samba `Media` share and the wall panel pulls it over CIFS, so no bind mount
# ever names it. One directory, absent on every hub with a fresh library drive,
# and it took the ENTIRE nightly backup down with it (backup.sh has since been
# changed to skip the set rather than abort — but a set that is skipped is a set
# that is not protected, so creating the directory is still the actual fix).
#
# GATED ON THE LIBRARY ACTUALLY BEING MOUNTED. /srv/library is a `nofail` mount:
# if the drive is absent the path still exists as an empty directory on the root
# filesystem, and a `mkdir -p` there would manufacture a plausible-looking
# library on the system disk — masking a missing drive AND giving the backup
# somewhere harmless-looking to write. Refusing to create is the honest answer;
# the unified file-share monitor already reports the missing library mount.
if mountpoint -q /srv/library 2>/dev/null; then
    _made=0
    while read -r _p; do
        [ -n "$_p" ] || continue
        case "$_p" in
            /srv/library/*|/mnt/backup-drive/*)
                if [ ! -d "$_p" ]; then
                    mkdir -p "$_p" && _made=$((_made + 1))
                    log "  created backup path source $_p"
                fi ;;
            *) log "  NOT creating $_p — outside the data drives, so an absent one is a real fault" ;;
        esac
    done <<EOF
$(
    # READ IT THE WAY backup.sh DOES — by sourcing. BACKUP_SOURCES is a
    # multi-line QUOTED value, so every line-oriented tool (grep, sed -n 's///p')
    # sees only its first entry and silently agrees that everything else is fine.
    # That is not hypothetical: the first cut of this block used `grep -oP` and
    # "checked" exactly one of the nine sources. Sourcing hands the parsing to
    # the shell, which is the thing that defined the format.
    # Subshell + a `set -a`-free scope so nothing here leaks into firstboot's
    # own environment.
    if [ -r /etc/homehub-backup/backup.env ]; then
        . /etc/homehub-backup/backup.env 2>/dev/null || true
        printf '%s\n' "${BACKUP_SOURCES:-}" | while IFS= read -r _line; do
            case "$_line" in
                *=path:*) printf '%s\n' "${_line#*=path:}" ;;
            esac
        done
    fi
)
EOF
    log "  backup path sources checked; $_made created"
else
    log "  SKIPPED the backup path sources: /srv/library is NOT a mountpoint."
    log "    Creating them now would build a fake library on the system disk and hide"
    log "    the missing drive. Fix the mount, then re-run this script."
fi

# ── 4a-pre-3. DOES THE KIOSK SITE HAVE AN IDENTITY TO INJECT? ────────────────
# PANEL_USER_SUB empty is a DELIBERATE fail-closed state, not a bug:
# Materialize-Deploy.ps1 blanks the REPLACE_WITH_… placeholder on purpose,
# because NagLight rejects only an EMPTY trusted-identity header — a non-empty
# placeholder would be accepted as a perfectly valid user id and mint a phantom
# identity on an unauthenticated trust path. That reasoning is right.
#
# WHAT IS WRONG IS THE SILENCE. Measured on a live panel 2026-08-08: the kiosk
# site serves `/` and `/config.json` with a 200, the shell loads and paints, and
# then EVERY `/api/*` call returns 403 because Caddy injected an empty
# X-Forwarded-User. The wall shows its frame with no data in it, forever, and
# nothing on the hub, the panel or the wall says why. It also makes the
# highest-value security test in the plan (TC-H-G05, the forged-header strip)
# unreachable — there is no identity to compare a forged one against.
#
# So: fail closed, and SAY SO. Not fatal — a hub with no panel is a legitimate
# configuration, and this is the wrong place to refuse a boot over it.
if grep -qE '^WALL_HOST=.+' "$STACK_DIR/.env" 2>/dev/null \
   && ! grep -qE '^PANEL_USER_SUB=.+' "$STACK_DIR/.env" 2>/dev/null; then
    log "WARN: WALL_HOST is configured but PANEL_USER_SUB is EMPTY."
    log "  The kiosk site will serve the shell and then 403 every /api/* request:"
    log "  Caddy injects X-Forwarded-User from this value, and the tracker refuses"
    log "  an empty identity (correctly — that is what makes 'optional' fail closed)."
    log "  The wall will paint, and show no data, and nothing else will report it."
    log "  Fix: put the Owner's Google 'sub' in config.common.psd1's PANEL_USER_SUB"
    log "  and re-materialise. It cannot be invented here; it is an Owner value."
fi

# ── 4a-pre-4. IS THE ADDRESS COMPOSE PUBLISHES TO ACTUALLY ON THIS BOX YET? ──
# EVERY PUBLISHED PORT IN docker-compose.yml IS BOUND TO ${LAN_IP}, NOT TO
# 0.0.0.0 — that is deliberate (D5: the tier-2 surfaces must be structurally
# unreachable from the WAN, not merely firewalled). The cost of that choice is
# that `docker compose up -d` CANNOT START AT ALL until the address exists:
#
#     failed to bind host port <lan ip>:8096/tcp: cannot assign requested address
#
# and because `up -d` is all-or-nothing, ONE unbindable port leaves the whole
# stack in `created`. Measured 2026-08-08: eight containers stranded, Caddy
# among them, so no DNS, no certificates, no kiosk site — from one missing
# address.
#
# THIS IS NOT A LAB ARTIFACT, though the lab is where it was found. The lab
# installs with the adapter disconnected and reconnects afterwards, so firstboot
# began with no carrier at all. On real hardware the same window exists whenever
# the box finishes booting before DHCP hands out its lease — a slow switch, a
# port coming out of STP learning, an AP that has not finished associating. The
# unit already orders itself After=network-online.target and that is NOT enough:
# systemd-networkd-wait-online TIMES OUT after its deadline and boot proceeds,
# so network-online.target is "reached" with no address on the interface. Seen
# in the same journal: "Timeout occurred while waiting for network connectivity."
#
# So wait for the thing we actually depend on — the ADDRESS, not the target —
# and if it never arrives, say which address was missing. A named failure here
# is worth far more than the opaque docker bind error it replaces, because that
# error names a container (jellyfin) that has nothing to do with the cause.
#
# LAN_IP=0.0.0.0 is a legitimate configuration (the sim/vmtest overlay sets it
# to publish on every interface); there is nothing to wait for in that case.
# \042 is a double quote and \047 a single one, given in octal so this line
# needs no nested quoting of its own — the obvious spelling of it does not
# survive being written inside a command substitution.
__lan_ip="$(sed -n 's/^LAN_IP=//p' "$STACK_DIR/.env" 2>/dev/null | tail -n1 \
            | sed 's/[[:space:]]*#.*$//' | tr -d '\042\047[:space:]')"
# HOW LONG TO WAIT, MEASURED RATHER THAN GUESSED. The first cut of this waited
# 180s and still failed, on a box that was perfectly healthy. From that run's
# own journal:
#
#     21:43:38  boot
#     21:47:12  firstboot starts waiting for the address
#     21:50:13  gives up after 180s
#     21:52:20  eth0: Gained carrier / DHCPv4 address … acquired   (+308s)
#
# DHCP answered in the SAME SECOND as carrier — the wait was never about DHCP
# being slow, it was about the link being physically absent until +308s. In the
# lab that is the offline-install mechanism: the adapter stays disconnected for
# the whole install and is reconnected only once the runner's "VHDX quiet for
# 4 minutes" heuristic fires, which can land several minutes after firstboot has
# already started. 600s covers the observed 308s with room, and is still a sane
# bound on real hardware: a box with no address ten minutes after boot has a
# problem a longer timeout would only hide.
__addr_wait_max=600
if [ -n "$__lan_ip" ] && [ "$__lan_ip" != "0.0.0.0" ]; then
    __waited=0
    while ! ip -4 -o addr show 2>/dev/null | grep -qwF "$__lan_ip"; do
        if [ "$__waited" -ge "$__addr_wait_max" ]; then
            log "FATAL: $__lan_ip is not held by any interface after ${__waited}s."
            log "  Every published port in docker-compose.yml binds to that address, and"
            log "  'docker compose up -d' is all-or-nothing — it would fail with"
            log "  'cannot assign requested address' naming an arbitrary container."
            log "  The box has no LAN address, so this is a DHCP/link problem, not a"
            log "  stack problem. Check:  ip -4 addr ; networkctl status ; the cable."
            exit 1
        fi
        [ "$__waited" -eq 0 ] && log "waiting for $__lan_ip to appear on an interface (compose publishes to it)…"
        # A ten-minute silent wait is indistinguishable from a hang to anyone
        # watching the console, which is the only vantage a box in this state has.
        [ "$__waited" -gt 0 ] && [ $((__waited % 60)) -eq 0 ] \
            && log "  still waiting for $__lan_ip … ${__waited}s of ${__addr_wait_max}s"
        sleep 5
        __waited=$((__waited + 5))
    done
    [ "$__waited" -gt 0 ] && log "  $__lan_ip appeared after ${__waited}s"
fi

# ── 4a-pre-5. GIVE CADDY ITS CERTIFICATES BACK BEFORE IT ASKS FOR NEW ONES ───
# A reimage wipes the named volumes, so caddy starts against an empty caddy_data
# and immediately asks Let's Encrypt for every hostname. LE's duplicate-
# certificate limit is FIVE per exact set of identifiers per 168h, so two or
# three reinstalls in a week exhaust it. MEASURED ON THIS BOX 2026-08-28: one
# reimage spent the week's allowance for all five vhosts, logged 122 rate-limit
# refusals, and the apex certificate did not land until 2h40m after boot.
#
# Restoring the volume FIRST means caddy comes up already holding valid material
# and never calls ACME — the same "before compose up" reasoning as the wall site
# in step 3e, for the same reason: doing it afterwards works, but only after a
# window of visibly broken service.
#
# IT FAILS OPEN, ALWAYS, AND THAT IS THE WHOLE CONTRACT. No drive, no run, no
# archived set, a failed verify, no docker, a volume that already has content —
# every one of them leaves things exactly as they were and lets caddy issue
# normally. This step can only ever SAVE issuances; it must never be able to
# withhold a boot, so it runs in a subshell, reports through a flag file, and
# nothing in it is fatal.
# ONE LINE PER SET, written from inside the fail-open subshell. A subshell cannot
# hand a variable back to its parent, and this step now restores four volumes
# rather than one - so the parent needs a per-set RECORD, not the single boolean
# flag file (/run/homehub-acme-restored) this used to carry. That flag is gone
# with the single-set shape; nothing else ever read it.
__restore_log=/run/homehub-volume-restore.log
# `|| true` ON BOTH rm CALLS. These sit OUTSIDE the fail-open subshell and run
# under `set -e`, so if that path ever exists as a DIRECTORY - a stale mount, a
# name collision - `rm -f` returns nonzero and aborts firstboot before
# `docker compose up -d`. A step whose entire contract is "can only save
# issuances, never withhold a boot" must not have a cleanup that can withhold a
# boot. Adversarial review, 2026-08-28.
rm -f "$__restore_log" || true
# AND IF IT IS STILL THERE, IT IS NOT A FILE. A stale mount or a name collision
# leaves a DIRECTORY at that path; `rm -f` cannot remove one and returns nonzero,
# which the `|| true` above already stops from aborting the boot. What it does
# not stop is every later read and write of $__restore_log doing something other
# than what this step expects. Fall back to a private name rather than reason
# about which of those are harmless. (Adversarial review, 2026-08-29.)
if [ -e "$__restore_log" ] && [ ! -f "$__restore_log" ]; then
    log "  WARNING: $__restore_log exists and is not a regular file - using a temporary one instead"
    __restore_log="$(mktemp /run/homehub-volume-restore.XXXXXX 2>/dev/null)" || __restore_log=""
fi
if [ -z "$__restore_log" ]; then
    log "  no writable result log - SKIPPING the volume restore entirely rather than running it blind"
else
(
    . /etc/homehub-backup/backup.env 2>/dev/null || exit 0
    . "$STACK_DIR/backup/common.sh"  2>/dev/null || exit 0
    [ -n "${BACKUP_TARGET:-}" ] || exit 0
    # THE FSTAB ENTRY CARRIES `nofail` BY DESIGN - a missing USB disk must not
    # hold up local-fs.target - so systemd does not wait for this drive and
    # neither does this unit (After=network-online.target docker.service). A
    # drive that is PRESENT BUT SLOW TO ENUMERATE would therefore read as "no
    # backup drive" and cost the exact issuances this step exists to save.
    # Bounded wait, and only when fstab says this box is meant to have one, so a
    # box with no backup drive is not delayed at all. Same shape as the LAN-IP
    # wait in 4a-pre-4.
    # awk ON FIELD 2, not grep on a pattern: BACKUP_TARGET went into a BRE
    # unescaped, so a path holding `.` could match a DIFFERENT mount (and impose
    # a pointless 60s boot delay), while one holding `[...]` would be read as a
    # character class and match nothing - skipping the wait on exactly the box
    # that needed it. A mount point is a field, so compare it as one.
    # Adversarial review, 2026-08-28.
    # THE TARGET IS NOT ALWAYS A MOUNTPOINT ANY MORE (2026-09-01): it moved to
    # /srv/library/Configs, a FOLDER on the library drive. So the fstab question
    # is asked about the deepest ancestor fstab actually names - the target
    # itself when it is its own mountpoint, as /mnt/backup-drive was, and the
    # drive under it otherwise. Same field-not-regex comparison as before, just
    # applied to every ancestor (fstab_mount_for, backup/common.sh).
    __bmp="$(fstab_mount_for "$BACKUP_TARGET" /etc/fstab)" || __bmp=""
    if [ -n "$__bmp" ]; then
        __bw=0
        while [ "$__bw" -lt 60 ] && ! mountpoint -q "$__bmp"; do
            [ "$__bw" -eq 0 ] && log "  waiting up to 60s for $__bmp (fstab lists it, and nofail means nothing else waits)…"
            sleep 2; __bw=$((__bw + 2))
        done
        if mountpoint -q "$__bmp" && [ "$__bw" -gt 0 ]; then
            log "  $__bmp appeared after ${__bw}s"
        fi
    fi
    # ── C32: MOUNT IT OURSELVES, BECAUSE ON A FRESH INSTALL NOBODY ELSE HAS ──
    #
    # THIS STEP COULD NEVER FIRE ON THE INSTALL IT WAS WRITTEN FOR, and that was
    # measured on 2026-08-29 rather than reasoned about. The fstab entry for the
    # backup drive is written by provision-mounts, which runs LATER IN THIS SAME
    # SCRIPT:
    #
    #     00:03:24  /etc/homehub-samba/library-mounts.fstab installed (late-command)
    #     00:04:52  firstboot starts
    #     ~00:05    THIS STEP runs -> no fstab entry, so the wait above is
    #               skipped entirely and the mountpoint check fails -> exit 0
    #     00:12:46  [provision-mounts] fstab += /mnt/backup-drive
    #     00:12:46  [provision-mounts] mounted /mnt/backup-drive
    #
    # The absence of any "waiting up to 60s" line in that boot's journal is the
    # proof: the wait is gated on fstab naming the mountpoint, and at 00:05 it
    # does not. So a step whose entire purpose is the FRESH install only ever
    # worked on a box that had already been installed once, and C22 - five
    # certificates re-issued, 122 rate-limit refusals, the apex cert landing
    # 2h40m after boot - was never prevented, only survived.
    #
    # THE FIX IS SELF-CONTAINED, and deliberately not a reordering. Moving
    # provision-mounts earlier would drag the library tree creation and the
    # Samba provisioning with it, for one consumer. Instead: read the mount SPEC
    # from the same generated fragment provision-mounts will use - it has been on
    # disk since before this script started - and mount it ourselves, READ-ONLY,
    # for the duration of the restore.
    #
    # READ-ONLY IS NOT DECORATION. This step only ever READS the backup drive,
    # and it runs before anything else on the box has looked at that disk. A
    # bug here that wrote to it would damage the one copy the restore exists to
    # use, so the kernel is told the write cannot happen at all.
    #
    # Everything below stays FAIL-OPEN: any failure leaves things exactly as
    # they were and lets caddy issue normally.
    __src="$BACKUP_TARGET"
    __tmpmnt=""
    # Set BEFORE the first mount attempt so that every later `exit 0` - and
    # there are many - unmounts. A subshell gets its own EXIT trap.
    trap 'if [ -n "${__tmpmnt:-}" ]; then umount "$__tmpmnt" 2>/dev/null || log "  WARN: could not unmount $__tmpmnt"; rmdir "$__tmpmnt" 2>/dev/null || true; fi' EXIT
    if ! backup_target_ready "$BACKUP_TARGET"; then
        __frag=/etc/homehub-samba/library-mounts.fstab
        # WHICH LINE TO MOUNT is the ancestor question again: a folder target
        # needs the DRIVE UNDER IT mounted, not a line naming the folder - there
        # is none, and looking for one is how this step would silently become a
        # no-op on the box it was written for. __fmp is that mountpoint and
        # __frel the rest of the path, appended to the temporary mount below.
        __fmp="$(fstab_mount_for "$BACKUP_TARGET" "$__frag")" || __fmp=""
        __frel="${BACKUP_TARGET#"${__fmp:-$BACKUP_TARGET}"}"
        # Field 1 is the spec (LABEL=PriBackup), field 3 the fstype. `mount`
        # resolves LABEL=/UUID= itself, so nothing here has to know how.
        __spec="$(awk -v t="${__fmp:-}" '$0 !~ /^[[:space:]]*#/ && $2 == t { print $1; exit }' "$__frag" 2>/dev/null || true)"
        __fstype="$(awk -v t="${__fmp:-}" '$0 !~ /^[[:space:]]*#/ && $2 == t { print $3; exit }' "$__frag" 2>/dev/null || true)"
        # AND ONLY WHEN THE DRIVE IS NOT ALREADY MOUNTED. With a FOLDER target
        # the "not ready" branch is also reached on a box whose drive is mounted
        # and simply has no such folder yet - no backup has run since the
        # reimage - and mounting an in-use NTFS volume a second time either
        # fails or spends the whole 60s retry budget doing so, on every boot.
        if [ -n "$__spec" ] && ! mountpoint -q "${__fmp:-/nonexistent}"; then
            __tmpmnt="$(mktemp -d /run/homehub-acme-src.XXXXXX 2>/dev/null)" || __tmpmnt=""
            if [ -n "$__tmpmnt" ]; then
                # RETRY, because this is exactly where a slow USB enclosure
                # bites: on a fresh install nothing has waited for this disk,
                # and `nofail` means nothing ever will. Same 60s budget as the
                # fstab path above, for the same reason.
                __mw=0
                until mount -t "${__fstype:-auto}" -o ro "$__spec" "$__tmpmnt" 2>/dev/null; do
                    if [ "$__mw" -ge 60 ]; then break; fi
                    [ "$__mw" -eq 0 ] && log "  $BACKUP_TARGET is not mounted and fstab does not list it yet (C32) - waiting up to 60s for $__spec…"
                    sleep 2; __mw=$((__mw + 2))
                done
                if mountpoint -q "$__tmpmnt"; then
                    log "  mounted $__spec READ-ONLY at $__tmpmnt for the restore${__mw:+ (after ${__mw}s)}"
                    __src="$__tmpmnt$__frel"
                else
                    rmdir "$__tmpmnt" 2>/dev/null || true
                    __tmpmnt=""
                fi
            fi
        fi
    fi
    # NOT a bare `-d`: the directory exists whether or not the drive is on it, and
    # an unmounted empty dir would read as "no runs archived". backup_target_ready
    # asks both halves - the path exists AND a real data mount carries it rather
    # than the root filesystem - which is the guarantee `mountpoint -q` gave while
    # the target was itself a mountpoint.
    backup_target_ready "$__src" || exit 0

    # ── GENERALISED 2026-08-29: four volumes, not one ────────────────────────
    #
    # This step was written for caddy_data alone, and REIMAGE_PERSISTENCE_PLAN.md
    # said plainly why nothing else was hung off it: "Generalising a step that has
    # never once run would be building on an unproven foundation. Fix it, watch it
    # fire, then generalise it." C32 fixed it and the bench run proved it — 21
    # files, ACME account key and certificates included — so this is the "then".
    #
    # THE LOOP LIVES IN ITS OWN FILE, and that is the whole point. Inline, it
    # could only be tested by reimaging a box; as provision/restore-volumes.sh it
    # takes a mock `docker` on PATH and a temp directory, which is what
    # stack/provision/tests/restore-volumes.test.sh does. A restore path that has
    # never been executed is precisely how C22 happened.
    #
    # ORDERING IS ALREADY RIGHT AND IS WORTH SAYING OUT LOUD: this runs before
    # `docker compose up -d`, which is before provision-technitium and
    # provision-actual. So a restored actual_data (restored only when
    # FINANCE_SERVICE=actual) is in place BEFORE the bootstrap step looks at
    # it — and that step is idempotent, so it finds an already-bootstrapped
    # server and no-ops (C21 stops recurring per reimage).
    # Moving this step later would silently invert that.
    STACK_DIR="$STACK_DIR" bash "$STACK_DIR/provision/restore-volumes.sh" "$__src" "$__restore_log" || true
    # The last command in the subshell must not decide its exit status by
    # accident; the parent reads the LOG, and the subshell is followed by || true.
    true
) || true
fi
if [ -n "${__restore_log:-}" ] && [ -s "$__restore_log" ]; then
    while IFS= read -r __rl; do
        case "$__rl" in
            ok\ caddy*) log "restored caddy_data from the backup drive — caddy starts holding its certificates and will not call ACME" ;;
            ok\ *)      log "restored ${__rl#ok }" ;;
            FAIL\ *)    log "WARN: volume restore FAILED — ${__rl#FAIL }" ;;
            skip\ *)    log "  no restore: ${__rl#skip }" ;;
        esac
    done <"$__restore_log"
else
    log "no volume restore at all (no drive, or the backup drive could not be read)"
fi
if ! grep -q '^ok caddy' "${__restore_log:-/nonexistent}" 2>/dev/null; then
    log "  caddy_data was NOT restored, so caddy will obtain certificates normally."
    log "  since C32 this step also MOUNTS the backup drive itself when fstab does not"
    log "  list it yet, so 'no drive' now means the disk was genuinely not there."
    log "  Let's Encrypt allows 5 per exact identifier set per 168h and a reimage"
    log "  spends one of each, so expect the last hostname to take a while if this"
    log "  box has been reinstalled recently."
fi
rm -f "${__restore_log:-}" 2>/dev/null || true

# ── 4-pre. THE CROSSPLAY RELAY'S TWO UNITS, INSTALLED AND ENABLED ───────────
# REWRITTEN 2026-08-29 (CROSSPLAY_HANDOFF.md §7). What stood here was ~40 lines
# that detected a profile, validated a secret, installed a unit, verified an
# iptables rule and degraded gracefully — security-critical branching in shell,
# under `set -euo pipefail`, in the last place that runs before the household's
# DNS, Caddy, Actual and tracker come up. Four adversarial review rounds each
# found a defect in the previous round's fix, and TWICE that defect would have
# flashed a box with no stack at all. The block whose entire purpose was "never
# take the household's DNS down over a game relay" took the household's DNS down
# over a game relay, twice, in two different ways.
#
# The fix was not a fifth patch. It was moving WHO OWNS THE RELAY'S LIFECYCLE:
#   * docker-compose.yml gives the relay `restart: "no"`, so Docker never starts
#     it, and keeps `profiles: ["gunmaster3"]`, so the bulk `up -d` below never
#     starts it either;
#   * homehub-gunmaster3-relay.service is the only thing that ever passes
#     `--profile gunmaster3`, and it `Requires=` the fence unit — so systemd,
#     not shell branching, both orders the fence first AND propagates its
#     failure;
#   * the enable knob is GAME_RELAY_ENABLED in .env, read by that unit's
#     ExecCondition, where a parse disagreement can only mean "did not start"
#     or "started behind a guaranteed fence" — never "started unfenced".
#
# WHAT IS LEFT HERE IS FILE COPYING, AND IT HAS NO BRANCHES. Every line ends in
# `|| log "WARN: …"`, so NOTHING in this section can take firstboot down before
# `docker compose up -d`. The measured fact that made all of this necessary —
# `internal: true` does NOT stop a container reaching the HOST — lives in
# game-isolation.sh's header, next to the port-by-port measurements.
#
# NOT A COPY ONTO ITSELF: the payload is $STACK_DIR/game-isolation/, the target
# is /etc/systemd/system/. That is the round-2 bug (`install <path> <same path>`
# exits 1, "are the same file") checked rather than assumed.
#
# IDEMPOTENT ON PURPOSE. autoinstall/user-data installs and enables these same
# two units in its late-commands, so the fence exists from the very FIRST boot,
# before dockerd has ever started — which is exactly what the fence unit's
# `Before=docker.service` is for. THE ISO IS AUTHORITATIVE for a flashed box;
# this section is the re-apply that covers a stack payload updated in place, a
# box deployed by copying /opt/homehub/stack without a reflash, and any unit
# file that changed since the ISO was built.
chmod 0755 "$STACK_DIR/game-isolation/game-isolation.sh" 2>/dev/null || log "WARN: could not chmod game-isolation.sh"
chmod 0755 "$STACK_DIR/game-isolation/gunmaster3-relay.sh" 2>/dev/null || log "WARN: could not chmod gunmaster3-relay.sh"
install -m 0644 "$STACK_DIR/game-isolation/homehub-game-isolation.service"   /etc/systemd/system/ 2>/dev/null || log "WARN: could not install homehub-game-isolation.service"
install -m 0644 "$STACK_DIR/game-isolation/homehub-gunmaster3-relay.service" /etc/systemd/system/ 2>/dev/null || log "WARN: could not install homehub-gunmaster3-relay.service"
systemctl daemon-reload 2>/dev/null || log "WARN: systemctl daemon-reload failed"
systemctl enable homehub-game-isolation.service   >/dev/null 2>&1 || log "WARN: could not enable homehub-game-isolation.service - the relay subnet would not be fenced off this host after a reboot"
systemctl enable homehub-gunmaster3-relay.service >/dev/null 2>&1 || log "WARN: could not enable homehub-gunmaster3-relay.service - the relay would not come back after a reboot"
log "game-isolation + relay units installed and enabled"

# ── 4-pre-a2. RUSTDESK: THE SAME TREATMENT, FOR THE SAME REASON (SR-045) ────
# ADDED 2026-09-18, AFTER A REVIEW ASKED WHAT A REIMAGE WOULD CARRY. The answer
# was nothing: the units were installed by hand on the running box and neither
# user-data nor this script mentioned them. A reimaged hub would have come up
# with the stack payload present, the listeners never started, and NO FENCE -
# and it would have looked fine, because `rustdesk` is deliberately absent from
# COMPOSE_PROFILES so the containers simply stay down rather than erroring.
# Silent absence is the worst shape this can take.
#
# This is the third time in one day that work was built, tested and left out of
# the lane (the gateway's env file and the panel audio tree being the others),
# which is why the question "what does a reimage carry" is worth asking of every
# new unit rather than only of the ones that look risky.
#
# THE EXECUTABLE BIT MATTERS HERE. The payload is staged from a Windows checkout
# through a DrvFs mount; the fence script arrives without a reliable mode, and a
# non-executable ExecStart fails the unit, which - because the service unit
# Requires= it - correctly stops the listeners existing at all. Correct, but a
# confusing way to find out.
if [ -d "$STACK_DIR/rustdesk" ]; then
    chmod 0755 "$STACK_DIR/rustdesk/rustdesk-isolation.sh" 2>/dev/null || log "WARN: could not chmod rustdesk-isolation.sh"
    install -m 0644 "$STACK_DIR/rustdesk/homehub-rustdesk-isolation.service" /etc/systemd/system/ 2>/dev/null || log "WARN: could not install homehub-rustdesk-isolation.service"
    install -m 0644 "$STACK_DIR/rustdesk/homehub-rustdesk.service"           /etc/systemd/system/ 2>/dev/null || log "WARN: could not install homehub-rustdesk.service"
    # The listener check (LLR-1137): hbbs can exit while docker still says "Up",
    # and restart: "no" means nothing else brings it back. Same non-executable
    # -mode trap as the fence script above.
    chmod 0755 "$STACK_DIR/rustdesk/rustdesk-check.sh" 2>/dev/null || log "WARN: could not chmod rustdesk-check.sh"
    install -m 0644 "$STACK_DIR/rustdesk/homehub-rustdesk-check.service"     /etc/systemd/system/ 2>/dev/null || log "WARN: could not install homehub-rustdesk-check.service"
    install -m 0644 "$STACK_DIR/rustdesk/homehub-rustdesk-check.timer"       /etc/systemd/system/ 2>/dev/null || log "WARN: could not install homehub-rustdesk-check.timer"
    systemctl daemon-reload 2>/dev/null || log "WARN: systemctl daemon-reload failed"
    # ENABLE THE FENCE UNCONDITIONALLY, THE LISTENERS ONLY IF ALREADY WANTED.
    # A fence with no listeners is harmless - it programs REJECT rules for ports
    # nothing is bound to. Listeners with no fence are the failure this exists to
    # prevent, so the fence is never the thing left disabled.
    systemctl enable homehub-rustdesk-isolation.service >/dev/null 2>&1 || log "WARN: could not enable homehub-rustdesk-isolation.service - the remote-desktop ports would be unfenced after a reboot"

    # READ THE KNOB OUT OF .env, DO NOT EXPECT IT IN THE ENVIRONMENT. This
    # script deliberately does not `source` .env (see the long note above at
    # "DO NOT `source` .env"), and homehub-firstboot.service sets no
    # EnvironmentFile, so a bare "${RUSTDESK_ENABLED:-false}" reads an UNSET
    # SHELL VARIABLE and is false on every run - including a reimage where the
    # emitted .env says true. That is the whole knob quietly doing nothing.
    # Same sed idiom as _env_val below, inlined because that helper is not
    # defined until much later in the file and a function must exist before it
    # is called. \015 rather than \r so a CRLF-saved .env cannot smuggle a
    # carriage return into the comparison.
    _rustdesk_enabled="$(sed -n 's/^RUSTDESK_ENABLED=//p' "$STACK_DIR/.env" 2>/dev/null | head -1 | tr -d '\015' | tr -d '"')"
    if [ "$_rustdesk_enabled" = "true" ]; then
        systemctl enable homehub-rustdesk.service >/dev/null 2>&1 || log "WARN: could not enable homehub-rustdesk.service"
        systemctl enable --now homehub-rustdesk-check.timer >/dev/null 2>&1 || log "WARN: could not enable homehub-rustdesk-check.timer"
        log "rustdesk: fence + listeners + listener check enabled (RUSTDESK_ENABLED=true)"
    else
        # DISABLE, DO NOT MERELY DECLINE TO ENABLE. firstboot re-runs, so a box
        # whose knob was true and is now false would otherwise keep the listener
        # enabled for ever - the knob would appear to turn the service off and
        # would not. Stop it too: `disable` alone leaves a running service up
        # until the next boot, which is exactly the window someone flipping this
        # to false is trying to close.
        # The check goes first and unconditionally: with the knob off it would
        # only log and exit, but a timer for a feature that is off is clutter.
        systemctl disable --now homehub-rustdesk-check.timer >/dev/null 2>&1 || true
        if systemctl is-enabled homehub-rustdesk.service >/dev/null 2>&1; then
            systemctl disable homehub-rustdesk.service >/dev/null 2>&1 || log "WARN: could not disable homehub-rustdesk.service"
            systemctl stop    homehub-rustdesk.service >/dev/null 2>&1 || true
            log "rustdesk: listeners DISABLED and stopped (RUSTDESK_ENABLED='$_rustdesk_enabled')"
        else
            log "rustdesk: fence enabled, listeners left disabled (RUSTDESK_ENABLED='$_rustdesk_enabled')"
        fi
        # The fence stays enabled either way, on purpose: it programs REJECT
        # rules for ports nothing is bound to, which costs nothing.
    fi
else
    log "rustdesk: no payload at $STACK_DIR/rustdesk - skipping (correct for a build without it)"
fi

# ── 4-pre-a2a. RESOLVE FINANCE_SERVICE BEFORE TOUCHING EITHER LEDGER (SR-099) ──
# Read and validate FINANCE_SERVICE against SURE_ENABLED BEFORE 4-pre-a2b (Sure)
# or 4-pre-a2c (Actual) acts, so a refused or conflicting configuration changes
# neither service.
_finance_msgs="$(mktemp 2>/dev/null || echo /tmp/homehub-finance.$$)"
_finance="$(bash "$STACK_DIR/provision/finance-service.sh" choice --env "$STACK_DIR/.env" 2>"$_finance_msgs")" || _finance=refused
while IFS= read -r _l; do if [ -n "$_l" ]; then log "finance: $_l"; fi; done < "$_finance_msgs"
rm -f "$_finance_msgs"

# ── 4-pre-a2b. SURE: ITS OWN UNIT, NEVER COMPOSE_PROFILES (SR-100, LLR-1211) ──
# The household ledger is started by homehub-sure.service and switched by
# SURE_ENABLED. It is NOT a profile in COMPOSE_PROFILES, because the bulk
# `docker compose up -d` below is all-or-nothing and would wait on Sure's
# database and cache before DNS, Samba and the recovery supervisor (the
# 2026-10-18 Sure deploy review; stack/sure/sure-unit.sh carries the long form).
#
# START IS QUEUED, NEVER WAITED FOR. The unit is After=homehub-firstboot.service,
# so a blocking `systemctl start` from in here would wait for this very script to
# finish - the AI CLI's start found the same trap (TC-1259). --no-block hands
# the job to systemd, which runs it the moment firstboot exits.
#
# THE OFF BRANCH STOPS ONLY WHAT THIS UNIT OWNED. A box whose .env predates the
# knob (the live hub on 2026-10-22 carries no SURE_ENABLED line, and Sure runs
# there from its first start, `restart: unless-stopped`) must not lose its
# finance database to an upgrade of this script: with the unit never enabled
# there, nothing is stopped and the log says so. A unit that WAS enabled and is
# now switched off is disabled and stopped, so the knob means what it says.
if [ -f "$STACK_DIR/sure/homehub-sure.service" ]; then
    install -m 0644 "$STACK_DIR/sure/homehub-sure.service" /etc/systemd/system/ 2>/dev/null || log "WARN: could not install homehub-sure.service"
    systemctl daemon-reload 2>/dev/null || log "WARN: systemctl daemon-reload failed"
    # THE KNOB IS READ EXACTLY AS THE UNIT AND THE BAKE READ IT. This script
    # never sources .env, so the value is read out of the file - by the body of
    # scripts/lib/envfile.sh env_file_value, which the bake and the image
    # resolver use and stack/sure/sure-unit.sh copies: whitespace around the key
    # and the `=`, the last assignment, a trailing CR dropped, one pair of
    # surrounding ' or " removed, an unquoted ` # comment` dropped. The RustDesk
    # idiom above (`^KEY=`, double quotes only) read SURE_ENABLED='true' or an
    # indented line as not-true while the unit read it as true, and on an
    # enabled box this branch then disabled and stopped Sure (Sol, W10-sA review
    # F2). TC-1361 runs the three readers on the same lines.
    _sure_env() {
        local v
        [ -f "$STACK_DIR/.env" ] || return 0
        v="$(sed -n "s/^[[:space:]]*$1[[:space:]]*=//p" "$STACK_DIR/.env" 2>/dev/null | tail -n1)"
        v="${v%$'\r'}"
        v="${v#"${v%%[![:space:]]*}"}"
        case "$v" in
            \"*\") v="${v#\"}"; v="${v%\"}" ;;
            \'*\') v="${v#\'}"; v="${v%\'}" ;;
            *) v="${v%%[[:space:]]#*}"
               v="${v%"${v##*[![:space:]]}"}" ;;
        esac
        v="${v//\$\$/\$}"
        printf '%s' "$v"
    }
    _sure_enabled="$(_sure_env SURE_ENABLED)" || _sure_enabled=""
    _sure_profiles="$(_sure_env COMPOSE_PROFILES | tr -d '[:space:]')" || _sure_profiles=""
    case ",$_sure_profiles," in
        *,sure,*) log "WARN: COMPOSE_PROFILES names 'sure'. Remove it: the bulk 'docker compose up -d' now waits on Sure's database and cache, and homehub-sure.service (SURE_ENABLED) is what starts Sure." ;;
    esac
    if [ "${_finance:-unset}" = refused ]; then
        log "WARN: sure: FINANCE_SERVICE was refused (above); homehub-sure.service and any running Sure are left as they are"
    elif [ "$_sure_enabled" = "true" ]; then
        systemctl enable homehub-sure.service >/dev/null 2>&1 || log "WARN: could not enable homehub-sure.service - Sure would not come back after a reboot"
        if systemctl start --no-block homehub-sure.service >/dev/null 2>&1; then
            log "sure: homehub-sure.service enabled and its start queued (SURE_ENABLED=true)"
        else
            log "WARN: could not queue the start of homehub-sure.service; start it by hand: systemctl start homehub-sure"
        fi
    else
        _sure_was_enabled=0
        systemctl is-enabled homehub-sure.service >/dev/null 2>&1 && _sure_was_enabled=1
        _sure_stop_explicit=0
        if [ "$_sure_was_enabled" = 0 ] && { [ "${_finance:-unset}" = actual ] || [ "${_finance:-unset}" = none ]; }; then
            _sure_stop_explicit=1
        fi
        if [ "$_sure_was_enabled" = 1 ] || [ "$_sure_stop_explicit" = 1 ]; then
            _sure_need_stop="$_sure_was_enabled"
            if [ "$_sure_was_enabled" = 1 ]; then
                systemctl disable homehub-sure.service >/dev/null 2>&1 || log "WARN: could not disable homehub-sure.service"
            fi
            # A UNIT THAT IS RUNNING, OR HAS A JOB, IS STOPPED THROUGH SYSTEMD FIRST;
            # THEN, IN EVERY CASE, THE STOP SCRIPT RUNS DIRECTLY.
            #  - Through systemd first: active, activating, reloading, refreshing and
            #    deactivating, and any state with a queued job. `systemctl stop`
            #    cancels a queued start, and a running ExecStart= (`up -d` waiting
            #    on Postgres and Redis to report healthy, up to TimeoutStartSec=)
            #    gets SIGTERM, after which ExecStopPost= stop-after-failure stops
            #    what it had started (SERVICE_RESULT is `signal`, measured on
            #    systemd 255). A direct stop BEFORE that would race the start:
            #    compose stop finishes first, then `up -d` brings all four up under
            #    `restart: unless-stopped`, and the disabled unit's Sure comes back
            #    every boot (Sol, W10-sA review round 2 F1). `is-active --quiet` is
            #    not the test: it is nonzero for `activating`, so the state is read
            #    as text. deploy_stack.py runs firstboot directly, so
            #    After=homehub-firstboot.service does not keep a start out of this
            #    window.
            #  - THE STOP WAITS, BOUNDED. It must have finished before the script
            #    runs, or the script races the start again. It cannot wait on this
            #    script: systemd orders a stop job before a start job whatever the
            #    After=/Before= direction, and measured on systemd 255 a blocking
            #    `systemctl stop` issued from INSIDE the oneshot the start waits on
            #    (After=) cancelled that start in 17 ms. 330 s is TimeoutStopSec=
            #    plus a margin; if it runs out, the stop job carries on in systemd
            #    (its ExecStart= has had SIGTERM), so the script below can only
            #    stop the same containers a second time.
            #  - Then the script, always. Cancelling a start that was WAITING (the
            #    every-boot case: the unit is WantedBy=multi-user.target and
            #    After=homehub-firstboot.service, so its start job waits while this
            #    script runs) runs no ExecStart=, no ExecStop= and no ExecStopPost=
            #    (measured), but docker has meanwhile brought Sure's four back under
            #    `restart: unless-stopped`, as it does on any boot. Stopping only
            #    through systemd left them running, and the now-disabled unit never
            #    took this branch again: Sure ran for good with the knob off (Sol,
            #    W10-sA review round 3 F1). An idle unit (inactive or failed, no
            #    job) gets the script alone, because `systemctl stop` of it runs
            #    nothing - a start that failed half way, from before ExecStopPost=
            #    cleaned up or one whose clean-up failed, leaves Postgres and Redis
            #    up (W10-sA review F1). The script stops each container in 60 s at
            #    most; on an already stopped Sure it returns in seconds.
            #  - An interrupted start leaves the unit failed/signal even after its
            #    clean-up succeeded (SIGTERM is not a clean exit for a oneshot), and
            #    verify-hub.sh then reports the system degraded and the unit FAILED
            #    (TC-H-R01, TC-H-R02) for an off switch that worked. So when the
            #    systemd stop finished, the script succeeded and the unit is failed
            #    with Result `signal` - the cancellation this branch caused - it is
            #    reset-failed. Any other failure, a stop that ran out of time, or a
            #    clean-up that failed stays red (W10-sA review round 3 F2).
            _sure_state="$(systemctl is-active homehub-sure.service 2>/dev/null)" || true
            _sure_job="$(systemctl show -p Job --value homehub-sure.service 2>/dev/null)" || _sure_job=""
            case "$_sure_state" in
                active|activating|reloading|refreshing|deactivating) _sure_busy=1 ;;
                *) case "${_sure_job:-0}" in 0) _sure_busy=0 ;; *) _sure_busy=1 ;; esac ;;
            esac
            if [ "$_sure_busy" = 1 ]; then _sure_need_stop=1; fi
            if [ "$_sure_need_stop" = 0 ]; then
                for _sc in sure-web sure-worker sure-redis sure-postgres; do
                    if [ "$(docker inspect -f '{{.State.Running}}' "$_sc" 2>/dev/null)" = true ]; then
                        _sure_need_stop=1; break
                    fi
                done
            fi
            if [ "$_sure_need_stop" = 1 ]; then
                case "${_sure_job:-0}" in
                    0) _sure_was="it was '${_sure_state:-unknown}' with no job" ;;
                    *) _sure_was="it was '${_sure_state:-unknown}' with job $_sure_job" ;;
                esac
                _sure_sysd=none
                if [ "$_sure_busy" = 1 ]; then
                    if timeout 330 systemctl stop homehub-sure.service >/dev/null 2>&1; then
                        _sure_sysd=stopped
                    else
                        _sure_sysd=unfinished
                        log "WARN: the systemd stop of homehub-sure.service did not finish in 330 s ($_sure_was); its stop job carries on in systemd, and the stop script runs anyway"
                    fi
                fi
                if STACK_DIR="$STACK_DIR" bash "$STACK_DIR/sure/sure-unit.sh" stop; then
                    if [ "$_sure_sysd" = stopped ]; then
                        _sure_after="$(systemctl is-active homehub-sure.service 2>/dev/null)" || true
                        _sure_result="$(systemctl show -p Result --value homehub-sure.service 2>/dev/null)" || _sure_result=""
                        if [ "$_sure_after" = failed ] && [ "$_sure_result" = signal ]; then
                            if systemctl reset-failed homehub-sure.service >/dev/null 2>&1; then
                                log "sure: the interrupted start left homehub-sure.service failed/signal; the clean-up succeeded, so it was reset-failed"
                            else
                                log "WARN: could not reset-failed homehub-sure.service (failed/signal from the cancelled start); verify-hub will report it until a reboot"
                            fi
                        fi
                        log "sure: homehub-sure.service DISABLED; $_sure_was, so it was stopped through systemd and then its stop script ran directly (SURE_ENABLED='$_sure_enabled')"
                    else
                        log "sure: homehub-sure.service DISABLED; $_sure_was, and its stop script ran directly (SURE_ENABLED='$_sure_enabled')"
                    fi
                else
                    log "WARN: homehub-sure.service DISABLED, but its stop script failed ($_sure_was) - check: docker compose --profile sure ps"
                fi
            else
                log "sure: homehub-sure.service left disabled; no Sure container was running (FINANCE_SERVICE='${_finance:-unset}')"
            fi
        else
            log "sure: homehub-sure.service left disabled; no Sure container was touched (SURE_ENABLED='$_sure_enabled')"
        fi
    fi
else
    log "sure: no payload at $STACK_DIR/sure - skipping (correct for a build without it)"
fi

# ── 4-pre-a2c. ONE FINANCE SERVICE: FINANCE_SERVICE=none|sure|actual (SR-099) ──
# The Owner, 2026-12-03: "the configuration should typically be for a single
# finance service (None, Sure, or Actual Budget)". The knob is read by ONE
# reader, stack/provision/finance-service.sh, which the DNS provisioner, the
# health check and the volume restore read too. Sure stays switched by
# SURE_ENABLED in the block above (SR-100); this block owns Actual:
#   actual        `actual` joins the bulk `up` below, its external ledger volume
#                 is created if missing, and 5b bootstraps it;
#   sure | none   `actual` is kept out of the bulk `up`, and a running actual
#                 container is STOPPED (never removed; its volume is external
#                 and nothing here can delete it). `none` also keeps
#                 finance-auditor out: there is no ledger to audit;
#   unset         the .env predates the knob: Actual is left as it is and not
#                 started by this run (a running legacy Actual stays up), and
#                 Sure is whatever SURE_ENABLED says;
#   refused       an unknown value (two services, say) or one that contradicts
#                 SURE_ENABLED: logged, `actual` kept out of this run, and no
#                 running container is stopped. Nothing is guessed.
# Every line WARNs rather than dies: the household stack must still come up.
if [ -f "$STACK_DIR/provision/finance-service.sh" ]; then
    _finance_msgs="$(mktemp 2>/dev/null || echo /tmp/homehub-finance.$$)"
    _finance_profiles="$(bash "$STACK_DIR/provision/finance-service.sh" profiles --env "$STACK_DIR/.env" \
        "${COMPOSE_PROFILES-$(env_value COMPOSE_PROFILES)}" 2>"$_finance_msgs")" && export COMPOSE_PROFILES="$_finance_profiles" \
        || log "WARN: finance: could not adjust COMPOSE_PROFILES; it is used as written"
    while IFS= read -r _l; do
        case "$_l" in ''|refused:*) ;; *) log "finance: $_l" ;; esac
    done < "$_finance_msgs"
    rm -f "$_finance_msgs"
fi
case "${_finance:-unset}" in
    actual)
        _actual_vol="$(bash "$STACK_DIR/provision/finance-service.sh" volume-name --env "$STACK_DIR/.env" --stack-dir "$STACK_DIR")"
        if docker volume inspect "$_actual_vol" >/dev/null 2>&1; then
            log "finance: FINANCE_SERVICE=actual; Actual joins the bring-up on its existing volume $_actual_vol"
        elif docker volume create --label "com.docker.compose.project=${_actual_vol%_actual_data}" \
                --label "com.docker.compose.volume=actual_data" "$_actual_vol" >/dev/null 2>&1; then
            log "finance: FINANCE_SERVICE=actual; created Actual's ledger volume $_actual_vol and Actual joins the bring-up"
        else
            log "WARN: finance: could not create Actual's ledger volume $_actual_vol; the bring-up will fail on it"
        fi
        ;;
    refused)
        log "WARN: finance: FINANCE_SERVICE was refused (above); Actual is left as it is and not started by this run"
        ;;
    unset)
        log "finance: FINANCE_SERVICE is unset (legacy .env); Actual is left as it is and not started by this run"
        ;;
    sure|none)
        if [ "$(docker inspect -f '{{.State.Running}}' actual 2>/dev/null)" = true ]; then
            if docker compose --profile actual stop actual >/dev/null 2>&1; then
                log "finance: FINANCE_SERVICE is '$_finance', so the running Actual was STOPPED (not removed; its volume is kept)"
            else
                log "WARN: finance: FINANCE_SERVICE is '$_finance' but the running Actual could not be stopped - check: docker compose --profile actual ps"
            fi
        else
            log "finance: FINANCE_SERVICE is '$_finance'; Actual does not run"
        fi
        ;;
esac

# ── 4-pre-a3. DNS CONSOLE FENCE (ADMIN_PORTAL_PLAN_2026-09-22 §4.5, D-A5) ──
# Technitium's console (tcp/5380) fenced to loopback and the pinned admin
# network, ABOVE Tailscale's ts-input jump - see dns-console-fence.sh for why
# above, and for the tailscaled source that moves the jump on every start.
# Four units: the boot fence (Before=docker), a hook that re-asserts after every
# tailscaled start, and a 2-minute check timer that re-asserts and alerts.
#
# SAME SHAPE AS THE RUSTDESK BLOCK: file copying, every line WARNs rather than
# dies, and none of it can stop the stack below from coming up. That matters
# twice here: D-A5 says a fence failure must never cost the household its
# resolver, so this block must not be able to stop `docker compose up` either.
#
# RESTART, NOT START, OF THE BOOT UNIT. firstboot re-runs on every boot and after
# a payload update in place; `start` on an active RemainAfterExit unit is a
# no-op, so a changed script or subnet would wait for a reboot. The fence
# converges idempotently, so restarting it is cheap. The hook unit is only
# enabled: it runs when tailscaled next starts.
if [ -d "$STACK_DIR/dns-console" ]; then
    chmod 0755 "$STACK_DIR/dns-console/dns-console-fence.sh" 2>/dev/null || log "WARN: could not chmod dns-console-fence.sh"
    for __u in homehub-dns-console.service homehub-dns-console-tailscaled.service \
               homehub-dns-console-check.service homehub-dns-console-check.timer; do
        install -m 0644 "$STACK_DIR/dns-console/$__u" /etc/systemd/system/ 2>/dev/null || log "WARN: could not install $__u"
    done
    systemctl daemon-reload 2>/dev/null || log "WARN: systemctl daemon-reload failed"
    systemctl enable homehub-dns-console.service homehub-dns-console-tailscaled.service \
                     homehub-dns-console-check.timer >/dev/null 2>&1 \
        || log "WARN: could not enable the dns-console units - tcp/5380 would be unfenced after a reboot"
    systemctl restart homehub-dns-console.service >/dev/null 2>&1 \
        || log "WARN: the DNS-console fence did not assert (journalctl -u homehub-dns-console). Technitium keeps running (D-A5); the check timer retries and alerts"
    systemctl start homehub-dns-console-check.timer >/dev/null 2>&1 || log "WARN: could not start homehub-dns-console-check.timer"
    log "dns-console: fence $(systemctl is-active homehub-dns-console.service 2>/dev/null || true), check timer $(systemctl is-active homehub-dns-console-check.timer 2>/dev/null || true)"
else
    log "dns-console: no payload at $STACK_DIR/dns-console - skipping (correct for a build without it)"
fi

# ── 4-pre-a4. COCKPIT ON LOOPBACK ONLY (ADMIN_PORTAL_PLAN_2026-09-22 D-A3) ──
# A drop-in resets cockpit.socket's ListenStream to 127.0.0.1:9090; reached over
# `ssh -L 9090:127.0.0.1:9090`. stack/cockpit/listen.conf says why the reset line
# is load-bearing and why there is no [::1] listener.
#
# ASKED OF THE INPUT: the drop-in is (re)installed and the socket restarted only
# when the installed copy differs from the payload's, so a routine re-run does
# not bounce a Cockpit session someone has open. Skipped when cockpit is not
# installed (a box built without it, or the lab).
if [ ! -f "$STACK_DIR/cockpit/listen.conf" ]; then
    log "cockpit: no payload at $STACK_DIR/cockpit - skipping the loopback drop-in"
elif systemctl cat cockpit.socket >/dev/null 2>&1; then
    if ! cmp -s "$STACK_DIR/cockpit/listen.conf" /etc/systemd/system/cockpit.socket.d/listen.conf; then
        if mkdir -p /etc/systemd/system/cockpit.socket.d \
           && install -m 0644 "$STACK_DIR/cockpit/listen.conf" /etc/systemd/system/cockpit.socket.d/listen.conf; then
            systemctl daemon-reload 2>/dev/null || log "WARN: systemctl daemon-reload failed"
            systemctl restart cockpit.socket 2>/dev/null || log "WARN: cockpit.socket did not restart - check 'systemctl status cockpit.socket'"
            log "cockpit: loopback-only drop-in installed and socket restarted"
        else
            log "WARN: could not install the cockpit.socket drop-in - Cockpit still answers on every interface"
        fi
    fi
    log "cockpit: listening on $(ss -Htln 'sport = :9090' 2>/dev/null | awk '{printf "%s ", $4}' || true)"
else
    log "cockpit: cockpit.socket not present - skipping the loopback drop-in"
fi

# ── per-unit environment files: each unit gets only its own keys (SR-198) ────
# HomeHub WI-188. The AI CLI, AI-usage, dev-PC wake, sleep and weight units load
# /etc/homehub-env/<unit>.env, never the whole stack .env, so the database
# passwords, the DNS token and the door login stop reaching them and the AI
# tools they start. Rendered HERE ON EVERY BOOT, before any of those units can
# start (systemd reads an EnvironmentFile before ExecStartPre, so a unit cannot
# render its own), and again by homehub-unit-env.path whenever the .env changes.
if [ -f "$STACK_DIR/unit-env/render-unit-env.py" ]; then
    python3 "$STACK_DIR/unit-env/render-unit-env.py" --env-file "$STACK_DIR/.env" 2>&1 | sed 's/^/  /' \
        || log "WARN: could not render /etc/homehub-env - the units that read it will be skipped"
    install -m 0644 "$STACK_DIR/unit-env/homehub-unit-env.service" "$STACK_DIR/unit-env/homehub-unit-env.path" \
        /etc/systemd/system/ 2>/dev/null || log "WARN: could not install homehub-unit-env.path"
    systemctl daemon-reload >/dev/null 2>&1 || true
    systemctl enable --now homehub-unit-env.path >/dev/null 2>&1 \
        || log "WARN: could not enable homehub-unit-env.path - a .env edit reaches the units only at the next boot or setup run"
fi

# ── devpc-wake: install the unit always, ENABLE it only on the knob (SR-044) ──
#
# A SYSTEMD UNIT, NOT A COMPOSE SERVICE. It sends a magic packet, which needs a
# broadcast UDP socket on the host; a bridged container cannot usefully do that.
# There is no `devpc-wake` compose profile and naming one does nothing.
#
# INSTALL ALWAYS, ENABLE CONDITIONALLY, and the split is the point. Until now
# NOTHING installed this unit at all, so the service could not be started even
# to test it - the code was deployed to /opt/homehub/stack/devpc-wake and was
# unreachable from systemd. Installing it unconditionally means the physical
# wake test (S3 and S5, Owner at the keyboard) is one `systemctl start` away,
# while DEVPC_WAKE_ENABLED still governs whether it comes back after a reboot.
#
# WHY IT IS STILL false BY DEFAULT. The magic-packet path through the dev PC's
# Hyper-V external vSwitch is UNVERIFIED and may never work - the driver reports
# every wake filter armed either way, so the arming evidence is not evidence. A
# wake provider that cannot wake makes every cold request wait out the hold cap
# before failing, which is worse than not holding at all.
if [ -d "$STACK_DIR/devpc-wake" ]; then
    install -m 0644 "$STACK_DIR/devpc-wake/homehub-devpc-wake.service" /etc/systemd/system/ 2>/dev/null \
        || log "WARN: could not install homehub-devpc-wake.service"
    systemctl daemon-reload >/dev/null 2>&1 || true

    # \015 rather than \r so a CRLF-saved .env cannot smuggle a carriage return
    # into the comparison - the same guard the rustdesk knob above needed.
    _devpc_wake_enabled="$(sed -n 's/^DEVPC_WAKE_ENABLED=//p' "$STACK_DIR/.env" 2>/dev/null | head -1 | tr -d '\015' | tr -d '"')"
    if [ "$_devpc_wake_enabled" = "true" ]; then
        # REFUSE TO ENABLE A SERVICE THAT CANNOT WAKE ANYTHING. devpc_wake_service.py
        # already exits with that message, but a unit that enables and then
        # crash-loops on RestartSec is a worse way to learn it than a log line
        # here: the journal fills, uptime-kuma goes red, and the cause is three
        # levels down. Checked here so the knob reports its own precondition.
        _devpc_mac="$(sed -n 's/^DEVPC_WAKE_MAC=//p' "$STACK_DIR/.env" 2>/dev/null | head -1 | tr -d '\015' | tr -d '"')"
        _devpc_cmd="$(sed -n 's/^DEVPC_WAKE_COMMAND=//p' "$STACK_DIR/.env" 2>/dev/null | head -1 | tr -d '\015' | tr -d '"')"
        if [ -z "$_devpc_mac" ] && [ -z "$_devpc_cmd" ]; then
            # DISABLE AND STOP, not merely decline to enable. This branch used
            # to only log (found by review): a box previously configured with a
            # MAC, enabled and running, that then had the MAC cleared, would
            # keep the OLD unit enabled and running against the OLD
            # configuration - the knob would appear to have taken effect and
            # would not. Route it through the same path as the false case.
            if systemctl is-enabled homehub-devpc-wake.service >/dev/null 2>&1; then
                systemctl disable homehub-devpc-wake.service >/dev/null 2>&1 || log "WARN: could not disable homehub-devpc-wake.service"
                systemctl stop    homehub-devpc-wake.service >/dev/null 2>&1 || true
                log "devpc-wake: DEVPC_WAKE_ENABLED=true but no actuator configured - previously-enabled unit DISABLED and stopped"
            else
                log "devpc-wake: DEVPC_WAKE_ENABLED=true but neither DEVPC_WAKE_MAC nor DEVPC_WAKE_COMMAND is set - unit INSTALLED but left disabled"
            fi
        else
            systemctl enable --now homehub-devpc-wake.service >/dev/null 2>&1 \
                || log "WARN: could not enable homehub-devpc-wake.service"
            log "devpc-wake: enabled (DEVPC_WAKE_ENABLED=true)"
        fi
    else
        # DISABLE, DO NOT MERELY DECLINE TO ENABLE - firstboot re-runs, and a box
        # whose knob was true and is now false would otherwise keep the service
        # enabled for ever. Same reasoning as the rustdesk listener above.
        if systemctl is-enabled homehub-devpc-wake.service >/dev/null 2>&1; then
            systemctl disable homehub-devpc-wake.service >/dev/null 2>&1 || log "WARN: could not disable homehub-devpc-wake.service"
            systemctl stop    homehub-devpc-wake.service >/dev/null 2>&1 || true
            log "devpc-wake: DISABLED and stopped (DEVPC_WAKE_ENABLED='$_devpc_wake_enabled')"
        else
            log "devpc-wake: unit INSTALLED, left disabled (DEVPC_WAKE_ENABLED='$_devpc_wake_enabled') - start it by hand for the S3/S5 wake test"
        fi
    fi
else
    log "devpc-wake: no payload at $STACK_DIR/devpc-wake - skipping (correct for a build without it)"
fi

# ── litellm: the fence is enabled ALWAYS, the lane only on the knob (SR-047) ──
#
# THE FENCE AND THE LANE ARE ENABLED DIFFERENTLY, AND THE ASYMMETRY IS THE
# POINT - the same shape the rustdesk pair uses. A fence with no container is
# harmless: it programs REJECT rules for a source address nothing is using. A
# container with no fence is a proxy with 32 provider pass-through routes and
# unrestricted outbound networking, which is the exact state an adversarial
# review found and this whole arrangement exists to prevent.
#
# So homehub-llm-isolation.service is enabled unconditionally, and
# homehub-litellm.service - which Requires= it - is enabled only when the lane
# is wanted. There is deliberately no `litellm` entry in COMPOSE_PROFILES: the
# bulk `docker compose up -d` below would otherwise start the container before
# this fence had ever run.
if [ -d "$STACK_DIR/llm-isolation" ]; then
    chmod 0755 "$STACK_DIR/llm-isolation/llm-isolation.sh" 2>/dev/null || log "WARN: could not chmod llm-isolation.sh"
    install -m 0644 "$STACK_DIR/llm-isolation/homehub-llm-isolation.service" /etc/systemd/system/ 2>/dev/null \
        || log "WARN: could not install homehub-llm-isolation.service"
    install -m 0644 "$STACK_DIR/llm-isolation/homehub-litellm.service" /etc/systemd/system/ 2>/dev/null \
        || log "WARN: could not install homehub-litellm.service"
    systemctl daemon-reload >/dev/null 2>&1 || true

    # `--now`, NOT BARE `enable`. `enable` only arranges for the next boot, and
    # firstboot's bulk `docker compose up -d` happens LATER IN THIS SAME BOOT.
    # A fence that is merely enabled has not programmed a single rule yet, so
    # anything that started the lane before the next reboot would start it
    # unfenced. Raised in review alongside the contradictory COMPOSE_PROFILES
    # instruction, which was the path that would have done exactly that.
    systemctl enable --now homehub-llm-isolation.service >/dev/null 2>&1 \
        || log "WARN: could not enable+start homehub-llm-isolation.service - the private LLM lane would be unfenced"

    _litellm_enabled="$(sed -n 's/^LITELLM_ENABLED=//p' "$STACK_DIR/.env" 2>/dev/null | head -1 | tr -d '\015' | tr -d '"')"
    if [ "$_litellm_enabled" = "true" ]; then
        # STARTED IN THIS BOOT, NOT MERELY ENABLED - which it was not, and a
        # review round caught it. `enable` alone arms the unit for the NEXT
        # boot and starts nothing in this one - and nothing else in this
        # boot will start the lane either, because the `litellm` profile is
        # deliberately absent from COMPOSE_PROFILES so the bulk
        # `docker compose up -d` cannot reach it, and firstboot does not
        # reboot. So a freshly provisioned box with LITELLM_ENABLED=true sat
        # with no lane at all while this line logged that it was enabled.
        # Starting it here is safe in the strong sense: the unit Requires= the
        # fence, so if the fence is not up the lane does not start.
        #
        # `--no-block`, NOT `enable --now`, and that is this file's own rule
        # rather than a preference - see the crossplay relay's banner near the
        # end. A BLOCKING `systemctl start` from inside homehub-firstboot.service
        # is the 18-minute boot deadlock this project paid for on 2026-08-27.
        # This unit is not currently ordered `After=homehub-firstboot.service`,
        # so a blocking start would happen to work today - which is exactly the
        # kind of "correct alone" that wedged the boot last time, because adding
        # that ordering later is a one-line change nobody would connect to this.
        # `--no-block` enqueues the job and is safe under either ordering.
        systemctl enable homehub-litellm.service >/dev/null 2>&1 \
            || log "WARN: could not enable homehub-litellm.service"
        if systemctl start --no-block homehub-litellm.service >/dev/null 2>&1; then
            log "litellm: fence up, private lane start QUEUED (--no-block, LITELLM_ENABLED=true)"
            log "  check it afterwards with: systemctl is-active homehub-litellm.service"
        else
            log "WARN: could not queue homehub-litellm.service - the lane will come up on the next boot"
        fi
    else
        # DISABLE, DO NOT MERELY DECLINE TO ENABLE - firstboot re-runs.
        if systemctl is-enabled homehub-litellm.service >/dev/null 2>&1; then
            systemctl disable homehub-litellm.service >/dev/null 2>&1 || log "WARN: could not disable homehub-litellm.service"
            systemctl stop    homehub-litellm.service >/dev/null 2>&1 || true
            log "litellm: private lane DISABLED and stopped (LITELLM_ENABLED='$_litellm_enabled')"
        else
            log "litellm: fence enabled, private lane left disabled (LITELLM_ENABLED='$_litellm_enabled')"
        fi
    fi
else
    log "litellm: no payload at $STACK_DIR/llm-isolation - skipping (correct for a build without it)"
fi

# ── 4-pre-b. DISARM A LEGACY RELAY CONTAINER, AND VERIFY THE DISARM ─────────
# THE ONE THING THE LIFECYCLE REFRESH DOES NOT FIX BY ITSELF (found by codex
# gpt-5.6-sol, round 6). A box that ran the OLD shape has a `gunmaster3-relay`
# container created with `restart: unless-stopped`, and NOTHING below touches
# it: the bulk `docker compose up -d` skips the relay because its profile is
# inactive, so compose neither recreates nor removes the container it does not
# consider part of this invocation. The container just sits there, armed.
#
# WHY THAT IS A SECURITY PROBLEM AND NOT UNTIDINESS. If the relay unit then
# skips cleanly (GAME_RELAY_ENABLED=false) or fails its precheck, systemd has
# correctly decided the relay must not run — and DOCKER restarts it anyway at
# the next boot, because `unless-stopped` is a property of the container, not of
# the compose file. The result is a public, unauthenticated relay started
# outside homehub-gunmaster3-relay.service: outside the `Requires=` that
# guarantees the fence, and outside the ExecStartPost that verifies it. Exactly
# the state the refresh exists to make unreachable, reached from the past.
#
# `docker update --restart=no` rewrites the policy on the EXISTING container -
# no recreate, no image, no compose - and is the only way to disarm one without
# removing it. The stop is separate because `update` changes what happens at the
# NEXT boot and nothing about now.
#
# VERIFY THE ARTIFACT, NOT THE EXIT CODE (house rule). Both commands can return
# 0 against a container that is then still armed or still running, and the whole
# point of this block is a claim about the next boot.
#
# STILL NON-FATAL, like everything else in this section. A failure here is loud,
# names the exact two commands to run by hand, and does not stop the household's
# DNS, Caddy, Actual and tracker from starting ten lines below.
__gm3_rp="$(docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' gunmaster3-relay 2>/dev/null || true)"
if [ -n "$__gm3_rp" ] && [ "$__gm3_rp" != no ]; then
    log "MIGRATION: a legacy gunmaster3-relay container is armed with restart='$__gm3_rp'"
    log "  docker - not systemd - would start it at the next boot, outside the fence check"
    docker update --restart=no gunmaster3-relay >/dev/null 2>&1 || log "  WARN: 'docker update --restart=no gunmaster3-relay' failed"
    docker stop gunmaster3-relay >/dev/null 2>&1 || log "  WARN: 'docker stop gunmaster3-relay' failed"
    __gm3_rp2="$(docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' gunmaster3-relay 2>/dev/null || true)"
    __gm3_run2="$(docker inspect -f '{{.State.Running}}' gunmaster3-relay 2>/dev/null || true)"
    if [ "$__gm3_rp2" = no ] && [ "$__gm3_run2" != true ]; then
        log "  disarmed and stopped - the relay unit owns this container's lifecycle now"
    else
        log "  WARN: COULD NOT DISARM the legacy relay container (restart='${__gm3_rp2:-?}', running='${__gm3_run2:-?}')."
        log "  Docker may start a PUBLIC, UNAUTHENTICATED relay at the next boot, outside"
        log "  homehub-gunmaster3-relay.service and therefore outside its fence check. Run:"
        log "    docker update --restart=no gunmaster3-relay && docker stop gunmaster3-relay"
        log "  then confirm:  docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' gunmaster3-relay"
    fi
fi

log "docker compose up -d…"
# The up's status is CAPTURED, not left to `set -e`: a partial failure (one
# service's pull or health check) has still started the others, quarantined
# ones included, so the enforcement below must run either way. The failure is
# then propagated exactly as `set -e` would have (end of 4a-quarantine).
_compose_rc=0
docker compose up -d || _compose_rc=$?

# ── 4a-quarantine. A QUARANTINED SERVICE STAYS DOWN ACROSS A REBOOT (LLR-1016)
# The recovery supervisor (6g) quarantines a service it had to kill twice in an
# hour: `docker update --restart=no` + `docker stop`. That holds against dockerd,
# but NOT against the line above - `compose up -d` starts every stopped service
# whatever its restart policy - so on every boot the hog came back and ran while
# `homehub-recovery status` still called it quarantined. Stop it again HERE,
# immediately after the up, from the quarantine file alone (the supervisor may be
# off). The Owner's way out is unchanged: `homehub-recovery release <service>`.
# Called through python3 by path: the /usr/local/sbin symlink is made in 6g, and
# ISO9660 drops the exec bit. Never fatal; a failure is named.
#
# WHY QUARANTINED SERVICES ARE NOT SIMPLY LEFT OUT OF THE `up`: the stack is
# started as a bare `up -d`, whose service set is whatever the active profiles
# and .env make it. An explicit list would have to re-derive that set (and stay
# in step with every future profile), and it still would not hold: a service
# that `depends_on` the quarantined one makes compose start it anyway. Stopping
# it straight after is one place with no such coupling; the cost is the few
# seconds it runs, recorded in stack/recovery/README.md.
if [ -f /var/lib/homehub-recovery/quarantine.json ] && [ -f "$STACK_DIR/recovery/homehub-recovery" ]; then
    python3 "$STACK_DIR/recovery/homehub-recovery" enforce-quarantine 2>&1 | sed 's/^/  /' \
        || log "WARN: a quarantined service could not be kept stopped - see the lines above"
fi
_deferred_rc=0
if [ "$_compose_rc" -ne 0 ]; then
    if [ -s "$IMAGE_LOAD_STATE" ]; then
        # The only deferral: a baked image failed verification in step 3 and its
        # tag was removed, so the up could not have succeeded. Everything after
        # this point does not depend on that image; stopping here would skip the
        # recovery supervisor and DNS on every boot until the image is fixed.
        log "ERROR: 'docker compose up -d' exited $_compose_rc, and step 3 removed image(s) that failed verification:"
        sed 's/^/[firstboot]   /' "$IMAGE_LOAD_STATE"
        log "  Continuing so the rest of the box is provisioned; exiting $_compose_rc at step 7."
        _deferred_rc="$_compose_rc"
    else
        log "FATAL: 'docker compose up -d' exited $_compose_rc (quarantine was still enforced)"
        exit "$_compose_rc"
    fi
fi

# ── 4a-post. DID THEY ACTUALLY STAY UP? ──────────────────────────────────────
# `docker compose up -d` returns 0 once containers are STARTED. A container that
# starts and then dies on its own configuration exits 0 here and restart-loops
# quietly afterwards — which is exactly what a bad ACME provider token did on
# 2026-08-08: Caddy refused its own config, `up` reported success, and the box
# came up with every web surface dead and nothing in firstboot's log about it.
#
# So: give them a moment to fall over, then name any that did. This catches the
# whole class — a bad token, a missing bind source, an image that will not run on
# this kernel — rather than the one instance that prompted it.
#
# NOT FATAL, deliberately. The box is reachable, the data is mounted, and the
# rest of provisioning is still worth doing; a named WARN in the journal and a
# non-zero unit at the end serve better than refusing to finish.
sleep 15
_notrunning=""
for _c in $(docker compose ps --services 2>/dev/null); do
    _st="$(docker inspect -f '{{.State.Status}}' "$_c" 2>/dev/null || echo missing)"
    case "$_st" in
        running|exited) ;;   # exited is correct for one-shot services
        *) _notrunning="$_notrunning $_c($_st)" ;;
    esac
done
if [ -n "$_notrunning" ]; then
    log "WARN: container(s) did not reach a running state:$_notrunning"
    log "  'docker compose up -d' returned success — it reports STARTED, not STAYED UP."
    log "  A container that rejects its own configuration looks exactly like this."
    log "  Read:  docker logs <name> --tail 30"
else
    log "every compose service reached a running state"
fi

# Install after Docker LV work. The queued start waits for firstboot to finish,
# so it cannot get ahead of mounts or restored configs. Keep the enabled unit
# wanted at boot even when the drive is temporarily absent.
if install -m 0644 "$STACK_DIR/media-arr/homehub-media-arr.service" /etc/systemd/system/; then
    systemctl daemon-reload || log "WARN: could not reload homehub-media-arr.service"
    if [ "$_media_arr_enabled" = true ]; then
        systemctl enable homehub-media-arr.service || \
            log "WARN: could not enable homehub-media-arr.service"
        if mountpoint -q /srv/media; then
            systemctl start --no-block homehub-media-arr.service || \
                log "WARN: could not queue homehub-media-arr.service"
        fi
    else
        systemctl disable --now homehub-media-arr.service || \
            log "WARN: could not disable and stop homehub-media-arr.service"
    fi
else
    log "WARN: could not install homehub-media-arr.service"
fi

# Install bounded Frigate NVR trial unit after Docker LV work, keeping it
# enabled whenever FRIGATE_ENABLED=true even if /srv/media is detached.
if install -m 0644 "$STACK_DIR/frigate/homehub-frigate.service" /etc/systemd/system/; then
    systemctl daemon-reload || log "WARN: could not reload homehub-frigate.service"
    if [ "$_frigate_enabled" = true ]; then
        systemctl enable homehub-frigate.service || \
            log "WARN: could not enable homehub-frigate.service"
        if mountpoint -q /srv/media; then
            systemctl start --no-block homehub-frigate.service || \
                log "WARN: could not queue homehub-frigate.service"
        fi
    else
        systemctl disable --now homehub-frigate.service || \
            log "WARN: could not disable and stop homehub-frigate.service"
    fi
else
    log "WARN: could not install homehub-frigate.service"
fi

# ── 4a-relay. START THE CROSSPLAY RELAY, WHICH THE LOOP ABOVE DID NOT JUDGE ──
# WHY THE LOOP ABOVE SAYS NOTHING ABOUT IT, stated precisely because the first
# version of this comment got it wrong. `docker compose ps --services` DOES list
# a profiled service once its container is running (and with `-a`, once the
# container merely exists) — measured on Compose v5.3. What is true here is
# narrower and is about TIMING, not profiles: at this point in firstboot nothing
# has started the relay yet, because the only thing that ever does is its unit,
# three lines below. So there is no container for `ps` to have found, the loop
# correctly reported on everything that existed, and the relay needs its own
# line. Its state is a systemd question now, not a docker one.
#
# --no-block IS LOAD-BEARING, AND LEAVING IT OUT DEADLOCKS THE BOOT. This script
# runs INSIDE homehub-firstboot.service, and the unit it is starting is ordered
# `After=homehub-firstboot.service` (so that on boot 1 the relay does not race
# the image load and the caddy it needs). A BLOCKING `systemctl start` therefore
# waits for a unit that cannot begin until this script's own service finishes —
# and it never will, because it is waiting here. This project has already paid
# for that exact deadlock once: 2026-08-27, setup-remote-ui.sh, firstboot stuck
# `activating` for 18 MINUTES with `multi-user.target start waiting`, no session,
# no IceDrive. Two fixes that were each correct alone wedged the whole boot.
# --no-block ENQUEUES the job and returns; systemd runs it the moment firstboot
# completes, so the ordering guarantee is kept and the deadlock cannot happen.
#
# WHICH MEANS THIS CANNOT REPORT THE RELAY'S FINAL STATE, and must not pretend
# to: the job has not run yet. Log the fence (known now) and name the command
# that answers the relay question afterwards.
#
# NON-FATAL, and this is the whole blast-radius change. The relay is the one
# unsafe component on this box; every other thing in this file has already come
# up by now. A relay that will not start leaves DNS, Caddy, Actual and the
# tracker exactly as they are, says so in the journal, and waits for someone.
# GAME_RELAY_ENABLED=false makes this a clean no-op: the unit's ExecCondition
# reports "condition not met", which systemd records as a skip, not a failure.
if systemctl start --no-block homehub-gunmaster3-relay.service >/dev/null 2>&1; then
    log "crossplay relay: start QUEUED (--no-block); systemd runs it the moment firstboot finishes"
    log "  it cannot run sooner - the unit is ordered After=homehub-firstboot.service"
    log "  check it afterwards with: systemctl is-active homehub-gunmaster3-relay.service"
    log "  (GAME_RELAY_ENABLED=false makes that 'inactive' with a condition-not-met skip, which is correct)"
else
    log "WARN: could not queue the relay unit start - systemctl status homehub-gunmaster3-relay"
    log "  the rest of the stack is unaffected; this box simply has no crossplay relay"
fi
# `systemctl is-active` PRINTS ITS ANSWER AND EXITS NON-ZERO for anything but
# active, so `|| echo unknown` appended a SECOND word on a second line to every
# inactive answer. `|| true` keeps the printed answer and swallows the status.
log "crossplay fence unit: $(systemctl is-active homehub-game-isolation.service 2>/dev/null || true)"

# ── 4b. CAN CADDY ACTUALLY READ THE NONSECRET KIOSK CONFIG? ──────────────────
# The validation/install helper writes 0644, but assert the real container read:
# a healthy Caddy admin endpoint does not prove its bind-mounted site is usable.
KIOSK_CONFIG_UNREADABLE=0
if [ -f "$WALL_SITE_CONFIG" ]; then
    for _i in $(seq 1 30); do
        [ "$(docker inspect -f '{{.State.Running}}' caddy 2>/dev/null || true)" = "true" ] && break
        sleep 2
    done
    if docker exec caddy sh -c 'head -c 1 /srv/wall-shell/config.json > /dev/null 2>&1'; then
        log "kiosk config readable INSIDE the caddy container ($(docker exec caddy id -u 2>/dev/null || echo '?') = the uid it serves as)"
    else
        KIOSK_CONFIG_UNREADABLE=1
        log "ERROR: caddy CANNOT read /srv/wall-shell/config.json."
        log "  The nonsecret file is installed 0644 and the container runs as uid"
        log "  $(docker exec caddy id -u 2>/dev/null || echo '?'). Inspect its bind mount and permissions."
    fi
fi

# ── 5. Technitium zero-touch provisioning ────────────────────────────────────
log "waiting for Technitium API on :5380…"
for i in $(seq 1 60); do
    if curl -fsS -o /dev/null http://127.0.0.1:5380/ 2>/dev/null; then break; fi
    sleep 2
done
log "provisioning Technitium (zone + split-horizon + forwarders + blocklists)…"
bash "$STACK_DIR/provision/provision-technitium.sh" --env "$STACK_DIR/.env"

# ── 5b. Actual zero-touch bootstrap (A9d), ONLY WHEN ACTUAL IS CHOSEN ────────
# Sets the minted server password on the un-bootstrapped Actual so no UI step
# stands between first boot and a working Finance-Auditor. Idempotent: an
# already-bootstrapped server is a logged no-op. Run only for
# FINANCE_SERVICE=actual (4-pre-a2c): no other choice runs Actual at all.
if [ "${_finance:-}" = actual ]; then
    log "bootstrapping Actual (server password from FINANCE_ACTUAL_PASSWORD)…"
    bash "$STACK_DIR/provision/provision-actual.sh" --env "$STACK_DIR/.env"
else
    log "Actual bootstrap skipped: FINANCE_SERVICE is '${_finance:-unset}', not actual"
fi

# ── 5c. The Samba file server (A14 + A13) ────────────────────────────────────
# ORDER IS LOAD-BEARING:
#   mounts  -> the library must be a real mountpoint before anything exports a
#              path inside it, or Samba serves an empty dir on the eMMC and
#              silently accepts writes to the system disk. MOVED UP to step 3b:
#              docker bind mounts need the same guarantee and compose runs in
#              step 4, so mounting here was already too late for them.
#   samba   -> assembles smb.conf (tracked [global] + generated share stanzas)
#              and starts smbd. Creates the Samba databases smbpasswd needs.
#   users   -> one identity per storage-map §2 entry, each with its OWN
#              password, which is what makes §3's per-share ACLs real.
# All three are no-ops when their site files were not shipped (sim/vmtest).
# The mount guard must exist BEFORE the shares reference it: every share
# stanza names it as `root preexec`, and a missing guard would make Samba
# refuse every connection (preexec close = yes treats "cannot run" as failure).
install -m 0755 "$STACK_DIR/samba/library-guard.sh" /usr/local/sbin/homehub-library-guard
install -m 0755 "$STACK_DIR/samba/retire-legacy-backup-health.sh" /usr/local/sbin/homehub-retire-legacy-backup-health
# SR-018 upgrade migration: deleting a tracked unit does not remove its already
# installed copy. Stop and remove it before the shared guard changes meaning.
/usr/local/sbin/homehub-retire-legacy-backup-health || \
    log "WARN: could not fully retire the legacy backup-drive health units"
install -m 0644 "$STACK_DIR/samba/homehub-library-health.service" /etc/systemd/system/homehub-library-health.service
install -m 0644 "$STACK_DIR/samba/homehub-library-health.timer"   /etc/systemd/system/homehub-library-health.timer
# A23: the serials the guard asserts. Carried on the USB as site/, copied to
# /etc/homehub-samba/ beside the fstab fragment it pairs with. Absent = the
# guard still reports, it just cannot distinguish a stand-in from the real disk
# and names that gap in the check note.
if [ -f /etc/homehub-samba/drive-identity.conf ]; then
    log "drive identity assertions present — health checks will flag stand-in drives"
else
    log "no /etc/homehub-samba/drive-identity.conf — health checks report presence only (a stand-in drive will read as healthy)"
fi

# ── the tracker's own definitions, watched from OUTSIDE the tracker ──────────
# The third guard, added 2026-08-29 after /api/today was measured returning
# {"items":null} while the panel rendered GREEN with score 0. A tracker with no
# items is green because there is nothing to be late for, and on a wall that is
# indistinguishable from a tracker where everything is fine.
#
# It cannot be an item in the tracker, because the alarm would be deleted by the
# same `rm` as everything else. So it reads the definition FILES off the docker
# volume — which also means a stopped tracker is still assessable — and leaves a
# verdict in /var/lib/homehub/tracker-defs.state for verify-hub.sh.
install -d -m 0755 /var/lib/homehub
install -m 0755 "$STACK_DIR/tracker/tracker-defs-guard.sh" /usr/local/sbin/homehub-tracker-defs-guard
install -m 0644 "$STACK_DIR/tracker/homehub-tracker-defs-health.service" /etc/systemd/system/homehub-tracker-defs-health.service
install -m 0644 "$STACK_DIR/tracker/homehub-tracker-defs-health.timer"   /etc/systemd/system/homehub-tracker-defs-health.timer
install -m 0755 "$STACK_DIR/tracker/frame-freshness.sh" /usr/local/sbin/homehub-frame-freshness
install -m 0644 "$STACK_DIR/tracker/homehub-frame-freshness.service" /etc/systemd/system/homehub-frame-freshness.service
install -m 0644 "$STACK_DIR/tracker/homehub-frame-freshness.timer"   /etc/systemd/system/homehub-frame-freshness.timer

# -- fail2ban for the password-guarded Caddy sites (the Owner, 2026-08-29) ------
#
# Since the admin portal (2026-09-25) the password-guarded surface is the admin
# sign-in at admin.<domain> - one login for every *.admin.<domain> site - and a
# wrong password there is the 401 this jail bans on. Three layers sit in front
# of it, and this is the third:
#
#   1. the Caddyfile remote_ip gate  - takes it off the internet entirely
#   2. the caddy-ratelimit plugin    - 120 requests/min/IP, blunts speed
#   3. this                          - bans persistence, at the FIREWALL
#
# FAIL-OPEN, like every other optional step in this file: no fail2ban binary, no
# config directory, or a failed reload leaves the box exactly as it would have
# been. The two layers above do not depend on it.
#
# THE @LAN_IP@ SUBSTITUTION is why this is not a plain `install`. The jail must
# never ban the box itself, and MiniPC-Deployer carries no site addresses - so
# the template ships a token and the address comes from .env at install time.
if command -v fail2ban-server >/dev/null 2>&1 && [ -d "$STACK_DIR/caddy/fail2ban" ]; then
    install -d -m 0755 /var/log/caddy
    install -m 0644 "$STACK_DIR/caddy/fail2ban/caddy-guarded.filter.conf" \
        /etc/fail2ban/filter.d/caddy-guarded.conf
    # Raises dbpurgeage from the shipped 1d. Without it bantime.increment resets
    # its count every day and the escalating ban is a flat one-hour ban wearing a
    # feature's name.
    install -m 0644 "$STACK_DIR/caddy/fail2ban/fail2ban.local" /etc/fail2ban/fail2ban.local
    _f2b_lan="$(sed -n 's/^LAN_IP=//p' "$STACK_DIR/.env" | tail -n1 | tr -d "\"'")"
    if [ -n "$_f2b_lan" ]; then
        sed "s|@LAN_IP@|$_f2b_lan|" "$STACK_DIR/caddy/fail2ban/caddy-guarded.jail.local" \
            > /etc/fail2ban/jail.d/caddy-guarded.local
        chmod 0644 /etc/fail2ban/jail.d/caddy-guarded.local
        systemctl enable --now fail2ban >/dev/null 2>&1 || true
        if systemctl reload-or-restart fail2ban >/dev/null 2>&1; then
            log "  fail2ban: caddy-guarded jail installed (bans in DOCKER-USER, not INPUT)"
        else
            log "  WARNING: fail2ban would not reload - the caddy-guarded jail is NOT active"
        fi
    else
        log "  WARNING: LAN_IP is empty in .env - the caddy-guarded jail was NOT installed,"
        log "    because a jail that cannot exempt this box could ban it out of its own stack."
    fi
else
    log "  fail2ban not installed - the caddy-guarded jail is skipped (the remote_ip gate"
    log "    and the rate limiter are unaffected; both live in the Caddyfile)."
fi

# ── the A19 GATE's feed configuration, and only ever a gate's ────────────────
# Both drive lanes take their feed settings from backup.env. A production hub
# gets that file from the household materialiser (late-command 4b); a SIM hub
# gets none, so on 2026-08-04's gate the file-share monitor logged "journal only"
# unset — journal only" and the backup lane exited before it checked. Correct
# for an unprovisioned box, and it made A19's whole assertion unreachable.
#
# `sim-gate/` is GENERATED by vmtest's lab builder and is not a tracked path, so
# a production payload cannot contain one. It is still refused explicitly if a
# real backup.env is already installed — a sim fixture must never overwrite a
# household's own configuration, whatever route put it here.
SIM_GATE_BACKUP_ENV="$(dirname "$STACK_DIR")/sim-gate/backup.env"
if [ -f "$SIM_GATE_BACKUP_ENV" ]; then
    if [ -f /etc/homehub-backup/backup.env ]; then
        log "ERROR: this payload carries a SIM GATE backup.env AND this box already has a real"
        log "  one at /etc/homehub-backup/backup.env. Refusing to overwrite it. A gate fixture"
        log "  on a provisioned hub would repoint its drive reports at a test identity."
    else
        install -d -m 0755 /etc/homehub-backup
        install -m 0600 -o root -g root "$SIM_GATE_BACKUP_ENV" /etc/homehub-backup/backup.env
        log "SIM GATE: installed a test backup.env so the unified file-share health item REPORTS"
        log "  instead of logging 'journal only'. THIS IS A GATE FIXTURE, not household config."
    fi
fi

systemctl daemon-reload

if [ -f /etc/homehub-samba/smb.conf.fragment ]; then
    log "bringing up the Samba file server…"
    if bash "$STACK_DIR/provision/provision-samba.sh"; then
        log "provisioning Samba household accounts…"
        bash "$STACK_DIR/provision/provision-samba-users.sh" || \
            log "WARN: Samba account provisioning failed — private shares will be unreachable"
    else
        log "WARN: Samba server did not come up — every §3 share is unreachable. Accounts skipped."
    fi
elif [ -f /etc/homehub-samba/.site-present ]; then
    # The USB DID carry a site/ payload, but the fragment did not survive the
    # install. That is a broken production stick, not a sim build - and the
    # reassuring "expected on sim builds" message below would be a lie.
    log "FATAL: site payload was present but /etc/homehub-samba/smb.conf.fragment is missing."
    log "  Every §3 share is unreachable. The late-command copy failed or the"
    log "  payload was incomplete. Rebuild with Build-VentoyStick.ps1 and re-image."
else
    log "no /etc/homehub-samba/smb.conf.fragment and no site payload marker —"
    log "  skipping the file server (A14). Expected ONLY on a sim/vmtest build."
fi

# Enable the health timer AFTER mounting, not before: OnBootSec=3min has long
# elapsed by the time firstboot runs, so `enable --now` fires immediately and
# would post a spurious combined share-health red while the mount is still
# coming up.  There is deliberately no backup-drive health timer: physical
# backup-target checks remain internal FileBackup preflight safeguards.
systemctl enable --now homehub-library-health.timer >/dev/null 2>&1 || \
    log "WARN: could not enable homehub-library-health.timer — file-share failure would go unreported"
# The definition-inventory guard (2026-08-29). Its FIRST run on a fresh box will
# be YELLOW and should be: there is no baseline yet, and recording one
# automatically is exactly what would make a later deletion invisible. Taking the
# baseline is a deliberate act, once the definitions are what the household
# wants:
#     sudo homehub-tracker-defs-guard --baseline
systemctl enable --now homehub-tracker-defs-health.timer >/dev/null 2>&1 || \
    log "WARN: could not enable homehub-tracker-defs-health.timer — a tracker whose definitions were deleted would render green with score 0 and nothing would say so"

# The frame-freshness lane (VIDEO_FRAME_GEN_CHECK_PLAN.md). A failure to enable
# is a WARN rather than fatal, but it is not harmless: the item is `automated`,
# so a lane that stops being reported goes stale and NagLight escalates it to
# RED after three days. The feeder exists precisely to keep that from happening
# silently, and an un-enabled timer is the one way it can.
systemctl enable --now homehub-frame-freshness.timer >/dev/null 2>&1 || \
    log "WARN: could not enable homehub-frame-freshness.timer — the picture-frame videos could fall behind their source media with nothing saying so"

# ── 6. make the host itself use local DNS, and give Technitium the whole port ─
#
# DNSStubListener=no IS THE LOAD-BEARING LINE, and it was missing until
# 2026-08-08. Without it systemd-resolved keeps its stub on 127.0.0.53:53 —
# TCP AND UDP — and it is already running when docker starts Technitium. A TCP
# bind of 0.0.0.0:53 conflicts with any specific-address bind on the same port,
# so Technitium's IPv4 TCP listener FAILED. Its UDP sockets carry SO_REUSEADDR
# and bound fine, and it logged nothing at all about the half that did not.
#
# WHAT THAT LOOKED LIKE, on a box everyone would have called healthy:
#     dig  @<lan ip> tracker.<domain>          -> answers
#     dig +tcp @<lan ip> tracker.<domain>      -> connection refused
# i.e. every response over 512 bytes fails, plus every deliberate TCP query,
# on a resolver that passes every casual test. MEASURED, then fixed and
# re-measured on the same running box: with the stub off and Technitium
# restarted, 0.0.0.0:53/tcp appeared and dig +tcp answered immediately.
# verify-hub.sh's TC-H-C01 is the assertion that keeps it honest.
#
# THE STUB IS WHAT /etc/resolv.conf POINTS AT, so turning it off has to be paid
# for: resolved regenerates stub-resolv.conf listing the configured servers
# instead, which is 127.0.0.1 — Technitium itself, which is what this step
# claims to be arranging anyway. Verified on the box: /etc/resolv.conf came back
# as `nameserver 127.0.0.1` and getent kept resolving.
if systemctl is-active --quiet systemd-resolved; then
    mkdir -p /etc/systemd/resolved.conf.d
    cat > /etc/systemd/resolved.conf.d/homehub.conf <<'EOF'
[Resolve]
DNS=127.0.0.1
Domains=~.
# Technitium owns :53 on this box. Leaving the stub up costs the IPv4 TCP
# listener, silently — see firstboot.sh step 6.
DNSStubListener=no
EOF
    systemctl restart systemd-resolved || true
    log "host resolver pointed at local Technitium (resolved stub off — :53 is Technitium's)"

    # THE STUB WAS UP WHILE TECHNITIUM STARTED, so on THIS boot the container is
    # already missing its IPv4 TCP socket; freeing the port does not retroactively
    # bind it. Every later boot is fine (resolved reads the drop-in before docker
    # starts), which is exactly the shape of bug that hides — the box is correct
    # the second time anyone looks. So: check, remediate once, and say which.
    if command -v docker >/dev/null 2>&1 && docker inspect technitium >/dev/null 2>&1; then
        tcp53_ok() { (exec 3<>/dev/tcp/127.0.0.1/53) 2>/dev/null; }
        if tcp53_ok; then
            log "DNS answers on :53/tcp"
        else
            log "restarting Technitium so it can claim :53/tcp (the resolved stub held it until just now)"
            docker restart technitium >/dev/null 2>&1 || true
            for _ in 1 2 3 4 5 6 7 8 9 10; do tcp53_ok && break; sleep 2; done
            if tcp53_ok; then
                log "DNS answers on :53/tcp"
            else
                log "WARN: :53/tcp still refuses after restarting Technitium."
                log "  UDP works, so this box LOOKS like a healthy resolver — but every"
                log "  response over 512 bytes and every TCP query will fail. Check what"
                log "  else holds the port:  ss -ltnp '( sport = :53 )'"
            fi
        fi
    fi
fi

# ── 6b. ARE THE BACKUP TIMERS ACTUALLY ARMED? (defect 22, asked properly) ────
# The install already refuses if a unit file did not land or `enable` did not
# create its symlink (late-command 5d). That check runs in a curtin chroot,
# where there is no running systemd to ask, so it can only see the FILES.
#
# THIS is where the question has a real answer: a booted box, with the manager
# up, where `systemctl list-timers` can say whether the timer is loaded AND when
# it will next fire. Defect 22 was `is-enabled` answering NOT-FOUND on a hub
# everyone called healthy for months — the two halves of that (the file, and the
# armed timer) fail independently, so they are checked independently.
#
# A WARNING, NOT A FATAL. By this point the stack is up, DNS is provisioned and
# the shares are mounted; refusing the whole first boot over a timer would trade
# a working box for a broken one. The line is loud, it names the fix, and
# verify-hub.sh / LAB_TEST_PLAN TC-H-M13 assert it afterwards from outside.
for _t in homehub-backup.timer homehub-library-backup.timer; do
    # -F (fixed string): the unit names carry a `.` and neither is a substring
    # of the other, so a literal match is both sufficient and unambiguous.
    if systemctl list-timers --all --no-pager --no-legend 2>/dev/null | grep -qF "$_t"; then
        log "timer armed: $_t (next: $(systemctl show -p NextElapseUSecRealtime --value "$_t" 2>/dev/null))"
    else
        log "WARN: $_t is NOT in \`systemctl list-timers\` — it will never fire."
        log "  This is the defect-22 shape: the unit can be present and enabled and still"
        log "  not be armed (a bad OnCalendar, or a failed daemon-reload). Nothing else on"
        log "  this box will notice a backup that simply never runs."
        log "  Check:  systemctl status $_t ; systemctl list-timers --all | grep ${_t%.timer}"
    fi
done

# ── 6c. the two OPTIONAL FEATURES: remote desktop, and IceDrive ─────────────
# ACTIVATED BY .env, CARRIED BY THE BUILD, AND NEITHER DECIDED HERE. This repo
# ships both OFF (the Owner, 2026-08-27); HomeHub's config.homehub.psd1 `Extras`
# block turns them on, and the SAME declaration decides what the image carries.
#
# WHY THE TWO HALVES ARE TIED TOGETHER AT SOURCE. They used to be independent,
# and they silently disagreed for a month: every version of this project told
# operators to "RDP in and sign in to IceDrive" while ELEVEN of the AppImage's
# runtime libraries were in no image at all - so the instruction could not have
# been followed on any hub this repo ever built. Nothing noticed, because
# nothing had ever launched the thing. Materialize-Deploy now refuses to emit an
# activation whose carriage is absent; this step's job is only to obey.
#
# NON-FATAL BY DESIGN. A hub with no desktop and no offsite client is degraded,
# not broken: the stack, the shares, the local backups and SSH are unaffected.
# So this logs loudly and carries on rather than failing the unit, which is
# reserved for things that make the box wrong rather than incomplete.
_env_val() { sed -n "s/^$1=//p" "$STACK_DIR/.env" 2>/dev/null | head -1 | tr -d '
'; }
REMOTE_UI_ENABLED="$(_env_val REMOTE_UI_ENABLED)"
ICEDRIVE_MODE="$(_env_val ICEDRIVE_MODE)"
: "${ICEDRIVE_MODE:=off}"

# THE ONE COMBINATION THAT CANNOT WORK, refused here as well as in
# Materialize-Deploy: the AppImage is a GUI app and has no display without the
# session. Belt and braces on purpose - this file is also reached by a payload
# edited by hand, which no dev-PC gate can see.
if [ "$ICEDRIVE_MODE" = "appimage" ] && [ "$REMOTE_UI_ENABLED" != "true" ]; then
    log "WARNING: ICEDRIVE_MODE=appimage needs REMOTE_UI_ENABLED=true - the GUI client"
    log "  cannot run without a display. Treating IceDrive as OFF for this boot."
    ICEDRIVE_MODE=off
fi


# ── 6c-pre. GIVE ICEDRIVE ITS SIGN-IN BACK, BEFORE THE SESSION STARTS IT ─────
#
# The sync PAIRS come back from the API on their own — measured across a real
# reboot 2026-08-29, the client asked and got them with no local state involved.
# What does NOT come back is the ability to sign in: the token, the saved
# credential and the web-session cookies live in the `hub` account's home
# directory, and the account has 2FA, so a reflashed box cannot resume the
# offsite copy until a human sits down at it.
#
# ORDER IS LOAD-BEARING AND THIS IS WHY IT SITS ABOVE setup-remote-ui.sh: that
# script starts the graphical session, the session autostarts IceDrive, and
# IceDrive begins signing in within seconds. A profile restored afterwards is a
# profile the client has already replaced with a fresh, signed-out one.
#
# THE ARCHIVE IS ENCRYPTED and the two halves travel on different media: the
# ciphertext rides the BACKUP DRIVE inside the `icedrive` backup set, and the key
# (ICEDRIVE_PROFILE_KEY) rides the INSTALL STICK in .env. Either alone is
# useless. That split is the change an adversarial review required before this
# was allowed to exist at all — see the header of icedrive-profile.sh.
#
# FAIL-OPEN, like every other restore in this file. No drive, no archived set, no
# key, a failed decrypt, a profile that is already populated: each one leaves the
# box exactly as it would have been, and the operator signs in once by hand.
if [ "$ICEDRIVE_MODE" != "off" ] && [ -f "$STACK_DIR/icedrive/icedrive-profile.sh" ]; then
    install -d -m 0755 /var/lib/homehub
    install -m 0755 "$STACK_DIR/icedrive/icedrive-profile.sh" /usr/local/sbin/homehub-icedrive-profile
    if [ -f "$STACK_DIR/icedrive/homehub-icedrive-profile.service" ]; then
        install -m 0644 "$STACK_DIR/icedrive/homehub-icedrive-profile.service" /etc/systemd/system/
        install -m 0644 "$STACK_DIR/icedrive/homehub-icedrive-profile.timer"   /etc/systemd/system/
        systemctl daemon-reload
        systemctl enable --now homehub-icedrive-profile.timer >/dev/null 2>&1 || \
            log "  WARNING: could not enable homehub-icedrive-profile.timer - the sign-in would not be captured for the NEXT reimage"
    fi
    _ICE_USER="$(getent passwd 1000 | cut -d: -f1)"; [ -n "$_ICE_USER" ] || _ICE_USER=hub
    _ICE_DIR=/var/lib/homehub/icedrive
    (
        # Bring the encrypted archive back off the backup drive first. It is an
        # ordinary `path:` backup set, so restore.sh is the tool - the same one
        # the volume restores use, for the same reason: one implementation of
        # "reconstruct this set and verify every byte".
        if [ ! -f "$_ICE_DIR/icedrive-profile.tar.gz.gpg" ]; then
            . /etc/homehub-backup/backup.env 2>/dev/null || exit 0
            . "$STACK_DIR/backup/common.sh" 2>/dev/null || exit 0
            [ -n "${BACKUP_TARGET:-}" ] || exit 0
            backup_target_ready "$BACKUP_TARGET" || exit 0
            _run="$(newest_run_with_set "$BACKUP_TARGET" icedrive)" || exit 0
            [ -n "$_run" ] || exit 0
            install -d -m 0700 "$_ICE_DIR"
            bash "$STACK_DIR/backup/restore.sh" --run "$_run" --set icedrive --target "$_ICE_DIR" >/dev/null 2>&1 || exit 0
        fi
    ) || true
    if [ -f "$_ICE_DIR/icedrive-profile.tar.gz.gpg" ]; then
        # Exit 3 is "declined, nothing to do" (a populated profile, no archive) and
        # is NOT a warning; exit 1 is a real failure and is.
        #
        # `|| __ice_rc=$?` IS LOad-BEARING, and its absence made the case below
        # DEAD CODE — found 2026-08-30 on the real hub. This file runs under
        # `set -euo pipefail`: an unguarded pipeline that exits non-zero kills the
        # script on the spot, so exit 3 aborted firstboot before the branch that
        # exists precisely to call exit 3 benign could run. Every boot of a hub
        # with an already-populated IceDrive profile — i.e. every boot after the
        # first sign-in — reported homehub-firstboot.service as FAILED, with the
        # last log line being a decline that the code was written to tolerate.
        #
        # Capturing into a variable rather than appending `|| true` to the
        # pipeline is deliberate: `|| true` is a following simple command, which
        # resets PIPESTATUS, so the case would then read 0 for every outcome and
        # a genuine exit 1 would report as a successful restore.
        __ice_rc=0
        bash "$STACK_DIR/icedrive/icedrive-profile.sh" --restore --user "$_ICE_USER" --env "$STACK_DIR/.env" 2>&1 | sed 's/^/  /' || __ice_rc=$?
        case "$__ice_rc" in
            0) log "  restored the IceDrive profile - the client should sign in without the 2FA prompt" ;;
            3) log "  no IceDrive profile restore (the profile is already populated, or there is no archive)" ;;
            *) log "  WARNING: the IceDrive profile restore FAILED. The client will start signed out;"
               log "    sign in once over RDP, then: sudo homehub-icedrive-profile --capture" ;;
        esac
    else
        log "  no encrypted IceDrive profile on the backup drive yet - first sign-in is by hand."
        log "    After signing in: sudo homehub-icedrive-profile --capture"
    fi
fi
if [ "$REMOTE_UI_ENABLED" = "true" ]; then
    log "provisioning the graphical session (SR-015, activated by .env)…"
    HUB_USER="$(getent passwd 1000 | cut -d: -f1)"
    [ -n "$HUB_USER" ] || HUB_USER="hub"
    _rui_env=""
    if [ "$ICEDRIVE_MODE" = "appimage" ]; then
        ICEDRIVE_SRC="$STACK_DIR/remote-ui/Icedrive.AppImage"
        if [ -f "$ICEDRIVE_SRC" ] && [ -f "$ICEDRIVE_SRC.sha256" ]; then
            # RE-CHECK THE HASH ON THE BOX. An ISO can be re-burned and a payload
            # can be edited; "we verified it at build time" is not the same claim
            # as "these bytes are pinned".
            _want="$(tr -d '[:space:]' < "$ICEDRIVE_SRC.sha256")"
            _got="$(sha256sum "$ICEDRIVE_SRC" | cut -d' ' -f1)"
            if [ "$_want" = "$_got" ]; then
                _rui_env="ICEDRIVE_APPIMAGE=$ICEDRIVE_SRC"
                log "  IceDrive AppImage present and matches its pinned sha256"
            else
                log "  WARNING: the AppImage does NOT match its pin - session only."
                log "    pinned=$_want actual=$_got"
            fi
        else
            log "  WARNING: ICEDRIVE_MODE=appimage but no verified AppImage rode the"
            log "    payload. Installing the session without it. This is the carriage/"
            log "    activation split that Materialize-Deploy exists to prevent."
        fi
    fi
    if runuser -u "$HUB_USER" -- sudo -n env $_rui_env bash "$STACK_DIR/remote-ui/setup-remote-ui.sh" 2>&1 | sed 's/^/  /'; then
        log "  graphical session ready - RDP to this box on :3389 as $HUB_USER"
        [ -n "$_rui_env" ] && log "  IceDrive autostarts in that session; sign in once over RDP."
    else
        log "  WARNING: setup-remote-ui.sh failed - the box has NO graphical session."
        log "    Everything else is unaffected. Re-run by hand:"
        log "      sudo bash $STACK_DIR/remote-ui/setup-remote-ui.sh"
    fi
else
    log "REMOTE_UI_ENABLED is not true - no desktop, no xrdp, nothing on tcp/3389."
fi

if [ "$ICEDRIVE_MODE" = "cli" ]; then
    log "provisioning IceDrive (headless CLI, activated by .env)…"
    if [ -f "$STACK_DIR/icedrive/setup-icedrive.sh" ]; then
        if bash "$STACK_DIR/icedrive/setup-icedrive.sh" 2>&1 | sed 's/^/  /'; then
            log "  IceDrive CLI step complete (see the lines above for what it did)"
        else
            log "  WARNING: setup-icedrive.sh failed - this box has NO offsite client."
            log "    Everything else is unaffected. Re-run by hand once fixed:"
            log "      sudo bash $STACK_DIR/icedrive/setup-icedrive.sh"
        fi
    else
        log "  WARNING: ICEDRIVE_MODE=cli but no $STACK_DIR/icedrive/setup-icedrive.sh"
        log "    on the payload - carriage missing for an activated feature."
    fi
elif [ "$ICEDRIVE_MODE" = "off" ]; then
    log "ICEDRIVE_MODE=off - no IceDrive client of either kind on this box."
fi

# ── 6c-ai. provision what the enabled AI consumers need (SR-079, SR-080) ─────
# Owner 2026-10-11: the box provisions what its configuration needs instead of
# erroring on a missing account or CLI; only the vendor sign-ins stay human.
# Two steps, both cheap and neither able to wait on a download:
#   1. the ONE effective account (AI_CLI_USER when AI_CLI_ENABLED, else
#      AI_USAGE_USER_ACCOUNT) is created and certified BEFORE 6d/6e, which would
#      otherwise have refused its absence;
#   2. provision-ai-clis.sh --schedule enables the retry timer and starts the
#      supervised download unit with --no-block. NEVER --run here: a download
#      inside firstboot is exactly the wait this unit exists to avoid.
# A failure is a WARNING, never fatal - the same posture as 6d/6e.
# ONE unquote rule for every AI gate in this file (and in the setup scripts,
# ensure-ai-account.sh and the provisioner): strip ONE matched pair of quotes,
# then compare exactly. `tr -d '"'` removed only double quotes, so 'true' was
# enabled in the hook and silently OFF in 6d/6e.
ai_unq() {
    local v="${1%$'\r'}"
    case "$v" in
        \"*\") v="${v#\"}"; v="${v%\"}" ;;
        \'*\') v="${v#\'}"; v="${v%\'}" ;;
    esac
    printf '%s' "$v"
}

AI_EFFECTIVE_ACCOUNT=""
ai_cli_provision_hook() {
    local cli_en usage_en cli_user usage_acct src_dir cli_en_raw cli_user_raw usage_acct_raw
    # ONE unquote: ensure-ai-account.sh strips a pair of quotes itself, so it gets the
    # RAW values; the comparisons here use a normalised copy (one pair stripped).
    cli_en_raw="$(_env_val AI_CLI_ENABLED)" || cli_en_raw=""
    cli_en="$(ai_unq "$cli_en_raw")"
    usage_en="$(ai_unq "$(_env_val AI_USAGE_ENABLED)")" || usage_en=""
    if [ "$cli_en" != "true" ] && [ "$usage_en" != "true" ]; then
        return 0
    fi
    src_dir="$STACK_DIR/ai-cli"
    cli_user_raw="$(_env_val AI_CLI_USER)" || cli_user_raw=""
    usage_acct_raw="$(_env_val AI_USAGE_USER_ACCOUNT)" || usage_acct_raw=""
    # Every step below can fail without taking firstboot with it (set -e).
    if [ ! -f "$src_dir/ensure-ai-account.sh" ]; then
        log "  WARNING: no $src_dir/ensure-ai-account.sh on the payload - carriage"
        log "    missing for an activated feature."
        return 0
    fi
    AI_EFFECTIVE_ACCOUNT="$(bash "$src_dir/ensure-ai-account.sh" --effective "$cli_en_raw" "$cli_user_raw" "$usage_acct_raw" 2>/dev/null)" \
        || AI_EFFECTIVE_ACCOUNT=""
    if [ -z "$AI_EFFECTIVE_ACCOUNT" ]; then
        log "  WARNING: could not work out the AI service account; skipping provisioning."
        return 0
    fi
    log "AI consumers enabled - service account is $AI_EFFECTIVE_ACCOUNT"
    # A usage-only box whose identity or destination is blank cannot start anyway
    # (setup-ai-usage.sh refuses it): do not schedule downloads for it. --check-only
    # makes no change; it runs the same refusals setup would.
    if [ "$cli_en" != "true" ] && [ -f "$STACK_DIR/ai-usage/setup-ai-usage.sh" ]; then
        if ! bash "$STACK_DIR/ai-usage/setup-ai-usage.sh" --check-only >/dev/null 2>&1; then
            log "  WARNING: the AI-usage settings are incomplete (see AI_USAGE_USER / AI_USAGE_FEED_URL);"
            log "    nothing was scheduled for download. Fix .env and re-run firstboot."
            return 0
        fi
    fi
    if bash "$src_dir/ensure-ai-account.sh" "$AI_EFFECTIVE_ACCOUNT" 2>&1 | sed 's/^/  /'; then
        :
    else
        log "  WARNING: could not create or certify $AI_EFFECTIVE_ACCOUNT - the reason is above."
        return 0
    fi
    # --schedule installs the provisioning units itself, enables the retry timer
    # and starts the supervised run with --no-block. NEVER --run here.
    if [ -f "$src_dir/provision-ai-clis.sh" ]; then
        if bash "$src_dir/provision-ai-clis.sh" --schedule 2>&1 | sed 's/^/  /'; then
            log "  AI CLI provisioning scheduled (runs in its own unit; retries until done)"
        else
            log "  WARNING: provisioning could not be scheduled; re-run by hand:"
            log "      sudo bash $src_dir/provision-ai-clis.sh --schedule"
        fi
    else
        log "  WARNING: no $src_dir/provision-ai-clis.sh on the payload - carriage"
        log "    missing for an activated feature."
    fi
    return 0
}
ai_cli_provision_hook || log "  WARNING: AI provisioning hook failed; continuing."

# ── 6d. the AI CLI service (SR-019, A40 ratified 2026-09-09) ─────────────────
# A plain service, no container. Gated exactly like REMOTE_UI_ENABLED, and OFF
# by default: with the knob false the account is not created, the unit is not
# installed, and nothing listens.
#
# THE SCRIPT DOES THE REFUSING, NOT THIS BLOCK. setup-ai-cli.sh refuses
# AI_CLI_USER=hub or root, refuses an account that has since acquired sudo or
# docker, and refuses a bind address outside loopback and the docker bridge —
# and it re-checks all of that on EVERY boot, because an account created
# without sudo can be given it later. A refusal is exit 2 and is reported here
# as a WARNING with the reason, never swallowed.
# Same unset-variable defect as the mesh-tunnel block below carried until
# 2026-09-18: AI_CLI_ENABLED is assigned nowhere in this script, so this read an
# unset shell variable and was false on every run. A reimaged hub would put
# AI_CLI_ENABLED=true in .env and then never provision the AI CLI.
AI_CLI_ENABLED="$(ai_unq "$(_env_val AI_CLI_ENABLED)")"
# Read for the LOG LINES below too: they state the bind, port and account,
# and an unset read made them print defaults regardless of what .env said -
# a headless box reporting a configuration it does not have.
AI_CLI_BIND="$(ai_unq "$(_env_val AI_CLI_BIND)")"
AI_CLI_PORT="$(ai_unq "$(_env_val AI_CLI_PORT)")"
AI_CLI_USER="$(ai_unq "$(_env_val AI_CLI_USER)")"
if [ "${AI_CLI_ENABLED:-false}" = "true" ]; then
    log "provisioning the AI CLI service (activated by .env)…"
    if [ -f "$STACK_DIR/ai-cli/setup-ai-cli.sh" ]; then
        # AI_CLI_SKIP_STATUS: the one status summary is printed at the end of 6e.
        if AI_CLI_SKIP_STATUS=1 bash "$STACK_DIR/ai-cli/setup-ai-cli.sh" 2>&1 | sed 's/^/  /'; then
            log "  AI CLI service installed and enabled on ${AI_CLI_BIND:-127.0.0.1}:${AI_CLI_PORT:-8791}"
            # START IT NOW, NOT AT THE NEXT BOOT. setup-ai-cli.sh only enables (it also runs on
            # every boot), and nothing else starts the unit, so a fresh install had the API
            # down until a reboot or a hand start. --no-block is not optional: the unit is
            # After=homehub-firstboot.service, so a blocking start from inside firstboot would
            # wait on this very script. Only on the success branch: a refused or failed setup
            # must not start a service whose checks did not pass. It is safe BEFORE the CLIs
            # are provisioned (startup_checks does not resolve executables; the binary is
            # resolved per launch), and Restart=on-failure covers a transient start failure.
            systemctl start --no-block homehub-ai-cli.service \
                || log "  WARNING: could not queue the start of homehub-ai-cli.service; it starts at the next boot"
            log "  Any sign-in still owed is listed in the AI status summary below"
            log "    (PROVISIONING / LOGINS OWED). Credentials do not survive a"
            log "    reimage - the same posture as IceDrive."
        else
            log "  WARNING: setup-ai-cli.sh refused or failed - this box has NO AI CLI"
            log "    service. Everything else is unaffected. The reason is in the lines"
            log "    above; re-run by hand once fixed:"
            log "      sudo bash $STACK_DIR/ai-cli/setup-ai-cli.sh"
        fi
    else
        log "  WARNING: AI_CLI_ENABLED=true but no $STACK_DIR/ai-cli/setup-ai-cli.sh"
        log "    on the payload - carriage missing for an activated feature."
    fi
else
    log "AI_CLI_ENABLED is not true - no AI CLI service, no dedicated account."
fi

# ── mesh VPN subnet router (SR-042, SN-042) ──────────────────────────────────
#
# THIS CANNOT COMPLETE UNATTENDED AND THAT IS THE DESIGN, NOT A DEFECT. The
# script converges everything it can - repository, package, forwarding sysctls,
# route advertisement - and then prints an authorisation URL and STOPS. It
# accepts no auth key and has no flag that would take one, because a long-lived
# key that enrols nodes admits a device to a tunnel reaching the whole LAN, and
# it is the one credential here whose leak needs no other access to exploit.
#
# SO A FIRST BOOT LEAVES THIS HALF-DONE ON PURPOSE. That is a deliberate
# exception to SN-001's zero-click bar, of the same shape SN-016 already carries
# for the AI CLI sign-in, and it is reported loudly rather than hidden.
#
# ALSO OUTSIDE THE OFFLINE CLOSURE: the daemon is not in the base archive, so
# this step needs working internet. On a box with none it fails, says so, and
# changes nothing else.
# READ THE KNOB FROM .env. This said "${TAILSCALE_ENABLED:-false}" until
# 2026-09-18, and TAILSCALE_ENABLED is assigned NOWHERE in this script - it was
# reading an unset shell variable, because firstboot deliberately does not
# `source` .env and the unit sets no EnvironmentFile. So the branch was false on
# every run and this entire block was dead code: a reimaged hub would write
# TAILSCALE_ENABLED=true into .env, report nothing amiss, and come up with NO
# MESH TUNNEL - which is the only remote access this site has, on a box behind
# CGNAT where nothing else can reach in.
#
# Found by generalising a review finding against the RustDesk block above, which
# had been written with the identical mistake. Two instances of one error is the
# shape worth checking the rest of the file for.
TAILSCALE_ENABLED="$(_env_val TAILSCALE_ENABLED | tr -d '"')"
# Read for the log line below, which otherwise always printed "<unset>"
# immediately after telling the operator a human must finish this step -
# the least helpful moment to state a value the box did not look up.
TAILSCALE_ADVERTISE_ROUTES="$(_env_val TAILSCALE_ADVERTISE_ROUTES | tr -d '"')"
if [ "${TAILSCALE_ENABLED:-false}" = "true" ]; then
    log "provisioning the mesh VPN subnet router (activated by .env)…"
    if [ -f "$STACK_DIR/tailscale/setup-tailscale.sh" ]; then
        if bash "$STACK_DIR/tailscale/setup-tailscale.sh" 2>&1 | sed 's/^/  /'; then
            log "  mesh daemon converged; route advertised PENDING APPROVAL:"
            log "    ${TAILSCALE_ADVERTISE_ROUTES:-<unset>}"
            log "  STILL OWED BY A HUMAN, and none of it can be done from this box:"
            log "    1. authorise this node from the URL printed above"
            log "    2. approve the subnet route in the admin console"
            log "    3. apply the tracked ACL (stack/tailscale/tailnet-acl.hujson)"
            log "       BEFORE a second device joins - the default policy lets every"
            log "       node reach every node, and this node advertises the whole LAN"
            log "    4. enable tailnet lock"
            if [ "$(_env_val TAILSCALE_ADVERTISE_EXIT_NODE | tr -d '"')" = "true" ]; then
                log "    5. approve Use as exit node for homehub in the Tailscale console (a reimaged"
                log "       hub enrols as a new node, so the approval does not survive a reimage)"
            fi
            log "  NONE OF THIS SURVIVES A REIMAGE - re-install and re-authorise."
        else
            log "  WARNING: setup-tailscale.sh refused or failed - this box has NO"
            log "    remote access path. Everything else is unaffected. The reason is"
            log "    in the lines above; re-run by hand once fixed:"
            log "      sudo bash $STACK_DIR/tailscale/setup-tailscale.sh"
        fi
    else
        log "  WARNING: TAILSCALE_ENABLED=true but no $STACK_DIR/tailscale/setup-tailscale.sh"
        log "    on the payload - carriage missing for an activated feature."
    fi
else
    log "TAILSCALE_ENABLED is not true - no mesh VPN, no subnet route."
    log "  NOTE: this site is behind carrier-grade NAT (measured 2026-09-18), so the"
    log "  router's WireGuard server is configured and structurally unreachable."
    log "  With this knob off there is NO remote access path into this LAN."
fi


# ── 6e. the AI-usage feeder (SR-021, SN-016) ───────────────────────
# A plain service on a timer, no container, OFF by default. It runs as the
# account setup-ai-cli.sh created, because the vendor sign-ins it READS live in
# that account's home - so this block does nothing useful on a box where the AI
# CLI layer was never provisioned, and setup-ai-usage.sh refuses rather than
# creating a second account nobody certified.
#
# THE SCRIPT DOES THE REFUSING, NOT THIS BLOCK: a blank AI_USAGE_USER is a
# refusal and not a default, because guessing which household member's board
# these gauges land on puts one person's usage on another person's panel.
# Same unset-variable defect as AI_CLI_ENABLED and the mesh tunnel.
AI_USAGE_ENABLED="$(ai_unq "$(_env_val AI_USAGE_ENABLED)")"
AI_USAGE_USER_ACCOUNT="$(ai_unq "$(_env_val AI_USAGE_USER_ACCOUNT)")"
if [ "${AI_USAGE_ENABLED:-false}" = "true" ]; then
    log "provisioning the AI-usage feeder (activated by .env)…"
    if [ -f "$STACK_DIR/ai-usage/setup-ai-usage.sh" ]; then
        if AI_CLI_SKIP_STATUS=1 bash "$STACK_DIR/ai-usage/setup-ai-usage.sh" 2>&1 | sed 's/^/  /'; then
            log "  AI-usage feeder installed; timer runs every 10 minutes"
            log "  STILL OWED BY A HUMAN: the vendor sign-ins live in"
            log "    ${AI_EFFECTIVE_ACCOUNT:-${AI_USAGE_USER_ACCOUNT:-homehub-ai}}'s home (the account the units run as)"
            log "    and do not survive a"
            log "    reimage. A source with no credential posts 'unavailable', which"
            log "    is correct behaviour and not a fault to chase."
        else
            log "  WARNING: setup-ai-usage.sh refused or failed - this box posts NO"
            log "    usage gauges. Everything else is unaffected. The reason is in the"
            log "    lines above; re-run by hand once fixed:"
            log "      sudo bash $STACK_DIR/ai-usage/setup-ai-usage.sh"
        fi
    else
        log "  WARNING: AI_USAGE_ENABLED=true but no $STACK_DIR/ai-usage/setup-ai-usage.sh"
        log "    on the payload - carriage missing for an activated feature."
    fi
fi

# What provisioning and the sign-ins look like right now (PROVISIONING / LOGINS
# OWED lines). Informational only; it never fails firstboot.
if [ "${AI_CLI_ENABLED:-false}" = "true" ] || [ "${AI_USAGE_ENABLED:-false}" = "true" ]; then
    if [ -f "$STACK_DIR/ai-cli/ai-cli-status.sh" ]; then
        bash "$STACK_DIR/ai-cli/ai-cli-status.sh" 2>&1 | sed 's/^/  /' || true
    fi
fi


# ── 6f. the weight feeder (SR-022, SN-040) ─────────────────
# A plain service on a timer, no container, OFF by default. Unlike 6e it
# CREATES its own account: the Google Health refresh token is minted for this
# purpose, so it gets a home with nothing else in it rather than sharing the AI
# CLIs'.
#
# THE SCRIPT DOES THE REFUSING, NOT THIS BLOCK: a blank WEIGHT_USER is a
# refusal, and so is a blank WEIGHT_DEFINITIONS_DIR - the goal lives in the
# user's own definitions (SN-040) and there is no hub knob to fall back on, so
# a box that cannot find them has no goal and posts nothing at all.
# Same unset-variable defect as AI_CLI_ENABLED and the mesh tunnel above.
WEIGHT_ENABLED="$(_env_val WEIGHT_ENABLED | tr -d '"')"
if [ "${WEIGHT_ENABLED:-false}" = "true" ]; then
    log "provisioning the weight feeder (activated by .env)…"
    if [ -f "$STACK_DIR/weight/setup-weight.sh" ]; then
        # setup-weight.sh installs the retry units itself and settles homehub-weight-setup.timer
        # (0 or a refusal/failure disarms it, 4 arms it) under the lock it shares with the
        # retry service. firstboot is run directly by deploy_stack.py, so After= orders nothing
        # and the two CAN overlap: the timer decision must not be made out here. WEIGHT_ENABLED
        # !=true never reaches this block; the else below disarms a timer left from an earlier
        # enabled configuration.
        # The exit code is captured, not the pipeline's: setup-weight.sh exits 4 ("NOT YET -
        # the tracker's per-user definitions do not exist on a fresh install") and that must
        # leave the retry armed (setup did that) rather than read as the failure it is not (and, under pipefail,
        # must not abort firstboot).
        _weight_rc=0
        _weight_out="$(bash "$STACK_DIR/weight/setup-weight.sh" 2>&1)" || _weight_rc=$?
        printf '%s\n' "$_weight_out" | sed 's/^/  /'
        if [ "$_weight_rc" = 4 ]; then
            log "  weight feeder installed but INCOMPLETE: the tracker's definitions (or the"
            log "    Health category file) are not on this box yet. homehub-weight-setup.timer"
            log "    re-runs setup-weight.sh every 15 minutes and disables itself when it is"
            log "    complete; no action needed. Progress: journalctl -u homehub-weight-setup"
        elif [ "$_weight_rc" = 75 ]; then
            log "  weight setup was busy (another setup run held its lock); this run changed"
            log "    nothing. The retry timer, if armed, keeps going; otherwise re-run:"
            log "      sudo bash $STACK_DIR/weight/setup-weight.sh"
        elif [ "$_weight_rc" = 76 ]; then
            log "  weight setup could not take its lock (an error, not contention - see above);"
            log "    it changed nothing and left the retry timer as it was. Re-run once fixed:"
            log "      sudo bash $STACK_DIR/weight/setup-weight.sh"
        elif [ "$_weight_rc" = 0 ]; then
            log "  weight feeder installed; timer runs every 15 minutes"
            log "  STILL OWED BY A HUMAN ON THIS BOX - the parser is written and"
            log "  tested, but a hub with no refresh token reads 'unavailable':"
            log "    1. enable health.googleapis.com on the Cloud project that owns"
            log "       the existing OAuth client;"
            log "    2. add googlehealth.health_metrics_and_measurements.readonly to"
            log "       that client's consent screen - NOTE that scope also grants"
            log "       blood glucose, body fat and heart-rate metrics, there is no"
            log "       weight-only scope - and the Owner to its Test users;"
            log "    3. consent in a browser and mint a refresh token into"
            log "       WEIGHT_TOKEN_FILE:"
            log "         sudo python3 $STACK_DIR/weight/weight_oauth.py mint"
            log "  A gauge that says 'unavailable' after that is a real refusal;"
            log "  the reason is in: journalctl -u homehub-weight"
        else
            log "  WARNING: setup-weight.sh refused or failed - this box posts NO"
            log "    weight gauge. Everything else is unaffected. The reason is in the"
            log "    lines above; re-run by hand once fixed:"
            log "      sudo bash $STACK_DIR/weight/setup-weight.sh"
        fi
    else
        log "  WARNING: WEIGHT_ENABLED=true but no $STACK_DIR/weight/setup-weight.sh"
        log "    on the payload - carriage missing for an activated feature."
    fi
else
    # Knob off: no retry either. A timer left from an earlier enabled config is switched off.
    systemctl disable --now homehub-weight-setup.timer >/dev/null 2>&1 || true
fi

# ── 6f-2. the sleep feeder (SR-070..SR-072, SR-074) ────────────────────────
# The CPAP's myAir sleep score as the NagLight `sleep` gauge. A plain service on
# a 30-minute timer, no container, OFF by default - the same shape as 6e and 6f,
# and like 6f it CREATES its own account (`homehub-sleep`, no home).
#
# THE HEART GAUGE NEEDS NO BLOCK OF ITS OWN: it rides the weight feeder (6f), so
# HEART_* reach it through that unit's EnvironmentFile=, and it only acts while
# WEIGHT_ENABLED=true as well.
#
# THE SCRIPT DOES THE REFUSING, NOT THIS BLOCK: a blank SLEEP_USER,
# SLEEP_FEED_URL, MYAIR_EMAIL or MYAIR_PASSWORD is a refusal (exit 2), and a
# refusal here is a WARNING, never a failed first boot - the box is otherwise
# complete and the sleep gauge simply is not installed. Re-run by hand once the
# value exists (the secret-store import of MyAirPassword is the usual one).
# Same unset-variable defect as AI_CLI_ENABLED and the mesh tunnel above.
# ONE quote rule, shared with setup-sleep.sh and apply-env-lines.py: strip a single
# MATCHING pair of surrounding quotes and nothing else (deleting every quote would turn
# tr'ue into true, which setup-sleep.sh then refuses).
SLEEP_ENABLED="$(_env_val SLEEP_ENABLED)"
case "$SLEEP_ENABLED" in
    \"?*\") SLEEP_ENABLED="${SLEEP_ENABLED#\"}"; SLEEP_ENABLED="${SLEEP_ENABLED%\"}" ;;
    \'?*\') SLEEP_ENABLED="${SLEEP_ENABLED#\'}"; SLEEP_ENABLED="${SLEEP_ENABLED%\'}" ;;
esac
if [ "${SLEEP_ENABLED:-false}" = "true" ]; then
    log "provisioning the sleep feeder (activated by .env)…"
    if [ -f "$STACK_DIR/sleep/setup-sleep.sh" ]; then
        if bash "$STACK_DIR/sleep/setup-sleep.sh" 2>&1 | sed 's/^/  /'; then
            log "  sleep feeder installed; timer runs every 30 minutes"
            log "  STILL OWED BY A HUMAN IF THE GAUGE STAYS GREY: myAir may refuse the"
            log "  sign-in or ask for an emailed code. The reason is in:"
            log "    journalctl -u homehub-sleep"
        else
            log "  WARNING: setup-sleep.sh refused or failed - this box posts NO"
            log "    sleep gauge. Everything else is unaffected. The reason is in the"
            log "    lines above; re-run by hand once fixed:"
            log "      sudo bash $STACK_DIR/sleep/setup-sleep.sh"
        fi
    else
        log "  WARNING: SLEEP_ENABLED=true but no $STACK_DIR/sleep/setup-sleep.sh"
        log "    on the payload - carriage missing for an activated feature."
    fi
fi


# ── 6g. hub recovery: the always-on record, and the opt-in supervisor ───────
# (SR-049..SR-051; HomeHub HUB_HANG_WATCHDOG_DESIGN_2026-10-05.md)
#
# TWO HALVES, AND ONLY ONE OF THEM IS A KNOB.
#
# ALWAYS ON, record-only, whatever HUB_WATCHDOG_ENABLED says (Owner D1): the
# 30 s `hub-pressure` sample (C1); boot accounting - the late-shutdown stamp
# and the boot classifier that counts every reboot (C5); a pinned persistent
# journal and kernel.hung_task_warnings=-1 (C6); and the library backup's own
# slice, so its memory peak is measured exactly (C4). None of these acts on
# anything. They exist because the 2026-10-04 wedge left no pressure record, no
# count of how it ended, and a journal nobody had pinned.
#
# OPT-IN: the supervisor that kills, restarts sshd, reboots and drives the
# hardware watchdog. setup-recovery.sh converges it ON or OFF and is called
# EITHER WAY, because off is also a state: a knob turned to false must DISARM
# the timer before anything stops the unit, or the box resets 300 s later.
# The script does the refusing (a bad knob is exit 2, nothing changed) and
# reports it here as a WARNING with the reason, never swallowed.
#
# Every unit is (re)installed from the payload on every boot, like the other
# host units this file carries, so a deploy that changed one takes effect.
if [ -d "$STACK_DIR/recovery" ]; then
    _rec="$STACK_DIR/recovery"
    # ISO9660 drops executable bits; the CLI is run by name through its symlink.
    chmod 0755 "$_rec/homehub-recovery" "$_rec/setup-recovery.sh" 2>/dev/null || true
    install -m 0644 "$_rec/homehub-pressure-sample.service" /etc/systemd/system/homehub-pressure-sample.service \
        || log "WARN: could not install homehub-pressure-sample.service"
    install -m 0644 "$_rec/homehub-pressure-sample.timer"   /etc/systemd/system/homehub-pressure-sample.timer \
        || log "WARN: could not install homehub-pressure-sample.timer"
    install -m 0644 "$_rec/homehub-recovery-boot.service"   /etc/systemd/system/homehub-recovery-boot.service \
        || log "WARN: could not install homehub-recovery-boot.service"
    install -m 0644 "$_rec/homehub-recovery-stamp.service"  /etc/systemd/system/homehub-recovery-stamp.service \
        || log "WARN: could not install homehub-recovery-stamp.service"
    # The supervisor's unit FILE always lands; whether it is ENABLED is the knob's.
    install -m 0644 "$_rec/homehub-recoveryd.service"       /etc/systemd/system/homehub-recoveryd.service \
        || log "WARN: could not install homehub-recoveryd.service"
    install -m 0644 "$STACK_DIR/backup/systemd/homehub-filebackup.slice" /etc/systemd/system/homehub-filebackup.slice \
        || log "WARN: could not install homehub-filebackup.slice"
    ln -sfn "$_rec/homehub-recovery" /usr/local/sbin/homehub-recovery \
        || log "WARN: could not link /usr/local/sbin/homehub-recovery"

    # C6, always on. The journald drop-in only RESTARTS journald when it changed,
    # so an ordinary boot does not bounce the logger.
    mkdir -p /etc/systemd/journald.conf.d
    if ! cmp -s "$_rec/dropins/journald-60-homehub-recovery.conf" /etc/systemd/journald.conf.d/60-homehub-recovery.conf; then
        install -m 0644 "$_rec/dropins/journald-60-homehub-recovery.conf" /etc/systemd/journald.conf.d/60-homehub-recovery.conf \
            && { systemctl restart systemd-journald || log "WARN: journald did not restart; the cap applies from next boot"; } \
            || log "WARN: could not install the journald drop-in"
    fi
    install -m 0644 "$_rec/dropins/sysctl-60-homehub-recovery.conf" /etc/sysctl.d/60-homehub-recovery.conf \
        && { sysctl -q -p /etc/sysctl.d/60-homehub-recovery.conf || log "WARN: hung_task_warnings not applied until next boot"; } \
        || log "WARN: could not install the hung-task sysctl"

    systemctl daemon-reload || log "WARN: systemctl daemon-reload failed"
    # The slice must be ACTIVE for its cgroup (and so its memory.peak) to
    # outlive each --rm backup container.
    systemctl enable --now homehub-filebackup.slice >/dev/null 2>&1 \
        || log "WARN: homehub-filebackup.slice not enabled - the backup peak will not be measured"
    # The stamp unit's ExecStop is the whole point; it only runs if the unit is
    # active, so start it now on the boot that installs it.
    systemctl enable --now homehub-recovery-stamp.service >/dev/null 2>&1 \
        || log "WARN: homehub-recovery-stamp.service not active - this boot's shutdown will read as unexplained"
    # Classify now on the boot that installs it (idempotent within a boot); it
    # runs early on its own from the next boot.
    systemctl enable homehub-recovery-boot.service >/dev/null 2>&1 \
        || log "WARN: homehub-recovery-boot.service not enabled - reboots will not be counted"
    systemctl start homehub-recovery-boot.service \
        || log "WARN: boot accounting did not commit this boot - see journalctl -t homehub-recovery-boot"
    systemctl enable --now homehub-pressure-sample.timer >/dev/null 2>&1 \
        || log "WARN: homehub-pressure-sample.timer not enabled - no hub-pressure record"
    log "hub recovery record (always on): hub-pressure every 30 s, boot accounting, persistent journal"

    HUB_WATCHDOG_ENABLED="$(_env_val HUB_WATCHDOG_ENABLED | tr -d '"')"
    HUB_WD_TIERS="$(_env_val HUB_WD_TIERS | tr -d '"')"
    if [ "${HUB_WATCHDOG_ENABLED:-false}" = "true" ]; then
        log "provisioning the hub recovery supervisor (activated by .env, tiers: ${HUB_WD_TIERS:-contain})…"
    else
        log "HUB_WATCHDOG_ENABLED is not true - converging the recovery supervisor OFF."
    fi
    if bash "$_rec/setup-recovery.sh" 2>&1 | sed 's/^/  /'; then
        log "  hub recovery converged. Check: sudo homehub-recovery status"
    else
        log "  WARNING: setup-recovery.sh refused or failed - the recovery supervisor is in"
        log "    whatever state it was in before this boot. Everything else is unaffected."
        log "    The reason is in the lines above; re-run by hand once fixed:"
        log "      sudo bash $_rec/setup-recovery.sh"
    fi
else
    log "WARN: no $STACK_DIR/recovery on the payload - no pressure record, no boot accounting."
fi


# ── 6g-meetings. meeting recordings from the wall panel (WSN-097, SR-110/111) ──
# (stack/meetings/README.md)
#
# The hub COLLECTS the panel's finished recordings over ssh, with a key of its
# own that the panel's wall-meeting account accepts for one forced command, and
# publishes each onto /srv/scratch/meetings by rename after its hash matches;
# retention ages them out of the 2 GiB quota. Both units are scratch writers
# (BindsTo=srv-scratch.mount, the mount guard, no CAP_SYS_RESOURCE).
#
# OFF unless MEETING_PULL_ENABLED=true; the units' ExecCondition reads the same
# knob, so a stale enablement is still inert. When on, `init-key` makes the pull
# key once (kept in /var/lib/homehub-meetings, root 0700) and logs its PUBLIC
# half, which the panel's wall.env needs as WALL_MEETING_PULL_PUBKEY. A reimage
# makes a new key, so that one line has to follow it (stack/meetings/README.md).
# BEGIN meeting-pull
if [ -d "$STACK_DIR/meetings" ]; then
    _mtg="$STACK_DIR/meetings"
    install -m 0644 "$_mtg/homehub-meeting-pull.service"      /etc/systemd/system/homehub-meeting-pull.service      || log "WARN: could not install homehub-meeting-pull.service"
    install -m 0644 "$_mtg/homehub-meeting-pull.timer"        /etc/systemd/system/homehub-meeting-pull.timer        || log "WARN: could not install homehub-meeting-pull.timer"
    install -m 0644 "$_mtg/homehub-meeting-retention.service" /etc/systemd/system/homehub-meeting-retention.service || log "WARN: could not install homehub-meeting-retention.service"
    install -m 0644 "$_mtg/homehub-meeting-retention.timer"   /etc/systemd/system/homehub-meeting-retention.timer   || log "WARN: could not install homehub-meeting-retention.timer"
    systemctl daemon-reload || log "WARN: systemctl daemon-reload failed"
    _mtg_on="$(_env_val MEETING_PULL_ENABLED | tr -d '"')"
    case "${_mtg_on:-false}" in
        true)
            if _mtg_pub="$(python3 "$_mtg/homehub_meetings.py" --env-file "$STACK_DIR/.env" init-key 2>/dev/null | tail -n1)"; then
                log "meeting pull key (PUBLIC; the panel's WALL_MEETING_PULL_PUBKEY): $_mtg_pub"
            else
                log "WARN: could not make the meeting pull key - nothing can be collected from the panel"
            fi
            if systemctl enable --now homehub-meeting-pull.timer homehub-meeting-retention.timer >/dev/null 2>&1; then
                log "meeting recordings: collected every 2 min, retention hourly (MEETING_PULL_ENABLED=true)"
            else
                log "WARN: could not enable the meeting pull/retention timers"
            fi
            unset _mtg_pub ;;
        false)
            systemctl disable --now homehub-meeting-pull.timer homehub-meeting-retention.timer >/dev/null 2>&1 || true
            log "meeting recordings: not collected (MEETING_PULL_ENABLED=${_mtg_on:-unset})" ;;
        *)  log "WARN: MEETING_PULL_ENABLED='$_mtg_on' is not true or false - the meeting timers are left as they were" ;;
    esac
    unset _mtg _mtg_on
else
    log "WARN: no $STACK_DIR/meetings on the payload - meeting recordings are not collected"
fi
# END meeting-pull

# ── 6h. hub continuous monitoring (SN-048, SR-085..SR-089) ─────────────────
# (stack/monitoring/README.md)
#
# RECORD AND ALERT ONLY. Four timers - the telemetry record with its thermal,
# throttle and frequency alarms (30 s), the low-disk alarm (15 min), the
# watched jobs (5 min) and the liveness probe with its evidence bundle (60 s).
# None of them acts on anything; homehub-recoveryd above stays the only thing
# that may, and only when HUB_WATCHDOG_ENABLED says so.
#
# EACH IS ITS OWN KNOB, and an UNSET knob means ON: like the hub-pressure
# record, they are evidence, and a hub reimaged from a .env that predates them
# should not come up blind. `false` disables the timer; any other value is
# refused with a WARNING and leaves the timer as it was.
#
# DEPENDENCIES: python3, procps (top) and util-linux (dmesg) are in the base
# server image; curl is in packages.list. Nothing to provision when a knob is
# on. Units are (re)installed on every boot like every other host unit here.
# BEGIN hub-monitoring
if [ -d "$STACK_DIR/monitoring" ]; then
    _mon="$STACK_DIR/monitoring"
    # ISO9660 drops executable bits; the units run the .py files through
    # python3 and the helper through bash, so this is for hand runs only.
    chmod 0755 "$_mon/homehub-alert.sh" "$_mon/homehub-telemetry.py" "$_mon/homehub-disk-check.py" \
        "$_mon/homehub-watch.py" "$_mon/homehub-liveness.py" "$_mon/homehub-metrics.py" 2>/dev/null || true
    install -m 0644 "$_mon/homehub-telemetry.service"  /etc/systemd/system/homehub-telemetry.service  || log "WARN: could not install homehub-telemetry.service"
    install -m 0644 "$_mon/homehub-telemetry.timer"    /etc/systemd/system/homehub-telemetry.timer    || log "WARN: could not install homehub-telemetry.timer"
    install -m 0644 "$_mon/homehub-disk-check.service" /etc/systemd/system/homehub-disk-check.service || log "WARN: could not install homehub-disk-check.service"
    install -m 0644 "$_mon/homehub-disk-check.timer"   /etc/systemd/system/homehub-disk-check.timer   || log "WARN: could not install homehub-disk-check.timer"
    install -m 0644 "$_mon/homehub-watch.service"      /etc/systemd/system/homehub-watch.service      || log "WARN: could not install homehub-watch.service"
    install -m 0644 "$_mon/homehub-watch.timer"        /etc/systemd/system/homehub-watch.timer        || log "WARN: could not install homehub-watch.timer"
    install -m 0644 "$_mon/homehub-liveness.service"   /etc/systemd/system/homehub-liveness.service   || log "WARN: could not install homehub-liveness.service"
    install -m 0644 "$_mon/homehub-liveness.timer"     /etc/systemd/system/homehub-liveness.timer     || log "WARN: could not install homehub-liveness.timer"
    # The metrics log (SR-122, SR-123; the Owner, 2026-10-26): record only, like the rest.
    # SR-124 / LLR-1332: the weekly archive writes directly to the backup
    # drive using HOMEHUB_METRICS_COPY_ROOT/DIR in the materialized stack .env.
    # Group=filebackup is available from step 3a; storage was mounted there too.
    # Install both current copy unit files: no Docs folder or Library marker.
    install -m 0644 "$_mon/homehub-metrics-snapshot.service" /etc/systemd/system/homehub-metrics-snapshot.service || log "WARN: could not install homehub-metrics-snapshot.service"
    install -m 0644 "$_mon/homehub-metrics-snapshot.timer"   /etc/systemd/system/homehub-metrics-snapshot.timer   || log "WARN: could not install homehub-metrics-snapshot.timer"
    install -m 0644 "$_mon/homehub-metrics-daily.service"    /etc/systemd/system/homehub-metrics-daily.service    || log "WARN: could not install homehub-metrics-daily.service"
    install -m 0644 "$_mon/homehub-metrics-daily.timer"      /etc/systemd/system/homehub-metrics-daily.timer      || log "WARN: could not install homehub-metrics-daily.timer"
    install -m 0644 "$_mon/homehub-metrics-copy.service"     /etc/systemd/system/homehub-metrics-copy.service     || log "WARN: could not install homehub-metrics-copy.service"
    install -m 0644 "$_mon/homehub-metrics-copy.timer"       /etc/systemd/system/homehub-metrics-copy.timer       || log "WARN: could not install homehub-metrics-copy.timer"
    systemctl daemon-reload || log "WARN: systemctl daemon-reload failed"
    _mon_converge() {   # TIMER KNOB - converge one monitor's timer to its knob
        local _v
        _v="$(_env_val "$2" | tr -d '"')"
        case "${_v:-true}" in
            true)
                if systemctl enable --now "$1" >/dev/null 2>&1; then log "  $1 on ($2=${_v:-unset, default true})"
                else log "WARN: could not enable $1 - that monitor is not running"; fi ;;
            false)
                systemctl disable --now "$1" >/dev/null 2>&1 || true
                log "  $1 off ($2=false)" ;;
            *)  log "WARN: $2='$_v' is not true or false - $1 left as it was" ;;
        esac
    }
    log "hub monitoring (SN-048, record and alert only):"
    _mon_converge homehub-telemetry.timer  HOMEHUB_TELEMETRY_ENABLED
    _mon_converge homehub-disk-check.timer HOMEHUB_DISK_CHECK_ENABLED
    _mon_converge homehub-watch.timer      HOMEHUB_WATCH_ENABLED
    _mon_converge homehub-liveness.timer   HOMEHUB_LIVENESS_ENABLED
    _mon_converge homehub-metrics-snapshot.timer HOMEHUB_METRICS_ENABLED
    _mon_converge homehub-metrics-daily.timer    HOMEHUB_METRICS_ENABLED
    _mon_converge homehub-metrics-copy.timer     HOMEHUB_METRICS_ENABLED
    unset -f _mon_converge
else
    log "WARN: no $STACK_DIR/monitoring on the payload - no telemetry, disk alarm, watches, liveness probe or metrics log."
fi
# END hub-monitoring

# ── 6i. door relay and recorder (SN-050, SR-105..SR-107; stack/door) ─────────
# Unit copying and enabling only, no branches: each unit's ExecCondition reads
# its own knob (DOOR_RELAY_ENABLED, DOOR_RECORDER_ENABLED), so a box with them
# off has both enabled, inert and green. The recorder is also WantedBy the
# scratch mount, so it comes back with the volume. Both are ordered After= this
# unit, so they are started with --no-block (the 2026-08-27 deadlock).
# The relay's image is baked by vmtest/export-images.sh when DOOR_RELAY_ENABLED
# is true; nothing to provision on the host (python3 and docker are present).
if [ -d "$STACK_DIR/door" ]; then
    install -m 0644 "$STACK_DIR/door/homehub-door-relay.service"    /etc/systemd/system/homehub-door-relay.service    || log "WARN: could not install homehub-door-relay.service"
    install -m 0644 "$STACK_DIR/door/homehub-door-recorder.service" /etc/systemd/system/homehub-door-recorder.service || log "WARN: could not install homehub-door-recorder.service"
    systemctl daemon-reload || log "WARN: systemctl daemon-reload failed"
    systemctl enable homehub-door-relay.service    >/dev/null 2>&1 || log "WARN: could not enable homehub-door-relay.service"
    systemctl enable homehub-door-recorder.service >/dev/null 2>&1 || log "WARN: could not enable homehub-door-recorder.service"
    systemctl start --no-block homehub-door-relay.service homehub-door-recorder.service >/dev/null 2>&1 \
        || log "WARN: could not queue the door relay/recorder start"
    log "door relay + recorder units installed (DOOR_RELAY_ENABLED=$(_env_val DOOR_RELAY_ENABLED), DOOR_RECORDER_ENABLED=$(_env_val DOOR_RECORDER_ENABLED))"
else
    log "WARN: no $STACK_DIR/door on the payload - no door relay or recorder"
fi

# ── 6j. OtterTube downloader, catalogue and media server (SN-051; stack/ottertube) ──
# Installed always; ENABLED ONLY WHILE OTTERTUBE_ENABLED=true, and disabled again
# when it is not (this step runs on every boot). Unlike the door units these
# cannot sit "enabled, inert and green" on a box without the knob: they are
# BindsTo=srv-scratch.mount, and on a hub with no scratch volume that mount unit
# does not exist, so systemd refuses to queue them at all ("Unit
# srv-scratch.mount not found", measured 2026-10-22) and the timer would fail
# every night. The ExecCondition still reads the knob, for a hand-run start.
# The media server is WantedBy the scratch mount, so it returns with the volume;
# the download service runs only from its timer. Started with --no-block (the
# 2026-08-27 deadlock: they are ordered After= this unit).
# The two pinned images are baked by vmtest/export-images.sh when the knob is
# true. The private list arrives through the site/ payload (user-data step 4);
# the web build and the indexer are copied from an OtterTube commit
# (stack/ottertube/README.md) and a reimage does NOT carry them: until they are
# copied again the run refuses with an alert and the site serves no app.
if [ -d "$STACK_DIR/ottertube" ]; then
    for __u in homehub-ottertube-download.service homehub-ottertube-download.timer homehub-ottertube-media.service; do
        install -m 0644 "$STACK_DIR/ottertube/$__u" "/etc/systemd/system/$__u" || log "WARN: could not install $__u"
    done
    systemctl daemon-reload || log "WARN: systemctl daemon-reload failed"
    # The same reading as 1b-scratch: the LAST assignment wins, quotes dropped.
    __ot_on="$(sed -n 's/^OTTERTUBE_ENABLED=//p' "$STACK_DIR/.env" 2>/dev/null | tail -n1 \
            | tr -d "\"'" | tr -d '[:space:]')"
    if [ "$__ot_on" = true ]; then
        systemctl enable homehub-ottertube-download.timer homehub-ottertube-media.service >/dev/null 2>&1 \
            || log "WARN: could not enable the OtterTube timer/media server"
        systemctl start --no-block homehub-ottertube-download.timer homehub-ottertube-media.service >/dev/null 2>&1 \
            || log "WARN: could not queue the OtterTube timer/media server start"
        log "OtterTube units installed and enabled (list $( [ -f "$STACK_DIR/ottertube/config/list.json" ] && echo present || echo ABSENT ), indexer $( [ -f "$STACK_DIR/ottertube/indexer/tools/catalog/build-catalog.mjs" ] && echo present || echo ABSENT ), web build $( [ -f "$STACK_DIR/ottertube/web/index.html" ] && echo present || echo ABSENT ))"
    else
        systemctl disable --now homehub-ottertube-download.timer homehub-ottertube-media.service >/dev/null 2>&1 || true
        log "OtterTube units installed, not enabled (OTTERTUBE_ENABLED=${__ot_on:-unset})"
    fi
else
    log "WARN: no $STACK_DIR/ottertube on the payload - no OtterTube downloader"
fi

# ── 6k. camera motion detector and motion clips (SR-128..SR-131; stack/clips) ──
# (stack/clips/README.md)
#
# THE DETECTOR, one homehub-camera-motion@<camera> per name in CAMERAS, is
# enabled always: each instance's ExecCondition reads CAMERA_<C>_MOTION_ENABLED,
# so a camera with it off is enabled, inert and green, like the door units. It
# ships off; switching it on is a deploy step that starts with a cost test.
# DEPENDENCY: the engine is the panel's, on the panel's runtime, python3-opencv.
# packages.list carries it; a hub whose image predates that gets it HERE when a
# camera's motion knob is true (the deployer provisions what the configuration
# enables), before the instances start, so none refuses for the want of it.
# THE CLIP TIMERS (cut every minute, retention hourly, and the encode batch
# only while CLIPS_ENCODE_ENABLED=true) run only while CLIPS_ENABLED=true, and
# are disabled again when it is not (this step runs on every boot). No BindsTo=
# a mount: CLIPS_ROOT is a knob, and the cutter's guard refuses before every
# file instead. Started with --no-block (the 2026-08-27 deadlock).
# WITH CLIPS_ROOT ON THE MEDIA DRIVE, `ensure` makes what a reimage loses (the
# homehub-clips account) and what a new drive lacks (the folder, its quota). It
# refuses when /srv/media is not the real drive, and a boot without the drive
# carries on: clips queue, and it runs again at the next boot or by hand.
# BEGIN camera-clips
if [ -d "$STACK_DIR/camera-motion" ] && [ -d "$STACK_DIR/clips" ]; then
    install -m 0644 "$STACK_DIR/camera-motion/homehub-camera-motion@.service" /etc/systemd/system/homehub-camera-motion@.service \
        || log "WARN: could not install homehub-camera-motion@.service"
    for __u in homehub-clips-cut.service homehub-clips-cut.timer homehub-clips-encode.service \
               homehub-clips-encode.timer homehub-clips-retention.service homehub-clips-retention.timer; do
        install -m 0644 "$STACK_DIR/clips/$__u" "/etc/systemd/system/$__u" || log "WARN: could not install $__u"
    done
    systemctl daemon-reload || log "WARN: systemctl daemon-reload failed"
    # The LAST assignment wins, as for every reader of these knobs (the python
    # units, 1b-scratch): _env_val takes the first, and a deploy that appends a
    # changed knob would otherwise converge on the old value.
    # ... and like those readers, an unquoted ` # comment` is not part of the value.
    __last() { sed -n "s/^$1=//p" "$STACK_DIR/.env" 2>/dev/null | tail -n1 | sed 's/[[:space:]]#.*$//' | tr -d "\"'\r"; }
    __cams=""
    __motion_any=false
    set -f   # a `*` in CAMERAS is a bad name, not a glob of the working directory
    for __c in $(__last CAMERAS); do
        case "$__c" in
            [a-z]*) case "$__c" in *[!a-z0-9]*) log "WARN: CAMERAS holds '$__c', not a camera name - skipped"; continue ;; esac ;;
            *) log "WARN: CAMERAS holds '$__c', not a camera name - skipped"; continue ;;
        esac
        __cams="$__cams $__c"
        __C="$(printf '%s' "$__c" | tr 'a-z' 'A-Z')"
        [ "$(__last "CAMERA_${__C}_MOTION_ENABLED")" = true ] && __motion_any=true
    done
    set +f
    if [ "$__motion_any" = true ] && ! python3 -c 'import cv2' >/dev/null 2>&1; then
        log "camera motion is on and python3-opencv is missing - installing it (the panel's engine runtime)"
        if DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends python3-opencv >/dev/null 2>&1; then
            log "  python3-opencv installed"
        else
            log "WARN: could not install python3-opencv - every camera's motion detector refuses to start until it is"
        fi
    fi
    for __c in $__cams; do
        __C="$(printf '%s' "$__c" | tr 'a-z' 'A-Z')"
        systemctl enable "homehub-camera-motion@$__c.service" >/dev/null 2>&1 \
            || log "WARN: could not enable homehub-camera-motion@$__c.service"
        systemctl start --no-block "homehub-camera-motion@$__c.service" >/dev/null 2>&1 \
            || log "WARN: could not queue homehub-camera-motion@$__c.service"
        log "camera $__c: motion detector unit enabled (CAMERA_${__C}_MOTION_ENABLED=$(__last "CAMERA_${__C}_MOTION_ENABLED"))"
    done
    if [ "$(__last CLIPS_ROOT)" = /srv/media/Clips ]; then
        if timeout 120 python3 "$STACK_DIR/clips/homehub_clips.py" --env-file "$STACK_DIR/.env" ensure; then
            log "motion clips: the media drive's Clips folder is ready"
        else
            log "WARN: homehub_clips.py ensure refused or failed - clips wait until the drive is right (stack/clips/README.md)"
        fi
    fi
    __clips_on="$(__last CLIPS_ENABLED)"
    __enc_on="$(__last CLIPS_ENCODE_ENABLED)"
    case "${__clips_on:-false}" in
        true)
            if systemctl enable homehub-clips-cut.timer homehub-clips-retention.timer >/dev/null 2>&1 \
               && systemctl start --no-block homehub-clips-cut.timer homehub-clips-retention.timer >/dev/null 2>&1; then
                log "motion clips: cut every minute, retention hourly (CLIPS_ENABLED=true)"
            else
                log "WARN: could not enable the clip cut/retention timers"
            fi
            if [ "$__enc_on" = true ]; then
                systemctl enable homehub-clips-encode.timer >/dev/null 2>&1 \
                    && systemctl start --no-block homehub-clips-encode.timer >/dev/null 2>&1 \
                    && log "motion clips: re-encode batch every 15 min (CLIPS_ENCODE_ENABLED=true)" \
                    || log "WARN: could not enable the clip encode timer"
            else
                systemctl disable --now homehub-clips-encode.timer >/dev/null 2>&1 || true
                log "motion clips: kept as cut, no re-encode (CLIPS_ENCODE_ENABLED=${__enc_on:-unset})"
            fi ;;
        false)
            systemctl disable --now homehub-clips-cut.timer homehub-clips-retention.timer homehub-clips-encode.timer >/dev/null 2>&1 || true
            log "motion clips: off (CLIPS_ENABLED=false)" ;;
        *)  log "WARN: CLIPS_ENABLED='$__clips_on' is not true or false - the clip timers are left as they were" ;;
    esac
    unset __u __c __C __cams __motion_any __clips_on __enc_on
    unset -f __last
else
    log "WARN: no $STACK_DIR/camera-motion or $STACK_DIR/clips on the payload - no camera motion detector or clips"
fi
# END camera-clips

# ── 7. done ──────────────────────────────────────────────────────────────────
date > "$MARKER"
# A defect found in step 4b is reported HERE, at the end, and as a NON-ZERO
# EXIT: everything else still ran (the stack is up, DNS is provisioned, the
# shares are mounted), but `systemctl status homehub-firstboot` must be RED and
# `systemctl is-failed` must say so. On a headless box the unit's state is the
# only surface a defect can appear on that is not a line in a scrolling journal.
#
# THE RELAY NO LONGER REPORTS HERE, and that is the design refresh rather than a
# regression (CROSSPLAY_HANDOFF.md §7). It used to: a `__gm3_failed` flag set in
# step 4-pre made THIS unit exit non-zero because the crossplay relay had been
# switched off. The relay now owns its own verdict —
# `systemctl is-failed homehub-gunmaster3-relay` — which is strictly better on
# every axis: it is visible without reading firstboot's log, it survives every
# subsequent boot instead of being a one-time exit code, it distinguishes "off
# by the knob" (condition not met, a clean skip) from "tried and could not be
# fenced" (failed), and it stops one optional service's problem from colouring
# the whole first boot red. Step 4a-relay logs its state so the journal still
# names it in one line.
if [ "$_deferred_rc" -ne 0 ]; then
    log "FATAL: bring-up finished, but 'docker compose up -d' failed ($_deferred_rc) after a baked image"
    log "  failed verification (see the step 4a ERROR). Exiting non-zero so this unit reports FAILED."
    exit "$_deferred_rc"
fi
if [ "$KIOSK_CONFIG_UNREADABLE" -ne 0 ]; then
    log "FATAL: bring-up finished, but the wall panel WILL run on js/config.js defaults"
    log "  (see the step 4b ERROR above). Exiting non-zero so this unit reports FAILED"
    log "  rather than letting a silently-degraded panel look like a clean first boot."
    exit 1
fi
log "bring-up complete. Verify with: bash $STACK_DIR/provision/healthcheck.sh"
