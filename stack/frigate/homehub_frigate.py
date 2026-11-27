#!/usr/bin/env python3
"""Provision Frigate NVR storage (project 7108), render runtime config, and redact logs.

Frigate runs as a bounded, non-disruptive trial consuming the hub's existing local
go2rtc camera relays (video-only). Recordings stay in `/srv/media/Frigate` under
ext4 quota project 7108 (`root:root`, `0750`, POSIX ACLs stripped) and runtime
config lives in RAM under `/run/homehub-frigate/config.yml` (`0600`).
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import json
import os
import posixpath
import re
import stat
import sys
import tempfile
import urllib.parse
from typing import Any, Dict, Iterator, List, Mapping, NamedTuple, Optional, Sequence, Tuple

STACK = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, os.path.join(STACK, "clips"))
sys.path.insert(0, os.path.join(STACK, "door"))
import door_relay  # noqa: E402
import homehub_clips as clips  # noqa: E402
import homehub_scratch as scratch  # noqa: E402
import monitor_common as mc  # noqa: E402

MEDIA_MOUNT = clips.MEDIA_MOUNT
TRAINING_PROJECT = 7106
MEDIA_ARR_PROJECT = 7107
FRIGATE_PROJECT = 7108
MIB = clips.MIB

DEFAULT_MEDIA_DIR = MEDIA_MOUNT + "/Frigate"
DEFAULT_RUNTIME_DIR = "/run/homehub-frigate"
DEFAULT_RENDER_NODE = "/dev/dri/renderD128"
CONFIG_NAME = "config.yml"
FORBIDDEN_DIRS = ("Clips", "Training", "MediaArr", "lost+found")
ALLOWED_CAMERAS = ("door", "livingroom", "corner")

CAMERA_PROFILES = {
    "door": {
        "detect": {"enabled": True, "width": 512, "height": 512, "fps": 4},
        "objects": {"track": ["person", "car", "dog", "cat", "package"]},
    },
    "livingroom": {
        "detect": {"enabled": True, "width": 768, "height": 432, "fps": 3},
        "objects": {"track": ["person", "dog", "cat"]},
    },
    "corner": {
        "detect": {"enabled": True, "width": 512, "height": 288, "fps": 3},
        "objects": {"track": ["person", "dog", "cat"]},
    },
}


class RelayTarget(NamedTuple):
    camera: str
    lan_ip: str
    rtsp_port: int
    stream: str
    main_stream: Optional[str]
    username: str
    password: str
    upstream_host: str

    def rtsp_url(self, stream_name: str) -> str:
        user = urllib.parse.quote(self.username, safe="")
        pw = urllib.parse.quote(self.password, safe="")
        return "rtsp://%s:%s@%s:%d/%s?video" % (user, pw, self.lan_ip, self.rtsp_port, stream_name)


def frigate_root(knobs: Mapping[str, str]) -> str:
    """Resolve FRIGATE_MEDIA_DIR to a direct child of /srv/media, or raise Refused."""
    root = (knobs.get("FRIGATE_MEDIA_DIR") or DEFAULT_MEDIA_DIR).strip()
    if root != "/":
        root = root.rstrip("/")
    parent, name = posixpath.split(root)
    if (parent != MEDIA_MOUNT or name in FORBIDDEN_DIRS
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name)):
        raise scratch.Refused("FRIGATE_MEDIA_DIR must name a dedicated directory directly under " + MEDIA_MOUNT)
    return root


def parse_cap_mib(knobs: Mapping[str, str]) -> int:
    """Return strictly positive FRIGATE_CAP_MIB, refusing 0 or non-integers."""
    raw = (knobs.get("FRIGATE_CAP_MIB", "") or "102400").strip()
    if not re.fullmatch(r"[0-9]{1,12}", raw) or int(raw) <= 0:
        raise scratch.Refused("FRIGATE_CAP_MIB must be a positive whole number of MiB (> 0)")
    return int(raw)


def parse_days(knobs: Mapping[str, str], key: str, default: int) -> int:
    raw = (knobs.get(key, "") or str(default)).strip()
    if not re.fullmatch(r"[0-9]{1,4}", raw) or not 1 <= int(raw) <= 365:
        raise scratch.Refused("%s must be an integer between 1 and 365" % key)
    return int(raw)


def parse_cameras(knobs: Mapping[str, str]) -> List[str]:
    raw = (knobs.get("FRIGATE_CAMERAS", "") or "door").strip()
    seen: List[str] = []
    for part in raw.split(","):
        cam = part.strip()
        if not cam:
            continue
        if cam not in ALLOWED_CAMERAS:
            raise scratch.Refused("FRIGATE_CAMERAS contains unknown camera %r (allowed: %s)"
                                  % (cam, ", ".join(ALLOWED_CAMERAS)))
        if cam not in seen:
            seen.append(cam)
    if not seen:
        raise scratch.Refused("FRIGATE_CAMERAS must name at least one camera")
    return seen


def quota_limit_mib(usable: int, available: int, clips_used: int, clips_quota: int,
                    frigate_used: int, cap_mib: int,
                    training_used: int = 0, training_quota: int = 0,
                    media_arr_used: int = 0, media_arr_quota: int = 0) -> int:
    """Return the safe whole-MiB limit for Frigate, clipped to cap_mib (> 0).

    All size inputs other than cap_mib are bytes. Available blocks already exclude
    allocated data on disk. Reserve unused portions of Clips, Training, and active
    MediaArr quotas plus a 2% free-space floor. Add Frigate's own usage back so
    re-running ensure does not shrink the total ceiling.
    """
    if cap_mib <= 0:
        raise scratch.Refused("FRIGATE_CAP_MIB must be positive (> 0)")
    floor = (usable * 2 + 99) // 100
    rem_clips = max(0, clips_quota - clips_used)
    rem_training = max(0, training_quota - training_used)
    rem_media = max(0, media_arr_quota - media_arr_used)
    limit = max(0, available + frigate_used - rem_clips - rem_training - rem_media - floor) // MIB
    return min(cap_mib, limit)


@contextlib.contextmanager
def mounted_drive() -> Iterator[Tuple[int, str]]:
    """Yield (pinned mount directory fd, quota device path), or raise Refused."""
    ok, reason, entry = clips.media_mount_state(clips.MediaPaths())
    if not ok or entry is None:
        raise scratch.Refused(reason)
    major, minor = (int(part) for part in entry["majmin"].split(":"))
    fd = os.open(MEDIA_MOUNT, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.fstat(fd).st_dev != os.makedev(major, minor):
            raise scratch.Refused(MEDIA_MOUNT + " is no longer on the identified device")
        yield fd, entry["source"]
    finally:
        os.close(fd)


@contextlib.contextmanager
def open_directory(parent_fd: int, name: str, create: bool = False) -> Iterator[int]:
    """Open one child relative to parent_fd, optionally creating it `0700`. Reject symlinks."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(name, flags, dir_fd=parent_fd)
    except FileNotFoundError:
        if not create:
            raise
        os.mkdir(name, 0o700, dir_fd=parent_fd)
        fd = os.open(name, flags, dir_fd=parent_fd)
    try:
        if os.fstat(fd).st_dev != os.fstat(parent_fd).st_dev:
            raise scratch.Refused("Frigate directory is on a different filesystem: " + name)
        yield fd
    finally:
        os.close(fd)


def get_project(fd: int) -> Tuple[Optional[int], bool]:
    return scratch.get_project("/proc/self/fd/%d/." % fd)


def set_project(fd: int) -> None:
    scratch.set_project("/proc/self/fd/%d/." % fd, FRIGATE_PROJECT)


def directory_has_entries(fd: int) -> bool:
    with os.scandir(fd) as entries:
        return next(entries, None) is not None


def strip_posix_acls(fd: int) -> None:
    """Strip inherited default/access POSIX ACL xattrs (camera_capture privacy contract)."""
    target = "/proc/self/fd/%d/." % fd
    getx = getattr(os, "getxattr", None)
    remx = getattr(os, "removexattr", None)
    if getx is None or remx is None:
        return
    for attr in ("system.posix_acl_default", "system.posix_acl_access"):
        try:
            getx(target, attr)
        except OSError:
            continue
        remx(target, attr)


def verify_private_permissions(fd: int) -> None:
    """Verify root:root 0750 and no POSIX ACLs on `/srv/media/Frigate` (read-only guard)."""
    current = os.fstat(fd)
    if (current.st_uid, current.st_gid) != (0, 0) or stat.S_IMODE(current.st_mode) != 0o750:
        raise scratch.Refused("Frigate directory must be root:root 0750 (run ensure)")
    target = "/proc/self/fd/%d/." % fd
    getx = getattr(os, "getxattr", None)
    if getx is not None:
        for attr in ("system.posix_acl_default", "system.posix_acl_access"):
            try:
                getx(target, attr)
            except OSError:
                continue
            raise scratch.Refused("Frigate directory still carries %s (run ensure)" % attr)


def set_private_permissions(fd: int) -> None:
    """Enforce root:root 0750 and strip POSIX ACLs so indoor footage is never household-readable."""
    strip_posix_acls(fd)
    current = os.fstat(fd)
    if (current.st_uid, current.st_gid) != (0, 0):
        os.fchown(fd, 0, 0)
    if stat.S_IMODE(os.fstat(fd).st_mode) != 0o750:
        os.fchmod(fd, 0o750)


def prepare_directory(fd: int) -> None:
    """Assign project 7108 with inheritance before relaxing permissions; refuse populated foreign trees."""
    project, inherit = get_project(fd)
    if (project, inherit) != (FRIGATE_PROJECT, True):
        if project is None:
            raise scratch.Refused("could not read the Frigate directory's quota project")
        if directory_has_entries(fd):
            raise scratch.Refused("Frigate directory contains existing data in project %s (inherit=%s)"
                                  % (project, inherit))
        set_project(fd)
    set_private_permissions(fd)


def configured_quota(knobs: Mapping[str, str], drive_fd: int, device: str, frigate_used: int) -> int:
    """Read ext4 space and active sibling reservations (Clips, Training, MediaArr)."""
    cap_mib = parse_cap_mib(knobs)
    stats = os.fstatvfs(drive_fd)
    usable = (stats.f_blocks - (stats.f_bfree - stats.f_bavail)) * stats.f_frsize
    available = stats.f_bavail * stats.f_frsize

    clips_settings = clips.ClipsSettings(dict(knobs))
    clips_used, clips_hard = scratch.get_project_quota(device, clips.MEDIA_PROJECT)
    clips_budget = clips.media_quota_mib(clips_settings.cap_mib, clips_settings.quota_high_pct) * MIB

    training_used, training_quota = scratch.get_project_quota(device, TRAINING_PROJECT)
    if knobs.get("CAMERA_LIVINGROOM_CAPTURE_ENABLED", "").strip() == "true":
        training = (knobs.get("CAMERA_LIVINGROOM_CAPTURE_QUOTA_MIB", "") or "409600").strip()
        if not re.fullmatch(r"[0-9]{1,12}", training):
            raise scratch.Refused("CAMERA_LIVINGROOM_CAPTURE_QUOTA_MIB must be a non-negative whole number of MiB")
        training_quota = max(training_quota, int(training) * MIB)

    media_arr_used, media_arr_hard = scratch.get_project_quota(device, MEDIA_ARR_PROJECT)
    media_arr_quota = (max(media_arr_used, media_arr_hard)
                       if knobs.get("MEDIA_ARR_ENABLED", "").strip() == "true" else 0)

    return quota_limit_mib(
        usable, available, clips_used, max(clips_hard, clips_budget), frigate_used, cap_mib,
        training_used=training_used, training_quota=training_quota,
        media_arr_used=media_arr_used, media_arr_quota=media_arr_quota,
    )


def ensure(knobs: Mapping[str, str]) -> Dict[str, object]:
    """Prepare `/srv/media/Frigate` (root:root 0750, ACL-stripped, project 7108) and its hard quota."""
    root = posixpath.basename(frigate_root(knobs))
    with mounted_drive() as (drive_fd, device):
        used, hard = scratch.get_project_quota(device, FRIGATE_PROJECT)
        try:
            with open_directory(drive_fd, root) as root_fd:
                initialized = get_project(root_fd) == (FRIGATE_PROJECT, True)
        except FileNotFoundError:
            initialized = False
        if not initialized and (used > 0 or hard > 0):
            raise scratch.Refused("quota project %d is already in use outside the Frigate root" % FRIGATE_PROJECT)
        limit = configured_quota(knobs, drive_fd, device, used if initialized else 0)
        if not limit:
            raise scratch.Refused("no Frigate quota headroom after Clips, Training, MediaArr and 2% floor")
        with open_directory(drive_fd, root, create=True) as root_fd:
            prepare_directory(root_fd)
        if limit * MIB != hard:
            scratch.set_project_quota(device, FRIGATE_PROJECT, limit)
    return guard(knobs)


def guard(knobs: Mapping[str, str]) -> Dict[str, object]:
    """Read-only mount, directory, inheritance, and hard-quota check for Frigate."""
    root = frigate_root(knobs)
    with mounted_drive() as (drive_fd, device):
        try:
            with open_directory(drive_fd, posixpath.basename(root)) as root_fd:
                if get_project(root_fd) != (FRIGATE_PROJECT, True):
                    raise scratch.Refused("%s must inherit quota project %d (run ensure)" % (root, FRIGATE_PROJECT))
                verify_private_permissions(root_fd)
        except FileNotFoundError:
            raise scratch.Refused("%s does not exist on the media drive (run ensure)" % root) from None
        used, hard = scratch.get_project_quota(device, FRIGATE_PROJECT)
        if not hard:
            raise scratch.Refused("Frigate has no hard quota (run ensure)")
    return {"ready": True, "root": root, "project": FRIGATE_PROJECT,
            "used_mib": used // MIB, "quota_mib": hard // MIB}


def _port(text: str, key: str) -> int:
    if not re.fullmatch(r"[0-9]{1,5}", text or "") or not 1 <= int(text) <= 65535:
        raise scratch.Refused("%s is missing or not a valid port number" % key)
    return int(text)


def load_relay_targets(knobs: Mapping[str, str], raw: Mapping[str, str]) -> List[RelayTarget]:
    """Resolve enabled local go2rtc relay endpoints for every camera in FRIGATE_CAMERAS."""
    lan_ip = knobs.get("LAN_IP", "").strip()
    if not door_relay.IPV4_RE.fullmatch(lan_ip) or lan_ip == "0.0.0.0":
        raise scratch.Refused("LAN_IP must be a valid non-zero IPv4 address")
    cameras = parse_cameras(knobs)
    targets: List[RelayTarget] = []
    for cam in cameras:
        if cam == "door":
            if knobs.get("DOOR_RELAY_ENABLED", "").strip() != "true":
                raise scratch.Refused("DOOR_RELAY_ENABLED must be true for Frigate camera 'door'")
            port = _port((knobs.get("DOOR_RELAY_RTSP_PORT") or "8554").strip(), "DOOR_RELAY_RTSP_PORT")
            stream = (knobs.get("DOOR_RELAY_STREAM") or "door").strip()
            if not door_relay.STREAM_RE.fullmatch(stream):
                raise scratch.Refused("DOOR_RELAY_STREAM is invalid")
            username = door_relay.env_secret_value(raw.get("DOOR_RELAY_UPSTREAM_USERNAME", "")) or "admin"
            password = door_relay.env_secret_value(raw.get("DOOR_RELAY_UPSTREAM_PASSWORD", ""))
            upstream_host = knobs.get("DOOR_RELAY_UPSTREAM_HOST", "").strip()
            main_stream = None
            pw_key = "DOOR_RELAY_UPSTREAM_PASSWORD"
        else:
            prefix = "CAMERA_%s_RELAY_" % cam.upper()
            if knobs.get(prefix + "ENABLED", "").strip() != "true":
                raise scratch.Refused("%sENABLED must be true for Frigate camera %r" % (prefix, cam))
            default_port = "8564" if cam == "livingroom" else "8574"
            port = _port((knobs.get(prefix + "RTSP_PORT") or default_port).strip(), prefix + "RTSP_PORT")
            stream = (knobs.get(prefix + "STREAM") or cam).strip()
            if not door_relay.STREAM_RE.fullmatch(stream):
                raise scratch.Refused("%sSTREAM is invalid" % prefix)
            main_path = knobs.get(prefix + "MAIN_PATH", "").strip()
            main_stream = (stream + "-main") if main_path else None
            username = door_relay.env_secret_value(raw.get(prefix + "UPSTREAM_USERNAME", "")) or "admin"
            password = door_relay.env_secret_value(raw.get(prefix + "UPSTREAM_PASSWORD", ""))
            upstream_host = knobs.get(prefix + "UPSTREAM_HOST", "").strip()
            pw_key = prefix + "UPSTREAM_PASSWORD"
        if not password or re.search(r"[\r\n\0]", password):
            raise scratch.Refused("%s is missing or contains a control character" % pw_key)
        if not username or re.search(r"[\r\n\0]", username):
            raise scratch.Refused("relay username for camera %r is invalid" % cam)
        targets.append(RelayTarget(cam, lan_ip, port, stream, main_stream, username, password, upstream_host))
    return targets


def is_char_device(path: str) -> bool:
    try:
        return stat.S_ISCHR(os.stat(path).st_mode)
    except OSError:
        return False


def build_config(knobs: Mapping[str, str], raw: Mapping[str, str],
                 render_node: str = DEFAULT_RENDER_NODE) -> Dict[str, Any]:
    """Build Frigate 0.18 configuration dictionary (video-only relays, OpenVINO CPU, optional VA-API)."""
    targets = load_relay_targets(knobs, raw)
    retain_days = parse_days(knobs, "FRIGATE_RETAIN_DAYS", 3)
    events_days = parse_days(knobs, "FRIGATE_EVENTS_RETAIN_DAYS", 14)

    ffmpeg_cfg: Dict[str, Any] = {
        "output_args": {"record": "preset-record-generic"},
    }
    if is_char_device(render_node):
        ffmpeg_cfg["hwaccel_args"] = "preset-vaapi"

    cameras_cfg: Dict[str, Any] = {}
    for target in targets:
        profile = CAMERA_PROFILES[target.camera]
        if target.main_stream:
            inputs = [
                {"path": target.rtsp_url(target.main_stream), "roles": ["record"]},
                {"path": target.rtsp_url(target.stream), "roles": ["detect"]},
            ]
        else:
            inputs = [
                {"path": target.rtsp_url(target.stream), "roles": ["record", "detect"]},
            ]
        cameras_cfg[target.camera] = {
            "enabled": True,
            "ffmpeg": {"inputs": inputs},
            "detect": dict(profile["detect"]),
            "objects": {"track": list(profile["objects"]["track"])},
        }

    return {
        "version": "0.18-0",
        "mqtt": {"enabled": False},
        "auth": {"enabled": False},
        "telemetry": {"stats": {"intel_gpu_stats": False}},
        "detectors": {
            "ov": {"type": "openvino", "device": "CPU"},
        },
        "model": {
            "path": "/openvino-model/ssdlite_mobilenet_v2.xml",
            "input_tensor": "nhwc",
            "input_pixel_format": "bgr",
            "width": 300,
            "height": 300,
            "labelmap_path": "/openvino-model/coco_91cl_bkgr.txt",
        },
        "ffmpeg": ffmpeg_cfg,
        "record": {
            "enabled": True,
            "retain": {"days": retain_days, "mode": "motion"},
            "alerts": {"retain": {"days": events_days, "mode": "motion"}},
            "detections": {"retain": {"days": events_days, "mode": "motion"}},
        },
        "snapshots": {
            "enabled": True,
            "retain": {"default": events_days},
        },
        "cameras": cameras_cfg,
    }


def _yaml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    return json.dumps(str(value))


def dump_yaml(obj: Any, indent: int = 0) -> str:
    """Minimal dependency-free YAML serializer producing clean Frigate YAML."""
    pad = " " * indent
    lines: List[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            if isinstance(value, (dict, list)):
                lines.append("%s%s:" % (pad, key))
                lines.append(dump_yaml(value, indent + 2))
            else:
                lines.append("%s%s: %s" % (pad, key, _yaml_scalar(value)))
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, dict):
                first = True
                for key, value in item.items():
                    prefix = "%s- " % pad if first else "%s  " % pad
                    first = False
                    if isinstance(value, (dict, list)):
                        lines.append("%s%s:" % (prefix, key))
                        lines.append(dump_yaml(value, indent + 4))
                    else:
                        lines.append("%s%s: %s" % (prefix, key, _yaml_scalar(value)))
            elif isinstance(item, list):
                lines.append("%s-" % pad)
                lines.append(dump_yaml(item, indent + 2))
            else:
                lines.append("%s- %s" % (pad, _yaml_scalar(item)))
    return "\n".join(lines)


def write_private_file(path: str, payload: bytes) -> None:
    """Atomically write a `0600` file without leaving a world-readable window."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, mode=0o700, exist_ok=True)
    if hasattr(os, "fchmod"):
        os.chmod(directory, 0o700)
    fd, tmp = tempfile.mkstemp(prefix=".frigate-", dir=directory)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def render(knobs: Mapping[str, str], raw: Mapping[str, str],
           runtime_dir: str = DEFAULT_RUNTIME_DIR,
           render_node: str = DEFAULT_RENDER_NODE) -> str:
    """Render `/run/homehub-frigate/config.yml` (`0600`) atomically and return its path."""
    cfg = build_config(knobs, raw, render_node=render_node)
    text = "# Generated by homehub_frigate.py — do not edit\n" + dump_yaml(cfg) + "\n"
    out_path = os.path.join(runtime_dir, CONFIG_NAME)
    write_private_file(out_path, text.encode("utf-8"))
    return out_path


def make_redactor(targets: Sequence[RelayTarget]):
    """Build a multi-relay redactor masking passwords, base64 tokens, non-default users, and camera IPs."""
    secrets = set()
    camera_hosts = set()
    lan_ips = {t.lan_ip for t in targets if t.lan_ip}
    for t in targets:
        for form in (
            t.password,
            urllib.parse.quote(t.password, safe=""),
            urllib.parse.quote(t.password),
            base64.b64encode(("%s:%s" % (t.username, t.password)).encode("utf-8")).decode("ascii"),
        ):
            if form:
                secrets.add(form)
        if t.username and t.username != "admin":
            secrets.add(t.username)
            secrets.add(urllib.parse.quote(t.username, safe=""))
        if t.upstream_host and t.upstream_host not in lan_ips and not t.upstream_host.startswith("127."):
            camera_hosts.add(t.upstream_host)
    ordered_secrets = sorted(secrets, key=len, reverse=True)
    ordered_hosts = sorted(camera_hosts, key=len, reverse=True)

    def redact_line(text: str) -> str:
        text = door_relay.SECRET_URL_RE.sub(r"\1***@", text)
        for token in ordered_secrets:
            text = text.replace(token, "***")
        for host in ordered_hosts:
            text = re.sub(r"(?<![0-9.])%s(?![0-9])" % re.escape(host), "<camera>", text)
        return text

    return redact_line


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", default=os.path.join(STACK, ".env"))
    parser.add_argument("--runtime-dir", default=DEFAULT_RUNTIME_DIR)
    parser.add_argument("--render-node", default=os.environ.get("FRIGATE_RENDER_NODE", DEFAULT_RENDER_NODE))
    parser.add_argument("verb", choices=("enabled", "ensure", "guard", "render", "status", "redact-run"))
    parser.add_argument("cmd", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)

    knobs = mc.read_env_file(args.env_file)
    raw = door_relay.read_env_raw(args.env_file) if os.path.isfile(args.env_file) else {}
    for key in ("FRIGATE_ENABLED", "FRIGATE_MEDIA_DIR", "FRIGATE_CAP_MIB",
                "FRIGATE_CAMERAS", "FRIGATE_RETAIN_DAYS", "FRIGATE_EVENTS_RETAIN_DAYS"):
        if key in os.environ:
            knobs[key] = os.environ[key]

    if args.verb == "enabled":
        return 0 if knobs.get("FRIGATE_ENABLED", "").strip() == "true" else 1

    try:
        if args.verb == "ensure":
            result = ensure(knobs)
            print(json.dumps(result, sort_keys=True))
            return 0
        if args.verb == "guard":
            guard(knobs)
            return 0
        if args.verb == "status":
            result = guard(knobs)
            print(json.dumps(result, sort_keys=True))
            return 0
        if args.verb == "render":
            out = render(knobs, raw, runtime_dir=args.runtime_dir, render_node=args.render_node)
            print("frigate: rendered %s" % out)
            return 0
        if args.verb == "redact-run":
            cmd = list(args.cmd)
            if cmd and cmd[0] == "--":
                cmd = cmd[1:]
            if not cmd:
                raise scratch.Refused("redact-run requires a command after --")
            targets = load_relay_targets(knobs, raw)
            redactor = make_redactor(targets)
            return door_relay.redact_run(None, cmd, redactor=redactor)
    except (scratch.Refused, clips.Invalid, door_relay.Invalid, OSError) as exc:
        if args.verb == "status":
            print(json.dumps({"ready": False, "error": str(exc)}))
        else:
            print("frigate: %s" % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
