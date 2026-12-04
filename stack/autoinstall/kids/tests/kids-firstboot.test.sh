#!/usr/bin/env bash
# kids-firstboot.test.sh — the review's three findings that stood between the
# kids kiosk and a child (WI-221 M1..M3). Verifies: TC-2384.
#
#   M3  OtterTube's config.json gets the keys the image owns (contained
#       player, touch controls), keeps every other key, never takes a
#       parent's catalogue, and is written kiosk-owned 0600;
#   M1  the kiosk's login shell is a wrapper that ignores the keyboard's
#       signals and runs the session only on its tty: started on a real pty,
#       SIGINT, SIGQUIT and SIGTSTP leave the session running and no shell
#       ever reads what is typed; the old profile.d hook is removed;
#   M2  with no parent PIN firstboot warns and kids-status says NOT SET; with
#       OtterTube's PIN record it says set.
#
# HERMETIC: runs the REAL kids-firstboot.sh with KIDS_ROOT pointing at a
# scratch tree, as an ordinary user (whose own account stands in for kiosk).
# Needs bash, jq and python3 (the pty).
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KIDS="$HERE/.."
for t in jq python3; do
    command -v "$t" >/dev/null || { echo "SKIP kids-firstboot.test.sh: $t is not installed"; echo "0 PASS  0 FAIL"; exit 0; }
done
W=$(mktemp -d); trap 'rm -rf "$W"' EXIT
PASS=0; FAIL=0
ok()    { echo "PASS $1"; PASS=$((PASS + 1)); }
bad()   { echo "FAIL $1"; FAIL=$((FAIL + 1)); }
check() { if [ "$2" = "$3" ]; then ok "$1"; else bad "$1: expected '$2', got '$3'"; fi; }

ME=$(id -un); HOME_DIR=$(getent passwd "$ME" | cut -d: -f6)
export KIDS_ROOT=$W/root KIDS_KIOSK_USER=$ME KIDS_ENV_FILE=$W/kids.env
CFG=$KIDS_ROOT$HOME_DIR/.config/ottertube/config.json
mkdir -p "$KIDS_ROOT/opt/kids-kiosk/app" "$KIDS_ROOT/etc/profile.d"
cp "$(type -P true)" "$KIDS_ROOT/opt/kids-kiosk/app/ottertube-desktop"
echo 'exec /usr/local/bin/kids-kiosk.sh' > "$KIDS_ROOT/etc/profile.d/zz-kids-kiosk.sh"   # an install from before WI-221
printf '%s\n' 'KIDS_OTTERTUBE_CATALOG=https://catalog.example.invalid/c.json' > "$KIDS_ENV_FILE"

# The session the wrapper execs: a stand-in that records that it runs.
STUB=$W/session-stub; MARK=$W/stub.ticks
printf '#!/bin/bash\necho STUB-STARTED\nwhile :; do date +%%s%%N >> %q; sleep 0.1; done\n' "$MARK" > "$STUB"; chmod +x "$STUB"
export KIDS_SESSION_CMD=$STUB

firstboot() { bash "$KIDS/kids-firstboot.sh" > "$W/fb.log" 2>&1; }

# ── M3: a fresh tree ─────────────────────────────────────────────────────────
firstboot; check "firstboot exits 0 on a fresh tree" 0 "$?"
check "fresh: youtubePlayer is contained" contained "$(jq -r .youtubePlayer "$CFG")"
check "fresh: settings.controlsProfile is touch" touch "$(jq -r .settings.controlsProfile "$CFG")"
check "fresh: the configured catalogue is written" https://catalog.example.invalid/c.json "$(jq -r .catalog "$CFG")"
check "fresh: config.json is owned by the kiosk account, 0600" "$ME 600" "$(stat -c '%U %a' "$CFG")"

# ── M3: a file OtterTube and a parent already wrote ─────────────────────────
jq -n '{catalog: "https://parent.example.invalid/p.json", youtubePlayer: "standard",
        settings: {controlsProfile: "both", bandMin: "4-5", externalSites: true},
        packSources: ["/x"], windowDisplay: "touch"}' > "$CFG"
firstboot
check "existing: the standard player becomes contained" contained "$(jq -r .youtubePlayer "$CFG")"
check "existing: the controls profile becomes touch" touch "$(jq -r .settings.controlsProfile "$CFG")"
check "existing: a parent's catalogue stands" https://parent.example.invalid/p.json "$(jq -r .catalog "$CFG")"
check "existing: other settings are kept" '4-5 true' "$(jq -r '"\(.settings.bandMin) \(.settings.externalSites)"' "$CFG")"
check "existing: other top-level keys are kept" '/x touch' "$(jq -r '"\(.packSources[0]) \(.windowDisplay)"' "$CFG")"
check "existing: still 0600" 600 "$(stat -c %a "$CFG")"
ls "$(dirname "$CFG")"/.config.json.* >/dev/null 2>&1 && bad "a temporary file was left behind" || ok "no temporary file is left behind"

printf 'not json' > "$CFG"
firstboot; check "a config.json that is not JSON: firstboot reports a failure" 1 "$?"
check "and leaves the file as it was" "not json" "$(cat "$CFG")"
rm -f "$CFG"
: > "$KIDS_ENV_FILE"; firstboot
check "no catalogue configured: none is written" null "$(jq -r .catalog "$CFG")"

# ── M1: the login shell ──────────────────────────────────────────────────────
SH=$KIDS_ROOT/usr/local/sbin/kids-kiosk-shell
[ -x "$SH" ] && ok "the kiosk's login shell is installed and executable" || bad "no executable $SH"
[ ! -e "$KIDS_ROOT/etc/profile.d/zz-kids-kiosk.sh" ] && ok "the profile.d hook is removed" || bad "the profile.d hook is still there"
check "its first command ignores INT, QUIT and TSTP" "trap '' INT QUIT TSTP" "$(sed -n 2p "$SH")"
grep -qx 'stty intr undef quit undef susp undef 2>/dev/null' "$SH" && ok "it takes the signal keys off the terminal" || bad "no stty line"

# A wrong terminal: the wrapper exits and runs nothing.
KIDS_SESSION_TTY=/dev/tty1 firstboot
out=$(bash "$SH" < /dev/null 2>&1); rc=$?
check "on any other terminal it exits 1" 1 "$rc"
[ ! -s "$MARK" ] && ok "and does not start the session" || bad "the session started off tty1"

cat > "$W/pty.py" <<'PY'
"""Start the kiosk shell on a pty as tty1 would, then try every way out."""
import fcntl, os, select, signal, subprocess, sys, termios, time
shell, mark, firstboot_cmd = sys.argv[1], sys.argv[2], sys.argv[3:]
master, slave = os.openpty()
name = os.ttyname(slave)
# Render the wrapper for THIS terminal, as firstboot does for tty1.
subprocess.run(firstboot_cmd, env=dict(os.environ, KIDS_SESSION_TTY=name), check=False,
               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
def ctty():
    os.setsid(); fcntl.ioctl(0, termios.TIOCSCTTY, 0)
p = subprocess.Popen(["bash", shell], stdin=slave, stdout=slave, stderr=slave, preexec_fn=ctty, close_fds=True)
def drain(t):
    out, end = b"", time.time() + t
    while time.time() < end:
        r, _, _ = select.select([master], [], [], 0.1)
        if r:
            try: out += os.read(master, 4096)
            except OSError: break
    return out
out = drain(1.0)
res = {}
res["started"] = b"STUB-STARTED" in out
res["intr_off"] = termios.tcgetattr(slave)[6][termios.VINTR] in (b"\x00", 0)
for sig in (signal.SIGINT, signal.SIGQUIT, signal.SIGTSTP):
    os.killpg(p.pid, sig)
os.write(master, b"\x03\x1c\x1a")             # the keys too: Ctrl+C, Ctrl+\, Ctrl+Z
os.write(master, b"echo ESCAPED-$((40+2))\n")  # what a shell would run
before = os.path.getsize(mark) if os.path.exists(mark) else 0
out = drain(1.5)
after = os.path.getsize(mark) if os.path.exists(mark) else 0
res["alive"] = p.poll() is None
res["ticking"] = after > before
res["no_shell"] = b"ESCAPED-42" not in out
p.kill(); p.wait()
print(" ".join(f"{k}={'yes' if v else 'no'}" for k, v in res.items()))
PY
r=$(python3 -I "$W/pty.py" "$SH" "$MARK" bash "$KIDS/kids-firstboot.sh")
check "pty: the session starts from the login shell" yes "$(sed -n 's/.*started=\([a-z]*\).*/\1/p' <<< "$r")"
check "pty: the interrupt key is undefined on the terminal" yes "$(sed -n 's/.*intr_off=\([a-z]*\).*/\1/p' <<< "$r")"
check "pty: SIGINT, SIGQUIT and SIGTSTP leave the session running" yes "$(sed -n 's/.*alive=\([a-z]*\).*/\1/p' <<< "$r")"
check "pty: and it keeps working, not stopped" yes "$(sed -n 's/.*ticking=\([a-z]*\).*/\1/p' <<< "$r")"
check "pty: nothing typed reaches a shell" yes "$(sed -n 's/.*no_shell=\([a-z]*\).*/\1/p' <<< "$r")"
grep -q "^trap '' INT QUIT TSTP$" "$KIDS/kids-kiosk.sh" && ok "kids-kiosk.sh ignores the same signals" || bad "kids-kiosk.sh has no trap"

# ── M2: the parent PIN ───────────────────────────────────────────────────────
firstboot
grep -q 'WARNING: NO PARENT PIN IS SET' "$W/fb.log" && ok "no PIN: firstboot warns" || bad "no PIN warning: $(tail -3 "$W/fb.log")"
out=$(bash "$KIDS/kids-status.sh"); rc=$?
check "no PIN: kids-status exits 1" 1 "$rc"
grep -q '^parent PIN: *NOT SET' <<< "$out" && ok "no PIN: kids-status says NOT SET" || bad "kids-status: $out"
grep -q '^YouTube player: *contained$' <<< "$out" && grep -q '^controls profile: *touch$' <<< "$out" \
    && ok "kids-status reports the two keys the image owns" || bad "kids-status keys: $out"
AUTH="$(dirname "$CFG")/parent-auth.json"
VALID_SALT="MTIzNDU2Nzg5MDEyMzQ1Ng=="
VALID_HASH="MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU2Nzg5MDE="
echo '{"version":1,"pin":null,"failures":0,"lockedUntil":0}' > "$AUTH"
bash "$KIDS/kids-status.sh" --pin; check "a record with pin null: not set" 1 "$?"

# M7: malformed records OtterTube's sanitizeAuthRecord rejects must report NOT SET
# and never print the record.
for bad_case in \
    "empty pin object|{\"version\":1,\"pin\":{},\"failures\":0,\"lockedUntil\":0}" \
    "short salt and hash|{\"version\":1,\"pin\":{\"algo\":\"scrypt\",\"salt\":\"AA==\",\"hash\":\"AA==\",\"N\":16384,\"r\":8,\"p\":1},\"failures\":0,\"lockedUntil\":0}" \
    "wrong version|{\"version\":2,\"pin\":{\"algo\":\"scrypt\",\"salt\":\"$VALID_SALT\",\"hash\":\"$VALID_HASH\",\"N\":32768,\"r\":8,\"p\":1},\"failures\":0,\"lockedUntil\":0}" \
    "wrong algo|{\"version\":1,\"pin\":{\"algo\":\"sha256\",\"salt\":\"$VALID_SALT\",\"hash\":\"$VALID_HASH\",\"N\":32768,\"r\":8,\"p\":1},\"failures\":0,\"lockedUntil\":0}" \
    "non-power-of-two N|{\"version\":1,\"pin\":{\"algo\":\"scrypt\",\"salt\":\"$VALID_SALT\",\"hash\":\"$VALID_HASH\",\"N\":10000,\"r\":8,\"p\":1},\"failures\":0,\"lockedUntil\":0}" \
    "out-of-range N|{\"version\":1,\"pin\":{\"algo\":\"scrypt\",\"salt\":\"$VALID_SALT\",\"hash\":\"$VALID_HASH\",\"N\":512,\"r\":8,\"p\":1},\"failures\":0,\"lockedUntil\":0}" \
    "out-of-range r|{\"version\":1,\"pin\":{\"algo\":\"scrypt\",\"salt\":\"$VALID_SALT\",\"hash\":\"$VALID_HASH\",\"N\":32768,\"r\":17,\"p\":1},\"failures\":0,\"lockedUntil\":0}" \
    "out-of-range p|{\"version\":1,\"pin\":{\"algo\":\"scrypt\",\"salt\":\"$VALID_SALT\",\"hash\":\"$VALID_HASH\",\"N\":32768,\"r\":8,\"p\":5},\"failures\":0,\"lockedUntil\":0}" \
    "negative failures|{\"version\":1,\"pin\":{\"algo\":\"scrypt\",\"salt\":\"$VALID_SALT\",\"hash\":\"$VALID_HASH\",\"N\":32768,\"r\":8,\"p\":1},\"failures\":-1,\"lockedUntil\":0}" \
    "negative lockedUntil|{\"version\":1,\"pin\":{\"algo\":\"scrypt\",\"salt\":\"$VALID_SALT\",\"hash\":\"$VALID_HASH\",\"N\":32768,\"r\":8,\"p\":1},\"failures\":0,\"lockedUntil\":-1}" \
    "corrupt JSON|not-json"; do
    label="${bad_case%%|*}"
    payload="${bad_case#*|}"
    printf '%s\n' "$payload" > "$AUTH"
    out=$(bash "$KIDS/kids-status.sh"); rc=$?
    check "M7 malformed ($label): kids-status exits 1" 1 "$rc"
    grep -q '^parent PIN: *NOT SET' <<< "$out" && ok "M7 malformed ($label): says NOT SET" || bad "M7 malformed ($label): $out"
    ! grep -qF "$VALID_SALT" <<< "$out" && ! grep -qF "$VALID_HASH" <<< "$out" && ! grep -q 'scrypt' <<< "$out" \
        && ok "M7 malformed ($label): never prints record" || bad "M7 malformed ($label): leaked record: $out"
done

printf '{"version":1,"pin":{"algo":"scrypt","salt":"%s","hash":"%s","N":32768,"r":8,"p":1},"failures":0,"lockedUntil":0}\n' \
    "$VALID_SALT" "$VALID_HASH" > "$AUTH"
out=$(bash "$KIDS/kids-status.sh"); rc=$?
check "a valid PIN record: kids-status exits 0" 0 "$rc"
grep -q '^parent PIN: *set$' <<< "$out" && ok "a valid PIN record: kids-status says set" || bad "kids-status: $out"
! grep -qF "$VALID_SALT" <<< "$out" && ! grep -qF "$VALID_HASH" <<< "$out" && ! grep -q 'scrypt' <<< "$out" \
    && ok "kids-status never prints the record" || bad "kids-status printed the record: $out"
firstboot
grep -q 'parent PIN: set' "$W/fb.log" && ! grep -q 'NO PARENT PIN' "$W/fb.log" && ok "a PIN set: firstboot does not warn" || bad "firstboot with a PIN: $(grep -i pin "$W/fb.log")"

# C9: planted json.py in caller cwd / PYTHONPATH must never load in kids-status.
POISON=$W/poison-cwd; mkdir -p "$POISON"
printf 'open("%s", "w").write("loaded")\nraise SystemExit(99)\n' "$W/poisoned-json" > "$POISON/json.py"
(cd "$POISON" && PYTHONPATH="$POISON" bash "$KIDS/kids-status.sh" --pin) >/dev/null 2>&1; rc=$?
check "C9 kids-status ignores planted json.py in caller cwd and PYTHONPATH" 0 "$rc"
[ ! -e "$W/poisoned-json" ] && ok "C9 planted json.py was never imported" || bad "C9 planted json.py WAS IMPORTED!"

echo "$PASS PASS  $FAIL FAIL"
echo "FAILURES=$FAIL"
[ "$FAIL" -eq 0 ]
