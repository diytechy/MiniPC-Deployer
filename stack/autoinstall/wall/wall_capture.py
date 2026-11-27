"""One `arecord` child, read in whole blocks, with a stall watchdog.

SHARED BY THE PANEL'S TWO PYTHON CAPTURE READERS -- the amplifier detector and
the merged-bus visualizer -- and installed beside both in /usr/local/lib/wall-panel
by wall-firstboot.sh. Standard library only: the panel's Python dependencies come
from an offline, hash-locked wheelhouse, and a capture helper is not a reason to
add one.

WHY IT EXISTS (2026-11-25). Both readers hung on the same morning with a LIVE
`arecord` child that delivered nothing: no exit, no error, no context switches,
and the reader blocked in a pipe read. Each reader only ever reopened its capture
when the child EXITED, so a child that simply stopped talking was never replaced.
The detector held the amplifier relay OFF for ten hours while music played, and
the visualizer's telemetry froze; its SIGTERM then waited out systemd's whole stop
timeout, because a blocking read on the main thread is retried after a signal
(PEP 475) and the stop flag is never looked at. What made `arecord` go quiet was
not established -- both hangs sat near the night's suspend and resume -- so this
module does not try to prevent it. It makes it impossible to STAY in it: no block
for `stall_seconds` ends the read with `stalled`, and the caller reopens.

HOW, AND WHY NOT select(). A pump thread does the blocking reads and hands whole
blocks to a small bounded queue; the caller waits on the queue with a short
timeout, so it can always see a stall or a stop. select() on a pipe would be
shorter but does not work on Windows, where this tree's unit tests run against
real child processes.

THE CHILD'S STDERR IS DRAINED WHILE IT RUNS. The readers used to read it only
after the child had exited, so the pipe filled with whatever `arecord` printed
-- it prints `overrun!!!` on every overrun even with -q -- and a full 64 KiB pipe
blocks `arecord` in a write to stderr, which is a hang of exactly this shape
reached by a different road. Measured on 2026-11-25 at one line per ninety minutes, so
not that morning's cause; but nothing bounded it. The FIRST line is kept, because
that is where ALSA reports why an open failed.

Implements: SR-026, LLR-1750; SR-041, LLR-1752.
"""

import queue
import subprocess
import threading
import time

END_EOF = "eof"
END_STALLED = "stalled"
END_STOPPED = "stopped"
END_CLOSED = "closed"

# How long a caller's wait for the next block lasts before it looks again at the
# stall clock and the stop flag. A quarter of a second bounds how late a stop or
# a stall is seen; it is not a latency on the audio, which arrives as it comes.
POLL_SECONDS = 0.25
# Blocks the pump may hold ahead of the caller. Small on purpose: a caller that
# falls this far behind is not going to catch up, and the alternative is samples
# held in memory nobody is reading. When it is full the pump waits, the pipe
# fills, and `arecord` reports an overrun, which is what happened before.
QUEUE_DEPTH = 8
# The stderr line kept for the caller is cut to this; ALSA's are far shorter.
STDERR_LINE_LIMIT = 240
# Bounded waits in close(): terminate, then kill, each given this long.
REAP_SECONDS = 2.0
THREAD_JOIN_SECONDS = 2.0


def _pump(stream, block_bytes, blocks, closed):
    """Read whole blocks from `stream` until EOF, a short read or close().

    Owns `stream` and closes it on the way out; nothing else may, because
    closing a buffered reader that another thread is blocked in waits for that
    read to finish. The None it leaves behind is the EOF marker.
    """
    try:
        while not closed.is_set():
            raw = stream.read(block_bytes)
            if not raw or len(raw) < block_bytes:
                break
            while not closed.is_set():
                try:
                    blocks.put(raw, timeout=POLL_SECONDS)
                    break
                except queue.Full:
                    continue
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except (OSError, ValueError):
            pass
        while not closed.is_set():
            try:
                blocks.put(None, timeout=POLL_SECONDS)
                break
            except queue.Full:
                continue


def _drain_stderr(stream, record):
    """Read the child's stderr for as long as it is open; keep the first line."""
    try:
        while True:
            line = stream.readline(STDERR_LINE_LIMIT)
            if not line:
                break
            text = line.decode("utf-8", "replace").strip()
            if text and record[0] is None:
                record[0] = text
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except (OSError, ValueError):
            pass


class ArecordStream:
    """A capture child and the blocks it delivers.

    Contract:
      Inputs:  argv: the full child command line (the caller names the PCM)
               block_bytes: the size of one block handed back by read_block
               stall_seconds: no block for this long ends a read as `stalled`
               popen / clock / poll_seconds: seams for the tests
      Outputs: read_block() -> one block of exactly `block_bytes`, or None with
               `end_reason` set to eof, stalled, stopped or closed
               close() -> the first line the child wrote to stderr, or None
      Raises:  nothing from open/read_block/close; a child that cannot be
               started is open() returning False with `open_error` set.
    Implements: SR-026, LLR-1750; SR-041, LLR-1752
    """

    def __init__(self, argv, block_bytes, stall_seconds, *, popen=subprocess.Popen,
                 clock=time.monotonic, poll_seconds=POLL_SECONDS):
        self.argv = list(argv)
        self.block_bytes = int(block_bytes)
        self.stall_seconds = float(stall_seconds)
        self._popen = popen
        self._clock = clock
        self._poll = poll_seconds
        self.process = None
        # Bumped on every successful open, so a consumer holding samples from
        # before a reopen can tell a different capture from a gap in this one.
        self.generation = 0
        self.end_reason = None
        self.open_error = None
        self.last_data = 0.0
        self._blocks = None
        self._closed = None
        self._pump = None
        self._drain = None
        # One holder per open, so a drain thread outliving its child can never
        # write into the next child's record.
        self._stderr = [None]

    @property
    def alive(self):
        return self.process is not None and self.process.poll() is None

    def open(self):
        """Start one child and its two reader threads. False if it would not start."""
        self.close()
        self.end_reason = None
        self.open_error = None
        self._stderr = [None]
        try:
            process = self._popen(self.argv, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE)
        except OSError as exc:
            self.open_error = exc
            return False
        self.process = process
        self.generation += 1
        self.last_data = self._clock()
        self._blocks = queue.Queue(maxsize=QUEUE_DEPTH)
        self._closed = threading.Event()
        self._pump = threading.Thread(
            target=_pump, args=(process.stdout, self.block_bytes, self._blocks,
                                self._closed),
            name="capture-pump", daemon=True)
        self._pump.start()
        if process.stderr is not None:
            self._drain = threading.Thread(target=_drain_stderr,
                                           args=(process.stderr, self._stderr),
                                           name="capture-stderr", daemon=True)
            self._drain.start()
        return True

    def read_block(self, stopping=None):
        """The next whole block, or None with `end_reason` saying why.

        `stopping` is an optional threading.Event looked at between waits, so a
        stop is seen within `poll_seconds` even while the child is silent.
        """
        blocks = self._blocks
        if self.process is None or blocks is None:
            self.end_reason = END_CLOSED
            return None
        while True:
            try:
                item = blocks.get(timeout=self._poll)
            except queue.Empty:
                if stopping is not None and stopping.is_set():
                    self.end_reason = END_STOPPED
                    return None
                if self._clock() - self.last_data >= self.stall_seconds:
                    self.end_reason = END_STALLED
                    return None
                continue
            if item is None:
                self.end_reason = END_EOF
                return None
            self.last_data = self._clock()
            return item

    def close(self):
        """End the child, bounded, always reap it, and drop what was buffered.

        TERMINATE FIRST. Reading the child's stderr before it has exited blocks
        on a live, silent pipe until the pipe has data or EOF -- forever, for a
        quiet capture -- which is the visualizer's review finding of 2026-09 and
        the reason the order here is fixed. The pipes are closed by the threads
        that read them; one is closed here only when no thread owns it and the
        child is known to have exited, so nothing here can block on a live pipe.
        """
        process, self.process = self.process, None
        closed, self._closed = self._closed, None
        pump, self._pump = self._pump, None
        drain, self._drain = self._drain, None
        blocks, self._blocks = self._blocks, None
        record = self._stderr
        if closed is not None:
            closed.set()
        if process is None:
            return None
        exited = False
        for step in (process.terminate, process.kill):
            try:
                step()
            except OSError:
                pass
            try:
                process.wait(timeout=REAP_SECONDS)
                exited = True
                break
            except subprocess.TimeoutExpired:
                continue
            except OSError:
                break
        for thread in (pump, drain):
            if thread is not None:
                thread.join(THREAD_JOIN_SECONDS)
        if exited and drain is None and process.stderr is not None:
            # No drain thread ever ran (a process handed in from outside): the
            # child has exited, so this read ends at EOF.
            try:
                text = process.stderr.read(2048).decode("utf-8", "replace").strip()
                if text and record[0] is None:
                    record[0] = text.splitlines()[0]
            except (OSError, ValueError):
                pass
        if exited:
            for owner, stream in ((pump, process.stdout), (drain, process.stderr)):
                if stream is not None and (owner is None or not owner.is_alive()):
                    try:
                        stream.close()
                    except (OSError, ValueError):
                        pass
        if blocks is not None:
            # Samples nobody will read are not kept.
            while True:
                try:
                    blocks.get_nowait()
                except queue.Empty:
                    break
        return record[0]
