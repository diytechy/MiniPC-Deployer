#!/usr/bin/env bash
# Technitium DNS zero-touch provisioning (WI-4.7 step 2).
#
# Drives the Technitium HTTP API (DESIGN.md §14: "every console action is an API
# call") to bring a fresh Technitium container to the fully-configured state the
# always-on box needs — with ZERO clicks in the web console:
#
#   1. Log in with the admin password from .env (Technitium sets this password on
#      first container start via DNS_SERVER_ADMIN_PASSWORD; we log in with it).
#   2. Create a non-expiring API token for headless health/config, saved to
#      provision/.token (gitignored) so later `curl` health checks need no login.
#   3. Create a conditional forwarder zone for $DOMAIN and add split-horizon
#      A records for each hub subdomain → $LAN_IP. Those answer locally; the
#      apex and every other name resolve publicly (the external website). The
#      hub names have NO public record since 2026-10-15 - LAN/tunnel only.
#   4. Set upstream forwarders (Quad9 DoH by default) for recursion fallback.
#   5. Enable/refresh ad-blocking blocklists (same public lists as Pi-hole).
#
# IDEMPOTENT (AGENTS.md "automation-safe"): re-running is a no-op where state
# already matches — records are deleted-then-added, settings are declaratively
# set, and the token is reused if a saved one still authenticates. Safe on every
# boot; the first-boot systemd unit calls it after `docker compose up -d`.
#
# Usage:
#   provision-technitium.sh [--env PATH] [--host URL]
# Env/.env keys consumed: DOMAIN, LAN_IP, TECHNITIUM_ADMIN_PASSWORD,
#   TECHNITIUM_API_TOKEN_NAME, TECHNITIUM_FORWARDERS, TECHNITIUM_BLOCKLISTS,
#   TRACKER_SUBDOMAIN, FINANCE_SERVICE (via finance-service.sh), MAIN_BOX_IP,
#   EXTRA_SUBDOMAINS (SR-012),
#   WALL_HOST (the kiosk site — the panel resolves it through this box),
#   OTTERTUBE_SITE_ENABLED (empty: OTTERTUBE_ENABLED) + OTTERTUBE_SUBDOMAIN
#   (the OtterTube site and update channel, SN-051, SR-126),
#   CAMERA_VIEW_ENABLED + CAMERA_VIEW_SUBDOMAIN (the camera page, SN-057),
#   MACGAMES_SITE_ENABLED (the macgames site, SR-179, SR-180; its name is fixed).
#
# Exit codes: 0 success; nonzero (with a message) on any API failure — so the
# first-boot unit is marked failed and the operator can see it, rather than the
# box coming up with silently-broken DNS.
set -euo pipefail

# ── args / config ────────────────────────────────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${SCRIPT_DIR}/../.env"
API="http://127.0.0.1:5380"
TOKEN_FILE="${SCRIPT_DIR}/.token"

while [ $# -gt 0 ]; do
    case "$1" in
        --env)  ENV_FILE="$2"; shift 2 ;;
        --host) API="$2"; shift 2 ;;
        *) echo "unknown arg: $1" >&2; exit 2 ;;
    esac
done

# shellcheck disable=SC1090
# load_env_file FILE — export every KEY=VALUE in FILE **literally**.
#
# NEVER `source` a compose .env. Its values are literal text, and every
# basic_auth hash in this project is bcrypt — `$2a$14$…`. Sourcing makes bash
# expand them: under `set -u` it aborts on the unbound `$2` (which is exactly
# how first boot died), and WITHOUT `set -u` it is worse — `$2`/`$1` expand to
# nothing, the hash is silently corrupted, and auth then fails with nothing
# anywhere explaining why.
load_env_file() {
    local __f="$1" __line __k __v
    [ -f "$__f" ] || return 0
    while IFS= read -r __line || [ -n "$__line" ]; do
        case "$__line" in ''|'#'*) continue ;; esac
        case "$__line" in *=*) ;; *) continue ;; esac
        __k=${__line%%=*}
        __v=${__line#*=}
        __k=${__k#"${__k%%[![:space:]]*}"}
        __k=${__k%"${__k##*[![:space:]]}"}
        case "$__k" in ''|*[!A-Za-z0-9_]*) continue ;; esac
        case "$__v" in
            \"*\") __v=${__v#\"}; __v=${__v%\"} ;;
            \'*\') __v=${__v#\'}; __v=${__v%\'} ;;
            # UNQUOTED: strip a trailing ` # comment`, exactly as shell
            # sourcing and docker compose's own .env parser both do. Without
            # this, LAN_IP=0.0.0.0 followed by an explanatory comment reached
            # Technitium's API as part of the address and curl rejected the
            # URL. A `#` with no space before it is kept — it may be part of a
            # password.
            *) __v=${__v%%[[:space:]]#*}
               __v=${__v%"${__v##*[![:space:]]}"} ;;
        esac
        # Compose stores a literal '$' as '$$' (see compose_escape) because it
        # interpolates .env values. Collapse it back, so a script reading this
        # file sees exactly what the containers receive.
        __v=${__v//\$\$/\$}
        printf -v "$__k" '%s' "$__v" 2>/dev/null && export "$__k"
    done < "$__f"
}
load_env_file "$ENV_FILE"

: "${DOMAIN:?DOMAIN not set (from .env)}"
: "${LAN_IP:?LAN_IP not set (from .env)}"
: "${TECHNITIUM_ADMIN_PASSWORD:?TECHNITIUM_ADMIN_PASSWORD not set}"
TOKEN_NAME="${TECHNITIUM_API_TOKEN_NAME:-automation}"
TRACKER_SUBDOMAIN="${TRACKER_SUBDOMAIN:-tracker}"

# ── helpers ──────────────────────────────────────────────────────────────────
# jval KEY < json  → extract a top-level string value without needing jq.
# Technitium responses are shallow JSON; this covers "status","token","errorMessage".
jval() { sed -n "s/.*\"$1\"[[:space:]]*:[[:space:]]*\"\([^\"]*\)\".*/\1/p" | head -n1; }

# url VALUE → percent-encode for a query string (RFC 3986 unreserved kept as-is).
# Pure bash so it works on the minimal autoinstall host with no jq/python needed.
url() {
    local s="$1" out="" c i
    for (( i=0; i<${#s}; i++ )); do
        c="${s:$i:1}"
        case "$c" in
            [a-zA-Z0-9.~_-]) out+="$c" ;;
            *) out+="$(printf '%%%02X' "'$c")" ;;
        esac
    done
    printf '%s' "$out"
}

# api ENDPOINT [curl-args...] → echoes body; aborts if response status != "ok".
api() {
    local ep="$1"; shift
    local resp
    resp="$(curl -fsS "${API}${ep}" "$@")" || { echo "API call failed: $ep" >&2; exit 1; }
    local status; status="$(printf '%s' "$resp" | jval status)"
    if [ "$status" != "ok" ]; then
        echo "Technitium API error on $ep: $(printf '%s' "$resp" | jval errorMessage)" >&2
        echo "$resp" >&2
        exit 1
    fi
    printf '%s' "$resp"
}

# Wait for the Technitium web service to answer before doing anything.
wait_for_api() {
    local n=0
    until curl -fsS -o /dev/null "${API}/api/user/session/list" 2>/dev/null \
          || curl -fsS -o /dev/null "${API}/" 2>/dev/null; do
        n=$((n+1)); [ "$n" -ge 60 ] && { echo "Technitium API never came up on ${API}" >&2; exit 1; }
        sleep 2
    done
}

# ── 1. authenticate → get a token ────────────────────────────────────────────
# Reuse a saved token if it still authenticates (idempotent, avoids churn).
get_token() {
    if [ -f "$TOKEN_FILE" ]; then
        local saved; saved="$(cat "$TOKEN_FILE")"
        if curl -fsS "${API}/api/user/session/get?token=${saved}" 2>/dev/null | grep -q '"status":"ok"'; then
            printf '%s' "$saved"; return 0
        fi
    fi
    # Log in with the admin password, then mint a NON-expiring named API token.
    local login; login="$(api "/api/user/login?user=admin&pass=$(url "$TECHNITIUM_ADMIN_PASSWORD")&includeInfo=false")"
    local session; session="$(printf '%s' "$login" | jval token)"
    [ -n "$session" ] || { echo "login returned no session token" >&2; exit 1; }

    local mk; mk="$(api "/api/user/createToken?token=${session}&tokenName=$(url "$TOKEN_NAME")")"
    local apitoken; apitoken="$(printf '%s' "$mk" | jval token)"
    [ -n "$apitoken" ] || { echo "createToken returned no token" >&2; exit 1; }
    printf '%s' "$apitoken" > "$TOKEN_FILE"; chmod 600 "$TOKEN_FILE"
    printf '%s' "$apitoken"
}

# ── 2. zone + split-horizon records ──────────────────────────────────────────
#
# A CONDITIONAL FORWARDER ZONE, NOT A PRIMARY ONE (changed 2026-10-15). The
# apex and every name this script does not add belong to the EXTERNAL website,
# and the hub must hand those out exactly as public DNS does. A Primary zone is
# authoritative for the whole domain: it answered the apex with this box and
# `www` with NXDOMAIN, so nothing on the LAN or the tailnet could reach the
# real site. A Forwarder zone (forwarder=this-server, i.e. normal recursion
# through the global forwarders) answers the records added below locally and
# resolves everything else publicly - measured on Technitium 15.2 against a
# scratch zone before the live zone was converted.
#
# CONVERSION IS DESTRUCTIVE, so it is guarded: an existing Primary zone is
# exported to provision/ first, then deleted and recreated. The records are
# re-added by main() below, so nothing has to be carried across.
# zone_type TOKEN [ZONE] → the zone's type (Primary, Forwarder, ...), or empty
# when no such zone exists. ZONE defaults to $DOMAIN.
zone_type() {
    curl -fsS "${API}/api/zones/list?token=$1" 2>/dev/null \
        | grep -o "\"name\":\"${2:-$DOMAIN}\",\"type\":\"[A-Za-z]*\"" | sed 's/.*"type":"\([A-Za-z]*\)"/\1/' | head -n1
}
ensure_zone() {
    local tok="$1" have
    have="$(zone_type "$tok")"
    if [ "$have" = Forwarder ]; then
        echo "  zone $DOMAIN already a forwarder zone (ok)"; return 0
    fi
    if [ -n "$have" ]; then
        local bak; bak="${SCRIPT_DIR}/zone-${DOMAIN}-${have}-$(date +%Y%m%d%H%M%S).bak"
        curl -fsS "${API}/api/zones/export?token=${tok}&zone=$(url "$DOMAIN")" > "$bak" \
            || { echo "zone export failed - refusing to convert $DOMAIN" >&2; exit 1; }
        chmod 600 "$bak"
        api "/api/zones/delete?token=${tok}&zone=$(url "$DOMAIN")" >/dev/null
        echo "  zone $DOMAIN was ${have}; exported to $bak and removed for conversion"
    fi
    api "/api/zones/create?token=${tok}&zone=$(url "$DOMAIN")&type=Forwarder&protocol=Udp&forwarder=this-server" >/dev/null
    echo "  zone $DOMAIN created as a forwarder zone"
}

# add_a TOKEN FQDN IP → FQDN answers A IP from a PINPOINT zone of its own.
#
# ONE PRIMARY ZONE PER NAME (changed 2026-10-19). Until then the A record sat in
# the $DOMAIN forwarder zone, and Technitium answers a forwarder zone's records
# only for the TYPE they hold: AAAA and HTTPS queries for a hub name went on to
# public DNS. With no public record they came back NXDOMAIN - "this name does
# not exist" - beside an A answer saying it does, and an RFC 8020 resolver may
# cache that for the whole name. While a public `*` wildcard existed
# (2026-10-15..19) the same leak handed LAN clients Cloudflare's IPv6 addresses
# and an HTTPS record pointing at Cloudflare, so an IPv6-capable client got
# Cloudflare's 521 page instead of the hub.
#
# A Primary zone holding just this name is authoritative for it: A answers
# locally and every other type is NOERROR/NODATA. Names this script does not
# add - the apex, www - have no zone of their own and still fall through to the
# forwarder zone, which resolves them publicly. Nested names (kuma.admin.<domain>
# beside admin.<domain>) are separate zones; the longest match wins. Measured
# on Technitium 15.2 with a scratch zone before the live run.
#
# The name's old record in the forwarder zone is removed, whatever address it
# held, so each name has exactly one source. Overwrite-add keeps it idempotent.
add_a() {
    local tok="$1" fqdn="$2" ip="$3" old
    if [ "$fqdn" = "$DOMAIN" ]; then
        # A Primary zone named $DOMAIN would REPLACE the forwarder zone and
        # claim the external website (the 2026-10-15 defect, TC-H-I02).
        echo "  WARN: refusing a record for the apex ${DOMAIN} - it is the external website"
        return 0
    fi
    if [ -z "$(zone_type "$tok" "$fqdn")" ]; then
        api "/api/zones/create?token=${tok}&zone=$(url "$fqdn")&type=Primary" >/dev/null
    fi
    for old in $(curl -fsS "${API}/api/zones/records/get?token=${tok}&domain=$(url "$fqdn")&zone=$(url "$DOMAIN")" 2>/dev/null \
                   | grep -o '"ipAddress":"[^"]*"' | sed 's/.*:"\(.*\)"/\1/'); do
        curl -fsS "${API}/api/zones/records/delete?token=${tok}&domain=$(url "$fqdn")&zone=$(url "$DOMAIN")&type=A&value=${old}" >/dev/null 2>&1 || true
    done
    api "/api/zones/records/add?token=${tok}&domain=$(url "$fqdn")&zone=$(url "$fqdn")&type=A&ipAddress=${ip}&ttl=300&overwrite=true" >/dev/null
    echo "  A  ${fqdn} → ${ip}"
}

# ── 3. forwarders ────────────────────────────────────────────────────────────
set_forwarders() {
    local tok="$1"
    [ -n "${TECHNITIUM_FORWARDERS:-}" ] || { echo "  forwarders: none set, leaving recursion as-is"; return 0; }
    # Space-separated → comma-separated for the API; DoH URLs imply protocol Https.
    local fwd; fwd="$(printf '%s' "$TECHNITIUM_FORWARDERS" | tr ' ' ',')"
    local proto="Udp"
    printf '%s' "$fwd" | grep -q 'https://' && proto="Https"
    api "/api/settings/set?token=${tok}&forwarders=$(url "$fwd")&forwarderProtocol=${proto}" >/dev/null
    echo "  forwarders set (${proto}): ${fwd}"
}

# ── 4. blocklists ────────────────────────────────────────────────────────────
set_blocklists() {
    local tok="$1"
    [ -n "${TECHNITIUM_BLOCKLISTS:-}" ] || { echo "  blocklists: none set"; return 0; }
    local bl; bl="$(printf '%s' "$TECHNITIUM_BLOCKLISTS" | tr ' ' ',')"
    api "/api/settings/set?token=${tok}&enableBlocking=true&blockListUrls=$(url "$bl")&blockListUrlUpdateIntervalHours=24" >/dev/null
    echo "  blocklists set + blocking enabled"
    # Trigger an immediate refresh so blocking is live without waiting a day.
    curl -fsS "${API}/api/settings/forceUpdateBlockLists?token=${tok}" >/dev/null 2>&1 || true
}

# ── main ─────────────────────────────────────────────────────────────────────
main() {
    echo "== Technitium provisioning against ${API} =="
    wait_for_api
    local TOKEN; TOKEN="$(get_token)"
    echo "token ready (saved to ${TOKEN_FILE})"

    echo "zone + split-horizon records for ${DOMAIN}:"
    ensure_zone "$TOKEN"
    add_a "$TOKEN" "${TRACKER_SUBDOMAIN}.${DOMAIN}" "$LAN_IP"
    # (actual.<domain> is no longer added: it was the old redirect, gone since
    # 2026-12-01. A record an earlier run made is left in the zone.)
    # actual.admin.<domain> ONLY WHEN ACTUAL IS THE CHOSEN FINANCE SERVICE
    # (FINANCE_SERVICE=actual, SR-099, LLR-1863): one finance service at a time,
    # and the knob is read by the one shared reader, never here. A refused or
    # absent knob adds nothing. A record an earlier run made stays in the zone
    # when the choice changes; the Caddy site behind it is dormant then.
    if [ "$(bash "$SCRIPT_DIR/finance-service.sh" choice --env "$ENV_FILE" 2>/dev/null)" = actual ]; then
        add_a "$TOKEN" "actual.admin.${DOMAIN}" "$LAN_IP"
    fi
    # Dormant Sure site still needs the LAN answer when the Owner enables it.
    # Implements: SR-062, LLR-1042.
    add_a "$TOKEN" "${SURE_SUBDOMAIN:-sure}.${DOMAIN}" "$LAN_IP"
    add_a "$TOKEN" "dns.${DOMAIN}"                   "$LAN_IP"
    # NO APEX RECORD (removed 2026-10-15): the bare domain is the external
    # website, and the forwarder zone resolves it publicly. An apex record here
    # would send every LAN and tailnet visitor to this box instead.
    # Optional: BlueMap / map on the MAIN box (only if MAIN_BOX_IP is set).
    if [ -n "${MAIN_BOX_IP:-}" ]; then
        add_a "$TOKEN" "map.${DOMAIN}" "$LAN_IP"   # served by Caddy on THIS box, proxied to main
    fi
    # THE KIOSK HOST, MISSING UNTIL 2026-08-08. Every other name Caddy serves got
    # a record here and WALL_HOST did not, so `dig wall.<domain>` returned
    # NXDOMAIN on a box that was otherwise a correct split-horizon resolver.
    #
    # WHY NOBODY NOTICED: the DDNS updater then kept a wildcard `*.<domain>` at
    # Cloudflare (retired 2026-10-15; a public wildcard is now a defect,
    # TC-H-I01), so the name resolved from anywhere that was NOT using
    # this resolver — including the workstation anyone would test from. It fails
    # in exactly one place: on the LAN, through the hub, which is the only place
    # it is ever used. The panel points at this box for DNS (TC-P-C05) and the
    # kiosk site is its entire reason to exist, so this record is the first link
    # in the chain the wall hangs off, and the lab had never got far enough to
    # reach it (the interconnect stage has never once been arrived at).
    #
    # Guarded on WALL_HOST being set and inside the zone: a panel-less build
    # leaves it unset, and a WALL_HOST pointing somewhere else entirely is a
    # configuration this script has no business inventing a record for.
    if [ -n "${WALL_HOST:-}" ]; then
        case "$WALL_HOST" in
            "$DOMAIN"|*".$DOMAIN")
                add_a "$TOKEN" "$WALL_HOST" "$LAN_IP" ;;
            *)
                echo "  WARN: WALL_HOST='$WALL_HOST' is outside zone '${DOMAIN}' — no record added."
                echo "        The panel resolves through this box, so it will not find the kiosk site." ;;
        esac
    else
        echo "  note: WALL_HOST is unset — no kiosk record. Correct only for a hub with no panel."
    fi
    # THE BOX'S OWN HOSTNAME, MISSING UNTIL 2026-08-08. Every service name had a
    # record and the machine itself did not, so nothing on the LAN could reach
    # this box by the name it answers to.
    #
    # WHERE THAT BIT: the panel's music mount is `//<hostname>/Media` (storage-map
    # §4a). `mount.cifs` resolves that through getaddrinfo like anything else, so
    # with no record it fails with "could not resolve address for <hostname>" —
    # which reads as a Samba or share-permission fault and is neither. The share
    # was serving anonymously and correctly the whole time.
    #
    # A short name still needs a search domain to become this FQDN; that half is
    # the panel's resolver configuration and, if the storage map is to keep using
    # the short form, an Owner decision. This half is unambiguous: the hub should
    # be findable by name in its own zone.
    _hostname="$(hostname -s 2>/dev/null || hostname 2>/dev/null)"
    if [ -n "${_hostname:-}" ]; then
        add_a "$TOKEN" "${_hostname}.${DOMAIN}" "$LAN_IP"
    else
        echo "  WARN: could not determine this box's hostname — no self record added."
    fi

    # MINI-SERV, THE OTHER BOX ON THIS LAN THAT ANYTHING MOUNTS — added
    # 2026-08-09, and it is the same defect as the two above, one machine over.
    #
    # It is NOT this box's to name, but it IS this box's to RESOLVE: everything
    # that mounts it (the panel's frame-video sync, this box's own backup ingest)
    # asks this resolver, and Mini-serv is a Windows box that publishes no DNS
    # record of its own anywhere.
    #
    # MEASURED 2026-08-09, and the two boxes fail differently, which is why a
    # short name cannot be left to chance:
    #   panel:  `resolvectl query MINI-SERV` -> "No appropriate name servers or
    #           networks for name found". systemd-resolved will not send a
    #           single label to unicast DNS, so the frame flow never even tried.
    #   hub:    the cifs mount failed with "No route to host" rather than a
    #           resolution error — consistent with a multicast answer carrying
    #           only a link-local IPv6 address (fe80::…), which cifs cannot use
    #           without a scope id.
    #
    # One record fixes both, because both boxes resolve through here. The
    # consumers then name it `mini-serv.<domain>`, exactly as they name this box.
    #
    # MAIN_BOX_IP is Mini-serv's address (storage-map §1 `mini-serv`; the knob
    # predates this use and already carries @identity:miniserv.LanIp). Guarded:
    # a deployment without that box set leaves it empty and gets no record,
    # rather than an A record pointing at nothing.
    if [ -n "${MAIN_BOX_IP:-}" ]; then
        add_a "$TOKEN" "mini-serv.${DOMAIN}" "$MAIN_BOX_IP"
    else
        echo "  note: MAIN_BOX_IP is unset — no mini-serv record. Correct only for a hub with no Mini-serv."
    fi

    # THE LLM GATEWAY (SR-043), AND IT IS THE wall.<domain> BUG AGAIN. Caddy
    # serves {$LLM_GATEWAY_HOST}, so without a record here the site exists, the
    # container runs healthy, and no client on this LAN can reach it by name.
    #
    # It was nearly missed the same way, and by the same reasoning: the compose
    # file said the wildcard DDNS record "already resolves it, so no new public
    # name is created". That was true at Cloudflare and IRRELEVANT here; since
    # 2026-10-15 there is no wildcard, and this record is the ONLY answer the
    # name has anywhere. This resolver is the only place the name is used. Read
    # the WALL_HOST note above; this is the second instance of it.
    #
    # Guarded on the label being set, so a hub without the profile gets no
    # record rather than one pointing at a service that is not there.
    if [ -n "${LLM_GATEWAY_SUBDOMAIN:-}" ]; then
        add_a "$TOKEN" "${LLM_GATEWAY_SUBDOMAIN}.${DOMAIN}" "$LAN_IP"
    fi

    # OTTERTUBE (SN-051, SR-117, SR-126): the name answers on the LAN only
    # while the SITE knob is on - the web build and the update channel. A hub
    # with it off gets no record rather than one for a site that answers 404.
    # OTTERTUBE_SITE_ENABLED, or when it is empty the library knob
    # OTTERTUBE_ENABLED (every .env before the split has only that one, so its
    # record stays); exactly `true`, as compose hands it to the Caddyfile.
    local __ot_site="${OTTERTUBE_SITE_ENABLED:-${OTTERTUBE_ENABLED:-}}"
    if [ "$__ot_site" = true ]; then
        add_a "$TOKEN" "${OTTERTUBE_SUBDOMAIN:-ottertube}.${DOMAIN}" "$LAN_IP"
    fi

    # MACGAMES (SR-179, SR-180): macgames.<DOMAIN>, a FIXED name (OtterTube binds
    # the add-ons' saves to its origin, so there is no subdomain knob), answers
    # on the LAN only while the knob is EXACTLY `true`, as caddy reads it. A hub
    # with it off or unset gets no record rather than one for a site that
    # answers 404. A pinpoint zone like every hub name; never a wildcard.
    if [ "${MACGAMES_SITE_ENABLED:-}" = true ]; then
        add_a "$TOKEN" "macgames.${DOMAIN}" "$LAN_IP"
    fi

    # THE CAMERA PAGE (SN-057, SR-171): an A record only, and only while the
    # page is on (exactly `true`, as caddy reads it). IPv4 only on purpose:
    # the page's gate admits tailnet IPv4 and refuses IPv6 as shipped, so the
    # name must not lead a phone to the hub over IPv6.
    if [ "${CAMERA_VIEW_ENABLED:-}" = true ]; then
        add_a "$TOKEN" "${CAMERA_VIEW_SUBDOMAIN:-cameras}.${DOMAIN}" "$LAN_IP"
    fi

    # Tier-2 opt-in subdomains (SR-012): bare labels from EXTRA_SUBDOMAINS in
    # .env (space/comma-separated, e.g. "vault photos music"), one A record each
    # → LAN_IP. Empty = no-op. Pairs with the commented Caddyfile sites.
    if [ -n "${EXTRA_SUBDOMAINS:-}" ]; then
        for sub in $(printf '%s' "$EXTRA_SUBDOMAINS" | tr ',' ' '); do
            add_a "$TOKEN" "${sub}.${DOMAIN}" "$LAN_IP"
        done
    fi

    echo "forwarders:"; set_forwarders "$TOKEN"
    echo "blocklists:"; set_blocklists "$TOKEN"

    echo "== provisioning complete =="
}

main "$@"
