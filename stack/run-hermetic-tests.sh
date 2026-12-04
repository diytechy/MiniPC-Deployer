#!/usr/bin/env bash
# run-hermetic-tests.sh — every test in stack/ that needs nothing but a shell.
#
# WHAT "HERMETIC" MEANS HERE, precisely: no docker daemon, no VM, no Samba, no
# network, no real drive. A temp directory, and for two of them a mock `docker`
# on PATH. That is the whole point — this repo's expensive suites (the sim
# containers, the FileBackup drills, the two-VM gate) are the reason its cheap
# properties went unasserted for months, because there was nowhere to put a check
# that costs a second.
#
# It runs on the hub, in WSL, and on a CI runner, and it is what
# `tests/test_hermetic_shell_suites.py` drives so the same checks gate a PR.
#
# Requires: bash, tar, gzip, zstd, rsync, sha256sum, gpg, awk, find, flock.
# Refuses to run as root (one suite stashes and restores paths under $HOME, and
# doing that to /root in a test is not a risk worth taking).
#
# Usage: run-hermetic-tests.sh [--list]
# Exit 0 = every suite passed. 1 = at least one failed. 2 = preconditions.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

SUITES=(
    "backup/tests/postgres-source.test.sh"
    "backup/tests/plan-and-retention.test.sh"
    "backup/tests/flat-layout.test.sh"
    "backup/tests/library-backup-state.test.sh"
    # The store-layout knob (SR-133): the dispatcher, the frozen legacy
    # wrapper, the two compose services and frame-freshness's manifest choice;
    # then the legacy wrapper's own suite, run through the knob's default.
    "backup/tests/library-backup-layout.test.sh"
    "backup/tests/library-backup-legacy.test.sh"
    "backup/tests/nightly-success-feed.test.sh"
    "backup/tests/backup-die.test.sh"
    "samba/tests/file-share-backup-producer.test.sh"
    "samba/tests/library-guard-stale-mount.test.sh"
    "samba/tests/library-guard-media.test.sh"
    # The consecutive-red count across every external drive (SR-018, TC-2390).
    "samba/tests/library-guard-red-run.test.sh"
    "provision/tests/provision-samba-paths.test.sh"
    "tracker/tests/defs-guard.test.sh"
    "provision/tests/restore-volumes.test.sh"
    "icedrive/tests/profile.test.sh"
    "remote-ui/tests/icedrive-gate.test.sh"
    "ai-cli/tests/ai-cli-guards.test.sh"
    # The hub recovery converger: disarm-before-disable, drop-ins, device choice.
    "recovery/tests/setup-recovery.test.sh"
    "autoinstall/wall/tests/occupancy-power.test.sh"
    # Sleep B (SR-181..SR-185): night-sleep, every resume, the clock edges, the
    # wake arms' stamps and the one clock, against the real wall-sleep.sh and
    # wall_night_admission.py. Needs flock and /proc/uptime. About a minute.
    "autoinstall/wall/tests/night-sleep.test.sh"
    "autoinstall/wall/tests/audio-switch.test.sh"
    # The echo canceller. SKIPS cleanly on a box with no compiler or no
    # libspeexdsp: that is a machine which cannot answer the question, not a
    # broken panel.
    "autoinstall/wall/tests/aec.test.sh"
    # The DNS-console fence (tcp/5380): against fake iptables/ip6tables/curl,
    # then - where unprivileged user namespaces are allowed - against real
    # iptables in a throwaway netns, including the real llm-isolation.sh read
    # back over it. The netns half SKIPS where the kernel forbids it. A minute
    # or two; the waits it exercises are real seconds.
    "dns-console/tests/fence.test.sh"
    # The tailnet keep-source rule (SR-175, TC-1860): a client, a container and a
    # LAN host in throwaway netns, tailscaled's and Docker's rules imitated, the
    # real kernel deciding what the container sees. SKIPS without unprivileged
    # user namespaces. A few seconds.
    "tailscale/tests/keep-source-netns.test.sh"
    # firstboot step 2b: the admin sign-in file, including the `$$` that
    # Materialize writes and the containers never see.
    "autoinstall/tests/admin-htpasswd.test.sh"
    # SN-048 hub monitoring: real sysfs links for the NVMe test, a real ENOSPC
    # from /dev/full, a hung curl, a blocked docker and a flooding journal.
    "monitoring/tests/monitoring.test.sh"
    # SN-050 door relay cutover: the panel script's file verbs on a fake tree.
    "door/tests/door-cutover-panel.test.sh"
    # SN-053 kids kiosk: which output carries OtterTube and touch (the session
    # itself is vmtest/test-kids-session.sh, which needs docker).
    "autoinstall/kids/tests/kids-outputs.test.sh"
    # SR-208/209 kids kiosk updates: a signed build pushed, checked, swapped and
    # seen running; the image partition's GRUB entry; the hub's push against
    # stub ssh. A real sleep(1) plays OtterTube. About twenty seconds.
    "autoinstall/kids/tests/kids-update.test.sh"
    # WI-221 M1..M3: the kiosk's login shell on a real pty (no prompt, signals
    # ignored), OtterTube's owned config keys merged, the parent-PIN check.
    "autoinstall/kids/tests/kids-firstboot.test.sh"
)

if [ "${1:-}" = "--list" ]; then
    printf '%s\n' "${SUITES[@]}"
    exit 0
fi

[ "$(id -u)" != 0 ] || { echo "REFUSED: run as an ordinary user, not root (profile.test.sh stashes paths under \$HOME)" >&2; exit 2; }
missing=""
for t in bash tar gzip zstd rsync sha256sum gpg awk find; do
    command -v "$t" >/dev/null 2>&1 || missing="${missing:+$missing }$t"
done
[ -z "$missing" ] || { echo "REFUSED: missing tool(s): $missing" >&2; exit 2; }

TOTAL_PASS=0; TOTAL_FAIL=0; FAILED_SUITES=""
for s in "${SUITES[@]}"; do
    printf '\n═══ %s ═══\n' "$s"
    if [ ! -f "$HERE/$s" ]; then
        echo "MISSING: $HERE/$s"
        TOTAL_FAIL=$((TOTAL_FAIL + 1)); FAILED_SUITES="${FAILED_SUITES:+$FAILED_SUITES }$s"
        continue
    fi
    out="$(cd "$HERE/$(dirname "$s")" && bash "$(basename "$s")" 2>&1)"
    rc=$?
    # The last line of every suite is "<n> PASS  <n> FAIL".
    tally="$(printf '%s\n' "$out" | grep -E '^[0-9]+ PASS' | tail -1)"
    p="$(printf '%s' "$tally" | awk '{print $1+0}')"
    f="$(printf '%s' "$tally" | awk '{print $3+0}')"
    TOTAL_PASS=$((TOTAL_PASS + p)); TOTAL_FAIL=$((TOTAL_FAIL + f))
    if [ "$rc" -ne 0 ] || [ "${f:-0}" -ne 0 ]; then
        FAILED_SUITES="${FAILED_SUITES:+$FAILED_SUITES }$s"
        # Print the whole suite when it fails; the passing case stays quiet so
        # the summary is readable.
        printf '%s\n' "$out"
    else
        printf '%s\n' "$out" | grep -E '^(FAIL|SKIP)' || true
        printf '  %s\n' "$tally"
    fi
done

printf '\n══════════════════════════════════════════════════════════════\n'
printf '%s PASS  %s FAIL across %s suite(s)\n' "$TOTAL_PASS" "$TOTAL_FAIL" "${#SUITES[@]}"
if [ -n "$FAILED_SUITES" ]; then
    printf 'failed: %s\n' "$FAILED_SUITES"
    exit 1
fi
exit 0
