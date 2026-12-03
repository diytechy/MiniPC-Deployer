"""needrestart must never restart xrdp or xrdp-sesman (SR-015, LLR-1800, TC-2310).

WHY THIS EXISTS. Restarting xrdp-sesman orphans every live desktop session
(stack/remote-ui/90-homehub-xrdp.conf says how). The exclusion shipped on
2026-09-01 keyed override_rc on qr(^xrdp(-sesman)?$), but needrestart matches
those keys against the unit name WITH its suffix (xrdp.service), so the
pattern never matched anything: on 2026-11-15 an unattended library upgrade
restarted both units despite the file.

HOW. The snippet is evaluated by perl inside needrestart's own shape, the way
the camera snippet's tests do (tests/test_homehub_maintenance_hold.py, TC-1930):
a stock override table that already holds entries, and a unit name matched as
a regex over the service name. Needs perl, which every Ubuntu image carries.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
XRDP_CONF = REPO / "stack" / "remote-ui" / "90-homehub-xrdp.conf"

pytestmark = pytest.mark.skipif(shutil.which("perl") is None, reason="perl is absent")


def _override(conf: Path, unit: str) -> str:
    """The rc the snippet gives `unit`, or 'none', plus the table's key count."""
    program = ("use strict; use warnings; our %nrconf;"
               "%nrconf = (override_rc => { qr(^getty@.+\\.service) => 0, qr(^docker) => 0 });"
               "eval do { local(@ARGV, $/) = $ARGV[0]; <> }; die $@ if $@;"
               "my $unit = $ARGV[1]; my $rc = q(none);"
               "foreach my $re (keys %{$nrconf{override_rc}}) {"
               " if($unit =~ $re) { $rc = $nrconf{override_rc}{$re}; last; } }"
               "print qq(rc=$rc stock=) . scalar(keys %{$nrconf{override_rc}}) . qq(\n);")
    done = subprocess.run(["perl", "-e", program, str(conf), unit],
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.mark.parametrize("unit", ["xrdp.service", "xrdp-sesman.service"])
def test_xrdp_units_are_never_auto_restarted_sr015_tc2310(unit):
    assert _override(XRDP_CONF, unit) == "rc=0 stock=3"


@pytest.mark.parametrize("unit", ["xrdp-foo.service", "x-xrdp.service", "ssh.service",
                                  "homehub-desktop-session.service", "xrdp.socket"])
def test_other_units_keep_needrestarts_default_sr015_tc2310(unit):
    # none = no override matched, so needrestart's own mode decides. The key is
    # anchored at both ends: a unit that merely contains the name is not exempt.
    assert _override(XRDP_CONF, unit).startswith("rc=none"), unit


def test_xrdp_snippet_parses_and_adds_only_one_key_sr015_tc2310():
    assert subprocess.run(["perl", "-c", str(XRDP_CONF)], capture_output=True).returncode == 0
    # 2 stock + exactly one new key; it must not replace or clear the table.
    assert _override(XRDP_CONF, "docker.service") == "rc=0 stock=3"
