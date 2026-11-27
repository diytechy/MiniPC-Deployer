"""wall_capture.ArecordStream against REAL child processes.

A fake process cannot show the defect this module exists for: on 2026-11-25 both
panel capture readers sat forever on a live `arecord` that had stopped writing,
and the visualizer's stop then took systemd's whole timeout. Every case here
spawns a Python child that holds its pipes open and behaves like that `arecord`
-- delivering, going quiet, exiting, or flooding stderr -- so the threads, the
queue and the reaping are the real ones. Runs on the Windows build host too.

Implements tests for: SR-026, LLR-1750 (TC-2260..2262); SR-041, LLR-1752 (TC-2265).
"""

import importlib.util
import pathlib
import sys
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "stack" / "autoinstall" / "wall" / "wall_capture.py"

BLOCK = 64


def load():
    spec = importlib.util.spec_from_file_location("wall_capture_under_test", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def child(tmp_path, body):
    """argv for a Python child running `body` with sys, time and out in scope."""
    script = tmp_path / "child.py"
    script.write_text(
        "import sys, time\nout = sys.stdout.buffer\n" + body, encoding="utf-8")
    return [sys.executable, str(script)]


def stream(module, argv, stall=0.6):
    return module.ArecordStream(argv, BLOCK, stall, poll_seconds=0.05)


def test_partial_writes_are_assembled_into_exact_blocks_llr1750(tmp_path):
    """The pipe delivers what the child wrote, in whatever pieces; the caller
    gets whole blocks of exactly the size it asked for, in order."""
    module = load()
    capture = stream(module, child(tmp_path, (
        "for n in range(3):\n"
        "    payload = bytes([n + 1]) * %d\n"
        "    out.write(payload[:10]); out.flush(); time.sleep(0.05)\n"
        "    out.write(payload[10:]); out.flush()\n"
        "time.sleep(600)\n") % BLOCK))
    try:
        assert capture.open()
        blocks = [capture.read_block() for _ in range(3)]
        assert blocks == [bytes([n + 1]) * BLOCK for n in range(3)]
    finally:
        capture.close()


def test_a_live_silent_child_ends_the_read_as_stalled_llr1750(tmp_path):
    """THE DEFECT. The child is alive, its stdout open, and it writes nothing.
    Before this module the read never returned; now it ends as `stalled` once
    the stall window has passed, and not much later."""
    module = load()
    capture = stream(module, child(tmp_path, (
        "out.write(b'x' * %d); out.flush()\ntime.sleep(600)\n") % BLOCK), stall=0.6)
    try:
        assert capture.open()
        assert capture.read_block() == b"x" * BLOCK
        started = time.monotonic()
        assert capture.read_block() is None
        waited = time.monotonic() - started
        assert capture.end_reason == module.END_STALLED
        assert capture.alive, "the child was alive: this is a stall, not an exit"
        assert 0.4 <= waited < 3.0, waited
    finally:
        capture.close()


def test_a_child_that_exits_ends_the_read_as_eof_llr1750(tmp_path):
    module = load()
    capture = stream(module, child(tmp_path, (
        "out.write(b'y' * %d); out.flush()\n") % BLOCK), stall=30)
    try:
        assert capture.open()
        assert capture.read_block() == b"y" * BLOCK
        started = time.monotonic()
        assert capture.read_block() is None
        assert capture.end_reason == module.END_EOF
        assert time.monotonic() - started < 10
    finally:
        capture.close()


def test_a_stop_is_seen_while_the_child_is_silent_llr1752(tmp_path):
    """The visualizer's SIGTERM waited 90 s on 2026-11-25 because its read
    could not see the stop flag. A stop set from another thread is now seen
    within a poll, long before the stall window."""
    module = load()
    capture = stream(module, child(tmp_path, "time.sleep(600)\n"), stall=60)
    stopping = threading.Event()
    try:
        assert capture.open()
        threading.Timer(0.3, stopping.set).start()
        started = time.monotonic()
        assert capture.read_block(stopping) is None
        assert capture.end_reason == module.END_STOPPED
        assert time.monotonic() - started < 3.0
    finally:
        capture.close()


def test_closing_a_live_silent_child_is_bounded_and_reaps_it_llr1750(tmp_path):
    """terra's order, kept: terminate before touching stderr, or close() blocks
    on a live, quiet pipe for ever."""
    module = load()
    capture = stream(module, child(tmp_path, "time.sleep(600)\n"), stall=60)
    assert capture.open()
    process = capture.process
    started = time.monotonic()
    capture.close()
    assert time.monotonic() - started < 10
    assert capture.process is None
    assert process.poll() is not None, "the child was reaped"
    assert capture.read_block() is None and capture.end_reason == module.END_CLOSED


def test_a_flood_on_stderr_cannot_stall_the_audio_llr1750(tmp_path):
    """A second road to the same hang: an undrained stderr pipe fills at 64 KiB
    and blocks the child in a write. 300 KB of it must not stop stdout, and the
    FIRST line -- where ALSA says why an open failed -- is what close() reports."""
    module = load()
    capture = stream(module, child(tmp_path, (
        "err = sys.stderr\n"
        "err.write('first: cannot open\\n')\n"
        "for _ in range(10000):\n"
        "    err.write('overrun!!! (at least 0.007 ms long)\\n')\n"
        "err.flush()\n"
        "out.write(b'z' * %d); out.flush()\n"
        "time.sleep(600)\n") % BLOCK), stall=10)
    try:
        assert capture.open()
        assert capture.read_block() == b"z" * BLOCK
    finally:
        message = capture.close()
    assert message == "first: cannot open"


def test_a_child_that_cannot_start_is_reported_not_raised_llr1750(tmp_path):
    module = load()
    capture = stream(module, [str(tmp_path / "no-such-arecord")])
    assert capture.open() is False
    assert isinstance(capture.open_error, OSError)
    assert capture.generation == 0
    assert capture.read_block() is None


def test_every_open_bumps_the_generation_and_close_drops_buffered_samples_llr1752(tmp_path):
    """The generation is the visualizer's fence; buffered samples nobody will
    read are not kept after a close."""
    module = load()
    argv = child(tmp_path, ("out.write(b'q' * %d); out.flush()\ntime.sleep(600)\n")
                 % (BLOCK * 4))
    capture = stream(module, argv, stall=30)
    try:
        assert capture.open() and capture.generation == 1
        deadline = time.monotonic() + 10
        while capture._blocks.qsize() < 4 and time.monotonic() < deadline:
            time.sleep(0.02)
        blocks = capture._blocks
        capture.close()
        assert blocks.qsize() == 0
        assert capture.open() and capture.generation == 2
    finally:
        capture.close()


def test_the_module_is_standard_library_only_llr1750():
    """Installed beside two daemons from an offline image: no third-party import."""
    import ast
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.add((node.module or "").split(".")[0])
    assert imports and imports <= {"queue", "subprocess", "threading", "time"}, imports
