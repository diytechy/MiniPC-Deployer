"""Read PictureSorter's committed household face export without writing to the share.

WI-246. Only IDs and counts leave the reader's diagnostic surface. Arrays are
loaded from the same bytes that passed the digest check, even if the writer
replaces the manifest or prunes the previous archive during a read.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import sys
import threading
import time
from types import MappingProxyType
from typing import Mapping, Optional
from zipfile import BadZipFile, ZipFile
import zlib


DEFAULT_DIR = "/srv/library/Private/PictureSorter/.picturesorter/exports/household-faces"
MANIFEST = "manifest.json"
EMBEDDING_DIM = 512
CHIP_SIZE = 112
MAX_MANIFEST_BYTES = 1 << 20
# A fifty-chip profile uses about 2 MiB. Keep the old gallery, the new archive
# and all extracted arrays inside a bounded share of the 512 MiB unit.
MAX_ARCHIVE_BYTES = 32 << 20


class GalleryError(ValueError):
    """An export cannot be used. The message contains no share or biometric data."""


@dataclass(frozen=True)
class Person:
    """Display name, unit embeddings and aligned RGB chips (schema 2 only)."""

    name: str
    embeddings: object
    chips: Optional[object] = None


@dataclass(frozen=True)
class HouseholdGallery:
    """One validated export with canonical p_<person_id> keys."""

    export_id: str
    people: Mapping[str, Person]

    def summary(self):
        """The contents suitable for an operator's console."""
        return {"export_id": self.export_id, "people": len(self.people),
                "samples": {key: person.embeddings.shape[0] for key, person in self.people.items()}}


def _read_file(path, limit, label):
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise GalleryError("%s exceeds the gallery memory budget" % label)
    return data


def _manifest(directory):
    path = directory / MANIFEST
    try:
        stamp = path.stat()
        if not stat.S_ISREG(stamp.st_mode):
            raise GalleryError("manifest is not a regular file")
        data = json.loads(_read_file(path, MAX_MANIFEST_BYTES, "manifest"))
    except FileNotFoundError as exc:
        raise GalleryError("manifest is missing") from exc
    except OSError as exc:
        raise GalleryError("manifest cannot be read") from exc
    except GalleryError:
        raise
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise GalleryError("manifest is not valid JSON") from exc
    if not isinstance(data, dict):
        raise GalleryError("manifest must contain an object")
    export_id = data.get("export_id")
    if not isinstance(export_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", export_id):
        raise GalleryError("manifest export ID is invalid")
    return data, (stamp.st_mtime_ns, export_id)


def _arrays(directory, manifest):
    import numpy as np

    version = manifest.get("schema_version")
    if type(version) is not int or version not in (1, 2):
        raise GalleryError("unsupported schema version")
    if manifest.get("model") != "w600k_r50" or manifest.get("lighting") != "photo_daylight":
        raise GalleryError("unexpected model or lighting")
    if manifest.get("embedding_dim") != EMBEDDING_DIM:
        raise GalleryError("unexpected embedding dimension")
    if version == 2 and (manifest.get("chips") is not True or manifest.get("chip_size") != CHIP_SIZE
                         or manifest.get("alignment") != "arcface_5pt"):
        raise GalleryError("unsupported face chip layout")
    filename, digest = manifest.get("embeddings_file"), manifest.get("embeddings_sha256")
    if not isinstance(filename, str) or not re.fullmatch(r"embeddings-[0-9a-f]{12}\.npz", filename):
        raise GalleryError("invalid embeddings file name")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise GalleryError("invalid embeddings SHA-256")
    path = directory / filename
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise GalleryError("embeddings file is not a regular file")
        payload = _read_file(path, MAX_ARCHIVE_BYTES, "embeddings archive")
    except FileNotFoundError as exc:
        raise GalleryError("embeddings file is missing") from exc
    except OSError as exc:
        raise GalleryError("embeddings file cannot be read") from exc
    if hashlib.sha256(payload).hexdigest() != digest:
        raise GalleryError("embeddings SHA-256 mismatch")
    people = manifest.get("people")
    if not isinstance(people, list):
        raise GalleryError("manifest people must be a list")
    export_id = manifest["export_id"]
    result = {}
    try:
        stream = io.BytesIO(payload)
        with ZipFile(stream) as zipfile:
            if sum(entry.file_size for entry in zipfile.infolist()) > MAX_ARCHIVE_BYTES:
                raise GalleryError("expanded embeddings archive exceeds the gallery memory budget")
        stream.seek(0)
        with np.load(stream, allow_pickle=False) as archive:
            token = archive["__export_id__"]
            if token.ndim != 0 or token.dtype.kind != "U" or token.item() != export_id:
                raise GalleryError("embeddings export ID mismatch")
            for row in people:
                key, person = _person(row, archive, version)
                if key in result:
                    raise GalleryError("duplicate person ID")
                result[key] = person
    except GalleryError:
        raise
    except (BadZipFile, EOFError, TypeError, ValueError, KeyError, OSError, zlib.error) as exc:
        raise GalleryError("embeddings archive contains invalid or missing arrays") from exc
    return HouseholdGallery(export_id, MappingProxyType(result))


def _person(row, archive, version):
    import numpy as np

    if not isinstance(row, dict):
        raise GalleryError("invalid person entry")
    person_id, count, name = row.get("person_id"), row.get("sample_count"), row.get("name")
    if (type(person_id) is not int or person_id < 1 or type(count) is not int or count < 1
            or not isinstance(name, str) or not name.strip()):
        raise GalleryError("invalid person ID, name or sample count")
    key = "p_%d" % person_id
    if row.get("array_key") != key:
        raise GalleryError("person array key does not match person ID")
    embeddings = archive[key]
    if (embeddings.dtype != np.float32 or embeddings.shape != (count, EMBEDDING_DIM)
            or not np.isfinite(embeddings).all()
            or not np.allclose(np.linalg.norm(embeddings, axis=1), 1, atol=1e-4)):
        raise GalleryError("invalid embedding shape or norm")
    embeddings.setflags(write=False)
    chips = None
    if version == 2:
        chips = archive["c_%d" % person_id]
        if chips.dtype != np.uint8 or chips.shape != (count, CHIP_SIZE, CHIP_SIZE, 3):
            raise GalleryError("invalid face chip shape")
        chips.setflags(write=False)
    return key, Person(name, embeddings, chips)


def read_export(directory):
    """Return a validated snapshot or raise GalleryError. A zero-person export is valid."""
    directory = Path(directory)
    manifest, _ = _manifest(directory)
    return _arrays(directory, manifest)


class GalleryReloader:
    """Poll a manifest on a monotonic clock, keeping the last good snapshot on failure."""

    def __init__(self, directory, poll_sec=300, log=lambda message: None, prepare=None):
        self.directory, self.poll_sec, self.log = Path(directory), poll_sec, log
        self.prepare = prepare
        self.snapshot = (None, None)
        self._next_poll = float("-inf")
        self._stamp = None
        self._failure = None
        self._stop = threading.Event()

    @property
    def current(self):
        """The validated export within the atomically swapped snapshot."""
        return self.snapshot[0]

    def poll(self, mono):
        """Return the current snapshot. Replace it only after full validation."""
        if mono < self._next_poll:
            return self.current
        self._next_poll = mono + self.poll_sec
        try:
            manifest, stamp = _manifest(self.directory)
            if stamp == self._stamp and self._failure is None:
                return self.current
            gallery = _arrays(self.directory, manifest)
            prepared = self.prepare(gallery) if self.prepare is not None else None
        except GalleryError as exc:
            if str(exc) != self._failure:
                self.log("household gallery: %s" % exc)
                self._failure = str(exc)
            return self.current
        self.snapshot, self._stamp, self._failure = (gallery, prepared), stamp, None
        self.log("household gallery: loaded export %s (%d people)" % (gallery.export_id, len(gallery.people)))
        return self.current

    def start(self):
        """Read the share on a worker so a stalled filesystem cannot stall presence."""
        threading.Thread(target=self._run, name="household-gallery", daemon=True).start()

    def stop(self):
        """Stop future polls without waiting on outstanding filesystem I/O."""
        self._stop.set()

    def _run(self):
        while not self._stop.is_set():
            try:
                self.poll(time.monotonic())
            except Exception as exc:
                # A dependency or corrupt archive can fail outside our parser.
                # The type is useful in the journal without exposing raw data.
                reason = "reader failed (%s)" % type(exc).__name__
                if self._failure != reason:
                    self.log("household gallery: " + reason)
                    self._failure = reason
            self._stop.wait(self.poll_sec)


def check(directory):
    """Validate a private export and print only its ID and aggregate sample counts."""
    try:
        print(json.dumps(read_export(directory).summary(), sort_keys=True))
    except (GalleryError, ImportError) as exc:
        print("household gallery: %s" % exc, file=sys.stderr)
        return 1
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("verb", choices=("check",))
    parser.add_argument("--directory", default=os.environ.get("HOUSEHOLD_FACES_DIR", DEFAULT_DIR))
    return check(parser.parse_args().directory)


if __name__ == "__main__":
    sys.exit(main())
