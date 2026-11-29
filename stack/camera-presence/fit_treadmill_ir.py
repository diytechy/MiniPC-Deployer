"""Fit WI-247 camera parameters using private aligned chips and held-out IR sessions."""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys

import numpy as np

from camera_presence import DEFAULT_MODEL_DIR, read_manifest, verify_model
from face_core import FaceModelError, OnnxFaceBackend
from face_transform import InfraredCalibration, infrared_chip
from household_gallery import DEFAULT_DIR, GalleryError, read_export
from private_state import write_json


def fit(candidates, scores, targets, sessions, threshold):
    """Choose on training folds and report positives and controls in held-out folds."""
    scores = np.asarray(scores)
    sessions = np.asarray(sessions)
    targets = np.asarray(targets)
    if (scores.shape != (len(candidates), len(targets)) or not np.isfinite(scores).all()
            or targets.dtype != bool or targets.ndim != 1 or sessions.shape != targets.shape
            or len(set(sessions[targets])) < 2 or len(set(sessions[~targets])) < 2):
        raise ValueError("need at least two labelled target and two control sessions")

    def best(mask):
        positive = mask & targets
        negative = mask & ~targets
        eligible = [i for i, row in enumerate(scores) if (row[negative] < threshold).all()]
        return max(eligible, key=lambda i: float(np.median(scores[i, positive])), default=None)

    held_out = np.full(len(targets), np.nan)
    for session in set(sessions):
        test = sessions == session
        selected = best(~test)
        if selected is not None:
            held_out[test] = scores[selected, test]
    full = best(np.full(len(targets), True))
    coverage = bool(np.isfinite(held_out).all())
    median = float(np.median(held_out[targets])) if coverage else None
    control_accepts = int((held_out[~targets] >= threshold).sum()) if coverage else None
    passes = coverage and full is not None and median > threshold and control_accepts == 0
    return (candidates[full] if passes else None,
            {"held_out_target_median_cosine": median, "held_out_control_accepts": control_accepts,
             "target_sessions": len(set(sessions[targets])), "control_sessions": len(set(sessions[~targets])),
             "passes": passes})


def main(argv=None):
    """Use on the hub with an account-only calibration dataset. Prints aggregate scores only."""
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--candidates", type=Path, required=True)
    cli.add_argument("--ir-chips", type=Path, required=True)
    cli.add_argument("--person-id", type=int, required=True)
    cli.add_argument("--gallery", default=DEFAULT_DIR)
    cli.add_argument("--models", default=DEFAULT_MODEL_DIR)
    cli.add_argument("--out", default="/var/lib/homehub-presence/treadmill-ir-calibration.json")
    args = cli.parse_args(argv)
    try:
        params = json.loads(args.candidates.read_text(encoding="utf-8"))
        chroma_max = float(params["chroma_max"])
        threshold = float(params.get("ir_threshold", 0.30))
        candidates = [InfraredCalibration(**spec) for spec in params["transforms"]]
        if not candidates or not 0 <= chroma_max <= 255 or not 0 < threshold < 1:
            raise ValueError("invalid parameter grid")
        with np.load(str(args.ir_chips), allow_pickle=False) as dataset:
            chips, targets, sessions = dataset["chips"], dataset["target"], dataset["session"]
        if chips.shape != (len(targets), 112, 112, 3) or chips.dtype != np.uint8 or sessions.dtype.kind != "U":
            raise ValueError("invalid IR sample dataset")
        person = read_export(args.gallery).people["p_%d" % args.person_id]
        if person.chips is None:
            raise ValueError("the export has no aligned face chips")
        manifest = read_manifest()
        det, rec = (verify_model(args.models, name, manifest) for name in ("det_500m.onnx", "w600k_r50.onnx"))
        embed = OnnxFaceBackend(det, rec)._embed
        probes = np.stack([embed(chip) for chip in chips])
        scores = []
        for candidate in candidates:
            references = np.stack([embed(infrared_chip(chip, candidate)) for chip in person.chips])
            scores.append((probes @ references.T).max(axis=1))
        winner, report = fit(candidates, scores, targets, sessions, threshold)
        report["photo_target_median_cosine"] = float(np.median((probes[targets] @ person.embeddings.T).max(axis=1)))
        if winner is not None:
            write_json(args.out, {"chroma_max": chroma_max, "transform": asdict(winner),
                                  "thresholds": {"ir": threshold}})
        print(json.dumps(report, sort_keys=True))
    except (OSError, GalleryError, FaceModelError, ValueError, KeyError, TypeError) as exc:
        print("treadmill IR calibration failed (%s)" % type(exc).__name__, file=sys.stderr)
        return 1
    return 0 if winner is not None else 1


if __name__ == "__main__":
    sys.exit(main())
