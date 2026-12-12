"""Messages of the emit sites that A-4b deletes (PL-v3-authority r6 Task 8b, erratum 3).

Engine's rulings v3-engine/SITREP-pair-planner-20261211-151638.md and -152308.md:
an old-rules comparison removes, from the base side only, every message that one of
these sites emitted; every other base message must appear at the head byte-equal and
in order. Each entry names the deleted function, or the lint_file / lint_relay_root
block A-4b removes, and the line of its message template at c4b7f493. The template is
that site's literal text, with `{}` for each formatted value.

A new entry needs a deleted emit site to name. Never widen an entry to cover a message
that a surviving check emits: a surviving check deleted by mistake must show as a base
message that no entry matches and the head lacks.
"""
import re


BASE = 'c4b7f493212ac2b098f9e9326afad4ab7c5efe9a'

# Sites whose message lint_relay_root and admission prefix with '<relay path>: '.
PER_FILE = frozenset(('lint_file', 'lock_digest_shape_errors', 'h27_master_seat_errors'))

# `{field}` is a header field name other than DISPATCH_ID: the DISPATCH_ID form of
# that message comes from h27_conflict_message, which survives A-4b.
FIELD = r'(?!DISPATCH_ID )[A-Z][A-Z0-9_]*'

# (deleted function or removed block, line at BASE, message template)
SITES = (
    ('a5_resolve_and_compare', 2118, '{}: no artifact resolves for stem {} under {}/ at any probe root'),
    ('h27_commission_precompute', 2877, '{}: {} {} has {} same-position latest holders; ambiguity fails closed{}'),
    ('h27_commission_precompute', 2897, '{}: commission {} has {} {} at the latest order position; ambiguity fails closed{}'),
    ('h27_commission_precompute', 2934, '{}: selected {} {} has conflicting {} occurrences; ancestry resolution refuses first-value resolution{}'),
    ('h27_commission_precompute', 2975, '{}: selected authorization-universe member {} has conflicting {} occurrences; universe selection refuses first-value resolution{}'),
    ('h27_commission_precompute', 2986, '{}: commission {} has no earlier authorization-universe member{}'),
    ('h27_commission_precompute', 2991, '{}: commission {} has {} authorization-universe candidates at the latest order position; ambiguity fails closed{}'),
    ('h27_commission_precompute', 2999, '{}: latest authorization-universe member {} fails stage-(a) shape; marker-bearing malformed authorization shadows and fails{}'),
    ('h27_commission_precompute', 3055, '{}: a direct delegation grant carries commission gating carriers; direct path must carry none of the five{}'),
    ('h27_commission_precompute', 3069, '{}: commission machine engaged with non-grammatical COMMISSION_ID {}; expected [a-z0-9][a-z0-9-]*{}'),
    ('h27_commission_precompute', 3085, '{}: CHARTER_DOC_ID {} must equal {}'),
    ('h27_commission_precompute', 3097, '{}: relay carries COMMISSION_AUTHORIZATION but fails stage-(a) shape (literal yes, direct-authority FROM, PHASE PLAN, AUTHORITY plan-only, TO exactly one master-planner, complete equality surface, pair-planner COMMISSION_TO){}'),
    ('h27_commission_precompute', 3108, '{}: commissioned pair receipt has incomplete equality surface{}'),
    ('h27_commission_precompute', 3125, '{}: charter DESIGN_DOC_ID {} must equal CHARTER_DOC_ID {}'),
    ('h27_commission_precompute', 3132, '{}: charter fails stage-(b) shape; requires master-planner PHASE DESIGN, AUTHORITY design-only, matching document identity, and DESIGN_RECORD_KIND design-doc{}'),
    ('h27_commission_precompute', 3143, '{}: charter PARENT_DISPATCH_ID is mandatory and must resolve the selected authorization{}'),
    ('h27_commission_precompute', 3154, '{}: charter parent {} does not equal selected authorization {}'),
    ('h27_commission_precompute', 3159, '{}: charter parent {} resolves to {}, which is not the selected stage-(a) authorization{}'),
    ('h27_commission_precompute', 3167, '{}: charter FROM must equal the master-planner address selected authorization TO{}'),
    ('h27_commission_precompute', 3173, '{}: charter equality surface is not byte-equal to the selected authorization{}'),
    ('h27_commission_precompute', 3183, '{}: charter approval requires DESIGN_RECORD_KIND: design-doc and a grammatical DESIGN_REVIEW_VERDICT{}'),
    ('h27_commission_precompute', 3194, '{}: charter approval has no earlier charter revision{}'),
    ('h27_commission_precompute', 3199, '{}: charter approval PARENT_DISPATCH_ID is mandatory and must resolve the latest charter revision{}'),
    ('h27_commission_precompute', 3210, '{}: charter approval parent {} does not equal latest charter revision {}'),
    ('h27_commission_precompute', 3215, '{}: charter approval parent {} resolves to {}, which is not the latest charter revision{}'),
    ('h27_commission_precompute', 3237, "{}: charter approval must be FROM {}, the charter owner's tier reviewer{}"),
    ('h27_commission_precompute', 3257, '{}: approval equality surface is not byte-equal to the selected authorization and charter revision{}'),
    ('h27_commission_precompute', 3268, '{}: master-planner grant requires literal DELEGATED_DISPATCH_AUTHORITY: yes; got {}'),
    ('h27_commission_precompute', 3275, '{}: COMMISSION_TO {} is not exactly one non-special pair-planner address{}'),
    ('h27_commission_precompute', 3282, '{}: grant TO must be exactly the COMMISSION_TO address{}'),
    ('h27_commission_precompute', 3294, '{}: grant lacks an earlier charter revision{}'),
    ('h27_commission_precompute', 3317, '{}: selected latest charter revision {} fails stage-(b) shape{}'),
    ('h27_commission_precompute', 3329, '{}: grant has no earlier charter review for the latest charter revision{}'),
    ('h27_commission_precompute', 3346, '{}: latest charter review {} requires DESIGN_REVIEW_VERDICT: approve; got {}'),
    ('h27_commission_precompute', 3355, "{}: charter review must be FROM {}, the charter owner's tier reviewer{}"),
    ('h27_commission_precompute', 3362, '{}: grant PARENT_DISPATCH_ID is mandatory and must resolve the latest approving review{}'),
    ('h27_commission_precompute', 3373, '{}: grant parent {} does not equal latest charter review {}'),
    ('h27_commission_precompute', 3378, '{}: grant parent {} resolves to {}, which is not the latest charter review{}'),
    ('h27_commission_precompute', 3385, '{}: selected charter review {} lacks a usable PARENT_DISPATCH_ID{}'),
    ('h27_commission_precompute', 3396, '{}: approval parent {} resolves to {}, which is not the charter revision{}'),
    ('h27_commission_precompute', 3413, '{}: grant FROM must equal the master-planner address selected authorization TO{}'),
    ('h27_commission_precompute', 3423, '{}: grant equality surface is not byte-equal across selected authorization, charter revision, approval, and grant{}'),
    ('h27_commission_precompute', 3432, '{}: commissioned pair receipt carries DELEGATED_DISPATCH_AUTHORITY: yes; self-grant is prohibited{}'),
    ('h27_commission_precompute', 3439, '{}: commissioned pair receipt FROM {} does not equal COMMISSION_TO {}'),
    ('h27_commission_precompute', 3447, '{}: commission {} has no earlier grant-universe member{}'),
    ('h27_commission_precompute', 3453, '{}: commission {} has {} grant-universe candidates at the latest order position; ambiguity fails closed{}'),
    ('h27_commission_precompute', 3463, '{}: selected grant-universe member {} has conflicting {} occurrences; universe selection refuses first-value resolution{}'),
    ('h27_commission_precompute', 3490, '{}: latest grant-universe member {} fails stage-(c) shape; marker-bearing malformed grant shadows and fails{}'),
    ('h27_commission_precompute', 3512, '{}: grant PARENT_DISPATCH_ID is mandatory and must resolve an approving review{}'),
    ('h27_commission_precompute', 3524, '{}: selected latest charter revision <none> fails stage-(b) shape{}'),
    ('h27_commission_precompute', 3601, '{}: selected grant does not parent to the latest charter review before the grant{}'),
    ('h27_commission_precompute', 3628, '{}: approval parent {} does not resolve to the latest charter revision before the review{}'),
    ('h27_commission_precompute', 3643, '{}: commission machine engaged but relay is not consumed by any Task 9.5a stage{}'),
    ('h27_foreign_lock_errors', 2649, '{}: DESIGN_LOCK_ID {} has {} same-position latest origins for owner {}; lock resolution fails closed{}'),
    ('h27_foreign_lock_errors', 2659, '{}: foreign origin {} has conflicting {} occurrences; lock lifecycle refuses first-value resolution{}'),
    ('h27_foreign_lock_errors', 2671, '{}: foreign origin {} requires DESIGN_RECORD_KIND{}'),
    ('h27_foreign_lock_errors', 2674, '{}: foreign {} may not originate from reviewer seat {} in PHASE {}'),
    ('h27_foreign_lock_errors', 2682, '{}: foreign design-doc origin {} must be planner-seat PHASE DESIGN with AUTHORITY: design-only{}'),
    ('h27_foreign_lock_errors', 2690, '{}: foreign audit-record origin {} must be planner-seat PHASE AUDIT with AUTHORITY: review-only or report-only{}'),
    ('h27_foreign_lock_errors', 2694, '{}: foreign origin {} does not resolve lock identity {}'),
    ('h27_foreign_lock_errors', 2711, '{}: foreign DESIGN_LOCK_ID {} has no earlier DESIGN-REVIEW parented to latest origin {}'),
    ('h27_foreign_lock_errors', 2717, '{}: latest origin {} has {} same-position latest DESIGN-REVIEW candidates; lock resolution fails closed{}'),
    ('h27_foreign_lock_errors', 2730, '{}: foreign approval {} has conflicting {} occurrences; lock lifecycle refuses first-value resolution{}'),
    ('h27_foreign_lock_errors', 2739, '{}: foreign approval {} must be FROM {}, the same-owner tier reviewer{}'),
    ('h27_foreign_lock_errors', 2745, '{}: foreign approval {} requires DESIGN_RECORD_KIND equal to origin kind {}'),
    ('h27_foreign_lock_errors', 2750, '{}: foreign approval {} DESIGN_RECORD_KIND {} does not equal origin kind {}'),
    ('h27_foreign_lock_errors', 2756, '{}: latest foreign approval {} requires DESIGN_REVIEW_VERDICT: approve; got {}'),
    ('h27_foreign_lock_errors', 2762, '{}: consumer DESIGN_RECORD_KIND {} does not equal foreign origin kind {}'),
    ('h27_lock_lifecycle_precompute', 2797, '{}: DESIGN_LOCK_ID {} resolves to both pair and master/domain origin groups; lock routing fails closed{}'),
    ('h27_lock_lifecycle_precompute', 2803, '{}: DESIGN_LOCK_ID {} resolves to {} master/domain owner groups; lock routing fails closed{}'),
    ('h27_lock_lifecycle_precompute', 2808, '{}: master/domain-seat consumer DESIGN_LOCK_ID {} has no resolvable earlier master/domain origin{}'),
    ('h27_master_seat_errors', 964, '{field} carries {} distinct values across {} occurrences; an authority-critical field is fail-closed unless exactly one distinct value is present'),
    ('h27_master_seat_errors', 977, '{field} carries {} distinct values across {} occurrences; an authority-critical field is fail-closed unless exactly one distinct value is present (DD-v29-master-authority-20260809 rule 5)'),
    ('h27_master_seat_errors', 984, 'master-tier seat {} may not carry DISPATCH IMPL: execution authority never enters the master tier (DD-v29-master-authority-20260809: token prohibition)'),
    ('h27_master_seat_errors', 989, 'master-tier seat {} may not carry DISPATCH MERGE: execution authority never enters the master tier (DD-v29-master-authority-20260809: token prohibition)'),
    ('h27_master_seat_errors', 994, 'master-tier seat {} may not use DESIGN_RECORD_KIND: direct-override: that record kind stays on the operator/orchestrator chain (DD-v29-master-authority-20260809 cross-seat rule 2)'),
    ('h27_receiving_seat_errors', 2494, '{}: rule 3e gate: {} carries {} distinct values across {} occurrences; a conflicting discriminator contributes no passing operand (DD-v29-master-authority-20260809 rule 5)'),
    ('h27_receiving_seat_errors', 2510, '{}: DELEGATED_DISPATCH_AUTHORITY: yes addressed to master/domain seat {}; the tier never receives delegated dispatch authority (DD-v29-master-authority-20260809 cross-seat rule 3e)'),
    ('lint_file', 1361, 'phase/authority inconsistent: PHASE={}, AUTHORITY={}'),
    ('lint_file', 1381, 'DISPATCH IMPL requires a TO address'),
    ('lint_file', 1383, 'DISPATCH IMPL requires exactly one TO addressee'),
    ('lint_file', 1385, 'DISPATCH IMPL requires TO to be exactly one implementer-role address'),
    ('lint_file', 1399, 'DISPATCH MERGE is valid only in PHASE: MERGE-GATE relay files'),
    ('lint_file', 1403, 'DISPATCH MERGE requires exactly one TO addressee'),
    ('lint_file', 1412, 'DISPATCH MERGE FROM must be operator, orchestrator, or an orchestrator-planner-role address'),
    ('lint_file', 1417, 'duplicate/conflicting merge authorization; the grant of record carries exactly one verdict line'),
    ('lint_file', 1429, 'DISPATCH IMPL appears inline on line {}; dispatch token is valid only bare/unfenced/un-backticked and alone on its own line'),
    ('lint_file', 1433, 'DISPATCH IMPL appears inside fenced code on line {}; quoted/fenced tokens are inert'),
    ('lint_file', 1523, 'delegated DISPATCH IMPL missing SCOPE_DIFF'),
    ('lint_file', 1526, 'unparseable SCOPE_DIFF row: {}'),  # delegated SCOPE_DIFF block; text from parse_marked_rows
    ('lint_file', 1529, "delegated DISPATCH IMPL requires SCOPE_DIFF with >=1 parsed '<path> -> in|OUT' row; a vacuous or structured-none diff does not authorize dispatch"),
    ('lint_file', 1531, 'SCOPE_DIFF_RESULT: all-in inconsistent with an OUT row'),
    ('lint_file', 1533, 'delegated DISPATCH IMPL missing SCOPE_DIFF_RESULT'),
    ('lint_relay_root', 4445, '{}: DESIGN_LOCK_ID present with design-review context but DESIGN_RECORD_KIND is missing'),
    ('lint_relay_root', 4450, '{}: pair Planner cannot use DESIGN_RECORD_KIND: direct-override; only operator/orchestrator/orchestrator-planner authority may override design review'),
    ('lint_relay_root', 4456, '{}: DESIGN_RECORD_KIND: audit-record conflicts with observable same-owner DESIGN relay carrying DESIGN_DOC_ID'),
    ('lint_relay_root', 4472, '{}: DESIGN_LOCK_ID {} has no earlier same-owner DESIGN relay carrying matching DESIGN_DOC_ID'),
    ('lint_relay_root', 4478, '{}: design-doc PLAN requires PARENT_DISPATCH_ID to the approving DESIGN-REVIEW relay'),
    ('lint_relay_root', 4482, '{}: design-doc PLAN parent {} does not resolve to a relay in this lineage'),
    ('lint_relay_root', 4493, '{}: DESIGN-REVIEW parent must have DESIGN_REVIEW_VERDICT: approve'),
    ('lint_relay_root', 4498, '{}: DESIGN-REVIEW parent lacks a resolvable DESIGN parent'),
    ('lint_relay_root', 4533, '{}: pair-Planner DISPATCH IMPL FROM owner does not match TO implementer owner'),
    ('lint_relay_root', 4536, '{}: pair-Planner DISPATCH IMPL requires PARENT_DISPATCH_ID to an approving PLAN-REVIEW relay; absence is not a delegated-dispatch escape hatch'),
    ('lint_relay_root', 4551, '{}: DISPATCH IMPL parent {} is held by {} relays ({}); none is an earlier PLAN-REVIEW relay from {}.implementer'),
    ('lint_relay_root', 4555, '{}: DISPATCH IMPL parent {} does not resolve to a relay in this lineage'),
    ('lint_relay_root', 4558, '{}: {} relays under {} qualify as the PLAN-REVIEW parent; selected latest {}; candidates: {}'),
    ('lint_relay_root', 4563, '{}: DISPATCH IMPL parent {} is not earlier than the dispatch relay'),
    ('lint_relay_root', 4565, '{}: DISPATCH IMPL parent must be an earlier PLAN-REVIEW relay with verdict approve'),
    ('lint_relay_root', 4568, '{}: PLAN-REVIEW parent must be FROM {}.implementer'),
    ('lint_relay_root', 4585, '{}: PLAN-REVIEW parent lacks a resolvable pair-Planner PLAN parent'),
    ('lint_relay_root', 4588, '{}: {} relays under {} qualify as the PLAN parent; selected latest {}; candidates: {}'),
    ('lint_relay_root', 4593, '{}: pair-Planner PLAN parent is not earlier than the PLAN-REVIEW relay'),
    ('lint_relay_root', 4595, '{}: PLAN-REVIEW parent must point to a PLAN relay'),
    ('lint_relay_root', 4598, "{}: PLAN-REVIEW must review the pair Planner's PLAN, not a CC'd orchestrator dispatch"),
    ('lint_relay_root', 4600, '{}: pair-Planner PLAN must address the Implementer in TO for review'),
    ('lint_relay_root', 4621, '{}: IMPL report with substantive actions requires PARENT_DISPATCH_ID to the addressed DISPATCH IMPL relay'),
    ('lint_relay_root', 4634, '{}: IMPL report parent {} is held by {} relays ({}); none is an earlier DISPATCH IMPL relay addressed to {}'),
    ('lint_relay_root', 4641, '{}: IMPL report parent {} is held by 1 relays ({}); none is an earlier DISPATCH IMPL relay addressed to {}'),
    ('lint_relay_root', 4650, '{}: IMPL report parent must be a DISPATCH IMPL relay'),
    ('lint_relay_root', 4659, '{}: IMPL report FROM {} is not the addressee of the parent DISPATCH IMPL relay'),
    ('lint_relay_root', 4673, '{}: relay claims a merge/merge commit without an earlier MERGE-GATE authorization relay with the same DISPATCH_ID'),
    ('lock_digest_shape_errors', 2071, '{} value {} is not a 64-hex lowercase sha256 digest'),
    ('lock_digest_shape_errors', 2073, '{} declared with no {} to locate the artifact'),
    ('lock_digest_shape_errors', 2077, '{} value {} is not a bare filename stem'),
)


def pattern(function, template):
    parts = re.split(r'(\{field\}|\{\})', template)
    body = ''.join(FIELD if part == '{field}' else '.*' if part == '{}' else re.escape(part)
                   for part in parts)
    prefix = r'(?:\S+: )?' if function in PER_FILE else ''
    return re.compile(prefix + body, re.S)


PATTERNS = tuple((function, line, pattern(function, template)) for function, line, template in SITES)


def deleted_site(message):
    """The (function, line) of the first deleted site whose template the whole message matches, or None."""
    return next(((function, line) for function, line, regex in PATTERNS if regex.fullmatch(message)), None)


def surviving(messages):
    """The messages, in order, less those that a deleted site emitted."""
    return [message for message in messages if deleted_site(message) is None]
