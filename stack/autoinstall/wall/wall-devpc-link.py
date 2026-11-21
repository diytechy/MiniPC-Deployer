#!/usr/bin/env python3
"""The panel's end of the office PC link: one SSH connection from the dev PC,
served as the forced command of the `wall-devpc` account (SR-190, SR-191).

WHAT IT IS. sshd starts one instance per connection, as `wall-devpc`, because
that account's authorized_keys holds exactly one line (firstboot's
`devpc-link` block, SR-189):

    restrict,command="/usr/local/lib/wall-panel/wall-devpc-link" ssh-ed25519 ...

The dev PC agent (EntertainmentPC) speaks the v1 line protocol (IF-090) on
this program's stdin and stdout. The program

  * reads the PC's lines and stamps a valid `presence` or `lights` with the
    PANEL's clock into /run/wall-devpc/state.json (IF-091), which the sensor
    service reads as one more presence input and as its cue to re-learn the
    room (OfficeWallNaglight). No timestamp ever crosses the link;
  * polls the backlight every 250 ms and sends `display` with the screen's
    lit/dark state: once as soon as it is known, then on every change;
  * sends `ping` every 30 s and ends the connection after 90 s without a line.

WHY A FILE AND NOT THE SENSOR SOCKET. The sensor socket serves one client, the
panel shell, checked by uid. A file owned by this program's own account also
tells the reader that the evidence came from the link and nothing else.

Contract:
  Inputs:  stdin: the PC's lines, one JSON object each, LF-terminated, at most
           MAX_LINE_BYTES before the LF (IF-090 v1; classify_line has the rules).
           Environment: SSH_ORIGINAL_COMMAND only, which must be empty. No other
           variable is read; tests patch the module constants below instead.
  Outputs: stdout: `display` and `ping` lines (IF-090 v1), non-blocking,
           through a bounded queue (OutputQueue), so a PC that stops reading
           never stalls the loop.
           STATE_FILE: the IF-091 schema-1 document (state_document), mode 0640,
           group wall-sensors through the setgid run directory, replaced
           atomically and only by the holder of LOCK_FILE.
           syslog, ident `wall-devpc-link`: stderr goes to the PC, so the one
           refusal line is the only thing ever written there. No key is logged.
  Exit:    0 after any end of a served connection (stdin EOF, SIGTERM or SIGHUP,
           a read or write error, SILENCE_TIMEOUT_S without a line, or output
           the PC does not take: over OUTPUT_QUEUE_MAX bytes queued, or
           OUTPUT_STALL_S with bytes waiting and none taken), having written
           linkUp false; 2 refused (SSH_ORIGINAL_COMMAND not empty, or the
           effective uid is not ACCOUNT's), with one stderr line; 1 when the lock
           cannot be taken or on an unexpected error (logged, never on stderr).

Layout: a pure core that imports anywhere, Windows included (classify_line,
LineBuffer, encode_message, OutputQueue, valid_document, prior_document,
LinkCore, DisplayTracker, backlight_state, describe, MalformedLog,
PresenceLog), and a thin I/O shell under "I/O shell" (refusal checks, the lock
and replacement, the select loop over stdin and stdout, the timers, signals,
the atomic write, syslog). The shell imports fcntl, pwd, select and syslog
inside its functions for that reason.

Implements: SR-190, SR-191, LLR-1685, LLR-1686, LLR-1687, LLR-1688, LLR-1689,
LLR-1690, LLR-1691, LLR-1692, LLR-1693, LLR-1695
"""
from __future__ import annotations

import collections
import errno
import json
import os
import re
import signal
import stat
import sys
import time

# ── the contract's constants (tests/fixtures/devpc-link-v1.json `constants`) ──
PROGRAM_NAME = "wall-devpc-link"
ACCOUNT = "wall-devpc"
FORCED_COMMAND = "/usr/local/lib/wall-panel/wall-devpc-link"
AUTHORIZED_KEYS_PREFIX = 'restrict,command="%s" ' % FORCED_COMMAND
RUN_DIR = "/run/wall-devpc"
TMPFILES_LINE = "d /run/wall-devpc 2750 wall-devpc wall-sensors -"
STATE_FILE = RUN_DIR + "/state.json"
LOCK_FILE = RUN_DIR + "/link.lock"
BACKLIGHT_ROOT = "/sys/class/backlight"
SYSLOG_IDENT = "wall-devpc-link"

PROTOCOL_VERSION = 1
MAX_LINE_BYTES = 4096
SEQ_MIN, SEQ_MAX = 1, 2147483647
WHY_MAX_CHARS = 64
AGENT_MAX_CHARS = 64
CAPABILITY_MAX_CHARS = 32
CAPABILITIES_MAX = 8

SCHEMA_VERSION = 1
PRESENCE_TTL_MS = 45000          # three missed 15 s heartbeats
TTL_MAX_MS = 120000              # root's validate_wake cap; a reader refuses more
STATE_MODE = 0o640
STATE_MAX_BYTES = 4096
LIGHTS_STATES = ("off", "on")

# ── the shell's timers (seconds; tests shorten them) ──
BACKLIGHT_POLL_S = 0.25
SELECT_TIMEOUT_S = 0.25
PING_INTERVAL_S = 30.0
SILENCE_TIMEOUT_S = 90.0
REPLACE_WAIT_S = 3.0             # for the replaced instance to let go of the lock
KILL_WAIT_S = 2.0                # after SIGKILL, for the kernel to release it
MALFORMED_LOG_INTERVAL_S = 60.0
READ_CHUNK = 65536
# What the PC may leave unread before it counts as gone (OutputQueue). The
# panel sends a ping every 30 s and a display line per screen change, a few
# dozen bytes each, and the kernel and ssh buffer far more in front of this
# queue, so 16 KiB is reached only by a PC that has stopped reading; 90 s with
# bytes waiting and none taken is the silence rule's output twin.
OUTPUT_QUEUE_MAX = 16384
OUTPUT_STALL_S = 90.0

LIT, DARK, UNKNOWN = "lit", "dark", "unknown"
_DIGITS = re.compile(r"[0-9]+")

# ══ pure core ═════════════════════════════════════════════════════════════════

Message = collections.namedtuple("Message", "kind fields")
"""One received line, classified.

kind is one of "ignored" (empty, or a well-formed type this side does not
handle), "malformed", "hello", "presence", "lights", "veto", "pong"; fields
holds the handled type's validated fields (state for lights, why for presence,
reason and seq for veto, agent and capabilities for hello, plus the raw object
under "object" for logging).
"""

IGNORED = Message("ignored", {})
MALFORMED = Message("malformed", {})


def _is_int(value) -> bool:
    """A JSON integer: Python int, and never bool (true is not 1)."""
    return type(value) is int


def _optional_text(obj: dict, key: str, limit: int) -> bool:
    """True when obj[key] is absent, null, or a string of at most `limit` chars."""
    value = obj.get(key)
    return value is None or (isinstance(value, str) and len(value) <= limit)


def _optional_seq(obj: dict) -> bool:
    """True when obj["seq"] is absent, null, or an integer in SEQ_MIN..SEQ_MAX."""
    value = obj.get("seq")
    return value is None or (_is_int(value) and SEQ_MIN <= value <= SEQ_MAX)


def _reject_constant(name):
    """json.loads hook: NaN and the infinities are not JSON."""
    raise ValueError("not JSON: " + name)


def _decode_object(raw: bytes):
    """The JSON value in `raw` (strict UTF-8, strict JSON), or raise ValueError."""
    try:
        return json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    except RecursionError:
        # A 4096-byte line can nest arrays two thousand deep, past the C
        # scanner's recursion limit. That is malformed, not a crash.
        raise ValueError("nested too deeply")


def classify_line(raw: bytes) -> Message:
    """Classify one line the PC sent (without its LF).

    Contract:
      Inputs:  raw: the line's bytes before its LF. LineBuffer passes an
               over-long line as its first MAX_LINE_BYTES + 1 bytes.
      Outputs: Message (see its docstring). Rules (IF-090 v1, C4):
               - over MAX_LINE_BYTES bytes: malformed (counted before the CR);
               - one trailing CR is stripped; an empty line is ignored;
               - not UTF-8, not JSON, not an object, `v` not the integer 1,
                 `type` not a string: malformed;
               - hello: agent 1..64 chars; capabilities an array of at most 8
                 strings of 1..32 chars;
                 presence: why absent, null or at most 64 chars;
                 lights: state "off" or "on"; seq absent, null or 1..2^31-1;
                 monitors and lamp are never validated (logs only);
                 veto: reason absent, null or at most 64 chars; seq as lights;
                 pong: no fields;
                 a handled type with a bad field is malformed;
               - any other string type (the panel's own display and ping
                 included) is ignored. Unknown fields are ignored everywhere.
      Raises:  nothing.
    Implements: LLR-1685
    """
    if len(raw) > MAX_LINE_BYTES:
        return MALFORMED
    if raw.endswith(b"\r"):
        raw = raw[:-1]
    if not raw:
        return IGNORED
    try:
        obj = _decode_object(raw)
    except ValueError:
        return MALFORMED
    if not isinstance(obj, dict):
        return MALFORMED
    version = obj.get("v")
    kind = obj.get("type")
    if not (_is_int(version) and version == PROTOCOL_VERSION) or not isinstance(kind, str):
        return MALFORMED
    if kind == "presence":
        if not _optional_text(obj, "why", WHY_MAX_CHARS):
            return MALFORMED
        return Message("presence", {"why": obj.get("why"), "object": obj})
    if kind == "lights":
        if obj.get("state") not in LIGHTS_STATES or not _optional_seq(obj):
            return MALFORMED
        return Message("lights", {"state": obj["state"], "seq": obj.get("seq"), "object": obj})
    if kind == "veto":
        if not _optional_text(obj, "reason", WHY_MAX_CHARS) or not _optional_seq(obj):
            return MALFORMED
        return Message("veto", {"reason": obj.get("reason"), "seq": obj.get("seq"), "object": obj})
    if kind == "hello":
        agent, capabilities = obj.get("agent"), obj.get("capabilities")
        if not (isinstance(agent, str) and 1 <= len(agent) <= AGENT_MAX_CHARS):
            return MALFORMED
        if not (isinstance(capabilities, list) and len(capabilities) <= CAPABILITIES_MAX
                and all(isinstance(c, str) and 1 <= len(c) <= CAPABILITY_MAX_CHARS for c in capabilities)):
            return MALFORMED
        return Message("hello", {"agent": agent, "capabilities": capabilities, "object": obj})
    if kind == "pong":
        return Message("pong", {"object": obj})
    return IGNORED


class LineBuffer:
    """Split the PC's byte stream into lines, bounding what is kept.

    Contract:
      feed(data: bytes) -> list[bytes]: every line completed by an LF in `data`,
        without the LF, in order. A partial line is kept for the next call. Of
        a line longer than MAX_LINE_BYTES only its first MAX_LINE_BYTES + 1
        bytes are kept, so classify_line still sees it as over-long, and the
        rest is discarded through the next LF; memory stays bounded whatever
        the PC sends.
    Implements: LLR-1685
    """

    def __init__(self, limit: int = MAX_LINE_BYTES):
        self._keep = limit + 1
        self._pending = bytearray()

    def feed(self, data: bytes) -> list:
        lines = []
        start = 0
        while True:
            end = data.find(b"\n", start)
            chunk = data[start:] if end < 0 else data[start:end]
            room = self._keep - len(self._pending)
            if room > 0:
                self._pending += chunk[:room]
            if end < 0:
                return lines
            lines.append(bytes(self._pending))
            self._pending.clear()
            start = end + 1


def display_message(state: str, seq: int) -> dict:
    """The panel's `display` line: the backlight's lit ("on") or dark ("off") state.

    Implements: LLR-1686
    """
    return {"v": PROTOCOL_VERSION, "type": "display", "state": state, "seq": seq}


def ping_message() -> dict:
    """The panel's `ping` line, sent every PING_INTERVAL_S.

    Implements: LLR-1686
    """
    return {"v": PROTOCOL_VERSION, "type": "ping"}


def encode_message(message: dict) -> bytes:
    """One protocol line: compact JSON, UTF-8, one LF at the end and none inside.

    Implements: LLR-1686
    """
    return (json.dumps(message, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")


class OutputQueue:
    """The lines waiting for the PC: bounded, and written only as fast as it reads.

    Contract:
      OutputQueue(limit, stall_s): limit in bytes, stall_s in seconds
        (OUTPUT_QUEUE_MAX and OUTPUT_STALL_S in the shell).
      put(data, now_s) -> bool: append one whole encoded line; False, with
        nothing appended, when the queue would then hold more than `limit`
        bytes: the PC is not reading, and the caller ends the connection.
      flush(write, now_s): offer every waiting byte to write(bytes) -> int
        once; what it took leaves the front and the rest keeps its order, so a
        partial write never splits or reorders a line. BlockingIOError counts as
        nothing taken; any other OSError propagates (the connection is gone).
      stalled(now_s) -> bool: bytes have waited stall_s seconds with no byte
        taken (counted from when the queue last went from empty to non-empty,
        or from the last byte taken).
      pending -> int: the bytes waiting.
      now_s is a monotonic clock in seconds.
    WHY. A blocking write to a PC that has stopped reading would block the
    whole loop once the pipe and ssh's buffers filled, and with it every check
    that ends a connection: SIGTERM only sets a flag, so firstboot's key
    withdrawal, the silence timeout and the final linkUp false would all wait
    forever (Sol review of 2026-11-21, fix round 1).
    Implements: LLR-1695
    """

    def __init__(self, limit: int, stall_s: float):
        self.limit = limit
        self.stall_s = stall_s
        self._data = bytearray()
        self._progress = None

    @property
    def pending(self) -> int:
        return len(self._data)

    def put(self, data: bytes, now_s: float) -> bool:
        if len(self._data) + len(data) > self.limit:
            return False
        if not self._data:
            self._progress = now_s
        self._data += data
        return True

    def flush(self, write, now_s: float) -> None:
        if not self._data:
            return
        try:
            taken = write(bytes(self._data))
        except BlockingIOError:
            taken = 0
        if taken:
            del self._data[:taken]
            self._progress = now_s

    def stalled(self, now_s: float) -> bool:
        return bool(self._data) and now_s - self._progress >= self.stall_s


def valid_document(document) -> bool:
    """Whether `document` is a valid IF-091 state document, by the reader's rules.

    Contract:
      Inputs:  document: any parsed JSON value.
      Outputs: True for an object whose schemaVersion is the integer 1, whose
               presentAt is present and an integer or null, and whose ttlMs is
               an integer in 1..TTL_MAX_MS. lightsState, lightsChangedAt and
               linkUp are optional (a wrong type reads as absent); unknown keys
               are ignored. The sensor service applies the same rules (C6), and
               the shared fixture's `stateFiles` holds both sides to them.
    Implements: LLR-1687
    """
    if not isinstance(document, dict):
        return False
    if not (_is_int(document.get("schemaVersion")) and document["schemaVersion"] == SCHEMA_VERSION):
        return False
    if "presentAt" not in document:
        return False
    present_at = document["presentAt"]
    if present_at is not None and not _is_int(present_at):
        return False
    ttl = document.get("ttlMs")
    return _is_int(ttl) and 1 <= ttl <= TTL_MAX_MS


def prior_document(raw):
    """The state document found at connect, when it may be carried forward.

    Contract:
      Inputs:  raw: the file's bytes (read with the owner and size already
               checked by the shell), or None when there was no usable file.
      Outputs: the parsed document when it is valid (valid_document) and at
               most STATE_MAX_BYTES; otherwise None (start fresh).
    Implements: LLR-1687
    """
    if raw is None or len(raw) > STATE_MAX_BYTES:
        return None
    try:
        document = _decode_object(raw)
    except ValueError:
        return None
    return document if valid_document(document) else None


class LinkCore:
    """The state document across one connection (IF-091; C2).

    Contract:
      LinkCore(prior): prior is prior_document()'s result. A valid prior carries
        presentAt, lightsState (only "off" or "on") and lightsChangedAt (only an
        integer) forward; anything else starts from the three nulls.
      connect() -> dict: linkUp true; the document to write at connect.
      receive(message, now_ms) -> bool: a valid `presence` sets presentAt and a
        valid `lights` sets lightsState and lightsChangedAt, each to now_ms (the
        panel's epoch milliseconds at receipt); True when a write is due. Every
        other message changes nothing and returns False.
      disconnect() -> dict: linkUp false; the document to write at the end.
      document() -> dict: exactly the six IF-091 keys.
    Silence never erases presentAt: it expires on the reader's side by ttlMs.
    Implements: LLR-1687
    """

    def __init__(self, prior=None):
        prior = prior if valid_document(prior) else {}
        self.present_at = prior.get("presentAt")
        lights = prior.get("lightsState")
        self.lights_state = lights if isinstance(lights, str) and lights in LIGHTS_STATES else None
        changed = prior.get("lightsChangedAt")
        self.lights_changed_at = changed if _is_int(changed) else None
        self.link_up = False

    def connect(self) -> dict:
        self.link_up = True
        return self.document()

    def receive(self, message: Message, now_ms: int) -> bool:
        if message.kind == "presence":
            self.present_at = now_ms
            return True
        if message.kind == "lights":
            self.lights_state = message.fields["state"]
            self.lights_changed_at = now_ms
            return True
        return False

    def disconnect(self) -> dict:
        self.link_up = False
        return self.document()

    def document(self) -> dict:
        return {
            "schemaVersion": SCHEMA_VERSION,
            "presentAt": self.present_at,
            "ttlMs": PRESENCE_TTL_MS,
            "lightsState": self.lights_state,
            "lightsChangedAt": self.lights_changed_at,
            "linkUp": self.link_up,
        }


def encode_document(document: dict) -> bytes:
    """The state file's bytes: compact JSON and one LF (well under 4096 bytes).

    Implements: LLR-1692
    """
    return (json.dumps(document, separators=(",", ":")) + "\n").encode("ascii")


class DisplayTracker:
    """Which `display` line, if any, a backlight reading calls for (C5).

    Contract:
      observe(backlight) -> dict | None: backlight is LIT, DARK or UNKNOWN
        (backlight_state). The first known state is sent at once ("on" for
        lit, "off" for dark); afterwards only a lit/dark change is sent;
        UNKNOWN sends nothing and does not reset the last state sent. seq counts
        from 1 per connection (one tracker per connection). At four readings a
        second, seq cannot reach its 2^31-1 ceiling inside a connection's life.
    Implements: LLR-1688
    """

    def __init__(self):
        self.last_sent = None
        self.seq = 0

    def observe(self, backlight: str):
        if backlight == LIT:
            state = "on"
        elif backlight == DARK:
            state = "off"
        else:
            return None
        if state == self.last_sent:
            return None
        self.seq += 1
        self.last_sent = state
        return display_message(state, self.seq)


def _integer_file(path: str):
    """One non-negative decimal integer read from `path`, or None."""
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read(64).strip()
    except (OSError, UnicodeError):
        return None
    return int(text) if _DIGITS.fullmatch(text) else None


def backlight_state(root: str = None) -> str:
    """The screen's lit/dark state from a sysfs-shaped backlight directory.

    Contract:
      Inputs:  root: a directory of backlight devices, each with integer
               `brightness` and `max_brightness` files (default BACKLIGHT_ROOT).
      Outputs: a device is valid when both files hold integers, max > 0 and
               brightness <= max. LIT when any valid device reads above 0;
               DARK when at least one is valid and all read 0; UNKNOWN when none
               is valid (or the directory cannot be listed).
      Raises:  nothing.
    The rule is wall-local-setup.py backlight_dark's (LLR-911), which is itself
    pinned to the shell's displayLit(): DARK here exactly when backlight_dark is
    True (TC-1966 holds the two together on the same trees).
    Implements: LLR-1688
    """
    root = BACKLIGHT_ROOT if root is None else root
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return UNKNOWN
    signals = []
    for name in names:
        brightness = _integer_file(os.path.join(root, name, "brightness"))
        maximum = _integer_file(os.path.join(root, name, "max_brightness"))
        if brightness is None or maximum is None or maximum <= 0 or brightness > maximum:
            continue
        signals.append(brightness > 0)
    if not signals:
        return UNKNOWN
    return LIT if any(signals) else DARK


def _shown(value, limit: int = 200) -> str:
    """A received value as one bounded, escaped log token (never a raw newline)."""
    text = json.dumps(value, separators=(",", ":"), ensure_ascii=True)
    return text if len(text) <= limit else text[:limit] + "..."


def describe(message: Message):
    """The journal line for a received hello, lights or veto; None for the rest.

    Implements: LLR-1693
    """
    fields = message.fields
    if message.kind == "hello":
        return "hello: agent %s, capabilities %s" % (_shown(fields["agent"]), _shown(fields["capabilities"]))
    if message.kind == "lights":
        obj = fields["object"]
        extras = ", ".join("%s %s" % (key, _shown(obj[key])) for key in ("monitors", "lamp") if key in obj)
        return "lights %s received (seq %s%s)" % (
            fields["state"], _shown(fields["seq"]), "; " + extras if extras else "")
    if message.kind == "veto":
        return "veto received (reason %s, seq %s)" % (_shown(fields["reason"]), _shown(fields["seq"]))
    return None


class MalformedLog:
    """Rate-limits the malformed-line report: at most one line per interval.

    Contract:
      count(now_s) -> str | None: one more malformed line; the report line when
        none was written in the last interval_s, else None (the count waits).
      flush(now_s, force=False) -> str | None: the waiting count's line when the
        interval has passed (or force, at disconnect), else None.
      now_s is a monotonic clock in seconds. Each line carries the count of
      lines dropped since the previous report.
    Implements: LLR-1693
    """

    def __init__(self, interval_s: float = MALFORMED_LOG_INTERVAL_S):
        self.interval_s = interval_s
        self.pending = 0
        self.last_report = None

    def count(self, now_s: float):
        self.pending += 1
        return self.flush(now_s)

    def flush(self, now_s: float, force: bool = False):
        if not self.pending:
            return None
        if not force and self.last_report is not None and now_s - self.last_report < self.interval_s:
            return None
        line = "dropped %d malformed line%s since the last report" % (
            self.pending, "" if self.pending == 1 else "s")
        self.pending = 0
        self.last_report = now_s
        return line


class PresenceLog:
    """Journal lines for presence starting and lapsing (logs only; C5).

    Contract:
      PresenceLog(ttl_ms, last_ms): last_ms is the carried presentAt (or None),
        so a presence still holding across a reconnect is not a new start.
      on_presence(now_ms, why) -> str | None: the "presence starting" line when
        this is the first presence after at least ttl_ms without one.
      tick(now_ms) -> str | None: the "presence lapsed" line once, when ttl_ms
        has passed since the last presence.
      now_ms is the panel's epoch milliseconds, the clock presentAt uses.
    Implements: LLR-1693
    """

    def __init__(self, ttl_ms: int = PRESENCE_TTL_MS, last_ms=None, now_ms=None):
        self.ttl_ms = ttl_ms
        self.last_ms = last_ms
        self.active = last_ms is not None and now_ms is not None and 0 <= now_ms - last_ms < ttl_ms

    def on_presence(self, now_ms: int, why):
        starting = not self.active
        self.active = True
        self.last_ms = now_ms
        return "presence starting (why %s)" % _shown(why) if starting else None

    def tick(self, now_ms: int):
        if self.active and now_ms - self.last_ms >= self.ttl_ms:
            self.active = False
            return "presence lapsed (no presence line for %d s)" % (self.ttl_ms // 1000)
        return None


def refusal(original_command: str, euid: int, account_uid) -> str | None:
    """Why this process must not serve, or None (C5).

    Contract:
      Inputs:  original_command: SSH_ORIGINAL_COMMAND ("" when unset);
               euid: the effective uid; account_uid: ACCOUNT's uid or None when
               there is no such account.
      Outputs: a one-line reason when a command was asked for (the key runs the
               link and nothing else) or the uid is not the account's; None to
               serve.
    Implements: LLR-1689
    """
    if original_command:
        return "this key runs the office PC link only; no command is accepted"
    if account_uid is None or euid != account_uid:
        return "must run as %s" % ACCOUNT
    return None


# ══ I/O shell ═════════════════════════════════════════════════════════════════

STDIN, STDOUT = 0, 1


def open_journal() -> None:
    """Route journal() to syslog under SYSLOG_IDENT (journald holds /dev/log)."""
    import syslog
    syslog.openlog(SYSLOG_IDENT, syslog.LOG_PID, syslog.LOG_DAEMON)


def journal(message: str, warning: bool = False) -> None:
    """One journal line. Never stderr: a forced command's stderr goes to the PC.

    Implements: LLR-1693
    """
    import syslog
    syslog.syslog(syslog.LOG_WARNING if warning else syslog.LOG_INFO, message)


def epoch_ms() -> int:
    """The panel's wall clock in epoch milliseconds: what presentAt records."""
    return time.time_ns() // 1000000


def _try_flock(fd: int) -> bool:
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _wait_flock(fd: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while True:
        if _try_flock(fd):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _lock_holder(fd: int):
    """The pid recorded in the lock file, or None."""
    try:
        text = os.pread(fd, 32, 0).decode("ascii", "replace").strip()
    except OSError:
        return None
    return int(text) if _DIGITS.fullmatch(text) else None


def holder_is_link(pid, uid: int) -> bool:
    """Whether `pid` is a running wall-devpc-link of `uid`: only that is signalled.

    A pid in the file can be stale (a reused pid, a crashed instance); /proc
    tells us whether it is still this program, run by this account.
    Implements: LLR-1690
    """
    if pid is None or pid <= 1 or pid == os.getpid():
        return False
    try:
        if os.stat("/proc/%d" % pid).st_uid != uid:
            return False
        with open("/proc/%d/cmdline" % pid, "rb") as handle:
            argv = handle.read(4096).split(b"\0")
    except OSError:
        return False
    return any(os.path.basename(arg.decode("utf-8", "replace")) == PROGRAM_NAME for arg in argv[:3] if arg)


def _signal(pid: int, signum: int) -> None:
    try:
        os.kill(pid, signum)
    except OSError:
        pass


def take_lock():
    """Become the one instance: hold LOCK_FILE, replacing a running holder.

    Contract:
      Outputs: (fd, replaced_pid): fd holds an exclusive flock on LOCK_FILE for
               the rest of the process and the file records this pid;
               replaced_pid is the instance that was told to go, or None.
               (None, holder) when the lock could not be taken.
    A held lock means an older connection's instance (a dead path, a panel
    that slept): it gets SIGTERM, writes linkUp false and exits; after
    REPLACE_WAIT_S it gets SIGKILL. Only a /proc-verified wall-devpc-link of
    this uid is ever signalled.
    Implements: LLR-1690
    """
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(LOCK_FILE, flags, 0o600)
    replaced = None
    if not _try_flock(fd):
        holder = _lock_holder(fd)
        uid = os.geteuid()
        if holder_is_link(holder, uid):
            _signal(holder, signal.SIGTERM)
            replaced = holder
        if not _wait_flock(fd, REPLACE_WAIT_S):
            # Read again: a holder that took the lock a moment before we looked
            # may not have written its pid yet when we first read the file.
            holder = _lock_holder(fd)
            if holder_is_link(holder, uid):
                _signal(holder, signal.SIGKILL)
            if not _wait_flock(fd, KILL_WAIT_S):
                os.close(fd)
                return None, holder
    os.ftruncate(fd, 0)
    os.pwrite(fd, b"%d\n" % os.getpid(), 0)
    return fd, replaced


def read_prior(account_uid: int):
    """The state file's bytes when it is a regular file of the account, else None.

    Opened without following a symlink and without blocking on a FIFO; the
    owner and size are checked on the open descriptor (C2, C6).
    Implements: LLR-1687
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(STATE_FILE, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != account_uid or info.st_size > STATE_MAX_BYTES:
            return None
        return os.read(fd, STATE_MAX_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)


def write_state(document: dict) -> None:
    """Replace STATE_FILE atomically: STATE_FILE.tmp, fchmod 0640, os.replace.

    The temporary is created exclusively (any leftover is removed first) and
    without following a symlink; fchmod makes the mode 0640 whatever the umask;
    the setgid run directory gives it group wall-sensors. Raises OSError.
    Implements: LLR-1692
    """
    data = encode_document(document)
    if len(data) > STATE_MAX_BYTES:
        raise OSError(errno.EFBIG, "state document over %d bytes" % STATE_MAX_BYTES)
    temporary = STATE_FILE + ".tmp"
    try:
        os.unlink(temporary)
    except FileNotFoundError:
        pass
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(temporary, flags, STATE_MODE)
    try:
        os.fchmod(fd, STATE_MODE)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
    except OSError:
        os.close(fd)
        _remove_quietly(temporary)
        raise
    os.close(fd)
    try:
        os.replace(temporary, STATE_FILE)
    except OSError:
        _remove_quietly(temporary)
        raise


def _remove_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


class StateWriter:
    """write_state, but a failure is logged once and the protocol goes on (C5).

    The next write due retries; a success after a failure says so.
    Implements: LLR-1692
    """

    def __init__(self):
        self.failing = False

    def write(self, document: dict) -> bool:
        try:
            write_state(document)
        except OSError as exc:
            if not self.failing:
                journal("cannot write %s (%s); serving on, retrying at the next write" % (STATE_FILE, exc),
                        warning=True)
            self.failing = True
            return False
        if self.failing:
            journal("%s written again" % STATE_FILE)
            self.failing = False
        return True


def write_stdout(data: bytes) -> int:
    """One non-blocking write to the PC: the bytes taken (BlockingIOError when none).

    Implements: LLR-1695
    """
    return os.write(STDOUT, data)


class _Stop:
    """Set by SIGTERM or SIGHUP; the loop notices within SELECT_TIMEOUT_S."""
    reason = None


def install_signal_handlers(stop: _Stop) -> None:
    def handler(signum, _frame):
        stop.reason = signal.Signals(signum).name

    signal.signal(signal.SIGTERM, handler)
    signal.signal(signal.SIGHUP, handler)


def handle_lines(lines, core: LinkCore, presence: PresenceLog, malformed: MalformedLog) -> bool:
    """Classify, record and log every line of one read; True when a write is due.

    One loop iteration handles every complete line available and writes at
    most once (C2): the caller writes after this returns.
    Implements: LLR-1691
    """
    now_ms, now_s = epoch_ms(), time.monotonic()
    due = False
    for raw in lines:
        message = classify_line(raw)
        due = core.receive(message, now_ms) or due
        if message.kind == "presence":
            line = presence.on_presence(now_ms, message.fields["why"])
        elif message.kind == "malformed":
            line = malformed.count(now_s)
        else:
            line = describe(message)
        if line:
            journal(line)
    return due


def serve_connection(core: LinkCore, writer: StateWriter, stop: _Stop) -> str:
    """The select loop: lines in, display and ping out, until the connection ends.

    Contract:
      Outputs: why the connection ended (for the disconnect line): a signal,
               end of input, a read or write error, SILENCE_TIMEOUT_S of
               silence, or output the PC does not read (OutputQueue: over
               OUTPUT_QUEUE_MAX bytes queued, or OUTPUT_STALL_S with bytes
               waiting and none taken).
    Every SELECT_TIMEOUT_S at most: the backlight is polled every
    BACKLIGHT_POLL_S (DisplayTracker decides what to send), a ping goes every
    PING_INTERVAL_S, and any complete line (malformed and empty ones too)
    resets the silence clock.
    STDOUT IS NON-BLOCKING. Lines go into a bounded OutputQueue and are written
    when select says stdout is writable, in the same select as stdin. A PC
    that stops reading therefore never blocks this loop: SIGTERM (firstboot's
    key withdrawal included), the silence timeout and the final linkUp false
    all stay live while output is stalled (Sol review, fix round 1).
    Implements: LLR-1691, LLR-1695
    """
    import select

    os.set_blocking(STDOUT, False)
    buffer = LineBuffer()
    tracker = DisplayTracker()
    malformed = MalformedLog()
    output = OutputQueue(OUTPUT_QUEUE_MAX, OUTPUT_STALL_S)
    presence = PresenceLog(PRESENCE_TTL_MS, core.present_at, epoch_ms())
    started = time.monotonic()
    last_line, next_ping, next_poll = started, started + PING_INTERVAL_S, started
    overflow = "output overflow (over %d bytes queued: the PC is not reading)" % OUTPUT_QUEUE_MAX
    try:
        while True:
            if stop.reason:
                return "signal " + stop.reason
            now = time.monotonic()
            if now >= next_poll:
                next_poll = now + BACKLIGHT_POLL_S
                # Read-only, and audited as such by name: occupancy-power.test.sh
                # A11 admits this file as a backlight READER only.
                display = tracker.observe(backlight_state(BACKLIGHT_ROOT))
                if display is not None:
                    if not output.put(encode_message(display), now):
                        return overflow
                    journal("display %s sent (seq %d)" % (display["state"], display["seq"]))
            if now >= next_ping:
                next_ping = now + PING_INTERVAL_S
                if not output.put(encode_message(ping_message()), now):
                    return overflow
            if now - last_line >= SILENCE_TIMEOUT_S:
                return "silence (no line for %g s)" % SILENCE_TIMEOUT_S
            if output.stalled(now):
                return "output stalled (the PC took nothing for %g s)" % OUTPUT_STALL_S
            for line in (presence.tick(epoch_ms()), malformed.flush(now)):
                if line:
                    journal(line)
            try:
                readable, writable, _ = select.select(
                    [STDIN], [STDOUT] if output.pending else [], [], SELECT_TIMEOUT_S)
            except OSError as exc:
                return "select error (%s)" % exc
            if writable:
                try:
                    output.flush(write_stdout, time.monotonic())
                except OSError as exc:
                    return "write error (%s)" % exc
            if not readable:
                continue
            try:
                # One read takes everything available: a pipe holds at most
                # READ_CHUNK (64 KiB) by default, so this is "every complete
                # line available" in one iteration, and one write after it.
                data = os.read(STDIN, READ_CHUNK)
            except BlockingIOError:
                # stdin can share stdout's open file (sshd may hand over one
                # socket for both), and so its non-blocking flag: not ready yet.
                continue
            except OSError as exc:
                return "read error (%s)" % exc
            if not data:
                return "end of input"
            lines = buffer.feed(data)
            if not lines:
                continue
            last_line = time.monotonic()
            if handle_lines(lines, core, presence, malformed):
                writer.write(core.document())
    finally:
        line = malformed.flush(time.monotonic(), force=True)
        if line:
            journal(line)


def serve(account_uid: int) -> int:
    """Take the lock, write the connect document, serve, write the disconnect one.

    Implements: LLR-1690, LLR-1691
    """
    lock_fd, replaced = take_lock()
    if lock_fd is None:
        journal("could not take %s from pid %s within %g s; not serving" % (
            LOCK_FILE, replaced, REPLACE_WAIT_S + KILL_WAIT_S), warning=True)
        return 1
    stop = _Stop()
    install_signal_handlers(stop)
    core = LinkCore(prior_document(read_prior(account_uid)))
    writer = StateWriter()
    writer.write(core.connect())
    journal("connect (pid %d%s)" % (os.getpid(), ", replacing pid %d" % replaced if replaced else ""))
    status = 0
    try:
        reason = serve_connection(core, writer, stop)
    except Exception as exc:  # noqa: BLE001 - a bug still ends with linkUp false, logged
        reason, status = "unexpected error: %s: %s" % (type(exc).__name__, exc), 1
    writer.write(core.disconnect())
    journal("disconnect: " + reason, warning=bool(status))
    os.close(lock_fd)
    return status


def main() -> int:
    """Refuse, or serve one connection. See the module contract for exits.

    Implements: LLR-1689
    """
    import pwd

    try:
        account_uid = pwd.getpwnam(ACCOUNT).pw_uid
    except KeyError:
        account_uid = None
    reason = refusal(os.environ.get("SSH_ORIGINAL_COMMAND", ""), os.geteuid(), account_uid)
    if reason:
        sys.stderr.write("%s: refused: %s\n" % (PROGRAM_NAME, reason))
        return 2
    open_journal()
    try:
        return serve(account_uid)
    except Exception as exc:  # noqa: BLE001 - the last word goes to the journal, not to the PC
        journal("stopped on an unexpected error: %s: %s" % (type(exc).__name__, exc), warning=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
