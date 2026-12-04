# AGENTS.md — Agent & Contributor Guide

> **Current follow-up:** the panel item ledger is [panel findings](../HomeHub/docs/PANEL_CURRENT_2026-09-13.md),
> and what is still unfinished out of the archived handoffs is [FOLLOWUPS.md](../HomeHub/FOLLOWUPS.md).
> Read both first. Archived handoffs and dated plans are evidence, not
> instructions. All standing operating rules below remain in force.
> Open items and planned work for this repo are kept in HomeHub's work ledger
> (`docs/requirements/open-items.toml` there), not in this repo.

<!-- BEGIN shared-rules -->
## Shared rules for every household repo

<!-- Copied from HomeHub docs/AGENT_SHARED_RULES.md by
scripts/registry/sync_agent_rules.py. Change the rules there, not here. -->

These rules are the same in every repo the Owner keeps, so a session started
from any repo's top folder works the same way and points back to HomeHub, the
household's private coordination repo. On branches, where work is tracked,
tests and review, this section wins over anything older elsewhere in this
guide; in a fork, the upstream's guidance still governs code style and
contributions.

**This repo:** MiniPC-Deployer. Open items: HomeHub's work ledger. Requirement spine: README -> SN -> SR -> TC. Development branch: `IceDrive-DesktopDirection`.

### Branches

- **The development branch** is `dev`, or the branch this repo's line above
  names. If the checked-out branch is not the development branch and is ahead
  of it, treat the checked-out branch as the working integration branch.
  Feature branches are optional; work comes back to the development branch.
- **Cloud sessions** (Claude Code on the web, Claude Duet, and other
  providers' hosted agents) work on their provider's online branch,
  `<provider>_online` (`claude_online` for Claude). Before starting, merge any
  changes from the development branch into it. Commit there and push the
  online branch, so the work is reachable away from the Owner's computer.
  Never push the development branch or `main`, and open no pull request unless
  the Owner asks.
- **Local sessions** (on the Owner's own computer) work on the development
  branch and merge `main` into it when `main` has something new. When an
  online branch holds changes the development branch does not have yet, ask
  the Owner whether to take them before merging. Local sessions commit; the
  Owner pushes.

### Where the work is tracked

- **Open items and planned work live in HomeHub:** Owner decisions in
  `docs/requirements/open-items.toml`, and every other item as one file in
  `docs/work/`. HomeHub is the one list of what is still queued, so a repo
  keeps no TODO list, backlog or open-items file of its own. File new work
  there by HomeHub's AGENTS.md; a session that cannot reach HomeHub names the
  item in its report so a HomeHub session files it.
- **The exceptions** are the repos whose row in HomeHub's
  `docs/requirements/objectives.toml` says `ledger = "own"`. They keep their
  own ledger, and HomeHub links to it.
- **The objective** each repo serves is in its README under the `vision`
  anchor (forks excepted), and HomeHub's objectives registry links there.

### Requirements and tests

- **The spine is the source of truth, not the tests.** A repo with a
  requirement spine keeps it current as the ai-template kit describes
  (`project-trajectory/PROCESS.md`): change the requirement first, then the
  code and the tests that trace to it.
- **Tests follow the user.** Test cases check what the user expects: walk
  through the app as a user would, through its failure modes, and verify the
  core behaviour. Low-level unit tests are welcome where they catch small
  defects, but the user's path comes first.
- **Tests can go.** Delete or refactor test cases whenever that helps
  long-term maintenance, as long as every requirement stays covered.

### Review

- **Every change gets a cross-family review** before it is pushed or handed
  over: a CLI agent of a different model family from the author, at low
  effort: Claude (Opus 5.5), agy (Neon) or Codex (Sol 6.2), whichever is
  available. Record the reviewer and what changed because of the review in the
  commit message or the repo's status log. If no other family is available,
  say so and record which review ran instead.
<!-- END shared-rules -->

**What this file does:** the standing brief for any agent or human working in
this repo — *how we build here*, so quality doesn't depend on who (or which
model) shows up. It is loaded every session: keep it short and current.
Project facts live in `docs/`; this file points at them. `CLAUDE.md` and
`GEMINI.md` are pointer stubs back here; keep content out of them.

---

## Repo rules (read before your first commit)

- **Integration branch: `IceDrive-DesktopDirection`.** `main` is hundreds of
  commits behind; never build from it. Cut a feature branch from the
  integration branch, merge it back `--no-ff` before any image build, and
  build only from the integration branch.
- **Local sessions commit; the Owner pushes.** A cloud session pushes only its online branch (see Shared rules above); push nothing else.
- **This repo is PUBLIC.** No household value may enter it: no IPs, MACs,
  emails, names, PINs, serials or secrets. Real values live in the private
  HomeHub repo's deploy config and are materialised at build time. The
  identity-scanning privacy gate exists only in HomeHub; this repo's
  `.githooks/pre-commit` is the kit floor with no privacy scan, so the check
  is yours.
- **Shared operating rules** (line endings, verify the artifact not the exit
  code, the paired release lane) are owned by `../HomeHub/AGENTS.md`.

---

## Project

- **What this is / one-line purpose:** the deploy repo for the headless AWOW
  AK41 always-on homelab box — compose stack (DNS/proxy/tracker/budget/backup +
  an off-by-default tier-2 catalog), Ubuntu autoinstall image, provisioning.
  **Config only**; app code lives in sibling repos.
- **Primary users & their expertise level:** the Owner (expert homelab operator);
  public-repo visitors who run the sim (Docker basics).
- **Stack & layout:** bash + YAML/Caddyfile config. `stack/` = the deploy unit;
  `sim/` = V1 full-stack sim (all fixtures fictional); `vmtest/` = V3 Hyper-V
  boot; `scripts/` = check harness (python) + image resolver; `docs/` = spine.
- **How to run the app / pipeline:** no app — `sim/run-sim.sh` +
  `sim/validate-sim.sh` for the virtual stack; `python scripts/check.py` is the
  gate bar; real deploy per `stack/README.md`.
- **Non-goals (explicitly out of scope):** app code (NagLight/Finance-Auditor);
  a container registry / CI publishing (Q10.2); the secret-handoff tooling
  (WI-10.3, ratified 2026-07-25, built in HomeHub `scripts/deploy/`).
- **Sibling/linked projects:** NagLight, Finance-Auditor (both private),
  OfficeWallNaglight (the panel app), HomeHub (deploy config, secret
  materialisation, the pathing SSOT, the cross-repo trackers) — contracts in
  [docs/interfaces.md](docs/interfaces.md) + `docs/requirements/interfaces.toml`.

---

## How we work here (the process)

This repo follows a **gated, requirement-traced process** — read
[docs/process.md](docs/process.md) once; it is the source of truth for roles,
stages, and the ID scheme. The short version an agent needs every session:

- **One driver wears role "hats" in sequence** (Stakeholder → UX/Docs → System
  Engineer → Software Engineer → Test Engineer). Spawn subagents deliberately
  (process.md §6): an independent reviewer for high-risk pre-gate audits; step
  mechanical subtasks down a tier; give bulk content a fresh-context peer.
- **Everything traces:** `SN → SR → LLR → TC`. Intent lives once, as an id;
  children link to it. The matrix is generated (`scripts/trace.py`) and must
  report **0 orphans** before a stage advances.
- **Write the test first (TDD).** A requirement's test case is a *failing*
  test before the code that satisfies it: red → green → refactor. This is *how*
  code gets written — within the traceability spine, not instead of it.
- **Nothing is accepted without the Owner.** Since the 2026-11-28 ai-template
  upgrade the repo moves through the kit's stages (`DevStg-Needs` →
  `DevStg-Boundary` → `DevStg-Reqs` → … → `DevStg-Release`). `docs/stage` is
  derived from the registries' `Drafted`/`Accepted` states by
  `scripts/derive_stage.py`, never hand-set, and only the Owner flips a row to
  `Accepted`. Record decisions in [docs/status.md](docs/status.md).
- **The check harness is the bar:** `python scripts/check.py` (launchers:
  `scripts/check.{sh,ps1}`) runs every step declared at or below the repo's
  stage (`docs/stage`). This repo's own steps (config-validate, unit-tests,
  if-index) are declared in [docs/stack.ini](docs/stack.ini) and run at every
  stage; it has no format, lint or coverage gate. `--tier smoke` is the fast
  subset. Never report a result you didn't run —
  paste the real output.
- **The shell suites are the second half of that bar:** `bash
  stack/run-hermetic-tests.sh`, in WSL `Ubuntu` on a Windows host. It
  **refuses root** by design (profile.test.sh stashes paths under `$HOME`), so
  run it as an ordinary user, and preferably one **not** in `docker` or `sudo`:
  `wsl -d Ubuntu -u <ordinary-user> -- bash -lc 'cd /mnt/c/Projects/<checkout>
  && bash stack/run-hermetic-tests.sh'`. A privileged tester does not fail the
  ai-cli guards; it makes the five that need an unprivileged account print
  `SKIP ... needs an unprivileged tester`, which is a run that proved less.
- **Behavior is reviewed as diagrams, not rows:** runtime flows (especially
  anything concurrent/non-blocking) are authored Mermaid sequence diagrams in
  [docs/runtime-flows.md](docs/runtime-flows.md), written with
  the LLRs and kept current with them (`scripts/check_flows.py` enforces;
  process.md §3).
- **Releases (if this project ships versioned):** `DevStg-Release` runs the `release`
  tier plus the generated human checklist (`scripts/gen_release_checklist.py`).
- **No generated code map here.** This is a config repo, so the kit's
  arch-map step is dropped (`[arch-map] mode = files` in `docs/stack.ini`; header of
  [docs/architecture.md](docs/architecture.md)) and `scripts/gen_arch_map.py`
  is only the kit copy. architecture.md is hand-written: **read it to find
  where a capability lives before searching the tree**, and keep it current.
- **The process docs are a pinned kit copy.** [docs/process.md](docs/process.md)
  and `docs/process-options.md` are the ai-template kit's at the commit in
  `docs/kit-version` (`605252d`; process.md differs only by bootstrap's two
  template-line strips). Change them upstream and re-sync (`downstream-resync`
  skill), or record a deliberate local delta in this bullet (none today);
  never let them drift silently.
- **Diagrams are Mermaid fenced blocks in the docs.** Never edit between
  `GENERATED` markers; never commit exported diagram images.
- **Start each session** with the *Current State* header of
  [docs/status.md](docs/status.md); end each turn by updating it (stage,
  what changed, next action awaiting approval). **Commit early and often** — a
  small, green commit per logical step; readable change only exists once
  committed. End sessions with a clean tree.

## Code we want (readability for humans *and* agents)

Code a newcomer — human or model — can navigate without re-deriving the design:

- **One responsibility per module/function; small functions.** If describing a
  function needs an "and", split it.
- **Separate the pure, testable core from the I/O/network/GUI shell.** Logic
  that decides goes in pure functions (exhaustively unit-tested); side effects
  live in thin shells (Demonstration/integration-tested). The single biggest
  lever for testability and clarity.
- **Entry points orchestrate, they don't compute.** A top-level routine reads
  as a short list of well-named step calls; push logic into the steps.
  (`gen_arch_map.py --flow <entry>` renders the sequence; vague output means
  it does too much itself.)
- **One fact, one home — in code too.** No copy-paste logic; shared behavior
  lives in exactly one place and is imported.
- **Intention-revealing names; no cryptic abbreviations.** Comments explain
  *why*; the code says what.
- **Back-link to requirements:** `Implements: SR-007, LLR-014` on implementing
  symbols; test names embed the verified id
  (`test_export_quotes_special_fields_sr001`).
- **Match the surrounding style.** Read a neighboring file first; mirror its
  idioms.
- **Fail loudly, never silently.** No bare excepts that swallow failure;
  non-zero exit on failure for anything scriptable.
- **Automation-safe by default.** Anything interactive needs a non-interactive
  path that never blocks; no destructive defaults; don't mutate inputs in place.

### Comment for humans — and the map

Comment **generously and deliberately** — the bar is that a reader never has to
reverse-engineer *intent*. Module and public-symbol docstrings (script headers,
here) are the index agents read first; in a kit repo with source, the
generated code map harvests them:

- **Every module: a header docstring** — its single responsibility plus any
  invariant it upholds ("pure core — no I/O").
- **Every public symbol: a docstring** — purpose, the *meaning* (and units) of
  parameters and return, failure modes; include `Implements: SR-/LLR-` so the
  back-link lands in the map.
- **Explain the *why* at every non-obvious point:** the algorithm/order/
  constant choice, the edge case a branch guards, the invariant that must hold,
  any gotcha or external reference.
- **Comment the surprising, not the obvious**; when in doubt on intent-bearing
  code, err toward more.
- **A comment is a promise — keep it true.** Update it in the same edit as the
  code; a stale comment is a bug.

### Define the interface (contract) at the code

Every public module/function states its contract once, in its docstring, so a
caller never has to read the body to use it safely. Cover **Inputs** (type +
range/enum/units), **Outputs**, **Config** (keys read + constraints + where
they live), **Raises** — and **cite requirement ids instead of restating
constraints** that already live in an SR (its `AcceptanceCriteria` +
`Permutations`). Reference shape:

```
"""Back up one source set: hash, dedup, snapshot, write manifest.

Contract:
  Inputs:  source_path: str (existing dir; see SR-014)
           mode: enum{Mirror, HashAddressed}  (dimensions: SR-012)
  Outputs: BackupResult { copied: int, snapshotted: bool }
  Config:  compress: bool; hash_frequency_days: int >= 0  [BackupConfig.xml]
  Raises:  PermissionError if backup_path is unwritable  (SR-017)
Implements: SR-014, LLR-014
"""
```

Keep the tag names consistent so the block is greppable; update the contract in
the same edit as the signature — a wrong contract is worse than none.

## Working agreement

Direct and concrete; explain the *why* before the *how*.

- **Ask, don't assume.** Unclear intent, architecture, or requirement → ask
  before writing code. Running unattended: pick the most reasonable
  interpretation, proceed, and **record it** under *Assumptions* in
  [docs/status.md](docs/status.md) to confirm or revert at the next acceptance.
  Raise a **conflict or ambiguity** between requirements as a finding — never
  silently resolve it (process.md §4 "Consistency review"). How *eagerly* to
  ask is the project's **decision dial** (process.md §6): high-risk domains
  ratify often; low-risk creative work may decide-and-record.
- **Right-size the solution.** The simplest thing that satisfies the
  requirement; no speculative flexibility — but judge "simple" against the
  whole design, and flag over-engineering either way. (Guardrails on what
  right-sizing must never cut + the `SHORTCUT:` convention: process.md §3.)
- **Stay in your lane, but speak up.** Don't change unrelated code; surface a
  design smell as a separate finding to its owner instead of fixing it inline.
- **Flag uncertainty honestly.** Say what you're unsure of; a small experiment
  with hypothesis + result beats confident guessing.
- **Propose better ways.** The stronger or longer-lived approach is welcome,
  not noise.
- **Repo text is the project's memory; yours is scratch.** Durable facts — a
  decision, constraint, or gotcha — belong in `docs/` (status, registries,
  AGENTS.md), not in agent-private memory. Promote them before closing a
  session (process.md §7 "durable agent memory layer").

---

> **Customizing:** add a rule only after you've had to repeat it — and **pay
> for it by tightening another**: this file has a hard size budget (Gemini's
> AGENTS.md support caps near ~12k characters; keep ≥2k of headroom for your
> project facts). Delete rules you don't enforce — an aspirational AGENTS.md
> the harness doesn't back up is just noise.
