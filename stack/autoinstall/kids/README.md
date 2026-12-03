# The kids kiosk image (SN-053, SR-138, SR-139, SR-208, SR-209)

One USB stick turns the **spare mini-PC** (Celeron N3350, 8 GB, Intel HD 500,
two HDMI outputs, Intel 7265 Wi-Fi, a 128 GB SATA SSD) into a kids' touch
kiosk: Ubuntu 24.04 and OtterTube installed unattended, booting straight into
OtterTube full screen on a USB touch monitor. A TV on the other HDMI socket may
show the same picture; **attaching, unplugging or switching off the TV never
disturbs the kiosk** (the Owner, 2026-11-01).

It is the third image beside the hub (`../user-data`) and the wall panel
(`../wall/`). Its installer mechanisms are the panel's, step for step; what
differs is below.

## The session

```
tty1 autologin (kiosk) -> /usr/local/sbin/kids-kiosk-shell -> kids-kiosk.sh
   -> sway -c /etc/kids-kiosk/sway.config        restarted if it exits
        -> kids-outputs.sh                       the touch output + one mirror per other output
        -> kids-app-loop.sh                      OtterTube, restarted if it exits
```

**Sway, not cage.** Cage shows one client and can neither map a touchscreen to
one output nor mirror, so with a TV attached the touches would land on the
wrong screen. Sway maps touch with `input type:touch map_to_output`, and keeps
OtterTube on its own workspace (`kiosk`) on the touch output. Sway has no
built-in mirroring: `kids-outputs.sh` starts one `wl-mirror` per extra output
and kills it when that output goes away, before it touches anything else.

**The touch output** is `KIDS_TOUCH_OUTPUT` in `/etc/kids-kiosk/kids.env`
when that output is present: a connector such as `HDMI-A-1`, or better its
"make model serial" as `swaymsg -t get_outputs` prints them, which follows the
monitor to whichever socket it is in. Unset, the session keeps the output it
chose first (STICKY, so a TV plugged in later never takes the kiosk because
its connector sorts first), and chooses the first active output by name only
when it has none. **Set it on the real box**: with nothing configured and the
TV already on at boot, the first-by-name rule can still pick the TV.

**It ends with sway.** Sway does not kill what it exec'd. `kids-outputs.sh`
and `kids-app-loop.sh` exit when sway's IPC goes away, their output never
touches sway's stdout, and `kids-kiosk.sh` kills any survivor before starting
sway again. Without that a dead session left a script spinning a core and held
the launcher's pipe open: a black screen until reboot (the independent review,
2026-11-01).

**No shell behind it** (WI-221 M1). The kiosk account's login shell is
`kids-kiosk-shell`, which firstboot renders: it ignores SIGINT, SIGQUIT and
SIGTSTP from its first line, undefines the keys that send them on the
terminal, runs only on tty1, and execs `kids-kiosk.sh`, which ignores them
too. Ctrl+C at the autologin, in the 3 s restart gap or on the crash screen
therefore reaches no prompt. (Before, an interactive bash ran a profile.d hook,
and one Ctrl+C before it gave a shell.)

**No key bindings, no Xwayland, no swaynag.** There is nothing to exit to.
Alt+F4 still closes OtterTube (its own escape hatch); the app loop brings it
back.

## Two accounts

`kiosk` runs the session and nothing else: no sudo, a locked password, and
`DenyUsers kiosk` in sshd, because OtterTube is a browser that loads remote
sites. `kidsops` (the installer's identity user) holds the SSH key and
NOPASSWD sudo, and nothing runs as it. SSH in as `kidsops`.

## Configuration

`/etc/kids-kiosk/kids.env` (root, 0600; see `kids.env.example`). After editing
it: `sudo /usr/local/sbin/kids-firstboot.sh && sudo systemctl restart getty@tty1`.
Firstboot owns two keys of OtterTube's `config.json` and sets them on every
run (WI-221 M3): the contained YouTube player (`youtubePlayer: "contained"`)
and touch controls (`settings.controlsProfile: "touch"`). Every other key is
kept as OtterTube or a parent wrote it, and the catalogue is written only when
the file has none. A parent who changes the controls profile in OtterTube gets
touch back at the next boot.

## Handing the kiosk to a child

Before the screen is given to a child, the operator:

1. **Sets the parent PIN** in OtterTube's parent area, on the touch screen.
   Until one is set the parent area is open to anyone, and firstboot says so
   in the journal at every boot. The image never sets one.
2. **Checks it**: `ssh kidsops@<kiosk> sudo kids-status` must say
   `parent PIN: set`, with the contained player and touch controls (exit 0;
   exit 1 while no PIN is set).
3. **Decides External sites** in the parent area. It is a parent's choice and
   the image leaves it as OtterTube's default; `kids-status` reports it.

## Building

```sh
bash vmtest/export-ottertube.sh --out vmtest/.out-kids/kids-app      # Node >= 24, network; a few minutes
bash vmtest/export-apt.sh --target kids --out vmtest/.out-kids/apt --src-iso <ubuntu-24.04.x-live-server-amd64.iso>
bash vmtest/build-repacked-iso.sh --target kids --src-iso <same iso>  # SIM; KIDS_SITE_DIR=<materialised dir> for production
```

Production seeds come from HomeHub (`Materialize-Deploy.ps1 -Image kids`:
SSH key, Wi-Fi, hub address, timezone, the disk serial). Run the builders on
WSL's own filesystem, not `/mnt/c`.

## Updates after the first install (SR-208, SR-209)

The Owner's ruling (HomeHub open-items A80, 2026-12-03): after the USB stick,
the kiosk is updated from the hub over SSH, the way the wall panel is, and a
full reflash boots the install image from a partition of the kiosk's own. Both
go through `kids-push.sh`, run where the operator's key for `kidsops` lives
(the hub or the operator's PC; it is not installed on the kiosk), which runs
the kiosk's own root halves through `sudo -n`.

**A new OtterTube build.** Sign the export, then push it:

```sh
bash vmtest/make-kids-update.sh --tarball ottertube-<c7>-linux-x64.tar.gz --key <update key, PEM>
bash stack/autoinstall/kids/kids-push.sh app --host <kiosk> --dir <folder holding the three files>
```

The private key never enters this repo. On the kiosk, `kids-app-update`
installs the build only when `update-linux-x64.json` verifies against
`KIDS_UPDATE_PUBKEY` in `/etc/kids-kiosk/kids.env` (OtterTube's own
update-signing public key, base64 SPKI; empty refuses every push), names a
clean build for its commit, matches the tarball, and the tarball holds only
`app/` with a setuid-root `chrome-sandbox`. It keeps the previous build as
`app.old`, restarts OtterTube (the session's app loop starts the new one) and
reports the version and commit running; `kids-push.sh` fails unless that is
the build it pushed. `kids-app-update status` and `kids-app-update rollback`
on the kiosk (or `kids-push.sh status`) cover the rest.

**A reflash.** The disk carries an install-image partition (8 GB ext4, label
`kids-image`, at `/var/lib/kids-image`; user-data lists the partitions
explicitly, ESP, /boot, image, /). Put a kids ISO there, then reflash:

```sh
bash stack/autoinstall/kids/kids-push.sh image   --host <kiosk> --iso kids-repacked.iso
bash stack/autoinstall/kids/kids-push.sh reflash --host <kiosk> --yes   # ERASES the kiosk
```

`kids-image install` copies the ISO at its stated SHA-256 and writes a GRUB
entry (`kids-reinstall`) that boots it with `loopback` and
`iso-scan/filename=` into `/nocloud-reinstall/`, a seed the builder generates
from the pinned one (`vmtest/lib/kids_reinstall_seed.py`): the same install,
except that it keeps the partition table, remakes ESP, /boot and /, and
PRESERVES the image partition. The entry is never the default; `reflash --yes`
chooses it for one boot (`grub-reboot`). After the reinstall, firstboot puts
the entry back. A kiosk installed before this change has no image partition
and needs the USB stick once. A reinstall loses what lives on / (the parent
PIN and settings in OtterTube's config, the kiosk's own SSH host keys).

## Tests

| Command | Proves |
|---|---|
| `bash vmtest/test-kids-session.sh --app <tarball>` | TC-1621..1627 in `ubuntu:24.04` with exactly `packages.list`: the tarball unpacks with chrome-sandbox setuid root; every library resolves; firstboot renders correctly and leaves a parent's config alone; then, as `kiosk` with **the setuid sandbox on**, headless sway with this `sway.config`: OtterTube fullscreen on the touch output, a TV plugged (mirror shown), unplugged (30 samples over 3 s, nothing moves, the mirror is removed), replugged; same OtterTube process throughout |
| `bash vmtest/test-kids-builder.sh` | TC-1628..1629: the sim seed; each production refusal; each tarball refusal |
| `bash stack/autoinstall/kids/tests/kids-outputs.test.sh` | TC-1627: the touch-output choice (skips without `jq`) |
| `bash stack/autoinstall/kids/tests/kids-update.test.sh` | TC-2380..2382, as an ordinary user: a signed build installs, runs and rolls back, and each bad build is refused with the running one unchanged; the image partition's copy and GRUB entry; the hub's push against stub ssh |
| `bash stack/autoinstall/kids/tests/kids-firstboot.test.sh` | TC-2384, as an ordinary user: OtterTube's owned keys merged into a fresh and an existing `config.json`, others and a parent's catalogue kept; the login shell started on a real pty survives SIGINT, SIGQUIT and SIGTSTP with no shell reading input; the profile.d hook removed; the no-PIN warning and `kids-status` |
| `pytest tests/test_kids_image.py` | TC-2383: the explicit partitions, the reinstall seed (preserves only the image partition, the same install otherwise) and the confirm seed still dropping the disk pin |

Each session check was mutation-tested on 2026-11-01: dropping the kiosk
workspace rule, reversing the mirror, not killing a gone TV's mirror,
overwriting `config.json`, ignoring `KIDS_TOUCH_OUTPUT`, and removing both
the outputs script's exit-with-sway and the launcher's backstop each turned a
named check red. Removing the `>/dev/null` on sway's `exec` lines (with the
backstop) did NOT: the scripts already exit with sway and release the pipe, so
that redirect is a second layer no test isolates. The builder's tarball check
was found by the first real ISO build (a live pipe into `grep -q` under
pipefail); its test now reproduces that and fails without the fix.

## NOT proven

- **The kiosk lock-down and hand-over** (WI-221 M1..M3): proven on a pty and
  a scratch tree only. Not proven: a real keyboard on tty1 through agetty and
  login; that OtterTube honours the hand-written player and controls keys on
  the kiosk (read from its source, not run); the Owner's hand-over itself.
- **Real hardware**: an install on the spare mini-PC; real HDMI hotplug (a TV
  switched off may keep its hotplug line up, so the mirror keeps drawing to it,
  which is harmless, or drop it, which is the tested case); real touch
  (the container has no input devices); Wi-Fi (Hyper-V has no radio, so the
  lab installs on a wire).
- **GPU cost**: wl-mirror fell back from dmabuf to screencopy without a GPU;
  its cost on the HD 500, and OtterTube's frame rates and video decode on the
  N3350, are unmeasured. `intel-media-va-driver` is installed so hardware decode
  can be tried without a reimage.
- **Audio**: pipewire is installed; which sink (touch monitor or TV) is used is
  wireplumber's default and has not been chosen.
- **Updates and reflash** (SR-208, SR-209) are proven on a scratch tree and
  stub ssh only. Not proven: a push from the hub to the real kiosk; that the
  spare mini-PC boots UEFI (the layout assumes it); that curtin installs this
  explicit layout and honours `preserve` on the reinstall (the root partition
  is `size: -1`); that casper finds the ISO by `iso-scan/filename=` from an
  ext4 partition; that the partition and its ISO survive a reinstall; and how
  the confirm seed's interactive storage screen treats a disk entry with no
  selector. All need the lab (HomeHub WI-310).
- **OtterTube's own display choice** follows Electron's "primary display",
  which moved to the TV whenever one appeared (its log). Sway kept the window in
  place in every test, so nothing visible happened.
- **The firmware**: the panel's Insyde boot-entry workaround is not carried; the
  spare mini-PC's firmware has not been seen to drop its boot entry.
