"""MediaArr's storage and boot contract, exercised without Docker or a media disk."""
import contextlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest
import yaml

STACK = Path(__file__).resolve().parents[1] / "stack"
MEDIA = STACK / "media-arr"
MIB = 1024 * 1024
GIT_BASH = Path("C:/Program Files/Git/bin/bash.exe")


@pytest.fixture
def media():
    spec = importlib.util.spec_from_file_location("homehub_media_arr", MEDIA / "homehub_media_arr.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("service,image,tag,port,inner,cpus,memory", [
    ("holyarrs", "holyarrs/holyarrs", "1.3.6", "6262", 6262, "1.5", "512m"),
    ("sabnzbd", "lscr.io/linuxserver/sabnzbd", "5.1.3-ls283", "8085", 8080, "2.0", "1g"),
])
def test_compose_contract(media, service, image, tag, port, inner, cpus, memory):
    compose = yaml.safe_load((STACK / "docker-compose.yml").read_text(encoding="utf-8"))
    env = dict(line.split("=", 1) for line in (STACK / ".env.example").read_text(encoding="utf-8").splitlines()
               if line and line[0].isupper() and "=" in line)
    svc = compose["services"][service]
    assert svc["image"] == "%s:${%s_IMAGE_TAG}" % (image, service.upper())
    assert env[service.upper() + "_IMAGE_TAG"] == tag
    assert env[service.upper() + "_PORT"] == port
    assert svc["container_name"] == service
    assert svc["profiles"] == ["media-arr"]
    assert svc["networks"] == ["admin"]
    assert svc["ports"] == ["127.0.0.1:${%s_PORT}:%d" % (service.upper(), inner)]
    assert svc["environment"] == {"PUID": "${MEDIA_ARR_PUID}", "PGID": "${MEDIA_ARR_PGID}", "TZ": "${TIMEZONE}"}
    assert svc["volumes"] == [service + "_config:/config", {
        "type": "bind", "source": "${MEDIA_ARR_DIR:-/srv/media/MediaArr}", "target": "/data",
        "bind": {"create_host_path": False},
    }]
    assert service + "_config" in compose["volumes"]
    assert svc["cap_drop"] == ["ALL"]
    assert svc["cap_add"] == ["CHOWN", "SETUID", "SETGID"]
    assert svc["security_opt"] == ["no-new-privileges:true"]
    # Docker restarts a crash or an OOM kill; every deliberate stop (the unit, the
    # backup's quiesce) is a `docker stop` it leaves alone.
    assert (svc["cpus"], svc["mem_limit"], svc["restart"]) == (cpus, memory, "unless-stopped")
    assert env["MEDIA_ARR_ENABLED"] == "false"
    assert env["MEDIA_ARR_DIR"] == "/srv/media/MediaArr"
    assert env["MEDIA_ARR_PUID"] == "1000" and env["MEDIA_ARR_PGID"] == "3000"
    assert env["MEDIA_ARR_CAP_MIB"] == "0"
    assert media.MEDIA_ARR_PROJECT == 7107
    assert "media-arr" not in env["COMPOSE_PROFILES"].split(",")


@pytest.mark.parametrize("clips_used,other_used,media_used,cap,expected", [
    (100, 80, 60, 0, 700),  # Clips reserves 200; Training/other uses 80; floor is 20.
    (240, 80, 60, 0, 660),  # Clips is already larger than its reservation.
    (100, 80, 0, 0, 700),   # Existing MediaArr data does not shrink its total limit on reboot.
    (100, 80, 60, 123, 123),
    (100, 80, 60, 900, 700),
    (100, 890, 0, 0, 0),
])
def test_quota_budget(media, clips_used, other_used, media_used, cap, expected):
    available = 1000 - clips_used - other_used - media_used
    assert media.quota_limit_mib(1000 * MIB, available * MIB, clips_used * MIB,
                                 200 * MIB, media_used * MIB, cap) == expected


def test_quota_rounds_floor_up_and_limit_down(media):
    assert media.quota_limit_mib(100 * MIB + 1, 100 * MIB + 1, 0, 0, 0, 0) == 98
    assert media.quota_limit_mib(100 * MIB + 1, 100 * MIB, 0, 0, 0, 0) == 97


@pytest.fixture
def drive(media, monkeypatch):
    """Fake Linux directory descriptors and quota calls, retaining real orchestration."""
    state = SimpleNamespace(projects={1: (0, False)}, children={}, limits=dict.fromkeys((7105, 7106, 7107), 0),
                            used={7105: 80 * MIB, 7106: 0, 7107: 0}, limit_writes=[], permissions=[])

    @contextlib.contextmanager
    def mounted():
        yield 0, "/dev/fake-media"

    @contextlib.contextmanager
    def directory(parent_fd, name, create=False):
        key = (parent_fd, name)
        if key not in state.children:
            if not create:
                raise FileNotFoundError(name)
            child = max(state.projects) + 1
            state.children[key] = child
            state.projects[child] = state.projects[parent_fd]
        yield state.children[key]

    def set_quota(device, project, limit):
        state.limit_writes.append((device, project, limit))
        state.limits[project] = limit * MIB

    state.children[0, "MediaArr"] = 1
    state.projects[0] = (0, False)
    monkeypatch.setattr(media, "mounted_drive", mounted)
    monkeypatch.setattr(media, "open_directory", directory)
    monkeypatch.setattr(media, "set_permissions", lambda fd, gid: state.permissions.append((fd, gid)))
    monkeypatch.setattr(media, "directory_has_entries",
                        lambda fd: any(parent == fd for parent, _ in state.children))
    monkeypatch.setattr(media, "get_project", state.projects.__getitem__)
    monkeypatch.setattr(media, "set_project", lambda fd: state.projects.update({fd: (7107, True)}))
    monkeypatch.setattr(media.scratch, "get_project_quota", lambda _, project: (state.used[project], state.limits[project]))
    monkeypatch.setattr(media.scratch, "set_project_quota", set_quota)
    monkeypatch.setattr(media.os, "fstatvfs", lambda _: SimpleNamespace(
        f_blocks=1010, f_bfree=850, f_bavail=840, f_frsize=MIB), raising=False)
    return state


def test_ensure_guard_and_json_status(media, drive, tmp_path, capsys):
    env = tmp_path / ".env"
    env.write_text("CLIPS_CAP_MIB=102\nCLIPS_QUOTA_HIGH_PCT=90\n", encoding="utf-8")
    assert media.main(["--env-file", str(env), "guard"]) != 0
    assert not drive.permissions and not drive.limit_writes
    assert media.main(["--env-file", str(env), "ensure"]) == 0
    assert drive.limit_writes == [("/dev/fake-media", 7107, 780)]
    assert drive.projects[1] == (7107, True)
    assert set(drive.permissions) == {(fd, 3000) for fd in drive.children.values()}
    assert {name for _, name in drive.children} == {
        "MediaArr", "usenet", "incomplete", "complete", "Videos", "Movies", "TV", "Music",
    }
    assert all(drive.projects[fd] == (7107, True) for fd in drive.children.values())
    assert media.main(["--env-file", str(env), "ensure"]) == 0
    assert len(drive.limit_writes) == 1
    capsys.readouterr()
    mutations = len(drive.permissions), len(drive.limit_writes)
    assert media.main(["--env-file", str(env), "guard"]) == 0
    assert media.main(["--env-file", str(env), "status"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "ready": True, "root": "/srv/media/MediaArr", "project": 7107, "quota_mib": 780, "used_mib": 0,
    }
    assert (len(drive.permissions), len(drive.limit_writes)) == mutations


def test_ensure_refuses_existing_project_zero_files(media, drive):
    drive.children[1, "existing-download.mkv"] = 2
    with pytest.raises(media.scratch.Refused, match="project 0"):
        media.ensure({"CLIPS_CAP_MIB": "102"})
    assert not drive.permissions and not drive.limit_writes


def test_guard_refuses_unlimited_project(media, drive):
    drive.projects[1] = (7107, True)
    with pytest.raises(media.scratch.Refused, match="hard quota"):
        media.guard({})


def test_guard_refuses_missing_directory(media, drive):
    del drive.children[0, "MediaArr"]
    with pytest.raises(media.scratch.Refused, match="does not exist"):
        media.guard({})
    assert not drive.children


def test_explicit_cap_written_and_zero_headroom_refused(media, drive):
    media.ensure({"CLIPS_CAP_MIB": "102", "MEDIA_ARR_CAP_MIB": "150"})
    assert drive.limit_writes == [("/dev/fake-media", 7107, 150)]
    with pytest.raises(media.scratch.Refused, match="headroom"):
        media.ensure({"CLIPS_CAP_MIB": "10000"})
    assert len(drive.limit_writes) == 1


def test_existing_clips_quota_is_honored_until_resized(media, drive):
    drive.limits[7105] = 200 * MIB
    media.ensure({"CLIPS_CAP_MIB": "102"})
    assert drive.limit_writes == [("/dev/fake-media", 7107, 700)]


@pytest.mark.parametrize("existing_project", [None, (0, False), (7107, False)])
@pytest.mark.parametrize("meter", ["used", "limits"])
def test_ensure_refuses_occupied_project_before_mutating(media, drive, existing_project, meter):
    if existing_project is None:
        del drive.children[0, "MediaArr"]
    else:
        drive.projects[1] = existing_project
    getattr(drive, meter)[7107] = MIB
    before = drive.children.copy(), drive.projects.copy()
    with pytest.raises(media.scratch.Refused, match="7107"):
        media.ensure({"CLIPS_CAP_MIB": "102"})
    assert (drive.children, drive.projects) == before
    assert not drive.permissions and not drive.limit_writes


def test_ensure_counts_usage_for_initialized_project(media, drive):
    drive.projects[1] = (7107, True)
    drive.used[7107] = 10 * MIB
    assert media.ensure({"CLIPS_CAP_MIB": "102"})["quota_mib"] == 790


@pytest.mark.parametrize("enabled,request_mib,hard,used,expected", [
    ("false", "200", 100, 40, 720),
    ("true", "150", 100, 40, 670),
    ("true", "50", 100, 40, 720),
    ("true", "0", 0, 40, 780),
])
def test_ensure_reserves_training_quota(media, drive, enabled, request_mib, hard, used, expected):
    drive.limits[7106] = hard * MIB
    drive.used[7106] = used * MIB
    result = media.ensure({"CLIPS_CAP_MIB": "102", "CAMERA_LIVINGROOM_CAPTURE_ENABLED": enabled,
                           "CAMERA_LIVINGROOM_CAPTURE_QUOTA_MIB": request_mib})
    assert result["quota_mib"] == expected
    assert drive.limit_writes == [("/dev/fake-media", 7107, expected)]


def test_enabled_training_reserves_default_quota(media, drive):
    with pytest.raises(media.scratch.Refused, match="headroom"):
        media.ensure({"CLIPS_CAP_MIB": "102", "CAMERA_LIVINGROOM_CAPTURE_ENABLED": "true"})


@pytest.mark.parametrize("quota", ["-1", "1.5", "invalid"])
def test_ensure_refuses_invalid_training_quota(media, drive, quota):
    with pytest.raises(media.scratch.Refused, match="CAMERA_LIVINGROOM_CAPTURE_QUOTA_MIB"):
        media.ensure({"CAMERA_LIVINGROOM_CAPTURE_ENABLED": "true",
                      "CAMERA_LIVINGROOM_CAPTURE_QUOTA_MIB": quota})
    assert not drive.permissions and not drive.limit_writes


def test_ensure_normalizes_root_and_uses_environment_gid(media, drive, tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("CLIPS_CAP_MIB=102\nMEDIA_ARR_PGID=4000\n", encoding="utf-8")
    monkeypatch.setenv("MEDIA_ARR_DIR", "/srv/media/MediaArr/")
    monkeypatch.setenv("MEDIA_ARR_PGID", "4200")
    assert media.main(["--env-file", str(env_file), "ensure"]) == 0
    assert media.guard({"MEDIA_ARR_DIR": "/srv/media/MediaArr/"})["root"] == "/srv/media/MediaArr"
    assert set(drive.permissions) == {(fd, 4200) for fd in drive.children.values()}


@pytest.mark.parametrize("gid", ["0", "-1", "1.5", "03000", "1000000000", "", "invalid"])
def test_ensure_refuses_invalid_gid(media, drive, gid):
    with pytest.raises(media.scratch.Refused, match="MEDIA_ARR_PGID"):
        media.ensure({"MEDIA_ARR_PGID": gid})
    assert not drive.permissions and not drive.limit_writes


@pytest.mark.parametrize("file_enabled,override,expected", [
    ("true", None, 0), ("false", None, 1), ("TRUE", None, 1), (None, None, 1),
    ("false", "true", 0), ("true", "false", 1), ("true", "", 1),
])
def test_enabled_verb_reads_switch_without_storage(media, monkeypatch, tmp_path, file_enabled, override, expected):
    path = tmp_path / ".env"
    if file_enabled is not None:
        path.write_text(f"MEDIA_ARR_ENABLED={file_enabled}\n", encoding="utf-8")
    monkeypatch.delenv("MEDIA_ARR_ENABLED", raising=False)
    if override is not None:
        monkeypatch.setenv("MEDIA_ARR_ENABLED", override)
    monkeypatch.setattr(media, "mounted_drive", lambda: pytest.fail("enabled checked storage"))
    assert media.main(["--env-file", str(path), "enabled"]) == expected


def test_directory_owner_mode_and_acl(media, monkeypatch):
    monkeypatch.setattr(media.os, "fstat", lambda _: SimpleNamespace(st_uid=1000, st_gid=1000, st_mode=0o755))
    calls = []
    monkeypatch.setattr(media.os, "fchown", lambda *args: calls.append(args), raising=False)
    monkeypatch.setattr(media.os, "fchmod", lambda *args: calls.append(args), raising=False)
    monkeypatch.setattr(media.subprocess, "run", lambda args, **kwargs: calls.append((args, kwargs)))
    media.set_permissions(10, 4200)
    assert calls == [
        (10, 0, 4200), (10, 0o2775),
        (["/usr/bin/setfacl", "-d", "--set", "u::rwx,g::rwx,o::rx", "/proc/self/fd/10/."],
         {"pass_fds": (10,), "check": True}),
    ]


@pytest.mark.parametrize("reason", ["not a mount point", "not the disk drive-identity.conf names", "read-only", "not ext4 with prjquota"])
@pytest.mark.parametrize("verb", ["ensure", "guard", "status"])
def test_invalid_drive_is_refused_without_opening_it(media, monkeypatch, capsys, reason, verb):
    monkeypatch.setattr(media.clips, "media_mount_state", lambda _: (False, reason, None))
    monkeypatch.setattr(media.os, "open", lambda *_: pytest.fail("invalid drive was opened"))
    assert media.main([verb]) != 0
    output = capsys.readouterr()
    if verb == "status":
        assert json.loads(output.out) == {"ready": False, "error": reason}
    else:
        assert reason in output.err


@pytest.mark.parametrize("root", ["/tmp/MediaArr", "/srv/media", "/srv/media/../MediaArr", "/srv/media/Clips",
                                  "/srv/media/Training", "/srv/media/Frigate", "/srv/media/lost+found", "/srv/media/a/b", "/"])
def test_unsafe_root_is_refused(media, root):
    with pytest.raises(media.scratch.Refused, match="MEDIA_ARR_DIR"):
        media.media_root({"MEDIA_ARR_DIR": root})


@pytest.fixture
def bash():
    exe = str(GIT_BASH) if os.name == "nt" and GIT_BASH.is_file() else shutil.which("bash")
    if not exe or not Path(exe).is_file():
        pytest.skip("requires Bash")
    return exe


@pytest.mark.parametrize("igpu", [False, True])
@pytest.mark.parametrize("mounted", [False, True])
@pytest.mark.parametrize("enabled", ["false", "true"])
def test_jellyfin_override_combinations(bash, tmp_path, igpu, mounted, enabled):
    override = tmp_path / "docker-compose.override.yml"
    override.write_text("# GENERATED by provision-compose-overrides.sh — DO NOT EDIT\nstale: yes\n", encoding="utf-8")
    render, video_dir = tmp_path / "dri", tmp_path / "Videos"
    if igpu:
        render.mkdir()
    # Videos exists even on the bare root filesystem in the absent-mount cases.
    video_dir.mkdir()
    env = dict(os.environ, STACK_DIR=tmp_path.as_posix(), RENDER_NODE=render.as_posix(), MEDIA_ARR_ENABLED=enabled,
               FRIGATE_ENABLED="false",
               MEDIA_MOUNT=tmp_path.as_posix(), MEDIA_ARR_VIDEOS_DIR=video_dir.as_posix(),
               MEDIA_ARR_MUSIC_DIR=(tmp_path / "absent-music").as_posix(),
               MOUNTPOINT_CMD="true" if mounted else "false")
    script = STACK / "provision" / "provision-compose-overrides.sh"
    result = subprocess.run([bash, str(script)], env=env, capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 0, result.stderr
    videos = mounted and enabled == "true"
    if not (igpu or videos):
        assert not override.exists()
        return
    jellyfin = yaml.safe_load(override.read_text(encoding="utf-8"))["services"]["jellyfin"]
    assert jellyfin.get("devices") == ([f"{render.as_posix()}:{render.as_posix()}"] if igpu else None)
    assert jellyfin.get("volumes") == ([video_bind(video_dir)] if videos else None)
    assert "restart" not in jellyfin
    base = yaml.safe_load((STACK / "docker-compose.yml").read_text(encoding="utf-8"))
    assert base["services"]["jellyfin"]["restart"] == "unless-stopped"


def video_bind(path):
    return {"type": "bind", "source": path.as_posix(), "target": "/media-dl",
            "read_only": True, "bind": {"create_host_path": False}}


def music_bind(path):
    return {"type": "bind", "source": path.as_posix(), "target": "/music/Downloads",
            "read_only": True, "bind": {"create_host_path": False}}


@pytest.mark.parametrize("mounted", [False, True])
def test_navidrome_uses_configured_root_only_with_existing_music(bash, tmp_path, mounted):
    base = yaml.safe_load((STACK / "docker-compose.yml").read_text(encoding="utf-8"))
    assert base["services"]["navidrome"]["environment"]["ND_MUSICFOLDER"] == "/music"
    assert "${MEDIA_ROOT}/Music:/music/Library:ro" in base["services"]["navidrome"]["volumes"]

    root = tmp_path / "MediaArr"
    root.mkdir()
    (tmp_path / ".env").write_text(
        f'MEDIA_ARR_ENABLED=true\nMEDIA_ARR_DIR="{root.as_posix()}"\nFRIGATE_ENABLED=false\n',
        encoding="utf-8",
    )
    env = dict(os.environ, STACK_DIR=tmp_path.as_posix(), RENDER_NODE=(tmp_path / "dri").as_posix(),
               MEDIA_MOUNT=tmp_path.as_posix(), MOUNTPOINT_CMD="true" if mounted else "false")
    for key in ("MEDIA_ARR_ENABLED", "MEDIA_ARR_DIR", "MEDIA_ARR_VIDEOS_DIR", "MEDIA_ARR_MUSIC_DIR", "FRIGATE_ENABLED"):
        env.pop(key, None)
    script = STACK / "provision" / "provision-compose-overrides.sh"
    override = tmp_path / "docker-compose.override.yml"
    subprocess.run([bash, str(script)], env=env, check=True)
    assert not override.exists()

    (root / "Music").mkdir()
    subprocess.run([bash, str(script)], env=env, check=True)
    assert override.exists() is mounted
    if mounted:
        services = yaml.safe_load(override.read_text(encoding="utf-8"))["services"]
        assert "jellyfin" not in services
        assert services["navidrome"]["volumes"] == [music_bind(root / "Music")]
        (root / "Videos").mkdir()
        subprocess.run([bash, str(script)], env=env, check=True)
        both = yaml.safe_load(override.read_text(encoding="utf-8"))["services"]
        assert both["jellyfin"]["volumes"] == [video_bind(root / "Videos")]
        assert both["navidrome"]["volumes"] == [music_bind(root / "Music")]
        subprocess.run([bash, str(script)], env=dict(env, MEDIA_ARR_ENABLED="false"), check=True)
        assert not override.exists()


@pytest.mark.parametrize("mounted", [False, True])
def test_jellyfin_uses_configured_root_only_with_existing_videos(bash, tmp_path, mounted):
    root = tmp_path / "MediaArr"
    root.mkdir()
    (tmp_path / ".env").write_text(
        f'  MEDIA_ARR_ENABLED= true # enable downloads\nMEDIA_ARR_DIR="{root.as_posix()}"\n'
        'UNRELATED=$(exit 99)\n', encoding="utf-8")
    env = dict(os.environ, STACK_DIR=tmp_path.as_posix(), RENDER_NODE=(tmp_path / "dri").as_posix(),
               MEDIA_MOUNT=tmp_path.as_posix(), MOUNTPOINT_CMD="true" if mounted else "false")
    for key in ("MEDIA_ARR_ENABLED", "MEDIA_ARR_DIR", "MEDIA_ARR_VIDEOS_DIR"):
        env.pop(key, None)
    script = STACK / "provision" / "provision-compose-overrides.sh"
    override = tmp_path / "docker-compose.override.yml"
    subprocess.run([bash, str(script)], env=env, check=True)
    assert not override.exists()
    (root / "Videos").mkdir()
    subprocess.run([bash, str(script)], env=env, check=True)
    assert override.exists() is mounted
    if mounted:
        jellyfin = yaml.safe_load(override.read_text(encoding="utf-8"))["services"]["jellyfin"]
        assert jellyfin["volumes"] == [video_bind(root / "Videos")]
        subprocess.run([bash, str(script)], env=dict(env, MEDIA_ARR_ENABLED="false"), check=True)
        assert not override.exists()


def test_lifecycle_orders_storage_restore_and_start():
    unit = (MEDIA / "homehub-media-arr.service").read_text(encoding="utf-8")
    assert "After=docker.service srv-media.mount network-online.target" in unit
    assert "After=homehub-firstboot.service" in unit
    assert "Requires=docker.service" not in unit
    condition = "ExecCondition=/usr/bin/python3 /opt/homehub/stack/media-arr/homehub_media_arr.py enabled"
    assert unit.index(condition) < unit.index("ExecStartPre=")
    for directive in ("Wants=docker.service", "RequiresMountsFor=/srv/media", "BindsTo=srv-media.mount",
                      "ConditionPathIsMountPoint=/srv/media", "Type=oneshot", "RemainAfterExit=yes",
                      "ExecStartPre=/usr/bin/python3 /opt/homehub/stack/media-arr/homehub_media_arr.py ensure",
                      "ExecStartPre=/usr/bin/python3 /opt/homehub/stack/media-arr/homehub_media_arr.py guard"):
        assert directive in unit
    compose = "/usr/bin/docker compose --project-directory /opt/homehub/stack --profile media-arr"
    assert f"ExecStart={compose} up -d holyarrs sabnzbd" in unit
    assert f"ExecStop={compose} stop holyarrs sabnzbd" in unit
    # BindsTo= stops the unit when the drive goes; being wanted by the mount is
    # what starts it again when the drive comes back.
    assert "\nWantedBy=multi-user.target srv-media.mount\n" in unit
    installer = (STACK / "autoinstall" / "firstboot.sh").read_text(encoding="utf-8")
    assert (installer.index('bash "$STACK_DIR/provision/provision-mounts.sh"')
            < installer.index('homehub_media_arr.py" ensure')
            < installer.index('bash "$STACK_DIR/provision/provision-compose-overrides.sh"')
            < installer.index('bash "$STACK_DIR/provision/restore-volumes.sh"')
            < installer.index("\ndocker compose up -d")
            < installer.index('systemctl enable homehub-media-arr.service'))
    assert 'MEDIA_ARR_ENABLED="${_media_arr_enabled}"' in installer
    user_data = (STACK / "autoinstall" / "user-data").read_text(encoding="utf-8")
    assert "homehub-media-arr.service" not in user_data


def test_restore_and_backup_are_config_volumes_only():
    restore = (STACK / "provision" / "restore-volumes.sh").read_text(encoding="utf-8")
    assert "holyarrs:holyarrs_config:holyarrs sabnzbd:sabnzbd_config:sabnzbd" in restore
    backup = (STACK / "backup" / "backup.env.example").read_text(encoding="utf-8")
    assert "holyarrs=volume:holyarrs_config@holyarrs" in backup
    assert "sabnzbd=volume:sabnzbd_config@sabnzbd" in backup


def run_bash(bash, program, *args, env=None, cwd=None):
    return subprocess.run([bash, "-s", "--", *args], input=program.encode("utf-8"),
                          capture_output=True, env=env, cwd=cwd)


@pytest.mark.parametrize("enabled,mounted,commands", [
    ("true", "yes", ["enable", "start --no-block"]),
    ("true", "no", ["enable"]),
    ("false", "yes", ["disable --now"]),
    ("false", "no", ["disable --now"]),
])
def test_firstboot_enables_independently_of_mount(bash, enabled, mounted, commands):
    installer = (STACK / "autoinstall" / "firstboot.sh").read_text(encoding="utf-8")
    block = installer[installer.index('if install -m 0644 "$STACK_DIR/media-arr/'):]
    block = block.split("\nfi\n", 1)[0] + "\nfi\n"
    program = '''set -eu
STACK_DIR=/opt/homehub/stack
_media_arr_enabled="$1"
mounted="$2"
install() { :; }
systemctl() { printf '%s\n' "$*"; }
mountpoint() { [ "$*" = '-q /srv/media' ] && [ "$mounted" = yes ]; }
log() { printf '%s\n' "$*" >&2; }
''' + block
    result = run_bash(bash, program, enabled, mounted)
    assert result.returncode == 0, result.stderr
    assert result.stdout.decode().splitlines() == ["daemon-reload"] + [
        f"{cmd} homehub-media-arr.service" for cmd in commands
    ]


@pytest.mark.parametrize("state,expected", [
    ("running", ["stop", "start"]), ("running-with-warning", ["stop", "start"]),
    ("stopped", []), ("absent", []), ("daemon-down", []),
])
def test_backup_only_restarts_containers_it_stopped(bash, state, expected):
    program = r'''set -eu
source "$1"
mock_state="$2"
docker() {
    case "$1" in
        inspect)
            [ "$2 $3" = '-f {{.State.Running}}' ] && [ "${!#}" = holyarrs ] || return 99
            case "$mock_state" in
                running) echo true ;;
                running-with-warning) echo 'Warning: could not read CLI config' >&2; echo true ;;
                stopped) echo false ;;
                absent) echo 'Error: No such object: holyarrs' >&2; return 1 ;;
                daemon-down) echo 'Cannot connect to the Docker daemon' >&2; return 1 ;;
            esac ;;
        container)
            [ "$2 $3" = 'inspect holyarrs' ] || return 99
            case "$mock_state" in
                absent) echo 'Error response from daemon: No such container: holyarrs' >&2; return 1 ;;
                daemon-down) echo 'Cannot connect to the Docker daemon' >&2; return 1 ;;
                *) return 99 ;;
            esac ;;
        stop|start) printf 'docker %s %s\n' "$1" "$2" >&2 ;;
        *) return 99 ;;
    esac
}
if quiesce_stop holyarrs; then
    [ "$mock_state" != daemon-down ] || exit 2
else
    [ "$mock_state" = daemon-down ] || exit 3
fi
quiesce_start holyarrs
quiesce_start holyarrs
quiesce_restore
'''
    result = run_bash(bash, program, (STACK / "backup" / "common.sh").as_posix(), state)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stderr.decode().splitlines() == [f"docker {cmd} holyarrs" for cmd in expected]
    if state == "stopped":
        assert b"holyarrs is not running (leaving stopped)" in result.stdout
    elif state == "absent":
        assert b"container holyarrs does not exist (leaving stopped)" in result.stdout
    assert b"holyarrs was not stopped by this run (leaving stopped)" in result.stdout


@pytest.mark.parametrize("service", ["holyarrs", "sabnzbd"])
@pytest.mark.parametrize("mounted,has_directory,project", [
    (True, True, ""), (True, False, ""), (False, False, ""), (False, True, "custom"),
])
def test_restore_creates_without_starting(bash, tmp_path, service, mounted, has_directory, project):
    restore = (STACK / "provision" / "restore-volumes.sh").read_text(encoding="utf-8")
    body = restore.split("\ncompose_create_restore_target() {\n", 1)[1].split("\n}\n", 1)[0]
    stack_dir = tmp_path / "stack"
    stack_dir.mkdir()
    media_dir = tmp_path / "MediaArr"
    if has_directory:
        media_dir.mkdir()
    (stack_dir / ".env").write_text(f'MEDIA_ARR_DIR="{media_dir.as_posix()}"\n', encoding="utf-8")
    program = r'''set -eu
source "$1"
STACK_DIR="$2"
MEDIA_MOUNT=/srv/media
MOUNTPOINT_CMD="$3"
unset MEDIA_ARR_DIR
COMPOSE_PROJECT_NAME="$4"
docker() { printf '%s\n' "$@"; }
''' + 'compose_create_restore_target() {\n' + body + '\n}\ncompose_create_restore_target "$5" ${6:+"$6"}\n'
    volume = service + "_config"
    result = run_bash(bash, program, (STACK / "provision" / "envfile.sh").as_posix(), stack_dir.as_posix(),
                      "true" if mounted else "false", project, service, "" if project else volume)
    assert result.returncode == 0, result.stderr
    if mounted and has_directory:
        expected = ["compose", "--profile", "media-arr", "create", service]
    else:
        project = project or "stack"
        expected = ["volume", "create", "--label", f"com.docker.compose.project={project}",
                    "--label", f"com.docker.compose.volume={volume}", f"{project}_{volume}"]
    assert result.stdout.decode().splitlines() == expected
    assert media_dir.is_dir() is has_directory


def bash_path(path):
    value = path.as_posix()
    return f"/{value[0].lower()}{value[2:]}" if path.drive else value


@pytest.mark.parametrize("enabled,profiles,extra,expected_profile", [
    ("true", "jellyfin", "", True), ("false", "jellyfin", "", False), ("", "jellyfin", "", False),
    ("true", "jellyfin, media-arr,ntfy", "", None), ("false", "media-arr", "", None),
    ("false", "jellyfin", "media-arr", False), ("true", "jellyfin", "media-arr", True),
])
def test_media_arr_offline_image_selection(bash, tmp_path, enabled, profiles, extra, expected_profile):
    env_file = tmp_path / "bake.env"
    env_file.write_bytes(f"COMPOSE_PROFILES={profiles}\nMEDIA_ARR_ENABLED={enabled}\nACTUAL_IMAGE_TAG=fixture\n".encode())
    docker = tmp_path / "docker"
    docker.write_bytes(b'''#!/usr/bin/env bash
printf '%s\n' "$*" >>"$DOCKER_LOG"
# End the export after observing its actual config --images call.
exit 0
''')
    docker.chmod(0o755)
    df = tmp_path / "df"
    df.write_bytes(b'''#!/usr/bin/env bash
printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\nmock 9999999 0 9999999 0%% /\n'
''')
    df.chmod(0o755)
    calls = tmp_path / "docker.log"
    program = 'export PATH="$1:$PATH"\nexec bash "$2" "${@:3}"\n'
    env = dict(os.environ, ENV_FILE=bash_path(env_file), IMAGES_OUT="./out",
               DOCKER_LOG=bash_path(calls), EXTRA_PROFILES=extra)
    root = STACK.parent
    exported = run_bash(bash, program, bash_path(tmp_path), bash_path(root / "vmtest" / "export-images.sh"),
                        env=env, cwd=tmp_path)
    assert exported.returncode == 1, (exported.stdout, exported.stderr)
    if expected_profile is None:
        assert not calls.exists()
        ensured = run_bash(bash, program, bash_path(tmp_path),
                           bash_path(root / "scripts" / "ensure-local-images.sh"), "--dry-run", env=env, cwd=tmp_path)
        assert ensured.returncode == 1, (ensured.stdout, ensured.stderr)
        for result in (exported, ensured):
            assert b"contains 'media-arr'" in result.stderr
            assert b"homehub-media-arr.service" in result.stderr
            assert b"MEDIA_ARR_ENABLED=true" in result.stderr
    else:
        assert b"config --images returned nothing" in exported.stderr
        commands = calls.read_text().splitlines()
        assert len(commands) == 1
        assert commands[0].count("--profile media-arr") == int(expected_profile)
