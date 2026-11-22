"""SR-189..SR-191, SR-193..SR-195 (IF-090, IF-091, IF-092): the office PC link
v2, the panel image's half.

Every layer is asserted against the shared contract, tests/fixtures/
devpc-link-v2.json (byte-identical in MiniPC-Deployer, OfficeWallNaglight and
EntertainmentPC), or against firstboot's, the installer's and the unit's own
text, never against this module's output:

* TC-1961 -- the fixture is the pinned one (sha256, size, LF); v1's is gone.
* TC-1962 -- every `panelReceives` line, the `panel` column of `lengthCases`
  and every `pcSends` object through classify_line (and LineBuffer).
* TC-1963 -- the encoders produce `panelSends` exactly.
* TC-1964 -- every `linkWriter` session and the writer half of
  `composedWake` through LinkCore (both clocks); the `valid` column of
  `stateFiles` and `sizeCases` through the prior-document rules.
* TC-1969..TC-1972, TC-2210, TC-2211 -- the I/O shell as a real process
  (Linux only: run under WSL as an ordinary user), with module constants
  patched by a small wrapper: panelPresence at connect, on a change of the
  gate or the publication and on its heartbeat; the schema-2 state file
  through presence, display, a malformed line, EOF and silence, and its
  pending lastLineAt; the 0640 tmp-then-replace write; a second instance
  replacing the first; the refusals.
* TC-1982 -- the journal helpers.
* TC-1967, TC-2209 -- the module's constants against the fixture and
  firstboot's, the installer's and the unit's text.
* TC-1973..TC-1978, TC-2202, TC-2203 -- the firstboot devpc-link block cut
  out between its markers and EXECUTED under bash with every system command a
  recording stub. TC-2200, TC-2201 -- the devpc-link-knobs block and the
  kiosk.env rendering, executed the same way.
* TC-2204, TC-2205 -- the sensor installer's publication directory (static
  order and executed) and the sensor unit's two lines.
* TC-2206 -- every `linkPresence` case through the real readers on temp files
  and through the pure functions. TC-2207 -- `panelPresenceSchedule` through
  PresenceSender.
* TC-1983, TC-2212 -- the knobs, line endings, the git mode.
* TC-1984 -- the bounded output queue (pure). TC-1985 -- a PC that stops
  reading, as a process with an unread stdout pipe (Sol review, fix round 1).

Root's wake check (TC-2208) is tests/test_wall_devpc_wake.py.

WHAT THIS DOES NOT PROVE. No sshd is involved: that sshd runs the forced
command with a clean stdout, that `restrict` holds, and the real accounts,
groups, tmpfiles directories, reader traverses and the sensor unit's sandbox
on the panel are the coordinator's live steps.

Implements tests: TC-1961, TC-1962, TC-1963, TC-1964, TC-1967, TC-1969,
TC-1970, TC-1971, TC-1972, TC-1973, TC-1974, TC-1975, TC-1976, TC-1977,
TC-1978, TC-1982, TC-1983, TC-1984, TC-1985, TC-2200, TC-2201, TC-2202,
TC-2203, TC-2204, TC-2205, TC-2206, TC-2207, TC-2209, TC-2210, TC-2211,
TC-2212.
"""
from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from git_retry import run_git  # transient shared-.git faults: see tests/git_retry.py

ROOT = Path(__file__).resolve().parents[1]
WALL = ROOT / "stack" / "autoinstall" / "wall"
FIXTURE_PATH = ROOT / "tests" / "fixtures" / "devpc-link-v2.json"
# Pinned by the v2 build plan of 2026-11-21 (the contract's opening paragraph):
# the same bytes in all three repositories.
FIXTURE_SHA256 = "135a011ed94c369aff8f3caef15d7f4baaad9acc33a54f421d51994c6d9c2292"
FIXTURE_BYTES = 133204
FIXTURE = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
C = FIXTURE["constants"]
BASH = shutil.which("bash")
needs_bash = pytest.mark.skipif(BASH is None, reason="needs bash")
linux_only = pytest.mark.skipif(os.name == "nt", reason="the I/O shell needs Linux: run under WSL")
HEX32 = re.compile(C["connectionIdPattern"])


def load_script(name, filename):
    loader = importlib.machinery.SourceFileLoader(name, str(WALL / filename))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


link = load_script("wall_devpc_link", "wall-devpc-link.py")


def canon(value):
    """Strict JSON equality: true and 1 differ here, unlike under Python's ==."""
    return json.dumps(value, sort_keys=True)


def compact(document):
    """A document as the fixture says it is written: compact JSON plus LF."""
    return (json.dumps(document, separators=(",", ":")) + "\n").encode("utf-8")


# ── TC-1961: the fixture ─────────────────────────────────────────────────────

def test_tc1961_the_fixture_is_the_pinned_contract():
    raw = FIXTURE_PATH.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == FIXTURE_SHA256
    assert len(raw) == FIXTURE_BYTES
    assert b"\r" not in raw and raw.decode("ascii")
    assert FIXTURE["contractVersion"] == 2
    # v2 replaces v1's fixture; nothing may still read it.
    assert not (ROOT / "tests" / "fixtures" / "devpc-link-v1.json").exists()


# ── TC-1962: what the panel receives ─────────────────────────────────────────

@pytest.mark.parametrize("case", FIXTURE["panelReceives"],
                         ids=["%02d" % i for i in range(len(FIXTURE["panelReceives"]))])
def test_tc1962_panel_receives(case):
    message = link.classify_line(case["line"].encode("utf-8"))
    assert message.kind == case["kind"], case["line"]
    if "state" in case:
        assert message.fields["state"] == case["state"]
    if "why" in case:
        assert canon(message.fields["why"]) == canon(case["why"])


def _length_line(case):
    spec = FIXTURE["lengthCases"]
    head, tail = case["prefix"].encode(), case["suffix"].encode()
    line = head + spec["fill"].encode() * (case["bytes"] - len(head) - len(tail)) + tail
    assert len(line) == case["bytes"]
    return line


@pytest.mark.parametrize("case", FIXTURE["lengthCases"]["cases"],
                         ids=lambda c: "%s-%d" % (json.loads(c["prefix"] + '"}')["type"], c["bytes"]))
def test_tc1962_length_cases_panel_column(case):
    line = _length_line(case)
    assert link.classify_line(line).kind == case["panel"]
    # Through the buffer as well, split across reads and followed by a good
    # line: an over-long line is discarded through its LF and reading goes on.
    stream = line + b"\n" + b'{"v":2,"type":"pong"}\n'
    buffer, lines = link.LineBuffer(), []
    for at in range(0, len(stream), 1000):
        lines += buffer.feed(stream[at:at + 1000])
    assert [link.classify_line(raw).kind for raw in lines] == [case["panel"], "pong"]
    assert all(len(raw) <= C["maxLineBytes"] + 1 for raw in lines)


@pytest.mark.parametrize("name", sorted(FIXTURE["pcSends"]))
def test_tc1962_every_pc_send_decodes_to_its_own_type(name):
    sent = FIXTURE["pcSends"][name]
    for raw in (json.dumps(sent).encode(), json.dumps(sent, separators=(",", ":")).encode() + b"\r"):
        message = link.classify_line(raw)
        assert message.kind == sent["type"], name
        if sent["type"] == "display":
            assert message.fields["state"] == sent["state"]
        if sent["type"] == "presence":
            assert message.fields["why"] == sent.get("why")
        if sent["type"] == "hello":
            assert message.fields["agent"] == C["agentString"]
            assert message.fields["capabilities"] == C["helloCapabilities"]


def test_tc1962_the_buffer_keeps_partial_lines_and_bounds_a_flood():
    buffer = link.LineBuffer()
    assert buffer.feed(b'{"v":2,"ty') == []
    assert buffer.feed(b'pe":"pong"}\r\n\n{"v"') == [b'{"v":2,"type":"pong"}\r', b""]
    flood = b"x" * 200000
    assert buffer.feed(flood) == []
    [kept] = buffer.feed(b'\n')
    assert len(kept) == C["maxLineBytes"] + 1
    assert link.classify_line(kept).kind == "malformed"


def test_tc1962_deep_nesting_and_non_json_constants_are_malformed_not_a_crash():
    for raw in (b"[" * 2000 + b"]" * 2000, b'{"v":2,"type":"pong","x":NaN}', b'{"v":2,"type":"pong","x":-Infinity}',
                b"\xff\xfe", b'{"v":2,"type":"pong"} x'):
        assert link.classify_line(raw).kind == "malformed", raw[:30]


# ── TC-1963: what the panel sends ────────────────────────────────────────────

def test_tc1963_the_encoders_produce_panel_sends():
    sends = FIXTURE["panelSends"]
    built = {"panelPresenceTrue": link.panel_presence_message(True),
             "panelPresenceFalse": link.panel_presence_message(False),
             "ping": link.ping_message()}
    assert set(built) == set(sends)
    for name, message in built.items():
        encoded = link.encode_message(message)
        assert encoded.endswith(b"\n") and encoded.count(b"\n") == 1, name
        assert len(encoded) - 1 <= C["maxLineBytes"]
        assert canon(json.loads(encoded.decode("utf-8"))) == canon(sends[name]), name


# ── TC-1964: the state document ──────────────────────────────────────────────

def run_writer_steps(core, steps):
    """Drive LinkCore through fixture writer steps; read steps are skipped.

    Each step: connect, a batch (`recv`), a select-loop turn that read nothing
    (`tick`) or disconnect, at epoch `at` and monotonic `mono`."""
    checked = 0
    for step in steps:
        if step.get("read"):
            continue
        event = step.get("event")
        if event == "connect":
            due, document = True, core.connect(step["mono"])
        elif event == "disconnect":
            due, document = True, core.disconnect(step["mono"])
        elif event == "tick":
            due = core.tick(step["mono"])
            document = core.document()
        else:
            messages = [link.classify_line(line.encode("utf-8")) for line in step["recv"]]
            due = core.receive_batch(messages, step["at"], step["mono"])
            document = core.document()
        if step["state"] == "unchanged":
            assert not due, step
        else:
            assert due, step
            assert list(document) == C["stateFileKeys"]
            assert canon(document) == canon(step["state"]), step
            assert len(link.encode_document(document)) <= C["stateFileMaxBytes"]
        checked += 1
    return checked


def prior_of(prior):
    return link.prior_document(None if prior is None else json.dumps(prior).encode())


@pytest.mark.parametrize("session", FIXTURE["linkWriter"]["sessions"], ids=lambda s: s["name"])
def test_tc1964_link_writer_sessions(session):
    core = link.LinkCore(prior_of(session["prior"]), session["connectionId"])
    assert run_writer_steps(core, session["steps"]) == len(session["steps"])


def test_tc1964_the_writer_half_of_composed_wake():
    composed = FIXTURE["composedWake"]
    core = link.LinkCore(prior_of(composed["prior"]), composed["connectionId"])
    writers = [step for step in composed["steps"] if not step.get("read")]
    assert run_writer_steps(core, composed["steps"]) == len(writers) >= 10


def test_tc1964_a_connection_id_is_32_lowercase_hex_or_refused():
    for bad in ("0123456789ABCDEF0123456789ABCDEF", "0123456789abcdef0123456789abcde", "", None, 7):
        with pytest.raises(ValueError):
            link.LinkCore(None, bad)


def _carried(document, key, valid):
    value = document.get(key)
    return value if valid(value) else None


@pytest.mark.parametrize("case", FIXTURE["stateFiles"]["cases"], ids=lambda c: c["name"])
def test_tc1964_the_writer_carries_forward_only_what_a_reader_accepts(case):
    raw = case["raw"].encode() if "raw" in case else json.dumps(case["document"]).encode()
    # The shell checks the owner on the open file (read_prior) and passes no
    # bytes for a file the account does not own.
    prior = link.prior_document(raw if case["owner"] == C["account"] else None)
    assert (prior is not None) is case["valid"]
    connection = "fedcba9876543210" * 2
    written = link.LinkCore(prior, connection).connect(0)
    assert written["linkUp"] is True and written["schemaVersion"] == C["stateSchemaVersion"]
    assert written["ttlMs"] == C["presenceTtlMs"] and written["connectionId"] == connection
    assert written["lastLineAt"] is None
    carried = ("presentAt", "lightsState", "lightsChangedAt", "displayConnectionId")
    if case["valid"]:
        document = case["document"]
        assert canon(written["presentAt"]) == canon(document["presentAt"])
        assert written["lightsState"] == _carried(document, "lightsState", lambda v: v in ("on", "off"))
        assert canon(written["lightsChangedAt"]) == canon(
            _carried(document, "lightsChangedAt", lambda v: type(v) is int))
        assert written["displayConnectionId"] == _carried(
            document, "displayConnectionId", lambda v: isinstance(v, str) and HEX32.match(v) is not None)
    else:
        assert [written[key] for key in carried] == [None] * 4
    assert link.valid_document(written)


@pytest.mark.parametrize("case", FIXTURE["stateFiles"]["sizeCases"]["cases"], ids=lambda c: str(c["bytes"]))
def test_tc1964_size_cases(case):
    spec = FIXTURE["stateFiles"]["sizeCases"]
    live = next(c for c in FIXTURE["stateFiles"]["cases"] if c["name"] == "live")["document"]
    base = json.dumps(dict(live, pad=""))                       # ... "pad": ""}
    text = base[:-2] + spec["fill"] * (case["bytes"] - len(base)) + base[-2:]
    raw = text.encode("utf-8")
    assert len(raw) == case["bytes"]
    assert (link.prior_document(raw) is not None) is case["valid"]


def test_tc1964_the_missing_file_is_no_prior():
    assert FIXTURE["stateFiles"]["missingFile"]["valid"] is False
    assert link.prior_document(None) is None


# ── TC-2206: the panel's own presence, as the link computes it ───────────────

def _file_bytes(spec):
    if spec is None:
        return None
    return spec["raw"].encode("utf-8") if "raw" in spec else compact(spec["document"])


@pytest.mark.parametrize("case", FIXTURE["linkPresence"]["cases"], ids=lambda c: c["name"])
def test_tc2206_link_presence_through_the_pure_functions(case):
    now = FIXTURE["linkPresence"]["now"]
    gate, publication = case["gate"], case["publication"]
    gate_value = link.gate_on(_file_bytes(gate), gate is not None and gate["owner"] == "root")
    present = gate_value and link.publication_present(
        _file_bytes(publication), publication is not None and publication["owner"] == "wall-sensors",
        None if publication is None else now - publication["mtimeAgeMs"], now)
    assert present is case["present"]


@pytest.mark.parametrize("case", FIXTURE["linkPresence"]["cases"], ids=lambda c: c["name"])
def test_tc2206_link_presence_through_the_real_readers(tmp_path, case):
    """The files on disk, their mtime set with os.utime and the owners
    injected: the expected uid is the file's own for the right owner and
    another for a wrong one (a test cannot chown to root)."""
    now = FIXTURE["linkPresence"]["now"]
    gate_path, publication_path = tmp_path / "devpc-link.json", tmp_path / "presence.json"
    gate_uid = publication_uid = 4242
    if case["gate"] is not None:
        gate_path.write_bytes(_file_bytes(case["gate"]))
        actual = os.stat(str(gate_path)).st_uid
        gate_uid = actual if case["gate"]["owner"] == "root" else actual + 1
    if case["publication"] is not None:
        publication_path.write_bytes(_file_bytes(case["publication"]))
        mtime_ns = (now - case["publication"]["mtimeAgeMs"]) * 1000000
        os.utime(str(publication_path), ns=(mtime_ns, mtime_ns))
        actual = os.stat(str(publication_path)).st_uid
        publication_uid = actual if case["publication"]["owner"] == "wall-sensors" else actual + 1
    value, gate, word = link.link_presence(now, str(gate_path), gate_uid, str(publication_path), publication_uid)
    assert value is case["present"]
    assert gate[0] is link.gate_on(_file_bytes(case["gate"]), case["gate"] is not None
                                   and case["gate"]["owner"] == "root")
    # The publication is read only while the gate is on.
    assert (word is None) is (not gate[0])


def test_tc2206_the_readers_refuse_a_symlink_a_directory_and_a_fifo(tmp_path):
    target = tmp_path / "real.json"
    target.write_bytes(compact({"schemaVersion": 1, "sendPresence": True}))
    uid = os.stat(str(target)).st_uid
    assert link.link_presence(0, str(target), uid, str(tmp_path / "none"), uid)[1] == (True, None)
    directory = tmp_path / "dir.json"
    directory.mkdir()
    assert link.read_small_file(str(directory), 4096) is None
    assert link.read_small_file(str(tmp_path / "absent.json"), 4096) is None
    if os.name != "nt":
        alias = tmp_path / "alias.json"
        alias.symlink_to(target)
        assert link.read_small_file(str(alias), 4096) is None        # O_NOFOLLOW
        fifo = tmp_path / "fifo.json"
        os.mkfifo(str(fifo))
        started = time.monotonic()
        assert link.read_small_file(str(fifo), 4096) is None         # O_NONBLOCK: no hang
        assert time.monotonic() - started < 2


def test_tc2206_over_long_files_are_off_and_the_reader_reads_one_byte_past_the_limit(tmp_path):
    big = tmp_path / "big.json"
    text = json.dumps({"schemaVersion": 1, "sendPresence": True, "pad": ""})
    big.write_bytes((text[:-2] + "x" * (C["gateFileMaxBytes"] + 1 - len(text)) + text[-2:]).encode())
    reading = link.read_small_file(str(big), C["gateFileMaxBytes"])
    assert len(reading.raw) == C["gateFileMaxBytes"] + 1
    assert link.gate_reading(reading.raw, True) == (False, "over 4096 bytes")
    assert link.publication_reading(b"x" * (C["publicationMaxBytes"] + 1), True, 0, 0) == "invalid"


def test_tc2206_the_words_the_journal_uses():
    now = 10 ** 12
    good = compact({"schemaVersion": 1, "present": True, "observedAt": now, "ttlMs": 3000})
    assert link.publication_reading(None, True, now, now) == "missing"
    assert link.publication_reading(good, False, now, now) == "invalid"
    assert link.publication_reading(good, True, now - C["publicationMaxAgeMs"], now) == "stale"
    assert link.publication_reading(good, True, now, now) == "present"
    assert link.publication_reading(compact({"schemaVersion": 1, "present": False, "observedAt": None,
                                             "ttlMs": None}), True, now, now) == "absent"
    assert link.publication_reading(b"[1]", True, now, now) == "invalid"
    assert link.gate_reading(None, True) == (False, "no file")
    assert link.gate_reading(compact({"schemaVersion": 1, "sendPresence": True}), False) == (False, "wrong owner")
    assert link.gate_reading(b"{", True) == (False, "invalid")
    assert link.gate_reading(compact({"schemaVersion": 1, "sendPresence": False}), True) == \
        (False, "sendPresence false")


# ── TC-2207: what is sent, and when ──────────────────────────────────────────

def test_tc2207_panel_presence_schedule():
    sender = link.PresenceSender(C["panelPresenceHeartbeatMs"])
    for step in FIXTURE["panelPresenceSchedule"]["steps"]:
        assert canon(sender.evaluate(step["value"], step["t"])) == canon(step["send"]), step


# ── TC-1982: the journal helpers ─────────────────────────────────────────────

def test_tc1982_malformed_lines_are_reported_at_most_once_a_minute_with_the_count():
    log = link.MalformedLog(60.0)
    assert log.count(0.0) == "dropped 1 malformed line since the last report"
    assert log.count(10.0) is None and log.count(20.0) is None
    assert log.flush(59.9) is None
    assert log.flush(60.0) == "dropped 2 malformed lines since the last report"
    assert log.flush(200.0) is None
    assert log.count(200.0) == "dropped 1 malformed line since the last report"
    assert log.count(201.0) is None
    assert log.flush(202.0, force=True) == "dropped 1 malformed line since the last report"


def test_tc1982_presence_starts_after_a_ttl_of_silence_and_lapses_once():
    log = link.PresenceLog(45000, None, 1000)
    assert log.on_presence(1000, "input") == 'presence starting (why "input")'
    assert log.on_presence(16000, "input") is None
    assert log.tick(60999) is None
    assert log.tick(61000) == "presence lapsed (no presence line for 45 s)"
    assert log.tick(70000) is None
    assert log.on_presence(70000, None) == "presence starting (why null)"
    carried = link.PresenceLog(45000, 100000, 120000)       # a reconnect inside the ttl
    assert carried.on_presence(121000, "media") is None
    stale = link.PresenceLog(45000, 100000, 145000)         # exactly the ttl later
    assert stale.on_presence(145000, "media") == 'presence starting (why "media")'


def test_tc1982_received_lines_are_logged_escaped_and_bounded():
    hello = link.classify_line(b'{"v":2,"type":"hello","agent":"a\\nb","capabilities":["presence","wake"]}')
    assert link.describe(hello) == 'hello: agent "a\\nb", capabilities ["presence","wake"]'
    huge = link.classify_line(json.dumps({"v": 2, "type": "hello", "agent": "m" * 64,
                                          "capabilities": ["c" * 32] * 8}).encode())
    assert "\n" not in link.describe(huge) and len(link.describe(huge)) < 600
    for name in ("pong", "displayOn", "presenceInput"):
        assert link.describe(link.classify_line(json.dumps(FIXTURE["pcSends"][name]).encode())) is None


def test_tc1982_each_change_of_the_raw_display_is_logged_once():
    log = link.DisplayLog()
    states = ["on", "on", "dimmed", "dimmed", "on", "off", "off", "on"]
    assert [log.on_display(state) for state in states] == [
        "display on received", None, "display dimmed received", None, "display on received",
        "display off received", None, "display on received"]


def test_tc1982_the_gate_and_the_publication_are_logged_once_per_change():
    log = link.EvaluationLog()
    off = (False, "no file")
    assert log.observe(off, None) == ["presence gate off (no file)"]
    assert log.observe(off, None) == []
    assert log.observe((True, None), "present") == ["presence gate on", "local presence publication present"]
    assert log.observe((True, None), "present") == []
    assert log.observe((True, None), "stale") == ["local presence publication stale"]
    assert log.observe((False, "sendPresence false"), None) == ["presence gate off (sendPresence false)"]
    # Not read while the gate is off: logged again once it is read.
    assert log.observe((True, None), "stale") == ["presence gate on", "local presence publication stale"]


# ── TC-1967, TC-2209: the constants, the fixture and the image's text ────────

def firstboot_text():
    return (WALL / "wall-firstboot.sh").read_text(encoding="utf-8")


def marked_block(text, name):
    found = re.search(r"# BEGIN %s\n(.*?)# END %s\n" % (re.escape(name), re.escape(name)), text, re.S)
    assert found, "lost its %s block" % name
    return found.group(1)


def devpc_block():
    return marked_block(firstboot_text(), "devpc-link")


def test_tc1967_the_module_constants_are_the_contracts():
    same = {
        "account": link.ACCOUNT, "forcedCommand": link.FORCED_COMMAND,
        "authorizedKeysPrefix": link.AUTHORIZED_KEYS_PREFIX, "runDir": link.RUN_DIR,
        "stateFile": link.STATE_FILE, "lockFile": link.LOCK_FILE, "protocolVersion": link.PROTOCOL_VERSION,
        "maxLineBytes": link.MAX_LINE_BYTES, "presenceTtlMs": link.PRESENCE_TTL_MS,
        "whyMaxChars": link.WHY_MAX_CHARS, "agentMaxChars": link.AGENT_MAX_CHARS,
        "capabilityMaxChars": link.CAPABILITY_MAX_CHARS, "capabilitiesMax": link.CAPABILITIES_MAX,
        "stateFileMaxBytes": link.STATE_MAX_BYTES, "stateSchemaVersion": link.SCHEMA_VERSION,
        "leaseMaxMs": link.TTL_MAX_MS, "stateTmpfilesLine": link.TMPFILES_LINE,
    }
    for key, value in same.items():
        assert value == C[key], key
    assert list(link.STATE_KEYS) == C["stateFileKeys"]
    assert list(link.DISPLAY_STATES) == C["displayStates"]
    assert link.PING_INTERVAL_S * 1000 == C["pingIntervalMs"]
    assert link.SILENCE_TIMEOUT_S * 1000 == C["silenceTimeoutMs"]
    assert "%04o" % link.STATE_MODE == C["stateFileMode"]
    assert link.TMPFILES_LINE == "d {runDir} {runDirMode} {runDirOwner} {runDirGroup} -".format(**C)
    assert "^%s$" % link.CONNECTION_ID.pattern == C["connectionIdPattern"]
    assert C["authorizedKeysPath"] == C["accountHome"] + "/.ssh/authorized_keys"


def test_tc1967_firstboot_says_what_the_contract_says():
    block = devpc_block()
    # C5: exactly the line the release manifest generator reads.
    assert 'install -m 0755 "$PAYLOAD/wall-devpc-link.py" %s ||' % C["forcedCommand"] in block
    # C1: the one key line, the prefix then the knob.
    assert "printf '%s%%s\\n' \"$%s\"" % (C["authorizedKeysPrefix"], C["keySetting"]) in block
    assert "_devpc_keys=%s\n" % C["authorizedKeysPath"] in block
    assert ': "${%s:=}"' % C["keySetting"] in block
    # C2: the run directory's tmpfiles rule, as a whole line of the heredoc.
    rule = re.search(r"cat > /etc/tmpfiles.d/wall-devpc.conf <<'EOF'\n(.*?)\nEOF\n", block, re.S).group(1)
    assert link.TMPFILES_LINE in rule.splitlines()
    assert "= \"{runDirOwner}:{runDirGroup} {runDirMode}\" ]".format(**C) in block
    assert "runuser -u %s -- test -x %s" % (C["runDirGroup"], C["runDir"]) in block
    # C1: firstboot's bash regex is the fixture's pattern once `\ ` reads as a space.
    regex = re.search(r'=~ (\^ssh-ed25519\\ .*?\$) \]\]', block).group(1)
    assert regex.replace("\\ ", " ") == C["pubkeyPattern"]


def test_tc1967_the_block_sits_after_the_meeting_block_and_before_section_9():
    text = firstboot_text()
    assert text.index("# END meeting-recorder") < text.index("# BEGIN devpc-link\n") \
        < text.index("# END devpc-link\n") < text.index("# ── 9. done")


def installer_text():
    return (WALL / "install-wall-capabilities.sh").read_text(encoding="utf-8")


def sensor_unit_text():
    return (WALL / "wall-sensors.service").read_text(encoding="utf-8")


def test_tc2209_the_new_constants_are_the_contracts():
    same = {
        "gateFile": link.GATE_FILE, "gateSchemaVersion": link.GATE_SCHEMA_VERSION,
        "gateFileMaxBytes": link.GATE_MAX_BYTES, "publicationFile": link.PUBLICATION_FILE,
        "publicationDirOwner": link.PUBLICATION_ACCOUNT,
        "publicationSchemaVersion": link.PUBLICATION_SCHEMA_VERSION,
        "publicationMaxBytes": link.PUBLICATION_MAX_BYTES, "publicationMaxAgeMs": link.PUBLICATION_MAX_AGE_MS,
        "futureToleranceMs": link.FUTURE_TOLERANCE_MS,
        "panelPresenceHeartbeatMs": link.PANEL_PRESENCE_HEARTBEAT_MS,
        "lastLineWriteMs": link.LAST_LINE_WRITE_MS, "publicationTmpfilesLine": link.PUBLICATION_TMPFILES_LINE,
    }
    for key, value in same.items():
        assert value == C[key], key
    assert C["gateFileOwner"] == "root" and link.GATE_OWNER_UID == 0
    assert link.PUBLICATION_POLL_S * 1000 == C["publicationPollMs"]
    assert link.PUBLICATION_TMPFILES_LINE == "d {publicationDir} {publicationDirMode} {publicationDirOwner} " \
        "{publicationDirGroup} -".format(**C)
    assert C["publicationFile"] == C["publicationDir"] + "/presence.json"
    assert C["publicationDirGroup"] == C["account"] == C["gateFileGroup"]


def test_tc2209_firstboot_installer_and_unit_say_what_the_contract_says():
    text = firstboot_text()
    knobs = marked_block(text, "devpc-link-knobs")
    assert ': "${%s:=%s}"\n' % (C["followSetting"], C["followDefault"]) in knobs
    assert ': "${%s:=%s}"\n' % (C["gateSetting"], C["gateDefault"]) in knobs
    block = devpc_block()
    assert 'atomic_install "$_devpc_gate_tmp" %s %s %s %s' % (
        C["gateFile"], C["gateFileOwner"], C["gateFileGroup"], C["gateFileMode"]) in block
    assert "= \"{gateFileOwner}:{gateFileGroup} {mode}\" ]".format(mode=C["gateFileMode"].lstrip("0"), **C) in block
    assert "runuser -u %s -- test -r %s" % (C["account"], C["gateFile"]) in block
    assert "= \"{publicationDirOwner}:{publicationDirGroup} {publicationDirMode}\" ]".format(**C) in block
    assert "runuser -u %s -- test -x %s" % (C["account"], C["publicationDir"]) in block
    for value, expected in FIXTURE["knobs"]["gateFileBytes"].items():
        assert json.loads(expected) == {"schemaVersion": C["gateSchemaVersion"], "sendPresence": value == "true"}
    assert '"%s"' % C["publicationTmpfilesLine"] in installer_text()      # one printf argument: one line
    conf = "/etc/tmpfiles.d/wall-local-presence.conf"
    assert "systemd-tmpfiles --create %s" % conf in installer_text()
    assert "ExecStartPre=-+/usr/bin/systemd-tmpfiles --create %s\n" % conf in sensor_unit_text()
    assert re.search(r"^ReadWritePaths=.* -%s$" % re.escape(C["publicationDir"]), sensor_unit_text(), re.M)


# ── TC-1973..TC-1978, TC-2202, TC-2203: the firstboot block, executed ───────

KEY = "ssh-ed25519 " + "A" * 68 + " devpc-link"
OTHER_KEY = "ssh-ed25519 " + "A" * 67 + "B devpc-link"
GATE_RIGHT = "root:wall-devpc 640"
PUBLICATION_RIGHT = "wall-sensors:wall-devpc 2750"


def gate_path(tmp_path):
    """Where run_block puts the gate file: the block's one substitution for it."""
    return tmp_path / "etc-wall-panel" / "devpc-link.json"


def run_block(tmp_path, *, pubkey=KEY, stat_out="wall-devpc:wall-sensors 2750", reader_ok=True, exists=True,
              send_presence="false", gate_stat=GATE_RIGHT, gate_reader_ok=True, gate_fail=None,
              gate_rm_fails=False, gate_seed=None, publication_stat=PUBLICATION_RIGHT, publication_reader_ok=True):
    """Run firstboot's REAL devpc-link block under bash with every system
    command a recording stub. The gate file's path is moved into tmp_path
    (gate_path) and the file persists between runs, as on a panel; gate_seed
    puts an earlier run's bytes there first. stat answers per path (None = it
    fails); runuser succeeds or fails per path; atomic_install (defined at the
    top of firstboot, outside the block) records its arguments and copies the
    source onto its target only when it succeeds: a failing one changes nothing
    at the destination, as the real one does. gate_fail makes one step of the
    gate's write fail: mktemp, printf (its temporary cannot be created) or
    atomic_install; gate_rm_fails makes `rm` of the gate file fail (the file
    stays, as an immutable one would)."""
    calls = tmp_path / "calls"
    keys = tmp_path / "keys"
    conf = tmp_path / "tmpfiles"
    gate = gate_path(tmp_path)
    keys.mkdir(exist_ok=True)
    conf.mkdir(exist_ok=True)
    gate.parent.mkdir(exist_ok=True)
    if calls.exists():
        calls.unlink()
    if gate_seed is not None:
        gate.write_bytes(gate_seed)
    rec = 'printf "%s\\n" "{kind} $*" >> "' + calls.as_posix() + '"'
    text = devpc_block().replace("/etc/tmpfiles.d/wall-devpc.conf", (conf / "wall-devpc.conf").as_posix())
    text = text.replace(C["authorizedKeysPath"], (keys / "authorized_keys").as_posix())
    assert text.count(C["gateFile"]) >= 4, "the block no longer names the gate file where the rig expects"
    text = text.replace(C["gateFile"], gate.as_posix())

    def answer(value):
        return 'printf "%%s\\n" "%s"' % value if value is not None else "return 1"

    stat_stub = ('stat() { %s; case "$3" in %s) %s ;; %s) %s ;; *) %s ;; esac; }'
                 % (rec.format(kind="stat"), gate.as_posix(), answer(gate_stat), C["publicationDir"],
                    answer(publication_stat), answer(stat_out)))
    runuser_stub = ('runuser() { %s; case "$*" in *%s*) return %d ;; *%s*) return %d ;; *) return %d ;; esac; }'
                    % (rec.format(kind="runuser"), gate.as_posix(), 0 if gate_reader_ok else 1,
                       C["publicationDir"], 0 if publication_reader_ok else 1, 0 if reader_ok else 1))
    atomic_stub = ('atomic_install() { %s; %s; }'
                   % (rec.format(kind="atomic_install"),
                      "return 1" if gate_fail == "atomic_install" else 'cp "$1" "$2"'))
    # The gate's temporary lands in tmp_path, so its removal can be asserted;
    # for a failing printf it is named inside a directory that does not exist.
    gate_tmp = tmp_path / "no-such-dir" / "gate-tmp" if gate_fail == "printf" else tmp_path / "gate-tmp"
    if gate_fail == "mktemp":
        mktemp_stub = 'mktemp() { %s; return 1; }' % rec.format(kind="mktemp")
    elif gate_fail == "printf":
        mktemp_stub = 'mktemp() { %s; printf "%%s\\n" "%s"; }' % (rec.format(kind="mktemp"), gate_tmp.as_posix())
    else:
        assert gate_fail in (None, "atomic_install"), gate_fail
        mktemp_stub = 'mktemp() { %s; : > "%s"; printf "%%s\\n" "%s"; }' % (
            rec.format(kind="mktemp"), gate_tmp.as_posix(), gate_tmp.as_posix())
    rm_stub = ('rm() { case "$*" in *%s*) %s; return 1 ;; esac; command rm "$@"; }'
               % (gate.as_posix(), rec.format(kind="rm"))) if gate_rm_fails else ""
    script = "\n".join([
        "set -euo pipefail",
        'PAYLOAD="{}"'.format(WALL.as_posix()),
        ("WALL_DEVPC_LINK_PUBKEY='{}'".format(pubkey) if pubkey is not None else "unset WALL_DEVPC_LINK_PUBKEY"),
        "WALL_DEVPC_SEND_PRESENCE='{}'".format(send_presence),
        'log() { echo "[wall-firstboot] $*"; }',
        'warn() { echo "[wall-firstboot] WARNING: $*" >&2; }',
        'fail_step() { echo "[wall-firstboot] ERROR: $*" >&2; %s; }' % rec.format(kind="fail_step"),
        'install() { %s; return 0; }' % rec.format(kind="install"),
        'getent() { %s; return %d; }' % (rec.format(kind="getent"), 0 if exists else 2),
        'id() { %s; return %d; }' % (rec.format(kind="id"), 0 if exists else 1),
        'groupadd() { %s; }' % rec.format(kind="groupadd"),
        'useradd() { %s; }' % rec.format(kind="useradd"),
        'usermod() { %s; }' % rec.format(kind="usermod"),
        'chown() { %s; }' % rec.format(kind="chown"),
        'chmod() { %s; }' % rec.format(kind="chmod"),
        'systemd-tmpfiles() { %s; }' % rec.format(kind="systemd-tmpfiles"),
        stat_stub,
        runuser_stub,
        atomic_stub,
        mktemp_stub,
        rm_stub,
        'pkill() { %s; return 1; }' % rec.format(kind="pkill"),
        text,
        "echo BLOCK-DONE",
    ]) + "\n"
    done = subprocess.run([BASH, "-s"], input=script, capture_output=True, timeout=60,
                          text=True, encoding="utf-8", errors="replace")
    lines = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
    return done, lines, keys / "authorized_keys", conf / "wall-devpc.conf"


def _ok(done):
    assert done.returncode == 0 and "BLOCK-DONE" in done.stdout, done.stdout + done.stderr


def _failures(calls):
    return [c for c in calls if c.startswith("fail_step")]


@needs_bash
def test_tc1973_an_empty_key_removes_the_file_and_says_the_link_is_off(tmp_path):
    for pubkey in ("", None):
        (tmp_path / "keys").mkdir(exist_ok=True)
        (tmp_path / "keys" / "authorized_keys").write_text("old\n")
        done, calls, keys, _conf = run_block(tmp_path, pubkey=pubkey)
        _ok(done)
        assert not keys.exists()
        assert "WALL_DEVPC_LINK_PUBKEY is empty; the office PC link is off" in done.stdout
        assert _failures(calls) == []


@needs_bash
def test_tc1974_a_valid_key_writes_exactly_the_one_line(tmp_path):
    for pubkey in (KEY, OTHER_KEY, "ssh-ed25519 " + "A" * 68):
        done, calls, keys, _conf = run_block(tmp_path, pubkey=pubkey)
        _ok(done)
        assert keys.read_bytes() == (C["authorizedKeysPrefix"] + pubkey + "\n").encode()
        tmp = keys.as_posix() + ".tmp"
        assert "chown wall-devpc:wall-devpc " + tmp in calls
        assert "chmod 0600 " + tmp in calls
        assert not Path(tmp).exists()
        assert _failures(calls) == []


@needs_bash
@pytest.mark.parametrize("bad", ["ssh-rsa " + "A" * 68, "ssh-ed25519 short", KEY + " extra words",
                                 "ssh-ed25519 " + "A" * 68 + "===", 'ssh-ed25519 %s x"; rm -rf /' % ("A" * 68),
                                 "ssh-ed25519 " + "A" * 68 + " " + "c" * 65])
def test_tc1975_a_malformed_key_removes_the_file_and_fails_the_step(tmp_path, bad):
    (tmp_path / "keys").mkdir()
    (tmp_path / "keys" / "authorized_keys").write_text(C["authorizedKeysPrefix"] + KEY + "\n")
    done, calls, keys, _conf = run_block(tmp_path, pubkey=bad)
    _ok(done)
    assert not keys.exists()
    [failure] = _failures(calls)
    assert "SR-189: WALL_DEVPC_LINK_PUBKEY is not one ssh-ed25519 public key" in failure
    assert any(c.startswith("pkill") for c in calls)


@needs_bash
def test_tc1976_a_changed_or_removed_key_ends_the_sessions_an_unchanged_one_does_not(tmp_path):
    def ends_sessions(pubkey):
        done, calls, _keys, _conf = run_block(tmp_path, pubkey=pubkey)
        _ok(done)
        kills = [c for c in calls if c.startswith("pkill")]
        assert kills in ([], ["pkill -TERM -u wall-devpc"]), kills
        return bool(kills)

    assert ends_sessions(KEY) is True          # none before: the content changed
    assert ends_sessions(KEY) is False         # unchanged: an open link keeps running
    assert ends_sessions(OTHER_KEY) is True    # rotated
    assert ends_sessions(OTHER_KEY) is False
    assert ends_sessions("") is True           # withdrawn
    assert ends_sessions("") is False          # nothing left to withdraw
    assert ends_sessions(KEY) is True
    assert ends_sessions("not a key") is True  # malformed: removed


@needs_bash
def test_tc1977_the_account_the_directories_and_the_program(tmp_path):
    done, calls, _keys, conf = run_block(tmp_path, exists=False)
    _ok(done)
    p = WALL.as_posix()
    for expected in (
            "groupadd --system wall-sensors",
            "groupadd --system wall-devpc",
            "useradd --system --gid wall-devpc --home-dir /var/lib/wall-devpc --shell /bin/sh wall-devpc",
            "usermod -p * wall-devpc",
            "install -d -o wall-devpc -g wall-devpc -m 0700 /var/lib/wall-devpc",
            "install -d -o wall-devpc -g wall-devpc -m 0700 /var/lib/wall-devpc/.ssh",
            "install -m 0755 {}/wall-devpc-link.py {}".format(p, C["forcedCommand"]),
            "chmod 0644 " + conf.as_posix(),
            "systemd-tmpfiles --create " + conf.as_posix()):
        assert expected in calls, expected
    # No other group, no sudo: nothing adds wall-devpc to a group.
    assert not [c for c in calls if c.startswith(("usermod -a", "usermod -G", "gpasswd", "adduser"))]
    assert link.TMPFILES_LINE in conf.read_text(encoding="utf-8").splitlines()
    assert not [c for c in calls if c.startswith(("systemctl", "enable_unit"))]
    # An existing account and groups are left alone.
    done, calls, _keys, _conf = run_block(tmp_path, exists=True)
    _ok(done)
    assert not [c for c in calls if c.startswith(("groupadd", "useradd"))]
    assert "usermod -p * wall-devpc" in calls


@needs_bash
@pytest.mark.parametrize("stat_out,reader_ok,problem", [
    ("wall-devpc:wall-sensors 2750", True, None),
    ("wall-devpc:wall-devpc 2750", True, "/run/wall-devpc is 'wall-devpc:wall-devpc 2750'"),
    ("wall-devpc:wall-sensors 750", True, "not wall-devpc:wall-sensors 2750"),
    ("root:root 755", True, "not wall-devpc:wall-sensors 2750"),
    (None, True, "/run/wall-devpc is 'missing'"),
    ("wall-devpc:wall-sensors 2750", False, "cannot enter /run/wall-devpc"),
])
def test_tc1978_the_run_directory_is_checked_by_stat_and_as_the_reader(tmp_path, stat_out, reader_ok, problem):
    done, calls, keys, _conf = run_block(tmp_path, stat_out=stat_out, reader_ok=reader_ok)
    _ok(done)
    assert "runuser -u wall-sensors -- test -x /run/wall-devpc" in calls
    assert "stat -c %U:%G %a /run/wall-devpc" in calls
    failures = _failures(calls)
    if problem is None:
        assert failures == []
    else:
        [failure] = failures
        assert failure.startswith("fail_step SR-189: ") and problem in failure
    assert keys.read_text() == C["authorizedKeysPrefix"] + KEY + "\n"   # the key step still runs


@needs_bash
@pytest.mark.parametrize("pubkey", [KEY, "", None], ids=["a key", "empty", "unset"])
@pytest.mark.parametrize("send", ["false", "true"])
def test_tc2202_the_gate_file_is_written_on_every_run_whatever_the_key(tmp_path, pubkey, send):
    other = "true" if send == "false" else "false"
    gate = gate_path(tmp_path)
    done, calls, _keys, _conf = run_block(tmp_path, pubkey=pubkey, send_presence=send,
                                          gate_seed=FIXTURE["knobs"]["gateFileBytes"][other].encode("ascii"))
    _ok(done)
    # An earlier run's gate (the other value) is replaced by exactly this run's bytes.
    assert gate.read_bytes() == FIXTURE["knobs"]["gateFileBytes"][send].encode("ascii")
    [call] = [c for c in calls if c.startswith("atomic_install ")]
    source, target, owner, group, mode = call.split()[1:]
    # The target is C["gateFile"] in the block (TC-2209), moved into tmp_path here.
    assert (target, owner, group, mode) == (gate.as_posix(), C["gateFileOwner"], C["gateFileGroup"],
                                            C["gateFileMode"])
    assert source == (tmp_path / "gate-tmp").as_posix()           # mktemp's file, handed over
    assert not Path(source).exists()                               # and removed afterwards
    assert "stat -c %U:%G %a " + gate.as_posix() in calls
    assert "runuser -u wall-devpc -- test -r " + gate.as_posix() in calls
    # After the group exists: the account part of the block runs first.
    group_made = max(i for i, c in enumerate(calls) if c.startswith(("getent group wall-devpc", "groupadd")))
    assert group_made < calls.index(call)
    assert _failures(calls) == []
    said = [line for line in done.stdout.splitlines() if "SR-193: WALL_DEVPC_SEND_PRESENCE=%s" % send in line]
    assert len(said) == 1, done.stdout
    assert ("sends the PC this panel's own presence" if send == "true" else "always sends present: false") \
        in said[0]


@needs_bash
@pytest.mark.parametrize("kwargs,problem", [
    ({"gate_stat": "root:root 640"}, "is 'root:root 640', not root:wall-devpc 640"),
    ({"gate_stat": "root:wall-devpc 644"}, "not root:wall-devpc 640"),
    ({"gate_stat": "wall-devpc:wall-devpc 640"}, "not root:wall-devpc 640"),
    ({"gate_stat": None}, "is 'missing'"),
    ({"gate_reader_ok": False}, "the wall-devpc account cannot read <gate>"),
    ({"gate_fail": "atomic_install"}, "could not write <gate>"),
])
def test_tc2202_a_wrong_gate_file_fails_the_step(tmp_path, kwargs, problem):
    done, calls, keys, _conf = run_block(tmp_path, **kwargs)
    _ok(done)
    problem = problem.replace("<gate>", gate_path(tmp_path).as_posix())
    failures = _failures(calls)
    assert failures and all(f.startswith("fail_step SR-193: ") for f in failures), failures
    assert any(problem in f for f in failures), failures
    assert keys.read_text() == C["authorizedKeysPrefix"] + KEY + "\n"   # the rest of the block still runs


OPEN_GATE = FIXTURE["knobs"]["gateFileBytes"]["true"].encode("ascii")


@needs_bash
@pytest.mark.parametrize("fail", ["mktemp", "printf", "atomic_install"])
@pytest.mark.parametrize("send", ["false", "true", "yes"])
def test_tc2202_a_failed_write_closes_the_gate_an_earlier_run_opened(tmp_path, send, fail):
    """Review fix round 1: an earlier run left sendPresence true; this run's
    write fails at any step. The old file must go (a missing gate is closed),
    the step fails, and nothing reports a file this run did not write."""
    gate = gate_path(tmp_path)
    done, calls, keys, _conf = run_block(tmp_path, send_presence=send, gate_fail=fail, gate_seed=OPEN_GATE)
    _ok(done)
    assert not gate.exists()
    [failure] = _failures(calls)
    assert failure.startswith("fail_step SR-193: could not write " + gate.as_posix()), failure
    rendered = "true" if send == "true" else "false"
    said = [line for line in done.stdout.splitlines() if "SR-193: WALL_DEVPC_SEND_PRESENCE=" in line]
    assert said == ["[wall-firstboot] SR-193: WALL_DEVPC_SEND_PRESENCE=%s: the presence gate is off "
                    "(gate file could not be written; removed)" % rendered], done.stdout
    # The checks describe only a file this run wrote: none ran, none claimed success.
    assert not [c for c in calls if c.startswith(("stat ", "runuser ")) and gate.as_posix() in c], calls
    assert "%s is root:wall-devpc 640" % gate.as_posix() not in done.stdout
    assert "can read %s" % gate.as_posix() not in done.stdout
    assert "COULD NOT BE CLOSED" not in done.stderr
    assert keys.read_text() == C["authorizedKeysPrefix"] + KEY + "\n"   # the rest of the block still runs


@needs_bash
def test_tc2202_a_gate_that_cannot_be_removed_either_is_said_loudly_and_fails_the_step(tmp_path):
    gate = gate_path(tmp_path)
    done, calls, keys, _conf = run_block(tmp_path, send_presence="false", gate_fail="atomic_install",
                                          gate_seed=OPEN_GATE, gate_rm_fails=True)
    _ok(done)
    assert gate.read_bytes() == OPEN_GATE                          # the rig's rm refused, as an immutable file would
    assert "rm -f " + gate.as_posix() in calls
    loud = [line for line in done.stderr.splitlines() if "THE PRESENCE GATE COULD NOT BE CLOSED" in line]
    assert len(loud) == 1 and gate.as_posix() in loud[0], done.stderr
    failures = _failures(calls)
    assert len(failures) == 2 and all(f.startswith("fail_step SR-193: ") for f in failures), failures
    assert "could not write " + gate.as_posix() in failures[0]
    assert "the presence gate could not be closed" in failures[1]
    assert "(gate file could not be written; removed)" not in done.stdout
    assert not [c for c in calls if c.startswith(("stat ", "runuser ")) and gate.as_posix() in c], calls
    assert keys.read_text() == C["authorizedKeysPrefix"] + KEY + "\n"


@needs_bash
@pytest.mark.parametrize("kwargs,problem", [
    ({"publication_stat": "wall-sensors:wall-sensors 2750"},
     "/run/wall-local-presence is 'wall-sensors:wall-sensors 2750', not wall-sensors:wall-devpc 2750"),
    ({"publication_stat": "wall-sensors:wall-devpc 750"}, "not wall-sensors:wall-devpc 2750"),
    ({"publication_stat": "root:root 755"}, "not wall-sensors:wall-devpc 2750"),
    ({"publication_stat": None}, "/run/wall-local-presence is 'missing'"),
    ({"publication_reader_ok": False}, "the wall-devpc account cannot enter /run/wall-local-presence"),
])
def test_tc2203_the_publication_directory_is_checked_by_stat_and_as_the_reader(tmp_path, kwargs, problem):
    done, calls, keys, _conf = run_block(tmp_path, **kwargs)
    _ok(done)
    assert "stat -c %U:%G %a " + C["publicationDir"] in calls
    assert "runuser -u wall-devpc -- test -x " + C["publicationDir"] in calls
    [failure] = _failures(calls)
    assert failure.startswith("fail_step SR-195: ") and problem in failure, failure
    assert keys.read_text() == C["authorizedKeysPrefix"] + KEY + "\n"


@needs_bash
def test_tc2203_the_publication_directory_passes_when_right(tmp_path):
    done, calls, _keys, _conf = run_block(tmp_path)
    _ok(done)
    assert "SR-195: /run/wall-local-presence is wall-sensors:wall-devpc 2750" in done.stdout
    assert _failures(calls) == []


# ── TC-2200, TC-2201: the two settings, validated once and rendered ─────────

def run_knobs(tmp_path, env, kiosk=False):
    """The REAL devpc-link-knobs block (and, with kiosk, the real kiosk.env
    rendering after it) under bash, fail_step recording; the environment is
    what load_env_file left (a key absent = unset)."""
    text = firstboot_text()
    parts = ['set -euo pipefail', 'PROVISION_FAILED=0',
             'fail_step() { PROVISION_FAILED=1; echo "FAIL: $*" >&2; }',
             'log() { echo "[wall-firstboot] $*"; }',
             marked_block(text, "devpc-link-knobs")]
    kiosk_file = tmp_path / "kiosk.env"
    if kiosk:
        start = text.index("KIOSK_ENV=/etc/wall-panel/kiosk.env")
        end = text.index('} > "$KIOSK_ENV"', start) + len('} > "$KIOSK_ENV"')
        parts += ['ENV_FILE=/etc/wall-panel/wall.env', 'WALL_DRM_LEGACY_KMS=true',
                  'WALL_HOST_CONFIG=/etc/wall-panel/host.json', 'NIGHT_SLEEP=observe', 'SLEEP_START=22:00',
                  'SLEEP_END=06:55', 'WALL_NIGHT_ABSENCE_MIN=60',
                  text[start:end].replace("/etc/wall-panel/kiosk.env", kiosk_file.as_posix())]
    parts.append('echo "$WALL_DEVPC_FOLLOW_DISPLAY $WALL_DEVPC_SEND_PRESENCE $PROVISION_FAILED"')
    clean = {key: value for key, value in os.environ.items()
             if key not in (C["followSetting"], C["gateSetting"])}
    done = subprocess.run([BASH, "-s"], input="\n".join(parts) + "\n", capture_output=True, timeout=60,
                          text=True, encoding="utf-8", errors="replace", env=dict(clean, **env))
    assert done.returncode == 0, done.stderr
    return done.stdout.strip().splitlines()[-1].split(), done.stderr, kiosk_file


@needs_bash
@pytest.mark.parametrize("vector", FIXTURE["knobs"]["firstboot"],
                         ids=lambda v: "%s=%s" % (v["setting"], v["value"]))
def test_tc2200_each_firstboot_vector(tmp_path, vector):
    env = {} if vector["value"] is None else {vector["setting"]: vector["value"]}
    (follow, send, failed), err, _ = run_knobs(tmp_path, env)
    rendered = {C["followSetting"]: follow, C["gateSetting"]: send}
    assert rendered[vector["setting"]] == vector["rendered"]
    other = C["gateSetting"] if vector["setting"] == C["followSetting"] else C["followSetting"]
    assert rendered[other] == {C["followSetting"]: C["followDefault"], C["gateSetting"]: C["gateDefault"]}[other]
    assert (failed == "1") is vector["fails"]
    failures = [line for line in err.splitlines() if line.startswith("FAIL: ")]
    if vector["fails"]:
        [failure] = failures
        prefix = "SR-194: " if vector["setting"] == C["followSetting"] else "SR-193: "
        assert failure.startswith("FAIL: " + prefix), failure
        assert vector["setting"] in failure and "'%s'" % vector["value"] in failure
    else:
        assert failures == []


def test_tc2200_the_block_follows_the_night_sleep_knobs_and_holds_exactly_the_defaults():
    text = firstboot_text()
    assert "# END night-sleep-knobs\n# BEGIN devpc-link-knobs\n" in text
    knobs = marked_block(text, "devpc-link-knobs")
    defaults = [line for line in knobs.splitlines() if line.startswith(': "${')]
    assert defaults == [': "${WALL_DEVPC_FOLLOW_DISPLAY:=true}"', ': "${WALL_DEVPC_SEND_PRESENCE:=false}"']
    # Validated before anything reads them: kiosk.env and the devpc-link block.
    assert text.index("# END devpc-link-knobs") < text.index("KIOSK_ENV=/etc/wall-panel/kiosk.env") \
        < text.index("# BEGIN devpc-link\n")


@needs_bash
@pytest.mark.parametrize("value,rendered", [(None, "true"), ("true", "true"), ("false", "false"),
                                            ("yes", "false")])
def test_tc2201_kiosk_env_carries_the_validated_follow_setting_after_the_night_minutes(tmp_path, value, rendered):
    env = {} if value is None else {C["followSetting"]: value}
    _, _, kiosk = run_knobs(tmp_path, env, kiosk=True)
    raw = kiosk.read_bytes()
    lines = raw.decode("utf-8").split("\n")
    night = [i for i, line in enumerate(lines) if line.startswith("WALL_NIGHT_ABSENCE_MIN=")]
    assert len(night) == 1
    assert lines[night[0] + 1] == FIXTURE["knobs"]["kioskEnvLine"][rendered]
    assert (FIXTURE["knobs"]["kioskEnvLine"][rendered] + "\n").encode() in raw
    assert sum(line.startswith(C["followSetting"] + "=") for line in lines) == 1
    # The gate goes to the link program by its own file, never to the shell.
    assert C["gateSetting"] not in raw.decode("utf-8")


# ── TC-2204, TC-2205: the publication's directory, before the sensor unit ───

def installer_block():
    return marked_block(installer_text(), "wall-local-presence")


def test_tc2204_the_group_and_the_rule_come_before_the_unit_is_installed_and_started():
    text = installer_text()
    conf = "/etc/tmpfiles.d/wall-local-presence.conf"
    order = [
        "id wall-sensors >/dev/null 2>&1 || useradd --system --gid wall-sensors",
        "getent group wall-devpc >/dev/null || groupadd --system wall-devpc",
        C["publicationTmpfilesLine"],
        "chmod 0644 " + conf,
        "systemd-tmpfiles --create " + conf,
        'install -m 0644 "$(dirname "$0")/wall-sensors.service" /etc/systemd/system/wall-sensors.service',
        "systemctl enable --now wall-sensors.service",
    ]
    positions = [text.index(needle) for needle in order]
    assert positions == sorted(positions), list(zip(order, positions))
    block = installer_block()
    assert "SR-195" in block and "GENERATED" in block
    # The rule is the one line of C2 and nothing else that is not a comment.
    written = re.findall(r'"(d [^"]*)"', block)
    assert written == [C["publicationTmpfilesLine"]]
    # Never a group membership: wall-sensors and wall-devpc stay apart.
    assert "usermod" not in block and "gpasswd" not in block


def run_installer_block(tmp_path, fail=None):
    """The installer's REAL block under `set -euo pipefail` with the system
    commands stubbed; `fail` names the one that fails."""
    conf_dir = tmp_path / "tmpfiles.d"
    conf_dir.mkdir()
    calls = tmp_path / "calls"
    rec = 'printf "%s\\n" "{kind} $*" >> "' + calls.as_posix() + '"'

    def stub(kind, status=0):
        return '%s() { %s; return %d; }' % (kind, rec.format(kind=kind), 1 if fail == kind else status)

    block = installer_block().replace("/etc/tmpfiles.d/", conf_dir.as_posix() + "/")
    script = "\n".join(["set -euo pipefail", stub("getent", 2), stub("groupadd"), stub("chmod"),
                        stub("systemd-tmpfiles"), block, "echo AFTER-BLOCK"]) + "\n"
    done = subprocess.run([BASH, "-s"], input=script, capture_output=True, timeout=60,
                          text=True, encoding="utf-8", errors="replace")
    lines = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
    return done, lines, conf_dir / "wall-local-presence.conf"


@needs_bash
def test_tc2204_the_installer_block_writes_exactly_the_rule_and_applies_it(tmp_path):
    done, calls, conf = run_installer_block(tmp_path)
    assert done.returncode == 0 and "AFTER-BLOCK" in done.stdout, done.stderr
    assert done.stderr == ""
    lines = conf.read_text(encoding="utf-8").splitlines()
    assert [line for line in lines if not line.startswith("#")] == [C["publicationTmpfilesLine"]]
    assert lines[0].startswith("# GENERATED") and "SR-195" in lines[0]
    assert calls == ["getent group wall-devpc", "groupadd --system wall-devpc",
                     "chmod 0644 " + conf.as_posix(), "systemd-tmpfiles --create " + conf.as_posix()]


@needs_bash
@pytest.mark.parametrize("failing", ["groupadd", "chmod", "systemd-tmpfiles"])
def test_tc2204_a_failure_is_one_warning_and_the_installer_goes_on(tmp_path, failing):
    done, _calls, _conf = run_installer_block(tmp_path, fail=failing)
    assert done.returncode == 0 and "AFTER-BLOCK" in done.stdout, done.stderr
    warnings = done.stderr.strip().splitlines()
    assert len(warnings) == 1 and "WARNING" in warnings[0] and "SR-195" in warnings[0], done.stderr


def test_tc2205_the_sensor_unit_creates_and_binds_the_directory_optionally():
    unit = sensor_unit_text()
    pre = [line for line in unit.splitlines() if line.startswith("ExecStartPre=")]
    assert pre == ["ExecStartPre=-+/usr/bin/systemd-tmpfiles --create /etc/tmpfiles.d/wall-local-presence.conf"]
    [paths] = [line for line in unit.splitlines() if line.startswith("ReadWritePaths=")]
    assert paths.split("=", 1)[1].split() == ["/var/lib/wall-sensors", "/run/wall-sensors",
                                              "-/run/wall-local-presence"]
    # The why is written beside them: the Sleep B v5 trap, and why `-` here.
    comment = unit[:unit.index("ExecStartPre=")]
    assert "Sleep B" in comment and "wall-local-presence" in comment
    # Unchanged around them.
    assert "User=wall-sensors" in unit and "UMask=0077" in unit and "ProtectSystem=strict" in unit


# ── TC-1983, TC-2212: the knobs, line endings, the git mode ──────────────────

def env_template():
    return (WALL / "wall.env.example").read_text(encoding="utf-8")


def comment_above(env, key):
    return env[:env.index("\n%s=" % key) + 1].rsplit("\n\n", 1)[-1]


def test_tc1983_the_key_knob_is_declared_empty_and_documented():
    env = env_template()
    assert re.search(r"^WALL_DEVPC_LINK_PUBKEY=$", env, re.M)
    block = env[:env.index("WALL_DEVPC_LINK_PUBKEY=")].rsplit("\n\n", 1)[-1]
    assert "QUOTING RULE" in block and "devpc-link" in block and "Empty" in block


def test_tc1983_the_program_is_lf_python3_executable_in_git_and_reads_no_display_device():
    source = (WALL / "wall-devpc-link.py").read_bytes()
    assert b"\r" not in source
    assert source.startswith(b"#!/usr/bin/env python3\n")
    assert b"class/backlight" not in source and b"BACKLIGHT" not in source
    assert b"\r" not in FIXTURE_PATH.read_bytes()
    listed = run_git(["git", "-C", str(WALL), "ls-files", "-s", "wall-devpc-link.py"], check=False)
    if listed.returncode != 0 and "not a git repository" in listed.stderr:
        # A Windows worktree's .git names a Windows path, which git under WSL
        # cannot follow. The Windows run of this file asserts the mode.
        pytest.skip("git cannot read this worktree from here: " + listed.stderr.strip())
    assert listed.stdout.startswith("100755"), listed.stdout + listed.stderr


def test_tc2212_the_two_settings_are_declared_after_the_key_with_their_defaults():
    env = env_template()
    lines = env.splitlines()
    key = lines.index("WALL_DEVPC_LINK_PUBKEY=")
    follow = lines.index("%s=%s" % (C["followSetting"], C["followDefault"]))
    gate = lines.index("%s=%s" % (C["gateSetting"], C["gateDefault"]))
    assert key < follow < gate
    follow_text = comment_above(env, C["followSetting"])
    gate_text = comment_above(env, C["gateSetting"])
    for text in (follow_text, gate_text):
        assert "config.wall.psd1" in text and "default" in text.lower()
    assert "follow" in follow_text.lower()
    assert "acceptance test" in gate_text and "coordinator" in gate_text and "present: false" in gate_text


# ── TC-1969..TC-1972, TC-2210, TC-2211: the I/O shell, as a process ─────────

WRAPPER = '''import importlib.machinery, importlib.util, sys
loader = importlib.machinery.SourceFileLoader("wall_devpc_link_under_test", {source!r})
spec = importlib.util.spec_from_loader(loader.name, loader)
module = importlib.util.module_from_spec(spec)
loader.exec_module(module)
for key, value in {patches!r}.items():
    setattr(module, key, value)


def journal(message, warning=False):
    with open({log!r}, "a", encoding="utf-8") as handle:
        handle.write(message + "\\n")


module.journal = journal
module.open_journal = lambda: None
sys.exit(module.main())
'''


class LinkProcess:
    """One wall-devpc-link run as the test user against temp paths."""

    def __init__(self, base: Path, name: str, environ=None, stdout=None, **patches):
        """stdout: a file descriptor to hand the program instead of a pipe this
        object reads (the unread-pipe tests); read_message is then unusable."""
        import pwd

        self.base, self.name = base, name
        self.run_dir = base / "run"
        self.run_dir.mkdir(exist_ok=True)
        self.log_file = base / ("%s.log" % name)
        user = pwd.getpwuid(os.geteuid()).pw_name
        settings = {
            "ACCOUNT": user,
            "STATE_FILE": str(self.run_dir / "state.json"),
            "LOCK_FILE": str(self.run_dir / "link.lock"),
            "GATE_FILE": str(base / "devpc-link.json"), "GATE_OWNER_UID": os.geteuid(),
            "PUBLICATION_FILE": str(base / "presence.json"), "PUBLICATION_ACCOUNT": user,
            "PUBLICATION_POLL_S": 0.1, "SELECT_TIMEOUT_S": 0.05, "PING_INTERVAL_S": 30.0,
            "SILENCE_TIMEOUT_S": 30.0, "REPLACE_WAIT_S": 2.0, "KILL_WAIT_S": 1.0,
        }
        settings.update(patches)
        # The basename is the program's own, so a second instance's /proc check
        # recognises this one as a wall-devpc-link to replace.
        bin_dir = base / ("bin-" + name)
        bin_dir.mkdir()
        wrapper = bin_dir / "wall-devpc-link"
        wrapper.write_text(WRAPPER.format(source=str(WALL / "wall-devpc-link.py"), patches=settings,
                                          log=str(self.log_file)), encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k != "SSH_ORIGINAL_COMMAND"}
        env.update(environ or {})
        self.proc = subprocess.Popen([sys.executable, str(wrapper)], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE if stdout is None else stdout,
                                     stderr=subprocess.PIPE, env=env,
                                     preexec_fn=lambda: os.umask(0o077))
        self._pending = b""

    @property
    def state_file(self):
        return self.run_dir / "state.json"

    def send(self, text: str):
        self.proc.stdin.write(text.encode("utf-8") + b"\n")
        self.proc.stdin.flush()

    def read_message(self, timeout=5.0, kind=None):
        """The next line from the program (of type `kind`, skipping others)."""
        import select

        deadline = time.monotonic() + timeout
        while True:
            while b"\n" in self._pending:
                line, self._pending = self._pending.split(b"\n", 1)
                message = json.loads(line.decode("utf-8"))
                if kind is None or message.get("type") == kind:
                    return message
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError("no %s line within %s s" % (kind or "", timeout))
            ready = select.select([self.proc.stdout], [], [], remaining)[0]
            if ready:
                chunk = os.read(self.proc.stdout.fileno(), 4096)
                if not chunk:
                    raise AssertionError("the program closed stdout: " + self.log())
                self._pending += chunk

    def state(self):
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def wait_state(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        document = None
        while time.monotonic() < deadline:
            try:
                document = self.state()
            except (OSError, ValueError):
                document = None
            if document is not None and predicate(document):
                return document
            time.sleep(0.02)
        raise AssertionError("state never matched; last %r; log %s" % (document, self.log()))

    def wait_log(self, needle, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if needle in self.log():
                return
            time.sleep(0.02)
        raise AssertionError("%r not logged; log: %s" % (needle, self.log()))

    def log(self):
        return self.log_file.read_text(encoding="utf-8") if self.log_file.exists() else ""

    def finish(self, timeout=5.0):
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        return self.proc.wait(timeout)

    def kill(self):
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(5)


def epoch_ms():
    return time.time_ns() // 1000000


@pytest.fixture
def rig(tmp_path):
    started = []

    def start(name="a", **kwargs):
        process = LinkProcess(tmp_path, name, **kwargs)
        started.append(process)
        return process

    def gate(send=True):
        (tmp_path / "devpc-link.json").write_bytes(FIXTURE["knobs"]["gateFileBytes"]["true" if send else "false"]
                                                   .encode("ascii"))

    def publication(present=True, age_ms=0):
        now = epoch_ms()
        document = ({"schemaVersion": 1, "present": True, "observedAt": now, "ttlMs": 120000} if present
                    else {"schemaVersion": 1, "present": False, "observedAt": None, "ttlMs": None})
        path = tmp_path / "presence.json"
        path.write_bytes(compact(document))
        mtime_ns = (now - age_ms) * 1000000
        os.utime(str(path), ns=(mtime_ns, mtime_ns))

    start.base = tmp_path
    start.gate = gate
    start.publication = publication
    yield start
    for process in started:
        process.kill()


PRESENT = {"v": 2, "type": "panelPresence", "present": True}
ABSENT = {"v": 2, "type": "panelPresence", "present": False}


@linux_only
def test_tc2210_with_no_gate_file_the_first_line_is_panel_presence_false(rig):
    rig.publication(present=True)                     # a positive the closed gate never lets through
    # The ping is due long before the second evaluation: only an evaluation at
    # connect, before anything else is queued, puts panelPresence first.
    link_process = rig(PING_INTERVAL_S=0.2, PUBLICATION_POLL_S=1.0)
    assert link_process.read_message() == ABSENT      # the connection's first line
    assert link_process.read_message() == {"v": 2, "type": "ping"}
    assert link_process.finish() == 0
    log = link_process.log()
    assert "presence gate off (no file)" in log and "panelPresence false sent" in log
    assert "local presence publication" not in log    # never read while the gate is off


@linux_only
def test_tc2210_the_gate_on_and_a_fresh_positive_send_true_at_connect(rig):
    rig.gate(True)
    rig.publication(present=True)
    link_process = rig()
    assert link_process.read_message() == PRESENT
    assert link_process.finish() == 0
    log = link_process.log()
    assert "presence gate on" in log and "local presence publication present" in log
    assert "panelPresence true sent" in log


@linux_only
def test_tc2210_false_within_one_evaluation_when_the_publication_goes_stale_or_the_gate_goes(rig):
    rig.gate(True)
    rig.publication(present=True)
    link_process = rig(PUBLICATION_POLL_S=0.2)
    assert link_process.read_message() == PRESENT
    rig.publication(present=True, age_ms=C["publicationMaxAgeMs"] + 1000)    # a stalled sensor service
    started = time.monotonic()
    assert link_process.read_message(kind="panelPresence", timeout=2) == ABSENT
    assert time.monotonic() - started < 0.2 + 0.4
    link_process.wait_log("local presence publication stale")
    rig.publication(present=True)
    assert link_process.read_message(kind="panelPresence", timeout=2) == PRESENT
    os.unlink(str(rig.base / "devpc-link.json"))
    started = time.monotonic()
    assert link_process.read_message(kind="panelPresence", timeout=2) == ABSENT
    assert time.monotonic() - started < 0.2 + 0.4
    rig.gate(False)                                   # sendPresence false: still off
    time.sleep(0.5)
    rig.gate(True)
    assert link_process.read_message(kind="panelPresence", timeout=2) == PRESENT
    assert link_process.finish() == 0
    log = link_process.log()
    assert "presence gate off (no file)" in log and "presence gate off (sendPresence false)" in log
    assert log.count("panelPresence true sent") == 3 and log.count("panelPresence false sent") == 2


@linux_only
def test_tc2210_true_is_repeated_on_the_heartbeat_and_only_changes_are_journalled(rig):
    rig.gate(True)
    rig.publication(present=True)
    link_process = rig(PANEL_PRESENCE_HEARTBEAT_MS=400, PUBLICATION_POLL_S=0.05)
    assert link_process.read_message() == PRESENT
    first = time.monotonic()
    assert link_process.read_message(kind="panelPresence", timeout=2) == PRESENT
    second = time.monotonic()
    assert link_process.read_message(kind="panelPresence", timeout=2) == PRESENT
    third = time.monotonic()
    assert 0.3 <= second - first <= 1.0 and 0.3 <= third - second <= 1.0
    assert link_process.finish() == 0
    assert link_process.log().count("panelPresence true sent") == 1


@linux_only
def test_tc2210_false_is_never_repeated(rig):
    link_process = rig(PANEL_PRESENCE_HEARTBEAT_MS=100, PING_INTERVAL_S=1.0, PUBLICATION_POLL_S=0.05)
    assert link_process.read_message() == ABSENT
    assert link_process.read_message() == {"v": 2, "type": "ping"}   # nothing else came in between
    assert link_process.finish() == 0


@linux_only
def test_tc1969_the_state_file_through_presence_display_malformed_and_eof(rig):
    first = rig("first")
    connect = first.wait_state(lambda d: d["linkUp"] is True)
    assert HEX32.match(connect["connectionId"])
    assert {k: v for k, v in connect.items() if k != "connectionId"} == {
        "schemaVersion": 2, "presentAt": None, "ttlMs": 45000, "lightsState": None, "lightsChangedAt": None,
        "linkUp": True, "displayConnectionId": None, "lastLineAt": None}
    before = epoch_ms()
    first.send(json.dumps(FIXTURE["pcSends"]["hello"]))
    first.send(json.dumps(FIXTURE["pcSends"]["presenceInput"]))
    present = first.wait_state(lambda d: d["presentAt"] is not None)["presentAt"]
    assert before <= present <= epoch_ms()
    first.send(json.dumps(FIXTURE["pcSends"]["displayOn"]))
    shown = first.wait_state(lambda d: d["lightsState"] == "on")
    assert shown["displayConnectionId"] == shown["connectionId"] == connect["connectionId"]
    assert before <= shown["lightsChangedAt"] <= epoch_ms() and shown["lastLineAt"] == shown["lightsChangedAt"]
    first.send(json.dumps(FIXTURE["pcSends"]["displayDimmed"]))   # stored as on: no change of lightsState
    first.send("not json")
    first.send(json.dumps(FIXTURE["pcSends"]["pong"]))
    first.wait_log("dropped 1 malformed line since the last report")
    first.wait_log("display dimmed received")
    first.send(json.dumps(FIXTURE["pcSends"]["displayOff"]))
    dark = first.wait_state(lambda d: d["lightsState"] == "off")
    assert dark["lightsChangedAt"] > shown["lightsChangedAt"] and dark["presentAt"] == present
    assert first.finish() == 0
    final = first.state()
    assert final["linkUp"] is False and final["presentAt"] == present and final["lightsState"] == "off"
    assert final["lastLineAt"] == dark["lastLineAt"]
    log = first.log()
    assert 'hello: agent "EntertainmentPC.DevPcLink/2.0.0", capabilities ["presence","display-state","wake"]' in log
    assert 'presence starting (why "input")' in log
    assert log.index("display on received") < log.index("display dimmed received") < log.index("display off received")
    assert "disconnect: end of input" in log
    # The next connection carries the readings forward, but under its own id:
    # the old display state is not current until this connection's display.
    second = rig("second")
    carried = second.wait_state(lambda d: d["linkUp"] is True)
    assert (carried["presentAt"], carried["lightsState"], carried["lightsChangedAt"]) == \
        (present, "off", dark["lightsChangedAt"])
    assert carried["displayConnectionId"] == connect["connectionId"] != carried["connectionId"]
    assert HEX32.match(carried["connectionId"]) and carried["lastLineAt"] is None
    assert second.finish() == 0


@linux_only
def test_tc1969_silence_ends_the_connection_and_keeps_the_readings(rig):
    link_process = rig(SILENCE_TIMEOUT_S=1.0, PING_INTERVAL_S=0.3)
    link_process.send(json.dumps(FIXTURE["pcSends"]["presenceMedia"]))
    link_process.wait_state(lambda d: d["presentAt"] is not None)
    started = time.monotonic()
    assert link_process.proc.wait(6) == 0
    assert time.monotonic() - started < 4
    final = link_process.state()
    assert final["linkUp"] is False and final["presentAt"] is not None
    assert "disconnect: silence" in link_process.log()


@linux_only
def test_tc2211_a_line_only_change_is_written_by_the_loops_own_timer(rig):
    link_process = rig(LAST_LINE_WRITE_MS=600)
    link_process.wait_state(lambda d: d["linkUp"] is True)
    connected_ns = link_process.state_file.stat().st_mtime_ns
    before = epoch_ms()
    link_process.send(json.dumps(FIXTURE["pcSends"]["pong"]))
    received = epoch_ms()
    written = link_process.wait_state(lambda d: d["lastLineAt"] is not None, timeout=3)
    elapsed = (link_process.state_file.stat().st_mtime_ns - connected_ns) / 1e9
    # Not at once (only lastLineAt changed): once 600 ms have passed since the
    # last write, and then within a select timeout or two.
    assert 0.55 <= elapsed <= 1.2, elapsed
    assert before <= written["lastLineAt"] <= received + 50     # the receipt time, not the write time
    # Nothing is pending now: the file is left alone with no line arriving.
    inode = link_process.state_file.stat().st_ino
    time.sleep(1.0)
    assert link_process.state_file.stat().st_ino == inode
    # A batch that changes more than lastLineAt is written at once.
    sent = time.monotonic()
    link_process.send(json.dumps(FIXTURE["pcSends"]["displayOn"]))
    shown = link_process.wait_state(lambda d: d["lightsState"] == "on", timeout=3)
    assert time.monotonic() - sent < 0.5
    assert shown["lastLineAt"] == shown["lightsChangedAt"]
    assert link_process.finish() == 0


@linux_only
def test_tc1970_the_state_file_is_0640_and_replaced_not_rewritten(rig):
    link_process = rig()
    link_process.wait_state(lambda d: d["linkUp"] is True)
    assert link_process.state_file.stat().st_mode & 0o7777 == 0o640   # under umask 077
    old = link_process.run_dir / "old.json"
    os.link(str(link_process.state_file), str(old))
    link_process.send(json.dumps(FIXTURE["pcSends"]["presenceInput"]))
    link_process.wait_state(lambda d: d["presentAt"] is not None)
    assert json.loads(old.read_text())["presentAt"] is None          # the old inode was never written
    assert os.stat(str(old)).st_ino != link_process.state_file.stat().st_ino
    assert link_process.state_file.stat().st_mode & 0o7777 == 0o640
    assert not (link_process.run_dir / "state.json.tmp").exists()
    link_process.proc.send_signal(signal.SIGTERM)
    assert link_process.proc.wait(5) == 0
    assert link_process.state()["linkUp"] is False
    assert "disconnect: signal SIGTERM" in link_process.log()


@linux_only
def test_tc1970_an_unwritable_state_file_is_logged_once_and_the_protocol_goes_on(rig):
    link_process = rig(STATE_FILE=str(rig.base / "no-such-dir" / "state.json"), PING_INTERVAL_S=0.3,
                       LAST_LINE_WRITE_MS=100)
    assert link_process.read_message() == ABSENT
    link_process.send(json.dumps(FIXTURE["pcSends"]["presenceInput"]))
    link_process.send(json.dumps(FIXTURE["pcSends"]["displayOn"]))
    link_process.send(json.dumps(FIXTURE["pcSends"]["pong"]))
    assert link_process.read_message(kind="ping") == {"v": 2, "type": "ping"}
    time.sleep(0.3)                                   # the pending lastLineAt is tried too
    assert link_process.finish() == 0
    assert link_process.log().count("cannot write") == 1


@linux_only
def test_tc1971_a_second_instance_replaces_the_first(rig):
    first = rig("first")
    assert first.read_message() == ABSENT
    first_pid = first.proc.pid
    first_id = first.wait_state(lambda d: d["linkUp"] is True)["connectionId"]
    second = rig("second")
    assert first.proc.wait(5) == 0
    assert "disconnect: signal SIGTERM" in first.log()
    assert second.read_message() == ABSENT
    second.wait_log("replacing pid %d" % first_pid)
    assert (second.run_dir / "link.lock").read_text().strip() == str(second.proc.pid)
    document = second.wait_state(lambda d: d["linkUp"] is True)
    assert document["connectionId"] != first_id
    second.send(json.dumps(FIXTURE["pcSends"]["presenceInput"]))
    second.wait_state(lambda d: d["presentAt"] is not None)
    assert second.finish() == 0


HOLDER = '''import fcntl, os, signal, sys, time
if {ignore_term!r}:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
fd = os.open({lock!r}, os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
os.ftruncate(fd, 0)
os.pwrite(fd, b"%d\\n" % os.getpid(), 0)
print("held", flush=True)
time.sleep(60)
'''


def start_holder(base: Path, name: str, ignore_term: bool):
    """A process holding the link's lock, run under a chosen script name."""
    (base / "run").mkdir(exist_ok=True)
    folder = base / ("holder-" + name)
    folder.mkdir()
    script = folder / name
    script.write_text(HOLDER.format(ignore_term=ignore_term, lock=str(base / "run" / "link.lock")), encoding="utf-8")
    holder = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE)
    assert holder.stdout.readline() == b"held\n"
    return holder


@linux_only
def test_tc1971_an_instance_that_ignores_sigterm_is_killed_after_the_wait(rig):
    holder = start_holder(rig.base, "wall-devpc-link", ignore_term=True)
    try:
        link_process = rig("new", REPLACE_WAIT_S=0.5)
        assert link_process.read_message() == ABSENT
        assert holder.wait(5) == -signal.SIGKILL
        assert link_process.finish() == 0
    finally:
        if holder.poll() is None:
            holder.kill()


@linux_only
def test_tc1971_a_lock_holder_that_is_not_the_link_is_never_signalled(rig):
    holder = start_holder(rig.base, "something-else", ignore_term=False)
    try:
        link_process = rig("new", REPLACE_WAIT_S=0.3, KILL_WAIT_S=0.3)
        assert link_process.proc.wait(5) == 1
        assert holder.poll() is None                       # never sent a signal
        assert "could not take" in link_process.log()
        assert not link_process.state_file.exists()        # only the lock holder writes
        assert link_process.proc.stdout.read() == b""
    finally:
        holder.kill()
        holder.wait(5)


@linux_only
def test_tc1972_a_command_or_another_uid_is_refused_with_exit_2(rig):
    asked = rig("asked", environ={"SSH_ORIGINAL_COMMAND": "cat /etc/passwd"})
    assert asked.proc.wait(5) == 2
    err = asked.proc.stderr.read().decode()
    assert err.count("\n") == 1 and "refused" in err
    assert asked.proc.stdout.read() == b""
    other = rig("other", ACCOUNT="no-such-account-for-this-test")
    assert other.proc.wait(5) == 2
    assert not (rig.base / "run" / "state.json").exists()


def test_tc1972_refusal_rules():
    assert link.refusal("", 1000, 1000) is None
    assert link.refusal("ls", 1000, 1000)
    assert link.refusal("", 1000, 1001)
    assert link.refusal("", 1000, None)


# ── TC-1984, TC-1985: a PC that stops reading (Sol review, fix round 1) ──────

PING_LINE = link.encode_message(link.ping_message())


def taking(count, into):
    """A write() that takes at most `count` bytes, as a short pipe write does."""
    def write(data):
        into.extend(data[:count])
        return min(count, len(data))
    return write


def blocked(_data):
    raise BlockingIOError


def test_tc1984_the_output_queue_keeps_order_through_partial_and_refused_writes():
    queue = link.OutputQueue(1000, 90.0)
    presence = link.encode_message(link.panel_presence_message(True))
    assert queue.put(presence, 0.0) and queue.put(PING_LINE, 0.0)
    written = bytearray()
    queue.flush(taking(5, written), 1.0)                  # a short write splits a line
    assert queue.pending == len(presence) + len(PING_LINE) - 5
    queue.flush(blocked, 2.0)                              # EAGAIN takes nothing
    assert queue.pending == len(presence) + len(PING_LINE) - 5
    queue.flush(taking(7, written), 3.0)
    queue.flush(taking(10000, written), 4.0)
    assert bytes(written) == presence + PING_LINE and queue.pending == 0
    queue.flush(taking(10000, written), 5.0)               # nothing waiting: nothing offered
    assert bytes(written) == presence + PING_LINE


def test_tc1984_the_output_queue_refuses_past_its_bound_and_appends_nothing():
    queue = link.OutputQueue(2 * len(PING_LINE), 90.0)
    assert queue.put(PING_LINE, 0.0) and queue.put(PING_LINE, 0.0)
    assert queue.put(PING_LINE, 0.0) is False
    assert queue.pending == 2 * len(PING_LINE)


def test_tc1984_a_stall_is_bytes_waiting_with_none_taken_for_the_stall_time():
    queue = link.OutputQueue(1000, 90.0)
    assert not queue.stalled(500.0)                        # nothing waiting is never a stall
    queue.put(PING_LINE, 10.0)
    assert not queue.stalled(99.9) and queue.stalled(100.0)
    queue.flush(blocked, 100.0)                            # refused: still no progress
    assert queue.stalled(100.0)
    queue.flush(taking(1, bytearray()), 100.0)             # one byte taken: the clock restarts
    assert not queue.stalled(189.9) and queue.stalled(190.0)
    queue.flush(taking(10000, bytearray()), 190.0)
    queue.put(PING_LINE, 300.0)                            # empty, then waiting again: counted afresh
    assert not queue.stalled(389.9) and queue.stalled(390.0)


def test_tc1984_a_broken_pipe_is_not_swallowed():
    queue = link.OutputQueue(1000, 90.0)
    queue.put(PING_LINE, 0.0)

    def broken(_data):
        raise BrokenPipeError

    with pytest.raises(OSError):
        queue.flush(broken, 1.0)


def unread_pipe():
    """A pipe of one page whose read end the test never reads while filling."""
    import fcntl

    read_end, write_end = os.pipe()
    size = fcntl.fcntl(write_end, getattr(fcntl, "F_SETPIPE_SZ", 1031), 4096)
    return read_end, write_end, size


def wait_pipe_full(read_end, size, timeout=10.0):
    """Until the pipe holds bytes and has taken no more for 0.3 s.

    Not `size` bytes: a one-page pipe reports itself unwritable to select as
    soon as its one buffer holds anything, so the program stops writing then.
    """
    import array
    import fcntl
    import termios

    deadline = time.monotonic() + timeout
    last, since = -1, time.monotonic()
    while time.monotonic() < deadline:
        count = array.array("i", [0])
        fcntl.ioctl(read_end, termios.FIONREAD, count)
        if count[0] != last:
            last, since = count[0], time.monotonic()
        elif last > 0 and time.monotonic() - since >= 0.3:
            return
        time.sleep(0.02)
    raise AssertionError("the program's stdout pipe never stopped taking bytes (%d)" % last)


# Pings every 1 ms fill a one-page pipe within a second and then back up into
# the program's own queue.
FLOOD = {"PING_INTERVAL_S": 0.001, "SELECT_TIMEOUT_S": 0.005}


@linux_only
def test_tc1985_sigterm_ends_a_session_whose_output_nobody_reads(rig):
    read_end, write_end, size = unread_pipe()
    try:
        link_process = rig(stdout=write_end, OUTPUT_QUEUE_MAX=1 << 20, OUTPUT_STALL_S=60.0,
                           PING_INTERVAL_S=0.0005, SELECT_TIMEOUT_S=0.001)
        os.close(write_end)
        wait_pipe_full(read_end, size)
        time.sleep(1.0)                                    # the queue behind it grows past a page
        # The reader takes one pipe's worth and stops again: stdout is writable
        # with room for one page while more than a page waits. A blocking write
        # would now hang in the kernel for good, deaf to the SIGTERM below.
        os.read(read_end, 65536)
        time.sleep(0.2)
        link_process.proc.send_signal(signal.SIGTERM)
        assert link_process.proc.wait(3) == 0
        assert link_process.state()["linkUp"] is False
        assert "disconnect: signal SIGTERM" in link_process.log()
    finally:
        os.close(read_end)


@linux_only
def test_tc1985_a_queue_over_its_bound_ends_the_session(rig):
    read_end, write_end, size = unread_pipe()
    try:
        link_process = rig(stdout=write_end, OUTPUT_QUEUE_MAX=2048, OUTPUT_STALL_S=60.0, **FLOOD)
        os.close(write_end)
        assert link_process.proc.wait(10) == 0
        assert link_process.state()["linkUp"] is False
        assert "disconnect: output overflow (over 2048 bytes queued" in link_process.log()
    finally:
        os.close(read_end)


@linux_only
def test_tc1985_output_stalled_for_the_stall_time_ends_the_session_while_the_pc_still_talks(rig):
    read_end, write_end, size = unread_pipe()
    try:
        link_process = rig(stdout=write_end, OUTPUT_QUEUE_MAX=1 << 20, OUTPUT_STALL_S=2.0,
                           SILENCE_TIMEOUT_S=30.0, PING_INTERVAL_S=0.0005, SELECT_TIMEOUT_S=0.001)
        os.close(write_end)
        wait_pipe_full(read_end, size)
        time.sleep(0.5)                                    # more than a page waits behind it
        # The reader takes one pipe's worth and stops for good, inside the stall
        # time: one more write, with more waiting than fits. Non-blocking, that
        # write is short and the stall clock runs on; a blocking one would sit
        # in the kernel and no timer of the loop would ever run again.
        os.read(read_end, 65536)
        started = time.monotonic()
        deadline = started + 8.0
        while link_process.proc.poll() is None and time.monotonic() < deadline:
            link_process.send('{"v":2,"type":"pong"}')     # never silent, never reading
            time.sleep(0.2)
        assert link_process.proc.wait(1) == 0
        assert "disconnect: output stalled (the PC took nothing for 2 s)" in link_process.log()
        assert link_process.state()["linkUp"] is False
    finally:
        os.close(read_end)


@linux_only
def test_tc1985_output_that_backs_up_arrives_whole_and_in_order(rig):
    import select

    read_end, write_end, size = unread_pipe()
    try:
        link_process = rig(stdout=write_end, OUTPUT_QUEUE_MAX=1 << 20, OUTPUT_STALL_S=60.0,
                           PING_INTERVAL_S=0.002, SELECT_TIMEOUT_S=0.005, PUBLICATION_POLL_S=0.02,
                           PANEL_PRESENCE_HEARTBEAT_MS=10 ** 9)
        os.close(write_end)
        wait_pipe_full(read_end, size)                      # panelPresence false went first
        rig.gate(True)
        rig.publication(present=True)                       # true, queued behind pings
        time.sleep(0.3)
        os.unlink(str(rig.base / "devpc-link.json"))        # false again
        time.sleep(0.3)
        rig.gate(True)                                      # and true
        time.sleep(0.3)
        received = bytearray()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:                  # now read: the backlog drains
            if select.select([read_end], [], [], 0.1)[0]:
                received += os.read(read_end, 65536)
            if received.count(b'"panelPresence"') >= 4 and received.count(b"\n") > 400:
                break
        complete = bytes(received).split(b"\n")[:-1]       # the tail may be a part line
        messages = [json.loads(line.decode("utf-8")) for line in complete]
        assert {m["type"] for m in messages} == {"panelPresence", "ping"}
        assert messages[0] == ABSENT
        assert [m["present"] for m in messages if m["type"] == "panelPresence"] == [False, True, False, True]
        # Over 400 whole lines through one-page writes of the queue: lines were
        # split across writes (4096 is no multiple of a line) and came out whole.
        assert len(messages) > 400 and len(received) > size
        assert link_process.finish() == 0
    finally:
        os.close(read_end)
