#!/usr/bin/env python3
"""Run this repo's pytest suite at one check tier, with no coverage gate.

ONE RESPONSIBILITY: map a kit tier (smoke | full | release | all) to the
pytest marker expression the repo has always used, and run the suite with it.

WHY IT EXISTS. The kit's built-in `tests+coverage` step only runs from the
DevStg-Impl rung, and it adds a coverage threshold over `[paths] src`. This
repo is a config/infra repo with no product Python, so a coverage percentage
would measure the test helpers against themselves, and its tests (the shell
suites under stack/ driven from tests/test_hermetic_shell_suites.py among
them) must run at every stage, as they did under the old G1 gate. A
`docs/stack.ini` `[step:]` command cannot pick a marker per tier by itself, so
this script does it.

Contract:
  Inputs:  --tier  one of smoke | full | release | all (check.py passes {tier})
           any further arguments are passed through to pytest
  Outputs: pytest's own output
  Exit:    pytest's exit code; 2 for an unknown tier
Stdlib only (pytest itself must be importable by this interpreter).
"""
import argparse
import subprocess
import sys

# The same opt-out mapping as pytest.ini: an unmarked test runs in full and
# release, so forgetting a marker can't silently drop a test from pre-merge.
TIERS = {"smoke": "smoke", "full": "not release", "release": None, "all": None}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tier", default="full")
    args, rest = parser.parse_known_args(argv)
    if args.tier not in TIERS:
        print("unit_tests: unknown tier {!r}".format(args.tier), file=sys.stderr)
        return 2
    cmd = [sys.executable, "-m", "pytest", "-q"]
    if TIERS[args.tier]:
        cmd += ["-m", TIERS[args.tier]]
    return subprocess.call(cmd + rest)


if __name__ == "__main__":
    sys.exit(main())
