"""Each hub unit gets only the stack keys its program reads (SR-198;
LLR-1804, LLR-1805; TC-2316..TC-2320).

WHY THIS EXISTS. Five hub units loaded the whole stack .env with
`EnvironmentFile=/opt/homehub/stack/.env`, so every key in it (database
passwords, the DNS token, the door login, every feed token) sat in their
process environment and was inherited by every child; two of them run the AI
command-line tools, and run_session copied its whole environment into each
tool it started (HomeHub WI-188).

Now each unit's keys are listed once, beside it, in `<unit>.env-keys`;
stack/unit-env/render-unit-env.py copies those keys' lines from the stack .env
into /etc/homehub-env/<unit>.env (root, 0600), and the unit loads that file.

HOW. Static checks on the unit files and the key lists (the list must cover
every key a scan of the program reads, so a new knob cannot be forgotten); the
renderer run against a fixture .env with fake secret names; run_session run
for real with a fake feed token in the service's own environment.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
STACK = REPO / "stack"
RENDER = STACK / "unit-env" / "render-unit-env.py"
WHOLE_ENV = "/opt/homehub/stack/.env"

# unit -> (its directory, the programs it runs, keys a scan cannot see).
UNITS = {
    "homehub-ai-cli": ("ai-cli", ["ai_cli_service.py"]),
    "homehub-ai-usage": ("ai-usage", ["ai_usage_feeder.py"]),
    "homehub-devpc-wake": ("devpc-wake", ["devpc_wake_service.py"]),
    "homehub-sleep": ("sleep", ["sleep_feeder.py"]),
    "homehub-weight": ("weight", ["weight_feeder.py"]),
}
# Set by systemd from the unit itself (StateDirectory=, Environment=, User=),
# never by the stack .env.
SYSTEMD_SET = {"STATE_DIRECTORY", "CODEX_HOME", "PATH", "HOME"}


def _keys_file(unit):
    return STACK / UNITS[unit][0] / (unit + ".env-keys")


def _listed(unit):
    out = []
    for line in _keys_file(unit).read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.append(line)
    return out


def _sources(unit):
    """The unit's programs plus the modules they import from beside them."""
    folder = STACK / UNITS[unit][0]
    todo = [folder / name for name in UNITS[unit][1]]
    seen = []
    while todo:
        path = todo.pop()
        if path in seen:
            continue
        seen.append(path)
        text = path.read_text(encoding="utf-8")
        for mod in re.findall(r"^\s*(?:from|import)\s+([A-Za-z_][A-Za-z0-9_]*)", text, re.M):
            if (folder / (mod + ".py")).is_file():
                todo.append(folder / (mod + ".py"))
    return seen


def _example_keys():
    text = (STACK / ".env.example").read_text(encoding="utf-8")
    return set(re.findall(r"^\s*#?\s*([A-Z][A-Z0-9_]*)=", text, re.M))


def _dynamic(unit, text):
    """Keys the program builds at run time, derived from the program itself."""
    if unit == "homehub-ai-usage":
        block = text[text.index("SOURCE_READERS = {"):]
        block = block[:block.index("}")]
        return {"AI_USAGE_%s_INTERVAL" % name.upper()
                for name in re.findall(r'"([a-z0-9]+)"\s*:', block)}
    if unit == "homehub-weight":
        block = text[text.index("OAUTH_CLIENT_KEY_PAIRS"):]
        block = block[:block.index("\n)\n")]
        return set(re.findall(r'"([A-Z][A-Z0-9_]+)"', block))
    return set()


def _scanned(unit):
    text = "".join(p.read_text(encoding="utf-8") for p in _sources(unit))
    literals = set(re.findall(r"[\"']([A-Z][A-Z0-9_]{2,})[\"']", text))
    read = set(re.findall(r"(?:env|environ)(?:\.get\(|\[)\s*[\"']([A-Z][A-Z0-9_]+)[\"']", text))
    return ((literals & _example_keys()) | read | _dynamic(unit, text)) - SYSTEMD_SET, literals


# -- TC-2316: no unit loads the whole stack .env -----------------------------

def test_tc2316_no_unit_under_stack_loads_the_whole_env_llr1804():
    offenders = []
    for unit in STACK.rglob("*.service"):
        for line in unit.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("EnvironmentFile=") and WHOLE_ENV in line:
                offenders.append(str(unit.relative_to(REPO)))
    assert offenders == []


@pytest.mark.parametrize("unit", sorted(UNITS))
def test_tc2316_each_unit_loads_and_waits_for_its_own_file_llr1804(unit):
    text = (STACK / UNITS[unit][0] / (unit + ".service")).read_text(encoding="utf-8")
    lines = [l.strip() for l in text.splitlines() if not l.strip().startswith("#")]
    own = "/etc/homehub-env/%s.env" % unit
    assert "EnvironmentFile=%s" % own in lines
    assert "ConditionPathExists=%s" % own in lines
    assert not any(l.startswith("ConditionPathExists=" + WHOLE_ENV) for l in lines)


# -- TC-2317: each key list covers what its program reads ---------------------

@pytest.mark.parametrize("unit", sorted(UNITS))
def test_tc2317_the_key_list_covers_every_key_the_program_reads_llr1804(unit):
    required, _ = _scanned(unit)
    missing = sorted(required - set(_listed(unit)))
    assert missing == [], "%s reads keys its .env-keys does not list" % unit


@pytest.mark.parametrize("unit", sorted(UNITS))
def test_tc2317_the_key_list_names_nothing_the_program_does_not_read_llr1804(unit):
    required, literals = _scanned(unit)
    listed = _listed(unit)
    assert len(listed) == len(set(listed)), "a key is listed twice"
    stale = sorted(k for k in listed if k not in required and k not in literals)
    assert stale == []


def test_tc2317_no_secret_of_another_service_is_listed_llr1804():
    # The keys that motivated this: none of them is any of these units' business.
    for unit in UNITS:
        for key in ("CF_API_TOKEN", "CLOUDFLARE_API_TOKEN", "DOOR_RELAY_UPSTREAM_PASSWORD",
                    "POSTGRES_PASSWORD", "TRACKER_FEED_TOKEN"):
            assert key not in _listed(unit), (unit, key)


# -- TC-2318: the renderer ------------------------------------------------------

FIXTURE = (
    "# a comment\n"
    "DOOR_RELAY_UPSTREAM_PASSWORD=\"door pass with spaces\"\n"
    "CF_API_TOKEN=fake-dns-token\n"
    "SLEEP_FEED_TOKEN=superseded-value\n"
    "SLEEP_FEED_TOKEN='sleep token' # trailing comment kept\n"
    "SLEEP_ENABLED=true\r\n"
    "MYAIR_PASSWORD=\"p@ss \\\"q\\\" #x\"\n"
    "AI_USAGE_FEED_TOKEN=usage-token\n"
    "AI_CLI_PORT=8791\n"
    "   WEIGHT_FEED_TOKEN=indented-is-not-a-key-line\n"
    "DEVPC_WAKE_MAC=00:00:5E:00:53:01\n"
)


def _render(tmp_path, *args, env_text=FIXTURE):
    envf = tmp_path / "stack.env"
    envf.write_bytes(env_text.encode("utf-8"))
    out = tmp_path / "out"
    proc = subprocess.run([sys.executable, str(RENDER), "--env-file", str(envf),
                           "--out-dir", str(out), *args],
                          capture_output=True, text=True)
    return proc, out


def test_tc2318_each_file_holds_only_its_units_keys_byte_identical_llr1804(tmp_path):
    proc, out = _render(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert sorted(p.name for p in out.iterdir()) == sorted(u + ".env" for u in UNITS)
    sleep = (out / "homehub-sleep.env").read_bytes().decode("utf-8")
    body = [l for l in sleep.split("\n") if l and not l.startswith("#")]
    # The LAST assignment wins, as in the stack .env; lines are copied verbatim.
    assert sorted(body) == sorted(["SLEEP_FEED_TOKEN='sleep token' # trailing comment kept",
                                   "SLEEP_ENABLED=true\r",
                                   "MYAIR_PASSWORD=\"p@ss \\\"q\\\" #x\""])
    everything = "".join(p.read_text(encoding="utf-8") for p in out.iterdir())
    for secret in ("door pass", "fake-dns-token", "superseded-value", "indented-is-not"):
        assert secret not in everything
    assert "AI_USAGE_FEED_TOKEN=usage-token" in (out / "homehub-ai-usage.env").read_text()
    assert "usage-token" not in (out / "homehub-ai-cli.env").read_text()
    assert "AI_CLI_PORT=8791" in (out / "homehub-ai-cli.env").read_text()


def test_tc2318_the_values_parse_the_same_as_the_stack_env_llr1804(tmp_path):
    sys.path.insert(0, str(STACK / "monitoring"))
    import monitor_common
    proc, out = _render(tmp_path)
    assert proc.returncode == 0, proc.stderr
    whole = monitor_common.read_env_text(FIXTURE)
    for unit in UNITS:
        part = monitor_common.read_env_text((out / (unit + ".env")).read_text(encoding="utf-8"))
        assert part == {k: whole[k] for k in _listed(unit) if k in whole}, unit


@pytest.mark.skipif(os.name != "posix", reason="file modes are POSIX")
def test_tc2318_files_are_0600_in_a_0700_directory_llr1804(tmp_path):
    proc, out = _render(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert stat.S_IMODE(out.stat().st_mode) == 0o700
    for path in out.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, path.name


def test_tc2318_one_unit_alone_and_an_unknown_unit_llr1804(tmp_path):
    proc, out = _render(tmp_path, "--unit", "homehub-sleep")
    assert proc.returncode == 0, proc.stderr
    assert [p.name for p in out.iterdir()] == ["homehub-sleep.env"]
    proc, out2 = _render(tmp_path, "--unit", "homehub-nothing")
    assert proc.returncode == 2 and "homehub-nothing" in proc.stderr


def test_tc2318_a_missing_stack_env_writes_nothing_llr1804(tmp_path):
    out = tmp_path / "out"
    proc = subprocess.run([sys.executable, str(RENDER), "--env-file", str(tmp_path / "absent"),
                           "--out-dir", str(out)], capture_output=True, text=True)
    assert proc.returncode != 0 and "absent" in proc.stderr
    assert not out.exists() or list(out.iterdir()) == []


def test_tc2318_a_rerender_drops_a_key_removed_from_the_stack_env_llr1804(tmp_path):
    proc, out = _render(tmp_path)
    assert "SLEEP_ENABLED" in (out / "homehub-sleep.env").read_text()
    proc, out = _render(tmp_path, env_text=FIXTURE.replace("SLEEP_ENABLED=true\r\n", ""))
    assert proc.returncode == 0, proc.stderr
    assert "SLEEP_ENABLED" not in (out / "homehub-sleep.env").read_text()


def test_tc2318_write_private_uses_unique_same_dir_temp_files_llr1804(tmp_path, monkeypatch):
    """M8: overlapping writes to the same unit must not share a fixed .tmp filename."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("render_unit_env", RENDER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    target = tmp_path / "homehub-sleep.env"
    seen_tmps = []
    real_replace = os.replace
    nested_done = False

    def overlapping_replace(src, dst):
        nonlocal nested_done
        seen_tmps.append(Path(src))
        if not nested_done:
            nested_done = True
            # While the first write's staging file is ready to replace, run a second write.
            mod.write_private(target, "SLEEP_ENABLED=second\n")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", overlapping_replace)
    assert mod.write_private(target, "SLEEP_ENABLED=first\n") is True
    assert len(seen_tmps) == 2
    assert seen_tmps[0] != seen_tmps[1], "concurrent writes collided on the same temp path"
    assert all(p.parent == tmp_path for p in seen_tmps)
    assert [p.name for p in tmp_path.iterdir()] == ["homehub-sleep.env"]


@pytest.mark.skipif(os.name != "posix", reason="flock serialization test runs on POSIX")
def test_tc2318_concurrent_renders_serialize_across_read_and_publish_llr1804(tmp_path):
    """M8: a second renderer waits across read+publish and never publishes a stale or truncated file."""
    import fcntl
    import time

    envf = tmp_path / "stack.env"
    envf.write_bytes(b"SLEEP_ENABLED=v1\n")
    out = tmp_path / "out"
    out.mkdir(mode=0o700)

    lock_fd = os.open(str(out), os.O_RDONLY)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        proc = subprocess.Popen(
            [sys.executable, str(RENDER), "--env-file", str(envf),
             "--out-dir", str(out), "--unit", "homehub-sleep"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        time.sleep(0.25)
        assert proc.poll() is None, "renderer did not block on the output directory lock"
        envf.write_bytes(b"SLEEP_ENABLED=v2\n")
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    stdout, stderr = proc.communicate(timeout=15)
    assert proc.returncode == 0, stderr
    rendered = (out / "homehub-sleep.env").read_text(encoding="utf-8")
    assert "SLEEP_ENABLED=v2\n" in rendered and "v1" not in rendered

    # Parallel burst: 10 renderers targeting the same directory all succeed and leave no temp files.
    procs = [
        subprocess.Popen(
            [sys.executable, str(RENDER), "--env-file", str(envf),
             "--out-dir", str(out), "--unit", "homehub-sleep"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for _ in range(10)
    ]
    for p in procs:
        _, err = p.communicate(timeout=15)
        assert p.returncode == 0, err
    assert [p.name for p in out.iterdir()] == ["homehub-sleep.env"]


def test_tc2318_windows_lock_retries_only_contention_and_surfaces_other_errors_llr1804(tmp_path, monkeypatch):
    """C7: Windows lock loop retries only lock contention and surfaces permanent OSError immediately."""
    import errno
    import importlib.util
    import types

    spec = importlib.util.spec_from_file_location("render_unit_env_win", RENDER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    out = tmp_path / "out"
    calls = []
    fake_msvcrt = types.SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0)

    def contention_then_ok(fd, mode, nbytes):
        calls.append(mode)
        if mode == fake_msvcrt.LK_NBLCK and len(calls) == 1:
            raise OSError(errno.EACCES, "locked")

    fake_msvcrt.locking = contention_then_ok
    monkeypatch.setattr(mod.os, "name", "nt")
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    with mod.render_lock(out):
        pass
    assert calls == [fake_msvcrt.LK_NBLCK, fake_msvcrt.LK_NBLCK, fake_msvcrt.LK_UNLCK]

    # Permanent OSError (EBADF) must surface immediately on the first attempt, never hang.
    perm_calls = []

    def permanent_fail(fd, mode, nbytes):
        perm_calls.append(mode)
        if len(perm_calls) > 2:
            raise RuntimeError("infinite retry loop on non-contention OSError")
        raise OSError(errno.EBADF, "bad file descriptor")

    fake_msvcrt.locking = permanent_fail
    with pytest.raises(OSError) as excinfo:
        with mod.render_lock(out):
            pass
    assert excinfo.value.errno == errno.EBADF
    assert perm_calls == [fake_msvcrt.LK_NBLCK]


@pytest.mark.skipif(os.name != "nt", reason="real Windows msvcrt cross-process lock test")
def test_tc2318_windows_real_cross_process_lock_contention_llr1804(tmp_path):
    """C7: real cross-process Windows msvcrt lock blocks renderer across read and publish."""
    import hashlib
    import msvcrt
    import tempfile
    import time

    envf = tmp_path / "stack.env"
    envf.write_bytes(b"SLEEP_ENABLED=v1\n")
    out = tmp_path / "out"
    out.mkdir()
    tag = hashlib.sha256(str(out.resolve()).encode("utf-8")).hexdigest()[:16]
    lock_path = Path(tempfile.gettempdir()) / ("homehub-unit-env-%s.lock" % tag)
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        proc = subprocess.Popen(
            [sys.executable, str(RENDER), "--env-file", str(envf),
             "--out-dir", str(out), "--unit", "homehub-sleep"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        time.sleep(0.25)
        assert proc.poll() is None, "Windows renderer did not block on held msvcrt lock"
        envf.write_bytes(b"SLEEP_ENABLED=v2\n")
    finally:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        os.close(fd)

    _, stderr = proc.communicate(timeout=15)
    assert proc.returncode == 0, stderr
    rendered = (out / "homehub-sleep.env").read_text(encoding="utf-8")
    assert "SLEEP_ENABLED=v2\n" in rendered and "v1" not in rendered


# -- TC-2319: an AI tool sees none of the service's own environment ------------

@pytest.mark.skipif(os.name != "posix", reason="the service runs on Linux")
def test_tc2319_run_session_gives_the_tool_a_fixed_minimal_environment_llr1805(tmp_path, monkeypatch):
    sys.path.insert(0, str(STACK / "ai-cli"))
    import ai_cli_service as svc
    monkeypatch.setenv("AI_USAGE_FEED_TOKEN", "feed-token-must-not-leak")
    monkeypatch.setenv("SLEEP_FEED_TOKEN", "another-token")
    monkeypatch.setenv("AI_CLI_PORT", "8791")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LANG", "C.UTF-8")
    dump = "import json, os; print(json.dumps(dict(os.environ)))"
    code, output, timed_out = svc.run_session(
        [sys.executable, "-c", dump], str(tmp_path), 20, {"CLAUDE_CODE_EFFORT_LEVEL": "low"}, "",
        bin_path="/usr/bin:/bin")
    assert code == 0 and not timed_out, output
    seen = json.loads(output.strip().splitlines()[-1])
    assert "feed-token-must-not-leak" not in output and "another-token" not in output
    assert "AI_CLI_PORT" not in seen
    assert seen["PATH"] == "/usr/bin:/bin"
    assert seen["HOME"] == str(tmp_path) and seen["LANG"] == "C.UTF-8"
    assert seen["CLAUDE_CODE_EFFORT_LEVEL"] == "low"
    assert set(seen) <= set(svc.CHILD_ENV_PASSTHROUGH) | {"PATH", "CLAUDE_CODE_EFFORT_LEVEL",
                                                            "LC_CTYPE", "PWD"}


# -- TC-2320: every place the stack .env can change renders ---------------------

@pytest.mark.parametrize("script,unit", [
    ("ai-cli/setup-ai-cli.sh", "homehub-ai-cli"),
    ("ai-usage/setup-ai-usage.sh", "homehub-ai-usage"),
    ("sleep/setup-sleep.sh", "homehub-sleep"),
    ("weight/setup-weight.sh", "homehub-weight"),
])
def test_tc2320_each_setup_script_renders_its_units_file_before_starting_it_llr1804(script, unit):
    text = (STACK / script).read_text(encoding="utf-8")
    call = text.index("render-unit-env.py")
    assert "--unit %s" % unit in text[call:call + 300]
    assert call < text.rindex("systemctl daemon-reload"), "render before the unit starts"


def test_tc2320_firstboot_renders_every_boot_and_before_devpc_wake_starts_llr1804():
    text = (STACK / "autoinstall" / "firstboot.sh").read_text(encoding="utf-8")
    call = text.index("unit-env/render-unit-env.py")
    assert call < text.index("systemctl enable --now homehub-devpc-wake.service")
    assert "homehub-unit-env.path" in text


def test_tc2320_a_changed_stack_env_rerenders_through_a_path_unit_llr1804():
    path_unit = (STACK / "unit-env" / "homehub-unit-env.path").read_text(encoding="utf-8")
    service = (STACK / "unit-env" / "homehub-unit-env.service").read_text(encoding="utf-8")
    assert "PathChanged=%s" % WHOLE_ENV in path_unit
    assert "Unit=homehub-unit-env.service" in path_unit
    assert "render-unit-env.py" in service and "Type=oneshot" in service
