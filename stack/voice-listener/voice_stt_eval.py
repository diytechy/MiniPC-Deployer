#!/usr/bin/env python3
"""voice_stt_eval.py - can speech-to-text be the wake word? (DEV PC EXPLORATION TOOL, never shipped).

The question (HomeHub docs/VOICE_STT_WAKE_BASELINE_2026-11-14.md): is "Bruno" found in a transcript of each speech
segment as robust in the living room's echo as the shipped keyword spotter, and at what CPU cost?

The pipeline under test is the hub's own: voice_gate.ActivityGate cuts the audio into speech segments (the pre-roll
and hang are knobs; defaults here are the proposed 1000 ms pre-roll and the shipped 1200 ms hang), each segment is
transcribed by the candidate, and a matcher decides "wake" when it finds "hey Bruno" in the text. Everything runs on
SYNTHETIC audio (voice_stt_evalset.py's frozen set), through voice_wake_eval.py's own channel model.

Subcommands (WSL, with the pinned sherpa_onnx 2.0.1 and numpy on PYTHONPATH):

    channels  render every clip of the set through the channels once, to WAVs (so every candidate hears
              identical audio):          channels --eval DIR --out DIR --channel clean,room,... [--shard i/n]
    run       one candidate over the rendered audio:  run --engine NAME --audio DIR --eval DIR --out FILE.jsonl
              [--split dev,test] [--channel ...] [--threads 1] [--shard i/n]
    bench     the candidate's cost: seconds per segment and real-time factor at 1 and 2 threads, peak memory
    score     score.py-style tables from the run files (see `score --help`)

Candidates (`--engine`): moonshine-tiny, moonshine-base, whisper-tiny, whisper-base, whisper-small (int8),
zip20m, zip0626, kroko (streaming zipformer transducers; a `+hw2.0` suffix adds the hotwords "HEY BRUNO" and
"BRUNO" at that score, with modified beam search), kws-shipped and kws-proposed (the hub's keyword spotter through
voice_wake_eval.Evaluator at the shipped settings and at GATE_PRE_ROLL_MS=1000 + WAKE_MAX_PATHS=8).
Transcripts of the room are kept in the results folder on the household's own machine (the Owner's ruling of
2026-11-14); nothing is written inside a repository. Python 3.8-compatible. Implements: SR-178.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from typing import Dict, List, Optional, Sequence, Tuple

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import voice_gate as vg  # noqa: E402
import voice_probe as vpr  # noqa: E402
import voice_wake_eval as vwe  # noqa: E402

DEFAULT_CHANNELS = ("clean", "room", "camera", "camera-far", "reverb07")
HOTWORDS = ("▁HE Y ▁B RU N O", "▁B RU N O")      # the model's own BPE spelling (sentencepiece of its bpe.model)
MAX_SEGMENT_SEC = 20.0
DEV_FALSE_WAKES_ALLOWED = 1     # of ~735 dev negative clip-channel rows and 19 minutes of dev program audio


# ── matching (pure: tested without any model) ────────────────────────────────

HEY_LIKE = {"hey", "hay", "hi", "hei", "ay", "a", "he", "hate", "okay", "ok", "hello", "yo"}
BRUNO = "bruno"


def normalise(text: str) -> List[str]:
    """Lower-case words, punctuation gone, apostrophes dropped."""
    return re.findall(r"[a-z0-9]+", text.lower().replace("'", ""))


def edit_distance(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


class Matcher:
    """Finds the wake phrase in a transcript.

    "strict": a hey-like word (HEY_LIKE plus `hey_words`) directly before the word "bruno" or a word in `names`.
    "fuzzy":  the same, and the name may also be any word of 4+ letters within `max_edit` edits of "bruno", (two words run together,
              "brew no", only when the dev-learned `names` hold the joined form: "bro no" is one edit from "bruno"
              and is the near-miss phrase "Hey bro, no games today."), or hey and the name written as one word ("hebruno", within 2 edits of
              "heybruno" or ending in "bruno": the streaming transducers write it so).
    The phrase must sit in the first `window` words of the segment: a person says it first, and "Bruno is a good name
    for a dog", or "bruno" alone, is not a wake."""

    def __init__(self, mode: str = "strict", names: Sequence[str] = (), hey_words: Sequence[str] = (),
                 max_edit: int = 1, window: int = 6):
        self.mode, self.max_edit, self.window = mode, max_edit, window
        self.names = set(names) | {BRUNO}
        self.hey = set(HEY_LIKE) | set(hey_words)

    def is_name(self, word: str) -> bool:
        if word in self.names:
            return True
        return self.mode == "fuzzy" and len(word) >= 4 and edit_distance(word, BRUNO) <= self.max_edit

    def is_merged(self, word: str) -> bool:
        return self.mode == "fuzzy" and len(word) >= 6 and (word.endswith(BRUNO) or edit_distance(word, "heybruno") <= 2)

    def find(self, words: Sequence[str]) -> Optional[int]:
        """The index just after the wake phrase, or None."""
        for i in range(min(len(words), self.window)):
            if self.is_merged(words[i]):
                return i + 1
            if words[i] not in self.hey:
                continue
            if i + 1 < len(words) and self.is_name(words[i + 1]):
                return i + 2
            if i + 2 < len(words) and words[i + 1] + words[i + 2] in self.names:     # "brew no": learned on dev only
                return i + 3
        return None


def command_recall(request: str, rest: Sequence[str]) -> Tuple[float, bool]:
    """(share of the request's words found in what followed the wake phrase, all of them found in order)."""
    want = normalise(request)
    if not want:
        return 1.0, True
    pool = list(rest)
    found = 0
    for w in want:
        if w in pool:
            pool.remove(w)
            found += 1
    pos, ordered = 0, True
    for w in want:
        try:
            pos = list(rest).index(w, pos) + 1
        except ValueError:
            ordered = False
            break
    return found / float(len(want)), ordered


def wake_of(segments: Sequence[Dict[str, object]], matcher: Matcher) -> Optional[Tuple[int, List[str]]]:
    """(index of the first segment that wakes, the words after the phrase there and in every later segment), or None."""
    for k, seg in enumerate(segments):
        words = normalise(str(seg.get("text", "")))
        at = matcher.find(words)
        if at is not None:
            rest = list(words[at:])
            for later in segments[k + 1:]:
                rest += normalise(str(later.get("text", "")))
            return k, rest
    return None


def learn_variants(dev_positive: Sequence[Sequence[Dict[str, object]]],
                   dev_negative: Sequence[Sequence[Dict[str, object]]], min_clips: int = 3,
                   edits: int = 3, clip_ids: Optional[Sequence[str]] = None) -> Dict[str, List[str]]:
    """The variant list, from the DEV split only (each argument: one list of segments per recording; `clip_ids`, aligned
    with dev_positive, names the clip each came from so that one clip heard through five channels counts once). In every dev positive
    the fuzzy matcher still misses, each opening word (the first five) that looks like the name (within `edits` edits
    of "bruno", 3+ letters; "bruno" itself counts) is a name candidate, the word before it a hey candidate (4 letters
    at most: "Y BRUNO", "aim though"), and a hey word with the next two words run together within `edits - 1` edits
    of "bruno" a joined name ("brewno"). A candidate is kept when it comes from at least `min_clips` clips and is not
    what a dev negative does already: a name never opens a dev negative, a hey word never stands before a name-like
    word there (4+ letters, within `edits - 1` edits)."""
    base = Matcher("fuzzy")
    openings = set()
    before_name = set()
    for segs in dev_negative:
        for seg in segs:
            ws = normalise(str(seg.get("text", "")))
            openings.update(ws[:6])
            for i in range(len(ws) - 1):
                if len(ws[i + 1]) >= 4 and edit_distance(ws[i + 1], BRUNO) <= edits - 1:
                    before_name.add(ws[i])
    names, heys = {}, {}   # type: Dict[str, set], Dict[str, set]
    for k, segs in enumerate(dev_positive):
        n = clip_ids[k] if clip_ids is not None else k
        if not segs or wake_of(segs, base) is not None:
            continue
        for seg in segs:
            words = normalise(str(seg.get("text", "")))[:5]
            for i, w in enumerate(words):
                if len(w) >= 3 and edit_distance(w, BRUNO) <= edits:
                    if w != BRUNO and len(w) >= 4:
                        names.setdefault(w, set()).add(n)
                    if i > 0 and words[i - 1] not in HEY_LIKE:
                        heys.setdefault(words[i - 1], set()).add(n)
                if i + 1 < len(words) and i > 0 and words[i - 1] in HEY_LIKE and edit_distance(w + words[i + 1], BRUNO) <= edits - 1                         and w + words[i + 1] != BRUNO:
                    names.setdefault(w + words[i + 1], set()).add(n)
    return {"names": sorted(w for w, c in names.items() if len(c) >= min_clips and w not in openings),
            "hey": sorted(w for w, c in heys.items() if len(c) >= min_clips and w not in before_name and len(w) <= 4)}


# ── segmentation (the hub's gate) ────────────────────────────────────────────


def gate_segments(pcm: bytes, pre_roll_ms: int = 1000, hang_ms: int = 1200, min_dbfs: float = -50.0,
                  over_db: float = 8.0, max_sec: float = MAX_SEGMENT_SEC) -> List[Tuple[int, bytes]]:
    """What the hub's ActivityGate hands on, cut into segments: (start_ms, 16 kHz mono s16 bytes). A segment runs from
    the gate's opening (with its pre-roll) to its closing; one that would pass `max_sec` is cut there and the next
    one starts at once."""
    gate = vg.ActivityGate(min_dbfs, over_db, 2, 3, hang_ms, pre_roll_ms, vg.NoiseFloor(1.0, 10.0), True)
    out, cur, start = [], bytearray(), 0
    cap = int(max_sec * vg.SAMPLE_RATE) * vg.SAMPLE_BYTES
    for at in range(0, len(pcm) - vg.FRAME_BYTES + 1, vg.FRAME_BYTES):
        frame = pcm[at:at + vg.FRAME_BYTES]
        now = int(1000.0 * (at // vg.SAMPLE_BYTES) / vg.SAMPLE_RATE)
        frames, event = gate.feed(frame, vg.frame_rms(frame), now)
        if frames and not cur:
            start = max(0, now - int(vg.ms_for(sum(len(f) for f in frames))) + vg.FRAME_MS)
        for f in frames:
            cur.extend(f)
        if len(cur) >= cap:
            out.append((start, bytes(cur)))
            cur, start = bytearray(), now
        if event == "closed" and cur:
            out.append((start, bytes(cur)))
            cur = bytearray()
    if cur:
        out.append((start, bytes(cur)))
    return out


# ── candidates ───────────────────────────────────────────────────────────────

MODEL_DIRS = {
    "moonshine-tiny": "sherpa-onnx-moonshine-tiny-en-quantized-2026-02-27",
    "moonshine-base": "sherpa-onnx-moonshine-base-en-quantized-2026-02-27",
    "whisper-tiny": "sherpa-onnx-whisper-tiny.en",
    "whisper-base": "sherpa-onnx-whisper-base.en",
    "whisper-small": "sherpa-onnx-whisper-small.en",
    "zip20m": "sherpa-onnx-streaming-zipformer-en-20M-2023-02-17",
    "zip0626": "sherpa-onnx-streaming-zipformer-en-2023-06-26",
    "kroko": "sherpa-onnx-streaming-zipformer-en-kroko-2025-08-06",
}


def find_model(name: str, roots: Sequence[str]) -> str:
    for root in roots:
        path = os.path.join(root, MODEL_DIRS[name])
        if os.path.isdir(path):
            return path
    raise RuntimeError("model folder %s not found under %s" % (MODEL_DIRS[name], ", ".join(roots)))


class Candidate(object):
    """One speech-to-text candidate behind transcribe(pcm_bytes) -> str."""

    def __init__(self, spec: str, roots: Sequence[str], threads: int, work: str):
        import numpy as np
        import sherpa_onnx
        self.np, self.spec, self.streaming = np, spec, False
        base, _, hw = spec.partition("+hw")
        d = find_model(base, roots)
        self.base = base
        if base.startswith("moonshine"):
            self.rec = sherpa_onnx.OfflineRecognizer.from_moonshine_v2(
                encoder=os.path.join(d, "encoder_model.ort"), decoder=os.path.join(d, "decoder_model_merged.ort"),
                tokens=os.path.join(d, "tokens.txt"), num_threads=threads)
        elif base.startswith("whisper"):
            size = base.split("-")[1] + ".en"
            self.rec = sherpa_onnx.OfflineRecognizer.from_whisper(
                encoder=os.path.join(d, size + "-encoder.int8.onnx"), decoder=os.path.join(d, size + "-decoder.int8.onnx"),
                tokens=os.path.join(d, size + "-tokens.txt"), language="en", task="transcribe", num_threads=threads)
        else:
            self.streaming = True
            hot = os.path.join(work, "hotwords-%s.txt" % hashlib.sha1(spec.encode()).hexdigest()[:8])
            kw = {}
            if hw:
                os.makedirs(work, exist_ok=True)
                with open(hot, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write("\n".join(HOTWORDS) + "\n")
                kw = dict(decoding_method="modified_beam_search", hotwords_file=hot, hotwords_score=float(hw),
                          max_active_paths=4, modeling_unit="bpe", bpe_vocab=os.path.join(d, "bpe.vocab"))
            if base == "kroko":
                files = dict(encoder=os.path.join(d, "encoder.onnx"), decoder=os.path.join(d, "decoder.onnx"),
                             joiner=os.path.join(d, "joiner.onnx"))
            else:
                tag = "epoch-99-avg-1" + ("-chunk-16-left-128" if base == "zip0626" else "")
                files = {k: os.path.join(d, "%s-%s.int8.onnx" % (k, tag)) for k in ("encoder", "decoder", "joiner")}
            self.rec = sherpa_onnx.OnlineRecognizer.from_transducer(tokens=os.path.join(d, "tokens.txt"),
                                                                     num_threads=threads, **dict(files, **kw))

    def transcribe(self, pcm: bytes) -> str:
        np = self.np
        x = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / vg.FULL_SCALE
        if self.streaming:
            s = self.rec.create_stream()
            s.accept_waveform(vg.SAMPLE_RATE, x)
            s.accept_waveform(vg.SAMPLE_RATE, np.zeros(int(0.66 * vg.SAMPLE_RATE), dtype=np.float32))
            s.input_finished()
            while self.rec.is_ready(s):
                self.rec.decode_stream(s)
            r = self.rec.get_result(s)
            return str(getattr(r, "text", r) or "").strip()
        s = self.rec.create_stream()
        s.accept_waveform(vg.SAMPLE_RATE, x)
        self.rec.decode_stream(s)
        return str(s.result.text or "").strip()


# ── files ────────────────────────────────────────────────────────────────────


def load_eval(eval_dir: str) -> List[Dict[str, object]]:
    with open(os.path.join(eval_dir, "eval.json"), encoding="utf-8") as handle:
        return json.load(handle)["clips"]


def audio_path(audio_dir: str, channel: str, file: str) -> str:
    return os.path.join(audio_dir, channel, file.replace("/", "__"))


def shard_of(items: Sequence, spec: str) -> List:
    i, _, n = spec.partition("/")
    return [x for k, x in enumerate(items) if k % int(n or 1) == int(i or 0)]


def aac_in_chunks(pcm: bytes, kbps: int, ffmpeg: str, chunk_sec: float = 30.0, _round_trip=vwe.aac_round_trip) -> bytes:
    """The AAC round trip of voice_wake_eval, 30 s at a time: ten minutes in one ffmpeg call through a pipe timed out
    (120 s) on the dev PC. Each chunk is coded on its own, so the codec restarts every 30 s (a transient there, in
    audio the false-wake streams hold only as program material)."""
    size = int(chunk_sec * vg.SAMPLE_RATE) * vg.SAMPLE_BYTES
    if len(pcm) <= size:
        return _round_trip(pcm, kbps, ffmpeg)
    return b"".join(_round_trip(pcm[i:i + size], kbps, ffmpeg) for i in range(0, len(pcm), size))


def cmd_channels(a) -> int:
    vwe.aac_round_trip = aac_in_chunks
    ffmpeg = vwe.find_ffmpeg(a.ffmpeg)
    clips = shard_of(load_eval(a.eval), a.shard)
    channels = [c for c in a.channel.split(",") if c]
    babble = []   # type: List[bytes]
    for c in clips:
        pcm = vwe.pad(vwe.decode(os.path.join(a.eval, c["file"]), ffmpeg))
        for ch in channels:
            dst = audio_path(a.out, ch, c["file"])
            if os.path.exists(dst):
                continue
            heard = pcm if ch == "clean" else vwe.simulate(pcm, vwe.channel_spec(ch), ffmpeg, babble)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            import wave
            with wave.open(dst, "wb") as handle:
                handle.setnchannels(1)
                handle.setsampwidth(2)
                handle.setframerate(vg.SAMPLE_RATE)
                handle.writeframes(heard)
    print(json.dumps({"clips": len(clips), "channels": channels}))
    return 0


def read_pcm(path: str) -> bytes:
    import wave
    with wave.open(path, "rb") as handle:
        return handle.readframes(handle.getnframes())


def cmd_run(a) -> int:
    clips = [c for c in load_eval(a.eval) if c["split"] in a.split.split(",")]
    if a.only_streams:
        clips = [c for c in clips if c["form"] == "stream"]
    elif not a.with_streams:
        clips = [c for c in clips if c["form"] != "stream"]
    clips = shard_of(clips, a.shard)
    channels = [c for c in a.channel.split(",") if c]
    work = a.work or os.path.join(os.path.dirname(os.path.abspath(a.out)), "work")
    os.makedirs(work, exist_ok=True)
    kws = a.engine.startswith("kws")
    if kws:
        import voice_listener as vl
        env = {"CAMERA_LIVINGROOM_LISTENER_MODEL_DIR": a.kws_models, "CAMERA_LIVINGROOM_LISTENER_WAKE_THRESHOLD": "0.25",
               "CAMERA_LIVINGROOM_LISTENER_WAKE_TOKENS": "^HE Y ^B RU N O", "CAMERA_LIVINGROOM_LISTENER_GATE": "true",
               "CAMERA_LIVINGROOM_LISTENER_PRE_ROLL_MS": "1500"}
        if a.engine == "kws-proposed":
            env["CAMERA_LIVINGROOM_LISTENER_GATE_PRE_ROLL_MS"] = "1000"
            env["CAMERA_LIVINGROOM_LISTENER_WAKE_MAX_PATHS"] = "8"
        ev = vwe.Evaluator(vl.ListenerSettings(env, "livingroom"), work)
        cand = None
    else:
        cand = Candidate(a.engine, [r for r in a.models.split(os.pathsep) if r], a.threads, work)
        ev = None
        cand.transcribe(bytes(vg.bytes_for(1000)))   # warm-up, not timed
    done = set()
    if os.path.exists(a.out):
        with open(a.out, encoding="utf-8") as handle:
            for line in handle:
                try:
                    r = json.loads(line)
                    done.add((r["file"], r["channel"]))
                except ValueError:
                    pass
    with open(a.out, "a", encoding="utf-8", newline="\n") as out:
        for c in clips:
            for ch in channels:
                if (c["file"], ch) in done:
                    continue
                pcm = read_pcm(audio_path(a.audio, ch, c["file"]))
                row = {"file": c["file"], "channel": ch, "engine": a.engine, "audio_s": round(len(pcm) / 32000.0, 2)}
                if kws:
                    r = ev.run(pcm, score=False)
                    row.update(fired=bool(r["fired"]), fires=int(r.get("fires", 1 if r["fired"] else 0)) if isinstance(r, dict) else 0)
                else:
                    segs = []
                    for start, seg in gate_segments(pcm, a.pre_roll_ms, a.hang_ms):
                        t0 = time.perf_counter()
                        text = cand.transcribe(seg)
                        segs.append({"start_ms": start, "dur_ms": int(1000 * len(seg) / 32000), "text": text,
                                     "decode_s": round(time.perf_counter() - t0, 4)})
                    row["segments"] = segs
                out.write(json.dumps(row) + "\n")
                out.flush()
    return 0


REAL_NAME = re.compile(r"^\d+-test-([a-z]+)-(pause|nopause)-(\d+)\.wav$")


def real_room_clips(room_dir: str, lead_ms: int = 2000, tail_ms: int = 2500):
    """(eval file, pcm) for each test positive the room-capture lane played through the amp: the usable `amp` run
    folders of X:/voice-lab/room (not SUPERSEDED, not PARTIAL), each event cut from room.wav with `lead_ms` before
    and `tail_ms` after it (the capture's own room noise, as the hub heard it). A clip played in two runs is taken
    from the earlier one."""
    out, seen = [], set()
    for run in sorted(os.listdir(room_dir)):
        folder = os.path.join(room_dir, run)
        ap = os.path.join(folder, "alignment.json")
        if not os.path.exists(ap) or os.path.exists(os.path.join(folder, "SUPERSEDED.txt")) \
                or os.path.exists(os.path.join(folder, "PARTIAL.txt")):
            continue
        with open(ap, encoding="utf-8") as handle:
            al = json.load(handle)
        if al.get("mode") != "amp":
            continue
        pcm = read_pcm(os.path.join(folder, "room.wav"))
        for ev in al.get("events", []):
            m = REAL_NAME.match(str(ev.get("file", "")))
            if not m or not ev.get("in_capture"):
                continue
            file = "clips/%s/%s-%s.wav" % (m.group(1), m.group(2), m.group(3))
            if file in seen:
                continue
            seen.add(file)
            a0 = max(0, int((ev["room_start_ms"] - lead_ms) * 32)) // 2 * 2
            a1 = min(len(pcm), int((ev["room_end_ms"] + tail_ms) * 32)) // 2 * 2
            out.append((file, pcm[a0:a1]))
    return out


def cmd_roomreal(a) -> int:
    """The candidate over the real room's captures (the room-capture lane's offline second round)."""
    work = a.work or os.path.join(os.path.dirname(os.path.abspath(a.out)), "work")
    os.makedirs(work, exist_ok=True)
    kws = a.engine.startswith("kws")
    if kws:
        import voice_listener as vl
        env = {"CAMERA_LIVINGROOM_LISTENER_MODEL_DIR": a.kws_models, "CAMERA_LIVINGROOM_LISTENER_WAKE_THRESHOLD": "0.25",
               "CAMERA_LIVINGROOM_LISTENER_WAKE_TOKENS": "^HE Y ^B RU N O", "CAMERA_LIVINGROOM_LISTENER_GATE": "true",
               "CAMERA_LIVINGROOM_LISTENER_PRE_ROLL_MS": "1500"}
        if a.engine == "kws-proposed":
            env["CAMERA_LIVINGROOM_LISTENER_GATE_PRE_ROLL_MS"] = "1000"
            env["CAMERA_LIVINGROOM_LISTENER_WAKE_MAX_PATHS"] = "8"
        ev = vwe.Evaluator(vl.ListenerSettings(env, "livingroom"), work)
    else:
        cand = Candidate(a.engine, [r for r in a.models.split(os.pathsep) if r], 1, work)
        cand.transcribe(bytes(vg.bytes_for(1000)))
    with open(a.out, "w", encoding="utf-8", newline="\n") as out:
        for file, pcm in real_room_clips(a.room):
            row = {"file": file, "channel": "real-room", "engine": a.engine, "audio_s": round(len(pcm) / 32000.0, 2)}
            if kws:
                row["fired"] = bool(ev.run(pcm, score=False)["fired"])
            else:
                segs = []
                for start, seg in gate_segments(pcm, a.pre_roll_ms, a.hang_ms):
                    t0 = time.perf_counter()
                    text = cand.transcribe(seg)
                    segs.append({"start_ms": start, "dur_ms": int(1000 * len(seg) / 32000), "text": text,
                                 "decode_s": round(time.perf_counter() - t0, 4)})
                row["segments"] = segs
            out.write(json.dumps(row) + "\n")
    return 0


def cmd_bench(a) -> int:
    import resource
    clips = [c for c in load_eval(a.eval) if c["kind"] == "positive" and c["voice"] in ("david", "zira", "mark", "piper")
             and c["form"] == "pause"][::2][:a.clips]
    out = {}
    for threads in [int(t) for t in a.threads_list.split(",")]:
        cand = Candidate(a.engine, [r for r in a.models.split(os.pathsep) if r], threads, a.work)
        rss_load = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
        cand.transcribe(bytes(vg.bytes_for(1000)))
        times, secs = [], []
        for c in clips:
            if a.raw:    # the bare clip, as the hub's cost test fed it (no gate, no padding): the calibration pairs
                pcm = read_pcm(os.path.join(a.eval, str(c["file"])))
                pieces = [(0, pcm)]
            else:
                pcm = read_pcm(audio_path(a.audio, "clean", c["file"]))
                pieces = gate_segments(pcm, a.pre_roll_ms, a.hang_ms)
            for start, seg in pieces:
                t0 = time.perf_counter()
                cand.transcribe(seg)
                times.append(time.perf_counter() - t0)
                secs.append(len(seg) / 32000.0)
        order = sorted(times)
        out["threads%d" % threads] = {
            "segments": len(times), "audio_s_mean": round(sum(secs) / len(secs), 2),
            "decode_s_median": round(order[len(order) // 2], 3), "decode_s_p95": round(order[int(len(order) * 0.95)], 3),
            "rtf": round(sum(times) / sum(secs), 3), "peak_rss_after_load_mb": round(rss_load, 0),
            "peak_rss_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 0)}
        del cand
    print(json.dumps({"engine": a.engine, **out}))
    return 0


# ── scoring ──────────────────────────────────────────────────────────────────


def load_rows(results_dir: str, engine: str) -> List[Dict[str, object]]:
    rows = []   # type: List[Dict[str, object]]
    for name in sorted(os.listdir(results_dir)):
        if name.startswith("run-%s." % engine) and name.endswith(".jsonl"):
            with open(os.path.join(results_dir, name), encoding="utf-8") as handle:
                for line in handle:
                    if line.strip():
                        rows.append(json.loads(line))
    return rows


def choose_matcher(rows: Sequence[Dict[str, object]], by_file: Dict[str, Dict[str, object]]) -> Tuple[str, Matcher, Dict[str, object]]:
    """Strict, fuzzy, or fuzzy with the dev-learned variants: the one with the most dev positives woken at no dev false
    wake (a dev stream counts as many wakes as it has segments that match). Ties go to the simpler. Dev only."""
    dev = [r for r in rows if by_file[str(r["file"])]["split"] == "dev"]
    pos_rows = [r for r in dev if by_file[str(r["file"])]["kind"] == "positive"]
    pos = [r["segments"] for r in pos_rows]
    neg = [r["segments"] for r in dev if by_file[str(r["file"])]["kind"] == "negative"]
    learned = learn_variants(pos, neg, clip_ids=[str(r["file"]) for r in pos_rows])
    options = [("strict", Matcher("strict")), ("fuzzy", Matcher("fuzzy")),
               ("fuzzy+variants", Matcher("fuzzy", learned["names"], learned["hey"]))]
    detail = {}   # type: Dict[str, object]
    for name, m in options:
        detail[name] = {"dev_hits": sum(1 for segs in pos if wake_of(segs, m) is not None), "dev_positives": len(pos),
                        "dev_false_wakes": sum(1 for segs in neg for seg in segs
                                               if m.find(normalise(str(seg.get("text", "")))) is not None)}
    # at most DEV_FALSE_WAKES_ALLOWED dev false wakes (all channels, clips and streams), then the most dev hits, then
    # the simpler matcher
    name, m = min(options, key=lambda o: (detail[o[0]]["dev_false_wakes"] > DEV_FALSE_WAKES_ALLOWED,
                                          -detail[o[0]]["dev_hits"], [n for n, _ in options].index(o[0])))
    detail["variants"] = learned
    return name, m, detail


def score_engine(rows: Sequence[Dict[str, object]], by_file: Dict[str, Dict[str, object]], kws: bool,
                 matcher: Optional[Matcher]) -> Dict[str, object]:
    """Per split and channel: hit rate per voice, command recall, false wakes on negative clips, false wakes per hour on
    the streams, decode seconds of the waking segments."""
    out = {}   # type: Dict[str, Dict[str, Dict[str, object]]]
    for r in rows:
        c = by_file[str(r["file"])]
        cell = out.setdefault(str(c["split"]), {}).setdefault(str(r["channel"]), {
            "voices": {}, "neg_clips": 0, "neg_false": 0, "stream_s": 0.0, "stream_wakes": 0, "recall": [], "ordered": 0,
            "hits": 0, "positives": 0, "decode_s": []})
        if c["form"] == "stream":
            cell["stream_s"] += float(r["audio_s"])
            cell["stream_wakes"] += int(r.get("fires", 0)) if kws else sum(
                1 for seg in r["segments"] if matcher.find(normalise(str(seg.get("text", "")))) is not None)
            continue
        woke, rest, k = (bool(r["fired"]), [], None) if kws else (None, [], None)
        if not kws:
            res = wake_of(r["segments"], matcher)
            woke = res is not None
            if res:
                k, rest = res
        if c["kind"] == "positive":
            v = cell["voices"].setdefault(str(c["voice"]), [0, 0])
            v[1] += 1
            cell["positives"] += 1
            if woke:
                v[0] += 1
                cell["hits"] += 1
                if not kws:
                    rec, ordered = command_recall(str(c["request"]), rest)
                    cell["recall"].append(rec)
                    cell["ordered"] += 1 if ordered and rec == 1.0 else 0
                    cell["decode_s"].append(float(r["segments"][k]["decode_s"]))
        else:
            cell["neg_clips"] += 1
            cell["neg_false"] += 1 if woke else 0
    summary = {}   # type: Dict[str, object]
    for split, chans in out.items():
        summary[split] = {}
        for ch, cell in chans.items():
            rec = cell["recall"]
            ds = sorted(cell["decode_s"])
            summary[split][ch] = {
                "hit": "%d/%d" % (cell["hits"], cell["positives"]),
                "hit_rate": round(cell["hits"] / float(cell["positives"]), 3) if cell["positives"] else None,
                "voices": {v: "%d/%d" % tuple(n) for v, n in sorted(cell["voices"].items())},
                "command_recall_mean": round(sum(rec) / len(rec), 3) if rec else None,
                "command_exact": "%d/%d" % (cell["ordered"], cell["hits"]) if not kws else None,
                "neg_clip_false_wakes": "%d/%d" % (cell["neg_false"], cell["neg_clips"]),
                "stream_minutes": round(cell["stream_s"] / 60.0, 1),
                "stream_false_wakes": cell["stream_wakes"],
                "false_wakes_per_hour": round(cell["stream_wakes"] / (cell["stream_s"] / 3600.0), 1) if cell["stream_s"] else None,
                "decode_s_median_waking_segment": ds[len(ds) // 2] if ds else None}
    return summary


def cmd_score(a) -> int:
    by_file = {str(c["file"]): c for c in load_eval(a.eval)}
    report = {}   # type: Dict[str, object]
    for engine in a.engine.split(","):
        rows = load_rows(a.results, engine)
        if not rows:
            report[engine] = {"error": "no rows"}
            continue
        kws = engine.startswith("kws")
        if kws:
            report[engine] = {"score": score_engine(rows, by_file, True, None)}
        else:
            name, m, detail = choose_matcher(rows, by_file)
            report[engine] = {"matcher": name, "matcher_detail": detail, "score": score_engine(rows, by_file, False, m)}
    text = json.dumps(report, indent=1, ensure_ascii=False)
    if a.out:
        with open(a.out, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
    print(text)
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(s):
        s.add_argument("--eval", default="/mnt/x/voice-lab/eval")
        s.add_argument("--ffmpeg", default="")
    c = sub.add_parser("channels")
    common(c)
    c.add_argument("--out", required=True)
    c.add_argument("--channel", default=",".join(DEFAULT_CHANNELS))
    c.add_argument("--shard", default="0/1")
    for name in ("run", "bench"):
        r = sub.add_parser(name)
        common(r)
        r.add_argument("--engine", required=True)
        r.add_argument("--audio", required=True)
        r.add_argument("--models", default=os.pathsep.join(["/mnt/x/voice-lab/models-stt",
                                                            "/mnt/c/Users/Peter/AppData/Local/EntertainmentPC/models"]))
        r.add_argument("--kws-models", default="/mnt/c/Users/Peter/AppData/Local/EntertainmentPC/models")
        r.add_argument("--work", default="")
        r.add_argument("--pre-roll-ms", type=int, default=1000)
        r.add_argument("--hang-ms", type=int, default=1200)
        if name == "run":
            r.add_argument("--out", required=True)
            r.add_argument("--split", default="dev,test")
            r.add_argument("--channel", default=",".join(DEFAULT_CHANNELS))
            r.add_argument("--threads", type=int, default=1)
            r.add_argument("--shard", default="0/1")
            r.add_argument("--with-streams", action="store_true")
            r.add_argument("--only-streams", action="store_true")
        else:
            r.add_argument("--threads-list", default="1,2")
            r.add_argument("--clips", type=int, default=40)
            r.add_argument("--raw", action="store_true", help="bare clips, no gate (the hub cost test's input)")
    rr = sub.add_parser("roomreal")
    common(rr)
    rr.add_argument("--engine", required=True)
    rr.add_argument("--room", default="/mnt/x/voice-lab/room")
    rr.add_argument("--out", required=True)
    rr.add_argument("--models", default=os.pathsep.join(["/mnt/x/voice-lab/models-stt",
                                                         "/mnt/c/Users/Peter/AppData/Local/EntertainmentPC/models"]))
    rr.add_argument("--kws-models", default="/mnt/c/Users/Peter/AppData/Local/EntertainmentPC/models")
    rr.add_argument("--work", default="")
    rr.add_argument("--pre-roll-ms", type=int, default=1000)
    rr.add_argument("--hang-ms", type=int, default=1200)
    sc = sub.add_parser("score")
    sc.add_argument("--eval", default="/mnt/x/voice-lab/eval")
    sc.add_argument("--results", required=True)
    sc.add_argument("--engine", required=True, help="comma list")
    sc.add_argument("--out", default="")
    args = p.parse_args(argv)
    return {"channels": cmd_channels, "run": cmd_run, "bench": cmd_bench, "score": cmd_score, "roomreal": cmd_roomreal}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
