"""SR-196 (IF-018): root's wake check accepts the office PC link's follow-mode sources.

The shell, following the dev PC's screens (OfficeWallNaglight C7), claims a
wake with `localPresence` (the panel's own sensors) or `devpcDisplay` (the
PC's screens awake on this connection) instead of `presence`. Root's
validate_wake (stack/autoinstall/wall/wall-local-setup.py) cross-checks each
claim against the sensor status's own reading of the same name. Everything
here is asserted against the shared contract, tests/fixtures/devpc-link-v2.json
(`wakeClaims.root`, the `root` answers of `composedWake`, `constants`), with
the REAL validate_wake loaded by SourceFileLoader:

* TC-2208 -- every `wakeClaims.root` case at the fixture's `now`; every
  `composedWake` read step with a root answer at its own `at`; a devpcDisplay
  claim from every read step is accepted exactly when that step's status is
  fresh and on; every source of `constants.wakeSources` is accepted as a shape
  and nothing else is.

The `presence`, `camera`, `bluetooth` and touch-witness claims keep their own
tests (tests/test_wall_night_sleep.py TC-1896, tests/test_wall_local_capabilities.py).

WHAT THIS DOES NOT PROVE. The claim arriving through the real root socket
from the panel shell, and the sensor service's real status carrying the two
readings, are the coordinator's live steps.

Implements tests: TC-2208.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WALL = ROOT / "stack" / "autoinstall" / "wall"
FIXTURE = json.loads((ROOT / "tests" / "fixtures" / "devpc-link-v2.json").read_text(encoding="utf-8"))
C = FIXTURE["constants"]


def load_script(name, filename):
    loader = importlib.machinery.SourceFileLoader(name, str(WALL / filename))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


SETUP = load_script("wall_local_setup_devpc_wake", "wall-local-setup.py")


def answer(params, status, now):
    """validate_wake's verdict as the fixture spells it: accept or the refusal."""
    try:
        SETUP.validate_wake(params, status, now)
    except SETUP.Refused as refused:
        return str(refused)
    return "accept"


@pytest.mark.smoke
@pytest.mark.parametrize("case", FIXTURE["wakeClaims"]["root"], ids=lambda c: c["name"])
def test_tc2208_wake_claims_root(case):
    assert answer(case["params"], case["status"], FIXTURE["wakeClaims"]["now"]) == case["result"]


READS = [step for step in FIXTURE["composedWake"]["steps"] if step.get("read")]


@pytest.mark.parametrize("step", [s for s in READS if "root" in s], ids=lambda s: str(s["at"]))
def test_tc2208_composed_wake_root_answers(step):
    assert step["claim"] is not None
    assert answer(step["claim"], {"devpcDisplay": step["devpcDisplay"]}, step["at"]) == step["root"]


@pytest.mark.parametrize("step", READS, ids=lambda s: str(s["at"]))
def test_tc2208_a_devpc_display_claim_holds_only_for_a_fresh_on(step):
    reading = step["devpcDisplay"]
    status = {"devpcDisplay": reading}
    if reading["fresh"] is True and reading["state"] == "on":
        claim = {"source": "devpcDisplay", "observedAt": reading["observedAt"], "ttlMs": reading["ttlMs"]}
        assert answer(claim, status, step["at"]) == "accept"
    else:
        claim = {"source": "devpcDisplay", "observedAt": step["at"] - 1, "ttlMs": C["displayFreshMs"]}
        assert answer(claim, status, step["at"]) == "wake-not-observed"


def test_tc2208_every_wake_source_is_a_shape_root_accepts_and_no_other():
    now = 5_000_000
    status = {"config": {"schemaVersion": 2, "cameraEnabled": False, "cameraConsentVersion": 0,
                         "bluetoothEnabled": False, "presenceFace": False, "presenceMotion": False}}
    for source in C["wakeSources"]:
        # Nothing in the status: refused as not observed, never as a bad request.
        assert answer({"source": source, "observedAt": now - 10, "ttlMs": 3000}, status, now) \
            == "wake-not-observed", source
    for source in ("devpc", "devpcdisplay", "localpresence", "touch", "devpc-link", "", None):
        assert answer({"source": source, "observedAt": now - 10, "ttlMs": 3000}, status, now) \
            == "wake-request-invalid", source


def test_tc2208_each_follow_source_reads_only_its_own_reading():
    now = 5_000_000
    positive = {"source": "presence", "state": "positive", "observedAt": now - 10, "ttlMs": 3000, "reason": None}
    on = {"state": "on", "changedAt": now - 10, "fresh": True, "observedAt": now - 10, "ttlMs": 90000}
    claim = {"observedAt": now - 10, "ttlMs": 3000}
    # localPresence is checked as presence is, but against its own key.
    assert answer(dict(claim, source="localPresence"), {"localPresence": positive}, now) == "accept"
    assert answer(dict(claim, source="localPresence"), {"presence": positive, "devpcDisplay": on}, now) \
        == "wake-not-observed"
    # devpcDisplay wants fresh exactly true and state exactly "on"; a positive
    # presence or local presence never stands in for it.
    assert answer(dict(claim, source="devpcDisplay"), {"devpcDisplay": on}, now) == "accept"
    assert answer(dict(claim, source="devpcDisplay"), {"presence": positive, "localPresence": positive}, now) \
        == "wake-not-observed"
    for broken in (dict(on, fresh=1), dict(on, state="dimmed"), dict(on, state="positive"),
                   dict(on, observedAt=now + 1), dict(on, ttlMs=0), dict(on, ttlMs=120001),
                   dict(on, observedAt=now - 90000, ttlMs=90000), dict(on, observedAt="x"), "on", None):
        assert answer(dict(claim, source="devpcDisplay"), {"devpcDisplay": broken}, now) == "wake-not-observed", broken
    # No setting is consulted: a status with no config still answers.
    assert answer(dict(claim, source="devpcDisplay"), {"devpcDisplay": on, "config": None}, now) == "accept"
