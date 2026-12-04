"""Panel follow-up F7: the relay driver gives up less easily, and less often.

Verifies: TC-2385 (readback re-reads), TC-2386 (start backoff after the fast
window, and the settle before an open). Driven against the REAL
Lcus2SerialTransport.set_state and Lcus2Relay with fake reads, clocks and
device nodes, in the style of test_wall_amp_relay_reopen.py. What these cannot
show: the real board's reply timing, or how long a real CH340 node needs after
it appears. The physical check on the relay is the Owner's.
"""

import errno
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "stack" / "autoinstall" / "wall" / "panel-amp-trigger.py"


def load_module():
    spec = importlib.util.spec_from_file_location("panel_amp_trigger_f7", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def transport_with_replies(module, replies):
    """A real transport, unopened, whose status reads return `replies` in turn."""
    t = object.__new__(module.Lcus2SerialTransport)
    t.device, t.timeout, t.fd = "/dev/wall-amp-relay", 0.75, None
    t.sleeps, t.reads, t.writes = [], 0, []
    t.sleep = t.sleeps.append
    t._write_all = lambda payload, deadline: t.writes.append(payload)

    def read_status(deadline):
        t.reads += 1
        return {1: replies[min(t.reads, len(replies)) - 1], 2: False}

    t.read_status = read_status
    return t


# ── TC-2385: readback re-reads ───────────────────────────────────────────────
def test_a_readback_wrong_once_then_right_succeeds_tc2385():
    module = load_module()
    t = transport_with_replies(module, [False, True])
    t.set_state(1, True)
    assert t.reads == 2
    assert t.sleeps == [0.25, module.LCUS2_READBACK_RETRY_SECONDS]
    assert len(t.writes) == 1  # re-READ, never re-command


def test_a_readback_that_stays_wrong_still_fails_tc2385():
    module = load_module()
    t = transport_with_replies(module, [False])
    with pytest.raises(OSError) as exc:
        t.set_state(1, True)
    assert exc.value.errno == errno.EPROTO
    assert t.reads == 1 + module.LCUS2_READBACK_RETRIES == 3


def test_a_right_first_readback_waits_for_nothing_more_tc2385():
    module = load_module()
    t = transport_with_replies(module, [False])
    t.set_state(1, False)
    assert t.reads == 1 and t.sleeps == [0.25]


# ── TC-2386: backoff after the fast window ──────────────────────────────────
def test_starts_back_off_after_the_fast_window_and_cap_tc2386():
    module = load_module()
    late = 1000.0 + module.ACTUATOR_FAST_RETRY_WINDOW + 1.0
    beats = [module.retry_beat(late, 1000.0, n) for n in range(8)]
    assert beats == [5.0, 5.0, 10.0, 20.0, 40.0, 60.0, 60.0, 60.0]
    assert module.retry_beat(late, 1000.0, 10 ** 6) == module.ACTUATOR_BACKOFF_CAP_SECONDS


def test_the_fast_window_ignores_failures_tc2386():
    """The ten-second recovery budget depends on the one-second beat."""
    module = load_module()
    for n in (0, 1, 5, 50):
        assert module.retry_beat(1000.0 + 7.0, 1000.0, n) == module.ACTUATOR_FAST_RETRY_SECONDS


def test_a_success_resets_the_backoff_tc2386():
    module = load_module()
    late = 1000.0 + 60.0
    failures, attempts, now = 0, [], late
    outcomes = [False, False, False, True, False]
    for ok in outcomes:
        attempts.append(now)
        failures = 0 if ok else failures + 1
        now += module.retry_beat(now, 1000.0, failures)
    gaps = [b - a for a, b in zip(attempts, attempts[1:])]
    assert gaps == [5.0, 10.0, 20.0, 5.0]


def test_the_main_loop_backs_off_only_starts_tc2386():
    """The OFF reconcile keeps the flat beat; starts and restarts take the backoff."""
    src = MODULE_PATH.read_text(encoding="utf-8")
    assert "beat = retry_beat(now, started_at)\n" in src
    assert "start_beat = retry_beat(now, started_at, start_failures)" in src
    assert src.count("maintain_relay(now, start_beat)") == 2
    assert "if now - last_actuator_attempt >= start_beat:" in src
    assert src.count("start_failures = 0\n") == 3  # the initial value and both successes


# ── TC-2386: the settle before an open ──────────────────────────────────────
class Node:
    def __init__(self, ctime=None):
        self.ctime = ctime

    def stat(self, path):
        if self.ctime is None:
            raise FileNotFoundError(errno.ENOENT, "absent", path)
        return SimpleNamespace(st_ctime=self.ctime)


def relay_with(module, node, wall=1000.0, settle=0.5):
    events = []

    class Transport:
        def set_state(self, channel, enabled):
            events.append(("set", enabled))

        def close(self):
            pass

    def factory(device, baud, timeout):
        events.append(("open",))
        return Transport()

    relay = module.Lcus2Relay("/dev/wall-amp-relay", channel=1, transport_factory=factory,
                              settle_seconds=settle, stat=node.stat,
                              wallclock=lambda: wall, sleep=lambda s: events.append(("sleep", s)))
    return relay, events


def test_no_open_happens_before_a_new_node_has_settled_tc2386():
    module = load_module()
    relay, events = relay_with(module, Node(ctime=1000.0 - 0.1))
    assert relay.start()
    assert events[0] == ("sleep", pytest.approx(0.4))
    assert events[1] == ("open",)
    assert events[2:] == [("set", False), ("set", True)]  # SR-026: OFF before ON


def test_ensure_off_settles_a_new_node_too_tc2386():
    module = load_module()
    relay, events = relay_with(module, Node(ctime=1000.0 - 0.2))
    assert relay.ensure_off()
    assert events[0] == ("sleep", pytest.approx(0.3)) and events[1] == ("open",)


@pytest.mark.parametrize("node", [Node(ctime=1000.0 - 30.0), Node(ctime=None)],
                         ids=["settled node", "absent node"])
def test_a_settled_or_absent_node_waits_for_nothing_tc2386(node):
    module = load_module()
    relay, events = relay_with(module, node)
    relay.start()
    assert not [e for e in events if e[0] == "sleep"]
    assert events[0] == ("open",)


def test_the_settle_fits_the_ten_second_budget_tc2386():
    """Relay absent at start and back at 7 s: settle, attack, still inside 10 s."""
    module = load_module()
    gave_up_at = module.RELAY_WAIT_SECONDS
    beat = module.retry_beat(gave_up_at, 0.0)
    first_after_return = gave_up_at
    while first_after_return < 7.0:
        first_after_return += beat
    assert first_after_return + module.RELAY_SETTLE_SECONDS + module.ATTACK_SECONDS < 10.0
