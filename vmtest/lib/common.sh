#!/usr/bin/env bash
# vmtest/lib/common.sh — shared helpers for the V3 gate scripts.
# Sourced by build-seed.sh, build-repacked-iso.sh and build-wall-seed.sh.
# Not standalone.
#
# TWO IMAGE TARGETS, ONE SET OF HELPERS. This repo builds the hub image
# (stack/autoinstall/) and the wall-panel image (stack/autoinstall/wall/,
# SR-017). They share the NoCloud/CIDATA mechanism, the ephemeral SSH key, the
# repo-into-payload copy and the "assert every substitution applied" discipline
# — so those live here ONCE and both renderers call them. What differs (which
# user-data, which sim hostname, which disk pin, which env file) is the whole
# content of render_seed_tree vs. render_wall_seed_tree; nothing else is forked.

log()  { echo "[vmtest] $*" >&2; }
die()  { echo "[vmtest] FATAL: $*" >&2; exit 1; }

require_cmd() {
    command -v "$1" >/dev/null 2>&1 || die "required command '$1' not found. $2"
}

# shellcheck source=../../scripts/lib/git-worktree.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/scripts/lib/git-worktree.sh"

# validate_autoinstall_yaml FILE — parse the rendered user-data the way
# Subiquity will and refuse to bake a file it would reject.
#
# WHY THIS EXISTS: on the first real boot of the V3 gate the install died at
# "Malformed autoinstall in 'late-commands' section". The cause was one entry
# whose JSON contained ": " (colon-space) — inside a PLAIN YAML scalar that
# parses as a mapping, so the list item became a dict instead of a string.
# Every structural check we had passed, because the text was all PRESENT and
# the file was valid YAML; it was the SHAPE Subiquity wanted that was wrong.
# A whole boot cycle to learn one character of punctuation. Never again:
# parse it here, where it costs a second.
validate_autoinstall_yaml() {
    local f="$1"
    require_cmd python3 "Install it with: sudo apt-get install -y python3 python3-yaml"
    python3 - "$f" <<'PY' || die "autoinstall validation FAILED for $f (see above) — refusing to bake an ISO Subiquity would reject."
import sys, yaml

path = sys.argv[1]
try:
    doc = yaml.safe_load(open(path))
except ImportError:
    sys.exit("PyYAML missing. Install it with: sudo apt-get install -y python3-yaml")
except yaml.YAMLError as e:
    sys.exit(f"user-data is not valid YAML: {e}")

ai = doc.get("autoinstall", doc)
if not isinstance(ai, dict):
    sys.exit("no autoinstall mapping found")

rc = 0

# identity.username must not collide with a user OR GROUP the base system
# already ships. Subiquity runs a bare `useradd <name>`, which creates a
# primary group of the same name; if that group exists useradd exits 9 and the
# install dies in postinstall, AFTER partitioning and installing - i.e. you
# find out late, on real hardware. `operator` cost us exactly that: it is a
# system group (GID 37) on every Debian/Ubuntu box.
SHIPPED = set("""root daemon bin sys adm tty disk lp mail news uucp man proxy
kmem dialout fax voice cdrom floppy tape sudo audio dip www-data backup
operator list irc src shadow utmp video sasl plugdev staff games users
nogroup""".split())
# Prefer the authoritative files when this is a Debian-ish build host.
for f, idx in (("/usr/share/base-passwd/group.master", 0),
               ("/usr/share/base-passwd/passwd.master", 0)):
    try:
        with open(f) as fh:
            SHIPPED |= {ln.split(":")[idx] for ln in fh if ":" in ln}
    except OSError:
        pass

user = (ai.get("identity") or {}).get("username")
if user in SHIPPED:
    print(f"identity.username {user!r} is a user/group the base system already "
          f"ships - `useradd {user}` will exit 9 and the install will die in "
          f"postinstall. Choose a name that is not one of: "
          f"{' '.join(sorted(SHIPPED))}", file=sys.stderr)
    rc = 1
elif not user:
    print("identity.username is missing", file=sys.stderr)
    rc = 1
# Subiquity wants each command to be a string, or a list of strings (argv
# form). A dict here is the colon-space bug and kills the whole install.
for sec in ("early-commands", "late-commands", "error-commands"):
    items = ai.get(sec)
    if not items:
        continue
    for i, item in enumerate(items):
        if isinstance(item, str):
            continue
        if isinstance(item, list) and all(isinstance(x, str) for x in item):
            continue
        rc = 1
        print(f"{sec}[{i}] is a {type(item).__name__}, not a string.", file=sys.stderr)
        if isinstance(item, dict):
            for k in item:
                print(f"    YAML split it at a ': ' here -> {k!r}", file=sys.stderr)
            print("    Fix: make that entry a block scalar (- >-) or quote it.",
                  file=sys.stderr)

if ai.get("version") != 1:
    print(f"autoinstall version is {ai.get('version')!r}, expected 1", file=sys.stderr)
    rc = 1

sys.exit(rc)
PY
    log "autoinstall YAML validated: command sections are well-formed"
}

# assert_storage_pin FILE sim|production — check the disk match STRUCTURALLY.
#
# The grep guards elsewhere in this file read LINES. That was enough while the
# only question was "did the sed bite", and it is not enough for the question
# that actually matters: *what disk will this unattended install wipe?* A
# `model: Virtual_Disk` anywhere in the document — a comment's example, a
# future second storage stanza, a `network:` key that happens to be indented the
# same — satisfies a line-based positive assertion while the REAL pin says
# something else entirely. An adversarial review made exactly that point.
#
# So parse it, walk to autoinstall.storage.layout.match, and judge THAT mapping:
#   sim         -> must be exactly {model: Virtual_Disk}. Only a Hyper-V
#                  synthetic disk reports ID_MODEL=Virtual_Disk, so on real
#                  hardware this matches nothing and the install HALTS. A match
#                  that matches nothing is fail-safe; an ABSENT match is not —
#                  Subiquity then picks by heuristic, and every attached disk,
#                  including a 4 TB library drive, is a candidate.
#   production  -> must have a match, and must NOT be the sim's. A production
#                  stick pinned to Virtual_Disk halts on the real panel with
#                  nothing on screen saying why.
assert_storage_pin() {
    local f="$1" mode="$2"
    require_cmd python3 "Install it with: sudo apt-get install -y python3 python3-yaml"
    python3 - "$f" "$mode" <<'PY' || die "storage pin check FAILED for $f (see above) — refusing to bake an unattended installer whose disk selection is not what this build intends."
import sys, yaml

path, mode = sys.argv[1], sys.argv[2]
ai = yaml.safe_load(open(path))
ai = ai.get("autoinstall", ai)

storage = ai.get("storage") or {}
where = "storage.layout.match"
if isinstance(storage.get("config"), list):
    # An explicit partition list (the kids kiosk, SR-209): the pin is the match
    # of its one disk. More than one disk is a second unpinned wipe target, so
    # it is refused rather than judged disk by disk.
    disks = [a for a in storage["config"] if isinstance(a, dict) and a.get("type") == "disk"]
    if len(disks) != 1:
        sys.exit(f"storage.config declares {len(disks)} disks; this build pins exactly one.")
    match = disks[0].get("match")
    where = "storage.config disk match"
else:
    match = (storage.get("layout") or {}).get("match")

if not isinstance(match, dict) or not match:
    sys.exit(
        "storage.layout has no `match:` mapping. Subiquity would pick the install\n"
        "disk by heuristic and wipe it, unattended — every attached disk is a\n"
        "candidate, including the library and backup drives.")

if mode == "sim":
    if match != {"model": "Virtual_Disk"}:
        sys.exit(
            f"the SIM storage match is {match!r}, expected exactly "
            "{'model': 'Virtual_Disk'}.\n"
            "A sim ISO must be able to select NOTHING BUT a virtual disk: it may end\n"
            "up on a USB stick, and the real panel is one boot away from it.")
elif mode == "production":
    if match.get("model") == "Virtual_Disk":
        sys.exit(
            "a PRODUCTION image is pinned to model: Virtual_Disk — the SIM pin.\n"
            "On the real panel it matches nothing and every install halts with no\n"
            "explanation. This artifact was materialised from a sim source.")
else:
    sys.exit(f"unknown mode {mode!r}")

print(f"storage pin OK ({mode}): {where} = {match}")
PY
    log "storage pin validated structurally ($mode) — not by grep"
}

# assert_build_profile FILE sim|production WHY — check the marker STRUCTURALLY.
#
# BUILD_PROFILE is what late-command 4b reads to decide whether a hub whose
# payload lost its site/ files may finish installing. Both sides of that decision
# used to be checked with `grep -q 'BUILD_PROFILE=production' FILE` — a substring
# search over the WHOLE file, comments included. The tracked user-data explains
# the marker in four lines of prose directly above it, and a hand-edited or
# hand-merged `user-data.filled` can keep every one of those comments while the
# ACTIVE assignment says something else. The production guard would then accept a
# file whose late-command runs as `sim`, and 4b would silently permit exactly the
# missing site/ the guard exists to refuse. (The sim guard has the mirror hole:
# a comment mentioning the production marker refuses a perfectly good sim build.)
# Same lesson, same shape, as assert_storage_pin and autoinstall_hostname: parse
# the document, judge the ACTIVE setting, and require there to be exactly one.
#
# WHY YAML PARSING IS THE WHOLE FIX: yaml.safe_load discards YAML comments
# outright, so what comes back from `late-commands` is only what a shell will
# actually execute. A stray `BUILD_PROFILE=` inside one of those command bodies
# would still be counted — deliberately, because two assignments means the last
# one wins and nobody reading the file can tell which that is.
assert_build_profile() {
    local f="$1" want="$2" why="$3"
    require_cmd python3 "Install it with: sudo apt-get install -y python3 python3-yaml"
    python3 - "$f" "$want" <<'PY' || die "$why"
import re, sys, yaml

path, want = sys.argv[1], sys.argv[2]
ai = yaml.safe_load(open(path))
ai = ai.get("autoinstall", ai)

found = []
for cmd in (ai.get("late-commands") or []):
    if isinstance(cmd, list):
        cmd = " ".join(str(x) for x in cmd)
    if not isinstance(cmd, str):
        continue
    found += re.findall(r"(?<![A-Za-z0-9_])BUILD_PROFILE=([A-Za-z0-9._-]*)", cmd)

if len(found) != 1:
    sys.exit(
        f"expected exactly ONE active BUILD_PROFILE= assignment in "
        f"autoinstall.late-commands; found {len(found)}: {found!r}.\n"
        "Zero means late-command 4b will read an unset variable and its "
        "production refusal cannot fire.\nMore than one means the last "
        "assignment wins and the file no longer says what it does.\n"
        "(Comments do not count and never did — this is the parsed document.)")

if found[0] != want:
    sys.exit(
        f"the ACTIVE BUILD_PROFILE assignment is {found[0]!r}, expected {want!r}.\n"
        "Comments elsewhere in the file that say otherwise are not what runs.")

print(f"BUILD_PROFILE OK ({want}): exactly one active assignment, in late-commands")
PY
    log "BUILD_PROFILE validated structurally ($want) — parsed, not grepped"
}

# autoinstall_hostname FILE — echo autoinstall.identity.hostname from FILE.
#
# PARSED, not grepped, for the same reason assert_storage_pin is: the shipped
# user-data explains the hostname choice in a COMMENT four lines above the
# setting ("HOSTNAME is the ROLE, not the hardware"), and any line-based read is
# one comment edit away from picking up the wrong string. The seed's meta-data
# is written from this value, so a wrong answer means the seed and the installed
# box disagree about what the machine is called.
#
# Dies if the name is missing or is not a plausible hostname — it is about to be
# interpolated into a sed replacement, and a name carrying a delimiter or a `&`
# would corrupt the meta-data silently.
autoinstall_hostname() {
    local f="$1" name
    require_cmd python3 "Install it with: sudo apt-get install -y python3 python3-yaml"
    name="$(python3 - "$f" <<'PY'
import sys, yaml
ai = yaml.safe_load(open(sys.argv[1]))
ai = ai.get("autoinstall", ai)
print(((ai.get("identity") or {}).get("hostname") or "").strip())
PY
)" || die "could not parse $f while reading identity.hostname"
    case "$name" in
        ''|*[!A-Za-z0-9.-]*)
            die "identity.hostname in $f is '$name', which is not a usable hostname." \
                "The seed's meta-data local-hostname/instance-id are written from it." ;;
    esac
    printf '%s' "$name"
}

# compose_escape VALUE — encode VALUE for a compose `.env`, printed on stdout.
#
# Docker Compose interpolates `$VAR` inside .env VALUES, not just in the compose
# file. A bcrypt hash is `$2a$14$<salt><digest>`: `$2a` and `$14` start with
# digits so compose leaves them, but if the salt starts with a LETTER then
# `$<salt><digest>` is a valid identifier and compose replaces the whole thing
# with an empty string. Caddy then gets `$2a$14` and rejects every login, with
# nothing but a "variable is not set" warning to explain it.
#
# Bcrypt salts are base64 `./A-Za-z0-9`, so 52 of 64 possible first characters
# are letters: about 81% of generated hashes break, and WHICH ones changes every
# time they are regenerated. The V3 gate passed once purely because both salts
# happened to start with digits.
#
# Doubling `$` is the fix. Compose collapses `$$` back to one `$`, verified
# end-to-end against `caddy hash-password` output. Single-quoting also works
# UNTIL a value contains a single quote: compose's dotenv parser rejects the
# POSIX `'\''` escape and then fails to read the whole file. `$$` has no such
# hole, so it is used for every value. Also tested and REJECTED: `env_file:`
# (interpolates too) and double quotes (interpolate too).
# NOTE: done with sed, not `${1//$/$$}`. In a bash parameter-expansion
# REPLACEMENT, `$$` expands to the shell's PID — that first draft turned
# `$2a$14$x` into `16892a1689141689x`. In a sed replacement `$` is literal.
compose_escape() {
    printf '%s' "$1" | sed 's/[$]/$$/g'
}

# assert_env_interpolation_safe FILE — refuse to ship a .env compose would eat.
# Text-only, so it needs no docker and runs anywhere: flags any value with a
# `$` that is followed by a letter or underscore and is NOT part of a `$$`.
assert_env_interpolation_safe() {
    local f="$1" bad
    bad=$(grep -nE '^[A-Za-z_][A-Za-z0-9_]*=' "$f" \
          | sed 's/\$\$//g' \
          | grep -E '\$[A-Za-z_]' || true)
    if [ -n "$bad" ]; then
        die "generated .env has value(s) docker compose will silently EAT — a '\$' followed by a letter is read as a variable reference and replaced with nothing:" \
            "$(printf '%s' "$bad" | cut -d= -f1 | tr '\n' ' ')" \
            "Escape them with compose_escape (doubles every \$)."
    fi
    log ".env interpolation-safe: no unescaped \$VAR in any value"
}

# require_writable_output FILE — fail FAST if FILE exists but cannot be
# rewritten.
#
# WHY: on Windows a RUNNING Hyper-V VM holds its attached ISO open, and WSL
# then cannot unlink it. Without this check the build stages the entire
# ~500 MB payload first and only dies four minutes later at `rm -f`, one line
# that scrolls past under xorriso output — so the run looks finished, the ISO
# on disk is silently the OLD one, and the next boot "inexplicably" reproduces
# a bug you just fixed. That happened; hence this.
#
# Opening for append is the discriminator: verified DENIED on a VM-held ISO
# and OK on a free one. It does not truncate, so an aborted build leaves the
# previous ISO intact.
require_writable_output() {
    local f="$1"
    [ -e "$f" ] || return 0
    ( exec 3>>"$f" ) 2>/dev/null && return 0
    die "cannot rewrite $f — another process holds it open." \
        "On Windows this is almost always a RUNNING Hyper-V VM with this ISO still attached." \
        "Turn it off first (elevated):  Stop-VM -Name HomeHub-VMTest -TurnOff -Force" \
        "or build somewhere else:  OUT_DIR=/mnt/d/somewhere-else bash vmtest/build-repacked-iso.sh ..."
}

# require_free_gb DIR GB — abort if the filesystem holding DIR has less than
# GB gigabytes free. Creates DIR first (mkdir -p) so a not-yet-existing output
# dir can still be statted.
require_free_gb() {
    local dir="$1" need_gb="$2" avail_kb avail_gb
    mkdir -p "$dir"
    avail_kb=$(df -Pk "$dir" | awk 'NR==2 {print $4}')
    avail_gb=$(( avail_kb / 1024 / 1024 ))
    if [ "$avail_gb" -lt "$need_gb" ]; then
        die "only ${avail_gb}GB free at '$dir' (need >= ${need_gb}GB). Point" \
            "OUT_DIR/ISO_CACHE_DIR at a roomier volume, e.g.:" \
            "  OUT_DIR=/mnt/d/vmtest-out bash vmtest/build-seed.sh"
    fi
    log "disk check OK: ${avail_gb}GB free at '$dir' (need >= ${need_gb}GB)"
}

# repo_root — resolve the MiniPC-Deployer repo root from this file's location
# (vmtest/lib/common.sh -> two dirs up), regardless of caller's cwd.
repo_root() {
    local here
    here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    (cd "$here/../.." && pwd)
}

# sim_banner NAME — printed at the top of every generated SIM artifact so
# nobody mistakes it for a real credential.
sim_banner() {
    cat <<EOF
# ============================================================================
# SIM / PLACEHOLDER VALUE — generated by vmtest/$1 for the local Hyper-V V3
# gate ONLY. Not a real secret, not reused anywhere, safe to discard with the
# VM. Real materialization for the physical AWOW happens later via
# SECRET_HANDOFF (WI-10.3, RATIFIED 2026-07-25; tooling in HomeHub).
# ============================================================================
EOF
}

# require_iso_tool — pick the ISO writer and export ISO_TOOL. genisoimage first
# (it is what the V3 gate was verified with); xorriso's genisoimage emulation is
# the accepted stand-in on hosts that only ship xorriso.
require_iso_tool() {
    if command -v genisoimage >/dev/null 2>&1; then
        ISO_TOOL="genisoimage"
    elif command -v xorriso >/dev/null 2>&1; then
        ISO_TOOL="xorriso"
    else
        die "need genisoimage or xorriso. Install with: sudo apt-get install -y genisoimage xorriso"
    fi
}

# write_seed_iso SRC_DIR OUT_ISO — burn SRC_DIR as a NoCloud seed ISO.
#
# The volume label MUST be CIDATA: that label is the entire reason the light
# path works without repacking the stock Ubuntu ISO (cloud-init's NoCloud
# datasource auto-detects any attached filesystem labelled CIDATA and reads
# user-data/meta-data from its root). Both image targets use it, which is also
# why each builder writes a DIFFERENTLY-NAMED file — attaching the wrong seed to
# a VM would install the other machine's image, and the label cannot tell them
# apart.
#
# `-rock` vs `-r`, AND WHY THE CHOICE IS NOT COSMETIC (2026-08-04, found by
# BOOTING). Rock Ridge records the staged tree's modes verbatim, and the
# late-command's `cp -a` then reproduces them on /target. That is correct
# behaviour and it is exactly how every hub ISO ever built here shipped
# `/opt/homehub` world-writable: a WSL build stages onto /mnt/c, DrvFs reports
# 0777 for every path on an NTFS mount, `-rock` honestly recorded 0777 and
# `cp -a` honestly copied it. `-r` (rational rock) is mkisofs's answer to the
# same problem — uid/gid 0, read bits set, execute bits normalised and EVERY
# WRITE BIT CLEARED — so it is used exactly when the staging filesystem has
# proven it cannot hold the mode policy normalize_payload_modes applied
# (PAYLOAD_MODE_FIX_AT_ISO, set there). On a filesystem that CAN hold it, `-r`
# would be the wrong tool: it would flatten the 0600 on a staged secret to 0444.
write_seed_iso() {
    local src_dir="$1" out_iso="$2" rock_opt="-rock"
    require_iso_tool
    if [ "${PAYLOAD_MODE_FIX_AT_ISO:-0}" -eq 1 ]; then
        rock_opt="-r"
        log "  mode policy imposed by the ISO writer: -r (rational rock) — uid/gid 0," \
            "no write bit anywhere. The staging filesystem discards chmod, so the tree" \
            "it was burned from cannot carry the policy."
    fi
    log "building $out_iso with $ISO_TOOL (volume label CIDATA, $rock_opt)"
    case "$ISO_TOOL" in
        genisoimage)
            genisoimage -output "$out_iso" -volid CIDATA -joliet "$rock_opt" "$src_dir" >/dev/null
            ;;
        xorriso)
            xorriso -as genisoimage -output "$out_iso" -volid CIDATA -joliet "$rock_opt" "$src_dir" >/dev/null
            ;;
    esac
}

# ensure_sim_ssh_key OUT_DIR — generate (or reuse) the disposable VM-test
# keypair under OUT_DIR/ssh and export SSH_KEY. Reused across re-runs so a
# rebuilt seed still matches a VM installed from the previous one; CLEAN=1 (the
# callers wipe OUT_DIR) forces a fresh pair.
ensure_sim_ssh_key() {
    local out_dir="$1" key="$1/ssh/homehub-vmtest-ed25519"
    require_cmd ssh-keygen "Install with: sudo apt-get install -y openssh-client"
    mkdir -p "$out_dir/ssh"
    chmod 700 "$out_dir/ssh"
    if [ ! -f "$key" ]; then
        log "generating ephemeral SSH keypair for the test VM (not reused anywhere else)"
        ssh-keygen -q -t ed25519 -N "" -C "homehub-vmtest (disposable, V3 gate)" -f "$key"
    else
        log "reusing existing ephemeral SSH keypair at $key (pass --clean to regenerate)"
    fi
    SSH_KEY="$key"   # exported for the caller
}

# copy_repo_into_payload REPO_ROOT PAYLOAD_DIR — materialize the deploy payload.
#
# Both images' late-commands expect the repo tree at the payload root
# (deploy-payload/stack/...).
#
# TRACKED FILES ONLY, VIA `git archive`. This used to be `tar --exclude=.git
# --exclude=vmtest/.out .`, i.e. the whole worktree — which quietly baked every
# GITIGNORED file into an image that is then written to a USB stick. That is not
# theoretical: a review found `stack/provision/.token` (64 bytes, documented as
# non-expiring) inside a freshly built payload, and a dev box that has ever run
# the real stack also has a real `stack/.env` sitting right there. Both would
# have shipped. Ignored means "not part of the deploy unit", and the payload is
# a deploy unit.
#
# IT WAS `git ls-files -z | tar -c --null -T -`, AND THAT TRUSTED THE CHECKOUT.
# `ls-files` supplies NAMES; `tar` then reads the BYTES OUT OF THE WORKTREE. So
# the line endings in the image were whatever this box happened to have on disk,
# and the `.gitattributes` written precisely to govern them — `* text=auto
# eol=lf`, `*.sh text eol=lf` — had no say, because git was not the thing
# producing the content.
#
# BE PRECISE ABOUT WHAT THAT DID AND DID NOT COST, because the first write-up of
# this change overstated it. Checked 2026-09-12: every blob in this repo is LF,
# a correct checkout therefore lands LF, and the payload this repo had already
# built on 2026-09-06 is clean — `deploy-payload/.../wall-sync.sh` carries zero
# CR bytes. Nothing malformed has been shown to ship through this path. What was
# wrong was the DEPENDENCY, not an observed outcome: any checkout that does not
# honour the attributes (`core.autocrlf=true`, an archive unpacked by a tool
# that rewrote endings, or a worktree a script has rewritten in text mode) is
# baked verbatim into a Linux image, and the failure that produces is a shebang
# read as `#!/usr/bin/env python3<CR>` — exec fails with "No such file or
# directory" naming an interpreter that is plainly installed, which is one of
# the harder messages to trace back to a checkout. The wall panel hit exactly
# that on wall-bluetooth-apply on 2026-09-12, through an ad-hoc file copy rather
# than through this path.
#
# `git archive` removes the dependency: git IS the thing producing the content,
# it applies .gitattributes on the way out, and the image becomes a function of
# a revision rather than of the machine that built it.
#
# THE ONE BEHAVIOUR CHANGE, AND IT IS DELIBERATE: `git archive HEAD` emits
# COMMITTED content, so an uncommitted edit to a tracked file no longer ships.
# That is the right rule for a deploy unit — an image should be reproducible
# from a revision — but it is a trap if it happens silently, so a dirty tree is
# named loudly below and the build continues. It is NOT a refusal: this repo is
# developed on Windows and checked out with CRLF, which makes `git status`
# report tracked files as modified when nothing about them changed, so refusing
# on dirt would block builds for the very condition being fixed here.
#
# Nothing the images need is untracked: the SIM `.env`, the materialised `site/`
# files, the container image tars and the OfficeWallNaglight tarballs are all
# staged into the payload AFTER this call, deliberately and one at a time.
#
# The whole-worktree copy stays as a fallback for a non-git export (a source
# tarball), and says loudly what it cannot promise.
copy_repo_into_payload() {
    local repo_root="$1" payload_dir="$2"
    rm -rf "$payload_dir"
    mkdir -p "$payload_dir"

    if command -v git >/dev/null 2>&1 && repo_git "$repo_root" rev-parse --git-dir >/dev/null 2>&1; then
        local n dirty rev
        n=$(repo_git "$repo_root" ls-files | wc -l)
        [ "$n" -gt 0 ] || die "git ls-files returned nothing in $repo_root — refusing to build an empty payload."
        rev="$(repo_git "$repo_root" rev-parse --short HEAD 2>/dev/null || echo unknown)"
        # Name what will NOT ship. See the note above for why this warns rather
        # than refusing: a CRLF checkout reports phantom modifications.
        dirty="$(repo_git "$repo_root" status --porcelain --untracked-files=no 2>/dev/null || true)"
        if [ -n "$dirty" ]; then
            log "WARNING: $repo_root has uncommitted changes to TRACKED files. The payload is"
            log "  built from COMMITTED content ($rev), so these edits will NOT be in the image:"
            printf '%s
' "$dirty" | sed 's/^/    /' | while IFS= read -r line; do log "$line"; done
            log "  (On a CRLF checkout git reports files as modified that are byte-identical in"
            log "   the index; run 'git diff --stat' to tell a real edit from that.)"
        fi
        log "archiving $n TRACKED file(s) at $rev into deploy-payload/ (gitignored files are NOT baked)"
        # `git archive`, NOT `ls-files | tar`: git applies .gitattributes here,
        # which is the only thing that keeps eol=lf true on a Windows checkout.
        repo_git "$repo_root" archive --format=tar HEAD | ( cd "$payload_dir" && tar -x )
    else
        log "WARNING: $repo_root is not a git checkout (or git is absent) — falling back to a"
        log "  WHOLE-WORKTREE copy. Anything gitignored and present will be BAKED INTO THE"
        log "  IMAGE, including stack/.env and stack/provision/.token if they exist here."
        log "  (stack/macgames/site is left out: it may hold the Owner's own game disk images,"
        log "   which never go into an image - SR-179; the folder is re-created on the hub.)"
        ( cd "$repo_root" && tar -c --exclude=.git --exclude=vmtest/.out --exclude=vmtest/.out-wall --exclude=vmtest/.out-kids --exclude=./stack/macgames/site . ) \
            | ( cd "$payload_dir" && tar -x )
    fi
}

# ═══════════════════════════════════════════════════════════════════════════
#  PAYLOAD MODES — the deploy unit's permissions are a BUILD OUTPUT, not
#  whatever the build host's filesystem happened to say.
#
#  FOUND BY BOOTING THE HUB GATE VM, 2026-08-04. The installed box had:
#      drwxrwxrwx root:root /opt/homehub          (and stack/, images/)
#      -rwxrwxrwx root:root /opt/homehub/stack/.env
#      -rwxrwxrwx root:root /opt/homehub/stack/docker-compose.yml
#      230 world-writable paths under /opt/homehub
#  and `sudo -u nobody` could READ `stack/.env` — OAUTH2_PROXY_CLIENT_SECRET,
#  TECHNITIUM_ADMIN_PASSWORD, FINANCE_*, CLOUDFLARE_API_TOKEN — and WRITE
#  `docker-compose.yml`, which root runs on the next bring-up. That is a local
#  privilege escalation reachable by any local account or any compromised
#  container with a host bind-mount.
#
#  NOTHING WAS MALFUNCTIONING, which is why it survived every static test, every
#  sim run and every ISO build: DrvFs reports 0777 for every path on an NTFS
#  mount, `git ls-files | tar` preserves that, `-rock` records it honestly and
#  `cp -a` copies it honestly. The mode was simply never DECIDED anywhere in the
#  chain. It is decided here.
#
#  THE POLICY — one table, applied by normalize_payload_modes and judged by
#  assert_payload_modes. The precedent for stating modes as a table and then
#  asserting them is assert_wall_artifact_contract, which reads `-rwxr-xr-x
#  app/wall-shell` and `4755 root:root chrome-sandbox` straight out of the shell
#  tarball rather than trusting the extraction.
#
#      directories                       0755
#      files beginning `#!`              0755   (see below)
#      every other ordinary file         0644
#      site/  (materialised config)      0700, and every file in it 0600
#      stack/.env, any *.creds           0600
#
#  WHY A SHEBANG AND NOT THE GIT INDEX. The obvious source for "is this
#  executable" is git's own mode bit, and it is WRONG here: `core.filemode` is
#  false on this Windows checkout, so only 10 of the repo's 58 scripts are
#  recorded 100755 — `stack/provision/*.sh`, `stack/samba/library-guard.sh` and
#  `stack/autoinstall/firstboot.sh` are all 100644 in the index. Keying off the
#  index would have shipped them non-executable, which is the mirror of the bug
#  being fixed. The `#!` line is the property that actually decides whether a
#  file can be exec'd, it is in the file's own content, and it cannot drift out
#  of step with a checkout's filemode setting. A new script gets the bit for
#  free; a data file can never accidentally acquire it.
#
#  NOTHING IN THE PAYLOAD IS SETUID. The one setuid file either image ships
#  (app/runtime/chrome-sandbox, 4755) rides INSIDE the shell tarball, which this
#  never opens — that is the whole reason it is a tarball (see
#  stage_wall_shell_into_payload). If that ever changes, this policy has to be
#  told about it explicitly rather than silently clearing the bit.
# ═══════════════════════════════════════════════════════════════════════════

# payload_fs_carries_modes DIR — can this filesystem hold a chmod AT ALL?
#
# The question is not academic and it is the reason this file has two enforcement
# layers instead of one. WSL mounts a Windows drive as 9p/DrvFs without metadata,
# so `chmod 0600 f` SUCCEEDS, reports nothing, and `stat` still says 0777 —
# verified on this dev box. OUT_DIR defaults to vmtest/.out (on C:) and the
# README recommends /mnt/d, so the DEFAULT build path is one where a staged mode
# cannot be stored. A normaliser that assumed otherwise would log a tidy summary
# and change nothing.
payload_fs_carries_modes() {
    local probe="$1/.payload-mode-probe.$$" mode
    mkdir -p "$1" || return 1
    : > "$probe" 2>/dev/null || return 1
    chmod 0600 "$probe" 2>/dev/null
    mode="$(stat -c%a "$probe" 2>/dev/null)"
    rm -f "$probe"
    [ "$mode" = "600" ]
}

# normalize_payload_modes PAYLOAD_DIR — apply the table above to the whole
# staged payload. Call it AFTER every stager has run and BEFORE the ISO is
# written; the assertion below is what makes that ordering enforceable.
#
# Exports PAYLOAD_MODE_FIX_AT_ISO=1 when the staging filesystem discarded the
# chmods, which is what tells write_seed_iso to use `-r` and build-repacked-iso
# to chmod inside the image. The variable is the HANDOFF between the two layers,
# not a "we tried" flag: assert_payload_modes refuses to pass a tree it could not
# judge unless the handoff happened.
#
# Contract:
#   Inputs:  payload_dir: str (an existing staged deploy-payload/)
#   Outputs: nothing; mutates modes under payload_dir
#   Exports: PAYLOAD_MODE_FIX_AT_ISO=0|1
#   Raises:  dies if payload_dir does not exist
normalize_payload_modes() {
    local dir="$1" f execs=0
    [ -d "$dir" ] || die "normalize_payload_modes: $dir is not a directory"

    if payload_fs_carries_modes "$dir"; then
        PAYLOAD_MODE_FIX_AT_ISO=0
    else
        PAYLOAD_MODE_FIX_AT_ISO=1
    fi

    find "$dir" -type d -exec chmod 0755 {} +
    # NOTE: the image tars and the shell tarball are HARDLINKED into the payload
    # when the filesystem allows it (stage_images_into_payload,
    # stage_wall_shell_into_payload), so this chmod is felt by the original in
    # vmtest/.out/images or OfficeWallNaglight/dist too. 0644 is what a plain
    # `cp` would have given them, so it takes nothing away — but it IS a write
    # through a hardlink, and worth knowing before adding a mode here that isn't.
    find "$dir" -type f -exec chmod 0644 {} +

    # Executables: the `#!` files, read two bytes at a time rather than grepped,
    # because a payload carrying ~1 GB of container-image tars would otherwise be
    # scanned end to end to prove that a tar is not a script.
    # `tr -d '\0'` is not decoration: a command substitution that captures a NUL
    # byte makes bash print "warning: ignored null byte in input" for every
    # binary file in the payload, which on a build carrying container-image tars
    # is a screenful of noise over a check that worked fine.
    while IFS= read -r -d '' f; do
        if [ "$(head -c2 "$f" 2>/dev/null | tr -d '\0')" = '#!' ]; then
            chmod 0755 "$f"
            execs=$((execs + 1))
        fi
    done < <(find "$dir" -type f -print0)

    # Secrets: RESTRICTIVE, not merely non-world-writable. site/ is the
    # materialised-config seam on both images (real .env, backup.env, the *.creds
    # files, wall.env with the Wi-Fi PSK); the install-time steps already install
    # each one 0600 root:root and then delete or tighten the payload copy, and
    # this is the same posture one step earlier, in the artifact itself.
    if [ -d "$dir/site" ]; then
        chmod 0700 "$dir/site"
        find "$dir/site" -type f -exec chmod 0600 {} +
    fi
    if [ -f "$dir/stack/.env" ]; then chmod 0600 "$dir/stack/.env"; fi
    find "$dir" -type f -name '*.creds' -exec chmod 0600 {} +
    # sim-gate/ is site/'s equivalent for a GATE build: generated, never
    # tracked, and its backup.env carries the tracker's bearer token. The token
    # is a sim one, but the whole point of a mode TABLE is that nobody has to
    # decide per file which secrets are worth protecting — the file's kind
    # decides. Caught by the suite: without this the normaliser, correctly
    # applying "every other ordinary file 0644", widened it right back.
    if [ -d "$dir/sim-gate" ]; then
        chmod 0700 "$dir/sim-gate"
        find "$dir/sim-gate" -type f -exec chmod 0600 {} +
    fi

    log "payload modes normalised: dirs 0755, files 0644, $execs executable (#!), secrets 0600"
    if [ "$PAYLOAD_MODE_FIX_AT_ISO" -eq 1 ]; then
        log "  NOTE: the staging filesystem DISCARDS chmod (a Windows drive under WSL/DrvFs" \
            "reports 0777 for everything). The tree on disk is therefore NOT the policy," \
            "and the ISO writer imposes it instead — see write_seed_iso's -r branch."
    fi
}

# assert_payload_modes PAYLOAD_DIR — FAIL THE BUILD on a group- or
# world-writable path. This is the check whose absence let the defect ship: every
# other assertion in this file reads text, and a mode is not text.
#
# TWO OUTCOMES, NEVER A SILENT THIRD:
#   - the staging filesystem carries modes -> judge the tree; any violation dies.
#   - it does not -> the tree is NOT EVIDENCE about anything, so this refuses to
#     call it a pass and instead requires that the other layer is armed
#     (PAYLOAD_MODE_FIX_AT_ISO=1, i.e. normalize_payload_modes ran and said so).
#     Unarmed means nobody is enforcing the policy, and that dies too.
assert_payload_modes() {
    local dir="$1" n bad total report
    [ -d "$dir" ] || die "assert_payload_modes: $dir is not a directory"

    if ! payload_fs_carries_modes "$dir"; then
        [ "${PAYLOAD_MODE_FIX_AT_ISO:-0}" -eq 1 ] || die \
            "the staged payload's modes cannot be judged ($dir is on a filesystem that discards chmod)" \
            "and normalize_payload_modes has NOT run, so nothing is imposing the mode policy on this build." \
            "Call normalize_payload_modes before assert_payload_modes. Every hub ISO built before" \
            "2026-08-04 shipped /opt/homehub world-writable exactly because no layer owned this."
        log "payload modes: not judged on disk (staging filesystem discards chmod) —" \
            "the ISO writer imposes the policy and assert_iso_payload_modes judges the RESULT."
        return 0
    fi

    total=$(find "$dir" | wc -l)
    # COUNT AND SAMPLE IN ONE awk PASS, never `find … | head`. The callers all
    # run under `set -o pipefail`, and an early-exiting `head` SIGPIPEs `find`,
    # so the pipeline returns 141 and `set -e` kills the build BEFORE die() can
    # say why — i.e. the refusal fires hardest as an unexplained exit. This
    # repo has paid for that shape twice already (assert_electron_runtime_deps,
    # stage_wall_site_into_payload) and the mode guard's own bite proof caught
    # it a third time.
    report="$(find "$dir" -perm /022 -printf '%M %p\n' 2>/dev/null | awk '
        { c++; if (c <= 10) buf = buf "  " $0 "\n" }
        END { printf "%d\n%s", c + 0, buf }')"
    n="${report%%$'\n'*}"
    bad="${report#*$'\n'}"
    if [ "$n" -ne 0 ]; then
        die "the staged deploy payload has $n group- or world-writable path(s) out of $total:" \
            "$bad" \
            "A world-writable docker-compose.yml on a box that runs it as root is a local privilege" \
            "escalation, and a world-readable stack/.env hands over every credential in it." \
            "This is what booting the gate VM found on 2026-08-04. Fix the staging, not this check."
    fi
    log "payload modes OK: 0 of $total staged paths are group- or world-writable"
}

# assert_iso_payload_modes ISO [ISO_PATH] — judge the ARTIFACT, not the tree.
#
# The tree cannot answer on the default build host (see payload_fs_carries_modes),
# and the ISO is what gets written to a stick and `cp -a`'d onto /target. So the
# property is proven where it is actually true or false: in the recorded Rock
# Ridge modes. Cheap — this walks directory records, not file content.
#
# xorriso, not isoinfo, because it prints whole paths: naming the offender is
# most of the value of a refusal, and this repo has paid for messages that said
# only "something is wrong" before.
assert_iso_payload_modes() {
    local iso="$1" iso_path="${2:-/}" listing bad n report
    require_cmd xorriso "Install with: sudo apt-get install -y xorriso"
    listing="$(xorriso -indev "$iso" -find "$iso_path" -exec lsdl -- 2>/dev/null)" \
        || die "could not list $iso_path inside $iso to check its modes — refusing to report a pass this check did not earn."
    [ -n "$listing" ] || die \
        "listing $iso_path inside $iso produced NOTHING, so the mode check below would pass vacuously." \
        "Either the path is absent from the image or xorriso could not read it."
    # Columns: mode owner group size date... 'path'. Group write is char 6 of the
    # mode string, other write char 9. One awk pass counts AND samples — see
    # assert_payload_modes on why `… | head` is not used under pipefail.
    report="$(printf '%s\n' "$listing" | awk '
        /^[-dl]/ { m = substr($1, 1, 10)
                   if (substr(m, 6, 1) == "w" || substr(m, 9, 1) == "w") {
                       c++; if (c <= 10) buf = buf "  " $0 "\n" } }
        END { printf "%d\n%s", c + 0, buf }')"
    n="${report%%$'\n'*}"
    bad="${report#*$'\n'}"
    if [ "$n" -ne 0 ]; then
        die "$iso records $n group- or world-writable path(s) under $iso_path:" \
            "$bad" \
            "late-command 3 copies this tree onto /target with 'cp -a', which preserves exactly" \
            "these bits — this is the 2026-08-04 defect, in the artifact, before it boots."
    fi
    log "ISO modes OK: nothing under $iso_path in $(basename "$iso") is group- or world-writable"
}

# set_env_key FILE KEY VALUE — rewrite an EXISTING KEY= line, then PROVE it.
#
# The whole point is the proof. Every `sed` in this file is a silent no-op if
# the source string moves, and the build still succeeds — which is how a sim
# image comes up claiming to be the production box (see the hostname/storage
# assertions below, each of which exists because that nearly happened). This
# helper refuses to ADD a key (a typo'd knob would otherwise append a line the
# consumer never reads) and re-reads the file afterwards to confirm the value
# landed byte-for-byte.

# wipe_build_dir DIR — what `--clean` actually does, with a brake on it.
#
# `CLEAN=1` means `rm -rf $OUT_DIR`, and OUT_DIR is an environment variable the
# README tells you to set (`OUT_DIR=/mnt/d/vmtest-out …`). One typo —
# `OUT_DIR=/mnt/d bash vmtest/build-seed.sh --clean` — and the recursive delete
# is aimed at a whole drive. Nothing about the rest of the build needs that
# power, so take it away: only ever wipe a directory THIS BUILDER made, proven
# by a marker it drops itself. Anything else is refused with the manual command,
# so the operator deletes it deliberately or not at all.
wipe_build_dir() {
    local dir="$1"
    [ -d "$dir" ] || return 0
    case "$dir" in
        ''|/|/root|/home|/tmp|/mnt|/mnt/*/|"$HOME") die "refusing to wipe '$dir'" ;;
    esac
    if [ -e "$dir/.vmtest-build-dir" ] || [ -e "$dir/iso-root" ]; then
        log "CLEAN=1: wiping previous $dir"
        rm -rf "$dir"
        return 0
    fi
    die "refusing to 'rm -rf $dir' — it does not look like a vmtest build directory" \
        "(no .vmtest-build-dir marker and no iso-root/ inside it)." \
        "OUT_DIR is an env var and --clean is a recursive delete; a typo there is a" \
        "very bad afternoon. If you really meant that path, empty it yourself first."
}

# mark_build_dir DIR — drop the marker wipe_build_dir looks for.
mark_build_dir() {
    mkdir -p "$1"
    printf '%s\n' \
        "# Written by vmtest/lib/common.sh. Its presence is what allows --clean to" \
        "# 'rm -rf' this directory. Everything here is generated; nothing is precious." \
        > "$1/.vmtest-build-dir"
}

# sed_delim TEXT — print a sed delimiter character TEXT does not contain.
#
# '|' is this file's house delimiter because so many values carry '/' and '#'.
# WALL_DISABLE_INPUT broke that assumption: its values are PIPE-separated by
# design (the device names themselves contain spaces), so a '|' delimiter would
# make sed parse the replacement as extra commands. Choose per value instead of
# assuming.
sed_delim() {
    local c
    for c in '|' '#' '%' '^' ',' '@' '!'; do
        case "$1" in *"$c"*) continue ;; esac
        printf '%s' "$c"; return 0
    done
    die "no usable sed delimiter for: $1"
}

set_env_key() {
    local f="$1" key="$2" val="$3" delim esc_val actual rendered
    grep -qE "^${key}=" "$f" || \
        die "'$key' is not a key in $(basename "$f") — refusing to append it." \
            "A knob the consumer never reads is a silent no-op: the sim would" \
            "boot with the DEFAULT value while this build reported success." \
            "Check the spelling, or declare the knob in wall.env.example first."
    # wall.env is consumed literally by firstboot but some helpers also source
    # it.  Preserve ordinary values verbatim; quote whitespace/empty values so
    # both readers see a single assignment.
    rendered="$val"
    # `;` `|` `&` `<` `>` `(` `)` are command syntax to a sourcing helper (a
    # Door polygon is `x,y;x,y;...`), so they are quoted too.
    case "$val" in ''|*[[:space:]\;\|\&\<\>\(\)]*) rendered="\"$val\"" ;; esac
    delim="$(sed_delim "$rendered$key")"
    # In a sed REPLACEMENT, '&' means "the whole match" and '\' escapes; both
    # would silently corrupt the value.
    esc_val="$(printf '%s' "$rendered" | sed -e 's/[\\&]/\\&/g')"
    sed -i -e "s${delim}^${key}=.*${delim}${key}=${esc_val}${delim}" "$f"
    actual="$(sed -n "s|^${key}=||p" "$f" | tail -n1)"
    [ "$actual" = "$rendered" ] || \
        die "substitution for '$key' did not apply as written: expected '$rendered', file now has '$actual'"
}

# apply_sim_lab_netplan USER_DATA ROLE — the A19 two-VM lab's network, SIM ONLY.
#
# A19 asks for two VMs on ONE switch with KNOWN addresses, because the kiosk
# site's guard is `remote_ip {$PANEL_IP}/32` and Hyper-V's Default Switch is NAT
# with quasi-random leases. An Internal switch has no DHCP server, so static is
# required rather than merely preferred.
#
# BOTH images ship the SAME network block — `ethernets: any-eth: match: name:
# "e*"` with dhcp4 — and that is deliberate (the V3 gate exercises the config
# that ships). It cannot express the lab: two NICs both match `e*`, so netplan
# would DHCP the Internal leg too, where nothing answers.
#
# So this REPLACES the block, on the sim path only, with two stanzas matched by
# MAC ADDRESS — the only property the operator can pin from the Hyper-V side
# before the guest has ever booted. Interface NAMES cannot do it: both legs come
# up as eth0/eth1 in an order the VMBus decides.
#
#   wan-eth   the Default Switch leg — DHCP, the default route, and the ONLY
#             reason it exists is that the installer must fetch packages. §3
#             calls for a switch with no internet; apt still needs one, and
#             finding that out at `apt exit 100` costs an install cycle.
#   lab-eth   the Internal switch leg — static, NO gateway (the default route
#             belongs to wan-eth), `optional: true` so a lab switch that is not
#             there yet cannot hang boot.
#
# THE PANEL'S NAMESERVER IS SCOPED, NOT GLOBAL, and that is the subtle part. The
# panel must resolve WALL_HOST through the hub's Technitium, but pointing it at
# the hub for EVERY name would send `archive.ubuntu.com` there too — a resolver
# that does not exist during the install, and 40 packages' worth of timeouts.
# systemd-resolved uses a link's search domains as ROUTING domains, so
# `search: [<domain>]` sends exactly the lab's names to the hub and leaves
# everything else on the NAT leg. Set SIM_LAB_DNS/SIM_LAB_SEARCH together.
#
# NO-OP UNLESS SIM_LAB_ADDR IS SET, so an ordinary V3/wall gate builds exactly
# the image it built before this existed.
apply_sim_lab_netplan() {
    local f="$1" role="$2"
    # $f is $OUT_DIR/iso-root/user-data — two levels up is the build directory.
    local out_dir; out_dir="$(dirname "$(dirname "$f")")"
    # A manifest left by an EARLIER lab build in this OUT_DIR would outlive the
    # ISO it describes and hand Start-A19Gate.ps1 MACs the current image does not
    # match. Clear it first, unconditionally.
    rm -f "$out_dir/a19-lab.env"
    [ -n "${SIM_LAB_ADDR:-}" ] || return 0

    [ -n "${SIM_LAB_WAN_MAC:-}" ] || \
        die "SIM_LAB_ADDR is set but SIM_LAB_WAN_MAC is not. Both legs must be pinned by MAC:" \
            "with only one stanza matched, the OTHER NIC is left unconfigured, and which of the" \
            "two Hyper-V hands you as eth0 is not decidable from inside the guest."
    [ -n "${SIM_LAB_MAC:-}" ] || \
        die "SIM_LAB_ADDR is set but SIM_LAB_MAC is not — see SIM_LAB_WAN_MAC above."
    case "$SIM_LAB_ADDR" in
        */*) : ;;
        *) die "SIM_LAB_ADDR='$SIM_LAB_ADDR' has no prefix length. netplan's addresses: takes CIDR (e.g. 10.99.7.10/24); a bare address is a parse error the installer reports as an unusable network." ;;
    esac
    # A lab leg that carries a resolver is a lab that expects names to resolve
    # THROUGH it. Judge the search domain before it is baked, not after a
    # two-hour install ends at ERR_NAME_NOT_RESOLVED.
    [ -n "${SIM_LAB_SEARCH:-}" ] && assert_stub_resolvable "$SIM_LAB_SEARCH" "SIM_LAB_SEARCH"
    if [ -n "${SIM_LAB_DNS:-}" ] && [ -z "${SIM_LAB_SEARCH:-}" ]; then
        die "SIM_LAB_DNS is set but SIM_LAB_SEARCH is not. An unscoped nameserver on the lab leg" \
            "is used for EVERY name, including the ones apt needs, against a resolver that does" \
            "not exist yet. Set SIM_LAB_SEARCH to the lab's domain so resolved routes only those" \
            "names there."
    fi

    # One block, and only one. Two would mean the rewrite below silently edits
    # whichever came first and leaves the real one alone.
    local blocks
    blocks="$(grep -cE '^    ethernets:$' "$f" || true)"
    [ "$blocks" = "1" ] || \
        die "expected exactly ONE 'ethernets:' block in $(basename "$f") to replace with the A19 lab" \
            "network; found $blocks. The image's network stanza changed shape — update" \
            "apply_sim_lab_netplan rather than shipping a VM with no lab leg."

    local ns=''
    if [ -n "${SIM_LAB_DNS:-}" ]; then
        ns="        nameservers:
          addresses:
            - \"$SIM_LAB_DNS\"
          search:
            - \"$SIM_LAB_SEARCH\"
"
    fi

    awk -v wan="$SIM_LAB_WAN_MAC" -v lab="$SIM_LAB_MAC" -v addr="$SIM_LAB_ADDR" -v ns="$ns" '
        /^    ethernets:$/ {
            print "    ethernets:"
            print "      # A19 LAB (sim only) — see apply_sim_lab_netplan in vmtest/lib/common.sh."
            print "      wan-eth:"
            print "        match:"
            print "          macaddress: \"" wan "\""
            print "        dhcp4: true"
            print "      lab-eth:"
            print "        match:"
            print "          macaddress: \"" lab "\""
            print "        dhcp4: false"
            print "        optional: true"
            print "        addresses:"
            print "          - \"" addr "\""
            if (ns != "") printf "%s", ns
            skip = 1
            next
        }
        skip && /^  [^ ]/ { skip = 0 }
        !skip
    ' "$f" > "$f.tmp" && mv "$f.tmp" "$f"

    # Assert the RESULT, not the substitution — a no-op here ships a VM that
    # installs fine and then has no address on the switch the gate runs over,
    # which reads as "the hub is down" from the panel and as nothing at all from
    # the host.
    grep -qF "$SIM_LAB_WAN_MAC" "$f" || die "the A19 lab netplan rewrite did not apply (no WAN MAC in $(basename "$f"))"
    grep -qF "$SIM_LAB_MAC" "$f" || die "the A19 lab netplan rewrite did not apply (no lab MAC in $(basename "$f"))"
    grep -qF "$SIM_LAB_ADDR" "$f" || die "the A19 lab netplan rewrite did not apply (no lab address in $(basename "$f"))"
    grep -qE '^[[:space:]]*name: "e\*"' "$f" && \
        die "the A19 lab netplan rewrite left the original 'name: \"e*\"' matcher behind — it would match BOTH legs and race the MAC-pinned stanzas. The awk did not consume the whole block."
    # THE MANIFEST IS THE POINT OF NOT RETYPING THESE. The guest matches on the
    # MACs; Hyper-V assigns them. Two places holding the same three values by
    # hand is the drift that produces a VM which installs perfectly and has no
    # address on the gate's switch. Start-A19Gate.ps1 reads this file instead of
    # taking them as parameters, so the ISO decides and the VM follows.
    {
        sim_banner "apply_sim_lab_netplan"
        echo "A19_ROLE=$role"
        echo "A19_WAN_MAC=$SIM_LAB_WAN_MAC"
        echo "A19_LAB_MAC=$SIM_LAB_MAC"
        echo "A19_LAB_ADDR=$SIM_LAB_ADDR"
        echo "A19_LAB_DNS=${SIM_LAB_DNS:-}"
        echo "A19_LAB_SEARCH=${SIM_LAB_SEARCH:-}"
    } > "$out_dir/a19-lab.env"

    log "A19 lab netplan ($role): wan=$SIM_LAB_WAN_MAC(dhcp) lab=$SIM_LAB_MAC($SIM_LAB_ADDR)${SIM_LAB_DNS:+ dns=$SIM_LAB_DNS via $SIM_LAB_SEARCH}"
    log "  -> $out_dir/a19-lab.env (Start-A19Gate.ps1 reads the MACs from here)"
}

# assert_stub_resolvable NAME WHAT — refuse a lab name no stub resolver will ask about.
#
# FOUND BY BOOTING, 2026-08-04, and it is the most expensive kind of wrong: the
# name was RIGHT everywhere except at the one hop that matters.
#
# The A19 lab was built on `wall.vmtest.sim.invalid`, on the reasoning that
# `.invalid` can never resolve publicly (true, RFC 6761) and that Technitium
# being authoritative for it inside the lab was therefore stronger containment
# (also true). Technitium answered correctly — `dig @10.99.7.10` returned the
# address. The panel still failed with ERR_NAME_NOT_RESOLVED, because
# **systemd-resolved implements RFC 6761 §6.4 and synthesises NXDOMAIN for
# anything under `invalid` without ever querying the link's DNS server.** The
# server is not the problem; the stub refuses to ask.
#
# So the property that makes `.invalid` safe as a sim default — nothing will
# ever resolve it — is exactly what makes it unusable as a lab name. Both are
# consequences of the same sentence in the RFC, which is why the reasoning felt
# sound and was not.
#
# `.localhost` and `.local` are here for the same reason: resolved answers the
# first itself and routes the second to mDNS. `.sim` is what sim/.env.sim
# already uses, is delegated to nobody, and resolves normally over a link's DNS.
assert_stub_resolvable() {
    local name="$1" what="$2" tld="${1##*.}"
    case "$tld" in
        invalid|localhost|local)
            die "$what is '$name', whose top-level domain '.$tld' is SPECIAL-USE:" \
                "systemd-resolved answers it locally (NXDOMAIN for .invalid, itself for" \
                ".localhost, mDNS for .local) and NEVER queries the link's DNS server. The hub's" \
                "Technitium would answer correctly and the panel would still fail with" \
                "ERR_NAME_NOT_RESOLVED — measured on a real boot, 2026-08-04. Use a name under a" \
                "non-delegated TLD instead; sim/.env.sim already uses '.sim' (e.g." \
                "wall.vmtest.sim), which resolves over a link's DNS and still cannot reach" \
                "anything real." ;;
    esac
}

# apply_sim_caddy_local_certs PAYLOAD_DIR — the sim hub's TLS, SIM ONLY.
#
# THE KIOSK SITE HAS NEVER SERVED TLS ON A GATE VM, and nothing said so. The
# real Caddyfile's only global option is `email {$ACME_EMAIL}`, so every site —
# including {$WALL_HOST}:{$WALL_PORT} — is issued by public ACME. The sim
# DOMAIN is `vmtest.sim.invalid`: `.invalid` is reserved by RFC 6761 and can
# never be validated, so Caddy retries forever and the TLS handshake fails with
# no certificate. The V3 gate never noticed because it only ever asserted that
# containers were healthy, and Caddy IS healthy — it is serving nothing.
#
# A19 is the first gate that needs a client to complete a handshake, so the sim
# payload's Caddyfile gains `local_certs` (Caddy's own internal CA) — the SAME
# delta sim/caddy/Caddyfile.sim has carried since WI-10.14, applied here to the
# real file rather than by forking it. The container sim proved the shape; the
# installed hub never inherited it.
#
# THE PANEL STILL DOES NOT TRUST THAT ROOT, and that is handled on the panel
# side (render_sim_wall_env's WALL_SIM_APP_FLAGS) rather than by shipping a CA
# into an image that is built before the CA exists.
apply_sim_caddy_local_certs() {
    local payload_dir="$1"
    local cf="$payload_dir/stack/caddy/Caddyfile"
    [ -f "$cf" ] || die "not found: $cf — the payload copy has no Caddyfile, so the sim TLS delta cannot be applied."

    grep -qE '^[[:space:]]*local_certs[[:space:]]*$' "$cf" && \
        die "$cf already declares local_certs. The TRACKED Caddyfile must keep public ACME — a hub" \
            "that mints its own certs for a publicly-resolvable name is a browser warning on every" \
            "household device. Remove it there; this rewrite is the sim's business."

    sed -i -e 's|^\([[:space:]]*\)email {\$ACME_EMAIL}$|\1email {$ACME_EMAIL}\n\1# VMTEST: internal CA instead of public ACME — the sim DOMAIN ends in .invalid\n\1# (RFC 6761), which no ACME challenge can ever validate. Without this every\n\1# site, including the kiosk site A19 renders from, fails the handshake.\n\1local_certs|' "$cf"

    local n; n="$(grep -cE '^[[:space:]]*local_certs[[:space:]]*$' "$cf" || true)"
    [ "$n" = "1" ] || \
        die "the sim local_certs rewrite did not apply (found $n occurrences, expected 1) —" \
            "stack/caddy/Caddyfile no longer carries 'email {\$ACME_EMAIL}' in its global block." \
            "Without it the gate's kiosk site serves no certificate and the panel fails the" \
            "handshake, four layers away from the cause. Update apply_sim_caddy_local_certs."
    # Inside the GLOBAL block, not inside a site — a stray `local_certs` in a
    # site body is a Caddy parse error, and the container would restart-loop.
    local lc_line first_site
    lc_line="$(grep -nE '^[[:space:]]*local_certs[[:space:]]*$' "$cf" | cut -d: -f1)"
    # The first snippet after the global block. (protect_actual) was the anchor
    # until the admin portal removed it (2026-09-25); acme_cloudflare is defined
    # first and every site imports it, so it is the steadier choice anyway.
    first_site="$(grep -nE '^\(acme_cloudflare\)' "$cf" | cut -d: -f1)"
    [ -n "$first_site" ] && [ "$lc_line" -lt "$first_site" ] || \
        die "local_certs landed at line $lc_line, outside the Caddyfile's global block. Caddy would refuse the config."
    log "SIM TLS: stack/caddy/Caddyfile -> local_certs (internal CA; the tracked file keeps public ACME)"
}

# render_seed_tree REPO_ROOT OUT_DIR CALLER_NAME
#
# Shared by build-seed.sh and build-repacked-iso.sh: materializes
# $OUT_DIR/iso-root/{user-data,meta-data,deploy-payload/} from the REAL
# stack/autoinstall/ + stack/.env.example with SIM values substituted, plus an
# ephemeral SSH keypair and a SIM console password under $OUT_DIR/{ssh,secrets}.
# Idempotent: reuses an existing SSH key / SIM password across calls (pass
# CLEAN=1 in the environment to force fresh ones). Never touches the stock
# Ubuntu ISO — that only happens in build-repacked-iso.sh, after this returns.
#
# TWO MODES, decided once and exported as HUB_BUILD_KIND (sim|production):
# SITE_DIR pointing at a materialised Personal\homelab\deploy\out\site makes
# this a REAL build — user-data.filled verbatim, the real site/ files staged,
# every sim substitution skipped, and the meta-data identity taken from the
# production user-data rather than stamped `homehub-vmtest`.
render_seed_tree() {
    local repo_root="$1" out_dir="$2" caller="$3"
    local autoinstall_src="$repo_root/stack/autoinstall"
    local stack_env_example="$repo_root/stack/.env.example"

    [ -f "$autoinstall_src/user-data" ] || die "not found: $autoinstall_src/user-data (run from a MiniPC-Deployer checkout)"
    [ -f "$stack_env_example" ] || die "not found: $stack_env_example"
    require_cmd openssl "Install with: sudo apt-get install -y openssl"
    require_cmd ssh-keygen "Install with: sudo apt-get install -y openssh-client"

    # WHICH KIND OF IMAGE IS THIS? Decided ONCE, here, and read by everything
    # below — the user-data render, the meta-data identity and the site/ staging.
    # It used to be re-derived at each of those points from `[ -n "$SITE_DIR" ]
    # && [ -f "$SITE_DIR/user-data.filled" ]`, which is how the meta-data step
    # came to apply the SIM hostname to a PRODUCTION build (OI-19's companion,
    # fixed 2026-08-03): a condition spelled out three times is a condition that
    # will eventually disagree with itself. Same shape as render_wall_seed_tree's
    # WALL_BUILD_KIND.
    #
    # SITE_DIR set but no user-data.filled is a SILENT DOWNGRADE and is refused
    # HERE, before anything is staged: the site/ files (real secrets) would
    # otherwise be baked onto a SIM-substituted user-data, producing a
    # "production" stick with allow-pw: true and a known sim password hash.
    HUB_BUILD_KIND=sim   # exported for the caller's summary
    if [ -n "${SITE_DIR:-}" ]; then
        [ -d "$SITE_DIR" ] || die "SITE_DIR=$SITE_DIR is not a directory"
        [ -f "$SITE_DIR/user-data.filled" ] || \
            die "SITE_DIR=$SITE_DIR is set but has no user-data.filled — refusing to stage real secrets onto a SIM-substituted user-data (allow-pw would be true). Run Materialize-Deploy.ps1 -Image homehub."
        HUB_BUILD_KIND=production
    fi

    [ "${CLEAN:-0}" -eq 1 ] && wipe_build_dir "$out_dir"
    mark_build_dir "$out_dir"

    mkdir -p "$out_dir/ssh" "$out_dir/iso-root/deploy-payload" "$out_dir/secrets"
    chmod 700 "$out_dir/ssh" "$out_dir/secrets"

    # ── ephemeral SSH keypair (disposable, VM-test only) ─────────────────────
    ensure_sim_ssh_key "$out_dir"
    local ssh_pubkey; ssh_pubkey="$(cat "$SSH_KEY.pub")"

    # ── SIM secrets: console password + Technitium admin password + oauth2-proxy
    #    cookie secret, all generated ONCE and reused across re-runs (pass
    #    CLEAN=1 to force fresh ones) so build-seed.sh / build-repacked-iso.sh
    #    can be re-run idempotently without silently drifting secrets between
    #    the seed and a previously-built ISO. ─────────────────────────────────
    local creds_file="$out_dir/secrets/creds.env"
    CREDS_FILE="$creds_file"   # exported for the caller
    local sim_password sim_password_hash cookie_secret technitium_pw
    local admin_cookie_secret admin_password
    if [ ! -f "$creds_file" ]; then
        sim_password="vmtest-$(openssl rand -hex 6)"
        sim_password_hash="$(openssl passwd -6 "$sim_password")"
        cookie_secret="$(openssl rand -base64 32 | tr -- '+/' '-_')"
        technitium_pw="$(openssl rand -base64 18)"
        admin_cookie_secret="$(openssl rand -base64 32 | tr -- '+/' '-_')"
        admin_password="sim-admin-$(openssl rand -hex 6)"
        {
            sim_banner "$caller"
            echo "SIM_CONSOLE_PASSWORD=$sim_password"
            echo "SIM_CONSOLE_PASSWORD_HASH=$sim_password_hash"
            echo "TECHNITIUM_ADMIN_PASSWORD=$technitium_pw"
            echo "OAUTH2_PROXY_COOKIE_SECRET=$cookie_secret"
            # The admin portal's sign-in (admin-auth). The PLAINTEXT is kept
            # here, unlike the old per-site basic_auth passwords, which were
            # thrown away: a gate that tests the portal has to be able to sign in.
            echo "ADMIN_AUTH_COOKIE_SECRET=$admin_cookie_secret"
            echo "SIM_ADMIN_AUTH_PASSWORD=$admin_password"
        } > "$creds_file"
        chmod 600 "$creds_file"
    else
        log "reusing existing SIM secrets at $creds_file (pass --clean to regenerate)"
        # Extract by grep, NOT by sourcing: the password hash contains
        # '$N$...' crypt syntax which bash would try to expand as positional
        # parameters if this file were sourced under `set -u`.
        sim_password="$(grep '^SIM_CONSOLE_PASSWORD=' "$creds_file" | cut -d= -f2-)"
        sim_password_hash="$(grep '^SIM_CONSOLE_PASSWORD_HASH=' "$creds_file" | cut -d= -f2-)"
        technitium_pw="$(grep '^TECHNITIUM_ADMIN_PASSWORD=' "$creds_file" | cut -d= -f2-)"
        cookie_secret="$(grep '^OAUTH2_PROXY_COOKIE_SECRET=' "$creds_file" | cut -d= -f2-)"
        admin_cookie_secret="$(grep '^ADMIN_AUTH_COOKIE_SECRET=' "$creds_file" | cut -d= -f2-)"
        admin_password="$(grep '^SIM_ADMIN_AUTH_PASSWORD=' "$creds_file" | cut -d= -f2-)"
        # A creds.env written before the admin portal has neither: mint them
        # once and APPEND, so the rest of the file (and any ISO built from it)
        # keeps its secrets.
        if [ -z "$admin_cookie_secret" ] || [ -z "$admin_password" ]; then
            admin_cookie_secret="$(openssl rand -base64 32 | tr -- '+/' '-_')"
            admin_password="sim-admin-$(openssl rand -hex 6)"
            {
                echo "ADMIN_AUTH_COOKIE_SECRET=$admin_cookie_secret"
                echo "SIM_ADMIN_AUTH_PASSWORD=$admin_password"
            } >> "$creds_file"
            log "added the admin-portal SIM secrets to $creds_file"
        fi
    fi

    # ── render user-data: SSH placeholder + password + hostname ──────────────
    # hub user: SSH key-only in production (WI-10.12); for this disposable
    # VM we ALSO allow password login at the console for convenience — never
    # do this on the real AWOW (stack/README.md's runbook keeps allow-pw:false).
    # PRODUCTION SEAM (A14, 2026-07-30): when SITE_DIR points at a materialized
    # Personal\homelab\deploy\out\awow directory, this is a REAL build — take
    # its user-data.filled verbatim and skip every sim substitution below. That
    # file already has the operator's real SSH key and login hash patched in by
    # Materialize-Deploy.ps1, and it keeps `allow-pw: false` (key-only), which
    # is precisely what the sim path overrides. Mixing the two would be the
    # dangerous outcome: a production stick that quietly accepts a password
    # login with a known sim hash.
    local user_data_out="$out_dir/iso-root/user-data"
    if [ "$HUB_BUILD_KIND" = "production" ]; then
        log "PRODUCTION: using $SITE_DIR/user-data.filled (real key + hash; no sim substitution)"
        cp "$SITE_DIR/user-data.filled" "$user_data_out"
        # Both guards are ANCHORED to an active YAML setting, not a substring.
        # The stock user-data carries instructional COMMENTS mentioning both
        # "allow-pw: true" and "REPLACE with your real public key(s)", so a
        # naive grep refuses a perfectly good production build (caught
        # 2026-07-30 the first time a real user-data.filled was produced).
        grep -Eq '^[[:space:]]*[A-Za-z_-]+:.*REPLACE_WITH' "$user_data_out" && \
            die "user-data.filled has an active setting still holding a REPLACE_WITH placeholder — re-run Materialize-Deploy.ps1 and fix what it names."
        grep -Eq '^[[:space:]]*allow-pw:[[:space:]]*true' "$user_data_out" && \
            die "user-data.filled sets allow-pw: true — production is SSH-key-only (WI-10.12). Refusing to bake it."
        # THE MOST DESTRUCTIVE LINE IN THE PROJECT WAS THE ONLY UNGUARDED ONE.
        # `storage: layout:` wipes whatever disk Subiquity selects, unattended.
        # Without a `match:` it picks by heuristic and EVERY attached disk is a
        # candidate — including the 4 TB library and 8 TB backup drives, both an
        # order of magnitude larger than the 128 GB internal NVMe. A `match:`
        # that matches nothing HALTS the install (fail-safe); an absent one does
        # not. Caught by review 2026-07-30 against a real staged payload that
        # predated the pinning fix by 46 minutes.
        grep -Eq '^[[:space:]]+(path|serial|model|wwn):' "$user_data_out" || \
            die "user-data.filled has no storage.layout match: — the unattended wipe would pick a disk by heuristic and the library/backup drives are candidates. Re-run Materialize-Deploy.ps1 (its out\\ tree is stale)."
        # OI-19: late-command 4b refuses to install a PRODUCTION box whose
        # payload lost its site/ directory, and it decides that from the
        # BUILD_PROFILE=production marker carried in this very file. Materialize
        # -Deploy.ps1 renders user-data.filled FROM the tracked
        # stack/autoinstall/user-data (FieldSchema.psd1 Images.homehub), so the
        # marker arrives for free — unless the out\ tree predates the fix, in
        # which case this stick would carry the OLD silent-exit-0 late-command
        # and nothing downstream would ever say so.
        assert_build_profile "$user_data_out" production \
            "user-data.filled carries no ACTIVE 'BUILD_PROFILE=production' assignment in its late-commands (see above). Either it was materialised from a stack/autoinstall/user-data older than the OI-19 fix — so its site-staging late-command still exits 0 SILENTLY when the payload has no site/ — or it was hand-edited to sim while keeping the production comments. A production hub built from it can come up on .env.example placeholders believing it is production. Re-run Materialize-Deploy.ps1 -Image homehub (its out\\ tree is stale)."
    else
    sed \
        -e "s#- \"ssh-ed25519 AAAA_REPLACE_WITH_YOUR_PUBLIC_KEY you@host\"#- \"$ssh_pubkey\"#" \
        -e 's/allow-pw: false/allow-pw: true   # VMTEST ONLY - production keeps this false (key-only)/' \
        -e "s|password: \"!\"|password: \"$sim_password_hash\"   # VMTEST ONLY sim password, see vmtest/.out/secrets/creds.env|" \
        -e 's/hostname: homehub/hostname: homehub-vmtest/' \
        -e 's/realname: "Home Hub Operator"/realname: "Home Hub VM Test"/' \
        -e 's|^\([[:space:]]*\)path: /dev/nvme0n1|\1model: Virtual_Disk|' \
        -e 's|BUILD_PROFILE=production|BUILD_PROFILE=sim|' \
        "$autoinstall_src/user-data" > "$user_data_out"
    grep -q "REPLACE_WITH_YOUR_PUBLIC_KEY" "$user_data_out" && die "SSH placeholder substitution failed"

    # OI-19: the site-staging late-command REFUSES the install when a production
    # image arrives with no site/ payload. `production` is the tracked default
    # (safe by default — a real stick materialised from this file inherits it),
    # so the SIM path is the one that must opt out, and a no-op here would make
    # every vmtest image halt at late-command 4b for want of secrets it is not
    # supposed to have. ONE structural check covers both directions the two
    # greps here used to cover separately: exactly one active assignment, and it
    # says sim. A surviving second `production` marker is now a count failure
    # rather than a substring hit, so a COMMENT mentioning either value neither
    # satisfies nor breaks this.
    assert_build_profile "$user_data_out" sim \
        "the BUILD_PROFILE substitution did not apply as intended (see above) — either stack/autoinstall/user-data no longer carries a single active 'BUILD_PROFILE=production' assignment for the sed to rewrite, or the sed rewrote only some of them. A SIM image whose marker is not 'sim' REFUSES to install: late-command 4b halts a production build that has no site/ payload, and this build has none. Update the sed above."

    # Every sed above is a SILENT no-op if the source string moves, and the
    # result still builds — that is how the sim VM would quietly come up
    # claiming to be the production box. Assert the two that identify it.
    grep -Eq '^[[:space:]]*hostname: homehub-vmtest$' "$user_data_out" || \
        die "hostname substitution did not apply — stack/autoinstall/user-data no longer says 'hostname: homehub'. The sim ISO would boot claiming the PRODUCTION hostname. Update the sed above."
    grep -Eq '^[[:space:]]*realname: "Home Hub VM Test"$' "$user_data_out" || \
        die "realname substitution did not apply — stack/autoinstall/user-data no longer says 'realname: \"Home Hub Operator\"'. Update the sed above."

    # ── VMTEST storage pin: CONTAINMENT, not convenience ─────────────────────
    # Production pins `path: /dev/nvme0n1` (the AK41's internal NVMe). Hyper-V
    # Gen2 has no NVMe controller — the VHDX hangs off the synthetic SCSI
    # controller and enumerates as /dev/sda — so the production pin matches
    # NOTHING in a VM and the install halts. That halt is the fail-safe working,
    # but it also means the V3 gate can never complete.
    #
    # The naive fix (`path: /dev/sda`) is the WRONG one and must never be made:
    # /dev/sda is a REAL disk on real hardware, so a sim ISO that ever met a
    # physical machine — or a USB stick someone wrote it to — would wipe it
    # unattended. The whole point of the pin is that it cannot do that.
    #
    # So pin to something ONLY a virtual disk can satisfy. Hyper-V synthetic
    # disks report udev ID_MODEL=Virtual_Disk / ID_VENDOR=Msft (verified on this
    # dev box: WSL2 is itself a Hyper-V guest and its disks report exactly
    # that). Subiquity matches `model:` against udev's ID_MODEL via probert's
    # StorageInfo, which reads ID_MODEL — NOT ID_MODEL_ENC — so the value is the
    # UNDERSCORE form `Virtual_Disk`; `lsblk`'s prettified "Virtual Disk" would
    # match nothing. On real hardware the disk reports its true model
    # (FORESEE P900F128GBH, etc.), so this pin matches nothing and the install
    # fail-safe halts. Containment holds even if the sim ISO escapes the VM.
    grep -Eq '^[[:space:]]+model: Virtual_Disk$' "$user_data_out" || \
        die "vmtest storage pin was NOT applied — stack/autoinstall/user-data's storage match is no longer 'path: /dev/nvme0n1', so the sed above silently did nothing. Refusing to build a sim ISO whose disk pin is unreviewed: re-check the storage stanza and update this substitution."
    grep -Eq '^[[:space:]]+(path|serial|wwn):' "$user_data_out" && \
        die "the sim user-data still carries a real-hardware disk match (path/serial/wwn) — a sim ISO must only ever be able to select a virtual disk. Refusing to build."

    apply_sim_lab_netplan "$user_data_out" hub
    fi

    # A PRODUCTION hub must never carry the lab's addressing. The knobs are
    # ignored above (the production branch copies user-data.filled verbatim), so
    # a build that sets them is asking for something it is not getting — say so
    # rather than hand back a stick that looks like an A19 image and is not.
    if [ "$HUB_BUILD_KIND" = "production" ] && [ -n "${SIM_LAB_ADDR:-}" ]; then
        die "SIM_LAB_* is set on a PRODUCTION build (SITE_DIR=$SITE_DIR). The A19 lab network is a" \
            "sim-only rewrite and production user-data.filled is taken verbatim, so these knobs" \
            "would be silently discarded. Unset them, or drop SITE_DIR to build the sim image."
    fi

    # ── Does Subiquity actually ACCEPT this file? ────────────────────────────
    # Applies to BOTH branches: production user-data.filled and the sim render.
    validate_autoinstall_yaml "$user_data_out"

    # ── meta-data: fresh instance-id per build, and the hostname of THIS build ─
    #
    # THE HOSTNAME IS TAKEN FROM THE user-data WE JUST RENDERED, not from a
    # constant. Both seds here used to be unconditional, so a PRODUCTION build —
    # whose identity block says `homehub` — got `local-hostname: homehub-vmtest`
    # and `instance-id: homehub-vmtest-…` in its meta-data anyway. Cosmetic, in
    # that Subiquity's `identity.hostname` is what the installed box actually
    # answers to, and deliberately left alone during a wall session; wrong all
    # the same, and the kind of wrong that gets quoted back as evidence ("the
    # seed says vmtest, so this must be the sim stick"). Reading it back off the
    # rendered file makes the two agree BY CONSTRUCTION in both modes, and it
    # survives a production user-data.filled that names some other host.
    local seed_host
    seed_host="$(autoinstall_hostname "$user_data_out")"
    local iid="${seed_host}-$(date +%Y%m%d%H%M%S)"
    sed \
        -e "s/^instance-id: .*/instance-id: $iid/" \
        -e "s/^local-hostname: .*/local-hostname: $seed_host/" \
        "$autoinstall_src/meta-data" > "$out_dir/iso-root/meta-data"
    # Same silent-no-op hazard as the user-data seds — if either key is renamed
    # or dropped from stack/autoinstall/meta-data the sed matches nothing and
    # says nothing, so assert the RESULT rather than trusting the substitution.
    # A stale instance-id is worse than cosmetic: cloud-init uses it to decide
    # whether this is a FRESH instance, so a repeated one can make it skip
    # first-boot work entirely.
    grep -Fxq "local-hostname: $seed_host" "$out_dir/iso-root/meta-data" || \
        die "meta-data local-hostname is not '$seed_host' — stack/autoinstall/meta-data no longer carries a 'local-hostname:' line for the sed above to rewrite. Update it."
    grep -Eq "^instance-id: ${seed_host}-[0-9]+\$" "$out_dir/iso-root/meta-data" || \
        die "meta-data instance-id substitution did not apply — stack/autoinstall/meta-data no longer carries an 'instance-id:' line. cloud-init could treat this as a repeat instance and skip first-boot work. Update the sed above."
    log "meta-data: local-hostname=$seed_host instance-id=$iid ($HUB_BUILD_KIND build)"

    # ── deploy-payload/ = a copy of the whole repo (late-commands expects
    #    deploy-payload/stack/... at its root) ────────────────────────────────
    local payload_dir="$out_dir/iso-root/deploy-payload"
    copy_repo_into_payload "$repo_root" "$payload_dir"

    # ── SIM .env — syntactically-valid, internally-consistent placeholders so
    #    `docker compose up -d` can actually run. See vmtest/README.md "what
    #    success looks like" for which services this does/doesn't get to
    #    healthy (the tracker image is a KNOWN gap, documented there). ────────
    # PRODUCTION SEAM (A14): a real build stages the materialized site files
    # into deploy-payload/site/ and returns before the sim .env block. The
    # autoinstall late-command 4b then installs them into /etc/homehub-samba,
    # /etc/homehub-backup and stack/.env on the target — reading them out of the
    # payload copy at /target/opt/homehub/site, which is why they must ride the
    # payload rather than be looked for on the boot medium (OI-19).
    # The SITE_DIR-without-user-data.filled downgrade is refused at the top of
    # this function, before anything is staged.
    if [ "$HUB_BUILD_KIND" = "production" ]; then
        local site_out="$payload_dir/site"
        mkdir -p "$site_out"

        # THE TWO LISTS, cross-referenced with late-command 4b's install table.
        # `required` here is 4b's `required` (.env, backup.env,
        # smb.conf.fragment, library-mounts.fstab) PLUS config.json;
        # `optional` is 4b's `optional`, the three Build-VentoyStick.ps1 marks
        # Required=$false — a household legitimately may have no CIFS backup
        # target, no Samba accounts and no recorded drive serials.
        #
        # config.json is the odd one out twice over. It is the WALL SHELL's
        # runtime config and it belongs to the HUB, because the shell fetches
        # `./config.json` relative to its own origin (js/config.js loadConfig)
        # and that origin is Caddy's kiosk site, document root
        # /opt/homehub/stack/wall-shell/. And unlike the other seven it is NOT
        # installed by a late-command: firstboot.sh step 3d untars the site
        # tarball OVER that directory, so the copy has to happen after it (step
        # 3e). It is REQUIRED here anyway, and that is deliberate and
        # independent of the other half of the same problem: Personal's
        # Build-VentoyStick.ps1 has to put it in the stick's site/ in the first
        # place. Two repos, two guards, on purpose — supplying it and refusing
        # to build without it are different failures with different owners, and
        # a hub that ships without one degrades to js/config.js defaults in
        # total silence (loadConfig never throws). OI-20.
        local site_required=".env backup.env smb.conf.fragment library-mounts.fstab config.json"
        local site_optional="cifs.creds samba-users.creds drive-identity.conf drive-baseline.conf"

        # REFUSE BEFORE STAGING, on the FILES rather than on a count.
        # This used to be `staged > 0` over a list that INCLUDED
        # user-data.filled — which render_seed_tree has already made mandatory
        # thirty lines above. So a SITE_DIR holding nothing but that one file
        # counted as one staged site file, built a clean production ISO, created
        # deploy-payload/site/, and thereby walked straight past late-command
        # 4b's missing-directory refusal — which only ever asked whether the
        # DIRECTORY was there. The install then logged every required file
        # missing and exited 0. That is OI-19's outcome with a different cause,
        # and it is why user-data.filled is no longer staged into site/ at all:
        # it is the seed's own user-data, nothing on the target reads a copy of
        # it, and its only effect here was to make an empty payload look full.
        local f missing=""
        for f in $site_required; do
            [ -f "$SITE_DIR/$f" ] || missing="$missing $f"
        done
        [ -z "$missing" ] || die \
            "SITE_DIR=$SITE_DIR is missing required site file(s):$missing" \
            "A PRODUCTION image must carry all of: $site_required." \
            "Without them the installed hub comes up on .env.example placeholders while believing it is production (OI-19), and the wall panel runs on js/config.js defaults (OI-20) — neither with any symptom on a headless box." \
            "Re-run Materialize-Deploy.ps1 -Image homehub, and check Build-VentoyStick.ps1's site\\ list carries config.json."

        local staged=0
        for f in $site_required $site_optional; do
            if [ -f "$SITE_DIR/$f" ]; then
                install -m 600 "$SITE_DIR/$f" "$site_out/$f"
                log "  site/ += $f"
                staged=$((staged + 1))
            else
                log "  site/ -- $f absent (optional — late-command 4b will name it and continue)"
            fi
        done
        # stack/.env inside the payload is what late-command 4 would otherwise
        # seed from .env.example; overwrite it with the real one. Unconditional:
        # .env is in the required set, so it is here.
        install -m 600 "$SITE_DIR/.env" "$payload_dir/stack/.env"
        log "PRODUCTION build: $staged site file(s) staged; sim .env generation SKIPPED"
        return 0
    fi

    local sim_env="$payload_dir/stack/.env"
    # The admin portal's credential (admin-auth). ONE bcrypt, where there used
    # to be two basic_auth hashes; firstboot writes it into admin-auth/htpasswd.
    local admin_auth_hash="REPLACE_WITH_caddy_hash-password_OUTPUT"
    if command -v docker >/dev/null 2>&1; then
        log "generating a real bcrypt for the admin sign-in via docker (SIM password, kept in $creds_file)"
        admin_auth_hash="$(docker run --rm caddy:2-alpine caddy hash-password --plaintext "$admin_password" 2>/dev/null | tr -d '\r' || true)"
        [ -n "$admin_auth_hash" ] || admin_auth_hash="REPLACE_WITH_caddy_hash-password_OUTPUT"
    else
        log "WARNING: docker not found in WSL - ADMIN_AUTH_HASH left as a REPLACE_WITH placeholder." \
            "admin-auth still starts, but no admin sign-in will succeed until you run:" \
            "docker run --rm caddy:2-alpine caddy hash-password --plaintext 'yourpass'"
    fi

    cp "$stack_env_example" "$sim_env"
    # NOTE: the SIM .env pins the SAME image tags as .env.example (this is a copy
    # of it), so the images baked by export-images.sh match what compose asks for.
    # NOTE: delimiter is '|' throughout — several replacements carry an inline
    # NOTE: delimiter is '|' throughout — several replacements carry an inline
    # '#' YAML/dotenv comment, which would otherwise prematurely terminate a
    # '#'-delimited sed expression.
    sed -i \
        -e "s|^DOMAIN=.*|DOMAIN=vmtest.sim.invalid|" \
        -e "s|^LAN_IP=.*|LAN_IP=0.0.0.0   # VMTEST: unknown until Hyper-V NAT assigns a DHCP lease; 0.0.0.0 = bind all, harmless in a NAT'd test VM. Production MUST set the real LAN reservation IP.|" \
        -e "s|^MAIN_BOX_IP=.*|MAIN_BOX_IP=|" \
        -e "s|^DNS_HOSTNAME=.*|DNS_HOSTNAME=dns.vmtest.sim.invalid|" \
        -e "s|^ACME_EMAIL=.*|ACME_EMAIL=vmtest@example.invalid   # no real ACME in a VM, see vmtest/README.md|" \
        -e "s|^ADMIN_AUTH_HASH=.*|ADMIN_AUTH_HASH=$(compose_escape "$admin_auth_hash")|" \
        -e "s|^ADMIN_AUTH_COOKIE_SECRET=.*|ADMIN_AUTH_COOKIE_SECRET=$admin_cookie_secret|" \
        -e "s|^OAUTH2_PROXY_CLIENT_ID=.*|OAUTH2_PROXY_CLIENT_ID=sim-client-id.apps.googleusercontent.com|" \
        -e "s|^OAUTH2_PROXY_CLIENT_SECRET=.*|OAUTH2_PROXY_CLIENT_SECRET=sim-client-secret-not-real|" \
        -e "s|^OAUTH2_PROXY_COOKIE_SECRET=.*|OAUTH2_PROXY_COOKIE_SECRET=$cookie_secret|" \
        -e "s|^OAUTH2_PROXY_ALLOWED_EMAILS=.*|OAUTH2_PROXY_ALLOWED_EMAILS=simuser@example.invalid|" \
        -e "s|^TECHNITIUM_ADMIN_PASSWORD=.*|TECHNITIUM_ADMIN_PASSWORD=$technitium_pw|" \
        -e "s|^CLOUDFLARE_ZONE_ID=.*|CLOUDFLARE_ZONE_ID=sim-zone-id-not-real|" \
        -e "s|^CLOUDFLARE_API_TOKEN=.*|CLOUDFLARE_API_TOKEN=sim-token-not-real   # ddns WILL fail auth in the VM - expected, no healthcheck gates it|" \
        "$sim_env"

    apply_sim_env_overrides "$sim_env"
    assert_env_interpolation_safe "$sim_env"

    apply_sim_caddy_local_certs "$payload_dir"
    render_sim_gate_backup_env "$payload_dir" "$sim_env" "$caller"
}

# render_sim_gate_backup_env PAYLOAD_DIR SIM_ENV CALLER — make the unified
# file-share/whole-library-backup item report its independent health state.
#
# SN-014's assertion is that a missing `/srv/library` reports a red combined
# state. The monitor takes its endpoint configuration from backup.env, which a
# SIM build does not otherwise receive.
#
# On a real hub Personal materialises backup.env with
# NAGLIGHT_FEED_CONTAINER=tracker, which posts via `docker exec` against the
# tracker's own loopback (the tracker is bridge-only by ratification — D2, no
# host publish — so a host unit genuinely cannot dial it directly). What was
# missing is a SIM equivalent, so the gate could never exercise the path it
# exists to assert.
#
# LAB BUILDS ONLY. An ordinary V3 hub gate is left exactly as it was — a
# reporting path that switches itself on would change what that gate covers
# without anyone choosing it.
render_sim_gate_backup_env() {
    local payload_dir="$1" sim_env="$2" caller="$3"
    [ -n "${SIM_LAB_ADDR:-}" ] || return 0

    local out_dir="$payload_dir/sim-gate"
    local out="$out_dir/backup.env"
    mkdir -p "$out_dir"

    # Read back from the RENDERED sim .env, not from the overrides: whatever
    # docker compose ends up with is what the tracker will check against, and
    # the two must not be able to disagree.
    local token sub
    token="$(sed -n 's/^FINANCE_TRACKER_FEED_TOKEN=//p' "$sim_env" | sed 's/[[:space:]]*#.*$//' | tail -n1)"
    sub="$(sed -n 's/^PANEL_USER_SUB=//p' "$sim_env" | sed 's/[[:space:]]*#.*$//' | tail -n1)"

    # THE SUB IS LOAD-BEARING. The tracker is in multi-user mode, so a report
    # attributed to anyone else lands in a different user's data directory and
    # the panel — which reads as PANEL_USER_SUB — never sees it. A red lane
    # posted to the wrong user is indistinguishable from no lane at all.
    [ -n "$sub" ] || die "the sim .env has no PANEL_USER_SUB, so a drive report would be attributed to nobody and the panel would never see it. Set it in SIM_ENV_OVERRIDES."

    {
        sim_banner "$caller"
        echo "# The SN-014 gate's configuration for the unified file-share item."
        echo "# Installed by firstboot to /etc/homehub-backup/backup.env (0600 root:root)."
        echo "# A production hub gets this file from Personal's materialiser instead;"
        echo "# this one exists so a SIM hub can report at all. See render_sim_gate_backup_env."
        echo
        echo "# Deliberately no data drives are attached, so /srv/library is red for a"
        echo "# real missing-mount reason rather than a fake report."
        echo
        echo "# The tracker is bridge-only (D2), so the POST runs INSIDE the container"
        echo "# against its own loopback. Same shape as the documented production form."
        echo "FILE_SHARE_BACKUP_FEED_ID=file-share-backup-health"
        echo "FILE_SHARE_BACKUP_STATE_URL=http://127.0.0.1:8787/api/backup-state"
        echo "FILE_SHARE_SAMBA_PROBE_SHARE=Shared"
        echo "NAGLIGHT_FEED_CONTAINER=tracker"
        echo "NAGLIGHT_TOKEN=$token"
        echo "NAGLIGHT_USER=$sub"
    } > "$out"
    chmod 600 "$out"
    log "SIM gate backup.env rendered -> deploy-payload/sim-gate/backup.env (0600)"
    log "  the unified file-share item will REPORT (as $sub), instead of logging 'journal only'"
}

# apply_sim_env_overrides FILE [OVERRIDES] [VAR_NAME] — fold KEY=VALUE pairs in.
#
# OVERRIDES defaults to $SIM_ENV_OVERRIDES (the hub's compose .env); the wall
# builder passes $WALL_ENV_OVERRIDES and its own VAR_NAME so the error messages
# name the knob the caller actually set. `$` is doubled on the way in
# (compose_escape) and collapsed back by the consumer — docker compose for the
# hub's .env, load_env_file() for the panel's wall.env — so the round-trip is
# the same on both sides.
#
# WHY: the sim .env is a copy of stack/.env.example, i.e. the GENERIC defaults —
# tier-2 profiles off, MEDIA_ROOT=/srv/media. That is the right default for the
# gate, but it means the gate cannot exercise the profile set a REAL image will
# boot with (the AWOW's lives in Personal's config.homehub.psd1, which never
# comes near this repo). Baking those values into .env.example instead would
# change the public default for everyone — wrong knob.
#
# So: an explicit, opt-in list of KEY=VALUE pairs, newline- or semicolon-
# separated, applied after every sed above. Example — boot the gate with the
# homehub image's opt-in set:
#
#   SIM_ENV_OVERRIDES='COMPOSE_PROFILES=ntfy,immich,immich-ml,jellyfin
#   IMMICH_ML_ENABLED=true
#   IMMICH_ML_MEM_LIMIT=2g' bash vmtest/build-seed.sh
#
# FAILS LOUDLY on a key that is not already in the file: a typo'd knob would
# otherwise append a line compose ignores, and the gate would quietly test the
# default set while reporting success — the exact silent-no-op failure mode the
# hostname/storage-pin assertions elsewhere in this file exist to prevent.
apply_sim_env_overrides() {
    local f="$1" overrides="${2-${SIM_ENV_OVERRIDES:-}}" var="${3:-SIM_ENV_OVERRIDES}"
    local shell_quote_values="${4:-false}"
    [ -n "$overrides" ] || return 0

    local pair key val
    # Split on newlines and semicolons; ignore blanks and comments.
    while IFS= read -r pair; do
        pair="${pair#"${pair%%[![:space:]]*}"}"     # ltrim
        pair="${pair%"${pair##*[![:space:]]}"}"     # rtrim
        case "$pair" in ''|\#*) continue ;; esac
        case "$pair" in *=*) : ;; *) die "$var entry '$pair' is not KEY=VALUE" ;; esac
        key="${pair%%=*}"
        val="${pair#*=}"
        grep -qE "^$key=" "$f" \
            || die "$var names '$key', which is not a knob in $(basename "$f")." \
                   "Appending it would be a silent no-op — the consumer reads only knobs it asks for." \
                   "Check the spelling, or add the knob to the example file first."
        # Compose .env accepts its values verbatim, while wall.env is sourced as
        # shell by the panel helpers.  A wall override such as
        # TOUCH_FILTER_NAME=ELAN Touchscreen must therefore be emitted as one
        # shell assignment, rather than turning its second word into a command.
        # WALL_DISABLE_INPUT is pipe-separated, so '|' is not always safe here.
        local d esc rendered
        d="$(sed_delim "$key$val")"
        if [ "$shell_quote_values" = true ]; then
            case "$val" in
                ''|*[[:space:]]*) rendered="\"$val\"" ;;
                *) rendered="$val" ;;
            esac
        else
            rendered="$(compose_escape "$val")"
        fi
        esc="$(printf '%s' "$rendered" | sed -e 's/[\\&]/\\&/g')"
        sed -i -e "s${d}^$key=.*${d}$key=$esc   # VMTEST override ($var)${d}" "$f"
        log "  sim env override: $key=$val"
    done < <(printf '%s\n' "$overrides" | tr ';' '\n')
}

# stage_images_into_payload OUT_DIR IMAGES_OUT
#
# Q10.9 B+ ALL-IMAGES: copy the docker-save image tars produced by
# vmtest/export-images.sh into the deploy-payload's images/ subdir, so they ride
# onto BOTH ISO paths and land at /opt/homehub/images on the target, where
# firstboot.sh docker-loads them before `docker compose up -d`. The tars live in
# vmtest/.out/images by default — which render_seed_tree's repo copy EXCLUDES
# (via --exclude=vmtest/.out) — so this is the one place they enter the payload.
#
# GRACEFUL: if the staging dir is empty/missing, warn LOUDLY and still build the
# seed — the box will fall back to pulling at first boot (firstboot.sh handles
# that path), except naglight:local which has no registry and would then fail.
stage_images_into_payload() {
    local out_dir="$1" images_out="$2"
    local dest="$out_dir/iso-root/deploy-payload/images"
    mkdir -p "$dest"

    local had_nullglob=0
    shopt -q nullglob && had_nullglob=1
    shopt -s nullglob
    local tars=("$images_out"/*.tar "$images_out"/*.tar.zst)

    if [ "${#tars[@]}" -eq 0 ]; then
        [ "$had_nullglob" -eq 1 ] || shopt -u nullglob
        log "WARNING: no image tars found in $images_out — the payload will carry NO"
        log "  container images. Run  bash vmtest/export-images.sh  first to bake the"
        log "  Q10.9 B+ all-images payload, then rebuild. Without it the VM falls back"
        log "  to pulling at first boot (needs internet; naglight:local has no registry"
        log "  home and will fail to start)."
        return 0
    fi

    log "staging ${#tars[@]} image tar(s) into deploy-payload/images/ (Q10.9 B+ ALL-IMAGES)"
    local total=0 t
    for t in "${tars[@]}"; do
        # hardlink when the filesystem allows (saves ~1GB of C: — OI-6); else copy.
        cp -l "$t" "$dest/" 2>/dev/null || cp -f "$t" "$dest/"
        total=$(( total + $(stat -c%s "$t") ))
    done
    [ -f "$images_out/images.manifest.tsv" ] && cp -f "$images_out/images.manifest.tsv" "$dest/"
    [ -f "$images_out/profiles.stamp" ] && cp -f "$images_out/profiles.stamp" "$dest/"

    # ── DOES THIS BAKE MATCH THE .env THIS ISO IS ABOUT TO SHIP? ──────────────
    # THE CHECK THAT WOULD HAVE CAUGHT BOTH 2026-08-07 DEFECTS, and it is the
    # discipline stage_apt_into_payload has had all along: refuse a payload whose
    # baked half disagrees with its configured half, so drift is a refused BUILD
    # where someone can act on it rather than a first boot reaching for a
    # registry on a machine that may be on a wall.
    #
    # Both failures had the same shape and neither was visible afterwards: the
    # profile list was hardcoded here, then the caller passed no --env-file at
    # all. Each time the payload looked complete. The stamp records which .env
    # decided the set; this compares it against the one being staged beside it.
    #
    # WARNS RATHER THAN DIES, and that asymmetry with the apt side is deliberate.
    # A missing apt repo installs NOTHING — no sshd, no docker — and there is no
    # degraded mode. A short image set has one: firstboot pulls what it lacks, on
    # a box with a network. Refusing the build would also break every legitimate
    # caller that bakes deliberately narrow (the sim, the wall target, an
    # EXTRA_PROFILES bake). What it must never do is be SILENT, which is what it
    # was.
    local shipped_env="$out_dir/iso-root/deploy-payload/site/.env"
    [ -f "$shipped_env" ] || shipped_env="$out_dir/iso-root/deploy-payload/.env"
    if [ -f "$shipped_env" ] && [ -f "$images_out/profiles.stamp" ]; then
        local want got missing p
        want="$(sed -n 's/^[[:space:]]*COMPOSE_PROFILES[[:space:]]*=[[:space:]]*//p' "$shipped_env" \
                | tail -n1 | tr -d '"'\''' | tr ',' ' ')"
        got="$(awk -F'\t' '$1=="profiles"{print $2}' "$images_out/profiles.stamp")"
        missing=""
        for p in $want; do
            case " $got " in *" $p "*) ;; *) missing="$missing $p" ;; esac
        done
        if [ -n "$missing" ]; then
            log "WARNING: the .env on this ISO enables profile(s) that were NOT baked:$missing"
            log "  baked for: '${got:-<none>}'   shipping: '${want}'"
            log "  Those services will PULL from a registry at first boot, and \`docker compose"
            log "  up -d\` is all-or-nothing — one unreachable image stops the ENTIRE core stack"
            log "  (DNS, Caddy, tracker, Actual). Measured 2026-08-07."
            log "  Fix: bash vmtest/export-images.sh --env-file <the .env this ISO ships>"
        else
            log "image bake matches the shipped .env (profiles: '${want:-<none>}')"
        fi
    fi
    [ "$had_nullglob" -eq 1 ] || shopt -u nullglob

    log "deploy-payload/images/ = $(( total / 1024 / 1024 )) MB across ${#tars[@]} tar(s)"
    log "  -> lands at /opt/homehub/images on the target; firstboot.sh docker-loads it."
}

# ═══════════════════════════════════════════════════════════════════════════
#  THE BAKED APT REPO — an install that needs no network at all (2026-08-06)
#
#  autoinstall's `packages:` runs during curtin's install step, BEFORE any
#  late-command, so no local apt source a late-command could add is available to
#  it. Both images therefore ship `packages: []` and install everything from a
#  repo of frozen .debs carried on the payload — see the header of
#  stack/autoinstall/packages.list for the failure that forced it.
#
#  THREE PIECES, and they must agree:
#    stack/autoinstall[/wall]/packages.list   the names (tracked, the SSOT)
#    vmtest/export-apt.sh                     the debs, resolved + proven offline
#    late-command 3c                          reads the SAME list off the payload
#  packages_list_path/read_packages_list are the shared halves of the first;
#  stage_apt_into_payload is where the second is checked against it.
# ═══════════════════════════════════════════════════════════════════════════

# packages_list_path REPO_ROOT hub|wall — where THAT image's list lives.
packages_list_path() {
    case "$2" in
        hub)  printf '%s' "$1/stack/autoinstall/packages.list" ;;
        wall) printf '%s' "$1/stack/autoinstall/wall/packages.list" ;;
        kids) printf '%s' "$1/stack/autoinstall/kids/packages.list" ;;
        *)    die "packages_list_path: target must be hub, wall or kids (got '$2')" ;;
    esac
}

# optional_packages_list_path REPO_ROOT hub|wall — the BAKE-BUT-DO-NOT-INSTALL
# list, or empty when that image has none.
#
# Returns a path only if the file EXISTS: this list is optional by design, so a
# caller can bake it when present and behave exactly as before when it is not.
# The wall has no opt-in layer today and therefore no such file.
optional_packages_list_path() {
    local f
    case "$2" in
        hub)  f="$1/stack/autoinstall/packages.optional.list" ;;
        wall) f="$1/stack/autoinstall/wall/packages.optional.list" ;;
        kids) f="$1/stack/autoinstall/kids/packages.optional.list" ;;
        *)    die "optional_packages_list_path: target must be hub, wall or kids (got '$2')" ;;
    esac
    [ -f "$f" ] && printf '%s' "$f"
}

# read_packages_list FILE — one package name per line, comments and blanks off.
#
# THREE RULES, and they are stated here because four languages implement them:
# this function (the builders), a bash one-liner in each user-data's
# late-command 3c, `sed` in vmtest/assert-installed.sh, and Python in
# scripts/validate_config.py. Strip from `#` to end of line; strip all
# whitespace (a package name can contain none); drop what is left if empty.
# Anything more expressive would be a format only one of those four could read.
read_packages_list() {
    [ -f "$1" ] || die "read_packages_list: not found: $1"
    awk '{ sub(/#.*/, ""); gsub(/[[:space:]]/, ""); if (length($0)) print }' "$1"
}

# stage_icedrive_into_payload OUT_DIR ICEDRIVE_OUT
#
# Fold whatever export-icedrive.sh produced into the payload, beside the script
# that installs it, so the box finds it with no path knowledge of its own.
#
# TWO DESTINATIONS, PICKED BY THE ARTIFACT and not by the filename:
#   appimage -> deploy-payload/stack/remote-ui/   (setup-remote-ui.sh installs it)
#   cli      -> deploy-payload/stack/icedrive/    (setup-icedrive.sh installs it)
# export-icedrive.sh writes artifact.kind beside the binary saying which it is.
# Sniffing the filename instead is the kind of coupling that breaks quietly the
# day a name changes.
#
# THE HASH TRAVELS WITH IT, deliberately. export-icedrive.sh already verified the
# bytes, but an ISO can be re-burned and a payload can be edited, so the box
# re-checks before installing rather than trusting a claim made three steps
# earlier in a different process.
#
# ABSENT IS FINE AND SILENT-ISH, unlike the apt repo. A hub with no IceDrive is
# a hub with no offsite client and nothing else wrong - and it is this repo's
# DEFAULT, since the deployer ships the feature off. A hub with no baked apt
# repo is a bare Ubuntu with no sshd. Different stakes, different reaction.
stage_icedrive_into_payload() {
    local out_dir="$1" ice_out="$2"
    local kind dest name

    [ -f "$ice_out/artifact.kind" ] || {
        log "no IceDrive artifact to stage - the image carries no client"
        return 0
    }
    kind="$(tr -d '[:space:]' < "$ice_out/artifact.kind")"
    case "$kind" in
        appimage) dest="$out_dir/iso-root/deploy-payload/stack/remote-ui"; name="Icedrive.AppImage" ;;
        cli)      dest="$out_dir/iso-root/deploy-payload/stack/icedrive";  name="IcedriveCLI" ;;
        *) die "stage_icedrive_into_payload: unknown artifact kind '$kind' in $ice_out/artifact.kind" ;;
    esac

    # THE PAYLOAD ROOT IS ASSERTED, and this guard exists because its absence is
    # exactly how this function was broken from the day it was written.
    #
    # `iso-root/` was missing from both destinations between 2026-08-26 and
    # 2026-08-27. The staged binary went to $out_dir/deploy-payload/... - a
    # directory nothing reads - while the ISO is built from
    # $out_dir/iso-root/deploy-payload. mkdir -p happily created the wrong tree,
    # install succeeded, the log said "staged", and the ISO carried nothing.
    #
    # It was never noticed because icedrive.pin was unset until 2026-08-27, so
    # the function always returned at the "nothing to stage" branch above. The
    # first build that actually had an artifact to place is the build that found
    # it. mkdir -p can create any path you ask for, so the only way to catch a
    # wrong one is to require that the parent ALREADY exists.
    [ -d "$out_dir/iso-root/deploy-payload" ] || die "stage_icedrive_into_payload: $out_dir/iso-root/deploy-payload does not exist, so this would silently create a payload tree nothing reads. The repo copy runs before this; if it has not, the caller is out of order."
    [ -f "$ice_out/$name" ] || die "stage_icedrive_into_payload: artifact.kind says '$kind' but $ice_out/$name is missing. Re-run vmtest/export-icedrive.sh."
    [ -f "$ice_out/$name.sha256" ] || die "stage_icedrive_into_payload: $ice_out has a binary but no .sha256 beside it. The box refuses to install an unverified vendor binary, so this would ship a file it will not use."

    mkdir -p "$dest"
    install -m 0755 "$ice_out/$name"        "$dest/$name"
    install -m 0644 "$ice_out/$name.sha256" "$dest/$name.sha256"
    [ -f "$ice_out/$name.version" ]          && install -m 0644 "$ice_out/$name.version" "$dest/$name.version"

    log "deploy-payload/${dest##*deploy-payload/}/$name = $(( $(stat -c%s "$dest/$name") / 1024 / 1024 )) MB (+ its pinned sha256)"
}

# stage_apt_into_payload OUT_DIR APT_OUT TARGET
#
# Fold the repo vmtest/export-apt.sh produced into deploy-payload/apt/, so it
# rides both ISO paths and lands at <payload root>/apt on the target — where
# late-command 3c points a `deb [trusted=yes] file:///…` source at it and
# installs the whole list with no network.
#
# FATAL WHEN ABSENT, unlike stage_images_into_payload's graceful degrade, and
# the difference is the whole point. A hub with no baked IMAGES has a documented
# recovery: firstboot pulls at compose-up. A box with no baked PACKAGES has
# none — `packages:` is empty, so it installs nothing at all: no sshd, no
# docker, no cockpit. That is byte-for-byte the machine 2026-08-06 produced, and
# the install-completeness late-command would (correctly) refuse to finish,
# making the ISO a guaranteed-broken artifact. Refuse to build one instead.
# ALLOW_MISSING_APT=1 opts out, loudly, for exercising the seed machinery alone.
#
# AND THE STAMP IS CHECKED. The debs are frozen at export time; the names are
# read from the tracked list at INSTALL time. Export the repo, add a package,
# build the ISO, and the payload asks for something the repo has never heard of
# — an install that dies on a dead network, which is exactly the coupling being
# removed. export-apt.sh writes packages.baked.list beside the debs; this
# compares it to the list about to ride the same ISO and refuses a mismatch.
stage_apt_into_payload() {
    local out_dir="$1" apt_out="$2" target="$3"
    local dest="$out_dir/iso-root/deploy-payload/apt"
    local repo; repo="$(repo_root)"
    local list; list="$(packages_list_path "$repo" "$target")"

    if [ ! -f "$apt_out/Packages" ]; then
        if [ "${ALLOW_MISSING_APT:-0}" -eq 1 ]; then
            log "WARNING: ALLOW_MISSING_APT=1 — building a $target ISO with NO baked apt repo."
            log "  packages: is empty, so this image installs NOTHING: no sshd, no docker, no"
            log "  cockpit. The install-completeness late-command will refuse to finish it."
            log "  This image can exercise the seed/payload machinery and nothing else."
            return 0
        fi
        die "no baked apt repo at $apt_out (no Packages index there)" \
            "Both images ship 'packages: []' and install everything from this repo, so an ISO" \
            "built without it installs NOTHING — no sshd, no docker, no cockpit — which is the" \
            "2026-08-06 machine exactly. Bake it first:" \
            "  bash vmtest/export-apt.sh --target $target --out $apt_out" \
            "Deliberately without it: ALLOW_MISSING_APT=1 <this build command>"
    fi

    # Sorted, because --list can be pointed elsewhere and file order is not the
    # property under test — membership is. diff on the sorted sets names both
    # directions, which is what an operator needs to know which end is stale.
    local drift
    drift="$(diff <(read_packages_list "$list" | sort -u) \
                  <(read_packages_list "$apt_out/packages.baked.list" | sort -u) || true)"
    [ -z "$drift" ] || die \
        "the baked apt repo and $target's package list DISAGREE:" \
        "$drift" \
        "('<' is in ${list#"$repo"/} but NOT baked — the install would ask apt for a package that" \
        " is not in the repo and, with no network, die there. '>' is baked but no longer asked" \
        " for — harmless, but it means the repo predates the list.)" \
        "Re-bake it:  bash vmtest/export-apt.sh --target $target --out $apt_out"

    rm -rf "$dest"
    mkdir -p "$dest"
    local n total=0 f
    for f in "$apt_out"/*.deb "$apt_out"/Packages "$apt_out"/Packages.gz; do
        [ -f "$f" ] || continue
        # hardlink when the filesystem allows (saves ~180MB of C: — OI-6); else copy.
        cp -l "$f" "$dest/" 2>/dev/null || cp -f "$f" "$dest/"
        total=$(( total + $(stat -c%s "$f") ))
    done
    n="$(find "$dest" -name '*.deb' | wc -l)"
    [ "$n" -gt 0 ] || die "staged 0 .deb files from $apt_out — the repo directory has an index and no packages. Re-run vmtest/export-apt.sh."
    # The list travels with the debs as well as in the repo copy: late-command 3c
    # reads the payload's tracked stack/autoinstall copy, and this one is what an
    # operator standing at a half-installed box can read to see what was MEANT.
    cp -f "$apt_out/packages.baked.list" "$dest/packages.baked.list"

    log "deploy-payload/apt/ = $(( total / 1024 / 1024 )) MB across $n .deb(s), Packages index included"
    log "  -> lands at <payload>/apt on the target; late-command 3c installs the whole list from it, offline."
}

# ═══════════════════════════════════════════════════════════════════════════
#  IF-005 — the OfficeWallNaglight shell artifact (PKG-1)
#
#  That repo's `npm run dist` emits ONE build as TWO payloads, both stamped
#  with the same source commit (OfficeWallNaglight docs/design/packaging.md §4):
#
#    officewall-shell-<ver>-g<sha7>-linux-x64.tar.gz  -> the PANEL: unpacks to
#        app/, and app/wall-shell is what WALL_APP_CMD names.
#    officewall-site-<ver>-g<sha7>.tar.gz             -> the HUB: unpacks to
#        site/, which is the kiosk site's document root (stack/wall-shell/).
#
#  Two payloads because the same-origin contract forces it: NagLight sends no
#  CORS headers, so the renderer must be served by the origin that proxies
#  /api/* (the hub), while the Electron container is a process on the panel. A
#  hub and a panel whose stamps differ are a mismatched deploy — which is why
#  both stagers below LOG the commit they staged.
# ═══════════════════════════════════════════════════════════════════════════

# wall_dist_dir REPO_ROOT — where OfficeWallNaglight's `npm run dist` writes.
# Same sibling-checkout convention as scripts/ensure-local-images.sh (SIBLING_ROOT).
wall_dist_dir() {
    local sibling_root="${SIBLING_ROOT:-$(dirname "$1")}"
    printf '%s' "${WALL_SHELL_DIST:-$sibling_root/OfficeWallNaglight/dist}"
}

# find_wall_artifact DIST_DIR GLOB — echo the ONE matching artifact, or nothing.
#
# Refuses ambiguity and refuses a `-dirty` build. The dirty rule is the
# homehub.source.revision habit (a *:local artifact with no version is exactly
# what silently shipped three weeks stale on 2026-08-01): a build from an
# uncommitted tree cannot be reproduced from its own stamp, so an image must
# never carry one.
find_wall_artifact() {
    local dist_dir="$1" glob="$2"
    local had_nullglob=0
    shopt -q nullglob && had_nullglob=1
    shopt -s nullglob
    local matches=("$dist_dir"/$glob)
    [ "$had_nullglob" -eq 1 ] || shopt -u nullglob

    [ "${#matches[@]}" -eq 0 ] && return 0
    if [ "${#matches[@]}" -gt 1 ]; then
        die "more than one artifact matches $glob in $dist_dir:" \
            "$(printf '%s ' "${matches[@]##*/}")" \
            "Which one would ship is a coin flip. Clear the stale ones (npm run dist --clean) and rebuild."
    fi
    # BASENAME, not the whole path: `WALL_SHELL_DIST=/builds/pr-dirty-fix/dist`
    # is a directory name, not a claim about the artifact.
    case "${matches[0]##*/}" in
        *-dirty*)
            die "refusing to bake ${matches[0]##*/} — its filename says it was built from an" \
                "UNCOMMITTED tree, so the commit it names does not describe what is inside it" \
                "and the image could never be reproduced from its own stamp." \
                "Commit in OfficeWallNaglight, then re-run: npm run dist"
            ;;
    esac
    printf '%s' "${matches[0]}"
}

# assert_wall_artifact_contract REPO_ROOT TARBALL PROBE_DIR
#
# Cross-repo assertion: does this tarball still match the contract this image
# was WIRED against (packaging.md §4)? Three things are checked because each
# one, wrong, produces a black wall with no message on the screen:
#
#   1. app/wall-shell exists and is executable — `wall-kiosk.sh` keys everything
#      off `[ -x "${WALL_APP_CMD%% *}" ]`. If it is false the panel shows the
#      NOT INSTALLED screen, which is loud but wrong for a gate.
#   2. app/runtime/chrome-sandbox is 4755 root:root INSIDE the archive. Ubuntu
#      24.04 sets kernel.apparmor_restrict_unprivileged_userns=1, which closes
#      the namespace sandbox, so the SUID helper is the only route left and
#      Electron refuses to start without it. NTFS cannot express a setuid bit,
#      so this is the one property most likely to be silently lost.
#   3. every shared library the binary actually needs is a package this image
#      installs — see assert_electron_runtime_deps.
#
# 1 and 2 are read out of the ARCHIVE, not out of an extracted tree, because the
# extraction is exactly where the bits get lost.

# artifact_sha7 PATH — the g<sha7> stamp out of an artifact's filename.
artifact_sha7() {
    printf '%s' "$1" | sed -n 's/.*-g\([0-9a-f]\{7,\}\)\(-dirty\)\?\(-linux-x64\)\?\.tar\.gz$/\1/p'
}

# assert_payload_stamps_agree DIST_DIR KIND SHA7 — the mismatch nobody can see.
#
# PKG-1's whole argument for two payloads is that ONE build emits both with ONE
# source stamp, so a hub and a panel that disagree are visible rather than
# invisible. That argument is worth nothing if the builders never look. A review
# pointed out that each stager staged its own artifact and neither compared —
# so a shell tarball from one commit and a site tarball from another would both
# stage happily, and the "visible mismatch" would be two files nobody read.
#
# Checked here, where both are on the same disk, because it is the LAST moment
# they are: after this they ride different ISOs onto different machines.
assert_payload_stamps_agree() {
    local dist_dir="$1" kind="$2" sha7="$3" other other_sha7 other_glob
    [ -n "$sha7" ] || return 0
    case "$kind" in
        shell) other_glob='officewall-site-*.tar.gz' ;;
        site)  other_glob='officewall-shell-*-linux-x64.tar.gz' ;;
    esac
    local had_nullglob=0
    shopt -q nullglob && had_nullglob=1
    shopt -s nullglob
    local others=("$dist_dir"/$other_glob)
    [ "$had_nullglob" -eq 1 ] || shopt -u nullglob
    [ "${#others[@]}" -eq 1 ] || return 0     # absent or ambiguous: not this check's business

    other="${others[0]}"
    other_sha7="$(artifact_sha7 "$other")"
    [ -n "$other_sha7" ] || return 0
    [ "$sha7" = "$other_sha7" ] && return 0
    die "the two payloads of 'one build' come from DIFFERENT commits:" \
        "  staged here: g$sha7   other half: g$other_sha7 ($(basename "$other"))" \
        "The panel's container and the hub's renderer have to agree about /api/*," \
        "/media/* and the config shape, and a shared source stamp is the only thing" \
        "that proves they do. Rebuild both together: npm run dist  (it emits both)."
}

assert_wall_artifact_contract() {
    local repo_root="$1" tarball="$2" probe="$3" listing sandbox_line
    require_cmd tar "Install with: sudo apt-get install -y tar"

    listing="$probe/tar-listing.txt"
    mkdir -p "$probe"
    tar -tzvf "$tarball" > "$listing" || die "cannot read $tarball — is it a complete gzip?"
    python3 "$repo_root/scripts/assert_wall_capabilities.py" --shell "$tarball" || \
        die "Wall shell is missing the required release capabilities. Rebuild all OfficeWall artifacts."

    grep -qE '^-rwxr-xr-x .* app/wall-shell$' "$listing" || \
        die "$(basename "$tarball") has no executable app/wall-shell." \
            "WALL_APP_CMD=/opt/wall-panel/app/wall-shell is the contract wall-kiosk.sh tests with [ -x ]." \
            "Listing says: $(grep -E ' app/wall-shell$' "$listing" || echo '<absent>')"

    # The wrapper is only the front door. `[ -x wall-shell ]` can be true while
    # the two things it execs are broken — and BOTH of those failures are
    # invisible: the panel restarts every 3 s with nothing on screen, because
    # `[ -x ]` never becomes false. Assert what the wrapper itself requires.
    grep -qE '^-rwx.* app/runtime/electron$' "$listing" || \
        die "$(basename "$tarball")'s app/runtime/electron is not executable." \
            "The wrapper execs it; a non-executable runtime is a permanently dark panel." \
            "Listing says: $(grep -E ' app/runtime/electron$' "$listing" || echo '<absent>')"
    grep -qE ' app/runtime/resources/app/index\.html$' "$listing" || \
        die "$(basename "$tarball") has no app/runtime/resources/app/index.html — the application" \
            "bundle is missing, so Electron starts and has nothing to load. Rebuild in" \
            "OfficeWallNaglight (npm run dist); do not repack by hand."

    sandbox_line="$(grep -E ' app/runtime/chrome-sandbox$' "$listing" || true)"
    [ -n "$sandbox_line" ] || die "$(basename "$tarball") has no app/runtime/chrome-sandbox — Electron cannot start without it."
    case "$sandbox_line" in
        -rwsr-xr-x*root/root*) : ;;
        *)  die "app/runtime/chrome-sandbox is not 4755 root:root inside the archive:" \
                "$sandbox_line" \
                "Ubuntu 24.04 disables the unprivileged-userns sandbox, so the SUID helper is the" \
                "only route left and Electron exits rather than run unsandboxed. The panel would" \
                "crash-loop showing NOTHING — [ -x ] stays true, so the NOT INSTALLED screen never" \
                "fires. Rebuild in OfficeWallNaglight (npm run dist); do not repack by hand."
            ;;
    esac
    log "  artifact contract OK: app/wall-shell is -rwxr-xr-x, chrome-sandbox is 4755 root:root"
}

# assert_electron_runtime_deps REPO_ROOT TARBALL PROBE_DIR
#
# THE `ldd` CHECK, MOVED TO WHERE IT CAN STILL BE ACTED ON. On the panel the
# diagnosis is `ldd /opt/wall-panel/app/runtime/electron | grep 'not found'` —
# true, but by then the wall is black and someone has to drive to it. The build
# host cannot run the panel's loader, so it asserts the same thing statically
# and one step earlier:
#
#     every DT_NEEDED soname in the shipped binary
#       -> is mapped in stack/autoinstall/wall/electron-runtime-deps.tsv
#       -> whose package is in stack/autoinstall/wall/packages.list
#
# That closes the loop the doc alone leaves open: a Electron bump that adds a
# dependency now fails THIS build with the soname named, instead of producing a
# bootable image whose only symptom is a dark panel. (Verified 2026-08-02: with
# a correct install and none of these packages, Electron stops at
# "libnspr4.so: cannot open shared object file" — the list is load-bearing.)
assert_electron_runtime_deps() {
    local repo_root="$1" tarball="$2" probe="$3"
    local table="$repo_root/stack/autoinstall/wall/electron-runtime-deps.tsv"
    # THE LIST, NOT THE user-data. `packages:` is empty on both images since
    # 2026-08-06 (it runs before any late-command, so a baked repo cannot serve
    # it); the names live in packages.list, which is also what export-apt.sh
    # resolves and what late-command 3c installs. Reading the user-data here
    # would now find nothing and this check would pass vacuously — a check that
    # passes hardest when it can see nothing is the shape this file keeps
    # deleting.
    local pkg_list; pkg_list="$(packages_list_path "$repo_root" wall)"
    [ -f "$table" ] || die "not found: $table (the soname -> package map this check reads)"
    [ -f "$pkg_list" ] || die "not found: $pkg_list (the package list this check judges the map against)"
    [ -f "$probe/tar-listing.txt" ] || die "internal: assert_wall_artifact_contract must run first (it writes the listing this check reads)"
    require_cmd readelf "Install with: sudo apt-get install -y binutils"
    require_cmd python3 "Install it with: sudo apt-get install -y python3"

    mkdir -p "$probe"
    log "  reading the shipped binary's DT_NEEDED list (decompresses the archive once)"
    tar -xzf "$tarball" -C "$probe" app/runtime/electron app/build-info.json app/VERSION \
        || die "$(basename "$tarball") is missing one of app/runtime/electron, app/build-info.json, app/VERSION" \
               "— that is not the packaging.md §4 layout this image is wired against."

    # THE STAMP, READ FROM THE ARCHIVE. The filename check in find_wall_artifact
    # is a convention; this is the fact. A review pointed out that the refusal
    # message claimed to have read build-info.json when nothing had opened it —
    # a clean-looking filename around a dirty build would have sailed through.
    python3 - "$probe/app/build-info.json" <<'PY' || die "the artifact's own build-info.json says it was built from an UNCOMMITTED tree, whatever its filename says. Commit in OfficeWallNaglight and re-run: npm run dist"
import json, sys
info = json.load(open(sys.argv[1]))
sys.exit(1 if (info.get("source") or {}).get("dirty") else 0)
PY

    # The wall image's package list, one name per line, comments off.
    # Written to a FILE, then grepped — never `printf … | grep -q`. Under
    # pipefail an early-exiting grep SIGPIPEs the writer and the pipeline
    # reports failure, i.e. the check reports "package missing" precisely when
    # it FOUND the package. The same shape cost a good site tarball a refusal
    # ten lines below; once is enough.
    local declared declared_file="$probe/declared-packages.txt"
    declared="$(read_packages_list "$pkg_list")"
    [ -n "$declared" ] || die "no package names could be parsed out of $pkg_list"
    printf '%s\n' "$declared" > "$declared_file"

    # READELF INTO A FILE, AND CHECK IT WORKED. This used to be a here-document
    # wrapping a command substitution: if `readelf` failed — wrong binutils, a
    # truncated extraction, an architecture it does not know — the substitution
    # produced an EMPTY dependency list, the loop below ran zero times, and the
    # function logged "runtime deps OK". A check that passes hardest when it
    # cannot see anything is worse than no check, and a review found this one.
    local needed_list="$probe/dt-needed.txt"
    readelf -d "$probe/app/runtime/electron" > "$probe/readelf.txt" 2>&1 || \
        die "readelf could not read app/runtime/electron out of $(basename "$tarball"):" \
            "$(tail -n 3 "$probe/readelf.txt")" \
            "Without its DT_NEEDED list this build cannot tell whether the image installs" \
            "what the shell needs, and a missing library is a black wall. Refusing to guess."
    sed -n 's/.*NEEDED.*\[\(.*\)\]/\1/p' "$probe/readelf.txt" | sort -u > "$needed_list"
    [ -s "$needed_list" ] || \
        die "app/runtime/electron declares NO shared library dependencies at all." \
            "A dynamically-linked Electron binary has ~34 of them, so this is not a lucky" \
            "static build — it is a readelf that parsed something else, or a truncated" \
            "extraction. Refusing to record a pass this check did not earn."

    local soname pkg where missing_map="" missing_pkg=""
    while IFS= read -r soname; do
        [ -n "$soname" ] || continue
        # Column 1 = soname, 2 = package, 3 = where it comes from.
        local row
        row="$(awk -F'\t' -v s="$soname" '$1 == s { print $2 "\t" $3; exit }' "$table")"
        if [ -z "$row" ]; then
            missing_map="$missing_map $soname"
            continue
        fi
        pkg="${row%%$'\t'*}"
        where="${row#*$'\t'}"
        # `bundled` means "the artifact carries it" — so CHECK that it does,
        # rather than taking the table's word for it. A row marked bundled is
        # otherwise a hole straight through this whole check.
        if [ "$where" = "bundled" ]; then
            grep -qE " app/runtime/$soname\$" "$probe/tar-listing.txt" || \
                die "$table marks $soname as bundled with the artifact, but the artifact does" \
                    "not contain app/runtime/$soname. Either the packaging changed or the" \
                    "table is lying; both end as a black wall."
            continue
        fi
        [ "$where" = "image-packages" ] || continue
        grep -qxF "$pkg" "$declared_file" || missing_pkg="$missing_pkg $pkg($soname)"
    done < "$needed_list"

    [ -z "$missing_map" ] || \
        die "the shell artifact needs shared library(s) this repo has never heard of:$missing_map" \
            "A missing library is a BLACK WALL whose only diagnosis is ldd on the panel." \
            "Add each soname to $table with the Ubuntu package that provides it" \
            "(dpkg -S /usr/lib/x86_64-linux-gnu/<soname>), then add that package to" \
            "$pkg_list."
    [ -z "$missing_pkg" ] || \
        die "the wall image does not install package(s) the shell artifact needs:$missing_pkg" \
            "Add them to $pkg_list, then re-bake the offline repo:" \
            "  bash vmtest/export-apt.sh --target wall --out vmtest/.out-wall/apt" \
            "Without them Electron exits at load time and the panel crash-loops with nothing" \
            "on screen — [ -x ] is still true, so the NOT INSTALLED screen never fires either."
    log "  runtime deps OK: every DT_NEEDED soname maps to a package the wall image installs"
}

# stage_wall_shell_into_payload OUT_DIR REPO_ROOT — the PANEL half.
#
# Folds the shell tarball into deploy-payload/wall-app/, so it rides the seed
# ISO, lands at /opt/wall-panel/wall-app/ (late-command 3) and is untarred to
# /opt/wall-panel/app/ (late-command 3b) — AS ROOT, WITH tar, because a copy or
# an unzip drops the setuid bit.
#
# FAILS LOUDLY when the artifact is absent. That is deliberate and it is the
# opposite of stage_images_into_payload's graceful degrade: an image built
# without it boots to the NOT INSTALLED screen, which is the RIGHT behaviour on
# real hardware and the WRONG outcome for a gate — the gate would "run" and
# prove nothing. ALLOW_MISSING_SHELL=1 opts out, loudly, for exercising the
# image layer alone.
stage_wall_shell_into_payload() {
    local out_dir="$1" repo_root="$2"
    local dist_dir; dist_dir="$(wall_dist_dir "$repo_root")"
    local dest="$out_dir/iso-root/deploy-payload/wall-app"
    local probe="$out_dir/.artifact-probe"
    local tarball; tarball="$(find_wall_artifact "$dist_dir" 'officewall-shell-*-linux-x64.tar.gz')"

    if [ -z "$tarball" ]; then
        if [ "${ALLOW_MISSING_SHELL:-0}" -eq 1 ]; then
            log "WARNING: ALLOW_MISSING_SHELL=1 — building a wall ISO with NO shell artifact."
            log "  The panel WILL boot to the 'NOT INSTALLED' screen. This image can test the"
            log "  image layer (Wi-Fi, quirks, sleep, sync) and NOTHING about the kiosk."
            return 0
        fi
        die "no OfficeWallNaglight shell artifact in $dist_dir" \
            "An image built without it boots to the NOT INSTALLED screen — correct on real" \
            "hardware, useless as a gate, so this build refuses rather than hand you one." \
            "Build it:  cd $(dirname "$dist_dir") && npm install && npm run dist" \
            "Elsewhere: WALL_SHELL_DIST=/path/to/dist bash vmtest/build-wall-seed.sh" \
            "Deliberately without it: ALLOW_MISSING_SHELL=1 bash vmtest/build-wall-seed.sh"
    fi

    rm -rf "$probe"
    assert_wall_artifact_contract "$repo_root" "$tarball" "$probe"
    assert_electron_runtime_deps "$repo_root" "$tarball" "$probe"
    assert_payload_stamps_agree "$dist_dir" shell "$(artifact_sha7 "$tarball")"
    assert_coherent_wall_release "$repo_root" "$dist_dir"

    mkdir -p "$dest"
    # hardlink when the filesystem allows (saves ~110MB of C: — OI-6); else copy.
    cp -l "$tarball" "$dest/" 2>/dev/null || cp -f "$tarball" "$dest/"
    cp -f "$probe/app/build-info.json" "$dest/build-info.json"

    local rev size
    rev="$(sed -n 's/.*"revision"[^"]*"\([0-9a-f]*\)".*/\1/p' "$probe/app/build-info.json" | head -n1)"
    size=$(( $(stat -c%s "$tarball") / 1024 / 1024 ))
    log "deploy-payload/wall-app/ = ${size} MB — $(basename "$tarball")"
    log "  source commit ${rev:0:12}, shell version $(cat "$probe/app/VERSION" 2>/dev/null || echo '?')"
    log "  -> lands at /opt/wall-panel/wall-app/; user-data late-command 3b untars it to /opt/wall-panel/app/."
}

# wall_camera_option_configured WALL_ENV_FILE — true when the rendered
# wall.env enables any camera-related option (Item M, 2026-09-15 Owner
# ruling). Mirrored BY HAND in wall-firstboot.sh's own copy of this predicate
# (its runtime is the panel's own /etc/wall-panel/wall.env, not a build-time
# staged copy, so no shared shell module reaches both). Keep the two in sync.
#
# Any of the following counts:
#   WALL_ACCESS_MODE=local        local access needs the panel's own sensing
#   WALL_CAMERA_ENABLED=true      (TRUE/yes/1 also count, same as elsewhere)
#   WALL_CAMERA_DEVICE=<anything> a camera node is explicitly configured
#
# 2026-09-15 terra review #4: an earlier version of this function re-parsed
# the env file with three hand-written greps, independent of and slightly
# different from wall-firstboot.sh's load_env_file (e.g. a quoted
# WALL_CAMERA_DEVICE value, or one followed by a trailing comment, matched
# load_env_file's export but not this function's raw regex). Two parsers of
# the same file shape can only drift, so this now BORROWS load_env_file
# itself out of wall-firstboot.sh — the single source both a build-time
# script and a boot-time one now actually run — in a subshell, so nothing it
# exports leaks into the caller.
wall_camera_option_configured() {
    local env_file="$1"
    [ -f "$env_file" ] || return 1
    local firstboot; firstboot="$(repo_root)/stack/autoinstall/wall/wall-firstboot.sh"
    [ -f "$firstboot" ] || die "wall_camera_option_configured: cannot find $firstboot to borrow load_env_file from"
    (
        # shellcheck disable=SC1090
        eval "$(sed -n '/^load_env_file()/,/^}/p' "$firstboot")"
        if ! declare -F load_env_file >/dev/null; then
            echo "[vmtest] FATAL: could not extract load_env_file() out of $firstboot — has its shape changed?" >&2
            exit 2
        fi
        load_env_file "$env_file"
        [ "${WALL_ACCESS_MODE:-gateway}" = "local" ] && exit 0
        case "${WALL_CAMERA_ENABLED:-false}" in
            true|TRUE|yes|1) exit 0 ;;
        esac
        [ -n "${WALL_CAMERA_DEVICE:-}" ] && exit 0
        exit 1
    )
}

# stage_wall_sensors_into_payload OUT_DIR — carry the verified local runtime on
# every complete panel image, independently of whether a gateway is configured.
stage_wall_sensors_into_payload() {
    local out_dir="$1" source="${WALL_SENSOR_WHEELHOUSE:-/var/tmp/wall-sensor-wheelhouse/wheelhouse}"
    local destination="$out_dir/iso-root/deploy-payload/sensor-wheelhouse"
    if [ ! -d "$source" ]; then
        if [ "${ALLOW_MISSING_SENSORS:-0}" -eq 1 ]; then
            log "WARNING: ALLOW_MISSING_SENSORS=1 — panel image has no local sensor runtime."
            return 0
        fi
        die "sensor wheelhouse missing at $source" \
            "Build it with stack/autoinstall/wall/build-sensor-wheelhouse.sh, or set WALL_SENSOR_WHEELHOUSE." \
            "A complete panel image always carries sensors, even with no gateway configuration."
    fi
    python3 "$out_dir/iso-root/deploy-payload/stack/autoinstall/wall/check-wheelhouse-lock.py" \
        --expect "$out_dir/iso-root/deploy-payload/stack/autoinstall/wall/sensor-wheelhouse/requirements.lock" "$source" \
        || die "sensor wheelhouse does not match the reviewed image lock"
    rm -rf "$destination"
    mkdir -p "$destination"
    cp -a "$source/." "$destination/"
    log "deploy-payload/sensor-wheelhouse = verified offline local sensor runtime"

    # ── face model bundle (Item M, 2026-09-15 Owner ruling) ─────────────────
    # The bundle is a DEPENDENCY of any camera-related option, not a separate
    # optional package: an image built with a camera option on and no bundle
    # used to boot with face features permanently unready and nothing said so
    # until someone read the sensor's own runtime status. The predicate reads
    # the SAME rendered wall.env the panel itself will boot from
    # (deploy-payload/site/wall.env, staged by render_wall_seed_tree before
    # this function runs), so the build-time decision matches what the panel
    # will actually do at firstboot.
    local reviewed_manifest="$out_dir/iso-root/deploy-payload/stack/autoinstall/wall/sensor-models/manifest.json"
    local wall_env="$out_dir/iso-root/deploy-payload/site/wall.env"
    local camera_configured=0
    wall_camera_option_configured "$wall_env" && camera_configured=1

    if [ -n "${WALL_SENSOR_MODELS:-}" ]; then
        [ -d "$WALL_SENSOR_MODELS" ] || die "WALL_SENSOR_MODELS is not a directory"
        python3 "$out_dir/iso-root/deploy-payload/stack/autoinstall/wall/check-sensor-models.py" \
            --expect "$reviewed_manifest" "$WALL_SENSOR_MODELS" \
            || die "face model bundle at WALL_SENSOR_MODELS does not match the reviewed manifest" \
                   "$reviewed_manifest (digest mismatch, missing file, or a hand-edited manifest.json)."
        mkdir -p "$out_dir/iso-root/deploy-payload/sensor-models"
        cp -a "$WALL_SENSOR_MODELS/." "$out_dir/iso-root/deploy-payload/sensor-models/"
        log "deploy-payload/sensor-models = verified face model bundle (det_10g.onnx, w600k_r50.onnx)"
    elif [ "$camera_configured" -eq 1 ]; then
        die "wall.env enables a camera-related option (WALL_ACCESS_MODE=local, WALL_CAMERA_ENABLED=true," \
            "or WALL_CAMERA_DEVICE set) but no face model bundle was supplied (WALL_SENSOR_MODELS unset)." \
            "Face-shape presence and face unlock can never become ready without it; this build refuses" \
            "to produce an image whose face features silently can never work." \
            "Set WALL_SENSOR_MODELS=DIR to a reviewed local input holding det_10g.onnx, w600k_r50.onnx" \
            "and a manifest.json byte-identical to stack/autoinstall/wall/sensor-models/manifest.json" \
            "(see stack/autoinstall/wall/sensor-models/README.md)."
    else
        log "sensor models absent — no camera-related option configured, so this is NOT an error;" \
            "face remains unavailable; motion/Bluetooth/PIN remain usable"
    fi
}

# stage_wall_site_into_payload OUT_DIR REPO_ROOT — the HUB half.
#
# The kiosk site's document root (stack/wall-shell/, bind-mounted read-only into
# caddy as /srv/wall-shell) is empty in this repo BY DESIGN — the "no product
# source" constraint. The renderer therefore has to arrive as a payload, the way
# naglight:local does, and firstboot.sh unpacks it there before compose up.
#
# GRACEFUL, unlike the panel half: MiniPC-Deployer is public and
# OfficeWallNaglight is not, so a checkout without the sibling must still build
# a hub ISO. Without it the kiosk site serves 404 at / while /api/* works —
# the documented half-built state, not a bug. It IS a bug for the A19 gate,
# which is why the warning says so.
stage_wall_site_into_payload() {
    local out_dir="$1" repo_root="$2"
    local dist_dir; dist_dir="$(wall_dist_dir "$repo_root")"
    local dest="$out_dir/iso-root/deploy-payload/wall-site"
    local tarball; tarball="$(find_wall_artifact "$dist_dir" 'officewall-site-*.tar.gz')"

    if [ -z "$tarball" ]; then
        log "WARNING: no OfficeWallNaglight SITE artifact in $dist_dir — the hub's kiosk"
        log "  site will serve 404 at / (its /api/* proxy still works). That is the"
        log "  documented half-built state on a checkout without the private sibling,"
        log "  but it means a PANEL booted against this hub renders nothing. Build it with"
        log "  'npm run dist' in OfficeWallNaglight, or set WALL_SHELL_DIST."
        return 0
    fi

    # OPEN IT. The panel half is checked member-by-member; this one used to be
    # checked by FILENAME ALONE, so a truncated download or a tar with the wrong
    # internal layout sailed through the build, and firstboot's unpack failure
    # is only a WARNING (correct — a hub with no kiosk site is still a working
    # hub) which then gets stamped `.provisioned` and never retried. The symptom
    # would surface a session later, as a panel showing nothing.
    # Listing to a FILE first, not `tar … | grep -q`. Under `set -o pipefail`
    # (which both hub builders set) grep -q exits at the first match, tar takes
    # SIGPIPE, and the pipeline reports 141 — so the check fails hardest when
    # the file is CORRECT. Caught by exactly that: a good site tarball was
    # refused for having no site/index.html, which it did have.
    local site_listing="$out_dir/.site-listing.txt"
    tar -tzf "$tarball" > "$site_listing" 2>/dev/null || \
        die "$(basename "$tarball") is not a readable gzip — truncated download or a partial write." \
            "Rebuild it in OfficeWallNaglight (npm run dist)."
    grep -qx 'site/index.html' "$site_listing" || \
        die "$(basename "$tarball") has no site/index.html at its root." \
            "firstboot unpacks it with --strip-components=1 into the kiosk site's document" \
            "root (packaging.md §4), so the wrong layout means the site 404s at / with" \
            "nothing failing loudly anywhere. Rebuild it; do not repack by hand."

    assert_payload_stamps_agree "$dist_dir" site "$(artifact_sha7 "$tarball")"
    assert_coherent_wall_release "$repo_root" "$dist_dir"

    mkdir -p "$dest"
    cp -f "$tarball" "$dest/"
    [ -f "$dist_dir/build-info.json" ] && cp -f "$dist_dir/build-info.json" "$dest/build-info.json"
    log "deploy-payload/wall-site/ = $(basename "$tarball") ($(( $(stat -c%s "$tarball") / 1024 )) KB, site/index.html present)"
    log "  -> lands at /opt/homehub/wall-site/; firstboot.sh unpacks it into stack/wall-shell/."
    local gateway; gateway="$(find_wall_artifact "$dist_dir" 'officewall-gateway-*.tar.gz')"
    mkdir -p "$out_dir/iso-root/deploy-payload/wall-gateway"
    cp -f "$gateway" "$out_dir/iso-root/deploy-payload/wall-gateway/"
    log "  matching private gateway staged; the access overlay remains opt-in."
}

# Every supplied wall release is three coherent payloads. Public builds with no
# sibling remain supported, but a partial/stale release must never look complete.
assert_coherent_wall_release() {
    local repo_root="$1" dist_dir="$2" shell site gateway
    shell="$(find_wall_artifact "$dist_dir" 'officewall-shell-*-linux-x64.tar.gz')"
    site="$(find_wall_artifact "$dist_dir" 'officewall-site-*.tar.gz')"
    gateway="$(find_wall_artifact "$dist_dir" 'officewall-gateway-*.tar.gz')"
    [ -n "$shell" ] && [ -n "$site" ] && [ -n "$gateway" ] || \
        die "Incomplete wall release: shell, site and private gateway are all required. Rebuild with npm run dist."
    python3 "$repo_root/scripts/assert_wall_capabilities.py" --shell "$shell" --site "$site" --gateway "$gateway" || \
        die "Wall release layout/capabilities/full source stamps do not agree."
}

# render_wall_seed_tree REPO_ROOT OUT_DIR CALLER_NAME
#
# The wall panel's equivalent of render_seed_tree: materializes
# $OUT_DIR/iso-root/{user-data,meta-data,deploy-payload/} from the REAL
# stack/autoinstall/wall/ files with SIM values substituted, plus a filled SIM
# wall.env in deploy-payload/site/.
#
# TWO PATHS, AND MIXING THEM IS THE DANGEROUS OUTCOME. Same seam as the hub's
# (A14): with WALL_SITE_DIR pointing at Personal's materialised
# `homelab\deploy\out\wall`, this is a REAL build — take `user-data.filled`
# verbatim, stage the real `wall.env`, and skip every sim substitution. Without
# it, everything is a throwaway placeholder for a local VM.
#
# Containment for the sim path is the reason a sim ISO is safe to have lying
# around: the disk pin is rewritten to `model: Virtual_Disk`, which ONLY a
# Hyper-V synthetic disk reports. On real hardware it matches nothing and the
# unattended install HALTS (a match: that matches nothing is fail-safe; an
# absent one is not). The panel's own pin — `model: KINGSTON*RBU-SNS8152S3256GG2`
# — must not survive into a sim image, because a sim ISO written to a USB stick
# would then be able to wipe the real panel. The production path has the mirror
# containment: it refuses a `Virtual_Disk` pin, which on real hardware would
# halt every install with nothing explaining why.
render_wall_seed_tree() {
    local repo_root="$1" out_dir="$2" caller="$3"
    local src="$repo_root/stack/autoinstall/wall"

    [ -f "$src/user-data" ] || die "not found: $src/user-data (run from a MiniPC-Deployer checkout)"
    [ -f "$src/meta-data" ] || die "not found: $src/meta-data"
    [ -f "$src/wall.env.example" ] || die "not found: $src/wall.env.example"
    require_cmd openssl "Install with: sudo apt-get install -y openssl"

    # WALL_SITE_DIR set but no user-data.filled would be a SILENT DOWNGRADE, the
    # hub's exact lesson: the real wall.env (with the Wi-Fi PSK) would still be
    # staged while user-data fell through to the sim seds below — producing a
    # "production" stick with allow-pw: true, a known sim password hash, and a
    # disk pin that matches nothing on the panel. Refuse instead of mixing.
    WALL_BUILD_KIND=sim   # exported for the caller's summary
    if [ -n "${WALL_SITE_DIR:-}" ]; then
        [ -d "$WALL_SITE_DIR" ] || die "WALL_SITE_DIR=$WALL_SITE_DIR is not a directory"
        [ -f "$WALL_SITE_DIR/user-data.filled" ] || \
            die "WALL_SITE_DIR=$WALL_SITE_DIR has no user-data.filled — refusing to stage the real" \
                "wall.env (it carries the Wi-Fi PSK) onto a SIM-substituted user-data." \
                "Run:  pwsh Materialize-Deploy.ps1 -Image wall   (Personal\\homelab\\deploy)"
        WALL_BUILD_KIND=production
    fi

    [ "${CLEAN:-0}" -eq 1 ] && wipe_build_dir "$out_dir"
    mark_build_dir "$out_dir"

    mkdir -p "$out_dir/ssh" "$out_dir/iso-root/deploy-payload" "$out_dir/secrets"
    chmod 700 "$out_dir/ssh" "$out_dir/secrets"

    local user_data_out="$out_dir/iso-root/user-data"

    if [ "$WALL_BUILD_KIND" = "production" ]; then
        log "PRODUCTION: using $WALL_SITE_DIR/user-data.filled (real key + real disk pin; no sim substitution)"
        SSH_KEY=""; CREDS_FILE=""
        cp "$WALL_SITE_DIR/user-data.filled" "$user_data_out"

        # Every guard is ANCHORED TO AN ACTIVE SETTING, never to a substring:
        # this file is the tracked user-data with placeholders filled, and the
        # tracked user-data explains each of these things in a COMMENT that
        # quotes the placeholder. A naive grep refuses a perfectly good
        # production build — which is exactly what happened to the hub's
        # equivalent guards on 2026-07-30.
        grep -Eq '^[[:space:]]*[A-Za-z_-]+:.*REPLACE_WITH' "$user_data_out" && \
            die "user-data.filled has an ACTIVE setting still holding a REPLACE_WITH placeholder — re-run Materialize-Deploy.ps1 -Image wall and fix what it names."
        grep -Eq '^[[:space:]]*allow-pw:[[:space:]]*true' "$user_data_out" && \
            die "user-data.filled sets allow-pw: true — the panel is SSH-key-only, same posture as the hub. Refusing to bake it."
        # THE MOST DESTRUCTIVE LINE IN THE PROJECT IS THE UNGUARDED ONE.
        # `storage: layout:` wipes whatever Subiquity selects, unattended, and
        # without a `match:` it picks by heuristic.
        grep -Eq '^[[:space:]]+(path|serial|model|wwn):' "$user_data_out" || \
            die "user-data.filled has no storage.layout match: — the unattended wipe would pick a disk by heuristic. Re-run Materialize-Deploy.ps1 -Image wall (its out\\ tree is stale)."
        grep -Eq '^[[:space:]]+model:[[:space:]]*Virtual_Disk' "$user_data_out" && \
            die "user-data.filled pins model: Virtual_Disk — that is the SIM pin, and only a Hyper-V synthetic disk reports it. On the real panel it would match nothing and every install would halt with nothing on screen explaining why. This stick was built from a sim artifact; re-run Materialize-Deploy.ps1 -Image wall."
        # The panel has NO RJ45 (hardware baseline 2026-07-26). A production
        # image whose network block lost its `wifis:` stanza has no network at
        # all — and no way to tell you, because telling you needs the network.
        grep -Eq '^[[:space:]]*wifis:' "$user_data_out" || \
            die "user-data.filled declares no wifis: — the panel has no ethernet port, so this image would come up with NO network and no way to reach it. Refusing to bake it."
    else

    ensure_sim_ssh_key "$out_dir"
    local ssh_pubkey; ssh_pubkey="$(cat "$SSH_KEY.pub")"

    # ── SIM console password ─────────────────────────────────────────────────
    # Production is SSH-key-only with a LOCKED password, and tty1 autologins
    # into cage — so on a real panel there is no console shell at all. In a VM
    # that would mean a black kiosk and no way in if the network misbehaves,
    # which is the state you most need a way in for. The sim therefore unlocks
    # a password so Ctrl+Alt+F2 gets a login. NEVER on the real panel.
    local creds_file="$out_dir/secrets/creds.env" sim_password sim_password_hash
    CREDS_FILE="$creds_file"   # exported for the caller
    if [ ! -f "$creds_file" ]; then
        sim_password="wallvm-$(openssl rand -hex 6)"
        sim_password_hash="$(openssl passwd -6 "$sim_password")"
        {
            sim_banner "$caller"
            echo "SIM_CONSOLE_PASSWORD=$sim_password"
            echo "SIM_CONSOLE_PASSWORD_HASH=$sim_password_hash"
        } > "$creds_file"
        chmod 600 "$creds_file"
    else
        log "reusing existing SIM secrets at $creds_file (pass --clean to regenerate)"
        # By grep, not by sourcing: the hash contains '$N$...' crypt syntax that
        # bash would try to expand as positional parameters under `set -u`.
        sim_password="$(grep '^SIM_CONSOLE_PASSWORD=' "$creds_file" | cut -d= -f2-)"
        sim_password_hash="$(grep '^SIM_CONSOLE_PASSWORD_HASH=' "$creds_file" | cut -d= -f2-)"
    fi

    # ── user-data: identity + console + disk pin ─────────────────────────────
    sed \
        -e "s#- \"ssh-ed25519 AAAA_REPLACE_WITH_YOUR_PUBLIC_KEY you@host\"#- \"$ssh_pubkey\"#" \
        -e 's/allow-pw: false/allow-pw: true   # VMTEST ONLY - the real panel is key-only/' \
        -e "s|password: \"!\"|password: \"$sim_password_hash\"   # VMTEST ONLY sim password, see the builder's secrets/creds.env|" \
        -e 's/hostname: wall-panel/hostname: wall-panel-vmtest/' \
        -e 's/realname: "Office Wall Panel"/realname: "Office Wall Panel VM Test"/' \
        -e 's|^\([[:space:]]*\)model: KINGSTON.*|\1model: Virtual_Disk|' \
        "$src/user-data" > "$user_data_out"

    # ── Wi-Fi -> ethernet, because Hyper-V cannot emulate a radio ────────────
    # The panel has no RJ45 on real hardware, so the shipped user-data declares
    # `wifis:` — and the INSTALLER needs the network for apt. A VM given that
    # block configures nothing, installs nothing, and dies fetching `cage` with
    # apt exit 100 (the same failure the hub image hit in 81eb3a4, three steps
    # downstream of the real cause). Swap the whole block for the hub's ethernet
    # matcher, `e*` not `en*`: Hyper-V's VMBus NIC comes up as `eth0`, which
    # predictable naming never touches.
    #
    # THE CONSEQUENCE IS THE POINT, AND §3 MUST STATE IT: a gate run this way
    # proves the kiosk/identity/render path and proves NOTHING about the Wi-Fi
    # path — not `macaddress: permanent`, not powersave-off, not the DHCP
    # reservation the /32 allow-list is keyed to. Those stay hardware-only (C7).
    awk '
        /^    wifis:/ {
            print "    ethernets:"
            print "      any-eth:"
            print "        match:"
            print "          name: \"e*\""
            print "        dhcp4: true"
            skip = 1
            next
        }
        skip && /^  [^ ]/ { skip = 0 }
        !skip
    ' "$user_data_out" > "$user_data_out.tmp" && mv "$user_data_out.tmp" "$user_data_out"

    # ── every substitution above is a silent no-op if its source string moved ─
    grep -q "REPLACE_WITH_YOUR_PUBLIC_KEY" "$user_data_out" && die "SSH placeholder substitution failed"
    grep -Eq '^[[:space:]]*hostname: wall-panel-vmtest$' "$user_data_out" || \
        die "hostname substitution did not apply — stack/autoinstall/wall/user-data no longer says 'hostname: wall-panel'. The sim ISO would boot claiming the PRODUCTION hostname, and the hub's /32 allow-list is keyed to a specific panel. Update the sed above."
    grep -Eq '^[[:space:]]*realname: "Office Wall Panel VM Test"$' "$user_data_out" || \
        die "realname substitution did not apply — stack/autoinstall/wall/user-data no longer says 'realname: \"Office Wall Panel\"'. Update the sed above."
    grep -Eq '^[[:space:]]+model: Virtual_Disk$' "$user_data_out" || \
        die "vmtest storage pin was NOT applied — stack/autoinstall/wall/user-data's storage match is no longer 'model: KINGSTON...', so the sed above silently did nothing. Refusing to build a sim ISO whose disk pin is unreviewed."
    # ANCHORED TO AN ACTIVE SETTING, not to the substring. The shipped user-data
    # explains the pin in a COMMENT that names the disk ("KINGSTON
    # RBU-SNS8152S3256GG2, 238.5 GB — 2026-07-26 baseline"), so a naive grep
    # refuses a perfectly good sim build. Exactly the lesson the hub's
    # user-data.filled guards learned on 2026-07-30, re-learned here.
    grep -Eq '^[[:space:]]*[A-Za-z_.-]+:[^#]*KINGSTON' "$user_data_out" && \
        die "the sim user-data still names the PANEL'S REAL DISK MODEL in an active setting — a sim ISO must only ever be able to select a virtual disk. Refusing to build."
    grep -Eq '^[[:space:]]+(path|serial|wwn):' "$user_data_out" && \
        die "the sim user-data carries a real-hardware disk match (path/serial/wwn). Refusing to build."
    grep -Eq '^[[:space:]]*ethernets:$' "$user_data_out" || \
        die "the wifis: -> ethernets: rewrite did not apply — stack/autoinstall/wall/user-data's network block changed shape. A VM would install with NO network and die fetching packages. Update the awk above."
    grep -qE '^[[:space:]]*(wifis|access-points):' "$user_data_out" && \
        die "the sim user-data still declares Wi-Fi — Hyper-V cannot emulate a radio and the installer would have no network. The awk above did not consume the whole block."
    grep -q 'REPLACE_WITH_WIFI' "$user_data_out" && \
        die "the sim user-data still carries Wi-Fi placeholders. The awk above did not consume the whole block."

    apply_sim_lab_netplan "$user_data_out" panel
    fi

    # See the hub's equivalent: production takes user-data.filled verbatim, so
    # the lab knobs would be accepted and discarded.
    if [ "$WALL_BUILD_KIND" = "production" ] && [ -n "${SIM_LAB_ADDR:-}" ]; then
        die "SIM_LAB_* is set on a PRODUCTION wall build (WALL_SITE_DIR=$WALL_SITE_DIR). The A19 lab" \
            "network is a sim-only rewrite and production user-data.filled is taken verbatim, so" \
            "these knobs would be silently discarded. Unset them, or drop WALL_SITE_DIR."
    fi

    # Does Subiquity actually ACCEPT this file, and WHICH DISK will it wipe?
    # Both apply to BOTH branches — the production one most of all, since nobody
    # re-reads a generated file.
    validate_autoinstall_yaml "$user_data_out"
    assert_storage_pin "$user_data_out" "$WALL_BUILD_KIND"

    # ── meta-data: a FRESH instance-id per build, always ─────────────────────
    # cloud-init uses instance-id to decide whether this is a new instance, so a
    # repeated one can make it skip first-boot work entirely. The hostname is
    # marked only on the sim path — a production panel must answer to
    # `wall-panel`, which is what the kiosk site's records point at.
    local iid="wall-panel-$(date +%Y%m%d%H%M%S)" hostname_sed='' expect_host='wall-panel'
    if [ "$WALL_BUILD_KIND" = "sim" ]; then
        iid="wall-panel-vmtest-$(date +%Y%m%d%H%M%S)"
        hostname_sed='s/local-hostname: wall-panel/local-hostname: wall-panel-vmtest/'
        expect_host='wall-panel-vmtest'
    fi
    sed -e "s/instance-id: wall-panel-001/instance-id: $iid/" \
        ${hostname_sed:+-e "$hostname_sed"} \
        "$src/meta-data" > "$out_dir/iso-root/meta-data"
    grep -Eq "^local-hostname: ${expect_host}\$" "$out_dir/iso-root/meta-data" || \
        die "meta-data local-hostname is not '$expect_host' — stack/autoinstall/wall/meta-data changed shape. Update the sed above."
    grep -Eq '^instance-id: wall-panel-(vmtest-)?[0-9]+$' "$out_dir/iso-root/meta-data" || \
        die "meta-data instance-id substitution did not apply — cloud-init could treat this as a repeat instance and skip first-boot work. Update the sed above."

    copy_repo_into_payload "$repo_root" "$out_dir/iso-root/deploy-payload"

    if [ "$WALL_BUILD_KIND" = "production" ]; then
        stage_wall_site_files "$WALL_SITE_DIR" "$out_dir/iso-root/deploy-payload"
    else
        render_sim_wall_env "$repo_root" "$out_dir/iso-root/deploy-payload" "$caller"
    fi
}

# stage_wall_site_files SITE_DIR PAYLOAD_DIR — the PRODUCTION config payload.
#
# Personal's `Materialize-Deploy.ps1 -Image wall` writes `wall.env` and
# `user-data.filled` into `homelab\deploy\out\wall`. The first lands here (and
# then at /etc/wall-panel/wall.env, 0600, via late-command 4a); the second was
# already consumed above.
#
# ONE CREDENTIAL FILE since Q-S7 (the Owner, 2026-08-05). The panel still has
# two media sources on two hosts, but they no longer authenticate the same way:
#   music  //homehub/Media       ANONYMOUS — an unauthenticated guest mount, so
#                                there is NO credential file and none is wanted
#   frame  //MINI-SERV/Picture…  cifs-frame.creds, the Mini-serv `share` account
#                                -> MEDIA_FRAME_CIFS_CREDENTIALS
# The frame credential is staged IF PRESENT and reported when absent, because a
# missing one is a blank wall. There is nothing to report for music: a panel
# with no HOMEHUB credential is the DESIGNED state, not a half-configured one.
#
# THE RETIRED SINGLE `cifs.creds` IS REFUSED RATHER THAN IGNORED. Before OI-18 the
# materialiser wrote one file of that name for the wall image. A stale out\wall\
# from that era would stage nothing under the new names, log two absences, and
# produce a panel with no media at all — the failure looking like "Personal never
# emitted anything" rather than "you are baking a stale directory". Name it.
stage_wall_site_files() {
    local site_dir="$1" payload_dir="$2"
    local site_out="$payload_dir/site" staged=0 f
    mkdir -p "$site_out"
    for f in wall.env cifs-frame.creds; do
        if [ -f "$site_dir/$f" ]; then
            install -m 600 "$site_dir/$f" "$site_out/$f"
            log "  site/ += $f"
            staged=$((staged + 1))
        fi
    done
    [ -f "$site_out/wall.env" ] || \
        die "$site_dir has user-data.filled but no wall.env — the panel would fall back to" \
            "wall.env.example, i.e. REPLACE_WITH placeholders for the Wi-Fi SSID/PSK and the" \
            "kiosk host, and come up with no network and no origin. Re-run" \
            "Materialize-Deploy.ps1 -Image wall."
    if [ -f "$site_dir/cifs.creds" ]; then
        die "$site_dir carries a single 'cifs.creds' — that is the PRE-OI-18 shape, and it is" \
            "a stale materialisation, not a valid one. The panel mounts two sources: music from" \
            "HOMEHUB ANONYMOUSLY (no credential at all, Q-S7) and frame video from Mini-serv with" \
            "cifs-frame.creds. Re-run:" \
            "pwsh Materialize-Deploy.ps1 -Image wall   (Personal\\homelab\\deploy)"
    fi
    # A STALE MUSIC CREDENTIAL IS REFUSED, NOT SKIPPED — same reasoning as the
    # pre-OI-18 file above, with a sharper edge: this one is a HOMEHUB Samba
    # password, and baking it would put a credential for the box that holds the
    # private document trees onto a wall-mounted panel. Q-S7 removed the reason
    # for it to exist; silently not staging it would leave the operator thinking
    # the file still mattered and the account still had to be kept alive.
    if [ -f "$site_dir/cifs-music.creds" ]; then
        die "$site_dir carries 'cifs-music.creds', which is a STALE materialisation from before" \
            "2026-08-05. //homehub/Media is now an ANONYMOUS read-only share (storage-map Q-S7)," \
            "the music mount presents no credential, and the HOMEHUB 'share' account that file" \
            "holds has been retired — baking it would ship a HOMEHUB password to a wall-mounted" \
            "panel for nothing. Delete it and re-run:" \
            "pwsh Materialize-Deploy.ps1 -Image wall   (Personal\\homelab\\deploy)"
    fi
    # THE SIM'S TLS ESCAPE HATCH MUST NEVER REACH A WALL. render_sim_wall_env
    # puts --ignore-certificate-errors in the sim WALL_APP_CMD because the gate
    # hub mints its own certs; a real panel talks to a real hub with a real
    # public cert, and a panel that ignores certificate errors would accept any
    # interception of the ONE origin that carries the household's identity
    # header. A materialised wall.env can only carry it by being copied from a
    # sim one, which is exactly the mistake worth naming.
    grep -qE '^WALL_APP_CMD=.*--ignore-certificate-errors' "$site_out/wall.env" && \
        die "$site_dir/wall.env sets WALL_APP_CMD with --ignore-certificate-errors. That is a SIM-ONLY" \
            "flag (the gate hub serves the kiosk site from Caddy's internal CA) and it disables" \
            "certificate validation for the origin that injects this household's identity header." \
            "Remove it and re-run Materialize-Deploy.ps1 -Image wall."

    [ -f "$site_out/cifs-frame.creds" ] || \
        log "NOTE: no cifs-frame.creds in $site_dir — the panel cannot mount its FRAME VIDEO" \
            "share (Mini-serv), so the wall shows no picture-frame content. It comes from the" \
            "household store key 'CifsCredential' (the 'share' account, A11(v)/A10(v))."
    log "PRODUCTION build: $staged wall config file(s) staged; sim wall.env generation SKIPPED"
}

# render_sim_wall_env REPO_ROOT PAYLOAD_DIR CALLER — the SIM /etc/wall-panel/wall.env.
#
# Written to deploy-payload/site/wall.env; late-command 4a installs it 0600 and
# late-command 4's "seed from the example" then no-ops. `site/` is the same
# name the hub image uses for materialised config, so the panel gains the same
# seam the day something fills it.
#
# Every value is a DELIBERATE sim choice, and four of them are choices a reader
# will otherwise think are mistakes:
render_sim_wall_env() {
    local repo_root="$1" payload_dir="$2" caller="$3"
    local src="$repo_root/stack/autoinstall/wall/wall.env.example"
    local site_out="$payload_dir/site"
    local env_out="$site_out/wall.env"

    mkdir -p "$site_out"
    cp "$src" "$env_out"

    # The origin the shell loads. Must resolve, from the panel, to the hub —
    # §3 sets it to a name the hub's Technitium answers for.
    set_env_key "$env_out" WALL_HOST "${WALL_SIM_HOST:-wall.vmtest.sim.invalid}"
    set_env_key "$env_out" WALL_PORT "${WALL_SIM_PORT:-8443}"

    # THE DEFAULT STAYS `.invalid` ON PURPOSE — an ordinary sim panel must never
    # be able to reach a real host, and a name nothing will resolve is the
    # strongest form of that. But a LAB panel is one that has to reach the hub,
    # so in that case the same property is fatal: see assert_stub_resolvable.
    # Judged only when SIM_LAB_ADDR says this is a lab build.
    if [ -n "${SIM_LAB_ADDR:-}" ]; then
        assert_stub_resolvable "${WALL_SIM_HOST:-wall.vmtest.sim.invalid}" \
            "WALL_HOST on an A19 lab build (set WALL_SIM_HOST=…)"
    fi

    # Wi-Fi: FILLED, and never used. The sim user-data installs an ethernet
    # netplan (see render_wall_seed_tree), so wall-firstboot.sh would render a
    # SECOND, wireless netplan from these values against an interface that does
    # not exist. They are non-placeholder so firstboot does not warn about
    # REPLACE_WITH, and obviously fake so nobody mistakes them for the house.
    set_env_key "$env_out" WIFI_SSID "vmtest-no-radio-in-hyperv"
    set_env_key "$env_out" WIFI_PSK "vmtest-not-a-real-psk"

    # DOOR: filled but unreachable. The broker starts idle, so this never opens
    # a connection during the gate; if a tester explicitly selects Door, the
    # reserved .invalid name makes the synthetic limitation unmistakable and
    # guarantees the VM cannot contact a household camera.
    set_env_key "$env_out" DOORBELL_RTSP_HOST "vmtest-no-camera.invalid"
    set_env_key "$env_out" DOORBELL_RTSP_PASSWORD "vmtest-not-a-real-camera-secret"
    # MOTION: explicit conservative SIM values. The all-frame approach polygon keeps the
    # syntax exercisable without encoding a real property's layout; a tiny corner
    # road polygon and no ignore polygons make the fixture topology-free. The .invalid
    # host above means these values still cannot start a real capture.
    set_env_key "$env_out" DOORBELL_MOTION_ENABLED "false"
    set_env_key "$env_out" DOORBELL_MOTION_CALIBRATED "false"
    set_env_key "$env_out" DOORBELL_MOTION_SAMPLE_FPS "2"
    set_env_key "$env_out" DOORBELL_MOTION_MIN_AREA_RATIO "0.01"
    set_env_key "$env_out" DOORBELL_MOTION_PERSISTENCE_SECONDS "2"
    set_env_key "$env_out" DOORBELL_MOTION_DWELL_SECONDS "3"
    set_env_key "$env_out" DOORBELL_MOTION_STATIONARY_RATIO "0.02"
    set_env_key "$env_out" DOORBELL_MOTION_APPROACH_POLYGON "0,0;1,0;1,1;0,1"
    set_env_key "$env_out" DOORBELL_MOTION_ROAD_POLYGON "0,0;0.1,0;0.1,0.1;0,0.1"
    set_env_key "$env_out" DOORBELL_MOTION_IGNORE_POLYGONS ""
    set_env_key "$env_out" DOORBELL_MOTION_DIAGNOSTICS "false"

    # SLEEP: `backlight`, not the production `suspend`. A gate VM that suspends
    # itself at 22:00 is indistinguishable from a gate VM that died, and its
    # RTC wake is the host's clock, not the panel's firmware. backlight mode is
    # additionally INERT here — a Hyper-V guest has no /sys/class/backlight, so
    # wall-sleep.sh logs that it cannot dim and leaves the screen up, which is
    # what a screen-capture gate needs. D-W4 is hardware-only either way.
    set_env_key "$env_out" SLEEP_MODE "backlight"
    set_env_key "$env_out" SLEEP_RTC_WAKE "false"

    # MEDIA: sim builds skip Samba (no smb.conf.fragment), so there is nothing
    # to mount. BOTH sources are left obviously-invalid rather than plausible:
    # wall-sync.service will FAIL loudly at boot, which is the honest state — a
    # green sync unit with no media would be a lie (and is exactly what the
    # panel's own docs promise). Frame video and the local music library are OUT
    # OF SCOPE for the A19 gate; that is a stated delta, not a failure.
    #
    # BOTH, and named for their real hosts (OI-18 exit (b), 2026-08-03): the
    # panel mounts two shares on two machines, and a sim env that filled only one
    # would leave the other at its REPLACE_WITH placeholder — which fails with a
    # DIFFERENT message ("still the shipped placeholder") and would have read, in
    # a gate journal, as the sim renderer having missed a key.
    #
    # `.invalid` is reserved by RFC 6761 and can never resolve, so neither of
    # these can accidentally reach a real box on someone's LAN.
    set_env_key "$env_out" MEDIA_MUSIC_SHARE_UNC "//vmtest-no-samba.invalid/Media"
    set_env_key "$env_out" MEDIA_FRAME_SHARE_UNC "//vmtest-no-miniserv.invalid/PictureFrameVideos"

    # THE KIOSK COMMAND, and TWO sim deltas ride in it. wall-kiosk.sh
    # word-splits WALL_APP_CMD and tests only its FIRST word with [ -x ], so
    # flags ride along without a second knob and without repackaging
    # (packaging.md §2.3).
    #
    #   --disable-gpu                Hyper-V's hyperv_drm exposes /dev/dri/card1
    #                                with NO renderD* node, so hardware GL has
    #                                nothing to bind to.
    #   --ignore-certificate-errors  The sim hub serves the kiosk site from
    #                                Caddy's INTERNAL CA (apply_sim_caddy_local_
    #                                certs) — public ACME cannot validate a
    #                                `.invalid` name. Nothing can put that root
    #                                into this image: it does not exist until
    #                                the hub's first boot, which is after this
    #                                ISO is written.
    #
    # THIS GATE THEREFORE PROVES NOTHING ABOUT TLS TRUST, and that belongs in
    # the writeup beside the Wi-Fi delta, not in a footnote. A sim panel can
    # only ever be pointed at a `.invalid` host (WALL_HOST's default and the
    # refusal below), so the flag cannot reach anything real — and a PRODUCTION
    # wall build carrying it is refused outright in stage_wall_site_files.
    set_env_key "$env_out" WALL_APP_CMD \
        "/opt/wall-panel/app/wall-shell ${WALL_SIM_APP_FLAGS:---disable-gpu --ignore-certificate-errors}"

    # WALL_DISABLE_INPUT: EMPTY, deliberately. Quirk 3 disables the internal
    # keyboard/touchpad because they face the wall mount. A VM's synthetic
    # keyboard and mouse are the only way to reach the console for the one-time
    # GRUB edit and for Ctrl+Alt+F2 — disabling them would lock the operator out
    # of the machine this gate exists to watch. It is already empty in the
    # example; asserted here so a future change to that default is caught.
    set_env_key "$env_out" WALL_DISABLE_INPUT ""

    apply_sim_env_overrides "$env_out" "${WALL_ENV_OVERRIDES:-}" WALL_ENV_OVERRIDES true

    # Hyper-V exposes synthetic pointer devices, not the panel's ELAN
    # touchscreen.  The physical filter therefore cannot reach readiness in a
    # VM, even when the production materialiser intentionally selects `filter`.
    # Keep the virtual gate focused on install, kiosk, and interconnect; actual
    # touch protection remains a separate physical-panel acceptance gate.
    set_env_key "$env_out" TOUCH_FILTER_MODE "off"

    # Banner LAST so it survives the substitutions above and is the first thing
    # anyone reading /etc/wall-panel/wall.env on the VM sees.
    { sim_banner "$caller"; cat "$env_out"; } > "$env_out.tmp" && mv "$env_out.tmp" "$env_out"
    chmod 600 "$env_out"
    log "SIM wall.env rendered -> deploy-payload/site/wall.env (0600)"
    log "  WALL_HOST=$(sed -n 's/^WALL_HOST=//p' "$env_out" | tail -n1)  WALL_APP_CMD=$(sed -n 's/^WALL_APP_CMD=//p' "$env_out" | tail -n1)"
}
