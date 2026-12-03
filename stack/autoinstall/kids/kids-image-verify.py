#!/usr/bin/env python3
"""Verify that a staged kids-kiosk ISO carries a preserving reinstall seed.

Pure core (`verify_reinstall_seed_text`) validates the parsed cloud-init seed
document; thin I/O shell (`extract_reinstall_seed`, `verify_iso`) extracts
/nocloud-reinstall/user-data from the ISO with xorriso and fails closed if
xorriso or PyYAML is unavailable.

Contract:
  Inputs:  argv[1]: path to a staged ISO file
  Outputs: exit 0 on a valid kids-kiosk preserving reinstall ISO;
           exit 2 with a single reason line on stderr on any refusal or
           missing dependency.
  Raises:  ValueError from verify_reinstall_seed_text on any invalid seed.
Implements: SR-209, LLR-1853, LLR-1854
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

IMAGE_LABEL = "kids-image"
IMAGE_MOUNT = "/var/lib/kids-image"
SEED_ISO_PATH = "/nocloud-reinstall/user-data"
MAX_SEED_BYTES = 256 * 1024
EXPECTED_USERNAME = "kidsops"
EXPECTED_HOSTNAME = "kids-kiosk"


def verify_reinstall_seed_text(text: str) -> None:
    """Validate that `text` is an unattended kids-kiosk reinstall seed preserving kids-image.

    Contract:
      Inputs:  text: str (UTF-8 contents of /nocloud-reinstall/user-data)
      Outputs: None on success
      Raises:  ValueError explaining why the seed cannot safely reinstall the kiosk
    Implements: SR-209, LLR-1853, LLR-1854
    """
    import yaml

    first_line = text.splitlines()[0].strip() if text.splitlines() else ""
    if first_line != "#cloud-config":
        raise ValueError("reinstall seed does not start with #cloud-config")

    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"reinstall seed is not valid YAML: {exc}") from exc

    if not isinstance(doc, dict):
        raise ValueError("reinstall seed is not a YAML mapping")
    ai = doc.get("autoinstall")
    if not isinstance(ai, dict):
        raise ValueError("reinstall seed has no autoinstall mapping")
    if ai.get("interactive-sections"):
        raise ValueError("reinstall seed is interactive; reinstall must be unattended")

    ident = ai.get("identity")
    if (
        not isinstance(ident, dict)
        or ident.get("username") != EXPECTED_USERNAME
        or ident.get("hostname") != EXPECTED_HOSTNAME
    ):
        raise ValueError(
            "reinstall seed identity is not the kids kiosk "
            f"({EXPECTED_USERNAME}@{EXPECTED_HOSTNAME})"
        )

    storage = ai.get("storage")
    config = storage.get("config") if isinstance(storage, dict) else None
    if not isinstance(config, list) or not config:
        raise ValueError("reinstall seed has no explicit storage.config list")

    by_id = {a.get("id"): a for a in config if isinstance(a, dict) and a.get("id")}
    disks = [a for a in config if isinstance(a, dict) and a.get("type") == "disk"]
    if len(disks) != 1:
        raise ValueError(f"expected exactly one disk in storage.config, found {len(disks)}")
    disk = disks[0]
    if disk.get("preserve") is not True:
        raise ValueError("reinstall seed disk does not have preserve: true")
    if "wipe" in disk:
        raise ValueError("reinstall seed disk carries a wipe action")

    image_fmts = [
        a for a in config
        if isinstance(a, dict) and a.get("type") == "format" and a.get("label") == IMAGE_LABEL
    ]
    if len(image_fmts) != 1:
        raise ValueError(f"expected one format labelled {IMAGE_LABEL}, found {len(image_fmts)}")
    image_fmt = image_fmts[0]
    if image_fmt.get("preserve") is not True:
        raise ValueError(f"{IMAGE_LABEL} format does not have preserve: true")
    if image_fmt.get("fstype") != "ext4":
        raise ValueError(f"{IMAGE_LABEL} format must be ext4")

    image_part = by_id.get(image_fmt.get("volume"))
    if not image_part or image_part.get("type") != "partition":
        raise ValueError(f"{IMAGE_LABEL} format references no partition")
    if image_part.get("device") != disk.get("id"):
        raise ValueError(f"{IMAGE_LABEL} partition is not on the target disk")
    if image_part.get("preserve") is not True:
        raise ValueError(f"{IMAGE_LABEL} partition does not have preserve: true")
    if "wipe" in image_part:
        raise ValueError(f"{IMAGE_LABEL} partition carries a wipe action")

    parts = [a for a in config if isinstance(a, dict) and a.get("type") == "partition"]
    for part in parts:
        if part.get("preserve") is not True:
            raise ValueError(
                f"partition {part.get('id')!r} does not have preserve: true "
                "(reinstall must keep the existing partition table)"
            )

    image_mounts = [
        a for a in config
        if isinstance(a, dict) and a.get("type") == "mount" and a.get("device") == image_fmt.get("id")
    ]
    if len(image_mounts) != 1 or image_mounts[0].get("path") != IMAGE_MOUNT:
        raise ValueError(f"{IMAGE_LABEL} format is not mounted at {IMAGE_MOUNT}")

    root_mounts = [
        a for a in config
        if isinstance(a, dict) and a.get("type") == "mount" and a.get("path") == "/"
    ]
    if len(root_mounts) != 1 or root_mounts[0].get("device") == image_fmt.get("id"):
        raise ValueError("reinstall seed has no separate root (/) mount")


def extract_reinstall_seed(iso_path: Path) -> str:
    """Extract /nocloud-reinstall/user-data from `iso_path` using xorriso."""
    xorriso = shutil.which("xorriso")
    if not xorriso:
        raise ValueError("xorriso is not installed")
    if not iso_path.is_file() or iso_path.is_symlink():
        raise ValueError(f"ISO is not a regular file: {iso_path}")

    with tempfile.TemporaryDirectory(prefix="kids-iso-verify.") as tmp:
        out_file = Path(tmp) / "user-data"
        proc = subprocess.run(
            [xorriso, "-osirrox", "on", "-indev", str(iso_path), "-extract", SEED_ISO_PATH, str(out_file)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 or not out_file.is_file() or out_file.is_symlink():
            raise ValueError(f"ISO does not contain a readable {SEED_ISO_PATH}")
        size = out_file.stat().st_size
        if size == 0 or size > MAX_SEED_BYTES:
            raise ValueError(f"{SEED_ISO_PATH} size ({size} bytes) is out of bounds")
        return out_file.read_text(encoding="utf-8")


def verify_iso(iso_path: Path) -> None:
    """Extract and verify the preserving reinstall seed from `iso_path`."""
    try:
        import yaml  # noqa: F401
    except ImportError as exc:
        raise ValueError("PyYAML (python3-yaml) is not installed") from exc
    text = extract_reinstall_seed(iso_path)
    verify_reinstall_seed_text(text)


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: kids-image-verify <iso>", file=sys.stderr)
        return 2
    try:
        verify_iso(Path(argv[1]))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        print(f"kids-image-verify: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
