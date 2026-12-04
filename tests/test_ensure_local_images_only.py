"""Every sibling-built image carries its source stamp, and one image can be
rebuilt alone (SR-006; LLR-1803; TC-2313, TC-2314, TC-2315).

WHY THIS EXISTS. scripts/ensure-local-images.sh labels each image it builds
from a sibling checkout `homehub.source.revision=<sha>[+dirty]`, so that
vmtest/export-images.sh can tell a current `*:local` build from a stale one.
The tracker image deployed on 2026-11-09 carried no label at all: the deploy
followed a plain `docker build -t naglight:local` recipe, which several docs
still printed, and the resolver could not build the tracker alone (it had only
`--only-filebackup`), so the plain command was the easy one. Its public-image
arm stamps nothing either, silently.

HOW. A stub `docker` on PATH records every call and keeps the label each build
was given, so `docker image inspect --format` answers with what the build
wrote (or with an override, to play a build whose label went missing). The
sibling checkouts are throwaway directories; NagLight's is a real git repo so
its stamp is a real commit.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RESOLVER = ROOT / "scripts" / "ensure-local-images.sh"
LABEL = "homehub.source.revision"

DOCKER = r"""#!/usr/bin/env bash
# Stub docker. Log every call; remember each build's source label per ref.
d="$STUB_DIR"
printf '%s\n' "$*" >> "$d/calls"
if [ "$1" = image ] && [ "$2" = inspect ]; then
  if [ "$3" = --format ]; then
    ref="$5"
    if [ -n "${STUB_LABEL_OVERRIDE+x}" ]; then printf '%s\n' "$STUB_LABEL_OVERRIDE"; exit 0; fi
    f="$d/label.$(printf '%s' "$ref" | tr '/:' '__')"
    [ -f "$f" ] && cat "$f" || printf '<no value>\n'
    exit 0
  fi
  # Presence: nothing is present unless listed.
  grep -qxF "$3" "$d/present" 2>/dev/null && exit 0 || exit 1
fi
if [ "$1" = build ]; then
  shift; ref=""; label=""
  while [ $# -gt 0 ]; do
    case "$1" in
      -t) ref="$2"; shift 2 ;;
      --label) case "$2" in homehub.source.revision=*) label="${2#*=}" ;; esac; shift 2 ;;
      *) shift ;;
    esac
  done
  printf '%s\n' "$label" > "$d/label.$(printf '%s' "$ref" | tr '/:' '__')"
  exit 0
fi
exit 0
"""


def _w(path, text):
    path.write_bytes(text.encode("utf-8"))


def _px(path):
    text = Path(path).as_posix()
    if len(text) > 2 and text[1] == ":":
        text = "/" + text[0].lower() + text[2:]
    return text


def _bash():
    exe = shutil.which("bash")
    if not exe:
        pytest.skip("bash not available")
    return exe


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    "-c", "init.defaultBranch=main", *args], cwd=cwd, check=True,
                   capture_output=True)


def _siblings(tmp_path, git_repos=("NagLight",)):
    root = tmp_path / "siblings"
    for name in ("NagLight", "Finance-Auditor", "FileBackup", "FinnsGame/server"):
        (root / name).mkdir(parents=True, exist_ok=True)
        _w(root / name / "Dockerfile", "FROM scratch\n")
    for name in git_repos:
        _git(root / name, "init", "-q")
        _git(root / name, "add", "-A")
        _git(root / name, "commit", "-q", "-m", "fixture")
    return root


def _setup(tmp_path, git_repos=("NagLight",), env_extra=None, env_text="", drop=()):
    """The stub, the env file and the siblings; returns the resolver's environment."""
    if shutil.which("git") is None:
        pytest.skip("git not available")
    stub = tmp_path / "stub"
    stub.mkdir(exist_ok=True)
    _w(stub / "docker", DOCKER)
    (stub / "docker").chmod(0o755)
    envfile = tmp_path / "env"
    _w(envfile, "ACTUAL_IMAGE_TAG=26.1.0\nCOMPOSE_PROFILES=\n" + env_text)
    root = _siblings(tmp_path, git_repos)
    for name in drop:
        shutil.rmtree(root / name)
    env = dict(os.environ, PATH=f"{_px(stub)}:{os.environ['PATH']}", STUB_DIR=_px(stub),
               ENV_FILE=_px(envfile), SIBLING_ROOT=_px(root))
    env.pop("TRACKER_PUBLIC_IMAGE", None)
    env.pop("FILEBACKUP_IMAGE_TAG", None)
    env.update(env_extra or {})
    return env


def _invoke(tmp_path, env, *args):
    proc = subprocess.run([_bash(), _px(RESOLVER), *args], env=env, capture_output=True, text=True)
    calls_file = tmp_path / "stub" / "calls"
    calls = calls_file.read_text().splitlines() if calls_file.exists() else []
    return proc, calls


def _run(tmp_path, *args, **setup):
    return _invoke(tmp_path, _setup(tmp_path, **setup), *args)


def _builds(calls):
    return [c.split(" -t ", 1)[1].split()[0] for c in calls if c.startswith("build ")]


def _text(proc):
    return proc.stderr + proc.stdout


# -- TC-2313: --only builds one image, stamped; the alias; an unknown name ----

def test_tc2313_only_naglight_builds_that_image_alone_with_its_stamp_llr1803(tmp_path):
    proc, calls = _run(tmp_path, "--rebuild", "--only", "naglight")
    assert proc.returncode == 0, _text(proc)
    assert _builds(calls) == ["naglight:local"]
    build = next(c for c in calls if c.startswith("build "))
    rev = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tmp_path / "siblings" / "NagLight",
                         capture_output=True, text=True, check=True).stdout.strip()
    assert f"--label {LABEL}={rev}" in build and "+dirty" not in build
    # The read-back is a real inspect of the built ref, not the build's exit code.
    assert any(c.startswith("image inspect --format") and c.endswith("naglight:local") for c in calls)
    assert "verified" in _text(proc) and rev[:12] in _text(proc)


def test_tc2313_only_takes_the_equals_form_too_llr1803(tmp_path):
    proc, calls = _run(tmp_path, "--rebuild", "--only=naglight")
    assert proc.returncode == 0, _text(proc)
    assert _builds(calls) == ["naglight:local"]


def test_tc2313_only_filebackup_is_still_the_filebackup_build_alone_llr1803(tmp_path):
    proc, calls = _run(tmp_path, "--rebuild", "--only-filebackup",
                       git_repos=("NagLight", "FileBackup"),
                       env_extra={"FILEBACKUP_IMAGE_TAG": "fae17c1"})
    assert proc.returncode == 0, _text(proc)
    assert _builds(calls) == ["filebackup:fae17c1"]
    build = next(c for c in calls if c.startswith("build "))
    assert "homehub.filebackup.contract=" in build and f"{LABEL}=" in build


def test_tc2313_only_finance_auditor_keeps_its_build_arg_llr1803(tmp_path):
    proc, calls = _run(tmp_path, "--rebuild", "--only", "finance-auditor",
                       git_repos=("Finance-Auditor",))
    assert proc.returncode == 0, _text(proc)
    assert _builds(calls) == ["finance-auditor:local"]
    assert "ACTUAL_API_VERSION=26.1.0" in next(c for c in calls if c.startswith("build "))


def test_tc2313_only_the_relay_builds_it_even_with_its_knob_off_llr1803(tmp_path):
    # Naming it is the request; the knob guards the unattended full run only.
    proc, calls = _run(tmp_path, "--rebuild", "--only", "gunmaster3-relay",
                       git_repos=("FinnsGame",))
    assert proc.returncode == 0, _text(proc)
    assert _builds(calls) == ["gunmaster3-relay:local"]


@pytest.mark.parametrize("name", ["nagligh", "caddy-cloudflare", "sure", ""])
def test_tc2313_an_unknown_only_name_exits_2_and_builds_nothing_llr1803(tmp_path, name):
    proc, calls = _run(tmp_path, "--rebuild", "--only", name)
    assert proc.returncode == 2, _text(proc)
    assert "--only" in _text(proc) and "naglight" in _text(proc)
    assert _builds(calls) == []


def test_tc2313_only_without_a_name_exits_2_llr1803(tmp_path):
    proc, calls = _run(tmp_path, "--rebuild", "--only")
    assert proc.returncode == 2, _text(proc)
    assert _builds(calls) == []


def test_tc2313_the_usage_header_documents_only_llr1803():
    head = RESOLVER.read_text(encoding="utf-8").split("set -euo pipefail", 1)[0]
    assert "--only naglight" in head and "--only-filebackup" in head


# -- TC-2314: the stamp is read back; the public arm says it has none ---------

@pytest.mark.parametrize("readback", ["", "<no value>", "unknown", "unknown+dirty"])
def test_tc2314_a_build_whose_label_reads_back_empty_or_unknown_fails_llr1803(tmp_path, readback):
    proc, calls = _run(tmp_path, "--rebuild", "--only", "naglight",
                       env_extra={"STUB_LABEL_OVERRIDE": readback})
    assert proc.returncode != 0, _text(proc)
    assert LABEL in _text(proc) and "naglight:local" in _text(proc)


def test_tc2314_a_sibling_that_is_not_a_checkout_fails_rather_than_stamping_unknown_llr1803(tmp_path):
    proc, calls = _run(tmp_path, "--rebuild", "--only", "naglight", git_repos=())
    assert proc.returncode != 0, _text(proc)
    assert "unknown" in _text(proc) and LABEL in _text(proc)


def test_tc2314_a_dirty_build_is_stamped_dirty_and_says_so_llr1803(tmp_path):
    env = _setup(tmp_path)
    _w(tmp_path / "siblings" / "NagLight" / "Dockerfile", "FROM scratch\nRUN true\n")
    proc, calls = _invoke(tmp_path, env, "--rebuild", "--only", "naglight")
    assert proc.returncode == 0, _text(proc)
    assert "+dirty" in next(c for c in calls if c.startswith("build "))
    assert "+dirty" in _text(proc)


def test_tc2314_the_public_arm_logs_that_the_image_carries_no_stamp_llr1803(tmp_path):
    proc, calls = _run(tmp_path, "--rebuild", "--only", "naglight", git_repos=(),
                       drop=("NagLight",),
                       env_text="TRACKER_PUBLIC_IMAGE=registry.example.invalid/naglight:1\n")
    assert proc.returncode == 0, _text(proc)
    assert "public fallback" in _text(proc)
    assert "NO source stamp" in _text(proc) and LABEL in _text(proc)
    assert any(c.startswith("pull ") for c in calls) and _builds(calls) == []


# -- TC-2315: no doc still prints the unlabelled tracker build ----------------

def test_tc2315_no_tracked_markdown_prints_the_plain_tracker_build_llr1803():
    if shutil.which("git") is None:
        pytest.skip("git not available")
    # safe.directory: the checkout may belong to another account than the tester.
    tracked = subprocess.run(["git", "-c", f"safe.directory={ROOT.as_posix()}", "ls-files", "*.md"],
                             cwd=ROOT, capture_output=True, text=True, check=True).stdout.splitlines()
    assert tracked, "git listed no Markdown files"
    offenders = []
    for rel in tracked:
        if rel.startswith("docs/archive/"):
            continue
        text = (ROOT / rel).read_text(encoding="utf-8", errors="replace")
        if "docker build -t naglight:" in text:
            offenders.append(rel)
    assert offenders == []


def test_tc2315_the_shell_and_config_comments_point_at_the_stamped_build_too_llr1803():
    for rel in ("vmtest/export-images.sh", "sim/run-sim.sh", "stack/.env.example",
                "stack/docker-compose.yml", "stack/tracker/Dockerfile.deprecated"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "docker build -t naglight:" not in text, rel
