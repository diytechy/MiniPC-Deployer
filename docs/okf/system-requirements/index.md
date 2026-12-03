---
type: "Index"
title: "system-requirements"
description: "tier index"
tags: []
resource: "generated"
---
> **GENERATED — a reference copy, not the source of truth.** Derived from docs/requirements/system-requirements.toml by scripts/gen_okf.py; edit the registry/doc, then rerun it (docs/process.toml [checks] okf_export = false silences the layer).

# system-requirements — index

| id | summary |
|---|---|
| [SR-001](SR-001.md) | Zero-touch always-on stack |
| [SR-002](SR-002.md) | Split-horizon DNS + edge TLS + blocklists |
| [SR-003](SR-003.md) | Google-auth gate for the tracker |
| [SR-004](SR-004.md) | Tracker never directly reachable |
| [SR-005](SR-005.md) | One admin sign-in for the single-user admin tools |
| [SR-006](SR-006.md) | Tracker image consumed as naglight:local |
| [SR-007](SR-007.md) | SSH key-only + Cockpit + unattended-upgrades |
| [SR-008](SR-008.md) | Remote ops workflow + reimage ladder memo |
| [SR-009](SR-009.md) | Auxiliary LAN-only observability |
| [SR-010](SR-010.md) | Public-facing, secret-free repo |
| [SR-011](SR-011.md) | Honest config-level validation |
| [SR-012](SR-012.md) | Opt-in tier-2 service catalog |
| [SR-013](SR-013.md) | Docker-volume sources in the backup table |
| [SR-014](SR-014.md) | Host the Finance-Auditor pipeline |
| [SR-015](SR-015.md) | Remote light UI for GUI-only vendor apps, shipped off and activated by HomeHub |
| [SR-016](SR-016.md) | Wall-panel kiosk site (IP-gated identity injection) |
| [SR-017](SR-017.md) | Wall-panel image variant (graphical, config-only) |
| [SR-018](SR-018.md) | Unified file-share and whole-library-backup feed |
| [SR-019](SR-019.md) | AI CLI service on the hub (contained, subscription-backed) |
| [SR-020](SR-020.md) | Occupancy-driven display power in the wall image |
| [SR-021](SR-021.md) | AI-usage feeder on the hub (profile-gated, one identity, never green on failure) |
| [SR-022](SR-022.md) | Weight gauge fed from a verified vendor source, with the goal resident in the user's defi… |
| [SR-023](SR-023.md) | Bounded panel-local Bluetooth/audio broker |
| [SR-024](SR-024.md) | Offline bounded Door-motion image boundary |
| [SR-025](SR-025.md) | Bluetooth front door and A2DP sink |
| [SR-026](SR-026.md) | Verified LCUS-2 amplifier actuator |
| [SR-027](SR-027.md) | Panel audio survives a USB re-enumeration |
| [SR-028](SR-028.md) | Merged audio bus and the panel output switch |
| [SR-029](SR-029.md) | Panel microphone legs to the desktop input and the Bluetooth mic return |
| [SR-030](SR-030.md) | Panel presentation and thermal telemetry collector |
| [SR-031](SR-031.md) | ProjectM preset payload as a declared deployment dependency |
| [SR-032](SR-032.md) | Panel-owned display-off executor |
| [SR-033](SR-033.md) | Responsive grid-stepped rocker with guarded apply |
| [SR-034](SR-034.md) | Per-connection volume-apply health |
| [SR-035](SR-035.md) | Capability-led weekly filesystem trim |
| [SR-036](SR-036.md) | HEVC decode-profile proof at wall firstboot |
| [SR-037](SR-037.md) | Desktop S/PDIF retry preserves systemd start-limit protection |
| [SR-038](SR-038.md) | USB audio and relay re-enumeration recovery |
| [SR-039](SR-039.md) | Removable audio hardware defers deployment without hiding switch or daemon failures |
| [SR-041](SR-041.md) | Bounded merged-bus visualizer telemetry and the optional ProjectM PCM stream |
| [SR-042](SR-042.md) | Outbound-initiated remote access and LAN subnet routing |
| [SR-043](SR-043.md) | Centralised LLM gateway distinct from the AI CLI lane |
| [SR-044](SR-044.md) | Dev-PC wake actuation and measured readiness state |
| [SR-045](SR-045.md) | Self-hosted remote-desktop relay and service-mode client |
| [SR-046](SR-046.md) | Continuity of the panel player sign-in across a reimage |
| [SR-047](SR-047.md) | Two LLM lanes, one of which cannot reach a cloud provider |
| [SR-048](SR-048.md) | Call bridge through the panel |
| [SR-049](SR-049.md) | Hub recovery evidence and boot accounting, always on |
| [SR-050](SR-050.md) | Hub recovery supervisor: measured early kill, quarantine and sshd restart |
| [SR-051](SR-051.md) | Hub reset device, shutdown hand-off and loop brake |
| [SR-060](SR-060.md) | Profile-gated Sure household ledger |
| [SR-061](SR-061.md) | Immutable Sure dependency pins |
| [SR-062](SR-062.md) | Sure own-login LAN TLS route |
| [SR-063](SR-063.md) | Inert Sure bridge preparation |
| [SR-064](SR-064.md) | Sure reporting controls and AI off |
| [SR-065](SR-065.md) | LAN-only scheduled Sure logical backup |
| [SR-066](SR-066.md) | Sure T3 secret handoff |
| [SR-067](SR-067.md) | AI-usage feeder: second Claude account reader (opt-in); the retired Gemini source refused… |
| [SR-068](SR-068.md) | AI-usage feeder: a dead login goes grey and stays grey |
| [SR-069](SR-069.md) | AI-usage feeder: the Codex reader reports why it failed |
| [SR-070](SR-070.md) | Sleep feeder: the myAir score as the NagLight sleep gauge, one identity, status-only jour… |
| [SR-071](SR-071.md) | Sleep feeder: the nightly data contract - night key, frozen stamp, 14:00 rule, never a ma… |
| [SR-072](SR-072.md) | Sleep feeder: standard-library myAir sign-in, and a dead login goes grey and stays grey |
| [SR-073](SR-073.md) | Weight feeder: a daily resting heart rate gauge from the same Google Health connection (o… |
| [SR-074](SR-074.md) | Sleep feeder: first boot installs it when the hub's .env says SLEEP_ENABLED=true, and the… |
| [SR-075](SR-075.md) | Sleep and heart knobs: one set of names from the deploy tooling to the hub, sleep on and … |
| [SR-076](SR-076.md) | AI CLI provisioning: the hub installs exactly the CLIs its enabled consumers need, from p… |
| [SR-077](SR-077.md) | AI CLI provisioning is transactional: staged, activated through an owned record, checked … |
| [SR-078](SR-078.md) | AI CLI provisioning failure is visible and self-healing: its own supervised unit, a retry… |
| [SR-079](SR-079.md) | AI CLI service account and unit wiring: one effective account for both consumers, the Cod… |
| [SR-080](SR-080.md) | AI CLI two-level status: installed versus consumer-verified, each login separately, crede… |
| [SR-081](SR-081.md) | Panel rings follow the AI-usage sources: gaugeRings derived from AI_USAGE_SOURCES at ever… |
| [SR-082](SR-082.md) | Desktop S/PDIF relaunch backoff and alsaloop spin recovery |
| [SR-083](SR-083.md) | One capped log store and a low-disk alarm on the panel |
| [SR-084](SR-084.md) | Touch-filter protection survives a reboot: a private state directory, deleted by OFF, car… |
| [SR-085](SR-085.md) | One hub alert path: ntfy, rate-limited per key, journaled, once per episode |
| [SR-086](SR-086.md) | Hub telemetry record with thermal, throttle and frequency alarms |
| [SR-087](SR-087.md) | Hub low-disk alarm on NVMe filesystems only |
| [SR-088](SR-088.md) | Hub watched jobs from one table |
| [SR-089](SR-089.md) | Hub liveness probe with one bounded, redacted evidence bundle per incident |
| [SR-090](SR-090.md) | The wall image carries the panel's compositor freeze watchdog |
| [SR-091](SR-091.md) | Hub monitoring installed by firstboot behind one knob per component |
| [SR-093](SR-093.md) | One press of the panel's power button never shuts it down; two within 5 s do |
| [SR-094](SR-094.md) | The first press reaches the kiosk as a readable warning, or is reported |
| [SR-095](SR-095.md) | AI-usage feeder: each source read on its own schedule, backing off when a vendor objects |
| [SR-096](SR-096.md) | AI-usage gauges every minute: the timer, the freshness target, and a Claude token renewed… |
| [SR-097](SR-097.md) | The tracker checks a bearer token on every /api/* POST, and every hub poster sends it |
| [SR-098](SR-098.md) | Finance-Auditor reads its serving periods from a read-only directory and its expected wee… |
| [SR-099](SR-099.md) | Finance-Auditor waits for Sure, the ledger it reads, an unhealthy or absent ledger never … |
| [SR-100](SR-100.md) | Sure is started by its own unit and switched by SURE_ENABLED, never by COMPOSE_PROFILES |
| [SR-101](SR-101.md) | Every unit file the wall autoinstall places is also installed by wall-firstboot |
| [SR-102](SR-102.md) | NVMe scratch volume: an 18 GiB ext4 LV with project quotas, created non-destructively |
| [SR-103](SR-103.md) | The scratch mount guard every writer runs before it starts and before every new file |
| [SR-104](SR-104.md) | Enforced budgets on the scratch volume: one hard project quota per writer, sized to keep … |
| [SR-105](SR-105.md) | Door relay: the doorbell's one RTSP session re-served on the LAN, pinned, authenticated, … |
| [SR-106](SR-106.md) | Door relay measurement and the cutover/rollback tooling |
| [SR-107](SR-107.md) | Door recorder: copy-only, video-only 10-minute segments on the scratch volume behind the … |
| [SR-108](SR-108.md) | Meeting recording: one state machine, and no indicator no capture |
| [SR-109](SR-109.md) | Meeting recording: both directions in one Opus file, inside hard bounds on the panel |
| [SR-110](SR-110.md) | Meeting recordings leave the panel only by the hub pulling them, verified, then deleted |
| [SR-111](SR-111.md) | Meeting recordings age out of the hub's 2 GiB quota |
| [SR-112](SR-112.md) | The frame-sync timer carries the Owner's 30-minute cadence, arms without a prior run, and… |
| [SR-113](SR-113.md) | OtterTube downloader: a daily, unit-owned, per-item ytdl-sub run on the scratch volume, i… |
| [SR-114](SR-114.md) | OtterTube's curated list is finite by construction and capped at 480p |
| [SR-115](SR-115.md) | OtterTube's catalogue: OtterTube's own indexer, a hard-linked publication, the list's tit… |
| [SR-116](SR-116.md) | OtterTube follows the scratch writer rules: a guard before every container, a clean stop … |
| [SR-117](SR-117.md) | OtterTube served on one LAN-only name: the web build, the catalogue and the publication w… |
| [SR-121](SR-121.md) | The nightly hub backup reports its verified success to the unified backup lane as nightly… |
| [SR-122](SR-122.md) | The hub records a 5-minute metrics snapshot, kept a year |
| [SR-123](SR-123.md) | The hub writes a daily row at 10:00 and a revision at 14:05 |
| [SR-124](SR-124.md) | The metrics log is charted on the LAN, its raw watch sources recorded, and archived weekl… |
| [SR-125](SR-125.md) | OtterTube's update channel: three exact names served byte for byte from a folder of its o… |
| [SR-126](SR-126.md) | The OtterTube site and the video library are switched by separate knobs; an empty site kn… |
| [SR-127](SR-127.md) | The update folder's publication contract |
| [SR-128](SR-128.md) | Hub camera motion detector: the event source for motion clips, the panel's pinned engine,… |
| [SR-129](SR-129.md) | Motion clips cut copy-only from the rolling recording, by event time, to the panel's disp… |
| [SR-130](SR-130.md) | Clips re-encoded on the iGPU in a low-priority batch, the copy kept as the fallback |
| [SR-131](SR-131.md) | Motion clips storage: a guarded, quota-capped area, 1 year capped at 100 GB |
| [SR-132](SR-132.md) | The library backup runs FileBackup's single-store layout (CurrentBackup and BackupHistory… |
| [SR-133](SR-133.md) | The library backup store layout is a knob, legacy by default, so a stack delivery changes… |
| [SR-134](SR-134.md) | The library is read-only to both backup services, except the ingest destinations the bash… |
| [SR-135](SR-135.md) | The output switch has a fourth position, Panel (`builtin`), that plays the merged bus out… |
| [SR-136](SR-136.md) | The Panel position's vocabulary is spelled the same everywhere, and a state file from bef… |
| [SR-137](SR-137.md) | Automatic patching waits while the hub is under a maintenance hold |
| [SR-138](SR-138.md) | Kids kiosk image: one stick installs Ubuntu and OtterTube and boots into it |
| [SR-139](SR-139.md) | The kids kiosk mirrors to a TV, and losing the TV does not affect it |
| [SR-140](SR-140.md) | The room speakers sleep with the screen: fade, relay off, and the reverse |
| [SR-141](SR-141.md) | The speaker-sleep behaviour has a persisted on/off preference reachable through the audio… |
| [SR-142](SR-142.md) | The library backup schedule is off until a knob turns it on, so a reimage cannot arm it |
| [SR-143](SR-143.md) | Every close of the amplifier relay in the Speaker position settles before audio fades in |
| [SR-144](SR-144.md) | The desktop's S/PDIF level is adjustable from the panel and persisted |
| [SR-145](SR-145.md) | A panel device or level request survives a burst, and a pairing window and a scan outlive… |
| [SR-146](SR-146.md) | The hub detector tells the panel what it sees: the door event feed |
| [SR-147](SR-147.md) | The wall image carries the panel's door motion source and hub port to the broker |
| [SR-148](SR-148.md) | Door clips on the media drive: provisioned, guarded, capped behind a hard quota, shared r… |
| [SR-149](SR-149.md) | A dropped media drive is seen, loses no event and is put back |
| [SR-150](SR-150.md) | The USB audio adapter's Mute and volume buttons work, and Mute toggles |
| [SR-155](SR-155.md) | A camera's own relay: one upstream connection, re-served with the camera's own login |
| [SR-156](SR-156.md) | Audio offered to a consumer that asks, withheld from one that does not, kept by nothing o… |
| [SR-157](SR-157.md) | Room presence outside the excluded zones, never dropped while someone is there |
| [SR-158](SR-158.md) | Presence leaves the detector as state changes only, never a picture |
| [SR-159](SR-159.md) | The presence runtime: onnxruntime from the reviewed wheelhouse, models pinned by hash |
| [SR-160](SR-160.md) | Presence refuses to run on a placeholder, and is measured against a declared budget |
| [SR-161](SR-161.md) | A cloud-less camera's clock is set from the hub |
| [SR-162](SR-162.md) | A bounded training capture of a camera's streams on the media drive |
| [SR-163](SR-163.md) | The hub voice listener hears the room only behind three locks, and ships with none of the… |
| [SR-164](SR-164.md) | The listener reads the microphone only while it may: a hold, MINI-SERV's own state and th… |
| [SR-165](SR-165.md) | The wake-word engine runs only around sound that stands out, under an optional hard ceili… |
| [SR-166](SR-166.md) | Room sound is never stored, and what was said leaves the process only as one post to MINI… |
| [SR-167](SR-167.md) | A request is heard as EntertainmentPC's own session hears it, and its text is posted to M… |
| [SR-168](SR-168.md) | The voice runtime: sherpa-onnx 2.0.1 from a hash-pinned lock, the models pinned by size a… |
| [SR-169](SR-169.md) | The household can tell whether the hub is listening, and why not |
| [SR-170](SR-170.md) | The camera page's viewer: a third go2rtc with no listener, serving the door's two streams… |
| [SR-171](SR-171.md) | The page's gate: cameras.<domain> on the LAN and the tailnet only, every camera behind th… |
| [SR-172](SR-172.md) | The shared login: every camera behind it, a bcrypt hash only, never the password; the doo… |
| [SR-173](SR-173.md) | The source allow-list: the page's gate admits only the LAN, the tailnet and ranges ruled … |
| [SR-174](SR-174.md) | One straightened door picture: the panel's projection by default, tunable by knobs, on th… |
| [SR-175](SR-175.md) | Tailnet clients reach the stack's published ports with their own address |
| [SR-176](SR-176.md) | A room capture is kept for offline re-scoring only when asked, and never on the hub's disk |
| [SR-178](SR-178.md) | Speech-to-text as the wake word is measured on one frozen evaluation set, on the dev PC o… |
| [SR-179](SR-179.md) | The macgames site: three classic-Mac games served to OtterTube on one fixed, LAN-only name |
| [SR-180](SR-180.md) | The macgames site is off until its knob is exactly true; a fresh hub has none |
| [SR-181](SR-181.md) | Night sleep: the root helper's sleep verb, the executor and the suspend |
| [SR-182](SR-182.md) | Night sleep: the knobs and the clock edges |
| [SR-183](SR-183.md) | Night sleep: the holds (music, a release, recent SSH use) |
| [SR-184](SR-184.md) | After any resume: the resume stamp, the screen per policy, the amplifier and the camera |
| [SR-185](SR-185.md) | The root helper's sandbox can write the power run directory; the lock and the saved brigh… |
| [SR-189](SR-189.md) | The office PC link: the wall-devpc account and its one key |
| [SR-190](SR-190.md) | The office PC link: the link program and the v2 line protocol |
| [SR-191](SR-191.md) | The office PC link: the run directory and the state file (schema 2) |
| [SR-192](SR-192.md) | The sensor power policy counts the office PC link as a configured wake input |
| [SR-193](SR-193.md) | The office PC link: the presence gate (WALL_DEVPC_SEND_PRESENCE) and its file |
| [SR-194](SR-194.md) | The office PC link: the follow setting (WALL_DEVPC_FOLLOW_DISPLAY) reaches the shell |
| [SR-195](SR-195.md) | The office PC link: the local presence publication's directory and the sensor unit's sand… |
| [SR-196](SR-196.md) | Root's wake check accepts the follow rule's two sources (localPresence, devpcDisplay) |
| [SR-197](SR-197.md) | AI-usage feeder: the Antigravity source (agy run by its own collector unit; two pools, fo… |
| [SR-198](SR-198.md) | Each hub unit loads only the stack .env keys its program reads, and the AI tools inherit … |
| [SR-208](SR-208.md) | The hub pushes a signed OtterTube build to the kids kiosk, and only that build installs |
| [SR-209](SR-209.md) | The kids kiosk reinstalls itself from an install-image partition that survives the reinst… |
