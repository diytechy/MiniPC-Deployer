#!/usr/bin/env python3
"""voice_probe.py - numbers about what the wake word hears; never the sound itself.

WHY. On 2026-11-13 the hub listener heard "hey Bruno" from a loudspeaker 4 times
in 10, while the same clips as files were heard 40 of 40. Hit or miss says
nothing about the margin, so this module scores a stretch of audio with the
keyword spotter's OWN rule: the highest trigger threshold at which the phrase
still fires (`ThresholdSweep.score`). The listener ships at 0.25; a clip that
scores 0.6 has room to spare, one that scores 0.27 is about to be missed, and
0 means it did not fire even at the lowest threshold tried.

It also measures what happened to a known clip on its way to the microphone:
loudness in five bands, clipping, the clip's position found by cross-correlating
envelopes, signal over the room, and how the level of the room moved around
the clip (an automatic gain shows up as the room rising after speech).

ROOM AUDIO. Every function here takes an array it is handed and returns
numbers. Nothing is written; no array outlives the call except where the
caller owns it (`EpochRecorder` keeps what the engine was fed, in memory, until
`wipe()`, and the caller must wipe it: the hub verb does so in a `finally`).
Keeping a capture is the hub verb's opt-in alone (`voice_listener.py probe
--keep-audio`, HomeHub ruling 2026-11-14), never this module's: each event's
position in the capture (`at_ms`, `until_ms`) is reported so a kept capture
can be cut and re-scored offline.

numpy and sherpa_onnx are imported only where needed, so the pure parts are
tested without the runtime. Python 3.8-compatible.
Implements: SR-168 (diagnostics), LLR-1554.
"""

from __future__ import annotations

import math
import os
from typing import Dict, List, Optional, Sequence, Tuple

import voice_engines as ve
import voice_gate as vg

# The bands the EntertainmentPC lane U diagnostic used, so the two read alike.
BANDS = ((0, 150), (150, 500), (500, 1500), (1500, 4000), (4000, 8000))
ENV_MS = 20                       # envelope resolution for finding a clip in a capture
LOCAL_SEARCH_MS = 2000            # each event is found again within this of where the schedule puts it
LOCAL_MIN_CORRELATION = 0.5       # below it an event keeps the running correction
PROBE_LABEL = "PROBE"
# A keyword nobody in a living room says, so the spotter's own file never
# competes with the phrase under test (the threshold is per stream, below).
DUMMY_KEYWORD = "▁ME R RY ▁ CH R IST MA S @DUMMY"


def _np():
    import numpy as np
    return np


def to_float(pcm) -> "object":
    """16-bit little-endian mono bytes as float32 in -1..1 (a new array the caller owns)."""
    np = _np()
    return np.frombuffer(bytes(pcm), dtype="<i2").astype(np.float32) / vg.FULL_SCALE


def db(power: float) -> float:
    return -120.0 if power <= 1e-12 else max(-120.0, 10.0 * math.log10(power))


def frame_levels(x, frame: int = vg.FRAME_SAMPLES):
    """dBFS (RMS) of each whole frame of a float array."""
    np = _np()
    n = len(x) // frame
    if n == 0:
        return np.zeros(0, dtype=np.float64)
    blocks = x[:n * frame].astype(np.float64).reshape(n, frame)
    power = (blocks * blocks).mean(axis=1)
    return 10.0 * np.log10(np.maximum(power, 1e-12))


def band_db(x, bands: Sequence[Tuple[int, int]] = BANDS, size: int = 512) -> Dict[str, float]:
    """Mean power per band in dB (full-scale sine = 0 dB in its band), Hann
    frames of `size` with half overlap. Empty input gives -120 everywhere."""
    np = _np()
    out = {}
    if len(x) < size:
        return {"%d-%d" % b: -120.0 for b in bands}
    hop = size // 2
    window = np.hanning(size).astype(np.float64)
    count = 1 + (len(x) - size) // hop
    idx = np.arange(size)[None, :] + hop * np.arange(count)[:, None]
    spec = np.abs(np.fft.rfft(x.astype(np.float64)[idx] * window, axis=1)) ** 2
    spec = spec.mean(axis=0) * 4.0 / (window.sum() ** 2)     # a full-scale sine's peak bin reads about 1
    freqs = np.fft.rfftfreq(size, 1.0 / vg.SAMPLE_RATE)
    for low, high in bands:
        sel = (freqs >= low) & (freqs < high)
        out["%d-%d" % (low, high)] = round(db(float(spec[sel].sum())), 1) if sel.any() else -120.0
    return out


def clipped_pct(x, limit: float = 32760.0 / vg.FULL_SCALE) -> float:
    np = _np()
    if not len(x):
        return 0.0
    return round(100.0 * float((np.abs(x) >= limit).sum()) / len(x), 3)


def envelope(x, ms: int = ENV_MS):
    """Linear RMS envelope at `ms` resolution."""
    np = _np()
    frame = vg.SAMPLE_RATE * ms // 1000
    n = len(x) // frame
    if n == 0:
        return np.zeros(0)
    blocks = x[:n * frame].astype(np.float64).reshape(n, frame)
    return np.sqrt((blocks * blocks).mean(axis=1))


def align(capture_env, source_env, max_lag: Optional[int] = None) -> Tuple[int, float]:
    """(lag, correlation): where the source's envelope sits in the capture's,
    in envelope steps, and the normalised correlation there (1 = the same
    shape). Envelopes are compared in dB above their own floors, so a quiet
    room and a loud clip line up by shape, not by level."""
    np = _np()
    a = 20.0 * np.log10(np.maximum(np.asarray(capture_env, dtype=np.float64), 1e-6))
    b = 20.0 * np.log10(np.maximum(np.asarray(source_env, dtype=np.float64), 1e-6))
    if len(a) < len(b) or not len(b):
        return 0, 0.0
    a = np.maximum(a - np.percentile(a, 10), 0.0)
    b = np.maximum(b - np.percentile(b, 10), 0.0)
    b = b - b.mean()
    nb = math.sqrt(float((b * b).sum())) or 1.0
    lags = len(a) - len(b) + 1
    if max_lag is not None:
        lags = min(lags, max_lag + 1)
    best, best_lag = -2.0, 0
    # A plain loop over FFT correlation keeps the normalisation per window exact.
    corr = np.correlate(a, b, mode="valid")[:lags]
    csum = np.concatenate([[0.0], np.cumsum(a)])
    csq = np.concatenate([[0.0], np.cumsum(a * a)])
    n = len(b)
    for lag in range(lags):
        seg_sum = csum[lag + n] - csum[lag]
        seg_sq = csq[lag + n] - csq[lag]
        var = seg_sq - seg_sum * seg_sum / n
        if var <= 1e-9:
            continue
        value = float(corr[lag]) / (math.sqrt(var) * nb)
        if value > best:
            best, best_lag = value, lag
    return best_lag, round(max(best, 0.0), 3)


def snr_db(x, speech_mask) -> Optional[float]:
    """Mean power where `speech_mask` (per 80 ms frame) is true over where it is
    false, in dB; None when either side is empty."""
    np = _np()
    levels = frame_levels(x)
    mask = np.asarray(speech_mask[:len(levels)], dtype=bool)
    if not mask.any() or mask.all():
        return None
    p = 10.0 ** (levels / 10.0)
    return round(db(float(p[mask].mean())) - db(float(p[~mask].mean())), 1)


# ── the spotter's own score ──────────────────────────────────────────────────


class ThresholdSweep:
    """The keyword spotter run on a stretch of audio at several trigger
    thresholds, to find the highest at which the phrase still fires.

    The phrase is added to each stream with its own `#threshold` and
    `:boost` (sherpa-onnx's per-keyword syntax), so one loaded model serves
    every setting; the spotter's file holds only a dummy keyword.

    Contract:
      Inputs:  files: voice_engines.model_files(..., WAKE_MODEL, (encoder,
               decoder, joiner, tokens)); wake_tokens: the "^"-form phrase;
               keywords_path: where the dummy keyword line goes (config).
      Outputs: fires(x, threshold) -> bool; score(x) -> the highest
               threshold that fires (0.0: none down to `low`).
    Implements: LLR-1554.
    """

    def __init__(self, files: Dict[str, str], wake_tokens: str, keywords_path: str, boost: float = 1.0,
                 trailing_blanks: int = 1, max_active_paths: int = 4, threads: int = 1,
                 dither_dbfs: float = -70.0, prime_ms: int = 0):
        np = _np()
        import sherpa_onnx
        self._np = np
        known = ve.read_tokens(files["tokens"])
        self.phrase = ve.keyword_line(wake_tokens, PROBE_LABEL, known).rsplit(" @", 1)[0]
        with open(keywords_path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(DUMMY_KEYWORD + "\n")
        self.boost = boost
        self._spotter = sherpa_onnx.KeywordSpotter(
            tokens=files["tokens"], encoder=files["encoder"], decoder=files["decoder"], joiner=files["joiner"],
            keywords_file=keywords_path, num_threads=threads, max_active_paths=max_active_paths,
            keywords_score=1.0, keywords_threshold=0.99, num_trailing_blanks=trailing_blanks, provider="cpu")
        peak = 0.0 if dither_dbfs <= -120 else float(10 ** (dither_dbfs / 20.0) * 3 ** 0.5)
        self._hiss = (np.random.RandomState(0x9E3779B9 & 0x7FFFFFFF).uniform(-peak, peak, vg.SAMPLE_RATE)
                      .astype(np.float32)) if peak else None
        self.prime = vg.bytes_for(prime_ms) // vg.SAMPLE_BYTES
        self.runs = 0

    def keyword(self, threshold: float, boost: Optional[float] = None, phrase: Optional[str] = None) -> str:
        return "%s :%g #%g @%s" % (phrase or self.phrase, self.boost if boost is None else boost, threshold,
                                   PROBE_LABEL)

    def fire_times(self, x, threshold: float, boost: Optional[float] = None,
                   phrase: Optional[str] = None) -> List[float]:
        """Seconds into `x` at which the phrase fired at this setting."""
        np = self._np
        stream = self._spotter.create_stream(self.keyword(threshold, boost, phrase))
        self.runs += 1
        fired = []
        frame = vg.FRAME_SAMPLES
        scratch = np.zeros(frame, dtype=np.float32)
        quiet = np.zeros(frame, dtype=np.float32)
        try:
            for at in range(-self.prime, len(x), frame):
                piece = x[at:at + frame] if at >= 0 else quiet[:min(frame, -at)]
                if len(piece) != len(scratch):
                    scratch = np.zeros(len(piece), dtype=np.float32)
                scratch[:] = piece
                if self._hiss is not None:
                    start = at % len(self._hiss)
                    scratch += np.resize(np.roll(self._hiss, -start), len(piece))
                stream.accept_waveform(vg.SAMPLE_RATE, scratch)
                while self._spotter.is_ready(stream):
                    self._spotter.decode_stream(stream)
                    if self._spotter.get_result(stream) == PROBE_LABEL:
                        fired.append(max(0, at + len(piece)) / float(vg.SAMPLE_RATE))
                        self._spotter.reset_stream(stream)
        finally:
            scratch.fill(0)
        return fired

    def fires(self, x, threshold: float, boost: Optional[float] = None, phrase: Optional[str] = None) -> bool:
        return bool(self.fire_times(x, threshold, boost, phrase))

    def score(self, x, low: float = 0.02, high: float = 0.98, steps: int = 6, boost: Optional[float] = None,
              phrase: Optional[str] = None) -> float:
        """The highest trigger threshold in low..high at which the phrase fires
        (to within (high-low)/2**steps), 0.0 when it does not fire at `low`."""
        if not self.fires(x, low, boost, phrase):
            return 0.0
        if self.fires(x, high, boost, phrase):
            return round(high, 3)
        lo, hi = low, high
        for _ in range(steps):
            mid = (lo + hi) / 2.0
            if self.fires(x, mid, boost, phrase):
                lo = mid
            else:
                hi = mid
        return round(lo, 3)


class EpochRecorder:
    """Wraps a wake-word engine and keeps, in memory, what it was fed since its
    last reset ("an epoch"): the production pipeline decides when the engine
    runs, and each epoch can then be scored with ThresholdSweep. The audio is
    the caller's to wipe(); `limit_sec` bounds each epoch.

    `now_ms` is set by the caller before each frame, so an epoch knows when it
    started on the caller's clock."""

    def __init__(self, wake, limit_sec: float = 20.0):
        self.wake = wake
        self.limit = vg.bytes_for(limit_sec * 1000)
        self.now_ms = 0
        self.epochs = []   # type: List[Dict[str, object]]
        self._current = None   # type: Optional[Dict[str, object]]

    def process(self, frame) -> bool:
        if self._current is None:
            self._current = {"start_ms": self.now_ms - vg.ms_for(len(frame)), "audio": bytearray(), "fired_ms": None}
        audio = self._current["audio"]
        if len(audio) + len(frame) <= self.limit:      # type: ignore[arg-type]
            audio.extend(frame)                         # type: ignore[union-attr]
        fired = self.wake.process(frame)
        if fired:
            self._current["fired_ms"] = self.now_ms
            self._close()
        return fired

    def _close(self) -> None:
        if self._current is not None:
            self.epochs.append(self._current)
            self._current = None

    def reset(self) -> None:
        self._close()
        self.wake.reset()

    def finish(self) -> None:
        self._close()

    def wipe(self) -> None:
        self._close()
        for epoch in self.epochs:
            vg.wipe_bytes(epoch["audio"])
            del epoch["audio"][:]                       # type: ignore[union-attr]
        self.epochs = []


# ── front ends tried ahead of the wake word ──────────────────────────────────


def highpass(x, cut_hz: float = 100.0):
    """A whole-array high-pass (FFT; the offline comparison only)."""
    np = _np()
    if not len(x):
        return x.copy()
    spec = np.fft.rfft(x.astype(np.float64))
    freqs = np.fft.rfftfreq(len(x), 1.0 / vg.SAMPLE_RATE)
    ramp = np.clip((freqs - cut_hz * 0.5) / (cut_hz * 0.5), 0.0, 1.0)
    out = np.fft.irfft(spec * ramp, n=len(x)).astype(np.float32)
    spec[:] = 0
    return out


def normalise(x, target_dbfs: float = -23.0, max_gain_db: float = 30.0, frame: int = vg.FRAME_SAMPLES):
    """A slow automatic gain: each 80 ms frame scaled so the loudest recent
    second sits at `target_dbfs` (peak-hold over 1 s, gain capped)."""
    np = _np()
    levels = frame_levels(x, frame)
    if not len(levels):
        return x.copy()
    hold = np.array([levels[max(0, i - 12):i + 1].max() for i in range(len(levels))])
    gain_db = np.minimum(target_dbfs - hold, max_gain_db)
    gains = 10.0 ** (np.repeat(gain_db, frame) / 20.0)
    out = x.astype(np.float64).copy()
    out[:len(gains)] *= gains
    return np.clip(out, -1.0, 1.0).astype(np.float32)


def denoise(x, floor_frames: int = 25, over: float = 1.5, keep: float = 0.15, size: int = 512):
    """Light spectral subtraction: the room's spectrum is the 10th percentile of
    each bin over the array; subtract `over` times it, keep at least `keep` of
    the bin. Overlap-add with a Hann window (numpy only)."""
    np = _np()
    if len(x) < size * 2:
        return x.copy()
    hop = size // 2
    window = np.hanning(size)
    count = 1 + (len(x) - size) // hop
    idx = np.arange(size)[None, :] + hop * np.arange(count)[:, None]
    spec = np.fft.rfft(x.astype(np.float64)[idx] * window, axis=1)
    mag = np.abs(spec)
    noise = np.percentile(mag, 10, axis=0)
    gain = np.maximum(1.0 - over * noise[None, :] / np.maximum(mag, 1e-9), keep)
    frames = np.fft.irfft(spec * gain, n=size, axis=1) * window
    out = np.zeros(len(x))
    norm = np.zeros(len(x))
    for i in range(count):
        out[i * hop:i * hop + size] += frames[i]
        norm[i * hop:i * hop + size] += window * window
    out /= np.maximum(norm, 1e-6)
    for array in (spec, frames, mag, gain):
        array.fill(0)
    result = out.astype(np.float32)
    out.fill(0)
    return result


FRONT_ENDS = {
    "none": lambda x: x.copy(),
    "hp100": lambda x: highpass(x, 100.0),
    "norm": normalise,
    "hp100+norm": lambda x: normalise(highpass(x, 100.0)),
    "denoise": denoise,
}


def pcm_of(x) -> bytearray:
    """A float array as 16-bit little-endian bytes (clipped), written straight
    into a bytearray the caller can wipe."""
    np = _np()
    out = bytearray(len(x) * vg.SAMPLE_BYTES)
    np.frombuffer(out, dtype="<i2")[:] = np.clip(x, -1.0, 32767.0 / 32768.0) * 32768.0
    return out


# ── one stretch through the hub's pipeline, scored ───────────────────────────


class NoText:
    """Speech-to-text that hears nothing: scoring never makes a transcript."""

    def transcribe(self, _audio) -> str:
        return ""


class WindowScorer:
    """A stretch of audio through the hub's own pipeline (gate, wake word; no
    speech-to-text, no post), then every stretch the engine was fed scored
    with ThresholdSweep.

    Contract:
      Inputs:  make_pipeline(wake) -> voice_session.Pipeline (the listener's
               new_pipeline with these settings and NoText); wake: the
               production engine; sweep: a ThresholdSweep on the same model.
      Outputs: run(pcm, lead_ms) -> {fired, fires, fire_ms (after lead_ms),
               score (the best epoch's), epochs}. The epochs' audio is wiped
               before this returns.
    Implements: LLR-1554.
    """

    def __init__(self, make_pipeline, wake, sweep: ThresholdSweep):
        self.make_pipeline, self.wake, self.sweep = make_pipeline, wake, sweep

    def run(self, pcm: bytes, lead_ms: int = 2000, score: bool = True) -> Dict[str, object]:
        import voice_session as vs
        recorder = EpochRecorder(self.wake)
        self.wake.reset()
        pipeline = self.make_pipeline(recorder)
        now, fired_at = 0, []
        try:
            for at in range(0, len(pcm) - vg.FRAME_BYTES + 1, vg.FRAME_BYTES):
                now += vg.FRAME_MS
                recorder.now_ms = now
                frame = bytearray(pcm[at:at + vg.FRAME_BYTES])
                try:
                    for event in pipeline.feed(frame, now):
                        if event.get("show") == vs.SHOW_LISTENING:
                            fired_at.append(now - lead_ms)
                finally:
                    vg.wipe_bytes(frame)
            recorder.finish()
            scores = []
            for epoch in recorder.epochs:
                if score and len(epoch["audio"]):          # type: ignore[arg-type]
                    x = to_float(epoch["audio"])
                    try:
                        scores.append(self.sweep.score(x))
                    finally:
                        x.fill(0)
        finally:
            recorder.wipe()
            pipeline.disarm()
        return {"fired": bool(fired_at), "fires": len(fired_at), "fire_ms": fired_at[0] if fired_at else None,
                "score": max(scores) if scores else 0.0, "epochs": len(scores)}


# ── the room between a loudspeaker and the microphone, as numbers ────────────


def refine_lag(capture, source, coarse: int, search: int = 1600) -> int:
    """The sample offset of `source` in `capture` near `coarse` (+-search samples),
    by FFT cross-correlation of the waveforms."""
    np = _np()
    lo = max(0, coarse - search)
    hi = min(len(capture), coarse + len(source) + search)
    seg = capture[lo:hi].astype(np.float64)
    src = source.astype(np.float64)
    corr = None
    try:
        if len(seg) < len(src) or not len(src):
            return coarse
        size = 1 << int(math.ceil(math.log2(len(seg) + len(src))))
        corr = np.fft.irfft(np.fft.rfft(seg, size) * np.conj(np.fft.rfft(src, size)), size)   # the whole buffer
        return lo + int(np.argmax(np.abs(corr[:len(seg) - len(src) + 1])))
    finally:
        seg.fill(0)                 # a copy of the room
        src.fill(0)
        if corr is not None:
            corr.fill(0)


def channel_estimate(capture, source, offset: int, ir_ms: int = 600) -> Dict[str, object]:
    """What the room and the equipment did to `source`, from the capture aligned
    at `offset`: a regularised deconvolution gives an impulse response, from
    which only numbers are kept: the direct-to-reverberant ratio, the early
    decay time, C50 and the delay of the strongest path. The response itself
    is wiped. Implements: LLR-1554."""
    np = _np()
    n = len(source)
    seg = capture[offset:offset + n].astype(np.float64)
    if len(seg) < max(vg.SAMPLE_RATE, n // 2):
        seg.fill(0)
        return {}
    src = H = C = full = h = energy = schroeder = None
    try:
        src = source[:len(seg)].astype(np.float64)
        size = 1 << int(math.ceil(math.log2(len(seg) * 2)))
        S = np.fft.rfft(src, size)
        C = np.fft.rfft(seg, size)
        power = np.abs(S) ** 2
        H = C * np.conj(S) / (power + 1e-3 * power.mean())
        full = np.fft.irfft(H, size)
        keep = int(ir_ms * vg.SAMPLE_RATE / 1000)
        pre = int(0.02 * vg.SAMPLE_RATE)
        h = np.concatenate([full[-pre:], full[:keep]])    # 20 ms before the alignment point too
        peak = int(np.argmax(np.abs(h)))
        energy = h * h
        w = int(0.0025 * vg.SAMPLE_RATE)
        direct = float(energy[max(0, peak - w):peak + w + 1].sum())
        late = float(energy[peak + w + 1:].sum())
        e50 = float(energy[max(0, peak - w):peak + int(0.05 * vg.SAMPLE_RATE)].sum())
        after50 = float(energy[peak + int(0.05 * vg.SAMPLE_RATE):].sum())
        tail = energy[peak:]
        schroeder = np.cumsum(tail[::-1])[::-1]
        schroeder_db = 10.0 * np.log10(np.maximum(schroeder / max(schroeder[0], 1e-20), 1e-12))
        below10 = np.nonzero(schroeder_db <= -10.0)[0]
        edt = (6.0 * below10[0] / vg.SAMPLE_RATE) if len(below10) else None
        out = {"drr_db": round(db(direct) - db(late), 1) if late > 0 else None,
               "c50_db": round(db(e50) - db(after50), 1) if after50 > 0 else None,
               "edt_s": round(edt, 2) if edt is not None else None,
               "peak_ms": round(1000.0 * (peak - pre) / vg.SAMPLE_RATE, 1)}
        return out
    finally:
        for array in (seg, src, H, C, full, h, energy, schroeder):
            if array is not None:
                array.fill(0)


def mask_from_envelope(env, env_ms: int, frames: int, over_db: float = 15.0):
    """Per-80 ms-frame speech mask from a source envelope: within `over_db` of its loudest."""
    np = _np()
    out = np.zeros(frames, dtype=bool)
    if not len(env) or env_ms <= 0 or vg.FRAME_MS % env_ms:
        return out
    e = 20.0 * np.log10(np.maximum(np.asarray(env, dtype=np.float64), 1e-6))
    on = e >= e.max() - over_db
    step = vg.FRAME_MS // env_ms
    for i in range(min(frames, len(on) // step)):
        out[i] = bool(on[i * step:(i + 1) * step].any())
    return out


def window(x, start: int, end: int):
    """x[start:end] with zeros where it runs off either end."""
    np = _np()
    out = np.zeros(max(0, end - start), dtype=np.float32)
    a, b = max(0, start), min(len(x), end)
    if b > a:
        out[a - start:b - start] = x[a:b]
    return out


def analyse_capture(capture, reference: Dict[str, object], source=None, scorers=None,
                    front_ends: Sequence[str] = ("none",), lead_ms: int = 2000,
                    tail_ms: int = 1500) -> Dict[str, object]:
    """Everything `probe` prints, from a capture held in memory.

    Contract:
      Inputs:  capture: float32 array of the room (the caller wipes it);
               reference: the played schedule's numbers (voice_wake_eval
               `reference`): env_ms, envelope, events [{start_ms, end_ms,
               kind, label}], optional bands per event as played; source:
               the played waveform (synthetic schedules only) for the room's
               impulse numbers; scorers: {variant name: WindowScorer};
               front_ends: names in FRONT_ENDS.
      Outputs: a dict of numbers and labels: never audio, never text.
    Implements: LLR-1554.
    """
    np = _np()
    env_ms = int(reference.get("env_ms", ENV_MS))
    src_env = np.asarray(reference["envelope"], dtype=np.float64)
    cap_env = envelope(capture, env_ms)
    lag, corr = align(cap_env, src_env)
    offset = lag * env_ms * vg.SAMPLE_RATE // 1000
    if source is not None and len(source):
        offset = refine_lag(capture, source, offset)
    levels = frame_levels(capture)
    result = {"seconds_heard": round(len(capture) / float(vg.SAMPLE_RATE), 1),
              "clipped_pct": clipped_pct(capture),
              "level_dbfs": {q: round(float(np.percentile(levels, int(q[1:]))), 1) for q in ("p10", "p50", "p90", "p99")}
              if len(levels) else {},
              "found_at_s": round(offset / float(vg.SAMPLE_RATE), 2), "envelope_correlation": corr,
              "events": []}   # type: Dict[str, object]
    if source is not None and len(source):
        result["channel"] = channel_estimate(capture, source, offset)
    played_bands = reference.get("bands") or []
    fires_outside = {}   # type: Dict[str, int]
    step = env_ms * vg.SAMPLE_RATE // 1000
    shift = 0                                         # samples: the last event's local correction carries on
    for index, event in enumerate(reference["events"]):     # type: ignore[union-attr]
        # The capture's timeline can drift or drop against the schedule's (the relay's audio is not
        # sample-locked to MINI-SERV's player), so each event is found again within +-LOCAL_SEARCH_MS of where
        # the whole-schedule alignment (plus the previous event's correction) puts it, by its own envelope.
        e0, e1 = int(event["start_ms"]) // env_ms, int(event["end_ms"]) // env_ms
        lo_ms = int(event["start_ms"]) - LOCAL_SEARCH_MS
        expected = offset + shift + lo_ms * vg.SAMPLE_RATE // 1000
        origin = max(0, expected // step)             # the search window's first envelope step
        span = cap_env[origin:origin + (e1 - e0) + 2 * LOCAL_SEARCH_MS // env_ms]
        local_lag, local_corr, applied = 0, 0.0, False
        if e1 > e0 and len(span) >= e1 - e0:          # the window can hold the whole event
            local_lag, local_corr = align(span, src_env[e0:e1])
            if local_corr >= LOCAL_MIN_CORRELATION:   # align's lag is 0..len(span)-len(event): inside the window
                shift = (origin + local_lag) * step - (offset + int(event["start_ms"]) * vg.SAMPLE_RATE // 1000)
                applied = True
        start = offset + shift + int(event["start_ms"]) * vg.SAMPLE_RATE // 1000
        end = offset + shift + int(event["end_ms"]) * vg.SAMPLE_RATE // 1000
        clip = window(capture, start, end)
        before = window(capture, start - vg.SAMPLE_RATE, start - vg.SAMPLE_RATE // 10)
        after1 = window(capture, end + vg.SAMPLE_RATE * 3 // 10, end + vg.SAMPLE_RATE * 13 // 10)
        after3 = window(capture, end + vg.SAMPLE_RATE * 3, end + vg.SAMPLE_RATE * 4)
        ctx = None
        try:
            lv = frame_levels(clip)
            ev_env = src_env[int(event["start_ms"]) // env_ms:int(event["end_ms"]) // env_ms]
            mask = mask_from_envelope(ev_env, env_ms, len(lv)) if len(ev_env) else np.zeros(len(lv), dtype=bool)
            p = 10.0 ** (lv / 10.0) if len(lv) else np.zeros(0)
            speech_db = db(float(p[mask].mean())) if mask.any() else None
            room_db = db(float((before.astype(np.float64) ** 2).mean())) if len(before) else None
            row = {"label": event.get("label", "event-%d" % (index + 1)), "kind": event.get("kind", "other"),
                   "shift_ms": round(1000.0 * shift / vg.SAMPLE_RATE), "local_correlation": local_corr,
                   "shift_applied": applied,
                   # Where the event sits in the capture, so a kept capture can be cut offline; an event that
                   # runs off either end was not heard whole and is left out of the summary.
                   "at_ms": round(1000.0 * start / vg.SAMPLE_RATE), "until_ms": round(1000.0 * end / vg.SAMPLE_RATE),
                   "in_capture": bool(start >= 0 and end <= len(capture)),
                   "speech_dbfs": round(speech_db, 1) if speech_db is not None else None,
                   "room_before_dbfs": round(room_db, 1) if room_db is not None else None,
                   "snr_db": round(speech_db - room_db, 1) if speech_db is not None and room_db is not None else None,
                   "room_after_0_3s_dbfs": round(db(float((after1.astype(np.float64) ** 2).mean())), 1),
                   "room_after_3s_dbfs": round(db(float((after3.astype(np.float64) ** 2).mean())), 1),
                   "clipped_pct": clipped_pct(clip), "bands_dbfs": band_db(clip),
                   "room_bands_dbfs": band_db(before)}   # type: Dict[str, object]
            if index < len(played_bands) and played_bands[index]:
                row["bands_change_db"] = {k: round(row["bands_dbfs"][k] - v, 1)        # type: ignore[index]
                                          for k, v in played_bands[index].items()        # type: ignore[union-attr]
                                          if k in row["bands_dbfs"]}                     # type: ignore[operator]
            if speech_db is not None and event.get("played_dbfs") is not None:
                row["gain_db"] = round(speech_db - float(event["played_dbfs"]), 1)
            if scorers:
                ctx = window(capture, start - lead_ms * vg.SAMPLE_RATE // 1000, end + tail_ms * vg.SAMPLE_RATE // 1000)
                scores = {}
                for name, scorer in scorers.items():
                    for fe in front_ends:
                        shaped = FRONT_ENDS[fe](ctx)            # always a new array, never ctx itself
                        pcm = pcm_of(shaped)
                        try:
                            got = scorer.run(pcm, lead_ms, score=row["kind"] == "wake")
                        finally:
                            vg.wipe_bytes(pcm)
                            shaped.fill(0)
                        key = name if fe == "none" else "%s+%s" % (name, fe)
                        scores[key] = {"fired": got["fired"], "score": got["score"], "fire_ms": got["fire_ms"]}
                        if row["kind"] != "wake" and got["fired"] and row["in_capture"]:
                            fires_outside[key] = fires_outside.get(key, 0) + got["fires"]
                row["wake"] = scores
        finally:
            for array in (clip, before, after1, after3) + ((ctx,) if ctx is not None else ()):
                array.fill(0)
        result["events"].append(row)                     # type: ignore[union-attr]
    if scorers:
        summary = {}
        wake_rows = [r for r in result["events"] if r["kind"] == "wake"]    # type: ignore[union-attr]
        heard = [r for r in wake_rows if r["in_capture"]]
        for key in (wake_rows[0]["wake"] if wake_rows else {}):
            got = [r["wake"][key] for r in heard]
            scores = sorted(g["score"] for g in got) or [0.0]
            summary[key] = {"fired": sum(1 for g in got if g["fired"]), "of": len(got),
                            "score_median": scores[len(scores) // 2], "score_min": scores[0],
                            "fires_on_other_events": fires_outside.get(key, 0),
                            "outside_capture": len(wake_rows) - len(heard)}
        result["wake_summary"] = summary
    return result
