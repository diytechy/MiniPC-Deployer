"""Leg motion: is the person on the deck walking, or standing still (at the bookshelf, say)?

A fixed patch of the frame just above the deck, where a walker's shins are, compared
between consecutive samples after normalising its brightness (so a light switched on or
the camera's infrared switch is not motion). Measured on day 1 (2026-11-10, keyframes
4 s apart): walking median 0.22-0.25 in daylight, lamp and infrared; standing at the
bookshelf 0.07-0.10; the empty corner 0.02-0.06.
"""
from __future__ import annotations

from typing import Optional, Tuple

import numpy as np

LEG_REGION = (0.715, 0.62, 0.795, 0.86)      # x0, y0, x1, y1 of the FULL frame
PATCH = (32, 64)                              # width, height after resizing


def leg_patch(grey_crop: np.ndarray, crop: Tuple[float, float, float, float],
              region: Tuple[float, float, float, float] = LEG_REGION) -> np.ndarray:
    """The leg patch from a greyscale image of `crop` (frame fractions), normalised."""
    import cv2
    h, w = grey_crop.shape[:2]
    X0, Y0, X1, Y1 = crop
    a = int((region[0] - X0) / (X1 - X0) * w)
    b = int((region[1] - Y0) / (Y1 - Y0) * h)
    c = int((region[2] - X0) / (X1 - X0) * w)
    d = int((region[3] - Y0) / (Y1 - Y0) * h)
    g = cv2.resize(grey_crop[b:d, a:c], PATCH, interpolation=cv2.INTER_AREA).astype(np.float32)
    return (g - g.mean()) / (g.std() + 1e-3)


def leg_motion(prev: Optional[np.ndarray], cur: np.ndarray) -> Optional[float]:
    return None if prev is None else round(float(np.abs(cur - prev).mean()), 4)
