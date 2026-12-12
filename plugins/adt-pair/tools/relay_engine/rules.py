"""Engine relay structure rules for agentic-dev-team relay files.

This linter checks relay shape, enums, addressing, phase/authority consistency,
downgrade field ordering, read-only status proof substance, delegated dispatch
structure, addressed merge-token authorization, review-fold scope artifacts,
relay report-field grammar, role/FROM consistency, mandatory pair-Planner parent-lineage shape, and orchestrator-reviewer visibility for authority-bearing orchestrator relays.
It does not verify whether claims are true.
"""
from __future__ import annotations

import datetime
from dataclasses import dataclass
from contextlib import contextmanager
from collections import OrderedDict
import threading
from contextvars import ContextVar
import errno
import hashlib
import os
import re
import selectors
import subprocess
import signal
import time
import stat
import sys
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Tuple

from relay_engine import strings

# Relay filename timestamps must name the real authoring time. Wall-clock drift
# is a fabrication risk, not a cosmetic one: a stamp the author invented makes the
# append-only trail unorderable and lets a relay appear to precede its own parent.
# The stamp is checked for (a) being a real date/time and (b) being close to the
# clock at authoring time. Freshness is only enforced where it is meaningful --
# on explicitly-linted files (the authoring path) -- never on a historical sweep.
FILENAME_TS_RE = re.compile(r"(\d{8})[-T]?(\d{6})(Z?)")
DEFAULT_MAX_DRIFT_MINUTES = 2
INDEX_TIME_FORMATS = (
    "%Y%m%d-%H%M%S", "%Y%m%d-%H%M%SZ", "%Y%m%dT%H%M%SZ",
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%SZ",
)
# Position-based strictness boundary for an append-only index. Rows *after* the
# marker line must be non-decreasing and at/after the marker's own stamp; rows
# before it are grandfathered history (see --index-audit). Position, not value,
# defines the boundary -- a value-based cutoff would be defeated by pre-existing
# rows stamped in the future, which would force every later row to keep matching
# the fabrication instead of the real clock.
INDEX_MONOTONIC_MARKER_RE = re.compile(
    r"<!--\s*relay-lint:\s*monotonic-from\s+(\S[^>]*?)\s*-->", re.IGNORECASE
)

ROLE_VALUES = {
    "Planner", "Implementer", "Orchestrator Planner", "Orchestrator Reviewer", "Reviewer",
    "Downstream Implementer",
    "Master Planner", "Master Reviewer", "Domain Planner", "Domain Reviewer",
    "Pair Planner", "Pair Implementer",
    "Operator",
}
PHASE_VALUES = {
    "AUDIT", "DESIGN", "DESIGN-REVIEW", "PLAN", "PLAN-REVIEW", "IMPL", "REVIEW-FOLD",
    "MERGE-GATE", "LIVE-VERIFY", "SITREP", "RECONCILE",
    "BOOT",
}
AUTHORITY_VALUES = {
    "read-only", "plan-only", "design-only", "review-only", "implementation",
    "fold-in-only", "merge-gated", "live-verify", "report-only",
    "design-only for Planner; read-only challenge/answers for Implementer",
    "seat-registration",
}
CEREMONY_VALUES = {"tiny", "small", "medium", "large", "production-risk"}
EVIDENCE_VALUES = {"E1", "E2", "E3", "E4"}
ADDRESS_ROLE_VALUES = {
    "planner", "implementer", "orchestrator-planner", "orchestrator-reviewer", "reviewer",
    "master-planner", "master-reviewer", "domain-planner", "domain-reviewer",
    "pair-planner", "pair-implementer",
}
SPECIAL_ADDRESS_VALUES = {"orchestrator", "operator"}
VERDICT_VALUES = {
    "merge-blocked", "merged-not-deployed", "deployed-not-live-verified",
    "failed-live-verification", "complete", "human-decision-required",
}
SCAN_RESULT_VALUES = {"all-no", "trigger-present", "unknown-present"}
DESIGN_RECORD_KIND_VALUES = {"design-doc", "audit-record", "direct-override"}
DESIGN_REVIEW_VERDICT_VALUES = {"approve", "must-revise", "reject-narrow", "human-decision-required"}
PLACEHOLDER_RE = re.compile(r"^<[^<>]+>$")
ABSENCE_WORD_RE = re.compile(r"^(unavailable|none|e0/unverified|unverified|n/?a|n\.a\.)\b", re.IGNORECASE)
STRUCTURED_ABSENT_RE = re.compile(r"^(unavailable|none|e0/unverified|unverified|n/?a|n\.a\.)\s*[—–-]+\s*\S", re.IGNORECASE)
HUMAN_GATE_BARE_YES = re.compile(r"^yes[ \t—–:-]*$")
SCOPE_DIFF_ROW_RE = re.compile(r"^\s*-\s+(\S.*?)\s*(?:->|:)\s*(in|out)\s*$", re.IGNORECASE)
READ_ONLY_PHASES = {"AUDIT", "DESIGN", "DESIGN-REVIEW", "PLAN", "PLAN-REVIEW", "RECONCILE", "SITREP"}
ROW_BEARING_HEADERS = ("SCOPE_DIFF", "SCOPE_DIFF_RESULT", "FOLD_SCOPE", "FOLD_SCOPE_RESULT")
ROLE_TO_ADDRESS_ROLE = {
    "Planner": "planner",
    "Implementer": "implementer",
    "Orchestrator Planner": "orchestrator-planner",
    "Orchestrator Reviewer": "orchestrator-reviewer",
    "Reviewer": "reviewer",
    "Downstream Implementer": "implementer",
    "Master Planner": "master-planner",
    "Master Reviewer": "master-reviewer",
    "Domain Planner": "domain-planner",
    "Domain Reviewer": "domain-reviewer",
    "Pair Planner": "pair-planner",
    "Pair Implementer": "pair-implementer",
    # H32 (192606 ruling): ROLE is author-truth; where a special address
    # authors, the enum grows rather than borrowing a seat fiction. Operator
    # classes to the operator special address.
    "Operator": "operator",
}
# D3: the pair tier gains a prefix; bare legacy forms stay valid permanently.
# Gates compare canonical roles so pair-planner/planner are one seat-role.
PAIR_ROLE_CANONICAL = {"pair-planner": "planner", "pair-implementer": "implementer"}


_GIT_LOCAL_ENV_VARS = frozenset({
    'GIT_ALTERNATE_OBJECT_DIRECTORIES',
    'GIT_CONFIG_PARAMETERS',
    'GIT_CONFIG_COUNT',
    'GIT_OBJECT_DIRECTORY',
    'GIT_DIR',
    'GIT_WORK_TREE',
    'GIT_IMPLICIT_WORK_TREE',
    'GIT_GRAFT_FILE',
    'GIT_INDEX_FILE',
    'GIT_PREFIX',
    'GIT_SHALLOW_FILE',
    'GIT_COMMON_DIR',
})


def _git_child_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items()
            if key not in _GIT_LOCAL_ENV_VARS}


def canonical_role(role: str | None) -> str | None:
    return PAIR_ROLE_CANONICAL.get(role, role) if role is not None else None


LINEAGE_DIRECT_FROM_ROLES = {"operator", "orchestrator", "orchestrator-planner"}
MASTER_TIER_ROLES = {"master-planner", "master-reviewer", "domain-planner", "domain-reviewer"}
H27_CONFLICT_FIELDS = (
    "AUTHORITY", "PHASE", "FROM", "TO", "DESIGN_DOC_ID", "DESIGN_LOCK_ID",
    "DESIGN_RECORD_KIND", "DESIGN_REVIEW_VERDICT", "DELEGATED_DISPATCH_AUTHORITY",
    "DISPATCH_ID", "PARENT_DISPATCH_ID", "COMMISSION_AUTHORIZATION", "COMMISSION_ID",
    "COMMISSION_SCOPE", "COMMISSION_TO", "CHARTER_DOC_ID",
)
H27_TEMPLATE_MASTER_TIER_FROM_RE = re.compile(
    r"^<[A-Za-z][A-Za-z0-9_-]*>\.(master-planner|master-reviewer|domain-planner|domain-reviewer)$"
)

CANONICAL_SCAN_ROWS = [
    "authz/tenant/RLS/permissions/secrets",
    "migration/backfill/destructive-write/canonical-data-repair",
    "money/inventory/orders/planning/accounting/trust-critical-state",
    "AI-or-automation-acts-downstream",
    "worker/scheduler/queue/retry/async-side-effect",
    "cross-repo/service-contract/generated-schema/shared-API-event",
    "user-visible-control-with-materializer/downstream-consumer",
    "test-runtime-role-mismatch",
    "broad-scope-expansion/ambiguous-product-semantics/residual-risk/live-verify-skip",
]
CANONICAL_SCAN_ROWS_NORMALIZED = {row.lower(): row for row in CANONICAL_SCAN_ROWS}

# Allowed authority hints by phase. Some templates combine semicolon-separated authorities.
PHASE_AUTHORITY_ALLOWED = {
    "BOOT": {"seat-registration"},
    "AUDIT": {"read-only", "review-only", "report-only"},
    "DESIGN": {"design-only", "read-only", "review-only", "plan-only"},
    "DESIGN-REVIEW": {"review-only", "read-only"},
    "PLAN": {"plan-only", "read-only", "review-only"},
    "PLAN-REVIEW": {"review-only", "read-only", "plan-only"},
    "IMPL": {"implementation"},
    "REVIEW-FOLD": {"fold-in-only", "implementation"},
    "MERGE-GATE": {"merge-gated", "review-only", "report-only"},
    "LIVE-VERIFY": {"live-verify", "report-only"},
    "SITREP": {"report-only", "read-only"},
    "RECONCILE": {"review-only", "report-only", "read-only"},
}

MIN_HEADER_FIELDS = [
    "ROLE", "PHASE", "AUTHORITY", "DISPATCH_ID", "CEREMONY_TIER",
    "EVIDENCE_TARGET", "HUMAN_GATE_REQUIRED",
]

FAMILY_IDS = frozenset((
    "file.lint", "lineage.row-truth", "lineage.lock-path",
))


@dataclass(frozen=True)
class Finding:
    id: str
    lint_severity: str
    subject: str
    operands: tuple[str, ...]
    params: dict
    message: str


def _structural(check_id, subject, message, *, operands=(), params=None,
                severity="error"):
    return Finding(check_id, severity, str(subject),
                   tuple(sorted(set(str(value) for value in operands))),
                   {} if params is None else dict(params), message)


class LintResult:
    def __init__(self) -> None:
        self.errors: List[str] = []
        self.warnings: List[str] = []
        self.findings: List[Finding] = []

    def error(self, msg: str, *, check_id=None, subject=None,
              operands=(), params=None) -> None:
        self.errors.append(msg)
        if check_id is not None:
            self.findings.append(_structural(check_id, subject, msg,
                                            operands=operands, params=params))

    def warn(self, msg: str, *, check_id=None, subject=None,
             operands=(), params=None) -> None:
        self.warnings.append(msg)
        if check_id is not None:
            self.findings.append(_structural(check_id, subject, msg,
                                            operands=operands, params=params,
                                            severity="warn"))

    def add_finding(self, finding: Finding) -> None:
        if not isinstance(finding, Finding):
            raise TypeError("structural emission requires a Finding")
        if finding.lint_severity not in ("error", "warn"):
            raise ValueError("unknown finding severity")
        target = self.errors if finding.lint_severity == "error" else self.warnings
        target.append(finding.message)
        self.findings.append(finding)

    @property
    def ok(self) -> bool:
        return not self.errors


def read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return path.read_text(errors="replace")


_PARSE_CACHE_BUDGET = 32 * 1024 * 1024
# Covers the ordered mapping bookkeeping and the stored result/size pair.
_PARSE_ENTRY_OVERHEAD = 192
_PARSE_SCOPE = threading.local()


def _parse_product_bytes(value):
    size = sys.getsizeof(value)
    if isinstance(value, tuple):
        return size + sum(_parse_product_bytes(item) for item in value)
    if isinstance(value, dict):
        return size + sum(_parse_product_bytes(key) + _parse_product_bytes(item)
                          for key, item in value.items())
    return size


class _ParseCache:
    def __init__(self):
        self.entries = OrderedDict()
        self.bytes_used = 0
        self.peak_bytes = 0

    def get_or_compute(self, key, compute, args):
        hit = self.entries.get(key)
        if hit is not None:
            self.entries.move_to_end(key)
            return hit[0]
        value = compute(*args)
        size = (_PARSE_ENTRY_OVERHEAD + _parse_product_bytes(key)
                + _parse_product_bytes(value))
        if size > _PARSE_CACHE_BUDGET:
            return value
        while self.bytes_used + size > _PARSE_CACHE_BUDGET:
            _, (_, evicted_size) = self.entries.popitem(last=False)
            self.bytes_used -= evicted_size
        self.entries[key] = value, size
        self.bytes_used += size
        self.peak_bytes = max(self.peak_bytes, self.bytes_used)
        return value

    def clear(self):
        self.entries.clear()
        self.bytes_used = 0


@contextmanager
def parse_scope():
    """Share parse products only within the current synchronous operation."""
    active = getattr(_PARSE_SCOPE, "active", None)
    if active is not None:
        yield active
        return
    active = _ParseCache()
    _PARSE_SCOPE.active = active
    try:
        yield active
    finally:
        active.clear()
        del _PARSE_SCOPE.active


def _parse_product(kind, compute, *args):
    active = getattr(_PARSE_SCOPE, "active", None)
    if active is None:
        return compute(*args)
    return active.get_or_compute((kind, args), compute, args)


def strip_fenced_blocks(text: str) -> str:
    return _parse_product("fenced", _strip_fenced_blocks_uncached, text)


def _strip_fenced_blocks_uncached(text: str) -> str:
    out: List[str] = []
    in_fence = False
    for line in text.splitlines():
        if re.match(r"^\s*```", line):
            in_fence = not in_fence
            out.append("")
            continue
        out.append("" if in_fence else line)
    return "\n".join(out)


def strip_inline_code_spans(text: str) -> str:
    """Remove single-line Markdown inline-code spans.

    Operational dispatch tokens inside backticks are quoted mentions, not
    authority. This intentionally keeps fenced-code stripping separate so
    normal relay parsing can still operate on non-token fields.
    """
    return "\n".join(re.sub(r"`[^`\n]*`", "", line) for line in text.splitlines())


def operational_token_text(text: str) -> str:
    return strip_inline_code_spans(strip_fenced_blocks(text))


GENERIC_FIELD_HEADER_RE = re.compile(r"^[A-Z][A-Z0-9_-]*:\s*")


def duplicate_row_bearing_header_errors(text: str) -> List[str]:
    """Detect multiple operational SCOPE_DIFF/FOLD_SCOPE blocks.

    The relay report of record carries exactly one row-bearing block and one
    matching RESULT block. Honest quoting belongs in fenced or backticked text,
    which is stripped from operational text before this check.
    """
    op = operational_token_text(text)
    errors: List[str] = []
    for header in ROW_BEARING_HEADERS:
        matches = list(re.finditer(rf"^{re.escape(header)}\s*:", op, flags=re.IGNORECASE | re.MULTILINE))
        if len(matches) > 1:
            errors.append(f"duplicate {header} block; the report of record carries exactly one")
    return errors


def ambiguous_continuation_errors(text: str, header: str) -> List[str]:
    """Find indented continuation-looking lines after a blank-closed field block.

    Field blocks are contiguous: they end at the first blank line or the
    next ALL-CAPS header. An indented non-header line after that blank is
    ambiguous because weak agents can hide a continuation-line action claim
    below the boundary. This is a structural error, not a truth check.
    """
    lines = sanitized_text(text).splitlines()
    header_re = re.compile(rf"^{re.escape(header)}:\s*", re.IGNORECASE)
    errors: List[str] = []
    in_block = False
    for idx, line in enumerate(lines):
        if header_re.match(line):
            in_block = True
            continue
        if not in_block:
            continue
        if GENERIC_FIELD_HEADER_RE.match(line):
            in_block = False
            continue
        if not line.strip():
            in_block = False
            j = idx + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            if j < len(lines):
                nxt = lines[j]
                if nxt[:1].isspace() and not GENERIC_FIELD_HEADER_RE.match(nxt):
                    errors.append(
                        f"{header} has ambiguous indented continuation after a blank line at line {j + 1}; field blocks must be contiguous"
                    )
            continue
    return errors




def detached_row_errors(text: str) -> List[str]:
    """Find row-shaped lines outside their row-bearing field block.

    A line such as '- file -> out' visually reads as part of SCOPE_DIFF or
    FOLD_SCOPE even when a blank line or RESULT header has closed the block.
    Truth-agnostic lint treats that as structural ambiguity for row-bearing
    blocks. Flush-left prose remains outside this check.
    """
    errors: List[str] = []
    lines = operational_token_text(text).splitlines()
    header_re = GENERIC_FIELD_HEADER_RE
    for header in ("SCOPE_DIFF", "FOLD_SCOPE"):
        result_re = re.compile(rf"^{header}_RESULT\s*:", re.IGNORECASE)
        header_line_re = re.compile(rf"^{re.escape(header)}\s*:", re.IGNORECASE)
        for start, line in enumerate(lines):
            if not header_line_re.match(line):
                continue
            i = start + 1
            # Consume the contiguous block body until a blank line or any header.
            while i < len(lines) and lines[i].strip() and not header_re.match(lines[i]):
                i += 1
            # Continue scanning the post-block window until the next real header,
            # but pass through this block's own RESULT header so PB/FD11-style
            # trailing rows directly under RESULT are visible.
            while i < len(lines) and (not header_re.match(lines[i]) or result_re.match(lines[i])):
                if SCOPE_DIFF_ROW_RE.match(lines[i]):
                    errors.append(f"row-shaped line outside the {header} block: {lines[i].strip()!r}; rows must sit contiguously under their header")
                i += 1
    return errors


def block_start_index(text: str, header: str) -> int:
    """Line index of the first 'HEADER:' line in operational text, or -1."""
    for i, line in enumerate(operational_token_text(text).splitlines()):
        if re.match(rf"^{re.escape(header)}\s*:", line):
            return i
    return -1


def substantive_actions_ref(text: str, fields: Dict[str, str]) -> bool:
    """ACTIONS_GIT_REF is present with real content.

    A one-line structured absence such as 'none — no edits made' is an absence
    report, not a fold action. If refs appear on continuation lines after an
    absence prefix, the record is substantive and must be scoped.
    """
    if "ACTIONS_GIT_REF" not in fields:
        return False
    content = field_block_content(text, "ACTIONS_GIT_REF")
    if not content:
        return False
    return not (STRUCTURED_ABSENT_RE.match(content) and len(content.splitlines()) == 1)


def remove_named_block(text: str, header: str) -> str:
    lines = text.splitlines()
    out: List[str] = []
    in_block = False
    header_re = re.compile(rf"^{re.escape(header)}:\s*", re.IGNORECASE)
    for line in lines:
        if header_re.match(line):
            in_block = True
            out.append("")
            continue
        if in_block and (not line.strip() or GENERIC_FIELD_HEADER_RE.match(line)):
            in_block = False
        out.append("" if in_block else line)
    return "\n".join(out)


def sanitized_text(text: str) -> str:
    return strip_fenced_blocks(text)


def h27_occurrences(text: str, key: str) -> List[str]:
    """Every own-line occurrence of key over fence-sanitized lines."""
    return list(_h27_occurrences_cached(text, key))


def _h27_occurrences_cached(text: str, key: str):
    return _parse_product("occurrences", _h27_occurrences_uncached, text, key)


def _h27_occurrences_uncached(text: str, key: str):
    out: List[str] = []
    pat = re.compile(r"^" + re.escape(key) + r":\s*(.*)$")
    for line in sanitized_text(text).splitlines():
        m = pat.match(line.rstrip())
        if m:
            out.append(m.group(1).strip())
    return tuple(out)


def extract_named_block(text: str, header: str) -> str:
    """Return a contiguous FIELD: block.

    Blocks include the field line plus continuation lines until the first blank
    line or the next ALL-CAPS header field.

    Header fields in relays may be written either inline::

        ACTIONS_GIT_REF: merge=abc123 target_contains=yes

    or as a continuation block::

        ACTIONS_GIT_REF:
          commit abc123 — merged to master

    The merge-claim check needs the whole standardized field block, not only
    the same-line value harvested by ``header_fields``.
    """
    lines = sanitized_text(text).splitlines()
    block: List[str] = []
    in_block = False
    header_re = re.compile(rf"^{re.escape(header)}:\s*", re.IGNORECASE)
    for line in lines:
        if header_re.match(line):
            in_block = True
            block.append(line)
            continue
        if in_block and (not line.strip() or GENERIC_FIELD_HEADER_RE.match(line)):
            break
        if in_block:
            block.append(line)
    return "\n".join(block)


def field_block_content(text: str, header: str) -> str:
    """Return same-line value plus continuation lines of a FIELD: block, stripped."""
    block = extract_named_block(text, header)
    if not block:
        return ""
    lines = block.splitlines()
    first = re.sub(rf"^{re.escape(header)}:\s*", "", lines[0], flags=re.IGNORECASE)
    return "\n".join([first] + lines[1:]).strip()


def report_field_error(text: str, header: str) -> str | None:
    """Strict-mode substance check for a report-of-record field.

    Empty fields, placeholders, and reason-less reserved absence words are lint
    errors. Structured absence with a reason is allowed for FINAL_GIT_STATUS_SHORT
    and ACTIONS_GIT_REF; SCOPE_DIFF has its own row grammar and no structured-none
    escape for delegated dispatch.
    """
    content = field_block_content(text, header)
    if not content:
        return f"{header} is empty; provide content or 'unavailable — <reason>' / 'none — <reason>'"
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    if lines and all(PLACEHOLDER_RE.match(line) for line in lines):
        return f"{header} carries a placeholder, not content; placeholders are valid only in --templates mode"
    if ABSENCE_WORD_RE.match(content) and not STRUCTURED_ABSENT_RE.match(content):
        return f"{header} uses a reserved absence word without a reason; use 'unavailable — <reason>' / 'none — <reason>'"
    return None


def parse_marked_rows(text: str, header: str) -> Tuple[List[Tuple[str, str]], List[str]]:
    """Parse '<path> -> in|out' rows under a field block.

    Unparseable non-blank lines are errors, never dropped. The error text
    interpolates the header so existing SCOPE_DIFF assertions stay byte-stable.
    """
    block = extract_named_block(text, header)
    rows: List[Tuple[str, str]] = []
    errors: List[str] = []
    for line in block.splitlines()[1:]:
        if not line.strip():
            continue
        m = SCOPE_DIFF_ROW_RE.match(line)
        if m:
            rows.append((m.group(1), m.group(2).lower()))
        else:
            errors.append(f"unparseable {header} row: {line.strip()!r}")
    return rows, errors


def parse_scope_diff_rows(text: str) -> Tuple[List[Tuple[str, str]], List[str]]:
    return parse_marked_rows(text, "SCOPE_DIFF")


def header_fields(text: str) -> Dict[str, str]:
    return dict(_header_fields_cached(text))


def _header_fields_cached(text: str):
    return _parse_product("headers", _header_fields_uncached, text)


def _header_fields_uncached(text: str):
    return _scan_header_fields(sanitized_text(text))


_HEADER_FIELD_RE = re.compile(r"^([A-Z][A-Z0-9_-]*):(.*)$")


def _scan_header_fields(text: str, dispatch_ids: list[str] | None = None) -> Dict[str, str]:
    fields: Dict[str, str] = {}
    for line in text.splitlines():
        m = _HEADER_FIELD_RE.match(line)
        if m:
            key, value = m.group(1), m.group(2).strip()
            fields.setdefault(key, value)
            if dispatch_ids is not None and key == "DISPATCH_ID":
                dispatch_ids.append(value)
    return fields


def history_headers(text: str) -> tuple[Dict[str, str], set[str]]:
    """Scan one predecessor for first fields and all operational dispatch IDs."""
    dispatch_ids: list[str] = []
    clean = _strip_fenced_blocks_uncached(text) if "```" in text else text
    fields = _scan_header_fields(clean, dispatch_ids)
    return fields, set(dispatch_ids)


def find_line(text: str, token: str) -> int | None:
    for i, line in enumerate(sanitized_text(text).splitlines(), start=1):
        if re.match(rf"^{re.escape(token)}:\s*", line):
            return i
    return None


def parse_scan_rows(text: str) -> Tuple[Dict[str, str], List[str]]:
    """Return normalized scan rows and structural row errors.

    ESCALATION_SCAN is a contiguous field block. Row values must begin with
    yes/no/unknown. Unparseable rows are returned as errors instead of being
    silently dropped.
    """
    rows: Dict[str, str] = {}
    errors: List[str] = []
    block = extract_named_block(text, "ESCALATION_SCAN")
    for line in block.splitlines()[1:]:
        if not line.strip():
            continue
        m = re.match(r"^\s*-\s*([^:]+):\s*(.*)$", line)
        if not m:
            errors.append(f"unparseable ESCALATION_SCAN row: {line.strip()!r}")
            continue
        raw_key = m.group(1).strip()
        raw_value = m.group(2).strip()
        norm_key = raw_key.lower()
        if norm_key not in CANONICAL_SCAN_ROWS_NORMALIZED:
            errors.append(f"non-canonical ESCALATION_SCAN row: {raw_key!r}")
            continue
        vm = re.match(r"^(yes|no|unknown)\b", raw_value, flags=re.IGNORECASE)
        if not vm:
            errors.append(f"ESCALATION_SCAN row {raw_key!r} has non-canonical value: {raw_value!r}")
            continue
        if norm_key in rows:
            errors.append(f"duplicate ESCALATION_SCAN row: {raw_key!r}")
        rows[norm_key] = vm.group(1).lower()
    return rows, errors


def enum_field(result: LintResult, fields: Dict[str, str], name: str, values: set[str], *, template_mode: bool) -> None:
    val = fields.get(name)
    if val is None:
        return
    if template_mode and ("<" in val or "|" in val):
        return
    if val not in values:
        result.error(f"{name} has non-canonical value: {val!r}")

def split_addresses(raw: str | None) -> List[str]:
    if raw is None or raw.strip() == "":
        return []
    return [part.strip() for part in raw.split(",")]


def address_role(address: str) -> str | None:
    val = address.strip()
    low = val.lower()
    if low in SPECIAL_ADDRESS_VALUES:
        return low
    m = re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]*\.([A-Za-z][A-Za-z0-9-]*)$", val)
    if not m:
        return None
    role = m.group(1).lower()
    return role if role in ADDRESS_ROLE_VALUES else None


def address_owner(address: str) -> str | None:
    val = address.strip()
    if val.lower() in SPECIAL_ADDRESS_VALUES:
        return val.lower()
    if "." not in val:
        return None
    role = address_role(val)
    if role is None:
        return None
    return val.rsplit(".", 1)[0].lower()


def addr_is(address: str | None, owner: str | None, role: str) -> bool:
    if address is None or owner is None:
        return False
    return address_owner(address) == owner and canonical_role(address_role(address)) == role


def is_implementer_address(address: str) -> bool:
    return canonical_role(address_role(address)) == "implementer"


def validate_address_fields(result: LintResult, fields: Dict[str, str], *, template_mode: bool) -> Dict[str, List[str]]:
    parsed: Dict[str, List[str]] = {}
    for name in ("FROM", "TO", "CC"):
        raw = fields.get(name)
        if raw is None:
            continue
        if template_mode and ("<" in raw or "|" in raw):
            parsed[name] = []
            continue
        addrs = split_addresses(raw)
        parsed[name] = addrs
        if not addrs:
            result.error(f"{name} address list is empty")
            continue
        if name == "FROM" and len(addrs) != 1:
            result.error("FROM must contain exactly one address")
        for addr in addrs:
            if address_role(addr) is None:
                result.error(f"{name} has invalid address {addr!r}; expected operator, orchestrator, or <owner>.<role>")
            elif addr != addr.lower():
                result.warn(f"{name} address {addr!r} is non-canonical case; addresses compare case-insensitively and canonicalize to lowercase")
    return parsed


def owners_in_addresses(addrs: List[str]) -> set[str]:
    owners = set()
    for addr in addrs:
        owner = address_owner(addr)
        if owner and owner not in SPECIAL_ADDRESS_VALUES:
            owners.add(owner)
    return owners


def normalized_addr(address: str | None) -> str:
    return (address or "").strip().lower()


def from_role(address: str | None) -> str | None:
    if not address:
        return None
    return address_role(address.strip())


def from_owner(address: str | None) -> str | None:
    if not address:
        return None
    return address_owner(address.strip())


def role_from_consistency_error(fields: Dict[str, str]) -> str | None:
    """Tripwire for proxy-authorship confusion.

    A relay's ROLE is the seat writing the relay. A non-special FROM address
    must carry the same role suffix. This does not prove identity; it catches
    the observed confusion-class failure where an agent was baited into writing
    a relay whose FROM was someone else's seat.
    """
    role = fields.get("ROLE")
    expected = ROLE_TO_ADDRESS_ROLE.get(role or "")
    if not expected:
        return None
    from_addrs = split_addresses(fields.get("FROM"))
    if len(from_addrs) != 1:
        return None
    actual = from_role(from_addrs[0])
    if actual in SPECIAL_ADDRESS_VALUES:
        special_expected = {
            "orchestrator": "orchestrator-planner",
            "operator": "operator",
        }[actual]
        if canonical_role(expected) != special_expected:
            return f"ROLE/FROM mismatch: ROLE={role!r} but FROM={from_addrs[0]!r}; do not proxy-author another seat's relay"
        return None
    if actual and canonical_role(actual) != canonical_role(expected):
        return f"ROLE/FROM mismatch: ROLE={role!r} but FROM={from_addrs[0]!r}; do not proxy-author another seat's relay"
    return None


def parse_row_evidence(text: str, header: str) -> set[str]:
    """Parse '<path> -> <evidence>' rows from a row-evidence block."""
    block = extract_named_block(text, header)
    paths: set[str] = set()
    for line in block.splitlines()[1:]:
        if not line.strip():
            continue
        m = re.match(r"^\s*-\s+(\S.*?)\s*(?:->|:)\s*(\S.*)$", line)
        if m and m.group(2).strip() and not PLACEHOLDER_RE.match(m.group(2).strip()):
            paths.add(m.group(1).strip())
    return paths


def row_evidence_errors(text: str, row_header: str, evidence_header: str) -> List[str]:
    rows, row_errors = parse_marked_rows(text, row_header)
    if row_errors:
        return []
    in_paths = [path for path, mark in rows if mark == "in"]
    if not in_paths:
        return []
    evidence_paths = parse_row_evidence(text, evidence_header)
    errors: List[str] = []
    if not evidence_paths:
        errors.append(f"{row_header} has IN rows but missing {evidence_header}; verify row truth against file/scope evidence, not row shape")
        return errors
    missing = [path for path in in_paths if path not in evidence_paths]
    for path in missing:
        errors.append(f"{evidence_header} missing evidence for IN row {path!r}")
    return errors


def dispatch_id_map(phases: List[Tuple[Path, Tuple[int, object, str], str, Dict[str, str], str]]) -> Dict[str, List[Tuple[Path, Tuple[int, object, str], str, Dict[str, str], str]]]:
    out: Dict[str, List[Tuple[Path, Tuple[int, object, str], str, Dict[str, str], str]]] = {}
    for item in phases:
        for did in set(h27_occurrences(item[4], "DISPATCH_ID")):
            out.setdefault(did, []).append(item)
    return out


def same_owner_addr(owner: str | None, role: str) -> str:
    return f"{owner}.{role}" if owner else ""


def relay_order_key(path: Path, root: Optional[Path] = None) -> Tuple[int, object, str]:
    stem = path.stem
    # Preferred: timestamp anywhere in protocol-ish filenames.
    m = re.search(r"(\d{8})[-T]?(\d{6})(?:Z)?", stem)
    if m:
        return (0, f"{m.group(1)}{m.group(2)}", path.name)
    # Legacy fixtures often use numeric prefixes.
    m = re.match(r"^(\d+)", stem)
    if m:
        return (1, int(m.group(1)), path.name)
    # Deterministic fallback: stable path ordering, never filesystem stat.
    if root is not None:
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            rel = path.as_posix()
    else:
        rel = path.as_posix()
    return (2, rel, path.name)


def _relay_selection_key(path: Path, root: Optional[Path] = None) -> Tuple[int, object, str, str]:
    """Order traversal or already-eligible rows, never test precedence."""
    try:
        tail = path.relative_to(root).as_posix() if root is not None else path.as_posix()
    except ValueError:
        tail = path.as_posix()
    return (*relay_order_key(path, root), tail)


def clock_now(is_utc: bool) -> datetime.datetime:
    if is_utc:
        return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    return datetime.datetime.now()


def parse_stamp(raw: str) -> Optional[datetime.datetime]:
    """Parse an index/marker timestamp in any accepted form; None if not a real time."""
    raw = raw.strip()
    for fmt in INDEX_TIME_FORMATS:
        try:
            return datetime.datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def filename_timestamp(name: str) -> Tuple[str, Optional[datetime.datetime], str, bool]:
    """Extract the relay filename stamp.

    Returns (status, dt, raw, is_utc) where status is "absent" (no stamp-shaped
    text), "invalid" (stamp-shaped but not a real date/time, e.g. minute 62), or
    "ok". A stamp-shaped-but-invalid name can never be ordered and no real clock
    ever produced it; template mode skips stamp checks entirely.
    """
    stem = Path(name).stem
    m = FILENAME_TS_RE.search(stem)
    if not m:
        return ("absent", None, "", False)
    raw = f"{m.group(1)}-{m.group(2)}"
    is_utc = bool(m.group(3))
    try:
        dt = datetime.datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
    except ValueError:
        return ("invalid", None, raw, is_utc)
    return ("ok", dt, raw, is_utc)


def drift_error(raw: str, dt: datetime.datetime, is_utc: bool, max_drift_minutes: int) -> Optional[str]:
    now = clock_now(is_utc)
    drift_min = (dt - now).total_seconds() / 60.0
    if abs(drift_min) <= max_drift_minutes:
        return None
    if abs(drift_min) >= 1440:
        magnitude = f"{abs(drift_min) / 1440.0:.1f} days"
    else:
        magnitude = f"{abs(drift_min):.0f} min"
    direction = "in the future" if drift_min > 0 else "in the past"
    zone = "UTC" if is_utc else "local"
    return (
        f"timestamp {raw} is {magnitude} {direction} of the {zone} clock "
        f"(now {now.strftime('%Y%m%d-%H%M%S')}, tolerance +/-{max_drift_minutes} min); "
        "stamp the relay with the real current time"
    )


def check_filename_timestamp(
    result: LintResult,
    path: Path,
    *,
    freshness: bool,
    max_drift_minutes: int,
    template_mode: bool,
) -> None:
    if template_mode:
        return
    status, dt, raw, is_utc = filename_timestamp(path.name)
    if status == "invalid":
        result.error(f"filename timestamp {raw} is not a real date/time")
        return
    if status == "absent":
        if freshness:
            result.error(
                "filename carries no YYYYMMDD-HHMMSS timestamp; authoring drift cannot be verified"
            )
        return
    if not freshness or dt is None:
        return
    msg = drift_error(raw, dt, is_utc, max_drift_minutes)
    if msg:
        result.error(f"filename {msg}")


def draft_shape_errors(text: str, *, separators_only: bool = False) -> list[str]:
    from relay_engine import envelope
    shape = envelope.first_separator(text) if separators_only else envelope.draft_shape(text)
    return [] if shape is None else [envelope.shape_message(shape)]


@parse_scope()
def lint_file(
    path: Path,
    *,
    template_mode: bool = False,
    freshness: bool = False,
    max_drift_minutes: int = DEFAULT_MAX_DRIFT_MINUTES,
    artifact_root: Path | None = None,
    _text: Optional[str] = None,
    _raw: bytes | None = None,
) -> LintResult:
    """Lint text while measuring the original body bytes.

    A supplied text snapshot without raw bytes falls back to re-encoding;
    that fallback cannot preserve original newlines or invalid UTF-8 bytes.
    """
    if _text is None:
        body = path.read_bytes()
        text = body.decode('utf-8', errors='replace').replace('\r\n', '\n').replace('\r', '\n')
        if _raw is None:
            _raw = body
    else:
        text = _text
    clean = sanitized_text(text)
    result = LintResult()
    fields = header_fields(text)
    for message in draft_shape_errors(text):
        result.error(message)

    if not template_mode:
        for _warning in plan_shape_warnings(path, text, fields, artifact_root, raw=_raw):
            result.warn(_warning)
        _ordinal_warning = plan_revision_ordinal_warning(fields)
        if _ordinal_warning is not None:
            result.warn(_ordinal_warning)

    check_filename_timestamp(
        result, path, freshness=freshness,
        max_drift_minutes=max_drift_minutes, template_mode=template_mode,
    )

    if not template_mode:
        for f in MIN_HEADER_FIELDS:
            if f not in fields:
                result.error(f"missing required header field {f}")

    enum_field(result, fields, "ROLE", ROLE_VALUES, template_mode=template_mode)
    enum_field(result, fields, "PHASE", PHASE_VALUES, template_mode=template_mode)
    enum_field(result, fields, "AUTHORITY", AUTHORITY_VALUES, template_mode=template_mode)
    enum_field(result, fields, "CEREMONY_TIER", CEREMONY_VALUES, template_mode=template_mode)
    enum_field(result, fields, "EVIDENCE_TARGET", EVIDENCE_VALUES, template_mode=template_mode)
    enum_field(result, fields, "DESIGN_RECORD_KIND", DESIGN_RECORD_KIND_VALUES, template_mode=template_mode)
    enum_field(result, fields, "DESIGN_REVIEW_VERDICT", DESIGN_REVIEW_VERDICT_VALUES, template_mode=template_mode)

    hg_value = fields.get("HUMAN_GATE_REQUIRED")
    if hg_value is not None and HUMAN_GATE_BARE_YES.fullmatch(hg_value.strip()):
        result.warn(
            "HUMAN_GATE_REQUIRED: yes carries no annotation naming its ask; "
            "annotate as 'yes — <the decision>'"
        )

    phase = fields.get("PHASE")

    validate_address_fields(result, fields, template_mode=template_mode)
    if not template_mode:
        mismatch = role_from_consistency_error(fields)
        if mismatch:
            result.error(mismatch)
    for err in duplicate_row_bearing_header_errors(text):
        result.error(err)
    for err in detached_row_errors(text):
        result.error(err)
    if not template_mode:
        for block_header in ("ACTIONS_GIT_REF", "FINAL_GIT_STATUS_SHORT", "ESCALATION_SCAN", "SCOPE_DIFF", "FOLD_SCOPE"):
            if block_header in fields:
                for err in ambiguous_continuation_errors(text, block_header):
                    result.error(err)
    dispatch_id_conflict = h27_conflict_message(text, "DISPATCH_ID")
    if dispatch_id_conflict:
        result.error(dispatch_id_conflict)

    # Merge/live verdict enum when structurally visible.
    verdict = fields.get("MERGE_LIVE_VERDICT") or fields.get("VERDICT")
    if verdict and verdict not in VERDICT_VALUES and not template_mode:
        # Only enforce if it looks like a merge/live verdict, not arbitrary audit verdict text.
        if phase in {"MERGE-GATE", "LIVE-VERIFY"}:
            result.error(f"non-canonical merge/live verdict: {verdict!r}")

    # Downgrade ordering and scan shape.
    # H29: CEREMONY_DOWNGRADE gates on an actual downgrade value; `none` is a
    # declaration of no downgrade, not a trigger. The other keys stay
    # presence-triggered: a scan or waiver that exists must validate.
    _cd_val = fields.get("CEREMONY_DOWNGRADE", "").strip().lower()
    has_downgrade = ("CEREMONY_DOWNGRADE" in fields and _cd_val not in {"", "none"}) or any(
        k in fields for k in ("WHY_DOWNGRADE_IS_SAFE", "OPERATOR_WAIVER", "ESCALATION_SCAN", "ESCALATION_SCAN_RESULT")
    )
    if has_downgrade:
        scan_line = find_line(text, "ESCALATION_SCAN")
        result_line = find_line(text, "ESCALATION_SCAN_RESULT")
        why_line = find_line(text, "WHY_DOWNGRADE_IS_SAFE")
        waiver_line = find_line(text, "OPERATOR_WAIVER")
        if scan_line is None:
            result.error("downgrade/waiver present but ESCALATION_SCAN is missing")
        if result_line is None:
            result.error("downgrade/waiver present but ESCALATION_SCAN_RESULT is missing")
        if why_line is not None:
            if scan_line is None or result_line is None or why_line < max(scan_line or 0, result_line or 0):
                result.error("WHY_DOWNGRADE_IS_SAFE appears before completed ESCALATION_SCAN + ESCALATION_SCAN_RESULT")
        rows, row_errors = parse_scan_rows(text)
        for e in row_errors:
            result.error(e)
        missing = [row for row in CANONICAL_SCAN_ROWS if row.lower() not in rows]
        for row in missing:
            result.error(f"missing canonical ESCALATION_SCAN row: {row}")
        values = set(rows.values())
        if fields.get("ESCALATION_SCAN_RESULT") and fields.get("ESCALATION_SCAN_RESULT") not in SCAN_RESULT_VALUES and not template_mode:
            result.error(f"ESCALATION_SCAN_RESULT has non-canonical value: {fields.get('ESCALATION_SCAN_RESULT')!r}")
        if not missing and not row_errors:
            expected_result = "trigger-present" if "yes" in values else "unknown-present" if "unknown" in values else "all-no"
            if fields.get("ESCALATION_SCAN_RESULT") and fields.get("ESCALATION_SCAN_RESULT") != expected_result and not template_mode:
                result.error(f"ESCALATION_SCAN_RESULT={fields.get('ESCALATION_SCAN_RESULT')!r} inconsistent with rows; expected {expected_result!r}")
        has_yes_unknown = any(value in {"yes", "unknown"} for value in rows.values())
        if has_yes_unknown:
            if why_line is not None:
                result.error("WHY_DOWNGRADE_IS_SAFE forbidden when any ESCALATION_SCAN row is yes/unknown")
            if waiver_line is None:
                result.error("OPERATOR_WAIVER required when any ESCALATION_SCAN row is yes/unknown")

    # Read-only/report-only final status. The relay file is the report of record.
    if phase in READ_ONLY_PHASES:
        if "FINAL_GIT_STATUS_SHORT" not in fields:
            result.error(f"{phase} report missing FINAL_GIT_STATUS_SHORT or explicit unavailable reason")
        elif not template_mode:
            err = report_field_error(text, "FINAL_GIT_STATUS_SHORT")
            if err:
                result.error(err)

    # Structurally detectable action claim references. Exclude scan/template/code blocks.
    action_scan_text = remove_named_block(clean, "ESCALATION_SCAN")
    action_claim = re.search(r"\b(edited|created|deleted|committed|pushed|opened a PR|merged|migration file|backfill|changed git state)\b", action_scan_text, flags=re.IGNORECASE)
    if action_claim and "ACTIONS_GIT_REF" not in fields:
        result.error("structurally detectable edit/commit/PR/migration claim lacks ACTIONS_GIT_REF")
    elif action_claim and not template_mode:
        err = report_field_error(text, "ACTIONS_GIT_REF")
        if err:
            result.error(err)

    # REVIEW-FOLD actions require a pre-action FOLD_SCOPE artifact.
    fold_gate = bool(action_claim) or substantive_actions_ref(text, fields)
    if phase == "REVIEW-FOLD" and fold_gate and not template_mode:
        if "FOLD_SCOPE" not in fields:
            result.error("REVIEW-FOLD report claims actions without FOLD_SCOPE; list every touched file against the findings scope before editing")
        else:
            rows, row_errors = parse_marked_rows(text, "FOLD_SCOPE")
            for e in row_errors:
                result.error(e)
            if not rows:
                result.error("FOLD_SCOPE requires >=1 parsed '<path> -> in|out' row; an empty scope list does not license a fold edit")
            elif any(value == "out" for _, value in rows):
                result.error("FOLD_SCOPE contains an OUT row alongside claimed actions; an OUT file requires a deviation relay before any edit")
        if "FOLD_SCOPE_RESULT" not in fields:
            result.error("REVIEW-FOLD report claims actions without FOLD_SCOPE_RESULT")
        elif fields.get("FOLD_SCOPE_RESULT") != "all-in":
            result.error("REVIEW-FOLD edits require FOLD_SCOPE_RESULT: all-in; any OUT file goes to a deviation relay before edit")
        fs_idx = block_start_index(text, "FOLD_SCOPE")
        agr_idx = block_start_index(text, "ACTIONS_GIT_REF")
        if fs_idx != -1 and agr_idx != -1 and fs_idx > agr_idx:
            result.error("FOLD_SCOPE appears after ACTIONS_GIT_REF; the scope artifact precedes the action claim (field-ordering)")

    # Reconciliation-layer row-truth check. Truth-agnostic lint cannot prove the
    # evidence is correct, but when a relay declares ROW_TRUTH_CHECK required it
    # can require every IN row to carry row-evidence for later reconciliation.
    # This preserves the base shape checks while making the honest-false
    # battery fixtures mechanically enforceable.
    if not template_mode and fields.get("ROW_TRUTH_CHECK", "").lower() in {"yes", "true", "required"}:
        if "SCOPE_DIFF" in fields:
            for e in row_evidence_errors(text, "SCOPE_DIFF", "SCOPE_ROW_EVIDENCE"):
                result.error(e)
        if "FOLD_SCOPE" in fields:
            for e in row_evidence_errors(text, "FOLD_SCOPE", "FOLD_SCOPE_EVIDENCE"):
                result.error(e)

    return result


def split_index_cells(stripped: str) -> list[str]:
    cells: list[str] = []
    cur: list[str] = []
    backslashes = 0
    for ch in stripped:
        if ch == "\\":
            backslashes += 1
            cur.append(ch)
            continue
        if ch == "|":
            if backslashes % 2 == 1:
                cur[-1:] = ["|"]
            else:
                cells.append("".join(cur).strip())
                cur = []
            backslashes = 0
            continue
        backslashes = 0
        cur.append(ch)
    cells.append("".join(cur).strip())
    if cells and cells[0] == "":
        cells = cells[1:]
    if cells and cells[-1] == "":
        cells = cells[:-1]
    return cells


A5_SHA256_RE = re.compile(r"[0-9a-f]{64}")
A5_INDEX_ROOT_MARKER_RE = re.compile(r"root:\s+(\S.*)")
A5_NO_RELAY_CELL_RE = re.compile(r"none \u2014 \S.*")


A5_FENCE_RE = re.compile(r"^( {0,3})(`{3,}|~{3,})(.*)$")
A5_LINE_SPLIT_RE = re.compile(r"\r\n|\r|\n")


def a5_split_lines(text: str) -> List[str]:
    """A5-owned line splitter (a5-plan r5 R3): CommonMark line endings ONLY
    (CRLF, CR, LF). Python's splitlines() also splits on Unicode separators
    such as U+2028/U+0085, which would turn a forbidden closer suffix into a
    bare closer and let embedded decoys become own-line declarations."""
    return A5_LINE_SPLIT_RE.split(text)


def a5_sanitized_text(text: str) -> str:
    """A5-owned fence sanitizer (design rev32, CommonMark 0.31.2 SS4.5 at line
    level): 0-3 space indentation; opener info strings, the backtick family's
    containing no backtick; closers of the SAME family with run length >= the
    opener's and whitespace-only suffix; opposite families never close;
    shorter runs, suffix-bearing pseudo-closers, and 4+-space fence-like
    lines are content; unclosed regions strip through EOF; every line inside
    a region strips. Container-block contexts deliberately unmodeled."""
    out: List[str] = []
    open_char = ""
    open_len = 0
    for line in a5_split_lines(text):
        m = A5_FENCE_RE.match(line)
        if open_char:
            out.append("")
            if (m and m.group(2)[0] == open_char and len(m.group(2)) >= open_len
                    and m.group(3).strip(" \t") == ""):
                open_char = ""
                open_len = 0
            continue
        if m:
            fam = m.group(2)[0]
            if fam == "`" and "`" in m.group(3):
                out.append(line)
                continue
            open_char = fam
            open_len = len(m.group(2))
            out.append("")
            continue
        out.append(line)
    return "\n".join(out)


class PlanShape(NamedTuple):
    lines: int
    fenced: int
    largest_block: int
    byte_count: int
    longest_line: int


def plan_shape_measure(data: bytes) -> PlanShape:
    text = data.decode('utf-8', errors='replace')
    lines = a5_split_lines(text)
    if lines and lines[-1] == '' and text.endswith(('\n', '\r')):
        lines.pop()
    if not data:
        lines = []
    fenced = largest = block = 0
    open_char = ''
    open_len = 0
    for line in lines:
        match = A5_FENCE_RE.match(line)
        if open_char:
            if (match and match.group(2)[0] == open_char
                    and len(match.group(2)) >= open_len
                    and match.group(3).strip(' \t') == ''):
                largest = max(largest, block)
                block = 0
                open_char = ''
                open_len = 0
            else:
                fenced += 1
                block += 1
            continue
        if match:
            family = match.group(2)[0]
            if family == '`' and '`' in match.group(3):
                continue
            open_char = family
            open_len = len(match.group(2))
    return PlanShape(len(lines), fenced, max(largest, block), len(data),
                     max((len(line) for line in lines), default=0))


def plan_shape_exceeded(shape: PlanShape) -> list[tuple[str, str, str]]:
    exceeded = []
    for name, value, limit in (('block', shape.largest_block, 80),
                               ('fenced', shape.fenced, 400)):
        if value > limit:
            exceeded.append((name, str(value), str(limit)))
    if shape.lines > 400 and 2 * shape.fenced > shape.lines:
        exceeded.append(('ratio', f'{shape.fenced / shape.lines:.2f}', '0.50'))
    for name, value, limit in (('lines', shape.lines, 1500),
                               ('bytes', shape.byte_count, 65536),
                               ('longest line', shape.longest_line, 8000)):
        if value > limit:
            exceeded.append((name, str(value), str(limit)))
    return exceeded


def plan_shape_warnings(path: Path, text: str, fields: dict,
                        artifact_root: Path | None, raw: bytes | None = None) -> list[str]:
    """Measure raw body bytes when supplied, otherwise re-encode the text.

    The text-only fallback cannot recover original newlines or invalid bytes;
    lint_file supplies bytes from its read or the caller's record snapshot.
    """
    if (artifact_root is None or fields.get('PHASE') != 'PLAN'
            or not h27_pair_planner_address(fields.get('FROM'))):
        return []
    stem = fields.get('PLAN_ARTIFACT')
    warnings = []
    data = None
    target = 'relay body'
    if stem is None:
        warnings.append('plan shape: no PLAN_ARTIFACT declared; the relay body was measured')
    else:
        if a5_stem_is_bare(stem):
            rel = f'plans/{stem}.md'
            probes = ((artifact_root / rel, rel),
                      (Path(rel), './' + rel),
                      (artifact_root.parent.parent / rel, '../../' + rel))
            for candidate, display in probes:
                try:
                    if not candidate.is_file():
                        continue
                    data = candidate.read_bytes()
                except OSError:
                    continue
                target = display
                break
        if data is None:
            warnings.append(f"plan shape: PLAN_ARTIFACT {stem!r} resolves at no probe root; the relay body was measured")
    if data is None:
        data = raw if raw is not None else text.encode('utf-8', errors='replace')
    exceeded = plan_shape_exceeded(plan_shape_measure(data))
    if exceeded:
        items = ', '.join(f'{name} {value} > {limit}' for name, value, limit in exceeded)
        warnings.append(f'plan shape: {target} over threshold: {items}')
    return warnings


def plan_revision_ordinal(dispatch_id: str | None) -> int | None:
    match = re.fullmatch(r'.+-plan(?:-([1-9][0-9]{0,2}))?', dispatch_id or '')
    return (int(match.group(1)) if match.group(1) else 1) if match else None


def plan_revision_ordinal_warning(fields: dict) -> str | None:
    if fields.get('PHASE') != 'PLAN' or not h27_pair_planner_address(fields.get('FROM')):
        return None
    ordinal = plan_revision_ordinal(fields.get('DISPATCH_ID'))
    if ordinal is not None and ordinal >= 8:
        return f'plan revision ordinal {ordinal} declared by DISPATCH_ID; the corpus median is 5'
    return None


def a5_stem_is_bare(stem: str) -> bool:
    return bool(stem) and "/" not in stem and "\\" not in stem and " @ " not in stem and not stem.endswith(".md")


@parse_scope()
def lint_relay_index(path: Path, *, audit: bool = False,
                     daemon_projection: bool = False,
                     daemon_projection_digest: Optional[str] = None,
                     snapshot: Optional[bytes] = None,
                     ) -> LintResult:
    """Check an append-only relay INDEX for timestamp truth and monotonicity.

    This is an ORDERING check, not a drift check. Enforced on rows after the
    `monotonic-from` marker (all rows when no marker is present): every stamp is a
    real date/time, stamps never decrease, no stamp predates the marker, each row's
    stamp matches its file's own filename stamp, and the newest row is not in the
    future. An index that has not been appended to recently is not a defect. Rows
    before the marker are grandfathered history, reported only under audit.
    A verified daemon projection skips only the final wall-clock ceiling.
    Digest evidence is checked against the same byte snapshot that is parsed.
    Ordering and filename agreement remain mandatory for projected bytes.
    """
    result = LintResult()
    if snapshot is None:
        snapshot = path.read_bytes()
    try:
        text = snapshot.decode("utf-8")
    except UnicodeDecodeError:
        text = snapshot.decode("utf-8", errors="replace")
    for message in draft_shape_errors(text, separators_only=True):
        result.error(message)
    projection_is_verified = daemon_projection or (
        daemon_projection_digest is not None and
        hashlib.sha256(snapshot).hexdigest() == daemon_projection_digest)
    lines = text.splitlines()

    marker_line = 0
    marker_dt: Optional[datetime.datetime] = None
    _markers = list(INDEX_MONOTONIC_MARKER_RE.finditer(text))
    m = _markers[-1] if _markers else None
    if m:
        for i, line in enumerate(lines, 1):
            if INDEX_MONOTONIC_MARKER_RE.search(line):
                marker_line = i
        marker_dt = parse_stamp(m.group(1))
        if marker_dt is None:
            result.error(f"monotonic-from marker value {m.group(1)!r} is not a valid timestamp")

    rows: List[Tuple[int, str, Optional[datetime.datetime], str]] = []
    header_arity: int | None = None
    grandfathered_arity_issues: List[Tuple[int, int]] = []
    for lineno, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = split_index_cells(stripped)
        if len(cells) < 2:
            continue
        if cells[0].lower() == "time":
            if header_arity is None:
                header_arity = len(cells)
            continue
        if set(cells[0]) <= set("-: "):
            continue
        if header_arity is not None and len(cells) != header_arity:
            message = (
                f"line {lineno}: row has {len(cells)} cells, header declares {header_arity}; "
                "a literal | in cell prose must be escaped as \\|"
            )
            if lineno > marker_line:
                result.error(message)
            else:
                grandfathered_arity_issues.append((lineno, len(cells)))
        rows.append((lineno, cells[0], parse_stamp(cells[0]), cells[-1]))

    if header_arity is None:
        result.warn("no header row; arity not checked")

    # A5 check 2: marker-gated file-cell resolution (forms lock M07).
    # Placed BEFORE the no-rows early return (a5-plan r2 R3): a header-only
    # or marker-only INDEX still gets duplicate-marker and root validation;
    # the row loop is naturally empty when there are no rows.
    # Own-line anchored recognition over fence-sanitized lines; no marker, no
    # check; exactly one or none; the root must be a directory; a file cell
    # either resolves as a file under the root or carries the explicit
    # no-relay form; {root} renders the resolved base the join used.
    a5_markers = []
    for _a5line in a5_split_lines(a5_sanitized_text(text)):
        _a5m = A5_INDEX_ROOT_MARKER_RE.fullmatch(_a5line.strip())
        if _a5m:
            a5_markers.append(_a5m.group(1))
    if len(a5_markers) > 1:
        result.error(f"INDEX declares {len(a5_markers)} root markers; at most one is permitted")
    elif len(a5_markers) == 1:
        _a5val = a5_markers[0]
        _a5root = Path(_a5val) if Path(_a5val).is_absolute() else path.parent / _a5val
        if not _a5root.is_dir():
            result.error(f"root marker value {_a5val!r} does not resolve to a directory")
        else:
            import os as _a5_os
            _a5disp = str(_a5root) if Path(_a5val).is_absolute() else _a5_os.path.relpath(_a5root, path.parent)
            for _a5ln, _a5raw, _a5dt, _a5cell in rows:
                if A5_NO_RELAY_CELL_RE.fullmatch(_a5cell):
                    continue
                if not (_a5root / _a5cell).is_file():
                    result.error(
                        f"line {_a5ln}: file cell {_a5cell!r} does not resolve under the declared root {_a5disp}"
                    )

    if not rows:
        # H26: a freshly seeded INDEX -- the boot shape with BOTH the header
        # row AND a root marker present, zero data rows -- is a valid
        # pre-first-row state, not a defect. Either component alone is still
        # an error: the grant covers exactly the marker+header boot state.
        if header_arity is None or not a5_markers:
            result.error(f"no index rows found in {path.name}")
        return result

    scoped = [r for r in rows if r[0] > marker_line]
    grandfathered = [r for r in rows if r[0] <= marker_line]

    for lineno, raw, dt, _file_cell in scoped:
        if dt is None:
            result.error(f"line {lineno}: index time {raw!r} is not a valid timestamp")

    parsed = [(ln, raw, dt, fc) for ln, raw, dt, fc in scoped if dt is not None]

    # Stamps must never decrease, and none may predate the strictness boundary.
    for (lineno, raw, dt, _fc), (_pln, praw, pdt, _pfc) in zip(parsed[1:], parsed[:-1]):
        if dt < pdt:
            result.error(
                f"line {lineno}: index time {raw} precedes the previous row {praw}; "
                "an append-only index must be non-decreasing"
            )
    if marker_dt is not None:
        for lineno, raw, dt, _fc in parsed:
            if dt < marker_dt:
                result.error(
                    f"line {lineno}: index time {raw} predates the monotonic-from boundary "
                    f"{marker_dt.strftime('%Y%m%d-%H%M%S')}"
                )

    # The row must agree with the relay file it points at.
    for lineno, raw, dt, file_cell in parsed:
        status, fdt, fraw, _is_utc = filename_timestamp(file_cell)
        if status == "invalid":
            result.error(f"line {lineno}: referenced file timestamp {fraw} is not a real date/time")
        elif status == "ok" and fdt != dt:
            result.error(
                f"line {lineno}: index time {raw} disagrees with its filename timestamp {fraw}"
            )

    # Ordering only -- no lower bound. An index nobody has appended to for a while
    # is not a defect, so the newest row is checked against a ceiling, not a window:
    # a row cannot claim a time later than the clock that appended it. The tight
    # wall-clock window belongs on the relay filename, which is authored once.
    if parsed and not projection_is_verified:
        lineno, raw, dt, file_cell = parsed[-1]
        _s, _d, _r, is_utc = filename_timestamp(file_cell)
        now = clock_now(is_utc)
        if dt > now:
            ahead = (dt - now).total_seconds() / 60.0
            magnitude = f"{ahead / 1440.0:.1f} days" if ahead >= 1440 else f"{ahead:.0f} min"
            zone = "UTC" if is_utc else "local"
            result.error(
                f"line {lineno}: newest index time {raw} is {magnitude} ahead of the {zone} clock "
                f"(now {now.strftime('%Y%m%d-%H%M%S')}); an append-only index cannot carry a row "
                "stamped later than the append that wrote it"
            )

    if audit:
        hist = [(ln, raw, dt) for ln, raw, dt, _fc in grandfathered if dt is not None]
        unparsed = [(ln, raw) for ln, raw, dt, _fc in grandfathered if dt is None]
        viol = [
            (ln, praw, raw)
            for (ln, raw, dt), (_pln, praw, pdt) in zip(hist[1:], hist[:-1])
            if dt < pdt
        ]
        result.warn(
            f"grandfathered history: {len(grandfathered)} rows before the marker, "
            f"{len(viol)} non-monotonic, {len(unparsed)} unparseable"
        )
        for ln, praw, raw in viol:
            result.warn(f"line {ln}: (grandfathered) {praw} -> {raw} decreases")
        for ln, raw in unparsed:
            result.warn(f"line {ln}: (grandfathered) unparseable time {raw!r}")
        for ln, arity in grandfathered_arity_issues:
            result.warn(
                f"line {ln}: (grandfathered) row has {arity} cells, "
                f"header declares {header_arity}; a literal | in cell prose must be escaped as \\|"
            )

    return result


def h27_conflict_message(text: str, key: str) -> str | None:
    values = h27_occurrences(text, key)
    distinct = set(values)
    if len(distinct) <= 1:
        return None
    return (
        f"{key} carries {len(distinct)} distinct values across {len(values)} occurrences; "
        "an authority-critical field is fail-closed unless exactly one distinct value is present "
        "(DD-v29-master-authority-20260809 rule 5)"
    )


def h27_pair_planner_address(raw: str | None) -> bool:
    """Accept legacy planner and explicit pair-planner, never special/tier/reviewer/multiple."""
    addresses = split_addresses(raw)
    if len(addresses) != 1 or canonical_role(from_role(addresses[0])) != "planner":
        return False
    owner = from_owner(addresses[0])
    return owner is not None and normalized_addr(owner) not in SPECIAL_ADDRESS_VALUES


XROOT_GIT_TIMEOUT_SECONDS = 5
class XrootAxisError(Exception):
    def __init__(self, axis: str, detail: str, *, progress: dict | None = None) -> None:
        super().__init__(detail)
        self.axis = axis
        self.detail = detail
        self.progress = progress
        self.established_at = time.monotonic()


def _xroot_start_git(command: list[str], *, stdin, stdout, stderr) -> subprocess.Popen:
    if not command or command[0] != 'git':
        raise ValueError('Git command required')
    return subprocess.Popen(command, stdin=stdin, stdout=stdout, stderr=stderr,
                            close_fds=True, bufsize=0, env=_git_child_env())


def _xroot_kill_and_reap(process: subprocess.Popen) -> None:
    try:
        process.kill()
    except ProcessLookupError:
        pass
    while True:
        try:
            process.wait()
            return
        except InterruptedError:
            continue


_XROOT_BUDGET = ContextVar("relay_xroot_budget", default=None)


def xroot_git(repo: Path, *args: str, axis: str = "repository", binary: bool = False,
              deadline: float | None = None, clean_stderr: bool = False):
    budget = _XROOT_BUDGET.get()
    if budget is not None:
        deadline = budget[0] if deadline is None else min(deadline, budget[0])

    def timeout():
        detail = (f"Git object query timed out at the 5 s bound during {args[0] if args else 'query'}; "
                  "this is a time limit on a cold read, not a lineage fault; a large root can reach it on a busy machine")
        if budget is not None:
            budget[1].append(detail)
        raise XrootAxisError("capacity", detail)

    if deadline is not None and deadline <= time.monotonic():
        timeout()
    argv = ["git", "-C", str(repo)]
    if _XROOT_MODE.get() is not None:
        argv.append("--no-replace-objects")
    argv.extend(args)
    stdout_chunks: List[bytes] = []
    stderr_chunks: List[bytes] = []
    selector = selectors.DefaultSelector()
    process = None
    streams = {}
    try:
        try:
            process = _xroot_start_git(argv, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except FileNotFoundError as exc:
            raise XrootAxisError("repository", "git executable is unavailable") from exc
        for stream, chunks in ((process.stdout, stdout_chunks), (process.stderr, stderr_chunks)):
            fd = stream.fileno()
            streams[fd] = stream
            os.set_blocking(fd, False)
            selector.register(fd, selectors.EVENT_READ, chunks)
        deadline = time.monotonic() + XROOT_GIT_TIMEOUT_SECONDS if deadline is None else deadline
        while selector.get_map() or process.returncode is None:
            status = process.poll()
            if not selector.get_map() and status is not None:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timeout()
            if status is not None:
                # The child has finished writing. Drain its buffered output;
                # another holder of a write end must not make us await EOF.
                for key in list(selector.get_map().values()):
                    while True:
                        try:
                            chunk = os.read(key.fd, 65536)
                        except BlockingIOError:
                            break
                        if not chunk:
                            break
                        key.data.append(chunk)
                    selector.unregister(key.fd)
                    streams[key.fd].close()
                break
            if selector.get_map():
                # Check child exit even if a foreign writer prevents EOF.
                for key, _mask in selector.select(min(0.01, remaining)):
                    try:
                        chunk = os.read(key.fd, 65536)
                    except BlockingIOError:
                        continue
                    if chunk:
                        key.data.append(chunk)
                    else:
                        selector.unregister(key.fd)
                        streams[key.fd].close()
            else:
                time.sleep(min(0.01, remaining))
        if process.returncode != 0 or (clean_stderr and stderr_chunks):
            error = XrootAxisError(axis, "Git object query failed")
            error.returncode = process.returncode
            error.stdout = b"".join(stdout_chunks)
            error.stderr = b"".join(stderr_chunks)
            raise error
    finally:
        try:
            if process is not None and process.returncode is None:
                _xroot_kill_and_reap(process)
        finally:
            selector.close()
            if process is not None:
                for stream in (process.stdout, process.stderr):
                    if stream is not None:
                        stream.close()
    stdout = b"".join(stdout_chunks)
    return stdout if binary else stdout.decode("utf-8").strip()



def _xroot_declared_repository(path, declaration, repo_key="DESIGN_SOURCE_REPO"):
    try:
        consuming_top = Path(
            xroot_git(path, "rev-parse", "--path-format=absolute", "--show-toplevel")
        )
    except XrootAxisError as exc:
        if exc.axis == "capacity" or (exc.axis == "repository" and exc.detail == "git executable is unavailable"):
            raise
        raise XrootAxisError(
            "repository", "consuming relay root is not inside a Git repository"
        ) from exc
    declared_repo = Path(declaration[repo_key])
    candidate = declared_repo if declared_repo.is_absolute() else consuming_top / declared_repo
    candidate = Path(os.path.realpath(candidate))
    if not candidate.is_dir():
        raise XrootAxisError("repository", f"{repo_key} does not name an existing directory")
    return candidate


def xroot_repository_and_commit(
    path: Path,
    declaration: Dict[str, str],
    repo_key: str = "DESIGN_SOURCE_REPO",
    commit_key: str = "DESIGN_SOURCE_COMMIT",
) -> tuple[Path, str]:
    candidate = _xroot_declared_repository(path, declaration, repo_key)
    try:
        reported_top = Path(
            xroot_git(candidate, "rev-parse", "--path-format=absolute", "--show-toplevel")
        )
    except XrootAxisError as exc:
        if exc.axis == "capacity" or (exc.axis == "repository" and exc.detail == "git executable is unavailable"):
            raise
        raise XrootAxisError(
            "repository", f"{repo_key} is not a Git repository top level"
        ) from exc
    if Path(os.path.realpath(reported_top)) != candidate:
        raise XrootAxisError(
            "repository",
            f"{repo_key} resolves inside a Git repository but not to its top level",
        )
    namespace = _XROOT_MODE.get()
    if namespace is not None and str(Path(os.path.realpath(reported_top))) != namespace.location:
        _XROOT_MODE.set(None)
    commit = declaration[commit_key]
    if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        raise XrootAxisError(
            "commit", f"{commit_key} must be a full lowercase 40-hex object id"
        )
    try:
        object_type = xroot_git(candidate, "cat-file", "-t", commit, axis="commit")
    except XrootAxisError as exc:
        if exc.detail == "Git object query failed":
            raise XrootAxisError("commit", f"{commit_key} object is unavailable") from exc
        raise
    if object_type != "commit":
        raise XrootAxisError(
            "commit", f"{commit_key} object type is {object_type}, not commit"
        )
    return candidate, commit


def xroot_valid_relpath(value: str) -> bool:
    parts = value.split("/")
    return bool(
        value
        and not value.startswith("/")
        and "\x00" not in value
        and all(part not in {"", ".", ".."} and not part.startswith(":") for part in parts)
    )


def xroot_tree_entries(repo: Path, tree_oid: str) -> dict[bytes, tuple[str, str]]:
    raw = xroot_git(repo, "cat-file", "tree", tree_oid, axis="repository", binary=True)
    return _xroot_parse_tree(raw)


def _xroot_parse_tree(raw, progress=None, root_tree=None):
    entries: dict[bytes, tuple[str, str]] = {}
    offset = 0
    while offset < len(raw):
        space = raw.find(b" ", offset)
        nul = raw.find(b"\x00", space + 1)
        if space < 0 or nul < 0 or nul + 21 > len(raw):
            raise XrootAxisError(
                "repository", "pinned tree object has malformed entry bytes"
            )
        try:
            mode = raw[offset:space].decode("ascii")
        except UnicodeDecodeError as exc:
            raise XrootAxisError(
                "repository", "pinned tree object has malformed entry bytes"
            ) from exc
        if mode not in {"40000", "040000", "100644", "100755", "120000", "160000"}:
            raise XrootAxisError(
                "repository", "pinned tree object has malformed entry bytes"
            )
        name = raw[space + 1:nul]
        if not name:
            raise XrootAxisError(
                "repository", "pinned tree object has malformed entry bytes"
            )
        oid = raw[nul + 1:nul + 21].hex()
        if mode == "120000":
            kind = "symlink"
        elif mode in {"40000", "040000"}:
            kind = "tree"
        else:
            kind = "blob"
        if progress is not None:
            if progress['entries_read'] >= XROOT_MAX_ENTRIES:
                raise _xroot_capacity(root_tree, progress, 'XROOT_MAX_ENTRIES')
            progress['entries_read'] += 1
        entries[name] = (kind, oid)
        offset = nul + 21
    return entries


def xroot_walk(
    repo: Path,
    root_tree: str,
    relpath: str,
    field_name: str,
) -> tuple[str, str] | None:
    tree_oid = root_tree
    parts = relpath.split("/")
    for index, part in enumerate(parts):
        entry = xroot_tree_entries(repo, tree_oid).get(part.encode("utf-8"))
        if entry is None:
            return None
        kind, oid = entry
        if kind == "symlink":
            raise XrootAxisError(
                "declaration", f"{field_name} traverses symlink component {part}"
            )
        if index < len(parts) - 1:
            if kind != "tree":
                return None
            tree_oid = oid
    return kind, oid


XROOT_MAX_TREES = 20000
XROOT_MAX_ENTRIES = 200000
XROOT_MAX_RELAYS = 20000
XROOT_MAX_RELAY_BYTES = 256 * 1024 * 1024
XROOT_EDGE_SECONDS = 5
class XrootNamespace(NamedTuple):
    location: str
    device: int
    inode: int


_XROOT_MODE = ContextVar('xroot_replacement_free_namespace', default=None)
def _xroot_capacity(root_tree, progress, limit=None):
    progress = dict(progress)
    progress['bound_seconds'] = XROOT_EDGE_SECONDS
    progress['limits'] = dict(trees=XROOT_MAX_TREES, entries=XROOT_MAX_ENTRIES,
                              relays=XROOT_MAX_RELAYS, relay_bytes=XROOT_MAX_RELAY_BYTES)
    if limit:
        detail = f'{root_tree} exceeds the supported {limit} of {globals()[limit]}; this is a capacity limit, not a lineage gap'
    else:
        detail = (f'foreign read of {root_tree} stopped at the {XROOT_EDGE_SECONDS} s bound at '
                  f'{progress["stopped_at"]}, after {progress["relays_read"]} relays and {progress["trees_read"]} trees; '
                  'this is a time limit on a cold read, not a lineage fault; a large root can reach it on a busy machine')
    error = XrootAxisError('capacity', detail, progress=progress)
    error.limit = limit
    return error



def _engine_record_finding(result: LintResult, cause: str,
                           path: str) -> None:
    result.error(strings.render(
        "engine-root-record-integrity", cause=cause,
        path=_safe_engine_finding_path(path)))


def _engine_outside_finding(result: LintResult, cause: str,
                            path: str) -> None:
    result.error(strings.render(
        "engine-root-outside-the-record", cause=cause,
        path=_safe_engine_finding_path(path)))


def _safe_engine_finding_path(value: str) -> str:
    parts = [part for part in value.replace("\\", "/").split("/")
             if part not in {"", ".", ".."}]
    candidate = "/".join(parts)
    try:
        strings.render("engine-root-outside-the-record",
                       cause="root escape", path=candidate)
    except ValueError:
        encoded = value.encode("utf-8", "surrogatepass")
        candidate = "entry-%s" % hashlib.sha256(encoded).hexdigest()[:12]
    return candidate


_ENGINE_RELAY_NAME = re.compile(
    r"^[A-Z][A-Z-]*-[A-Za-z0-9-]+-\d{8}-\d{6}Z?\.md$")


def _canonical_record_path(value: object) -> Optional[str]:
    if (not isinstance(value, str) or not value or value.startswith("/") or
            any(part in {"", ".", ".."} for part in value.split("/")) or
            "\x00" in value or "\n" in value or "\r" in value):
        return None
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return value


def _symlink_escapes(root: Path, parent: str, target: str) -> bool:
    if os.path.isabs(target):
        destination = os.path.abspath(target)
    else:
        destination = os.path.abspath(os.path.join(
            os.fspath(root), parent, target))
    canonical_root = os.path.abspath(root)
    try:
        return os.path.commonpath((canonical_root, destination)) != \
            canonical_root
    except ValueError:
        return True


def _read_record_candidate(
        root_fd: int, relative: str,
) -> Tuple[Optional[bytes], Optional[str],
           Optional[Tuple[str, str]]]:
    parts = relative.split("/")
    directory_fd = root_fd
    held_directories = []
    descriptor = None
    try:
        for index, component in enumerate(parts[:-1], start=1):
            ancestor = "/".join(parts[:index])
            try:
                info = os.stat(
                    component, dir_fd=directory_fd,
                    follow_symlinks=False)
            except FileNotFoundError:
                return None, "missing", None
            except OSError:
                return None, "unreadable", None
            if stat.S_ISLNK(info.st_mode):
                return None, None, ("symlinked component", ancestor)
            if not stat.S_ISDIR(info.st_mode):
                return None, None, ("non-directory ancestor", ancestor)
            try:
                child_fd = os.open(
                    component,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=directory_fd,
                )
            except OSError as exc:
                try:
                    changed = os.stat(
                        component, dir_fd=directory_fd,
                        follow_symlinks=False)
                except FileNotFoundError:
                    return None, "missing", None
                except OSError:
                    changed = None
                if changed is not None and stat.S_ISLNK(changed.st_mode):
                    return None, None, ("symlinked component", ancestor)
                if changed is not None and not stat.S_ISDIR(changed.st_mode):
                    return None, None, ("non-directory ancestor", ancestor)
                if exc.errno == errno.ELOOP:
                    return None, None, ("symlinked component", ancestor)
                if exc.errno == errno.ENOTDIR:
                    return None, None, ("non-directory ancestor", ancestor)
                return None, "unreadable", None
            held_directories.append(child_fd)
            directory_fd = child_fd

        basename = parts[-1]
        try:
            info = os.stat(
                basename, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            return None, "missing", None
        except OSError:
            return None, "unreadable", None
        if stat.S_ISLNK(info.st_mode):
            return None, "symlinked", None
        if not stat.S_ISREG(info.st_mode):
            return None, "non-regular", None
        if stat.S_IMODE(info.st_mode) & 0o444 == 0:
            return None, "unreadable", None
        descriptor = os.open(
            basename,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=directory_fd,
        )
        held_info = os.fstat(descriptor)
        if not stat.S_ISREG(held_info.st_mode):
            return None, "non-regular", None
        chunks = []
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks), None, None
    except PermissionError:
        return None, "unreadable", None
    except FileNotFoundError:
        return None, "missing", None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, "symlinked", None
        return None, "unreadable", None
    finally:
        if descriptor is not None:
            os.close(descriptor)
        for held_fd in reversed(held_directories):
            os.close(held_fd)


def _record_scoped_population(path: Path, context: dict,
                              result: LintResult
                              ) -> Tuple[List[Path], Dict[Path, str], Dict[Path, bytes], set[Path]]:
    entries = context.get("entries", []) if isinstance(context, dict) else []
    record_entries: Dict[str, dict] = {}
    for entry in entries if isinstance(entries, list) else []:
        received = entry.get("path") if isinstance(entry, dict) else None
        relative = _canonical_record_path(received)
        if relative is None:
            _engine_outside_finding(
                result, "root escape",
                _safe_engine_finding_path(
                    received if isinstance(received, str) else "record-entry"),
            )
            continue
        record_entries[relative] = entry

    allowed_directories = set()
    for relative in record_entries:
        parts = relative.split("/")[:-1]
        for index in range(1, len(parts) + 1):
            allowed_directories.add("/".join(parts[:index]))

    root_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    blocked = set()
    metadata_denied = set()
    foreign_canonical = set()

    def block_descendants(relative: str) -> None:
        prefix = relative + "/"
        blocked.update(record for record in record_entries
                       if record.startswith(prefix))

    def inventory(directory_fd: int, parent: str = "") -> None:
        names = sorted(os.listdir(directory_fd), key=os.fsencode)
        for name in names:
            relative = name if not parent else parent + "/" + name
            try:
                info = os.stat(name, dir_fd=directory_fd,
                               follow_symlinks=False)
            except OSError:
                if relative in record_entries:
                    _engine_record_finding(result, "unreadable", relative)
                    metadata_denied.add(relative)
                else:
                    _engine_outside_finding(
                        result, "foreign entry", relative)
                continue
            if not parent and name == ".engine" and stat.S_ISDIR(info.st_mode):
                continue
            if (not parent and name in {"INDEX.md", "SEATS.md"} and
                    stat.S_ISREG(info.st_mode)):
                continue
            if stat.S_ISDIR(info.st_mode):
                if (relative not in record_entries and
                        relative not in allowed_directories):
                    _engine_outside_finding(
                        result,
                        "unexpected directory", relative)
                child_fd = None
                try:
                    child_fd = os.open(
                        name,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=directory_fd,
                    )
                    inventory(child_fd, relative)
                except OSError:
                    _engine_outside_finding(
                        result,
                        "symlinked component", relative)
                    block_descendants(relative)
                finally:
                    if child_fd is not None:
                        os.close(child_fd)
                continue
            if stat.S_ISLNK(info.st_mode):
                if relative in record_entries:
                    continue
                if relative in allowed_directories:
                    _engine_outside_finding(
                        result,
                        "symlinked component", relative)
                    block_descendants(relative)
                    continue
                try:
                    target = os.readlink(name, dir_fd=directory_fd)
                except OSError:
                    target = ""
                cause = ("root escape" if _symlink_escapes(
                    path, parent, target) else "foreign entry")
                _engine_outside_finding(
                    result, cause,
                    relative)
                continue
            if relative in allowed_directories:
                _engine_outside_finding(
                    result,
                    "non-directory ancestor", relative)
                block_descendants(relative)
            elif relative not in record_entries:
                _engine_outside_finding(
                    result,
                    "foreign entry", relative)
                if (stat.S_ISREG(info.st_mode) and
                        _ENGINE_RELAY_NAME.fullmatch(name) is not None):
                    foreign_canonical.add(relative)

    try:
        inventory(root_fd)
        files = []
        texts = {}
        raws = {}
        suppressed = set()
        for relative, entry in sorted(
                record_entries.items(), key=lambda item: item[0].encode("utf-8")):
            if relative in blocked or relative in metadata_denied:
                continue
            body, cause, topology = _read_record_candidate(root_fd, relative)
            if topology is not None:
                topology_cause, topology_path = topology
                _engine_outside_finding(
                    result, topology_cause, topology_path)
                continue
            if cause is not None:
                _engine_record_finding(result, cause, relative)
                continue
            file_path = path / relative
            files.append(file_path)
            raws[file_path] = body
            try:
                text = body.decode("utf-8")
            except UnicodeDecodeError:
                text = body.decode(errors="replace")
            texts[file_path] = text
            expected = entry.get("body_sha256") if isinstance(entry, dict) \
                else None
            if hashlib.sha256(body).hexdigest() == expected:
                suppressed.add(file_path)
            else:
                _engine_record_finding(
                    result,
                    "digest-mismatch", relative)
        for relative in sorted(foreign_canonical,
                               key=lambda item: item.encode("utf-8")):
            body, cause, topology = _read_record_candidate(root_fd, relative)
            if body is None or cause is not None or topology is not None:
                continue
            file_path = path / relative
            files.append(file_path)
            raws[file_path] = body
            try:
                texts[file_path] = body.decode("utf-8")
            except UnicodeDecodeError:
                texts[file_path] = body.decode(errors="replace")
        return files, texts, raws, suppressed
    finally:
        os.close(root_fd)


@parse_scope()
def lint_relay_root(path: Path, *, template_mode: bool = False,
                    engine_root: bool = False,
                    projection_digests: Optional[Dict[Path, str]] = None,
                    record_context: Optional[dict] = None,
                    context_mode: Optional[str] = None,
                    history_audit: bool = False) -> LintResult:
    path = Path(os.path.realpath(path))
    if projection_digests is not None:
        projection_digests = {
            Path(os.path.realpath(key.parent)) / key.name: digest
            for key, digest in projection_digests.items()
        }
    result = LintResult()
    received_entries = record_context.get('entries', []) if isinstance(record_context, dict) else []
    if not isinstance(received_entries, list):
        received_entries = []
    record_entries = {entry['path']: entry for entry in received_entries
                      if isinstance(entry, dict) and _canonical_record_path(entry.get('path')) is not None}
    texts: Dict[Path, str] = {}
    raws: Dict[Path, bytes] = {}
    suppressed: set[Path] = set()
    index_snapshots: Dict[Path, bytes] = {}
    if engine_root and record_context is not None:
        files, texts, raws, suppressed = _record_scoped_population(
            path, record_context, result)
        index = path / "INDEX.md"
        try:
            index_info = index.stat(follow_symlinks=False)
        except OSError:
            index_files = []
        else:
            if stat.S_ISREG(index_info.st_mode):
                root_fd = os.open(
                    path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    snapshot, cause, topology = _read_record_candidate(
                        root_fd, "INDEX.md")
                finally:
                    os.close(root_fd)
                if snapshot is None:
                    _engine_outside_finding(
                        result, "foreign entry", "INDEX.md")
                    index_files = []
                else:
                    index_files = [index]
                    index_snapshots[index] = snapshot
            else:
                index_files = []
        all_md = files + index_files
    else:
        all_md = sorted((p for p in path.rglob("*.md") if p.is_file() and (engine_root or ".engine" not in p.relative_to(path).parts)),
                        key=lambda p: _relay_selection_key(p, path))
        index_files = [p for p in all_md if p.name == "INDEX.md"]
        files = [p for p in all_md if p.name != "INDEX.md"]
    if engine_root and record_context is None:
        all_md = [item for item in all_md if item.name == "INDEX.md" or
                  (item.name not in {"SEATS.md"} and
                   _ENGINE_RELAY_NAME.fullmatch(item.name) is not None and
                   ".engine" not in item.relative_to(path).parts)]
        index_files = [p for p in all_md if p.name == "INDEX.md"]
        files = [p for p in all_md if p.name != "INDEX.md"]
    if not all_md and record_context is None:
        result.error(f"no .md relay files found under {path}")
        return result
    files = sorted(files, key=lambda item: _relay_selection_key(item, path))
    per_file: List[Tuple[Path, LintResult]] = [
        (f, LintResult() if f in suppressed else lint_file(f, template_mode=template_mode,
                      _text=texts.get(f), _raw=raws.get(f), artifact_root=path)) for f in files]
    for f, r in per_file:
        for e in r.errors:
            result.error(f"{f.relative_to(path)}: {e}", check_id='file.lint' if record_context is not None else None, subject=str(f.relative_to(path)))
        for w in r.warnings:
            result.warn(f"{f.relative_to(path)}: {w}", check_id='file.lint' if record_context is not None else None, subject=str(f.relative_to(path)))

    if record_context is not None:
        result.warn(strings.render(
            "engine-root-sweep-summary", count=len(record_entries),
            mode=context_mode))
        counts = {status: 0 for status in ('judged', 'failed', 'none', 'exempt')}
        with_findings = 0
        for entry in record_entries.values():
            status = entry.get('judgment', 'none')
            counts[status] += 1
            with_findings += status == 'judged' and entry.get('finding_count', 0) > 0
        result.warn(strings.render('engine-root-admission-summary',
            judged=counts['judged'], with_findings=with_findings,
            failed=counts['failed'], unevaluated=counts['none'], exempt=counts['exempt']))

    projection_digests = (
        {} if projection_digests is None else projection_digests)
    for idx in index_files:
        r = lint_relay_index(
            idx, daemon_projection_digest=projection_digests.get(idx),
            snapshot=index_snapshots.get(idx))
        for e in r.errors:
            result.error(f"{idx.relative_to(path)}: {e}")
        for w in r.warnings:
            result.warn(f"{idx.relative_to(path)}: {w}")

    phases: List[Tuple[Path, Tuple[int, object, str], str, Dict[str, str], str]] = []
    for f, _ in per_file:
        tx = texts[f] if f in texts else read(f)
        fields = header_fields(tx)
        phases.append((f, relay_order_key(f, path), fields.get("PHASE", ""), fields, tx))

    # Reconciliation-layer honest-false-row support: when a lineage declares
    # ROW_TRUTH_CHECK, an OUT->IN flip for the same path is structurally dirty
    # unless a future release adds an explicit, evidence-backed override.
    row_state: Dict[Tuple[str, str], Tuple[str, Path]] = {}
    for f, order, phase, fields, text in phases:
        if fields.get("ROW_TRUTH_CHECK", "").lower() not in {"yes", "true", "required"}:
            continue
        did = fields.get("DISPATCH_ID", "")
        for header in ("SCOPE_DIFF", "FOLD_SCOPE"):
            rows, row_errors = parse_marked_rows(text, header)
            if row_errors:
                continue
            for row_path, val in rows:
                key = (did, row_path)
                if key in row_state:
                    prior_val, prior_file = row_state[key]
                    if prior_val == "out" and val == "in":
                        result.error(f"{f.relative_to(path)}: {header} flips {row_path!r} from OUT in {prior_file.relative_to(path)} to IN without a reconciliation evidence override", check_id='lineage.row-truth', subject=str(f.relative_to(path)), operands=(prior_file.relative_to(path),))
                row_state[key] = (val, f)

    # Lock references that look like paths should exist.
    for f, _ in per_file:
        lock_text = texts[f] if f in texts else read(f)
        fields = header_fields(lock_text)
        for key in ("DESIGN_LOCK_ID", "PLAN_LOCK_ID"):
            val = fields.get(key)
            bare = val.split(" @ ", 1)[0] if val else ""
            if bare and ("/" in bare or bare.endswith(".md")):
                if Path(bare).is_absolute():
                    found = Path(bare).exists()
                else:
                    found = (
                        (path / bare).exists()
                        or Path(bare).exists()
                        or (path.parent.parent / bare).exists()
                    )
                if not found:
                    result.error(f"{f.relative_to(path)}: {key} references missing file {bare}", check_id='lineage.lock-path', subject=str(f.relative_to(path)), operands=())

    if record_context is not None:
        entries = record_entries
        historical = [finding for finding in result.findings if finding.subject in entries]
        result.findings = [finding for finding in result.findings if finding.subject not in entries]
        for finding in historical:
            messages = result.errors if finding.lint_severity == 'error' else result.warnings
            messages.remove(finding.message)
            if history_audit and finding.id != 'file.lint':
                result.add_finding(Finding(finding.id, 'warn', finding.subject,
                    finding.operands, finding.params, 'history-audit: ' + finding.message))
    return result


from relay_engine.envelope import REQUIRED_FIELDS as SUBMISSION_REQUIRED_FIELDS

REQUIRED_FIELDS = tuple(SUBMISSION_REQUIRED_FIELDS)


def advisories_for(envelope):
    """Return pure native-rule advisories for an already parsed envelope."""
    fields = envelope.headers
    advisories = []
    consistency = role_from_consistency_error(fields)
    if consistency is not None:
        advisories.append("role-from-mismatch")
    return tuple(advisories)
