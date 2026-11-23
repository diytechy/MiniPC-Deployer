#!/usr/bin/env python3
"""The panel's end of the office PC link: one SSH connection from the dev PC,
served as the forced command of the `wall-devpc` account (SR-190, SR-191,
SR-193).

WHAT IT IS. sshd starts one instance per connection, as `wall-devpc`, because
that account's authorized_keys holds exactly one line (firstboot's
`devpc-link` block, SR-189):

    restrict,command="/usr/local/lib/wall-panel/wall-devpc-link" ssh-ed25519 ...

The dev PC agent (EntertainmentPC) speaks the v2 line protocol (IF-090) on
this program's stdin and stdout. The program

  * stamps what the PC says with the PANEL's clock into
    /run/wall-devpc/state.json (IF-091, schema 2): a valid `presence` into
    presentAt; a `display` (Windows' console display state: on, off or
    dimmed, stored with dimmed as on) into lightsState, lightsChangedAt and
    displayConnectionId; every complete line into lastLineAt. The sensor
    service reads the file as one more presence input, as the PC's display
    state for the shell's follow rule, and as its cue to re-learn the room
    (OfficeWallNaglight). No timestamp ever crosses the link;
  * evaluates the panel's OWN presence once at connect and then every
    PUBLICATION_POLL_S: the gate /etc/wall-panel/devpc-link.json (SR-193:
    root's file, rendered by firstboot from WALL_DEVPC_SEND_PRESENCE) and,
    only while the gate is on, the sensor service's publication
    /run/wall-local-presence/presence.json (IF-092). It sends `panelPresence`
    with that value at connect, at once on every change, and every 15 s while
    it is true. With the gate off it always sends `present: false`, so the
    PC's screens run on Windows' own timer alone;
  * sends `ping` every 30 s and ends the connection after 90 s without a line.

The panel's own screen is not this program's business any more: v1 polled
the panel's screen and told the PC, which switched its monitors and lamp to
follow. v2 retired all of that (the PC no longer acts on the panel's screen),
so this program reads no display device at all.

WHY FILES AND NOT THE SENSOR SOCKET. The sensor socket serves one client, the
panel shell, checked by uid. A file owned by this program's own account also
tells the reader that the evidence came from the link and nothing else; the
same holds the other way round for the publication, owned by `wall-sensors`.

Contract:
  Inputs:  stdin: the PC's lines, one JSON object each, LF-terminated, at most
           MAX_LINE_BYTES before the LF (IF-090 v2; classify_line has the rules).
           GATE_FILE (owner uid GATE_OWNER_UID) and PUBLICATION_FILE (owner
           PUBLICATION_ACCOUNT), each opened read-only, without following a
           symlink and without blocking, and checked on the descriptor
           (gate_reading, publication_reading have the rules).
           Environment: SSH_ORIGINAL_COMMAND only, which must be empty. No other
           variable is read; tests patch the module constants below instead.
  Outputs: stdout: `panelPresence` and `ping` lines (IF-090 v2), non-blocking,
           through a bounded queue (OutputQueue), so a PC that stops reading
           never stalls the loop.
           STATE_FILE: the IF-091 schema-2 document (LinkCore.document), mode
           0640, group wall-sensors through the setgid run directory, replaced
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

TWO CLOCKS. The panel's epoch milliseconds stamp everything persisted
(presentAt, lightsChangedAt, lastLineAt) and are the `now` of the
publication's freshness; the program's monotonic milliseconds alone schedule
(the state file's pending lastLineAt write, the panelPresence heartbeat), so
a wall-clock step neither delays nor hastens either.

Layout: a pure core that imports anywhere, Windows included (classify_line,
LineBuffer, the encoders, OutputQueue, valid_document, prior_document,
LinkCore, gate_reading/gate_on, publication_reading/publication_present,
PresenceSender, DisplayLog, EvaluationLog, MalformedLog, PresenceLog,
refusal), and a thin I/O shell under "I/O shell" (the file readers and
link_presence, refusal checks, the lock and replacement, the select loop over
stdin and stdout, the timers, signals, the atomic write, syslog). The shell
imports fcntl, pwd, select and syslog inside its functions for that reason.

Implements: SR-190, SR-191, SR-193, LLR-1685, LLR-1686, LLR-1687, LLR-1689,
LLR-1690, LLR-1691, LLR-1692, LLR-1693, LLR-1695, LLR-1700, LLR-1701,
LLR-1702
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

# ── the contract's constants (tests/fixtures/devpc-link-v2.json `constants`) ──
PROGRAM_NAME = "wall-devpc-link"
ACCOUNT = "wall-devpc"
FORCED_COMMAND = "/usr/local/lib/wall-panel/wall-devpc-link"
AUTHORIZED_KEYS_PREFIX = 'restrict,command="%s" ' % FORCED_COMMAND
RUN_DIR = "/run/wall-devpc"
TMPFILES_LINE = "d /run/wall-devpc 2750 wall-devpc wall-sensors -"
STATE_FILE = RUN_DIR + "/state.json"
LOCK_FILE = RUN_DIR + "/link.lock"
SYSLOG_IDENT = "wall-devpc-link"

PROTOCOL_VERSION = 2
MAX_LINE_BYTES = 4096
WHY_MAX_CHARS = 64
AGENT_MAX_CHARS = 64
CAPABILITY_MAX_CHARS = 32
CAPABILITIES_MAX = 8
DISPLAY_STATES = ("on", "off", "dimmed")   # Windows' console display state, as the PC sends it
LIGHTS_STATES = ("on", "off")              # what the state file stores: dimmed is stored as on

SCHEMA_VERSION = 2
STATE_KEYS = ("schemaVersion", "presentAt", "ttlMs", "lightsState", "lightsChangedAt",
              "linkUp", "connectionId", "displayConnectionId", "lastLineAt")
PRESENCE_TTL_MS = 45000          # three missed 15 s heartbeats of the PC's presence
TTL_MAX_MS = 120000              # root's validate_wake cap; a reader refuses more
STATE_MODE = 0o640
STATE_MAX_BYTES = 4096
CONNECTION_ID = re.compile(r"[0-9a-f]{32}")   # matched whole (fullmatch)
LAST_LINE_WRITE_MS = 1000        # a pending lastLineAt waits this long after the last write

# The panel's own presence (C5). The gate is root's file, rendered by firstboot
# from WALL_DEVPC_SEND_PRESENCE; the publication is the sensor service's.
GATE_FILE = "/etc/wall-panel/devpc-link.json"
GATE_OWNER_UID = 0
GATE_SCHEMA_VERSION = 1
GATE_MAX_BYTES = 4096
PUBLICATION_FILE = "/run/wall-local-presence/presence.json"
PUBLICATION_ACCOUNT = "wall-sensors"
PUBLICATION_TMPFILES_LINE = "d /run/wall-local-presence 2750 wall-sensors wall-devpc -"
PUBLICATION_SCHEMA_VERSION = 1
PUBLICATION_MAX_BYTES = 4096
PUBLICATION_MAX_AGE_MS = 15000   # rewritten within this long, by the file's mtime
FUTURE_TOLERANCE_MS = 1000       # how far ahead of the panel's clock a stamp may be
PANEL_PRESENCE_HEARTBEAT_MS = 15000

# ── the shell's timers (seconds; tests shorten them) ──
# 0.1 s since 2026-11-22 (was 1.0): a change in the panel's presence is sent within
# about one poll. The select must wake at least as often, or it caps the poll at its
# own timeout. The evaluation reads two small files; at 10/s that costs nothing.
PUBLICATION_POLL_S = 0.1
SELECT_TIMEOUT_S = 0.05
PING_INTERVAL_S = 30.0
SILENCE_TIMEOUT_S = 90.0
REPLACE_WAIT_S = 3.0             # for the replaced instance to let go of the lock
KILL_WAIT_S = 2.0                # after SIGKILL, for the kernel to release it
MALFORMED_LOG_INTERVAL_S = 60.0
READ_CHUNK = 65536
# What the PC may leave unread before it counts as gone (OutputQueue). The
# panel sends a ping every 30 s and a panelPresence on each change and every
# 15 s while true, a few dozen bytes each, and the kernel and ssh buffer far
# more in front of this queue, so 16 KiB is reached only by a PC that has
# stopped reading; 90 s with bytes waiting and none taken is the silence
# rule's output twin.
OUTPUT_QUEUE_MAX = 16384
OUTPUT_STALL_S = 90.0

_DIGITS = re.compile(r"[0-9]+")

# ══ pure core ═════════════════════════════════════════════════════════════════

Message = collections.namedtuple("Message", "kind fields")
"""One received line, classified.

kind is one of "ignored" (empty, or a well-formed type this side does not
handle), "malformed", "hello", "presence", "display", "pong"; fields holds the
handled type's validated fields (why for presence, state for display, agent
and capabilities for hello, plus the raw object under "object").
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


def _json_object(raw: bytes):
    """The JSON object in `raw`, or None for anything else (never raises)."""
    try:
        value = _decode_object(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def classify_line(raw: bytes) -> Message:
    """Classify one line the PC sent (without its LF).

    Contract:
      Inputs:  raw: the line's bytes before its LF. LineBuffer passes an
               over-long line as its first MAX_LINE_BYTES + 1 bytes.
      Outputs: Message (see its docstring). Rules (IF-090 v2, C4):
               - over MAX_LINE_BYTES bytes: malformed (counted before the CR);
               - one trailing CR is stripped; an empty line is ignored;
               - not UTF-8, not JSON, not an object, `v` not the integer 2
                 (2.0, true, "2" and v1's 1 included), `type` not a string:
                 malformed;
               - hello: agent 1..64 chars; capabilities an array of at most 8
                 strings of 1..32 chars;
                 presence: why absent, null or at most 64 chars;
                 display: state "on", "off" or "dimmed" (required);
                 pong: no fields;
                 a handled type with a bad field is malformed;
               - any other string type is ignored: the panel's own
                 panelPresence and ping, v1's retired lights and veto, and
                 anything newer. Unknown fields are ignored everywhere.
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
    if kind == "display":
        state = obj.get("state")
        if not (isinstance(state, str) and state in DISPLAY_STATES):
            return MALFORMED
        return Message("display", {"state": state, "object": obj})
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


def panel_presence_message(present: bool) -> dict:
    """The panel's `panelPresence` line: its own presence as the gate allows (C5).

    `present` is always a JSON boolean on the wire.
    Implements: LLR-1686
    """
    return {"v": PROTOCOL_VERSION, "type": "panelPresence", "present": bool(present)}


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
    """Whether `document` is a valid IF-091 schema-2 state document, by the reader's rules.

    Contract:
      Inputs:  document: any parsed JSON value.
      Outputs: True for an object whose schemaVersion is the integer 2, whose
               presentAt is present and an integer or null, and whose ttlMs is
               an integer in 1..TTL_MAX_MS. Schema 1 (v1's file) is not valid.
               The other keys are optional and read as absent when their type
               is wrong (LinkCore applies that per key); unknown keys are
               ignored. The sensor service applies the same rules (C6), and the
               shared fixture's `stateFiles` holds both sides to them.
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
    document = _json_object(raw)
    return document if valid_document(document) else None


def _lights_state(value):
    """A stored lightsState ("on" or "off"), or None for anything else."""
    return value if isinstance(value, str) and value in LIGHTS_STATES else None


def _connection_id(value):
    """A connection id (32 lowercase hex digits), or None for anything else."""
    return value if isinstance(value, str) and CONNECTION_ID.fullmatch(value) else None


class LinkCore:
    """The schema-2 state document across one connection (IF-091; C2's writer).

    Contract:
      LinkCore(prior, connection_id): prior is prior_document()'s result;
        connection_id is this connection's id, 32 lowercase hex digits (the
        shell makes it from 16 bytes of os.urandom; ValueError otherwise). A
        valid prior carries presentAt, lightsState (only "on" or "off"),
        lightsChangedAt (only an integer) and displayConnectionId (only a
        connection id) forward, each on its own; anything else starts from
        nulls. lastLineAt always starts null.
      connect(mono_ms) -> dict: linkUp true; the document to write at connect.
      receive_batch(messages, epoch_ms, mono_ms) -> bool: one batch, every
        complete line one read made available, classified (Message). Each line
        sets lastLineAt to epoch_ms (empty, malformed and ignored lines
        included); a valid presence sets presentAt; a valid display maps dimmed
        to on, sets lightsState and lightsChangedAt only when that differs from
        lightsState, and always sets displayConnectionId to connectionId. True
        (write the document now) when the batch changed any key but lastLineAt,
        or when it changed only lastLineAt and tick() would say so.
      tick(mono_ms) -> bool: True (write now) when lastLineAt differs from the
        last document written (it is PENDING) and LAST_LINE_WRITE_MS have
        passed since the last write of any kind. The select loop calls it on
        every turn, so the file's lastLineAt trails the PC's last line by at
        most about LAST_LINE_WRITE_MS plus one select timeout.
      disconnect(mono_ms) -> dict: linkUp false; the document to write at the end.
      document() -> dict: exactly the nine STATE_KEYS, in order.
      A True answer counts as a write (the caller writes document() at once);
      a write the file system refuses is retried by the next one due.
      epoch_ms is the panel's wall clock (it stamps; a stepped clock is stamped
      as given); mono_ms is the program's monotonic clock (it alone schedules).
    Silence never erases presentAt: it expires on the reader's side by ttlMs.
    The display state is carried across a reconnect for the change comparison
    only: no reader treats it as current until displayConnectionId equals
    connectionId, which only this connection's own display line makes true.
    Implements: LLR-1687, LLR-1700
    """

    def __init__(self, prior, connection_id: str):
        if _connection_id(connection_id) is None:
            raise ValueError("connection_id must be 32 lowercase hex digits")
        prior = prior if valid_document(prior) else {}
        self.present_at = prior.get("presentAt")
        self.lights_state = _lights_state(prior.get("lightsState"))
        changed = prior.get("lightsChangedAt")
        self.lights_changed_at = changed if _is_int(changed) else None
        self.display_connection_id = _connection_id(prior.get("displayConnectionId"))
        self.connection_id = connection_id
        self.link_up = False
        self.last_line_at = None
        self._written_last_line_at = None
        self._last_write_ms = None

    def connect(self, mono_ms: int) -> dict:
        self.link_up = True
        self._wrote(mono_ms)
        return self.document()

    def receive_batch(self, messages, epoch_ms: int, mono_ms: int) -> bool:
        before = self._persisted()
        for message in messages:
            self.last_line_at = epoch_ms
            if message.kind == "presence":
                self.present_at = epoch_ms
            elif message.kind == "display":
                state = "off" if message.fields["state"] == "off" else "on"
                if state != self.lights_state:
                    self.lights_state = state
                    self.lights_changed_at = epoch_ms
                self.display_connection_id = self.connection_id
        if self._persisted() != before:
            self._wrote(mono_ms)
            return True
        return self.tick(mono_ms)

    def tick(self, mono_ms: int) -> bool:
        if self._last_write_ms is None or self.last_line_at == self._written_last_line_at:
            return False
        if mono_ms - self._last_write_ms < LAST_LINE_WRITE_MS:
            return False
        self._wrote(mono_ms)
        return True

    def disconnect(self, mono_ms: int) -> dict:
        self.link_up = False
        self._wrote(mono_ms)
        return self.document()

    def document(self) -> dict:
        return {
            "schemaVersion": SCHEMA_VERSION,
            "presentAt": self.present_at,
            "ttlMs": PRESENCE_TTL_MS,
            "lightsState": self.lights_state,
            "lightsChangedAt": self.lights_changed_at,
            "linkUp": self.link_up,
            "connectionId": self.connection_id,
            "displayConnectionId": self.display_connection_id,
            "lastLineAt": self.last_line_at,
        }

    def _persisted(self):
        """Every key a batch can change, except lastLineAt."""
        return (self.present_at, self.lights_state, self.lights_changed_at, self.display_connection_id)

    def _wrote(self, mono_ms: int) -> None:
        self._last_write_ms = mono_ms
        self._written_last_line_at = self.last_line_at


def encode_document(document: dict) -> bytes:
    """The state file's bytes: compact JSON and one LF (well under 4096 bytes).

    Implements: LLR-1692
    """
    return (json.dumps(document, separators=(",", ":")) + "\n").encode("ascii")


def gate_reading(raw, owner_ok: bool):
    """The presence gate as read from its file: (on, why).

    Contract:
      Inputs:  raw: the gate file's bytes (at most GATE_MAX_BYTES + 1 read),
               or None when there is no regular file to read (missing, a
               symlink, unreadable, not a regular file);
               owner_ok: the open file's owner is GATE_OWNER_UID (root).
      Outputs: (True, None) only for an object whose schemaVersion is the
               integer 1 and whose sendPresence is JSON true; otherwise
               (False, why), why one of "no file", "wrong owner",
               "over 4096 bytes", "invalid", "sendPresence false".
               A missing, unreadable, wrong-owner, over-long or invalid file
               is OFF (C5): the gate is the safety on camera-derived control
               of the PC.
    Implements: LLR-1701
    """
    if raw is None:
        return False, "no file"
    if not owner_ok:
        return False, "wrong owner"
    if len(raw) > GATE_MAX_BYTES:
        return False, "over %d bytes" % GATE_MAX_BYTES
    document = _json_object(raw)
    if (document is None
            or not (_is_int(document.get("schemaVersion")) and document["schemaVersion"] == GATE_SCHEMA_VERSION)
            or type(document.get("sendPresence")) is not bool):
        return False, "invalid"
    if document["sendPresence"] is not True:
        return False, "sendPresence false"
    return True, None


def gate_on(raw, owner_ok: bool) -> bool:
    """Whether the gate lets the panel's presence through (gate_reading's rule).

    Implements: LLR-1701
    """
    return gate_reading(raw, owner_ok)[0]


def publication_reading(raw, owner_ok: bool, mtime_ms, now_ms: int) -> str:
    """What the sensor service's publication says at now_ms, as one word.

    Contract:
      Inputs:  raw: the publication's bytes (at most PUBLICATION_MAX_BYTES + 1
               read), or None when there is no regular file to read;
               owner_ok: the open file's owner is PUBLICATION_ACCOUNT's uid
               (False when there is no such account);
               mtime_ms: the open file's st_mtime_ns // 1000000;
               now_ms: the panel's epoch milliseconds.
      Outputs: "present" only when all of this holds: the owner; at most
               PUBLICATION_MAX_BYTES; now - 15000 < mtime <= now + 1000 (a
               stalled sensor service reads as absent within 15 s); an object
               with schemaVersion the integer 1 and present a JSON boolean;
               when present is true, observedAt an integer and ttlMs an integer
               in 1..TTL_MAX_MS; present true, observedAt <= now + 1000 and
               now < observedAt + ttlMs. Otherwise "missing" (no file),
               "invalid" (owner, size or content), "stale" (the mtime) or
               "absent" (a valid document saying nobody, or a lease that is not
               current). The words are the journal's.
    Implements: LLR-1701
    """
    if raw is None:
        return "missing"
    if not owner_ok or len(raw) > PUBLICATION_MAX_BYTES:
        return "invalid"
    if not (_is_int(mtime_ms) and now_ms - PUBLICATION_MAX_AGE_MS < mtime_ms <= now_ms + FUTURE_TOLERANCE_MS):
        return "stale"
    document = _json_object(raw)
    if (document is None
            or not (_is_int(document.get("schemaVersion"))
                    and document["schemaVersion"] == PUBLICATION_SCHEMA_VERSION)
            or type(document.get("present")) is not bool):
        return "invalid"
    if document["present"] is not True:
        return "absent"
    observed, ttl = document.get("observedAt"), document.get("ttlMs")
    if not (_is_int(observed) and _is_int(ttl) and 1 <= ttl <= TTL_MAX_MS):
        return "invalid"
    if observed <= now_ms + FUTURE_TOLERANCE_MS and now_ms < observed + ttl:
        return "present"
    return "absent"


def publication_present(raw, owner_ok: bool, mtime_ms, now_ms: int) -> bool:
    """Whether the publication reads as present (publication_reading's rule).

    Implements: LLR-1701
    """
    return publication_reading(raw, owner_ok, mtime_ms, now_ms) == "present"


class PresenceSender:
    """Which `panelPresence` line, if any, an evaluation calls for (C5).

    Contract:
      PresenceSender(heartbeat_ms): one per connection.
      evaluate(value, mono_ms) -> dict | None: value is the evaluation's
        result (gate on AND publication present); mono_ms the program's
        monotonic milliseconds. The first evaluation's value is sent at once;
        afterwards a change is sent at once; and while the value is true it is
        sent again heartbeat_ms after the last send. A false is never repeated.
      value: the last value sent (None before the first).
    Implements: LLR-1702
    """

    def __init__(self, heartbeat_ms: int):
        self.heartbeat_ms = heartbeat_ms
        self.value = None
        self.sent_ms = None

    def evaluate(self, value: bool, mono_ms: int):
        value = bool(value)
        due = (self.value is None or value != self.value
               or (value and mono_ms - self.sent_ms >= self.heartbeat_ms))
        if not due:
            return None
        self.value, self.sent_ms = value, mono_ms
        return panel_presence_message(value)


def _shown(value, limit: int = 200) -> str:
    """A received value as one bounded, escaped log token (never a raw newline)."""
    text = json.dumps(value, separators=(",", ":"), ensure_ascii=True)
    return text if len(text) <= limit else text[:limit] + "..."


def describe(message: Message):
    """The journal line for a received hello; None for the rest.

    Implements: LLR-1693
    """
    if message.kind == "hello":
        fields = message.fields
        return "hello: agent %s, capabilities %s" % (_shown(fields["agent"]), _shown(fields["capabilities"]))
    return None


class DisplayLog:
    """One journal line per change of the PC's raw display state on a connection.

    Contract:
      on_display(state) -> str | None: state is a validated raw value (on, off
        or dimmed); "display <state> received" when it differs from the
        previous one on this connection (the first included), else None. The
        raw dimmed reaches the journal here although the file stores it as on.
    Implements: LLR-1693
    """

    def __init__(self):
        self.last = None

    def on_display(self, state: str):
        if state == self.last:
            return None
        self.last = state
        return "display %s received" % state


class EvaluationLog:
    """One journal line per change of the gate and of the publication's reading.

    Contract:
      observe(gate, publication) -> list[str]: gate is gate_reading's (on,
        why); publication is publication_reading's word, or None when it was
        not read (the gate is off). "presence gate on" or "presence gate off
        (<why>)" when the gate's (on, why) changed; "local presence
        publication <word>" when the word changed to another word. A
        publication that was not read is forgotten, so it is logged again when
        the gate next lets it be read.
    Implements: LLR-1693
    """

    def __init__(self):
        self.gate = None
        self.publication = None

    def observe(self, gate, publication) -> list:
        lines = []
        gate = tuple(gate)
        if gate != self.gate:
            self.gate = gate
            lines.append("presence gate on" if gate[0] else "presence gate off (%s)" % gate[1])
        if publication != self.publication:
            self.publication = publication
            if publication is not None:
                lines.append("local presence publication %s" % publication)
        return lines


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
    """Journal lines for the PC's presence starting and lapsing (logs only; C5).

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

FileReading = collections.namedtuple("FileReading", "raw uid mtime_ms")
"""A small file read through one descriptor: its bytes (at most the limit + 1),
its owner's uid and its mtime in epoch milliseconds (st_mtime_ns // 1000000)."""


def read_small_file(path: str, max_bytes: int):
    """A regular file's first max_bytes + 1 bytes, owner and mtime, or None.

    Opened read-only, without following a symlink and without blocking on a
    FIFO; the type, owner and mtime come from fstat on that same descriptor,
    so nothing can be swapped between the check and the read. None for a file
    that cannot be opened (missing, a symlink, no permission) or is not a
    regular file. Never raises.
    Implements: LLR-1701
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        return FileReading(os.read(fd, max_bytes + 1), info.st_uid, info.st_mtime_ns // 1000000)
    except OSError:
        return None
    finally:
        os.close(fd)


def link_presence(now_ms: int, gate_path: str, gate_uid: int, publication_path: str, publication_uid):
    """One evaluation of the panel's presence for the PC (C5): (value, gate, word).

    Contract:
      Inputs:  now_ms: the panel's epoch milliseconds; gate_path and its owner's
               uid (GATE_FILE, GATE_OWNER_UID); publication_path and its owner's
               uid (PUBLICATION_FILE, PUBLICATION_ACCOUNT's uid, or None when
               there is no such account).
      Outputs: value: gate on AND publication present; gate: gate_reading's
               (on, why); word: publication_reading's word, or None when the
               gate is off (the publication is read only while it is on).
    Implements: LLR-1701
    """
    found = read_small_file(gate_path, GATE_MAX_BYTES)
    gate = gate_reading(None if found is None else found.raw, found is not None and found.uid == gate_uid)
    if not gate[0]:
        return False, gate, None
    found = read_small_file(publication_path, PUBLICATION_MAX_BYTES)
    if found is None:
        word = publication_reading(None, False, None, now_ms)
    else:
        word = publication_reading(found.raw, publication_uid is not None and found.uid == publication_uid,
                                   found.mtime_ms, now_ms)
    return word == "present", gate, word


def account_uid(name: str):
    """The uid of account `name`, or None when there is no such account."""
    import pwd
    try:
        return pwd.getpwnam(name).pw_uid
    except KeyError:
        return None


class PresenceEvaluator:
    """The shell's evaluation: link_presence with the real paths and owners.

    The publication's owner is resolved by name and cached once found (an
    account that does not exist yet is looked up again next time and reads
    as absent meanwhile); every change of the gate and of the publication's
    reading is journalled once (EvaluationLog).
    Implements: LLR-1701, LLR-1693
    """

    def __init__(self):
        self._publication_uid = None
        self.log = EvaluationLog()

    def publication_uid(self):
        if self._publication_uid is None:
            self._publication_uid = account_uid(PUBLICATION_ACCOUNT)
        return self._publication_uid

    def evaluate(self, now_ms: int) -> bool:
        value, gate, word = link_presence(now_ms, GATE_FILE, GATE_OWNER_UID, PUBLICATION_FILE,
                                          self.publication_uid())
        for line in self.log.observe(gate, word):
            journal(line)
        return value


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
    """The panel's wall clock in epoch milliseconds: what the state file stamps."""
    return time.time_ns() // 1000000


def monotonic_ms() -> int:
    """The program's monotonic clock in milliseconds: what schedules writes and sends."""
    return time.monotonic_ns() // 1000000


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


class _Logs:
    """The per-connection journal helpers handle_lines feeds."""

    def __init__(self, present_at):
        self.presence = PresenceLog(PRESENCE_TTL_MS, present_at, epoch_ms())
        self.malformed = MalformedLog()
        self.display = DisplayLog()


def handle_lines(lines, core: LinkCore, logs: _Logs) -> bool:
    """Classify and log every line of one read, then record them as ONE batch.

    True when a write is due; the caller writes after this returns, so one
    loop iteration writes at most once (C2).
    Implements: LLR-1691
    """
    now_ms, now_s = epoch_ms(), time.monotonic()
    messages = []
    for raw in lines:
        message = classify_line(raw)
        messages.append(message)
        if message.kind == "presence":
            line = logs.presence.on_presence(now_ms, message.fields["why"])
        elif message.kind == "malformed":
            line = logs.malformed.count(now_s)
        elif message.kind == "display":
            line = logs.display.on_display(message.fields["state"])
        else:
            line = describe(message)
        if line:
            journal(line)
    return core.receive_batch(messages, now_ms, monotonic_ms())


def send_presence(evaluator: PresenceEvaluator, sender: PresenceSender, output: OutputQueue, now_s: float) -> bool:
    """Evaluate once and queue the panelPresence line it calls for.

    False when the queue refused the line (the PC is not reading). A line
    sent on a change is journalled; the heartbeat's repeats are not.
    Implements: LLR-1702
    """
    value = evaluator.evaluate(epoch_ms())
    previous = sender.value
    message = sender.evaluate(value, monotonic_ms())
    if message is None:
        return True
    if not output.put(encode_message(message), now_s):
        return False
    if previous != message["present"]:
        journal("panelPresence %s sent" % ("true" if message["present"] else "false"))
    return True


def serve_connection(core: LinkCore, writer: StateWriter, stop: _Stop) -> str:
    """The select loop: lines in, panelPresence and ping out, until the connection ends.

    Contract:
      Outputs: why the connection ended (for the disconnect line): a signal,
               end of input, a read or write error, SILENCE_TIMEOUT_S of
               silence, or output the PC does not read (OutputQueue: over
               OUTPUT_QUEUE_MAX bytes queued, or OUTPUT_STALL_S with bytes
               waiting and none taken).
    The first turn evaluates the panel's presence before anything else is
    queued, so panelPresence is the connection's first line; after that it is
    evaluated every PUBLICATION_POLL_S (PresenceSender decides what to send),
    a ping goes every PING_INTERVAL_S, any complete line (malformed and empty
    ones too) resets the silence clock, and every turn (the select's own
    SELECT_TIMEOUT_S included, so with no line at all) asks LinkCore.tick
    whether a pending lastLineAt is due.
    STDOUT IS NON-BLOCKING. Lines go into a bounded OutputQueue and are written
    when select says stdout is writable, in the same select as stdin. A PC
    that stops reading therefore never blocks this loop: SIGTERM (firstboot's
    key withdrawal included), the silence timeout and the final linkUp false
    all stay live while output is stalled (Sol review, fix round 1).
    Implements: LLR-1691, LLR-1695, LLR-1702
    """
    import select

    os.set_blocking(STDOUT, False)
    buffer = LineBuffer()
    logs = _Logs(core.present_at)
    output = OutputQueue(OUTPUT_QUEUE_MAX, OUTPUT_STALL_S)
    evaluator = PresenceEvaluator()
    sender = PresenceSender(PANEL_PRESENCE_HEARTBEAT_MS)
    started = time.monotonic()
    last_line, next_ping, next_evaluation = started, started + PING_INTERVAL_S, started
    overflow = "output overflow (over %d bytes queued: the PC is not reading)" % OUTPUT_QUEUE_MAX
    try:
        while True:
            if stop.reason:
                return "signal " + stop.reason
            now = time.monotonic()
            if now >= next_evaluation:
                next_evaluation = now + PUBLICATION_POLL_S
                if not send_presence(evaluator, sender, output, now):
                    return overflow
            if now >= next_ping:
                next_ping = now + PING_INTERVAL_S
                if not output.put(encode_message(ping_message()), now):
                    return overflow
            if now - last_line >= SILENCE_TIMEOUT_S:
                return "silence (no line for %g s)" % SILENCE_TIMEOUT_S
            if output.stalled(now):
                return "output stalled (the PC took nothing for %g s)" % OUTPUT_STALL_S
            for line in (logs.presence.tick(epoch_ms()), logs.malformed.flush(now)):
                if line:
                    journal(line)
            if core.tick(monotonic_ms()):
                writer.write(core.document())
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
                # line available" in one batch, and at most one write after it.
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
            if handle_lines(lines, core, logs):
                writer.write(core.document())
    finally:
        line = logs.malformed.flush(time.monotonic(), force=True)
        if line:
            journal(line)


def serve(account_uid: int) -> int:
    """Take the lock, write the connect document, serve, write the disconnect one.

    The connection's id is 16 bytes of os.urandom as 32 lowercase hex digits,
    made here at connect; the state file carries it as connectionId (C2).
    Implements: LLR-1690, LLR-1691
    """
    lock_fd, replaced = take_lock()
    if lock_fd is None:
        journal("could not take %s from pid %s within %g s; not serving" % (
            LOCK_FILE, replaced, REPLACE_WAIT_S + KILL_WAIT_S), warning=True)
        return 1
    stop = _Stop()
    install_signal_handlers(stop)
    core = LinkCore(prior_document(read_prior(account_uid)), os.urandom(16).hex())
    writer = StateWriter()
    writer.write(core.connect(monotonic_ms()))
    journal("connect (pid %d%s)" % (os.getpid(), ", replacing pid %d" % replaced if replaced else ""))
    status = 0
    try:
        reason = serve_connection(core, writer, stop)
    except Exception as exc:  # noqa: BLE001 - a bug still ends with linkUp false, logged
        reason, status = "unexpected error: %s: %s" % (type(exc).__name__, exc), 1
    writer.write(core.disconnect(monotonic_ms()))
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
