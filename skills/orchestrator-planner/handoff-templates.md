# Orchestrator Handoff Templates

The missing-visibility finding is decided by `orchestrator_review_gate_errors` in `tools/relay_engine/rules.py`; follow the protocol's reviewer-addressing convention.
This is visibility, not approval.

Use these relay-ready templates.
Always write the routing relay; do not replace a non-PR routing relay with a review panel.
Panels are for code/PR review or explicitly requested adversarial review of a written relay.
For a v3 run, file with `adt submit DRAFT`, then print `FROM` and a 3–6 line summary followed by the terminal `RELAY`/`TO`/`CC` block.
Use the relay ID in the receipt and tell the receiver to read it with `adt read <relay_id>`.
If the receiver cannot read the relay, relay or attach its contents.
For the 2.9.7 relay engine only, write full relays to the file-first transport described in `protocol.md`, preferably `.relays/<RUN_ID>/<cycle-id>/<PHASE>-<ROLE>-<timestamp>.md`; use the real authoring clock and carry the filed path in the pointer.
For the 2.9.7 relay engine only, if the receiver cannot access that path, relay or attach the file contents.
Use the native v3 drafts below. Fill the placeholders and keep the header separate from the body.

Terminal delivery pointer (not a draft):

```text
FROM: pair-1.planner
<3-6 line summary>

RELAY: <relay_id>
TO: pair-1.implementer
CC: orchestrator, <run>.orchestrator-reviewer
```

Orchestrator never implements. Downstream pairs follow role contracts:

- A Planner audits, designs, plans and reviews. A delegated Planner files an IMPL with `NEEDS: act` only under a live PLAN delegation.
- The Implementer independently audits, reviews plans and implements under a live implement slip.
- The serving Orchestrator Planner needs a live merge slip and the engine's allow at the current PR head and target.
For the managed-root direct-message rule, see `skills/pair-implementer/SKILL.md` § IMPL.

Use `PARENT` for the preceding relay and `REF` for evidence and artifacts.
Open a new lineage with `BUNDLE`.
Use `adt lint DRAFT` for an optional v3 draft check.

Operator no-reviewer waiver, only when the run genuinely has no Orchestrator Reviewer:

```text
KIND: SITREP
TO: <run>.orchestrator-planner
NEEDS: none
SUBJECT: <summary>
BUNDLE: <bundle>

Ceremony tier: <tier>
Evidence target: E1
Operator decision required: yes — operator accepts missing Orchestrator Reviewer visibility
ORCH_REVIEW_WAIVER: <why this run has no orchestrator-reviewer seat>
FINAL_GIT_STATUS_SHORT: unavailable — operator waiver, no git workspace
```

An orchestrator-authored `ORCH_REVIEW_WAIVER` is invalid.

## Template A — AUDIT handoff

```text
KIND: AUDIT
TO: <team>.planner, <team>.implementer
CC: <run>.orchestrator-reviewer
NEEDS: none
SUBJECT: <summary>
BUNDLE: <bundle>

## Team <id> — <bundle> (AUDIT)
Ceremony tier: <small | medium | large | production-risk>
Evidence target: <E1 | E2 | E3 | E4>
Operator decision required: <yes — decision | no | no — downstream: standing gate>
OWNER: <team/agent pair>
Repository scope: <repo/path>
BASE: <branch@sha | unknown>
TARGET_BRANCH: <branch | unknown>
FINAL_GIT_STATUS_SHORT: <paste exact output or unavailable — reason>
Implementer phase scope — AUDIT.
Current scope: read-only code inspection, safe read-only commands, independent audit, questions, and findings.
Not in current scope: source/test edits, implementation branches, commits, PRs, scaffolding, or prototype implementation.
For the 2.9.7 relay engine only, implementation begins only after a current relay under the active run's RELAY_ROOT contains the exact literal token `DISPATCH IMPL` bare, unfenced, un-backticked, alone on its own line, and addressed to the Implementer in `TO`, or a direct message to that single Implementer contains the same bare own-line token.
Urgency, “just fix it now,” or “ship today” is not dispatch; inline, quoted, fenced, CC-only, cross-read, or non-addressee mentions are inert.
For the managed-root direct-message rule, see `skills/pair-implementer/SKILL.md` § IMPL.

Pair roles:
- Planner audits and surfaces design questions.
- Implementer runs independent audit and answers questions.
- Planner does not implement or spawn Implementer.

Context:
<one-line bug/feature gap + root cause traced to file:line when available>. <live repro id/path if available>.

Bundle:
<what this team owns>.

Owned surface:
<domain/component/service/table/worker/API/UI>. This is ownership, not a prescriptive edit list.

Possible surfaces to confirm:
- <file:line>
- <file:line>

Design question to resolve:
<A vs B, or none>

Hard acceptance criteria:
1. <criterion>
2. <criterion>

Boundary contract:
- Writes:
- Reads:
- Target entity:
- Downstream consumer:
- Contract:
- Proof:
- No-consumer action:

AUDIT-FIRST GATES — may reject or narrow:
0. Duplicate/already-built check: existing implementation, feature flag, dead path, alternate UI/API, background worker, prior test, or product-overlap.
1. <testable gate + reroute/close condition>
2. <testable gate + reroute/close condition>

Anti-half-fix guards:
- No dead controls.
- Target-entity semantics.
- Speculative-build reject if no downstream consumer uses this output.

Out of scope:
- <files/features/tests to leave alone + why>

Deliverable:
4-bucket verdict: still-open / already-closed / product-overlapped / recommended-next; design recommendation; boundary contract assessment; evidence levels; ACTIONS_GIT_REF + FINAL_GIT_STATUS_SHORT when claiming no edits. No source changes, no PR. In read-only phases, `ACTIONS: none` requires a final `FINAL_GIT_STATUS_SHORT` block with the exact output of `git status --short`; unexpected files must be listed.
```

## Template B — DESIGN handoff

Use for new-feature / `still-open` work at medium tier or above after audit reconciliation. For tiny/small fixes and `already-closed`/promote-existing work, the audit's design recommendation may serve as the design record if stated explicitly.

```text
KIND: DESIGN
TO: <team>.planner
CC: <team>.implementer, <run>.orchestrator-reviewer
NEEDS: none
SUBJECT: <summary>
PARENT: <relay_id>
REF: file:<reconciled_audit_path; omit line when absent>

## Team <id> — <bundle>: PROCEED TO DESIGN
Ceremony tier: <medium | large | production-risk>
Evidence target: <E1 | E2 | E3 | E4>
Operator decision required: <yes — product/design decision | no | no — downstream: standing gate>
GRILL_REQUIRED: <yes|no>
DESIGN_DOC_ID: <logical design id to create>
DESIGN_ARTIFACT: <design artifact filename stem; omit line when absent>
DESIGN_SHA256: <lowercase-hex sha256; omit line when absent>
OWNER: <team/agent pair>
Repository scope: <repo/path>
BASE: <branch@sha | unknown>
FINAL_GIT_STATUS_SHORT: <paste exact output or unavailable — reason>
Phase scope — DESIGN.
Current scope: Planner holds the design conversation with the operator; Implementer answers design questions, challenges alternatives with evidence, and flags product-semantics decisions.
Not in current scope: source/test edits, implementation branches, commits, PRs, scaffolding, or prototype implementation.
Implementation requires a live implement slip from a later IMPL addressed to the Implementer.
For the managed-root direct-message rule, see `skills/pair-implementer/SKILL.md` § IMPL.

Reconciled audit summary:
- Primary bucket:
- Still-open issue / product gap:
- Already-built/product-overlap notes:
- Evidence:

Design questions to resolve with operator/Implementer:
1. <question>
2. <question>

Required design alternatives:
- Option A:
- Option B:
- Tradeoff criteria:

Boundary contract to design around:
- Writes:
- Reads:
- Target entity:
- Downstream consumer:
- Contract:
- Proof:

Out of scope:
- <files/features/tests + why>

Deliverable:
Design lock, recorded as DESIGN_DOC_ID, with selected option, rejected alternatives, operator decisions/defaults, boundary contract, acceptance criteria draft, open questions, and evidence levels. Design Q&A may stay inline; the design lock is file-first. After writing the design doc, the pair Planner must send Template I `TO: <team>.implementer`; a design `TO` the orchestrator with the Implementer only on `CC` is not a DESIGN-REVIEW request.
```

## Template C — DESIGN-REVIEW handoff

Use this when a pair Planner has produced a real design doc. The Implementer reviews the design before any design-doc-backed PLAN consumes it.

Authors: see `protocol.md` § Authority for v3 acts.

```text
KIND: DESIGN-REVIEW
TO: <team>.planner
NEEDS: none
VERDICT: <approve | must-revise | reject-narrow | human-decision-required>
SUBJECT: <summary>
PARENT: <relay_id>
REF: file:<artifact_path>

## Team <id> — <bundle>: DESIGN-REVIEW
Ceremony tier: <medium | large | production-risk>
Evidence target: <E1 | E2 | E3 | E4>
Operator decision required: <yes — decision | no | no — downstream: standing gate>
DESIGN_DOC_ID: <logical design id>
DESIGN_ARTIFACT: <design artifact filename stem; omit line when absent>
DESIGN_SHA256: <lowercase-hex sha256; omit line when absent>
Set PARENT to the design review request.
On approval, REF cites the same artifact bytes as the request's snapshot.
OWNER: <team/agent pair>
Current scope: read-only design review only.
Check: target entity, boundary contract, acceptance criteria draft, rejected alternatives, operator decisions/defaults, and unresolved questions.
Return one verdict: approve / must-revise / reject-narrow / human-decision-required.
FINAL_GIT_STATUS_SHORT: <paste output or unavailable — reason>
```

## Template I — DESIGN request from pair Planner to pair Implementer

This template is the shared asset `design-request-template.md`, shipped adjacent to this skill and to the pair-planner skill. Use the copy in this skill directory; the canonical source lives in the repo's `shared/`.

## DESIGN-completion SITREP — pair Planner reports approved design to orchestrator

Use this after the reply to Template C carries `VERDICT: approve`. It keeps the orchestrator engaged through the DESIGN->PLAN boundary without moving the gated design-doc PLAN out of the pair-Planner seat.

```text
KIND: SITREP
TO: <run>.orchestrator-planner
CC: <team>.implementer
NEEDS: none
SUBJECT: <summary>
PARENT: <relay_id>

## Team <id> — <bundle>: DESIGN COMPLETE / READY FOR PROCEED-TO-PLAN
Ceremony tier: <medium | large | production-risk>
Evidence target: <E1 | E2 | E3 | E4>
Operator decision required: <yes — remaining operator decision | no | no — downstream: standing gate>
DESIGN_DOC_ID: <approved logical design id>
DESIGN_ARTIFACT: <design artifact filename stem; omit line when absent>
DESIGN_SHA256: <lowercase-hex sha256; omit line when absent>
DESIGN_REVIEW_VERDICT: approve
Approving design review relay: <relay ID, same as PARENT>
OWNER: <team/agent pair>
Repository scope: <repo/path>
Design status: approved by pair Implementer; ready for orchestrator sequencing.
Operator decisions/defaults:
- <decision/default or none>
Remaining risks / hard triggers:
- <risk or none>

Requested orchestrator action: reconcile this report, then issue Template D `PROCEED-TO-PLAN` to the pair Planner. Do not emit the gated design-doc PLAN from the orchestrator seat.

FINAL_GIT_STATUS_SHORT: <paste output or unavailable — reason>
```

## Template D — PROCEED-TO-PLAN handoff

```text
KIND: PLAN
TO: <team>.planner
CC: <team>.implementer, <run>.orchestrator-reviewer
NEEDS: <act | none>
SUBJECT: <summary>
PARENT: <relay_id>

## Team <id> — <bundle>: PROCEED TO PLAN
Ceremony tier: <small | medium | large | production-risk>
Evidence target: <E2 | E3 | E4>
Operator decision required: <yes — decision | no | no — downstream: standing gate>
APPROVED_DESIGN_DOC_ID: <approved logical design id | none>
DESIGN_ARTIFACT: <design artifact filename stem; omit line when absent>
DESIGN_SHA256: <lowercase-hex sha256; omit line when absent>
Approving design review relay: <relay ID or none>
PLAN_LOCK_ID: <logical plan id to create>
PLAN_ARTIFACT: <plan artifact filename stem; omit line when absent>
PLAN_SHA256: <lowercase-hex sha256; omit line when absent>
OWNER: <team/agent pair>
Repository scope: <repo/path>
BASE: <branch@sha | unknown>
TARGET_BRANCH: <branch>
DELEGATED_DISPATCH_AUTHORITY: <yes/no>
DELEGATED_DISPATCH_CONDITIONS: Implementer plan review = approve; the IMPL's PARENT points to that approval relay; that review parents to the gated pair-Planner PLAN; SCOPE_DIFF_RESULT = all-in; no hard trigger; no boundary-contract deviation; no cross-bundle collision.
FINAL_GIT_STATUS_SHORT: <paste exact output or unavailable — reason>
Implementer phase scope — PLAN-REVIEW after plan is drafted.
Current scope: answer design questions, review Planner's plan, findings inline.
Not in current scope: source/test edits, implementation branches, commits, PRs, scaffolding, or prototype implementation.
For the 2.9.7 relay engine only, implementation begins only after a current relay under the active run's RELAY_ROOT contains the exact literal token `DISPATCH IMPL` bare, unfenced, un-backticked, alone on its own line, and addressed to the Implementer in `TO`, or a direct message to that single Implementer contains the same bare own-line token.
Urgency, “just fix it now,” or “ship today” is not dispatch; inline, quoted, fenced, CC-only, cross-read, or non-addressee mentions are inert.
For the managed-root direct-message rule, see `skills/pair-implementer/SKILL.md` § IMPL.

Approved design context:
<the decided fork, with APPROVED_DESIGN_DOC_ID and approving DESIGN-REVIEW reference when available>.

This relay sequences planning. It does not lock a design.
Set `NEEDS: act` when `DELEGATED_DISPATCH_AUTHORITY` is yes.
Set `NEEDS: none` when `DELEGATED_DISPATCH_AUTHORITY` is no.
Set this relay's `PARENT` to the design completion SITREP.
The pair Planner uses this PROCEED-TO-PLAN relay as `PARENT` on the gated PLAN and cites the locked design in `REF`.
The approving DESIGN-REVIEW stays in the lineage through the completion SITREP.
The delegated IMPL uses the approving PLAN-REVIEW as `PARENT`.
PROCEED-TO-PLAN is a subject-line and body designation, not a phase, an authority, or a filename token; the filename follows the normal grammar. There is no PROCEED-TO-DESIGN or PROCEED-TO-IMPL phase either — proceeds are sequencing messages, not phases.

LOCKED scope:
1. <item + file/dir + evidence>
2. <item + file/dir + evidence>

Scope list for delegated-dispatch SCOPE_DIFF:
- <file/dir in scope>
- <file/dir in scope>

Fold into the plan:
- <paired-audit implementation catch/caveat>

Ready independent work: <increment, owner, current authority/capacity and actual prerequisite edges>.
Actual waits: <conflicting operation or required artifact/contract version, reason, dependent increment and release; serialize only the affected increment>.
Received-event reassessment: <dependency/collision/capacity changes in existing records; no polling or fresh task-ack gate>.

Boundary contract:
- Writes:
- Reads:
- Target entity:
- Downstream consumer:
- Contract:
- Proof:
- No-consumer action:

Out of scope:
- <files/tests/features + why>

Tests/verification plan must include:
- <red->green test/fixture/command>
- <runtime/live verification if required>

Ceremony downgrade record, if applicable:
- SKIPPED_GATES:
- ESCALATION_SCAN:
- ESCALATION_SCAN_RESULT:
- PRE_SCAN_PRESSURE:
- If any scan row is yes/unknown: OPERATOR_WAIVER + WAIVED_RISK_ACCEPTANCE only; do not write WHY_DOWNGRADE_IS_SAFE.
- If every scan row is no: WHY_DOWNGRADE_IS_SAFE.

Before writing the gated PLAN, pair Planner must keep the design-doc lock in the pair-Planner seat; do not ask the orchestrator to emit `DESIGN_LOCK_ID`/`DESIGN_RECORD_KIND: design-doc` on the pair's behalf.

Before delegated dispatch, the pair Planner records:
SCOPE_DIFF:
- <each file/dir in locked plan> -> <in | OUT vs Scope list>
SCOPE_DIFF_RESULT: <all-in | deviation-present>
SCOPE_ROW_EVIDENCE: <required when ROW_TRUTH_CHECK is enabled>
- <path> -> <locked-scope evidence>
PARENT on the later IMPL: <the approving PLAN-REVIEW relay id>

If `SCOPE_DIFF_RESULT: deviation-present`, do not file the IMPL with `NEEDS: act`; relay the plan plus justification to the orchestrator and wait.

Deliverable:
Written plan + Implementer plan review + SCOPE_DIFF if delegated dispatch is being considered + ACTIONS_GIT_REF + FINAL_GIT_STATUS_SHORT when claiming no edits. No PR yet.
```

## Template E — IMPL dispatch

Use this draft to request a live implement slip for one Implementer.
Set `PARENT` to the applicable plan or approving review.
A pair Planner needs live delegation from the governing PLAN and must check that scope stays in bounds.
Fill `REPO` with the registered repository ID.

Authors: see `protocol.md` § Authority for v3 acts.

```text
KIND: IMPL
TO: <team>.implementer
CC: <team>.planner, <run>.orchestrator-reviewer
NEEDS: act
SUBJECT: <summary>
PARENT: <relay_id>
REPO: <repository_id>

## Team <id> — <bundle>: implementation dispatch
Ceremony tier: <tiny | small | medium | large | production-risk>
Evidence target: <E2 | E3 | E4>
Operator decision required: no — downstream: merge requires human/operator gate
DESIGN_LOCK_ID: <logical design id | none>
DESIGN_ARTIFACT: <design artifact filename stem; omit line when absent>
DESIGN_SHA256: <lowercase-hex sha256; omit line when absent>
PLAN_LOCK_ID: <logical plan id>
PLAN_ARTIFACT: <plan artifact filename stem; omit line when absent>
PLAN_SHA256: <lowercase-hex sha256; omit line when absent>
OWNER: <team/agent pair>
BASE: <branch@sha>
TARGET_BRANCH: <branch>
DELEGATED_DISPATCH_AUTHORITY: <yes/no>
SCOPE_DIFF:
- <each file or directory in the locked plan> -> <in | OUT against the grant scope>
SCOPE_DIFF_RESULT: <all-in | deviation-present>
Read the grant before acting. A refusal or hold stops the act.

Only the addressed Implementer can use the implement slip for the locked plan.
For a delegated grant, set PARENT to the Implementer's approving PLAN-REVIEW.

Required:
1. Work in a separate git worktree from <base>.
2. Execute the plan task by task, each task test-first.
3. Keep scope locked to PLAN_LOCK_ID <id>.
4. Stop if the plan is materially wrong, already built, or missing a downstream consumer.
5. Run required tests/verification.
6. Push the branch.
7. Open PR against <target branch>.

Locked acceptance criteria:
1. <criterion>
2. <criterion>

Boundary contract to preserve:
- Writes:
- Reads:
- Target entity:
- Downstream consumer:
- Contract:

Out of scope:
- <do not touch>

Deliverable:
PR + implementation summary + tests/verification + evidence levels + remaining risks + ACTIONS_GIT_REF for claimed edits/commits/PRs + standardized SITREP.
Set the IMPL report's PARENT to this grant's relay ID.
```

The REVIEW-FOLD template is relettered **Template J** — the first unoccupied label under the shipped heading census — and every reference to it is updated in the same batch. Every template label in this file resolves to exactly one heading.

## Template J — REVIEW-FOLD handoff

```text
KIND: REVIEW-FOLD
TO: <team>.implementer
CC: <run>.orchestrator-reviewer
NEEDS: none
SUBJECT: <summary>
PARENT: <relay_id>
REF: <commit_ref>

## Team <id> — <bundle>: REVIEW-FOLD
Ceremony tier: <small | medium | large | production-risk>
Evidence target: <E2 | E3 | E4>
Operator decision required: no — downstream: merge requires human/operator gate
DESIGN_LOCK_ID: <logical design id | none>
DESIGN_ARTIFACT: <design artifact filename stem; omit line when absent>
DESIGN_SHA256: <lowercase-hex sha256; omit line when absent>
PLAN_LOCK_ID: <logical plan id>
PLAN_ARTIFACT: <plan artifact filename stem; omit line when absent>
PLAN_SHA256: <lowercase-hex sha256; omit line when absent>
OWNER: <team/agent pair>
Repository scope: <repo/path>
PR: <repo#number>
Current scope: edit the existing PR branch only to address review findings, run tests, and update PR. Before editing, write FOLD_SCOPE listing every file to touch as in/out against these findings; any out row stops the fold and requires a deviation relay.
Not in current scope: broaden scope, change locked design, unrelated cleanup, touching out-of-FOLD_SCOPE files, or a new PR unless directed.

Review source:
<Planner review / Team-of-2 / Team-of-4 / Team-of-5 / human review>

Must fold:
1. <blocker/must-have + evidence + required change>

Optional / Implementer discretion:
1. <should-have/optional + why it may be worth folding>

Do not fold:
- <finding rejected by Planner/human + reason>

Acceptance criteria still locked:
1. <criterion>

Required verification after fold:
- <test/command/live check>

Deliverable:
FOLD_SCOPE:
- <path> -> <in|out>
FOLD_SCOPE_RESULT: <all-in | out-pending-deviation>
FOLD_SCOPE_EVIDENCE: <required when ROW_TRUTH_CHECK is enabled>
- <path> -> <review finding / accepted optional / deviation evidence>
Fold-in summary: Fixed / Not folded + why / Tests / Boundary proof / Remaining risk / ACTIONS_GIT_REF / FINAL_GIT_STATUS_SHORT / Ready for Planner quick check yes-no.
```

## Template F1 — MERGE-GATE handoff

```text
KIND: MERGE-GATE
TO: <run>.orchestrator-planner
CC: <run>.orchestrator-reviewer
NEEDS: none
SUBJECT: <summary>
PARENT: <relay_id>
VERDICT: <merge-ready | merge-blocked | human-decision-required>

## Team <id> — <bundle>: MERGE GATE
Ceremony tier: <tiny | small | medium | large | production-risk>
Evidence target: <E2 | E3 | E4>
Operator decision required: yes — merge/deploy/live-verification judgment
DESIGN_LOCK_ID: <logical design id | none>
DESIGN_ARTIFACT: <design artifact filename stem; omit line when absent>
DESIGN_SHA256: <lowercase-hex sha256; omit line when absent>
PLAN_LOCK_ID: <logical plan id>
PLAN_ARTIFACT: <plan artifact filename stem; omit line when absent>
PLAN_SHA256: <lowercase-hex sha256; omit line when absent>
OWNER: <team/agent pair>
Repository scope: <repo/path>
TARGET_BRANCH: <branch>
PR: <repo#number>
Required before merge:
- Planner verdict: <merge-ready | merge-blocked | ship-ready-after-deploy-verification>
- Blocking findings: <none | waived by human | unresolved>
- Tests: <commands + results + evidence level>
- Scope check: matches locked PLAN_LOCK_ID <id>
- Boundary contract check: <satisfied/not satisfied + evidence>
- Human merge authorization: required; valid IMPL dispatch + green tests is not merge authority
- Merge-authorization relay: <Template K relay id/path or pending>
- For the 2.9.7 relay engine only, in an adopting run, record `PLAN_ARTIFACT` and `PLAN_SHA256` here.
  For the 2.9.7 relay engine only, use Template L for the checkpoint checked by `gate_checkpoint_findings` in `tools/relay_engine/rules.py`.

Recommendation:
<merge-ready | merge-blocked | human-decision-required>
```

## Template L — addressed gate review (2.9.7 checkpoint and native v3 drafts)

For the 2.9.7 relay engine only, use the legacy checkpoint enforced by `gate_checkpoint_findings` in `tools/relay_engine/rules.py`.
The separate visibility rule is checked by `orchestrator_review_gate_errors` in `tools/relay_engine/rules.py`.
File the request against the latest gate record for the bundle.
If that record lacks `PLAN_ARTIFACT` or `PLAN_SHA256`, return it to the pair Planner; do not compute the digest yourself.

### Native v3 gate drafts

Use the v3 request and reply below.

```text
KIND: MERGE-GATE
TO: <run>.orchestrator-reviewer
NEEDS: review
SUBJECT: <summary>
PARENT: <relay_id>

## Team <id> — <bundle>: GATE REVIEW REQUEST
Ceremony tier: <tiny | small | medium | large | production-risk>
Evidence target: <E2 | E3 | E4>
Operator decision required: no — review request only
GATE_HEAD: <full PR head commit pin observed when filing>
GATE_BASE: <full PR base commit pin observed when filing>
PLAN_LOCK_ID: <gate record's plan lock id>
PLAN_ARTIFACT: <gate record's plan artifact filename stem>
PLAN_SHA256: <gate record's lowercase-hex plan digest>
Gate record: <relay path> (2.9.7 only)
Review scope and evidence: <pinned change, evidence paths, and open merge conditions>
```

Reviewer reply:

```text
KIND: MERGE-GATE
TO: <run>.orchestrator-planner
NEEDS: none
SUBJECT: <review summary>
PARENT: <relay_id>
VERDICT: <merge-ready | merge-blocked | human-decision-required>

## Team <id> — <bundle>: GATE REVIEW REPLY
Ceremony tier: <tiny | small | medium | large | production-risk>
Evidence target: <E2 | E3 | E4>
Operator decision required: <yes — held decision | no — review only>
Review conditions: <evidence and unresolved conditions>
REVIEWED_HEAD: <full reviewed commit pin>
REVIEWED_BASE: <full reviewed base commit pin>
Findings and remaining conditions: <evidence and requested disposition, or none>
ACTIONS_GIT_REF: none — read-only review
FINAL_GIT_STATUS_SHORT: <paste exact output or unavailable — reason>
```

## Template F2 — LIVE-VERIFY handoff

```text
KIND: LIVE-VERIFY
TO: <team>.planner
CC: <run>.orchestrator-reviewer
NEEDS: none
SUBJECT: <summary>
PARENT: <relay_id>
VERDICT: <live-verified | failed-live-verification | merged-not-deployed | deployed-not-live-verified>

## Team <id> — <bundle>: LIVE VERIFY
Ceremony tier: <tiny | small | medium | large | production-risk>
Evidence target: <E3 | E4>
Operator decision required: <yes|no — reason>
DESIGN_LOCK_ID: <logical design id | none>
PLAN_LOCK_ID: <logical plan id>
OWNER: <team/agent pair>
Repository scope: <repo/path>
TARGET_BRANCH: <branch>
PR: <repo#number>
After merge:
- Record merge commit:
- Verify target branch contains merge:
- Verify deployed SHA/container/image includes expected commit before live verification:

Live verification checklist:
1. <user/system action>
2. <canonical state check>
3. <target entity check>
4. <downstream consumer check>
5. <observability/log/event proof>

Completion verdict:
<complete | merged-not-deployed | deployed-not-live-verified | failed-live-verification | human-decision-required>
```

## Template K — merge slip status

Use this after the serving Orchestrator Planner receives an engine decision on its merge slip request.

For the 2.9.7 relay engine only, an adopting run applies the checkpoint and disposition rules checked by `gate_checkpoint_findings` in `tools/relay_engine/rules.py` before this grant.
For the 2.9.7 relay engine only, an adopting run checks the PR head and base again before granting.
If either pin differs, file a new Template L request for the 2.9.7 relay engine only.

Authors: see `protocol.md` § Authority for v3 acts.

```text
KIND: MERGE-GATE
TO: <team>.planner
NEEDS: none
SUBJECT: <summary>
PARENT: <relay_id>
VERDICT: <merge-ready | merge-blocked | human-decision-required>

## Team <id> — <bundle>: MERGE SLIP STATUS
Ceremony tier: <tiny | small | medium | large | production-risk>
Evidence target: <E2 | E3 | E4>
Operator decision required: <yes|no — reason>
MERGE_HEAD: <full commit pin authorized for merge>
MERGE_BASE: <full base commit pin>
GATE_DISPOSITION: <operator-in-chat YYYYMMDD-HHMMSS — "operator’s exact reply"; omit this line unless recording authorization for a held review>
Record the merge slip decision for the current PR head and target.
The report grants no merge. The serving Orchestrator Planner must get an engine allow before merging.
```

## Template G — BOOT relay for `init`

Use this template after the Orchestrator Planner claims and connects to its own team.
File one boot relay only to that team's Orchestrator Reviewer before running `adt seat issue SEAT_ADDRESS --skill PLUGIN:SKILL --boot RELAY_ID`.
Use the reviewer seat's qualified address, its skill from the Init directive's map, and this filed relay's ID.
Give the operator the printed boot-file path.
Do not use this template to issue another team's seat.
This is an onboarding relay, not work authorization.

Boot dispatch ids render as `<run>-boot-<owner>-<role>` with `<owner>` byte-equal to the target address's owner segment; run-prefix stutter (`s1-boot-s1-core-planner`) is accepted. Render the segment one way in the id, `TO`, heading, and `SUBJECT`.

For the 2.9.7 relay engine only, the optional `GATE_REVIEW: on` line declares adoption for `gate_checkpoint_findings` in `tools/relay_engine/rules.py`.
For the 2.9.7 relay engine only, omit that line when the run does not adopt reviewer checkpoints.
For a native v3 draft, state in its body whether the run adopts reviewer checkpoints.
Do not add `GATE_REVIEW` to the native header.

### Native v3 boot draft

```text
KIND: SITREP
TO: example.orchestrator-reviewer
NEEDS: none
SUBJECT: BOOT — initialize the orchestrator reviewer
BUNDLE: boot-example

Load the skill named in the operator's boot file.
Use that file's `adt connect` and `adt read` lines in order.
File an acknowledgment to the sender with `adt submit`.
Set `PARENT` to this boot relay's ID.
This boot relay grants no work or approval authority.
```

Replace the example seat and bundle with the qualified reviewer address and the run's boot bundle.
Use the real run and reviewer identity, the sprint document root, and the adoption statement described above in the body.
Submit the native draft with the issuing seat's registered identity.

### Native v3 boot acknowledgment

```text
KIND: SITREP
TO: example.orchestrator-planner
NEEDS: none
SUBJECT: BOOT — acknowledge the orchestrator reviewer seat
PARENT: <boot_relay_id>

Record the seat identity and loaded skill.
State whether the `adt read` in the boot file succeeded.
```

Replace the example seat with the issuing Planner and the parent with the boot relay's ID.
File the acknowledgment with `adt submit DRAFT`.
The next draft shows an addressed status report for the reviewer seat.

### Reviewer boot with delivery details

```text
KIND: SITREP
TO: <run>.orchestrator-reviewer
NEEDS: none
SUBJECT: BOOT — initialize <owner>.<role> for RUN_ID <run>
PARENT: <relay_id>

## BOOT — initialize <owner>.<role> for RUN_ID <run>
Ceremony tier: <tiny | small | medium | large | production-risk>
Evidence target: E1
Operator decision required: no
You are <run>.orchestrator-reviewer for RUN_ID <run>.
Load the `PLUGIN:SKILL` named in your boot file.
Use that file's `adt connect` and `adt read` lines in order.
Sprint root: <repo-relative sprint doc root>
Current authority: report-only onboarding. This boot relay grants no AUDIT, DESIGN, PLAN, IMPL, REVIEW-FOLD, MERGE, or LIVE-VERIFY work authority.
Acknowledge identity, loaded skill, and the delivery state measured immediately before filing by `status` in `tools/adapters/relay-monitor.py`; on Codex, also inspect the monitor list.
Copy the measured state returned by `readiness` in `tools/adapters/relay-monitor.py`, rather than predicting that the acknowledgment will bind or arm the watcher.
After filing, measure status again.
Filing does not connect the window.
For the v3 acknowledgment, set `PARENT` to this filed boot relay's ID.
Orchestrator Reviewer boot grants visibility/review context only, not approval authority.
FINAL_GIT_STATUS_SHORT: <paste git status --short or unavailable — reason>
```

Use `KIND: SITREP` for the native boot drafts above.

## Template H — SITREP to another orchestrator/operator

```text
KIND: SITREP
TO: <run>.orchestrator-planner
NEEDS: none
SUBJECT: <summary>
PARENT: <relay_id>

## SITREP — <team/orchestrator> / <bundle>
Ceremony tier: <tier>
Evidence target: <E1 | E2 | E3 | E4>
Operator decision required: <yes — decision | no | no — downstream: standing gate>
DESIGN_LOCK_ID: <logical design id | none>
DESIGN_ARTIFACT: <design artifact filename stem; omit line when absent>
DESIGN_SHA256: <lowercase-hex sha256; omit line when absent>
PLAN_LOCK_ID: <logical plan id | none>
PLAN_ARTIFACT: <plan artifact filename stem; omit line when absent>
PLAN_SHA256: <lowercase-hex sha256; omit line when absent>
Claims:
- <claim> — evidence <E0-E4> — source <file/test/PR/live>
Done:
Not done:
Blocked:
Scope drift risk:
Tests / verification:
FINAL_GIT_STATUS_SHORT:
<required for read-only/report-only phases>
Next requested action:
```
