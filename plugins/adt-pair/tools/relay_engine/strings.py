"""Keyed, validated user-visible text emission for relay-engine."""

from dataclasses import dataclass
import json
import re
import string as _string
import sys
import unicodedata

from relay_engine.api_definitions import KIT_VERSION_MAX_BYTES, KIT_VERSION_PATTERN


@dataclass(frozen=True)
class RejectedValue:
    digest: str
    length: int

    def __str__(self):
        return "unrecognized-input (sha256:%s, length %d)" % (
            self.digest, self.length)


@dataclass(frozen=True)
class MachineResult:
    value: object

    def __str__(self):
        return json.dumps(self.value, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class OrderedStatusJSON:
    value: object

    def __str__(self):
        return json.dumps(self.value, ensure_ascii=False, separators=(',', ':'))


def ordered_status_json(value):
    return OrderedStatusJSON(value)


@dataclass(frozen=True)
class ExistingTargets:
    value: str

    def __str__(self):
        return self.value


INVENTORY = {
    "engine-lifecycle-line": "{line}",
    "engine-cut-first-birth-remedy": (
        "The interrupted first start created this Store, and it has no active project. "
        "Remove only the new Store folder at {path}. "
        "Run adt engine run --initialize again with a new project ID."),
    "engine-birth-store-reverted-remedy": (
        "This computer already holds an approval record for project ID {project} from another Store. "
        "Remove only the new Store folder at {path}. "
        "Run adt engine run --initialize again with a new project ID."),
    "engine-isolated-birth-store-reverted-remedy": (
        "This computer already holds an approval record for project ID {project} from another Store. "
        "Remove only the new Store folder at {path}. "
        "Start the isolated Store again with a new project ID."),
    "engine-status-line": "{line}",
    "engine-status-store-record-line": "{line}",
    "engine-status-json": "{result}",
    "engine-status-gap": "",
    "show-root-hint": "hint: {path} is inside the relay root {root}; pass {rel}, with --root {root} or from a directory inside the root",
    "engine-root-admission-summary": "engine-root admission: {judged} judged at admission, {with_findings} with findings, {failed} judging failed, {unevaluated} never judged, {exempt} engine-authored",
    "p9-notice-unopened-subject": "Liveness: {addressee} has not opened {relay} for {minutes} minutes.",
    "p9-notice-idle-subject": ("Liveness: {seat} has open must-act work and no activity for {minutes} minutes; "
                              "its newest is {relay}."),
    "p9-notice-body": ("This is the P9 liveness flag to the orchestrator; "
                       "it asks nothing of the seat it names and grants nothing."),
    "p9-notice-local-relay": "relay {handle}",
    "p9-notice-foreign-relay": "relay {handle} of project {project}",
    "notice-name-caution": "caution: this name is also an engine notice label; registration or declaration grants no authority",
    "judging.failed": "admission judging failed; the relay is admitted with judgment status failed",
    "authority.not-admitted": "required authority evidence was not admitted through submit",
    "authority.grant-shape-absent": "MERGE-GATE addressed to an Implementer carries no authorization shape and no verdict; it grants nothing",
    "external.could-not-evaluate": "{gate} could not be evaluated: {cause}",
    "routing.unknown-address": "address not on this root's roster: {addresses}; known: {known}; notice to the top seat: {notice}",
    "explain-heading": "{code}",
    "explain-cause": "cause: {cause}",
    "explain-remedy": "remedy: {remedy}",
    "usage-error": "usage error",
    "unexpected-error": "unexpected error",
    "client-diagnostic-kept": "client diagnostic kept for {kind} in {path}",
    "client-diagnostic-not-kept": "client diagnostic not kept",
    "client-diagnostic-full": "client diagnostic log full: {path}",
    "daemon-start-failed": "daemon start failed",
    "store-writer-rollback-failed": "store writer rollback failed",
    "command-result": "{result}",
    "reference-line": "{line}",
    "adt-refusal": "{result}",
    "adt-local-refusal": "{result}",
    "adt-lint-refusal": "{result}",
    "adt-unknown-outcome": "{result}",
    "adt-read-field": "{key}: {value}",
    "adt-read-unopened": "unopened: {relay_id} (#{handle})",
    "adt-read-ref": "ref: {ordinal} {spelling}",
    "adt-read-finding": "finding: F{handle} {severity} {status} check {check} {summary}",
    "adt-read-finding-unchecked": "finding: F{handle} {severity} {status} - {summary}",
    "adt-read-body-start": "",
    "adt-inbox-counts": ("{seat_address}: {total} relays TO it; "
                         "{answered} answered, {unanswered} unanswered, {imported} imported"),
    "adt-inbox-counts-range": ("{seat_address}: {total} relays TO it in this range; "
                               "{answered} answered, {unanswered} unanswered, {imported} imported"),
    "adt-inbox-counts-more": ("{seat_address}: {total} relays TO it; "
                              "{answered} answered, {unanswered} unanswered, {imported} imported; "
                              "{shown} shown; next: --before-handle {lowest}"),
    "adt-inbox-counts-range-more": (
        "{seat_address}: {total} relays TO it in this range; "
        "{answered} answered, {unanswered} unanswered, {imported} imported; "
        "{shown} shown; next: --before-handle {lowest}"),
    "adt-inbox-row": "#{handle} {relay_id} {state} {needs} {sender} {stamp} {subject}",
    "adt-inbox-row-hidden": ("#{handle} {relay_id} {state} {needs} {sender} {stamp} "
                             "(subject not shown: over 16,384 characters or holding a character v3 cannot send)"),
    "adt-inbox-foreign-counts": "{shown} cross-project relays to this seat shown",
    "adt-inbox-foreign-counts-more": "{shown} cross-project relays to this seat shown; next: --before-seq {next}",
    "adt-inbox-foreign-row": "#{handle} {relay_id} {state} {needs} {sender} {stamp} from {source_project}: {subject}",
    "adt-inbox-foreign-row-hidden": ("#{handle} {relay_id} {state} {needs} {sender} {stamp} from {source_project} "
                                     "(subject not shown: over 16,384 characters or holding a character v3 cannot send)"),
    "adt-ready": "{path}",
    "serve-open-file-soft-limit": "adt engine serve: open-file soft limit {limit}",
    "serve-open-file-raise-failed": "adt engine serve: open-file limit raise failed",
    "serve-no-folder": "adt engine serve: no store at {path}: there is no folder there",
    "serve-no-catalogue": "adt engine serve: no store at {path}: the folder has no store catalogue",
    "serve-store-unreadable": "adt engine serve: the store at {path} cannot be opened ({cause})",
    "serve-store-locked": "adt engine serve: the store at {path} is already served by another adt engine serve; stop that one first",
    "serve-project-unavailable": "adt engine serve: project {project} cannot be opened in the store at {path}",
    "serve-runtime-unsafe": "adt engine serve: the engine's runtime folder {runtime} for the store at {path} cannot be used. It may be left from an engine that did not stop cleanly, it may not be a folder private to you, or its path may be too long. If no engine is running for this store, remove that folder, then run this again.",
    "serve-runtime-base-unsafe": "adt engine serve: the runtime folder {base} is not private to you, so the engine for the store at {path} cannot use it. Make it private with: chmod 700 {base}, then run this again.",
    "serve-runtime-unnamed": "adt engine serve: the engine's runtime folder for the store at {path} could not be found. Check that HOME is your own folder, and on Linux that XDG_RUNTIME_DIR is unset or a folder private to you, then run this again.",
    "serve-runtime-takeover": "adt engine serve: took over the runtime folder {runtime} for the store at {path}, left by an engine that did not stop cleanly.",
    "serve-install-incomplete": "adt engine serve: this install cannot serve the store at {path} ({reason}); reinstall the kit",
    "serve-install-mismatch": "adt engine serve: this install's files do not match its roster ({cause}), so it will not serve the store at {path}; reinstall the kit",
    "serve-provisional-stop": ("adt engine serve: provisional stop instance={instance} origin={origin} "
                               "holder={holder} cause={cause} offset={offset} outstanding={outstanding}"),
    "engine-service-stop": ("adt engine: run {run_id} stopped, exit {status}, "
                            "{abandoned} abandoned, stop record {record_path}"),
    "submit-slip-recipient-count": "no single TO seat in the sender's project",
    "submit-slip-target-role": "the one TO seat is not an Implementer in the sender's project",
    "submit-slip-lineage": "the lineage evidence failed",
    "submit-slip-principal": "the issuer has no open principal",
    "submit-slip-delegation": "a pair grant has no open delegation",
    "submit-slip-repository": "the repository is not in the project",
    "submit-slip-restore-hold": "a restore hold refused it",
    "submit-slip-not-reported": "not-reported",
    "version-result": "{result}",
    "rejected-value": "unrecognized-input (sha256:{digest}, length {length})",
    "engine-root-sweep-summary": "engine-root sweep: {count} record-known relays not re-judged; context source: {mode}",
    "engine-root-record-integrity": "record-integrity: {cause}: {path}",
    "engine-root-outside-the-record": "outside-the-record: {cause}: {path}",
}

INVENTORY.update({
    "authority-missing": "no implement slip exists for this seat",
    "authority-missing-landing": "no landing slip for this pull request is held by this seat",
    "authority-bench-stopped": "authority benchmark stopped: {detail}",
    "authority-missing-repo": "no implement slip was issued because the IMPL names no repository; an IMPL imported from 2.9.7 never issues one",
    "authority-missing-repository": "no implement slip was issued because the IMPL's repository is outside this project",
    "authority-missing-target": "no implement slip was issued because TO did not name exactly one implementer",
    "authority-missing-issuer": "no implement slip was issued because the issuer's team instance is closed",
    "authority-missing-delegation": "no implement slip was issued because no delegation has an open issuing team instance",
    "authority-missing-admission": "the lineage is complete but admission recorded no implement slip; report the missing slip to the operator",
    "authority-restore-held": "a restore (job {job}) holds this project, and go-ahead {relay} was refused",
    "authority-restore-standing": "a restore (job {job}) holds this project",
    "authority-end-hold-project-id": "adt authority end-hold: PROJECT must be a project ID.",
    "authority-end-hold-engine-unavailable": "adt authority end-hold: the running engine is unavailable.",
    "authority-end-hold-act-line": "End the restore hold on project {project}",
    "authority-end-hold-not-sent": "adt authority end-hold: confirmation was not sent.",
    "authority-end-hold-answer-lost": "adt authority end-hold: the answer was lost. Check the hold before trying again.",
    "authority-end-hold-refused": "adt authority end-hold: {code} {cause}",
    "authority-end-hold-not-held": "Project {project} is not held",
    "authority-end-hold-reservation-unresolved": "Project {project} has unresolved approval records. The hold remains in effect.",
    "authority-end-hold-ended": "The hold on {project} is ended.",
    "authority-end-hold-next": "Agents can get go-aheads again; every plan and design needs a fresh approval, except one you waived.",
    "authority-end-hold-unreadable": "adt authority end-hold: the service returned an unreadable answer.",
    "authority-state": "the slip is {state}",
    "authority-repository": "the slip covers another repository: {repository}",
    "authority-seat": "the branch belongs to another seat: {seat}",
    "authority-binding": "the branch has no usable slip for its bound bundle",
    "authority-context": "the commit needs a repository and branch",
    "authority-lineage": "relay {relay} is missing a permitted issuer or approved plan or design lock",
    "authority-lineage-long": "relay {relay}: the relay chain is longer than the 256 relays checked",
    "authority-objected": "relay {relay}: {artifact} was answered other than approve in review {review} of request {request}; an earlier approval does not stand in for it",
    "authority-blocked": "relay {relay}: review {review} of request {request} was answered other than approve and names no path; a later approval of the plan or design must follow it",
    "authority-artifact": "the working copy changed or cannot be read: {artifact}; re-request review of the current copy, then issue a fresh go",
    "authority-verification": "the {kind} verification is {state}: see {relay}",
    "authority-no-reviewer": "the verification of {relay} is pending with no reviewer; the operator can waive it from the queue's held-verification item",
    "authority-claim-lock": "locked bytes for {artifact}: sha256 {digest}",
    "authority-no-merge": "no slip allows a ref write through the API; land the change through its pull request",
    "authority-guardrail": "the guardrail rules are the decider for this effect; this check cannot answer it",
    "authority-fault": "the permission check could not answer; report the fault to the operator",
    "authority-revoke-undone-notice": "failed; the system undid it and a notice was raised",
    "authority-act-not-bound": "the branch was not bound",
    "authority-act-not-bound-notice": "the branch was not bound and a notice was raised",
    "authority-act-outcome-unknown": "the outcome is not yet known",
    "authority-not-issuer": "only the issuer, the project's orchestrator or the operator can revoke this slip",
})

_VALIDATORS = {}
_FACTORY_CALLED = False
LIST_BUDGET = 4096
CONTEXT_FRAME_MARGIN = 1024 * 1024
CONTEXT_PAGE_BUDGET = (16 * 1024 * 1024) - CONTEXT_FRAME_MARGIN
CONTEXT_ENTRY_CAP = 4096
_CODE_VALUES = {
    'E-AUTHORITY-STORE-REVERTED',
    'E-AUTHORITY-RESERVATION-UNRESOLVED',
    'E-AUTHORITY-PROJECT-STOPPED',
    'E-AUTHORITY-CROSS-PROJECT-COMMIT',
    'E-AUTHORITY-SESSION-NOT-CURRENT',
    'E-AUTHORITY-PROTECTED-REF-PUSH',
    'E-AUTHORITY-API-MERGE-REFUSED',
    'E-AUTHORITY-MERGE-TARGET-UNMEASURED',
    'E-AUTHORITY-RELEASE-NEEDS-OPERATOR',
    'E-AUTHORITY-HEAD-MOVED',
    'E-AUTHORITY-TARGET-MOVED',
    'E-AUTHORITY-OPERATOR-PENDING',
    'E-AUTHORITY-FINDINGS-OPEN',
    'E-AUTHORITY-MERGE-HEAD-UNPINNED',
    'E-AUTHORITY-MERGE-FLAG-REFUSED',
    'E-AUTHORITY-HOOK-BYPASS',
    'E-AUTHORITY-HOOK-DISABLE',
    'E-AUTHORITY-KEY-FILE-READ',
    'E-AUTHORITY-OPERATOR-ENDPOINT',
    'E-AUTHORITY-OPERATOR-ONLY',
    'E-AUTHORITY-CHECKOUT-UNREGISTERED',

    "E-SETTING-OPERATOR-ONLY",
    "E-DELIVERY-INTERVAL-MARGIN",
    "E-SETTING-UNKNOWN", "E-SETTING-VALUE",
    "E-ADMISSION-HOOK", "E-SUBMISSION-KEY-REUSED", "E-SENDER-NOT-CURRENT",
    "E-ADMISSION-COMMIT", "E-ADMISSION-UNKNOWN", "E-STORE-BUSY",
    "E-AUTHORITY-SLIP-MISSING",
    "E-AUTHORITY-SLIP-INVALID",
    "E-AUTHORITY-LINEAGE-INCOMPLETE",
    "E-AUTHORITY-NOT-ISSUER",
    "E-AUTHORITY-PLAN-CHANGED",
    "E-AUTHORITY-DESIGN-CHANGED",
    "E-AUTHORITY-VERIFICATION-PENDING",
    "E-AUTHORITY-VERIFICATION-OBJECTED",
    "E-AUTHORITY-CHECK-UNAVAILABLE",
    "E-AUTHORITY-RESTORE-HELD",
    "E-AUTHORITY-NO-BUNDLE",
    "E-AUTHORITY-CROSS-PROJECT-DENIED",

    "E-KEY-MISMATCH", "E-ID-COLLISION", "E-SUPERSEDED",
    "E-PATH-ESCAPE", "E-HEADER", "E-ENVELOPE", "E-DRAFT-SHAPE",
    "E-REPLAY-MISMATCH", "E-STORAGE", "E-DAEMON-DOWN", "E-NO-ROOT",
    "E-REQUEST-NOT-SENT", "E-REQUEST-UNANSWERED",
    "E-VERSION-MISMATCH",
    "no-top-seat", "seat-occupied", "commission-conflict", "commission-late",
    "run-id-mismatch", "run-id-uninitialized", "run-id-invalid",
    "E-FRAMING", "E-WIRE-VERSION", "E-WIRE-OP", "E-WIRE-ARGS",
    "E-DAEMON-STOPPING",
    "E-CONTEXT-BUDGET",
    "E-HEADER-GRAMMAR",
    "E-HEADER-UNKNOWN-KEY",
    "E-HEADER-DUPLICATE",
    "E-HEADER-EMPTY",
    "E-HEADER-CONTROL",
    "E-HEADER-TITLE-LINE",
    "E-HEADER-CRLF",
    "E-HEADER-BOM",
    "E-HEADER-SIZE",
    "E-BODY-SIZE",
    "E-FIELD-ENUM",
    "E-FIELD-REQUIRED",
    "E-FIELD-FORBIDDEN",
    "E-FIELD-LENGTH",
    "E-ADDRESS",
    "E-FINDING-NO-CHECK",
    "E-FIELD-SHAPE",
    "E-DRAFT-UTF8",
    "E-QUESTION-ADDRESS",
    "E-SQL-VERSION",
    "E-SCHEMA-MISMATCH",
    "E-PARENT-UNKNOWN", "E-REPO-UNKNOWN",
    "E-SYSTEM-REVIEW-REFUSED",
    "E-BUNDLE-PARENT-HAS-BUNDLE", "E-BUNDLE-PARENT-NOT-IMPORTED", "E-BUNDLE-NAME-TAKEN",
    "E-BUNDLE-LIVENESS-RESERVED",
    "E-PARENT-NOT-MEMBER",
    "E-PARENT-WRONG-KIND", "E-PARENT-NOT-GRANT",
    "E-ANSWERS-UNKNOWN",
    "E-ANSWERS-NOT-ADDRESSED",
    "E-ANSWERS-UNOPENED",
    "E-ANSWERS-REPEATED",
    "E-FINDING-UNKNOWN",
    "E-RESOLVE-NOT-RAISER",
    "E-RESOLVE-STATE",
    "E-STAMP-NOT-REQUEST",
    "E-STAMP-NO-SNAPSHOT",
    "E-STAMP-NOTE",
    "E-STAMP-REPEATED",
    "E-STAMP-HOOK",
    "E-STAMP-KEY-REUSED",
    "E-STAMP-COMMIT",
    "E-STAMP-UNKNOWN",
    "E-SNAPSHOT-STALE",
    "E-SNAPSHOT-NOT-TO",
    "E-SNAPSHOT-NO-REF",
    "E-SNAPSHOT-NO-BYTES",
    "E-SNAPSHOT-NOT-TEXT",
    "E-OUTPUT-EXISTS",
    "E-OUTPUT-OWNERSHIP",
    "E-REF-SPELLING",
    "E-REF-UNRESOLVED",
    "E-REF-AMBIGUOUS",
    "E-REF-RANGE",
    "E-REF-TIMEOUT",
    "E-REF-GIT-ENVIRONMENT",
    "E-FILE-MISSING",
    "E-ROOT-NOT-FOUND",
    "E-CARRIER-INVALID",
    "E-CARRIER-FIELD",
}
_OPS = {
    "seat.declare", "submit", "seat.register", "seat.replace", "seat.stand_down",
    "seat.show", "show", "status", "roster", "commission", "adopt_commission",
    "export_ruling", "adopt_ruling", "render", "verify", "reconcile",
    "migrate.check", "lint.context", "daemon.stop",
}
_REASONS = {"length-prefix-invalid", "not-utf8", "not-json",
            "oversize", "truncated"}


def _is_code(value):
    return isinstance(value, str) and value in _CODE_VALUES


def _is_text(value):
    return isinstance(value, str) and bool(value) and "\n" not in value


def _is_show_text(value):
    return (isinstance(value, str) and bool(value) and
            all(ord(char) >= 32 and not 127 <= ord(char) <= 159 and
                char not in '\u2028\u2029' for char in value))


def _is_show_absolute(value):
    return _is_show_text(value) and value.startswith('/')


def _is_show_path_or_rejected(value):
    return _is_show_absolute(value) or _is_rejected(value)


def _is_digest12(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{12}", value)


def _is_count(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_root_relative_path(value):
    if (not isinstance(value, str) or not value or value.startswith("/") or
            any(part in ("", ".", "..") for part in value.split("/"))):
        return False
    try:
        received = value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return (len(received) <= 512 and
            all(unicodedata.category(scalar) not in
                {"Cc", "Cf", "Cs", "Zl", "Zp"} for scalar in value))


def _is_rejected(value):
    return (isinstance(value, RejectedValue) and
            _is_digest12(value.digest) and _is_count(value.length))


def _is_machine_result(value):
    return isinstance(value, MachineResult)


def _is_existing_targets(value):
    return isinstance(value, ExistingTargets)


def _is_reason(value):
    return isinstance(value, str) and value in _REASONS


def _is_op(value):
    return isinstance(value, str) and value in _OPS


def _is_detail(value):
    return (isinstance(value, str) and
            re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}:[A-Za-z0-9_-]{1,32}",
                         value) is not None)


def valid_install(value):
    if not isinstance(value, str) or not value.startswith("/"):
        return False
    try:
        received = value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return (len(received) <= 512 and
            all(unicodedata.category(scalar) not in
                {"Cc", "Cf", "Cs", "Zl", "Zp"} for scalar in value))


def valid_kit(value):
    return (isinstance(value, str) and len(value) <= KIT_VERSION_MAX_BYTES
            and re.fullmatch(KIT_VERSION_PATTERN, value) is not None)


def valid_fp(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


_VALIDATORS.update({
    ("show-root-hint", "path"): _is_show_absolute,
    ("show-root-hint", "root"): _is_show_absolute,
    ("show-root-hint", "rel"): _is_show_text,
    ("client-diagnostic-kept", "kind"): _is_show_text,
    ("client-diagnostic-kept", "path"): _is_show_path_or_rejected,
    ("client-diagnostic-full", "path"): _is_show_path_or_rejected,
    ("explain-heading", "code"): _is_code,
    ("explain-cause", "cause"): _is_text,
    ("explain-remedy", "remedy"): _is_text,
    ("rejected-value", "digest"): _is_digest12,
    ("rejected-value", "length"): _is_count,
    ("engine-lifecycle-line", "line"): _is_show_text,
    ("engine-status-line", "line"): _is_show_text,
    ("engine-status-json", "result"): lambda value: isinstance(value, OrderedStatusJSON),
    ("command-result", "result"): _is_machine_result,
    ("reference-line", "line"): lambda value: value == "" or _is_show_text(value),
    ("adt-refusal", "result"): _is_machine_result,
    ("adt-local-refusal", "result"): _is_machine_result,
    ("adt-lint-refusal", "result"): _is_machine_result,
    ("adt-unknown-outcome", "result"): _is_machine_result,
    ("adt-ready", "path"): _is_show_absolute,
    ("serve-open-file-soft-limit", "limit"): lambda value: _is_count(value) or type(value) is int and value == -1,
    ("serve-no-folder", "path"): _is_show_path_or_rejected,
    ("serve-no-catalogue", "path"): _is_show_path_or_rejected,
    ("serve-store-unreadable", "path"): _is_show_path_or_rejected,
    ("serve-store-unreadable", "cause"): _is_show_text,
    ("serve-store-locked", "path"): _is_show_path_or_rejected,
    ("serve-project-unavailable", "project"): _is_show_text,
    ("serve-project-unavailable", "path"): _is_show_path_or_rejected,
    ("serve-runtime-base-unsafe", "base"): _is_show_path_or_rejected,
    ("serve-runtime-base-unsafe", "path"): _is_show_path_or_rejected,
    ("serve-runtime-unnamed", "path"): _is_show_path_or_rejected,
    ("serve-runtime-takeover", "runtime"): _is_show_path_or_rejected,
    ("serve-runtime-takeover", "path"): _is_show_path_or_rejected,
    ("serve-runtime-unsafe", "runtime"): _is_show_path_or_rejected,
    ("serve-runtime-unsafe", "path"): _is_show_path_or_rejected,
    ("serve-install-incomplete", "path"): _is_show_path_or_rejected,
    ("serve-install-incomplete", "reason"): _is_show_text,
    ("serve-install-mismatch", "cause"): _is_show_text,
    ("serve-install-mismatch", "path"): _is_show_path_or_rejected,
    ("serve-provisional-stop", "instance"): _is_show_text,
    ("serve-provisional-stop", "origin"): _is_show_text,
    ("serve-provisional-stop", "holder"): _is_show_text,
    ("serve-provisional-stop", "cause"): _is_show_text,
    ("serve-provisional-stop", "offset"): _is_show_text,
    ("serve-provisional-stop", "outstanding"): lambda value: (
        isinstance(value, str) and len(value) <= 200 and all(char.isprintable() for char in value)),
    ("engine-service-stop", "run_id"): _is_show_text,
    ("engine-service-stop", "status"): _is_count,
    ("engine-service-stop", "abandoned"): _is_count,
    ("engine-service-stop", "record_path"): lambda value: (
        value == "none" or _is_show_path_or_rejected(value)),
    ("version-result", "result"): _is_machine_result,
    ("engine-root-sweep-summary", "count"): _is_count,
    ("engine-root-sweep-summary", "mode"):
        lambda value: (isinstance(value, str) and
                       value in {"daemon", "read-only record"}),
    ("engine-root-record-integrity", "cause"):
        lambda value: (isinstance(value, str) and
                       value in {"missing", "non-regular", "symlinked",
                                 "unreadable", "digest-mismatch"}),
    ("engine-root-record-integrity", "path"): _is_root_relative_path,
    ("engine-root-outside-the-record", "cause"):
        lambda value: (isinstance(value, str) and
                       value in {"foreign entry", "unexpected directory",
                                 "symlinked component",
                                 "non-directory ancestor",
                                 "root escape"}),
    ("engine-root-outside-the-record", "path"): _is_root_relative_path,
})


_VALIDATORS.update({
    ("external.could-not-evaluate", "gate"): lambda value: isinstance(value, str),
    ("external.could-not-evaluate", "cause"): lambda value: isinstance(value, str),
    ("routing.unknown-address", "addresses"): lambda value: isinstance(value, str),
    ("routing.unknown-address", "known"): lambda value: isinstance(value, str),
    ("routing.unknown-address", "notice"): lambda value: isinstance(value, str),
})


_VALIDATORS.update({('engine-root-admission-summary', field): _is_count
                    for field in ('judged', 'with_findings', 'failed', 'unevaluated', 'exempt')})


_VALIDATORS.update({
    (key, field): lambda value: isinstance(value, str) and (not value or value.splitlines() == [value])
    for key, fields in (
        ("adt-read-field", "value"),
        ("adt-read-unopened", "relay_id handle"),
        ("adt-read-ref", "ordinal spelling"),
        ("adt-read-finding", "handle severity status check summary"),
        ("adt-read-finding-unchecked", "handle severity status summary"),
        ("adt-inbox-counts", "seat_address total answered unanswered imported"),
        ("adt-inbox-counts-range", "seat_address total answered unanswered imported"),
        ("adt-inbox-counts-more", "seat_address total answered unanswered imported shown lowest"),
        ("adt-inbox-counts-range-more", "seat_address total answered unanswered imported shown lowest"),
        ("adt-inbox-row", "handle relay_id state needs sender stamp subject"),
        ("adt-inbox-row-hidden", "handle relay_id state needs sender stamp"),
        ("adt-inbox-foreign-counts", "shown"),
        ("adt-inbox-foreign-counts-more", "shown next"),
        ("adt-inbox-foreign-row", "handle relay_id state needs sender stamp source_project subject"),
        ("adt-inbox-foreign-row-hidden", "handle relay_id state needs sender stamp source_project"),
    )
    for field in fields.split()
})
_VALIDATORS[("adt-read-field", "key")] = lambda value: isinstance(value, str) and value in {
    "handle", "kind", "sender", "to", "cc", "subject", "parent", "parent_id",
    "verdict", "needs", "created_at", "imported", "source_project", "parent_project",
}


def register_inventory(entries, validators):
    for key in entries:
        if key in INVENTORY:
            raise KeyError(key)
    INVENTORY.update(entries)
    for pair, validator in validators.items():
        if pair in _VALIDATORS:
            raise KeyError(pair)
        _VALIDATORS[pair] = validator


_XPROJECT_NOTICE_TEXT = {
    'xproject-notice-subject': 'Cross-project relay {relay} to {project}: {state}',
    'xproject-notice-held': (
        'Your relay {relay} to {project} is held until the operator allows it. It does not time out.'),
    'xproject-notice-held-again': (
        'The operator withdrew the allow your relay {relay} to {project} relied on. '
        'It is held until the operator answers again.'),
    'xproject-notice-waiting-stopped': (
        'Your relay {relay} to {project} is allowed and waits because {project} is stopped. '
        'Delivery is tried again when {project} starts.'),
    'xproject-notice-delivered': 'Your relay {relay} was delivered to {project}.',
    'xproject-notice-denied': 'The operator denied your relay {relay} to {project}. It was not delivered.',
    'xproject-notice-returned-gone': (
        'Your relay {relay} was returned: {project} is no longer an active project. It was not delivered.'),
    'xproject-notice-returned-seat': (
        'Your relay {relay} was returned: a seat it names in {project} is gone. '
        'It was not delivered; send it again to the seats that remain.'),
}


def _notice_relay(value):
    return (isinstance(value, str) and
            re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', value) is not None)


def _notice_project(value):
    return isinstance(value, str) and re.fullmatch(r'[a-z0-9][a-z0-9-]{0,31}', value) is not None


def _notice_state(value):
    return isinstance(value, str) and value in {'held', 'allowed', 'delivered', 'denied', 'returned'}


register_inventory(_XPROJECT_NOTICE_TEXT, {
    **{(key, 'relay'): _notice_relay for key in _XPROJECT_NOTICE_TEXT},
    **{(key, 'project'): _notice_project for key in _XPROJECT_NOTICE_TEXT},
    ('xproject-notice-subject', 'state'): _notice_state,
})


INVENTORY.update({
    'store-job-invalid': 'Invalid job ID {job}.',
    'store-engine-running': 'Stop the engine first: adt engine stop',
    'store-holder-running': '{holder} is using the store.',
    'store-other-process': 'Another process is using the store. Try again.',
    'store-confirm-unavailable': 'Cannot confirm the report in store {root}.',
    'store-report-unfinished': 'Job {job} has not finished; there is no report to confirm.',
    'store-report-confirmed-already': 'The report for job {job} was already confirmed; nothing changed.',
    'store-report-changed': 'The report for job {job} changed since it was shown; nothing changed.',
    'store-report-unreadable': 'The report for job {job} cannot be read; nothing changed.',
    'store-confirm-report-path': 'Report for job {job}: {path}',
    'store-report-confirmed': 'The report for job {job} is confirmed; its projects join at the next engine start.',
    'store-report-sha256': 'Its SHA-256: {digest}',
    'store-path': 'Store: {root}',
    'store-project': 'Project: {project}',
    'store-legacy-folder': '2.9.7 folder: {path}',
    'store-migration-duplicates': 'More than one job already started moving this project from these folders:',
    'store-migration-id': '{job}',
    'store-started-already': ('Job {job} already started moving {project} from these folders; '
                              'continue it with adt store migrate continue {job}.'),
    'store-started-already-isolated': 'Job {job} already started moving {project} from these folders.',
    'store-started': 'Job {job} started moving {project}.',
    'store-start-notice': ('{path}: the governing seat must file the final 2.9.7 notice. '
                           'Tell affected seats to stop and restart on the v3 engine. Do not restart the 2.9.7 daemon.'),
    'store-migration-phase': 'Last checkpoint: {phase}',
    'store-migration-report-path': 'Report: {path}',
    'store-migration-report-line': '{line}',
    'store-migration-team-prompt': 'Team {team}: finished or still running? [f/r]',
    'store-migration-yes-prompt': 'Type yes to move {project} into v3:',
    'store-prompt': '{prompt}',
    'store-checked-act': '{line}',
    'store-operator-refusal': '{line}',
    'store-remedy': '{line}',
    'store-migration-job-empty': 'A migration job ID is required.',
    'store-migration-stop': ('Job {job} stopped for you: a step found its files in a state '
                             'it did not expect, so nothing more was changed.'),
    'store-migration-stop-no-job': ('Migration stopped for you: a step found its files in a state '
                                    'it did not expect, so nothing more was changed.'),
    'store-migration-stop-match': 'Expected: {expected}. Found: {found}.',
    'store-migration-stop-expected': 'the files to match the recorded migration',
    'store-migration-stop-unverified': 'the files could not be verified',
    'store-migration-stop-file': '{path} {state}',
    'store-migration-stop-digest': 'with digest {digest}',
    'store-migration-stop-file-absent': 'absent',
    'store-migration-stop-file-unverified': 'could not be verified',
    'store-migration-stop-cancel': ('To put this project back as it was before the move, '
                                    'run: adt store migrate cancel {job}'),
    'store-migration-stop-cancel-retry-alpha': (
        'Run adt store migrate cancel {job} again; if it stops again the same way, '
        'the store restore comes with the full release.'),
    'store-migration-stop-continue': 'Run adt store migrate continue {job} again.',
    'store-cutover-release-heading': 'Cutover of {job} has nearly finished.',
    'store-continue-command': '{command}',
    'store-continue-supply-seal-root': (
        'To continue migration {job}, use --store-root {root}. '
        'Give the seal root this store was started with in --seal-root.'),
    'store-continue-supply-roots': (
        'To continue migration {job}, give the store root in --store-root. '
        'Give the seal root this store was started with in --seal-root.'),
    'store-migration-seal-root-required': (
        'Job {job} requires --seal-root for this store. '
        'Run adt store migrate continue {job} --store-root {root} --seal-root <seal-root>'),
    'store-migration-seal-root-required-no-command': (
        'Job {job} requires --seal-root for this store. '
        'Give the store root in --store-root.'),
    'store-migration-seal-root-refused': (
        'Seal root {path} is not accepted. Use an absolute, already resolved path that is '
        'not the store, is not inside it, does not contain it, and does not overlap the '
        'production seal root.'),
    'store-migration-seal-root-not-allowed': (
        'The production store uses its own seal root. Run adt store migrate continue {job}'),
    'store-migration-refusal-store-reverted': (
        "The migration did not activate. This computer's approval record or the job journal "
        "does not match this migration."),
    'store-migration-refusal-seal-unusable': (
        'The migration did not activate. Cannot use the seal root {root}.'),
    'store-migration-stop-undo': 'Run adt store migrate undo {job} to put back the project.',
    'store-migration-stop-restore-alpha': ('This job cannot be put back with migration cancel. '
                                          'The store restore comes with the full release.'),
    'store-migration-stop-unmark': ('v3 cannot put back {root} safely, because it was changed after '
                                    'the move; it is left as it is, and nothing else was changed.'),
    'store-migration-stop-unmark-unknown': ('v3 could not verify the legacy folders, '
                                            'so it cannot safely put them back.'),
    'store-migration-refusal-other': 'Migration could not verify the inputs for this step.',
    'store-migration-refusal-start-name': 'The project name {project} is already reserved.',
    'store-migration-refusal-start-hold': 'Migration {job} already holds this project.',
    'store-migration-refusal-start-reservation': 'The reservation for project {project} changed before migration could start.',
    'store-migration-refusal-cutover-started': 'Migration {job} has already started moving the project and cannot be rebuilt.',
    'store-migration-refusal-copied-source': 'The saved legacy folder for migration {job} could not be verified.',
    'store-unmark-refusal-confirmation': 'Putting back legacy folders needs operator confirmation.',
    'store-unmark-refusal-route': 'The confirmed Store or route has changed.',
    'store-unmark-refusal-journal': 'The unmark journal must be separate from its source.',
    'store-unmark-refusal-reused': 'This unmark job already records a different confirmation.',
    'store-unmark-refusal-saved': 'The previous attempt could not verify that the folders could be put back.',
    'store-unmark-refusal-hold': 'Another job holds a scope needed to put back the folders.',
    'store-migration-refusal-already-moved': 'The legacy folder {path} already has a moved-layout marker.',
    'store-migration-refusal-cancel-holds': 'Migration {job} no longer has the holds it needs for cancellation.',
    'store-migration-refusal-cli-continue-phase': 'Migration {job} cannot continue from {phase}.',
    'store-migration-refusal-cli-no-manifest': 'Migration {job} has no committed manifest.',
    'store-migration-refusal-cli-offer-stale': 'The restore offer for {job} no longer names an orphaned migration.',
    'store-migration-refusal-cli-offers': 'More than one completed restore offers to put back the folders for job {job}.',
    'store-migration-refusal-cli-other-job': 'The journal does not belong to migration {job}.',
    'store-migration-refusal-cli-report-changed': 'The report for job {job} changed since it was shown.',
    'store-migration-refusal-cli-report-mismatch': 'The report for job {job} does not match the validated report.',
    'store-migration-refusal-cli-roots': 'Migration needs unique legacy root paths without "..".',
    'store-migration-refusal-cli-unmark-jobs': 'More than one unmark job has the same confirmation for {job}.',
    'store-migration-refusal-copy-bytes': 'Could not verify the copied file at {path}.',
    'store-migration-refusal-copy-directory-changed': 'The copied folder at {path} changed during verification.',
    'store-migration-refusal-copy-extra-render': 'The copy contains an unexpected rendered file at {path}.',
    'store-migration-refusal-copy-ledger-id': "The copied data file at {path} does not belong to the migration's recorded source.",
    'store-migration-refusal-copy-ledger-sequence': 'The copied data file has an invalid or duplicate sequence number.',
    'store-migration-refusal-copy-manifest': 'The copy manifest at {path} does not match the migration record.',
    'store-migration-refusal-copy-members': 'The committed copy has {count} missing or unexpected entries.',
    'store-migration-refusal-copy-missing-render': 'The copied rendered file at {path} is missing.',
    'store-migration-refusal-copy-receipt': 'The copy receipt at {path} does not match the recorded digest.',
    'store-migration-refusal-copy-receipt-evidence': 'The receipt at {path} does not match the verified copy or the record that the source was quiet.',
    'store-migration-refusal-copy-render-bytes': 'Could not verify the copied rendered file at {path}.',
    'store-migration-refusal-copy-unexpected-directory': 'The copy contains an unexpected folder at {path}.',
    'store-migration-refusal-cutover-duplicate': 'The cutover journal has a duplicate step.',
    'store-migration-refusal-seal-root-changed': 'The seal root changed for migration {job}.',
    'store-migration-refusal-cutover-holds': 'Migration {job} no longer has the holds it needs for cutover.',
    'store-migration-refusal-cutover-phase': 'Cutover requires a validated check, not phase {phase}.',
    'store-migration-refusal-directory-changed': 'The folder at {path} changed during verification.',
    'store-migration-refusal-import-digest': 'The prepared import data file does not match the import record.',
    'store-migration-refusal-import-extra-files': 'The prepared import contains unexpected files.',
    'store-migration-refusal-import-inputs-changed': 'The inputs to this import attempt do not match the migration record.',
    'store-migration-refusal-import-inputs-missing': 'The migration did not record the inputs to this import attempt.',
    'store-migration-refusal-import-ledger-changed': 'The prepared import data file changed during verification.',
    'store-migration-refusal-import-ledger-type': 'The prepared import data file is not a regular file.',
    'store-migration-refusal-legacy-check': 'Could not verify the legacy folder.',
    'store-migration-refusal-legacy-running': 'Could not confirm that the legacy daemon for {path} is down.',
    'store-migration-refusal-marker-copy-check': 'Could not verify the saved legacy folder.',
    'store-migration-refusal-marker-entry-bytes': 'The contents or permissions at {path} changed.',
    'store-migration-refusal-marker-entry-id': 'The entry at {path} was replaced.',
    'store-migration-refusal-marker-entry-presence': 'An entry at {path} appeared or disappeared.',
    'store-migration-refusal-marker-entry-type': 'The marker source entry at {path} is not a folder.',
    'store-migration-refusal-marker-observation': 'The moved-layout marker at {path} changed.',
    'store-migration-refusal-marker-source-check': 'Could not verify the source for the moved-layout marker.',
    'store-migration-refusal-mode': 'Choose a supported migration mode.',
    'store-migration-refusal-no-reservation': 'There is no inactive migration reservation to take over.',
    'store-migration-refusal-orphan': 'The Store changed for migration {job}.',
    'store-migration-refusal-prior-open': 'Previous migration {job} is still in progress or could not be verified.',
    'store-migration-refusal-prior-unreadable': 'Could not verify previous migration {job}.',
    'store-migration-refusal-project-name': 'Migration needs a project name.',
    'store-migration-refusal-quiet-missing': 'Migration {job} has no record that the source was quiet.',
    'store-migration-refusal-quiet-phase': 'Migration {job} cannot check that the source is quiet from phase {phase}.',
    'store-migration-refusal-quiet-record-invalid': 'The file or modification-time record for {path} is invalid.',
    'store-migration-refusal-quiet-records': 'The recorded file list and modification times do not match.',
    'store-migration-refusal-restore-directory': 'The restore path is not an ordinary directory.',
    'store-migration-refusal-restore-duplicate': 'The restore journal has a duplicate checkpoint for phase {phase}.',
    'store-migration-refusal-restore-file': 'The restore member is not an ordinary file.',
    'store-migration-refusal-root-alias': 'Two legacy paths refer to the same folder.',
    'store-migration-refusal-root-overlap': 'A legacy folder overlaps the migration job area.',
    'store-migration-refusal-root-unique': 'Migration needs unique legacy folder paths.',
    'store-migration-refusal-source-counts': 'The counts of original folders, fingerprints and receipts do not match.',
    'store-migration-refusal-source-directory-moved': 'The legacy folder {path} moved.',
    'store-migration-refusal-source-files-check': 'Could not verify the legacy files before importing.',
    'store-migration-refusal-source-link': 'The legacy source {path} is a link.',
    'store-migration-refusal-source-list': 'The recorded list of legacy folders does not match the copy.',
    'store-migration-refusal-source-moved': 'The legacy source {path} moved.',
    'store-migration-refusal-source-no-id': 'The legacy folder {path} has no migration identity.',
    'store-migration-refusal-source-time': 'The modification time changed for {path}.',
    'store-migration-refusal-source-unsupported': 'Migration cannot copy the legacy entry at {path}.',
    'store-migration-refusal-undo-holds': 'Migration {job} no longer has the holds it needs for undo.',
    'store-migration-refusal-undo-ledger': 'The recorded undo preparation does not match the data file.',
    'store-migration-refusal-undo-phase': 'Undo requires a completed cutover, not {phase}.',
    'store-migration-refusal-unmark-confirmation': 'The confirmation does not identify an orphaned migration for this project.',
    'store-migration-refusal-unmark-duplicate': 'The unmark journal has a duplicate checkpoint.',
    'store-migration-refusal-unmark-forward-work': 'The move at {path} has unfinished work.',
    'store-migration-refusal-unmark-hold-record': 'The recorded unmark holds do not match the folders to put back.',
    'store-migration-refusal-unmark-holds': 'Job {job} no longer has the holds it needs to put back the legacy folders.',
    'store-migration-refusal-unmark-holds-differ': 'The holds for job {job} do not match the holds needed to put back the legacy folders.',
    'store-migration-refusal-unmark-journal': 'The journal does not belong to an unmark job.',
    'store-migration-refusal-unmark-marker-check': 'Could not verify the moved-layout marker at {path}.',
    'store-migration-refusal-unmark-no-folders': 'There are no marked folders to put back.',
    'store-migration-refusal-unmark-release-record': 'The recorded unmark release does not match the folders to put back.',
    'store-migration-refusal-unmark-targets': 'The recorded list of folders to put back is invalid.',
    'store-migration-served': 'Project {project} will be served once the engine starts.',
    'store-migration-undo-advice': 'You can undo this move with adt store migrate undo {job} until its first v3 write.',
    'store-jobs-busy': 'Another job is starting; try again.',
    'store-job-lock-error': "The store's job lock could not be taken ({error}). Nothing changed.",
    'store-stop-record-header': 'Writer stop {runtime_instance_id} at {written_at}',
    'store-stop-record-item-not-committed':
        '{kind} {form} {job_id} projects={projects} files={files}: not committed',
    'store-stop-record-item-not-yet-known':
        '{kind} {form} {job_id} projects={projects} files={files}: outcome is read at the next start',
    'store-stop-record-item-read-left-running':
        '{kind} {form} {job_id} projects={projects} files={files}: read left running',
    'store-restore-open': ('Job {job}: this job is not finished: restart the engine to finish it, '
                           'or abandon it if it has stopped for you.'),
    'store-legacy-status-unknown': 'Cannot confirm that the 2.9.7 daemon is down.',
    'store-command-error': 'Cannot {command} migration in store {root} ({error}).',
    'store-cancel-done': ('Migration {job} was cancelled. Project {project} is back as it was before '
                          'the move, in its 2.9.7 folders; anything v3 found at the move is kept in {folder}.'),
    'store-cancel-no-job': 'There is no migration job {job}.',
    'store-cancel-not-started': ('Migration {job} has not begun moving the project, '
                                 'so there is nothing to cancel.'),
    'store-cancel-finished-cutover': ('Migration {job} has finished moving the project; '
                                      'use adt store migrate undo {job} instead.'),
    'store-cancel-already': 'Migration {job} was already cancelled.',
    'store-cancel-already-undone': 'Migration {job} was already undone; there is nothing to cancel.',
    'store-cancel-in-progress': 'Cancellation of {job} has started; run adt store migrate cancel {job} again.',
    'store-cancel-first-write': ('Project {project} has v3 work since the move, so cancel cannot put it '
                                 'back.'),
    'store-cancel-root-drift': 'v3 cannot put back {path} safely. {detail} Nothing was changed.',
    'store-cancel-root-unverified': 'The original folder could not be verified.',
    'store-cancel-root-retry': 'Once the cause above is cleared, run adt store migrate cancel {job} again.',
    'store-cancel-queue': 'Settle or wait out these items, then run adt store migrate cancel {job} again.',
    'store-cancel-hold': 'Migration {job} cannot be cancelled while {other} holds {scope}.',
    'store-cancel-unsafe-source': 'Cancel cannot set aside {path} safely. {why} Nothing was changed.',
    'store-cancel-source-not-file': 'It is not an ordinary file.',
    'store-cancel-source-other-owner': 'It is owned by another user.',
    'store-cancel-source-destination-taken': 'A destination name is already taken.',
    'store-cancel-source-filesystem': 'It is on a different file system.',
    'store-cancel-source-permission': 'Permission to read or verify the file was denied.',
    'store-cancel-source-unverified': 'It could not be verified.',
    'store-cancel-unsafe-state': 'Migration {job} cannot be put back safely from its current state.',
    'store-cancel-undo-release': ('Undo of {job} has nearly finished; '
                                  'run adt store migrate undo {job} again to finish it.'),
    'store-cancel-cutover-release': ('Cutover of {job} has nearly finished; '
                                     'run adt store migrate continue {job} again to finish it.'),
    'store-undo-blocker': 'Item {item} ({kind}, {state}) names this project as {names_as}.',
    'store-undo-first-write': 'This project has its first v3 write ({kind}); the move cannot be undone.',
    'store-undo-root-back': 'The 2.9.7 folder is back: {path}',
    'store-unmark-offer': '{line}',
    'store-unmark-no-offer': 'No completed restore offers to put back the 2.9.7 folders for job {job}.',
    'store-unmark-owner': 'Owner state: {state}; owner job: {owner}',
    'store-unmark-identity': 'Store ID: {store_id}',
    'store-unmark-lapsed': 'The folders were not put back under this confirmation.',

})


def terminal_field(value):
    """Keep every printable character and show terminal controls literally."""
    return ''.join(char if _is_show_text(char) else f'\\u{ord(char):04x}' for char in str(value))


def named_refusal(error, key, /, **params):
    """Attach operator wording while preserving the original error and journal data."""
    error.store_refusal = key, params
    return error


def refusal_text(error, default_key, /):
    """Render a named cause for use inside another catalogue line."""
    key, params = getattr(error, 'store_refusal', (default_key, {}))
    return render(key, **{name: terminal_field(value) for name, value in params.items()})


def emit_refusal(error, *, output):
    key, params = getattr(error, 'store_refusal', ('store-migration-refusal-other', {}))
    emit('stdout', key, output=output, **{name: terminal_field(value)
                                         for name, value in params.items()})


def _placeholders(template):
    return tuple(field for _, field, _, _ in _string.Formatter().parse(template)
                 if field is not None)


for _key in tuple(INVENTORY):
    if _key.startswith(('authority-', 'store-')):
        for _field in _placeholders(INVENTORY[_key]):
            _VALIDATORS[(_key, _field)] = _is_show_text
for _pair in (('store-migration-report-line', 'line'), ('store-prompt', 'prompt')):
    _VALIDATORS[_pair] = lambda value: value == '' or _is_show_text(value)

def _is_stop_record_field(value):
    # Stop-record fields escape CR and LF before rendering. Preserve all
    # other characters and empty fields as in the existing record format.
    return isinstance(value, str) and '\r' not in value and '\n' not in value


_VALIDATORS[('engine-status-store-record-line', 'line')] = _is_stop_record_field
for _field in ('runtime_instance_id', 'written_at'):
    _VALIDATORS[('store-stop-record-header', _field)] = _is_stop_record_field
for _key in ('store-stop-record-item-not-committed',
             'store-stop-record-item-not-yet-known',
             'store-stop-record-item-read-left-running'):
    for _field in ('job_id', 'projects', 'files'):
        _VALIDATORS[(_key, _field)] = _is_stop_record_field
    _VALIDATORS[(_key, 'kind')] = (
        lambda value: isinstance(value, str) and value in {'job', 'stop_void', 'read'})
    _VALIDATORS[(_key, 'form')] = (
        lambda value: isinstance(value, str) and value in {'worker', 'declared', 'callee', 'read'})


for _key in ('p9-notice-unopened-subject', 'p9-notice-idle-subject',
             'p9-notice-local-relay', 'p9-notice-foreign-relay'):
    for _field in _placeholders(INVENTORY[_key]):
        _VALIDATORS[(_key, _field)] = (
            _is_count if _field == 'minutes' else _is_show_text)


_VALIDATORS[('engine-cut-first-birth-remedy', 'path')] = (
    lambda value: isinstance(value, str) and value.startswith('/')
    and len(value) <= 1024 and value.isprintable()
)


_PROJECT_ID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
for _key in ('engine-birth-store-reverted-remedy',
             'engine-isolated-birth-store-reverted-remedy'):
    _VALIDATORS[(_key, 'project')] = (
        lambda value: isinstance(value, str) and _PROJECT_ID.fullmatch(value) is not None)
    _VALIDATORS[(_key, 'path')] = _VALIDATORS[('engine-cut-first-birth-remedy', 'path')]


def render(key, /, **params):
    if key not in INVENTORY:
        raise KeyError(key)
    fields = _placeholders(INVENTORY[key])
    if set(params) != set(fields):
        raise ValueError("parameter set does not match inventory template")
    for field in fields:
        validator = _VALIDATORS.get((key, field))
        if validator is None or not validator(params[field]):
            raise ValueError("invalid inventory parameter")
    return INVENTORY[key].format(**params)


def rejected_value(digest, length):
    rendered = render("rejected-value", digest=digest, length=length)
    value = RejectedValue(digest, length)
    if str(value) != rendered:
        raise AssertionError("rejected value renderer mismatch")
    return value


def machine_result(value):
    result = MachineResult(value)
    str(result)
    return result


def existing_targets(paths):
    ordered = []
    for path in paths:
        if (not isinstance(path, str) or not path or path.startswith("/") or
                any(part in ("", ".", "..") for part in path.split("/")) or
                "," in path or ";" in path or "\n" in path):
            raise ValueError("canonical root-relative relay path required")
        path.encode("utf-8")
        ordered.append(path)
    ordered.sort(key=lambda value: value.encode("utf-8"))
    if not ordered:
        return ExistingTargets(
            "none — no existing relays under the root to admit against")

    prefix = []
    used = 0
    for path in ordered:
        addition = len(path.encode("utf-8")) + (2 if prefix else 0)
        if used + addition > LIST_BUDGET:
            break
        prefix.append(path)
        used += addition
    rendered = ", ".join(prefix)
    omitted = len(ordered) - len(prefix)
    if omitted:
        rendered += " … plus %d more of %d total" % (omitted, len(ordered))
    return ExistingTargets(rendered)


def _make_emitter():
    global _FACTORY_CALLED
    if _FACTORY_CALLED:
        raise RuntimeError("emitter factory already used")
    _FACTORY_CALLED = True
    diagnostic_sink = None

    def emit(stream_name, key, /, *, output=None, **params):
        if stream_name == "stdout":
            stream = sys.stdout
        elif stream_name == "stderr":
            stream = sys.stderr
        else:
            raise ValueError("unknown stream")
        if output is not None:
            stream = output
        stream.write(render(key, **params) + "\n")
        stream.flush()

    def emit_verbatim(stream, body_bytes):
        if not isinstance(body_bytes, bytes):
            raise TypeError("stored body must be bytes")
        stream.write(body_bytes)
        if hasattr(stream, "flush"):
            stream.flush()

    def report_diagnostic(exc):
        if not isinstance(exc, BaseException):
            raise TypeError("diagnostic must be an exception")
        if diagnostic_sink is not None:
            diagnostic_sink(exc)

    def set_diagnostic_sink(sink):
        nonlocal diagnostic_sink
        if sink is not None and not callable(sink):
            raise TypeError("diagnostic sink must be callable")
        diagnostic_sink = sink

    return emit, emit_verbatim, report_diagnostic, set_diagnostic_sink


emit, emit_verbatim, report_diagnostic, set_diagnostic_sink = _make_emitter()


VALIDATOR_IDENTITIES = _VALIDATORS
OPS = frozenset(_OPS)
FRAMING_REASONS = frozenset(_REASONS)
IS_EXISTING_TARGETS = _is_existing_targets
