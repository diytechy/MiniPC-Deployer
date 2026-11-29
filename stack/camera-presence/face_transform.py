"""WI-247. Frame lighting and the calibrated photograph-to-IR image transform."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math

import numpy as np


def classify_lighting(rgb, chroma_max, dim_luma=None):
    """Label a uint8 RGB crop `ir`, `colour` or `dim` from sampled Y and chroma."""
    import cv2

    small = cv2.resize(rgb, (32, 32), interpolation=cv2.INTER_AREA)
    yuv = cv2.cvtColor(small, cv2.COLOR_RGB2YUV).astype(np.float32)
    if float(np.abs(yuv[..., 1:] - 128).sum(axis=2).mean()) <= chroma_max:
        return "ir"
    if dim_luma is not None and float(yuv[..., 0].mean()) <= dim_luma:
        return "dim"
    return "colour"


@dataclass(frozen=True)
class InfraredCalibration:
    """Measured tone, native effective chip size, blur, noise and compression."""

    gamma: float
    contrast: float
    samples: int
    blur_sigma: float
    noise_sigma: float
    jpeg_quality: int
    weights: tuple = (0.70, 0.25, 0.05)
    offset: float = 0.0

    def __post_init__(self):
        if not (type(self.samples) is int and 8 <= self.samples <= 112
                and type(self.jpeg_quality) is int and 1 <= self.jpeg_quality <= 100
                and 0 < self.gamma <= 5 and 0 < self.contrast <= 5
                and -1 <= self.offset <= 1 and 0 <= self.blur_sigma <= 16 and 0 <= self.noise_sigma <= 64
                and len(self.weights) == 3 and all(0 <= w <= 1 for w in self.weights)
                and math.isclose(sum(self.weights), 1.0, abs_tol=1e-6)):
            raise ValueError("invalid infrared camera calibration")


def infrared_chip(rgb, calibration: InfraredCalibration):
    """Apply the measured IR camera response to a 112×112 uint8 ArcFace chip."""
    import cv2

    if rgb.shape != (112, 112, 3) or rgb.dtype != np.uint8:
        raise ValueError("expected an aligned RGB chip")
    c = calibration
    tone = (rgb.astype(np.float32) @ np.asarray(c.weights, dtype=np.float32)) / 255
    tone = np.clip((tone ** c.gamma - 0.5) * c.contrast + 0.5 + c.offset, 0, 1) * 255
    sensor = cv2.resize(tone, (c.samples, c.samples), interpolation=cv2.INTER_AREA)
    if c.blur_sigma:
        sensor = cv2.GaussianBlur(sensor, (0, 0), c.blur_sigma)
    if c.noise_sigma:
        seed = int.from_bytes(hashlib.blake2s(rgb.tobytes(), digest_size=8).digest(), "little")
        rng = np.random.default_rng(seed)
        sensor += rng.normal(0, c.noise_sigma, sensor.shape).astype(np.float32)
    sensor = np.clip(np.rint(sensor), 0, 255).astype(np.uint8)
    if c.jpeg_quality < 100:
        ok, jpeg = cv2.imencode(".jpg", sensor, [cv2.IMWRITE_JPEG_QUALITY, c.jpeg_quality])
        if not ok:
            raise ValueError("unable to apply calibrated compression")
        sensor = cv2.imdecode(jpeg, cv2.IMREAD_GRAYSCALE)
    grey = cv2.resize(sensor, (112, 112), interpolation=cv2.INTER_LINEAR)
    return np.repeat(grey[..., None], 3, axis=2)
