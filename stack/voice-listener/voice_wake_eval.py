#!/usr/bin/env python3
"""voice_wake_eval.py - how well the wake word hears a folder of recordings,
as files (stage a) and through a simulated camera channel (stage b).

DEV PC ONLY. It runs the hub listener's own pipeline (gate, wake word) with the
hub's settings on each recording and scores every one with the keyword
spotter's own rule (voice_probe.ThresholdSweep: the highest trigger threshold
at which "hey Bruno" still fires; the listener fires at 0.25). Stage b passes
each recording through a model of the path from a loudspeaker or a person to
the hub: the room (reverberation), the room's noise at a signal-to-noise
ratio, the camera's band and its AAC encoder (16 kHz mono), and optionally
an automatic gain, and scores it again.

THE OWNER'S RECORDINGS are his voice. Keep them OUTSIDE every repository, in
%LOCALAPPDATA%\\HomeHub\\voice-owner\\ (HomeHub scripts/voice/README-owner-voice.md).
This tool reads them, decodes them in memory (ffmpeg through pipes), prints
numbers and the file's name, and writes nothing at all (but --schedule-out,
below). There is no option to print words: no transcript is made.

Usage (WSL, with the pinned sherpa_onnx on PYTHONPATH; HomeHub
scripts/voice/Test-OwnerWake.ps1 does this):
    python3 voice_wake_eval.py --models DIR [--ffmpeg PATH] FOLDER_OR_FILES...
        [--stage a,b] [--channel camera|clean|PRESET...] [--threshold 0.25]
        [--boost 1.0] [--streams 1] [--front-end none] [--json]

Each line: file, stage, fired at the listener's threshold (with the gate, as
the hub runs), the spotter's score, the clip's level. A summary per stage.
Python 3.8-compatible. Implements: LLR-1555.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
from typing import Dict, List, Optional, Sequence

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import voice_engines as ve  # noqa: E402
import voice_gate as vg  # noqa: E402
import voice_probe as vpr  # noqa: E402

AUDIO_EXT = (".wav", ".m4a", ".mp3", ".aac", ".flac", ".ogg", ".opus", ".webm", ".mp4", ".3gp", ".amr")

# Channel presets for stage b. Each: reverberation time and direct-to-reverberant
# ratio of the room, the speaker's and the camera's band, the room noise kind
# and the signal-to-noise ratio (speech over the room, dB, as `levels` measured
# it: about 19 dB at the camera on 2026-11-13), the AAC bitrate, an automatic
# gain (None or its target dBFS). "camera" is the measured room as best known;
# the others take one factor at a time, so the drop can be pinned on one.
CHANNELS = {
    "clean": {},
    "aac": {"aac_kbps": 32},
    "band": {"hp_hz": 150, "lp_hz": 7000},
    "noise19": {"snr_db": 19, "noise": "pink"},
    "noise10": {"snr_db": 10, "noise": "pink"},
    "babble10": {"snr_db": 10, "noise": "babble"},
    "reverb04": {"rt60": 0.4, "drr_db": 3},
    "reverb07": {"rt60": 0.7, "drr_db": 0},
    "reverb07far": {"rt60": 0.7, "drr_db": -6},
    "agc": {"agc_dbfs": -20},
    "camera": {"rt60": 0.5, "drr_db": 0, "hp_hz": 150, "lp_hz": 7000, "snr_db": 19, "noise": "pink",
               "aac_kbps": 32},
    "camera-far": {"rt60": 0.7, "drr_db": -6, "hp_hz": 150, "lp_hz": 7000, "snr_db": 12, "noise": "pink",
                   "aac_kbps": 32},
    # Measured through the room on 2026-11-14 (`probe`, MINI-SERV's loudspeaker to the living-room camera):
    # direct-to-reverberant -9.7 dB, C50 -4.7 dB, early decay about 1.6 s; 4-8 kHz about 25 dB below the
    # mid bands (the path ends near 4 kHz); speech 14-25 dB over the room; no automatic gain seen.
    # The model's own RT60/DRR are not the deconvolution's numbers: a synthetic tail at RT60 1.0 s / DRR -10 dB
    # loses everything, while 0.7 s / -3 dB reproduces what the room did to the same ten clips (dev PC 5 and 6 of
    # 10 shipped / proposed, against 3 and 5 of 10 through the room).
    "room": {"rt60": 0.7, "drr_db": -3, "hp_hz": 150, "lp_hz": 4000, "snr_db": 20, "noise": "pink", "aac_kbps": 32},
    "room-reverb": {"rt60": 0.7, "drr_db": -3},
    "room-band": {"hp_hz": 150, "lp_hz": 4000, "aac_kbps": 32},
}


# ── decoding (in memory) ─────────────────────────────────────────────────────


CHANNEL_KEYS = {"rt60": "rt60", "drr": "drr_db", "hp": "hp_hz", "lp": "lp_hz", "snr": "snr_db", "noise": "noise",
                "aac": "aac_kbps", "agc": "agc_dbfs"}


def channel_spec(name: str) -> Dict[str, object]:
    """A preset name, or an ad-hoc channel: "rt60=0.6,drr=-6,lp=4000,snr=20,aac=32"."""
    if name in CHANNELS:
        return CHANNELS[name]
    out = {}   # type: Dict[str, object]
    for item in name.split(","):
        key, _, value = item.partition("=")
        if key not in CHANNEL_KEYS or not value:
            raise ValueError("a channel is one of %s or key=value,... with keys %s"
                             % (", ".join(CHANNELS), ", ".join(CHANNEL_KEYS)))
        out[CHANNEL_KEYS[key]] = value if key == "noise" else float(value)
    return out


def find_ffmpeg(given: str = "") -> Optional[str]:
    for candidate in (given, shutil.which("ffmpeg") or "", shutil.which("ffmpeg.exe") or "",
                      "/mnt/c/ffmpeg/bin/ffmpeg.exe"):
        if candidate and os.path.exists(candidate):
            return candidate
    return None


def ffmpeg_path_arg(ffmpeg: str, path: str) -> str:
    """A path ffmpeg can open: a Windows ffmpeg under WSL needs a Windows path."""
    if ffmpeg.lower().endswith(".exe") and path.startswith("/mnt/") and len(path) > 6 and path[6] == "/":
        return path[5].upper() + ":" + path[6:].replace("/", "\\")
    return path


def decode(path: str, ffmpeg: Optional[str]) -> bytes:
    """Any audio file as 16 kHz mono signed 16-bit bytes, through a pipe (no file written).
    A 16 kHz mono 16-bit WAV is read directly."""
    import wave
    if path.lower().endswith(".wav"):
        try:
            with wave.open(path, "rb") as handle:
                if handle.getframerate() == vg.SAMPLE_RATE and handle.getnchannels() == 1 \
                        and handle.getsampwidth() == 2:
                    return handle.readframes(handle.getnframes())
        except (wave.Error, EOFError):
            pass
    if not ffmpeg:
        raise RuntimeError("%s needs ffmpeg to decode (pass --ffmpeg)" % os.path.basename(path))
    done = subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-i", ffmpeg_path_arg(ffmpeg, path), "-vn",
                           "-ac", "1", "-ar", str(vg.SAMPLE_RATE), "-f", "s16le", "pipe:1"],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    if done.returncode != 0 or not done.stdout:
        raise RuntimeError("%s could not be decoded" % os.path.basename(path))
    return done.stdout


def aac_round_trip(pcm: bytes, kbps: int, ffmpeg: str) -> bytes:
    """Encode to AAC-LC 16 kHz mono at `kbps` and decode again, all through pipes."""
    enc = subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-f", "s16le", "-ar", str(vg.SAMPLE_RATE), "-ac", "1",
                          "-i", "pipe:0", "-c:a", "aac", "-b:a", "%dk" % kbps, "-f", "adts", "pipe:1"],
                         input=pcm, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    if enc.returncode != 0:
        raise RuntimeError("AAC encode failed")
    dec = subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-f", "aac", "-i", "pipe:0", "-ac", "1", "-ar",
                          str(vg.SAMPLE_RATE), "-f", "s16le", "pipe:1"],
                         input=enc.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    if dec.returncode != 0:
        raise RuntimeError("AAC decode failed")
    out = dec.stdout
    # The encoder's priming delay (1024 samples + the decoder's): keep the length, drop the lead.
    delay = 2048 * vg.SAMPLE_BYTES
    out = out[delay:] + bytes(delay)
    return out[:len(pcm)].ljust(len(pcm), b"\0")


# ── the channel model ────────────────────────────────────────────────────────


def _filter_band(x, hp_hz: float, lp_hz: float):
    np = vpr._np()
    spec = np.fft.rfft(x.astype(np.float64))
    f = np.fft.rfftfreq(len(x), 1.0 / vg.SAMPLE_RATE)
    gain = np.ones_like(f)
    if hp_hz:
        gain *= 1.0 / np.sqrt(1.0 + (hp_hz / np.maximum(f, 1e-3)) ** 4)    # 2nd-order high-pass magnitude
    if lp_hz:
        gain *= 1.0 / np.sqrt(1.0 + (f / lp_hz) ** 8)                       # 4th-order low-pass magnitude
    return np.fft.irfft(spec * gain, n=len(x))


def room_impulse(rt60: float, drr_db: float, seed: int = 3):
    np = vpr._np()
    rng = np.random.RandomState(seed)
    n = int(rt60 * 1.2 * vg.SAMPLE_RATE)
    t = np.arange(n) / float(vg.SAMPLE_RATE)
    tail = rng.randn(n) * np.exp(-6.9078 * t / rt60)
    tail[:int(0.004 * vg.SAMPLE_RATE)] = 0.0                    # the first reflection after 4 ms
    tail_energy = float((tail * tail).sum())
    h = tail * math.sqrt(10 ** (-drr_db / 10.0) / tail_energy)
    h[0] = 1.0
    return h


def _noise(kind: str, n: int, babble_pool: Sequence[bytes], seed: int = 5):
    np = vpr._np()
    rng = np.random.RandomState(seed)
    if kind == "babble" and babble_pool:
        out = np.zeros(n)
        for voice in range(4):
            at = 0
            while at < n:
                clip = vpr.to_float(babble_pool[rng.randint(len(babble_pool))]).astype(np.float64)
                take = min(len(clip), n - at)
                out[at:at + take] += clip[:take]
                at += take + rng.randint(0, vg.SAMPLE_RATE // 4)
        return out
    white = rng.randn(n)
    spec = np.fft.rfft(white)
    f = np.fft.rfftfreq(n, 1.0 / vg.SAMPLE_RATE)
    spec /= np.sqrt(np.maximum(f, 20.0))                        # pink: power falls 3 dB an octave
    return np.fft.irfft(spec, n=n)


def speech_power(x) -> float:
    """Mean power of the frames within 20 dB of the loudest (the active speech)."""
    np = vpr._np()
    levels = vpr.frame_levels(x)
    if not len(levels):
        return 0.0
    active = levels >= levels.max() - 20.0
    return float((10 ** (levels[active] / 10.0)).mean())


def simulate(pcm: bytes, channel: Dict[str, object], ffmpeg: Optional[str],
             babble_pool: Sequence[bytes] = ()) -> bytes:
    """The recording as the hub would get it through `channel` (CHANNELS)."""
    np = vpr._np()
    x = vpr.to_float(pcm).astype(np.float64)
    level = speech_power(x)
    if channel.get("rt60"):
        h = room_impulse(float(channel["rt60"]), float(channel.get("drr_db", 0)))
        size = 1 << int(math.ceil(math.log2(len(x) + len(h))))
        x = np.fft.irfft(np.fft.rfft(x, size) * np.fft.rfft(h, size), size)[:len(x)]
    if channel.get("hp_hz") or channel.get("lp_hz"):
        x = _filter_band(x, float(channel.get("hp_hz", 0)), float(channel.get("lp_hz", 0)))
    # Back to the recording's own speech level, so each factor is judged alone.
    now = speech_power(x)
    if now > 0 and level > 0:
        x *= math.sqrt(level / now)
    if channel.get("snr_db") is not None:
        noise = _noise(str(channel.get("noise", "pink")), len(x), babble_pool)
        p_noise = float((noise * noise).mean()) or 1.0
        noise *= math.sqrt(speech_power(x) / p_noise / 10 ** (float(channel["snr_db"]) / 10.0))
        x = x + noise
    if channel.get("agc_dbfs") is not None:
        x = vpr.normalise(x.astype(np.float32), float(channel["agc_dbfs"]), 30.0).astype(np.float64)
    out = (np.clip(x, -1.0, 32767.0 / 32768.0) * 32768.0).astype("<i2").tobytes()
    if channel.get("aac_kbps"):
        if not ffmpeg:
            raise RuntimeError("the AAC step needs ffmpeg (pass --ffmpeg)")
        out = aac_round_trip(out, int(channel["aac_kbps"]), ffmpeg)
    return out



# ── scoring ──────────────────────────────────────────────────────────────────


class Evaluator:
    """The hub's pipeline (gate, wake word) and the spotter's score on one recording.

    The pipeline runs with the hub's settings (`settings`: a ListenerSettings),
    built exactly as the hub's `probe` builds it (voice_listener.build_probe_scorers);
    speech-to-text is not run and nothing is posted. Each stretch the engine
    was fed is then scored."""

    def __init__(self, s, work_dir: str, front_end: str = "none"):
        import voice_listener as vl
        os.makedirs(work_dir, exist_ok=True)
        self.scorer = vl.build_probe_scorers({"eval": s}, work_dir)["eval"]
        self.front_end = vpr.FRONT_ENDS[front_end]

    def run(self, padded: bytes, lead_ms: int = 2000, score: bool = True) -> Dict[str, object]:
        """`padded`: the recording with `lead_ms` of the room before it and some after
        (pad() then, for stage b, simulate()), so the gate learns the room first."""
        x = self.front_end(vpr.to_float(padded))
        pcm = vpr.pcm_of(x)
        try:
            out = self.scorer.run(pcm, lead_ms, score=score)
        finally:
            vg.wipe_bytes(pcm)
        levels = vpr.frame_levels(x)
        out["peak_dbfs"] = round(float(levels.max()), 1) if len(levels) else None
        return out


def pad(pcm: bytes, lead_ms: int = 2000, tail_ms: int = 2500) -> bytes:
    """A quiet room's hiss (-65 dBFS) before and after the recording."""
    import voice_listener as vl
    return vl.faint_noise(vg.bytes_for(lead_ms)) + pcm + vl.faint_noise(vg.bytes_for(tail_ms), seed=8)


def gather(paths: Sequence[str]) -> List[str]:
    out = []
    for path in paths:
        if os.path.isdir(path):
            for name in sorted(os.listdir(path)):
                if name.lower().endswith(AUDIO_EXT):
                    out.append(os.path.join(path, name))
        elif path.lower().endswith(AUDIO_EXT):
            out.append(path)
    return out


def summarise(rows: List[Dict[str, object]]) -> Dict[str, object]:
    scores = sorted(float(r["score"]) for r in rows)
    fired = sum(1 for r in rows if r["fired"])
    return {"clips": len(rows), "fired": fired,
            "score_median": scores[len(scores) // 2] if scores else None,
            "score_min": scores[0] if scores else None,
            "below_threshold": sum(1 for s in scores if s < 0.25)}


def make_schedule(files: Sequence[str], out_dir: str, ffmpeg: Optional[str], gap_sec: float = 8.0,
                  lead_sec: float = 3.0, level_steps: Sequence[float] = (0.0,), kinds: Optional[Dict[str, str]] = None,
                  peak_dbfs: float = -1.0, gap_jitter_sec: float = 0.0, seed: int = 20261114) -> Dict[str, object]:
    """One WAV for MINI-SERV to play (every recording, each brought to `peak_dbfs`
    peak and then to each of `level_steps` dB, `gap_sec` apart, or with
    `gap_jitter_sec` each gap gap_sec + a seeded draw in 0..jitter: a schedule of
    look-alike clips at a fixed pitch correlates almost as well one clip early or
    late, and the room capture of 2026-11-14 was placed on such an alias), and the numbers
    the hub's `probe` needs to find and judge each one: the envelope, the
    events, the level and bands as played. Writes out_dir/schedule.wav,
    out_dir/reference.json (numbers only, sent to the hub) and out_dir/labels.json
    (which event is which file: kept on this PC). out_dir must be outside every
    repository (the Owner's voice). Implements: LLR-1555."""
    import wave
    np = vpr._np()
    chunks, events, labels, bands = [np.zeros(int(lead_sec * vg.SAMPLE_RATE), dtype=np.float32)], [], {}, []
    at = len(chunks[0])
    rng = np.random.RandomState(seed)
    n = 0
    for path in files:
        x = vpr.to_float(decode(path, ffmpeg))
        loud = np.nonzero(np.abs(x) > 0.01)[0]
        if len(loud):
            x = x[max(0, loud[0] - 1600):loud[-1] + 1600]
        x = x * (10 ** (peak_dbfs / 20.0) / max(1e-6, float(np.abs(x).max())))
        for step in level_steps:
            n += 1
            y = (x * 10 ** (step / 20.0)).astype(np.float32)
            label = "clip-%02d" % n
            name = os.path.basename(path)
            labels[label] = {"file": name, "level_step_db": step}
            levels = vpr.frame_levels(y)
            active = levels >= levels.max() - 15.0 if len(levels) else levels
            played = vpr.db(float((10 ** (levels[active] / 10.0)).mean())) if len(levels) else None
            events.append({"start_ms": int(1000 * at / vg.SAMPLE_RATE), "end_ms": int(1000 * (at + len(y)) / vg.SAMPLE_RATE),
                           "kind": (kinds or {}).get(name, "wake"), "label": label,
                           "played_dbfs": round(played, 1) if played is not None else None})
            bands.append(vpr.band_db(y))
            gap = np.zeros(int((gap_sec + (rng.uniform(0.0, gap_jitter_sec) if gap_jitter_sec > 0 else 0.0))
                               * vg.SAMPLE_RATE), dtype=np.float32)
            chunks += [y, gap]
            at += len(y) + len(gap)
    whole = np.concatenate(chunks)
    reference = {"schema": "voice-probe-reference/1", "env_ms": vpr.ENV_MS,
                 "envelope": [round(float(v), 6) for v in vpr.envelope(whole, vpr.ENV_MS)],
                 "events": events, "bands": bands, "seconds": round(len(whole) / float(vg.SAMPLE_RATE), 1)}
    os.makedirs(out_dir, exist_ok=True)
    with wave.open(os.path.join(out_dir, "schedule.wav"), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(vg.SAMPLE_RATE)
        handle.writeframes(bytes(vpr.pcm_of(whole)))
    with open(os.path.join(out_dir, "reference.json"), "w", encoding="utf-8", newline="\n") as handle:
        json.dump(reference, handle)
    with open(os.path.join(out_dir, "labels.json"), "w", encoding="utf-8", newline="\n") as handle:
        json.dump(labels, handle, indent=1)
    return {"events": len(events), "seconds": reference["seconds"], "out": out_dir}


def main(argv: Optional[Sequence[str]] = None) -> int:
    import voice_listener as vl
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("paths", nargs="+")
    p.add_argument("--models", required=True, help="the folder holding the two model folders")
    p.add_argument("--ffmpeg", default="")
    p.add_argument("--stage", default="a,b")
    p.add_argument("--channel", action="append", default=[], help="stage b preset(s): %s" % ", ".join(CHANNELS))
    p.add_argument("--threshold", type=float, default=0.25)
    p.add_argument("--boost", type=float, default=1.0)
    p.add_argument("--streams", type=int, default=1)
    p.add_argument("--tokens", default="^HE Y ^B RU N O")
    p.add_argument("--gate", default="true")
    p.add_argument("--set", action="append", default=[], metavar="KNOB=VALUE",
                   help="any other CAMERA_LIVINGROOM_LISTENER_ knob, e.g. WAKE_PRIME_MS=1000")
    p.add_argument("--front-end", default="none", choices=sorted(vpr.FRONT_ENDS))
    p.add_argument("--work-dir", default="")
    p.add_argument("--json", action="store_true", help="one JSON line per result")
    p.add_argument("--tag", default="", help="a label carried on every result line")
    p.add_argument("--no-score", action="store_true", help="fires only (long program audio: false wakes)")
    p.add_argument("--schedule-out", default="", help="write schedule.wav + reference.json + labels.json there "
                                                     "(for stage c) instead of evaluating")
    p.add_argument("--level-steps", default="0", help="with --schedule-out: dB steps per clip, e.g. 0,-10,-20")
    p.add_argument("--gap-sec", type=float, default=8.0)
    p.add_argument("--gap-jitter-sec", type=float, default=0.0, help="with --schedule-out: each gap gap-sec plus a "
                                                                      "seeded draw in 0..this (a schedule with no alias)")
    args = p.parse_args(argv)
    import tempfile
    work = args.work_dir or tempfile.mkdtemp(prefix="voice-wake-eval-")
    env = {"CAMERA_LIVINGROOM_LISTENER_MODEL_DIR": args.models,
           "CAMERA_LIVINGROOM_LISTENER_WAKE_THRESHOLD": str(args.threshold),
           "CAMERA_LIVINGROOM_LISTENER_WAKE_SCORE": str(args.boost),
           "CAMERA_LIVINGROOM_LISTENER_WAKE_STREAMS": str(args.streams),
           "CAMERA_LIVINGROOM_LISTENER_WAKE_TOKENS": args.tokens,
           "CAMERA_LIVINGROOM_LISTENER_GATE": args.gate,
           "CAMERA_LIVINGROOM_LISTENER_PRE_ROLL_MS": "1500"}
    for item in args.set:
        key, _, value = item.partition("=")
        env["CAMERA_LIVINGROOM_LISTENER_" + key.strip().upper()] = value.strip()
    try:
        s = vl.ListenerSettings(env, "livingroom")
        ffmpeg = find_ffmpeg(args.ffmpeg)
        files = gather(args.paths)
        if not files:
            print("no audio files found", file=sys.stderr)
            return 2
        if args.schedule_out:
            kinds = {}
            for path in files:
                side = os.path.splitext(path)[0] + ".json"
                if os.path.exists(side):        # a synthetic clip's sidecar says whether it holds the wake phrase
                    with open(side, encoding="utf-8-sig") as handle:
                        kinds[os.path.basename(path)] = "wake" if json.load(handle).get("wake") else "other"
            steps = [float(v) for v in args.level_steps.split(",") if v.strip()]
            print(json.dumps(make_schedule(files, args.schedule_out, ffmpeg, args.gap_sec, level_steps=steps,
                                           kinds=kinds, gap_jitter_sec=max(0.0, args.gap_jitter_sec))))
            return 0
        ev = Evaluator(s, work, front_end=args.front_end)
        stages = [x.strip() for x in args.stage.split(",") if x.strip()]
        channels = ["clean"] if "a" in stages else []
        if "b" in stages:
            channels += args.channel or ["camera"]
        results = {c: [] for c in channels}   # type: Dict[str, List[Dict[str, object]]]
        for path in files:
            pcm = pad(decode(path, ffmpeg))
            for channel in channels:
                heard = simulate(pcm, channel_spec(channel), ffmpeg) if channel != "clean" else pcm
                row = dict(ev.run(heard, score=not args.no_score), file=os.path.join(os.path.basename(os.path.dirname(path)), os.path.basename(path)),
                           channel=channel, set=args.tag)
                results[channel].append(row)
                if args.json:
                    print(json.dumps(row), flush=True)
                else:
                    print("%-28s %-11s fired=%-5s score=%.3f peak=%s dBFS" % (
                        row["file"][:28], channel, row["fired"], row["score"], row["peak_dbfs"]), flush=True)
        summary = {c: summarise(rows) for c, rows in results.items()}
        print(json.dumps({"summary": summary, "threshold": args.threshold, "boost": args.boost,
                          "streams": args.streams, "tokens": args.tokens, "front_end": args.front_end,
                          "set": args.set}))
        return 0
    finally:
        if not args.work_dir:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
