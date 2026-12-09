---
name: sprint-doc-setup
description: Use when setting up or maintaining the working document tree for a sprint at any tier — standalone pair, orchestrator team, or master.
---

# Sprint Doc Setup

Use this skill to create or maintain the file substrate for one sprint at any tier. This skill owns **where sprint documents and relays live**, their naming conventions, and lint-clean relay formatting. It does not define relay semantics; use the role skills' adjacent `protocol.md` for authority, dispatch, merge, scope, and evidence rules.

## Output tree

Every independently booted Orchestrator Pair with its own `RUN_ID` gets exactly one sprint document root, even when commissioned by a parent sprint; parent/child linkage is recorded by relay, never by sharing the parent's document root.

In a v3 run the engine store holds the relays.
File with `adt submit` and read with `adt read` or `adt inbox`.
The operator reads relays on the page.
A v3 run writes no relay file or `INDEX.md` into a project folder.
Use [Managed-root setup](#managed-root-setup) without a root-mode choice.
For the 2.9.7 relay engine only, `tools/relay` uses a hand-authored or daemon-served `.relays/<RUN_ID>/` tree and `INDEX.md`.

Create one active sprint directory:

```text
docs/sprints/active/YYYY-MM-DD-<topic>/
  ROADMAP.md
  RECONCILE.md
  audits/
  designs/
  plans/
  reviews/
  results/
  .relays/        # 2.9.7 only: operational relay substrate; tracking choice is recorded in ROADMAP
```

Use repo-root-relative paths. The listed standard directories are a fixed vocabulary instantiated on first use; a standard directory never used by sprint close may be absent, and an empty or present standard directory is equally conforming. An additional top-level file or directory requires a one-line declaration in the run's ROADMAP.

### Substrate tracking — 2.9.7 only

The operator chooses whether the relay substrate is tracked or gitignored.
There is no fixed default.
Record the choice in the run's ROADMAP.
This repository's gitignored selection is already recorded.
Do not infer that selection for another run.

## Moving sprint roots — 2.9.7 only

`docs/sprints/active/` and `docs/sprints/archive/` are first-class; completing or parking a sprint moves its directory, and the move is recorded by relay.
A hand-authored root moves with its tree.
An engine-managed root does not: its engine record keeps the path it was registered at.
The daemon keeps serving a moved root, also after a restart, but three things break:

- root lint behaves as on an unmoved root while the daemon runs, because it reads the daemon's record, but with the daemon stopped, root lint finds no usable record (`read_lint_context` in `tools/relay_engine/daemon.py`), so it names no mismatch and silently re-judges every filed relay;
- a relay that would raise an engine notice is refused with `E-DAEMON-DOWN` while the daemon runs, because the notice opens the root at the recorded path (`notice_effect` in `tools/relay_engine/roster.py`);
- absolute key and draft paths that still name the old place are refused with `E-PATH-ESCAPE` (`_relative` in `tools/relay_engine/client.py`).

A closed sprint loses nothing by this, since only the engine's own commands read the record; do not move a root whose work must continue.

## Relay tree convention — 2.9.7 only

```text
.relays/<RUN_ID>/INDEX.md
.relays/<RUN_ID>/<cycle-id>/<PHASE>-<ROLE>-<YYYYMMDD-HHMMSS>.md
```

The relay root is literal `.relays` (a rule, not a default) anchored beside the sprint or lane documents it serves, with exactly one run level `.relays/<RUN_ID>/`. The effective root of a run is recorded once by the INDEX `root:` marker; a `RELAY_ROOT` override or operator-directed divergence is valid only when so recorded. A divergent directory without a recorded override is nonconformance, not a second compliant reading.

File boot relays in the regular relay tree.
Use `PHASE: SITREP` and `AUTHORITY: report-only`.
A boot relay grants no work authority.

Index topology follows team structure: a master team keeps one lifetime INDEX at its own relay root; an independent orchestrator team opens one INDEX per sprint run; a subservient orchestrator team keeps one local INDEX per run rooted at its own run directory.

Every new INDEX carries exactly one own-line `root: <path>` marker in its header before the first row, pre-filled by topology:

```text
independent .relays/<run>/INDEX.md declaring .relays/   -> root: ..
standalone pair .relays/<run>/INDEX.md declaring .relays/ -> root: ..
subservient run-local INDEX declaring its run directory -> root: .
master master/relays/INDEX.md declaring master/         -> root: ..
```

Create the INDEX and append the first boot row in one step; do not leave a newly seeded INDEX parked between those operations. Immediately before the first row, the expected state is a root marker plus the schema header with zero rows; native acceptance of that transient state is H26, the faults-owned half.

The canonical marker value is a POSIX-separator path relative to the directory containing the INDEX (`.` and `..` permitted). A tracked absolute marker is a reviewer-detected conformance violation; untracked machine-local indexes may use absolute values. An existing index opts in by appending its first and only marker at end-of-file. A second recognized marker is a duplicate refusal, never an update mechanism. An index without a marker receives no resolution semantics or resolution check — there is no repo-root default or implied base.

`INDEX.md` is append-oriented.
Lint drafts with `relay lint <absolute-draft-path>` before submission; `_cmd_lint` in `tools/relay_engine/cli.py` selects the check.
For legacy INDEX rules, consult `lint_relay_index` in `tools/relay_engine/rules.py`; never hand-edit a daemon projection.
It uses exactly this schema:

```text
| time | phase | role | dispatch | parent | from | to | cc | status | file |
```

`index_rows` in `tools/relay_engine/render.py` determines daemon-rendered `role` cells; absent values are exactly `—`.
The `status` cell is one kebab-case token with no spaces, parentheses, or sentences.
For legacy hand-authored indexes, `lint_relay_index` in `tools/relay_engine/rules.py` decides the canonical / legacy-synonym / free partition: for the seven reserved meanings, new rows use `sent`, `dispatched`, `review-requested`, `approve`, `must-revise`, `returned`, or `complete`; a meaning outside those seven uses a free-tail token, while a legacy synonym is never emitted in a new row.

A `file` cell is either a path resolving under the declared root or the explicit literal `none — <short reason>`, which the resolution check skips by rule. The reason-bearing form is not an absence; bare `—` is not valid in the `file` cell.

Do not assume `.relays/` is shared across worktrees or sessions. If a receiver cannot access the path, relay the file contents verbatim or attach the file.

## Standalone pair runs

For a managed standalone pair, open a fresh session with `adt-pair:pair-planner` and give it the project and team names.
The Planner provisions its Implementer as described below.
For a hand-authored pair (2.9.7 only), the operator can open both sessions directly with their role skills.
For the v3 delivery contract, connect with `adt connect --key <key-path> [--switch]` (DD-v3-adapter § 4.1–4.2).
Only `TO` rings; carry the handoff pointer to seats using the fallback.

### Standalone relay tree and root modes — 2.9.7 only

Use the same relay tree, naming conventions, and `INDEX.md` discipline otherwise.
The artifacts are never optional; who writes them depends on the root's mode.
In an engine-managed root (a daemon has cut over and serves it), seats file through `.engine/drafts/` + `relay submit` and only the daemon writes `INDEX.md`.
In a hand-authored root (pre-cutover, or rolled back), the D7 ceremony floor still files relays, maintains `INDEX.md` under the gated-append rule below, and produces the full auditable trail.
The root's mode is an OPERATOR CHOICE made before the first boot relay: at init (or before booting standalone seats), the booting seat asks the operator whether this run's root is engine-managed or hand-authored and records the answer in its first relay — never infer the mode from a document or a default.
For an engine-managed root, follow [Managed-root setup](#managed-root-setup) before the top Planner's hand-offs.
A root never changes mode implicitly (`relay migrate` is the only path between the modes).

## Managed-root setup

For the 2.9.7 relay engine only, the operator chooses the root's mode before its first boot relay.

1. The operator starts a fresh session with the team's top Planner skill and supplies the project, team, and optional parent names.
   The Planner asks for a missing team name and can suggest the run name.
2. The top Planner runs `adt seat claim ROLE --project NAME --team TEAM [--parent TEAM]`.
   The claim creates an unknown project with that team, opens a new team in an existing project, or claims an existing team's top seat.
   There is no separate project-creation command.
3. The top Planner runs `adt connect --key PATH` with the printed key path.
4. For each other seat in its own team, the top Planner files a report-only boot relay addressed only to that seat.
   The top Planner runs `adt seat issue SEAT_ADDRESS --skill PLUGIN:SKILL --boot RELAY_ID` with that relay's ID.
   The top Planner gives the operator the printed boot-file path.
5. The operator opens a new session with the printed boot file.
   The file contains the skill, qualified address, `adt connect --key ABSOLUTE_KEY_PATH`, `adt read RELAY_ID`, and `This file grants no work authority.`

Do not issue seats for another team.
Do not claim another team's top seat from a connected session.
For every child team, give the operator one launch line with its top Planner's skill and the project, team, and parent names.
Wait for that Planner's claim before sending it a work relay.

If a downstream key is lost, the team's top Planner uses `adt seat replace SEAT_ADDRESS --skill PLUGIN:SKILL --boot RELAY_ID`.
For a lost top-seat key or blocked top-seat recovery, the operator uses `adt seat replace-top SEAT_ADDRESS`.
Do not replace an occupied seat just because its window is silent.

## Header convention — 2.9.7 only

Use the canonical header fields from the role skills' adjacent `protocol.md`:

```text
ROLE:
PHASE:
AUTHORITY:
DISPATCH_ID:
PARENT_DISPATCH_ID:
RUN_ID:
CEREMONY_TIER:
EVIDENCE_TARGET:
HUMAN_GATE_REQUIRED:
FROM:
TO:
CC:
SUBJECT:
```

`PARENT_DISPATCH_ID` is the work-lineage edge used by lineage gates. `IN_REPLY_TO` is local/display threading only and is not a gate input. Do not invent another threading scheme.

Place `SUBJECT` after `CC`.
For its required managed-admission checks, follow `parse_draft` in `tools/relay_engine/envelope.py`; it is not an authority-check grant condition.

For the pair's design lineage, `_lineage` in `tools/relay_engine/authority.py` compares the declared design identities directly; keep them identical across the lineage.
Use the separate artifact and digest declarations checked by `lock_digest_shape_errors` in `tools/relay_engine/rules.py` to name and pin artifact bytes.
For lock annotations, follow `_declarations` in `tools/relay_engine/authority.py` and `xroot_plan_gate` in `tools/relay_engine/rules.py` for the applicable local or foreign path.
New artifact stems use `designs/DD-<cycle>-<YYYYMMDD>.md` and `plans/PL-<cycle>-<YYYYMMDD>.md`, with `-erratum-N`, `-supplement-N`, or `-amendment-N` suffixes for amendments and errata.

## Naming conventions

- `RUN_ID`: short dotted or hyphenated run id, e.g. `site-qi-2026-06-19`.
- `DISPATCH_ID`: For the 2.9.7 relay engine only, the merge grant/claim pair in this item applies.
  authority-chain relays — PLAN, PLAN-REVIEW, IMPL, and the merge grant/claim pair — carry handoff-scoped ids, and each `PARENT_DISPATCH_ID` names its immediate predecessor; every other relay in the cycle carries the cycle id.
  PLAN, PLAN-REVIEW, and IMPL each use their own unique handoff id at the parent edge; a reissued PLAN or PLAN-REVIEW increments its numeric suffix (`-2`, `-3`, …) without asking the orchestrator; the merge grant/claim pair shares its merge-handoff id; non-authority-chain status relays carry the cycle id, never a handoff id.
  For the 2.9.7 relay engine only, use one directory per cycle.
  For a hand-authored root (2.9.7 only), keep an authority-chain relay in its cycle directory by following its parent lineage.
  For an engine filing on the 2.9.7 relay engine only, use the receipt's path; `_dispatch_lane` and `_rendered_path` in `tools/relay_engine/ledger.py` determine that path.
  The gated design-doc PLAN's parent edge names the approving DESIGN-REVIEW.
- Boot dispatch ids render as `<run>-boot-<owner>-<role>` with `<owner>` byte-equal to the address's owner segment; run-prefix stutter (`s1-boot-s1-core-planner`) is accepted. Spell the owner segment exactly once, the same way as in the address.
- Addresses: dotted lowercase owner-role form, e.g. `qi-a.planner`, `qi-a.implementer`, `site-qi.orchestrator-planner`.
- Timestamps: `YYYYMMDD-HHMMSS` in local sprint time unless the operator specifies UTC.
  Read the real clock at authoring time — never infer a stamp from a neighbouring relay or a tidy cadence.
  For the 2.9.7 relay engine only, use `relay lint` on the draft before filing; do not edit a daemon-assigned stamp or INDEX row.

## Lifecycle mapping

In a v3 run, file BOOT and AUDIT as relays with `adt submit` and carry their relay IDs.

```text
BOOT/init (2.9.7 only) -> regular relay tree, before seat issue (report-only onboarding, no work authority)
AUDIT (2.9.7 only) -> .relays/<RUN_ID>/<cycle-id>/... (sole report of record); audits/<dispatch-id>.md only when explicitly commissioned, as a non-duplicating pointer to the immutable relay
DESIGN       -> designs/DD-<cycle>-<YYYYMMDD>[-<erratum|supplement|amendment>-N].md; DESIGN_LOCK_ID remains the separate logical identity
PLAN         -> plans/PL-<cycle>-<YYYYMMDD>[-<erratum|supplement|amendment>-N].md; PLAN_LOCK_ID remains the separate logical identity
PROCEED-TO-PLAN -> PHASE: PLAN, AUTHORITY: plan-only sequencing relay; proceeds are subject/body designations, not phases
PLAN-REVIEW  -> reviews/<dispatch-id>-plan-review.md
IMPL         -> relay dispatch + PR branch, not a tracked sprint doc by default
REVIEW-FOLD  -> reviews/<dispatch-id>-fold.md
MERGE-GATE   -> results/<dispatch-id>-merge-gate.md
LIVE-VERIFY  -> results/<dispatch-id>-live-verify.md
RECONCILE    -> RECONCILE.md, the sole tracked durable reconciliation projection per sprint root; PHASE: RECONCILE relays cite the exact section they append or state projection-pending
```

The AUDIT relay is the sole report of record. `audits/<dispatch-id>.md` is created only when the dispatch explicitly commissions a tracked publication, and is then a non-duplicating pointer carrying the immutable relay reference, never a second copy of findings.

`RECONCILE.md` is the only tracked durable reconciliation projection per sprint root. `PHASE: RECONCILE` relays are transport records and must cite the exact `RECONCILE.md` section they append, or state `projection-pending`.

## Gotchas

- Flush-left relay headers are lintable; indented headers may become prose.
- Implementation authority requires a live implement slip.
  No text in a relay or an example grants it.
- Text tokens grant nothing.
  The serving Orchestrator Planner holds the merge slip; a pair Planner and an Implementer never hold one.
  The pair Planner whose team owns the PR's head branch files the claim with `adt pr claim`, and the serving Orchestrator Planner requests the slip with `adt pr request-slip`.
  Filing a claim authorizes no merge, and a request that waits authorizes none either.
  A request waits for the operator when no reviewer can answer for the claim, the target is the protected release branch, a restore hold is on the project, or the claim is cut.
  In this alpha no page item and no command gives that go-ahead, so a waiting request stays waiting.
  After a new claim, at a new head or on a cut claim at the same head, the serving Orchestrator Planner requests the slip again, and the engine decides that request anew.
  A seat's merge needs the engine's act check to allow it at the PR's head and target.
  No text in a relay and no green test stands in for the slip.
- For the 2.9.7 relay engine only, `INDEX.md` is routing context, not an authority relay.
- Do not proxy-author relays for another seat. `FROM` is your own address.
- For the 2.9.7 relay engine only, before daemon activation, the relay author appends exactly its own row immediately after filing.
  Re-read the tail immediately before appending.
  Append at end-of-file in write order.
  Never re-sort.
  Record a concurrency inversion in a row or relay without rewriting rows.
  This gated append narrows the race.
  Only the serialized daemon writer owned by v29-engine closes it.
- For the 2.9.7 relay engine only, after daemon activation, only the daemon appends.
  The daemon assigns the row timestamp at serialized append.
  Seats stop writing the file.
  Rollback to hand mode re-enters the preceding hand-written rule.
- For the 2.9.7 relay engine only, do not insert a `monotonic-from` marker yourself.
  The index policy in `protocol.md` defines eligibility, the operator gate and the stamp-repair rule (rename the file and fix the index row).
  Route the request there instead of appending a line to make your own red index green.
- Do not let this skill redefine relay semantics. It adopts the schema in the role skills' adjacent `protocol.md`.

## Deliverable

Return:

```text
Sprint doc root:
RUN_ID:
Created/updated files:
Relay root: (2.9.7 only)
INDEX.md status: (2.9.7 only)
Gitignore note:
Open operator decisions:
```
