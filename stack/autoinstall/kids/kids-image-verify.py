#!/usr/bin/env python3
"""Verify that a staged kids-kiosk ISO carries a complete preserving reinstall seed.

Pure core (`verify_reinstall_seed_text`, `verify_meta_data_text`) validates the
parsed cloud-init user-data and NoCloud meta-data documents against the
installed kiosk's expected hostname and image partition number; thin I/O shell
(`verify_iso`) inspects boot files and extracts the NoCloud seed from the ISO
with xorriso, failing closed if xorriso or PyYAML is unavailable.

Contract:
  Inputs:  <iso> --expected-hostname <host> --expected-part-number <N>
           (when --expected-hostname is omitted, reads /etc/hostname)
  Outputs: exit 0 on a valid kids-kiosk preserving reinstall ISO;
           exit 2 with a single reason line on stderr on any refusal or
           missing dependency.
  Raises:  ValueError from pure validators on any invalid seed or metadata.
Implements: SR-209, LLR-1853, LLR-1854
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

IMAGE_LABEL = "kids-image"
IMAGE_MOUNT = "/var/lib/kids-image"
SEED_ISO_PATH = "/nocloud-reinstall/user-data"
META_ISO_PATH = "/nocloud-reinstall/meta-data"
BOOT_ISO_PATHS = ("/casper/vmlinuz", "/casper/initrd")
MAX_SEED_BYTES = 256 * 1024
MAX_META_BYTES = 64 * 1024
EXPECTED_USERNAME = "kidsops"
ALLOWED_STORAGE_TYPES = frozenset({"disk", "partition", "format", "mount"})
REQUIRED_SYSTEM_MOUNTS = frozenset({"/", "/boot", "/boot/efi"})
HOSTNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]*$")


def _is_pos_int(val: object) -> bool:
    return type(val) is int and val >= 1


def _validate_expected_hostname(expected_hostname: str) -> str:
    host = (expected_hostname or "").strip()
    if not host or not HOSTNAME_RE.fullmatch(host):
        raise ValueError(f"invalid expected hostname: {expected_hostname!r}")
    return host


def verify_meta_data_text(text: str, *, expected_hostname: str) -> None:
    """Validate /nocloud-reinstall/meta-data YAML against expected_hostname."""
    import yaml

    host = _validate_expected_hostname(expected_hostname)
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"reinstall meta-data is not valid YAML: {exc}") from exc
    if not isinstance(doc, dict):
        raise ValueError("reinstall meta-data must be a YAML mapping")
    iid = doc.get("instance-id")
    if not isinstance(iid, str) or not iid.strip():
        raise ValueError("reinstall meta-data has no instance-id")
    local_host = doc.get("local-hostname")
    if local_host != host:
        raise ValueError(
            f"reinstall meta-data local-hostname is {local_host!r}, expected {host!r}"
        )


def verify_reinstall_seed_text(
    text: str,
    *,
    expected_hostname: str,
    expected_part_number: int = 3,
) -> None:
    """Validate that `text` is an unattended kids-kiosk reinstall seed preserving kids-image.

    Validates the complete curtin storage graph: only disk/partition/format/mount
    actions, unique ids, a single preserved GPT disk with no wipe, all partitions
    preserved on that disk with unique partition numbers, at most one format per
    partition, the kids-image ext4 format preserved and bound to
    `expected_part_number` with no wipe and mounted at /var/lib/kids-image, plus
    separate /, /boot and /boot/efi mounts.

    Contract:
      Inputs:  text: str (UTF-8 contents of /nocloud-reinstall/user-data)
               expected_hostname: str (installed kiosk hostname, e.g. kids-kiosk or kids-kiosk-vmtest)
               expected_part_number: int >= 1 (partition number holding /var/lib/kids-image)
      Outputs: None on success
      Raises:  ValueError explaining why the seed cannot safely reinstall the kiosk
    Implements: SR-209, LLR-1853, LLR-1854
    """
    import yaml

    host = _validate_expected_hostname(expected_hostname)
    if not _is_pos_int(expected_part_number):
        raise ValueError(f"invalid expected partition number: {expected_part_number!r}")

    lines = text.splitlines()
    first_line = lines[0].strip() if lines else ""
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
        or ident.get("hostname") != host
    ):
        raise ValueError(
            "reinstall seed identity does not match this kids kiosk "
            f"({EXPECTED_USERNAME}@{host})"
        )

    storage = ai.get("storage")
    if not isinstance(storage, dict):
        raise ValueError("reinstall seed has no storage mapping")
    extra_storage_keys = set(storage) - {"config"}
    if extra_storage_keys:
        raise ValueError(
            f"reinstall seed has unexpected storage keys: {sorted(extra_storage_keys)}"
        )
    config = storage.get("config")
    if not isinstance(config, list) or not config:
        raise ValueError("reinstall seed has no explicit storage.config list")

    by_id: dict[str, dict] = {}
    for idx, action in enumerate(config):
        if not isinstance(action, dict):
            raise ValueError(f"storage.config[{idx}] is not a mapping")
        atype = action.get("type")
        if atype not in ALLOWED_STORAGE_TYPES:
            raise ValueError(f"unsupported storage action type: {atype!r}")
        aid = action.get("id")
        if not isinstance(aid, str) or not aid.strip():
            raise ValueError(f"storage.config[{idx}] has no valid id")
        if aid in by_id:
            raise ValueError(f"duplicate storage action id: {aid!r}")
        by_id[aid] = action

    disks = [a for a in config if a["type"] == "disk"]
    if len(disks) != 1:
        raise ValueError(f"expected exactly one disk in storage.config, found {len(disks)}")
    disk = disks[0]
    if disk.get("ptable") != "gpt":
        raise ValueError("reinstall seed disk must use ptable: gpt")
    if disk.get("preserve") is not True:
        raise ValueError("reinstall seed disk does not have preserve: true")
    if "wipe" in disk:
        raise ValueError("reinstall seed disk carries a wipe action")

    parts = [a for a in config if a["type"] == "partition"]
    parts_by_id: dict[str, dict] = {}
    seen_part_numbers: set[int] = set()
    for part in parts:
        if part.get("device") != disk["id"]:
            raise ValueError(f"partition {part['id']!r} is not on the target disk")
        if part.get("preserve") is not True:
            raise ValueError(
                f"partition {part['id']!r} does not have preserve: true "
                "(reinstall must keep the existing partition table)"
            )
        num = part.get("number")
        if not _is_pos_int(num):
            raise ValueError(f"partition {part['id']!r} has invalid partition number {num!r}")
        if num in seen_part_numbers:
            raise ValueError(f"duplicate partition number {num}")
        seen_part_numbers.add(num)
        parts_by_id[part["id"]] = part

    fmts = [a for a in config if a["type"] == "format"]
    fmts_by_id: dict[str, dict] = {}
    fmt_by_volume: dict[str, dict] = {}
    for fmt in fmts:
        vol = fmt.get("volume")
        if vol not in parts_by_id:
            raise ValueError(f"format {fmt['id']!r} references unknown partition {vol!r}")
        if vol in fmt_by_volume:
            raise ValueError(f"partition {vol!r} is targeted by more than one format action")
        fmt_by_volume[vol] = fmt
        fmts_by_id[fmt["id"]] = fmt

    image_fmts = [a for a in fmts if a.get("label") == IMAGE_LABEL]
    if len(image_fmts) != 1:
        raise ValueError(f"expected one format labelled {IMAGE_LABEL}, found {len(image_fmts)}")
    image_fmt = image_fmts[0]
    if image_fmt.get("preserve") is not True:
        raise ValueError(f"{IMAGE_LABEL} format does not have preserve: true")
    if image_fmt.get("fstype") != "ext4":
        raise ValueError(f"{IMAGE_LABEL} format must be ext4")
    if "wipe" in image_fmt:
        raise ValueError(f"{IMAGE_LABEL} format carries a wipe action")

    image_part = parts_by_id[image_fmt["volume"]]
    if "wipe" in image_part:
        raise ValueError(f"{IMAGE_LABEL} partition carries a wipe action")
    if image_part["number"] != expected_part_number:
        raise ValueError(
            f"{IMAGE_LABEL} partition number is {image_part['number']}, "
            f"expected partition number {expected_part_number}"
        )

    mounts = [a for a in config if a["type"] == "mount"]
    seen_mount_devices: set[str] = set()
    mount_by_path: dict[str, dict] = {}
    for mnt in mounts:
        dev = mnt.get("device")
        path = mnt.get("path")
        if dev not in fmts_by_id:
            raise ValueError(f"mount {mnt['id']!r} references unknown format {dev!r}")
        if not isinstance(path, str) or not path.startswith("/"):
            raise ValueError(f"mount {mnt['id']!r} has invalid path {path!r}")
        if dev in seen_mount_devices:
            raise ValueError(f"format {dev!r} is mounted more than once")
        if path in mount_by_path:
            raise ValueError(f"mount path {path!r} is declared more than once")
        seen_mount_devices.add(dev)
        mount_by_path[path] = mnt

    image_mount = mount_by_path.get(IMAGE_MOUNT)
    if not image_mount or image_mount["device"] != image_fmt["id"]:
        raise ValueError(f"{IMAGE_LABEL} format is not mounted at {IMAGE_MOUNT}")

    for sys_path in sorted(REQUIRED_SYSTEM_MOUNTS):
        sys_mount = mount_by_path.get(sys_path)
        if not sys_mount or sys_mount["device"] == image_fmt["id"]:
            raise ValueError(f"reinstall seed has no separate {sys_path} mount")


def _check_iso_regular_file(xorriso: str, iso_path: Path, iso_member: str, *, min_bytes: int) -> None:
    """Confirm `iso_member` exists in `iso_path` as a regular file of at least `min_bytes`."""
    proc = subprocess.run(
        [xorriso, "-indev", str(iso_path), "-lsl", iso_member],
        capture_output=True,
        text=True,
        check=False,
    )
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if proc.returncode != 0 or len(lines) != 1:
        raise ValueError(f"ISO is missing required file {iso_member}")
    parts = lines[0].split()
    if len(parts) < 5 or not parts[0].startswith("-"):
        raise ValueError(f"ISO entry {iso_member} is not a regular file")
    try:
        size = int(parts[4])
    except ValueError as exc:
        raise ValueError(f"could not parse size of {iso_member} in ISO") from exc
    if size < min_bytes:
        raise ValueError(f"ISO file {iso_member} is empty ({size} bytes)")


def _extract_iso_text(xorriso: str, iso_path: Path, iso_member: str, max_bytes: int) -> str:
    """Extract a bounded UTF-8 text file from `iso_path` using xorriso."""
    with tempfile.TemporaryDirectory(prefix="kids-iso-verify.") as tmp:
        out_file = Path(tmp) / "extracted"
        proc = subprocess.run(
            [xorriso, "-osirrox", "on", "-indev", str(iso_path), "-extract", iso_member, str(out_file)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 or not out_file.is_file() or out_file.is_symlink():
            raise ValueError(f"ISO does not contain a readable {iso_member}")
        size = out_file.stat().st_size
        if size == 0 or size > max_bytes:
            raise ValueError(f"{iso_member} size ({size} bytes) is out of bounds")
        return out_file.read_text(encoding="utf-8")


def verify_iso(
    iso_path: Path,
    *,
    expected_hostname: str,
    expected_part_number: int = 3,
) -> None:
    """Verify boot files, NoCloud metadata and preserving reinstall seed in `iso_path`."""
    try:
        import yaml  # noqa: F401
    except ImportError as exc:
        raise ValueError("PyYAML (python3-yaml) is not installed") from exc

    xorriso = shutil.which("xorriso")
    if not xorriso:
        raise ValueError("xorriso is not installed")
    if not iso_path.is_file() or iso_path.is_symlink():
        raise ValueError(f"ISO is not a regular file: {iso_path}")

    for boot_path in BOOT_ISO_PATHS:
        _check_iso_regular_file(xorriso, iso_path, boot_path, min_bytes=1)

    meta_text = _extract_iso_text(xorriso, iso_path, META_ISO_PATH, MAX_META_BYTES)
    verify_meta_data_text(meta_text, expected_hostname=expected_hostname)

    seed_text = _extract_iso_text(xorriso, iso_path, SEED_ISO_PATH, MAX_SEED_BYTES)
    verify_reinstall_seed_text(
        seed_text,
        expected_hostname=expected_hostname,
        expected_part_number=expected_part_number,
    )


def _read_installed_hostname() -> str:
    try:
        return Path("/etc/hostname").read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ValueError("cannot read /etc/hostname to determine expected kiosk identity") from exc


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="kids-image-verify", add_help=True)
    parser.add_argument("iso", help="Path to staged kids-kiosk ISO")
    parser.add_argument("--expected-hostname", default=None, help="Expected kiosk hostname (default: /etc/hostname)")
    parser.add_argument("--expected-part-number", type=int, default=3, help="Expected kids-image partition number")
    try:
        args = parser.parse_args(argv[1:])
        host = args.expected_hostname if args.expected_hostname is not None else _read_installed_hostname()
        verify_iso(
            Path(args.iso),
            expected_hostname=host,
            expected_part_number=args.expected_part_number,
        )
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        print(f"kids-image-verify: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
