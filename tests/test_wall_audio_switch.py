"""SR-028: the merged bus, and the Mute/Headset/Speaker/Panel switch that follows it.

Item 23 steps 1 and 2. Three groups of tests, in the order the design is read:

  * the pure switch policy (wall_audio_state) -- every ruling the Owner made on
    the revision-2 review has a test here, named for it;
  * the applier shell (wall-audio-output) -- driven with --dry-run, so the exact
    privileged command sequence is asserted without a sound card;
  * the graph and the units -- the ALSA config, the loopback substreams, the two
    udev aliases and the detector's post-switch tap.

Nothing here claims anything about audibility on the panel: that is the on-glass
acceptance in docs/design/audio-routing-2026-09-13.md.
"""

from __future__ import annotations

import contextlib
import importlib
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
WALL = ROOT / "stack" / "autoinstall" / "wall"
PANEL_AUDIO = ROOT / "stack" / "panel-audio"
BUS_CONF = WALL / "asound-bus-mode.conf"
APPLIER = WALL / "wall-audio-output"


def load(path, name):
    """Import a payload script by path; they are installed, not packaged.

    The loader is named explicitly because wall-audio-output has no .py suffix
    -- it is an sbin command -- and spec_from_file_location returns None for a
    file whose extension it does not recognize.
    """
    spec = importlib.util.spec_from_file_location(
        name, path, loader=importlib.machinery.SourceFileLoader(name, str(path)))
    module = importlib.util.module_from_spec(spec)
    # NOT registered in sys.modules. The panel-audio suite runs the broker in
    # spawned child processes, which re-import by name; a second copy of
    # `audio_router` parked under the same key made those children pickle a
    # module the parent no longer had, and the failure looked like a Windows
    # handle bug rather than a test-ordering one.
    spec.loader.exec_module(module)
    return module


def import_panel_audio(name):
    """Import a broker module the way the broker itself does, by name on sys.path.

    Deliberately NOT load(): those modules import each other and are re-imported
    in spawned children by the panel-audio suite, so they must be the one copy
    in sys.modules, not a second one under the same key.
    """
    sys.path.insert(0, str(PANEL_AUDIO))
    return importlib.import_module(name)


@pytest.fixture(scope="module")
def policy():
    return load(WALL / "wall_audio_state.py", "wall_audio_state")


@pytest.fixture(scope="module")
def applier(policy):
    # The applier imports its pure core from beside it, which is how firstboot
    # installs the pair; make that import resolve the same way here.
    sys.path.insert(0, str(WALL))
    return load(APPLIER, "wall_audio_output")


@pytest.fixture(autouse=True)
def _never_touch_the_real_run_dir(applier, tmp_path, monkeypatch):
    """Every /run path the applier publishes goes to a temp tree, in EVERY test.

    Not a convenience. Tests that drive `apply_plan` for real (rather than with
    --dry-run) write these files, and on a dev box `/run/wall-panel` resolves to
    a real directory that SURVIVES the test run -- so the next run read back a
    published speaker chain and a whole unrelated test started failing. It
    happened twice while step 4 was being written, which is why the guard is
    autouse and module-wide rather than a line in each test that remembers.
    """
    # BOOT_STAMP and LOCK_FILE are deliberately NOT in this list: their own
    # tests assert their real names and paths, and both are already given temp
    # locations by the cases that write them.
    # EPOCH_MARKER joined the list on 2026-12-03 (WI-222): apply-state writes it,
    # and on a Linux box where /run/wall-panel exists but is not the tester's,
    # the two apply-state cases failed on it.
    for name in ("SPEAKER_CHAIN_ENV", "MIC_SOURCE_ENV", "HEADSET_ENV", "APPLIED_OUTPUT_ENV",
                 "INPUT_MUTE_ENV", "EPOCH_MARKER"):
        monkeypatch.setattr(applier, name, tmp_path / ("run-" + name.lower()))
    for name in ("SPEAKER_CHAIN_VAR", "MIC_SOURCE_VAR"):
        monkeypatch.delenv(getattr(applier, name), raising=False)


# ── the pure switch policy ─────────────────────────────────────────────────

def test_the_four_positions_are_the_owners_four_sr028(policy):
    # Mute | Headset | Speaker | Panel. The fourth (`builtin`, shown as "Panel")
    # is appended so no existing position moves on the glass. It is NOT spelled
    # `panel`: that is already a value of the legacy audio MODE.
    assert policy.OUTPUTS == ("mute", "headset", "speaker", "builtin")


def test_a_selected_output_persists_through_a_round_trip_sr028(policy):
    state, _ = policy.apply_event(policy.default_state(), {"kind": "set_output", "output": "mute"})
    reloaded = policy.normalize(json.loads(json.dumps(state)))
    assert reloaded["output"] == "mute"
    # Owner ruling G: the position is the memory, so re-applying it must not
    # move it. This is what the boot and resume units depend on.
    assert policy.normalize(reloaded) == reloaded


def test_volume_is_remembered_per_output_ruling_f_sr028(policy):
    state = policy.default_state()
    state, _ = policy.apply_event(state, {"kind": "set_output", "output": "speaker"})
    state, _ = policy.apply_event(state, {"kind": "set_volume", "level": 80})
    state, _ = policy.apply_event(state, {"kind": "headset", "present": True})
    assert state["output"] == "headset"
    state, _ = policy.apply_event(state, {"kind": "set_volume", "level": 20})
    assert policy.volume_of(state, "headset") == 20
    state, _ = policy.apply_event(state, {"kind": "set_output", "output": "speaker"})
    assert policy.volume_of(state) == 80, "switching back must restore the speaker level"


def test_a_rocker_press_moves_only_the_selected_outputs_memory_sr028(policy):
    state = policy.default_state()
    state, _ = policy.apply_event(state, {"kind": "set_volume", "level": 50})
    before_headset = policy.volume_of(state, "headset")
    state, lines = policy.apply_event(state, {"kind": "nudge_volume", "louder": True})
    assert policy.volume_of(state, "speaker") == 50 + policy.VOLUME_STEP
    assert policy.volume_of(state, "headset") == before_headset
    assert any("volume" in line for line in lines)


@pytest.mark.parametrize("level,expected", [(-5, 0), (0, 0), (100, 100), (400, 100)])
def test_volume_is_clamped_not_refused_sr028(policy, level, expected):
    state, _ = policy.apply_event(policy.default_state(), {"kind": "set_volume", "level": level})
    assert policy.volume_of(state) == expected


def test_the_rocker_is_journaled_and_dropped_in_mute_sr028(policy):
    state, _ = policy.apply_event(policy.default_state(), {"kind": "set_output", "output": "mute"})
    state, lines = policy.apply_event(state, {"kind": "nudge_volume", "louder": True})
    assert state["volume"] == policy.default_state()["volume"]
    assert any("ignored" in line for line in lines)


def test_the_adapter_appearing_flips_speaker_to_headset_once_d5_sr028(policy):
    state = policy.default_state()
    state, lines = policy.apply_event(state, {"kind": "headset", "present": True})
    assert state["output"] == "headset"
    assert any("auto-switch" in line for line in lines)
    # The Owner switches back; a udev `change` on the same, still-present
    # adapter must not drag them to the headset again.
    state, _ = policy.apply_event(state, {"kind": "set_output", "output": "speaker"})
    state, lines = policy.apply_event(state, {"kind": "headset", "present": True})
    assert state["output"] == "speaker"
    # The adapter never went anywhere, so this is not an arrival at all -- and
    # the latch it does not spend is the one the NEXT real plug needs.
    assert any("already present" in line for line in lines)
    assert state["headset_autoswitch_armed"] is False, "already spent by the first add"


def test_unplugging_re_arms_the_one_shot_sr028(policy):
    state = policy.default_state()
    state, _ = policy.apply_event(state, {"kind": "headset", "present": True})
    state, _ = policy.apply_event(state, {"kind": "set_output", "output": "speaker"})
    state, _ = policy.apply_event(state, {"kind": "headset", "present": False})
    state, _ = policy.apply_event(state, {"kind": "headset", "present": True})
    assert state["output"] == "headset", "a fresh plug is a fresh event"


def test_the_auto_switch_never_overrides_mute_sr028(policy):
    state, _ = policy.apply_event(policy.default_state(), {"kind": "set_output", "output": "mute"})
    state, _ = policy.apply_event(state, {"kind": "headset", "present": True})
    assert state["output"] == "mute", "plugging a headset must not un-mute the panel"


def test_headset_selected_but_absent_is_silence_everywhere_ruling_7_sr028(policy):
    state = policy.default_state()
    state, _ = policy.apply_event(state, {"kind": "headset", "present": True})
    state, lines = policy.apply_event(state, {"kind": "headset", "present": False})
    assert state["output"] == "headset", "the mode stays selected (D3)"
    assert policy.audible(state) is False
    assert policy.unavailable_reason(state) == "headset_absent"
    plan = policy.plan(state)
    assert not any(plan["legs"].values()), "no leg may run"
    assert plan["adapter_muted"] and plan["headset_muted"]
    assert any("silent" in line for line in lines)


def test_input_mute_is_a_separate_button_ruling_e_sr028(policy):
    state, _ = policy.apply_event(policy.default_state(), {"kind": "set_input_mute", "muted": True})
    assert state["input_muted"] is True
    # Output mute does not touch it, and it does not touch the output.
    state, _ = policy.apply_event(state, {"kind": "set_output", "output": "mute"})
    assert state["input_muted"] is True
    assert policy.plan(state)["input_muted"] is True


def test_speaker_runs_the_tap_leg_and_headset_does_not_sr028(policy):
    speaker = policy.plan(policy.default_state())
    assert speaker["legs"]["wall-bus-speaker.service"] is True
    assert speaker["legs"]["wall-speaker-out.service"] is True
    assert speaker["legs"]["wall-bus-headset.service"] is False
    state, _ = policy.apply_event(policy.default_state(), {"kind": "headset", "present": True})
    headset = policy.plan(state)
    assert headset["legs"]["wall-bus-headset.service"] is True
    assert not headset["legs"]["wall-bus-speaker.service"]
    # STEP 4 CHANGED THIS AND THE CHANGE IS DELIBERATE. The adapter's mute is
    # ONE boolean over all eight channels (numid 7, measured 2026-09-14), and in
    # Headset position item 23 D3 still wants the headset's microphone on the
    # adapter's REAR pair, which is the desktop's input. Muting the card would
    # silence that too, and the card cannot say "front off, rear on". So it is
    # muted only when nothing at all is meant to leave it, and the separation is
    # the two generated route tables' explicit zeros (asserted further down).
    assert headset["adapter_muted"] is False
    assert headset["mic_live"] is True
    # ... and it IS muted the moment no mic leg wants it either.
    silent, _ = policy.apply_event(state, {"kind": "set_input_mute", "muted": True})
    assert policy.plan(silent)["adapter_muted"] is True


@pytest.mark.parametrize("event", [
    {"kind": "set_output", "output": "speakers"},
    {"kind": "set_output"},
    {"kind": "set_input_mute", "muted": "yes"},
    {"kind": "set_volume", "level": True},
    {"kind": "nudge_volume", "louder": 1},
    {"kind": "headset", "present": "add"},
    {"kind": "reboot"},
])
def test_a_malformed_event_is_refused_loudly_sr028(policy, event):
    with pytest.raises(policy.StateError):
        policy.apply_event(policy.default_state(), event)


@pytest.mark.parametrize("raw", [None, [], "speaker", {"output": "banana"},
                                 {"volume": {"speaker": "loud"}},
                                 {"volume": {"speaker": True}}])
def test_a_corrupt_state_file_falls_back_field_by_field_sr028(policy, raw):
    state = policy.normalize(raw)
    assert state["output"] in policy.OUTPUTS
    assert policy.volume_of(state, "speaker") == policy.STATE_SCHEMA["volume"]["speaker"]


def test_events_do_not_mutate_the_state_they_were_given_sr028(policy):
    original = policy.default_state()
    snapshot = json.dumps(original, sort_keys=True)
    policy.apply_event(original, {"kind": "set_output", "output": "mute"})
    assert json.dumps(original, sort_keys=True) == snapshot


# ── the applier shell ──────────────────────────────────────────────────────

def run_applier(tmp_path, *arguments, mode="bus"):
    """Drive wall-audio-output --dry-run against a throwaway state file."""
    state = tmp_path / "audio-state.json"
    command = [sys.executable, str(APPLIER), "--dry-run", "--state", str(state), *arguments]
    done = subprocess.run(command, capture_output=True, text=True,
                          env={"PATH": "/usr/bin:/bin", "WALL_AUDIO_MODE_OVERRIDE": mode,
                               "SystemRoot": "C:\\Windows"})
    return done


def test_the_applier_stops_before_it_starts_and_levels_last_sr028(applier, policy):
    """The order is stop, mute, start, level -- see apply_plan's docstring."""
    recorder = applier.Applier(dry_run=True)
    state = policy.default_state()
    applier.apply_plan(state, recorder)
    verbs = [(argv[0].rsplit("/", 1)[-1], argv[1:3]) for argv in recorder.commands]
    systemctl = [index for index, (tool, _) in enumerate(verbs) if tool == "systemctl"]
    stops = [index for index in systemctl if recorder.commands[index][1] == "stop"]
    starts = [index for index in systemctl if recorder.commands[index][1] == "start"]
    assert stops and starts and max(stops) < min(starts)
    assert recorder.commands[-1][1:] == ["-c", "Loopback", "-q", "sset", "Bus", "60%"]


def test_the_applier_runs_no_leg_when_the_headset_is_absent_sr028(applier, policy):
    state, _ = policy.apply_event(policy.default_state(), {"kind": "headset", "present": True})
    state, _ = policy.apply_event(state, {"kind": "headset", "present": False})
    recorder = applier.Applier(dry_run=True)
    applier.apply_plan(state, recorder)
    assert not any(argv[1] == "start" for argv in recorder.commands if "systemctl" in argv[0])
    mutes = [argv for argv in recorder.commands if "amixer" in argv[0] and "Speaker" in argv]
    assert mutes and all("mute" in argv for argv in mutes)


def fake_proc_asound(root, cards):
    """A /proc/asound as the panel really has one (read back over ssh 2026-09-13).

    Each card is a directory with `usbid` and `id`; the id-named symlinks the
    real procfs also carries are deliberately NOT built, because the code must
    not depend on them.
    """
    for index, usbid, card_id in cards:
        card = root / ("card%d" % index)
        card.mkdir(parents=True)
        (card / "usbid").write_text(usbid + "\n", encoding="utf-8")
        (card / "id").write_text(card_id + "\n", encoding="utf-8")
    return root


def test_the_headset_card_is_resolved_by_usb_id_not_by_name_sr028(applier, tmp_path):
    """The adapter enumerates as the generic id "Device"; the USB id is the fact."""
    proc = fake_proc_asound(tmp_path / "asound",
                            [(1, "0d8c:0014", "Device"), (3, "0d8c:0102", "ICUSBAUDIO7D")])
    assert applier.headset_card(proc) == "Device"
    # A second nameless adapter shifts the id; the USB id still finds it.
    other = fake_proc_asound(tmp_path / "asound2",
                             [(1, "0d8c:0099", "Device"), (2, "0d8c:0014", "Device_1")])
    assert applier.headset_card(other) == "Device_1"


def test_a_card_id_that_cannot_be_used_is_refused_not_passed_on_sr028(applier, tmp_path):
    """An id with whitespace would be unquotable in the EnvironmentFile."""
    proc = fake_proc_asound(tmp_path / "asound", [(1, "0d8c:0014", "USB Audio")])
    assert applier.headset_card(proc) is None


def test_no_headset_adapter_resolves_to_nothing_sr028(applier, tmp_path):
    proc = fake_proc_asound(tmp_path / "asound", [(3, "0d8c:0102", "ICUSBAUDIO7D")])
    assert applier.headset_card(proc) is None


@pytest.mark.parametrize("raw,reason", [
    ('{"version": 2, "seq": 1, "event": {"kind": "set_output", "output": "mute"}}', "envelope"),
    ('{"version": 1, "seq": -1, "event": {"kind": "set_output", "output": "mute"}}', "seq"),
    ('{"version": 1, "seq": 1, "event": {"kind": "headset", "present": true}}', "kind"),
    ('not json at all', "unusable"),
])
def test_a_request_the_broker_must_not_make_is_refused_sr028(applier, tmp_path, raw, reason):
    request = tmp_path / "request.json"
    request.write_text(raw, encoding="utf-8")
    assert applier.read_request(request) is None, reason


def test_an_identical_request_is_not_replayed_sr028(applier, tmp_path):
    """systemd.path fires on every close-write; a replayed press walks the room down.

    The high-water mark is the `request_seq` recorded in the state file, in the
    same atomic write as the change it caused.
    """
    request = tmp_path / "request.json"
    request.write_text(json.dumps({"version": 1, "seq": 4,
                                   "event": {"kind": "nudge_volume", "louder": False}}),
                       encoding="utf-8")
    first = applier.read_request(request, -1)
    assert first is not None and first[0] == 4
    assert applier.read_request(request, 4) is None, "the same request must not replay"
    assert applier.read_request(request, 9) is None, "nor an older one after a newer"
    request.write_text(json.dumps({"version": 1, "seq": 5,
                                   "event": {"kind": "nudge_volume", "louder": False}}),
                       encoding="utf-8")
    assert applier.read_request(request, 4)[0] == 5


def test_the_state_file_is_replaced_in_one_rename_sr028(applier, tmp_path):
    target = tmp_path / "audio-state.json"
    applier.write_atomic(target, "first\n")
    applier.write_atomic(target, "second\n")
    assert target.read_text(encoding="utf-8") == "second\n"
    assert not list(tmp_path.glob("*.new")), "no temporary file may survive"


# ── the graph, the units and the rules ─────────────────────────────────────

def read(path):
    return Path(path).read_text(encoding="utf-8")


def test_every_direct_plugin_has_a_single_card_slave_ruling_9_sr028():
    """No dmix across cards: the clocks are joined by forwarders, not by dmix."""
    conf = read(BUS_CONF)
    blocks = [block for block in conf.split("pcm.")[1:]
              if block.lstrip().startswith(("bus_mix", "bus_monitor", "speaker_tap"))
              or "type dmix" in block.split("pcm.")[0]]
    for name, card in (("bus_mix", "card_loop_play"), ("bus_monitor", "card_loop_cap"),
                       ("speaker_tap_mix", "card_loop_tap_play"),
                       ("speaker_tap", "card_loop_tap_cap"), ("spdif_in", "card_usb")):
        section = conf.split("pcm." + name + " {", 1)[1].split("\n}", 1)[0]
        assert section.count("pcm ") == 1, name
        assert card in section, name
    assert blocks, "no direct plugin was inspected at all"


def test_the_three_sources_land_on_one_bus_sr028():
    """Bluetooth, the desktop and the kiosk: one dmix, so all three are audible."""
    conf = read(BUS_CONF)
    # The kiosk and bluealsa-aplay both open `default`.
    default = conf.split("pcm.!default {", 1)[1].split("}", 1)[0]
    assert "bus_mix" in default
    # The desktop's S/PDIF is forwarded onto the same bus by its own unit.
    spdif = read(WALL / "wall-spdif-in.service")
    assert "--cdevice spdif_in" in spdif and "--pdevice spdif_level" in spdif
    level = conf.split("pcm.spdif_level {", 1)[1].split("\npcm.", 1)[0]
    assert 'slave.pcm "bus"' in level, "through its own level, onto the same bus"
    assert "'IEC958 In'" in spdif, "the capture selector must leave Line (finding 6)"


def test_the_detector_taps_after_the_switch_and_never_a_source_finding_2_sr028():
    detector = read(WALL / "panel-amp-trigger.py")
    module = load(WALL / "panel-amp-trigger.py", "panel_amp_trigger")
    assert module.sources_for("bus") == (("speaker_tap", 0.0),)
    assert module.sources_for("trigger") == module.SOURCES
    for source in ("linein_shared", "kiosk_monitor", "spdif_in", "bus_monitor"):
        assert source not in [pcm for pcm, _ in module.sources_for("bus")]
    assert "COMMANDING_MODES" in detector
    assert module.current_mode.__doc__ and "bus" in module.current_mode.__doc__


def test_the_hold_off_is_untouched_by_the_switch_owner_amendment_sr028():
    """Leaving Speaker must not open the relay early: the tap goes quiet instead.

    The evidence is negative and deliberate -- there is no mode branch in the
    actuator path at all, so the only thing that can drop the amplifier is the
    ordinary WALL_AMP_HOLD_OFF_SECONDS idle.
    """
    detector = read(WALL / "panel-amp-trigger.py")
    hold_off_block = detector.split("HOLD_OFF_SECONDS")[0]
    assert "ensure_off" not in hold_off_block.split("def sources_for")[-1]
    # SR-140 changed this line honestly. The actuator used to read nothing of
    # the switch; it now reads the stored position and the sleep preference,
    # READ-ONLY, to decide whether to follow the screen. It still never writes
    # the state file, and the hold-off itself still has no mode branch.
    assert detector.count("AUDIO_STATE_FILE") == 2, "the constant and one read-only default arg"
    assert "audio-state.json" in detector
    for writer in ('open(AUDIO_STATE_FILE, "w', "os.replace(AUDIO_STATE_FILE", "write_atomic"):
        assert writer not in detector


def test_the_speaker_leg_carries_the_volume_and_the_tap_does_not_sr028():
    """A quiet room must not switch the amplifier off (the tap is pre-volume)."""
    conf = read(BUS_CONF)
    tap_leg = read(WALL / "wall-bus-speaker.service")
    out_leg = read(WALL / "wall-speaker-out.service")
    assert "--pdevice speaker_tap_mix" in tap_leg
    assert "--cdevice speaker_tap" in out_leg and "--pdevice speaker_out" in out_leg
    speaker_out = conf.split("pcm.speaker_out {", 1)[1].split("\npcm.", 1)[0]
    assert "type softvol" in speaker_out
    assert 'name "Bus Playback Volume"' in speaker_out and 'card "Loopback"' in speaker_out


def test_both_legs_share_one_control_on_an_always_present_card_ruling_f_sr028():
    """FOUR legs now, still one control. The Panel position added `builtin_out`; B4 gave the Headset position a second
    destination -- a Bluetooth headset -- and the Owner's remembered level has
    to act on it too, or the rocker does nothing in the one position where the
    output is on somebody's head. Every leg that plays the bus declares the SAME
    control on the SAME always-present card."""
    conf = read(BUS_CONF)
    assert conf.count('name "Bus Playback Volume"') == 4
    # Four volume controls, the speaker leg's fade stage (SR-140) and the
    # desktop's level (SR-144): all on the always-present card.
    assert conf.count('card "Loopback"') == 6, "not on an adapter that can be unplugged"
    for chain in ("speaker_out", "headset_out", "bt_headset_out", "builtin_out"):
        block = conf.split("pcm.%s {" % chain, 1)[1].split("\npcm.", 1)[0]
        assert "type softvol" in block, chain
        assert 'name "Bus Playback Volume"' in block, chain


def test_the_headset_card_reaches_alsa_through_the_environment_sr028():
    conf = read(BUS_CONF)
    headset = conf.split("pcm.headset_out {", 1)[1].split("\npcm.", 1)[0]
    assert "@func getenv" in headset and "WALL_AUDIO_HEADSET_CARD" in headset
    unit = read(WALL / "wall-bus-headset.service")
    assert "EnvironmentFile=-/run/wall-panel/audio-headset.env" in unit


def test_the_loopback_has_a_substream_for_the_tap_sr028():
    assert "pcm_substreams=4" in read(WALL / "wall-aloop.conf")
    for name in ("card_loop_tap_play", "card_loop_tap_cap", "ctl.card_loop_ctl"):
        assert name in read(WALL / "audio-cards.conf.example")
        assert name in read(WALL / "wall-firstboot.sh")


def test_the_headset_adapter_has_its_own_alias_sr028():
    rules = read(WALL / "91-wall-headset-adapter.rules")
    assert '"0d8c"' in rules and '"0014"' in rules
    assert 'ENV{SYSTEMD_ALIAS}="/dev/wall_headset_adapter"' in rules
    assert 'ACTION=="remove", GOTO=' in rules, "the tag must be set on every non-remove event"
    assert "wall_audio_adapter" not in rules, "a headset replug must not cycle the amplifier units"
    presence = read(WALL / "wall-headset-present.service")
    assert "BindsTo=dev-wall_headset_adapter.device" in presence
    assert "RemainAfterExit=yes" in presence, "without it there is no remove half"
    assert "ExecStop=/usr/local/sbin/wall-audio-output headset remove" in presence


@pytest.mark.parametrize("unit", ["wall-spdif-in.service", "wall-bus-speaker.service",
                                  "wall-speaker-out.service", "wall-bus-headset.service"])
def test_every_forwarder_is_bound_guarded_and_mode_gated_sr028(unit):
    text = read(WALL / unit)
    assert "BindsTo=dev-wall_" in text, "item 25: follow the device, not the port"
    assert "wall-alsaloop-guard.py" in text, "a bare alsaloop never exits when it wedges"
    assert "audio-mode" in text and "= bus" in text
    assert "SupplementaryGroups=audio" in text, "the dmix segments carry ipc_gid=audio"


@pytest.mark.parametrize("unit", ["wall-bus-speaker.service", "wall-speaker-out.service",
                                  "wall-bus-headset.service"])
def test_a_leg_is_never_enabled_sr028(unit):
    """A boot must not start audio in a position the Owner did not leave it in."""
    assert "[Install]" not in read(WALL / unit)


def test_the_switch_survives_reboot_and_resume_ruling_g_sr028():
    """Two units, because one cannot do both.

    The boot unit is RemainAfterExit=yes and therefore stays active for the life
    of the boot; wanting THAT from a sleep target would start an already-active
    unit and run nothing -- a silent no-op with a green status above it.
    """
    boot = read(WALL / "wall-audio-state.service")
    resume = read(WALL / "wall-audio-resume.service")
    assert "apply-state" in boot and "apply-state" in resume
    assert "RemainAfterExit=yes" in boot
    resume_service = resume.split("[Service]")[1].split("[Install]")[0]
    assert "RemainAfterExit" not in resume_service, "every resume must run it again"
    assert boot.split("[Install]")[1].strip() == "WantedBy=multi-user.target"
    install = resume.split("[Install]")[1]
    for target in ("suspend.target", "hibernate.target", "hybrid-sleep.target",
                   "suspend-then-hibernate.target"):
        assert target in install and target in resume.split("[Service]")[0]


def test_the_level_is_retried_until_the_control_exists_sr028(applier, policy):
    """softvol creates its control on first open, and `systemctl start` does not wait.

    Setting the level once, immediately, would leave a freshly started leg at the
    plugin default -- which is full scale, the loudest possible way to be wrong.
    """
    class Reply:
        """What subprocess.run returns; amixer answers this until the PCM opens."""

        def __init__(self, returncode):
            self.returncode = returncode
            self.stdout = ""
            self.stderr = "amixer: Unable to find simple control 'Bus',0"

    def amixer_that_succeeds_on(attempt_number, counter):
        def run(argv, **kwargs):
            counter.append(argv)
            return Reply(0 if len(counter) >= attempt_number else 1)
        return run

    calls = []
    shell = applier.Applier(run=amixer_that_succeeds_on(5, calls))
    assert applier.set_bus_level(shell, "Loopback", 60, sleep=lambda _: None) is True
    assert len(calls) == 5, "it must keep looking while a leg is starting"

    calls = []
    shell = applier.Applier(run=amixer_that_succeeds_on(999, calls))
    assert applier.set_bus_level(shell, "Loopback", 60, sleep=lambda _: None) is False
    assert len(calls) == applier.BUS_CONTROL_ATTEMPTS, "and give up, bounded"

    # With no leg running the control legitimately does not exist: one attempt.
    calls = []
    shell = applier.Applier(run=amixer_that_succeeds_on(999, calls))
    assert applier.set_bus_level(shell, "Loopback", 0, expected=False,
                                 sleep=lambda _: None) is True
    assert len(calls) == 1


def test_a_repaired_state_file_says_what_it_replaced_sr028(applier, tmp_path):
    """The check must compare the LOADED document with the normalized one.

    Comparing the normalized state with itself is equal by construction, which
    is how a partial file gets silently corrected to speaker at whatever level
    the defaults carry -- with nothing in the journal to find afterwards.
    """
    state_file = tmp_path / "audio-state.json"
    state_file.write_text(json.dumps({"output": "banana", "input_muted": "yes"}),
                          encoding="utf-8")
    state, note = applier.load_state(state_file)
    assert state["output"] == "speaker"
    assert note and "output" in note and "input_muted" in note
    # A state the applier itself wrote is not "repaired" on the way back in.
    applier.save_state(state, state_file)
    assert applier.load_state(state_file)[1] is None


def test_one_apply_at_a_time_sr028(applier):
    """Four callers, one graph: udev, the rocker, a broker request, boot/resume."""
    source = read(APPLIER)
    assert "def apply_lock(" in source
    assert "with apply_lock(" in source
    assert "LOCK_EX" in source
    # The lock must wrap the whole read-decide-write-apply, not just the write.
    # The LAST one: `trim` also takes the lock now (review, step 3), and it is
    # written first in main(). The apply's own is the one this test is about.
    locked = source.split("with apply_lock(")[-1]
    assert "_locked_apply(arguments)" in locked
    # And trim's, which review added after finding that a trim could restart a
    # leg an apply had just stopped for Mute.
    assert "with apply_lock(" in source.split('command == "trim"', 1)[1][:200]


def test_the_broker_reaches_root_through_one_watched_file_sr028():
    path_unit = read(WALL / "wall-audio-apply.path")
    assert "PathChanged=/run/wall-audio-router/request.json" in path_unit
    service = read(WALL / "wall-audio-apply.service")
    assert "Type=oneshot" in service and "apply-request" in service


def test_bus_mode_is_additive_so_trigger_mode_is_the_rollback_sr028():
    mode = read(WALL / "wall-audio-mode")
    assert "trigger|panel|bus" in mode
    assert "apply_bus()" in mode
    assert read(WALL / "asound-trigger-mode.conf").count("pcm.speaker_shared"), "trigger mode intact"
    assert "unit disable wall-line-in.service" in mode, "one capture stream, one selector"


def test_the_mode_script_stops_the_new_forwarders_before_sweeping_ipc_sr028():
    mode = read(WALL / "wall-audio-mode")
    stop_block = mode.split("clear_ipc\n", 1)[0]
    for unit in ("wall-spdif-in.service", "wall-bus-speaker.service",
                 "wall-speaker-out.service", "wall-bus-headset.service"):
        assert unit in stop_block, "a leg still attached leaves a stale segment behind"


def test_the_rocker_asks_the_switch_rather_than_a_card_in_bus_mode_ruling_f_sr028():
    # Read rather than imported: the module asserts a Linux struct size at
    # import time, and this assertion is about what it DOES, not where it runs.
    keys = read(WALL / "panel-volume-keys.py")
    assert 'VOLUME_SOCKET = "/run/wall-volume-request.sock"' in keys
    # SINCE 2026-09-19 IT ASKS FOR AN ABSOLUTE TARGET, NOT A RELATIVE NUDGE,
    # and the difference is the point of the guard: a relative `up:N` applies
    # to whichever output is selected when it eventually runs, half a second
    # later. The request now names the mode, output, level and state revision
    # it was computed on, and the applier compare-and-sets against them.
    assert 'payload = ("set:%d:%s:%s:%d:%d"' in keys
    assert "def make_backend():" in keys
    assert 'return BusBackend() if mode == "bus" else PhysicalBackend(mode)' in keys
    # The mute key WAS inert in bus mode until the switch had a previous-output
    # memory (step 5); a one-way mute from a key that cannot un-mute would
    # strand the panel silent for anyone not standing at it. Since 2026-11-07
    # the state carries `mute_return`, so the key is a TOGGLE, sent as fixed
    # bytes that only the applier interprets.
    assert "mute key ignored in bus mode" not in keys
    assert 'self.backend._round_trip(b"mute-toggle")' in keys
    assert "muter.request()" in keys


# ── the broker's half of the switch ────────────────────────────────────────

def test_set_output_is_not_select_output_sr028():
    """The two names that look alike: one is a Bluetooth alias, one is the switch."""
    routing = import_panel_audio("routing")
    routing.validate_action("set_output", {"output": "headset"})
    with pytest.raises(routing.PolicyError):
        routing.validate_action("set_output", {"alias": "speaker"})
    with pytest.raises(routing.PolicyError):
        routing.validate_action("set_output", {"output": "loudspeaker"})
    with pytest.raises(routing.PolicyError):
        routing.validate_action("select_output", {"output": "speaker"})
    routing.validate_action("set_input_mute", {"muted": True})
    with pytest.raises(routing.PolicyError):
        routing.validate_action("set_input_mute", {"muted": "on"})


def test_a_request_sequence_survives_a_broker_restart_sr028():
    """A per-lifetime counter would be silently discarded after a restart.

    The applier persists the high-water mark in the state file, so a producer
    that starts again from zero would have every request below the previous
    lifetime's last value thrown away, and the switch would simply stop
    responding with no error anywhere.
    """
    request = import_panel_audio("switch_request")
    # A wall clock, so a process that restarts still produces a larger number.
    assert request.next_seq() > 0
    # The clock is read in nanoseconds and the sequence is MICROSECONDS: a
    # nanosecond epoch is past JavaScript's safe-integer range, and the shell
    # compares this number against the applier's mark with Number.isSafeInteger,
    # so it would have silently skipped the comparison it depends on.
    assert request.next_seq(clock=lambda: 7_000) == 7
    assert request.next_seq(clock=lambda: 8_000) > request.next_seq(clock=lambda: 7_000)
    assert request.next_seq() < 2 ** 53 - 1
    # And it is what the envelope accepts.
    request.envelope(request.next_seq(), {"kind": "nudge_volume", "louder": True})


def test_the_switch_request_carries_no_hardware_name_sr028(tmp_path):
    request = import_panel_audio("switch_request")
    written = request.write(1, {"kind": "set_output", "output": "mute"},
                            tmp_path / "request.json")
    payload = json.loads(written.read_text(encoding="utf-8"))
    assert payload == {"version": 1, "seq": 1,
                       "event": {"kind": "set_output", "output": "mute"}}
    for refused in ({"kind": "headset", "present": True},
                    {"kind": "set_output", "output": "mute", "card": "Device"},
                    {"kind": "set_output"}):
        with pytest.raises(request.RequestError):
            request.envelope(2, refused)
    with pytest.raises(request.RequestError):
        request.envelope(True, {"kind": "nudge_volume", "louder": True})


def test_a_lost_switch_request_is_not_settled_by_the_mute_control_sr028():
    """Reconciling set_output on the mute block would claim an unlooked-at state."""
    router = import_panel_audio("audio_router")
    assert router.OBSERVABLE_BLOCK["set_output"] == "switch"
    assert router.OBSERVABLE_BLOCK["set_mute"] == "mute"


# -- the boot/power-cycle ruling (Owner, 2026-09-13) ------------------------
#
# Measured on the panel at 23:18 that evening: a power cycle with the USB
# headset adapter already plugged in brought the panel back on Headset although
# it was left on Speaker -- wall-headset-present.service ran at boot, logged
# "headset adapter present", and fired the one-shot. The Owner's ruling: the
# position must persist through a power cycle, including the last setting,
# regardless of whether the adapter is plugged in over the boot; the dynamic
# switch on plug-in is an EVENT, and over a boot we do not know when that event
# occurred or whether it is still relevant.

def test_a_coldplug_adapter_never_moves_the_switch_owner_ruling_sr028(policy):
    """The whole ruling, in the pure core."""
    state = policy.default_state()
    assert state["output"] == "speaker"
    state, lines = policy.apply_event(
        state, {"kind": "headset", "present": True, "boot": True})
    assert state["output"] == "speaker", "a power cycle keeps the Owner's position"
    assert state["headset_present"] is True, "presence is still a recorded fact"
    assert not any("auto-switch speaker -> headset" in line for line in lines)
    assert any("no auto-switch" in line for line in lines), "and it says why"


def test_a_coldplug_adapter_leaves_no_pending_event_behind_it_sr028(policy):
    """Present across the boot => the latch is SPENT, so nothing fires later."""
    state, _ = policy.apply_event(policy.default_state(),
                                  {"kind": "headset", "present": True, "boot": True})
    assert state["headset_autoswitch_armed"] is False
    # A udev `change` on that same, stationary adapter must still do nothing.
    state, lines = policy.apply_event(state, {"kind": "headset", "present": True})
    assert state["output"] == "speaker"
    assert any("already present" in line for line in lines), "nothing arrived"


def test_an_adapter_absent_across_the_boot_arms_the_next_real_plug_sr028(policy):
    """Acceptance check 8 must still pass on a panel that booted bare."""
    state, _ = policy.apply_event(policy.default_state(),
                                  {"kind": "headset", "present": False, "boot": True})
    assert state["headset_autoswitch_armed"] is True
    state, lines = policy.apply_event(state, {"kind": "headset", "present": True})
    assert state["output"] == "headset"
    assert any("auto-switch speaker -> headset" in line for line in lines)


def test_a_coldplug_report_never_unmutes_or_re_selects_sr028(policy):
    """It records, and that is all: mute and headset-selected both stand."""
    for position in ("mute", "headset"):
        state, _ = policy.apply_event(policy.default_state(),
                                      {"kind": "set_output", "output": position})
        state, _ = policy.apply_event(state,
                                      {"kind": "headset", "present": True, "boot": True})
        assert state["output"] == position


def test_a_boot_flag_that_is_not_a_boolean_is_refused_sr028(policy):
    with pytest.raises(policy.StateError):
        policy.apply_event(policy.default_state(),
                           {"kind": "headset", "present": True, "boot": "yes"})


def test_coldplug_is_told_from_a_plug_by_two_monotonic_marks_sr028(applier):
    """is_boot_presence gate 2: did this device predate the stored position?

    The device's USEC_INITIALIZED is when udev first processed it; the stamp is
    what apply-state sampled when it began applying the stored position. Earlier
    means it was there across the boot.
    """
    up = dict(system_up=True)
    assert applier.is_boot_presence(1000, stamp=5000, **up) is True
    assert applier.is_boot_presence(5000, stamp=5000, **up) is True, "the same instant is cold"
    assert applier.is_boot_presence(9000, stamp=5000, **up) is False, "later is a plug event"


def test_a_boot_that_has_not_finished_can_never_auto_switch_sr028(applier, monkeypatch):
    """Gate 1, and the reason systemd-udev-settle was dropped.

    Review was right that settle only drains the queue it can SEE: an adapter
    behind a slow hub enumerating a second after settle returned would have had
    USEC_INITIALIZED later than the stamp and fired the one-shot against the
    ruling. While systemd still says `starting`, coldplug is still plausible and
    the Owner's position wins -- and a slow boot stays `starting` for longer all
    by itself, so there is no number here to get wrong.
    """
    assert applier.is_boot_presence(999_999_999, stamp=1, system_up=False) is True
    # `system_up=None` is the "not supplied" sentinel, NOT "unanswerable": the
    # function then goes and asks system_is_up() itself. Passing None here
    # therefore asserted nothing on any machine that HAS systemd -- including
    # the panel, which is the only machine that matters -- and passed on the dev
    # box only because `systemctl` is missing there. Found running this suite
    # under `wsl -d Ubuntu` for the step-4 ALSA proof, 2026-09-14. The claim is
    # about an unanswerable gate 1, so the unanswerable thing is what is stubbed.
    monkeypatch.setattr(applier, "system_is_up", lambda *a, **k: None)
    assert applier.is_boot_presence(999_999_999, stamp=1) is True, \
        "an unanswerable gate is coldplug too"


def test_an_unknown_device_age_fails_towards_the_owners_position_sr028(applier, monkeypatch):
    """Every doubt inside a booted system resolves to coldplug."""
    assert applier.is_boot_presence(None, stamp=5000, system_up=True) is True
    monkeypatch.setattr(applier, "read_boot_stamp", lambda *a, **k: None)
    # A booted system with no stamp at all: /run cleared, or the state unit
    # never ran. A genuine plug must still work; what stops this fallback from
    # firing on a device that never went anywhere is the policy's own refusal to
    # auto-switch for an adapter it already believed present.
    assert applier.is_boot_presence(9000, stamp=None, system_up=True) is False


def test_the_boot_stamp_is_monotonic_and_lives_in_run_sr028(applier, tmp_path):
    stamp = tmp_path / "audio-boot-apply.json"
    applier.write_boot_stamp(stamp)
    value = applier.read_boot_stamp(stamp)
    assert isinstance(value, int) and value >= 0
    assert applier.BOOT_STAMP.name == "audio-boot-apply.json"
    assert "run" in applier.BOOT_STAMP.parts, "it describes THIS boot and vanishes with it"
    # A damaged or missing stamp reads as None, which is "coldplug".
    stamp.write_text("not json", encoding="utf-8")
    assert applier.read_boot_stamp(stamp) is None
    assert applier.read_boot_stamp(tmp_path / "absent.json") is None


def test_the_syspath_is_the_card_NUMBER_not_the_alsa_id_sr028(applier, tmp_path):
    """The bug review caught, and it silently killed every runtime auto-switch.

    sysfs names the class entry `cardN`; the ALSA id is what the adapter
    enumerates under ("Device" for this nameless C-Media part) and has no sysfs
    entry at all. Looking the id up under /sys/class/sound never resolves, so
    udevadm is never asked, so every plug reads as coldplug, forever.
    """
    proc = tmp_path / "asound"
    (proc / "card1").mkdir(parents=True)
    (proc / "card1" / "usbid").write_text("0d8c:0014\n", encoding="utf-8")
    (proc / "card1" / "id").write_text("Device\n", encoding="utf-8")
    sysfs = tmp_path / "sys"
    (sysfs / "card1").mkdir(parents=True)
    assert applier.headset_card(proc) == "Device", "the ALSA id, for amixer and alsaloop"
    resolved = applier.headset_syspath(proc, sysfs)
    assert resolved is not None, "a runtime plug that cannot be dated never switches"
    assert Path(resolved).name == "card1", "the card NUMBER is what sysfs knows"
    # Nothing plugged in: no path, and the caller reads that as coldplug.
    assert applier.headset_syspath(tmp_path / "empty", sysfs) is None


def test_a_report_for_an_adapter_already_present_is_not_an_arrival_sr028(policy):
    """A `udevadm trigger`, a restarted presence unit, a re-assert after resume.

    None of them is a plug, and none may spend the latch -- spending it here
    would eat the NEXT real plug.
    """
    state, _ = policy.apply_event(policy.default_state(),
                                  {"kind": "headset", "present": False, "boot": True})
    assert state["headset_autoswitch_armed"] is True
    state["headset_present"] = True          # as a previous apply recorded it
    state, lines = policy.apply_event(state, {"kind": "headset", "present": True})
    assert state["output"] == "speaker", "nothing arrived, so nothing moves"
    assert state["headset_autoswitch_armed"] is True, "and the latch is not eaten"
    assert any("already present" in line for line in lines)


def test_a_remove_is_always_a_runtime_event_sr028(applier):
    """A device that is not there cannot have been coldplugged."""
    assert applier.headset_event(False) == {"kind": "headset", "present": False,
                                           "boot": False, "via": "usb"}


def test_the_state_unit_does_not_lean_on_udev_settle_sr028():
    """Settle drains the queue it can SEE and promises nothing about later hardware.

    An adapter behind a slow hub that enumerates a second after settle returned
    would look like a runtime plug. The is-system-running gate covers that case
    honestly; settle would only have made the hole harder to see.
    """
    unit = read(WALL / "wall-audio-state.service")
    assert "Wants=systemd-udev-settle.service" not in unit
    assert "After=systemd-udev-trigger.service" in unit
    directives = [line for line in unit.splitlines() if not line.startswith("#")]
    assert not any("systemd-udev-settle" in line for line in directives)


def test_the_stored_position_is_applied_before_presence_is_acted_on_sr028():
    presence = read(WALL / "wall-headset-present.service")
    assert "After=wall-audio-state.service" in presence
    # Ordering only: a panel in trigger or panel mode has the state unit
    # disabled and the presence reporter must still record what is plugged in.
    assert "Requires=wall-audio-state.service" not in presence
    assert "Wants=wall-audio-state.service" not in presence


def test_the_udev_rule_does_not_pretend_to_know_the_event_kind_sr028():
    rules = read(WALL / "91-wall-headset-adapter.rules")
    assert "--boot" not in rules and "--runtime" not in rules, \
        "a flag baked into the rule would be wrong for every runtime re-trigger"


def test_apply_state_records_presence_and_stamps_the_boot_sr028(applier, tmp_path, monkeypatch):
    """The boot path end to end, through the real applier's own entry point."""
    state_file = tmp_path / "audio-state.json"
    stamp = tmp_path / "audio-boot-apply.json"
    monkeypatch.setattr(applier, "BOOT_STAMP", stamp)
    # apply-state takes the apply lock; on Linux that is a real flock under
    # /run/wall-panel, so it goes to the temp tree too (off Linux there is
    # no fcntl and the lock is never taken, which hid this on the dev PC).
    monkeypatch.setattr(applier, "LOCK_FILE", tmp_path / "audio-apply.lock")
    monkeypatch.setattr(applier, "headset_card", lambda *a, **k: "Device")
    monkeypatch.setattr(applier, "adapter_present", lambda *a, **k: True)
    monkeypatch.setattr(applier, "current_mode", lambda: "trigger")  # no hardware here
    state_file.write_text(json.dumps({"version": 1, "output": "speaker",
                                      "headset_autoswitch_armed": True}), encoding="utf-8")
    assert applier.main(["--state", str(state_file), "apply-state"]) == 0
    written = json.loads(state_file.read_text(encoding="utf-8"))
    assert written["output"] == "speaker", "the power cycle kept the Owner's position"
    assert written["headset_present"] is True
    assert written["headset_autoswitch_armed"] is False
    assert applier.read_boot_stamp(stamp) is not None


def test_the_stamp_is_sampled_before_the_apply_and_published_after_it_sr028(applier, tmp_path,
                                                                           monkeypatch):
    """Both halves matter, and review caught both.

    Publishing early would declare the boot settled while the legs were still
    moving, so an adapter enumerating in between would read as a plug event.
    Sampling late would classify a plug that arrived DURING the apply -- whose
    presence unit is sitting on the flock waiting for us -- as coldplug, and
    swallow a real one.
    """
    state_file = tmp_path / "audio-state.json"
    stamp = tmp_path / "audio-boot-apply.json"
    monkeypatch.setattr(applier, "BOOT_STAMP", stamp)
    monkeypatch.setattr(applier, "headset_card", lambda *a, **k: None)
    monkeypatch.setattr(applier, "adapter_present", lambda *a, **k: True)
    monkeypatch.setattr(applier, "current_mode", lambda: "bus")
    order = []

    def apply_plan(state, shell, adapter_ok=True):
        order.append("apply")
        assert not stamp.exists(), "the stamp must not be published mid-apply"
        return 0

    monkeypatch.setattr(applier, "apply_plan", apply_plan)
    before = int(time.monotonic() * 1_000_000)
    assert applier.main(["--state", str(state_file), "--dry-run", "apply-state"]) == 0
    after = int(time.monotonic() * 1_000_000)
    assert order == ["apply"]
    mark = applier.read_boot_stamp(stamp)
    assert before <= mark <= after


def test_apply_state_defers_successfully_until_the_audio_adapter_arrives_sr038(
        applier, tmp_path, monkeypatch):
    state_file = tmp_path / "audio-state.json"
    stamp = tmp_path / "audio-boot-apply.json"
    monkeypatch.setattr(applier, "BOOT_STAMP", stamp)
    # apply-state takes the apply lock; on Linux that is a real flock under
    # /run/wall-panel, so it goes to the temp tree too (off Linux there is
    # no fcntl and the lock is never taken, which hid this on the dev PC).
    monkeypatch.setattr(applier, "LOCK_FILE", tmp_path / "audio-apply.lock")
    monkeypatch.setattr(applier, "headset_card", lambda *a, **k: None)
    monkeypatch.setattr(applier, "current_mode", lambda: "bus")
    monkeypatch.setattr(applier, "adapter_present", lambda *a, **k: False)
    seen = []

    def apply_plan(state, shell, adapter_ok=True):
        seen.append(adapter_ok)
        return 0

    monkeypatch.setattr(applier, "apply_plan", apply_plan)
    # Speaker needs the adapter: its STARTS are deferred (apply_plan is told so),
    # while every stop and mute still runs.
    assert applier.main(["--state", str(state_file), "apply-state"]) == 0
    assert seen == [False]
    assert applier.read_boot_stamp(stamp) is not None


def test_a_negative_stamp_is_refused_sr028(applier, tmp_path):
    """It would sit before every real initialization time and make every
    coldplug a plug event -- the exact failure the stamp exists to prevent."""
    stamp = tmp_path / "audio-boot-apply.json"
    stamp.write_text(json.dumps({"monotonic_usec": -1}), encoding="utf-8")
    assert applier.read_boot_stamp(stamp) is None


def test_the_boot_finished_gate_reads_systemd_not_a_clock_sr028(applier):
    def answering(text):
        class Reply:
            returncode, stdout, stderr = 0, text, ""
        return lambda argv, **kwargs: Reply()

    assert applier.system_is_up(run=answering("running\n")) is True
    assert applier.system_is_up(run=answering("degraded\n")) is True
    assert applier.system_is_up(run=answering("starting\n")) is False
    assert applier.system_is_up(run=answering("initializing\n")) is False
    assert applier.system_is_up(run=answering("who knows\n")) is None

    def explodes(argv, **kwargs):
        raise OSError("no systemctl here")

    assert applier.system_is_up(run=explodes) is None


# -- the level, and the control that does not exist yet ---------------------

class _Reply:
    """What subprocess.run returns to the applier."""

    def __init__(self, returncode, stdout=None, stderr=None):
        self.returncode = returncode
        self.stdout = "" if stdout is None else stdout
        self.stderr = ("amixer: Unable to find simple control 'Bus',0"
                       if stderr is None else stderr)


def test_the_control_is_declared_and_set_before_the_leg_starts_sr028(applier, policy):
    """Measured 2026-09-13: `wall-audio-mode bus` logged `sset Bus 60%` failing.

    softvol creates its control when a CLIENT opens the PCM that declares it,
    and on the first apply after a whole-graph swap there may be no client for
    longer than any retry window worth having. So the applier opens the PCM
    itself. Review then found the ordering that mattered: created AFTER the
    forwarder is running, the control exists for a moment at the plugin default
    -- full scale -- with audio already flowing through it. So it is declared
    and set BEFORE the leg starts, and the retried set at the end stays as the
    belt to that brace.
    """
    recorder = applier.Applier(dry_run=True)
    applier.apply_plan(policy.default_state(), recorder)
    names = [argv[0].rsplit("/", 1)[-1] for argv in recorder.commands]
    assert "aplay" in names, "the applier declares the control itself"
    # The aplay that DECLARES the control, not the one that probes the speaker
    # chain: step 3 added a second no-frames open ahead of this one, and
    # index("aplay") would now find the probe.
    preopen = min(index for index, argv in enumerate(recorder.commands)
                  if names[index] == "aplay" and "speaker_out" in argv)
    assert recorder.commands[preopen][-1] == "/dev/zero" and recorder.commands[preopen][-3:-1] == ["-s", "1"], "one raw zero frame, nothing audible"
    assert "speaker_out" in recorder.commands[preopen], "the PCM that DECLARES the softvol"
    first_start = min(index for index, argv in enumerate(recorder.commands)
                      if names[index] == "systemctl" and argv[1] == "start")
    assert preopen < first_start, "a softvol created under a running leg starts at full scale"
    levels = [index for index, argv in enumerate(recorder.commands)
              if names[index] == "amixer" and "Bus" in argv]
    assert levels[0] > preopen and levels[0] < first_start, \
        "the remembered level is in place before a single frame is forwarded"
    assert levels[-1] == len(recorder.commands) - 1, "and re-asserted last, retried"


def test_the_pre_open_is_bounded_in_time_as_well_as_in_tries_sr028(applier):
    """It runs while the apply flock is held, so an ALSA open that wedges must
    not hold the switch for the caller's default timeout."""
    seen = {}

    def run(argv, **kwargs):
        seen[argv[0]] = kwargs.get("timeout")
        return _Reply(0)

    shell = applier.Applier(run=run)
    assert applier.declare_bus_control(shell, "speaker_out") is True
    assert seen["/usr/bin/aplay"] == 5


def test_the_pre_open_is_bounded_and_never_runs_with_no_leg_sr028(applier, policy):
    calls = []

    def always_fail(argv, **kwargs):
        calls.append(argv)
        return _Reply(1)

    shell = applier.Applier(run=always_fail)
    assert applier.set_bus_level(shell, "Loopback", 60, sleep=lambda _: None,
                                 pcm="speaker_out") is False
    assert len([a for a in calls if a[0].endswith("aplay")]) == 1
    assert len([a for a in calls if a[0].endswith("amixer")]) == applier.BUS_CONTROL_ATTEMPTS

    # Mute: no leg runs, so nothing is opened at all -- opening a PCM to create
    # a control would start audio nobody asked for.
    calls.clear()
    muted, _ = policy.apply_event(policy.default_state(),
                                  {"kind": "set_output", "output": "mute"})
    applier.apply_plan(muted, applier.Applier(dry_run=True))
    shell = applier.Applier(run=always_fail)
    # Mute, or headset with no adapter: the control legitimately does not exist
    # and opening a PCM to create one would start audio nobody asked for.
    assert applier.set_bus_level(shell, "Loopback", 0, expected=False,
                                 sleep=lambda _: None, pcm="speaker_out") is True
    assert not any(a[0].endswith("aplay") for a in calls)


def test_each_position_pre_opens_its_own_leg_sr028(applier):
    assert applier.BUS_CONTROL_PCM == {"speaker": "speaker_out", "headset": "headset_out",
                                       "builtin": "builtin_out"}
    conf = read(BUS_CONF)
    for pcm in applier.BUS_CONTROL_PCM.values():
        assert "pcm.%s {" % pcm in conf, "the pre-open must name a PCM that exists"
    assert "mute" not in applier.BUS_CONTROL_PCM, "there is nothing to open in Mute"


# -- the two install wrinkles seen live on 2026-09-13 -----------------------

def test_a_mode_switch_restarts_what_it_stopped_sr028():
    """Measured: after `wall-audio-mode bus`, bluealsa-aplay was left stopped.

    The script stops it unconditionally -- it is a client of `default` -- but
    only started it again if it was ENABLED, and a unit that is merely running
    reads as disabled. A mode switch may leave something off that was off; it
    may not turn off something that was on.
    """
    mode = read(WALL / "wall-audio-mode")
    assert "remember_active" in mode and "was_active" in mode
    remembered = mode.split("remember_active wall-amp-trigger.service", 1)[1] \
                     .split("unit stop", 1)[0]
    assert "bluealsa-aplay.service" in remembered
    starter = mode.split("start_if_enabled() {", 1)[1].split("\n}", 1)[0]
    assert 'if was_active "$1"' in starter, "running before means running after"


def test_bus_mode_starts_the_state_unit_rather_than_the_script_sr028():
    """Measured: after `wall-audio-mode bus`, wall-audio-state was left inactive.

    Which is where acceptance check 10 goes looking, and it was empty. `restart`
    rather than `start`, because the unit is RemainAfterExit=yes and starting an
    already-active oneshot runs nothing.
    """
    mode = read(WALL / "wall-audio-mode")
    bus = mode.split('if [ "$1" = bus ]; then', 1)[1]
    assert "unit restart wall-audio-state.service" in bus
    assert "/usr/local/sbin/wall-audio-output apply-state" not in bus, \
        "behind the unit's back is how the unit ended up dead"
    assert "unit start wall-audio-apply.path" in bus, "the broker's only road to root"
    assert "wall-headset-present.service" in bus


def test_firstboot_does_not_warn_about_commented_out_placeholders():
    """A separate firstboot bug, seen in the same install: wall.env ships its
    optional settings as commented examples that still carry REPLACE_WITH_...,
    so a fully configured panel warned on every run and the warning stopped
    meaning anything.
    """
    firstboot = read(WALL / "wall-firstboot.sh")
    line = [one for one in firstboot.splitlines()
            if "REPLACE_WITH" in one and one.strip().startswith("if grep")][0]
    assert "grep -v" in line and "#" in line


# ── step 3: the centre and sub leg (D4, review finding 8) ──────────────────
# Item 23 step 3. The speaker leg opens the adapter's 8-channel altsetting,
# front stays stereo and an (L+R)/2 mono sum feeds BOTH the centre channel and
# the LFE channel, through a trim table the Owner's tuning session can move
# without touching ALSA syntax.

TRIM_EXAMPLE = WALL / "audio-trim.conf.example"


def test_the_speaker_leg_opens_eight_channels_d4_sr028():
    """Measured on the panel: altset 1 is 8 ch S16_LE, map FL FR FC LFE RL RR SL SR.

    `channels 8` on the slave is the whole of how that altsetting is selected --
    the map is fixed by the device and is already the order the ttable is
    written in.
    """
    conf = read(BUS_CONF)
    # STEP 4 MOVED THE OPEN ITSELF ONE LEVEL DOWN, into a dmix, because the
    # adapter has ONE playback stream and the mic return needs the rear pair of
    # it at the same time as the speaker leg has the front. speaker_hw8 is now
    # the plug that reaches that dmix; `channels 8` -- which is the whole of how
    # altset 1 is selected -- lives in the dmix's slave.
    hw8 = conf.split("pcm.speaker_hw8 {", 1)[1].split("\n}", 1)[0]
    assert "usb_out_mix" in hw8
    shared = conf.split("pcm.usb_out_mix {", 1)[1].split("\n}", 1)[0]
    assert "type dmix" in shared
    assert "channels 8" in shared
    assert '"card_usb"' in shared
    assert 'pcm "card_usb"' in shared, "the card id still comes from the generated map"
    assert "format S16_LE" in shared and "rate 48000" in shared


def test_the_mono_sum_reaches_both_centre_and_sub_d4_sr028(applier):
    """D4: the SAME (L+R)/2 signal to FC and to LFE, and front left stereo.

    Asserted on the numbers the renderer produces, not on the example file, so
    that a change to the defaults has to be made on purpose.
    """
    rendered = applier.render_trim_conf(applier.TRIM_DEFAULTS)
    # 0 FL, 1 FR, 2 FC, 3 LFE -- the hardware's fixed order.
    assert "ttable.0.2 0.5000" in rendered and "ttable.1.2 0.5000" in rendered
    assert "ttable.0.3 0.5000" in rendered and "ttable.1.3 0.5000" in rendered
    assert "ttable.0.0 1.0000" in rendered and "ttable.1.1 1.0000" in rendered
    # Front stays STEREO: neither input crosses into the other front channel.
    assert "ttable.1.0 0.0000" in rendered and "ttable.0.1 0.0000" in rendered
    # FC and LFE are fed identically, which is what "the same mono signal on
    # both" means and is what the Owner's tone test will show.
    for source in (0, 1):
        centre = rendered.split("ttable.%d.2 " % source, 1)[1].split()[0]
        sub = rendered.split("ttable.%d.3 " % source, 1)[1].split()[0]
        assert centre == sub


def test_the_surround_pair_is_an_explicit_zero_sr028(applier):
    """Surround (6/7) is wired to the desktop's INPUT: music must never reach it.

    Measured by the 2026-09-18 pair probe (d439e1e). Written out rather than
    left implicit, so "silent on purpose" and "forgotten" do not look the same
    in a generated file.
    """
    rendered = applier.render_trim_conf(applier.TRIM_DEFAULTS)
    for channel in (6, 7):
        assert "ttable.0.%d 0.0000" % channel in rendered
        assert "ttable.1.%d 0.0000" % channel in rendered
    # And no route line gives either input a non-zero coefficient into 6 or 7.
    for line in rendered.splitlines():
        parts = line.split()
        if parts and parts[0].startswith("ttable."):
            destination = int(parts[0].split(".")[2])
            if destination in (6, 7):
                assert float(parts[1]) == 0.0, line


def test_the_back_jack_carries_the_music_by_default_llr1421(applier):
    """Back (4/5) is stereo at unity: L -> RL, R -> RR, no crossing."""
    rendered = applier.render_trim_conf(dict(applier.TRIM_DEFAULTS))
    assert "ttable.0.4 1.0000" in rendered
    assert "ttable.1.5 1.0000" in rendered
    assert "ttable.1.4 0.0000" in rendered, "R must not reach RL"
    assert "ttable.0.5 0.0000" in rendered, "L must not reach RR"
    # The front is unchanged by the addition.
    assert "ttable.0.0 1.0000" in rendered and "ttable.1.1 1.0000" in rendered


def test_trim_back_zero_silences_only_the_back_jack_llr1421(applier):
    """`wall-audio-output trim back=0` is the off switch, and only for Back."""
    wanted = applier.parse_trim_assignments(["back=0"], dict(applier.TRIM_DEFAULTS))
    rendered = applier.render_trim_conf(wanted)
    assert "ttable.0.4 0.0000" in rendered and "ttable.1.5 0.0000" in rendered
    assert "ttable.0.0 1.0000" in rendered and "ttable.1.1 1.0000" in rendered
    assert "ttable.0.2 0.5000" in rendered and "ttable.1.3 0.5000" in rendered
    assert "BACK_L=0.0000" in applier.render_trim_env(wanted)
    one = applier.parse_trim_assignments(["back_l=0.25"], dict(applier.TRIM_DEFAULTS))
    assert "ttable.0.4 0.2500" in applier.render_trim_conf(one)
    assert "ttable.1.5 1.0000" in applier.render_trim_conf(one)


def test_an_env_file_without_back_keys_loads_the_defaults_quietly_llr1422(
        applier, tmp_path):
    """A panel installed before 2026-11-01 has a six-key env file.

    It must gain the Back jack from the defaults, with no journal complaint and
    with the numbers the Owner tuned left exactly as they were.
    """
    env = tmp_path / "audio-trim.env"
    env.write_text("# GENERATED\n"
                   "WALL_AUDIO_TRIM_FRONT_L=1.0000\nWALL_AUDIO_TRIM_FRONT_R=1.0000\n"
                   "WALL_AUDIO_TRIM_CENTER_L=0.3500\nWALL_AUDIO_TRIM_CENTER_R=0.3500\n"
                   "WALL_AUDIO_TRIM_SUB_L=0.6000\nWALL_AUDIO_TRIM_SUB_R=0.6000\n",
                   encoding="utf-8")
    values, notes = applier.load_trim(env)
    assert notes == []
    assert values["center_l"] == 0.35 and values["sub_r"] == 0.6
    rendered = applier.render_trim_conf(values)
    assert "ttable.0.4 1.0000" in rendered and "ttable.1.5 1.0000" in rendered
    assert "ttable.0.2 0.3500" in rendered, "the tuned numbers survive"


def test_firstboot_seeds_the_back_keys_for_new_installs_llr1422():
    firstboot = read(WALL / "wall-firstboot.sh")
    seed = firstboot.split("cat > /etc/wall-panel/audio-trim.env <<EOF", 1)[1].split("\nEOF", 1)[0]
    assert "WALL_AUDIO_TRIM_BACK_L=${WALL_AUDIO_TRIM_BACK_L:-1.0}" in seed
    assert "WALL_AUDIO_TRIM_BACK_R=${WALL_AUDIO_TRIM_BACK_R:-1.0}" in seed
    env = read(WALL / "wall.env.example")
    assert "WALL_AUDIO_TRIM_BACK_L=1.0" in env and "WALL_AUDIO_TRIM_BACK_R=1.0" in env


def test_the_shipped_trim_example_matches_what_the_renderer_routes_llr1421(applier):
    """The reviewable copy must not drift from the generator: 4/5 music, 6/7 zero."""
    example = read(TRIM_EXAMPLE)
    live = {}
    for line in example.splitlines():
        parts = line.split("#")[0].split()
        if len(parts) == 2 and parts[0].startswith("ttable."):
            live[parts[0]] = float(parts[1])
    rendered = {}
    for line in applier.render_trim_conf(dict(applier.TRIM_DEFAULTS)).splitlines():
        parts = line.split("#")[0].split()
        if len(parts) == 2 and parts[0].startswith("ttable."):
            rendered[parts[0]] = float(parts[1])
    assert live == rendered


def test_the_mic_example_puts_the_microphone_on_the_measured_pair_llr1421(applier):
    example = read(MIC_EXAMPLE)
    assert "ttable.0.6 1.0000" in example and "ttable.0.7 1.0000" in example
    for channel in range(6):
        assert "ttable.0.%d 0.0000" % channel in example


def test_the_trim_defaults_are_the_owners_day_one_table_sr028(applier):
    """Front 1.0/1.0, centre 0.5/0.5 per input, sub 0.5/0.5 -- finding 8; back 1.0/1.0."""
    assert applier.TRIM_DEFAULTS == {"front_l": 1.0, "front_r": 1.0,
                                     "center_l": 0.5, "center_r": 0.5,
                                     "sub_l": 0.5, "sub_r": 0.5,
                                     "back_l": 1.0, "back_r": 1.0}
    env = read(WALL / "wall.env.example")
    for key, value in applier.TRIM_DEFAULTS.items():
        assert "WALL_AUDIO_TRIM_%s=%s" % (key.upper(), value) in env
    assert "WALL_AUDIO_TRIM_FRONT_L" in read(WALL / "wall-firstboot.sh")


def test_a_tuning_session_moves_the_table_without_alsa_syntax_finding_8_sr028(applier):
    """`wall-audio-output trim center=0.35 sub=0.6` is the Owner ruling's mechanism.

    A group name moves both halves of the mono sum at once and keeps it a sum;
    a per-channel name is there for the room that turns out to be asymmetric.
    """
    values = dict(applier.TRIM_DEFAULTS)
    moved = applier.parse_trim_assignments(["center=0.35", "sub=0.6"], values)
    assert moved["center_l"] == moved["center_r"] == 0.35
    assert moved["sub_l"] == moved["sub_r"] == 0.6
    assert moved["front_l"] == 1.0, "the others are untouched"
    assert values == applier.TRIM_DEFAULTS, "the input table is never mutated"
    finer = applier.parse_trim_assignments(["front_l=0.95"], values)
    assert finer["front_l"] == 0.95 and finer["front_r"] == 1.0


@pytest.mark.parametrize("assignment", [
    "center=-0.5",   # a phase inversion is not a trim
    "center=99",     # above the ceiling is a wiring problem
    "center=loud",   # not a number
    "rear=0.5",      # there is no knob for a pair wired to the desktop's input
    "center",        # not KEY=VALUE
])
def test_a_refused_trim_moves_nothing_at_all_sr028(applier, assignment):
    """Whole table or none of it: a session that fat-fingers the fourth change
    must not be left with the first three applied and no idea which."""
    with pytest.raises(ValueError):
        applier.parse_trim_assignments(["center=0.4", assignment],
                                       dict(applier.TRIM_DEFAULTS))


def test_the_trim_file_falls_back_field_by_field_sr028(applier, tmp_path):
    """One bad number must not cost the other five, exactly as the state file."""
    env = tmp_path / "audio-trim.env"
    env.write_text("WALL_AUDIO_TRIM_CENTER_L=0.25\n"
                   "WALL_AUDIO_TRIM_SUB_L=banana\n"
                   "WALL_AUDIO_TRIM_REAR_L=1.0\n", encoding="utf-8")
    values, notes = applier.load_trim(env)
    assert values["center_l"] == 0.25, "the good one is kept"
    assert values["sub_l"] == applier.TRIM_DEFAULTS["sub_l"], "the bad one defaults"
    assert values["front_l"] == 1.0, "an absent one defaults"
    assert any("sub_l" in note for note in notes), "and it is journaled, not silent"
    assert any("rear_l" in note for note in notes)


def test_the_trim_round_trips_through_its_own_env_file_sr028(applier, tmp_path):
    """What `trim` writes is what the next run reads: one number, not two."""
    env = tmp_path / "audio-trim.env"
    wanted = applier.parse_trim_assignments(["sub=0.6", "center_r=0.4"],
                                            dict(applier.TRIM_DEFAULTS))
    applier.write_atomic(env, applier.render_trim_env(wanted))
    back, notes = applier.load_trim(env)
    assert notes == []
    assert back == wanted


def test_a_missing_trim_file_may_not_take_the_whole_graph_down_sr028():
    """`errors false`, and it is load-bearing.

    A plain `</...>` include of an absent file aborts the WHOLE configuration --
    the bus, the headset leg and `default` with it, i.e. silence everywhere
    because a generated file went missing. The hook leaves only `speaker_multi`
    undefined, and the applier's probe then falls back to stereo.
    """
    conf = read(BUS_CONF)
    assert "</etc/wall-panel/audio-trim.conf>" not in conf, "a hard include would"
    hook = conf.split("@hooks", 1)[1].split("\n]", 1)[0]
    assert "func load" in hook
    assert '"/etc/wall-panel/audio-trim.conf"' in hook
    assert "errors false" in hook


def test_one_probe_answers_both_ways_the_multi_chain_can_be_missing_sr028(applier):
    """An adapter that refuses 8 channels and a missing trim file are one question.

    Asking ALSA to open the chain answers both, about the graph as it is now
    rather than about a file's existence. The fallback is exactly what shipped
    before step 3.
    """

    class Refusing:
        dry_run = False

        def __init__(self):
            self.commands = []

        def command(self, argv, required=True, quiet=False, timeout=15):
            self.commands.append(list(argv))
            return 1

    refusing = Refusing()
    assert applier.probe_speaker_chain(refusing) == applier.SPEAKER_CHAIN_STEREO
    assert refusing.commands == [["/usr/bin/aplay", "-q", "-D", "speaker_multi",
                                  "-t", "raw", "-f", "S16_LE", "-r", "48000",
                                  "-c", "2", "-s", "1", "/dev/zero"]], "opened with one raw zero frame, nothing audible"
    accepting = applier.Applier(dry_run=True)
    assert applier.probe_speaker_chain(accepting) == applier.SPEAKER_CHAIN_MULTI


def test_the_chain_reaches_both_the_leg_and_our_own_pre_open_sr028(applier, monkeypatch,
                                                                  tmp_path):
    """`@func getenv` reads the environment of the process that OPENS the PCM.

    The unit gets the answer through EnvironmentFile=; the applier's own
    pre-open is its own child and gets it through the environment. Without the
    second half the pre-open would declare the softvol on a chain the leg was
    not going to use.
    """
    monkeypatch.setattr(applier, "SPEAKER_CHAIN_ENV", tmp_path / "audio-speaker.env")
    monkeypatch.delenv(applier.SPEAKER_CHAIN_VAR, raising=False)

    def refuse(argv, **kwargs):
        raise OSError("no aplay here")

    recorder = applier.Applier(dry_run=False, run=refuse)
    chain = applier.select_speaker_chain(recorder)
    assert chain == applier.SPEAKER_CHAIN_STEREO
    written = (tmp_path / "audio-speaker.env").read_text(encoding="utf-8")
    assert written.strip() == "%s=%s" % (applier.SPEAKER_CHAIN_VAR, chain)
    assert os.environ[applier.SPEAKER_CHAIN_VAR] == chain
    unit = read(WALL / "wall-speaker-out.service")
    assert "EnvironmentFile=-/run/wall-panel/audio-speaker.env" in unit
    conf = read(BUS_CONF)
    # Since SR-140 the chain choice lives one stage down, in speaker_fade, which
    # is speaker_out's slave; the contract (env var, multi default) is unchanged.
    speaker_out = conf.split("pcm.speaker_out {", 1)[1].split("\n}", 1)[0]
    assert 'slave.pcm "speaker_fade"' in speaker_out
    fade = conf.split("pcm.speaker_fade {", 1)[1].split("\n}", 1)[0]
    assert "@func getenv" in fade
    assert applier.SPEAKER_CHAIN_VAR in fade
    assert '"speaker_multi"' in fade, "the 8-channel chain is the default"


def test_the_chain_is_chosen_before_anything_opens_the_leg_sr028(applier, policy):
    """Probe, publish, then declare the control -- in that order or not at all."""
    recorder = applier.Applier(dry_run=True)
    applier.apply_plan(policy.default_state(), recorder)
    flat = [" ".join(one) for one in recorder.commands]
    probe = [i for i, one in enumerate(flat) if "-D speaker_multi" in one]
    declare = [i for i, one in enumerate(flat) if "-D speaker_out" in one]
    start = [i for i, one in enumerate(flat) if "systemctl start wall-speaker-out" in one]
    assert probe and declare and start
    assert probe[0] < declare[0] < start[0]


def test_no_chain_is_probed_when_the_speaker_leg_is_not_wanted_sr028(applier, policy):
    """In Mute, and in Headset, opening the adapter is audio nobody asked for."""
    for output in ("mute", "headset"):
        state = policy.default_state()
        state["output"] = output
        recorder = applier.Applier(dry_run=True)
        applier.apply_plan(state, recorder)
        assert not [one for one in recorder.commands
                    if "speaker_multi" in " ".join(one)], output


def test_the_boot_minute_fix_is_not_an_ordering_deadlock_sr028():
    """58 underruns on 2026-09-14, 00:14:18-00:15:13, then none.

    `After=wall-firstboot.service` was the first answer and review caught it as a
    FIRST-BOOT DEADLOCK: nothing here is started by a boot target, so firstboot
    itself starts these units -- through wall-audio-mode and wall-audio-state --
    and waits for the job. Ordering that job after firstboot parks it behind the
    job that is waiting for it. The chain is asserted here so that nobody
    re-adds the line without meeting it.
    """
    firstboot = read(WALL / "wall-firstboot.sh")
    mode = read(WALL / "wall-audio-mode")
    # The literal invocation lives in firstboot's apply_audio_mode helper,
    # which judges the result; the bus arm calls it with the mode name.
    assert '/usr/local/sbin/wall-audio-mode "$mode"' in firstboot,         "firstboot is what applies a mode"
    assert "apply_audio_mode bus" in firstboot,         "firstboot is what applies bus mode"
    assert "unit restart wall-audio-state.service" in mode,         "and that is what runs the applier that starts these legs"
    for name in ("wall-speaker-out.service", "wall-bus-speaker.service"):
        # Directives only: the units EXPLAIN the withdrawn ordering at length,
        # and the explanation must not read as the thing it warns about.
        directives = [one.strip() for one in read(WALL / name).splitlines()
                      if one.strip() and not one.lstrip().startswith("#")]
        assert "After=wall-firstboot.service" not in directives, name
        assert "After=wall-kiosk-loop.service" not in directives, name


def test_the_boot_minute_is_answered_by_a_bigger_ring_on_one_half_sr028():
    """The buffer, on the half that actually underran, and only that half.

    A larger ring tolerates a longer scheduling gap, which is what the boot
    minute is. It costs about 20 ms end to end, still under the kiosk leg's own
    100 ms; the tap keeps 30 ms because buying the tolerance twice would pay for
    the boot minute twice.
    """
    assert "--tlatency 50000" in read(WALL / "wall-speaker-out.service")
    assert "--tlatency 30000" in read(WALL / "wall-bus-speaker.service")
    assert "--tlatency 30000" in read(WALL / "wall-bus-headset.service"), \
        "wall-bus-headset.service is not on the speaker path and was not part of this"


def test_the_desktop_spdif_leg_has_three_periods_of_slack():
    """2026-10-15: at 30 ms (under 1.5 of its 21 ms periods) this leg underran
    in floods under panel load and died 12 times in a morning, each death
    followed by up to two minutes of backoff silence. 66 ms ran clean."""
    assert "--tlatency 66000" in read(WALL / "wall-spdif-in.service")


def test_the_trim_takes_the_same_lock_every_other_writer_takes_sr028():
    """Review: trim saw the leg running, an apply for Mute stopped it, and
    trim's restart brought it back -- the graph in a position nobody chose."""
    source = read(APPLIER)
    entry = source.split('if arguments.command == "trim":', 1)[1][:300]
    assert "with apply_lock(" in entry
    assert "return trim_command(arguments)" in entry


def test_the_trim_restarts_nothing_the_owner_did_not_select_sr028(applier, tmp_path,
                                                                 monkeypatch):
    """`is-active` is a fact about a moment; the stored position is the choice.

    Only when both agree is a restart something the Owner would recognize --
    review's interleaving was trim seeing the leg active, an apply for Mute
    stopping it, and trim starting it again.
    """
    (tmp_path / "audio-mode").write_text("bus" + chr(10), encoding="utf-8")
    monkeypatch.setattr(applier, "MODE_FILE", tmp_path / "audio-mode")
    state_file = tmp_path / "audio-state.json"
    recorded = []

    real = applier.Applier

    class Recorder(real):
        def __init__(self, dry_run=False, run=None):
            real.__init__(self, dry_run=True)
            recorded.append(self)

    monkeypatch.setattr(applier, "Applier", Recorder)

    class Arguments:
        dry_run = True
        render = True
        value = []
        trim_env = tmp_path / "audio-trim.env"
        trim_conf = tmp_path / "audio-trim.conf"
        state = str(state_file)

    for output, expect_restart in (("speaker", True), ("headset", False),
                                   ("mute", False)):
        recorded[:] = []
        state_file.write_text(json.dumps({"version": 1, "output": output}),
                              encoding="utf-8")
        assert applier.trim_command(Arguments()) == 0
        issued = [" ".join(one) for one in recorded[0].commands]
        restarted = any("systemctl restart" in one for one in issued)
        assert restarted is expect_restart, "%s: %s" % (output, issued)


def test_the_trim_is_installed_only_if_absent_so_tuning_survives_a_rerun_sr028():
    """The Owner's tuning session is numbers arrived at by listening. A firstboot
    re-run must not throw them away -- the same rule amp-trigger.env has."""
    firstboot = read(WALL / "wall-firstboot.sh")
    assert "if [ ! -f /etc/wall-panel/audio-trim.env ]; then" in firstboot
    assert "wall-audio-output trim --render" in firstboot
    before = firstboot.split("wall-audio-output trim --render", 1)[0]
    assert "/usr/local/lib/wall-panel/wall-audio-output" in before, \
        "the renderer has to be installed before firstboot calls it"


def test_the_trim_never_starts_audio_that_was_not_running_sr028(applier):
    """A command that only moves a number must never put audio in the room.

    So the running check counts a missing or erroring systemctl as NOT running:
    with required=False an exception would answer 0, i.e. "active", and the leg
    would be started by a tuning command.
    """

    def refuse(argv, **kwargs):
        raise OSError("no systemctl here")

    recorder = applier.Applier(dry_run=False, run=refuse)
    assert recorder.command(["/usr/bin/systemctl", "is-active", "--quiet",
                             "wall-speaker-out.service"], quiet=True) == 1


def test_the_generated_alsa_config_parses_sr028(tmp_path):
    """The one test that asks ALSA itself, rather than reading text.

    Skipped where alsa-lib is not installed (the dev box); run under
    `wsl -d Ubuntu`, which is where it was proven. The include paths are
    rewritten into a temp tree because the real ones are absolute and under
    /etc -- so what is asserted is the SYNTAX and the name resolution, not the
    panel's own file locations, which the firstboot tests cover.
    """
    aplay = shutil.which("aplay")
    if not aplay:
        pytest.skip("alsa-lib is not installed here; run under wsl -d Ubuntu")
    alsa_conf = Path("/usr/share/alsa/alsa.conf")
    if not alsa_conf.exists():
        pytest.skip("alsa-lib's own configuration is not present")

    trim = tmp_path / "audio-trim.conf"
    mic = tmp_path / "audio-mic.conf"
    cards = tmp_path / "audio-cards.conf"
    out = tmp_path / "audio-out.conf"
    root = tmp_path / "asound.conf"
    trim.write_text(read(TRIM_EXAMPLE), encoding="utf-8")
    mic.write_text(read(MIC_EXAMPLE), encoding="utf-8")
    cards.write_text(read(WALL / "audio-cards.conf.example"), encoding="utf-8")
    out.write_text(read(BUS_CONF)
                   .replace("/etc/wall-panel/audio-trim.conf", str(trim))
                   .replace("/etc/wall-panel/audio-mic.conf", str(mic)),
                   encoding="utf-8")
    root.write_text(read(WALL / "asound.conf")
                    .replace("/etc/wall-panel/audio-cards.conf", str(cards))
                    .replace("/etc/wall-panel/audio-out.conf", str(out)),
                    encoding="utf-8")

    def names(config):
        done = subprocess.run([aplay, "-L"], capture_output=True, text=True,
                              env={"PATH": "/usr/bin:/bin",
                                   "ALSA_CONFIG_PATH": "%s:%s" % (alsa_conf, config)})
        return {line for line in done.stdout.splitlines() if not line.startswith(" ")}

    resolved = names(root)
    for name in ("bus", "bus_monitor", "speaker_tap", "speaker_out", "speaker_multi",
                 "speaker_stereo", "speaker_hw8", "spdif_in", "spdif_level",
                 # step 4: the shared eight-channel dmix, both capture sources,
                 # the one name the AEC step will replace, and the rear route.
                 "usb_out_mix", "mic_panel", "mic_headset", "mic_selected",
                 "mic_rear", "mic_rear_route"):
        assert name in resolved, "%s did not resolve: %s" % (name, sorted(resolved))

    # And the containment the two hooks buy, one generated file at a time.
    # Without the trim file the graph is still there, only the multi chain is
    # gone -- and the MIC leg survives, because the two files are independent.
    trim.unlink()
    survived = names(root)
    assert "speaker_multi" not in survived
    for name in ("bus", "speaker_out", "speaker_stereo", "mic_rear_route",
                 "mic_selected"):
        assert name in survived, "a missing trim file took %s down with it" % name

    # And the other way round: a missing mic file costs the rear route and
    # NOTHING else. This is the one that matters at the glass -- a panel that
    # went silent because a microphone's generated file was not there would be
    # the worst possible trade.
    trim.write_text(read(TRIM_EXAMPLE), encoding="utf-8")
    mic.unlink()
    survived = names(root)
    assert "mic_rear_route" not in survived
    for name in ("bus", "speaker_out", "speaker_multi", "mic_selected",
                 "mic_panel", "usb_out_mix", "default"):
        assert name in survived, "a missing mic file took %s down with it" % name
    # `headset_out` and `mic_headset_raw` never appear in `aplay -L` at all,
    # here or above: alsa-lib's name hints skip a definition whose card comes
    # from `@func getenv`. That is a property of the LISTING, not of the graph --
    # they open fine on the panel -- and it is written down so that a future
    # reader does not add them to these lists and then "fix" the config.


# ── step 4: the mic legs (item 23 C, D3, D4; Owner ruling E) ───────────────
#
# Read in this order: which microphone the switch selects, what the input mute
# actually does, the two generated route tables that are the whole of the
# separation between the microphone and the speakers, and the ways the leg is
# allowed to fail.

MIC_EXAMPLE = WALL / "audio-mic.conf.example"
MIC_REAR_UNIT_FILE = WALL / "wall-mic-rear.service"
BT_MIC_UNIT_FILE = WALL / "wall-bt-call.service"
BT_MIC = WALL / "wall-bt-call.py"


@pytest.fixture(scope="module")
def btmic():
    return load(BT_MIC, "wall_bt_mic")


def test_the_mic_follows_the_output_switch_d3_d4_sr029(policy):
    """D4 Speaker -> the panel's own mic; D3 Headset -> the adapter's.

    There is no fourth button: the selection is a consequence of the output
    position, which is what item 23 asks for and all it asks for.
    """
    speaker = policy.default_state()
    assert policy.mic_source(speaker) == policy.MIC_SOURCE_PANEL
    assert policy.plan(speaker)["mic_source"] == "mic_panel"

    headset, _ = policy.apply_event(speaker, {"kind": "headset", "present": True})
    assert headset["output"] == "headset"
    assert policy.mic_source(headset) == policy.MIC_SOURCE_HEADSET
    assert policy.plan(headset)["mic_source"] == "mic_headset"


def test_output_mute_also_mutes_the_microphone_item_j_sr029(policy):
    """ITEM J, which SUPERSEDES Owner ruling E (coordinator plan, 2026-09-14).

    Ruling E said the Mute position silences the room and not the microphone --
    "the mic has its own mute". The Owner reversed that on 2026-09-14: selecting
    output Mute now also stops microphone transmission. The mic button still
    exists and is still a separate control; what changed is the coupling.

    This is the test that used to assert the opposite. It is rewritten rather
    than deleted so the supersession is visible in one place.
    """
    muted, lines = policy.apply_event(policy.default_state(),
                                      {"kind": "set_output", "output": "mute"})
    assert policy.audible(muted) is False, "the room is silent"
    assert policy.mic_live(muted) is False, "and so is the microphone"
    # The coupling is a LATCH on the stored flag, not a mask over it: see
    # _set_output for why the Owner's second half (the mute is retained after
    # leaving the Mute position) is only consistent with a latch.
    assert muted["input_muted"] is True
    assert any("item J" in line for line in lines), "and it is journalled"
    plan = policy.plan(muted)
    assert all(plan["legs"][unit] is False for unit in policy.ALL_LEGS)
    assert plan["input_muted_effective"] is True
    assert plan["input_mute_held"] is True
    # And in Mute there is no headset to take the mic from, so the name
    # published for the legs that are NOT running is the panel's.
    assert plan["mic_source"] == "mic_panel"


def test_leaving_mute_retains_the_input_mute_until_an_explicit_unmute_item_j(policy):
    """The Owner's second half, and the cost it carries.

    "No inferred requirement to unmute the microphone when leaving output Mute:
    default to retaining its muted state until an explicit microphone-unmute
    action." So a person who was live on Speaker, taps Mute, then taps Speaker
    again comes back MUTED and must press the mic button.
    """
    live = policy.default_state()
    assert live["input_muted"] is False and policy.mic_live(live) is True
    muted, _ = policy.apply_event(live, {"kind": "set_output", "output": "mute"})
    back, lines = policy.apply_event(muted, {"kind": "set_output", "output": "speaker"})
    assert back["input_muted"] is True, "not silently cleared"
    assert policy.mic_live(back) is False
    assert any("explicit unmute" in line for line in lines)
    assert policy.plan(back)["input_mute_held"] is False, "but no longer HELD"
    # The explicit unmute is what brings it back, and only that.
    unmuted, _ = policy.apply_event(back, {"kind": "set_input_mute", "muted": False})
    assert policy.mic_live(unmuted) is True


def test_an_independent_unmute_is_refused_while_mute_is_selected_item_j(policy):
    """Refused out loud, never silently dropped.

    A request that changed nothing while answering "accepted" would leave the
    chrome painting a live microphone over a dead one -- which is worse than
    the refusal, because it is a claim.
    """
    muted, _ = policy.apply_event(policy.default_state(),
                                  {"kind": "set_output", "output": "mute"})
    with pytest.raises(policy.StateError):
        policy.apply_event(muted, {"kind": "set_input_mute", "muted": False})
    # Muting again is not an unmute and is not refused.
    same, _ = policy.apply_event(muted, {"kind": "set_input_mute", "muted": True})
    assert same["input_muted"] is True


def test_boot_recovery_couples_the_mute_with_no_request_at_all_item_j(policy):
    """The paths that are not requests: boot, resume, udev, a rolled-back file.

    Every caller normalizes before it decides anything, so the coupling holds
    for all of them. Without this a panel could come up in Mute with a live
    microphone and nothing would ever ask a question that noticed.
    """
    recovered = policy.normalize({"output": "mute", "input_muted": False,
                                  "volume": {"headset": 60, "speaker": 60},
                                  "headset_present": False,
                                  "headset_autoswitch_armed": True,
                                  "request_seq": 5, "version": 1})
    assert recovered["input_muted"] is True
    assert policy.mic_live(recovered) is False


def test_the_input_mute_is_a_real_mute_not_a_ui_flag_ruling_e_sr029(policy):
    """It STOPS both mic legs, so no sample leaves the panel at all.

    This is the test that would fail if the input mute were ever reduced to
    something the chrome draws over a running microphone. A cosmetic mute is
    indistinguishable from a working one to whoever is on the call.
    """
    state, _ = policy.apply_event(policy.default_state(),
                                  {"kind": "set_input_mute", "muted": True})
    plan = policy.plan(state)
    assert plan["input_muted"] is True
    assert plan["mic_live"] is False
    for unit in policy.MIC_LEGS:
        assert plan["legs"][unit] is False, "%s must be STOPPED, not flagged" % unit
    # The output is untouched: the two buttons are independent (ruling E).
    assert plan["legs"]["wall-speaker-out.service"] is True


def test_headset_absent_tunnels_no_microphone_ruling_7_sr029(policy):
    """Ruling 7: "silence on every output, NO MIC TUNNELLED".

    Falling back to the panel microphone here would put a live microphone in a
    room whose owner believes the panel is switched away from it, and nobody
    could hear that happening. It is the one failure in this design with no
    audible symptom, which is exactly why it has a test of its own.
    """
    state, _ = policy.apply_event(policy.default_state(), {"kind": "headset", "present": True})
    state, _ = policy.apply_event(state, {"kind": "headset", "present": False})
    assert state["output"] == "headset"
    assert policy.mic_live(state) is False
    plan = policy.plan(state)
    assert not any(plan["legs"].values()), "no leg at all, output or mic"


def test_no_mic_leg_is_ever_enabled_sr029():
    """A boot must not start a microphone the Owner did not leave running."""
    for unit in (MIC_REAR_UNIT_FILE, BT_MIC_UNIT_FILE):
        text = read(unit)
        assert "[Install]" not in text, "%s must not be enableable" % unit.name
        assert "WantedBy" not in text
        # The mode gate every leg carries: `wall-audio-mode trigger` is the
        # Owner's one-command rollback and must take the mic legs with it.
        assert "audio-mode" in text and "= bus" in text


def test_the_mic_route_writes_explicit_zeros_everywhere_else_sr029(applier):
    """The mic on measured return channels 6 and 7, nowhere else. Both halves.

    This table is the whole of what keeps the microphone out of the speakers:
    the adapter's mute is one boolean over all eight channels, so hardware
    cannot express "front off, rear on" while the mic leg is running.
    """
    rendered = applier.render_mic_conf(dict(applier.MIC_DEFAULTS))
    assert 'pcm "usb_out_mix"' in rendered, "it must share the one playback stream"
    assert "channels 8" in rendered
    for channel in (6, 7):
        assert "ttable.0.%d 1.0000" % channel in rendered
    for channel in (0, 1, 2, 3, 4, 5):
        assert "ttable.0.%d 0.0000" % channel in rendered, (
            "channel %d must be an EXPLICIT zero: silent on purpose and "
            "forgotten must not look the same" % channel)
    # The microphone reaches the two return channels IDENTICALLY: a desktop line
    # input is stereo and both sides must carry the same capsule.
    assert rendered.count("ttable.0.6 1.0000") == rendered.count("ttable.0.7 1.0000")


def test_no_ttable_key_is_defined_twice_and_the_last_back_value_wins_llr1421(applier):
    """ALSA takes the LAST entry for a repeated ttable key.

    A channel that is both routed and listed as silent would render twice
    (1.0000 then 0.0000) and the Back jack would go quiet while every
    first-match check still passed.
    """
    def entries(text):
        found = []
        for line in text.splitlines():
            parts = line.split("#")[0].split()
            if len(parts) == 2 and parts[0].startswith("ttable."):
                found.append((parts[0], float(parts[1])))
        return found

    speaker = entries(applier.render_trim_conf(dict(applier.TRIM_DEFAULTS)))
    mic = entries(applier.render_mic_conf(dict(applier.MIC_DEFAULTS)))
    for name, table in (("speaker", speaker), ("mic", mic)):
        keys = [key for key, _ in table]
        assert len(keys) == len(set(keys)), (
            "%s route repeats a ttable key: %s"
            % (name, sorted(k for k in set(keys) if keys.count(k) > 1)))
    last = {}
    for key, value in speaker:
        last[key] = value
    assert last["ttable.0.4"] == 1.0 and last["ttable.1.5"] == 1.0


def test_the_two_route_tables_do_not_overlap_sr029(applier):
    """The other direction, and the pair is the whole bargain.

    The speaker route owns 0-5 (front, centre/sub, Back) and zeroes 6-7; the mic
    route owns 6-7 and zeroes 0-5. dmix sums per channel, so music cannot reach
    the desktop's input and the microphone cannot reach the amplifier, and
    neither statement depends on a mixer control.
    """
    speaker = applier.render_trim_conf(dict(applier.TRIM_DEFAULTS))
    mic = applier.render_mic_conf(dict(applier.MIC_DEFAULTS))

    def nonzero_destinations(text):
        found = set()
        for line in text.splitlines():
            parts = line.split("#")[0].split()
            if len(parts) == 2 and parts[0].startswith("ttable.") and float(parts[1]):
                found.add(int(parts[0].split(".")[2]))
        return found

    # Read off the RENDERED text, not off the constants being checked.
    assert nonzero_destinations(speaker) == {0, 1, 2, 3, 4, 5}, (
        "music reaches the Back jack (4/5) and never 6/7")
    assert nonzero_destinations(mic) == {6, 7}, "the mic never reaches 0-5"
    for channel in applier.MIC_REAR_CHANNELS:
        assert channel in applier.TRIM_SILENT_CHANNELS, (
            "channel %d carries the mic, so the speaker route must zero it"
            % channel)
        assert "ttable.0.%d 0.0000" % channel in speaker
        assert "ttable.1.%d 0.0000" % channel in speaker
    for channel in applier.MIC_SILENT_CHANNELS:
        assert "ttable.0.%d 0.0000" % channel in mic
    assert set(applier.MIC_REAR_CHANNELS) & set(applier.MIC_SILENT_CHANNELS) == set()
    assert set(applier.MIC_REAR_CHANNELS) | set(applier.MIC_SILENT_CHANNELS) == set(range(8))


def test_the_measured_desktop_return_is_the_side_pair_sr029(applier):
    """A tone on Rear did not move Line In; Side did, on the live wiring."""
    assert applier.MIC_REAR_CHANNELS == (6, 7)


def test_the_aec_owns_and_preserves_its_runtime_directory_sr028():
    """Namespace setup used to fail before ExecCondition on every boot."""
    unit = read(WALL / "wall-audio-aec.service")
    service = unit.split("[Service]", 1)[1]
    assert "RuntimeDirectory=wall-panel" in service
    assert "RuntimeDirectoryMode=0755" in service
    # Other audio services share /run/wall-panel. Stopping AEC must not remove
    # their state just because this unit was the process that created it.
    assert "RuntimeDirectoryPreserve=yes" in service


def test_mic_legs_gate_and_follow_aec_without_untracked_dropins_sr028():
    """AEC ordering stays auditable while disabled raw-mic mode still starts."""
    aec_unit = read(WALL / "wall-audio-aec.service")
    wants = next(line for line in aec_unit.splitlines() if line.startswith("Wants="))
    assert "wall-audio-aec-restore.service" in wants
    assert "wall-mic-rear.service" not in wants
    assert "wall-bt-call.service" not in wants
    restore = read(WALL / "wall-audio-aec-restore.service")
    assert "After=wall-audio-aec.service" in restore
    assert "PartOf=wall-audio-aec.service" in restore
    assert "ExecCondition=/bin/grep -qx WALL_AUDIO_AEC=1" in restore
    assert "ExecStart=/usr/local/sbin/wall-audio-output apply-state" in restore
    firstboot = read(WALL / "wall-firstboot.sh")
    assert ('install -m 0644 "$PAYLOAD/wall-audio-aec-restore.service" '
            '/etc/systemd/system/wall-audio-aec-restore.service') in firstboot
    gate = ("ExecCondition=/bin/sh -c '! grep -qx WALL_AUDIO_AEC=1 "
            "/etc/wall-panel/audio-aec.env 2>/dev/null || systemctl is-active "
            "--quiet wall-audio-aec.service'")
    for name in ("wall-mic-rear.service", "wall-bt-call.service"):
        unit = read(WALL / name)
        assert "After=wall-audio-aec.service" in unit
        assert "PartOf=wall-audio-aec.service" in unit
        assert gate in unit

    assert 'rm -f "$_dir/10-aec.conf"' in firstboot
    assert 'cat > "$_dir/10-aec.conf"' not in firstboot
    assert "wall_aec_pcm.h wall_aec_status.c wall_aec_status.h Makefile" in firstboot


def test_the_capture_gain_default_is_the_measured_one_sr029(applier):
    """This number is a measurement, and the measurement CHANGED (2026-09-19).

    It was 24 %, from a 2026-09-14 note reporting the microphone clipping at
    62 %. On the panel, from `mic_clean`, 24 % reads -87.4 dBFS (rms 1.4 LSB)
    and again -79.9 dBFS (peak 41 of 32768) -- the ADC's own noise, not a quiet
    room. 62 % reads -36.3 dBFS with the Owner talking and -48.9 dBFS ambient,
    with 15 dB of peak headroom left. The clipping could not be reproduced; see
    wall.env.example for why the old note's "+12 dB boost" was the capture
    level's own dB double-counted.

    WHAT THIS PROTECTED, AND WHY IT IS NOT A STYLE RULE. The three places have
    to agree or the stored state and the hardware disagree from the first
    apply -- and that is exactly the state the panel was found in, with
    `wall.env` saying 62 and the GENERATED `audio-mic.env` saying 24. The
    generated file is what is live, so the panel had been carrying silence to
    every microphone consumer while its configuration said otherwise.
    """
    assert applier.MIC_DEFAULTS["capture_percent"] == 62
    assert applier.MIC_DEFAULTS["boost"] == 0
    seeded = read(WALL / "wall-firstboot.sh")
    assert "WALL_AUDIO_MIC_CAPTURE_PERCENT:-62" in seeded
    assert "WALL_AUDIO_MIC_BOOST:-0" in seeded
    example = read(WALL / "wall.env.example")
    assert "WALL_AUDIO_MIC_CAPTURE_PERCENT=62" in example
    assert "WALL_AUDIO_MIC_BOOST=0" in example


def test_the_seeded_mic_gain_is_the_one_the_applier_would_choose_sr029(applier):
    """firstboot's fallbacks and MIC_DEFAULTS are one fact in two files.

    The previous test pins each to a literal, which catches them drifting to
    DIFFERENT literals only because a human kept both lines in view. This
    derives one from the other, so the next person who changes the default in
    one place is told about the other rather than trusted to remember it.

    The seam is real: `audio-mic.env` is generated once, by whichever of the
    two runs first, and never reconciled afterwards -- deliberately, so a level
    somebody arrived at by living with the panel is not discarded by a re-run.
    The cost of that decision is that a disagreement here becomes permanent on
    the wall the moment it ships.
    """
    seeded = read(WALL / "wall-firstboot.sh")
    example = read(WALL / "wall.env.example")
    for key, value in (("CAPTURE_PERCENT", applier.MIC_DEFAULTS["capture_percent"]),
                       ("BOOST", applier.MIC_DEFAULTS["boost"]),
                       ("HEADSET_CAPTURE_PERCENT", applier.MIC_DEFAULTS["headset_capture_percent"]),
                       ("REAR_LEVEL", applier.MIC_DEFAULTS["rear_level"])):
        assert "WALL_AUDIO_MIC_%s:-%d}" % (key, value) in seeded, (
            "firstboot seeds a different %s than the applier would default to" % key)
        assert "WALL_AUDIO_MIC_%s=%d\n" % (key, value) in example, (
            "wall.env.example documents a different %s than the applier defaults to" % key)


@pytest.mark.parametrize("assignment,why", [
    ("capture_percent=101", "above the codec's range"),
    ("capture_percent=-1", "below it"),
    ("capture_percent=loud", "not a number"),
    ("boost=4", "the codec has four steps, 0..3"),
    ("rear_level=198", "the adapter's scale stops at 197"),
    ("rear_gain=-0.5", "a phase inversion is not a gain"),
    ("rear_gain=8", "that is a wiring problem"),
    ("treble=1", "not a knob this panel has"),
    ("capture_percent", "not KEY=VALUE"),
])
def test_a_refused_mic_value_moves_nothing_sr029(applier, assignment, why):
    """The trim command's rule: the whole table moves or none of it does."""
    values = dict(applier.MIC_DEFAULTS)
    with pytest.raises(ValueError):
        applier.parse_mic_assignments([assignment], values)
    assert values == applier.MIC_DEFAULTS, why


def test_a_good_and_a_bad_value_together_move_nothing_sr029(applier):
    with pytest.raises(ValueError):
        applier.parse_mic_assignments(["capture_percent=30", "boost=9"],
                                      dict(applier.MIC_DEFAULTS))


def test_a_damaged_mic_file_falls_back_field_by_field_sr029(applier, tmp_path):
    """One typo must not throw the other four numbers away."""
    path = tmp_path / "audio-mic.env"
    path.write_text("\n".join([
        "WALL_AUDIO_MIC_CAPTURE_PERCENT=30",
        "WALL_AUDIO_MIC_BOOST=nine",
        "WALL_AUDIO_MIC_REAR_LEVEL=900",
        "WALL_AUDIO_MIC_TREBLE=1",
        "not an assignment",
    ]) + "\n", encoding="utf-8")
    values, notes = applier.load_mic(path)
    assert values["capture_percent"] == 30, "the good one survives"
    assert values["boost"] == applier.MIC_DEFAULTS["boost"]
    assert values["rear_level"] == applier.MIC_DEFAULTS["rear_level"]
    assert values["rear_gain"] == applier.MIC_DEFAULTS["rear_gain"]
    assert len(notes) == 3, notes
    assert any("boost" in note for note in notes)
    assert any("treble" in note for note in notes)


def test_the_mic_env_round_trips_sr029(applier, tmp_path):
    wanted = applier.parse_mic_assignments(["capture_percent=30", "rear_gain=0.75"],
                                           dict(applier.MIC_DEFAULTS))
    path = tmp_path / "audio-mic.env"
    path.write_text(applier.render_mic_env(wanted), encoding="utf-8")
    back, notes = applier.load_mic(path)
    assert notes == []
    assert back == wanted


def test_only_the_rear_pair_of_the_adapter_moves_sr029(applier):
    """Only the measured desktop-return pair moves.

    Read off the panel 2026-09-14: 66,66,24,24,0,0,24,24. Everything except
    channels 6 and 7 belongs to another physical jack.
    """
    bench = [66, 66, 24, 24, 0, 0, 24, 24]
    assert applier.rear_levels(bench, 66) == [66, 66, 24, 24, 0, 0, 66, 66]
    assert applier.rear_levels(bench, 0) == [66, 66, 24, 24, 0, 0, 0, 0]
    assert bench == [66, 66, 24, 24, 0, 0, 24, 24], "the input must not be mutated"


@pytest.mark.parametrize("text,expected", [
    ("  : values=66,66,24,24,0,0,24,24\n", [66, 66, 24, 24, 0, 0, 24, 24]),
    ("numid=8\n  ; type=INTEGER\n  : values=1,2,3,4,5,6,7,8\n", [1, 2, 3, 4, 5, 6, 7, 8]),
    ("  : values=66,66\n", None),
    ("  : values=a,b,c,d,e,f,g,h\n", None),
    ("nothing useful", None),
    ("", None),
    (None, None),
])
def test_an_unreadable_adapter_level_moves_nothing_sr029(applier, text, expected):
    """None means "leave the hardware alone", and every caller must honour it."""
    assert applier.parse_adapter_levels(text) == expected


def test_the_rear_pair_is_only_raised_while_a_mic_leg_runs_sr029(applier, policy):
    """Otherwise it goes back to the 0 the tone era left it at.

    Two independent things then have to be wrong at once before the room's music
    reaches the desktop's input: this level, and the speaker route's zeros.
    """
    bench = "  : values=66,66,24,24,0,0,24,24\n"

    def run_amixer(argv, **kwargs):
        return _Reply(0, bench)

    live = applier.Applier(run=run_amixer)
    assert applier.set_rear_level(live, "ICUSBAUDIO7D", 66) is True
    csets = [argv for argv in live.commands if "cset" in argv]
    assert csets and csets[-1][-1] == "66,66,24,24,0,0,66,66"

    quiet = applier.Applier(run=run_amixer)
    applier.set_rear_level(quiet, "ICUSBAUDIO7D", 0)
    csets = [argv for argv in quiet.commands if "cset" in argv]
    assert csets and csets[-1][-1] == "66,66,24,24,0,0,0,0"


def test_a_changed_microphone_restarts_the_leg_rather_than_starting_it_sr029(
        applier, policy, tmp_path, monkeypatch):
    """ALSA resolves @func getenv when the PCM is OPENED, not per sample.

    A running forwarder holds the microphone it started with for its whole life,
    and `systemctl start` on an active unit does nothing. Without the restart,
    moving Speaker -> Headset leaves the far end of a call listening to the
    PANEL's microphone: audio flows, everything looks right, and it is the wrong
    room.
    """
    monkeypatch.setattr(applier, "MIC_SOURCE_ENV", tmp_path / "audio-mic-source.env")
    monkeypatch.delenv(applier.MIC_SOURCE_VAR, raising=False)

    first = applier.Applier()
    assert applier.select_mic_source(first, "mic_panel") is False, "nothing to change from"
    second = applier.Applier()
    assert applier.select_mic_source(second, "mic_headset") is True
    third = applier.Applier()
    assert applier.select_mic_source(third, "mic_headset") is False, "no change, no restart"


def test_a_mic_leg_never_fails_the_apply_that_carries_the_music_sr029(
        applier, policy, tmp_path, monkeypatch):
    """apply-state runs under a unit firstboot waits on.

    A microphone that will not start is a degraded panel; a non-zero return here
    is a red firstboot and, at the glass, a panel that looks broken. The output
    legs keep counting, because those ARE the audio.
    """
    # apply_plan is run for real here (not --dry-run), so every /run path it
    # publishes has to land in the temp tree. Without this the test writes
    # audio-speaker.env into the real filesystem and the NEXT run of the suite
    # reads it back as a published chain -- which is how it was found.
    for name in ("SPEAKER_CHAIN_ENV", "MIC_SOURCE_ENV", "HEADSET_ENV"):
        monkeypatch.setattr(applier, name, tmp_path / name.lower())
    monkeypatch.delenv(applier.SPEAKER_CHAIN_VAR, raising=False)
    monkeypatch.delenv(applier.MIC_SOURCE_VAR, raising=False)

    def fail_mic_legs(argv, **kwargs):
        if argv[0].endswith("systemctl") and len(argv) > 2 and argv[2] in policy.MIC_LEGS:
            return _Reply(1, "", "Job failed")
        if argv[0].endswith("amixer") and "cget" in argv:
            return _Reply(0, "  : values=66,66,24,24,0,0,24,24\n")
        return _Reply(0)

    shell = applier.Applier(run=fail_mic_legs)
    assert applier.apply_plan(policy.default_state(), shell) == 0

    # ... and the same failure on an OUTPUT leg does count.
    def fail_output_leg(argv, **kwargs):
        if argv[0].endswith("systemctl") and len(argv) > 2 \
                and argv[2] == "wall-speaker-out.service":
            return _Reply(1, "", "Job failed")
        if argv[0].endswith("amixer") and "cget" in argv:
            return _Reply(0, "  : values=66,66,24,24,0,0,24,24\n")
        return _Reply(0)

    assert applier.apply_plan(policy.default_state(),
                             applier.Applier(run=fail_output_leg)) > 0


def test_the_stereo_fallback_and_the_rear_leg_cannot_both_run_sr029(applier):
    """The one place step 3's fallback and step 4's leg are exclusive.

    `speaker_stereo` is deliberately still a RAW open of the adapter -- the point
    of a fallback is that it is the simplest thing that can work -- so while it
    is running the adapter is held exclusively and the rear leg cannot open it.
    Refused with a journal line that names the fix, rather than left to fail in
    a restart loop.
    """
    shell = applier.Applier(dry_run=True)
    assert applier.rear_mic_possible(shell, chain=applier.SPEAKER_CHAIN_STEREO,
                                     speaker_wanted=True) is False
    # In Mute and in Headset the speaker leg is stopped, so the adapter is free.
    assert applier.rear_mic_possible(shell, chain=applier.SPEAKER_CHAIN_STEREO,
                                     speaker_wanted=False) is True
    assert applier.rear_mic_possible(shell, chain=applier.SPEAKER_CHAIN_MULTI,
                                     speaker_wanted=True) is True


def test_mic_selected_is_one_name_so_aec_is_one_line_sr029():
    """The later AEC step inserts a cancelled PCM by redefining ONE name.

    Nothing downstream may open `mic_panel` or `mic_headset` directly, or that
    insertion stops being one line and becomes an edit to every leg.
    """
    conf = read(BUS_CONF)
    assert "pcm.mic_selected {" in conf
    assert "WALL_AUDIO_MIC_SOURCE" in conf
    # The UNITS, and both of them: a `or True` here meant this could never fail
    # and would not have caught a direct source name in either one (terra,
    # 2026-09-14).
    for unit in (MIC_REAR_UNIT_FILE, BT_MIC_UNIT_FILE):
        execstart = read(unit).split("ExecStart=", 1)[1]
        assert "mic_selected" in execstart or unit is BT_MIC_UNIT_FILE
        assert "mic_panel" not in execstart, unit.name
        assert "mic_headset" not in execstart, unit.name
    # And the supervisor addresses the same one name in code.
    assert 'MIC_PCM = "mic_selected"' in read(BT_MIC)
    assert '"mic_panel"' not in read(BT_MIC).split("MIC_PCM")[-1]


def test_the_mic_capture_pcms_are_dsnoop_on_one_card_each_sr029():
    """dsnoop, so the AEC measurement loop can read the same mic as the leg."""
    conf = read(BUS_CONF)
    for name in ("mic_panel_raw", "mic_headset_raw"):
        block = conf.split("pcm.%s {" % name, 1)[1].split("\n}", 1)[0]
        assert "type dsnoop" in block
        assert "ipc_key" in block
    # The panel mic is mixed to mono EXPLICITLY rather than by plug's own
    # channel conversion: this signal ends up on somebody's telephone call.
    mono = conf.split("pcm.mic_panel {", 1)[1].split("\n}", 1)[0]
    assert "type route" in mono
    assert "ttable.0.0 0.5" in mono and "ttable.1.0 0.5" in mono


def test_every_ipc_key_in_bus_mode_is_unique_sr029():
    """A dmix and a dsnoop that collide look convincingly like a signal."""
    conf = read(BUS_CONF)
    keys = [int(line.split()[1]) for line in conf.splitlines()
            if line.strip().startswith("ipc_key ")]
    assert len(keys) == len(set(keys)), sorted(keys)
    assert 7715 in keys and 8825 in keys and 8826 in keys


def test_bluealsa_carries_both_roles_sr029():
    """The panel is the gateway's hands-free unit AND a headset's gateway.

    THIS TEST USED TO REFUSE THE SECOND HALF, and it was right to while the
    panel only ever played audio IN. The Owner ruled on 2026-09-19 that the
    panel must also connect out to a Bluetooth headset, which is the
    source/gateway role; B1 enables it. The four are pinned positively rather
    than the refusal simply deleted, because the two original profiles are
    what the wall runs on today and nothing else would be left asserting them.

    Bluetooth negotiates per peer, so holding all four is not a contradiction:
    a laptop takes the panel's HF/sink side and a headset takes its AG/source
    side. Measured on the panel with all four enabled -- bluealsa started
    clean and the dev PC still negotiated `hfphf`.
    """
    override = read(WALL / "wall-bluealsa-override.conf")
    # The COMMAND, not the prose above it: the comment quotes the stock unit's
    # own flags, and a test that grepped the whole file would pass on the
    # explanation rather than on what the panel runs.
    command = [line for line in override.splitlines()
               if line.startswith("ExecStart=") and line.strip() != "ExecStart="]
    assert len(command) == 1, command
    command = command[0]
    assert "-p hfp-hf" in command, "hfp-hf: the panel is the gateway's headset"
    assert "-p a2dp-sink" in command, "music into the panel must still work"
    assert "-p hfp-ag" in command, "hfp-ag: the panel is its own headset's gateway"
    assert "-p a2dp-source" in command, "a2dp-source: the panel plays out to a headset"


@pytest.mark.parametrize("tree,expected", [
    ("", []),
    ("/org/bluealsa\n", []),
    # v4 -- what the panel runs. The profile names the segment.
    ("/org/bluealsa/hci0/dev_AA_BB_CC_DD_EE_FF/hfphf/sink\n", ["AA:BB:CC:DD:EE:FF"]),
    # v3, still accepted so the fix does not break an older BlueALSA
    ("/org/bluealsa/hci0/dev_AA_BB_CC_DD_EE_FF/sco/sink\n", ["AA:BB:CC:DD:EE:FF"]),
    # a2dp endpoints are not a call and must not start a microphone -- in both
    # spellings, because v4 writes `a2dpsnk` where v3 wrote `a2dp`
    ("/org/bluealsa/hci0/dev_AA_BB_CC_DD_EE_FF/a2dp/sink\n", []),
    ("/org/bluealsa/hci0/dev_AA_BB_CC_DD_EE_FF/a2dpsnk/sink\n", []),
    # the far end's voice is the OTHER direction and is not this leg
    ("/org/bluealsa/hci0/dev_AA_BB_CC_DD_EE_FF/sco/source\n", []),
    ("/org/bluealsa/hci0/dev_AA_BB_CC_DD_EE_FF/hfphf/source\n", []),
    # AG is the panel playing OUT to a headset. Its sink is not a microphone
    # destination, and matching it would point this leg backwards. Goal 2 adds
    # that direction deliberately or not at all.
    ("/org/bluealsa/hci0/dev_AA_BB_CC_DD_EE_FF/hfpag/sink\n", []),
    ("/org/bluealsa/hci0/dev_11_22_33_44_55_66/hfphf/sink\n"
     "/org/bluealsa/hci0/dev_AA_BB_CC_DD_EE_FF/hfphf/sink\n",
     ["11:22:33:44:55:66", "AA:BB:CC:DD:EE:FF"]),
])
def test_only_an_sco_sink_is_a_call_sr029(btmic, tree, expected):
    assert btmic.parse_sco_sinks(tree) == expected


def test_the_parser_is_held_against_a_captured_tree_not_an_invented_one_sr029(btmic):
    """The fixture is `busctl tree org.bluealsa` off the panel, verbatim.

    THIS IS THE TEST THAT WAS MISSING, and its absence is why the leg could
    ship dead. The parametrised cases above are hand-written strings, and a
    hand-written string agrees with whatever the parser happens to expect --
    the previous version of this file fed it `sco/sink`, which is precisely
    the spelling the regex was written against and precisely the spelling no
    panel has ever published. `hciconfig` on the wall read `TX sco: 0`.

    Only the ADDRESS in the fixture is substituted (LLR-979). The path shape,
    the indentation and the box-drawing characters are as captured, so a
    future BlueALSA that renames a segment again fails here first.
    """
    tree = (Path(__file__).resolve().parent / "fixtures"
            / "bluealsa-v4-busctl-tree.txt").read_text(encoding="utf-8")
    assert btmic.parse_sco_sinks(tree) == ["AA:BB:CC:DD:EE:FF"], (
        "the real v4 object path must be recognised as a call")


def test_a_call_in_progress_is_never_moved_to_another_phone_sr029(btmic):
    both = ["11:22:33:44:55:66", "AA:BB:CC:DD:EE:FF"]
    assert btmic.decide(both, None) == "11:22:33:44:55:66", "deterministic, not arbitrary"
    assert btmic.decide(both, "AA:BB:CC:DD:EE:FF") == "AA:BB:CC:DD:EE:FF"
    assert btmic.decide([], "AA:BB:CC:DD:EE:FF") is None


def test_the_bt_mic_leg_reads_the_selected_mic_and_writes_sco_sr029(btmic):
    argv = btmic.loop_argv("AA:BB:CC:DD:EE:FF")
    assert "mic_selected" in argv
    assert "bluealsa:DEV=AA:BB:CC:DD:EE:FF,PROFILE=sco" in argv
    assert argv[0].endswith("wall-alsaloop-guard.py"), "item 25's lesson applies here too"
    # HFP is mono at 8 or 16 kHz (review finding 4, accepted): asking for stereo
    # would make every open a conversion nobody asked for.
    assert argv[argv.index("--channels") + 1] == "1"


def test_bluealsa_unreachable_means_no_call_not_an_open_microphone_sr029(btmic):
    """The failure direction that matters is a mic that stays open."""
    def explode(*args, **kwargs):
        raise OSError("no busctl here")

    assert btmic.read_sinks(run=explode) == []

    def refuse(*args, **kwargs):
        return _Reply(1, "", "no such service")

    assert btmic.read_sinks(run=refuse) == []


@pytest.mark.parametrize("raw,expected", [
    (None, 5.0), ("", 5.0), ("nonsense", 5.0), ("nan", 5.0),
    ("0.1", 1.0), ("600", 60.0), ("12", 12.0),
])
def test_the_bt_poll_is_clamped_not_refused_sr029(btmic, raw, expected):
    """No operator is standing in front of this daemon."""
    assert btmic.poll_seconds(raw) == expected


def test_the_bt_mic_leg_stops_when_bus_mode_is_rolled_back_sr029(btmic, tmp_path):
    """`wall-audio-mode trigger` is the Owner's rollback and must roll this back too."""
    mode = tmp_path / "audio-mode"
    assert btmic.bus_mode_active(mode) is False, "a missing file is not bus mode"
    mode.write_text("trigger\n", encoding="utf-8")
    assert btmic.bus_mode_active(mode) is False
    mode.write_text("bus\n", encoding="utf-8")
    assert btmic.bus_mode_active(mode) is True


def test_firstboot_seeds_the_mic_knobs_only_if_absent_sr029():
    """The amp-trigger.env rule: a re-run must not discard a bench number."""
    text = read(WALL / "wall-firstboot.sh")
    assert "if [ ! -f /etc/wall-panel/audio-mic.env ]; then" in text
    assert "wall-audio-output mic --render" in text
    assert "wall-bt-call.py" in text, "the supervisor must be installed"
    for unit in ("wall-mic-rear.service", "wall-bt-call.service"):
        assert unit in text, "%s must be installed" % unit


def test_the_mode_switch_takes_the_mic_legs_with_it_sr029():
    """Item 25's lesson: a forwarder left holding a dmix leaves a stale segment."""
    text = read(WALL / "wall-audio-mode")
    stop = [line for line in text.splitlines() if "unit stop" in line]
    assert any("wall-mic-rear.service" in line and "wall-bt-call.service" in line
               for line in stop), stop
    assert "wall-mic-rear wall-bt-call" in text, "and the IPC sweep must know them"


# ── what review found, and the asymmetry it forced ────────────────────────
# Both of these are regression tests for a FAIL-OPEN on the one control in this
# design whose failure nobody in the room can hear (terra, 2026-09-14).

def test_a_mic_leg_that_will_not_stop_fails_the_apply_sr029(applier, policy, monkeypatch):
    """Failing to START a microphone is degradation. Failing to STOP one is not.

    Before this, both directions were `required=False`: a transient systemctl
    error would have persisted `input_muted: true`, returned success, and left
    the microphone transmitting with the panel believing it was muted.
    """
    muted, _ = policy.apply_event(policy.default_state(),
                                  {"kind": "set_input_mute", "muted": True})

    def refuse_to_stop(argv, **kwargs):
        if argv[0].endswith("systemctl") and len(argv) > 2 and argv[1] == "stop" \
                and argv[2] in policy.MIC_LEGS:
            return _Reply(1, "", "Job for %s failed" % argv[2])
        if argv[0].endswith("amixer") and "cget" in argv:
            return _Reply(0, "  : values=66,66,24,24,0,0,24,24\n")
        return _Reply(0)

    shell = applier.Applier(run=refuse_to_stop)
    assert applier.apply_plan(muted, shell) > 0, \
        "a microphone that would not stop must NOT report success"


def test_a_capture_switch_that_will_not_close_fails_the_apply_sr029(
        applier, policy, monkeypatch):
    """The hardware half of the mute fails in the same direction as the legs."""
    monkeypatch.setattr(applier, "headset_card", lambda *a, **k: None)
    muted, _ = policy.apply_event(policy.default_state(),
                                  {"kind": "set_input_mute", "muted": True})

    def refuse_nocap(argv, **kwargs):
        if argv[0].endswith("amixer") and "nocap" in argv:
            return _Reply(1, "", "Unable to find simple control 'Capture',0")
        if argv[0].endswith("amixer") and "cget" in argv:
            return _Reply(0, "  : values=66,66,24,24,0,0,24,24\n")
        return _Reply(0)

    assert applier.apply_plan(muted, applier.Applier(run=refuse_nocap)) > 0

    # ... and the UN-mute direction does not, because a capture switch that will
    # not open is a microphone that does not work, which the leg already said.
    live = policy.default_state()

    def refuse_cap(argv, **kwargs):
        if argv[0].endswith("amixer") and "cap" in argv and "nocap" not in argv:
            return _Reply(1, "", "Unable to find simple control 'Capture',0")
        if argv[0].endswith("amixer") and "cget" in argv:
            return _Reply(0, "  : values=66,66,24,24,0,0,24,24\n")
        return _Reply(0)

    assert applier.apply_plan(live, applier.Applier(run=refuse_cap)) == 0


def test_the_bt_supervisor_re_checks_the_mute_every_poll_sr029(btmic, policy, tmp_path):
    """It is Restart=always, so "it was stopped once" is not a property.

    An operator restart, a daemon-reload workflow, a crash, or a stop that failed
    during an apply would each have reopened the microphone into a live call.
    The supervisor therefore reads the state itself rather than trusting that a
    command reached it.
    """
    state = tmp_path / "audio-state.json"

    def store(value):
        state.write_text(json.dumps(value), encoding="utf-8")

    store(policy.default_state())
    assert btmic.mic_allowed(state) is True, "speaker, unmuted: a mic may run"

    muted, _ = policy.apply_event(policy.default_state(),
                                  {"kind": "set_input_mute", "muted": True})
    store(muted)
    assert btmic.mic_allowed(state) is False, "ruling E's mute reaches the supervisor"

    absent, _ = policy.apply_event(policy.default_state(),
                                   {"kind": "headset", "present": True})
    absent, _ = policy.apply_event(absent, {"kind": "headset", "present": False})
    store(absent)
    assert btmic.mic_allowed(state) is False, "ruling 7 reaches it too"


@pytest.mark.parametrize("content", [None, "", "not json", "{oops"])
def test_an_unparseable_state_never_opens_a_microphone_sr029(btmic, tmp_path, content):
    """A document that cannot be READ answers False. That gate fails CLOSED.

    A leg that does not run is a degraded panel; a leg that runs against a mute
    is the failure nobody in the room can see, so an absent or unparseable state
    file is not consent.
    """
    state = tmp_path / "audio-state.json"
    if content is not None:
        state.write_text(content, encoding="utf-8")
    assert btmic.mic_allowed(state) is False


@pytest.mark.parametrize("content", ["[]", '{"output": 12}', '{"input_muted": "yes"}',
                                     '{"volume": {"speaker": "loud"}}'])
def test_a_damaged_state_comes_back_MUTED_sr029(btmic, tmp_path, content):
    """A damaged file must not turn a privacy control from muted to live.

    This test asserted the opposite in the first round, on the argument that the
    applier and the supervisor normalizing the same document the same way made
    it safe. Review (terra, round 2) refused that, correctly: agreeing to open a
    microphone nobody asked for is not safety. `normalize` now returns
    `input_muted: True` for any document that needed repair, so BOTH halves see
    the safe answer and they still agree.
    """
    state = tmp_path / "audio-state.json"
    state.write_text(content, encoding="utf-8")
    assert btmic.mic_allowed(state) is False


def test_a_repair_mutes_the_input_but_costs_nothing_else_sr029(policy):
    """Field by field is kept: a typo must not cost the panel its audio policy.

    Only the microphone fails closed, because only the microphone's default is
    the unsafe direction.
    """
    repaired = policy.normalize({"output": "speakers", "volume": {"speaker": 80}})
    assert repaired["input_muted"] is True, "damage mutes the input"
    assert repaired["output"] == "speaker", "and the rest still falls back sanely"
    assert repaired["volume"]["speaker"] == 80, "a good field survives a bad one"

    # AN ABSENT KEY IS NOT CONSENT EITHER, and the earlier version of this test
    # blessed the opposite (terra, round 4). A truncated write is
    # indistinguishable from a file that never had the field, so absence is
    # muted; only an explicit boolean `false` un-mutes.
    partial = policy.normalize({"output": "headset"})
    assert partial["input_muted"] is True
    assert policy.normalize({})["input_muted"] is True
    # And a whole, valid document is untouched in both directions.
    assert policy.normalize(policy.default_state()) == policy.default_state()


def test_the_supervisor_and_the_applier_share_one_definition_of_mic_live_sr029(btmic):
    """The policy is not duplicated: firstboot installs both beside each other."""
    source = read(BT_MIC)
    assert "policy.mic_live" in source, "the single definition, not a second copy"
    assert "import wall_audio_state" in source
    installed = read(WALL / "wall-firstboot.sh")
    assert "wall_audio_state.py" in installed and "wall-bt-call.py" in installed
    # Both into the SAME directory, or the import above cannot resolve.
    block = installed.split("wall_audio_state.py wall-bt-call.py", 1)[1][:400]
    assert "/usr/local/lib/wall-panel/" in block


# ── review round 2: the restart paths, and telling the truth about hardware ─

def test_both_mic_units_re_check_the_mute_on_every_start_sr029():
    """Restart=always means "it was stopped once" is not a property.

    A guard crash, an operator restart, a daemon-reload workflow, or a stop that
    FAILED during an apply would each bring a mic leg back with the state still
    saying muted. Found once per leg by review (terra, rounds 1 and 2).
    """
    for unit in (MIC_REAR_UNIT_FILE, BT_MIC_UNIT_FILE):
        text = read(unit)
        assert "Restart=always" in text, "the premise of the gate"
        conditions = [line for line in text.splitlines()
                      if line.startswith("ExecCondition=")]
        assert any("audio-mode" in line for line in conditions), \
            "%s must still carry the bus-mode gate" % unit.name

    # THE REAR LEG KEEPS THE UNIT GATE. It is a microphone and nothing else,
    # so refusing to start is the whole of what it needs to do when muted.
    assert any("mic-allowed" in line for line in read(MIC_REAR_UNIT_FILE).splitlines()
               if line.startswith("ExecCondition=")), \
        "wall-mic-rear can be restarted behind a mute"


def test_the_call_supervisor_enforces_the_mute_in_process_not_at_the_unit_sr029(btmic):
    """The same guarantee, moved, because the unit grew a second direction.

    wall-bt-call carries the far END as well as the microphone now, and
    muting your microphone must not silence the person you are listening to
    (WSN-027 read with the call plan). A unit-level `mic-allowed` gate stops
    both legs together, so it was removed -- and removing a guarantee without
    replacing it is how this file's defects have always started.

    The replacement is stricter, not weaker: the unit gate is evaluated once
    per START, so an operator restart races it, while this is re-read on
    every 0.25 s tick and cannot be outrun. It is also faster than the
    APPLIER stopping the unit, which is what used to enforce it.
    """
    unit = read(BT_MIC_UNIT_FILE)
    conditions = [line for line in unit.splitlines() if line.startswith("ExecCondition=")]
    assert not any("mic-allowed" in line for line in conditions), \
        "a unit-level mute gate would take the far-end leg down with the microphone"

    source = read(WALL / "wall-bt-call.py")
    # The slow poll must not own the mute: the tick loop has to re-check it.
    # Bounded at `finally:` -- the teardown below it stops both legs, which is
    # correct there and would make this assertion pass for the wrong reason.
    tick = source.split("while waited < interval", 1)[1].split("finally:", 1)[0]
    assert "mic_allowed()" in tick, \
        "the mute is only re-checked once per poll; that can be five seconds late"
    assert "mic_leg.stop()" in tick, "the tick must stop the MICROPHONE leg"
    assert "voice_leg.stop()" not in tick, \
        "the tick stops the far-end leg too, which is the thing this must not do"


def test_the_mic_allowed_gate_takes_no_lock_sr029(applier):
    """It is asked by an ExecCondition while the apply that starts the leg holds it.

    A gate that blocked on the apply lock would deadlock the very apply it is
    gating, which is the same shape as the withdrawn firstboot ordering.
    """
    source = read(APPLIER)
    dispatch = source.split('if arguments.command == "mic-allowed":', 1)[1][:600]
    assert "apply_lock" not in dispatch
    # and it is dispatched BEFORE the block that takes the lock
    assert source.index('"mic-allowed"') < source.index("with apply_lock(")


@pytest.mark.parametrize("stored,allowed", [
    ({"output": "speaker", "input_muted": False}, 0),
    ({"output": "speaker", "input_muted": True}, 1),
    # Item J: output Mute couples the microphone, so the gate refuses.
    ({"output": "mute", "input_muted": False}, 1),
    ({"output": "mute", "input_muted": True}, 1),
    # ruling 7: headset selected, adapter absent -> nothing tunnelled
    ({"output": "headset", "input_muted": False, "headset_present": False}, 1),
    ({"output": "headset", "input_muted": False, "headset_present": True}, 0),
])
def test_mic_allowed_answers_the_policy_sr029(applier, tmp_path, stored, allowed):
    state = tmp_path / "audio-state.json"
    state.write_text(json.dumps(stored), encoding="utf-8")
    assert applier.main(["--state", str(state), "mic-allowed"]) == allowed


def test_a_missing_state_file_is_not_consent_sr029(applier, tmp_path):
    """And the two gates must answer identically, or they can disagree about a mic.

    Not a hardship: the applier SAVES the state before it applies the plan, so by
    the time it runs `systemctl start` on a mic leg the file is there.
    """
    missing = tmp_path / "nothing.json"
    assert applier.main(["--state", str(missing), "mic-allowed"]) == 1
    btmic_module = load(BT_MIC, "wall_bt_mic_gate")
    assert btmic_module.mic_allowed(missing) is False
    source = read(APPLIER)
    assert "save_state" in source.split("def _locked_apply", 1)[1].split("apply_plan(", 1)[0]


def test_adapter_absence_still_asserts_the_builtin_input_mute_sr029(
        applier, policy, tmp_path, monkeypatch):
    """Slow USB enumeration must not defer the PCH privacy control with it."""
    state = tmp_path / "audio-state.json"
    state.write_text(json.dumps(policy.default_state()), encoding="utf-8")
    input_mute = tmp_path / "audio-input-mute.env"
    monkeypatch.setattr(applier, "INPUT_MUTE_ENV", input_mute)
    monkeypatch.setattr(applier, "adapter_present", lambda _card: False)
    monkeypatch.setattr(applier, "current_mode", lambda: "bus")
    monkeypatch.setattr(applier, "headset_card", lambda: None)

    class RecordingApplier:
        dry_run = False

        def __init__(self, **_kwargs):
            self.commands = []

        def command(self, argv, required=True, **_kwargs):
            self.commands.append((argv, required))
            return 0

        def capture(self, argv, timeout=15):
            # Stops now run while the adapter is absent, and the mic leg's
            # stop is verified by asking systemd; "inactive" is its answer.
            return "inactive\n"

    recorder = RecordingApplier()
    monkeypatch.setattr(applier, "Applier", lambda **_kwargs: recorder)
    arguments = SimpleNamespace(state=state, command="input-mute", value="on",
                                dry_run=False)

    assert applier._locked_apply(arguments) == 0
    assert input_mute.read_text(encoding="utf-8") == "WALL_AUDIO_INPUT_MUTED=1\n"
    assert (["/usr/bin/amixer", "-c", "PCH", "-q", "sset", "Capture", "nocap"],
            True) in recorder.commands
    assert not any("ICUSBAUDIO7D" in command for command, _ in recorder.commands)


def test_a_rear_level_that_would_not_lower_fails_the_apply_sr029(applier, policy):
    """It reported success whether or not the write landed (terra, round 2).

    Failing to RAISE the rear pair is a quiet mic return. Failing to LOWER it
    leaves the desktop's input wired to live channels after the leg has gone,
    which is the independent hardware barrier this is supposed to be.
    """
    raised = "  : values=66,66,24,24,66,66,24,24\n"

    def refuse_cset(argv, **kwargs):
        if argv[0].endswith("amixer") and "cset" in argv:
            return _Reply(1, "", "Unable to find control")
        if argv[0].endswith("amixer") and "cget" in argv:
            return _Reply(0, raised)
        return _Reply(0)

    # Lowering (no mic leg wanted): a refused write is reported and counted.
    muted, _ = policy.apply_event(policy.default_state(),
                                  {"kind": "set_input_mute", "muted": True})
    assert applier.apply_plan(muted, applier.Applier(run=refuse_cset)) > 0

    # Raising: a refused write is a quiet microphone, not a failed apply.
    lowered = "  : values=66,66,24,24,0,0,24,24\n"

    def refuse_raise(argv, **kwargs):
        if argv[0].endswith("amixer") and "cset" in argv:
            return _Reply(1, "", "Unable to find control")
        if argv[0].endswith("amixer") and "cget" in argv:
            return _Reply(0, lowered)
        return _Reply(0)

    assert applier.apply_plan(policy.default_state(),
                             applier.Applier(run=refuse_raise)) == 0


def test_set_rear_level_reports_what_actually_happened_sr029(applier):
    """The unconditional `return True` is what made the above invisible."""
    raised = "  : values=66,66,24,24,66,66,24,24\n"

    def refuse(argv, **kwargs):
        if "cset" in argv:
            return _Reply(1, "", "nope")
        return _Reply(0, raised)

    assert applier.set_rear_level(applier.Applier(run=refuse), "ICUSBAUDIO7D", 0) is False

    def accept(argv, **kwargs):
        if "cset" in argv:
            return _Reply(0)
        return _Reply(0, raised)

    assert applier.set_rear_level(applier.Applier(run=accept), "ICUSBAUDIO7D", 0) is True


# ── the Back jack's hardware level follows the Front's (LLR-1420) ──────────

def _mixer(applier, initial, cget_text=None):
    """A stateful fake amixer over numid 8. Returns (applier, state, argv log)."""
    state = {"values": list(initial)}
    log = []

    def run(argv, **kwargs):
        if argv[0].endswith("amixer") and "cget" in argv:
            if cget_text is not None:
                return _Reply(0, cget_text)
            return _Reply(0, "numid=8\n  ; type=INTEGER\n  : values=%s\n"
                          % ",".join(str(v) for v in state["values"]))
        if argv[0].endswith("amixer") and "cset" in argv and "numid=8" in argv:
            log.append(list(argv))
            state["values"] = [int(v) for v in argv[-1].split(",")]
            return _Reply(0)
        return _Reply(0, "inactive\n")

    return applier.Applier(run=run), state, log


def test_the_back_level_follows_the_front_and_touches_only_4_and_5_llr1420(applier):
    """Read all eight, change channels 4 and 5, write all eight back."""
    mixer, state, log = _mixer(applier, [66, 66, 24, 24, 0, 0, 24, 24])
    assert applier.set_back_level(mixer, "ICUSBAUDIO7D") is True
    assert log == [["/usr/bin/amixer", "-c", "ICUSBAUDIO7D", "-q", "cset",
                    "numid=8", "66,66,24,24,66,66,24,24"]]
    assert state["values"][:4] == [66, 66, 24, 24], "0-3 untouched"
    assert state["values"][6:] == [24, 24], "6/7 (the mic return) untouched"


def test_the_back_level_tracks_a_different_front_level_llr1420(applier):
    mixer, state, log = _mixer(applier, [90, 80, 24, 24, 66, 66, 197, 197])
    assert applier.set_back_level(mixer, "ICUSBAUDIO7D") is True
    assert log[-1][-1] == "90,80,24,24,90,80,197,197"


def test_the_back_level_writes_nothing_when_already_equal_llr1420(applier):
    mixer, state, log = _mixer(applier, [66, 66, 24, 24, 66, 66, 197, 197])
    assert applier.set_back_level(mixer, "ICUSBAUDIO7D") is True
    assert log == []


@pytest.mark.parametrize("text", ["", "nothing useful", "  : values=66,66\n",
                                  "  : values=a,b,c,d,e,f,g,h\n"])
def test_an_unreadable_back_level_read_moves_nothing_llr1420(applier, text):
    mixer, state, log = _mixer(applier, [66, 66, 24, 24, 0, 0, 24, 24], cget_text=text)
    assert applier.set_back_level(mixer, "ICUSBAUDIO7D") is False
    assert log == [], "no write on a read that did not parse"


def test_a_refused_back_level_write_is_a_note_not_a_failed_apply_llr1420(applier):
    def refuse(argv, **kwargs):
        if "cset" in argv:
            return _Reply(1, "", "nope")
        return _Reply(0, "  : values=66,66,24,24,0,0,24,24\n")

    mixer = applier.Applier(run=refuse)
    assert applier.set_back_level(mixer, "ICUSBAUDIO7D") is False


def test_every_apply_with_the_adapter_present_sets_the_back_level_llr1420(
        applier, policy):
    """The adapter-return path and boot both go through apply_plan.

    Starting from the 2026-11-01 panel reading plus a fresh-adapter case (4/5 at
    0), the end state has 4/5 equal to 0/1, 0-3 untouched, and 6/7 the mic pair
    (0 here, because the input is muted). An apply WITHOUT the adapter touches
    no mixer values at all.
    """
    muted, _ = policy.apply_event(policy.default_state(),
                                  {"kind": "set_input_mute", "muted": True})
    mixer, state, log = _mixer(applier, [66, 66, 24, 24, 0, 0, 197, 197])
    assert applier.apply_plan(muted, mixer) == 0
    assert state["values"] == [66, 66, 24, 24, 66, 66, 0, 0]

    # Also in a position that is not Speaker: the level is inert there but the
    # state is the same after any sequence of positions.
    headset_off = dict(muted, output="mute")
    mixer, state, log = _mixer(applier, [66, 66, 24, 24, 0, 0, 197, 197])
    applier.apply_plan(headset_off, mixer)
    assert state["values"][4:6] == [66, 66]

    mixer, state, log = _mixer(applier, [66, 66, 24, 24, 0, 0, 197, 197])
    applier.apply_plan(muted, mixer, adapter_ok=False)
    assert log == [] and state["values"] == [66, 66, 24, 24, 0, 0, 197, 197]


# ── review round 3: the gate's own fail-open, and two boundaries ───────────

@pytest.mark.parametrize("content", ["", "not json", "{oops", '{"input_muted": "yes"}',
                                     "[]", '{"output": 12}'])
def test_the_applier_gate_refuses_a_damaged_state_too_sr029(applier, tmp_path, content):
    """It used load_state, which exists to keep AUDIO working, not a microphone.

    load_state turns an unreadable or unparseable file into `default_state()` --
    Speaker, UNMUTED -- so the gate exited 0 and started a real forwarder off a
    corrupt file while claiming "every failure answers 1". It also disagreed with
    the Bluetooth supervisor, which parses the document itself (terra, round 3).
    """
    state = tmp_path / "audio-state.json"
    state.write_text(content, encoding="utf-8")
    assert applier.main(["--state", str(state), "mic-allowed"]) == 1


def test_both_gates_answer_the_same_for_every_state_sr029(applier, tmp_path):
    """Two gates on one privacy control must not be able to disagree."""
    btmic_module = load(BT_MIC, "wall_bt_mic_agree")
    state = tmp_path / "audio-state.json"
    cases = [
        None,                                             # missing
        "", "not json", "{oops",                          # unparseable
        "[]", '{"output": 12}', '{"input_muted": "yes"}',  # damaged
        '{"volume": {"speaker": 101}}',                   # clamped
        '{"output": "speaker", "input_muted": false}',    # clean, allowed
        '{"output": "speaker", "input_muted": true}',     # clean, muted
        '{"output": "headset", "input_muted": false, "headset_present": false}',
    ]
    for content in cases:
        if content is None:
            state.unlink(missing_ok=True)
        else:
            state.write_text(content, encoding="utf-8")
        gate = applier.main(["--state", str(state), "mic-allowed"]) == 0
        supervisor = btmic_module.mic_allowed(state)
        assert gate is supervisor, "the two gates disagree about %r" % content


@pytest.mark.parametrize("stored,expected_level,muted", [
    (101, 100, True),
    (-1, 0, True),
    (100, 100, False),
    (0, 0, False),
    (60, 60, False),
])
def test_a_clamped_volume_counts_as_a_repair_sr029(policy, stored, expected_level, muted):
    """The rule failed on its own boundary (terra, round 3).

    `{"speaker": 101}` came back as 100 and stayed UNMUTED, while the applier
    journaled the same document as repaired -- so the two halves already
    disagreed in the log about whether anything had been replaced.
    """
    state = policy.normalize({"output": "speaker", "input_muted": False,
                              "volume": {"speaker": stored, "headset": 60}})
    assert state["volume"]["speaker"] == expected_level
    assert state["input_muted"] is muted


def test_a_mode_switch_refuses_while_a_microphone_is_still_running_sr029():
    """Every other leg surviving a stop is a wrong noise. This one is a live mic.

    A mode switch changes the ALSA chain, but an already-open client keeps the
    graph it opened with -- so a surviving wall-mic-rear goes on sending the room
    to the desktop's input in a mode whose whole point is that the audio work was
    rolled back.
    """
    text = read(WALL / "wall-audio-mode")
    assert "stop_mic_legs_or_refuse()" in text
    # It runs BEFORE anything else in the mode switch moves.
    body = text.split("  trigger|panel|bus)", 1)[1]
    assert body.index("stop_mic_legs_or_refuse") < body.index("remember_active")
    # It escalates rather than noting a failure and carrying on, and it aborts.
    helper = text.split("stop_mic_legs_or_refuse() {", 1)[1].split("\n}", 1)[0]
    assert "is-active" in helper
    assert "kill" in helper
    assert "return 1" in helper
    assert "REFUSING" in helper
    assert "stop_mic_legs_or_refuse || exit 1" in text


# ── review round 4: the one rule, and the stop that has to bite ───────────

@pytest.mark.parametrize("raw,muted", [
    ({"output": "speaker", "input_muted": False}, False),
    ({"output": "speaker", "input_muted": True}, True),
    ({}, True),
    ({"output": "speaker"}, True),
    ({"input_muted": "false"}, True),
    ({"input_muted": 0}, True),
    ({"input_muted": None}, True),
    ([], True),
    ("nonsense", True),
    (None, True),
])
def test_the_microphone_is_muted_unless_the_document_says_false_sr029(policy, raw, muted):
    """The one rule, after four rounds found four ways round the last one.

    Not "unless it says true", and not "unless a field was repaired": both of
    those left a hole, because a TRUNCATED write and an unreadable file are
    indistinguishable from a fresh one if absence counts as consent.
    """
    assert policy.normalize(raw)["input_muted"] is muted


def test_an_unreadable_state_file_is_not_rewritten_into_consent_sr029(applier, tmp_path):
    """The applier PERSISTS what it loaded before it applies it.

    So an unreadable file returning the unmuted default was rewritten as a
    valid, unmuted document, and the units' own ExecCondition then saw consent
    nobody gave. A file that cannot be read comes back MUTED.
    """
    damaged = tmp_path / "audio-state.json"
    damaged.write_text("{truncated", encoding="utf-8")
    state, note = applier.load_state(damaged)
    assert state["input_muted"] is True
    assert "MUTED" in note

    # A panel that has NEVER been configured is different in kind: there is no
    # prior mute to lose, and a fresh image whose microphone needs a button
    # press nobody has a button for yet would be the worse failure.
    fresh, note = applier.load_state(tmp_path / "never-written.json")
    assert fresh["input_muted"] is False
    assert fresh == applier.policy.default_state()


def test_muting_escalates_to_a_kill_rather_than_counting_and_moving_on_sr029(
        applier, policy):
    """A stop that failed left an already-open alsaloop transmitting.

    apply_plan counted the failure and carried on; wall-mic-rear has no runtime
    state recheck, so its open PCM went on sending the room to the desktop's
    input while the stored state said muted. The mode switch already escalated;
    `input-mute` did not (terra, round 4).
    """
    muted, _ = policy.apply_event(policy.default_state(),
                                  {"kind": "set_input_mute", "muted": True})
    seen = []

    def stubborn(argv, **kwargs):
        seen.append(list(argv))
        if argv[0].endswith("systemctl") and argv[1] == "stop" \
                and len(argv) > 2 and argv[2] in policy.MIC_LEGS:
            return _Reply(1, "", "Job failed")
        if argv[0].endswith("systemctl") and argv[1] == "show" \
                and argv[-1] in policy.MIC_LEGS:
            return _Reply(0, "active\n")   # still running, and it SAYS so
        if argv[0].endswith("amixer") and "cget" in argv:
            return _Reply(0, "  : values=66,66,24,24,0,0,24,24\n")
        return _Reply(0)

    assert applier.apply_plan(muted, applier.Applier(run=stubborn)) > 0
    kills = [argv for argv in seen
             if argv[0].endswith("systemctl") and argv[1] == "kill"
             and argv[-1] in policy.MIC_LEGS]
    assert kills, "a mic leg that will not stop must be KILLED, not just counted"


def test_a_mic_leg_that_stops_normally_is_never_killed_sr029(applier, policy):
    """Escalation only where it is needed: a clean stop stays a clean stop."""
    muted, _ = policy.apply_event(policy.default_state(),
                                  {"kind": "set_input_mute", "muted": True})
    seen = []

    def obedient(argv, **kwargs):
        seen.append(list(argv))
        if argv[0].endswith("systemctl") and argv[1] == "show":
            return _Reply(0, "inactive\n")   # the stop worked, confirmed
        if argv[0].endswith("amixer") and "cget" in argv:
            return _Reply(0, "  : values=66,66,24,24,0,0,24,24\n")
        return _Reply(0)

    assert applier.apply_plan(muted, applier.Applier(run=obedient)) == 0
    assert not [argv for argv in seen
                if argv[0].endswith("systemctl") and argv[1] == "kill"]


# ── review round 5: "gone" and "I could not ask" are different answers ─────

@pytest.mark.parametrize("stdout,code,expected", [
    ("inactive\n", 0, False),
    ("failed\n", 0, False),
    ("active\n", 0, True),
    ("activating\n", 0, True),
    # NOT gone: it is still shutting down, and a microphone that is still
    # shutting down is still open.
    ("deactivating\n", 0, True),
    ("reloading\n", 0, True),
    # Unobservable, all of these. None, and every caller must treat it as live.
    ("", 0, None),
    ("\n", 0, None),
    (None, 1, None),
])
def test_unit_active_never_guesses_sr029(applier, stdout, code, expected):
    """`systemctl is-active --quiet` could not express this and that was the bug.

    It exits non-zero for an inactive unit AND for a D-Bus error, a timeout or a
    missing systemctl, and Applier.command collapses all of them to 1 -- so "the
    microphone is gone" and "I could not ask whether the microphone is gone"
    were the same answer (terra, round 5).
    """
    def reply(argv, **kwargs):
        return _Reply(code, stdout if stdout is not None else "")

    assert applier.unit_active(applier.Applier(run=reply), "x.service") is expected


def test_an_unqueryable_mic_leg_fails_the_apply_sr029(applier, policy):
    """Unknown must fail the apply, not pass it."""
    def unqueryable(argv, **kwargs):
        if argv[0].endswith("systemctl") and argv[1] == "show":
            return _Reply(1, "", "Failed to connect to bus")
        if argv[0].endswith("amixer") and "cget" in argv:
            return _Reply(0, "  : values=66,66,24,24,0,0,24,24\n")
        return _Reply(0)

    muted, _ = policy.apply_event(policy.default_state(),
                                  {"kind": "set_input_mute", "muted": True})
    assert applier.apply_plan(muted, applier.Applier(run=unqueryable)) > 0


def test_the_mode_script_also_refuses_an_unqueryable_mic_leg_sr029():
    """The same distinction, in the shell half."""
    text = read(WALL / "wall-audio-mode")
    assert "mic_leg_gone()" in text
    helper = text.split("mic_leg_gone() {", 1)[1].split("\n}", 1)[0]
    assert "ActiveState" in helper, "is-active cannot express 'I could not ask'"
    assert "inactive|failed) return 0" in helper
    assert "*) return 1" in helper, "anything else, including empty, is STILL THERE"
    # Scoped to the helper's own body: `remember_active` legitimately uses
    # `is-active --quiet` elsewhere, where "I could not ask" is not a safety
    # question.
    stopper = text.split("stop_mic_legs_or_refuse() {", 1)[1].split("\n}", 1)[0]
    decisions = [line for line in stopper.splitlines()
                 if not line.strip().startswith(("echo", "#"))]
    assert not any("is-active" in line for line in decisions), decisions


# ── removable adapter deferral must not hide a half-applied switch ──────────

def test_an_absent_adapter_defers_the_mode_switch_with_consistent_selection_sr039():
    """A firstboot run must not be red merely because the USB adapter is out."""
    text = read(WALL / "wall-audio-mode")
    assert "adapter_present()" in text
    assert 'require_mode_selection "$1"' in text
    deferred = text.split('if ! adapter_present; then', 1)[1].split('\n    fi', 1)[0]
    # The CHECKED wrapper, not the raw one. Terra 2026-09-17 found that the
    # deferred branch ignored the selection's status, so a failed write still
    # logged "selection recorded" and exited zero -- firstboot green with no
    # selection on disk for the udev re-add to reassert. The behaviour is
    # proven in tests/test_wall_audio_mode_selection.py, which EXECUTES these
    # functions; this line only holds the deferred branch to the checked call.
    # `exit $?`, not `exit 1`: the helper's inconsistent-state code is distinct
    # and must survive to the caller (Terra round 2).
    assert 'require_mode_selection "$1" || exit $?' in deferred
    assert "exit 0" in deferred
    # No process may be stopped or started in this path: there is no adapter
    # graph to reconcile, and changing legs here would manufacture a failure.
    assert "unit " not in deferred
    body = text.split("  trigger|panel|bus)", 1)[1]
    assert body.index("if ! adapter_present") < body.index("stop_mic_legs_or_refuse")


def test_a_real_mode_switch_failure_remains_fatal_after_adapter_deferral_sr039():
    """The absent-device exception must not turn the old half-switch alarm green."""
    text = read(WALL / "wall-audio-mode")
    assert 'if [ "$FAILED" -ne 0 ]; then' in text
    failure = text.split('if [ "$FAILED" -ne 0 ]; then', 1)[1].split("fi", 1)[0]
    assert "exit 1" in failure
    assert "audio may be wrong" in failure


def test_a_replugged_adapter_brings_the_rear_mic_leg_back_sr029():
    """The re-add delegates this policy leg to the non-sticky reassert."""
    rule = read(WALL / "90-wall-audio-adapter.rules")
    assert 'SYSTEMD_WANTS}+="wall-audio-resume.service"' in rule
    reassert = read(WALL / "wall-audio-resume.service")
    assert "apply-state" in reassert
    assert "RemainAfterExit" not in reassert.split("[Service]", 1)[1]
    unit = read(WALL / "wall-mic-rear.service")
    assert "BindsTo=dev-wall_audio_adapter.device" in unit
    conditions = [line for line in unit.splitlines()
                  if line.startswith("ExecCondition=")]
    assert any("mic-allowed" in line for line in conditions), \
        "the policy-owned start is only safe because it gates itself"
    # The Bluetooth leg is not named by udev either: ALL_LEGS owns it with the
    # rear mic, so the rule cannot go stale when policy gains another leg.
    assert "wall-bt-call.service" not in rule


def test_a_dry_run_mic_command_writes_nothing_sr029(applier, tmp_path, monkeypatch):
    """`--dry-run` dropped through the mic path and it overwrote /etc for real."""
    env = tmp_path / "audio-mic.env"
    conf = tmp_path / "audio-mic.conf"
    monkeypatch.setattr(applier, "MIC_ENV", env)
    monkeypatch.setattr(applier, "MIC_CONF", conf)
    monkeypatch.setattr(applier, "LOCK_FILE", tmp_path / "lock")
    assert applier.main(["--dry-run", "--state", str(tmp_path / "s.json"),
                         "mic", "capture_percent=42"]) == 0
    assert not env.exists(), "a dry run must not write the knobs"
    assert not conf.exists(), "or the generated ALSA file"

    # ... and without --dry-run it does.
    assert applier.main(["--state", str(tmp_path / "s.json"),
                         "mic", "capture_percent=42"]) == 0
    assert "WALL_AUDIO_MIC_CAPTURE_PERCENT=42" in env.read_text(encoding="utf-8")


# ── the desktop leg must outlast a sleeping desktop (2026-09-16, item 5) ─────
#
# MEASURED 2026-09-15: wall-spdif-in ran for hours and then could not re-open
# (`Poll FD initialization failed`). A flat 2 s retry is ten starts in twenty
# seconds, which is the unit's own start limit, so systemd gave up and the
# desktop's audio leg stayed dead for about a day until a reboot.

def test_the_desktop_leg_backs_off_instead_of_exhausting_its_start_limit_sr028():
    text = read(WALL / "wall-spdif-in.service")
    assert "RestartSteps=" in text, \
        "a flat retry against a sleeping source is what exhausted the start limit"
    assert "RestartMaxDelaySec=" in text, "an unbounded ramp would never come back"
    steps = int(text.split("RestartSteps=", 1)[1].split("\n", 1)[0])
    base = int(text.split("RestartSec=", 1)[1].split("\n", 1)[0])
    ceiling = int(text.split("RestartMaxDelaySec=", 1)[1].split("\n", 1)[0])
    burst = int(text.split("StartLimitBurst=", 1)[1].split("\n", 1)[0])
    window = int(text.split("StartLimitIntervalSec=", 1)[1].split("\n", 1)[0])
    assert base < ceiling and steps > 0

    # THE POINT OF THE RAMP IS THAT THE LIMIT STOPS BEING REACHABLE BY A SOURCE
    # THAT IS MERELY ASLEEP, so assert the arithmetic rather than the constants:
    # walk systemd's geometric schedule and count the starts inside one window.
    delay, elapsed, starts = base, 0.0, 1
    growth = (ceiling / base) ** (1.0 / steps)
    while elapsed + delay <= window:
        elapsed += delay
        starts += 1
        delay = min(ceiling, delay * growth)
    assert starts < burst, (
        f"{starts} starts fit inside the {window}s window but the limit is {burst}; "
        "a sleeping desktop would still kill this leg")


# ---------------------------------------------------------------------------
# A published object is not a call (2026-09-19)
# ---------------------------------------------------------------------------
#
# This leg's SECOND defect, uncovered the moment the first was fixed. BlueALSA
# v3 published an SCO PCM only while a call was running, so the object WAS the
# answer and this file was built on that. v4 publishes the objects for every
# supported profile the moment the device connects.
#
# Measured on the panel, with the dev PC as gateway: merely connected gives an
# ACL and no eSCO, `Running false`, and a forwarder started against it dies in
# seconds with `overrun for capture mic_selected` / `Poll FD initialization
# failed` -- so the supervisor restarts it, forever, while `TX sco` stays 0.
# With the gateway holding its hands-free microphone open, `Running` reads true
# and the SAME argv carries audio: `TX sco` 0 -> 4999.


def _tree_with(*paths):
    return "\n".join(paths) + "\n"


_CONNECTED = "/org/bluealsa/hci0/dev_AA_BB_CC_DD_EE_FF/hfphf/sink"
_OTHER = "/org/bluealsa/hci0/dev_11_22_33_44_55_66/hfphf/sink"


def _bus(tree, running, sampling=None):
    """A fake busctl: the tree, then the properties read off each object path.

    `sampling` defaults to 8000 -- CVSD, which is what the panel's own link
    negotiates. A path mapped to None answers an unparseable rate, which is
    how "running, but will not say its rate" is exercised.
    """
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if "tree" in argv:
            return _Reply(0, tree, "")
        path = argv[argv.index("org.bluealsa") + 1]
        if argv[-1] == "Running":
            return _Reply(0, "b true\n" if running.get(path) else "b false\n", "")
        if argv[-1] == "Sampling":
            rate = (sampling or {}).get(path, 8000)
            return _Reply(0, ("u %d\n" % rate) if rate else "\n", "")
        raise AssertionError("unexpected property %s" % argv[-1])

    run.calls = calls
    return run


def test_a_connected_device_that_is_not_on_a_call_starts_no_leg_sr029(btmic):
    """The exact shipped state that flapped: object present, transport not."""
    run = _bus(_tree_with(_CONNECTED), {_CONNECTED: False})
    assert btmic.read_sinks(run=run) == []


def test_an_acquired_transport_is_a_call_sr029(btmic):
    run = _bus(_tree_with(_CONNECTED), {_CONNECTED: True})
    assert btmic.read_sinks(run=run) == ["AA:BB:CC:DD:EE:FF"]


def test_only_the_device_actually_on_a_call_is_offered_sr029(btmic):
    """Two connected gateways, one on a call. Picking the other one would
    point the microphone at a device that cannot carry it."""
    run = _bus(_tree_with(_OTHER, _CONNECTED), {_CONNECTED: True, _OTHER: False})
    assert btmic.read_sinks(run=run) == ["AA:BB:CC:DD:EE:FF"]


def test_an_unreadable_running_property_is_no_call_sr029(btmic):
    """Same direction as everything else here: the failure that matters is a
    microphone that stays open, not one that does not."""
    def explode(argv, **kwargs):
        if "tree" in argv:
            return _Reply(0, _tree_with(_CONNECTED), "")
        raise OSError("dbus is unhappy")

    assert btmic.read_sinks(run=explode) == []

    def refuse(argv, **kwargs):
        if "tree" in argv:
            return _Reply(0, _tree_with(_CONNECTED), "")
        return _Reply(1, "", "no such object")

    assert btmic.read_sinks(run=refuse) == []


@pytest.mark.parametrize("text,expected", [
    ("b true\n", True), ("b true", True),
    ("b false\n", False), ("", False), (None, False),
    # Nothing clever: a property that did not answer exactly is not a call.
    ("true", False), ("b TRUE", False), ("b true extra", False),
])
def test_the_running_property_is_read_strictly_sr029(btmic, text, expected):
    assert btmic.parse_running(text) is expected


def test_the_property_is_asked_of_the_pcm_interface_sr029(btmic):
    """Pinned because a wrong interface name answers an error, which this file
    turns into 'no call' -- a silent permanent regression to the bug above."""
    run = _bus(_tree_with(_CONNECTED), {_CONNECTED: True})
    btmic.read_sinks(run=run)
    query = [argv for argv in run.calls if "get-property" in argv][0]
    assert query[:3] == [btmic.BUSCTL, "--system", "get-property"]
    assert "org.bluealsa" in query and _CONNECTED in query
    assert "org.bluealsa.PCM1" in query and "Running" in query


def test_the_shipped_rate_is_left_alone_sr029(btmic):
    """THE RATE WAS NEVER THE FAULT and this pins it so nobody 'fixes' it.

    The link negotiates CVSD at 8 kHz while the leg asks for 16 kHz, which
    looks exactly like the cause and is not: with the transport acquired,
    16000 and 8000 carried 3995 and 4000 bytes in twelve seconds. ALSA
    converts. The fault was starting the leg with no transport at all.
    """
    argv = btmic.loop_argv("AA:BB:CC:DD:EE:FF")
    assert argv[argv.index("--rate") + 1] == "16000"


# ── B3 / B4 / B5: the Headset position resolves ──────────────────────────────
# Owner ruling 2026-09-19 Q5, verbatim: "Bluetooth is automatic and has
# priority over USB, even if USB is plugged back in. When the bluetooth headset
# is not connected, always attempt to resolve to USB. The headset icon would be
# red if both the USB and bluetooth are not connected."


def _headset_state(policy, output="headset", usb=False, bluetooth=False):
    state = policy.default_state()
    state["output"] = output
    state["input_muted"] = False
    state["headset_present"] = usb
    state["bt_headset_present"] = bluetooth
    return state


def test_bluetooth_outranks_usb_even_when_both_are_there_b4_sr028(policy):
    """The Owner's priority, and the clause that surprises people: BOTH."""
    assert policy.headset_via(_headset_state(policy, usb=True, bluetooth=True)) == "bluetooth"
    assert policy.headset_via(_headset_state(policy, usb=True)) == "usb"
    assert policy.headset_via(_headset_state(policy, bluetooth=True)) == "bluetooth"
    assert policy.headset_via(_headset_state(policy)) is None


def test_headset_with_neither_is_the_red_icon_and_no_mic_b4_sr028(policy):
    """Ruling 7 as amended: silence on every output, and NOTHING tunnelled.

    The reason token is deliberately the one that already shipped, so the
    chrome's red icon needs no second word for a second kind of absence.
    """
    state = _headset_state(policy)
    assert policy.audible(state) is False
    assert policy.unavailable_reason(state) == "headset_absent"
    assert policy.mic_live(state) is False


def test_exactly_one_headset_leg_runs_and_the_other_is_named_false_b4(policy):
    """BOTH legs appear in every plan. Naming only the winner would leave the
    loser's last value in place -- the applier stops what the plan says is
    False -- so moving USB -> Bluetooth would play the room into two headsets.
    """
    bluetooth = policy.plan(_headset_state(policy, usb=True, bluetooth=True))["legs"]
    assert bluetooth["wall-bus-bt-headset.service"] is True
    assert bluetooth["wall-bus-headset.service"] is False
    usb = policy.plan(_headset_state(policy, usb=True))["legs"]
    assert usb["wall-bus-headset.service"] is True
    assert usb["wall-bus-bt-headset.service"] is False
    neither = policy.plan(_headset_state(policy))["legs"]
    assert neither["wall-bus-headset.service"] is False
    assert neither["wall-bus-bt-headset.service"] is False


def test_the_usb_card_is_muted_while_headset_resolves_to_bluetooth_b4(policy):
    """A card left unmuted with no leg feeding it passes whatever alsactl last
    restored into a headset hanging on the desk."""
    assert policy.plan(_headset_state(policy, usb=True))["headset_muted"] is False
    assert policy.plan(
        _headset_state(policy, usb=True, bluetooth=True))["headset_muted"] is True


def test_the_microphone_follows_the_same_resolution_as_the_output_b3(policy):
    """One resolution for both directions. Two would put the room's music in
    one headset and somebody's voice in the other."""
    assert policy.mic_source(_headset_state(policy, usb=True)) == "mic_headset"
    assert policy.mic_source(
        _headset_state(policy, usb=True, bluetooth=True)) == "mic_bt"
    assert policy.mic_source(_headset_state(policy, bluetooth=True)) == "mic_bt"
    assert "mic_bt" in policy.MIC_SOURCES


def test_the_resolution_is_published_only_in_the_headset_position_b4(policy):
    """`headset_via` in the plan is the resolution OF a position, not a
    standing fact about the hardware -- otherwise the chrome would put a
    Bluetooth mark on a Headset segment nobody is pointing at."""
    speaker = policy.plan(_headset_state(policy, output="speaker", bluetooth=True))
    assert speaker["headset_via"] is None
    assert speaker["bt_headset_present"] is True
    headset = policy.plan(_headset_state(policy, bluetooth=True))
    assert headset["headset_via"] == "bluetooth"


def test_the_two_presences_have_two_latches_b5_sr028(policy):
    """A Bluetooth headset connecting must flip Speaker -> Headset even if a
    USB plug already spent its own latch this boot. One shared latch would
    make the second arrival of the day silent."""
    state = policy.default_state()
    state["input_muted"] = False
    state, _ = policy.apply_event(state, {"kind": "headset", "present": True,
                                          "boot": False, "via": "usb"})
    assert state["output"] == "headset"
    state, _ = policy.apply_event(state, {"kind": "set_output", "output": "speaker"})
    state, _ = policy.apply_event(state, {"kind": "headset", "present": True,
                                          "boot": False, "via": "bluetooth"})
    assert state["output"] == "headset", "the Bluetooth latch was still armed"


def test_a_republished_bluetooth_presence_is_not_an_arrival_b5(policy):
    """WHAT MAKES A TEN-SECOND OBSERVER SAFE. It reports presence, not arrival
    -- it cannot tell them apart -- so every report after the first lands on
    the already-present branch and moves nothing."""
    state = policy.default_state()
    state["input_muted"] = False
    connect = {"kind": "headset", "present": True, "boot": False, "via": "bluetooth"}
    state, _ = policy.apply_event(state, connect)
    assert state["output"] == "headset"
    state, _ = policy.apply_event(state, {"kind": "set_output", "output": "speaker"})
    state, lines = policy.apply_event(state, connect)
    assert state["output"] == "speaker"
    assert any("already present" in line for line in lines)


def test_a_bluetooth_headset_at_boot_records_and_does_not_move_the_switch_b5(policy):
    """Ruling G: the position the Owner left the panel in wins over a presence
    nobody can date."""
    state = policy.default_state()
    state["input_muted"] = False
    state, lines = policy.apply_event(state, {"kind": "headset", "present": True,
                                              "boot": True, "via": "bluetooth"})
    assert state["output"] == "speaker"
    assert state["bt_headset_present"] is True
    assert state["bt_headset_autoswitch_armed"] is False
    assert any("bluetooth headset present at boot" in line for line in lines)


def test_losing_bluetooth_falls_back_to_usb_and_says_so_b5(policy):
    """Owner ruling Q5's second clause. The journal line matters: before B4 a
    headset going away in the Headset position always meant silence, and a log
    that still said so would send the next person hunting a fault."""
    state = _headset_state(policy, usb=True, bluetooth=True)
    state, lines = policy.apply_event(state, {"kind": "headset", "present": False,
                                              "boot": False, "via": "bluetooth"})
    assert policy.headset_via(state) == "usb"
    assert policy.audible(state) is True
    assert any("resolved to usb" in line for line in lines)
    state, lines = policy.apply_event(state, {"kind": "headset", "present": False,
                                              "boot": False, "via": "usb"})
    assert policy.headset_via(state) is None
    assert any("every output silent" in line for line in lines)


def test_a_usb_plug_while_bluetooth_is_connected_changes_nothing_audible_b5(policy):
    """Owner ruling Q5: Bluetooth keeps priority "even if USB is plugged back
    in". The plug is still recorded and may still flip Speaker -> Headset --
    "either USB or Bluetooth connecting would flip to headset mode" -- but
    what Headset RESOLVES to does not move."""
    state = _headset_state(policy, bluetooth=True)
    before = policy.plan(state)
    state, _ = policy.apply_event(state, {"kind": "headset", "present": True,
                                          "boot": False, "via": "usb"})
    after = policy.plan(state)
    assert state["headset_present"] is True
    assert after["legs"] == before["legs"]
    assert after["mic_source"] == before["mic_source"] == "mic_bt"


def test_an_unknown_via_is_refused_rather_than_guessed_b5(policy):
    with pytest.raises(policy.StateError):
        policy.apply_event(policy.default_state(),
                           {"kind": "headset", "present": True, "via": "wifi"})


def test_via_defaults_to_usb_so_every_existing_caller_still_means_the_adapter(policy):
    """The udev unit, the coldplug report and a bare CLI `headset add` all
    predate B5 and all mean the cable. A default that retargeted them at the
    radio would be the worst kind of upgrade."""
    state = policy.default_state()
    state, _ = policy.apply_event(state, {"kind": "headset", "present": True,
                                          "boot": True})
    assert state["headset_present"] is True
    assert state["bt_headset_present"] is False


def test_a_state_file_written_before_b4_is_not_damaged_by_the_new_fields(policy):
    """An ABSENT key is not a repair. If it were, the first apply after the
    upgrade would come back with the microphone muted for no reason anybody
    could see -- the repair-mutes rule firing on an upgrade."""
    state = policy.normalize({"output": "speaker", "input_muted": False,
                              "headset_present": True,
                              "headset_autoswitch_armed": False})
    assert state["input_muted"] is False, "an upgrade must not mute the mic"
    assert state["bt_headset_present"] is False
    # A key that is PRESENT and the wrong type still is a repair.
    damaged = policy.normalize({"output": "speaker", "input_muted": False,
                                "bt_headset_present": "yes"})
    assert damaged["input_muted"] is True


def test_the_bluetooth_presence_is_in_the_revision_fingerprint_b4(policy):
    """A rocker gesture that captured a baseline over USB and applied after a
    Bluetooth headset connected is aimed at a different card at a different
    level, and every other visible value agrees."""
    usb = _headset_state(policy, usb=True)
    both = _headset_state(policy, usb=True, bluetooth=True)
    assert policy._policy_fingerprint(usb) != policy._policy_fingerprint(both)


def test_the_bt_headset_leg_carries_the_shared_softvol_and_its_conditions_b4():
    unit = read(WALL / "wall-bus-bt-headset.service")
    assert "--pdevice bt_headset_out" in unit, "the rocker must reach this leg"
    assert "WALL_AUDIO_HEADSET_BT_DEV" in unit
    # The bridge takes A2DP down; this is what stops an apply mid-call putting
    # it back under a live SCO link.
    assert "/run/wall-panel/call-bridge" in unit
    assert "EnvironmentFile=-/run/wall-panel/audio-headset.env" in unit


def test_mic_bt_is_a_loopback_and_never_a_bluealsa_capture_b3():
    """An SCO capture PCM cannot be wrapped in `plug` (`Poll FD initialization
    failed`, measured 2026-09-19) and is named after the headset's address, so
    nothing downstream could open it by name. The supervisor owns the radio end
    and everything else opens one fixed name."""
    conf = read(BUS_CONF)
    block = conf.split("pcm.mic_bt_raw {", 1)[1].split("\npcm.", 1)[0]
    assert "card_loop_btmic_cap" in block and "bluealsa" not in block
    writer = conf.split("pcm.btmic_in {", 1)[1].split("\npcm.", 1)[0]
    assert "card_loop_btmic_play" in writer


def test_the_bt_mic_loopback_has_a_substream_to_live_on_b3():
    """Subdevices 0, 1 and 2 are the merged bus, the amplifier tap and the
    canceller. The modprobe line has to actually offer a fourth."""
    options = read(WALL / "wall-aloop.conf")
    assert "pcm_substreams=4" in options
    cards = read(WALL / "audio-cards.conf.example")
    assert "subdevice 3" in cards and "card_loop_btmic_play" in cards
    firstboot = read(WALL / "wall-firstboot.sh")
    assert "card_loop_btmic_play" in firstboot and "card_loop_btmic_cap" in firstboot


# ── B7: the bridge ───────────────────────────────────────────────────────────

_AG = "/org/bluealsa/hci0/dev_99_88_77_66_55_44/hfpag/sink"


def test_the_ag_objects_are_matched_and_the_hf_ones_are_not_b7(btmic):
    """Two roles, two regexes. A caller that mixed them would bridge a call
    into the gateway it came from."""
    tree = _tree_with(_CONNECTED, _AG)
    assert btmic.ag_object_paths(tree) == [(_AG, "99:88:77:66:55:44")]
    assert btmic.parse_sco_sinks(tree) == ["AA:BB:CC:DD:EE:FF"]


def test_the_ag_link_rate_does_not_wait_for_running_b7(btmic):
    """On the AG side the panel is the gateway: the link comes up because this
    process opens the PCM, so waiting for Running would be waiting for
    something only this process can cause."""
    run = _bus(_tree_with(_AG), {_AG: False}, sampling={_AG: 16000})
    assert btmic.ag_link_rate("99:88:77:66:55:44", run=run) == 16000
    assert btmic.ag_link_rate("AA:BB:CC:DD:EE:FF", run=run) is None


def test_the_headset_resolution_is_read_and_never_re_derived_b7(btmic, tmp_path):
    env = tmp_path / "audio-headset.env"
    env.write_text("WALL_AUDIO_HEADSET_BT_DEV=99:88:77:66:55:44\n"
                   "WALL_AUDIO_HEADSET_VIA=bluetooth\n", encoding="utf-8")
    assert btmic.headset_resolution(env) == ("bluetooth", "99:88:77:66:55:44")
    env.write_text("WALL_AUDIO_HEADSET_VIA=usb\n", encoding="utf-8")
    assert btmic.headset_resolution(env) == ("usb", None)
    # Resolved to Bluetooth with no address is a contradiction the applier
    # cannot write; treat it as nothing rather than guess.
    env.write_text("WALL_AUDIO_HEADSET_VIA=bluetooth\n", encoding="utf-8")
    assert btmic.headset_resolution(env) == (None, None)
    assert btmic.headset_resolution(tmp_path / "gone.env") == (None, None)


def test_the_bridge_legs_point_the_right_way_b7(btmic):
    """Leg 3 carries the BUS to the headset; leg 4 carries the headset's
    microphone into the loopback. Swapped, the Owner would hear themselves."""
    out = btmic.headset_voice_argv("99:88:77:66:55:44")
    assert out[out.index("--cdevice") + 1] == "bus_monitor"
    assert out[out.index("--pdevice") + 1] == "bluealsa:DEV=99:88:77:66:55:44,PROFILE=sco"
    back = btmic.headset_mic_argv("99:88:77:66:55:44", 16000)
    assert back[back.index("--cdevice") + 1] == "bluealsa:DEV=99:88:77:66:55:44,PROFILE=sco"
    assert back[back.index("--pdevice") + 1] == "btmic_in"
    # The capture side is opened at the NEGOTIATED rate: `plug` over a capture
    # fails, so nothing can convert for it.
    assert back[back.index("--rate") + 1] == "16000"


def test_there_is_no_silence_pump_and_the_reason_is_recorded_b3(btmic):
    """IT EXISTED FOR AN AFTERNOON, on the belief that a loopback capture with
    no writer blocks rather than returning silence. Measured on the panel
    2026-09-19 and it does not: ten seconds of `mic_bt` with nothing writing
    delivered exact zeros, an alsaloop in the real leg's shape ran twelve
    seconds with no error, and a reader held across a writer arriving and then
    leaving -- a call starting and ending -- survived both transitions.

    This test exists so the component cannot come back without the comment
    that says what to measure first. A component whose stated reason is false
    is worse than no component, and this one also needed the supervisor to
    sequence two writers onto one loopback substream.
    """
    assert not hasattr(btmic, "silence_argv")
    source = read(BT_MIC)
    assert "THERE IS NO SILENCE PUMP" in source
    assert "free-runs on its own timer" in source


def test_the_call_document_names_the_headset_only_while_bridging_b7(btmic):
    bridged = btmic.call_document("bridge", "desktop-office", None, "mic_bt", 3,
                                  headset_alias="picun")
    assert bridged["headset"] == "picun" and bridged["state"] == "bridge"
    plain = btmic.call_document("call", "desktop-office", None, "mic_selected", 3,
                                headset_alias="picun")
    assert plain["headset"] is None, "a headset with no bridge is not in the call"


def test_the_mic_source_reaches_the_child_and_a_change_restarts_it_b3(btmic):
    """ALSA resolves `@func getenv` in the process that OPENS the PCM. The
    applier restarts the MIC legs on a source change and only `start`s this
    unit, so a supervisor that trusted its start-time environment would leave
    the gateway listening to yesterday's microphone."""
    started = []

    class _Child:
        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

    def popen(argv, env=None):
        started.append((argv, (env or {}).get("WALL_AUDIO_MIC_SOURCE")))
        return _Child()

    leg = btmic.Leg("mic", btmic.loop_argv, popen=popen)
    leg.ensure("AA:BB:CC:DD:EE:FF", mic_source="mic_headset")
    leg.ensure("AA:BB:CC:DD:EE:FF", mic_source="mic_headset")
    assert len(started) == 1, "an unchanged source must not restart the leg"
    leg.ensure("AA:BB:CC:DD:EE:FF", mic_source="mic_bt")
    assert len(started) == 2 and started[-1][1] == "mic_bt"


# ── what the first review round found, pinned ────────────────────────────────


def test_the_bridge_headset_mic_obeys_the_mute_terra_1(btmic, tmp_path, monkeypatch):
    """FINDING 1. The bridge opens a SECOND microphone -- the headset's SCO
    capture, into `btmic_in` -- and it shipped for a moment outside the mute
    gate, on the reasoning that the gateway-bound leg is what SENDS. A
    microphone this panel has opened against a mute is the failure nobody in
    the room can see whatever happens to the samples, and `wall-mic-rear`
    reads the same loopback.

    Asserted against the SOURCE rather than by driving `main`, which is an
    unbounded poll loop: the property is that no `headset_mic_leg.ensure` is
    reachable without `mic_allowed()` having answered true first.
    """
    source = read(BT_MIC)
    bridge = source.split("# ── BRIDGE", 1)[1].split("# ── ORDINARY CALL", 1)[0]
    gate = bridge.index("if mic_allowed():")
    assert bridge.index("headset_mic_leg.ensure(") > gate, \
        "the headset microphone is opened before the mute is consulted"
    # And the per-tick check, which is the tighter of the two gates: an
    # operator restart cannot outrun it.
    tick = source.split("while waited < interval", 1)[1]
    assert "headset_mic_leg.stop()" in tick
    assert "headset_mic_leg.running()" in tick


def test_the_bluetooth_leg_is_gated_on_the_resolution_not_the_address_terra_2():
    """FINDING 2. An address is published for as long as a headset is
    CONNECTED, whatever position the switch is in -- so a unit gated on the
    address alone plays the room into the headset from Speaker. The bridge
    did it by its own hand: it `systemctl start`s this unit when a call ends,
    and "the call ended" says nothing about where the switch is."""
    unit = read(WALL / "wall-bus-bt-headset.service")
    assert '[ "$WALL_AUDIO_HEADSET_VIA" = bluetooth ]' in unit


def test_the_resolution_is_only_bluetooth_in_the_headset_position(policy):
    """The other half of finding 2: the value the unit gates on must actually
    be null anywhere but Headset, or the condition above proves nothing."""
    for output in ("speaker", "mute"):
        plan = policy.plan(_headset_state(policy, output=output, bluetooth=True))
        assert plan["headset_via"] is None, output


def test_a_call_that_merely_continues_stays_fresh_terra_3(btmic):
    """FINDING 3. The supervisor publishes only on a CHANGE and the broker
    rejects the document once its mtime passes the staleness bound -- so a
    call doing what calls mostly do, continuing, read as `idle` inside half a
    minute with both legs still running. The heartbeat is a timestamp and not
    a rewrite, so the revision still counts events and the broker's readers
    see no churn."""
    source = read(BT_MIC)
    assert "def touch_call_state(" in source
    unchanged = source.split("if published[\"document\"] is not None and _same_fact", 1)[1]
    assert "touch_call_state()" in unchanged.split("return", 1)[0]
    assert 'if state != "idle"' in unchanged.split("return", 1)[0]


def test_the_broker_ages_the_call_document_off_its_mtime(tmp_path):
    """The other side of finding 3's contract: the broker measures the FILE,
    not a field, so the heartbeat above is what keeps a long call visible."""
    routed = import_panel_audio("routed_backend")
    call = tmp_path / "call-state.json"
    call.write_text(json.dumps({"state": "call", "gateway": "desktop-office",
                                "headset": None, "since": "2026-09-19T20:30:07Z"}),
                    encoding="utf-8")
    fresh = routed.RoutedDeviceBackend(None, call_path=call, now=lambda: call.stat().st_mtime)
    assert fresh._call()["state"] == "call"
    stale = routed.RoutedDeviceBackend(
        None, call_path=call,
        now=lambda: call.stat().st_mtime + routed.MAX_DOCUMENT_AGE_SECONDS + 1)
    assert stale._call()["state"] == "idle"


def test_the_broker_refuses_an_address_shaped_alias_in_the_call_block(tmp_path):
    """LLR-979 at the boundary. The supervisor is a root process on the other
    side of IF-015; its good intentions are not the guarantee."""
    routed = import_panel_audio("routed_backend")
    call = tmp_path / "call-state.json"
    call.write_text(json.dumps({"state": "bridge", "gateway": "AA:BB:CC:DD:EE:FF",
                                "headset": "picun", "since": None}), encoding="utf-8")
    backend = routed.RoutedDeviceBackend(None, call_path=call,
                                         now=lambda: call.stat().st_mtime)
    block = backend._call()
    assert block["gateway"] is None, "an address must not reach the glass"
    assert block["headset"] == "picun" and block["state"] == "bridge"


def test_a_missing_call_document_is_idle_and_never_an_error(tmp_path):
    routed = import_panel_audio("routed_backend")
    backend = routed.RoutedDeviceBackend(None, call_path=tmp_path / "nothing.json")
    assert backend._call() == {"state": "idle", "gateway": None,
                               "headset": None, "since": None}


# ── the Panel position: `builtin`, the panel's own speaker (SR-135, SR-136) ──
#
# Owner, 2026-10-31: a fourth switch position that plays the merged bus out of
# the panel's PCH speaker instead of the USB adapter. Read in this order: the
# policy (what the position means), the applier (what it does to the hardware),
# the ALSA graph and the unit (how the audio gets there), then the places that
# keep their own copy of the vocabulary.

BUILTIN_UNIT = "wall-bus-builtin.service"


def _on(policy, output, **fields):
    state = policy.default_state()
    state["output"] = output
    state.update(fields)
    return state


def test_builtin_is_a_levelled_output_with_its_own_default_level_llr1396(policy):
    assert policy.OUTPUTS[-1] == "builtin", "appended, so no position moves on the glass"
    assert "builtin" in policy.LEVELLED_OUTPUTS
    assert policy.default_state()["volume"] == {"headset": 60, "speaker": 60, "builtin": 60}
    # The name is not `panel`: that is already a value of the legacy audio MODE.
    assert "panel" not in policy.OUTPUTS


def test_a_state_file_from_before_the_panel_position_is_not_damaged_llr1396(policy):
    """No `builtin` volume key is an older-but-honest file, not a repair.

    Treating it as damage would mute the microphone on every panel the first time
    the new applier read its old state file -- the one failure nobody can hear.
    """
    old = {"output": "speaker", "input_muted": False,
           "volume": {"headset": 40, "speaker": 70}, "headset_present": False,
           "headset_autoswitch_armed": True}
    state = policy.normalize(old)
    assert state["input_muted"] is False, "an absent builtin level is not damage"
    assert state["volume"] == {"headset": 40, "speaker": 70, "builtin": 60}


def test_a_bad_builtin_level_is_still_a_repair_llr1396(policy):
    state = policy.normalize({"output": "builtin", "input_muted": False,
                              "volume": {"headset": 40, "speaker": 70, "builtin": 101}})
    assert state["volume"]["builtin"] == 100
    assert state["input_muted"] is True, "a clamp is a repair, so the mic comes back muted"
    assert policy.normalize({"output": "builtin", "input_muted": False,
                             "volume": {"builtin": "loud"}})["input_muted"] is True


def test_builtin_survives_a_round_trip_and_remembers_its_own_level_llr1396(policy):
    state = policy.default_state()
    state, _ = policy.apply_event(state, {"kind": "set_output", "output": "builtin"})
    state, _ = policy.apply_event(state, {"kind": "set_volume", "level": 35})
    assert policy.volume_of(state) == 35
    assert policy.volume_of(state, "speaker") == 60, "the other positions' memory is untouched"
    reloaded = policy.normalize(json.loads(json.dumps(state)))
    assert reloaded["output"] == "builtin" and policy.volume_of(reloaded) == 35
    state, _ = policy.apply_event(state, {"kind": "set_output", "output": "speaker"})
    state, _ = policy.apply_event(state, {"kind": "set_output", "output": "builtin"})
    assert policy.volume_of(state) == 35, "switching back restores the Panel level"
    state, _ = policy.apply_event(state, {"kind": "nudge_volume", "louder": True})
    assert policy.volume_of(state) == 40 and policy.volume_of(state, "speaker") == 60


def test_the_plan_runs_exactly_the_builtin_leg_in_the_panel_position_llr1397(policy):
    assert policy.BUILTIN_LEGS == (BUILTIN_UNIT,)
    assert BUILTIN_UNIT in policy.ALL_LEGS
    plans = {output: policy.plan(_on(policy, output)) for output in policy.OUTPUTS}
    for output, plan in plans.items():
        assert BUILTIN_UNIT in plan["legs"], "named every time, or a stale True survives"
        assert plan["legs"][BUILTIN_UNIT] is (output == "builtin"), output
    panel = plans["builtin"]
    # And in the Panel position NOTHING ELSE plays the bus.
    assert panel["legs"]["wall-bus-speaker.service"] is False
    assert panel["legs"]["wall-speaker-out.service"] is False
    assert panel["legs"]["wall-bus-headset.service"] is False
    assert panel["legs"]["wall-bus-bt-headset.service"] is False
    assert panel["volume"] == 60 and panel["reason"] is None


def test_the_panel_position_is_audible_and_its_hardware_state_follows_llr1398(policy):
    assert policy.audible(_on(policy, "builtin")) is True
    for output in policy.OUTPUTS:
        plan = policy.plan(_on(policy, output))
        assert plan["builtin_speaker_on"] is (output == "builtin"), output
    # The USB adapter is fed nothing here, so it is muted unless a mic leg needs
    # its rear pair; the headset card is muted.
    quiet = policy.plan(_on(policy, "builtin", input_muted=True))
    assert quiet["adapter_muted"] is True and quiet["headset_muted"] is True
    live = policy.plan(_on(policy, "builtin", input_muted=False))
    assert live["mic_live"] is True and live["adapter_muted"] is False
    # AEC is inserted only in Speaker: its reference (speaker_tap) is silent here.
    assert policy.plan(_on(policy, "builtin", input_muted=False), aec_available=True)[
        "mic_source"] == policy.MIC_SOURCE_PANEL
    assert policy.plan(_on(policy, "speaker", input_muted=False), aec_available=True)[
        "mic_source"] == policy.MIC_SOURCE_CLEAN


def test_a_headset_arriving_does_not_take_the_panel_position_llr1399(policy):
    state = policy.default_state()
    state, _ = policy.apply_event(state, {"kind": "set_output", "output": "builtin"})
    state, lines = policy.apply_event(state, {"kind": "headset", "present": True})
    assert state["output"] == "builtin", "the one-shot is speaker -> headset only"
    assert any("no auto-switch" in line for line in lines)


def test_the_guarded_volume_target_accepts_the_panel_position_llr1396(policy):
    state = policy.default_state()
    state, _ = policy.apply_event(state, {"kind": "set_output", "output": "builtin"})
    state, _ = policy.apply_event(state, {
        "kind": "set_volume_guarded", "target": 45, "expect_output": "builtin",
        "expect_level": 60, "expect_revision": state["state_revision"]})
    assert policy.volume_of(state) == 45


def _commands(recorder):
    return [" ".join(argv) for argv in recorder.commands]


def test_the_applier_drives_the_pch_speaker_for_the_panel_position_llr1400(applier, policy):
    state, _ = policy.apply_event(policy.default_state(),
                                  {"kind": "set_output", "output": "builtin"})
    recorder = applier.Applier(dry_run=True)
    applier.apply_plan(state, recorder)
    commands = _commands(recorder)
    assert "/usr/bin/amixer -c PCH -q sset Speaker 100% unmute" in commands
    assert "/usr/bin/amixer -c PCH -q sset Speaker mute" not in commands
    assert "/usr/bin/systemctl start " + BUILTIN_UNIT in commands
    for unit in ("wall-bus-speaker.service", "wall-speaker-out.service",
                 "wall-bus-headset.service", "wall-bus-bt-headset.service"):
        assert "/usr/bin/systemctl stop " + unit in commands, unit
        assert "/usr/bin/systemctl start " + unit not in commands, unit
    # The leg's softvol is declared by the PCM the leg opens, then the level
    # lands LAST, exactly as in every other position.
    assert any("-D builtin_out" in c for c in commands)
    assert commands[-1] == "/usr/bin/amixer -c Loopback -q sset Bus 60%"
    # The hardware control is raised BEFORE the leg starts (nothing is audible
    # until the leg feeds it), and every stop precedes it.
    on = commands.index("/usr/bin/amixer -c PCH -q sset Speaker 100% unmute")
    assert on < commands.index("/usr/bin/systemctl start " + BUILTIN_UNIT)
    assert max(i for i, c in enumerate(commands) if c.startswith("/usr/bin/systemctl stop")) < on


@pytest.mark.parametrize("output", ["mute", "headset", "speaker"])
def test_every_other_position_puts_the_pch_speaker_back_to_mute_llr1400(applier, policy, output):
    state = policy.default_state()
    state["output"] = output
    state["headset_present"] = True
    recorder = applier.Applier(dry_run=True)
    applier.apply_plan(state, recorder)
    commands = _commands(recorder)
    assert "/usr/bin/amixer -c PCH -q sset Speaker mute" in commands
    assert not any(c.startswith("/usr/bin/amixer -c PCH -q sset Speaker") and "unmute" in c
                   for c in commands)
    # Muted, and the LEVEL is left alone: no percentage is written to it.
    assert not any(c.startswith("/usr/bin/amixer -c PCH -q sset Speaker") and "%" in c
                   for c in commands)
    assert "/usr/bin/systemctl stop " + BUILTIN_UNIT in commands
    assert "/usr/bin/systemctl start " + BUILTIN_UNIT not in commands


def test_leaving_the_panel_position_mutes_the_pch_speaker_after_the_leg_stops_llr1400(applier, policy):
    state, _ = policy.apply_event(policy.default_state(),
                                  {"kind": "set_output", "output": "mute"})
    recorder = applier.Applier(dry_run=True)
    applier.apply_plan(state, recorder)
    commands = _commands(recorder)
    assert commands.index("/usr/bin/systemctl stop " + BUILTIN_UNIT) \
        < commands.index("/usr/bin/amixer -c PCH -q sset Speaker mute")


def test_the_applier_names_the_pcm_that_declares_the_panel_level_llr1401(applier, policy):
    assert applier.BUS_CONTROL_PCM["builtin"] == "builtin_out"
    state = policy.default_state()
    state["output"] = "builtin"
    assert applier.bus_control_pcm(state) == "builtin_out"
    # Headset's Bluetooth resolution must not leak into the Panel position.
    state["bt_headset_present"] = True
    assert applier.bus_control_pcm(state) == "builtin_out"


def test_the_applier_cli_accepts_the_panel_position_llr1400(tmp_path):
    done = run_applier(tmp_path, "set", "builtin")
    assert done.returncode == 0, done.stderr
    assert json.loads((tmp_path / "audio-state.json").read_text(encoding="utf-8"))["output"] == "builtin"
    assert run_applier(tmp_path, "set", "panel").returncode == 2, \
        "`panel` is a legacy audio MODE, never an output"


def test_the_graph_has_one_dmix_on_the_builtin_card_and_two_users_llr1402():
    conf = read(BUS_CONF)
    mix = conf.split("pcm.builtin_mix {", 1)[1].split("\npcm.", 1)[0]
    assert "type dmix" in mix and 'pcm "card_builtin"' in mix
    assert "rate 48000" in mix and "channels 2" in mix and "format S16_LE" in mix
    # Every other consumer reaches the card ONLY through the dmix.
    for name in ("builtin_out", "builtin_chime"):
        block = conf.split("pcm.%s {" % name, 1)[1].split("\npcm.", 1)[0]
        assert '"builtin_mix"' in block, name
        assert "card_builtin" not in block, name
    out = conf.split("pcm.builtin_out {", 1)[1].split("\npcm.", 1)[0]
    assert "type softvol" in out
    assert 'name "Bus Playback Volume"' in out and 'card "Loopback"' in out
    # Mono in, 0.075 on BOTH channels: 10^(-22.5/20), the chime's calibration.
    chime = conf.split("pcm.builtin_chime {", 1)[1].split("\npcm.", 1)[0]
    assert "type plug" in chime
    assert "ttable.0.0 0.075" in chime and "ttable.0.1 0.075" in chime
    assert abs(10 ** (-22.5 / 20) - 0.075) < 5e-4


def test_the_builtin_ipc_key_is_unique_across_every_asound_file_llr1402():
    import re
    keys = {}
    for path in sorted(WALL.glob("asound*.conf")):
        for key in re.findall(r"^\s*ipc_key\s+(\d+)", read(path), re.M):
            keys.setdefault(key, []).append(path.name)
    assert keys["7716"] == ["asound-bus-mode.conf"], keys
    assert all(len(files) == 1 for files in keys.values()), keys


def test_the_builtin_unit_is_the_headset_unit_without_its_adapter_llr1403():
    unit = read(WALL / BUILTIN_UNIT)
    code = "\n".join(line for line in unit.splitlines() if not line.lstrip().startswith("#"))
    assert "--cdevice bus_monitor" in unit and "--pdevice builtin_out" in unit
    assert "wall-alsaloop-guard.py" in unit, "a bare alsaloop never exits when it wedges"
    assert 'ExecCondition=/bin/sh -c \'[ "$(cat /etc/wall-panel/audio-mode 2>/dev/null || echo trigger)" = bus ]\'' in unit
    # NO adapter to bind to: the built-in card is always present.
    assert "BindsTo" not in code and "dev-wall_headset_adapter" not in code
    assert "--tlatency 30000" in unit
    # Same scheduling and sandbox as the sibling leg.
    sibling = read(WALL / "wall-bus-headset.service")
    for directive in ("Restart=always", "RestartSec=2", "Nice=-5", "CPUSchedulingPolicy=rr",
                      "CPUSchedulingPriority=15", "LimitRTPRIO=15", "NoNewPrivileges=true",
                      "SupplementaryGroups=audio", "StartLimitBurst=10"):
        assert directive in unit and directive in sibling, directive
    assert "[Install]" not in unit, "a leg is never enabled: the applier starts it"


def test_the_builtin_unit_is_installed_and_swept_wherever_the_headset_leg_is_llr1404():
    firstboot = read(WALL / "wall-firstboot.sh")
    install = [ln for ln in firstboot.splitlines()
               if "wall-bus-headset.service" in ln and "for _u in" in ln]
    assert install and BUILTIN_UNIT in install[0], \
        "the paired release delivers only what firstboot installs"
    mode = read(WALL / "wall-audio-mode")
    for line in (ln for ln in mode.splitlines() if "wall-bus-headset" in ln):
        assert "wall-bus-builtin" in line, line
    assert mode.count("wall-bus-builtin") == 3


def test_the_other_copies_of_the_vocabulary_agree_llr1405_llr1406_llr1407():
    routing = import_panel_audio("routing")
    backend = import_panel_audio("switch_backend")
    assert routing.SWITCH_OUTPUTS[-1] == "builtin" and "builtin" in routing.LEVELLED_OUTPUTS
    assert backend.OUTPUTS[-1] == "builtin" and "builtin" in backend.LEVELLED_OUTPUTS
    assert backend.DEFAULT_VOLUME["builtin"] == 60
    request = load(WALL / "panel-volume-request.py", "volume_request_builtin")
    visualizer = load(WALL / "panel-bus-visualizer.py", "bus_visualizer_builtin")
    assert b"builtin" in request.GUARDED_OUTPUTS
    assert "builtin" in visualizer.AUDIBLE_OUTPUTS
    # The longest guarded request still fits MAX_REQUEST: `builtin` is 7 bytes,
    # exactly as long as `trigger` and `speaker`, so the bound did not move.
    guarded = b"set:100:trigger:builtin:100:9007199254740991\n"
    assert len(guarded) <= request.MAX_REQUEST


# -- the adapter gate and the built-in speaker's history (review 2026-10-31) ----

def _quiet_capture(argv, timeout=15):
    """What systemctl and amixer would answer on a healthy panel.

    The applier's reads (`systemctl show`, `amixer sget`) must never reach the
    host: on Windows there is no systemctl at all (WinError 2), and on a dev box
    under WSL there is a real one that knows nothing about these units.
    """
    if argv[0].endswith("systemctl"):
        return "inactive\n"
    if argv[0].endswith("amixer") and "sget" in argv:
        return "  Front Left: Playback 87 [100%] [0.00dB] [on]\n"
    return None


def _applied(applier, output):
    applier.APPLIED_OUTPUT_ENV.write_text(
        "%s=%s\n" % (applier.APPLIED_OUTPUT_VAR, output), encoding="utf-8")


def _apply_state_without_adapter(applier, policy, tmp_path, monkeypatch, output, previous):
    state = policy.default_state()
    state["output"] = output
    state["input_muted"] = True if output == "mute" else False
    state_file = tmp_path / "audio-state.json"
    state_file.write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setattr(applier, "BOOT_STAMP", tmp_path / "stamp.json")
    monkeypatch.setattr(applier, "headset_card", lambda *a, **k: None)
    monkeypatch.setattr(applier, "adapter_present", lambda *a, **k: False)
    monkeypatch.setattr(applier, "current_mode", lambda: "bus")
    if previous:
        _applied(applier, previous)
    recorder = applier.Applier(dry_run=True)
    recorder.capture = _quiet_capture
    monkeypatch.setattr(applier, "Applier", lambda **_kw: recorder)
    code = applier.main(["--state", str(state_file), "--dry-run", "apply-state"])
    return code, _commands(recorder)


def test_panel_can_be_selected_with_the_usb_adapter_absent_llr1409(
        applier, policy, tmp_path, monkeypatch, capfd):
    """Exactly when the Owner would pick Panel: the adapter is dead."""
    code, commands = _apply_state_without_adapter(
        applier, policy, tmp_path, monkeypatch, "builtin", "speaker")
    assert code == 0
    # Applied through the NORMAL path, not the deferral (which would also start
    # the leg but report the apply as refused/unavailable to the rocker).
    journal = capfd.readouterr().err
    assert "does not need it" in journal and "deferring apply" not in journal
    assert "/usr/bin/systemctl start " + BUILTIN_UNIT in commands
    assert "/usr/bin/amixer -c PCH -q sset Speaker 100% unmute" in commands
    # Nothing that needs the absent adapter is started or touched.
    assert not any("ICUSBAUDIO7D" in c for c in commands)
    assert not any(c.startswith("/usr/bin/systemctl start") and BUILTIN_UNIT not in c
                   and "wall-bt-call" not in c and "wall-mic-rear" not in c for c in commands)
    assert "/usr/bin/systemctl start wall-mic-rear.service" not in commands


def test_mute_still_silences_panel_when_the_adapter_drops_llr1409(
        applier, policy, tmp_path, monkeypatch):
    """Panel playing, the adapter re-enumerates, the Owner presses Mute."""
    code, commands = _apply_state_without_adapter(
        applier, policy, tmp_path, monkeypatch, "mute", "builtin")
    assert code == 0
    stop = commands.index("/usr/bin/systemctl stop " + BUILTIN_UNIT)
    assert stop < commands.index("/usr/bin/amixer -c PCH -q sset Speaker mute")
    assert not any(c.startswith("/usr/bin/systemctl start") for c in commands)


@pytest.mark.parametrize("output", ["speaker", "headset"])
def test_adapter_dependent_positions_still_defer_their_starts_but_stop_everything_llr1409(
        applier, policy, tmp_path, monkeypatch, output):
    code, commands = _apply_state_without_adapter(
        applier, policy, tmp_path, monkeypatch, output, "builtin")
    assert code == 0
    assert not any(c.startswith("/usr/bin/systemctl start") for c in commands)
    assert "/usr/bin/systemctl stop " + BUILTIN_UNIT in commands, \
        "a leg left over from Panel must not keep playing under a deferred Speaker"
    assert "/usr/bin/amixer -c PCH -q sset Speaker mute" in commands


def test_staying_in_a_non_panel_position_leaves_the_pch_speaker_alone_llr1410(applier, policy):
    """A mic-mute tap mid-chime must not cut the chime."""
    for output in ("speaker", "headset", "mute"):
        for previous in (output, "speaker"):
            _applied(applier, previous)
            state = policy.default_state()
            state["output"] = output
            recorder = applier.Applier(dry_run=True)
            applier.apply_plan(state, recorder)
            assert not any(c.startswith("/usr/bin/amixer -c PCH -q sset Speaker")
                           for c in _commands(recorder)), (output, previous)


def test_leaving_panel_mutes_the_pch_speaker_llr1410(applier, policy):
    _applied(applier, "builtin")
    state = policy.default_state()
    state["output"] = "speaker"
    recorder = applier.Applier(dry_run=True)
    applier.apply_plan(state, recorder)
    assert "/usr/bin/amixer -c PCH -q sset Speaker mute" in _commands(recorder)


def test_an_unknown_history_mutes_the_pch_speaker_llr1410(applier, policy):
    assert not applier.APPLIED_OUTPUT_ENV.exists()
    state = policy.default_state()
    recorder = applier.Applier(dry_run=True)
    applier.apply_plan(state, recorder)
    assert "/usr/bin/amixer -c PCH -q sset Speaker mute" in _commands(recorder)


def _failing_pch_mute(argv, **kwargs):
    if argv[0].endswith("amixer") and "PCH" in argv and "Speaker" in argv and "mute" in argv:
        return _Reply(1, "", "no such control")
    return _Reply(0)


def test_a_failed_mute_after_leaving_panel_counts_and_is_retried_llr1410(applier, policy):
    _applied(applier, "builtin")
    state = policy.default_state()
    state["output"] = "speaker"
    failures = applier.apply_plan(state, applier.Applier(run=_failing_pch_mute))
    assert failures >= 1
    marker = applier.APPLIED_OUTPUT_ENV.read_text(encoding="utf-8")
    assert marker.strip().endswith("=builtin"), "the next apply must retry the mute"
    # And once it works the marker moves on.
    ok = applier.apply_plan(state, applier.Applier(run=lambda argv, **k: _Reply(0)))
    assert ok == 0
    assert applier.APPLIED_OUTPUT_ENV.read_text(encoding="utf-8").strip().endswith("=speaker")


def test_a_failed_mute_with_unknown_history_is_not_counted_llr1410(applier, policy):
    state = policy.default_state()
    assert applier.apply_plan(state, applier.Applier(run=_failing_pch_mute)) == 0


def test_a_failed_unmute_entering_panel_is_not_counted_llr1410(applier, policy):
    def failing(argv, **kwargs):
        if argv[0].endswith("amixer") and "PCH" in argv and "unmute" in argv:
            return _Reply(1, "", "no such control")
        return _Reply(0)

    state = policy.default_state()
    state["output"] = "builtin"
    assert applier.apply_plan(state, applier.Applier(run=failing)) == 0
    assert applier.APPLIED_OUTPUT_ENV.read_text(encoding="utf-8").strip().endswith("=builtin")


# -- review 3 (2026-10-31): privacy observation, record order, probing, readback --

def test_an_unprovable_mic_stop_is_persisted_even_when_the_adapter_is_absent_llr1409(
        applier, policy, tmp_path, monkeypatch, capfd):
    """The mic mute must not be reported confirmed while a leg may still transmit."""
    state = policy.default_state()
    state["output"] = "speaker"
    state["input_muted"] = True
    state["mic_legs_running"] = False  # what the file believed before this apply
    state_file = tmp_path / "audio-state.json"
    state_file.write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setattr(applier, "BOOT_STAMP", tmp_path / "stamp.json")
    monkeypatch.setattr(applier, "headset_card", lambda *a, **k: None)
    monkeypatch.setattr(applier, "adapter_present", lambda *a, **k: False)
    monkeypatch.setattr(applier, "current_mode", lambda: "bus")
    recorder = applier.Applier(dry_run=True)
    # systemd says every unit is still running, before and after the kill.
    recorder.capture = lambda argv, timeout=15: "active\n"
    monkeypatch.setattr(applier, "Applier", lambda **_kw: recorder)
    saved = []
    real_save = applier.save_state
    monkeypatch.setattr(applier, "save_state",
                        lambda st, path, dry_run=False: (saved.append(dict(st)),
                                                         real_save(st, path, dry_run=dry_run)))
    code = applier.main(["--state", str(state_file), "--dry-run", "volume",
                         "set:60:bus:speaker:60:0"])
    out = capfd.readouterr().out
    assert code == 1
    assert any(entry["mic_legs_running"] is True for entry in saved), \
        "the observation must reach the state file before the deferral returns"
    assert "refused:apply-failed" in out and "refused:unavailable" not in out


def test_the_panel_record_is_written_before_the_speaker_is_raised_llr1410(applier, policy):
    seen = {}

    def run(argv, **kwargs):
        if argv[0].endswith("amixer") and "unmute" in argv and "PCH" in argv:
            seen["record"] = applier.APPLIED_OUTPUT_ENV.read_text(encoding="utf-8")
        return _Reply(0, "  Front Left: Playback 87 [100%] [0.00dB] [on]\n")

    state = policy.default_state()
    state["output"] = "builtin"
    _applied(applier, "speaker")
    applier.apply_plan(state, applier.Applier(run=run))
    assert seen["record"].strip().endswith("=builtin"), \
        "killed between the unmute and the write, the next leave must still mute"


def test_a_deferred_speaker_apply_probes_nothing_llr1409(applier, policy, tmp_path, monkeypatch):
    code, commands = _apply_state_without_adapter(
        applier, policy, tmp_path, monkeypatch, "speaker", "builtin")
    assert code == 0
    assert not any(c.startswith("/usr/bin/aplay") for c in commands), \
        "no probe or pre-open of a device that is not there"
    # expected=False is ONE attempt (the level is still recorded), not the
    # 20-attempt retry window of a leg that is really starting.
    assert sum("sset Bus" in c for c in commands) <= 1, "no level retry window"
    assert not applier.SPEAKER_CHAIN_ENV.exists(), "no chain published for nobody"


@pytest.mark.parametrize("reading,reissued", [
    ("  Front Left: Playback 87 [100%] [0.00dB] [off]\n", True),
    ("  Front Left: Playback 56 [65%] [-22.50dB] [on]\n", True),
    ("  Front Left: Playback 87 [100%] [0.00dB] [on]\n", False),
])
def test_panel_readback_raises_a_speaker_the_chime_left_muted_llr1410(applier, policy,
                                                                      reading, reissued):
    calls = []

    def run(argv, **kwargs):
        calls.append(" ".join(argv))
        if argv[0].endswith("amixer") and "sget" in argv:
            return _Reply(0, reading)
        return _Reply(0)

    state = policy.default_state()
    state["output"] = "builtin"
    assert applier.apply_plan(state, applier.Applier(run=run)) == 0
    raises = [c for c in calls if c.endswith("-c PCH -q sset Speaker 100% unmute")]
    assert len(raises) == (2 if reissued else 1), calls
    if reissued:
        # And it is AFTER the level retry, not before it.
        assert calls.index("/usr/bin/amixer -c PCH sget Speaker") > max(
            i for i, c in enumerate(calls) if "sset Bus" in c)


def test_the_unmuted_chime_limitation_is_written_down_llr1410():
    source = read(APPLIER)
    assert "STATED LIMITATION" in source and "crashed mid-chime" in source
    assert "crashed mid-chime" in read(ROOT / "docs/design/audio-routing-2026-09-13.md").replace(
        "\n", " ").replace("  ", " ") or "chime process that crashed" in read(
        ROOT / "docs/design/audio-routing-2026-09-13.md").replace("\n", " ")


def _broken_record(applier, monkeypatch):
    real = applier.write_atomic

    def write_atomic(path, text, mode=0o644, dry_run=False):
        if Path(path) == applier.APPLIED_OUTPUT_ENV:
            raise OSError(30, "Read-only file system")
        return real(path, text, mode=mode, dry_run=dry_run)

    monkeypatch.setattr(applier, "write_atomic", write_atomic)


def test_an_unwritable_record_does_not_abort_entering_panel_llr1410(applier, policy, monkeypatch):
    _broken_record(applier, monkeypatch)
    _applied(applier, "speaker")
    calls = []

    def run(argv, **kwargs):
        calls.append(" ".join(argv))
        return _Reply(0, "  Front Left: Playback 87 [100%] [0.00dB] [on]\n")

    state = policy.default_state()
    state["output"] = "builtin"
    assert applier.apply_plan(state, applier.Applier(run=run)) == 0
    assert "/usr/bin/systemctl start " + BUILTIN_UNIT in calls, "the Panel leg still starts"
    assert not applier.APPLIED_OUTPUT_ENV.exists(), \
        "a stale `speaker` must not survive: unknown history mutes on the next leave"
    # And leaving Panel afterwards mutes, because the history is now unknown.
    state["output"] = "speaker"
    leave = []
    applier.apply_plan(state, applier.Applier(
        run=lambda argv, **k: (leave.append(" ".join(argv)), _Reply(0))[1]))
    assert "/usr/bin/amixer -c PCH -q sset Speaker mute" in leave


def test_an_unwritable_record_still_persists_the_mic_observation_llr1410(
        applier, policy, tmp_path, monkeypatch):
    _broken_record(applier, monkeypatch)
    state = policy.default_state()
    state["output"] = "mute"
    state["input_muted"] = True
    state["mic_legs_running"] = False
    state_file = tmp_path / "audio-state.json"
    state_file.write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setattr(applier, "BOOT_STAMP", tmp_path / "stamp.json")
    monkeypatch.setattr(applier, "headset_card", lambda *a, **k: None)
    monkeypatch.setattr(applier, "adapter_present", lambda *a, **k: True)
    monkeypatch.setattr(applier, "current_mode", lambda: "bus")
    recorder = applier.Applier(dry_run=True)
    recorder.capture = lambda argv, timeout=15: "active\n"  # the mic leg will not stop
    monkeypatch.setattr(applier, "Applier", lambda **_kw: recorder)
    saved = []
    real_save = applier.save_state
    monkeypatch.setattr(applier, "save_state",
                        lambda st, path, dry_run=False: (saved.append(dict(st)),
                                                         real_save(st, path, dry_run=dry_run)))
    assert applier.main(["--state", str(state_file), "--dry-run", "apply-state"]) == 1
    assert any(entry["mic_legs_running"] is True for entry in saved)


# ── SR-140: speakers sleep with the screen -- the setting, end to end ─────────

def _fade_block():
    return read(BUS_CONF).split("pcm.speaker_fade {", 1)[1].split("\n}", 1)[0]


def test_the_fade_stage_is_its_own_control_between_the_volume_and_the_chain_llr1430():
    """The fade must never be able to move the stored volume (SR-140)."""
    conf = read(BUS_CONF)
    out = conf.split("pcm.speaker_out {", 1)[1].split("\n}", 1)[0]
    fade = _fade_block()
    # speaker_out keeps the panel's volume and now slaves onto the fade stage...
    assert 'name "Bus Playback Volume"' in out and 'slave.pcm "speaker_fade"' in out
    # ...which has its own name, on the same always-present card, and the chain.
    assert "type softvol" in fade
    assert 'name "Speaker Fade Playback Volume"' in fade and 'card "Loopback"' in fade
    assert "Bus Playback Volume" not in fade
    assert "@func getenv" in fade and "WALL_AUDIO_SPEAKER_CHAIN" in fade
    assert 'default "speaker_multi"' in fade, "the stereo fallback is still reached by the env"
    # Exactly one declaration of the fade control, and the volume's count is unchanged.
    assert conf.count('name "Speaker Fade Playback Volume"') == 1
    assert conf.count('name "Bus Playback Volume"') == 4


def test_only_the_speaker_leg_passes_through_the_fade_llr1430():
    conf = read(BUS_CONF)
    for leg in ("headset_out", "bt_headset_out", "builtin_out", "builtin_chime"):
        block = conf.split("pcm.%s {" % leg, 1)[1].split("\n}", 1)[0]
        assert "speaker_fade" not in block, leg
    # Nothing but speaker_out slaves onto it.
    users = [line for line in conf.splitlines()
             if 'slave.pcm "speaker_fade"' in line]
    assert len(users) == 1


def test_the_fade_range_agrees_with_the_values_the_trigger_writes_llr1430():
    """Assert against the other side: the ALSA range vs the trigger's constants."""
    import re
    fade = _fade_block()
    resolution = int(re.search(r"resolution\s+(\d+)", fade).group(1))
    max_db = float(re.search(r"max_dB\s+(-?[\d.]+)", fade).group(1))
    min_db = float(re.search(r"min_dB\s+(-?[\d.]+)", fade).group(1))
    trigger = load(WALL / "panel-amp-trigger.py", "panel_amp_trigger_fade")
    assert max_db == 0.0, "unity must be 0 dB: a transparent stage"
    assert trigger.FADE_UNITY == resolution - 1, "the top step is unity"
    assert trigger.FADE_FLOOR == 0 and min_db <= -40.0
    assert 'name "%s"' % trigger.FADE_CONTROL in fade


def test_the_setting_defaults_on_and_an_older_file_is_not_damage_llr1431(policy):
    assert policy.default_state()["speaker_sleeps_with_screen"] is True
    # A file written before this release has no key: not a repair, so the
    # microphone mute rule (which a repair triggers) is not tripped by it.
    old = {"output": "speaker", "input_muted": False}
    state = policy.normalize(old)
    assert state["speaker_sleeps_with_screen"] is True
    assert state["input_muted"] is False
    off = policy.normalize({"output": "speaker", "input_muted": False,
                            "speaker_sleeps_with_screen": False})
    assert off["speaker_sleeps_with_screen"] is False and off["input_muted"] is False
    # A key that is PRESENT and not a boolean is damage like any other.
    bad = policy.normalize({"output": "speaker", "input_muted": False,
                            "speaker_sleeps_with_screen": "off"})
    assert bad["speaker_sleeps_with_screen"] is True and bad["input_muted"] is True


@pytest.mark.parametrize("enabled", [True, False])
def test_set_speaker_sleep_stores_a_boolean_and_touches_nothing_else_llr1431(policy, enabled):
    before = policy.default_state()
    after, lines = policy.apply_event(before, {"kind": "set_speaker_sleep",
                                               "enabled": enabled})
    assert after["speaker_sleeps_with_screen"] is enabled and lines
    changed = {key for key in after if after[key] != before.get(key)}
    assert changed <= {"speaker_sleeps_with_screen"}, changed


@pytest.mark.parametrize("event", [
    {"kind": "set_speaker_sleep"},
    {"kind": "set_speaker_sleep", "enabled": "yes"},
    {"kind": "set_speaker_sleep", "enabled": 1},
    {"kind": "set_speaker_sleep", "enabled": None},
    {"kind": "set_speaker_sleep", "enabled": True, "level": 1},
])
def test_set_speaker_sleep_is_strict_llr1431(policy, event):
    with pytest.raises(policy.StateError):
        policy.apply_event(policy.default_state(), event)


def test_the_setting_survives_a_position_change_llr1431(policy):
    state, _ = policy.apply_event(policy.default_state(),
                                  {"kind": "set_speaker_sleep", "enabled": False})
    for output in ("headset", "builtin", "mute", "speaker"):
        state, _ = policy.apply_event(state, {"kind": "set_output", "output": output})
        assert state["speaker_sleeps_with_screen"] is False, output


def test_the_cli_spells_speaker_sleep_on_and_off_llr1431(applier):
    def arguments(value):
        return SimpleNamespace(command="speaker-sleep", value=value)
    assert applier.event_from_arguments(arguments("on")) == {
        "kind": "set_speaker_sleep", "enabled": True}
    assert applier.event_from_arguments(arguments("off")) == {
        "kind": "set_speaker_sleep", "enabled": False}


def test_the_cli_persists_the_setting_and_refuses_other_words_llr1431(tmp_path):
    done = run_applier(tmp_path, "speaker-sleep", "off")
    assert done.returncode == 0, done.stderr
    stored = json.loads((tmp_path / "audio-state.json").read_text(encoding="utf-8"))
    assert stored["speaker_sleeps_with_screen"] is False
    assert stored["output"] == "speaker", "only the preference moved"
    done = run_applier(tmp_path, "speaker-sleep", "on")
    assert done.returncode == 0, done.stderr
    stored = json.loads((tmp_path / "audio-state.json").read_text(encoding="utf-8"))
    assert stored["speaker_sleeps_with_screen"] is True
    for word in ("maybe", "true"):
        refused = run_applier(tmp_path, "speaker-sleep", word)
        assert refused.returncode == 2, word


def test_the_applier_accepts_the_request_kind_and_applies_it_llr1431(applier, tmp_path):
    assert "set_speaker_sleep" in applier.ALLOWED_REQUEST_KINDS
    request = tmp_path / "request.json"
    request.write_text(json.dumps({"version": 1, "seq": 7, "event": {
        "kind": "set_speaker_sleep", "enabled": False}}), encoding="utf-8")
    assert applier.read_request(request, -1) == (
        7, {"kind": "set_speaker_sleep", "enabled": False})
    done = run_applier(tmp_path, "apply-request", str(request))
    assert done.returncode == 0, done.stderr
    stored = json.loads((tmp_path / "audio-state.json").read_text(encoding="utf-8"))
    assert stored["speaker_sleeps_with_screen"] is False and stored["request_seq"] == 7


def test_a_malformed_request_leaves_the_stored_setting_alone_llr1431(tmp_path):
    state = tmp_path / "audio-state.json"
    run_applier(tmp_path, "speaker-sleep", "off")
    before = state.read_bytes()
    request = tmp_path / "request.json"
    request.write_text(json.dumps({"version": 1, "seq": 9, "event": {
        "kind": "set_speaker_sleep", "enabled": "on"}}), encoding="utf-8")
    done = run_applier(tmp_path, "apply-request", str(request))
    assert done.returncode == 1
    assert state.read_bytes() == before


def test_the_applier_declares_by_opening_speaker_out_and_never_writes_the_fade_llr1430(
        applier, policy):
    """Opening speaker_out opens its slave, so both softvols are created in one
    pre-open before the leg runs; and the applier never writes the fade."""
    recorder = applier.Applier(dry_run=True)
    applier.apply_plan(policy.default_state(), recorder)
    flat = [" ".join(one) for one in recorder.commands]
    assert any("-D speaker_out " in one for one in flat)
    assert not any("Speaker Fade" in one for one in flat)


def test_the_broker_routing_knows_the_new_verb_llr1432():
    routing = import_panel_audio("routing")
    for good in (True, False):
        routing.validate_action("set_speaker_sleep", {"enabled": good})
    for params in ({}, {"enabled": "on"}, {"enabled": 1}, {"enabled": None},
                   {"enabled": True, "muted": True}, {"muted": True},
                   {"enabled": True, "level": 1}):
        with pytest.raises(routing.PolicyError):
            routing.validate_action("set_speaker_sleep", params)
    assert routing.switch_only_authorization("set_speaker_sleep", {"enabled": True})
    assert "set_speaker_sleep" in routing.SELF_RECONCILING_METHODS


# ── SR-144: the desktop's S/PDIF level ───────────────────────────────────────
# Owner, 2026-11-05: "there should be a way to adjust the volume of the SPDIF
# input, as it is a little low right now". The contract with the kiosk half:
# method `set_spdif_level`, params exactly {"db": int}, state key `spdif_level_db`.

SPDIF_CONTROL_ARGV = ["/usr/bin/amixer", "-c", "Loopback", "-q", "cset",
                      "name=Spdif In Playback Volume"]


def test_the_softvol_range_is_the_policy_range_and_crosses_unity_llr1441(policy):
    import re
    conf = read(BUS_CONF)
    stage = conf.split("pcm.spdif_level {", 1)[1].split("\npcm.", 1)[0]
    low = float(re.search(r"min_dB\s+(-?[\d.]+)", stage).group(1))
    high = float(re.search(r"max_dB\s+(-?[\d.]+)", stage).group(1))
    steps = int(re.search(r"resolution\s+(\d+)", stage).group(1))
    assert (low, high) == (policy.SPDIF_LEVEL_MIN_DB, policy.SPDIF_LEVEL_MAX_DB)
    assert (high - low) / (steps - 1) == 1.0, "one step is one dB"
    assert low < 0 < high, "unity must be a step, so a new control starts there"
    assert 'name "Spdif In Playback Volume"' in stage


def test_the_other_copies_of_the_range_agree_llr1444(policy):
    sys.path.insert(0, str(ROOT / "stack" / "panel-audio"))
    import routing
    import switch_backend
    wanted = (policy.SPDIF_LEVEL_MIN_DB, policy.SPDIF_LEVEL_MAX_DB)
    assert (routing.SPDIF_LEVEL_MIN_DB, routing.SPDIF_LEVEL_MAX_DB) == wanted
    assert (switch_backend.SPDIF_LEVEL_MIN_DB, switch_backend.SPDIF_LEVEL_MAX_DB) == wanted


def test_the_level_defaults_to_unity_and_an_older_file_is_not_damage_llr1442(policy):
    assert policy.default_state()["spdif_level_db"] == 0
    older = policy.normalize({"output": "speaker", "input_muted": False})
    assert older["spdif_level_db"] == 0 and older["input_muted"] is False


@pytest.mark.parametrize("stored", [13, -13, 1.5, "3", True, None])
def test_a_bad_stored_level_is_a_repair_llr1442(policy, stored):
    bad = policy.normalize({"output": "speaker", "input_muted": False,
                            "spdif_level_db": stored})
    assert bad["spdif_level_db"] == 0 and bad["input_muted"] is True


@pytest.mark.parametrize("db", [-12, -1, 0, 5, 12])
def test_set_spdif_level_stores_the_level_and_touches_nothing_else_llr1442(policy, db):
    before = dict(policy.default_state(), spdif_level_db=1)
    after, lines = policy.apply_event(before, {"kind": "set_spdif_level", "db": db})
    assert after["spdif_level_db"] == db and lines
    assert {key for key in after if after[key] != before[key]} <= {"spdif_level_db"}


@pytest.mark.parametrize("event", [
    {"kind": "set_spdif_level"},
    {"kind": "set_spdif_level", "db": 13},
    {"kind": "set_spdif_level", "db": -13},
    {"kind": "set_spdif_level", "db": 1.5},
    {"kind": "set_spdif_level", "db": "3"},
    {"kind": "set_spdif_level", "db": True},
    {"kind": "set_spdif_level", "db": 3, "level": 1},
])
def test_set_spdif_level_is_strict_llr1442(policy, event):
    with pytest.raises(policy.StateError):
        policy.apply_event(policy.default_state(), event)


@pytest.mark.parametrize("output", ["speaker", "headset", "builtin", "mute"])
def test_the_plan_carries_the_level_in_every_position_llr1442(policy, output):
    state = dict(policy.default_state(), output=output, spdif_level_db=4)
    assert policy.plan(state)["spdif_level_db"] == 4


@pytest.mark.parametrize("db,value", [(-12, "0"), (0, "12"), (5, "17"), (12, "24")])
def test_every_apply_sets_the_control_at_level_plus_twelve_llr1443(applier, policy, db, value):
    recorder = applier.Applier(dry_run=True)
    applier.apply_plan(dict(policy.default_state(), spdif_level_db=db), recorder)
    assert SPDIF_CONTROL_ARGV + [value] in recorder.commands


def test_the_level_is_applied_with_the_adapter_absent_llr1443(applier, policy):
    recorder = applier.Applier(dry_run=True)
    applier.apply_plan(dict(policy.default_state(), output="mute", spdif_level_db=3),
                       recorder, adapter_ok=False)
    assert SPDIF_CONTROL_ARGV + ["15"] in recorder.commands


def test_a_missing_control_is_declared_then_set_llr1443(applier):
    """A sleeping desktop leaves no client on the PCM, so no control yet."""
    calls = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        declared = any("aplay" in call[0] for call in calls)
        return _Reply(0 if "aplay" in argv[0] or declared else 1)

    assert applier.set_spdif_level(applier.Applier(run=run), "Loopback", 3) is True
    assert [call[0].rsplit("/", 1)[-1] for call in calls] == ["amixer", "aplay", "amixer"]
    assert "spdif_level" in calls[1]


def test_a_control_that_never_appears_is_not_a_failed_apply_llr1443(applier, capsys):
    assert applier.set_spdif_level(
        applier.Applier(run=lambda argv, **kwargs: _Reply(1)), "Loopback", 3) is False
    assert "could not be applied" in capsys.readouterr().err


@pytest.mark.parametrize("word,stored", [("-3", -3), ("+4", 4), ("7", 7), ("0", 0)])
def test_the_cli_spells_the_level_and_persists_it_llr1443(tmp_path, word, stored):
    done = run_applier(tmp_path, "spdif-level", word)
    assert done.returncode == 0, done.stderr
    state = json.loads((tmp_path / "audio-state.json").read_text(encoding="utf-8"))
    assert state["spdif_level_db"] == stored and state["output"] == "speaker"


@pytest.mark.parametrize("word", ["13", "-13", "loud", "1.5", "", "up"])
def test_the_cli_refuses_anything_else_llr1443(tmp_path, word):
    assert run_applier(tmp_path, "spdif-level", word).returncode == 2


def test_the_applier_accepts_the_request_kind_llr1443(applier):
    assert "set_spdif_level" in applier.ALLOWED_REQUEST_KINDS


# ── SR-145: a burst of requests is not fatal, and none is lost ───────────────

def test_the_apply_unit_has_no_start_limit_llr1446():
    """Five in ten seconds would fail the path unit until a reboot."""
    unit = read(WALL / "wall-audio-apply.service")
    head = unit.split("[Service]", 1)[0]
    assert "\nStartLimitIntervalSec=0\n" in head, "a [Unit] key, or it is ignored"


def _requests(applier, tmp_path, monkeypatch, plan):
    """apply_requests against a request file that `plan` rewrites after each pass."""
    state = tmp_path / "audio-state.json"
    request = tmp_path / "request.json"
    state.write_text(json.dumps({"output": "speaker", "input_muted": False, "request_seq": 1}),
                     encoding="utf-8")
    request.write_text(json.dumps({"seq": 2}), encoding="utf-8")
    passes = []

    def fake_pass(arguments):
        current = json.loads(state.read_text(encoding="utf-8"))
        seq = json.loads(request.read_text(encoding="utf-8"))["seq"]
        passes.append(seq)
        plan(current, seq, state, request, len(passes))
        return 0

    monkeypatch.setattr(applier, "_locked_apply", fake_pass)
    # The lock is per pass: the rocker must never queue behind a whole walk.
    held = []

    @contextlib.contextmanager
    def fake_lock(dry_run=False):
        assert not held, "the lock must be let go between passes"
        held.append(1)
        yield
        held.clear()

    monkeypatch.setattr(applier, "apply_lock", fake_lock)
    arguments = SimpleNamespace(dry_run=False, value=str(request), state=str(state))
    assert applier.apply_requests(arguments) == 0
    return passes


def test_a_request_written_during_a_pass_is_picked_up_llr1446(applier, tmp_path, monkeypatch):
    def plan(current, seq, state, request, count):
        current["request_seq"] = seq
        state.write_text(json.dumps(current), encoding="utf-8")
        if count == 1:
            request.write_text(json.dumps({"seq": 3}), encoding="utf-8")

    assert _requests(applier, tmp_path, monkeypatch, plan) == [2, 3]


def test_a_refused_request_is_not_retried_for_ever_llr1446(applier, tmp_path, monkeypatch):
    """Refused leaves the mark where it was, so the file still looks newer."""
    passes = _requests(applier, tmp_path, monkeypatch, lambda *a: None)
    assert passes == [2, 2]


def test_the_drain_is_bounded_llr1446(applier, tmp_path, monkeypatch):
    def plan(current, seq, state, request, count):
        current["request_seq"] = seq
        state.write_text(json.dumps(current), encoding="utf-8")
        request.write_text(json.dumps({"seq": seq + 1}), encoding="utf-8")

    passes = _requests(applier, tmp_path, monkeypatch, plan)
    assert len(passes) == applier.REQUEST_DRAIN_PASSES + 1
    assert applier.REQUEST_DRAIN_PASSES >= 24, "the whole S/PDIF range in one start"


@pytest.mark.parametrize("text", ["not json", "[]", "{}", '{"seq": true}', '{"seq": "9"}'])
def test_an_unusable_file_is_nothing_waiting_llr1446(applier, tmp_path, text):
    request = tmp_path / "request.json"
    request.write_text(text, encoding="utf-8")
    assert applier.waiting_request_seq(request, tmp_path / "absent.json") is None
