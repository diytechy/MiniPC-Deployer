"""Face attribution against a household gallery: identity -> lighting -> embeddings.

ArcFace `w600k_r50` embeddings, L2-normalised, compared by cosine similarity (a dot
product). One set per lighting condition per identity: on day 1 the same person's
daylight and infrared faces barely matched (median 0.16-0.19) while matching within one
light (0.37-0.46). A face goes to the best identity at or above `threshold`, and only
when it beats every OTHER identity by `margin`; otherwise it is unknown.
"""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple

import numpy as np

PROFILE_LIGHTING = {
    "photo_daylight": "colour", "camera_colour": "colour",
    "synthetic_ir": "ir", "camera_ir": "ir",
}


class Gallery:
    def __init__(self, threshold: float = 0.30, margin: float = 0.05, thresholds=None):
        self.threshold, self.margin = threshold, margin
        self.thresholds = dict(thresholds or {})
        self.sets: Dict[str, Dict[str, np.ndarray]] = {}

    def add(self, identity: str, lighting: str, embeddings: np.ndarray) -> None:
        e = np.asarray(embeddings, dtype=np.float32).reshape(-1, 512)
        e = e / np.linalg.norm(e, axis=1, keepdims=True)
        cur = self.sets.setdefault(identity, {}).get(lighting)
        self.sets[identity][lighting] = e if cur is None else np.vstack([cur, e])

    def identities(self) -> List[str]:
        return sorted(self.sets)

    def profiles(self, lighting):
        """Return the profile banks available for a frame's lighting."""
        return {who: [matrix for key, matrix in sets.items() if PROFILE_LIGHTING.get(key, key) == lighting]
                for who, sets in self.sets.items()
                if any(PROFILE_LIGHTING.get(key, key) == lighting for key in sets)}

    def scores(self, emb: np.ndarray, lighting: Optional[str] = None) -> Dict[str, float]:
        """Best similarity per identity in the frame lighting, or across all sets if absent."""
        v = np.asarray(emb, dtype=np.float32).reshape(512)
        v = v / max(1e-6, float(np.linalg.norm(v)))
        profiles = self.profiles("colour" if lighting == "dim" else lighting)
        if not profiles:
            profiles = {who: list(sets.values()) for who, sets in self.sets.items()}
        return {who: max(float((g @ v).max()) for g in matrices) for who, matrices in profiles.items()}

    def attribute(self, emb: np.ndarray, lighting: Optional[str] = None) -> Tuple[Optional[str], float]:
        s = self.scores(emb, lighting)
        if not s:
            return None, 0.0
        ranked = sorted(s.items(), key=lambda kv: kv[1], reverse=True)
        who, best = ranked[0]
        second = ranked[1][1] if len(ranked) > 1 else -1.0
        if best >= self.thresholds.get(lighting, self.threshold) and best - second >= self.margin:
            return who, best
        return None, best
