"""SR-082: the running audio readers are restarted after every resume.

Verifies: TC-2388.

On 2026-11-25 three of the panel's audio readers hung around one suspend and
resume; the S/PDIF alsaloop had been relaunched a second after it and spun for
hours. wall-audio-readers-resume.service runs after every resume, after
wall-audio-resume.service has decided which legs run, waits for udev and a short
settle, and `try-restart`s the readers that are RUNNING -- so a stopped leg
stays stopped and wall-amp-trigger, which wall-sleep.sh owns across a suspend,
is never touched.

What this cannot show: that the panel's adapters are back within the settle,
or that a restart cures what hung on 2026-11-25. Those need a real suspend and
resume on the panel.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WALL = ROOT / "stack" / "autoinstall" / "wall"
UNIT = WALL / "wall-audio-readers-resume.service"
SCRIPT = WALL / "wall-audio-readers-resume.sh"
FIRSTBOOT = WALL / "wall-firstboot.sh"
SLEEP_TARGETS = ("suspend.target", "hibernate.target", "hybrid-sleep.target",
                 "suspend-then-hibernate.target")


def _readers():
    text = SCRIPT.read_text(encoding="utf-8")
    block = re.search(r'^READERS="([^"]*)"', text, re.M | re.S)
    assert block, "the script's READERS list moved; update this test"
    return block.group(1).split()


def _section(text, name):
    part = text.split("[%s]" % name, 1)[1]
    return part.split("\n[", 1)[0]


def test_the_unit_runs_on_every_resume_after_the_switch_reassert_tc2388():
    text = UNIT.read_text(encoding="utf-8")
    unit, service, install = (_section(text, n) for n in ("Unit", "Service", "Install"))
    for target in SLEEP_TARGETS:
        assert target in install, target
        assert re.search(r"^After=.*\b%s\b" % re.escape(target), unit, re.M), target
    assert re.search(r"^After=.*\bwall-audio-resume\.service\b", unit, re.M)
    assert "Type=oneshot" in service
    assert "RemainAfterExit" not in service, "every resume must run it again"
    assert "ExecStart=/usr/local/lib/wall-panel/wall-audio-readers-resume.sh" in service
    # wall.env holds secrets this unit has no use for.
    assert "wall.env" not in "\n".join(l for l in text.splitlines()
                                       if not l.lstrip().startswith("#"))


def test_it_try_restarts_and_never_names_the_amplifier_detector_tc2388():
    text = SCRIPT.read_text(encoding="utf-8")
    code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    assert '"$SYSTEMCTL" try-restart' in code
    assert re.search(r'"\$SYSTEMCTL" (restart|start|stop)\b', code) is None
    readers = _readers()
    for excluded in ("wall-amp-trigger.service", "wall-bt-call.service",
                     "wall-meeting-recorder.service"):
        assert excluded not in readers, excluded
    for unit in readers:
        assert (WALL / unit).is_file(), "%s is not a unit in the payload" % unit


def test_every_capture_or_loopback_reader_is_covered_tc2388():
    """Derived, so a new reader cannot be added without a decision here."""
    holders = set()
    for path in WALL.glob("*.service"):
        body = "\n".join(l for l in path.read_text(encoding="utf-8").splitlines()
                         if not l.lstrip().startswith("#"))
        if re.search(r"wall-alsaloop-guard\.py|panel-bus-visualizer\.py|"
                     r"/wall-audio-aec\b|panel-amp-trigger\.py|wall-bt-call\.py|"
                     r"wall-meeting-recorder\.py", body):
            holders.add(path.name)
    left_out = {"wall-amp-trigger.service", "wall-bt-call.service",
                "wall-meeting-recorder.service"}
    assert holders - left_out == set(_readers())


def test_firstboot_installs_and_enables_it_tc2388():
    text = FIRSTBOOT.read_text(encoding="utf-8")
    install_loops = [l for l in text.splitlines() if l.startswith("for _") and "; do" in l]
    assert any("wall-audio-readers-resume.sh" in l and "wall_capture.py" in l
               for l in install_loops), "the script is not in the payload install loop"
    assert any("wall-audio-readers-resume.service" in l and "wall-audio-resume.service" in l
               for l in install_loops), "the unit is not in the unit install loop"
    enable = re.search(r'enable_unit "SR-082:[^"]*" \\\n\s+wall-audio-readers-resume\.service',
                       text)
    assert enable, "firstboot does not enable it through the enable helper"


# ── the script itself, against a fake systemctl ────────────────────────────

pytestmark_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _run(tmp_path, active, restart_rc=0, settle=None):
    """Run the real script with recording stand-ins for systemctl, udevadm and sleep."""
    calls = tmp_path / "calls"
    calls.write_text("", encoding="utf-8")
    fake = tmp_path / "systemctl"
    fake.write_text(
        "#!/bin/bash\n"
        'echo "systemctl $*" >> %s\n'
        'if [ "$1" = is-active ]; then\n'
        '  case " %s " in *" $3 "*) exit 0 ;; *) exit 3 ;; esac\n'
        "fi\n"
        'if [ "$1" = try-restart ]; then exit %d; fi\n'
        "exit 0\n" % (calls, " ".join(active), restart_rc), encoding="utf-8")
    for name in ("udevadm", "sleep"):
        stub = tmp_path / name
        stub.write_text('#!/bin/bash\necho "%s $*" >> %s\n' % (name, calls), encoding="utf-8")
    for stub in ("systemctl", "udevadm", "sleep"):
        os.chmod(tmp_path / stub, 0o755)
    env = dict(os.environ, SYSTEMCTL=str(fake), UDEVADM=str(tmp_path / "udevadm"),
               SLEEP=str(tmp_path / "sleep"))
    env.pop("WALL_AUDIO_RESUME_SETTLE_SECONDS", None)
    if settle is not None:
        env["WALL_AUDIO_RESUME_SETTLE_SECONDS"] = settle
    res = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)
    return res, calls.read_text(encoding="utf-8").splitlines()


@pytestmark_bash
def test_only_running_readers_are_restarted_in_one_call_tc2388(tmp_path):
    active = ["wall-spdif-in.service", "wall-audio-aec.service", "wall-amp-trigger.service"]
    res, calls = _run(tmp_path, active)
    assert res.returncode == 0, res.stdout + res.stderr
    restarts = [c for c in calls if c.startswith("systemctl try-restart")]
    assert restarts == ["systemctl try-restart wall-spdif-in.service wall-audio-aec.service"]
    # udev first, then the settle, then the restart.
    assert calls.index("udevadm settle --timeout=10") < calls.index("sleep 3") \
        < calls.index(restarts[0])
    assert res.stdout.strip() == ("wall-audio-readers-resume: after resume: restarted "
                                  "wall-spdif-in.service wall-audio-aec.service")


@pytestmark_bash
def test_nothing_running_restarts_nothing_tc2388(tmp_path):
    res, calls = _run(tmp_path, [])
    assert res.returncode == 0
    assert not [c for c in calls if "try-restart" in c]
    assert "nothing restarted" in res.stdout


@pytestmark_bash
def test_a_failed_restart_is_a_failed_unit_tc2388(tmp_path):
    res, _ = _run(tmp_path, ["wall-line-in.service"], restart_rc=1)
    assert res.returncode == 1
    assert "WARNING" in res.stdout and "wall-line-in.service" in res.stdout


@pytestmark_bash
@pytest.mark.parametrize("value, waited", [("0", None), ("10", "sleep 10"),
                                           ("31", "sleep 3"), ("abc", "sleep 3"),
                                           ("", "sleep 3")])
def test_the_settle_is_bounded_tc2388(tmp_path, value, waited):
    res, calls = _run(tmp_path, [], settle=value)
    sleeps = [c for c in calls if c.startswith("sleep")]
    assert sleeps == ([waited] if waited else [])
    assert res.returncode == 0
