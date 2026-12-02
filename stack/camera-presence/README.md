# camera-presence — room presence from a relayed camera (SN-055)

Implements **SR-157..SR-160** (LLR-1496..1511, LLR-1524..1528). Interface to MINI-SERV: **IF-081**. The plan is
HomeHub `docs/LIVING_ROOM_PRESENCE_PLAN_2026-11-09.md`, section 4.

`homehub-camera-presence@<camera>` reads **one frame every two seconds** from
the camera's own relay ([`../camera-relay/README.md`](../camera-relay/README.md)),
**video only**. It decides whether someone is in the room **outside the excluded
zones** (the treadmill, and the TV, whose picture moves), and publishes **state
changes only**. It never writes a frame, stores no identity, and its feed,
status and journal never carry a picture, a box or a zone.

The defaults are the settings the Owner adopted on 2026-11-12 (HomeHub
`DECISIONS_RATIFIED.md`, "Ratified 2026-11-12", A-2: hold 30 s plus the couch
check), measured offline over two recorded days by HomeHub `scripts/livingroom/`.
`holds.py` is that build's file, moved unchanged.

## How it decides

| Step | What |
|---|---|
| Sample | `FPS` (0.5): one 640x360 frame every 2 s (the Owner's 2026-11-11 ruling: at most every 2 s) |
| Dark | a frame whose mean grey is below `DARK_LEVEL` (8) is skipped, not read as "nobody" (the camera's black frames while it switches to infrared) |
| Crop | the room polygon's bounding box, padded 4 % |
| Face | `faceyolo_320` (single-class YOLOv8n), confidence 0.15: the panel study's operating point |
| Body | `yolov8n_320` person, confidence 0.25, only when no face counted (`cascade`; or `always`, `off`) |
| Counts | a detection whose anchor (face: centre; body: bottom centre) is in the room and in no exclude polygon |
| On | 2 positive samples of the last 3 |
| Off | `HOLD_SEC` (30) with no positive. Any positive refreshes the hold; room motion refreshes it while present, for at most `MOTION_MAX_SEC` (60) past the last real detection, and never turns presence on. A frame whose whole picture changed by `WHOLE_MOTION_MAX` (0.5) or more (a light switched) carries no motion |
| Couch check | while present and nothing has counted for `COUCH_AFTER_SEC` (6): the newest keyframe of the relay's `/<stream>-main` (video only, keyframes only, about one every 4 s), cropped to `COUCH_CROP` and scaled to 960 wide, read by `COUCH_MODEL` (`yolov8n_640`) at `COUCH_CONF` (0.25), once per keyframe. A body that counts in the room zones refreshes the hold; one whose box reaches `COUCH_MAX_BOTTOM` (0.97, cut off next to the lens) is ignored. No cap (`COUCH_MAX_SEC` 0). It never turns presence on. `COUCH_CROP` is private like the zones; empty switches the check off |
| Engage | anchors in the engage polygon (the couch) for `ENGAGE_SEC` (20) |

**Draw the exclude polygon around where a person ON the treadmill appears**,
head to feet. Both the face centre and the body's feet must fall inside it.

Measured on the hub (Celeron J4115), 2026-11-13 (onnxruntime 1.20.1, one thread,
random input; per read): faceyolo 320 = 208 ms, 192 = 74 ms; yolov8n 256 =
145 ms, 320 = 223 ms, 448 = 447 ms, 640 = 934 ms. At 0.5 fps an empty room costs
face + body every 2 s (about 22 % of one core before the decoders); a person
facing the camera, face only (about 10 %); a lying spell, the room's 22 % plus
one 640 read per keyframe (about 23 %).

**Measured live, 2026-11-13** (`cost`, the room empty, so face and body every
sample and the couch check never asked): detector 22.5 %, room decoder 2.3 %,
couch decoder 2.4 %: **27.2 % of one core** against the 30 % budget, the hub's
PSI within 0.3 of its baseline. The unit's quota period is 1 s
(`CPUQuotaPeriodSec`): at systemd's 100 ms every inference was throttled to
half speed and the unit's own throttling raised the hub's PSI by 7 points. A
lying spell (the couch check running) costs about 45-50 % while it lasts; not
measured live. Details: HomeHub `docs/LIVING_ROOM_PRESENCE_LIVE_2026-11-13.md`.

## Output

The feed (IF-081): JSON lines on `LAN_IP:CAMERA_<C>_PRESENCE_FEED_PORT` (0 =
off), only from `CAMERA_<C>_PRESENCE_FEED_PEERS` (default `MAIN_BOX_IP`):
`hello`, then the current state (only once three frames have been judged), then each change, plus a beat every 5 s. A beat whose `frame_age_ms` exceeds 10000 means the state is unknown:

```
{"v":1,"type":"state","event":"living_room.presence","present":true,"zone":"room","since":"2026-11-09T20:14:03Z","confidence":0.62}
```

The status file is `/var/lib/homehub-presence/<camera>/status.json` (with the
couch check's counts: samples that wanted it, hits, model reads, keyframes
missing, decoder restarts; counts only). Journal: `journalctl -t
homehub-camera-presence`, one line per change.

**The room decoder times frames by arrival** (`use_wallclock_as_timestamps` in
its stdin document). When the relay re-dials the camera (an outage; before the
relay's preload, any reader asking for audio) the camera's RTP timestamps
restart, and the `fps=0.5` filter, which picks frames by timestamp, starved
behind a backward jump (no frame for 20 s, the run ended: 2026-11-21 17:11:59)
or flooded duplicates at a full core behind a forward one (lab, same day). The
relay's preload (`../camera-relay/README.md`) removes the audio re-dial; this
covers the rest.

**State, not action.** Nothing here wakes, switches or tells anything to act;
MINI-SERV decides what presence means (HomeHub open-items A88 Part 2, the wake
rules, is not ruled). No face identity is computed at all.

## The runtime

OpenCV 4.6 (apt) cannot load these graphs, so the detector runs on
`/opt/homehub-presence/venv`. `install-presence-runtime.sh` builds it from the
panel's reviewed, hash-pinned sensor wheelhouse
(`../autoinstall/wall/build-sensor-wheelhouse.sh`), with `--system-site-packages`
for the apt `python3-opencv`. The models are **not committed**: `models.manifest.json`
pins each one's sha256, checked at install and at every start.

## Deploy steps (the coordinator's)

```sh
# 0. the relay is up (../camera-relay/README.md)
sudo apt-get install --no-install-recommends python3.12-venv python3-opencv
# 1. the wheelhouse (built in WSL, REPRODUCE mode) and the model bundle onto the hub's /tmp
sudo bash /opt/homehub/stack/camera-presence/install-presence-runtime.sh --wheelhouse /tmp/wh --models /tmp/models
# 2. one still to draw the zones on WITH THE OWNER; delete it afterwards
sudo python3 /opt/homehub/stack/camera-presence/camera_presence.py --camera livingroom still --out /root/lr-still.jpg
# 3. the CAMERA_LIVINGROOM_PRESENCE_* keys into .env (polygons and COUCH_CROP from HomeHub
#    config.homehub.psd1); the couch check needs CAMERA_LIVINGROOM_RELAY_MAIN_PATH (the relay's -main)
sudo /opt/homehub-presence/venv/bin/python /opt/homehub/stack/camera-presence/camera_presence.py --camera livingroom check
# 4. switch on, then the declared cost test (30 min, the room in normal use)
sudo install -m 0644 /opt/homehub/stack/camera-presence/homehub-camera-presence@.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now homehub-camera-presence@livingroom
sudo /opt/homehub-presence/venv/bin/python /opt/homehub/stack/camera-presence/camera_presence.py --camera livingroom cost --seconds 1800
# 5. the live proof with the operator (plan section 6): entry; 3+ min still on the couch; leaving; the treadmill
journalctl -t homehub-camera-presence -f
```

## Tests

`tests/test_camera_presence.py` (pytest, TC-1736..TC-1747, TC-1764..TC-1772):
zones, settings, the model pin, the YOLO decode and letterbox, anchors, the
state machine against the plan's targets, engage, the cascade, the feed, the
decoders' argv, the unit and template, the refusal before any decode; the
2026-11-12 settings: the couch crop, dark frames, whole-frame motion, the
couch check (held lying, never turning presence on, the bottom edge, one read
per keyframe, the reader's restart), and the cost verdict with the couch
decoder. Not covered: onnxruntime, the models and the camera, which are steps 1
to 5.

**The replay of the recorded days** (HomeHub `scripts/livingroom/port_check.py`)
drives this module's own `RoomJudge`, `Evaluator` and `CouchCheck` over the
offline build's cached detections and compares every presence change with the
offline replay's: identical on both recorded days (2026-11-13, 94 and 43
changes). It does not exercise the models, the live decoders, or the dark-frame
and whole-frame gates (neither changed a verdict on those days).
# Treadmill deck and identity

The room zones continue to exclude the treadmill column. The optional deck
geometry adds a separate body test on the main stream's keyframes. The couch
and deck checks share a decoder. Two hits in three consecutive distinct
keyframes confirm deck occupancy. The last hit holds it for
`CAMERA_LIVINGROOM_PRESENCE_HOLD_SEC` (30 seconds by default).

The additive IF-081 field `treadmill` reports that held deck state. `zone` is
`room`, `treadmill` or `room+treadmill` according to the active holds.
`CAMERA_LIVINGROOM_PRESENCE_TREADMILL=false` selects the legacy record.
Couch engagement drives wake by default. `CAMERA_LIVINGROOM_TREADMILL_WAKES`
is the separate opt-in for deck engagement.

Set `CAMERA_LIVINGROOM_TREADMILL_CROP`, `_DECK_X`, `_DECK_Y` and `_HEIGHT`
from the current aim in HomeHub T1 configuration. All use full-frame fractions.
Use representative post-aim standing boxes to measure the ranges. Keep the
crop large enough for the legs, head and feet across all expected heights.
The template ships with empty geometry. The historical replay uses the old
aim and serves as a regression check.

The service polls PictureSorter's account-only `HOUSEHOLD_FACES_DIR` every
`HOUSEHOLD_FACES_POLL_SEC` and retains its last validated export on read errors.
The local reader accepts schema 1 and 2 and bounds the archive at 32 MiB
expanded. Inspect export or local camera sample counts with the presence
runtime interpreter:

```sh
python camera_presence.py --camera livingroom gallery-check
python camera_presence.py --camera livingroom gallery-samples
python camera_presence.py --camera livingroom gallery-revoke SESSION_ID
```

Identity uses the pinned `det_500m.onnx` and `w600k_r50.onnx` files from
the sensor model bundle. The face adapter uses OfficeWallNaglight's
`sensors/face_core.py` at `614bae8` (SHA-256
`b5511e1175dc88162c1119a88f37a2b087f150b2501fdc133a234bacbc8b8668`).
The installer accepts a body-only bundle and preserves any installed, verified
identity files. Set `CAMERA_LIVINGROOM_TREADMILL_IDENTITY=false` for an
anonymous deployment.

Add the current aim's measured centimetres per frame fraction and per-person
standing heights to T1. Stature can veto a face tally and supplies the smallest
deck height band. Identity state is published locally in owner-readable
`/var/lib/homehub-presence/treadmill.json`. Camera enrolments require a clear
tally and an agreeing stature measurement. They are private and revocable.
`CAMERA_LIVINGROOM_GALLERY_SELF_ENROL` defaults to false.

Synthetic IR profiles use schema 2 chips and a fitted
`/var/lib/homehub-presence/treadmill-ir-calibration.json`. Its keys are
`chroma_max`, optional per-light `thresholds`, and `transform` with
`gamma`, `contrast`, `samples`, `blur_sigma`, `noise_sigma` and
`jpeg_quality`. Calibrate using labelled, held-out sessions from this camera
and retain the resulting settings on the hub. `fit_treadmill_ir.py --help`
describes the local fit. Supply a JSON grid with `chroma_max` and
`transforms` (the measured parameter candidates) plus a private NPZ of
aligned `chips`, boolean `target` labels and Unicode `session` groups.
Measure the effective chip size from the recorded inter-ocular distance
relative to the ArcFace template. The fitter prints aggregate scores and
writes calibration only after leave-one-session-out acceptance.

`CAMERA_LIVINGROOM_TREADMILL_NAGLIGHT` defaults to false. Enable it after
the owner confirms all treadmill users are enrolled and live acceptance
passes. Configure the operator's PictureSorter ID and the local tracker
identity. Final operator sessions with an agreeing stature and comparable
lighting profiles reach the loopback NagLight feeder as paired start/stop
markers. The tracker requires a quantified `treadmill` habit with unit `s`
in the owner's definitions.
