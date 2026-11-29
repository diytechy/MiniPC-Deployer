"""WI-247. Private per-camera sample bank with bounded diversity and revocation."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3

import numpy as np

PROFILE = {"colour": "camera_colour", "dim": "camera_colour", "ir": "camera_ir"}
SCHEMA = """CREATE TABLE IF NOT EXISTS samples (
    id INTEGER PRIMARY KEY,
    person TEXT NOT NULL,
    profile TEXT NOT NULL,
    session TEXT NOT NULL,
    vector BLOB NOT NULL
)"""


def diverse_indices(vectors, cap):
    """Retain farthest points by cosine distance with a stable input-order tie break."""
    n = len(vectors)
    if n <= cap:
        return list(range(n))
    similarity = np.full(n, -np.inf)
    selected = []
    for _ in range(cap):
        index = int(np.argmin(similarity))
        selected.append(index)
        np.maximum(similarity, vectors @ vectors[index], out=similarity)
        similarity[selected] = np.inf
    return selected


class CameraSamples:
    """Root-owned SQLite state. The CLI and service share the same transaction boundary."""

    def __init__(self, directory, cap=200, log=lambda _message: None):
        self.directory = Path(directory)
        self.path = self.directory / "samples.sqlite3"
        self.cap, self.log = cap, log
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory.chmod(0o700)
        with closing(self._connect()) as conn, conn:
            conn.execute(SCHEMA)
            conn.execute("CREATE INDEX IF NOT EXISTS session_idx ON samples(session)")
        self.path.chmod(0o600)

    def _connect(self):
        conn = sqlite3.connect(str(self.path), timeout=2)
        conn.execute("PRAGMA secure_delete=ON")
        return conn

    def enrol(self, person, session, samples):
        """Insert attributed vectors and cap each person's bank in one transaction."""
        with closing(self._connect()) as conn, conn:
            for light, vectors in samples.items():
                profile = PROFILE[light]
                conn.executemany("INSERT INTO samples(person,profile,session,vector) VALUES(?,?,?,?)",
                                 ((person, profile, session, np.asarray(vec, dtype="<f4").tobytes())
                                  for vec in vectors))
                rows = conn.execute("SELECT id,vector FROM samples WHERE person=? AND profile=? ORDER BY id",
                                    (person, profile)).fetchall()
                if len(rows) <= self.cap:
                    continue
                matrix = np.stack([np.frombuffer(blob, dtype="<f4") for _, blob in rows])
                keep = set(diverse_indices(matrix, self.cap))
                conn.executemany("DELETE FROM samples WHERE id=?",
                                 ((row[0],) for index, row in enumerate(rows) if index not in keep))
        self.log("treadmill gallery: enrolled session %s for %s" % (session, person))

    def retain(self, people):
        """Remove camera samples for every ID no longer in the household export."""
        with closing(self._connect()) as conn, conn:
            rows = conn.execute("SELECT DISTINCT person FROM samples").fetchall()
            removed = [row for row in rows if row[0] not in people]
            conn.executemany("DELETE FROM samples WHERE person=?", removed)
        if removed:
            self.log("treadmill gallery: removed samples for %d retired ID(s)" % len(removed))

    def profiles(self):
        """Read immutable per-person profile rows for the in-memory gallery."""
        result = {}
        with closing(self._connect()) as conn:
            for who, profile, vector in conn.execute("SELECT person,profile,vector FROM samples ORDER BY id"):
                result.setdefault(who, {}).setdefault(profile, []).append(np.frombuffer(vector, dtype="<f4"))
        return result

    def summary(self):
        """Return IDs and counts with no biometric content."""
        with closing(self._connect()) as conn:
            return conn.execute("SELECT person,profile,count(*) FROM samples GROUP BY person,profile "
                                "ORDER BY person,profile").fetchall()

    def revoke(self, session):
        """Delete the requested session's enrolments and emit an audit record."""
        with closing(self._connect()) as conn, conn:
            count = conn.execute("DELETE FROM samples WHERE session=?", (session,)).rowcount
        self.log("treadmill gallery: revoked %d sample(s) from session %s" % (count, session))
        return count
