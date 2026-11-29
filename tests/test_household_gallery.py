"""WI-246: PictureSorter export interoperability and recovery after a torn read."""
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import threading

import pytest

np = pytest.importorskip("numpy")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "stack" / "camera-presence"))
from household_gallery import GalleryError, GalleryReloader, read_export
import household_gallery


def write_export(path, export_id="first", version=1, ids=(1, 2), **overrides):
    people = [{"person_id": pid, "name": "Example", "array_key": "p_%d" % pid, "sample_count": 1}
              for pid in ids]
    arrays = {"__export_id__": np.array(export_id)}
    for pid in ids:
        arrays["p_%d" % pid] = np.eye(1, 512, pid, dtype=np.float32)
        if version == 2:
            arrays["c_%d" % pid] = np.zeros((1, 112, 112, 3), dtype=np.uint8)
    payload = io.BytesIO()
    np.savez(payload, **arrays)
    digest = hashlib.sha256(payload.getvalue()).hexdigest()
    name = "embeddings-%s.npz" % digest[:12]
    (path / name).write_bytes(payload.getvalue())
    manifest = dict(schema_version=version, export_id=export_id, model="w600k_r50", embedding_dim=512,
                    lighting="photo_daylight", embeddings_file=name, embeddings_sha256=digest, people=people)
    if version == 2:
        manifest.update(chips=True, chip_size=112, alignment="arcface_5pt")
    manifest.update(overrides)
    (path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return manifest


@pytest.mark.parametrize("version", [1, 2])
def test_reads_duplicate_display_names_as_separate_ids(tmp_path, version):
    write_export(tmp_path, version=version)
    gallery = read_export(tmp_path)
    assert list(gallery.people) == ["p_1", "p_2"]
    assert gallery.people["p_1"].name == gallery.people["p_2"].name
    assert gallery.people["p_2"].embeddings[0, 2] == 1
    assert (gallery.people["p_2"].chips is not None) == (version == 2)
    assert gallery.summary() == {"export_id": "first", "people": 2, "samples": {"p_1": 1, "p_2": 1}}


def test_empty_manifest_is_valid_and_removes_people(tmp_path):
    write_export(tmp_path, ids=())
    assert read_export(tmp_path).people == {}


@pytest.mark.parametrize("override,message", [
    ({"model": "different"}, "model"),
    ({"embeddings_file": "../embeddings-f00000000000.npz"}, "file name"),
    ({"export_id": "different"}, "export ID mismatch"),
    ({"embedding_dim": 256}, "embedding dimension"),
])
def test_refuses_incompatible_exports(tmp_path, override, message):
    if "export_id" in override:
        manifest = write_export(tmp_path)
        manifest.update(override)
        (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    else:
        write_export(tmp_path, **override)
    with pytest.raises(GalleryError, match=message):
        read_export(tmp_path)


def test_bad_exports_keep_last_good_and_reloads_swap_even_at_same_mtime(tmp_path):
    manifest = write_export(tmp_path)
    messages = []
    loader = GalleryReloader(tmp_path, 5, messages.append)
    first = loader.poll(0)
    assert first.export_id == "first"
    blob = tmp_path / manifest["embeddings_file"]
    blob.unlink()
    manifest_path = tmp_path / "manifest.json"
    manifest_path.touch()
    assert loader.poll(5) is first
    assert loader.poll(10) is first
    assert sum("missing" in m for m in messages) == 1
    blob.write_bytes(b"torn")
    assert loader.poll(15) is first
    assert any("SHA-256 mismatch" in m for m in messages)
    old_stat = manifest_path.stat()
    write_export(tmp_path, export_id="second", ids=(2,))
    os.utime(manifest_path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    assert loader.poll(19) is first
    second = loader.poll(20)
    assert second.export_id == "second"
    assert list(second.people) == ["p_2"]
    assert list(first.people) == ["p_1", "p_2"]


def test_stalled_share_does_not_block_snapshot_or_shutdown(tmp_path, monkeypatch):
    write_export(tmp_path)
    loader = GalleryReloader(tmp_path)
    first = loader.poll(0)
    entered, release = threading.Event(), threading.Event()

    def blocked(_directory):
        entered.set()
        release.wait(5)
        raise GalleryError("test stall")

    monkeypatch.setattr(household_gallery, "_manifest", blocked)
    loader.start()
    try:
        assert entered.wait(2)
        assert loader.current is first
        loader.stop()
        assert not release.is_set()
    finally:
        release.set()
