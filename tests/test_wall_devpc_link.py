"""SR-189..SR-191 (IF-090, IF-091): the office PC link, the panel image's half.

Every layer is asserted against the shared contract, tests/fixtures/
devpc-link-v1.json (byte-identical in MiniPC-Deployer, OfficeWallNaglight and
EntertainmentPC), or against firstboot's own text, never against this
module's output:

* TC-1961 -- the fixture is the pinned one (sha256, size, LF).
* TC-1962 -- every `panelReceives` line and the `panel` column of
  `lengthCases` through classify_line, and through LineBuffer.
* TC-1963 -- the encoders produce `panelSends` exactly.
* TC-1964 -- every `linkWriter` session through LinkCore; the writer carries
  forward exactly the `stateFiles` documents a reader accepts.
* TC-1965 -- `displaySession` through DisplayTracker.
* TC-1966 -- backlight_state equals wall-local-setup.py backlight_dark on the
  same fake sysfs trees.
* TC-1968..TC-1972 -- the I/O shell as a real process (Linux only: run under
  WSL as an ordinary user), with module constants patched by a small wrapper:
  display on connect and on change, the state file through presence, lights,
  a malformed line, EOF and silence, the 0640 tmp-then-replace write, a second
  instance replacing the first, the refusals.
* TC-1982 -- the journal helpers.
* TC-1967 -- the module's constants against the fixture and firstboot's text.
* TC-1973..TC-1978 -- the firstboot block cut out between its markers and
  EXECUTED under bash with every system command a recording stub.
* TC-1983 -- the knob, LF, the git mode.
* TC-1984 -- the bounded output queue (pure). TC-1985 -- a PC that stops
  reading, as a process with an unread stdout pipe: SIGTERM still ends the
  session promptly, the overflow and stall rules end it, and output that
  backs up still arrives whole and in order (Sol review, fix round 1).

WHAT THIS DOES NOT PROVE. No sshd is involved: that sshd runs the forced
command with a clean stdout, that `restrict` holds, and the real account,
tmpfiles directory and reader traverse on the panel are the coordinator's
live steps.

Implements tests: TC-1961, TC-1962, TC-1963, TC-1964, TC-1965, TC-1966,
TC-1967, TC-1968, TC-1969, TC-1970, TC-1971, TC-1972, TC-1973, TC-1974,
TC-1975, TC-1976, TC-1977, TC-1978, TC-1982, TC-1983, TC-1984, TC-1985.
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
FIXTURE_PATH = ROOT / "tests" / "fixtures" / "devpc-link-v1.json"
# Pinned by the build plan of 2026-11-20 (the contract's opening paragraph):
# the same bytes in all three repositories.
FIXTURE_SHA256 = "bf59dbd6b91a8d17a01769666fac31493b676f3c8399a159da655f79a3a2e4cd"
FIXTURE_BYTES = 34526
FIXTURE = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
C = FIXTURE["constants"]
BASH = shutil.which("bash")
needs_bash = pytest.mark.skipif(BASH is None, reason="needs bash")
linux_only = pytest.mark.skipif(os.name == "nt", reason="the I/O shell needs Linux: run under WSL")


def load_script(name, filename):
    loader = importlib.machinery.SourceFileLoader(name, str(WALL / filename))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


link = load_script("wall_devpc_link", "wall-devpc-link.py")
local_setup = load_script("wall_local_setup_devpc_rule", "wall-local-setup.py")


def canon(value):
    """Strict JSON equality: true and 1 differ here, unlike under Python's ==."""
    return json.dumps(value, sort_keys=True)


# ── TC-1961: the fixture ─────────────────────────────────────────────────────

def test_tc1961_the_fixture_is_the_pinned_contract():
    raw = FIXTURE_PATH.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == FIXTURE_SHA256
    assert len(raw) == FIXTURE_BYTES
    assert b"\r\n" not in raw
    assert FIXTURE["contractVersion"] == 1


# ── TC-1962: what the panel receives ─────────────────────────────────────────

@pytest.mark.parametrize("case", FIXTURE["panelReceives"],
                         ids=["%02d" % i for i in range(len(FIXTURE["panelReceives"]))])
def test_tc1962_panel_receives(case):
    message = link.classify_line(case["line"].encode("utf-8"))
    assert message.kind == case["kind"], case["line"]
    if "state" in case:
        assert message.fields["state"] == case["state"]


def _length_line(case):
    spec = FIXTURE["lengthCases"]
    head, tail = spec["prefix"].encode(), spec["suffix"].encode()
    line = head + spec["fill"].encode() * (case["bytes"] - len(head) - len(tail)) + tail
    assert len(line) == case["bytes"]
    return line


@pytest.mark.parametrize("case", FIXTURE["lengthCases"]["cases"], ids=lambda c: str(c["bytes"]))
def test_tc1962_length_cases_panel_column(case):
    line = _length_line(case)
    assert link.classify_line(line).kind == case["panel"]
    # Through the buffer as well, split across reads and followed by a good
    # line: an over-long line is discarded through its LF and reading goes on.
    stream = line + b"\n" + b'{"v":1,"type":"pong"}\n'
    buffer, lines = link.LineBuffer(), []
    for at in range(0, len(stream), 1000):
        lines += buffer.feed(stream[at:at + 1000])
    assert [link.classify_line(raw).kind for raw in lines] == [case["panel"], "pong"]
    assert all(len(raw) <= C["maxLineBytes"] + 1 for raw in lines)


def test_tc1962_the_buffer_keeps_partial_lines_and_bounds_a_flood():
    buffer = link.LineBuffer()
    assert buffer.feed(b'{"v":1,"ty') == []
    assert buffer.feed(b'pe":"pong"}\r\n\n{"v"') == [b'{"v":1,"type":"pong"}\r', b""]
    flood = b"x" * 200000
    assert buffer.feed(flood) == []
    [kept] = buffer.feed(b'\n')
    assert len(kept) == C["maxLineBytes"] + 1
    assert link.classify_line(kept).kind == "malformed"


def test_tc1962_deep_nesting_and_non_json_constants_are_malformed_not_a_crash():
    for raw in (b"[" * 2000 + b"]" * 2000, b'{"v":1,"type":"pong","x":NaN}', b"\xff\xfe", b'{"v":1,"type":"pong"} x'):
        assert link.classify_line(raw).kind == "malformed", raw[:30]


# ── TC-1963: what the panel sends ────────────────────────────────────────────

def test_tc1963_the_encoders_produce_panel_sends():
    sends = FIXTURE["panelSends"]
    built = {"displayOn": link.display_message("on", 1),
             "displayOff": link.display_message("off", 2),
             "ping": link.ping_message()}
    assert set(built) == set(sends)
    for name, message in built.items():
        encoded = link.encode_message(message)
        assert encoded.endswith(b"\n") and encoded.count(b"\n") == 1, name
        assert len(encoded) - 1 <= C["maxLineBytes"]
        assert canon(json.loads(encoded.decode("utf-8"))) == canon(sends[name]), name


# ── TC-1964: the state document ──────────────────────────────────────────────

STATE_KEYS = {"schemaVersion", "presentAt", "ttlMs", "lightsState", "lightsChangedAt", "linkUp"}


@pytest.mark.parametrize("session", FIXTURE["linkWriter"]["sessions"], ids=lambda s: s["name"])
def test_tc1964_link_writer_sessions(session):
    prior = session["prior"]
    core = link.LinkCore(link.prior_document(None if prior is None else json.dumps(prior).encode()))
    for step in session["steps"]:
        event = step.get("event")
        if event == "connect":
            due, document = True, core.connect()
        elif event == "disconnect":
            due, document = True, core.disconnect()
        else:
            due = core.receive(link.classify_line(step["recv"].encode("utf-8")), step["at"])
            document = core.document()
        if step["state"] == "unchanged":
            assert not due, step
        else:
            assert due, step
            assert set(document) == STATE_KEYS
            assert canon(document) == canon(step["state"]), step
            assert len(link.encode_document(document)) <= C["stateFileMaxBytes"]


@pytest.mark.parametrize("case", FIXTURE["stateFiles"]["cases"], ids=lambda c: c["name"])
def test_tc1964_the_writer_carries_forward_only_what_a_reader_accepts(case):
    raw = case["raw"].encode() if "raw" in case else json.dumps(case["document"]).encode()
    # The shell checks the owner on the open file (read_prior) and passes no
    # bytes for a file the account does not own.
    prior = link.prior_document(raw if case["owner"] == C["account"] else None)
    assert (prior is not None) is case["valid"]
    written = link.LinkCore(prior).connect()
    assert written["linkUp"] is True and written["schemaVersion"] == 1 and written["ttlMs"] == C["presenceTtlMs"]
    if case["valid"]:
        document = case["document"]
        assert canon(written["presentAt"]) == canon(document["presentAt"])
        lights = document.get("lightsState")
        assert written["lightsState"] == (lights if lights in ("off", "on") else None)
        changed = document.get("lightsChangedAt")
        assert canon(written["lightsChangedAt"]) == canon(changed if type(changed) is int else None)
    else:
        assert (written["presentAt"], written["lightsState"], written["lightsChangedAt"]) == (None, None, None)
    assert link.valid_document(written)


# ── TC-1965: the display session ─────────────────────────────────────────────

def test_tc1965_display_session():
    assert (link.LIT, link.DARK, link.UNKNOWN) == ("lit", "dark", "unknown")
    tracker = link.DisplayTracker()
    for step in FIXTURE["displaySession"]["steps"]:
        assert canon(tracker.observe(step["backlight"])) == canon(step["send"]), step


# ── TC-1966: the backlight rule is backlight_dark's ──────────────────────────

BACKLIGHT_TREES = {
    "no device": ({}, "unknown"),
    "one lit": ({"intel_backlight": ("50", "100")}, "lit"),
    "one dark": ({"intel_backlight": ("0", "100")}, "dark"),
    "dark beside lit": ({"a": ("0", "100"), "b": ("7", "255")}, "lit"),
    "two dark": ({"a": ("0", "100"), "b": ("0", "10")}, "dark"),
    "max zero": ({"a": ("0", "0")}, "unknown"),
    "brightness over max": ({"a": ("200", "100")}, "unknown"),
    "at max": ({"a": ("100", "100")}, "lit"),
    "not a number": ({"a": ("x", "100")}, "unknown"),
    "negative": ({"a": ("-1", "100")}, "unknown"),
    "no max file": ({"a": ("0", None)}, "unknown"),
    "whitespace around": ({"a": (" 0\n", "100\n")}, "dark"),
    "invalid beside dark": ({"a": ("0", "100"), "b": ("junk", "100")}, "dark"),
    "invalid beside lit": ({"a": ("5", "100"), "b": ("0", "0")}, "lit"),
}


def _tree(base, devices):
    base.mkdir()
    for name, (brightness, maximum) in devices.items():
        device = base / name
        device.mkdir()
        if brightness is not None:
            (device / "brightness").write_text(brightness, encoding="utf-8")
        if maximum is not None:
            (device / "max_brightness").write_text(maximum, encoding="utf-8")
    return base


@pytest.mark.parametrize("name", sorted(BACKLIGHT_TREES))
def test_tc1966_backlight_rule_equals_backlight_dark(tmp_path, name):
    devices, expected = BACKLIGHT_TREES[name]
    tree = _tree(tmp_path / "backlight", devices)
    state = link.backlight_state(str(tree))
    assert state == expected
    assert (state == "dark") is local_setup.backlight_dark(tree)


def test_tc1966_a_missing_directory_is_unknown_and_not_dark(tmp_path):
    assert link.backlight_state(str(tmp_path / "absent")) == "unknown"
    assert local_setup.backlight_dark(tmp_path / "absent") is False


# ── TC-1968..TC-1972: the I/O shell, as a process ────────────────────────────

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
        settings = {
            "ACCOUNT": pwd.getpwuid(os.geteuid()).pw_name,
            "STATE_FILE": str(self.run_dir / "state.json"),
            "LOCK_FILE": str(self.run_dir / "link.lock"),
            "BACKLIGHT_ROOT": str(base / "backlight"),
            "BACKLIGHT_POLL_S": 0.05, "SELECT_TIMEOUT_S": 0.05, "PING_INTERVAL_S": 30.0,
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


@pytest.fixture
def rig(tmp_path):
    started = []
    backlight = tmp_path / "backlight" / "intel_backlight"
    backlight.mkdir(parents=True)
    (backlight / "max_brightness").write_text("100\n")
    (backlight / "brightness").write_text("50\n")

    def start(name="a", **kwargs):
        process = LinkProcess(tmp_path, name, **kwargs)
        started.append(process)
        return process

    start.backlight = backlight
    start.base = tmp_path
    yield start
    for process in started:
        process.kill()


def epoch_ms():
    return time.time_ns() // 1000000


@linux_only
def test_tc1968_display_on_connect_on_each_change_and_the_ping(rig):
    link_process = rig(PING_INTERVAL_S=0.4)
    assert link_process.read_message(kind="display") == {"v": 1, "type": "display", "state": "on", "seq": 1}
    (rig.backlight / "brightness").write_text("0\n")
    assert link_process.read_message(kind="display") == {"v": 1, "type": "display", "state": "off", "seq": 2}
    (rig.backlight / "max_brightness").write_text("0\n")   # unknown: nothing is sent
    time.sleep(0.3)
    (rig.backlight / "max_brightness").write_text("100\n")
    (rig.backlight / "brightness").write_text("80\n")
    assert link_process.read_message(kind="display") == {"v": 1, "type": "display", "state": "on", "seq": 3}
    assert link_process.read_message(kind="ping") == {"v": 1, "type": "ping"}
    link_process.send('{"v":1,"type":"pong"}')
    assert link_process.finish() == 0
    log = link_process.log()
    assert "display on sent (seq 1)" in log and "display off sent (seq 2)" in log


@linux_only
def test_tc1968_no_backlight_sends_nothing_until_one_is_known(rig):
    shutil.rmtree(str(rig.base / "backlight"))
    link_process = rig(PING_INTERVAL_S=0.3)
    assert link_process.read_message(kind=None)["type"] == "ping"   # the first line is a ping, not a display
    _tree(rig.base / "backlight", {"intel_backlight": ("0", "100")})
    assert link_process.read_message(kind="display") == {"v": 1, "type": "display", "state": "off", "seq": 1}
    assert link_process.finish() == 0


@linux_only
def test_tc1969_the_state_file_through_presence_lights_malformed_and_eof(rig):
    first = rig("first")
    first.wait_state(lambda d: d["linkUp"] is True)
    assert first.state() == {"schemaVersion": 1, "presentAt": None, "ttlMs": 45000,
                             "lightsState": None, "lightsChangedAt": None, "linkUp": True}
    before = epoch_ms()
    first.send('{"v":1,"type":"hello","agent":"EntertainmentPC.DevPcLink/1.0.0","capabilities":["monitors"]}')
    first.send('{"v":1,"type":"presence","why":"input"}')
    present = first.wait_state(lambda d: d["presentAt"] is not None)["presentAt"]
    assert before <= present <= epoch_ms()
    first.send('{"v":1,"type":"lights","state":"off","seq":3}')
    document = first.wait_state(lambda d: d["lightsState"] == "off")
    assert document["presentAt"] == present and before <= document["lightsChangedAt"] <= epoch_ms()
    settled = first.state_file.read_bytes()
    inode = first.state_file.stat().st_ino
    first.send("not json")
    first.send('{"v":1,"type":"veto","reason":"recent-input","seq":4}')
    first.send('{"v":1,"type":"pong"}')
    first.wait_log("dropped 1 malformed line since the last report")
    first.wait_log('veto received (reason "recent-input", seq 4)')
    assert first.state_file.read_bytes() == settled and first.state_file.stat().st_ino == inode
    assert first.finish() == 0
    final = first.state()
    assert final["linkUp"] is False and final["presentAt"] == present and final["lightsState"] == "off"
    log = first.log()
    assert 'hello: agent "EntertainmentPC.DevPcLink/1.0.0", capabilities ["monitors"]' in log
    assert 'presence starting (why "input")' in log and "lights off received (seq 3)" in log
    assert "disconnect: end of input" in log
    # The next connection carries the readings forward with linkUp true.
    second = rig("second")
    carried = second.wait_state(lambda d: d["linkUp"] is True)
    assert (carried["presentAt"], carried["lightsState"]) == (present, "off")
    assert second.finish() == 0


@linux_only
def test_tc1969_silence_ends_the_connection_and_keeps_the_readings(rig):
    link_process = rig(SILENCE_TIMEOUT_S=1.0, PING_INTERVAL_S=0.3)
    link_process.send('{"v":1,"type":"presence"}')
    link_process.wait_state(lambda d: d["presentAt"] is not None)
    started = time.monotonic()
    assert link_process.proc.wait(6) == 0
    assert time.monotonic() - started < 4
    final = link_process.state()
    assert final["linkUp"] is False and final["presentAt"] is not None
    assert "disconnect: silence" in link_process.log()


@linux_only
def test_tc1970_the_state_file_is_0640_and_replaced_not_rewritten(rig):
    link_process = rig()
    link_process.wait_state(lambda d: d["linkUp"] is True)
    assert link_process.state_file.stat().st_mode & 0o7777 == 0o640   # under umask 077
    old = link_process.run_dir / "old.json"
    os.link(str(link_process.state_file), str(old))
    link_process.send('{"v":1,"type":"presence"}')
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
    link_process = rig(STATE_FILE=str(rig.base / "no-such-dir" / "state.json"), PING_INTERVAL_S=0.3)
    assert link_process.read_message(kind="display")["seq"] == 1
    link_process.send('{"v":1,"type":"presence"}')
    link_process.send('{"v":1,"type":"lights","state":"on"}')
    assert link_process.read_message(kind="ping") == {"v": 1, "type": "ping"}
    assert link_process.finish() == 0
    assert link_process.log().count("cannot write") == 1


@linux_only
def test_tc1971_a_second_instance_replaces_the_first(rig):
    first = rig("first")
    assert first.read_message(kind="display")["seq"] == 1
    first_pid = first.proc.pid
    second = rig("second")
    assert first.proc.wait(5) == 0
    assert "disconnect: signal SIGTERM" in first.log()
    assert second.read_message(kind="display") == {"v": 1, "type": "display", "state": "on", "seq": 1}
    second.wait_log("replacing pid %d" % first_pid)
    assert (second.run_dir / "link.lock").read_text().strip() == str(second.proc.pid)
    assert second.wait_state(lambda d: d["linkUp"] is True)
    second.send('{"v":1,"type":"presence"}')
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
        assert link_process.read_message(kind="display")["seq"] == 1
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
    hello = link.classify_line(b'{"v":1,"type":"hello","agent":"a\\nb","capabilities":["monitors","lamp"]}')
    assert link.describe(hello) == 'hello: agent "a\\nb", capabilities ["monitors","lamp"]'
    lights = link.classify_line(json.dumps(FIXTURE["pcSends"]["lightsOffReplyWithLamp"]).encode())
    assert link.describe(lights) == 'lights off received (seq 3; monitors {"ok":2,"failed":0,"skipped":0}, lamp "off")'
    huge = link.classify_line(json.dumps({"v": 1, "type": "lights", "state": "on", "monitors": "m" * 3000}).encode())
    assert "\n" not in link.describe(huge) and len(link.describe(huge)) < 300
    veto = link.classify_line(json.dumps(FIXTURE["pcSends"]["vetoMedia"]).encode())
    assert link.describe(veto) == 'veto received (reason "media-playing", seq 6)'
    assert link.describe(link.classify_line(b'{"v":1,"type":"pong"}')) is None


# ── TC-1967: the constants, the fixture and firstboot ────────────────────────

def firstboot_text():
    return (WALL / "wall-firstboot.sh").read_text(encoding="utf-8")


def devpc_block():
    found = re.search(r"# BEGIN devpc-link\n(.*?)# END devpc-link\n", firstboot_text(), re.S)
    assert found, "wall-firstboot.sh lost its devpc-link block"
    return found.group(1)


def test_tc1967_the_module_constants_are_the_contracts():
    same = {
        "account": link.ACCOUNT, "forcedCommand": link.FORCED_COMMAND,
        "authorizedKeysPrefix": link.AUTHORIZED_KEYS_PREFIX, "runDir": link.RUN_DIR,
        "stateFile": link.STATE_FILE, "lockFile": link.LOCK_FILE, "protocolVersion": link.PROTOCOL_VERSION,
        "maxLineBytes": link.MAX_LINE_BYTES, "presenceTtlMs": link.PRESENCE_TTL_MS,
        "seqMin": link.SEQ_MIN, "seqMax": link.SEQ_MAX, "whyMaxChars": link.WHY_MAX_CHARS,
        "agentMaxChars": link.AGENT_MAX_CHARS, "capabilityMaxChars": link.CAPABILITY_MAX_CHARS,
        "capabilitiesMax": link.CAPABILITIES_MAX, "stateFileMaxBytes": link.STATE_MAX_BYTES,
    }
    for key, value in same.items():
        assert value == C[key], key
    assert link.PING_INTERVAL_S * 1000 == C["pingIntervalMs"]
    assert link.SILENCE_TIMEOUT_S * 1000 == C["silenceTimeoutMs"]
    assert link.BACKLIGHT_POLL_S * 1000 == C["backlightPollMs"]
    assert "%04o" % link.STATE_MODE == C["stateFileMode"]
    assert link.TMPFILES_LINE == "d {runDir} {runDirMode} {runDirOwner} {runDirGroup} -".format(**C)
    assert C["authorizedKeysPath"] == C["accountHome"] + "/.ssh/authorized_keys"


def test_tc1967_firstboot_says_what_the_contract_says():
    block = devpc_block()
    # C5: exactly the line the release manifest generator reads.
    assert 'install -m 0755 "$PAYLOAD/wall-devpc-link.py" %s ||' % C["forcedCommand"] in block
    # C1: the one key line, the prefix then the knob.
    assert "printf '%s%%s\\n' \"$%s\"" % (C["authorizedKeysPrefix"], C["settingName"]) in block
    assert "_devpc_keys=%s\n" % C["authorizedKeysPath"] in block
    assert ': "${%s:=}"' % C["settingName"] in block
    # C2: the tmpfiles rule, as a whole line of the heredoc.
    rule = re.search(r"cat > /etc/tmpfiles.d/wall-devpc.conf <<'EOF'\n(.*?)\nEOF\n", block, re.S).group(1)
    assert link.TMPFILES_LINE in rule.splitlines()
    assert "= \"{runDirOwner}:{runDirGroup} {runDirMode}\" ]".format(**C) in block
    assert "runuser -u %s -- test -x %s" % (C["readerGroup"], C["runDir"]) in block
    # C1: firstboot's bash regex is the fixture's pattern once `\ ` reads as a space.
    regex = re.search(r'=~ (\^ssh-ed25519\\ .*?\$) \]\]', block).group(1)
    assert regex.replace("\\ ", " ") == C["pubkeyPattern"]


def test_tc1967_the_block_sits_after_the_meeting_block_and_before_section_9():
    text = firstboot_text()
    assert text.index("# END meeting-recorder") < text.index("# BEGIN devpc-link") \
        < text.index("# END devpc-link") < text.index("# ── 9. done")


# ── TC-1973..TC-1978: the firstboot block, executed ──────────────────────────

KEY = "ssh-ed25519 " + "A" * 68 + " devpc-link"
OTHER_KEY = "ssh-ed25519 " + "A" * 67 + "B devpc-link"


def run_block(tmp_path, *, pubkey=KEY, stat_out="wall-devpc:wall-sensors 2750", reader_ok=True, exists=True):
    calls = tmp_path / "calls"
    keys = tmp_path / "keys"
    conf = tmp_path / "tmpfiles"
    keys.mkdir(exist_ok=True)
    conf.mkdir(exist_ok=True)
    if calls.exists():
        calls.unlink()
    rec = 'printf "%s\\n" "{kind} $*" >> "' + calls.as_posix() + '"'
    text = devpc_block().replace("/etc/tmpfiles.d/wall-devpc.conf", (conf / "wall-devpc.conf").as_posix())
    text = text.replace(C["authorizedKeysPath"], (keys / "authorized_keys").as_posix())
    stat_stub = ('stat() { %s; printf "%%s\\n" "%s"; }' % (rec.format(kind="stat"), stat_out)
                 if stat_out is not None else 'stat() { %s; return 1; }' % rec.format(kind="stat"))
    script = "\n".join([
        "set -euo pipefail",
        'PAYLOAD="{}"'.format(WALL.as_posix()),
        ("WALL_DEVPC_LINK_PUBKEY='{}'".format(pubkey) if pubkey is not None else "unset WALL_DEVPC_LINK_PUBKEY"),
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
        'runuser() { %s; return %d; }' % (rec.format(kind="runuser"), 0 if reader_ok else 1),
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


# ── TC-1983: the knob, line endings, the git mode ────────────────────────────

def test_tc1983_the_knob_is_declared_empty_and_documented():
    env = (WALL / "wall.env.example").read_text(encoding="utf-8")
    assert re.search(r"^WALL_DEVPC_LINK_PUBKEY=$", env, re.M)
    block = env[:env.index("WALL_DEVPC_LINK_PUBKEY=")].rsplit("\n\n", 1)[-1]
    assert "QUOTING RULE" in block and "devpc-link" in block and "Empty" in block


def test_tc1983_the_program_is_lf_python3_and_executable_in_git():
    source = (WALL / "wall-devpc-link.py").read_bytes()
    assert b"\r" not in source
    assert source.startswith(b"#!/usr/bin/env python3\n")
    assert b"\r" not in FIXTURE_PATH.read_bytes()
    listed = run_git(["git", "-C", str(WALL), "ls-files", "-s", "wall-devpc-link.py"], check=False)
    if listed.returncode != 0 and "not a git repository" in listed.stderr:
        # A Windows worktree's .git names a Windows path, which git under WSL
        # cannot follow. The Windows run of this file asserts the mode.
        pytest.skip("git cannot read this worktree from here: " + listed.stderr.strip())
    assert listed.stdout.startswith("100755"), listed.stdout + listed.stderr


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
    display = link.encode_message(link.display_message("on", 1))
    assert queue.put(display, 0.0) and queue.put(PING_LINE, 0.0)
    written = bytearray()
    queue.flush(taking(5, written), 1.0)                  # a short write splits a line
    assert queue.pending == len(display) + len(PING_LINE) - 5
    queue.flush(blocked, 2.0)                              # EAGAIN takes nothing
    assert queue.pending == len(display) + len(PING_LINE) - 5
    queue.flush(taking(7, written), 3.0)
    queue.flush(taking(10000, written), 4.0)
    assert bytes(written) == display + PING_LINE and queue.pending == 0
    queue.flush(taking(10000, written), 5.0)               # nothing waiting: nothing offered
    assert bytes(written) == display + PING_LINE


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
            link_process.send('{"v":1,"type":"pong"}')     # never silent, never reading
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
                           PING_INTERVAL_S=0.002, SELECT_TIMEOUT_S=0.005)
        os.close(write_end)
        wait_pipe_full(read_end, size)
        (rig.backlight / "brightness").write_text("0\n")    # display off, queued behind pings
        time.sleep(0.3)
        (rig.backlight / "brightness").write_text("80\n")   # display on again
        time.sleep(0.3)
        received = bytearray()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:                  # now read: the backlog drains
            if select.select([read_end], [], [], 0.1)[0]:
                received += os.read(read_end, 65536)
            if b'"seq":3' in received and received.count(b"\n") > 400:
                break
        complete = bytes(received).split(b"\n")[:-1]       # the tail may be a part line
        messages = [json.loads(line.decode("utf-8")) for line in complete]
        assert {m["type"] for m in messages} == {"display", "ping"}
        displays = [(m["state"], m["seq"]) for m in messages if m["type"] == "display"]
        assert displays == [("on", 1), ("off", 2), ("on", 3)]
        # Over 400 whole lines through one-page writes of the queue: lines were
        # split across writes (4096 is no multiple of a line) and came out whole.
        assert len(messages) > 400 and len(received) > size
        assert link_process.finish() == 0
    finally:
        os.close(read_end)
