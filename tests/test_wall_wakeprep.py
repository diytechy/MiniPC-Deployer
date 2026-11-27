"""Verify SR-017's per-boot USB wake policy against a fake kernel tree."""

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


def usb_device(root, device, vendor, product, wakeup="enabled"):
    """Create a fake USB device and return its wakeup control file."""
    path = root / "usb" / device
    (path / "power").mkdir(parents=True)
    (path / "idVendor").write_bytes(f"{vendor}\n".encode("ascii"))
    (path / "idProduct").write_bytes(f"{product}\n".encode("ascii"))
    control = path / "power" / "wakeup"
    control.write_bytes(f"{wakeup}\n".encode("ascii"))
    return control


def run_wakeprep(root):
    """Run the real boot script with all four paths confined to the fixture."""
    result = subprocess.run(
        [BASH, WAKEPREP.as_posix()], cwd=root,
        env={**os.environ, "WALL_WAKEPREP_USB_DIR": "usb",
             "WALL_WAKEPREP_RTC_WAKEALARM": "wakealarm",
             "WALL_WAKEPREP_ACPI_WAKEUP": "acpi-wakeup", "WALL_ENV_FILE": "wall.env"},
        capture_output=True, text=True, encoding="utf-8", timeout=10,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_wakeprep_uses_lf_and_explicitly_disables_elan_wakeup():
    script = WAKEPREP.read_bytes()
    assert b"\r" not in script
    assert b"touch_vendor=04f3\n" in script
    assert b"touch_product=222a\n" in script
    assert b"echo disabled" in script


@needs_bash
def test_wakeprep_passes_bash_syntax_check():
    result = subprocess.run([BASH, "-n", WAKEPREP.as_posix()], capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")


@needs_bash
def test_wakeprep_disables_elan_and_preserves_usb_mouse_and_hub_wake(tmp_path):
    (tmp_path / "wakealarm").touch()
    (tmp_path / "acpi-wakeup").write_bytes(b"XHC S3 *enabled\n")
    touch = usb_device(tmp_path, "1-6", "04f3", "222a")
    second_touch = usb_device(tmp_path, "2-6", "04F3", "222A")
    mouse = usb_device(tmp_path, "1-2", "1234", "0001", "disabled")
    hub = usb_device(tmp_path, "usb1", "1d6b", "0002", "disabled")

    for _ in range(2):  # Applying the boot policy again must keep both wake decisions.
        log = run_wakeprep(tmp_path)
        assert touch.read_bytes() == second_touch.read_bytes() == b"disabled\n"
        assert mouse.read_bytes() == hub.read_bytes() == b"enabled\n"
        assert log.splitlines().count("[wall-wakeprep] USB wakeup disabled on touchscreen 1-6 (04f3:222a)") == 1
        assert "USB device wakeup enabled on 2 device(s)" in log
        assert "RTC wakealarm present (wakealarm)" in log
        assert "ACPI wake source already enabled: XHC" in log
        assert (tmp_path / "acpi-wakeup").read_bytes() == b"XHC S3 *enabled\n"


@needs_bash
def test_wakeprep_honors_literal_wall_env_identity(tmp_path):
    (tmp_path / "wall.env").write_bytes(
        b'TOUCH_FILTER_VENDOR="ABCD" # alternate panel\r\n'
        b"TOUCH_FILTER_PRODUCT='ef01'"
    )
    touch = usb_device(tmp_path, "2-1", "abcd", "EF01")
    same_vendor = usb_device(tmp_path, "2-2", "abcd", "0001", "disabled")
    same_product = usb_device(tmp_path, "2-3", "0001", "ef01", "disabled")
    default_touch = usb_device(tmp_path, "1-6", "04f3", "222a", "disabled")

    run_wakeprep(tmp_path)
    assert touch.read_bytes() == b"disabled\n"
    assert same_vendor.read_bytes() == same_product.read_bytes() == default_touch.read_bytes() == b"enabled\n"


@needs_bash
def test_wakeprep_does_not_execute_wall_env_or_apply_invalid_ids(tmp_path):
    (tmp_path / "wall.env").write_bytes(
        b"touch config-executed\n"
        b"TOUCH_FILTER_VENDOR=$(touch value-executed; echo abcd)\n"
        b"TOUCH_FILTER_PRODUCT=222a#invalid\n"
    )
    touch = usb_device(tmp_path, "1-6", "04f3", "222a")

    run_wakeprep(tmp_path)
    assert not (tmp_path / "config-executed").exists()
    assert not (tmp_path / "value-executed").exists()
    assert touch.read_bytes() == b"disabled\n"


@needs_bash
def test_wakeprep_skips_non_writable_wakeup_and_continues(tmp_path):
    touch = usb_device(tmp_path, "1-1", "04f3", "222a")
    mouse = usb_device(tmp_path, "1-2", "1234", "0001", "disabled")
    touch.chmod(0o444)
    try:
        probe = subprocess.run([BASH, "-c", '[ ! -w "$1" ]', "bash", touch.as_posix()], timeout=10)
        if probe.returncode == 1:
            pytest.skip("bash sees the read-only file as writable under this account")
        assert probe.returncode == 0
        run_wakeprep(tmp_path)
        assert touch.read_bytes() == b"enabled\n"
        assert mouse.read_bytes() == b"enabled\n"
    finally:
        touch.chmod(0o644)
