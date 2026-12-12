"""The discovery graph must be closed, immutable and dependency-neutral."""
import ast
from dataclasses import FrozenInstanceError, fields, is_dataclass
from pathlib import Path
import sys
import unittest

import relay_engine.api_definitions as d


def slice_b_rules_graph():
    from dataclasses import replace
    graph = d.discovery_definitions()
    return replace(graph, types=graph.types + (
        d.TypeDef('DraftBase64', d.String(
            r'(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?', 0, 174764),
            (d.CanonicalBase64(d.TypeRef('DraftBase64'), 131072),)),
        d.TypeDef('SubmissionKey', d.String(r'[^\x00]*', 1, 256),
            (d.Utf8MaxBytes(d.TypeRef('SubmissionKey'), 256),)),
    ))


class TestSliceBRules(unittest.TestCase):
    def test_operator_and_service_principals_compile(self):
        from dataclasses import replace
        from relay_engine import api_registry as r
        graph = d.discovery_definitions()
        for kind in ('operator', 'service'):
            op = replace(graph.operations[0], name='test.principal', principal=kind,
                         browser_get='none')
            try:
                compiled = self.compile(replace(graph, operations=(op,)))
            except r.RegistryCompileError as exc:
                self.fail(f'{kind} principal refused: {exc.reason}')
            self.assertEqual(compiled.operation('test.principal').principal, kind)
        with self.assertRaises(r.RegistryCompileError):
            self.compile(replace(graph, operations=(replace(op, principal='unknown'),)))

    def test_delivery_operations_metadata(self):
        from relay_engine.api_platform import build_platform
        registry = build_platform().registry
        for name in ('delivery.wait', 'delivery.claim', 'delivery.list'):
            with self.subTest(name=name):
                op = registry.operation(name)
                self.assertIsNotNone(op)
                self.assertEqual((op.principal, op.effect, op.retry, op.browser_get),
                                 ('seat_session', 'delivery_state', 'read_repeat', 'none'))
        for name, effect in (('delivery.acknowledge', 'delivery_mark'),
                             ('session.doorbell-state', 'session_write')):
            with self.subTest(name=name):
                op = registry.operation(name)
                self.assertIsNotNone(op)
                self.assertEqual((op.principal, op.effect, op.retry, op.browser_get),
                                 ('seat_session', effect, 'read_repeat', 'none'))

    def test_session_is_open_metadata(self):
        from relay_engine.api_platform import build_platform
        op = build_platform().registry.operation('session.is-open')
        self.assertIsNotNone(op)
        self.assertEqual((op.principal, op.effect, op.retry, op.browser_get),
                         ('unsigned', 'pure_observation', 'read_repeat', 'none'))

    def test_identify_metadata(self):
        from relay_engine.api_platform import build_platform
        op = build_platform().registry.operation('seat.identify')
        self.assertIsNotNone(op)
        self.assertEqual((op.principal, op.effect, op.retry, op.browser_get),
                         ('seat_key', 'pure_observation', 'read_repeat', 'none'))


    def test_platform_defines_utf8(self):
        from dataclasses import replace
        from relay_engine import api_platform, api_compose, api_registry as r, api_protocol as p
        from relay_engine import api_schema, api_wire, errors
        platform = api_platform.platform_component()
        node = api_platform.build_platform().registry.types['Utf8']
        self.assertEqual(node, d.TypeDef('Utf8', d.String(r'[^\x00]*', 0, 4096)))
        op = d.OperationDef('test.utf8', d.TypeRef('Utf8Args'), d.TypeRef('Utf8Args'),
            d.TypeRef('ApiError'), 'unsigned', 'pure_observation', 'read_repeat', 'none')
        graph = d.DefinitionGraph((d.TypeDef('Utf8Args', d.Record((d.FieldDef('text', d.TypeRef('Utf8')),))),),
                                  (op,), d.TypeRef('ApiError'))
        other = api_compose.ApiComponent('other', graph, {'test.utf8': lambda args, principal, port: args},
                                         lambda ctx: object())
        for components in ((platform, other), (other, platform)):
            composition = api_compose.compose_components(components)
            registry = r.compile_registry(composition.definitions, composition.handlers, (errors.api_error_catalog(),))
            runtime = p.RuntimeContext('store', 'isolated', 'runtime', '3.0.0', 'a' * 64,
                                       True, {'3.0': api_schema.export_schema(registry, '3.0')})
            ports = {'test.utf8': object()}
            state = p.dispatch_api(p.initial_connection_state(), api_wire.ApiRequest('1', 'protocol.connect',
                {'supported': {'min': '3.0', 'max': '3.0'}}), runtime, registry, ports).state
            for number, (value, valid) in enumerate((('', True), ('a', True), ('€' * 4096, True),
                                                    ('a' * 4097, False), ('a\x00b', False)), 2):
                with self.subTest(order=components[0].owner, length=len(value)):
                    result = p.dispatch_api(state, api_wire.ApiRequest(str(number), 'test.utf8', {'text': value}),
                                            runtime, registry, ports)
                    state = result.state
                    if valid:
                        self.assertEqual(result.response['result'], {'text': value})
                    else:
                        self.assertEqual(result.response['error']['cause']['kind'], 'invalid_args')
        without = replace(platform, definitions=replace(platform.definitions,
            types=tuple(t for t in platform.definitions.types if t.name != 'Utf8')))
        composition = api_compose.compose_components((without, other))
        with self.assertRaises(r.RegistryCompileError) as caught:
            r.compile_registry(composition.definitions, composition.handlers, (errors.api_error_catalog(),))
        self.assertEqual(caught.exception.reason, 'dangling_ref')
        duplicate = replace(other, definitions=replace(graph, types=graph.types + (node,)))
        with self.assertRaises(api_compose.CompositionError) as caught:
            api_compose.compose_components((platform, duplicate))
        self.assertEqual(caught.exception.reason, 'duplicate_type')

    def compile(self, graph=None):
        from relay_engine import api_registry as r, errors
        graph = slice_b_rules_graph() if graph is None else graph
        return r.compile_registry(graph, {op.name: lambda *a: None for op in graph.operations},
                                  (errors.api_error_catalog(),))

    def test_array_items_bound(self):
        from dataclasses import replace
        import json
        from relay_engine import api_registry as r, api_schema, api_wire

        graph = d.discovery_definitions()
        bound = api_wire.MAX_API_FRAME
        ref = d.TypeRef('FrameSizedArray')
        items = d.TypeDef(ref.name, d.Array(d.TypeRef('Capability'), bound))
        compiled = self.compile(replace(graph, types=graph.types + (items,)))
        self.assertEqual(d.MAX_ARRAY_ITEMS, bound)
        self.assertEqual(compiled.types[ref.name].shape.max_items, bound)
        too_large = replace(items, shape=replace(items.shape, max_items=bound + 1))
        with self.assertRaises(r.RegistryCompileError) as caught:
            self.compile(replace(graph, types=graph.types + (too_large,)))
        self.assertEqual(caught.exception.reason, 'invalid_definition')

        caps = d.TypeRef('Capabilities')
        schema = json.loads(api_schema.export_schema(compiled, d.PROTOCOL).canonical_bytes)
        self.assertEqual(schema['$defs'][caps.name]['maxItems'], 4096)
        extra = r.validate_type(compiled, caps, [{'operation': 'protocol.connect'}] * 4097)
        self.assertEqual(extra, r.ValidationFailure('array', ()))

    def test_draft_base64_rule_bounds(self):
        import base64
        from relay_engine import api_registry as r
        compiled = self.compile()
        for count in (0, 1, 131072, 131073):
            with self.subTest(count=count):
                value = base64.b64encode(b'\x00' * count).decode()
                result = r.validate_type(compiled, d.TypeRef('DraftBase64'), value)
                if count in (1, 131072):
                    self.assertNotIsInstance(result, r.ValidationFailure)
                else:
                    self.assertIsInstance(result, r.ValidationFailure)
                    self.assertEqual(result.rule, 'canonical_base64')

    def test_draft_base64_rejects_noncanonical(self):
        from relay_engine import api_registry as r
        compiled = self.compile()
        for value in ('AA==\n', ' AA==', '-w==', '_w==', 'AA', 'AA===', 'AB=='):
            with self.subTest(value=value):
                self.assertIsInstance(r.validate_type(compiled, d.TypeRef('DraftBase64'), value),
                                      r.ValidationFailure)

    def test_relay_body_base64_rule_bounds(self):
        import base64
        from dataclasses import replace
        from relay_engine import api_registry as r
        graph = d.discovery_definitions()
        ref = d.TypeRef('RelayBodyBase64')
        body = d.TypeDef(ref.name, d.String('.*'),
                         (d.CanonicalBase64(ref, 8388608),))
        compiled = self.compile(replace(graph, types=graph.types + (body,)))
        for count in (0, 1, 8388608, 8388609):
            with self.subTest(count=count):
                value = base64.b64encode(b'\x00' * count).decode('ascii')
                result = r.validate_type(compiled, ref, value)
                if count <= 8388608:
                    self.assertNotIsInstance(result, r.ValidationFailure)
                else:
                    self.assertIsInstance(result, r.ValidationFailure)
                    self.assertEqual(result.rule, 'canonical_base64')
        for value in ('AA==\n', '-w==', 'AB=='):
            with self.subTest(value=value):
                result = r.validate_type(compiled, ref, value)
                self.assertIsInstance(result, r.ValidationFailure)
                self.assertEqual(result.rule, 'canonical_base64')

    def test_relay_open_metadata_accepted(self):
        from dataclasses import replace
        from relay_engine import api_registry as r
        graph = d.discovery_definitions()
        op = replace(graph.operations[0], name='test.read', effect='relay_open',
                     principal='seat_session', retry='read_repeat',
                     browser_get='none', rules=())
        graph = replace(graph, operations=(op,))
        self.assertEqual(self.compile(graph).operation(op.name), op)
        with self.assertRaises(r.RegistryCompileError):
            self.compile(replace(graph, operations=(replace(op, effect='unknown_effect'),)))

    def test_canonical_base64_instances_are_closed(self):
        from dataclasses import replace
        from relay_engine import api_registry as r
        for name, bound in (('ThirdBase64', 131072), ('DraftBase64', 8388608),
                            ('CanonicalSchemaBase64', 131072)):
            graph = d.discovery_definitions()
            node = d.TypeDef(name, d.String('.*'), (d.CanonicalBase64(d.TypeRef(name), bound),))
            graph = replace(graph, types=tuple(t for t in graph.types if t.name != name) + (node,))
            with self.subTest(name=name), self.assertRaises(r.RegistryCompileError) as caught:
                self.compile(graph)
            self.assertEqual(caught.exception.reason, 'invalid_rule')

    def test_submission_key_utf8_bound(self):
        from relay_engine import api_registry as r
        compiled = self.compile()
        for value, valid in (('é' * 128, True), ('é' * 128 + 'a', False), ('a\x00b', False)):
            with self.subTest(length=len(value.encode())):
                result = r.validate_type(compiled, d.TypeRef('SubmissionKey'), value)
                self.assertEqual(not isinstance(result, r.ValidationFailure), valid)

    def test_utf8_max_bytes_instances_are_closed(self):
        from dataclasses import replace
        from relay_engine import api_registry as r
        graph = d.discovery_definitions()
        graph = replace(graph, types=graph.types + (d.TypeDef('ThirdId', d.String('.*'),
                        (d.Utf8MaxBytes(d.TypeRef('ThirdId'), 256),)),))
        with self.assertRaises(r.RegistryCompileError) as caught:
            self.compile(graph)
        self.assertEqual(caught.exception.reason, 'invalid_rule')

    def test_relay_admission_metadata_accepted(self):
        from dataclasses import replace
        from relay_engine import api_registry as r
        graph = slice_b_rules_graph()
        op = replace(graph.operations[0], name='test.submit', effect='relay_admission',
                     retry='submission_key', browser_get='none', rules=())
        graph = replace(graph, operations=(op,))
        self.assertEqual(self.compile(graph).operation('test.submit'), op)
        with self.assertRaises(r.RegistryCompileError):
            self.compile(replace(graph, operations=(replace(op, effect='unknown_effect'),)))


class TestDefinitions(unittest.TestCase):
    def test_descriptors_are_frozen_and_closed(self):
        # A mutable graph could change the advertised contract after compilation.
        expected = {
            d.TypeRef: ('name',),
            d.TypeDef: ('name', 'shape', 'rules'),
            d.OperationDef: ('name', 'request_ref', 'result_ref', 'error_ref',
                             'principal', 'effect', 'retry', 'browser_get', 'rules'),
            d.ErrorBranchDef: ('cause_kind', 'remedy'),
            d.ErrorVariantDef: ('code', 'api_class', 'cause_ref', 'branches'),
            d.ClosedErrorDefinitions: ('types', 'variants'),
            d.DefinitionGraph: ('types', 'operations', 'error_ref'),
        }
        for cls, names in expected.items():
            with self.subTest(descriptor=cls.__name__):
                self.assertEqual(tuple(f.name for f in fields(cls)), names)
        graph = d.discovery_definitions()
        def visit(value):
            if is_dataclass(value):
                first = fields(value)[0].name
                with self.assertRaises(FrozenInstanceError):
                    setattr(value, first, None)
                for field in fields(value):
                    visit(getattr(value, field.name))
            elif isinstance(value, tuple):
                for item in value:
                    visit(item)
        visit(graph)
        for value in (d.ErrorBranchDef('handler_fault', 'report_nonsecret_failure'),
                      d.ErrorVariantDef('E_API_INTERNAL', 'internal', d.TypeRef('Cause'), ()),
                      d.ClosedErrorDefinitions((), ())):
            with self.assertRaises(FrozenInstanceError):
                setattr(value, fields(value)[0].name, None)

    def test_discovery_graph_has_exactly_two_operations(self):
        graph = d.discovery_definitions()
        rows = [(o.name, o.principal, o.effect, o.retry, o.browser_get)
                for o in graph.operations]
        self.assertEqual(rows, [
            ('protocol.connect', 'unsigned', 'connection_metadata', 'read_repeat', 'connect'),
            ('protocol.schema', 'unsigned', 'pure_observation', 'read_repeat', 'schema'),
        ])
        self.assertEqual(graph.error_ref, d.TypeRef('ApiError'))
        self.assertEqual(graph, d.discovery_definitions())

    def test_discovery_types_cover_base_section_3_and_4(self):
        graph = d.discovery_definitions()
        names = [t.name for t in graph.types]
        self.assertEqual(len(names), len(set(names)))
        self.assertTrue({
            'UInt64', 'RequestId', 'OpaqueId', 'Digest', 'ProtocolVersion',
            'ProtocolWindow', 'EngineVersion', 'OperationName', 'Capability',
            'DeprecationNotice', 'CanonicalSchemaBase64', 'ConnectArgs',
            'ConnectResult', 'SchemaArgs', 'SchemaResult',
        }.issubset(names))
        def visit(value):
            if isinstance(value, d.TypeRef):
                self.assertIn(value.name, set(names) | {'ApiError'})
            elif is_dataclass(value):
                for field in fields(value):
                    visit(getattr(value, field.name))
            elif isinstance(value, tuple):
                for item in value:
                    visit(item)
        visit(graph)
        types = {t.name: t for t in graph.types}
        args = types['ConnectArgs'].shape
        self.assertEqual([(f.name, f.optional) for f in args.fields], [
            ('supported', False), ('required_build_id', True),
            ('required_schema_digest', True),
        ])
        self.assertEqual(types['SchemaArgs'].shape.fields, ())
        self.assertEqual([f.name for f in types['SchemaResult'].shape.fields], [
            'protocol', 'schema_digest', 'schema_encoding',
            'schema_byte_count', 'schema_bytes_base64',
        ])
        self.assertIsInstance(types['ProtocolWindow'].rules[0], d.ProtocolWindowV1)
        self.assertIsInstance(types['SchemaResult'].rules[0], d.SchemaPayloadV1)
        self.assertIsInstance(graph.operations[1].rules[0], d.NegotiatedSchemaV1)

    def test_module_imports_only_stdlib(self):
        def imports(path):
            result = set()
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Import):
                    result.update(a.name for a in node.names)
                elif isinstance(node, ast.ImportFrom):
                    result.update((node.module or '') + '.' + a.name for a in node.names)
            return result
        engine = Path(__file__).parents[1]
        actual = imports(engine / 'api_definitions.py')
        self.assertTrue(all(n.split('.')[0] in sys.stdlib_module_names for n in actual))
        self.assertIn('relay_engine.strings', imports(engine / 'errors.py'))


class TestErrorCatalog(unittest.TestCase):
    def test_held_arm_in_catalog(self):
        from relay_engine import api_protocol as p, api_registry as r, errors

        catalog = errors.api_error_catalog()
        family = next(v for v in catalog.variants if v.code == 'E_API_UNAVAILABLE')
        self.assertEqual(family.api_class, 'unavailable')
        self.assertEqual([b.remedy for b in family.branches
                          if b.cause_kind == 'held_identity_unavailable'],
                         ['inspect_held_store'])
        types = {t.name: t for t in catalog.types}
        discovery = {t.name: t for t in d.discovery_definitions().types}
        for name in ('OpaqueId', 'Digest'):
            self.assertEqual(types[name], discovery[name])
        record = types['ApiCauseHeldIdentityUnavailable'].shape
        self.assertEqual([(f.name, f.type_ref.name, f.optional) for f in record.fields], [
            ('kind', 'ApiKindHeldIdentityUnavailable', False),
            ('runtime_instance_id', 'OpaqueId', False),
            ('build_id', 'Digest', False),
            ('schema_digest', 'Digest', False),
        ])
        registry = p.discovery_registry()
        self.assertEqual(len(registry.error_arms()), 81)
        expected = {
            'code': 'E_API_UNAVAILABLE', 'class': 'unavailable',
            'cause': {'kind': 'held_identity_unavailable', 'runtime_instance_id': 'held-runtime',
                      'build_id': 'a' * 64, 'schema_digest': 'b' * 64},
            'remedy': 'inspect_held_store',
        }
        ref = d.TypeRef('ApiError')
        self.assertNotIsInstance(r.validate_type(registry, ref, expected), r.ValidationFailure)
        self.assertIsInstance(r.validate_type(registry, ref, dict(expected, remedy='sign_in_again')),
                              r.ValidationFailure)
        generated = Path(__file__).resolve().parents[1] / 'generated' / 'api'
        for extension, declaration in (
                ('rs', 'pub struct ApiCauseHeldIdentityUnavailable {'),
                ('ts', 'export type ApiCauseHeldIdentityUnavailable = {')):
            with self.subTest(extension=extension):
                self.assertIn(declaration, (generated / f'api_3_0.{extension}').read_text())

    def test_catalog_has_exact_pairs(self):
        from relay_engine import errors
        catalog = errors.api_error_catalog()
        pairs = {(v.code, v.api_class, b.cause_kind, b.remedy)
                 for v in catalog.variants for b in v.branches}
        with self.subTest(pin='variant count'):
            self.assertEqual(len(catalog.variants), 15)
        with self.subTest(pin='exact pairs'):
            self.assertEqual(pairs, {
                ('E_TERMINAL_CHALLENGE', 'conflict', 'challenge_unknown', 'request_new_challenge'),
                ('E_TERMINAL_CHALLENGE', 'conflict', 'challenge_used', 'request_new_challenge'),
                ('E_TERMINAL_CHALLENGE', 'conflict', 'challenge_expired', 'request_new_challenge'),
                ('E_TERMINAL_LIMIT', 'unavailable', 'challenge_limit', 'retry_after_challenge_expiry'),
                ('E_TERMINAL_CHECK', 'auth', 'bad_signature', 'confirm_again'),
                ('E_TERMINAL_CHECK', 'auth', 'key_unsafe', 'reinstall_operator_check'),
                ('E_TERMINAL_INVALID', 'wire', 'args_not_canonical', 'send_canonical_args'),
                ('E_TERMINAL_INVALID', 'wire', 'purpose_unhandled', 'update_kit'),
                ('E_API_NOT_FOUND', 'lookup', 'relay_unknown', 'check_relay_id'),
                ('E_API_NOT_FOUND', 'lookup', 'project_unknown', 'check_seat_address'),
                ('E_API_NOT_FOUND', 'lookup', 'seat_unknown', 'check_seat_address'),
                ('E_API_AUTH', 'auth', 'key_rejected', 'check_key_file'),
                ('E_API_AUTH', 'auth', 'key_replaced', 'obtain_current_key'),
                ('E_API_AUTH', 'auth', 'seat_stood_down', 'ask_top_seat'),
                ('E_API_AUTH', 'auth', 'session_not_current', 'sign_in_again'),
                ('E_API_AUTH', 'auth', 'not_signed_in', 'sign_in_first'),
                ('E_API_AUTH', 'auth', 'already_bound', 'open_new_connection'),
                ('E_API_CONFLICT', 'conflict', 'operation_key_reused', 'use_new_operation_key'),
                ('E_API_CONFLICT', 'conflict', 'session_open_on_other_seat', 'end_other_session_first'),
                ('E_API_ADMISSION', 'admission', 'client', 'correct_draft'),
                ('E_API_ADMISSION', 'admission', 'policy', 'change_request'),
                ('E_API_ADMISSION', 'admission', 'registration', 'check_registration'),
                ('E_API_ADMISSION', 'admission', 'command', 'check_command'),
                ('E_API_ADMISSION', 'admission', 'wire', 'correct_draft'),
                ('E_API_ADMISSION', 'admission', 'integrity', 'report_nonsecret_failure'),
                ('E_API_CONFLICT', 'conflict', 'submission_key_reused', 'use_new_submission_key'),
                ('E_API_CONFLICT', 'conflict', 'settings_revision_stale', 'reload_settings'),
                ('E_API_AUTH', 'auth', 'session_replaced', 'sign_in_again'),
                ('E_API_AUTH', 'auth', 'team_closed', 'ask_top_seat'),
                ('E_API_CONFLICT', 'conflict', 'claim_held', 'reread_deliverable'),
                ('E_API_CONFLICT', 'conflict', 'claim_not_held', 'reread_deliverable'),
                ('E_API_CONFLICT', 'conflict', 'not_a_recipient', 'resend_valid_request'),
                ('E_API_AUTH', 'auth', 'not_top_seat', 'ask_top_seat'),
                ('E_API_CONFLICT', 'conflict', 'seat_occupied', 'check_seat_address'),
                ('E_API_CONFLICT', 'conflict', 'seat_vacant', 'check_seat_address'),
                ('E_API_CONFLICT', 'conflict', 'seat_in_use', 'check_seat_address'),
                ('E_API_CONFLICT', 'conflict', 'seat_claimed', 'check_seat_address'),
                ('E_API_CONFLICT', 'conflict', 'team_exists', 'check_seat_address'),
                ('E_API_CONFLICT', 'conflict', 'boot_relay_invalid', 'check_relay_id'),
                ('E_API_CONFLICT', 'conflict', 'boot_file_mismatch', 'obtain_current_key'),
                ('E_API_CONFLICT', 'conflict', 'key_file_invalid', 'check_key_file'),
                ('E_API_CONFLICT', 'conflict', 'key_material_lost', 'obtain_current_key'),
                ('E_API_CONFLICT', 'conflict', 'key_superseded', 'obtain_current_key'),
                ('E_API_CONFLICT', 'conflict', 'top_role_mismatch', 'check_seat_address'),
                ('E_API_CONFLICT', 'conflict', 'project_held', 'use_operator_surface'),
                ('E_API_UNAVAILABLE', 'unavailable', 'authority_unavailable', 'retry_same_submission'),
                ('E_API_UNAVAILABLE', 'unavailable', 'admission_not_stored', 'retry_same_submission'),
                ('E_API_UNAVAILABLE', 'unavailable', 'admission_unknown', 'retry_same_submission'),
            ('E_API_UNAVAILABLE', 'unavailable', 'allows_too_large', 'use_the_page'),
            ('E_API_UNAVAILABLE', 'unavailable', 'revoke_unavailable', 'retry_same_revoke'),
            ('E_API_UNAVAILABLE', 'unavailable', 'seal_unusable', 'check_seal_then_retry'),
                ('E_API_PROTOCOL', 'wire', 'malformed_frame', 'resend_valid_request'),
                ('E_API_PROTOCOL', 'wire', 'malformed_json', 'resend_valid_request'),
                ('E_API_PROTOCOL', 'wire', 'invalid_envelope', 'resend_valid_request'),
                ('E_API_PROTOCOL', 'wire', 'invalid_args', 'resend_valid_request'),
                ('E_API_PROTOCOL', 'wire', 'unknown_operation', 'refresh_schema'),
                ('E_API_STATE', 'wire', 'handshake_required', 'reconnect_explicitly'),
                ('E_API_STATE', 'wire', 'already_connected', 'reconnect_explicitly'),
                ('E_API_STATE', 'wire', 'non_increasing_request_id', 'reconnect_explicitly'),
                ('E_API_INCOMPATIBLE', 'version', 'protocol_window', 'update_client'),
                ('E_API_INCOMPATIBLE', 'version', 'pin_mismatch', 'select_matching_candidate'),
                ('E_API_UNAVAILABLE', 'unavailable', 'runtime_not_ready', 'restore_expected_runtime'),
                ('E_API_UNAVAILABLE', 'unavailable', 'project_unreadable', 'restore_expected_runtime'),
                ('E_API_UNAVAILABLE', 'unavailable', 'schema_unavailable', 'restore_expected_runtime'),
                ('E_API_UNAVAILABLE', 'unavailable', 'held_identity_unavailable', 'inspect_held_store'),
                ('E_API_UNAVAILABLE', 'unavailable', 'receiver_unavailable', 'ask_top_seat'),
                ('E_API_INTERNAL', 'internal', 'handler_fault', 'report_nonsecret_failure'),
                ('E_API_AUTH', 'auth', 'not_operator', 'use_operator_surface'),
                ('E_API_AUTH', 'auth', 'not_asking_seat', 'withdraw_own_item'),
                ('E_QUEUE_STATE', 'conflict', 'revision_mismatch', 'refresh_item'),
                ('E_QUEUE_STATE', 'conflict', 'item_not_pending', 'refresh_item'),
                ('E_QUEUE_STATE', 'conflict', 'answer_unroutable', 'refresh_item'),
                ('E_QUEUE_STATE', 'conflict', 'item_not_found', 'refresh_list'),
                ('E_QUEUE_STATE', 'conflict', 'project_not_active', 'check_subject'),
                ('E_QUEUE_INVALID', 'wire', 'kind_not_raisable', 'use_permitted_kind'),
                ('E_QUEUE_INVALID', 'wire', 'surface_not_allowed', 'answer_on_permitted_surface'),
                ('E_QUEUE_INVALID', 'wire', 'choice_not_allowed', 'refresh_item'),
                ('E_QUEUE_INVALID', 'wire', 'subject_unresolved', 'check_subject'),
                ('E_QUEUE_INVALID', 'wire', 'text_too_long', 'shorten_text'),
                ('E_QUEUE_INVALID', 'wire', 'not_a_notice', 'refresh_item'),
                ('E_QUEUE_INVALID', 'wire', 'stale_continuation', 'restart_query'),
            })

    def admission_registry(self):
        from relay_engine import api_protocol as p, api_registry as r, errors
        return r.compile_registry(d.discovery_definitions(), p.discovery_handlers(),
                                  (errors.api_error_catalog(),))

    def admission_error(self, kind='policy', engine_code='E-ADDRESS'):
        remedies = {'client': 'correct_draft', 'policy': 'change_request',
                    'registration': 'check_registration', 'command': 'check_command',
                    'wire': 'correct_draft', 'integrity': 'report_nonsecret_failure'}
        return {'code': 'E_API_ADMISSION', 'class': 'admission',
                'cause': {'kind': kind, 'engine_code': engine_code}, 'remedy': remedies[kind]}

    def test_admission_arm_is_complete(self):
        from relay_engine import api_registry as r
        compiled = self.admission_registry()
        for kind in ('policy', 'integrity', 'client', 'registration', 'command', 'wire'):
            error = self.admission_error(kind)
            with self.subTest(kind=kind):
                self.assertIsInstance(r.validate_type(compiled, d.TypeRef('ApiError'), error), r.ValidatedValue)
                del error['cause']['engine_code']
                self.assertIsInstance(r.validate_type(compiled, d.TypeRef('ApiError'), error), r.ValidationFailure)

    def test_admission_engine_code_pattern(self):
        from relay_engine import api_registry as r
        compiled = self.admission_registry()
        for code, valid in [('E-ADDRESS', True), ('E-' + 'A' * 63, True),
                            ('E-' + 'A' * 64, False), ('E-address', False), ('ADDRESS', False)]:
            with self.subTest(code=code):
                result = r.validate_type(compiled, d.TypeRef('ApiError'), self.admission_error(engine_code=code))
                self.assertEqual(isinstance(result, r.ValidatedValue), valid)

    def test_admission_cause_rejects_extra_fields(self):
        from relay_engine import api_registry as r
        compiled = self.admission_registry()
        for field in ('params', 'text'):
            error = self.admission_error()
            error['cause'][field] = 'untrusted'
            with self.subTest(field=field):
                self.assertIsInstance(r.validate_type(compiled, d.TypeRef('ApiError'), error), r.ValidationFailure)

    def test_conflict_and_unavailable_new_causes(self):
        from relay_engine import api_registry as r
        compiled = self.admission_registry()
        for code, cls, kind, remedy, wrong in [
                ('E_API_CONFLICT', 'conflict', 'submission_key_reused', 'use_new_submission_key', 'retry_same_submission'),
                ('E_API_UNAVAILABLE', 'unavailable', 'authority_unavailable', 'retry_same_submission', 'use_new_submission_key'),
                ('E_API_UNAVAILABLE', 'unavailable', 'admission_not_stored', 'retry_same_submission', 'use_new_submission_key'),
                ('E_API_UNAVAILABLE', 'unavailable', 'admission_unknown', 'retry_same_submission', 'use_new_submission_key')]:
            error = {'code': code, 'class': cls, 'cause': {'kind': kind}, 'remedy': remedy}
            with self.subTest(kind=kind):
                self.assertIsInstance(r.validate_type(compiled, d.TypeRef('ApiError'), error), r.ValidatedValue)
                error['remedy'] = wrong
                self.assertIsInstance(r.validate_type(compiled, d.TypeRef('ApiError'), error), r.ValidationFailure)

    def test_auth_and_conflict_arms(self):
        from relay_engine import api_protocol as p, api_registry as r, errors
        registry = r.compile_registry(d.discovery_definitions(), p.discovery_handlers(),
                                      (errors.api_error_catalog(),))
        expected = {
            ('E_API_AUTH', 'auth', 'key_rejected', 'check_key_file'),
            ('E_API_AUTH', 'auth', 'key_replaced', 'obtain_current_key'),
            ('E_API_AUTH', 'auth', 'seat_stood_down', 'ask_top_seat'),
            ('E_API_AUTH', 'auth', 'session_not_current', 'sign_in_again'),
            ('E_API_AUTH', 'auth', 'not_signed_in', 'sign_in_first'),
            ('E_API_AUTH', 'auth', 'already_bound', 'open_new_connection'),
            ('E_API_AUTH', 'auth', 'not_operator', 'use_operator_surface'),
            ('E_API_AUTH', 'auth', 'not_asking_seat', 'withdraw_own_item'),
            ('E_API_CONFLICT', 'conflict', 'operation_key_reused', 'use_new_operation_key'),
            ('E_API_CONFLICT', 'conflict', 'session_open_on_other_seat', 'end_other_session_first'),
            ('E_API_CONFLICT', 'conflict', 'submission_key_reused', 'use_new_submission_key'),
            ('E_API_CONFLICT', 'conflict', 'settings_revision_stale', 'reload_settings'),
            ('E_API_AUTH', 'auth', 'session_replaced', 'sign_in_again'),
            ('E_API_AUTH', 'auth', 'team_closed', 'ask_top_seat'),
            ('E_API_CONFLICT', 'conflict', 'claim_held', 'reread_deliverable'),
            ('E_API_CONFLICT', 'conflict', 'claim_not_held', 'reread_deliverable'),
            ('E_API_CONFLICT', 'conflict', 'not_a_recipient', 'resend_valid_request'),
            ('E_API_AUTH', 'auth', 'not_top_seat', 'ask_top_seat'),
            ('E_API_CONFLICT', 'conflict', 'seat_occupied', 'check_seat_address'),
            ('E_API_CONFLICT', 'conflict', 'seat_vacant', 'check_seat_address'),
            ('E_API_CONFLICT', 'conflict', 'seat_in_use', 'check_seat_address'),
            ('E_API_CONFLICT', 'conflict', 'seat_claimed', 'check_seat_address'),
            ('E_API_CONFLICT', 'conflict', 'team_exists', 'check_seat_address'),
            ('E_API_CONFLICT', 'conflict', 'boot_relay_invalid', 'check_relay_id'),
            ('E_API_CONFLICT', 'conflict', 'boot_file_mismatch', 'obtain_current_key'),
            ('E_API_CONFLICT', 'conflict', 'key_file_invalid', 'check_key_file'),
            ('E_API_CONFLICT', 'conflict', 'key_material_lost', 'obtain_current_key'),
            ('E_API_CONFLICT', 'conflict', 'key_superseded', 'obtain_current_key'),
            ('E_API_CONFLICT', 'conflict', 'top_role_mismatch', 'check_seat_address'),
            ('E_API_CONFLICT', 'conflict', 'project_held', 'use_operator_surface'),
        }
        observed = set()
        for arm in registry.error_arms():
            if arm.code not in ('E_API_AUTH', 'E_API_CONFLICT'):
                continue
            cause = registry.types[arm.cause_type.name].shape
            kind = registry.types[cause.fields[0].type_ref.name].shape.values[0]
            payload = ({'other_seat': 'v3-platform.planner', 'other_project': 'p-2'}
                       if kind == 'session_open_on_other_seat' else {})
            self.assertEqual(tuple(f.name for f in cause.fields), ('kind', *payload))
            observed.add((arm.code, arm.wire_class, kind, arm.remedy))
            error = p.api_error(registry, kind, **payload)
            self.assertIsInstance(r.validate_type(registry, d.TypeRef('ApiError'), error),
                                  r.ValidatedValue)
            wrong = dict(error, remedy='unknown_remedy')
            self.assertIsInstance(r.validate_type(registry, d.TypeRef('ApiError'), wrong),
                                  r.ValidationFailure)
        self.assertEqual(observed, expected)

    def test_delivery_causes_in_catalog(self):
        from relay_engine import api_protocol as p, api_registry as r, errors
        registry = r.compile_registry(d.discovery_definitions(), p.discovery_handlers(),
                                      (errors.api_error_catalog(),))
        expected = {
            'claim_held': 'reread_deliverable',
            'claim_not_held': 'reread_deliverable',
            'not_a_recipient': 'resend_valid_request',
            'session_replaced': 'sign_in_again',
            'team_closed': 'ask_top_seat',
        }
        kind_type = d.TypeRef('ApiError')
        available = {arm.cause_kind for variant in errors.api_error_catalog().variants
                     for arm in variant.branches}
        for kind, remedy in expected.items():
            with self.subTest(kind=kind):
                self.assertIn(kind, available)
                error = p.api_error(registry, kind)
                self.assertEqual(error['cause'], {'kind': kind})
                self.assertEqual(error['remedy'], remedy)
                self.assertIsInstance(r.validate_type(registry, kind_type, error), r.ValidatedValue)
                wrong = dict(error, remedy='check_key_file')
                extra = dict(error, cause={'kind': kind, 'engine_code': 'unexpected'})
                self.assertIsInstance(r.validate_type(registry, kind_type, wrong), r.ValidationFailure)
                self.assertIsInstance(r.validate_type(registry, kind_type, extra), r.ValidationFailure)

    def test_capabilities_unchanged_by_error_arms(self):
        from relay_engine import api_protocol as p, api_registry as r, errors
        registry = r.compile_registry(d.discovery_definitions(), p.discovery_handlers(),
                                      (errors.api_error_catalog(),))
        self.assertEqual(registry.capabilities(), ('protocol.connect', 'protocol.schema'))
        self.assertIsNone(registry.operation('seat.sign_in'))

    def test_lookup_arm_is_complete(self):
        from relay_engine import api_protocol as p, api_registry as r, errors
        catalogue = errors.api_error_catalog()
        variants = [v for v in catalogue.variants if v.code == 'E_API_NOT_FOUND']
        self.assertEqual(len(variants), 1)
        self.assertEqual(variants[0].api_class, 'lookup')
        expected = {'relay_unknown': 'check_relay_id', 'project_unknown': 'check_seat_address',
                    'seat_unknown': 'check_seat_address'}
        self.assertEqual({b.cause_kind: b.remedy for b in variants[0].branches}, expected)
        registry = p.discovery_registry()
        ref = d.TypeRef('ApiError')
        for kind, remedy in expected.items():
            with self.subTest(kind=kind):
                answer = {'code': 'E_API_NOT_FOUND', 'class': 'lookup',
                          'cause': {'kind': kind}, 'remedy': remedy}
                self.assertEqual(p.api_error(registry, kind), answer)
                self.assertNotIsInstance(r.validate_type(registry, ref, answer), r.ValidationFailure)
                wrong = next(x for x in expected.values() if x != remedy)
                self.assertIsInstance(r.validate_type(registry, ref, dict(answer, remedy=wrong)),
                                      r.ValidationFailure)
                extra = dict(answer, cause={'kind': kind, 'relay_id': 'not-a-payload'})
                self.assertIsInstance(r.validate_type(registry, ref, extra), r.ValidationFailure)

    def test_catalog_cause_payloads_match_base(self):
        from relay_engine import errors
        catalog = errors.api_error_catalog()
        types = {t.name: t for t in catalog.types}
        for variant in catalog.variants:
            cause = types[variant.cause_ref.name].shape
            self.assertIsInstance(cause, d.TaggedUnion)
            self.assertEqual(cause.tag, 'kind')
            kinds = []
            for ref in cause.arms:
                record = types[ref.name].shape
                self.assertIsInstance(record, d.Record)
                self.assertTrue(all(not f.optional for f in record.fields))
                kind_field = record.fields[0]
                self.assertEqual(kind_field.name, 'kind')
                literal = types[kind_field.type_ref.name].shape
                self.assertIsInstance(literal, d.LiteralSet)
                self.assertEqual(len(literal.values), 1)
                kind = literal.values[0]
                kinds.append(kind)
                payload = {f.name: f.type_ref.name for f in record.fields[1:]}
                if kind == 'protocol_window':
                    self.assertEqual(payload, {'requested': 'ProtocolWindow', 'supported': 'ProtocolWindow'})
                elif kind == 'session_open_on_other_seat':
                    self.assertEqual(payload, {'other_seat': 'OpaqueId', 'other_project': 'OpaqueId'})
                elif kind == 'project_unreadable':
                    self.assertEqual(payload, {'project_id': 'OpaqueId'})
                elif kind == 'pin_mismatch':
                    self.assertEqual(set(payload), {'field', 'required', 'actual'})
                    self.assertEqual(payload['required'], 'Digest')
                    self.assertEqual(payload['actual'], 'Digest')
                    self.assertEqual(types[payload['field']].shape.values, ('build_id', 'schema_digest'))
                elif kind == 'held_identity_unavailable':
                    self.assertEqual(payload, {'runtime_instance_id': 'OpaqueId',
                                               'build_id': 'Digest', 'schema_digest': 'Digest'})
                elif variant.api_class == 'admission':
                    self.assertEqual(set(payload), {'engine_code'})
                elif kind == 'revision_mismatch':
                    self.assertEqual(payload, {'current_revision': 'QueueInteger',
                                               'current_state': 'QueueState'})
                else:
                    self.assertEqual(payload, {})
            self.assertEqual(sorted(kinds), [b.cause_kind for b in variant.branches])

    def test_project_unreadable_cause_fields(self):
        from relay_engine import api_protocol as p, api_registry as r, errors
        registry = r.compile_registry(d.discovery_definitions(), p.discovery_handlers(),
                                      (errors.api_error_catalog(),))
        expected = {'code': 'E_API_UNAVAILABLE', 'class': 'unavailable',
                    'cause': {'kind': 'project_unreadable', 'project_id': 'p-2'},
                    'remedy': 'restore_expected_runtime'}
        self.assertEqual(p.api_error(registry, 'project_unreadable', project_id='p-2'), expected)
        for fields in ({}, {'project_id': 'p-2', 'other': 'x'}):
            with self.assertRaisesRegex(ValueError, 'invalid_api_error'):
                p.api_error(registry, 'project_unreadable', **fields)

    def test_catalog_is_stable_and_types_unique(self):
        from relay_engine import errors
        catalog = errors.api_error_catalog()
        self.assertEqual(catalog, errors.api_error_catalog())
        names = [t.name for t in catalog.types]
        self.assertEqual(len(names), len(set(names)))
        def visit(value):
            if isinstance(value, d.TypeRef):
                self.assertIn(value.name, names)
            elif is_dataclass(value):
                for field in fields(value):
                    visit(getattr(value, field.name))
            elif isinstance(value, tuple):
                for item in value:
                    visit(item)
        visit(catalog)

    def test_legacy_registry_unchanged(self):
        from dataclasses import asdict
        import hashlib
        import json
        from relay_engine import errors, strings
        value = {
            'errors': {k: asdict(v) for k, v in sorted(errors.ERRORS.items())},
            'variants': [[list(k), asdict(v)] for k, v in sorted(errors.ERROR_VARIANTS.items())],
            'policy': sorted(errors.POLICY_CODES), 'codes': sorted(strings._CODE_VALUES),
        }
        def digest(data):
            return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        self.assertEqual(digest(value), '1f75899d90f1b3b1dda0e1bb68597f60c96e3c2e3785d56064998255ac7e3659')
        self.assertFalse(any(k.startswith('E_API_') for k in errors.ERRORS))
        changed = dict(value, errors=dict(value['errors'], E_API_INTERNAL={}))
        self.assertNotEqual(digest(changed), digest(value))

    def test_legacy_as_dict_unchanged(self):
        from relay_engine import errors, strings
        result = errors.error_for('E-WIRE-OP', rejected_op=strings.rejected_value('0123456789ab', 7)).as_dict()
        self.assertEqual(result, {
            'code': 'E-WIRE-OP',
            'cause': 'unknown op unrecognized-input (sha256:0123456789ab, length 7)',
            'remedy': 'use an op from the daemon op table', 'cls': 'wire',
        })


class TestCompile(unittest.TestCase):
    def setUp(self):
        from relay_engine import errors
        import relay_engine.api_registry as registry
        self.r = registry
        self.graph = d.discovery_definitions()
        self.catalog = errors.api_error_catalog()
        self.handlers = {'protocol.connect': lambda args: None, 'protocol.schema': lambda args: None}

    def compile(self, graph=None, catalog=None, handlers=None):
        return self.r.compile_registry(graph or self.graph,
                                       self.handlers if handlers is None else handlers,
                                       (catalog or self.catalog,))

    def test_seat_operation_metadata_compiles(self):
        from dataclasses import replace
        from itertools import product
        for principal, effect, retry in product(
                ('unsigned', 'seat_key', 'seat_session'),
                ('connection_metadata', 'pure_observation', 'session_write', 'connection_binding'),
                ('read_repeat', 'operation_key')):
            with self.subTest(principal=principal, effect=effect, retry=retry):
                op = replace(self.graph.operations[1], name='test.seat',
                             principal=principal, effect=effect, retry=retry,
                             browser_get='none', rules=())
                graph = replace(self.graph, operations=(op,))
                def handler(args):
                    return None
                registry = self.compile(graph=graph, handlers={op.name: handler})
                self.assertEqual(registry.operation(op.name), op)
                self.assertIs(registry.handlers[op.name], handler)
                self.assertEqual(registry.capabilities(), ('test.seat',))
        self.assertEqual(self.compile().capabilities(), ('protocol.connect', 'protocol.schema'))

    def test_delivery_effects_compile(self):
        from dataclasses import replace
        op = replace(self.graph.operations[1], name='test.delivery', principal='seat_session',
                     browser_get='none', rules=())
        for effect in ('delivery_state', 'delivery_mark', 'unknown_delivery_effect'):
            with self.subTest(effect=effect):
                candidate = replace(op, effect=effect)
                graph = replace(self.graph, operations=(candidate,))
                handlers = {candidate.name: lambda args: {}}
                if effect == 'unknown_delivery_effect':
                    with self.assertRaises(self.r.RegistryCompileError) as caught:
                        self.compile(graph=graph, handlers=handlers)
                    self.assertEqual(caught.exception.reason, 'invalid_definition')
                else:
                    self.assertEqual(self.compile(graph=graph, handlers=handlers).operation(op.name),
                                     candidate)

    def test_queue_browser_get_metadata_is_closed(self):
        from dataclasses import replace
        from relay_engine import api_schema
        prototype = self.graph.operations[1]
        for name, other in (('queue.list', 'queue.get'), ('queue.get', 'queue.list')):
            op = replace(prototype, name=name, effect='pure_observation',
                         browser_get=name, rules=())
            for changes in ({'browser_get': other}, {'name': 'test.read'},
                            {'browser_get': 'queue.unknown'}, {'browser_get': 'list'},
                            {'browser_get': 'get'}, {'principal': 'seat_session'},
                            {'principal': 'operator'}, {'effect': 'session_write'},
                            {'effect': 'catalogue_write'},
                            {'retry': 'operation_key'}, {'retry': 'submission_key'}):
                candidate = replace(op, **changes)
                with self.subTest(name=name, changes=changes):
                    graph = replace(self.graph, operations=(candidate,))
                    with self.assertRaises(self.r.RegistryCompileError) as caught:
                        self.compile(graph=graph, handlers={candidate.name: lambda args: {}})
                    self.assertEqual(caught.exception.reason, 'invalid_definition')
            with self.subTest(name=name):
                graph = replace(self.graph, operations=(op,))
                compiled = self.compile(graph=graph, handlers={name: lambda args: {}})
                artifact = api_schema.export_schema(compiled, '3.0')
                import json
                row, = json.loads(artifact.canonical_bytes)['x-adt']['operations']
                self.assertEqual(compiled.operation(name), op)
                self.assertEqual((row['name'], row['browser_get']), (name, name))

    def test_catalogue_write_effect_requires_no_browser_get(self):
        from dataclasses import replace
        op = replace(self.graph.operations[1], name='test.write',
                     effect='catalogue_write', browser_get='none', rules=())
        self.assertEqual(op.retry, 'read_repeat')
        graph = replace(self.graph, operations=(op,))
        compiled = self.compile(graph=graph, handlers={op.name: lambda args: {}})
        self.assertEqual(compiled.operation(op.name), op)
        discovery_get = replace(self.graph.operations[1], effect='catalogue_write')
        graph = replace(self.graph, operations=(discovery_get,))
        with self.assertRaises(self.r.RegistryCompileError) as caught:
            self.compile(graph=graph, handlers={discovery_get.name: lambda args: {}})
        self.assertEqual(caught.exception.reason, 'invalid_definition')

    def test_unknown_metadata_still_refuses(self):
        from dataclasses import replace
        for field in ('principal', 'effect', 'retry', 'browser_get'):
            with self.subTest(field=field):
                op = replace(self.graph.operations[1], **{field: 'unknown'})
                with self.assertRaises(self.r.RegistryCompileError) as caught:
                    self.compile(graph=replace(self.graph, operations=(self.graph.operations[0], op)))
                self.assertEqual(caught.exception.reason, 'invalid_definition')

    def test_browser_route_requires_unsigned(self):
        from dataclasses import replace
        for principal in ('seat_key', 'seat_session'):
            for route in ('connect', 'schema'):
                with self.subTest(principal=principal, browser_get=route):
                    op = replace(self.graph.operations[1], principal=principal, browser_get=route)
                    with self.assertRaises(self.r.RegistryCompileError) as caught:
                        self.compile(graph=replace(self.graph, operations=(self.graph.operations[0], op)))
                    self.assertEqual(caught.exception.reason, 'invalid_definition')

    def test_handler_coverage_unchanged(self):
        cases = [
            {'protocol.connect': self.handlers['protocol.connect']},
            dict(self.handlers, extra=lambda args: None),
            dict(self.handlers, **{'protocol.schema': None}),
        ]
        for handlers in cases:
            with self.subTest(handlers=tuple(handlers)):
                with self.assertRaises(self.r.RegistryCompileError) as caught:
                    self.compile(handlers=handlers)
                self.assertEqual(caught.exception.reason, 'unbound_handler')
        registry = self.compile()
        self.assertEqual(registry.capabilities(), ('protocol.connect', 'protocol.schema'))
        self.assertEqual(set(registry.handlers), set(self.handlers))

    def test_compile_refuses_graph_defects(self):
        from dataclasses import replace
        cases = [
            (replace(self.graph, types=self.graph.types + (self.graph.types[0],)), self.catalog, self.handlers),
            (replace(self.graph, types=self.graph.types + (d.TypeDef('Dangling', d.Nullable(d.TypeRef('Missing'))),)), self.catalog, self.handlers),
            (self.graph, self.catalog, {}),
            (self.graph, replace(self.catalog, variants=self.catalog.variants[:-1]), self.handlers),
            (self.graph, replace(self.catalog, variants=self.catalog.variants + (replace(self.catalog.variants[0], code='E_API_EXTRA'),)), self.handlers),
        ]
        reasons = []
        for graph, catalog, handlers in cases:
            with self.assertRaises(self.r.RegistryCompileError) as caught:
                self.compile(graph, catalog, handlers)
            reasons.append(caught.exception.reason)
        self.assertEqual(len(set(reasons)), len(cases))
        self.assertEqual(self.compile().capabilities(), ('protocol.connect', 'protocol.schema'))

    def test_compile_refuses_malformed_descriptors_with_closed_reason(self):
        from dataclasses import replace
        for shape, rules in ((d.Record((object(),)), ()), (d.String('.*'), (object(),))):
            graph = replace(self.graph, types=self.graph.types + (d.TypeDef('Malformed', shape, rules),))
            with self.subTest(shape=type(shape).__name__):
                with self.assertRaises(self.r.RegistryCompileError) as caught:
                    self.compile(graph)
                self.assertIn(caught.exception.reason, self.r.COMPILE_REASONS)
        self.assertEqual(len(self.compile().error_arms()), 81)

    def test_compile_refuses_branch_defects(self):
        from dataclasses import replace
        v = self.catalog.variants[0]
        variants = [replace(v, branches=v.branches[:-1]),
                    replace(v, branches=v.branches + (v.branches[0],)),
                    replace(v, branches=(d.ErrorBranchDef('unknown_kind', v.branches[0].remedy),) + v.branches[1:]),
                    replace(v, branches=(replace(v.branches[0], remedy='unknown_remedy'),) + v.branches[1:]),
                    replace(v, api_class='wire')]
        for variant in variants:
            with self.subTest(variant=variant):
                with self.assertRaises(self.r.RegistryCompileError):
                    self.compile(catalog=replace(self.catalog, variants=(variant,) + self.catalog.variants[1:]))
        for bad_shape in [d.String('.*'), d.Record((d.FieldDef('kind', d.TypeRef('Digest')),))]:
            types = tuple(replace(t, shape=bad_shape) if t.name == v.cause_ref.name else t
                          for t in self.catalog.types)
            with self.assertRaises(self.r.RegistryCompileError):
                self.compile(catalog=replace(self.catalog, types=types))

    def test_compile_refuses_rule_scope_errors(self):
        from dataclasses import replace
        # Graph-only node: catalogue interning must not mask rule validation.
        ref = d.TypeRef('RuleScopeProbe')
        rules = [d.Utf8MaxBytes(ref, 256), d.CanonicalUInt64(ref),
                 d.CanonicalBase64(ref, 8388608), d.SortedUnique(ref),
                 d.ProtocolWindowV1(ref), d.SchemaPayloadV1(ref),
                 d.NegotiatedSchemaV1(ref)]
        for rule in rules:
            graph = replace(self.graph, types=self.graph.types +
                            (d.TypeDef(ref.name, d.String('.*'), (rule,)),))
            with self.subTest(rule=rule.kind):
                with self.assertRaises(self.r.RegistryCompileError) as caught:
                    self.compile(graph=graph)
                self.assertEqual(caught.exception.reason, 'invalid_rule')
        wrong = replace(self.graph.operations[1], rules=(d.NegotiatedSchemaV1(ref),))
        with self.assertRaises(self.r.RegistryCompileError) as caught:
            self.compile(graph=replace(self.graph, operations=(self.graph.operations[0], wrong)))
        self.assertEqual(caught.exception.reason, 'invalid_rule')

    def test_synthetic_error_name_collisions_are_refused(self):
        from dataclasses import replace
        graph = replace(self.graph, types=self.graph.types +
                        (d.TypeDef('ApiErrorIncompatiblePinMismatch', d.Record(())),))
        with self.assertRaises(self.r.RegistryCompileError) as caught:
            self.compile(graph=graph)
        self.assertEqual(caught.exception.reason, 'invalid_error')

    def test_invalid_synthetic_error_names_are_refused(self):
        from relay_engine import errors
        from dataclasses import replace
        from unittest.mock import patch
        variant = next(v for v in self.catalog.variants if v.code == 'E_API_INCOMPATIBLE')
        cause = next(t for t in self.catalog.types if t.name == variant.cause_ref.name)
        leaf_ref = cause.shape.arms[0]
        leaf = next(t for t in self.catalog.types if t.name == leaf_ref.name)
        kind_ref = next(f.type_ref for f in leaf.shape.fields if f.name == 'kind')
        kind = next(t for t in self.catalog.types if t.name == kind_ref.name)
        original = kind.shape.values[0]
        # The last spelling keeps the record name in bounds but overflows its
        # generated Code/Class/Remedy type names.
        for invalid in ('pin-mismatch', 'pin.mismatch', 'x' * 110):
            catalog = replace(self.catalog,
                types=tuple(replace(t, shape=d.LiteralSet((invalid,))) if t == kind else t
                            for t in self.catalog.types),
                variants=tuple(replace(v, branches=tuple(
                    replace(branch, cause_kind=invalid) if branch.cause_kind == original else branch
                    for branch in v.branches)) if v == variant else v for v in self.catalog.variants))
            with self.subTest(kind=invalid), patch.object(errors, 'api_error_catalog', return_value=catalog):
                with self.assertRaises(self.r.RegistryCompileError) as caught:
                    self.compile(catalog=catalog)
                self.assertEqual(caught.exception.reason, 'invalid_error')

    def test_capabilities_are_exactly_two(self):
        registry = self.compile()
        self.assertEqual(registry.capabilities(), ('protocol.connect', 'protocol.schema'))
        self.assertIsNone(registry.operation('queue.submit'))
        self.assertEqual(registry.operation('protocol.schema').result_ref, d.TypeRef('SchemaResult'))
        with self.assertRaises(TypeError):
            registry.types['Other'] = d.TypeDef('Other', d.Record(()))

    def test_error_arms_are_complete_records(self):
        registry = self.compile()
        self.assertEqual(len(registry.error_arms()), 81)
        for arm in registry.error_arms():
            leaf = registry.types[arm.cause_type.name].shape
            kind = registry.types[leaf.fields[0].type_ref.name].shape.values[0]
            if kind == 'unknown_operation':
                self.assertEqual(arm.remedy, 'refresh_schema')
            if kind == 'pin_mismatch':
                self.assertEqual(arm.remedy, 'select_matching_candidate')

    def test_shared_core_nodes_are_interned_and_conflicts_refuse(self):
        from dataclasses import replace
        self.compile()  # Catalog carries the same producer's transitive core nodes.
        changed = tuple(replace(t, shape=d.String('.*')) if t.name == 'Digest' else t
                        for t in self.catalog.types)
        with self.assertRaises(self.r.RegistryCompileError):
            self.compile(catalog=replace(self.catalog, types=changed))


class TestValidate(unittest.TestCase):
    def setUp(self):
        from relay_engine import errors
        import relay_engine.api_registry as registry
        self.r = registry
        self.registry = registry.compile_registry(d.discovery_definitions(),
            {'protocol.connect': lambda args: None, 'protocol.schema': lambda args: None},
            (errors.api_error_catalog(),))

    def check(self, name, value, accepted=True):
        result = self.r.validate_type(self.registry, d.TypeRef(name), value)
        self.assertEqual(isinstance(result, self.r.ValidationFailure), not accepted,
                         (name, result))
        return result

    def test_validate_refuses_recursively(self):
        valid = {'supported': {'min': '3.0', 'max': '3.0'}}
        self.check('ConnectArgs', valid)
        for bad in [dict(valid, unexpected='x'), dict(valid, required_build_id=None),
                    {'supported': {'min': '3.0', 'max': '3.0', 'extra': 1}},
                    {'supported': []}]:
            self.check('ConnectArgs', bad, False)
        self.check('UInt64', 7, False)
        self.check('OpaqueId', '\ud800', False)
        self.check('ApiError', {'code': 'E_API_PROTOCOL', 'class': 'wire',
                               'cause': {'kind': 'unknown_operation'},
                               'remedy': 'refresh_schema'})
        self.check('ApiError', {'code': 'E_API_PROTOCOL', 'class': 'wire',
                               'cause': {'kind': 'unknown_operation'},
                               'remedy': 'resend_valid_request'}, False)

    def test_uint64_boundaries(self):
        for value in ['0', '1', '18446744073709551615']:
            self.check('UInt64', value)
        for value in ['18446744073709551616', '01', '+1', '1e3', '-1', '', True]:
            self.check('UInt64', value, False)
        self.check('RequestId', '18446744073709551615')
        self.check('RequestId', '0', False)

    def test_opaque_id_counts_utf8_bytes(self):
        self.check('OpaqueId', '\U0001f600' * 64)
        self.check('OpaqueId', '\U0001f600' * 64 + 'a', False)
        self.check('OpaqueId', '', False)
        self.check('OpaqueId', 'a\0b', False)

    def test_protocol_window_relation(self):
        for lo, hi in [('3.0', '3.0'), ('2.0', '2.9'), ('3.9', '3.10')]:
            self.check('ProtocolWindow', {'min': lo, 'max': hi})
        for lo, hi in [('3.1', '3.0'), ('2.0', '3.0')]:
            result = self.check('ProtocolWindow', {'min': lo, 'max': hi}, False)
            self.assertEqual(result.rule, 'protocol_window_v1')
        for value in ['03.0', '3.00', '65536.0', '3.0.0']:
            self.check('ProtocolVersion', value, False)
        self.check('ProtocolVersion', '65535.65535')

    def schema_reply(self):
        return {'protocol': '3.0', 'schema_digest': '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a',
                'schema_encoding': 'base64', 'schema_byte_count': '2', 'schema_bytes_base64': 'e30='}

    def test_schema_payload_relation(self):
        good = self.schema_reply()
        self.check('SchemaResult', good)
        for bad in [dict(good, schema_byte_count='1'), dict(good, schema_digest='0' * 64),
                    dict(good, schema_bytes_base64='e31=')]:
            self.check('SchemaResult', bad, False)

    def test_negotiated_schema_requires_context(self):
        good = self.schema_reply()
        ctx = self.r.DiscoveryValidationContext('schema_reply', '3.0', good['schema_digest'])
        for context in [None, self.r.DiscoveryValidationContext('wrong', '3.0', good['schema_digest']),
                        self.r.DiscoveryValidationContext('schema_reply', '3.1', good['schema_digest']),
                        self.r.DiscoveryValidationContext('schema_reply', '3.0', '0' * 64)]:
            result = self.r.validate_operation_result(self.registry, 'protocol.schema', good, context)
            self.assertIsInstance(result, self.r.ValidationFailure)
        result = self.r.validate_operation_result(self.registry, 'protocol.schema', good, ctx)
        self.assertIsInstance(result, self.r.ValidatedResult)
