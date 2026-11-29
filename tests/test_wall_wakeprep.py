"""Verify SR-017's per-boot USB wake policy against a fake kernel tree.

The policy (the Owner, 2026-11-28, "Power button only is okay"): every USB
device's wakeup is OFF, root hubs included, because the USB2 root hub's wake
ended every night suspend within seconds (measured 2026-11-24..28). The RTC
alarm and the power button are the only wakes.
"""

import os
from pathlib import Path
import shutil
import subprocess

import pytest


WAKEPREP = Path(__file__).resolve().parents[1] / "stack/autoinstall/wall/wall-wakeprep.sh"
GIT_BASH = Path("C:/Program Files/Git/bin/bash.exe")
BASH = (str(GIT_BASH) if os.name == "nt" and GIT_BASH.is_file() else shutil.which("bash"))
needs_bash = pytest.mark.skipif(BASH is None, reason="needs bash")
pytestmark = pytest.mark.smoke


def usb_device(root, device, wakeup="enabled"):
    """Create a fake USB device and return its wakeup control file.

    `wakeup=""` is a device that cannot wake: the kernel shows an empty flag.
    """
    path = root / "usb" / device
    (path / "power").mkdir(parents=True)
    control = path / "power" / "wakeup"
    control.write_bytes(f"{wakeup}\n".encode("ascii"))
    return control


def run_wakeprep(root):
    """Run the real boot script with both paths confined to the fixture."""
    result = subprocess.run(
        [BASH, WAKEPREP.as_posix()], cwd=root,
        env={**os.environ, "WALL_WAKEPREP_USB_DIR": "usb",
             "WALL_WAKEPREP_RTC_WAKEALARM": "wakealarm"},
        capture_output=True, text=True, encoding="utf-8", timeout=10,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_wakeprep_uses_lf_and_never_enables_a_wake_source():
    script = WAKEPREP.read_bytes()
    assert b"\r" not in script
    assert b"echo disabled" in script
    assert b"echo enabled" not in script
    # The ACPI table is a toggle; this policy has no reason to touch it.
    code = [line for line in script.splitlines() if not line.lstrip().startswith(b"#")]
    assert not any(b"/proc/acpi" in line for line in code)


@needs_bash
def test_wakeprep_passes_bash_syntax_check():
    result = subprocess.run([BASH, "-n", WAKEPREP.as_posix()], capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")


@needs_bash
def test_wakeprep_turns_off_every_usb_wake_root_hubs_included(tmp_path):
    (tmp_path / "wakealarm").touch()
    # The live panel's tree on 2026-11-28: two root hubs, a hub, Bluetooth, the
    # card reader and the touchscreen (already off), plus two devices behind the
    # hub that cannot wake at all.
    armed = [usb_device(tmp_path, name) for name in ("usb1", "usb2", "1-2", "1-5", "1-8")]
    touch = usb_device(tmp_path, "1-6", "disabled")
    cannot_wake = [usb_device(tmp_path, name, "") for name in ("1-2.2", "1-2.3")]

    for run in range(2):  # Applying the boot policy again must change nothing.
        log = run_wakeprep(tmp_path)
        assert all(w.read_bytes() == b"disabled\n" for w in armed)
        assert touch.read_bytes() == b"disabled\n"
        assert all(w.read_bytes() == b"\n" for w in cannot_wake)
        expected = ("turned off on 5 device(s), already off on 1" if run == 0
                    else "turned off on 0 device(s), already off on 6")
        assert f"USB wakeup off: {expected}" in log
        assert "WARNING" not in log
        assert "RTC wakealarm present (wakealarm)" in log
        assert "early wake: the power button only" in log


@needs_bash
def test_wakeprep_warns_when_there_is_no_rtc_alarm(tmp_path):
    hub = usb_device(tmp_path, "usb1")
    log = run_wakeprep(tmp_path)
    assert "WARNING: no writable wakealarm" in log
    assert "NO" in log and "timed wake" in log
    # The early-wake claim comes only from the USB scan, after it (Sol review round 2):
    # the RTC warning itself says nothing about the power button (round 3).
    assert log.index("timed wake") < log.index("early wake: the power button only")
    rtc_warning = [line for line in log.splitlines() if "WARNING" in line]
    assert rtc_warning and not any("power button" in line for line in rtc_warning)
    assert hub.read_bytes() == b"disabled\n"


@needs_bash
def test_wakeprep_claims_nothing_when_it_finds_no_usb_flag(tmp_path):
    (tmp_path / "wakealarm").touch()
    (tmp_path / "usb").mkdir()
    log = run_wakeprep(tmp_path)
    assert "WARNING: no USB wakeup flag found under usb" in log
    assert "early wake: the power button only" not in log


@needs_bash
def test_wakeprep_reports_a_flag_it_cannot_change_and_continues(tmp_path):
    stuck = usb_device(tmp_path, "1-1")
    other = usb_device(tmp_path, "1-2")
    stuck.chmod(0o444)
    try:
        probe = subprocess.run([BASH, "-c", '[ ! -w "$1" ]', "bash", stuck.as_posix()], timeout=10)
        if probe.returncode == 1:
            pytest.skip("bash sees the read-only file as writable under this account")
        assert probe.returncode == 0
        log = run_wakeprep(tmp_path)
        assert stuck.read_bytes() == b"enabled\n"
        assert other.read_bytes() == b"disabled\n"
        assert "WARNING: could not turn off USB wakeup on 1-1 (it reads 'enabled')" in log
        assert "turned off on 1 device(s), already off on 0" in log
        # The policy is not claimed when a flag stayed armed (Sol review, 2026-11-29).
        assert "early wake: the power button only" not in log
        assert "WARNING: 1 USB wakeup flag(s) could not be read or turned off" in log
    finally:
        stuck.chmod(0o644)
