"""Structured relay-engine refusal registry."""

from dataclasses import dataclass
import hashlib
import json
import re

from relay_engine import strings
from relay_engine import api_definitions


E_DAEMON_DOWN_ESCALATION = "Hand-relay this escalation to the eligible starter: master-planner if a master tier exists (never the orchestrator session), else orchestrator-planner, else the operator. This escalation is the sole exception to daemon admission."


@dataclass(frozen=True)
class ErrorSpec:
    cause_key: str
    remedy_key: str
    explain_key: str
    cls: str


@dataclass(frozen=True)
class _VersionMismatchRemedy:
    stale: str
    client_install: object
    daemon_install: object

    def __str__(self):
        if self.stale == "client":
            return "update the client install at %s, then retry" % (
                self.client_install,)
        if self.stale == "daemon":
            return "update the daemon install at %s, then retry" % (
                self.daemon_install,)
        return "refresh both installs: client at %s; daemon at %s; then retry" % (
            self.client_install, self.daemon_install)


_TEXT = {
    'error-draft-shape-late-control-in-block-cause': "line {line}: {key} appears in the header block's text (lines {first} to {last}) but is not that line's own header, so the engine never reads it as {key}",
    'error-draft-shape-late-verdict-in-block-cause': "line {line}: {key} appears in this grant's header block text (lines {first} to {last}) but is not that line's own header, so authority never reads it as a verdict",
    'error-draft-shape-late-control-in-block-remedy': 'to mention the key in the header block, put it and its colon in inline code',
    'error-draft-shape-late-verdict-in-block-remedy': 'to mention the key in the header block, put it and its colon in inline code',

    'error-draft-shape-cause': 'the draft has a line the engine refuses',
    'error-draft-shape-remedy': 'run relay lint on the draft; it names the line and the fix',
    'error-draft-shape-explain': 'a draft is refused before admission when one of its lines would be read two ways: a line break other than a newline or carriage return, or a cycle, supersession or grant verdict line outside the header block',
    'error-draft-shape-separator-cause': 'line {line}, column {column}: {codepoint} {name} is a line break to some readers and ordinary text to others',
    'error-draft-shape-separator-remedy': 'use a newline there, or write the character as text, for example {codepoint}',
    'error-draft-shape-late-control-cause': 'line {line}: {key} is outside the header block (lines {first} to {last}), where the engine never reads it',
    'error-draft-shape-late-control-remedy': 'move the line into the header block, or quote it in code; to mention the key, put it and its colon in inline code',
    'error-draft-shape-late-verdict-cause': "line {line}: {key} is outside this grant's header block (lines {first} to {last}), so authority reads the grant as carrying no verdict",
    'error-draft-shape-late-verdict-remedy': 'move the line into the header block, where any value but an exact positive word denies the grant; or remove it; or quote it in code; to mention the key, put it and its colon in inline code',
    'error-draft-shape-boot-field-cause': 'the boot relay for this registration would carry a refused line shape in its {field} line',
    'error-draft-shape-boot-field-remedy': "the line is built from the registration's inputs and the root's stored commissioning record; re-register with a dispatch reference on one line that shows no cycle or supersession key with a colon, or ask the operator to re-commission the root with a commissioning path on one line that shows none",

    "error-no-root-cause": "no relay root at or above {directory}",
    "error-no-root-remedy": "pass --root with the relay root's path",
    "error-no-root-explain": "a command run without --root looks for the nearest directory at or above the working directory holding .engine/ with its relay record",
    "error-no-root-unstarted-cause": "{directory} holds .engine/ but no relay record",
    "error-no-root-unstarted-remedy": "if {directory} is not the relay root, pass --root with the relay root's path. If it is, its daemon has never been started. " + E_DAEMON_DOWN_ESCALATION,
    "error-relay-not-found-cause": "no filed relay is {target} under the root {root}",
    "error-relay-not-found-remedy": "pass the relay's root-relative path or its seq number",
    "error-no-top-seat-cause": "no top seat is recorded on this root",
    "error-no-top-seat-remedy": "have the eligible starter run daemon start --seat <address> on this root",
    "error-no-top-seat-explain": "declarations require the current key of an explicitly designated top seat",
    "error-key-mismatch-cause": "registration tag does not name the current seat occupancy",
    "error-key-mismatch-remedy": "re-register or run from the occupying session",
    "error-id-collision-cause": "dispatch id is not reusable in this run scope",
    "error-id-collision-remedy": "use a new id, or rerun with --admits-against <root-relative path of the relay currently holding this id>",
    "error-superseded-cause": "the admission target has an applied supersession",
    "error-superseded-remedy": "re-read the superseding ruling and admit against current authority",
    "error-path-escape-cause": "draft path is outside the canonical root",
    "error-path-escape-remedy": "use the canonical drafts location",
    "error-not-found-cause": "the {field} path {rel} does not exist beneath the root",
    "error-not-found-remedy": "author the {field} beneath the root and pass its root-relative path; an absolute path must lie inside the root",
    "error-header-cause": "required relay header missing or invalid: {field}",
    "error-header-remedy": "supply every required submission header",
    "error-envelope-cause": "submitted envelope does not match server-derived bytes",
    "error-envelope-remedy": "rebuild the envelope from the unchanged draft",
    "error-envelope-edge-cause": "admits_against did not resolve to exactly one existing relay under the root",
    "error-envelope-edge-remedy": "field: admits_against; expected: a single root-relative path resolving to exactly one existing relay; existing targets: {targets}",
    "error-replay-cause": "submission id was replayed with changed content",
    "error-replay-remedy": "retry the original bytes or allocate a new submission id",
    "error-storage-cause": "the run record could not complete the operation",
    "error-storage-remedy": "ask the operator to inspect diagnostics and retry after repair",
    "error-daemon-down-cause": "no live designated writer owns this root",
    "error-daemon-down-remedy": E_DAEMON_DOWN_ESCALATION,
    "error-request-not-sent-explain": "the deadline passed before the request was fully sent",
    "error-request-unanswered-explain": "after the request was fully sent, no readable answer arrived before the deadline or the connection ended, so its outcome is unknown",
    "error-request-not-sent-cause": "the service did not receive the full request in time, so nothing was applied",
    "error-request-not-sent-remedy": "run the command again",
    "error-request-unanswered-cause": "the request was sent but no readable answer came, so its outcome is unknown",
    "error-request-unanswered-remedy": (
        "before retrying, check whether it took effect; "
        "sending the same draft again replays it rather than filing it twice"),
    "error-seat-occupied-cause": "the seat already has a current occupancy",
    "error-seat-occupied-remedy": "use explicit replacement or another seat",
    "error-commission-conflict-cause": "a different commissioning record already exists",
    "error-commission-conflict-remedy": "use the existing record or a distinct child run",
    "error-commission-late-cause": "the child run already has application state",
    "error-commission-late-remedy": "commission before the child run accepts work",
    "error-run-id-mismatch-cause": "the supplied run id differs from the root run id",
    "error-run-id-mismatch-remedy": "use the root's immutable run id",
    "error-run-id-uninitialized-cause": "the root has no established run id",
    "error-run-id-uninitialized-remedy": "start the designated writer with a valid run id",
    "error-run-id-invalid-cause": "the run id does not match the filename-safe grammar",
    "error-run-id-invalid-remedy": "use one to sixty-four filename-safe characters",
    "error-framing-cause": "unparseable frame: {reason}",
    "error-framing-remedy": "send one complete frame: 4-byte big-endian length prefix + UTF-8 JSON",
    "error-wire-version-cause": "unsupported protocol version {rejected_version}",
    "error-wire-version-remedy": "send v:2",
    "error-wire-op-cause": "unknown op {rejected_op}",
    "error-wire-op-remedy": "use an op from the daemon op table",
    "error-wire-args-cause": "args schema violation for {op}: {detail}",
    "error-wire-args-remedy": "match the op's exact args schema",
    "error-daemon-stopping-cause": "daemon is draining its stop barrier",
    "error-daemon-stopping-remedy": "retry after restart; replay semantics make the retry safe",
    "error-context-budget-cause": "context page exceeded the byte budget",
    "error-context-budget-remedy": "a single record entry or accounting disagreement exceeded the per-page byte budget",
    "error-version-mismatch-cause": "client identity (kit {client_kit}, fingerprint {client_fp}, install {client_install}) does not match daemon identity (kit {daemon_kit}, fingerprint {daemon_fp}, install {daemon_install})",
    "error-version-mismatch-remedy": "{remedy}",
    "error-version-mismatch-explain-remedy": "update the lower-kit install, or refresh both installs when attribution is indeterminate",
}

_TEXT.update({
    "error-key-mismatch-explain": "the registration tag must identify the current seat occupancy",
    "error-id-collision-explain": "dispatch ids are reusable only inside their current open id scope",
    "error-superseded-explain": "admission cannot target authority replaced by an applied ruling",
    "error-path-escape-explain": "draft reads stay beneath the canonical root without following links",
    "error-not-found-explain": "submission reads its draft and key beneath the canonical root; a missing file refuses before admission",
    "error-header-explain": "submission requires the complete relay header contract",
    "error-envelope-explain": "the server-derived envelope and submitted envelope must agree",
    "error-replay-explain": "one submission id must always carry one content identity",
    "error-storage-explain": "the run record could not durably complete the requested operation",
    "error-daemon-down-explain": "mutating work requires the root's live designated writer",
    "error-seat-occupied-explain": "one seat has one current occupancy until explicit replacement",
    "error-commission-conflict-explain": "one child run has one canonical commissioning record",
    "error-commission-late-explain": "commissioning must precede child application state",
    "error-run-id-mismatch-explain": "the root's established run id is immutable",
    "error-run-id-uninitialized-explain": "a fresh root must establish its run id before adoption",
    "error-run-id-invalid-explain": "run ids use the filename-safe bounded grammar",
    "error-framing-explain": "wire input must be one complete length-prefixed UTF-8 JSON frame",
    "error-wire-version-explain": "wire requests use protocol version two",
    "error-wire-op-explain": "wire requests name one operation from the daemon table",
    "error-wire-args-explain": "wire operation arguments must match the operation schema",
    "error-daemon-stopping-explain": "the stop barrier refuses work arriving after its cutoff",
    "error-context-budget-explain": "context pagination refuses pages that exceed the byte budget",
    "error-version-mismatch-explain": "record operations require matching valid client and daemon identities",
})


def _is_not_found_rel(value):
    return (isinstance(value, str) and value and not value.startswith("/") and
            "\x00" not in value and "\n" not in value and "\r" not in value)


def _is_identity_value(value, validator):
    return strings._is_rejected(value) or validator(value)


def _is_version_mismatch_remedy(value):
    return (isinstance(value, _VersionMismatchRemedy) and
            value.stale in {"client", "daemon", "both"} and
            _is_identity_value(value.client_install, strings.valid_install) and
            _is_identity_value(value.daemon_install, strings.valid_install))


def _shape_value(value, kind):
    # Lazy import: envelope imports this registry while its module initializes.
    from relay_engine import envelope
    if kind == 'position':
        return isinstance(value, int) and not isinstance(value, bool) and value >= 1
    if kind == 'codepoint':
        return value in {pair[0] for pair in envelope.SEPARATORS.values()}
    if kind == 'name':
        return value in {pair[1] for pair in envelope.SEPARATORS.values()}
    if kind == 'control':
        return value in envelope.LATE_CONTROL_KEYS
    if kind == 'verdict':
        return (isinstance(value, str) and re.fullmatch(r'[A-Z][A-Z0-9_]*', value) is not None
                and envelope._shape_verdict_key(value))
    if kind == 'boot':
        return (isinstance(value, str) and
                (value == 'body' or re.fullmatch(r'[A-Z][A-Z0-9_]*', value) is not None))
    return False


strings.register_inventory(
    _TEXT,
    {
        ('error-no-root-cause', 'directory'): lambda v: strings._is_rejected(v) or strings._is_show_absolute(v),
        ('error-no-root-unstarted-cause', 'directory'): lambda v: strings._is_rejected(v) or strings._is_show_absolute(v),
        ('error-no-root-unstarted-remedy', 'directory'): lambda v: strings._is_rejected(v) or strings._is_show_absolute(v),
        ('error-relay-not-found-cause', 'root'): lambda v: strings._is_rejected(v) or strings._is_show_absolute(v),
        ('error-relay-not-found-cause', 'target'): lambda v: strings._is_rejected(v) or strings._is_show_text(v),
        ('error-draft-shape-separator-cause', 'line'): lambda v: _shape_value(v, 'position'),
        ('error-draft-shape-separator-cause', 'column'): lambda v: _shape_value(v, 'position'),
        ('error-draft-shape-separator-cause', 'codepoint'): lambda v: _shape_value(v, 'codepoint'),
        ('error-draft-shape-separator-cause', 'name'): lambda v: _shape_value(v, 'name'),
        ('error-draft-shape-late-control-cause', 'line'): lambda v: _shape_value(v, 'position'),
        ('error-draft-shape-late-control-in-block-cause', 'line'): lambda v: _shape_value(v, 'position'),
        ('error-draft-shape-late-control-cause', 'key'): lambda v: _shape_value(v, 'control'),
        ('error-draft-shape-late-control-in-block-cause', 'key'): lambda v: _shape_value(v, 'control'),
        ('error-draft-shape-late-control-cause', 'first'): lambda v: _shape_value(v, 'position'),
        ('error-draft-shape-late-control-in-block-cause', 'first'): lambda v: _shape_value(v, 'position'),
        ('error-draft-shape-late-control-cause', 'last'): lambda v: _shape_value(v, 'position'),
        ('error-draft-shape-late-control-in-block-cause', 'last'): lambda v: _shape_value(v, 'position'),
        ('error-draft-shape-late-verdict-cause', 'line'): lambda v: _shape_value(v, 'position'),
        ('error-draft-shape-late-verdict-in-block-cause', 'line'): lambda v: _shape_value(v, 'position'),
        ('error-draft-shape-late-verdict-cause', 'key'): lambda v: _shape_value(v, 'verdict'),
        ('error-draft-shape-late-verdict-in-block-cause', 'key'): lambda v: _shape_value(v, 'verdict'),
        ('error-draft-shape-late-verdict-cause', 'first'): lambda v: _shape_value(v, 'position'),
        ('error-draft-shape-late-verdict-in-block-cause', 'first'): lambda v: _shape_value(v, 'position'),
        ('error-draft-shape-late-verdict-cause', 'last'): lambda v: _shape_value(v, 'position'),
        ('error-draft-shape-late-verdict-in-block-cause', 'last'): lambda v: _shape_value(v, 'position'),
        ('error-draft-shape-boot-field-cause', 'field'): lambda v: _shape_value(v, 'boot'),
        ('error-draft-shape-separator-remedy', 'codepoint'): lambda v: _shape_value(v, 'codepoint'),
        ("error-framing-cause", "reason"): lambda v: v in strings.FRAMING_REASONS,
        ("error-header-cause", "field"): lambda v: (isinstance(v, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", v) is not None),
        ("error-envelope-edge-remedy", "targets"):
            strings.IS_EXISTING_TARGETS,
        ("error-not-found-cause", "field"): lambda v: v in ("draft", "key"),
        ("error-not-found-cause", "rel"): lambda v: (
            isinstance(v, strings.RejectedValue) or _is_not_found_rel(v)),
        ("error-not-found-remedy", "field"): lambda v: v in ("draft", "key"),
        ("error-wire-version-cause", "rejected_version"): lambda v: isinstance(v, strings.RejectedValue),
        ("error-wire-op-cause", "rejected_op"): lambda v: isinstance(v, strings.RejectedValue),
        ("error-wire-args-cause", "op"): lambda v: v in strings.OPS,
        ("error-wire-args-cause", "detail"): lambda v: (isinstance(v, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}:[A-Za-z0-9_-]{1,32}", v) is not None),
        ("error-version-mismatch-cause", "client_install"):
            lambda v: _is_identity_value(v, strings.valid_install),
        ("error-version-mismatch-cause", "client_kit"):
            lambda v: _is_identity_value(v, strings.valid_kit),
        ("error-version-mismatch-cause", "client_fp"):
            lambda v: _is_identity_value(v, strings.valid_fp),
        ("error-version-mismatch-cause", "daemon_install"):
            lambda v: _is_identity_value(v, strings.valid_install),
        ("error-version-mismatch-cause", "daemon_kit"):
            lambda v: _is_identity_value(v, strings.valid_kit),
        ("error-version-mismatch-cause", "daemon_fp"):
            lambda v: _is_identity_value(v, strings.valid_fp),
        ("error-version-mismatch-remedy", "remedy"):
            _is_version_mismatch_remedy,
    },
)


# v3 header refusals (DD-v3-engine § 3, § 5, § 10): one code per rule; the
# cause names the line and the refused text, the remedy needs no incident value.
_HEADER_TEXT = {
    "error-header-grammar-cause": "line {line}: {value} is not a header line of the form KEY: value (capital ASCII letters and underscores, a colon, one space, a value with no space at either end)",
    "error-header-grammar-remedy": "rewrite the line as KEY: value with one space after the colon and no space at either end of the value, or end the header block with an empty line before it",
    "error-header-grammar-explain": "every line from the first line to the first empty line is a header line",
    "error-header-unknown-key-cause": "line {line}: {key} is not a v3 header field",
    "error-header-unknown-key-remedy": "use only the fields the v3 header defines; write anything else in the body",
    "error-header-unknown-key-explain": "a header field exists only when a program reads its value",
    "error-header-duplicate-cause": "line {line}: {field} appears again; it takes one value",
    "error-header-duplicate-remedy": "keep one line for each single-valued field",
    "error-header-duplicate-explain": "KIND, TO, CC, PARENT, BUNDLE, VERDICT, NEEDS and SUBJECT take one line each",
    "error-header-empty-cause": "line {line}: {key} has no value",
    "error-header-empty-remedy": "give the field a value, or remove the line",
    "error-header-empty-explain": "a header line always carries a value",
    "error-header-control-cause": "line {line}, column {column}: {codepoint} is a control, line-separator or bidirectional-control character",
    "error-header-control-remedy": "remove the character; the header allows tab and no other control character",
    "error-header-control-explain": "a header value is one line of printable text",
    "error-header-title-line-cause": "line {line} is a title line; a v3 draft starts with header lines",
    "error-header-title-line-remedy": "delete the title line and put its text in SUBJECT",
    "error-header-title-line-late-cause": "line {line} starts with #, so no empty line separates the header from the body",
    "error-header-title-line-late-remedy": "put one empty line between the last header line and the body",
    "error-header-title-line-explain": "the subject line replaces the v2 title line",
    "error-header-crlf-cause": "line {line} ends with a carriage return",
    "error-header-crlf-remedy": "save the draft with LF line endings",
    "error-header-crlf-explain": "header lines end with a line feed alone",
    "error-header-bom-cause": "line {line} starts with a UTF-8 byte-order mark",
    "error-header-bom-remedy": "save the draft as UTF-8 without a byte-order mark",
    "error-header-bom-explain": "the first header line starts at the first byte",
    "error-header-size-cause": "the header block is {size} bytes; the limit is {limit}",
    "error-header-size-unterminated-cause": "no empty line ends the header block within its first {limit} bytes",
    "error-header-size-unterminated-remedy": "end the header with one empty line; if the header itself is that long, move detail into the body",
    "error-header-size-remedy": "move detail from the header into the body",
    "error-header-size-explain": "sizes are checked before any parse; the header block is at most 8 KiB",
    "error-body-size-cause": "the body is {size} bytes; the limit is {limit}",
    "error-body-size-remedy": "put long material in an evidence file and point to it with REF",
    "error-body-size-explain": "sizes are checked before any parse; the body is at most 64 KiB",
    "error-field-enum-cause": "line {line}: {field} value {value} is not allowed; allowed: {allowed}",
    "error-field-enum-remedy": "use an allowed value for the field",
    "error-field-enum-explain": "fields with a closed set or a fixed form refuse any other value",
    "error-field-shape-cause": "line {line}: {field} value {value} does not have the form {form}",
    "error-field-shape-remedy": "write the value in the field's form",
    "error-field-shape-explain": "fields with a fixed form refuse any other spelling",
    "error-draft-utf8-cause": "the draft is not UTF-8 text: an invalid byte sequence starts at byte offset {offset} (the first byte is offset 0), in the body",
    "error-draft-utf8-header-cause": "the draft is not UTF-8 text: an invalid byte sequence starts at byte offset {offset} (the first byte is offset 0), on header line {line}",
    "error-draft-utf8-remedy": "save the draft as UTF-8",
    "error-draft-utf8-explain": "a draft, header and body alike, is UTF-8 text",
    "error-question-address-cause": "line {line}: a QUESTION goes to operator alone, and TO is {value}",
    "error-question-address-remedy": "address the QUESTION to operator alone; to ask a seat, use another kind with NEEDS: answer",
    "error-question-address-explain": "QUESTION is reserved for decision items in the operator's queue",
    "error-field-required-cause": "the draft has no {field} line: {rule}",
    "error-field-required-remedy": "add the missing line",
    "error-field-required-explain": "required fields depend on KIND and NEEDS",
    "error-field-forbidden-cause": "line {line}: {field} is not allowed here: {rule}",
    "error-field-forbidden-remedy": "remove the line, or change KIND or NEEDS so the field applies",
    "error-field-forbidden-bundle-remedy": "remove BUNDLE to inherit the parent's bundle",
    "error-field-forbidden-explain": "some fields belong only to certain kinds, or only to replies",
    "error-field-length-cause": "line {line}: {field} is {length} characters; the limit is {limit}",
    "error-field-length-remedy": "shorten the value and put detail in the body",
    "error-field-length-explain": "length limits count characters, not bytes",
    "error-address-cause": "line {line}: {field} address {value} is refused: {reason}",
    "error-address-remedy": "write each address as <team>.<role>, <team>.<role>@<project> or operator, in lowercase, once across TO and CC",
    "error-address-explain": "addresses follow one grammar and are never case-folded",
    "error-address-alias-remedy": "write the role word {canonical}",
    "error-finding-no-check-cause": "line {line}: the finding cites REF line {cited}, and the header has {count} REF lines",
    "error-finding-no-check-remedy": "add a REF line naming the executed check's output and cite its number (1 for the first REF line), or mark the finding advisory",
    "error-finding-no-check-advisory-cause": "line {line}: the finding starts with the number {cited}, read as a REF line, and the header has {count} REF lines",
    "error-finding-no-check-relay-cause": "line {line}: the finding's check, REF line {cited}, names relay {value}; a blocking finding's check is a local path or a Git-pinned file",
    "error-finding-no-check-foreign-cause": "line {line}: the finding's check, REF line {cited}, names relay {value} from another project; a finding's check is a local path, a Git-pinned file, or a relay of this project",
    "error-finding-no-check-advisory-remedy": "cite an existing REF line by its number (1 for the first), or start the summary with a word",
    "error-finding-no-check-foreign-remedy": "cite a REF line naming a local path or a Git-pinned file; an advisory finding may instead cite a relay of this project",
    "error-finding-no-check-explain": "a blocking finding cites the REF line that records its executed check",
}


def _is_line(value):
    return strings._is_count(value) and value >= 1


def _is_header_key(value):
    return (isinstance(value, str) and len(value) <= 64 and
            re.fullmatch(r"[A-Z][A-Z_]*(?:\.\.\.)?", value) is not None)


def _is_header_text(value):
    return strings._is_show_text(value) and len(value) <= 512


_HEADER_VALIDATORS = {}
for _key, _template in _HEADER_TEXT.items():
    for _field in strings._placeholders(_template):
        _HEADER_VALIDATORS[(_key, _field)] = {
            "line": _is_line, "column": _is_line,
            "size": strings._is_count, "limit": strings._is_count,
            "length": strings._is_count, "count": strings._is_count,
            "offset": strings._is_count,
            "key": _is_header_key, "field": _is_header_key,
            "codepoint": lambda v: (isinstance(v, str) and
                                    re.fullmatch(r"U\+[0-9A-F]{4,6}", v) is not None),
        }.get(_field, _is_header_text)
strings.register_inventory(_HEADER_TEXT, _HEADER_VALIDATORS)

strings.register_inventory({
    "error-sql-version-cause": "the embedded SQL library is version {found}; the engine needs {minimum} or newer",
    "error-sql-version-remedy": "run the engine with a Python whose embedded SQL library is at least the minimum named in the cause",
    "error-schema-mismatch-cause": "the store file holds {found}",
    "error-schema-mismatch-remedy": "point the engine at an empty file, or at a store that this engine version created",
    "error-schema-mismatch-explain": "the engine creates its tables only in an empty file and opens only a store of its own schema version and table definitions",
    "error-sql-version-explain": "the engine's tables are strict tables, which need SQL library 3.37.0 or newer",
}, {
    ("error-sql-version-cause", "found"):
        lambda v: isinstance(v, str) and re.fullmatch(r"[0-9]{1,4}(\.[0-9]{1,4}){2}", v) is not None,
    ("error-schema-mismatch-cause", "found"):
        lambda v: strings._is_show_text(v) and len(v) <= 200,
    ("error-sql-version-cause", "minimum"):
        lambda v: isinstance(v, str) and re.fullmatch(r"[0-9]{1,4}(\.[0-9]{1,4}){2}", v) is not None,
})

# Item 11 diagnostics (DD-v3-engine § 10): typed codes instead of
# misattributed or untyped failures.
def _is_reason(value):
    """A short reason: a fixed phrase or an errno text (fold C9)."""
    return strings._is_show_text(value) and len(value) <= 80

strings.register_inventory({
    "error-file-missing-cause": "the file {path} cannot be read: {reason}",
    "error-file-missing-remedy": "pass the path of an existing regular file you can read; a --from-file list is UTF-8 text",
    "error-file-missing-explain": "a file argument names an existing regular file, read without following a FIFO, and a carrier is never read through a symlink",
    "error-root-not-found-cause": "no relay root at or above {directory}, the --root given: {reason}",
    "error-root-not-found-remedy": "pass --root with a relay root's path: the directory that holds .engine/",
    "error-root-not-found-explain": "--root names a relay root or a directory inside one",
    "error-carrier-invalid-cause": "the carrier is not a framed record; it may be truncated or edited",
    "error-carrier-invalid-remedy": "export the ruling again with relay export-ruling and adopt the new file unchanged",
    "error-carrier-invalid-explain": "a ruling carrier is a framed record whose digest matches its bytes",
    "error-carrier-invalid-field-cause": "the carrier's {field} cannot be used: {reason}",
    "error-carrier-invalid-target-cause": "the carried ruling supersedes {path}, which this root does not hold",
    "error-carrier-invalid-target-remedy": "adopt the carrier in the root that holds the superseded relay, or ask the exporter which root that is",
    "error-carrier-field-cause": "the carrier is a framed record, but not a version 1 ruling carrier",
    "error-carrier-field-remedy": "export the ruling again with relay export-ruling and adopt the new file unchanged",
    "error-carrier-field-explain": "a ruling carrier holds exactly the fields relay export-ruling writes",
}, {
    ("error-file-missing-cause", "path"):
        lambda v: strings._is_rejected(v) or strings._is_show_absolute(v),
    ("error-file-missing-cause", "reason"): _is_reason,
    ("error-root-not-found-cause", "reason"): _is_reason,
    ("error-carrier-invalid-field-cause", "field"):
        lambda v: isinstance(v, str) and v in {"ruling_body_b64", "ruling_content_digest"},
    ("error-carrier-invalid-field-cause", "reason"):
        lambda v: isinstance(v, str) and v in {
            "not base64", "not UTF-8 text", "does not match the carried body",
            "the ruling names no SUPERSEDES target"},
    ("error-carrier-invalid-target-cause", "path"):
        lambda v: strings._is_rejected(v) or (strings._is_show_text(v) and len(v) <= 300),
    ("error-root-not-found-cause", "directory"):
        lambda v: strings._is_rejected(v) or strings._is_show_absolute(v),
})


# v3 submit rules (DD-v3-engine § 5, § 8, E-OP2): one code per rule.
_SUBMIT_TEXT = {
    "error-submission-key-reused-cause": "this sender party already used the submission key for different draft bytes",
    "error-submission-key-reused-remedy": "retry the original bytes with this key, or use a new key for a new submission",
    "error-submission-key-reused-explain": "a sender party and submission key identify one exact full input and its original admission receipt",
    "error-parent-unknown-foreign-cause": "line {line}: PARENT {value} names no relay you received from that project",
    "error-parent-unknown-foreign-remedy": "name a relay you received from that project, or a relay of this project",
    "error-parent-unknown-foreign-explain": "PARENT may name a relay you received from the named project",
    "error-parent-unknown-cause": "line {line}: PARENT {value} names no relay in this project",
    "error-parent-unknown-remedy": "name a handle or UUID of a relay in this project; adt inbox lists the relays sent to you",
    "error-parent-unknown-explain": "PARENT names a relay of the sender's own project",
    "error-bundle-parent-has-bundle-cause": "line {line}: parent {value} already has a bundle",
    "error-bundle-parent-has-bundle-remedy": "remove BUNDLE to inherit the parent's bundle",
    "error-bundle-parent-has-bundle-explain": "a live PLAN with NEEDS review can open a bundle only under an unbundled imported parent",
    "error-bundle-parent-not-imported-cause": "line {line}: parent {value} has no committed import provenance",
    "error-bundle-parent-not-imported-remedy": "remove BUNDLE or name a selectable imported relay",
    "error-bundle-parent-not-imported-explain": "the selected parent needs committed import provenance to open a new bundle",
    "error-bundle-liveness-reserved-cause": "line {line}: the parent is in the bundle reserved for liveness notices",
    "error-bundle-liveness-reserved-remedy": "reply without that PARENT or open your own bundle",
    "error-bundle-liveness-reserved-explain": "only the engine may file a relay in the reserved liveness bundle",
    "error-bundle-name-taken-cause": "line {line}: bundle {value} already exists in this project",
    "error-bundle-name-taken-remedy": "choose a fresh BUNDLE name and submit using the normal submission-key rules",
    "error-bundle-name-taken-explain": "a live PLAN opening a bundle under imported history needs a fresh project-scoped bundle name",
    "error-repo-unknown-cause": "line {line}: REPO {value} names no repository of this project",
    "error-repo-unknown-remedy": "name a repository this project has registered, by its name; a path or a URL is not a name",
    "error-repo-unknown-explain": "REPO names the repository a go-ahead is for, among the sender's own project's repositories",
    "error-parent-not-member-cause": "line {line}: PARENT {value} was neither addressed to you (TO or CC) nor written by you",
    "error-parent-not-member-remedy": "name a relay addressed to you or written by you; if the grant you need is not among them, ask for it again and name the answer",
    "error-parent-not-member-explain": "a reply joins only a lineage its seat took part in",
    "error-parent-wrong-kind-cause": "line {line}: PARENT {value} is not an IMPL with NEEDS act",
    "error-parent-wrong-kind-remedy": "name the implementation dispatch as PARENT",
    "error-parent-wrong-kind-explain": "an authenticated implementation report joins the lineage of an implementation dispatch",
    "error-parent-not-grant-cause": "line {line}: PARENT {value} is not your native implementation dispatch",
    "error-parent-not-grant-remedy": "name a native implementation dispatch with a registered repository and only your seat in TO",
    "error-parent-not-grant-explain": "an authenticated implementation report requires a native dispatch addressed only to its implementer",
    "error-answers-unknown-foreign-cause": "line {line}: ANSWERS {value} names no relay you received from that project",
    "error-answers-unknown-foreign-remedy": "name a relay you received from that project, or a relay of this project that was sent to you",
    "error-answers-unknown-foreign-explain": "ANSWERS may name a relay you received from the named project",
    "error-answers-unknown-cause": "line {line}: ANSWERS {value} names no relay in this project",
    "error-answers-unknown-remedy": "name a handle or UUID of a relay in this project that was sent to you",
    "error-answers-unknown-explain": "ANSWERS names relays of the sender's own project",
    "error-answers-not-addressed-cause": "line {line}: ANSWERS {value} was not sent to you (TO or CC)",
    "error-answers-not-addressed-remedy": "list only relays sent to you; a relay you wrote is not one you answer",
    "error-answers-not-addressed-explain": "a reply answers only relays its seat was sent",
    "error-answers-unopened-cause": "line {line}: ANSWERS {value} has not been opened by you",
    "error-answers-unopened-remedy": "read the relay, then send the reply again",
    "error-answers-unopened-explain": "a seat's reply answers only relays it has read",
    "error-answers-repeated-cause": "line {line}: ANSWERS {value} is this reply's PARENT or is named on an earlier ANSWERS line",
    "error-answers-repeated-remedy": "name each answered relay once, and the parent only in PARENT",
    "error-answers-repeated-explain": "each relay a reply answers is named once",
    "error-finding-unknown-cause": "line {line}: {field} names finding {value}, which this project does not have",
    "error-finding-unknown-remedy": "use the finding handle F<n> shown on the review relay that raised it",
    "error-finding-unknown-explain": "FIXES and RESOLVE name findings raised in the same project",
    "error-resolve-not-raiser-cause": "line {line}: finding {value} was raised by another seat, and you do not hold the orchestrator-planner role",
    "error-resolve-not-raiser-remedy": "ask the seat that raised the finding, or the orchestrator planner, to resolve it",
    "error-resolve-not-raiser-explain": "only the raiser or an orchestrator planner resolves a finding",
    "error-resolve-state-cause": "line {line}: {field} {transition} does not apply to finding {value}, whose status is {status}",
    "error-resolve-state-remedy": "FIXES follows open; fix-accepted and fix-refused follow fixed; withdrawn follows open or fixed",
    "error-resolve-state-explain": "a finding moves from open to fixed, then to fix-accepted, back to open on fix-refused, or to withdrawn",
}
_FINDING_STATUSES = {"open", "fixed", "fix-accepted", "withdrawn"}
_TRANSITIONS = {"fixes", "fix-accepted", "fix-refused", "withdrawn"}
strings.register_inventory(_SUBMIT_TEXT, {
    (key, field): {"line": _is_line, "field": _is_header_key,
                   "value": _is_header_text,
                   "status": lambda v: v in _FINDING_STATUSES,
                   "transition": lambda v: v in _TRANSITIONS}[field]
    for key, template in _SUBMIT_TEXT.items()
    for field in strings._placeholders(template)
})


strings.register_inventory({
    "error-system-review-refused-cause": "the system review request cannot be filed: {reason}",
    "error-system-review-refused-remedy": "use a plain seat context and an open writer transaction, and name one reviewer and an existing local bundle",
    "error-system-review-refused-explain": "a system review request joins an existing bundle within the caller's writer transaction",
}, {
    ("error-system-review-refused-cause", "reason"): _is_reason,
})


# Admission-hook values are type identities only, never exception messages.
def _is_hook_name(value):
    return (isinstance(value, str) and 0 < len(value) <= 256 and
            re.fullmatch(
                r"[A-Za-z_][A-Za-z0-9_]*(?:\.(?:[A-Za-z_][A-Za-z0-9_]*|<locals>|<lambda>))*",
                value) is not None)


def _is_hook_kind(value):
    return (isinstance(value, str) and 0 < len(value) <= 128 and
            re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value) is not None)


_HOOK_TEXT = {
    'error-admission-reservation-undone': 'what the admission hook {hook} reserved was undone by another writer, and the operator was told',
    'error-stamp-reservation-undone': 'the reservation made by stamp hook {hook} was undone by another writer, and the operator was told',
    'error-admission-commit-cause': "the store did not complete this admission's commit; nothing from this draft was stored",
    'error-admission-commit-remedy': 'submit this draft again',
    'error-admission-commit-explain': 'a commit the store did not complete is rolled back, and the refusal written after it makes that rollback permanent, so the draft is refused as a whole',
    'error-admission-unknown-cause': 'this draft was not stored, and whether what the admission hook {hook} reserved was released is not yet known',
    'error-admission-unknown-commit-unconfirmed-cause': 'whether this draft was stored is not yet known: the store did not confirm its commit',
    'error-admission-unknown-remedy': "resubmit this draft unchanged, under its original submission key, and not as a new draft or under a new key: if it was stored you receive its original receipt, and otherwise it is admitted once; if that is refused with authority.reservation-unresolved, the engine start's settlement has not committed yet, so resubmit once that refusal clears",
    'error-admission-unknown-explain': "a draft resubmitted unchanged under its key returns a stored relay's receipt before anything is recorded again, or is admitted once; a reservation not released now is released by that admission or settled at the next engine start, which tells the operator",
    'error-store-busy-cause': 'the store was busy and this attempt could not finish; this attempt committed nothing',
    'error-store-busy-remedy': 'send the same draft again with the same submission key',
    'error-store-busy-explain': 'a busy store stops an attempt before it commits, and an earlier attempt under the same key is answered by its receipt, so sending the same draft again is safe',
    "error-admission-hook-cause": "the admission hook {hook} failed with {kind}; nothing from this draft was stored",
    "error-admission-hook-ended-transaction-cause": "the admission hook {hook} ended the transaction; nothing from this draft was stored",
    "error-admission-hook-remedy": "report it to the orchestrator; the draft can be submitted again once the hook is fixed",
    "error-admission-hook-explain": "admission and the hook's records commit together, so a failed hook refuses the whole draft rather than storing a relay without them",
}
strings.register_inventory(_HOOK_TEXT, {
    (key, field): ({"hook": _is_hook_name, "kind": _is_hook_kind}[field]
                   if key.startswith("error-admission-hook-") else
                   lambda value: _is_hook_name(value) or isinstance(value, strings.RejectedValue))
    for key, template in _HOOK_TEXT.items()
    for field in strings._placeholders(template)
})


_STAMP_TEXT = {
    "error-stamp-not-request-cause": "the relay is not a design or plan review request in this project",
    "error-stamp-not-request-remedy": "name a design or plan review request by its handle or relay id",
    "error-stamp-not-request-explain": "a stamp records approval of a design or plan that asks for review",
    "error-stamp-no-snapshot-cause": "the review request has no snapshot to stamp",
    "error-stamp-no-snapshot-remedy": "approve the request with a review relay instead",
    "error-stamp-no-snapshot-explain": "a stamp approves the artifact copies recorded with a review request",
    "error-stamp-note-cause": "the stamp needs a note of 1 to 200 visible characters on one line",
    "error-stamp-note-remedy": "give a short note with ordinary spaces and no hidden characters",
    "error-stamp-note-explain": "the note is stored with the approval and shown in the notice",
    "error-stamp-repeated-cause": "this seat already stamped the review request",
    "error-stamp-repeated-remedy": "read the existing approval notice",
    "error-stamp-repeated-explain": "each approver may record one stamp for a given request",
    "error-stamp-hook-cause": "the stamp hook {hook} failed with {kind}; nothing from this stamp was stored",
    "error-stamp-hook-ended-transaction-cause": "the stamp hook {hook} ended the transaction; nothing from this stamp was stored",
    "error-stamp-hook-remedy": "report the hook fault to the orchestrator before trying again",
    "error-stamp-hook-explain": "the stamp and the hook's records commit together",
    "error-stamp-key-reused-cause": "this request key was used for another stamp",
    "error-stamp-key-reused-remedy": "retry the original request and note with this key or use a new key for a different stamp",
    "error-stamp-key-reused-explain": "a key identifies one approval from the same seat, including the request and note",
    "error-stamp-commit-cause": "the store did not complete this stamp's commit, and nothing from it was stored",
    "error-stamp-commit-remedy": "try again with the same request key, request and note",
    "error-stamp-commit-explain": "the failed stamp was rolled back before its refusal was recorded",
    "error-stamp-unknown-cause": "the stamp was not stored, and whether its hook's reservation was released is not yet known",
    "error-stamp-unknown-commit-unconfirmed-cause": "whether the stamp was stored is not yet known",
    "error-stamp-unknown-remedy": "it is safe to stamp again with the same request key, request and note",
    "error-stamp-unknown-explain": "the retry returns the stored stamp if it exists or tries once to record it",
}
strings.register_inventory(_STAMP_TEXT, {
    (key, field): {"hook": _is_hook_name, "kind": _is_hook_kind}[field]
    for key, template in _STAMP_TEXT.items()
    for field in strings._placeholders(template)
})


# A served sender's binding (slice 2a D5): raised by Platform's binding check, never by Engine.
_SENDER_REASONS = {"key_replaced", "seat_stood_down", "session_not_current"}
_SENDER_TEXT = {
    "error-sender-not-current-cause": "the sender's seat binding is not current ({reason}); nothing from this draft was stored",
    "error-sender-not-current-remedy": "sign in again with the seat's current key and session, then submit the same draft again",
    "error-sender-not-current-explain": "a served submit is admitted only while the sender's key, seat and session are current; key_replaced, seat_stood_down and session_not_current name what changed",
}
strings.register_inventory(_SENDER_TEXT, {
    (key, field): {"reason": lambda v: isinstance(v, str) and v in _SENDER_REASONS}[field]
    for key, template in _SENDER_TEXT.items()
    for field in strings._placeholders(template)
})


# v3 review snapshots (DD-v3-engine § 17): one code per rule.
_SNAPSHOT_TEXT = {
    "error-snapshot-stale-stamp-cause": "{value} changed after review request #{handle} snapshotted it",
    "error-snapshot-not-to-stamp-cause": "only a TO addressee of review request #{handle} may stamp it",
    "error-snapshot-stale-cause": "line {line}: {value} changed after review request #{handle} snapshotted it",
    "error-snapshot-stale-remedy": "request review of the current copy, then approve that request",
    "error-snapshot-stale-explain": "an approve locks the copy the review request saw, so the artifact must be unchanged when the approve is submitted",
    "error-snapshot-not-to-cause": "line {line}: only a TO addressee of review request #{handle} may approve it",
    "error-snapshot-not-to-remedy": "ask a TO addressee of the request to approve it, or reply with another verdict",
    "error-snapshot-not-to-explain": "an approve that locks a snapshot comes from a seat the request asked for review",
    "error-snapshot-no-ref-cause": "line {line}: this approve of review request #{handle} references none of the artifacts the request snapshotted",
    "error-snapshot-no-ref-remedy": "add a REF line for each artifact you approve, naming the file or Git path the request named",
    "error-snapshot-no-ref-explain": "an approve names the artifacts it locks",
    "error-snapshot-no-bytes-cause": "snapshot {handle} holds no bytes: {reason}",
    "error-snapshot-no-bytes-remedy": "read the artifact at the recorded digest from where it lives, such as Git at the cited commit",
    "error-snapshot-no-bytes-explain": "a file over 1 MiB is recorded by digest only, and a Git snapshot is read from Git",
    "error-snapshot-not-text-cause": "snapshot {handle} is not UTF-8 text",
    "error-snapshot-not-text-remedy": "write clean copies of both snapshots and compare them with a tool that reads bytes",
    "error-snapshot-not-text-explain": "a line difference is computed only between UTF-8 texts",
    "error-output-exists-cause": "{path} already exists",
    "error-output-exists-remedy": "name a path that does not exist, or ask for the file to be overwritten",
    "error-output-exists-explain": "a clean copy never replaces a file unless asked",
}
_NO_BYTES_REASONS = {"the file was over 1 MiB when the request was submitted",
                     "a Git snapshot is read from its repository, which was not given",
                     "a Git snapshot's repository is not known to this project",
                     "a Git snapshot's repository has no registered checkout in this project",
                     "no evidence store was configured when the request was submitted",
                     "the blob cannot be read from its checkout",
                     "no evidence store was given to read its bytes",
                     "the evidence store does not hold its bytes",
                     "the evidence store reports its bytes missing",
                     "the evidence store reports its bytes corrupt",
                     "the evidence store cannot decode its bytes"}
strings.register_inventory(_SNAPSHOT_TEXT, {
    (key, field): {"line": _is_line, "value": _is_header_text,
                   "handle": lambda v: strings._is_count(v) and v >= 1,
                   "reason": lambda v: v in _NO_BYTES_REASONS,
                   "path": lambda v: strings._is_rejected(v) or (
                       strings._is_show_text(v) and len(v) <= 300)}[field]
    for key, template in _SNAPSHOT_TEXT.items()
    for field in strings._placeholders(template)
})


# OB-SNAP-ACL-1 (DD-v3-engine-snapshot-acl D7): an overwrite that cannot keep the file's owner or group.
_OWNERSHIP_TEXT = {
    "error-output-ownership-cause": "{path} is not overwritten: the copy cannot keep its {reason}",
    "error-output-ownership-remedy": "remove the file or write the copy elsewhere",
    "error-output-ownership-explain": "a copy never takes over a file another user or group owns",
}
_OWNERSHIP_REASONS = frozenset({"owner", "group"})
strings.register_inventory(_OWNERSHIP_TEXT, {
    (key, field): {"path": lambda v: strings._is_rejected(v) or (
                       strings._is_show_text(v) and len(v) <= 300),
                   "reason": lambda v: v in _OWNERSHIP_REASONS}[field]
    for key, template in _OWNERSHIP_TEXT.items()
    for field in strings._placeholders(template)
})


# v3 references (DD-v3-engine § 6): one code per refusal rule.
_REF_TEXT = {
    "error-ref-spelling-cause": "REF {value} is not a reference spelling: {reason}",
    "error-ref-spelling-remedy": "write #<n>, #<n>@<project>, a lowercase UUID, <repo>@<rev>:<path>[#L<a>[-L<b>]] or file:<absolute or ~/ path>, exactly as it re-renders",
    "error-ref-spelling-explain": "a reference is accepted only when its parsed parts re-render to the same text",
    "error-ref-unresolved-cause": "REF {value} does not resolve: {reason}",
    "error-ref-unresolved-foreign-cause": "REF {value} names no relay this seat has received from that project",
    "error-ref-unresolved-foreign-remedy": "cite a relay of that project that this seat has received, or remove the REF",
    "error-ref-unresolved-foreign-explain": "a seat can cite another project's relay only after it has received it; the engine does not say whether any other relay exists there",
    "error-ref-unresolved-remedy": "commit the file, or correct the repository, revision or path",
    "error-ref-unresolved-relay-remedy": "correct the relay handle or project name, or cite a relay that has been filed",
    "error-ref-unresolved-explain": "every reference target is checked when the relay is submitted",
    "error-ref-ambiguous-cause": "REF {value} is ambiguous: an entry named {literal} also exists at commit {commit}",
    "error-ref-ambiguous-remedy": "rename the entry whose name ends in a line suffix, or cite another file",
    "error-ref-ambiguous-explain": "a path ending in #L<n> could name a file or a line range, so both existing is refused",
    "error-ref-range-cause": "REF {value} cites lines {start} to {end}; the file has {count} lines at commit {commit}",
    "error-ref-range-remedy": "cite lines inside the file at that revision",
    "error-ref-range-explain": "a line range is checked against the file at the cited revision",
    "error-ref-timeout-cause": "REF {value} was not checked: a Git query reached its time limit",
    "error-ref-timeout-remedy": "retry the submit; if it repeats, the machine is busy or the repository is large for the limit",
    "error-ref-timeout-explain": "Git queries run under a time limit; reaching it says nothing about the reference",
    "error-ref-git-environment-cause": "REF {value} was not checked: the engine's environment holds {count} GIT_ variables, among them {name}, which change what Git answers",
    "error-ref-git-environment-remedy": "start the engine with no GIT_ variables in its environment",
    "error-ref-git-environment-explain": "references resolve against the repository alone, so a variable that selects or configures Git is refused",
}


def _is_ref_text(value):
    return strings._is_show_text(value) and len(value) <= 512


def _is_commit(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", value) is not None


strings.register_inventory(_REF_TEXT, {
    (key, field): {"commit": _is_commit, "start": strings._is_count,
                   "name": lambda v: (isinstance(v, str) and v.startswith("GIT_")
                                      and strings._is_show_text(v) and len(v) <= 64),
                   "end": strings._is_count, "count": strings._is_count,
                   }.get(field, _is_ref_text)
    for key, template in _REF_TEXT.items()
    for field in strings._placeholders(template)
})


def _spec(stem, cls):
    return ErrorSpec("error-%s-cause" % stem,
                     "error-%s-remedy" % stem,
                     "error-%s-explain" % stem, cls)


_SETTINGS_TEXT = {
    "error-setting-operator-only-cause": "only the operator may change project settings",
    "error-setting-operator-only-remedy": "ask the operator to make this setting change",
    "error-setting-operator-only-explain": "the setting step accepts only the operator principal supplied by the authenticated caller",
    "error-setting-unknown-cause": "the setting key is not registered",
    "error-setting-unknown-remedy": "use doorbell_off_minutes (int from 1 to 1440), or delivery_interval_seconds (int from 0 to 600)",
    "error-setting-unknown-explain": "project settings accept only the two registered keys",
    "error-setting-value-cause": "the setting value has the wrong type or is outside its range",
    "error-setting-value-remedy": "use doorbell_off_minutes (int from 1 to 1440), or delivery_interval_seconds (int from 0 to 600); bool is not an int for this setting",
    "error-setting-value-explain": "doorbell_off_minutes requires an integer from 1 to 1440, and delivery_interval_seconds requires an integer from 0 to 600",
    "error-delivery-interval-margin-cause": "the delivery interval must stay at least one minute under the doorbell-off threshold",
    "error-delivery-interval-margin-remedy": "lower delivery_interval_seconds first, or raise doorbell_off_minutes first, so that the interval is at most the threshold in seconds less 60",
    "error-delivery-interval-margin-explain": "a held relay must ring before the doorbell-off notice can count it",
}
strings.register_inventory(_SETTINGS_TEXT, {})


_AUTHORITY_TEXT = {
    'error-authority-store-reverted-cause': 'the approval records for project {project} no longer match their current state',
    'error-authority-store-reverted-remedy': 'ask the operator to check the project before trying again',
    'error-authority-store-reverted-explain': 'approval changes stop when the current project records cannot be confirmed',
    'error-authority-reservation-unresolved-cause': 'an earlier approval change for project {project} is not resolved',
    'error-authority-reservation-unresolved-remedy': 'ask the operator to finish settlement before trying again',
    'error-authority-reservation-unresolved-explain': 'approval changes stop until the pending outcome has been settled',
    'error-authority-project-stopped-cause': 'this project is stopped',
    'error-authority-project-stopped-remedy': 'start the project, then commit again',
    'error-authority-project-stopped-explain': 'while a project is stopped no agent of it commits, whatever its role',
    'error-authority-cross-project-commit-cause': 'this session is a seat of another project',
    'error-authority-cross-project-commit-remedy': 'commit from a seat of this project',
    'error-authority-cross-project-commit-explain': "a seat commits only in its own project's checkouts",
    'error-authority-session-not-current-cause': 'this session no longer holds its seat',
    'error-authority-session-not-current-remedy': "sign this session in as its seat, or commit from the seat's current session",
    'error-authority-session-not-current-explain': "the reason names why: a newer sign-in, the operator's unseat, a sign-in that never committed, a replaced occupant, a stood-down seat, a closed team, or a project that could not be read",
    'error-authority-protected-ref-push-cause': 'a seat may not push to a protected branch',
    'error-authority-protected-ref-push-remedy': 'merge through the pinned PR merge',
    'error-authority-protected-ref-push-explain': 'protected branches change only by a pinned merge',
    'error-authority-api-merge-refused-cause': 'a seat may not write a protected branch through the API',
    'error-authority-api-merge-refused-remedy': 'use the pinned PR merge',
    'error-authority-api-merge-refused-explain': 'protected branches change only by a pinned merge',
    'error-authority-merge-target-unmeasured-cause': "the merge hook could not read the pull request's target branch",
    'error-authority-merge-target-unmeasured-remedy': 'try the merge again; if it repeats, ask the operator',
    'error-authority-merge-target-unmeasured-explain': 'a merge is checked against the branch it lands on, read at the merge',
    'error-authority-release-needs-operator-cause': "this pull request targets the release branch, which only the operator's go-ahead merges",
    'error-authority-release-needs-operator-remedy': 'ask the operator for a go-ahead on this pull request',
    'error-authority-release-needs-operator-explain': "the orchestrator's own merge slip never merges into the release branch",
    'error-authority-head-moved-cause': "the pull request's head is not the head this merge was claimed and approved at",
    'error-authority-head-moved-remedy': 'claim the merge again at the new head',
    'error-authority-head-moved-explain': 'a go-ahead covers one head',
    'error-authority-target-moved-cause': "the pull request's target branch is not the one claimed",
    'error-authority-target-moved-remedy': "the pull request's target changed after its claim, and a claim at the same head keeps the target it recorded; push a new commit to the pull request and claim its new head",
    'error-authority-target-moved-explain': 'a go-ahead covers one target',
    'error-authority-operator-pending-cause': "this merge waits for the operator's go-ahead",
    'error-authority-operator-pending-remedy': "wait for the operator's answer in the queue",
    'error-authority-operator-pending-explain': 'merges into the release branch, every merge during a restore hold, every merge of a pull request claimed before a restore, and every merge whose claim has no reviewer who can answer, need the operator',
    'error-authority-findings-open-cause': 'the bundle has an open blocking finding',
    'error-authority-findings-open-remedy': 'resolve the finding, then merge',
    'error-authority-findings-open-explain': 'a merge waits until no blocking finding is open, except those a waiver listed',
    'error-authority-merge-head-unpinned-cause': "this merge does not pin the pull request's head",
    'error-authority-merge-head-unpinned-remedy': 'merge with the head your merge slip names',
    'error-authority-merge-head-unpinned-explain': 'a merge slip allows one head',
    'error-authority-merge-flag-refused-cause': '--auto and --admin merges are refused',
    'error-authority-merge-flag-refused-remedy': 'merge without the flag, under your merge slip',
    'error-authority-merge-flag-refused-explain': 'a flagged merge lands at a time or head no slip checked',
    'error-authority-hook-bypass-cause': "a seat may not skip the kit's hooks for a command",
    'error-authority-hook-bypass-remedy': 'run the command without the bypass',
    'error-authority-hook-bypass-explain': "the hooks check every seat's commit and push",
    'error-authority-hook-disable-cause': "this would switch the kit's hooks off for every session that works here later",
    'error-authority-hook-disable-remedy': 'if you mean to, do it from your own terminal, which the hooks never check',
    'error-authority-hook-disable-unblocker': "Only the operator changes the kit's hooks, from their own terminal; tell them what you wanted to change and why.",
    'error-authority-hook-disable-hook-remedy': "Leave the hooks as they are; changing them is the operator's to do.",
    'error-authority-hook-disable-explain': "the hooks check every agent's commits, pushes and merges, so only the operator's terminal changes them",
    'error-authority-key-file-read-cause': 'an agent session may not read this key file',
    'error-authority-key-file-read-remedy': "give the key's path to the command that signs, which reads the key itself; never open the file",
    'error-authority-key-file-read-unblocker': 'No agent reads this file; tell the operator what your task needs from it, and they do that step themselves.',
    'error-authority-key-file-read-hook-remedy': 'Leave the file unopened, and carry on with work that does not need it.',
    'error-authority-key-file-read-explain': "a key's contents never enter an agent's conversation, and no agent reads the operator's or another seat's key",
    'error-authority-operator-endpoint-cause': "only the operator answers the kit's questions and records prompts",
    'error-authority-operator-endpoint-remedy': 'ask the operator; they answer from their own page or terminal',
    'error-authority-operator-endpoint-unblocker': 'The operator answers pending decisions themselves, on the decision page; tell them a decision is waiting there.',
    'error-authority-operator-endpoint-hook-remedy': 'Stop and leave the decision to the operator; do not try to answer it another way.',
    'error-authority-operator-endpoint-explain': 'an agent cannot answer for the operator',
    'error-authority-operator-only-cause': "this command is the operator's alone",
    'error-authority-operator-only-remedy': 'ask the operator to run it from their own terminal',
    'error-authority-operator-only-unblocker': 'The operator runs this command themselves, in their own terminal; tell them which command you need run and why.',
    'error-authority-operator-only-explain': 'stopping, starting, updating or installing the engine, registering or unregistering a checkout, unseating a session, claiming a seat from a session that is already one, and opening the next team decide what every agent may do',
    'error-authority-checkout-unregistered-cause': 'this checkout is not registered with the engine',
    'error-authority-checkout-unregistered-remedy': 'register the checkout, or remove its hooks',
    'error-authority-checkout-unregistered-explain': 'only the operator registers a checkout, with adt checkout register --project NAME --repository NAME from their own terminal, or removes its hooks with adt checkout unregister',
    'authority-unavailable-no-service-reason': 'the engine is not running, so this act could not be checked',
    'authority-unavailable-no-service-remedy': 'start the engine, then try again',
    'authority-unavailable-connect-refused-reason': 'the engine refused the connection, so this act could not be checked',
    'authority-unavailable-connect-refused-remedy': 'run adt engine status, then try again',
    'authority-unavailable-deadline-reason': 'the engine did not answer in time, so this act could not be checked',
    'authority-unavailable-deadline-remedy': 'try again; if it repeats, run adt engine status',
    'authority-unavailable-fault-reason': 'the check failed inside the engine',
    'authority-unavailable-fault-remedy': 'run adt engine status and tell the operator the fault it shows',
    'authority-unavailable-seat-found-unavailable-reason': 'this session is a seat, and its check could not finish',
    'authority-unavailable-seat-found-unavailable-remedy': "try again; a seat's act is never passed unchecked",
    'authority-unavailable-unanswerable-reason': 'the kit could not tell whose session this is, so this act could not be checked',
    'authority-unavailable-unanswerable-remedy': 'start the session again from its host, or sign it in with adt connect; the operator can run the act from their own terminal',
    'authority-not-current-ended-reason': "this session's sign-in has ended: a newer sign-in took its seat, or the operator unseated it",
    'authority-not-current-ended-remedy': "sign this session in as its seat, or commit from the seat's current session",
    'authority-not-current-not-occupant-reason': "the seat's occupant has changed since this session signed in",
    'authority-not-current-not-occupant-remedy': "sign this session in as its seat, or commit from the seat's current session",
    'authority-not-current-stood-down-reason': "this session's seat has been stood down",
    'authority-not-current-stood-down-remedy': "sign this session in as its seat, or commit from the seat's current session",
    'authority-not-current-team-closed-reason': "this session's team is closed",
    'authority-not-current-team-closed-remedy': "sign this session in as its seat, or commit from the seat's current session",
    'authority-not-current-record-other-seat-reason': "this session's sign-in record names another seat than the one it signed in as",
    'authority-not-current-record-other-seat-remedy': "sign this session in as its seat, or commit from the seat's current session",
    'authority-not-current-record-without-row-reason': "this session's sign-in record was written, but its sign-in never completed",
    'authority-not-current-record-without-row-remedy': "sign this session in as its seat, or commit from the seat's current session",
    'authority-not-current-project-unreadable-reason': "this session's current sign-in may be in project {project}, which could not be read",
    'authority-not-current-project-unreadable-remedy': 'commit again once project {project} can be read; if it is faulted, ask the operator to rejoin it',

    'error-authority-cross-project-denied-cause': 'the operator did not allow this relay to reach the other project',
    'error-authority-cross-project-denied-remedy': 'ask the operator, or send it to a seat of your own project',
    'error-authority-cross-project-denied-explain': 'a relay to another project waits until the operator answers it, and a deny ends that relay only',
    'error-authority-restore-held-cause': "a restore holds this project, so no planner's go-ahead is issued",
    'error-authority-restore-held-remedy': 'ask the operator to end the restore hold at their terminal, then ask your planner for a new go-ahead',
    'error-authority-restore-held-explain': 'a restore cancels every go-ahead and approval, and only the operator ends its hold',
    'error-authority-no-bundle-cause': "this relay's chain has no bundle, so no approval or go-ahead is recorded on it",
    'error-authority-no-bundle-remedy': 'ask your planner to file the plan again with NEEDS review and a new BUNDLE beside its PARENT, then review or act on that plan',
    'error-authority-no-bundle-explain': 'a reply to imported history stays outside every bundle until a plan opens one',

    'error-authority-slip-missing-cause': 'this seat has no implement slip for the requested effect',
    'error-authority-slip-missing-remedy': 'ask the pair Planner for an IMPL naming this implementer and its approved lineage',
    'error-authority-slip-missing-explain': 'a complete lineage alone does not record a slip; the act answer names the missing issuance condition',
    'error-authority-slip-invalid-cause': 'the recorded slip is unusable for this seat, repository, branch or state',
    'error-authority-slip-invalid-remedy': 'ask the named decider to issue a live slip for the current commit context',
    'error-authority-slip-invalid-explain': 'a recorded slip grants only its own seat, repository and bound bundle',
    'error-authority-lineage-incomplete-cause': 'the IMPL lineage lacks a permitted issuer or an unobjected approved plan or design lock',
    'error-authority-lineage-incomplete-remedy': 'ask the pair Planner to repair the named lineage and issue a fresh go',
    'error-authority-lineage-incomplete-explain': 'the permission query reads the admitted lineage and its locked bytes',
    'error-authority-not-issuer-cause': 'this principal may not issue or revoke the requested slip',
    'error-authority-not-issuer-remedy': 'ask the operator, an open project orchestrator, or the permitted issuer of an open team to act',
    'error-authority-not-issuer-explain': 'issuing needs a permitted issuer; revoking needs the operator or an open issuing authority',
    'error-authority-plan-changed-cause': 'the working plan differs from its bound approved bytes or cannot be read',
    'error-authority-plan-changed-remedy': 're-request review of the current plan, then ask the pair Planner for a fresh go',
    'error-authority-plan-changed-explain': 'a later plain approve does not replace a decided plan lock',
    'error-authority-design-changed-cause': 'the working design differs from its bound approved bytes or cannot be read',
    'error-authority-design-changed-remedy': 're-request design review of the current copy, then ask the pair Planner for a fresh go',
    'error-authority-design-changed-explain': 'a plan approval cannot substitute for the qualifying design decision',
    'error-authority-verification-pending-cause': 'a bound approval claim has not been independently verified or waived',
    'error-authority-verification-pending-remedy': "ask the recorded reviewer to verify; with no reviewer, the operator can waive a design or plan claim's verification from the queue",
    'error-authority-verification-pending-explain': 'admitting an approval records its claim even when no reviewer can receive a request',
    'error-authority-verification-objected-cause': 'the recorded reviewer answered the verification other than approve',
    'error-authority-verification-objected-remedy': 'ask the pair Planner to resolve the objection, or the operator when a human decision is required',
    'error-authority-verification-objected-explain': 'an unresolved human-decision-required verdict is unblocked by the operator',
    'error-authority-check-unavailable-cause': 'the permission query could not evaluate this effect',
    'error-authority-check-unavailable-remedy': 'report the permission-check fault to the operator before acting',
    'error-authority-check-unavailable-explain': 'an unavailable check grants no permission and must be investigated',
}
strings.register_inventory(_AUTHORITY_TEXT, {
    ('error-authority-store-reverted-cause', 'project'): strings._is_show_text,
    ('error-authority-reservation-unresolved-cause', 'project'): strings._is_show_text,
    **{('authority-not-current-project-unreadable-' + part, 'project'): strings._is_show_text
       for part in ('reason', 'remedy')},
})

ERRORS = {
    'E-AUTHORITY-STORE-REVERTED': _spec('authority-store-reverted', 'command'),
    'E-AUTHORITY-RESERVATION-UNRESOLVED': _spec('authority-reservation-unresolved', 'command'),
    'E-AUTHORITY-PROJECT-STOPPED': _spec('authority-project-stopped', "command"),
    'E-AUTHORITY-CROSS-PROJECT-COMMIT': _spec('authority-cross-project-commit', "command"),
    'E-AUTHORITY-SESSION-NOT-CURRENT': _spec('authority-session-not-current', "command"),
    'E-AUTHORITY-PROTECTED-REF-PUSH': _spec('authority-protected-ref-push', "command"),
    'E-AUTHORITY-API-MERGE-REFUSED': _spec('authority-api-merge-refused', "command"),
    'E-AUTHORITY-MERGE-TARGET-UNMEASURED': _spec('authority-merge-target-unmeasured', 'command'),
    'E-AUTHORITY-RELEASE-NEEDS-OPERATOR': _spec('authority-release-needs-operator', 'command'),
    'E-AUTHORITY-HEAD-MOVED': _spec('authority-head-moved', 'command'),
    'E-AUTHORITY-TARGET-MOVED': _spec('authority-target-moved', 'command'),
    'E-AUTHORITY-OPERATOR-PENDING': _spec('authority-operator-pending', 'command'),
    'E-AUTHORITY-FINDINGS-OPEN': _spec('authority-findings-open', 'command'),
    'E-AUTHORITY-MERGE-HEAD-UNPINNED': _spec('authority-merge-head-unpinned', "command"),
    'E-AUTHORITY-MERGE-FLAG-REFUSED': _spec('authority-merge-flag-refused', "command"),
    'E-AUTHORITY-HOOK-BYPASS': _spec('authority-hook-bypass', "command"),
    'E-AUTHORITY-HOOK-DISABLE': _spec('authority-hook-disable', "command"),
    'E-AUTHORITY-KEY-FILE-READ': _spec('authority-key-file-read', "command"),
    'E-AUTHORITY-OPERATOR-ENDPOINT': _spec('authority-operator-endpoint', "command"),
    'E-AUTHORITY-OPERATOR-ONLY': _spec('authority-operator-only', "command"),
    'E-AUTHORITY-CHECKOUT-UNREGISTERED': _spec('authority-checkout-unregistered', "command"),

    "E-SETTING-OPERATOR-ONLY": _spec("setting-operator-only", "policy"),
    "E-DELIVERY-INTERVAL-MARGIN": _spec("delivery-interval-margin", "policy"),
    "E-SETTING-UNKNOWN": _spec("setting-unknown", "command"),
    "E-SETTING-VALUE": _spec("setting-value", "command"),
    "E-AUTHORITY-SLIP-MISSING": _spec("authority-slip-missing", "command"),
    "E-AUTHORITY-SLIP-INVALID": _spec("authority-slip-invalid", "command"),
    "E-AUTHORITY-LINEAGE-INCOMPLETE": _spec("authority-lineage-incomplete", "command"),
    "E-AUTHORITY-NOT-ISSUER": _spec("authority-not-issuer", "command"),
    "E-AUTHORITY-PLAN-CHANGED": _spec("authority-plan-changed", "command"),
    "E-AUTHORITY-DESIGN-CHANGED": _spec("authority-design-changed", "command"),
    "E-AUTHORITY-VERIFICATION-PENDING": _spec("authority-verification-pending", "command"),
    "E-AUTHORITY-VERIFICATION-OBJECTED": _spec("authority-verification-objected", "command"),
    "E-AUTHORITY-CHECK-UNAVAILABLE": _spec("authority-check-unavailable", "command"),
    "E-AUTHORITY-RESTORE-HELD": _spec("authority-restore-held", "command"),
    "E-AUTHORITY-NO-BUNDLE": _spec("authority-no-bundle", "command"),
    "E-AUTHORITY-CROSS-PROJECT-DENIED": _spec("authority-cross-project-denied", "command"),

    "E-SNAPSHOT-STALE": _spec("snapshot-stale", "integrity"),
    "E-SNAPSHOT-NOT-TO": _spec("snapshot-not-to", "integrity"),
    "E-SNAPSHOT-NO-REF": _spec("snapshot-no-ref", "integrity"),
    "E-SNAPSHOT-NO-BYTES": _spec("snapshot-no-bytes", "command"),
    "E-SNAPSHOT-NOT-TEXT": _spec("snapshot-not-text", "command"),
    "E-OUTPUT-EXISTS": _spec("output-exists", "command"),
    "E-OUTPUT-OWNERSHIP": _spec("output-ownership", "command"),
    "E-ADMISSION-HOOK": _spec("admission-hook", "integrity"),
    "E-STAMP-NOT-REQUEST": _spec("stamp-not-request", "command"),
    "E-STAMP-NO-SNAPSHOT": _spec("stamp-no-snapshot", "command"),
    "E-STAMP-NOTE": _spec("stamp-note", "command"),
    "E-STAMP-REPEATED": _spec("stamp-repeated", "policy"),
    "E-STAMP-HOOK": _spec("stamp-hook", "integrity"),
    "E-STAMP-KEY-REUSED": _spec("stamp-key-reused", "client"),
    "E-STAMP-COMMIT": _spec("stamp-commit", "integrity"),
    "E-STAMP-UNKNOWN": _spec("stamp-unknown", "integrity"),
    "E-ADMISSION-COMMIT": _spec("admission-commit", "integrity"),
    "E-ADMISSION-UNKNOWN": _spec("admission-unknown", "integrity"),
    "E-STORE-BUSY": _spec("store-busy", "integrity"),
    "E-SUBMISSION-KEY-REUSED": _spec("submission-key-reused", "integrity"),
    "E-SYSTEM-REVIEW-REFUSED": _spec("system-review-refused", "command"),
    "E-SENDER-NOT-CURRENT": _spec("sender-not-current", "policy"),
    "E-DRAFT-SHAPE": _spec("draft-shape", "integrity"),
    "no-top-seat": _spec("no-top-seat", "command"),
    "E-KEY-MISMATCH": _spec("key-mismatch", "policy"),
    "E-ID-COLLISION": _spec("id-collision", "policy"),
    "E-SUPERSEDED": _spec("superseded", "policy"),
    "E-PATH-ESCAPE": _spec("path-escape", "policy"),
    "E-HEADER": _spec("header", "integrity"),
    "E-ENVELOPE": _spec("envelope", "integrity"),
    "E-REPLAY-MISMATCH": _spec("replay", "integrity"),
    "E-STORAGE": _spec("storage", "integrity"),
    "E-DAEMON-DOWN": _spec("daemon-down", "client"),
    "E-REQUEST-NOT-SENT": _spec("request-not-sent", "client"),
    "E-REQUEST-UNANSWERED": _spec("request-unanswered", "client"),
    "E-NO-ROOT": _spec("no-root", "client"),
    "seat-occupied": _spec("seat-occupied", "registration"),
    "commission-conflict": _spec("commission-conflict", "command"),
    "commission-late": _spec("commission-late", "command"),
    "run-id-mismatch": _spec("run-id-mismatch", "command"),
    "run-id-uninitialized": _spec("run-id-uninitialized", "command"),
    "run-id-invalid": _spec("run-id-invalid", "command"),
    "E-FRAMING": _spec("framing", "wire"),
    "E-WIRE-VERSION": _spec("wire-version", "wire"),
    "E-WIRE-OP": _spec("wire-op", "wire"),
    "E-WIRE-ARGS": _spec("wire-args", "wire"),
    "E-DAEMON-STOPPING": _spec("daemon-stopping", "wire"),
    "E-CONTEXT-BUDGET": _spec("context-budget", "wire"),
    "E-VERSION-MISMATCH": _spec("version-mismatch", "policy"),
    "E-HEADER-GRAMMAR": _spec("header-grammar", "integrity"),
    "E-HEADER-UNKNOWN-KEY": _spec("header-unknown-key", "integrity"),
    "E-HEADER-DUPLICATE": _spec("header-duplicate", "integrity"),
    "E-HEADER-EMPTY": _spec("header-empty", "integrity"),
    "E-HEADER-CONTROL": _spec("header-control", "integrity"),
    "E-HEADER-TITLE-LINE": _spec("header-title-line", "integrity"),
    "E-HEADER-CRLF": _spec("header-crlf", "integrity"),
    "E-HEADER-BOM": _spec("header-bom", "integrity"),
    "E-HEADER-SIZE": _spec("header-size", "integrity"),
    "E-BODY-SIZE": _spec("body-size", "integrity"),
    "E-FIELD-ENUM": _spec("field-enum", "integrity"),
    "E-FIELD-REQUIRED": _spec("field-required", "integrity"),
    "E-FIELD-FORBIDDEN": _spec("field-forbidden", "integrity"),
    "E-FIELD-LENGTH": _spec("field-length", "integrity"),
    "E-ADDRESS": _spec("address", "integrity"),
    "E-FINDING-NO-CHECK": _spec("finding-no-check", "integrity"),
    "E-FIELD-SHAPE": _spec("field-shape", "integrity"),
    "E-DRAFT-UTF8": _spec("draft-utf8", "integrity"),
    "E-QUESTION-ADDRESS": _spec("question-address", "integrity"),
    "E-SQL-VERSION": _spec("sql-version", "client"),
    "E-SCHEMA-MISMATCH": _spec("schema-mismatch", "integrity"),
    "E-PARENT-UNKNOWN": _spec("parent-unknown", "integrity"),
    "E-BUNDLE-PARENT-HAS-BUNDLE": _spec("bundle-parent-has-bundle", "integrity"),
    "E-BUNDLE-PARENT-NOT-IMPORTED": _spec("bundle-parent-not-imported", "integrity"),
    "E-BUNDLE-LIVENESS-RESERVED": _spec("bundle-liveness-reserved", "integrity"),
    "E-BUNDLE-NAME-TAKEN": _spec("bundle-name-taken", "integrity"),
    "E-REPO-UNKNOWN": _spec("repo-unknown", "integrity"),
    "E-PARENT-NOT-MEMBER": _spec("parent-not-member", "integrity"),
    "E-PARENT-WRONG-KIND": _spec("parent-wrong-kind", "integrity"),
    "E-PARENT-NOT-GRANT": _spec("parent-not-grant", "integrity"),
    "E-ANSWERS-UNKNOWN": _spec("answers-unknown", "integrity"),
    "E-ANSWERS-NOT-ADDRESSED": _spec("answers-not-addressed", "integrity"),
    "E-ANSWERS-UNOPENED": _spec("answers-unopened", "integrity"),
    "E-ANSWERS-REPEATED": _spec("answers-repeated", "integrity"),
    "E-FINDING-UNKNOWN": _spec("finding-unknown", "integrity"),
    "E-RESOLVE-NOT-RAISER": _spec("resolve-not-raiser", "integrity"),
    "E-RESOLVE-STATE": _spec("resolve-state", "integrity"),
    "E-REF-SPELLING": _spec("ref-spelling", "integrity"),
    "E-REF-UNRESOLVED": _spec("ref-unresolved", "integrity"),
    "E-REF-AMBIGUOUS": _spec("ref-ambiguous", "integrity"),
    "E-REF-RANGE": _spec("ref-range", "integrity"),
    "E-REF-TIMEOUT": _spec("ref-timeout", "command"),
    "E-REF-GIT-ENVIRONMENT": _spec("ref-git-environment", "client"),
    "E-FILE-MISSING": _spec("file-missing", "client"),
    "E-ROOT-NOT-FOUND": _spec("root-not-found", "client"),
    "E-CARRIER-INVALID": _spec("carrier-invalid", "command"),
    "E-CARRIER-FIELD": _spec("carrier-field", "command"),
}

ERROR_VARIANTS = {
    ("E-REF-UNRESOLVED", "relay"): ErrorSpec(
        "error-ref-unresolved-cause", "error-ref-unresolved-relay-remedy",
        "error-ref-unresolved-explain", "integrity"),
    ("E-REF-UNRESOLVED", "foreign"): ErrorSpec(
        "error-ref-unresolved-foreign-cause", "error-ref-unresolved-foreign-remedy",
        "error-ref-unresolved-foreign-explain", "integrity"),
    ("E-PARENT-UNKNOWN", "foreign"): ErrorSpec(
        "error-parent-unknown-foreign-cause", "error-parent-unknown-foreign-remedy",
        "error-parent-unknown-foreign-explain", "integrity"),
    ("E-ANSWERS-UNKNOWN", "foreign"): ErrorSpec(
        "error-answers-unknown-foreign-cause", "error-answers-unknown-foreign-remedy",
        "error-answers-unknown-foreign-explain", "integrity"),
    ("E-STAMP-HOOK", "ended-transaction"): ErrorSpec(
        "error-stamp-hook-ended-transaction-cause", "error-stamp-hook-remedy",
        "error-stamp-hook-explain", "integrity"),
    ("E-STAMP-UNKNOWN", "commit-unconfirmed"): ErrorSpec(
        "error-stamp-unknown-commit-unconfirmed-cause", "error-stamp-unknown-remedy",
        "error-stamp-unknown-explain", "integrity"),
    ("E-SNAPSHOT-NOT-TO", "stamp"): ErrorSpec(
        "error-snapshot-not-to-stamp-cause", "error-snapshot-not-to-remedy",
        "error-snapshot-not-to-explain", "integrity"),
    ("E-SNAPSHOT-STALE", "stamp"): ErrorSpec(
        "error-snapshot-stale-stamp-cause", "error-snapshot-stale-remedy",
        "error-snapshot-stale-explain", "integrity"),
    ("E-ADMISSION-UNKNOWN", "commit-unconfirmed"): ErrorSpec(
        "error-admission-unknown-commit-unconfirmed-cause", "error-admission-unknown-remedy",
        "error-admission-unknown-explain", "integrity"),
    ("E-ADMISSION-HOOK", "ended-transaction"): ErrorSpec(
        "error-admission-hook-ended-transaction-cause", "error-admission-hook-remedy",
        "error-admission-hook-explain", "integrity"),
    ("E-NO-ROOT", "unstarted"): _spec("no-root-unstarted", "client"),
    ("E-PATH-ESCAPE", "relay-not-found"): _spec("relay-not-found", "policy"),
    ("E-DRAFT-SHAPE", "separator"): _spec("draft-shape-separator", "integrity"),
    ("E-DRAFT-SHAPE", "late-control"): _spec("draft-shape-late-control", "integrity"),
    ("E-DRAFT-SHAPE", "late-control-in-block"): _spec("draft-shape-late-control-in-block", "integrity"),
    ("E-DRAFT-SHAPE", "late-verdict"): _spec("draft-shape-late-verdict", "integrity"),
    ("E-DRAFT-SHAPE", "late-verdict-in-block"): _spec("draft-shape-late-verdict-in-block", "integrity"),
    ("E-DRAFT-SHAPE", "boot-field"): _spec("draft-shape-boot-field", "integrity"),

    ("E-ENVELOPE", "edge-resolution"):
        _spec("envelope-edge", "integrity"),
    ("E-PATH-ESCAPE", "not-found"):
        _spec("not-found", "policy"),
    ("E-DRAFT-UTF8", "header"): ErrorSpec(
        "error-draft-utf8-header-cause", "error-draft-utf8-remedy",
        "error-draft-utf8-explain", "integrity"),
    ("E-HEADER-SIZE", "unterminated"): ErrorSpec(
        "error-header-size-unterminated-cause", "error-header-size-unterminated-remedy",
        "error-header-size-explain", "integrity"),
    ("E-HEADER-TITLE-LINE", "late"): ErrorSpec(
        "error-header-title-line-late-cause", "error-header-title-line-late-remedy",
        "error-header-title-line-explain", "integrity"),
    ("E-FINDING-NO-CHECK", "advisory"): ErrorSpec(
        "error-finding-no-check-advisory-cause", "error-finding-no-check-advisory-remedy",
        "error-finding-no-check-explain", "integrity"),
    ("E-FINDING-NO-CHECK", "relay"): ErrorSpec(
        "error-finding-no-check-relay-cause", "error-finding-no-check-remedy",
        "error-finding-no-check-explain", "integrity"),
    ("E-FINDING-NO-CHECK", "foreign"): ErrorSpec(
        "error-finding-no-check-foreign-cause", "error-finding-no-check-foreign-remedy",
        "error-finding-no-check-explain", "integrity"),
    ("E-FIELD-FORBIDDEN", "bundle"): ErrorSpec(
        "error-field-forbidden-cause", "error-field-forbidden-bundle-remedy",
        "error-field-forbidden-explain", "integrity"),
    ("E-ADDRESS", "alias"): ErrorSpec(
        "error-address-cause", "error-address-alias-remedy",
        "error-address-explain", "integrity"),
    ("E-CARRIER-INVALID", "field"): ErrorSpec(
        "error-carrier-invalid-field-cause", "error-carrier-invalid-remedy",
        "error-carrier-invalid-explain", "command"),
    ("E-CARRIER-INVALID", "target"): ErrorSpec(
        "error-carrier-invalid-target-cause", "error-carrier-invalid-target-remedy",
        "error-carrier-invalid-explain", "command"),
}

POLICY_CODES = {code for code, spec in ERRORS.items() if spec.cls == "policy"}


def _render_for(key, params):
    fields = strings._placeholders(strings.INVENTORY[key])
    return strings.render(key, **{field: params[field] for field in fields})


def _rejected(value):
    try:
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                         sort_keys=True).encode("utf-8")
    except (TypeError, ValueError):
        raw = type(value).__name__.encode("ascii", "replace")
    return strings.rejected_value(hashlib.sha256(raw).hexdigest()[:12],
                                  len(raw))


def _rejected_identity(value):
    if isinstance(value, str):
        raw = value.encode("utf-8", "surrogatepass")
        return strings.rejected_value(hashlib.sha256(raw).hexdigest()[:12],
                                      len(raw))
    if isinstance(value, bytes):
        return strings.rejected_value(hashlib.sha256(value).hexdigest()[:12],
                                      len(value))
    return _rejected(value)


def _identity_value(value, validator):
    if validator(value):
        return value
    return _rejected_identity(value)


def _kit_tuple(value):
    if not strings.valid_kit(value):
        return None
    core, separator, prerelease = value.partition("-")
    identifiers = tuple(
        (0, int(identifier)) if identifier.isdecimal() else (1, identifier)
        for identifier in prerelease.split(".")
    ) if separator else ()
    # The release sorts after any prerelease of the same core.
    return tuple(int(component) for component in core.split(".")), not separator, identifiers


def _version_mismatch_remedy(params):
    client_kit = _kit_tuple(params["client_kit"])
    daemon_kit = _kit_tuple(params["daemon_kit"])
    if client_kit is None or daemon_kit is None:
        stale = "both"
    elif client_kit < daemon_kit:
        stale = "client"
    elif daemon_kit < client_kit:
        stale = "daemon"
    else:
        stale = "both"
    return _VersionMismatchRemedy(stale, params["client_install"],
                                   params["daemon_install"])


class EngineError(Exception):
    def __init__(self, code, cause_key, remedy_key, cls, **params):
        if code not in ERRORS:
            raise KeyError(code)
        registered = [ERRORS[code]] + [
            spec for (variant_code, _), spec in ERROR_VARIANTS.items()
            if variant_code == code
        ]
        if (cause_key, remedy_key, cls) not in {
                (spec.cause_key, spec.remedy_key, spec.cls)
                for spec in registered}:
            raise KeyError("error specification is not registered")
        self.code = code
        self.cause_key = cause_key
        self.remedy_key = remedy_key
        self.cls = cls
        self.params = dict(params)
        self._reservation = None
        self._reservation_note_key = "error-admission-reservation-undone"
        self.cause = _render_for(cause_key, self.params)
        self.remedy = _render_for(remedy_key, self.params)
        super().__init__(code)

    @property
    def reservation(self):
        return self._reservation

    @reservation.setter
    def reservation(self, value):
        if value not in (None, "undone-with-notice"):
            raise ValueError("invalid reservation detail")
        self._reservation = value

    def as_dict(self):
        value = {"code": self.code, "cause": self.cause,
                 "remedy": self.remedy, "cls": self.cls}
        if self.reservation is not None:
            value["reservation"] = self.reservation
            value["reservation_note"] = _render_for(self._reservation_note_key, self.params)
        return value


def error_for(code, *, variant=None, **params):
    if code not in ERRORS:
        raise KeyError(code)
    if variant is None:
        spec = ERRORS[code]
    else:
        try:
            spec = ERROR_VARIANTS[(code, variant)]
        except KeyError as exc:
            raise KeyError("error variant is not registered") from exc
    if (code, variant) == ("E-PATH-ESCAPE", "not-found"):
        rel = params.get("rel")
        if not _is_not_found_rel(rel):
            params["rel"] = _rejected(rel)
    if code in ("E-NO-ROOT", "E-ROOT-NOT-FOUND"):
        if not strings._is_show_absolute(params.get("directory")):
            params["directory"] = _rejected(params.get("directory"))
    if code == "E-FILE-MISSING":
        if not strings._is_show_absolute(params.get("path")):
            params["path"] = _rejected(params.get("path"))
    if (code, variant) == ("E-PATH-ESCAPE", "relay-not-found"):
        for field, validator in (("root", strings._is_show_absolute),
                                 ("target", strings._is_show_text)):
            if not validator(params.get(field)):
                params[field] = _rejected(params.get(field))
    if code == "E-VERSION-MISMATCH":
        for field, validator in (
                ("client_install", strings.valid_install),
                ("client_kit", strings.valid_kit),
                ("client_fp", strings.valid_fp),
                ("daemon_install", strings.valid_install),
                ("daemon_kit", strings.valid_kit),
                ("daemon_fp", strings.valid_fp)):
            params[field] = _identity_value(params.get(field), validator)
        params["remedy"] = _version_mismatch_remedy(params)
    if code in {"E-AUTHORITY-STORE-REVERTED", "E-AUTHORITY-RESERVATION-UNRESOLVED"}:
        project = params.get("project", "(current)")
        params["project"] = project if strings._is_show_text(project) else "(current)"
    if code in {"E-ADMISSION-COMMIT", "E-ADMISSION-UNKNOWN"}:
        hook = params.get("hook")
        if not _is_hook_name(hook) and not isinstance(hook, strings.RejectedValue):
            params["hook"] = _rejected(hook)
    return EngineError(code, spec.cause_key, spec.remedy_key, spec.cls,
                       **params)


_HOOK_REMEDIES = {
    "authority.operator-endpoint": "error-authority-operator-endpoint-hook-remedy",
    "authority.operator-only": "error-authority-operator-only-remedy",
    "authority.hook-disable": "error-authority-hook-disable-hook-remedy",
    "authority.key-file-read": "error-authority-key-file-read-hook-remedy",
}


def hook_words(code: str) -> tuple[str, str, str]:
    """Return the catalogue words for a refusal composed by the hook."""
    remedy = _HOOK_REMEDIES[code]
    stem = "error-authority-" + code.removeprefix("authority.")
    return strings.render(stem + "-cause"), strings.render(remedy), strings.render(stem + "-unblocker")


def authority_remedy(code: str) -> str:
    """Render the Authority remedy keyed by a catalogue code."""
    if not code.startswith("authority."):
        raise KeyError(code)
    key = "error-authority-" + code.removeprefix("authority.") + "-remedy"
    if key not in strings.INVENTORY:
        raise KeyError(code)
    return strings.render(key)


def explain_for(code):
    if code not in ERRORS:
        raise KeyError(code)
    spec = ERRORS[code]
    if code == "E-VERSION-MISMATCH":
        return (strings.render(spec.explain_key),
                strings.render("error-version-mismatch-explain-remedy"))
    return (strings.render(spec.explain_key),
            strings.render(spec.remedy_key))


def api_error_catalog() -> api_definitions.ClosedErrorDefinitions:
    """Export the sole closed discovery error catalog, separate from legacy errors."""
    from relay_engine.operator_queue import kinds

    d = api_definitions
    # Reuse the neutral producer's nodes rather than author a second window, digest or opaque ID type.
    types = [t for t in d.discovery_definitions().types
             if t.name in {"ProtocolVersion", "ProtocolWindow", "Digest", "OpaqueId"}]
    types.append(d.TypeDef("ApiPinField", d.LiteralSet(("build_id", "schema_digest"))))
    types.append(d.TypeDef("ApiEngineCode", d.String(r"E-[A-Z0-9-]{1,63}", 3, 65)))
    types.extend((
        d.TypeDef("QueueInteger", d.String(kinds.INTEGER_PATTERN, 1, 15)),
        d.TypeDef("QueueState", d.LiteralSet(tuple(sorted(kinds.STATES)))),
    ))
    rows = (
        ("E_API_ADMISSION", "admission", "ApiAdmissionCause", (
            ("client", "correct_draft"),
            ("policy", "change_request"),
            ("registration", "check_registration"),
            ("command", "check_command"),
            ("wire", "correct_draft"),
            ("integrity", "report_nonsecret_failure"),
        )),
        ("E_API_PROTOCOL", "wire", "ApiProtocolCause", (
            ("malformed_frame", "resend_valid_request"),
            ("malformed_json", "resend_valid_request"),
            ("invalid_envelope", "resend_valid_request"),
            ("invalid_args", "resend_valid_request"),
            ("unknown_operation", "refresh_schema"),
        )),
        ("E_API_STATE", "wire", "ApiStateCause", (
            ("handshake_required", "reconnect_explicitly"),
            ("already_connected", "reconnect_explicitly"),
            ("non_increasing_request_id", "reconnect_explicitly"),
        )),
        ("E_API_INCOMPATIBLE", "version", "ApiIncompatibleCause", (
            ("protocol_window", "update_client"),
            ("pin_mismatch", "select_matching_candidate"),
        )),
        ("E_API_UNAVAILABLE", "unavailable", "ApiUnavailableCause", (
            ("runtime_not_ready", "restore_expected_runtime"),
            ("project_unreadable", "restore_expected_runtime"),
            ("schema_unavailable", "restore_expected_runtime"),
            ("held_identity_unavailable", "inspect_held_store"),
            ("authority_unavailable", "retry_same_submission"),
            ("admission_not_stored", "retry_same_submission"),
            ("receiver_unavailable", "ask_top_seat"),
            ("admission_unknown", "retry_same_submission"),
            ("allows_too_large", "use_the_page"),
            ("revoke_unavailable", "retry_same_revoke"),
            ("seal_unusable", "check_seal_then_retry"),
        )),
        ("E_API_NOT_FOUND", "lookup", "ApiLookupCause", (
            ("relay_unknown", "check_relay_id"),
            ("project_unknown", "check_seat_address"),
            ("seat_unknown", "check_seat_address"),
        )),
        ("E_API_INTERNAL", "internal", "ApiInternalCause", (
            ("handler_fault", "report_nonsecret_failure"),
        )),
        ("E_API_AUTH", "auth", "ApiAuthCause", (
            ("key_rejected", "check_key_file"),
            ("key_replaced", "obtain_current_key"),
            ("seat_stood_down", "ask_top_seat"),
            ("session_not_current", "sign_in_again"),
            ("not_signed_in", "sign_in_first"),
            ("already_bound", "open_new_connection"),
            ("not_operator", "use_operator_surface"),
            ("not_top_seat", "ask_top_seat"),
            ("not_asking_seat", "withdraw_own_item"),
            ("session_replaced", "sign_in_again"),
            ("team_closed", "ask_top_seat"),
        )),
        ("E_API_CONFLICT", "conflict", "ApiConflictCause", (
            ("operation_key_reused", "use_new_operation_key"),
            ("session_open_on_other_seat", "end_other_session_first"),
            ("submission_key_reused", "use_new_submission_key"),
            ("settings_revision_stale", "reload_settings"),
            ("claim_held", "reread_deliverable"),
            ("claim_not_held", "reread_deliverable"),
            ("not_a_recipient", "resend_valid_request"),
            ("seat_occupied", "check_seat_address"),
            ("seat_vacant", "check_seat_address"),
            ("seat_in_use", "check_seat_address"),
            ("seat_claimed", "check_seat_address"),
            ("team_exists", "check_seat_address"),
            ("boot_relay_invalid", "check_relay_id"),
            ("boot_file_mismatch", "obtain_current_key"),
            ("key_file_invalid", "check_key_file"),
            ("key_material_lost", "obtain_current_key"),
            ("key_superseded", "obtain_current_key"),
            ("top_role_mismatch", "check_seat_address"),
            ("project_held", "use_operator_surface"),
        )),
        ("E_QUEUE_STATE", "conflict", "ApiQueueStateCause", (
            ("revision_mismatch", "refresh_item"),
            ("item_not_pending", "refresh_item"),
            ("answer_unroutable", "refresh_item"),
            ("item_not_found", "refresh_list"),
            ("project_not_active", "check_subject"),
        )),
        ("E_TERMINAL_CHALLENGE", "conflict", "ApiTerminalChallengeCause", (
            ("challenge_unknown", "request_new_challenge"),
            ("challenge_used", "request_new_challenge"),
            ("challenge_expired", "request_new_challenge"),
        )),
        ("E_TERMINAL_LIMIT", "unavailable", "ApiTerminalLimitCause", (
            ("challenge_limit", "retry_after_challenge_expiry"),
        )),
        ("E_TERMINAL_CHECK", "auth", "ApiTerminalCheckCause", (
            ("bad_signature", "confirm_again"),
            ("key_unsafe", "reinstall_operator_check"),
        )),
        ("E_TERMINAL_INVALID", "wire", "ApiTerminalInvalidCause", (
            ("args_not_canonical", "send_canonical_args"),
            ("purpose_unhandled", "update_kit"),
        )),
        ("E_QUEUE_INVALID", "wire", "ApiQueueInvalidCause", (
            ("kind_not_raisable", "use_permitted_kind"),
            ("surface_not_allowed", "answer_on_permitted_surface"),
            ("choice_not_allowed", "refresh_item"),
            ("subject_unresolved", "check_subject"),
            ("text_too_long", "shorten_text"),
            ("not_a_notice", "refresh_item"),
            ("stale_continuation", "restart_query"),
        )),
    )
    variants = []
    for code, api_class, cause_name, branches in rows:
        arms = []
        branch_defs = []
        for kind, remedy in sorted(branches):
            suffix = "".join(part.title() for part in kind.split("_"))
            kind_name = "ApiKind" + suffix
            leaf_name = "ApiCause" + suffix
            types.append(d.TypeDef(kind_name, d.LiteralSet((kind,))))
            members = [d.FieldDef("kind", d.TypeRef(kind_name))]
            if api_class == "admission":
                members.append(d.FieldDef("engine_code", d.TypeRef("ApiEngineCode")))
            elif kind == "protocol_window":
                members.extend((d.FieldDef("requested", d.TypeRef("ProtocolWindow")),
                                d.FieldDef("supported", d.TypeRef("ProtocolWindow"))))
            elif kind == "pin_mismatch":
                members.extend((d.FieldDef("field", d.TypeRef("ApiPinField")),
                                d.FieldDef("required", d.TypeRef("Digest")),
                                d.FieldDef("actual", d.TypeRef("Digest"))))
            elif kind == "held_identity_unavailable":
                members.extend((d.FieldDef("runtime_instance_id", d.TypeRef("OpaqueId")),
                                d.FieldDef("build_id", d.TypeRef("Digest")),
                                d.FieldDef("schema_digest", d.TypeRef("Digest"))))
            elif kind == "session_open_on_other_seat":
                members.extend((d.FieldDef("other_seat", d.TypeRef("OpaqueId")),
                                d.FieldDef("other_project", d.TypeRef("OpaqueId"))))
            elif kind == "project_unreadable":
                members.append(d.FieldDef("project_id", d.TypeRef("OpaqueId")))
            elif kind == "revision_mismatch":
                members.extend((d.FieldDef("current_revision", d.TypeRef("QueueInteger")),
                                d.FieldDef("current_state", d.TypeRef("QueueState"))))
            types.append(d.TypeDef(leaf_name, d.Record(tuple(members))))
            arms.append(d.TypeRef(leaf_name))
            branch_defs.append(d.ErrorBranchDef(kind, remedy))
        types.append(d.TypeDef(cause_name, d.TaggedUnion("kind", tuple(arms))))
        variants.append(d.ErrorVariantDef(code, api_class, d.TypeRef(cause_name),
                                         tuple(branch_defs)))
    return d.ClosedErrorDefinitions(tuple(sorted(types, key=lambda item: item.name)),
                                    tuple(sorted(variants, key=lambda item: item.code)))
