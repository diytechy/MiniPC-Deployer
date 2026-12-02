"""WI-247–249. On-deck gait, per-frame attribution and the private live state."""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import time
import uuid

import numpy as np

from face_transform import InfraredCalibration, classify_lighting, infrared_chip
from gallery import Gallery
import gait
from private_state import write_json
import treadmill

SAMPLE_SEC = 2.0
DIM_LUMA = 60
DIM_GAIT = 0.12


def _iso(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def gait_floor(luma, normal):
    """Use the threshold measured in one dim lamp's scene (WI-219)."""
    return min(DIM_GAIT, normal) if luma < DIM_LUMA else normal


class FaceProfiles:
    """Build the photo and optional camera-specific infrared banks from one export."""

    def __init__(self, state_dir, backend, log):
        self.path = Path(state_dir) / "treadmill-ir-calibration.json"
        self.backend, self.log = backend, log

    def prepare(self, household):
        """Called on the gallery worker. An invalid calibration leaves photo matching available."""
        calibration, thresholds, chroma_max = None, {}, 2.0
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            calibration = InfraredCalibration(**raw["transform"])
            chroma_max = float(raw["chroma_max"])
            thresholds = {key: float(value) for key, value in raw.get("thresholds", {}).items()}
            if not 0 <= chroma_max <= 255 or any(not 0 <= value <= 1 for value in thresholds.values()):
                raise ValueError("invalid lighting fit")
        except FileNotFoundError:
            pass
        except (OSError, KeyError, TypeError, ValueError):
            self.log("treadmill gallery: invalid IR calibration; using available profiles")
            calibration, thresholds, chroma_max = None, {}, 2.0
        gallery = Gallery(thresholds=thresholds)
        for who, person in household.people.items():
            gallery.add(who, "photo_daylight", person.embeddings)
            if calibration is None or person.chips is None:
                continue
            try:
                ir = []
                for chip in person.chips:
                    ir.append(self.backend._embed(infrared_chip(chip, calibration)))
                    # The calibration pass shares the same core as presence.
                    time.sleep(0.25)
                gallery.add(who, "synthetic_ir", ir)
            except Exception as exc:
                self.log("treadmill gallery: IR profile unavailable (%s)" % type(exc).__name__)
        return gallery, chroma_max


class LiveTreadmill:
    """Use the replayed session detector on main keyframes and publish treadmill.json."""

    def __init__(self, cfg, crop, state_dir, stature, backend, samples, self_enrol, log,
                 session_report=None, operator_key=None):
        self.detector = treadmill.TreadmillDetector(replace(cfg))
        self.normal_gait = cfg.min_gait
        self.crop = crop
        self.region = self._leg_region(cfg)
        self.backend = backend
        self.stature = stature
        self.samples, self.self_enrol = samples, self_enrol
        self.state_path = Path(state_dir) / "treadmill.json"
        self.log = log
        self.report, self.operator_key = session_report, operator_key
        self.household = self.reference = None
        self.chroma_max = 2.0
        self.gallery = Gallery()
        self.previous_patch = self.previous_sample = self.previous_light = None
        self.samples_revision = None
        self.next_samples_poll = 0.0
        self.last_record = None
        self._reset_evidence()
        self._publish(self._inactive())

    def _reset_evidence(self):
        self.heights = []
        self.session_vectors = deque(maxlen=600)
        self.session_started_utc = self.session_id = None
        self.reportable = True

    def _leg_region(self, cfg):
        x0, y0, x1, y1 = self.crop
        deck_x, deck_y = cfg.deck_x, cfg.deck_y
        return (max(x0, deck_x[0] - 0.005), max(y0, deck_y[0] - 0.14),
                min(x1, deck_x[1] + 0.005), min(y1, deck_y[1]))

    def set_gallery(self, household, profiles):
        """Swap between samples and discard identity votes made against older exports."""
        self.household = household
        self.reference, self.chroma_max = profiles if profiles is not None else (Gallery(), 2.0)
        self.detector.tally.clear()
        self.session_vectors.clear()
        self._refresh_profiles(prune=True)
        if self.detector.active:
            self._publish(self._record(None, "gallery_reloaded"))

    def _refresh_profiles(self, prune=False):
        if self.reference is None:
            return
        gallery = Gallery(thresholds=self.reference.thresholds)
        gallery.sets = {person: dict(banks) for person, banks in self.reference.sets.items()}
        try:
            if self.samples is not None:
                if prune:
                    self.samples.retain(self.household.people)
                revision = self.samples.path.stat().st_mtime_ns
                for person, profiles in self.samples.profiles().items():
                    if person in self.household.people:
                        for light, vectors in profiles.items():
                            gallery.add(person, light, vectors)
                self.samples_revision = revision
        except (OSError, sqlite3.Error, ValueError) as exc:
            self.log("treadmill gallery: camera state unavailable (%s)" % type(exc).__name__)
        self.gallery = gallery

    def _timed_out(self, mono):
        last = self.detector.last_hit
        return last is not None and mono - last >= self.detector.cfg.close_after_sec

    def tick(self, mono, utc):
        """Close the session even when the keyframe stream has gone quiet."""
        if self.samples is not None and mono >= self.next_samples_poll:
            self.next_samples_poll = mono + 5
            try:
                changed = self.samples.path.stat().st_mtime_ns != self.samples_revision
            except OSError:
                changed = False
            if changed:
                self.detector.tally.clear()
                self.session_vectors.clear()
                self._refresh_profiles()
                if self.detector.active:
                    self._publish(self._record(None, "gallery_reloaded"))
        if self._timed_out(mono):
            self._finish(utc)

    def _motion(self, rgb, lighting, mono):
        import cv2

        grey = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        patch = gait.leg_patch(grey, self.crop, self.region)
        # Never treat a cut or the IR transition as a moving leg.
        previous = self.previous_patch if (lighting == self.previous_light and self.previous_sample is not None
                                          and mono - self.previous_sample <= 10) else None
        self.previous_patch, self.previous_light = patch, lighting
        return gait.leg_motion(previous, patch), float(grey[::8, ::8].mean())

    def _faces(self, rgb, body, lighting):
        if self.backend is None or not self.gallery.sets:
            return []
        import face_core

        height, width = rgb.shape[:2]
        x0, y0, x1, y1 = self.crop
        comparable = self.gallery.profiles("colour" if lighting == "dim" else lighting)
        complete_lighting = self.household.people.keys() <= comparable.keys()
        boxes, landmarks, scores = self.backend._detect(rgb)
        faces = []
        if landmarks is None:
            return faces
        for box, points, score in zip(boxes, landmarks, scores):
            l, t, r, b = box
            face = (float(score), x0 + l / width * (x1 - x0), y0 + t / height * (y1 - y0),
                    x0 + r / width * (x1 - x0), y0 + b / height * (y1 - y0), None)
            if not treadmill.faces_of(body, [face], self.detector.cfg):
                continue
            emb = self.backend._embed(face_core._align_crop(rgb, points))
            # A partial lighting bank would allow a match without all other
            # people competing. Leave that face unknown until the bank is complete.
            who = None
            if complete_lighting or not comparable:
                who, _score = self.gallery.attribute(emb, lighting)
            if who is not None and self.report is not None:
                self.reportable = self.reportable and complete_lighting
            if self.self_enrol and who is not None and complete_lighting:
                self.session_vectors.append((who, lighting, emb))
            faces.append((*face[:5], who))
        return faces

    def sample(self, mono, utc, rgb, body):
        """Drive one real keyframe. Body is the already checked full-frame deck box."""
        self.tick(mono, utc)
        if self.previous_sample is not None and mono - self.previous_sample < SAMPLE_SEC:
            return
        lighting = classify_lighting(rgb, self.chroma_max)
        motion, luma = self._motion(rgb, lighting, mono)
        self.previous_sample = mono
        cfg = self.detector.cfg
        cfg.min_gait = gait_floor(luma, self.normal_gait)
        if body is None:
            self.detector.update(mono, [])
            return
        if self.detector.run_start is None:
            self.session_started_utc, self.session_id = utc, uuid.uuid4().hex
        self.heights.append(body[4] - body[2])
        try:
            faces = self._faces(rgb, body, lighting)
        except Exception as exc:
            self.log("treadmill identity: face inference unavailable (%s)" % type(exc).__name__)
            faces = []
        active = self.detector.active
        self.detector.update(mono, [body], faces, motion)
        if self.detector.active:
            who, reason, estimate, _agreement = self._identity(self.detector.tally, utc)
            if not active:
                self._journal("opened", who, self.detector.tally, estimate, reason)
            self._publish(self._record(who, reason))

    def _identity(self, tally, utc):
        estimate = self.stature.estimate(self.heights)
        who = treadmill.decide(tally, self.detector.cfg)
        agreement = self.stature.agrees(who, estimate, utc)
        if agreement is False:
            return None, "stature_conflict", estimate, agreement
        return who, "attributed" if who else "insufficient_faces", estimate, agreement

    @staticmethod
    def _inactive():
        return {"active": False, "since": None, "person_id": None, "name": None, "reason": "inactive"}

    def _record(self, who, reason):
        return {"active": True, "since": _iso(self.session_started_utc),
                "person_id": int(who[2:]) if who is not None else None,
                "name": self.household.people[who].name if who is not None else None, "reason": reason}

    def _journal(self, action, who, tally, estimate, reason):
        self.log("treadmill session %s %s person=%s faces=%s stature_cm=%s reason=%s" %
                 (self.session_id, action, who or "unknown", json.dumps(tally, sort_keys=True),
                  round(estimate.cm, 1) if estimate else "unknown", reason))

    def _publish(self, record):
        if self.last_record == record:
            return
        try:
            write_json(self.state_path, record)
        except OSError as exc:
            self.log("treadmill state: write failed (%s)" % type(exc).__name__)
        else:
            self.last_record = record

    def _finish(self, utc):
        session = self.detector.flush()
        if isinstance(session, treadmill.Session):
            who, reason, estimate, agreement = self._identity(session.tally, utc)
            self._journal("closed", who, session.tally, estimate, reason)
            try:
                if who is not None and agreement is True:
                    self.stature.remember(who, estimate, utc)
                    if self.self_enrol and self.samples is not None:
                        grouped = defaultdict(list)
                        for person, light, emb in self.session_vectors:
                            if person == who:
                                grouped["colour" if light == "dim" else light].append(emb)
                        if grouped:
                            self.samples.enrol(who, self.session_id, grouped)
                            self._refresh_profiles()
            except (OSError, sqlite3.Error, ValueError) as exc:
                self.log("treadmill session: private state write failed (%s)" % type(exc).__name__)
            if (self.report is not None and self.reportable and who is not None and who == self.operator_key
                    and agreement is True):
                start = self.session_started_utc
                self.report(self.session_id, _iso(start), _iso(start + session.end - session.start))
        self._publish(self._inactive())
        self._reset_evidence()

    def stop(self):
        """Clear the live status when the service is stopping or restarting."""
        if self.detector.active:
            who, _, estimate, _ = self._identity(self.detector.tally, time.time())
            self._journal("closed", who, self.detector.tally, estimate, "service_stopping")
        self._publish(self._inactive())
