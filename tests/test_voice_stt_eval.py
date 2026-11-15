"""The speech-to-text-as-wake exploration tools (voice_stt_eval.py, voice_stt_evalset.py), dev PC only.

What runs here, with numpy and no engine: the wake-phrase matcher (strict, fuzzy, the merged "hebruno" a streaming
transducer writes, the near-miss that must not wake), the command-word recall, the dev-only variant learning, the
hub gate's segmentation of a made-up recording, shard selection, the scorer on hand-made rows, and the evaluation
set's freeze and verify. The engines (sherpa-onnx models) are exercised by the runs recorded in HomeHub
docs/VOICE_STT_WAKE_BASELINE_2026-11-14.md. Implements: SR-178.
"""

from __future__ import annotations

import json
import sys
import wave
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "stack" / "voice-listener"))
import voice_gate as vg  # noqa: E402
import voice_stt_eval as se  # noqa: E402
import voice_stt_evalset as ev  # noqa: E402


def words(text):
    return se.normalise(text)


def test_strict_matcher_needs_hey_then_bruno_near_the_start():
    m = se.Matcher("strict")
    assert m.find(words("Hey Bruno, show games.")) == 2
    assert m.find(words("hey bruno")) == 2
    assert m.find(words("Bruno is a good name for a dog.")) is None
    assert m.find(words("Hey, brown cow, show games.")) is None
    assert m.find(words("so I said to her and him hey bruno")) is None      # beyond the window (6 words)
    assert m.find(words("Hay Bruno open music")) == 2
    assert m.find([]) is None


def test_fuzzy_matcher_takes_mishearings_but_not_the_near_misses():
    m = se.Matcher("fuzzy")
    assert m.find(words("Hey Bruna show games")) == 2               # one edit
    assert m.find(words("hey brew no show games")) is None         # two words run together: only once learned on dev
    assert se.Matcher("strict", names=["brewno"]).find(words("hey brew no show games")) == 3
    assert m.find(words("HEBRUNO SHOW THE PIANO")) == 1             # hey and the name as one word
    assert m.find(words("YBRUNO SHOWED THE PIANO")) == 1
    assert m.find(words("Hey buddy, show the piano.")) is None
    assert m.find(words("A bruised banana is fine.")) is None
    assert m.find(words("Hey bro, no games today.")) is None
    assert se.Matcher("strict").find(words("HEBRUNO SHOW")) is None


def test_learned_names_and_hey_words_extend_the_matcher():
    m = se.Matcher("strict", names=["brunos"], hey_words=["dave"])
    assert m.find(words("Dave Brunos start the piano")) == 2


def test_command_recall_counts_words_and_order():
    assert se.command_recall("show the piano", words("show the piano")) == (1.0, True)
    assert se.command_recall("show the piano", words("show piano")) == (pytest.approx(2 / 3), False)
    assert se.command_recall("show the piano", words("piano the show")) == (1.0, False)
    assert se.command_recall("", []) == (1.0, True)


def test_wake_of_gathers_the_command_from_later_segments():
    segs = [{"text": "Hey Bruno"}, {"text": "show games"}]
    k, rest = se.wake_of(segs, se.Matcher("strict"))
    assert k == 0 and rest == ["show", "games"]
    assert se.wake_of([{"text": "show games"}], se.Matcher("strict")) is None


def test_variants_come_from_dev_misses_and_never_from_a_dev_negative_opening():
    positive = [[{"text": "Hey Brunos show games"}], [{"text": "hey brunos open music"}],
                [{"text": "Hey Bruno show"}]]                          # the last one is already heard
    negative = [[{"text": "Hey buddy show the piano"}]]
    got = se.learn_variants(positive, negative, min_clips=2)
    assert got["names"] == []          # "brunos" is one edit from bruno: the fuzzy matcher already takes it
    positive = [[{"text": "Hey Bruners show games"}], [{"text": "hey bruners open music"}]]
    assert "bruners" in se.learn_variants(positive, negative, min_clips=2)["names"]
    assert se.learn_variants(positive, negative)["names"] == []        # the default wants three clips
    negative = [[{"text": "Bruners are a kind of shoe"}]]
    assert "bruners" not in se.learn_variants(positive, negative, min_clips=2)["names"]
    assert se.learn_variants(positive[:1], [], min_clips=2)["names"] == []          # one clip is not enough


def burst(seconds, dbfs=-20.0, seed=1):
    rng = np.random.RandomState(seed)
    return (rng.randn(int(seconds * vg.SAMPLE_RATE)) * 10 ** (dbfs / 20.0) * 32768).astype("<i2").tobytes()


def hiss(seconds):
    return (np.random.RandomState(2).randn(int(seconds * vg.SAMPLE_RATE)) * 10 ** (-65 / 20.0) * 32768).astype("<i2").tobytes()


def test_gate_segments_cut_one_segment_around_a_burst_with_its_pre_roll_and_hang():
    pcm = hiss(2.0) + burst(1.0) + hiss(4.0)
    segs = se.gate_segments(pcm, pre_roll_ms=1000, hang_ms=1200)
    assert len(segs) == 1
    start_ms, audio = segs[0]
    seconds = len(audio) / 32000.0
    assert 3.0 <= seconds <= 3.6            # 1 s pre-roll + 1 s burst + 1.2 s hang
    assert 1000 <= start_ms <= 1400
    assert se.gate_segments(hiss(5.0)) == []


def test_gate_segments_two_bursts_far_apart_are_two_segments_and_a_long_one_is_cut():
    pcm = hiss(2.0) + burst(1.0) + hiss(4.0) + burst(1.0, seed=3) + hiss(3.0)
    assert len(se.gate_segments(pcm)) == 2
    pulses = b"".join(burst(0.3, seed=k) + hiss(0.2) for k in range(30))        # 15 s that keep the gate open
    segs = se.gate_segments(hiss(2.0) + pulses + hiss(3.0), max_sec=5.0)
    assert len(segs) >= 3 and all(len(a) / 32000.0 <= 5.2 for _, a in segs)


def test_shard_of_covers_everything_once():
    items = list(range(10))
    got = sorted(x for i in range(3) for x in se.shard_of(items, "%d/3" % i))
    assert got == items


def row(file, channel, texts, audio_s=8.0):
    return {"file": file, "channel": channel, "engine": "x", "audio_s": audio_s,
            "segments": [{"start_ms": 0, "dur_ms": 3000, "text": t, "decode_s": 0.1} for t in texts]}


def test_score_counts_hits_by_voice_false_wakes_and_per_hour():
    by_file = {
        "a": {"file": "a", "split": "test", "kind": "positive", "voice": "mark", "request": "show games", "form": "pause"},
        "b": {"file": "b", "split": "test", "kind": "positive", "voice": "piper", "request": "show games", "form": "pause"},
        "n": {"file": "n", "split": "test", "kind": "negative", "voice": "mark", "request": "", "form": "nowake"},
        "s": {"file": "s", "split": "test", "kind": "negative", "voice": "program-stream", "request": "", "form": "stream"},
    }
    rows = [row("a", "room", ["Hey Bruno, show games."]), row("b", "room", ["Hey Bruna show"]),
            row("n", "room", ["Bruno is a good name"]),
            row("s", "room", ["hey bruno", "something else", "hay bruno"], audio_s=1800.0)]
    out = se.score_engine(rows, by_file, False, se.Matcher("strict"))["test"]["room"]
    assert out["hit"] == "1/2" and out["voices"] == {"mark": "1/1", "piper": "0/1"}
    assert out["neg_clip_false_wakes"] == "0/1"
    assert out["stream_false_wakes"] == 2 and out["false_wakes_per_hour"] == 4.0
    assert out["command_exact"] == "1/1"
    fuzzy = se.score_engine(rows, by_file, False, se.Matcher("fuzzy"))["test"]["room"]
    assert fuzzy["hit"] == "2/2"


def test_hey_words_a_transducer_drops_are_learned_on_dev():
    positive = [[{"text": "Y BRUNO SHOW MOVIES"}], [{"text": "Y BRUNO OPEN MUSIC"}]]
    negative = [[{"text": "Hey buddy show the piano"}]]
    got = se.learn_variants(positive, negative, min_clips=2)
    assert got["hey"] == ["y"] and got["names"] == []
    assert se.Matcher("strict", hey_words=got["hey"]).find(words("Y BRUNO SHOW")) == 2
    assert se.learn_variants(positive, [[{"text": "Y bruno was here"}]], min_clips=2)["hey"] == []     # a dev negative does it too


def test_matcher_is_chosen_on_dev_only_and_two_dev_false_wakes_disqualify():
    by_file = {"p%d" % i: {"file": "p%d" % i, "split": "dev", "kind": "positive", "voice": "david", "request": "x", "form": "pause"}
               for i in range(3)}
    by_file["t"] = {"file": "t", "split": "test", "kind": "positive", "voice": "mark", "request": "x", "form": "pause"}
    for k in ("n", "n2"):
        by_file[k] = {"file": k, "split": "dev", "kind": "negative", "voice": "david", "request": "", "form": "nowake"}
    rows = [row("p0", "room", ["hey bruno"]), row("p1", "room", ["hey bruna"]), row("p2", "room", ["hey bruna"]),
            row("t", "room", ["hey bruno"]), row("n", "room", ["hey bruna"]), row("n2", "room", ["hey bruna"])]
    name, _, detail = se.choose_matcher(rows, by_file)
    assert name == "strict"                                   # fuzzy woke two dev negatives
    assert detail["fuzzy"]["dev_false_wakes"] == 2
    rows[-1] = row("n2", "room", ["hey buddy"])
    assert se.choose_matcher(rows, by_file)[0] == "fuzzy"     # one is within the allowance


def test_evalset_refuses_a_checkout_and_verify_catches_an_edited_clip(tmp_path):
    (tmp_path / ".git").mkdir()
    assert ev.inside_checkout(str(tmp_path / "x")) == str(tmp_path)
    ev.write_wav(str(tmp_path / "clips" / "a.wav"), np.zeros(1600, dtype="float32"))
    path = tmp_path / "clips" / "a.wav"
    manifest = {"clips": [{"file": "clips/a.wav", "sha256": ev.sha256_of(str(path))}]}
    (tmp_path / "eval.json").write_text(json.dumps(manifest), encoding="utf-8")

    class A:
        out = str(tmp_path)
    assert ev.verify(A) == 0
    ev.write_wav(str(path), np.ones(1600, dtype="float32") * 0.1)
    assert ev.verify(A) == 1


def test_streams_are_seeded_and_built_from_the_negatives_only(tmp_path):
    for n in ("one", "two"):
        ev.write_wav(str(tmp_path / "clips" / (n + ".wav")), (np.random.RandomState(4).randn(16000) * 0.1).astype("float32"))
    ev.write_wav(str(tmp_path / "clips" / "music.wav"), (np.random.RandomState(5).randn(16000) * 0.1).astype("float32"))
    info = ev.build_streams(str(tmp_path), {"dev": ["clips/one.wav", "clips/two.wav"]}, "clips/music.wav")
    first = ev.sha256_of(str(tmp_path / info["dev"]["file"]))
    ev.build_streams(str(tmp_path), {"dev": ["clips/one.wav", "clips/two.wav"]}, "clips/music.wav")
    assert ev.sha256_of(str(tmp_path / info["dev"]["file"])) == first
    with wave.open(str(tmp_path / info["dev"]["file"])) as w:
        assert w.getframerate() == 16000 and w.getnchannels() == 1


def test_one_clip_heard_through_five_channels_counts_once_for_variants():
    positive = [[{"text": "Hey Bruners show games"}]] * 5          # five rows of ONE clip
    assert se.learn_variants(positive, [], min_clips=3, clip_ids=["a"] * 5)["names"] == []
    assert "bruners" in se.learn_variants(positive, [], min_clips=3, clip_ids=list("abcde"))["names"]


def test_verify_also_catches_an_edited_label_file(tmp_path):
    ev.write_wav(str(tmp_path / "clips" / "a.wav"), np.zeros(1600, dtype="float32"))
    path = tmp_path / "eval.json"
    path.write_text(json.dumps({"clips": [{"file": "clips/a.wav", "sha256": ev.sha256_of(str(tmp_path / "clips" / "a.wav"))}]}),
                    encoding="utf-8")
    (tmp_path / "READY.txt").write_text("eval.json sha256 %s\n" % ev.sha256_of(str(path)), encoding="utf-8")

    class A:
        out = str(tmp_path)
    assert ev.verify(A) == 0
    path.write_text(json.dumps({"clips": [{"file": "clips/a.wav", "sha256": ev.sha256_of(str(tmp_path / "clips" / "a.wav")),
                                           "split": "dev"}]}), encoding="utf-8")
    assert ev.verify(A) == 1
    (tmp_path / "clips" / "a.wav").unlink()
    assert ev.verify(A) == 1
