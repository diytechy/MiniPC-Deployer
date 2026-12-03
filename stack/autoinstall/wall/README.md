# `autoinstall/wall/` — the office wall panel image (the second target)

This directory is the **wall panel variant** of this repo's autoinstall image
(OI-12 / D-W0, ratified by the Owner 2026-07-29). It is a *separate* image, not a
profile of the hub one: same ISO/payload/secret toolchain, different machine,
different job, **lighter gates**.

The requirement it serves is **SN-013 / SR-016 / SR-017**, not SN-001. SN-001's
zero-click bar is about always-on infrastructure that must self-heal unattended;
a wall panel is a **disposable thin client** — it holds nothing but a cache, and
when it misbehaves the answer is *reimage it*, not repair it
(`REMOTE_MANAGEMENT.md`). That is why this variant installs no Docker, no
Cockpit, and nothing that would make the panel precious.

## Bluetooth/audio boundary (SR-023)

The image carries a disabled-by-default Unix-socket broker and its pure routing
and visualizer cores. This is scaffolding with an honest unavailable backend,
not a claimed working route. See [`../../panel-audio/README.md`](../../panel-audio/README.md).
No WirePlumber profile ships. The physical acceptance in
`WALL-BURN-IN.md` must establish routing, latency, coexistence and whether the
broker can remain a separate identity or must live in the panel user session.
The unit reads a root-owned audio-only environment rather than the broad wall
configuration, persists its generation/one-request idempotency journal in its
private state directory, bounds backend calls, and exposes derived-only
telemetry through IF-015. A pending journal means device outcome is uncertain;
the broker continues status reads but refuses routing mutations until an
operator reconciles state and removes the journal -- except for `set_mute`,
which is journaled but self-reconciling: it is idempotent and its truth can be
read straight back off the mixer control, so a pending one is settled by
OBSERVING the device rather than by an operator, and only when that observation
actually returns a readable mute state.

## The Bluetooth front door and the A2DP sink (SR-025)

Separate from the broker above, and the distinction is the point: the broker
governs the panel reaching OUT under the renderer's control, while this is
whether anything out there can see the panel, attach to it, and play through it.
The renderer is not in this path at all.

**At rest the adapter is powered, not discoverable and not pairable.**
`wall-bluetooth-pairing open` sets BlueZ's own discoverable/pairable timeouts,
registers a real D-Bus pairing agent (`wall-bluetooth-agent`, which calls
RegisterAgent *and* RequestDefaultAgent -- `bluetoothctl --agent` does not do the
second, and a window opened in front of a non-default agent rejects the pairing
it was opened for), opens both properties, sleeps the window out, stops the
agent and re-asserts the at-rest state. The window is bounded three ways: BlueZ's
timeouts, the helper's own sleep, and the agent's independent timeout. From the
glass it runs under `wall-bluetooth-pairing.service`, because it outlives the
request that opened it: the unit's `ExecStopPost` is that same `close`, however the
window ends (SR-145).

**The window bounds BONDING, not use.** A phone paired inside one reconnects and
plays whenever it likes afterwards, with the adapter closed and no agent running.
That is what makes this a speaker rather than something you re-pair every
morning, and it is also the residual risk: a device that got through one window
keeps its access until someone takes it away. `wall-bluetooth-pairing list` shows
what is bonded and `forget <MAC>` revokes it. The agent's `AuthorizeService`
accepts audio UUIDs only, so a device that paired to play music cannot later
quietly claim HID.

**The amplifier follows Bluetooth for free.** `bluealsa-aplay` plays to the ALSA
`default` PCM, which in trigger mode is `kiosk_mix` -> snd-aloop ->
`kiosk_monitor` -- already one of the two capture sources `panel-amp-trigger.py`
measures. So a phone raises the level the detector watches and the relay closes,
with no new source in the daemon and no second path to the relay. In panel mode
`default` is the internal speaker and the amplifier is not commanded. Nothing
pins a card, which is what keeps the sink obeying `wall-audio-mode` -- and
`wall-audio-mode` stops the sink before its shared-memory sweep and restarts it
after, because `bluealsa-aplay` holds a `default` handle exactly like the kiosk.

Note `pcm.!default` is a `plug` wrapping the fixed-rate mixer in both modes. That
is load-bearing: dmix has one configuration (48 kHz) and `bluealsa-aplay` passes
the stream's own rate through, so without the plug a 44.1 kHz phone could not
open the device at all.

**Deployment state, 2026-09-12.** This is live on the panel: the packages are
installed, the policy is rendered, `wall-bluetooth.service` asserts the at-rest
state at boot, and `bluealsa`/`bluealsa-aplay` run with these overrides. The
adapter reads powered, not discoverable, not pairable, both timeouts 120s.

**No physical pairing, audibility or amplifier acceptance is claimed** -- no
device has paired to it yet, so the path from a phone to the relay is deployed
and untested. `sudo wall-bluetooth-pairing open` is the window; `list` and
`forget <MAC>` manage what a window let in.

One thing deploying corrected that reading could not: `bluetoothctl` in bluez
5.72 has `discoverable-timeout` and NO pairable equivalent, so both timeouts are
set through `busctl` on org.bluez.Adapter1 instead.

| | AWOW core (`../user-data`) | Wall panel (`./user-data`) |
|---|---|---|
| Target | headless always-on server | one fullscreen app on a wall |
| Session | none | `cage` (Wayland kiosk), tty1 autologin |
| Containers | the whole compose stack | **none** |
| Network | ethernet DHCP | **Wi-Fi only** (no RJ45 on this hardware) |
| Remote mgmt | SSH + Cockpit + unattended-upgrades | SSH + unattended-upgrades |
| Sleeps? | never | **yes**, a nightly window (D-W4) |
| If it breaks | repair it (it holds state) | **reimage it** (it holds nothing) |
| Gate | SN-001 zero-click | SN-013 — lighter, and honest about it |

## What is here

| File | Role |
|---|---|
| `user-data` / `meta-data` | the graphical autoinstall (Subiquity + NoCloud) |
| `wall.env.example` | every panel knob; seeded to `/etc/wall-panel/wall.env` (0600) |
| `wall-firstboot.{sh,service}` | ONCE: renders the quirk fixes, Wi-Fi, sleep timers, autologin. Re-run it after editing `wall.env` — that is the supported way to change the panel |
| `wall-wakeprep.{sh,service}` | EVERY BOOT: USB wake OFF on every device (the flags do not persist); the RTC alarm and the power button wake it |
| `wall-sleep.sh` + `wall-sleep.service` + `wall-wake.service` | the D-W4 window; the two `.timer` files are **generated** by firstboot from `SLEEP_START`/`SLEEP_END` (systemd cannot interpolate env into `OnCalendar`). With `NIGHT_SLEEP` observe (the default) or suspend, `start` only opens the night window and `end` lights the screen only without presence detection; `SLEEP_MODE` and the old schedule run only with `NIGHT_SLEEP=off` |
| `wall_night_admission.py` + `wall-night-sleep.service` + `wall-resume.service` | **Sleep B, night sleep (SR-181..SR-185; HomeHub `docs/SLEEP_B_DESIGN_v5_2026-11-11.md`)** — the panel shell asks the root helper `sleep` once the screen is dark and nobody has been seen for `WALL_NIGHT_ABSENCE_MIN` inside the window; the helper re-checks (window, a 10-minute margin, recent resume/wake/control, the sensor service, the holds: music with the music switch on, a release, recent SSH use) and starts `wall-night-sleep.service` (`wall-sleep.sh night-sleep`), which journals `WOULD suspend` in observe or, in suspend, arms the RTC for `SLEEP_END`, stops Door, sync and amplifier, takes a final look and suspends. `wall-resume.service` runs `wall-sleep.sh resumed` after every resume; the system-sleep hook `wall-sleep-entered` stamps when each sleep began, so a wake since then keeps its screen. It parks dark backlights at level 1 to avoid the i915 maximum restore and records them in an atomic `resume-floor` marker. It logs the scaled hardware level before suspend. The floor cannot become the remembered wake brightness. A stamped wake still at the floor is lit under the resume lock. On failed or unconfirmed sleep it restores only devices still at 1. On success the floor stays in place until `wall-resume.service` applies policy and the hook removes the marker. `wall-resume` journals the level and maximum before changing the screen. Hook messages are expected under `systemd-sleep`. The rules live once, in `wall_night_admission.py`, imported by the helper and run by `wall-sleep.sh`. Stamps, the power lock (`power.lock`) and the saved brightness (`backlight.prev`) live in `/run/wall-occupancy`, created by a firstboot tmpfiles rule and the helper's `ExecStartPre=+`. `journalctl -u wall-night-sleep -u wall-resume -u wall-local-setup` has every decision |
| `wall-occupancy.py` + `wall-occupancy.service` + `wall-occupancy.timer` | SN-015 occupancy power, **off unless `WALL_ABSENCE_ENABLED=true` and `NIGHT_SLEEP=off`** (Sleep B retires it; firstboot and `wall-sleep.sh` force it off otherwise). A fixed one-minute cadence, so unlike the two above this `.timer` is TRACKED, not generated; firstboot step 6b enables or disables it. `wall-occupancy.py` is the pure decision and `wall-sleep.sh occupancy` applies it — ONE record carrying BOTH the backlight and the suspend/RTC action, so the two can never drift. Presence arrives as IF-012's `WALL_PRESENCE_FILE`, and anything short of a fresh positive "absent" reads as PRESENT. |
| `wall-kiosk.sh` | `cage` + the app, with a restart loop and a visible failure screen |
| `wall-journald.conf` + `wall-journald-no-syslog.conf` + firstboot step 8f | **SR-083, no classic syslog (2026-10-21)** — after a week of `/var/log/syslog` filled the root on 2026-10-18. Firstboot masks `rsyslog.service` and `syslog.socket` (`mask --now`, after disabling rsyslog), so journald is the panel's only log store; nothing on the panel reads `/var/log/syslog`. The stock logrotate configuration and the rsyslog package's conffiles are untouched. Files rsyslog already wrote are NOT aged out (the stock stanza rotates them only while `/var/log/syslog` exists) and stay until deleted by hand. Undo: `systemctl unmask rsyslog.service syslog.socket && systemctl enable --now rsyslog.service`, and remove step 8f or the next boot masks it again. journald's cap lives at `/etc/systemd/journald.conf.d/10-wall-cap.conf` (`SystemMaxUse=500M`, `SystemKeepFree=2G` — the path and values hand-placed on the panel on 2026-09-19, now tracked); `ForwardToSyslog=no` is a separate drop-in, `zz-wall-no-syslog-forward.conf`, because systemd's own `syslog.conf` turns forwarding on and drop-ins merge in file-name order |
| `wall-disk-check.{py,service,timer}` | **SR-083, the low-disk alarm** — every 15 min, `df` on `/` and (when separate) the media cache at the path firstboot resolved from `WALL_MEDIA_CACHE` (handed over in the generated `/etc/wall-panel/wall-disk.env`); LOW is below the smaller of 10 % and 5 GB. `journalctl -t wall-disk --grep LOW` is the query; `/run/wall-disk/status.json` is what the panel app can surface. No route to the hub exists, so nothing is pushed off the panel |
| `wall-power-button.{py,service}` + firstboot step 8h | **SR-093/SR-094, the power button asks first (OfficeWallNaglight WSN-098, ruled 2026-10-22)** — one press shows the kiosk's full-screen "Press again within 5 s to shut down" warning (state in `/run/wall-power-button/state.json`, IF-067; a dark display is lit through `wall-sleep.sh power-button-wake`), a second press inside 5 s runs `systemctl poweroff`, otherwise nothing happens. The unit wraps the daemon in `systemd-inhibit --what=handle-power-key --mode=block`, so a stopped or dead guard returns the button to logind's one-press power-off. `systemd-inhibit --list` shows `wall-power-button`; `journalctl -u wall-power-button` has every press. Knob `WALL_POWER_BUTTON_GUARD` (default true) |
| `panel-alert.sh` + `homehub-alert.sh` + firstboot step 8h | **SR-094, the panel's alert route to the hub** — installed as `/usr/local/lib/wall-panel/panel-alert` (the power button's alert hook) and, beside it, a byte-identical copy of the hub's `stack/monitoring/homehub-alert.sh` (SR-085: ntfy, rate-limited per key). Where the hub is: `/etc/wall-panel/panel-alert.env`, rendered from wall.env's `HUB_IP`, `WALL_ALERT_NTFY_PORT`, `WALL_ALERT_TOPIC`; with `HUB_IP` empty (a wall.env older than the knob, which the paired release keeps byte-identical) the hub address is read, read-only, from the one IPv4 nameserver in the installed `/etc/netplan/50-cloud-init.yaml` (the same deploy value), and with neither every alert is journal-only and says so |
| `wall-meeting-recorder.{py,service}` + `wall-meeting-spool.py` + firstboot step 8i | **SR-108..SR-110, meeting recording both directions (OfficeWallNaglight WSN-097, ruled 2026-10-22, HomeHub open-items A69)** — the panel control and, for `WALL_MEETING_CALL_GATEWAYS`, a Bluetooth call start a recording of `mic_selected` (left) and `bus_monitor` (right) into one Opus file in `/var/spool/wall-meeting/`; capture runs only while the kiosk keeps confirming the indicator (`/run/wall-meeting-recorder/state.json` out, `/run/wall-panel-renderer/meeting-indicator-ack.json` in) and stops within 2 s of the indicator leaving the glass; a lost indicator or a recorder restart ends the recording, finalised, and the call it was recording is not re-recorded automatically. Own account `wall-meeting` (audio group, AF_UNIX only), whose authorized_keys holds only the hub's key restricted to the forced command `wall-meeting-spool` (list, get, ack-by-hash, report). Spool cap `WALL_MEETING_SPOOL_MAX_MB`, disk floor `WALL_MEETING_MIN_FREE_MB`. `journalctl -u wall-meeting-recorder` has every start, stop and refusal. Knob `WALL_MEETING_RECORDING` (default **false**); the hub half is `stack/meetings/` |
| `wall-devpc-link.py` + firstboot step 8j (+ `install-wall-capabilities.sh`, `wall-sensors.service`) | **SR-189..SR-196, the office PC link v2 (OfficeWallNaglight `docs/design/office-pc-link-v2.md` and `Panel_Kiosk_State.md` "Office PC link"; IF-090, IF-091, IF-092; built 2026-11-21, v1 of 2026-11-20 never installed)** — the dev PC agent (EntertainmentPC DevPcLink) keeps one SSH connection open to the account `wall-devpc`, whose authorized_keys holds only its key, restricted to the forced command `/usr/local/lib/wall-panel/wall-devpc-link` (installed from this file; no unit: sshd starts one per connection, and a new one replaces the old through `/run/wall-devpc/link.lock`). **In:** the PC's `presence` and Windows' display state (`display` on, off or dimmed), stamped with the panel's clock into `/run/wall-devpc/state.json` (schema 2: `presentAt`, `lightsState` with dimmed as on, `lightsChangedAt`, `connectionId`, `displayConnectionId`, `lastLineAt`; `wall-devpc:wall-sensors` 0640 in a 2750 directory from `/etc/tmpfiles.d/wall-devpc.conf`, checked by stat and as the reader). The sensor service folds `presentAt` into its `presence` and publishes the PC's display state as `devpcDisplay`. **Out:** `panelPresence`, the panel's OWN presence (the sensor service's `/run/wall-local-presence/presence.json`: camera, faces, Bluetooth, a call, never the PC's report), sent only while the **gate** is open: `WALL_DEVPC_SEND_PRESENCE` (default `false`; the coordinator opens it only after the optical acceptance test), rendered by 8j into `/etc/wall-panel/devpc-link.json` `root:wall-devpc 0640` and read by the link every second; closed, the link only ever says `present: false`. **The follow setting** `WALL_DEVPC_FOLLOW_DISPLAY` (default `true`) goes to the shell through `kiosk.env`: the panel follows the PC's screens while `devpcDisplay` is fresh. **The publication's directory** `/run/wall-local-presence` (`wall-sensors:wall-devpc` 2750) and the `wall-devpc` group come from `install-wall-capabilities.sh` before the sensor unit starts (`/etc/tmpfiles.d/wall-local-presence.conf`; a failure there is one warning), the unit re-creates it (`ExecStartPre=-+`) and binds it optionally (`-/run/wall-local-presence`), and 8j checks it by stat and as `wall-devpc`. Root's wake check accepts `localPresence` and `devpcDisplay` for the follow rule (SR-196). Both settings are validated once (`devpc-link-knobs`, right after the night-sleep knobs; anything but true or false fails the step and means false). `journalctl -t wall-devpc-link` has every connect, hello, display change received, `panelPresence` change sent, gate and publication change, the PC's presence start and lapse, malformed count and disconnect. Knob `WALL_DEVPC_LINK_PUBKEY` (default empty = off; a change or a removal ends a running link at once). `wall-sensor-power-policy.py` counts a configured link (a non-empty authorized_keys) as a wake input (SR-192). The shared contract is `tests/fixtures/devpc-link-v2.json` |
| `wall-sync.{sh,service}` | **the media pull (OI-15; TWO sources since OI-18)** — mirror the HOMEHUB music share and the Mini-serv frame-video share into the panel's cache. Boot-once + every resume + on-demand; **no timer on this unit** |
| `wall-sync-resume.service` | **the resume hook (OI-16a)** — `WantedBy=suspend.target`, fires on every wake from the nightly suspend and `--no-block`-starts `wall-sync.service`, detached, so the wake is never delayed |
| `wall-audio-readers-resume.{sh,service}` | **the audio readers after resume (SR-082, LLR-1860; added 2026-12-03)** — wanted by the sleep targets and ordered after `wall-audio-resume.service`: waits for udev and `WALL_AUDIO_RESUME_SETTLE_SECONDS` (default 3, set by a drop-in), then `try-restart`s the alsaloop forwarders, the merged-bus visualizer and the echo canceller that are running, and journals one line naming them. A stopped leg stays stopped; `wall-amp-trigger` is `wall-sleep.sh`'s, and the call legs and the meeting recorder are left alone. `journalctl -t wall-audio-readers-resume` |
| `wall-sync-frame.{service,timer}` | **the frame flow's own cadence (OI-18)** — `wall-sync.sh --only frame`, every 30 minutes (the Owner's cadence, 2026-09-15; storage-map §4d said every minute), first run 3 min after the timer starts. Same script, same guards; a different address, credential, shape and failure policy |
| `wall-media-manifest.py` | the sync's post-step: emits the shell's `music/index.json` and `frame/playlist.json` into that cache (`--only <flow>` so one flow cannot rewrite the other's manifest) |
| `netplan-wifi.yaml.template` | rendered to `/etc/netplan/60-wall-wifi.yaml` (0600) |
| `wall-efi-fallback-sync.sh` + `wall-efi-fallback.service` | **the Insyde firmware workaround (2026-09-03)** — this panel's firmware discards the NVRAM boot entry `grub-install` creates, so it boots the spec's removable-media path, where shim has no `grubx64.efi` beside it. Installed by a **late-command**, not by firstboot, because firstboot waits on `network-online.target` and a panel that cannot boot has no network. Re-asserted from an apt hook after every upgrade and from the unit at every boot: `grub-install` restores `fbx64.efi` (the reset-loop trigger) on each grub/shim update and never maintains the fallback GRUB, so a one-shot repair would leave an unpatchable GRUB on the boot path |
| `WALL-BURN-IN.md` | everything only the real hardware can settle — **read it before drilling** |

On the panel the payload lands at `/opt/wall-panel/`, so these files live at
`/opt/wall-panel/stack/autoinstall/wall/`.

## The six hardware quirks, and where each is handled

A convertible laptop mounted flat against a wall is a genuinely hostile
configuration for default Linux power and input behaviour. Each quirk is
**config**, and each is applied by `wall-firstboot.sh` — except where the fix
needs a value only the running machine can supply, in which case firstboot says so
loudly and `WALL-BURN-IN.md` carries the procedure. **Nothing here guesses.**

| # | Quirk | Where |
|---|---|---|
| 1 | Lid reads CLOSED when folded → default logind suspends forever | `logind.conf.d/kiosk.conf` (firstboot §2) |
| 2 | Accelerometer auto-rotates the display *and* touch coordinates | `iio-sensor-proxy` masked (firstboot §3); orientation is native landscape/hinges-down, so nothing else is needed |
| 3 | Keyboard + touchpad face the mount; one held key is an input storm | udev rule generated from `WALL_DISABLE_INPUT` (firstboot §4) — **empty by default**: the device NAMEs are machine-specific and a wrong guess disables the touchscreen. Burn-in §3 |
| 4 / 4b | Battery removed (D-W5) → no UPS, and this BIOS has no AC-recovery | Not config at all: mount with the power button reachable, and the panel-down alert becomes required. Burn-in §6 |
| 5 | Wi-Fi power-save + MAC randomization make the panel unreachable / break its DHCP reservation | `NetworkManager/conf.d/99-wall-wifi.conf` + `macaddress: permanent` in netplan (firstboot §5) |
| 6 | Thermals in a sealed mount; sustained video is the load case | Not config: vent clearance + a measured baseline. Burn-in §6 |

## IF-005 — implemented; physical acceptance remains

The kiosk session runs **one app** — the OfficeWallNaglight shell — and consumes
it as a **built artifact**, exactly as the tracker consumes `naglight:local`
(the IF-001 pattern).

1. ~~No artifact~~ — **RESOLVED 2026-08-02 (PKG-1**, `OfficeWallNaglight
   docs/design/packaging.md`**).** `npm run dist` in that repo emits **one build
   as two payloads**, both stamped with the same source commit:
   `officewall-shell-<ver>-g<sha7>-linux-x64.tar.gz` (this machine) and
   `officewall-site-<ver>-g<sha7>.tar.gz` (the hub's kiosk site).
2. ~~Two halves, one contract~~ — **answered by the same decision.** Two
   payloads, because NagLight sends no CORS headers and the renderer must
   therefore be served by the origin that proxies `/api/*` (the hub), while the
   Electron container is a process on the panel. One build and one stamp is what
   makes a mismatch visible with `cat` instead of invisible.
3. ~~Who renders secret `config.json` values~~ — **RESOLVED 2026-09-10.** The
   Owner ruled that HomeHub does not tunnel panel secrets. Root-only `wall.env`
   owns the legacy feed token, Kuma push URL and optional Subsonic credentials;
   firstboot replaces the exact `rendererConfig` allowlist in the panel-owned
   0600 Electron host JSON. Only its path enters nonsecret `kiosk.env`, and the
   exact trusted panel document obtains the subset through named host IPC. The
   hub-served JSON is nonsecret and preflight rejects either access or renderer
   credentials in it. Removing a wall.env value revokes the old value.
4. ~~`/media/*` has no home~~ — **RESOLVED by the Owner 2026-07-29 (OI-15)**, and
   built: see "The media pull" below. `/media/*` is served **panel-locally** by
   the shell's Electron host; the kiosk site on the hub serves no `/media` route
   at all. What is still owed here is the *other* side of that ruling — the
   Electron host mapping `/media/*` onto the cache directory — which is
   OfficeWallNaglight's half, not this repo's.

The source interface is implemented. Packaging, image rehearsal and physical
panel acceptance remain separate gates; no deployment is implied here.

## Door motion image boundary (SR-024; physical calibration still open)

The Door application remains a private shell artifact. This image requires that
artifact to carry both `doorstream/service.py` and the pure
`doorstream/motion.py` detector, and names `python3-opencv` in `packages.list`
so MOG2/morphology/connected-components support is resolved and installed from
the baked offline apt repository. Nothing runs pip or reaches an archive during
first boot.

Root firstboot reads `wall.env` once and writes only the exact Door allowlist to
root-owned `/run/wall-door-credentials`; systemd copies those values into the
unprivileged service's RAM-backed credential directory. The unit never mounts
`wall.env`, and its stdout/stderr remain suppressed so a decoder cannot leak an
authenticated URL. Detector configuration is public but travels through the
same exact allowlist: effective enable/calibration gates, sample cadence, normalized minimum area, persistence,
dwell/stationary threshold, normalized approach and road polygons and ignore
polygons on the raw fisheye picture (3 to 16 points each, at most 8 ignore
polygons and 4096 ASCII bytes), plus an
explicit diagnostics boolean. Tracked defaults contain no real-property shape
and leave both motion gates false. Firstboot validates every value even while
disabled; only explicit enabled+calibrated state publishes effective enable.
Invalid configuration makes provisioning red and publishes safe disabled
values. Validators consume literal bytes through stdin so AWK cannot reinterpret
escaped punctuation. An incomplete payload or removed camera input runtime-masks
restart, uses bounded stop/kill/reset handling, and requires both systemd and the
dedicated account to remain inactive throughout a settle interval before
disabling and purging old volatile credentials/socket state. If stable inactivity
cannot be proved, provisioning is red and retains that runtime evidence.

The broker is only eligible while the display is lit/present. Every backlight-
off and suspend path completes a bounded stop before changing power state; display-on starts an
idle broker, not FFmpeg or an RTSP session. The unit has explicit CPU, memory,
task and stop-time ceilings. The application owns the detector and sanitized
generation/sequence event; the renderer owns the renewable five-second preview
lease. No normal path writes a camera frame.

Before relying on motion, the Owner must calibrate the normalized polygons,
component area, persistence, dwell and stationary threshold using day and night
samples, set both motion gates true, then measure CPU/thermal load and coexistence on the real panel. The
tracked defaults (whole-image approach polygon, road-stop observation off)
contain no real-property geometry; they are syntax-safe starting points, not
tuned detection policy and not hardware acceptance. The calibrated polygons are
private deploy configuration.

## The media pull (OI-15, ruled by the Owner 2026-07-29; TWO sources since OI-18, ruled 2026-08-03)

> The panel's media lives on network shares; the **panel pulls** — once after
> boot, on every resume, and on demand — with **mirror semantics**; `/media/*` is
> then served panel-locally by the shell's Electron host.
>
> **OI-18 exit (b):** there are **two** sources, on **two** hosts, and the panel
> mounts each with its **own** credential. Consolidating them behind one host was
> rejected — it would re-open `HOMELAB_TOPOLOGY.md` decision 2, "the panel pulls
> frame videos from Mini-serv directly".

| | music | frame videos |
|---|---|---|
| flow (storage-map §4d) | `sync-music` | `sync-frame-videos` |
| host | **HOMEHUB** (the AWOW) | **Mini-serv** |
| UNC knob | `MEDIA_MUSIC_SHARE_UNC` | `MEDIA_FRAME_SHARE_UNC` |
| shape | the `Media` share, mirroring the **`Music/` subdir under the mount** (§3 rows 1-2) | a **dedicated** share, mirroring the **share root** — no subdir (§3b) |
| cache leaf | `music` | `frame` |
| manifest | `index.json` | `playlist.json` |
| credential file | **none** — anonymous `guest` mount (storage-map Q-S7, 2026-08-05) | `/etc/wall-panel/cifs-frame.creds` |
| cadence | boot / resume / on demand | **every 30 minutes** (`wall-sync-frame.timer`) |
| may the source sleep? | **no** — always-on | **yes**, by design |
| mount refused | **fails the unit** — a real alert | 445 probed first: **no answer = silent skip**; answered-and-refused = **fails** |

`wall-sync.sh` mounts each UNC read-only over cifs with that flow's credentials,
`rsync -a --delete`s that flow's source into `WALL_MEDIA_CACHE/{music,frame}`
(default `/var/cache/wall-media`), unmounts, and regenerates **that flow's**
contract inside the cache — `music/index.json` (`LocalLibraryProvider`'s
manifest) or `frame/playlist.json`.

**Playlists ride the mirror, not a server.** `index.json` carries a `playlists`
array built from the `.m3u`/`.m3u8` files already in the music tree: the hub's
library is the source of truth for them exactly as it is for tracks, so they
arrive on the same `rsync` and need no Navidrome, no credential and no second
sync path. Entries resolve relative to the playlist's own directory and survive
only if they name a track the same run emitted; anything escaping the cache is
refused rather than clamped. **Added 2026-08-28** — `js/music/local.js` had
consumed the key since it was written and nothing had ever produced it, which
made "the panel has no playlists" look like an argument for streaming.

**The dedicated on-demand command — unchanged, and it still means "everything":**

```bash
sudo systemctl start wall-sync.service      # BOTH flows; journalctl -u wall-sync
journalctl -u wall-sync-frame               # the 30-minute frame flow
```

Things worth knowing before trusting it:

- **The two mounts are not the same shape.** Music is reached *through* the
  `Media` share and needs the `Music` subdirectory under the mount; the frame
  share's content is at its **root**. Treat them uniformly and the frame mirror
  looks one directory too deep. That map is fixed in `flow_spec()` and is
  **deliberately not a knob** — a knob there would let a typo silently widen the
  mirror onto a 2016 laptop's 256 GB disk. The *addresses* and *credentials* are
  knobs; the subtree/leaf/manifest/policy map is not.
- **The two sources have different FAILURE POLICIES**, and that is a ruling
  (storage-map §4d, A0/A10), not a setting. HOMEHUB is always-on, so a refused
  music mount is an alert. Mini-serv may sleep and is never woken, so an
  unreachable frame share is skipped. **The skip is gated on a reachability
  probe, not on the mount's return code** — `mount.cifs` returns the same rc for
  "asleep" and "wrong password", so a box that *answers* on 445 and then refuses
  the mount is a wrong share or a wrong credential and it is **fatal**.
- **A silent skip still reports the consequence.** Every successful flow stamps
  its finish time at the cache root; every skip logs how old the cached content
  is, at WARNING level past `WALL_FRAME_STALE_WARN_HOURS` (default 24). It never
  escalates to a failed unit however old the content gets — "Mini-serv has been
  off for a week" is an allowed state, and at what age it stops being allowed is
  a decision nobody has made.
- **Configuration defects are fatal for both flows.** An unset or placeholder
  UNC, or a missing/unreadable credentials file, is not a sleeping box; the frame
  flow's licence to be quiet does not extend to "nobody filled this in".
- **Mirror semantics are the ruling.** Content removed from the LAN source
  disappears from the panel on the next sync. `--delete` is irreversible from the
  panel's side — which is fine, because the cache is disposable and the library is
  the copy that matters.
- **It refuses to mirror an empty source over a populated cache** (the backup
  service's ingest step learned this the hard way): an empty *or absent* source
  fails the run loudly rather than erasing the cache.
  `WALL_SYNC_ALLOW_EMPTY=true` is the deliberate override.
- **A freshly imaged panel shows `wall-sync.service` FAILED**, because both UNCs
  ship as placeholders. That is intentional: an empty wall with a green unit
  would be a lie.
- **One flow's failure does not cancel the other.** Each is attempted, each gets
  its own verdict, and the exit status is non-zero if any failed — so a HOMEHUB
  outage cannot also stop the frame videos refreshing in the same run.
- **No timer on `wall-sync.service`, and a resume DOES sync (OI-16a, the Owner, 2026-07-29).** The
  ruling's "once after boot" went stale in practice because a resume from the
  D-W4 window is *not* a boot — with `SLEEP_MODE=suspend` the panel can run for
  weeks without booting. The Owner chose option (a): `wall-sync-resume.service`
  (`After=suspend.target` + `WantedBy=suspend.target`, the standard systemd
  resume hook) fires on every wake and runs `systemctl start --no-block
  wall-sync.service`. `--no-block` is load-bearing: the hook runs *inside* the
  resume transaction, and a blocking start could hold it open for up to an hour
  (a first full mirror's timeout) — enqueue-and-return keeps the wake
  imperceptible and lets the sync run detached with its own journal and
  pass/fail. Wi-Fi wrinkle: `network-online.target` is not re-evaluated on
  resume, so `wall-sync.sh` does its own bounded `nm-online` wait (30 s cap,
  non-fatal) before mounting; if the radio still is not up, the mount fails
  loudly and the retry is the on-demand command.
- **The manifests are the contract, and this repo is the producer.** Their shapes
  are documented in `OfficeWallNaglight/js/music/local.js` (music) and its
  `docs/config-reference.md` (frame). One asymmetry matters: music `path` values
  are **raw** (the shell percent-encodes them itself), frame `url` values are
  **already encoded** (the shell assigns them straight to `video.src`).
