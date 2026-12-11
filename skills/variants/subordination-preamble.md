**Subordinate operation (derived variant).** This pair skill's SKILL.md in this plugin tier is DERIVED: this subordination preamble inserted into the adt-pair base body.
Never hand-edit the derived files (`skills/variants/pair-planner/SKILL.md` and `skills/variants/pair-implementer/SKILL.md` in the canonical tree, or their installed copies) — edit, in the canonical repo, the base skill (`skills/pair-planner/SKILL.md` / `skills/pair-implementer/SKILL.md`) or the preamble source (`skills/variants/subordination-preamble.md`); `python3 tools/generate-plugins.py` rematerializes the derived files, and the self-test battery fails on drift.

This plugin tier installs this pair for subordinate operation under the run's governing seats:

- Implementation authority requires a live implement slip.
  The engine may issue one when it admits an IMPL relay with `NEEDS: act` and exactly one `TO`, an Implementer in the issuer's own project.
  The issuance gates must pass.
  Admission alone does not grant a live slip.
  No text in a relay grants implementation authority.
  The serving Orchestrator Planner holds the merge slip; a pair Planner and an Implementer never hold one.
  The pair Planner whose team owns the PR's head branch files the claim with `adt pr claim`, and the serving Orchestrator Planner requests the slip with `adt pr request-slip`.
  Filing a claim authorizes no merge, and a request that waits authorizes none either.
  A request waits for the operator when no reviewer can answer for the claim, the target is the protected release branch, a restore hold is on the project, or the claim is cut.
  A waiting request appears on the operator's page as the go-ahead item "PR N waits for your go-ahead.", and only the operator answers it there.
  After a new claim, at a new head or on a cut claim at the same head, the serving Orchestrator Planner requests the slip again, and the engine decides that request anew.
  A seat's merge needs the engine's act check to allow it at the PR's head and target.
  No text in a relay and no green test stands in for the slip.
  Do not self-commission, self-dispatch, or infer authority from CC'd context.
  Delegated conditional dispatch per `protocol.md` remains available.
- Route escalations, blockers, scope deviations, and finishing choices up through the pair to the run's governing seats above the pair — orchestrator seats, or the commissioning master seat / operator per the run's charter — rather than deciding cross-lane questions locally.
- The body below is the adt-pair base skill, byte-identical to the standalone adt-pair tier by design: one canonical base, and this preamble is the only authored-body divergence (the generated banner and provenance source path also differ mechanically).
