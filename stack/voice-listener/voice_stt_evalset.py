#!/usr/bin/env python3
"""voice_stt_evalset.py - builds and freezes the speech-to-text/wake evaluation set (DEV PC ONLY).

Everything in the set is SYNTHETIC speech (Windows' voices, Bruno's Piper placeholder voice) and one piece of the
harness's made-up music. Nothing is household audio. The set lives OUTSIDE every repository (X:\\voice-lab\\eval).

    python voice_stt_evalset.py build --out X:\\voice-lab\\eval [--epc-repo C:\\Projects\\EntertainmentPC]
        --piper-python PATH --program-dir DIR --piper-lines DIR --ffmpeg PATH
    python voice_stt_evalset.py verify --out X:\\voice-lab\\eval

`build` expects scripts\\voice\\New-SttEvalSet.ps1 (HomeHub) to have rendered clips\\<voice>\\*.wav and
render-windows.json already; it adds the Piper voice, the placeholder lines, the program audio and two false-wake
streams, then writes eval.json (per clip: file, sha256, kind positive|negative, voice, speaker, text, request, source,
split dev|test, form) and READY.txt. The split is by SPEAKER: david and zira are dev, mark and piper are test (but the Piper placeholder LINES, negatives only, alternate between dev and test: dev has heard that voice saying no wake phrase), so a
variant list or threshold tuned on dev is judged on voices it has never heard. `verify` re-hashes every file.
Python 3.8 compatible, standard library + numpy. Implements: SR-178.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import wave
from typing import Dict, List, Optional

RATE = 16000
DEV_SPEAKERS = ("david", "zira")
TEST_SPEAKERS = ("mark", "piper")
COMMANDS = ['show games', 'show movies', 'open music', 'show the piano', 'go to TV', 'open OtterTube',
            'play Example Radio', 'start the game library', 'open Example Films', 'launch Example Lessons',
            'open the Example Store', 'start the piano', 'show me games', 'please open movies', 'play movie',
            'bring up the TV', 'what is the weather tomorrow', 'turn the television off', 'switch to music',
            'open the screensaver']
NEAR = ['Hey, brown cow, show games.', 'Hey bro, no games today.', 'Bruno is a good name for a dog.',
        'Hey, you know, show games.', 'A bruised banana is fine.', 'Hey buddy, show the piano.']
STREAM_SEED = 11


def sha256_of(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def inside_checkout(path: str) -> Optional[str]:
    d = os.path.abspath(path)
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def read_wav(path: str):
    import numpy as np
    with wave.open(path, "rb") as handle:
        if handle.getframerate() != RATE or handle.getnchannels() != 1 or handle.getsampwidth() != 2:
            raise ValueError("%s is not 16 kHz mono 16-bit" % path)
        return np.frombuffer(handle.readframes(handle.getnframes()), dtype="<i2").astype("float32") / 32768.0


def write_wav(path: str, x) -> None:
    import numpy as np
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with wave.open(path, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(RATE)
        handle.writeframes((np.clip(x, -1.0, 32767.0 / 32768.0) * 32768.0).astype("<i2").tobytes())


def to_16k(ffmpeg: str, src: str, dst: str) -> None:
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    done = subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-y", "-i", src, "-vn", "-ac", "1", "-ar", str(RATE),
                           "-c:a", "pcm_s16le", dst], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    if done.returncode != 0:
        raise RuntimeError("ffmpeg could not convert %s" % os.path.basename(src))


def render_piper(out: str, piper_python: str, piper_helper: str, model: str, ffmpeg: str) -> List[Dict[str, object]]:
    """Bruno's placeholder voice (Piper en_US-ljspeech-high, length scale 1.1) says the same 20 commands and 26
    phrases. The words go to the helper in a jobs file in a temporary folder, as EntertainmentPC does."""
    entries = []     # type: List[Dict[str, object]]
    jobs, meta = [], []
    stage = tempfile.mkdtemp(prefix="stt-evalset-piper-")
    for i, c in enumerate(COMMANDS, 1):
        q = "?" if c.startswith("what") else "."
        for form, text in (("pause", "Hey Bruno, %s%s" % (c, q)), ("nopause", "Hey Bruno %s" % c),
                           ("nowake", c[0].upper() + c[1:] + q)):
            name = "%s-%02d" % (form, i)
            jobs.append({"text": text, "wav": os.path.join(stage, name + ".wav")})
            meta.append((name, form, text, c))
    for i, t in enumerate(NEAR, 1):
        name = "near-%02d" % i
        jobs.append({"text": t, "wav": os.path.join(stage, name + ".wav")})
        meta.append((name, "nowake", t, t))
    results = os.path.join(stage, "results.json")
    with open(os.path.join(stage, "jobs.json"), "w", encoding="utf-8", newline="\n") as handle:
        json.dump({"model": model, "lengthScale": 1.1, "expectVersion": "1.8.0", "results": results,
                   "leadMs": 50, "tailMs": 120, "jobs": jobs}, handle)
    done = subprocess.run([piper_python, "-I", "-B", piper_helper, os.path.join(stage, "jobs.json")],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=1800)
    if done.returncode != 0:
        raise RuntimeError("piper failed (exit %d)" % done.returncode)
    for job, (name, form, text, request) in zip(jobs, meta):
        dst = os.path.join(out, "clips", "piper", name + ".wav")
        to_16k(ffmpeg, job["wav"], dst)
        entries.append({"file": "clips/piper/%s.wav" % name, "speaker": "piper", "voice": "piper", "rate": "normal",
                        "form": form, "text": text, "request": request})
    for job in jobs:
        os.remove(job["wav"])
    return entries


def build_streams(out: str, groups: Dict[str, List[str]], music: str, seed: int = STREAM_SEED) -> Dict[str, Dict[str, object]]:
    """Two false-wake streams (dev, test): the group's clips in a seeded order, each brought to an RMS of -22..-30
    dBFS, 0.4-2.0 s of faint room hiss between them, the made-up music every 40 clips."""
    import numpy as np
    info = {}   # type: Dict[str, Dict[str, object]]
    for split, files in groups.items():
        rng = np.random.RandomState(seed + (1 if split == "test" else 0))
        order = list(files)
        rng.shuffle(order)
        parts, n_clips = [], 0
        hiss = lambda n: (rng.randn(n) * 10 ** (-65 / 20.0)).astype("float32")  # noqa: E731
        parts.append(hiss(RATE))
        for k, f in enumerate(order, 1):
            x = read_wav(os.path.join(out, f))
            voiced = x[np.abs(x) > 0.003]
            rms = float(np.sqrt(np.mean(voiced * voiced))) if len(voiced) else 1e-4
            target = 10 ** (rng.uniform(-30.0, -22.0) / 20.0)
            parts += [x * (target / max(rms, 1e-6)), hiss(int(RATE * rng.uniform(0.4, 2.0)))]
            n_clips += 1
            if k % 40 == 0:
                m = read_wav(os.path.join(out, music))
                mr = float(np.sqrt(np.mean(m * m))) or 1e-4
                parts += [m * (10 ** (-26 / 20.0) / mr), hiss(int(RATE * 1.0))]
                n_clips += 1
        whole = np.concatenate(parts)
        name = "clips/stream/program-%s.wav" % split
        write_wav(os.path.join(out, name), whole)
        info[split] = {"file": name, "clips": n_clips, "seconds": round(len(whole) / float(RATE), 1),
                       "seed": seed + (1 if split == "test" else 0)}
    return info


def build(args) -> int:
    out = os.path.abspath(args.out)
    if inside_checkout(out):
        print("refused: %s is inside a git checkout" % out, file=sys.stderr)
        return 2
    with open(os.path.join(out, "render-windows.json"), encoding="utf-8-sig") as handle:
        entries = json.load(handle)
    for e in entries:
        e["source"] = "windows-sapi (New-SttEvalSet.ps1; the phrases of EntertainmentPC New-SyntheticCommands.ps1)"
    entries += [dict(e, source="piper en_US-ljspeech-high, length 1.1 (Bruno's placeholder voice), the same phrases")
                for e in render_piper(out, args.piper_python, args.piper_helper, args.piper_model, args.ffmpeg)]
    # Bruno's placeholder lines (EntertainmentPC voice-trial\piper), as the false-wake record uses them.
    lines = sorted(f for f in os.listdir(args.piper_lines) if f.lower().endswith(".wav"))
    for i, name in enumerate(lines):
        dst = "clips/piper-lines/%s" % name
        to_16k(args.ffmpeg, os.path.join(args.piper_lines, name), os.path.join(out, dst))
        # speaker "piper" is test; the lines alternate so the dev side has negatives to tune on
        entries.append({"file": dst, "speaker": "piper-lines", "voice": "piper-lines", "rate": "normal", "form": "line",
                        "text": "(Bruno placeholder line %s)" % name[:-4], "request": "",
                        "source": "piper placeholder lines (EntertainmentPC voice-trial/piper)",
                        "split": "dev" if i % 2 == 0 else "test"})
    # The harness's program audio: made-up music and eight stretches of synthetic speech.
    music_dst = "clips/program/a-music.wav"
    to_16k(args.ffmpeg, os.path.join(args.program_dir, "a-music.wav"), os.path.join(out, music_dst))
    entries.append({"file": music_dst, "speaker": "music", "voice": "music", "rate": "normal", "form": "music",
                    "text": "(made-up music)", "request": "", "source": "EntertainmentPC voice-trial/program", "split": "dev"})
    for k in range(1, 9):
        name = "b-speech-%02d.wav" % k
        dst = "clips/program/" + name
        to_16k(args.ffmpeg, os.path.join(args.program_dir, name), os.path.join(out, dst))
        entries.append({"file": dst, "speaker": "program-speech", "voice": "program-speech", "rate": "normal",
                        "form": "program", "text": "(harness speech %d)" % k, "request": "",
                        "source": "EntertainmentPC voice-trial/program", "split": "dev" if k <= 4 else "test"})
    for e in entries:
        e.setdefault("split", "dev" if e["speaker"] in DEV_SPEAKERS else "test")
        e["kind"] = "positive" if e["form"] in ("pause", "nopause") else "negative"
        e["wake"] = e["kind"] == "positive"
    # The streams are made from the negative clips of each split (never from a positive).
    groups = {s: [e["file"] for e in entries if e["split"] == s and e["kind"] == "negative" and e["form"] != "music"]
              for s in ("dev", "test")}
    for split, files in groups.items():
        if not files or not any(e["split"] == split and e["kind"] == "positive" for e in entries):
            raise SystemExit("the %s split has no negatives or no positives: check the speaker names" % split)
    streams = build_streams(out, groups, music_dst)
    for split, s in streams.items():
        entries.append({"file": s["file"], "speaker": "program-stream", "voice": "program-stream", "rate": "normal",
                        "form": "stream", "text": "(false-wake stream: %d clips, %s s)" % (s["clips"], s["seconds"]),
                        "request": "", "source": "built from this set's negatives, seed %d" % s["seed"],
                        "split": split, "kind": "negative", "wake": False, "seconds": s["seconds"]})
    for e in entries:
        path = os.path.join(out, e["file"])
        x = read_wav(path)
        e["sha256"] = sha256_of(path)
        e["seconds"] = round(len(x) / float(RATE), 2)
    entries.sort(key=lambda e: e["file"])
    manifest = {"schema": "voice-stt-eval/1", "note": "SYNTHETIC speech only. Split by speaker: dev = %s, test = %s "
                "(piper-lines and program-speech alternate). Frozen: sha256 per file." % (", ".join(DEV_SPEAKERS), ", ".join(TEST_SPEAKERS)),
                "clips": entries}
    path = os.path.join(out, "eval.json")
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(manifest, handle, indent=1)
    counts = {}   # type: Dict[str, int]
    for e in entries:
        k = "%s/%s" % (e["split"], e["kind"])
        counts[k] = counts.get(k, 0) + 1
    seconds = {s: round(sum(e["seconds"] for e in entries if e["split"] == s and e["form"] == "stream") / 60.0, 1)
               for s in ("dev", "test")}
    with open(os.path.join(out, "READY.txt"), "w", encoding="utf-8", newline="\n") as handle:
        handle.write("STT lane evaluation set, frozen %s UTC.\nSYNTHETIC speech only (no household audio).\n"
                     "eval.json sha256 %s\nclips %d: %s\nfalse-wake streams (minutes): %s\n"
                     "split by speaker: dev %s; test %s\nverify: python voice_stt_evalset.py verify --out <this folder>\n"
                     % (__import__("datetime").datetime.utcnow().strftime("%Y-%m-%d %H:%M"), sha256_of(path), len(entries),
                        json.dumps(counts, sort_keys=True), json.dumps(seconds), ", ".join(DEV_SPEAKERS), ", ".join(TEST_SPEAKERS)))
    print(json.dumps({"clips": len(entries), "counts": counts, "stream_minutes": seconds}))
    return 0


def verify(args) -> int:
    out = os.path.abspath(args.out)
    with open(os.path.join(out, "eval.json"), encoding="utf-8") as handle:
        manifest = json.load(handle)
    bad = []
    for e in manifest["clips"]:
        path = os.path.join(out, e["file"])
        if not os.path.exists(path) or sha256_of(path) != e["sha256"]:
            bad.append(e["file"])
    ready = os.path.join(out, "READY.txt")
    if os.path.exists(ready):      # the labels are frozen too: eval.json against the hash READY.txt recorded
        with open(ready, encoding="utf-8") as handle:
            stamped = [w for line in handle if line.startswith("eval.json sha256") for w in line.split()[2:3]]
        if stamped and stamped[0] != sha256_of(os.path.join(out, "eval.json")):
            bad.append("eval.json")
    print(json.dumps({"clips": len(manifest["clips"]), "mismatched": bad}))
    return 1 if bad else 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--out", required=True)
    b.add_argument("--piper-python", required=True)
    b.add_argument("--piper-helper", required=True)
    b.add_argument("--piper-model", required=True)
    b.add_argument("--piper-lines", required=True)
    b.add_argument("--program-dir", required=True)
    b.add_argument("--ffmpeg", required=True)
    v = sub.add_parser("verify")
    v.add_argument("--out", required=True)
    args = p.parse_args(argv)
    return build(args) if args.cmd == "build" else verify(args)


if __name__ == "__main__":
    sys.exit(main())
