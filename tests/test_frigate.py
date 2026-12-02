"""Bounded Frigate NVR trial storage, quota, renderer, redaction, override, and bake contract."""
import base64
import contextlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
STACK = ROOT / "stack"
FRIGATE = STACK / "frigate"
MEDIA = STACK / "media-arr"
MIB = 1024 * 1024
GIT_BASH = Path("C:/Program Files/Git/bin/bash.exe")


@pytest.fixture
def frigate():
    spec = importlib.util.spec_from_file_location("homehub_frigate", FRIGATE / "homehub_frigate.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def media():
    spec = importlib.util.spec_from_file_location("homehub_media_arr", MEDIA / "homehub_media_arr.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def bash():
    exe = str(GIT_BASH) if os.name == "nt" and GIT_BASH.is_file() else shutil.which("bash")
    if not exe or not Path(exe).is_file():
        pytest.skip("requires Bash")
    return exe


def test_compose_and_env_contract():
    compose = yaml.safe_load((STACK / "docker-compose.yml").read_text(encoding="utf-8"))
    env = dict(line.split("=", 1) for line in (STACK / ".env.example").read_text(encoding="utf-8").splitlines()
               if line and line[0].isupper() and "=" in line)
    svc = compose["services"]["frigate"]
    assert svc["image"] == "ghcr.io/blakeblackshear/frigate:${FRIGATE_IMAGE_TAG}"
    assert env["FRIGATE_IMAGE_TAG"] == "0.18.3"
    assert env["FRIGATE_ENABLED"] == "false"
    assert env["FRIGATE_PORT"] == "5000"
    assert env["FRIGATE_MEDIA_DIR"] == "/srv/media/Frigate"
    assert env["FRIGATE_CAP_MIB"] == "102400"
    assert env["FRIGATE_CAMERAS"] == "door"
    assert env["FRIGATE_RETAIN_DAYS"] == "3"
    assert env["FRIGATE_EVENTS_RETAIN_DAYS"] == "14"
    assert "frigate" not in env["COMPOSE_PROFILES"].split(",")
    assert svc["container_name"] == "frigate"
    assert svc["profiles"] == ["frigate"]
    assert svc["networks"] == ["admin"]
    assert svc["ports"] == ["127.0.0.1:${FRIGATE_PORT}:5000"]
    assert svc["environment"] == {
        "TZ": "${TIMEZONE}",
        "CONFIG_FILE": "/run/homehub-frigate/config.yml",
        "LIBVA_DRIVER_NAME": "iHD",
    }
    assert svc["volumes"] == [
        "frigate_config:/config",
        {"type": "bind", "source": "/run/homehub-frigate", "target": "/run/homehub-frigate",
         "bind": {"create_host_path": False}},
        {"type": "bind", "source": "${FRIGATE_MEDIA_DIR:-/srv/media/Frigate}", "target": "/media/frigate",
         "bind": {"create_host_path": False}},
        {"type": "tmpfs", "target": "/tmp/cache", "tmpfs": {"size": 268435456}},
    ]
    assert "frigate_config" in compose["volumes"]
    assert "devices" not in svc
    assert svc["shm_size"] == "128m"
    assert svc["cap_drop"] == ["ALL"]
    assert "SYS_RESOURCE" not in svc["cap_add"]
    assert set(svc["cap_add"]) == {"CHOWN", "SETUID", "SETGID", "DAC_OVERRIDE", "FOWNER", "KILL"}
    assert svc["security_opt"] == ["no-new-privileges:true"]
    assert (svc["cpus"], svc["mem_limit"], svc["memswap_limit"], svc["pids_limit"], svc["restart"]) == (
        "1.5", "1536m", "1536m", 256, "no"
    )
    assert svc["logging"] == {"driver": "none"}
    # Excluded from backup and restore during the trial.
    assert "frigate_config" not in (STACK / "backup" / "backup.env.example").read_text(encoding="utf-8")
    assert "frigate_config" not in (STACK / "provision" / "restore-volumes.sh").read_text(encoding="utf-8")


@pytest.mark.parametrize("root", ["/tmp/Frigate", "/srv/media", "/srv/media/../Frigate", "/srv/media/Clips",
                                  "/srv/media/Training", "/srv/media/MediaArr", "/srv/media/lost+found",
                                  "/srv/media/a/b", "/"])
def test_unsafe_frigate_root_is_refused(frigate, root):
    with pytest.raises(frigate.scratch.Refused, match="FRIGATE_MEDIA_DIR"):
        frigate.frigate_root({"FRIGATE_MEDIA_DIR": root})


def test_frigate_root_normalizes_trailing_slash(frigate):
    assert frigate.frigate_root({"FRIGATE_MEDIA_DIR": "/srv/media/Frigate/"}) == "/srv/media/Frigate"


@pytest.mark.parametrize("bad_cap", ["0", "-1", "abc", "00"])
def test_frigate_cap_must_be_positive(frigate, bad_cap):
    with pytest.raises(frigate.scratch.Refused, match="FRIGATE_CAP_MIB"):
        frigate.parse_cap_mib({"FRIGATE_CAP_MIB": bad_cap})


@pytest.fixture
def drive(frigate, monkeypatch):
    state = SimpleNamespace(
        projects={0: (0, False), 1: (0, False)},
        children={(0, "Frigate"): 1},
        limits={7105: 0, 7106: 0, 7107: 0, 7108: 0},
        used={7105: 80 * MIB, 7106: 0, 7107: 0, 7108: 0},
        limit_writes=[],
        permissions=[],
    )

    @contextlib.contextmanager
    def mounted():
        yield 0, "/dev/fake-media"

    @contextlib.contextmanager
    def directory(parent_fd, name, create=False):
        key = (parent_fd, name)
        if key not in state.children:
            if not create:
                raise FileNotFoundError(name)
            child = len(state.projects) + 1
            state.children[key] = child
            state.projects[child] = state.projects[parent_fd]
        yield state.children[key]

    def set_quota(device, project, limit):
        state.limit_writes.append((device, project, limit))
        state.limits[project] = limit * MIB

    monkeypatch.setattr(frigate, "mounted_drive", mounted)
    monkeypatch.setattr(frigate, "open_directory", directory)
    monkeypatch.setattr(frigate, "set_private_permissions", state.permissions.append)
    monkeypatch.setattr(frigate, "verify_private_permissions", lambda *_: None)
    monkeypatch.setattr(frigate, "directory_has_entries",
                        lambda fd: any(parent == fd for parent, _ in state.children))
    monkeypatch.setattr(frigate, "get_project", state.projects.__getitem__)
    monkeypatch.setattr(frigate, "set_project", lambda fd: state.projects.update({fd: (7108, True)}))
    monkeypatch.setattr(frigate.scratch, "get_project_quota", lambda _, project: (state.used[project], state.limits[project]))
    monkeypatch.setattr(frigate.scratch, "set_project_quota", set_quota)
    monkeypatch.setattr(frigate.os, "fstatvfs", lambda _: SimpleNamespace(
        f_blocks=1010, f_bfree=850, f_bavail=840, f_frsize=MIB), raising=False)
    return state


def test_ensure_guard_status_and_mutual_quota_reservations(frigate, drive, tmp_path, capsys):
    env = tmp_path / ".env"
    env.write_text("FRIGATE_ENABLED=true\nFRIGATE_CAP_MIB=200\nCLIPS_CAP_MIB=102\nCLIPS_QUOTA_HIGH_PCT=90\n",
                   encoding="utf-8")
    assert frigate.main(["--env-file", str(env), "enabled"]) == 0
    assert frigate.main(["--env-file", str(env), "guard"]) != 0
    assert frigate.main(["--env-file", str(env), "ensure"]) == 0
    assert drive.limit_writes == [("/dev/fake-media", 7108, 200)]
    assert drive.projects[1] == (7108, True)
    assert drive.permissions == [1]
    capsys.readouterr()
    assert frigate.main(["--env-file", str(env), "status"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "ready": True, "root": "/srv/media/Frigate", "project": 7108, "quota_mib": 200, "used_mib": 0,
    }


def test_stale_disabled_media_arr_limit_does_not_starve_frigate(frigate, drive):
    # Stale 7107 limit of 750 MiB while MEDIA_ARR_ENABLED=false should be ignored by Frigate.
    drive.limits[7107] = 750 * MIB
    result = frigate.ensure({"FRIGATE_CAP_MIB": "200", "CLIPS_CAP_MIB": "102", "MEDIA_ARR_ENABLED": "false"})
    assert result["quota_mib"] == 200


def test_active_media_arr_and_frigate_mutual_budget(frigate, media, drive, monkeypatch):
    # Mirror drive mocks onto media_arr so both share the exact same drive state.
    monkeypatch.setattr(media, "mounted_drive", frigate.mounted_drive)
    monkeypatch.setattr(media, "open_directory", frigate.open_directory)
    monkeypatch.setattr(media, "set_permissions", lambda *_: None)
    monkeypatch.setattr(media, "directory_has_entries", frigate.directory_has_entries)
    monkeypatch.setattr(media, "get_project", frigate.get_project)
    monkeypatch.setattr(media, "set_project", lambda fd: drive.projects.update({fd: (7107, True)}))
    monkeypatch.setattr(media.os, "fstatvfs", frigate.os.fstatvfs, raising=False)
    knobs = {
        "CLIPS_CAP_MIB": "102",
        "CLIPS_QUOTA_HIGH_PCT": "90",
        "MEDIA_ARR_ENABLED": "true",
        "MEDIA_ARR_CAP_MIB": "0",
        "FRIGATE_ENABLED": "true",
        "FRIGATE_CAP_MIB": "200",
    }
    # Step 1: MediaArr ensure runs FIRST and leaves 200 MiB for Frigate (780 - 200 = 580).
    m_res = media.ensure(knobs)
    assert m_res["quota_mib"] == 580
    # Step 2: Frigate ensure runs SECOND and gets its full 200 MiB without deadlock.
    f_res = frigate.ensure(knobs)
    assert f_res["quota_mib"] == 200


def test_occupied_project_7108_preflight_refused(frigate, drive):
    drive.limits[7108] = 100 * MIB
    with pytest.raises(frigate.scratch.Refused, match="7108"):
        frigate.ensure({"FRIGATE_CAP_MIB": "200", "CLIPS_CAP_MIB": "102"})


def test_private_permissions_root_0750_and_acl_strip(frigate, monkeypatch):
    calls = []
    monkeypatch.setattr(frigate.os, "getxattr", lambda p, a: b"acl", raising=False)
    monkeypatch.setattr(frigate.os, "removexattr", lambda p, a: calls.append(("removexattr", p, a)), raising=False)
    monkeypatch.setattr(frigate.os, "fstat", lambda _: SimpleNamespace(st_uid=1000, st_gid=3000, st_mode=0o2775))
    monkeypatch.setattr(frigate.os, "fchown", lambda *a: calls.append(("fchown", *a)), raising=False)
    monkeypatch.setattr(frigate.os, "fchmod", lambda *a: calls.append(("fchmod", *a)), raising=False)
    frigate.set_private_permissions(12)
    assert calls == [
        ("removexattr", "/proc/self/fd/12/.", "system.posix_acl_default"),
        ("removexattr", "/proc/self/fd/12/.", "system.posix_acl_access"),
        ("fchown", 12, 0, 0),
        ("fchmod", 12, 0o750),
    ]
    # Guard's verify_private_permissions rejects drifted mode/owner or lingering ACL.
    with pytest.raises(frigate.scratch.Refused, match="root:root 0750"):
        frigate.verify_private_permissions(12)
    monkeypatch.setattr(frigate.os, "fstat", lambda _: SimpleNamespace(st_uid=0, st_gid=0, st_mode=0o750))
    with pytest.raises(frigate.scratch.Refused, match="system.posix_acl_default"):
        frigate.verify_private_permissions(12)
    monkeypatch.setattr(frigate.os, "getxattr", lambda *_: (_ for _ in ()).throw(OSError("ENODATA")), raising=False)
    frigate.verify_private_permissions(12)


def _relay_env(extra=""):
    return (
        "LAN_IP=192.0.2.10\n"
        "FRIGATE_ENABLED=true\n"
        "FRIGATE_CAMERAS=door\n"
        "DOOR_RELAY_ENABLED=true\n"
        "DOOR_RELAY_RTSP_PORT=8554\n"
        "DOOR_RELAY_STREAM=door\n"
        "DOOR_RELAY_UPSTREAM_HOST=198.51.100.20\n"
        "DOOR_RELAY_UPSTREAM_USERNAME=admin\n"
        "DOOR_RELAY_UPSTREAM_PASSWORD=door$ecret!\n"
        "CAMERA_LIVINGROOM_RELAY_ENABLED=true\n"
        "CAMERA_LIVINGROOM_RELAY_RTSP_PORT=8564\n"
        "CAMERA_LIVINGROOM_RELAY_STREAM=livingroom\n"
        "CAMERA_LIVINGROOM_RELAY_UPSTREAM_HOST=198.51.100.21\n"
        "CAMERA_LIVINGROOM_RELAY_UPSTREAM_USERNAME=lruser\n"
        "CAMERA_LIVINGROOM_RELAY_UPSTREAM_PASSWORD=lr#pass\n"
        "CAMERA_LIVINGROOM_RELAY_MAIN_PATH=/h264/ch1/main/av_stream\n"
        "CAMERA_CORNER_RELAY_ENABLED=true\n"
        "CAMERA_CORNER_RELAY_RTSP_PORT=8574\n"
        "CAMERA_CORNER_RELAY_STREAM=corner\n"
        "CAMERA_CORNER_RELAY_UPSTREAM_HOST=198.51.100.22\n"
        "CAMERA_CORNER_RELAY_UPSTREAM_USERNAME=admin\n"
        "CAMERA_CORNER_RELAY_UPSTREAM_PASSWORD=cornerpass\n"
        + extra
    )


def test_render_phase1_and_phase2_and_vaapi_toggle(frigate, tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(_relay_env(), encoding="utf-8")
    run_dir = tmp_path / "run"

    # Without a char device render node, hwaccel_args is omitted.
    monkeypatch.setattr(frigate, "is_char_device", lambda _: False)
    assert frigate.main(["--env-file", str(env_file), "--runtime-dir", str(run_dir), "render"]) == 0
    cfg = yaml.safe_load((run_dir / "config.yml").read_text(encoding="utf-8"))
    assert cfg["version"] == "0.18-0"
    assert cfg["mqtt"] == {"enabled": False}
    assert cfg["auth"] == {"enabled": False}
    assert cfg["detectors"]["ov"] == {"type": "openvino", "device": "CPU"}
    assert cfg["ffmpeg"] == {"output_args": {"record": "preset-record-generic"}}
    assert list(cfg["cameras"]) == ["door"]
    assert cfg["cameras"]["door"]["ffmpeg"]["inputs"][0]["path"] == "rtsp://admin:door%24ecret%21@192.0.2.10:8554/door?video"

    # With a char device render node and all 3 cameras, VA-API and main/sub split activate.
    env_file.write_text(_relay_env("FRIGATE_CAMERAS=door,livingroom,corner\nFRIGATE_RETAIN_DAYS=5\n"), encoding="utf-8")
    monkeypatch.setattr(frigate, "is_char_device", lambda _: True)
    assert frigate.main(["--env-file", str(env_file), "--runtime-dir", str(run_dir), "render"]) == 0
    cfg2 = yaml.safe_load((run_dir / "config.yml").read_text(encoding="utf-8"))
    assert cfg2["ffmpeg"]["hwaccel_args"] == "preset-vaapi"
    assert cfg2["record"]["motion"] == {"days": 5}
    assert "retain" not in cfg2["record"]
    assert list(cfg2["cameras"]) == ["door", "livingroom", "corner"]
    lr_inputs = cfg2["cameras"]["livingroom"]["ffmpeg"]["inputs"]
    assert lr_inputs[0] == {"path": "rtsp://lruser:lr%23pass@192.0.2.10:8564/livingroom-main?video", "roles": ["record"]}
    assert lr_inputs[1] == {"path": "rtsp://lruser:lr%23pass@192.0.2.10:8564/livingroom?video", "roles": ["detect"]}
    assert cfg2["cameras"]["corner"]["ffmpeg"]["inputs"] == [
        {"path": "rtsp://admin:cornerpass@192.0.2.10:8574/corner?video", "roles": ["record", "detect"]}
    ]


def test_render_refuses_disabled_relay_and_zero_lan_ip(frigate, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(_relay_env("DOOR_RELAY_ENABLED=false\n"), encoding="utf-8")
    assert frigate.main(["--env-file", str(env_file), "--runtime-dir", str(tmp_path / "r"), "render"]) == 1
    env_file.write_text(_relay_env("LAN_IP=0.0.0.0\n"), encoding="utf-8")
    assert frigate.main(["--env-file", str(env_file), "--runtime-dir", str(tmp_path / "r"), "render"]) == 1


def test_redact_run_masks_all_relays_but_keeps_lan_ip(frigate, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(_relay_env("FRIGATE_CAMERAS=door,livingroom,corner\n"), encoding="utf-8")
    knobs = frigate.mc.read_env_file(str(env_file))
    raw = frigate.door_relay.read_env_raw(str(env_file))
    redactor = frigate.make_redactor(frigate.load_relay_targets(knobs, raw))
    b64_lr = base64.b64encode(b"lruser:lr#pass").decode("ascii")
    line = (
        f"relay 192.0.2.10:8564 rtsp://lruser:lr%23pass@192.0.2.10:8564/livingroom?video "
        f"raw=door$ecret! corner=cornerpass auth={b64_lr} cam=198.51.100.21 user=lruser"
    )
    out = redactor(line)
    assert "192.0.2.10:8564" in out
    assert "<camera>" in out
    for secret in ("door$ecret!", "lr#pass", "lr%23pass", "cornerpass", b64_lr, "lruser", "198.51.100.21"):
        assert secret not in out, secret


def test_overrides_frigate_char_device_and_jellyfin_independence(bash, tmp_path):
    script = STACK / "provision" / "provision-compose-overrides.sh"
    override = tmp_path / "docker-compose.override.yml"
    fake_dir = tmp_path / "dri"
    fake_dir.mkdir()
    regular_file = tmp_path / "renderD128"
    regular_file.write_text("not-a-char-device", encoding="utf-8")

    # Regular file fails `[ -c ]`: Frigate stanza is NOT emitted, Jellyfin stanza IS emitted.
    env = dict(os.environ, STACK_DIR=tmp_path.as_posix(), RENDER_NODE=fake_dir.as_posix(),
               FRIGATE_RENDER_NODE=regular_file.as_posix(), FRIGATE_ENABLED="true",
               MEDIA_ARR_ENABLED="false", MEDIA_MOUNT=tmp_path.as_posix(), MOUNTPOINT_CMD="false")
    subprocess.run([bash, str(script)], env=env, check=True)
    doc = yaml.safe_load(override.read_text(encoding="utf-8"))
    assert "jellyfin" in doc["services"]
    assert "frigate" not in doc["services"]

    # Real character device (/dev/null in Bash) emits Frigate stanza without clobbering Jellyfin!
    env2 = dict(env, FRIGATE_RENDER_NODE="/dev/null")
    subprocess.run([bash, str(script)], env=env2, check=True)
    doc2 = yaml.safe_load(override.read_text(encoding="utf-8"))
    assert doc2["services"]["jellyfin"]["devices"] == [f"{fake_dir.as_posix()}:{fake_dir.as_posix()}"]
    assert doc2["services"]["frigate"]["devices"] == ["/dev/null:/dev/null"]

    # With Jellyfin disabled (no /dev/dri, no MediaArr) and Frigate enabled + char device, ONLY Frigate is emitted.
    env3 = dict(env2, RENDER_NODE=(tmp_path / "absent-dri").as_posix())
    subprocess.run([bash, str(script)], env=env3, check=True)
    doc3 = yaml.safe_load(override.read_text(encoding="utf-8"))
    assert list(doc3["services"]) == ["frigate"]

    # Turning FRIGATE_ENABLED=false removes the generated file completely.
    env4 = dict(env3, FRIGATE_ENABLED="false")
    subprocess.run([bash, str(script)], env=env4, check=True)
    assert not override.exists()


def test_unit_firstboot_and_bake_guards(bash, tmp_path):
    unit = (FRIGATE / "homehub-frigate.service").read_text(encoding="utf-8")
    assert "Requires=docker.service" not in unit
    for directive in (
        "Wants=docker.service network-online.target",
        "homehub-media-arr.service",
        "RequiresMountsFor=/srv/media",
        "BindsTo=srv-media.mount",
        "ConditionPathIsMountPoint=/srv/media",
        "RuntimeDirectory=homehub-frigate",
        "ExecCondition=/usr/bin/python3 /opt/homehub/stack/frigate/homehub_frigate.py enabled",
        "ExecStartPre=/usr/bin/python3 /opt/homehub/stack/frigate/homehub_frigate.py ensure",
        "ExecStartPre=/usr/bin/python3 /opt/homehub/stack/frigate/homehub_frigate.py render",
        "ExecStartPre=/usr/bin/python3 /opt/homehub/stack/frigate/homehub_frigate.py guard",
        "redact-run -- /usr/bin/docker compose --project-directory /opt/homehub/stack --profile frigate up",
        "Restart=always",
        "RestartSec=15",
        "RestartSteps=5",
        "RestartMaxDelaySec=300",
    ):
        assert directive in unit
    assert "\nWantedBy=multi-user.target srv-media.mount\n" in unit
    # MediaArr's ensure runs first and never fatally: it is what shrinks an
    # auto-sized MediaArr to make room, and it is skipped when MediaArr is off.
    media_pre = ("ExecStartPre=-/bin/sh -c '/usr/bin/python3 /opt/homehub/stack/media-arr/homehub_media_arr.py"
                 " enabled && exec /usr/bin/python3 /opt/homehub/stack/media-arr/homehub_media_arr.py ensure'")
    assert media_pre in unit
    assert (unit.index(media_pre)
            < unit.index("ExecStartPre=/usr/bin/python3 /opt/homehub/stack/frigate/homehub_frigate.py ensure"))

    installer = (STACK / "autoinstall" / "firstboot.sh").read_text(encoding="utf-8")
    assert (installer.index('homehub_media_arr.py" ensure')
            < installer.index('homehub_frigate.py" ensure')
            < installer.index('bash "$STACK_DIR/provision/provision-compose-overrides.sh"')
            < installer.index("\ndocker compose up -d")
            < installer.index("systemctl enable homehub-frigate.service"))
    assert 'FRIGATE_ENABLED="${_frigate_enabled}"' in installer

    # export-images.sh & ensure-local-images.sh refuse frigate in COMPOSE_PROFILES.
    export_src = (ROOT / "vmtest" / "export-images.sh").read_text(encoding="utf-8")
    ensure_src = (ROOT / "scripts" / "ensure-local-images.sh").read_text(encoding="utf-8")
    assert '*" frigate "*)' in export_src
    assert 'PROFILE_ARGS+=(--profile frigate)' in export_src
    assert '*,frigate,*)' in ensure_src
