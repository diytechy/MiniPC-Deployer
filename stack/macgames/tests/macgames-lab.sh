#!/usr/bin/env bash
# macgames-lab.sh - the macgames site's Caddy routes, headers and knob, against
# the REAL Caddyfile block and the hub's own Caddy image (SR-179, SR-180;
# TC-1877).
#
# A LABELLED LAB SUITE: needs docker, curl and the local caddy-cloudflare image
# (CADDY_IMAGE_TAG in stack/.env.example), nothing from the network, no root
# beyond what docker needs. Meant for WSL Ubuntu on the dev PC or a lab VM -
# never the hub. It serves a FAKE bundle it writes itself (a few bytes of
# random "disk image", never the Owner's); everything it makes is under one temp
# directory and one container, macgames-lab-caddy, all removed at the end.
#
#   bash stack/macgames/tests/macgames-lab.sh
#
# What it proves, with the real block (TLS switched to `internal`, nothing else
# changed): the signed list's exact bytes, no-cache, never encoded even when
# the client offers gzip/br/zstd; the three game routes (with and without the
# slash) all answer the one page, no-cache; the wasm is application/wasm; a
# disk image is the folder's exact bytes, unencoded, and a Range request 206;
# the CSP frame-ancestors, COOP, COEP and nosniff are on every LAN answer; the
# folder is not listable and its README is 404; a missing file is 404; the knob
# turns the whole block into 404 for anything but exactly `true` (LAN or not);
# off the LAN, 403; and a caddy started WITHOUT the /srv/macgames mount (the
# fresh hub) answers 404 for every file.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
STACK="$(cd "$HERE/../.." && pwd)"
PASS=0 FAIL=0
ok()  { PASS=$((PASS + 1)); echo "PASS $*"; }
bad() { FAIL=$((FAIL + 1)); echo "FAIL $*"; }
command -v docker >/dev/null || { echo "SKIP needs docker"; exit 0; }
command -v curl >/dev/null || { echo "SKIP needs curl"; exit 0; }
CADDY_TAG="$(sed -n 's/^CADDY_IMAGE_TAG=//p' "$STACK/.env.example" | tail -1)"
IMAGE="${CADDY_IMAGE:-caddy-cloudflare:$CADDY_TAG}"
docker image inspect "$IMAGE" >/dev/null 2>&1 || { echo "SKIP needs the local image $IMAGE (vmtest/export-images.sh builds it)"; exit 0; }

W="$(mktemp -d /tmp/macgames-lab.XXXXXX)"
NAME=macgames-lab-caddy
PORT=18444
HOST=macgames.lab.test
cleanup() { docker rm -f "$NAME" >/dev/null 2>&1; rm -rf "$W"; }
trap cleanup EXIT
mkdir -p "$W/site/private" "$W/caddy"

# ── the fake bundle ─────────────────────────────────────────────────────────
python3 - "$W/site" <<'PY'
import json, os, sys
d = sys.argv[1]
open(d + "/index.html", "w").write("<!doctype html><title>game</title>" + "<p>mac</p>" * 400 + "\n")
# CRLF and a trailing newline on purpose, padded past encode's 512-byte minimum:
# a stray `encode` or a text rewrite would change these bytes.
open(d + "/index.json", "wb").write((json.dumps({"schema": 1, "note": "pad " * 200}, indent=2) + "\n").replace("\n", "\r\n").encode())
open(d + "/index.json.sig", "wb").write(os.urandom(64))
open(d + "/emulator.wasm", "wb").write(b"\0asm\1\0\0\0" + b"\0" * 2000)
open(d + "/service-worker.js", "w").write("self.addEventListener('install', () => {});\n" * 30)
open(d + "/private/clockwerx.img", "wb").write(os.urandom(2 * 1024 * 1024))
open(d + "/README.md", "w").write("not part of the site\n")
PY
cp "$STACK/macgames/site/README.md" "$W/site/README.md"
chmod -R a+rX "$W"

# ── the REAL block, TLS internal ────────────────────────────────────────────
awk '/^macgames\.\{\$DOMAIN\} \{/{on=1} on{print} on && /^\}/{exit}' "$STACK/caddy/Caddyfile" \
    | sed 's/^    import acme_cloudflare$/    tls internal/' >"$W/caddy/macgames.caddy"
grep -q '^    tls internal$' "$W/caddy/macgames.caddy" || { bad "0 the macgames block was not found in the Caddyfile"; echo "macgames-lab: $PASS passed, $FAIL failed"; exit 1; }
{ printf '{\n    servers {\n        protocols h1 h2\n    }\n}\n'; cat "$W/caddy/macgames.caddy"; } >"$W/caddy/Caddyfile"

start_caddy() {  # MOUNT(yes|no), LAN_CIDR, then -e flags for MACGAMES_SITE_ENABLED (none: unset)
    local mount="$1" cidr="$2"; shift 2
    local vol=()
    [ "$mount" = yes ] && vol=(-v "$W/site:/srv/macgames:ro")
    docker rm -f "$NAME" >/dev/null 2>&1
    docker run -d --name "$NAME" -p "127.0.0.1:$PORT:443" -e DOMAIN=lab.test -e LAN_CIDR="$cidr" "$@" \
        -v "$W/caddy/Caddyfile:/etc/caddy/Caddyfile:ro" "${vol[@]}" "$IMAGE" >/dev/null || return 1
    for _ in $(seq 1 40); do
        curl -sk -o /dev/null --resolve "$HOST:$PORT:127.0.0.1" "https://$HOST:$PORT/" && return 0
        sleep 0.25
    done
    docker logs "$NAME" 2>&1 | tail -5
    return 1
}
U="https://$HOST:$PORT"
AE='Accept-Encoding: gzip, deflate, br, zstd'
lab()  { curl -sk --resolve "$HOST:$PORT:127.0.0.1" "$@"; }
code() { lab -o /dev/null -w '%{http_code}' "$@"; }
hdrs() { lab -D - -o /dev/null -H "$AE" "$@" | tr -d '\r' | tr 'A-Z' 'a-z'; }
body_sha() { lab -H "$AE" "$@" | sha256sum | cut -d' ' -f1; }
file_sha() { sha256sum "$1" | cut -d' ' -f1; }
hval() { printf '%s\n' "$1" | sed -n "s/^$2: //p" | head -1; }
CSP='frame-ancestors https://ottertube.lab.test https://ot-prev.lab.test'

if start_caddy yes "0.0.0.0/0" -e MACGAMES_SITE_ENABLED=true; then
    # 1 the signed list: exact bytes, no-cache, never encoded
    for f in index.json index.json.sig; do
        h="$(hdrs "$U/$f")"; size="$(stat -c %s "$W/site/$f")"
        if [[ "$h" == "http/"*" 200"* ]] && [ "$(hval "$h" cache-control)" = no-cache ] && [ -z "$(hval "$h" content-encoding)" ] \
            && [ "$(hval "$h" content-length)" = "$size" ] && [ "$(body_sha "$U/$f")" = "$(file_sha "$W/site/$f")" ]; then
            ok "1 $f: 200, no-cache, no Content-Encoding (gzip/br/zstd offered), Content-Length $size, the folder's exact bytes"
        else bad "1 $f: $(printf '%s' "$h" | grep -E '^(http/|cache-control|content-encoding|content-length)' | tr '\n' ' ')"; fi
    done

    # 2 the three routes are the one page, no-cache
    want="$(file_sha "$W/site/index.html")"; badr=""
    for p in clockwerx/ clockwerx delirium/ delirium blobbo/ blobbo; do
        h="$(hdrs "$U/$p")"
        { [[ "$h" == "http/"*" 200"* ]] && [ "$(hval "$h" cache-control)" = no-cache ] && [ "$(lab "$U/$p" | sha256sum | cut -d' ' -f1)" = "$want" ]; } || badr="$badr $p"
    done
    [ -z "$badr" ] && ok "2 /clockwerx/ /delirium/ /blobbo, with and without the slash: 200, no-cache, the bytes of index.html" || bad "2 routes:$badr"

    # 3 the wasm's type, a disk image's exact bytes unencoded, and ranges
    h="$(hdrs "$U/emulator.wasm")"
    [ "$(hval "$h" content-type)" = application/wasm ] && ok "3a emulator.wasm is application/wasm" || bad "3a wasm type: $(hval "$h" content-type)"
    h="$(hdrs "$U/private/clockwerx.img")"; size="$(stat -c %s "$W/site/private/clockwerx.img")"
    if [[ "$h" == "http/"*" 200"* ]] && [ -z "$(hval "$h" content-encoding)" ] && [ "$(hval "$h" content-length)" = "$size" ] \
        && [ "$(body_sha "$U/private/clockwerx.img")" = "$(file_sha "$W/site/private/clockwerx.img")" ]; then
        ok "3b private/clockwerx.img: 200, Content-Length $size, unencoded, the folder's exact bytes"
    else bad "3b image: $(printf '%s' "$h" | grep -E '^(http/|content-encoding|content-length)' | tr '\n' ' ')"; fi
    r="$(lab -D - -o /dev/null -r 0-99 "$U/private/clockwerx.img" | tr -d '\r' | tr 'A-Z' 'a-z')"
    [[ "$r" == "http/"*" 206"* ]] && ok "3c the image with Range 0-99: 206" || bad "3c range: $(printf '%s' "$r" | head -2 | tr '\n' ' ')"

    # 4 the common headers on a page, the list, a static file and a 404
    badh=""
    for p in clockwerx/ index.json emulator.wasm service-worker.js nothing-here; do
        h="$(hdrs "$U/$p")"
        [ "$(hval "$h" content-security-policy)" = "$CSP" ] && [ "$(hval "$h" cross-origin-opener-policy)" = same-origin ] \
            && [ "$(hval "$h" cross-origin-embedder-policy)" = credentialless ] && [ "$(hval "$h" x-content-type-options)" = nosniff ] || badh="$badh $p"
    done
    [ -z "$badh" ] && ok "4 CSP frame-ancestors (both OtterTube origins), COOP same-origin, COEP credentialless, nosniff: on pages, the list, static files and a 404" || bad "4 headers missing on:$badh"

    # 5 nothing lists the folder, the README is not served, a missing file is 404
    miss=""
    for p in private/ private "" README.md nothing-here private/nothing.img; do
        c="$(code "$U/$p")"
        case "$p" in "") [ "$c" = 200 ] || miss="$miss [$p]=$c" ;; *) [ "$c" = 404 ] || miss="$miss $p=$c" ;; esac
    done
    listing="$(lab "$U/private/" | head -c 200)"
    [ -z "$miss" ] && [ -z "$listing" ] && ok "5 no folder listing, README.md 404, a missing file 404" || bad "5 served:$miss listing=[$listing]"
else
    bad "1-5 caddy did not start with the real block"
fi

# 6 the knob: exactly `true` serves; anything else, and unset, is 404 for every request
for v in false True TRUE yes 1 ""; do
    if start_caddy yes "0.0.0.0/0" -e "MACGAMES_SITE_ENABLED=$v"; then
        a="$(code "$U/index.json") $(code "$U/clockwerx/") $(code "$U/nothing")"
        [ "$a" = "404 404 404" ] && ok "6 MACGAMES_SITE_ENABLED='$v': every request 404" || bad "6 knob '$v': $a"
    else bad "6 caddy did not start with knob '$v'"; fi
done
if start_caddy yes "0.0.0.0/0"; then
    [ "$(code "$U/index.json") $(code "$U/clockwerx/")" = "404 404" ] && ok "6 knob unset: 404" || bad "6 knob unset served"
else bad "6 caddy did not start with the knob unset"; fi

# 7 off the LAN: 403, with the knob on
if start_caddy yes "192.0.2.0/24" -e MACGAMES_SITE_ENABLED=true; then
    [ "$(code "$U/index.json") $(code "$U/clockwerx/")" = "403 403" ] && ok "7 off the LAN: 403" || bad "7 off-LAN: $(code "$U/index.json") $(code "$U/clockwerx/")"
else bad "7 caddy did not start"; fi

# 8 a fresh hub: the knob on, no payload delivered (the folder holds its README only)
mkdir -p "$W/empty" && cp "$STACK/macgames/site/README.md" "$W/empty/" && chmod -R a+rX "$W/empty"
rm -rf "$W/site.full" && mv "$W/site" "$W/site.full" && mv "$W/empty" "$W/site"
if start_caddy yes "0.0.0.0/0" -e MACGAMES_SITE_ENABLED=true; then
    a="$(code "$U/index.json") $(code "$U/clockwerx/") $(code "$U/README.md")"
    [ "$a" = "404 404 404" ] && ok "8 on with no payload (README only): every file 404, the README included" || bad "8 empty folder: $a"
else bad "8 caddy did not start"; fi

echo "macgames-lab: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
