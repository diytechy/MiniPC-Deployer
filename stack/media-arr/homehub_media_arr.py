#!/usr/bin/env python3
"""Provision MediaArr on the identified ext4 media drive and verify its quota.

The downloader and importer share project 7107. Directory creation stays on a
verified mount descriptor so a disappearing drive cannot redirect it to `/`.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import posixpath
import re
import stat
import subprocess
import sys
from typing import Dict, Iterator, Mapping, Optional, Sequence, Tuple

STACK = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, os.path.join(STACK, "clips"))
import homehub_clips as clips  # noqa: E402
import homehub_scratch as scratch  # noqa: E402
import monitor_common as mc  # noqa: E402

MEDIA_MOUNT = clips.MEDIA_MOUNT
MEDIA_ARR_PROJECT = 7107
TRAINING_PROJECT = 7106  # Owned by camera-capture/camera_capture.py.
FRIGATE_PROJECT = 7108   # Owned by frigate/homehub_frigate.py (bounded trial).
MIB = clips.MIB
LAYOUT = {"usenet": ("incomplete", "complete"), "Videos": ("Movies", "TV"), "Music": ()}


def media_root(knobs: Mapping[str, str]) -> str:
    """Resolve MEDIA_ARR_DIR to a direct child of /srv/media, or raise Refused.

    Config: MEDIA_ARR_DIR in stack/.env, default /srv/media/MediaArr. A single
    component lets provisioning open it without following ancestor symlinks.
    """
    root = knobs.get("MEDIA_ARR_DIR") or MEDIA_MOUNT + "/MediaArr"
    if root != "/":
        root = root.rstrip("/")
    parent, name = posixpath.split(root)
    if (parent != MEDIA_MOUNT or name in ("Clips", "Training", "Frigate", "lost+found")
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name)):
        raise scratch.Refused("MEDIA_ARR_DIR must name a dedicated directory directly under " + MEDIA_MOUNT)
    return root


def media_gid(knobs: Mapping[str, str]) -> int:
    """Return the MediaArr container group ID, or raise Refused for an unsafe GID.

    Config: MEDIA_ARR_PGID from stack/.env or the environment, default 3000.
    Implements: SR-012.
    """
    value = knobs.get("MEDIA_ARR_PGID", "3000")
    if not re.fullmatch(r"[1-9][0-9]{0,8}", value):
        raise scratch.Refused("MEDIA_ARR_PGID must be a positive group ID of up to nine digits")
    return int(value)


def quota_limit_mib(usable: int, available: int, clips_used: int, clips_quota: int,
                    media_used: int, cap_mib: int, training_used: int = 0, training_quota: int = 0,
                    frigate_used: int = 0, frigate_quota: int = 0) -> int:
    """Return the maximum safe whole-MiB limit, clipped to cap_mib if positive.

    Inputs other than cap_mib are bytes. Available blocks already exclude
    allocated data. Reserve the unused portions of the Clips, Training and active
    Frigate quotas plus a 2% floor. Add MediaArr usage to calculate its total quota.
    A zero result means refuse to provision: ext4 interprets zero as unlimited.
    """
    floor = (usable * 2 + 99) // 100
    remaining_clips = max(0, clips_quota - clips_used)
    remaining_training = max(0, training_quota - training_used)
    remaining_frigate = max(0, frigate_quota - frigate_used)
    limit = max(0, available + media_used - remaining_clips - remaining_training - remaining_frigate - floor) // MIB
    return min(cap_mib, limit) if cap_mib else limit


@contextlib.contextmanager
def mounted_drive() -> Iterator[Tuple[int, str]]:
    """Yield (pinned mount directory fd, quota device path), or raise Refused.

    Uses the Clips mount and device-identity checks. Recheck the open fd
    against mountinfo in case the mount disappeared before open().
    """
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
    """Open one child relative to parent_fd, optionally creating it. Reject links and other devices."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(name, flags, dir_fd=parent_fd)
    except FileNotFoundError:
        if not create:
            raise
        # Owner-only until the project and the directory's ACL are in place.
        os.mkdir(name, 0o700, dir_fd=parent_fd)
        fd = os.open(name, flags, dir_fd=parent_fd)
    try:
        if os.fstat(fd).st_dev != os.fstat(parent_fd).st_dev:
            raise scratch.Refused("MediaArr directory is on a different filesystem: " + name)
        yield fd
    finally:
        os.close(fd)


def get_project(fd: int) -> Tuple[Optional[int], bool]:
    """Read (project ID, inheritance flag) on an open directory using the shared ext4 helper."""
    return scratch.get_project("/proc/self/fd/%d/." % fd)


def set_project(fd: int) -> None:
    """Set MediaArr's quota project with inheritance on an open directory, propagating ioctl errors."""
    scratch.set_project("/proc/self/fd/%d/." % fd, MEDIA_ARR_PROJECT)


def directory_has_entries(fd: int) -> bool:
    """Return whether an open directory contains any entry, including hidden files."""
    with os.scandir(fd) as entries:
        return next(entries, None) is not None


def set_permissions(fd: int, gid: int) -> None:
    """Set root ownership, container GID, 2775 and a group-writable ACL on an open directory."""
    current = os.fstat(fd)
    if (current.st_uid, current.st_gid) != (0, gid):
        os.fchown(fd, 0, gid)
    if stat.S_IMODE(os.fstat(fd).st_mode) != 0o2775:
        os.fchmod(fd, 0o2775)
    subprocess.run(["/usr/bin/setfacl", "-d", "--set", "u::rwx,g::rwx,o::rx",
                    "/proc/self/fd/%d/." % fd], pass_fds=(fd,), check=True)


def prepare_directory(fd: int, gid: int) -> None:
    """Set quota inheritance before granting write access. Refuse populated foreign projects."""
    project, inherit = get_project(fd)
    if (project, inherit) != (MEDIA_ARR_PROJECT, True):
        if project is None:
            raise scratch.Refused("could not read the MediaArr directory's quota project")
        if directory_has_entries(fd):
            raise scratch.Refused("a MediaArr directory contains existing data in project %s (inherit=%s)"
                                  % (project, inherit))
        set_project(fd)
    set_permissions(fd, gid)


def configured_quota(knobs: Mapping[str, str], drive_fd: int, device: str, media_used: int) -> int:
    """Read ext4 space and the Clips and Training reservations, returning the safe limit in MiB."""
    stats = os.fstatvfs(drive_fd)
    usable = (stats.f_blocks - (stats.f_bfree - stats.f_bavail)) * stats.f_frsize
    available = stats.f_bavail * stats.f_frsize
    clips_settings = clips.ClipsSettings(dict(knobs))
    clips_used, clips_hard = scratch.get_project_quota(device, clips.MEDIA_PROJECT)
    clips_budget = clips.media_quota_mib(clips_settings.cap_mib, clips_settings.quota_high_pct) * MIB
    training_used, training_quota = scratch.get_project_quota(device, TRAINING_PROJECT)
    if knobs.get("CAMERA_LIVINGROOM_CAPTURE_ENABLED") == "true":
        training = (knobs.get("CAMERA_LIVINGROOM_CAPTURE_QUOTA_MIB", "") or "409600").strip()
        if not re.fullmatch(r"[0-9]{1,12}", training):
            raise scratch.Refused("CAMERA_LIVINGROOM_CAPTURE_QUOTA_MIB must be a non-negative whole number of MiB")
        training_quota = max(training_quota, int(training) * MIB)
    frigate_used, frigate_quota = 0, 0
    if knobs.get("FRIGATE_ENABLED", "").strip() == "true":
        frigate_used, frigate_hard = scratch.get_project_quota(device, FRIGATE_PROJECT)
        frigate_cap = (knobs.get("FRIGATE_CAP_MIB", "") or "102400").strip()
        if not re.fullmatch(r"[0-9]{1,12}", frigate_cap) or int(frigate_cap) <= 0:
            raise scratch.Refused("FRIGATE_CAP_MIB must be a positive whole number of MiB (> 0)")
        frigate_quota = max(frigate_used, max(frigate_hard, int(frigate_cap) * MIB))
    cap = knobs.get("MEDIA_ARR_CAP_MIB", "") or "0"
    if not re.fullmatch(r"[0-9]{1,12}", cap):
        raise scratch.Refused("MEDIA_ARR_CAP_MIB must be a non-negative whole number of MiB")
    return quota_limit_mib(usable, available, clips_used, max(clips_hard, clips_budget), media_used, int(cap),
                           training_used=training_used, training_quota=training_quota,
                           frigate_used=frigate_used, frigate_quota=frigate_quota)


def ensure(knobs: Mapping[str, str]) -> Dict[str, object]:
    """Prepare the mounted MediaArr tree and its hard quota. Requires root.

    Config: MEDIA_ARR_DIR, MEDIA_ARR_PGID, MEDIA_ARR_CAP_MIB, CLIPS_CAP_MIB,
    CLIPS_QUOTA_HIGH_PCT and CAMERA_LIVINGROOM_CAPTURE_ENABLED/QUOTA_MIB in
    stack/.env. Returns the resulting quota status.
    Raises Refused on unsafe storage or OSError on a system operation failure.
    Implements: SR-012 (MediaArr opt-in storage prerequisite).
    """
    root = posixpath.basename(media_root(knobs))
    gid = media_gid(knobs)
    with mounted_drive() as (drive_fd, device):
        used, hard = scratch.get_project_quota(device, MEDIA_ARR_PROJECT)
        try:
            with open_directory(drive_fd, root) as root_fd:
                initialized = get_project(root_fd) == (MEDIA_ARR_PROJECT, True)
        except FileNotFoundError:
            initialized = False
        # An occupied project ID is safe to reuse only if this root already owns it.
        if not initialized and (used > 0 or hard > 0):
            raise scratch.Refused("quota project %d is already in use outside the MediaArr root" % MEDIA_ARR_PROJECT)
        limit = configured_quota(knobs, drive_fd, device, used if initialized else 0)
        if not limit:
            raise scratch.Refused("no MediaArr quota headroom after the Clips and Training reservations and 2% floor")
        with open_directory(drive_fd, root, create=True) as root_fd:
            prepare_directory(root_fd, gid)
            for name, children in LAYOUT.items():
                with open_directory(root_fd, name, create=True) as branch_fd:
                    prepare_directory(branch_fd, gid)
                    for child in children:
                        with open_directory(branch_fd, child, create=True) as child_fd:
                            prepare_directory(child_fd, gid)
        if limit * MIB != hard:
            scratch.set_project_quota(device, MEDIA_ARR_PROJECT, limit)
    return guard(knobs)


def guard(knobs: Mapping[str, str]) -> Dict[str, object]:
    """Read-only mount, directory, inheritance and hard-quota check. Returns quota status or raises Refused."""
    root = media_root(knobs)
    with mounted_drive() as (drive_fd, device):
        try:
            with open_directory(drive_fd, posixpath.basename(root)) as root_fd:
                if get_project(root_fd) != (MEDIA_ARR_PROJECT, True):
                    raise scratch.Refused("%s must inherit quota project %d (run ensure)" % (root, MEDIA_ARR_PROJECT))
        except FileNotFoundError:
            raise scratch.Refused("%s does not exist on the media drive (run ensure)" % root) from None
        used, hard = scratch.get_project_quota(device, MEDIA_ARR_PROJECT)
        if not hard:
            raise scratch.Refused("MediaArr has no hard quota (run ensure)")
    return {"ready": True, "root": root, "project": MEDIA_ARR_PROJECT,
            "used_mib": used // MIB, "quota_mib": hard // MIB}


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Check the enable switch or run ensure, guard or JSON status for MediaArr storage."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", default=os.path.join(STACK, ".env"))
    parser.add_argument("verb", choices=("ensure", "guard", "status", "enabled"))
    args = parser.parse_args(argv)
    knobs = mc.read_env_file(args.env_file)
    # Compose's shell environment takes precedence over its .env file.
    for key in ("MEDIA_ARR_DIR", "MEDIA_ARR_CAP_MIB", "MEDIA_ARR_PGID", "MEDIA_ARR_ENABLED",
                "FRIGATE_ENABLED", "FRIGATE_CAP_MIB"):
        if key in os.environ:
            knobs[key] = os.environ[key]
    if args.verb == "enabled":
        return 0 if knobs.get("MEDIA_ARR_ENABLED") == "true" else 1
    try:
        result = ensure(knobs) if args.verb == "ensure" else guard(knobs)
    except (scratch.Refused, clips.Invalid, OSError, subprocess.CalledProcessError) as exc:
        if args.verb == "status":
            print(json.dumps({"ready": False, "error": str(exc)}))
        else:
            print("media-arr: %s" % exc, file=sys.stderr)
        return 1
    if args.verb != "guard":
        print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
