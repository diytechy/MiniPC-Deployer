"""WI-248. Session-median stature as a veto on identities chosen by faces."""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
import re

from private_state import write_json
from treadmill import quantile

AGE_SEC = 90 * 86400


@dataclass(frozen=True)
class Estimate:
    """Median standing box height in cm, with interdecile spread."""

    cm: float
    spread_cm: float


def configured_heights(text):
    """Parse whitespace-separated <person_id>:<cm> pairs without exposing the values."""
    result = {}
    for pair in text.replace(",", " ").split():
        match = re.fullmatch(r"([1-9][0-9]*):([0-9]+(?:\.[0-9]+)?)", pair)
        if not match or not 30 <= float(match[2]) <= 260 or "p_" + match[1] in result:
            raise ValueError("expected unique person IDs with stature between 30 and 260 cm")
        result["p_" + match[1]] = float(match[2])
    return result


class StatureFilter:
    """Fixed height bands with short-lived refinements from agreeing sessions."""

    def __init__(self, heights, cm_per_fraction, tolerance_cm, path=None):
        self.heights = heights
        self.scale, self.tolerance_cm = cm_per_fraction, tolerance_cm
        self.path = path
        self.history = {}
        if path is not None and path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("invalid stature history")
            for who, samples in data.items():
                if who in self.heights:
                    self.history[who] = [(t, cm) for t, cm in samples
                                         if math.isfinite(t) and math.isfinite(cm)]

    @property
    def minimum_fraction(self):
        """Smallest configured standing band lower edge, in full-frame fractions."""
        return ((min(self.heights.values()) - self.tolerance_cm) / self.scale
                if self.heights and self.scale else None)

    def estimate(self, fractions):
        """Measure the median and range between the 10th and 90th percentiles."""
        if not fractions or self.scale is None:
            return None
        return Estimate(quantile(fractions, 0.5) * self.scale,
                        (quantile(fractions, 0.9) - quantile(fractions, 0.1)) * self.scale)

    def recent(self, who, now):
        """The attributed samples still within their calibration age."""
        return [(t, cm) for t, cm in self.history.get(who, ()) if 0 <= now - t <= AGE_SEC]

    def agrees(self, who, estimate, now):
        """True for an agreeing band, False for a conflict or None without calibration."""
        if estimate is None or who not in self.heights:
            return None
        samples = [cm for _, cm in self.recent(who, now)]
        if len(samples) >= 3:
            low, high = quantile(samples, 0.1), quantile(samples, 0.9)
        else:
            low = high = self.heights[who]
        return low - self.tolerance_cm <= estimate.cm <= high + self.tolerance_cm

    def remember(self, who, estimate, now):
        """Persist an agreeing observation for later sessions."""
        if self.agrees(who, estimate, now) is not True:
            return
        self.history = {key: self.recent(key, now) for key in self.history}
        self.history.setdefault(who, []).append((now, estimate.cm))
        if self.path is not None:
            write_json(self.path, self.history)
