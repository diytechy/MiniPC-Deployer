"""WI-247–249: lighting, stature, and session attribution with synthetic data."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

np = pytest.importorskip("numpy")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "stack" / "camera-presence"))
from face_transform import InfraredCalibration, classify_lighting, infrared_chip
from fit_treadmill_ir import fit
from gallery import Gallery
from stature import StatureFilter
from camera_samples import CameraSamples
from naglight_treadmill import NagLightOutbox
from treadmill import TreadmillConfig
from treadmill_live import LiveTreadmill, gait_floor


def unit(index):
    return np.eye(1, 512, index, dtype=np.float32)[0]


def test_matches_only_the_frame_lighting_after_that_profile_exists():
    gallery = Gallery()
    gallery.add("p_1", "photo_daylight", [unit(0)])
    gallery.add("p_2", "camera_colour", [unit(1)])
    assert gallery.attribute(unit(0), "ir")[0] == "p_1"  # no IR set available yet
    gallery.add("p_2", "synthetic_ir", [unit(0)])
    assert gallery.attribute(unit(0), "ir")[0] == "p_2"
    assert gallery.attribute(unit(0), "colour")[0] == "p_1"
    gallery.add("p_1", "camera_ir", [unit(0)])
    assert gallery.attribute(unit(0), "ir")[0] is None  # two actual contenders


def test_ir_classifier_and_deterministic_transform():
    pytest.importorskip("cv2")
    chip = np.zeros((112, 112, 3), dtype=np.uint8)
    chip[..., 0] = np.arange(112, dtype=np.uint8) + 120
    assert classify_lighting(chip, chroma_max=2) == "colour"
    calibration = InfraredCalibration(gamma=1.2, contrast=0.8, samples=56,
                                      blur_sigma=0.5, noise_sigma=2.0, jpeg_quality=80)
    ir = infrared_chip(chip, calibration)
    np.testing.assert_array_equal(ir, infrared_chip(chip, calibration))
    assert ir.shape == chip.shape and ir.dtype == np.uint8
    assert classify_lighting(ir, chroma_max=2) == "ir"
    assert ir[:, -15].mean() > ir[:, 15].mean()


def test_calibration_is_selected_without_the_held_out_sessions():
    truth = np.array([True, True, False, False])
    sessions = ["walk1", "walk2", "control1", "control2"]
    winner, report = fit(["stable", "overfit"], [[0.55, 0.55, 0.16, 0.15],
                                                [0.90, 0.45, 0.10, 0.80]], truth, sessions, 0.30)
    assert winner is None and report["held_out_control_accepts"] == 1
    winner, report = fit(["stable"], [[0.55, 0.55, 0.16, 0.15]], truth, sessions, 0.30)
    assert winner == "stable", report


def test_stature_is_a_veto_and_never_assigns_a_person():
    stature = StatureFilter({"p_1": 180, "p_2": 135}, cm_per_fraction=400, tolerance_cm=8)
    estimate = stature.estimate([0.44, 0.45, 0.46, 0.50])
    assert estimate.cm == pytest.approx(182)
    assert estimate.spread_cm > 0
    assert stature.agrees("p_1", estimate, 0) is True
    assert stature.agrees("p_2", estimate, 0) is False
    assert stature.agrees("p_3", estimate, 0) is None
    assert stature.agrees(None, estimate, 0) is None
    assert StatureFilter({}, None, 8).estimate([0.45]) is None
    assert stature.minimum_fraction == pytest.approx((135 - 8) / 400)


def test_stature_learns_only_after_three_sessions_and_expires_old_bands(tmp_path):
    path = tmp_path / "stature.json"
    stature = StatureFilter({"p_1": 150}, cm_per_fraction=400, tolerance_cm=8, path=path)
    for stamp, cm in enumerate((155, 156, 157)):
        stature.remember("p_1", stature.estimate([cm / 400]), stamp)
    reloaded = StatureFilter({"p_1": 150}, cm_per_fraction=400, tolerance_cm=8, path=path)
    assert reloaded.agrees("p_1", reloaded.estimate([0.41]), 4) is True
    assert reloaded.agrees("p_1", reloaded.estimate([0.41]), 91 * 86400) is False


def test_camera_bank_caps_diverse_rows_revokes_sessions_and_forgets_removed_people(tmp_path):
    audit = []
    bank = CameraSamples(tmp_path, cap=2, log=audit.append)
    bank.enrol("p_1", "s1", {"colour": [unit(0), unit(0)]})
    bank.enrol("p_1", "s2", {"colour": [unit(1)], "ir": [unit(2)]})
    profiles = bank.profiles()
    assert {int(v.argmax()) for v in profiles["p_1"]["camera_colour"]} == {0, 1}
    assert bank.revoke("s2") == 2
    assert bank.summary() == [("p_1", "camera_colour", 1)]
    assert any("revoked 2" in entry for entry in audit)
    bank.retain(set())
    assert bank.summary() == []


@pytest.mark.parametrize("who,height,expected",
                         [("p_1", 180, "attributed"), ("p_1", 130, "stature_conflict"),
                          ("p_2", 130, "attributed"), (None, 180, "insufficient_faces")])
def test_live_state_and_only_final_operator_session_can_report(tmp_path, monkeypatch, who, height, expected):
    reports, log = [], []
    cfg = TreadmillConfig(open_after_sec=4, close_after_sec=6, min_known_faces=2)
    stature = StatureFilter({"p_1": 180, "p_2": 130}, 350, 8)
    runtime = LiveTreadmill(cfg, (0.6, 0.1, 0.9, 1.0), tmp_path, stature, None, None, False,
                            log.append, lambda *args: reports.append(args), "p_1")
    gallery = Gallery()
    entries = SimpleNamespace(people={"p_1": SimpleNamespace(name="One"), "p_2": SimpleNamespace(name="Two")})
    runtime.set_gallery(entries, (gallery, 2))
    monkeypatch.setattr("treadmill_live.classify_lighting", lambda *_: "colour")
    monkeypatch.setattr(runtime, "_motion", lambda *_: (0.2, 100))
    faces_run = []
    top = 0.82 - height / 350

    def faces(*_):
        faces_run.append(1)
        return [(0.9, 0.74, top + 0.02, 0.77, top + 0.08, who)]

    monkeypatch.setattr(runtime, "_faces", faces)
    deck_body = (0.9, 0.7, top, 0.81, 0.82)
    runtime.sample(0, 1000, None, deck_body)
    runtime.sample(1, 1001, None, deck_body)  # too soon to infer again
    runtime.sample(2, 1002, None, None)   # misses cannot run facial inference
    runtime.sample(4, 1004, None, deck_body)
    status_path = tmp_path / "treadmill.json"
    state = json.loads(status_path.read_text())
    assert state["active"] and state["reason"] == expected
    assert state["person_id"] == (int(who[2:]) if expected == "attributed" else None)
    assert len(faces_run) == 2
    assert reports == []
    runtime.tick(10, 1010)
    assert json.loads(status_path.read_text())["active"] is False
    assert bool(reports) == (who == "p_1" and expected == "attributed")
    assert sum(" closed " in line for line in log) == 1


def test_gait_only_uses_the_lower_threshold_for_dim_scenes():
    assert gait_floor(44, 0.15) == 0.12
    assert gait_floor(60, 0.15) == 0.15
    assert gait_floor(124, 0.15) == 0.15


def test_outbox_waits_for_roster_and_sends_two_markers_without_identity(tmp_path):
    box = NagLightOutbox(tmp_path, {"TRACKER_API_TOKEN": "example",
                                    "CAMERA_LIVINGROOM_TREADMILL_TRACKER_USER": "example"}, "livingroom", "p_1", print)
    identifier = "a" * 32
    box.enqueue(identifier, "start", "stop")
    assert not list(tmp_path.glob("*.json"))
    box.allow(True)
    box.enqueue(identifier, "start", "stop")
    path, = box.directory.glob("*.json")
    record = json.loads(path.read_text())
    assert record == {"session": identifier, "events": [
        {"event": "treadmill.session", "action": "start", "operator": True, "at": "start"},
        {"event": "treadmill.session", "action": "stop", "operator": True, "at": "stop"},
    ]}
    called = []

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    box.opener = SimpleNamespace(open=lambda request, timeout: called.append(request) or Response())
    box.allow(False)
    box._flush()
    assert not called and path.is_file()
    box.allow(True)
    box._flush()
    request, = called
    assert request.full_url == "http://127.0.0.1:8787/api/treadmill-session"
    assert not path.exists()
