"""v3 tables (DD-v3-engine § 4, § 8, § 9): one schema module, STRICT tables.

A store holds one ``schema_version`` row (the version and a digest of the
statements that built it).  ``init_v3`` creates the tables in an empty file,
opens a matching store unchanged, and refuses anything else without writing.

Enum checks are generated from ``header``'s registry, so the field values
have one source.  Platform tables (projects, repositories, teams, seats)
arrive with the joint lock (plan Task 6); until then ``*_id`` columns that
name them carry no foreign key.
"""

import hashlib
import sqlite3

from relay_engine import errors
from relay_engine import header


SCHEMA_V3 = "3"
_MINIMUM = (3, 37, 0)  # STRICT tables


def _in(column, values, nullable=False):
    listed = ", ".join("'%s'" % value for value in sorted(values))
    check = "%s IN (%s)" % (column, listed)
    return "CHECK (%s IS NULL OR %s)" % (column, check) if nullable else "CHECK (%s)" % check


_FINDING_STATUS = ("open", "fixed", "fix-accepted", "withdrawn")
_SHA256 = "CHECK (length(%s) = 64 AND %s NOT GLOB '*[^0-9a-f]*')"


def _object_id(column):
    """A Git object id: 40 lowercase hex (SHA-1) or 64 (SHA-256)."""
    return "(length(%s) IN (40, 64) AND %s NOT GLOB '*[^0-9a-f]*')" % (column, column)


def _hex64(column):
    """A sha256 digest: 64 lowercase hex, as a bare predicate."""
    return "(length(%s) = 64 AND %s NOT GLOB '*[^0-9a-f]*')" % (column, column)


def _sha(column, nullable=False):
    check = _SHA256 % (column, column)
    return check.replace("CHECK (", "CHECK (%s IS NULL OR " % column, 1) if nullable else check


def _verdict_pairs():
    """A verdict only on its own kind, generated from header.VERDICTS."""
    pairs = " OR ".join(
        "(kind = '%s' AND verdict IN (%s))" % (
            kind, ", ".join("'%s'" % v for v in sorted(values)))
        for kind, values in sorted(header.VERDICTS.items()))
    return "CHECK (verdict IS NULL OR %s)" % pairs

def _arc(prefix, specials):
    """An exclusive arc: a seat by foreign key, or one of the specials this
    column may hold, never both and never neither (planner Q1)."""
    seat, special = prefix + "seat_id", prefix + "special"
    return ("%s TEXT REFERENCES seats (id),\n    %s TEXT %s\n"
            "        CHECK ((%s IS NULL) <> (%s IS NULL))"
            % (seat, special, _in(special, specials, nullable=True), seat, special))


SPECIALS = frozenset({"operator", "system"})  # J2: never team seats
HOSTS = frozenset({"claude-code", "codex", "frank", "other"})  # J3 seat_sessions.host
DOORBELL_STATES = ("armed", "unavailable", "off")
DOORBELL_OFF_REASONS = ("window-gone", "stood-down", "project-closed", "replaced",
                        "version-refused", "session-not-current", "new-conversation")
_LEVELS = frozenset({"master", "domain", "orchestrator", "pair"})
_SEAT_STATES = frozenset({"vacant", "occupied", "stood-down"})

# Platform's identity tables: J3 with amendment J-A1 (DD-v3-platform § Joint lock,
# frozen copy sha256 6e202276…); platform owns their semantics, the engine their DDL.
_PLATFORM_TABLES = (
    """CREATE TABLE IF NOT EXISTS projects (
    id TEXT NOT NULL PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL,
    top_seat_id TEXT REFERENCES seats (id)
) STRICT""",
    """CREATE TABLE IF NOT EXISTS repositories (
    id TEXT NOT NULL PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects (id),
    name TEXT NOT NULL CHECK (instr(name, char(0)) = 0 AND length(name) BETWEEN 1 AND 32 AND name NOT GLOB '*[^a-z0-9-]*' AND name NOT GLOB '-*'),
    UNIQUE (project_id, name)
) STRICT""",
    """CREATE TABLE IF NOT EXISTS repository_checkouts (
    repository_id TEXT NOT NULL REFERENCES repositories (id),
    path TEXT NOT NULL PRIMARY KEY,
    last_seen_at INTEGER NOT NULL,
    checkout_id TEXT NOT NULL,
    route_created_at INTEGER NOT NULL,
    ended_at INTEGER
) STRICT""",
    """CREATE TABLE IF NOT EXISTS team_instances (
    id TEXT NOT NULL PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects (id),
    name TEXT NOT NULL,
    level TEXT NOT NULL %s,
    parent_instance_id TEXT,
    opened_at INTEGER NOT NULL,
    opened_by TEXT NOT NULL,
    closed_at INTEGER,
    UNIQUE (id, project_id),
    FOREIGN KEY (parent_instance_id, project_id) REFERENCES team_instances (id, project_id)
) STRICT""" % _in("level", _LEVELS),
    """CREATE TABLE IF NOT EXISTS seats (
    id TEXT NOT NULL PRIMARY KEY,
    team_instance_id TEXT NOT NULL REFERENCES team_instances (id),
    role TEXT NOT NULL,
    state TEXT NOT NULL %s,
    UNIQUE (team_instance_id, role)
) STRICT""" % _in("state", _SEAT_STATES),
    """CREATE TABLE IF NOT EXISTS seat_occupants (
    id TEXT NOT NULL PRIMARY KEY,
    seat_id TEXT NOT NULL REFERENCES seats (id),
    key_id TEXT NOT NULL UNIQUE,
    key_verifier TEXT NOT NULL,
    issued_at INTEGER NOT NULL,
    ended_at INTEGER,
    UNIQUE (id, seat_id)
) STRICT""",
    """CREATE TABLE IF NOT EXISTS seat_sessions (
    id TEXT NOT NULL PRIMARY KEY,
    seat_id TEXT NOT NULL REFERENCES seats (id),
    occupant_id TEXT NOT NULL,
    host TEXT NOT NULL %s,
    host_session_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation >= 1),
    signed_in_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    ended_at INTEGER,
    doorbell_state TEXT %s,
    doorbell_reason TEXT,
    doorbell_at INTEGER CHECK (doorbell_at IS NULL OR doorbell_at >= 0),
    CHECK ((doorbell_state IS NULL) = (doorbell_at IS NULL)),
    CHECK (coalesce(doorbell_state IS NULL AND doorbell_reason IS NULL
        OR doorbell_state = 'armed' AND (doorbell_reason IS NULL OR doorbell_reason = 'backlog')
        OR doorbell_state = 'unavailable' AND doorbell_reason = 'monitor-tool'
        OR doorbell_state = 'off' AND doorbell_reason IN (%s), 0)),
    UNIQUE (seat_id, generation),
    FOREIGN KEY (occupant_id, seat_id) REFERENCES seat_occupants (id, seat_id)
) STRICT""" % (_in("host", HOSTS), _in("doorbell_state", DOORBELL_STATES, nullable=True),
               ", ".join("'%s'" % reason for reason in sorted(DOORBELL_OFF_REASONS))),
    """CREATE TABLE IF NOT EXISTS mutation_receipts (
    principal_kind TEXT NOT NULL CHECK (principal_kind = 'occupant'),
    principal_id TEXT NOT NULL REFERENCES seat_occupants (id),
    operation TEXT NOT NULL,
    operation_key TEXT NOT NULL,
    request_digest TEXT NOT NULL CHECK (%s),
    result TEXT NOT NULL,
    committed_at INTEGER NOT NULL,
    UNIQUE (principal_kind, principal_id, operation, operation_key)
) STRICT""" % _hex64("request_digest"),
)

TABLE_OWNERS: dict[str, str] = {
    "project_settings": "engine",
    "settings_history": "engine",
    "projects": "platform",
    "repositories": "platform",
    "repository_checkouts": "platform",
    "team_instances": "platform",
    "seats": "platform",
    "seat_occupants": "platform",
    "seat_sessions": "platform",
    "mutation_receipts": "platform",
    "git_states": "engine",
    "relays": "engine",
    "bodies": "engine",
    "recipients": "engine",
    "edges": "engine",
    "foreign_edges": "engine",
    "foreign_deliveries": "engine",
    "bundles": "engine",
    "findings": "engine",
    "finding_events": "engine",
    "refusals": "engine",
    "seat_activity": "engine",
    "liveness_notices": "engine",
    "token_counts": "engine",
    "schema_version": "engine",
    "snapshots": "engine",
    "approvals": "engine",
    "lifecycle_outbox": "console",
    "lifecycle_outbox_events": "console",
    "evidence_objects": "store",
    "evidence_object_bundles": "store",
    "evidence_bundles": "store",
    "evidence_captures": "store",
    "evidence_uploads": "store",
    "evidence_retention": "store",
    "evidence_derive": "store",
    "evidence_prune_marks": "store",
    "evidence_pruned": "store",
    "imported_relays": "store",
}

_AUTHORITY_TABLES = (
    """CREATE TABLE IF NOT EXISTS reviewer_assignments (
    project_id TEXT NOT NULL REFERENCES projects (id),
    team_instance_id TEXT NOT NULL PRIMARY KEY,
    seat_id TEXT NOT NULL REFERENCES seats (id),
    assigned_at INTEGER NOT NULL,
    FOREIGN KEY (team_instance_id, project_id) REFERENCES team_instances (id, project_id)
) STRICT""",
    """CREATE TABLE IF NOT EXISTS verification_requests (
    claim_relay_id TEXT NOT NULL REFERENCES relays (id),
    artifact TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('design', 'plan', 'implementation', 'merge')),
    snapshot_handle INTEGER REFERENCES snapshots (handle),
    snapshot_request_relay_id TEXT REFERENCES relays (id),
    content_sha256 TEXT %s,
    request_relay_id TEXT REFERENCES relays (id),
    reviewer_seat_id TEXT REFERENCES seats (id),
    created_at INTEGER NOT NULL,
    CHECK ((request_relay_id IS NULL) = (reviewer_seat_id IS NULL)),
    CHECK ((kind IN ('design', 'plan')) = (snapshot_handle IS NOT NULL)),
    CHECK ((snapshot_handle IS NULL) = (snapshot_request_relay_id IS NULL)),
    CHECK ((snapshot_handle IS NULL) = (content_sha256 IS NULL)),
    UNIQUE (claim_relay_id, artifact)
) STRICT""" % _sha('content_sha256', nullable=True),
    """CREATE TABLE IF NOT EXISTS verification_answers (
    claim_relay_id TEXT NOT NULL REFERENCES relays (id),
    request_relay_id TEXT REFERENCES relays (id),
    reply_relay_id TEXT,
    body_sha256 TEXT %s,
    sender_seat_id TEXT REFERENCES seats (id),
    verdict TEXT NOT NULL CHECK (verdict IN (
        'approve', 'must-revise', 'reject-narrow', 'human-decision-required', 'interrupted')),
    project_id TEXT NOT NULL,
    chain_id TEXT NOT NULL,
    event_number INTEGER NOT NULL CHECK (event_number > 0),
    CHECK ((verdict = 'interrupted') = (body_sha256 IS NULL)),
    CHECK (verdict = 'interrupted' OR (request_relay_id IS NOT NULL AND reply_relay_id IS NOT NULL
                                      AND sender_seat_id IS NOT NULL)),
    PRIMARY KEY (project_id, chain_id, event_number),
    FOREIGN KEY (project_id, chain_id, event_number)
        REFERENCES authority_events (project_id, chain_id, number)
) STRICT""" % _sha('body_sha256', nullable=True),
    """CREATE TABLE IF NOT EXISTS waivers (
    claim_relay_id TEXT NOT NULL REFERENCES relays (id),
    kind TEXT NOT NULL CHECK (kind IN ('design', 'plan', 'merge')),
    by_special TEXT NOT NULL CHECK (by_special = 'operator'),
    words TEXT NOT NULL CHECK (length(words) > 0),
    created_at INTEGER NOT NULL,
    after_handle INTEGER NOT NULL,
    UNIQUE (claim_relay_id, kind)
) STRICT""",
    """CREATE TABLE IF NOT EXISTS approval_chains (
    project_id TEXT NOT NULL REFERENCES projects (id),
    chain_id TEXT NOT NULL,
    predecessor_chain_id TEXT,
    predecessor_m INTEGER CHECK (predecessor_m >= 0),
    minted_at INTEGER NOT NULL,
    settle_job_id TEXT,
    CHECK ((predecessor_chain_id IS NULL) = (predecessor_m IS NULL)),
    PRIMARY KEY (project_id, chain_id)
) STRICT""",
    """CREATE TABLE IF NOT EXISTS authority_events (
    project_id TEXT NOT NULL,
    chain_id TEXT NOT NULL,
    number INTEGER NOT NULL CHECK (number >= 0),
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    at_ms INTEGER NOT NULL,
    CHECK ((number = 0) = (kind = 'chain-start')),
    PRIMARY KEY (project_id, chain_id, number),
    FOREIGN KEY (project_id, chain_id) REFERENCES approval_chains (project_id, chain_id)
) STRICT""",
)
TABLE_OWNERS.update({name: 'authority' for name in
                    ('reviewer_assignments', 'verification_requests', 'verification_answers', 'waivers',
                     'approval_chains', 'authority_events')})

_AUTHORITY_TABLES += (
    """CREATE TABLE IF NOT EXISTS slips (
    id TEXT NOT NULL PRIMARY KEY,
    handle INTEGER NOT NULL CHECK (handle >= 1),
    project_id TEXT NOT NULL REFERENCES projects (id),
    kind TEXT NOT NULL CHECK (kind IN ('implement', 'merge')),
    seat_id TEXT NOT NULL REFERENCES seats (id),
    %s,
    bundle_id TEXT NOT NULL REFERENCES bundles (id),
    repository_id TEXT NOT NULL REFERENCES repositories (id),
    issued_in TEXT NOT NULL UNIQUE REFERENCES relays (id),
    binds TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('live', 'revoked', 'consumed', 'ended')),
    issued_at INTEGER NOT NULL,
    ended_at INTEGER,
    end_reason TEXT CHECK (end_reason IN ('revoked', 'bundle-closed', 'merged', 'pr-closed', 'superseded', 'head-moved')),
    revision INTEGER NOT NULL CHECK (revision >= 1),
    UNIQUE (project_id, handle),
    UNIQUE (seat_id, kind, repository_id, issued_at, handle),
    CHECK ((state = 'live') = (ended_at IS NULL)),
    CHECK ((ended_at IS NULL) = (end_reason IS NULL))
) STRICT""" % _arc('issuer_', {'operator'}),
    """CREATE TABLE IF NOT EXISTS slip_events (
    slip_id TEXT NOT NULL REFERENCES slips (id),
    revision INTEGER NOT NULL CHECK (revision >= 1),
    event TEXT NOT NULL CHECK (event IN ('issue', 'revoke', 'consume', 'end')),
    at INTEGER NOT NULL,
    %s,
    detail TEXT NOT NULL,
    UNIQUE (slip_id, revision)
) STRICT""" % _arc('by_', {'operator'}),
    """CREATE TABLE IF NOT EXISTS branch_bindings (
    repository_id TEXT NOT NULL REFERENCES repositories (id),
    branch TEXT NOT NULL,
    seat_id TEXT NOT NULL REFERENCES seats (id),
    bundle_id TEXT NOT NULL REFERENCES bundles (id),
    bound_at INTEGER NOT NULL,
    UNIQUE (repository_id, branch)
) STRICT""",
)
TABLE_OWNERS.update({name: 'authority' for name in ('slips', 'slip_events', 'branch_bindings')})

_AUTHORITY_TABLES += (
    """CREATE TABLE IF NOT EXISTS restore_cancels (
    project_id TEXT NOT NULL PRIMARY KEY REFERENCES projects (id),
    job_id TEXT NOT NULL,
    cut_handle INTEGER NOT NULL CHECK (cut_handle >= 0),
    held_at INTEGER NOT NULL,
    released_at INTEGER,
    released_by TEXT CHECK (released_by IS NULL OR released_by = 'operator'),
    CHECK ((released_at IS NULL) = (released_by IS NULL))
) STRICT""",
    """CREATE TABLE IF NOT EXISTS restore_refusals (
    relay_id TEXT NOT NULL PRIMARY KEY REFERENCES relays (id),
    project_id TEXT NOT NULL REFERENCES projects (id),
    seat_id TEXT NOT NULL REFERENCES seats (id),
    bundle_id TEXT NOT NULL REFERENCES bundles (id),
    repository_id TEXT NOT NULL REFERENCES repositories (id),
    job_id TEXT NOT NULL
) STRICT""",
)
TABLE_OWNERS.update({name: 'authority' for name in ('restore_cancels', 'restore_refusals')})


_AUTHORITY_TABLES += (
    """CREATE TABLE IF NOT EXISTS cross_project_allows (
    receiver_project_id TEXT PRIMARY KEY CHECK (length(receiver_project_id) >= 1),
    revision INTEGER NOT NULL CHECK (revision >= 1),
    granted_at INTEGER NOT NULL,
    granted_by TEXT NOT NULL CHECK (granted_by = 'operator'),
    revoked_at INTEGER,
    revoked_by TEXT CHECK (revoked_by IS NULL OR revoked_by = 'operator'),
    CHECK ((revoked_at IS NULL) = (revoked_by IS NULL))
) STRICT""",
    """CREATE TABLE IF NOT EXISTS cross_project_decisions (
    relay_id TEXT NOT NULL REFERENCES relays (id),
    receiver_project_id TEXT NOT NULL,
    body_sha256 TEXT NOT NULL %s,
    choice TEXT NOT NULL CHECK (choice IN ('once', 'deny')),
    decided_at INTEGER NOT NULL,
    decided_by TEXT NOT NULL CHECK (decided_by = 'operator'),
    PRIMARY KEY (relay_id, receiver_project_id)
) STRICT""" % _sha("body_sha256"),
    """CREATE TABLE IF NOT EXISTS cross_project_outcomes (
    apply_key TEXT PRIMARY KEY CHECK (length(CAST(apply_key AS BLOB)) BETWEEN 1 AND 256
        AND instr(apply_key, char(0)) = 0),
    call TEXT NOT NULL CHECK (call IN ('answer', 'revoke_always')),
    arguments_sha256 TEXT NOT NULL %s,
    status TEXT NOT NULL CHECK (status IN ('applied', 'stale')),
    stale_pin TEXT,
    receipt_id TEXT NOT NULL UNIQUE,
    recorded_at INTEGER NOT NULL,
    CHECK ((status = 'applied') = (stale_pin IS NULL))
) STRICT""" % _sha("arguments_sha256"),
)
TABLE_OWNERS.update({name: 'authority' for name in (
    'cross_project_allows', 'cross_project_decisions', 'cross_project_outcomes',
)})

_AUTHORITY_TABLES += (
    """CREATE TABLE IF NOT EXISTS merge_claims (
    id TEXT PRIMARY KEY REFERENCES relays (id),
    project_id TEXT NOT NULL REFERENCES projects (id),
    bundle_id TEXT NOT NULL REFERENCES bundles (id),
    repository_id TEXT NOT NULL REFERENCES repositories (id),
    pr INTEGER NOT NULL CHECK (pr >= 1),
    head TEXT NOT NULL,
    head_branch TEXT NOT NULL,
    target_branch TEXT NOT NULL,
    claimer_seat_id TEXT NOT NULL REFERENCES seats (id),
    measured_by TEXT NOT NULL CHECK (measured_by = 'seat-supplied'),
    state TEXT NOT NULL CHECK (state IN ('open', 'closed')),
    close_reason TEXT CHECK (close_reason IN ('head-moved', 'merged', 'pr-closed', 'withdrawn')),
    created_at INTEGER NOT NULL,
    closed_at INTEGER,
    CHECK ((state = 'open') = (closed_at IS NULL)),
    CHECK ((closed_at IS NULL) = (close_reason IS NULL))
) STRICT""",
    """CREATE TABLE IF NOT EXISTS merge_requests (
    claim_id TEXT PRIMARY KEY REFERENCES merge_claims (id),
    seat_id TEXT NOT NULL REFERENCES seats (id),
    requested_at INTEGER NOT NULL
) STRICT""",
    """CREATE TABLE IF NOT EXISTS merge_intents (
    claim_id TEXT PRIMARY KEY REFERENCES merge_claims (id),
    source TEXT NOT NULL CHECK (source IN ('orchestrator', 'operator')),
    surface TEXT,
    waive INTEGER NOT NULL CHECK (waive IN (0, 1)),
    slip_id TEXT NOT NULL UNIQUE REFERENCES slips (id),
    recorded_at INTEGER NOT NULL,
    CHECK ((source = 'operator') = (surface IS NOT NULL)),
    CHECK (waive = 0 OR source = 'operator')
) STRICT""",
    """CREATE TABLE IF NOT EXISTS waiver_findings (
    claim_relay_id TEXT NOT NULL REFERENCES relays (id),
    finding_id TEXT NOT NULL REFERENCES findings (id),
    finding_set TEXT NOT NULL CHECK (finding_set IN ('shown', 'unresolved-at-apply')),
    UNIQUE (claim_relay_id, finding_id, finding_set)
) STRICT""",
    """CREATE TABLE IF NOT EXISTS apply_outcomes (
    apply_key TEXT PRIMARY KEY CHECK (length(CAST(apply_key AS BLOB)) BETWEEN 1 AND 256
        AND instr(apply_key, char(0)) = 0),
    project_id TEXT NOT NULL REFERENCES projects (id),
    call TEXT NOT NULL,
    arguments_sha256 TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('applied', 'stale')),
    receipt_id TEXT NOT NULL,
    stale_pin TEXT,
    recorded_at INTEGER NOT NULL,
    CHECK ((status = 'stale') = (stale_pin IS NOT NULL))
) STRICT""",
    """CREATE TABLE IF NOT EXISTS merge_alarms (
    slip_id TEXT PRIMARY KEY REFERENCES slips (id),
    project_id TEXT NOT NULL REFERENCES projects (id),
    pr INTEGER NOT NULL CHECK (pr >= 1),
    merge_commit TEXT NOT NULL CHECK %s,
    target TEXT NOT NULL CHECK (length(target) >= 1),
    measured_base TEXT NOT NULL CHECK (length(measured_base) >= 1),
    recorded_at INTEGER NOT NULL CHECK (recorded_at >= 0),
    CHECK (measured_base <> target)
) STRICT""" % _object_id('merge_commit'),
)
TABLE_OWNERS.update({name: 'authority' for name in (
    'merge_claims', 'merge_requests', 'merge_intents', 'waiver_findings', 'apply_outcomes', 'merge_alarms',
)})


_STORE_HELD_TABLES = (
    """CREATE TABLE IF NOT EXISTS xproject_transfers (
    relay_id TEXT NOT NULL REFERENCES relays (id),
    receiver_project_id TEXT NOT NULL,
    body_sha256 TEXT NOT NULL %s,
    state TEXT NOT NULL CHECK (state IN ('held', 'allowed', 'delivered', 'denied', 'returned')),
    reason TEXT,
    created_at INTEGER NOT NULL,
    changed_at INTEGER NOT NULL,
    admit_seq INTEGER NOT NULL UNIQUE,
    PRIMARY KEY (relay_id, receiver_project_id),
    CHECK (reason IS NULL OR
        (state = 'allowed' AND reason IN ('receiver_stopped', 'receiver_unavailable')) OR
        (state = 'returned' AND reason IN ('destination_not_active', 'recipient_not_found')))
) STRICT""" % _sha("body_sha256"),
    """CREATE TABLE IF NOT EXISTS xproject_recipients (
    relay_id TEXT NOT NULL,
    receiver_project_id TEXT NOT NULL,
    seat_id TEXT NOT NULL,
    address TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('to', 'cc')),
    opened_at INTEGER,
    PRIMARY KEY (relay_id, receiver_project_id, seat_id),
    FOREIGN KEY (relay_id, receiver_project_id) REFERENCES xproject_transfers (relay_id, receiver_project_id)
) STRICT""",
    """CREATE TABLE IF NOT EXISTS xproject_deliveries (
    relay_id TEXT NOT NULL,
    receiver_project_id TEXT NOT NULL,
    body_sha256 TEXT NOT NULL %s,
    delivered_at INTEGER NOT NULL,
    PRIMARY KEY (relay_id, receiver_project_id),
    FOREIGN KEY (relay_id, receiver_project_id) REFERENCES xproject_transfers (relay_id, receiver_project_id)
) STRICT""" % _sha("body_sha256"),
    """CREATE TABLE IF NOT EXISTS xproject_events (
    event_id INTEGER PRIMARY KEY,
    relay_id TEXT NOT NULL,
    receiver_project_id TEXT NOT NULL,
    from_state TEXT CHECK (from_state IN ('held', 'allowed', 'delivered', 'denied', 'returned')),
    to_state TEXT NOT NULL CHECK (to_state IN ('held', 'allowed', 'delivered', 'denied', 'returned')),
    reason TEXT,
    at INTEGER NOT NULL,
    FOREIGN KEY (relay_id, receiver_project_id) REFERENCES xproject_transfers (relay_id, receiver_project_id)
) STRICT""",
    """CREATE TABLE IF NOT EXISTS xproject_notices (
    event_id INTEGER PRIMARY KEY REFERENCES xproject_events (event_id),
    notice_relay_id TEXT NOT NULL UNIQUE REFERENCES relays (id),
    filed_at INTEGER NOT NULL
) STRICT""",
)
TABLE_OWNERS.update({name: 'store' for name in (
    'xproject_transfers', 'xproject_recipients', 'xproject_deliveries', 'xproject_events', 'xproject_notices',
)})


_TABLES = _PLATFORM_TABLES + _AUTHORITY_TABLES + _STORE_HELD_TABLES + (
    """CREATE TABLE IF NOT EXISTS liveness_notices (
    project_id TEXT NOT NULL REFERENCES projects (id),
    rule TEXT NOT NULL CHECK (rule IN ('unopened', 'idle')),
    condition_key TEXT NOT NULL CHECK (substr(condition_key, 1, length(rule) + 1) = rule || ':'),
    seat_id TEXT REFERENCES seats (id),
    foreign_address TEXT,
    notice_relay_id TEXT NOT NULL UNIQUE REFERENCES relays (id),
    filed_at INTEGER NOT NULL,
    cleared_at INTEGER CHECK (cleared_at IS NULL OR cleared_at >= filed_at),
    CHECK ((seat_id IS NULL) != (foreign_address IS NULL))
) STRICT""",
    """CREATE TABLE IF NOT EXISTS imported_relays (
    relay_id TEXT NOT NULL REFERENCES relays(id),
    root_uuid TEXT NOT NULL,
    seq INTEGER NOT NULL,
    stamp TEXT NOT NULL,
    zone TEXT NOT NULL,
    utc_offset_s INTEGER NOT NULL,
    rendered_path TEXT NOT NULL,
    origin TEXT NOT NULL,
    headers_json TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    original_phase TEXT,
    foreign_to_json TEXT,
    delivery_marked_at INTEGER NOT NULL,
    PRIMARY KEY (relay_id, root_uuid, seq)
) STRICT""",
    """CREATE TABLE IF NOT EXISTS project_settings (
    project_id TEXT NOT NULL REFERENCES projects (id),
    key TEXT NOT NULL CHECK (key IN ('doorbell_off_minutes', 'delivery_interval_seconds')),
    value TEXT NOT NULL,
    PRIMARY KEY (project_id, key)
) STRICT""",
    """CREATE TABLE IF NOT EXISTS settings_history (
    project_id TEXT NOT NULL REFERENCES projects (id),
    revision INTEGER NOT NULL,
    key TEXT NOT NULL,
    old TEXT,
    new TEXT NOT NULL,
    by_principal TEXT NOT NULL CHECK (by_principal = 'operator'),
    at INTEGER NOT NULL,
    PRIMARY KEY (project_id, revision)
) STRICT""",
    """CREATE TABLE IF NOT EXISTS git_states (
    id TEXT PRIMARY KEY,
    repository_id TEXT NOT NULL REFERENCES repositories (id),
    head_commit TEXT CHECK (head_commit IS NULL OR %s),
    branch TEXT,
    dirty_paths INTEGER NOT NULL CHECK (dirty_paths >= 0),
    porcelain_sha256 TEXT NOT NULL %s,
    measured_at INTEGER NOT NULL
) STRICT""" % (_object_id("head_commit"), _sha("porcelain_sha256")),
    """CREATE TABLE IF NOT EXISTS relays (
    id TEXT PRIMARY KEY,
    handle INTEGER NOT NULL CHECK (handle >= 1),
    project_id TEXT NOT NULL REFERENCES projects (id),
    team_instance_id TEXT REFERENCES team_instances (id),
    bundle_id TEXT REFERENCES bundles (id),
    kind TEXT NOT NULL %s,
    verdict TEXT,
    needs TEXT NOT NULL %s,
    subject TEXT NOT NULL,
    parent_id TEXT REFERENCES relays (id),
    %s,
    sender_role TEXT,
    created_at INTEGER NOT NULL,
    body_sha256 TEXT NOT NULL %s,
    meta_sha256 TEXT NOT NULL %s,
    body_bytes INTEGER NOT NULL CHECK (body_bytes >= 0),
    header_bytes INTEGER NOT NULL CHECK (header_bytes >= 0),
    git_state_id TEXT REFERENCES git_states (id),
    repository_id TEXT REFERENCES repositories (id),
    submission_key TEXT CHECK (submission_key IS NULL OR length(submission_key) > 0),
    draft_sha256 TEXT %s,
    CHECK ((submission_key IS NULL) = (draft_sha256 IS NULL)),
    CHECK (repository_id IS NULL OR (kind = 'IMPL' AND needs = 'act')),
    UNIQUE (project_id, handle),
    UNIQUE (project_id, created_at),
    %s,
    CHECK (kind != 'BOOT' OR sender_special IS 'system')
) STRICT""" % (_in("kind", header.KINDS | {"BOOT"}),
               _in("needs", header.NEEDS), _arc("sender_", SPECIALS),
               _SHA256 % ("body_sha256", "body_sha256"),
               _SHA256 % ("meta_sha256", "meta_sha256"),
               _sha("draft_sha256", nullable=True), _verdict_pairs()),
    """CREATE TABLE IF NOT EXISTS bodies (
    relay_id TEXT PRIMARY KEY REFERENCES relays (id),
    body BLOB NOT NULL
) STRICT""",
    """CREATE TABLE IF NOT EXISTS recipients (
    relay_id TEXT NOT NULL REFERENCES relays (id),
    %s,
    role TEXT NOT NULL CHECK (role IN ('to', 'cc')),
    delivered_at INTEGER,
    delivered_generation INTEGER CHECK (delivered_generation IS NULL OR delivered_generation >= 1),
    opened_at INTEGER,
    answered_by TEXT REFERENCES relays (id),
    UNIQUE (relay_id, seat_id),
    UNIQUE (relay_id, special)
) STRICT""" % _arc("", {"operator"}),
    """CREATE TABLE IF NOT EXISTS edges (
    id TEXT PRIMARY KEY,
    from_relay_id TEXT NOT NULL REFERENCES relays (id),
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    kind TEXT NOT NULL CHECK (kind IN ('parent', 'ref')),
    target_type TEXT NOT NULL CHECK (target_type IN ('relay', 'git', 'path')),
    spelling TEXT NOT NULL,
    target_relay_id TEXT REFERENCES relays (id),
    target_repository_name TEXT,
    target_repository_id TEXT REFERENCES repositories (id),
    target_rev TEXT,
    target_commit TEXT,
    target_path TEXT,
    target_line_start INTEGER,
    target_line_end INTEGER,
    digest_at_submit TEXT CHECK (digest_at_submit IS NULL OR %s
        OR (target_type = 'git' AND %s)),
    UNIQUE (from_relay_id, kind, ordinal),
    CHECK ((target_repository_name IS NULL) = (target_repository_id IS NULL)),
    CHECK ((target_type = 'relay' AND target_relay_id IS NOT NULL
            AND target_repository_id IS NULL AND target_path IS NULL)
        OR (target_type = 'git' AND target_relay_id IS NULL
            AND target_repository_id IS NOT NULL AND target_commit IS NOT NULL
            AND target_path IS NOT NULL)
        OR (target_type = 'path' AND target_relay_id IS NULL
            AND target_repository_id IS NULL AND target_path IS NOT NULL))
) STRICT""" % (_hex64("digest_at_submit"), _object_id("digest_at_submit")),
    """CREATE TABLE IF NOT EXISTS foreign_edges (
    relay_id TEXT NOT NULL REFERENCES relays (id),
    kind TEXT NOT NULL CHECK (kind IN ('parent', 'answers', 'ref')),
    ordinal INTEGER NOT NULL CHECK (ordinal > 0 AND (kind <> 'parent' OR ordinal = 1)),
    source_project_id TEXT NOT NULL,
    target_relay_id TEXT NOT NULL,
    target_handle INTEGER NOT NULL CHECK (target_handle > 0),
    spelling TEXT NOT NULL,
    PRIMARY KEY (relay_id, kind, ordinal)
) STRICT""",
    """CREATE TABLE IF NOT EXISTS foreign_deliveries (
    relay_id TEXT NOT NULL,
    source_project_id TEXT NOT NULL,
    seat_id TEXT NOT NULL REFERENCES seats (id),
    delivered_at INTEGER,
    delivered_generation INTEGER,
    opened_seen_at INTEGER,
    PRIMARY KEY (relay_id, seat_id),
    CHECK ((delivered_at IS NULL) = (delivered_generation IS NULL)),
    CHECK (delivered_at IS NOT NULL OR opened_seen_at IS NOT NULL)
) STRICT""",
    """CREATE TABLE IF NOT EXISTS bundles (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects (id),
    team_instance_id TEXT REFERENCES team_instances (id),
    name TEXT NOT NULL,
    %s,
    closed_at INTEGER,
    UNIQUE (project_id, name)
) STRICT""" % _arc("opened_by_", SPECIALS),
    """CREATE TABLE IF NOT EXISTS findings (
    id TEXT PRIMARY KEY,
    handle INTEGER NOT NULL CHECK (handle >= 1),
    project_id TEXT NOT NULL REFERENCES projects (id),
    bundle_id TEXT REFERENCES bundles (id),
    raised_in TEXT NOT NULL REFERENCES relays (id),
    raiser_seat_id TEXT NOT NULL REFERENCES seats (id),
    severity TEXT NOT NULL %s,
    check_edge_id TEXT REFERENCES edges (id),
    summary TEXT NOT NULL CHECK (length(summary) <= 200),
    status TEXT NOT NULL %s,
    fixed_commit TEXT,
    resolved_in TEXT REFERENCES relays (id),
    reason TEXT,
    UNIQUE (project_id, handle)
) STRICT""" % (_in("severity", header.SEVERITIES), _in("status", _FINDING_STATUS)),
    """CREATE TABLE IF NOT EXISTS finding_events (
    id INTEGER PRIMARY KEY,
    finding_id TEXT NOT NULL REFERENCES findings (id),
    relay_id TEXT NOT NULL REFERENCES relays (id),
    transition TEXT NOT NULL %s,
    from_status TEXT NOT NULL %s,
    to_status TEXT NOT NULL %s,
    fixed_commit TEXT,
    reason TEXT,
    at INTEGER NOT NULL
) STRICT""" % (_in("transition", {"raised", "fixes"} | header.RESOLUTIONS),
               _in("from_status", _FINDING_STATUS), _in("to_status", _FINDING_STATUS)),
    """CREATE TABLE IF NOT EXISTS refusals (
    id INTEGER PRIMARY KEY,
    project_id TEXT REFERENCES projects (id),
    %s,
    code TEXT NOT NULL,
    line INTEGER,
    at INTEGER NOT NULL,
    draft_sha256 TEXT NOT NULL %s
) STRICT""" % (_arc("", SPECIALS), _sha("draft_sha256")),
    """CREATE TABLE IF NOT EXISTS seat_activity (
    seat_id TEXT NOT NULL PRIMARY KEY REFERENCES seats (id),
    last_request_at INTEGER NOT NULL
) STRICT""",
    """CREATE TABLE IF NOT EXISTS token_counts (
    id INTEGER PRIMARY KEY,
    seat_id TEXT NOT NULL REFERENCES seats (id),
    bundle_id TEXT REFERENCES bundles (id),
    source TEXT NOT NULL CHECK (source IN ('host-log', 'host-reported')),
    input INTEGER NOT NULL CHECK (input >= 0),
    output INTEGER NOT NULL CHECK (output >= 0),
    cache_read INTEGER NOT NULL CHECK (cache_read >= 0),
    cache_write INTEGER NOT NULL CHECK (cache_write >= 0),
    copied_at INTEGER NOT NULL
) STRICT""",
    """CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects (id),
    request_relay_id TEXT NOT NULL REFERENCES relays (id),
    approver_seat_id TEXT NOT NULL REFERENCES seats (id),
    note TEXT NOT NULL CHECK (length(note) BETWEEN 1 AND 200),
    at INTEGER NOT NULL,
    notice_relay_id TEXT NOT NULL UNIQUE REFERENCES relays (id),
    request_key TEXT NOT NULL,
    UNIQUE (request_relay_id, approver_seat_id),
    UNIQUE (approver_seat_id, request_key)
) STRICT""",
    """CREATE TABLE IF NOT EXISTS snapshots (
    id TEXT PRIMARY KEY,
    handle INTEGER NOT NULL UNIQUE CHECK (handle >= 1),
    relay_id TEXT NOT NULL REFERENCES relays (id),
    edge_id TEXT NOT NULL UNIQUE REFERENCES edges (id),
    artifact TEXT NOT NULL,
    content_sha256 TEXT NOT NULL %s,
    bytes_len INTEGER NOT NULL CHECK (bytes_len >= 0),
    has_bytes INTEGER NOT NULL CHECK (has_bytes IN (0, 1)),
    locked_by TEXT REFERENCES relays (id),
    locked_at INTEGER,
    approval_id TEXT REFERENCES approvals (id),
    CHECK ((locked_by IS NULL) = (locked_at IS NULL)),
    CHECK (approval_id IS NULL OR locked_by IS NOT NULL),
    CHECK (has_bytes = 0 OR bytes_len <= 1048576)
) STRICT""" % _sha("content_sha256"),
    """CREATE TABLE IF NOT EXISTS schema_version (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    version TEXT NOT NULL,
    ddl_sha256 TEXT NOT NULL %s
) STRICT""" % _sha("ddl_sha256"),
    """CREATE TABLE IF NOT EXISTS lifecycle_outbox (
    project_id TEXT NOT NULL REFERENCES projects (id),
    position INTEGER NOT NULL CHECK (position >= 1),
    row_id TEXT NOT NULL UNIQUE CHECK (length(row_id) = 32 AND row_id NOT GLOB '*[^0-9a-f]*'),
    subkind TEXT NOT NULL CHECK (subkind IN ('seat_registered', 'seat_replaced', 'seat_stood_down',
                                             'settlement_finished', 'settlement_undone',
                                             'engine_restart_requested', 'operator_act_carried',
                                             'merge_target_changed', 'seat_unseated')),
    committed_at_ms INTEGER NOT NULL CHECK (committed_at_ms >= 0),
    actor_kind TEXT NOT NULL CHECK (actor_kind IN ('occupant', 'operator', 'program')),
    actor_occupant_id TEXT REFERENCES seat_occupants (id),
    seat_id TEXT REFERENCES seats (id),
    old_occupant_id TEXT,
    new_occupant_id TEXT,
    chain_id TEXT CHECK (chain_id IS NULL OR length(chain_id) >= 1),
    runtime_instance_id TEXT CHECK (runtime_instance_id IS NULL OR length(runtime_instance_id) >= 1),
    transaction_ordinal INTEGER CHECK (transaction_ordinal IS NULL OR transaction_ordinal >= 0),
    occasion TEXT CHECK (occasion IS NULL OR occasion IN ('start', 'running', 'stop', 'resolve')),
    act_kind TEXT CHECK (act_kind IS NULL OR length(act_kind) >= 1),
    instruction_relay_id TEXT CHECK (instruction_relay_id IS NULL OR length(instruction_relay_id) >= 1),
    event_number INTEGER CHECK (event_number IS NULL OR event_number >= 1),
    slip_id TEXT CHECK (slip_id IS NULL OR length(slip_id) >= 1),
    pr INTEGER CHECK (pr IS NULL OR pr >= 1),
    merge_commit TEXT CHECK (merge_commit IS NULL OR %s),
    allowed_target TEXT CHECK (allowed_target IS NULL OR length(allowed_target) >= 1),
    landed_target TEXT CHECK (landed_target IS NULL OR length(landed_target) >= 1),
    generation INTEGER CHECK (generation IS NULL OR generation >= 1),
    surface TEXT CHECK (surface IS NULL OR surface IN ('terminal', 'page')),
    carrying_seat_id TEXT REFERENCES seats (id),
    PRIMARY KEY (project_id, position),
    CHECK ((actor_kind = 'occupant') = (actor_occupant_id IS NOT NULL)),
    CHECK ((subkind IN ('settlement_finished', 'settlement_undone', 'merge_target_changed')) = (actor_kind = 'program')),
    CHECK ((subkind = 'engine_restart_requested') <= (actor_kind = 'occupant')),
    CHECK ((subkind = 'operator_act_carried') = (actor_kind = 'operator' AND act_kind IS NOT NULL)),
    CHECK (occasion IS NULL OR occasion = 'start' OR subkind = 'settlement_undone'),
    CHECK (CASE subkind
        WHEN 'seat_registered' THEN seat_id IS NOT NULL AND old_occupant_id IS NULL AND new_occupant_id IS NOT NULL
        WHEN 'seat_replaced' THEN seat_id IS NOT NULL AND old_occupant_id IS NOT NULL AND new_occupant_id IS NOT NULL
                                  AND old_occupant_id <> new_occupant_id
        WHEN 'seat_stood_down' THEN seat_id IS NOT NULL AND new_occupant_id IS NULL
        WHEN 'settlement_finished' THEN seat_id IS NULL AND old_occupant_id IS NULL AND new_occupant_id IS NULL
        WHEN 'settlement_undone' THEN seat_id IS NULL AND old_occupant_id IS NULL AND new_occupant_id IS NULL
        WHEN 'engine_restart_requested' THEN seat_id IS NOT NULL AND old_occupant_id IS NULL AND new_occupant_id IS NULL
        WHEN 'operator_act_carried' THEN seat_id IS NOT NULL AND old_occupant_id IS NULL AND new_occupant_id IS NULL
        WHEN 'merge_target_changed' THEN seat_id IS NOT NULL AND old_occupant_id IS NULL AND new_occupant_id IS NULL
        WHEN 'seat_unseated' THEN seat_id IS NOT NULL AND old_occupant_id IS NULL AND new_occupant_id IS NULL
        ELSE 0 END),
    CHECK ((subkind IN ('settlement_finished', 'settlement_undone'))
           = (runtime_instance_id IS NOT NULL AND transaction_ordinal IS NOT NULL AND occasion IS NOT NULL)),
    CHECK ((subkind IN ('settlement_finished', 'settlement_undone', 'operator_act_carried')) = (chain_id IS NOT NULL)),
    CHECK (subkind IN ('settlement_finished', 'settlement_undone')
           OR (runtime_instance_id IS NULL AND transaction_ordinal IS NULL AND occasion IS NULL)),
    CHECK ((subkind = 'operator_act_carried')
           = (act_kind IS NOT NULL AND instruction_relay_id IS NOT NULL AND event_number IS NOT NULL)),
    CHECK (subkind = 'operator_act_carried' OR (act_kind IS NULL AND event_number IS NULL)),
    CHECK (subkind IN ('operator_act_carried', 'seat_unseated') OR instruction_relay_id IS NULL),
    CHECK ((subkind = 'seat_unseated') = (generation IS NOT NULL)),
    CHECK ((subkind = 'seat_unseated') <= (actor_kind = 'operator')),
    CHECK (subkind = 'seat_unseated' OR (surface IS NULL AND carrying_seat_id IS NULL)),
    CHECK (subkind <> 'seat_unseated' OR ((surface IS NULL) <> (carrying_seat_id IS NULL))),
    CHECK (subkind <> 'seat_unseated' OR ((carrying_seat_id IS NULL) = (instruction_relay_id IS NULL))),
    CHECK ((subkind = 'merge_target_changed')
           = (slip_id IS NOT NULL AND pr IS NOT NULL AND merge_commit IS NOT NULL
              AND allowed_target IS NOT NULL AND landed_target IS NOT NULL)),
    CHECK (subkind = 'merge_target_changed'
           OR (slip_id IS NULL AND pr IS NULL AND merge_commit IS NULL
               AND allowed_target IS NULL AND landed_target IS NULL)),
    CHECK (landed_target IS NULL OR landed_target <> allowed_target),
    FOREIGN KEY (old_occupant_id, seat_id) REFERENCES seat_occupants (id, seat_id),
    FOREIGN KEY (new_occupant_id, seat_id) REFERENCES seat_occupants (id, seat_id)
) STRICT""" % _object_id("merge_commit"),
    """CREATE TABLE IF NOT EXISTS lifecycle_outbox_events (
    project_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    event_index INTEGER NOT NULL CHECK (event_index >= 1),
    number INTEGER NOT NULL CHECK (number >= 1),
    kind TEXT NOT NULL CHECK (length(kind) >= 1),
    subject TEXT NOT NULL CHECK (length(subject) >= 1),
    PRIMARY KEY (project_id, position, event_index),
    FOREIGN KEY (project_id, position) REFERENCES lifecycle_outbox (project_id, position)
) STRICT""",
    """CREATE TABLE IF NOT EXISTS evidence_objects (
    object_id INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256 TEXT NOT NULL UNIQUE %s,
    bytes_len INTEGER NOT NULL CHECK (bytes_len >= 0),
    stored_len INTEGER NOT NULL CHECK (stored_len >= 0),
    codec TEXT NOT NULL CHECK (codec IN ('zstd', 'zlib', 'raw')),
    stored_at INTEGER NOT NULL,
    latest_capture_at INTEGER NOT NULL,
    bundleless_latest_at INTEGER,
    any_host_observed INTEGER NOT NULL CHECK (any_host_observed IN (0, 1)),
    open_bundle_count INTEGER NOT NULL CHECK (open_bundle_count >= 0),
    latest_bundle_close_at INTEGER,
    state_seq INTEGER NOT NULL CHECK (state_seq >= 1)
) STRICT""" % _sha("sha256"),
    """CREATE TABLE IF NOT EXISTS evidence_object_bundles (
    association_id INTEGER PRIMARY KEY AUTOINCREMENT,
    bundle_id TEXT NOT NULL REFERENCES bundles (id),
    object_id INTEGER NOT NULL,
    counted_open INTEGER NOT NULL CHECK (counted_open IN (0, 1)),
    UNIQUE (bundle_id, object_id)
) STRICT""",
    """CREATE TABLE IF NOT EXISTS evidence_bundles (
    bundle_id TEXT NOT NULL PRIMARY KEY REFERENCES bundles (id),
    state_seen TEXT NOT NULL CHECK (state_seen IN ('open', 'closed')),
    closed_at INTEGER,
    follow_up_cursor INTEGER NOT NULL DEFAULT 0 CHECK (follow_up_cursor >= 0),
    CHECK ((state_seen = 'open' AND closed_at IS NULL)
        OR (state_seen = 'closed' AND closed_at IS NOT NULL))
) STRICT""",
    """CREATE TABLE IF NOT EXISTS evidence_captures (
    capture_id INTEGER PRIMARY KEY AUTOINCREMENT,
    object_id INTEGER NOT NULL,
    sha256 TEXT NOT NULL %s,
    source TEXT NOT NULL CHECK (source IN ('snapshot', 'upload', 'host-capture')),
    captured_by TEXT NOT NULL CHECK (captured_by IN ('host-observed', 'seat-supplied')),
    %s,
    bundle_id TEXT REFERENCES bundles (id),
    captured_at INTEGER NOT NULL
) STRICT""" % (_sha("sha256"), _arc("party_", SPECIALS)),
    """CREATE TABLE IF NOT EXISTS evidence_uploads (
    upload_id TEXT NOT NULL PRIMARY KEY,
    %s,
    source TEXT NOT NULL CHECK (source IN ('snapshot', 'upload', 'host-capture')),
    captured_by TEXT NOT NULL CHECK (captured_by IN ('host-observed', 'seat-supplied')),
    declared_sha256 TEXT NOT NULL %s,
    declared_len INTEGER NOT NULL CHECK (declared_len BETWEEN 0 AND 268435456),
    received_len INTEGER NOT NULL CHECK (received_len >= 0 AND received_len <= declared_len),
    last_chunk_offset INTEGER,
    last_chunk_sha256 TEXT %s,
    bundle_id TEXT REFERENCES bundles (id),
    state TEXT NOT NULL CHECK (state IN ('open', 'committed', 'abandoned')),
    started_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    result_captured_by TEXT CHECK (result_captured_by IN ('host-observed', 'seat-supplied')),
    CHECK ((last_chunk_offset IS NULL) = (last_chunk_sha256 IS NULL)),
    CHECK (last_chunk_offset IS NULL OR (last_chunk_offset >= 0 AND last_chunk_offset <= received_len)),
    CHECK ((state = 'committed') = (result_captured_by IS NOT NULL))
) STRICT""" % (_arc("party_", SPECIALS), _sha("declared_sha256"), _sha("last_chunk_sha256", nullable=True)),
    """CREATE TABLE IF NOT EXISTS evidence_retention (
    project_id TEXT NOT NULL PRIMARY KEY REFERENCES projects (id),
    next_seq INTEGER NOT NULL CHECK (next_seq >= 1),
    derive_run_id INTEGER,
    derive_start_seq INTEGER,
    derive_cursor INTEGER NOT NULL DEFAULT 0 CHECK (derive_cursor >= 0),
    derive_finished INTEGER NOT NULL DEFAULT 0 CHECK (derive_finished IN (0, 1)),
    mark_cursor INTEGER NOT NULL DEFAULT 0 CHECK (mark_cursor >= 0),
    sweep_cursor INTEGER NOT NULL DEFAULT 0 CHECK (sweep_cursor >= 0),
    tracker_cursor TEXT NOT NULL DEFAULT '',
    upload_cursor TEXT NOT NULL DEFAULT '',
    unlink_cursor INTEGER NOT NULL DEFAULT 0 CHECK (unlink_cursor >= 0),
    orphan_capture_cursor INTEGER NOT NULL DEFAULT 0 CHECK (orphan_capture_cursor >= 0),
    orphan_association_cursor INTEGER NOT NULL DEFAULT 0 CHECK (orphan_association_cursor >= 0),
    orphan_derive_run INTEGER NOT NULL DEFAULT 0 CHECK (orphan_derive_run >= 0),
    orphan_derive_object INTEGER NOT NULL DEFAULT 0 CHECK (orphan_derive_object >= 0),
    CHECK ((derive_run_id IS NULL) = (derive_start_seq IS NULL))
) STRICT""",
    """CREATE TABLE IF NOT EXISTS evidence_derive (
    run_id INTEGER NOT NULL,
    object_id INTEGER NOT NULL,
    open_count INTEGER NOT NULL CHECK (open_count >= 0),
    latest_close_at INTEGER,
    PRIMARY KEY (run_id, object_id)
) STRICT""",
    """CREATE TABLE IF NOT EXISTS evidence_prune_marks (
    object_id INTEGER PRIMARY KEY,
    sha256 TEXT NOT NULL %s,
    state_seq INTEGER NOT NULL CHECK (state_seq >= 1),
    marked_at INTEGER NOT NULL
) STRICT""" % _sha("sha256"),
    """CREATE TABLE IF NOT EXISTS evidence_pruned (
    pruned_id INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256 TEXT NOT NULL %s,
    bytes_len INTEGER NOT NULL CHECK (bytes_len >= 0),
    pruned_at INTEGER NOT NULL
) STRICT""" % _sha("sha256"),
)

_INDEXES = (
    "CREATE UNIQUE INDEX IF NOT EXISTS liveness_notices_open ON liveness_notices"
    " (project_id, condition_key) WHERE cleared_at IS NULL",
    "CREATE INDEX IF NOT EXISTS xproject_transfers_receiver_state ON xproject_transfers (receiver_project_id, state)",
    "CREATE INDEX IF NOT EXISTS xproject_transfers_pending ON xproject_transfers "
    "(receiver_project_id, admit_seq) WHERE state IN ('held', 'allowed')",
    "CREATE INDEX IF NOT EXISTS verification_requests_bytes ON verification_requests (artifact, content_sha256)",
    "CREATE INDEX IF NOT EXISTS verification_answers_claim ON verification_answers (claim_relay_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS relays_submission_party ON relays"
    " (coalesce(sender_seat_id, sender_special), submission_key)"
    " WHERE submission_key IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS relays_parent ON relays (parent_id)",
    "CREATE INDEX IF NOT EXISTS relays_project_id ON relays (project_id, id)",
    "CREATE INDEX IF NOT EXISTS relays_bundle ON relays (bundle_id)",
    "CREATE INDEX IF NOT EXISTS relays_sender_kind ON relays (sender_seat_id, kind)",
    "CREATE INDEX IF NOT EXISTS recipients_seat ON recipients (seat_id)",
    "CREATE INDEX IF NOT EXISTS recipients_undelivered ON recipients (seat_id)"
    " WHERE role = 'to' AND delivered_at IS NULL AND opened_at IS NULL",
    "CREATE INDEX IF NOT EXISTS recipients_open ON recipients (relay_id)"
    " WHERE role = 'to' AND answered_by IS NULL",
    "CREATE INDEX IF NOT EXISTS xproject_recipients_unopened_to ON xproject_recipients (relay_id)"
    " WHERE role = 'to' AND opened_at IS NULL",
    "CREATE INDEX IF NOT EXISTS foreign_edges_source_target"
    " ON foreign_edges (source_project_id, target_relay_id)",
    "CREATE INDEX IF NOT EXISTS edges_from ON edges (from_relay_id)",
    "CREATE INDEX IF NOT EXISTS edges_target_relay ON edges (target_relay_id)",
    "CREATE INDEX IF NOT EXISTS edges_target_git ON edges (target_repository_id, target_path)",
    "CREATE INDEX IF NOT EXISTS edges_target_path ON edges (target_path)",
    "CREATE INDEX IF NOT EXISTS findings_bundle_status ON findings (bundle_id, status)",
    "CREATE INDEX IF NOT EXISTS findings_raised_in ON findings (raised_in)",
    "CREATE INDEX IF NOT EXISTS findings_resolved_in ON findings (resolved_in)",
    "CREATE INDEX IF NOT EXISTS finding_events_finding ON finding_events (finding_id)",
    "CREATE INDEX IF NOT EXISTS refusals_project ON refusals (project_id, code)",
    "CREATE INDEX IF NOT EXISTS seat_sessions_seat ON seat_sessions (seat_id)",
    "CREATE INDEX IF NOT EXISTS token_counts_bundle ON token_counts (bundle_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS team_instances_open_name ON team_instances"
    " (project_id, name) WHERE closed_at IS NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS seat_occupants_open ON seat_occupants (seat_id)"
    " WHERE ended_at IS NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS seat_sessions_open ON seat_sessions (seat_id)"
    " WHERE ended_at IS NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS seat_sessions_host_open ON seat_sessions"
    " (host, host_session_id) WHERE ended_at IS NULL",
    "CREATE INDEX IF NOT EXISTS repositories_project ON repositories (project_id)",
    "CREATE INDEX IF NOT EXISTS snapshots_relay ON snapshots (relay_id)",
    "CREATE INDEX IF NOT EXISTS snapshots_artifact ON snapshots (artifact, handle)",
    "CREATE INDEX IF NOT EXISTS snapshots_content ON snapshots (content_sha256)",
    # evidence_pointed's probe stops at the first stored row of a digest (slice 2a D3).
    "CREATE INDEX IF NOT EXISTS snapshots_content_bytes ON snapshots (content_sha256)"
    " WHERE has_bytes = 1",
    "CREATE INDEX IF NOT EXISTS evidence_object_bundles_object ON evidence_object_bundles (object_id)",
    "CREATE INDEX IF NOT EXISTS evidence_captures_object ON evidence_captures (object_id)",
)


_TRIGGERS = tuple(
    """CREATE TRIGGER IF NOT EXISTS %s_handle_fixed BEFORE UPDATE OF handle ON %s
WHEN NEW.handle IS NOT OLD.handle
BEGIN SELECT RAISE(ABORT, 'a handle never changes'); END""" % (table, table)
    for table in ("relays", "findings")) + (
    """CREATE TRIGGER IF NOT EXISTS authority_events_fixed BEFORE UPDATE ON authority_events
        BEGIN SELECT RAISE(ABORT, 'authority_events is append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS authority_events_kept BEFORE DELETE ON authority_events
        BEGIN SELECT RAISE(ABORT, 'authority_events is append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS foreign_edges_no_update BEFORE UPDATE ON foreign_edges
BEGIN SELECT RAISE(ABORT, 'foreign edge is immutable'); END""",
    """CREATE TRIGGER IF NOT EXISTS foreign_edges_no_delete BEFORE DELETE ON foreign_edges
BEGIN SELECT RAISE(ABORT, 'foreign edge is immutable'); END""",
    # A closed bundle stays closed (slice 2a D4); setting it once, or to the same value, is allowed.
    """CREATE TRIGGER IF NOT EXISTS bundles_closed_at_fixed BEFORE UPDATE OF closed_at ON bundles
WHEN OLD.closed_at IS NOT NULL AND NEW.closed_at IS NOT OLD.closed_at
BEGIN SELECT RAISE(ABORT, 'a closed bundle stays closed'); END""",
    """CREATE TRIGGER IF NOT EXISTS lifecycle_outbox_fixed BEFORE UPDATE ON lifecycle_outbox
BEGIN SELECT RAISE(ABORT, 'a lifecycle outbox row never changes'); END""",
    """CREATE TRIGGER IF NOT EXISTS lifecycle_outbox_kept BEFORE DELETE ON lifecycle_outbox
BEGIN SELECT RAISE(ABORT, 'a lifecycle outbox row is never deleted'); END""",
    """CREATE TRIGGER IF NOT EXISTS lifecycle_outbox_events_fixed BEFORE UPDATE ON lifecycle_outbox_events
BEGIN SELECT RAISE(ABORT, 'a lifecycle outbox event never changes'); END""",
    """CREATE TRIGGER IF NOT EXISTS lifecycle_outbox_events_kept BEFORE DELETE ON lifecycle_outbox_events
BEGIN SELECT RAISE(ABORT, 'a lifecycle outbox event is never deleted'); END""",
    """CREATE TRIGGER IF NOT EXISTS lifecycle_outbox_events_settlement_only BEFORE INSERT ON lifecycle_outbox_events
WHEN (SELECT subkind FROM lifecycle_outbox WHERE project_id = NEW.project_id AND position = NEW.position)
     NOT IN ('settlement_finished', 'settlement_undone')
BEGIN SELECT RAISE(ABORT, 'only a settlement row has events'); END""",
    """CREATE TRIGGER IF NOT EXISTS lifecycle_outbox_new BEFORE INSERT ON lifecycle_outbox
WHEN EXISTS (SELECT 1 FROM lifecycle_outbox WHERE project_id = NEW.project_id AND position = NEW.position)
     OR EXISTS (SELECT 1 FROM lifecycle_outbox WHERE row_id = NEW.row_id)
BEGIN SELECT RAISE(ABORT, 'a lifecycle outbox row is never replaced'); END""",
    """CREATE TRIGGER IF NOT EXISTS lifecycle_outbox_events_new BEFORE INSERT ON lifecycle_outbox_events
WHEN EXISTS (SELECT 1 FROM lifecycle_outbox_events
             WHERE project_id = NEW.project_id AND position = NEW.position AND event_index = NEW.event_index)
BEGIN SELECT RAISE(ABORT, 'a lifecycle outbox event is never replaced'); END""",
)

_TRIGGERS += (
    """CREATE TRIGGER IF NOT EXISTS verification_requests_consistent_insert
BEFORE INSERT ON verification_requests
WHEN EXISTS (
    SELECT 1 FROM verification_requests v WHERE v.claim_relay_id = NEW.claim_relay_id
    AND (v.request_relay_id IS NOT NEW.request_relay_id
         OR v.kind IS NOT NEW.kind OR v.reviewer_seat_id IS NOT NEW.reviewer_seat_id)
)
BEGIN SELECT RAISE(ABORT, 'verification rows must share request, kind and reviewer'); END""",
    """CREATE TRIGGER IF NOT EXISTS verification_requests_consistent_update
BEFORE UPDATE OF claim_relay_id, request_relay_id, kind, reviewer_seat_id ON verification_requests
WHEN EXISTS (
    SELECT 1 FROM verification_requests v WHERE v.claim_relay_id = NEW.claim_relay_id
    AND v.rowid != OLD.rowid
    AND (v.request_relay_id IS NOT NEW.request_relay_id
         OR v.kind IS NOT NEW.kind OR v.reviewer_seat_id IS NOT NEW.reviewer_seat_id)
)
BEGIN SELECT RAISE(ABORT, 'verification rows must share request, kind and reviewer'); END""",
)


_TRIGGERS += tuple(
    """CREATE TRIGGER IF NOT EXISTS %s_%s BEFORE %s ON %s
BEGIN SELECT RAISE(ABORT, 'permission record is insert-only'); END""" % (table, suffix, event, table)
    for table in ("cross_project_decisions", "cross_project_outcomes")
    for suffix, event in (("fixed", "UPDATE"), ("kept", "DELETE"))
)

_TRIGGERS += (
    """CREATE TRIGGER IF NOT EXISTS xproject_transfers_terminal_fixed BEFORE UPDATE ON xproject_transfers
WHEN OLD.state IN ('delivered', 'denied', 'returned')
BEGIN SELECT RAISE(ABORT, 'terminal transfer is immutable'); END""",
    """CREATE TRIGGER IF NOT EXISTS xproject_deliveries_fixed BEFORE UPDATE ON xproject_deliveries
BEGIN SELECT RAISE(ABORT, 'delivery record is insert-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS xproject_deliveries_kept BEFORE DELETE ON xproject_deliveries
BEGIN SELECT RAISE(ABORT, 'delivery record is insert-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS xproject_events_fixed BEFORE UPDATE ON xproject_events
BEGIN SELECT RAISE(ABORT, 'transfer event is append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS xproject_events_kept BEFORE DELETE ON xproject_events
BEGIN SELECT RAISE(ABORT, 'transfer event is append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS xproject_notices_fixed BEFORE UPDATE ON xproject_notices
BEGIN SELECT RAISE(ABORT, 'notice receipt is append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS xproject_notices_kept BEFORE DELETE ON xproject_notices
BEGIN SELECT RAISE(ABORT, 'notice receipt is append-only'); END""",
)


def ddl_digest():
    """sha256 of every statement that builds the store, in order."""
    return hashlib.sha256(
        "\n".join(_TABLES + _INDEXES + _TRIGGERS).encode("utf-8")).hexdigest()


def require_sqlite(minimum=_MINIMUM):
    found = tuple(sqlite3.sqlite_version_info)
    if found < tuple(minimum):
        raise errors.error_for(
            "E-SQL-VERSION", found=".".join(map(str, found)),
            minimum=".".join(map(str, minimum)))


# The engine opens a store only when every object in it is one the engine builds or
# one of these SQLite tables; an object a newer SQLite adds of its own is refused
# with E-SCHEMA-MISMATCH naming it until an engine release lists it.
_SQLITE_OWNED: frozenset[tuple[str, str, str, str]] = frozenset({
    ("table", "sqlite_sequence", "sqlite_sequence",
     "CREATE TABLE sqlite_sequence(name,seq)"),
    ("table", "sqlite_stat1", "sqlite_stat1",
     "CREATE TABLE sqlite_stat1(tbl,idx,stat)"),
    ("table", "sqlite_stat4", "sqlite_stat4",
     "CREATE TABLE sqlite_stat4(tbl,idx,neq,nlt,ndlt,sample)"),
})


def _catalogue(conn) -> list[tuple[str, str, str, str | None]]:
    rows = conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name")
    catalogue = (tuple(row) for row in rows)
    return [row for row in catalogue if row not in _SQLITE_OWNED]


def init_v3(conn):
    """Create the v3 store in an empty file, in one transaction; open a
    matching store unchanged; refuse anything else and write nothing."""
    require_sqlite()
    conn.execute("BEGIN IMMEDIATE")
    try:
        names = {name for _, name, _, _ in _catalogue(conn)}
        if names:
            _require_matching(conn, names)
            conn.execute("ROLLBACK")
            return
        for statement in _TABLES + _INDEXES + _TRIGGERS:
            conn.execute(statement)
        conn.execute(
            "INSERT INTO schema_version (id, version, ddl_sha256) VALUES (1, ?, ?)",
            (SCHEMA_V3, ddl_digest()))
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _require_matching(conn, names):
    tables = {name for kind, name, _, _ in _catalogue(conn) if kind == "table"}
    row = None
    if "schema_version" in tables:
        row = conn.execute(
            "SELECT version, ddl_sha256 FROM schema_version WHERE id = 1").fetchone()
    if row is None:
        count = len(tables)
        found = "%d table%s and no v3 version record" % (count, "" if count == 1 else "s")
    elif row[0] != SCHEMA_V3:
        found = "v3 schema version %s" % header._display(str(row[0]), 40)
    elif row[1] != ddl_digest():
        found = "v3 schema version %s with other table definitions" % SCHEMA_V3
    else:
        difference = _definition_difference(conn)
        if difference is None:
            return
        found = "v3 schema version %s with %s" % (SCHEMA_V3, difference)
    raise errors.error_for("E-SCHEMA-MISMATCH", found=found)


def _definitions(conn) -> dict[tuple[str, str], tuple[str, str | None]]:
    return {(kind, name): (table, sql) for kind, name, table, sql in _catalogue(conn)}


def _definition_difference(conn):
    """The first way the file's own definitions differ from the ones this
    engine builds (A13), or None; the version record alone is not trusted."""
    expected_conn = sqlite3.connect(":memory:")
    try:
        for statement in _TABLES + _INDEXES + _TRIGGERS:
            expected_conn.execute(statement)
        expected = _definitions(expected_conn)
    finally:
        expected_conn.close()
    found = _definitions(conn)
    for (kind, name) in sorted(set(found) - set(expected)):
        return "an extra %s %s" % (kind, header._display(name, 60))
    for (kind, name) in sorted(set(expected) - set(found)):
        return "no %s %s" % (kind, header._display(name, 60))
    for key in sorted(expected):
        if found[key] != expected[key]:
            return "a changed %s %s" % (key[0], header._display(key[1], 60))
    return None
