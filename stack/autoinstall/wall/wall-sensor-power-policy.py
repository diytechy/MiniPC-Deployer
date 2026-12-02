#!/usr/bin/env python3
"""Derive whether a configured presence input that can wake a dark panel needs
an awake CPU.

Contract:
  Input:  wall-sensor-power-policy.py [--devpc-keys PATH] SENSOR_CONFIG
          SENSOR_CONFIG: the saved sensor config JSON path.
          --devpc-keys PATH: the office PC link's authorized_keys (default
          DEVPC_KEYS, the real one; tests point it elsewhere). The option may
          come before or after the config path.
  Output: exactly KEEP_AWAKE=true|false|unknown on stdout, exit 0.
          true:    a camera wake source in effect, Bluetooth presence, or the
                   office PC link configured (SR-192);
          false:   none of them;
          unknown: the sensor config is missing, unreadable or invalid (link
                   or not), or the command line is not one of the two forms.
  wall-sleep.sh reads true as "presence detection is configured" (Sleep B)
  and calls the one-argument form.
Implements: SR-020, LLR-1127, SR-192, LLR-1694
"""
from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

# The artifact firstboot writes only for a valid WALL_DEVPC_LINK_PUBKEY (SR-189),
# read rather than wall.env: it is exactly what makes the link usable.
DEVPC_KEYS = "/var/lib/wall-devpc/.ssh/authorized_keys"


def keep_awake(value: object, link_configured: bool = False) -> bool:
    """Return true when a configured software wake source needs the CPU.

    The settings tree (Panel_Kiosk_State.md) makes a child inert while its
    parent is off, so only a camera wake source IN EFFECT counts: camera on and
    consented, and motion or face-shaped presence. Face unlock is not a wake
    source (it does not wake a dark panel) and sits under presenceFace.

    link_configured: the office PC link is set up (devpc_link_configured). Its
    presence wakes a dark panel through the one presence state (SR-192), so it
    counts like a camera wake source. The config is validated first either way:
    an invalid config raises whatever the link says.
    Implements: LLR-1127, LLR-1694
    """
    if not isinstance(value, dict) or value.get("schemaVersion") != 2:
        raise ValueError("unsupported sensor config")
    booleans = ("cameraEnabled", "presenceFace", "presenceMotion", "faceLoginEnabled", "bluetoothEnabled")
    if any(type(value.get(key)) is not bool for key in booleans) or value.get("cameraConsentVersion") not in (0, 1):
        raise ValueError("invalid sensor config")
    camera = value["cameraEnabled"] and value["cameraConsentVersion"] == 1 and any(
        value[key] for key in ("presenceFace", "presenceMotion")
    )
    return camera or value["bluetoothEnabled"] or bool(link_configured)


def devpc_link_configured(path: str) -> bool:
    """Whether the office PC link is configured: `path` is a non-empty regular file.

    Anything else (absent, empty, a directory, unreadable) is not configured.
    Implements: LLR-1694
    """
    try:
        info = os.stat(path)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size > 0


def parse_args(argv: list) -> tuple | None:
    """(config_path, keys_path) from the command line, or None when it is not
    `[--devpc-keys PATH] CONFIG` in either order.
    Implements: LLR-1694
    """
    keys, positional, rest = DEVPC_KEYS, [], list(argv[1:])
    while rest:
        word = rest.pop(0)
        if word == "--devpc-keys":
            if not rest:
                return None
            keys = rest.pop(0)
        else:
            positional.append(word)
    return (positional[0], keys) if len(positional) == 1 else None


def main(argv: list[str]) -> int:
    parsed = parse_args(argv)
    if parsed is None:
        print("KEEP_AWAKE=unknown")
        return 0
    config, keys = parsed
    try:
        value = json.loads(Path(config).read_text(encoding="utf-8"))
        answer = "true" if keep_awake(value, devpc_link_configured(keys)) else "false"
    except (OSError, UnicodeError, ValueError, TypeError, json.JSONDecodeError):
        answer = "unknown"
    print("KEEP_AWAKE=" + answer)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
