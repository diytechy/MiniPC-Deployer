# Architecture (one page)

Owned by the **Software Engineer** hat. This is a **config/infra repo** — there
is no compiled product source, so the kit's *generated* code-map / dependency
diagram do not apply and the `arch-map` check is dropped (see
[status.md](status.md) constraints; ADOPTING.md §3). The overview below is the
hand-written source of truth for the deploy topology.

Related requirements: [stakeholder-needs.toml](requirements/stakeholder-needs.toml)
(SN-###) → [system-requirements.toml](requirements/system-requirements.toml)
(SR-###). The runtime flows that used to follow the design here are in
[runtime-flows.md](runtime-flows.md).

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
    caddy -->|"dns.admin via the admin bridge gateway"| tech
    backup["bash backup service<br/>(systemd timer)"] -.->|"wake (WoL) then cifs INGEST + volume: sources"| net
    backup -.->|"mirror network shares into"| lib[("library tree<br/>(on-box)")]
    lib -.->|"the client is pointed at chosen paths"| ice["IceDrive client<br/>(on-box, SR-015 session)"]
    ice -.->|syncs| cloud([IceDrive cloud])
    fa["finance-auditor<br/>(profile until FA G-Final)"] -.->|reads the ledger| sure["Sure<br/>(profile sure)"]
    caddy -->|"actual.admin (signed in)"| actual["Actual Budget<br/>(only if FINANCE_SERVICE=actual)"]
    fa -.->|"or reads this ledger"| actual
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
  Technitium console and, when it is the chosen finance service, Actual — is
  published on `127.0.0.1` only and reached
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
| `stack/autoinstall/kids/` | image target 3 — the kids kiosk: OtterTube under sway, TV mirror (`kids-outputs.sh`); hub-pushed signed builds (`kids-app-update.sh`, `kids-push.sh`, signed by `vmtest/make-kids-update.sh`) and a reinstall from its install-image partition (`kids-image.sh`, reinstall seed `vmtest/lib/kids_reinstall_seed.py`), SR-208/SR-209; built by `vmtest/export-ottertube.sh` + `build-repacked-iso.sh --target kids` (`vmtest/lib/kids.sh`) |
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
| [`stack/ottertube/`](../stack/ottertube/README.md) | SN-051: OtterTube on the hub (the video library RETIRED on the household hub 2026-12-03, HomeHub A77; the mechanism stays, off by default, and the site and update channel stay) - the daily per-item ytdl-sub run of the private curated list onto `/srv/scratch/ottertube`, OtterTube's own indexer (hard-linked publication), the read-only media server and Caddy's LAN-only OtterTube site (SR-113..SR-117, IF-072, IF-073); the site also serves the desktop app's signed update channel from `updates/` (SR-125, SR-127, IF-075), and the site and the library are switched separately (`OTTERTUBE_SITE_ENABLED`, empty following `OTTERTUBE_ENABLED`; SR-126) |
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

The module map, import graph and declared seams are no longer kept in this
file: they derive from the source tree and registries into the
PROJECT_STATE.html dashboard ("How (SW architecture)" tab). The runtime
flows moved to [runtime-flows.md](runtime-flows.md).
