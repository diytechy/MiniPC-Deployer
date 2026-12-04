#!/bin/bash
# make-kids-update.sh — sign an OtterTube Linux tarball for the KIDS KIOSK's
# push update (SR-208, LLR-1852): writes update-linux-x64.json and its .sig
# beside the tarball, in the shape OtterTube's own update channel uses
# (schema 1; the .sig is the base64 ed25519 signature of the manifest's exact
# bytes), so kids-app-update on the kiosk checks it the way OtterTube does.
#
#   bash vmtest/make-kids-update.sh --tarball ottertube-<c7>-linux-x64.tar.gz \
#        --key <ed25519 private key, PEM> [--out <dir>]
#
# The tarball is export-ottertube.sh's: app/build-info.json names the product,
# version and commit, and this refuses a tarball whose name and build-info
# disagree, or a dirty build. THE PRIVATE KEY NEVER ENTERS THIS REPO: --key is
# a path the operator supplies (the hub holds it outside any checkout). With
# --out the three files are written there (the tarball copied); default: beside
# the tarball.
set -euo pipefail

die() { echo "make-kids-update: $*" >&2; exit 1; }

TARBALL="" KEY="" OUT=""
while [ $# -gt 0 ]; do
    case "$1" in
        --tarball) TARBALL=${2:-}; shift 2 ;;
        --key)     KEY=${2:-}; shift 2 ;;
        --out)     OUT=${2:-}; shift 2 ;;
        *) die "unknown argument: $1" ;;
    esac
done
[ -f "$TARBALL" ] || die "--tarball: no such file: '$TARBALL'"
[ -f "$KEY" ] || die "--key: no such file: '$KEY'"
command -v jq >/dev/null || die "jq is needed"

name=$(basename "$TARBALL")
[[ "$name" =~ ^ottertube-([0-9a-f]{7})-linux-x64\.tar\.gz$ ]] || die "$name is not named ottertube-<commit7>-linux-x64.tar.gz"
c7=${BASH_REMATCH[1]}
info=$(tar -xzOf "$TARBALL" app/build-info.json 2>/dev/null) || die "$name has no app/build-info.json"
product=$(jq -r '.product // empty' <<< "$info")
version=$(jq -r '.version // empty' <<< "$info")
commit=$(jq -r '.commit // empty' <<< "$info")
builtAt=$(jq -r '.builtAt // empty' <<< "$info")
dirty=$(jq -r 'if has("dirty") then .dirty else false end' <<< "$info")
[ "$product" = OtterTube ] || die "build-info product is '$product', not OtterTube"
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "build-info version '$version' is not x.y.z"
[[ "$commit" =~ ^[0-9a-f]{40}$ ]] || die "build-info commit '$commit' is not 40 hex"
[ "${commit:0:7}" = "$c7" ] || die "the file name says $c7, build-info says ${commit:0:7}"
[ "$dirty" = false ] || die "build-info says the build is dirty; push only a clean build"

dir=${OUT:-$(dirname "$TARBALL")}
mkdir -p "$dir"
[ "$(cd "$dir" && pwd)/$name" = "$(cd "$(dirname "$TARBALL")" && pwd)/$name" ] || cp "$TARBALL" "$dir/$name"
manifest=$dir/update-linux-x64.json
jq -cn --arg version "$version" --arg commit "$commit" --arg builtAt "$builtAt" \
       --arg file "$name" --argjson size "$(stat -c %s "$TARBALL")" \
       --arg sha256 "$(sha256sum "$TARBALL" | cut -d' ' -f1)" \
   '{schema: 1, product: "OtterTube", version: $version, commit: $commit, dirty: false,
     builtAt: $builtAt, file: $file, size: $size, sha256: $sha256}' > "$manifest.tmp"
openssl pkeyutl -sign -inkey "$KEY" -rawin -in "$manifest.tmp" -out "$manifest.sig.bin" 2>/dev/null \
    || { rm -f "$manifest.tmp" "$manifest.sig.bin"; die "openssl could not sign with $KEY (is it an ed25519 private key?)"; }
base64 -w0 "$manifest.sig.bin" > "$manifest.sig"
rm -f "$manifest.sig.bin"
mv "$manifest.tmp" "$manifest"
echo "make-kids-update: signed $name ($version, ${commit:0:7}) -> $manifest"
