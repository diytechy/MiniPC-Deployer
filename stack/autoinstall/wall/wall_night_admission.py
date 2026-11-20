#!/usr/bin/env python3
"""Night sleep admission (Sleep B): the clock, stamp and hold rules, in one place.

WHAT THIS MODULE IS. HomeHub docs/SLEEP_B_DESIGN_v5_2026-11-11.md sections 1, 4
and 5. The panel shell decides when the panel would sleep; root checks that the
decision is still admissible and executes it. Two root programs need the SAME
rules: the socket helper's `sleep` verb (wall-local-setup.py imports this file
from its own directory) and `wall-sleep.sh night-sleep` (which runs it as a
command). One copy of every rule, so the verb and the suspend can never disagree
about the window, the margin, a stamp or a hold.

THE ONE CLOCK (design section 1). Every stamp that is compared with another or
aged holds boot-relative whole seconds read from /proc/uptime as its CONTENTS,
written atomically. No rule here reads a file's mtime or the wall clock to age a
stamp. A stamp larger than the current uptime predates a reboot and reads as
absent. Equal whole seconds count as "at or after". The wall clock is used for
exactly two things: where the local sleep window is, and two ages the design
states as ages against the wall clock (the release lock's owner file and the
amplifier telemetry), which are never compared with a stamp.

FAIL DIRECTIONS. A malformed knob that would widen the window or shorten the
hour falls back to its default; a malformed NIGHT_SLEEP is `off` (the shell
reads it the same way). A hold probe that FAILS is not a hold (design section 5:
no designing for contrived cases), and says so on stderr once per run.

Contract (command line, for wall-sleep.sh):
  Modes:   --precheck   clock + stamp rules, then every hold. Prints
                        MODE=<observe|suspend> and TARGET=<epoch of the window's
                        end> and exits 0, or prints REFUSED=<reason>, exits 1.
           --window     exit 0 when the local time is inside the window, else 1.
           --holds [--no-music]  prints HELD=<music|release|ssh> per hold; exit
                        1 when any holds, else 0.
           --music      the music hold alone; exit 1 when it holds.
           --presence   one bounded sensor read; prints OBSERVABLE=yes|no and
                        PRESENT=yes|no; exit 0.
           --camera     prints CAMERA=<health|unreachable>; exit 0 only when the
                        camera is capturing.
  Inputs:  --env-file PATH (default /etc/wall-panel/wall.env);
           --now-epoch N (default: time.time(); wall-sleep.sh passes `date +%s`).
  Config:  NIGHT_SLEEP, SLEEP_START, SLEEP_END, WALL_NIGHT_ABSENCE_MIN,
           SLEEP_RTC_WAKE  [wall.env; SR-182]
  Exit:    2 on a usage error or an internal crash; wall-sleep.sh treats any
           exit other than 0/1 as "do not suspend" (a broken install never
           sleeps the panel).
  Seam:    PANEL_POWER_TEST_ROOT re-roots every path this module reads or
           writes except /proc/uptime, exactly as it does for wall-sleep.sh.
           Empty in production; systemd passes no environment.
Implements: SR-181, SR-182, SR-183, LLR-1620, LLR-1621, LLR-1622, LLR-1623,
            LLR-1626, LLR-1627, LLR-1628, LLR-1629, LLR-1630
"""
from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import re
import socket
import sys
import tempfile
import time
from pathlib import Path

# ── the knobs (SR-182, LLR-1620) ─────────────────────────────────────────────
MODES = ("suspend", "observe", "off")
DEFAULT_MODE = "observe"          # absent NIGHT_SLEEP: note-only nights
DEFAULT_START = "22:00"
DEFAULT_END = "06:55"             # the Owner's amendment of 2026-11-11
DEFAULT_ABSENCE_MIN = 60
ABSENCE_MIN_RANGE = (5, 600)

# ── the margins (SR-181, LLR-1621) ───────────────────────────────────────────
# No sleep STARTS with less than ten minutes before the end of the window; the
# final commit separately needs five minutes on the armed alarm (wall-sleep.sh).
ADMISSION_MARGIN_S = 600

# ── the hold thresholds (SR-183, design section 5) ───────────────────────────
MUSIC_TELEMETRY_MAX_AGE_S = 5.0
RELEASE_LOCK_MAX_AGE_S = 2 * 3600
SSH_WINDOW_S = 600                # ten minutes
SSH_BYTES_THRESHOLD = 64 * 1024   # 64 KiB of session I/O in that window
SSH_EXEMPT_USERS = frozenset({"wall-devpc"})   # the office PC's permanent link
SSH_MAX_SAMPLES = 32              # bounds the record file whatever happens

# ── the sensor read (SR-181) ─────────────────────────────────────────────────
SENSOR_READ_TIMEOUT_S = 1.5
SENSOR_MAX_RESPONSE = 256 * 1024
OBSERVING_HEALTH = frozenset({"idle", "capturing"})

# Stamp names in the run directory (one clock: uptime seconds as contents).
STAMP_NAMES = ("sleep-requested", "wake-requested", "last-wake", "last-resume",
               "suspend-requested")


def warn(message: str) -> None:
    """One journal line on stderr (systemd routes it to the unit's journal)."""
    print("[night-admission] WARNING: " + message, file=sys.stderr, flush=True)


class Paths:
    """Every file this module touches, under one optional test root.

    Contract:
      Inputs:  root: "" in production; a temporary directory in tests (the
               PANEL_POWER_TEST_ROOT seam, mirrored from wall-sleep.sh).
    Implements: SR-185, LLR-1622
    """

    def __init__(self, root: str = ""):
        base = Path(root) if root else Path("/")
        self.root = root
        self.env_file = base / "etc/wall-panel/wall.env"
        self.run_dir = base / "run/wall-occupancy"
        # The shell's control-activity stamp (OfficeWallNaglight writes it; its
        # contents are uptime seconds, design section 3). Root reads only.
        self.control_activity = base / "run/wall-panel-renderer/control-activity"
        self.ssh_record = self.run_dir / "ssh-activity.json"
        self.audio_state = base / "etc/wall-panel/audio-state.json"
        self.audio_mode = base / "etc/wall-panel/audio-mode"
        self.bus_telemetry = base / "run/wall-amp-trigger/bus-telemetry.json"
        self.release_owner = base / "opt/wall-panel/releases/.paired-deploy-lock/owner"
        self.proc = base / "proc" if root else Path("/proc")
        self.dev = base / "dev" if root else Path("/dev")
        self.sensor_socket = str(base / "run/wall-sensors/service.sock")

    def stamp(self, name: str) -> Path:
        return self.run_dir / name


# ── the one clock (LLR-1622) ─────────────────────────────────────────────────
def read_uptime(path: str = "/proc/uptime") -> int:
    """Boot-relative whole seconds: the ONE clock every stamp is written in.

    /proc/uptime counts time spent suspended (CLOCK_BOOTTIME), so an age read
    across a night of S3 is a real age. Raises OSError/ValueError when it
    cannot be read, which every caller treats as "do not suspend".

    PANEL_POWER_TEST_UPTIME_SHIFT (a constant number of seconds) is added only
    when PANEL_POWER_TEST_ROOT is also set, exactly as wall-sleep.sh's
    power_now_s does: the hermetic suite's way to write an hour-old stamp on a
    box booted a minute ago. Production sets neither.
    """
    with open(path, encoding="ascii") as handle:
        seconds = int(float(handle.read().split()[0]))
    shift = os.environ.get("PANEL_POWER_TEST_UPTIME_SHIFT", "")
    if test_root() and shift.isdigit():
        seconds += int(shift)
    return seconds


def test_root() -> str:
    """PANEL_POWER_TEST_ROOT, or "" in production.

    A root that resolves to `/` is not a sandbox (every path would address the
    real host while the clock seam shifted this module's ages alone) and is
    refused with ValueError, which the command line turns into exit 2 ("do not
    suspend") and the helper into a refusal (Sol, fix round 2). wall-sleep.sh
    never passes the seams on from wall.env, so only an explicit environment
    reaches here.
    """
    root = os.environ.get("PANEL_POWER_TEST_ROOT", "")
    if root and os.path.realpath(root) == os.path.realpath(os.sep):
        raise ValueError("PANEL_POWER_TEST_ROOT resolves to /; refusing the test seams")
    return root


def parse_stamp(text: str, uptime: int):
    """The stamp's uptime second, or None for an absent, malformed or stale one.

    Whole seconds are the contract; a fractional part (a writer on another
    clock library) is floored rather than refused, identically to
    wall-sleep.sh's read_stamp. A value LARGER than the current uptime was
    written before a reboot (uptime restarted) and is no evidence of anything.
    Implements: LLR-1622
    """
    value = (text or "").strip()
    if not re.fullmatch(r"\d+(?:\.\d+)?", value):
        return None
    seconds = int(value.split(".", 1)[0])
    return seconds if seconds <= uptime else None


def read_stamp(path: Path, uptime: int):
    """Read one stamp file; anything unreadable is simply absent."""
    try:
        return parse_stamp(path.read_text(encoding="ascii", errors="replace"), uptime)
    except OSError:
        return None


def read_stamps(paths: Paths, uptime: int) -> dict:
    """Every comparable stamp, by name, in uptime seconds (None when absent)."""
    stamps = {name: read_stamp(paths.stamp(name), uptime) for name in STAMP_NAMES}
    stamps["control-activity"] = read_stamp(paths.control_activity, uptime)
    return stamps


def write_stamp(path: Path, uptime: int) -> None:
    """Write one stamp atomically (temp file in the same directory, then rename).

    A reader sees the old stamp or the new one, never a prefix of one: a
    half-written "1" would otherwise read as an ancient stamp.
    Raises OSError when the run directory is not writable (the 2026-11-12
    sandbox defect, SR-185); the verb then refuses rather than pretending.
    Implements: LLR-1622
    """
    descriptor, temporary = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(descriptor, "w", encoding="ascii", newline="\n") as handle:
            handle.write("%d\n" % uptime)
        os.chmod(temporary, 0o644)
        os.replace(temporary, str(path))
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


# ── the knobs (LLR-1620) ─────────────────────────────────────────────────────
def parse_env(text: str) -> dict:
    """KEY=VALUE pairs exactly as wall-sleep.sh's load_env_file reads them.

    Literal values: surrounding quotes stripped, an unquoted ` # comment`
    stripped, `$$` collapsed to `$`, never shell-expanded.
    """
    values = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z0-9_]+", key):
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        else:
            value = re.split(r"\s#", value, maxsplit=1)[0].rstrip()
        values[key] = value.replace("$$", "$")
    return values


def resolve_mode(raw):
    """NIGHT_SLEEP as applied: absent or empty is `observe`; junk is `off`.

    Returns (mode, warning-or-None). `off` for an unrecognised value restores
    today's sleep schedule, which is the shell's reading of the same value.
    Implements: SR-182, LLR-1620
    """
    if raw is None or raw == "":
        return DEFAULT_MODE, None
    if raw in MODES:
        return raw, None
    return "off", "NIGHT_SLEEP=%r is not suspend, observe or off; night sleep is off" % raw


def resolve_absence_minutes(raw):
    """WALL_NIGHT_ABSENCE_MIN as applied: an integer in 5..600, else 60.

    Returns (minutes, warning-or-None). A malformed value never shortens the
    hour: it falls back to the default rather than to the range's floor.
    Implements: SR-182, LLR-1620
    """
    if raw is None or raw == "":
        return DEFAULT_ABSENCE_MIN, None
    # At most three digits, exactly as wall-sleep.sh and wall-firstboot.sh read it.
    if re.fullmatch(r"\d{1,3}", raw) and ABSENCE_MIN_RANGE[0] <= int(raw) <= ABSENCE_MIN_RANGE[1]:
        return int(raw), None
    return DEFAULT_ABSENCE_MIN, ("WALL_NIGHT_ABSENCE_MIN=%r is not a whole number of minutes in "
                                 "5..600; using %d" % (raw, DEFAULT_ABSENCE_MIN))


def parse_hhmm(raw):
    """Minutes after local midnight for `HH:MM`, or None for anything else."""
    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", raw or "")
    return int(match.group(1)) * 60 + int(match.group(2)) if match else None


class Settings:
    """The night sleep knobs as root applies them (SR-182).

    Attributes: mode (suspend|observe|off), start/end (minutes after local
    midnight, or None when malformed), end_text (HH:MM), absence_min (int),
    rtc_wake (bool), warnings (list of str).
    """

    def __init__(self, env: dict):
        self.warnings = []
        self.mode, warning = resolve_mode(env.get("NIGHT_SLEEP"))
        if warning:
            self.warnings.append(warning)
        self.absence_min, warning = resolve_absence_minutes(env.get("WALL_NIGHT_ABSENCE_MIN"))
        if warning:
            self.warnings.append(warning)
        start_text = env.get("SLEEP_START") or DEFAULT_START
        self.end_text = env.get("SLEEP_END") or DEFAULT_END
        self.start, self.end = parse_hhmm(start_text), parse_hhmm(self.end_text)
        if self.start is None or self.end is None:
            self.warnings.append("SLEEP_START=%r / SLEEP_END=%r is not HH:MM; the night window is "
                                 "empty" % (start_text, self.end_text))
        self.rtc_wake = (env.get("SLEEP_RTC_WAKE") or "true") == "true"


def load_settings(path: Path) -> Settings:
    """Read wall.env at EVERY request (root governs before the kiosk restarts).

    A missing file is an empty one: every knob takes its default.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        text = ""
    return Settings(parse_env(text))


# ── the window (LLR-1621) ────────────────────────────────────────────────────
def local_minute(now_epoch: float) -> int:
    local = datetime.datetime.fromtimestamp(now_epoch)
    return local.hour * 60 + local.minute


def in_window(minute: int, start, end) -> bool:
    """Whether `minute` is inside [start, end), wrapping midnight.

    A malformed bound, or start == end, is an EMPTY window: nothing sleeps.
    Implements: SR-182, LLR-1621
    """
    if start is None or end is None or start == end:
        return False
    if start < end:
        return start <= minute < end
    return minute >= start or minute < end


def window_end_epoch(now_epoch: float, end_minute: int) -> int:
    """The epoch of the NEXT local occurrence of the window's end after now.

    Inside the window that is the end of the CURRENT window: tomorrow's end
    before midnight, today's after. Stepped by calendar day and re-read as a
    wall-clock time (mktime with DST unknown), never `now + 86400`, so the
    alarm is still 06:55 local across a DST change - the same rule as
    wall-sleep.sh's next_wake_epoch.
    Implements: SR-181, LLR-1621
    """
    local = datetime.datetime.fromtimestamp(now_epoch)
    candidate = local.replace(hour=end_minute // 60, minute=end_minute % 60, second=0, microsecond=0)
    target = int(time.mktime(candidate.timetuple()))
    if target <= now_epoch:
        target = int(time.mktime((candidate + datetime.timedelta(days=1)).timetuple()))
    return target


def clock_refusal(settings: Settings, now_epoch: float):
    """The first of section 4's mode/clock refusals that applies, or None.

    Order: night-sleep-off, rtc-wake-disabled (suspend only: the RTC is the
    only guaranteed wake), outside-window, too-close-to-wake (fewer than
    ten minutes before the end of the current window).
    Implements: SR-181, SR-182, LLR-1621
    """
    if settings.mode not in ("observe", "suspend"):
        return "night-sleep-off"
    if settings.mode == "suspend" and not settings.rtc_wake:
        return "rtc-wake-disabled"
    if not in_window(local_minute(now_epoch), settings.start, settings.end):
        return "outside-window"
    if window_end_epoch(now_epoch, settings.end) - now_epoch < ADMISSION_MARGIN_S:
        return "too-close-to-wake"
    return None


def stamp_refusal(settings: Settings, uptime: int, stamps: dict):
    """A resume, a wake or control activity younger than the absence minutes.

    Ages in uptime seconds; an age exactly equal to the minutes is old enough
    (the 59:59 versus 60:00 boundary).
    Implements: SR-181, LLR-1623
    """
    limit = settings.absence_min * 60
    for name, reason in (("last-resume", "resumed-recently"), ("last-wake", "woken-recently"),
                         ("control-activity", "control-recent")):
        stamp = stamps.get(name)
        if stamp is not None and uptime - stamp < limit:
            return reason
    return None


# ── presence, read from the sensor service (LLR-1626) ────────────────────────
def read_sensor_status(socket_path: str, timeout: float = SENSOR_READ_TIMEOUT_S):
    """One bounded `status` read, or None when unreachable or invalid.

    None means "not observable and no fresh presence" (design section 4): a
    dead sensor service falls under the no-camera rule instead of silencing
    night sleep. The wake path keeps its own reader in wall-local-setup.py on
    purpose: a missing or broken night module must never take waking down.
    """
    deadline = time.monotonic() + max(0.05, timeout)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(max(0.05, timeout))
            client.connect(socket_path)
            client.sendall(b'{"method":"status","params":{}}\n')
            data = bytearray()
            while not data.endswith(b"\n") and len(data) <= SENSOR_MAX_RESPONSE:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                client.settimeout(remaining)
                part = client.recv(65536)
                if not part:
                    break
                data.extend(part)
    except (OSError, AttributeError):
        return None
    if not data.endswith(b"\n") or len(data) > SENSOR_MAX_RESPONSE:
        return None
    try:
        response = json.loads(bytes(data))
    except ValueError:
        return None
    if not isinstance(response, dict) or response.get("ok") is not True:
        return None
    result = response.get("result")
    version = result.get("protocolVersion") if isinstance(result, dict) else None
    if type(version) is not int or version < 2:
        return None
    return result


def presence_observable(status) -> bool:
    """Whether the sensor service can observe presence at all.

    The image-side mirror of the shell's `presenceObservable`
    (OfficeWallNaglight electron/door-bridge.cjs): the effective config has
    the camera on and a presence detector on, face presence has its models,
    and the camera block reports it available, configured and idle or
    capturing. One deliberate difference: protocolVersion is a FLOOR (4 or
    later), not an equality, for the reason wall-local-setup.py's
    sensor_status gives - an additive protocol bump must fail toward staying
    awake (a lit screen then refuses `screen-lit`), not toward sleeping.
    Implements: SR-181, LLR-1626
    """
    if not isinstance(status, dict):
        return False
    version = status.get("protocolVersion")
    if type(version) is not int or version < 4:
        return False
    config = status.get("effectiveConfig")
    if not isinstance(config, dict) or config.get("cameraEnabled") is not True:
        return False
    if config.get("presenceFace") is not True and config.get("presenceMotion") is not True:
        return False
    models = status.get("models")
    if config.get("presenceMotion") is not True and not (isinstance(models, dict) and models.get("ready") is True):
        return False
    camera = status.get("camera")
    if not isinstance(camera, dict) or camera.get("available") is not True or camera.get("configured") is not True:
        return False
    return camera.get("health") in OBSERVING_HEALTH


def presence_fresh(status, now_ms: float) -> bool:
    """Whether the sensor status carries a FRESH POSITIVE `presence` reading.

    `unknown` is not presence (design section 1). Fresh means observedAt not in
    the future and younger than its own ttlMs, the same rule validate_wake uses.
    Implements: SR-181, LLR-1626
    """
    reading = status.get("presence") if isinstance(status, dict) else None
    if not isinstance(reading, dict) or reading.get("state") != "positive":
        return False
    observed, ttl = reading.get("observedAt"), reading.get("ttlMs")
    if type(observed) not in (int, float) or type(ttl) not in (int, float):
        return False
    if not (math.isfinite(observed) and math.isfinite(ttl)) or ttl <= 0:
        return False
    return observed <= now_ms and now_ms - observed < ttl


def camera_health(status) -> str:
    """The camera block's health string, or `unreachable` without a status."""
    if not isinstance(status, dict):
        return "unreachable"
    camera = status.get("camera")
    health = camera.get("health") if isinstance(camera, dict) else None
    return health if isinstance(health, str) and health else "unknown"


# ── the holds (SR-183) ───────────────────────────────────────────────────────
def music_hold(paths: Paths, now_wall: float) -> bool:
    """Music to the speakers with the music switch on, the amplifier commanded on.

    All of: audio-state says the speakers do NOT sleep with the screen and the
    output is the Speaker position; the audio mode is `bus` (a missing mode
    file reads `trigger`, which cannot hold); the amplifier detector's bus
    telemetry is under 5 s old with valid AND active. `active` stays true for
    the amplifier's hold-off after the music stops, so this hold outlasts the
    music by up to four minutes, deliberately.
    Implements: SR-183, LLR-1627
    """
    try:
        state = json.loads(paths.audio_state.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    if not isinstance(state, dict) or state.get("speaker_sleeps_with_screen") is not False \
            or state.get("output") != "speaker":
        return False
    try:
        mode = paths.audio_mode.read_text(encoding="utf-8").strip() or "trigger"
    except FileNotFoundError:
        mode = "trigger"
    if mode != "bus":
        return False
    try:
        age = now_wall - paths.bus_telemetry.stat().st_mtime
        telemetry = json.loads(paths.bus_telemetry.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    if abs(age) > MUSIC_TELEMETRY_MAX_AGE_S or not isinstance(telemetry, dict):
        return False
    return telemetry.get("valid") is True and telemetry.get("active") is True


def release_hold(paths: Paths, now_wall: float) -> bool:
    """A paired release holds the panel's deployment lock (fresh within 2 h).

    Every ownership-checked phase of HomeHub panel_release_remote.py refreshes
    the owner file's mtime. An older lock is a crashed release: not a hold,
    and one warning pointing at the runbook.
    Implements: SR-183, LLR-1628
    """
    try:
        age = now_wall - paths.release_owner.stat().st_mtime
    except FileNotFoundError:
        return False
    if age <= RELEASE_LOCK_MAX_AGE_S:
        return True
    warn("the paired release lock %s is %d min old; a crashed release is not a sleep hold "
         "(HomeHub scripts/deploy/PANEL_RELEASE.md, rollback)" % (paths.release_owner, age // 60))
    return False


SSH_TITLE = re.compile(r"^(?:sshd|sshd-session): (?P<user>[^\s@]+)@(?P<tty>\S+)$")


def ssh_title(cmdline: bytes):
    """(user, tty) for an sshd per-session process title, else None.

    The per-session process carries `sshd: <user>@<tty>` (OpenSSH before 9.8)
    or `sshd-session: <user>@<tty>` (9.8 and later), where tty is `pts/N` or
    `notty`. The privileged monitor (`sshd: user [priv]`) has no `@` and is
    not a session.
    Implements: LLR-1629
    """
    title = cmdline.split(b"\0", 1)[0].decode("utf-8", "replace").strip()
    match = SSH_TITLE.match(title)
    return (match.group("user"), match.group("tty")) if match else None


def stat_start_time(text: str):
    """Field 22 (starttime) of /proc/<pid>/stat, split after the LAST `)`.

    The process name (field 2) may itself contain `)` and spaces, so a naive
    split misnumbers every later field.
    Implements: LLR-1629
    """
    tail = text[text.rindex(")") + 1:].split()
    # tail[0] is field 3 (state), so field N is tail[N - 3].
    return int(tail[22 - 3])


def io_bytes(text: str) -> int:
    """rchar + wchar from /proc/<pid>/io, read BY KEY, in any order.

    Implements: LLR-1629
    """
    values = {}
    for line in text.splitlines():
        key, _, value = line.partition(":")
        if key.strip() in ("rchar", "wchar"):
            values[key.strip()] = int(value.strip())
    if set(values) != {"rchar", "wchar"}:
        raise ValueError("no rchar/wchar")
    return values["rchar"] + values["wchar"]


def ssh_sessions(paths: Paths, deadline=None):
    """Every live SSH session process: {pid: (user, tty, starttime, bytes)}.

    `wall-devpc` (the office PC's permanent link) is left out here, so it can
    never hold. A process that vanishes mid-scan is simply skipped.
    """
    sessions = {}
    try:
        entries = os.listdir(str(paths.proc))
    except OSError:
        return sessions
    for entry in entries:
        if not entry.isdigit():
            continue
        if deadline is not None and time.monotonic() > deadline:
            raise TimeoutError("ssh probe cut off by the verb's deadline")
        base = paths.proc / entry
        try:
            identity = ssh_title((base / "cmdline").read_bytes())
            if identity is None or identity[0] in SSH_EXEMPT_USERS:
                continue
            start = stat_start_time((base / "stat").read_text(encoding="utf-8", errors="replace"))
            moved = io_bytes((base / "io").read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError, IndexError):
            continue
        sessions[int(entry)] = (identity[0], identity[1], start, moved)
    return sessions


def update_ssh_record(record: dict, sessions: dict, uptime: int) -> dict:
    """The next per-session activity record. PURE: no I/O.

    One entry per live session, keyed by PID and bound to its start time:
    {"start": starttime, "grewAt": uptime second it last grew by more than
    64 KiB, "samples": [[uptime, bytes], ...]}. Growth is measured against the
    oldest sample inside the last ten minutes, or, when there is none older
    than this probe inside the window, against the newest one before it (a
    longer interval can only over-count, which holds: the safe direction). A
    session seen for the first time counts as having just grown. Entries whose
    PID is gone, or whose start time differs (a reused PID), are dropped, so a
    new process never inherits another's counters.
    Implements: SR-183, LLR-1629
    """
    updated = {}
    for pid, (_user, _tty, start, moved) in sessions.items():
        previous = record.get(str(pid))
        if not isinstance(previous, dict) or previous.get("start") != start \
                or not isinstance(previous.get("samples"), list):
            updated[str(pid)] = {"start": start, "grewAt": uptime, "samples": [[uptime, moved]]}
            continue
        samples = [sample for sample in previous["samples"]
                   if isinstance(sample, list) and len(sample) == 2
                   and all(type(value) is int for value in sample) and sample[0] <= uptime]
        inside = [sample for sample in samples if uptime - sample[0] <= SSH_WINDOW_S]
        before = [sample for sample in samples if uptime - sample[0] > SSH_WINDOW_S]
        base = inside[0] if inside else (before[-1] if before else None)
        grew_at = previous.get("grewAt") if type(previous.get("grewAt")) is int else uptime
        if base is None or moved - base[1] > SSH_BYTES_THRESHOLD:
            grew_at = uptime
        kept = (before[-1:] + inside + [[uptime, moved]])[-SSH_MAX_SAMPLES:]
        updated[str(pid)] = {"start": start, "grewAt": grew_at, "samples": kept}
    return updated


def tty_typed_recently(paths: Paths, tty: str, now_wall: float) -> bool:
    """A pts session's terminal was READ from (typed into) in the last 10 min.

    atime is terminal input; mtime is output, which an attached tmux client
    keeps fresh by redrawing its status line, so output never counts here.
    """
    if not re.fullmatch(r"pts/\d+", tty):
        return False
    try:
        accessed = (paths.dev / tty).stat().st_atime
    except OSError:
        return False
    return now_wall - accessed <= SSH_WINDOW_S


def ssh_hold(paths: Paths, now_wall: float, uptime: int, deadline=None) -> bool:
    """Someone typed into an SSH terminal, or moved > 64 KiB, in the last 10 min.

    Reads and rewrites the activity record at every probe (the one write any
    probe makes). An idle terminal, tmux client, `less`, parked sftp-server or
    keep-alive forward stops holding ten minutes after it was first seen.
    Implements: SR-183, LLR-1629
    """
    sessions = ssh_sessions(paths, deadline)
    try:
        record = json.loads(paths.ssh_record.read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            record = {}
    except (OSError, ValueError):
        record = {}
    record = update_ssh_record(record, sessions, uptime)
    try:
        save_json(paths.ssh_record, record)
    except OSError as error:
        warn("could not save %s (%s); every session reads as first seen" % (paths.ssh_record, error))
    held = False
    for pid, (_user, tty, _start, _moved) in sessions.items():
        entry = record[str(pid)]
        if uptime - entry["grewAt"] < SSH_WINDOW_S or tty_typed_recently(paths, tty, now_wall):
            held = True
    return held


def save_json(path: Path, value) -> None:
    """Replace a small JSON file atomically in its own directory."""
    descriptor, temporary = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
        os.chmod(temporary, 0o600)
        os.replace(temporary, str(path))
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


HOLD_ORDER = ("music", "release", "ssh")


def find_holds(paths: Paths, now_wall: float, uptime: int, *, include_music: bool = True,
               deadline=None) -> list:
    """Every hold in force, in the order music, release, ssh.

    Each probe is independent and bounded. A probe that FAILS (an unreadable
    file, a malformed document) is not a hold and is named in one warning; a
    probe the caller's deadline cut off is not a hold either. Every probe
    runs even when an earlier one holds, so the SSH record stays current.
    Implements: SR-183, LLR-1630
    """
    probes = (("music", lambda: music_hold(paths, now_wall)),
              ("release", lambda: release_hold(paths, now_wall)),
              ("ssh", lambda: ssh_hold(paths, now_wall, uptime, deadline)))
    held = []
    for name, probe in probes:
        if name == "music" and not include_music:
            continue
        if deadline is not None and time.monotonic() > deadline:
            warn("the %s hold probe was cut off by the deadline; it is not a hold" % name)
            continue
        try:
            if probe():
                held.append(name)
        except TimeoutError:
            warn("the %s hold probe was cut off by the deadline; it is not a hold" % name)
        except Exception as error:  # noqa: BLE001 - a failed probe is never a hold, by design
            warn("the %s hold probe failed (%s: %s); it is not a hold"
                 % (name, type(error).__name__, error))
    return held


# ── the command line, for wall-sleep.sh ──────────────────────────────────────
def precheck(paths: Paths, settings: Settings, now_epoch: float, uptime: int):
    """(mode, target) when the night-sleep pre-check passes, else (None, reason).

    The mode, the RTC wake, the window, the ten-minute margin, the recent
    resume/wake/control rules, and every hold. The target is the end of the
    current window, the very number the margin was measured against, and is
    what wall-sleep.sh arms the RTC for.
    Implements: SR-181, LLR-1631
    """
    reason = clock_refusal(settings, now_epoch) or stamp_refusal(
        settings, uptime, read_stamps(paths, uptime))
    if reason:
        return None, reason
    held = find_holds(paths, now_epoch, uptime)
    if held:
        return None, "held:" + held[0]
    return settings.mode, window_end_epoch(now_epoch, settings.end)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    group = parser.add_mutually_exclusive_group(required=True)
    for flag in ("--precheck", "--window", "--holds", "--music", "--presence", "--camera"):
        group.add_argument(flag, action="store_true")
    parser.add_argument("--no-music", action="store_true")
    parser.add_argument("--env-file")
    parser.add_argument("--now-epoch", type=int)
    args = parser.parse_args(argv)
    paths = Paths(test_root())
    now_epoch = args.now_epoch if args.now_epoch is not None else int(time.time())
    settings = load_settings(Path(args.env_file) if args.env_file else paths.env_file)
    for line in settings.warnings:
        warn(line)
    if args.window:
        return 0 if in_window(local_minute(now_epoch), settings.start, settings.end) else 1
    if args.presence or args.camera:
        status = read_sensor_status(paths.sensor_socket)
        if args.camera:
            health = camera_health(status)
            print("CAMERA=" + health)
            return 0 if health == "capturing" else 1
        print("OBSERVABLE=" + ("yes" if presence_observable(status) else "no"))
        print("PRESENT=" + ("yes" if presence_fresh(status, time.time() * 1000) else "no"))
        return 0
    uptime = read_uptime()
    if args.precheck:
        mode, result = precheck(paths, settings, now_epoch, uptime)
        if mode is None:
            print("REFUSED=" + result)
            return 1
        print("MODE=" + mode)
        print("TARGET=%d" % result)
        return 0
    if args.music:
        held = ["music"] if "music" in find_holds(paths, now_epoch, uptime) else []
    else:
        held = find_holds(paths, now_epoch, uptime, include_music=not args.no_music)
    for name in held:
        print("HELD=" + name)
    return 1 if held else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException as crash:  # noqa: BLE001 - exit 2 tells the caller "do not suspend"
        print("[night-admission] ERROR: %s: %s" % (type(crash).__name__, crash), file=sys.stderr)
        sys.exit(2)
