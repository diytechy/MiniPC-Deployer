"""Sleep B, the image half: admission rules, holds, the `sleep` verb, the units.

HomeHub docs/SLEEP_B_DESIGN_v5_2026-11-11.md sections 4, 5, 7 and 12 (image
tests). The executor itself (`wall-sleep.sh night-sleep`, `resumed`, the clock
edges and the wake arms) is asserted on its artifacts by
stack/autoinstall/wall/tests/night-sleep.test.sh; this file covers the pure
rules, the root helper's verb through its seams, and the structure of the
units and of firstboot. Pure: no panel, no systemd, no /proc needed (the SSH
probe reads a fake /proc tree).

Implements tests: TC-1880..TC-1905.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WALL = ROOT / "stack/autoinstall/wall"
sys.path.insert(0, str(WALL))
import wall_night_admission as ADM  # noqa: E402  (imported the way the helper imports it)

import importlib.util  # noqa: E402


def load(filename, name):
    spec = importlib.util.spec_from_file_location(name, WALL / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SETUP = load("wall-local-setup.py", "wall_local_setup_night")
BASH = shutil.which("bash")
needs_bash = pytest.mark.skipif(BASH is None, reason="needs bash")


def local(y, mo, d, h, mi, s=0):
    """Epoch of a LOCAL wall-clock time on this machine (whatever its zone)."""
    return int(time.mktime((y, mo, d, h, mi, s, 0, 0, -1)))


def settings(**env):
    return ADM.Settings({key: str(value) for key, value in env.items()})


# ── TC-1880: the knobs as every reader applies them (LLR-1620) ──────────────
@pytest.mark.smoke
@pytest.mark.parametrize("raw, mode", [(None, "observe"), ("", "observe"), ("observe", "observe"),
                                       ("suspend", "suspend"), ("off", "off"),
                                       ("Suspend", "off"), ("sometimes", "off")])
def test_tc1880_night_sleep_absent_is_observe_and_junk_is_off(raw, mode):
    assert ADM.resolve_mode(raw)[0] == mode
    assert (ADM.resolve_mode(raw)[1] is None) == (raw in (None, "", "observe", "suspend", "off"))


@pytest.mark.parametrize("raw, minutes, warned", [
    (None, 60, False), ("", 60, False), ("60", 60, False), ("5", 5, False), ("600", 600, False),
    ("4", 60, True), ("601", 60, True), ("0600", 60, True), ("6O", 60, True), ("-5", 60, True)])
def test_tc1880_absence_minutes_never_fall_to_the_floor(raw, minutes, warned):
    value, warning = ADM.resolve_absence_minutes(raw)
    assert value == minutes and (warning is not None) == warned


def test_tc1880_todays_live_keys_resolve_to_observe_and_sixty(tmp_path):
    # The live wall.env as it stood when the design was written (no NIGHT_SLEEP,
    # no minutes) and as R0 left it: both are note-only nights, an hour.
    for text in ("SLEEP_MODE=suspend\nSLEEP_END=06:45\n",
                 "SLEEP_MODE=suspend\nSLEEP_END=06:55\nNIGHT_SLEEP=observe\nWALL_NIGHT_ABSENCE_MIN=60\n"):
        path = tmp_path / "wall.env"
        path.write_text(text, encoding="utf-8")
        loaded = ADM.load_settings(path)
        assert (loaded.mode, loaded.absence_min, loaded.warnings) == ("observe", 60, [])
    assert ADM.load_settings(tmp_path / "missing.env").mode == "observe"


def test_tc1880_env_parsing_matches_load_env_file():
    env = ADM.parse_env('NIGHT_SLEEP="suspend"\n# NIGHT_SLEEP=off\nSLEEP_END=06:55 # morning\n'
                        "WALL_X='a b'\nBAD KEY=1\nPW=a$$b\n")
    assert env == {"NIGHT_SLEEP": "suspend", "SLEEP_END": "06:55", "WALL_X": "a b", "PW": "a$b"}


# ── TC-1881: the window, its end and the admission margin (LLR-1621) ────────
@pytest.mark.smoke
def test_tc1881_the_window_wraps_midnight_and_a_bad_bound_is_empty():
    start, end = 22 * 60, 6 * 60 + 55
    assert ADM.in_window(22 * 60, start, end) and ADM.in_window(1 * 60, start, end)
    assert ADM.in_window(6 * 60 + 54, start, end)
    assert not ADM.in_window(6 * 60 + 55, start, end) and not ADM.in_window(21 * 60 + 59, start, end)
    assert not ADM.in_window(23 * 60, None, end) and not ADM.in_window(1, 5, 5)
    assert ADM.in_window(10, 5, 20) and not ADM.in_window(20, 5, 20)


def test_tc1881_the_target_is_the_end_of_the_current_window():
    end = 6 * 60 + 55
    assert ADM.window_end_epoch(local(2026, 11, 20, 23, 0), end) == local(2026, 11, 21, 6, 55)
    assert ADM.window_end_epoch(local(2026, 11, 21, 1, 0), end) == local(2026, 11, 21, 6, 55)
    # Exactly at the end, the NEXT one: the current window has closed.
    assert ADM.window_end_epoch(local(2026, 11, 21, 6, 55), end) == local(2026, 11, 22, 6, 55)


def test_tc1881_the_target_is_a_wall_clock_time_across_a_dst_change():
    target = ADM.window_end_epoch(local(2026, 10, 31, 23, 0), 6 * 60 + 55)
    assert time.localtime(target)[:5] == (2026, 11, 1, 6, 55)


@pytest.mark.smoke
@pytest.mark.parametrize("when, env, reason", [
    ((2026, 11, 20, 23, 0), {"NIGHT_SLEEP": "off"}, "night-sleep-off"),
    ((2026, 11, 20, 23, 0), {"NIGHT_SLEEP": "junk"}, "night-sleep-off"),
    ((2026, 11, 20, 23, 0), {"NIGHT_SLEEP": "suspend", "SLEEP_RTC_WAKE": "false"}, "rtc-wake-disabled"),
    ((2026, 11, 20, 23, 0), {"NIGHT_SLEEP": "observe", "SLEEP_RTC_WAKE": "false"}, None),
    ((2026, 11, 20, 21, 59), {"NIGHT_SLEEP": "suspend"}, "outside-window"),
    ((2026, 11, 21, 6, 55), {"NIGHT_SLEEP": "suspend"}, "outside-window"),
    ((2026, 11, 21, 6, 46), {"NIGHT_SLEEP": "suspend"}, "too-close-to-wake"),
    ((2026, 11, 21, 6, 45), {"NIGHT_SLEEP": "suspend"}, None),
    ((2026, 11, 20, 22, 0), {"NIGHT_SLEEP": "suspend"}, None),
])
def test_tc1881_clock_refusals_in_order(when, env, reason):
    assert ADM.clock_refusal(settings(**env), local(*when)) == reason


# ── TC-1882: one clock (LLR-1622, LLR-1623) ─────────────────────────────────
@pytest.mark.smoke
@pytest.mark.parametrize("text, expected", [("1000\n", 1000), ("1000", 1000), (" 999 ", 999),
                                            ("1000.7", 1000), ("1001", None), ("", None),
                                            ("1e3", None), ("-5", None), ("12a", None)])
def test_tc1882_a_stamp_is_uptime_seconds_and_a_future_one_is_absent(text, expected):
    assert ADM.parse_stamp(text, 1000) == expected


def test_tc1882_stamps_are_written_atomically_as_contents(tmp_path):
    target = tmp_path / "sleep-requested"
    target.write_text("5\n")
    ADM.write_stamp(target, 12345)
    assert target.read_text() == "12345\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["sleep-requested"]  # no temp left


@pytest.mark.parametrize("age, reason", [(3599, "resumed-recently"), (3600, None)])
def test_tc1882_the_hour_boundary_is_5959_versus_6000(age, reason):
    stamps = {"last-resume": 10000 - age}
    assert ADM.stamp_refusal(settings(), 10000, stamps) == reason


@pytest.mark.smoke
def test_tc1882_resume_wake_control_refusals_in_order():
    s = settings(WALL_NIGHT_ABSENCE_MIN=60)
    young = 10000 - 60
    assert ADM.stamp_refusal(s, 10000, {"last-resume": young, "last-wake": young,
                                        "control-activity": young}) == "resumed-recently"
    assert ADM.stamp_refusal(s, 10000, {"last-wake": young, "control-activity": young}) == "woken-recently"
    assert ADM.stamp_refusal(s, 10000, {"control-activity": young}) == "control-recent"
    assert ADM.stamp_refusal(s, 10000, {"control-activity": None, "last-wake": 1}) is None


def test_tc1882_the_test_clock_shift_needs_the_test_root(tmp_path, monkeypatch):
    # The hermetic suite's PANEL_POWER_TEST_UPTIME_SHIFT applies only beside
    # PANEL_POWER_TEST_ROOT, which production never sets.
    uptime = tmp_path / "uptime"
    uptime.write_text("1234.56 99.0\n")
    monkeypatch.setenv("PANEL_POWER_TEST_UPTIME_SHIFT", "100000")
    monkeypatch.delenv("PANEL_POWER_TEST_ROOT", raising=False)
    assert ADM.read_uptime(str(uptime)) == 1234
    monkeypatch.setenv("PANEL_POWER_TEST_ROOT", str(tmp_path))
    assert ADM.read_uptime(str(uptime)) == 101234
    monkeypatch.setenv("PANEL_POWER_TEST_UPTIME_SHIFT", "junk")
    assert ADM.read_uptime(str(uptime)) == 1234


def test_tc1918_a_test_root_of_slash_is_refused(tmp_path, monkeypatch):
    # Sol, fix round 2: a root that resolves to / is not a sandbox.
    uptime = tmp_path / "uptime"
    uptime.write_text("1234.56 99.0\n")
    monkeypatch.setenv("PANEL_POWER_TEST_UPTIME_SHIFT", "100000")
    climb = os.path.join(str(tmp_path), *[".."] * len(tmp_path.parts))   # tmp_path/../.. up to /
    for root in (os.sep, os.sep + ".", climb):
        monkeypatch.setenv("PANEL_POWER_TEST_ROOT", root)
        with pytest.raises(ValueError, match="resolves to /"):
            ADM.test_root()
        with pytest.raises(ValueError, match="resolves to /"):
            ADM.read_uptime(str(uptime))
    monkeypatch.setenv("PANEL_POWER_TEST_ROOT", str(tmp_path))
    assert ADM.test_root() == str(tmp_path)
    # The command line turns it into exit 2, which wall-sleep.sh reads as
    # "do not suspend".
    done = subprocess.run([sys.executable, str(WALL / "wall_night_admission.py"), "--window"],
                          capture_output=True, text=True, timeout=60,
                          env=dict(os.environ, PANEL_POWER_TEST_ROOT=os.sep))
    assert done.returncode == 2 and "resolves to /" in done.stderr


def test_tc1918_the_helper_refuses_sleep_under_a_root_of_slash(monkeypatch):
    monkeypatch.setenv("PANEL_POWER_TEST_ROOT", os.sep)
    with pytest.raises(SETUP.Refused, match="^sleep-unavailable$"):
        SETUP.Helper().sleep({})


def test_tc1882_read_stamps_reads_the_control_stamp_from_the_renderer_dir(tmp_path):
    paths = ADM.Paths(str(tmp_path))
    paths.run_dir.mkdir(parents=True)
    paths.control_activity.parent.mkdir(parents=True)
    paths.control_activity.write_text("900\n")
    (paths.run_dir / "last-wake").write_text("2000\n")   # from before a reboot
    stamps = ADM.read_stamps(paths, 1000)
    assert stamps["control-activity"] == 900 and stamps["last-wake"] is None


# ── TC-1883: presence as root reads it (LLR-1626) ───────────────────────────
def observable_status(**override):
    status = {"protocolVersion": 4,
              "effectiveConfig": {"cameraEnabled": True, "presenceFace": False, "presenceMotion": True},
              "models": {"ready": False},
              "camera": {"available": True, "configured": True, "health": "capturing"}}
    status.update(override)
    return status


@pytest.mark.smoke
def test_tc1883_presence_observable_mirrors_the_shell():
    assert ADM.presence_observable(observable_status())
    assert ADM.presence_observable(observable_status(protocolVersion=5))      # a floor, not ==
    assert ADM.presence_observable(observable_status(camera={"available": True, "configured": True,
                                                             "health": "idle"}))
    for broken in (observable_status(protocolVersion=3),
                   observable_status(effectiveConfig={"cameraEnabled": False, "presenceMotion": True}),
                   observable_status(effectiveConfig={"cameraEnabled": True}),
                   observable_status(effectiveConfig={"cameraEnabled": True, "presenceFace": True}),
                   observable_status(camera={"available": True, "configured": True, "health": "disabled"}),
                   observable_status(camera={"available": False, "configured": True, "health": "idle"}),
                   None, {}):
        assert not ADM.presence_observable(broken)
    face = observable_status(effectiveConfig={"cameraEnabled": True, "presenceFace": True},
                             models={"ready": True})
    assert ADM.presence_observable(face)


@pytest.mark.parametrize("reading, fresh", [
    ({"state": "positive", "observedAt": 9900, "ttlMs": 3000}, True),
    ({"state": "positive", "observedAt": 6000, "ttlMs": 3000}, False),
    ({"state": "positive", "observedAt": 10100, "ttlMs": 3000}, False),
    ({"state": "unknown", "observedAt": 9900, "ttlMs": 3000}, False),
    ({"state": "negative", "observedAt": 9900, "ttlMs": 3000}, False),
    ({"state": "positive", "observedAt": float("nan"), "ttlMs": 3000}, False),
    (None, False)])
def test_tc1883_only_a_fresh_positive_is_presence(reading, fresh):
    assert ADM.presence_fresh({"presence": reading}, 10000) is fresh


def test_tc1883_an_unreachable_sensor_service_reads_as_none(tmp_path):
    assert ADM.read_sensor_status(str(tmp_path / "nothing.sock"), timeout=0.2) is None


# ── TC-1884: the music hold (LLR-1627) ──────────────────────────────────────
def music(tmp_path, *, sleeps=False, output="speaker", mode="bus", valid=True, active=True, age=1.0,
          mode_file=True, telemetry=True):
    paths = ADM.Paths(str(tmp_path))
    paths.audio_state.parent.mkdir(parents=True, exist_ok=True)
    paths.audio_state.write_text(json.dumps({"output": output, "speaker_sleeps_with_screen": sleeps}))
    if mode_file:
        paths.audio_mode.write_text(mode + "\n")
    paths.bus_telemetry.parent.mkdir(parents=True, exist_ok=True)
    if telemetry:
        paths.bus_telemetry.write_text(json.dumps({"schema": 1, "valid": valid, "active": active}))
        stamp = time.time() - age
        os.utime(paths.bus_telemetry, (stamp, stamp))
    return paths


@pytest.mark.smoke
def test_tc1884_music_holds_only_with_every_condition(tmp_path):
    assert ADM.music_hold(music(tmp_path / "all"), time.time())


@pytest.mark.parametrize("change", [{"sleeps": True}, {"output": "builtin"}, {"output": "headset"},
                                    {"mode": "trigger"}, {"mode": "panel"}, {"mode_file": False},
                                    {"valid": False}, {"active": False}, {"age": 6.0},
                                    {"telemetry": False}])
def test_tc1884_each_condition_false_in_turn_does_not_hold(tmp_path, change):
    assert not ADM.music_hold(music(tmp_path, **change), time.time())


# ── TC-1885: the release hold (LLR-1628) ────────────────────────────────────
@pytest.mark.parametrize("age_h, holds", [(0.1, True), (1.9, True), (3.0, False)])
def test_tc1885_a_fresh_release_lock_holds_and_a_crashed_one_does_not(tmp_path, capsys, age_h, holds):
    paths = ADM.Paths(str(tmp_path))
    paths.release_owner.parent.mkdir(parents=True)
    paths.release_owner.write_text("a" * 32)
    stamp = time.time() - age_h * 3600
    os.utime(paths.release_owner, (stamp, stamp))
    assert ADM.release_hold(paths, time.time()) is holds
    assert ("PANEL_RELEASE.md" in capsys.readouterr().err) is (not holds)
    assert not ADM.release_hold(ADM.Paths(str(tmp_path / "none")), time.time())


# ── TC-1886: the SSH probe's parsing, in the real formats (LLR-1629) ────────
STAT_TEMPLATE = ("{pid} ({comm}) S 1 {pid} {pid} 34816 {pid} 4194560 1052 0 0 0 3 1 0 0 20 0 1 0 "
                 "{start} 13574144 1530 18446744073709551615 1 1 0 0 0 0 0 4096 65536 0 0 0 17 1 0 0 "
                 "0 0 0 0 0 0 0 0 0 0 0\n")
IO_TEMPLATE = ("rchar: {rchar}\nwchar: {wchar}\nsyscr: 2210\nsyscw: 1977\nread_bytes: 0\n"
               "write_bytes: 0\ncancelled_write_bytes: 0\n")


@pytest.mark.smoke
def test_tc1886_stat_is_split_after_the_last_paren():
    text = STAT_TEMPLATE.format(pid=4242, comm="sshd: a) (b c", start=987654)
    assert ADM.stat_start_time(text) == 987654


def test_tc1886_io_is_read_by_key_in_any_order():
    text = "syscr: 1\nwchar: 200\ncancelled_write_bytes: 0\nrchar: 100\nread_bytes: 4096\n"
    assert ADM.io_bytes(text) == 300
    assert ADM.io_bytes(IO_TEMPLATE.format(rchar=5, wchar=7)) == 12
    with pytest.raises(ValueError):
        ADM.io_bytes("syscr: 1\n")


@pytest.mark.parametrize("title, expected", [
    (b"sshd: owner@pts/3\0", ("owner", "pts/3")),
    (b"sshd-session: owner@pts/0", ("owner", "pts/0")),
    (b"sshd: owner@notty\0\0", ("owner", "notty")),
    (b"sshd: owner [priv]\0", None),
    (b"sshd-session: owner [priv]", None),
    (b"/usr/sbin/sshd\0-D\0", None),
    (b"bash\0", None)])
def test_tc1886_session_titles(title, expected):
    assert ADM.ssh_title(title) == expected


# ── TC-1887/1888: the SSH hold over time (LLR-1629) ─────────────────────────
class FakeProc:
    """A fake /proc and /dev/pts under one test root."""

    def __init__(self, root: Path):
        self.root = root
        self.paths = ADM.Paths(str(root))
        self.paths.run_dir.mkdir(parents=True, exist_ok=True)
        (root / "dev/pts").mkdir(parents=True, exist_ok=True)

    def session(self, pid, title, start, moved, *, typed_ago=None, now=None):
        base = self.root / "proc" / str(pid)
        base.mkdir(parents=True, exist_ok=True)
        (base / "cmdline").write_bytes(title.encode() + b"\0")
        (base / "stat").write_text(STAT_TEMPLATE.format(pid=pid, comm="sshd", start=start))
        (base / "io").write_text(IO_TEMPLATE.format(rchar=moved // 2, wchar=moved - moved // 2))
        tty = title.rsplit("@", 1)[1]
        if tty.startswith("pts/"):
            node = self.root / "dev" / tty
            node.write_text("")
            accessed = (now if now is not None else time.time()) - (typed_ago if typed_ago is not None else 3600)
            os.utime(node, (accessed, accessed))

    def gone(self, pid):
        shutil.rmtree(self.root / "proc" / str(pid))

    def holds(self, uptime, now=None):
        return ADM.ssh_hold(self.paths, now if now is not None else time.time(), uptime)


def test_tc1887_typing_in_the_last_ten_minutes_holds(tmp_path):
    proc = FakeProc(tmp_path)
    proc.session(100, "sshd: owner@pts/1", 50, 1000, typed_ago=120)
    assert proc.holds(10000)
    proc.holds(10000 + 601)                               # first seen long ago now
    proc.session(100, "sshd: owner@pts/1", 50, 1000, typed_ago=660)
    assert not proc.holds(10000 + 1202)


@pytest.mark.parametrize("label", ["idle sudo -i", "idle nested shell", "less left open"])
def test_tc1887_an_idle_terminal_stops_holding_after_ten_minutes(tmp_path, label):
    # The three are the same thing to the probe: no input for 11 min, a few
    # bytes of keep-alive. Once seen for 10 min they do not hold.
    proc = FakeProc(tmp_path)
    proc.session(200, "sshd: owner@pts/2", 70, 5000, typed_ago=660)
    assert proc.holds(20000), "a first-seen session holds"
    proc.session(200, "sshd: owner@pts/2", 70, 5100, typed_ago=660 + 300)
    assert proc.holds(20300), "still inside the first ten minutes"
    proc.session(200, "sshd: owner@pts/2", 70, 5200, typed_ago=660 + 601)
    assert not proc.holds(20601), label


def test_tc1887_an_attached_tmux_client_redrawing_does_not_hold(tmp_path):
    # Builder note 1: rchar + wchar counts each redraw twice and carries SSH
    # overhead; about 25-30 KiB per 10 min was estimated. Modelled here at
    # 3 KiB a minute (30 KiB per 10 min), probed every 5 min, with the tty's
    # MTIME kept fresh by the redraws and its ATIME (input) idle. NOT a
    # measurement of a real client: see the report's "not proven".
    proc = FakeProc(tmp_path)
    moved, uptime = 100000, 30000
    proc.session(300, "sshd-session: owner@pts/4", 90, moved, typed_ago=3600)
    assert proc.holds(uptime)                             # first seen
    for step in range(1, 8):
        moved += 15 * 1024                                # 5 min of redraws
        proc.session(300, "sshd-session: owner@pts/4", 90, moved, typed_ago=3600)
        result = proc.holds(uptime + step * 300)
        if step >= 3:                                     # ten minutes after first seen
            assert not result, "a status-line redraw held the panel at step %d" % step


def test_tc1887_output_without_typing_holds_through_the_bytes_rule(tmp_path):
    proc = FakeProc(tmp_path)
    proc.session(400, "sshd: owner@pts/5", 10, 1000, typed_ago=3600)
    proc.holds(40000)
    proc.session(400, "sshd: owner@pts/5", 10, 1000 + 1024 * 1024, typed_ago=3600)
    assert proc.holds(40000 + 700), "1 MiB of output in the window holds a pts session"
    proc.session(401, "sshd: owner@notty", 11, 2000)
    proc.holds(40000 + 700)
    proc.session(401, "sshd: owner@notty", 11, 2000 + 1024 * 1024)
    proc.gone(400)
    assert proc.holds(40000 + 1000), "a notty session moving 1 MiB holds"


def test_tc1887_parked_sftp_and_keepalive_forwards_stop_holding(tmp_path):
    proc = FakeProc(tmp_path)
    proc.session(500, "sshd: owner@notty", 20, 3000)
    assert proc.holds(50000)                              # first seen: holds
    proc.session(500, "sshd: owner@notty", 20, 3000 + 4000)   # keep-alives, under 64 KiB
    assert proc.holds(50000 + 300)
    proc.session(500, "sshd: owner@notty", 20, 3000 + 8000)
    assert not proc.holds(50000 + 601)


def test_tc1887_the_office_pc_link_never_holds(tmp_path):
    proc = FakeProc(tmp_path)
    proc.session(600, "sshd: wall-devpc@notty", 30, 10 ** 9)
    assert not proc.holds(60000)


def test_tc1888_records_are_pruned_and_a_reused_pid_starts_fresh(tmp_path):
    proc = FakeProc(tmp_path)
    proc.session(700, "sshd: owner@notty", 40, 1000)
    proc.holds(70000)
    proc.session(701, "sshd: owner@notty", 41, 1000)
    proc.holds(70000)
    proc.gone(701)
    proc.session(700, "sshd: owner@notty", 40, 1000)
    assert not proc.holds(70000 + 700)
    record = json.loads(proc.paths.ssh_record.read_text())
    assert set(record) == {"700"}, "the record of a PID that has gone is pruned"
    # Same PID, a different start time: a new process with no history.
    proc.session(700, "sshd: owner@notty", 999, 1000)
    assert proc.holds(70000 + 800), "a reused PID is first seen, not the old session's quiet record"
    assert json.loads(proc.paths.ssh_record.read_text())["700"]["start"] == 999


def test_tc1888_update_is_pure_and_bounded():
    record = {}
    for second in range(0, 100 * 60, 60):
        record = ADM.update_ssh_record(record, {9: ("u", "notty", 1, second * 10)}, 1000 + second)
    assert len(record["9"]["samples"]) <= ADM.SSH_MAX_SAMPLES


# ── TC-1889: a failed or cut-off probe is not a hold (LLR-1630) ─────────────
def test_tc1889_a_failing_probe_is_not_a_hold_and_says_so(tmp_path, capsys, monkeypatch):
    paths = music(tmp_path)
    monkeypatch.setattr(ADM, "ssh_hold", lambda *a, **k: (_ for _ in ()).throw(PermissionError("io")))
    assert ADM.find_holds(paths, time.time(), 1000) == ["music"]
    assert "the ssh hold probe failed (PermissionError: io); it is not a hold" in capsys.readouterr().err
    paths.audio_state.write_text("{not json")
    assert ADM.find_holds(paths, time.time(), 1000) == []


def test_tc1889_probes_past_the_deadline_are_skipped(tmp_path, capsys):
    paths = music(tmp_path)
    assert ADM.find_holds(paths, time.time(), 1000, deadline=time.monotonic() - 1) == []
    assert capsys.readouterr().err.count("cut off by the deadline") == 3


# ── TC-1890..1895: the `sleep` verb (LLR-1624, LLR-1625) ────────────────────
class Verb:
    """The helper's verb with every seam pinned to a known world."""

    def __init__(self, tmp_path, monkeypatch, *, env="NIGHT_SLEEP=suspend\n", when=(2026, 11, 20, 23, 0),
                 status=None, dark=True, uptime=100000):
        self.root = tmp_path
        self.paths = ADM.Paths(str(tmp_path))
        self.paths.run_dir.mkdir(parents=True, exist_ok=True)
        self.paths.control_activity.parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "wall.env").write_text(env, encoding="utf-8")
        backlight = tmp_path / "sys/class/backlight/intel_backlight"
        backlight.mkdir(parents=True)
        (backlight / "brightness").write_text("0" if dark else "50")
        (backlight / "max_brightness").write_text("100")
        self.ran = []
        self.status = status
        self.when = when
        monkeypatch.setattr(ADM, "read_uptime", lambda path="/proc/uptime": uptime)
        self.helper = SETUP.Helper(night_root=str(tmp_path), env_path=tmp_path / "wall.env",
                                   backlight_root=tmp_path / "sys/class/backlight",
                                   sensor_reader=lambda timeout: self.status,
                                   runner=lambda command, **kwargs: self.ran.append((command, kwargs)))

    def stamp(self, name, value):
        target = self.paths.control_activity if name == "control-activity" else self.paths.stamp(name)
        target.write_text("%d\n" % value)

    def __call__(self, params=None):
        return self.helper.sleep({} if params is None else params, wall_clock=lambda: local(*self.when))


@pytest.mark.smoke
def test_tc1890_params_other_than_empty_are_refused(tmp_path, monkeypatch):
    verb = Verb(tmp_path, monkeypatch)
    for params in ({"force": True}, {"source": "presence"}, {"mode": "suspend"}):
        with pytest.raises(SETUP.Refused, match="^sleep-request-invalid$"):
            verb(params)
    assert verb.ran == []


def test_tc1890_the_verb_is_reached_only_through_request_after_the_uid_check():
    source = (WALL / "wall-local-setup.py").read_text(encoding="utf-8")
    serve = source[source.index("def serve("):]
    assert serve.index("if uid != panel.pw_uid:") < serve.index("helper.request(")
    request = source[source.index("    def request(self"):source.index("def serve(")]
    assert 'if method == "sleep":\n            return self.sleep(params)' in request


REFUSALS = [
    ("night-sleep-off", dict(env="NIGHT_SLEEP=off\n")),
    ("rtc-wake-disabled", dict(env="NIGHT_SLEEP=suspend\nSLEEP_RTC_WAKE=false\n")),
    ("outside-window", dict(when=(2026, 11, 20, 21, 30))),
    ("too-close-to-wake", dict(when=(2026, 11, 21, 6, 46))),
    ("resumed-recently", dict(stamps={"last-resume": 100000 - 60})),
    ("woken-recently", dict(stamps={"last-wake": 100000 - 60})),
    ("control-recent", dict(stamps={"control-activity": 100000 - 60})),
    ("screen-lit", dict(status=observable_status(), dark=False)),
    ("presence-fresh", dict(status=dict(observable_status(), presence={
        "state": "positive", "observedAt": "NOW", "ttlMs": 30000}))),
    ("held:music", dict(music=True)),
    ("held:release", dict(release=True)),
]


@pytest.mark.smoke
@pytest.mark.parametrize("reason, world", REFUSALS, ids=[r for r, _ in REFUSALS])
def test_tc1891_each_refusal(tmp_path, monkeypatch, reason, world):
    world = dict(world)
    stamps, music_on, release = world.pop("stamps", {}), world.pop("music", False), world.pop("release", False)
    status = world.get("status")
    if status and status.get("presence", {}).get("observedAt") == "NOW":
        status["presence"]["observedAt"] = local(*world.get("when", (2026, 11, 20, 23, 0))) * 1000 - 100
    verb = Verb(tmp_path, monkeypatch, **world)
    for name, value in stamps.items():
        verb.stamp(name, value)
    if music_on:
        music(tmp_path)
        stamp = local(2026, 11, 20, 23, 0)
        os.utime(verb.paths.bus_telemetry, (stamp, stamp))
    if release:
        verb.paths.release_owner.parent.mkdir(parents=True)
        verb.paths.release_owner.write_text("x")
        stamp = local(2026, 11, 20, 22, 30)
        os.utime(verb.paths.release_owner, (stamp, stamp))
    with pytest.raises(SETUP.Refused) as refused:
        verb()
    assert str(refused.value) == reason
    assert verb.ran == [] and not verb.paths.stamp("sleep-requested").exists()


def test_tc1891_the_order_is_the_designs(tmp_path, monkeypatch):
    # Everything wrong at once: the FIRST reason in section 4's table wins, and
    # each one, removed, uncovers the next.
    verb = Verb(tmp_path, monkeypatch, env="NIGHT_SLEEP=suspend\n", when=(2026, 11, 21, 6, 46),
                status=observable_status(), dark=False)
    for name in ("last-resume", "last-wake", "control-activity"):
        verb.stamp(name, 100000 - 10)
    seen = []
    for undo in ("when", "last-resume", "last-wake", "control-activity", "dark"):
        with pytest.raises(SETUP.Refused) as refused:
            verb()
        seen.append(str(refused.value))
        if undo == "when":
            verb.when = (2026, 11, 20, 23, 0)
        elif undo == "dark":
            (tmp_path / "sys/class/backlight/intel_backlight/brightness").write_text("0")
        else:
            verb.paths.stamp(undo).unlink() if undo != "control-activity" else verb.paths.control_activity.unlink()
    assert seen == ["too-close-to-wake", "resumed-recently", "woken-recently", "control-recent", "screen-lit"]
    assert verb() == {"accepted": True, "mode": "suspend"}


@pytest.mark.smoke
def test_tc1892_an_unreachable_sensor_service_is_not_observable(tmp_path, monkeypatch):
    # Lit screen, no sensor service: the no-camera rule. Admitted; night-sleep
    # turns the screen off at its final look.
    verb = Verb(tmp_path, monkeypatch, status=None, dark=False)
    assert verb() == {"accepted": True, "mode": "suspend"}
    # The helper's own reader maps an unreachable socket to None, not a refusal.
    monkeypatch.setattr(SETUP, "sensor_status",
                        lambda *a, **k: (_ for _ in ()).throw(SETUP.Refused("sensor-unavailable")))
    assert SETUP._status_or_none(0.1) is None


def test_tc1893_the_verb_answers_within_its_deadline_with_slow_probes(tmp_path, monkeypatch):
    verb = Verb(tmp_path, monkeypatch, env="NIGHT_SLEEP=observe\n")
    monkeypatch.setattr(SETUP, "SLEEP_VERB_BUDGET_S", 0.6)
    monkeypatch.setattr(SETUP, "SENSOR_SLEEP_READ_S", 0.2)
    slept = []

    def slow_reader(timeout):
        slept.append(timeout)
        time.sleep(timeout)
        return None

    def slow_music(*args, **kwargs):
        time.sleep(0.5)
        return False

    verb.helper.sensor_reader = slow_reader
    monkeypatch.setattr(ADM, "music_hold", slow_music)
    probed = []
    monkeypatch.setattr(ADM, "ssh_hold", lambda *a, **k: probed.append("ssh") or True)
    started = time.monotonic()
    assert verb() == {"accepted": True, "mode": "observe"}
    elapsed = time.monotonic() - started
    assert slept and slept[0] <= 0.2, "the sensor read is bounded by its own budget"
    assert probed == [], "a probe the deadline cut off is not a hold (and never ran)"
    assert elapsed < 1.2, "the verb answered %.2f s after it started" % elapsed


@pytest.mark.smoke
def test_tc1894_acceptance_stamps_and_starts_the_unit_without_blocking(tmp_path, monkeypatch):
    verb = Verb(tmp_path, monkeypatch, env="NIGHT_SLEEP=observe\n")
    assert verb() == {"accepted": True, "mode": "observe"}
    assert verb.paths.stamp("sleep-requested").read_text() == "100000\n"
    (command, kwargs), = verb.ran
    assert command == ("systemctl", "start", "--no-block", "wall-night-sleep.service")
    assert 0 < kwargs["timeout"] <= SETUP.SLEEP_VERB_BUDGET_S and kwargs["check"] is True
    # Absent NIGHT_SLEEP: observe is what root reports, authoritatively.
    (tmp_path / "wall.env").write_text("SLEEP_MODE=suspend\n")
    assert verb()["mode"] == "observe"


def test_tc1894_the_socket_method_reaches_the_verb(monkeypatch):
    seen = []
    monkeypatch.setattr(SETUP.Helper, "reconcile", lambda self: (None, {"enabled": False}, {"revision": 0}))
    monkeypatch.setattr(SETUP.Helper, "sleep", lambda self, params: seen.append(params) or {"accepted": True})
    assert SETUP.Helper().request({"method": "sleep", "params": {}}) == {"accepted": True}
    assert seen == [{}]


def test_tc1895_a_missing_night_module_refuses_only_the_sleep_verb(monkeypatch):
    real_import = __builtins__["__import__"] if isinstance(__builtins__, dict) else __builtins__.__import__

    def no_night(name, *args, **kwargs):
        if name == "wall_night_admission":
            raise ImportError("gone")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", no_night)
    monkeypatch.delitem(sys.modules, "wall_night_admission")
    with pytest.raises(SETUP.Refused, match="^sleep-unavailable$"):
        SETUP.Helper().sleep({})
    # The wake path never imports it.
    source = (WALL / "wall-local-setup.py").read_text(encoding="utf-8")
    assert source.count("import wall_night_admission") == 1
    assert "\nimport wall_night_admission" not in source


# ── TC-1896: the generic presence wake (LLR-1643) ───────────────────────────
def presence_status(now, **reading):
    base = {"source": "presence", "state": "positive", "observedAt": now - 10, "ttlMs": 3000}
    base.update(reading)
    return {"protocolVersion": 4, "presence": base,
            "config": {"schemaVersion": 2, "cameraEnabled": False, "cameraConsentVersion": 0}}


@pytest.mark.smoke
def test_tc1896_presence_is_woken_from_the_aggregate_reading():
    now = 5_000_000
    claim = {"source": "presence", "observedAt": now - 10, "ttlMs": 3000}
    # A call (or any source) with the camera OFF: no camera consent is asked.
    SETUP.validate_wake(claim, presence_status(now), now)
    for broken, error in ((presence_status(now, state="negative"), "wake-not-observed"),
                          (presence_status(now, state="unknown"), "wake-not-observed"),
                          (presence_status(now, observedAt=now - 4000), "wake-not-observed"),
                          (presence_status(now, observedAt=now - 500), "wake-not-observed"),
                          ({"protocolVersion": 4}, "wake-not-observed")):
        with pytest.raises(SETUP.Refused, match=error):
            SETUP.validate_wake(claim, broken, now)
    with pytest.raises(SETUP.Refused, match="wake-observation-stale"):
        SETUP.validate_wake(dict(claim, observedAt=now - 4000), presence_status(now), now)
    with pytest.raises(SETUP.Refused, match="wake-request-invalid"):
        SETUP.validate_wake({"source": "office-pc", "observedAt": now, "ttlMs": 1}, presence_status(now), now)


def test_tc1896_camera_and_bluetooth_claims_are_unchanged():
    now = 2_000_000
    status = {"protocolVersion": 2,
              "config": {"schemaVersion": 2, "cameraConsentVersion": 1, "cameraEnabled": True,
                         "presenceFace": False, "presenceMotion": True, "bluetoothEnabled": False},
              "motion": {"state": "positive", "observedAt": now - 10, "ttlMs": 3000}}
    SETUP.validate_wake({"source": "camera", "observedAt": now - 10, "ttlMs": 3000}, status, now)
    with pytest.raises(SETUP.Refused, match="wake-not-observed"):
        SETUP.validate_wake({"source": "presence", "observedAt": now - 10, "ttlMs": 3000}, status, now)


# ── TC-1897: the helper's arms wait 3 s for the lock (LLR-1641) ─────────────
@pytest.mark.smoke
def test_tc1897_helper_arms_get_a_three_second_lock_wait(monkeypatch):
    calls = []
    monkeypatch.setattr(SETUP.subprocess, "run", lambda command, **kwargs: calls.append((command, kwargs)))
    monkeypatch.setattr(SETUP, "sensor_status", lambda *a, **k: {})
    monkeypatch.setattr(SETUP, "validate_wake", lambda *a, **k: None)
    helper = SETUP.Helper()
    helper.wake({"source": "touch"}, witness=True)
    helper.wake({"source": "camera", "observedAt": 1, "ttlMs": 2})
    helper.display_off({})
    assert [command for command, _ in calls] == [SETUP.TOUCH_POWER_COMMAND, SETUP.POWER_COMMAND,
                                                 SETUP.DISPLAY_OFF_COMMAND]
    for _, kwargs in calls:
        assert kwargs["env"]["POWER_LOCK_WAIT"] == "3" and kwargs["timeout"] == 5
        # The arm's lines reach this unit's journal (the late-wake line exists
        # to be read); /dev/null used to swallow every one of them.
        assert "stdout" not in kwargs and "stderr" not in kwargs
    assert SETUP.ARM_POWER_LOCK_WAIT_S < SETUP.ARM_TIMEOUT_S


# ── TC-1898: the units (LLR-1640, LLR-1641) ─────────────────────────────────
def unit(name):
    return (WALL / name).read_text(encoding="utf-8")


def directives(text, key):
    return [line.split("=", 1)[1].strip() for line in text.splitlines()
            if line.strip().startswith(key + "=")]


@pytest.mark.smoke
def test_tc1898_wall_resume_runs_after_every_resume():
    text = unit("wall-resume.service")
    assert directives(text, "WantedBy") == ["suspend.target"]
    assert "suspend.target" in " ".join(directives(text, "After"))
    assert directives(text, "Type") == ["oneshot"] and not directives(text, "RemainAfterExit")
    assert directives(text, "ExecStart") == ["/usr/local/sbin/wall-sleep.sh resumed"]
    night = unit("wall-night-sleep.service")
    assert directives(night, "ExecStart") == ["/usr/local/sbin/wall-sleep.sh night-sleep"]
    assert not re.search(r"^\[Install\]", night, re.M), "started by the helper, never enabled"


ARM_UNITS = ("wall-local-setup.service", "wall-power-button.service", "wall-sleep.service",
             "wall-wake.service", "wall-night-sleep.service", "wall-resume.service")


@pytest.mark.smoke
@pytest.mark.parametrize("name", ARM_UNITS)
def test_tc1898_no_sleep_b_unit_conflicts_with_sleep(name):
    assert not directives(unit(name), "Conflicts"), name


def test_tc1898_the_retired_occupancy_unit_keeps_its_line_and_is_excluded_by_name():
    assert directives(unit("wall-occupancy.service"), "Conflicts") == ["sleep.target"]
    assert "wall-occupancy.service" not in ARM_UNITS


# The paths each arm WRITES, by unit, as wall-sleep.sh names them. Each one is
# checked to exist in the script, so the table cannot drift into fiction.
RUN = "/run/wall-occupancy"
ARM_WRITES = {
    "wall-local-setup.service": {  # sensor-wake, touch-wake, panel-display-off; the verb
        RUN + "/power.lock": 'POWER_LOCK="$ABSENCE_STATE_DIR/power.lock"',
        RUN + "/backlight.prev": 'BACKLIGHT_PREV="$ABSENCE_STATE_DIR/backlight.prev"',
        RUN + "/wake-requested": 'WAKE_REQUESTED_FILE="$ABSENCE_STATE_DIR/wake-requested"',
        RUN + "/last-wake": 'WAKE_STAMP_FILE="$ABSENCE_STATE_DIR/last-wake"',
        RUN + "/absent-since": 'ABSENT_SINCE_FILE="$ABSENCE_STATE_DIR/absent-since"',
        RUN + "/sleep-requested": 'REQUESTED_SLEEP_FILE="$ABSENCE_STATE_DIR/sleep-requested"',
        RUN + "/ssh-activity.json": None,
        "/sys/class/backlight/intel_backlight/brightness": 'BACKLIGHT_ROOT="${POWER_TEST_ROOT}/sys/class/backlight"',
    },
    "wall-power-button.service": {  # power-button-wake
        RUN + "/power.lock": None, RUN + "/power-button-hold": 'POWER_BUTTON_HOLD_FILE="$ABSENCE_STATE_DIR/power-button-hold"',
        RUN + "/wake-requested": None, RUN + "/last-wake": None,
        "/sys/class/backlight/intel_backlight/brightness": None,
    },
}
for _unsandboxed in ("wall-sleep.service", "wall-wake.service", "wall-night-sleep.service", "wall-resume.service"):
    ARM_WRITES[_unsandboxed] = {RUN + "/power.lock": None, RUN + "/suspend-requested": None,
                                RUN + "/last-resume": None, RUN + "/amp-state": None,
                                "/run/wall-amp-trigger/off-verified": None,
                                "/sys/class/rtc/rtc0/wakealarm": None,
                                "/sys/class/backlight/intel_backlight/brightness": None}


def writable(unit_text, path):
    """Whether `path` is writable under the unit's ProtectSystem/ReadWritePaths.

    The systemd.exec(5) rules this image uses: no ProtectSystem (or no/false)
    leaves everything writable; `true` makes /usr, /boot and /efi read-only;
    `full` adds /etc; `strict` makes the whole hierarchy read-only except the
    API trees /dev, /proc and /sys and the ReadWritePaths entries. An entry
    with a leading `-` is dropped when it does not exist at start, so it does
    not count as a guarantee here.
    """
    protect = (directives(unit_text, "ProtectSystem") or ["no"])[-1]
    if protect in ("no", "false"):
        return True
    readonly = {"true": ("/usr", "/boot", "/efi"), "yes": ("/usr", "/boot", "/efi"),
                "full": ("/usr", "/boot", "/efi", "/etc")}.get(protect)
    if readonly is not None:
        return not any(path == root or path.startswith(root + "/") for root in readonly)
    assert protect == "strict", protect
    if any(path.startswith(api + "/") for api in ("/dev", "/proc", "/sys")):
        return True
    allowed = [entry for line in directives(unit_text, "ReadWritePaths") for entry in line.split()]
    return any(not entry.startswith("-") and (path == entry or path.startswith(entry.rstrip("/") + "/"))
               for entry in allowed)


@pytest.mark.smoke
@pytest.mark.parametrize("name", sorted(ARM_WRITES))
def test_tc1898_every_path_an_arm_writes_is_writable_under_its_unit(name):
    script = (WALL / "wall-sleep.sh").read_text(encoding="utf-8")
    text = unit(name)
    for path, declaration in ARM_WRITES[name].items():
        if declaration:
            assert declaration in script, "wall-sleep.sh no longer declares " + declaration
        assert writable(text, path), "%s cannot write %s" % (name, path)


def test_tc1898_the_writable_model_bites():
    # The pre-Sleep-B helper unit: the optional entry is no guarantee.
    old = ("ProtectSystem=strict\nReadWritePaths=/etc/wall-panel /run/wall-local-setup "
           "-/run/wall-occupancy -/run/wall-backlight.prev\n")
    assert not writable(old, RUN + "/power.lock") and not writable(old, "/run/wall-power.lock")
    assert writable("ProtectSystem=full\n", "/run/x") and not writable("ProtectSystem=full\n", "/etc/x")


@pytest.mark.smoke
def test_tc1898_the_helper_creates_the_run_directory_outside_its_sandbox():
    text = unit("wall-local-setup.service")
    assert directives(text, "ExecStartPre") == [
        "+/usr/bin/install -d -m 0755 -o root -g root /run/wall-occupancy"]
    entries = " ".join(directives(text, "ReadWritePaths")).split()
    assert "/run/wall-occupancy" in entries and "-/run/wall-occupancy" not in entries
    assert not any("wall-backlight.prev" in entry for entry in entries)
    script = (WALL / "wall-sleep.sh").read_text(encoding="utf-8")
    assert "/run/wall-power.lock" not in re.sub(r"(?m)^\s*#.*$", "", script)


# ── TC-1899: firstboot creates the directory before the helper (LLR-1641) ───
FIRSTBOOT = WALL / "wall-firstboot.sh"


def firstboot_block(name):
    text = FIRSTBOOT.read_text(encoding="utf-8")
    found = re.search(r"# BEGIN %s\n(.*?)# END %s\n" % (name, name), text, re.S)
    assert found, "wall-firstboot.sh lost its %s block" % name
    return found.group(1)


@pytest.mark.smoke
def test_tc1899_the_tmpfiles_block_precedes_the_helper_install_and_start():
    text = FIRSTBOOT.read_text(encoding="utf-8")
    block = text.index("# BEGIN wall-occupancy-rundir")
    assert block < text.index('install -m 0755 "$PAYLOAD/wall-local-setup.py"')
    assert block < text.index('enable_unit_now "local setup:')
    body = firstboot_block("wall-occupancy-rundir")
    assert "d /run/wall-occupancy 0755 root root -" in body
    assert "systemd-tmpfiles --create /etc/tmpfiles.d/wall-occupancy.conf" in body
    assert "root:root 755" in body


def run_rundir_block(tmp_path, stat_answer, tmpfiles_status=0):
    """Run firstboot's REAL block with the rule's directory moved into tmp_path
    (the one substitution) and `systemd-tmpfiles`/`stat` as recording fakes.
    Returns (stdout, stderr, the rule file written, the tmpfiles argv)."""
    fake = tmp_path / "rundir"
    fake.mkdir(parents=True)
    body = firstboot_block("wall-occupancy-rundir").replace("/etc/tmpfiles.d/", fake.as_posix() + "/")
    script = ('set -euo pipefail\nPROVISION_FAILED=0\n'
              'log() { echo "[wall-firstboot] $*"; }\nwarn() { echo "[wall-firstboot] WARNING: $*" >&2; }\n'
              'fail_step() { PROVISION_FAILED=1; echo "[wall-firstboot] ERROR: $*" >&2; }\n'
              'systemd-tmpfiles() { echo "$*" > "%s/tmpfiles.args"; mkdir -p "%s/made"; return %d; }\n'
              'stat() { [ -d "%s/made" ] && echo "%s" || return 1; }\n'
              % (fake.as_posix(), fake.as_posix(), tmpfiles_status, fake.as_posix(), stat_answer)
              + body + 'echo "FAILED=$PROVISION_FAILED"\n')
    done = subprocess.run([BASH, "-s"], input=script.encode(), capture_output=True, timeout=60)
    conf, args = fake / "wall-occupancy.conf", fake / "tmpfiles.args"
    return (done.stdout.decode(), done.stderr.decode(),
            conf.read_text() if conf.exists() else "", args.read_text() if args.exists() else "")


@needs_bash
def test_tc1899_an_already_booted_panel_without_the_directory_gets_it(tmp_path):
    # The upgrade case: /run/wall-occupancy absent, firstboot run as a release's
    # system-install runs it. The rule is written, created at once, checked.
    out, err, conf, args = run_rundir_block(tmp_path, "root:root 755")
    assert "d /run/wall-occupancy 0755 root root -" in conf
    assert args.strip() == "--create %s/wall-occupancy.conf" % (tmp_path / "rundir").as_posix()
    assert "is root:root 0755" in out and "FAILED=0" in out, err


@needs_bash
def test_tc1899_a_wrong_owner_or_mode_fails_the_step(tmp_path):
    out, err, _, _ = run_rundir_block(tmp_path, "panel:panel 700")
    assert "FAILED=1" in out and "not root:root 0755" in err
    out, err, _, _ = run_rundir_block(tmp_path / "again", "root:root 755", tmpfiles_status=1)
    assert "could not create /run/wall-occupancy" in err and "FAILED=0" in out


# ── TC-1900: firstboot's knobs and kiosk.env (LLR-1642) ─────────────────────
def run_knobs(env):
    script = ('set -euo pipefail\nPROVISION_FAILED=0\n'
              'warn() { echo "WARN: $*" >&2; }\n'
              'fail_step() { PROVISION_FAILED=1; echo "FAIL: $*" >&2; }\n'
              ': "${SLEEP_RTC_WAKE:=true}"\n: "${WALL_ABSENCE_ENABLED:=false}"\n'
              + firstboot_block("night-sleep-knobs")
              + 'echo "$NIGHT_SLEEP $WALL_NIGHT_ABSENCE_MIN $WALL_ABSENCE_ENABLED $PROVISION_FAILED"\n')
    clean = {key: value for key, value in os.environ.items()
             if key not in ("NIGHT_SLEEP", "WALL_NIGHT_ABSENCE_MIN", "WALL_ABSENCE_ENABLED", "SLEEP_RTC_WAKE")}
    done = subprocess.run([BASH, "-s"], input=script.encode(), capture_output=True, timeout=60,
                          env=dict(clean, **env))
    return done.stdout.decode().strip(), done.stderr.decode()


@needs_bash
@pytest.mark.parametrize("env, expected, says", [
    ({}, "observe 60 false 0", ""),
    ({"NIGHT_SLEEP": "suspend", "WALL_NIGHT_ABSENCE_MIN": "90"}, "suspend 90 false 0", ""),
    ({"NIGHT_SLEEP": "sometimes"}, "off 60 false 1", "NIGHT_SLEEP must be suspend, observe or off"),
    ({"WALL_NIGHT_ABSENCE_MIN": "2"}, "observe 60 false 1", "WALL_NIGHT_ABSENCE_MIN must be"),
    ({"WALL_NIGHT_ABSENCE_MIN": "0600"}, "observe 60 false 1", "WALL_NIGHT_ABSENCE_MIN must be"),
    # Leading zeros are DECIMAL, rendered without them (Sol, fix round 1): Bash
    # arithmetic would read "060" as 48 and "090"/"08" as errors.
    ({"WALL_NIGHT_ABSENCE_MIN": "090"}, "observe 90 false 0", ""),
    ({"WALL_NIGHT_ABSENCE_MIN": "060"}, "observe 60 false 0", ""),
    ({"WALL_NIGHT_ABSENCE_MIN": "08"}, "observe 8 false 0", ""),
    ({"WALL_ABSENCE_ENABLED": "true"}, "observe 60 false 0", "the occupancy path is retired"),
    ({"WALL_ABSENCE_ENABLED": "true", "NIGHT_SLEEP": "off"}, "off 60 true 0", ""),
    ({"NIGHT_SLEEP": "suspend", "SLEEP_RTC_WAKE": "false"}, "suspend 60 false 0", "rtc-wake-disabled"),
])
def test_tc1900_firstboot_validates_and_renders_the_knobs(env, expected, says):
    out, err = run_knobs(env)
    assert out == expected, err
    assert says in err


@pytest.mark.smoke
def test_tc1900_kiosk_env_carries_the_four_keys_and_the_timers_their_defaults():
    text = FIRSTBOOT.read_text(encoding="utf-8")
    kiosk = text[text.index('KIOSK_ENV=/etc/wall-panel/kiosk.env'):text.index('} > "$KIOSK_ENV"')]
    for key in ("NIGHT_SLEEP", "SLEEP_START", "SLEEP_END", "WALL_NIGHT_ABSENCE_MIN"):
        assert 'echo "%s=$%s"' % (key, key) in kiosk
    assert text.index("# END night-sleep-knobs") < text.index('KIOSK_ENV=/etc/wall-panel/kiosk.env')
    assert ': "${SLEEP_START:=22:00}"' in text and ': "${SLEEP_END:=06:55}"' in text
    assert 'render_timer wall-sleep "$SLEEP_START"' in text and 'render_timer wall-wake  "$SLEEP_END"' in text


# ── TC-1901: validate_config checks the enum and the range (LLR-1644) ───────
def test_tc1901_validate_config_checks_the_night_knobs():
    spec = importlib.util.spec_from_file_location("validate_config_night", ROOT / "scripts/validate_config.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    template = (WALL / "wall.env.example").read_text(encoding="utf-8")
    assert module.night_sleep_problems(template) == []
    assert module.night_sleep_problems("NIGHT_SLEEP=sometimes\nWALL_NIGHT_ABSENCE_MIN=60\n")
    assert module.night_sleep_problems("NIGHT_SLEEP=observe\nWALL_NIGHT_ABSENCE_MIN=601\n")
    assert module.night_sleep_problems("NIGHT_SLEEP=observe\n")
    assert module.night_sleep_problems("NIGHT_SLEEP=observe\nNIGHT_SLEEP=off\nWALL_NIGHT_ABSENCE_MIN=60\n")
    assert "NIGHT_" in module.WALL_KNOB_NAMESPACES


# ── TC-1902: firstboot installs and enables what the release must carry ─────
@pytest.mark.smoke
def test_tc1902_firstboot_installs_the_new_files_in_forms_the_manifest_reads():
    text = FIRSTBOOT.read_text(encoding="utf-8")
    assert ('install -m 0755 "$PAYLOAD/wall_night_admission.py" '
            "/usr/local/lib/wall-panel/wall_night_admission.py") in text
    for unit_name in ("wall-night-sleep.service", "wall-resume.service"):
        line = 'install -m 0644 "$PAYLOAD/%s" /etc/systemd/system/%s ||' % (unit_name, unit_name)
        assert line in text, unit_name
        # Before the enable, with a daemon-reload between.
        assert text.index(line) < text.index('enable_unit "Sleep B: wall-resume.service')
    # Not in step 5c's loop: that loop is for the units user-data also places
    # (TC-1363), and these exist only in the payload.
    loop = text[text.index("for _u in wall-firstboot.service"):]
    loop = loop[:loop.index("; do")]
    assert "wall-night-sleep.service" not in loop and "wall-resume.service" not in loop
    enable = re.search(r'^enable_unit "Sleep B: wall-resume\.service[^"]*" \\\n\s+wall-resume\.service$',
                       text, re.M)
    assert enable, "wall-resume.service is enabled at top level (unconditionally)"
    assert "enable_unit" not in [line.split()[0] for line in text.splitlines()
                                 if "wall-night-sleep.service" in line and line.strip()
                                 and not line.lstrip().startswith("#")]
    # The system-sleep hook that stamps when the machine went to sleep, so
    # `resumed` keeps a wake that landed before it started (Sol, fix round 1).
    assert ('install -m 0755 "$PAYLOAD/wall-sleep-entered" '
            "/usr/lib/systemd/system-sleep/wall-sleep-entered ||") in text
    hook = (WALL / "wall-sleep-entered").read_text(encoding="utf-8")
    assert hook.startswith("#!/bin/sh\n") and 'dir="${PANEL_POWER_TEST_ROOT:-}/run/wall-occupancy"' in hook
    assert re.search(r"^\s+pre\)$", hook, re.M) and not re.search(r"^\s+post\)", hook, re.M)


# ── TC-1903: firstboot restarts a changed helper (LLR-1645) ─────────────────
def test_tc1903_firstboot_restarts_the_helper_when_its_payload_changed():
    text = FIRSTBOOT.read_text(encoding="utf-8")
    block = text[text.index("# END wall-occupancy-rundir"):text.index('fail_step "local setup: helper payload is incomplete"')]
    for name, dest in (("wall-local-setup.py", "/usr/local/lib/wall-panel/wall-local-setup.py"),
                       ("wall_night_admission.py", "/usr/local/lib/wall-panel/wall_night_admission.py"),
                       ("wall-local-setup.service", "/etc/systemd/system/wall-local-setup.service")):
        compare = 'cmp -s "$PAYLOAD/%s" %s || _helper_changed=1' % (name, dest)
        assert compare in block and block.index(compare) < block.index('install -m 0755 "$PAYLOAD/wall-local-setup.py"')
    assert block.index("systemctl daemon-reload") < block.index('enable_unit_now "local setup:')
    assert block.index('enable_unit_now "local setup:') < block.index("systemctl restart wall-local-setup.service")


# ── TC-1905: wall.env.example says what the image now reads ─────────────────
def test_tc1905_the_template_no_longer_calls_the_knobs_unread():
    template = (WALL / "wall.env.example").read_text(encoding="utf-8")
    assert "NOT YET READ BY THIS IMAGE" not in template
    assert re.search(r"^NIGHT_SLEEP=observe$", template, re.M)
    assert re.search(r"^WALL_NIGHT_ABSENCE_MIN=60$", template, re.M)
