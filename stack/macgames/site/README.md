# site/ - the macgames bundle (SR-179, SR-180)

Caddy serves this directory, read-only, at `https://macgames.<DOMAIN>/`
(docker-compose.yml mounts `./macgames/site` at `/srv/macgames`; the Caddyfile
block `macgames.{$DOMAIN}`). It is **LAN-only**, has **no login**, and the name
is **fixed** (OtterTube binds each add-on's saves to the origin, so a rename
would start every child's tiles empty).

It ships with this README only. The bundle is the Systemless browser-emulator
build of three classic-Mac games (ClockWerx, Delirium, Blobbo) that OtterTube
offers on its home screen. It is built on the dev PC and **delivered by hand**:
copy the archive over and extract it **into** this directory
(`sudo tar -xzf <archive> -C /opt/homehub/stack/macgames/site`). Never replace
the directory itself: that detaches Caddy's bind mount and Caddy goes on serving
a deleted directory with no error.

| URL | What | Headers |
|---|---|---|
| `/index.json`, `/index.json.sig` | the signed add-on list, the exact bytes that were signed | `Cache-Control: no-cache`, no `Content-Encoding` |
| `/clockwerx/`, `/delirium/`, `/blobbo/` | all three are `index.html`; the page picks the game from its path | `Cache-Control: no-cache` |
| everything else | the bundle's flat static files (wasm, scripts, `private/*.img`, ...) | none beyond the common ones |
| `/README.md` | this file: **404**, it is not part of the site | |

Every response on the LAN carries `Content-Security-Policy: frame-ancestors`
naming the two OtterTube origins the bundle was packaged for (it must equal
`frame_ancestors` in the bundle's `ottertube-link.json`),
`Cross-Origin-Opener-Policy: same-origin`, `Cross-Origin-Embedder-Policy:
credentialless` and `X-Content-Type-Options: nosniff`. There is no `encode` (the
signature covers `index.json`'s exact bytes) and no `browse`.

## The disk images are the Owner's personal copies

`private/*.img` inside the bundle are never public, never in git, never in the
ISO or an image export, never on a share and never in the config backups.
Everything in this directory except this README is gitignored (`.gitignore`),
the ISO and `deploy_stack.py` are built with `git archive` (tracked files only),
and the directory is on no `BACKUP_SOURCES` entry and no share. The dev PC keeps
the payload; after a reimage this directory is back to this README and the
archive is sent again.

## The knob

`MACGAMES_SITE_ENABLED` (`stack/.env.example`), exactly `true` = on, anything
else and unset = off. Off, Caddy answers 404 to every request, and
`provision-technitium.sh` creates no DNS record; a record made while the site was
on stays until removed by hand (it points at the hub, which answers 404). On
with no payload delivered yet,
every file answers 404, which is the honest state. **Rollback:** set the knob to
anything but `true` and recreate caddy
(`docker compose up -d --no-deps --force-recreate caddy`); leave the payload.
