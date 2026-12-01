"""The living-room treadmill detector's logic: depth gate, sessions, face attribution.

Pure Python (3.8+), no model or I/O code, so it can move into MiniPC-Deployer
`stack/camera-presence/` unchanged. Ruled by the Owner 2026-11-11 (DECISIONS_RATIFIED,
open-items A82): a body on the treadmill is the event; every face detected in the
session is attributed to the operator, another household member or unknown; the
KNOWN identity with the most attributed faces wins and unknowns never win; depth is
checked from the crop's geometry; at most one sample every 2 s.

Coordinates are fractions of the FULL camera frame (0..1), whatever crop the
detections came from. A body is (score, x0, y0, x1, y1); a face is (score, x0, y0,
x1, y1, identity) with identity None for unknown.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

Box = Tuple[float, float, float, float, float]          # score, x0, y0, x1, y1
Face = Tuple[float, float, float, float, float, Optional[str]]


@dataclass
class TreadmillConfig:
    """Defaults from day 1 (2026-11-10): the operator walking anchored at x 0.74-0.76,
    y 0.79-0.85 with a box 0.41-0.45 of the frame tall; seated people 0.27 tall; the
    infrared recliner false positive 0.13 tall at (0.79, 0.90)."""
    body_conf: float = 0.40
    # The deck: where a standing walker's bottom-centre lands. Nearer the camera the
    # feet sit lower in the frame; the shelves and wall stop anyone standing behind.
    deck_x: Tuple[float, float] = (0.72, 0.79)
    deck_y: Tuple[float, float] = (0.76, 0.88)
    # Size at that depth: a standing person. Seated people, small children and
    # furniture are shorter; someone between the camera and the corner is taller.
    height: Tuple[float, float] = (0.33, 0.56)
    open_after_sec: float = 120.0       # candidate evidence before a session opens
    close_after_sec: float = 60.0       # no candidate this long closes it
    max_x_spread: float = 0.03          # p10..p90 of the anchor x while opening
    # Walking, not standing: the median leg motion (gait.py) over the opening window. Day 1:
    # walking 0.22-0.25, standing at the bookshelf 0.07-0.10. 0 disables the check.
    min_gait: float = 0.15
    # Added 2026-11-11 evening: someone standing at the corner with a phone passed the depth gate in only 10
    # of the first 33 keyframes, and stepping in inflated the gait median of those few. A walker passes in
    # 84-100 %. The share of samples (one per `sample_sec`) that must pass the gate before a session opens.
    min_hit_ratio: float = 0.5
    sample_sec: float = 4.0
    face_conf: float = 0.50
    face_in_body_top: float = 0.40      # a walker's face centre lies in the top 40 % of the box
    min_known_faces: int = 5            # guards proposed 2026-11-11 (not ruled)
    min_lead_ratio: float = 2.0


def anchor(box: Box) -> Tuple[float, float]:
    _s, x0, _y0, x1, y1 = box
    return ((x0 + x1) / 2.0, y1)


def on_deck(box: Box, cfg: TreadmillConfig) -> bool:
    """The depth gate: a confident, standing-size body whose feet are on the deck."""
    score, _x0, y0, _x1, y1 = box
    if score < cfg.body_conf:
        return False
    ax, ay = anchor(box)
    h = y1 - y0
    return (cfg.deck_x[0] <= ax <= cfg.deck_x[1] and cfg.deck_y[0] <= ay <= cfg.deck_y[1]
            and cfg.height[0] <= h <= cfg.height[1])


def walker(bodies: Sequence[Box], cfg: TreadmillConfig) -> Optional[Box]:
    """The best body that passes the depth gate, if any."""
    ok = [b for b in bodies if on_deck(b, cfg)]
    return max(ok, key=lambda b: b[0]) if ok else None


def faces_of(body: Box, faces: Sequence[Face], cfg: TreadmillConfig) -> List[Face]:
    """Faces that belong to this body: centre inside it, in its top part."""
    _s, x0, y0, x1, y1 = body
    top = y0 + cfg.face_in_body_top * (y1 - y0)
    out = []
    for f in faces:
        if f[0] < cfg.face_conf:
            continue
        cx, cy = (f[1] + f[3]) / 2.0, (f[2] + f[4]) / 2.0
        if x0 <= cx <= x1 and y0 <= cy <= top:
            out.append(f)
    return out


def quantile(values: Sequence[float], q: float) -> float:
    s = sorted(values)
    if not s:
        return 0.0
    pos = q * (len(s) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def decide(tally: Dict[str, int], cfg: TreadmillConfig) -> Optional[str]:
    """The Owner's rule: the known identity with the most faces; unknowns never win.
    With the proposed guards: enough faces, and a clear lead over the runner-up."""
    known = sorted(((n, who) for who, n in tally.items() if who is not None and who != "unknown"), reverse=True)
    if not known or known[0][0] < cfg.min_known_faces:
        return None
    if len(known) > 1 and known[0][0] < cfg.min_lead_ratio * known[1][0]:
        return None
    return known[0][1]


@dataclass
class Session:
    start: float                     # first candidate sample (seconds, caller's clock)
    end: float                       # last candidate sample
    opened_at: float                 # when the open rule was met
    samples: int
    tally: Dict[str, int] = field(default_factory=dict)
    winner: Optional[str] = None

    @property
    def minutes(self) -> float:
        return (self.end - self.start) / 60.0


@dataclass
class Rejected:
    start: float
    end: float
    samples: int
    reason: str


class TreadmillDetector:
    """Feed one sample at a time (time order). `update` returns a closed Session or
    Rejected run when one ends, else None. Faces seen from a run's first sample count,
    so a session's tally covers it from its real start, not from when it opened."""

    def __init__(self, cfg: Optional[TreadmillConfig] = None):
        self.cfg = cfg or TreadmillConfig()
        self._reset()

    def _reset(self) -> None:
        self.run_start: Optional[float] = None
        self.last_hit: Optional[float] = None
        self.opened_at: Optional[float] = None
        self.xs: List[float] = []
        self.legs: List[float] = []
        self.samples = 0
        self.tally: Dict[str, int] = {}

    @property
    def active(self) -> bool:
        return self.opened_at is not None

    def _finish(self) -> object:
        if self.run_start is None:
            return None
        if self.opened_at is not None:
            done = Session(self.run_start, self.last_hit, self.opened_at, self.samples, dict(self.tally))
            done.winner = decide(done.tally, self.cfg)
        else:
            span = self.last_hit - self.run_start
            if span < self.cfg.open_after_sec:
                reason = "short (%.0f s)" % span
            elif self._gait() is not None and self._gait() < self.cfg.min_gait:
                reason = "not walking (leg motion %.2f)" % self._gait()
            elif self.samples < self.cfg.min_hit_ratio * (span / self.cfg.sample_sec + 1.0):
                reason = "intermittent (%d samples in %.0f s)" % (self.samples, span)
            else:
                reason = "unsteady"
            done = Rejected(self.run_start, self.last_hit, self.samples, reason)
        self._reset()
        return done

    def _gait(self) -> Optional[float]:
        recent = self.legs[-max(3, int(self.cfg.open_after_sec / 4.0)):]
        return quantile(recent, 0.5) if recent else None

    def update(self, t: float, bodies: Sequence[Box], faces: Sequence[Face] = (),
               leg_motion: Optional[float] = None) -> object:
        """leg_motion: gait.leg_motion for this sample (None when unknown). With no leg
        data at all the gait check is skipped, so a deployed detector must supply it."""
        cfg = self.cfg
        ended = None
        if self.last_hit is not None and t - self.last_hit >= cfg.close_after_sec:
            ended = self._finish()
        w = walker(bodies, cfg)
        if w is None:
            return ended
        if self.run_start is None:
            self.run_start = t
        self.last_hit = t
        self.samples += 1
        self.xs.append(anchor(w)[0])
        if leg_motion is not None:
            self.legs.append(leg_motion)
        for f in faces_of(w, faces, cfg):
            key = f[5] if f[5] is not None else "unknown"
            self.tally[key] = self.tally.get(key, 0) + 1
        if self.opened_at is None and t - self.run_start >= cfg.open_after_sec:
            recent = self.xs[-max(3, int(cfg.open_after_sec / 4.0)):]
            gait = self._gait()
            walking = cfg.min_gait <= 0 or gait is None or gait >= cfg.min_gait
            expected = (t - self.run_start) / cfg.sample_sec + 1.0
            steady_hits = self.samples >= cfg.min_hit_ratio * expected
            if quantile(recent, 0.9) - quantile(recent, 0.1) <= cfg.max_x_spread and walking and steady_hits:
                self.opened_at = t
        return ended

    def flush(self) -> object:
        """End of input (or a gap in the recording): close whatever is running."""
        return self._finish()
