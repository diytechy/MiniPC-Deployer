"""Deliver confirmed operator treadmill lifecycles to the local NagLight tracker."""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
import threading
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from private_state import write_json

URL = "http://127.0.0.1:8787/api/treadmill-session"
RETRY_SEC = 30
SESSION = re.compile(r"[0-9a-f]{32}")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class NagLightOutbox:
    """Persist finalized sessions and retry on a worker with no HTTP proxy or redirect."""

    def __init__(self, directory, env, camera, operator_key, log):
        self.token = env.get("TRACKER_API_TOKEN", "").strip()
        self.user = env.get("CAMERA_%s_TREADMILL_TRACKER_USER" % camera.upper(), "").strip()
        if not self.token or not self.user or any(c in self.user + self.token for c in "\r\n"):
            raise ValueError("the local tracker token and owner identity are required")
        owner = hashlib.sha256((operator_key + "\0" + self.user).encode("utf-8")).hexdigest()
        self.directory = Path(directory) / owner
        self.log = log
        self.opener = build_opener(ProxyHandler({}), _NoRedirect())
        self._allowed = threading.Event()
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._last_failure = None

    def start(self):
        """Run HTTP delivery off the camera's inference loop."""
        threading.Thread(target=self._run, name="treadmill-naglight", daemon=True).start()

    def stop(self):
        """End the delivery worker without waiting on an HTTP request."""
        self._stop.set()
        self._ready.set()

    def allow(self, allowed):
        """Enable delivery only while the configured operator is in the gallery."""
        if allowed:
            self._allowed.set()
            self._ready.set()
        else:
            self._allowed.clear()

    def enqueue(self, session, start, stop):
        """An authorized final tally yields one idempotent pair of start/stop markers."""
        if not self._allowed.is_set() or not SESSION.fullmatch(session):
            return
        events = [{"event": "treadmill.session", "action": action, "operator": True, "at": at}
                  for action, at in (("start", start), ("stop", stop))]
        try:
            write_json(self.directory / (session + ".json"), {"session": session, "events": events})
        except OSError as exc:
            self.log("treadmill NagLight: could not queue session (%s)" % type(exc).__name__)
            return
        self._ready.set()

    def _flush(self):
        for path in self.directory.glob("*.json"):
            if self._stop.is_set() or not self._allowed.is_set():
                return
            if not SESSION.fullmatch(path.stem):
                continue
            try:
                payload = path.read_bytes()
                request = Request(URL, data=payload, headers={"Authorization": "Bearer " + self.token,
                                  "X-Forwarded-User": self.user, "Content-Type": "application/json"}, method="POST")
                with self.opener.open(request, timeout=3) as response:
                    if response.status != 200:
                        raise OSError("unexpected recorder response")
                path.unlink()
            except FileNotFoundError:
                continue
            except HTTPError as exc:
                if exc.code not in (400, 409):
                    raise
                path.replace(path.with_suffix(".rejected"))
                self.log("treadmill NagLight: held rejected session %s (HTTP %d)" % (path.stem, exc.code))
                continue
            self.log("treadmill NagLight: delivered session %s" % path.stem)

    def _run(self):
        while not self._stop.is_set():
            self._ready.wait(RETRY_SEC)
            self._ready.clear()
            if self._stop.is_set() or not self._allowed.is_set():
                continue
            try:
                self._flush()
            except (OSError, ValueError) as exc:
                failure = "HTTP %d" % exc.code if isinstance(exc, HTTPError) else type(exc).__name__
                if failure != self._last_failure:
                    self.log("treadmill NagLight: delivery pending (%s)" % failure)
                self._last_failure = failure
            else:
                self._last_failure = None
