<!-- Planner to Implementer DESIGN-REVIEW request (Template C is the response). -->
## Template I — DESIGN request from pair Planner to pair Implementer

Use this after a pair Planner has produced a real design doc and needs the pair Implementer to perform the required read-only DESIGN-REVIEW. This is the Planner request. Template C is the Implementer response.

```text
KIND: DESIGN
TO: <team>.implementer
NEEDS: review
SUBJECT: <summary>
PARENT: <relay_id>
REF: file:<artifact_path>

## Team <id> — <bundle>: DESIGN-REVIEW REQUEST
Ceremony tier: <medium | large | production-risk>
Evidence target: <E1 | E2 | E3 | E4>
Operator decision required: <yes/no + for what>
DESIGN_DOC_ID: <logical design id>
DESIGN_RECORD_KIND: design-doc
OWNER: <team/agent pair>
Repository scope: <repo/path>
Current scope for the `TO` addressee: read-only DESIGN-REVIEW. No source/test edits, no implementation branches, no commits, no PRs.

Anti-pattern: `TO: orchestrator` with `<team>.implementer` only on `CC` is not a DESIGN-REVIEW request. CC is context only; it grants no phase authority and creates no review obligation. If this relay is misaddressed, reissue it with `TO: <team>.implementer`.

Design doc to review:
- DESIGN_DOC_ID: <logical design id>
- Location / relay pointer: <path or attachment>
- Selected option:
- Rejected alternatives:
- Boundary contract:
- Acceptance criteria draft:
- Operator decisions/defaults:
- Open questions:

Requested response:
Use Template C with `KIND: DESIGN-REVIEW` and `TO: <team>.planner`.
Set `PARENT` to this request and give the `VERDICT` in the header.
On approval, cite the artifact with `REF`. The artifact bytes must match the request snapshot.

FINAL_GIT_STATUS_SHORT: <paste output or unavailable — reason>
```
