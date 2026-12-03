#!/usr/bin/env python3
"""Config-level validation for the deploy stack (product-layer check).

No Docker on the dev box (verified), so runtime bring-up can't be exercised here.
This is the honest substitute the WI-4.7 note describes: static coverage checks
that catch the mistakes a `.env`/compose/Caddy edit most often introduces.

Checks (each prints PASS/FAIL; nonzero exit if any FAIL):
  1. Every `${VAR}` referenced in docker-compose.yml has a key in .env.example.
  2. Every `{$VAR}` referenced in caddy/Caddyfile is passed by the caddy
     service's `environment:` block in compose (Caddy only sees what compose
     hands it).
  3. Every host path in a compose bind-mount (`./x:...`) exists in the repo
     (an .example stand-in counts, since the real file is gitignored/seeded).
  4. Files referenced by autoinstall late-commands under the stack exist — for
     BOTH image targets (the AWOW core and the wall panel variant).
  4d. The admin portal's pinned addresses agree: caddy's static IP on the
     `admin` network is inside its subnet and outside its ip_range, admin-auth's
     --trusted-proxy-ip is exactly that IP, and ADMIN_NET_GATEWAY is the
     network's gateway.
  5. Every knob the wall panel's scripts read has a key in wall.env.example.
     The wall variant is configured by a shell-sourced env file rather than by
     compose, so check 1 cannot see it: without this, adding a `$WALL_FOO` read
     to a script would ship a silently-unset knob.

Stdlib only; regex-based (no PyYAML on the dev box). It does not claim to parse
YAML fully — it validates variable/file *coverage*, which is what a config repo
without a runtime can honestly assert. Runtime validation stays PENDING a Docker
host (docs/status.md).

Usage: python scripts/validate_config.py [--stack stack]
"""

import argparse
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def load(p):
    return p.read_text(encoding="utf-8") if p.exists() else ""


def env_keys(env_example_text):
    """KEY names defined in a .env file (KEY=value lines, ignoring comments)."""
    keys = set()
    for line in env_example_text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"([A-Za-z_][A-Za-z0-9_]*)=", line)
        if m:
            keys.add(m.group(1))
    return keys


def compose_var_refs(compose_text):
    """Every ${VAR} referenced anywhere in the compose file."""
    return set(re.findall(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::[-?][^}]*)?\}", compose_text))


def caddy_var_refs(caddy_text):
    """Every {$VAR} referenced in the Caddyfile (skip commented lines)."""
    refs = set()
    for line in caddy_text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        refs.update(re.findall(r"\{\$([A-Za-z_][A-Za-z0-9_]*)(?::[^}]*)?\}", line))
    return refs


def caddy_env_passed(compose_text):
    """The env keys the caddy service passes through (its environment: block).

    We approximate the caddy block as the lines from `  caddy:` to the next
    top-level service key, then read `NAME: ${...}` / `NAME: value` entries."""
    lines = compose_text.splitlines()
    passed = set()
    in_caddy = False
    in_env = False
    for line in lines:
        if re.match(r"^  caddy:\s*$", line):
            in_caddy = True
            continue
        if in_caddy and re.match(r"^  [A-Za-z0-9_-]+:\s*$", line):
            break  # next service
        if in_caddy and re.match(r"^    environment:\s*$", line):
            in_env = True
            continue
        if in_caddy and in_env:
            if re.match(r"^    [A-Za-z]", line) and not re.match(r"^      ", line):
                in_env = False  # left the environment: block
                continue
            m = re.match(r"^\s+([A-Za-z_][A-Za-z0-9_]*):\s", line)
            if m:
                passed.add(m.group(1))
    return passed


# The wall panel variant is configured by a shell-sourced env file, not by
# compose, so its knobs live in these NAMESPACES by convention. A reference to
# `${WALL_...}`/`${WIFI_...}`/`${SLEEP_...}`/`${MEDIA_...}`/`${NAVIDROME_...}`/
# `${PANDORA_...}` in a wall script is therefore a KNOB and must be declared in
# wall.env.example; anything else (ENV_FILE, MARKER, loop variables) is a local
# and is ignored. The namespace rule is what keeps this check free of false
# positives as the scripts grow — add a namespace here if a genuinely new family
# of knobs appears. `MEDIA_` was added by OI-15 (the panel's media pull) and
# OI-18 doubled its membership: MEDIA_{MUSIC,FRAME}_SHARE_UNC,
# MEDIA_{MUSIC,FRAME}_CIFS_CREDENTIALS and the shared MEDIA_CIFS_VERS.
# The OI-18 review (2026-08-04) then SHRANK it: the free-text MEDIA_CIFS_EXTRA
# became the enum MEDIA_CIFS_VERS, and MEDIA_{MUSIC,FRAME}_SOURCE_OVERRIDE
# stopped being configuration at all (it is `--bench-source FLOW=DIR` now). Both
# retired names are still NAMED in wall-sync.sh — as literals in its refusal
# list, without a `$`, so they are correctly not counted as reads here.
WALL_KNOB_NAMESPACES = (
    "WALL_",
    "WIFI_",
    "SLEEP_",
    "MEDIA_",
    "NAVIDROME_",
    "PANDORA_",
    # Sleep B (SR-182): NIGHT_SLEEP. Its own family so a reference to it in a
    # wall script must be declared like every other knob.
    "NIGHT_",
)

# Sleep B's two knobs and what a shipped value may be (SR-182, LLR-1644). The
# readers (wall-firstboot.sh, wall-sleep.sh, wall_night_admission.py) fall back
# safely on a bad value; the template must not depend on that.
NIGHT_SLEEP_MODES = ("suspend", "observe", "off")
NIGHT_ABSENCE_MIN_RANGE = (5, 600)


def night_sleep_problems(env_text):
    """Every way the template's night sleep values are unusable (empty = fine).

    NIGHT_SLEEP must be one of the three modes and WALL_NIGHT_ABSENCE_MIN a
    whole number of minutes, at most three digits, in 5..600. Only LIVE
    assignments are read; each key must appear exactly once.
    Implements: SR-182, LLR-1644
    """
    problems = []
    live = {}
    for line in env_text.splitlines():
        m = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line.strip())
        if m:
            live.setdefault(m.group(1), []).append(m.group(2).strip())
    for key in ("NIGHT_SLEEP", "WALL_NIGHT_ABSENCE_MIN"):
        if len(live.get(key, [])) != 1:
            problems.append("{} has {} live assignments (want exactly 1)".format(
                key, len(live.get(key, []))))
    mode = (live.get("NIGHT_SLEEP") or [""])[0]
    if mode not in NIGHT_SLEEP_MODES:
        problems.append("NIGHT_SLEEP={!r} is not one of {}".format(mode, ", ".join(NIGHT_SLEEP_MODES)))
    minutes = (live.get("WALL_NIGHT_ABSENCE_MIN") or [""])[0]
    low, high = NIGHT_ABSENCE_MIN_RANGE
    if not (re.fullmatch(r"\d{1,3}", minutes) and low <= int(minutes) <= high):
        problems.append("WALL_NIGHT_ABSENCE_MIN={!r} is not {}..{} minutes".format(minutes, low, high))
    return problems


def is_wall_knob(name):
    return name.startswith(WALL_KNOB_NAMESPACES)


def wall_env_keys(text):
    """Knob names declared in wall.env.example, INCLUDING commented-out ones.

    A commented `# NAVIDROME_USER=…` is a deliberate declaration of an optional
    knob (un-commenting it makes the household secret tooling demand its store
    key), so it counts as declared — the check is "is this knob documented",
    not "is this knob active"."""
    keys = set()
    for line in text.splitlines():
        m = re.match(r"#?\s*([A-Za-z_][A-Za-z0-9_]*)=", line.strip())
        if m:
            keys.add(m.group(1))
    return keys


def wall_knob_refs(paths):
    """Every namespaced knob a wall script/template/user-data actually reads.

    Covers the three substitution mechanisms the wall variant uses: shell
    `${KNOB}` / `$KNOB` reads, `@@KNOB@@` template placeholders (netplan), and
    `REPLACE_WITH_KNOB` tokens in the autoinstall user-data (which the household
    materialiser substitutes)."""
    refs = set()
    for p in paths:
        text = load(p)
        if not text:
            continue
        found = re.findall(r"\$\{([A-Za-z_][A-Za-z0-9_]*)", text)
        found += re.findall(r"\$([A-Z][A-Z0-9_]*)", text)
        found += re.findall(r"@@([A-Za-z_][A-Za-z0-9_]*)@@", text)
        found += re.findall(r"\bREPLACE_WITH_([A-Z][A-Z0-9_]*)", text)
        if p.name == "wall-wakeprep.sh":
            # These paths are supplied by the caller for hermetic tests. The
            # script reads nothing from wall.env.
            found = set(found) - {
                "WALL_WAKEPREP_USB_DIR", "WALL_WAKEPREP_RTC_WAKEALARM",
            }
        refs.update(n for n in found if is_wall_knob(n))
    return refs


def image_packages(packages_list_text):
    """Package names from a stack/autoinstall[/wall]/packages.list.

    THE LIST MOVED OUT OF THE user-data ON 2026-08-06. `packages:` runs during
    curtin's install step, before any late-command, so no local apt source can
    serve it — and the whole point of the offline work is that the install
    fetches nothing. Both images now ship `packages: []` and install from a repo
    of frozen .debs on the payload, driven by this file.

    Three rules, the same three vmtest/lib/common.sh read_packages_list, the
    user-data late-command and vmtest/assert-installed.sh implement: strip from
    `#` to end of line, strip all whitespace (a package name contains none),
    drop what is left if empty. Deliberately parseable in awk, sed, bash and
    Python, which is why it is not YAML.
    """
    names = set()
    for line in packages_list_text.splitlines():
        name = re.sub(r"#.*", "", line).strip()
        if name:
            names.add(name)
    return names


def _service_block(compose_text, name):
    """The text of one top-level service, `  name:` to the next `  other:`."""
    m = re.search(r"^  " + re.escape(name) + r":\s*$(.*?)(?=^  [A-Za-z0-9_-]+:\s*$|^\S)",
                  compose_text, re.M | re.S)
    return m.group(1) if m else ""


def admin_network_problems(compose_text):
    """Every way the admin portal's pinned addresses disagree (empty = fine).

    Regex over the text, like the rest of this file (stdlib only). It reads:
    the `admin` network's subnet/gateway/ip_range, caddy's ipv4_address on it,
    admin-auth's --trusted-proxy-ip, and caddy's ADMIN_NET_GATEWAY."""
    import ipaddress

    problems = []
    net = re.search(
        r"^  admin:\s*\n    ipam:\s*\n      config:\s*\n"
        r"        - subnet: *(\S+)\s*\n          gateway: *(\S+)\s*\n"
        r"          ip_range: *(\S+)", compose_text, re.M)
    if not net:
        return ["no `admin` network with a pinned subnet, gateway and ip_range"]
    try:
        subnet = ipaddress.ip_network(net.group(1))
        gateway = ipaddress.ip_address(net.group(2))
        ip_range = ipaddress.ip_network(net.group(3))
    except ValueError as e:
        return ["the `admin` network's ipam does not parse: %s" % e]

    caddy = _service_block(compose_text, "caddy")
    m = re.search(r"^      admin:\s*\n        (?:#[^\n]*\n\s*)*ipv4_address: *(\S+)",
                  caddy, re.M)
    if not m:
        return ["caddy has no static ipv4_address on the `admin` network"]
    caddy_ip = ipaddress.ip_address(m.group(1))

    if caddy_ip not in subnet:
        problems.append("caddy's %s is outside the admin subnet %s" % (caddy_ip, subnet))
    if caddy_ip in ip_range:
        problems.append("caddy's %s is inside ip_range %s, so a container that starts "
                        "first can take it" % (caddy_ip, ip_range))
    if caddy_ip == gateway:
        problems.append("caddy's address is the bridge gateway %s" % gateway)
    if not ip_range.subnet_of(subnet):
        problems.append("ip_range %s is not inside the subnet %s" % (ip_range, subnet))

    auth = _service_block(compose_text, "admin-auth")
    tp = re.findall(r"--trusted-proxy-ip=(\S+)", auth)
    if tp != ["%s/32" % caddy_ip]:
        problems.append("admin-auth --trusted-proxy-ip is %s, not exactly caddy's %s/32"
                        % (tp or "absent", caddy_ip))

    gw = re.search(r"^      ADMIN_NET_GATEWAY: *(\S+)", caddy, re.M)
    if not gw or gw.group(1) != str(gateway):
        problems.append("caddy's ADMIN_NET_GATEWAY is %s, not the admin bridge gateway %s"
                        % (gw.group(1) if gw else "absent", gateway))
    return problems


def bind_mount_paths(compose_text, stack):
    """Host paths from `./x:...` bind mounts, resolved under the stack dir."""
    paths = []
    for m in re.findall(r"-\s+\./([^:\s]+):", compose_text):
        paths.append(stack / m)
    return paths


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stack", default="stack")
    args = ap.parse_args()
    stack = REPO / args.stack

    compose = load(stack / "docker-compose.yml")
    env_example = load(stack / ".env.example")
    caddy = load(stack / "caddy" / "Caddyfile")

    fails = 0

    def check(cond, ok_msg, bad_msg):
        nonlocal fails
        if cond:
            print("PASS", ok_msg)
        else:
            print("FAIL", bad_msg)
            fails += 1

    if not compose:
        print("FAIL docker-compose.yml not found under", stack)
        sys.exit(1)

    # 1. compose ${VAR} coverage
    keys = env_keys(env_example)
    # COMPOSE_PROJECT_NAME is compose's own variable (it defaults to the stack
    # directory's name), not a knob: the external Actual volume is named after
    # it (SR-099), and pinning it in the template would rename every volume.
    missing = sorted(compose_var_refs(compose) - keys - {"COMPOSE_PROJECT_NAME"})
    check(
        not missing,
        "every ${{VAR}} in compose has an .env.example key ({} vars)".format(
            len(compose_var_refs(compose))
        ),
        "compose vars missing from .env.example: " + ", ".join(missing),
    )

    # 1b. SURE IMAGE KNOBS (2026-10-10). The fork image and its source ref must be
    # non-empty (an empty SURE_IMAGE makes compose reference the default silently),
    # and each digest knob is the bake-time pin export-images.sh verifies - a
    # malformed one would only be noticed at bake, so catch it here.
    env_vals = dict(re.findall(r"^([A-Z][A-Z0-9_]*)=(.*)$", env_example, re.M))
    for knob in ("SURE_IMAGE", "SURE_SOURCE_REF"):
        check(env_vals.get(knob, "").strip() != "",
              "{} is set in .env.example".format(knob),
              "{} is missing or empty in .env.example".format(knob))
    for knob in ("SURE_POSTGRES_IMAGE_DIGEST", "SURE_REDIS_IMAGE_DIGEST"):
        check(re.fullmatch(r"sha256:[0-9a-f]{64}", env_vals.get(knob, "").strip()) is not None,
              "{} is a sha256:<64 hex> digest".format(knob),
              "{} is not sha256:<64 hex> in .env.example".format(knob))
    for knob in ("SURE_POSTGRES_IMAGE_TAG", "SURE_REDIS_IMAGE_TAG"):
        check(re.fullmatch(r"[^@\s]+", env_vals.get(knob, "").strip()) is not None,
              "{} is a plain tag (no @digest)".format(knob),
              "{} is empty or contains @ in .env.example".format(knob))

    # 2. Caddy {$VAR} passed by caddy service env
    passed = caddy_env_passed(compose)
    caddy_missing = sorted(caddy_var_refs(caddy) - passed)
    check(
        not caddy_missing,
        "every Caddyfile {{$VAR}} is passed by the caddy service ({} vars)".format(
            len(caddy_var_refs(caddy))
        ),
        "Caddyfile vars not passed by caddy service env: " + ", ".join(caddy_missing),
    )

    # 3. bind-mount host paths exist (an .example stand-in counts)
    for p in bind_mount_paths(compose, stack):
        exists = p.exists() or Path(str(p) + ".example").exists()
        check(
            exists,
            "bind-mount source present: {}".format(p.relative_to(REPO)),
            "bind-mount source missing (no file or .example): {}".format(
                p.relative_to(REPO)
            ),
        )

    # 4. autoinstall referenced files exist (files the late-commands cp/enable).
    # Kept in step with user-data: firstboot, the per-boot powertune unit, and the
    # WI-10.10 backup-drive standby unit + its script (which lives under stack/
    # backup/ and is run in place from the stack dir, like homehub-backup.service).
    for ref in (
        "autoinstall/homehub-firstboot.service",
        "autoinstall/firstboot.sh",
        "autoinstall/powertune.service",
        "autoinstall/powertune.sh",
        "backup/systemd/backup-standby.service",
        "backup/backup-standby.sh",
        # The backup service proper. Added 2026-08-08, when verify-hub.sh found
        # `homehub-backup.timer` NOT-FOUND on a healthy hub: these two shipped in
        # every payload ever built and no late-command ever copied them, so the
        # nightly backup had never fired on any machine. Check 4b below is the
        # generalisation that would have caught it.
        "backup/systemd/homehub-backup.service",
        "backup/systemd/homehub-backup.timer",
        "backup/backup.sh",
        "backup/restore.sh",
        # The LIBRARY backup (E2) — the FileBackup container's host side. Same
        # three-part shape as the pair above (unit + timer + script) plus the
        # container's own config, which late-command 5c installs to
        # /etc/homehub-backup/filebackup.json. That JSON is tracked rather than
        # site-seeded because every path in it is container-internal: no secret,
        # no serial, nothing site-specific.
        "backup/systemd/homehub-library-backup.service",
        "backup/systemd/homehub-library-backup.timer",
        "backup/library-backup.sh",
        "backup/filebackup.json",
        # The store-layout knob (SR-133): the legacy wrapper library-backup.sh
        # hands a `legacy` run to, and the single-store config late-command 5c
        # installs beside filebackup.json.
        "backup/library-backup-legacy.sh",
        "backup/filebackup-store.json",
        # The WALL panel variant (SR-016/SR-017): a second image target with its
        # own late-commands, so it needs its own coverage. Every file below is
        # cp'd or enabled by autoinstall/wall/user-data.
        "autoinstall/wall/meta-data",
        "autoinstall/wall/wall.env.example",
        "autoinstall/wall/wall-firstboot.service",
        "autoinstall/wall/wall-firstboot.sh",
        "autoinstall/wall/wall-door-stream.service",
        "autoinstall/wall/wall-wakeprep.service",
        "autoinstall/wall/wall-wakeprep.sh",
        "autoinstall/wall/wall-sleep.service",
        "autoinstall/wall/wall-wake.service",
        "autoinstall/wall/wall-sleep.sh",
        "autoinstall/wall/wall-kiosk.sh",
        "autoinstall/wall/install-wall-capabilities.sh",
        "autoinstall/wall/wall-sensors.service",
        "autoinstall/wall/configure-touch-filter.sh",
        "autoinstall/wall/render-touch-filter.py",
        "autoinstall/wall/wall-touch-filter.service",
        "autoinstall/wall/wall-touch-filter-sleep",
        # SR-023 — the Bluetooth front door. The renderer is the validator, so a
        # missing one is not a panel that falls back to a safe default; it is a
        # firstboot step that cannot run, leaving the adapter in whatever state
        # BlueZ powered it up with. That is the state this whole group exists to
        # stop being the answer.
        "autoinstall/wall/configure-bluetooth.sh",
        "autoinstall/wall/render-bluetooth.py",
        "autoinstall/wall/wall-bluetooth-apply.py",
        "autoinstall/wall/wall-bluetooth-pairing.py",
        # The pairing agent proper. Shelling out to `bluetoothctl --agent` only
        # looked like it registered one: becoming the DEFAULT agent is a
        # separate RequestDefaultAgent call, so a window would open and then
        # reject the pairing it was opened for.
        "autoinstall/wall/wall-bluetooth-agent.py",
        "autoinstall/wall/wall-bluetooth.service",
        # The A2DP sink overrides. Without these bluealsa runs the stock
        # source+sink profile and bluealsa-aplay runs inside a user namespace
        # that cannot attach the panel's dmix segments -- so pairing succeeds
        # and nothing is ever audible, which is the worst way for this to fail.
        "autoinstall/wall/wall-bluealsa-override.conf",
        "autoinstall/wall/wall-bluealsa-aplay-override.conf",
        "panel-access/install-gateway.py",
        "panel-access/stage-gateway.sh",
        "autoinstall/wall/wall-sensors-dbus.conf",
        "panel-access/validate-panel-access.py",
        "panel-access/install-renderer-config.py",
        "panel-access/docker-compose.access.yml",
        # OI-15 — the media pull. The unit + the script + the manifest generator
        # the script invokes as its post-step (a synced cache with no manifest is
        # a panel that shows no music at all, so the generator is as load-bearing
        # as the sync itself).
        "autoinstall/wall/wall-sync.service",
        "autoinstall/wall/wall-sync.sh",
        "autoinstall/wall/wall-media-manifest.py",
        # OI-16a — the resume hook (WantedBy=suspend.target): without it a panel
        # on SLEEP_MODE=suspend syncs only at boot, which in practice is ~never.
        "autoinstall/wall/wall-sync-resume.service",
        # OI-18 — the frame flow's own cadence. storage-map §4d puts the
        # frame-video share on a ONE-MINUTE accessibility-checked timer while the
        # music pull stays boot/resume/on-demand, so the two flows cannot share a
        # unit. Without the .timer the frame videos refresh only at boot, and
        # nothing on the panel would say so — the flow is designed to be quiet
        # when its source is asleep, which is exactly what "never runs" looks
        # like from the journal.
        "autoinstall/wall/wall-sync-frame.service",
        "autoinstall/wall/wall-sync-frame.timer",
        # Read by wall-firstboot.sh rather than by user-data, but just as fatal
        # if absent — a panel with no netplan has no network at all (no RJ45).
        "autoinstall/wall/netplan-wifi.yaml.template",
        # IF-005 — the soname -> package map the wall builder asserts against
        # (vmtest/lib/common.sh assert_electron_runtime_deps). Without it the
        # builder cannot tell whether the image installs what the shell's
        # Electron runtime loads, and a missing library is a black wall.
        "autoinstall/wall/electron-runtime-deps.tsv",
    ):
        check(
            (stack / ref).exists(),
            "autoinstall file present: stack/{}".format(ref),
            "autoinstall file missing: stack/{}".format(ref),
        )

    # 4a. AI CLI integration (SR-079/080): the account/status/updater scripts exist,
    # .env.example carries the provisioning knobs exactly once plus a default
    # credential path for every source it lists, and firstboot only ever
    # SCHEDULES provisioning (a --run there would wait on a download).
    for ref in ("ai-cli/ensure-ai-account.sh", "ai-cli/ai-cli-status.sh",
                "ai-cli/install-updater-controls.sh"):
        check((stack / ref).exists(),
              "AI CLI integration file present: stack/{}".format(ref),
              "AI CLI integration file missing: stack/{}".format(ref))
    env_lines = env_example.splitlines()
    for knob in ("AI_CLI_PROVISION", "AI_CLI_PROVISION_RETRY_MINUTES",
                 "AI_USAGE_CLAUDE_CREDENTIALS", "AI_USAGE_CLAUDE2_CREDENTIALS",
                 "AI_USAGE_OPENCODE_AUTH"):
        n = sum(1 for l in env_lines if re.match(r"{}=.+".format(knob), l))
        check(n == 1, ".env.example sets {} exactly once".format(knob),
              ".env.example sets {} {} times (want 1, with a value)".format(knob, n))
    firstboot_text = load(stack / "autoinstall" / "firstboot.sh")
    check("provision-ai-clis.sh\" --schedule" in firstboot_text
          and "provision-ai-clis.sh --run" not in firstboot_text
          and "provision-ai-clis.sh\" --run" not in firstboot_text,
          "firstboot schedules AI CLI provisioning and never runs it inline",
          "firstboot must call provision-ai-clis.sh --schedule and never --run")

    # 4b. EVERY SHIPPED SYSTEMD UNIT IS ACTUALLY INSTALLED BY SOMETHING.
    #
    # Check 4 asks "does the file this list names exist?", which is the wrong
    # direction: it can only catch a reference to a missing file, never a file
    # that nothing references. On 2026-08-08 that was the gap — stack/backup/
    # systemd/ held three units, user-data copied one, and homehub-backup.service
    # and .timer rode along in every payload without being installed anywhere
    # systemd would look. `systemctl is-enabled homehub-backup.timer` answered
    # NOT-FOUND on a hub that had been "working" for months. Nothing in this
    # repo could have noticed, because a unit file that exists and is never
    # referenced is indistinguishable from one that is deliberately optional.
    #
    # So: enumerate the units on disk and require each to be named by a
    # late-command or by firstboot. A deliberately-unused unit is fine; it just
    # has to be listed here, which makes leaving it out a decision.
    #
    # MATCHED ON INSTALL LINES ONLY, not on the whole file, and the first draft of
    # this check got that wrong. Both missing units were named in the pre-fix
    # tree — but homehub-backup.service was named in a COMMENT ("runs from the
    # stack dir like homehub-backup.service"), so a plain substring search over
    # the file counted the prose as evidence and reported only the .timer. A
    # check that a comment can satisfy is a check that rewards writing about the
    # work instead of doing it. An installation is a line that puts the unit
    # under /etc/systemd/system or hands its name to `systemctl enable`.
    unit_install_lines = [
        line
        for p in (
            stack / "autoinstall" / "user-data",
            stack / "autoinstall" / "firstboot.sh",
            stack / "autoinstall" / "wall" / "user-data",
            stack / "autoinstall" / "wall" / "wall-firstboot.sh",
        )
        if p.exists()
        for line in load(p).splitlines()
        if "/etc/systemd/system" in line or "systemctl enable" in line
    ]
    unit_installers = "\n".join(unit_install_lines)
    # Units that exist on purpose without being installed by an image. Empty
    # today; an entry here is a claim someone has to defend.
    unit_exemptions = set()
    orphan_units = []
    # stack/recovery joined 2026-10-05 (hub recovery, SR-049..SR-051): six
    # units installed by firstboot step 6g, one of them only ENABLED by the
    # knob - the install line is unconditional, so the check holds. `*.slice`
    # joined with it: homehub-filebackup.slice is a unit like any other, and a
    # slice nothing installs would leave the backup's peak unmeasured silently.
    # stack/monitoring joined 2026-10-22 (SN-048, SR-085..SR-089): eight units,
    # all installed by firstboot step 6h; each timer is only ENABLED by its knob.
    # stack/meetings joined 2026-10-22 (WSN-097, SR-110/SR-111): four units,
    # installed by firstboot step 6g-meetings; the timers only ENABLED by the knob.
    for unit_dir in (stack / "backup" / "systemd", stack / "samba", stack / "autoinstall",
                     stack / "recovery", stack / "monitoring", stack / "meetings", stack / "media-arr",
                     stack / "frigate"):
        if not unit_dir.is_dir():
            continue
        for unit in (sorted(unit_dir.glob("*.service")) + sorted(unit_dir.glob("*.timer"))
                     + sorted(unit_dir.glob("*.slice"))):
            if unit.name in unit_exemptions:
                continue
            if unit.name not in unit_installers:
                orphan_units.append(str(unit.relative_to(stack)))
    check(
        not orphan_units,
        "every shipped systemd unit is referenced by an installer",
        "unit file(s) shipped but installed by NOTHING - they reach the box and "
        "systemd never sees them: " + ", ".join(orphan_units),
    )

    # 4c. EVERY PAYLOAD FILE A LATE-COMMAND TOUCHES MUST EXIST **AND BE TRACKED**.
    #
    # ADDED 2026-08-29 after a review round found the relay's two new files
    # UNTRACKED while every check on this dev PC passed. That combination is the
    # dangerous one, and nothing here could see it:
    #
    #   * check 4 asks "does the file exist?" — it did, in the working tree;
    #   * check 4b asks "is every shipped unit installed by something?" — it was;
    #   * the ISO build does NOT copy the working tree. `copy_repo_into_payload`
    #     in vmtest/lib/common.sh bakes `git ls-files` output, deliberately, so
    #     that a gitignored .env can never be flashed into an image.
    #
    # So an untracked file is PRESENT for every check and ABSENT from the ISO.
    # The new late-commands are unguarded `install`/`cp`/`chmod` list items, and
    # curtin HALTS the install on a non-zero one — meaning the flash produces no
    # box at all, with the only symptom being a curtin error late in the run.
    #
    # THIS IS DERIVED FROM user-data, NOT HAND-MAINTAINED. Check 4's list is
    # written by hand and therefore records what somebody remembered; this reads
    # the late-commands themselves, so a new line cannot arrive uncovered.
    #
    # Only the UNGUARDED top-level list items are parsed — `install`, `cp` and
    # `curtin in-target -- chmod`. Anything inside a `bash -c '…'` or a block
    # scalar carries its own guard (`[ -f … ] ||`) and is deliberately allowed to
    # reference generated, gitignored paths such as stack/.env and site/.
    payload_roots = ("/opt/homehub/", "/opt/wall-panel/")
    tracked = set()
    try:
        out = subprocess.run(
            ["git", "-C", str(REPO), "ls-files"],
            capture_output=True, text=True, timeout=120,
        )
        if out.returncode == 0:
            tracked = {line.strip() for line in out.stdout.splitlines() if line.strip()}
    except Exception:
        tracked = set()

    def payload_rel(token):
        """/target/opt/homehub/x -> 'x'; /opt/wall-panel/x -> 'x'; else None."""
        t = token[len("/target"):] if token.startswith("/target/") else token
        for root in payload_roots:
            if t.startswith(root):
                return t[len(root):]
        return None

    refs = {}          # repo-relative path -> the user-data file that names it
    for ud_rel in ("autoinstall/user-data", "autoinstall/wall/user-data"):
        ud_text = load(stack / ud_rel)
        for raw in ud_text.splitlines():
            line = raw.strip()
            if not line.startswith("- "):
                continue
            cmd = line[2:].strip()
            if "bash -c" in cmd:
                continue          # guarded; see the note above
            m = re.match(r"^(install|cp)\s+(.*)$", cmd)
            if m:
                # The SOURCE is the first non-flag word; the destination is the
                # last. Only the source is a payload file we must carry.
                #
                # A FLAG THAT TAKES A VALUE MUST TAKE ITS VALUE WITH IT. Dropping
                # only the words starting with `-` leaves the MODE behind, so
                # `install -m 0644 <src> <dst>` yields "0644" as the source, which
                # maps to no payload path and is silently discarded — and EVERY
                # unit file on both images is installed exactly that way. The
                # first version of this check did that and therefore asserted
                # nothing about 12 of the 30 paths, including the relay's own unit
                # file. Found by testing the parser rather than reading it.
                words, skip_next = [], False
                for w in m.group(2).split():
                    if skip_next:
                        skip_next = False
                        continue
                    if w.startswith("-"):
                        # separated forms take the next word; `-m0644` carries it
                        if w in ("-m", "-o", "-g", "-t", "-S", "--mode", "--owner", "--group"):
                            skip_next = True
                        continue
                    words.append(w)
                if len(words) >= 2:
                    rel = payload_rel(words[0])
                    if rel:
                        refs.setdefault(rel, ud_rel)
                continue
            m = re.match(r"^curtin\s+in-target\s+--target=\S+\s+--\s+chmod\s+\S+\s+(.*)$", cmd)
            if m:
                for w in m.group(1).split():
                    rel = payload_rel(w)
                    if rel:
                        refs.setdefault(rel, ud_rel)

    missing_file, untracked = [], []
    for rel, ud_rel in sorted(refs.items()):
        if not (REPO / rel).exists():
            missing_file.append("{} (named by {})".format(rel, ud_rel))
        elif tracked and rel not in tracked:
            untracked.append("{} (named by {})".format(rel, ud_rel))
    check(
        not missing_file,
        "every file a late-command install/cp/chmod names exists ({} paths)".format(len(refs)),
        "late-command(s) name payload file(s) that DO NOT EXIST - curtin halts the "
        "install on a failed list item, so this flashes no box at all: "
        + ", ".join(missing_file),
    )
    if tracked:
        check(
            not untracked,
            "every file a late-command names is GIT-TRACKED (the ISO bakes git ls-files, not the worktree)",
            "late-command(s) name payload file(s) that are PRESENT HERE but UNTRACKED. "
            "vmtest/lib/common.sh copy_repo_into_payload bakes `git ls-files`, so these "
            "would be absent from the ISO and curtin would HALT the install: "
            + ", ".join(untracked)
            + "  -- fix with: git add <path>",
        )
    else:
        print("SKIP git ls-files unavailable - cannot check late-command files for tracking")

    # 4d. THE ADMIN PORTAL'S PINNED ADDRESSES AGREE (ADMIN_PORTAL_PLAN §4.4).
    #
    #     Three things outside Docker's control name addresses on the `admin`
    #     network, each in a different place: Caddy's static ipv4_address,
    #     admin-auth's --trusted-proxy-ip (the ONE peer allowed to assert
    #     X-Forwarded-*), and ADMIN_NET_GATEWAY (where Caddy reaches the
    #     host-networked Technitium console). Each is correct alone and the set
    #     is only correct together: a trusted-proxy value that drifts from
    #     Caddy's address leaves admin-auth trusting a stranger, and a static
    #     address inside ip_range can be handed to whatever starts first.
    admin_problems = admin_network_problems(compose)
    for msg in admin_problems:
        check(False, "", "admin portal: " + msg)
    if not admin_problems:
        check(True, "admin portal: caddy's static address, admin-auth's "
              "--trusted-proxy-ip and ADMIN_NET_GATEWAY agree with the pinned "
              "`admin` network", "")

    # 4e. EVERY HOST KNOB A SCRIPT READS IS DECLARED IN .env.example.
    #
    # Check 1 covers compose's ${VAR}s, but the host features firstboot and the
    # stack/*/setup-*.sh scripts switch on are read straight from .env with the
    # `_env_val NAME` helper, and nothing compared those names to the template.
    # A knob read and never declared is one no operator can discover, and the
    # unset-variable defects of 2026-09-18 (TAILSCALE_ENABLED, AI_CLI_ENABLED)
    # were exactly host knobs. Matched on `_env_val NAME` call sites, so the
    # helper's own definition (`_env_val() {`) is not a read.
    host_knob_files = [stack / "autoinstall" / "firstboot.sh"] + sorted(stack.glob("*/setup-*.sh"))
    host_knobs = {}
    for path in host_knob_files:
        for name in re.findall(r"\b_env_val[ \t]+([A-Z][A-Z0-9_]*)\b", load(path)):
            host_knobs.setdefault(name, path.relative_to(stack).as_posix())
    undeclared_host = sorted(n for n in host_knobs if n not in keys)
    check(
        not undeclared_host,
        "every host knob read with _env_val is declared in .env.example ({} knobs in {} files)".format(
            len(host_knobs), len(host_knob_files)
        ),
        "host knobs read but NOT declared in .env.example: "
        + ", ".join("{} ({})".format(n, host_knobs[n]) for n in undeclared_host),
    )

    # 5. wall-panel knob coverage (the .env-example equivalent for image 2).
    wall_dir = stack / "autoinstall" / "wall"
    wall_env = wall_dir / "wall.env.example"
    if wall_env.exists():
        declared = wall_env_keys(load(wall_env))
        consumers = [
            wall_dir / "wall-firstboot.sh",
            wall_dir / "wall-sleep.sh",
            wall_dir / "wall-wakeprep.sh",
            wall_dir / "wall-kiosk.sh",
            wall_dir / "wall-sync.sh",
            wall_dir / "netplan-wifi.yaml.template",
            wall_dir / "user-data",
        ]
        used = wall_knob_refs(consumers)
        undeclared = sorted(used - declared)
        check(
            not undeclared,
            "every wall-panel knob is declared in wall.env.example ({} knobs)".format(
                len(used)
            ),
            "wall knobs read but NOT declared in wall.env.example: "
            + ", ".join(undeclared),
        )
        night = night_sleep_problems(load(wall_env))
        check(
            not night,
            "wall.env.example's night sleep knobs are in range (NIGHT_SLEEP enum, "
            "WALL_NIGHT_ABSENCE_MIN 5..600)",
            "wall.env.example night sleep knobs: " + "; ".join(night),
        )

    # 5b. No firstboot script may stop a unit its OWN unit `Requires=`.
    #
    #     THE RUN THIS EXISTS BECAUSE OF: 20260809-145118. firstboot.sh step 1b
    #     runs `systemctl stop docker.socket docker` to move /var/lib/docker onto
    #     its own LV, and homehub-firstboot.service said `Requires=docker.service`.
    #     systemd propagates STOPS across Requires=, so the script SIGTERMed
    #     itself one second in — LV created and formatted, never mounted, and
    #     every step after it skipped. 0 of 15 image tars loaded, no stack, no
    #     DNS, and the panel failed too because it resolves everything by name.
    #     Six failing checks, one cause, three hours to find out.
    #
    #     This is a two-file bug: each file is correct alone and the pair is
    #     fatal, which is exactly the shape a static check catches and a reader
    #     does not. `Wants=` + `After=` gives the ordering without the coupling.
    #     GENERALISED 2026-08-29 BEYOND THE FIRSTBOOT UNITS. The pairing is not
    #     really "a unit and its own script": it is "a unit that Requires= X" and
    #     "a script that stops X while that unit may be activating". The crossplay
    #     relay unit re-created the exact bug from the other side — it is enabled
    #     from the ISO, so on boot 1 it is activating while firstboot.sh step 1b
    #     stops docker to carve the LV, and a `Requires=docker.service` on it put
    #     it right back in the blast radius. Each file was correct alone. Again.
    for unit_rel, script_rel in (
        ("autoinstall/homehub-firstboot.service", "autoinstall/firstboot.sh"),
        ("autoinstall/wall/wall-firstboot.service", "autoinstall/wall/wall-firstboot.sh"),
        ("game-isolation/homehub-gunmaster3-relay.service", "autoinstall/firstboot.sh"),
        ("game-isolation/homehub-game-isolation.service", "autoinstall/firstboot.sh"),
        # Enrolled 2026-09-19 with the private LLM lane. The pair passes today;
        # enrolling it is what keeps it passing, which is the entire point of a
        # list that a new lane can silently fail to join.
        ("llm-isolation/homehub-litellm.service", "autoinstall/firstboot.sh"),
        ("llm-isolation/homehub-llm-isolation.service", "autoinstall/firstboot.sh"),
        # Enrolled 2026-09-25 with the admin portal's DNS-console fence. The
        # tailscaled hook carries PartOf=tailscaled.service; firstboot never
        # stops tailscaled, so the pair passes - enrolling it keeps it that way.
        ("dns-console/homehub-dns-console.service", "autoinstall/firstboot.sh"),
        ("dns-console/homehub-dns-console-tailscaled.service", "autoinstall/firstboot.sh"),
        # Enrolled 2026-10-22 with the door relay and recorder (SR-105, SR-107).
        # Both are Wants=+After= docker; the recorder's one hard binding is
        # BindsTo=srv-scratch.mount, which firstboot never stops.
        ("door/homehub-door-relay.service", "autoinstall/firstboot.sh"),
        ("door/homehub-door-recorder.service", "autoinstall/firstboot.sh"),
        # Enrolled 2026-10-22 with the OtterTube downloader (SN-051): both are
        # Wants=+After= docker; their one hard binding is BindsTo=srv-scratch.mount.
        ("ottertube/homehub-ottertube-download.service", "autoinstall/firstboot.sh"),
        ("ottertube/homehub-ottertube-media.service", "autoinstall/firstboot.sh"),
        # Enrolled 2026-11-12 with the tailnet keep-source rule (SR-175): After=
        # docker and tailscaled, ordering only, so firstboot's docker stop
        # cannot reach it. setup-tailscale.sh installs it; firstboot runs that.
        ("tailscale/homehub-tailnet-keep-source.service", "autoinstall/firstboot.sh"),
        ("media-arr/homehub-media-arr.service", "autoinstall/firstboot.sh"),
        ("frigate/homehub-frigate.service", "autoinstall/firstboot.sh"),
    ):
        unit_text, script_text = load(stack / unit_rel), load(stack / script_rel)
        if not unit_text or not script_text:
            continue
        requires, part_of = set(), set()
        for line in unit_text.splitlines():
            line = line.strip()
            # PartOf= PROPAGATES STOPS TOO, and leaving it out of this parse
            # would have let the exact bug back in through a different
            # directive. `PartOf=docker.service` on the litellm lane (added so
            # a docker restart does not strand a RemainAfterExit oneshot) means
            # a `systemctl stop docker` reaches that unit just as surely as a
            # Requires= would. The check is about stop propagation, not about
            # one keyword.
            # PROVENANCE IS KEPT, not flattened into one set. The exemption
            # below excuses exactly one unit's PartOf= on docker, and an
            # earlier version of it filtered the merged set — so adding
            # `Requires=docker.service` to that same unit would have been
            # waved through by an exemption written for PartOf, while the
            # comment promised the opposite. Found in review; the fix is to
            # never merge the two in the first place.
            for keyword, bucket in (("Requires=", requires), ("PartOf=", part_of)):
                if line.startswith(keyword):
                    for dep in line.split("=", 1)[1].split():
                        # Compare on the bare name so `docker` and
                        # `docker.service` are the same unit — the stop line
                        # writes it either way.
                        bucket.add(dep.rsplit(".", 1)[0] if "." in dep else dep)
        stopped = set()
        for m in re.finditer(r"^\s*systemctl\s+stop\s+([^\n|&;]+)", script_text, re.M):
            for unit in m.group(1).split():
                if unit.startswith("-"):
                    continue  # a flag, not a unit
                stopped.add(unit.rsplit(".", 1)[0] if "." in unit else unit)
        # PartOf= propagates a stop just as surely as Requires=, so both are
        # checked. They are reported together but exempted separately.
        clash = sorted((requires | part_of) & stopped)

        # ONE MEASURED EXEMPTION, NAMED RATHER THAN SILENCED.
        #
        # homehub-litellm.service carries `PartOf=docker.service` so that a
        # `systemctl restart docker` does not strand it: it is a
        # RemainAfterExit oneshot owning a `restart: "no"` container, so
        # without PartOf systemd keeps believing it is active while the
        # container is gone, and the lane stays down until a human notices.
        # There is no Wants=+After= form that does that, so the usual remedy
        # does not apply here.
        #
        # The stop this pairs with is firstboot step 1b's `systemctl stop
        # docker`, and it cannot reach this unit: step 1b returns early once
        # /var/lib/docker is already on its LV, so it runs only on the
        # provisioning boot - and on that boot this unit is not enabled yet,
        # because the same script enables it several hundred lines LATER.
        # Nothing can be SIGTERM'd mid-activation that has not been started.
        #
        # This is an exemption for one pair and one directive, not a hole:
        # a Requires= clash on the same unit still fails, and so does a PartOf
        # clash on any other.
        if Path(unit_rel).name == "homehub-litellm.service":
            # Only the PartOf= route is excused, and only for docker. If this
            # unit ever also declares `Requires=docker.service`, that stays in
            # the clash and the build fails — which is what the paragraph above
            # promises and what the merged-set version silently did not do.
            clash = [c for c in clash
                     if not (c == "docker" and c in part_of and c not in requires)]
        check(
            not clash,
            "{} stops no unit {} Requires=/PartOf= ({} required, {} stopped)".format(
                Path(script_rel).name, Path(unit_rel).name,
                len(requires | part_of), len(stopped)
            ),
            "{} stops {} which {} declares Requires= — systemd will propagate the "
            "stop back and SIGTERM whatever is activating. Use Wants= + After=.".format(
                Path(script_rel).name, "/".join(clash), Path(unit_rel).name
            ),
        )

    # 5c. No firstboot step may use `lvs VG/LV` as its idempotence guard when the
    #     same script CREATES that LV. Ask the END state instead.
    #
    #     ONE INSTANCE BEING FIXED IS NOT THE CLASS BEING GONE, which is the only
    #     reason this check exists. Run 20260809-145118 died at the hub's step 1b
    #     with the LV created and nothing after it done; the guard asked "does the
    #     LV exist" — its own output — so every later boot said "already exists,
    #     nothing to do" and "re-run the script", the documented repair for every
    #     other step, was the one thing that could never work. 527cebe fixed the
    #     hub. It did not touch the panel, and wall-firstboot.sh carried the
    #     identical guard for another day UNDER A COMMENT ASSERTING IT ASKED AN
    #     INPUT — which is worse than an unnoticed instance, because a reader
    #     auditing for the class reads that and moves on. A human audit already
    #     missed it once; this does not.
    #
    #     The safe pattern is the hub's: compare `findmnt -no SOURCE <mountpoint>`
    #     against the device-mapper name, then treat "LV exists but is not
    #     mounted" as RESUME rather than done.
    for script_rel in ("autoinstall/firstboot.sh", "autoinstall/wall/wall-firstboot.sh"):
        script_text = load(stack / script_rel)
        if not script_text:
            continue
        created = set(re.findall(r"lvcreate[^\n]*?-n\s+([A-Za-z0-9_.-]+)", script_text))
        guarded = set()
        for m in re.finditer(r'^\s*if\s+lvs\s+"?\$\{?vg\}?/([A-Za-z0-9_.-]+)', script_text, re.M):
            guarded.add(m.group(1))
        # A guard is only wrong when nothing asks the END state for THAT LV, so
        # this is per-LV, not per-file. Resuming from the same `lvs` test is
        # correct and both scripts do it — what makes it safe is the findmnt
        # comparison in front of it.
        #
        # ASKED SPECIFICALLY, because the loose version passed the bug: both
        # scripts contain `findmnt -no SOURCE /` to find the root device, so
        # "does this file mention findmnt" is true even for a script with no
        # end-state guard at all. The real signal is a comparison against the
        # device-mapper name, where an LV's hyphens are doubled.
        bad = []
        for lv in sorted(created & guarded):
            dm = lv.replace("-", "--")
            if not re.search(r"/dev/mapper/[^\s\"']*" + re.escape(dm), script_text):
                bad.append(lv)
        check(
            not bad,
            "{} guards its LV work on the END state, not on the LV it creates".format(
                Path(script_rel).name
            ),
            "{} uses `lvs $vg/{}` as its idempotence guard for an LV it creates itself, "
            "and never asks findmnt whether the filesystem is actually mounted. A step "
            "that dies after lvcreate can then never repair: every later boot reads "
            "'already exists, nothing to do'. Compare findmnt -no SOURCE <mountpoint> "
            "against /dev/mapper/<vg>-<lv> and resume.".format(
                Path(script_rel).name, "/".join(bad)
            ),
        )

    # 6. Electron runtime deps: every soname the shell artifact loads maps to a
    #    package this image installs (IF-005 / PKG-1).
    #
    #    The wall builder makes the STRONGER version of this check — it reads
    #    DT_NEEDED out of the binary about to be baked, so a new dependency
    #    fails the build. That check needs the artifact, which a public checkout
    #    does not have. This one needs only tracked files, so it runs on every
    #    commit and catches the other direction: a row added to the table
    #    without the matching package reaching the image. A missing shared
    #    library is a black wall with no message on it.
    deps_tsv = wall_dir / "electron-runtime-deps.tsv"
    wall_packages = wall_dir / "packages.list"
    if deps_tsv.exists() and wall_packages.exists():
        needed, soname_count = {}, 0
        for line in load(deps_tsv).splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            cols = line.split("\t")
            if len(cols) < 3 or cols[0] == "soname":
                continue
            if cols[2].strip() == "image-packages":
                soname_count += 1
                # Several sonames share one package (libnss3 provides three).
                needed.setdefault(cols[1].strip(), cols[0].strip())
        installed = image_packages(load(wall_packages))
        absent = sorted(p for p in needed if p not in installed)
        check(
            not absent,
            "every Electron runtime package is in the wall image ({} sonames -> {} packages)".format(
                soname_count, len(needed)
            ),
            "electron-runtime-deps.tsv names package(s) missing from "
            "stack/autoinstall/wall/packages.list: "
            + ", ".join("{} (for {})".format(p, needed[p]) for p in absent),
        )

    # 6b. `packages:` must STAY EMPTY on both images (2026-08-06).
    #
    #     The one-line summary of the whole offline change, asserted rather than
    #     documented: that key runs during curtin's install step, before any
    #     late-command, so no local apt source can serve it. A single name put
    #     back reaches for the Ubuntu archive, and reaching for the archive at
    #     all is the failure that produced a bare Ubuntu on the real hub. It is
    #     also an entry NO other check covers — export-apt.sh, the install-time
    #     apt run, assert-installed.sh and stage_apt_into_payload all read
    #     packages.list and none of them would ever see it.
    for rel in ("autoinstall/user-data", "autoinstall/wall/user-data"):
        text = load(stack / rel)
        if not text:
            continue
        # Textual on purpose: the same stdlib-only constraint as everything above
        # this line, and the shape being refused is a LIST under `packages:`.
        entries = []
        in_pkgs = False
        for line in text.splitlines():
            if re.match(r"^  packages:\s*$", line):
                in_pkgs = True
                continue
            if in_pkgs:
                if re.match(r"^  \S", line):
                    break
                m = re.match(r"^\s*-\s+([^\s#]+)", line)
                if m:
                    entries.append(m.group(1))
        check(
            not entries,
            "{}: packages: is empty — the install fetches nothing".format(rel),
            "{}: packages: lists {} entry(s) ({}). That key runs BEFORE any "
            "late-command, so the baked offline repo cannot serve it and the "
            "install would reach for the Ubuntu archive — the 2026-08-06 "
            "failure. Move them to the sibling packages.list.".format(
                rel, len(entries), ", ".join(entries[:5])
            ),
        )

    # 6c. AN OPT-IN DAEMON IN packages.list SHIPS DISABLED (review 2026-10-10).
    #
    #     A package's postinst enables its own unit, so an opt-in daemon baked
    #     into the image runs from the FIRST boot - before any knob is read -
    #     unless a late-command disables it after the baked install. earlyoom
    #     did exactly that: it could kill firstboot's image load or a big pull
    #     on a fresh box with HUB_WATCHDOG_ENABLED=false. The disable must come
    #     AFTER the install (a postinst run later would re-enable it), and the
    #     only thing that may enable it is the knob's setup script.
    opt_in_units = {"earlyoom": ("earlyoom.service", "recovery/setup-recovery.sh")}
    hub_pkgs = image_packages(load(stack / "autoinstall" / "packages.list"))
    hub_ud = load(stack / "autoinstall" / "user-data")
    install_at = hub_ud.find('xargs -a "$R/apt/packages.baked.list" apt-get')
    for pkg, (unit, enabler) in sorted(opt_in_units.items()):
        if pkg not in hub_pkgs:
            continue
        disable_at = hub_ud.find("systemctl disable {}".format(unit))
        check(
            install_at >= 0 and disable_at > install_at,
            "autoinstall/user-data: opt-in {} is disabled after the baked install".format(unit),
            "autoinstall/user-data: {} is in packages.list but no late-command "
            "AFTER the baked install runs `systemctl disable {}` - its postinst "
            "enables it, so it runs from the first boot before any opt-in".format(pkg, unit),
        )
        check(
            "systemctl enable {}".format(unit) in load(stack / enabler),
            "{} is enabled by {}, the opt-in path".format(unit, enabler),
            "{} names no `systemctl enable {}` - the opt-in can never start it".format(enabler, unit),
        )

    # 5. YAML parse (optional — needs PyYAML; SKIP cleanly if absent so this stays
    # runnable on a stdlib-only box). cloud-init user-data is valid YAML under its
    # `#cloud-config` first line.
    try:
        import yaml  # noqa: PLC0415

        for rel in (
            "docker-compose.yml",
            "autoinstall/meta-data",
            "autoinstall/user-data",
            # Image target 2 — the wall panel. Same #cloud-config YAML contract.
            "autoinstall/wall/meta-data",
            "autoinstall/wall/user-data",
        ):
            f = stack / rel
            if f.exists():
                try:
                    yaml.safe_load(load(f))
                    check(True, "YAML parses: stack/{}".format(rel), "")
                except yaml.YAMLError as e:
                    check(False, "", "YAML parse error in stack/{}: {}".format(rel, e))
    except ImportError:
        print("SKIP YAML parse (PyYAML not installed on this interpreter)")

    print("----")
    if fails:
        print("VALIDATION FAILED ({} check(s))".format(fails))
        sys.exit(1)
    print("ALL CONFIG CHECKS PASSED")


if __name__ == "__main__":
    main()
