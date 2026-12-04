# Frigate trial code review — 2026-12-03

HomeHub WI-211. Reviewed `f74df92`, `7bc3981`, and `43cf2af` on the merged `codex_online` checkout against the Frigate trial plan and storage map §3c. The review used the checked-in implementation and tagged upstream source for image behavior. Nothing ran against the live hub. The Owner owns the seven-day Phase 1 review, the Phase 2 decision, and promotion or removal.

## Findings

- **F1 · Blocker · Certain for a Frigate admin session.** [homehub_frigate.py:71](../../stack/frigate/homehub_frigate.py#L71), [Caddyfile:627](../../stack/caddy/Caddyfile#L627) — The generated config contains the upstream camera credentials reused by the relays. Frigate 0.18.3 serves that config and its raw FFmpeg paths through admin-only APIs, and port 5000 gives Caddy-proxied sessions the Frigate admin role. The ordinary config endpoint's masking also assumes a restricted username alphabet that our renderer does not enforce. Frigate's in-container log download reads raw service logs independently of Docker's logging driver and the journal filter. Keep camera credentials in the existing relays, give Frigate a camera-independent relay identity or an isolated credential-free ingress, and suppress raw config and log access on the review surface. Verify with synthetic credentials before expanding the trial or promoting. [Frigate 0.18.3 config APIs](https://github.com/blakeblackshear/frigate/blob/v0.18.3/frigate/api/app.py#L444-L486), [log API](https://github.com/blakeblackshear/frigate/blob/v0.18.3/frigate/api/app.py#L1034-L1103), [upstream masking](https://github.com/blakeblackshear/frigate/blob/v0.18.3/frigate/const.py#L100-L102).
- **F2 · Blocker for promotion · Certain from the host and reachable admin-network peers.** [docker-compose.yml:1495](../../stack/docker-compose.yml#L1495), [docker-compose.yml:2610](../../stack/docker-compose.yml#L2610) — Requests to the named Caddy site require the LAN matcher and admin login. The loopback publish provides direct host access, and other workloads on the shared admin bridge, some also on the default bridge, can reach the unauthenticated Frigate port directly. Compose publishes no LAN-address, RTSP or WebRTC port. Older Docker engines also have a documented LAN reachability caveat for loopback publishes. Before promotion, require authenticated access on the backend or isolate it to Caddy and authorize host access separately. Verify the deployed engine version and network paths. [Frigate role enforcement](https://docs.frigate.video/configuration/authentication/#role-enforcement), [Docker port publishing](https://docs.docker.com/engine/network/port-publishing/).
- **F3 · Should-fix · Likely for supported passwords that need percent-encoding with a conventional username.** [homehub_frigate.py:71](../../stack/frigate/homehub_frigate.py#L71), [test_frigate.py:268](../../tests/test_frigate.py#L268) — The renderer percent-encodes the password and Frigate 0.18.3 applies its own encoder when building the FFmpeg command. A relay can reject the resulting double-encoded password while the container stays up. Verify that the effective FFmpeg credential is encoded exactly once, or issue a dedicated URL-safe relay credential as in F1. [Frigate FFmpeg command construction](https://github.com/blakeblackshear/frigate/blob/v0.18.3/frigate/config/camera/camera.py#L316-L322), [Frigate escaping](https://github.com/blakeblackshear/frigate/blob/v0.18.3/frigate/util/builtin.py#L109-L119).
- **F4 · Should-fix · Conditional on log format or a credential rotation during startup.** [homehub_frigate.py:505](../../stack/frigate/homehub_frigate.py#L505), [homehub-frigate.service:25](../../stack/frigate/homehub-frigate.service#L25), [door_relay.py:388](../../stack/door/door_relay.py#L388) — Attached output masks standard inline RTSP userinfo, literal and canonical percent-encoded secrets, and Basic credentials. A whole URL encoded as a field, alternate percent escapes, or a standalone field derived from the effective FFmpeg path can escape those exact substitutions. The wrapper also rereads the environment after rendering, so it can redact a different credential set than the container uses. Use one validated startup snapshot and suppress unstructured credential-bearing logs or redact their parsed fields before emission. Verify variants with synthetic values.
- **F5 · Blocker for promotion · Uncommon, requires a path or mount change during start or a mismatched effective Compose configuration.** [homehub_frigate.py:143](../../stack/frigate/homehub_frigate.py#L143), [homehub-frigate.service:24](../../stack/frigate/homehub-frigate.service#L24), [docker-compose.yml:1509](../../stack/docker-compose.yml#L1509) — With the drive absent at startup, systemd's mount dependencies and the identity guard refuse start, and Docker will not create a missing bind source. The fd protects the provisioning calls while open. Docker resolves the configurable pathname later, after the fd is closed, so an already-existing directory revealed by unmount or a different effective bind source can put footage outside the verified project, including on the root filesystem. An established bind stays on its original filesystem when the host mount detaches. Bind from the verified mount and entry, make mount identity a start-time invariant, and reject mismatched Compose sources. Include custom-root collisions with MediaArr in that validation.
- **F6 · Should-fix · Conditional on concurrent writers, changing limits, or enable/disable transitions.** [homehub_frigate.py:244](../../stack/frigate/homehub_frigate.py#L244), [homehub_media_arr.py:160](../../stack/media-arr/homehub_media_arr.py#L160), [firstboot.sh:789](../../stack/autoinstall/firstboot.sh#L789) — Both formulas clamp each reservation and the result at zero. Frigate reserves Clips 7105, Training 7106, enabled MediaArr 7107 and the 2% floor. MediaArr reserves the larger of the enabled Frigate cap and its existing 7108 limit, less usage. Neither takes a consistent snapshot across available blocks, sibling usage and quota writes. A sibling can consume blocks after the free-space sample and appear to need a smaller reserve, or a disabled-in-config writer can still run while its reservation is dropped. At zero the ensure refuses and an existing limit remains in effect. Coordinate quota changes under one lock and one enabled/running-state policy, take conservative space samples, and reconcile or stop writers before releasing reservations.
- **F7 · Should-fix · Conditional on storage drift or xattr errors.** [homehub_frigate.py:190](../../stack/frigate/homehub_frigate.py#L190), [homehub_frigate.py:273](../../stack/frigate/homehub_frigate.py#L273) — Each successful normal start reapplies root:root 0750 and strips access/default ACLs on the top-level directory. The ACL check treats every read error as absence. The guard trusts an initialized root's descendants and accepts any nonzero hard limit, even one above the configured cap. The expected 7108 limit bounds new allocations on correctly inherited files via ext4 and the dropped quota-bypass capability. Fail closed on unexpected xattr errors, verify the tree's project and mount consistency on adoption, and require guard/status to enforce the configured upper bound.
- **F8 · Should-fix · Likely on a firstboot rerun that changes settings for a running trial.** [firstboot.sh:2175](../../stack/autoinstall/firstboot.sh#L2175), [restore-volumes.sh:253](../../stack/provision/restore-volumes.sh#L253) — Restore now skips Compose creation for an existing volume and its default table omits Frigate. The bulk firstboot start drops the guarded profiles. A subsequent `systemctl start` on the active Frigate unit keeps the old render, container and device mapping, so updated camera selection or retention can remain unapplied while the unit is active. Detect effective Frigate changes, then queue a guarded restart after firstboot completes and verify that the new config is being used.
- **F9 · Should-fix · Likely whenever recording fails but Frigate or the attached Compose process remains running.** [homehub-frigate.service:12](../../stack/frigate/homehub-frigate.service#L12), [homehub-frigate.service:28](../../stack/frigate/homehub-frigate.service#L28) — The unit tracks the attached Compose command. A container exit can trigger a restart, but the service can read active during relay failure, safe mode, or a storage failure that leaves the app alive. A mount still reported active can hide a dead or read-only filesystem. Monitor recording freshness and writable storage independently, with bounded recovery when the failure is recoverable. Include a real unmount/remount test for the reverse mount dependency that queues the service when the mount starts again.
- **F10 · Should-fix · Conditional on persistent prerequisite failures, a hung helper, or Docker being unavailable during stop.** [homehub-frigate.service:23](../../stack/frigate/homehub-frigate.service#L23), [homehub-frigate.service:27](../../stack/frigate/homehub-frigate.service#L27) — The MediaArr pre-step ignores an ordinary nonzero exit, but a hang can consume the unit's start timeout. On systemd 254+ the retry interval goes from 15 to at most 300 seconds and has no terminal state for permanent failures. The unit requests a graceful Compose stop and then force-removal, whose failure is ignored, so cleanup remains unconfirmed when the daemon is unavailable. Bound the MediaArr pre-step independently, define how to report permanent failures, and verify container removal and mount recovery across a daemon outage.
- **F11 · Should-fix for promotion · Likely over a longer run with heavy motion or accumulated exports.** [homehub_frigate.py:418](../../stack/frigate/homehub_frigate.py#L418), [docker-compose.yml:1503](../../stack/docker-compose.yml#L1503) — The fixed 0.18 schema sets motion retention to three days and event/snapshot retention to fourteen by default, with the unsupported package label removed. Days are no byte guarantee. The quota can force earlier recording cleanup or write failures, and exports share the project with rolling data. Frigate's early cleanup uses recording-directory free space, which ext4 can report against the inherited project quota. Its database and model cache, plus the writable container layer, are outside 7108 and can use space on Docker's host filesystem. Measure churn at quota, set an export policy, and budget and monitor Docker storage before promotion. [Frigate storage maintenance](https://github.com/blakeblackshear/frigate/blob/v0.18.3/frigate/storage.py#L95-L108), [Linux ext4 quota-aware statfs](https://github.com/torvalds/linux/blob/v6.8/fs/ext4/super.c#L6431-L6435).
- **F12 · Blocker for promotion · Certain coverage gap under the trial configuration.** [backup.env.example:185](../../stack/backup/backup.env.example#L185), [restore-volumes.sh:107](../../stack/provision/restore-volumes.sh#L107), [docker-compose.yml:997](../../stack/docker-compose.yml#L997) — The checked-in backup source list and restore defaults omit the Frigate tree and volume, the library backup reads the library drive, and the retired backup offsite stage does not copy the trial store. This matches the trial storage map. A permanent install would have no established recovery path for its persistent state or any retained exports. Agree the promotion backup and restore scope, verify the effective local and offsite source lists against it, and demonstrate a restore before promotion.
- **F13 · Note · Expected on the supported guarded path.** [homehub_frigate.py:471](../../stack/frigate/homehub_frigate.py#L471), [docker-compose.yml:1497](../../stack/docker-compose.yml#L1497) — Python renders a same-directory temporary file, sets it to 0600, syncs it and atomically replaces `/run/homehub-frigate/config.yml` inside the unit's 0700 runtime directory. Compose and ordinary `docker inspect` fields expose a config path and mount metadata, with no relay credentials in the Frigate service definition or environment. The bind is writable, so that atomicity describes the renderer, while Frigate can write the config through its own API. Verify mount and mode in the image and restrict config writes on the review surface.
- **F14 · Note · Expected for the generated inputs and recording preset.** [homehub_frigate.py:71](../../stack/frigate/homehub_frigate.py#L71), [homehub_frigate.py:376](../../stack/frigate/homehub_frigate.py#L376) — Each source is an existing local relay with `?video` and the tagged recording preset turns audio off. Main and detection inputs both use that suffix. A miswired or changed relay could invalidate input-side behavior. Verify actual input tracks and exported media with an audio-capable synthetic feed before adding indoor streams. [Frigate 0.18.3 recording preset](https://github.com/blakeblackshear/frigate/blob/v0.18.3/frigate/ffmpeg_presets.py#L415-L429).
- **F15 · Should-fix · Certain coverage gap.** [test_frigate.py:127](../../tests/test_frigate.py#L127), [test_frigate.py:310](../../tests/test_frigate.py#L310), [test_frigate.py:364](../../tests/test_frigate.py#L364) — Tests exercise invalid roots and caps, occupied 7108, permission/ACL doubles, ordered quota allocation, disabled relays, zero LAN IP, rendering and text-level lifecycle wiring. They do not walk missing/wrong/stale mounts, symlink swaps or Docker bind timing, real quota/ACL enforcement and errors, zero or over-used headroom with concurrent allocation, atomic replace failure, encoding through real FFmpeg and the attached wrapper, UI/log/peer access, actual input audio, cap exhaustion and retention, firstboot reconciliation, crash/hang/backoff, failed force-removal, or drive-return recovery. Add isolated integration tests with a disposable ext4 volume, synthetic relays and the pinned image. Keep the trial's backup exclusion and the promotion restore drill separately verifiable.

## Checks

Both requested checks ran with `python3` under an ordinary WSL Ubuntu account. The first run found one Git ownership failure in the deploy-payload test and skipped the validator's tracked-file check. The reruns below used a process-local Git safe-directory entry for this checkout. The bare-metal mount, daemon, network, UI, retention, and effective backup behavior remain unverified on the hub.

`python -m pytest tests/test_frigate.py tests/test_media_arr.py tests/test_deploy_stack.py`

```text
============================= test session starts ==============================
platform linux -- Python 3.12.3, pytest-7.4.4, pluggy-1.4.0
rootdir: /mnt/c/Projects/MiniPC-Deployer
configfile: pytest.ini
collected 159 items

tests/test_frigate.py .........................                          [ 15%]
tests/test_media_arr.py ................................................ [ 45%]
.........................................................                [ 81%]
tests/test_deploy_stack.py .............................                 [100%]

============================= 159 passed in 5.50s ==============================
```

`python scripts/validate_config.py`

```text
PASS every ${VAR} in compose has an .env.example key (158 vars)
PASS SURE_IMAGE is set in .env.example
PASS SURE_SOURCE_REF is set in .env.example
PASS SURE_POSTGRES_IMAGE_DIGEST is a sha256:<64 hex> digest
PASS SURE_REDIS_IMAGE_DIGEST is a sha256:<64 hex> digest
PASS SURE_POSTGRES_IMAGE_TAG is a plain tag (no @digest)
PASS SURE_REDIS_IMAGE_TAG is a plain tag (no @digest)
PASS every Caddyfile {$VAR} is passed by the caddy service (21 vars)
PASS bind-mount source present: stack/caddy/Caddyfile
PASS bind-mount source present: stack/wall-shell
PASS bind-mount source present: stack/ottertube/web
PASS bind-mount source present: stack/monitoring/metrics-site
PASS bind-mount source present: stack/ottertube/updates
PASS bind-mount source present: stack/ottertube/landing
PASS bind-mount source present: stack/macgames/site
PASS bind-mount source present: stack/camera-remote/www
PASS bind-mount source present: stack/oauth2-proxy/authenticated-emails.txt
PASS bind-mount source present: stack/admin-auth/htpasswd
PASS bind-mount source present: stack/admin-auth/templates
PASS bind-mount source present: stack/homepage
PASS bind-mount source present: stack/mosquitto/mosquitto.conf
PASS bind-mount source present: stack/litellm/config.yaml
PASS bind-mount source present: stack/litellm/devpc_hold_hook.py
PASS autoinstall file present: stack/autoinstall/homehub-firstboot.service
PASS autoinstall file present: stack/autoinstall/firstboot.sh
PASS autoinstall file present: stack/autoinstall/powertune.service
PASS autoinstall file present: stack/autoinstall/powertune.sh
PASS autoinstall file present: stack/backup/systemd/backup-standby.service
PASS autoinstall file present: stack/backup/backup-standby.sh
PASS autoinstall file present: stack/backup/systemd/homehub-backup.service
PASS autoinstall file present: stack/backup/systemd/homehub-backup.timer
PASS autoinstall file present: stack/backup/backup.sh
PASS autoinstall file present: stack/backup/restore.sh
PASS autoinstall file present: stack/backup/systemd/homehub-library-backup.service
PASS autoinstall file present: stack/backup/systemd/homehub-library-backup.timer
PASS autoinstall file present: stack/backup/library-backup.sh
PASS autoinstall file present: stack/backup/filebackup.json
PASS autoinstall file present: stack/backup/library-backup-legacy.sh
PASS autoinstall file present: stack/backup/filebackup-store.json
PASS autoinstall file present: stack/autoinstall/wall/meta-data
PASS autoinstall file present: stack/autoinstall/wall/wall.env.example
PASS autoinstall file present: stack/autoinstall/wall/wall-firstboot.service
PASS autoinstall file present: stack/autoinstall/wall/wall-firstboot.sh
PASS autoinstall file present: stack/autoinstall/wall/wall-door-stream.service
PASS autoinstall file present: stack/autoinstall/wall/wall-wakeprep.service
PASS autoinstall file present: stack/autoinstall/wall/wall-wakeprep.sh
PASS autoinstall file present: stack/autoinstall/wall/wall-sleep.service
PASS autoinstall file present: stack/autoinstall/wall/wall-wake.service
PASS autoinstall file present: stack/autoinstall/wall/wall-sleep.sh
PASS autoinstall file present: stack/autoinstall/wall/wall-kiosk.sh
PASS autoinstall file present: stack/autoinstall/wall/install-wall-capabilities.sh
PASS autoinstall file present: stack/autoinstall/wall/wall-sensors.service
PASS autoinstall file present: stack/autoinstall/wall/configure-touch-filter.sh
PASS autoinstall file present: stack/autoinstall/wall/render-touch-filter.py
PASS autoinstall file present: stack/autoinstall/wall/wall-touch-filter.service
PASS autoinstall file present: stack/autoinstall/wall/wall-touch-filter-sleep
PASS autoinstall file present: stack/autoinstall/wall/configure-bluetooth.sh
PASS autoinstall file present: stack/autoinstall/wall/render-bluetooth.py
PASS autoinstall file present: stack/autoinstall/wall/wall-bluetooth-apply.py
PASS autoinstall file present: stack/autoinstall/wall/wall-bluetooth-pairing.py
PASS autoinstall file present: stack/autoinstall/wall/wall-bluetooth-agent.py
PASS autoinstall file present: stack/autoinstall/wall/wall-bluetooth.service
PASS autoinstall file present: stack/autoinstall/wall/wall-bluealsa-override.conf
PASS autoinstall file present: stack/autoinstall/wall/wall-bluealsa-aplay-override.conf
PASS autoinstall file present: stack/panel-access/install-gateway.py
PASS autoinstall file present: stack/panel-access/stage-gateway.sh
PASS autoinstall file present: stack/autoinstall/wall/wall-sensors-dbus.conf
PASS autoinstall file present: stack/panel-access/validate-panel-access.py
PASS autoinstall file present: stack/panel-access/install-renderer-config.py
PASS autoinstall file present: stack/panel-access/docker-compose.access.yml
PASS autoinstall file present: stack/autoinstall/wall/wall-sync.service
PASS autoinstall file present: stack/autoinstall/wall/wall-sync.sh
PASS autoinstall file present: stack/autoinstall/wall/wall-media-manifest.py
PASS autoinstall file present: stack/autoinstall/wall/wall-sync-resume.service
PASS autoinstall file present: stack/autoinstall/wall/wall-sync-frame.service
PASS autoinstall file present: stack/autoinstall/wall/wall-sync-frame.timer
PASS autoinstall file present: stack/autoinstall/wall/netplan-wifi.yaml.template
PASS autoinstall file present: stack/autoinstall/wall/electron-runtime-deps.tsv
PASS AI CLI integration file present: stack/ai-cli/ensure-ai-account.sh
PASS AI CLI integration file present: stack/ai-cli/ai-cli-status.sh
PASS AI CLI integration file present: stack/ai-cli/install-updater-controls.sh
PASS .env.example sets AI_CLI_PROVISION exactly once
PASS .env.example sets AI_CLI_PROVISION_RETRY_MINUTES exactly once
PASS .env.example sets AI_USAGE_CLAUDE_CREDENTIALS exactly once
PASS .env.example sets AI_USAGE_CLAUDE2_CREDENTIALS exactly once
PASS .env.example sets AI_USAGE_OPENCODE_AUTH exactly once
PASS firstboot schedules AI CLI provisioning and never runs it inline
PASS every shipped systemd unit is referenced by an installer
PASS every file a late-command install/cp/chmod names exists (49 paths)
PASS every file a late-command names is GIT-TRACKED (the ISO bakes git ls-files, not the worktree)
PASS admin portal: caddy's static address, admin-auth's --trusted-proxy-ip and ADMIN_NET_GATEWAY agree with the pinned `admin` network
PASS every host knob read with _env_val is declared in .env.example (30 knobs in 9 files)
PASS every wall-panel knob is declared in wall.env.example (78 knobs)
PASS wall.env.example's night sleep knobs are in range (NIGHT_SLEEP enum, WALL_NIGHT_ABSENCE_MIN 5..600)
PASS firstboot.sh stops no unit homehub-firstboot.service Requires=/PartOf= (0 required, 7 stopped)
PASS wall-firstboot.sh stops no unit wall-firstboot.service Requires=/PartOf= (0 required, 3 stopped)
PASS firstboot.sh stops no unit homehub-gunmaster3-relay.service Requires=/PartOf= (1 required, 7 stopped)
PASS firstboot.sh stops no unit homehub-game-isolation.service Requires=/PartOf= (0 required, 7 stopped)
PASS firstboot.sh stops no unit homehub-litellm.service Requires=/PartOf= (2 required, 7 stopped)
PASS firstboot.sh stops no unit homehub-llm-isolation.service Requires=/PartOf= (0 required, 7 stopped)
PASS firstboot.sh stops no unit homehub-dns-console.service Requires=/PartOf= (0 required, 7 stopped)
PASS firstboot.sh stops no unit homehub-dns-console-tailscaled.service Requires=/PartOf= (1 required, 7 stopped)
PASS firstboot.sh stops no unit homehub-door-relay.service Requires=/PartOf= (0 required, 7 stopped)
PASS firstboot.sh stops no unit homehub-door-recorder.service Requires=/PartOf= (0 required, 7 stopped)
PASS firstboot.sh stops no unit homehub-ottertube-download.service Requires=/PartOf= (0 required, 7 stopped)
PASS firstboot.sh stops no unit homehub-ottertube-media.service Requires=/PartOf= (0 required, 7 stopped)
PASS firstboot.sh stops no unit homehub-tailnet-keep-source.service Requires=/PartOf= (0 required, 7 stopped)
PASS firstboot.sh stops no unit homehub-media-arr.service Requires=/PartOf= (0 required, 7 stopped)
PASS firstboot.sh stops no unit homehub-frigate.service Requires=/PartOf= (0 required, 7 stopped)
PASS firstboot.sh guards its LV work on the END state, not on the LV it creates
PASS wall-firstboot.sh guards its LV work on the END state, not on the LV it creates
PASS every Electron runtime package is in the wall image (27 sonames -> 23 packages)
PASS autoinstall/user-data: packages: is empty — the install fetches nothing
PASS autoinstall/wall/user-data: packages: is empty — the install fetches nothing
PASS autoinstall/user-data: opt-in earlyoom.service is disabled after the baked install
PASS earlyoom.service is enabled by recovery/setup-recovery.sh, the opt-in path
PASS YAML parses: stack/docker-compose.yml
PASS YAML parses: stack/autoinstall/meta-data
PASS YAML parses: stack/autoinstall/user-data
PASS YAML parses: stack/autoinstall/wall/meta-data
PASS YAML parses: stack/autoinstall/wall/user-data
----
ALL CONFIG CHECKS PASSED
```
