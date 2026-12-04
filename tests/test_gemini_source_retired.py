"""The Gemini CLI usage source is gone, and a hub that still names it is told so
(SR-067; LLR-1806; TC-2321, TC-2322).

WHY THIS EXISTS. The Owner ruled (D5, 2026-11-22) that the old Gemini gauge
source be switched off at once and deleted once the Antigravity rings had run a
week: Google moved the household's plan from Gemini CLI to the Antigravity CLI
on 2026-06-18. HomeHub WI-214 deleted the reader, its token keeper and its knobs.
Two things must still hold after a deletion like that:

  * a hub .env whose AI_USAGE_SOURCES still lists `gemini` is refused BY NAME,
    by the feeder and by setup-ai-usage.sh, rather than reported as an unknown
    word or silently skipped;
  * a hub that still has the old keeper's timer, unit and drop-in loses them on
    the next setup run, whatever the sources say, so every box converges.

"Gemini" also names Antigravity's Gemini POOL; that source stays and is checked
here too, so the deletion cannot have taken it with it.

HOW. The feeder is loaded by path and asked directly; setup-ai-usage.sh is run
for real against the stubbed system commands of
tests/test_ai_usage_sources_and_auth.py (`run_setup`).
"""

import importlib.util
import sys
from pathlib import Path

import pytest

from test_ai_usage_sources_and_auth import run_setup

REPO = Path(__file__).resolve().parents[1]
AI_DIR = REPO / "stack" / "ai-usage"
CLI_DIR = REPO / "stack" / "ai-cli"

_spec = importlib.util.spec_from_file_location("ai_usage_feeder_retired", AI_DIR / "ai_usage_feeder.py")
feeder = importlib.util.module_from_spec(_spec)
sys.modules["ai_usage_feeder_retired"] = feeder
_spec.loader.exec_module(feeder)

KEEPER_FILES = ("homehub-gemini-refresh.service", "homehub-gemini-refresh.timer")


# -- TC-2321: the feeder refuses the retired name and keeps Antigravity --------

@pytest.mark.parametrize("sources", ["gemini", "claude,gemini,opencode", " codex , gemini "])
def test_tc2321_a_sources_line_naming_gemini_is_refused_by_name_llr1806(sources):
    with pytest.raises(SystemExit) as refused:
        feeder.enabled_sources({"AI_USAGE_SOURCES": sources})
    message = str(refused.value)
    assert "REFUSED" in message and "gemini" in message and "retired" in message
    assert "antigravity" in message, "the refusal names what to use instead"


def test_tc2321_an_unknown_name_is_still_refused_as_unknown_llr1806():
    with pytest.raises(SystemExit) as refused:
        feeder.enabled_sources({"AI_USAGE_SOURCES": "claude,geminy"})
    assert "unknown" in str(refused.value) and "geminy" in str(refused.value)


def test_tc2321_no_reader_no_gauge_and_no_knob_is_left_llr1806():
    assert "gemini" not in feeder.SOURCE_READERS
    assert not hasattr(feeder, "read_gemini")
    assert not [s for s in feeder.GAUGE_SPECS if s.source == "gemini"]
    assert "ai-usage-gemini-daily" not in [s.key for s in feeder.GAUGE_SPECS]
    text = (AI_DIR / "ai_usage_feeder.py").read_text(encoding="utf-8")
    assert "AI_USAGE_GEMINI_" not in text
    example = (REPO / "stack" / ".env.example").read_text(encoding="utf-8")
    assert "AI_USAGE_GEMINI_" not in example


def test_tc2321_the_antigravity_source_still_reads_llr1806():
    assert feeder.SOURCE_READERS["antigravity"] is feeder.read_antigravity
    assert feeder.enabled_sources({"AI_USAGE_SOURCES": "claude,codex,antigravity,opencode"}) == [
        "claude", "codex", "antigravity", "opencode"]
    keys = {s.key for s in feeder.GAUGE_SPECS if s.source == "antigravity"}
    assert keys == {"ai-usage-antigravity-weekly", "ai-usage-antigravity-session",
                    "ai-usage-antigravity3p-weekly", "ai-usage-antigravity3p-session"}


def test_tc2321_the_keeper_and_the_gemini_cli_are_gone_from_the_tree_llr1806():
    for name in ("gemini_auth_refresh.py",) + KEEPER_FILES:
        assert not (AI_DIR / name).exists(), name
    manifest = (CLI_DIR / "ai-clis.manifest.tsv").read_text(encoding="utf-8")
    keys = [l.split("\t", 1)[0] for l in manifest.splitlines() if l and not l.startswith("#")]
    assert "gemini" not in keys and "node" not in keys and "agy" in keys
    assert "#gemini#" not in (CLI_DIR / "wrapper.template").read_text(encoding="utf-8")
    assert "--gemini" not in (CLI_DIR / "install-updater-controls.sh").read_text(
        encoding="utf-8").split("set -euo pipefail", 1)[1]


# -- TC-2322: setup refuses the name and removes an old keeper -----------------

def test_tc2322_setup_refuses_a_sources_line_naming_gemini_llr1806(tmp_path):
    done, units, calls = run_setup(tmp_path, "claude,codex,gemini,opencode")
    assert done.returncode == 2, done.stdout + done.stderr
    out = done.stdout + done.stderr
    assert "REFUSED" in out and "gemini" in out and "retired" in out
    assert not [c for c in calls if c.startswith("enable")], "a refusal installs nothing"


def test_tc2322_setup_installs_no_gemini_keeper_llr1806(tmp_path):
    done, units, calls = run_setup(tmp_path, "claude,codex,antigravity,opencode")
    assert done.returncode == 0, done.stdout + done.stderr
    for name in KEEPER_FILES:
        assert not (units / name).exists(), name
    assert not (units / "homehub-gemini-refresh.service.d").exists()
    assert not [c for c in calls if c.startswith("enable") and "gemini" in c]
    # Antigravity's collector is still installed and enabled.
    assert (units / "homehub-antigravity-usage.timer").exists()
    assert "enable --now homehub-antigravity-usage.timer" in calls


def test_tc2322_setup_removes_an_old_keeper_from_a_hub_that_has_one_llr1806(tmp_path):
    units = tmp_path / "sandbox" / "units"
    (units / "homehub-gemini-refresh.service.d").mkdir(parents=True)
    for name in KEEPER_FILES:
        (units / name).write_text("[Unit]\n# OLD\n", encoding="utf-8")
    (units / "homehub-gemini-refresh.service.d" / "10-account.conf").write_text(
        "[Service]\nUser=homehub-ai\n", encoding="utf-8")
    done, units, calls = run_setup(tmp_path, "claude,codex,opencode")
    assert done.returncode == 0, done.stdout + done.stderr
    for name in KEEPER_FILES:
        assert not (units / name).exists(), name
    assert not (units / "homehub-gemini-refresh.service.d").exists()
    assert "disable --now homehub-gemini-refresh.timer" in calls
