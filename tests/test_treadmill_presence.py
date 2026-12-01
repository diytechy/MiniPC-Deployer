"""WI-245: anonymous deck occupancy and the additive IF-081 record."""
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "stack" / "camera-presence"))
import camera_presence as cp

PREFIX = "CAMERA_LIVINGROOM_"
GEOMETRY = {
    "TREADMILL_CROP": "0.60,0.20,0.95,0.95",
    "TREADMILL_DECK_X": "0.72,0.79",
    "TREADMILL_DECK_Y": "0.76,0.88",
    "TREADMILL_HEIGHT": "0.28,0.56",
}
ROOM = [("body", 0.8, (0.3, 0.7))]


def settings(**overrides):
    env = dict(GEOMETRY, PRESENCE_ROOM_POLYGON="0,0.2;1,0.2;1,1;0,1",
               PRESENCE_ENGAGE_POLYGON="0.1,0.5;0.5,0.5;0.5,1;0.1,1",
               PRESENCE_ENGAGE_SEC="4")
    env.update(overrides)
    return cp.PresenceSettings({PREFIX + k: v for k, v in env.items()}, "livingroom")


def tick(judge, t, deck=None, room=()):
    seq = (judge.deck.last_sequence or 0) + 1 if judge.deck else 1
    return judge.update(t, t, room, 0.0, 0.0, deck_sample=cp.DeckSample(seq, deck) if deck is not None else None)


def test_deck_confirms_on_distinct_keyframes_and_holds_from_last_hit():
    judge = cp.RoomJudge(settings())
    assert tick(judge, 0, 0.9) == []
    assert tick(judge, 2) == []
    assert tick(judge, 4, 0) == []
    record, = tick(judge, 8, 0.8)
    assert (record["present"], record["treadmill"], record["zone"]) == (True, True, "treadmill")
    assert record["confidence"] == 0.8
    assert tick(judge, 12, 0) == []
    assert tick(judge, 37) == []
    record, = tick(judge, 38)
    assert (record["present"], record["treadmill"], record["zone"]) == (False, False, "room")
    assert not judge.state.engaged


def test_room_and_deck_expire_independently():
    judge = cp.RoomJudge(settings())
    tick(judge, 0, 0.9, ROOM)
    record, = tick(judge, 2, room=ROOM)
    assert record["zone"] == "room"
    record, = tick(judge, 4, 0.8, ROOM)[:1]
    assert record["zone"] == "room+treadmill"
    assert any(r.get("engaged") is True for r in judge.state.snapshot(4))
    tick(judge, 8, 0.8)
    records = tick(judge, 34)
    assert records[0]["zone"] == "treadmill"
    assert records[0]["present"]
    assert any(r.get("engaged") is False for r in records)


def test_occupancy_knob_off_keeps_the_legacy_wire_record():
    judge = cp.RoomJudge(settings(PRESENCE_TREADMILL="false"))
    assert tick(judge, 0, 0.9, ROOM) == []
    record, = tick(judge, 2, 0.9, ROOM)
    assert record == {"v": 1, "type": "state", "event": "living_room.presence", "present": True,
                      "zone": "room", "since": "1970-01-01T00:00:02Z", "confidence": 0.8}


def test_explicit_wakes_opt_in_can_engage_without_couch_polygon():
    judge = cp.RoomJudge(settings(TREADMILL_WAKES="true", PRESENCE_ENGAGE_POLYGON=""))
    tick(judge, 0, 0.9)
    assert all("engaged" not in r for r in tick(judge, 4, 0.9))
    record, = tick(judge, 8, 0.9)
    assert record["engaged"]


def test_deck_check_rejects_short_furniture_and_deduplicates_keyframes():
    np = pytest.importorskip("numpy")
    s = settings()

    class Source:
        def latest(self, mono, max_age):
            return int(mono // 4), np.full((750, 350, 3), 100, dtype=np.uint8)

    class Detector:
        height = 130

        def detect(self, frame):
            return [(0.9, 150, 620 - self.height / 2, 80, self.height)], 1

    detector = Detector()
    check = cp.DeckCheck(s, detector, Source())
    assert check.read(0) == cp.DeckSample(0, 0)
    assert check.read(2) is None
    detector.height = 400
    assert check.read(4) == cp.DeckSample(1, 0.9)


def test_main_frames_are_cropped_per_region_from_one_source():
    np = pytest.importorskip("numpy")
    pytest.importorskip("cv2")
    frame = np.zeros((108, 192, 3), dtype=np.uint8)
    frame[:, 96:] = 250

    class Source:
        def latest(self, mono, max_age):
            return 1, frame

    left = cp.KeyframeCrop(Source(), (0, 0, 0.5, 1), (96, 108))
    right = cp.KeyframeCrop(Source(), (0.5, 0, 1, 1))
    assert left.latest(0, 5)[1].max() == 0
    assert right.latest(0, 5)[1].min() == 250


def test_deck_requires_complete_explicit_geometry():
    blank = dict.fromkeys(GEOMETRY, "")
    assert not settings(**blank).treadmill_presence
    with pytest.raises(cp.Invalid, match="TREADMILL_HEIGHT"):
        settings(TREADMILL_HEIGHT="")
