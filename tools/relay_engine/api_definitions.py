"""Dependency-neutral immutable definitions for the unsigned discovery API."""
from dataclasses import dataclass
from typing import ClassVar

KIT_VERSION_MAX_BYTES = 32
# ASCII only, so the same length bound applies to bytes and characters.
_KIT_CORE_PART = (r"(?:0|[1-9][0-9]{0,3}|[1-5][0-9]{4}|6[0-4][0-9]{3}|"
                  r"65[0-4][0-9]{2}|655[0-2][0-9]|6553[0-5])")
_KIT_PRERELEASE_ID = r"(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
KIT_VERSION_PATTERN = (
    rf"{_KIT_CORE_PART}\.{_KIT_CORE_PART}\.{_KIT_CORE_PART}"
    rf"(?:-{_KIT_PRERELEASE_ID}(?:\.{_KIT_PRERELEASE_ID})*)?"
)

PROTOCOL = "3.0"
SCHEMA_ID = "urn:adt:api:3.0"
SCHEMA_FORMAT = "adt-api-v1"
MAX_SCHEMA_BYTES = 8388608
MAX_SCHEMA_BASE64_CHARS = 11184812
MAX_CAPABILITIES = 4096
MAX_ARRAY_ITEMS = 16777216
MAX_OPAQUE_ID_BYTES = 256
MAX_JSON_DEPTH = 64
MAX_SAFE_JSON_INTEGER = 2 ** 53 - 1
MAX_UINT64 = 2 ** 64 - 1


@dataclass(frozen=True, slots=True)
class TypeRef:
    name: str


@dataclass(frozen=True, slots=True)
class FieldDef:
    name: str
    type_ref: TypeRef
    optional: bool = False


@dataclass(frozen=True, slots=True)
class Record:
    fields: tuple[FieldDef, ...]


@dataclass(frozen=True, slots=True)
class TaggedUnion:
    tag: str
    arms: tuple[TypeRef, ...]


@dataclass(frozen=True, slots=True)
class LiteralSet:
    values: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class String:
    pattern: str
    min_length: int = 0
    max_length: int | None = None


@dataclass(frozen=True, slots=True)
class Array:
    item: TypeRef
    max_items: int


@dataclass(frozen=True, slots=True)
class Nullable:
    inner: TypeRef


Shape = Record | TaggedUnion | LiteralSet | String | Array | Nullable


@dataclass(frozen=True, slots=True)
class Utf8MaxBytes:
    type_ref: TypeRef
    limit: int
    kind: ClassVar[str] = "utf8_max_bytes"


@dataclass(frozen=True, slots=True)
class CanonicalUInt64:
    type_ref: TypeRef
    kind: ClassVar[str] = "canonical_uint64"


@dataclass(frozen=True, slots=True)
class CanonicalBase64:
    type_ref: TypeRef
    max_decoded: int
    kind: ClassVar[str] = "canonical_base64"


@dataclass(frozen=True, slots=True)
class SortedUnique:
    array_ref: TypeRef
    key: str = "operation"
    kind: ClassVar[str] = "sorted_unique"


@dataclass(frozen=True, slots=True)
class ProtocolWindowV1:
    type_ref: TypeRef
    min_field: str = "min"
    max_field: str = "max"
    relation: str = "same_major_and_ordered"
    kind: ClassVar[str] = "protocol_window_v1"


@dataclass(frozen=True, slots=True)
class SchemaPayloadV1:
    type_ref: TypeRef
    encoding_field: str = "schema_encoding"
    bytes_field: str = "schema_bytes_base64"
    count_field: str = "schema_byte_count"
    digest_field: str = "schema_digest"
    encoding: str = "base64"
    digest_algorithm: str = "sha256"
    max_decoded_bytes: int = MAX_SCHEMA_BYTES
    kind: ClassVar[str] = "schema_payload_v1"


@dataclass(frozen=True, slots=True)
class NegotiatedSchemaV1:
    result_ref: TypeRef
    operation: str = "protocol.schema"
    protocol_field: str = "protocol"
    digest_field: str = "schema_digest"
    context_kind: str = "schema_reply"
    protocol_slot: str = "negotiated_protocol"
    digest_slot: str = "negotiated_schema_digest"
    kind: ClassVar[str] = "negotiated_schema_v1"


RuleDescriptor = (Utf8MaxBytes | CanonicalUInt64 | CanonicalBase64 | SortedUnique
                  | ProtocolWindowV1 | SchemaPayloadV1 | NegotiatedSchemaV1)


@dataclass(frozen=True, slots=True)
class TypeDef:
    name: str
    shape: Shape
    rules: tuple[RuleDescriptor, ...] = ()


@dataclass(frozen=True, slots=True)
class OperationDef:
    name: str
    request_ref: TypeRef
    result_ref: TypeRef
    error_ref: TypeRef
    principal: str
    effect: str
    retry: str
    browser_get: str
    rules: tuple[RuleDescriptor, ...] = ()


@dataclass(frozen=True, slots=True)
class ErrorBranchDef:
    cause_kind: str
    remedy: str


@dataclass(frozen=True, slots=True)
class ErrorVariantDef:
    code: str
    api_class: str
    cause_ref: TypeRef
    branches: tuple[ErrorBranchDef, ...]


@dataclass(frozen=True, slots=True)
class ClosedErrorDefinitions:
    types: tuple[TypeDef, ...]
    variants: tuple[ErrorVariantDef, ...]


@dataclass(frozen=True, slots=True)
class DefinitionGraph:
    types: tuple[TypeDef, ...]
    operations: tuple[OperationDef, ...]
    error_ref: TypeRef


def discovery_definitions() -> DefinitionGraph:
    """Return the complete core type graph, with its central catalog reference."""
    component = (r"(?:0|[1-9][0-9]{0,3}|[1-5][0-9]{4}|6[0-4][0-9]{3}|"
                 r"65[0-4][0-9]{2}|655[0-2][0-9]|6553[0-5])")
    types = (
        TypeDef("UInt64", String(r"(?:0|[1-9][0-9]{0,19})", 1, 20),
                (CanonicalUInt64(TypeRef("UInt64")),)),
        TypeDef("RequestId", String(r"[1-9][0-9]{0,19}", 1, 20),
                (CanonicalUInt64(TypeRef("RequestId")),)),
        TypeDef("OpaqueId", String(r"[^\x00]+", 1, 256),
                (Utf8MaxBytes(TypeRef("OpaqueId"), MAX_OPAQUE_ID_BYTES),)),
        TypeDef("Digest", String(r"[0-9a-f]{64}", 64, 64)),
        TypeDef("ProtocolVersion", String(component + r"\." + component, 3, 11)),
        TypeDef("EngineVersion", String(KIT_VERSION_PATTERN, 5, KIT_VERSION_MAX_BYTES)),
        TypeDef("OperationName", String(r"[a-z][a-z0-9.\-]{0,95}", 1, 96)),
        TypeDef("CanonicalSchemaBase64", String(
            r"(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?",
            0, MAX_SCHEMA_BASE64_CHARS), (CanonicalBase64(TypeRef("CanonicalSchemaBase64"), MAX_SCHEMA_BYTES),)),
        TypeDef("ProtocolWindow", Record((
            FieldDef("min", TypeRef("ProtocolVersion")),
            FieldDef("max", TypeRef("ProtocolVersion")),
        )), (ProtocolWindowV1(TypeRef("ProtocolWindow")),)),
        TypeDef("Capability", Record((FieldDef("operation", TypeRef("OperationName")),))),
        TypeDef("Capabilities", Array(TypeRef("Capability"), MAX_CAPABILITIES),
                (SortedUnique(TypeRef("Capabilities")),)),
        TypeDef("AcceptedOlderKind", LiteralSet(("accepted_older",))),
        TypeDef("UpdateClientRemedy", LiteralSet(("update_client",))),
        TypeDef("AcceptedOlderNotice", Record((
            FieldDef("kind", TypeRef("AcceptedOlderKind")),
            FieldDef("negotiated", TypeRef("ProtocolVersion")),
            FieldDef("newest", TypeRef("ProtocolVersion")),
            FieldDef("remedy", TypeRef("UpdateClientRemedy")),
        ))),
        TypeDef("DeprecationNotice", Nullable(TypeRef("AcceptedOlderNotice"))),
        TypeDef("StoreKind", LiteralSet(("production", "isolated"))),
        TypeDef("SchemaEncoding", LiteralSet(("base64",))),
        TypeDef("ConnectArgs", Record((
            FieldDef("supported", TypeRef("ProtocolWindow")),
            FieldDef("required_build_id", TypeRef("Digest"), True),
            FieldDef("required_schema_digest", TypeRef("Digest"), True),
        ))),
        TypeDef("ConnectResult", Record((
            FieldDef("protocol", TypeRef("ProtocolVersion")),
            FieldDef("engine_version", TypeRef("EngineVersion")),
            FieldDef("build_id", TypeRef("Digest")),
            FieldDef("schema_digest", TypeRef("Digest")),
            FieldDef("store_id", TypeRef("OpaqueId")),
            FieldDef("store_kind", TypeRef("StoreKind")),
            FieldDef("runtime_instance_id", TypeRef("OpaqueId")),
            FieldDef("supported", TypeRef("ProtocolWindow")),
            FieldDef("capabilities", TypeRef("Capabilities")),
            FieldDef("deprecation", TypeRef("DeprecationNotice")),
        ))),
        TypeDef("SchemaArgs", Record(())),
        TypeDef("SchemaResult", Record((
            FieldDef("protocol", TypeRef("ProtocolVersion")),
            FieldDef("schema_digest", TypeRef("Digest")),
            FieldDef("schema_encoding", TypeRef("SchemaEncoding")),
            FieldDef("schema_byte_count", TypeRef("UInt64")),
            FieldDef("schema_bytes_base64", TypeRef("CanonicalSchemaBase64")),
        )), (SchemaPayloadV1(TypeRef("SchemaResult")),)),
    )
    operations = (
        OperationDef("protocol.connect", TypeRef("ConnectArgs"), TypeRef("ConnectResult"),
                     TypeRef("ApiError"), "unsigned", "connection_metadata", "read_repeat", "connect"),
        OperationDef("protocol.schema", TypeRef("SchemaArgs"), TypeRef("SchemaResult"),
                     TypeRef("ApiError"), "unsigned", "pure_observation", "read_repeat", "schema",
                     (NegotiatedSchemaV1(TypeRef("SchemaResult")),)),
    )
    return DefinitionGraph(types, operations, TypeRef("ApiError"))


def delivery_definitions() -> DefinitionGraph:
    def record(name, required, optional=()):
        return TypeDef(name, Record(
            tuple(FieldDef(key, TypeRef(ref)) for key, ref in required)
            + tuple(FieldDef(key, TypeRef(ref), optional=True) for key, ref in optional)))

    types = (
        TypeDef('DeliveryTimeoutMs', String(r'(?:0|[1-9][0-9]{0,2}|[1-4][0-9]{3}|5000)', 1, 4)),
        TypeDef('DeliveryLimit', String(r'(?:[1-9]|[1-9][0-9]|100)', 1, 3)),
        TypeDef('Flag', LiteralSet(('false', 'true'))),
        TypeDef('DeliveryClaimed', LiteralSet(('true',))),
        TypeDef('DeliveryHolderKind', LiteralSet(('doorbell', 'drain', 'list'))),
        TypeDef('DeliveryListHolderKind', LiteralSet(('drain', 'list'))),
        TypeDef('DeliverySender', Nullable(TypeRef('OpaqueId'))),
        TypeDef('DeliveryCountOrNull', Nullable(TypeRef('UInt64'))),
        record('DeliveryRow', (('relay_id', 'OpaqueId'), ('sender', 'DeliverySender'),
                               ('subject', 'Utf8'), ('reoffer', 'Flag')),
               (('source_project', 'OpaqueId'),)),
        TypeDef('DeliveryRows', Array(TypeRef('DeliveryRow'), 100)),
        record('DeliveryWaitArgs', (('instance_id', 'OpaqueId'), ('timeout_ms', 'DeliveryTimeoutMs')),
               (('limit', 'DeliveryLimit'), ('after_handle', 'UInt64'))),
        record('DeliveryWaitResult', (('rows', 'DeliveryRows'), ('more', 'UInt64'),
                                      ('newest_handle', 'DeliveryCountOrNull'),
                                      ('held', 'DeliveryCountOrNull')),
               (('foreign_more', 'Flag'),)),
        record('DeliveryClaimArgs', (('relay_id', 'OpaqueId'), ('holder_id', 'OpaqueId'),
                                     ('holder_kind', 'DeliveryHolderKind'))),
        record('DeliveryClaimResult', (('claimed', 'DeliveryClaimed'),)),
        record('DeliveryListArgs', (('claim', 'Flag'),),
               (('holder_id', 'OpaqueId'), ('holder_kind', 'DeliveryListHolderKind'),
                ('limit', 'DeliveryLimit'))),
        record('DeliveryListResult', (('rows', 'DeliveryRows'), ('more', 'UInt64')),
               (('foreign_more', 'Flag'),)),
        TypeDef('DeliveryOutcome', LiteralSet(('first', 'reoffer', 'repeat', 'stale'))),
        record('DeliveryAcknowledgeArgs', (('relay_id', 'OpaqueId'), ('holder_id', 'OpaqueId'))),
        record('DeliveryAcknowledgeResult', (('outcome', 'DeliveryOutcome'),)),
        TypeDef('DoorbellState', LiteralSet(('armed', 'off', 'unavailable'))),
        TypeDef('DoorbellReason', LiteralSet((
            'backlog', 'monitor-tool', 'new-conversation', 'project-closed', 'replaced',
            'session-not-current', 'stood-down', 'version-refused', 'window-gone',
        ))),
        record('DoorbellReportArgs', (('state', 'DoorbellState'), ('instance_id', 'OpaqueId')),
               (('reason', 'DoorbellReason'),)),
        record('DoorbellReportResult', (('doorbell_at', 'UInt64'),)),
        TypeDef('SessionOpenState', LiteralSet(('closed', 'open', 'unknown-session'))),
        record('SessionIsOpenArgs', (('project_id', 'OpaqueId'), ('session_id', 'OpaqueId'),
                                     ('generation', 'UInt64'))),
        record('SessionIsOpenResult', (('state', 'SessionOpenState'),)),
    )
    operations = tuple(
        OperationDef(name, TypeRef(args), TypeRef(result), TypeRef('ApiError'),
                     'seat_session', 'delivery_state', 'read_repeat', 'none')
        for name, args, result in (
            ('delivery.claim', 'DeliveryClaimArgs', 'DeliveryClaimResult'),
            ('delivery.list', 'DeliveryListArgs', 'DeliveryListResult'),
            ('delivery.wait', 'DeliveryWaitArgs', 'DeliveryWaitResult'),
        ))
    operations += (
        OperationDef('delivery.acknowledge', TypeRef('DeliveryAcknowledgeArgs'),
                     TypeRef('DeliveryAcknowledgeResult'), TypeRef('ApiError'),
                     'seat_session', 'delivery_mark', 'read_repeat', 'none'),
        OperationDef('session.doorbell-state', TypeRef('DoorbellReportArgs'),
                     TypeRef('DoorbellReportResult'), TypeRef('ApiError'),
                     'seat_session', 'session_write', 'read_repeat', 'none'),
        OperationDef('session.is-open', TypeRef('SessionIsOpenArgs'),
                     TypeRef('SessionIsOpenResult'), TypeRef('ApiError'),
                     'unsigned', 'pure_observation', 'read_repeat', 'none'),
    )
    return DefinitionGraph(types, operations, TypeRef('ApiError'))


def platform_definitions(*, include_open_at: bool = False) -> DefinitionGraph:
    """Native Platform definitions without runtime imports. Open-at requires the Queue's ItemId."""
    base = discovery_definitions()
    def record(name, fields, optional=()):
        return TypeDef(name, Record(
            tuple(FieldDef(field, TypeRef(ref)) for field, ref in fields)
            + tuple(FieldDef(field, TypeRef(ref), optional=True) for field, ref in optional)))
    credentials = (('key_id', 'KeyId'), ('key_secret', 'KeySecret'))
    identity = tuple((key, 'OpaqueId') for key in
                     ('project_id', 'team_instance_id', 'seat_id', 'occupant_id', 'session_id'))
    identity += (('generation', 'UInt64'), ('signed_in_at', 'UInt64'))
    types = (
        TypeDef('Utf8', String(r'[^\x00]*', 0, 4096)),
        TypeDef('DraftBase64', String(
            r'(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?', 4, 174764),
            (CanonicalBase64(TypeRef('DraftBase64'), 131072),)),
        TypeDef('SubmissionKey', String(r'[^\x00]*', 1, 256),
            (Utf8MaxBytes(TypeRef('SubmissionKey'), 256),)),
        record('SubmitArgs', (('draft_base64', 'DraftBase64'), ('submission_key', 'SubmissionKey'))),
        TypeDef('SlipLiveKind', LiteralSet(('live',))),
        TypeDef('SlipNoneKind', LiteralSet(('none',))),
        TypeDef('SlipUnreadKind', LiteralSet(('unread',))),
        TypeDef('SlipNoneReason', LiteralSet((
            "no single TO seat in the sender's project",
            "the one TO seat is not an Implementer in the sender's project",
            'the lineage evidence failed',
            'the issuer has no open principal',
            'a pair grant has no open delegation',
            'the repository is not in the project',
            'a restore hold refused it',
            'not-reported',
        ))),
        TypeDef('SlipLineageCode', LiteralSet(('not-issuer', 'lineage-long', 'lineage-incomplete'))),
        record('SlipLive', (('kind', 'SlipLiveKind'), ('slip_id', 'OpaqueId'), ('handle', 'UInt64'))),
        TypeDef('SlipNone', Record((
            FieldDef('kind', TypeRef('SlipNoneKind')),
            FieldDef('reason', TypeRef('SlipNoneReason')),
            FieldDef('code', TypeRef('SlipLineageCode'), optional=True),
        ))),
        record('SlipUnread', (('kind', 'SlipUnreadKind'),)),
        TypeDef('SlipOutcome', TaggedUnion('kind', tuple(
            TypeRef(name) for name in ('SlipLive', 'SlipNone', 'SlipUnread')))),
        TypeDef('SubmitResult', Record((
            FieldDef('relay_id', TypeRef('OpaqueId')),
            FieldDef('handle', TypeRef('UInt64')),
            FieldDef('created_at', TypeRef('UInt64')),
            FieldDef('slip', TypeRef('SlipOutcome'), optional=True),
        ))),
        TypeDef('KeyId', String(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', 36, 36)),
        TypeDef('KeySecret', String(r'[A-Za-z0-9_-]{43}', 43, 43)),
        TypeDef('SessionHost', LiteralSet(('claude-code', 'codex', 'frank', 'other'))),
        TypeDef('SessionReceipt', LiteralSet(('original', 'replayed'))),
        TypeDef('SessionState', LiteralSet(('open', 'ended'))),
        TypeDef('SessionEndReason', LiteralSet(('new-conversation', 'operator', 'switch', 'window-gone'))),
        record('SeatIdentifyArgs', credentials),
        record('SeatIdentifyResult', (('seat_id', 'OpaqueId'), ('seat_address', 'OpaqueId'),
                                     ('project_id', 'OpaqueId'))),
        record('SessionSignInArgs', credentials + (('host', 'SessionHost'),
               ('host_session_id', 'OpaqueId'), ('operation_key', 'OpaqueId'))),
        record('SessionSignInResult', identity + (('receipt', 'SessionReceipt'),
                                                ('session_state', 'SessionState'))),
        record('SessionResumeArgs', credentials + (('session_id', 'OpaqueId'),)),
        record('SessionResumeResult', identity),
        record('SessionEndArgs', credentials + (('session_id', 'OpaqueId'), ('operation_key', 'OpaqueId')),
               optional=(('reason', 'SessionEndReason'),)),
        record('SessionEndResult', (('session_id', 'OpaqueId'), ('ended_at', 'UInt64'),
                                    ('receipt', 'SessionReceipt'))),
    )
    operations = tuple(OperationDef(name, TypeRef(args), TypeRef(result), TypeRef('ApiError'),
        'seat_key', effect, retry, 'none') for name, args, result, effect, retry in (
        ('seat.identify', 'SeatIdentifyArgs', 'SeatIdentifyResult', 'pure_observation', 'read_repeat'),
        ('session.sign-in', 'SessionSignInArgs', 'SessionSignInResult', 'session_write', 'operation_key'),
        ('session.resume', 'SessionResumeArgs', 'SessionResumeResult', 'connection_binding', 'read_repeat'),
        ('session.end', 'SessionEndArgs', 'SessionEndResult', 'session_write', 'operation_key')))
    if include_open_at:
        types += (record('ConsoleOpenAtArgs', (('item_id', 'ItemId'),)),
                  record('ConsoleOpenAtResult', (('path', 'Utf8'),)))
        operations += (OperationDef('console.open-at', TypeRef('ConsoleOpenAtArgs'), TypeRef('ConsoleOpenAtResult'),
                                    TypeRef('ApiError'), 'unsigned', 'session_write', 'none', 'none'),)
    delivery = delivery_definitions()
    submit = OperationDef('relay.submit', TypeRef('SubmitArgs'), TypeRef('SubmitResult'), TypeRef('ApiError'),
                          'seat_session', 'relay_admission', 'submission_key', 'none')
    return DefinitionGraph(base.types + types + delivery.types,
                          base.operations + operations + (submit,) + delivery.operations,
                          base.error_ref)


ENGINE_PROJECT_STOP_RESULTS = ('stopped', 'already_stopped', 'not_recorded', 'not_known')
ENGINE_PROJECT_START_RESULTS = ('started', 'not_stopped', 'started_not_served', 'still_stopped', 'not_known')


def lifecycle_definitions() -> DefinitionGraph:
    ref = TypeRef

    def record(name, pairs):
        return TypeDef(name, Record(tuple(FieldDef(key, ref(node)) for key, node in pairs)))

    types = (
        TypeDef('EngineStatusState', LiteralSet(('running',))),
        TypeDef('EngineHeldCause', LiteralSet((
            'store_job_open', 'catalogue_unopenable', 'catalogue_faulted', 'start_fault', 'ingest_fault'))),
        TypeDef('EngineHeldCauses', Array(ref('EngineHeldCause'), 5)),
        TypeDef('EngineStatusText', String(r'(?:[^\x00]|\x00)*', 0, 262144)),
        TypeDef('EngineStatusTextOrNull', Nullable(ref('EngineStatusText'))),
        TypeDef('EngineStatusHolderOrNull', Nullable(ref('EngineStatusHolder'))),
        TypeDef('EngineHolderKind', LiteralSet(('engine', 'command', 'unnamed'))),
        TypeDef('EngineHolderPidOrNull', Nullable(ref('UInt64'))),
        record('EngineStatusHolder', (('kind', 'EngineHolderKind'), ('name', 'EngineStatusTextOrNull'),
                                      ('pid', 'EngineHolderPidOrNull'))),
        TypeDef('EngineProjectState', LiteralSet(('served', 'stopped', 'not_served_yet'))),
        record('EngineProjectStatus', (('project_id', 'OpaqueId'), ('name', 'EngineStatusText'),
                                       ('state', 'EngineProjectState'),
                                       ('stopped_since', 'EngineStatusTextOrNull'))),
        TypeDef('EngineProjectStatuses', Array(ref('EngineProjectStatus'), 4096)),
        record('EngineStatusResult', (('state', 'EngineStatusState'), ('pid', 'UInt64'),
                                      ('held_causes', 'EngineHeldCauses'),
                                      ('stopped_at', 'EngineStatusTextOrNull'),
                                      ('stopped_by', 'EngineStatusTextOrNull'),
                                      ('holder', 'EngineStatusHolderOrNull'),
                                      ('projects', 'EngineProjectStatuses'))),
        TypeDef('EngineStopping', LiteralSet(('stopping',))),
        TypeDef('EngineProjectStopValue', LiteralSet(ENGINE_PROJECT_STOP_RESULTS)),
        TypeDef('EngineProjectStartValue', LiteralSet(ENGINE_PROJECT_START_RESULTS)),
        record('EngineStopResult', (('result', 'EngineStopping'),)),
        record('EngineProjectArgs', (('project_id', 'OpaqueId'),)),
        record('EngineProjectStopResult', (('result', 'EngineProjectStopValue'),)),
        record('EngineProjectStartResult', (('result', 'EngineProjectStartValue'),)),
    )
    error = ref('ApiError')
    operations = (
        OperationDef('engine.status', ref('SchemaArgs'), ref('EngineStatusResult'), error,
                     'unsigned', 'pure_observation', 'read_repeat', 'none'),
        *(OperationDef(name, ref(args), ref(result), error, 'operator', 'operator_confirmed_act',
                       'none', 'none') for name, args, result in (
            ('engine.stop', 'SchemaArgs', 'EngineStopResult'),
            ('engine.project-stop', 'EngineProjectArgs', 'EngineProjectStopResult'),
            ('engine.project-start', 'EngineProjectArgs', 'EngineProjectStartResult'),
        )),
    )
    return DefinitionGraph(types, operations, error)
