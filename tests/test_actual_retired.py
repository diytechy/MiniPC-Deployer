"""Actual Budget is gone from the hub's stack and its admin portal (SR-099;
LLR-1807; TC-2323, TC-2324).

WHY THIS EXISTS. The Owner retired Actual Budget on 2026-12-01 (HomeHub WI-289,
answering OI-33): Sure is the household ledger and Finance-Auditor reads Sure.
This repo's half of the retirement is to stop running Actual and stop offering
it: no container, no admin-portal tile, no Caddy site, no DNS record, no
first-boot bootstrap, no health probe, no restore default. Three things are
deliberately NOT this repo's to do and are checked so they cannot happen here:

  * the data. Actual's volume (`actual_data`) is not declared any more, so
    `docker compose down -v` can never delete it; it stays on the hub until the
    Owner has exported it and says yes to deleting it;
  * Finance-Auditor's image. Its Actual adapter and its ACTUAL_API_VERSION build
    argument live in the Finance-Auditor repo, so the build argument, pinned to
    ACTUAL_IMAGE_TAG, stays until that repo drops it;
  * the deploy, which is the Owner's.

HOW. The committed templates are read; nothing runs compose or a container.
"""
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
STACK = ROOT / "stack"
COMPOSE = STACK / "docker-compose.yml"
CADDY = STACK / "caddy" / "Caddyfile"
ENVEX = STACK / ".env.example"
FIRSTBOOT = STACK / "autoinstall" / "firstboot.sh"

pytestmark = [pytest.mark.full, pytest.mark.smoke]


def compose():
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def live(text):
    """Non-comment lines only: comments may say what was removed and why."""
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def knobs():
    return dict(re.findall(r"^([A-Z][A-Z0-9_]*)=(.*)$", ENVEX.read_text(encoding="utf-8"), re.M))


# -- TC-2323: nothing runs or offers Actual ------------------------------------

def test_tc2323_no_actual_service_and_no_actual_volume_declared_llr1807():
    c = compose()
    assert "actual" not in c["services"]
    assert "actual_data" not in c["volumes"], \
        "undeclared, `down -v` can never delete the volume the Owner has not exported yet"
    assert "finance_actual_data" not in c["volumes"]
    assert "ACTUAL_HOST" not in c["services"]["caddy"]["environment"]
    assert "actualbudget/actual-server" not in live(COMPOSE.read_text(encoding="utf-8"))


def test_tc2323_no_caddy_site_and_no_portal_tile_llr1807():
    caddy = live(CADDY.read_text(encoding="utf-8"))
    assert "actual.admin" not in caddy and "{$ACTUAL_HOST}" not in caddy and "actual:5006" not in caddy
    services = yaml.safe_load((STACK / "homepage" / "services.yaml").read_text(encoding="utf-8"))
    names = {name for group in services for entries in group.values()
             for item in entries for name in item}
    assert "Actual" not in names
    assert "actual" not in (STACK / "homepage" / "services.yaml").read_text(encoding="utf-8").lower()


def test_tc2323_no_bootstrap_probe_dns_record_or_restore_default_llr1807():
    assert not (STACK / "provision" / "provision-actual.sh").exists()
    assert "provision-actual" not in live(FIRSTBOOT.read_text(encoding="utf-8"))
    assert "ACTUAL" not in live((STACK / "provision" / "healthcheck.sh").read_text(encoding="utf-8"))
    assert "ACTUAL" not in live((STACK / "provision" / "provision-technitium.sh").read_text(encoding="utf-8"))
    restore = (STACK / "provision" / "restore-volumes.sh").read_text(encoding="utf-8")
    table = re.search(r"^DEFAULT_TABLE='([^']*)'", restore, re.M).group(1)
    assert "actual" not in table.split(" ")[0] and not [e for e in table.split() if e.startswith("actual:")]


def test_tc2323_env_example_has_no_actual_knob_but_the_auditor_build_pin_llr1807():
    k = knobs()
    for gone in ("ACTUAL_SUBDOMAIN", "ACTUAL_PORT", "FINANCE_ACTUAL_SYNC_ID", "FINANCE_ACTUAL_PASSWORD"):
        assert gone not in k, gone
    # Finance-Auditor's image still takes ACTUAL_API_VERSION until that repo drops it.
    assert re.fullmatch(r"\d+\.\d+\.\d+", k["ACTUAL_IMAGE_TAG"])
    assert '--build-arg "ACTUAL_API_VERSION=${ACTUAL_IMAGE_TAG' in \
        (ROOT / "scripts" / "ensure-local-images.sh").read_text(encoding="utf-8")


# -- TC-2324: the auditor reads Sure and waits for no Actual --------------------

def test_tc2324_the_auditor_waits_for_sure_and_the_tracker_only_llr1807():
    fa = compose()["services"]["finance-auditor"]
    assert fa["depends_on"] == {
        "sure-web": {"condition": "service_healthy", "required": False},
        "tracker": {"condition": "service_healthy"},
    }
    env = fa["environment"]
    for gone in ("ACTUAL_URL", "ACTUAL_SYNC_ID", "ACTUAL_PASSWORD"):
        assert gone not in env, gone
    assert not [v for v in fa["volumes"] if "actual" in v]


def test_tc2324_the_template_default_source_is_sure_llr1807():
    fa = compose()["services"]["finance-auditor"]
    assert fa["environment"]["DATA_SOURCE"] == "${FINANCE_DATA_SOURCE:-sure}"
    assert knobs()["FINANCE_DATA_SOURCE"] == "sure"
