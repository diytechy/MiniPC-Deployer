#!/usr/bin/env bash
# vmtest/export-images.sh — Q10.9 B+ (ALL-IMAGES).
#
# docker-save EVERY stack image into the gitignored deploy-payload staging area
# so a freshly-imaged AWOW comes up with every container "from infancy": zero
# registry/internet dependency for container images at first boot, versions
# pinned to exactly what the homehub-sim validated (Q10.9 B+ ALL-IMAGES, LOCKED IN
# by the Owner 2026-07-04, see HOMELAB_RESTRUCTURE_PLAN.md).
#
# WHAT IT DOES
#   1. Resolves the full image set from stack/docker-compose.yml + the PINNED
#      tags in the env file (default stack/.env.example — the committed pin set)
#      via `docker compose config --images` (includes the ntfy profile).
#   2. For each image: uses the local copy if present at the pinned tag, else
#      `docker pull`s it at that PINNED tag. Fails LOUDLY if any image is
#      missing/unpullable (never a silent partial payload).
#   3. `docker save`s each into $IMAGES_OUT as one plain .tar per image, and
#      writes an images.manifest.tsv (ref / id / digest / file / bytes) that
#      doubles as the audit record. Reports the total payload size.
#
# naglight:local is SPECIAL — the locally-built tracker image (no registry home,
# Q10.2). It must already exist locally (build it first, stamped:
#   bash scripts/ensure-local-images.sh --rebuild --only naglight ). This script will NOT try to
# pull it and FAILS LOUDLY if it is absent — that is the one image the AWOW can
# never fetch from anywhere, so it MUST be in the payload.
#
# sure-auroleap:local is the same kind of image: the Owner's FORK of Sure, built
# from the sibling ../sure checkout by scripts/build-sure-image.sh (WSL, real
# Docker). Same rules: never pulled, re-saved every run, freshness-checked.
#
# DIGEST-PINNED REGISTRY IMAGES (SURE_POSTGRES_* / SURE_REDIS_*). The pin is a
# PLAIN tag knob (what compose references) plus a *_IMAGE_DIGEST knob that is
# verified HERE, at bake time: `docker pull repo@digest` (the daemon verifies the
# content against the digest), then the result is tagged `repo:tag` and saved under
# that plain tag. WHY NOT KEEP `tag@sha256:` IN COMPOSE: `docker save` carries
# RepoTags only; RepoDigests are pull metadata that `docker load` does not restore,
# so on the hub `repo:tag@sha256:...` need not resolve locally - compose would try
# to pull (fails offline) and firstboot's "already present" check never matches.
# The integrity guarantee is kept (bake refuses a mismatch) and offline
# `docker compose up --pull never` resolves `repo:tag`. Any other ref in the
# resolved set that still contains '@' is a REFUSED BUILD for the same reason.
#
# COMPRESSION — plain .tar, no zstd (measured, justified): `docker save` under
# Docker's containerd/OCI image store already writes COMPRESSED layer blobs into
# the tar (e.g. actual-server: a 526MB image saves to a ~105MB tar). A second
# zstd pass over already-compressed blobs buys almost nothing and would add a
# machine-level `apt-get install zstd` dependency. If you ever want it anyway and
# zstd is on PATH, pass --zstd (firstboot.sh transparently loads *.tar.zst too).
#
# WHY PER-IMAGE (not one combined tar): composable + idempotent (only re-save a
# tag whose tar is missing), per-image load logging + graceful per-image degrade
# in firstboot, and you can stage/copy a subset. `docker load` is a no-op for an
# image that already exists, so re-runs are cheap and safe.
#
# Usage:
#   bash vmtest/export-images.sh                 # -> vmtest/.out/images/*.tar
#   ENV_FILE=stack/.env bash vmtest/export-images.sh   # pin from the real .env
#   IMAGES_OUT=/mnt/d/homehub-images bash vmtest/export-images.sh
#   bash vmtest/export-images.sh --force         # re-save even if a tar exists
#   bash vmtest/export-images.sh --zstd          # compress (only if zstd present)
#
# Output (gitignored, see ../.gitignore vmtest/.out/):
#   $IMAGES_OUT/<sanitized-ref>.tar          one docker-save tar per image
#   $IMAGES_OUT/images.manifest.tsv          ref / id / repo-digest / file / bytes / kind / rootfs_sha256
#     kind = local | pinned | registry. rootfs_sha256 = sha256 of the image's diff-id
#     list (store-independent; .Id is not). firstboot compares it after loading local
#     and pinned rows and, on a mismatch, removes the tag and records a failure.
#
# NOTE ON PATHS: the default $IMAGES_OUT lives under vmtest/.out, i.e. on the
# Windows C: drive via the WSL 9p mount — writing there does NOT grow WSL2's
# ext4.vhdx (the OI-6 gotcha). Point IMAGES_OUT at /mnt/d/... if C: is tight.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/common.sh
. "$SCRIPT_DIR/lib/common.sh"

REPO_ROOT="$(repo_root)"
# THE SAME .env READER scripts/ensure-local-images.sh uses, and that is the
# point of it being a file rather than two `sed -n`s (round 6, codex
# gpt-5.6-sol). This script decides what to BAKE from the env file; that one
# decides what to BUILD from the same env file. When their parsers differed, a
# single leading space on a line made the exporter demand an image the resolver
# never built. See scripts/lib/envfile.sh.
# shellcheck source=../scripts/lib/envfile.sh
. "$REPO_ROOT/scripts/lib/envfile.sh"
ENV_FILE="${ENV_FILE:-$REPO_ROOT/stack/.env.example}"
COMPOSE_FILE="$REPO_ROOT/stack/docker-compose.yml"
IMAGES_OUT="${IMAGES_OUT:-$REPO_ROOT/vmtest/.out/images}"
FORCE=0
USE_ZSTD=0

while [ $# -gt 0 ]; do
    case "$1" in
        --force) FORCE=1; shift ;;
        --zstd)  USE_ZSTD=1; shift ;;
        --env-file) ENV_FILE="$2"; shift 2 ;;
        -h|--help) sed -n '2,60p' "$0"; exit 0 ;;
        *) die "unknown argument '$1' (try --help)" ;;
    esac
done

# Resolve a possibly-relative ENV_FILE against the repo root for a friendlier msg.
case "$ENV_FILE" in /*) : ;; *) ENV_FILE="$REPO_ROOT/$ENV_FILE" ;; esac

require_cmd docker "Install Docker Engine in WSL (see docs/status.md WI-10.13)."
[ -f "$COMPOSE_FILE" ]  || die "not found: $COMPOSE_FILE (run from a MiniPC-Deployer checkout)"
[ -f "$ENV_FILE" ]      || die "not found: $ENV_FILE"
if [ "$USE_ZSTD" -eq 1 ] && ! command -v zstd >/dev/null 2>&1; then
    die "--zstd requested but zstd is not installed (sudo apt-get install -y zstd), or drop --zstd for plain tars"
fi

# The saved tars are small per-image but sum to ~1GB; ask for a little headroom.
require_free_gb "$IMAGES_OUT" 3

# ── 1. resolve the full pinned image set (compose is the source of truth) ─────
# THE PROFILES ARE READ FROM THE .env BEING BAKED. They used to be hardcoded as
# `(--profile ntfy)`, and that one line defeated the whole offline install.
#
# WHAT HAPPENED, 2026-08-07. The materialised hub .env carries
#     COMPOSE_PROFILES=ntfy,immich,immich-ml,jellyfin,finance-auditor
# so the box starts five profiles' worth of services. This script asked compose
# "which images do I need with ONLY the ntfy profile on?", got 9, baked 9, and
# shipped. On first boot `docker compose up -d` therefore needed six images that
# were never on the stick — immich-server, immich-ml, immich-db, valkey,
# jellyfin, finance-auditor — and went to registry-1.docker.io for them.
#
# The 2026-08-06 work exists to make an install need NO NETWORK. This made the
# BRING-UP need one, which is the same promise broken one step later. And it was
# not a graceful degrade: `compose up -d` is all-or-nothing, so the failed
# jellyfin pull took the whole command down, homehub-firstboot.service exited 1,
# and DNS, Caddy, the tracker and Actual never started at all. One unreachable
# OPTIONAL image stopped the entire core stack.
#
# NOTE WHAT WAS NOT WRONG. The refusal machinery below is sound and always was —
# a missing local-only image and an unpullable tag are both `die`, not warnings.
# It was being asked the wrong question. Deriving the answer from the same file
# the box will use means drift is now a REFUSED BUILD, where someone can act on
# it, rather than a failed first boot on a machine that may be on a wall.
#
# EXTRA_PROFILES still adds to the set, for baking something the .env does not
# yet enable. ntfy stays in unconditionally: it is the historical default and
# omitting it would silently shrink an ISO whose .env predates this change.
#
# `filebackup` IS UNCONDITIONAL FOR THE SAME REASON, ARRIVED AT FROM THE OTHER
# DIRECTION (E2 / P1.5). Its profile is not in any .env and never will be — a
# profiled-in backup service would run on firstboot's `up -d` — so the bake can
# only learn about the image from here. The alternative was `EXTRA_PROFILES=
# filebackup` on every caller, which means the HomeHub launcher: a per-caller
# opt-in for an image the box cannot pull, in a repo this one does not own, is
# exactly the shape that ships a stick with a missing tar. Baking it costs one
# image; leaving it out costs a wrapper run that exits on `No such image`.
PROFILE_ARGS=(--profile ntfy --profile filebackup)
ENV_PROFILES="$(env_file_value "$ENV_FILE" COMPOSE_PROFILES | tr ',' ' ')"

# ── THE CROSSPLAY RELAY IS THE ONE PROFILE THAT IS NOT A PROFILE KNOB ────────
# CHANGED 2026-08-29 with the relay lifecycle refresh (HomeHub's
# CROSSPLAY_HANDOFF.md §7). `gunmaster3` is still a compose profile — that is
# what keeps the relay out of firstboot's bulk `docker compose up -d` — but it
# is no longer how the relay is ENABLED. GAME_RELAY_ENABLED is.
#
# So the bake set has to be derived from the knob, not from COMPOSE_PROFILES:
# `docker compose config --images` omits a profiled service unless --profile is
# passed, and an image omitted from the bake is an image the box cannot get.
# Nothing publishes gunmaster3-relay:local anywhere and the hub has no network
# route to it on first boot, so a missed bake is a relay that can never start.
#
# AND `gunmaster3` IN COMPOSE_PROFILES IS A REFUSED BUILD. It would let
# firstboot's bulk `up -d` start a public, unauthenticated service OUTSIDE
# homehub-gunmaster3-relay.service — no fence ordering, no secret validation.
# scripts/ensure-local-images.sh refuses it in the same words, from the same
# file, so the resolver and the exporter cannot disagree about it either.
# $ENV_PROFILES is already SPACE-separated (the tr ',' ' ' above), so match on
# space-delimited words. An earlier version squeezed the whitespace out and then
# looked for `,gunmaster3,`, which silently matched nothing at all - the exact
# class of quiet no-op this refusal exists to prevent, caught by testing the
# refusal instead of reading it.
case " $ENV_PROFILES " in
    *" gunmaster3 "*)
        die "COMPOSE_PROFILES in $ENV_FILE contains 'gunmaster3'. That is a DEFECT, not an enable switch: the relay's lifecycle belongs to homehub-gunmaster3-relay.service, and naming the profile here lets firstboot's bulk 'docker compose up -d' start a public unauthenticated service OUTSIDE the unit that fences it off the host. Remove gunmaster3 from COMPOSE_PROFILES and set GAME_RELAY_ENABLED=true instead."
        ;;
esac
GAME_RELAY_ENABLED="$(env_file_value "$ENV_FILE" GAME_RELAY_ENABLED | tr -d '[:space:]')"
# KEPT OUT OF $ENV_PROFILES ON PURPOSE: that variable is reported below as "what
# COMPOSE_PROFILES enables", and it must stay an honest reading of that one
# line. The relay is added to the compose invocation, not to the profile list.
case "$GAME_RELAY_ENABLED" in
    true|TRUE|True|yes|1)
        PROFILE_ARGS+=(--profile gunmaster3)
        log "GAME_RELAY_ENABLED=$GAME_RELAY_ENABLED in ${ENV_FILE##*/} — baking the crossplay relay image (--profile gunmaster3)"
        ;;
    *)
        log "GAME_RELAY_ENABLED is not true in ${ENV_FILE##*/} — the crossplay relay image is NOT baked"
        ;;
esac

# ── SURE: THE SAME SHAPE, A KNOB AND NOT A PROFILE (SR-100, 2026-10-22) ──────
# Sure is started by homehub-sure.service and switched by SURE_ENABLED; `sure`
# left COMPOSE_PROFILES on 2026-10-18 because the every-boot bulk `up -d` would
# wait on its database. Reading only COMPOSE_PROFILES here then silently dropped
# the fork from every bake: sure-auroleap:local has no registry home, so a
# reimaged hub could never have started Sure again. The knob decides, exactly
# `true` (firstboot and HomeHub's backup rows read it the same way), and a
# `sure` profile in COMPOSE_PROFILES is refused like gunmaster3 above.
case " $ENV_PROFILES " in
    *" sure "*)
        die "COMPOSE_PROFILES in $ENV_FILE contains 'sure'. Sure is enabled by SURE_ENABLED=true and started by homehub-sure.service; naming the profile here makes firstboot's every-boot 'docker compose up -d' wait on Sure's database and cache before DNS, Samba and recovery. Remove sure from COMPOSE_PROFILES and set SURE_ENABLED=true instead."
        ;;
esac
SURE_ENABLED="$(env_file_value "$ENV_FILE" SURE_ENABLED | tr -d '[:space:]')"
if [ "$SURE_ENABLED" = true ]; then
    PROFILE_ARGS+=(--profile sure)
    log "SURE_ENABLED=true in ${ENV_FILE##*/} — baking the Sure fork and its pinned database/cache images (--profile sure)"
else
    log "SURE_ENABLED is not true in ${ENV_FILE##*/} — the Sure images are NOT baked"
fi

# ── ONE FINANCE SERVICE: FINANCE_SERVICE OWNS THE `actual` PROFILE (SR-099) ──
# The Owner, 2026-12-03: one finance service, none, sure or actual. Actual is
# baked exactly when the knob reads actual, read by the same helper firstboot
# uses (stack/provision/finance-service.sh), so the bake and the box cannot
# disagree. A value the box would refuse (`sure,actual`, or one that disagrees
# with SURE_ENABLED) is a REFUSED BUILD here: a USB that boots into a refusal
# is worse than no USB. An `actual` entry in COMPOSE_PROFILES is ignored below;
# the knob decides.
_finance_err="$(mktemp)"
if FINANCE_CHOICE="$(bash "$REPO_ROOT/stack/provision/finance-service.sh" choice --env "$ENV_FILE" 2>"$_finance_err")"; then
    rm -f "$_finance_err"
else
    _finance_msg="$(cat "$_finance_err")"; rm -f "$_finance_err"
    die "FINANCE_SERVICE in $ENV_FILE is refused: ${_finance_msg#refused: }"
fi
if [ "$FINANCE_CHOICE" = actual ]; then
    PROFILE_ARGS+=(--profile actual)
    log "FINANCE_SERVICE=actual in ${ENV_FILE##*/} — baking the Actual Budget server image (--profile actual)"
else
    log "FINANCE_SERVICE=$FINANCE_CHOICE in ${ENV_FILE##*/} — the Actual Budget image is NOT baked"
fi

# ── THE DOOR RELAY: THE SAME SHAPE AS THE CROSSPLAY RELAY (SR-105) ──────────
# `door-relay` is a compose profile only to keep the service out of firstboot's
# bulk `up -d`; homehub-door-relay.service owns it and DOOR_RELAY_ENABLED is its
# switch. So the bake follows the knob. The image is pinned by digest
# (stack/door/door-relay-image.pin) and also supplies the recorder's ffmpeg, so
# a hub with the relay on and this image unbaked has neither until it can pull.
case " $ENV_PROFILES " in
    *" door-relay "*)
        die "COMPOSE_PROFILES in $ENV_FILE contains 'door-relay'. That is a DEFECT, not an enable switch: the relay's lifecycle belongs to homehub-door-relay.service, which renders its config first. Remove door-relay from COMPOSE_PROFILES and set DOOR_RELAY_ENABLED=true instead."
        ;;
esac
DOOR_RELAY_ENABLED="$(env_file_value "$ENV_FILE" DOOR_RELAY_ENABLED | tr -d '[:space:]')"
case "$DOOR_RELAY_ENABLED" in
    true)
        PROFILE_ARGS+=(--profile door-relay)
        log "DOOR_RELAY_ENABLED=true in ${ENV_FILE##*/} — baking the door relay image (--profile door-relay)"
        ;;
    *)
        log "DOOR_RELAY_ENABLED is not true in ${ENV_FILE##*/} — the door relay image is NOT baked"
        ;;
esac

# ── OTTERTUBE: THE SAME SHAPE AS THE DOOR RELAY (SN-051, SR-113) ─────────────
# `ottertube` is a compose profile only to keep its three services out of
# firstboot's bulk `up -d`; the homehub-ottertube-* units own them and
# OTTERTUBE_ENABLED is the switch. So the bake follows the knob: the two pinned
# images (stack/ottertube/ottertube-images.pin). The media server is the local
# caddy-cloudflare image, baked with Caddy whatever the knob says.
case " $ENV_PROFILES " in
    *" ottertube "*)
        die "COMPOSE_PROFILES in $ENV_FILE contains 'ottertube'. That is a DEFECT, not an enable switch: its services belong to the homehub-ottertube-* units, which run the scratch guard first. Remove ottertube from COMPOSE_PROFILES and set OTTERTUBE_ENABLED=true instead."
        ;;
esac
OTTERTUBE_ENABLED="$(env_file_value "$ENV_FILE" OTTERTUBE_ENABLED | tr -d '[:space:]')"
case "$OTTERTUBE_ENABLED" in
    true)
        PROFILE_ARGS+=(--profile ottertube)
        log "OTTERTUBE_ENABLED=true in ${ENV_FILE##*/} — baking the OtterTube downloader and indexer images (--profile ottertube)"
        ;;
    *)
        log "OTTERTUBE_ENABLED is not true in ${ENV_FILE##*/} — the OtterTube images are NOT baked"
        ;;
esac

case " $ENV_PROFILES " in
    *" media-arr "*)
        die "COMPOSE_PROFILES in $ENV_FILE contains 'media-arr'. Remove it and set MEDIA_ARR_ENABLED=true: homehub-media-arr.service owns startup and runs the /srv/media quota guard first."
        ;;
esac
MEDIA_ARR_ENABLED="$(env_file_value "$ENV_FILE" MEDIA_ARR_ENABLED | tr -d '[:space:]')"
if [ "$MEDIA_ARR_ENABLED" = true ]; then
    PROFILE_ARGS+=(--profile media-arr)
    log "MEDIA_ARR_ENABLED=true in ${ENV_FILE##*/} — baking the HolyArrs and SABnzbd images (--profile media-arr)"
else
    log "MEDIA_ARR_ENABLED is not true in ${ENV_FILE##*/} — the HolyArrs and SABnzbd images are not baked"
fi

case " $ENV_PROFILES " in
    *" frigate "*)
        die "COMPOSE_PROFILES in $ENV_FILE contains 'frigate'. Remove it and set FRIGATE_ENABLED=true: homehub-frigate.service owns startup and runs the /srv/media project 7108 guard and config renderer first."
        ;;
esac
FRIGATE_ENABLED="$(env_file_value "$ENV_FILE" FRIGATE_ENABLED | tr -d '[:space:]')"
if [ "$FRIGATE_ENABLED" = true ]; then
    PROFILE_ARGS+=(--profile frigate)
    log "FRIGATE_ENABLED=true in ${ENV_FILE##*/} — baking the Frigate NVR image (--profile frigate)"
else
    log "FRIGATE_ENABLED is not true in ${ENV_FILE##*/} — the Frigate NVR image is not baked"
fi

for p in $ENV_PROFILES ${EXTRA_PROFILES:-}; do
    # The guarded profiles (and FINANCE_SERVICE's actual) are already selected
    # by their own switches above.
    [ "$p" != media-arr ] && [ "$p" != frigate ] && [ "$p" != actual ] || continue
    case " ${PROFILE_ARGS[*]} " in *" $p "*) continue ;; esac
    PROFILE_ARGS+=(--profile "$p")
done
if [ -n "$ENV_PROFILES" ]; then
    log "COMPOSE_PROFILES in ${ENV_FILE##*/} enables: $ENV_PROFILES"
    log "  every one of them is baked; a profile whose image cannot be resolved is a REFUSED BUILD"
else
    log "COMPOSE_PROFILES is empty in ${ENV_FILE##*/} — baking the core set plus ntfy only"
fi

log "resolving image set from $(basename "$COMPOSE_FILE") with pins from ${ENV_FILE#$REPO_ROOT/}"
mapfile -t IMAGES < <(
    docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" "${PROFILE_ARGS[@]}" config --images \
        | sed '/^\s*$/d' | sort -u
)
[ "${#IMAGES[@]}" -gt 0 ] || die "docker compose config --images returned nothing — is the env file complete?"

log "the AWOW will ship these ${#IMAGES[@]} images from infancy (Q10.9 B+):"
for ref in "${IMAGES[@]}"; do log "    - $ref"; done

# ── the disk check, AGAIN, now that we know how many ─────────────────────────
# THE 3 GB FLOOR ABOVE WAS SIZED FOR THE CORE SET, whose saved tars "sum to
# ~1GB" per this file's own comment. That was true while the bake was core+ntfy.
# Since the profile fix it is core+ntfy PLUS whatever COMPOSE_PROFILES enables,
# and the tier-2 catalog contains genuinely large images — immich-machine-
# learning carries resident CLIP and face-recognition models and is multiple GB
# on its own. A hub configured with immich+immich-ml+jellyfin can therefore
# resolve an image set several times the size of the one the floor was chosen
# for, and the failure mode of getting this wrong is a `docker save` that fills
# the volume partway through a long build.
#
# So re-check with a floor that scales. 1.5 GB per image is an ESTIMATE and is
# labelled as one — it is generous for the core set and roughly right for the
# heavy tier-2 ones. The point is not to predict the number precisely; it is to
# stop a five-profile bake from running headlong into a floor chosen when the
# answer was always nine.
NEED_GB=$(( ${#IMAGES[@]} * 3 / 2 ))
[ "$NEED_GB" -lt 3 ] && NEED_GB=3
log "re-checking free space for ${#IMAGES[@]} images (~1.5GB each, estimated)"
require_free_gb "$IMAGES_OUT" "$NEED_GB"

# ── THE STAMP, so a later stage can tell whether this bake matches the box ────
# WHICH .env DECIDED THIS SET IS THE THING THAT KEEPS GOING WRONG. Twice now:
# once because the profile list was hardcoded here, and once because
# Build-VentoyStick.ps1 called this script with no --env-file at all, so it
# resolved against stack/.env.example (COMPOSE_PROFILES empty) while the ISO
# shipped a materialised .env enabling five profiles. Both produced a payload
# that looked complete and a first boot that reached for the registry.
#
# Neither was detectable after the fact, because nothing recorded the question
# this script had been asked. So record it. stage_apt_into_payload already
# refuses an apt repo whose stamp disagrees with packages.list; this is the same
# discipline for images, and the asymmetry between the two has been noted in the
# handoff since 2026-08-06.
#
# WRITTEN EVEN WHEN EMPTY, deliberately — "no profiles were enabled" and "nobody
# asked" are different claims, and only a file that always exists can tell them
# apart.
{
    printf '# generated by vmtest/export-images.sh — do not edit\n'
    printf 'env_file\t%s\n' "$ENV_FILE"
    printf 'profiles\t%s\n' "$ENV_PROFILES"
    printf 'image_count\t%s\n' "${#IMAGES[@]}"
} > "$IMAGES_OUT/profiles.stamp"
log "recorded the bake's provenance: $IMAGES_OUT/profiles.stamp"

mkdir -p "$IMAGES_OUT"
MANIFEST="$IMAGES_OUT/images.manifest.tsv"
printf 'repo_tag\timage_id\trepo_digest\tsaved_file\tbytes\tkind\trootfs_sha256\n' > "$MANIFEST"

# sanitize an image ref into a filename: registry/repo:tag -> registry_repo_tag
sanitize() { echo "$1" | tr '/:@' '___'; }

total_bytes=0
saved_count=0
pulled_count=0

# ── 2. ensure each image is present locally (pull at the PINNED tag if not) ────
# sibling_repo_for REF — the app repo a locally-built image is built from, or ''.
# Same pairs scripts/ensure-local-images.sh declares; keep them in step.
sibling_repo_for() {
    case "${1%%:*}" in
        naglight)        echo "NagLight" ;;
        finance-auditor) echo "Finance-Auditor" ;;
        filebackup)      echo "FileBackup" ;;
        # The relay's Dockerfile lives in a SUBDIRECTORY (FinnsGame/server), but
        # the thing with a .git — and therefore the thing a freshness check can
        # compare against — is the repo ROOT. Name the root here; the build side
        # resolves the same root with `git rev-parse --show-toplevel`. Omitting
        # this row does not fail loudly, it just silently skips the freshness
        # comparison for the one image nobody else is watching (adversarial
        # review finding 3, 2026-08-29).
        gunmaster3-relay) echo "FinnsGame" ;;
        # The Owner's Sure fork. Built by scripts/build-sure-image.sh.
        sure-auroleap)   echo "sure" ;;
        *)               echo "" ;;
    esac
}

# assert_local_image_fresh REF — refuse to bake an app image older than its source.
#
# THE TRAP THIS CLOSES (found by the 2026-08-01 V3 gate): a `*:local` image has no
# registry and no version in its tag, and every resolver in this repo treats
# "present" as "done" — ensure-local-images.sh skips it, this script saves it. So
# whatever vintage happens to sit in the dev PC's docker cache is what gets baked
# into an ISO you then flash and keep for months. That gate booted a
# finance-auditor image 19 days older than its repo HEAD, from BEFORE the A8
# auto-discovery work, and it crash-looped on a knob the current source does not
# even require. Nothing anywhere said the image was stale.
#
# COMPARES COMMIT SHAs, NOT TIMESTAMPS. The first cut of this check compared
# .Created against the sibling's HEAD date and was wrong: a cache-identical
# rebuild reuses the existing image record and keeps its ORIGINAL .Created, so a
# freshly rebuilt image still reported as stale. ensure-local-images.sh now
# stamps homehub.source.revision at build time; that is exact.
#
# Skipped (with a note) when the sibling checkout is absent — a public-image or
# no-checkout run is legitimate. An UNSTAMPED image (hand-built with plain
# `docker build`) warns loudly rather than failing: it may well be current, but
# nothing can prove it, and silence would be the very failure being fixed.
assert_local_image_fresh() {
    local ref="$1"
    local repo; repo="$(sibling_repo_for "$ref")"
    [ -n "$repo" ] || return 0
    local dir="$REPO_ROOT/../$repo"
    # ASK GIT, do not test for a .git DIRECTORY. In a linked worktree or a
    # submodule, `.git` is a FILE pointing at the real gitdir, so the directory
    # test called a perfectly good checkout "absent" and SKIPPED the freshness
    # check entirely - silently allowing a stale image into the ISO, which is the
    # exact failure this function exists to prevent (review finding 6).
    if ! repo_git "$dir" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        log "  (no $repo checkout beside this repo — cannot verify $ref against its source)"
        return 0
    fi

    local stamped head
    stamped="$(docker image inspect "$ref" --format '{{index .Config.Labels "homehub.source.revision"}}' 2>/dev/null)"
    head="$(repo_git "$dir" rev-parse HEAD 2>/dev/null || echo '')"
    # An image built from a NAMED ref (scripts/build-sure-image.sh stamps
    # homehub.source.ref) is compared against that ref's current tip, not the
    # checkout's HEAD - the Sure checkout is routinely on another branch.
    local built_ref
    built_ref="$(docker image inspect "$ref" --format '{{index .Config.Labels "homehub.source.ref"}}' 2>/dev/null || true)"
    if [ -n "$built_ref" ] && [ "$built_ref" != "<no value>" ]; then
        head="$(repo_git "$dir" rev-parse --verify --quiet "$built_ref^{commit}" 2>/dev/null || echo '')"
        [ -n "$head" ] || log "  WARNING: ref '$built_ref' (stamped on $ref) no longer resolves in $repo"
    fi

    if [ -z "$stamped" ] || [ "$stamped" = "<no value>" ]; then
        log "  WARNING: $ref carries no homehub.source.revision label — cannot prove it matches $repo."
        log "           It was built by hand rather than through scripts/ensure-local-images.sh."
        log "           Rebuild through the resolver to make this verifiable:"
        log "             bash scripts/ensure-local-images.sh --rebuild"
        return 0
    fi
    # A DIRTY STAMP IS NOTED, NOT AN EXEMPTION. This used to `return 0` on
    # `+dirty`, which meant the staleness comparison below never ran for a dirty
    # build - so building at commit A with uncommitted changes and then moving to
    # commit B baked an image from the WRONG REVISION with only a friendly note
    # (review finding 5). Strip the suffix, remember it, and let the same
    # comparison everything else gets apply.
    local dirty=0
    case "$stamped" in
        *'+dirty')
            dirty=1
            stamped="${stamped%+dirty}"
            log "  NOTE: $ref was built from a DIRTY $repo tree (${stamped:0:12} + uncommitted changes)."
            log "        Baking it is fine for a gate run; commit before a real flash so the box is reproducible."
            ;;
    esac
    if [ -n "$head" ] && [ "$stamped" != "$head" ]; then
        die "STALE local image '$ref' — built from ${stamped:0:12}, but $repo HEAD is ${head:0:12}." \
            "  HEAD: $(repo_git "$dir" log -1 --format='%h %cs %s' 2>/dev/null)" \
            "This image has no registry and no version in its tag, so nothing else will ever notice." \
            "Baking it means flashing a box with an app build older than its source." \
            "Rebuild first:  bash scripts/ensure-local-images.sh --rebuild" \
            "(Deliberately shipping an older build? Export with ALLOW_STALE_LOCAL=1.)"
    fi
    if [ "$dirty" = 1 ]; then
        log "  source-check OK: $ref built from $repo ${stamped:0:12} (= HEAD) but with uncommitted changes"
    else
        log "  source-check OK: $ref built from $repo ${stamped:0:12} (= HEAD)"
    fi
}

# is_local_only REF — true when REF has NO registry anywhere, so (a) it can never
# be pulled and (b) its TAG PINS NO CONTENT: every rebuild reuses the same ref,
# which makes a previously-saved tar unsafe to reuse.
#
# ONE PREDICATE, TWO CALLERS, and the split between them is what broke. The pull
# path below has always known caddy-cloudflare is local-only — its `die` arm even
# says so ("NOT PULLABLE, AND THE TAG LOOKS LIKE IT SHOULD BE"). The save path
# further down had its own, SHORTER list (`*:local|naglight:*`), and a tag like
# `2.11.4-alpine` matches neither pattern.
#
# WHAT THAT COST, measured 2026-08-08. Defect 25 was the pinned caddy-dns plugin
# rejecting Cloudflare's `cfut_` tokens; the fix bumps it to v0.2.4 in
# stack/caddy/Dockerfile and rebuilds the image. The rebuild happened (the local
# image carries caddy-dns/cloudflare v0.2.4, built 22:22). The tar beside it was
# saved at 21:45 — 37 minutes earlier, from the v0.2.1 build — and this script
# would have logged "skip (already saved)" and baked it. The run whose entire
# purpose was to prove defect 25's fix would have shipped defect 25, and the only
# visible symptom would have been Caddy crash-looping on a box three hours later.
#
# So the answer to "is this ref reusable from disk?" must come from the same
# place as "can this ref be pulled?", because they are the same question.
is_local_only() {
    case "$1" in
        caddy-cloudflare:*|naglight:*|sure-auroleap:*|*:local) return 0 ;;
        *) return 1 ;;
    esac
}

# ── 1b. digest-pinned registry images: verify at bake time, retag plain ───────
# See the header. PIN_SPECS rows: <repo> <tag knob> <digest knob>.
for ref in "${IMAGES[@]}"; do
    case "$ref" in
        *@*) die "image '$ref' is a tag@digest reference. docker save/load does not restore" \
                 "RepoDigests, so it would not resolve offline on the hub. Split the knob:" \
                 "a plain tag in compose + a *_IMAGE_DIGEST knob verified by this script" \
                 "(PIN_SPECS in vmtest/export-images.sh)." ;;
    esac
done
declare -A PINNED=()
PIN_SPECS=(
    "postgres SURE_POSTGRES_IMAGE_TAG SURE_POSTGRES_IMAGE_DIGEST"
    "redis    SURE_REDIS_IMAGE_TAG    SURE_REDIS_IMAGE_DIGEST"
)
for spec in "${PIN_SPECS[@]}"; do
    read -r _repo _tk _dk <<< "$spec"
    _tag="$(env_file_value "$ENV_FILE" "$_tk" | tr -d '[:space:]')"
    _dig="$(env_file_value "$ENV_FILE" "$_dk" | tr -d '[:space:]')"
    _ref="$_repo:$_tag"
    if [ -z "$_tag" ] && [ -n "$_dig" ]; then
        die "$_tk is empty in ${ENV_FILE##*/} but $_dk is set - compose would reference '$_repo:' (no tag)."
    fi
    case " ${IMAGES[*]} " in *" $_ref "*) ;; *) continue ;; esac
    [[ "$_dig" =~ ^sha256:[0-9a-f]{64}$ ]] \
        || die "$_dk in ${ENV_FILE##*/} is not a sha256:<64 hex> digest ('$_dig') - $_ref would bake UNVERIFIED."
    PINNED["$_ref"]="$_dig"
done
verify_and_retag_pinned() {
    local ref="$1" dig="$2" repo="${1%%:*}" by_digest have got
    by_digest="$repo@$dig"
    # Pull BY DIGEST every time, even when $ref exists: the plain tag is mutable,
    # so a stale or substituted local $ref must be overwritten, not trusted. The
    # daemon verifies the downloaded manifest against the digest; a mismatch fails.
    log "verifying pin: docker pull $by_digest"
    docker pull "$by_digest" >/dev/null 2>&1 \
        || die "docker pull FAILED for '$by_digest' - the registry no longer serves that digest" \
               "(or no network). Refusing to bake an unverified $ref."
    got="$(docker image inspect "$by_digest" --format '{{.Id}}' 2>/dev/null || true)"
    [ -n "$got" ] || die "pulled $by_digest but cannot inspect it - refusing to bake $ref."
    docker tag "$by_digest" "$ref"
    have="$(docker image inspect "$ref" --format '{{.Id}}' 2>/dev/null || true)"
    [ "$have" = "$got" ] || die "after tagging, $ref ($have) is not the image pulled by digest ($got)."
    log "  pin OK: $ref = $by_digest (${got:0:19})"
}
for ref in "${!PINNED[@]}"; do verify_and_retag_pinned "$ref" "${PINNED[$ref]}"; done

# assert_sure_ref REF - the fork image must have been built from SURE_SOURCE_REF.
# NOT the staleness check (ALLOW_STALE_LOCAL does not waive it): an image built
# from the wrong branch is current and WRONG, and with no registry or version in
# its tag nothing else would ever say so. The fork must carry both
# auroleap-bank-stale-capability and auroleap-transaction-flags, which is what
# the integration branch named by the knob is for.
assert_sure_ref() {
    local ref="$1" want got
    case "$ref" in sure-auroleap:*) ;; *) return 0 ;; esac
    want="$(env_file_value "$ENV_FILE" SURE_SOURCE_REF | tr -d '[:space:]')"
    [ -n "$want" ] || die "SURE_SOURCE_REF is empty in ${ENV_FILE##*/} - cannot say which branch '$ref' must come from."
    got="$(docker image inspect "$ref" --format '{{index .Config.Labels "homehub.source.ref"}}' 2>/dev/null || true)"
    if [ "$got" != "$want" ]; then
        die "WRONG-BRANCH image '$ref': homehub.source.ref is '${got:-<none>}' but SURE_SOURCE_REF is '$want'." \
            "Rebuild:  bash scripts/build-sure-image.sh --ref $want   (WSL, real Docker)"
    fi
    log "  source-ref OK: $ref was built from $want"
}

for ref in "${IMAGES[@]}"; do
    if [ -n "${PINNED[$ref]:-}" ]; then
        pulled_count=$((pulled_count + 1))   # verified and retagged above; never pulled by tag
    elif docker image inspect "$ref" >/dev/null 2>&1; then
        log "present locally: $ref"
        assert_sure_ref "$ref"
        [ "${ALLOW_STALE_LOCAL:-0}" = "1" ] || assert_local_image_fresh "$ref"
    elif is_local_only "$ref"; then
        case "$ref" in
            caddy-cloudflare:*)
                # NOT PULLABLE, AND THE TAG LOOKS LIKE IT SHOULD BE — which is the
                # whole reason this arm exists ahead of the `*:local` one. It is a
                # normal-looking version tag on an image that has no registry
                # anywhere: Caddy compiles its DNS providers in, so the plugin
                # build has to be local. Without this case the `docker pull`
                # below would fail with "manifest unknown" and send someone
                # hunting for a tag typo.
                die "MISSING locally-built image '$ref' — no registry publishes it." \
                    "Caddy's DNS providers are compiled INTO the binary, so the Cloudflare" \
                    "provider only exists in an image built from stack/caddy/Dockerfile." \
                    "Build it:  bash scripts/ensure-local-images.sh" \
                    "Without it Caddy cannot answer a dns-01 challenge, and with no inbound" \
                    ":80 that means no certificate at all — every HTTPS site down, including" \
                    "the LAN-only kiosk site the wall panel displays."
                ;;
            sure-auroleap:*)
                die "MISSING locally-built image '$ref' - the Owner's Sure fork has no registry." \
                    "Build it (WSL, real Docker):  bash scripts/build-sure-image.sh" \
                    "then re-run this script."
                ;;
            naglight:*|*:local)
                die "MISSING local-only image '$ref' — it has no registry home (Q10.2)." \
                    "Resolve it first:  bash scripts/ensure-local-images.sh" \
                    "(present -> sibling build ../NagLight -> declared TRACKER_PUBLIC_IMAGE)" \
                    "then re-run this script. The AWOW cannot fetch this image anywhere," \
                    "so it MUST be baked into the payload."
                ;;
            *)
                # Unreachable while is_local_only and these arms agree — which is
                # the point of having it. Adding a ref to that predicate without a
                # message here would otherwise fall through to a `docker pull` of
                # something that has no registry, and the operator would get
                # "manifest unknown" about an image nobody publishes.
                die "MISSING local-only image '$ref' — it has no registry home." \
                    "Resolve it first:  bash scripts/ensure-local-images.sh"
                ;;
        esac
    else
        log "pulling (not local yet) at the pinned tag: $ref"
        docker pull "$ref" >/dev/null 2>&1 \
            || die "docker pull FAILED for '$ref' — unpullable/missing tag." \
                   "Fix the pin in $ENV_FILE or your network, then re-run." \
                   "Refusing to build a partial payload."
        pulled_count=$((pulled_count + 1))
    fi
done

# ── 3. docker save each image into the staging dir ────────────────────────────
for ref in "${IMAGES[@]}"; do
    base="$(sanitize "$ref")"
    if [ "$USE_ZSTD" -eq 1 ]; then
        out="$IMAGES_OUT/$base.tar.zst"
    else
        out="$IMAGES_OUT/$base.tar"
    fi

    # A tar is reusable only when its filename pins the content. For a registry
    # image the tag does that. For a locally-built one it does NOT — the tag is
    # constant across every rebuild, so "already saved" would keep shipping the
    # tar from whichever build happened first, even after the source-check above
    # confirms the IMAGE is current. Same 2026-08-01 stale-payload trap, one
    # layer down: re-save these every run (they are the smallest images).
    #
    # THE LIST USED TO BE SPELLED OUT HERE AND IT WAS SHORT BY ONE. It read
    # `*:local|naglight:*`, which is every locally-built image EXCEPT the one
    # whose tag looks most like a registry tag — caddy-cloudflare:2.11.4-alpine.
    # See is_local_only above for what that omission would have shipped.
    local_only=0
    is_local_only "$ref" && local_only=1

    if [ -f "$out" ] && [ "$FORCE" -eq 0 ] && [ "$local_only" -eq 0 ]; then
        log "skip (already saved, --force to redo): $(basename "$out")"
    else
        [ "$local_only" -eq 1 ] && [ -f "$out" ] && log "re-saving locally-built $ref (its tag pins no content)"
        log "docker save $ref -> $(basename "$out")"
        if [ "$USE_ZSTD" -eq 1 ]; then
            docker save "$ref" | zstd -q -3 -f -o "$out"
        else
            # save to a .part then rename, so an interrupted save never leaves a
            # truncated tar that firstboot would try to load.
            docker save "$ref" -o "$out.part"
            mv -f "$out.part" "$out"
        fi
        saved_count=$((saved_count + 1))
    fi

    bytes=$(stat -c%s "$out")
    total_bytes=$((total_bytes + bytes))
    img_id="$(docker image inspect "$ref" --format '{{.Id}}' 2>/dev/null || echo '?')"
    repo_digest="$(docker image inspect "$ref" --format '{{range .RepoDigests}}{{.}} {{end}}' 2>/dev/null | awk '{print $1}')"
    [ -n "$repo_digest" ] || repo_digest='(local-build, no registry digest)'
    kind=registry
    [ "$local_only" -eq 1 ] && kind=local
    [ -n "${PINNED[$ref]:-}" ] && kind=pinned
    # STORE-INDEPENDENT IDENTITY. `.Id` is the config digest on the classic store
    # but the manifest/index digest on the containerd store, so it can legitimately
    # differ between this machine and the hub; it is kept for display only. The
    # diff-ids (RootFS.Layers) are the same on both, and firstboot compares THAT.
    layers="$(docker image inspect "$ref" --format '{{json .RootFS.Layers}}' 2>/dev/null)" && [ -n "$layers" ] && [ "$layers" != "null" ] \
        || die "cannot read the layer list of '$ref' - refusing to record an empty rootfs hash (firstboot would false-fail it)."
    rootfs="$(printf '%s\n' "$layers" | sha256sum | cut -d' ' -f1)"
    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$ref" "$img_id" "$repo_digest" "$(basename "$out")" "$bytes" "$kind" "$rootfs" >> "$MANIFEST"
done

# ── 4. report ─────────────────────────────────────────────────────────────────
total_mb=$((total_bytes / 1024 / 1024))
log "───────────────────────────────────────────────────────────────────"
log "DONE — ${#IMAGES[@]} images in the payload (${pulled_count} pulled, ${saved_count} saved this run)"
log "total payload size: ${total_mb} MB (${total_bytes} bytes) in $IMAGES_OUT"
log "manifest (ref/id/digest/file/bytes/kind/rootfs): $MANIFEST"
log "Next: build-seed.sh / build-repacked-iso.sh copy these into deploy-payload/images/;"
log "      firstboot.sh docker-loads them before 'docker compose up -d'."
