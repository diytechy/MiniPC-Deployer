# Architecture (one page)

Owned by the **Software Engineer** hat. This is a **config/infra repo** — there
is no compiled product source, so the kit's *generated* code-map / dependency
diagram do not apply and the `arch-map` check is dropped (see
[status.md](status.md) constraints; ADOPTING.md §3). The overview below is the
hand-written source of truth for the deploy topology.

Related requirements: [stakeholder-needs.md](requirements/stakeholder-needs.md)
(SN-###) → [system-requirements.csv](requirements/system-requirements.csv)
(SR-###).

## What this repo produces

**Two images from one pipeline** (OI-12 / D-W0, ratified 2026-07-29):

1. The **AWOW AK41 always-on core** — an Ubuntu autoinstall
   (`stack/autoinstall/`) that installs the OS + Docker, drops the stack, and
   enables a one-shot first-boot unit that brings everything up and provisions
   DNS — zero clicks (SR-001).
2. The **office wall panel** — a graphical variant of the same autoinstall
   (`stack/autoinstall/wall/`) that boots into one fullscreen app under a Wayland
   kiosk compositor, with no Docker, no login, and a nightly sleep window
   (SR-017). It is a **disposable thin client**: reimage-not-repair, held to
   SN-013's lighter bar rather than SN-001's zero-click always-on guarantee.
3. The **kids kiosk** — the spare mini-PC with a USB touch monitor
   (`stack/autoinstall/kids/`, SR-138/SR-139): OtterTube's Linux build full
   screen under **sway** (not cage: touch must be pinned to one output and a TV
   may mirror it), with an output reconciler that mirrors to any other output
   and survives the TV going away. No Docker, no hub services; the hub is only
   its resolver.

The pipeline (ISO assembly, payload bake, secret materialisation, SSH posture) is
shared; only the target and its `user-data` differ.

## Topology

```mermaid
graph LR
    net([router / LAN]) -->|:80/:443| caddy["Caddy<br/>reverse proxy + TLS"]
    net -->|:53 DNS| tech["Technitium<br/>split-horizon DNS"]
    caddy -->|tracker host| oauth["oauth2-proxy<br/>Google sign-in"]
    oauth --> tracker["tracker<br/>(NagLight naglight:local)"]
    panel["wall panel<br/>(2nd image · cage kiosk)"] -->|"LAN only :WALL_PORT"| caddy
    caddy -->|"wall host: /32 + identity injected<br/>(NO oauth2-proxy)"| tracker
    caddy -->|"*.admin sites: forward_auth"| aauth["admin-auth<br/>one admin login"]
    caddy -->|"actual.admin (signed in)"| actual["Actual Budget"]
    caddy -->|"dns.admin via the admin bridge gateway"| tech
    backup["bash backup service<br/>(systemd timer)"] -.->|"wake (WoL) then cifs INGEST + volume: sources"| net
    backup -.->|"mirror network shares into"| lib[("library tree<br/>(on-box)")]
    lib -.->|"the client is pointed at chosen paths"| ice["IceDrive client<br/>(on-box, SR-015 session)"]
    ice -.->|syncs| cloud([IceDrive cloud])
    fa["finance-auditor<br/>(profile until FA G-Final)"] -.->|triggers bank sync| actual
    fa -.->|de-identified status| tracker
    subgraph observability ["admin portal (127.0.0.1 publishes)"]
      kuma["Uptime-Kuma"]
      dozzle["Dozzle"]
      homepage["Homepage"]
    end
    caddy -->|"kuma.admin, logs.admin, admin. (signed in)"| observability
    caddy -->|"ntfy. (@lan, own login)"| ntfy["ntfy (optional)"]
    subgraph tier2 ["tier-2 opt-in (SR-012 — compose profiles, OFF by default)"]
      t2["Immich / PhotoPrism · Jellyfin · Navidrome · Audiobookshelf ·<br/>Vaultwarden · Home Assistant + Mosquitto · Syncthing ·<br/>FreshRSS · Mealie · diun"]
    end
```

- **Ingress:** LAN and tailnet clients reach Caddy on :80/:443 through
  Technitium's split-horizon answers; Caddy terminates TLS (a publicly trusted
  cert from dns-01) and routes per host. *(Corrected 2026-10-19: this line said
  "the router forwards :80/:443 to Caddy". The ISP port forward stopped working
  and the public path was retired on 2026-10-15, `f59f796`; HomeHub FOLLOWUPS
  "2026-10-15 — The hub went LAN/tunnel-only". The ddns node is gone from the
  diagram above for the same reason; see "DDNS" below.)*
  *(Corrected 2026-11-12: a tailnet client reached Caddy but was refused by
  every `@lan` site until `homehub-tailnet-keep-source.service` (SR-175):
  tailscaled masquerades all it forwards, so Caddy saw a Docker bridge address.
  See "A tailnet client at a LAN-only site" below.)*
- **Auth split (D1/D2):** the tracker host goes through **oauth2-proxy** (Google
  sign-in, allow-list). The tracker container is bridge-only (`expose`, plus a
  loopback publish for the host feeders) so its only network ingress is a Caddy
  site (SR-004).
- **The admin portal (ADMIN_PORTAL_PLAN, P1–P4, 2026-09-25):** every
  browser-only management UI — Homepage (`admin.`), Uptime-Kuma, Dozzle, the
  Technitium console and Actual — is published on `127.0.0.1` only and reached
  through a Caddy site under `*.admin.<domain>` behind **one admin login**:
  `admin-auth`, a second oauth2-proxy in password mode, asked by Caddy's
  `forward_auth` on every request. It replaced per-site basic_auth, because a
  browser scopes basic_auth to one origin. The cookie is scoped to
  `.admin.<domain>`, so the tracker and the public game relay never receive it.
  For Kuma, Technitium and Actual it is defence in depth in front of their own
  logins; for Dozzle and Homepage it is the only credential (P4). admin-auth
  trusts `X-Forwarded-*` only from Caddy's static address on a pinned `admin`
  network (172.28.92.0/24, Caddy .2), which is also how Caddy reaches the
  host-networked Technitium console (via that bridge's gateway) — and what the
  `homehub-dns-console` fence lets through to tcp/5380. The loopback publishes
  are the `ssh -L` fallback when Caddy is the broken piece (stack/README §8).
- **The `@lan` gate is the internet boundary (P2):** every admin site, the
  household-app sites and the LLM gateway answer only `LAN_CIDR` (LAN + tunnel)
  and give everyone else 403 before any login — so none of it depends on the
  router forward. The tracker and the game relay are the two sites that answer
  the internet. *(2026-10-19: since 2026-10-15 there is no router forward, so
  no site is reachable from the internet; whether the game relay, public by
  ruling, is disabled, moved or made tailnet-only is an Owner decision still
  owed per HomeHub FOLLOWUPS 2026-10-15.)*
- **Household apps with their own clients (Phase B):** Immich, Jellyfin,
  Navidrome and ntfy get `photos.`, `jellyfin.`, `music.` and `ntfy.` sites
  outside the admin namespace, with **no** admin login (their apps cannot do a
  web sign-in). Each keeps its LAN port until its `*_BIND_IP` knob is set to
  `127.0.0.1`, one app at a time, after its clients are re-pointed.
- **A THIRD auth model — the wall kiosk site (SR-016, ratified 2026-07-29):** a
  keyboard-less panel cannot complete an OAuth consent, so
  `{$WALL_HOST}:{$WALL_PORT}` **bypasses oauth2-proxy** and injects the panel's
  identity itself. This makes the tracker's trusted headers have a *second*
  injector, which is why it needed ratification. Four independent guards, all
  load-bearing: the injected `X-Forwarded-User` **replaces** any client-supplied
  one (a delete of that field would be applied *after* the set and erase it —
  see the Caddyfile banner); the source must match `{$PANEL_IP}/32`, not the LAN
  CIDR; the port is published bound to `LAN_IP` and the router forwards only
  :80/:443 (nothing at all since 2026-10-15), so a WAN packet cannot arrive;
  and everything else gets `403` at the
  edge. The same site serves the shell's static build, because NagLight sends no
  CORS headers and the app's `/api/*` calls must be same-origin.
- **DNS:** Technitium owns :53 on the host network and serves split-horizon
  records; `provision/provision-technitium.sh` configures it idempotently over
  its HTTP API.
- **Image ownership:** the tracker image (`naglight:local`) is built by the
  **NagLight** repo (D1/WI-10.4); this repo consumes it via the SR-006 resolver
  chain (`scripts/ensure-local-images.sh`: present → sibling build → declared
  public image). The migrated `stack/tracker/*.deprecated` files are
  reference-only. Cross-repo contracts: `docs/requirements/interfaces.csv`.
- **DDNS (WI-9 Q4) - RETIRED 2026-10-15:** the `ddns` container is gone. The hub
  is LAN/tailnet-only: no public DNS record exists for any hub name and there is
  no `*.<domain>` wildcard at Cloudflare (the apex and `www` are an external
  website). Hub names resolve only through Technitium (split-horizon); a new
  one needs a record there. The Cloudflare token remains for Caddy's dns-01 only.
- **Observability (WI-10.11):** Uptime-Kuma and Dozzle, behind the admin
  portal (above); optional ntfy as a household app.
- **Backup (WI-10.10/SR-013):** the bash backup service (systemd timer, not a
  container) **wakes, ingests, then archives** — a source box that is allowed to
  sleep gets a Wake-on-LAN packet and must answer tcp/445 before the run touches
  it (a wake timeout fails the run loudly); each `INGEST_SOURCES` network share is
  then **mirrored into the library tree** (`rsync -a --delete`, so deletions
  propagate — ratified 2026-07-29), and one `BACKUP_SOURCES` table covers those
  library folders (`path:`), any share pulled directly, AND the stack's own docker
  volumes (`volume:VOL[@container]` quiesce) through
  archive/hash/manifest/retention/report — minus the `BACKUP_EXCLUDE` /
  `name.exclude=` patterns, which are logged, listed per run and recorded in the
  MANIFEST. There is **no offsite step in the target state** (Owner, 2026-07-29,
  correcting OI-11): the IceDrive client is pointed at chosen **library** paths in
  its own GUI and syncs them itself, so `OFFSITE_ENABLED=false` and both
  `OFFSITE_PATH`/`OFFSITE_UNC` are legacy. Never-silent-green into the tracker's
  `/api/feed`, on **every** failure path including `die` (OI-9).
- **Tier-2 opt-in catalog (SN-009/SR-012):** additional self-hosted services
  behind compose profiles — OFF by default, LAN_IP-bound or Caddy-site-only.
  `COMPOSE_PROFILES` in `.env` is the enable switch; see stack/README §9.
  **Whatever it enables is BAKED (corrected 2026-08-07).** `export-images.sh`
  reads that key from the `.env` it is bundling and resolves the image set for
  exactly those profiles, so an enabled service whose image cannot be resolved
  is a refused *build*. It used to hardcode `--profile ntfy`, which meant a box
  configured for five profiles shipped with nine images and went to the registry
  on first boot for the rest — defeating the offline install one step past the
  install itself. `EXTRA_PROFILES` still adds profiles the `.env` does not
  enable.
- **Remote management (WI-10.12):** SSH (key-only), **passwordless `sudo`**,
  Cockpit (on `127.0.0.1:9090` only since D-A3, reached over `ssh -L`), and
  unattended-upgrades are provisioned by the autoinstall. The sudo
  drop-in is the third leg of the key-only design, not a separate concession —
  a locked password makes `sudo` unsatisfiable, so without it the box is
  read-only over SSH. `REMOTE_MANAGEMENT.md` is the ops + reimage-ladder memo
  and carries the full argument.

## Layout

| Path | Responsibility |
|---|---|
| `stack/docker-compose.yml` | service definitions (core + profile-gated tier-2), health-checks, restart policy |
| `stack/caddy/Caddyfile` | reverse-proxy routing + auth model (+ commented tier-2 sites) |
| `stack/autoinstall/` | Ubuntu autoinstall + first-boot bring-up (the AWOW core) |
| `stack/autoinstall/wall/` | image target 2 — the wall panel: graphical variant, hardware-quirk fixes, sleep window, burn-in checklist |
| `stack/autoinstall/kids/` | image target 3 — the kids kiosk: OtterTube under sway, TV mirror (`kids-outputs.sh`); built by `vmtest/export-ottertube.sh` + `build-repacked-iso.sh --target kids` (`vmtest/lib/kids.sh`) |
| `stack/wall-shell/` | payload dir the kiosk site serves as its document root (the OfficeWallNaglight build; IF-005) |
| `stack/provision/` | idempotent Technitium provisioning + headless health check |
| `stack/media-arr/` | opt-in HolyArrs and SABnzbd lifecycle and MediaDrive project quota (SR-012) |
| `stack/backup/` | the bash backup service (six-step pipeline, restore, drive power) |
| `stack/mosquitto/` | committed MQTT broker config (tier-2 home-automation profiles) |
| `stack/remote-ui/` | OPT-IN light RDP layer for GUI-only vendor apps (SR-015). **Nothing installs or calls it since 2026-08-27** — its only tenant moved to `stack/icedrive/` |
| `stack/icedrive/` | the headless IceDrive CLI: pinned binary, one-time non-interactive sign-in, FUSE mount unit |
| `stack/tracker/` | deprecated reference copies (NagLight owns the build) |
| `stack/monitoring/` | SN-048: the hub's record-and-alert monitors (telemetry, low-disk alarm, watched jobs, liveness with evidence) and the one alert helper (SR-085..SR-091), plus the metrics log and its direct backup-drive archive (SR-122..SR-124) |
| [`stack/scratch/`](../stack/scratch/README.md) | SN-050: the NVMe scratch volume (18 GiB ext4 LV with one hard project quota per writer), its non-destructive provisioner and the mount guard every writer runs before each new file (SR-102..SR-104, IF-071) |
| [`stack/door/`](../stack/door/README.md) | SN-050: the door relay (go2rtc pinned by digest; the doorbell's one RTSP session re-served on the LAN), the copy-only recorder onto `/srv/scratch/door`, and the gate/cutover/cost tooling (SR-105..SR-107, IF-070) |
| [`stack/camera-remote/`](../stack/camera-remote/README.md) | SN-057: the camera page - a third go2rtc (the relays' pinned image) re-serving the door relay and the living-room relay (video only) to `cameras.<domain>` through Caddy, MSE only, no listener (a unix socket Caddy binds), every camera behind Caddy's one shared login and the door alone open without it to the LAN (`CAMERA_VIEW_DOOR_OPEN_CIDR`), one straightened door picture (`door_flat`: the panel's v360 projection by default, tunable by `CAMERA_VIEW_FLAT_*`, `h264_vaapi`), kept running in `always` mode by a warm consumer unit; the source allow-list over `LAN_CIDR` (SR-170..SR-174, IF-087) |
| [`stack/ottertube/`](../stack/ottertube/README.md) | SN-051: OtterTube on the hub - the daily per-item ytdl-sub run of the private curated list onto `/srv/scratch/ottertube`, OtterTube's own indexer (hard-linked publication), the read-only media server and Caddy's LAN-only OtterTube site (SR-113..SR-117, IF-072, IF-073); the site also serves the desktop app's signed update channel from `updates/` (SR-125, SR-127, IF-075), and the site and the library are switched separately (`OTTERTUBE_SITE_ENABLED`, empty following `OTTERTUBE_ENABLED`; SR-126) |
| [`stack/macgames/`](../stack/macgames/site/README.md) | SR-179, SR-180: the macgames site - the Systemless build of three classic-Mac games (OtterTube home add-ons) served read-only by Caddy at the fixed LAN-only name `macgames.<domain>` from `site/`, which ships a README only (the bundle holds the Owner's personal disk images: delivered by hand, gitignored, never in the ISO, an export or a backup); off until `MACGAMES_SITE_ENABLED` is exactly `true`; `tests/macgames-lab.sh` runs the real block under the hub's Caddy image |
| `sim/` | V1 homehub-sim — the full stack vs fictional stand-ins (Dex, Samba, mock shims) |
| `vmtest/` | V3 — the real autoinstall ISO booted in Hyper-V (SIM secrets only) |
| `scripts/validate_config.py` | config-coverage validation (the product-layer check here) |
| `scripts/ensure-local-images.sh` | SR-006 resolver for private-repo images (present → sibling → public) |
| `docs/` | the requirement spine, status ledger, and this overview |

## Validation model

Three progressively-more-real tiers (the original "no Docker on the dev box"
constraint was lifted 2026-07-03, WI-10.13):

1. **Static** — `scripts/validate_config.py` asserts config *coverage* (every
   compose `${VAR}` has an `.env.example` key; every Caddy `{$VAR}` is passed by
   the caddy service; referenced files exist; YAML parses). Runs anywhere,
   no Docker.
2. **V1 sim (GREEN)** — the full stack runs on WSL2/docker-ce against fictional
   stand-ins (`sim/`): Dex for Google, internal CA for ACME, Samba fixtures for
   Mini-serv, mock shims for hdparm/docker call contracts. Zero real secrets.
3. **V3 VM → hardware** — the real autoinstall ISO in Hyper-V (`vmtest/`, SIM
   secrets), then the real box + burn-in. What only these can prove: real
   Google consent, public ACME, host `:53`, drive spin-down physics, thermals.

The honest ledger of what has and has not been exercised is
[status.md](status.md).

## Runtime flows

### Starting HolyArrs and SABnzbd on MediaDrive (SR-012, SR-013)

`MEDIA_ARR_ENABLED` controls both the systemd unit and offline image selection.
The profile stays out of `COMPOSE_PROFILES`. Both containers use `restart:
unless-stopped`, so Docker recovers a crash, an OOM kill or a daemon restart.
Every deliberate stop is a `docker stop` that Docker leaves alone: the unit's
ExecStop and its BindsTo stop, and the backup's quiesce. So after a clean
reboot only the unit, behind its mount and quota checks, starts them. Both units
are also wanted by `srv-media.mount`, so the drive's return restarts them. MediaArr uses quota project 7107 after reserving unused Clips,
Training (7106), and active Frigate (7108) quota and a 2% free-space floor. Both tools share `/data`
for same-filesystem moves. Caddy serves their LAN-gated admin sites and backups
carry their config volumes. Restore can create those volumes while the drive
is detached.

`FRIGATE_ENABLED` controls a bounded Frigate NVR trial (`homehub-frigate.service`)
with profile `frigate` kept out of `COMPOSE_PROFILES` and `restart: "no"`. Frigate
consumes the existing local `go2rtc` camera relays video-only, stores recordings in
`/srv/media/Frigate` (`root:root` `0750`, POSIX ACLs stripped, ext4 project 7108,
strictly positive `FRIGATE_CAP_MIB`), renders `/run/homehub-frigate/config.yml`
(`0600`) in RAM at unit start, pipes logs through `redact-run` (`logging: driver: none`),
receives `/dev/dri/renderD128` via `provision-compose-overrides.sh` only when present as
a character device, and is served behind `admin-auth` at `nvr.admin.<domain>`. Jellyfin keeps its normal restart policy and gets a read-only
`/media-dl` bind when the feature is enabled and mounted Videos exists. The binds
cannot create their source directories.

```mermaid
sequenceDiagram
    participant Boot as homehub-firstboot
    participant Disk as MediaDrive /srv/media
    participant Storage as homehub_media_arr.py
    participant Compose as Docker Compose
    participant Unit as homehub-media-arr.service
    Note over Boot,Unit: SR-012, SR-013
    Boot->>Disk: Provision data-drive mounts
    opt MEDIA_ARR_ENABLED and media drive mounted
        Boot->>Storage: ensure
        Storage->>Disk: Verify identity, check project 7107, prepare tree and quota
    end
    Boot->>Boot: Generate Jellyfin override from present device and mounted Videos
    Boot->>Compose: Restore configs via create or directly into labeled volumes, then start base stack
    alt Enabled
        Boot->>Unit: Enable at boot
        opt Media drive mounted
            Boot->>Unit: Queue start after firstboot
            Unit->>Storage: Check enable switch, then ensure and guard
            alt Correct mount and hard quota active
                Unit->>Compose: Start HolyArrs and SABnzbd
                opt Unit or mount stops
                    Unit->>Compose: Stop HolyArrs and SABnzbd
                end
            else Storage check fails
                Storage-->>Unit: Fail start
            end
        end
    else Disabled
        Boot->>Unit: Disable and stop
    end
```

### Recovering a silently spinning alsaloop (SR-082, LLR-1760, LLR-1761, LLR-1762, LLR-1763)

The guard reads the child's output while a separate monitor samples `/proc`
about once a second. The default window is 10 seconds. `--spin-seconds 0`
leaves only the output monitor active.

```mermaid
sequenceDiagram
    participant Unit as systemd unit
    participant Guard as wall-alsaloop-guard
    participant Child as alsaloop
    participant Monitor as Spin monitor
    participant Proc as Linux /proc
    Note over Guard,Monitor: SR-082, LLR-1760, LLR-1761, LLR-1762, LLR-1763
    Unit->>Guard: Start guard
    Guard->>Child: Spawn child with output pipe
    par Output and exit handling
        Child-->>Guard: Output lines as available
    and Spin detection when enabled
        loop About once per second while child runs
            Monitor->>Proc: Read CPU ticks and voluntary switches
            alt Reading missing or counters regress
                Monitor->>Monitor: Clear sample window
            else Full window at 75% CPU or higher with frozen switches
                Monitor->>Monitor: Mark spin and log it
                Monitor->>Child: SIGTERM
                opt Child still alive after the grace period
                    Monitor->>Child: SIGKILL
                end
            end
        end
    end
    Child-->>Guard: Exit and pipe EOF
    Guard->>Monitor: Stop monitoring this child
    opt Spin verdict
        alt Desktop S/PDIF with --respawn
            Guard->>Guard: Wait on existing backoff and relaunch
        else Other guard units
            Guard-->>Unit: Exit 1
        end
    end
```

### Sure beside Actual and the nightly logical ledger dump (SR-060, SR-065, LLR-1040, LLR-1045)

Sure is on by default per Owner direction 2026-10-09, switched by
`SURE_ENABLED` and started by `homehub-sure.service` (the next flow), never by
naming its profile in `COMPOSE_PROFILES`. Database/cache have only the
internal network; Rails retains provider egress. FA's template default is
Actual; the hub's config selects Sure (cutover 2026-10-22, SR-099).
Backup-source generation includes Sure only when SURE_ENABLED is true; logical
dump tooling remains inside the matching database image. No gate or deployment
is implied by this authored flow.

```mermaid
sequenceDiagram
    participant Owner
    participant Caddy
    participant Web as sure-web
    participant Worker as sure-worker
    participant DB as sure-postgres
    participant Redis as sure-redis
    participant FA as finance-auditor
    participant Backup as homehub-backup.timer / backup.sh
    participant Drive as LAN backup-drive/config-history
    Note over Web,Drive: SR-060, SR-065, LLR-1040, LLR-1045
    Note over Web,Redis: All four services profile sure; no host ports
    Owner->>Caddy: TLS household app request
    alt source outside LAN_CIDR
        Caddy-->>Owner: 403
    else LAN source
        Caddy->>Web: HTTP request, no trusted identity injection
        Web->>DB: Own-login ledger operation
        Web->>Redis: Enqueue background job
        Worker->>Redis: Read job
        Worker->>DB: Provider sync result
        Web-->>Owner: Sure household session
    end
    Note over FA,Web: FA reads sure-web:3000 internally when DATA_SOURCE=sure (start order: SR-099 flow below)
    Backup->>DB: Query exact container name and state
    alt missing or stopped optional container
        Backup-->>Backup: Loud SOURCE MISSING, SET SKIPPED; no fresh ledger
        Backup->>Drive: Continue other sets and ordinary retention (history not frozen)
    else Docker query failure
        Backup-->>Backup: Fail run; no rotation of previous good copy
    else running container
        Backup->>DB: pg_dump custom format through container exec
        DB-->>Backup: Logical dump stream
    alt failed, empty or invalid dump / TOC
        Backup-->>Backup: Fail run; no rotation of previous good copy
    else validated structure
        Backup->>Drive: Existing archive + checksums + manifest
        Backup->>Drive: Existing daily/Fibonacci retention
    end
    end
    Note over Backup,Drive: NEVER-OFFSITE; structural checks are not a restore
```

### Sure at boot: its own unit, never the bulk `up` (SR-100, LLR-1210, LLR-1211)

What blocks on what is the point of this flow: firstboot's bulk `up -d` names
no Sure service, so a sick finance database cannot hold back DNS, Samba or
recovery; the Sure start is queued, never awaited, because the unit is ordered
after firstboot.

```mermaid
sequenceDiagram
    participant FB as homehub-firstboot (every boot)
    participant SD as systemd
    participant Unit as homehub-sure.service
    participant DC as docker compose
    Note over FB,DC: SR-100, LLR-1210, LLR-1211
    FB->>DC: up -d (COMPOSE_PROFILES, no sure)
    FB->>SD: install + daemon-reload homehub-sure.service
    alt SURE_ENABLED is exactly true
        FB->>SD: enable; start --no-block
        FB-->>SD: firstboot exits (nothing waited on Sure)
        SD->>Unit: start (After=homehub-firstboot)
        Unit->>Unit: ExecCondition: SURE_ENABLED=true
        Unit->>DC: --profile sure up -d --no-build --pull never (4 services)
        opt up -d failed (SERVICE_RESULT not success)
            Unit->>DC: ExecStopPost stop-after-failure: --profile sure stop
        end
    else knob off, the unit was enabled and is active
        FB->>SD: disable; timeout 330 systemctl stop (waits until stopped)
        SD->>Unit: stop
        Unit->>DC: ExecStop: --profile sure stop (web, worker, then redis, postgres)
        FB->>DC: sure-unit.sh stop, directly (idempotent, seconds on a stopped Sure)
    else knob off, the unit is activating, deactivating or has a job
        FB->>SD: disable; timeout 330 systemctl stop (is-active read as text, show -p Job)
        SD->>Unit: cancel the queued start (no hook runs), or SIGTERM the running up -d
        opt the start was running
            Unit->>DC: ExecStopPost stop-after-failure (SERVICE_RESULT=signal): --profile sure stop
        end
        FB->>DC: sure-unit.sh stop, directly (what docker restarted itself while the start waited)
        opt the unit is failed with Result signal and the script succeeded
            FB->>SD: reset-failed (the cancellation firstboot caused, so verify-hub stays green)
        end
    else knob off, the unit was enabled and is failed or inactive, no job
        FB->>SD: disable
        FB->>DC: sure-unit.sh stop, directly (systemctl stop of a failed unit runs nothing; no start to race)
    else knob off or absent, unit never enabled
        FB->>FB: log only: no Sure container is touched
    end
    Note over Unit,DC: restart: unless-stopped stays, so a crash or a docker restart recovers without the unit

### What Finance-Auditor waits for at start (SR-099, LLR-1204)

Compose cannot key a dependency on `DATA_SOURCE`, so both ledgers are optional
`service_healthy` dependencies and only the tracker is required. The behaviour
below was measured on a toy project (Compose v5.3.0; the hub's v5.5.1 parses
it the same way). On the hub `sure` is not in `COMPOSE_PROFILES`, so the
`sure-web` branch is the profile-off one, and after a daemon restart (a
reboot) nothing reads `depends_on` at all. So nothing waits for Sure on the
hub. FA's first request to Sure is at `RUN_AT`, not at start, so this is
harmless only while Sure answers by then: if `RUN_AT` arrives first (a reboot
just before 05:00), that one run fails with "Sure request failed" (FA retries
HTTP 429 only), the auditor stays up, so its restart policy never fires, and
the next fire, the next day's `RUN_AT`, tries again. That day's finance gauge
is lost. Compose cannot close this; a bounded retry of connection failures
belongs in Finance-Auditor.

```mermaid
sequenceDiagram
    participant Up as docker compose up -d
    participant Tracker as tracker
    participant Actual as actual
    participant Web as sure-web
    participant FA as finance-auditor
    Note over Up,FA: SR-099, LLR-1204; --no-deps skips every step below
    Up->>Tracker: start, wait for healthy (required)
    alt tracker unhealthy
        Up-->>Up: FA stays Created; up exits 1
    end
    Up->>Actual: start if needed (optional)
    alt Actual starting
        Up->>Actual: wait until healthy or unhealthy
    end
    opt Actual unhealthy
        Up-->>Up: warning only; continue
    end
    alt sure profile off (the hub)
        Up-->>Up: sure-web drops out of the project; no wait, no error
    else sure profile on
        Up->>Web: start if needed, wait until healthy (it waits for postgres and redis)
        opt sure-web unhealthy
            Up-->>Up: warning only; continue
        end
    end
    Up->>FA: start
    alt DATA_SOURCE=sure
        FA->>FA: build the Sure client, no request; schedule RUN_AT
        FA->>Web: first GET at RUN_AT
        alt Sure not answering yet (e.g. a reboot just before RUN_AT)
            FA-->>FA: run fails, FA stays up; next try is the next RUN_AT (gauge lost that day)
        end
    else DATA_SOURCE=actual (rollback)
        FA->>Actual: connect and download the budget now
        alt Actual unreachable
            FA-->>FA: exit nonzero; restart policy retries
        end
    end
```

Hand-authored sequence diagrams of the behaviour that is easiest to misread
from registry rows (process.md §3). Each cites the ids it renders.

### Local setup and software wake (SR-017, SR-020)

```mermaid
sequenceDiagram
    participant UI as panel Settings/main
    participant H as root local-setup helper
    participant G as configured gateway
    participant S as sensor service
    participant P as wall-sleep sole power writer
    UI->>H: status (no credentials returned)
    alt unprovisioned local bootstrap
        UI->>H: configure(revision, local)
    else protected gateway adjunct
        UI->>H: configure(revision, local, session, PIN)
        H->>G: admin/authorize using root-read registration
        G-->>H: authorized
    end
    H->>H: atomic SSOT + host merge; preserve gateway/PIN state
    S-->>UI: fresh positive camera/Bluetooth observation
    UI->>H: wake(source, observedAt, ttlMs)
    H->>S: independently read protocol-v2 status
    H->>P: sensor-wake after exact fresh match
    P->>P: backlight on; lock state unchanged
```

### A tap wakes the dark panel (SR-020, LLR-910..913)

The requester is never its own witness. Root observes the contact itself, in
the helper's own address space, from a kernel device node — so there is no
request and no parameter for the kiosk account to forge, and Electron gains no
touch claim. In `filter`/`adaptive` mode the touch daemon holds an exclusive
`EVIOCGRAB` on the physical node, so the witness reads the daemon's ungrabbed
virtual node instead; in `off`/`shadow` it reads the physical one. Either is
resolved by identity, never by `eventN`. The first tap wakes; the second
interacts, because the compositor ignores input observed while dark.

```mermaid
sequenceDiagram
    %% Renders SR-020, LLR-910, LLR-911, LLR-912, LLR-913
    participant F as finger
    participant D as wall-touch-filter (holds EVIOCGRAB)
    participant W as touch witness thread (in the root helper)
    participant P as wall-sleep sole power writer
    F->>D: physical contact
    D->>D: classify; a fault is deliberately not a wake
    D->>W: replayed BTN_TOUCH down on the virtual node
    W->>W: read /sys/class/backlight; require every one zero
    W->>W: rate limit, one wake per 2 s on CLOCK_MONOTONIC
    W->>P: touch-wake (validate_wake witness seam, no peer params)
    P->>P: clear the absence stamp; backlight on; no re-sleep timer
```

### Night sleep: one request, its preparation, the final look, and every resume (SR-181..SR-185, LLR-1624, LLR-1631..LLR-1639, IF-018)

HomeHub `docs/SLEEP_B_DESIGN_v5_2026-11-11.md`. The panel shell decides (dark,
nobody for `WALL_NIGHT_ABSENCE_MIN`, inside the window) and asks; the root
helper re-checks everything it can see for itself and starts the executor
without waiting; `wall-sleep.sh night-sleep` prepares under the power lock and
takes a final look immediately before the suspend call. Read it for what CANNOT
happen: no RTC write, stop or suspend in `observe`; no suspend with under five
minutes on the ARMED alarm; no suspend after a wake or a control input stamped
at or after the request (every stamp is uptime seconds as contents, so a
wall-clock step changes no comparison); no sync unit restarted while its stop
job is still running. After ANY resume, `resumed` puts the screen in the state
the specification names and restores what night sleep stopped.

```mermaid
sequenceDiagram
    %% Renders SR-181, SR-183, SR-184, SR-185, LLR-1624, LLR-1625, LLR-1631, LLR-1633, LLR-1635, LLR-1636, LLR-1637, LLR-1639
    participant S as panel shell (decider)
    participant H as root helper (sleep verb)
    participant A as wall_night_admission.py
    participant N as wall-sleep.sh night-sleep
    participant W as a wake arm (touch, sensor, power button)
    participant R as wall-sleep.sh resumed
    S->>H: sleep {} (dark, absent an hour, in the window)
    H->>A: clock, stamps, sensor read (1.5 s), screen, presence, holds (4 s in all)
    alt any refusal
        H-->>S: error: <reason> (re-asks in 5 min)
    else admitted
        H->>H: write sleep-requested (uptime s)
        H->>N: systemctl start --no-block wall-night-sleep
        H-->>S: {accepted, mode}
    end
    N->>N: power lock (10 s)
    N->>A: --precheck (rules + holds) -> MODE, TARGET
    alt observe
        N->>N: journal WOULD suspend + target; release
    else suspend
        N->>N: arm RTC for TARGET, read back
        N->>N: stop Door; wake check
        N->>N: stop sync --no-block; poll 1 s, wake check each poll, 70 s deadline
        W->>W: stamp wake-requested BEFORE waiting for the lock
        N->>A: --music (detector still publishing)
        N->>N: record amp-state; stop amplifier, relay OFF verified
        N->>A: window; alarm reads back and >= 5 min; wake check; --holds --no-music; --presence LAST
        alt a check fails
            N->>N: restore Door if lit, amplifier if it was active; release
            N->>N: restore sync from recorded states once no stop job is left
        else the final look passes
            N->>N: no camera: backlight off; stamp suspend-requested
            N->>N: systemctl suspend --no-block; release
        end
    end
    R->>R: after any resume: last-resume; screen per policy under the lock (left alone for a wake since the machine went to sleep, per the wall-sleep-entered hook)
    R->>R: amplifier from amp-state; camera within 60 s or one wall-sensors restart; one summary line
```

### The office PC link v2: the panel's own presence out, the PC's screens in (SR-189..SR-196, LLR-1687, LLR-1690, LLR-1691, LLR-1692, LLR-1694, LLR-1695, LLR-1700..LLR-1709)

OfficeWallNaglight `docs/design/office-pc-link-v2.md` and `Panel_Kiosk_State.md`
("Office PC link"), as pinned by the v2 build plan of 2026-11-21 (IF-090,
IF-091, IF-092; the shared fixture `tests/fixtures/devpc-link-v2.json`). v1
(the panel's screen state out, the PC switching its monitors and lamp) was
never installed and is replaced. Now the panel tells the dev PC whether its
OWN sensors see someone, never anything the PC reported, and only while the
gate `WALL_DEVPC_SEND_PRESENCE` is on (default off, until the optical
acceptance test passes). The PC holds its screens on while that holds and
nudges them awake on an arrival; otherwise Windows sleeps them on its own
timer. The PC reports Windows' display state back, and with
`WALL_DEVPC_FOLLOW_DISPLAY` (default on) the panel follows it. Nothing on the
panel waits for the PC, and nothing on the PC forces a screen off.

```mermaid
sequenceDiagram
    autonumber
    participant CAM as camera, Bluetooth, a call
    participant S as wall-sensors (OfficeWallNaglight)
    participant P as /run/wall-local-presence/presence.json
    participant G as /etc/wall-panel/devpc-link.json (the gate)
    participant L as wall-devpc-link (as wall-devpc)
    participant PC as dev PC agent (EntertainmentPC)
    participant W as Windows display state
    participant F as /run/wall-devpc/state.json
    participant K as panel shell
    participant R as root helper validate_wake

    Note over S,P: the installer makes the wall-devpc group and the 2750 directory before the sensor unit starts, and the unit re-creates it outside its sandbox and binds it optionally (SR-195, LLR-1707, LLR-1708)
    Note over G,L: firstboot validates both settings once (LLR-1703) and renders the gate through atomic_install, root:wall-devpc 0640, checked by stat and as wall-devpc (SR-193, LLR-1705)
    PC->>L: ssh -T wall-devpc@panel, its one key, the forced command, one instance (SR-189, LLR-1690)
    L->>F: connect: a new 32-hex connectionId, linkUp true, valid schema-2 readings carried (LLR-1687, LLR-1692)
    CAM->>S: motion, faces, Bluetooth, a call (never the PC's report)
    S->>P: localPresence every 1000 ms, written atomically (IF-092)
    loop at connect, before any other line, then every 1000 ms
        L->>G: a regular file of root's, at most 4096 bytes, sendPresence true? (LLR-1701)
        opt the gate is on
            L->>P: wall-sensors' file, mtime within 15 s, its lease current? (LLR-1701)
        end
        L-->>PC: panelPresence {present: gate AND publication}, the first value, each change, true again every 15 s (LLR-1702)
    end
    alt panelPresence true (an arrival wakes sleeping screens with one nudge)
        PC->>W: hold DisplayRequired while true, at most 45 s after the last one
    else false, the lease expired, or the link down
        PC->>W: hold released, Windows sleeps the screens on its own timeout
    end
    W-->>PC: console display state on, off or dimmed
    PC->>L: hello, display {state} (the snapshot, then each change), presence while someone is at the PC, pong
    L->>F: one batch, at most one write: dimmed stored as on, lightsChangedAt only on a change, displayConnectionId = connectionId (LLR-1687, LLR-1691)
    L->>F: a line-only change: lastLineAt written once 1000 monotonic ms have passed since the last write (LLR-1700)
    S->>F: devpcDisplay fresh only with linkUp, this connection's display and lastLineAt under 90 s
    K->>S: status: devpcDisplay and localPresence
    alt WALL_DEVPC_FOLLOW_DISPLAY in kiosk.env (SR-194, LLR-1704) and devpcDisplay fresh
        K->>K: follow-pc: dark at the PC's off or 30 s after local absence, whichever is later
        K->>R: wake {source localPresence or devpcDisplay, observedAt, ttlMs} while the screen is dark
        R->>S: cross-checks the status's own localPresence, or devpcDisplay fresh and on (SR-196, LLR-1709)
    else own rule
        K->>K: today's 30 s, the wake by presence
    end
    alt EOF, SIGTERM or SIGHUP, a write error, 90 s without a line, output the PC does not take
        L->>F: linkUp false, the readings kept (LLR-1691, LLR-1695)
    end
    Note over R: wall-sleep.sh asks wall-sensor-power-policy, and a configured link is KEEP_AWAKE=true (SR-192, LLR-1694)
```

### Audio activity to a verified amplifier contact (SR-026, LLR-010, IF-017)

The application remains hardware-blind. Every source reaches the common ALSA
path; the image detector alone owns the configured actuator and its lifecycle.

```mermaid
flowchart LR
    contract["SR-026 / LLR-010 / IF-017"] -. governs .-> detector
    app[OfficeWallNaglight audio] --> alsa[ALSA default mix]
    bt[Bluetooth A2DP sink] --> alsa
    alsa --> detector[bounded level detector]
    detector --> selector{WALL_AMP_ACTIVATOR}
    selector -->|lcus-2 default| serial[CH340 /dev/wall-amp-relay]
    serial --> relay[LCUS-2 selected dry contact]
    relay --> amp[audio amplifier enable]
    %% audio-jack tone actuator retired 2026-09-13; LCUS-2 is the only path
    power[shutdown / S3] -->|verified OFF or refuse S3| relay
```

The LCUS-2 was observed to retain ON after COM4 closed, so “the daemon exited”
is not a safe-state assertion. Each command is followed by the board's `0xff`
status query; service start first establishes OFF, and suspend proceeds only
after service shutdown has verified OFF. The second relay channel is outside
this service's ownership.

In Speaker, every relay close holds the fade floor for 8.5 seconds before the
one-second fade to unity (SR-143, LLR-1440; Owner 2026-11-09). Firstboot installs
the new detector before applying the audio mode. With the adapter present,
wall-audio-mode records the active units, stops the amplifier daemon and starts
it in bus and trigger modes even when the mode is unchanged. That existing
stop/start loads the new code on a release. With the adapter absent, mode
application defers and the daemon is bound to the absent adapter; a failed apply
is reported through fail_step. No additional firstboot restart is needed.

An additional restart can interrupt the fresh daemon after its relay closes,
then close it again on the next start, violating both contact dwells. MIN_OFF
now holds across a restart too (LLR-1482, 2026-11-09): the relay's earliest
verified OFF since it was last possibly energized is kept beside the S3 proof in
/run/wall-amp-trigger, and a new process starts its dwell from it. MIN_ON needs
no such record, because a stop always opens the relay whatever its age.

### The merged bus becomes the visualizer, and ProjectM's bounded exception (SR-041, LLR-950..958, IF-020)

Two things are easy to misread from the rows. First, WHERE the signal is tapped
decides what the panel can honestly say: `bus_monitor` is upstream of the
Mute/Headset/Speaker switch, so it carries samples the room is not hearing, and
the activity claim is only true once the confirmed output selection is ANDed in.
That is why Mute yields Frame Media while the bus block still reports itself
live -- two different statements, one about the room and one about the panel's
health. Second, the PCM leg is not a second telemetry path: it is off unless an
authorized local host has asked, it is one block deep, and every gate that turns
false closes it.

```mermaid
sequenceDiagram
    participant Mix as ALSA bus_mix (Library/Pandora/Bluetooth/S-PDIF)
    participant Mon as ALSA bus_monitor (dsnoop)
    participant Vis as wall-bus-visualizer
    participant Doc as /run/.../bus-telemetry.json
    participant Brk as audio broker + switch_backend
    participant App as Electron host
    participant PM as ProjectM worker

    Note over Mix,PM: SR-041; capture LLR-950, document LLR-951, broker LLR-952,<br/>frame LLR-953, authorization LLR-954, backpressure LLR-955,<br/>isolation LLR-956, payload LLR-957, ALSA LLR-958
    Mix->>Mon: one merged pre-switch stereo stream
    Vis->>Mon: arecord S16_LE/48k/2ch, one 1024-frame period
    alt stored mode is bus and the capture is live
        Vis->>Vis: two periods -> decimated mono window -> bounded bands
        Vis->>Doc: atomic schema-2 document, source bus_monitor
    else any other ALSA mode, or the capture would not open
        Vis->>Doc: state unavailable, levels zeroed, no device opened
    end
    Brk->>Doc: validate schema, source, state, bounds, freshness
    Brk->>Brk: AND activity with the CONFIRMED switch position
    alt Speaker or Headset
        Brk-->>App: bounded bands, active true, no microphone block
    else Mute
        Brk-->>App: bounded bands, active FALSE, bus still live
    else unavailable or absent
        Brk-->>App: available false -- fall through to Frame Media
    end

    opt every gate agrees: lit, fullscreen, ProjectM owns and is preferred, not Mute, active
        App->>Vis: connect pcm.sock
        Vis->>Vis: SO_PEERCRED uid + 0660 group permission
        Vis-->>App: newest WPCM v1 frame only; older unsent block dropped
        App->>PM: 512-sample mono float window, transferred copy
    end
    opt any gate turns false, or disconnect / capture failure / mode change / stop
        Vis->>Vis: clear the one-deep buffer, then close the stream
        App->>PM: terminate under the existing lifecycle
    end
```

### A bounded audio request before hardware authority exists (SR-023, LLR-007, IF-015)

The unavailable result is the current production behavior, not an error hidden
by the diagram. The physical probe has not established a PipeWire session or a
safe BlueZ policy for the RENDERER to drive, so the image carries the boundary
without granting authority. The adapter's own front-door policy and the A2DP
sink are SR-025 and are unrelated to this diagram: they let a phone play through
the panel without the renderer being in the path at all.

```mermaid
sequenceDiagram
    autonumber
    participant R as Electron main process
    participant U as Unix socket (AF_UNIX only)
    participant B as audio broker (SR-023)
    participant P as pure policy (LLR-007)
    participant J as atomic mutation journal
    participant H as unavailable backend

    R->>U: bounded JSON {id, method, params, generation}
    U->>B: same-UID peer; one newline-framed request
    B->>P: validate fixed method, aliases, explicit input, generation
    alt malformed, oversized, unknown, or stale
        P-->>R: stable refusal; backend is not called
    else status or telemetry
        B->>H: bounded call outside mutation lock
        H-->>R: status or derived telemetry unavailable
    else mutation before physical approval
        B->>H: bounded inventory; validate alias/kind/trust
        B->>J: fsync intent + current generation
        B->>H: fixed action with deadline/cancellation signal
        H-->>R: backend_unavailable; no D-Bus/subprocess/device I/O
        B->>J: clear known no-op intent
    else future mutation outcome is uncertain
        B->>J: pending intent survives restart
        B-->>R: mutation_uncertain; refuse later mutations
    end
```

### An explicit Door session, without giving the renderer a camera credential (SR-017)

The image boundary matters more than the happy-path picture. Root firstboot is
the only component that reads the established deployment file. It extracts the
Door allowlist into root-only files under `/run`; PID 1 copies those into the
broker's RAM-backed credential view. The broker never receives unrelated Wi-Fi,
share or music secrets, and Electron gets only a local socket. Merely booting the
panel or visiting another tab never starts FFmpeg.

```mermaid
sequenceDiagram
    autonumber
    participant P as systemd (PID 1)
    participant E as root-only wall.env
    participant D as Door-only files under /run
    participant B as door broker (SR-017, unprivileged)
    participant U as Unix socket (panel group)
    participant R as Electron / renderer
    participant F as FFmpeg
    participant C as LAN camera

    E->>D: firstboot extracts exact Door allowlist
    P->>D: LoadCredential sources read
    P->>B: Door-only RAM-backed credentials
    B->>U: bind service.sock 0660
    Note over B,C: IDLE - no RTSP connection and no decoder
    R->>U: explicit visible-frame start {mode: corrected|raw}<br/>(Door is public)
    B->>F: spawn with non-secret argv; authenticated URL on stdin
    F->>C: authenticated RTSP / H.264 video only
    C-->>F: H.264 plus AAC
    F->>F: map video, discard audio, correct or pad without stretch
    F-->>B: bounded JPEG stream on stdout
    B-->>R: generation-scoped frames and status
    R->>U: disconnect on tab change / lock / display-off / suspend
    B->>F: terminate, then bounded kill fallback
    Note over R: clear the retained frame; late generations are rejected
    Note over B,C: IDLE again - broker stays ready, source and decoder are gone
```

### Door motion eligibility and private sampling (SR-024, LLR-008, IF-016)

```mermaid
sequenceDiagram
    autonumber
    participant O as occupancy/backlight decision
    participant P as systemd
    participant B as unprivileged Door broker (SR-024)
    participant M as pure motion core (LLR-008)
    participant R as Electron

    O->>P: display on and presence eligible
    Note over P: motion remains false unless enabled + calibrated + valid
    P->>B: start idle broker with exact RAM-backed credentials
    R->>B: FULL eligibility generation
    B->>M: bounded samples at configured cadence
    M-->>B: numeric zone/track decision; frame discarded
    B-->>R: sanitized generation and sequence observation
    Note over R: renderer owns the five-second presentation lease
    O->>P: backlight off or suspend requested
    P->>B: stop with bounded timeout before power transition
    Note over B,M: no capture, detector, or retained frame while dark
```

The image supplies offline OpenCV, normalized topology-free defaults and the
power boundary; it does not decide whether motion qualifies or renew the UI.
The application artifact owns those pure decisions. Physical day/night tuning,
CPU/thermal behavior and camera performance remain hardware evidence.

### One AI-usage cycle, and how a failed source stays un-green (SR-021, LLR-005, IF-013)

The behaviour worth reading as a diagram is not the happy path — it is what
happens to the OTHER gauges when one vendor is down, and where the timestamp on
a failed source's gauge comes from. Both are easy to misread from the registry
rows, and both are the acceptance criteria.

```mermaid
sequenceDiagram
    autonumber
    participant T as systemd timer (1 min; per-source schedule below)
    participant F as ai_usage_feeder (SR-021)
    participant X as codex app-server
    participant A as api.anthropic.com
    participant O as opencode.ai
    participant S as state file (the ONE writable path)
    participant N as NagLight /api/feed (IF-013)

    T->>F: start (oneshot, as the dedicated account)
    F->>F: resolve_enabled / resolve_identity / resolve_feed_url
    Note over F: a blank identity or an off-box destination<br/>REFUSES here - it never defaults
    F->>X: initialize + account/rateLimits/read (no credential passes through F)
    X-->>F: usedPercent 34, windowDurationMins 10080
    Note over F: every window is checked against ONE cycle clock:<br/>a reset time already past means a replayed body,<br/>and a bucket with no window at all is UNAVAILABLE<br/>(a windowless gauge would inherit the 7-day horizon)
    F->>A: GET /api/oauth/usage via vendor_opener (Bearer, read-only; beta header)
    Note over F,A: NO redirect is followed and NO http_proxy is honoured:<br/>urllib carries Authorization across a cross-host 302
    A--xF: 401 / timeout / garbage / 302
    Note over F: ONE SourceFailure. The other sources keep going -<br/>a failing vendor must not blank the panel
    F->>O: GET /zen/go/v1/usage via vendor_opener (Bearer, read-only)
    O-->>F: weekly 58%, monthly 89%
    F->>S: read last-known readings, VALIDATED at the door
    Note over S: a stored entry that cannot be true -<br/>100000%, a future stamp - is a failure, not history
    F->>N: codex gauge, value 34, observed_at = NOW  (live)
    F->>N: claude gauges, last true value at its ORIGINAL stamp<br/>(or no observed_at at all, if it never succeeded)
    Note over F,N: the POST goes through feed_opener: no proxy, no redirect,<br/>and the socket's real peer is re-checked BEFORE the<br/>token and body are written
    Note over N: stale by NagLight's own horizon -><br/>"unavailable", never a green gauge
    F->>N: opencode gauges, observed_at = NOW  (live)
    Note over F: each gauge is built and posted in its own try -<br/>one refusable body must not end the cycle
    F->>S: write ONLY the sources that succeeded
    Note over S: open_for_write resolves symlinks, requires the path to sit<br/>inside StateDirectory=, and opens O_EXCL|O_NOFOLLOW -<br/>so no credential file can be written or truncated
```

### Which sources a minute's cycle reads, and how a vendor slows one down (SR-095, SR-096, LLR-1190, LLR-1191, LLR-1192, LLR-1193)

The timer fires every minute, but a cycle is not a read of every source: each
source's schedule rides in the state file, because the unit is a one-shot and
nothing in memory survives. The behaviour worth reading here is what a skip
does NOT do (read, post, or touch the schedule) and where a vendor's
Retry-After lands.

```mermaid
sequenceDiagram
    autonumber
    participant T as systemd timer (1 min, +0..10 s)
    participant F as ai_usage_feeder run_cycle (SR-095, LLR-1190)
    participant S as state file __schedule__
    participant V as vendor (one source)
    participant N as NagLight /api/feed

    T->>F: start (oneshot)
    F->>S: load_state: schedule validated at the door
    Note over S: an entry stamped in the FUTURE is a clock that<br/>stepped back - dropped, so the source is due now
    alt schedule_wait > 0 (not due, or backing off)
        F->>F: INFO "<source>: skipped - ..."
        Note over F,N: no read, NO POST (NagLight keeps the last body,<br/>true reading at its true observed_at), entry unchanged
    else due
        F->>V: read (rate-limit headers -> the cycle's sink)
        alt 200
            V-->>F: reading
            F->>N: gauges, observed_at = now
            F->>S: next_due = now + interval; backoff and auth history cleared
        else 429 / 5xx (Throttled)
            V-->>F: Retry-After? + rate-limit headers
            F->>N: last reading at its ORIGINAL observed_at
            F->>S: next_due = Retry-After (hold, to the second)<br/>or interval x 2^level (to 10 min); backoff + 1
        else 401 / token_expired (AuthFailure)
            F->>S: auth_since kept, auth_attempts + 1
            Note over F: CONFIRMED only at >= 2 attempts spanning >= 600 s:<br/>then markers replace the stored readings
            F->>N: last reading, or the stale-on-arrival body once confirmed
        end
    end
    F->>S: save_state (the one writable path)
```

### Antigravity: agy runs in its own unit, the feeder reads its file (SR-197, LLR-1730..LLR-1733, IF-093)

The source is unlike every other: the feeder never asks the vendor. `agy` must
write `~/.gemini` (its state, and its token when it refreshes), which the
feeder's sandbox forbids and SR-021 keeps the feeder away from, so a collector
unit runs it every five minutes and the feeder reads what it left every minute.
What is worth reading here is where the gauge's stamp comes from (the
collector's read, never the feeder's clock), what never crosses from agy to the
file (its stderr, which on a dead login is a live sign-in link), and the two
ways a login shows as dead.

```mermaid
sequenceDiagram
    autonumber
    participant C as homehub-antigravity-usage (5 min; collector, LLR-1730/1731)
    participant G as agy -p /usage (as the AI account, IF-093)
    participant U as /var/lib/homehub-ai-antigravity/usage.json
    participant F as ai_usage_feeder read_antigravity (1 min, LLR-1732)
    participant N as NagLight /api/feed (IF-013)

    Note over C: ExecCondition gates: no /usr/local/bin/agy or no login file<br/>-> a quiet SKIP, the unit is not failed
    C->>G: argv fixed, stdin /dev/null, AGY_CLI_* controls, 90 s bound
    alt signed in
        G-->>C: exit 0, {status SUCCESS, command.data.groups[]}
        C->>U: {schema 1, observed_at, outcome ok, usage: command.data} (0600, rename)
    else dead login
        G-->>C: exit 1 after 60 s, {status ERROR}, stderr: a fresh OAuth URL
        Note over C: stderr searched for one line and DROPPED
        C->>U: {outcome auth, detail: a fixed string, usage null}
    end
    F->>F: lstat the login file (never opened)
    alt no login file
        F->>F: no usage.json -> PendingState "login owed"<br/>usage.json present -> AuthFailure (the login was removed;<br/>definitive: the house rule, >= 2 reads over >= 600 s)
    else login present
        F->>U: read (<= 256 KB), schema 1, observed_at not future, age <= 960 s
        alt outcome ok
            F->>N: five gauges by bucket ID, value = remaining x 100,<br/>observed_at = the COLLECTOR's stamp
            Note over F,N: a missing or refused bucket: that gauge alone goes<br/>down the unavailable path, never 0 % or 100 %
        else outcome auth
            F->>F: AuthFailure counted ONCE per collector run (observed_last in the schedule)
            Note over F: CONFIRMED only at >= 3 CONSECUTIVE distinct auth runs spanning >= 900 s;<br/>any distinct ok or error run restarts the count (OBSERVED_AUTH_CONFIRM_*)
            F->>N: last real reading at its stamp, then the stale-on-arrival body
        else error / stale / malformed
            F->>N: last real readings at their ORIGINAL stamps (plain failure)
        end
    end
```

### One weight cycle: where the goal comes from, and the two different refusals (SR-022, LLR-006, IF-014)

The registry rows make this look like the AI-usage cycle with one source
instead of three. It is not, and the difference is the whole block. TWO things
can be missing here, they are not the same kind of missing, and they must not
produce the same outcome. A missing SOURCE posts an unavailable gauge, because
the panel has to say "we do not know what you weigh" rather than leave a hole
where a bar belongs. A missing GOAL posts NOTHING, because the target line IS
the goal — NagLight refuses a gauge without a target, and the only way to
satisfy it would be to invent one and then colour a real body weight green or
red against a number nobody chose.

The second thing worth reading as a diagram is where the goal comes from: NOT
from this box. It is read out of the user's own definitions, the same files the
Drive sync keeps in step, which is what NagLight's weight-goal need means by "so it syncs like
everything else".

```mermaid
sequenceDiagram
    autonumber
    participant T as systemd timer (15 min)
    participant W as weight_feeder (SR-022)
    participant D as the user's definitions/ (read-only bind)
    participant G as Google Health v4 (parsed from a REAL body, 2026-09-09)
    participant S as state file (the ONE writable path)
    participant N as NagLight /api/feed (IF-014)

    T->>W: start (oneshot, as its own dedicated account)
    W->>W: resolve_enabled / resolve_identity / resolve_feed_url
    Note over W: a blank identity or an off-box destination<br/>REFUSES here - it never defaults
    W->>D: read the `weigh-in` item's `target` + `unit` (WEIGHT_ITEM_*)
    alt no goal declared
        D--xW: GoalMissing
        W->>W: exit 2, naming the item to put the target on
        Note over N: NOTHING IS POSTED. The target line IS the goal;<br/>inventing one would draw a 50 lb bar<br/>around a number nobody chose
    else goal 170 lb, unit lb
        D-->>W: 170
        W->>G: refresh the token, then GET /v4/users/me/dataTypes/weight/dataPoints<br/>through vendor_opener: no redirect, no proxy
        alt 200 with data points
            G-->>W: dataPoints[] -> the LATEST by physicalTime<br/>weightGrams / 453.59237 = lb; observed_at = physicalTime
            Note over W: civilTime is a DIFFERENT DAY from physicalTime<br/>(20:24 Mon local = 01:24 Tue UTC). A future check-off<br/>must use civil_date, never observed_at
            W->>N: value 176.0, target 170, observed_at = when it was TRUE
            W->>S: store the weight and the stamp - nothing else
        else 200 with NO data points (nothing logged yet), 401, or a body we do not recognise
            G--xW: NoWeightYet / SourceFailure - never a number
            Note over W: only the status code and our own words are journalled:<br/>never the token, never the body, never the user id
            W->>S: read the last-known reading, VALIDATED at the door
            alt a previous reading exists and is credible
                S-->>W: 191.4 lb, observed_at = when it was TRUE
                W->>N: value 191.4, target 170, that ORIGINAL stamp<br/>through feed_opener: no proxy, no redirect, peer re-checked
            else nothing has ever been read, or what is stored cannot be true
                W->>N: value 0, target 170, NO observed_at at all
                Note over S: -500 lb, 100000 lb or a FUTURE stamp is corruption,<br/>and corruption is not history
            end
            Note over N: stale by NagLight's own static 7-day horizon -><br/>"unavailable", never a green gauge.<br/>The 0 is unreachable as a displayed reading
            W->>S: NOT written - a failed read must not decay the stamp
        end
    end
```

### One `/v1/ask` request, and every refusal on the way (SR-019, LLR-002, LLR-004, IF-011)

The four containments A40 ratified are **refusals in the request path**, not
lines in a unit file, and this is the order they fire in. Read it for what a
caller *cannot* make happen: it cannot reach the service from the LAN, cannot
name a route nobody enabled, cannot choose the model or the depth, cannot get
an unconstrained answer, cannot make the session start anywhere real, and
cannot make the box run more than one of them at a time.

**Read the startup half with the 2026-09-09 cross-review in mind.** Each of
those refusals used to check that a *string was present*; every one of them now
checks an *identity*. The account is the process's own effective account, not a
configured name; the template is validated against the pinned executable's
declared vocabulary, not searched for bad flags; and "the docker bridge" is an
address a bridge interface is carrying, not a /12 that also contains household
LANs.

```mermaid
sequenceDiagram
    autonumber
    participant Op as Owner (once, over RDP)
    participant Sys as systemd
    participant Svc as ai_cli_service (as homehub-ai)
    participant Caller as an on-box caller
    participant CLI as claude -p (child)

    Note over Op,Svc: SR-019 — setup-ai-cli.sh created homehub-ai with no sudo;<br/>the Owner signed the CLI in as THAT account, so the credential<br/>lives where the service runs and nowhere else.
    Op->>Svc: claude setup-token (~homehub-ai/.claude, 0600)

    Sys->>Svc: ExecStartPre --check (runs as the unit's User=)
    Svc->>Svc: assert_effective_account: configured account != the account I AM -> REFUSE (V2)
    Svc->>Svc: assert_service_account: hub/root, sudo group, sudoers rule -> REFUSE<br/>(#include followed; an unreadable include -> REFUSE to certify)
    Svc->>Svc: resolve_bind: not loopback and not an address a docker bridge CARRIES -> REFUSE (V3)
    Svc->>Svc: assert_safe_template x every enabled route: argv[0] not the pinned CLI,<br/>an undeclared or duplicated flag, a wrong-valued flag, an Env key outside<br/>the allow-list -> REFUSE (V1)
    Sys->>Svc: ExecStart (binds 127.0.0.1 only; AF_INET6 if the address is IPv6)

    Caller->>Svc: POST /v1/ask {route, schema, messages}
    alt no/oversized Content-Length
        Svc-->>Caller: 411 / 413 - refused BEFORE the body is read (LLR-004)
    else route not in routes-enabled
        Svc-->>Caller: 403 + the allowed ids
    else no schema
        Svc-->>Caller: 400 - an unconstrained answer is not offered
    else route cooling (RouteGate, one lock)
        Svc-->>Caller: 429 {status:cooling, reason:success-pacing|failure-backoff,<br/>retry_after_seconds, retry_at} + Retry-After
    else route already in flight (same lock, same instant)
        Svc-->>Caller: 429 {status:running, reason:in-flight,<br/>retry_after_seconds = the pacing FLOOR, no retry_at}
    else the box is at AI_CLI_MAX_CONCURRENT
        Svc-->>Caller: 503 {status:busy, reason:at-capacity} - no retry hint to invent
    else accepted
        Svc->>Svc: request_scratch -> a fresh 0700 mkdtemp dir (LLR-002)
        Svc->>Svc: build_argv - model+effort from the ROW, never the request;<br/>argv[0] resolved on AI_CLI_BIN_PATH; the schema flag appended
        Svc->>CLI: spawn in that dir, in its OWN process group; prompt on STDIN (never argv)
        Note over CLI: read-only tool use: --permission-mode plan,<br/>--disallowedTools Bash,Write,Edit,...
        CLI-->>Svc: structured transcript (or a timeout -> kill the GROUP)
        Svc->>Svc: rmtree the scratch dir (every exit path, timeout included;<br/>a failed removal is reported, not swallowed)
        alt a genuine result: type=result, not is_error, result not null
            Svc->>Svc: gate.release(ok) - the row cools briefly even on success
            Svc-->>Caller: 200 {route, result, raw}
        else exit 0 but no result object
            Svc->>Svc: gate.release(fail) - the row cools for the full backoff
            Svc-->>Caller: 502 - assert the artifact, not the exit code
        end
    end
```

### One occupancy tick, and the three states it must not collapse (SR-020, LLR-003, IF-012)

This is the flow the block exists to make reviewable, because the wrong version
of it is easy to draw and hard to spot: **two** presence tests, one next to the
backlight and one next to the suspend. There is only one, `decide()`, and it
returns both halves at once. Everything the tick does afterwards is applying
that record.

Read it for what CANNOT happen: the panel cannot suspend inside the on-period at
any absence length; it cannot suspend on an absence it did not positively
observe; it cannot suspend without an RTC alarm that has been READ BACK, on
either path; and it cannot suspend having failed to go dark.

Four of those are the cross-review's findings, and each one is a place the tick
now refuses rather than proceeds. The absence clock is part of the record for
the same reason both halves of the decision are: it is the one input that makes
a suspend reachable, so a shell running it on its own rule would be a second
decider — and the rule it got wrong is that the timeout is time spent OUTSIDE
the on-period, which is why the clock is cleared for every minute inside it.

```mermaid
sequenceDiagram
    autonumber
    participant Shell as panel shell (OfficeWallNaglight)
    participant Sock as wall-sensors.sock
    participant File as WALL_PRESENCE_FILE
    participant Tmr as wall-occupancy.timer (1 min)
    participant Sh as wall-sleep.sh occupancy
    participant Dec as wall-occupancy.py decide()
    participant HW as backlight / rtcwake / suspend

    Note over Shell,Sock: IF-012 (SR-020, LLR-003) - only the PANEL uid may open the sensor socket<br/>(SO_PEERCRED), so the root power path is never a second client.
    Shell->>Sock: status
    Sock-->>Shell: presence + attention + bluetooth
    Shell->>File: {schemaVersion:1, presence, observedAt, ttlMs}

    Tmr->>Sh: ExecStart
    alt WALL_ABSENCE_ENABLED=false
        Sh-->>Tmr: exit 0 - nothing read, nothing written<br/>(the SLEEP_START=22:00 schedule stands unchanged)
    else enabled
        Sh->>Dec: now, minute-of-day, absent_since, the knobs
        Dec->>File: read_presence
        alt missing / unreadable / bad JSON / wrong version / stale / future
            File-->>Dec: PRESENT (fail safe - absence is never inferred)
        else fresh and positively "absent"
            File-->>Dec: ABSENT
        end
        Dec->>Dec: parse_absent_since - a truncated or future clock is NOT an epoch
        Dec-->>Sh: ONE record {backlight, power, on_period, absence_clock, RTC_WAKE=SLEEP_END}
        Sh->>Sh: absence clock on /run - start / restart / clear, as the record says<br/>(CLEARED inside the on-period, so the hour is an hour spent outside it)
        Sh->>HW: backlight_set <the record's backlight>, and READ IT BACK
        alt power=suspend (absent >= timeout AND outside the on-period)
            alt the backlight did not actually go off
                Sh-->>Tmr: NO suspend - lit AND unreachable is the one outcome forbidden
            end
            Sh->>HW: rtcwake -m no -u|-l -t <next local occurrence of SLEEP_END><br/>(the frame from timedatectl/adjtime; the day from the calendar, not +86400)
            Sh->>HW: read /sys/class/rtc/rtc0/wakealarm back
            alt the alarm is really programmed
                Sh->>HW: systemctl suspend
            else cannot arm, or exits 0 having programmed nothing (SN-013)
                Sh->>HW: backlight off only - a reachable panel beats a dark one
            end
        else power=stay
            Note over Sh,HW: present, or inside the on-period. NOTHING suspended,<br/>so the next walk-in is a backlight write and not a resume.
        end
    end
```

### The panel's single log store and low-disk alarm (SR-083, LLR-1140, LLR-1141)

Firstboot leaves one log store, journald, under an explicit cap; rsyslog and
syslog.socket are masked, so nothing writes the uncapped /var/log/syslog. The
alarm on the timer lane READS and REPORTS, it never deletes anything, and when
it cannot measure it says so and lets the status file go stale rather than
writing a reassuring one.

```mermaid
sequenceDiagram
    autonumber
    participant FB as wall-firstboot.sh step 8f
    participant RS as rsyslog.service + syslog.socket
    participant JD as systemd-journald (10-wall-cap.conf)
    participant DT as wall-disk-check.timer (15 min)
    participant DC as wall-disk-check.py
    participant S as /run/wall-disk/status.json

    FB->>RS: disable rsyslog (unless already masked), mask --now both (SR-083, LLR-1140)
    FB->>RS: is-active? either still active is a failed step, firstboot continues
    FB->>JD: install the cap; restart only if the drop-in changed
    FB->>DT: enable_unit, restart, is-active (LLR-1141)
    DT->>DC: ExecStart, WALL_DISK_MEDIA_PATH from /etc/wall-panel/wall-disk.env
    DC->>DC: df on / and the media cache; drop a path whose mount was already seen
    alt df failed or its output did not parse
        DC->>JD: <4> wall-disk: ERROR ...
        Note over DC,S: exit 1, previous file untouched, it goes stale after ttlMs
    else measured
        DC->>JD: <4> LOW or <6> ok, one line per mount<br/>(LOW = Avail below min(10 % of size, 5 GB))
        DC->>S: replace atomically {observedAt, ttlMs 30 min, low, mounts[]}
    end
```

### The power button asks before it shuts down (SR-093, SR-094, LLR-1180..1189, IF-067)

OfficeWallNaglight WSN-098, ruled 2026-10-22: one press warns, a second within
5 s shuts down. logind is kept off the key by a `handle-power-key` block
inhibitor that the unit's `systemd-inhibit` wrapper takes BEFORE the daemon
starts and that dies with it, so a dead guard returns the button to logind's
one-press power-off rather than leaving it dead. The press path never waits:
the display wake and every alert run off it, and the kiosk's warning is
display only. Whether the kiosk painted is learned from its acknowledgement,
and its absence changes nothing but the journal.

```mermaid
sequenceDiagram
    autonumber
    participant K as kernel (event0, event4 "Power Button")
    participant L as systemd-logind
    participant I as systemd-inhibit (handle-power-key, block)
    participant D as wall-power-button.py
    participant S as /run/wall-power-button/state.json
    participant P as wall-sleep.sh power-button-wake
    participant E as kiosk (Electron host)

    I->>L: Inhibit handle-power-key (SR-093, LLR-1186)
    I->>D: run as child; the lock lives as long as this process
    D->>S: idle (start document, LLR-1183)
    K->>L: KEY_POWER press
    L->>L: inhibited, so no power-off
    K->>D: KEY_POWER 1 then 0 (same instant); echo on the other node within 150 ms is dropped (LLR-1182);<br/>waiting input is read before the window is allowed to expire
    D->>S: armed {seq, deadline = now + 5 s} (LLR-1181, IF-067)
    par off the press path
        D->>P: power-button-wake (thread; lock, stamp, 6 s hold on every backlight-off, light only if dark, LLR-1185)
    and
        E->>S: watch / poll
        E->>E: full-screen flashing warning + countdown
        E->>E: write {seq} to /run/wall-panel-renderer/power-warning-ack.json
    end
    alt no matching ack after 2 s
        D->>D: <4> ALERT power-button-kiosk-unavailable (SR-094)
        Note over D: off the press path: panel-alert, then homehub-alert.sh, then the hub's ntfy (LLR-1188)<br/>not delivered: the journal line is the alert
    end
    alt second counted press at or before the deadline
        D->>S: shutting-down
        D->>L: systemctl poweroff
    else deadline passes
        D->>S: idle; the next press warns again
    end
    Note over I,D: any exit of either process drops the inhibitor;<br/>logind's default holds the button until Restart=always (2 s)
```

### A meeting recorded both ways, only while the indicator is on the glass (SR-108..SR-111, LLR-1240..1252)

OfficeWallNaglight WSN-097, ruled 2026-10-22 (HomeHub open-items A69): the panel
control and a Bluetooth call for the dev PC both start a recording; an indicator
is on the glass whenever capture runs. The recorder captures only while the
kiosk's beats keep arriving, so every failure of the kiosk -- a crash, a frozen
compositor, a dark screen -- stops the capture by doing nothing. The files leave
the panel only when the hub pulls them, and are deleted there only after the hub
holds the same bytes under their final name.

```mermaid
sequenceDiagram
    autonumber
    participant C as wall-bt-call (call-state.json)
    participant K as kiosk (Electron host + page)
    participant R as wall-meeting-recorder.py
    participant F as ffmpeg (mic_selected + bus_monitor)
    participant S as panel spool (ready/)
    participant H as homehub-meeting-pull (hub)
    participant V as /srv/scratch/meetings

    alt the panel control
        K->>R: meeting-request.json {id, start} (acted on once, under 30 s old; LLR-1241)
    else a call from a listed gateway
        C->>R: state call, since S (fresh under 30 s; LLR-1240)
    end
    R->>K: state.json indicator true, seq N, phase waiting (LLR-1245)
    loop every 500 ms while the indicator is painted, topmost, on a lit screen, clear of Pandora
        K->>R: meeting-indicator-ack.json {seq N, beat} (two frames after paint)
    end
    R->>F: start: -fs = room - 256 KiB, -t = max minutes (LLR-1242, LLR-1243)
    F->>S: recording/meeting-UTC.opus (left near, right far; every packet flushed)
    alt beats stop (kiosk gone, dark, frozen)
        R->>F: SIGINT within 2 s of the indicator leaving the glass; SIGKILL after 0.4 s
        R->>S: finalise into ready/ + .sha256 (LLR-1244)
        Note over R: idle; the call is not re-triggered until it ends (a restart remembers it)
    else stop, the call ends, -fs or -t reached, or ffmpeg dies
        R->>F: stop (or it has ended)
        R->>S: finalise into ready/ + .sha256
    end
    loop every 2 min on the hub (MEETING_PULL_ENABLED)
        H->>H: scratch guard (W4 IF-071), and again before every new file
        H->>S: ssh forced command: list, get NAME (hashing as it streams)
        alt size and sha256 match
            H->>V: .incoming/NAME.part, fsync, rename to YYYY-MM-DD/NAME
            H->>S: ack NAME SHA256: deleted only if the panel's own hash matches (LLR-1247, LLR-1249)
        else short, oversize or mismatched
            H->>H: remove the part; the panel keeps its copy; retried next run
        end
        H->>S: report ok, or full (no room / EDQUOT): the kiosk can then say both are full
    end
    Note over V: hourly retention: older than 14 days, then the oldest above 90 % of the 2 GiB quota (LLR-1252)
```

### One OtterTube download run, guarded before every container (SR-113, SR-114, SR-116, LLR-1269, LLR-1270, LLR-1268, LLR-1273, LLR-1280, LLR-1281, LLR-1282, LLR-1283)

The daily timer starts the oneshot unit; systemd will not start it without the
scratch mount, and stops it the moment the mount goes. Each list item is its
own container, so the scratch guard runs before every download, and a present
item (one with its completion marker) costs nothing. The first EDQUOT or ENOSPC
ends the run where it stands. A container that outlives its client is removed
before anything else runs. A refusal ends all work on the volume, work/'s
cleanup included, and every later cleanup of work/ first checks the volume is
still ours (a write probe failing only because the budget is full does not
count: freeing space is the point of the quota stop).

```mermaid
sequenceDiagram
    participant T as homehub-ottertube-download.timer
    participant U as download unit (no CAP_SYS_RESOURCE)
    participant R as ottertube.py run
    participant G as scratch guard
    participant Y as ottertube-ytdl-sub (one per item)
    participant I as ottertube-indexer
    T->>U: 01:20 (BindsTo srv-scratch.mount)
    U->>G: ExecStartPre guard --writer ottertube
    U->>R: run
    R->>G: before the run
    R->>R: validate list (SR-114) - refuse: alert, exit 2
    loop every item without its completion marker
        R->>G: before this item (skipped for media left unchecked: checked in place)
        alt guard refuses
            R-->>U: alert ottertube-guard, exit 76 (work/ left as it is: nothing more on a refused volume)
        end
        R->>Y: compose run --rm (one-item subscription)
        Y-->>R: output, exit
        alt client exit not 0 (timeout among them)
            R->>R: docker rm -f, inspect until gone - not gone: alert ottertube-container, exit 1
        end
        alt EDQUOT / ENOSPC in output
            R->>G: identity before emptying work/ (a full budget passes; refuses: work/ and last-run left as they are)
            R->>R: empty work/, last-run quota
            R-->>U: alert ottertube-quota, exit 75
        end
        R->>Y: ffprobe height (over 480p: discard)
        R->>R: title and thumbnail from the list, then the .ok marker
    end
    R->>R: prune what the list no longer names
    R->>G: before approved.json and the indexer
    R->>I: build-catalog --require-hardlink (--allow-shrink only when the list shrank)
    I-->>R: catalog.json + hard-linked publication
    R->>R: logs/last-run.json
    R->>G: identity before emptying work/ (refuses: left for the next run, after its guard)
```

### One memory episode on the hub: kill, reboot, hand-off (SR-050, SR-051, LLR-999, LLR-1000, LLR-1002)

The supervisor's main thread never waits on a disk, journald or D-Bus; it only
appends to queues. The action thread may hang in a subprocess and the two
telemetry threads may hang for ever, and neither stops the petting or the
120 s escalation. Design: HomeHub `HUB_HANG_WATCHDOG_DESIGN_2026-10-05.md`.

```mermaid
sequenceDiagram
    %% Renders SR-050, SR-051, LLR-998, LLR-999, LLR-1000, LLR-1002, LLR-1008
    participant K as kernel (PSI, cgroupfs, /dev/watchdog0, /dev/kmsg)
    participant M as main thread (SCHED_RR 1)
    participant A as action thread
    participant T as telemetry x2 (drop-oldest)
    participant S as systemd / Docker
    loop every 5 s (CLOCK_MONOTONIC)
        M->>K: read memory PSI full avg10, meminfo
        M->>K: WDIOC_KEEPALIVE (full tier, unless escalated)
        M-->>T: append journal line (never waits)
    end
    Note over M: 120 s open, >= 75 % of MEASURED samples pressured,<br/>budget left (gaps are never measured pressure)
    M->>K: write 1 to docker-<id>.scope/cgroup.kill
    M->>K: /dev/kmsg "kill target=..." (non-blocking)
    M-->>T: evidence file (samples already in memory)
    M->>K: cgroup.events: populated 0 within 10 s?
    M-->>A: append reconcile (deduplicated)
    A->>S: docker inspect (20 s) - ghost? rm -f / restart
    A-->>M: result (Docker silent: retried in 60 s, nothing waits)
    Note over M: episode still open 600 s after t0 (kills never reset t0)
    M->>K: write /run/homehub-recovery/intent (tmpfs)
    M-->>A: append reboot (once, never re-queued)
    A->>S: systemctl reboot (30 s)
    alt SIGTERM arrives (normal reboot)
        S->>M: SIGTERM (no disarm file for this boot+invocation)
        M->>K: SETTIMEOUT 300, keepalive, close WITHOUT magic close
        Note over S,K: services stop under the 300 s timer; the stamp unit writes<br/>the intent to disk after Docker; systemd-shutdown takes the<br/>device with RebootWatchdogSec=300s
    else no SIGTERM within 120 s (action thread hung, or reboot refused)
        M->>M: stop petting
        K->>K: board reset within 60 s (L4); next boot counts it
    end
```

### A liveness incident on the hub: one bundle, then one alert (SR-089, SR-085, LLR-1160, LLR-1161, LLR-1163, LLR-1148)

The probe and the bundle never act: nothing here restarts, stops or kills. The
bundle is written BEFORE the alert, so the evidence exists even if ntfy is the
thing that is down, and an alert ntfy did not take is retried by the next run.

```mermaid
sequenceDiagram
    %% Renders SR-089, SR-085, LLR-1159, LLR-1160, LLR-1161, LLR-1163, LLR-1148, LLR-1147
    participant T as homehub-liveness.timer (60 s)
    participant L as homehub-liveness.py
    participant X as Technitium / Caddy / docker
    participant E as homehub_evidence.capture
    participant H as homehub-alert.sh
    participant N as ntfy
    loop every 60 s
        T->>L: start (oneshot, bounded)
        L->>X: DNS (3 s), HTTPS HEAD (5 s), docker ps (15 s)
        X-->>L: answers or timeouts
        L->>L: advance(): failures += 1 or reset
    end
    Note over L: third consecutive failed run: event "open"
    L->>E: capture(seq, plan, checks)
    E->>E: per-command timeout + process-group kill, 90 s deadline,<br/>file and bundle byte caps, redact every line
    E-->>L: manifest (complete or the items that failed)
    L->>H: fire "liveness" (urgent, failing checks, bundle path)
    H->>N: POST /homehub-alerts (bounded)
    alt delivered
        H-->>L: 0 (stamp written)
    else ntfy down
        H-->>L: 4 (journal ALERT NOT DELIVERED; next run retries)
    end
    Note over L: first fully passing run: event "close"
    L->>H: clear "liveness.clear" (default)
```

### Patching waits for a maintenance hold (SR-137, LLR-1411, LLR-1412, LLR-1413)

Two callers can restart a running service without anyone asking: the weekly
unattended upgrade and needrestart after any apt transaction. Both ask the same
guard first. What is skipped is a week's patch or a restart, never the
operation being protected; a guard that cannot answer turns the unit red instead
of guessing.

```mermaid
sequenceDiagram
    %% Renders SR-137, LLR-1411, LLR-1412, LLR-1413
    participant O as Operator
    participant T as apt-daily-upgrade.timer (Sun 02:30)
    participant S as apt-daily-upgrade.service
    participant G as homehub-maintenance-hold
    participant A as unattended-upgrade / apt
    participant R as needrestart (80-homehub-maintenance-hold.conf)
    opt anything the guard cannot recognise
        O->>G: hold NAME REASON (file in /run/homehub-maintenance-hold)
    end
    T->>S: start
    S->>G: ExecCondition: check
    G->>G: pgrep -x disk tools; systemctl list-units ext4-*, backups; hold files
    alt held, first skipped week (last upgrade within 10 days)
        G-->>S: exit 1 + every reason
        Note over S: skipped (not failed); next Sunday, or start by hand after release
    else held, second skipped week or later (older than 10 days; no stamp: counted from the first held run)
        G-->>S: exit 255 + every reason + the age
        Note over S: unit FAILED (red, so monitoring sees it); nothing installed
    else probe cannot answer
        G-->>S: exit 255
        Note over S: unit FAILED (red); nothing installed
    else clear
        G-->>S: exit 0
        S->>A: install upgrades
        A->>R: DPkg::Post-Invoke
        R->>G: check (again: an operation may have started since)
        alt exit 0
            R->>R: restart services that map an old library
        else not clear
            R->>R: override_rc / override_cont catch-all 0; EFFECTIVE mode forced to l<br/>(beats -r i and NEEDRESTART_MODE=i): restart nothing
        end
    end
    Note over O,R: a manual apt run reaches needrestart the same way and gets the same answer.<br/>NOT covered: a package's maintainer script restarting its own daemon.
```

### Weekly direct metrics archive (SR-124, LLR-1332)

The backup drive owns the cumulative archive outside the Library and FileBackup
store. See monitoring/README.md for file layout and operational details.

```mermaid
sequenceDiagram
    participant T as weekly timer
    participant C as homehub-metrics copy
    participant K as mountinfo and opened root
    participant S as system-disk logs
    participant B as backup-drive archive
    T->>C: Sunday 18:30 (SR-124)
    C->>K: validate mount and pin device (LLR-1332)
    alt missing mount or invalid destination
        C->>C: record skipped, write no archive files
    else usable backup mount
        C->>S: list closed, settled files
        loop changed files only
            C->>K: open root and directory hops on pinned device
            C->>B: write temp, fsync, atomic replace
        end
        C->>C: save copy status; never prune archive
    end
```

### The camera page: one request through the gate, and the straightened picture kept warm (SR-170..SR-174, LLR-1576, LLR-1577, LLR-1579, LLR-1586, LLR-1587, LLR-1590)

Built and shipped off; see camera-remote/README.md. Caddy is the only way in,
and the viewer has no port: Caddy reaches go2rtc's API on a unix socket. go2rtc
opens the relay (and, for door_flat, starts the straightening FFmpeg) when the
first consumer of a stream arrives and stops it after the last. In `always`
mode the warm unit is a consumer that never leaves, so the picture is already
running when a page asks.

```mermaid
sequenceDiagram
    participant B as phone browser (LAN or tailnet), or the panel (LAN)
    participant C as Caddy cameras.<domain>
    participant V as viewer go2rtc (unix socket)
    participant K as warm unit (always mode)
    participant F as FFmpeg v360 + h264_vaapi
    participant R as a relay (door LAN_IP:8554; living room its own port)
    Note over V: render refused unless LAN_CIDR passes the allow-list, the login is a bcrypt hash and the open range lies in the LAN (LLR-1579, LLR-1582, LLR-1590)
    opt CAMERA_VIEW_DOOR_FLAT_MODE=always (SR-174, LLR-1587)
        K->>V: /api/ws?src=door_flat, MSE; reads and drops; reconnects with backoff
        V->>F: exec: start (input: the 0600 ffconcat file, no URL in argv) (LLR-1577)
        F->>R: one consumer session with the relay login
        R-->>F: 1536x1536 H.264
        F-->>V: 960x540 H.264, MPEG-TS on stdout
    end
    B->>C: GET /
    C->>C: switch on? else 404; source in LAN_CIDR? else 403 (SR-171, LLR-1586)
    C->>C: basic_auth, the one shared login (SR-172); none or wrong: 401
    C-->>B: 302 /stream.html?src=door_flat&src=livingroom&mode=mse
    B->>C: GET /stream.html, /video-stream.js, /video-rtc.js
    C->>V: proxied (Authorization and cookies stripped; no login from the open range)
    B->>C: websocket /api/ws?src=door_flat (and ?src=livingroom)
    alt source in CAMERA_VIEW_DOOR_OPEN_CIDR (the LAN alone) and query exactly src=door or src=door_flat, or after the login query exactly src= one of door, door_flat, livingroom, livingroom-main
        C->>V: proxied (the open door: no login, the panel's way in; LLR-1590)
        opt on_demand and no consumer yet
            V->>F: exec: start (door_flat); door and the living room's are copied
            F->>R: one consumer session
        end
        V-->>B: fMP4 over MSE from the next keyframe
    else not the open door, and no login or a wrong one
        C-->>B: 401 (basic_auth, SR-172)
    else anything else after the login (absent, repeated, encoded, foreign, name=)
        C-->>B: 403
    end
    Note over V,R: last consumer gone (on_demand): FFmpeg and the relay session stop
```

### One pass of the hub voice listener: whether it may hear, and what leaves it (SR-163..SR-167, LLR-1535, LLR-1537, LLR-1539, LLR-1545)

Built and shipped off; it needs the Owner's ruling before it may read the room
(SR-163). See voice-listener/README.md. Three things run at once: the listener's
own loop, a watcher thread that asks MINI-SERV for its state, and the reader
container that decodes the relay's sound. The loop never waits on the other
two: a slow MINI-SERV delays arming, never the audio, and a post blocks the
loop only for one request and at most its 8 s deadline (the answer's reading
included), during which the sound that queues up is thrown away unheard. The
hold after a post is counted from the post's return.

```mermaid
sequenceDiagram
    participant W as peer watcher (thread)
    participant M as MINI-SERV action interface
    participant L as listener loop
    participant P as presence status file
    participant R as reader container (relay sound)
    participant G as gate, wake word, request
    W->>M: GET /v1/state every 5 s (LLR-1540)
    M-->>W: state, voice (two misses = unreachable)
    loop every pass
        L->>P: read presence (LLR-1534)
        L->>L: arm decision: hold, peer, presence (LLR-1535, SR-164)
        alt not armed
            L->>R: stop and remove (nothing of the room is read)
            L->>G: disarm: zero every buffer, new engine streams (SR-166)
        else armed
            L->>R: start if not running; read whole frames, never a backlog (LLR-1545)
            R-->>L: 16 kHz mono frames on a pipe
            L->>G: frame (LLR-1537)
            alt quiet, or the duty ceiling is spent
                G->>G: pre-roll only; the engine is not run (SR-165)
            else sound stands out
                G->>G: wake word on pre-roll then live frames
            end
            opt wake phrase, then a request that ended
                G->>G: speech-to-text; the audio is zeroed
                G->>M: POST /v1/utterance, same request_id on a retry, 8 s in all (LLR-1539, SR-167)
                M-->>G: outcome code, kept as a count only
                G-->>L: flush what queued up; hear nothing for the hold, from the post's return on
            end
        end
        L->>L: on a change of state: status file, feed line, journal (SR-169)
    end
```

### A tailnet client at a LAN-only site, and the exit node beside it (SR-175, LLR-1600, LLR-1601)

The hub's kernel decides what address a container sees. tailscaled marks every
packet it forwards from `tailscale0` and masquerades every marked packet in nat
POSTROUTING; Docker DNATs the published port into Caddy. The keep-source rule
sits in mangle POSTROUTING, which runs first, and clears the mark only on
packets leaving by a docker bridge. Proven against the real kernel in throwaway
namespaces (`stack/tailscale/tests/keep-source-netns.test.sh`, TC-1860); the
hub itself is the coordinator's deploy check.

```mermaid
sequenceDiagram
    participant P as phone (tailnet 100.x)
    participant F as hub filter FORWARD (ts-forward)
    participant M as hub mangle POSTROUTING (keep-source)
    participant N as hub nat POSTROUTING (ts-postrouting)
    participant C as Caddy (on a br- bridge)
    participant L as LAN host / internet (via eno1)
    P->>F: SYN to the hub's LAN address :443, DNATed to Caddy
    F->>F: mark 0x40000 (from tailscale0), ACCEPT
    F->>M: out br-<id>
    M->>M: -s 100.64.0.0/10 -o br-+ : clear 0x40000 (SR-175, LLR-1600)
    M->>N: mark clear, so no MASQUERADE
    N->>C: source still 100.x : @lan remote_ip {$LAN_CIDR} admits it
    C-->>P: reply via the bridge gateway (this host), table 52, tailscale0
    P->>F: exit-node or subnet-route traffic
    F->>M: out eno1
    M->>N: -o br-+ does not match, mark kept
    N->>L: MASQUERADE to the hub's LAN address (unchanged)
```
