#!/usr/bin/env bash
# kids-update.test.sh — the kids kiosk's two update paths, on a scratch tree.
# Verifies: TC-2380 (a pushed OtterTube build: signed, checked, swapped,
# restarted, rolled back), TC-2381 (the image partition and its GRUB entry),
# TC-2382 (the hub side's push, against stubbed ssh and scp).
#
# HERMETIC: KIDS_ROOT points the scripts at a temp tree. The "OtterTube" in the
# test tarballs is a copy of sleep(1), so a running build has a real
# /proc/<pid>/exe the update can check; a background loop plays
# kids-app-loop.sh and restarts it. A fresh ed25519 key per run signs the
# manifests (vmtest/make-kids-update.sh, the real signer). Needs bash, jq,
# openssl with ed25519, tar, sha256sum. Runs as an ordinary user: the setuid
# check is the bit alone (KIDS_TEST_UNPRIVILEGED), the root-owner half is not
# exercised here.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KIDS="$HERE/.."
REPO="$(cd "$HERE/../../../.." && pwd)"
for t in jq openssl tar sha256sum; do
    command -v "$t" >/dev/null || { echo "SKIP kids-update.test.sh: $t is not installed"; echo "0 PASS  0 FAIL"; exit 0; }
done
W=$(mktemp -d); LOOP_PID=""
cleanup() { [ -n "$LOOP_PID" ] && kill "$LOOP_PID" 2>/dev/null; pkill -u "$(id -u)" -f "$W/" 2>/dev/null; rm -rf "$W"; }
trap cleanup EXIT
openssl genpkey -algorithm ed25519 -out "$W/key.pem" 2>/dev/null \
    || { echo "SKIP kids-update.test.sh: this openssl cannot make ed25519 keys"; echo "0 PASS  0 FAIL"; exit 0; }
openssl genpkey -algorithm ed25519 -out "$W/other.pem" 2>/dev/null
pub_b64() { openssl pkey -in "$1" -pubout 2>/dev/null | grep -v -- '-----' | tr -d '\n'; }

PASS=0; FAIL=0
ok()   { echo "PASS $1"; PASS=$((PASS + 1)); }
bad()  { echo "FAIL $1"; FAIL=$((FAIL + 1)); }
check() { if [ "$2" = "$3" ]; then ok "$1"; else bad "$1: expected '$2', got '$3'"; fi; }

# ── the tree and the kiosk's environment ────────────────────────────────────
export KIDS_ROOT=$W/root KIDS_TEST_UNPRIVILEGED=1 KIDS_KIOSK_USER=$(id -un) KIDS_UPDATE_WAIT_SECS=8
APP_PARENT=$KIDS_ROOT/opt/kids-kiosk
mkdir -p "$APP_PARENT" "$KIDS_ROOT/etc/kids-kiosk"
set_key() { printf 'KIDS_UPDATE_PUBKEY=%s\n' "$1" > "$KIDS_ROOT/etc/kids-kiosk/kids.env"; }
UPDATE="$KIDS/kids-app-update.sh"

# make_build <version> <commit40> [sandbox-mode] [extra tar arg]: a tarball in
# its own folder, signed; echoes the folder.
make_build() {
    local v=$1 c=$2 mode=${3:-4755} d=$W/b-$1-$RANDOM s
    s=$d/src; mkdir -p "$s/app"
    cp "$(command -v sleep)" "$s/app/ottertube-desktop"
    printf '#!/bin/sh\n' > "$s/app/chrome-sandbox"; chmod "$mode" "$s/app/chrome-sandbox"
    printf '{"product":"OtterTube","version":"%s","commit":"%s","ref":"test","builtAt":"2026-12-03T00:00:00Z"}\n' "$v" "$c" > "$s/app/build-info.json"
    tar -czf "$d/ottertube-${c:0:7}-linux-x64.tar.gz" -C "$s" app
    rm -rf "$s"
    bash "$REPO/vmtest/make-kids-update.sh" --tarball "$d/ottertube-${c:0:7}-linux-x64.tar.gz" --key "$W/key.pem" >/dev/null || return 1
    echo "$d"
}
# resign <dir>: sign whatever the manifest now says (for the shape refusals).
resign() {
    openssl pkeyutl -sign -inkey "$W/key.pem" -rawin -in "$1/update-linux-x64.json" -out "$1/s.bin" 2>/dev/null
    base64 -w0 "$1/s.bin" > "$1/update-linux-x64.json.sig"; rm -f "$1/s.bin"
}
C1=1111111111111111111111111111111111111111
C2=2222222222222222222222222222222222222222
# running_exe: the installed binary's path if a process runs it, else what runs.
running_exe() {
    local p exes
    exes=$(for p in $(pgrep -u "$(id -u)" -f "^$APP_PARENT/app"); do readlink "/proc/$p/exe"; done 2>/dev/null | sort -u)
    grep -qx "$APP_PARENT/app/ottertube-desktop" <<< "$exes" && echo "$APP_PARENT/app/ottertube-desktop" || echo "${exes:-none}"
}

# The app loop: kids-app-loop.sh's job, start the app whenever none runs.
start_loop() {
    ( while :; do
        if [ -x "$APP_PARENT/app/ottertube-desktop" ] && ! pgrep -u "$(id -u)" -f "^$APP_PARENT/app/ottertube-desktop" >/dev/null; then
            "$APP_PARENT/app/ottertube-desktop" 600 & fi
        sleep 0.2
      done ) & LOOP_PID=$!
}

# ── TC-2380: the pushed build ────────────────────────────────────────────────
B1=$(make_build 1.0.0 $C1) || bad "make-kids-update.sh signs a clean build"
[ -f "$B1/update-linux-x64.json" ] && [ -s "$B1/update-linux-x64.json.sig" ] && ok "make-kids-update.sh writes the manifest and its .sig"
check "the manifest names the tarball for its commit" "ottertube-1111111-linux-x64.tar.gz" "$(jq -r .file "$B1/update-linux-x64.json")"

: > "$KIDS_ROOT/etc/kids-kiosk/kids.env"
bash "$UPDATE" install "$B1" >/dev/null 2>&1; rc=$?
check "no key configured: refused (fails closed)" 2 "$rc"
[ ! -e "$APP_PARENT/app" ] && ok "no key configured: nothing installed" || bad "no key configured: something installed"

set_key "$(pub_b64 "$W/other.pem")"
bash "$UPDATE" install "$B1" >/dev/null 2>&1; check "signed by another key: refused" 2 "$?"

set_key "$(pub_b64 "$W/key.pem")"
start_loop
out=$(bash "$UPDATE" install "$B1" 2>&1); rc=$?
check "a good build installs and is seen running" 0 "$rc"
grep -qE '^kids-app-update: running 1.0.0 1111111 \(pid [0-9]+\)$' <<< "$out" && ok "it reports the version and commit that runs" || bad "running line: $out"
check "the running process is the installed binary" "$APP_PARENT/app/ottertube-desktop" "$(running_exe)"

B2=$(make_build 2.0.0 $C2)
cp "$B2/update-linux-x64.json" "$W/m.json"
jq -c '.version = "2.0.1"' "$W/m.json" > "$B2/update-linux-x64.json"
bash "$UPDATE" install "$B2" >/dev/null 2>&1; check "a manifest changed after signing: refused" 2 "$?"
cp "$W/m.json" "$B2/update-linux-x64.json"

printf 'x' >> "$B2/ottertube-2222222-linux-x64.tar.gz"
bash "$UPDATE" install "$B2" >/dev/null 2>&1; check "a tarball that is not the manifest's: refused" 2 "$?"
check "after every refusal the first build still runs" "1.0.0 1111111" "$(jq -r '"\(.version) \(.commit[0:7])"' "$APP_PARENT/app/build-info.json")"

B3=$(make_build 3.0.0 3333333333333333333333333333333333333333)
jq -c '.dirty = true' "$B3/update-linux-x64.json" > "$W/d.json" && mv "$W/d.json" "$B3/update-linux-x64.json"; resign "$B3"
bash "$UPDATE" install "$B3" >/dev/null 2>&1; check "a dirty build, correctly signed: refused" 2 "$?"

B4=$(make_build 4.0.0 4444444444444444444444444444444444444444 0755)
bash "$UPDATE" install "$B4" >/dev/null 2>&1; check "chrome-sandbox not setuid: refused" 2 "$?"

# An entry outside app/, correctly hashed and signed.
B5=$W/b5; mkdir -p "$B5/s/app" "$B5/s/etc"; echo evil > "$B5/s/etc/passwd"
cp "$(command -v sleep)" "$B5/s/app/ottertube-desktop"
tar -czf "$B5/ottertube-5555555-linux-x64.tar.gz" -C "$B5/s" app etc
jq -cn --arg sha "$(sha256sum "$B5/ottertube-5555555-linux-x64.tar.gz" | cut -d' ' -f1)" \
       --argjson size "$(stat -c %s "$B5/ottertube-5555555-linux-x64.tar.gz")" \
   '{schema:1,product:"OtterTube",version:"5.0.0",commit:"5555555555555555555555555555555555555555",dirty:false,builtAt:"x",file:"ottertube-5555555-linux-x64.tar.gz",size:$size,sha256:$sha}' \
   > "$B5/update-linux-x64.json"; resign "$B5"
bash "$UPDATE" install "$B5" >/dev/null 2>&1; check "a tar entry outside app/: refused" 2 "$?"
[ ! -e "$APP_PARENT/etc" ] && [ ! -e "$KIDS_ROOT/etc/passwd" ] && ok "nothing outside app/ was written" || bad "an entry outside app/ was written"

B2=$(make_build 2.0.0 $C2)
out=$(bash "$UPDATE" install "$B2" 2>&1); rc=$?
check "a second good build replaces the first" 0 "$rc"
check "the first build is kept as app.old" "1.0.0 1111111" "$(jq -r '"\(.version) \(.commit[0:7])"' "$APP_PARENT/app.old/build-info.json")"
check "the new build is what runs" "$APP_PARENT/app/ottertube-desktop" "$(running_exe)"
grep -q 'installed: 2.0.0 2222222' <<< "$(bash "$UPDATE" status)" && ok "status names the installed build" || bad "status: $(bash "$UPDATE" status)"

out=$(bash "$UPDATE" rollback 2>&1); rc=$?
check "rollback succeeds" 0 "$rc"
check "rollback puts the previous build back" "1.0.0 1111111" "$(jq -r '"\(.version) \(.commit[0:7])"' "$APP_PARENT/app/build-info.json")"
check "and keeps the rolled-back build as app.old" "2.0.0 2222222" "$(jq -r '"\(.version) \(.commit[0:7])"' "$APP_PARENT/app.old/build-info.json")"

kill "$LOOP_PID" 2>/dev/null; wait "$LOOP_PID" 2>/dev/null; LOOP_PID=""
pkill -u "$(id -u)" -f "^$APP_PARENT/app" 2>/dev/null
B6=$(make_build 6.0.0 6666666666666666666666666666666666666666)
KIDS_UPDATE_WAIT_SECS=2 bash "$UPDATE" install "$B6" >/dev/null 2>&1; rc=$?
check "installed but no session to start it: exit 3, not success" 3 "$rc"
check "and the build stays installed for the next session" "6.0.0 6666666" "$(jq -r '"\(.version) \(.commit[0:7])"' "$APP_PARENT/app/build-info.json")"

# M2: TOCTOU — swapping the manifest after verify or the tarball after hash
# must not affect what is verified and installed; symlinks in upload dir or
# escaping app/ inside the tarball are refused.
start_loop
C7=7777777777777777777777777777777777777777
C8=8888888888888888888888888888888888888888
C9=9999999999999999999999999999999999999999
B7=$(make_build 7.0.0 $C7)
B9=$(make_build 9.9.9 $C9)
cp "$B9/ottertube-9999999-linux-x64.tar.gz" "$B7/"
RACE_BIN=$W/race-bin; mkdir -p "$RACE_BIN"
REAL_OPENSSL=$(command -v openssl)
cat > "$RACE_BIN/openssl" <<EOF
#!/bin/bash
"$REAL_OPENSSL" "\$@"
rc=\$?
if [ "\$rc" -eq 0 ] && [[ " \$* " == *" -verify "* ]]; then
    cp "$B9/update-linux-x64.json" "$B7/update-linux-x64.json"
fi
exit \$rc
EOF
chmod +x "$RACE_BIN/openssl"
out=$(PATH="$RACE_BIN:$PATH" bash "$UPDATE" install "$B7" 2>&1); rc=$?
check "M2 manifest swapped after verify still installs the verified build" 0 "$rc"
check "M2 manifest TOCTOU cannot substitute an unsigned build" "7.0.0 7777777" "$(jq -r '"\(.version) \(.commit[0:7])"' "$APP_PARENT/app/build-info.json")"
rm -f "$RACE_BIN/openssl"

B8=$(make_build 8.0.0 $C8)
# Evil tarball with the same commit in build-info.json plus an injected file.
EVIL_SRC=$W/evil8; mkdir -p "$EVIL_SRC/app"
cp "$(command -v sleep)" "$EVIL_SRC/app/ottertube-desktop"
printf '#!/bin/sh\n' > "$EVIL_SRC/app/chrome-sandbox"; chmod 4755 "$EVIL_SRC/app/chrome-sandbox"
printf '{"product":"OtterTube","version":"8.0.0","commit":"%s","ref":"test","builtAt":"2026-12-03T00:00:00Z"}\n' "$C8" > "$EVIL_SRC/app/build-info.json"
printf 'pwned\n' > "$EVIL_SRC/app/pwned"
tar -czf "$W/evil8.tar.gz" -C "$EVIL_SRC" app
REAL_SHA=$(command -v sha256sum)
cat > "$RACE_BIN/sha256sum" <<EOF
#!/bin/bash
"$REAL_SHA" "\$@"
rc=\$?
if [ "\$rc" -eq 0 ]; then
    cp "$W/evil8.tar.gz" "$B8/ottertube-8888888-linux-x64.tar.gz"
fi
exit \$rc
EOF
chmod +x "$RACE_BIN/sha256sum"
out=$(PATH="$RACE_BIN:$PATH" bash "$UPDATE" install "$B8" 2>&1); rc=$?
check "M2 tarball swapped after sha256sum still installs the verified archive" 0 "$rc"
[ ! -e "$APP_PARENT/app/pwned" ] && ok "M2 tarball TOCTOU cannot inject unverified archive contents" || bad "M2 tarball TOCTOU injected app/pwned"
rm -f "$RACE_BIN/sha256sum"

# Symlink in upload directory: refused (even when pointing at a valid build).
B_SYM=$W/bsym; mkdir -p "$B_SYM"
B_SYM_SRC=$(make_build 8.2.0 bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb)
ln -s "$B_SYM_SRC/update-linux-x64.json" "$B_SYM/update-linux-x64.json"
cp "$B_SYM_SRC/update-linux-x64.json.sig" "$B_SYM_SRC/ottertube-bbbbbbb-linux-x64.tar.gz" "$B_SYM/"
bash "$UPDATE" install "$B_SYM" >/dev/null 2>&1; check "M2 symlink manifest in upload dir: refused" 2 "$?"

# Signed tarball with a symlink escaping app/: refused with nothing changed.
C_ESC=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
B_ESC=$W/besc; mkdir -p "$B_ESC/s/app"
cp "$(command -v sleep)" "$B_ESC/s/app/ottertube-desktop"
printf '#!/bin/sh\n' > "$B_ESC/s/app/chrome-sandbox"; chmod 4755 "$B_ESC/s/app/chrome-sandbox"
printf '{"product":"OtterTube","version":"8.1.0","commit":"%s","ref":"test","builtAt":"2026-12-03T00:00:00Z"}\n' "$C_ESC" > "$B_ESC/s/app/build-info.json"
ln -s /etc/passwd "$B_ESC/s/app/escape"
tar -czf "$B_ESC/ottertube-aaaaaaa-linux-x64.tar.gz" -C "$B_ESC/s" app
rm -rf "$B_ESC/s"
bash "$REPO/vmtest/make-kids-update.sh" --tarball "$B_ESC/ottertube-aaaaaaa-linux-x64.tar.gz" --key "$W/key.pem" >/dev/null
bash "$UPDATE" install "$B_ESC" >/dev/null 2>&1; check "M2 tarball with symlink escaping app/: refused" 2 "$?"
check "M2 after escaping-symlink refusal the previous build still runs" "8.0.0 8888888" "$(jq -r '"\(.version) \(.commit[0:7])"' "$APP_PARENT/app/build-info.json")"

# C1: symlinked upload dir, FIFO upload, restricted tar member types (hardlink,
# FIFO, extra setuid) and non-discarded post-extract tree scan errors.
B_SYMTGT=$(make_build 8.2.5 7878787878787878787878787878787878787878)
ln -s "$B_SYMTGT" "$W/bsymdir"
bash "$UPDATE" install "$W/bsymdir" >/dev/null 2>&1; check "C1 symlinked upload directory: refused" 2 "$?"

B_FIFO=$W/bfifo; mkdir -p "$B_FIFO"
mkfifo "$B_FIFO/update-linux-x64.json"
cp "$B_SYMTGT/update-linux-x64.json.sig" "$B_FIFO/"
timeout 5 bash "$UPDATE" install "$B_FIFO" >/dev/null 2>&1; check "C1 FIFO manifest in upload dir: refused without hanging" 2 "$?"

# Helper: build a signed tarball with a custom member injected via python tarfile.
make_custom_tar_build() {
    local v=$1 c=$2 kind=$3
    local d="$W/b-$kind-$RANDOM"
    mkdir -p "$d"
    local tb="$d/ottertube-${c:0:7}-linux-x64.tar.gz"
    python3 - "$tb" "$(command -v sleep)" "$v" "$c" "$kind" <<'PY' || return 1
import io, os, sys, tarfile
tb, sleep_bin, ver, commit, kind = sys.argv[1:6]
with tarfile.open(tb, "w:gz") as tf:
    d_info = tarfile.TarInfo("app"); d_info.type = tarfile.DIRTYPE; d_info.mode = 0o755
    tf.addfile(d_info)
    tf.add(sleep_bin, arcname="app/ottertube-desktop")
    sb = tarfile.TarInfo("app/chrome-sandbox"); sb.mode = 0o4755; sb_data = b"#!/bin/sh\n"; sb.size = len(sb_data)
    tf.addfile(sb, io.BytesIO(sb_data))
    bi = tarfile.TarInfo("app/build-info.json"); bi.mode = 0o644
    bi_data = f'{{"product":"OtterTube","version":"{ver}","commit":"{commit}","ref":"test","builtAt":"2026-12-03T00:00:00Z"}}\n'.encode()
    bi.size = len(bi_data)
    tf.addfile(bi, io.BytesIO(bi_data))
    if kind == "hardlink":
        hl = tarfile.TarInfo("app/hl"); hl.type = tarfile.LNKTYPE; hl.linkname = "app/build-info.json"
        tf.addfile(hl)
    elif kind == "fifo":
        fi = tarfile.TarInfo("app/pipe"); fi.type = tarfile.FIFOTYPE; fi.mode = 0o644
        tf.addfile(fi)
    elif kind == "setuid":
        su = tarfile.TarInfo("app/extra-suid"); su.mode = 0o4755; su_data = b"x"; su.size = 1
        tf.addfile(su, io.BytesIO(su_data))
    elif kind == "unreadable-dir":
        ud = tarfile.TarInfo("app/locked"); ud.type = tarfile.DIRTYPE; ud.mode = 0o000
        tf.addfile(ud)
    elif kind == "group-writable":
        gw = tarfile.TarInfo("app/writable.txt"); gw.mode = 0o664; gw_data = b"hi"; gw.size = 2
        tf.addfile(gw, io.BytesIO(gw_data))
    elif kind == "world-writable-dir":
        wd = tarfile.TarInfo("app/wdir"); wd.type = tarfile.DIRTYPE; wd.mode = 0o777
        tf.addfile(wd)
PY
    bash "$REPO/vmtest/make-kids-update.sh" --tarball "$tb" --key "$W/key.pem" >/dev/null || return 1
    echo "$d"
}
B_HL=$(make_custom_tar_build 8.3.0 cccccccccccccccccccccccccccccccccccccccc hardlink) || bad "C1 build hardlink fixture"
bash "$UPDATE" install "$B_HL" >/dev/null 2>&1; check "C1 tarball with hardlink member: refused" 2 "$?"
B_TFI=$(make_custom_tar_build 8.4.0 dddddddddddddddddddddddddddddddddddddddd fifo) || bad "C1 build fifo fixture"
bash "$UPDATE" install "$B_TFI" >/dev/null 2>&1; check "C1 tarball with FIFO member: refused" 2 "$?"
B_SU=$(make_custom_tar_build 8.5.0 eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee setuid) || bad "C1 build setuid fixture"
bash "$UPDATE" install "$B_SU" >/dev/null 2>&1; check "C1 tarball with unexpected setuid file: refused" 2 "$?"
B_UD=$(make_custom_tar_build 8.6.0 ffffffffffffffffffffffffffffffffffffffff unreadable-dir) || bad "C1 build unreadable-dir fixture"
bash "$UPDATE" install "$B_UD" >/dev/null 2>&1; check "C1 unreadable dir failing tree scan: refused" 2 "$?"
B_GW=$(make_custom_tar_build 8.7.0 1212121212121212121212121212121212121212 group-writable) || bad "C10 build group-writable fixture"
bash "$UPDATE" install "$B_GW" >/dev/null 2>&1; check "C10 tarball with group-writable file: refused" 2 "$?"
B_WD=$(make_custom_tar_build 8.8.0 2323232323232323232323232323232323232323 world-writable-dir) || bad "C10 build world-writable-dir fixture"
bash "$UPDATE" install "$B_WD" >/dev/null 2>&1; check "C10 tarball with world-writable dir: refused" 2 "$?"
out=$(KIDS_TEST_UNPRIVILEGED= bash "$UPDATE" install "$B_SYMTGT" 2>&1); rc=$?
check "C10 non-root extracted tree without test bypass: refused" 2 "$rc"
grep -q 'post-extract tree verification' <<< "$out" && ok "C10 non-root tree refused at post-extract tree verification" || bad "C10 non-root output: $out"
check "C1 after all refusals 8.0.0 still runs" "8.0.0 8888888" "$(jq -r '"\(.version) \(.commit[0:7])"' "$APP_PARENT/app/build-info.json")"

# C9: planted Python modules in caller's cwd or PYTHONPATH must never load.
POISON=$W/poison-cwd; mkdir -p "$POISON"
printf 'open("%s", "w").write("loaded")\nraise SystemExit(99)\n' "$W/poisoned-tarfile" > "$POISON/tarfile.py"
printf 'open("%s", "w").write("loaded")\nraise SystemExit(99)\n' "$W/poisoned-yaml" > "$POISON/yaml.py"
(cd "$POISON" && PYTHONPATH="$POISON" bash "$UPDATE" install "$B_SYMTGT") >/dev/null 2>&1; rc=$?
check "C9 kids-app-update ignores planted tarfile.py in caller cwd and PYTHONPATH" 0 "$rc"
[ ! -e "$W/poisoned-tarfile" ] && ok "C9 planted tarfile.py was never imported" || bad "C9 planted tarfile.py WAS IMPORTED!"
# Put 8.0.0 back so subsequent checks stay consistent.
bash "$UPDATE" install "$B8" >/dev/null 2>&1 || true

kill "$LOOP_PID" 2>/dev/null; wait "$LOOP_PID" 2>/dev/null; LOOP_PID=""
pkill -u "$(id -u)" -f "^$APP_PARENT/app" 2>/dev/null

# ── TC-2381: the image partition and the GRUB entry ─────────────────────────
IMG="$KIDS/kids-image.sh"
export KIDS_TEST_IMAGE_UUID=0123-ABCD KIDS_TEST_IMAGE_PARTN=3
mkdir -p "$KIDS_ROOT/var/lib/kids-image" "$KIDS_ROOT/etc"
echo "kids-kiosk" > "$KIDS_ROOT/etc/hostname"
GS=$KIDS_ROOT/etc/grub.d/42_kids_reinstall
bash "$IMG" grub >/dev/null 2>&1; check "grub with no image: succeeds" 0 "$?"
[ ! -e "$GS" ] && ok "grub with no image writes no entry" || bad "an entry was written with no image"
bash "$IMG" reflash --yes >/dev/null 2>&1; check "reflash with no image: refused" 2 "$?"

ISO=$W/kids.iso
if command -v xorriso >/dev/null && command -v python3 >/dev/null; then
    mkdir -p "$W/isoroot/nocloud-reinstall" "$W/isoroot/casper"
    python3 "$REPO/vmtest/lib/kids_reinstall_seed.py" "$KIDS/user-data" "$W/isoroot/nocloud-reinstall/user-data"
    cp "$KIDS/meta-data" "$W/isoroot/nocloud-reinstall/meta-data"
    printf 'kernel' > "$W/isoroot/casper/vmlinuz"
    printf 'initrd' > "$W/isoroot/casper/initrd"
    xorriso -as mkisofs -quiet -R -o "$ISO" "$W/isoroot" 2>/dev/null
    # Bad ISO 1: no reinstall seed at all.
    mkdir -p "$W/isonoseed"; echo hi > "$W/isonoseed/readme.txt"
    xorriso -as mkisofs -quiet -R -o "$W/noseed.iso" "$W/isonoseed" 2>/dev/null
    # Bad ISO 2: carries the destructive pinned seed (preserve: false) under nocloud-reinstall.
    mkdir -p "$W/isowipe/nocloud-reinstall" "$W/isowipe/casper"
    cp "$KIDS/user-data" "$W/isowipe/nocloud-reinstall/user-data"
    cp "$KIDS/meta-data" "$W/isowipe/nocloud-reinstall/meta-data"
    printf 'kernel' > "$W/isowipe/casper/vmlinuz"
    printf 'initrd' > "$W/isowipe/casper/initrd"
    xorriso -as mkisofs -quiet -R -o "$W/wipe.iso" "$W/isowipe" 2>/dev/null
    # Bad ISO 3: valid seed but missing /casper/vmlinuz.
    mkdir -p "$W/isonoboot/nocloud-reinstall" "$W/isonoboot/casper"
    cp "$W/isoroot/nocloud-reinstall/user-data" "$W/isonoboot/nocloud-reinstall/"
    cp "$W/isoroot/nocloud-reinstall/meta-data" "$W/isonoboot/nocloud-reinstall/"
    printf 'initrd' > "$W/isonoboot/casper/initrd"
    xorriso -as mkisofs -quiet -R -o "$W/noboot.iso" "$W/isonoboot" 2>/dev/null
    # SIM ISO: hostname kids-kiosk-vmtest (must work on a SIM host and fail on prod).
    mkdir -p "$W/isosim/nocloud-reinstall" "$W/isosim/casper"
    sed 's/hostname: kids-kiosk$/hostname: kids-kiosk-vmtest/' "$KIDS/user-data" > "$W/sim-pinned.yaml"
    python3 "$REPO/vmtest/lib/kids_reinstall_seed.py" "$W/sim-pinned.yaml" "$W/isosim/nocloud-reinstall/user-data"
    sed 's/local-hostname: kids-kiosk$/local-hostname: kids-kiosk-vmtest/' "$KIDS/meta-data" > "$W/isosim/nocloud-reinstall/meta-data"
    printf 'kernel' > "$W/isosim/casper/vmlinuz"
    printf 'initrd' > "$W/isosim/casper/initrd"
    xorriso -as mkisofs -quiet -R -o "$W/sim.iso" "$W/isosim" 2>/dev/null
else
    head -c 4096 /dev/urandom > "$ISO"
fi
SHA=$(sha256sum "$ISO" | cut -d' ' -f1)
bash "$IMG" install "$ISO" "$(printf '0%.0s' {1..64})" >/dev/null 2>&1; check "an ISO that is not the stated SHA-256: refused" 2 "$?"
[ ! -e "$KIDS_ROOT/var/lib/kids-image/kids-kiosk.iso" ] && ok "and nothing is copied" || bad "a refused ISO was copied"
if [ -f "$W/noseed.iso" ]; then
    SHA_NOSEED=$(sha256sum "$W/noseed.iso" | cut -d' ' -f1)
    bash "$IMG" install "$W/noseed.iso" "$SHA_NOSEED" >/dev/null 2>&1
    check "M3 ISO without /nocloud-reinstall/user-data: refused" 2 "$?"
    SHA_WIPE=$(sha256sum "$W/wipe.iso" | cut -d' ' -f1)
    bash "$IMG" install "$W/wipe.iso" "$SHA_WIPE" >/dev/null 2>&1
    check "M3 ISO with non-preserving reinstall seed: refused" 2 "$?"
    SHA_NOBOOT=$(sha256sum "$W/noboot.iso" | cut -d' ' -f1)
    bash "$IMG" install "$W/noboot.iso" "$SHA_NOBOOT" >/dev/null 2>&1
    check "C2 ISO missing /casper/vmlinuz: refused" 2 "$?"
    KIDS_TEST_IMAGE_PARTN=4 bash "$IMG" install "$ISO" "$SHA" >/dev/null 2>&1
    check "C2 ISO whose preserved partition number disagrees with image partition: refused" 2 "$?"
    SHA_SIM=$(sha256sum "$W/sim.iso" | cut -d' ' -f1)
    bash "$IMG" install "$W/sim.iso" "$SHA_SIM" >/dev/null 2>&1
    check "C3 SIM ISO refused on production hostname" 2 "$?"
    # Without xorriso on PATH, install must refuse rather than accept by checksum alone.
    NOXOR_BIN=$W/noxor-bin; mkdir -p "$NOXOR_BIN"
    for cmd in bash sh cat cp mv rm mkdir dirname basename stat df sync sha256sum cut grep findmnt install chmod printf head tail tr python3 flock mktemp; do
        p=$(command -v "$cmd" 2>/dev/null) && ln -sf "$p" "$NOXOR_BIN/$cmd"
    done
    PATH="$NOXOR_BIN" bash "$IMG" install "$ISO" "$SHA" >/dev/null 2>&1
    check "M3 install refused when xorriso is unavailable" 2 "$?"
    [ ! -e "$KIDS_ROOT/var/lib/kids-image/kids-kiosk.iso" ] && ok "M3 refused installs leave no ISO on the partition" || bad "M3 refused install left an ISO"
fi
bash "$IMG" install "$ISO" "$SHA" >/dev/null 2>&1; check "the stated ISO installs" 0 "$?"
if [ -d "$POISON" ]; then
    (cd "$POISON" && PYTHONPATH="$POISON" bash "$IMG" install "$ISO" "$SHA") >/dev/null 2>&1; rc=$?
    check "C9 kids-image ignores planted yaml.py in caller cwd and PYTHONPATH" 0 "$rc"
    [ ! -e "$W/poisoned-yaml" ] && ok "C9 planted yaml.py was never imported" || bad "C9 planted yaml.py WAS IMPORTED!"
fi
if [ -f "$W/sim.iso" ]; then
    echo "kids-kiosk-vmtest" > "$KIDS_ROOT/etc/hostname"
    bash "$IMG" install "$W/sim.iso" "$SHA_SIM" >/dev/null 2>&1
    check "C3 SIM ISO installs when kiosk hostname is kids-kiosk-vmtest" 0 "$?"
    echo "kids-kiosk" > "$KIDS_ROOT/etc/hostname"
    bash "$IMG" install "$ISO" "$SHA" >/dev/null 2>&1
fi
check "the partition holds it, byte for byte" "$SHA" "$(sha256sum "$KIDS_ROOT/var/lib/kids-image/kids-kiosk.iso" | cut -d' ' -f1)"
check "the installed ISO is readable by its owner only (it carries Wi-Fi credentials)" 600 "$(stat -c %a "$KIDS_ROOT/var/lib/kids-image/kids-kiosk.iso")"
[ -x "$GS" ] && ok "the GRUB script is written and executable" || bad "no executable $GS"
entry=$(sh "$GS")
grep -q "search --no-floppy --fs-uuid --set=root 0123-ABCD" <<< "$entry" && ok "the entry finds the partition by its UUID" || bad "entry: $entry"
grep -qF 'linux (loop)/casper/vmlinuz iso-scan/filename=/kids-kiosk.iso autoinstall "ds=nocloud;s=/cdrom/nocloud-reinstall/" ---' <<< "$entry" \
    && ok "the entry boots the ISO's reinstall seed, quoted" || bad "kernel line: $entry"
grep -q -- "--id kids-reinstall" <<< "$entry" && ok "the entry has the id reflash chooses" || bad "no id"
grep -qx 'GRUB_DEFAULT=saved' "$KIDS_ROOT/etc/default/grub.d/42-kids-image.cfg" && ok "GRUB_DEFAULT=saved so grub-reboot works" || bad "no GRUB_DEFAULT=saved"
bash "$IMG" reflash >/dev/null 2>&1; check "reflash without --yes: refused" 2 "$?"
bash "$IMG" reflash --yes >/dev/null 2>&1; check "reflash --yes with an image and an entry: proceeds" 0 "$?"
# C12: unique staging path, armed-reflash refusal, and flock serialization.
printf 'sentinel\n' > "$KIDS_ROOT/var/lib/kids-image/kids-kiosk.iso.new"
bash "$IMG" install "$ISO" "$SHA" >/dev/null 2>&1; check "C12 install with pre-existing .new uses unique mktemp staging" 0 "$?"
check "C12 unique staging does not clobber a fixed .new path" "sentinel" "$(cat "$KIDS_ROOT/var/lib/kids-image/kids-kiosk.iso.new" 2>/dev/null || echo gone)"
rm -f "$KIDS_ROOT/var/lib/kids-image/kids-kiosk.iso.new"
leftover=$(find "$KIDS_ROOT/var/lib/kids-image" -maxdepth 1 -name 'kids-kiosk.iso.new.*' 2>/dev/null)
check "C12 install leaves no .new.* staging file behind" "" "$leftover"
mkdir -p "$KIDS_ROOT/boot/grub"
printf '# GRUB Environment Block\nnext_entry=kids-reinstall\n' > "$KIDS_ROOT/boot/grub/grubenv"
bash "$IMG" install "$ISO" "$SHA" >/dev/null 2>&1; check "C12 install refused while kids-reinstall is armed in GRUB" 2 "$?"
rm -f "$KIDS_ROOT/boot/grub/grubenv"
mkdir -p "$KIDS_ROOT/run"
exec 7>"$KIDS_ROOT/run/kids-image.lock"
flock -x 7
bash "$IMG" install "$ISO" "$SHA" 7>&- >/dev/null 2>&1 &
LOCK_BG=$!
sleep 0.4
kill -0 "$LOCK_BG" 2>/dev/null && ok "C12 concurrent install blocks on kids-image.lock" || bad "C12 concurrent install did not block on lock"
exec 7>&-
wait "$LOCK_BG"; check "C12 blocked install completes once lock is released" 0 "$?"
if [ -f "$W/wipe.iso" ]; then
    cp "$W/wipe.iso" "$KIDS_ROOT/var/lib/kids-image/kids-kiosk.iso"
    bash "$IMG" reflash --yes >/dev/null 2>&1; check "M3 reflash refuses a staged ISO with a non-preserving seed" 2 "$?"
    cp "$ISO" "$KIDS_ROOT/var/lib/kids-image/kids-kiosk.iso"
    PATH="$NOXOR_BIN" bash "$IMG" reflash --yes >/dev/null 2>&1; check "M3 reflash refuses when xorriso is unavailable" 2 "$?"
fi
rm -f "$KIDS_ROOT/var/lib/kids-image/kids-kiosk.iso"
bash "$IMG" grub >/dev/null 2>&1
[ ! -e "$GS" ] && ok "with the image gone, grub removes the entry" || bad "a stale entry was left"
KIDS_TEST_IMAGE_UUID='x;y' bash "$IMG" install "$ISO" "$SHA" >/dev/null 2>&1; check "an unreadable partition UUID: refused" 2 "$?"

# ── TC-2382: the hub side, against stub ssh and scp ──────────────────────────
STUB=$W/stub; mkdir -p "$STUB"
cat > "$STUB/ssh" <<'EOF'
#!/bin/bash
# Drop ssh's options, then answer the kiosk's commands from STUB_* variables.
while [ $# -gt 0 ]; do case "$1" in -o|-i) shift 2 ;; -*) shift ;; *) break ;; esac; done
target=$1; shift; echo "ssh $target $*" >> "$STUB_LOG"
case "$*" in
    "mktemp -d /tmp/kids-push.XXXXXX") echo /tmp/kids-push.abc123 ;;
    *kids-app-update\ install*) echo "kids-app-update: installed"; echo "kids-app-update: running ${STUB_RUNNING:-1.0.0 1111111} (pid 42)" ;;
    *kids-image\ reflash*) [ -n "${STUB_REFLASH_OUT:-}" ] && printf '%s\n' "$STUB_REFLASH_OUT"; exit "${STUB_REFLASH_RC:-0}" ;;
    *) : ;;
esac
EOF
printf '#!/bin/bash\necho "scp $*" >> "$STUB_LOG"\n' > "$STUB/scp"; chmod +x "$STUB/ssh" "$STUB/scp"
export KIDS_PUSH_SSH=$STUB/ssh KIDS_PUSH_SCP=$STUB/scp STUB_LOG=$W/stub.log
PUSH="$KIDS/kids-push.sh"
: > "$STUB_LOG"
bash "$PUSH" app --host kiosk.example.invalid --dir "$B1" >/dev/null 2>&1; check "push: the build reported running is the one pushed" 0 "$?"
grep -q "scp .*update-linux-x64.json .*update-linux-x64.json.sig .*ottertube-1111111-linux-x64.tar.gz kidsops@kiosk.example.invalid:/tmp/kids-push.abc123/" "$STUB_LOG" \
    && ok "push copies the manifest, its signature and the tarball" || bad "scp: $(grep scp "$STUB_LOG")"
grep -q "sudo -n /usr/local/sbin/kids-app-update install /tmp/kids-push.abc123" "$STUB_LOG" && ok "push installs through sudo" || bad "no install call"
grep -q "rm -rf -- /tmp/kids-push.abc123" "$STUB_LOG" && ok "push removes its remote folder" || bad "no cleanup"
STUB_RUNNING="0.9.0 0000000" bash "$PUSH" app --host kiosk.example.invalid --dir "$B1" >/dev/null 2>&1
check "push: another build reported running is a failure" 1 "$?"
bash "$PUSH" app --host -oProxyCommand=x --dir "$B1" >/dev/null 2>&1; check "push: a host that would be an ssh option is refused" 2 "$?"
bash "$PUSH" reflash --host kiosk.example.invalid >/dev/null 2>&1; check "push: reflash without --yes is refused" 2 "$?"
REFLASH_ARMED="kids-image: GRUB armed for one-shot reinstall (kids-reinstall)"
! grep -q 'rebooting' "$IMG" && ok "C6 kids-image.sh does not claim rebooting before systemctl reboot" || bad "C6 kids-image.sh still prints rebooting before reboot"
out=$(STUB_REFLASH_RC=0 STUB_REFLASH_OUT="$REFLASH_ARMED" bash "$PUSH" reflash --host kiosk.example.invalid --yes 2>&1); rc=$?
check "C14 push: reflash exit 0 with armed ack succeeds" 0 "$rc"
grep -q 'rebooting' <<< "$out" && ok "C14 push: exit 0 with armed ack confirms rebooting" || bad "C14 exit 0 output: $out"
out=$(STUB_REFLASH_RC=255 STUB_REFLASH_OUT="$REFLASH_ARMED" bash "$PUSH" reflash --host kiosk.example.invalid --yes 2>&1); rc=$?
check "push: reflash counts the dropped connection of the reboot as done once armed" 0 "$rc"
grep -q 'GRUB armed, reboot unconfirmed' <<< "$out" && ! grep -qi 'rebooting' <<< "$out" \
    && ok "C14 push: exit 255 after armed ack reports GRUB armed, reboot unconfirmed without claiming rebooting" || bad "C14 exit 255 output: $out"
STUB_REFLASH_RC=255 STUB_REFLASH_OUT="" bash "$PUSH" reflash --host kiosk.example.invalid --yes >/dev/null 2>&1
check "M6 push: SSH disconnect without armed confirmation is a failure" 1 "$?"
STUB_REFLASH_RC=0 STUB_REFLASH_OUT="" bash "$PUSH" reflash --host kiosk.example.invalid --yes >/dev/null 2>&1
check "M6 push: exit 0 without armed confirmation is a failure" 1 "$?"
out=$(STUB_REFLASH_RC=1 STUB_REFLASH_OUT="$REFLASH_ARMED"$'\n'"kids-image: FAILED: systemctl reboot" bash "$PUSH" reflash --host kiosk.example.invalid --yes 2>&1); rc=$?
check "C6 push: armed then reboot-failed exits non-zero" 1 "$rc"
! grep -qi 'rebooting' <<< "$out" && grep -q 'reboot failed' <<< "$out" \
    && ok "C6 push: armed then reboot-failed reports failure without claiming rebooting" || bad "C6 output: $out"
STUB_REFLASH_RC=2 STUB_REFLASH_OUT="kids-image: REFUSED: no image" bash "$PUSH" reflash --host kiosk.example.invalid --yes >/dev/null 2>&1
check "M6 push: kiosk refusal preserves exit 2" 2 "$?"
: > "$STUB_LOG"
bash "$PUSH" image --host kiosk.example.invalid --iso "$ISO" >/dev/null 2>&1; check "push: an image is sent" 0 "$?"
grep -q "kids-image install /tmp/kids-push.abc123/kids.iso $SHA" "$STUB_LOG" && ok "push: the image goes with its SHA-256" || bad "image call: $(cat "$STUB_LOG")"

echo "$PASS PASS  $FAIL FAIL"
echo "FAILURES=$FAIL"
[ "$FAIL" -eq 0 ]
