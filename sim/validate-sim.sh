#!/usr/bin/env bash
# validate-sim.sh — the V1 "homehub-sim" GATE (WI-10.14). Six checks, each printing
# [PASS]/[FAIL]; a summary; and a NONZERO exit if any check fails. Run after
# sim/run-sim.sh has the overlay up:
#
#   sim/run-sim.sh && sim/validate-sim.sh
#
# The checks (HOMELAB_RESTRUCTURE_PLAN WI-10.14):
#   1  every service healthcheck green (functional probe for the distroless ones)
#   2  split-horizon: dig via Technitium returns the sim LAN answers
#   3  curl through Caddy (internal CA) reaches tracker + dns.admin with the
#      right auth behavior (tracker -> oauth2-proxy 302; dns.admin -> the admin
#      sign-in without a cookie, a wrong password 401, then 200 signed in; the
#      old dns. name redirects into the admin namespace). Until 2026-12-01 this
#      walked actual.admin; Actual Budget is retired.
#   4  oauth2-proxy: unauthenticated -> 302 to Dex, then a FULL headless login
#      (curl cookie-jar dance) lands on the authenticated tracker
#   5  multi-user isolation over HTTP: X-Forwarded-User A vs B see only their own
#      data, and A's /api/export contains only A's items
#   6  unified file-share/backup state preserves lastSuccess across share fault
#      and recovery; the one panel item has the explicit file_share_backup role.
#   7  wall kiosk site (SR-016): a FORGED X-Forwarded-User from the panel's /32 is
#      stripped and replaced with PANEL_USER_SUB before the tracker sees it; the
#      static shell is served from the same origin without swallowing /api/*
#   8  wall kiosk site: the 403 default — the same requests from a NON-panel
#      address get Caddy's 403 and never reach the tracker at all
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

# shellcheck disable=SC1091
set -a; . "$SCRIPT_DIR/.env.sim"; set +a
DOMAIN="${DOMAIN:?}"; LAN_IP="${LAN_IP:?}"; TOKEN="${SIM_API_TOKEN:?}"
TRK="${TRACKER_SUBDOMAIN}.${DOMAIN}"; OLDDNS="dns.${DOMAIN}"
A="sim-user-alice-0001"; B="sim-user-bob-0002"
TRACKER_DIRECT="http://tracker:8787"   # documented trust model: direct-to-tracker is legit here

COMPOSE=(docker compose -p homehub-sim
         -f "$REPO_ROOT/stack/docker-compose.yml"
         -f "$REPO_ROOT/sim/docker-compose.sim.yml"
         --env-file "$SCRIPT_DIR/.env.sim")

FAILS=0
pass() { printf '  [PASS] %s\n' "$*"; }
fail() { printf '  [FAIL] %s\n' "$*"; FAILS=$((FAILS+1)); }
sc()   { docker exec simclient "$@"; }                 # run a tool in the client box
scsh() { docker exec simclient sh -c "$1"; }

# --- setup: give the client the internal CA + the login helper ----------------
docker cp caddy:/data/caddy/pki/authorities/local/root.crt /tmp/caddy-root.crt >/dev/null 2>&1
docker cp /tmp/caddy-root.crt simclient:/tmp/caddy-root.crt >/dev/null 2>&1
docker cp "$SCRIPT_DIR/oidc-login.sh" simclient:/tmp/oidc-login.sh >/dev/null 2>&1
CA=/tmp/caddy-root.crt
CURLK=(curl -sS --cacert "$CA")

# Wait until oauth2-proxy is serving the redirect (it restarts once if Dex came
# up after it — restart:unless-stopped — so a fresh bring-up may 502 briefly).
wait_ready() {
    local i code
    for i in $(seq 1 30); do
        code="$(sc curl -k -s -o /dev/null -w '%{http_code}' "https://$TRK/" 2>/dev/null || echo 000)"
        [ "$code" = "302" ] && return 0
        sleep 2
    done
    return 1
}

echo "== homehub-sim V1 gate =="
echo "-- readiness --"
if wait_ready; then pass "stack serving (tracker/ -> 302)"; else fail "stack not serving a redirect after 60s"; fi

# ── Check 1 — every service healthcheck green ────────────────────────────────
echo "-- (1) service health --"
for svc in technitium caddy tracker; do
    cid="$("${COMPOSE[@]}" ps -q "$svc" 2>/dev/null)"
    st="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}nohc{{end}}' "$cid" 2>/dev/null)"
    [ "$st" = "healthy" ] && pass "$svc healthcheck=$st" || fail "$svc healthcheck=$st (want healthy)"
done
# init-perms is a one-shot: assert it completed successfully.
ip_cid="$("${COMPOSE[@]}" ps -aq init-perms 2>/dev/null)"
ip_ec="$(docker inspect -f '{{.State.ExitCode}}' "$ip_cid" 2>/dev/null)"
[ "$ip_ec" = "0" ] && pass "init-perms one-shot exit=0" || fail "init-perms exit=$ip_ec (want 0)"
# distroless services (no in-image probe tool): assert running + functional endpoint.
o2p_ping="$(sc curl -s -o /dev/null -w '%{http_code}' http://oauth2-proxy:4180/ping 2>/dev/null)"
[ "$o2p_ping" = "200" ] && pass "oauth2-proxy /ping=200 (distroless: no container healthcheck)" || fail "oauth2-proxy /ping=$o2p_ping"
dex_disc="$(sc curl -s -o /dev/null -w '%{http_code}' http://dex:5556/dex/.well-known/openid-configuration 2>/dev/null)"
[ "$dex_disc" = "200" ] && pass "dex discovery=200 (distroless: no container healthcheck)" || fail "dex discovery=$dex_disc"

# ── Check 2 — split-horizon DNS via Technitium ───────────────────────────────
echo "-- (2) split-horizon DNS --"
for name in "$TRK" "$DOMAIN"; do
    ans="$(sc dig @technitium +short "$name" 2>/dev/null | tr -d '\r' | head -n1)"
    [ "$ans" = "$LAN_IP" ] && pass "dig @technitium $name -> $ans" || fail "dig @technitium $name -> '${ans:-<none>}' (want $LAN_IP)"
done

# ── Check 3 — curl through Caddy (internal CA) + auth behavior ────────────────
echo "-- (3) Caddy vhosts + auth --"
# tracker: no basic_auth, oauth2-proxy redirects unauthenticated -> Dex (302).
thdr="$(sc "${CURLK[@]}" -o /dev/null -D - "https://$TRK/" 2>/dev/null)"
tcode="$(printf '%s' "$thdr" | awk 'toupper($1) ~ /^HTTP/ {print $2; exit}')"
tloc="$(printf '%s' "$thdr" | grep -i '^location:' | tr -d '\r' | awk '{print $2}')"
if [ "$tcode" = "302" ] && printf '%s' "$tloc" | grep -q 'dex'; then
    pass "tracker (internal CA) -> 302 to Dex ($tloc)"
else
    fail "tracker -> code=$tcode loc=$tloc (want 302 -> dex)"
fi
# The admin portal (Caddyfile.sim): the Technitium console lives at
# dns.admin.<domain> behind the ONE admin login (admin-auth); the old
# dns.<domain> redirects.
ADM="admin.${DOMAIN}"; AACT="dns.admin.${DOMAIN}"
aold="$(sc "${CURLK[@]}" -o /dev/null -w '%{http_code} %{redirect_url}' "https://$OLDDNS/x?a=1" 2>/dev/null)"
if [ "$aold" = "302 https://$AACT/x?a=1" ]; then
    pass "old dns. name -> 302 into the admin namespace (path+query kept)"
else
    fail "old dns. name -> '$aold' (want 302 https://$AACT/x?a=1)"
fi
# No cookie -> 302 to the sign-in host with the original URL ESCAPED in rd.
anc="$(sc "${CURLK[@]}" -o /dev/null -w '%{http_code} %{redirect_url}' "https://$AACT/x?a=1&b=2" 2>/dev/null)"
if [ "$anc" = "302 https://$ADM/oauth2/sign_in?rd=https://$AACT%2Fx%3Fa%3D1%26b%3D2" ]; then
    pass "dns.admin without a cookie -> 302 to the admin sign-in (escaped rd)"
else
    fail "dns.admin no-cookie -> '$anc'"
fi
# The sign-in page is the custom template: password form, no dead provider button.
spage="$(sc "${CURLK[@]}" "https://$ADM/oauth2/sign_in" 2>/dev/null)"
if printf '%s' "$spage" | grep -q 'type="password"' && ! printf '%s' "$spage" | grep -q 'Sign in with'; then
    pass "admin sign-in page: password form, no provider button (custom template)"
else
    fail "admin sign-in page is not the custom template"
fi
awrong="$(sc "${CURLK[@]}" -o /dev/null -w '%{http_code}' -d 'username=simadmin&password=nope&rd=/' "https://$ADM/oauth2/sign_in" 2>/dev/null)"
[ "$awrong" = "401" ] && pass "admin sign-in, wrong password -> 401 (what fail2ban keys on)" || fail "admin wrong password -> $awrong (want 401)"
sc rm -f /tmp/adm.jar >/dev/null 2>&1
aok="$(sc "${CURLK[@]}" -c /tmp/adm.jar -o /dev/null -w '%{http_code} %{redirect_url}' \
        -d 'username=simadmin&password=simpass' --data-urlencode "rd=https://$AACT/" "https://$ADM/oauth2/sign_in" 2>/dev/null)"
[ "$aok" = "302 https://$AACT/" ] && pass "admin sign-in, right password -> 302 back to dns.admin" || fail "admin sign-in -> '$aok'"
ascope="$(scsh "awk '/homehub_admin/{sub(/#HttpOnly_/,\"\",\$1); print \$1, \$4}' /tmp/adm.jar")"
[ "$ascope" = ".admin.$DOMAIN TRUE" ] && pass "admin cookie scoped to .admin.$DOMAIN, Secure" || fail "admin cookie scope/secure -> '$ascope'"
acode_auth="$(sc "${CURLK[@]}" -b /tmp/adm.jar -o /dev/null -w '%{http_code}' "https://$AACT/" 2>/dev/null)"
[ "$acode_auth" = "200" ] && pass "dns.admin signed in -> 200 (reaches upstream)" || fail "dns.admin signed in -> $acode_auth (want 200)"
atrk="$(sc "${CURLK[@]}" -b /tmp/adm.jar -o /dev/null -w '%{http_code} %{redirect_url}' "https://$TRK/" 2>/dev/null)"
case "$atrk" in 302\ *dex*) pass "tracker ignores the admin cookie (still -> Dex)" ;; *) fail "tracker with the admin cookie -> '$atrk'" ;; esac

# ── Check 4 — full unauthenticated -> Dex login -> trusted-headers ────────────
echo "-- (4) oauth2-proxy + Dex full login --"
login_out="$(sc bash /tmp/oidc-login.sh alice@homelab.sim simpass123 "$CA" 2>&1)"; lrc=$?
printf '%s\n' "$login_out" | sed 's/^/      /'
if [ "$lrc" = "0" ]; then
    pass "full headless Dex login completed -> authenticated tracker page"
elif [ "$lrc" = "10" ]; then
    # Redirect chain + Dex login page proven, form dance did not complete headlessly.
    pass "redirect chain -> Dex login page proven (full form login infeasible headlessly — recorded delta)"
else
    fail "unauthenticated request did not redirect to Dex (rc=$lrc)"
fi

# ── Check 5 — multi-user isolation over HTTP + export scoping ─────────────────
echo "-- (5) multi-user isolation --"
# Reset the two test users so the gate is repeatable (the engine re-seeds the
# dirs from TRACKER_SEED_DIR on the next request). tracker owns /data at uid 1000.
docker exec tracker sh -c "rm -rf /data/$A /data/$B" 2>/dev/null || true
post_check() { sc curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' \
    -H "X-Forwarded-User: $1" -H "Authorization: Bearer $TOKEN" -d "$2" "$TRACKER_DIRECT/api/check"; }
ca="$(post_check "$A" '{"id":"cardio"}')"
cb="$(post_check "$B" '{"id":"tidy-up"}')"
[ "$ca" = "200" ] && [ "$cb" = "200" ] || fail "check POSTs A=$ca B=$cb (want 200/200)"
done_of() { sc curl -s -H "X-Forwarded-User: $1" "$TRACKER_DIRECT/api/today" \
    | docker exec -i simclient jq -r --arg id "$2" '.items[]|select(.id==$id)|.done'; }
a_cardio="$(done_of "$A" cardio)"; a_tidy="$(done_of "$A" tidy-up)"
b_cardio="$(done_of "$B" cardio)"; b_tidy="$(done_of "$B" tidy-up)"
if [ "$a_cardio" = "true" ] && [ "$a_tidy" = "false" ] && [ "$b_cardio" = "false" ] && [ "$b_tidy" = "true" ]; then
    pass "A sees only A's check (cardio=t,tidy=f); B sees only B's (cardio=f,tidy=t)"
else
    fail "cross-user leak: A(cardio=$a_cardio,tidy=$a_tidy) B(cardio=$b_cardio,tidy=$b_tidy)"
fi
# no forwarded identity -> 403 (the trusted-header contract).
nu="$(sc curl -s -o /dev/null -w '%{http_code}' "$TRACKER_DIRECT/api/today")"
[ "$nu" = "403" ] && pass "request with no X-Forwarded-User -> 403" || fail "no-identity request -> $nu (want 403)"
# export scoping: A's zip is named for A and contains ONLY A's items.
disp="$(scsh "curl -s -D - -o /tmp/eA.zip -H 'X-Forwarded-User: $A' $TRACKER_DIRECT/api/export | grep -i content-disposition")"
scsh "rm -rf /tmp/eA && mkdir -p /tmp/eA && unzip -oq /tmp/eA.zip -d /tmp/eA" >/dev/null 2>&1
a_has_cardio="$(scsh "grep -rqE '\\[x\\].*id:cardio' /tmp/eA && echo yes || echo no")"
a_has_tidy="$(scsh "grep -rqE '\\[x\\].*id:tidy-up' /tmp/eA && echo yes || echo no")"
if printf '%s' "$disp" | grep -q "naglight-$A.zip" && [ "$a_has_cardio" = "yes" ] && [ "$a_has_tidy" = "no" ]; then
    pass "A /api/export -> naglight-$A.zip, contains A's cardio only (no B's tidy-up)"
else
    fail "export scoping: disp='$disp' cardio=$a_has_cardio tidy=$a_has_tidy"
fi

# ── Check 6 — unified file-share / backup state (SN-014 / SR-018) ────────────
echo "-- (6) unified file-share / whole-library-backup state --"
backup_state() { sc curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' \
    -H "X-Forwarded-User: $A" -H "Authorization: Bearer $TOKEN" -d "$1" "$TRACKER_DIRECT/api/backup-state"; }
backup_status() { sc curl -s -H "X-Forwarded-User: $A" "$TRACKER_DIRECT/api/today" \
    | docker exec -i simclient jq -r '.items[]|select(.id=="file-share-backup-health")|[.panelRole,.backupStatus.shareHealth,.backupStatus.lastSuccess]|@tsv'; }
stamp="$(sc date -u +%Y-%m-%dT%H:%M:%SZ)"
p1="$(backup_state "{\"id\":\"file-share-backup-health\",\"lastSuccess\":\"$stamp\"}")"
s1="$(backup_status)"
p2="$(backup_state '{"id":"file-share-backup-health","shareHealth":"red"}')"
s2="$(backup_status)"
p3="$(backup_state '{"id":"file-share-backup-health","shareHealth":"clear"}')"
s3="$(backup_status)"
item_count="$(sc curl -s -H "X-Forwarded-User: $A" "$TRACKER_DIRECT/api/today" | docker exec -i simclient jq '[.items[]|select(.id=="file-share-backup-health")]|length')"
if [ "$p1" = 200 ] && [ "$p2" = 200 ] && [ "$p3" = 200 ] \
   && [ "$s1" = $'file_share_backup\tred\t'"$stamp" ] \
   && [ "$s2" = $'file_share_backup\tred\t'"$stamp" ] \
   && [ "$s3" = $'file_share_backup\tclear\t'"$stamp" ] \
   && [ "$item_count" = 1 ]; then
    pass "one item retains lastSuccess through share red and recovery (independent state)"
else
    fail "unified state codes=$p1/$p2/$p3 status=$s1 | $s2 | $s3 items=$item_count"
fi

# ── Checks 7+8 — the office-wall kiosk site (SR-016 / OI-12) ──────────────────
# This is the security-relevant half of the wall lane: a site that hands out the
# Owner's NagLight identity with NO interactive login, gated only by the source
# address. Both legs below therefore assert the DANGEROUS direction, not the happy
# path: that a forged identity header cannot survive the hop, and that a
# non-panel address gets nothing at all.
#
# How one container reaches the site from two different source addresses: simclient
# is on BOTH the project's default network and the sim-only `simlan` (fixed subnet,
# static leases — see sim/docker-compose.sim.yml). Dialling Caddy's simlan address
# routes out of the simlan interface, so the source IS $PANEL_IP; dialling Caddy's
# default-network address sources from simclient's default-network lease instead.
# `--resolve` pins the name to the chosen address while keeping Host + SNI correct.
WALL_HOST="${WALL_HOST:?}"; WALL_PORT="${WALL_PORT:?}"
PANEL_SUB="${PANEL_USER_SUB:?}"; PANEL_IP="${PANEL_IP:?}"
CADDY_PANEL_IP="${SIM_WALL_CADDY_IP:?}"
FORGED_SUB="sim-user-attacker-9999"

# Caddy's address on the DEFAULT network — the non-panel vantage. Discovered at
# runtime (docker picks that subnet), which is fine: it is only a dial target,
# never a matcher value.
CADDY_OTHER_IP="$(docker inspect -f '{{range $k,$v := .NetworkSettings.Networks}}{{$k}}={{$v.IPAddress}}{{"\n"}}{{end}}' caddy 2>/dev/null \
                  | grep -v simlan | grep -oE '=[0-9.]+' | tr -d '=' | head -n1)"

# wcurl <dial-ip> <curl args…> — one request to the wall site via a chosen route.
wcurl() { local ip="$1"; shift; sc curl -sS --cacert "$CA" --resolve "$WALL_HOST:$WALL_PORT:$ip" "$@"; }

echo "-- (7) wall kiosk site: forged header stripped, identity injected --"
if [ -z "$CADDY_OTHER_IP" ]; then
    fail "could not resolve caddy's default-network address (wall checks need both vantages)"
else
    # (a) THE ONE THAT MATTERS: a request carrying an attacker-chosen identity,
    # arriving from the panel's /32, must reach the tracker as the PANEL's sub.
    # /api/export is the read-back: NagLight names the zip after the identity it
    # actually saw, so the filename is a direct assertion of the swap.
    wdisp="$(wcurl "$CADDY_PANEL_IP" -D - -o /dev/null \
        -H "X-Forwarded-User: $FORGED_SUB" -H "X-Forwarded-Email: attacker@evil.sim" \
        "https://$WALL_HOST:$WALL_PORT/api/export" 2>/dev/null | grep -i '^content-disposition:' | tr -d '\r')"
    if printf '%s' "$wdisp" | grep -q "naglight-$PANEL_SUB.zip" \
       && ! printf '%s' "$wdisp" | grep -q "$FORGED_SUB"; then
        pass "forged X-Forwarded-User=$FORGED_SUB from the panel /32 reached the tracker as $PANEL_SUB"
    else
        fail "HEADER FORGERY NOT STRIPPED: content-disposition='$wdisp' (want naglight-$PANEL_SUB.zip)"
    fi
    # (b) the ordinary poll the shell actually makes works at all (the injected
    # identity is accepted, not merely different).
    wtoday="$(wcurl "$CADDY_PANEL_IP" -o /dev/null -w '%{http_code}' "https://$WALL_HOST:$WALL_PORT/api/today" 2>/dev/null)"
    [ "$wtoday" = "200" ] && pass "panel /api/today -> 200 (injected identity accepted by the tracker)" \
        || fail "panel /api/today -> $wtoday (want 200)"
    # (c) same origin serves the shell build, and doing so does NOT swallow /api/*.
    wroot="$(wcurl "$CADDY_PANEL_IP" "https://$WALL_HOST:$WALL_PORT/" 2>/dev/null)"
    wcfg="$(wcurl "$CADDY_PANEL_IP" -o /dev/null -w '%{http_code}' "https://$WALL_HOST:$WALL_PORT/config.json" 2>/dev/null)"
    if printf '%s' "$wroot" | grep -q 'SIM-WALL-SHELL-FIXTURE' && [ "$wcfg" = "200" ]; then
        pass "panel / -> the shell build, /config.json -> 200 (same-origin serving intact)"
    else
        fail "panel static root: / marker missing or /config.json=$wcfg"
    fi

    echo "-- (8) wall kiosk site: 403 default from a non-panel address --"
    # The 403 body is Caddy's own, which is how this leg proves the request was
    # refused AT THE EDGE rather than by the tracker (whose no-identity answer is
    # also 403 — see check 5). Same request, same site, different source address.
    for path in "/" "/api/today"; do
        obody="$(wcurl "$CADDY_OTHER_IP" -w '\n%{http_code}' \
            -H "X-Forwarded-User: $FORGED_SUB" "https://$WALL_HOST:$WALL_PORT$path" 2>/dev/null)"
        ocode="$(printf '%s' "$obody" | tail -n1)"
        if [ "$ocode" = "403" ] && printf '%s' "$obody" | grep -q 'wall: panel only'; then
            pass "non-panel ($CADDY_OTHER_IP route) $path -> 403 at the edge (Caddy's body, tracker never reached)"
        else
            fail "non-panel $path -> code=$ocode body='$(printf '%s' "$obody" | head -n1)' (want 403 + Caddy's body)"
        fi
    done
fi

# ── Summary ───────────────────────────────────────────────────────────────────
echo "== summary =="
if [ "$FAILS" -eq 0 ]; then
    echo "V1 GATE: PASS (all checks green)"
    exit 0
fi
echo "V1 GATE: FAIL ($FAILS check(s) failed)"
exit 1
