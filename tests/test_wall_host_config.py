"""SR-017: renderer secrets originate only in the panel's private host file."""
import importlib.util
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "stack/autoinstall/wall/render-wall-host-config.py"
SPEC = importlib.util.spec_from_file_location("render_wall_host_config", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def test_sr017_renderer_secrets_merge_without_replacing_access_registration(tmp_path):
    current = tmp_path / "host.json"
    current.write_text('{"enabled":true,"deviceId":"panel","deviceCredential":"fixture","rendererConfig":{"FEED_TOKEN":"old"}}', encoding="utf-8")
    current.chmod(stat.S_IRUSR | stat.S_IWUSR)
    result = MODULE.render(current, {
        "WALL_SHELL_FEED_TOKEN": "new-token",
        "WALL_SHELL_HEARTBEAT_URL": "https://status.invalid/push/fixture",
        "WALL_SHELL_SUBSONIC_USER": "listener",
        "WALL_SHELL_SUBSONIC_PASSWORD": "music-secret",
    })
    assert result["deviceCredential"] == "fixture"
    assert result["rendererConfig"] == {
        "FEED_TOKEN": "new-token",
        "HEARTBEAT_URL": "https://status.invalid/push/fixture",
        "SUBSONIC": {"user": "listener", "password": "music-secret"},
    }


def test_sr017_empty_wall_values_revoke_old_renderer_secrets(tmp_path):
    current = tmp_path / "host.json"
    current.write_text('{"enabled":false,"rendererConfig":{"FEED_TOKEN":"old"}}', encoding="utf-8")
    current.chmod(stat.S_IRUSR | stat.S_IWUSR)
    assert MODULE.render(current, {})["rendererConfig"] == {
        "FEED_TOKEN": "", "HEARTBEAT_URL": "", "SUBSONIC": {"user": "", "password": ""},
    }


def test_sr017_oversized_wall_secret_is_refused_without_echoing_it(tmp_path):
    try:
        MODULE.render(tmp_path / "host.json", {"WALL_SHELL_FEED_TOKEN": "x" * 4097})
    except ValueError as error:
        assert "x" * 64 not in str(error)
    else:
        raise AssertionError("oversized renderer secret was accepted")


def test_sr017_firstboot_passes_only_private_config_path_to_kiosk_env():
    firstboot = (SCRIPT.parent / "wall-firstboot.sh").read_text(encoding="utf-8")
    assert 'echo "WALL_HOST_CONFIG=$WALL_HOST_CONFIG"' in firstboot
    for key in ("WALL_SHELL_FEED_TOKEN", "WALL_SHELL_HEARTBEAT_URL", "WALL_SHELL_SUBSONIC_USER", "WALL_SHELL_SUBSONIC_PASSWORD"):
        assert f'echo "{key}=' not in firstboot
    installer = (SCRIPT.parent / "install-wall-capabilities.sh").read_text(encoding="utf-8")
    assert "incoming.pop('rendererConfig', None)" in installer


# ── Group C3: local authentication mode (Owner ruling 2026-09-13) ───────────
# The renderer half above is unchanged. What follows is the ACCESS half, which
# this script did not own before: two fields, no credential, and a reversal.


def test_local_mode_writes_only_access_mode_and_enabled_no_credential(tmp_path):
    current = tmp_path / "host.json"
    current.write_text('{"enabled":false}', encoding="utf-8")
    current.chmod(stat.S_IRUSR | stat.S_IWUSR)
    result = MODULE.render(current, {"WALL_ACCESS_MODE": "local"})
    assert result["accessMode"] == "local"
    assert result["enabled"] is True
    # A local panel has NO device credential and NO gateway. If either ever
    # appears here it came from somewhere this script must not invent.
    assert "deviceCredential" not in result
    assert "gatewayUrl" not in result


def test_local_mode_preserves_a_previous_registration_without_using_it(tmp_path):
    current = tmp_path / "host.json"
    current.write_text('{"enabled":true,"accessMode":"read-protected","gatewayUrl":"https://wall.invalid",'
                       '"deviceId":"panel","deviceCredential":"fixture"}', encoding="utf-8")
    current.chmod(stat.S_IRUSR | stat.S_IWUSR)
    result = MODULE.render(current, {"WALL_ACCESS_MODE": "local"})
    assert result["accessMode"] == "local"
    assert result["deviceCredential"] == "fixture", "reversal stays a one-knob edit"
    assert result["gatewayUrl"] == "https://wall.invalid"


def test_reversal_restores_gateway_mode_only_when_a_registration_is_still_there(tmp_path):
    registered = tmp_path / "registered.json"
    registered.write_text('{"enabled":true,"accessMode":"local","gatewayUrl":"https://wall.invalid",'
                          '"deviceId":"panel","deviceCredential":"fixture"}', encoding="utf-8")
    registered.chmod(stat.S_IRUSR | stat.S_IWUSR)
    back = MODULE.render(registered, {"WALL_ACCESS_MODE": "gateway"})
    assert "accessMode" not in back
    assert back["enabled"] is True

    bare = tmp_path / "bare.json"
    bare.write_text('{"enabled":true,"accessMode":"local"}', encoding="utf-8")
    bare.chmod(stat.S_IRUSR | stat.S_IWUSR)
    reverted = MODULE.render(bare, {"WALL_ACCESS_MODE": "gateway"})
    assert "accessMode" not in reverted
    assert reverted["enabled"] is False, "no registration behind it: back to the open/unprovisioned posture"


def test_absent_knob_leaves_todays_access_half_untouched(tmp_path):
    current = tmp_path / "host.json"
    current.write_text('{"enabled":true,"accessMode":"read-protected","gatewayUrl":"https://wall.invalid",'
                       '"deviceId":"panel","deviceCredential":"fixture"}', encoding="utf-8")
    current.chmod(stat.S_IRUSR | stat.S_IWUSR)
    result = MODULE.render(current, {})
    assert result["accessMode"] == "read-protected"
    assert result["enabled"] is True


def test_absent_knob_preserves_local_authority_with_dormant_gateway(tmp_path):
    current = tmp_path / "host.json"
    current.write_text('{"enabled":true,"accessMode":"local","gatewayUrl":"https://wall.invalid",'
                       '"deviceId":"panel","deviceCredential":"fixture"}', encoding="utf-8")
    current.chmod(stat.S_IRUSR | stat.S_IWUSR)
    result = MODULE.render(current, {})
    assert result["accessMode"] == "local" and result["enabled"] is True


def test_local_ssot_preserves_local_authority_during_legacy_gateway_request(tmp_path):
    current = tmp_path / "host.json"
    state = tmp_path / "local.json"
    current.write_text('{"enabled":true,"accessMode":"local","gatewayUrl":"https://wall.invalid",'
                       '"deviceId":"panel","deviceCredential":"fixture"}', encoding="utf-8")
    current.chmod(stat.S_IRUSR | stat.S_IWUSR)
    state.write_text('{"schemaVersion":1,"revision":3,"localAccessEnabled":true}', encoding="utf-8")
    result = MODULE.render(current, {"WALL_ACCESS_MODE": "gateway"}, state)
    assert result["accessMode"] == "local" and result["localAccessEnabled"] is True


def test_disabled_local_ssot_overrides_stale_legacy_local_request(tmp_path):
    current = tmp_path / "host.json"
    state = tmp_path / "local.json"
    current.write_text('{"enabled":false}', encoding="utf-8")
    current.chmod(stat.S_IRUSR | stat.S_IWUSR)
    state.write_text('{"schemaVersion":1,"revision":4,"localAccessEnabled":false}', encoding="utf-8")
    result = MODULE.render(current, {"WALL_ACCESS_MODE": "local"}, state)
    assert result["enabled"] is False and result["localAccessEnabled"] is False
    assert "accessMode" not in result


def test_committed_local_ssot_repairs_dormant_gateway_host(tmp_path):
    current = tmp_path / "host.json"
    state = tmp_path / "local.json"
    current.write_text('{"enabled":false,"gatewayUrl":"https://wall.invalid",'
                       '"deviceId":"panel","deviceCredential":"fixture"}', encoding="utf-8")
    current.chmod(stat.S_IRUSR | stat.S_IWUSR)
    state.write_text('{"schemaVersion":1,"revision":1,"localAccessEnabled":true}', encoding="utf-8")
    result = MODULE.render(current, {}, state)
    assert result["enabled"] is True and result["accessMode"] == "local"
    assert result["deviceCredential"] == "fixture"


def test_local_ssot_does_not_downgrade_enabled_incomplete_gateway(tmp_path):
    current = tmp_path / "host.json"
    state = tmp_path / "local.json"
    current.write_text('{"enabled":true,"accessMode":"read-protected",'
                       '"gatewayUrl":"https://wall.invalid","deviceId":"panel"}', encoding="utf-8")
    current.chmod(stat.S_IRUSR | stat.S_IWUSR)
    state.write_text('{"schemaVersion":1,"revision":1,"localAccessEnabled":true}', encoding="utf-8")
    result = MODULE.render(current, {}, state)
    assert result["accessMode"] == "read-protected" and result["enabled"] is True


def test_an_unknown_access_mode_is_refused_rather_than_guessed(tmp_path):
    try:
        MODULE.render(tmp_path / "host.json", {"WALL_ACCESS_MODE": "localish"})
    except ValueError as error:
        assert "WALL_ACCESS_MODE" in str(error)
    else:
        raise AssertionError("an unknown access mode was accepted")


def test_wall_env_documents_the_knob_and_firstboot_reports_the_mode():
    env = (SCRIPT.parent / "wall.env.example").read_text(encoding="utf-8")
    assert "WALL_ACCESS_MODE=gateway" in env
    assert "WALL_CAMERA_ENABLED=false" in env, "missing legacy flag must not block sensor installation"
    firstboot = (SCRIPT.parent / "wall-firstboot.sh").read_text(encoding="utf-8")
    assert "WALL_ACCESS_MODE" in firstboot
    # The PIN is never handled by firstboot, so it can never be echoed by it.
    assert "WALL_ACCESS_PIN" not in firstboot and "WALL_PANEL_PIN" not in firstboot


def test_reversal_needs_the_whole_registration_not_two_thirds_of_it(tmp_path):
    # Terra round 1: a gatewayUrl and a credential with no deviceId is a config
    # the panel's readConfig REFUSES, so enabling it would produce a panel that
    # is locked and unavailable while firstboot reports access as enabled.
    partial = tmp_path / "partial.json"
    partial.write_text('{"enabled":true,"accessMode":"local","gatewayUrl":"https://wall.invalid",'
                       '"deviceCredential":"fixture"}', encoding="utf-8")
    partial.chmod(stat.S_IRUSR | stat.S_IWUSR)
    result = MODULE.render(partial, {"WALL_ACCESS_MODE": "gateway"})
    assert "accessMode" not in result
    assert result["enabled"] is False


def test_firstboot_creates_the_panel_owned_local_state_directory():
    # /var/lib is root-owned 0755 and the kiosk runs as `panel`, so the panel
    # cannot create this directory itself; without it local mode fails closed
    # on every boot and the panel sits masked and unavailable.
    firstboot = (SCRIPT.parent / "wall-firstboot.sh").read_text(encoding="utf-8")
    assert "install -d -o panel -g panel -m 0700 /var/lib/wall-panel" in firstboot


# ── FOLLOWUPS B8 item 2: the touch-filter adaptive trial survives a boot ────
# kiosk.env is regenerated from a whitelist on every firstboot, so a hand-added
# line is dropped. These run the real kiosk.env block through bash, which is the
# only check that would notice the emitted line going missing or going
# unconditional.
_KIOSK_BLOCK_CASES = [
    ("1", True),
    (None, False),
    ("0", False),
    ("true", False),
    ("yes", False),
]


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required to render kiosk.env")
@pytest.mark.parametrize("value,expected", _KIOSK_BLOCK_CASES)
def test_touch_trial_reaches_kiosk_env_only_when_wall_env_is_exactly_one(tmp_path, value, expected):
    lines = (SCRIPT.parent / "wall-firstboot.sh").read_text(encoding="utf-8").split("\n")
    start = lines.index("KIOSK_ENV=/etc/wall-panel/kiosk.env") + 1
    assert lines[start] == "{"
    end = lines.index('} > "$KIOSK_ENV"', start)
    block = "\n".join(lines[start:end + 1]).replace('"$KIOSK_ENV"', '"kiosk.env"')
    env = dict(os.environ)
    env.pop("PANEL_TOUCH_ADAPTIVE_TRIAL", None)
    if value is not None:
        env["PANEL_TOUCH_ADAPTIVE_TRIAL"] = value
    done = subprocess.run(["bash", "-c", "WALL_HOST_CONFIG=/x\n" + block + "\n"],
                          capture_output=True, text=True, cwd=str(tmp_path), env=env)
    assert done.returncode == 0, done.stderr
    rendered = (tmp_path / "kiosk.env").read_text(encoding="utf-8").split("\n")
    assert ("PANEL_TOUCH_ADAPTIVE_TRIAL=1" in rendered) is expected
    assert not any(line.startswith("PANEL_TOUCH_ADAPTIVE_TRIAL=") and line != "PANEL_TOUCH_ADAPTIVE_TRIAL=1"
                   for line in rendered)


def test_touch_trial_is_commented_out_in_the_example_so_it_is_off_by_default():
    env_lines = (SCRIPT.parent / "wall.env.example").read_text(encoding="utf-8").split("\n")
    assert "# PANEL_TOUCH_ADAPTIVE_TRIAL=1" in env_lines
    assert not any(line.startswith("PANEL_TOUCH_ADAPTIVE_TRIAL=") for line in env_lines)


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required to render kiosk.env")
@pytest.mark.parametrize("source,host,wanted_source,wanted_host,fails", [
    (None, None, "broker", "", False),
    ("broker", "camera.example.test", "broker", "camera.example.test", False),
    ("hub", "Camera.xn--example.3test", "hub", "Camera.xn--example.3test", False),
    ("Hub", "camera.example.test", "broker", "camera.example.test", True),
    ("", None, "broker", "", True),
    ("hub", "", "broker", "", True),
    ("hub", "https://camera.example.test", "broker", "", True),
    ("hub", "camera.example.test:443", "broker", "", True),
    ("hub", "camera.example.test/path", "broker", "", True),
    ("hub", "operator@camera.example.test", "broker", "", True),
    ("hub", "camera..example.test", "broker", "", True),
    ("hub", "-camera.example.test", "broker", "", True),
    ("hub", "camera.example.test.", "broker", "", True),
    ("hub", "127.0.0.1", "broker", "", True),
    ("hub", "0x7f000001", "broker", "", True),
    ("hub", "a" * 64 + ".test", "broker", "", True),
    ("hub", ".".join(["a" * 63] * 4), "broker", "", True),
    ("broker", "camera.test\nINJECTED=1", "broker", "", True),
])
def test_tc2300_door_view_settings_are_validated_and_rendered(
        tmp_path, source, host, wanted_source, wanted_host, fails):
    text = (SCRIPT.parent / "wall-firstboot.sh").read_text(encoding="utf-8")
    knobs = text.split("# BEGIN door-video-knobs\n", 1)[1].split("# END door-video-knobs", 1)[0]
    start = text.index("KIOSK_ENV=/etc/wall-panel/kiosk.env")
    end = text.index('chmod 0644 "$KIOSK_ENV"', start) + len('chmod 0644 "$KIOSK_ENV"')
    block = text[start:end].replace("/etc/wall-panel/kiosk.env", "kiosk.env")
    env = dict(os.environ)
    for key, value in (("WALL_DOOR_VIEW_SOURCE", source), ("WALL_DOOR_VIEW_HOST", host)):
        env.pop(key, None)
        if value is not None:
            env[key] = value
    script = ('set -eo pipefail\nfail_step() { echo "FAIL: $*" >&2; }\n'
              'ENV_FILE=/example/wall.env\n' + knobs + block)
    done = subprocess.run(["bash", "-c", script], capture_output=True, encoding="utf-8",
                          cwd=tmp_path, env=env, timeout=30)
    assert done.returncode == 0, done.stderr
    assert ("FAIL:" in done.stderr) == fails
    kiosk = tmp_path / "kiosk.env"
    lines = kiosk.read_text(encoding="utf-8").splitlines()
    assert [line for line in lines if line.startswith("WALL_DOOR_VIEW_")] == [
        "WALL_DOOR_VIEW_SOURCE=" + wanted_source, "WALL_DOOR_VIEW_HOST=" + wanted_host]
    assert "INJECTED=1" not in lines
    if os.name != "nt":
        assert stat.S_IMODE(kiosk.stat().st_mode) == 0o644


def test_tc2301_public_template_ships_on_the_broker_with_no_host():
    text = (SCRIPT.parent / "wall.env.example").read_text(encoding="utf-8")
    assert [line for line in text.splitlines() if line.startswith("WALL_DOOR_VIEW_")] == [
        "WALL_DOOR_VIEW_SOURCE=broker", "WALL_DOOR_VIEW_HOST="]
