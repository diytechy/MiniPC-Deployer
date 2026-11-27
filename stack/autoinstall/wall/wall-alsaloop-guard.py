#!/usr/bin/env python3
"""Run alsaloop with a BOUNDED recover loop.

WHY THIS EXISTS (measured on the panel 2026-09-13, Owner item 25): the USB
hub was moved to another port. The kernel re-enumerated the ICUSBAUDIO7D with
the same card id, udev recreated /dev/wall-amp-relay and wall-line-in came
back by itself -- but the long-running alsaloop in wall-kiosk-loop kept its
handle on the OLD device instance and printed

    unable to prepare slave

forever. alsaloop's recover path never gives up and never exits, so
`Restart=always` never fires: from systemd's point of view the unit is
perfectly healthy while no audio moves at all. Only a hand-run
`systemctl restart` recovered it.

This wrapper turns that silent wedge into an exit. It runs alsaloop as a
child, mirrors every line the child writes to the journal unchanged, and
counts the lines that mean "the stream is broken". It kills the child and
exits non-zero -- which is what `Restart=always` is waiting for -- on either
of two bounds: more than --max-errors of those lines inside a --window second
sliding window (the flood), or errors arriving with no clean window-long gap
for --sustain seconds (the slow wedge, which no rate cap can see, because an
alsaloop that is broken forever but complains once a second keeps any
sensible rate under the cap while carrying no audio at all).

It is deliberately dumb: no parsing of ALSA state, no reopen logic of its
own. The unit's Restart= is the recovery mechanism, and the device binding
(BindsTo= on the adapter's udev alias, see 90-wall-audio-adapter.rules) is
what handles the case where the adapter is gone rather than merely confused.

Exit codes: the child's own exit code when it exits by itself, 1 when the
error cap or spin detector trips, and 2 for a usage error.

--respawn (opt-in, wall-spdif-in only, 2026-10-16) moves the restart INTO the
guard. Measured that evening: systemd's restart counter never resets after a
healthy run -- only a manual start or a reboot clears it -- so the unit's
2 s -> 120 s ramp, meant for a sleeping desktop, climbed once and then charged
every later glitch the full ceiling. A crash at 20:22:16 after seventeen clean
minutes sat silent for 104 s. In respawn mode the guard relaunches the child
itself: --respawn-delays[0] after any run that lasted --healthy-after seconds,
and walks up the schedule only while relaunches keep failing fast. It exits
only when systemd stops it (0) or the child cannot be executed at all (1), so
the unit's own Restart= stays the backstop for a guard that cannot work.

SPIN DETECTION (measured on the panel 2026-11-25, every supervised alsaloop).
After a resume from S3 the relaunched wall-spdif-in alsaloop sat in a userspace
poll() spin for 13 hours: state R, ~78% of a core under SCHED_RR, 66,688 poll
calls in 2 s, no sample moved and NOTHING printed -- so neither an exit nor an
error line ever reached this guard. A monitor thread now samples the child's
/proc/<pid>/stat CPU time and /proc/<pid>/status voluntary_ctxt_switches once a
second; when over --spin-seconds (default 10, 0 disables) the CPU time grew by
at least 75% of wall time AND the voluntary switches did not increase at all,
the child is killed (SIGTERM, then SIGKILL after a grace) and the guard takes
exactly the path it takes for a tripped error cap: run_child returns 1, which
under --respawn feeds the existing Backoff and otherwise exits non-zero for
systemd. Both conditions are required: a busy child that still sleeps makes
voluntary switches, and a blocked child uses no CPU. An unreadable or vanished
/proc entry is never a spin.
"""

import argparse
import collections
import math
import os
import re
import signal
import subprocess
import sys
import threading
import time

# Every one of these means "this stream is not carrying audio any more".
# `unable to prepare slave` is the measured one; the rest are the neighbouring
# messages alsaloop emits from the same recover path, included so that a
# different flavour of the same wedge is not missed.
ERROR_PATTERN = re.compile(
    r"unable to prepare|prepare slave|read/write error|xrun|"
    r"poll failed|no such device|input/output error|broken pipe|"
    r"device or resource busy|resource temporarily unavailable|"
    r"unable to (start|recover|open)|error:",
    re.IGNORECASE)

DEFAULT_MAX_ERRORS = 20
DEFAULT_WINDOW = 10.0
DEFAULT_SUSTAIN = 30.0
DEFAULT_RESPAWN_DELAYS = (1.0, 2.0, 4.0, 8.0, 16.0, 30.0)
DEFAULT_HEALTHY_AFTER = 20.0
DEFAULT_SPIN_SECONDS = 10.0
# Allow for the scheduler throttling the observed spin to about 78% of a core.
SPIN_MIN_CPU_FRACTION = 0.75
SPIN_SAMPLE_INTERVAL = 1.0
SPIN_KILL_GRACE = 3.0
try:
    CLOCK_TICKS = os.sysconf("SC_CLK_TCK")
except (AttributeError, ValueError, OSError):
    CLOCK_TICKS = 100  # Windows build host; the panel always has sysconf


class ErrorWindow:
    """A sliding window of error timestamps, with a rate cap AND a duration cap.

    `record` returns True when either bound is exceeded:

    * more than `max_errors` error lines inside the last `window` seconds --
      the flood, which is what the measured wedge looks like; or
    * errors arriving without a clean `window`-second gap for longer than
      `sustain` seconds -- the SLOW wedge. A rate cap alone cannot see that
      one: an alsaloop broken forever but printing once a second keeps the
      window under any sensible cap and runs silent indefinitely, which is
      precisely the active-but-no-audio state this file exists to end.

    A clean gap of `window` seconds is what resets the streak, so ordinary
    isolated xruns never accumulate towards either bound.
    """

    def __init__(self, max_errors=DEFAULT_MAX_ERRORS, window=DEFAULT_WINDOW,
                 sustain=DEFAULT_SUSTAIN, monotonic=time.monotonic):
        if max_errors < 1:
            raise ValueError("max_errors must be at least 1")
        if window <= 0:
            raise ValueError("window must be positive")
        if sustain <= 0:
            raise ValueError("sustain must be positive")
        self.max_errors = max_errors
        self.window = window
        self.sustain = sustain
        self.monotonic = monotonic
        self._times = collections.deque()
        self._streak_start = None
        self.reason = ""

    def __len__(self):
        return len(self._times)

    def record(self, now=None):
        now = self.monotonic() if now is None else now
        # Prune BEFORE appending, so an empty deque here really does mean "no
        # error for a whole window" and the streak can be restarted.
        # >= , not >: the contract says a clean gap of `window` seconds resets
        # the streak, and an exactly-window gap is a clean gap (terra).
        while self._times and now - self._times[0] >= self.window:
            self._times.popleft()
        if not self._times:
            self._streak_start = now
        self._times.append(now)
        if len(self._times) > self.max_errors:
            self.reason = ("%d stream errors in %.0fs"
                           % (len(self._times), self.window))
            return True
        if now - self._streak_start >= self.sustain:
            self.reason = ("stream errors unbroken for %.0fs"
                           % (now - self._streak_start))
            return True
        return False


def read_cpu_ticks(pid):
    """Return utime + stime in clock ticks for an integer PID, or None on read failure.

    Implements: SR-082, LLR-1761
    """
    try:
        with open("/proc/%d/stat" % pid, "r", encoding="utf-8",
                  errors="replace") as handle:
            text = handle.read()
        # comm may contain spaces and parentheses; the fields start after the
        # LAST ')'. In that remainder state is [0], utime [11], stime [12].
        fields = text[text.rindex(")") + 1:].split()
        return int(fields[11]) + int(fields[12])
    except (OSError, ValueError, IndexError):
        return None


def read_voluntary_switches(pid):
    """Return the voluntary switch count for an integer PID, or None on read failure.

    Implements: SR-082, LLR-1761
    """
    try:
        with open("/proc/%d/status" % pid, "r", encoding="utf-8",
                  errors="replace") as handle:
            for line in handle:
                if line.startswith("voluntary_ctxt_switches:"):
                    return int(line.split(":", 1)[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


class SpinDetector:
    """Spots a child that burns CPU in a loop that never blocks.

    Use one detector per child. `seconds` is a finite, nonnegative duration
    (0 disables sampling), `min_cpu` is a fraction of one core, and `ticks`
    is the number of CPU ticks per second (defaults to SC_CLK_TCK).

    Implements: SR-082, LLR-1760
    """

    def __init__(self, seconds=DEFAULT_SPIN_SECONDS,
                 min_cpu=SPIN_MIN_CPU_FRACTION, ticks=None,
                 read_cpu=read_cpu_ticks, read_switches=read_voluntary_switches,
                 monotonic=time.monotonic):
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError("spin-seconds must be finite and nonnegative")
        self.seconds = seconds
        self.min_cpu = min_cpu
        self.ticks = ticks or CLOCK_TICKS
        self.read_cpu = read_cpu
        self.read_switches = read_switches
        self.monotonic = monotonic
        self._samples = collections.deque()
        self.reason = ""

    def sample(self, pid, now=None):
        """Test one PID sample at monotonic time `now` (seconds, optional).

        Return True only for sustained CPU use with frozen voluntary switches.
        Failed reads and counter resets discard prior samples.

        Implements: SR-082, LLR-1760
        """
        self.reason = ""
        if self.seconds == 0:
            return False
        now = self.monotonic() if now is None else now
        try:
            cpu = self.read_cpu(pid)
            switches = self.read_switches(pid)
        except Exception:  # noqa: BLE001 - never let the diagnostic crash
            cpu = switches = None
        if cpu is None or switches is None:
            self._samples.clear()
            return False
        if self._samples:
            _, previous_cpu, previous_switches = self._samples[-1]
            if cpu < previous_cpu or switches < previous_switches:
                self._samples.clear()
        self._samples.append((now, cpu, switches))
        # Keep exactly one sample at or before the window start as the anchor.
        while len(self._samples) >= 2 and self._samples[1][0] <= now - self.seconds:
            self._samples.popleft()
        first = self._samples[0]
        elapsed = now - first[0]
        if elapsed < self.seconds:
            return False
        used = (cpu - first[1]) / float(self.ticks)
        if used >= self.min_cpu * elapsed and switches == first[2]:
            self.reason = ("cpu %.0f%% over %.0fs, 0 voluntary switches"
                           % (100.0 * used / elapsed, elapsed))
            return True
        return False


def monitor_spin(child, detector, done, spun, interval=SPIN_SAMPLE_INTERVAL,
                 grace=SPIN_KILL_GRACE):
    """Sample a Popen child every `interval` seconds until `done` is set.

    On a spin, set the `spun` event, send SIGTERM, then allow `grace` seconds
    before SIGKILL. The run_child thread owns the final wait and exit status.

    Implements: SR-082, LLR-1762
    """
    while not done.wait(interval):
        if child.poll() is not None:
            return
        if not detector.sample(child.pid):
            continue
        if done.is_set() or child.poll() is not None:
            return
        spun.set()
        log("alsaloop pid %d spinning (%s); killing"
            % (child.pid, detector.reason))
        try:
            child.terminate()
        except OSError:
            pass
        if not done.wait(grace) and child.poll() is None:
            try:
                child.kill()
            except OSError:
                pass
        return


class Backoff:
    """The respawn schedule: ramp on fast failures, reset after a healthy run.

    `next_delay(ran_for)` is called once per child exit with how long that
    child ran. A run of at least `healthy_after` seconds puts the schedule back
    at its first step -- the property systemd's RestartSteps lacks -- so a
    glitch after a long clean stretch costs delays[0], however many failures
    came before it. Consecutive short runs walk up the schedule and stay on its
    last step, which is the patience a sleeping desktop needs.
    """

    def __init__(self, delays=DEFAULT_RESPAWN_DELAYS,
                 healthy_after=DEFAULT_HEALTHY_AFTER):
        delays = tuple(float(d) for d in delays)
        if not delays:
            raise ValueError("respawn delays must not be empty")
        if any(d < 0 for d in delays):
            raise ValueError("respawn delays must not be negative")
        if healthy_after <= 0:
            raise ValueError("healthy-after must be positive")
        self.delays = delays
        self.healthy_after = healthy_after
        self._step = 0

    def next_delay(self, ran_for):
        if ran_for >= self.healthy_after:
            self._step = 0
        delay = self.delays[self._step]
        self._step = min(self._step + 1, len(self.delays) - 1)
        return delay


def parse_delays(text):
    try:
        return tuple(float(part) for part in text.split(",") if part.strip())
    except ValueError:
        raise argparse.ArgumentTypeError(
            "expected comma-separated seconds, got %r" % text)


def is_error_line(line):
    return bool(ERROR_PATTERN.search(line))


def log(message):
    sys.stderr.write("wall-alsaloop-guard: %s\n" % message)
    sys.stderr.flush()


def watch(lines, window, echo=None):
    """Consume child output; return True if the error cap tripped.

    `lines` is any iterable of str. Kept separate from process handling so the
    cap is testable without ALSA, without a child and without a clock.
    """
    echo = echo or (lambda text: None)
    for line in lines:
        line = line.rstrip("\n")
        echo(line)
        if is_error_line(line) and window.record():
            log("alsaloop: %s -- the recover loop is wedged; exiting so the "
                "unit restarts" % window.reason)
            return True
    return False


class CannotStart(Exception):
    """The child could not be executed at all -- not a stream fault."""


def echo_line(text):
    sys.stderr.write(text + "\n")
    sys.stderr.flush()


def run_child(command, window, holder, stop=None, spin_seconds=0,
              spin_interval=SPIN_SAMPLE_INTERVAL, spin_factory=SpinDetector):
    """Run one child to completion under `window`; return the guard's code.

    `holder` is a one-element list the signal handler reads, so a SIGTERM
    reaches whichever child is current. `spin_seconds` sets the spin window
    (0 disables it). Raises CannotStart when the command cannot be executed.

    Implements: SR-082, LLR-1136, LLR-1762
    """
    detector = spin_factory(spin_seconds) if spin_seconds else None
    try:
        # stderr is merged into stdout so a message is caught wherever alsaloop
        # chose to print it; both are line-consumed here and re-emitted, so the
        # journal reads exactly as it did before this wrapper existed.
        child = subprocess.Popen(command, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT)
    except OSError as exc:
        raise CannotStart("cannot start %s: %s" % (command[0], exc))
    holder[0] = child
    done = threading.Event()
    spun = threading.Event()
    monitor = None
    try:
        # A stop that landed between Popen and the holder assignment found no
        # child to forward to; deliver it now rather than run a full stream.
        if stop is not None and stop.is_set():
            child.terminate()

        if detector is not None:
            monitor = threading.Thread(
                target=monitor_spin, daemon=True,
                args=(child, detector, done, spun, spin_interval))
            monitor.start()

        stream = (line.decode("utf-8", "replace") for line in child.stdout)
        tripped = watch(stream, window, echo_line)

        if tripped:
            done.set()
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            return 1

        code = child.wait()
        if spun.is_set():
            # Killed by the monitor: same code as a tripped cap, so --respawn
            # backs off and relaunches and otherwise systemd restarts the unit.
            return 1
        if code < 0:
            log("alsaloop was killed by signal %d" % -code)
            return 128 + -code
        if code != 0:
            log("alsaloop exited %d" % code)
        return code
    finally:
        done.set()
        if monitor is not None:
            monitor.join(timeout=SPIN_KILL_GRACE + 2)
        child.stdout.close()
        holder[0] = None


def supervise(run_once, backoff, stop, monotonic=time.monotonic):
    """Relaunch `run_once` until `stop` is set; return 0 when it is.

    `run_once()` runs one child and returns its code; `stop` is a
    threading.Event whose wait() doubles as the interruptible sleep, so a
    `systemctl stop` during a backoff ends the guard at once. Kept free of
    processes and ALSA so the schedule is testable with fakes.
    """
    while not stop.is_set():
        started = monotonic()
        code = run_once()
        ran_for = monotonic() - started
        if stop.is_set():
            break
        delay = backoff.next_delay(ran_for)
        log("alsaloop ended (code %s) after %.1fs; relaunching in %gs"
            % (code, ran_for, delay))
        if stop.wait(delay):
            break
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        description="run alsaloop with a bounded recover loop")
    parser.add_argument("--max-errors", type=int, default=DEFAULT_MAX_ERRORS)
    parser.add_argument("--window", type=float, default=DEFAULT_WINDOW)
    # The second bound: errors with no clean window-long gap for this long.
    parser.add_argument("--sustain", type=float, default=DEFAULT_SUSTAIN)
    # Opt-in: relaunch the child here instead of exiting to systemd.
    parser.add_argument("--respawn", action="store_true")
    parser.add_argument("--respawn-delays", type=parse_delays,
                        default=DEFAULT_RESPAWN_DELAYS)
    parser.add_argument("--healthy-after", type=float,
                        default=DEFAULT_HEALTHY_AFTER)
    parser.add_argument("--spin-seconds", type=float,
                        default=DEFAULT_SPIN_SECONDS,
                        help="spin detection window in seconds (default: %(default)s, 0 disables)")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    return parser


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    parser = build_parser()
    args = parser.parse_args(argv)

    command = args.command
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        parser.error("no command given")
    try:
        ErrorWindow(args.max_errors, args.window, args.sustain)
        backoff = Backoff(args.respawn_delays, args.healthy_after)
        SpinDetector(args.spin_seconds)
    except ValueError as exc:
        parser.error(str(exc))

    def new_window():
        return ErrorWindow(args.max_errors, args.window, args.sustain)

    holder = [None]
    stop = threading.Event()

    # A SIGTERM from systemd must reach alsaloop, not just this wrapper:
    # otherwise `systemctl stop` leaves the child holding the PCM until the
    # stop timeout kills the cgroup, which is exactly the stale-handle problem
    # this file is about. In respawn mode it also ends the relaunch loop.
    def forward(signum, _frame):
        stop.set()
        child = holder[0]
        if child is not None:
            try:
                child.send_signal(signum)
            except OSError:
                pass

    # SIGHUP by name, because the Windows build host used for the unit tests has
    # no such signal and importing this file must not depend on the platform.
    for name in ("SIGTERM", "SIGINT", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, forward)
            except (ValueError, OSError):
                pass

    try:
        if not args.respawn:
            return run_child(command, new_window(), holder, stop,
                             spin_seconds=args.spin_seconds)
        # A fresh window per child: the previous child's errors say nothing
        # about the new one's stream.
        return supervise(
            lambda: run_child(command, new_window(), holder, stop,
                              spin_seconds=args.spin_seconds),
            backoff, stop)
    except CannotStart as exc:
        log(str(exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
