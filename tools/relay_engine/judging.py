"""Admission-time candidate rules over an immutable predecessor population.

Unlike a sweep, only the subject is evaluated; helper selection still sees
all predecessor carriers. The separate sweep remains the agreement oracle.
"""
from dataclasses import dataclass
from pathlib import Path
import json
import time

from relay_engine import rules
from relay_engine.envelope import Envelope
from relay_engine.rules import *
from relay_engine.rules import _structural


@dataclass(frozen=True)
class Corpus:
    entries: tuple[tuple[int, str, bytes], ...]
    known_addresses: frozenset[str] | None = None
    top_address: str | None = None


def corpus_before(ledger, seq: int | None) -> Corpus:
    rows = ledger.execute(
        "SELECT seq,rendered_path,body FROM relays WHERE (? IS NULL OR seq<?) ORDER BY seq",
        (seq, seq)).fetchall()
    from relay_engine import roster
    return Corpus(tuple((number, path, bytes(body)) for number, path, body in rows),
                  roster.known(ledger), roster.top_seat(ledger))


def partition_of(case) -> str:
    if case["order_divergent"]:
        return "order-divergent"
    if case["future_sensitive"]:
        return "future-sensitive"
    return "aligned"


def _candidate_lineage(path, phases, candidates, result, by_id):
    # Reconciliation-layer honest-false-row support: when a lineage declares
    # ROW_TRUTH_CHECK, an OUT->IN flip for the same path is structurally dirty
    # unless a future release adds an explicit, evidence-backed override.
    row_state: Dict[Tuple[str, str], Tuple[str, Path]] = {}
    for older_path, older_order, _, older_fields, older_text in phases:
        if older_order >= candidates[0][1] or older_fields.get("ROW_TRUTH_CHECK", "").lower() not in {"yes", "true", "required"}:
            continue
        for header in ("SCOPE_DIFF", "FOLD_SCOPE"):
            rows, row_errors = parse_marked_rows(older_text, header)
            if not row_errors:
                for row_path, value in rows:
                    row_state[(older_fields.get("DISPATCH_ID", ""), row_path)] = (value, older_path)
    for f, order, phase, fields, text in candidates:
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



@rules.parse_scope()
def judge_candidate(corpus: Corpus, subject: str, envelope: Envelope, body: bytes, *, artifact_root: Path, deadline: float) -> tuple[Finding, ...]:
    root = Path(artifact_root)
    text = body.decode('utf-8')
    phases = []
    by_id = {}
    for seq, path, raw in corpus.entries:
        older_text = raw.decode('utf-8')
        # Build the shared lineage map in the same one-pass scan as the
        # predecessor fields, without displacing reusable parse entries.
        fields, dispatch_ids = rules.history_headers(older_text)
        predecessor = (root / path, (0, seq, path), fields.get('PHASE', ''), fields, older_text)
        phases.append(predecessor)
        for dispatch_id in dispatch_ids:
            by_id.setdefault(dispatch_id, []).append(predecessor)
    seq = max((row[0] for row in corpus.entries), default=0) + 1
    fields = header_fields(text)
    candidate = (root / subject, (0, seq, subject), fields.get('PHASE', ''), fields, text)
    phases.append(candidate)
    for dispatch_id in set(h27_occurrences(text, 'DISPATCH_ID')):
        by_id.setdefault(dispatch_id, []).append(candidate)
    result = LintResult()
    per_file = lint_file(root / subject, freshness=False, _text=text, _raw=body, artifact_root=root)
    for severity, messages in (('error', per_file.errors), ('warn', per_file.warnings)):
        for message in messages:
            result.add_finding(Finding('file.lint', severity, subject, (), {}, f'{subject}: {message}'))
    _candidate_lineage(root, phases, [candidate], result, by_id)
    for key in ('DESIGN_LOCK_ID', 'PLAN_LOCK_ID'):
        bare = fields.get(key, '').split(' @ ', 1)[0]
        if bare and ('/' in bare or bare.endswith('.md')):
            probes = (Path(bare),) if Path(bare).is_absolute() else (root / bare, Path(bare), root.parent.parent / bare)
            if not any(p.exists() for p in probes):
                result.add_finding(Finding('lineage.lock-path', 'error', subject, (), {}, f'{subject}: {key} references missing file {bare}'))
    if corpus.known_addresses is not None:
        addresses = {address.lower() for key in ('FROM', 'TO', 'CC')
                     for address in split_addresses(fields.get(key))}
        unknown = sorted(addresses - corpus.known_addresses)
        if unknown:
            known_names = sorted(corpus.known_addresses)
            notice = 'filed' if corpus.top_address is not None else 'none-no-top-seat'
            result.add_finding(Finding('routing.unknown-address', 'warn', subject, (),
                {'addresses': unknown, 'known': known_names, 'notice': notice},
                strings.render('routing.unknown-address', addresses=', '.join(unknown),
                               known=', '.join(known_names), notice=notice)))
    unique = {}
    for finding in result.findings:
        identity = (finding.id, finding.lint_severity, finding.subject, finding.operands,
                    json.dumps(finding.params, sort_keys=True), finding.message)
        unique[identity] = finding
    return tuple(sorted(unique.values(), key=lambda f: (f.id, f.operands, f.message)))
