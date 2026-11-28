# ai-template upgrade to `ae0d328` (2026-11-28)

The Owner asked for every MiniPC-Deployer branch to be pulled into
`claude_online`, so everything deploys together, and for that branch to carry
the full ai-template upgrade, ready for a pull request to `main`. Bootstrap was
run from ai-template `ae0d328` (2026-11-24) over a repo last re-synced from
`605252d` (2026-07-03), and the registries were converted to the kit's TOML
carriers. Apart from the test and doc changes listed below, no deployed
behaviour changed.

Open items and planned work stay in HomeHub's work ledger. The kit's
coordinator and work-item layers were installed by bootstrap but are not used
here.

## Branches merged first

- `media-arr-frigate-recovery-2026-11-28` and `antigravity-pools-2026-11-28`
  were merged into `claude_online` before the upgrade.
- `msp430-amplifier-trigger` was not merged. It conflicts in 14 files with the
  LCUS-2 relay daemon, and SN-020 says the MSP430 implementation stays on its
  own preservation branch. The Owner later ruled it stale: it is to be kept
  as the tag `archive/msp430-amplifier-trigger` and the branch removed.

## What moved

- **Registries.** SN, SR, LLR, TC and interfaces moved from CSV/Markdown to
  TOML (`docs/requirements/*.toml`, `docs/test/test-cases.toml`).
  `docs/id-watermark` records the highest id per kind.
  - Kept: 43 needs, 176 SRs, 648 LLRs, 932 TCs, 55 interfaces.
  - Deleted: the two `Retired` LLRs (LLR-1384, LLR-1688), the four `Retired`
    TCs (TC-1579, TC-1965, TC-1966, TC-1968), and the template's `LLR-000` and
    `TC-000` example rows. Git history keeps them.
- **Status words.** The kit allows only `Drafted`, `Accepted` and `Founded`.
  Every SR, LLR, TC and interface is now `Drafted`:

  | Registry | Old status words |
  |---|---|
  | SR | Implemented 93, Draft 80, Planned 3 |
  | LLR | Implemented 473, Draft 161, Planned 15 |
  | TC | Implemented 446, Pass 206, Draft 264, Planned 16, Fail 1 |
  | IF | Implemented 31, Draft 22, Active 1, Partial 1 |

  "Implemented" and "Pass" said the code and test existed. Under the kit that
  is evidence, not a status, so nothing was lost by the rename. The repo is at
  stage `DevStg-Reqs` until the Owner accepts rows.
- **Stakeholder needs.** The 43 core needs keep their ids and are `Accepted`
  (the kit converter's rule for a core-needs row): 13 Must, 26 Should, 4 Could.
  The edge-case table, whose rows cite core needs rather than define new ones,
  and the id-reservations table are kept verbatim as comments in
  `stakeholder-needs.toml`.
- **SR phase labels.** The old `Phase` cells held work-package labels such as
  "G3" or "WI-10.5". The kit reads a digit-bearing phase as a delivery phase,
  which would have demanded a phase on every row. The 69 labels are kept as a
  comment above each row (`# work package (...): <label>`).
- **SR rationale citations.** The kit refuses work-item ids in a rationale.
  Four were reworded to keep the argument: `(D2/WI-10.5)` became `(D2)`,
  `(D1/WI-10.4)` became `(D1)`, "WI-4.12 author-metadata lesson" became "the
  author-metadata lesson", and `(WI-10.13, WSL2 + docker-ce)` became
  `(WSL2 + docker-ce)`.
- **Interfaces.** The kit requires each interface to name an owning component
  and its far side. One `Drafted` component, **CMP-001 MiniPC-Deployer**, was
  added (`components.toml`) as an agent proposal.
  - Owners were seeded from the old Direction cell: the 30 `Provides` rows are
    owned by CMP-001, the 25 `Consumes` rows by the external party.
  - The 19 external parties are declared in the registry header. IF-075 has two
    consumers (OtterTube and HomeHub).
  - Channels were judged from each row's contract text: 30 `bytes` (network
    protocols and sockets, which the kit's closed channel list has no word for),
    24 `file`, 1 `cli` (IF-093).
  - The old Contract text sits in each row's `notes`. SRs that named an
    interface in `SR-Refs` now name it in their own `constrains` cell.
  - `docs/interfaces.md`'s generated index now shows owner, far side, channel
    and the constraining SRs.
- **TC pair rule.** The kit now requires a TC that cites an SR and an LLR to
  cite one of that LLR's parent SRs. Fourteen TCs gained SRs in `verifies` (no
  SR was removed):

  | TC | SRs added |
  |---|---|
  | TC-1170 | SR-072 |
  | TC-1173 | SR-072 |
  | TC-1175 | SR-071 |
  | TC-1283 | SR-085, SR-087, SR-089 |
  | TC-1321 | SR-094 |
  | TC-1375 | SR-104 |
  | TC-1392 | SR-106 |
  | TC-1403 | SR-108 |
  | TC-1440 | SR-113 |
  | TC-1772 | SR-157 |
  | TC-1809 | SR-168, SR-169 |
  | TC-1832 | SR-173 |
  | TC-1843 | SR-170 |
  | TC-1969 | SR-190 |

- **Process files.** `docs/process.md`, `docs/process-options.md`, the
  launchers, hooks, `pytest.ini`, `.gitattributes`, CI and the kit's checker
  scripts were regenerated from the kit. MPD's own pieces were put back: the
  binary-fixture lines in `.gitattributes`, and the CI step that installs the
  POSIX tools the hermetic shell suites need. AGENTS.md was not regenerated;
  its gate wording now describes stages.
- **The kit's agent-loop launchers** (`agent-resume.*`) were left out. They
  carry the `--dangerously-*` permission-bypass flag in a commented slot, which this
  repo's SR-019 test refuses anywhere in the tree, and the repo does not run
  the kit's agent loop. The kit's `scripts/agent_common.py` prints that flag in
  one help message; the test now allows that one file, with the reason written
  beside the allowance.
- **Checks.** `docs/process.toml` holds the policy (trunk `main`);
  `docs/stack.ini` holds the toolchain. MPD's three steps run at every stage,
  as they ran from G1 before: `config-validate` (`validate_config.py`),
  `unit-tests` (the pytest suite at the run's tier, through the new
  `scripts/unit_tests.py`, with no coverage gate) and `if-index`. The repo
  still has no format, lint or coverage gate; `stack.ini` says so in place of
  the kit's ruff defaults.
- **Gate -> stage.** `docs/gate` is gone; `docs/stage` is derived by
  `scripts/derive_stage.py`.
- **Architecture.** The runtime-flows section moved to
  [runtime-flows.md](../runtime-flows.md); `architecture.md` keeps the design.
- **Code and tests that read the old registries.**
  `scripts/gen_if_index.py` and its test read `interfaces.toml`;
  `tests/test_sure_stack.py` reads SR-063 from the TOML registry;
  `tests/test_finance_auditor_dependencies.py` reads the Finance-Auditor flow
  from `runtime-flows.md`.
- **Privacy floor.** The kit's always-on secrets scan flagged four fake test
  canaries (a GitHub-token-shaped string, two `sk-ant-` canaries and an SSH key
  header in a redaction test). Each line now carries `privacy-ok` with the
  reason. No real secret was found.
- **`docs/kit-license` was left out.** Bootstrap writes the kit's Apache-2.0
  text with its attribution notice, and that notice names the kit's copyright
  holder, who is also this repo's Owner. SN-007 says the Owner's name is never
  committed to this public repo, so the file is not added. The kit scripts were
  already here without it. Adding it is the Owner's call.
- **Docs.** Links to the old `.csv`/`.md` registries point to the TOML files.
  The README gained a "What it must do" list citing each Must/Should need,
  which the kit's doc check requires.

## Known and left as they were

- SR-033 cites WSN-062 and WSN-063, which are OfficeWallNaglight's needs. The
  traceability check reports both as orphans, as it did before the upgrade.
- Ten links in AGENTS.md, status.md and older docs point into a sibling
  `../HomeHub` checkout. They resolve when HomeHub sits beside this repo and
  fail in a single-repo checkout, as before.
- A few LLR cells hold mis-encoded dashes (`â€”`) carried over from the CSV.
- `docs/status.md` runs far past the kit's 120-line budget; the check warns.

## Awaiting the Owner

- Accepting CMP-001 and the interface owners, far sides and channels above.
- Accepting the SR, LLR and TC rows (all `Drafted`).
- The README needs list, which summarises the needs in shorter words.
- Whether to add `docs/kit-license`, which would put the Owner's name in this
  public repo.

## Checks actually run (Linux cloud session)

See the commit that adds this record for the exact results of
`scripts/check.py`, `trace.py --strict` and `pytest`.
