# AWOW AK41 always-on core — deploy stack

Sure's dormant household-finance profile and source audit are documented in
[sure/README.md](sure/README.md). A box runs ONE finance service, chosen by
`FINANCE_SERVICE` in `.env`: `none`, `sure` (the template default) or `actual`
(Actual Budget), SR-099 and §2 "One finance service" below.

Zero-manual-config, always-on box image for the **AWOW AK41** (Celeron J4125,
8 GB, x86). Flash a USB → boot the hub → the whole stack comes up on its own.
Migrated from `life-tracker/deploy/` (WI-10.1); NagLight is now the source of the
tracker image.

Services (all health-checked, all `restart: unless-stopped`):

- **Technitium DNS** — split-horizon LAN DNS + recursion + ad-blocklists; its
  HTTP API is the health/config surface.
- **Caddy** — reverse proxy + automatic TLS (valid on the LAN via split-horizon).
  Every management UI sits under `*.admin.<domain>` behind **one admin login**
  (`admin-auth`, below); every site but the tracker and the game relay is
  LAN + tunnel only (`@lan` gate, 403 default). See §8.
- **admin-auth** — the admin portal's login: a second oauth2-proxy in password
  mode, in front of Homepage, Uptime-Kuma, Dozzle and the Technitium console.
  Its cookie is scoped to `.admin.<domain>`, so the tracker never sees it.
- **oauth2-proxy** — Google sign-in in front of the tracker subdomain (D1/D2);
  forwards verified identity headers to the tracker container.
- **tracker** — the **NagLight** web container (`naglight:local`), multi-user via
  trusted headers (D3).
- **ddns** — RETIRED 2026-10-15 (the hub publishes no public record; a
  `*.<domain>` wildcard at Cloudflare is a defect, verify-hub TC-H-I01). It
  was qmcgaw/ddns-updater, keeping the apex + wildcard A records pointed at the
  home IP every `DDNS_PERIOD`. It replaced the legacy DDNS-Cloudflare-PowerShell
  scripts on Mini-serv (WI-9 Q4). Needs a NEW scoped Cloudflare token — the
  old share token is rotation-flagged (see `.env.example`).
- **Uptime-Kuma · Dozzle · Homepage** — the admin portal's tools,
  loopback-published and reached through Caddy (WI-10.11, ADMIN_PORTAL_PLAN);
  see §8. **(ntfy)** — optional self-hosted push, a household app at
  `ntfy.<domain>`.
- **Finance-Auditor** — the daily finance audit pipeline (SR-014/IF-004):
  reads Sure (`FINANCE_DATA_SOURCE=sure`), runs the audit rules, posts a de-identified
  status to the tracker. **Profile-gated** (`finance-auditor` in
  `COMPOSE_PROFILES`) until it passes its own G-Release/G-Final, then promoted
  to core. Image from the private sibling repo via the resolver. Its image
  takes an `ACTUAL_API_VERSION` build argument pinned to `ACTUAL_IMAGE_TAG`,
  the same tag the Actual server runs at, so it can read Actual when that is
  the chosen finance service (`FINANCE_DATA_SOURCE=actual`).
  Its snapshots volume is raw finance data: LOCAL backup only, **never**
  `OFFSITE_SETS`.
- **Tier-2 opt-in catalog (SR-012)** — Immich / PhotoPrism, Jellyfin, Navidrome,
  Audiobookshelf, Vaultwarden, Home Assistant + Mosquitto, Syncthing,
  FreshRSS / Mealie / Homepage, diun — all behind compose **profiles**, OFF by
  default; see §9. **What `COMPOSE_PROFILES` enables IS baked** into the ISO
  payload (corrected 2026-08-07) — the boundary is the profile switch, not the
  bake.

This directory is the **image pipeline**. It is self-contained and committed with
placeholders only — no secrets. Copy `.env.example` → `.env` and fill it in;
`.env`, the Technitium API token, and the first-boot marker are gitignored.

---

## What's in here

```
stack/
  docker-compose.yml          the services, health-checked, restart:unless-stopped
  .env.example                every knob (domains, LAN IP, tokens, data-repo remote, image tags)
  caddy/Caddyfile             reverse proxy; oauth2-proxy for tracker, the admin login for *.admin.<domain>
  caddy/fail2ban/             the jail that bans repeated wrong admin passwords (DOCKER-USER)
  oauth2-proxy/
    authenticated-emails.txt.example   allow-list template (real file gitignored)
  admin-auth/
    templates/sign_in.html    the admin sign-in page (password form, no dead provider button)
    htpasswd.example          credential template; the real htpasswd is written by firstboot, gitignored
  homepage/                   the admin landing page's config, mounted read-only (every file required)
  dns-console/                the tcp/5380 fence that keeps Technitium's console to loopback + Caddy
  cockpit/                    cockpit.socket drop-in: Cockpit on 127.0.0.1 only
  mosquitto/
    mosquitto.conf              MQTT broker config (tier-2 homeassistant/mosquitto profiles, §9)
  tracker/
    tracker-defs-guard.sh     LIVE lane: deleted-definitions alarm (IF-036; firstboot installs it + its timer)
    frame-freshness.sh        LIVE lane: picture-frame video freshness (IF-035; firstboot installs it + its timer)
    Dockerfile.deprecated     REFERENCE ONLY — NagLight owns the canonical build (WI-10.4)
    entrypoint.sh.deprecated  REFERENCE ONLY
    README.md                 the two lanes, why the .deprecated files stay, the local build step
  provision/
    provision-technitium.sh   ZERO-TOUCH DNS: token + zone + split-horizon records + forwarders + blocklists (idempotent)
    healthcheck.sh            one-shot PASS/FAIL box check (Technitium API, dig, tracker)
  autoinstall/
    user-data                 Ubuntu autoinstall: partition, user, docker, drop stack, first-boot unit
    meta-data                 NoCloud datasource companion
    homehub-firstboot.service    systemd oneshot that runs the bring-up once
    firstboot.sh              compose up + provisioning + point host resolver at local DNS
    powertune.{service,sh}    per-boot low-power auto-tune (powertop) + USB-storage guard
    wall/                     IMAGE TARGET 2 — the office wall panel (§10)
      user-data / meta-data     graphical autoinstall: cage kiosk, Wi-Fi, no Docker
      wall.env.example          the panel's knobs (seeded to /etc/wall-panel/wall.env)
      wall-firstboot.{service,sh}  hardware-quirk fixes, netplan, sleep timers, autologin
      wall-wakeprep.{service,sh}   per-boot USB wake OFF (does not persist)
      wall-sleep.sh + wall-{sleep,wake}.service   the D-W4 nightly window
      wall-kiosk.sh             cage + the shell app, with a visible failure screen
      netplan-wifi.yaml.template   rendered to /etc/netplan/60-wall-wifi.yaml (0600)
      WALL-BURN-IN.md           what only the real panel can settle — read before drilling
  wall-shell/                 document root the kiosk site serves (the shell build; IF-005)
```

> **Low-power units (per boot).** `user-data`'s `late-commands` also install two
> oneshots that re-apply non-persistent power tuning on every boot: `powertune`
> (powertop auto-tune, above) and — for the backup drive(s) — `backup-standby`
> (a conservative `hdparm -S` spin-down default; the unit + script live under
> [`stack/backup/`](backup/), WI-10.10 drive power). The package list adds
> `hdparm`, which is **not** guaranteed on Ubuntu Server. `backup-standby` is a
> clean no-op until `BACKUP_DRIVE_DEVICES` is set in the backup config.

---

## 1. Build the NagLight image (local, Q10.2)

There is no registry yet, so every host builds the tracker image locally from a
sibling NagLight checkout:

```sh
bash ../scripts/ensure-local-images.sh --rebuild --only naglight
# builds ../../NagLight; set SIBLING_ROOT=<dir holding NagLight> for another layout
```

That labels the image `homehub.source.revision=<commit>[+dirty]` and reads the
label back, so `vmtest/export-images.sh` can tell a current build from a stale
one. Do not build it with a plain `docker build`: that image carries no stamp
(the tracker deployed on 2026-11-09 was built that way). The `build:` fallback
in `docker-compose.yml` stamps nothing either.

**Dev boxes: use the resolver instead.** NagLight (and later Finance-Auditor)
are private repos, so `scripts/ensure-local-images.sh` resolves each
locally-built image permissively — already present → sibling-checkout build →
a declared public image (`TRACKER_PUBLIC_IMAGE` in `.env`, empty until the app
repo publishes) — and fails loudly naming all three fixes otherwise.
`sim/run-sim.sh` calls it automatically; compose and export-images.sh keep
consuming the same `naglight:local` ref regardless of which path supplied it.

### Image delivery to the hub — Q10.9 B+ (ALL-IMAGES, baked into the ISO)

The hub does **not** pull any image from a registry at first boot. Per the Owner's
locked **Q10.9 B+** decision, EVERY stack image — the locally-built
`naglight:local` **and** every public image (technitium, caddy, oauth2-proxy,
uptime-kuma, dozzle, ntfy) — is `docker save`d into the ISO deploy
payload and `docker load`ed at first boot. So a freshly-imaged box comes up "from
infancy": **zero registry/internet dependency for container images**, versions
pinned (in `.env.example`, see the "Image tags" block) to exactly what the
homehub-sim validated. What boots == what was validated; no drift from moving
`latest` tags.

Mechanism (see `../vmtest/`):

```
vmtest/export-images.sh   ->  docker save each pinned image -> deploy-payload/images/*.tar
autoinstall late-commands ->  copy deploy-payload/ -> /opt/homehub/ (images and all)
autoinstall/firstboot.sh  ->  docker load /opt/homehub/images/*.tar  BEFORE  compose up
```

The full pin set + registry digests are recorded in `../docs/status.md`. Bump a
pin only deliberately, then re-run `export-images.sh` and rebuild the ISO.

**GHCR stays additive-later** (Q10.9 option A): if day-2 update pain ever
appears, a private registry can be layered on for `compose pull && up -d` over
SSH — it does not replace the baked payload, which remains the first-boot path.
`firstboot.sh` also **degrades gracefully**: if a seed is built without the image
payload, it logs loudly and falls back to pulling public images at compose up
(and `naglight:local` must then be staged some other way).

## 2. Prepare `.env`

```sh
cp .env.example .env
$EDITOR .env
```

Fill in at minimum:

| Key | What |
|---|---|
| `DOMAIN` | your public apex (e.g. `example.tld`) |
| `LAN_IP` | the hub's LAN IP — **give it a DHCP reservation** at this address |
| `ACME_EMAIL` | email for Let's Encrypt |
| `ADMIN_AUTH_USER` / `ADMIN_AUTH_HASH` | the admin sign-in; the hash is `docker run --rm caddy:2-alpine caddy hash-password --plaintext 'yourpass'` (double every `$` in `.env`) |
| `ADMIN_AUTH_COOKIE_SECRET` | `openssl rand -base64 32 \| tr -- '+/' '-_'` — a different value from the tracker's |
| `TECHNITIUM_ADMIN_PASSWORD` | strong password (set on Technitium's first start) |
| `OAUTH2_PROXY_CLIENT_ID` / `_SECRET` | from your Google OAuth client (**Owner manual step**, below) |
| `OAUTH2_PROXY_COOKIE_SECRET` | `openssl rand -base64 32 \| tr -- '+/' '-_'` |
| `OAUTH2_PROXY_ALLOWED_EMAILS` | comma-separated Google accounts permitted into the tracker |
| `TRACKER_DATA_REMOTE` | git remote of your private **data** repo (single-user); blank for multi-user |
| `CLOUDFLARE_ZONE_ID` / `CLOUDFLARE_API_TOKEN` | Caddy's dns-01 certificate challenge (the `ddns` service that also read it was retired 2026-10-15) — a **new** scoped token (Zone→DNS→Edit, this zone only); never reuse the old plaintext token that sat on the legacy Windows box's setup share |
| `BACKUP_DRIVE_DEVICES` / `BACKUP_DRIVE_STANDBY` | backup-drive spin-down (WI-10.10) — space-separated `/dev/disk/by-id/...` paths (never `sdX`, it renumbers); empty = no-op |

> **This table lists the knobs that need YOUR values filled in.** For the full
> set including ones with sensible defaults, read `.env.example` top to bottom
> — it's the source of truth and every entry is commented. Mind its **QUOTING
> RULE** header (values with spaces must be double-quoted — the file is both a
> compose env-file and shell-sourced by firstboot/provisioning). Tier-2 opt-in
> knobs (`COMPOSE_PROFILES`, `MEDIA_ROOT`, `EXTRA_SUBDOMAINS`, per-service
> pins/ports/passwords) live in the same file — see §9.

> **Giving someone else tracker access, or taking it away.** The tracker is
> multi-user (per-user data keyed by Google `sub`), so access is only the
> allow-list:
>
> - **Grant:** append the address to `stack/oauth2-proxy/authenticated-emails.txt`.
>   oauth2-proxy watches that file, so no restart is needed. Add it to
>   `OAUTH2_PROXY_ALLOWED_EMAILS` as well, or a reimage drops it — the file is
>   materialized from that key at first boot.
> - **Edit the file in place** (`cat new > file`). It is a single-file bind mount,
>   so replacing the inode leaves the container reading the old one.
> - **Revoke:** the allow-list is checked at sign-in, not per request, and the
>   cookie lasts 168 h with refresh disabled. Removing an address does not end a
>   session already issued; rotating `OAUTH2_PROXY_COOKIE_SECRET` does, and signs
>   everyone out.

**For the Owner's box these are materialized, not hand-filled.** The
secret-handoff design is `SECRET_HANDOFF.md` in the private HomeHub repo
(**ratified 2026-07-25**, implemented 2026-07-29). It extends the Owner's DPAPI
credential pattern: HomeHub `scripts/deploy/Materialize-Deploy.ps1` walks this
repo's `*.example` templates and writes the filled file. Path-shaped values
(`MEDIA_ROOT`, the backup source/target table) come from HomeHub
`scripts/deploy/storage-map.md`, which is the pathing SSOT. Without that
tooling, hand-fill `.env` from `.env.example`.

**The host services do not read `.env` whole (SR-198, WI-188).** `homehub-ai-cli`,
`homehub-ai-usage`, `homehub-devpc-wake`, `homehub-sleep` and `homehub-weight`
each load `/etc/homehub-env/<unit>.env`, which `stack/unit-env/render-unit-env.py`
copies from `.env` for the keys listed in `<unit>.env-keys` beside the unit. The
setup scripts, firstboot and `homehub-unit-env.path` (on a change to `.env`)
render them; a running service still picks up a change at its next start. **A new
knob for one of these services goes into its `.env-keys` too**, or the service
never sees it; `tests/test_unit_env.py` fails when a key the program reads is
missing from its list.

### OWNER MANUAL STEP — Google OAuth client (required for the tracker)

The tracker subdomain is gated by Google sign-in. Before first bring-up, create
the OAuth client (needs the Owner's Google account — an agent cannot):

1. console.cloud.google.com → **APIs & Services → Credentials**.
2. Configure the **OAuth consent screen** (External). While unverified, add each
   allowed Google account as a **Test user** (or publish the app). Scopes:
   `openid`, `email`, `profile` (the slacker-tracker pattern the Owner trusts uses
   `email profile`).
3. **Create Credentials → OAuth client ID → Web application**.
4. Register **Authorized redirect URI** exactly:
   `https://tracker.<your-domain>/oauth2/callback`
   (e.g. `https://tracker.example.tld/oauth2/callback`). No JavaScript origin
   needed — this is a server-side flow.
5. Paste the Client ID + secret into `.env`.

### One finance service: none, Sure or Actual Budget (SR-099)

The Owner, 2026-12-03: "the configuration should typically be for a single
finance service (None, Sure, or Actual Budget)". `FINANCE_SERVICE` in `.env`
says which, and `stack/provision/finance-service.sh` is its one reader:

| `FINANCE_SERVICE` | Runs | Set with it |
|---|---|---|
| `sure` (template default) | Sure, through `homehub-sure.service` (SR-100) | `SURE_ENABLED=true`, `FINANCE_DATA_SOURCE=sure` |
| `actual` | Actual Budget at `actual.admin.<domain>` | `SURE_ENABLED=false`, `FINANCE_DATA_SOURCE=actual`, `FINANCE_ACTUAL_PASSWORD` |
| `none` | neither; Finance-Auditor is left out | `SURE_ENABLED=false` |

- **Anything else is refused**, and so is a value that disagrees with
  `SURE_ENABLED`: firstboot logs why and changes neither service, and the image
  bake (`vmtest/export-images.sh`) refuses to build.
- **A `.env` without the knob** (one written before it) behaves as before:
  `SURE_ENABLED` decides Sure, and Actual does not run.
- **Do not put `actual` in `COMPOSE_PROFILES`.** The knob owns that profile;
  firstboot adds it for `actual` and removes it otherwise.
- **Switching away from Actual stops it and keeps its data.** Its ledger volume
  (`<project>_actual_data`, i.e. `stack_actual_data`: budget files, the server
  password and the bank credential) is declared `external`, so no compose
  command, `down -v` included, can delete it, and a switch back finds it.
  Deleting it is a deliberate `docker volume rm` on the Owner's word.
- **For `actual` only:** firstboot creates that volume if it is missing,
  `provision-actual.sh` sets the server password on a fresh server, the health
  check requires the container healthy, `provision-technitium.sh` adds the
  `actual.admin` record (it also needs `actual.admin` in HomeHub's
  `EXTRA_SUBDOMAINS` list if your config builds that list), and
  `restore-volumes.sh` restores its set. Under any other choice the Caddy site
  and the Homepage tile stay but nothing answers behind them.

---

## 3. Build the USB (autoinstall)

The hub installs **Ubuntu Server 24.04 LTS** unattended, then first-boot brings
the stack up.

1. **Download** the Ubuntu Server 24.04 LTS live ISO from ubuntu.com.
2. **Write the ISO to USB** (`dd`, Rufus, or balenaEtcher). This is USB #1.
3. **Attach the autoinstall + payload.** The installer looks for a NoCloud
   datasource:
   - **Second USB (simplest):** label a second stick `CIDATA`; put
     `autoinstall/user-data` and `autoinstall/meta-data` at its root. Copy the
     whole repo to `deploy-payload/` on that stick, **plus the baked image tars
     to `deploy-payload/images/`** (Q10.9 B+ — run `vmtest/export-images.sh`
     first). The autoinstall `late-commands` copy `deploy-payload/` into
     `/opt/homehub`, so the stack lands at `/opt/homehub/stack` and the
     images at `/opt/homehub/images` where first-boot `docker load`s them.
   - **One USB (remaster):** unpack the ISO, add `/nocloud/` with
     `user-data` + `meta-data`, add kernel arg
     `autoinstall ds=nocloud;s=/cdrom/nocloud/`, add `/deploy-payload/` (repo +
     `images/` tars), repack with `xorriso`. `vmtest/build-repacked-iso.sh`
     automates exactly this.

   > Before writing, **replace the placeholders** in `user-data`: the SHA-512
   > password hash and, ideally, an SSH key (then set `allow-pw: false`). Do
   > **not** commit a filled-in `user-data`.

   > **The stick carries your secrets in PLAINTEXT** (the filled `.env`, the
   > password hash). After a successful install, either **wipe it properly**
   > (`diskpart clean all` / `dd if=/dev/zero` — a quick format does NOT scrub
   > data) or lock it away as the reimage medium — a reimage re-seeds `.env`
   > from this stick, so keeping one is useful, but treat it like the secrets
   > it holds. The reimage-ladder Option D ("USB left in the box") inherits
   > this trade-off. On-box protection today is SSH-key-only + LAN-only
   > management; the DISK IS NOT ENCRYPTED — see OI-10 (docs/status.md) for
   > the LUKS+TPM decision.

4. **Boot the hub from USB #1.** It partitions, installs Ubuntu + Docker
   unattended, copies the repo, seeds `.env`, enables `homehub-firstboot.service`,
   and reboots.
5. **First real boot** runs `firstboot.sh`: materialize the oauth2-proxy
   allow-list, `docker compose up -d`, wait for Technitium, run
   `provision-technitium.sh`, and point the host resolver at local DNS.

### Manual bring-up (a box that already runs Docker)

```sh
bash ../scripts/ensure-local-images.sh --rebuild --only naglight   # stamped; see section 1
cp .env.example .env && $EDITOR .env
docker compose up -d
bash provision/provision-technitium.sh --env .env
bash provision/healthcheck.sh --env .env
```

---

## 4. What happens automatically (Technitium provisioning)

`provision-technitium.sh` drives the Technitium HTTP API and is **idempotent**:

1. **Auth + token.** Logs in with `TECHNITIUM_ADMIN_PASSWORD`, mints a
   non-expiring API token → `provision/.token` (gitignored).
2. **Local zone + split-horizon records** for `$DOMAIN`: `tracker`,
   `dns`, apex, and (if `MAIN_BOX_IP` set) `map` → `$LAN_IP`. Delete-then-add, so
   re-runs don't duplicate.
3. **Forwarders** (Quad9 DoH by default).
4. **Blocklists** enabled + refreshed.

> **Point the LAN's DHCP DNS server at this box** so devices use Technitium —
> otherwise split-horizon never engages.

---

## 5. Verify from another machine

```sh
dig @<HOMEHUB_LAN_IP> tracker.<domain> +short          # expect the hub's LAN IP
# Technitium's API is fenced to loopback + Caddy (stack/dns-console/), so ask it ON the box:
ssh hub@<HOMEHUB_LAN_IP> 'curl -s "http://127.0.0.1:5380/api/dashboard/stats/get?token=<TOKEN>" | head'
bash provision/healthcheck.sh --env .env            # all-in-one from the box
```

---

## 6. Burn-in checklist ("prove the hub is stable")

"Unused ≠ reliable." Before depending on this box, burn it in **under load** for
a day or two, then pick the secondary DNS. Track:

- [ ] **48h uptime** with the full stack up — `uptime`, `docker compose ps` all
      `healthy`, no container restarts (`docker inspect -f '{{.RestartCount}}'`).
- [ ] **DNS under load** — hammer the resolver (`dnsperf`/a loop of `dig`) while
      watching CPU/temp; verify no SERVFAILs and split-horizon records stay
      correct. J4125 idles ~8 W; confirm it stays cool under sustained queries.
- [ ] **Thermals / throttling** — `sensors` or `/sys/class/thermal` over the
      burn-in; the fanless-ish AK41 must not thermal-throttle serving DNS+proxy.
- [ ] **Storage health** — it's eMMC/SSD; check `smartctl`/`dmesg` for I/O errors.
- [ ] **Reboot resilience** — power-cycle; confirm all services return
      automatically (restart:unless-stopped) and DNS resolves within ~1 min.
- [ ] **TLS on LAN** — from a LAN device using the box as DNS, open
      `https://tracker.<domain>` with **no cert warning**.
- [ ] **OAuth round-trip** — sign in at `https://tracker.<domain>` with an
      allowed Google account (success) and a non-allowed one (rejected).
- [ ] **Then pick the secondary/failover DNS** so a hub outage degrades
      gracefully instead of killing LAN name resolution.

---

## 7. Rollback

- **Config only:** edit `.env`, then `docker compose up -d` (or re-run
  `firstboot.sh`) — provisioning is idempotent, so it re-converges DNS.
- **A bad image tag:** pin the previous `*_IMAGE_TAG` in `.env` and
  `docker compose up -d <service>`.
- **Whole box:** the image pipeline is the recovery path — **re-flash the USB**
  and boot; data lives in named Docker volumes and, for the tracker, in the
  **remote data repo** (`TRACKER_DATA_REMOTE`). Back up the Docker volumes
  (`technitium_config`, `caddy_data`) — the backup service does
  this once the `volume:` lines in `backup.env` are uncommented (SR-013,
  [backup/README.md](backup/README.md)). The
  LAN reimage ladder (do it without visiting the box) is in
  [../REMOTE_MANAGEMENT.md](../REMOTE_MANAGEMENT.md) (WI-10.12).
- **Fall back:** keep any previous DNS/proxy setup untouched until this box
  passes burn-in.

---

## 8. The admin portal — management UIs behind one login (WI-10.11, ADMIN_PORTAL_PLAN)

**The rule (P1, 2026-09-25):** a browser-only management UI publishes on
`127.0.0.1` only and is reached through a Caddy site under `*.admin.<domain>`,
behind **one** admin login. Every admin site is `@lan`-gated with a 403 default
(P2) — that gate, not the router, keeps them off the internet. It replaced the
old rule ("bind `LAN_IP`, do not add Caddy sites"), whose raw LAN ports were the
weaker door: Dozzle's had no login at all.

| Site | What | Its own login behind the admin one? |
|---|---|---|
| `https://admin.<domain>` | the sign-in page, then **Homepage** (profile `homepage`) with a status dot per tool | no — the admin login is its only credential |
| `https://kuma.admin.<domain>` | Uptime-Kuma | yes (D-A2) |
| `https://logs.admin.<domain>` | Dozzle — live container logs | **no** — the admin login is its only credential |
| `https://dns.admin.<domain>` | Technitium's console | yes |

- **One sign-in covers them all.** The cookie (`__Secure-homehub_admin`, 168h)
  is scoped to `.admin.<domain>`, so the tracker and the game relay never
  receive it. A wrong password is a 401 in Caddy's access log, which the
  `caddy-guarded` fail2ban jail bans on.
- **The old name** `dns.<domain>` redirects to the new one for one release,
  then goes. (The old `actual.<domain>` redirect went on 2026-12-01.) A
  browser that cached a basic_auth credential for the old name keeps
  replaying it; close those tabs.
- **Kuma's push path** (`GET /api/push/<token>`) is the one route in the admin
  zone that needs no sign-in: the wall panel's heartbeat cannot sign in. Make
  the push token 32 characters when you create the monitor, and build Kuma's
  monitors against **container names**, not the LAN IP.
- **Every name needs its label in `EXTRA_SUBDOMAINS`** (`admin kuma.admin
  logs.admin dns.admin`), or split-horizon has no record for it.

### When Caddy is the thing that is broken: the SSH fallback

Each tool is published on the hub's loopback, so an SSH tunnel reaches it with
Caddy down. From the laptop (see REMOTE_MANAGEMENT.md for the key):

| Service | Command | Then open |
|---|---|---|
| Dozzle | `ssh -L 8081:127.0.0.1:8081 hub@homehub` | `http://localhost:8081` |
| Uptime-Kuma | `ssh -L 3001:127.0.0.1:3001 hub@homehub` | `http://localhost:3001` |
| Technitium | `ssh -L 5380:127.0.0.1:5380 hub@homehub` | `http://localhost:5380` |
| Homepage | `ssh -L 3002:127.0.0.1:3002 hub@homehub` | `http://localhost:3002` |
| Cockpit | `ssh -L 9090:127.0.0.1:9090 hub@homehub` | `https://localhost:9090` |

Ports follow `DOZZLE_PORT`, `UPTIMEKUMA_PORT` and `HOMEPAGE_PORT`
in `.env`. Technitium's console answers on every interface (it is
host-networked), so `stack/dns-console/` fences tcp/5380 to loopback and the
pinned `admin` network — one REJECT per address family, above Tailscale's
`ts-input` jump, re-asserted after every tailscaled start and every ~2 min, with
an ntfy alert on drift. A failed fence does **not** stop Technitium (D-A5): it
is the household resolver.

A tailnet client reaches every published port with its **own** address, so
Caddy's `@lan` gate admits it: `stack/tailscale/tailnet-keep-source.sh` keeps one
mangle rule that stops tailscaled masquerading tailnet traffic into the docker
bridges (SR-175; knob `TAILSCALE_KEEP_SOURCE_TO_DOCKER`, default true; IPv4 only).
Its unit is installed by `setup-tailscale.sh`, and `--check-only` reports it.

### Healthchecks

Each tool's healthcheck has been **run against its pinned image** (2026-08-01).
Do not "simplify" the Uptime-Kuma or Dozzle probes back into a
`wget`/`CMD-SHELL` one-liner: kuma ships no `wget` and Dozzle is distroless (no
shell at all), which is exactly why both sat permanently red until 2026-08-01.
Each now runs the probe binary its own image provides — see `docs/status.md`,
entry "2026-08-01". The WI-10.14 lesson generalises: check what a probe tool
actually exists in the image before writing a healthcheck. `admin-auth` has no
container healthcheck for the same reason as `oauth2-proxy` (distroless); if it
is down, every gated site answers 502 — it fails closed.

### ntfy and the household apps

ntfy is optional and profile-gated (`ntfy` in `COMPOSE_PROFILES`). It is a
household app, not an admin tool: like Immich, Jellyfin and Navidrome it gets a
site **outside** the admin namespace with **no admin login** — their phone and
TV apps cannot do a web sign-in (§9, Phase B).

---

## 9. Opt-in tier-2 catalog (SR-012)

A second tier of self-hosted services rides in the same compose file behind
**profiles** (the ntfy pattern) — **everything OFF by default**. The core stack,
its validation, and the baked ISO payload are untouched until a profile is
explicitly enabled.

| Profile | Service | Access (default) | Purpose |
|---|---|---|---|
| `immich` (+`immich-ml`) | Immich (+DB+Redis) | `https://photos.<domain>`; `http://<LAN_IP>:2283` until `IMMICH_BIND_IP=127.0.0.1` | photo backup, Google-Photos-style; ML is a separate heavy profile — leave off on the J4125, or cap it with `IMMICH_ML_MEM_LIMIT`. Reads a photo tree **read-only** at `/external/library` (`IMMICH_EXTERNAL_LIBRARY_DIR`, default `${MEDIA_ROOT}/photos`): register that path as an External Library in Immich's UI; names from MWG face-region sidecars arrive when Administration → Settings → Metadata → import faces is on, for sidecars present when a photo is first imported; a sidecar added or changed later needs Immich's "refresh metadata" job (a rescan only compares the photo's modification time) |
| `photoprism` | PhotoPrism (+MariaDB) | `http://<LAN_IP>:2342` | photo library indexed in place (run at most ONE photo stack) |
| `jellyfin` | Jellyfin | `https://jellyfin.<domain>`; `http://<LAN_IP>:8096` until `JELLYFIN_BIND_IP=127.0.0.1` | movies/TV; library path via `JELLYFIN_LIBRARY_DIR`; QSV `/dev/dri` wired up by firstboot when an iGPU is present |
| `navidrome` | Navidrome | `https://music.<domain>`; `http://<LAN_IP>:4533` until `NAVIDROME_BIND_IP=127.0.0.1` | music, Subsonic API |
| `ntfy` | ntfy | `https://ntfy.<domain>`; `http://<LAN_IP>:8090` until `NTFY_BIND_IP=127.0.0.1` | self-hosted push; also where host-side alerts go (`HOMEHUB_ALERT_TOPIC`, through [`monitoring/homehub-alert.sh`](monitoring/README.md)) |
| `audiobookshelf` | Audiobookshelf | `http://<LAN_IP>:13378` | podcasts + audiobooks |
| `vaultwarden` | Vaultwarden | **Caddy site only** (HTTPS required) | Bitwarden-compatible passwords |
| `homeassistant` | Home Assistant | `http://<LAN_IP>:8123` (host net) | home automation (container flavor — no add-on store) |
| `mosquitto` | Mosquitto | `<LAN_IP>:1883` | MQTT bus for HA; config in `mosquitto/mosquitto.conf` |
| `syncthing` | Syncthing | `http://<LAN_IP>:8384` | p2p file sync — feeds `MEDIA_ROOT` from phones/PCs |
| `freshrss` / `mealie` | FreshRSS / Mealie | LAN ports in `.env` | RSS · recipes |
| `homepage` | Homepage | `https://admin.<domain>` (§8) | the admin portal's landing page |
| `diun` | diun | logs / ntfy topic | update **notifier** for the pinned images (never auto-updates) |

### The one service that is NOT in this table: the crossplay relay

`gunmaster3-relay` is a compose service with `profiles: ["gunmaster3"]`, and it
is deliberately absent from the catalog above because **its profile is not an
enable switch.** Since 2026-08-29 (HomeHub's `CROSSPLAY_HANDOFF.md` §7):

- the enable knob is **`GAME_RELAY_ENABLED=true`** in `.env`, the same
  convention as `REMOTE_UI_ENABLED`;
- the container carries `restart: "no"`, so **Docker never starts it**;
- `homehub-gunmaster3-relay.service` is the only thing that ever passes
  `--profile gunmaster3`, and it `Requires=homehub-game-isolation.service` — the
  host firewall REJECT that makes the relay's isolation claim true. No fence, no
  relay, enforced by systemd rather than by shell branching in firstboot;
- the `profiles:` entry now exists solely to keep the relay **out of**
  firstboot's bulk `docker compose up -d`.

**Putting `gunmaster3` into `COMPOSE_PROFILES` is a defect**, not an alternative
spelling: it would let that bulk `up -d` start a public, unauthenticated service
outside the unit that fences it. `verify-hub.sh` (TC-H-T07),
`scripts/ensure-local-images.sh` and `vmtest/export-images.sh` each refuse it.

### Where everything is configured (the pre-build chain)

All configuration happens in **this directory before the USB/ISO is built**, in
four places — then the build scripts carry it onto the box:

1. **`stack/.env`** (copy of `.env.example`) — THE knob file: secrets, ports,
   pins, `MEDIA_ROOT`, and the enable switch **`COMPOSE_PROFILES`**. Compose
   reads `COMPOSE_PROFILES` from `.env`, so firstboot's plain
   `docker compose up -d` brings enabled profiles up at first boot.
2. **`stack/caddy/Caddyfile`** — add a site for that service in the gated
   shape of the household-app sites (`photos.`, `jellyfin.`, `music.`,
   `ntfy.`: `acme_cloudflare`, `@lan`, 403 default). Do not uncomment a stub
   as it stands — the stubs predate the `@lan` gate. Each app carries its own
   login; never put one behind the admin login, which its clients cannot do.
3. **`stack/.env` → `EXTRA_SUBDOMAINS`** — one label per site;
   provisioning adds the split-horizon A records.
4. **`vmtest/export-images.sh`** — bakes core+ntfy **plus every profile
   `COMPOSE_PROFILES` names in the `.env` being bundled**. Nothing extra is
   needed: enable a profile and its image is baked on the next build, or the
   build is refused because the tag cannot be resolved. `EXTRA_PROFILES="…"`
   still adds profiles the `.env` does not enable.

   > **Corrected 2026-08-07, and it mattered.** This used to bake core+ntfy and
   > nothing else, whatever the `.env` said. A hub configured with
   > `COMPOSE_PROFILES=ntfy,immich,immich-ml,jellyfin,finance-auditor` therefore
   > shipped with 9 images and needed 15, so first boot went to
   > `registry-1.docker.io` for the rest — the offline-install promise broken one
   > step past the install. Worse, `docker compose up -d` is all-or-nothing: the
   > failed pull of one **optional** image took the whole command down,
   > `homehub-firstboot.service` exited 1, and DNS, Caddy, the tracker and Actual
   > never started. Tier-2 pins are still best-effort rather than sim-validated,
   > so verify a tag when you enable its profile — but an unresolvable one is now
   > a refused build, where someone can act on it.

Then build as in §3: the USB payload carries your filled `.env` (autoinstall
seeds from `.env.example` **only if you didn't pre-fill one**), the stack lands
in `/opt/homehub/stack`, and first boot brings up core + enabled profiles.

### Enabling a service on a RUNNING box (no reflash)

> **This section is for the TIER-2 CATALOG ONLY, and it reads like it is for
> everything.** It works because a catalog service is *a compose profile plus
> an upstream image* — nothing new has to reach the disk. The moment a service
> ships FILES it is wrong: `stack/litellm/` carries two bind-mounted files the
> container cannot start without, and `stack/llm-isolation/` a script and two
> systemd units. Following the steps below for those gives you a container that
> cannot start and a fence that was never installed, with nothing saying so.
>
> **To deliver a service's files to a running hub, use
> [`scripts/deploy_stack.py`](../scripts/deploy_stack.py).** Dry run is the
> default:
>
> ```
> python scripts/deploy_stack.py --target hub@<LAN_IP>
> python scripts/deploy_stack.py --target hub@<LAN_IP> --apply --run-firstboot
> ```
>
> It also names the `.env` knobs the box is missing, which it deliberately
> cannot write for you.

```sh
ssh hub@<LAN_IP>
cd /opt/homehub/stack
$EDITOR .env                       # add the profile to COMPOSE_PROFILES (+ its REPLACE_WITH knobs)
docker compose up -d               # pulls the tier-2 image(s), starts them
```

`restart: unless-stopped` keeps them running across reboots from then on.
Disable = remove the profile from `COMPOSE_PROFILES`, then
`docker compose up -d --remove-orphans`.

### Ground rules / caveats (read before enabling)

- **RAM budget (8 GB):** core ≈ 1.5 GB. HA + Jellyfin + the small services fit;
  run at most ONE photo stack; `immich-ml` is the heavy piece — leave it off, or
  set `IMMICH_ML_MEM_LIMIT` (e.g. `2g`) so an OOM kills only that container and
  the core stack stays up. `immich` + `immich-ml` + `jellyfin` together land
  around 4–5 GB on top of the core.
- **Media storage:** `MEDIA_ROOT` must point at real always-on storage — NOT
  the WI-10.10 backup drives (streaming would defeat their spin-down policy).
- **A `MEDIA_ROOT` on a mounted drive must be mounted BEFORE compose starts.**
  Docker creates a missing bind-mount source itself, on whatever filesystem is
  there at container-start time — so a late mount shadows the directory the
  container is already writing to, and the data lands on the system disk where
  nothing can see it. `firstboot.sh` step 3b mounts the storage-map drives ahead
  of `docker compose up -d` for exactly this reason; keep that order.
- **Subdirectory casing is exact.** The documented subdirs are lowercase
  (`music/`, `photos/`, …) and both ntfs3 and ext4 are case-sensitive: pointing
  at a library whose folders are `Music`/`Movies` with a lowercase bind path
  gets you a silently-created empty directory, not an error.
- **Hardware passthrough is not in `docker-compose.yml`.** Jellyfin's Quick Sync
  needs `/dev/dri`, and a `devices:` entry for an absent node fails container
  creation — which fails the entire `docker compose up -d`, not just that
  service. `provision-compose-overrides.sh` (firstboot step 3c) generates
  `docker-compose.override.yml` with the device on boxes that have an iGPU and
  removes it on boxes that do not. Compose auto-loads that file, so a later
  manual `docker compose up -d` over SSH keeps the same behaviour.
- **`JELLYFIN_LIBRARY_DIR`** narrows what Jellyfin sees to a subtree of the media
  root (empty = the whole root). Inside the container the path is always
  `/media` — that is what you type when adding the library in Jellyfin's UI.
- **Tier-2 pins are NOT sim-validated** and carry no custom healthchecks yet
  (probe tooling per image is unverified — the WI-10.14 lesson). Verify the
  tag + behavior at enable time; the `diun` profile watches for updates after.
- **Back up what you enable:** stack volumes join the backup by adding
  `name=volume:VOL[@container]` lines to the `BACKUP_SOURCES` table
  (SR-013 — see [backup/README.md](backup/README.md) "Docker-volume sources");
  commented starter lines ship in `backup.env.example`.

## 10. The office wall panel — image target 2 (SR-016/SR-017, OI-12)

Ratified by the Owner on **2026-07-29** (the belt-and-braces "LAN port + `/32`"
variant). Two pieces land on the hub side, and a whole second image lands in
[`autoinstall/wall/`](autoinstall/wall/README.md) — read that README for the
panel itself and `WALL-BURN-IN.md` before mounting anything.

### What the hub box gains

A Caddy site, `{$WALL_HOST}:{$WALL_PORT}`, that gives a keyboard-less panel the
Owner's NagLight view **with no sign-in step**. It deliberately bypasses
oauth2-proxy — a wall panel cannot complete an interactive Google consent, so
every session expiry would otherwise leave a login screen on the office wall.

That makes it the **second** injector of the tracker's trusted identity headers,
which is why it needed ratification rather than a commit. Four guards, all
load-bearing:

| Guard | Where | If you remove it |
|---|---|---|
| The injected `X-Forwarded-User` **replaces** any client-supplied one | Caddyfile `header_up` | anyone who can reach the site is anyone they like |
| `remote_ip {$PANEL_IP}/32` — one address, not the LAN CIDR | Caddyfile matcher | guest Wi-Fi, IoT gear and an inbound-facing Minecraft server all become the Owner |
| The port is published bound to `{$LAN_IP}` **and the router never forwards it** | `docker-compose.yml` `ports:` + your router | the site is on the internet |
| `respond 403` default | Caddyfile | a miss becomes a fall-through instead of a refusal |

**Do NOT add a router forward for `WALL_PORT`.** The hostname does not resolve
off the LAN/tailnet (no public record since 2026-10-15; Technitium alone answers
it), but structural unreachability is doing real work here: it is what still
protects the site if a public record ever reappears.

Enabling it: fill `WALL_HOST`, `WALL_PORT`, `PANEL_IP`, `PANEL_USER_SUB` in
`.env`, add the host's bare label to `EXTRA_SUBDOMAINS` (so provisioning creates
the split-horizon record and the panel reaches the box directly rather than
hairpinning), give the panel a **DHCP reservation on its hardware MAC**, and
`docker compose up -d`.

### One gotcha worth knowing before you edit that block

Caddy applies request-header operations in a **fixed order — add, set, delete,
replace — regardless of the order you write them**. So the intuitive
"strip then inject" pair (`header_up -X-Forwarded-User` followed by a set of the
same field) deletes the value it just injected: the tracker sees no identity and
every panel request 403s. This was found for real in the V1 sim on the first run,
and the Caddyfile carries a DO-NOT-ADD banner so it does not come back. The strip
is not lost — `header_up <Name> <value>` is a *set*, which replaces every existing
value of that field — and the sim asserts exactly that with a forged header rather
than trusting it.

### The certificate for `{$WALL_HOST}` — verified, not assumed

**It issues normally, over the existing `:80`/`:443` listeners. The alternate port
is never involved in validation.** Checked against Caddy's docs and source
(2026-07-29) rather than hoped for:

- **Automatic HTTPS activates on the hostname, not the port.** The documented list
  of things that disable it does not include a non-standard port — only an
  `http://` prefix, listening exclusively on the HTTP port, no hostnames at all,
  manually-loaded certs, or an explicit opt-out. So Caddy manages a
  publicly-trusted cert for `{$WALL_HOST}` even though the site is served on
  `{$WALL_PORT}`.
- **ACME CAs never contact non-standard ports.** HTTP-01 is *always* validated on
  80 and TLS-ALPN-01 *always* on 443. There is therefore nothing to forward for
  `{$WALL_PORT}`, and no way for the challenge to arrive there.
- **The existing port-80 listener answers for this name even though no site block
  serves it on 80.** Caddy's ACME challenge handler runs in every HTTP server
  ahead of route matching and dispatches on the requested hostname
  process-wide — not per site block, not per port. *Honesty note: this last point
  is clear in Caddy's source but is **not stated in the documentation**, so treat
  it as verified-by-code, and confirm the cert actually issued on the real box
  (`WALL-BURN-IN.md` §7) rather than assuming.*
- **The dependency this creates:** inbound TCP/80 must stay forwarded to Caddy. If
  port 80 ever closes, renewal for this name breaks — and the symptom will look
  like a wall-panel problem. TLS-ALPN-01 on 443 is a weak backstop (it needs a
  connection policy matching this SNI). If you ever want the panel independent of
  WAN-reachable 80/443, the clean answer is a DNS-01 challenge, which needs no
  open ports at all — you already run a Cloudflare API token for DDNS.
- **One cosmetic consequence:** automatic HTTPS also creates a port-80 route for
  this name that 301s to `https://{$WALL_HOST}:{$WALL_PORT}`. From the LAN that is
  correct; from the WAN it is a redirect to a port nobody can reach, which
  advertises the port number without exposing it. Harmless, and left alone rather
  than "fixed" with an extra site block on a security-critical host.

## Local validation status (honest)

- **`docker compose config` / live bring-up:** the old "no Docker on the build
  machine" constraint was **LIFTED 2026-07-03 (WI-10.13)** — the dev PC runs
  WSL2 + Ubuntu + docker-ce (Docker Desktop deliberately not installed).
  `docker compose config` resolves the full stack (core + every tier-2 profile)
  and the whole stack **runs GREEN in the V1 sim** (`sim/run-sim.sh` +
  `sim/validate-sim.sh`) against fictional stand-ins — Dex for Google, an
  internal CA for ACME, Samba fixtures for the LAN shares. What the sim still
  **cannot** prove is the hardware-and-real-world layer: real Google consent,
  publicly-trusted ACME certs, Technitium on the host's real `:53`, drive
  spin-down physics, thermals. Those wait for the V3 VM boot and the box itself.
- **The wall panel (§10):** the kiosk site is **GREEN in the V1 sim** — the
  forged-header identity swap and the 403-for-everyone-else default are both
  asserted end to end (`validate-sim.sh` checks 7-8). The **image** has only
  been exercised as config: a throwaway container run of `wall-firstboot.sh`
  against stub `systemctl`/`udevadm`/`netplan` proved what it writes. Everything
  physical — the graphical session, Wi-Fi association, suspend/resume, every
  hardware quirk's real effect, and the **off-LAN 403** — is a hardware
  remainder, enumerated in
  [`autoinstall/wall/WALL-BURN-IN.md`](autoinstall/wall/WALL-BURN-IN.md).
- **What is validated statically:** all shell scripts pass `bash -n`; `meta-data`
  and `docker-compose.yml` parse; both `user-data` files (core + wall) are valid
  `#cloud-config` YAML; every wall knob a panel script reads is declared in
  `wall.env.example`;
  every `${VAR}` in compose has a matching key in `.env.example`
  (`scripts/validate_config.py`); every `{$VAR}` in the Caddyfile is passed by
  the caddy service's environment; all files referenced by compose/autoinstall
  exist. See `../docs/status.md` for the full validation ledger.

Sure is on in the default template by Owner direction 2026-10-09, through
`SURE_ENABLED=true` and `homehub-sure.service`, never `COMPOSE_PROFILES` (SR-100).
HomeHub also selects it during materialization. Prepare its secrets before
build/deploy. Finance-Auditor reads Sure by default; a box whose
`FINANCE_SERVICE` is `actual` runs Actual Budget instead (SR-099).
See [Sure deployment prerequisites](sure/README.md).
