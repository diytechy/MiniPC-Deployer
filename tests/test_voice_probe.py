"""The wake-word diagnostics (voice_probe.py, `voice_listener.py probe`,
voice_wake_eval.py): numbers about what the wake word hears, never the sound.

What runs here, with numpy and no engine: finding a known clip in a capture
by its envelope, the room's impulse numbers from a made-up room, band levels,
clipping, signal over the room, the gain step an automatic gain would show,
the epoch recorder's wiping, the probe's three locks and its refusal of a
malformed reference, that it holds the room only in memory and prints numbers
only, that it keeps a capture only when asked (in RAM, exactly as heard),
and the schedule a stage-c run plays. The engine-backed parts (the
threshold sweep, the window scorer on sherpa-onnx) are exercised by the
opt-in engine runs (HomeHub docs/HUB_VOICE_WAKE_GAP_2026-11-13.md).
Implements: TC-1808, TC-1809, TC-1813, TC-1819.
"""

from __future__ import annotations

import json
import math
import sys
import wave
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")

ROOT = Path(__file__).resolve().parents[1]
STACK = ROOT / "stack"
for sub in ("voice-listener", "camera-presence", "camera-relay", "camera-motion", "door", "monitoring"):
    sys.path.insert(0, str(STACK / sub))
import voice_gate as vg  # noqa: E402
import voice_listener as vl  # noqa: E402
import voice_probe as vpr  # noqa: E402
import voice_wake_eval as vwe  # noqa: E402

RATE = vg.SAMPLE_RATE


@pytest.fixture(autouse=True)
def no_override(monkeypatch, tmp_path):
    monkeypatch.setenv("HOMEHUB_MONITOR_OVERRIDE_FILE", str(tmp_path / "no-override"))


def burst(seconds, hz=500.0, dbfs=-20.0, seed=1):
    """A made-up 'utterance': a tone with syllable-like bursts (no speech)."""
    t = np.arange(int(seconds * RATE)) / RATE
    env = (np.sin(2 * np.pi * 3.0 * t) > 0).astype(np.float64) * 0.9 + 0.1
    rng = np.random.RandomState(seed)
    x = np.sin(2 * np.pi * hz * t) + 0.3 * rng.randn(len(t))
    x *= env
    x *= 10 ** (dbfs / 20.0) / math.sqrt((x * x).mean())
    return x.astype(np.float32)


def schedule(gaps=2.0, same=False):
    """Three bursts with gaps, and the reference a schedule maker would write."""
    parts, events, at = [np.zeros(int(1.0 * RATE), np.float32)], [], RATE
    for i, (sec, hz) in enumerate(((1.2, 400.0), (0.8, 900.0), (1.5, 600.0))):
        b = burst(1.2, 500.0, seed=0) if same else burst(sec, hz, seed=i)
        events.append({"start_ms": int(1000 * at / RATE), "end_ms": int(1000 * (at + len(b)) / RATE),
                       "kind": "wake" if i != 1 else "other", "label": "clip-%02d" % (i + 1),
                       "played_dbfs": -20.0})
        parts += [b, np.zeros(int(gaps * RATE), np.float32)]
        at += len(b) + int(gaps * RATE)
    whole = np.concatenate(parts)
    ref = {"schema": "voice-probe-reference/1", "env_ms": vpr.ENV_MS,
           "envelope": [float(v) for v in vpr.envelope(whole)], "events": events,
           "bands": [vpr.band_db(burst(1.0, 400.0))] * 3}
    return whole, ref


def room(x, delay=12345, gain_db=-6.0, rt60=0.4, drr_db=3.0, noise_dbfs=-55.0, total=None, seed=4):
    """The schedule played into a made-up room: delayed, reverberant, quieter, with noise."""
    h = vwe.room_impulse(rt60, drr_db, seed=seed)
    y = np.convolve(x.astype(np.float64), h)[:len(x)] * 10 ** (gain_db / 20.0)
    n = total or (len(x) + delay + 3 * RATE)
    out = np.random.RandomState(seed).randn(n) * 10 ** (noise_dbfs / 20.0)
    out[delay:delay + len(y)] += y
    return out.astype(np.float32)


# ── TC-1808 the numbers ──────────────────────────────────────────────────────


def test_tc1808_a_known_clip_is_found_in_the_capture_by_its_envelope():
    whole, ref = schedule()
    cap = room(whole, delay=int(7.3 * RATE))
    lag, corr = vpr.align(vpr.envelope(cap), np.asarray(ref["envelope"]))
    assert abs(lag * vpr.ENV_MS / 1000.0 - 7.3) <= 0.04 and corr > 0.8
    fine = vpr.refine_lag(cap, whole, lag * vpr.ENV_MS * RATE // 1000)
    assert abs(fine - int(7.3 * RATE)) <= 8
    noise_only = np.random.RandomState(9).randn(len(cap)).astype(np.float32) * 0.01
    assert vpr.align(vpr.envelope(noise_only), np.asarray(ref["envelope"]))[1] < 0.5


def test_tc1808_the_room_numbers_follow_the_room():
    whole, _ref = schedule()
    dry = vpr.channel_estimate(room(whole, delay=0, rt60=0.2, drr_db=10.0, noise_dbfs=-90), whole, 0)
    wet = vpr.channel_estimate(room(whole, delay=0, rt60=0.8, drr_db=-6.0, noise_dbfs=-90), whole, 0)
    assert dry["drr_db"] > wet["drr_db"] + 8 and wet["drr_db"] < 0 < dry["drr_db"]
    assert dry["c50_db"] > wet["c50_db"] and abs(dry["peak_ms"]) <= 1.0
    assert wet["edt_s"] > dry["edt_s"]


def test_tc1808_bands_clipping_levels_and_snr():
    tone = (0.5 * np.sin(2 * np.pi * 1000 * np.arange(RATE) / RATE)).astype(np.float32)
    bands = vpr.band_db(tone)
    assert bands["500-1500"] > -8 and bands["500-1500"] - bands["4000-8000"] > 40
    assert vpr.clipped_pct(tone) == 0.0 and vpr.clipped_pct(np.clip(tone * 4, -1, 1)) > 50
    assert abs(float(np.median(vpr.frame_levels(tone))) - (-9.0)) < 0.2
    mask = np.zeros(25, dtype=bool)
    mask[:12] = True
    x = np.concatenate([tone[:12 * 1280], 0.01 * tone[:13 * 1280]])
    assert abs(vpr.snr_db(x, mask) - 40.0) < 0.5
    assert vpr.snr_db(x, np.ones(25, dtype=bool)) is None


def test_tc1808_the_capture_analysis_reports_numbers_and_wipes_what_it_cut():
    whole, ref = schedule()
    cap = room(whole, delay=int(4.0 * RATE), gain_db=-10.0)

    class Scorer:
        def __init__(self):
            self.seen = []

        def run(self, pcm, lead_ms, score=True):
            self.seen.append(pcm)            # kept only to check it is wiped afterwards
            loud = vpr.frame_levels(vpr.to_float(pcm)).max() > -45
            return {"fired": bool(loud), "fires": int(loud), "fire_ms": 500 if loud else None,
                    "score": 0.4 if score else 0.0, "epochs": 1}
    scorer = Scorer()
    got = vpr.analyse_capture(cap, ref, source=whole, scorers={"shipped": scorer}, front_ends=("none", "hp100"))
    assert abs(got["found_at_s"] - 4.0) < 0.01 and got["envelope_correlation"] > 0.8
    assert set(got["channel"]) == {"drr_db", "c50_db", "edt_s", "peak_ms"}
    assert [e["label"] for e in got["events"]] == ["clip-01", "clip-02", "clip-03"]
    first = got["events"][0]
    assert abs(first["gain_db"] - (-10.0)) < 2.5 and first["snr_db"] > 20
    assert set(first["bands_change_db"]) == {"%d-%d" % b for b in vpr.BANDS}
    assert set(first["wake"]) == {"shipped", "shipped+hp100"}
    summary = got["wake_summary"]["shipped"]
    assert summary["of"] == 2 and summary["fired"] == 2 and summary["fires_on_other_events"] == 1
    assert all(not any(p) for p in scorer.seen)           # every window handed to a scorer was zeroed
    text = json.dumps(got)
    assert len(text) < 20000 and "\"envelope\":" not in text   # numbers about events, never a waveform


def test_tc1808_an_automatic_gain_shows_as_a_gain_that_falls_with_level():
    """Played at 0, -10 and -20 dB: a linear path keeps the gain; a compressor does not."""
    whole, ref = schedule(same=True)
    ref["events"][1]["played_dbfs"] = -30.0
    ref["events"][2]["played_dbfs"] = -40.0
    w = whole.copy()
    for event, step in zip(ref["events"][1:], (-10.0, -20.0)):
        a, b = event["start_ms"] * RATE // 1000, event["end_ms"] * RATE // 1000
        w[a:b] *= 10 ** (step / 20.0)
    ref["envelope"] = [float(v) for v in vpr.envelope(w)]
    got = vpr.analyse_capture(room(w, delay=RATE, noise_dbfs=-80), ref)
    gains = [e["gain_db"] for e in got["events"]]
    assert max(gains) - min(gains) < 1.5                 # linear: the same gain at every level


def test_tc1808_the_epoch_recorder_keeps_only_what_the_engine_was_fed_and_wipes_it():
    class Wake:
        def __init__(self):
            self.n, self.resets = 0, 0

        def process(self, frame):
            self.n += 1
            return self.n == 3

        def reset(self):
            self.resets += 1
    rec = vpr.EpochRecorder(Wake(), limit_sec=0.2)
    frames = [bytearray([i + 1]) * vg.FRAME_BYTES for i in range(5)]
    for i, f in enumerate(frames):
        rec.now_ms = 80 * (i + 1)
        rec.process(f)
    rec.reset()
    assert [e["fired_ms"] for e in rec.epochs] == [240, None]
    assert len(rec.epochs[0]["audio"]) == 2 * vg.FRAME_BYTES       # bounded by limit_sec (0.2 s: two frames)
    held = [e["audio"] for e in rec.epochs]
    rec.wipe()
    assert rec.epochs == [] and all(len(a) == 0 for a in held)


# ── TC-1809 the probe verb: the locks, memory only, numbers only ─────────────


class FakeRelayAudio:
    made = []

    def __init__(self, relay, camera, query, name=None, log=None):
        self.name, self.query, self.starts, self.stops = name, query, 0, 0
        self.pending = []
        FakeRelayAudio.made.append(self)

    def start(self):
        self.starts += 1
        cap = vpr.pcm_of(FakeRelayAudio.capture)
        self.pending = [bytearray(cap[i:i + vg.FRAME_BYTES]) for i in range(0, len(cap) - vg.FRAME_BYTES + 1,
                                                                             vg.FRAME_BYTES)]

    def stop(self):
        self.stops += 1

    def read_frames(self, limit):
        out, self.pending = self.pending[:limit], self.pending[limit:]
        if not out:
            raise EOFError("done")
        return out


def probe_env(tmp_path, **over):
    keys = {"CAMERA_LIVINGROOM_RELAY_ENABLED": "true", "CAMERA_LIVINGROOM_RELAY_AUDIO": "true",
            "CAMERA_LIVINGROOM_IP": "192.0.2.30", "CAMERA_LIVINGROOM_PASSWORD": "x" * 12,
            "LAN_IP": "192.0.2.10", "MAIN_BOX_IP": "192.0.2.50"}
    keys.update({"CAMERA_LIVINGROOM_LISTENER_" + k: v for k, v in over.items()})
    path = tmp_path / "probe.env"
    path.write_text("".join("%s=%s\n" % kv for kv in keys.items()), encoding="utf-8")
    return str(path)


def run_probe(tmp_path, monkeypatch, env, reference, **kw):
    FakeRelayAudio.made = []
    monkeypatch.setattr(vl, "RelayAudio", FakeRelayAudio)
    monkeypatch.setattr(vl.camera_relay, "CameraRelaySettings", lambda path, camera: object())
    monkeypatch.setattr(vl.mc, "log", lambda *a, **k: None)
    built = []

    def build(settings_by_name, work):
        built.append((sorted(settings_by_name), work))
        return {}
    clock = [0.0]
    return vl.probe(env, "livingroom", reference, kw.pop("seconds", 30), sleep=lambda s: clock.__setitem__(0, clock[0] + s),
                    clock=lambda: clock[0], build=build, **kw), built


def test_tc1809_probe_is_behind_the_same_three_locks(tmp_path, monkeypatch):
    whole, ref = schedule()
    FakeRelayAudio.capture = room(whole, delay=2 * RATE)
    text = json.dumps(ref)
    for over in ({}, {"ENABLED": "true", "SOURCE": "relay"}, {"SOURCE": "relay", "ROOM_AUDIO_RULING": "ratified-2026-11-12"},
                 {"ENABLED": "true", "SOURCE": "file", "ROOM_AUDIO_RULING": "ratified-2026-11-12"}):
        code, built = run_probe(tmp_path, monkeypatch, probe_env(tmp_path, **over), text)
        assert code == vl.EXIT_REFUSED and FakeRelayAudio.made == [] and built == [], over


def test_tc1809_probe_refuses_a_malformed_reference_or_variant(tmp_path, monkeypatch):
    whole, ref = schedule()
    env = probe_env(tmp_path, ENABLED="true", SOURCE="relay", ROOM_AUDIO_RULING="ratified-2026-11-12")
    bad = [dict(ref, schema="x"), dict(ref, envelope=[1.0]), dict(ref, events=[]), dict(ref, env_ms=7),
           dict(ref, events=[{"start_ms": 5, "end_ms": 4, "kind": "wake", "label": "a"}]),
           dict(ref, events=[{"start_ms": 1, "end_ms": 4, "kind": "wake", "label": "a b/c"}])]
    for doc in bad:
        code, _ = run_probe(tmp_path, monkeypatch, env, json.dumps(doc))
        assert code == vl.EXIT_REFUSED and FakeRelayAudio.made == []
    assert run_probe(tmp_path, monkeypatch, env, "not json")[0] == vl.EXIT_REFUSED
    for spec in ("x:ENABLED=true", "x:SOURCE=relay", "x:MODEL_DIR=/tmp", "Bad name:WAKE_THRESHOLD=0.1"):
        code, _ = run_probe(tmp_path, monkeypatch, env, json.dumps(ref), variants=[spec])
        assert code == vl.EXIT_REFUSED, spec
    assert run_probe(tmp_path, monkeypatch, env, json.dumps(ref), seconds=900)[0] == vl.EXIT_REFUSED


def test_tc1809_probe_holds_the_room_in_memory_and_prints_numbers_only(tmp_path, monkeypatch, capsys):
    whole, ref = schedule()
    FakeRelayAudio.capture = room(whole, delay=2 * RATE)
    env = probe_env(tmp_path, ENABLED="true", SOURCE="relay", ROOM_AUDIO_RULING="ratified-2026-11-12")
    before = set(Path(tmp_path).rglob("*"))
    code, built = run_probe(tmp_path, monkeypatch, env, json.dumps(ref),
                            variants=["pre1000:GATE_PRE_ROLL_MS=1000;WAKE_MAX_PATHS=8"])
    assert code == 0 and built and built[0][0] == ["pre1000", "shipped"]
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert abs(out["found_at_s"] - 2.0) < 0.05 and len(out["events"]) == 3
    assert out["variants"] == ["pre1000", "shipped"] and out["front_ends"] == ["none"]
    made = FakeRelayAudio.made[0]
    assert made.name == "homehub-voice-probe-livingroom" and made.starts == 1 and made.stops == 1
    assert made.query == "?audio"
    assert set(Path(tmp_path).rglob("*")) == before            # nothing written, the work folder removed
    assert not Path(built[0][1]).exists()


def test_tc1809_the_probe_reads_its_variants_from_wake_and_gate_knobs_only():
    s = vl.ListenerSettings({}, "livingroom")
    got = vl.probe_variants(s, {}, ["a:WAKE_PRIME_MS=500", "b:GATE_PRE_ROLL_MS=1000;WAKE_STREAMS=2", "c"])
    assert got["a"].wake_prime_ms == 500 and got["b"].gate_pre_roll_ms == 1000 and got["b"].wake_streams == 2
    assert got["shipped"] is s and got["c"].gate_pre_roll_ms == s.gate_pre_roll_ms


# ── TC-1813 the schedule a stage-c run plays ─────────────────────────────────


def write_wav(path, x):
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(RATE)
        handle.writeframes(bytes(vpr.pcm_of(x)))


def test_tc1813_the_schedule_and_its_reference_agree(tmp_path):
    src = tmp_path / "in"
    src.mkdir()
    for i in range(2):
        write_wav(src / ("someone-%d.wav" % i), np.concatenate([np.zeros(RATE // 2, np.float32), burst(1.0, 500 + 200 * i)]))
    out = tmp_path / "out"
    got = vwe.make_schedule(vwe.gather([str(src)]), str(out), None, gap_sec=3.0, level_steps=(0.0, -10.0))
    assert got["events"] == 4
    ref = vl.read_reference((out / "reference.json").read_text(encoding="utf-8"))
    labels = json.loads((out / "labels.json").read_text(encoding="utf-8"))
    assert [e["label"] for e in ref["events"]] == ["clip-01", "clip-02", "clip-03", "clip-04"]
    assert "someone" not in json.dumps(ref)                     # the names stay on this PC
    assert labels["clip-03"] == {"file": "someone-1.wav", "level_step_db": 0.0}
    with wave.open(str(out / "schedule.wav"), "rb") as handle:
        whole = vpr.to_float(handle.readframes(handle.getnframes()))
    for event in ref["events"]:
        seg = whole[event["start_ms"] * RATE // 1000:event["end_ms"] * RATE // 1000]
        assert abs(float(np.abs(seg).max()) - (0.891 if event["label"] in ("clip-01", "clip-03") else 0.282)) < 0.01
    steps = [e["played_dbfs"] for e in ref["events"]]
    assert abs((steps[0] - steps[1]) - 10.0) < 0.3


def test_tc1813_the_evaluator_decodes_only_through_pipes(tmp_path):
    text = (STACK / "voice-listener" / "voice_wake_eval.py").read_text(encoding="utf-8")
    assert "pipe:0" in text and "pipe:1" in text and "-show-text" not in text
    assert vwe.ffmpeg_path_arg("C:/x/ffmpeg.exe", "/mnt/c/Users/a/b.m4a") == "C:\\Users\\a\\b.m4a"
    assert vwe.ffmpeg_path_arg("/usr/bin/ffmpeg", "/mnt/c/Users/a/b.m4a") == "/mnt/c/Users/a/b.m4a"


def test_tc1809_review_fixes_variants_a_missed_schedule_and_the_reference_shape(tmp_path, monkeypatch, capsys):
    """DeepSeek 2026-11-14: gate variants take true/false; 'shipped' and repeated names are refused;
    a capture in which the schedule is not found exits 1 and says so; bands are checked."""
    s = vl.ListenerSettings({}, "livingroom")
    assert vl.probe_variants(s, {}, ["nogate:GATE=false"])["nogate"].gate is False
    for specs in (["shipped:WAKE_MAX_PATHS=8"], ["a:WAKE_MAX_PATHS=8", "a:WAKE_PRIME_MS=0"]):
        with pytest.raises(vl.Invalid):
            vl.probe_variants(s, {}, specs)
    whole, ref = schedule()
    env = probe_env(tmp_path, ENABLED="true", SOURCE="relay", ROOM_AUDIO_RULING="ratified-2026-11-12")
    FakeRelayAudio.capture = (np.random.RandomState(3).randn(20 * RATE) * 0.001).astype(np.float32)
    code, _ = run_probe(tmp_path, monkeypatch, env, json.dumps(ref))
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 1 and out["schedule_found"] is False
    for bad in (dict(ref, bands=[{"0-150": "x"}]), dict(ref, events=[dict(ref["events"][0], played_dbfs="loud")])):
        with pytest.raises(vl.Invalid):
            vl.read_reference(json.dumps(bad))
    code, _ = run_probe(tmp_path, monkeypatch, env, json.dumps(ref), source_wav=str(tmp_path / "missing.wav"))
    assert code == vl.EXIT_REFUSED


def test_tc1808_each_event_is_found_again_when_the_capture_drifts():
    """2026-11-14 on the hub: later events of a schedule fell beside their windows (the relay's audio is not
    sample-locked to MINI-SERV's player). With 0.7 s of extra time before the second event, the second and
    third are still found and their shift is reported."""
    whole, ref = schedule()
    cut = ref["events"][1]["start_ms"] * RATE // 1000 - RATE // 2
    drifted = np.concatenate([whole[:cut], np.zeros(int(0.7 * RATE), np.float32), whole[cut:]])
    got = vpr.analyse_capture(room(drifted, delay=3 * RATE, noise_dbfs=-70), ref)
    shifts = [e["shift_ms"] for e in got["events"]]
    assert abs((shifts[1] - shifts[0]) - 700) <= 40 and abs(shifts[2] - shifts[1]) <= 40, shifts   # relative: the whole-schedule fit may sit on either side
    assert all(e["snr_db"] > 20 for e in got["events"])
    assert all(e["local_correlation"] > 0.5 for e in got["events"])


def test_tc1808_an_event_near_the_capture_s_start_or_cut_off_at_its_end_is_handled():
    whole, ref = schedule()
    early = vpr.analyse_capture(room(whole, delay=RATE // 5, noise_dbfs=-70), ref)     # first search window before 0
    assert early["events"][0]["shift_applied"] and abs(early["events"][0]["shift_ms"]) <= 40
    short = room(whole, delay=RATE, noise_dbfs=-70)[:ref["events"][2]["start_ms"] * RATE // 1000 + RATE // 2]
    cut = vpr.analyse_capture(short, ref)                                                # the last event runs off the end
    assert cut["events"][2]["shift_applied"] is False and len(cut["events"]) == 3


def test_tc1808_each_event_says_where_it_sits_in_the_capture_and_one_cut_off_is_not_counted():
    """2026-11-14: a kept capture is cut offline by each event's place in it; an event the capture does not hold
    whole (the player's last ~10 s were cut on 11-14) is reported as outside and left out of the summary."""
    whole, ref = schedule()
    full = vpr.analyse_capture(room(whole, delay=2 * RATE, noise_dbfs=-70), ref)
    for event, row in zip(ref["events"], full["events"]):
        assert row["in_capture"] is True
        assert abs(row["at_ms"] - (2000 + event["start_ms"] + row["shift_ms"])) <= 1
        assert row["until_ms"] - row["at_ms"] == event["end_ms"] - event["start_ms"]

    class Scorer:
        def run(self, pcm, lead_ms, score=True):
            return {"fired": True, "fires": 1, "fire_ms": 100, "score": 0.5, "epochs": 1}
    short = room(whole, delay=RATE, noise_dbfs=-70)[:ref["events"][2]["start_ms"] * RATE // 1000 + RATE // 2]
    cut = vpr.analyse_capture(short, ref, scorers={"shipped": Scorer()})
    assert [e["in_capture"] for e in cut["events"]] == [True, True, False]
    summary = cut["wake_summary"]["shipped"]
    assert summary["of"] == 1 and summary["fired"] == 1 and summary["outside_capture"] == 1
    assert summary["fires_on_other_events"] == 1                   # the second (other) event, inside: counted
    # Every event outside (a capture that ended before the first event did): no exception, nothing counted
    # (DeepSeek 2026-11-14: the empty summary's guard), and an other event outside fires nothing into the tally.
    stub = room(whole, delay=0, noise_dbfs=-70)[:ref["events"][0]["end_ms"] * RATE // 1000 - RATE // 2]
    none = vpr.analyse_capture(stub, ref, scorers={"shipped": Scorer()})
    assert [e["in_capture"] for e in none["events"]] == [False, False, False]
    summary = none["wake_summary"]["shipped"]
    assert summary["of"] == 0 and summary["fired"] == 0 and summary["outside_capture"] == 2
    assert summary["fires_on_other_events"] == 0


# ── TC-1819 the probe keeps its capture only when asked, in RAM, exactly as heard ──


def test_tc1819_a_keep_path_must_be_new_plain_and_in_memory(tmp_path, monkeypatch):
    root = tmp_path / "root"
    shm = root / "keep"
    shm.mkdir(parents=True)
    (shm / "old.wav").write_bytes(b"x")
    monkeypatch.setattr(vl, "KEEP_AUDIO_ROOTS", (str(root),))
    assert vl.keep_audio_problem(str(shm / "room.wav")) is None
    assert "absolute" in vl.keep_audio_problem("room.wav")
    assert "plain" in vl.keep_audio_problem(str(shm / "room.mp3"))
    assert "plain" in vl.keep_audio_problem(str(shm / ".." / "shm" / ".hidden.wav"))
    assert "memory" in vl.keep_audio_problem(str(tmp_path / "room.wav"))           # the disk: refused
    assert "memory" in vl.keep_audio_problem(str(root / ".." / "room.wav"))        # out by ..
    assert "below" in vl.keep_audio_problem(str(root / "room.wav"))                # the root itself (DeepSeek)
    assert "folder" in vl.keep_audio_problem(str(shm / "missing" / "room.wav"))
    assert "never overwritten" in vl.keep_audio_problem(str(shm / "old.wav"))
    assert vl.KEEP_AUDIO_ROOTS == (str(root),)
    monkeypatch.undo()
    assert vl.KEEP_AUDIO_ROOTS == ("/dev/shm/", "/run/")                            # the hub's: RAM only


def test_tc1819_probe_keeps_the_capture_exactly_as_heard_only_when_asked(tmp_path, monkeypatch, capsys):
    import hashlib
    shm = tmp_path / "shm" / "keep"
    shm.mkdir(parents=True)
    monkeypatch.setattr(vl, "KEEP_AUDIO_ROOTS", (str(shm.parent),))
    whole, ref = schedule()
    FakeRelayAudio.capture = room(whole, delay=2 * RATE)
    env = probe_env(tmp_path, ENABLED="true", SOURCE="relay", ROOM_AUDIO_RULING="ratified-2026-11-12")
    target = shm / "room.wav"
    code, _ = run_probe(tmp_path, monkeypatch, env, json.dumps(ref), keep_audio=str(target))
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 0 and out["schedule_found"] is True
    heard = bytes(vpr.pcm_of(FakeRelayAudio.capture))
    heard = heard[:len(heard) // vg.FRAME_BYTES * vg.FRAME_BYTES]                   # whole frames, as the relay gives
    with wave.open(str(target), "rb") as handle:
        assert (handle.getnchannels(), handle.getsampwidth(), handle.getframerate()) == (1, 2, RATE)
        assert handle.readframes(handle.getnframes()) == heard
    kept = out["kept_audio"]
    assert kept["sha256"] == hashlib.sha256(target.read_bytes()).hexdigest() and kept["bytes"] == target.stat().st_size
    assert kept["sample_rate"] == RATE and kept["channels"] == 1 and kept["path"] == str(target)
    if hasattr(__import__("os"), "fchmod"):
        assert target.stat().st_mode & 0o777 == 0o600
    assert sorted(p.name for p in shm.iterdir()) == ["room.wav"]                   # nothing else written
    # Asked again for the same path: refused before any reader starts, and the kept file is untouched.
    first = hashlib.sha256(target.read_bytes()).hexdigest()
    code, built = run_probe(tmp_path, monkeypatch, env, json.dumps(ref), keep_audio=str(target))
    assert code == vl.EXIT_REFUSED and FakeRelayAudio.made == [] and built == []
    assert hashlib.sha256(target.read_bytes()).hexdigest() == first
    for bad in (str(tmp_path / "disk.wav"), "relative.wav"):
        code, built = run_probe(tmp_path, monkeypatch, env, json.dumps(ref), keep_audio=bad)
        assert code == vl.EXIT_REFUSED and FakeRelayAudio.made == [] and built == [], bad
    assert not (tmp_path / "disk.wav").exists()
    # Not asked: the writer is never called, no kept_audio in the result and nothing written (TC-1809's rule stands).
    capsys.readouterr()
    calls = []
    monkeypatch.setattr(vl, "write_kept_audio", lambda *a: calls.append(a))
    code, _ = run_probe(tmp_path, monkeypatch, env, json.dumps(ref))
    assert calls == []
    assert code == 0 and "kept_audio" not in json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert sorted(p.name for p in shm.iterdir()) == ["room.wav"]


def test_tc1819_a_failed_keep_leaves_no_file_and_the_numbers_still_follow(tmp_path, monkeypatch, capsys):
    shm = tmp_path / "shm" / "keep"
    shm.mkdir(parents=True)
    monkeypatch.setattr(vl, "KEEP_AUDIO_ROOTS", (str(shm.parent),))

    def broken(path, pcm):
        open(path, "wb").close()
        import os
        os.unlink(path)
        raise OSError("disk full")
    monkeypatch.setattr(vl, "write_kept_audio", broken)
    whole, ref = schedule()
    FakeRelayAudio.capture = room(whole, delay=2 * RATE)
    env = probe_env(tmp_path, ENABLED="true", SOURCE="relay", ROOM_AUDIO_RULING="ratified-2026-11-12")
    code, _ = run_probe(tmp_path, monkeypatch, env, json.dumps(ref), keep_audio=str(shm / "room.wav"))
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 0 and out["kept_audio"] == {"path": str(shm / "room.wav"), "error": "OSError"}
    assert len(out["events"]) == 3 and list(shm.iterdir()) == []


def test_tc1819_write_kept_audio_removes_a_partial_file(tmp_path, monkeypatch):
    """A failure while writing or while reading the file back for its hash leaves no file (DeepSeek 2026-11-14:
    kept means written and verified), and keep_capture reports any failure, MemoryError included, without raising."""
    target = tmp_path / "room.wav"

    class Boom(Exception):
        pass

    def fail(*_a, **_k):
        raise Boom()
    with monkeypatch.context() as m:
        m.setattr(vl.os, "fsync", fail)
        with pytest.raises(Boom):
            vl.write_kept_audio(str(target), bytearray(vg.FRAME_BYTES))
    assert not target.exists()
    with monkeypatch.context() as m:
        m.setattr(vl.os.path, "getsize", fail)                 # after the write: the size read fails
        with pytest.raises(Boom):
            vl.write_kept_audio(str(target), bytearray(vg.FRAME_BYTES))
    assert not target.exists()
    real_open = open

    def open_fails_on_read(path, mode="r", *a, **k):
        if mode == "rb":
            raise Boom()
        return real_open(path, mode, *a, **k)
    with monkeypatch.context() as m:
        m.setattr(vl, "open", open_fails_on_read, raising=False)   # after the write: the hash read fails
        with pytest.raises(Boom):
            vl.write_kept_audio(str(target), bytearray(vg.FRAME_BYTES))
    assert not target.exists()
    monkeypatch.setattr(vl.mc, "log", lambda *a, **k: None)

    def oom(path, pcm):
        raise MemoryError()
    monkeypatch.setattr(vl, "write_kept_audio", oom)
    assert vl.keep_capture(str(target), bytearray(4), "livingroom") == {"path": str(target), "error": "MemoryError"}


def test_tc1819_the_command_line_passes_keep_audio_through(tmp_path, monkeypatch, capsys):
    shm = tmp_path / "shm" / "keep"
    shm.mkdir(parents=True)
    monkeypatch.setattr(vl, "KEEP_AUDIO_ROOTS", (str(shm.parent),))
    whole, ref = schedule()
    FakeRelayAudio.capture = room(whole, delay=2 * RATE)
    FakeRelayAudio.made = []
    monkeypatch.setattr(vl, "RelayAudio", FakeRelayAudio)
    monkeypatch.setattr(vl.camera_relay, "CameraRelaySettings", lambda path, camera: object())
    monkeypatch.setattr(vl.mc, "log", lambda *a, **k: None)
    monkeypatch.setattr(vl, "build_probe_scorers", lambda settings, work: {})
    monkeypatch.setattr(vl, "BATCH_SEC", 0.0)
    env = probe_env(tmp_path, ENABLED="true", SOURCE="relay", ROOM_AUDIO_RULING="ratified-2026-11-12")
    (tmp_path / "ref.json").write_text(json.dumps(ref), encoding="utf-8")
    code = vl.main(["--env-file", env, "--camera", "livingroom", "probe", "--reference", str(tmp_path / "ref.json"),
                    "--seconds", "30", "--keep-audio", str(shm / "room.wav")])
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 0 and out["kept_audio"]["path"] == str(shm / "room.wav") and (shm / "room.wav").exists()


def test_tc1813_a_jittered_schedule_has_no_alias_one_clip_off(tmp_path):
    """2026-11-14: twenty look-alike clips 8 s apart were placed two clips late (the capture had started after the
    schedule, and a fixed pitch correlates almost as well one or two clips off). With jittered gaps the true place
    stands clear of its one- and two-pitch aliases by the hub's own statistic (voice_probe.align), the layout is the same every time,
    and without jitter the pitch is fixed as before. The reference still agrees with the WAV."""
    src = tmp_path / "in"
    src.mkdir()
    for i in range(12):
        write_wav(src / ("c%02d.wav" % i), burst(1.0, 500.0, seed=0))         # all alike
    files = vwe.gather([str(src)])

    def starts_of(out, **kw):
        vwe.make_schedule(files, str(out), None, gap_sec=3.0, **kw)
        ref = vl.read_reference((out / "reference.json").read_text(encoding="utf-8"))
        return ref, [e["start_ms"] for e in ref["events"]]
    fixed_ref, fixed = starts_of(tmp_path / "fixed")
    assert {b - a - 1000 for a, b in zip(fixed, fixed[1:])} == {3000}                  # default: the old fixed pitch
    ref, starts = starts_of(tmp_path / "out", gap_jitter_sec=2.0)
    assert starts_of(tmp_path / "again", gap_jitter_sec=2.0)[1] == starts                # seeded: the same layout
    gaps = [b - a - 1000 for a, b in zip(starts, starts[1:])]
    assert all(2900 <= g <= 5100 for g in gaps) and max(gaps) - min(gaps) > 500, gaps
    with wave.open(str(tmp_path / "out" / "schedule.wav"), "rb") as handle:
        whole = vpr.to_float(handle.readframes(handle.getnframes()))
    for event in ref["events"]:
        seg = whole[event["start_ms"] * RATE // 1000:event["end_ms"] * RATE // 1000]
        assert float(np.abs(seg).max()) > 0.8

    def alias_margin(x, ref_):
        env = np.asarray(ref_["envelope"])
        cap = vpr.envelope(room(x, delay=5 * RATE, noise_dbfs=-70, total=len(x) + 20 * RATE))
        lag, corr = vpr.align(cap, env)
        pitch = int(np.mean(np.diff([e["start_ms"] for e in ref_["events"]]))) // vpr.ENV_MS
        aliases = []
        for shift in (pitch, 2 * pitch):
            seg = cap[lag + shift:lag + shift + len(env)]
            assert len(seg) == len(env)
            aliases.append(vpr.align(seg, env)[1])                  # the hub's statistic at that one lag
        return lag, corr, max(aliases)
    lag, corr, alias = alias_margin(whole, ref)
    assert abs(lag * vpr.ENV_MS - 5000) <= 40 and corr > 0.8 and alias < corr - 0.3, (corr, alias)
    with wave.open(str(tmp_path / "fixed" / "schedule.wav"), "rb") as handle:
        flat = vpr.to_float(handle.readframes(handle.getnframes()))
    _, fcorr, falias = alias_margin(flat, fixed_ref)
    assert falias > fcorr - 0.15, (fcorr, falias)                   # the fixed pitch's alias is nearly as good
