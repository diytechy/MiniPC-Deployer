#!/bin/bash
# kids-app-update.sh — install a new OtterTube build on the KIDS KIOSK, pushed
# from the hub over SSH (HomeHub open-items A80, 2026-12-03). Implements:
# SR-208, LLR-1850, LLR-1851.
#
# Installed as /usr/local/sbin/kids-app-update and run as root through sudo by
# the operator account (kidsops), which kids-push.sh reaches over SSH. It never
# fetches anything: the three files it reads were copied onto the kiosk first.
#
# Contract:
#   Inputs:  install <dir>   <dir> holds update-linux-x64.json, its .sig and the
#                            tarball the manifest names
#            status          prints the installed and the running build
#            rollback        puts the previous build (app.old) back
#   Outputs: one line `kids-app-update: running <version> <commit7>` on success
#   Config:  KIDS_UPDATE_PUBKEY in /etc/kids-kiosk/kids.env: the OtterTube
#            update-signing key's public half, an ed25519 SPKI as base64 (the
#            same value OtterTube's desktop/src/main/update-key.ts carries)
#   Exit:    0 installed and running; 2 refused (nothing changed); 3 installed
#            but the new build was not seen running (it stays installed, and
#            `rollback` puts the old one back); 1 an unexpected failure
#
# THE CHECKS, IN ORDER, each refusing with nothing changed:
#   1. a key is configured (none: refuse; this fails closed, like OtterTube's
#      own update check with no key built in);
#   2. the .sig is that key's ed25519 signature of the manifest's EXACT bytes,
#      checked BEFORE anything in the manifest is read;
#   3. the manifest is schema 1, product OtterTube, a 40-hex commit, not dirty,
#      and names `ottertube-<commit7>-linux-x64.tar.gz` for its own commit;
#   4. the tarball's size and SHA-256 equal the manifest's;
#   5. every tar entry lies under app/ (no absolute path, no `..`);
#   6. after unpacking into a staging folder: app/ottertube-desktop is
#      executable and app/chrome-sandbox is setuid root (Electron's only
#      sandbox on Ubuntu 24.04), and app/build-info.json names the commit.
# Then the swap: app -> app.old (the one rollback), staging -> app, each a
# rename on the same filesystem. Then OtterTube is stopped; the session's app
# loop (kids-app-loop.sh) starts the new one, and this waits for a process
# whose executable is the installed path.
set -u

ROOT=${KIDS_ROOT:-}                                  # tests point this at a scratch tree
ENV_FILE=${KIDS_ENV_FILE:-$ROOT/etc/kids-kiosk/kids.env}
APP_PARENT=${KIDS_APP_PARENT:-$ROOT/opt/kids-kiosk}
KIOSK_USER=${KIDS_KIOSK_USER:-kiosk}
WAIT_SECS=${KIDS_UPDATE_WAIT_SECS:-60}
MANIFEST_NAME=update-linux-x64.json
MAX_TARBALL_BYTES=$(( 600 * 1024 * 1024 ))

log()    { echo "kids-app-update: $*"; logger -t kids-app-update -- "$*" 2>/dev/null || true; }
refuse() { log "REFUSED: $*"; exit 2; }

# ── pure checks (no side effects; tested directly) ───────────────────────────
valid_pubkey_b64() { [[ "$1" =~ ^[A-Za-z0-9+/]{40,200}={0,2}$ ]]; }
valid_sig_text()   { [[ "$1" =~ ^[A-Za-z0-9+/]{86}==$ ]]; }

# verify_sig <manifest> <sigfile> <pubkey-b64>: 0 only for a good signature.
verify_sig() {
    local manifest=$1 sigfile=$2 key=$3 tmp sigtext rc
    sigtext=$(tr -d '\r\n' < "$sigfile" 2>/dev/null) || return 1
    valid_sig_text "$sigtext" || return 1
    valid_pubkey_b64 "$key" || return 1
    tmp=$(mktemp -d) || return 1
    { echo "-----BEGIN PUBLIC KEY-----"; echo "$key"; echo "-----END PUBLIC KEY-----"; } > "$tmp/key.pem"
    printf '%s' "$sigtext" | base64 -d > "$tmp/sig.bin" 2>/dev/null || { rm -rf "$tmp"; return 1; }
    openssl pkeyutl -verify -pubin -inkey "$tmp/key.pem" -rawin -in "$manifest" -sigfile "$tmp/sig.bin" >/dev/null 2>&1
    rc=$?
    rm -rf "$tmp"
    return $rc
}

# manifest_problem <manifest>: prints nothing for a good manifest, else why.
manifest_problem() {
    jq -r '
      if type != "object" then "not an object"
      elif .schema != 1 then "schema"
      elif .product != "OtterTube" then "product"
      elif (.version | type) != "string" or (.version | test("^[0-9]{1,6}\\.[0-9]{1,6}\\.[0-9]{1,6}$") | not) then "version"
      elif (.commit | type) != "string" or (.commit | test("^[0-9a-f]{40}$") | not) then "commit"
      elif .dirty != false then "dirty"
      elif (.size | type) != "number" or .size < 1 or .size != (.size | floor) then "size"
      elif (.sha256 | type) != "string" or (.sha256 | test("^[0-9a-f]{64}$") | not) then "sha256"
      elif .file != ("ottertube-" + .commit[0:7] + "-linux-x64.tar.gz") then "file"
      else empty end' "$1" 2>/dev/null || echo "not JSON"
}

# tar_entries_ok <tarball>: enforce archive path & member policy BEFORE root
# extraction — every member is app or under app/ (no absolute path, no '..'),
# only regular files, directories and internal symlinks are allowed (no
# hardlinks, devices or FIFOs), no file or directory is group/world-writable,
# and only app/chrome-sandbox may be setuid.
tar_entries_ok() {
    local tb=$1
    case "$tb" in /*) ;; *) tb="$PWD/$tb" ;; esac
    (cd / && python3 -I - "$tb" <<'PY' >/dev/null 2>&1
import posixpath, sys, tarfile

def fail():
    sys.exit(1)

try:
    with tarfile.open(sys.argv[1], "r:gz") as tf:
        members = tf.getmembers()
except Exception:
    fail()

if not members:
    fail()

for m in members:
    raw = m.name
    if not raw or raw.startswith("/") or "\\" in raw:
        fail()
    parts = [p for p in raw.split("/") if p != ""]
    if not parts or parts[0] != "app" or ".." in parts or "." in parts:
        fail()
    norm = "/".join(parts)
    if m.isdir():
        if m.mode & 0o6022:
            fail()
    elif m.isreg():
        if m.mode & 0o022:
            fail()
        if norm == "app/chrome-sandbox":
            if m.mode & 0o2000:
                fail()
        elif m.mode & 0o6000:
            fail()
    elif m.issym():
        target = m.linkname
        if not target or target.startswith("/") or "\\" in target:
            fail()
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(norm), target))
        if resolved != "app" and not resolved.startswith("app/"):
            fail()
    else:
        fail()
PY
    )
}

# sandbox_ok <app dir>: chrome-sandbox setuid and root-owned. A test against a
# scratch tree cannot make a root-owned file, so KIDS_TEST_UNPRIVILEGED (honoured
# only with KIDS_ROOT set) checks the setuid bit alone.
sandbox_ok() {
    local s=$1/chrome-sandbox
    [ ! -L "$s" ] && [ -f "$s" ] && [ -u "$s" ] || return 1
    if [ -n "$ROOT" ] && [ -n "${KIDS_TEST_UNPRIVILEGED:-}" ]; then return 0; fi
    [ "$(stat -c %u "$s")" = 0 ]
}

# verify_extracted_tree <dir>: walk the extracted app/ tree strictly (any error
# aborts the scan), verifying only dirs/regular files/internal symlinks exist,
# nothing is group- or world-writable, only chrome-sandbox carries a setuid bit,
# and every path is root-owned (skipped only with KIDS_ROOT + KIDS_TEST_UNPRIVILEGED).
verify_extracted_tree() {
    local target=$1 require_root=1
    case "$target" in /*) ;; *) target="$PWD/$target" ;; esac
    if [ -n "$ROOT" ] && [ -n "${KIDS_TEST_UNPRIVILEGED:-}" ]; then require_root=0; fi
    (cd / && python3 -I - "$target" "$require_root" <<'PY' >/dev/null 2>&1
import os, stat, sys

root = os.path.realpath(sys.argv[1])
require_root = sys.argv[2] == "1"
if not os.path.isdir(root):
    sys.exit(1)

def onerror(_err):
    sys.exit(1)

def check_entry(path, rel):
    try:
        st = os.lstat(path)
    except OSError:
        sys.exit(1)
    if require_root and (st.st_uid != 0 or st.st_gid != 0):
        sys.exit(1)
    mode = st.st_mode
    if stat.S_ISDIR(mode):
        if mode & 0o6022:
            sys.exit(1)
    elif stat.S_ISREG(mode):
        if mode & 0o022:
            sys.exit(1)
        if rel == "chrome-sandbox":
            if mode & 0o2000:
                sys.exit(1)
        elif mode & 0o6000:
            sys.exit(1)
    elif stat.S_ISLNK(mode):
        resolved = os.path.realpath(path)
        if resolved != root and not resolved.startswith(root + os.sep):
            sys.exit(1)
    else:
        sys.exit(1)

check_entry(root, ".")
for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=onerror):
    for name in dirnames + filenames:
        full = os.path.join(dirpath, name)
        rel = os.path.relpath(full, root)
        check_entry(full, rel)
PY
    )
}

STAGE_DIR=""
cleanup_stage() {
    if [ -n "${STAGE_DIR:-}" ]; then
        chmod -R u+rwx -- "$STAGE_DIR" 2>/dev/null || true
        rm -rf -- "$STAGE_DIR"
    fi
}

# stage_upload_file <dir> <name> <dst> <max_bytes> <label>: pin <dir> with
# O_DIRECTORY|O_NOFOLLOW, open <name> once relative to that dir fd with
# O_NOFOLLOW|O_NONBLOCK, validate the opened descriptor with fstat (regular
# file within cap), and copy directly from that fd into the root-only staging
# folder. No pathname is reopened or pre-checked outside the pinned fd.
stage_upload_file() {
    local dir=$1 name=$2 dst=$3 max=$4 label=$5
    case "$dir" in /*) ;; *) dir="$PWD/$dir" ;; esac
    case "$dst" in /*) ;; *) dst="$PWD/$dst" ;; esac
    (cd / && python3 -I - "$dir" "$name" "$dst" "$max" <<'PY' >/dev/null 2>&1
import os, stat, sys

dir_path, name, dst_path, max_bytes = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
if "/" in name or name in ("", ".", ".."):
    sys.exit(2)

dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
dir_fd = os.open(dir_path, dir_flags)
try:
    if not stat.S_ISDIR(os.fstat(dir_fd).st_mode):
        sys.exit(2)
    src_fd = os.open(name, file_flags, dir_fd=dir_fd)
    try:
        st = os.fstat(src_fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            sys.exit(2)
        out_fd = os.open(dst_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            total = 0
            while True:
                chunk = os.read(src_fd, 65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    sys.exit(2)
                view = memoryview(chunk)
                while view:
                    n = os.write(out_fd, view)
                    view = view[n:]
        finally:
            os.close(out_fd)
    finally:
        os.close(src_fd)
finally:
    os.close(dir_fd)
PY
    ) || refuse "cannot stage $label (must be a regular file within size cap in a non-symlink directory)"
}

installed_line() {  # <app dir>
    local bi=$1/build-info.json
    [ -r "$bi" ] || { echo "none"; return; }
    jq -r '"\(.version // "?") \((.commit // "?")[0:7])"' "$bi" 2>/dev/null || echo "unreadable"
}

# running_pid: the pid of an OtterTube process whose executable IS the
# installed path. An old process's executable reads as app.old/... after the
# swap, because the rename moved the file it runs. (pgrep -x cannot name it:
# the kernel keeps 15 characters of a process name, and this one is 17.)
running_pid() {
    local exe=$APP_PARENT/app/ottertube-desktop p
    for p in $(pgrep -u "$KIOSK_USER" 2>/dev/null); do
        [ "$(readlink "/proc/$p/exe" 2>/dev/null)" = "$exe" ] && { echo "$p"; return 0; }
    done
    return 1
}

# stop_app: every kiosk-user process running an ottertube-desktop binary (the
# main process and Electron's helpers); kids-app-loop.sh starts the new one.
stop_app() {
    local p
    for p in $(pgrep -u "$KIOSK_USER" 2>/dev/null); do
        case "$(readlink "/proc/$p/exe" 2>/dev/null)" in
            "$APP_PARENT"/app/ottertube-desktop|"$APP_PARENT"/app.old/ottertube-desktop|"$APP_PARENT"/app.bad/ottertube-desktop)
                kill "$p" 2>/dev/null || true ;;
        esac
    done
}

read_pubkey() {
    local KIDS_UPDATE_PUBKEY=''
    # shellcheck source=/dev/null
    [ -r "$ENV_FILE" ] && . "$ENV_FILE"
    printf '%s' "$KIDS_UPDATE_PUBKEY"
}

# ── verbs ─────────────────────────────────────────────────────────────────────
do_install() {
    local dir=${1:-} manifest sig key problem file tarball size sha stage commit want extra
    [ -n "$dir" ] && [ -d "$dir" ] || refuse "no such directory: '${dir}'"
    key=$(read_pubkey)
    [ -n "$key" ] || refuse "no KIDS_UPDATE_PUBKEY in $ENV_FILE - nothing can be verified, so nothing is installed"
    valid_pubkey_b64 "$key" || refuse "KIDS_UPDATE_PUBKEY is not a base64 key"

    # Stage untrusted inputs into a root-owned 0700 folder BEFORE verifying, so
    # signature, manifest parsing, hash check, tar listing and extraction all
    # read the exact same private copies (no upload-directory TOCTOU).
    stage=$(mktemp -d "$APP_PARENT/.app-stage.XXXXXX") || refuse "cannot make a staging folder in $APP_PARENT"
    chmod 0700 "$stage" || { rm -rf "$stage"; refuse "cannot lock staging folder permissions"; }
    STAGE_DIR=$stage
    trap cleanup_stage EXIT

    manifest=$stage/$MANIFEST_NAME; sig=$stage/$MANIFEST_NAME.sig
    stage_upload_file "$dir" "$MANIFEST_NAME" "$manifest" 16384 "$MANIFEST_NAME"
    stage_upload_file "$dir" "$MANIFEST_NAME.sig" "$sig" 1024 "$MANIFEST_NAME.sig"

    verify_sig "$manifest" "$sig" "$key" || refuse "the manifest's signature does not verify against KIDS_UPDATE_PUBKEY"
    problem=$(manifest_problem "$manifest")
    [ -z "$problem" ] || refuse "the manifest is not a Linux OtterTube manifest ($problem)"
    file=$(jq -r .file "$manifest"); size=$(jq -r .size "$manifest"); sha=$(jq -r .sha256 "$manifest")
    commit=$(jq -r .commit "$manifest")
    [ "$size" -le "$MAX_TARBALL_BYTES" ] || refuse "the manifest's size is over the cap"
    tarball=$stage/$file
    stage_upload_file "$dir" "$file" "$tarball" "$size" "$file"
    [ "$(stat -c %s "$tarball")" = "$size" ] || refuse "$file is not the manifest's size"
    [ "$(sha256sum "$tarball" | cut -d' ' -f1)" = "$sha" ] || refuse "$file does not match the manifest's SHA-256"
    tar_entries_ok "$tarball" || refuse "$file violates archive path or member policy"

    mkdir -m 0755 "$stage/extract" || refuse "cannot create extraction folder in $stage"
    # --no-same-owner ensures root owns every extracted entry (never an archived
    # non-root uid); -p preserves executable bits and chrome-sandbox's 4755
    # setuid bit, while tar_entries_ok and verify_extracted_tree refuse any
    # group/world-writable path or unexpected setuid/setgid bit.
    tar --no-same-owner -xpzf "$tarball" -C "$stage/extract" 2>/dev/null || refuse "$file did not unpack"
    [ -d "$stage/extract/app" ] || refuse "$file did not unpack an app/ directory"
    extra=$(find "$stage/extract" -mindepth 1 -maxdepth 1 ! -name app 2>/dev/null) || refuse "failed to inspect extraction directory"
    [ -z "$extra" ] || refuse "$file unpacked unexpected top-level entries"
    verify_extracted_tree "$stage/extract/app" || refuse "$file failed post-extract tree verification"
    [ ! -L "$stage/extract/app/ottertube-desktop" ] && [ -f "$stage/extract/app/ottertube-desktop" ] && [ -x "$stage/extract/app/ottertube-desktop" ] \
        || refuse "the build has no executable app/ottertube-desktop"
    sandbox_ok "$stage/extract/app" || refuse "app/chrome-sandbox is not setuid root - Electron would refuse to start"
    [ ! -L "$stage/extract/app/build-info.json" ] && [ -f "$stage/extract/app/build-info.json" ] \
        || refuse "app/build-info.json is missing or not a regular file"
    want=$(jq -r '.commit // empty' "$stage/extract/app/build-info.json" 2>/dev/null)
    [ "$want" = "$commit" ] || refuse "app/build-info.json names commit '${want:-none}', the manifest '$commit'"

    # The swap. app.old is the one rollback; an older app.old goes first.
    rm -rf "$APP_PARENT/app.old"
    if [ -d "$APP_PARENT/app" ]; then mv "$APP_PARENT/app" "$APP_PARENT/app.old" || { log "FAILED: could not move app aside"; exit 1; }; fi
    if ! mv "$stage/extract/app" "$APP_PARENT/app"; then
        [ -d "$APP_PARENT/app.old" ] && mv "$APP_PARENT/app.old" "$APP_PARENT/app"
        log "FAILED: could not move the new build into place; the old one is back"; exit 1
    fi
    log "installed $(installed_line "$APP_PARENT/app") (previous: $(installed_line "$APP_PARENT/app.old"))"
    restart_and_wait
}

restart_and_wait() {
    local i pid
    stop_app
    for (( i = 0; i < WAIT_SECS; i++ )); do
        pid=$(running_pid) && { log "running $(installed_line "$APP_PARENT/app") (pid $pid)"; return 0; }
        sleep 1
    done
    log "NOT SEEN RUNNING after ${WAIT_SECS}s: $(installed_line "$APP_PARENT/app") is installed; is the kiosk session up? ('kids-app-update rollback' restores the previous build)"
    exit 3
}

do_status() {
    local pid
    echo "installed: $(installed_line "$APP_PARENT/app")"
    echo "previous:  $(installed_line "$APP_PARENT/app.old")"
    if pid=$(running_pid); then echo "running:   yes (pid $pid)"; else echo "running:   no"; fi
}

do_rollback() {
    [ -d "$APP_PARENT/app.old" ] || refuse "there is no previous build (app.old) to go back to"
    rm -rf "$APP_PARENT/app.bad"
    mv "$APP_PARENT/app" "$APP_PARENT/app.bad" && mv "$APP_PARENT/app.old" "$APP_PARENT/app" \
        && mv "$APP_PARENT/app.bad" "$APP_PARENT/app.old" || { log "FAILED: rollback could not swap the builds"; exit 1; }
    log "rolled back to $(installed_line "$APP_PARENT/app")"
    restart_and_wait
}

[ "${1:-}" = "--lib" ] && return 0 2>/dev/null
case "${1:-}" in
    install)  shift; do_install "$@" ;;
    status)   do_status ;;
    rollback) do_rollback ;;
    *) echo "usage: kids-app-update install <dir> | status | rollback" >&2; exit 2 ;;
esac
