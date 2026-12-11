# Changelog

All notable changes to this project are documented in this file.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow the project's own release numbering.

## [Unreleased]

Kit 3.0 is a large change, not a patch; its migration steps will be listed here before the release.

### Added

- The `iterm-seats` skill opens a v3-engine project's seats in a new iTerm window, one tab per team and one pane per seat, from a seat file of the address and key path lines that the engine printed, after the operator confirms each seat's client, model, effort and permission mode.

### Changed

- Explain the project delivery hold and the operator exception, and count the delivery interval before nudging a seat.
- Label the legacy root and reviewer checkpoint instructions, remove unshipped lint directives, and clarify hook removal refusals.
- Document the shipped authority hook boundaries and direct reviewers to the engine claim checks.
- The README, setup skill, and handoff templates distinguish v3 relay instructions from the `tools/relay` 2.9.7 relay tree, and the rulebook drops the obsolete file wording.
- The README documents the attended alpha engine commands and optional desktop notifications, and the role skills direct agents to report a down or unanswering engine.
- Document the pair Planner's PR claim and the serving Orchestrator Planner's slip request, including that a request held for the operator appears on the operator's page as the go-ahead item "PR N waits for your go-ahead.", and only the operator answers it there.
- The first-project guide and top Planner skills now use seat claim, connect, and boot-file issuance for each team's own seats.
  The first sentence of README Limit 3 departs from provisioning r4 line 91 per the Platform and Authority Planners' answers and states the alpha's reviewer limit.
- README and AGENTS.md state the Git 2.47 minimum, and README lists what each operating system needs for optional desktop notifications.
- The v3 rulebook is under 15 KB, backed by a sentence census; edit one working design or plan and retain evidence on disk.
- v3 delivery uses `adt connect` with an existing seat key.
  Every ring prints at most 20 `TO` relays.
  Use `adt connect --list` for the rest.
  Filing no longer binds or switches a seat; the old cross-root watcher gap is retired by the connect contract (DD-v3-adapter § 4.1–4.2).
- In 3.0, tools that read relay files from a project folder find none.
  `adt inbox SEAT_ADDRESS --json` replaces scripts that swept those files.
- Use `adt lint` before filing and `tools/TESTING.md` for test practice.
- README Install names the alpha's host hooks, the separate Git hook install, and the checkout limits.
  Upgrade explains how Git hooks take an update, when to approve changed Codex hooks, and when hook removal is refused.
- At the release head, rewrite the moved-root warning in `sprint-doc-setup` against the v3 store; its measured 2.9.7 statement remains pinned until then.
- A seat waiting on a relay well past due may send that seat one nudge, which grants nothing; the pair-planner, pair-implementer and orchestrator-planner skills say when and how.
- A reply may answer several relays through `ANSWERS`; every role skill says how, and names the four refusals.
- A repeated arrival for a relay already answered in `PARENT` or `ANSWERS` needs no new act.
  A second reply is noise, not an unsafe act.
- The pair Planner's plan-review step states the go-ahead rule: an approved plan's go-ahead stays usable after a later revision request until it is revoked or its bundle closes, and a newer go-ahead replaces the earlier one.

- Superpowers is no longer required: each role skill states the practices it relies on, and Planner skills read a trimmed brainstorming reference vendored at `vendor/obra/superpowers/brainstorming.md` (MIT, modified from Superpowers 7.0.0).
- Every plugin ships a paper-airplane icon, drawn by the generator.
- README gains an `## Upgrade` section covering session and daemon restart order, Codex hook re-approval and cache deletion, resumed Codex sessions, and the Python version.
- The skills and README say that the operator answers a waiting pull request and a held design or plan verification on the page, and they name the actor in orchestrator-planner step 6 and the Template L heading.

### Fixed

- Starting the service with the operator page bridge no longer waits about 30 seconds on Macs with slow reverse lookup for `127.0.0.1`.
- An operator stop could exit 75 instead of 0 if notifier shutdown observed the writer close before the gate published its outcome.
- Three shipped statements were wrong: moving an engine-managed sprint root does break its engine record; a relay filename's role comes from the `ROLE` header; Codex re-approval of kit hooks recurs after every kit update.
- A relative link in the derived pair-planner skill no longer dies one directory deeper.

### Known limitations

- The README documents the alpha migration commands and their refusals, and defers whole-store restore.

## [3.0.0-alpha.1]

The kit and its API discovery reply report `3.0.0-alpha.1`.

## [2.9.7] — 2026-11-03

A substantial production-fix release despite the patch-step number: authority verification, relay validation, watcher recovery, and the kit's operating guidance change together.

- **B1 — authority verification (PR 31):** Adds the authority check and its lineage, artifact-pin and cross-root design verification.
  A cross-root design edge requires the foreign relay root committed at the pinned commit; uncommitted foreign relay files cannot supply that evidence.
- **B2 — draft shape and lint consistency (PR 40):** Relay submission refuses eight non-newline separators (U+000B, U+000C, U+001C, U+001D, U+001E, U+0085, U+2028 and U+2029), cycle or supersession controls outside the header or embedded in a header value, and verdict keys outside a grant's header or embedded in one of its header values with `E-DRAFT-SHAPE`.
  Remove a post-header `VERDICT: n/a — …` line: moving it into the header denies the grant.
  Seat registration refuses with `E-DRAFT-SHAPE` in a root whose stored commissioning record shows a cycle or supersession key with a colon in `commissioned_by`, where 2.9.6 registered the seat; the remedy is to re-commission the root.
  In the measured roots, both linters gain errors on eight files: `v297-b2/PLAN-REVIEW-pair-implementer-20261026-015530.md`, `v297-b8/IMPL-pair-planner-20261018-141812.md`, the three `v295-b2/SITREP-pair-planner-` files stamped `20260912-224711`, `20260912-231617` and `20260913-025618`, the two kalshi grants `lip-s1-strat-c1-impl-or36-floor/IMPL-pair-planner-20261026-012213.md` and `lip-s1-strat-c1-impl-stage1-caps/IMPL-pair-planner-20261026-010639.md`, and `v295-b4/REVIEW-FOLD-pair-planner-20260914-013456.md`.
  The SUBJECT-only merge claim in `v295-release/PLAN-pair-planner-20260924-142219.md` stops erroring.
  Hand linters stop reading `.engine` files; root spelling no longer changes lint results, and missing-root or unknown-relay diagnostics replace misleading daemon-down reports.
- **B3 — binding and recovery diagnostics (PR 30):** Separates receipt observations from delivery readiness, deduplicates identified hook calls, and makes recovery diagnostics inert while quoting complete recovery commands and identifying operator approval.
- **B4 — implementation report lineage (PR 29):** Clarifies report parents and continuation lineage, with a consistent filled implementation-report example.
- **B5 — reviewer checkpoints (PR 32):** Defines the addressed reviewer checkpoint and actionable reconciliation templates.
- **B6 — authority guidance (PR 37):** Aligns the protocol, role skills and setup guidance with the merged authority predicates and adds validation of complete shipped grant examples.
- **B7 — bounded watcher operations (PR 33):** Bounds bound-root calls and index reads, records follower exits, retains unavailable followers for recovery, and caps Stop-hook draining.
- **B8 — checkpoint warning (PR 38):** Adds `review.gate-not-heard` to admission and both linters after explicit run adoption, with the reason for a missing or mismatched checkpoint.
- **B9 — cross-root reader (PR 39):** Uses a bounded Git batch reader and an in-process immutable-object cache for foreign design candidates, with ordered failures and explicit capacity and deadline refusals.
- **B10 — relay continuity (PR 35):** Defines how addressed arrivals affect ongoing work, when unrelated work waits for a checkpoint, and how interrupted work resumes.
- **B11 — Codex session continuation (PR 34):** Distinguishes non-boot SessionStart events from startup, tells continuing seats to resume without another boot acknowledgment, and makes arming list-first and session-scoped.
- **B12 — adapter test isolation (PR 36):** Detaches interactive-shell probes from the caller's terminal and adds terminal-preservation controls; production adapter behavior is unchanged by this bundle.
- **B14 — release documentation:** Corrects the landed-warning, authority-reader, amendment-pin and watcher-binding descriptions, repairs required fields in shipped relay headers, and removes extra blank lines.
  The shipped-documentation audit covers 1,804 text units and corrects 44 claim records, each independently checked, including the Python 3.11 minimum and explicit interpreter selection from `PATH`.
- **Upgrade identity:** The engine fingerprint is `22f57b6819ff0c1e0214402a6bb943b122753f38f88ddcc428ca7c8db9cc2bec`, derived from the final engine roster at this head.
  At the release commit, 954 of the engine suite's 955 tests ran and passed.
  The cross-root corpus comparison carries its earlier Python 3.12.5 pass on the same engine behavior, with only the kit version string changed in production engine code.
  Its two bounded Python 3.14.6 attempts did not finish; no completed run of that test on 3.14.6 is established.
  Each root's eligible starter restarts that root's daemon from the refreshed checkout, and client and daemon refuse each other with `E-VERSION-MISMATCH` until both report kit 2.9.7 and this fingerprint.

### Known limitations

- **Watcher delivery gap:** Filing in another relay root or as another seat can skip relays the watcher had not delivered before returning.
  After returning, confirm with `relay-monitor.py status` that the watcher is on that root before using `relay-monitor.py replay`, or read the root's `INDEX.md`, checking each relay against work already handled.
  A later filing does not recover skipped delivery; a fix is planned for a later release.
- **Cross-root authority gap:** The authority check allows a grant over four cross-root cases described in the protocol's cross-root design paragraph.
  Admission reports the error finding `lineage.cross-root-design`, and both linters report errors on a hand-authored root.
  Whether the authority check refuses those cases is planned for a later release.
- **Host evidence limits:** 43 statements about host behavior remain unverified for the relevant host version or build.
  For Codex, these appear in `shared/harness-codex.md` (15), `tools/adapters/README.md` (7), `tools/relay_engine/README.md` (4), `shared/protocol.md` (3), and `README.md` (2).
  For Claude Code, these appear in `README.md` (5), `shared/protocol.md` (4), `tools/adapters/README.md` (2), and `tools/relay_engine/README.md` (1).
  These unverified statements do not establish host capability.

## [2.9.6] — 2026-09-27

This patch contains two defect fixes and a version bump, with no new feature.

- **Boot acknowledgment admission:** The protocol and templates now require each seat to reuse its own boot relay's `DISPATCH_ID` and submit with `--admits-against` that relay's path.
  Previously, an acknowledgment that carried the reply headers but omitted the admission edge was refused with `E-ID-COLLISION`; a shared run-level boot ID also collided across seats.
- **Relay monitor binding:** The adapter now recognizes supported interpreter-prefixed `tools/relay submit` commands and records an executed but unsupported submit as a visible near miss.
  Previously, those submits could leave a seat unbound without a status reason; a near miss does not interrupt delivery for a bound seat.
- **Upgrade identity:** The engine fingerprint is `bf8b7d1dc85889dec409e00ec80a3e6a1f5e51572be94c5a6f3ceba3b9d54ab2`, derived from the final engine roster at this head.
  The engine suite measured 415 tests.
  Each root's eligible starter restarts that root's daemon from the refreshed checkout, and client and daemon refuse each other with `E-VERSION-MISMATCH` until both report kit 2.9.6 and this fingerprint.

## [2.9.5] — 2026-09-23

This release skips 2.9.4 and is minor by content despite the patch-step number: relay auto-delivery to idle seats adds a new delivery mode, and the kit's Codex fork (`iwnlcern/codex`, tags `v<upstream>-monitor.<n>`) adds a new host artifact.

- **B1's pinned INDEX contract test** ships from PR 23.
- **B4's plan contract** ships the plan-shape and revision-ordinal lint warnings from PR 24 and the protocol's plan contract section from PR 26.

B2's delivery adapters shipped in PR 25:

- **Every generated plugin declares an always-on `relay-monitor` watcher** (`monitors/monitors.json`) that re-reads the run's rendered `INDEX.md` and delivers each addressed row to the session as one JSON line; a PostToolUse hook binds the seat after every `tools/relay submit` with a visible receipt.
  The engine is unaltered; the terminal pointer block remains mandatory as the fallback.
- **Codex arming and Stop drain hooks** for the kit's Codex fork; stock Codex stays fallback-only; `adt-codex` launcher; Codex asks to re-approve each kit hook with `/hooks` after every kit update.
- **Operator notification mode** (`relay-monitor.py operator`, macOS `osascript`) and `replay` for loss-marker recovery.
- **Relay guard narrowed** to quote-aware write destinations under a relay root (the four read-only false positives are silent; a stderr redirect into a relay file still fires).
- Protocol gains the Delivery-mode section; role skills and templates state the delivery state in the boot acknowledgment.

This release adds:

- **Liveness repair** makes readiness and the `status` state reflect the running monitor while preserving the existing delivery paths.
  A refused (`EPERM`) process probe reads alive, so a sandboxed seat no longer reports a running monitor as starting.
  The adapter guide explains manual binding under a restrictive profile that refuses the relay daemon's socket.
- **Merge-claim classification** treats a no-action `ACTIONS_GIT_REF` as no merge claim while continuing to recognize `merge=<sha>`.
- **Upgrade consequence:** `version.py` is engine-roster content, so the fingerprint moves to `93eb0c24818b0c707038ec9a80c3a22513342fa55e0cedccaaa793d716aee092`.
  Every seat fast-forwards the checkout its relay client runs from, and each root's eligible starter restarts that root's daemon from the refreshed checkout.
  Until client and daemon match, record operations refuse with `E-VERSION-MISMATCH` in either direction.
- The engine suite measures 412 tests.

## [2.9.3] — 2026-08-25

A docs-only hotfix, smaller still than 2.9.2: one corrected status paragraph and one init directive.

- **The engine's own README no longer claims "the relay engine is not adopted".**
  The status paragraph predated the 2.9.1 production adoption — the very claim 2.9.2 removed from `sprint-doc-setup` survived here under a different spelling ("not adopted" vs "not yet adopted") and escaped that release's phrase-exact survey; a consumer master session read it, took hand mode as current practice, and never surfaced the mode choice to its operator.
  The README now states the same operator-chosen mode split as `sprint-doc-setup`, with `relay migrate` as the only path between modes.
  The README is engine-roster content, so the fingerprint moves; the kit version bumps because plugin update machinery propagates on the version string.
- **`sprint-doc-setup` init now requires the operator's mode choice before the first boot relay.**
  The booting seat asks whether the run's root is engine-managed or hand-authored and records the answer in its first relay — the mode is never inferred from a document or a default.

## [2.9.2] — 2026-08-24

A migration hotfix: two small fixes found by the first consumer migrations, nothing else.
The number is one patch step, but the change is one migrate carve-out and one corrected paragraph — far smaller than the jump from 2.9 to 2.9.1.

- **`migrate check`/`cutover` gain the legacy carve-out.**
  Unparseable pre-engine relay bytes are inventoried as immutable history instead of redding the verdict and refusing cutover; the receipt records the malformed set, and cutover excludes exactly that set (a drifted set still refuses).
  Found by the pdc-bivpak migration, whose pre-2.9 roots could never cut over as shipped (the harness-frank migration hit the same wall and worked around it with a fresh root).
- **`sprint-doc-setup` no longer claims the daemon is "not yet adopted".**
  The stale operator-quickstart clause predated the engine's production adoption and instructed seats to hand-maintain `INDEX.md` unconditionally — in an engine-managed root that is a defect, not the ceremony floor.
  The paragraph now states the mode split: engine-managed roots file through `relay submit` with the daemon as the only `INDEX.md` writer; hand-authored roots (pre-cutover or rolled back) keep the D7 gated-append floor.
  Found by the harness-frank migration; shipped into all three plugin tiers by regeneration.
- Kit identity 2.9.1 → 2.9.2; the engine suite measures 361 tests (`AGENTS.md:18`).

## [2.9.1] — 2026-08-23

A distribution-hardening patch: the relay engine ships inside every plugin bundle, Codex becomes a verified plugin host with write-time relay-lint hooks, and the orchestrator/master pair skills become derived subordinate variants.

### Added

- **Engine distribution.**
  The relay engine and CLI ship inside all three plugin bundles under `tools/`, with adapter-ladder resolution switched to the bundled engine and version/fingerprint identity reporting (`relay version`) for consumer repointing.
- **Dual-host relay-lint hooks.**
  `hooks/hooks.json` ships in every bundle: the PostToolUse normalizer gains additive apply_patch envelope-target coverage — exact-target lint with silent-clean success, an explicit noisy UNLINTED fallback, and per-pass dedup of repeated identical targets — while the Bash guard is unchanged by the hooks work itself — its only change this release is the ladder switch above; a live-Codex witness proves the one-time trust prompt, blocked-invalid feedback, and silent-clean behavior on codex-cli 0.149.0; later releases re-prompt after every kit update (see the 2.9.5 entry).
- **Codex plugin install route.**
  The README's Codex section now leads with the verified `codex plugin marketplace add` / `codex plugin add` route; manual `.agents/skills` copy is the documented fallback for air-gapped installs.
- **Derived pair-skill variants (option C).**
  The adt-orchestrator and adt-master pair skills are derived artifacts — a tier-neutral subordination preamble plus the adt-pair base body — materialized from `skills/variants/` by the generator, drift-guarded in both check carriers, each shipped copy with single-source provenance.
- **Relay-tree lint.**
  The engine gains typed relay-tree integrity lint with hardened cursor/index gating, growing the engine suite to 360 tests.

### Changed

- **`HUMAN_GATE_REQUIRED` annotation warning.**
  A bare `yes` without the required annotation now warns, in the standalone linter and the engine's port alike.
- **Engine hygiene and parity hardening.**
  The v2.9.1 hygiene items land across the engine (including the relay-root xroot mechanism and the cf1 lint port), with archive-extraction parity witnessed at every stack position.

## [2.9.0] — 2026-08-16

The largest release to date: a third seat tier, a hardened relay linter with a mutation-tested fixture corpus, a native relay engine at verified parity, and tier-scoped plugin distribution.

### Breaking / migration

- **The root plugin is removed and renamed.**
  `.claude-plugin/plugin.json` at the repository root is deleted; the marketplace now serves three tier plugins, and the old `agentic-dev-team-skills` install name maps to `adt-orchestrator` via the marketplace `renames` table.
  Automatic migration requires **Claude Code ≥ v2.1.193**; older clients must uninstall `agentic-dev-team-skills` and install `adt-orchestrator` (or another tier) by hand; managed installs need an administrator to update `enabledPlugins`; manual installs must rename the skill directories `agent-pair-planner` → `pair-planner` and `agent-pair-implementer` → `pair-implementer`.
- **The canonical `skills/` directories are no longer drop-in installable.**
  Their per-skill `protocol.md` and reviewer material moved to `shared/`, so installing `skills/` directly ships broken skills.
  They are sources; the generated `plugins/adt-<tier>/` bundles are the install artifacts.

### Added

- **Master tier.**
  A four-tier role vocabulary — Master Planner/Reviewer, Domain Planner/Reviewer, Pair Planner/Implementer, and an `Operator` role class — with seat-authority text for every tier, commissioning chains, charter identity, and master-tier boundary rules.
  Ten skills ship: `design-grill`, `domain-planner`, `domain-reviewer`, `master-planner`, `master-reviewer`, `orchestrator-planner`, `orchestrator-reviewer`, `pair-implementer`, `pair-planner`, `sprint-doc-setup`.
- **Relay engine (preview — not yet adopted).**
  A daemon-backed relay creation and admission system under `tools/relay_engine/`: append-only frame-verified ledger, seat registration, envelope grammar, CLI (`tools/relay`), and a 214-test suite with a frozen parity oracle.
  Its native rules are at verified parity with the standalone linter over a 1,644-file corpus, proven by golden comparison plus perturbation and portability falsifiers.
  The shipped skills workflow remains current practice; the engine ships inert behind its own entry points.
- **Mutation battery and oracle instruments.**
  `tools/mtbattery.py` and `tools/mtbattery-spec.py` — a data-only mutation battery over the linter (90 arms, per-arm declared kill sets, zero-survivor gate) — plus `tools/mtfixgen.py` and `tools/a5fixgen.py` (fixture generation) and independent oracles (`check-index-oracle.py`, `check-t11-closure.py`, `check-dispatch-head.py`, `check-s375-escaped-rows.py`).
- **Fixture corpus.**
  1,394 added fixture paths (1,377 content files) across eleven new families — `mastertier/` (789), `t11closure/` (309), `lockdigest/` (125), `rolevocab/` (94), `rootres/` (23), `ambiguity/` (18), `hardening/` (13), `kr8a/` (9), `lockpath/` (6), `rootindex/` (5), `indexmarker/` (3) — under a 632-registration self-check harness that runs in normal and neutral-cwd modes.
- **Tier-scoped plugins.**
  Three generated plugin bundles — `adt-pair` ⊂ `adt-orchestrator` ⊂ `adt-master`, each at version 2.9.0 — produced from canonical sources by `tools/generate-plugins.py` with a verifying `--check` mode, per-file `PROVENANCE.json`, and `check-generate-plugins.py` as its own self-test.
- **Host adapters.**
  A new advisory Bash-channel relay guard (`tools/adapters/claude-code/bash-relay-guard.sh`) covering redirection/`tee`/`cp`/`mv` writes into relay trees; the settings snippet gains a `Bash` matcher and a `PostToolUseFailure` block; the post-tool hook now lints `INDEX.md` through `--index` mode instead of skipping it; both hooks also match visible `relays/` directories.
  Two operator-facing environment variables: `RELAY_LINT_MAX_DRIFT_MINUTES` and `RELAY_LINT_NO_FRESHNESS=1`.
- **Codex host support (text-level).**
  `shared/harness-codex.md` ships in every role skill of every bundle, and the linter resolution chain adds `$HOME/.agents/skills` while demoting `~/.codex/skills` to a deprecated fallback.
- **Sprint-doc conventions.**
  `sprint-doc-setup` now scaffolds under `docs/sprints/active/` with `docs/sprints/archive/` first-class, uses `.relays/<RUN_ID>/<cycle-id>/` substrate segments, leaves substrate tracking to operator discretion declared in the sprint ROADMAP, and requires a `root: <path>` marker in every relay INDEX — lint-enforced, backed by the new `rootindex/` and `rootres/` fixture families.
- **`AGENTS.md`** — a contributor-facing contract at the repository root: working-record conventions, the relay-substrate ignore rule, and the engine test suite's documented entry point.
- **`shared/design-request-template.md`** — a new DESIGN-request template (pair Planner → pair Implementer), shipped to `pair-planner` in every bundle.
- **`NOTICE`** carrying the project copyright under the Apache-2.0 convention.

### Changed

- **`tools/relay-lint.py` grew its largest hardening pass** (+1,939/−41 lines):
  every-occurrence conflict detection for authority-critical header fields (fail-closed on multiple distinct values), the master-tier gate series (H26, H27, H28, H29, H32), structural delegation (`DELEGATED_DISPATCH_AUTHORITY` is the only delegation carrier), lock-digest shape validation, commissioning-chain resolution (authorization → charter → approval → grant), the INDEX `root:` marker rule, and checkout-independent diagnostics (index verdicts name `path.name`, never absolute paths).
- **Shared protocol text** extracted from per-skill copies into `shared/` and fanned out per tier by the generator; the pair skills renamed from `agent-pair-planner`/`agent-pair-implementer` to `pair-planner`/`pair-implementer` (legacy bare role forms remain valid in relays, a stated design commitment in the vocabulary itself).
- **Orchestrator procedure texts revised**, including a rewritten `handoff-templates.md` and updates to `sitrep-reconciliation.md`, `orchestration-moves.md`, and `design-grill`.
- **License clarified to Apache-2.0.**
  The `LICENSE` body is the Apache License 2.0 text, matching the README and every generated plugin manifest; the vendored `grill-me` skill under `vendor/` remains MIT under its own license.
- `.gitignore` in this repository excludes `docs/sprints/**/.relays/` so contributors cannot accidentally commit relay substrates (adopters' own tracking posture is operator discretion, per `sprint-doc-setup`).

### Removed

- `.claude-plugin/plugin.json` (the root plugin manifest) — see Breaking / migration above.
  This is the release's only file deletion; everything else classified as a rename/relocation.

### Deprecated

- The standalone `tools/relay-lint.py` is scheduled for replacement by the relay engine's native rules once the engine is adopted; the parity port that gates that switch shipped in this release.
  Until the switch, the standalone remains the authoritative linter and both implementations are held at parity.
- `~/.codex/skills` as a linter resolution root, in favor of `$HOME/.agents/skills`.

### Known limitations

- **The master tier's boundaries are conventions, not containment.**
  Nested-run lineage is declared, not verified; rulings do not bind downward mechanically; tier words state who implements, and nothing confines a seat's writes.
- The Bash relay guard is advisory coverage, not containment: literal paths only, with variable/`cd`-relative paths, interpreter one-liners, `sed -i`, `git apply`/`checkout`, symlinked roots, and backgrounded final state unverified; any `.md` under a directory named `relays/` may draw a non-blocking advisory even when it is not a relay.
- No Codex relay-write adapter ships; the Claude Code hook is the only automated gate, and Codex users run the linter manually before every handoff.
- One historical relay in the release's own working records trips the hardened every-occurrence gate (registered as KR-9, tree-scoped; filed records are immutable by design).
- The engine's frozen-oracle fixture population orders unstamped same-dispatch relays by file mtime; trees materialized by mtime-clobbering copies can flip one leg (fresh `git clone`/checkout reproduces the frozen result; a deterministic tiebreak is planned for 2.9.1).
- The engine suite's zero-skip result requires its two documented environment variables; a bare run self-skips one census test by design.

## [2.8.8.3] — 2026-08

### Changed

- Split the relay checks: filename timestamps get the clock window; indexes get ordering.
- **Breaking:** the default freshness window tightened from ±15 to ±2 minutes (`DEFAULT_MAX_DRIFT_MINUTES`), and `--max-drift-minutes` inverted its documented role from tightening to loosening.

### Removed

- `lint_relay_index()` lost its `freshness=` and `max_drift_minutes=` keyword parameters; `--no-freshness` and `--max-drift-minutes` no longer affect `--index` mode at all.

## [2.8.8.2] — 2026-08

### Added

- Relay timestamp-drift and index-monotonicity checks.

## [1.0.0] — 2026-08

### Added

- Initial public shape: role skills and the relay linter.
