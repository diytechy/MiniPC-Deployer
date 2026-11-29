"""In-memory buffalo_l core extracted from PictureSorter; see PROVENANCE.md.
No photo database, UI, path decoder, model download or network dependencies.
"""
from __future__ import annotations
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
import numpy as np
from PIL import Image

_DET_INPUT_SIZE = 640


_DET_MEAN = 127.5


_DET_STD = 128.0


_DET_SCORE_THRESHOLD = 0.5


_NMS_IOU = 0.4


_REC_INPUT_SIZE = 112


_REC_MEAN = 127.5


_REC_STD = 127.5


ARCFACE_TEMPLATE = np.array(
    [
        [38.2946, 51.6963],
        [73.5318, 51.5014],
        [56.0252, 71.7366],
        [41.5493, 92.3655],
        [70.7299, 92.2041],
    ],
    dtype=np.float64,
)


class FaceModelError(Exception):
    """A face model could not be loaded / has an unexpected shape — names why."""


@dataclass(frozen=True)
class DetectedFace:
    """One detected+embedded face on a frame: bbox, L2-normalized vector, score.

    `bbox` is pixel (x, y, w, h) on the original image; `embedding` is the
    512-d ArcFace vector (unit norm); `det_score` is the detector confidence.
    This is the backend's output shape — FaceStore turns it into CachedFace.
    """

    bbox: tuple[float, float, float, float]
    embedding: np.ndarray
    det_score: float

    @property
    def area(self) -> float:
        return self.bbox[2] * self.bbox[3]


def l2_normalize(vector: np.ndarray) -> np.ndarray:
    """Return `vector` scaled to unit L2 norm (a zero vector is returned as-is)."""
    norm = float(np.linalg.norm(vector))
    return (vector / norm) if norm else vector


def scrfd_layout(num_outputs: int) -> tuple[int, tuple[int, ...], int, bool]:
    """Map an SCRFD model's output count to (fmc, strides, num_anchors, use_kps).

    SCRFD variants differ only in their feature-map count (fmc) and whether they
    emit keypoints, and the head shape is fully determined by how many output
    tensors the graph has — the same dispatch InsightFace's SCRFD uses. buffalo_l's
    det_10g has 9 outputs → fmc=3, strides (8,16,32), 2 anchors, with keypoints.
    Raises FaceModelError for an output count no known SCRFD produces.
    Implements part of LLR-014 (the detector decode contract).
    """
    if num_outputs in (6, 9):
        return 3, (8, 16, 32), 2, num_outputs == 9
    if num_outputs in (10, 15):
        return 5, (8, 16, 32, 64, 128), 1, num_outputs == 15
    raise FaceModelError(
        f"unexpected SCRFD output count {num_outputs} (not a known variant)"
    )


def anchor_centers(
    height: int, width: int, stride: int, num_anchors: int
) -> np.ndarray:
    """Anchor-point pixel centers for one SCRFD feature map (pure).

    Returns (height*width*num_anchors, 2) of (x, y) centers in input-image
    pixels — the grid SCRFD's distance regressions are relative to. Mirrors
    InsightFace's center computation (mgrid, x-major, anchors interleaved).
    """
    grid = np.stack(np.mgrid[:height, :width][::-1], axis=-1).astype(np.float32)
    centers = (grid * stride).reshape(-1, 2)
    if num_anchors > 1:
        centers = np.stack([centers] * num_anchors, axis=1).reshape(-1, 2)
    return centers


def distance2bbox(points: np.ndarray, distance: np.ndarray) -> np.ndarray:
    """Decode SCRFD left/top/right/bottom distances to (x1, y1, x2, y2) boxes."""
    x1 = points[:, 0] - distance[:, 0]
    y1 = points[:, 1] - distance[:, 1]
    x2 = points[:, 0] + distance[:, 2]
    y2 = points[:, 1] + distance[:, 3]
    return np.stack([x1, y1, x2, y2], axis=-1)


def distance2kps(points: np.ndarray, distance: np.ndarray) -> np.ndarray:
    """Decode SCRFD keypoint distances to (N, 5, 2) pixel coordinates."""
    preds = []
    for i in range(0, distance.shape[1], 2):
        preds.append(points[:, 0] + distance[:, i])
        preds.append(points[:, 1] + distance[:, i + 1])
    return np.stack(preds, axis=-1).reshape(distance.shape[0], -1, 2)


def decode_scrfd(
    outputs: Sequence[np.ndarray],
    input_height: int,
    input_width: int,
    *,
    fmc: int,
    strides: Sequence[int],
    num_anchors: int,
    use_kps: bool,
    score_threshold: float,
) -> tuple[np.ndarray, np.ndarray | None, np.ndarray]:
    """Turn raw SCRFD output tensors into (boxes xyxy, keypoints, scores) (pure).

    Contract:
      Inputs:  outputs — the model's tensors in graph order, grouped
                 [scores x fmc, bbox x fmc, (kps x fmc)] (see scrfd_layout).
               input_height/width — the (letterboxed) blob size (e.g. 640x640).
               score_threshold — keep anchors scoring at/above this.
      Outputs: (boxes (M,4) xyxy, keypoints (M,5,2) or None, scores (M,)) in
               *blob* pixels — the caller divides by the letterbox scale to map
               back to the original frame. Empty arrays when nothing clears the
               threshold.
    Implements part of LLR-014.
    """
    boxes_all: list[np.ndarray] = []
    kps_all: list[np.ndarray] = []
    scores_all: list[np.ndarray] = []
    for idx, stride in enumerate(strides):
        scores = np.asarray(outputs[idx]).reshape(-1)
        bbox_preds = np.asarray(outputs[idx + fmc]).reshape(-1, 4) * stride
        centers = anchor_centers(
            input_height // stride, input_width // stride, stride, num_anchors
        )
        keep = np.where(scores >= score_threshold)[0]
        boxes = distance2bbox(centers, bbox_preds)[keep]
        boxes_all.append(boxes)
        scores_all.append(scores[keep])
        if use_kps:
            kps_preds = np.asarray(outputs[idx + 2 * fmc]).reshape(-1, 10) * stride
            kps_all.append(distance2kps(centers, kps_preds)[keep])
    boxes = np.vstack(boxes_all) if boxes_all else np.empty((0, 4))
    scores = np.concatenate(scores_all) if scores_all else np.empty((0,))
    kps = np.vstack(kps_all) if (use_kps and kps_all) else None
    return boxes, kps, scores


def nms(boxes: np.ndarray, scores: np.ndarray, iou_threshold: float) -> list[int]:
    """Greedy non-maximum suppression over (N,4) xyxy boxes (pure).

    Returns the kept indices, highest score first. Standard IoU suppression —
    the same nms_thresh InsightFace's SCRFD applies after decoding.
    """
    if len(boxes) == 0:
        return []
    x1, y1, x2, y2 = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
    areas = (x2 - x1) * (y2 - y1)
    order = scores.argsort()[::-1]
    keep: list[int] = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
        iou = inter / (areas[i] + areas[order[1:]] - inter)
        order = order[1:][iou <= iou_threshold]
    return keep


def estimate_similarity_transform(src: np.ndarray, dst: np.ndarray) -> np.ndarray:
    """Least-squares similarity transform (scale+rotation+translation) src→dst.

    Returns the 2x3 affine M such that ``M @ [x, y, 1] ≈ dst`` for the matched
    point sets. This is the Umeyama estimator (with scaling) that
    skimage.SimilarityTransform — and therefore InsightFace's `norm_crop` — uses
    to align a face's 5 keypoints onto ARCFACE_TEMPLATE before embedding. Pure
    linear algebra; unit-tested by recovering a known transform.
    Implements part of LLR-014.
    """
    src = np.asarray(src, dtype=np.float64)
    dst = np.asarray(dst, dtype=np.float64)
    num, dim = src.shape
    src_mean = src.mean(axis=0)
    dst_mean = dst.mean(axis=0)
    src_demean = src - src_mean
    dst_demean = dst - dst_mean
    covariance = (dst_demean.T @ src_demean) / num
    d = np.ones(dim)
    if np.linalg.det(covariance) < 0:
        d[dim - 1] = -1
    u, s, vt = np.linalg.svd(covariance)
    rotation = u @ np.diag(d) @ vt
    variance = src_demean.var(axis=0).sum()
    scale = float(s @ d) / variance if variance else 1.0
    matrix = np.zeros((2, 3))
    matrix[:2, :2] = scale * rotation
    matrix[:2, 2] = dst_mean - scale * (rotation @ src_mean)
    return matrix


def invert_affine(matrix: np.ndarray) -> np.ndarray:
    """Invert a 2x3 affine — maps the forward (src→dst) transform to dst→src.

    Pillow's `Image.transform(AFFINE)` samples the source at the inverse mapping
    (output pixel → input pixel), so warping by `matrix` (src→dst) is done by
    handing Pillow `invert_affine(matrix)`. Pure.
    """
    linear = matrix[:, :2]
    translation = matrix[:, 2]
    linear_inv = np.linalg.inv(linear)
    out = np.zeros((2, 3))
    out[:, :2] = linear_inv
    out[:, 2] = -linear_inv @ translation
    return out


class OnnxFaceBackend:
    """The D-04(b) face pipeline over raw onnxruntime: photo path -> DetectedFace.

    Contract:
      Inputs:  detector_path / recognizer_path — the buffalo_l SCRFD + ArcFace
                 ONNX files (see face_model_paths). session_factory — ONNX
                 session seam (tests inject a fake). det_threshold — detector
                 score floor (default the benchmark's 0.5).
      Outputs: calling the instance with a photo path returns every detected face
                 with its L2-normalized ArcFace embedding. The config quality gate
                 (select_faces) is applied later, by the orchestrator.
      Raises:  FaceModelError at construction if a model can't be loaded
                 (fail loudly at startup, not per photo); OSError per photo for
                 an unreadable image (contained by the pipeline's safe_analyze).
                 Thread-safe: onnxruntime sessions support concurrent run() calls
                 from the scheduler's worker threads (the ClipContentBackend
                 pattern).
    Implements: SR-010, LLR-014.
    """

    def __init__(
        self,
        detector_path: str,
        recognizer_path: str,
        *,
        det_threshold: float = _DET_SCORE_THRESHOLD,
        session_factory: Callable[[str], object] | None = None,
    ) -> None:
        factory = session_factory or _onnx_session
        self._det_threshold = det_threshold
        # Interrogating the sessions is inside the boundary on purpose: a
        # truncated or wrong-architecture artifact loads and then has no
        # declared inputs (IndexError) or an output count SCRFD doesn't
        # recognise (ValueError). Outside the try those escape as raw
        # exceptions past every FaceModelError handler — startup dies with a
        # traceback where SR-035 wants the feature degraded with a message.
        try:
            self._det = factory(detector_path)
            self._rec = factory(recognizer_path)
            self._det_input = self._det.get_inputs()[0].name
            self._rec_input = self._rec.get_inputs()[0].name
            self._layout = scrfd_layout(len(self._det.get_outputs()))
        except Exception as exc:
            raise FaceModelError(
                f"face model unavailable ({detector_path!r} / "
                f"{recognizer_path!r}): {exc}"
            ) from exc

    def __call__(self, image: np.ndarray) -> list[DetectedFace]:
        image = np.asarray(image, dtype=np.uint8)
        boxes, kps, scores = self._detect(image)
        results: list[DetectedFace] = []
        # `_detect` now suppresses, so every returned box is already a distinct
        # face; this path used to be the only one that did.
        for index in range(len(boxes)):
            x1, y1, x2, y2 = boxes[index]
            bbox = (float(x1), float(y1), float(x2 - x1), float(y2 - y1))
            aligned = _align_crop(image, kps[index])
            embedding = self._embed(aligned)
            results.append(DetectedFace(bbox, embedding, float(scores[index])))
        return results

    def _detect(self, image: np.ndarray, size: int | None = None):
        """Run SCRFD over the image; return boxes/kps/scores in original pixels.

        `size` is the blob's LONG side, defaulting to `_DET_INPUT_SIZE`. The
        presence path passes a smaller one (see `facePresenceSize`); the identity
        and enrolment paths do not, because their landmarks feed ArcFace
        alignment and the attention heuristic, where precision is worth the cost.
        Cheapness was measured for presence, not for recognition.
        """
        blob, scale = _detector_blob(image, size or _DET_INPUT_SIZE)
        outputs = self._det.run(None, {self._det_input: blob})
        fmc, strides, num_anchors, use_kps = self._layout
        # The blob is not necessarily square, so the decode is told the shape it
        # actually has rather than one assumed constant.
        boxes, kps, scores = decode_scrfd(
            outputs,
            blob.shape[2],
            blob.shape[3],
            fmc=fmc,
            strides=strides,
            num_anchors=num_anchors,
            use_kps=use_kps,
            score_threshold=self._det_threshold,
        )
        # SUPPRESS BEFORE ANYBODY COUNTS. `decode_scrfd` returns one box per
        # surviving ANCHOR, not one per face: a single face lights up several
        # anchors across the 8/16/32 strides, so an undeduplicated decode
        # reports the same person ten to twenty times. Measured on a real panel
        # frame with exactly one person in it on 2026-09-17: 10-24 raw boxes at
        # every blob size, all at the same centre, collapsing to 1 after NMS.
        #
        # This was invisible for as long as the only question asked of the
        # detector was "is a face present", where any positive count is the same
        # answer. WSN-067 made the COUNT itself the product, and the duplicates
        # became the product's value -- the wall reported four or more faces
        # with one person in the room, which pinned the filtered count at its
        # clamp, made the unlock path embed the SAME face four times at ~467 ms
        # each, and kept the face state flapping under the Owner's hands while
        # he was trying to type a PIN.
        #
        # `nms` already existed and `__call__` already used it; only this path,
        # the one the live service actually calls, skipped it.
        keep = nms(boxes, scores, _NMS_IOU)
        boxes, scores = boxes[keep], scores[keep]
        if kps is not None:
            kps = kps[keep]
        # Map blob coordinates back to the original frame.
        return boxes / scale, (kps / scale if kps is not None else None), scores

    def _embed(self, aligned: np.ndarray) -> np.ndarray:
        """ArcFace-embed a 112x112 aligned RGB crop; return the unit vector."""
        blob = ((aligned - _REC_MEAN) / _REC_STD).transpose(2, 0, 1)[np.newaxis]
        (embedding,) = self._rec.run(None, {self._rec_input: blob.astype(np.float32)})
        return l2_normalize(np.asarray(embedding, dtype=np.float32).reshape(-1))


def _detector_blob(image: np.ndarray, size: int = _DET_INPUT_SIZE) -> tuple[np.ndarray, float]:
    """Resize an RGB image into the detector blob; return (blob, scale).

    Aspect-preserving resize anchored top-left, `size` being the LONG side —
    `scale` (new/orig) is what the caller divides detected coordinates by to
    return to original pixels.

    NOT LETTERBOXED WHEN IT NEED NOT BE. InsightFace pads into a square, and
    this did too; for a 640x480 frame that spends 25% of every pass convolving
    over 160 rows of zeros. Both deployed graphs declare `[1, 3, ?, ?]` — two
    independent dynamic spatial dimensions — and SCRFD is fully convolutional,
    so a 4:3 blob is accepted and produces exactly the anchor counts
    `decode_scrfd` derives from the feature-map shape. Measured on the panel,
    dropping the padding is 1.40x faster at every size and changes no detection
    in the corpus (docs/METHOD_SCRFD_PREPROCESSING_2026-09-16.md).

    The square canvas is kept only for inputs whose sides are not both multiples
    of 32 after scaling: strides are 8/16/32, and a side that does not divide
    makes the strided feature maps disagree with the anchor grid.
    """
    height, width = image.shape[:2]
    if height / width > 1.0:
        new_height = size
        new_width = int(new_height / height * width)
    else:
        new_width = size
        new_height = int(new_width / width * height)
    scale = new_height / height
    resized = Image.fromarray(image).resize((new_width, new_height), Image.BILINEAR)
    if new_width % 32 == 0 and new_height % 32 == 0:
        canvas = np.asarray(resized, dtype=np.float32)
    else:
        canvas = np.zeros((size, size, 3), dtype=np.float32)
        canvas[:new_height, :new_width, :] = np.asarray(resized, dtype=np.float32)
    blob = ((canvas - _DET_MEAN) / _DET_STD).transpose(2, 0, 1)[np.newaxis]
    return blob.astype(np.float32), scale


def _align_crop(image: np.ndarray, landmarks: np.ndarray) -> np.ndarray:
    """Warp a face's 5 keypoints onto ARCFACE_TEMPLATE → a 112x112 RGB crop.

    Float32 (H, W, 3). Replicates InsightFace's `norm_crop` (similarity transform
    + warp) using Pillow's affine sampler so no opencv runtime dep is needed.
    """
    matrix = estimate_similarity_transform(landmarks, ARCFACE_TEMPLATE)
    inverse = invert_affine(matrix)  # Pillow samples output→input
    coeffs = (
        inverse[0, 0],
        inverse[0, 1],
        inverse[0, 2],
        inverse[1, 0],
        inverse[1, 1],
        inverse[1, 2],
    )
    crop = Image.fromarray(image).transform(
        (_REC_INPUT_SIZE, _REC_INPUT_SIZE),
        Image.AFFINE,
        coeffs,
        resample=Image.BILINEAR,
    )
    return np.asarray(crop, dtype=np.float32)


def _onnx_session(model_path: str):
    """Open a local ONNX model on CPU (import deferred to keep the module light)."""
    if not Path(model_path).is_file():
        raise OSError(f"model file not found: {model_path}")
    import onnxruntime as ort

    # One intra-op thread is not a throttle, it is cheaper. Leaving this unset
    # takes onnxruntime's all-cores default, which on this panel spends 744 ms
    # of CPU per SCRFD pass against 578 ms pinned to one thread (measured
    # 2026-09-15, det_10g at 1x3x640x640). The parallel split loses more to
    # synchronisation and cache traffic than it recovers: it buys 480 ms of
    # wall-clock against 608 ms, but occupies 1.55 cores to do it rather than
    # 0.95. Because the capture loop runs inference back to back, that
    # difference is sustained load -- about 155% of a core against 95%.
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    # SCRFD runs on a downsampled blob, so ORT warns VerifyOutputSizes once per
    # output per inference (~954 lines/min, benign). Muted on this session
    # only, so nothing else in the process loses its warnings. 3 = ERROR.
    # This factory also opens ArcFace, so the recognizer is muted too; a real
    # model failure still raises, which no log level touches.
    options.log_severity_level = 3
    return ort.InferenceSession(model_path, sess_options=options,
                                providers=["CPUExecutionProvider"])
