# Kids Kiosk image: second independent review (2026-11-28)

**What was reviewed.** The Kids Kiosk image (SN-053, SR-138, SR-139, LLR-1414..1419, LLR-1439) as merged in
`8a07d0a` (2026-11-01) and `73b2e98` (2026-11-04), read at `claude_online` `aa27f97`. The image's files have not
changed since `8cbbdc3` (`stack/autoinstall/kids/`) and `cbf7570` (`vmtest/assert-iso-payload.sh`,
`vmtest/test-kids-builder.sh`). In scope: `stack/autoinstall/kids/*` (user-data, firstboot, session scripts,
sway config, packages.list, README), `vmtest/lib/kids.sh`, `vmtest/export-ottertube.sh`, the kids branches of
`build-repacked-iso.sh`, `make-gate-iso.sh` and `export-apt.sh`, and the session and builder tests. Where a finding
depends on what OtterTube does on this image, OtterTube's `desktop/src/main` was read at its local checkout.
HomeHub's half (`Materialize-Deploy -Image kids`, `BuildKidsKioskBootableUSB.cmd`) was not reviewed; only its
FOLLOWUPS entries about this image were read.

**Who and how.** An independent reviewer (Claude Opus 5.5, unattended, for HomeHub WI-221). Reading only, plus the
checks listed under *What was run*. The first review (Opus medium: round 1 NO-GO, fixed in `2aa897c`; round 2 GO,
its minors fixed in `8cbbdc3`) is recorded in those commit messages. This review was formed separately and
re-examined the areas the first one closed rather than relying on them.

**The bar applied.** A machine a young child uses unsupervised: no way out of the kiosk, no screen that stays black
or unusable, no secret or parent control the child's account can reach, and an update and recovery story.

**Severity scale** (the first review's): BLOCKER (must not build or install), MAJOR (fix or explicitly accept before
the stick goes to the child), MINOR (fix soon; not a hand-over stopper alone), NIT.

## Verdict

**No BLOCKER. Six MAJOR, eight MINOR, four NIT.** The session design is sound, and the first review's fixes hold:
sway's children end with it, the touch output is sticky, the operator account is separate and key-only, and the
TV hot-plug path is well tested. Building a stick for a **lab or VM install is fine as-is**. Handing the installed
box to a child is not, until M1 (a keyboard escape to a shell), M2 (the parent area is open on a fresh install)
and M3 (OtterTube settings this image owes) are fixed. M4 to M6 need a fix or a recorded decision from the Owner.

| Severity | Count | Findings |
|---|---|---|
| BLOCKER | 0 | |
| MAJOR | 6 | M1 to M6 |
| MINOR | 8 | m1 to m8 |
| NIT | 4 | n1 to n4 |

## MAJOR

### M1. Ctrl+C while the kiosk account logs in drops to a bash prompt on tty1

- **Where:** `stack/autoinstall/kids/kids-firstboot.sh:119-134` (the getty autologin and the
  `/etc/profile.d/zz-kids-kiosk.sh` hook); `stack/autoinstall/kids/kids-kiosk.sh:13`, `:39-64` (no signal traps).
- **What's wrong:** the session is started by an interactive bash login shell, which execs `kids-kiosk.sh` from
  the last file in `/etc/profile.d`. Before it gets there, `/etc/profile` runs `/etc/bash.bashrc` and every other
  `profile.d` script, on a text console that has the keyboard. In interactive bash, Ctrl+C during a startup file
  abandons the rest of the file and gives a prompt. Reproduced here: a pty-driven `bash -i` whose startup file
  sleeps and then execs gave an interactive prompt on one Ctrl+C. The prompt runs as `kiosk`.
  The console is a text console with the keyboard at every boot, and whenever `kids-kiosk.sh` itself stops. The
  script has no traps, so one Ctrl+C or Ctrl+\ during its 3 s restart gap or its 5-minute crash screen (`:61`)
  kills it. The login shell has already been replaced by `exec`, so getty logs `kiosk` in again, and the window
  reopens. A child mashing a keyboard at boot can land on a shell. A young child gets a screen they cannot use.
  An older child gets a shell as the account that owns OtterTube's PIN file (m4).
- **Suggested fix:** don't start the kiosk from an interactive shell. Two ways:
  - Run the session from a systemd unit: `User=kiosk`, `PAMName=login`, `TTYPath=/dev/tty1`, `StandardInput=tty`,
    `Restart=always`, conflicting with `getty@tty1`.
  - Or make `kiosk`'s login shell a small root-owned wrapper that runs `trap '' INT QUIT TSTP`, then
    `stty intr undef quit undef susp undef`, then execs `kids-kiosk.sh`. Give the account no bash at all.

  Either way, add `trap '' INT QUIT TSTP` at the top of `kids-kiosk.sh`. Add a session-test case that sends
  SIGINT to the session's controlling terminal and asserts no shell appears.

### M2. A fresh install has no parent PIN, so the parent area is open to the child

- **Where:** `stack/autoinstall/kids/kids-firstboot.sh:86-103` seeds only `{catalog}`. `README.md` has no
  hand-over step. OtterTube `desktop/src/main/parent-auth.ts:13-15`: "The parent area stays open until a PIN is
  set".
- **What's wrong:** nothing in the image sets a PIN, checks for one, or tells the person installing it to set one.
  Until a parent enrols, the child can use every parent-side function. That includes the settings, turning External
  sites on, game-pack installs from a folder (which opens a GTK file chooser on the filesystem), users and the
  catalogue address. The image is unattended by design, so the first person to touch the screen after the install
  may be the child.
- **Suggested fix:** pick one of these and record it.
  - A hand-over checklist in the README, saying the PIN must be set before the screen is given to the child. Add a
    `kidsops` check (an ssh one-liner or a `kids-status` script) that reports whether
    `~kiosk/.config/ottertube/parent-auth.json` holds a PIN record.
  - Or have HomeHub's secret tooling materialise `parent-auth.json`, so the box comes up already locked. That file
    holds an scrypt record, not the PIN, but handle it as a secret: stage it like `site/kids.env`, install it
    `0600 kiosk:kiosk`, and delete the payload copy.

### M3. OtterTube settings this image owes are not seeded

- **Where:** `stack/autoinstall/kids/kids-firstboot.sh:92-96`. It writes `config.json` only when a catalogue is
  set, only when the file is absent, and only `{catalog}`. HomeHub `FOLLOWUPS.md`, entry of 2026-11-06, names three
  settings the kiosk must have before a release.
- **What's wrong:**
  - **`youtubePlayer: contained`.** OtterTube defaults to `standard` (`desktop/src/main/config.ts:161`, `:313`),
    and the follow-up says `kids-firstboot.sh` must write `contained`, replacing a first-run `standard`.
  - **`controlsProfile: "touch"`.** Without it, the follow-up says, Explore can come up empty on a device whose
    profile is `auto` (OtterTube assumption 764).
  - **External sites turned on once.** Nothing in this repo mentions any of the three (grep for `youtubePlayer`,
    `controlsProfile` and `External sites` finds nothing).

  As built, the kiosk gets the standard YouTube player, and possibly an empty Explore section, on a touch-only box.
- **Suggested fix:** decide which `config.json` keys the image owns (at least `youtubePlayer` and
  `controlsProfile`). Have firstboot merge them into the existing file with `jq`, so a parent's other keys are kept,
  instead of writing only on a missing file. Write it atomically, as `kiosk`, before the session starts. Add a TC in
  `test-kids-session.sh` for a fresh file and for one OtterTube has already written. If External sites must stay a
  parent's choice, put it on the M2 hand-over checklist.

### M4. The internet-facing browser engine is never updated

- **Where:** `stack/autoinstall/kids/user-data:224-227` (unattended-upgrades covers OS packages only).
  `README.md`, NOT proven / Updates: "This image updates OtterTube by reimaging until a Linux channel exists".
  HomeHub open item A80 is still open.
- **What's wrong:** OtterTube bundles Electron (`^44.9.1`), and with it Chromium. It loads remote content: YouTube
  players, trusted sites and advertisers' pages. It sits on a child's machine with a setuid sandbox helper, and
  nothing updates it. The OS gets security updates, but the one component that parses untrusted web content
  falls further behind every week. "Reimage" has no trigger, cadence or owner.
- **Suggested fix:** before hand-over, record the Owner's choice. Options:
  - a reimage cadence with a date (for example, after each Electron security release, or monthly);
  - or a `kidsops`-run update script that swaps `/opt/kids-kiosk/app` for a verified tarball made by
    `export-ottertube.sh`, keeping the previous copy to roll back to.

  In either case, put the Electron and Chromium versions into `build-info.json`, and have a staleness check report
  them, so an old engine is visible.

### M5. The hub-only DNS (the blocklists) can be bypassed over IPv6

- **Where:** `stack/autoinstall/kids/user-data:54-66`.
- **What's wrong:** the comment says the hub's resolver "carries the blocklists, and for the kids it is the point".
  But `use-dns: false` is set only under `dhcp4-overrides`. Netplan with networkd leaves IPv6 link-local
  addressing and router-advertisement acceptance on by default, and networkd takes RDNSS servers from RAs (and from
  DHCPv6) by default. If the home router advertises an IPv6 DNS server, which is common on ISP routers,
  systemd-resolved gets a second, unfiltered server for `wlp2s0`. It can then send queries there, silently.
  Nothing limits outbound DNS (53, 853) to the hub either, so the filter is advisory. Not checked on the real
  network: it depends on the router's RAs.
- **Suggested fix:** in the netplan block, add `ra-overrides: {use-dns: false}` and
  `dhcp6-overrides: {use-dns: false}`, or `accept-ra: false` if IPv6 isn't wanted. Consider an nftables rule that
  allows 53/udp+tcp and 853/tcp only to the hub. Add a lab or hardware check that `resolvectl dns wlp2s0` lists
  only the hub.

### M6. The stick ships whatever OtterTube `dev` is at build time

- **Where:** `vmtest/export-ottertube.sh:32` (`REF` defaults to `dev`). HomeHub `FOLLOWUPS.md` (Kids Kiosk entry):
  `BuildKidsKioskBootableUSB.cmd` "re-exports from `dev` itself unless `-SkipApp`".
- **What's wrong:** OtterTube's `dev` is its integration branch; its AGENTS.md says `main` moves only on the
  operator's word. The bytes that reach the child are whatever was merged most recently, and nothing in this repo
  pins, records or checks which OtterTube commit was reviewed for the kiosk. The commit is in the tarball's name
  and `build-info.json`, but nothing compares it to an approved one. The session test has run against `cad7233`,
  `e5f0b56` and `e0bc681`, each a different `dev`.
- **Suggested fix:** keep the approved OtterTube commit (or a release tag) in a tracked file, for example
  `stack/autoinstall/kids/ottertube.ref`. Make `export-ottertube.sh` default to it. Make
  `stage_kids_app_into_payload` refuse a tarball whose `build-info.json` commit differs, unless an explicit
  override is given and logged. Re-run the session test whenever the pin moves.

## MINOR

### m1. Ctrl+Alt+F-keys leave the kiosk for a dead-end login prompt

- **Where:** `stack/autoinstall/kids/sway.config:7-15` has no keyboard options. `vmtest/build-repacked-iso.sh:450`
  even advertises Ctrl+Alt+F2.
- **What's wrong:** sway handles the XF86Switch_VT keysyms itself, whatever its config says, so Ctrl+Alt+F2..F12
  switch to logind's on-demand gettys. Neither account can log in there (both passwords are locked), so the child
  is left at a text login prompt until someone presses Ctrl+Alt+F1. On a text console, during a sway restart or
  the crash screen, Ctrl+Alt+Del reboots and the default SysRq mask allows reboots. Needs a keyboard; a child can
  plug one in.
- **Suggested fix:** add `input type:keyboard xkb_options srvrkeys:none` to `sway.config`. Set
  `NAutoVTs=0` and `ReserveVT=0` in a logind drop-in. Mask `ctrl-alt-del.target`. Set `kernel.sysrq=0` (the
  operator has SSH). Change the builder's banner to say SSH is the console for this target.

### m2. Physical boot paths are open: the stick, GRUB and the firmware

- **Where:** `vmtest/build-repacked-iso.sh:305` (timeout 10) and `:365` (`set default=0`: pinned, unattended,
  destructive). `stack/autoinstall/kids/user-data:89-98`. README (no hand-over section).
- **What's wrong:**
  - If the firmware boots USB first, the install stick (or a copy of it) reinstalls the kiosk with no prompt
    after 10 s, and the parent's OtterTube settings and PIN go with it.
  - The stick carries the Wi-Fi PSK in plain text in `/nocloud/user-data`.
  - On the installed system, Esc at boot, or Ubuntu's recordfail menu after a pulled plug (likely on a kids'
    machine), stops at the GRUB menu, and a pressed arrow key stops its countdown.
  - The GRUB menu offers recovery mode and `e` to edit the kernel line.

  None of this is mentioned for this image.
- **Suggested fix:** add a README hand-over section: a firmware setup password, the internal disk first in the boot
  order, USB boot off after the install, and the stick stored away from the children (it holds the Wi-Fi key and
  wipes the box). In a late-command, set `GRUB_RECORDFAIL_TIMEOUT=0` and `GRUB_DISABLE_RECOVERY=true`, and
  consider a GRUB superuser so only the default entry boots without a password.

### m3. OtterTube can leave a black screen with no message, and one comment says otherwise

- **Where:** `stack/autoinstall/kids/kids-app-loop.sh:27-29` and `:33-39`; `kids-firstboot.sh:145`. OtterTube
  `desktop/src/main/main.ts:216-224`.
- **What's wrong:** the app loop restarts OtterTube only when its process exits. Three cases leave the screen black,
  with the cause only in the journal:
  - **A corrupt or unreadable `config.json`.** OtterTube deliberately stays hidden with a tray icon, and sway has
    no tray.
  - **A hung main process.**
  - **A missing app.** The loop sleeps an hour.

  `kids-firstboot.sh:145` says the session "will show NOT INSTALLED", but nothing shows it on screen.
- **Suggested fix:** add a liveness check to the app loop. If no `app_id ottertube` view has been in sway's tree
  for N seconds, kill and restart OtterTube, and after repeated failures put a visible message on the touch output
  (a minimal Wayland client, or stop sway and print on tty1 as `kids-kiosk.sh` already does). Correct the
  firstboot message.

### m4. The PIN record belongs to the child's session account

- **Where:** OtterTube `desktop/src/main/parent-auth.ts:3-5` (scrypt, N=2^15, PIN of 4 to 8 digits) and `:17-19`
  (recovery is deleting `parent-auth.json`, "which needs access to the operator's OS account, which is the
  point"). On this image the file lives in `kiosk`'s home and belongs to `kiosk`.
- **What's wrong:** OtterTube's recovery model assumes the OS account belongs to the operator. Here it is the
  child's session account. Anything running as `kiosk`, such as the M1 shell or a compromised OtterTube main
  process, can delete the record (the parent area reopens) or copy it. A 4-digit PIN under these scrypt
  parameters falls to an offline search in minutes on ordinary hardware. Only reachable after an escape, hence
  MINOR.
- **Suggested fix:** fix M1 first. Then record this as an accepted risk, or move the PIN record somewhere `kiosk`
  cannot delete: a root-owned directory with a narrow helper, which is OtterTube design work. Recommend 6 or more
  digits on the M2 checklist.

### m5. Touch-output edge cases: a returning monitor, and tablet-type touch panels

- **Where:** `stack/autoinstall/kids/kids-outputs.sh:38-47` (sticky by connector name) and `:75` (only
  `type:touch` is mapped). `vmtest/lib/kids.sh:161-165` (an unset `KIDS_TOUCH_OUTPUT` is only a warning).
- **What's wrong:** with `KIDS_TOUCH_OUTPUT` unset, switching the touch monitor off long enough to drop its
  hot-plug line (a child pressing its power button) makes the TV the touch output, and that choice sticks when
  the monitor comes back. OtterTube then lives on the TV, touch is mapped to the TV, and the touch monitor shows a
  letterboxed mirror, so touches land off target if the aspect ratios differ. Separately, some USB touch panels
  enumerate as tablet tools, not touch devices, and `input type:touch` would not map them.
- **Suggested fix:** remember the touch output by "make model serial", not by connector, and prefer it when it
  returns. Also map `type:tablet_tool`. Make setting `KIDS_TOUCH_OUTPUT` a required step after the first boot
  (on the M2 checklist), not only a builder warning.

### m6. The installed disk's secret locations are not asserted

- **Where:** `stack/autoinstall/kids/user-data:272-306` (step 7 checks presence and packages only).
- **What's wrong:** the Wi-Fi PSK ends up in the netplan file the installer writes, and the installer keeps a copy
  of the autoinstall data under `/var/log/installer`. Their modes are subiquity's defaults, which this repo
  neither sets nor checks. The image's own rule is that the browser account must not reach secrets, but no step
  proves that `kiosk` cannot read them. Not checked on an installed box (none exists).
- **Suggested fix:** add to step 7 (or to an `assert-installed.sh` kids target):
  - `/etc/netplan/*.yaml` is `0600 root`;
  - `/etc/cloud/cloud.cfg.d/*installer*` is not world-readable;
  - `runuser -u kiosk -- test ! -r` passes on each of those and on `/var/log/installer/autoinstall-user-data`.

  Fail the install otherwise.

### m7. The kiosk account is in groups it doesn't need

- **Where:** `stack/autoinstall/kids/user-data:267` (`usermod -aG video,input,render,audio kiosk`).
- **What's wrong:** the autologin session is a logind seat session, so sway gets its DRM and input devices through
  logind. Membership of `input` also lets any `kiosk` process read every keyboard and touch device directly, which
  the browser's account should not have.
- **Suggested fix:** drop `input`, and probably `video` and `render`. Confirm in `test-kids-session.sh`, or on the
  lab install, that sway still starts through logind.

### m8. The audio output is not chosen

- **Where:** `stack/autoinstall/kids/README.md`, NOT proven / Audio. No wireplumber configuration exists.
- **What's wrong:** with a TV attached, wireplumber's default sink may be the TV's HDMI audio. When the TV is
  switched off, or unplugged without the sink going away, the kiosk goes silent: a "broken" kiosk from a child's
  point of view.
- **Suggested fix:** pin the touch monitor's sink (or the analogue jack) with a wireplumber rule, and check it on
  the hardware.

## NIT

- **n1.** `stack/autoinstall/kids/user-data:232-234`: the comment says the builder's uid 1000 "= kiosk". Since
  `2aa897c`, uid 1000 is `kidsops` and `kiosk` is created later. It is harmless because 3a takes ownership with
  `chown -R 0:0`, but the comment is stale.
- **n2.** `stack/autoinstall/kids/README.md:60`: `kids-firstboot.sh && systemctl restart getty@tty1` restarts the
  session even when nothing changed (firstboot already restarts it when needed). It also does nothing when
  firstboot reports any failure. Say "re-run firstboot; it restarts the session if needed".
- **n3.** `stack/autoinstall/kids/kids-kiosk.sh:53-62`: the crash screen assumes the console is back in text mode.
  After sway dies by a signal, the VT can be left in graphics mode and the message isn't seen. Consider resetting
  the VT (for example `kbd_mode -a` and a terminal reset) before printing.
- **n4.** `stack/autoinstall/kids/kids-firstboot.service:7-8`: `After=` and `Wants=network-online.target` delay the
  first boot's autologin by up to the wait-online timeout when Wi-Fi isn't up, though nothing firstboot does needs
  the network. Drop both.

## Checked and found sound

- **The session ends with sway, and survivors are reaped.** `kids-outputs.sh` exits on EOF, the app loop needs two
  failed connects, the `exec` lines don't hold the launcher's pipe, and `pkill` covers all four process kinds.
- **The pid recorded for each mirror is wl-mirror's.** It comes from process substitution, not a pipe.
- **The kiosk compositor offers nothing to click past.** No key bindings, Xwayland or swaynag in `sway.config`.
  OtterTube's packaged build has no DevTools, and its application menu is null.
- **Operator and session accounts are separated.** `kidsops` holds the key and NOPASSWD sudo and nothing runs as it.
  `kiosk` has a locked password, the privileged-group refusal and `DenyUsers kiosk`.
- **`kids.env` is handled as a secret.** It is staged `0600` and deleted from the payload, and `kiosk.env` is
  rendered with `%q`. The payload is `git archive` of tracked files only, so ignored local secrets cannot ship.
- **The builder refuses what it should.** The production seam parses `allow-pw` and refuses an active
  placeholder, the SIM pin and a missing Wi-Fi block. The tarball checks need exactly one tarball, no `-dirty`
  build and a setuid-root `chrome-sandbox`, with no live pipe into `grep -q`.
- **The offline install's completeness check covers every baked package.** It runs after the purge in 3e, so 3e
  cannot silently remove one.
- **OtterTube's writes are crash-safe.** Its config and PIN files are written through `writeJsonAtomic`, with an
  fsync before the rename, which suits a box whose plug gets pulled.

## What was run (2026-11-28, Linux sandbox as root)

| Check | Result |
|---|---|
| `bash stack/autoinstall/kids/tests/kids-outputs.test.sh` (TC-1627) | 11 PASS, FAILURES=0 |
| `bash vmtest/test-kids-builder.sh` (TC-1628, TC-1629, TC-1658) | 15 PASS, 2 FAIL. Both failures are this environment: no `ssh-keygen` (the SIM seed case) and no `xorriso` (TC-1658) |
| `bash -n` on every kids script and the kids builders | all parse |
| `python3 scripts/check.py --tier smoke` | FAIL in 3 steps, none from the kids image. `test_ai_cli_service` fails when run as root. `gen_if_index` is stale. `check_docs` reports links to `../HomeHub/...` broken because the sibling checkout here is named `homehub`. Unit tests: 449 passed, 2 failed, 6 skipped |
| Bash startup-file Ctrl+C behaviour (M1) | reproduced in a pty: one Ctrl+C during the startup file gives an interactive prompt |

**Not run, or not checkable here:**
- `vmtest/test-kids-session.sh` (no Docker daemon).
- `stack/run-hermetic-tests.sh` (refuses root by design).
- shellcheck (not installed).
- An ISO build, a VM install and real hardware (out of scope).
- HomeHub's half of the stick build.
- Whether the home router advertises IPv6 DNS (M5).
- Where subiquity actually leaves the PSK on an installed disk (m6).
- OtterTube's behaviour on real touch hardware.
