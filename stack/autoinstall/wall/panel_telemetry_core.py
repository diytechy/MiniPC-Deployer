"""Pure logic core for the panel thermal/CPU telemetry collector (item S).

One responsibility: turn raw counters/sensor reads/presentation payloads into
the values that go on disk, without touching a filesystem, clock or process
table itself -- every function here takes plain data and returns plain data,
so the whole decision surface (CPU delta math, sensor dedup, staleness,
suspend-gap detection, rotation/cap arithmetic, presentation validation) is
exhaustively unit-testable without root, sysfs or a running renderer.

The thin shell that reads sysfs, /proc/stat, the process table and the
presentation snapshot file, and writes JSONL, is `panel-telemetry`; it is the
only thing allowed to decide *when* to call in here.

Schema version: SCHEMA_VERSION below. Bump it, and add a migration note, on
any incompatible field change.

Migration notes:
  v1 -> v2 (2026-12-03, LLR-1801): `cpufreq_mhz` held the kernel's raw kHz
    values in version 1, despite its name; from version 2 it holds whole MHz,
    and `units` says so ("cpufreq": "mhz"). A reader of a version 1 record (or
    one with no `v`) reads values above 100,000 as kHz (the hub's
    homehub-metrics.py summarise_panel does, LLR-1802).
"""

from __future__ import annotations

import time

SCHEMA_VERSION = 2

# CPU field order as they appear on the aggregate "cpu" line of /proc/stat.
# Older kernels may omit the trailing guest/guest_nice fields.
STAT_FIELDS = (
    "user", "nice", "system", "idle", "iowait",
    "irq", "softirq", "steal", "guest", "guest_nice",
)

DISPLAY_MODES = ("FULL", "TABBED")
FULLSCREEN_OWNERS = ("DOOR", "PROJECTM", "VISUALIZER", "MEDIA_SCREENSAVER", "NAGLIGHT")


# ── /proc/stat parsing and CPU delta ─────────────────────────────────────────

def parse_stat_line(line):
    """Parse one '/proc/stat' aggregate 'cpu ...' line into a fields dict.

    Missing trailing fields (older kernels) are treated as 0. Raises
    ValueError if the line does not start with 'cpu ' or carries no numeric
    fields, or a negative field (both mean this is not a real counter read
    and must not be turned into plausible-looking telemetry).
    """
    parts = line.split()
    if len(parts) < 2 or parts[0] != "cpu":
        raise ValueError("not an aggregate 'cpu' line with fields: %r" % (line,))
    values = [int(p) for p in parts[1:]]
    if any(v < 0 for v in values):
        raise ValueError("negative /proc/stat field: %r" % (line,))
    values += [0] * (len(STAT_FIELDS) - len(values))
    return dict(zip(STAT_FIELDS, values[: len(STAT_FIELDS)]))


# Fields that sum to "total capacity" for the busy/idle split. guest and
# guest_nice are deliberately EXCLUDED: the kernel already folds guest time
# into user/nice (see Documentation/filesystems/proc.rst), so adding them
# again double-counts virtualization time and understates cpu_pct.
_TOTAL_FIELDS = ("user", "nice", "system", "idle", "iowait", "irq", "softirq", "steal")


def cpu_percent(prev, cur):
    """Whole-system CPU percent (0-100) across total capacity from two
    parsed /proc/stat snapshots. Returns None when there is no valid prior
    sample (first sample, or a detected counter reset/anomaly) -- callers
    must treat None as "unknown", never as 0.
    """
    if prev is None:
        return None
    # Any individual counter going backwards (a reboot, a re-read race, or a
    # bogus value) invalidates the whole delta even if the summed total still
    # happens to look like it increased.
    if any(cur[f] < prev[f] for f in _TOTAL_FIELDS):
        return None
    total_prev = sum(prev[f] for f in _TOTAL_FIELDS)
    total_cur = sum(cur[f] for f in _TOTAL_FIELDS)
    total_delta = total_cur - total_prev
    if total_delta <= 0:
        return None
    idle_delta = (cur["idle"] + cur["iowait"]) - (prev["idle"] + prev["iowait"])
    busy_delta = total_delta - idle_delta
    pct = (busy_delta / total_delta) * 100.0
    return max(0.0, min(100.0, pct))


# ── sensor dedup ─────────────────────────────────────────────────────────────

def build_sensor_record(source, label, deg_c, canonical):
    """One sensor reading. `deg_c` is None when unavailable this sample --
    never coerced to 0."""
    return {
        "source": source,
        "label": label,
        "deg_c": deg_c,
        "canonical": bool(canonical),
    }


# ── suspend-gap detection ────────────────────────────────────────────────────

def detect_suspend_gap(prev_mono_s, cur_mono_s, interval_s, factor=2.0):
    """Return the observed gap in seconds if the monotonic distance between
    two samples is more than `factor` times the configured interval (i.e. we
    were not woken to sample through a suspend), else None. Never used to
    trigger a wake -- purely a post-hoc classification on the next sample
    the collector takes on its own schedule/resume.
    """
    if prev_mono_s is None:
        return None
    gap = cur_mono_s - prev_mono_s
    if gap > interval_s * factor:
        return gap
    return None


# ── presentation snapshot staleness & validation ─────────────────────────────

def _is_finite_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value and abs(value) != float("inf")


def is_stale(record_mono_ms, now_mono_ms, threshold_s=15.0):
    """True when a presentation snapshot's monotonic timestamp is older than
    threshold_s relative to now. A missing record, a non-finite timestamp, or
    a timestamp that claims to be from the future (clock/process anomaly)
    all count as stale -- never treated as fresher than they can be trusted
    to be."""
    if not _is_finite_number(record_mono_ms) or not _is_finite_number(now_mono_ms):
        return True
    age_s = (now_mono_ms - record_mono_ms) / 1000.0
    if age_s < -1.0:  # small negative slack for clock-source jitter
        return True
    return age_s > threshold_s


REQUIRED_PRESENTATION_FIELDS = {
    "displayMode": str,
    "selectedTab": (str, type(None)),
    "fullscreenOwner": (str, type(None)),
    "mediaPreference": (str, type(None)),
    "visualizerStatus": (str, type(None)),
    "displayPower": str,
    "musicActive": bool,
    "revision": int,
    "monotonicMs": (int, float),
}

# OPTIONAL, AND THAT IS WHAT MAKES THE TWO HALVES DEPLOYABLE IN EITHER ORDER
# (Owner, 2026-09-18). The app and this image ship through different lanes, so
# a field that is REQUIRED here would make every sample invalid until the app
# half landed, and a field that is merely unknown would do the same in the other
# direction -- `validate_presentation` rejects fields it does not name. Optional
# is the only shape that survives both orders.
#
# `projectmPreset` is the active Milkdrop preset, or null. The Owner asked for
# it beside the thermal and CPU numbers: "if this does become a stressor it's
# evident in the log and can be iterated on". Display state and fullscreen state
# were already in this record; the preset was the missing piece.
OPTIONAL_PRESENTATION_FIELDS = {
    "projectmPreset": (str, type(None)),
}

# These names are paths inside an upstream pack and routinely exceed the general
# 64-character bound -- e.g. "! Transition/Fast transition to black - levels
# effect === Goody's Lightning (ps 2-0) --- Isosceles edit.milk". Truncating to
# 64 would merge distinct presets into indistinguishable prefixes and defeat the
# correlation the field exists for, so this one field gets a longer bound. It is
# still a BOUND: the renderer may not smuggle unbounded text into retained
# telemetry through any field.
_MAX_STRING_LEN_BY_FIELD = {
    "projectmPreset": 200,
}

# The renderer must never be able to smuggle titles, URLs or other unbounded
# text into retained telemetry through this channel -- bound every string
# field and reject anything the schema does not name.
_MAX_STRING_LEN = 64


def validate_presentation(payload):
    """Validate a presentation snapshot payload. Returns (ok, errors) where
    errors is a list of human-readable strings. Does not mutate payload.
    This is the host-side gate the plan requires ("Validate the payload
    shape in the host") -- an invalid payload must never be logged as if it
    were a real sample.
    """
    errors = []
    if not isinstance(payload, dict):
        return False, ["payload is not an object"]

    unknown = set(payload) - set(REQUIRED_PRESENTATION_FIELDS) - set(OPTIONAL_PRESENTATION_FIELDS)
    if unknown:
        errors.append("unexpected field(s): %s" % sorted(unknown))

    checked = dict(REQUIRED_PRESENTATION_FIELDS)
    checked.update(OPTIONAL_PRESENTATION_FIELDS)
    for field, types in checked.items():
        if field not in payload:
            # An absent OPTIONAL field is a renderer that predates it, not a
            # fault: the two halves ship through different lanes.
            if field in OPTIONAL_PRESENTATION_FIELDS:
                continue
            errors.append("missing field: %s" % field)
            continue
        value = payload[field]
        if isinstance(value, bool) and types in (int, (int, float)):
            errors.append("field %s has wrong type: bool" % field)
            continue
        if not isinstance(value, types):
            errors.append("field %s has wrong type: %r" % (field, type(value).__name__))
            continue
        limit = _MAX_STRING_LEN_BY_FIELD.get(field, _MAX_STRING_LEN)
        if isinstance(value, str) and len(value) > limit:
            errors.append("field %s exceeds %d characters" % (field, limit))
    if "monotonicMs" in payload and not _is_finite_number(payload.get("monotonicMs")):
        errors.append("monotonicMs is not a finite number")
    if "revision" in payload and isinstance(payload.get("revision"), int) and payload["revision"] < 0:
        errors.append("revision must not be negative")

    display_mode = payload.get("displayMode")
    if "displayMode" in payload and display_mode not in DISPLAY_MODES:
        errors.append("displayMode not one of %s: %r" % (DISPLAY_MODES, display_mode))
    owner = payload.get("fullscreenOwner")
    if "fullscreenOwner" in payload and owner is not None and owner not in FULLSCREEN_OWNERS:
        errors.append("fullscreenOwner not one of %s: %r" % (FULLSCREEN_OWNERS, owner))

    # Presentation-state coherence: a fullscreen owner only makes sense in
    # FULL, and FULL always has one (something owns the whole screen).
    if display_mode == "TABBED" and owner is not None:
        errors.append("fullscreenOwner must be null while displayMode is TABBED, got %r" % (owner,))
    if display_mode == "FULL" and owner is None and "fullscreenOwner" in payload and "displayMode" in payload:
        errors.append("fullscreenOwner must not be null while displayMode is FULL")

    return (len(errors) == 0), errors


# ── the renderer's transition ring ───────────────────────────────────────────

def drain_transitions(transitions, cursor):
    """Which transitions in the host's ring this collector has not yet recorded.

    OfficeWallNaglight's electron/presentation-ipc.cjs keeps the last 20
    validated reports, oldest first, beside the current one, and never clears
    them: the collector decides what it has consumed. Until 2026-10-22 the
    collector read only `current`, so a mode that lived less than its ~1 s poll
    was never recorded (HomeHub FOLLOWUPS, "Finding 2, panel telemetry").

    The CURSOR is the (monotonicMs, revision) pair of the last transition
    recorded. monotonicMs is the HOST's stamp (boot-relative, suspend included),
    so it only grows within a boot even when the renderer reloads and restarts
    its revision count; the revision breaks a tie between two reports inside one
    clock tick (the host clock reads /proc/uptime, 10 ms).

    Contract:
      Inputs:  transitions: list of validated presentation records in ring order;
               cursor: (monotonicMs, revision) of the last one recorded, or None
               when this collector has recorded none yet.
      Outputs: (new: list of records to record, in order,
                cursor: the new cursor (unchanged when the ring is empty),
                cursor_lost: True when the cursor is no longer in the ring - the
                ring overflowed between polls or the host restarted - so some
                transitions may be missing and the first new record says so).
    First sight (cursor None) records NOTHING and only sets the cursor: the
    ring's history predates this collector, and replaying it would invent mode
    changes at every collector restart. Pure: no I/O.
    Implements: SR-030, LLR-1214
    """
    if not transitions:
        return [], cursor, False
    last = transitions[-1]
    newest = (last.get("monotonicMs"), last.get("revision"))
    if cursor is None:
        return [], newest, False
    for index in range(len(transitions) - 1, -1, -1):
        item = transitions[index]
        if (item.get("monotonicMs"), item.get("revision")) == tuple(cursor):
            return list(transitions[index + 1:]), newest, False
    after = [t for t in transitions if _is_finite_number(t.get("monotonicMs")) and t["monotonicMs"] > cursor[0]]
    return after, (newest if after else cursor), bool(after)


# ── retention / rotation arithmetic ──────────────────────────────────────────

def files_to_delete_for_retention(files, now_epoch_s, retention_days=7):
    """files: iterable of (name, mtime_epoch_s). Returns the subset of names
    older than retention_days. Pure arithmetic; caller does the unlink."""
    cutoff = now_epoch_s - retention_days * 86400
    return [name for name, mtime in files if mtime < cutoff]


def files_to_delete_for_cap(files, cap_bytes=50 * 1024 * 1024):
    """files: iterable of (name, mtime_epoch_s, size_bytes), any order.
    Deletes oldest-first until total size <= cap_bytes. Returns the list of
    names to delete, oldest first."""
    ordered = sorted(files, key=lambda f: f[1])
    total = sum(f[2] for f in ordered)
    to_delete = []
    i = 0
    while total > cap_bytes and i < len(ordered):
        name, _mtime, size = ordered[i]
        to_delete.append(name)
        total -= size
        i += 1
    return to_delete


# ── record assembly ──────────────────────────────────────────────────────────

def build_record(
    ts_utc,
    mono_s,
    boot_id,
    session_id,
    cpu_pct,
    sensors,
    gpu,
    cooling,
    cpufreq_mhz,
    kiosk,
    presentation,
    event=None,
):
    return {
        "v": SCHEMA_VERSION,
        "ts_utc": ts_utc,
        "mono_s": mono_s,
        "boot_id": boot_id,
        "session_id": session_id,
        "units": {"deg_c": "celsius", "cpu_pct": "percent_0_100", "rss": "kilobytes",
                  "cpufreq": "mhz"},
        "cpu_pct": cpu_pct,
        "sensors": sensors,
        "gpu": gpu,
        "cooling": cooling,
        "cpufreq_mhz": cpufreq_mhz,
        "kiosk": kiosk,
        "presentation": presentation,
        "event": event,
    }


def now_utc_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
